"""Synthetic preflight tests for source_table fill/cell_edits validation."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "experiments" / "deepseek_harness"
if str(HARNESS) not in sys.path:
    sys.path.append(str(HARNESS))

import guardrail  # noqa: E402


class _FakeKnowledge:
    def __init__(self, *, docx_tables=None, pdf_tables=None):
        self.docx_rows = {"docx-1": {"title": "招标文件", "role": "tender"}}
        self.docx_blocks = {"docx-1": []}
        self.main_row = {"source_id": "pdf-1"}
        self._docx_tables = docx_tables or {}
        self._pdf_tables = pdf_tables or {}

    def docx_table_block(self, source_id, block):
        return self._docx_tables[(source_id, block)]

    def tender_table(self, page, table, **locator):
        return self._pdf_tables[(page, table)]


def _check(knowledge, blocks):
    findings: list[dict] = []
    guardrail._check_docx_response_tables(knowledge, {"bid": [("pricing", blocks)]}, findings)
    return findings


def test_docx_source_table_rejects_fixed_unit_edit_as_hard_finding():
    knowledge = _FakeKnowledge(docx_tables={
        ("docx-1", 7): {
            "rows": [["项目", "金额"], ["报价", "100万元"]],
            "fillable_slots": [],
        },
    })
    findings = _check(knowledge, [{
        "type": "source_table", "source_id": "docx-1", "block": 7,
        "cell_edits": [[1, 1, "万元", "元"]],
    }])
    assert [item["rule"] for item in findings] == ["docx_source_table_invalid"]
    assert guardrail.rule_tier(findings[0]["rule"]) == "hard"


def test_docx_source_table_edit_groups_ops_on_original_cell_not_serial_after():
    knowledge = _FakeKnowledge(docx_tables={
        ("docx-1", 7): {
            "rows": [["项目", "金额"], ["报价", "____万元"]],
            "fillable_slots": [],
        },
    })
    findings = _check(knowledge, [{
        "type": "source_table", "source_id": "docx-1", "block": 7,
        "cell_edits": [[1, 1, "____", "100"], [1, 1, "100", "200"]],
    }])
    assert [item["rule"] for item in findings] == ["docx_source_table_invalid"]


def test_docx_source_table_accepts_fillable_slot_fill_and_original_cell_edit():
    knowledge = _FakeKnowledge(docx_tables={
        ("docx-1", 7): {
            "rows": [["项目", "金额"], ["", "____万元"]],
            "fillable_slots": [{"row": 1, "column": 0}],
        },
    })
    findings = _check(knowledge, [{
        "type": "source_table", "source_id": "docx-1", "block": 7,
        "fills": [[1, 0, "报价"]],
        "cell_edits": [[1, 1, "____", "100"]],
    }])
    assert findings == []


def test_pdf_source_table_rejects_fixed_unit_edit_as_hard_finding():
    knowledge = _FakeKnowledge(pdf_tables={
        (2, 1): {"rows": [["项目", "金额"], ["报价", "100万元"]]},
    })
    findings = _check(knowledge, [{
        "type": "source_table", "page": 2, "table": 1,
        "cell_edits": [[1, 1, "万元", "元"]],
    }])
    assert [item["rule"] for item in findings] == ["pdf_source_table_invalid"]
    assert findings[0]["doc"] == "bid" and findings[0]["key"] == "pricing"
    assert guardrail.rule_tier(findings[0]["rule"]) == "hard"


def test_pdf_source_table_rejects_fill_on_nonempty_original_cell():
    knowledge = _FakeKnowledge(pdf_tables={
        (2, 1): {"rows": [["项目", "金额"], ["报价", "100万元"]]},
    })
    findings = _check(knowledge, [{
        "type": "source_table", "page": 2, "table": 1,
        "fills": [[1, 1, "200元"]],
    }])
    assert [item["rule"] for item in findings] == ["pdf_source_table_invalid"]


def test_pdf_source_table_accepts_blank_fill_and_original_cell_placeholder_edit():
    knowledge = _FakeKnowledge(pdf_tables={
        (2, 1): {"rows": [["项目", "金额"], ["", "____万元"]]},
    })
    findings = _check(knowledge, [{
        "type": "source_table", "page": 2, "table": 1,
        "fills": [[1, 0, "报价"]],
        "cell_edits": [[1, 1, "____", "100"]],
    }])
    assert findings == []


def test_pdf_source_table_groups_edits_on_original_cell_and_skips_without_requests():
    knowledge = _FakeKnowledge(pdf_tables={
        (2, 1): {"rows": [["项目", "金额"], ["报价", "____万元"]]},
    })
    findings = _check(knowledge, [{
        "type": "source_table", "page": 2, "table": 1,
        "cell_edits": [[1, 1, "____", "100"], [1, 1, "100", "200"]],
    }])
    assert [item["rule"] for item in findings] == ["pdf_source_table_invalid"]

    skipped = _check(_FakeKnowledge(), [{
        "type": "source_table", "page": 99, "table": 99,
        "append_rows": [["只追加原表行"]],
    }])
    assert skipped == []


def test_docx_source_table_edit_error_does_not_also_report_missing_native_form(monkeypatch):
    knowledge = _FakeKnowledge(docx_tables={
        ("docx-1", 7): {
            "rows": [["项目", "金额"], ["报价", "100万元"]],
            "fillable_slots": [],
        },
    })
    monkeypatch.setattr(
        guardrail, "word_response_tables", lambda _knowledge: [("docx-1", 7), ("docx-1", 8)]
    )
    findings = _check(knowledge, [{
        "type": "source_table", "source_id": "docx-1", "block": 7,
        "cell_edits": [[1, 1, "万元", "元"]],
    }])
    assert [item["rule"] for item in findings] == [
        "docx_source_table_invalid", "missing_native_docx_response_form",
    ]
    assert findings[1]["source_id"] == "docx-1" and findings[1]["blocks"] == [8]
