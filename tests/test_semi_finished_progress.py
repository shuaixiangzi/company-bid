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


def test_office_progress_counts_successful_unique_blocks_and_worksheets(tmp_path):
    run_id, attempt_id = "e" * 32, "f" * 32
    work_id = digest([run_id, attempt_id])[:24]
    snap = _snapshot(run_id, attempt_id)
    primary = "tender-main"
    hidden_sheet_name = "PRIVATE_SHEET"
    write_milestone(tmp_path, run_id, stage=1, work_id=work_id, phase="sdk_running", detail="已清点招标原件",
                    docx_default_source_id=primary, xlsx_default_source_id="book-one",
                    counts={"tender_docx_blocks_total": 7, "tender_main_docx_blocks_total": 4,
                            "tender_xlsx_sheets_total": 3})
    draft_dir = tmp_path / "dsh" / work_id / "draft"
    draft_dir.mkdir(parents=True)
    legacy_events = [
        ("bid_tender_docx", {"source_id": primary}, True),
        ("bid_tender_docx", {"block": 1}, True),
        ("bid_tender_docx", {"offset": 1, "limit": 2}, True),
    ]
    def docx_receipt(source, start, end, total, *, block=None, ok=True):
        progress = dict(source_id=source, start=start, end=end, total=total)
        if block is not None:
            progress["block"] = block
        return {"tool": "bid_tender_docx", "ok": ok, "docx_progress": progress}

    events = [
        docx_receipt("tender-docx-extra", 1, 2, 3),
        docx_receipt("tender-docx-extra", 1, 2, 3),
        docx_receipt(primary, 3, 5, 5, block=1),
        docx_receipt(primary, 0, 3, 5, block=1),
        docx_receipt(primary, 0, 2, 5, block=2),
        docx_receipt(primary, 3, 5, 5, block=2),
        docx_receipt("tender-docx-extra", 0, 4, 4, block=1),
        docx_receipt(primary, 0, 4, 4, block=4, ok=False),
        docx_receipt(primary, 0, 4, 4, block=True),
        {"tool": "bid_tender_docx", "ok": True, "docx_progress": None, "arguments": {"block": 3}},
    ]
    xlsx_events = [
        ("bid_tender_xlsx", {"source_id": "book-one"}, True),
        ("bid_tender_xlsx", {"sheet": hidden_sheet_name}, True),
        ("bid_tender_xlsx", {"source_id": "book-one", "sheet": hidden_sheet_name, "rows_offset": 20}, True),
        ("bid_tender_xlsx", {"source_id": "book-two", "sheet": hidden_sheet_name}, True),
        ("bid_tender_xlsx", {"source_id": "book-two", "sheet": "missing"}, False),
    ]
    recorded = ([{"tool": name, "arguments": args, "ok": ok} for name, args, ok in legacy_events] + events +
                [{"tool": name, "arguments": args, "ok": ok} for name, args, ok in xlsx_events])
    (draft_dir / "tool-events.private.jsonl").write_text("\n".join(map(json.dumps, recorded)), encoding="utf-8")

    live = read_live_progress(tmp_path, run_id, snap, status="running")
    assert live["counts"]["tender_pages_total"] == 0
    assert live["counts"]["tender_docx_blocks_previewed"] == 5
    assert live["counts"]["tender_docx_blocks_read"] == 2
    assert live["counts"]["tender_docx_blocks_total"] == 7
    assert live["counts"]["tender_main_docx_blocks_total"] == 4
    assert live["counts"]["tender_xlsx_sheets_read"] == 2
    assert live["counts"]["tender_xlsx_sheets_total"] == 3
    assert "已核读 XLSX 招标附件 2 张工作表" in live["detail"]
    assert hidden_sheet_name not in json.dumps(live)
    assert primary not in json.dumps(live)

    write_milestone(tmp_path, run_id, stage=5, phase="completed", detail="已发布",
                    counts={"tender_docx_blocks_read": 7, "tender_xlsx_sheets_read": 3})
    done = read_live_progress(tmp_path, run_id, snap, status="succeeded")
    assert done["counts"]["tender_docx_blocks_read"] == 7
    assert done["counts"]["tender_xlsx_sheets_read"] == 3


def test_publish_failure_reason_sanitization_and_hard_count_forwarding(tmp_path):
    import json
    from company_bid.platform import semi_finished_progress as sp
    from company_bid.platform.semi_finished_runner import _read_host_publish_failure

    assert sp.safe_publish_failure_reason("bid 出稿失败：书签重名 ch6") == "bid 出稿失败：书签重名 ch6"
    assert (
        sp.safe_publish_failure_reason("bid 出稿失败：该 DOCX 原表无法安全装配，请核对表格块或外部关系部件")
        == "bid 出稿失败：该 DOCX 原表无法安全装配，请核对表格块或外部关系部件"
    )
    assert (
        sp.safe_publish_failure_reason("bid 出稿失败：DOCX 原表只能填写 fillable_slots，固定文字和合并占位不得改写")
        == "bid 出稿失败：DOCX 原表只能填写 fillable_slots，固定文字和合并占位不得改写"
    )
    assert sp.safe_publish_failure_reason("hard_blocked") == "hard_blocked"
    assert sp.safe_publish_failure_reason("渲染或排版校验异常") == "渲染或排版校验异常"
    assert sp.safe_publish_failure_reason(r"C:\secret\tender.docx") is None
    assert sp.safe_publish_failure_reason("某保密招标项目报价文本") is None
    assert sp.safe_publish_failure_reason("bid 出稿失败：书签重名 ch6\nTraceback") is None

    out_dir = tmp_path / "draft"
    out_dir.mkdir()
    (out_dir / "host-publish-result.private.json").write_text(
        json.dumps({"status": "render_error", "error": "bid 出稿失败：书签重名 ch6"}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert _read_host_publish_failure(out_dir) == ("render_error", "bid 出稿失败：书签重名 ch6")

    (out_dir / "host-publish-result.private.json").write_text(
        json.dumps({"status": "render_error", "error": "泄漏正文或路径 F:\\x"}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert _read_host_publish_failure(out_dir) == ("render_error", "渲染或排版校验异常")

    run_id = "run-phase1-err"
    work_dir = tmp_path / "dsh" / "abcdef0123456789abcdef01"
    (work_dir / "draft").mkdir(parents=True)
    rid = "a" * 64
    (work_dir / "draft" / "tool-events.private.jsonl").write_text(
        json.dumps({
            "time": 1700000001.0,
            "tool": "draft_publish",
            "ok": False,
            "arguments": {},
            "publish_outcome": {"kind": "guardrail_rejected", "review_id": rid, "hard_count": 0, "soft_count": 1},
        }) + "\n",
        encoding="utf-8",
    )
    sp.write_milestone(
        tmp_path, run_id, stage=4, work_id=work_dir.name, phase="failed",
        detail="草稿无红线阻断，但自动保底渲染失败：bid 出稿失败：书签重名 ch6。",
        publish_failure_reason="bid 出稿失败：书签重名 ch6",
    )
    prog = sp.read_live_progress(tmp_path, run_id, status="failed", snapshot={})
    assert prog["publish_failure_reason"] == "bid 出稿失败：书签重名 ch6"
    assert prog["last_publish_outcome"]["hard_count"] == 0
    assert prog["last_publish_outcome"]["soft_count"] == 1


def test_live_progress_and_recalculate_run_cny_resolve_work_id_during_running(tmp_path):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from company_bid.deepseek_pricing import recalculate_run_cny
    from company_bid.platform import semi_finished_progress as sp

    run_id = "25e842deded34bb38e6220c48393a0d4"
    work_id = "ec2548ecdbb1098b0cffa648"
    sess_dir = tmp_path / "dsh" / work_id / "sdk" / "sessions" / "platform-demo"
    sess_dir.mkdir(parents=True)
    off_peak_ms = int(datetime(2026, 12, 7, 13, 35, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
    (sess_dir / "provider-calls.jsonl").write_text(
        json.dumps({
            "phase": "completed",
            "model": "deepseek-flash",
            "started_ms": off_peak_ms,
            "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 500_000, "cache_creation_input_tokens": 0, "output_tokens": 10_000},
        }) + "\n",
        encoding="utf-8",
    )
    sp.write_milestone(
        tmp_path, run_id, stage=3, work_id=work_id, phase="sdk_running",
        detail="正在撰写投标文件",
        counts={"ocr_done": 5, "ocr_cache_hits": 2},
    )

    recalc = recalculate_run_cny(tmp_path, run_id, {})
    assert recalc is not None
    assert recalc["off_peak_calls"] == 1
    assert Decimal(recalc["known_usage_cost_cny"]) == Decimal("0.15")

    live = sp.read_live_progress(tmp_path, run_id, {}, status="running")
    cost = live["live_cost"]
    assert cost is not None
    assert cost["known_usage_calls"] == 1
    assert cost["off_peak_calls"] == 1
    assert cost["ocr_billed_pages"] == 3
    assert Decimal(str(cost["estimated_cost_cny"])) == Decimal("0.15")
    assert Decimal(str(cost["total_cost_cny"])) == Decimal("0.1545")


def test_range_reading_progress_counts_multi_page_and_docx_blocks(tmp_path):
    run_id, attempt_id = "1" * 32, "2" * 32
    work_id = digest([run_id, attempt_id])[:24]
    snap = _snapshot(run_id, attempt_id)
    write_milestone(
        tmp_path, run_id, stage=1, work_id=work_id, phase="sdk_running",
        detail="开始核读",
        counts={"tender_pages_total": 20, "tender_docx_blocks_total": 10},
    )
    draft_dir = tmp_path / "dsh" / work_id / "draft"
    draft_dir.mkdir(parents=True)
    events = [
        {"tool": "bid_tender_page", "arguments": {"page": 1, "end_page": 6}, "ok": True,
         "page_progress": {"start_page": 1, "read_until_page": 4, "pages": [1, 2, 3, 4]}},
        {"tool": "bid_tender_page", "arguments": {"page": 5, "end_page": 7}, "ok": True},
        {"tool": "bid_tender_docx", "arguments": {"block": 1, "end_block": 5}, "ok": True,
         "docx_progress": {"source_id": "main.docx", "start_block": 1, "read_until_block": 5, "full_blocks": [1, 2, 3, 5], "total": 10}},
    ]
    (draft_dir / "tool-events.private.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    live = read_live_progress(tmp_path, run_id, snap, status="running")
    assert live["counts"]["tender_pages_read"] == 7
    assert live["counts"]["tender_docx_blocks_previewed"] == 5
    assert live["counts"]["tender_docx_blocks_read"] == 4

