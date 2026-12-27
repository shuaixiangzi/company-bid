"""Exercise per-page tender OCR recovery through PostgreSQL and a recorded wire fixture."""

from collections import deque
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

from PIL import Image
import pytest

from company_bid import material_deepseek_ocr as official
from company_bid.material_ocr_quality import (
    MATERIAL_OCR_QUALITY_VERSION,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4,
)
from company_bid.ocr import renderer_version
from company_bid.platform import semi_finished_runner as runner, tender_ocr
from company_bid.platform.db import Conflict
from company_bid.platform.library_m3 import Library
from company_bid.provider import ProviderFailure
from company_bid.storage import digest, json_bytes

from test_m2_platform import _login, _project, _schema, _view, _worker, platform, web
from test_m3_platform import _upload
from test_semi_finished_tender_ocr import _reply, _scan_pdf


@pytest.fixture(autouse=True)
def _offline_tender_role_classification(monkeypatch):
    from company_bid.platform import tender_file_roles

    original = tender_file_roles.classify_tender_bundle_roles

    def offline(files, **kwargs):
        kwargs["backend"] = "offline"
        return original(files, **kwargs)

    monkeypatch.setattr(tender_file_roles, "classify_tender_bundle_roles", offline)


_INVALID = "SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID"
_FAILED = "SEMI_FINISHED_TENDER_OCR_FAILED"
_TRUNCATED = "MATERIAL_OCR_OUTPUT_INCOMPLETE"
_RICH = "rich_layout_recognition"
_TEXT = "text_recognition"
_KEY = "semi_finished_ocr_page_overrides"


def test_frozen_policy_fingerprints_and_unchanged_text_override_identity():
    adapter = {"engine": "deepseek_ocr", "purpose": _RICH, "max_attempts": 1, "timeout_seconds": 90,
               "max_run_calls": 66, "max_run_usd": "0.10", "reserve_usd_per_page": "0.0015"}
    adapter["expected_engine_fingerprint"] = official.engine_fingerprint(adapter)
    identity = {"adapter": adapter["expected_engine_fingerprint"], "reading_version": "semi-finished-tender-ocr.v1",
                "quality_version": MATERIAL_OCR_QUALITY_VERSION, "renderer": renderer_version(), "dpi": 200}
    assert SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2 == "semi-finished-tender-layout.v2"
    assert SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3 == "semi-finished-tender-layout.v3"
    assert SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4 == "semi-finished-tender-layout.v4"
    assert SEMI_FINISHED_TENDER_LAYOUT_POLICY == "semi-finished-tender-layout.v5"
    assert tender_ocr.ocr_configuration(legacy=True) == {"adapter": adapter, "engine_fingerprint_sha256": digest(identity)}
    assert json_bytes(tender_ocr.ocr_configuration(version=2)) == json_bytes({
        "adapter": adapter,
        "engine_fingerprint_sha256": digest({**identity, "layout_policy": "semi-finished-tender-layout.v2"}),
    })
    assert json_bytes(tender_ocr.ocr_configuration(version=3)) == json_bytes({
        "adapter": adapter,
        "engine_fingerprint_sha256": digest({**identity, "layout_policy": "semi-finished-tender-layout.v3"}),
    })
    assert tender_ocr.ocr_configuration(version=4) == {
        "adapter": adapter, "engine_fingerprint_sha256": digest({**identity, "layout_policy": SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4}),
    }
    text_adapter = {**adapter, "purpose": _TEXT}
    text_adapter.pop("expected_engine_fingerprint")
    text_adapter["expected_engine_fingerprint"] = official.engine_fingerprint(text_adapter)
    identity["adapter"] = text_adapter["expected_engine_fingerprint"]
    expected = {
        "adapter": text_adapter, "engine_fingerprint_sha256": digest(identity),
    }
    assert tender_ocr.ocr_configuration(purpose=_TEXT) == expected
    assert tender_ocr.ocr_configuration(purpose=_TEXT, version=2) == expected


@pytest.fixture
def scanned_project(web, monkeypatch, tmp_path, request):
    db, engine, _, _, app = web
    engine.backend = "deepseek"
    actor, owner = _login(app, db)
    project = _project(owner)
    pdf = tmp_path / "scan.pdf"
    _scan_pdf(pdf, native=False, scans=getattr(request, "param", 3))
    uploaded = _upload(owner, project, "tender.pdf", pdf.read_bytes())
    assert uploaded.status_code == 201, uploaded.text
    responses, calls = deque(), []

    def wire(body, media, secret, _timeout, *, guard):
        guard()
        assert secret == "only-synthetic-ocr-key"
        assert secret.encode() not in body
        boundary = media.split("boundary=", 1)[1].encode()
        purpose_part, png_part = body.split(b"\r\n--" + boundary + b"\r\n", 1)
        purpose = purpose_part.rsplit(b"\r\n\r\n", 1)[1].decode()
        png = png_part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n--" + boundary + b"--\r\n")
        with Image.open(BytesIO(png)) as image:
            calls.append({"purpose": purpose, "png": png, "dimensions": image.size})
        assert responses, "unexpected purchase would have been dispatched"
        response = responses.popleft()
        if isinstance(response, Exception):
            raise response
        if response == "http":
            return 429, {}, b'{"error":{"code":"fixture-rate-limit"}}'
        if response == "length":
            return _reply("版式转录已截断", purpose, finish_reason="length")
        if response == "garbled":
            return _reply("\ufffd\ufffd不可用文本", purpose)
        return _reply(response, purpose)

    def no_sdk(*_args, **_kwargs):
        pytest.fail("Rejected OCR evidence unexpectedly reached the SDK boundary")

    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "only-synthetic-ocr-key")
    monkeypatch.setenv("COMPANY_BID_M3_MAX_OCR_PAGES", "5")
    monkeypatch.setattr(official, "_transport", wire)
    monkeypatch.setattr(runner, "sdk_configuration", lambda: {"version": "only-synthetic-sdk"})
    monkeypatch.setattr(runner, "_sdk_runner", no_sdk)
    monkeypatch.setattr(runner._harness_module("preview"), "preflight_wps", lambda: None)
    return SimpleNamespace(db=db, engine=engine, owner=owner, actor=actor["user_id"], project=project,
                           input=uploaded.json(), pdf=pdf, responses=responses, calls=calls)


def _stage(case, overrides=None, *, project=None, upload=None, pipeline="semi_finished_agent", backend="deepseek",
           parent=None, recovery=None):
    project = project or case.project
    selected = upload or case.input
    library = Library(case.db, case.engine.store.root)

    def freeze(connection):
        frozen = library.freeze_for_run(connection, case.actor, project, selected["input_id"], with_archive_cards=True)
        parameters = {"tender_ocr_page_overrides": overrides} if overrides is not None else {}
        if parent is not None:
            parameters["tender_ocr_parent_run_id"] = parent
        if recovery is not None:
            parameters["tender_ocr_recovery"] = recovery
        staged = case.engine.stage_new(frozen.initial_input, pipeline=pipeline, backend=backend, **parameters)
        return staged, lambda database, run_id: frozen.persist(database, project, run_id)

    revision = case.db.get_run(case.actor, project, parent)["revision"] if parent else None
    return case.db.create_run(case.actor, project, uuid4().hex,
                              digest([project, selected["input_id"], overrides, parent, recovery]),
                              stage_factory=freeze, expected_revision=revision)["run_id"]


def _execute(case, run_id, *, project=None):
    assert _worker(case.db, case.engine).run_once()
    return _view(case.owner, f"/projects/{project or case.project}/runs/{run_id}")


def _ledger(case, run_id=None):
    with _schema(case.db) as connection:
        if run_id is None:
            return connection.execute("SELECT * FROM provider_call_attempts ORDER BY reserved_at, call_id").fetchall()
        return connection.execute("SELECT * FROM provider_call_attempts WHERE run_id = %s ORDER BY reserved_at, call_id",
                                  (run_id,)).fetchall()


def _capture_ref(case, run_id, name):
    state = case.engine.store.read_json(case.db.state_ref(run_id))
    [captured] = [item for node in state["nodes"] for attempt in node["attempts"]
                  for item in attempt["captures"] if item["name"] == name and item["status"] == "captured"]
    return captured["ref"]


def _original(case, failure="length"):
    case.responses.extend(["必须提交营业执照", failure])
    origin = _stage(case)
    detail = _execute(case, origin)
    assert detail["error_code"] == _FAILED
    first, second = _ledger(case, origin)
    assert len(case.calls) == 2 and not case.responses, "the first failure must stop page 3"
    return origin, first, second


def _selection(case, origin, dispatch, *, page=2, rotate_cw=90, purpose=_TEXT):
    return {"source_sha256": case.input["sha256"], "page": page, "origin_run_id": origin,
            "origin_call_id": dispatch["call_id"], "rotate_cw": rotate_cw, "purpose": purpose}


def _cache(case):
    folder = case.engine.store.resolve("tender-ocr-cache")
    return {path: path.read_bytes() for path in folder.rglob("p*-*") if path.suffix in {".json", ".intent"}}


def _deterministic_sdk(monkeypatch):
    freezes = []

    def publish(ctx, work, binding, output, _harness, env, _budget, guard, deadline, *, credential, ocr_reserved,
                wps_available=True, wps_degraded_reason=None):
        assert credential == "only-synthetic-ocr-key"
        assert ocr_reserved >= Decimal(0)
        assert wps_available is True and wps_degraded_reason is None
        manifest = json.loads(Path(binding["path"]).read_bytes())
        transcript = Path(manifest["tender_ocr"]["path"]).read_bytes()
        assert manifest["tender_ocr"]["sha256"] == sha256(transcript).hexdigest()
        freezes.append((ctx.run_id, json.loads(transcript)))
        # Use the real deterministic draft, then provide only the receipt event the SDK normally bridges.
        command = [sys.executable, "-B", "-m", runner.__name__, "offline", str(runner.harness_dir()),
                   binding["path"], str(output)]
        result = runner.run_process(command, cwd=work, env={**env, "COMPANY_BID_OFFLINE_PROJECT_TITLE": "测试扫描招标"},
                                    stdout_path=work / "test-sdk.stdout", stderr_path=work / "test-sdk.stderr",
                                    guard=guard, deadline=deadline, gated=True)
        assert result == 0, (work / "test-sdk.stderr").read_text(encoding="utf-8")
        [release] = (output / "releases").iterdir()
        text = (release / "receipt.json").read_text(encoding="utf-8")
        mcp_result = {"content": [{"type": "text", "text": text}], "isError": False}
        (output / "tool-events.private.jsonl").write_text(json.dumps({"ok": True, "tool": "draft_publish",
            "result_sha256": sha256(json.dumps(mcp_result, ensure_ascii=False).encode()).hexdigest()}) + "\n", encoding="utf-8")
        return {"provider_calls": 0, "known_usage_calls": 0, "unknown_usage_calls": 0, "estimated_cost_usd": 0,
                "known_usage_cost_estimate_usd": 0, "unknown_reserved_usd": 0}

    monkeypatch.setattr(runner, "_sdk_runner", publish)

    def replace_wps_only(root, version):
        # The test exercises actual deterministic draft and the platform's
        # release/hash checks. Native WPS refresh has its own delivery tests.
        source = root / "releases" / version / "投标文件.docx"
        value = sha256(source.read_bytes()).hexdigest()
        return source, {"status": "fixture_no_wps", "source_sha256": value, "refreshed_sha256": value}

    monkeypatch.setattr(runner._harness_module("preview"), "certify_delivery", replace_wps_only)
    return freezes


def test_spends_only_on_rotated_page_and_unread_page_then_reuses_all(scanned_project, monkeypatch):
    case = scanned_project
    origin, passed, failed = _original(case)
    snapshot = case.db.state_ref(origin)
    captures = {name: _capture_ref(case, origin, name + "-" + failed["call_id"])
                for name in ("request", "response", "validation")}
    captured_bytes = {name: case.engine.store.read_bytes(ref) for name, ref in captures.items()}
    response = json.loads(captured_bytes["response"])
    raw_ref = response["raw_response_ref"]
    raw_bytes = case.engine.store.read_bytes(raw_ref)
    assert response["http_status"] == 200
    assert json.loads(captured_bytes["validation"])["error_code"] == _TRUNCATED
    assert json.loads(raw_bytes)["pages"][0]["finish_reason"] == "length"
    base_cache = _cache(case)
    assert len(base_cache) == 3
    assert {row["call_id"] for row in map(json.loads, base_cache.values())} == {passed["call_id"], failed["call_id"]}

    freezes = _deterministic_sdk(monkeypatch)
    selection = _selection(case, origin, failed)
    case.responses.extend(["开封记录包括合计和付款方式", "末页签署位置与递交说明"])
    repaired = _stage(case, [selection], parent=origin)
    outcome = _execute(case, repaired)
    assert outcome["status"] == "succeeded", outcome["error_code"]
    assert (outcome["parent_run_id"], outcome["fork_from_node"]) == (origin, "SEMI_FINISHED")
    assert outcome["semi_finished_summary"]["ocr_calls"] == 2
    assert [record["purpose"] for record in case.calls] == [_RICH, _RICH, _TEXT, _RICH]
    assert case.calls[2]["dimensions"] == case.calls[1]["dimensions"][::-1]
    with Image.open(BytesIO(case.calls[1]["png"])) as side, Image.open(BytesIO(case.calls[2]["png"])) as upright:
        assert side.transpose(Image.Transpose.ROTATE_270).tobytes() == upright.tobytes()
    rows = freezes[0][1]
    assert [row["page"] for row in rows] == [1, 2, 3]
    assert rows[1]["rotate_cw"] == 90 and "付款方式" in rows[1]["text"]
    assert rows[1]["rendered_png_sha256"] == sha256(case.calls[2]["png"]).hexdigest()
    assert rows[1]["engine_fingerprint_sha256"] == tender_ocr.ocr_configuration(purpose=_TEXT)["engine_fingerprint_sha256"]
    passed_response = case.engine.store.read_json(_capture_ref(case, origin, "response-" + passed["call_id"]))
    assert rows[0]["response_sha256"] == passed_response["raw_received_sha256"]
    repaired_state = case.engine.store.read_json(case.db.state_ref(repaired))
    assert repaired_state["execution_config"][_KEY] == [selection]
    completed = next(node for node in repaired_state["nodes"] if node["key"] == "SEMI_FINISHED")
    output = case.engine.store.read_json(completed["output_ref"])["data"]
    delivery = output["semi_finished_summary"]["bid_delivery"]
    assert delivery["status"] == "fixture_no_wps"
    captures_after = [c for n in repaired_state["nodes"] for a in n["attempts"] for c in a["captures"]]
    [audit_capture] = [c for c in captures_after if c["name"] == "semi-finished-ocr-page-overrides"]
    assert audit_capture["status"] == "captured"
    [audited_page] = case.engine.store.read_json(audit_capture["ref"])["pages"]
    assert audited_page["origin_call_id"] == failed["call_id"]
    assert audited_page["finish_reason"] == "length" and audited_page["ledger_table"] == "provider_call_attempts"
    assert audited_page["standalone_same_call_id_count"] == 0
    bid_download_verified = False
    for file in outcome["semi_finished_summary"]["files"]:
        content = case.owner.get(file["download_url"]).content
        assert sha256(content).hexdigest() == file["sha256"]
        with ZipFile(BytesIO(content)) as package:
            assert package.testzip() is None and "word/document.xml" in package.namelist()
            if file["sha256"] == delivery["delivered_sha256"]:
                assert "【待办-P2：核填投标人公司名称】".encode() in package.read("word/document.xml")
                bid_download_verified = True
    assert bid_download_verified
    assert len(outcome["semi_finished_summary"]["files"]) == 2

    repeated = _stage(case, [selection])
    repeat = _execute(case, repeated)
    assert repeat["status"] == "succeeded", repeat["error_code"]
    assert repeat["semi_finished_summary"]["ocr_calls"] == 0
    assert freezes[1][1] == rows and len(case.calls) == 4
    assert len(_ledger(case, repaired)) == 2 and _ledger(case, repeated) == []
    assert sum(row["estimated_upper_usd"] for row in _ledger(case)) == Decimal("0.0060")
    assert case.db.state_ref(origin) == snapshot
    assert {path: path.read_bytes() for path in base_cache} == base_cache
    assert case.engine.store.read_bytes(raw_ref) == raw_bytes
    assert {name: case.engine.store.read_bytes(ref) for name, ref in captures.items()} == captured_bytes
    initial = case.engine.store.read_json(repaired_state["initial_input_ref"])
    [tender] = [row for row in initial["manifest"]["sources"] if row["sha256"] == selection["source_sha256"]]
    probe = tender_ocr.probe_tender_pdf(tender, case.engine.store, page_overrides=[selection])
    assert probe == {"total_pages": 3, "native_text_pages": 0, "image_only_pages_count": 3,
                     "cached_ocr_pages_count": 3, "override_pages_count": 1, "cached_override_pages_count": 1}


@pytest.mark.parametrize("problem", ["passed", "other_page", "unknown_call", "other_source", "http", "garbled", "no_response"])
def test_rejects_a_call_without_matching_truncated_page_evidence(scanned_project, problem):
    case = scanned_project
    original_failure = {"http": "http", "garbled": "garbled",
                        "no_response": OSError("fixture transport interruption")}.get(problem, "length")
    origin, passed, failed = _original(case, original_failure)
    selection = _selection(case, origin, failed)
    if problem == "passed":
        selection = _selection(case, origin, passed, page=1)
    elif problem == "other_page":
        selection["page"] = 3
    elif problem == "unknown_call":
        selection["origin_call_id"] = uuid4().hex
    elif problem == "other_source":
        selection["source_sha256"] = "f" * 64
    count = len(_ledger(case))
    if problem == "other_source":
        with pytest.raises((ProviderFailure, Conflict), match=_INVALID):
            _stage(case, [selection])
    else:
        run_id = _stage(case, [selection])
        assert _execute(case, run_id)["error_code"] == _INVALID
        assert not _ledger(case, run_id)
    assert len(case.calls) == count == len(_ledger(case)) == 2


@pytest.mark.parametrize("corrupt", ["request", "response", "validation", "raw_response", "database_ledger", "standalone_duplicate"])
def test_rejects_corrupted_immutable_evidence_or_missing_dispatch(scanned_project, corrupt):
    case = scanned_project
    origin, _, failed = _original(case)
    selection = _selection(case, origin, failed)
    if corrupt == "database_ledger":
        with _schema(case.db) as connection:
            connection.execute("DELETE FROM provider_call_attempts WHERE run_id = %s AND call_id = %s",
                               (origin, failed["call_id"]))
    elif corrupt == "standalone_duplicate":
        case.db.reserve_standalone_ocr(failed["call_id"], tender_ocr.PAGE_RESERVE)
    else:
        name = "response" if corrupt == "raw_response" else corrupt
        ref = _capture_ref(case, origin, name + "-" + failed["call_id"])
        if corrupt == "raw_response":
            ref = case.engine.store.read_json(ref)["raw_response_ref"]
        case.engine.store.resolve(ref["path"]).write_bytes(b'{"forged":true}')
    run_id = _stage(case, [selection])
    assert _execute(case, run_id)["error_code"] == _INVALID
    assert len(case.calls) == 2 and not _ledger(case, run_id)


def test_rejects_cross_project_origin_even_with_identical_tender_bytes(scanned_project):
    case = scanned_project
    origin, _, failed = _original(case)
    other = _project(case.owner)
    upload = _upload(case.owner, other, "same-bytes.pdf", case.pdf.read_bytes()).json()
    assert upload["sha256"] == case.input["sha256"]
    run_id = _stage(case, [_selection(case, origin, failed)], project=other, upload=upload)
    assert _execute(case, run_id, project=other)["error_code"] == _INVALID
    assert len(case.calls) == 2 and _ledger(case, run_id) == []


def test_structural_errors_and_nonformal_backend_never_enter_the_queue(scanned_project):
    case = scanned_project
    valid = _selection(case, uuid4().hex, {"call_id": uuid4().hex})
    for selectors in ([{**valid, "rotate_cw": 0, "purpose": _RICH}], [{**valid, "rotate_cw": 45}],
                      [{**valid, "rotate_cw": True}], [{**valid, "page": 0}], [{**valid, "page": True}],
                      [{**valid, "origin_call_id": "invalid"}], [{**valid, "purpose": "other"}], [valid, valid]):
        with pytest.raises((ProviderFailure, Conflict), match=_INVALID):
            _stage(case, selectors)
    with pytest.raises((ProviderFailure, Conflict)):
        _stage(case, [valid], backend="offline")
    with pytest.raises((ProviderFailure, Conflict)):
        _stage(case, [valid], pipeline="automatic")
    assert _view(case.owner, f"/projects/{case.project}/runs") == []
    assert case.calls == _ledger(case) == []


def test_failed_override_intent_blocks_both_retries_and_unapproved_variants(scanned_project):
    case = scanned_project
    origin, _, failed = _original(case)
    selection = _selection(case, origin, failed)
    case.responses.append("length")
    first = _stage(case, [selection])
    assert _execute(case, first)["error_code"] == _FAILED
    frozen_intents = _cache(case)
    assert sum(p.suffix == ".intent" for p in frozen_intents) == 3
    assert [record["purpose"] for record in case.calls] == [_RICH, _RICH, _TEXT]

    repeated = _stage(case, [selection])
    assert _execute(case, repeated)["error_code"] == _FAILED
    variant = _stage(case, [{**selection, "rotate_cw": 180}])
    assert _execute(case, variant)["error_code"] == "SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED"
    [failed_override] = _ledger(case, first)
    chain = _stage(case, [_selection(case, first, failed_override, rotate_cw=180)])
    assert _execute(case, chain)["error_code"] == _INVALID
    assert len(case.calls) == 3 and _ledger(case, repeated) == _ledger(case, variant) == _ledger(case, chain) == []
    assert _cache(case) == frozen_intents


def test_all_overrides_are_authenticated_before_any_further_dispatch(scanned_project):
    case = scanned_project
    origin, _, failed = _original(case)
    first = _selection(case, origin, failed)
    unknown = {**first, "page": 3, "origin_call_id": uuid4().hex}
    rejected = _stage(case, [first, unknown])
    assert _execute(case, rejected)["error_code"] == _INVALID
    assert len(case.calls) == 2
    assert _ledger(case, rejected) == []


def test_multiple_plan_entries_keep_prior_override_and_only_buy_later_truncation(scanned_project, monkeypatch):
    case = scanned_project
    origin, _, failed = _original(case)
    first = _selection(case, origin, failed)
    case.responses.extend(["第二物理页经核实需签署", "length"])
    child = _stage(case, [first], parent=origin)
    assert _execute(case, child)["error_code"] == _FAILED
    first_repaired, late_failure = _ledger(case, child)
    assert len(case.calls) == 4

    second = _selection(case, child, late_failure, page=3, rotate_cw=180, purpose=_RICH)
    case.responses.append("第三物理页经核实需按时递交")
    freezes = _deterministic_sdk(monkeypatch)
    recovered = _stage(case, [second, first], parent=child)
    outcome = _execute(case, recovered)
    assert outcome["status"] == "succeeded", outcome["error_code"]
    assert outcome["parent_run_id"] == child
    assert outcome["semi_finished_summary"]["ocr_calls"] == 1
    rows = freezes[0][1]
    assert [row.get("rotate_cw", 0) for row in rows] == [0, 90, 180]
    first_repaired_response = case.engine.store.read_json(_capture_ref(case, child, "response-" + first_repaired["call_id"]))
    assert rows[1]["response_sha256"] == first_repaired_response["raw_received_sha256"]
    assert [call["purpose"] for call in case.calls] == [_RICH, _RICH, _TEXT, _RICH, _RICH]
    assert len(_ledger(case, recovered)) == 1


def test_verified_override_still_requires_unspent_ocr_budget(scanned_project, monkeypatch):
    case = scanned_project
    origin, _, failed = _original(case)
    original_cache = _cache(case)
    monkeypatch.setenv("COMPANY_BID_M3_MAX_OCR_PAGES", "0")
    blocked = _stage(case, [_selection(case, origin, failed)])
    assert _execute(case, blocked)["error_code"] == "SEMI_FINISHED_OCR_BUDGET_EXCEEDED"
    assert len(case.calls) == 2 and not _ledger(case, blocked)
    assert _cache(case) == original_cache


def test_authenticated_override_receipt_cannot_be_reused_with_a_different_intent(scanned_project, monkeypatch):
    case = scanned_project
    origin, _, failed = _original(case)
    plan = [_selection(case, origin, failed)]
    case.responses.extend(["技术说明需单独签署", "封底采购人确认栏"])
    reserved = []

    def stop_at_sdk_boundary(_ctx, _work, manifest, *_args, ocr_reserved, **_kwargs):
        data = json.loads(Path(manifest["path"]).read_bytes())
        transcript = Path(data["tender_ocr"]["path"]).read_bytes()
        assert sha256(transcript).hexdigest() == data["tender_ocr"]["sha256"]
        reserved.append(ocr_reserved)
        raise ProviderFailure("FIXTURE_STOP_AT_SDK")

    monkeypatch.setattr(runner, "_sdk_runner", stop_at_sdk_boundary)
    purchased = _stage(case, plan)
    assert _execute(case, purchased)["error_code"] == "FIXTURE_STOP_AT_SDK"
    [rotated] = [path for path, contents in _cache(case).items() if path.suffix == ".intent"
                 and json.loads(contents)["run_id"] == purchased
                 and json.loads(contents)["key"]["page"] == 2]
    receipt = rotated.with_suffix(".json")
    original_receipt = receipt.read_bytes()
    intent = json.loads(rotated.read_bytes())
    assert intent["call_id"] == json.loads(original_receipt)["call_id"]
    receipt.unlink()
    restored = _stage(case, plan)
    assert _execute(case, restored)["error_code"] == "FIXTURE_STOP_AT_SDK"
    assert reserved == [Decimal("0.0030"), Decimal(0)] and _ledger(case, restored) == []
    assert receipt.read_bytes() == original_receipt

    rotated.write_bytes(json_bytes({**intent, "call_id": uuid4().hex}))

    denied = _stage(case, plan)
    assert _execute(case, denied)["error_code"] == "SEMI_FINISHED_TENDER_OCR_LEDGER_INVALID"
    assert not _ledger(case, denied) and len(case.calls) == 4 and len(reserved) == 2
    assert receipt.read_bytes() == original_receipt
