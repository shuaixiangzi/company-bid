"""Exercise the two-file publication contract against the PostgreSQL job queue."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from docx import Document

from test_m2_platform import _command, _login, _project, _schema, _view, _worker, platform, web
from test_m3_platform import _pdf, _upload


@pytest.fixture(autouse=True)
def _offline_tender_role_classification(monkeypatch):
    from company_bid.platform import tender_file_roles

    original = tender_file_roles.classify_tender_bundle_roles

    def offline(files, **kwargs):
        kwargs["backend"] = "offline"
        return original(files, **kwargs)

    monkeypatch.setattr(tender_file_roles, "classify_tender_bundle_roles", offline)


def start(owner, project, *, key=None):
    uploaded = _upload(owner, project, "procurement.pdf", _pdf())
    assert uploaded.status_code == 201
    body = {"pipeline": "semi_finished_agent", "backend": "offline", "tender_input_id": uploaded.json()["input_id"]}
    route = f"/projects/{project}/runs"
    key = key or uuid4().hex
    submitted = _command(owner, route, body, key)
    assert submitted.status_code == 201, submitted.text
    item = submitted.json()
    assert _command(owner, route, body, key).json()["run_id"] == item["run_id"]
    assert (item["pipeline"], item["backend"]) == ("semi_finished_agent", "offline")
    return f"{route}/{item['run_id']}", body


def test_published_pair_and_owner_visibility(web):
    db, engine, _, _, app = web
    _, owner = _login(app, db)
    _, other = _login(app, db)
    project = _project(owner)
    route, body = start(owner, project)
    assert _command(owner, f"/projects/{project}/runs", {**body, "backend": "deepseek"}).status_code == 409
    assert _command(owner, f"/projects/{project}/runs", {**body, "stop_after_node": "N3"}).status_code == 422
    assert other.get(route).status_code == 404
    assert _view(owner, route + "/artifacts") == []
    assert _worker(db, engine).run_once()
    detail = _view(owner, route)
    assert detail["status"] == "succeeded", detail.get("error_code")
    assert "l1_summary" not in detail
    summary = detail["semi_finished_summary"]
    assert set(summary["priority_counts"]) == {"P0", "P1", "P2", "P3"}
    assert summary["guardrail_status"] == "passed" and float(summary["estimated_cost_usd"]) == 0
    assert summary["model_calls"] == summary["ocr_calls"] == summary["claim_review_calls"] == 0
    assert {file["filename"] for file in summary["files"]} == {"投标文件.docx", "待办与风险清单.docx"}
    documents = {}
    for file in summary["files"]:
        content = owner.get(file["download_url"]).content
        assert sha256(content).hexdigest() == file["sha256"]
        documents[file["filename"]] = Document(BytesIO(content))
        assert other.get(file["download_url"]).status_code == 404
    bidder_rows = [p.text for p in documents["投标文件.docx"].paragraphs if p.text.startswith("投标人：")]
    assert bidder_rows == ["投标人：____________（盖单位章）", "投标人：【待办-P2：核填投标人公司名称】"]
    assert any("核实投标人公司全称" in cell.text for table in documents["待办与风险清单.docx"].tables
               for row in table.rows for cell in row.cells)
    assert _view(owner, f"/projects/{project}/runs")[0]["pipeline"] == "semi_finished_agent"
    assert "prompt" not in str(summary)
    assert other.get("/company/archive-summary").json()["total_groups"] == 0


@pytest.mark.parametrize("event", ["cancel", "expire"])
def test_semi_finished_worker_observes_cancel_and_lease_loss(web, monkeypatch, event):
    from company_bid.platform import semi_finished_runner

    db, engine, _, _, app = web
    _, owner = _login(app, db)
    project = _project(owner)
    route, _ = start(owner, project)
    entered = Event()

    def waiting_for_sdk(ctx, data):
        guard = ctx.executor.store.guard
        entered.set()
        assert guard.stopped.wait(15)
        guard.check()

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(semi_finished_runner, "run_semi_finished", waiting_for_sdk)
        task = pool.submit(_worker(db, engine, lease_seconds=4, heartbeat_seconds=0.1).run_once)
        assert entered.wait(15)
        current = _view(owner, route)
        if event == "cancel":
            assert _command(owner, route + "/cancel", {"expected_revision": current["revision"]}).status_code == 200
        else:
            with _schema(db) as conn:
                conn.execute("UPDATE jobs SET lease_expires_at = clock_timestamp() WHERE run_id = %s", (current["run_id"],))
        assert task.result(timeout=15)
    assert _view(owner, route + "/artifacts") == []
    if event == "expire":
        assert _worker(db, engine).run_once()
        assert _view(owner, route)["status"] == "succeeded"
    else:
        assert _view(owner, route)["status"] == "cancelled"


def test_project_decisions_require_the_owned_tender_and_stay_private(web):
    db, engine, _, _, app = web
    _, owner = _login(app, db)
    project = _project(owner)
    upload = _upload(owner, project, "tender.pdf", _pdf()).json()
    url = f"/projects/{project}/runs"
    decisions = {"tender_sha256": "0" * 64, "decisions": [{"id": "one", "statement": "synthetic-owner-private-note"}]}
    body = {"pipeline": "semi_finished_agent", "backend": "offline", "tender_input_id": upload["input_id"],
            "project_decisions": decisions}
    assert _command(owner, url, body).status_code == 409
    decisions["tender_sha256"] = upload["sha256"]
    created = _command(owner, url, body)
    assert created.status_code == 201
    run_id = created.json()["run_id"]
    state = engine.store.read_json(db.state_ref(run_id))
    initial = engine.store.read_json(state["initial_input_ref"])
    binding = initial["platform_project_decisions"]
    content = Path(binding["path"]).read_bytes()
    assert sha256(content).hexdigest() == binding["sha256"] and json.loads(content) == decisions
    assert "synthetic-owner-private-note" not in owner.get(f"{url}/{run_id}").text


def test_failed_detail_reconciles_model_and_ocr_without_exposing_receipts(web, monkeypatch):
    from company_bid.deepseek_pricing import DEEPSEEK_PRICING_SOURCE, OCR_PAGE_PRICE_CNY, legacy_usd_to_peak_cny
    from company_bid.platform import semi_finished_runner
    from company_bid.platform.semi_finished_progress import write_milestone
    from company_bid.provider import ProviderFailure

    db, engine, _, _, app = web
    _, owner = _login(app, db)
    _, other = _login(app, db)
    route, _ = start(owner, _project(owner))
    run_id = route.rsplit("/", 1)[1]
    returned, uncertain, simulated = (uuid4().hex for _ in range(3))

    def fail_after_recorded_response(ctx, _data):
        ctx.capture("response-" + returned, {
            "call_id": returned, "http_status": 200, "response": {"private": "receipt-canary"},
            "billing": {"fee_status": "estimated_returned_pages", "provider_returned_pages": 1,
                        "official_page_fee_estimate_cny": "0.15"},
        })
        write_milestone(ctx.executor.store.root, ctx.run_id, stage=1, phase="ocr", detail="扫描识别停止",
                        ocr_source_title="技术规范书.pdf", ocr_page=10)
        raise ProviderFailure("MATERIAL_OCR_TABLE_INVALID")

    monkeypatch.setattr(semi_finished_runner, "run_semi_finished", fail_after_recorded_response)
    assert _worker(db, engine).run_once()
    # Seed dispatch/settlement records only in the disposable database. There is no transport.
    with _schema(db) as conn:
        attempt = conn.execute("SELECT attempt_id FROM node_attempts WHERE run_id=%s AND node_key='SEMI_FINISHED'",
                               (run_id,)).fetchone()["attempt_id"]
        conn.execute("INSERT INTO sdk_budget_reservations(run_id,reserved_usd,settled_usd) VALUES(%s,0.8,0.031)",
                     (run_id,))
        for call, status in ((returned, "response_received"), (uncertain, "transport_failed"), (simulated, "response_received")):
            conn.execute("""INSERT INTO provider_call_attempts(run_id,call_id,call_attempt,node_attempt_id,reserved_at,
                estimated_upper_usd,settlement_status,call_kind,simulated,transport_started_at,transport_finished_at,
                transport_status) VALUES (%s,%s,1,%s,now(),0.02,'reserved_unknown_actual_cost','ocr',%s,now(),now(),%s)""",
                         (run_id, call, attempt, call == simulated, status))
    detail = _view(owner, route)
    assert detail["status"] == "failed"
    model_cny = legacy_usd_to_peak_cny(Decimal("0.031")) or Decimal(0)
    assert detail["semi_finished_costs"] == {
        "currency": "CNY",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
        "pricing_basis": "legacy_peak_conversion",
        "model_settled_usd": "0.031",
        "model_settled_cny": str(model_cny),
        "model_peak_cny": str(model_cny),
        "off_peak_saved_cny": "0",
        "cache_saved_cny": "0",
        "peak_calls": 0,
        "off_peak_calls": 0,
        "ocr_billed_pages": 1,
        "ocr_estimated_cny": "0.15",
        "ocr_reserved_cny": str(OCR_PAGE_PRICE_CNY * 2),
        "ocr_reserved_usd": "0.04",
        "ocr_unconfirmed_calls": 1,
        "total_settled_cny": str(model_cny + Decimal("0.15")),
    }
    assert detail["semi_finished_progress"]["ocr_source_title"] == "技术规范书.pdf"
    assert detail["semi_finished_progress"]["ocr_page"] == 10
    assert "receipt-canary" not in str(detail) and other.get(route).status_code == 404
    with _schema(db) as conn:
        conn.execute("UPDATE sdk_budget_reservations SET settled_usd=NULL WHERE run_id=%s", (run_id,))
    unsettled = _view(owner, route)["semi_finished_costs"]
    assert unsettled["model_settled_usd"] is None
    assert unsettled["model_settled_cny"] is None
    assert unsettled["model_peak_cny"] is None
    assert unsettled["off_peak_saved_cny"] is None
    assert unsettled["cache_saved_cny"] is None
    assert unsettled["total_settled_cny"] is None
    assert unsettled["pricing_basis"] == "unsettled"
    assert unsettled["ocr_billed_pages"] == 1 and unsettled["ocr_estimated_cny"] == "0.15"
    assert unsettled["ocr_reserved_cny"] == str(OCR_PAGE_PRICE_CNY * 2)


def test_sdk_reserves_once_under_shared_ceiling_without_dispatch(web, monkeypatch):
    from company_bid.platform import semi_finished_runner
    from company_bid.platform.db import Conflict
    from company_bid.platform.quotas import RunBudgetExceeded

    db, engine, _, _, app = web
    engine.backend = "deepseek"
    monkeypatch.setattr(semi_finished_runner, "sdk_configuration", lambda: {"version": "offline-test"})
    _, owner = _login(app, db)
    project = _project(owner)
    uploaded = _upload(owner, project, "tender.pdf", _pdf()).json()
    body = {"pipeline": "semi_finished_agent", "backend": "deepseek", "tender_input_id": uploaded["input_id"]}
    assert _command(owner, f"/projects/{project}/runs", body).status_code == 201
    claim = db.claim("test-reserve", 30)
    db.provider_ceiling = Decimal("0.21")
    db.reserve_standalone_ocr(uuid4().hex, Decimal("0.02"))
    with pytest.raises(RunBudgetExceeded):
        db.reserve_sdk_budget(claim, Decimal("0.20"))
    db.reserve_sdk_budget(claim, Decimal("0.18"))
    with pytest.raises(Conflict):
        db.reserve_sdk_budget(claim, Decimal("0.01"))
    with pytest.raises(RunBudgetExceeded):
        db.reserve_standalone_ocr(uuid4().hex, Decimal("0.02"))
    db.settle_sdk_budget(claim, Decimal("0.01"))
    db.settle_sdk_budget(claim, Decimal("0.01"))
    with pytest.raises(Conflict):
        db.settle_sdk_budget(claim, Decimal(0))
    db.reserve_standalone_ocr(uuid4().hex, Decimal("0.10"))
