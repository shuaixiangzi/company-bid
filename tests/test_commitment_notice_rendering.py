from copy import deepcopy
from hashlib import sha256

import pytest
from docx import Document

from company_bid.commitment_notice_rendering import inline_confirmation_issue
from company_bid.commitment_planning import PENDING_LABEL, apply_source_commitment_plan
from company_bid.models import DocumentPackage, file_sha256
from company_bid.rendering import render_package
from test_planning import fixture
from test_source_commitment_plan import requirement, section


@pytest.fixture
def commitment_package(tmp_path):
    title = "1 质量保证承诺书"
    permission = "（格式自拟，要求法定代表人或授权代表签字并加盖公章）"
    quote = title + "\n" + permission
    manifest, _ = fixture(tmp_path)
    tender, company = manifest["sources"]
    tender_path = tmp_path / "tender.txt"
    tender_path.write_text(quote, encoding="utf-8")
    tender.update(sha256=file_sha256(tender_path), provenance="original", synthetic=False,
                  locator=f"paragraph:1; basis=consecutive_blocks_lf_v1; chars[0:{len(quote)}]; quote_sha256={sha256(quote.encode()).hexdigest()}")
    company_path = tmp_path / "company.txt"
    company_path.write_text("虚构公司资料", encoding="utf-8")
    company["sha256"] = file_sha256(company_path)
    prepared = {key: manifest[key] for key in ("project", "company", "sources", "preparation_note")}
    prepared.update(requirements=[requirement("Q", quote), requirement("A", "提交其他商务响应。")],
                    sections=[section("Q", title, ["Q"]), section("A", "2 商务响应", ["A"])], issues=[])

    def register(plan, refs, title, reason, action):
        issue_id = f"M-{len(prepared['issues']) + 1:03}"
        prepared["issues"].append(dict(issue_id=issue_id, section_id=plan["section_id"], title=title,
                                      reason=reason, action=action, source_requirement=permission,
                                      requirement_refs=refs, severity="missing"))
        return issue_id

    apply_source_commitment_plan(prepared, register)
    quality, subsequent = prepared["sections"]
    register(quality, ["Q"], "适用条件待核验", "需另外核对适用性。", "核对适用条件后按清单办理。")
    quality_blocks = [dict(block, requirement_refs=["Q"]) for block in quality["fixed_content"]]
    quality_blocks.extend(dict(kind="issue", issue_id=issue["issue_id"], requirement_refs=issue["requirement_refs"])
                          for issue in prepared["issues"])
    prepared.update(title="试验投标文件", sections=[
        dict(section_id="Q", title=quality["title"], requirement_refs=["Q"], blocks=quality_blocks),
        dict(section_id="A", title=subsequent["title"], requirement_refs=["A"],
             blocks=[dict(kind="paragraph", text="本节按招标条件填写商务应答。"),
                     dict(kind="paragraph", text="商务条件经办人应逐项确认。")]),
    ])
    return prepared


def _notice(package, chapter):
    return inline_confirmation_issue(package, chapter, {issue.issue_id: issue for issue in package.issues},
                                     {source.source_id: source for source in package.sources})


def test_source_bound_confirmation_link_uses_existing_opening_paragraph(tmp_path, commitment_package, monkeypatch):
    package = DocumentPackage.model_validate(commitment_package)
    assert _notice(package, package.sections[0]).issue_id == "M-001"
    result = render_package(package, tmp_path / "rendered", review_document_mode="layered")
    bid = Document(result["bid_docx"]["path"])
    assert next(p for p in bid.paragraphs if p.text.startswith(PENDING_LABEL)).text == PENDING_LABEL + "详见《待补清单》M-001。"
    assert len([p for p in bid.paragraphs if "M-001" in p.text]) == 1
    assert any("M-002" in p.text and "核对适用条件后按清单办理" in p.text for p in bid.paragraphs)
    monkeypatch.setattr("company_bid.commitment_notice_rendering.inline_confirmation_issue", lambda *args: None)
    baseline = render_package(package, tmp_path / "baseline", review_document_mode="layered")
    baseline_bid = Document(baseline["bid_docx"]["path"])
    assert [p._p.xml for p in bid.paragraphs if "M-001" not in p.text] == [
        p._p.xml for p in baseline_bid.paragraphs if "M-001" not in p.text and p.text != PENDING_LABEL]
    assert next(p for p in bid.paragraphs if p.text == "2 商务响应").paragraph_format.page_break_before is True
    issue_row = next(row for row in result["review_document_index"]["issues"] if row["issue_id"] == "M-001")
    assert issue_row["diagnostic_action"] == package.issues[0].action
    for role, identifier in (("issues_docx", "M-001"), ("review_appendix_docx", issue_row["appendix_id"])):
        document = Document(result[role]["path"])
        assert identifier in "\n".join(document._element.body.xpath(".//w:t/text()"))
        assert document._element.xml == Document(baseline[role]["path"])._element.xml


@pytest.mark.parametrize("case", ("copied_label", "missing_proof", "foreign_signing", "different_action", "duplicate_marker", "native_layout"))
def test_unconfirmed_match_keeps_standalone_issue(commitment_package, case):
    data = deepcopy(commitment_package)
    blocks = data["sections"][0]["blocks"]
    if case == "copied_label":
        blocks[0]["content_role"] = "proposal"
    if case == "missing_proof":
        data["sources"][0]["locator"] = "paragraph:other"
    if case == "foreign_signing":
        blocks[-5]["text"] = "响应人公章：________________"
    if case == "different_action":
        data["issues"][0]["action"] += "另须提交附件。"
    if case == "duplicate_marker":
        blocks.append(deepcopy(blocks[-2]))
    package = DocumentPackage.model_validate(data)
    chapter = package.sections[0]
    if case == "native_layout":
        chapter = chapter.model_copy(update={"native_format": object()})
    assert _notice(package, chapter) is None
