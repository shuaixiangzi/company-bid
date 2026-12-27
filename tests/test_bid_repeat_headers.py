import sys
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"))
import draft


def _prepare(rows, *, header_rows=None, append_rows=None, merges=(), existing=()):
    doc = Document()
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    for r, c, r2, c2 in merges:
        table.cell(r, c).merge(table.cell(r2, c2))
    trs = table._tbl.findall(qn("w:tr"))
    for r in existing:
        tr_pr = trs[r].get_or_add_trPr()
        if tr_pr.find(qn("w:tblHeader")) is None:
            tr_pr.append(OxmlElement("w:tblHeader"))
    body = doc.element.body
    native = {"body_index": list(body).index(table._tbl), "fillable_slots": []}
    block = {"type": "source_table", "source_id": "synthetic.docx", "block": 1}
    if header_rows is not None:
        block["header_rows"] = header_rows
    if append_rows is not None:
        block["append_rows"] = append_rows
    return draft._prepared_docx_table(block, doc, native)


def _flags(tbl):
    result = []
    for tr in tbl.findall(qn("w:tr")):
        tr_pr = tr.find(qn("w:trPr"))
        result.append(tr_pr is not None and tr_pr.find(qn("w:tblHeader")) is not None)
    return result


def test_explicit_header_rows_repeats_merged_rows_and_respects_zero():
    rows = [
        ["序号", "项目信息", ""],
        ["", "名称", "要求"],
        ["1", "甲", "满足"],
        ["2", "乙", "满足"],
        ["3", "丙", "满足"],
    ]
    merges = [(0, 0, 1, 0), (0, 1, 0, 2)]
    assert _flags(_prepare(rows, header_rows=2, merges=merges)) == [True, True, False, False, False]
    assert _flags(_prepare(rows, header_rows=0, merges=merges)) == [False, False, False, False, False]


def test_auto_list_header_repeats_merged_rows_and_skips_unclear_tables():
    merged = [
        ["序号", "设备名称", "参数", ""],
        ["", "", "型号", "数量"],
        ["1", "相机", "A1", "2"],
        ["2", "镜头", "B2", "3"],
        ["3", "闪光灯", "C3", "1"],
    ]
    assert _flags(_prepare(merged, merges=[(0, 0, 1, 0), (0, 1, 1, 1), (0, 2, 0, 3)])) == [True, True, False, False, False]
    plain = [
        ["序号", "项目", "评审标准", "响应情况"],
        ["1", "资格", "有效营业执照", "满足"],
        ["2", "报价", "不超过限价", "满足"],
        ["3", "业绩", "类似项目", "满足"],
    ]
    assert _flags(_prepare(plain))[0] is True
    assert _flags(_prepare(plain[:3])) == [False, False, False]
    ambiguous = [["甲", "乙", "丙"], ["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"]]
    assert _flags(_prepare(ambiguous)) == [False, False, False, False]


def test_key_value_table_never_repeats_and_existing_headers_survive():
    kv = [
        ["项目名称", "示范项目"],
        ["投标人名称", "示范公司"],
        ["法定代表人", "张三"],
        ["联系人", "李四"],
        ["联系电话", "0000"],
    ]
    assert _flags(_prepare(kv)) == [False] * 5
    assert _flags(_prepare(kv, append_rows=[["备注", "无"]])) == [False] * 6
    assert _flags(_prepare(kv, existing=[0])) == [True, False, False, False, False]
