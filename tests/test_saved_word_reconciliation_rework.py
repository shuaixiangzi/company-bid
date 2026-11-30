"""Review rework: same-source closing must survive a same-name foreign table."""

from docx import Document

from company_bid.models import DocumentPackage
from company_bid.rendering import _reconcile_section_content_issues
from test_review_document import review_package

HEADING = "（二）响应函附录"
LABELS = ["项目名称", "项目编号", "响应人名称", "投标报价"]


def base_package(tmp_path, *, native=False):
    data = review_package(tmp_path).model_dump(mode="json")
    data["synthetic"] = False
    requirement = data["requirements"][0]["requirement_id"]
    tender = next(source for source in data["sources"] if source["source_id"] == "S-TENDER")
    original = {**tender, "source_id": "S-ORIGINAL", "provenance": "original", "synthetic": False}
    data["sources"].append(original)
    blocks = []
    if native:
        rows = [[{"text": label}, {"text": value}] for label, value in zip(
            LABELS, ["甲项目", "AP-001", "甲公司", "含税：100 元"])]
        blocks.append({"kind": "table", "table": {
            "table_id": "TABLE-APPENDIX", "section_id": "APPENDIX-CONTENT", "title": HEADING,
            "columns": ["C1", "C2"], "rows": rows, "source_refs": ["S-ORIGINAL"],
            "requirement_refs": [requirement], "header_from_columns": False, "repeat_header_rows": 1}})
    else:
        blocks.append({"kind": "paragraph", "source_refs": ["S-ORIGINAL"],
                       "text": "\n".join(f"{label}\t{value}" for label, value in zip(
                           LABELS, ["甲项目", "AP-001", "甲公司", "含税：100 元"]))})
    data["sections"].extend([
        {"section_id": "APPENDIX-HEADING", "title": HEADING, "requirement_refs": [requirement],
         "document_role": "response", "render_body": True,
         "blocks": [{"kind": "paragraph", "text": HEADING, "source_refs": ["S-ORIGINAL"]},
                    {"kind": "issue", "issue_id": "M-900", "requirement_refs": [requirement],
                     "source_refs": ["S-ORIGINAL"]}]},
        {"section_id": "APPENDIX-CONTENT", "title": HEADING + " 项目名称 项目编号", "requirement_refs": [requirement],
         "document_role": "response", "render_body": True, "blocks": blocks},
    ])
    data["issues"].append({"issue_id": "M-900", "section_id": "APPENDIX-HEADING", "title": "指定章节内容待补",
                           "reason": "已定位章节标题，但没有可装配的正文、原表或证明内容。",
                           "action": "补充该章节原始格式与资料后重新读取。", "severity": "missing",
                           "requirement_refs": [requirement], "source_requirement": "响应函附录"})
    return DocumentPackage.model_validate(data)


def saved_word(path, rows):
    document = Document()
    document.add_paragraph(HEADING, "Heading 1")
    table = document.add_table(rows=0, cols=2)
    for row in rows:
        cells = table.add_row().cells
        for index, value in enumerate(row):
            cells[index].text = value
    document.save(path)
    return path


def test_the_target_native_table_under_the_heading_closes_the_issue(tmp_path):
    package = base_package(tmp_path, native=True)
    path = saved_word(tmp_path / "native.docx", [
        ["项目名称", "甲项目"], ["项目编号", "AP-001"], ["响应人名称", "甲公司"], ["投标报价", "含税：100 元"]])
    updated, records = _reconcile_section_content_issues(package, Document(path), path)
    assert "M-900" not in {issue.issue_id for issue in updated.issues}
    assert records and records[0]["fixed_cells_checked"] >= 3


def test_a_same_name_table_from_another_source_keeps_the_issue(tmp_path):
    package = base_package(tmp_path)
    # 乙 table: same heading, shape and labels, different fixed values.
    path = saved_word(tmp_path / "foreign.docx", [
        ["项目名称", "乙项目"], ["项目编号", "BP-999"], ["响应人名称", "乙公司"], ["投标报价", "含税：999 元"]])
    updated, records = _reconcile_section_content_issues(package, Document(path), path)
    assert "M-900" in {issue.issue_id for issue in updated.issues}
    assert records == []


def test_a_missing_table_keeps_the_issue(tmp_path):
    package = base_package(tmp_path)
    document = Document()
    document.add_paragraph(HEADING, "Heading 1")
    path = tmp_path / "missing.docx"
    document.save(path)
    updated, records = _reconcile_section_content_issues(package, document, path)
    assert "M-900" in {issue.issue_id for issue in updated.issues}
    assert records == []
