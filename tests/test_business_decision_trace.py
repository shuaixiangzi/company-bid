import json

import pytest

from company_bid import decision_trace
from company_bid.cli import main
from company_bid.decision_inspection import inspect_decisions
from company_bid.decision_trace import decisions_active, observed_handler, record_decision
from company_bid.diagnostics import inspect_diagnostics
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import ArtifactIntegrityError


def test_actual_decisions_parallel_units_immutable_batches_and_reused_producer(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(decision_trace, "_ROWS_PER_BATCH", 2)

    def plan(ctx, data):
        def unit(child, uid):
            def observe():
                refs = ["R-1"]
                record_decision("N3", "proof.route", uid, "pending", "candidate_unconfirmed",
                                requirement_ids=refs, label="测试受控文本", password="sensitive-canary")
                refs.clear()
                return {}
            return child.run_unit(uid, {}, observe)
        ctx.run_parallel_units([(uid, lambda child, uid=uid: unit(child, uid)) for uid in ("P-a", "P-b", "P-c")], 2)
        return data

    ex = Executor(tmp_path, [NodeSpec("N3", "1", observed_handler(plan)),
        NodeSpec("N4", "2", observed_handler(lambda ctx, data: data))], {})
    parent = ex.create_run({})
    assert ex.execute(parent)["status"] == "succeeded"
    child = ex.fork(parent, "N4")
    assert ex.execute(child)["status"] == "succeeded"
    report = inspect_decisions(ex.store, child, subject="R-1")
    assert [r["sequence"] for r in report["rows"]] == [1, 2, 3]
    assert {r["unit_id"] for r in report["rows"]} == {"P-a", "P-b", "P-c"}
    assert all(r["producer"] == parent and r["details"]["password"] == "[REDACTED]" for r in report["rows"])
    first = report["nodes"][0]["attempts"][0]
    assert first["batches"] == 2 and first["recording"] == "handler_returned"
    assert first["batch_receipts"] == "verified" and first["batch_events"] == first["batch_spans"] == 2
    assert report["nodes"][1]["attempts"][0]["count"] == 0
    base = ex.store.run_dir(parent)
    logs = (base / "events.jsonl").read_text() + (base / "spans.jsonl").read_text()
    assert "测试受控文本" not in logs and "sensitive-canary" not in logs
    spans = [json.loads(line) for line in (base / "spans.jsonl").read_text().splitlines()]
    actual_units = {r["span_id"] for r in spans if r["name"] == "unit.N3"}
    assert {r["span_id"] for r in report["rows"]} == actual_units
    assert main(["--root", str(tmp_path), "decisions", child, "--rule", "proof.route"]) == 0
    assert json.loads(capsys.readouterr().out)["matched"] == 3
    record = ex.inspect(parent)["nodes"][0]["attempts"][0]
    path = base / "spans.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    missing = next(i for i, line in enumerate(lines) if json.loads(line)["name"] == "decision.persist_batch")
    path.write_text("\n".join(lines[:missing] + lines[missing + 1:]) + "\n", encoding="utf-8")
    assert inspect_decisions(ex.store, child)["nodes"][0]["attempts"][0]["batch_receipts"] == "mismatch"
    capture = next(c for c in record["captures"] if c["name"] == decision_trace.CAPTURE)
    ex.store.resolve(capture["ref"]["path"]).write_bytes(b"{}")
    with pytest.raises(ArtifactIntegrityError):
        inspect_decisions(ex.store, child)


def test_partial_and_disabled_decisions(tmp_path):
    def fail(ctx, data):
        record_decision("N2", "extract.citation", "B-1", "rejected", "missing_anchor")
        raise ValueError("private failure")
    for enabled in (True, False):
        ex = Executor(tmp_path, [NodeSpec("N2", "1", observed_handler(fail))], {"debug_capture": enabled})
        run = ex.create_run({})
        assert ex.execute(run)["status"] == "failed"
        result = inspect_decisions(ex.store, run, subject="B-1")
        attempt = result["nodes"][0]["attempts"][0]
        assert attempt["recording"] == ("handler_failed" if enabled else "disabled_by_policy")
        assert len(result["rows"]) == int(enabled)
        if enabled:
            gaps = inspect_diagnostics(tmp_path, run)["gaps"]
            assert not any(g.get("name") == "business-decisions" for g in gaps)
            events = ex.store.run_dir(run) / "events.jsonl"
            retained = [line for line in events.read_bytes().splitlines(True)
                        if json.loads(line)["event"] != "decision.batch_stored"]
            events.write_bytes(b"".join(retained))
            assert any(g.get("name") == "business-decisions" and g["code"] == "CAPTURE_INCOMPLETE"
                       for g in inspect_diagnostics(tmp_path, run)["gaps"])
        assert not decisions_active()
