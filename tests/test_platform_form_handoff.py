from copy import deepcopy
import json

from docx import Document
import pytest

from company_bid.models import DocumentPackage, file_sha256
from company_bid.pipeline import build_executor
from company_bid.planning import PlanningError, _platform_form_handoff
from company_bid.rendering import RenderingError, render_package
from company_bid.storage import digest
from company_bid.structured import JsonTaskGateway
from test_reading import _docx_complex_field, _docx_simple_field


def _source(path, source_id, kind="tender"):
    return {"source_id": source_id, "title": path.name, "path": str(path), "sha256": file_sha256(path),
            "locator": "document", "kind": kind, "synthetic": True}


def _form(path, heading):
    document = Document()
    document.add_paragraph(heading)
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "采购项目名称："
    _docx_simple_field(table.cell(0, 1).paragraphs[0], "AUTOTEXT input11", "input11")
    # A nearby label from a different row cannot supply a missing field name.
    _docx_simple_field(table.cell(1, 1).paragraphs[0], "AUTOTEXT input50", "input50")
    table.cell(2, 0).text = "总价"
    second_table = document.add_table(rows=2, cols=1)
    second_table.cell(0, 0).text = "序号"
    signature = document.add_paragraph("响应人：")
    _docx_complex_field(signature, (" AUTOTEXT ", '"input33" ', r"\* MERGEFORMAT "), ("in", "put33"))
    signature.add_run("（电子签章）")
    document.add_paragraph("另一章。")
    _docx_simple_field(document.add_paragraph("日期："), "AUTOTEXT input99", "input99")
    document.save(path)


def _word_text(path):
    return "\n".join(Document(path).element.body.xpath(".//w:t/text()"))


def test_original_form_flows_from_n1_to_layered_delivery_without_bid_value_or_requirement(tmp_path, monkeypatch):
    main_path = tmp_path / "source.docx"
    main = Document()
    primary_text = "响应文件须在截止时间前上传。"
    main.add_paragraph(primary_text)
    main.save(main_path)
    form_path = tmp_path / "appendix.docx"
    _form(form_path, "《附件二 投标信息登记表》")
    ordinary_path = tmp_path / "报价明细表.docx"
    _form(ordinary_path, "正文第一章")
    history_path = tmp_path / "historical.docx"
    _form(history_path, "开标过程核对表")
    unlabeled_path = tmp_path / "another.docx"
    unlabeled = Document()
    unlabeled.add_paragraph("服务承诺书")
    _docx_simple_field(unlabeled.add_paragraph(), "AUTOTEXT input70", "input70")
    unlabeled.save(unlabeled_path)
    manifest = {"project": {"project_id": "P", "name": "合成项目", "source_refs": ["T"]},
                "company": {"company_id": "C", "name": "合成公司", "source_refs": ["T"]},
                "sources": [_source(main_path, "T"), _source(form_path, "F"), _source(ordinary_path, "O"), _source(unlabeled_path, "U"),
                            _source(history_path, "H", "company_material")],
                "source_roles": {"T": "tender", "F": "tender", "O": "tender", "U": "tender", "H": "company_material"},
                "synthetic": True, "preparation_note": "离线回归。"}
    requests = []

    def local_extraction(self, ctx, task_type, unit_id, payload, validate):
        assert task_type == "extract_requirements"
        assert not any(token in json.dumps(payload) for token in ("input11", "input50", "input33", "input99", "input70"))
        requests.append(unit_id)
        requirements = []
        for block in payload["window"]["blocks"]:
            if block["text"] == primary_text:
                requirements.append({"citation": {key: block[key] for key in ("source_id", "block_id", "locator")},
                                     "category": "procedure", "response_mode": "procedure", "format_status": "not_prescribed"})
        return validate({"window_id": payload["window"]["window_id"], "unresolved_block_ids": [],
                         "processing_declaration": "processed_not_semantically_accepted",
                         "requirements": requirements, "format_status": "none_verified", "format_chapters": []})

    monkeypatch.setattr(JsonTaskGateway, "__call__", local_extraction)
    root = tmp_path / "runtime"
    executor = build_executor(root, {"pipeline": "automatic", "provider": {"mode": "prepared"}})
    run_id = executor.create_run({"manifest": manifest})
    state = executor.execute(run_id)
    assert state["status"] == "succeeded", [(node["key"], node["attempts"][-1].get("error_code"))
                                              for node in state["nodes"] if node["attempts"]]
    reading = executor.output(run_id, "N1")
    plan = executor._checkpoint_data(state["nodes"][3]["units"]["plan-assemble"])
    assert requests
    actual, = executor.output(run_id, "N2")["extracted"]["requirements"]
    assert actual["citations"][0]["quote"] == primary_text
    assert {r["requirement_id"] for r in plan["prepared"]["requirements"]} == {actual["requirement_id"]}
    handoff = plan["report"]["platform_form_handoff"]
    form, after_note, unknown_title, unknown_labels = handoff["forms"]
    assert form["source_id"] == "F" and form["source_sha256"] == file_sha256(form_path)
    assert form["heading_locator"] == "word/document.xml/body/block[0]"
    assert form["title"] == "附件二 投标信息登记表"
    first, unnamed, signature = form["fields"]
    assert first["label"] == "采购项目名称" and first["label_locator"].endswith("/row[0]/cell[0]")
    assert unnamed["label"] is None and unnamed["locator"].endswith("/row[1]/cell[1]/paragraph[0]/field[0]")
    assert signature["label"] == "响应人" and signature["seal_wording"] == "电子签章"
    assert signature["label_locator"].endswith("/block[3]")
    assert after_note["source_id"] == "F" and after_note["heading_locator"] is None
    date, = after_note["fields"]
    assert date["label"] == "日期" and date["locator"].endswith("/block[5]/field[0]")
    assert unknown_title["source_id"] == "O" and unknown_title["title"] is None
    assert unknown_labels["title"] == "服务承诺书" and unknown_labels["fields"][0]["label"] is None

    output = executor.output(run_id)
    index = executor.store.read_json(output["review_document_index"]["ref"])
    index_form = index["platform_form_handoff"]["forms"][0]
    item, *_ = [item for group in index["operator_summary"]["sections"] for item in group["items"]
                if item.get("platform_form_handoff")]
    assert item["display_ids"] == [index_form["display_id"]]
    rendered = {key: _word_text(root / ref["path"]) for key, ref in output["files"].items()}
    assert all("input" not in text for text in rendered.values())
    assert "投标信息登记表" not in rendered["bid_docx"]
    assert "投标信息登记表" in rendered["issues_docx"] and "电子签章" in rendered["issues_docx"]
    assert item["display_ids"][0] in rendered["issues_docx"] and item["display_ids"][0] in rendered["review_appendix_docx"]
    appendix = rendered["review_appendix_docx"]
    assert "字段名待对照" in appendix and "第2行 第2列 第1段 第1填报位" in appendix
    assert "开标过程核对表" not in appendix and "手写" not in appendix
    assert "原件表式归属待核" in appendix and "服务承诺书" in appendix
    assert "raw_paragraph_text" not in "".join(rendered.values())

    documents = deepcopy(reading["parsed"]["documents"])
    blank_doc = next(doc for doc in documents if doc["source_id"] == "U")
    blank_doc["units"][1]["blocks"] = []
    blank = _platform_form_handoff(documents, reading["manifest"])["forms"][-1]["fields"][0]
    assert blank["block_id"] is None and blank["label"] is None
    assert blank["locator"].endswith("/block[1]/field[0]")
    form_doc = next(doc for doc in documents if doc["source_id"] == "F")
    form_doc["units"][1]["coverage"]["transformations"][0]["source_sha256"] = "a" * 64
    with pytest.raises(PlanningError, match="PLATFORM_FORM_READING_INVALID"):
        _platform_form_handoff(documents, reading["manifest"])

    package = DocumentPackage.model_validate(executor.output(run_id, "N5")["package"])
    changed = deepcopy(handoff)
    changed["forms"][0]["source_id"] = "H"
    changed.pop("report_sha256")
    changed["report_sha256"] = digest(changed)
    with pytest.raises(RenderingError, match="PLATFORM_FORM_SOURCE_MISMATCH"):
        render_package(package, tmp_path / "rejected", review_document_mode="layered", platform_form_handoff=changed)
    assert not list((tmp_path / "rejected").glob("*.docx"))

    no_handoff = render_package(package, tmp_path / "historical", review_document_mode="layered")
    assert "platform_form_handoff" not in no_handoff["review_document_index"]
    assert "原表平台填报与签章" not in _word_text(no_handoff["review_appendix_docx"]["path"])

    used_requests = len(requests)
    child = executor.fork(run_id, "N6")
    assert executor.resume(child)["status"] == "succeeded"
    assert len(requests) == used_requests
    child_output = executor.output(child)
    child_index = executor.store.read_json(child_output["review_document_index"]["ref"])
    assert child_index["platform_form_handoff"] == index["platform_form_handoff"]
