"""Safe, non-sensitive live progress aggregation for semi-finished bid runs.

Only whitelisted structural counters, physical page integers, and fixed stage
labels are exposed. Never reads or returns tender text, company data, prompts,
tool queries, host paths, or credentials.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from ..storage import atomic_json, digest

_FILENAME = "semi-finished-progress.json"
_STAGE_NAMES = {
    1: "原件冻结与审标",
    2: "公司档案匹配",
    3: "两件套正文装配",
    4: "确定性轻护栏",
    5: "不可变原子发布",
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


def write_milestone(
    store_root: Path,
    run_id: str,
    *,
    stage: int,
    detail: str,
    work_id: str | None = None,
    phase: str | None = None,
    counts: dict | None = None,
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
        payload = {
            "schema_version": 1,
            "stage": int(stage),
            "phase": phase or existing.get("phase") or "running",
            "detail": detail,
            "work_id": work_id or existing.get("work_id"),
            "counts": merged_counts,
            "milestones": events,
            "updated_at": now,
        }
        atomic_json(path, payload)
    except Exception:
        # Progress telemetry must never fail or interrupt a real run.
        return


def _count_reservations(work_dir: Path) -> int:
    sessions = work_dir / "sdk" / "sessions"
    if not sessions.is_dir():
        return 0
    total = 0
    try:
        for res_file in sessions.glob("*/reservations.jsonl"):
            with res_file.open("r", encoding="utf-8", errors="ignore") as handle:
                total += sum(1 for line in handle if line.strip())
    except OSError:
        return total
    return total


def _parse_tool_events(work_dir: Path) -> dict:
    events_file = work_dir / "draft" / "tool-events.private.jsonl"
    stats = {
        "tool_calls": 0,
        "tender_pages_read": set(),
        "last_tender_page": None,
        "tender_searches": 0,
        "company_searches": 0,
        "bid_chapters": set(),
        "issues_chapters": set(),
        "draft_edits": 0,
        "publish_passes": 0,
        "publish_blocks": 0,
        "last_publish_ok": None,
        "last_stage": 1,
        "last_detail": "",
        "last_time": None,
        "feed": [],
    }
    if not events_file.is_file():
        return stats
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

        if tool in {"bid_sources_list", "bid_tender_search", "bid_tender_page", "bid_tender_docx"}:
            if tool == "bid_tender_page" and isinstance(args.get("page"), int) and args["page"] > 0:
                stats["tender_pages_read"].add(args["page"])
                stats["last_tender_page"] = args["page"]
            elif tool == "bid_tender_search":
                stats["tender_searches"] += 1
            read_cnt = len(stats["tender_pages_read"])
            if tool == "bid_tender_docx":
                detail = "正在解析招标随附 Word 附表与字段结构…"
                push(ts, 1, "已读取招标随附 Word 附表")
            elif read_cnt > 0 and stats["last_tender_page"] is not None:
                detail = f"正在通读招标原件：已核读 {read_cnt} 页（刚查看物理第 {stats['last_tender_page']} 页）"
                push(ts, 1, f"核读招标原件（累计 {read_cnt} 页，至第 {stats['last_tender_page']} 页）")
            else:
                detail = f"正在检索招标条款与响应格式（已检索 {max(1, stats['tender_searches'])} 次）"
                push(ts, 1, "检索招标关键条款与响应格式")
            stats["last_stage"] = max(stats["last_stage"], 1)
            stats["last_detail"] = detail

        elif tool.startswith("bid_company_") or tool in {"bid_evidence_read", "bid_archive_search"}:
            stats["company_searches"] += 1
            detail = f"正在匹配公司业绩、人员与资质套包（已检索 {stats['company_searches']} 次）"
            push(ts, 2, f"匹配公司档案套包（累计检索 {stats['company_searches']} 次）")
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
                doc_label = "《待办与风险清单》" if doc == "issues" else "《投标文件》"
                push(ts, 3, f"写入{doc_label}「{ch_label}」（主稿 {len(stats['bid_chapters'])} 章 / 待办 {len(stats['issues_chapters'])} 章）")
            elif tool == "draft_edit":
                stats["draft_edits"] += 1
                ch_label = _safe_chapter_label(doc, key)
                push(ts, 3, f"修订「{ch_label}」（累计修订 {stats['draft_edits']} 次）")
            detail = (
                f"正在装配两件套正文：主稿已落稿 {len(stats['bid_chapters'])} 章、"
                f"待办已落稿 {len(stats['issues_chapters'])} 章"
            )
            stats["last_stage"] = max(stats["last_stage"], 3)
            stats["last_detail"] = detail

        elif tool == "draft_publish":
            if ok:
                stats["publish_passes"] += 1
                stats["last_publish_ok"] = True
                detail = f"确定性轻护栏已通过（第 {stats['publish_passes']} 次校验），等待 AI 收尾并归档两件 Word…"
                push(ts, 4, f"通过确定性轻护栏校验（第 {stats['publish_passes']} 次）")
            else:
                stats["publish_blocks"] += 1
                stats["last_publish_ok"] = False
                detail = f"确定性轻护栏拦截待修正项（第 {stats['publish_blocks']} 次），AI 正在自动回改…"
                push(ts, 4, f"轻护栏发现待修正项（第 {stats['publish_blocks']} 次），进入自动回改")
            stats["last_stage"] = max(stats["last_stage"], 4)
            stats["last_detail"] = detail

        elif tool == "draft_review_findings":
            detail = "正在读取护栏审核明细，定位待修正章节…"
            push(ts, 4, "读取轻护栏明细准备定点修订")
            stats["last_stage"] = max(stats["last_stage"], 4)
            stats["last_detail"] = detail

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
            "detail": "任务已进入队列，等待后台独立 Worker 领取并冻结原件…",
            "counts": {
                "tender_pages_total": 0, "ocr_total": 0, "ocr_done": 0, "ocr_cache_hits": 0,
                "tender_pages_read": 0, "company_searches": 0, "bid_chapters": 0,
                "issues_chapters": 0, "draft_edits": 0, "guardrail_passes": 0,
                "guardrail_blocks": 0, "model_calls": 0, "tool_calls": 0,
            },
            "recent_events": [],
            "updated_at": saved.get("updated_at"),
        }

    saved_stage = int(saved.get("stage") or 1)
    saved_phase = str(saved.get("phase") or "")
    saved_counts = dict(saved.get("counts") or {})
    milestones = list(saved.get("milestones") or [])

    work_dir = _resolve_work_dir(store_root, run_id, snapshot, saved.get("work_id"))
    tool_stats = _parse_tool_events(work_dir) if work_dir is not None else _parse_tool_events(Path("__missing__"))
    model_calls = _count_reservations(work_dir) if work_dir is not None else 0

    stage = saved_stage
    detail = str(saved.get("detail") or "后台 Worker 正在初始化工作区与原件快照…")
    if saved_phase not in {"publishing", "completed"} and tool_stats["tool_calls"] > 0:
        stage = max(stage, tool_stats["last_stage"])
        detail = tool_stats["last_detail"] or detail
    elif saved_phase == "sdk_running" and model_calls > 0 and tool_stats["tool_calls"] == 0:
        stage = max(stage, 1)
        detail = f"AI 正在通读招标原件与编制要求（已交互 {model_calls} 轮）…"

    if status == "succeeded":
        stage = 5
        detail = "两件套正式交付件已通过确定性护栏并原子归档，可直接下载。"
    elif status == "cancelled":
        detail = f"任务已取消（停在阶段 0{stage} · {_STAGE_NAMES.get(stage, '')}）。"
    elif status == "failed" and not detail.startswith("任务已停止"):
        detail = f"执行停在阶段 0{stage} · {_STAGE_NAMES.get(stage, '')}（{detail}）"

    counts = {
        "tender_pages_total": int(saved_counts.get("tender_pages_total", 0)),
        "ocr_total": int(saved_counts.get("ocr_total", 0)),
        "ocr_done": int(saved_counts.get("ocr_done", 0)),
        "ocr_cache_hits": int(saved_counts.get("ocr_cache_hits", 0)),
        "tender_pages_read": len(tool_stats["tender_pages_read"]),
        "company_searches": int(tool_stats["company_searches"]),
        "bid_chapters": len(tool_stats["bid_chapters"]),
        "issues_chapters": len(tool_stats["issues_chapters"]),
        "draft_edits": int(tool_stats["draft_edits"]),
        "guardrail_passes": int(tool_stats["publish_passes"]),
        "guardrail_blocks": int(tool_stats["publish_blocks"]),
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
        "updated_at": tool_stats["last_time"] or saved.get("updated_at"),
    }
