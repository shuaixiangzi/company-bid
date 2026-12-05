"""Unit tests for safe, non-sensitive semi-finished live progress aggregation."""

from __future__ import annotations

import json
import time

from company_bid.platform.semi_finished_progress import read_live_progress, write_milestone
from company_bid.storage import digest


def _snapshot(run_id: str, attempt_id: str) -> dict:
    return {
        "run_id": run_id,
        "execution_config": {"pipeline": "semi_finished_agent"},
        "nodes": [{"key": "SEMI_FINISHED", "attempts": [{"attempt_id": attempt_id}]}],
    }


def test_queued_and_milestone_progress_without_leaks(tmp_path):
    run_id = "a" * 32
    attempt_id = "b" * 32
    snap = _snapshot(run_id, attempt_id)

    queued = read_live_progress(tmp_path, run_id, snap, status="queued")
    assert queued["stage"] == 1
    assert "队列" in queued["detail"]

    write_milestone(
        tmp_path, run_id, stage=1, work_id=digest([run_id, attempt_id])[:24], phase="ocr",
        detail="正在识别扫描页第 5 页（已完成 4 页，缓存命中 2 页，新识别 2 页）…",
        counts={"tender_pages_total": 100, "project_ocr_total": 43, "ocr_done": 4, "ocr_total": 43, "ocr_cache_hits": 2},
        ocr_source_title="招标附件二.pdf", ocr_page=5,
    )
    ocr = read_live_progress(tmp_path, run_id, snap, status="running")
    assert ocr["stage"] == 1
    assert ocr["counts"]["tender_pages_total"] == 100
    assert ocr["counts"]["project_ocr_total"] == 43
    assert ocr["counts"]["ocr_done"] == 4
    assert ocr["counts"]["ocr_cache_hits"] == 2
    assert "第 5 页" in ocr["detail"]
    assert ocr["ocr_source_title"] == "招标附件二.pdf"
    assert ocr["ocr_page"] == 5

    write_milestone(tmp_path, run_id, stage=1, phase="ocr", detail="校验失败",
                    ocr_source_title=r"F:\private\input.pdf", ocr_page=True)
    failed = read_live_progress(tmp_path, run_id, snap, status="failed")
    assert failed["ocr_source_title"] is None
    assert failed["ocr_page"] is None
    write_milestone(tmp_path, run_id, stage=5, phase="publishing", detail="刷域失败",
                    refresh_error_reason="com_class_not_registered")
    assert read_live_progress(tmp_path, run_id, snap, status="failed")["refresh_error_reason"] == "com_class_not_registered"
    write_milestone(tmp_path, run_id, stage=5, phase="publishing", detail="刷域失败",
                    refresh_error_reason="F:/private/credential")
    assert read_live_progress(tmp_path, run_id, snap, status="failed")["refresh_error_reason"] is None


def test_live_tool_events_advance_stages_and_never_leak_queries_or_text(tmp_path):
    run_id = "c" * 32
    attempt_id = "d" * 32
    work_id = digest([run_id, attempt_id])[:24]
    snap = _snapshot(run_id, attempt_id)
    canary_query = "SECRET_CANARY_TENDER_CLAUSE_999"
    canary_body = "SECRET_CANARY_BID_TEXT_888"

    write_milestone(
        tmp_path, run_id, stage=1, work_id=work_id, phase="sdk_running",
        detail="原件与公司档案已冻结，共 92 页（全部原生可读），正在启动 AI 通读招标要求…",
        counts={"tender_pages_total": 92, "ocr_done": 0, "ocr_total": 0, "ocr_cache_hits": 0},
    )

    draft_dir = tmp_path / "dsh" / work_id / "draft"
    draft_dir.mkdir(parents=True, exist_ok=True)
    res_dir = tmp_path / "dsh" / work_id / "sdk" / "sessions" / "platform-1"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "reservations.jsonl").write_text('{"id":1}\n{"id":2}\n{"id":3}\n', encoding="utf-8")

    now = time.time()
    events = [
        {"time": now + 1, "tool": "bid_tender_search", "arguments": {"query": canary_query}, "ok": True},
        {"time": now + 2, "tool": "bid_tender_page", "arguments": {"page": 11}, "ok": True},
        {"time": now + 3, "tool": "bid_company_search", "arguments": {"query": canary_query}, "ok": True},
        {"time": now + 4, "tool": "draft_write", "arguments": {"doc": "bid", "key": "quote", "blocks": [{"type": "p", "text": canary_body}]}, "ok": True},
        {"time": now + 5, "tool": "draft_write", "arguments": {"doc": "issues", "key": "todo", "blocks": [{"type": "p", "text": canary_body}]}, "ok": True},
        {"time": now + 6, "tool": "draft_publish", "arguments": {"project_title": canary_body}, "ok": False,
         "publish_outcome": {"kind": "guardrail_rejected", "review_id": "a" * 64}},
        {"time": now + 7, "tool": "draft_edit", "arguments": {"doc": "bid", "key": "quote", "edits": [{"before": canary_body, "after": "x"}]}, "ok": True},
        {"time": now + 8, "tool": "draft_publish", "ok": False},
        {"time": now + 9, "tool": "draft_publish", "ok": False,
         "publish_outcome": {"kind": "tool_error", "review_id": canary_body}},
        {"time": now + 10, "tool": "draft_publish", "arguments": {"project_title": canary_body}, "ok": True},
    ]
    # Include a trailing truncated partial line to ensure atomic resilience while writing
    raw_lines = [json.dumps(ev, ensure_ascii=False) for ev in events] + ['{"time": 123, "tool": "partial']
    (draft_dir / "tool-events.private.jsonl").write_text("\n".join(raw_lines), encoding="utf-8")

    live = read_live_progress(tmp_path, run_id, snap, status="running")
    serialized = json.dumps(live, ensure_ascii=False)
    assert canary_query not in serialized
    assert canary_body not in serialized
    assert str(tmp_path) not in serialized
    assert live["stage"] == 4
    assert live["counts"]["model_calls"] == 3
    assert live["counts"]["tender_pages_read"] == 1
    assert live["counts"]["company_searches"] == 1
    assert live["counts"]["bid_chapters"] == 1
    assert live["counts"]["issues_chapters"] == 1
    assert live["counts"]["draft_edits"] == 1
    assert live["counts"]["guardrail_blocks"] == 1
    assert live["counts"]["publish_tool_errors"] == 1
    assert live["counts"]["publish_unclassified_errors"] == 1
    assert live["counts"]["guardrail_passes"] == 1
    assert live["last_publish_outcome"]["kind"] == "passed"
    assert "review_id" not in live["last_publish_outcome"]
    assert "已通过" in live["detail"]
    assert len(live["recent_events"]) >= 4

    cancelled = read_live_progress(tmp_path, run_id, snap, status="cancelled")
    assert cancelled["stage"] == 4
    assert "已取消" in cancelled["detail"]

    write_milestone(tmp_path, run_id, stage=5, work_id=work_id, phase="publishing", detail="正在封装发布两件 Word…")
    publishing = read_live_progress(tmp_path, run_id, snap, status="running")
    assert publishing["stage"] == 5
    assert "封装发布" in publishing["detail"]

    write_milestone(tmp_path, run_id, stage=5, work_id=work_id, phase="failed",
                    detail="WPS 刷域未通过，未发布 Word 文件。", refresh_error_reason="wps_timeout")
    failed = read_live_progress(tmp_path, run_id, snap, status="failed")
    assert failed["refresh_error_reason"] == "wps_timeout"
    assert "WPS 刷域未通过" in failed["detail"]
