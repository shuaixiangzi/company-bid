"""Safe, non-sensitive live progress aggregation for semi-finished bid runs.

Exposes structural counters, display titles, physical page integers, and fixed
status labels. Never returns tender text, tool arguments, host paths, or credentials.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from threading import Lock
from unicodedata import category
from pathlib import Path

from ..deepseek_pricing import OCR_PAGE_PRICE_CNY, recalculate_session_cny
from ..storage import atomic_json, digest

_FILENAME = "semi-finished-progress.json"
_REVIEW_ID = re.compile(r"[a-f0-9]{64}")
_REFRESH_ERROR_REASONS = {
    "wps_com_elevated_hkcu_blocked", "com_class_not_registered", "wps_timeout",
    "toc_not_expanded", "field_errors_remaining", "wps_activation_failed",
    "wps_export_failed", "wps_receipt_invalid", "wps_unavailable",
    "wps_remote_unreachable", "wps_remote_unauthorized", "wps_remote_busy",
}
_SAFE_PUBLISH_FAILURE_RE = re.compile(
    r"^(?:hard_blocked|soft_blocked|failed|"
    r"(?:(?:bid|issues)\s*出稿失败[：:])?"
    r"(?:书签重名\s+[A-Za-z0-9_.-]{1,64}"
    r"|本件缺书签\s+[A-Za-z0-9_.,\s-]{1,120}"
    r"|填表坐标超界[：:]\s*\d+\s*,\s*\d+"
    r"|Word ZIP 无效"
    r"|证据组为空"
    r"|该原表含外部部件[，,]需使用原表工具逐表装配"
    r"|该原表样式含外部部件[，,]需使用原表工具逐表装配"
    r"|该 DOCX 原表无法安全装配[，,]请核对表格块或外部关系部件"
    r"|DOCX 原表只能填写 fillable_slots[，,]固定文字和合并占位不得改写"
    r"|DOCX 原表填槽含原文或图表[，,]无法安全写入"
    r"|DOCX 原表 append_rows 列数与数据行模板不一致[，,]或末行含纵向合并无法追加"
    r"|发布回执完整性校验失败"
    r"|缺少冻结来源清单[，,]无法独立核验"
    r"|审查期间草稿或来源已改变[，,]请重新发布当前稿"
    r"|渲染或排版校验异常))$"
)
_STAGE_NAMES = {
    1: "解析招标要求",
    2: "查找公司业绩与资质",
    3: "生成投标文件与待办",
    4: "自动合规核查",
    5: "导出 Word 文件",
}
_SAFE_CHAPTER_LABELS = {
    "cover": "封面",
    "toc": "目录",
    "guide": "编制说明",
    "intro": "编制说明",
    "letter": "响应函",
    "response_letter": "响应函",
    "auth": "授权与身份证明",
    "authorization": "授权委托书",
    "bond": "保证金说明",
    "deposit": "保证金说明",
    "quote": "报价与工程量清单",
    "pricing": "报价与工程量清单",
    "boq": "工程量清单",
    "personnel": "主要人员与设备",
    "team": "主要人员配置",
    "equipment": "主要设备表",
    "qualification": "资格审查资料",
    "qualifications": "资格审查资料",
    "performance": "公司业绩资料",
    "performances": "公司业绩资料",
    "company": "公司基本情况",
    "business": "商务响应",
    "commercial": "商务条款响应",
    "technical": "技术方案占位",
    "forms": "随附表式",
    "other": "其他资料",
    "commitment": "承诺书",
    "todo": "待办与风险清单",
    "checklist": "待办与风险清单",
    "p0": "P0 否决红线",
    "p1": "P1 报价与决策",
    "p2": "P2 补件与签章",
    "p3": "P3 冲突与澄清",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ts_iso(epoch: object) -> str:
    if isinstance(epoch, (int, float)) and epoch > 0:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    return _now_iso()


def _progress_path(store_root: Path, run_id: str) -> Path:
    return Path(store_root) / "runs" / run_id / _FILENAME


def _safe_chapter_label(doc: str, key: object) -> str:
    raw = str(key or "").strip().lower()
    if raw in _SAFE_CHAPTER_LABELS:
        return _SAFE_CHAPTER_LABELS[raw]
    for token, label in _SAFE_CHAPTER_LABELS.items():
        if token in raw:
            return label
    return "待办章节" if doc == "issues" else "主稿章节"


def _safe_source_title(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.match(r"^[A-Za-z]:", value) or any(char in "/\\" or category(char).startswith("C") for char in value):
        return None
    return value[:160] or None


def _positive_page(value):
    return value if type(value) is int and value > 0 else None


def _docx_window(row: dict, args: dict, default_source: str | None, default_total: int) -> dict | None:
    if "docx_progress" in row:
        receipt = row["docx_progress"]
        return receipt if isinstance(receipt, dict) else None
    # Older logs kept only arguments. Reconstruct validated list pages of the
    # frozen default source. They cannot prove that a specific block was read in full.
    source = args.get("source_id", default_source)
    offset, limit, rows_offset = args.get("offset", 0), args.get("limit", 12), args.get("rows_offset", 0)
    if (default_source and source == default_source and default_total > 0 and "block" not in args
            and type(offset) is int and 0 <= offset < default_total
            and type(limit) is int and 1 <= limit <= 60 and type(rows_offset) is int and rows_offset >= 0):
        return {"source_id": source, "start": offset, "end": min(offset + limit, default_total), "total": default_total}
    return None


def _covers_docx_block(windows: set[tuple[int, int]], total: int) -> bool:
    covered = 0
    for start, end in sorted(windows):
        if start > covered:
            return False
        covered = max(covered, end)
    return covered == total


def _safe_refresh_reason(value):
    return value if isinstance(value, str) and value in _REFRESH_ERROR_REASONS else None


def safe_publish_failure_reason(value: object) -> str | None:
    """Allow only fixed status tokens or known structural Word render errors (no tender text or paths)."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 160 or any(ch in "/\\" or category(ch).startswith("C") for ch in cleaned):
        return None
    return cleaned if _SAFE_PUBLISH_FAILURE_RE.fullmatch(cleaned) else None


def write_milestone(
    store_root: Path,
    run_id: str,
    *,
    stage: int,
    detail: str,
    work_id: str | None = None,
    phase: str | None = None,
    counts: dict | None = None,
    docx_default_source_id: str | None = None,
    xlsx_default_source_id: str | None = None,
    ocr_source_title: str | None = None,
    ocr_page: int | None = None,
    refresh_error_reason: str | None = None,
    publish_failure_reason: str | None = None,
    record_event: bool = True,
) -> None:
    """Best-effort atomic write of safe structural progress metadata."""
    try:
        path = _progress_path(store_root, run_id)
        existing = {}
        if path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
        merged_counts = dict(existing.get("counts") or {})
        if counts:
            for key, value in counts.items():
                if isinstance(value, int) and value >= 0:
                    merged_counts[key] = value
        events = list(existing.get("milestones") or [])
        now = _now_iso()
        if record_event and detail:
            if not events or events[-1].get("text") != detail:
                events.append({"time": now, "stage": int(stage), "text": detail})
            else:
                events[-1]["time"] = now
            events = events[-16:]
        current_phase = phase or existing.get("phase") or "running"
        payload = {
            "schema_version": 1,
            "stage": int(stage),
            "phase": current_phase,
            "detail": detail,
            "work_id": work_id or existing.get("work_id"),
            "counts": merged_counts,
            "milestones": events,
            "updated_at": now,
        }
        if current_phase == "ocr":
            payload["ocr_source_title"] = _safe_source_title(
                existing.get("ocr_source_title") if ocr_source_title is None else ocr_source_title)
            payload["ocr_page"] = _positive_page(existing.get("ocr_page") if ocr_page is None else ocr_page)
        for key, value in (("docx_default_source_id", docx_default_source_id),
                           ("xlsx_default_source_id", xlsx_default_source_id)):
            source = existing.get(key) if value is None else value
            if isinstance(source, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", source):
                payload[key] = source
        if safe_reason := _safe_refresh_reason(refresh_error_reason):
            payload["refresh_error_reason"] = safe_reason
        if safe_pub_reason := safe_publish_failure_reason(publish_failure_reason):
            payload["publish_failure_reason"] = safe_pub_reason
        elif current_phase == "failed" and (prev_pub_reason := safe_publish_failure_reason(existing.get("publish_failure_reason"))):
            payload["publish_failure_reason"] = prev_pub_reason
        atomic_json(path, payload)
    except Exception:
        # Progress telemetry must never fail or interrupt a real run.
        return


_WIRE_COST_LOCK = Lock()
_WIRE_COST_CACHE: OrderedDict[tuple[str, int, int], dict | None] = OrderedDict()
_TOOL_EVENTS_LOCK = Lock()
_TOOL_EVENTS_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_PROGRESS_CACHE_LIMIT = 24


def _cached_recalculate_session_cny(wire_file: Path) -> dict | None:
    try:
        stat = wire_file.stat()
    except OSError:
        return None
    key = (str(wire_file), stat.st_mtime_ns, stat.st_size)
    with _WIRE_COST_LOCK:
        if key in _WIRE_COST_CACHE:
            _WIRE_COST_CACHE.move_to_end(key)
            return _WIRE_COST_CACHE[key]
    value = recalculate_session_cny(wire_file)
    with _WIRE_COST_LOCK:
        _WIRE_COST_CACHE[key] = value
        while len(_WIRE_COST_CACHE) > _PROGRESS_CACHE_LIMIT:
            _WIRE_COST_CACHE.popitem(last=False)
    return value


def _read_live_cost(work_dir: Path | None, saved_counts: dict) -> dict | None:
    """Compute safe, real-time discounted RMB accrual from completed wire calls & OCR pages."""
    ocr_done = max(0, int(saved_counts.get("ocr_done", 0)))
    ocr_cache = max(0, int(saved_counts.get("ocr_cache_hits", 0)))
    ocr_billed = max(0, ocr_done - ocr_cache)
    ocr_cny = OCR_PAGE_PRICE_CNY * ocr_billed

    recalc = None
    if work_dir is not None:
        sess_dir = work_dir / "sdk" / "sessions"
        try:
            if sess_dir.is_dir():
                wire_files = sorted(sess_dir.glob("*/provider-calls.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
                if wire_files:
                    recalc = _cached_recalculate_session_cny(wire_files[0])
        except OSError:
            recalc = None

    if recalc is None and ocr_billed == 0:
        return None
    if recalc is None:
        return {
            "currency": "CNY",
            "pricing_basis": "deepseek_official_cny_with_discounts",
            "known_usage_calls": 0,
            "estimated_cost_cny": 0.0,
            "ocr_billed_pages": ocr_billed,
            "ocr_estimated_cny": str(ocr_cny),
            "total_cost_cny": round(float(ocr_cny), 9),
            "peak_list_cost_cny": 0.0,
            "off_peak_saved_cny": 0.0,
            "cache_saved_cny": 0.0,
            "peak_calls": 0,
            "off_peak_calls": 0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "output_tokens": 0,
        }
    model_cny = Decimal(recalc["known_usage_cost_cny"])
    return {
        "currency": "CNY",
        "pricing_source": recalc["pricing_source"],
        "pricing_basis": recalc["pricing_basis"],
        "known_usage_calls": recalc["known_usage_calls"],
        "estimated_cost_cny": round(float(model_cny), 9),
        "ocr_billed_pages": ocr_billed,
        "ocr_estimated_cny": str(ocr_cny),
        "total_cost_cny": round(float(model_cny + ocr_cny), 9),
        "peak_list_cost_cny": round(float(Decimal(recalc["peak_list_cost_cny"])), 9),
        "off_peak_saved_cny": round(float(Decimal(recalc["off_peak_saved_cny"])), 9),
        "cache_saved_cny": round(float(Decimal(recalc["cache_saved_cny"])), 9),
        "peak_calls": recalc["peak_calls"],
        "off_peak_calls": recalc["off_peak_calls"],
        "cache_hit_tokens": recalc["cache_hit_tokens"],
        "cache_miss_tokens": recalc["cache_miss_tokens"],
        "output_tokens": recalc["output_tokens"],
    }


def _count_reservations(work_dir: Path) -> int:
    sessions = work_dir / "sdk" / "sessions"
    total = 0
    try:
        if not sessions.is_dir():
            return 0
        for res_file in sessions.glob("*/reservations.jsonl"):
            with res_file.open("r", encoding="utf-8", errors="ignore") as handle:
                total += sum(1 for line in handle if line.strip())
    except OSError:
        return total
    return total


def _parse_tool_events(work_dir: Path, *, docx_default_source_id: str | None = None, docx_default_total: int = 0,
                       xlsx_default_source_id: str | None = None) -> dict:
    events_file = work_dir / "draft" / "tool-events.private.jsonl"
    stats = {
        "tool_calls": 0,
        "tender_pages_read": set(),
        "tender_docx_blocks_previewed": set(),
        "tender_docx_blocks_read": set(),
        "tender_xlsx_sheets_read": set(),
        "last_tender_page": None,
        "tender_searches": 0,
        "company_searches": 0,
        "bid_chapters": set(),
        "issues_chapters": set(),
        "draft_edits": 0,
        "publish_passes": 0,
        "publish_blocks": 0,
        "publish_tool_errors": 0,
        "publish_unclassified_errors": 0,
        "last_publish_outcome": None,
        "last_stage": 1,
        "last_detail": "",
        "last_time": None,
        "feed": [],
    }
    docx_windows: dict[tuple[str, int], set[tuple[int, int]]] = {}
    try:
        stat = events_file.stat()
    except OSError:
        return stats
    cache_key = (
        str(events_file), stat.st_mtime_ns, stat.st_size,
        docx_default_source_id, docx_default_total, xlsx_default_source_id,
    )
    with _TOOL_EVENTS_LOCK:
        cached = _TOOL_EVENTS_CACHE.get(cache_key)
        if cached is not None:
            _TOOL_EVENTS_CACHE.move_to_end(cache_key)
            return cached
    try:
        lines = events_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return stats

    def push(ts: str, stage: int, text: str) -> None:
        feed = stats["feed"]
        if not feed or feed[-1]["text"] != text:
            feed.append({"time": ts, "stage": stage, "text": text})
        else:
            feed[-1]["time"] = ts

    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        tool = row.get("tool")
        if not isinstance(tool, str):
            continue
        args = row.get("arguments") if isinstance(row.get("arguments"), dict) else {}
        ok = bool(row.get("ok"))
        ts = _ts_iso(row.get("time"))
        stats["tool_calls"] += 1
        stats["last_time"] = ts

        if tool == "bid_tender_map":
            detail = "已获取招标全本结构地图，正在按章节与原表定位核心要求…"
            push(ts, 1, "获取招标全本结构地图与原表导航")
            stats["last_stage"] = max(stats["last_stage"], 1)
            stats["last_detail"] = detail

        elif tool == "bid_tender_docx" and ok:
            receipt = _docx_window(row, args, docx_default_source_id, docx_default_total)
            if receipt is None:
                continue
            source = receipt.get("source_id")
            if not isinstance(source, str) or not source:
                continue
            if "full_blocks" in receipt and isinstance(receipt.get("full_blocks"), list):
                sb = _positive_page(receipt.get("start_block"))
                eb = _positive_page(receipt.get("read_until_block"))
                if sb is not None and eb is not None and sb <= eb:
                    stats["tender_docx_blocks_previewed"].update((source, blk) for blk in range(sb, eb + 1))
                for blk in receipt["full_blocks"]:
                    if _positive_page(blk) is not None:
                        stats["tender_docx_blocks_read"].add((source, blk))
            else:
                start, end, total = (receipt.get(key) for key in ("start", "end", "total"))
                if (any(type(value) is not int for value in (start, end, total))
                        or not 0 <= start <= end <= total):
                    continue
                if "block" not in receipt:
                    stats["tender_docx_blocks_previewed"].update((source, block) for block in range(start + 1, end + 1))
                elif (block := _positive_page(receipt["block"])) is not None:
                    key = (source, block)
                    windows = docx_windows.setdefault(key, set())
                    windows.add((start, end))
                    if _covers_docx_block(windows, total):
                        stats["tender_docx_blocks_read"].add(key)
            previewed = len(stats["tender_docx_blocks_previewed"])
            read = len(stats["tender_docx_blocks_read"])
            detail = f"DOCX 已预览结构 {previewed} 块，已全文核读 {read} 块"
            stats["last_detail"] = detail
            push(ts, 1, detail)

        elif tool == "bid_tender_xlsx" and ok:
            source = args.get("source_id") or xlsx_default_source_id
            sheet = args.get("sheet")
            if isinstance(source, str) and source and isinstance(sheet, str) and sheet:
                stats["tender_xlsx_sheets_read"].add((source, sheet))
            count = len(stats["tender_xlsx_sheets_read"])
            detail = f"已核读 XLSX 招标附件 {count} 张工作表" if count else "正在查看 XLSX 招标附件的工作表目录"
            stats["last_detail"] = detail
            push(ts, 1, detail)

        elif tool in {"bid_sources_list", "bid_tender_search", "bid_tender_page"}:
            if tool == "bid_tender_page":
                page_prog = row.get("page_progress") if ok and isinstance(row.get("page_progress"), dict) else None
                if page_prog and isinstance(page_prog.get("pages"), list):
                    valid_pages = [p for p in page_prog["pages"] if type(p) is int and p > 0]
                    if valid_pages:
                        stats["tender_pages_read"].update(valid_pages)
                        stats["last_tender_page"] = valid_pages[-1]
                elif isinstance(args.get("page"), int) and args["page"] > 0:
                    p_start = args["page"]
                    p_end = args.get("end_page")
                    if ok and type(p_end) is int and p_end >= p_start:
                        capped_end = min(p_end, p_start + 5)
                        stats["tender_pages_read"].update(range(p_start, capped_end + 1))
                        stats["last_tender_page"] = capped_end
                    else:
                        stats["tender_pages_read"].add(p_start)
                        stats["last_tender_page"] = p_start
            elif tool == "bid_tender_search":
                stats["tender_searches"] += 1
            read_cnt = len(stats["tender_pages_read"])
            if read_cnt > 0 and stats["last_tender_page"] is not None:
                detail = f"正在通读招标原件：已核读 {read_cnt} 页（刚查看物理第 {stats['last_tender_page']} 页）"
                push(ts, 1, f"核读招标原件（累计 {read_cnt} 页，至第 {stats['last_tender_page']} 页）")
            else:
                detail = f"正在检索招标条款与响应格式（已检索 {max(1, stats['tender_searches'])} 次）"
                push(ts, 1, "检索招标关键条款与响应格式")
            stats["last_stage"] = max(stats["last_stage"], 1)
            stats["last_detail"] = detail

        elif tool.startswith("bid_company_") or tool in {"bid_evidence_read", "bid_archive_search"}:
            stats["company_searches"] += 1
            detail = f"正在查找匹配的公司业绩、人员与资质（已查找 {stats['company_searches']} 次）"
            push(ts, 2, f"查找公司成套资料（累计 {stats['company_searches']} 次）")
            stats["last_stage"] = max(stats["last_stage"], 2)
            stats["last_detail"] = detail

        elif tool in {"draft_write", "draft_edit", "draft_status"}:
            doc = args.get("doc") if args.get("doc") in {"bid", "issues"} else "bid"
            key = args.get("key")
            if tool == "draft_write" and isinstance(key, str) and key:
                if doc == "bid":
                    stats["bid_chapters"].add(key)
                else:
                    stats["issues_chapters"].add(key)
                ch_label = _safe_chapter_label(doc, key)
                doc_label = "《待办与风险清单》" if doc == "issues" else "《投标文件》初稿"
                push(ts, 3, f"编写{doc_label}「{ch_label}」（初稿 {len(stats['bid_chapters'])} 章 / 待办 {len(stats['issues_chapters'])} 部分）")
            elif tool == "draft_edit":
                stats["draft_edits"] += 1
                ch_label = _safe_chapter_label(doc, key)
                push(ts, 3, f"修改「{ch_label}」（累计修改 {stats['draft_edits']} 次）")
            detail = (
                f"正在编写投标文件初稿与待办清单：初稿已完成 {len(stats['bid_chapters'])} 章、"
                f"待办已完成 {len(stats['issues_chapters'])} 部分"
            )
            stats["last_stage"] = max(stats["last_stage"], 3)
            stats["last_detail"] = detail

        elif tool == "draft_publish":
            outcome = row.get("publish_outcome")
            kind = outcome.get("kind") if isinstance(outcome, dict) else None
            review_id = outcome.get("review_id") if kind == "guardrail_rejected" else None
            if ok:
                stats["publish_passes"] += 1
                stats["last_publish_outcome"] = {"kind": "passed", "time": ts}
                detail = "发稿前自动检查已通过，正在导出最终 Word 文件…"
                push(ts, 4, "通过发稿前自动合规检查")
            elif isinstance(review_id, str) and _REVIEW_ID.fullmatch(review_id):
                stats["publish_blocks"] += 1
                last_out = {"kind": "guardrail_rejected", "review_id": review_id, "time": ts}
                if isinstance(outcome, dict):
                    for count_key in ("hard_count", "soft_count"):
                        val = outcome.get(count_key)
                        if type(val) is int and val >= 0:
                            last_out[count_key] = val
                stats["last_publish_outcome"] = last_out
                detail = f"发稿检查退回（第 {stats['publish_blocks']} 轮），正在修订…"
                push(ts, 4, detail)
            elif kind == "tool_error":
                stats["publish_tool_errors"] += 1
                stats["last_publish_outcome"] = {"kind": "tool_error", "time": ts}
                detail = f"发稿或装配工具报错（累计 {stats['publish_tool_errors']} 次）"
                push(ts, 4, detail)
            else:
                stats["publish_unclassified_errors"] += 1
                stats["last_publish_outcome"] = None
                detail = "发稿未完成，原记录未区分检查退回与工具报错"
                push(ts, 4, detail)
            stats["last_stage"] = max(stats["last_stage"], 4)
            stats["last_detail"] = detail

        elif tool == "draft_review_findings":
            detail = "正在查看待完善明细，定位需要修改的章节…"
            push(ts, 4, "查看检查明细并准备修改")
            stats["last_stage"] = max(stats["last_stage"], 4)
            stats["last_detail"] = detail

        elif tool == "draft_preview":
            detail = "正在核对最终 Word 目录与排版效果…"
            push(ts, 5, "核对交付 Word 排版与目录状态")
            stats["last_stage"] = max(stats["last_stage"], 5)
            stats["last_detail"] = detail

    with _TOOL_EVENTS_LOCK:
        _TOOL_EVENTS_CACHE[cache_key] = stats
        while len(_TOOL_EVENTS_CACHE) > _PROGRESS_CACHE_LIMIT:
            _TOOL_EVENTS_CACHE.popitem(last=False)
    return stats


def _resolve_work_dir(store_root: Path, run_id: str, snapshot: dict, work_id: str | None) -> Path | None:
    if isinstance(work_id, str) and work_id and "/" not in work_id and "\\" not in work_id and ".." not in work_id:
        candidate = Path(store_root) / "dsh" / work_id
        if candidate.is_dir():
            return candidate
    for node in snapshot.get("nodes") or []:
        if node.get("key") == "SEMI_FINISHED" and node.get("attempts"):
            attempt_id = node["attempts"][-1].get("attempt_id")
            if isinstance(attempt_id, str) and attempt_id:
                candidate = Path(store_root) / "dsh" / digest([run_id, attempt_id])[:24]
                if candidate.is_dir():
                    return candidate
    return None


def read_live_progress(store_root: Path, run_id: str, snapshot: dict, *, status: str) -> dict:
    """Build a safe, frontend-ready live progress snapshot for a semi-finished run."""
    saved = {}
    try:
        path = _progress_path(store_root, run_id)
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}

    if status == "queued":
        return {
            "stage": 1,
            "stage_name": _STAGE_NAMES[1],
            "detail": "已加入制作队列，马上开始读取招标文件…",
            "counts": {
                "tender_pages_total": 0, "project_ocr_total": 0, "ocr_total": 0, "ocr_done": 0, "ocr_cache_hits": 0,
                "tender_pages_read": 0, "company_searches": 0, "bid_chapters": 0,
                "tender_docx_blocks_previewed": 0, "tender_docx_blocks_read": 0, "tender_docx_blocks_total": 0,
                "tender_main_docx_blocks_total": 0,
                "tender_xlsx_sheets_read": 0, "tender_xlsx_sheets_total": 0,
                "issues_chapters": 0, "draft_edits": 0, "guardrail_passes": 0,
                "guardrail_blocks": 0, "publish_tool_errors": 0, "publish_unclassified_errors": 0,
                "model_calls": 0, "tool_calls": 0,
            },
            "recent_events": [],
            "updated_at": saved.get("updated_at"),
        }

    saved_stage = int(saved.get("stage") or 1)
    saved_phase = str(saved.get("phase") or "")
    saved_counts = dict(saved.get("counts") or {})
    milestones = list(saved.get("milestones") or [])

    work_dir = _resolve_work_dir(store_root, run_id, snapshot, saved.get("work_id"))
    docx_total = int(saved_counts.get("tender_docx_blocks_total", 0))
    main_docx_total = int(saved_counts.get("tender_main_docx_blocks_total", 0))
    tool_stats = _parse_tool_events(work_dir if work_dir is not None else Path("__missing__"),
                                    docx_default_source_id=saved.get("docx_default_source_id"),
                                    docx_default_total=main_docx_total,
                                    xlsx_default_source_id=saved.get("xlsx_default_source_id"))
    model_calls = _count_reservations(work_dir) if work_dir is not None else 0

    stage = saved_stage
    detail = str(saved.get("detail") or "正在准备招标文件与公司资料…")
    if saved_phase not in {"publishing", "completed", "failed"} and tool_stats["tool_calls"] > 0:
        stage = max(stage, tool_stats["last_stage"])
        detail = tool_stats["last_detail"] or detail
    elif saved_phase == "sdk_running" and model_calls > 0 and tool_stats["tool_calls"] == 0:
        stage = max(stage, 1)
        detail = f"AI 正在通读招标原件与编制要求（已交互 {model_calls} 轮）…"

    if status == "succeeded":
        stage = 5
        detail = "《投标文件》初稿与《待办与风险清单》已生成，可直接下载。"
    elif status == "cancelled":
        detail = f"任务已取消（停在阶段 0{stage} · {_STAGE_NAMES.get(stage, '')}）。"
    elif status == "failed" and not detail.startswith("任务已停止"):
        detail = f"执行停在阶段 0{stage} · {_STAGE_NAMES.get(stage, '')}（{detail}）"

    counts = {
        "tender_pages_total": int(saved_counts.get("tender_pages_total", 0)),
        "project_ocr_total": int(saved_counts.get("project_ocr_total", saved_counts.get("ocr_total", 0))),
        "ocr_total": int(saved_counts.get("ocr_total", 0)),
        "ocr_done": int(saved_counts.get("ocr_done", 0)),
        "ocr_cache_hits": int(saved_counts.get("ocr_cache_hits", 0)),
        "tender_pages_read": len(tool_stats["tender_pages_read"]),
        "tender_docx_blocks_previewed": len(tool_stats["tender_docx_blocks_previewed"]),
        "tender_docx_blocks_read": max(int(saved_counts.get("tender_docx_blocks_read", 0)),
                                       len(tool_stats["tender_docx_blocks_read"])),
        "tender_docx_blocks_total": docx_total,
        "tender_main_docx_blocks_total": main_docx_total,
        "tender_xlsx_sheets_read": max(int(saved_counts.get("tender_xlsx_sheets_read", 0)),
                                       len(tool_stats["tender_xlsx_sheets_read"])),
        "tender_xlsx_sheets_total": int(saved_counts.get("tender_xlsx_sheets_total", 0)),
        "company_searches": int(tool_stats["company_searches"]),
        "bid_chapters": len(tool_stats["bid_chapters"]),
        "issues_chapters": len(tool_stats["issues_chapters"]),
        "draft_edits": int(tool_stats["draft_edits"]),
        "guardrail_passes": int(tool_stats["publish_passes"]),
        "guardrail_blocks": int(tool_stats["publish_blocks"]),
        "publish_tool_errors": int(tool_stats["publish_tool_errors"]),
        "publish_unclassified_errors": int(tool_stats["publish_unclassified_errors"]),
        "model_calls": int(model_calls),
        "tool_calls": int(tool_stats["tool_calls"]),
    }

    combined = []
    for item in milestones + tool_stats["feed"]:
        if isinstance(item, dict) and item.get("text"):
            combined.append({
                "time": str(item.get("time") or ""),
                "stage": int(item.get("stage") or 1),
                "text": str(item["text"]),
            })
    combined.sort(key=lambda item: item["time"])
    deduped = []
    for item in combined:
        if not deduped or deduped[-1]["text"] != item["text"]:
            deduped.append(item)
    recent_events = deduped[-8:]

    return {
        "stage": min(5, max(1, stage)),
        "stage_name": _STAGE_NAMES.get(min(5, max(1, stage)), _STAGE_NAMES[1]),
        "detail": detail,
        "counts": counts,
        "recent_events": recent_events,
        "live_cost": _read_live_cost(work_dir, saved_counts),
        "ocr_source_title": _safe_source_title(saved.get("ocr_source_title")),
        "ocr_page": _positive_page(saved.get("ocr_page")),
        "refresh_error_reason": _safe_refresh_reason(saved.get("refresh_error_reason")),
        "publish_failure_reason": safe_publish_failure_reason(saved.get("publish_failure_reason")),
        "last_publish_outcome": tool_stats["last_publish_outcome"],
        "updated_at": max(tool_stats["last_time"] or "", saved.get("updated_at") or "") or None,
    }
