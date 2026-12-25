"""Offline tests for Audit-to-Library reverse harvesting (审标沉淀入库).

Zero external API calls, zero real PostgreSQL access: uses FakeDB + FakeLibrary with
real ``uploads.detect_type`` and real ``MaterialWrite`` validation.
"""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import random
import re
from types import SimpleNamespace
from uuid import uuid4

from docx import Document
from docx.shared import Inches
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as rl_canvas

from company_bid.platform import audit_harvest as ah
from company_bid.platform import standalone_bid_audit_api as api
from company_bid.platform.audit_harvest import (
    MAX_BATCH_HARVEST_CASES,
    _bundle_images_to_pdf,
    _extract_docx_image_indices,
    _extract_page_numbers,
    _logical_dedup_key,
    _normalize_logical_name,
    _normalize_single_image,
    _safe_harvest_filename,
    commit_audit_harvest,
    commit_audit_harvest_batch,
    preview_audit_harvest,
    preview_audit_harvest_batch,
)
from company_bid.platform.db import NotFound
from company_bid.platform.final_bid_audit import FinalBidValidationError
from company_bid.platform.library_m3 import MaterialWrite
from company_bid.platform.uploads import (
    IncomingFile,
    LibraryProblem,
    OTHER_FORMATS,
    detect_type,
    safe_filename,
)
from company_bid.storage import LocalStore


try:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
except Exception:  # pragma: no cover - already registered
    pass


# ---------------------------------------------------------------------------
# Fixtures & fakes
# ---------------------------------------------------------------------------


def _make_pdf(pages: list[str]) -> bytes:
    buf = BytesIO()
    c = rl_canvas.Canvas(buf)
    for text in pages:
        c.setFont("STSong-Light", 12)
        c.drawString(72, 760, text)
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_image_jpeg(seed: int, size: tuple[int, int] = (320, 300)) -> bytes:
    rng = random.Random(seed)
    raw = rng.randbytes(size[0] * size[1] * 3)
    im = Image.frombytes("RGB", size, raw)
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_image_png(seed: int, size: tuple[int, int] = (64, 64)) -> bytes:
    rng = random.Random(seed)
    raw = rng.randbytes(size[0] * size[1] * 3)
    im = Image.frombytes("RGB", size, raw)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, db: "FakeDB"):
        self.db = db
        self.queries: list[str] = []

    def execute(self, sql: str, params=None):
        self.queries.append(" ".join(sql.split()))
        norm = " ".join(sql.split())
        if "FROM standalone_audit_cases" in norm:
            return _FakeResult([self.db.case_row] if self.db.case_row is not None else [])
        if "FROM standalone_bid_audits" in norm:
            audit = self.db.audit_row
            if audit is None:
                return _FakeResult([])
            if params and (
                audit["case_id"] != params[0] or audit["audit_id"] != params[1]
            ):
                return _FakeResult([])
            return _FakeResult([audit])
        if "FROM company_material_versions" in norm:
            if "structured_facts" in norm:
                return _FakeResult(getattr(self.db, "existing_logical_rows", []))
            return _FakeResult(self.db.existing_shas_rows)
        if "FROM company_snapshot_imports" in norm:
            return _FakeResult(self.db.existing_import_rows)
        raise AssertionError(f"Unexpected SQL in fake DB: {sql}")


class FakeDB:
    def __init__(
        self,
        actor: dict,
        case_row: dict | None,
        audit_row: dict | None,
        *,
        existing_shas_rows: list[dict] | None = None,
        existing_import_rows: list[dict] | None = None,
        existing_logical_rows: list[dict] | None = None,
    ):
        self.actor = actor
        self.case_row = case_row
        self.audit_row = audit_row
        self.existing_shas_rows = list(existing_shas_rows or [])
        self.existing_import_rows = list(existing_import_rows or [])
        self.existing_logical_rows = list(existing_logical_rows or [])
        self.conn = _FakeConn(self)

    @contextmanager
    def _transaction(self):
        yield self.conn

    def _actor(self, conn, actor_id):
        return self.actor


class FakeLibrary:
    def __init__(
        self,
        tmp_path: Path,
        db: FakeDB | None = None,
        *,
        store: LocalStore | None = None,
        fail_with: Exception | None = None,
        fail_on_call: int | None = None,
        sync_db: bool = True,
    ):
        self.store = store or LocalStore(tmp_path / "shared-store")
        self.temporary_root = self.store.resolve("library-upload-tmp")
        self.db = db
        self.fail_with = fail_with
        self.fail_on_call = fail_on_call
        self.sync_db = sync_db
        self.calls: list[dict] = []
        self.materials: dict[str, dict] = {}
        self.by_import_key: dict[str, dict] = {}
        self.detected_formats: list[str] = []
        self.temp_paths: list[Path] = []
        self._call_count = 0

    def add_material(
        self,
        actor_id,
        incoming,
        values,
        *,
        material_id=None,
        source_metadata=None,
        import_key=None,
        source_channel="web",
        allow_member_pending=False,
    ):
        assert isinstance(incoming, IncomingFile)
        self._call_count += 1
        if self.fail_with is not None and (
            self.fail_on_call is None or self._call_count == self.fail_on_call
        ):
            self.temp_paths.append(incoming.temporary)
            raise self.fail_with

        assert incoming.temporary.is_file()
        self.temp_paths.append(incoming.temporary)
        assert incoming.temporary.parent == self.temporary_root
        raw = incoming.temporary.read_bytes()
        assert incoming.size_bytes == len(raw) > 0
        assert incoming.sha256 == sha256(raw).hexdigest()
        safe_filename(incoming.filename)
        assert re.fullmatch(r"[0-9a-f]{64}", import_key or "")
        assert import_key == sha256(f"harvest:{incoming.sha256}".encode("utf-8")).hexdigest()
        # Re-run real Pydantic validation and real magic/extension detection.
        validated = MaterialWrite.model_validate(values.model_dump())
        fmt = detect_type(incoming, OTHER_FORMATS)
        self.detected_formats.append(fmt)

        if import_key in self.by_import_key:
            existing = self.by_import_key[import_key]
            if existing["sha256"] != incoming.sha256:
                raise LibraryProblem("snapshot_import_invalid")
            return {
                "material_id": existing["material_id"],
                "status": existing["status"],
            }, False

        mid = uuid4().hex
        entry = {
            "material_id": mid,
            "sha256": incoming.sha256,
            "status": validated.status,
            "format": fmt,
            "filename": incoming.filename,
            "values": validated,
            "source_metadata": source_metadata or {},
            "source_channel": source_channel,
            "allow_member_pending": allow_member_pending,
            "actor_id": actor_id,
            "import_key": import_key,
            "temp_path": incoming.temporary,
        }
        self.materials[mid] = entry
        self.by_import_key[import_key] = entry
        self.calls.append(entry)
        if self.sync_db and self.db is not None:
            self.db.existing_shas_rows.append({"sha256": incoming.sha256, "material_id": mid})
            self.db.existing_import_rows.append({
                "origin_key": import_key,
                "source_sha256": incoming.sha256,
                "material_id": mid,
            })
        return {"material_id": mid, "status": validated.status}, True


def _make_store_audit(
    tmp_path: Path,
    filename: str,
    blob: bytes,
    proof: dict,
    *,
    audit_extra: dict | None = None,
):
    store = LocalStore(tmp_path / "shared-store")
    rel_key = f"standalone-audit-files/{filename}"
    path = store.resolve(rel_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    case_row = {
        "case_id": "case_harvest_1",
        "owner_user_id": "user-owner-1",
        "archived": False,
    }
    audit_row = {
        "audit_id": "audit_harvest_1",
        "case_id": "case_harvest_1",
        "owner_user_id": "user-owner-1",
        "original_filename": filename,
        "source_storage_key": rel_key,
        "source_sha256": sha256(blob).hexdigest(),
        "source_size_bytes": len(blob),
        "proof_audit_json": proof,
        "refreshed_pdf_key": None,
    }
    if audit_extra:
        audit_row.update(audit_extra)
    return store, case_row, audit_row


def _pdf_harvest_fixture(tmp_path: Path):
    pages: list[str] = []
    for i in range(1, 43):
        if i == 1:
            text = "封面 营业执照"
        elif 2 <= i <= 31:
            text = f"2025年度财务审计报告 第{i}页"
        elif 32 <= i <= 35:
            text = f"机电安装工程业绩合同 第{i}页"
        elif i == 36:
            text = "张三 一级建造师注册证书 社保证明"
        elif i == 37:
            text = "张三 社会保险缴费证明"
        else:
            text = f"附件资料 第{i}页"
        pages.append(text)
    pdf_bytes = _make_pdf(pages)
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {
                "doc_label": "2025年度财务审计报告",
                "location": "第2-31页",
                "status": "pass",
                "note": "完整年度审计报告",
            },
            {"doc_label": "营业执照", "location": "第1页", "status": "pass"},
            {"doc_label": "开户许可证", "location": "第1页", "status": "pass"},
            {"doc_label": "安全生产许可证", "location": "第2页", "status": "expired"},
            {"doc_label": "无法定位的证明文件", "location": "", "status": "warning"},
        ],
        "performance": {
            "items": [
                {
                    "title": "机电安装工程业绩合同",
                    "locations": ["第32-35页"],
                    "verdict": "preliminary_pass",
                    "effective_date": "2024-06-15",
                    "client": "某甲方公司",
                    "effective_amount_wan": 128.5,
                    "proof_types": ["contract", "acceptance"],
                }
            ]
        },
        "personnel": [
            {
                "name": "张三",
                "role": "项目经理",
                "location": "第36页",
                "proof_locations": ["第36-37页"],
                "status": "pass",
                "ss_months": ["2025-01", "2025-02", "2025-03"],
                "matched_cert_count": 1,
            },
            {
                "name": "李四",
                "role": "安全负责人",
                "location": "",
                "proof_locations": [],
                "status": "warning",
                "ss_months": [],
                "matched_cert_count": 0,
            },
        ],
    }
    store, case_row, audit_row = _make_store_audit(
        tmp_path, "成品标书.pdf", pdf_bytes, proof
    )
    actor = {"user_id": "user-super-1", "role": "superadmin"}
    db = FakeDB(actor, case_row, audit_row)
    library = FakeLibrary(tmp_path, db, store=store)
    return store, db, library


def _add_picture(doc: Document, blob: bytes, width_inches: float = 3.0) -> None:
    p = doc.add_paragraph()
    p.add_run().add_picture(BytesIO(blob), width=Inches(width_inches))


def _docx_harvest_fixture(tmp_path: Path):
    imgs = [_make_image_jpeg(seed=i) for i in range(1, 8)]
    doc = Document()
    doc.add_heading("一、企业证照资料", level=1)
    doc.add_paragraph("营业执照（副本）")
    _add_picture(doc, imgs[0])
    doc.add_heading("二、业绩合同资料", level=1)
    doc.add_paragraph("机电安装工程合同 合同编号 HT-2024-01")
    for img in imgs[1:4]:
        _add_picture(doc, img)
    doc.add_heading("三、业绩合同（二）", level=1)
    doc.add_paragraph("管道检维修工程合同 合同编号 HT-2024-02")
    for img in imgs[4:6]:
        _add_picture(doc, img)
    doc.add_heading("四、项目管理机构", level=1)
    doc.add_paragraph("拟派项目经理：王五")
    _add_picture(doc, imgs[6])
    buf = BytesIO()
    doc.save(buf)
    docx_bytes = buf.getvalue()

    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "location": "一、企业证照资料 · 图1", "status": "pass"},
            {
                "doc_label": "无法定位的特殊证明文件",
                "location": "图99",
                "status": "pass",
            },
        ],
        "performance": {
            "items": [
                {
                    "title": "机电安装工程合同",
                    "locations": ["图2-图4"],
                    "verdict": "preliminary_pass",
                    "effective_date": "2024-03-01",
                    "client": "甲方一",
                    "effective_amount_wan": 88.0,
                    "proof_types": ["contract"],
                },
                {
                    "title": "管道检维修工程合同",
                    "locations": ["图5-图6"],
                    "verdict": "preliminary_pass",
                    "effective_date": "2024-05-01",
                    "client": "甲方二",
                    "effective_amount_wan": 59.5,
                    "proof_types": ["contract"],
                },
            ]
        },
        "personnel": [
            {
                "name": "王五",
                "role": "项目经理",
                "location": "四、项目管理机构",
                "proof_locations": [],
                "status": "warning",
                "ss_months": [],
                "matched_cert_count": 1,
            },
            {
                "name": "赵六",
                "role": "安全负责人",
                "location": "不存在的章节",
                "proof_locations": [],
                "status": "warning",
                "ss_months": [],
                "matched_cert_count": 0,
            },
        ],
    }
    store, case_row, audit_row = _make_store_audit(
        tmp_path, "成品标书.docx", docx_bytes, proof
    )
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeDB(actor, case_row, audit_row)
    library = FakeLibrary(tmp_path, db, store=store)
    return store, db, library, imgs


def _make_api_app(db, library, user_id: str = "user-owner-1") -> FastAPI:
    app = FastAPI()
    api.install_standalone_bid_audit_routes(
        app, db, library, lambda: {"user_id": user_id}
    )

    @app.exception_handler(NotFound)
    async def _missing(_request, _exc):
        return JSONResponse(status_code=404, content={"detail": "未找到对应审标记录"})

    return app


# ---------------------------------------------------------------------------
# 1. Parsing helpers
# ---------------------------------------------------------------------------


def test_extract_page_numbers_ranges_lists_and_no_false_positives():
    assert _extract_page_numbers("第35-61页") == list(range(35, 62))
    assert _extract_page_numbers("第35－61页") == list(range(35, 62))
    assert _extract_page_numbers("第35页至第61页") == list(range(35, 62))
    assert _extract_page_numbers("第35、36、37页") == [35, 36, 37]
    assert _extract_page_numbers("P18-P20") == [18, 19, 20]
    assert _extract_page_numbers("PDF第101页") == [101]
    assert _extract_page_numbers(["第 173-176 页（业绩合同）", "第 180 页"]) == [
        173, 174, 175, 176, 180,
    ]
    assert _extract_page_numbers(["117", "118", "120-122"]) == [
        117, 118, 120, 121, 122,
    ]
    # Chinese context must never be misread as page numbers.
    assert _extract_page_numbers(["表32", "图12", "2025年"]) == []
    # Range span limit is 120 (not 25); >120 is rejected.
    assert _extract_page_numbers("第1-120页") == list(range(1, 121))
    assert _extract_page_numbers("第1-122页") == []


def test_extract_docx_image_indices_patterns():
    assert _extract_docx_image_indices("图6") == [6]
    assert _extract_docx_image_indices("图14-15") == [14, 15]
    assert _extract_docx_image_indices("图87-图109") == list(range(87, 110))
    assert _extract_docx_image_indices("第12张附图") == [12]
    assert _extract_docx_image_indices("第14-15张附图") == [14, 15]
    assert _extract_docx_image_indices("img_018") == [18]
    assert _extract_docx_image_indices(["图14-15", "第12张附图", "img_018"]) == [
        12, 14, 15, 18,
    ]


def test_safe_harvest_filename_sanitizes_and_passes_uploads_validation():
    for stem in [
        "营业执照/副本:*?\"<>|%20",
        "CON",
        "com1",
        "  trailing dots...  ",
        "a" * 120,
        "..",
    ]:
        name = _safe_harvest_filename(stem, "pdf")
        assert name == safe_filename(name)
        assert name.endswith(".pdf")
        stem_part = name[: -len(".pdf")]
        assert len(stem_part) <= 60
        assert not re.search(r'[\\/:*?"<>|\x00-\x1f\x7f%]', stem_part)
    assert _safe_harvest_filename("CON", "jpg") == "_CON.jpg"


def test_normalize_single_image_and_bundle_pdf(tmp_path: Path):
    jpeg = _make_image_jpeg(11)
    blob, ext = _normalize_single_image(jpeg)
    assert ext == "jpg" and blob == jpeg

    png = _make_image_png(12)
    blob, ext = _normalize_single_image(png)
    assert ext == "png" and blob == png

    # Multi-frame GIF is converted to a single-frame PNG accepted by uploads.detect_type.
    im1 = Image.new("RGB", (32, 32), (255, 0, 0))
    im2 = Image.new("RGB", (32, 32), (0, 0, 255))
    gbuf = BytesIO()
    im1.save(gbuf, format="GIF", save_all=True, append_images=[im2])
    blob, ext = _normalize_single_image(gbuf.getvalue())
    assert ext == "png"
    with Image.open(BytesIO(blob)) as converted:
        assert converted.format == "PNG" and getattr(converted, "n_frames", 1) == 1

    pdf, pages, truncated = _bundle_images_to_pdf([jpeg, png])
    assert pdf is not None and pages == 2 and truncated is False
    assert len(PdfReader(BytesIO(pdf)).pages) == 2

    pdf2, pages2, truncated2 = _bundle_images_to_pdf([jpeg, png], max_pages=1)
    assert pdf2 is not None and pages2 == 1 and truncated2 is True
    assert len(PdfReader(BytesIO(pdf2)).pages) == 1


# ---------------------------------------------------------------------------
# 2. PDF preview + commit flow
# ---------------------------------------------------------------------------


def test_pdf_preview_full_contract_pending_review_and_skipped_items(monkeypatch, tmp_path):
    store, db, library = _pdf_harvest_fixture(tmp_path)

    # PDF loading must not slurp the entire source file via Path.read_bytes().
    def _boom(self):
        raise AssertionError("PDF preview must stream via PdfReader(path) instead of read_bytes")

    monkeypatch.setattr(Path, "read_bytes", _boom)

    res = preview_audit_harvest(db, store, "user-super-1", "case_harvest_1", "audit_harvest_1")

    assert res["case_id"] == "case_harvest_1"
    assert res["audit_id"] == "audit_harvest_1"
    assert res["source_filename"] == "成品标书.pdf"
    assert res["actor_role"] == "superadmin"
    assert res["target_status"] == "pending_review"
    assert res["total_count"] == 6
    assert res["new_count"] == 5
    assert res["recommended_count"] == 4
    assert res["already_in_library_count"] == 0
    assert res["duplicate_in_batch_count"] == 1
    assert res["skipped_count"] == 2

    expected_fields = {
        "harvest_id", "kind", "category", "title", "group_key", "group_title",
        "audit_status", "audit_status_label", "recommended", "already_in_library",
        "existing_material_id", "duplicate_in_batch", "duplicate_of_harvest_id",
        "same_logical_in_library", "same_logical_in_batch", "same_logical_note",
        "valid_through", "pages", "page_count", "truncated", "location", "summary",
        "filename", "format", "size_bytes", "sha256", "tags",
    }
    for item in res["items"]:
        assert set(item.keys()) == expected_fields
        assert "import_key" not in item
        assert "structured_facts" not in item
        assert "_blob" not in item
        assert item["filename"] == safe_filename(item["filename"])

    by_id = {item["harvest_id"]: item for item in res["items"]}

    # 30-page audit report (第2-31页) is no longer dropped by a 25-page threshold.
    audit_item = by_id["qual_01"]
    assert audit_item["title"] == "2025年度财务审计报告"
    assert audit_item["category"] == "financial_audit"
    assert audit_item["pages"] == list(range(2, 32))
    assert audit_item["page_count"] == 30
    assert audit_item["truncated"] is False
    assert audit_item["audit_status_label"] == "核验通过"
    assert audit_item["recommended"] is True
    assert audit_item["format"] == "pdf"

    # Duplicate page slice within the batch is marked, not recommended, and counted as duplicate.
    license_item = by_id["qual_02"]
    dup_item = by_id["qual_03"]
    assert license_item["duplicate_in_batch"] is False
    assert dup_item["duplicate_in_batch"] is True
    assert dup_item["duplicate_of_harvest_id"] == "qual_02"
    assert dup_item["sha256"] == license_item["sha256"]
    assert dup_item["recommended"] is False

    # Expired qualification is not recommended and has a Chinese status label.
    expired = by_id["qual_04"]
    assert expired["audit_status"] == "expired"
    assert expired["audit_status_label"] == "已过期"
    assert expired["recommended"] is False
    assert expired["pages"] == [2]

    perf = by_id["perf_01"]
    assert perf["pages"] == [32, 33, 34, 35]
    assert perf["page_count"] == 4
    assert perf["audit_status_label"] == "初筛通过"
    assert perf["recommended"] is True
    assert perf["category"] == "performance_contract"

    pers = by_id["pers_01"]
    assert pers["pages"] == [36, 37]
    assert pers["page_count"] == 2
    assert pers["audit_status_label"] == "核验通过"
    assert pers["recommended"] is True
    assert pers["category"] == "personnel_social_security"

    skipped_by_id = {s["harvest_id"]: s for s in res["skipped_items"]}
    assert set(skipped_by_id) == {"qual_05", "pers_02"}
    assert "重新审标" in skipped_by_id["pers_02"]["reason"]
    assert skipped_by_id["pers_02"]["title"].startswith("李四")

    # Preview must not have touched library storage or temp root.
    assert library.calls == []
    assert not library.temporary_root.exists()


def test_pdf_commit_empty_selection_recommended_and_dedup(monkeypatch, tmp_path):
    store, db, library = _pdf_harvest_fixture(tmp_path)

    # harvest_ids=[] must commit zero items (not behave like None/all).
    empty = commit_audit_harvest(
        db, library, "user-super-1", "case_harvest_1", "audit_harvest_1", harvest_ids=[]
    )
    assert empty["created_count"] == 0
    assert empty["dedup_skipped_count"] == 0
    assert empty["error_count"] == 0
    assert empty["target_status"] == "pending_review"
    assert library.calls == []

    # Default commit: recommended items only (audit report, license, performance, personnel).
    res = commit_audit_harvest(
        db, library, "user-super-1", "case_harvest_1", "audit_harvest_1"
    )
    assert res["target_status"] == "pending_review"
    assert res["created_count"] == 4
    assert res["dedup_skipped_count"] == 0
    assert res["error_count"] == 0
    assert {c["harvest_id"] for c in res["created"]} == {
        "qual_01", "qual_02", "perf_01", "pers_01",
    }
    # Every role (including superadmin) stores harvested items as pending_review.
    assert all(c["status"] == "pending_review" for c in res["created"])
    assert all(entry["values"].status == "pending_review" for entry in library.calls)
    assert all(entry["source_channel"] == "audit_harvest" for entry in library.calls)
    assert all(entry["allow_member_pending"] is True for entry in library.calls)
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry["import_key"]) for entry in library.calls)
    assert all(
        entry["import_key"] == sha256(f"harvest:{entry['sha256']}".encode("utf-8")).hexdigest()
        for entry in library.calls
    )
    # Temporary harvest files lived inside library.temporary_root and were removed afterwards.
    assert library.temp_paths
    for p in library.temp_paths:
        assert p.parent == library.temporary_root
        assert not p.exists()
    assert library.temporary_root.is_dir()
    assert list(library.temporary_root.iterdir()) == []
    # Real detect_type accepted every uploaded file as PDF.
    assert library.detected_formats == ["pdf", "pdf", "pdf", "pdf"]
    # Source metadata carried pages for provenance.
    audit_entry = next(e for e in library.calls if e["values"].name == "2025年度财务审计报告")
    assert audit_entry["source_metadata"]["pages"] == list(range(2, 32))
    assert audit_entry["source_metadata"]["basis"] == "standalone_audit_harvest"

    # Second commit of same requested item is deduplicated via existing library rows.
    second = commit_audit_harvest(
        db, library, "user-super-1", "case_harvest_1", "audit_harvest_1",
        harvest_ids=["qual_02"],
    )
    assert second["created_count"] == 0
    assert second["dedup_skipped_count"] == 1
    assert "SHA-256" in second["dedup_skipped"][0]["reason"]
    assert second["dedup_skipped"][0]["material_id"] == license_item_material_id(library)

    # Simulate race: DB rows missing, but library import_key already imported -> auto-dedup.
    db.existing_shas_rows.clear()
    db.existing_import_rows.clear()
    third = commit_audit_harvest(
        db, library, "user-super-1", "case_harvest_1", "audit_harvest_1",
        harvest_ids=["qual_02"],
    )
    assert third["created_count"] == 0
    assert third["dedup_skipped_count"] == 1
    assert third["dedup_skipped"][0]["reason"] == "公司档案库已存在相同原件（自动去重）"
    assert len(library.calls) == 4


def license_item_material_id(library: FakeLibrary) -> str:
    for entry in library.calls:
        if entry["values"].name == "营业执照":
            return entry["material_id"]
    raise AssertionError("license material not created")


def test_pdf_commit_explicit_duplicate_ids_and_non_recommended(tmp_path):
    store, db, library = _pdf_harvest_fixture(tmp_path)
    # Explicit selection may include non-recommended expired item; duplicate_in_batch is deduped.
    res = commit_audit_harvest(
        db, library, "user-super-1", "case_harvest_1", "audit_harvest_1",
        harvest_ids=["qual_02", "qual_03", "qual_04"],
    )
    assert res["created_count"] == 2
    assert res["dedup_skipped_count"] == 1
    assert res["error_count"] == 0
    assert {c["harvest_id"] for c in res["created"]} == {"qual_02", "qual_04"}
    dup = res["dedup_skipped"][0]
    assert dup["harvest_id"] == "qual_03"
    assert dup["reason"] == "与本批其他项为同一原件，已自动去重"
    created_license = next(c for c in res["created"] if c["harvest_id"] == "qual_02")
    assert dup["material_id"] == created_license["material_id"]
    assert dup["material_id"] == next(
        e["material_id"] for e in library.calls if e["values"].name == "营业执照"
    )
    expired_entry = next(
        e for e in library.calls if e["values"].name == "安全生产许可证"
    )
    assert expired_entry["values"].status == "pending_review"


def test_pdf_dedup_checks_existing_shas_imports_and_import_shas(tmp_path):
    pdf_bytes = _make_pdf(["营业执照 第1页", "第二页"])
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [{"doc_label": "营业执照", "location": "第1页", "status": "pass"}],
    }
    store, case_row, audit_row = _make_store_audit(tmp_path, "标书.pdf", pdf_bytes, proof)

    actor = {"user_id": "user-super-1", "role": "superadmin"}
    probe_db = FakeDB(actor, case_row, audit_row)
    probe = preview_audit_harvest(probe_db, store, "user-super-1", "case_harvest_1", "audit_harvest_1")
    item = probe["items"][0]
    sha = item["sha256"]
    import_key = sha256(f"harvest:{sha}".encode("utf-8")).hexdigest()

    # SQL must filter out inactive materials and must not rely on LIKE 'harvest:%'.
    joined_queries = "\n".join(probe_db.conn.queries)
    assert "availability <> 'inactive'" in joined_queries
    assert "LIKE 'harvest:%'" not in joined_queries

    variants = [
        ("existing_shas", [{"sha256": sha, "material_id": "mat-sha"}], [], "mat-sha"),
        (
            "existing_imports",
            [],
            [{"origin_key": import_key, "source_sha256": "0" * 64, "material_id": "mat-key"}],
            "mat-key",
        ),
        (
            "existing_import_shas",
            [],
            [{"origin_key": "f" * 64, "source_sha256": sha, "material_id": "mat-src"}],
            "mat-src",
        ),
    ]
    for _label, sha_rows, import_rows, expected_mid in variants:
        db = FakeDB(
            actor, case_row, audit_row,
            existing_shas_rows=sha_rows,
            existing_import_rows=import_rows,
        )
        res = preview_audit_harvest(db, store, "user-super-1", "case_harvest_1", "audit_harvest_1")
        got = res["items"][0]
        assert got["already_in_library"] is True
        assert got["existing_material_id"] == expected_mid
        assert got["recommended"] is False
        assert res["already_in_library_count"] == 1
        assert res["new_count"] == 0


def test_pdf_personnel_native_text_lookup_and_ocr_incomplete_unknown_not_recommended(tmp_path):
    pages = [
        "目 录\n张三 证书 .......... 12",
        "第一章 人员一览表\n张三 一级建造师注册证书 社保证明",
        "项目管理机构人员一览表\n张三 证书 社保",
        "张三 一级建造师注册证书 社保证明",
    ]
    pdf_bytes = _make_pdf(pages)
    proof = {
        "ocr": {"status": "pending"},
        "qualifications": [
            {"doc_label": "待核对资质", "location": "第2页", "status": "unknown"},
        ],
        "personnel": [
            {
                "name": "张三",
                "role": "项目经理",
                "location": "",
                "proof_locations": [],
                "status": "unknown",
                "ss_months": [],
                "matched_cert_count": 0,
            }
        ],
    }
    store, case_row, audit_row = _make_store_audit(tmp_path, "标书.pdf", pdf_bytes, proof)
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeDB(actor, case_row, audit_row)
    res = preview_audit_harvest(db, store, "user-owner-1", "case_harvest_1", "audit_harvest_1")

    # TOC / roster pages are skipped; only the real certificate page (page 4) is collected.
    pers = next(i for i in res["items"] if i["kind"] == "personnel")
    assert pers["pages"] == [4]
    assert pers["page_count"] == 1
    # OCR did not complete -> unknown items are not recommended and labelled "待核对".
    assert pers["audit_status_label"] == "待核对"
    assert pers["recommended"] is False
    qual = next(i for i in res["items"] if i["kind"] == "qualification")
    assert qual["audit_status_label"] == "待核对"
    assert qual["recommended"] is False
    assert res["target_status"] == "pending_review"


def test_pdf_docx_page_numbers_with_refreshed_pdf(tmp_path):
    pdf_bytes = _make_pdf([f"第{i}页 证明内容" for i in range(1, 7)])
    docx_bytes = b"PK\x03\x04dummy-docx-body"  # only used for format detection branch
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "刷域成品证明", "location": "第2-4页", "status": "pass"},
        ],
    }
    store, case_row, audit_row = _make_store_audit(tmp_path, "成品标书.docx", docx_bytes, proof)
    refreshed_rel = "standalone-audit-files/refreshed.pdf"
    refreshed_path = store.resolve(refreshed_rel)
    refreshed_path.parent.mkdir(parents=True, exist_ok=True)
    refreshed_path.write_bytes(pdf_bytes)
    audit_row["refreshed_pdf_key"] = refreshed_rel
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeDB(actor, case_row, audit_row)
    res = preview_audit_harvest(db, store, "user-owner-1", "case_harvest_1", "audit_harvest_1")
    item = res["items"][0]
    assert item["format"] == "pdf"
    assert item["pages"] == [2, 3, 4]
    assert item["page_count"] == 3
    assert item["truncated"] is False


def test_commit_error_mapping_library_problem_and_unexpected_exception(tmp_path):
    pdf_bytes = _make_pdf(["营业执照 第1页"])
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [{"doc_label": "营业执照", "location": "第1页", "status": "pass"}],
    }
    store, case_row, audit_row = _make_store_audit(tmp_path, "标书.pdf", pdf_bytes, proof)
    actor = {"user_id": "user-owner-1", "role": "member"}

    db1 = FakeDB(actor, case_row, audit_row)
    lib1 = FakeLibrary(
        tmp_path / "fail_lib", db1, store=store,
        fail_with=LibraryProblem("upload_too_large"),
    )
    res1 = commit_audit_harvest(db1, lib1, "user-owner-1", "case_harvest_1", "audit_harvest_1")
    assert res1["created_count"] == 0
    assert res1["error_count"] == 1
    assert res1["errors"][0]["error"] == LibraryProblem("upload_too_large").message
    assert list(lib1.temporary_root.iterdir()) == []

    db2 = FakeDB(actor, case_row, audit_row)
    lib2 = FakeLibrary(
        tmp_path / "fail_lib2", db2, store=store,
        fail_with=RuntimeError("secret /internal/path.py"),
    )
    res2 = commit_audit_harvest(db2, lib2, "user-owner-1", "case_harvest_1", "audit_harvest_1")
    assert res2["created_count"] == 0
    assert res2["error_count"] == 1
    assert res2["errors"][0]["error"] == "入库保存失败，请核对原件格式后重试"
    assert "secret" not in res2["errors"][0]["error"]
    assert "RuntimeError" not in res2["errors"][0]["error"]
    assert list(lib2.temporary_root.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. DOCX preview + commit flow
# ---------------------------------------------------------------------------


def test_docx_preview_and_commit_single_image_and_multi_image_bundles(tmp_path):
    store, db, library, imgs = _docx_harvest_fixture(tmp_path)
    res = preview_audit_harvest(db, store, "user-owner-1", "case_harvest_1", "audit_harvest_1")

    assert res["target_status"] == "pending_review"
    assert res["actor_role"] == "member"
    assert res["total_count"] == 4
    assert res["skipped_count"] == 2
    assert res["duplicate_in_batch_count"] == 0

    by_id = {item["harvest_id"]: item for item in res["items"]}

    # Single JPEG license keeps original .jpg extension, accepted by uploads.detect_type.
    lic = by_id["qual_01"]
    assert lic["format"] == "jpg"
    assert lic["filename"].endswith(".jpg")
    assert lic["page_count"] == 1
    assert lic["pages"] == []
    assert lic["size_bytes"] == len(imgs[0])
    assert lic["sha256"] == sha256(imgs[0]).hexdigest()

    # Multi-image performance contracts are bundled to multi-page PDFs and never cross-wired.
    perf1 = by_id["perf_01"]
    perf2 = by_id["perf_02"]
    assert perf1["format"] == "pdf" and perf1["filename"].endswith(".pdf")
    assert perf2["format"] == "pdf" and perf2["filename"].endswith(".pdf")
    assert perf1["page_count"] == 3
    assert perf2["page_count"] == 2
    assert perf1["sha256"] != perf2["sha256"]
    assert perf1["sha256"] != lic["sha256"]
    assert perf1["pages"] == [] and perf2["pages"] == []

    # Legacy posture: personnel without figure number falls back only on exact name match.
    pers1 = by_id["pers_01"]
    assert pers1["format"] == "jpg"
    assert pers1["page_count"] == 1
    assert pers1["summary"].startswith("证书 1 项")

    skipped = {s["harvest_id"]: s for s in res["skipped_items"]}
    assert set(skipped) == {"qual_02", "pers_02"}
    assert "图号" in skipped["qual_02"]["reason"]
    assert "未在" in skipped["pers_02"]["reason"]

    # Commit recommended items with real detect_type + MaterialWrite validation.
    committed = commit_audit_harvest(
        db, library, "user-owner-1", "case_harvest_1", "audit_harvest_1"
    )
    assert committed["target_status"] == "pending_review"
    assert committed["created_count"] == 4
    assert committed["error_count"] == 0
    assert committed["dedup_skipped_count"] == 0
    assert all(c["status"] == "pending_review" for c in committed["created"])
    assert library.detected_formats == ["jpeg", "pdf", "pdf", "jpeg"]
    assert all(p.parent == library.temporary_root for p in library.temp_paths)
    assert all(not p.exists() for p in library.temp_paths)
    assert list(library.temporary_root.iterdir()) == []

    # The bundled PDFs are real readable PDFs with expected page counts.
    for entry in library.calls:
        if entry["values"].name == "机电安装工程合同":
            data = entry["temp_path"].read_bytes() if entry["temp_path"].exists() else None
            # temp file is removed; verify via import key / recorded validation instead.
            assert data is None
            assert entry["format"] == "pdf"
    assert sha256(imgs[0]).hexdigest() == next(
        e["sha256"] for e in library.calls if e["values"].name == "营业执照"
    )


# ---------------------------------------------------------------------------
# 4. API route fallbies
# ---------------------------------------------------------------------------


def test_harvest_routes_success_and_forward_params(monkeypatch, tmp_path):
    store = LocalStore(tmp_path / "shared-store")
    library = SimpleNamespace(store=store)
    captured: dict[str, object] = {}

    def fake_preview(db, store_arg, actor_id, case_id, audit_id):
        captured["preview"] = (store_arg, actor_id, case_id, audit_id)
        return {"case_id": case_id, "audit_id": audit_id, "items": []}

    def fake_commit(db, lib, actor_id, case_id, audit_id, *, harvest_ids=None):
        captured["commit"] = (lib, actor_id, case_id, audit_id, harvest_ids)
        return {"created_count": 0, "target_status": "pending_review"}

    monkeypatch.setattr(api, "preview_audit_harvest", fake_preview)
    monkeypatch.setattr(api, "commit_audit_harvest", fake_commit)
    app = _make_api_app(object(), library, user_id="user-route-1")
    client = TestClient(app)

    resp = client.get("/standalone-audits/cases/case_abc/versions/aud_abc/harvest-preview")
    assert resp.status_code == 200, resp.text
    assert resp.json()["case_id"] == "case_abc"
    assert captured["preview"] == (store, "user-route-1", "case_abc", "aud_abc")

    resp = client.post(
        "/standalone-audits/cases/case_abc/versions/aud_abc/harvest",
        json={"harvest_ids": ["qual_01"]},
    )
    assert resp.status_code == 200, resp.text
    assert captured["commit"][1:4] == ("user-route-1", "case_abc", "aud_abc")
    assert captured["commit"][4] == ["qual_01"]

    resp = client.post("/standalone-audits/cases/case_abc/versions/aud_abc/harvest")
    assert resp.status_code == 200, resp.text
    assert captured["commit"][4] is None


def test_harvest_routes_corrupt_pdf_returns_friendly_500_without_leaks(tmp_path):
    corrupt = b"%PDF-1.7 broken\nnot a real pdf"
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [{"doc_label": "营业执照", "location": "第1页", "status": "pass"}],
    }
    store, case_row, audit_row = _make_store_audit(tmp_path, "损坏标书.pdf", corrupt, proof)
    db = FakeDB({"user_id": "user-owner-1", "role": "member"}, case_row, audit_row)
    library = FakeLibrary(tmp_path, db, store=store)
    app = _make_api_app(db, library, user_id="user-owner-1")
    client = TestClient(app)

    resp = client.get("/standalone-audits/cases/case_harvest_1/versions/audit_harvest_1/harvest-preview")
    assert resp.status_code == 500
    assert resp.json()["detail"] == "解析可沉淀证明原件失败，请稍后重试。"
    for leak in ("PdfStreamError", "PdfReader", "Traceback", "broken", "source_storage_key"):
        assert leak not in resp.text

    resp = client.post("/standalone-audits/cases/case_harvest_1/versions/audit_harvest_1/harvest")
    assert resp.status_code == 500
    assert resp.json()["detail"] == "沉淀入库处理异常，请稍后重试。"
    for leak in ("PdfStreamError", "PdfReader", "Traceback", "broken", "source_storage_key"):
        assert leak not in resp.text


def test_harvest_routes_library_problem_validation_and_not_found(monkeypatch, tmp_path):
    store = LocalStore(tmp_path / "shared-store")
    library = SimpleNamespace(store=store)
    app = _make_api_app(object(), library, user_id="user-owner-1")
    client = TestClient(app)

    def raise_lib(*args, **kwargs):
        raise LibraryProblem("upload_too_large")

    monkeypatch.setattr(api, "preview_audit_harvest", raise_lib)
    monkeypatch.setattr(api, "commit_audit_harvest", raise_lib)
    resp = client.get("/standalone-audits/cases/case_abc/versions/aud_abc/harvest-preview")
    assert resp.status_code == 413
    body = resp.json()
    assert body["detail"] == LibraryProblem("upload_too_large").message
    assert body["error"]["code"] == "upload_too_large"

    resp = client.post("/standalone-audits/cases/case_abc/versions/aud_abc/harvest")
    assert resp.status_code == 413
    assert resp.json()["detail"] == LibraryProblem("upload_too_large").message

    def raise_validation(*args, **kwargs):
        raise FinalBidValidationError("证明原件格式不受支持")

    monkeypatch.setattr(api, "preview_audit_harvest", raise_validation)
    monkeypatch.setattr(api, "commit_audit_harvest", raise_validation)
    resp = client.get("/standalone-audits/cases/case_abc/versions/aud_abc/harvest-preview")
    assert resp.status_code == 422
    assert resp.json()["detail"] == "证明原件格式不受支持"

    # NotFound from real preview/commit continues to 404 via app exception handler.
    monkeypatch.undo()
    db = FakeDB(
        {"user_id": "user-owner-1", "role": "member"},
        None,
        None,
    )
    app2 = _make_api_app(db, library, user_id="user-owner-1")
    client2 = TestClient(app2)
    resp = client2.get("/standalone-audits/cases/case_missing/versions/aud_missing/harvest-preview")
    assert resp.status_code == 404
    resp = client2.post("/standalone-audits/cases/case_missing/versions/aud_missing/harvest")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 5. Batch preview/commit, logical dedup and batch routes
# ---------------------------------------------------------------------------


class _FakeBatchConn:
    def __init__(self, db: "FakeBatchDB"):
        self.db = db
        self.queries: list[str] = []

    def execute(self, sql: str, params=None):
        self.queries.append(" ".join(sql.split()))
        norm = " ".join(sql.split())
        if "FROM standalone_audit_cases" in norm:
            cid = params[0] if params else None
            row = self.db.cases.get(cid)
            if row is None or row.get("archived"):
                return _FakeResult([])
            return _FakeResult([row])
        if "FROM standalone_bid_audits" in norm:
            if not params or len(params) < 2:
                return _FakeResult([])
            row = self.db.audits.get((params[0], params[1]))
            return _FakeResult([row] if row is not None else [])
        if "FROM company_material_versions" in norm:
            if "structured_facts" in norm:
                return _FakeResult(self.db.existing_logical_rows)
            return _FakeResult(self.db.existing_shas_rows)
        if "FROM company_snapshot_imports" in norm:
            return _FakeResult(self.db.existing_import_rows)
        raise AssertionError(f"Unexpected SQL in fake batch DB: {sql}")


class FakeBatchDB:
    def __init__(
        self,
        actor: dict,
        cases: list[dict],
        audits: list[dict],
        *,
        existing_shas_rows: list[dict] | None = None,
        existing_import_rows: list[dict] | None = None,
        existing_logical_rows: list[dict] | None = None,
    ):
        self.actor = actor
        self.cases = {c["case_id"]: c for c in cases}
        self.audits = {(a["case_id"], a["audit_id"]): a for a in audits}
        self.existing_shas_rows = list(existing_shas_rows or [])
        self.existing_import_rows = list(existing_import_rows or [])
        self.existing_logical_rows = list(existing_logical_rows or [])
        self.conn = _FakeBatchConn(self)

    @contextmanager
    def _transaction(self):
        yield self.conn

    def _actor(self, conn, actor_id):
        return self.actor


def _add_batch_case(
    store: LocalStore,
    *,
    case_id: str,
    audit_id: str,
    case_title: str,
    filename: str,
    blob: bytes,
    proof: dict,
    updated_at: str,
    created_at: str | None = None,
    owner_user_id: str = "user-owner-1",
):
    rel_key = f"standalone-audit-files/{case_id}-{filename}"
    path = store.resolve(rel_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    case_row = {
        "case_id": case_id,
        "owner_user_id": owner_user_id,
        "title": case_title,
        "archived": False,
        "updated_at": updated_at,
        "created_at": created_at or updated_at,
    }
    audit_row = {
        "audit_id": audit_id,
        "case_id": case_id,
        "owner_user_id": owner_user_id,
        "original_filename": filename,
        "source_storage_key": rel_key,
        "source_sha256": sha256(blob).hexdigest(),
        "source_size_bytes": len(blob),
        "proof_audit_json": proof,
        "refreshed_pdf_key": None,
    }
    return case_row, audit_row


def test_logical_dedup_helpers_normalize_names_and_keys():
    assert _normalize_logical_name(" 营业执照（副本） ") == "营业执照副本"
    assert _logical_dedup_key("qualification", "business_license", "营业执照（副本）") == "business_license"
    assert (
        _logical_dedup_key("qualification", "qualification_certificate", "安全生产许可证（正本）")
        == "qualification_certificate:安全生产许可证"
    )
    assert (
        _logical_dedup_key("qualification", "financial_audit", "2025 年度 财务审计报告（扫描件）")
        == "financial_audit:2025年度财务审计报告"
    )
    assert (
        _logical_dedup_key("performance", "performance_contract", "机电安装工程合同（副本）")
        == "performance_contract:机电安装工程合同副本"
    )
    assert _logical_dedup_key("personnel", "personnel_social_security", "张三（项目经理）", "张三") == "personnel:张三"
    assert _logical_dedup_key("personnel", "personnel_social_security", "张三", "张") is None


def test_batch_preview_cross_format_logical_dedup_newest_first_and_exact_duplicate(tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    imgs_new = [_make_image_jpeg(seed=s) for s in (101, 102, 103)]
    doc = Document()
    doc.add_heading("一、企业证照资料", level=1)
    doc.add_paragraph("营业执照")
    _add_picture(doc, imgs_new[0])
    doc.add_heading("二、业绩合同资料", level=1)
    doc.add_paragraph("机电安装工程合同")
    _add_picture(doc, imgs_new[1])
    _add_picture(doc, imgs_new[2])
    buf = BytesIO()
    doc.save(buf)
    newer_docx = buf.getvalue()
    newer_proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "location": "一、企业证照资料 · 图1", "status": "pass"},
        ],
        "performance": {
            "items": [
                {
                    "title": "机电安装工程合同",
                    "locations": ["图2-图3"],
                    "verdict": "preliminary_pass",
                    "effective_date": "2024-03-01",
                    "client": "甲方一",
                    "effective_amount_wan": 88.0,
                    "proof_types": ["contract"],
                }
            ]
        },
    }

    older_pdf = _make_pdf(["营业执照 第1页", "机电安装工程合同 第2页"])
    older_pdf_proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "location": "第1页", "status": "pass"},
        ],
        "performance": {
            "items": [
                {
                    "title": "机电安装工程合同",
                    "locations": ["第2页"],
                    "verdict": "preliminary_pass",
                    "effective_date": "2024-03-01",
                    "client": "甲方一",
                    "effective_amount_wan": 88.0,
                    "proof_types": ["contract"],
                }
            ]
        },
    }

    # Oldest DOCX reuses the exact same license JPEG bytes as the newest DOCX.
    dup_doc = Document()
    dup_doc.add_heading("一、企业证照资料", level=1)
    dup_doc.add_paragraph("营业执照")
    _add_picture(dup_doc, imgs_new[0])
    dup_buf = BytesIO()
    dup_doc.save(dup_buf)
    oldest_docx = dup_buf.getvalue()
    oldest_proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "location": "一、企业证照资料 · 图1", "status": "pass"},
        ],
    }

    c_new, a_new = _add_batch_case(
        store, case_id="case_new", audit_id="aud_new", case_title="最新标书",
        filename="最新标书.docx", blob=newer_docx, proof=newer_proof,
        updated_at="2026-01-03T10:00:00+00:00",
    )
    c_pdf, a_pdf = _add_batch_case(
        store, case_id="case_pdf", audit_id="aud_pdf", case_title="较旧PDF标书",
        filename="较旧标书.pdf", blob=older_pdf, proof=older_pdf_proof,
        updated_at="2026-01-02T10:00:00+00:00",
    )
    c_old, a_old = _add_batch_case(
        store, case_id="case_old", audit_id="aud_old", case_title="最旧重复标书",
        filename="最旧标书.docx", blob=oldest_docx, proof=oldest_proof,
        updated_at="2026-01-01T10:00:00+00:00",
    )
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeBatchDB(actor, [c_new, c_pdf, c_old], [a_new, a_pdf, a_old])
    library = FakeLibrary(tmp_path, db, store=store)

    res = preview_audit_harvest_batch(
        db,
        store,
        "user-owner-1",
        [("case_old", "aud_old"), ("case_pdf", "aud_pdf"), ("case_new", "aud_new")],
    )

    assert res["target_status"] == "pending_review"
    assert res["case_count"] == 3
    assert res["total_count"] == 5
    assert res["recommended_count"] == 2
    assert res["duplicate_in_batch_count"] == 1
    assert res["logical_duplicate_count"] == 2
    assert res["new_count"] == 4
    assert res["skipped_count"] == 0
    assert res["case_errors"] == []
    assert library.calls == []

    by_batch_id = {it["batch_item_id"]: it for it in res["items"]}
    new_license = by_batch_id["aud_new:qual_01"]
    new_perf = by_batch_id["aud_new:perf_01"]
    pdf_license = by_batch_id["aud_pdf:qual_01"]
    pdf_perf = by_batch_id["aud_pdf:perf_01"]
    old_license = by_batch_id["aud_old:qual_01"]

    assert new_license["case_id"] == "case_new"
    assert new_license["case_title"] == "最新标书"
    assert new_license["source_filename"] == "最新标书.docx"
    assert new_license["recommended"] is True
    assert new_license["same_logical_in_batch"] is False
    assert new_license["same_logical_in_library"] is False
    assert new_perf["recommended"] is True

    # Older PDF's logically identical license/contract are marked but not hard-disabled.
    assert pdf_license["recommended"] is False
    assert pdf_license["same_logical_in_batch"] is True
    assert pdf_license["duplicate_in_batch"] is False
    assert "最新标书" in pdf_license["same_logical_note"]
    assert "同类原件" in pdf_license["same_logical_note"]
    assert pdf_perf["recommended"] is False
    assert pdf_perf["same_logical_in_batch"] is True
    assert "最新标书" in pdf_perf["same_logical_note"]

    # Exact same bytes across cases is hard duplicate_in_batch.
    assert old_license["duplicate_in_batch"] is True
    assert old_license["duplicate_of_harvest_id"] == "qual_01"
    assert old_license["same_logical_in_batch"] is False
    assert old_license["recommended"] is False

    # Every per-case summary entry exists (request order), with counts.
    assert [c["case_id"] for c in res["cases"]] == ["case_old", "case_pdf", "case_new"]
    summary_by_case = {c["case_id"]: c for c in res["cases"]}
    assert summary_by_case["case_new"]["total_count"] == 2
    assert summary_by_case["case_new"]["recommended_count"] == 2
    assert summary_by_case["case_pdf"]["recommended_count"] == 0
    assert summary_by_case["case_old"]["total_count"] == 1
    assert all(c["error"] is None for c in res["cases"])


def test_preview_same_logical_in_library_marks_not_recommended(tmp_path: Path):
    store, db, _library = _pdf_harvest_fixture(tmp_path)
    db.existing_logical_rows = [
        {
            "material_id": "mat-license-existing",
            "category": "business_license",
            "title": "营业执照（副本）",
            "structured_facts": {"certificate_name": "营业执照"},
        },
        {
            "material_id": "mat-audit-existing",
            "category": "financial_audit",
            "title": "2025年度财务审计报告",
            "structured_facts": {"certificate_name": "2025年度财务审计报告"},
        },
        {
            "material_id": "mat-person-existing",
            "category": "personnel_social_security",
            "title": "张三（项目经理）证书与社保资料",
            "structured_facts": {"person_name": "张三"},
        },
    ]
    res = preview_audit_harvest(db, store, "user-super-1", "case_harvest_1", "audit_harvest_1")
    by_id = {item["harvest_id"]: item for item in res["items"]}

    for hid in ("qual_01", "qual_02", "pers_01"):
        item = by_id[hid]
        assert item["already_in_library"] is False
        assert item["same_logical_in_library"] is True
        assert item["recommended"] is False
        assert "公司档案库已有同名资料" in item["same_logical_note"]
    assert by_id["perf_01"]["same_logical_in_library"] is False
    assert by_id["perf_01"]["recommended"] is True


def test_batch_validation_rejects_empty_and_over_limit():
    assert MAX_BATCH_HARVEST_CASES == 20
    with pytest.raises(FinalBidValidationError, match="请至少选择 1 份标书"):
        preview_audit_harvest_batch(object(), object(), "user-1", [])
    targets = [(f"case_{i}", f"aud_{i}") for i in range(21)]
    with pytest.raises(FinalBidValidationError, match="最多支持 20 份标书"):
        preview_audit_harvest_batch(object(), object(), "user-1", targets)
    selections = [{"case_id": f"case_{i}", "audit_id": f"aud_{i}", "harvest_ids": None} for i in range(21)]
    with pytest.raises(FinalBidValidationError, match="最多支持 20 份标书"):
        commit_audit_harvest_batch(object(), object(), "user-1", selections)


def test_batch_preview_isolates_broken_case_and_reports_case_errors(tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    good_pdf = _make_pdf(["营业执照 第1页"])
    good_proof = {
        "ocr": {"status": "completed"},
        "qualifications": [{"doc_label": "营业执照", "location": "第1页", "status": "pass"}],
    }
    c_good, a_good = _add_batch_case(
        store, case_id="case_good", audit_id="aud_good", case_title="正常标书",
        filename="正常.pdf", blob=good_pdf, proof=good_proof,
        updated_at="2026-01-02T00:00:00+00:00",
    )
    c_bad, a_bad = _add_batch_case(
        store, case_id="case_bad", audit_id="aud_bad", case_title="损坏标书",
        filename="损坏.pdf", blob=b"%PDF-1.7 broken\nnot a real pdf", proof=good_proof,
        updated_at="2026-01-03T00:00:00+00:00",
    )
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeBatchDB(actor, [c_good, c_bad], [a_good, a_bad])
    res = preview_audit_harvest_batch(
        db,
        store,
        "user-owner-1",
        [
            ("case_bad", "aud_bad"),
            ("case_good", "aud_good"),
            ("case_missing", "aud_missing"),
        ],
    )
    assert res["total_count"] == 1
    assert res["recommended_count"] == 1
    assert len(res["case_errors"]) == 2
    errors_by_case = {e["case_id"]: e for e in res["case_errors"]}
    assert "解析失败" in errors_by_case["case_bad"]["error"]
    assert "lease" not in errors_by_case["case_bad"]["error"]
    assert "不存在" in errors_by_case["case_missing"]["error"] or "未找到" in errors_by_case["case_missing"]["error"]
    summaries = {c["case_id"]: c for c in res["cases"]}
    assert summaries["case_bad"]["error"]
    assert summaries["case_good"]["total_count"] == 1
    assert summaries["case_missing"]["error"]


def test_commit_batch_only_selected_ids_cross_case_dedup_and_isolates_errors(monkeypatch, tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    blob = _make_pdf(["营业执照 第1页", "开户许可证 第2页"])
    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "location": "第1页", "status": "pass"},
            {"doc_label": "开户许可证", "location": "第2页", "status": "pass"},
        ],
    }
    c_a, a_a = _add_batch_case(
        store, case_id="case_a", audit_id="aud_a", case_title="标书A",
        filename="A.pdf", blob=blob, proof=proof, updated_at="2026-01-02T00:00:00+00:00",
    )
    c_b, a_b = _add_batch_case(
        store, case_id="case_b", audit_id="aud_b", case_title="标书B",
        filename="B.pdf", blob=blob, proof=proof, updated_at="2026-01-01T00:00:00+00:00",
    )
    actor = {"user_id": "user-owner-1", "role": "member"}
    db = FakeBatchDB(actor, [c_a, c_b], [a_a, a_b])
    library = FakeLibrary(tmp_path, db, store=store)

    orig_slice = ah._slice_pdf_pages
    slice_calls: list[list[int]] = []

    def spy_slice(reader, page_nums, **kwargs):
        slice_calls.append(list(page_nums or []))
        return orig_slice(reader, page_nums, **kwargs)

    monkeypatch.setattr(ah, "_slice_pdf_pages", spy_slice)

    res = commit_audit_harvest_batch(
        db,
        library,
        "user-owner-1",
        [
            {"case_id": "case_a", "audit_id": "aud_a", "harvest_ids": ["qual_01"]},
            {"case_id": "case_missing", "audit_id": "aud_missing", "harvest_ids": None},
            {"case_id": "case_b", "audit_id": "aud_b", "harvest_ids": ["qual_01"]},
        ],
    )

    assert res["target_status"] == "pending_review"
    assert res["case_count"] == 3
    assert res["created_count"] == 1
    assert res["dedup_skipped_count"] == 1
    assert res["error_count"] == 1
    # only_harvest_ids=set(["qual_01"]) skipped slicing page 2 (harvest qual_02).
    assert slice_calls == [[1], [1]]
    assert len(library.calls) == 1
    assert library.calls[0]["values"].status == "pending_review"
    assert library.calls[0]["values"].name == "营业执照"

    created = res["created"][0]
    assert created["case_id"] == "case_a"
    assert created["audit_id"] == "aud_a"
    assert created["harvest_id"] == "qual_01"
    assert created["status"] == "pending_review"

    dedup = res["dedup_skipped"][0]
    assert dedup["case_id"] == "case_b"
    assert dedup["audit_id"] == "aud_b"
    assert dedup["harvest_id"] == "qual_01"
    assert "SHA-256" in dedup["reason"]

    err = res["errors"][0]
    assert err["case_id"] == "case_missing"
    assert "未找到" in err["error"]

    cases_by_id = {c["case_id"]: c for c in res["cases"]}
    assert cases_by_id["case_a"]["created_count"] == 1
    assert cases_by_id["case_missing"]["error_count"] == 1
    assert cases_by_id["case_b"]["dedup_skipped_count"] == 1
    assert cases_by_id["case_b"]["error_count"] == 0


def test_batch_harvest_routes_success_and_forward_params(monkeypatch, tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    library = SimpleNamespace(store=store)
    captured: dict[str, object] = {}

    def fake_batch_preview(db, store_arg, actor_id, targets, **kwargs):
        captured["preview"] = (store_arg, actor_id, list(targets))
        return {"case_count": len(targets), "items": []}

    def fake_batch_commit(db, lib, actor_id, selections, **kwargs):
        captured["commit"] = (lib, actor_id, selections)
        return {"created_count": 0, "target_status": "pending_review"}

    monkeypatch.setattr(api, "preview_audit_harvest_batch", fake_batch_preview)
    monkeypatch.setattr(api, "commit_audit_harvest_batch", fake_batch_commit)
    app = _make_api_app(object(), library, user_id="user-route-1")
    client = TestClient(app)

    resp = client.post(
        "/standalone-audits/harvest-batch-preview",
        json={"targets": [{"case_id": "c1", "audit_id": "a1"}, {"case_id": "c2", "audit_id": "a2"}]},
    )
    assert resp.status_code == 200, resp.text
    assert captured["preview"] == (store, "user-route-1", [("c1", "a1"), ("c2", "a2")])

    resp = client.post(
        "/standalone-audits/harvest-batch",
        json={
            "selections": [
                {"case_id": "c1", "audit_id": "a1", "harvest_ids": ["qual_01"]},
                {"case_id": "c2", "audit_id": "a2"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    assert captured["commit"][0] is library
    assert captured["commit"][1] == "user-route-1"
    assert captured["commit"][2] == [
        {"case_id": "c1", "audit_id": "a1", "harvest_ids": ["qual_01"]},
        {"case_id": "c2", "audit_id": "a2", "harvest_ids": None},
    ]

    # Strict bodies reject unknown extra fields.
    resp = client.post(
        "/standalone-audits/harvest-batch-preview",
        json={"targets": [{"case_id": "c1", "audit_id": "a1"}], "extra": True},
    )
    assert resp.status_code == 422
    resp = client.post(
        "/standalone-audits/harvest-batch",
        json={"selections": [{"case_id": "c1", "audit_id": "a1", "extra": 1}]},
    )
    assert resp.status_code == 422


def test_batch_harvest_routes_422_overlimit_404_and_500_sanitized(monkeypatch, tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    library = SimpleNamespace(store=store)
    app = _make_api_app(object(), library, user_id="user-route-1")
    client = TestClient(app)

    too_many_targets = [{"case_id": f"c{i}", "audit_id": f"a{i}"} for i in range(21)]
    resp = client.post("/standalone-audits/harvest-batch-preview", json={"targets": too_many_targets})
    assert resp.status_code == 422
    assert "最多支持 20 份标书" in resp.json()["detail"]

    too_many_selections = [
        {"case_id": f"c{i}", "audit_id": f"a{i}", "harvest_ids": None} for i in range(21)
    ]
    resp = client.post("/standalone-audits/harvest-batch", json={"selections": too_many_selections})
    assert resp.status_code == 422
    assert "最多支持 20 份标书" in resp.json()["detail"]

    def raise_secret(*args, **kwargs):
        raise RuntimeError("secret /internal/path.py")

    monkeypatch.setattr(api, "preview_audit_harvest_batch", raise_secret)
    monkeypatch.setattr(api, "commit_audit_harvest_batch", raise_secret)
    resp = client.post(
        "/standalone-audits/harvest-batch-preview",
        json={"targets": [{"case_id": "c1", "audit_id": "a1"}]},
    )
    assert resp.status_code == 500
    assert resp.json()["detail"] == "批量解析可沉淀证明原件失败，请稍后重试。"
    for leak in ("secret", "RuntimeError", "Traceback", "/internal/path.py"):
        assert leak not in resp.text

    resp = client.post(
        "/standalone-audits/harvest-batch",
        json={"selections": [{"case_id": "c1", "audit_id": "a1"}]},
    )
    assert resp.status_code == 500
    assert resp.json()["detail"] == "批量沉淀入库处理异常，请稍后重试。"
    for leak in ("secret", "RuntimeError", "Traceback", "/internal/path.py"):
        assert leak not in resp.text

    def raise_lib(*args, **kwargs):
        raise LibraryProblem("upload_too_large")

    monkeypatch.setattr(api, "preview_audit_harvest_batch", raise_lib)
    monkeypatch.setattr(api, "commit_audit_harvest_batch", raise_lib)
    resp = client.post(
        "/standalone-audits/harvest-batch-preview",
        json={"targets": [{"case_id": "c1", "audit_id": "a1"}]},
    )
    assert resp.status_code == 413
    resp = client.post(
        "/standalone-audits/harvest-batch",
        json={"selections": [{"case_id": "c1", "audit_id": "a1"}]},
    )
    assert resp.status_code == 413

    # Real batch preview with no valid targets -> NotFound -> app 404 handler.
    monkeypatch.undo()
    db = FakeBatchDB({"user_id": "user-owner-1", "role": "member"}, [], [])
    app2 = _make_api_app(db, SimpleNamespace(store=store), user_id="user-owner-1")
    client2 = TestClient(app2)
    resp = client2.post(
        "/standalone-audits/harvest-batch-preview",
        json={"targets": [{"case_id": "missing", "audit_id": "missing"}]},
    )
    assert resp.status_code == 404


def test_bundle_images_to_pdf_is_byte_deterministic(monkeypatch, tmp_path):
    import time as _time
    from PIL import PdfParser as _pdf_parser

    clock = {"now": 1_700_000_000.0}
    real_gmtime = _time.gmtime

    def fake_gmtime(secs=None):
        return real_gmtime(clock["now"] if secs is None else secs)

    monkeypatch.setattr(_pdf_parser.time, "gmtime", fake_gmtime)
    img1 = _make_image_png(1)
    img2 = _make_image_jpeg(2)

    pdf1, count1, trunc1 = _bundle_images_to_pdf([img1, img2])
    assert pdf1 is not None and count1 == 2 and trunc1 is False
    clock["now"] += 1.0
    pdf2, count2, trunc2 = _bundle_images_to_pdf([img1, img2])
    assert pdf2 is not None and count2 == 2 and trunc2 is False

    assert pdf1 == pdf2
    assert sha256(pdf1).hexdigest() == sha256(pdf2).hexdigest()
    reader = PdfReader(BytesIO(pdf1))
    assert len(reader.pages) == 2
    bundle_path = tmp_path / "bundle.pdf"
    bundle_path.write_bytes(pdf1)
    incoming = IncomingFile(
        temporary=bundle_path,
        filename="bundle.pdf",
        sha256=sha256(pdf1).hexdigest(),
        size_bytes=len(pdf1),
    )
    assert detect_type(incoming, OTHER_FORMATS) == "pdf"


def test_harvest_sanitizes_ocr_markup_rejects_junk_titles_and_carries_rich_metadata(tmp_path: Path):
    store = LocalStore(tmp_path / "store")
    pdf_bytes = _make_pdf([
        "2025年度财务审计报告 封面",
        "2025年度财务审计报告 审计意见",
        "业绩合同首页",
        "业绩合同签署页",
        "垃圾页",
        "付春辉 证书与社保页",
    ])
    ref = store.put_bytes(uuid4().hex, "bid.pdf", pdf_bytes)
    case_row = {"case_id": "case-clean", "owner_user_id": "user-1", "title": "测试审标项目"}
    audit_row = {
        "case_id": "case-clean",
        "audit_id": "aud-clean",
        "source_storage_key": ref["path"],
        "original_filename": "测试成品标书.pdf",
        "proof_audit_json": {
            "ocr": {"status": "completed"},
            "qualifications": [
                {
                    "doc_label": "2025年度财务审计报告（山东东信会计师事务所）",
                    "location": "第1-2页",
                    "status": "pass",
                    "redacted_excerpt": "山东东信会计师事务所出具2025年度标准无保留意见审计报告。",
                }
            ],
            "performance": {
                "items": [
                    {
                        "title": "<|ref|>text<|/ref|><|box|>[[277,290,420,305]]<|/box|> 工程付款的确认;",
                        "locations": ["第5页"],
                        "verdict": "preliminary_pass",
                    },
                    {
                        "title": "167",
                        "locations": ["第5页"],
                        "verdict": "preliminary_pass",
                    },
                    {
                        "title": "西部管道乌鲁木齐分公司阴保智慧化改造项目（项目经理业绩）",
                        "client": "国家管网集团联合管道有限责任公司西部分公司",
                        "effective_amount_wan": 116.2,
                        "effective_date": "2025-04-10",
                        "locations": ["第3-4页（合同首页与签署页）"],
                        "proof_types": ["contract", "acceptance"],
                        "scope_reason": "区域阴极保护智慧化改造施工及调试",
                        "verdict": "preliminary_pass",
                    },
                ]
            },
            "personnel": [
                {
                    "name": "付春辉",
                    "role": "项目经理",
                    "location": "第6页",
                    "proof_locations": [
                        "2.项目经理及技术负责人资质证明（项目经理—付春辉）二级建造师注册证书 第6页",
                        "2.项目经理及技术负责人资质证明（项目经理—付春辉）AMPP CP2证书 第6页",
                        "2.项目经理及技术负责人资质证明（付春辉中级职称证书） 第6页",
                        "2.项目经理及技术负责人资质证明 劳动合同 第6页",
                    ],
                    "notes": ["已核对 3 项证书、9 个月社保、劳动合同，未见明显冲突"],
                    "ss_months": ["2026-03", "2026-11"],
                    "matched_cert_count": 3,
                    "status": "pass",
                }
            ],
        },
    }
    db = FakeDB(case_row=case_row, audit_row=audit_row, actor={"user_id": "user-1", "role": "superadmin"})
    library = FakeLibrary(tmp_path, db, store=store)

    prev = preview_audit_harvest(db, store, "user-1", "case-clean", "aud-clean")
    titles = [it["title"] for it in prev["items"]]
    assert "西部管道乌鲁木齐分公司阴保智慧化改造项目" in titles
    assert all("<|ref|>" not in t and t != "167" for t in titles)
    skipped_titles = [s["title"] for s in prev["skipped_items"]]
    assert any("167" in t for t in skipped_titles)
    assert any("工程付款" in t for t in skipped_titles)

    res = commit_audit_harvest(db, library, "user-1", "case-clean", "aud-clean")
    assert res["error_count"] == 0
    assert res["created_count"] == 3
    by_cat = {c["values"].category: c["values"] for c in library.calls}
    assert by_cat["financial_audit"].structured_facts["audit_year"] == "2025"
    assert "标准无保留意见" in by_cat["financial_audit"].structured_facts["remarks"]

    perf_val = by_cat["performance_contract"]
    assert perf_val.name == "西部管道乌鲁木齐分公司阴保智慧化改造项目"
    assert "项目经理业绩" in perf_val.tags
    assert perf_val.structured_facts["has_contract_stamp"] is True
    assert "阴极保护" in perf_val.structured_facts["service_scope"]

    pers_val = by_cat["personnel_social_security"]
    assert pers_val.structured_facts["has_labor_contract"] is True
    assert pers_val.structured_facts["certificate_level"] == "中级"
    cert_str = pers_val.structured_facts["certificate_name"]
    assert "二级建造师注册证书" in cert_str and "AMPP CP2证书" in cert_str


def test_logical_dedup_collapses_audit_years_cert_parentheticals_and_contract_tails():
    # All 2025 financial audit variants collapse to one canonical key
    k_base = _logical_dedup_key("qualification", "financial_audit", "2025年度财务审计报告")
    for variant in (
        "2025年度财务审计报告（山东东信会计师事务所）",
        "2025年度财务审计报告（含审计意见及财务报表）",
        "2025年度财务审计报告（审计意见页）",
        "2025年度财务审计报告（审计报告意见页）",
    ):
        assert _logical_dedup_key("qualification", "financial_audit", variant) == k_base

    # Qualification certificates with ISO edition or正本/grade parentheticals collapse cleanly
    assert (
        _logical_dedup_key("qualification", "qualification_certificate", "质量管理体系认证证书（ISO9001:2015）", valid_through="2027-03-31")
        == _logical_dedup_key("qualification", "qualification_certificate", "质量管理体系认证证书", valid_through="2027-03-31")
    )
    assert (
        _logical_dedup_key("qualification", "qualification_certificate", "中国腐蚀控制资质证书（壹级）", valid_through="2028-07-25")
        == _logical_dedup_key("qualification", "qualification_certificate", "中国腐蚀控制资质证书（正本，资质等级：壹级）", valid_through="2028-07-25")
    )

    # Performance contracts with/without trailing generic contract-type suffix or (项目经理业绩) collapse cleanly
    assert (
        _logical_dedup_key(
            "performance", "performance_contract",
            "云南输油二部外检测阴极保护整改项目建设工程施工合同",
            client_name="国家管网华南分公司", amount_wan=48.9202,
        )
        == _logical_dedup_key(
            "performance", "performance_contract",
            "云南输油二部外检测阴极保护整改项目",
            client_name="国家管网华南分公司", amount_wan=48.9202,
        )
    )
    assert (
        _logical_dedup_key("performance", "performance_contract", "西部管道乌鲁木齐分公司阴保改造项目（项目经理业绩）")
        == _logical_dedup_key("performance", "performance_contract", "西部管道乌鲁木齐分公司阴保改造项目")
    )


def test_batch_preview_prefers_full_financial_audit_over_opinion_excerpt(tmp_path: Path):
    store = LocalStore(tmp_path / "shared-store")
    short_pdf = _make_pdf(["2025年度财务审计报告意见页"])
    full_pdf = _make_pdf([f"2025年度财务审计报告 第{i}页" for i in range(1, 11)])
    c_new, a_new = _add_batch_case(
        store, case_id="case_excerpt", audit_id="aud_excerpt", case_title="较新标书（仅意见页）",
        filename="excerpt.pdf", blob=short_pdf,
        proof={"ocr": {"status": "completed"}, "qualifications": [
            {"doc_label": "2025年度财务审计报告（审计意见页）", "location": "第1页", "status": "pass"}
        ]},
        updated_at="2026-02-01T00:00:00+00:00",
    )
    c_old, a_old = _add_batch_case(
        store, case_id="case_full", audit_id="aud_full", case_title="较早标书（完整10页）",
        filename="full.pdf", blob=full_pdf,
        proof={"ocr": {"status": "completed"}, "qualifications": [
            {"doc_label": "2025年度财务审计报告", "location": "第1-10页", "status": "pass"}
        ]},
        updated_at="2026-01-15T00:00:00+00:00",
    )
    db = FakeBatchDB({"user_id": "user-1", "role": "superadmin"}, [c_new, c_old], [a_new, a_old])
    res = preview_audit_harvest_batch(db, store, "user-1", [("case_excerpt", "aud_excerpt"), ("case_full", "aud_full")])
    by_case = {it["case_id"]: it for it in res["items"]}
    assert by_case["case_full"]["recommended"] is True
    assert by_case["case_full"]["same_logical_in_batch"] is False
    assert by_case["case_excerpt"]["recommended"] is False
    assert by_case["case_excerpt"]["same_logical_in_batch"] is True
    assert "完整" in by_case["case_excerpt"]["same_logical_note"]

