"""Tests for Chinese usernames, 6-char passwords, legacy PBKDF2 migration, Linux SDK env, and remote WPS node."""

from __future__ import annotations

import hashlib
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace

from docx import Document
from fastapi.testclient import TestClient
import pytest
from reportlab.pdfgen import canvas

from company_bid.platform import admin as platform_admin
from company_bid.platform.api import create_app
from company_bid.platform.auth import (
    MIN_PASSWORD_LENGTH,
    PasswordVerifier,
    canonical_username,
    format_legacy_pbkdf2_hash,
    new_password_hash,
)
from company_bid.platform.observe import PlatformObserver
from company_bid.platform.store import LocalStore
from tests.test_admin_users_and_logs import _InMemoryAdminDb


def _make_legacy_pbkdf2(password: str, iterations: int = 100_000, salt: str = "a" * 32) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return f"pbkdf2${salt}${digest}"


def test_chinese_usernames_and_six_char_password_policy():
    assert MIN_PASSWORD_LENGTH == 6
    for name in ("时华月", "岳笑笑", "全梦婷", "杨丽丽", "张三", "admin", "zhaihaixiang", "Admin"):
        assert canonical_username(name) == name.strip().lower()
    for bad in ("", "A", "张", "has space", "../etc", "a/b"):
        with pytest.raises(ValueError, match="INVALID_USERNAME"):
            canonical_username(bad)

    with pytest.raises(ValueError, match="INVALID_PASSWORD_LENGTH"):
        new_password_hash("12345")
    hashed = new_password_hash("123456")
    verifier = PasswordVerifier()
    assert verifier.verify("123456", hashed) is True
    assert verifier.verify("123457", hashed) is False
    assert verifier.needs_rehash(hashed) is False


def test_legacy_pbkdf2_verify_and_auto_upgrade_on_login(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COMPANY_BID_LEGACY_PBKDF2_ITERATIONS", "120000")
    raw_hash = _make_legacy_pbkdf2("654321", iterations=120_000)
    pinned = format_legacy_pbkdf2_hash(raw_hash, iterations=120_000)
    assert pinned.startswith("legacy_pbkdf2_sha256$120000$")

    verifier = PasswordVerifier()
    assert verifier.verify("654321", raw_hash) is True
    assert verifier.verify("wrong!", raw_hash) is False
    assert verifier.verify("654321", pinned) is True
    assert verifier.needs_rehash(raw_hash) is True
    assert verifier.needs_rehash(pinned) is True

    # Verify transparent upgrade through /auth/login
    class _UpgradingDb(_InMemoryAdminDb):
        def upgrade_user_password_hash(self, user_id: str, password_hash: str) -> None:
            self.users[user_id]["password_hash"] = password_hash

    db = _UpgradingDb()
    row = db.create_user("时华月", pinned, role="member", display_name="时华月")
    app = create_app(
        db,
        SimpleNamespace(store=LocalStore(tmp_path / "store"), backend="offline"),
        staging_root=tmp_path / "staging",
        session_secret=b"s" * 40,
        secure_cookies=False,
        observer=PlatformObserver(tmp_path / "obs"),
    )
    client = TestClient(app, base_url="http://testserver", headers={"Origin": "http://testserver"})
    res = client.post("/auth/login", json={"username": "时华月", "password": "654321"})
    assert res.status_code == 200
    assert res.json()["username"] == "时华月"
    # Hash was silently upgraded to Argon2id
    upgraded = db.users[row["user_id"]]["password_hash"]
    assert upgraded.startswith("$argon2")
    assert verifier.verify("654321", upgraded) is True
    assert verifier.needs_rehash(upgraded) is False


def test_sync_legacy_users_from_sqlite_is_idempotent(tmp_path: Path):
    sqlite_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(sqlite_path)
    conn.execute(
        "CREATE TABLE app_user (id TEXT PRIMARY KEY, username TEXT NOT NULL, password_hash TEXT NOT NULL, "
        "role TEXT NOT NULL, enabled INTEGER NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)"
    )
    conn.execute(
        "INSERT INTO app_user (id, username, password_hash, role, enabled) VALUES (?, ?, ?, ?, ?)",
        ("1", "admin", _make_legacy_pbkdf2("admin123", 100_000), "admin", 1),
    )
    conn.execute(
        "INSERT INTO app_user (id, username, password_hash, role, enabled) VALUES (?, ?, ?, ?, ?)",
        ("2", "时华月", _make_legacy_pbkdf2("shy123", 100_000), "operator", 1),
    )
    conn.commit()
    conn.close()

    class _SyncDb:
        def __init__(self):
            self.rows: dict[str, dict] = {}

        def sync_legacy_user(self, *, username, password_hash, role, display_name, active, update_existing_hash=False):
            if username in self.rows:
                return self.rows[username], "exists"
            self.rows[username] = {
                "username": username,
                "password_hash": password_hash,
                "role": role,
                "display_name": display_name,
                "active": active,
            }
            return self.rows[username], "created"

    fake_db = _SyncDb()
    first = platform_admin._sync_legacy_users(fake_db, sqlite_path, pbkdf2_iterations=100_000)
    assert first["created"] == 2
    assert fake_db.rows["admin"]["role"] == "superadmin"
    assert fake_db.rows["时华月"]["role"] == "member"
    assert fake_db.rows["时华月"]["display_name"] == "时华月"
    assert fake_db.rows["时华月"]["password_hash"].startswith("legacy_pbkdf2_sha256$100000$")

    second = platform_admin._sync_legacy_users(fake_db, sqlite_path, pbkdf2_iterations=100_000)
    assert second["created"] == 0
    assert second["exists"] == 2


def test_remote_wps_preflight_and_export_roundtrip(tmp_path: Path, monkeypatch):
    harness_root = Path(__file__).resolve().parents[1] / "experiments"
    if str(harness_root) not in sys.path:
        sys.path.insert(0, str(harness_root))
    from deepseek_harness import preview

    wps_node_dir = Path(__file__).resolve().parents[1] / "deploy" / "wps-node"
    if str(wps_node_dir) not in sys.path:
        sys.path.insert(0, str(wps_node_dir))
    import wps_refresh_server as wps_srv

    # Build a tiny valid DOCX
    src_docx = tmp_path / "bid.docx"
    doc = Document()
    doc.add_heading("第一章 投标函", level=1)
    doc.add_paragraph("正文内容测试。")
    doc.save(src_docx)
    src_hash = preview._hash(src_docx)

    def _fake_powershell(script, *args, timeout, cwd=None, stage_root=None):
        if args == ("-Probe",):
            return SimpleNamespace(returncode=0, stdout=b"ok")
        assert args[0] == "-Folder"
        work = Path(args[1])
        src_in = work / "source.docx"
        actual_sha = hashlib.sha256(src_in.read_bytes()).hexdigest()
        (work / "refreshed.docx").write_bytes(src_in.read_bytes())
        # Generate a genuine 1-page PDF with WPS Creator metadata
        pdf_buf = BytesIO()
        c = canvas.Canvas(pdf_buf)
        c.setCreator("WPS Writer 12.1")
        c.drawString(72, 720, "第一章 投标函")
        c.showPage()
        c.save()
        (work / "pages.pdf").write_bytes(pdf_buf.getvalue())
        (work / "engine.json").write_text(
            json.dumps(
                {
                    "engine": "WPS",
                    "enginePath": r"C:\Users\demo\AppData\Local\Kingsoft\WPS Office\wps.exe",
                    "pageCount": 1,
                    "document_closed_without_saving": True,
                    "source_sha256": actual_sha,
                    "refresh_order": "toc-repaginate-fields-repaginate",
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout=b"ok")

    monkeypatch.setattr(wps_srv, "wps_registration_reason", lambda: None)
    monkeypatch.setattr(wps_srv, "_run_powershell", _fake_powershell)

    engine = wps_srv.WpsRefreshEngine(script=tmp_path / "wps_export.ps1", token="secret-lan-token-123")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), wps_srv.make_handler(engine))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # Simulate Linux client pointing at the remote Windows WPS node
        monkeypatch.setenv("COMPANY_BID_WPS_REMOTE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("COMPANY_BID_WPS_REMOTE_TOKEN", "wrong-token")
        assert preview.wps_registration_reason() is None

        with pytest.raises(preview.PreviewError) as bad_auth:
            preview.preflight_wps()
        assert bad_auth.value.refresh_error_reason == "wps_remote_unauthorized"

        monkeypatch.setenv("COMPANY_BID_WPS_REMOTE_TOKEN", "secret-lan-token-123")
        preview.preflight_wps()

        work = tmp_path / "proof"
        work.mkdir()
        preview._export(src_docx, work, src_hash, tmp_path)
        receipt = preview._verify_receipt(work, src_hash)
        assert receipt["engine"] == "WPS"
        assert receipt["pageCount"] == 1
        assert receipt["field_errors"] == []
        assert (work / "pages.pdf").is_file()
        assert (work / "refreshed.docx").is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_run_sdk_runtime_environment_linux_path_and_wps_env(tmp_path: Path, monkeypatch):
    harness_root = Path(__file__).resolve().parents[1] / "experiments"
    if str(harness_root) not in sys.path:
        sys.path.insert(0, str(harness_root))
    from deepseek_harness.runner import run_sdk

    monkeypatch.setenv("COMPANY_BID_WPS_REMOTE_URL", "http://192.168.10.88:18766")
    monkeypatch.setenv("COMPANY_BID_WPS_REMOTE_TOKEN", "tok-abc")
    monkeypatch.setattr(
        run_sdk,
        "os",
        SimpleNamespace(name="posix", environ=os.environ, pathsep=":"),
    )

    fake_args = SimpleNamespace(node=SimpleNamespace(parent="/usr/local/bin"), mcp_namespace="bid")
    env = run_sdk.runtime_environment(fake_args, tmp_path, "sk-test-key")
    assert "Windows" not in env["PATH"]
    assert "System32" not in env["PATH"]
    assert "/usr/bin" in env["PATH"]
    assert env["COMPANY_BID_WPS_REMOTE_URL"] == "http://192.168.10.88:18766"
    assert env["COMPANY_BID_WPS_REMOTE_TOKEN"] == "tok-abc"


def test_wps_node_timeout_cleans_only_newly_spawned_pids_and_logs_stage(tmp_path: Path, monkeypatch, caplog):
    import subprocess
    from io import BytesIO
    from zipfile import ZipFile

    wps_node_dir = Path(__file__).resolve().parents[1] / "deploy" / "wps-node"
    if str(wps_node_dir) not in sys.path:
        sys.path.insert(0, str(wps_node_dir))
    import wps_refresh_server as wps_srv

    assert wps_srv._extract_last_stage(b"WPS_STAGE=connect_to_wps\nWPS_STAGE=open_read_only\nWPS_STAGE=export_pdf\n") == "export_pdf"
    assert wps_srv._extract_last_stage(b"") == "unknown"

    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
    raw_docx = buf.getvalue()

    pid_snapshots = iter([{1000}, {1000, 2001, 2002}, {1000}, {1000, 3001}])
    killed_batches: list[set[int]] = []

    monkeypatch.setattr(wps_srv, "wps_registration_reason", lambda: None)
    monkeypatch.setattr(wps_srv, "_list_wps_pids", lambda: next(pid_snapshots))
    monkeypatch.setattr(wps_srv, "_terminate_wps_pids", lambda pids: killed_batches.append(set(pids)) or sorted(pids))

    def fake_timeout_run(script, *args, timeout, cwd=None, stage_root=None):
        err = subprocess.TimeoutExpired(cmd="powershell", timeout=timeout)
        err.stdout = b"WPS_STAGE=connect_to_wps\nWPS_STAGE=update_fields\n"
        raise err

    monkeypatch.setattr(wps_srv, "_run_powershell", fake_timeout_run)

    engine = wps_srv.WpsRefreshEngine(script=tmp_path / "wps_export.ps1", token="tok", timeout_seconds=30)
    with caplog.at_level("WARNING", logger="company_bid.wps_node"):
        status, body, _ = engine.refresh_docx(raw_docx)
        probe_status, probe_payload = engine.probe()

    assert status == 504
    assert b"wps_timeout" in body
    assert probe_status == 504
    assert probe_payload["refresh_error_reason"] == "wps_timeout"
    # Pre-existing PID 1000 must NEVER be touched; only newly spawned PIDs are killed.
    assert killed_batches == [{2001, 2002}, {3001}]
    assert "last_stage=update_fields" in caplog.text
    assert "WPS probe timeout" in caplog.text

