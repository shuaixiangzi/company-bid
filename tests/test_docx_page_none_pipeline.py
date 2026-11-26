"""Exercise the regular automatic chain over a native DOCX without physical pages."""
import json

from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
import pytest

from company_bid.models import file_sha256
from company_bid.pipeline import build_executor
from company_bid.provider import ChatProposalProvider
from company_bid.reading import ReadingFailure, read_documents
from test_reading import Context, source


def _textbox(modern_text, fallback_text, image_attributes=""):
    return parse_xml(f"""<mc:AlternateContent
        xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
        xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
        xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
        xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
        xmlns:v="urn:schemas-microsoft-com:vml">
      <mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic>
        <a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp><wps:txbx>
          <w:txbxContent><w:p><w:r><w:t>{modern_text}</w:t></w:r></w:p></w:txbxContent>
        </wps:txbx></wps:wsp></a:graphicData>
      </a:graphic></wp:anchor></w:drawing></mc:Choice>
      <mc:Fallback><w:pict><v:roundrect><v:imagedata {image_attributes}/><v:textbox>
        <w:txbxContent><w:p><w:r><w:t>{fallback_text}</w:t></w:r></w:p></w:txbxContent>
      </v:textbox></v:roundrect></w:pict></mc:Fallback>
    </mc:AlternateContent>""")


def test_native_textbox_branches_and_bookmark_markers_keep_text_once(tmp_path):
    path = tmp_path / "native.docx"
    doc = Document()
    first = doc.add_paragraph("应逐项核对。").add_run()
    first._r.append(_textbox("须提交附加证明。", "须提交附加证明。"))
    marker = OxmlElement("w:bookmarkEnd")
    marker.set(qn("w:id"), "3")
    doc.element.body.insert(1, marker)
    doc.add_paragraph("正文继续。")
    doc.sections[0].footer.paragraphs[0].add_run()._r.append(_textbox("第 2 页", "第 2 页"))
    doc.save(path)

    parsed = read_documents(Context(), [source(path)], {})
    units = parsed["documents"][0]["units"]
    assert parsed["coverage"]["status"] == "complete"
    assert [unit["page"] for unit in units] == [None, None, None]
    assert [unit["locator"] for unit in units] == ["word/document.xml/body/block[0]", "word/document.xml/body/block[2]",
                                                    "word/footer1.xml/block[0]"]
    assert [(block["locator"], block["text"]) for unit in units for block in unit["blocks"]] == [
        ("word/document.xml/body/block[0]", "应逐项核对。"),
        ("word/document.xml/body/block[0]/textbox[0]", "须提交附加证明。"),
        ("word/document.xml/body/block[2]", "正文继续。"),
        ("word/footer1.xml/block[0]/textbox[0]", "第 2 页"),
    ]


@pytest.mark.parametrize(("fallback", "image_attributes"), [("不同要求。", ""), ("主体要求。", 'src="external-image"')])
def test_unproven_textbox_branches_keep_required_reading_blocked(tmp_path, fallback, image_attributes):
    path = tmp_path / "ambiguous.docx"
    doc = Document()
    doc.add_paragraph().add_run()._r.append(_textbox("主体要求。", fallback, image_attributes))
    doc.save(path)
    with pytest.raises(ReadingFailure, match="READING_INCOMPLETE") as caught:
        read_documents(Context(), [source(path)], {})
    unit, = caught.value.result["documents"][0]["units"]
    assert unit["coverage"]["error_code"] == "DOCX_OBJECT_UNSUPPORTED"
    assert unit["coverage"]["unread_objects"] == ["word/document.xml/body/block[0]/drawing[0]"]


def test_marker_with_native_content_is_not_skipped(tmp_path):
    path = tmp_path / "ambiguous.docx"
    doc = Document()
    marker = OxmlElement("w:bookmarkEnd")
    marker.set(qn("w:id"), "3")
    marker.text = "Unexpected native content"
    doc.element.body.insert(0, marker)
    doc.save(path)
    with pytest.raises(ReadingFailure, match="READING_INCOMPLETE") as caught:
        read_documents(Context(), [source(path)], {})
    assert caught.value.result["coverage"]["required_unresolved_units"][0]["error_code"] == "DOCX_OBJECT_UNSUPPORTED"


def test_pageless_docx_with_mixed_multi_table_citation_publishes_three_words(tmp_path, monkeypatch):
    tender = tmp_path / "source.docx"
    heading = "一 公司基本情况表"
    instruction = "请按以下两张指定表如实填写公司信息。"
    gate = "报价超过最高限价50万元的，响应无效。"
    technical = "应编制液压阀压差复测和双人复核方法。"
    proposal = "拟逐台记录液压阀压差，异常复测后由两人复核并签字。"
    document = Document()
    document.add_paragraph(heading, "Heading 1")
    document.add_paragraph(instruction)
    company = document.add_table(rows=2, cols=3)
    company.cell(0, 0).text = "响应人名称"
    company.cell(0, 1).merge(company.cell(0, 2))
    company.cell(1, 0).text = "注册地址"
    staff = document.add_table(rows=2, cols=2)
    staff.cell(0, 0).merge(staff.cell(1, 0)).text = "项目联系人"
    staff.cell(0, 1).text = "姓名"
    staff.cell(1, 1).text = "电话"
    document.add_paragraph("第二章 资格要求", "Heading 1")
    document.add_paragraph(gate)
    document.add_paragraph(technical)
    document.save(tender)

    tender_input = {**source(tender, source_id="T"), "locator": "document", "kind": "tender",
                    "provenance": "synthetic", "synthetic": True}
    tender_input.pop("role")
    manifest = {"project": {"project_id": "P", "name": "合成液压检测", "source_refs": ["T"]},
                "company": {"company_id": "C", "name": "合成公司", "source_refs": ["T"]},
                "sources": [tender_input], "source_roles": {"T": "tender"}, "synthetic": True,
                "preparation_note": "无分页 DOCX 的离线合成回归。"}
    calls = []

    def local_transport(_endpoint, request, _secret, _timeout):
        payload = json.loads(request["messages"][1]["content"])
        task = payload.get("task_type", "writing")
        calls.append(task)
        if task == "build_document_map":
            result = {"schema_version": "document-map-v1", "document_zones": [], "toc_entries": [],
                      "format_sections": [], "table_note_bindings": [], "illustration_blocks": []}
        elif task == "extract_requirements":
            window = payload["window"]
            blocks = window["blocks"]
            by_text = {block["text"]: block["block_id"] for block in blocks}
            tables = [block["block_id"] for block in blocks if block["kind"] == "table"]
            requirements, chapters = [], []
            if tables:
                assert len(tables) == 2
                citation = {"block_ids": [by_text[instruction], *tables]}
                requirements.append({"citation": citation, "category": "fixed_table", "response_mode": "table",
                                     "format_status": "prescribed", "format_title": heading})
                chapters.append({"title": heading, "level": 1, "citation": {"block_ids": [by_text[heading]]},
                                 "content_block_ids": [by_text[heading], by_text[instruction], *tables],
                                 "requirement_indices": [0], "status": "prescribed"})
            if technical in by_text:
                requirements.append({"citation": {"block_ids": [by_text[technical]]}, "category": "technical",
                                     "response_mode": "writing", "format_status": "not_prescribed"})
            result = {"window_id": window["window_id"], "processing_declaration": "processed_not_semantically_accepted",
                      "unresolved_block_ids": [], "requirements": requirements, "format_chapters": chapters,
                      "format_status": "specified" if chapters else "none_verified"}
        elif task == "extract_high_risk_checklist":
            assert all(row[2] is None for row in payload["sources"])
            result = {"items": [{"risk_type": "quotation_or_price_cap", "summary": gate,
                                 "source_block_ids": [row[0]], "source_spans": [{"block_id": row[0], "quote": gate}],
                                 "key_constraints": ["50万元", "响应无效"]} for row in payload["sources"] if row[-1] == gate]}
        elif task == "resolve_format_ambiguity":
            result = {"decisions": []}
        else:
            assert task == "writing"
            result = {"paragraphs": [proposal], "steps": [], "coverage": [
                {"item_index": index, "paragraph_indices": [0], "step_indices": []}
                for index, _ in enumerate(payload["section"]["writing_task"]["must_cover"])]}
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    original_init = ChatProposalProvider.__init__
    monkeypatch.setattr(ChatProposalProvider, "__init__",
                        lambda self, config, **_: original_init(self, config, transport=local_transport))
    monkeypatch.setenv("DOCX_PIPELINE_TEST_KEY", "fictional-credential")
    runtime = tmp_path / "runtime"
    executor = build_executor(runtime, {"pipeline": "automatic", "provider": {
        "mode": "chat_completions", "endpoint": "https://example.invalid/chat", "model": "mock",
        "auth_env": "DOCX_PIPELINE_TEST_KEY", "max_attempts": 1, "max_run_calls": 20, "max_run_usd": 1},
        "planning": {"verify_high_risk_equivalence": False}})
    run_id = executor.create_run({"manifest": manifest})
    state = executor.execute(run_id)
    assert state["status"] == "succeeded", state.get("error_code")
    assert all(node["status"] == "succeeded" for node in state["nodes"])
    assert {"build_document_map", "extract_requirements", "extract_high_risk_checklist", "writing"} <= set(calls)
    assert all(unit["page"] is None for unit in executor.output(run_id, "N1")["parsed"]["documents"][0]["units"])
    extracted = executor.output(run_id, "N2")["extracted"]
    requirement, = [requirement for requirement in extracted["requirements"] if requirement["category"] == "fixed_table"]
    selected, = requirement["citations"]
    assert selected["page"] is None and selected["pages"] == [None]
    assert selected["quote"] == f"{instruction}\n响应人名称\t\t\n注册地址\t\t\n项目联系人\t姓名\n\t电话"
    assert [part["kind"] for part in selected["block_parts"]] == ["paragraph", "table", "table"]
    assert {cell["block_id"] for cell in selected["cell_refs"]} == set(selected["block_ids"][1:])
    assert any(row["reason"] == "table_continuation_unproven_source_review" for row in selected["source_review_warnings"])
    assert len(executor.output(run_id, "N3")["prepared"]["tables"]) == 2
    audit = executor._checkpoint_data(state["nodes"][3]["units"]["n3-high-risk-audit"])
    risk, = audit["items"]
    assert {item["page"] for item in risk["locations"]} == {None}
    assembled = executor.output(run_id, "N5")["package"]
    assert sum(block["kind"] == "table" for section in assembled["sections"] for block in section["blocks"]) == 2
    output = executor.output(run_id)
    assert set(output["files"]) == {"bid_docx", "issues_docx", "review_appendix_docx"}
    for ref in output["files"].values():
        assert file_sha256(runtime / ref["path"]) == ref["sha256"]
    bid, issues, appendix = [Document(runtime / output["files"][key]["path"])
                             for key in ("bid_docx", "issues_docx", "review_appendix_docx")]
    assert [len(table.rows) for table in bid.tables] == [2, 2]
    assert bid.tables[0].cell(0, 1)._tc.grid_span == 2
    assert bid.tables[1].cell(0, 0)._tc is bid.tables[1].cell(1, 0)._tc
    assert proposal in "\n".join(paragraph.text for paragraph in bid.paragraphs)
    assert any(gate in cell.text for table in issues.tables for row in table.rows for cell in row.cells)
    assert gate in "\n".join(paragraph.text for paragraph in appendix.paragraphs)
    index = executor.store.read_json(output["review_document_index"]["ref"])
    quote_id = index["requirement_quote_ids"][requirement["requirement_id"]]
    layout, = [row for row in index["source_quote_layout"] if row["display_id"] == quote_id]
    assert layout["status"] == "unsupported"
    assert layout["fragments"] == [{"kind": "paragraph", "text": f"{selected['quote']}；{heading}"}]
