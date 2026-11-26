"""Source and negative controls for native tender format navigation."""
import copy
import hashlib
from pathlib import Path

from docx import Document
import pytest

from company_bid.extraction import _hash, extract_requirements
from company_bid.format_navigation import discover_format_navigation
from company_bid.models import file_sha256
from company_bid.pipeline import build_executor
from company_bid.planning import plan_bid
from test_source_selected_citations import Context, fixture, live_candidate, no_call, selected


def case():
    pages = [
        [("contents", "目  录"), ("ref1", "第一部分 采购须知"), ("ref2", "第二部分 响应文件要求及格式"),
         ("ref3", "第三部分 其他资料")],
        [("part1", "第一部分 采购须知"), ("notice", "本次采购事项。")],
        [("part2", "第二部分 响应文件要求及格式"), ("composition", "1．响应文件的构成"),
         ("intro", "响应文件按以下要求进行编写："), ("entry1", "1.商务报价函"),
         ("entry2", "2.企业概况表"), ("entry3", "3.承诺书"),
         ("conclusion", "以上目录中涉及到的表单，请参考以下格式，不足之处由响应人自行编制。"),
         ("pricing", "2．对响应文件的编写要求"), ("price", "2.1 报价须明确含税价和不含税价。"),
         ("footer", "7")],
        [("rounding", "算术错误修正原则："), ("rounding_step", "报价不一致时以大写金额为准。"),
         ("technical", "3．对技术文件的编写要求"), ("tech_subheading", "3.1 技术标准"),
         ("reference1", "参见《合成 技术"), ("reference2", "服务项目》工作方案。"),
         ("acceptance", "验收方式：现场验收。")],
        [("cover", "响应文件格式"), ("cover_body", "响应人：____（盖章）"),
         ("price_form", "1. 商务报价函"), ("price_grid", "项目名\t金额"),
         ("company_form", "2. 企业基本概况"), ("company_grid", "单位名称\t"),
         ("promise", "3. 承诺书（格式自拟）"), ("promise_body", "承诺签署说明。")],
        [("part3", "第三部分 其他资料"), ("extras", "无。")],
    ]
    document = {"format": "pdf", "source_id": "TENDER", "sha256": "a" * 64, "units": []}
    blocks = {}
    for page, lines in enumerate(pages, 1):
        unit = {"unit_id": f"U{page}", "page": page, "coverage": {"status": "read", "origin": "native"}, "blocks": []}
        for line, (key, text) in enumerate(lines):
            kind = "table" if key.endswith("_grid") else "paragraph"
            label = "line" if kind == "paragraph" else "table"
            block = {"block_id": key, "source_id": "TENDER", "unit_id": unit["unit_id"], "page": page,
                     "ordinal": len(blocks), "locator": f"pdf/page[{page}]/{label}[{line}]",
                     "kind": kind, "text": text, "origin": "native"}
            blocks[key] = block
            unit["blocks"].append(block)
        document["units"].append(unit)
    formats = []
    for key, member in [("cover", "cover_body"), ("price_form", "price_grid"),
                        ("company_form", "company_grid"), ("promise", "promise_body")]:
        formats.append({"format_id": f"F-{key}", "title": blocks[key]["text"], "status": "prescribed",
                        "citation": {label: blocks[key][label] for label in ("block_id", "source_id", "locator")},
                        "content_block_ids": [key, member]})

    def requirement(keys, mode):
        text = "\n".join(blocks[key]["text"] for key in keys)
        first = blocks[keys[0]]
        return {"requirement_id": f"R-{keys[0]}", "text": text, "response_mode": mode,
                "format_status": "not_prescribed", "format_title": None,
                "citations": [{"block_id": keys[0], "block_ids": keys, "source_id": "TENDER",
                               "locator": first["locator"], "end_locator": blocks[keys[-1]]["locator"],
                               "quote": text, "quote_sha256": hashlib.sha256(text.encode()).hexdigest(),
                               "start": 0, "end": len(text)}]}

    requirements = [
        requirement(["composition", "intro", "entry1", "entry2", "entry3", "conclusion"], "procedure"),
        requirement(["price"], "procedure"),
        requirement(["rounding", "rounding_step"], "procedure"),
        requirement(["tech_subheading", "reference1", "reference2"], "procedure"),
        requirement(["acceptance"], "writing"),
    ]
    return document, blocks, formats, requirements


def discover(values, *, omitted=(), footer_ids=("footer",)):
    document, blocks, formats, requirements = values
    body = [block for key, block in blocks.items() if key not in (*omitted, "footer")]
    return discover_format_navigation(document, body, format_chapters=formats, requirements=requirements,
                                      footer_block_ids=footer_ids)


def test_unindexed_identical_numbered_target_keeps_destination_pending():
    values = case()
    values[1]["cover_body"]["text"] = "1. 商务报价函"
    route = discover(values)["entry1"]["navigation_route"]
    assert route["status"] == "destination_needs_source_review"
    assert "target_block_id" not in route


def test_two_technical_references_in_one_source_requirement_remain_visible():
    values = case()
    _, blocks, _, requirements = values
    blocks["reference2"]["text"] += "详见《巡检方案》。"
    requirement = next(r for r in requirements if r["requirement_id"] == "R-tech_subheading")
    citation = requirement["citations"][0]
    quote = "\n".join(blocks[key]["text"] for key in citation["block_ids"])
    citation.update(quote=quote, end=len(quote), quote_sha256=hashlib.sha256(quote.encode()).hexdigest())
    requirement["text"] = quote
    role = discover(values)["reference1"]
    expected = ["参见《合成 技术\n服务项目》工作方案。", "详见《巡检方案》。"]
    assert role["navigation_route"]["reference_texts"] == expected
    assert role["role_proof"]["routing"]["reference_texts_sha256"] == _hash(expected)


def test_non_text_block_does_not_interrupt_unrelated_directory_or_prelude():
    values = case()
    image = values[1]["extras"]
    image.update(kind="image", locator="pdf/page[6]/image[0]")
    image.pop("text")
    roles = discover(values)
    assert roles["ref2"]["navigation_route"]["target_block_id"] == "part2"
    assert roles["entry1"]["navigation_route"]["target_block_id"] == "price_form"
    assert "extras" not in roles


def test_routes_preserve_global_targets_composition_and_actual_obligations():
    values = case()
    roles = discover(values)
    assert roles["contents"]["source_role"] == "document_contents_heading"
    assert roles["ref2"]["source_role"] == "document_contents_entry"
    assert roles["ref2"]["navigation_route"]["target_block_id"] == "part2"
    assert roles["composition"]["source_role"] == "response_composition_heading"
    assert roles["composition"]["navigation_route"]["requirement_ids"] == ["R-composition"]
    assert roles["entry1"]["navigation_route"]["target_format_id"] == "F-price_form"
    assert roles["entry2"]["navigation_route"] == {
        "source_text": "2.企业概况表", "status": "destination_needs_source_review",
        "candidate_format_id": "F-company_form", "requirement_ids": ["R-composition"],
    }
    assert roles["entry3"]["navigation_route"]["target_role"] == "self_drafting_source"
    assert roles["conclusion"]["source_role"] == "response_composition_instruction"
    assert roles["technical"]["source_role"] == "response_preparation_heading"
    assert roles["rounding_step"]["scope_block_ids"] == ["part2", "pricing"]
    assert roles["reference1"]["navigation_route"]["reference_texts"] == ["参见《合成 技术\n服务项目》工作方案。"]
    assert roles["reference1"]["navigation_route"]["status"] == "destination_needs_source_review"
    assert roles["acceptance"]["instruction_requirements"] == [
        {"requirement_id": "R-acceptance", "response_mode": "writing"},
    ]
    assert not {"part2", "cover", "cover_body", "price_form", "price_grid", "promise_body"} & roles.keys()
    for key, role in roles.items():
        proof = role["role_proof"]
        assert proof["source_sha256"] == values[0]["sha256"]
        assert proof["members"][0]["locator"] == values[1][key]["locator"]
        assert role["role_proof_sha256"] == _hash(proof)


@pytest.mark.parametrize("edit", ["unknown_target", "duplicate_target", "other_contents_body", "unread_contents"])
def test_unproved_directory_entry_does_not_hide_a_response_heading(edit):
    values = case()
    document, blocks, _, _ = values
    if edit == "unknown_target":
        blocks["ref3"]["text"] = "第三部分 不同标题"
    elif edit == "duplicate_target":
        blocks["part1"]["text"] = blocks["part2"]["text"]
    elif edit == "other_contents_body":
        blocks["ref3"]["kind"] = "table"
    else:
        document["units"][0]["coverage"]["unread_objects"] = ["an unread shape"]
    roles = discover(values)
    assert "ref2" not in roles
    assert "part2" not in roles


@pytest.mark.parametrize("edit", [
    "uncertified_page_skip", "missing_middle_line", "mislabeled_boundary", "table_in_preparation",
    "cover_anchor_removed", "wrong_numbering", "protected_instruction",
])
def test_prelude_cannot_traverse_an_unproved_boundary(edit):
    values = case()
    _, blocks, formats, _ = values
    omitted, footer_ids = (), ("footer",)
    if edit == "uncertified_page_skip":
        footer_ids = ()
    elif edit == "missing_middle_line":
        omitted = ("rounding",)
    elif edit == "mislabeled_boundary":
        formats[0]["citation"]["locator"] = "pdf/page[5]/line[8]"
    elif edit == "table_in_preparation":
        blocks["price"]["kind"] = "table"
    elif edit == "cover_anchor_removed":
        formats.pop(0)
    elif edit == "wrong_numbering":
        blocks["technical"]["text"] = "4．对技术文件的编写要求"
    else:
        formats[0]["content_block_ids"].append("rounding")
    roles = discover(values, omitted=omitted, footer_ids=footer_ids)
    assert "ref2" in roles
    assert not {"composition", "entry1", "rounding", "cover"} & roles.keys()


@pytest.mark.parametrize("edit", ["partial", "changed_digest", "fixed_form", "different_source", "unknown_obligation"])
def test_instruction_without_whole_verified_handling_stays_unassigned(edit):
    values = case()
    _, blocks, _, requirements = values
    pricing = requirements[1]
    if edit == "partial":
        text = "报价须明确含税价"
        pricing["text"] = text
        pricing["citations"][0].update(quote=text, start=4, end=4 + len(text),
                                      quote_sha256=hashlib.sha256(text.encode()).hexdigest())
    elif edit == "changed_digest":
        pricing["citations"][0]["quote_sha256"] = "b" * 64
    elif edit == "fixed_form":
        text = "2.1 授权委托书"
        pricing["text"] = blocks["price"]["text"] = text
        pricing["citations"][0].update(quote=text, end=len(text),
                                      quote_sha256=hashlib.sha256(text.encode()).hexdigest())
    elif edit == "different_source":
        pricing["citations"][0]["source_id"] = "ANOTHER"
    else:
        requirements.remove(pricing)
    roles = discover(values)
    assert "price" not in roles
    assert roles["rounding"]["instruction_requirements"][0]["requirement_id"] == "R-rounding"


def test_composition_without_complete_handler_keeps_source_instructions_unassigned():
    values = case()
    values[3].pop(0)
    roles = discover(values)
    assert "intro" not in roles and "conclusion" not in roles
    assert roles["composition"]["navigation_route"]["status"] == "destination_needs_source_review"
    assert roles["entry1"]["navigation_route"]["target_block_id"] == "price_form"
    assert roles["entry1"]["instruction_requirements"] == []


@pytest.mark.parametrize("reference_mode", ["procedure", "writing"])
def test_pending_reference_and_composition_actions_reach_the_word_checklist(tmp_path, reference_mode):
    manifest, parsed = fixture(tmp_path)
    document, blocks, formats, requirements = case()
    document.update(source_id="T", role="tender")
    parsed["documents"] = [document]
    document["units"][2]["blocks"].remove(blocks.pop("footer"))
    blocks["promise"]["text"] = formats[-1]["title"] = "3. 承诺书"
    next(item for item in requirements if item["requirement_id"] == "R-tech_subheading")["response_mode"] = reference_mode
    for unit in document["units"]:
        unit.update(source_id="T", locator=f"pdf/page[{unit['page']}]")
        for block in unit["blocks"]:
            block["source_id"] = "T"
            if block["kind"] == "table":
                block.update(kind="paragraph", text="按原文逐项填写。", locator=block["locator"].replace("/table", "/line"))
    path = Path(manifest["sources"][0]["path"])
    path.write_text("\n".join(block["text"] for block in blocks.values()), encoding="utf-8")
    manifest["sources"][0]["sha256"] = document["sha256"] = file_sha256(path)

    def candidate(ctx, task, unit, payload, validate):
        member_ids = {block["block_id"] for block in payload["window"]["blocks"]}
        raw = live_candidate(payload, selected(payload["window"]["blocks"][0]))
        raw["requirements"] = [
            {"citation": selected(*(blocks[key] for key in item["citations"][0]["block_ids"])),
             "category": "technical" if item["response_mode"] == "writing" else "procedure",
             "response_mode": item["response_mode"], "format_status": "not_prescribed"}
            for item in requirements if item["citations"][0]["block_id"] in member_ids
        ]
        raw["format_chapters"] = [
            {"title": item["title"], "level": 1, "citation": selected(blocks[item["citation"]["block_id"]]),
             "content_block_ids": item["content_block_ids"][1:], "requirement_indices": []}
            for item in formats if item["citation"]["block_id"] in member_ids
        ]
        raw["format_status"] = "specified" if raw["format_chapters"] else "none_verified"
        return validate(raw)

    extracted = extract_requirements(Context(), parsed, manifest, candidate, {})
    original = copy.deepcopy(extracted)
    plan = plan_bid(Context(), extracted, parsed, manifest, no_call, {})
    actions = {item["source_requirement"]: item for item in plan["review_actions"]}
    composition = next(item for item in plan["requirements"] if item["text"].startswith("1．响应文件的构成"))
    quotation = next(item for item in plan["requirements"] if item["text"].startswith("3.1 技术标准"))
    action = actions[composition["text"]]
    assert action["status"] == "pending_manual" and action["source_refs"] == composition["source_refs"]
    assert "2.企业概况表仍待核对" in action["instruction"] and "1.商务报价函" not in action["instruction"]
    reference_text = "参见《合成 技术\n服务项目》工作方案。"
    if reference_mode == "procedure":
        action = actions[quotation["text"]]
        assert action["status"] == "pending_manual" and action["source_refs"] == quotation["source_refs"]
        assert action["instruction"].count(reference_text) == 1
    else:
        assert quotation["text"] not in actions
        warning, = [item for item in plan["issues"] if item["title"] == "所引技术文件待核对"]
        assert warning["severity"] == "warning" and warning["source_requirement"] == quotation["text"]
        assert warning["requirement_refs"] == [quotation["requirement_id"]]
        assert reference_text in warning["action"]
        section = next(item for item in plan["sections"] if item["section_id"] == warning["section_id"])
        assert any(quotation["requirement_id"] in task["requirement_refs"] for task in section["writing_tasks"])
    assert extracted == original

    proposals = {
        task["unit_id"]: {"paragraphs": ["拟按来源要求记录适用标准和现场验收步骤。"],
                          "coverage": [{"item_index": index, "paragraph_indices": [0]}
                                       for index in range(len(task["must_cover"]))]}
        for section in plan["sections"] for task in section["writing_tasks"]
    }
    root = tmp_path / "runtime"
    executor = build_executor(root, {"review_document_mode": "task_list"})
    run = executor.create_run({"prepared": plan, "proposals": proposals})
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    files = executor.output(run)["files"]
    checklist = Document(root / files["issues_docx"]["path"])
    text = "\n".join(paragraph.text for paragraph in checklist.paragraphs)
    assert "2.企业概况表仍待核对" in text and reference_text in text
    assert "所指技术文件的原件和版本" in text and "待线下办理" in text
    assert "虚构招标资料 第3页" in text and "虚构招标资料 第4页" in text
