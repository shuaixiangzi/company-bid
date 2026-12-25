import subprocess
import sys
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace

import pytest

import preview


@pytest.mark.parametrize(
    ("elevated", "scopes", "reason"),
    [
        (False, {"user"}, None),
        (True, {"user"}, "wps_com_elevated_hkcu_blocked"),
        (True, {"machine", "user"}, None),
        (True, {"machine"}, None),
        (False, set(), "com_class_not_registered"),
    ],
)
def test_wps_registration_respects_windows_elevation(monkeypatch, elevated, scopes, reason):
    monkeypatch.setattr(preview, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(preview, "_windows_elevated", lambda: elevated)
    monkeypatch.setattr(preview, "_wps_registry_scopes", lambda: scopes)
    assert preview.wps_registration_reason() == reason


def test_registry_checks_unmerged_hives_and_both_views(monkeypatch):
    clsid = "{000209FF-0000-4b30-A977-D214852036FF}"
    prog_id = r"Software\Classes\KWPS.Application\CLSID"
    server = fr"Software\Classes\CLSID\{clsid}\LocalServer32"
    values = {("user", prog_id, 1): clsid, ("user", server, 1): "writer.exe"}

    def open_key(hive, path, *, access):
        assert hive in {"user", "machine"}
        try:
            return nullcontext(values[hive, path, access & 3])
        except KeyError:
            raise FileNotFoundError from None

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="user", HKEY_LOCAL_MACHINE="machine", KEY_WOW64_32KEY=1, KEY_WOW64_64KEY=2,
        KEY_READ=4, OpenKey=open_key, QueryValueEx=lambda value, name: (value, None),
    ))
    assert preview._wps_registry_scopes() == {"user"}
    values.update({("machine", prog_id, 2): clsid, ("machine", server, 2): "writer.exe"})
    assert preview._wps_registry_scopes() == {"machine", "user"}


def test_preflight_skips_activation_for_blocked_user_registration(monkeypatch):
    monkeypatch.setattr(preview, "wps_registration_reason", lambda: "wps_com_elevated_hkcu_blocked")
    monkeypatch.setattr(preview, "_powershell", lambda *args, **kwargs: pytest.fail("COM activation was attempted"))
    with pytest.raises(preview.PreviewError) as caught:
        preview.preflight_wps()
    assert caught.value.refresh_error_reason == "wps_com_elevated_hkcu_blocked"


@pytest.mark.parametrize(("reason", "warns"), [("wps_com_elevated_hkcu_blocked", True), (None, False),
                                               ("com_class_not_registered", False)])
def test_local_launcher_warns_about_elevated_user_registration(monkeypatch, reason, warns):
    monkeypatch.setattr(preview, "wps_registration_reason", lambda: reason)
    monkeypatch.setattr(preview, "_powershell", lambda *args, **kwargs: pytest.fail("Launcher activated COM"))
    messages = StringIO()
    preview.warn_if_wps_elevated(messages)
    message = messages.getvalue()
    assert bool(message) is warns
    if warns:
        assert "普通权限的 PowerShell" in message and "store/dsh" in message


@pytest.mark.parametrize(
    ("output", "returncode", "expected"),
    [(b"", 0, None), ("REGDB_E_CLASSNOTREG".encode("utf-16le"), 1, "com_class_not_registered"),
     (b"private C:\\some-path", 1, "wps_activation_failed"), (None, 1, "wps_timeout")],
)
def test_preflight_uses_document_free_activation_and_safe_errors(monkeypatch, output, returncode, expected):
    monkeypatch.setattr(preview, "wps_registration_reason", lambda: None)

    def powershell(*args, timeout):
        assert args == ("-Probe",)
        if output is None:
            raise subprocess.TimeoutExpired("test", timeout)
        return SimpleNamespace(returncode=returncode, stdout=output)

    monkeypatch.setattr(preview, "_powershell", powershell)
    if expected is None:
        preview.preflight_wps()
    else:
        with pytest.raises(preview.PreviewError) as caught:
            preview.preflight_wps()
        assert caught.value.refresh_error_reason == expected
        assert "some-path" not in str(caught.value)


def test_wps_child_environment_excludes_worker_credentials(monkeypatch):
    monkeypatch.setenv("WINDIR", "windows")
    monkeypatch.setenv("ProgramFiles", "programs")
    monkeypatch.setenv("DSH_WPS_STAGE", "scratch")
    private_env = ("COMPANY_BID_M2_DSN", "DEEPSEEK_API_KEY", "DSH_BID_OCR_CREDENTIAL_FILE", "PGPASSWORD")
    for name in private_env:
        monkeypatch.setenv(name, "synthetic")

    def run(command, *, env, **kwargs):
        assert command[-1] == "-Probe"
        assert all(name not in env for name in private_env)
        assert env["DSH_WPS_STAGE"] == "scratch"
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(preview.subprocess, "run", run)
    assert preview._powershell("-Probe", timeout=15).returncode == 0


def test_export_writes_private_diagnostics_but_keeps_public_reason_safe(tmp_path, monkeypatch):
    source, work = tmp_path / "original.docx", tmp_path / "proof"
    source.write_bytes(b"example")
    work.mkdir()
    detail = b"WPS stage connect_to_wps: 80040154 at C:\\private-location"
    monkeypatch.setattr(preview, "_powershell", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=detail))
    with pytest.raises(preview.PreviewError) as caught:
        preview._export(source, work, preview._hash(source), tmp_path)
    assert caught.value.refresh_error_reason == "com_class_not_registered"
    assert "private-location" not in str(caught.value)
    assert detail in (tmp_path / "wps-failures.private.log").read_bytes()


def test_draft_preview_returns_clean_degraded_reply_when_wps_offline(monkeypatch):
    import json

    monkeypatch.setenv("DSH_WPS_AVAILABLE", "0")
    monkeypatch.setenv("DSH_WPS_DEGRADED_REASON", "wps_remote_unreachable")
    monkeypatch.delenv("COMPANY_BID_WPS_REQUIRED", raising=False)
    monkeypatch.setattr(preview, "ensure", lambda *args, **kwargs: pytest.fail("ensure should not run when DSH_WPS_AVAILABLE=0"))
    reply = preview.call("draft_preview", {"version": "a" * 64, "doc": "bid", "view": "summary"})
    payload = json.loads(reply[0]["text"])
    assert payload["wps_available"] is False
    assert payload["degraded_mode"] is True
    assert payload["reason"] == "wps_remote_unreachable"
