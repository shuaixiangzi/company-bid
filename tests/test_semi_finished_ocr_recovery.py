"""Prove legacy OCR recovery against the fenced PostgreSQL paid-call ledger."""

from functools import partial
import json
from pathlib import Path

from company_bid import material_deepseek_ocr as official
from company_bid.platform import semi_finished_runner as runner, tender_ocr
from company_bid.platform.tender_ocr_recovery import RECEIPT_SCHEMA, certify_origin
from company_bid.provider import ProviderFailure

from test_m2_platform import _command, _login, _project, _schema, _view, _worker, platform, web
from test_m3_platform import _upload
from test_semi_finished_tender_ocr import _reply, _scan_pdf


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

    config, parse = tender_ocr.ocr_configuration, official.parse_response
    with monkeypatch.context() as legacy:
        legacy.setattr(tender_ocr, "ocr_configuration", lambda **kwargs: config(legacy=True))
        legacy.setattr(official, "parse_response", lambda *args, operation=None, **kwargs: parse(*args, **kwargs))
        origin = run_job()
    assert origin["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED" and len(wire_calls) == 2
    original_cache = list((engine.store.root / "tender-ocr-cache").rglob("p1-*.json"))
    assert len(original_cache) == 1
    old_receipt = original_cache[0].read_bytes()

    denied = run_job()
    assert denied["error_code"] == "SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED" and len(wire_calls) == 2

    # Missing old success cache can be replaced by authentic original capture
    # bindings. The immutable response and actual dispatch are still mandatory.
    original_cache[0].unlink()
    monkeypatch.setattr(engine, "stage_new", partial(engine.stage_new, tender_ocr_recovery={
        "origin_run_id": origin["run_id"], "source_sha256": upload["sha256"],
    }))
    admitted_recovery = []
    from company_bid.platform import tender_ocr_recovery

    def certify_before_paid(ctx, row, config, guard):
        certs = certify_origin(ctx, row, config, guard)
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
