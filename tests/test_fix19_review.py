import json
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

from company_bid.platform import standalone_bid_audit as standalone
from company_bid.platform.final_bid_ai_review import AiSemanticReviewModelOutput


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, state):
        self._state = state

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT 1 AS has_newer FROM standalone_bid_audits"):
            return _Cursor(None)
        if normalized.startswith("SELECT * FROM standalone_bid_audits"):
            return _Cursor(dict(self._state["row"]))
        if normalized.startswith("UPDATE standalone_bid_audits"):
            record = json.loads(params[0])
            self._state["row"] = {**self._state["row"], "ai_review_json": record}
            self._state["updates"].append(record)
            return _Cursor(dict(self._state["row"]))
        raise AssertionError(f"unexpected SQL: {normalized}")


class _DB:
    def __init__(self, row):
        self.state = {"row": row, "updates": [], "audits": []}

    @contextmanager
    def _transaction(self):
        yield _Conn(self.state)

    def _actor(self, conn, actor_id):
        return {"user_id": actor_id, "username": "reviewer"}

    def _audit(self, conn, event, **kwargs):
        self.state["audits"].append({"event": event, **kwargs})


class _Store:
    def __init__(self, path):
        self._path = path

    def resolve(self, key):
        return self._path


def test_standalone_ai_review_maps_model_contract_and_reuses_completed_cache(tmp_path, monkeypatch):
    source_path = tmp_path / "bid.docx"
    source_path.write_bytes(b"mock-docx-bytes")
    library = SimpleNamespace(store=_Store(source_path))

    row = {
        "audit_id": "audit-1",
        "case_id": "case-1",
        "version_no": 1,
        "uploaded_by": "actor-1",
        "original_filename": "投标文件.docx",
        "source_storage_key": "standalone/bid.docx",
        "source_sha256": "a" * 64,
        "source_size_bytes": source_path.stat().st_size,
        "refreshed_docx_key": None,
        "refreshed_pdf_key": None,
        "wps_status": "skipped",
        "overall_status": "warning",
        "blocker_count": 0,
        "warning_count": 1,
        "info_count": 0,
        "ceiling_wan": None,
        "bid_deadline_date": None,
        "notes": "",
        "proof_audit_json": {"ocr": {"status": "skipped", "recognized_count": 0}},
        "report_json": {"findings": [], "pricing": {}},
        "ai_review_json": None,
        "created_at": datetime.now(timezone.utc),
    }
    db = _DB(row)
    case_row = {
        "title": "测试项目",
        "tender_criteria_json": {
            "reference_digest": "投标人须知：服务期要求为合同签订后30日内完成。\n技术评分标准：需提供实施方案与培训计划。",
        },
        "bid_deadline_date": None,
    }

    monkeypatch.setattr(standalone, "_require_case", lambda *args, **kwargs: case_row)
    monkeypatch.setattr(standalone, "_load_company_context", lambda conn, store: ("测试公司", "", ""))
    monkeypatch.setattr(standalone, "_load_docx_with_rescue", lambda raw, run_wps=False: (object(), None))
    monkeypatch.setattr(
        standalone,
        "_extract_document_view",
        lambda doc: SimpleNamespace(total_chars=160, chapter_order=["第一章"], tables=[]),
    )
    monkeypatch.setattr(
        standalone,
        "_pack_final_bid_digest",
        lambda view, source_format="docx": {
            "chapters_outline": [{"title": "第一章"}],
            "sections": [],
            "key_tables": [],
            "stats": {
                "total_chars": 320,
                "sent_chars": 280,
                "coverage_ratio": 0.875,
                "truncated": False,
                "chapters_total": 1,
                "tables_total": 0,
                "tables_sent": 0,
                "pricing_masked_items": 2,
                "pricing_masked_tables": 1,
            },
        },
    )

    parsed = AiSemanticReviewModelOutput.model_validate(
        {
            "overall_assessment": "服务期表述存在差异，建议经办人结合招标原件人工核对。",
            "risk_level": "medium",
            "dimension_summaries": [
                {
                    "dimension": "commercial_contradictions",
                    "status": "warning",
                    "summary": "服务期条款前后表述需人工复核。",
                }
            ],
            "findings": [
                {
                    "dimension": "commercial_contradictions",
                    "severity": "medium",
                    "title": "服务期表述不一致",
                    "location": "第三章",
                    "evidence_quote": "服务期30日",
                    "tender_reference": "服务期要求",
                    "analysis": "两处表述存在差异，需人工核对。",
                    "suggestion": "请核对招标原件后统一表述。",
                }
            ],
            "coverage_note": "模型仅基于抽样文本提示，不替代人工终审。",
        }
    )
    call_meta = {
        "model": "deepseek-chat",
        "provider": "deepseek",
        "thinking_mode": "enabled",
        "reasoning_effort": "low",
        "duration_ms": 12,
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        "billing_cny": {"actual_cost_cny": "0.001"},
    }
    calls = []

    def fake_call(lib, **kwargs):
        calls.append(kwargs)
        return parsed, call_meta

    monkeypatch.setattr(standalone, "_call_deepseek_once", fake_call)

    result = standalone.run_standalone_bid_ai_review(db, library, "actor-1", "case-1", "audit-1")
    ai_review = result["ai_review"]
    assert ai_review["risk_level"] == "medium"
    assert ai_review["overall_assessment"] == "服务期表述存在差异，建议经办人结合招标原件人工核对。"
    assert ai_review["counts"] == {"total": 1, "high": 0, "medium": 1, "low": 0}
    assert [item["dimension"] for item in ai_review["dimensions"]] == [
        "cross_project_contamination",
        "commercial_contradictions",
        "technical_scoring_coverage",
        "risky_overcommitments",
    ]
    commercial = next(item for item in ai_review["dimensions"] if item["dimension"] == "commercial_contradictions")
    assert commercial["status"] == "warning"
    assert commercial["finding_count"] == 1
    assert ai_review["coverage"]["tender_available"] is True
    assert ai_review["coverage"]["tender_sent_chars"] > 0
    assert ai_review["coverage"]["pricing_masked_items"] == 2
    assert "模型仅基于抽样文本提示" in ai_review["coverage"]["note"]
    assert "不替代" in ai_review["disclaimer"]
    assert result["has_ai_review"] is True
    assert result["ai_review_risk_level"] == "medium"
    assert result["ai_review_cost_cny"] == "0.001"
    assert db.state["updates"][0]["overall_assessment"] == ai_review["overall_assessment"]
    assert db.state["audits"][0]["event"] == "standalone_audit.ai_reviewed"
    assert len(calls) == 1

    cached = standalone.run_standalone_bid_ai_review(db, library, "actor-1", "case-1", "audit-1")
    assert cached["ai_review"] == ai_review
    assert len(calls) == 1
    assert len(db.state["updates"]) == 1
