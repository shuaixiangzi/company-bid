"""Offline tests for lazy on-demand PDF company archives across platform freeze,
PackageIndex, Knowledge, and Word mounting.
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

from docx import Document
from PIL import Image
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as rl_canvas

from company_bid.models import SourceRef
from company_bid.platform.semi_finished_inputs import proof_groups

HARNESS_DIR = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

import draft  # noqa: E402
import knowledge  # noqa: E402


try:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
except Exception:  # pragma: no cover
    pass


def _make_pdf(path: Path, pages: list[str]) -> tuple[Path, str]:
    buf = BytesIO()
    c = rl_canvas.Canvas(buf)
    for text in pages:
        c.setFont("STSong-Light", 12)
        c.drawString(50, 750, text)
        c.showPage()
    c.save()
    raw = buf.getvalue()
    path.write_bytes(raw)
    return path, sha256(raw).hexdigest()


def test_lazy_pdf_company_archive_freeze_render_ocr_and_word_mount(tmp_path: Path, monkeypatch):
    tender_pdf, tender_sha = _make_pdf(tmp_path / "tender.pdf", ["第一章 招标公告\n项目名称：测试管道项目"])
    lic_pdf, lic_sha = _make_pdf(tmp_path / "license.pdf", ["营业执照 统一社会信用代码 9137020076670639XH"])
    perf_pdf, perf_sha = _make_pdf(
        tmp_path / "perf_contract.pdf",
        [
            "合同封面 云南输油二部阴极保护整改项目 甲方：国家管网华南分公司",
            "合同签署盖章页 金额：48.92万元 2023年08月",
            "竣工验收报告 验收合格",
        ],
    )

    # 1. Verify SourceRef accepts library_lazy_pdf_pages under strict Contract(extra="forbid")
    perf_src_ref = SourceRef.model_validate({
        "source_id": "library-perf-1-1",
        "title": "云南输油二部阴极保护整改项目",
        "path": perf_pdf,
        "sha256": perf_sha,
        "locator": "file",
        "kind": "company_material",
        "provenance": "user_authorized_fact",
        "library_category": "performance_contract",
        "library_summary": "套包：云南输油二部阴极保护整改项目 | 业主/甲方：国家管网华南分公司 | 合同金额（万元）：48.92",
        "library_structured_facts": {
            "client_name": "国家管网华南分公司",
            "contract_amount_wan": 48.92,
            "signed_year": "2023",
            "has_acceptance": True,
        },
        "library_group_id": "library-group-performance_contract-harvest-perf-001",
        "library_lazy_pdf_pages": [
            {"page": 1, "page_role": "合同首页"},
            {"page": 2, "page_role": "合同签署页"},
            {"page": 3, "page_role": "验收报告"},
        ],
    })
    lic_src_ref = SourceRef.model_validate({
        "source_id": "library-lic-1-1",
        "title": "营业执照（副本）",
        "path": lic_pdf,
        "sha256": lic_sha,
        "locator": "file",
        "kind": "company_material",
        "provenance": "user_authorized_fact",
        "library_category": "business_license",
        "library_group_id": "library-group-business_license-harvest-lic-001",
        "library_lazy_pdf_pages": [{"page": 1}],
    })

    sources = [perf_src_ref.model_dump(mode="json"), lic_src_ref.model_dump(mode="json")]
    attachments = []
    for src in sources:
        lazy_pages = src["library_lazy_pdf_pages"]
        gid = src["library_group_id"]
        title = "营业执照" if src["library_category"] == "business_license" else src["title"]
        for entry in lazy_pages:
            pno = int(entry["page"])
            role_hint = str(entry.get("page_role") or "")
            attachments.append({
                "attachment_id": f"{src['source_id']}-p{pno:03d}",
                "title": title,
                "path": src["path"],
                "sha256": src["sha256"],
                "source_refs": [src["source_id"]],
                "description": f"固定资料库 PDF 原件（第{pno}/{len(lazy_pages)}页）。",
                "bundle_id": gid,
                "page_index": pno,
                "page_count": len(lazy_pages),
                "pdf_page": pno,
                **({"page_role": role_hint} if role_hint else {}),
            })

    group_rows, image_rows = proof_groups(sources, attachments)
    assert len(group_rows) == 2
    assert len(image_rows) == 4
    perf_imgs = [img for img in image_rows if img["group_id"] == "library-group-performance_contract-harvest-perf-001"]
    assert [img["pdf_page"] for img in perf_imgs] == [1, 2, 3]
    assert [img["page_role"] for img in perf_imgs] == ["合同首页", "合同签署页", "验收报告"]
    assert all(img["mime_type"] == "image/png" for img in image_rows)

    # 2. Build frozen Knowledge manifest with per-page cached PDF text
    facts_file = tmp_path / "facts.json"
    facts_file.write_text("[]", encoding="utf-8")
    ocr_file = tmp_path / "ocr.json"
    ocr_rows = [
        {"source_sha256": perf_sha, "page": 1, "locator": "pdf/page[1]", "provider": "archive_page_native",
         "text": "云南输油二部阴极保护整改项目 甲方：国家管网华南分公司"},
        {"source_sha256": perf_sha, "page": 2, "locator": "pdf/page[2]", "provider": "archive_page_native",
         "text": "合同签字盖章页 金额48.92万元"},
        {"source_sha256": perf_sha, "page": 3, "locator": "pdf/page[3]", "provider": "archive_page_native",
         "text": "竣工验收报告 验收合格"},
    ]
    ocr_file.write_text(json.dumps(ocr_rows, ensure_ascii=False), encoding="utf-8")
    manifest_file = tmp_path / "manifest.json"
    manifest_payload = {
        "schema_version": 1,
        "main_tender": {"format": "pdf", "source_id": "tender-1"},
        "pdf": {"source_id": "tender-1", "title": "tender.pdf", "path": str(tender_pdf), "sha256": tender_sha, "role": "tender"},
        "pdfs": [],
        "docx": [],
        "xlsx": [],
        "groups": group_rows,
        "evidence": image_rows,
        "facts": {"path": str(facts_file), "sha256": sha256(facts_file.read_bytes()).hexdigest()},
        "ocr": {"path": str(ocr_file), "sha256": sha256(ocr_file.read_bytes()).hexdigest()},
    }
    manifest_file.write_text(json.dumps(manifest_payload, ensure_ascii=False), encoding="utf-8")

    loaded = knowledge.Knowledge(str(manifest_file))

    # Core credentials include the PDF business license; performance card has all 3 page roles
    summary = loaded._archive_summary()
    assert summary["total_groups"] == 2
    assert any(c["category"] == "business_license" and c["title"] == "营业执照" for c in summary["core_credentials"])
    perf_card = loaded.package_index.cards["library-group-performance_contract-harvest-perf-001"]
    assert perf_card["page_count"] == 3
    assert perf_card["page_roles"]["has_cover"] is True
    assert perf_card["page_roles"]["has_contract_stamp"] is True
    assert perf_card["page_roles"]["has_acceptance"] is True

    # Group listing reports per-page pdf_page & ocr_available without rendering any PNGs yet
    grp_view = loaded._company_group("library-group-performance_contract-harvest-perf-001")
    assert grp_view["total"] == 3
    assert [item["pdf_page"] for item in grp_view["items"]] == [1, 2, 3]
    assert all(item["ocr_available"] is True for item in grp_view["items"])
    assert not loaded.rendered_evidence_root.exists()

    # Lazy render only page 2 when requested via evidence_image / _company_evidence
    p2_id = perf_imgs[1]["evidence_id"]
    png_bytes, mime = loaded.evidence_image(p2_id)
    assert mime == "image/png"
    with Image.open(BytesIO(png_bytes)) as im:
        assert im.format == "PNG" and im.size[0] > 100 and im.size[1] > 100
    rendered_files = list(loaded.rendered_evidence_root.glob("*.png"))
    assert len(rendered_files) == 1
    assert f"-p0002.png" in rendered_files[0].name

    # _company_evidence(view="both") returns per-page OCR text (only page 2!) + image block
    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
    blocks = loaded._company_evidence(p2_id, view="both")
    assert len(blocks) == 2
    meta = json.loads(blocks[0]["text"])
    assert meta["pdf_page"] == 2
    assert meta["ocr_available"] is True
    assert "48.92万元" in meta["ocr_unverified_transcription"][0]["text"]
    assert "竣工验收" not in meta["ocr_unverified_transcription"][0]["text"]
    assert blocks[1]["type"] == "image"

    # Word mounting via draft._render embeds all 3 lazy PDF pages cleanly
    monkeypatch.setattr(knowledge, "_knowledge", lambda: loaded)
    doc = Document()
    draft._block(doc, {"type": "group", "group_id": "library-group-performance_contract-harvest-perf-001", "caption": "业绩原件"}, None)
    assert len(doc.inline_shapes) == 3
    assert len(list(loaded.rendered_evidence_root.glob("*.png"))) == 3

    # SHA-256 integrity check detects tampering on disk
    loaded._verified_pdf_cache.clear()
    perf_pdf.write_bytes(perf_pdf.read_bytes() + b"\n%tampered")
    with pytest.raises(knowledge.EvidenceError, match="完整性失败"):
        loaded.evidence_image(perf_imgs[0]["evidence_id"])
