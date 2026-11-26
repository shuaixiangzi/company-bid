import importlib
import json
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("audit_frozen_planning")


@pytest.mark.parametrize("exit_with_error", [False, True])
def test_offline_guard_rejects_external_operations_and_restores_process(audit, tmp_path, exit_with_error):
    context = audit.ReplayContext({})
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    existing = checkout / "tracked.txt"
    existing.write_text("original", encoding="utf-8")
    output = checkout / "write-probe.txt"
    previous_bytecode_setting = sys.dont_write_bytecode
    command = [sys.executable, "-c", "print('local process')"]

    expected_exit = pytest.raises(RuntimeError, match="sentinel") if exit_with_error else nullcontext()
    with expected_exit, audit.no_external_access(context):
        assert sys.dont_write_bytecode
        assert existing.read_text(encoding="utf-8") == "original"
        with pytest.raises(audit.OfflineDenied, match="filesystem_write"):
            output.write_text("blocked", encoding="utf-8")
        with pytest.raises(audit.OfflineDenied, match="os.remove"):
            existing.unlink()
        with pytest.raises(audit.OfflineDenied, match="subprocess.Popen"):
            subprocess.run(command, capture_output=True, check=True)
        with pytest.raises(audit.OfflineDenied, match="socket.__new__"):
            with socket.socket():
                pytest.fail("Socket creation was allowed")
        with pytest.raises(audit.OfflineDenied, match="mapping"):
            context.call(context, "map_form_fields", "unit", {}, None)
        with pytest.raises(audit.OfflineDenied, match="provider"):
            context.call(context, "another_task", "unit", {}, None)
        with pytest.raises(audit.OfflineDenied, match="artifact_write"):
            context.store_bytes("artifact", b"content", "text/plain")
        if exit_with_error:
            raise RuntimeError("sentinel")

    assert context.denied == ["filesystem_write", "os.remove", "subprocess.Popen", "socket.__new__",
                              "mapping", "provider", "artifact_write"]
    assert sys.dont_write_bytecode is previous_bytecode_setting
    assert not output.exists()
    assert existing.read_text(encoding="utf-8") == "original"
    output.write_text("restored", encoding="utf-8")
    assert output.read_text(encoding="utf-8") == "restored"
    assert subprocess.run(command, capture_output=True, check=True, text=True).stdout.strip() == "local process"
    with socket.socket():
        pass


def test_reviewed_pages_require_each_named_check_to_be_true(audit):
    checks = {
        "5": {"navigation_targets_original_part_iii": True},
        "18": {"twelve_source_bound_composition_entries": True, "first_entry_targets_original_form": True,
               "composition_routes": {"source_target_confirmed": 7}},
        "19": {"technical_plan_reference_remains_source_review": True},
        "39": {"full_self_authored_commitment_proved": True, "scope_consumed_with_self_authored_layout": True},
    }
    assert audit.verified_page_checks(checks)
    assert not audit.verified_page_checks({})
    assert not audit.verified_page_checks({page: {} for page in checks})
    assert not audit.verified_page_checks({**checks, "19": None})
    assert not audit.verified_page_checks({**checks, "39": {"full_self_authored_commitment_proved": True}})
    for value in (False, 1, "true"):
        changed = {**checks, "5": {"navigation_targets_original_part_iii": value}}
        assert not audit.verified_page_checks(changed)


@pytest.mark.parametrize("report_failed", [False, True])
def test_audit_report_uses_a_new_private_file(audit, monkeypatch, tmp_path, report_failed):
    private = tmp_path / ".local"
    private.mkdir()
    output = private / "evidence.private.local.json"
    monkeypatch.setattr(audit, "PRIVATE", private)
    monkeypatch.setattr(sys, "argv", ["audit_frozen_planning.py", "--output", str(output)])

    def run(_args, _private):
        with audit.no_external_access(audit.ReplayContext({})):
            if report_failed:
                raise audit.PlanningError("CHECKPOINT_INVALID")
            return {"audit_status": "verified", "planning_status": "succeeded", "exception": None}

    monkeypatch.setattr(audit, "run_audit", run)
    assert audit.main() == int(report_failed)
    saved = output.read_bytes()
    report = json.loads(saved)
    if report_failed:
        assert report["audit_status"] == "evidence_validation_failed"
        assert report["exception"]["code"] == "CHECKPOINT_INVALID"
    else:
        assert report["audit_status"] == "verified"
    with pytest.raises(ValueError, match="new private report path"):
        audit.main()
    assert output.read_bytes() == saved
