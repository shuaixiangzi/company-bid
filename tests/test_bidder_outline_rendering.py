import hashlib
from pathlib import Path

import pytest
from docx import Document

from company_bid.models import DocumentPackage
from company_bid.rendering import _project_bidder_outline, render_package


def _package(tmp_path, *, duplicate_body_title=False):
    source_path = tmp_path / "tender.docx"
    source = Document()
    ordinals = {}

    def line(identifier, text, level=None):
        ordinals[identifier] = len(source.element.body) - 1
        source.add_heading(text, level) if level else source.add_paragraph(text)

    line("notice", "第一章 采购公告", 1)
    line("scoring", "评审人核对价格的说明。")
    line("format", "第二章 投标文件格式", 1)
    line("cover", "投标文件")
    line("seal", "投标人：（盖章）")
    line("toc", "目 录")
    line("toc_letter", "一、投标函")
    line("toc_qualifications", "二、资格证明资料")
    line("letter", "一、投标函", 1)
    line("letter_text", "投标函原文。")
    line("qualifications", "二、资格证明资料", 1)
    line("licenses", "（一）企业资格", 2)
    line("licenses_text", "附企业原件。")
    if duplicate_body_title:
        line("other_qualifications", "二、资格证明资料", 1)
    source.save(source_path)
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    sources, requirements, sections = [], [], []

    def scoped(key, text, section, source_line):
        sources.append({"source_id": key, "title": "采购原件", "kind": "tender", "provenance": "original",
                        "path": str(source_path), "sha256": digest,
                        "locator": f"word/document.xml/body/block[{ordinals[source_line]}]; "
                                   f"quote_sha256={hashlib.sha256(text.encode()).hexdigest()}"})
        return key

    def section(identifier, title, first_line, text, *, level=1, content_line=None):
        ref = scoped(f"S-{identifier}", title + "\n" + text, identifier, first_line)
        text_ref = scoped(f"P-{identifier}", text, identifier, content_line or first_line)
        req = f"R-{identifier}"
        requirements.append({"requirement_id": req, "category": "procedure", "response_mode": "fixed_text",
                             "text": title + "\n" + text, "source_refs": [ref]})
        sections.append({"section_id": identifier, "title": title, "level": level, "requirement_refs": [req],
                         "blocks": [{"kind": "paragraph", "text": text, "content_role": "neutral",
                                     "source_refs": [text_ref], "requirement_refs": [req]}]})

    section("cover", "投标文件", "cover", "投标人：（盖章）", content_line="seal")
    section("notice", "第一章 采购公告", "notice", "评审人核对价格的说明。", content_line="scoring")
    # The frozen plan has a contents-list copy as well as the actual material.
    section("toc_qualifications", "二、资格证明资料", "toc_qualifications", "二、资格证明资料")
    section("licenses", "（一）企业资格", "licenses", "附企业原件。", level=2, content_line="licenses_text")
    section("letter", "一、投标函", "letter", "投标函原文。", content_line="letter_text")
    return DocumentPackage.model_validate({"title": "投标文件", "preparation_note": "测试样本。",
        "project": {"project_id": "P", "name": "示例项目", "source_refs": ["S-cover"]},
        "company": {"company_id": "C", "name": "示例公司", "source_refs": ["S-cover"]},
        "prescribed_cover_section_id": "cover", "sections": sections, "sources": sources,
        "requirements": requirements})


def test_actual_word_uses_verified_bidder_order_and_preserves_source_quotes(tmp_path):
    package = _package(tmp_path)
    result = render_package(package, tmp_path / "output", review_document_mode="layered")
    main = Document(result["bid_docx"]["path"])
    assert [p.text for p in main.paragraphs if p.style.name in {"Heading 1", "Heading 2"}] == [
        "一、投标函", "二、资格证明资料", "（一）企业资格"]
    body = [p.text for p in main.paragraphs]
    assert "第一章 采购公告" not in body
    assert body.index("一、投标函") < body.index("投标函原文。") < body.index("二、资格证明资料")
    assert body.index("（一）企业资格") < body.index("附企业原件。")
    appendix = Document(result["review_appendix_docx"]["path"])
    assert any("评审人核对价格的说明" in p.text for p in appendix.paragraphs)
    evidence = result["review_document_index"]["bidder_outline"]
    assert {row["section_id"] for row in evidence["review_sections"]} == {"notice", "toc_qualifications"}
    assert [row["title"] for row in evidence["headings"]] == ["一、投标函", "二、资格证明资料", "（一）企业资格"]


def test_ambiguous_body_title_keeps_the_frozen_arrangement(tmp_path):
    package = _package(tmp_path, duplicate_body_title=True)
    assert _project_bidder_outline(package).package is package


def test_projection_reads_only_exact_frozen_bytes(tmp_path):
    package = _package(tmp_path)
    Path(package.sources[0].path).write_bytes(b"different source")
    with pytest.raises(ValueError, match="BIDDER_OUTLINE_SOURCE_HASH_MISMATCH"):
        _project_bidder_outline(package)
