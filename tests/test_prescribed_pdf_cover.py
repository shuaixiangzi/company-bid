"""A dedicated PDF cover reuses its physical rows and keeps open issues in review."""

from hashlib import sha256
from io import BytesIO

import pdfplumber
import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from company_bid.models import DocumentPackage, file_sha256
from company_bid.pdf_text_lines import pdf_page_text_lines
from company_bid.prescribed_pdf_cover import recover_cover
from company_bid.rendering import RenderingError, render_package
from test_prescribed_cover_rendering import COVER, package_data, prepared_data


SIZES = (40, 14, 16, 16, 16)
POSITIONS = (690, 410, 220, 180, 140)
WIDTH, HEIGHT = 590, 810


def digest(text):
    return sha256(text.encode()).hexdigest()


def pdf_cover(tmp_path, *, extra=None, duplicate=False, graphic=False):
    path = tmp_path / "native.pdf"
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdf = canvas.Canvas(str(path), pagesize=(WIDTH, HEIGHT))
    for text, size, position in zip(COVER, SIZES, POSITIONS):
        if text == COVER[2] and extra == "cross-page":
            pdf.showPage()
        pdf.setFont("STSong-Light", size)
        pdf.drawCentredString(WIDTH / 2, position, text)
    if extra == "footer":
        pdf.setFont("Helvetica", 8)
        pdf.drawCentredString(WIDTH / 2, 38, "- 1 -")
    if duplicate:
        pdf.drawCentredString(WIDTH / 2, 90, COVER[0])
    if graphic:
        pdf.line(120, 100, 470, 100)
    pdf.save()
    return path


def package_dict(tmp_path, path):
    data = package_data(prepared_data(tmp_path))
    data.update(synthetic=False)
    for source in data["sources"]:
        source.update(path=str(path), sha256=file_sha256(path), provenance="original", synthetic=False)
    full = "\n".join(COVER)
    lines = [f"pdf/page[1]/line[{i}]" for i in range(len(COVER))]
    ids = ["b-" + digest(f"S-BASE::{line}")[:24] for line in lines]
    data["sources"][1]["locator"] = (f"{lines[0]}; basis=consecutive_blocks_lf_v1; chars[0:{len(full)}]; "
        f"quote_sha256={digest(full)}; through={lines[-1]}; blocks={','.join(ids)}")
    for source, line, text in zip(data["sources"][2:], lines[1:], COVER[1:]):
        source["locator"] = (f"{line}; basis=native_block_text_v1; chars[0:{len(text)}]; quote_sha256={digest(text)}")
    data["sources"].append({**data["sources"][0], "source_id": "COMPANY", "kind": "manual_input",
                            "provenance": "manual_input", "locator": "测试经办录入"})
    data["company"]["source_refs"] = ["COMPANY"]
    data["facts"] = [
        {"fact_id": "F-1", "label": "project_number", "value": "TEST-2026-001", "source_refs": ["S-BASE"]},
        {"fact_id": "F-2", "label": "单位名称", "value": data["company"]["name"], "source_refs": ["COMPANY"]},
        {"fact_id": "F-3", "label": "法定代表人", "value": "姓名不可代签", "source_refs": ["COMPANY"]},
    ]
    return data


def test_native_cover_retains_geometry_controlled_values_and_review_ids(tmp_path):
    path = pdf_cover(tmp_path)
    data = package_dict(tmp_path, path)
    data["sources"].append({**data["sources"][1], "source_id": "FULL-ALIAS"})
    data["requirements"][0]["source_refs"].append("FULL-ALIAS")
    package = DocumentPackage.model_validate(data)
    layout = recover_cover(package, package.sections[0])
    with pdfplumber.open(path) as pdf:
        expected = list(pdf_page_text_lines(pdf.pages[0], ()))
    assert [line.text for line in layout.lines] == COVER
    assert [line.bbox for line in layout.lines] == [tuple(line[2]) for line in expected]
    assert [line.size for line in layout.lines] == pytest.approx(SIZES)

    output = render_package(package, tmp_path / "word", review_document_mode="layered")
    bid = Document(output["bid_docx"]["path"])
    assert bid.sections[0].page_width.pt == WIDTH and bid.sections[0].page_height.pt == HEIGHT
    assert bid.sections[0].top_margin.pt == pytest.approx(layout.lines[0].bbox[1], abs=.05)
    for index, (paragraph, line) in enumerate(zip(bid.paragraphs, layout.lines)):
        assert paragraph.alignment == WD_ALIGN_PARAGRAPH.CENTER
        assert paragraph.paragraph_format.line_spacing.pt == pytest.approx(line.bbox[3] - line.bbox[1], abs=.05)
        assert paragraph.runs[0].font.size.pt == pytest.approx(line.size, abs=.05)
        if index:
            assert paragraph.paragraph_format.space_before.pt == pytest.approx(
                line.bbox[1] - layout.lines[index - 1].bbox[3], abs=.05)
    assert [p.text for p in bid.paragraphs[:5]] == [COVER[0], COVER[1] + "TEST-2026-001",
        "响应人：" + package.company.name + " （盖单位章）", COVER[3], COVER[4]]
    assert bid.paragraphs[5]._p.pPr.sectPr is not None
    assert bid.paragraphs[6].text == "目 录"
    assert "M-001" not in "\n".join(p.text for p in bid.paragraphs[:6])
    index = output["review_document_index"]
    assert index["body_issue_ids"] == []
    assert index["cover_issue_ids"] == output["issue_ids"] == [issue.issue_id for issue in package.issues]
    reviews = [Document(output[role]["path"]) for role in ("issues_docx", "review_appendix_docx")]
    for document in reviews:
        text = "".join(element.text or "" for element in document.element.iter(qn("w:t")))
        assert all(issue.issue_id in text for issue in package.issues)

    bid.paragraphs[4].add_run("（编辑测试）")
    edited = BytesIO()
    bid.save(edited)
    assert Document(edited).paragraphs[4].text.endswith("（编辑测试）")


@pytest.mark.parametrize("change", ["cross-page", "line-anchor", "block-id", "other-aggregate", "duplicate-row",
                                   "graphic", "unproven-footer"])
def test_uncertain_native_geometry_retains_existing_cover_and_issues(tmp_path, change):
    path = pdf_cover(tmp_path, extra={"cross-page": "cross-page", "unproven-footer": "footer"}.get(change),
                     duplicate=change == "duplicate-row", graphic=change == "graphic")
    data = package_dict(tmp_path, path)
    aggregate = data["sources"][1]
    if change == "cross-page":
        aggregate["locator"] = aggregate["locator"].replace("through=pdf/page[1]", "through=pdf/page[2]")
    elif change == "line-anchor":
        data["sources"][2]["locator"] = data["sources"][2]["locator"].replace("line[1]", "line[2]")
    elif change == "block-id":
        aggregate["locator"] = aggregate["locator"][:-24] + "0" * 24
    elif change == "other-aggregate":
        data["sources"].append({**aggregate, "source_id": "ALTERNATIVE",
            "locator": aggregate["locator"].replace("page[1]", "page[2]")})
        data["requirements"][0]["source_refs"].append("ALTERNATIVE")
    package = DocumentPackage.model_validate(data)
    assert recover_cover(package, package.sections[0]) is None
    result = render_package(package, tmp_path / "fallback")
    bid = Document(result["bid_docx"]["path"])
    assert "M-001" in "\n".join(p.text for p in bid.paragraphs[:7])


def test_changed_pdf_source_still_blocks_publication(tmp_path):
    path = pdf_cover(tmp_path)
    package = DocumentPackage.model_validate(package_dict(tmp_path, path))
    path.write_bytes(path.read_bytes() + b"\n% changed after freeze")
    assert recover_cover(package, package.sections[0]) is None
    with pytest.raises(RenderingError, match="source hash mismatch"):
        render_package(package, tmp_path / "blocked")
