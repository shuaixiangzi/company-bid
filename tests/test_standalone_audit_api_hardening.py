"""Offline hardening tests for the Standalone Final Bid Audit HTTP API.

Covers:
- user-facing OCR capability labels (no internal engine/model names)
- 500 error responses never leak Python exception class names or internal messages
- streaming upload-to-disk helper bounds, cleanup, and legacy format hints
- async routes pass staged file paths + staging dir to background starters and clean
  up the staging directory when validation/synchronous startup fails
"""

from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path
import sys
import types
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette.datastructures import UploadFile

from company_bid.platform import standalone_bid_audit_api as api
from company_bid.platform.final_bid_audit import FinalBidValidationError
from company_bid.storage import LocalStore


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_BANNED_OCR_LABEL_TOKENS = ("deepseek-flash", "qwen3.5-ocr", "intranet_paddle", "GPU")


def _make_app(monkeypatch, tmp_path: Path, library) -> FastAPI:
    """Install only the standalone audit routes with a fake logged-in user (no DB/auth)."""
    import company_bid.platform.semi_finished_runner as semi_runner

    preview_mod = types.ModuleType("deepseek_harness.preview")
    preview_mod.wps_registration_reason = lambda: None
    pkg = types.ModuleType("deepseek_harness")
    pkg.__path__ = []  # type: ignore[attr-defined]
    pkg.preview = preview_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepseek_harness", pkg)
    monkeypatch.setitem(sys.modules, "deepseek_harness.preview", preview_mod)
    monkeypatch.setattr(semi_runner, "harness_dir", lambda: tmp_path / "harness")

    app = FastAPI()
    api.install_standalone_bid_audit_routes(
        app,
        object(),
        library,
        lambda: {"user_id": "user-hardening-1"},
    )
    return app


@pytest.mark.parametrize(
    ("engine", "state", "expected_prefix"),
    [
        ("deepseek", "ok", "智能看图已就绪"),
        ("deepseek", "unconfigured", "智能看图未配置密钥"),
        ("dashscope", "ok", "扫描图识别已就绪"),
        ("dashscope", "unconfigured", "扫描图识别未配置密钥"),
        ("intranet_paddle", "ok", "内网扫描图识别已就绪"),
        ("intranet_paddle", "unreachable", "内网扫描图识别暂不可用"),
        ("intranet_paddle", "unconfigured", "未配置扫描图识别"),
    ],
)
def test_capabilities_ocr_labels_are_user_facing(
    monkeypatch, tmp_path: Path, engine: str, state: str, expected_prefix: str
):
    monkeypatch.setattr(api, "configured_audit_vision_engine", lambda: engine)
    monkeypatch.setattr(
        api,
        "deepseek_vision_status",
        lambda: {"ok": state == "ok", "model": "deepseek-flash"},
    )
    monkeypatch.setattr(
        api,
        "dashscope_ocr_status",
        lambda: {"ok": state == "ok", "model": "qwen3.5-ocr"},
    )
    health = {
        "configured": state != "unconfigured",
        "ok": state == "ok",
        "engine": "intranet_paddle",
        "device": "gpu",
    }
    monkeypatch.setattr(api, "intranet_ocr_url", lambda: "" if state == "unconfigured" else "http://127.0.0.1:9")
    monkeypatch.setattr(api, "check_intranet_ocr_health", lambda url, timeout=2.0: dict(health))

    app = _make_app(monkeypatch, tmp_path, SimpleNamespace())
    client = TestClient(app)
    resp = client.get("/standalone-audits/capabilities")
    assert resp.status_code == 200, resp.text
    label = resp.json()["ocr_label"]
    assert label.startswith(expected_prefix), label
    for token in _BANNED_OCR_LABEL_TOKENS:
        assert token not in label


def test_internal_error_responses_do_not_leak_exception_details(monkeypatch, tmp_path: Path):
    store = LocalStore(tmp_path / "store")
    library = SimpleNamespace(store=store)

    def _boom(*args, **kwargs):
        raise RuntimeError("secret_internal_msg")

    monkeypatch.setattr(api, "start_standalone_audit_case_async", _boom)
    monkeypatch.setattr(api, "start_standalone_audit_version_async", _boom)
    monkeypatch.setattr(api, "create_standalone_audit_case_and_run", _boom)
    monkeypatch.setattr(api, "add_standalone_audit_version", _boom)

    app = _make_app(monkeypatch, tmp_path, library)
    client = TestClient(app)

    # Async create (streaming path)
    resp = client.post(
        "/standalone-audits/cases",
        files={"bid_file": ("成品标书.docx", b"PK\x03\x04docx-body", _DOCX_MIME)},
        data={"async_mode": "true"},
    )
    assert resp.status_code == 500
    assert "RuntimeError" not in resp.text and "secret_internal_msg" not in resp.text
    assert resp.json()["detail"] == "标书审核启动异常，请稍后重试。"

    # Async revision (streaming path)
    resp = client.post(
        "/standalone-audits/cases/case_hardening_1/versions",
        files={"bid_file": ("修订版.docx", b"PK\x03\x04docx-body", _DOCX_MIME)},
        data={"async_mode": "true"},
    )
    assert resp.status_code == 500
    assert "RuntimeError" not in resp.text and "secret_internal_msg" not in resp.text
    assert resp.json()["detail"] == "修订版标书审核启动异常，请稍后重试。"

    # Synchronous create + revision
    resp = client.post(
        "/standalone-audits/cases",
        files={"bid_file": ("成品标书.docx", b"PK\x03\x04docx-body", _DOCX_MIME)},
    )
    assert resp.status_code == 500
    assert "RuntimeError" not in resp.text and "secret_internal_msg" not in resp.text
    assert resp.json()["detail"] == "标书审核处理异常，请稍后重试。"

    resp = client.post(
        "/standalone-audits/cases/case_hardening_1/versions",
        files={"bid_file": ("修订版.docx", b"PK\x03\x04docx-body", _DOCX_MIME)},
    )
    assert resp.status_code == 500
    assert "RuntimeError" not in resp.text and "secret_internal_msg" not in resp.text
    assert resp.json()["detail"] == "修订版标书审核异常，请稍后重试。"

    # Failed async starts must clean up every staging directory.
    staging_root = store.root / "standalone-audit-staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []


def test_async_create_streams_to_staging_paths_and_hands_off(monkeypatch, tmp_path: Path):
    store = LocalStore(tmp_path / "store")
    captured: dict[str, object] = {}

    def _fake_start(*args, **kwargs):
        captured.update(kwargs)
        return {"accepted": True, "progress_id": "aud_hardening123456", "status": "running"}

    monkeypatch.setattr(api, "start_standalone_audit_case_async", _fake_start)
    app = _make_app(monkeypatch, tmp_path, SimpleNamespace(store=store))
    client = TestClient(app)

    bid_blob = b"PK\x03\x04" + b"bid" * 400
    tender_blob = b"%PDF-1.7 tender body"

    resp = client.post(
        "/standalone-audits/cases",
        files={
            "bid_file": ("成品标书.docx", bid_blob, _DOCX_MIME),
            "tender_files": ("招标文件.pdf", tender_blob, "application/pdf"),
        },
        data={"async_mode": "true", "title": "流式暂存测试"},
    )
    assert resp.status_code == 202, resp.text
    assert captured["bid_bytes"] is None
    bid_path = captured["bid_path"]
    assert isinstance(bid_path, Path) and bid_path.is_file()
    assert bid_path.read_bytes() == bid_blob
    tender_paths = captured["tender_paths"]
    assert tender_paths is not None and len(tender_paths) == 1
    tender_name, tender_path = tender_paths[0]
    assert tender_name == "招标文件.pdf"
    assert isinstance(tender_path, Path) and tender_path.read_bytes() == tender_blob
    staging_dir = captured["staging_dir"]
    assert isinstance(staging_dir, Path) and staging_dir.is_dir()
    assert staging_dir.is_relative_to(store.root / "standalone-audit-staging")
    # Successful handoff keeps the staging files for the background worker.
    assert bid_path.is_file() and tender_path.is_file()


def test_stream_bounded_upload_to_file_success(tmp_path: Path):
    stage = tmp_path / "stage"
    for filename, content in (
        ("成品标书.docx", b"PK\x03\x04" + b"docx" * 2048),
        ("招标附件.PDF", b"%PDF-1.7 " + b"pdf" * 512),
    ):
        upload = UploadFile(file=BytesIO(content), filename=filename)
        name, path, total = asyncio.run(
            api._stream_bounded_upload_to_file(
                upload, 10 * 1024 * 1024, "成品标书", stage, "bid"
            )
        )
        assert name == filename
        assert total == len(content)
        assert path == stage / f"bid{Path(filename).suffix.lower()}"
        assert path.is_file() and path.read_bytes() == content


def test_stream_bounded_upload_to_file_rejects_oversize_without_leftovers(tmp_path: Path):
    stage = tmp_path / "stage"
    upload = UploadFile(file=BytesIO(b"x" * 25), filename="oversize.docx")
    with pytest.raises(FinalBidValidationError) as exc_info:
        asyncio.run(
            api._stream_bounded_upload_to_file(upload, 10, "成品标书", stage, "bid")
        )
    message = str(exc_info.value)
    assert "成品标书" in message
    assert "体积超过上限" in message
    assert "体积瘦身" in message
    assert not (stage / "bid.docx").exists()
    assert list(stage.glob("*")) == []


def test_stream_bounded_upload_to_file_rejects_empty_without_leftovers(tmp_path: Path):
    stage = tmp_path / "stage"
    upload = UploadFile(file=BytesIO(b""), filename="empty.pdf")
    with pytest.raises(FinalBidValidationError) as exc_info:
        asyncio.run(
            api._stream_bounded_upload_to_file(upload, 1024, "成品标书", stage, "bid")
        )
    assert "为空文件" in str(exc_info.value)
    assert not (stage / "bid.pdf").exists()
    assert list(stage.glob("*")) == []


def test_stream_bounded_upload_to_file_legacy_doc_hint(tmp_path: Path):
    stage = tmp_path / "stage"
    upload = UploadFile(file=BytesIO(b"legacy-doc"), filename="旧标书.doc")
    with pytest.raises(FinalBidValidationError) as exc_info:
        asyncio.run(
            api._stream_bounded_upload_to_file(upload, 1024, "成品标书", stage, "bid")
        )
    message = str(exc_info.value)
    assert "旧版 Office 格式" in message
    assert ".docx / .pdf" in message
    assert not stage.exists() or list(stage.glob("*")) == []


def test_collect_tender_uploads_to_files_validates_count_and_streams(tmp_path: Path):
    stage = tmp_path / "stage"
    tender_files = [
        UploadFile(file=BytesIO(b"%PDF-1.7 one"), filename="招标.pdf"),
        UploadFile(file=BytesIO(b"xlsx-bytes"), filename="清单.xlsx"),
    ]
    collected = asyncio.run(
        api._collect_tender_uploads_to_files(None, tender_files, stage)
    )
    assert [name for name, _ in collected] == ["招标.pdf", "清单.xlsx"]
    assert [path.name for _, path in collected] == ["tender_1.pdf", "tender_2.xlsx"]
    assert [path.read_bytes() for _, path in collected] == [b"%PDF-1.7 one", b"xlsx-bytes"]

    too_many = [
        UploadFile(file=BytesIO(b"x"), filename=f"t{i}.pdf")
        for i in range(api._MAX_TENDER_FILES + 1)
    ]
    with pytest.raises(FinalBidValidationError) as exc_info:
        asyncio.run(api._collect_tender_uploads_to_files(None, too_many, tmp_path / "stage2"))
    assert "最多上传" in str(exc_info.value)


def test_effective_max_bid_bytes_env_override(monkeypatch):
    monkeypatch.delenv("COMPANY_BID_STANDALONE_AUDIT_MAX_BID_MB", raising=False)
    assert api._effective_max_bid_bytes() == api._MAX_BID_BYTES
    assert api._MAX_BID_BYTES >= 500 * 1024 * 1024

    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_BID_MB", "300")
    assert api._effective_max_bid_bytes() == 300 * 1024 * 1024

    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_BID_MB", "not-a-number")
    assert api._effective_max_bid_bytes() == api._MAX_BID_BYTES

    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_BID_MB", "0")
    assert api._effective_max_bid_bytes() == api._MAX_BID_BYTES
