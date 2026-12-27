"""Regression tests for short todo anchors, degraded checklist structure, and empty/missing drafts."""

from __future__ import annotations

from io import BytesIO
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from docx import Document
import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "experiments" / "deepseek_harness"
SRC = ROOT / "src"
for _path in (str(SRC), str(HARNESS)):
    if _path not in sys.path:
        sys.path.append(_path)

import draft  # noqa: E402
import guardrail  # noqa: E402
from company_bid.platform.semi_finished_checklist import extract_priority_details  # noqa: E402


def _blocks_docx(blocks: list[dict]) -> bytes:
    doc = Document()
    for block in blocks:
        kind = block.get("type")
        if kind == "heading":
            doc.add_heading(block.get("text", ""), level=block.get("level", 1))
        elif kind in {"p", "title"}:
            doc.add_paragraph(block.get("text", ""))
        elif kind == "table":
            rows = block.get("rows") or []
            if not rows:
                continue
            table = doc.add_table(rows=len(rows), cols=len(rows[0]))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    table.cell(r, c).text = str(value)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _notice_issues(extra_blocks: list[dict] | None = None) -> list[dict]:
    blocks = [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}]
    blocks.extend(extra_blocks or [])
    return blocks


def test_short_todo_anchor_is_not_satisfied_by_longer_number_or_other_level():
    docs = {
        "bid": [("pricing", [{
            "type": "table",
            "rows": [["事项", "经办标记"], ["投标报价", "【待办-P0-#1】"]],
        }])],
        "issues": [("todo", _notice_issues([
            {"type": "heading", "level": 1, "text": "P2 补件与签章"},
            {"type": "table", "rows": [["序号", "事项"], ["10", "P2-#10 合同签章页补扫说明"]]},
        ]))],
    }
    findings: list[dict] = []
    counts = guardrail._check_todo_markers(docs, findings)
    assert counts["P0"] == 1
    anchor_findings = [item for item in findings if item["rule"] == "unmatched_p0_todo_anchor"]
    assert anchor_findings
    assert anchor_findings[0]["key"] == "pricing"
    assert guardrail.rule_tier(anchor_findings[0]["rule"]) == "soft_high_risk"


def test_unmatched_p0_anchor_is_high_risk_while_other_priorities_stay_warning():
    docs = {
        "bid": [("pricing", [{
            "type": "table",
            "rows": [
                ["事项", "经办标记"],
                ["投标报价", "【待办-P1-#1】"],
                ["工期", "【待办-P2-#2】"],
            ],
        }])],
        "issues": [("todo", _notice_issues())],
    }
    findings: list[dict] = []
    guardrail._check_todo_markers(docs, findings)
    rules = [item["rule"] for item in findings]
    assert rules.count("nonstandard_todo_marker") == 2
    assert not [rule for rule in rules if rule == "unmatched_p0_todo_anchor"]
    assert all(guardrail.rule_tier(rule) == "soft_warning"
               for rule in rules if rule == "nonstandard_todo_marker")


def test_p0_anchor_requires_explained_same_priority_correspondence():
    bid_table = {
        "type": "table",
        "rows": [["事项", "经办标记"], ["投标报价", "【待办-P0-#1】"]],
    }
    p2_issue_blocks = [
        {"type": "heading", "level": 1, "text": "P2 补件与签章"},
        {"type": "table", "rows": [["序号", "事项"], ["1", "合同签章页补扫说明"]]},
        {"type": "p", "text": "【待办-P2-#1：合同签章页补扫说明】"},
        {"type": "p", "text": "【待办-P2：补扫 #1 合同签章页】"},
    ]
    cases = [
        # Isolated numbers / short anchors without explanatory content.
        [("pricing", [bid_table, {"type": "p", "text": "#1"}])],
        [("pricing", [bid_table, {"type": "p", "text": "P0-#1"}])],
        [("pricing", [bid_table, {"type": "p", "text": "【待办-P0-#1】"}])],
        # A complete P2 todo description (even mentioning #1) is not a P0 item.
        [("pricing", [bid_table, {"type": "p", "text": "【待办-P2：补扫 #1 合同签章页】"}])],
        [("pricing", [bid_table, {"type": "p", "text": "表下说明：#1"}])],
    ]
    for bid_chapters in cases:
        findings: list[dict] = []
        guardrail._check_todo_markers(
            {"bid": bid_chapters, "issues": [("todo", _notice_issues())]}, findings)
        hits = [item for item in findings if item["rule"] == "unmatched_p0_todo_anchor"]
        assert hits, bid_chapters
        assert guardrail.rule_tier(hits[0]["rule"]) == "soft_high_risk"

    findings = []
    guardrail._check_todo_markers({
        "bid": [("pricing", [bid_table])],
        "issues": [("todo", _notice_issues(p2_issue_blocks))],
    }, findings)
    hits = [item for item in findings if item["rule"] == "unmatched_p0_todo_anchor"]
    assert hits
    tiers = guardrail.summarize_tiers(findings)
    assert tiers["counts"]["hard"] == 0
    assert any(item["rule"] == "unmatched_p0_todo_anchor" for item in tiers["soft_high_risk"])
    _, blocks = draft._degraded_issues_chapter(tiers)
    level2 = [block["text"] for block in blocks
              if block.get("type") == "heading" and block.get("level") == 2]
    assert any(text.startswith("P0") for text in level2)


def test_short_todo_anchor_accepts_table_footer_and_inline_body_explanation():
    docs = {
        "bid": [("pricing", [
            {"type": "table", "rows": [
                ["事项", "经办标记"],
                ["投标报价", "【待办-P0-#1】"],
                ["工期", "【待办-P0-#2】"],
            ]},
            {"type": "p", "text": "表下说明：#1 请核对投标报价口径并确认最终报价；#2 请核对工期承诺。"},
            {"type": "p", "text": "【待办-P1-#1：核填报价明细并确认报价口径】"},
        ])],
        "issues": [("todo", _notice_issues())],
    }
    findings: list[dict] = []
    counts = guardrail._check_todo_markers(docs, findings)
    assert counts == {"P0": 2, "P1": 1, "P2": 0, "P3": 0}
    assert not [item for item in findings if item["rule"] == "nonstandard_todo_marker"]
    assert not [item for item in findings if item["rule"] == "unmatched_p0_todo_anchor"]


def test_short_todo_anchor_requires_matching_level_checklist_table_numbering():
    def docs_with(issue_blocks: list[dict]) -> dict:
        return {
            "bid": [("pricing", [{
                "type": "table",
                "rows": [["事项", "经办标记"], ["投标报价", "【待办-P0-#1】"]],
            }])],
            "issues": [("todo", _notice_issues(issue_blocks))],
        }

    wrong_level = docs_with([
        {"type": "heading", "level": 1, "text": "P2 补件与签章"},
        {"type": "table", "rows": [["序号", "事项"], ["1", "补签章说明"]]},
    ])
    findings: list[dict] = []
    guardrail._check_todo_markers(wrong_level, findings)
    wrong_hits = [item for item in findings if item["rule"] == "unmatched_p0_todo_anchor"]
    assert wrong_hits
    assert guardrail.rule_tier(wrong_hits[0]["rule"]) == "soft_high_risk"

    matching = docs_with([
        {"type": "heading", "level": 1, "text": "P2 补件与签章"},
        {"type": "table", "rows": [["序号", "事项"], ["1", "补签章说明"]]},
        {"type": "heading", "level": 1, "text": "P0 否决红线"},
        {"type": "table", "rows": [["序号", "事项"], ["1", "投标报价漏项核对"]]},
    ])
    findings = []
    guardrail._check_todo_markers(matching, findings)
    assert not [item for item in findings if item["rule"] == "nonstandard_todo_marker"]


def test_degraded_issues_chapter_has_separate_p0_p2_headings_parseable_by_platform():
    tiers = {
        "soft_high_risk": [{
            "rule": "missing_native_docx_response_form", "key": "form", "location": "block:1",
            "issue": "缺少官方原表", "action": "恢复原表",
        }],
        "soft_warning": [{
            "rule": "review_navigation", "key": "index", "location": "document",
            "issue": "缺少评审索引", "action": "补充索引",
        }],
    }
    key, blocks = draft._degraded_issues_chapter(tiers, existing_keys=("guardrail_unresolved",))
    assert key == "guardrail_unresolved_2"
    level2_headings = [block["text"] for block in blocks
                       if block.get("type") == "heading" and block.get("level") == 2]
    assert any(text.startswith("P0") for text in level2_headings)
    assert any(text.startswith("P2") for text in level2_headings)

    details = extract_priority_details(_blocks_docx(blocks))
    assert details["counts"] == {"P0": 1, "P1": 0, "P2": 1, "P3": 0}
    p0_item = details["sections"]["P0"]["items"][0]
    assert p0_item["fields"][0] == {"label": "规则", "value": "missing_native_docx_response_form"}
    assert details["sections"]["P2"]["items"][0]["fields"][0] == {
        "label": "规则", "value": "review_navigation",
    }


def test_publish_blocks_title_toc_empty_shell_even_when_degraded(monkeypatch):
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
    bid_blocks = [
        {"type": "title", "text": "投标文件"},
        {"type": "toc"},
        {"type": "heading", "level": 1, "text": "第一章 商务响应"},
        {"type": "p", "text": "   "},
    ]
    db.execute("INSERT INTO chapters VALUES(?,?,?,?,?)", (
        "bid", "cover", 1, json.dumps({"blocks": bid_blocks}, ensure_ascii=False), 1,
    ))
    with pytest.raises(ValueError, match="缺少正文"):
        draft._publish(db, {"project_title": "测试项目"}, allow_degraded=True)


def test_publish_missing_issues_generates_p0_item_and_only_degrades_with_warning(monkeypatch, tmp_path):
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    monkeypatch.setenv("DSH_BID_OUTPUT", str(tmp_path / "out"))
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
    bid_blocks = [
        {"type": "title", "text": "投标文件"},
        {"type": "heading", "level": 1, "text": "第一章 商务响应"},
        {"type": "p", "text": "我方按招标文件要求提交商务响应文件。"},
    ]
    db.execute("INSERT INTO chapters VALUES(?,?,?,?,?)", (
        "bid", "body", 1, json.dumps({"blocks": bid_blocks}, ensure_ascii=False), 1,
    ))

    rendered: dict[str, list] = {}

    def fake_binding(title, docs, manifest_path):
        return {
            "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            "content_sha256": draft._digest([title, docs]),
        }

    def fake_review(manifest_path, docs, root, title):
        return {
            "passed": True,
            "version": guardrail.GUARDRAIL_VERSION,
            "mode": "semi_finished",
            "findings": [],
            "findings_signature": guardrail.findings_signature([]),
            "tier_counts": {"hard": 0, "soft_high_risk": 0, "soft_warning": 0},
            "degradable": False,
        }

    def fake_render(role, blocks, path, title, names=None):
        rendered[role] = blocks
        path.write_bytes(("docx:" + role).encode("utf-8"))
        return path

    monkeypatch.setattr(draft, "_release_binding", fake_binding)
    monkeypatch.setattr(draft, "_review_release", fake_review)
    monkeypatch.setattr(draft, "_render", fake_render)

    receipt = draft._publish(db, {"project_title": "测试项目"}, allow_degraded=True)
    assert receipt["guardrail_mode"] == "degraded_with_warnings"
    assert receipt["unresolved_summary"]["tier_counts"]["soft_warning"] == 1
    assert rendered["bid"][0][1] == bid_blocks

    issue_blocks = [block for _, blocks in rendered["issues"] for block in blocks]
    assert any(block.get("type") == "heading" and block.get("level") == 2
               and block.get("text", "").startswith("P0") for block in issue_blocks)
    fallback_blocks = dict(rendered["issues"])["auto_intro"]
    assert any(block.get("type") == "table" for block in fallback_blocks)
    assert any(block.get("text") == guardrail.TODO_CLEAR_NOTICE for block in fallback_blocks)

    details = extract_priority_details(_blocks_docx(issue_blocks))
    assert details["counts"]["P0"] >= 1
    assert details["counts"]["P2"] >= 1
