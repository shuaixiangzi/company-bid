"""Offline tests for multimodal vision budget gating + bounded OCR disk cache pruning."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
import random
import sqlite3
from pathlib import Path

from docx import Document
from docx.shared import Inches
from PIL import Image
import pytest

from company_bid.platform import bid_proof_auditor as bpa
from company_bid.platform.archive_assistant_provider import model_cost
from company_bid.platform.final_bid_audit import _extract_document_view
from company_bid.storage import LocalStore


_USAGE = {
    "prompt_tokens": 1070,
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 1070,
    "completion_tokens": 180,
}


def _make_png(seed: int, size: tuple[int, int] = (220, 220)) -> bytes:
    rng = random.Random(seed)
    data = rng.randbytes(size[0] * size[1] * 3)
    im = Image.frombytes("RGB", size, data)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _vision_response(text: str = "营业执照\n企业名称：测试工程有限公司") -> bytes:
    return json.dumps(
        {
            "id": "chat-offline-vision",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": text},
                }
            ],
            "usage": _USAGE,
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _make_transport(calls: list[bytes], text: str = "营业执照\n企业名称：测试工程有限公司"):
    def _transport(endpoint: str, api_key: str, payload: bytes, timeout: float):
        calls.append(payload)
        return 200, _vision_response(text)

    return _transport


def test_deepseek_vision_budget_ledger_exact_cost_and_hard_block(tmp_path: Path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "0.015")
    calls: list[bytes] = []
    transport = _make_transport(calls)

    img1 = _make_png(1)
    img2 = _make_png(2)
    r1 = bpa.ocr_image_bytes_deepseek_vision(img1, store=store, transport=transport, label="a.png")
    assert r1["status"] == "ok"
    assert r1["cached"] is False
    r2 = bpa.ocr_image_bytes_deepseek_vision(img2, store=store, transport=transport, label="b.png")
    assert r2["status"] == "ok"
    assert r2["cached"] is False
    assert len(calls) == 2

    expected_cost = model_cost(_USAGE)
    assert expected_cost is not None and expected_cost <= Decimal("0.007")
    db = sqlite3.connect(store.resolve("assistant-calls") / "ledger.sqlite3")
    try:
        rows = db.execute("SELECT state, charged_upper, operation FROM calls ORDER BY rowid").fetchall()
    finally:
        db.close()
    assert len(rows) == 2
    assert all(row[0] == "completed" for row in rows)
    assert all(row[1] == str(expected_cost) for row in rows)
    assert all(row[2] == "standalone_audit_vision" for row in rows)

    # Budget below the single-page reservation blocks before any HTTP call is made.
    low_store = LocalStore(tmp_path / "store-low")
    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "0.005")
    low_calls: list[bytes] = []
    low_transport = _make_transport(low_calls)
    img3 = _make_png(3)
    blocked = bpa.ocr_image_bytes_deepseek_vision(img3, store=low_store, transport=low_transport, label="c.png")
    assert blocked["status"] == "budget_exceeded"
    assert blocked["cached"] is False
    assert blocked["estimated_cny"] == 0.0
    assert blocked["error_code"] == "assistant_budget_exceeded"
    assert blocked["image_sha256"]
    assert len(low_calls) == 0


def test_deepseek_vision_cache_hit_not_blocked_by_zero_budget(tmp_path: Path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "1")
    calls: list[bytes] = []
    transport = _make_transport(calls)
    img = _make_png(11)

    first = bpa.ocr_image_bytes_deepseek_vision(img, store=store, transport=transport, label="cached.png")
    assert first["status"] == "ok"
    assert first["cached"] is False
    assert len(calls) == 1

    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "0")
    second = bpa.ocr_image_bytes_deepseek_vision(img, store=store, transport=transport, label="cached.png")
    assert second["status"] == "ok"
    assert second["cached"] is True
    assert second["estimated_cny"] == 0.0
    assert len(calls) == 1


def _build_audit_docx_with_images(count: int = 3) -> bytes:
    doc = Document()
    doc.add_heading("三、企业资格证明材料", level=1)
    for i in range(count):
        paragraph = doc.add_paragraph(f"营业执照副本扫描件{i + 1}")
        paragraph.add_run().add_picture(BytesIO(_make_png(100 + i)), width=Inches(2.5))
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_audit_bid_proofs_budget_breaker_reports_unread_pages(tmp_path: Path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    doc_bytes = _build_audit_docx_with_images(3)
    doc = Document(BytesIO(doc_bytes))
    view = _extract_document_view(doc)

    monkeypatch.setenv("COMPANY_BID_AUDIT_VISION_ENGINE", "deepseek")
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "sk-offline-budget-test")
    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "0.005")
    monkeypatch.delenv("COMPANY_BID_INTRANET_OCR_URL", raising=False)

    transport_calls: list[object] = []

    def _forbidden_transport(*args, **kwargs):
        transport_calls.append(1)
        raise AssertionError("budget must block before any HTTP transport call")

    monkeypatch.setattr(bpa, "_dashscope_default_transport", _forbidden_transport)

    result = bpa.audit_bid_proofs(
        doc_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria={},
        bid_deadline=date(2027, 1, 1),
        store=store,
        run_ocr=True,
    )
    ocr = result["ocr"]
    assert ocr["engine"] == "deepseek"
    assert ocr["budget_exceeded"] is True
    assert ocr["status"] == "budget_exceeded"
    assert ocr["recognized_count"] == 0
    assert ocr["failed_count"] == 3
    assert ocr["budget_stopped_count"] == 3
    assert "费用保护上限" in ocr["message"]
    assert "自动暂停" in ocr["message"]
    assert transport_calls == []

    failure_findings = [f for f in result["findings"] if f.get("source") == "ocr_failure"]
    assert failure_findings
    locations = " ".join(f.get("location", "") for f in failure_findings)
    assert "第1张附图" in locations
    assert "第2张附图" in locations
    assert "第3张附图" in locations


def _seed_cache(store: LocalStore, count: int = 6, size: int = 100) -> list[Path]:
    root = store.resolve("standalone-audit-ocr/deepseek-vision/aa")
    paths: list[Path] = []
    payload = b'"' + b"a" * (size - 2) + b'"'
    for i in range(count):
        path = root / f"cache_{i}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        timestamp = 1_700_000_000 + i * 60
        os.utime(path, (timestamp, timestamp))
        paths.append(path)
    return paths


def test_prune_ocr_cache_evicts_oldest_by_files_and_bytes(tmp_path: Path):
    empty = {"removed_files": 0, "removed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    assert bpa.prune_ocr_cache(None) == empty
    assert bpa.prune_ocr_cache(LocalStore(tmp_path / "missing-store")) == empty

    file_store = LocalStore(tmp_path / "store-files")
    files = _seed_cache(file_store, count=6, size=100)
    removed = bpa.prune_ocr_cache(file_store, max_files=3)
    assert removed == {
        "removed_files": 3,
        "removed_bytes": 300,
        "remaining_files": 3,
        "remaining_bytes": 300,
    }
    assert not files[0].exists()
    assert not files[1].exists()
    assert not files[2].exists()
    assert all(path.is_file() for path in files[3:])

    byte_store = LocalStore(tmp_path / "store-bytes")
    files2 = _seed_cache(byte_store, count=6, size=100)
    removed2 = bpa.prune_ocr_cache(byte_store, max_bytes=350)
    assert removed2 == {
        "removed_files": 3,
        "removed_bytes": 300,
        "remaining_files": 3,
        "remaining_bytes": 300,
    }
    assert not files2[0].exists()
    assert not files2[1].exists()
    assert not files2[2].exists()
    assert all(path.is_file() for path in files2[3:])
    assert all(sha256(path.read_bytes()).hexdigest() == sha256(b'"' + b"a" * 98 + b'"').hexdigest() for path in files2[3:])
