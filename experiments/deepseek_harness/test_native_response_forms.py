from types import SimpleNamespace

from experiments.deepseek_harness.guardrail import _check_native_response_forms


def check(pages, grids, chapters, docx_blocks=None):
    source = SimpleNamespace(
        pdf_row={"source_id": "procurement"},
        tender_pages=lambda: (("procurement", number, text) for number, text in pages),
        _page_grids=lambda number, _source: grids.get(number, ()),
        docx_blocks=docx_blocks or {},
    )
    findings = []
    _check_native_response_forms(source, {"bid": chapters}, findings)
    return findings


def heading(text, level=1):
    return {"type": "heading", "level": level, "text": text}


def table(rows, merges=()):
    return {"type": "table", "rows": rows, "merges": merges}


def test_required_native_forms_detect_split_attachment_and_flattened_grid():
    originals = {
        10: [table([["仓储方通行证件粘贴", "运输方通行证件粘贴"]])],
        11: [table([["调度站点", "值守信息", ""], ["班次", "当班主管", "接报渠道"]], [[0, 1, 0, 2]])],
    }
    pages = [(9, "第 三 章\n应答文件编制格式"), (10, "第一章 通行凭证粘贴栏"),
             (11, "2. 运维调度申报表")]
    chapters = [
        ("pass", [heading("第1章 通行凭证粘贴栏"), table([["仓储方正面", "仓储方反面"]]),
                  table([["运输方正面", "运输方反面"]])]),
        ("operations", [heading("2 运维调度申报表"), heading("填写格式", 2),
                        table([["调度站点", ""], ["值守信息", ""], ["班次", ""], ["当班主管", ""], ["接报渠道", ""]])]),
    ]

    findings = check(pages, originals, chapters)

    assert [(row["rule"], row["severity"], row["key"], row["location"]) for row in findings] == [
        ("native_response_form_replaced", "mandatory_submission", "pass", "tender:page:10:table:1"),
        ("native_response_form_replaced", "mandatory_submission", "operations", "tender:page:11:table:1"),
    ]
    assert "1×2、1×2" in findings[0]["issue"]
    assert "2×3" in findings[1]["issue"]


def test_single_column_signature_boxes_preserve_stacked_geometry():
    pages = [(4, "应答文件格式"), (5, "1 维保签章框")]
    source = {5: [table([["值班签章"], [""]])]}
    short = [("sign", [heading("1 维保签章框"), table([["值班签章"]])])]
    exact = [("sign", [heading("1 维保签章框"), table([["值班签章"], [""]])])]

    assert [row["location"] for row in check(pages, source, short)] == ["tender:page:5:table:1"]
    assert check(pages, source, exact) == []


def test_native_form_accepts_authenticated_ref_and_equal_hand_copied_shape():
    originals = {12: [table([["防爆装置记录", "附加照片"]])],
                 13: [table([["检测点位", "检测值"], ["", ""]])]}
    pages = [(11, "报价文件格式"), (12, "1 附图说明"), (13, "三、检测结果表")]
    chapters = [
        ("proof", [heading("第1章 附图说明"), {"type": "source_table", "page": 12, "table": 1, "fills": []},
                   table([["补充材料", "说明"]])]),
        ("results", [heading("三、检测结果表（原件格式）"), table([["检测点位", "检测值"], ["", ""], ["", ""]])]),
    ]

    assert check(pages, originals, chapters) == []


def test_wrong_source_table_does_not_clear_reordered_headers_and_scans_do_not_trigger():
    originals = {
        4: [table([["装车区域", "禁行时段"]])],
        6: [table([["时段", "当班负责人", "移交情况"], ["", "", ""]])],
        9: [table([["供应商账户", "监护人"]])],
    }
    pages = [(3, "第二章 调度人员要求"), (4, "1 交通安排"),
             (5, "第三章 投标文件格式"), (6, "2 值班交接表"), (7, "3 纸质签字扫描件"),
             (8, "第四章 合同条件"), (9, "1 交通安排")]
    chapters = [
        ("unrelated", [heading("1 交通安排"), table([["调度组", "现行安排"]])]),
        ("handover", [heading("2 值班交接表"), {"type": "source_table", "page": 9, "table": 1, "fills": []},
                      table([["时段", "移交情况", "当班负责人"], ["", "", ""]])]),
        ("scan", [heading("3 纸质签字扫描件"), table([["签字"]])]),
    ]

    findings = check(pages, originals, chapters)

    assert [row["location"] for row in findings] == ["tender:page:6:table:1"]


def test_issued_form_must_correspond_when_other_handwritten_tables_are_present():
    original = table([["高级冷库铭牌", "漏电监测仪表"], ["", ""]])
    pages = [(20, "第七部分 申请文件格式"), (21, "1 铭牌及仪表图片表")]
    chapters = [("photos", [heading("1 铭牌及仪表图片表"), table([["随附图说明", "图示"]]),
                            {"type": "issued_form", "source_id": "procurement-form"}])]

    assert check(pages, {21: [original]}, chapters, {"procurement-form": [original]}) == []
    assert len(check(pages, {21: [original]}, chapters, {"procurement-form": [table([["另一份原表"]])]})) == 1


def test_expanded_list_form_accepts_shifted_total_merge_and_rejects_unmerged_total():
    original = table(
        [["序号", "费用项", "金额", "备注"], ["1", "", "", ""], ["合计", "", "", ""]],
        merges=[[2, 0, 2, 1]],
    )
    pages = [(15, "第三章 投标文件格式"), (16, "4 分项报价表")]
    expanded_rows = [["序号", "费用项", "金额", "备注"], ["1", "甲", "10", ""], ["2", "乙", "20", ""],
                     ["3", "丙", "30", ""], ["合计", "", "60", ""]]
    preserved = [("price", [heading("4 分项报价表"), table(expanded_rows, merges=[[4, 0, 4, 1]])])]
    missing_merge = [("price", [heading("4 分项报价表"), table(expanded_rows, merges=[])])]

    assert check(pages, {16: [original]}, preserved) == []
    assert [row["rule"] for row in check(pages, {16: [original]}, missing_merge)] == ["native_response_form_replaced"]


def test_split_subchapters_match_native_table_in_child_chapter_and_still_catch_reordered_columns():
    original = table([["序号", "项目名称", "负责人", "发包人", "合同额"], ["1", "", "", "", ""]])
    pages = [
        (30, "第五章 响应文件格式"),
        (39, "7 资格审查材料\n7.1 资质材料：\n7.2 业绩材料：\n响应人业绩统计表"),
    ]
    # Level-2 child chapter holds the preserved 5-column table (or source_table) while level-1 parent holds other tables.
    split_ok_table = [
        ("ch7_qual", [heading("第7章 资格审查材料", 1), heading("7.1 资质材料", 2), table([["证书", "编号"], ["A", "1"]])]),
        ("ch7_perf", [heading("7.2 业绩材料", 2), table([["序号", "项目名称", "负责人", "发包人", "合同额"], ["1", "甲", "王", "乙", "100"]])]),
    ]
    split_ok_source = [
        ("ch7_qual", [heading("第7章 资格审查材料", 1), table([["证书", "编号"], ["A", "1"]])]),
        ("ch7_perf", [heading("7.2 业绩材料", 1), {"type": "source_table", "page": 39, "table": 1, "fills": []}]),
    ]
    split_bad_cols = [
        ("ch7_qual", [heading("第7章 资格审查材料", 1), table([["证书", "编号"], ["A", "1"]])]),
        ("ch7_perf", [heading("7.2 业绩材料", 2), table([["序号", "项目名称", "发包人", "负责人", "合同额"], ["1", "甲", "乙", "王", "100"]])]),
    ]

    assert check(pages, {39: [original]}, split_ok_table) == []
    assert check(pages, {39: [original]}, split_ok_source) == []
    findings = check(pages, {39: [original]}, split_bad_cols)
    assert [(row["rule"], row["key"], row["location"]) for row in findings] == [
        ("native_response_form_replaced", "ch7_perf", "tender:page:39:table:1"),
    ]
