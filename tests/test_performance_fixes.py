"""Regression tests for browser-freeze and memory-usage performance fixes."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from company_bid.platform.api import create_app
from company_bid.platform.archive_assistant_intake import _session_page_lookup, preview_image_response
from company_bid.platform.archive_assistant_word import ExportRow, render_docx
from company_bid.platform.auth import SESSION_COOKIE, SessionSigner
from company_bid.platform.library_m3 import Library
from company_bid.platform.observe import PlatformObserver
from company_bid.platform.semi_finished_progress import _parse_tool_events
from company_bid.storage import ArtifactIntegrityError, LocalStore


class _StubDB:
    def __init__(self, user_id: str | None = None):
        self._user_id = user_id

    def get_user(self, uid):
        if self._user_id and uid == self._user_id:
            return {"user_id": uid, "active": True, "role": "superadmin"}
        return None


def test_middleware_preserves_cache_control_and_skips_fsync_and_asset_telemetry(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='app'>ok</div>", encoding="utf-8")
    (assets / "main-abc123.js").write_text("console.log('ok');", encoding="utf-8")

    obs_dir = tmp_path / "obs"
    observer = PlatformObserver(obs_dir)

    def _forbid_fsync(_fd):
        raise AssertionError("PlatformObserver HTTP telemetry must not call os.fsync per request")

    monkeypatch.setattr(os, "fsync", _forbid_fsync)

    store = LocalStore(tmp_path / "store")
    app = create_app(
        _StubDB(),  # type: ignore[arg-type]
        SimpleNamespace(store=store),
        staging_root=tmp_path / "staging",
        session_secret=b"perf-test-session-secret-at-least-32-bytes",
        secure_cookies=False,
        observer=observer,
        web_dist=dist,
    )
    client = TestClient(app)

    asset_resp = client.get("/app/assets/main-abc123.js")
    assert asset_resp.status_code == 200
    assert asset_resp.headers["cache-control"] == "public, max-age=31536000, immutable"

    html_resp = client.get("/app/projects")
    assert html_resp.status_code == 200
    assert html_resp.headers["cache-control"] == "no-cache"

    api_resp = client.get("/auth/me")
    assert api_resp.status_code == 401
    assert api_resp.headers["cache-control"] == "no-store"

    events = [json.loads(line) for line in (obs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    spans = [json.loads(line) for line in (obs_dir / "spans.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 2
    assert len(spans) == 2


def test_thumbnail_cache_hit_skips_original_rehash(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    rel = "company/materials/sample.png"
    full_path = store.root / rel
    full_path.parent.mkdir(parents=True, exist_ok=True)
    buf = BytesIO()
    Image.new("RGB", (900, 600), (40, 120, 200)).save(buf, format="PNG")
    raw = buf.getvalue()
    full_path.write_bytes(raw)
    sha = sha256(raw).hexdigest()

    row = {
        "material_id": "a" * 32,
        "version": 1,
        "format": "png",
        "sha256": sha,
        "size_bytes": len(raw),
        "storage_key": rel,
        "path": rel,
        "media_type": "image/png",
        "filename": "scan.png",
    }

    class _Tx:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class _FakeDB:
        def _transaction(self):
            return _Tx()

        def _actor(self, _conn, _uid):
            return None

    lib = Library(_FakeDB(), store.root)  # type: ignore[arg-type]
    monkeypatch.setattr(lib, "_material", lambda _conn, _mid, _ver: row)

    checks = []
    orig_checked = lib._checked_path

    def _tracked_checked(r):
        checks.append(r["sha256"])
        return orig_checked(r)

    monkeypatch.setattr(lib, "_checked_path", _tracked_checked)

    thumb1, media1, name1 = lib.get_material_thumbnail("u1", row["material_id"], max_edge=240)
    assert media1 == "image/jpeg" and name1 == "scan_thumb.jpg" and thumb1.is_file()
    assert len(checks) == 1

    thumb2, media2, _ = lib.get_material_thumbnail("u1", row["material_id"], max_edge=240)
    assert thumb2 == thumb1 and media2 == "image/jpeg"
    assert len(checks) == 1


def test_intake_preview_thumb_caches_jpeg_and_preserves_full_png(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    lib = Library(_StubDB(), store.root)  # type: ignore[arg-type]
    session_id = uuid4().hex
    page_id = uuid4().hex
    actor_id = uuid4().hex
    session_dir = store.root / "assistant-intake" / session_id
    pages_dir = session_dir / "pages"
    pages_dir.mkdir(parents=True)

    buf = BytesIO()
    Image.new("RGBA", (1200, 900), (180, 90, 50, 255)).save(buf, format="PNG")
    png_bytes = buf.getvalue()
    png_sha = sha256(png_bytes).hexdigest()
    (pages_dir / f"{page_id}.png").write_bytes(png_bytes)
    (session_dir / "session.json").write_text(
        json.dumps({
            "actor_id": actor_id,
            "pages": [{"page_id": page_id, "image_sha256": png_sha, "image_size": len(png_bytes)}],
        }),
        encoding="utf-8",
    )

    root, page = _session_page_lookup(lib, actor_id, session_id, page_id)
    full_resp = preview_image_response(lib, root, page, thumb=False)
    assert full_resp.media_type == "image/png"
    assert Path(full_resp.path).read_bytes() == png_bytes

    thumb_resp = preview_image_response(lib, root, page, thumb=True, max_edge=320)
    assert thumb_resp.media_type == "image/jpeg"
    assert "max-age=86400" in thumb_resp.headers["cache-control"]
    with Image.open(thumb_resp.path) as im:
        assert max(im.size) <= 320

    def _fail_checked(_row):
        raise AssertionError("Cached intake thumbnail must not re-hash original PNG")

    monkeypatch.setattr(lib, "_checked_path", _fail_checked)
    thumb_resp_2 = preview_image_response(lib, root, page, thumb=True, max_edge=320)
    assert Path(thumb_resp_2.path) == Path(thumb_resp.path)


def test_platform_observer_writes_events_and_spans_without_fsync(tmp_path, monkeypatch):
    obs_dir = tmp_path / "obs"
    observer = PlatformObserver(obs_dir)

    def _forbid_fsync(_fd):
        raise AssertionError("PlatformObserver HTTP telemetry must not call os.fsync per request")

    monkeypatch.setattr(os, "fsync", _forbid_fsync)
    req_id = uuid4()
    with observer.api_span(req_id) as span:
        observer.record_request(
            span=span,
            request_id=req_id,
            route="test_route",
            status=200,
            elapsed_ms=3,
            run={"project_id": "p1"},
        )
    events = [json.loads(line) for line in (obs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    spans = [json.loads(line) for line in (obs_dir / "spans.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1 and events[0]["route"] == "test_route"
    assert len(spans) == 1 and spans[0]["attributes"]["route"] == "test_route"


def test_local_store_verify_path_streams_and_detects_tampering(tmp_path):
    store = LocalStore(tmp_path / "store")
    run_id = uuid4().hex
    payload = b"hello-stream-" * 1024
    rel = f"runs/{run_id}/artifacts/deliverable.docx"
    target = store.root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    ref = {
        "artifact_id": uuid4().hex,
        "path": rel,
        "sha256": sha256(payload).hexdigest(),
        "size_bytes": len(payload),
    }

    verified = store.verify_path(ref)
    assert verified.is_file()
    assert verified.read_bytes() == payload

    tampered_hash = {**ref, "sha256": "0" * 64}
    with pytest.raises(ArtifactIntegrityError) as exc_info:
        store.verify_path(tampered_hash)
    assert exc_info.value.reason == "hash_mismatch"

    tampered_size = {**ref, "size_bytes": len(payload) + 1}
    with pytest.raises(ArtifactIntegrityError) as exc_info:
        store.verify_path(tampered_size)
    assert exc_info.value.reason == "size_mismatch"


def test_semi_finished_progress_tool_events_cache_invalidates_on_append(tmp_path):
    draft_dir = tmp_path / "draft"
    draft_dir.mkdir(parents=True)
    events_file = draft_dir / "tool-events.private.jsonl"
    row1 = {"tool": "bid_tender_xlsx", "arguments": {"source_id": "s1", "sheet": "清单1"}, "ok": True, "time": "2026-12-07T07:00:00Z"}
    events_file.write_text(json.dumps(row1) + "\n", encoding="utf-8")

    first = _parse_tool_events(tmp_path)
    second = _parse_tool_events(tmp_path)
    assert first is second
    assert first["tool_calls"] == 1
    assert first["tender_xlsx_sheets_read"] == {("s1", "清单1")}

    row2 = {"tool": "bid_tender_xlsx", "arguments": {"source_id": "s1", "sheet": "清单2"}, "ok": True, "time": "2026-12-07T07:00:02Z"}
    with events_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row2) + "\n")

    third = _parse_tool_events(tmp_path)
    assert third is not first
    assert third["tool_calls"] == 2
    assert third["tender_xlsx_sheets_read"] == {("s1", "清单1"), ("s1", "清单2")}


def test_render_docx_output_path_writes_valid_package(tmp_path):
    out_path = tmp_path / "export.docx"
    rows = [ExportRow(1, "示例合同", "performance_contract", {"client_name": "测试业主"}, [])]
    result = render_docx(
        "测试导出",
        rows,
        template=None,
        table_index=None,
        mappings=None,
        pictures=[],
        include_gap_note=False,
        output_path=out_path,
    )
    assert result is None
    assert out_path.is_file() and out_path.stat().st_size > 0
    with ZipFile(out_path) as package:
        assert "word/document.xml" in package.namelist()
        assert package.testzip() is None


def test_download_streams_via_verify_path(tmp_path, monkeypatch):
    actor = uuid4()
    project, run = uuid4().hex, uuid4().hex
    secret = (uuid4().hex + uuid4().hex).encode()
    store = LocalStore(tmp_path / "store")
    ref = store.put_bytes(run, "bid.docx", b"streamed-docx-bytes")

    class _DB(_StubDB):
        def get_artifact(self, uid, pid, rid, aid, *, diagnostic=False):
            return {**ref, "role": "bid_docx"}

    monkeypatch.setattr(store, "read_bytes", lambda _r: (_ for _ in ()).throw(AssertionError("should stream via verify_path")))
    app = create_app(
        _DB(actor.hex),  # type: ignore[arg-type]
        SimpleNamespace(store=store),
        staging_root=tmp_path / "staging",
        session_secret=secret,
        secure_cookies=False,
    )
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, SessionSigner(secret).issue(actor))
    resp = client.get(f"/projects/{project}/runs/{run}/artifacts/{ref['artifact_id']}")
    assert resp.status_code == 200
    assert resp.content == b"streamed-docx-bytes"
    assert resp.headers["cache-control"] == "no-store"
