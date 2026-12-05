import copy
import json

import pytest

from company_bid.material_ocr_quality import (
    SEMI_FINISHED_TENDER_LAYOUT_POLICY, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4,
    SEMI_FINISHED_TENDER_LAYOUT_POLICY_V5,
    MaterialOCRQualityFailure, assess_ocr_response,
)


IDENTITY = {"image_sha256": "1" * 64}


def page(text, finish="stop"):
    return {"page_count": 1, "pages": [{"index": 0, "finish_reason": finish, "text": text}]}


def block(text, box=None, kind="text"):
    return "<｜ref｜>" + kind + "<｜/ref｜><｜box｜>" + json.dumps([box or [10, 20, 900, 950]]) + "<｜/box｜> " + text + "\n"


def assess(text, **kwargs):
    return assess_ocr_response(page(text), width=1200, height=1800, identity=IDENTITY, **kwargs)


def reference(kind, expected, **scope):
    return {"image_sha256": IDENTITY["image_sha256"], "checks": [
        {"field_id": "field-1", "kind": kind, "expected_text": expected, **scope}]}


def table(rows):
    return "<table>" + "".join("<tr>" + "".join("<td>" + cell + "</td>" for cell in row) + "</tr>" for row in rows) + "</table>"


def test_tender_v4_preserves_table_caption_and_note_without_altering_blank_grid():
    rows = "<tr><th>工程量</th><th>报价</th></tr>" + "<tr><td></td><td></td></tr>" * 10
    markup = "<table><caption>工程名称：通用项目</caption>" + rows + "金额不含增值税</table>"
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_TABLE_INVALID"):
        assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY_V3)
    result = assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4)
    [shape] = result["tables"]
    assert shape["caption"] == "工程名称：通用项目\n金额不含增值税"
    assert (shape["row_count"], shape["column_count"]) == (11, 2)
    assert sum(cell["empty_cell"] for cell in shape["cells"]) == 20
    assert result["text"].startswith(shape["caption"] + "\n工程量\t报价")


@pytest.mark.parametrize("markup", [
    "<table>工程表<tr>错位杂文<td>工程量</td></tr></table>",
    "<table>工程表<tr><td>工程量</td></tr>夹在两行间<tr><td>报价</td></tr></table>",
    "<table>工程表<tr><td>工程量</td><td>报价</td></tr><tr><td>残缺</td></tr></table>",
    '<table><caption><img src="https://ignored.test/image"></caption><tr><td>内容</td></tr></table>',
    "<table><caption>转义 &lt;script&gt;</caption><tr><td>内容</td></tr></table>",
    "<table>" + "工程" * 150 + "<tr><td>内容</td></tr></table>",
])
def test_tender_v4_keeps_html_and_table_boundaries_strict(markup):
    with pytest.raises(MaterialOCRQualityFailure, match=r"MATERIAL_OCR_(HTML_UNSAFE|TABLE_INVALID)"):
        assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4)


@pytest.mark.parametrize("missing", [1, 2])
def test_tender_v5_pads_only_missing_trailing_cells_and_preserves_transcribed_values(missing):
    head = ["数量", "价格", "小计", "备注"]
    values = ["36", "1000", "260"][:len(head) - missing]
    markup = table([head, values, ["43", "2", "86", "原有备注"]])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_TABLE_INVALID") as legacy:
        assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY_V4)
    assert legacy.value.details == {"region_index": 0, "table_error_code": "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"}

    result = assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    [shape] = result["tables"]
    row = [shape["cells"][cell] for cell in shape["grid"][1]]
    assert [cell["text"] for cell in row] == values + [""] * missing
    assert not any("padded_trailing_cell" in cell for cell in row[:-missing])
    assert all(cell["empty_cell"] and cell["padded_trailing_cell"] is True for cell in row[-missing:])
    assert result["layout_validation"] == {"policy": SEMI_FINISHED_TENDER_LAYOUT_POLICY_V5, "findings": [
        {"code": "OCR_TABLE_TRAILING_CELLS_PADDED", "region_index": 0, "table_index": 0, "row_index": 1,
         "first_padded_column": len(values), "padded_cell_count": missing, "disposition": "verify_original_image"},
    ]}


@pytest.mark.parametrize("markup, code", [
    (table([["A", "B", "C", "D"], ["36"]]), "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"),
    (table([["A", "B"], ["36", "1000", "260"]]), "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"),
    ("<table><tr><td>A</td><td>B</td><td rowspan='2'>C</td></tr>"
     "<tr><td>36</td></tr></table>", "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"),
    ("<table><tr><td>A</td><td rowspan='2'>B</td><td>C</td></tr>"
     "<tr><td colspan='2'>36</td></tr></table>", "MATERIAL_OCR_TABLE_SPAN_OVERLAP"),
    ("<table><tr><td rowspan='2'>36</td></tr></table>", "MATERIAL_OCR_TABLE_SPAN_INVALID"),
    ("<table><tr><td colspan='41'>36</td></tr></table>", "MATERIAL_OCR_TABLE_SPAN_INVALID"),
    ("<table><tr><td>A</td><td>B</td></tr><tr><td>36</tr></table>", "MATERIAL_OCR_TABLE_INVALID"),
    ("<table><tr><td>A</td><td>B</td></tr><tr><td><input /></td></tr></table>", "MATERIAL_OCR_HTML_UNSAFE"),
    ("<table></table>", "MATERIAL_OCR_TABLE_INVALID"),
])
def test_tender_v5_rejects_gaps_unproven_width_bad_spans_and_damaged_markup(markup, code):
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_TABLE_INVALID") as rejected:
        assess(markup, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    assert rejected.value.details == {"region_index": 0, "table_error_code": code}


def test_regions_preserve_text_and_coordinate_scope_without_invented_word_boxes():
    result = assess(block("证书编号 ABC-0123", [100, 200, 800, 600]))
    assert result["text"] == "证书编号 ABC-0123"
    assert result["lines"][0]["bounding_box"] == [120, 360, 960, 1080]
    assert result["lines"][0]["words"] == []
    assert result["regions"][0]["normalized_boxes"] == [[100, 200, 800, 600]]
    assert result["numeric_validation"]["status"] == "pending_source_check"
    assert not result["numeric_validation"]["source_accuracy_established_for_complete_page"]
    assert result["qualification_result"] == "not_determined"


@pytest.mark.parametrize("finish", ["length", "error", None, ""])
def test_incomplete_response_never_uses_partial_text(finish):
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_OUTPUT_INCOMPLETE"):
        assess_ocr_response(page(block("already readable"), finish), width=10, height=10, identity=IDENTITY)


@pytest.mark.parametrize("change", [
    lambda p: p.update(page_count=2), lambda p: p.update(page_count=True),
    lambda p: p["pages"][0].update(index=1), lambda p: p["pages"][0].update(index=False),
    lambda p: p.update(pages=[]), lambda p: p.update(error={"code": "timeout"}),
])
def test_invalid_page_denominator_or_body_error(change):
    payload = page(block("text"))
    change(payload)
    with pytest.raises(MaterialOCRQualityFailure):
        assess_ocr_response(payload, width=10, height=10, identity=IDENTITY)


@pytest.mark.parametrize("box", [[-1, 0, 5, 5], [0, 0, 1001, 1000], [5, 2, 5, 8],
    [4, 3, 1, 8], [0, False, 7, 8], [0, 0, float("nan"), 8], [0, 0, 5]])
def test_invalid_coordinates_rejected(box):
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_COORDINATES_INVALID"):
        assess(block("text", box))


@pytest.mark.parametrize("raw", ["<｜ref｜>text", "<｜box｜>[[0,0,2,2]]<｜/box｜>",
    "<|ref|>text<|/ref|>", "unlocated prefix" + block("text"), block("ok") + "<｜ref｜>text"])
def test_malformed_or_incomplete_markup_not_stripped_into_success(raw):
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_MARKUP_INVALID"):
        assess(raw)


def test_repeated_empty_coordinates_fail_even_with_stop():
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT") as error:
        assess(block("") * 7)
    assert error.value.details["repeated_region_count"] == 7


def test_repeated_same_short_text_same_region_fails():
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT"):
        assess(block("0") * 5)


def test_repeated_same_image_region_is_not_hidden_as_nontext():
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT"):
        assess(block("", kind="image") * 5)


def test_equal_values_in_different_rows_are_not_a_loop():
    result = assess("".join(block("0", [0, i * 20, 100, i * 20 + 10]) for i in range(30)))
    assert len(result["regions"]) == 30


def test_unbroken_long_phrase_loop_fails_without_coordinates():
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT"):
        assess("this repeated paragraph is a bad output. " * 20)


def test_empty_text_is_unknown_not_original_blank():
    result = assess("")
    assert result["reading_status"] == "ocr_no_text_unresolved"
    assert result["reading_completeness"] == "not_established"


def test_plain_text_can_be_candidate_without_fabricated_geometry():
    result = assess("Amount: 100.25 元")
    assert result["lines"][0]["bounding_box"] is None
    assert result["lines"][0]["words"] == []


def test_table_preserves_merge_and_original_empty_cell_distinction():
    markup = "<table><tr><td>名称</td><td>数量</td><td>金额</td></tr><tr><td rowspan='2'>材料</td><td></td><td>0</td></tr><tr><td>2</td><td>4</td></tr></table>"
    result = assess(block(markup, kind="table"))
    t = result["tables"][0]
    assert t["grid"][1][0] == t["grid"][2][0]
    assert t["cells"][t["grid"][1][1]]["empty_cell"] is True
    assert t["cells"][t["grid"][1][2]]["text"] == "0"
    assert "not_independent_source_blank_confirmation" in t["empty_cells_are"]
    assert all("bounding_box" not in cell for cell in t["cells"])


@pytest.mark.parametrize("markup", [
    "<script>alert(1)</script>", "<img src='https://example.test/a'>", "<!DOCTYPE table><table></table>",
    "<table><tr><td onclick='x'>a</td></tr></table>",
    "<table><tr><td rowspan='99'>a</td></tr></table>",
    "<table><tr><td rowspan='2'>a</td></tr></table>",
    "<table><tr><td>a<td>b</td></tr></table>",
    "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>",
    "<table><tr><td><table><tr><td>a</td></tr></table></td></tr></table>",
    "<table><tr><td>a<!--secret--></td></tr></table>",
    "<table", "<table><tr><td>value", "<td",
])
def test_unsafe_or_malformed_tables_are_not_silently_repaired(markup):
    with pytest.raises(MaterialOCRQualityFailure):
        assess(block(markup, kind="table"))


def test_coordinates_not_counted_as_numeric_text():
    result = assess(block("No numbers here", [123, 234, 567, 890]))
    assert result["numeric_validation"]["inventory"] == []


def test_numeric_units_remain_distinct_and_unverified_without_reference():
    result = assess(block("面积740m²；体积1100m³；报价12.50元"))
    measures = [i for i in result["numeric_validation"]["inventory"] if i["kind"] == "measure"]
    assert {(i["number"], i["unit"]) for i in measures} == {("740", "m2"), ("1100", "m3"), ("12.50", "元")}
    assert all(i["source_status"] == "pending_source_check" for i in measures)


def test_invalid_calendar_date_requires_review_without_repair():
    result = assess(block("有效日期：2026年2月30日"))
    assert result["numeric_validation"]["status"] == "review_required"
    assert result["numeric_validation"]["findings"][0]["code"] == "OCR_DATE_INVALID"
    assert "2026年2月30日" in result["text"]


def test_explicit_arithmetic_is_checked_but_not_source_truth():
    good = assess(block(table([["数量", "单价", "金额"], ["3", "2.50", "7.50"]]), kind="table"))
    assert good["numeric_validation"]["arithmetic_checks"][0]["status"] == "consistent_not_source_verified"
    assert good["numeric_validation"]["status"] == "pending_source_check"
    bad = assess(block(table([["数量", "单价", "金额"], ["3", "2.50", "8.00"]]), kind="table"))
    assert bad["numeric_validation"]["findings"][0]["code"] == "OCR_TABLE_ARITHMETIC_INCONSISTENT"
    assert "8.00" in bad["text"]


def test_blank_quantity_or_unrecognized_headers_never_invent_arithmetic():
    for rows in ([["数量", "单价", "金额"], ["", "0", "0"]], [["A", "B", "C"], ["3", "2", "9"]]):
        result = assess(block(table(rows), kind="table"))
        assert result["numeric_validation"]["arithmetic_checks"] == []


def test_matching_reviewed_measure_covers_only_named_cell():
    ref = reference("measure", "740 m²", table_index=0, row=1, column=1)
    result = assess(block(table([["事项", "备注"], ["恢复", "地砖恢复740m2；其他未知"]]), kind="table"), numeric_reference=ref)
    check = result["numeric_validation"]
    assert check["reviewed_reference_checks"][0]["status"] == "matches_supplied_reviewed_reference_only"
    assert check["status"] == "pending_source_check"
    assert not check["source_accuracy_established_for_complete_page"]


def test_reviewed_area_vs_volume_conflict_fails_visible_without_guessing():
    ref = reference("measure", "740 m²", table_index=0, row=1, column=1)
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_MISMATCH") as error:
        assess(block(table([["事项", "备注"], ["恢复", "地砖恢复740m3"]]), kind="table"), numeric_reference=ref)
    assert error.value.details["field_id"] == "field-1"
    assert "740" not in str(error.value)


def test_correct_value_in_another_cell_does_not_satisfy_reference():
    ref = reference("measure", "740 m²", table_index=0, row=1, column=1)
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_MISMATCH"):
        assess(block(table([["事项", "备注"], ["740m²", "740m3"]]), kind="table"), numeric_reference=ref)


def test_same_value_mixed_units_in_one_scope_requires_narrower_reference():
    ref = reference("measure", "740 m²", region_index=0)
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_AMBIGUOUS"):
        assess(block("面积740m²，其他740m3"), numeric_reference=ref)


def test_reviewed_blank_cell_and_missing_text_are_distinct():
    ref = reference("expected_blank", "", table_index=0, row=1, column=1)
    result = assess(block(table([["项目", "数量"], ["免费", ""]]), kind="table"), numeric_reference=ref)
    assert result["numeric_validation"]["reviewed_reference_checks"][0]["kind"] == "expected_blank"
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_SCOPE_MISSING"):
        assess("", numeric_reference=ref)


@pytest.mark.parametrize("kind,expected,text", [("number", "25.00", "金额 25"),
    ("date", "2026年2月28日", "日期2026-02-28"), ("identifier", "AB-102", "证号AB-102")])
def test_controlled_same_value_reference_formats(kind, expected, text):
    result = assess(block(text), numeric_reference=reference(kind, expected, region_index=0))
    assert len(result["numeric_validation"]["reviewed_reference_checks"]) == 1


@pytest.mark.parametrize("kind,expected,text", [("number", "25", "金额250"),
    ("date", "2026年2月28日", "日期2026-02-27"), ("identifier", "AB-102", "证号AB-1029")])
def test_nearby_digits_not_accepted_as_equal_reference(kind, expected, text):
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_MISMATCH"):
        assess(block(text), numeric_reference=reference(kind, expected, region_index=0))


def test_reference_wrong_source_or_missing_scope_is_rejected():
    ref = reference("number", "25", region_index=0)
    ref["image_sha256"] = "2" * 64
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_INVALID"):
        assess(block("25"), numeric_reference=ref)
    ref = reference("number", "25", region_index=4)
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_SCOPE_MISSING"):
        assess(block("25"), numeric_reference=ref)


def test_input_payload_identity_and_reviewed_reference_not_mutated():
    payload = page(block("25元"))
    identity = copy.deepcopy(IDENTITY)
    ref = reference("number", "25", region_index=0)
    before = copy.deepcopy((payload, identity, ref))
    assess_ocr_response(payload, width=100, height=200, identity=identity, numeric_reference=ref)
    assert (payload, identity, ref) == before


def test_control_character_not_silently_removed():
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_CONTROL_CHARACTER_INVALID"):
        assess("12\x00元")


@pytest.mark.parametrize("kind,box", [("header", [30, 20, 280, 20]), ("footer", [500, 920, 500, 960])])
def test_tender_margin_label_keeps_text_and_raw_box_without_a_position(kind, box):
    body = block(table([["项目", "数量"], ["材料", "3"]]), [100, 200, 900, 800], "table")
    raw = block("第 53 页", box, kind) + body
    result = assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)

    header = result["regions"][0]
    assert header == {"region_index": 0, "kind": kind, "normalized_boxes": [],
                      "raw_normalized_boxes": [box], "bounding_box": None,
                      "position_status": "no_usable_position", "text": "第 53 页"}
    assert result["text"] == "第 53 页\n项目\t数量\n材料\t3"
    assert result["lines"][0]["bounding_box"] is None
    assert result["lines"][0]["position_status"] == "no_usable_position"
    assert result["layout_validation"] == {"policy": SEMI_FINISHED_TENDER_LAYOUT_POLICY, "findings": [
        {"code": "OCR_DECORATIVE_REGION_NO_POSITION", "region_index": 0, "kind": kind,
         "disposition": "transcription_without_position"}]}
    assert result["tables"][0]["bounding_box"] == [120, 360, 1080, 1440]
    assert [cell["text"] for cell in result["tables"][0]["cells"]] == ["项目", "数量", "材料", "3"]
    assert all(item["region_index"] == 1 for item in result["numeric_validation"]["inventory"])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_NUMERIC_REFERENCE_SCOPE_MISSING"):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY,
               numeric_reference=reference("number", "53", region_index=0))


@pytest.mark.parametrize("kind,box,text", [
    ("title", [30, 20, 280, 20], "投标文件"),
    ("text", [30, 20, 280, 20], "递交截止"),
    ("table", [30, 20, 280, 20], "<table><tr><td>3</td></tr></table>"),
    ("header", [30, 400, 280, 400], "误标在正文的页眉"),
    ("footer", [30, 20, 280, 20], "页脚位置错误"),
    ("header", [30, 20, 1001, 20], "超出右边界"),
    ("header", [280, 20, 30, 20], "横向反序"),
    ("header", [30, -1, 280, -1], "纵坐标小于零"),
    ("header", [False, 20, 280, 20], "布尔框"),
    ("header", [30, 20, 280, 20], "多行\n文本"),
    ("header", [30, 20, 280, 20], "<table><tr><td>3</td></tr></table>"),
    ("header", [30, 20, 280, 20], " "),
])
def test_tender_margin_policy_does_not_repair_business_regions_or_invalid_boxes(kind, box, text):
    raw = block(text, box, kind) + block("可读业务正文", [100, 200, 900, 800])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_COORDINATES_INVALID"):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)


def test_tender_margin_labels_cannot_make_empty_business_content_pass():
    raw = block("采购文件", [30, 20, 280, 20], "header") + block("", [100, 200, 900, 800])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_POSITIONED_TEXT_REQUIRED"):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)


def test_tender_margin_labels_do_not_bypass_repetition_check():
    raw = block("采购文件", [30, 20, 280, 20], "header") * 5 + block("可读正文")
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT"):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)


_FORM_HEADERS = ["序号", "姓名", "电话", "职务", "工作年限", "备注"]


@pytest.mark.parametrize("policy", [None, SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2])
def test_historical_policies_still_reject_a_repeated_ten_row_empty_table(policy):
    raw = block(table([_FORM_HEADERS] + [[""] * 6 for _ in range(10)]), kind="table")
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT") as error:
        assess(raw, layout_policy=policy)
    assert error.value.details == {"region_index": 0}


def test_v2_decorative_geometry_and_successful_result_remain_reproducible():
    raw = block("采购文件", [30, 20, 280, 20], "header") + block("有效正文 12")
    old = assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2)
    new = assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    assert old["layout_validation"]["policy"] == "semi-finished-tender-layout.v2"
    assert old["regions"][0]["bounding_box"] is None
    assert {**new, "layout_validation": {**new["layout_validation"], "policy": SEMI_FINISHED_TENDER_LAYOUT_POLICY_V2}} == old


@pytest.mark.parametrize("count", [10, 30, 40])
def test_v3_keeps_the_exact_grid_of_valid_blank_table_rows(count):
    raw = block(table([_FORM_HEADERS] + [[""] * 6 for _ in range(count)]), kind="table")
    result = assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    [grid] = result["tables"]
    assert (grid["row_count"], grid["column_count"]) == (count + 1, 6)
    assert [cell["text"] for cell in grid["cells"][:6]] == _FORM_HEADERS
    assert len(grid["cells"]) == 6 * (count + 1)
    assert all(cell["text"] == "" and cell["empty_cell"] for cell in grid["cells"][6:])
    assert result["repetition_check"]["deduplicated_or_repaired"] is False
    assert result["numeric_validation"]["inventory"] == []


def test_v3_accepts_multiline_blank_cells_and_keeps_empty_page_disposition():
    raw = "<table><tbody>\n" + "<tr>\n<th>&nbsp;</th>\n<td> \n</td>\n</tr >\n" * 12 + "</tbody></table>"
    result = assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    assert result["reading_status"] == "ocr_no_text_unresolved"
    assert result["tables"][0]["row_count"] == 12
    assert result["tables"][0]["column_count"] == 2


@pytest.mark.parametrize("blank_count", [41, 60])
def test_v3_rejects_more_than_forty_blank_rows(blank_count):
    raw = table([_FORM_HEADERS] + [[""] * 6 for _ in range(blank_count)])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT") as error:
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
    assert error.value.details["blank_row_count"] == blank_count


@pytest.mark.parametrize("raw,code", [
    (table([["甲"]] * 8), "MATERIAL_OCR_REPETITIVE_OUTPUT"),
    (table([["甲"], [""]] * 8), "MATERIAL_OCR_REPETITIVE_OUTPUT"),
    (table([["甲" * 200]] * 8), "MATERIAL_OCR_REPETITIVE_OUTPUT"),
    ("连续复制同一段没有独立内容的文字会让整份采购材料难以核实" * 8, "MATERIAL_OCR_REPETITIVE_OUTPUT"),
    ("<table><tr><td>待核字段</td></tr>", "MATERIAL_OCR_TABLE_INVALID"),
    ("<table><tr><td>待核字段<td></tr></table>", "MATERIAL_OCR_TABLE_INVALID"),
    (table([_FORM_HEADERS, [""]]), "MATERIAL_OCR_TABLE_INVALID"),
    (table([_FORM_HEADERS] + [[""] * 6 for _ in range(250)]), "MATERIAL_OCR_TABLE_INVALID"),
    (table([["<span></span>"] * 6] * 10), "MATERIAL_OCR_REPETITIVE_OUTPUT"),
])
def test_v3_still_rejects_nonempty_loops_and_unqualified_table_markup(raw, code):
    with pytest.raises(MaterialOCRQualityFailure, match=code):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)


def test_v3_does_not_exempt_rows_prolonging_nonempty_merged_content():
    raw = ("<table><tr><td rowspan='11'>同一份材料</td>" + "<td>栏目</td>" * 5 + "</tr>"
           + "<tr>" + (("<td></td>" * 5) + "</tr><tr>") * 9 + "<td></td>" * 5 + "</tr></table>")
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_REPETITIVE_OUTPUT"):
        assess(raw, layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)


def test_v3_requires_stop_before_applying_the_blank_table_exception():
    raw = table([_FORM_HEADERS] + [[""] * 6 for _ in range(10)])
    with pytest.raises(MaterialOCRQualityFailure, match="MATERIAL_OCR_OUTPUT_INCOMPLETE"):
        assess_ocr_response(page(raw, "length"), width=100, height=100, identity=IDENTITY,
                            layout_policy=SEMI_FINISHED_TENDER_LAYOUT_POLICY)
