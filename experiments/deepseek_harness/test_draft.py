import json
import os
import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import RGBColor
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parent))
import draft
import preview


def _embed_form(original, monkeypatch):
    import knowledge

    buf = BytesIO()
    original.save(buf)
    frozen = buf.getvalue()
    monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda _source_id: frozen)
    return frozen


def _geometry_of_tables(doc):
    tags = {qn("w:" + name) for name in ("tblPr", "tblGrid", "trPr", "tcPr")}

    def tree(node):
        return node.tag, sorted(node.attrib.items()), [
            tree(child) for child in node if child.tag != qn("w:tblStyle")
        ]

    return [[tree(node) for node in table._tbl.iter() if node.tag in tags] for table in doc.tables]


def _table_cell_text(doc):
    return [[[cell.xpath(".//w:t/text()") for cell in row.tc_lst] for row in table._tbl.tr_lst]
            for table in doc.tables]


def test_issued_form_flattens_nested_and_malformed_fields_without_losing_visible_results(monkeypatch):
    def control(paragraph, kind):
        char = OxmlElement("w:fldChar")
        char.set(qn("w:fldCharType"), kind)
        paragraph.add_run()._r.append(char)

    def instruction(paragraph, value):
        code = OxmlElement("w:instrText")
        code.text = value
        paragraph.add_run()._r.append(code)

    def simple(paragraph, code, text):
        wrapper = OxmlElement("w:fldSimple")
        wrapper.set(qn("w:instr"), code)
        wrapper.append(paragraph.add_run(text)._r)
        paragraph._p.append(wrapper)

    original = Document()
    table = original.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1))
    cell = table.cell(0, 0).paragraphs[0]
    cell.add_run("标签：")
    control(cell, "begin")
    instruction(cell, " AUTOTEXT ")
    control(cell, "begin")
    instruction(cell, " PAGE ")
    control(cell, "separate")
    cell.add_run("不显示的嵌套域缓存")
    control(cell, "end")
    control(cell, "separate")
    cell.add_run("已显示")
    simple(cell, " DOCPROPERTY Project ", "表名")
    simple(cell, " NUMPAGES ", "2")
    control(cell, "end")
    cell.add_run("。")
    control(cell, "begin")
    instruction(cell, " PAGE ")
    control(cell, "end")  # A legal complex field can omit its cached result.

    broken = table.cell(1, 0).paragraphs[0]
    instruction(broken, " INCLUDETEXT orphan ")
    control(broken, "begin")
    instruction(broken, " INCLUDETEXT malformed ")
    broken.add_run("正文仍保留")
    original.add_paragraph("表后段落")
    _embed_form(original, monkeypatch)
    target = Document()
    draft._block(target, {"type": "issued_form", "source_id": "issued-form"}, None)

    assert _geometry_of_tables(target) == _geometry_of_tables(original)
    assert target.tables[0]._tbl.xpath(".//w:t/text()") == ["标签：", "已显示", "表名", "2", "。", "正文仍保留"]
    assert list(draft._field_instructions(target.element.body)) == [" NUMPAGES ", " PAGE "]
    assert len(target.element.body.xpath(".//w:fldChar")) == 2
    assert target.paragraphs[-1].text == "表后段落"


def test_issued_form_rejects_external_relationship_even_in_cached_display(monkeypatch):
    original = Document()
    p = original.add_paragraph("附件")
    wrapper = OxmlElement("w:fldSimple")
    wrapper.set(qn("w:instr"), " HYPERLINK ")
    wrapper.set(qn("r:id"), "rId999")
    p._p.append(wrapper)
    _embed_form(original, monkeypatch)
    target = Document()
    with pytest.raises(ValueError, match="含外部部件"):
        draft._block(target, {"type": "issued_form", "source_id": "issued-form"}, None)
    assert target.paragraphs == []


def _render_nanchang_opening(output, monkeypatch, *, following_page=False):
    import knowledge

    source = os.environ.get("COMPANY_BID_NANCHANG_FORM_FIXTURE")
    if not source:
        pytest.skip("set COMPANY_BID_NANCHANG_FORM_FIXTURE to the frozen embedded DOCX")
    raw = Path(source).read_bytes()
    original = Document(BytesIO(raw))
    assert sum("AUTOTEXT" in code for code in draft._field_instructions(original.element.body)) == 5
    monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda _source_id: raw)
    chapters = [
        ("cover", [{"type": "title", "text": "南昌内嵌开标一览表离线验收"}]),
        ("toc", [{"type": "toc"}]),
        ("opening", [{"type": "heading", "text": "开标一览表"},
                     {"type": "issued_form", "source_id": "frozen-test-source"}]),
    ]
    if following_page:
        chapters.append(("after", [{"type": "p", "text": "续接主稿页面"}]))
    draft._render("bid", chapters, output, "南昌开标一览表", names=draft.SEMI_FINISHED_NAMES)
    assert Path(source).read_bytes() == raw
    return original, sha256(raw).hexdigest()


def test_nanchang_issued_form_keeps_original_opening_tables(tmp_path, monkeypatch):
    output = tmp_path / "source.docx"
    original, _ = _render_nanchang_opening(output, monkeypatch, following_page=True)
    assembled = Document(output)
    assert len(assembled.sections) == 3
    leading, form, trailing = assembled.sections
    assert draft._geometry_values(form) == draft._geometry_values(original.sections[0])
    assert draft._geometry_values(leading)[:6] == draft._geometry_values(trailing)[:6]
    assert leading.orientation == trailing.orientation == WD_ORIENT.PORTRAIT
    assert form.orientation == WD_ORIENT.LANDSCAPE
    assert _geometry_of_tables(assembled) == _geometry_of_tables(original)
    assert form._sectPr.find(draft._DOC_GRID).attrib == original.sections[0]._sectPr.find(draft._DOC_GRID).attrib
    assert dict(leading._sectPr.find(draft._DOC_GRID).attrib) == dict(trailing._sectPr.find(draft._DOC_GRID).attrib)
    assert assembled.settings.element.xpath("./w:compat/w:adjustLineHeightInTable")
    assert assembled.tables[1]._tbl.getprevious().xpath("./w:pPr/w:spacing/@w:line") == ["1"]
    assert _table_cell_text(assembled) == _table_cell_text(original)
    assert [code.strip().split()[0] for code in draft._field_instructions(assembled.element.body)] == ["TOC"]


def _physical_form_borders(pdf_path):
    import pdfplumber

    with pdfplumber.open(pdf_path) as pdf:
        landscape, = [page for page in pdf.pages if page.width > page.height]
        full_width = [line for line in landscape.lines if line["width"] > landscape.width * .6 and line["height"] < 1]
        horizontal = sorted((line["top"], line["x0"], line["x1"]) for line in full_width)
        origin = horizontal[0][0]
        last = horizontal[-1][0]
        vertical = sorted((line["x0"], line["top"] - origin, line["bottom"] - origin)
                          for line in landscape.lines if line["width"] < 1 and line["height"] > 8
                          and origin - 2 <= line["top"] <= line["bottom"] <= last + 2)
        return [(top - origin, left, right) for top, left, right in horizontal], vertical


def test_nanchang_issued_form_refreshes_with_real_unelevated_wps(tmp_path, monkeypatch):
    if os.environ.get("COMPANY_BID_TEST_REAL_WPS") != "1":
        pytest.skip("set COMPANY_BID_TEST_REAL_WPS=1 under ordinary Windows permissions to run WPS")
    assert os.name == "nt" and not preview._windows_elevated()
    baseline_dir = Path(os.environ["COMPANY_BID_NANCHANG_WPS_BASELINE"])
    baseline_pdf = baseline_dir / "pages.pdf"
    receipt = json.loads((baseline_dir / "receipt-with-field-mode.json").read_bytes())
    assert receipt["engine"] == "WPS" and receipt["field_updates"] is False
    assert sha256(baseline_pdf.read_bytes()).hexdigest() == receipt["pdf_sha256"]
    version = "a" * 64
    release = tmp_path / "releases" / version
    release.mkdir(parents=True)
    output = release / "投标文件.docx"
    original, source_hash = _render_nanchang_opening(output, monkeypatch)
    assert source_hash == receipt["source_sha256"]
    original_delivery_sha = sha256(output.read_bytes()).hexdigest()
    (release / "receipt.json").write_text(json.dumps(
        {"version": version, "files": {output.name: original_delivery_sha}}, ensure_ascii=False), encoding="utf-8")
    preview.preflight_wps()
    refreshed, certificate = preview.certify_delivery(tmp_path, version)
    assert certificate["field_errors"] == [] and certificate["toc_entry_count"] > 0
    assert sha256(output.read_bytes()).hexdigest() == certificate["source_sha256"] == original_delivery_sha
    refreshed_document = Document(refreshed)
    assert _geometry_of_tables(refreshed_document) == _geometry_of_tables(original)
    assert _table_cell_text(refreshed_document) == _table_cell_text(original)
    expected = _physical_form_borders(baseline_pdf)
    observed = _physical_form_borders(refreshed.with_name("pages.pdf"))
    assert [len(lines) for lines in expected] == [7, 5]
    for actual_lines, expected_lines in zip(observed, expected):
        assert len(actual_lines) == len(expected_lines)
        for actual, previous in zip(actual_lines, expected_lines):
            assert actual == pytest.approx(previous, abs=.35)


def write(doc,key,blocks,order=1,**extra):
    result=draft.call("draft_write",dict(doc=doc,key=key,order=order,blocks=blocks,**extra))
    return json.loads(result[0]["text"])

@pytest.fixture
def isolated_review(tmp_path, monkeypatch):
    manifest = tmp_path / "sources.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    monkeypatch.setenv("DSH_BID_OUTPUT", str(tmp_path))
    monkeypatch.setattr(draft, "_review_release", lambda *args: {"passed": True, "findings": []})
    return manifest

def test_recover_editable_package_without_overwriting_or_dangling_refs(tmp_path,isolated_review):
    text=[{"type":"p","text":"每项参考 [[page:source_a]]"}]
    assert write("bid","index",text)["revision"]==1
    assert write("bid","index",text)["revision"]==1
    with pytest.raises(ValueError,match="expected_revision"):
        write("bid","index",[{"type":"p","text":"其他"}])
    for role in ("issues","appendix"):
        write(role,"part",[{"type":"p","text":"原件待核"}])
    with pytest.raises(ValueError,match="缺书签"):
        draft.call("draft_publish",{"project_title":"测试项目"})
    write("bid","source_a",[{"type":"heading","text":"来源"},
          {"type":"table","rows":[["项目","数量"],["待核",""]]}],2)
    first=json.loads(draft.call("draft_publish",{"project_title":"测试项目"})[0]["text"])
    assert len(first["files"])==3
    saved=Document(tmp_path/"releases"/first["version"]/"投标文件.docx")
    assert len(saved.tables)==1 and saved.tables[0].cell(1,0).text=="待核"
    assert any("PAGEREF source_a" in value for value in saved.element.xpath("//w:instrText/text()"))
    assert "source_a" in [b.get(qn("w:name")) for b in saved.element.xpath("//w:bookmarkStart")]
    write("bid","index",[{"type":"p","text":"已修订"}],expected_revision=1)
    second=json.loads(draft.call("draft_publish",{"project_title":"测试项目"})[0]["text"])
    assert second["version"]!=first["version"]
    assert (tmp_path/"releases"/first["version"]/"receipt.json").is_file()


def test_review_rejection_replay_and_evidence_binding(tmp_path, isolated_review, monkeypatch):
    for role in draft.NAMES:
        write(role, "body", [{"type":"p", "text":"已有证明材料"}])
    publish = lambda: json.loads(draft.call("draft_publish", {"project_title":"项目"})[0]["text"])
    accepted = publish()
    denied = {"passed": False, "findings": [{"doc":"bid", "key":"body", "location":"p1",
                                             "issue":"签署页缺失", "action":"保留待核"}]}
    with monkeypatch.context() as context:
        context.setattr(draft, "_review_release", lambda *args: denied)
        # An existing Word receipt cannot override a blocked current verdict.
        with pytest.raises(draft.GuardrailRejected, match="签署页缺失") as rejected:
            publish()
        blocked_id = next(p.stem for p in (tmp_path/"claim-receipts").glob("*.json")
                          if not json.loads(p.read_bytes())["review"]["passed"])
        assert rejected.value.review_id == blocked_id
        detail = draft.call("draft_review_findings", {"review_id": blocked_id})
        assert json.loads(detail[0]["text"])["findings"] == denied["findings"]
        assert len(list((tmp_path/"releases").glob("*/receipt.json"))) == 1
    isolated_review.write_text('{"version": 2}', encoding="utf-8")
    second = publish()
    assert accepted["version"] != second["version"]
    assert accepted["claim_review_id"] != second["claim_review_id"]


def test_mcp_publish_event_distinguishes_review_rejection_from_assembly_error(tmp_path, isolated_review, monkeypatch):
    import server

    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    for role in draft.SEMI_FINISHED_NAMES:
        write(role, "body", [{"type": "p", "text": "正文"}])
    blocked = {"passed": False, "findings": [{"issue": "合成护栏发现"}]}
    decisions = iter([blocked, {"passed": True, "findings": []}])
    monkeypatch.setattr(draft, "_review_release", lambda *args: next(decisions))

    def fail_assembly(*args, **kwargs):
        raise ValueError("合成 Word 装配错误")

    monkeypatch.setattr(draft, "_render", fail_assembly)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "draft_publish", "arguments": {"project_title": "离线测试"}}}
    encoded = (json.dumps(call) + "\n").encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(encoded * 2)))
    output = BytesIO()
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=output))
    server.run(isolated_review, tmp_path)
    first, second = [json.loads(line) for line in (tmp_path / "tool-events.private.jsonl").read_bytes().splitlines()]
    review_id = first["publish_outcome"]["review_id"]
    assert first["publish_outcome"]["kind"] == "guardrail_rejected"
    assert len(review_id) == 64 and (tmp_path / "claim-receipts" / (review_id + ".json")).is_file()
    assert second["publish_outcome"] == {"kind": "tool_error"}
    failures = [json.loads(line)["result"]["content"][0]["text"] for line in output.getvalue().splitlines()]
    assert review_id in failures[0] and "合成 Word 装配错误" in failures[1]


def test_changed_draft_during_review_cannot_publish(tmp_path, isolated_review, monkeypatch):
    for role in draft.NAMES:
        write(role, "body", [{"type":"p", "text":"待核"}])
    def concurrent_edit(*args):
        write("issues", "body", [{"type":"p", "text":"补充原件"}], expected_revision=1)
        return {"passed": True, "findings": []}
    monkeypatch.setattr(draft, "_review_release", concurrent_edit)
    with pytest.raises(ValueError, match="草稿或来源已改变"):
        draft.call("draft_publish", {"project_title":"项目"})
    assert not list((tmp_path/"releases").glob("*/receipt.json"))


def test_targeted_edits_are_atomic_and_reject_stale_revisions(isolated_review):
    write("bid", "summary", [{"type":"p","text":"采购时限待核"},
                             {"type":"table","rows":[["岗位","状态"],["经理","待核"]]}])
    args = {"doc":"bid", "key":"summary", "expected_revision":1}
    paragraph = {"block":1,"before":"采购时限","after":"供货时限"}
    cell = {"block":2,"row":2,"column":2,"before":"待核","after":"待公司任命"}
    with pytest.raises(ValueError, match="唯一匹配"):
        draft.call("draft_edit", {**args, "edits":[paragraph, {**cell, "before":"未出现"}]})
    result = draft.call("draft_edit", {**args, "edits":[paragraph, cell]})
    assert json.loads(result[0]["text"])["revision"] == 2
    with pytest.raises(ValueError, match="版本已变化"):
        draft.call("draft_edit", {**args, "edits":[paragraph]})


@pytest.mark.parametrize("first_break, first_caption, starts_cover", [
    (False, "档案原图说明", False), (True, "档案原图说明", False),
    (True, "", False), (False, "", True),
])
def test_evidence_pagination_uses_the_caption_or_image_paragraph(tmp_path, monkeypatch, first_break, first_caption, starts_cover):
    import knowledge

    payload = BytesIO()
    with Image.new("RGB", (300, 600), "white") as image:
        image.save(payload, format="PNG")
    monkeypatch.setattr(knowledge, "evidence_image", lambda _key: (payload.getvalue(), "image/png"))
    monkeypatch.setattr(knowledge, "evidence_group", lambda _key: [{"evidence_id": f"img-{i}"} for i in range(3)])

    group = {"type": "group", "group_id": "group-a", "caption": first_caption,
             "page_break_before": first_break, "anchor": "group_start"}
    next_evidence = {"type": "evidence", "evidence_id": "img-b", "caption": "独立证据说明",
                     "page_break_before": True}
    intro = {"type": "heading", "text": "证明材料"}
    chapters = ([("cover", [{"type": "title", "text": "响应文件"}]), ("proof", [group, next_evidence])]
                if starts_cover else [("proof", [intro, group, next_evidence])])
    target = tmp_path / "evidence-pages.docx"
    draft._render("bid", chapters, target, "测试")
    doc = Document(target)

    assert not doc.element.body.xpath("./w:p/w:r/w:br[@w:type='page']")
    image_paragraphs = [p for p in doc.paragraphs if p._p.xpath("./w:r/w:drawing")]
    assert len(image_paragraphs) == 4
    assert [round(shape.height.cm, 3) for shape in doc.inline_shapes] == [
        20.5 if first_break or starts_cover else 18.5, 20.5, 20.5, 20.5,
    ]
    assert image_paragraphs[0]._p.xpath("./w:bookmarkStart[@w:name='group_start']")
    assert all(p.paragraph_format.page_break_before is True for p in image_paragraphs[1:3])
    assert image_paragraphs[3].paragraph_format.page_break_before is None
    [last_caption] = [p for p in doc.paragraphs if p.text == "独立证据说明"]
    assert last_caption.paragraph_format.page_break_before and last_caption.paragraph_format.keep_with_next
    if first_caption:
        [label] = [p for p in doc.paragraphs if p.text == first_caption]
        assert label.paragraph_format.keep_with_next is True
        assert bool(label.paragraph_format.page_break_before) == first_break
        assert image_paragraphs[0].paragraph_format.page_break_before is None
    else:
        assert bool(image_paragraphs[0].paragraph_format.page_break_before) == (first_break or starts_cover)


@pytest.mark.parametrize("note, force_break, in_landscape", [
    ("以上数量为暂定数量，以双方确认的实际数量为准（原件物理 P40）。", False, True),
    ("释" * 260, False, True), ("释" * 261, False, False),
    ("协商依据见原件", True, False), ("正文跳转 [[page:start]]", False, False),
])
def test_table_following_note_stays_in_landscape_only_when_short_and_adjacent(tmp_path, note, force_break, in_landscape):
    columns = ["项目", "单位", "数量", "单价", "总价", "工作内容", "备注"]
    blocks = [
        {"type": "p", "text": "纵向章节", "anchor": "start"},
        {"type": "heading", "text": "横向表标题"},
        {"type": "p", "text": "前置说明"},
        {"type": "table", "rows": [columns, ["一", "项", "1", "", "", "说明", ""]], "landscape": True},
        {"type": "p", "text": note, "page_break_before": force_break},
        {"type": "heading", "text": "后续纵向章节"},
    ]
    target = tmp_path / "landscape-note.docx"
    draft._render("bid", [("body", blocks)], target, "测试")
    doc = Document(target)
    assert [section.orientation for section in doc.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]
    body = list(doc.element.body)
    first_boundary, second_boundary = [i for i, element in enumerate(body) if element.xpath("./w:pPr/w:sectPr")]
    assert first_boundary < body.index(doc.tables[0]._tbl) < second_boundary
    note_para = next(p for p in doc.paragraphs if p.text.startswith(note.split("[[")[0]))
    assert (body.index(note_para._p) < second_boundary) is in_landscape
    assert bool(note_para.paragraph_format.keep_together) is in_landscape
    assert note_para.paragraph_format.keep_with_next is not True
    paragraph = doc.tables[0].cell(1, 0).paragraphs[0]
    assert paragraph.paragraph_format.line_spacing == 1.0
    assert paragraph.runs[0].font.size.pt == 9
    assert doc.tables[0].rows[-1].height_rule is None


@pytest.mark.parametrize("rows", [[['', '']], [['', ''], ['', '']]])
def test_editable_id_paste_grid_has_a_minimum_height_and_no_forced_header(tmp_path, rows):
    block = {"type": "table", "rows": rows, "header_rows": 0, "min_row_height_cm": 3.5}
    draft._check_block(block)
    [tool] = [tool for tool in draft.tool_specs() if tool["name"] == "draft_write"]
    setting = tool["inputSchema"]["properties"]["blocks"]["items"]["properties"]["min_row_height_cm"]
    assert setting["type"] == "number" and (setting["minimum"], setting["maximum"]) == (0.3, 6)
    document = Document()
    draft._table(document, block, draft.DocumentStyle())
    path = tmp_path / "identification.docx"
    document.save(path)
    [table] = Document(path).tables
    assert [[cell.text for cell in row.cells] for row in table.rows] == rows
    assert all(row.height_rule == WD_ROW_HEIGHT_RULE.AT_LEAST and round(row.height.cm, 2) == 3.5 for row in table.rows)
    assert not table._tbl.xpath("./w:tr/w:trPr/w:tblHeader")
    assert len(table._tbl.xpath("./w:tblPr/w:tblBorders/*")) == 6


@pytest.mark.parametrize("kind,value", [("table", 0.2), ("table", 6.1), ("table", True), ("table", "4"),
                                        ("table", float("nan")), ("p", 3), ("source_table", 6.1)])
def test_minimum_row_height_rejects_unsupported_values(kind, value):
    block = {"type": kind, "min_row_height_cm": value, "rows": [[""]], "text": "说明", "page": 1, "table": 1}
    with pytest.raises(ValueError, match="min_row_height_cm"):
        draft._check_block(block)


@pytest.mark.parametrize("override,expected", [(None, [5.6, 2.3]), (3.5, [3.5, 3.5])])
def test_source_table_inherits_physical_row_heights(tmp_path, monkeypatch, override, expected):
    import knowledge

    grid = {"rows": [["", ""], ["签章", ""]], "widths": [160, 160], "merges": [],
            "row_heights_cm": [5.6, 2.3]}
    monkeypatch.setattr(knowledge, "tender_table", lambda page, table: grid)
    block = {"type": "source_table", "page": 1, "table": 1, "header_rows": 0}
    if override is not None:
        block["min_row_height_cm"] = override
    draft._check_block(block)
    path = tmp_path / "source-table.docx"
    draft._render("bid", [("form", [block])], path, "证件证明")
    [table] = Document(path).tables
    assert [row.height_rule for row in table.rows] == [WD_ROW_HEIGHT_RULE.AT_LEAST] * 2
    assert [round(row.height.cm, 2) for row in table.rows] == expected
    assert not table._tbl.xpath(".//w:tblHeader")


def test_internal_links_and_priority_markup_in_body_and_cells(tmp_path):
    text = "查看 [[link:target|项目证明]]（第 [[page:target]] 页）【待办-P2：核签】。"
    path = tmp_path / "linked.docx"
    target = {"type": "heading", "text": "指定原件", "anchor": "target"}
    draft._render("bid", [("cover", [{"type": "p", "text": "响应文件"}]),
                          ("index", [{"type": "p", "text": text}, {"type": "table", "rows": [["字段", text]]}]),
                          ("proof", [target])], path, "案例")
    document = Document(path)
    paragraph = next(p for p in document.paragraphs if p.text.startswith("查看"))
    cell = document.tables[0].cell(0, 1).paragraphs[0]
    for p in (paragraph, cell):
        [link] = p.hyperlinks
        assert link.fragment == "target" and link.text == "项目证明"
        assert link.runs[0].underline and link.runs[0].font.color.rgb == RGBColor(0x05, 0x63, 0xC1)
        assert list(draft._field_instructions(p._p)) == [" PAGEREF target \\h "]
        marker = next(run for run in p.runs if run.text == "【待办-P2：核签】")
        assert marker.bold and marker.font.highlight_color == WD_COLOR_INDEX.YELLOW
        assert marker.font.color.rgb == RGBColor(0xC0, 0x00, 0x00)
        assert p.runs[0].font.highlight_color is None
    with pytest.raises(ValueError, match="本件缺书签 missing"):
        draft._render("bid", [("index", [{"type": "p", "text": "[[link:missing|无此凭证]]"}])], path, "案例")


def test_word_refresh_state_requires_a_real_toc_and_clean_fields(tmp_path):
    document = Document()
    document.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    draft._field(document.add_paragraph(), 'TOC \\o "1-3"', placeholder="更新目录")
    document.add_paragraph("线下改稿后请在 Word/WPS 中按 F9 更新目录和更新页码。")
    path = tmp_path / "toc.docx"
    document.save(path)
    assert preview._refresh_state(path) == {"toc_entry_count": 0, "docx_field_placeholders": True}
    toc = document.paragraphs[0]
    toc.runs[-2].text = "第一项\t3"
    toc.style = "TOC 1"
    document.save(path)
    assert preview._refresh_state(path) == {"toc_entry_count": 1, "docx_field_placeholders": False}
    page = SimpleNamespace(extract_text=lambda: "线下改稿后请在 Word/WPS 中按 F9 更新目录和更新页码。")
    assert preview._scan_field_errors([page]) == []


def test_nested_refs_inside_priority_todo_render_real_fields_without_raw_syntax(tmp_path):
    text = "【待办-P1：核对缺页（见 [[link:target|第7章]] 第 [[page:target]] 页）】"
    path = tmp_path / "nested-todo.docx"
    draft._render("bid", [("index", [{"type": "p", "text": text}]),
                          ("proof", [{"type": "heading", "text": "证明材料", "anchor": "target"}])], path, "案例")
    document = Document(path)
    paragraph = document.paragraphs[0]
    assert "[[page:" not in paragraph.text and "[[link:" not in paragraph.text
    [link] = paragraph.hyperlinks
    assert link.fragment == "target" and link.text == "第7章"
    assert link.runs[0].bold and link.runs[0].font.highlight_color == WD_COLOR_INDEX.YELLOW
    assert list(draft._field_instructions(paragraph._p)) == [" PAGEREF target \\h "]
    styled_runs = [r for r in paragraph.runs if r.text and r.font.highlight_color == WD_COLOR_INDEX.YELLOW]
    assert any("【待办-P1：核对缺页" in r.text and r.font.color.rgb == RGBColor(0xC0, 0x00, 0x00) for r in styled_runs)
    assert any(r.text == "更新页码" and r.font.color.rgb == RGBColor(0xC0, 0x00, 0x00) for r in styled_runs)


def test_certify_delivery_rejects_unexpanded_or_unreliable_results(tmp_path, monkeypatch):
    version = "a" * 64
    proof = tmp_path / "releases" / version / "wps" / "bid"
    monkeypatch.setattr(preview, "wps_registration_reason", lambda: "wps_unavailable")
    with pytest.raises(preview.WpsUnavailable):
        preview.certify_delivery(tmp_path, version)
    proof.mkdir(parents=True)
    monkeypatch.setattr(preview, "ensure", lambda root, version, role: proof)
    info = {"source_sha256": "original", "refreshed_sha256": "refresh", "pdf_sha256": "pdf",
            "refresh_order": "toc-repaginate-fields-repaginate", "field_errors": [],
            "docx_field_placeholders": False, "toc_entry_count": 3}
    receipt = proof / "receipt.json"
    for invalid, reason in (
        ({"toc_entry_count": 0}, "toc_not_expanded"),
        ({"field_errors": [{"page": 3}]}, "field_errors_remaining"),
        ({"docx_field_placeholders": True}, "field_errors_remaining"),
        ({"refresh_order": "fields-first"}, "wps_receipt_invalid"),
    ):
        receipt.write_text(json.dumps(info | invalid), encoding="utf-8")
        with pytest.raises(preview.PreviewError) as caught:
            preview.certify_delivery(tmp_path, version)
        assert caught.value.refresh_error_reason == reason
    receipt.write_text(json.dumps(info), encoding="utf-8")
    path, metadata = preview.certify_delivery(tmp_path, version)
    assert path == proof / "refreshed.docx"
    assert metadata == {"status": "refreshed", "source_sha256": "original", "refreshed_sha256": "refresh",
                        "pdf_sha256": "pdf", "toc_entry_count": 3, "field_errors": []}
