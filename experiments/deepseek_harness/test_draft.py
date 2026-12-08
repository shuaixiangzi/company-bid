import json
import os
import re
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
from docx.text.run import Run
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
            tree(child) for child in node if child.tag not in {qn("w:tblStyle"), qn("w:cantSplit")}
        ]

    return [[item for node in table._tbl.iter() if node.tag in tags and
             (item := tree(node)) != (qn("w:trPr"), [], [])] for table in doc.tables]


def _table_cell_text(doc):
    return [[["".join(cell.xpath(".//w:t/text()")) for cell in row.tc_lst] for row in table._tbl.tr_lst]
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
    assert len(target.tables[0]._tbl.xpath("./w:tr/w:trPr/w:cantSplit")) == 2


def test_issued_form_replaces_placeholder_caches_and_only_accepts_existing_slots(monkeypatch):
    form = Document()
    table = form.add_table(rows=1, cols=1)
    p = table.cell(0, 0).paragraphs[0]
    # Most producers use a separate run for each control, but mixed runs
    # are legal and must keep the prefix and suffix around the new value.
    run = p.add_run("项目前缀")._r
    for kind, content in (("begin", None), (None, " AUTO"), (None, "TEXT input1 "),
                          ("separate", None), (None, "input"), (None, "1"), ("end", None), (None, "后缀")):
        tag = "w:fldChar" if kind else "w:instrText" if content.startswith((" AUTO", "TEXT")) else "w:t"
        node = OxmlElement(tag)
        if kind:
            node.set(qn("w:fldCharType"), kind)
        else:
            node.text = content
        run.append(node)
    for code, value in ((r'DOCPROPERTY "Project Name" \* MERGEFORMAT', "Project Name"),
                        ("MERGEFIELD unsigned", "  "), ("AUTOTEXT actual", "原件既有值"), ("MERGEFIELD empty", None)):
        simple = OxmlElement("w:fldSimple")
        simple.set(qn("w:instr"), code)
        if value is not None:
            simple.append(p.add_run(value)._r)
        p._p.append(simple)
    data = _embed_form(form, monkeypatch)
    block = {"type": "issued_form", "source_id": "input-form",
             "replacements": {"1": "已核项目编号", "PROJECT NAME": "已核项目名称"}}
    target = Document()
    draft._block(target, block, None)
    expected = "项目前缀已核项目编号后缀已核项目名称【待办-P2：核填原表字段】原件既有值【待办-P2：核填原表字段】"
    assert target.tables[0].cell(0, 0).text == expected
    assert draft.rendered_form_paragraph_texts(block, docx_bytes=data) == [expected]
    assert not list(draft._field_instructions(target.element.body))
    markers = [run for run in target.tables[0].cell(0, 0).paragraphs[0].runs if "【待办-P" in run.text]
    assert len(markers) == 2
    assert all(run.bold and run.font.color.rgb == RGBColor.from_string("C00000")
               and run.font.highlight_color == WD_COLOR_INDEX.YELLOW for run in markers)
    with pytest.raises(ValueError, match="不存在的待办域"):
        draft._block(Document(), {**block, "replacements": {"actual": "不能覆盖原件显示值"}}, None)
    with pytest.raises(ValueError, match="同时指定了域名和序号"):
        draft._block(Document(), {**block, "replacements": {"1": "事实一", "input1": "事实二"}}, None)


def test_generated_wide_table_gives_last_comment_column_room_and_disallows_long_row_splitting(tmp_path):
    output = tmp_path / "wide.docx"
    rows = [["序号", "年份", "类别", "业主单位", "项目名称", "金额", "页码", "验收证明及证据缺项说明"],
            ["1", "2026", "检测", "示例单位", "过程检测", "", "4", "长段原件核对说明" * 35]]
    draft._render("bid", [("results", [{"type": "table", "rows": rows}])], output, "验收测试")
    table = Document(output).tables[0]
    assert table.columns[-1].width > table.columns[2].width * 2
    assert table.columns[-1].width > table.columns[0].width * 3
    assert len(table._tbl.xpath("./w:tr/w:trPr/w:cantSplit")) == len(rows)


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


def _render_opening(output, monkeypatch, fixture, *, following_page=False):
    import knowledge

    source = os.environ.get(fixture)
    if not source:
        pytest.skip(f"set {fixture} to the frozen embedded DOCX")
    raw = Path(source).read_bytes()
    original = Document(BytesIO(raw))
    assert sum("AUTOTEXT" in code for code in draft._field_instructions(original.element.body)) == 5
    monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda _source_id: raw)
    chapters = [
        ("cover", [{"type": "title", "text": "内嵌开标一览表离线验收"}]),
        ("toc", [{"type": "toc"}]),
        ("opening", [{"type": "heading", "text": "开标一览表"},
                     {"type": "issued_form", "source_id": "frozen-test-source"}]),
    ]
    if following_page:
        chapters.append(("after", [{"type": "p", "text": "续接主稿页面"}]))
    draft._render("bid", chapters, output, "开标一览表", names=draft.SEMI_FINISHED_NAMES)
    assert Path(source).read_bytes() == raw
    return original, sha256(raw).hexdigest()


def _assert_opening_placeholders(original, assembled):
    key = re.compile(r"(?<![A-Za-z0-9_])input[0-9]+(?![A-Za-z0-9_])", re.IGNORECASE)
    marker = "【待办-P2：核填原表字段】"
    expected = [[[key.sub(marker, cell) for cell in row] for row in table] for table in _table_cell_text(original)]
    if expected != _table_cell_text(assembled):
        pytest.fail("the opening table must preserve original text and replace only raw template keys")
    raw_text = "\n".join(draft._rendered_paragraphs(assembled.element.body))
    assert len(key.findall(raw_text)) == 0
    assert raw_text.count("【待办-P") == 5
    runs = [Run(run, None) for run in assembled.element.body.xpath(".//w:r[w:t]")]
    marks = [run for run in runs if marker in run.text]
    assert len(marks) == 5
    assert all(run.bold and run.font.color.rgb == RGBColor.from_string("C00000")
               and run.font.highlight_color == WD_COLOR_INDEX.YELLOW for run in marks)


@pytest.mark.parametrize("fixture", ["COMPANY_BID_NANCHANG_FORM_FIXTURE", "COMPANY_BID_INSPECTION_FORM_FIXTURE"])
def test_issued_form_keeps_original_opening_tables(tmp_path, monkeypatch, fixture):
    output = tmp_path / "source.docx"
    original, _ = _render_opening(output, monkeypatch, fixture, following_page=True)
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
    assert len(assembled.element.body.xpath(".//w:tr/w:trPr/w:cantSplit")) == sum(len(table.rows) for table in original.tables)
    _assert_opening_placeholders(original, assembled)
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


@pytest.mark.parametrize("fixture", ["COMPANY_BID_NANCHANG_FORM_FIXTURE", "COMPANY_BID_INSPECTION_FORM_FIXTURE"])
def test_issued_form_refreshes_with_real_unelevated_wps(tmp_path, monkeypatch, fixture):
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
    original, source_hash = _render_opening(output, monkeypatch, fixture)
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
    _assert_opening_placeholders(original, refreshed_document)
    assert len(refreshed_document.element.body.xpath(".//w:tr/w:trPr/w:cantSplit")) == sum(len(table.rows) for table in original.tables)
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
    assert len(table._tbl.xpath("./w:tr/w:trPr/w:cantSplit")) == len(rows)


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
    assert len(table._tbl.xpath("./w:tr/w:trPr/w:cantSplit")) == 2


def test_compact_fixed_table_keeps_intro_and_rows_together_without_changing_its_grid(tmp_path, monkeypatch):
    original = Document()
    table = original.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "项目"
    table.cell(1, 0).text = "日期"
    cache = OxmlElement("w:fldSimple")
    cache.set(qn("w:instr"), " MERGEFIELD Project ")
    table.cell(0, 1).paragraphs[0]._p.append(cache)
    raw = _embed_form(original, monkeypatch)
    native = {"body_index": 0, "fillable_slots": [{"row": 0, "column": 1}]}
    monkeypatch.setattr(draft, "_docx_table_block", lambda source_id, block: native)
    block = {"type": "source_table", "source_id": "word-form", "block": 1, "fills": [[0, 1, "已核项目"]]}
    output = tmp_path / "form.docx"
    draft._render("bid", [("form", [{"type": "heading", "text": "固定表"}, {"type": "p", "text": "原表说明"}, block])],
                  output, "响应文件")
    saved = Document(output)
    assert _geometry_of_tables(saved) == _geometry_of_tables(original)
    assert [p.paragraph_format.keep_with_next for p in saved.paragraphs] == [True, True]
    [table] = saved.tables
    assert len(table._tbl.xpath("./w:tr/w:trPr/w:cantSplit")) == 2
    assert [row.cells[0].paragraphs[0].paragraph_format.keep_with_next for row in table.rows] == [True, None]
    assert draft.rendered_form_paragraph_texts(block, docx_bytes=raw, native=native) == ["项目", "已核项目", "日期", ""]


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


def test_plain_lxml_body_and_simple_field_elements_do_not_raise_xpath_error(tmp_path, monkeypatch):
    # w:bookmarkEnd, w:sdt, and w:fldSimple are plain lxml._Element (not python-docx BaseOxmlElement),
    # so calling .xpath() with w:/r: prefixes without namespaces raises XPathEvalError.
    original = Document()
    table = original.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "字段"
    body = original.element.body
    sect_pr = body.find(qn("w:sectPr"))
    bookmark_end = OxmlElement("w:bookmarkEnd")
    bookmark_end.set(qn("w:id"), "0")
    sdt = OxmlElement("w:sdt")
    sdt_content = OxmlElement("w:sdtContent")
    sdt.append(sdt_content)
    sect_pr.addprevious(bookmark_end)
    sect_pr.addprevious(sdt)

    _embed_form(original, monkeypatch)
    native = {"body_index": 0, "fillable_slots": [{"row": 0, "column": 1}]}
    monkeypatch.setattr(draft, "_docx_table_block", lambda source_id, block: native)
    out = tmp_path / "plain-xml-source.docx"
    draft._render(
        "bid",
        [("form", [
            {"type": "source_table", "source_id": "word-form", "block": 1, "fills": [[0, 1, "已核"]]},
            {"type": "issued_form", "source_id": "word-form"},
        ])],
        out,
        "测试",
    )
    assert len(Document(out).tables) == 2

    # External relationship inside a plain lxml w:sdt child must still be rejected cleanly (not XPathEvalError).
    rel_node = OxmlElement("w:hyperlink")
    rel_node.set(qn("r:id"), "rId9")
    sdt_content.append(rel_node)
    with pytest.raises(ValueError, match="外部部件"):
        draft._prepared_issued_form({"type": "issued_form", "source_id": "word-form"}, original)

    # w:fldSimple inside preview._refresh_state must read cached text without XPathEvalError.
    doc = Document()
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), " PAGE ")
    run = OxmlElement("w:r")
    txt = OxmlElement("w:t")
    txt.text = "更新页码"
    run.append(txt)
    fld.append(run)
    doc.add_paragraph()._p.append(fld)
    fld_path = tmp_path / "simple-field.docx"
    doc.save(fld_path)
    assert preview._refresh_state(fld_path) == {"toc_entry_count": 0, "docx_field_placeholders": True}


def test_auto_group_banner_rows_merge_without_touching_blank_forms(tmp_path):
    block = {
        "type": "table",
        "rows": [
            ["序号", "评审项目", "评审标准", "分值"],
            ["（一）价格部分（原件第25页）", "", "", ""],
            ["1", "总报价", "依报价公式", "30"],
            ["（二）商务部分（原件第25—26页）", "", "", ""],
            ["1", "企业业绩", "至少1项", "12"],
            ["合计", "", "", ""],
        ],
    }
    blank_form = {
        "type": "table",
        "rows": [
            ["序号", "名称", "说明"],
            ["资质类别一", "", ""],
            ["资质类别二", "", ""],
        ],
    }
    out = tmp_path / "banners.docx"
    draft._render("bid", [("idx", [block, blank_form])], out, "测试")
    tbl, untouched = Document(out).tables
    for banner_row in (1, 3):
        tc = tbl.rows[banner_row].cells[0]._tc
        assert tc.xpath("./w:tcPr/w:gridSpan/@w:val") == ["4"]
        assert len(tbl.rows[banner_row].cells[0].paragraphs) == 1
        p = tbl.rows[banner_row].cells[0].paragraphs[0]
        assert p.paragraph_format.keep_with_next is True
        assert all(run.bold for run in p.runs if run.text)
    assert tbl.rows[5].cells[0]._tc.xpath("./w:tcPr/w:gridSpan/@w:val") == []
    assert untouched.rows[1].cells[0]._tc.xpath("./w:tcPr/w:gridSpan/@w:val") == []

    # Explicit horizontal merge drops repeated placeholder text inside covered cells (no stacked lines).
    explicit_dup = {
        "type": "table",
        "rows": [
            ["序号", "评审项目", "评审标准", "标准分", "对应正文"],
            ["商务部分详细评分表（商务评审合计20分）", "商务部分", "商务部分", "商务部分", "商务部分"],
            ["技术部分", "技术部分", "技术部分", "技术部分", "技术部分"],
            ["1", "企业业绩", "至少1项", "12", "见第8章"],
        ],
        "merges": [[1, 0, 1, 4], [2, 0, 2, 4]],
    }
    out_dup = tmp_path / "explicit-dup.docx"
    draft._render("bid", [("idx", [explicit_dup])], out_dup, "测试")
    dtbl = Document(out_dup).tables[0]
    assert [p.text for p in dtbl.rows[1].cells[0].paragraphs] == ["商务部分详细评分表（商务评审合计20分）"]
    assert [p.text for p in dtbl.rows[2].cells[0].paragraphs] == ["技术部分"]
    assert dtbl.rows[1].cells[0].paragraphs[0].paragraph_format.keep_with_next is True
    assert all(r.bold for r in dtbl.rows[1].cells[0].paragraphs[0].runs if r.text)


def test_top_level_bid_chapters_review_index_and_post_evidence_headings_break_cleanly(tmp_path, monkeypatch):
    import knowledge

    payload = BytesIO()
    with Image.new("RGB", (300, 500), "white") as img:
        img.save(payload, format="PNG")
    monkeypatch.setattr(knowledge, "evidence_image", lambda _k: (payload.getvalue(), "image/png"))

    chapters = [
        ("cover", [{"type": "title", "text": "响应文件"}]),
        ("toc", [{"type": "heading", "text": "目　录"}, {"type": "toc"}]),
        ("review_index", [{"type": "heading", "text": "评审索引"}, {"type": "p", "text": "表尾说明"}]),
        ("ch1", [{"type": "heading", "level": 1, "text": "第1章　授权书"}, {"type": "p", "text": "正文"}]),
        ("ch2", [{"type": "heading", "level": 1, "text": "第2章　资格审查"},
                 {"type": "evidence", "evidence_id": "img-1", "caption": "图1 执照"},
                 {"type": "heading", "level": 2, "text": "2.2　业绩材料"},
                 {"type": "p", "text": "业绩说明"},
                 {"type": "heading", "level": 2, "text": "2.3　财务材料"}]),
        ("ch2_cont", [{"type": "heading", "level": 2, "text": "2.4　信誉材料"}]),
    ]
    out = tmp_path / "chapters.docx"
    draft._render("bid", chapters, out, "测试")
    by_text = {p.text: p for p in Document(out).paragraphs if p.text}
    assert by_text["评审索引"].paragraph_format.page_break_before is True
    assert by_text["第1章　授权书"].paragraph_format.page_break_before is True
    assert by_text["第2章　资格审查"].paragraph_format.page_break_before is True
    assert by_text["2.2　业绩材料"].paragraph_format.page_break_before is True
    assert by_text["2.3　财务材料"].paragraph_format.page_break_before is None
    assert by_text["2.4　信誉材料"].paragraph_format.page_break_before is None

    issues_out = tmp_path / "issues.docx"
    draft._render("issues", [
        ("p0", [{"type": "heading", "level": 1, "text": "P0 项"}, {"type": "p", "text": "a"}]),
        ("p1", [{"type": "heading", "level": 1, "text": "P1 项"}, {"type": "p", "text": "b"}]),
    ], issues_out, "测试")
    issues_by_text = {p.text: p for p in Document(issues_out).paragraphs if p.text}
    assert issues_by_text["P1 项"].paragraph_format.page_break_before is None


def test_portrait_source_table_keeps_whole_chapter_in_one_a4_section_and_drops_letter(tmp_path, monkeypatch):
    from docx.shared import Cm

    # Source DOCX uses US Letter paper (21.59x27.94cm) with two tables: wide (16.4cm) and narrow (15.0cm).
    original = Document()
    sec = original.sections[0]
    sec.page_width, sec.page_height = Cm(21.59), Cm(27.94)
    sec.left_margin = sec.right_margin = Cm(3.17)
    wide_tbl = original.add_table(rows=1, cols=2)
    for col in wide_tbl._tbl.find(qn("w:tblGrid")).findall(qn("w:gridCol")):
        col.set(qn("w:w"), str(int(8.2 * 567)))
    wide_tbl.cell(0, 0).text = "宽表"
    narrow_tbl = original.add_table(rows=1, cols=2)
    for col in narrow_tbl._tbl.find(qn("w:tblGrid")).findall(qn("w:gridCol")):
        col.set(qn("w:w"), str(int(7.5 * 567)))
    narrow_tbl.cell(0, 0).text = "窄表"

    land = Document()
    lsec = land.sections[0]
    lsec.orientation = WD_ORIENT.LANDSCAPE
    lsec.page_width, lsec.page_height = Cm(29.7), Cm(21.0)
    land.add_paragraph("开标一览表")
    land_buf = BytesIO()
    land.save(land_buf)
    orig_buf = BytesIO()
    original.save(orig_buf)
    import knowledge
    monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda sid: orig_buf.getvalue() if sid == "main" else land_buf.getvalue())
    monkeypatch.setattr(draft, "_docx_table_block", lambda sid, blk: {
        "body_index": 0 if blk == 1 else 1,
        "fillable_slots": [{"row": 0, "column": 1}],
    })

    out = tmp_path / "a4-chapter.docx"
    draft._render("bid", [
        ("intro", [{"type": "heading", "text": "评审索引"}, {"type": "p", "text": "索引"}]),
        ("ch_wide", [
            {"type": "heading", "text": "第1章　授权书"},
            {"type": "p", "text": "委托正文第一段"},
            {"type": "p", "text": "委托正文第二段"},
            {"type": "source_table", "source_id": "main", "block": 1, "fills": [[0, 1, "已核"]]},
            {"type": "p", "text": "响应人：公司（盖章）"},
            {"type": "p", "text": "注：落款必须紧跟表尾，不可拆到下一页。"},
        ]),
        ("ch_narrow", [
            {"type": "heading", "text": "第2章　报价表"},
            {"type": "source_table", "source_id": "main", "block": 2, "fills": [[0, 1, "100"]]},
            {"type": "p", "text": "注：报价有效。"},
        ]),
        ("ch_land", [
            {"type": "heading", "text": "第3章　开标一览表"},
            {"type": "issued_form", "source_id": "land"},
            {"type": "p", "text": "【待办-P1：核对金额】"},
            {"type": "p", "text": "【待办-P2：电子签章】"},
        ]),
    ], out, "测试")
    doc = Document(out)
    # Only 4 sections total: default A4 (intro) -> wide A4 2.0cm (all of ch_wide) -> default A4 (ch_narrow) -> landscape A4 (all of ch_land incl. trailing todos).
    assert len(doc.sections) == 4
    assert [round(s.page_width.cm, 1) for s in doc.sections] == [21.0, 21.0, 21.0, 29.7]
    assert [round(s.page_height.cm, 1) for s in doc.sections] == [29.7, 29.7, 29.7, 21.0]
    assert round(doc.sections[1].left_margin.cm, 1) == 2.0
    assert round(doc.sections[2].left_margin.cm, 1) == 2.5
    body = list(doc.element.body)
    breaks = [i for i, el in enumerate(body) if el.find(draft._P_SECT_PR) is not None]
    by_text = {p.text: p for p in doc.paragraphs if p.text}
    assert breaks[0] < body.index(by_text["第1章　授权书"]._p) < body.index(doc.tables[0]._tbl) < body.index(by_text["注：落款必须紧跟表尾，不可拆到下一页。"]._p) < breaks[1]
    assert body.index(by_text["【待办-P2：电子签章】"]._p) > breaks[2]
    assert by_text["响应人：公司（盖章）"].paragraph_format.keep_with_next is not True


def test_word_image_compression_shrinks_large_scans_and_keeps_small_images():
    import random

    # Noisy oversized RGBA scan (2400x1600) shrinks dramatically to <=1800px RGB JPEG over white.
    rng = random.Random(42)
    raw_pixels = bytes(rng.getrandbits(8) for _ in range(1200 * 800 * 3))
    noisy = Image.frombytes("RGB", (1200, 800), raw_pixels).resize((2400, 1600)).convert("RGBA")
    big_buf = BytesIO()
    noisy.save(big_buf, format="PNG")
    big_bytes = big_buf.getvalue()
    out_bytes, w, h = draft._prepare_word_image(big_bytes)
    assert max(w, h) == 1800 and round(w / h, 2) == 1.5
    assert len(out_bytes) < len(big_bytes) * 0.5
    with Image.open(BytesIO(out_bytes)) as result:
        assert result.format == "JPEG" and result.mode == "RGB"

    # Grayscale scan stays single-channel "L".
    gray = Image.frombytes("L", (1000, 1400), bytes(rng.getrandbits(8) for _ in range(1000 * 1400)))
    gray_buf = BytesIO()
    gray.save(gray_buf, format="PNG")
    g_out, gw, gh = draft._prepare_word_image(gray_buf.getvalue())
    assert (gw, gh) == (1000, 1400) and len(g_out) < len(gray_buf.getvalue())
    with Image.open(BytesIO(g_out)) as g_res:
        assert g_res.format == "JPEG" and g_res.mode == "L"

    # Small flat PNG stays untouched.
    tiny = Image.new("RGB", (300, 400), "white")
    tiny_buf = BytesIO()
    tiny.save(tiny_buf, format="PNG")
    t_raw = tiny_buf.getvalue()
    t_out, tw, th = draft._prepare_word_image(t_raw)
    assert t_out == t_raw and (tw, th) == (300, 400)


def test_same_chapter_key_anchor_dedup_review_index_toc_and_orphan_heading(tmp_path):
    chapters = [
        ("cover", [{"type": "title", "text": "响应文件"}]),
        ("toc", [{"type": "heading", "text": "目录"}, {"type": "toc"}]),
        ("index", [{"type": "title", "text": "评审索引"}, {"type": "p", "text": "详见 [[link:ch6|第六章]] 与 [[link:ch7_proof|业绩证明]]"}]),
        ("ch6", [
            {"type": "heading", "level": 1, "text": "六、施工方案"},
            {"type": "heading", "level": 2, "text": "6.0 技术响应概述", "anchor": "ch6"},
            {"type": "p", "text": "正文"},
        ]),
        ("ch7_perf", [
            {"type": "heading", "level": 1, "text": "七、业绩文件"},
            {"type": "p", "text": "业绩汇总表说明"},
            {"type": "heading", "level": 2, "text": "7.3 业绩证明材料（按序号严格递增、同项目连续排放）", "anchor": "ch7_proof"},
        ]),
        ("ch7_perf_mount", [
            {"type": "heading", "level": 2, "text": "7.3 业绩证明材料（按序号递增、同项目连续排放）"},
            {"type": "p", "text": "序号1 合同扫描件"},
        ]),
    ]
    out = tmp_path / "phase1-render.docx"
    draft._render("bid", chapters, out, "测试")
    doc = Document(out)
    by_text = [p.text for p in doc.paragraphs if p.text]
    assert sum("7.3 业绩证明材料" in t for t in by_text) == 1
    assert "7.3 业绩证明材料（按序号递增、同项目连续排放）" in by_text
    idx_para = next(p for p in doc.paragraphs if p.text == "评审索引")
    assert idx_para.style.name == "Heading 1"
    bm_names = doc.element.body.xpath(".//w:bookmarkStart/@w:name")
    assert bm_names.count("ch6") == 1
    assert "ch7_proof" in bm_names

    # Cross-chapter duplicate anchor must still fail loudly.
    dup_out = tmp_path / "cross-dup.docx"
    with pytest.raises(ValueError, match="书签重名 shared"):
        draft._render("bid", [
            ("c1", [{"type": "heading", "text": "一", "anchor": "shared"}]),
            ("c2", [{"type": "heading", "text": "二", "anchor": "shared"}]),
        ], dup_out, "测试")


def test_degraded_issues_chapter_sanitizes_ref_examples_and_avoids_key_collision(tmp_path):
    tiers = {
        "soft_high_risk": [
            {
                "rule": "missing_official_form",
                "key": "ch5",
                "location": "tender:page:18",
                "issue": "原表未回填，示例 [[page:anchor]]",
                "action": "请用 [[link:anchor|子节名]] 与 [[page:anchor]] 对照核验",
            }
        ],
        "soft_warning": [
            {
                "rule": "missing_evaluation_index_table",
                "key": "toc",
                "location": "tender:page:36",
                "issue": "招标原件物理页 36、37的详细评审项目缺少有效的本稿导航：业绩要求。",
                "action": "逐项用 [[link:anchor|子节名]] 与 [[page:anchor]] 指向本稿实际位置，不得代算得分。",
            }
        ],
    }
    ch = draft._degraded_issues_chapter(tiers, existing_keys=["guardrail_unresolved", "issues_p0"])
    assert ch[0] == "guardrail_unresolved_2"
    out = tmp_path / "degraded-issues.docx"
    draft._render(
        "issues",
        [ch, ("guardrail_unresolved", [{"type": "p", "text": "已有说明"}])],
        out,
        "测试项目",
        names=draft.SEMI_FINISHED_NAMES,
    )
    doc = Document(out)
    all_text = "\n".join(
        cell.text
        for table in doc.tables
        for row in table.rows
        for cell in row.cells
    )
    assert "[[link:" not in all_text and "[[page:" not in all_text
    assert "[link:anchor|子节名]" in all_text and "[page:anchor]" in all_text
    assert not doc.element.body.xpath(".//w:hyperlink")
    assert not any("PAGEREF" in instr for instr in draft._field_instructions(doc.element.body))
