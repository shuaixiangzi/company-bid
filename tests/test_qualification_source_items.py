"""Source-only N2 qualification coverage inventory regressions."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

import pytest

from company_bid.pdf_running_chrome import FOOTER_STATUS, HEADER_STATUS, source_safe_skips
from company_bid.qualification_source_items import qualification_items
from company_bid.source_item_review import discover_source_items


def _source(*pages):
    units = []
    for page, descriptions in enumerate(pages, 1):
        blocks = []
        for ordinal, description in enumerate(descriptions):
            content = {"text": description} if isinstance(description, str) else description
            kind = content.get("kind", "paragraph")
            blocks.append({"block_id": f"B{page}.{ordinal}", "kind": kind, "origin": "native",
                           "locator": f"pdf/page[{page}]/{'table' if kind == 'table' else 'line'}[{ordinal}]",
                           "bbox": [50, 70 + ordinal * 25, 450, 80 + ordinal * 25], **content})
        units.append({"page": page, "coverage": {"status": "read"}, "blocks": blocks})
    return {"documents": [{"role": "tender", "source_id": "tender", "units": units}]}


def _footer(number):
    return {"text": str(number), "bbox": [290, 790, 302, 802]}


def _table(rows, **fields):
    return {"kind": "table", "rows": rows, **fields}


def _compact(text):
    return re.sub(r"\s+", "", text)


def _verify_refs(source, items):
    blocks = {block["block_id"]: (unit.get("page"), block) for doc in source["documents"]
              for unit in doc["units"] for block in unit["blocks"]}
    for item in items:
        for text, references in (("text", "refs"), ("condition", "condition_refs"), ("title", "section_refs")):
            if text not in item:
                continue
            snippets = []
            for ref in item[references]:
                page, block = blocks[ref["block_id"]]
                assert page == ref["page"]
                if "row" in ref:
                    value = block["rows"][ref["row"]][ref["col"]]
                else:
                    value = block["text"]
                snippets.append(value[ref["start_char"]:ref["end_char"]])
            assert "\n".join(snippets) == item[text]


def test_numbered_requirements_follow_page_boundary_with_original_proof_and_condition():
    source = _source(
        ["3. 供应商资格要求", "3.1 适用人员为现场人员：（1）持有资质和", _footer(12)],
        ["保险证明；（2）如系退休返聘，应提供退休证明。", "3.2 提供财务报告（例外见原章）。",
         "4. 采购文件的获取", _footer(13)],
        ["5. 响应手续", _footer(14)],
    )
    original = deepcopy(source)
    items = qualification_items(source)
    assert source == original
    assert [item["text"] for item in items] == [
        "持有资质和\n保险证明；", "如系退休返聘，应提供退休证明。", "提供财务报告（例外见原章）。",
    ]
    first, retired, finance = items
    assert first["subject"] == retired["subject"] == "现场人员" and finance["subject"] == ""
    assert first["condition"] == retired["condition"] == "适用人员为现场人员："
    assert first["navigation"] == [{"reason": "continuous_numbered_source_across_pages", "pages": [1, 2],
                                    "outcome": "resolved"}]
    _verify_refs(source, items)


def test_qualification_uses_shared_running_chrome_to_preserve_exact_mandatory_span():
    header = {"text": "采购资料通用页眉", "bbox": [220, 30, 320, 43]}
    footer = lambda page: {"text": f"第{page}页 / 共3页", "bbox": [250, 790, 340, 802]}
    source = _source(
        [header, "3. 供应商资格要求", "3.1 适用人员为现场人员：（1）持有资质和", footer(1)],
        [header, "保险证明；（2）如系退休返聘，应提供退休证明。", "4. 采购文件的获取", footer(2)],
        [header, "5. 响应手续", footer(3)],
    )
    document = source["documents"][0]
    document.update(format="pdf", page_geometry=[[0, 0, 595, 842]] * 3)
    blocks = {block["block_id"]: {**block, "source_id": document["source_id"], "page": unit["page"]}
              for unit in document["units"] for block in unit["blocks"]}
    skips = source_safe_skips(blocks, [document], readable_source_review=True)
    assert [proof["status"] for proof in skips.values()].count(FOOTER_STATUS) == 3
    assert [proof["status"] for proof in skips.values()].count(HEADER_STATUS) == 3
    strict = qualification_items(source)
    assert any("共3页" in item["text"] for item in strict)
    first, retired = discover_source_items(source, safe_skips=skips)
    assert first["text"] == "持有资质和\n保险证明；"
    assert retired["text"] == "如系退休返聘，应提供退休证明。"
    assert first["navigation"] == [
        {"reason": "continuous_numbered_source_across_pages", "pages": [1, 2], "outcome": "resolved"}]
    assert all(ref["block_id"] not in skips for item in (first, retired)
               for field in ("refs", "condition_refs", "section_refs") for ref in item.get(field, []))
    _verify_refs(source, [first, retired])
    assert document["units"][0]["blocks"][-1]["text"] == "第1页 / 共3页"


def test_move_block_boundaries_without_changing_business_items_or_mix_nested_markers():
    split = _source(["二、投标人资格条件", "拟派人员需提交下列材料：①有",
                     "效证书（例如：①证件照片；②原件影印件）；②工作经历证明。",
                     "三、投标文件的递交"])
    combined = _source(["二、投标人资格条件\r\n拟派人员需提交下列材料：①有效证书"
                        "（例如：①证件照片；②原件影印件）；\r\n②工作经历证明。\r\n三、投标文件的递交"])
    first, second = qualification_items(split), qualification_items(combined)
    assert len(first) == len(second) == 2
    assert [row["item_id"] for row in first] == [row["item_id"] for row in second]
    assert [_compact(row["text"]) for row in first] == [_compact(row["text"]) for row in second]
    assert first[0]["text"].endswith("（例如：①证件照片；②原件影印件）；")
    assert all("navigation" not in row for row in first + second)
    _verify_refs(split, first)
    _verify_refs(combined, second)


def test_missing_page_and_unproven_footer_are_visible_without_certifying_join():
    source = _source(
        ["3. 投标人资格要求", "3.1 必须提交", _footer(12)],
        [],
        ["原件和公章。", "4. 采购文件的获取", _footer(14)],
    )
    source["documents"][0]["units"][1]["coverage"] = {"status": "failed"}
    [item] = qualification_items(source)
    assert item["text"] == "必须提交\n12\n原件和公章。"
    assert {event["reason"]: event["pages"] for event in item["navigation"]} == {
        "physical_page_gap": [2], "read_coverage_requires_review": [2], "printed_page_number_unproven": [1],
    }
    assert all(event["outcome"] == "uncertain" for event in item["navigation"])
    _verify_refs(source, [item])


def test_numbered_subsections_and_nested_decimal_clauses_preserve_common_terms():
    source = _source([
        "三、响应人资格要求", "１ 基本要求", "供应商须提供注册登记证明。",
        "２ 仅针对以下项目，均须提供企业承诺书。", "2.1 近120日内有一次个人缴费记录。",
        "2.2 需提供企业和项目负责人无失信承诺。", "四、提交时限",
    ])
    items = qualification_items(source)
    assert [item["section"].split()[0] for item in items] == ["1", "2", "2.1", "2.2"]
    assert all(item["subject"] == "" for item in items)
    assert items[2]["condition"] == items[3]["condition"] == "仅针对以下项目，均须提供企业承诺书。"
    _verify_refs(source, items)


def test_table_remark_uses_the_cell_and_ignores_scoring_and_unrelated_notes():
    source = _source([
        "1. 技术负责人评分表", _table([["备注", "技术负责人持证得3分。"]]),
        "2. 项目经理（负责人）基本情况表",
        _table([["姓名", "", ""], ["备\n注", "材料须随表提交：①劳动合同；②近6个月\n社保证明"
                "（如属退休返聘，提供退休证明及返聘协议）；", ""]]),
        "备注：需附人员证书。", "3. 供应商收款账户表", _table([["备注", "需核对账户。"]]),
    ])
    items = qualification_items(source)
    assert [item["kind"] for item in items] == ["qualification_note"] * 3
    assert [item["subject"] for item in items] == ["项目经理"] * 3
    assert {item["title"] for item in items} == {"2. 项目经理（负责人）基本情况表"}
    assert [item["text"] for item in items] == [
        "劳动合同；", "近6个月\n社保证明（如属退休返聘，提供退休证明及返聘协议）；", "需附人员证书。",
    ]
    assert [[(ref["row"], ref["col"]) for ref in item["refs"]] for item in items[:2]] == [[(1, 1)]] * 2
    assert items[0]["condition"] == "材料须随表提交："
    _verify_refs(source, items)


def test_unproven_table_continuation_does_not_assign_next_pages_rows_to_original_person():
    source = _source(
        ["项目负责人基本情况表", _table([["备注", "需提交近6个月"]])],
        [_table([["备注（续）", "个人记录"], ["其他项", "施工工作"]])],
    )
    [item] = qualification_items(source)
    assert item["text"] == "需提交近6个月"
    assert item["navigation"] == [{"reason": "remark_continuation_grid_unproven", "pages": [1, 2],
                                   "outcome": "uncertain"}]
    _verify_refs(source, [item])


@pytest.mark.parametrize("body", [
    ["3.1 人员应提交：①证件；③履历。", "4. 招标文件获取"],
    ["3.1 人员应提交：①证件；②履历。"],
    ["3.1 资质要求", _table([["许可证", "须提交"]]), "4. 招标文件获取"],
])
def test_uncertain_numbering_section_boundary_and_table_scope_are_retained(body):
    source = _source(["3. 投标人资格要求", *body])
    [item] = qualification_items(source)
    assert item["refs"]
    assert any(event["outcome"] == "uncertain" for event in item["navigation"])
    _verify_refs(source, [item])



def _authenticate_n1(runtime, ref):
    artifact_path = (runtime / ref["path"]).resolve()
    assert artifact_path.is_relative_to(runtime.resolve())
    if not artifact_path.is_file():
        pytest.skip("冻结 N1 检查点存于本机受控目录")
    frozen = artifact_path.read_bytes()
    assert len(frozen) == ref["size_bytes"] and sha256(frozen).hexdigest() == ref["sha256"]
    checkpoint = json.loads(frozen)["data"]
    source = checkpoint["parsed"]
    tender = next(doc for doc in source["documents"] if doc["role"] == "tender")
    original = next(doc for doc in checkpoint["manifest"]["sources"] if doc["source_id"] == tender["source_id"])
    assert sha256(Path(original["path"]).read_bytes()).hexdigest() == original["sha256"] == tender["sha256"]
    return source


def test_ignored_heading_does_not_establish_a_qualification_section():
    source = _source(["3. 投标人资格要求", "3.1 须提供有效执照。", "4. 文件获取"])
    unit = source["documents"][0]["units"][0]
    unit["coverage"]["ignored_objects"] = [{"locator": unit["blocks"][0]["locator"], "reason": "illustration"}]
    assert qualification_items(source) == []


def test_frozen_jiuquan_n1_qualification_and_personnel_remarks():
    local = Path(__file__).resolve().parents[1] / ".local"
    plan_path = local / "v78" / "frozen" / "requests.private.local.json"
    if not plan_path.is_file():
        pytest.skip("冻结酒泉 N1 索引存于本机受控目录")
    ref = json.loads(plan_path.read_bytes())["n1_checkpoint"]
    source = _authenticate_n1(local / "v74-second" / "runtime", ref)
    items = qualification_items(source)
    assert len(items) == len({item["item_id"] for item in items}) == 20
    assert all(event["outcome"] != "uncertain" for item in items for event in item.get("navigation", []))
    assert {item["section"].split()[0] for item in items if item["kind"] == "qualification"} == {
        "3.1", "3.2", "3.3", "3.4", "3.5", "3.6",
    }
    [cross_page] = [item for item in items if len({ref["page"] for ref in item["refs"]}) > 1]
    assert {ref["page"] for ref in cross_page["refs"]} == {7, 8}
    assert all(token in _compact(cross_page["text"]) for token in ("需提供截图", "信用中国", "国家企业信用信息公示系统"))
    [remark] = [item for item in items if item["kind"] == "qualification_note" and "退休返聘" in item["text"]]
    assert remark["subject"] == "项目经理"
    assert "项目负责人（项目经理）基本情况表" in remark["title"]
    assert [ref["page"] for ref in remark["section_refs"]] == [30]
    assert [(ref["page"], ref["row"], ref["col"]) for ref in remark["refs"]] == [(30, 9, 1)]
    expected = ("工伤", "失业", "养老", "社保公章", "退休返聘", "退休证明", "返聘劳务合同")
    positions = [_compact(remark["text"]).index(term) for term in expected]
    assert positions == sorted(positions)
    _verify_refs(source, items)


def test_frozen_inspection_n1_qualification_with_chinese_and_decimal_headings():
    local = Path(__file__).resolve().parents[1] / ".local"
    handoff = local / "evidence" / "v74-final-handoff.private.local.json"
    if not handoff.is_file():
        pytest.skip("冻结巡检 N1 索引存于本机受控目录")
    runtime = local / "mixed-diagnostic-runtime"
    run_id = json.loads(handoff.read_bytes())["real_business_run"]
    state_file = runtime / "runs" / run_id / "state.json"
    if not state_file.is_file():
        pytest.skip("本机未保留巡检样本历史 run")
    ref = next(node["output_ref"] for node in json.loads(state_file.read_bytes())["nodes"] if node["key"] == "N1")
    source = _authenticate_n1(runtime, ref)
    items = qualification_items(source)
    assert len(items) == 16
    assert all(item["kind"] == "qualification" and "navigation" not in item for item in items)
    assert [item["section"].split()[0] for item in items if item.get("condition") == "信誉要求："] == [
        "5.1", "5.2", "5.3", "5.4", "5.5",
    ]
    [social_insurance] = [item for item in items if "120日" in _compact(item["text"]) and "社会保险" in item["text"]]
    assert social_insurance["subject"] == "项目负责人" and "至少缴纳过一次" in social_insurance["text"]
    _verify_refs(source, items)
