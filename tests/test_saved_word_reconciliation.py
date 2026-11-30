from docx import Document

from company_bid.models import DocumentPackage
from company_bid.rendering import _deviation_grid, _reconcile_section_content_issues
from company_bid.models import TableCell, TableSpec
from test_review_document import review_package

ROWS = ["项目名称", "项目编号", "响应人名称", "投标报价", "质量标准", "工期", "项目经理姓名及身份证号码",
        "项目经理证书编号", "备    注"]


def package_with_appendix(tmp_path):
    data = review_package(tmp_path).model_dump(mode="json")
    data["synthetic"] = False
    requirement = data["requirements"][0]["requirement_id"]
    tender = next(source for source in data["sources"] if source["source_id"] == "S-TENDER")
    data["sources"].append({**tender, "source_id": "S-TENDER-ORIGINAL", "provenance": "original", "synthetic": False})
    data["sections"].extend([
        {"section_id": "APPENDIX-HEADING", "title": "（二）响应函附录", "requirement_refs": [requirement],
         "document_role": "response", "render_body": True,
         "blocks": [{"kind": "paragraph", "text": "（二）响应函附录", "source_refs": ["S-TENDER-ORIGINAL"]},
                    {"kind": "issue", "issue_id": "M-900", "requirement_refs": [requirement],
                     "source_refs": ["S-TENDER-ORIGINAL"]}]},
        {"section_id": "APPENDIX-CONTENT", "title": "（二）响应函附录 项目名称 项目编号 响应人名称",
         "requirement_refs": [requirement], "document_role": "response", "render_body": True,
         "blocks": [{"kind": "paragraph", "source_refs": ["S-TENDER-ORIGINAL"],
                     "text": "\n".join(f"{label}\t" for label in ROWS)}]},
    ])
    data["issues"].append({"issue_id": "M-900", "section_id": "APPENDIX-HEADING", "title": "指定章节内容待补",
                           "reason": "已定位章节标题，但没有可装配的正文、原表或证明内容。",
                           "action": "补充该章节原始格式与资料后重新读取。", "severity": "missing",
                           "requirement_refs": [requirement], "source_requirement": "响应函附录"})
    return DocumentPackage.model_validate(data)


def saved_word(path, labels):
    document = Document()
    document.add_paragraph("（二）响应函附录", "Heading 1")
    table = document.add_table(rows=0, cols=2)
    for label in labels:
        row = table.add_row()
        row.cells[0].text = label
        row.cells[1].text = ""
    document.save(path)
    return path


def test_a_restored_same_source_table_closes_only_the_missing_format_issue(tmp_path):
    package = package_with_appendix(tmp_path)
    path = saved_word(tmp_path / "restored.docx", ROWS)
    updated, records = _reconcile_section_content_issues(package, Document(path), path)
    assert "M-900" not in {issue.issue_id for issue in updated.issues}
    assert records[0]["row_count"] == 9 and records[0]["heading"] == "（二）响应函附录"
    assert all(record["issue_id"] == "M-900" for record in records)


def test_a_same_name_table_from_another_source_keeps_the_issue(tmp_path):
    package = package_with_appendix(tmp_path)
    path = saved_word(tmp_path / "other.docx", ["名称", "编号", "地址", "电话"])
    updated, records = _reconcile_section_content_issues(package, Document(path), path)
    assert "M-900" in {issue.issue_id for issue in updated.issues}
    assert records == []


def test_a_missing_original_table_keeps_the_issue(tmp_path):
    package = package_with_appendix(tmp_path)
    document = Document()
    document.add_paragraph("（二）响应函附录", "Heading 1")
    document.add_paragraph("补充该章节原始格式与资料后重新读取。")
    path = tmp_path / "missing.docx"
    document.save(path)
    updated, records = _reconcile_section_content_issues(package, document, path)
    assert "M-900" in {issue.issue_id for issue in updated.issues}
    assert records == []


def deviation_spec():
    rows = [[TableCell(text=text) for text in ("序号", "询比文件条目号", "询比文件的商务条款",
                                                "响应文件的商务条款", "偏离", "说明")]]
    for row in range(4):
        rows.append([TableCell(text="", issue_refs=[f"M-{61 + row * 6 + column:03d}"]) for column in range(6)])
    return TableSpec(table_id="TABLE-DEV", section_id="S", title="5 商务条款偏离表",
                     columns=[f"C{i + 1}" for i in range(6)], rows=rows, source_refs=["S-TENDER"],
                     requirement_refs=["R-1"], header_from_columns=False, repeat_header_rows=1)


def test_a_blank_deviation_grid_becomes_one_stance_decision():
    grid = _deviation_grid(deviation_spec(), {})
    assert grid["label"] == "商务偏离"
    assert len(grid["cells"]) == 24 and len(grid["issue_ids"]) == 24
    assert grid["issue_ids"][0] == "M-061" and grid["issue_ids"][-1] == "M-084"


def test_a_normal_blank_form_is_not_treated_as_a_deviation_stance():
    spec = deviation_spec()
    spec = spec.model_copy(update={"title": "（一）响应人基本情况表",
                                   "rows": [[TableCell(text=text) for text in ("名称", "地址", "电话", "备注")]] +
                                           [[TableCell(text="", issue_refs=[f"M-{index:03d}"]) for _ in range(4)]
                                            for index in range(4)]})
    assert _deviation_grid(spec, {}) is None


def mixed_deviation_spec():
    rows = [[TableCell(text=text) for text in ("序号", "条目号", "商务条款", "响应条款", "偏离", "说明")]]
    rows.append([TableCell(text="1"), TableCell(text="3.2"), TableCell(text="交付期限"),
                 TableCell(text="15 日", issue_refs=["M-901"]), TableCell(text="无偏离"),
                 TableCell(text="")])
    for row in range(5):
        rows.append([TableCell(text="", issue_refs=[f"M-{902 + row * 6 + column:03d}"]) for column in range(6)])
    return TableSpec(table_id="TABLE-MIX", section_id="S", title="5 商务条款偏离表",
                     columns=[f"C{i + 1}" for i in range(6)], rows=rows, source_refs=["S-TENDER"],
                     requirement_refs=["R-1"], header_from_columns=False, repeat_header_rows=1)


def test_a_filled_deviation_row_keeps_its_own_pending_and_blank_rows_make_one_decision():
    grid = _deviation_grid(mixed_deviation_spec(), {})
    assert "M-901" not in grid["issue_ids"]
    assert len(grid["issue_ids"]) == 30
    assert grid["filled_cells"] == [(1, 3)]
    assert grid["label"] == "商务偏离"

