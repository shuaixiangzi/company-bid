from company_bid.planning import plan_bid
from company_bid.rendering import _render_bid
from company_bid.review_document import render_layered_review
from test_layered_review_document import visible
from test_operator_summary import _package, _summary
from test_planning import Context, add_unit, cite, extract, fixture, no_call, response
from test_review_document import review_package


def _finding(number, predicate, locator, *, risk_type="disqualification_gate", row=None, column=None, **source):
    block_id = f"BLOCK-{number}"
    quote = f"{predicate}。这里是供附录核对的完整来源。"
    return {"finding_id": f"G-{number:03}", "status": "critical_gap", "title": predicate[:20],
            "risk_type": risk_type, "quote": quote, "action": "核对原件及适用条件。",
            "source_block_ids": [block_id], "structured_source": {"criterion": predicate, **source},
            "locations": [{"block_id": block_id, "locator": locator, "page": None, "row": row, "column": column}]}


def test_l1_enumeration_keeps_each_predicate_and_same_appendix_id(tmp_path):
    package = review_package(tmp_path)
    conditions = ("不同投标人的投标文件由同一单位或个人编制",
                  "不同投标人委托同一单位或个人办理投标事宜",
                  "不同投标文件中载明的项目管理成员或联系人员为同一人",
                  "不同投标人的投标保证金从同一单位或个人账户转出")
    findings = [_finding(number, text, f"word/document.xml/body/block[{number}]",
                         basis="enumerated_gate", group="gate", group_title="串通情形", group_number=number + 1)
                for number, text in enumerate(conditions, 1)]
    main, appendix, index = render_layered_review(package, _render_bid(package), high_risk_findings=findings)
    main_text, appendix_text = visible(main), visible(appendix)
    assert index["front_risk_groups"] == [["G-001", "G-002", "G-003"], ["G-004"]]
    for number, (text, finding) in enumerate(zip(conditions, findings), 1):
        ident = finding["finding_id"]
        assert f"□ {ident}" in main_text and f"（{number + 1}）{text}" in main_text
        assert f"{ident}　" in appendix_text and finding["quote"] in appendix_text
    assert "word/document." not in main_text
    assert "正文块2" in main_text


def test_l1_scores_keep_separate_conditions_and_friendly_docx_positions(tmp_path):
    package = review_package(tmp_path)
    findings = [
        _finding(1, "获奖荣誉：提供市级主管部门颁发的荣誉证书", "word/document.xml/body/block[64]",
                 row=3, column=4, risk_type="scoring_criterion", basis="scoring_row", point_value=7,
                 action="核验颁发单位与证书原件"),
        _finding(2, "服务承诺：每项响应得2分", "word/document.xml/table[2]/row[4]/cell[3]/paragraph[0]",
                 risk_type="scoring_criterion", basis="scoring_row", point_value="2分", action="逐项签核承诺"),
        _finding(3, "外封装加盖公章", "word/document.xml/body/paragraph[79]", basis="hard_business"),
    ]
    main, appendix, index = render_layered_review(package, _render_bid(package), high_risk_findings=findings)
    risk = main.tables[0]
    assert index["front_risk_groups"] == [["G-001"], ["G-002"], ["G-003"]]
    assert risk.cell(1, 0).text == "□ G-001 评分 正文块65 第4行第5列"
    assert risk.cell(2, 0).text == "□ G-002 评分 表3 第5行第4列 第1段"
    assert risk.cell(3, 0).text == "□ G-003 否决 第80段"
    assert "7分" in risk.cell(1, 1).text and "证书" in risk.cell(1, 1).text
    assert risk.cell(2, 1).text.count("2分") == 1
    assert "核验颁发单位与证书原件" in risk.cell(1, 1).text
    assert "逐项签核承诺" in risk.cell(2, 1).text
    assert "word/document." not in visible(main)
    assert index["findings"][0]["source_positions"][0]["row"] == 3
    assert findings[0]["quote"] in visible(appendix)


def test_l1_business_completion_deadline_has_its_own_action_beside_rejection_gates(tmp_path):
    package = review_package(tmp_path)
    deadline = "完工期：自开工令发出之日起17个工作日内完成交工验收"
    findings = [
        _finding(1, "逾期递交属无效响应", "pdf/page[2]/line[4]"),
        _finding(2, "提供虚假文件将否决投标", "pdf/page[3]/line[0]"),
        _finding(3, deadline, "pdf/page[6]/table[0]", row=1, column=2,
                 risk_type="business_completion_deadline", basis="hard_business"),
    ]
    for finding, page in zip(findings, (2, 3, 6), strict=True):
        finding["locations"][0]["page"] = page
    main, appendix, _ = render_layered_review(package, _render_bid(package), high_risk_findings=findings,
                                              executive_front=True)
    row, = [row for table in main.tables for row in table.rows if "G-003" in row.cells[0].text]
    assert "商务期限" in row.cells[0].text and "否决" not in row.cells[0].text
    assert "核工期和验收条件" in row.cells[1].text and deadline in row.cells[1].text
    assert all(word not in row.cells[1].text for word in ("废标", "证照", "得分", "承诺"))
    assert findings[2]["quote"] in visible(appendix)


def test_exempt_form_preserves_scope_and_honors_get_separate_work(tmp_path):
    exemption = "如采用电子印章，声明函不需要另行纸质签字、盖章。"
    package = _package(tmp_path,
        (exemption, "qualification", "fixed_text", "声明函"),
        ("本项目应提供类似项目业绩证明。", "qualification", "attachment", "业绩材料"),
        ("获奖荣誉评分：提供获奖证书和颁发机构证明。", "commercial", "attachment", "获奖荣誉评分"),
        ("投标文件应由法定代表人本人签署。", "procedure", "procedure", "递交签署规则"))
    items, _ = _summary(package)
    assert items["performance"]["issue_ids"] == ["M-002"]
    assert items["honors"]["issue_ids"] == ["M-003"]
    assert items["signing"]["issue_ids"] == ["M-001"]
    assert exemption[:-1] in "".join(items["signing"]["next_steps"])
    risk = _finding(1, exemption, "word/document.xml/body/block[1]", risk_type="signing_or_authorization")
    main, _, _ = render_layered_review(package, _render_bid(package), high_risk_findings=[risk])
    main_text = visible(main)
    assert "核对获奖荣誉及评分证明" in main_text
    assert "核免签章范围及填报真实性" in main_text and "按原文核对免签章范围" in main_text
    assert "仅对原文要求签章的位置办理" in main_text and "再完成签章" not in main_text


def test_prescribed_fill_and_explicit_exemption_do_not_get_mandatory_signing(tmp_path):
    manifest, parsed = fixture(tmp_path)
    heading = add_unit(parsed, "H", "一、项目声明书")
    exemption = add_unit(parsed, "E", "声明书无需签字、盖章。")
    blanks = add_unit(parsed, "P", "声明单位：____")
    proof = add_unit(parsed, "T", "业绩证明须提供原合同的首页及签章页。")

    def make(payload):
        formats = [{"title": heading["text"], "level": 1, "citation": cite(heading),
                    "content_block_ids": [exemption["block_id"], blanks["block_id"], proof["block_id"]]}]
        return response(payload, formats=formats)

    ctx = Context()
    extracted = extract(ctx, parsed, manifest, make)
    plan = plan_bid(ctx, extracted, parsed, manifest, no_call, {})
    assert len(plan["issues"]) == 2
    actions = [issue["action"] for issue in plan["issues"]]
    assert any("免签章" in action for action in actions)
    assert any("填写已核实的信息" in action for action in actions)
    assert all("完成签章" not in action for action in actions)
