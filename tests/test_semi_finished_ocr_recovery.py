"""Prove historical OCR recovery against the fenced PostgreSQL paid-call ledger."""

from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import socket
from threading import Thread
import time
from uuid import uuid4

import pytest

from company_bid import material_deepseek_ocr as official
from company_bid.material_ocr_quality import (SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3,
                                              SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4)
from company_bid.platform import semi_finished_runner as runner, tender_ocr
from company_bid.platform.tender_ocr_recovery import CONFIG_KEY, RECEIPT_SCHEMA, certify_origin
from company_bid.provider import ProviderFailure

from test_m2_platform import _command, _login, _project, _schema, _view, _worker, platform, web
from test_m3_platform import _upload
from test_semi_finished_ocr_page_overrides import (
    _cache, _capture_ref, _deterministic_sdk, _execute, _ledger, _selection, _stage, scanned_project,
)
from test_semi_finished_tender_ocr import _reply, _scan_pdf


@pytest.fixture(autouse=True)
def _offline_tender_role_classification(monkeypatch):
    from company_bid.platform import tender_file_roles

    original = tender_file_roles.classify_tender_bundle_roles

    def offline(files, **kwargs):
        kwargs["backend"] = "offline"
        return original(files, **kwargs)

    monkeypatch.setattr(tender_file_roles, "classify_tender_bundle_roles", offline)


def test_fenced_recovery_certifies_old_success_and_failure_before_first_unread_dispatch(web, monkeypatch, tmp_path):
    db, engine, _, _, app = web
    engine.backend = "deepseek"
    _, owner = _login(app, db)
    project = _project(owner)
    pdf = tmp_path / "scans.pdf"
    _scan_pdf(pdf, native=False, scans=3)
    upload = _upload(owner, project, "tender.pdf", pdf.read_bytes()).json()
    route = f"/projects/{project}/runs"
    body = {"pipeline": "semi_finished_agent", "backend": "deepseek", "tender_input_id": upload["input_id"]}
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "controlled-fixture-secret")
    monkeypatch.setattr(runner, "sdk_configuration", lambda: {"version": "fixture"})
    monkeypatch.setattr(runner._harness_module("preview"), "preflight_wps", lambda: None)
    wire_calls = []

    def wire(body, media, secret, timeout, *, guard):
        guard()
        wire_calls.append(1)
        if len(wire_calls) == 2:
            return _reply("<｜ref｜>header<｜/ref｜><｜box｜>[[146,36,183,36]]<｜/box｜>\n采购标识\n"
                          "<｜ref｜>text<｜/ref｜><｜box｜>[[50,200,700,600]]<｜/box｜>\n提交证明文件")
        return _reply("必须提交扫描页证明")

    monkeypatch.setattr(official, "_transport", wire)
    captured = []

    def stop_after_freeze(ctx, work, manifest, *args, **kwargs):
        captured.append(json.loads(Path(manifest["path"]).read_bytes()))
        raise ProviderFailure("FIXTURE_STOP_BEFORE_SDK")

    monkeypatch.setattr(runner, "_sdk_runner", stop_after_freeze)

    def run_job():
        admitted = _command(owner, route, body)
        assert admitted.status_code == 201, admitted.text
        assert _worker(db, engine).run_once()
        return _view(owner, f"{route}/{admitted.json()['run_id']}")

    with _historic_layout(monkeypatch, 1):
        origin = run_job()
    assert origin["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED" and len(wire_calls) == 2
    original_cache = list((engine.store.root / "tender-ocr-cache").rglob("p1-*.json"))
    assert len(original_cache) == 1
    old_receipt = original_cache[0].read_bytes()

    # Missing old success cache can be replaced by authentic original capture
    # bindings. The immutable response and actual dispatch are still mandatory.
    original_cache[0].unlink()
    admitted_recovery = []
    from company_bid.platform import tender_ocr_recovery

    def certify_before_paid(ctx, row, config, guard, **options):
        certs = certify_origin(ctx, row, config, guard, **options)
        admitted_recovery.extend((page, evidence[0]["origin_validation_status"]) for page, evidence in certs.items())
        assert len(wire_calls) == 2
        return certs

    monkeypatch.setattr(tender_ocr_recovery, "certify_origin", certify_before_paid)
    recovered = run_job()
    assert recovered["error_code"] == "FIXTURE_STOP_BEFORE_SDK"
    assert admitted_recovery == [(1, "passed"), (2, "failed")] and len(wire_calls) == 3
    assert not original_cache[0].exists()
    rows = json.loads(Path(captured[0]["tender_ocr"]["path"]).read_bytes())
    assert [row["page"] for row in rows] == [1, 2, 3]
    assert "提交证明文件" in rows[1]["text"]
    receipts = [json.loads(path.read_bytes()) for path in (engine.store.root / "tender-ocr-cache").rglob("p*-*.json")]
    assert sorted(r["key"]["page"] for r in receipts if r["schema_version"] == RECEIPT_SCHEMA) == [1, 2]
    assert tender_ocr.probe_tender_pdf(captured[0]["pdf"], engine.store)["cached_ocr_pages_count"] == 3
    with _schema(db) as connection:
        assert connection.execute("SELECT count(*) AS n FROM provider_call_attempts WHERE run_id=%s",
                                  (recovered["run_id"],)).fetchone()["n"] == 1

    # A paid old page with unavailable wire evidence must not fall through to
    # purchasing the page, even after all candidates had once been certified.
    raw = next((engine.store.root / "runs" / origin["run_id"] / "artifacts").glob("*-ocr-response-raw-*.bin"))
    raw.unlink()
    rejected = run_job()
    assert rejected["error_code"] == "SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID" and len(wire_calls) == 3
    assert old_receipt


@pytest.fixture
def recovery_http(scanned_project, tmp_path):
    """Serve the real route on loopback with an isolated M2 database."""
    import httpx
    import uvicorn
    from company_bid.platform.api import create_app
    from company_bid.platform.auth import new_password_hash

    case = scanned_project
    app = create_app(case.db, case.engine, staging_root=tmp_path / "http-staging",
                     session_secret=uuid4().hex + uuid4().hex, secure_cookies=False)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started and thread.is_alive()
            base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            username, password = "ocr_http_" + uuid4().hex, uuid4().hex
            case.db.create_user(username, new_password_hash(password), "member")
            with httpx.Client(base_url=base, headers={"Origin": base}, trust_env=False, timeout=20) as client:
                assert client.post("/auth/login", json={"username": username, "password": password}).status_code == 200
                case.owner = client
                case.project = _project(client)
                case.input = _http_upload(client, case.project, "主件扫描.pdf", case.pdf.read_bytes())
                yield case
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive(), "loopback API did not shut down"


def _http_upload(client, project, name, data):
    response = _upload(client, project, name, data)
    assert response.status_code == 201, response.text
    return response.json()


def _http_start(case, *attachments, key=None):
    return _command(case.owner, f"/projects/{case.project}/runs", {
        "pipeline": "semi_finished_agent",
        "backend": "deepseek",
        "tender_input_id": case.input["input_id"],
        "tender_attachment_input_ids": [attachment["input_id"] for attachment in attachments],
    }, key)


_P10_LAYOUT = (
    "<table>工程名称：待报价项目<tr><th>工程量</th><th>报价</th></tr><tr><td>36</td><td></td></tr></table>"
    "<table><caption>采购数量明细</caption><tr><th>数量</th><th>单位</th></tr><tr><td>200</td><td></td></tr></table>"
)


def _http_v3_origin(case, monkeypatch, tmp_path):
    annex_pdf = tmp_path / "annex.pdf"
    _scan_pdf(annex_pdf, native=False, scans=3)
    annex = _http_upload(case.owner, case.project, "附表扫描.pdf", annex_pdf.read_bytes())
    assert case.input["sha256"] != annex["sha256"]
    case.responses.extend(["主件第一页投标须知", "主件第二页资格证明", "附表第一页报价说明", _P10_LAYOUT])
    with _historic_layout(monkeypatch, 3):
        response = _http_start(case, annex)
        assert response.status_code == 201, response.text
        origin = response.json()["run_id"]
        detail = _execute(case, origin)
    assert detail["error_code"] == _OCR_FAILED
    assert len(case.calls) == 4 and not case.responses
    calls = _ledger(case, origin)
    requests = [case.engine.store.read_json(_capture_ref(case, origin, "request-" + call["call_id"]))
                for call in calls]
    assert [(row["identity"]["source_sha256"], row["identity"]["page"]) for row in requests] == [
        (case.input["sha256"], 1), (case.input["sha256"], 2), (annex["sha256"], 1), (annex["sha256"], 2),
    ]
    assert _validated_call(case, origin, calls[-1])["error_code"] == "MATERIAL_OCR_TABLE_INVALID"
    return annex_pdf, annex, origin, calls


def test_http_docx_main_discovers_v3_recovery_for_paid_pdf_attachment(recovery_http, monkeypatch):
    from docx import Document

    case = recovery_http
    annex = case.input
    case.responses.extend(["原扫描页需求说明", _P10_LAYOUT])
    with _historic_layout(monkeypatch, 3):
        first = _http_start(case)
        assert first.status_code == 201, first.text
        origin = first.json()["run_id"]
        assert _execute(case, origin)["error_code"] == _OCR_FAILED
    old_ref, old_calls, old_cache = case.db.state_ref(origin), _ledger(case, origin), _cache(case)
    assert len(old_calls) == len(case.calls) == 2 and not case.responses
    assert _validated_call(case, origin, old_calls[1])["error_code"] == "MATERIAL_OCR_TABLE_INVALID"

    main = Document()
    main.add_heading("安全服务询比采购文件", 1)
    main.add_paragraph("请结合官方招标附件核对报价范围并提交响应文件。")
    buffer = BytesIO()
    main.save(buffer)
    case.input = _http_upload(case.owner, case.project, "主件.docx", buffer.getvalue())
    frozen = _deterministic_sdk(monkeypatch)
    case.responses.append("扫描附件第三页仅首次购买")

    admitted = _http_start(case, annex)
    assert admitted.status_code == 201, admitted.text
    run_id = admitted.json()["run_id"]
    snapshot = case.engine.store.read_json(case.db.state_ref(run_id))
    assert snapshot["execution_config"][CONFIG_KEY] == {"origin_run_id": origin, "source_sha256": annex["sha256"]}
    detail = _execute(case, run_id)
    assert detail["status"] == "succeeded", detail

    [new_call] = _ledger(case, run_id)
    request = case.engine.store.read_json(_capture_ref(case, run_id, "request-" + new_call["call_id"]))
    assert (request["identity"]["source_sha256"], request["identity"]["page"]) == (annex["sha256"], 3)
    assert len(case.calls) == 3 and not case.responses
    [(frozen_run, transcript)] = frozen
    assert frozen_run == run_id
    assert [(row["source_sha256"], row["page"]) for row in transcript] == [(annex["sha256"], page) for page in (1, 2, 3)]
    assert [table["caption"] for table in transcript[1]["tables"]] == ["工程名称：待报价项目", "采购数量明细"]
    assert [row["response_sha256"] for row in transcript[:2]] == [
        _response_capture(case, origin, call)["raw_received_sha256"] for call in old_calls
    ]
    assert case.db.state_ref(origin) == old_ref and _ledger(case, origin) == old_calls
    assert {path: path.read_bytes() for path in old_cache} == old_cache


@pytest.mark.parametrize("scanned_project", [2], indirect=True)
def test_http_rolling_recovery_recovers_all_paid_pdf_pages_and_dispatches_only_unread(recovery_http, monkeypatch, tmp_path):
    case = recovery_http
    _, annex, origin, old_calls = _http_v3_origin(case, monkeypatch, tmp_path)
    new_pdf = tmp_path / "new-attachment.pdf"
    _scan_pdf(new_pdf, native=False, scans=1)
    new_source = _http_upload(case.owner, case.project, "新补充扫描.pdf", new_pdf.read_bytes())
    origin_ref = case.db.state_ref(origin)
    old_cache = _cache(case)
    raw_pages = [_response_capture(case, origin, call) for call in old_calls]
    frozen = _deterministic_sdk(monkeypatch)
    case.responses.extend(["采购附件第三页仅首次购买", "新增 PDF 第一次读取"])

    key = uuid4().hex
    admitted = _http_start(case, annex, new_source, key=key)
    assert admitted.status_code == 201, admitted.text
    run_id = admitted.json()["run_id"]
    replay = _http_start(case, annex, new_source, key=key)
    assert replay.status_code == 201 and replay.json()["run_id"] == run_id
    detail = _execute(case, run_id)
    assert detail["status"] == "succeeded", detail
    assert [f["role"] for f in sorted(detail["semi_finished_summary"]["files"], key=lambda f: f["role"])] == [
        "bid_docx", "issues_docx",
    ]
    for file in detail["semi_finished_summary"]["files"]:
        delivered = case.owner.get(file["download_url"])
        assert delivered.status_code == 200
        assert sha256(delivered.content).hexdigest() == file["sha256"]
    replay = _http_start(case, annex, new_source, key=key)
    assert replay.status_code == 201 and replay.json()["run_id"] == run_id
    assert not _worker(case.db, case.engine).run_once()
    assert len(case.calls) == 6 and not case.responses

    dispatches = _ledger(case, run_id)
    assert len(dispatches) == 2
    saved = [case.engine.store.read_json(_capture_ref(case, run_id, "request-" + row["call_id"])) for row in dispatches]
    assert [(row["identity"]["source_sha256"], row["identity"]["page"]) for row in saved] == [
        (annex["sha256"], 3), (new_source["sha256"], 1),
    ]
    assert all(row["estimated_upper_usd"] == tender_ocr.PAGE_RESERVE for row in dispatches)
    assert [_response_capture(case, origin, call) for call in old_calls] == raw_pages
    assert _ledger(case, origin) == old_calls and case.db.state_ref(origin) == origin_ref
    assert {p: p.read_bytes() for p in old_cache} == old_cache
    assert _ledger(case) == [*old_calls, *dispatches]
    [frozen_run] = frozen
    assert frozen_run[0] == run_id
    rows = frozen_run[1]
    ordered_keys = [
        (case.input["sha256"], 1), (case.input["sha256"], 2), (annex["sha256"], 1),
        (annex["sha256"], 2), (annex["sha256"], 3), (new_source["sha256"], 1),
    ]
    by_page = {(row["source_sha256"], row["page"]): row for row in rows}
    assert len(rows) == len(ordered_keys) and set(by_page) == set(ordered_keys)
    assert [by_page[key]["response_sha256"] for key in ordered_keys[:4]] == [
        row["raw_received_sha256"] for row in raw_pages
    ]
    restored_form = by_page[(annex["sha256"], 2)]
    assert [(t["caption"], t["headers"], t["row_count"], t["column_count"]) for t in restored_form["tables"]] == [
        ("工程名称：待报价项目", ["工程量", "报价"], 2, 2),
        ("采购数量明细", ["数量", "单位"], 2, 2),
    ]
    assert all(value in restored_form["text"] for value in ("36", "200", "报价", "单位"))
    recovery = case.engine.store.read_json(case.db.state_ref(run_id))["execution_config"][CONFIG_KEY]
    assert {source["source_sha256"] for source in recovery["sources"]} == {case.input["sha256"], annex["sha256"]}
    assert detail["semi_finished_summary"]["ocr_calls"] == 2

    # A deliberate new generation can use the completed current-policy OCR
    # cache as well. A second command key must not buy any page twice.
    warm = _http_start(case, annex, new_source)
    assert warm.status_code == 201 and warm.json()["run_id"] != run_id
    warm_id = warm.json()["run_id"]
    warm_detail = _execute(case, warm_id)
    assert warm_detail["status"] == "succeeded", warm_detail
    assert warm_detail["semi_finished_summary"]["ocr_calls"] == 0
    assert _ledger(case, warm_id) == [] and len(case.calls) == 6
    assert frozen[-1] == (warm_id, rows)


def test_http_v5_discovers_both_v3_and_v4_origins_without_any_new_dispatch(recovery_http, monkeypatch):
    case = recovery_http
    case.responses.extend(["第一页的有效原始转录", _P10_LAYOUT])
    with _historic_layout(monkeypatch, 3):
        first = _http_start(case).json()["run_id"]
        assert _execute(case, first)["error_code"] == _OCR_FAILED
    assert len(case.calls) == 2 and not case.responses

    case.responses.append("<table><tr><th>数量</th><th>报价</th><th>备注</th></tr>"
                          "<tr><td>36</td><td>1000</td></tr><tr><td>260</td><td></td><td></td></tr></table>")
    with _historic_layout(monkeypatch, 4):
        second = _http_start(case).json()["run_id"]
        assert _execute(case, second)["error_code"] == _OCR_FAILED
    assert len(case.calls) == 3 and not case.responses
    [short_row_call] = _ledger(case, second)
    failure = _validated_call(case, second, short_row_call)
    assert failure["error_code"] == "MATERIAL_OCR_TABLE_INVALID"
    assert failure["details"]["table_error_code"] == "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"

    old_cache = _cache(case)
    refs = [case.db.state_ref(origin) for origin in (first, second)]
    frozen = _deterministic_sdk(monkeypatch)
    admitted = _http_start(case)
    assert admitted.status_code == 201, admitted.text
    run_id = admitted.json()["run_id"]
    selected = case.engine.store.read_json(case.db.state_ref(run_id))["execution_config"][CONFIG_KEY]
    assert selected == {"source_sha256": case.input["sha256"], "origin_run_ids": sorted([first, second])}
    result = _execute(case, run_id)
    assert result["status"] == "succeeded" and result["semi_finished_summary"]["ocr_calls"] == 0
    assert _ledger(case, run_id) == [] and len(case.calls) == 3
    assert [case.db.state_ref(origin) for origin in (first, second)] == refs
    assert {path: path.read_bytes() for path in old_cache} == old_cache
    [(frozen_run, pages)] = frozen
    assert frozen_run == run_id and [page["page"] for page in pages] == [1, 2, 3]
    assert [page["response_sha256"] for page in pages] == [
        _response_capture(case, origin, call)["raw_received_sha256"]
        for origin in (first, second) for call in _ledger(case, origin)
    ]
    assert pages[-1]["tables"] == [{"table": 1, "row_count": 3, "column_count": 3, "blank_rows": 0,
                                    "headers": ["数量", "报价", "备注"]}]
    assert pages[-1]["text"] == "数量\t报价\t备注\n36\t1000\t\n260"
    assert pages[-1]["layout_findings"] == [
        {"code": "OCR_TABLE_TRAILING_CELLS_PADDED", "disposition": "verify_original_image", "region_index": 0,
         "table_index": 0, "row_index": 1, "first_padded_column": 2, "padded_cell_count": 1},
    ]


@pytest.mark.parametrize("scanned_project", [1], indirect=True)
@pytest.mark.parametrize("alternate", ["附件报价明细", ""])
def test_http_recovers_empty_rich_purchase_and_never_rebuys_either_mode(recovery_http, monkeypatch, tmp_path, alternate):
    from company_bid.platform import tender_ocr_recovery

    case = recovery_http
    path = tmp_path / "annex.pdf"
    _scan_pdf(path, native=False, scans=2)
    attachment = _http_upload(case.owner, case.project, "服务清单.pdf", path.read_bytes())
    case.responses.extend(["主件为本次采购须知", ""])
    authenticate = tender_ocr_recovery.authenticate_unread_attempt
    with _historic_layout(monkeypatch, 4), monkeypatch.context() as older:
        # The historic Worker captured and stopped at the failure without an alternate purpose.
        older.setattr(tender_ocr_recovery, "authenticate_unread_attempt", lambda *_: None)
        admitted = _http_start(case, attachment)
        assert admitted.status_code == 201, admitted.text
        old = admitted.json()["run_id"]
        assert _execute(case, old)["error_code"] == _OCR_FAILED
    assert tender_ocr_recovery.authenticate_unread_attempt is authenticate
    prior = _ledger(case, old)
    assert len(prior) == 2 and _validated_call(case, old, prior[1])["error_code"] == tender_ocr.TEXT_UNREADABLE
    saved = case.db.state_ref(old)
    freezes = _deterministic_sdk(monkeypatch)
    case.responses.extend([alternate, "附件后页核对事项"])
    admitted = _http_start(case, attachment)
    assert admitted.status_code == 201, admitted.text
    child = admitted.json()["run_id"]
    detail = _execute(case, child)
    assert detail["status"] == "succeeded", detail["error_code"]
    assert detail["semi_finished_summary"]["ocr_calls"] == 2
    calls = _ledger(case, child)
    assert len(calls) == 2 and len({record["call_id"] for record in [*prior, *calls]}) == 4
    request = case.engine.store.read_json(_capture_ref(case, child, "request-" + calls[0]["call_id"]))
    assert request["purpose"] == tender_ocr.TEXT_PURPOSE and request["identity"]["page"] == 1
    assert request["automatic_retry"] is request["local_fallback"] is False
    assert [record["purpose"] for record in case.calls] == [tender_ocr.RICH_PURPOSE, tender_ocr.RICH_PURPOSE,
                                                          tender_ocr.TEXT_PURPOSE, tender_ocr.RICH_PURPOSE]
    assert all(record["estimated_upper_usd"] == tender_ocr.PAGE_RESERVE for record in calls)
    _, pages = freezes[0]
    text_pages = [page for page in pages if page.get("purpose") == tender_ocr.TEXT_PURPOSE]
    if alternate:
        assert [page["text"] for page in text_pages] == [alternate]
    else:
        assert not text_pages
    assert any(page["text"] == "附件后页核对事项" for page in pages)

    admitted = _http_start(case, attachment)
    assert admitted.status_code == 201, admitted.text
    warm = admitted.json()["run_id"]
    detail = _execute(case, warm)
    assert detail["status"] == "succeeded", detail["error_code"]
    assert detail["semi_finished_summary"]["ocr_calls"] == 0 and _ledger(case, warm) == []
    assert freezes[1][1] == pages and len(case.calls) == 4 and not case.responses
    assert case.db.state_ref(old) == saved and _ledger(case, old) == prior


@pytest.mark.parametrize("scanned_project", [2], indirect=True)
@pytest.mark.parametrize("problem", ["foreign_project", "raw_mismatch", "missing_ledger", "missing_intent", "missing_cache"])
def test_http_recovery_blocks_unsafe_origin_without_new_dispatch(recovery_http, monkeypatch, tmp_path, problem):
    case = recovery_http
    annex_pdf, annex, origin, calls = _http_v3_origin(case, monkeypatch, tmp_path)
    old_ref = case.db.state_ref(origin)
    if problem == "foreign_project":
        case.project = _project(case.owner)
        case.input = _http_upload(case.owner, case.project, "主件扫描.pdf", case.pdf.read_bytes())
        annex = _http_upload(case.owner, case.project, "附表扫描.pdf", annex_pdf.read_bytes())
    elif problem == "raw_mismatch":
        ref = _response_capture(case, origin, calls[-1])["raw_response_ref"]
        case.engine.store.resolve(ref["path"]).write_bytes(b"{}")
    elif problem == "missing_intent":
        [intent] = [path for path, value in _cache(case).items()
                    if path.suffix == ".intent" and json.loads(value)["call_id"] == calls[-1]["call_id"]]
        intent.unlink()
    elif problem == "missing_cache":
        directory, = {path.parent for path, value in _cache(case).items()
                      if json.loads(value)["key"]["source_sha256"] == annex["sha256"]}
        for path in directory.iterdir():
            assert path.is_file()
            path.unlink()
        directory.rmdir()
    else:
        with _schema(case.db) as connection:
            connection.execute("DELETE FROM provider_call_attempts WHERE run_id=%s AND call_id=%s",
                               (origin, calls[2]["call_id"]))
    baseline, cache = _ledger(case), _cache(case)
    listed = _view(case.owner, f"/projects/{case.project}/runs")

    admitted = _http_start(case, annex)
    if problem == "raw_mismatch":
        assert admitted.status_code == 201, admitted.text
        rejected = _execute(case, admitted.json()["run_id"])
        assert rejected["status"] == "failed" and rejected["error_code"] == _RECOVERY_INVALID
        assert _ledger(case, rejected["run_id"]) == []
    else:
        assert admitted.status_code == 409, admitted.text
        assert admitted.json()["detail"] == "SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED"
        assert _view(case.owner, f"/projects/{case.project}/runs") == listed
        assert not _worker(case.db, case.engine).run_once()
    assert _ledger(case) == baseline and _cache(case) == cache
    assert case.db.state_ref(origin) == old_ref and len(case.calls) == 4 and not case.responses


_V1_COORDINATES = ("<｜ref｜>header<｜/ref｜><｜box｜>[[146,36,183,36]]<｜/box｜>\n采购标识\n"
                   "<｜ref｜>text<｜/ref｜><｜box｜>[[50,200,700,600]]<｜/box｜>\n提交证明文件")
_FORM_HEADERS = ["条目", "名称", "岗位", "数量", "证书", "备注"]
_V2_BLANK_FORM = ("<table><tr>" + "".join(f"<th>{value}</th>" for value in _FORM_HEADERS) + "</tr>"
                  + ("<tr>" + "<td></td>" * 6 + "</tr>") * 10 + "</table>")
_V2_REPETITION = "同一供应商不得重复递交同一份报价文件及其附件资料。" * 8
_OCR_FAILED = "SEMI_FINISHED_TENDER_OCR_FAILED"
_RECOVERY_INVALID = "SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"


@contextmanager
def _historic_layout(monkeypatch, version):
    """Dispatch synthetic historical runs while preserving explicit replay policies."""
    configuration, parse = tender_ocr.ocr_configuration, official.parse_response

    def historical_configuration(*, legacy=False, purpose="rich_layout_recognition", **options):
        if not legacy and not options:
            if version == 1:
                legacy = True
            else:
                options["version"] = version
        return configuration(legacy=legacy, purpose=purpose, **options)

    def historical_parse(*args, **kwargs):
        if (kwargs.get("operation") == "semi_finished_tender_ocr"
                and kwargs["options"]["purpose"] == "rich_layout_recognition" and "layout_policy" not in kwargs):
            if version == 1:
                kwargs.pop("operation")
            else:
                kwargs["layout_policy"] = {2: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2,
                                           3: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3,
                                           4: SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4}[version]
        return parse(*args, **kwargs)

    with monkeypatch.context() as history:
        history.setattr(tender_ocr, "ocr_configuration", historical_configuration)
        history.setattr(official, "parse_response", historical_parse)
        yield


def _validated_call(case, run, call):
    return case.engine.store.read_json(_capture_ref(case, run, "validation-" + call["call_id"]))


def _response_capture(case, run, call):
    return case.engine.store.read_json(_capture_ref(case, run, "response-" + call["call_id"]))


@pytest.mark.parametrize("scanned_project", [3], indirect=True)
def test_latest_policy_certifies_paid_v3_caption_failure_without_purchasing_it_again(scanned_project, monkeypatch):
    case = scanned_project
    case.responses.extend(["第一页的有效原始转录",
                           "<table>工程名称：待报价项目<tr><th>工程量</th><th>报价</th></tr>"
                           "<tr><td>36</td><td></td></tr></table>"])
    with _historic_layout(monkeypatch, 3):
        prior = _stage(case)
        assert _execute(case, prior)["error_code"] == _OCR_FAILED
    passed, failed = _ledger(case, prior)
    assert _validated_call(case, prior, failed)["error_code"] == "MATERIAL_OCR_TABLE_INVALID"
    assert len(case.calls) == 2
    prior_state = case.db.state_ref(prior)

    case.responses.append("只购买第三页")
    denied = _stage(case)
    assert _execute(case, denied)["error_code"] == "SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED"
    assert len(case.calls) == 2

    frozen = []

    def stop_at_sdk(_ctx, _work, binding, *args, **kwargs):
        manifest = json.loads(Path(binding["path"]).read_bytes())
        frozen.extend(json.loads(Path(manifest["tender_ocr"]["path"]).read_bytes()))
        raise ProviderFailure("FIXTURE_STOP_AT_SDK")

    monkeypatch.setattr(runner, "_sdk_runner", stop_at_sdk)
    recovery = {"origin_run_id": prior, "source_sha256": case.input["sha256"]}
    recovered = _stage(case, recovery=recovery)
    assert _execute(case, recovered)["error_code"] == "FIXTURE_STOP_AT_SDK"
    assert len(case.calls) == 3 and not case.responses
    [new_call] = _ledger(case, recovered)
    request = case.engine.store.read_json(_capture_ref(case, recovered, "request-" + new_call["call_id"]))
    assert request["identity"]["page"] == 3
    assert [row["page"] for row in frozen] == [1, 2, 3]
    assert frozen[0]["response_sha256"] == _response_capture(case, prior, passed)["raw_received_sha256"]
    assert frozen[1]["response_sha256"] == _response_capture(case, prior, failed)["raw_received_sha256"]
    assert frozen[1]["tables"] == [{"table": 1, "row_count": 2, "column_count": 2, "blank_rows": 0,
                                    "headers": ["工程量", "报价"], "caption": "工程名称：待报价项目"}]
    assert case.db.state_ref(prior) == prior_state


@pytest.mark.parametrize("scanned_project", [7], indirect=True)
def test_mixed_origins_replay_blank_form_and_both_text_overrides_without_repurchase(scanned_project, monkeypatch):
    case = scanned_project
    case.responses.extend(["第一物理页原始采购编号", _V1_COORDINATES])
    with _historic_layout(monkeypatch, 1):
        v1 = _stage(case)
        assert _execute(case, v1)["error_code"] == _OCR_FAILED
    v1_pass, v1_fail = _ledger(case, v1)
    assert _validated_call(case, v1, v1_fail)["error_code"] == "MATERIAL_OCR_COORDINATES_INVALID"

    singular_recovery = {"origin_run_id": v1, "source_sha256": case.input["sha256"]}
    with _historic_layout(monkeypatch, 2):
        case.responses.extend(["第三物理页原始报价说明", "length"])
        v2 = _stage(case, recovery=singular_recovery)
        assert _execute(case, v2)["error_code"] == _OCR_FAILED
        v2_pass, first_truncation = _ledger(case, v2)
        first = _selection(case, v2, first_truncation, page=4)

        case.responses.extend(["第四物理页现场记录表", "length"])
        v2_first = _stage(case, [first], parent=v2)
        assert _execute(case, v2_first)["error_code"] == _OCR_FAILED
        first_text, second_truncation = _ledger(case, v2_first)
        second = _selection(case, v2_first, second_truncation, page=5)

        case.responses.extend(["第五物理页投标人填报价", _V2_BLANK_FORM])
        v2_second = _stage(case, [first, second], parent=v2_first)
        assert _execute(case, v2_second)["error_code"] == _OCR_FAILED
        second_text, blank_form = _ledger(case, v2_second)

    assert [record["purpose"] for record in case.calls] == ["rich_layout_recognition"] * 4 + [
        "text_recognition", "rich_layout_recognition", "text_recognition", "rich_layout_recognition",
    ]
    for run, call in ((v2, first_truncation), (v2_first, second_truncation)):
        assert _validated_call(case, run, call)["error_code"] == "MATERIAL_OCR_OUTPUT_INCOMPLETE"
    assert _validated_call(case, v2_second, blank_form)["error_code"] == "MATERIAL_OCR_REPETITIVE_OUTPUT"
    blank_response = _response_capture(case, v2_second, blank_form)
    assert blank_response["http_status"] == 200
    [raw_page] = case.engine.store.read_json(blank_response["raw_response_ref"])["pages"]
    assert raw_page == {"index": 0, "text": _V2_BLANK_FORM, "finish_reason": "stop"}

    origins = [v2_second, v1, v2, v2_first]
    recovery = {"origin_run_ids": origins, "source_sha256": case.input["sha256"]}
    old_refs = {run: case.db.state_ref(run) for run in origins}
    old_cache = _cache(case)
    old_ledger = _ledger(case)
    case.responses.append("第七物理页首次读取")
    incomplete = _stage(case, [first, second], recovery={**recovery, "origin_run_ids": [v2_second, v2, v2_first]})
    assert _execute(case, incomplete)["error_code"] == _RECOVERY_INVALID
    assert _ledger(case) == old_ledger and _cache(case) == old_cache
    assert len(case.calls) == 8 and len(case.responses) == 1
    frozen = []

    def stop_at_sdk(ctx, _work, binding, *args, ocr_reserved, **kwargs):
        manifest = json.loads(Path(binding["path"]).read_bytes())
        transcript = Path(manifest["tender_ocr"]["path"]).read_bytes()
        assert sha256(transcript).hexdigest() == manifest["tender_ocr"]["sha256"]
        frozen.append((ctx.run_id, json.loads(transcript), ocr_reserved))
        raise ProviderFailure("FIXTURE_STOP_AT_SDK")

    monkeypatch.setattr(runner, "_sdk_runner", stop_at_sdk)
    upgraded = _stage(case, [first, second], recovery=recovery)
    assert _execute(case, upgraded)["error_code"] == "FIXTURE_STOP_AT_SDK"
    [new_call] = _ledger(case, upgraded)
    request = case.engine.store.read_json(_capture_ref(case, upgraded, "request-" + new_call["call_id"]))
    assert request["identity"]["page"] == 7
    assert len(case.calls) == 9 and not case.responses
    assert frozen[0][0] == upgraded and frozen[0][2] == Decimal("0.0015")
    rows = frozen[0][1]
    assert [row["page"] for row in rows] == list(range(1, 8))
    for index, run, call in ((0, v1, v1_pass), (2, v2, v2_pass), (3, v2_first, first_text), (4, v2_second, second_text)):
        accepted = _validated_call(case, run, call)["validated_output"]
        assert rows[index]["text"] == accepted["tender_ocr_response"]
        assert rows[index]["response_sha256"] == accepted["response_raw_sha256"]
    for row in rows[3:5]:
        assert row["purpose"] == "text_recognition" and row["rotate_cw"] == 90
        assert row["engine_fingerprint_sha256"] == tender_ocr.ocr_configuration(purpose="text_recognition")["engine_fingerprint_sha256"]
    assert "提交证明文件" in rows[1]["text"]
    assert all(value in rows[5]["text"] for value in ("条目", "名称", "备注"))
    assert rows[5]["tables"] == [
        {"table": 1, "row_count": 11, "column_count": 6, "blank_rows": 10, "headers": _FORM_HEADERS},
    ]
    assert all("tables" not in row for row in rows[:5] + rows[6:])
    assert rows[5]["response_sha256"] == blank_response["raw_received_sha256"]
    assert case.engine.store.read_json(case.db.state_ref(upgraded))["execution_config"][CONFIG_KEY] == {
        **recovery, "origin_run_ids": sorted(origins),
    }
    assert {path: path.read_bytes() for path in old_cache} == old_cache
    assert {run: case.db.state_ref(run) for run in origins} == old_refs
    assert _ledger(case) == [*old_ledger, new_call]

    warm = _stage(case, [first, second])
    assert _execute(case, warm)["error_code"] == "FIXTURE_STOP_AT_SDK"
    assert frozen[1] == (warm, rows, Decimal(0))
    assert _ledger(case, warm) == [] and len(case.calls) == 9


@pytest.mark.parametrize("scanned_project", [4], indirect=True)
def test_recovery_can_authorize_one_alternate_after_an_unread_v3_page_truncates(scanned_project, monkeypatch):
    case = scanned_project
    case.responses.extend(["首张授权资料", _V2_BLANK_FORM])
    with _historic_layout(monkeypatch, 2):
        old = _stage(case)
        assert _execute(case, old)["error_code"] == _OCR_FAILED
    assert len(_ledger(case, old)) == 2

    recovery = {"origin_run_ids": [old], "source_sha256": case.input["sha256"]}
    case.responses.extend(["第三页已读施工范围", "length"])
    first_current = _stage(case, recovery=recovery)
    assert _execute(case, first_current)["error_code"] == _OCR_FAILED
    current_success, current_truncation = _ledger(case, first_current)
    assert _validated_call(case, first_current, current_truncation)["error_code"] == "MATERIAL_OCR_OUTPUT_INCOMPLETE"

    frozen = []

    def stop_at_sdk(ctx, _work, binding, *args, ocr_reserved, **kwargs):
        manifest = json.loads(Path(binding["path"]).read_bytes())
        frozen.extend(json.loads(Path(manifest["tender_ocr"]["path"]).read_bytes()))
        assert ocr_reserved == Decimal("0.0015")
        raise ProviderFailure("FIXTURE_STOP_AT_SDK")

    monkeypatch.setattr(runner, "_sdk_runner", stop_at_sdk)
    case.responses.append("第四页旋转后签署格式")
    plan = [_selection(case, first_current, current_truncation, page=4)]
    repaired = _stage(case, plan, parent=first_current, recovery={**recovery, "origin_run_ids": [old, first_current]})
    assert _execute(case, repaired)["error_code"] == "FIXTURE_STOP_AT_SDK"
    [paid] = _ledger(case, repaired)
    request = case.engine.store.read_json(_capture_ref(case, repaired, "request-" + paid["call_id"]))
    assert request["identity"]["page"] == 4 and request["purpose"] == "text_recognition"
    assert [row["page"] for row in frozen] == [1, 2, 3, 4]
    assert frozen[2]["response_sha256"] == _response_capture(case, first_current, current_success)["raw_received_sha256"]
    assert frozen[3]["rotate_cw"] == 90 and frozen[3]["text"] == "第四页旋转后签署格式"
    assert len(case.calls) == 5 and not case.responses


@pytest.mark.parametrize("problem", ["real_repetition", "truncated", "missing_raw", "ledger", "standalone_duplicate", "wrong_project"])
def test_v3_recovery_rejects_unverifiable_v2_origins_without_spending(scanned_project, monkeypatch, problem):
    case = scanned_project
    reply = {"real_repetition": _V2_REPETITION, "truncated": "length"}.get(problem, _V2_BLANK_FORM)
    case.responses.extend(["必须提交承诺书", reply])
    with _historic_layout(monkeypatch, 2):
        origin = _stage(case)
        assert _execute(case, origin)["error_code"] == _OCR_FAILED
    first, failed = _ledger(case, origin)
    expected = "MATERIAL_OCR_OUTPUT_INCOMPLETE" if problem == "truncated" else "MATERIAL_OCR_REPETITIVE_OUTPUT"
    assert _validated_call(case, origin, failed)["error_code"] == expected
    if problem == "missing_raw":
        ref = _response_capture(case, origin, failed)["raw_response_ref"]
        case.engine.store.resolve(ref["path"]).unlink()
    elif problem == "ledger":
        with _schema(case.db) as connection:
            connection.execute("DELETE FROM provider_call_attempts WHERE run_id=%s AND call_id=%s", (origin, first["call_id"]))
    elif problem == "standalone_duplicate":
        case.db.reserve_standalone_ocr(failed["call_id"], tender_ocr.PAGE_RESERVE)
    project, upload = case.project, case.input
    if problem == "wrong_project":
        project = _project(case.owner)
        upload = _upload(case.owner, project, "same-bytes.pdf", case.pdf.read_bytes()).json()
        assert upload["sha256"] == case.input["sha256"]
    ledger, cache = _ledger(case), _cache(case)
    rejected = _stage(case, project=project, upload=upload,
                      recovery={"origin_run_ids": [origin], "source_sha256": upload["sha256"]})
    assert _execute(case, rejected, project=project)["error_code"] == _RECOVERY_INVALID
    assert _ledger(case) == ledger and _ledger(case, rejected) == []
    assert _cache(case) == cache and len(case.calls) == 2 and not case.responses
