from contextlib import nullcontext
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from docx import Document
from PIL import Image
import pytest
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from company_bid.platform import semi_finished_runner as runner
from company_bid.platform.quotas import RunBudget
from company_bid.platform.semi_finished_process import run_process
from company_bid.provider import ProviderFailure
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import LocalStore


@pytest.mark.parametrize("exit_code", [0, 7])
def test_admitted_child_exit_code_survives_stdin_closing_before_last_heartbeat(tmp_path, exit_code):
    child = (
        "import os,sys,time; assert os.read(sys.stdin.fileno(),1)==b'1'; "
        "os.close(sys.stdin.fileno()); time.sleep(0.6); sys.exit(int(sys.argv[1]))"
    )
    environment = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    command = [sys._base_executable, "-B", "-c", child, str(exit_code)]
    stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
    rc = run_process(command, cwd=tmp_path, env=environment, stdout_path=stdout, stderr_path=stderr,
                     guard=lambda: None, deadline=time.monotonic() + 15, gated=True)
    assert rc == exit_code, stderr.read_bytes()


def _source(path, identifier, kind="tender"):
    return {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest(),
            "source_id": identifier, "title": path.name, "kind": kind, "locator": "original"}


def _pdf(path, text, scanned=False):
    canvas = Canvas(str(path))
    canvas.drawString(72, 700, text)
    canvas.showPage()
    if scanned:
        image = ImageReader(Image.new("RGB", (320, 420), (80, 100, 110)))
        canvas.drawImage(image, 40, 40, 480, 660)
        canvas.drawString(280, 20, "2")
        canvas.showPage()
    canvas.save()


def _docx():
    word = Document()
    table = word.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Official field"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Bidder"
    output = BytesIO()
    word.save(output)
    return output.getvalue()


def _run(tmp_path, manifest):
    engine = Executor(tmp_path, [NodeSpec("SEMI_FINISHED", runner.runner_fingerprint(), runner.run_semi_finished)],
                      {"platform_model_backend": "offline"})
    run_id = engine.create_run({"manifest": manifest})
    return engine, engine.execute(run_id)


def _manifest(root, main, extra=()):
    profile = root / "company.json"
    profile.write_text("{}", encoding="utf-8")
    rows = [_source(main, "tender-primary"), _source(profile, "profile", "manual_input"), *extra]
    return {
        "project": {"project_id": "project", "name": "Synthetic procurement", "source_refs": ["tender-primary"]},
        "company": {"company_id": "company", "name": "Synthetic company", "source_refs": ["profile"]},
        "sources": rows,
        "source_roles": {row["source_id"]: "tender" if row["kind"] == "tender"
                         else "project_supplement" if row["source_id"] == "project-supplement-extra"
                         else "provenance_only" for row in rows},
        "facts": [{"fact_id": "profile-company_name", "label": "公司名称",
                   "value": "Synthetic company", "source_refs": ["profile"]}],
        "preparation_note": "Synthetic fixture",
    }


def test_offline_uses_the_live_publish_path_with_distinct_frozen_attachments(tmp_path):
    original = tmp_path / "native.pdf"
    _pdf(original, "Tender primary text")
    main = tmp_path / "tender.pdf"
    with original.open("rb") as stream, main.open("wb") as output:
        writer = PdfWriter(clone_from=PdfReader(stream))
        writer.add_attachment("official.docx", _docx())
        writer.write(output)
    manual = tmp_path / "clarification.pdf"
    _pdf(manual, "Clarification native text")
    omitted = tmp_path / "attachment.xlsx"
    omitted.write_bytes(b"opaque optional input")
    manifest = _manifest(tmp_path, main, [_source(manual, "project-supplement-extra", "manual_input"),
                                         _source(omitted, "project-supplement-opaque", "manual_input")])
    engine, state = _run(tmp_path, manifest)
    assert state["status"] == "succeeded"
    result = engine.store.read_json(state["nodes"][0]["output_ref"])["data"]
    assert set(result["files"]) == {"bid_docx", "issues_docx"}
    stats = result["semi_finished_summary"]
    assert stats["priority_counts"] == dict.fromkeys(("P0", "P1", "P2", "P3"), 1) | {"P2": 2}
    assert stats["guardrail_status"] == "passed"
    original = sha256(engine.store.read_bytes(result["files"]["bid_docx"])).hexdigest()
    assert stats["bid_delivery"] == {"status": "offline_original", "source_sha256": original,
                                     "delivered_sha256": original}
    assert stats["provider_calls"] == stats["ocr_calls"] == stats["claim_review_calls"] == stats["estimated_cost_usd"] == 0
    assert stats["unread_supplement_count"] == 1
    bid = Document(BytesIO(engine.store.read_bytes(result["files"]["bid_docx"])))
    assert any("Official field" in table.cell(0, 0).text for table in bid.tables)
    assert not list(tmp_path.rglob("provider-calls.jsonl"))
    frozen = next(tmp_path.glob("dsh/*/manifest.private.local.json"))
    mcp = json.loads(frozen.read_bytes())
    assert mcp["pdfs"][0]["role"] == "project_supplement"
    assert mcp["docx"][0]["parent_id"] == "tender-primary"
    knowledge = runner.import_module("deepseek_harness.knowledge").Knowledge(frozen)
    assert "Clarification native text" in knowledge._page_view(1, source_id="project-supplement-extra")[0]["text"]


def test_native_only_tender_stops_on_an_image_only_page_even_after_valid_text(tmp_path):
    fixture = tmp_path / "mixed.pdf"
    _pdf(fixture, "Native first page", scanned=True)
    _, state = _run(tmp_path, _manifest(tmp_path, fixture))
    assert state["status"] == "failed"
    assert state["error_code"] == "SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED"
    assert not list(tmp_path.rglob("releases"))


def test_sdk_tighter_frozen_limit_and_durable_single_intent(tmp_path, monkeypatch):
    budget = RunBudget.from_dict({"max_model_calls": 3, "max_ocr_pages": 0,
                                 "max_estimated_usd": "0.042", "max_execution_seconds": 30})
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    calls = []

    def child(command, **options):
        calls.append(command)
        if len(calls) == 1:
            assert options["gated"]
            assert options["env"]["COMPANY_BID_DEEPSEEK_API_KEY"] == "test-local-only"
            assert "--enable-claim-review" not in command and "--enable-mcp-ocr" not in command
            return 0
        assert "COMPANY_BID_DEEPSEEK_API_KEY" not in options["env"]
        options["stdout_path"].write_text(json.dumps({
            "reconciled": True, "over_reservation": False, "completed_turn": True,
            "estimated_cost_usd": 0.015, "maximum_admission_usd": 0.04, "provider_calls": 2,
            "known_usage_calls": 2, "unknown_usage_calls": 0,
            "unstarted_reservations": 0, "budget_stop_reason": None,
        }), encoding="utf-8")
        return 0

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "test-local-only")
    run_id = uuid4().hex
    store = LocalStore(tmp_path)
    store.run_dir(run_id).mkdir(parents=True)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), run_id=run_id,
                          attempt_id="attempt-one", execution_config={"semi_finished_sdk": sdk})
    work = tmp_path / "first"
    work.mkdir()
    assert runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                              {}, budget, lambda: None, time.monotonic() + 15)["provider_calls"] == 2
    meter = json.loads((work / "meter-config.private.json").read_bytes())
    assert meter["max_calls"] == 3 and meter["limit_nanos"] == 42_000_000
    new_work = tmp_path / "second"
    new_work.mkdir()
    ctx.attempt_id = "attempt-two"
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_SDK_ALREADY_ATTEMPTED"):
        runner._sdk_runner(ctx, new_work, {"path": "manifest.json"}, new_work / "draft",
                           runner.harness_dir(), {}, budget, lambda: None, time.monotonic() + 15)
    assert len(calls) == 2
    assert b"test-local-only" not in (store.run_dir(run_id) / "semi-finished-sdk-intent.private.json").read_bytes()


@pytest.mark.parametrize("uncertain", [
    {"unknown_usage_calls": 1},
    {"unstarted_reservations": 1},
    {"budget_stop_reason": "unknown_dispatched_usage"},
    {"maximum_admission_usd": 1.001},
    {"unknown_usage_calls": 4, "ambiguous_transient_calls": 4, "transient_retry_calls": 4},
])
def test_sdk_aborts_before_publication_when_settlement_is_uncertain(tmp_path, monkeypatch, uncertain):
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    store = LocalStore(tmp_path)
    run_id = uuid4().hex
    store.run_dir(run_id).mkdir(parents=True)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), run_id=run_id,
                          attempt_id="attempt-one", execution_config={"semi_finished_sdk": sdk})
    work = tmp_path / "sdk-work"
    work.mkdir()

    def child(_command, **options):
        if not options.get("gated"):
            options["stdout_path"].write_text(json.dumps({
                "reconciled": True, "over_reservation": False, "completed_turn": True,
                "estimated_cost_usd": 0.015, "maximum_admission_usd": 0.04, "provider_calls": 2, "known_usage_calls": 2,
                "unknown_usage_calls": 0, "unstarted_reservations": 0, "budget_stop_reason": None,
                **uncertain,
            }), encoding="utf-8")
        return 0

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_SDK_LEDGER_INVALID"):
        runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                           {}, RunBudget(), lambda: None, time.monotonic() + 15, credential="synthetic-only")
    assert json.loads((work / "settlement.private.json").read_bytes()).items() >= uncertain.items()
    assert json.loads((work / "settlement-conservative.private.json").read_bytes())["status"] == "run_ceiling_retained"


def test_sdk_accepts_bounded_transient_retry_under_one_dollar_ceiling(tmp_path, monkeypatch):
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    store = LocalStore(tmp_path)
    run_id = uuid4().hex
    store.run_dir(run_id).mkdir(parents=True)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), run_id=run_id,
                          attempt_id="attempt-one", execution_config={"semi_finished_sdk": sdk})
    work = tmp_path / "sdk-retry-ok"
    work.mkdir()

    def child(_command, **options):
        if not options.get("gated"):
            options["stdout_path"].write_text(json.dumps({
                "reconciled": True, "over_reservation": False, "completed_turn": True,
                "estimated_cost_usd": 0.42, "maximum_admission_usd": 0.85, "provider_calls": 46,
                "known_usage_calls": 44, "unknown_usage_calls": 1,
                "unbilled_transient_calls": 1, "ambiguous_transient_calls": 1, "transient_retry_calls": 2,
                "in_flight_calls": 0, "unreserved_calls": 0, "unstarted_reservations": 0,
                "budget_stop_reason": None, "ledger_mismatch": False,
            }), encoding="utf-8")
        return 0

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    summary = runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                                 {}, RunBudget(), lambda: None, time.monotonic() + 15, credential="synthetic-only")
    assert summary["estimated_cost_usd"] == 0.42
    meter = json.loads((work / "meter-config.private.json").read_bytes())
    assert meter["limit_nanos"] == 1_000_000_000
    assert meter["max_transient_failures"] == 3


@pytest.mark.parametrize(("stop_reason", "turn_error", "ledger_state", "expected_code"), [
    (stop, None, state, error)
    for stop, error in [
        ("cost_limit", "SEMI_FINISHED_SDK_BUDGET_EXHAUSTED"),
        ("call_limit", "SEMI_FINISHED_SDK_CALL_LIMIT"),
        ("wall_clock", "SEMI_FINISHED_TIME_LIMIT"),
        ("transient_retry_limit", "SEMI_FINISHED_SDK_RETRY_EXHAUSTED"),
        ("publish_limit", "SEMI_FINISHED_SDK_PUBLISH_LIMIT"),
        ("publish_internal_error", "SEMI_FINISHED_SDK_INTERNAL_TOOL_ERROR"),
        ("input_context_limit", "SEMI_FINISHED_SDK_CONTEXT_LIMIT"),
    ]
    for state in ("unreconciled", "unknown_usage", "known_usage", "in_flight")
] + [
    (None, "MALFORMED_RESPONSE", "unreconciled", "SEMI_FINISHED_SDK_MALFORMED_RESPONSE"),
    (None, "RATE_LIMIT", "unreconciled", "SEMI_FINISHED_SDK_RETRY_EXHAUSTED"),
    (None, "QUOTA", "unreconciled", "SEMI_FINISHED_SDK_PROVIDER_QUOTA"),
])
def test_sdk_classifies_operational_failures_and_settles_only_verified_bounded_stops(
    tmp_path, monkeypatch, stop_reason, turn_error, ledger_state, expected_code,
):
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    store = LocalStore(tmp_path)
    run_id = uuid4().hex
    store.run_dir(run_id).mkdir(parents=True)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), run_id=run_id,
                          attempt_id="attempt-one", execution_config={"semi_finished_sdk": sdk})
    budget_events = []
    store.claim = object()
    store.quota = SimpleNamespace(db=SimpleNamespace(
        reserve_sdk_budget=lambda claim, cost: budget_events.append(("reserved", claim, cost)),
        settle_sdk_budget=lambda claim, cost: budget_events.append(("settled", claim, cost)),
    ))
    work = tmp_path / f"sdk-err-{expected_code.lower()}"
    work.mkdir()

    uncertainty = int(ledger_state == "unknown_usage")

    def child(_command, **options):
        if not options.get("gated"):
            options["stdout_path"].write_text(json.dumps({
                "reconciled": ledger_state != "unreconciled", "over_reservation": False, "completed_turn": False,
                "estimated_cost_usd": 0.14, "maximum_admission_usd": 0.25, "provider_calls": 44,
                "known_usage_calls": 44 - uncertainty, "unknown_usage_calls": uncertainty,
                "ambiguous_transient_calls": uncertainty, "transient_retry_calls": uncertainty,
                "in_flight_calls": int(ledger_state == "in_flight"), "unreserved_calls": 0,
                "unstarted_reservations": 0, "budget_stop_reason": stop_reason, "ledger_mismatch": False,
                "turn_error_code": turn_error,
            }), encoding="utf-8")
        return 1 if options.get("gated") else 0

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    monkeypatch.setattr(runner, "work_slot", lambda *_args, **_options: nullcontext())
    error = "SEMI_FINISHED_SDK_LEDGER_INVALID" if ledger_state == "in_flight" else expected_code
    with pytest.raises(ProviderFailure, match=error):
        runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                           {}, RunBudget(), lambda: None, time.monotonic() + 15, credential="synthetic-only")
    expected_budget = [("reserved", store.claim, Decimal("1.00"))]
    conservative = work / "settlement-conservative.private.json"
    if stop_reason and ledger_state == "known_usage":
        expected_budget.append(("settled", store.claim, Decimal("0.14")))
        assert not conservative.exists()
    else:
        assert json.loads(conservative.read_bytes())["status"] == "run_ceiling_retained"
    assert budget_events == expected_budget


def test_run_sdk_profile_enables_bounded_retry_for_malformed_and_stream_errors(tmp_path):
    sdk = runpy.run_path(str(runner.harness_dir() / "runner/run_sdk.py"))
    args = SimpleNamespace(
        platform_budget=tmp_path / "budget.json",
        enable_mcp_ocr=False,
        enable_claim_review=False,
        mcp_namespace="bid",
        mcp_command="python",
        mcp_arg=["server.py"],
    )
    overlay = sdk["profile_setup"](args, tmp_path).decode("utf-8")
    assert "mode: normal" in overlay
    assert "maxRetries: 2" in overlay
    assert "- MALFORMED_RESPONSE" in overlay
    assert "- STREAM_CLOSED" in overlay


@pytest.mark.parametrize(("sdk_matches", "max_calls", "error"), [
    (False, 1, "SEMI_FINISHED_SDK_CONFIGURATION_CHANGED"),
    (True, 0, "SEMI_FINISHED_SDK_BUDGET_EXHAUSTED"),
    (True, 1, "SEMI_FINISHED_SDK_CREDENTIAL_UNAVAILABLE"),
])
def test_sdk_preflight_stops_before_tender_freeze(tmp_path, monkeypatch, sdk_matches, max_calls, error):
    sdk = {"node": "synthetic"}
    config = {"platform_model_backend": "deepseek", "semi_finished_sdk": sdk if sdk_matches else {},
              "platform_budget": RunBudget(max_model_calls=max_calls).as_dict()}
    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), execution_config=config)
    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.delenv("COMPANY_BID_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("COMPANY_BID_SEMI_FINISHED_KEY_FILE", raising=False)

    def unexpected_freeze(*_args, **_kwargs):
        pytest.fail("SDK preflight should run before any OCR dispatch")

    monkeypatch.setattr(runner, "freeze_inputs", unexpected_freeze)
    with pytest.raises(ProviderFailure, match=error):
        runner.run_semi_finished(ctx, {})


def test_wps_preflight_stops_before_freeze_when_strict_required(tmp_path, monkeypatch):
    from company_bid.platform import semi_finished_progress

    ctx = SimpleNamespace(executor=SimpleNamespace(store=LocalStore(tmp_path)),
                          execution_config={"platform_model_backend": "deepseek"},
                          run_id="a" * 32, attempt_id="b" * 32)
    preview = runner._harness_module("preview")
    monkeypatch.setenv("COMPANY_BID_WPS_REQUIRED", "1")
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda ctx: None)
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic")
    monkeypatch.setattr(runner, "freeze_inputs", lambda *args, **kwargs: pytest.fail("Tender freeze was attempted"))
    monkeypatch.setattr(runner, "_sdk_runner", lambda *args, **kwargs: pytest.fail("SDK processing was attempted"))
    milestones = []
    monkeypatch.setattr(semi_finished_progress, "write_milestone", lambda *args, **kwargs: milestones.append(kwargs))

    def preflight():
        raise preview.PreviewError("test-only detail", refresh_error_reason="wps_com_elevated_hkcu_blocked")

    monkeypatch.setattr(preview, "preflight_wps", preflight)
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_REFRESH_PREFLIGHT_FAILED"):
        runner.run_semi_finished(ctx, {})
    assert len(milestones) == 1
    assert milestones[0]["phase"] == "failed"
    assert milestones[0]["refresh_error_reason"] == "wps_com_elevated_hkcu_blocked"
    assert "test-only detail" not in milestones[0]["detail"]


def test_wps_preflight_degrades_gracefully_by_default_when_node_offline(tmp_path, monkeypatch):
    from company_bid.platform import semi_finished_progress

    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(
        executor=SimpleNamespace(store=store),
        execution_config={"platform_model_backend": "deepseek"},
        run_id="a" * 32,
        attempt_id="b" * 32,
        store_bytes=lambda name, blob, media: {"path": name, "sha256": sha256(blob).hexdigest()},
    )
    preview = runner._harness_module("preview")
    monkeypatch.delenv("COMPANY_BID_WPS_REQUIRED", raising=False)
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda ctx: None)
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic")
    monkeypatch.setattr(preview, "preflight_wps", lambda: (_ for _ in ()).throw(
        preview.PreviewError("remote unreachable", refresh_error_reason="wps_remote_unreachable")
    ))
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps({"unread_supplements": []}), encoding="utf-8")
    ocr = dict.fromkeys(("ocr_calls", "ocr_cache_hits", "simulated_ocr_calls", "simulated_ocr_cache_hits",
                         "native_text_pages", "pua_symbol_pages", "pua_symbol_count", "blank_pages", "unread_native_pages",
                         "ocr_read_pages", "ocr_unread_pages", "project_pages_total", "project_ocr_total"), 0)
    monkeypatch.setattr(runner, "freeze_inputs", lambda *args, **kwargs: ({"path": str(manifest_file), "sha256": "a" * 64}, "样例", ocr))
    monkeypatch.setattr(runner, "ocr_run_reserve", lambda ctx: Decimal(0))
    seen_sdk_flags = {}

    def fake_sdk(*args, **kwargs):
        seen_sdk_flags["wps_available"] = kwargs.get("wps_available")
        seen_sdk_flags["wps_degraded_reason"] = kwargs.get("wps_degraded_reason")
        return {"provider_calls": 1, "known_usage_calls": 1, "unknown_usage_calls": 0,
                "estimated_cost_usd": 0.01, "known_usage_cost_estimate_usd": 0.01, "unknown_reserved_usd": 0}

    monkeypatch.setattr(runner, "_sdk_runner", fake_sdk)
    monkeypatch.setattr(runner, "_official_release", lambda *args, **kwargs: (
        "c" * 64,
        {"bid_docx": b"bid", "issues_docx": b"issues"},
        {"status": "wps_offline_degraded", "refresh_error_reason": kwargs.get("wps_degraded_reason"), "toc_refresh_pending": True},
    ))
    monkeypatch.setattr(runner, "_release_guardrail_meta", lambda *args, **kwargs: ("passed", None))
    monkeypatch.setattr(runner, "priority_counts", lambda blob: {"P0": 0, "P1": 0, "P2": 0, "P3": 0})
    result = runner.run_semi_finished(ctx, {})
    assert seen_sdk_flags == {"wps_available": False, "wps_degraded_reason": "wps_remote_unreachable"}
    assert result["semi_finished_summary"]["bid_delivery"]["status"] == "wps_offline_degraded"
    assert result["semi_finished_summary"]["bid_delivery"]["toc_refresh_pending"] is True
    progress_file = semi_finished_progress._progress_path(store.root, ctx.run_id)
    progress_snap = json.loads(progress_file.read_bytes())
    assert "refresh_error_reason" not in progress_snap


def test_progress_tracks_bid_tender_map_and_draft_preview(tmp_path):
    from company_bid.platform import semi_finished_progress

    work = tmp_path / "work"
    (work / "draft").mkdir(parents=True)
    events = [
        {"tool": "bid_tender_map", "ok": True, "time": 1700000001.0, "arguments": {}},
        {"tool": "draft_preview", "ok": True, "time": 1700000002.0, "arguments": {"doc": "bid", "view": "summary"}},
    ]
    (work / "draft" / "tool-events.private.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8"
    )
    parsed = semi_finished_progress._parse_tool_events(work)
    assert parsed["tool_calls"] == 2
    assert parsed["last_stage"] == 5
    assert any("全本结构地图" in item["text"] for item in parsed["feed"])
    assert any("排版与目录" in item["text"] for item in parsed["feed"])


def test_wps_final_failure_updates_progress_without_publishing(tmp_path, monkeypatch):
    from company_bid.platform import semi_finished_progress

    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store),
                          execution_config={"platform_model_backend": "deepseek"},
                          run_id="a" * 32, attempt_id="b" * 32)
    progress = semi_finished_progress._progress_path(store.root, ctx.run_id)
    progress.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda ctx: None)
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic")
    monkeypatch.setattr(runner._harness_module("preview"), "preflight_wps", lambda: None)
    ocr = dict.fromkeys(("ocr_calls", "ocr_cache_hits", "simulated_ocr_calls", "simulated_ocr_cache_hits",
                         "native_text_pages", "pua_symbol_pages", "pua_symbol_count", "blank_pages", "unread_native_pages",
                         "ocr_read_pages", "ocr_unread_pages", "project_pages_total", "project_ocr_total"), 0)
    monkeypatch.setattr(runner, "freeze_inputs", lambda *args, **kwargs: ({"sha256": "a" * 64}, "样例", ocr))
    monkeypatch.setattr(runner, "ocr_run_reserve", lambda ctx: 0)
    monkeypatch.setattr(runner, "_sdk_runner", lambda *args, **kwargs: {})

    def reject(*args, **kwargs):
        raise runner.RefreshFailure("SEMI_FINISHED_REFRESH_INVALID", "field_errors_remaining")

    monkeypatch.setattr(runner, "_official_release", reject)
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_REFRESH_INVALID"):
        runner.run_semi_finished(ctx, {})
    snapshot = json.loads(progress.read_bytes())
    assert snapshot["phase"] == "failed" and snapshot["stage"] == 5
    assert snapshot["refresh_error_reason"] == "field_errors_remaining"


def test_frozen_sdk_configuration_validates_the_node_version_without_inherited_hooks(tmp_path, monkeypatch):
    node = tmp_path / "node.exe"
    node.write_bytes(b"fixture binary")
    package = tmp_path / "sdk"
    cli = package / "lib" / "bin.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("fixture", encoding="utf-8")
    (package / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.5"}),
                                          encoding="utf-8")
    monkeypatch.setenv("COMPANY_BID_SEMI_FINISHED_NODE", str(node))
    monkeypatch.setenv("COMPANY_BID_SEMI_FINISHED_DSH_CLI", str(cli))
    monkeypatch.setenv("NODE_OPTIONS", "--import=unexpected-preload.mjs")

    versions = iter((b"v16.20.2\r\n", b"v24.23.0\r\n"))

    def local_version(command, **options):
        assert command == [str(node), "--version"]
        assert "NODE_OPTIONS" not in options["env"]
        assert options["timeout"] == 5
        return SimpleNamespace(stdout=next(versions))

    monkeypatch.setattr(runner.subprocess, "run", local_version)
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_SDK_CONFIGURATION_INVALID"):
        runner.sdk_configuration()
    assert runner.sdk_configuration()["node_sha256"] == sha256(node.read_bytes()).hexdigest()


@pytest.mark.parametrize("reconciled", [True, False])
def test_standalone_budgeted_sdk_authenticates_settlement_without_forwarding_credentials(tmp_path, monkeypatch, reconciled):
    sdk = runpy.run_path(str(runner.harness_dir() / "runner/run_sdk.py"))
    budget = tmp_path / "budget.json"
    budget.write_text(json.dumps({"deadline": int((time.time() + 10) * 1000), "max_calls": 3,
                                  "limit_nanos": 200_000_000}), encoding="utf-8")
    summary = {"reconciled": reconciled, "budget_stop_reason": None, "over_reservation": False,
               "completed_turn": True, "provider_calls": 1, "estimated_cost_usd": 0.001,
               "maximum_admission_usd": 0.01}

    def local_settlement(command, *, env, stdout, stderr, timeout):
        assert Path(command[1]).name == "settle-platform.mjs" and Path(command[2]) == tmp_path
        assert env == {"PATH": "fixture"}
        assert stderr.name.endswith("settlement-stderr.private.log")
        assert 0 < timeout <= 10
        stdout.write(json.dumps(summary).encode())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", local_settlement)
    args = SimpleNamespace(platform_budget=budget, node=tmp_path / "node.exe")
    env = {"DEEPSEEK_API_KEY": "synthetic-only", "BID_PLATFORM_BUDGET": str(budget), "PATH": "fixture"}
    if reconciled:
        sdk["verify_platform_settlement"](args, tmp_path, env)
    else:
        with pytest.raises(RuntimeError, match="could not be authenticated"):
            sdk["verify_platform_settlement"](args, tmp_path, env)
    assert json.loads((tmp_path / "settlement.private.json").read_bytes()) == summary


@pytest.mark.parametrize("outcome", ["refreshed", "unavailable_degraded", "unavailable_strict", "invalid", "changed"])
def test_official_release_requires_certified_bid(tmp_path, monkeypatch, outcome):
    def json_file(path, value):
        raw = json.dumps(value, ensure_ascii=False).encode()
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    binding = {"schema": runner._SCHEMA, "manifest_sha256": "9" * 64}
    version = runner.digest(binding)
    release = tmp_path / "releases" / version
    release.mkdir(parents=True)
    reviews = tmp_path / "claim-receipts"
    reviews.mkdir()
    review = reviews / "review.json"
    review_id = json_file(review, {"binding": binding, "review": {"passed": True}})
    review.rename(reviews / (review_id + ".json"))
    files = {}
    for key, (_, name) in runner._DOCUMENTS.items():
        (release / name).write_bytes(key.encode())
        files[name] = sha256(key.encode()).hexdigest()
    receipt = release / "receipt.json"
    json_file(receipt, {"version": version, "binding": binding, "files": files, "claim_review_id": review_id})
    result = {"content": [{"type": "text", "text": receipt.read_text("utf-8")}], "isError": False}
    json_file(tmp_path / "tool-events.private.jsonl", {"tool": "draft_publish", "ok": True,
              "result_sha256": sha256(json.dumps(result, ensure_ascii=False).encode()).hexdigest()})
    preview = runner._harness_module("preview")
    original = files["投标文件.docx"]
    refreshed = tmp_path / "refreshed.docx"
    refreshed.write_bytes(b"certified editable Word")
    refreshed_hash = sha256(refreshed.read_bytes()).hexdigest()

    if outcome == "unavailable_strict":
        monkeypatch.setenv("COMPANY_BID_WPS_REQUIRED", "1")
    else:
        monkeypatch.delenv("COMPANY_BID_WPS_REQUIRED", raising=False)

    def certify(root, selected):
        assert root == tmp_path and selected == version
        if outcome in {"unavailable_degraded", "unavailable_strict"}:
            raise preview.WpsUnavailable()
        if outcome == "invalid":
            raise preview.PreviewError(refresh_error_reason="field_errors_remaining")
        return refreshed, {"status": "refreshed", "source_sha256": original,
                           "refreshed_sha256": refreshed_hash if outcome == "refreshed" else "0" * 64}

    monkeypatch.setattr(preview, "certify_delivery", certify)
    if outcome == "unavailable_degraded":
        selected, docs, metadata = runner._official_release(tmp_path, binding["manifest_sha256"], backend="deepseek")
        assert selected == version and docs["bid_docx"] == b"bid_docx"
        assert metadata["status"] == "wps_offline_degraded"
        assert metadata["refresh_error_reason"] == "wps_unavailable"
        assert metadata["toc_refresh_pending"] is True
        return
    if outcome != "refreshed":
        reasons = {"changed": "wps_receipt_invalid", "invalid": "field_errors_remaining",
                   "unavailable_strict": "wps_unavailable"}
        with pytest.raises(ProviderFailure, match="SEMI_FINISHED_REFRESH_INVALID") as caught:
            runner._official_release(tmp_path, binding["manifest_sha256"], backend="deepseek")
        assert caught.value.reason == reasons[outcome]
        return
    selected, docs, metadata = runner._official_release(tmp_path, binding["manifest_sha256"], backend="deepseek")
    assert selected == version and docs["issues_docx"] == b"issues_docx"
    assert metadata["source_sha256"] == original
    assert docs["bid_docx"] == refreshed.read_bytes() and metadata["delivered_sha256"] == refreshed_hash


def test_official_release_accepts_verified_degraded_release_and_blocks_hard_findings(tmp_path):
    from company_bid.platform import semi_finished_runner as runner

    def json_file(path: Path, payload: dict) -> str:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    def build_release(root: Path, findings: list[dict], *, mode: str):
        binding = {"schema": runner._SCHEMA, "manifest_sha256": "b" * 64, "content_sha256": sha256(mode.encode()).hexdigest()}
        version = runner.digest(binding)
        release = root / "releases" / version
        release.mkdir(parents=True)
        reviews = root / "claim-receipts"
        reviews.mkdir(exist_ok=True)
        review_tmp = reviews / "tmp.json"
        review_id = json_file(review_tmp, {"binding": binding, "review": {"passed": False, "findings": findings}})
        review_tmp.rename(reviews / (review_id + ".json"))
        files = {}
        for key, (_, name) in runner._DOCUMENTS.items():
            (release / name).write_bytes(key.encode())
            files[name] = sha256(key.encode()).hexdigest()
        json_file(release / "receipt.json", {
            "version": version, "binding": binding, "files": files, "claim_review_id": review_id,
            "guardrail_mode": mode,
            "unresolved_summary": {
                "tier_counts": runner._harness_module("guardrail").summarize_tiers(findings)["counts"],
                "items": findings,
            },
        })
        return version, binding["manifest_sha256"]

    soft_root = tmp_path / "soft"
    soft_findings = [{"rule": "missing_native_docx_response_form", "issue": "缺原表", "action": "补原表"}]
    ver, msha = build_release(soft_root, soft_findings, mode="degraded_with_warnings")
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_RELEASE_INVALID"):
        runner._official_release(soft_root, msha, backend="offline", host_published_version=ver, allow_degraded=False)
    selected, docs, _ = runner._official_release(soft_root, msha, backend="offline", host_published_version=ver, allow_degraded=True)
    assert selected == ver and docs["bid_docx"] == b"bid_docx"
    status, warn = runner._release_guardrail_meta(soft_root, ver)
    assert status == "passed_with_high_risk_warnings" and warn["tier_counts"]["soft_high_risk"] == 1

    hard_root = tmp_path / "hard"
    hard_findings = [{"rule": "dangling_pageref", "issue": "书签断链", "action": "修正书签"}]
    hver, hmsha = build_release(hard_root, hard_findings, mode="degraded_with_warnings")
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_RELEASE_INVALID"):
        runner._official_release(hard_root, hmsha, backend="offline", host_published_version=hver, allow_degraded=True)


def test_locate_republishable_draft_reads_frozen_sqlite_safely(tmp_path):
    import sqlite3
    from company_bid.platform import semi_finished_runner as runner

    run_id = "r" * 32
    attempt_id = "a1"
    work_id = runner.digest([run_id, attempt_id])[:24]
    work = tmp_path / "dsh" / work_id
    (work / "draft").mkdir(parents=True)
    (work / "manifest.private.local.json").write_text("{}", encoding="utf-8")
    con = sqlite3.connect(str(work / "draft" / "draft.sqlite"))
    con.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
    con.execute("INSERT INTO chapters VALUES ('bid','cover',1,'{}',1)")
    con.execute("INSERT INTO chapters VALUES ('bid','toc',2,'{}',1)")
    con.execute("INSERT INTO chapters VALUES ('issues','p0',1,'{}',1)")
    con.commit()
    con.close()
    (work / "draft" / "tool-events.private.jsonl").write_text(
        json.dumps({"tool": "draft_publish", "arguments": {"project_title": "巡检项目响应文件"}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    snapshot = {
        "run_id": run_id,
        "execution_config": {"pipeline": "semi_finished_agent"},
        "nodes": [{"key": "SEMI_FINISHED", "attempts": [{"attempt_id": attempt_id}]}],
    }
    found = runner.locate_republishable_draft(tmp_path, snapshot)
    assert found == {"work_id": work_id, "bid_chapters": 2, "issues_chapters": 1, "project_title": "巡检项目响应文件"}


def test_official_release_missing_releases_dir_raises_release_missing(tmp_path):
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_RELEASE_MISSING"):
        runner._official_release(tmp_path, "a" * 64, backend="deepseek")


def test_draft_needs_host_publish_and_rescue_flows(tmp_path, monkeypatch):
    import sqlite3

    output = tmp_path / "draft"
    output.mkdir()
    db_path = output / "draft.sqlite"
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
    con.execute("INSERT INTO chapters VALUES ('bid','cover',1,'{}',1)")
    con.commit()
    con.close()

    # Without tool-events.private.jsonl, returns None (safe for mocked unit tests).
    assert runner._draft_needs_host_publish(output) is None

    events_path = output / "tool-events.private.jsonl"
    # Chapters written, never published -> unpublished_draft
    events_path.write_text(
        json.dumps({"tool": "draft_write", "ok": True, "arguments": {"doc": "bid", "key": "cover"}}) + "\n",
        encoding="utf-8",
    )
    assert runner._draft_needs_host_publish(output) == "unpublished_draft"

    # Published cleanly -> None
    events_path.write_text(
        "\n".join([
            json.dumps({"tool": "draft_write", "ok": True, "arguments": {"doc": "bid", "key": "cover"}}),
            json.dumps({"tool": "draft_publish", "ok": True, "arguments": {"project_title": "测试项目标书"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert runner._draft_needs_host_publish(output) is None
    assert runner._last_publish_title(output, "fallback") == "测试项目标书"

    # Edited after last passing publish -> stale_after_edit
    events_path.write_text(
        "\n".join([
            json.dumps({"tool": "draft_publish", "ok": True, "arguments": {"project_title": "测试项目标书"}}),
            json.dumps({"tool": "draft_edit", "ok": True, "arguments": {"doc": "bid", "key": "cover"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert runner._draft_needs_host_publish(output) == "stale_after_edit"

    captured = {}

    def fake_host_publish(_ctx, _harness, _manifest, _out, title, *_args, **_kw):
        captured["title"] = title
        return {"version": "v-rescued-1", "guardrail_mode": "strict"}

    monkeypatch.setattr(runner, "_try_host_publish", fake_host_publish)
    ctx = SimpleNamespace(run_id="r" * 32)
    store = SimpleNamespace(root=tmp_path)
    ver, mode = runner._rescue_unpublished_draft(
        ctx, tmp_path, str(tmp_path / "m.json"), output, "fallback", {}, tmp_path, store, "w" * 24,
        lambda: None, time.monotonic() + 30, allow_degraded=True,
    )
    assert (ver, mode) == ("v-rescued-1", "strict")
    assert captured["title"] == "测试项目标书"

    # Hard block during rescue raises SEMI_FINISHED_REPUBLISH_HARD_BLOCKED
    monkeypatch.setattr(runner, "_try_host_publish", lambda *_a, **_k: None)
    (output / "host-publish-result.private.json").write_text(
        json.dumps({"status": "hard_blocked"}), encoding="utf-8",
    )
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_REPUBLISH_HARD_BLOCKED"):
        runner._rescue_unpublished_draft(
            ctx, tmp_path, str(tmp_path / "m.json"), output, "fallback", {}, tmp_path, store, "w" * 24,
            lambda: None, time.monotonic() + 30, allow_degraded=True,
        )


def _wall_clock_summary(**overrides):
    return {
        "reconciled": True, "over_reservation": False, "completed_turn": False,
        "estimated_cost_usd": 0.02, "maximum_admission_usd": 0.04, "provider_calls": 2,
        "known_usage_calls": 2, "unknown_usage_calls": 0, "unbilled_transient_calls": 0,
        "ambiguous_transient_calls": 0, "transient_retry_calls": 0,
        "in_flight_calls": 0, "unreserved_calls": 0, "unstarted_reservations": 0,
        "budget_stop_reason": "wall_clock", "ledger_mismatch": False, "turn_error_code": None,
        **overrides,
    }


def _sdk_budget_context(tmp_path, sdk):
    store = LocalStore(tmp_path)
    run_id = uuid4().hex
    store.run_dir(run_id).mkdir(parents=True)
    events = []
    store.claim = object()
    store.quota = SimpleNamespace(db=SimpleNamespace(
        reserve_sdk_budget=lambda claim, cost: events.append(("reserved", claim, cost)),
        settle_sdk_budget=lambda claim, cost: events.append(("settled", claim, cost)),
    ))
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store), run_id=run_id,
                          attempt_id="attempt-one", execution_config={"semi_finished_sdk": sdk})
    return store, ctx, events


def test_sdk_meter_stops_before_process_deadline_for_verified_wall_clock_settlement(tmp_path, monkeypatch):
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    store, ctx, budget_events = _sdk_budget_context(tmp_path, sdk)
    work = tmp_path / "wall-clock-settled"
    work.mkdir()
    calls = []

    def child(_command, **options):
        calls.append(bool(options.get("gated")))
        if options.get("gated"):
            return 1
        options["stdout_path"].write_text(json.dumps(_wall_clock_summary()), encoding="utf-8")
        return 0

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    monkeypatch.setattr(runner, "work_slot", lambda *_args, **_kwargs: nullcontext())
    deadline = time.monotonic() + 120
    budget = RunBudget.from_dict({"max_model_calls": 3, "max_estimated_usd": "2.00",
                                  "max_execution_seconds": 60})
    with pytest.raises(runner._TimeLimitDraftSettled, match="SEMI_FINISHED_TIME_LIMIT"):
        runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                           {}, budget, lambda: None, deadline, credential="synthetic-only")
    assert calls == [True, False]
    meter = json.loads((work / "meter-config.private.json").read_bytes())
    total_deadline_ms = int((time.time() + max(0.0, deadline - time.monotonic())) * 1000)
    assert 15_000 <= total_deadline_ms - meter["deadline"] <= 30_000
    assert meter["max_calls"] == 3 and meter["limit_nanos"] == 1_000_000_000
    assert budget_events == [("reserved", store.claim, Decimal("1.00")),
                             ("settled", store.claim, Decimal("0.02"))]
    assert not (work / "settlement-conservative.private.json").exists()


def test_verified_wall_clock_stop_publishes_saved_draft_strictly_once(tmp_path, monkeypatch):
    import sqlite3

    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(
        executor=SimpleNamespace(store=store),
        execution_config={
            "platform_model_backend": "deepseek",
            "semi_finished_sdk": {"synthetic": True},
            "platform_budget": {"max_model_calls": 3, "max_estimated_usd": "2.00",
                                "max_execution_seconds": 120},
        },
        run_id="a" * 32,
        attempt_id="b" * 32,
        store_bytes=lambda name, blob, media: {"name": name, "sha256": sha256(blob).hexdigest()},
    )
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps({"unread_supplements": []}), encoding="utf-8")
    ocr = dict.fromkeys((
        "ocr_calls", "ocr_cache_hits", "simulated_ocr_calls", "simulated_ocr_cache_hits",
        "native_text_pages", "pua_symbol_pages", "pua_symbol_count", "blank_pages",
        "unread_native_pages", "ocr_read_pages", "ocr_unread_pages", "project_pages_total",
        "project_ocr_total", "tender_docx_blocks_total", "tender_xlsx_sheets_total",
    ), 0)
    preview = runner._harness_module("preview")
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda _ctx: {"synthetic": True})
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic-only")
    monkeypatch.setattr(runner, "_environment", lambda _harness: {})
    monkeypatch.setattr(runner, "package_index_class", lambda: None)
    monkeypatch.setattr(preview, "preflight_wps", lambda: None)
    monkeypatch.setattr(runner, "freeze_inputs", lambda *_args, **_kwargs: (
        {"path": str(manifest_file), "sha256": "e" * 64}, "测试项目", ocr))
    monkeypatch.setattr(runner, "ocr_run_reserve", lambda _ctx: Decimal(0))

    def fake_sdk(_ctx, _work, _manifest, output, *_args, **_kwargs):
        output.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(output / "draft.sqlite"))
        con.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,"
                    "PRIMARY KEY(role,key))")
        con.execute("INSERT INTO chapters VALUES ('bid','cover',1,'{}',1)")
        con.execute("INSERT INTO chapters VALUES ('issues','intro',1,'{}',1)")
        con.commit()
        con.close()
        raise runner._TimeLimitDraftSettled({
            "provider_calls": 2, "known_usage_calls": 2, "unknown_usage_calls": 0,
            "estimated_cost_usd": 0.02, "known_usage_cost_estimate_usd": 0.02, "unknown_reserved_usd": 0,
        })

    host_calls = []

    def fake_host_publish(*args, **kwargs):
        host_calls.append({"args": args, "kwargs": kwargs})
        return {"version": "c" * 64, "guardrail_mode": "strict"}

    release_calls = []

    def fake_official_release(_output, _manifest_sha, **kwargs):
        release_calls.append(kwargs)
        return "c" * 64, {"bid_docx": b"bid", "issues_docx": b"issues"}, {
            "status": "refreshed", "source_sha256": "d" * 64, "delivered_sha256": "d" * 64,
        }

    monkeypatch.setattr(runner, "_sdk_runner", fake_sdk)
    monkeypatch.setattr(runner, "_try_host_publish", fake_host_publish)
    monkeypatch.setattr(runner, "_official_release", fake_official_release)
    monkeypatch.setattr(runner, "_release_guardrail_meta", lambda *_args, **_kwargs: ("passed", None))
    monkeypatch.setattr(runner, "priority_counts", lambda _blob: {"P0": 0, "P1": 0, "P2": 0, "P3": 0})

    result = runner.run_semi_finished(ctx, {})
    summary = result["semi_finished_summary"]
    assert summary["published_via"] == "strict"
    assert summary["provider_calls"] == 2 and summary["estimated_cost_usd"] == 0.02
    assert len(host_calls) == 1
    assert host_calls[0]["args"][2] == str(manifest_file)
    assert host_calls[0]["kwargs"]["allow_degraded"] is False
    assert host_calls[0]["kwargs"]["write_scope"] == "business_only"
    assert release_calls == [{
        "backend": "deepseek", "host_published_version": "c" * 64,
        "allow_degraded": False, "wps_available": True, "wps_degraded_reason": None,
        "allow_wps_degraded": False,
    }]


def _chapters_db(output, *, include_issues):
    import sqlite3

    output.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(output / "draft.sqlite"))
    con.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,"
                "PRIMARY KEY(role,key))")
    con.execute("INSERT INTO chapters VALUES ('bid','cover',1,'{}',1)")
    if include_issues:
        con.execute("INSERT INTO chapters VALUES ('issues','intro',1,'{}',1)")
    con.commit()
    con.close()


@pytest.mark.parametrize(("include_issues", "wps_available"), [(False, True), (True, False)])
def test_timeout_strict_publish_requires_saved_main_and_checklist_with_wps(
    tmp_path, monkeypatch, include_issues, wps_available,
):
    output = tmp_path / "draft"
    _chapters_db(output, include_issues=include_issues)
    calls = []
    monkeypatch.setattr(runner, "_try_host_publish", lambda *args, **kwargs: calls.append(kwargs) or {
        "version": "c" * 64, "guardrail_mode": "strict"})
    assert runner._try_strict_timeout_publish(
        None, tmp_path, str(tmp_path / "manifest.json"), output, "项目", {}, tmp_path,
        lambda: None, time.monotonic() + 30, wps_available=wps_available, write_scope="business_only",
    ) is None
    assert calls == []


def test_timeout_strict_publish_rejects_degraded_host_result_after_one_attempt(tmp_path, monkeypatch):
    output = tmp_path / "draft"
    _chapters_db(output, include_issues=True)
    calls = []

    def host_publish(*_args, **kwargs):
        calls.append(kwargs)
        return {"version": "c" * 64, "guardrail_mode": "degraded_with_warnings"}

    monkeypatch.setattr(runner, "_try_host_publish", host_publish)
    assert runner._try_strict_timeout_publish(
        None, tmp_path, str(tmp_path / "manifest.json"), output, "项目", {}, tmp_path,
        lambda: None, time.monotonic() + 30, wps_available=True, write_scope="business_only",
    ) is None
    assert len(calls) == 1 and calls[0]["allow_degraded"] is False


def test_sdk_hard_timeout_keeps_failure_reservation_and_skips_timeout_publish(tmp_path, monkeypatch):
    sdk = {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")}
    _store, ctx, budget_events = _sdk_budget_context(tmp_path, sdk)
    work = tmp_path / "hard-timeout"
    work.mkdir()

    def child(_command, **options):
        if options.get("gated"):
            raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")
        pytest.fail("settlement must not run after a hard timeout")

    monkeypatch.setattr(runner, "sdk_configuration", lambda: sdk)
    monkeypatch.setattr(runner, "run_process", child)
    monkeypatch.setattr(runner, "work_slot", lambda *_args, **_kwargs: nullcontext())
    budget = RunBudget.from_dict({"max_model_calls": 3, "max_estimated_usd": "2.00",
                                  "max_execution_seconds": 60})
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TIME_LIMIT"):
        runner._sdk_runner(ctx, work, {"path": "manifest.json"}, work / "draft", runner.harness_dir(),
                           {}, budget, lambda: None, time.monotonic() + 60, credential="synthetic-only")
    assert budget_events == [("reserved", ctx.executor.store.claim, Decimal("1.00"))]
    conservative = work / "settlement-conservative.private.json"
    assert json.loads(conservative.read_bytes())["status"] == "run_ceiling_retained"
    assert not (work / "settlement.private.json").exists()


def test_run_detail_prioritizes_zero_cost_republish_for_timeout_failure():
    view = (Path(__file__).resolve().parents[1] / "frontend/src/views/RunDetailView.vue").read_text(encoding="utf-8")
    assert "isTimeoutDraftRecovery" in view
    assert view.count("先零费用重发草稿（不重跑模型）") >= 3
    assert view.count("失败可续写") >= 2


def test_hard_timeout_after_strict_publish_adopts_existing_strict_release(tmp_path, monkeypatch):
    store = LocalStore(tmp_path)
    ctx = SimpleNamespace(
        executor=SimpleNamespace(store=store),
        execution_config={
            "platform_model_backend": "deepseek",
            "semi_finished_sdk": {"synthetic": True},
            "platform_budget": {"max_model_calls": 10, "max_estimated_usd": "2.00",
                                "max_execution_seconds": 300},
        },
        run_id="1" * 32,
        attempt_id="2" * 32,
        store_bytes=lambda name, blob, media: {"name": name, "sha256": sha256(blob).hexdigest()},
    )
    manifest_sha = "f" * 64
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps({"unread_supplements": []}), encoding="utf-8")
    ocr = dict.fromkeys((
        "ocr_calls", "ocr_cache_hits", "simulated_ocr_calls", "simulated_ocr_cache_hits",
        "native_text_pages", "pua_symbol_pages", "pua_symbol_count", "blank_pages",
        "unread_native_pages", "ocr_read_pages", "ocr_unread_pages", "project_pages_total",
        "project_ocr_total", "tender_docx_blocks_total", "tender_xlsx_sheets_total",
    ), 0)
    preview = runner._harness_module("preview")
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda _ctx: {"synthetic": True})
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic-only")
    monkeypatch.setattr(runner, "_environment", lambda _harness: {})
    monkeypatch.setattr(runner, "package_index_class", lambda: None)
    monkeypatch.setattr(preview, "preflight_wps", lambda: None)
    monkeypatch.setattr(runner, "freeze_inputs", lambda *_args, **_kwargs: (
        {"path": str(manifest_file), "sha256": manifest_sha}, "测试项目", ocr))
    monkeypatch.setattr(runner, "ocr_run_reserve", lambda _ctx: Decimal(0))

    version = "a" * 64
    review_id = "b" * 64

    def fake_sdk(_ctx, work, _manifest, output, *_args, **_kwargs):
        _chapters_db(output, include_issues=True)
        rel_dir = output / "releases" / version
        rel_dir.mkdir(parents=True, exist_ok=True)
        bid_bytes, issues_bytes = b"strict-bid-docx", b"strict-issues-docx"
        (rel_dir / "投标文件.docx").write_bytes(bid_bytes)
        (rel_dir / "待办与风险清单.docx").write_bytes(issues_bytes)
        binding = {"manifest_sha256": manifest_sha, "project_title": "测试项目"}
        (rel_dir / "receipt.json").write_text(json.dumps({
            "version": version,
            "claim_review_id": review_id,
            "binding": binding,
            "files": {
                "投标文件.docx": sha256(bid_bytes).hexdigest(),
                "待办与风险清单.docx": sha256(issues_bytes).hexdigest(),
            },
        }), encoding="utf-8")
        cr_dir = output / "claim-receipts"
        cr_dir.mkdir(parents=True, exist_ok=True)
        (cr_dir / f"{review_id}.json").write_text(json.dumps({
            "binding": binding,
            "review": {"passed": True, "findings": []},
        }), encoding="utf-8")
        (output / "tool-events.private.jsonl").write_text(
            json.dumps({"tool": "draft_write", "ok": True}) + "\n"
            + json.dumps({"tool": "draft_publish", "ok": True, "publish_outcome": {"kind": "passed"}}) + "\n"
            + json.dumps({"tool": "draft_preview", "ok": True}) + "\n",
            encoding="utf-8",
        )
        (work / "settlement-conservative.private.json").write_text(json.dumps({
            "status": "run_ceiling_retained",
            "recorded_reservation_count": 5,
            "recorded_reservation_total_usd": 0.42,
        }), encoding="utf-8")
        raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")

    release_calls = []

    def fake_official_release(_output, _manifest_sha, **kwargs):
        release_calls.append(kwargs)
        return version, {"bid_docx": b"strict-bid-docx", "issues_docx": b"strict-issues-docx"}, {
            "status": "refreshed", "source_sha256": "d" * 64, "delivered_sha256": "d" * 64,
        }

    monkeypatch.setattr(runner, "_sdk_runner", fake_sdk)
    monkeypatch.setattr(runner, "_official_release", fake_official_release)
    monkeypatch.setattr(runner, "_release_guardrail_meta", lambda *_args, **_kwargs: ("passed", None))
    monkeypatch.setattr(runner, "priority_counts", lambda _blob: {"P0": 0, "P1": 0, "P2": 0, "P3": 0})

    result = runner.run_semi_finished(ctx, {})
    summary = result["semi_finished_summary"]
    assert summary["version"] == version
    assert summary["published_via"] == "strict"
    assert summary["provider_calls"] == 5
    assert summary["estimated_cost_usd"] == pytest.approx(0.42)
    assert release_calls == [{
        "backend": "deepseek", "host_published_version": version,
        "allow_degraded": False, "wps_available": True, "wps_degraded_reason": None,
        "allow_wps_degraded": False,
    }]


def test_knowledge_uses_sha_bound_verified_pdf_cache_and_rejects_mismatch(tmp_path, monkeypatch):
    import sys
    from reportlab.pdfgen import canvas as rl_canvas

    harness = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"
    if str(harness) not in sys.path:
        sys.path.insert(0, str(harness))
    import knowledge

    pdf_path = tmp_path / "tender.pdf"
    c = rl_canvas.Canvas(str(pdf_path))
    c.drawString(50, 750, "Tender Page One Content 12345")
    c.showPage()
    c.save()
    pdf_sha = sha256(pdf_path.read_bytes()).hexdigest()
    facts_file = tmp_path / "facts.json"
    facts_file.write_text("[]", encoding="utf-8")
    ocr_file = tmp_path / "ocr.json"
    ocr_file.write_text("[]", encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "main_tender": {"format": "pdf", "source_id": "t1"},
        "pdf": {
            "source_id": "t1", "title": "tender.pdf", "path": str(pdf_path),
            "sha256": pdf_sha, "role": "tender", "pdf_reading_policy": "tender-pdf-reading.v2",
        },
        "pdfs": [], "docx": [], "xlsx": [], "groups": [], "evidence": [],
        "facts": {"path": str(facts_file), "sha256": sha256(facts_file.read_bytes()).hexdigest()},
        "ocr": {"path": str(ocr_file), "sha256": sha256(ocr_file.read_bytes()).hexdigest()},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    empty_digest = sha256(b"[]").hexdigest()
    cache_path = tmp_path / "tender-pdf-verified.private.json"
    cache_path.write_text(json.dumps({
        "t1": {
            "source_sha256": pdf_sha,
            "role": "tender",
            "reading_version": "tender-pdf-reading.v2",
            "ocr_entries_sha256": empty_digest,
            "unread_entries_sha256": empty_digest,
            "ordinary_texts": ["Tender Page One Content 12345"],
            "symbol_counts": {},
        }
    }), encoding="utf-8")

    verify_calls = []
    real_verify = knowledge.verify_tender_pdf

    def spy_verify(*args, **kwargs):
        verify_calls.append(1)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(knowledge, "verify_tender_pdf", spy_verify)

    # 1. Valid SHA-bound cache skips redundant verify_tender_pdf completely
    loaded = knowledge.Knowledge(str(manifest_path))
    assert verify_calls == []
    assert "Tender Page One Content" in loaded.pdf_texts["t1"][0]

    # 2. Tampered source_sha256 in cache immediately falls back to full verify_tender_pdf
    cache_path.write_text(json.dumps({
        "t1": {
            "source_sha256": "0" * 64,
            "role": "tender",
            "reading_version": "tender-pdf-reading.v2",
            "ocr_entries_sha256": empty_digest,
            "unread_entries_sha256": empty_digest,
            "ordinary_texts": ["FAKE"],
            "symbol_counts": {},
        }
    }), encoding="utf-8")
    loaded2 = knowledge.Knowledge(str(manifest_path))
    assert len(verify_calls) == 1
    assert "Tender Page One Content" in loaded2.pdf_texts["t1"][0]
