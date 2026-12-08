"""Offline unit tests for the read-only L0 contract share inventory scanner."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

from PIL import Image
import pytest

from company_bid.archive_share_scanner import (
    detect_magic,
    red_seal_ratio,
    write_inventory_reports,
)


def _minimal_pdf(text: str | None = None) -> bytes:
    """Create a tiny valid 1-page PDF (ASCII text stream when `text` is given)."""
    stream = b""
    if text:
        esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 40 700 Td ({esc}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _image_pdf(color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (200, 260), color=color)
    out = BytesIO()
    im.save(out, format="PDF")
    return out.getvalue()


def _minimal_docx() -> bytes:
    out = BytesIO()
    with ZipFile(out, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
    return out.getvalue()


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(p.relative_to(root)): (p.stat().st_size, p.read_bytes())
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_detect_magic_catches_disguised_and_corrupted_formats(tmp_path: Path):
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    assert detect_magic(empty, 0) == ("empty", "zero_bytes")

    rtf_as_doc = tmp_path / "fake.doc"
    rtf_as_doc.write_bytes(b"{\\rtf1\\ansi test}")
    assert detect_magic(rtf_as_doc, rtf_as_doc.stat().st_size) == ("rtf", "rtf_disguised")

    pdf_as_jpg = tmp_path / "wrong.jpg"
    pdf_as_jpg.write_bytes(_minimal_pdf("hello"))
    assert detect_magic(pdf_as_jpg, pdf_as_jpg.stat().st_size) == ("pdf", "ext_mismatch(.jpg)")

    ole_doc = tmp_path / "old.doc"
    ole_doc.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32)
    assert detect_magic(ole_doc, ole_doc.stat().st_size) == ("legacy_doc_ole2", None)

    ole_as_docx = tmp_path / "enc.docx"
    ole_as_docx.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32)
    assert detect_magic(ole_as_docx, ole_as_docx.stat().st_size) == (
        "ole2_or_encrypted_ooxml",
        "legacy_or_encrypted(.docx)",
    )

    bad_zip = tmp_path / "broken.docx"
    bad_zip.write_bytes(b"PK\x03\x04not_a_real_zip")
    assert detect_magic(bad_zip, bad_zip.stat().st_size) == ("corrupted_zip_ooxml", "corrupted_archive")

    good_docx = tmp_path / "ok.docx"
    good_docx.write_bytes(_minimal_docx())
    assert detect_magic(good_docx, good_docx.stat().st_size) == ("docx", None)


def test_red_seal_ratio_distinguishes_blank_and_stamped():
    blank = Image.new("RGB", (120, 120), (255, 255, 255))
    assert red_seal_ratio(blank) == 0.0
    stamped = Image.new("RGB", (120, 120), (255, 255, 255))
    for x in range(40, 70):
        for y in range(40, 70):
            stamped.putpixel((x, y), (210, 35, 35))
    assert red_seal_ratio(stamped) > 0.05


def test_write_inventory_reports_strictly_readonly_and_escapes_html(tmp_path: Path):
    src = tmp_path / "contracts_share"
    d1 = src / "2025_西部管道阴保检测_A&B"
    d2 = src / "2019_历史老合同"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)

    # Native PDF + exact duplicate + scanned PDF + image + junk + clutter + disguised RTF
    native_bytes = _minimal_pdf("Technical Service Contract HT-2025-001 Pipeline Cathodic Protection Inspection")
    (d1 / "合同封面_签署页.pdf").write_bytes(native_bytes)
    (d1 / "合同副本.pdf").write_bytes(native_bytes)  # exact duplicate
    (d1 / "竣工验收报告.pdf").write_bytes(_image_pdf((255, 255, 255)))
    img_buf = BytesIO()
    Image.new("RGB", (80, 80), (240, 240, 240)).save(img_buf, format="PNG")
    (d1 / "增值税专用发票.png").write_bytes(img_buf.getvalue())
    (d1 / "~$临时锁.docx").write_bytes(b"lock")
    (d1 / "Thumbs.db").write_bytes(b"thumb")
    (d1 / "施工日志_周报.pdf").write_bytes(b"%PDF-1.4\nclutter")
    (d2 / "老合同_2019.doc").write_bytes(b"{\\rtf1\\ansi old}")

    before = _snapshot_tree(src)

    # Guard: refusing output directory inside source directory
    with pytest.raises(ValueError, match="拒绝将报告输出目录"):
        write_inventory_reports(src, src / "_report", ref_year=2026)
    assert _snapshot_tree(src) == before

    out = tmp_path / "out_report"
    rep = write_inventory_reports(src, out, hot_years=4, ref_year=2026, red_seal_scan=True)

    # Source tree strictly unmodified
    assert _snapshot_tree(src) == before

    c = rep["counts"]
    assert c["junk_temp_skipped"] == 2
    assert c["total_files"] == 6
    assert c["duplicate_files"] == 1
    assert c["unique_files"] == 5
    assert c["clutter_non_contract_files"] == 1
    assert c["candidate_folder_packages"] == 2
    assert c["hot_packages"] == 1
    assert c["cold_packages"] == 1
    assert rep["pdf_pages"]["native"] == 1
    assert rep["pdf_pages"]["image_only_scan"] == 1
    assert rep["image_pages_unique_non_clutter"] == 1
    assert rep["anomalies"]["rtf_disguised"] == 1
    assert rep["folder_role_coverage"]["invoice"] == 1
    assert rep["folder_role_coverage"]["acceptance"] == 1
    assert rep["p3_recommendations"]

    # All 3 output artifacts exist and HTML escapes `<script>`
    j_data = json.loads((out / "inventory-report.json").read_text(encoding="utf-8"))
    assert j_data["counts"]["total_files"] == 6
    md_text = (out / "inventory-report.md").read_text(encoding="utf-8")
    assert "L0 只读摸底体检报告" in md_text
    html_text = (out / "inventory-report.html").read_text(encoding="utf-8")
    assert "A&amp;B" in html_text or "历史老合同" in html_text
    # Direct XSS escaping check on render_html (Windows forbids `<`/`>` in NTFS names)
    from company_bid.archive_share_scanner import render_html
    injected = dict(rep)
    injected["sample_anomalies"] = [{"path": "dir/<script>alert(1)</script>.pdf", "format": "pdf", "anomaly": "corrupted"}]
    xss_html = render_html(injected, Path("C:/safe/<img src=x>"))
    assert "<script>alert(1)</script>" not in xss_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in xss_html
    assert "<img src=x>" not in xss_html

    # Redacted report hides raw directory names
    out_red = tmp_path / "out_redacted"
    write_inventory_reports(src, out_red, hot_years=4, ref_year=2026, redact_paths=True)
    red_json = (out_red / "inventory-report.json").read_text(encoding="utf-8")
    assert "历史老合同" not in red_json
    assert "西部管道" not in red_json
