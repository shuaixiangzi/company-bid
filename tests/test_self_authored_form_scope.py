"""Self-authored commitment scope comes from its complete frozen source."""
from copy import deepcopy

import pytest

from company_bid.extraction import PlanningError, _citation, _heading_level, extract_requirements
from company_bid.models import file_sha256
from company_bid.planning import plan_bid
from company_bid.self_authored_form_scope import (
    RULE,
    is_self_authored_commitment_title,
    prove_self_authored_commitment,
)
from company_bid.storage import digest
from test_source_selected_citations import Context, fixture, live_candidate, no_call, selected


def _source_case(*, page=8, heading_number=6, next_on_same_page=True, following=True):
    title = f"{heading_number}. 质量承诺书（格式自拟）"
    next_title = f"{heading_number + 1}. 信誉要求（附查询截图）"
    texts = [
        title,
        "合成采购单位：",
        "本单位承诺如下：",
        "1.2025年以来按要求记录设备维修、",
        "储运及验收情况。",
        "2.我单位无处于中止履行的有效合同、",
        "未查明事项在线下办理。",
        "3.已按要求记录应急响应。",
        "供应商： （盖公章）",
        "授权代表： （签字）",
        "年 月 日",
    ]
    pages = [texts[:]]
    if following:
        additional = [next_title, "以独立截图记录本节核查。"]
        if next_on_same_page:
            pages[0].extend(additional)
        else:
            pages.append(additional)
    body, units = [], []
    for number, values in enumerate(pages, page):
        unit_id = f"unit-{number}"
        blocks = []
        for index, text in enumerate(values):
            block = {"block_id": f"line-{number}-{index}", "source_id": "tender", "kind": "paragraph",
                "origin": "native", "text": text, "locator": f"pdf/page[{number}]/line[{index}]",
                "bbox": [95, 100 + index * 15, 490, 110 + index * 15]}
            blocks.append(block)
            body.append({**block, "page": number, "ordinal": len(body), "unit_id": unit_id, "unit_ordinal": index})
        units.append({"unit_id": unit_id, "source_id": "tender", "page": number, "locator": f"pdf/page[{number}]",
                      "coverage": {"status": "read", "origin": "native"}, "blocks": blocks})
    document = {"source_id": "tender", "sha256": "a" * 64, "role": "tender", "format": "pdf",
                "expected_units": len(units), "units": units}
    chapter = {"title": title, "format_id": "commitment-format", "status": "prescribed",
               "requirement_refs": ["commitment-requirement"]}
    anchors = {body[0]["block_id"]: chapter}
    requirements = [{"requirement_id": "commitment-requirement", "response_mode": "fixed_text",
                     "format_status": "prescribed", "format_title": title}]
    case = (chapter, body, anchors, document, requirements)
    _bind_citations(case, len(texts))
    return case


def _bind_citations(case, count):
    chapter, body, _, _, requirements = case
    first = body[0]
    ids = [block["block_id"] for block in body[:count]]
    chapter["content_block_ids"] = ids
    citation = _citation({**{key: first[key] for key in ("source_id", "block_id", "locator")}, "block_ids": ids},
                         {block["block_id"]: block for block in body})
    chapter["citation"] = citation
    requirements[0].update(text=citation["quote"], citations=[deepcopy(citation)])


def _change_line(case, index, text):
    _, body, _, document, _ = case
    body[index]["text"] = text
    unit = next(unit for unit in document["units"] if unit["unit_id"] == body[index]["unit_id"])
    unit["blocks"][body[index]["unit_ordinal"]]["text"] = text
    _bind_citations(case, len(case[0]["content_block_ids"]))


@pytest.mark.parametrize(("page", "number", "same_page"), [(8, 6, True), (61, 14, False)])
def test_numbered_commitment_keeps_exact_body_and_blank_slots_inside_the_chapter(page, number, same_page):
    case = _source_case(page=page, heading_number=number, next_on_same_page=same_page)
    snapshot = deepcopy(case)
    chapter, body, _, document, requirements = case
    assert _heading_level(body[5]["text"]) == 1
    proof = prove_self_authored_commitment(*case)
    assert proof["rule"] == RULE
    assert proof["title_block_id"] == body[0]["block_id"]
    assert proof["content_block_ids"] == [block["block_id"] for block in body[:11]]
    assert [member["block_id"] for member in proof["members"]] == proof["content_block_ids"]
    assert proof["following_block_id"] == body[11]["block_id"]
    assert proof["salutation_block_id"] == body[1]["block_id"]
    assert proof["introducer_block_id"] == body[2]["block_id"]
    assert proof["numbered_items"] == [
        {"number": number, "block_ids": [block["block_id"] for block in body[start:end]]}
        for number, start, end in [(1, 3, 5), (2, 5, 7), (3, 7, 8)]
    ]
    assert proof["seal_block_ids"] == [block["block_id"] for block in body[8:10]]
    assert proof["date_block_id"] == body[10]["block_id"]
    assert proof["source_sha256"] == document["sha256"]
    assert proof["satisfaction_status"] == "not_determined"
    assert proof["n2_format_sha256"] == digest(chapter)
    assert proof["n2_requirements_sha256"] == digest(requirements)
    assert proof["proof_sha256"] == digest({key: value for key, value in proof.items() if key != "proof_sha256"})
    assert case == snapshot


def test_verified_document_end_without_following_heading():
    case = _source_case(following=False)
    proof = prove_self_authored_commitment(*case)
    assert proof["following_block_id"] is None
    assert proof["following_member"] is None


@pytest.mark.parametrize("title", [
    "6. 承诺书",
    "6. 承诺书（格式不得自拟）",
    "6. 范例承诺书（格式自拟）",
    "6. 信誉要求（格式自拟）",
    "6. 承诺书（格式自拟），但应当采用下列固定表式",
])
def test_title_requires_explicit_unqualified_self_authored_commitment(title):
    case = _source_case()
    case[0]["title"] = title
    _change_line(case, 0, title)
    assert not is_self_authored_commitment_title(title)
    assert prove_self_authored_commitment(*case) is None


@pytest.mark.parametrize(("index", "text"), [
    (2, "其它办理要求："),
    (5, "3.我单位无处于中止履行的有效合同、"),
    (5, "2.履约记录说明"),
    (8, "供应商：已办理（盖公章）"),
    (10, "2026年11月1日"),
    (11, "7.仍属合同履约义务。"),
    (11, "另行提供证明资料。"),
])
def test_changed_grounded_lines_cannot_extend_or_validate_the_commitment(index, text):
    case = _source_case()
    _change_line(case, index, text)
    assert prove_self_authored_commitment(*case) is None


def test_declared_span_cannot_include_the_next_chapter_even_with_exact_quote():
    case = _source_case()
    _bind_citations(case, len(case[1]))
    assert prove_self_authored_commitment(*case) is None


def test_skipped_numbered_continuation_is_detected_against_unfiltered_n1():
    case = _source_case()
    _, body, _, _, _ = case
    del body[4]
    for position, block in enumerate(body):
        block["ordinal"] = position
    _bind_citations(case, 10)
    assert prove_self_authored_commitment(*case) is None


def test_another_format_anchor_inside_letter_invalidates_ownership():
    case = _source_case()
    _, body, anchors, _, _ = case
    anchors[body[5]["block_id"]] = {"title": body[5]["text"]}
    assert prove_self_authored_commitment(*case) is None


def test_quote_hash_and_linked_requirement_are_checked():
    case = _source_case()
    case[0]["citation"]["quote_sha256"] = "b" * 64
    assert prove_self_authored_commitment(*case) is None
    case = _source_case()
    _, body, _, _, requirements = case
    other = body[-1]
    citation = _citation({key: other[key] for key in ("source_id", "block_id", "locator")},
                         {other["block_id"]: other})
    requirements[0].update(text=citation["quote"], citations=[citation])
    assert prove_self_authored_commitment(*case) is None


def test_empty_requirement_links_cannot_prove_a_self_authored_commitment():
    case = _source_case()
    case[0]["requirement_refs"].clear()
    assert prove_self_authored_commitment(*case) is None


def test_a_grounded_partial_requirement_cannot_stand_in_for_complete_coverage():
    case = _source_case()
    _, body, _, _, requirements = case
    member = body[7]
    citation = _citation({key: member[key] for key in ("source_id", "block_id", "locator")},
                         {member["block_id"]: member})
    requirements[0].update(text=citation["quote"], citations=[citation])
    assert prove_self_authored_commitment(*case) is None


@pytest.mark.parametrize(("mode", "category"), [("writing", "technical"), ("procedure", "commercial")])
def test_other_linked_routes_are_not_absorbed_even_with_a_whole_fixed_text_requirement(mode, category):
    case = _source_case()
    chapter, _, _, _, requirements = case
    chapter["requirement_refs"].append("separate-obligation")
    requirements.append({**deepcopy(requirements[0]), "requirement_id": "separate-obligation",
                         "response_mode": mode, "category": category})
    assert prove_self_authored_commitment(*case) is None


def test_unread_page_cannot_be_skipped_between_letter_and_next_heading():
    case = _source_case(next_on_same_page=False)
    case[3]["units"][1]["coverage"].update(status="missing_ocr", origin="native")
    assert prove_self_authored_commitment(*case) is None


@pytest.mark.parametrize("status", ["unread", "conflict"])
def test_an_unresolved_n2_format_cannot_be_promoted(status):
    case = _source_case()
    case[0]["status"] = status
    assert prove_self_authored_commitment(*case) is None


def test_filtering_unowned_material_cannot_make_a_following_chapter_adjacent():
    case = _source_case()
    _, body, _, document, _ = case
    document["units"][0]["blocks"].insert(11, {**document["units"][0]["blocks"][11], "kind": "image",
        "block_id": "unowned-image", "locator": "pdf/page[8]/image[0]", "text": ""})
    for block in body[11:]:
        block["unit_ordinal"] += 1
        block["ordinal"] += 1
    assert prove_self_authored_commitment(*case) is None


def _ordinary_chain(tmp_path, *, response_mode="fixed_text"):
    from pathlib import Path

    chapter, body, _, document, _ = _source_case()
    manifest, parsed = fixture(tmp_path)
    original = manifest["sources"][0]
    path = Path(original["path"])
    path.write_text("\n".join(line["text"] for line in body), encoding="utf-8")
    original["sha256"] = file_sha256(path)
    document.update(source_id=original["source_id"], sha256=original["sha256"])
    for unit in document["units"]:
        unit["source_id"] = original["source_id"]
        for line in unit["blocks"]:
            line["source_id"] = original["source_id"]
    parsed["documents"] = [document]

    def candidate(_, __, ___, payload, validate):
        values = {value["block_id"]: value for value in payload["window"]["blocks"]}
        if chapter["content_block_ids"][0] not in values:
            raw = live_candidate(payload, selected(next(iter(values.values()))))
            raw["requirements"] = []
            return validate(raw)
        citation = selected(*(values[key] for key in chapter["content_block_ids"]))
        raw = live_candidate(payload, citation)
        raw["requirements"] = [{"citation": citation, "category": "fixed_table" if response_mode == "fixed_text" else "technical",
                                "response_mode": response_mode, "format_status": "prescribed", "format_title": chapter["title"]}]
        raw["format_chapters"] = [{"title": chapter["title"], "level": 1, "citation": citation,
                                  "content_block_ids": chapter["content_block_ids"], "requirement_indices": [0]}]
        raw["format_status"] = "specified"
        return validate(raw)

    return manifest, parsed, extract_requirements(Context(), parsed, manifest, candidate, {}), body


@pytest.mark.parametrize("native", [False, True])
def test_ordinary_plan_retains_source_quote_and_neutral_editable_signing_fields(tmp_path, native):
    from docx import Document
    from company_bid.pipeline import build_executor

    manifest, parsed, extracted, body = _ordinary_chain(tmp_path)
    frozen = deepcopy((manifest, parsed, extracted))
    context = Context()
    planned = plan_bid(context, extracted, parsed, manifest, no_call, {"native_response_formats": native})
    section, = planned["sections"]
    fixed = section["fixed_content"]
    assert [value["text"] for value in fixed] == [
        "【以下为招标原文。承诺内容待公司逐项核实、确认并签章】",
        *(body[index]["text"] for index in (1, 2)),
        "\n".join(body[index]["text"] for index in (3, 4)),
        "\n".join(body[index]["text"] for index in (5, 6)),
        body[7]["text"],
        "供应商：________________ （盖公章）",
        "授权代表：________________ （签字）",
        "________年________月________日",
    ]
    assert not any(section[key] for key in ("writing_tasks", "fact_refs", "attachment_refs", "table_refs", "native_format"))
    assert set(section["requirement_refs"]) == set(section["nonwriting_requirement_refs"])
    assert planned["issues"][0]["title"] == "自拟承诺逐项核实及签章待办"
    pending, = context.captures["n3-pending-response-bodies"]["items"]
    assert pending["source_requirement"] == extracted["requirements"][0]["text"]
    assert pending["status"] == "pending_manual" and pending["satisfaction_status"] == "not_determined"
    assert pending["issue_id"] == planned["issues"][0]["issue_id"]
    source_refs = {item["source_id"]: item for item in planned["sources"]}
    assert all(body[index]["locator"] in source_refs[fixed[index - 2]["source_refs"][0]]["locator"] for index in (8, 9, 10))
    if native:
        report = context.captures["n3-native-format-plan"]
        row, = report["formats"]
        assert row["status"] == "self_authored_pending_company_confirmation"
        assert row["source_proof_sha256"] == pending["source_proof_sha256"]
        assert report["all_format_paths_accounted"]
        assert [item["block_id"] for item in report["source_ownership"][0]["owners"]] == [
            block["block_id"] for block in body[:11]
        ]
    assert (manifest, parsed, extracted) == frozen

    if native:
        executor = build_executor(tmp_path / "runtime", {"provider": {"mode": "prepared"}})
        run_id = executor.create_run({"prepared": planned})
        state = executor.execute(run_id)
        assert state["status"] == "succeeded", state.get("error_code")
        files = executor.output(run_id)["files"]
        bid = Document(executor.store.root / files["bid_docx"]["path"])
        issue_doc = Document(executor.store.root / files["issues_docx"]["path"])
        text = "\n".join(paragraph.text for paragraph in bid.paragraphs)
        for value in fixed:
            assert value["text"] in text
        assert text.index(fixed[0]["text"]) < text.index(body[2]["text"]) < text.index(fixed[-1]["text"])
        assert body[11]["text"] not in text and body[12]["text"] not in text
        assert "自拟承诺逐项核实及签章待办" in "\n".join(paragraph.text for paragraph in issue_doc.paragraphs)


def test_wrong_writing_route_for_source_commitment_fails_closed(tmp_path):
    manifest, parsed, extracted, _ = _ordinary_chain(tmp_path, response_mode="writing")
    context = Context()
    with pytest.raises(PlanningError, match="REQUIRED_FORMAT_UNRESOLVED"):
        plan_bid(context, extracted, parsed, manifest, no_call, {})
    assert any(item["reason"] == "self_authored_commitment_scope_unresolved"
               for item in context.captures["n3-format-coverage"]["errors"])


def test_native_format_gate_rejects_a_replaced_company_confirmation_label(tmp_path, monkeypatch):
    from company_bid import source_format

    manifest, parsed, extracted, _ = _ordinary_chain(tmp_path)
    original = source_format.recover_source_formats

    def altered(context, sections, *args):
        sections[0]["fixed_content"][0]["text"] = "以下内容已经公司确认。"
        return original(context, sections, *args)

    monkeypatch.setattr(source_format, "recover_source_formats", altered)
    with pytest.raises(PlanningError, match="SELF_AUTHORED_COMMITMENT_CONTENT_SCOPE_INVALID"):
        plan_bid(Context(), extracted, parsed, manifest, no_call, {"native_response_formats": True})
