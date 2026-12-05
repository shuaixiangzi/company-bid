"""Native mixed-format evidence, including the public MCP tool protocol."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.shared import Cm
import pytest
from reportlab.pdfgen.canvas import Canvas

from company_bid.platform.uploads import IncomingFile, LibraryProblem, detect_type
from company_bid.tender_xlsx import read_workbook

from experiments.deepseek_harness.knowledge import EvidenceError, Knowledge


_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_P = "http://schemas.openxmlformats.org/package/2006/relationships"
_T = "http://schemas.openxmlformats.org/package/2006/content-types"
_SHEET = f"""<worksheet xmlns="{_S}"><sheetData>
<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" s="1"><v>0.98</v></c>
<c r="C1"><f>B1+1</f><v>1.98</v></c><c r="D1"><f>SUM(C1)</f><v/></c>
<c r="E1" s="2"><v>45292</v></c><c r="F1" s="3"><v>13</v></c></row>
<row r="2"><c r="A2" t="inlineStr"><is><t>自合同签订生效之日起300天</t></is></c>
<c r="B2" t="inlineStr"><is><t>90万元</t></is></c></row>
<row r="4"><c r="A4" t="inlineStr"><is><t>费用备注</t></is></c></row>
<row r="6"><c r="F6" t="inlineStr"><is><t>{"详细说明" * 150}</t></is></c></row>
</sheetData><mergeCells><mergeCell ref="A4:B4"/></mergeCells></worksheet>"""


def _workbook(*, sheet=_SHEET, target="worksheets/sheet1.xml", external=False, macro=False):
    result = BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as archive:
        items = {
            "[Content_Types].xml": f'<Types xmlns="{_T}"><Override PartName="/xl/workbook.xml" '
                                   'ContentType="application/vnd.openxmlformats-officedocument.'
                                   'spreadsheetml.sheet.main+xml"/></Types>',
            "_rels/.rels": f'<Relationships xmlns="{_P}"><Relationship Id="rId1" '
                           f'Type="{_R}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
            "xl/workbook.xml": f'<workbook xmlns="{_S}" xmlns:r="{_R}"><sheets>'
                               '<sheet name="需求一览表" sheetId="1" r:id="sheet"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{_P}"><Relationship Id="sheet" '
                                         f'Type="{_R}/worksheet" Target="{target}" '
                                         f'TargetMode="{"External" if external else "Internal"}"/>'
                                         f'<Relationship Id="strings" Type="{_R}/sharedStrings" Target="sharedStrings.xml"/>'
                                         f'<Relationship Id="styles" Type="{_R}/styles" Target="styles.xml"/></Relationships>',
            "xl/worksheets/sheet1.xml": sheet,
            "xl/sharedStrings.xml": f'<sst xmlns="{_S}"><si><r><t>最高投标</t></r><rPh><t>ignored</t></rPh>'
                                    '<r><t>折扣率</t></r></si></sst>',
            "xl/styles.xml": f'<styleSheet xmlns="{_S}"><numFmts><numFmt numFmtId="164" formatCode="00000"/></numFmts>'
                             '<cellXfs><xf numFmtId="0"/><xf numFmtId="9"/>'
                             '<xf numFmtId="14"/><xf numFmtId="164"/></cellXfs></styleSheet>',
        }
        if macro:
            items["xl/vbaProject.bin"] = b"test figure"
        for name, data in items.items():
            archive.writestr(name, data)
    return result.getvalue()


def _row(root, name, data, role="tender"):
    path = root / name
    path.write_bytes(data)
    return {"source_id": name, "title": name, "path": str(path), "sha256": sha256(data).hexdigest(), "role": role}


@pytest.fixture
def mixed(tmp_path):
    output = BytesIO()
    document = Document()
    document.add_heading("第一章 投标人须知", level=1)
    document.add_paragraph("资格条件：提交现场服务材料。")
    table = document.add_table(rows=3, cols=3)
    table.cell(0, 0).text = "报价项目"
    table.cell(0, 1).text = "未税报价"
    table.cell(1, 0).text = "服务费用"
    table.cell(1, 1).merge(table.cell(2, 2))
    table.rows[1].height = Cm(1.8)
    document.save(output)
    main = _row(tmp_path, "main.docx", output.getvalue())
    annex = _row(tmp_path, "annex.xlsx", _workbook())
    private = _row(tmp_path, "private.xlsx", _workbook(), role="project_supplement")

    pdf = BytesIO()
    canvas = Canvas(pdf)
    canvas.drawString(60, 700, "Contract annex delivery")
    canvas.save()
    pdf_annex = _row(tmp_path, "terms.pdf", pdf.getvalue())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "pdf": None, "pdfs": [pdf_annex], "docx": [main], "xlsx": [annex],
        "unread_supplements": [private],
        "main_tender": {"format": "docx", "source_id": "main.docx"},
        "groups": [], "evidence": [], "facts": _row(tmp_path, "facts.json", b"[]"),
    }), encoding="utf-8")
    return manifest


def test_docx_main_tools_and_native_slots_with_pdf_annex(mixed):
    source = Knowledge(mixed)
    assert source.main_row["source_id"] == "main.docx" and source.pdf_row is None
    sources = source._sources("tender")["items"]
    by_id = {row["source_id"]: row for row in sources}
    assert by_id["main.docx"]["is_main"] and by_id["main.docx"]["block_count"] == 3
    assert by_id["annex.xlsx"]["sheets"][0]["name"] == "需求一览表"
    assert by_id["private.xlsx"]["role"] == "project_supplement"
    assert "sheets" not in by_id["private.xlsx"]
    docx = source._docx_view()
    assert docx["items"][0]["heading_level"] == 1 and source._tender_search("资格条件", "docx")["items"][0]["block"] == 2
    native = source.docx_table_block("main.docx", 3)
    assert native["body_index"] == 2 and native["merges"] == [[1, 1, 2, 2]]
    assert native["row_heights_cm"][1] == pytest.approx(1.8, abs=0.01)
    view = source._docx_view(block=3, rows_offset=1, limit=1)
    assert view["next_rows_offset"] == 2 and view["fillable_slots"] == [
        {"row": 1, "column": 1, "cell": [1, 1], "range": [1, 1, 2, 2],
         "left_label": "服务费用", "above_label": "未税报价"}
    ]
    assert "Contract annex delivery" in source._page(1, "terms.pdf")
    with pytest.raises(EvidenceError, match="没有默认 PDF"):
        source._page(1)


def test_native_xlsx_cache_formula_coordinates_and_pagination(mixed):
    source = Knowledge(mixed)
    for query, address in (("0.98", "B1"), ("98%", "B1"), ("300", "A2"), ("90", "B2")):
        hits = source._tender_search(query, "xlsx")["items"]
        assert {(item["role"], item["coordinate"]) for item in hits} == {("tender", f"需求一览表!{address}")}
        assert all(query in item["excerpt"] for item in hits)
    window = source._xlsx_view(source_id="annex.xlsx", sheet="需求一览表", rows_offset=0, limit=2)
    values = {cell["cell"]: cell for row in window["rows"] for cell in row["cells"]}
    assert window["next_rows_offset"] == 2 and window["total_rows"] == 6
    assert values["A1"]["value"] == "最高投标折扣率"
    assert (values["B1"]["value"], values["B1"]["raw_value"]) == ("98%", "0.98")
    assert (values["C1"]["formula"], values["C1"]["value"], values["C1"]["formula_cache_status"]) == ("B1+1", "1.98", "cached")
    assert (values["D1"]["formula"], values["D1"]["value"], values["D1"]["formula_cache_status"]) == ("SUM(C1)", None, "missing")
    assert values["E1"]["value"] == "2024-01-01" and values["F1"]["value"] == "00013"
    assert source._xlsx_view(sheet="需求一览表", rows_offset=2, limit=2)["merges"] == ["A4:B4"]
    long = source._xlsx_view(sheet="需求一览表", rows_offset=5, columns_offset=5, limit=1)["rows"][0]["cells"][0]
    assert len(long["value"]) == 400 and long["value_length"] == 600
    assert len(source._xlsx_view(sheet="需求一览表", cell="F6")["cell"]["value"]) == 600


@pytest.mark.parametrize("problem,code", [
    ("macro", "upload_macro_enabled"), ("encrypted", "upload_encrypted"),
    ("broken", "upload_corrupted"), ("external", "upload_corrupted"),
    ("doctype", "upload_archive_unsafe"), ("sparse_limit", "upload_archive_unsafe"),
    ("overlapping", "upload_corrupted"),
])
def test_xlsx_upload_fails_closed_on_unsafe_package(tmp_path, problem, code):
    data = {
        "macro": lambda: _workbook(macro=True),
        "encrypted": _workbook,
        "broken": lambda: _workbook(sheet="<worksheet>"),
        "external": lambda: _workbook(target="https://example.invalid/sample.xml", external=True),
        "doctype": lambda: _workbook(sheet="<!DOCTYPE worksheet [<!ENTITY ext SYSTEM 'file:///does-not-exist'>]>" + _SHEET),
        "sparse_limit": lambda: _workbook(sheet=_SHEET.replace('r="F6"', 'r="XFD6"')),
        "overlapping": lambda: _workbook(sheet=_SHEET.replace("</mergeCells>", '<mergeCell ref="B4:C4"/></mergeCells>')),
    }[problem]()
    if problem == "encrypted":
        marked = bytearray(data)
        marked[marked.index(b"PK\x01\x02") + 8] |= 1
        data = bytes(marked)
    path = tmp_path / "invalid.xlsx"
    path.write_bytes(data)
    with pytest.raises(LibraryProblem) as error:
        detect_type(IncomingFile(path, path.name, sha256(data).hexdigest(), len(data)), frozenset({"xlsx"}))
    assert error.value.code == code
    with pytest.raises(LibraryProblem):
        read_workbook(data)


def test_mcp_office_tool_windows_and_docx_progress_without_pdf_main(mixed, tmp_path):
    script = Path(__file__).with_name("server.py")
    root = script.parents[2]
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "bid_tender_xlsx", "arguments": {"sheet": "需求一览表", "cell": "B1"}}},
    ]
    requests.extend({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                     "params": {"name": "bid_tender_docx", "arguments": args}}
                    for ident, args in enumerate(({"offset": 1}, {"block": 3, "limit": 1}, {"block": 99}), 3))
    run = subprocess.run([sys.executable, "-B", str(script), "--manifest", str(mixed), "--output", str(tmp_path / "mcp")],
                         input="\n".join(json.dumps(request) for request in requests).encode(),
                         capture_output=True, check=True, env=env, timeout=30)
    listed, reply, *docx_replies = map(json.loads, run.stdout.decode("utf-8").splitlines())
    assert "bid_tender_xlsx" in {tool["name"] for tool in listed["result"]["tools"]}
    assert json.loads(reply["result"]["content"][0]["text"])["cell"]["raw_value"] == "0.98"
    assert ["error" in json.loads(item["result"]["content"][0]["text"]) for item in docx_replies] == [False, False, True]
    events = (tmp_path / "mcp" / "tool-events.private.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["docx_progress"] for line in events[1:]] == [
        {"source_id": "main.docx", "start": 1, "end": 3, "total": 3},
        {"source_id": "main.docx", "block": 3, "start": 0, "end": 1, "total": 3},
        None,
    ]


def test_manifest_rejects_private_xlsx_in_the_official_tool_namespace(mixed):
    manifest = json.loads(mixed.read_text(encoding="utf-8"))
    manifest["xlsx"].extend(manifest["unread_supplements"])
    mixed.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EvidenceError, match="只有正式招标 XLSX"):
        Knowledge(mixed)
