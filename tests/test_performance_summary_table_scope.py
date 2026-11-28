"""Historical proof summary cells follow their tender scope and keep the editable grid."""

from hashlib import sha256

from docx.oxml.ns import qn
import pytest

from company_bid.models import TableSpec
from company_bid.rendering import _render_bid
from company_bid.source_format_contracts import NativeTableLayout, format_digest
from test_batch2_depth_and_materials import inventory
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture


HEADERS = ("序号", "项目名称", "发包\n人", "合同额（万元）", "附件索引", "备注")


def _proofs(tmp_path, *placements):
    data = inventory(tmp_path, [(identity, "performance_contract", f"合成合同{identity}", "", pages)
                                for identity, _, _, pages in placements])
    placements = {identity: (section, refs) for identity, section, refs, _ in placements}
    blocks = {}
    for attachment in data["attachments"]:
        section, refs = placements[attachment["bundle_id"]]
        attachment.update(section_id=section, requirement_refs=refs)
        blocks.setdefault(section, []).append({"kind": "attachment", "attachment_id": attachment["attachment_id"]})
    return data, blocks


def _requirement(identity, text):
    return {"requirement_id": identity, "text": text, "source_refs": ["tender"],
            "response_mode": "table", "category": "qualification"}


def _quoted_header(headers=HEADERS):
    return "响应人业绩统计表（后附业绩材料）\n" + "\t".join(headers)


def _fact(identity, label, value, *refs):
    return {"fact_id": identity, "label": label, "value": value, "source_refs": list(refs)}


def _rows(word_table):
    return [[cell.text for cell in row.cells] for row in word_table.rows]


def test_generic_qualification_table_uses_its_exact_quote_local_groups_and_fixed_capacity(tmp_path):
    proof, blocks = _proofs(tmp_path,
        ("other", "S", ["R-OTHER"], ["合同首页"]),
        ("a", "S", ["R"], ["合同首页", "验收报告"]),
        ("b", "S", ["R"], ["合同首页"]),
        ("extra", "S", ["R"], ["合同首页"]),
        ("sibling", "OTHER", ["R"], ["合同首页"]))
    manifest, _ = fixture(tmp_path)
    table = _table("S", "PERF", "资格审查材料", [f"C{i}" for i in range(6)], [HEADERS,
        ("7", "____", "", "", "", ""), ("8", "", "", "", "", "")],
        header_from_columns=False, requirement_refs=["R", "R-OTHER"], column_widths=[28, 120, 65, 45, 100, 80])
    bid = _document_package(tmp_path, [
        _section("TOP", "证明材料", [_paragraph("按许可范围装订。")]),
        {**_section("S", "资格审查材料", [table, *blocks["S"]], level=2), "requirement_refs": ["R", "R-OTHER"]},
        _section("OTHER", "补充证明", blocks["OTHER"], level=2),
    ], requirements=[_requirement("R", _quoted_header()), _requirement("R-OTHER", "补充资格证明材料。")],
        sources=[*manifest["sources"], *proof["sources"]], attachments=proof["attachments"], synthetic=False, facts=[
            _fact("project", "项目名称", "源项目甲", "source-a-1"),
            _fact("owner", "发包人", "源发包人甲", "source-a-1", "source-a-2"),
            _fact("amount", "合同金额", "123万元", "source-a-1"),
            _fact("wrong-unit", "合同金额", "212元", "source-b-1"),
            _fact("cross-group", "发包人", "跨组错误", "source-b-1", "source-other-1"),
        ])
    before = bid.model_dump()
    document = _render_bid(bid)
    summary = document.tables[0]
    rows = _rows(summary)
    assert rows[0] == list(HEADERS)
    assert rows[1] == ["7", "源项目甲", "源发包人甲", "123万元", "详见后附第 2 组业绩证明（共 2 页）", ""]
    assert rows[2] == ["8", "合成合同b 【待经办核对】", "【待经办核对】", "【待经办核对】",
                       "详见后附第 3 组业绩证明（共 1 页）", ""]
    assert len(document.inline_shapes) == 6
    assert any(p.text == "本表以外另附 1 组业绩证明，详见本节后附材料。" for p in document.paragraphs)
    assert bid.model_dump() == before


@pytest.mark.parametrize(("title", "requirement_text", "headers"), [
    ("施工进度计划", _quoted_header(), HEADERS),
    ("工程项目报价汇总表", _quoted_header(), HEADERS),
    ("正在施工的类似工程情况表", _quoted_header(), HEADERS),
    ("登记一览表", _quoted_header(), HEADERS),
    ("登记一览表", "同册另附业绩统计表。\n序号\t项目名称\t合同金额", HEADERS),
    ("登记一览表", _quoted_header(), (*HEADERS[:3], "投标报价", *HEADERS[4:])),
])
def test_nonperformance_tables_keep_their_source_cells(tmp_path, title, requirement_text, headers):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页"]))
    manifest, _ = fixture(tmp_path)
    table = _table("S", "GRID", title, headers, [("9", "____", "", "", "", "")])
    package = _document_package(tmp_path, [_section("S", "资格审查材料", [table, *blocks["S"]])],
        requirements=[_requirement("R", requirement_text)],
        sources=[*manifest["sources"], *proof["sources"]], attachments=proof["attachments"], synthetic=False)
    document = _render_bid(package)
    assert _rows(document.tables[0]) == [list(headers), ["9", "____", "", "", "", ""]]
    assert len(document.inline_shapes) == 1


def test_same_qualification_title_and_header_need_the_same_quoted_table_source(tmp_path):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页"]))
    manifest, _ = fixture(tmp_path)
    original = manifest["sources"][0]
    def named(identity, locator):
        return {**original, "source_id": identity, "locator": locator}

    first = _table("S", "OTHER", "资格审查材料", HEADERS, [[""] * 6], source_refs=["FIRST"])
    second = _table("S", "PERF", "资格审查材料", HEADERS, [[""] * 6], source_refs=["SECOND"])
    scoped = {**_requirement("R", _quoted_header()), "source_refs": ["QUOTE"]}
    package = _document_package(tmp_path, [_section("S", "资格审查材料", [first, second, *blocks["S"]])],
        requirements=[scoped], sources=[*manifest["sources"], *proof["sources"],
            named("FIRST", "pdf/page[1]/table[0]"), named("SECOND", "pdf/page[1]/table[1]"),
            named("QUOTE", "pdf/page[1]/line[3]; through=pdf/page[1]/table[1]")],
        attachments=proof["attachments"], synthetic=False)
    document = _render_bid(package)
    assert _rows(document.tables[0]) == [list(HEADERS), [""] * 6]
    assert document.tables[1].cell(1, 4).text == "详见后附第 1 组业绩证明（共 1 页）"


@pytest.mark.parametrize("condition", ["split", "before", "synthetic"])
def test_summary_needs_complete_in_section_proof_with_admissible_sources(tmp_path, condition):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页", "验收报告"]))
    manifest, _ = fixture(tmp_path)
    table = _table("S", "GRID", "业绩汇总表", HEADERS, [("", "", "", "", "", "")])
    section = _section("S", "资格审查材料", [table, *blocks["S"]])
    sections = [section]
    if condition == "split":
        proof["attachments"][1]["section_id"] = "OTHER"
        sections.append(_section("OTHER", "其他证明", [section["blocks"].pop()]))
    elif condition == "before":
        section["blocks"] = [*blocks["S"], table]
    else:
        proof["sources"][1]["synthetic"] = True
    package = _document_package(tmp_path, sections, requirements=[_requirement("R", _quoted_header())],
        sources=[*manifest["sources"], *proof["sources"]], attachments=proof["attachments"], synthetic=False)
    document = _render_bid(package)
    assert _rows(document.tables[0]) == [list(HEADERS), [""] * 6]
    assert len(document.inline_shapes) == 2


@pytest.mark.parametrize("protected", ["printed", "merge"])
def test_summary_does_not_repurpose_protected_body_grid(tmp_path, protected):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页"]))
    manifest, _ = fixture(tmp_path)
    row = ["3", "", "", "", "", "按顺序附原件" if protected == "printed" else ""]
    merges = [{"row": 0, "column": 4, "row_span": 1, "col_span": 2}] if protected == "merge" else []
    table = _table("S", "GRID", "业绩汇总表", HEADERS, [row], merges=merges)
    package = _document_package(tmp_path, [_section("S", "业绩汇总表", [table, *blocks["S"]])],
        sources=[*manifest["sources"], *proof["sources"]], attachments=proof["attachments"], synthetic=False)
    document = _render_bid(package)
    summary = document.tables[0]
    assert _rows(summary) == [list(HEADERS), row]
    if merges:
        assert summary.cell(1, 4)._tc is summary.cell(1, 5)._tc


@pytest.mark.parametrize(("limit_text", "listed"), [
    ("", 6), ("本表最多填报两项。", 2), ("每项业绩的证明材料不超过两份。", 6),
    ("每项业绩最多提交两组证明材料。", 6), ("本表最多列出两组证明材料。", 6),
])
def test_simple_summary_covers_every_scoped_group_unless_the_tender_caps_rows(tmp_path, limit_text, listed):
    proof, blocks = _proofs(tmp_path, *((str(i), "S", ["R"], ["合同首页"]) for i in range(1, 7)))
    manifest, _ = fixture(tmp_path)
    table = _table("S", "GRID", "类似项目业绩汇总表", HEADERS, [[""] * 6 for _ in range(3)],
                   column_widths=[30, 120, 65, 65, 100, 60])
    package = _document_package(tmp_path, [_section("S", "资格审查材料", [table, *blocks["S"]])],
        requirements=[_requirement("R", f"{_quoted_header()}\n{limit_text}")],
        sources=[*manifest["sources"], *proof["sources"]], attachments=proof["attachments"], synthetic=False)
    document = _render_bid(package)
    rows = _rows(document.tables[0])
    assert len(rows) == max(3, listed) + 1
    assert [row[0] for row in rows[1:listed + 1]] == [str(i) for i in range(1, listed + 1)]
    assert [row[4] for row in rows[1:listed + 1]] == [f"详见后附第 {i} 组业绩证明（共 1 页）" for i in range(1, listed + 1)]
    if listed < 6:
        assert rows[-1] == [""] * 6
        assert any(p.text == "本表以外另附 4 组业绩证明，详见本节后附材料。" for p in document.paragraphs)
    assert len(document.inline_shapes) == 6
    assert len(package.sections[0].blocks[0].table.rows) == 3


def test_native_summary_retains_exact_width_indent_rows_and_editable_rule(tmp_path):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页"]), ("b", "S", ["R"], ["合同首页"]))
    manifest, _ = fixture(tmp_path)
    original = manifest["sources"][0]
    title = "类似项目业绩统计表"
    headers = ["序号", "项目名称", "附件索引"]
    rows = [headers, ["", "____", ""]]
    grid_text = "\n".join("\t".join(row) for row in rows)
    heading_loc, table_loc = "pdf/page[1]/line[1]", "pdf/page[1]/table[1]"

    def quote(source_id, locator, block, text):
        return {**original, "source_id": source_id, "locator":
                f"{locator}; blocks={block}; quote_sha256={sha256(text.encode()).hexdigest()}"}

    table = _table("S", "PERF", title, ["C1", "C2", "C3"], rows,
                   header_from_columns=False, source_refs=["Q-TABLE"])
    table_grid = TableSpec.model_validate(table["table"]).rows
    widths, heights = [35., 55., 180.], [28., 44.]
    cells = [dict(row=r, column=c, font_family="SimSun", font_size_pt=10., bold=r == 0,
                  alignment="center", vertical_alignment="center", left_inset_pt=4.)
             for r in range(2) for c in range(3)]
    cells[4]["underlines"] = [dict(start=0, end=4, width_pt=31., locator="pdf/page[1]/rule[0]")]
    element = NativeTableLayout(fixed_index=0, source_block_id="TABLE", source_locator=table_loc, table_id="PERF",
        bbox=[40., 110., 310., 182.], column_widths_pt=widths, row_heights_pt=heights, cells=cells,
        source_rows=rows, source_merges=[], source_grid_sha256=format_digest(rows),
        output_grid_sha256=format_digest([[cell.model_dump(mode="json") for cell in row] for row in table_grid]))
    layout = dict(schema_version="source-response-format-v1", source_id="tender", source_sha256=original["sha256"],
        physical_page=1, page_width_pt=600., page_height_pt=800., heading_text=title, heading_source_ref="Q-HEADING",
        heading_source_block_id="HEADING", heading_source_locator=heading_loc, heading_bbox=[40., 70., 310., 90.],
        heading_font_family="SimSun", heading_font_size_pt=14., heading_bold=True, heading_alignment="center",
        elements=[element.model_dump(mode="json")], bindings=[], native_read_sha256="a" * 64, frozen_blocks_sha256="b" * 64)
    layout["proof_sha256"] = format_digest(layout)
    section = {**_section("S", title, [table, *blocks["S"]]), "native_format": layout}
    project = "合成已核设备名称" * 9
    package = _document_package(tmp_path, [section], sources=[*manifest["sources"], *proof["sources"],
        quote("Q-HEADING", heading_loc, "HEADING", title), quote("Q-TABLE", table_loc, "TABLE", grid_text)],
        attachments=proof["attachments"], synthetic=False,
        facts=[_fact("project", "项目名称", project, "source-a-1")])
    document = _render_bid(package)
    summary = document.tables[0]
    assert len(summary.rows) == 2 and len(document.inline_shapes) == 2
    assert [col.width.pt for col in summary.columns] == widths
    assert [row.height.pt for row in summary.rows] == heights
    assert summary._tbl.tblPr.find(qn("w:tblInd")).get(qn("w:w")) == "800"
    assert [cell.text for cell in summary.rows[0].cells] == headers
    assert summary.cell(1, 1).text == project
    assert any(run.text == project and run.underline for run in summary.cell(1, 1).paragraphs[0].runs)
    assert any(p.text == "本表以外另附 1 组业绩证明，详见本节后附材料。" for p in document.paragraphs)
    assert package.sections[0].blocks[0].table.rows[1][1].text == "____"
