from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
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
from company_bid.provider import ProviderFailure
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import LocalStore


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
            "estimated_cost_usd": 0.015, "provider_calls": 2,
            "known_usage_calls": 1, "unknown_usage_calls": 1,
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
