"""Unit tests for Batch 2A company archive enhancements (fields, thumbnails, group rename)."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest

from company_bid.platform.library_m3 import (
    Library,
    MaterialGroupRenameRequest,
    MaterialWrite,
    STRUCTURED_FACT_LABELS,
    _clean_structured_facts,
)


def test_batch2a_structured_facts_accept_new_personnel_and_performance_keys():
    expected_keys = {
        "service_start_date", "service_end_date", "project_manager_name",
        "has_contract_stamp", "has_invoice",
        "registered_major", "initial_issue_date", "birth_month",
        "has_labor_contract", "has_social_security",
    }
    assert expected_keys <= set(STRUCTURED_FACT_LABELS)

    perf = _clean_structured_facts({
        "client_name": "国家管网集团",
        "contract_amount_wan": 180.5,
        "signed_year": "2025",
        "service_start_date": "2025-02-01",
        "service_end_date": "2025-11-30",
        "project_manager_name": "张胜国",
        "has_contract_stamp": True,
        "has_invoice": True,
        "has_acceptance": True,
    })
    assert perf["project_manager_name"] == "张胜国"
    assert perf["has_contract_stamp"] is True and perf["has_invoice"] is True

    staff_write = MaterialWrite.model_validate({
        "name": "二级建造师证",
        "category": "personnel_social_security",
        "structured_facts": {
            "person_name": "张胜国",
            "birth_month": "1982-05",
            "registered_major": "机电工程",
            "initial_issue_date": "2020-04-10",
            "certificate_name": "二级建造师注册证书",
            "certificate_no": "鲁2372011202253577",
            "has_labor_contract": True,
            "has_social_security": False,
            "employment_status": "active",
            "dispatch_status": "available",
        },
    })
    assert staff_write.structured_facts["registered_major"] == "机电工程"
    assert staff_write.structured_facts["birth_month"] == "1982-05"
    assert staff_write.structured_facts["has_labor_contract"] is True

    # Accepts up to 32 keys cleanly, still rejects >32 keys.
    with pytest.raises(ValueError, match="Invalid structured_facts"):
        _clean_structured_facts({f"k{i}": "v" for i in range(33)})


def test_material_group_rename_request_validation():
    req = MaterialGroupRenameRequest.model_validate({
        "group_title": "  2025 淮盐管道杂散电流检测  ",
        "category": "performance_contract",
    })
    assert req.group_title == "2025 淮盐管道杂散电流检测"
    assert req.category == "performance_contract"

    with pytest.raises(Exception):
        MaterialGroupRenameRequest.model_validate({"group_title": "   "})


def test_get_material_thumbnail_caches_jpeg_and_preserves_original(tmp_path):
    orig = tmp_path / "scan.png"
    buf = BytesIO()
    Image.new("RGBA", (1200, 800), (200, 40, 40, 180)).save(buf, format="PNG")
    raw_bytes = buf.getvalue()
    orig.write_bytes(raw_bytes)
    sha = hashlib.sha256(raw_bytes).hexdigest()

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    pdf_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()

    rows = {
        "img": {"format": "png", "sha256": sha, "media_type": "image/png", "filename": "scan.png", "path": orig},
        "pdf": {"format": "pdf", "sha256": pdf_sha, "media_type": "application/pdf", "filename": "doc.pdf", "path": pdf},
    }

    lib = object.__new__(Library)

    @contextmanager
    def fake_tx():
        yield object()

    lib.db = SimpleNamespace(_transaction=fake_tx, _actor=lambda conn, aid: {"user_id": aid})
    lib.store = SimpleNamespace(root=tmp_path)
    lib._material = lambda conn, mid, ver=None: rows[mid]
    lib._checked_path = lambda row: row["path"]

    thumb_path, media_type, filename = lib.get_material_thumbnail("u1", "img", max_edge=240)
    assert media_type == "image/jpeg"
    assert filename == "scan_thumb.jpg"
    assert thumb_path.is_file() and thumb_path != orig
    assert orig.read_bytes() == raw_bytes
    with Image.open(thumb_path) as im:
        assert im.format == "JPEG" and im.mode == "RGB"
        assert max(im.size) == 240

    # Second call serves the cached thumbnail directly.
    mtime_before = thumb_path.stat().st_mtime_ns
    thumb_path2, _, _ = lib.get_material_thumbnail("u1", "img", max_edge=240)
    assert thumb_path2 == thumb_path and thumb_path2.stat().st_mtime_ns == mtime_before

    # Non-image artifacts pass through untouched.
    p_path, p_type, p_name = lib.get_material_thumbnail("u1", "pdf")
    assert (p_path, p_type, p_name) == (pdf, "application/pdf", "doc.pdf")


def test_library_api_routes_wire_thumbnail_and_group_rename(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from company_bid.platform.library_api import install_library_routes

    thumb = tmp_path / "t.jpg"
    Image.new("RGB", (60, 60), "white").save(thumb, format="JPEG")
    full = tmp_path / "f.png"
    Image.new("RGB", (200, 200), "white").save(full, format="PNG")
    calls = []

    class FakeLib:
        def get_material_thumbnail(self, uid, mid, version=None):
            calls.append(("thumb", uid, mid, version))
            return thumb, "image/jpeg", "scan_thumb.jpg"

        def get_material_file(self, uid, mid, version=None):
            calls.append(("full", uid, mid, version))
            return full, "image/png", "scan.png"

        def rename_material_group(self, uid, gk, body):
            calls.append(("rename", uid, gk, body.group_title, body.category))
            return {"group_key": gk, "group_title": body.group_title, "total_count": 3, "updated_count": 3}

    app = FastAPI()
    install_library_routes(app, FakeLib(), lambda: {"user_id": "u-admin"})
    client = TestClient(app)
    mid = "a" * 32

    r_thumb = client.get(f"/company/materials/{mid}/file?version=2&thumb=1")
    assert r_thumb.status_code == 200 and r_thumb.headers["content-type"] == "image/jpeg"
    assert "max-age=86400" in r_thumb.headers["cache-control"]

    r_dl = client.get(f"/company/materials/{mid}/file?thumb=1&download=1")
    assert r_dl.status_code == 200 and r_dl.headers["content-type"] == "image/png"

    r_ren = client.patch("/company/material-groups/perf-2025", json={"group_title": "新业绩名", "category": "performance_contract"})
    assert r_ren.status_code == 200 and r_ren.json()["updated_count"] == 3
    assert calls == [
        ("thumb", "u-admin", mid, 2),
        ("full", "u-admin", mid, None),
        ("rename", "u-admin", "perf-2025", "新业绩名", "performance_contract"),
    ]

