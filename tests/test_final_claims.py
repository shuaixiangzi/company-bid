"""Small regression tests for non-degradable final claims, source edits, and quotes."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"))
import guardrail


def _loaded(rows=None, *, authorizations=(), tender_pages=()):
    return SimpleNamespace(
        authorizations=list(authorizations),
        tender_pages=lambda: list(tender_pages),
        docx_rows={}, docx_blocks={}, xlsx_rows={}, xlsx_sheets={},
        tender_table=lambda page, table: {"rows": [list(row) for row in (rows or [])]},
    )


def test_explicit_overreach_claim_rules_are_hard_and_not_degradable():
    rules = (
        "overreach_qualification", "overreach_score", "overreach_self_score_cell",
        "overreach_qual_status_cell", "unapproved_identity", "unapproved_delivery_commitment",
        "unapproved_quote", "unverified_current_credit",
    )
    for rule in rules:
        assert guardrail.rule_tier(rule) == "hard"
        assert guardrail.summarize_tiers([{"rule": rule}])["degradable"] is False


def test_source_table_cell_edit_checks_full_replaced_cell_but_not_unchanged_original():
    docs = {"bid": [("form", [
        {"type": "source_table", "page": 1, "table": 1,
         "cell_edits": [[1, 0, "____。", "已完全满足"]]},
    ])]}
    findings = []
    guardrail._check_overreach(
        docs, tender_compact="", auth_compact="", findings=findings,
        loaded_knowledge=_loaded([["字段", "内容"], ["我公司资格条件____。", ""]]),
    )
    assert any(f["rule"] == "overreach_qualification" for f in findings)

    original = {"bid": [("form", [
        {"type": "source_table", "page": 1, "table": 1,
         "cell_edits": [[1, 0, "备注____。", "备注已补充"]]},
    ])]}
    findings = []
    guardrail._check_overreach(
        original, tender_compact="", auth_compact="", findings=findings,
        loaded_knowledge=_loaded([["说明", "值"], ["我公司资格条件已完全满足，备注____。", ""]]),
    )
    assert not any(f["rule"] == "overreach_qualification" for f in findings)


def test_source_table_self_score_fill_is_hard_cell_claim():
    docs = {"bid": [("score", [
        {"type": "source_table", "page": 1, "table": 1, "fills": [[1, 1, "6"]]},
    ])]}
    findings = []
    guardrail._check_overreach(
        docs, tender_compact="", auth_compact="", findings=findings,
        loaded_knowledge=_loaded([["评分项", "自我评分"], ["企业业绩", ""]]),
    )
    assert any(f["rule"] == "overreach_self_score_cell" for f in findings)


def test_unauthorized_quote_and_delivery_need_authorization_or_tender_basis():
    docs = {"bid": [("quote", [{"type": "table", "rows": [
        ["投标总价（元）", "650000"],
        ["承诺交货期", "3个工作日"],
    ]}])]}

    def findings_for(loaded):
        findings = []
        guardrail._check_overreach(docs, tender_compact="", auth_compact="", findings=findings,
                                   loaded_knowledge=loaded)
        return [f for f in findings if f["rule"] in {"unapproved_quote", "unapproved_delivery_commitment"}]

    blocked = findings_for(_loaded())
    assert {f["rule"] for f in blocked} == {"unapproved_quote", "unapproved_delivery_commitment"}
    assert not findings_for(_loaded(authorizations=[
        {"statement": "本项目投标总价确定为650000元，承诺交货期3个工作日。"},
    ]))
    assert not findings_for(_loaded(tender_pages=[
        ("T1", 1, "本项目投标总价为650000元，交货期为3个工作日。"),
    ]))


def test_limits_history_scores_and_pending_fields_are_not_quote_claims():
    docs = {"bid": [
        ("form", [{"type": "table", "rows": [
            ["最高投标限价（元）", "650000"],
            ["类似业绩合同金额（元）", "650000"],
            ["评分标准（满分）", "30"],
        ]}]),
        ("note", [
            {"type": "p", "text": "历史项目投标报价650000元，评标办法满分30分。"},
            {"type": "p", "text": "投标总价：【待办-P1：经办填写投标总价】。承诺交货期：【待办-P3：经办确认】。"},
        ]),
    ]}
    findings = []
    guardrail._check_overreach(docs, tender_compact="", auth_compact="", findings=findings,
                               loaded_knowledge=_loaded())
    assert not [f for f in findings if f["rule"] in {"unapproved_quote", "unapproved_delivery_commitment"}]


def _xlsx_loaded(rows):
    return SimpleNamespace(
        authorizations=[], tender_pages=lambda: [], docx_rows={}, docx_blocks={},
        xlsx_rows={"X1": {"role": "tender"}},
        xlsx_sheets={"X1": [{"name": "需求清单", "rows": rows}]},
        tender_table=lambda page, table: {"rows": []},
    )


def _xlsx_row(index, values):
    return {"row": index, "cells": [
        {"column": column, "value": value}
        for column, value in enumerate(values, 1) if value is not None
    ]}


def test_official_xlsx_column_header_authorizes_same_column_service_period():
    docs = {"bid": [("form", [{"type": "table", "rows": [
        ["项目", "服务期限"],
        ["响应", "300天"],
    ]}])]}

    def commercial(loaded):
        findings = []
        guardrail._check_overreach(docs, tender_compact="", auth_compact="", findings=findings,
                                   loaded_knowledge=loaded)
        return [f for f in findings if f["rule"] in {"unapproved_quote", "unapproved_delivery_commitment"}]

    assert not commercial(_xlsx_loaded([
        _xlsx_row(1, ["序号", "服务期限"]),
        _xlsx_row(2, ["1", "300天"]),
    ]))
    assert commercial(_xlsx_loaded([
        _xlsx_row(1, ["服务期限", "备注"]),
        _xlsx_row(2, ["质保期", "300天"]),
    ]))
    limits = {"bid": [("quote", [{"type": "table", "rows": [["投标总价（元）", "650000"]]}])]}
    findings = []
    guardrail._check_overreach(limits, tender_compact="", auth_compact="", findings=findings,
                               loaded_knowledge=_xlsx_loaded([
        _xlsx_row(1, ["最高投标限价（元）", "类似业绩合同金额（元）"]),
        _xlsx_row(2, ["650000", "650000"]),
    ]))
    assert any(f["rule"] == "unapproved_quote" for f in findings)


def test_evaluation_navigation_score_value_is_not_a_quote_claim():
    docs = {"bid": [
        ("nav", [{"type": "table", "rows": [
            ["评审项目", "评审依据", "分值", "对应页码"],
            ["总报价", "依公式", "40", "[[link:price|报价表]] 第 [[page:price]] 页"],
        ]}]),
        ("nav2", [{"type": "table", "rows": [
            ["评审项目", "分值"],
            ["总报价", "40"],
        ]}]),
    ]}
    findings = []
    guardrail._check_overreach(docs, tender_compact="", auth_compact="", findings=findings,
                               loaded_knowledge=_loaded())
    assert not [f for f in findings if f["rule"] in {"unapproved_quote", "unapproved_delivery_commitment"}]


def test_percentages_and_tax_rates_are_never_quote_amounts():
    docs = {"bid": [
        ("letter", [{"type": "p", "text": "投标报价：人民币    元（增值税 9 %，税率9%）。"}]),
        ("form", [{"type": "table", "rows": [["投标总价（元）", "增值税 9 %；税率9%"]]}]),
    ]}
    findings = []
    guardrail._check_overreach(docs, tender_compact="", auth_compact="", findings=findings,
                               loaded_knowledge=_loaded())
    assert not [f for f in findings if f["rule"] == "unapproved_quote"]
    assert guardrail._quote_amount_claims("9 % 90% 9.5% 1,000 %", allow_bare=True) == []

    docs_with_quote = {"bid": [("quote", [{"type": "table", "rows": [
        ["投标总价（元）", "650000元，增值税 9 %，税率9%"],
    ]}])]}
    findings = []
    guardrail._check_overreach(docs_with_quote, tender_compact="", auth_compact="", findings=findings,
                               loaded_knowledge=_loaded())
    quotes = [f for f in findings if f["rule"] == "unapproved_quote"]
    assert len(quotes) == 1 and quotes[0]["matched"] == "650000元"
