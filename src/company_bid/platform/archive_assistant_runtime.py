"""Archive chat turn orchestration for the pinned SDK and offline tool driver."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sqlite3
import time
from contextlib import closing, suppress
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from . import archive_assistant_provider as provider
from .archive_assistant_provider import ArchiveAssistantError
from .archive_assistant_sdk import HarnessSdkProcess, runtime_error, sdk_terminal_receipt


_IDS = re.compile(r"[a-f0-9]{32}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_LABELS = {
    "archive_overview": "读取档案概况", "archive_get_company_profile": "读取公司基础档案",
    "archive_search": "检索公司档案", "archive_show_results_card": "展示资料套表卡片",
    "archive_get_group_detail": "核对套包原件",
    "archive_read_page_text": "读取原件页正文",
    "archive_check_protected_pricing": "内网核验加密分项报价",
    "archive_read_protected_pricing_detail": "解密查看分项报价明细",
    "archive_aggregate": "汇总统计公司档案",
    "archive_audit_gaps": "检查档案缺件与有效期", "archive_manage_selection": "调整工作篮",
    "archive_propose_personnel_status": "起草人员状态变更卡",
    "archive_propose_group_action": "起草套包管理变更卡",
    "archive_propose_material_edit": "起草资料信息修改卡",
    "archive_propose_profile_update": "起草基础档案修改卡",
    "intake_inspect_uploads": "预检上传资料",
    "intake_run_ocr_and_draft": "识别资料并整理草案", "intake_update_draft": "更新入库草案", "intake_commit_draft": "写入已确认资料",
    "word_inspect_template": "读取参考 Word 表格", "word_update_template_mapping": "更新参考表映射",
    "word_export_docx": "生成 Word", "archive_export_zip": "打包原件 ZIP",
    "ask_user_question": "等待用户确认",
}
_EVENTS = {"turn/start", "step/start", "tool/call", "tool/result", "assistant/message", "step/end", "turn/end",
           "compaction/start", "compaction/end", "assistant/attempt", "llm/retry", "llm/retry-started"}


class AssistantRuntimeStopped(Exception):
    """The caller explicitly stopped this turn and its process tree."""


@dataclass
class _Question:
    request_id: str
    questions: list[dict]
    wire_id: str | int | None = None
    response: asyncio.Future | None = None
    sdk_request: str | None = None
    resolved: bool = False


@dataclass
class _Turn:
    emit: object
    task: asyncio.Task
    deadline_ms: int
    sdk: HarnessSdkProcess | None = None
    question: _Question | None = None
    scope: str = field(default_factory=lambda: uuid4().hex)
    started: bool = False
    sent: bool = False
    terminal: str | None = None
    opened: dict = field(default_factory=dict)
    tool_count: int = 0
    stopped: bool = False


def _question_payload(params, redact):
    try:
        source = params["questions"]
        request_id = UUID(params["requestId"]).hex
        if not isinstance(source, list) or not 1 <= len(source) <= 8:
            raise ValueError
        questions, ids = [], set()
        for item in source:
            ident = item["id"]
            if not isinstance(ident, str) or not ident or len(ident) > 128 or ident in ids or redact(ident) != ident:
                raise ValueError
            ids.add(ident)
            if not isinstance(item["question"], str) or not 1 <= len(item["question"]) <= 2000:
                raise ValueError
            options = item.get("options") or []
            if not isinstance(options, list) or len(options) > 12:
                raise ValueError
            cleaned = []
            for option in options:
                label = option["label"]
                if not isinstance(label, str) or not label.strip() or len(label) > 200 or redact(label) != label:
                    raise ValueError
                entry = {"label": label}
                if isinstance(option.get("description"), str):
                    entry["description"] = redact(option["description"][:500])
                cleaned.append(entry)
            if len({row["label"] for row in cleaned}) != len(cleaned):
                raise ValueError
            converted = {"id": ident, "question": redact(item["question"]), "options": cleaned, "multiSelect": item.get("multiSelect") is True}
            for field_name, limit in (("header", 150), ("detail", 4000)):
                if isinstance(item.get(field_name), str):
                    converted[field_name] = redact(item[field_name][:limit])
            if isinstance(item.get("intent"), dict) and item["intent"].get("kind") == "approval":
                converted["allow_custom"] = False
            questions.append(converted)
        return request_id, questions
    except (KeyError, AttributeError, TypeError, ValueError):
        raise runtime_error("assistant_question_invalid", "档案助手给出的提问格式无效。") from None


def _answer_payload(question, answer):
    message = "请回答每个问题，并从给定选项或自定义文本中作答。"
    if isinstance(answer, dict) and answer == {"cancelled": True}:
        return answer
    if not isinstance(answer, dict) or set(answer) != {"answers"} or not isinstance(answer["answers"], list):
        raise ArchiveAssistantError(422, "assistant_answer_invalid", message)
    by_id = {item["id"]: item for item in question.questions}
    answers = []
    try:
        for item in answer["answers"]:
            if not isinstance(item, dict) or set(item) - {"id", "selected", "custom"}:
                raise ValueError
            source = by_id.pop(item["id"])
            selected = item.get("selected", [])
            custom = item.get("custom") or ""
            labels = {option["label"] for option in source["options"]}
            if (not isinstance(selected, list) or any(not isinstance(x, str) or x not in labels for x in selected)
                    or len(set(selected)) != len(selected) or not isinstance(custom, str) or len(custom) > 2000
                    or not source["multiSelect"] and len(selected) > 1
                    or custom and source.get("allow_custom") is False or not selected and not custom.strip()):
                raise ValueError
            answers.append({"id": item["id"], "selected": selected, **({"custom": custom} if custom else {})})
        if by_id:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ArchiveAssistantError(422, "assistant_answer_invalid", message) from None
    return {"answers": answers}


def _tool_event(call_id, tool, status, **extra):
    return {"tool_call_id": call_id, "tool": tool, "label": _LABELS[tool], "status": status, **extra}


_CATEGORY_LABELS = {
    "business_license": "营业执照",
    "qualification_certificate": "资质证书",
    "personnel_social_security": "人员与社保",
    "performance_contract": "业绩合同与验收",
    "financial_audit": "财务审计",
    "technical_reference": "技术参考",
    "other": "其他资料",
}
_FLAG_LABELS = {
    "has_contract_stamp": "合同签章页",
    "has_invoice": "发票",
    "has_acceptance": "验收报告",
    "has_award_notice": "中标通知书",
    "has_social_security": "社保证明",
    "has_labor_contract": "劳动合同",
}
_DISPATCH_FILTER_LABELS = {"prefer_available": "可派优先", "available_only": "仅可拟派", "all": "不限在建"}
_EMP_STATUS_LABELS = {"active": "在职", "retired_rehire": "退休返聘", "resigned": "已离职", "unknown": "状态未标注"}
_DISP_STATUS_LABELS = {"available": "可拟派", "assigned": "在建占用", "restricted": "暂不可派", "unknown": "可派未标注"}
_RISK_LABELS = {
    "contract_stamp": "合同签章", "invoice": "发票", "acceptance": "验收",
    "social_security": "社保", "labor_contract": "劳动合同", "expiry": "到期", "dispatch": "在建释放",
}


def _trim(text, limit=160):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _parse_args(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        with suppress(ValueError, TypeError):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
    return {}


def _search_plan_brief(plan):
    if not isinstance(plan, dict):
        return ""
    parts = []
    cats = [_CATEGORY_LABELS.get(c, c) for c in (plan.get("categories") or []) if isinstance(c, str)]
    if cats:
        parts.append("、".join(cats[:2]) + ("等" if len(cats) > 2 else ""))
    kws = [str(k).strip() for k in (plan.get("keywords") or []) if str(k).strip()]
    if kws:
        parts.append(f"关键词“{'、'.join(kws[:3])}{'等' if len(kws) > 3 else ''}”")
    y_from, y_to = plan.get("year_from"), plan.get("year_to")
    if y_from is not None and y_to is not None:
        parts.append(f"{y_from}–{y_to}年")
    elif y_from is not None:
        parts.append(f"{y_from}年起")
    elif y_to is not None:
        parts.append(f"截至{y_to}年")
    if plan.get("min_amount_wan") is not None:
        parts.append(f"≥{plan['min_amount_wan']}万元")
    if plan.get("registered_major"):
        parts.append(f"专业“{plan['registered_major']}”")
    if plan.get("project_manager_name"):
        parts.append(f"项目经理“{plan['project_manager_name']}”")
    flags = [_FLAG_LABELS.get(f, f) for f in (plan.get("require_flags") or []) if isinstance(f, str)]
    if flags:
        parts.append("含" + "、".join(flags[:3]))
    if plan.get("filter_mode") == "strict":
        parts.append("严格模式")
    if plan.get("employment_status") in _EMP_STATUS_LABELS:
        parts.append(_EMP_STATUS_LABELS[plan["employment_status"]])
    if plan.get("dispatch_status") in _DISP_STATUS_LABELS:
        parts.append(_DISP_STATUS_LABELS[plan["dispatch_status"]])
    elif plan.get("dispatch_filter") in _DISPATCH_FILTER_LABELS and (
        "personnel_social_security" in (plan.get("categories") or []) or plan.get("dispatch_filter") != "prefer_available"
    ):
        parts.append(_DISPATCH_FILTER_LABELS[plan["dispatch_filter"]])
    if plan.get("include_resigned"):
        parts.append("含离职档案")
    return _trim(" · ".join(parts), 96)


def _call_summary(tool, raw_args):
    args = _parse_args(raw_args)
    if tool == "archive_search":
        brief = _search_plan_brief(args)
        return f"条件：{brief}" if brief else "检索全部在用档案"
    if tool == "archive_overview":
        return "统计在用档案分类数量与库健康概况"
    if tool == "archive_get_company_profile":
        return "查看公司基础档案字段与核心缺项"
    if tool == "archive_propose_personnel_status":
        items = args.get("items") or []
        return f"整理 {len(items)} 位人员的状态变更确认卡（待确认）" if items else "整理人员状态变更确认卡"
    if tool == "archive_propose_group_action":
        op = {"activate": "启用", "deactivate": "停用", "rename": "重命名"}.get(args.get("operation"), "调整")
        return f"准备套包{op}确认卡（待确认）"
    if tool == "archive_propose_material_edit":
        return "整理单份资料信息修改确认卡（待确认）"
    if tool == "archive_propose_profile_update":
        fields = args.get("fields") or {}
        return f"整理公司基础档案 {len(fields)} 项修改确认卡（待确认）"
    if tool == "archive_export_zip":
        return "打包工作篮原件与缺件清单为 ZIP"
    if tool == "archive_get_group_detail":
        keys = args.get("group_keys") or []
        return f"核对 {len(keys)} 套档案的原件页与字段" if keys else "核对套包原件详情"
    if tool == "archive_show_results_card":
        keys = args.get("group_keys") or []
        return f"准备展示指定 {len(keys)} 套资料卡片" if keys else "准备展示最近一次检索的资料套表卡片"
    if tool == "archive_audit_gaps":
        cat = _CATEGORY_LABELS.get(args.get("category") or "", "")
        risks = [_RISK_LABELS.get(r, r) for r in (args.get("risks") or []) if isinstance(r, str)]
        parts = [p for p in (cat, "、".join(risks) if risks else "缺件与临期") if p]
        return _trim("检查：" + " · ".join(parts), 96)
    if tool == "archive_manage_selection":
        op = {"add": "加入工作篮", "remove": "移出工作篮", "set": "设为工作篮", "reorder": "调整顺序", "clear": "清空工作篮"}.get(
            args.get("operation"), "更新工作篮")
        keys = args.get("group_keys") or []
        return f"{op}（{len(keys)} 套）" if keys else op
    if tool == "intake_inspect_uploads":
        return "拆页与查重预检"
    if tool == "intake_run_ocr_and_draft":
        return "读取原件并整理入库核对草案"
    if tool == "intake_commit_draft":
        return "写入已确认的档案草案"
    if tool == "word_inspect_template":
        return "解析参考 Word 原生表格结构"
    if tool == "word_export_docx":
        return "按参考表格式生成 Word" if args.get("mode") == "template" else "按公司默认格式生成 Word"
    return None


def _result_summary(tool, value, call_hint=None):
    if not isinstance(value, dict):
        return call_hint
    if tool == "archive_search":
        total = value.get("total")
        if type(total) is not int or total < 0:
            return call_hint
        plan_brief = _search_plan_brief(value.get("plan"))
        items = value.get("items") or []
        rmode = value.get("retrieval_mode")
        sources = {item.get("match_source") for item in items if isinstance(item, dict) and item.get("match_source")}
        mode = {
            "online_rerank": "语义精排",
            "dashscope_vector": "百炼语义检索",
            "degraded_local": "本地降级检索",
            "local_hybrid": "本地混合检索",
            "structured_filter": "结构化筛选",
        }.get(rmode) or (
            "语义精排" if "rerank" in sources
            else "语义+字面混合检索" if sources & {"lexical+semantic", "semantic", "vector_maxsim"}
            else "字面检索" if "lexical" in sources
            else "结构化筛选"
        )
        details = []
        confirmed, pending, excluded = value.get("confirmed_total"), value.get("needs_verification_total"), value.get("excluded_count")
        if type(confirmed) is int and type(pending) is int and (pending > 0 or (type(excluded) is int and excluded > 0)):
            parts = [f"确认 {confirmed}"]
            if pending > 0:
                parts.append(f"待核 {pending}")
            if type(excluded) is int and excluded > 0:
                parts.append(f"排除 {excluded}")
            details.append(" / ".join(parts))
        warn_count = sum(1 for item in items if isinstance(item, dict) and item.get("dispatch_warning"))
        if warn_count:
            details.append(f"含在建警示 {warn_count}")
        details.append(mode)
        if value.get("card_shown"):
            details.append("已展示套表卡片")
        scope_total = value.get("scope_total")
        relevant_total = value.get("relevant_total")
        if value.get("low_confidence"):
            scope_note = f"扫描 {scope_total} 套在用档案 · " if type(scope_total) is int and scope_total > 0 else ""
            outcome = f"暂无高相关命中（{scope_note}{' · '.join(details)}）"
        elif rmode == "online_rerank" and type(relevant_total) is int and 0 < relevant_total < total:
            outcome = f"高相关 {relevant_total} 套 / 候选 {total} 套（{' · '.join(details)}）"
        else:
            outcome = f"命中 {total} 套（{' · '.join(details)}）"
        return _trim(f"{plan_brief} → {outcome}" if plan_brief else outcome, 160)
    if tool == "archive_overview":
        total = value.get("total_groups")
        cats = value.get("categories") or {}
        if type(total) is int:
            perf = cats.get("performance_contract", 0)
            pers = cats.get("personnel_social_security", 0)
            return f"共 {total} 套在用档案（业绩 {perf} · 人员 {pers}）"
    if tool == "archive_get_group_detail":
        items = value.get("items") or []
        if isinstance(items, list):
            pages = sum(len(item.get("materials") or []) for item in items if isinstance(item, dict))
            return f"已核对 {len(items)} 套原件（共 {pages} 页）"
    if tool == "archive_show_results_card":
        total = value.get("total")
        if type(total) is int:
            return f"已在底部展示 {total} 套资料卡片"
    if tool == "archive_manage_selection":
        keys = value.get("selected_group_keys")
        if isinstance(keys, list):
            return f"工作篮当前已选 {len(keys)} 套"
    if tool == "archive_audit_gaps":
        total = value.get("total")
        if type(total) is int:
            return f"发现 {total} 套存在缺件或临期提示"
    if tool == "intake_inspect_uploads":
        pending = value.get("pending_ocr_pages")
        if type(pending) is int:
            return f"{pending} 页待识别 OCR" if pending > 0 else "无需付费 OCR（均为原生文字）"
    if tool == "intake_run_ocr_and_draft":
        groups = value.get("groups")
        if isinstance(groups, list):
            return f"已整理 {len(groups)} 组入库核对草案"
    if tool == "intake_commit_draft":
        created = value.get("created_count")
        if type(created) is int:
            return f"已入库新增 {created} 页"
    if tool == "archive_get_company_profile":
        fields = value.get("fields") or {}
        missing = value.get("missing_core_keys") or []
        return f"已填 {len(fields)} 项" + (f"（缺 {len(missing)} 项核心）" if missing else "（核心齐全）")
    if tool in {"archive_propose_personnel_status", "archive_propose_group_action",
                "archive_propose_material_edit", "archive_propose_profile_update"}:
        diffs = value.get("diffs") or []
        return f"已生成待确认变更卡（{len(diffs)} 处改动，等待点击确认）"
    if tool == "word_export_docx":
        count = value.get("group_count")
        if type(count) is int:
            return f"已导出 {count} 套到 Word"
    if tool == "archive_export_zip":
        count = value.get("group_count")
        files = value.get("file_count")
        if type(count) is int:
            return f"已打包 {count} 套（{files} 件原件）为 ZIP" if type(files) is int else f"已打包 {count} 套为 ZIP"
    return call_hint


def _attachment_context(attachments, state):
    allowed = ("attachment_id", "filename", "kind", "format", "size_bytes")
    staged = [{key: item[key] for key in allowed if key in item} for item in attachments]
    intake = state.get("active_intake_session_id")
    groups = state.get("draft_groups") or []
    template = state.get("active_template") or {}
    quote = state.get("ocr_quote") or {}
    receipt = state.get("intake_receipt") or {}
    displayed, remaining_pages = [], 24
    for index, group in enumerate(groups[:12]):
        pages = group.get("items") or []
        displayed.append({"group_index": index, "group_title": str(group.get("group_title", ""))[:120],
                          "category": group.get("category"), "action": group.get("action"), "page_count": len(pages),
                          "pages": [{"page_id": page.get("page_id"), "name": str(page.get("name", ""))[:100],
                                     "include": page.get("include") is not False} for page in pages[:remaining_pages]]})
        remaining_pages = max(0, remaining_pages - len(pages))
    data = {
        "staged_attachments": staged[:24], "staged_attachment_count": len(staged),
        "selected_group_keys": state.get("selected_group_keys") or [],
        "active_intake_session_id": intake, "pending_ocr_pages": quote.get("pending_ocr_pages"),
        "ocr_confirmed": bool(intake and intake in (state.get("ocr_confirmed_sessions") or [])),
        "draft_revision": state.get("draft_revision"), "draft_groups": displayed, "draft_group_count": len(groups),
        "intake_committed": bool(receipt),
        "intake_receipt": {key: receipt[key] for key in ("created_count", "reused_count", "deactivated_count") if key in receipt},
        "template": ({key: template[key] for key in ("template_id", "attachment_id", "table_index", "fields", "attachment_mode",
                                                       "include_gap_note") if key in template} or None),
    }
    return ("宿主持久化的当前对话状态（覆盖旧对话中的工作篮和草案状态，只供档案工具引用）："
            + json.dumps(data, ensure_ascii=False, separators=(",", ":")))


class ArchiveAssistantRuntime:
    """Serialize each owner/thread, while allowing separate chats to run independently."""

    def __init__(self, library, *, offline_tool=None, timeout_seconds=180, idle_seconds=None, max_processes=None, max_tool_steps=12):
        self.library, self.offline_tool = library, offline_tool
        if idle_seconds is None:
            idle_seconds = int(os.environ.get("COMPANY_BID_ASSISTANT_IDLE_SECONDS", "45"))
        if max_processes is None:
            max_processes = int(os.environ.get("COMPANY_BID_ASSISTANT_MAX_PROCESSES", "2"))
        self.timeout, self.idle = timeout_seconds, idle_seconds
        self.max_processes, self.max_tool_steps = max_processes, max_tool_steps
        if self.timeout <= 0 or self.idle <= 0 or not 1 <= max_processes <= 6 or not 1 <= max_tool_steps <= 12:
            raise ValueError("Invalid archive conversation runtime limits.")
        self._gate = asyncio.Lock()
        self._active, self._sessions, self._idle_at = {}, {}, {}
        self._reaper = None
        self._closed = False

    @staticmethod
    def _key(user_id, thread_id):
        if not isinstance(user_id, str) or not isinstance(thread_id, str) or not _IDS.fullmatch(user_id) or not _IDS.fullmatch(thread_id):
            raise ArchiveAssistantError(404, "assistant_thread_unavailable", "找不到该对话。")
        return user_id, thread_id

    async def run_turn(self, user_id, thread_id, content, attachments, emit, *, state=None):
        key = self._key(user_id, thread_id)
        turn = _Turn(emit, asyncio.current_task(), round((time.time() + self.timeout) * 1000))
        async with self._gate:
            if self._closed:
                raise runtime_error()
            if key in self._active:
                raise ArchiveAssistantError(409, "assistant_turn_running", "该对话已有正在处理的消息。")
            self._active[key] = turn
        state = state or {}
        try:
            async with asyncio.timeout(self.timeout):
                if provider.backend() == "offline":
                    await self._offline(key, turn, content, attachments, state)
                else:
                    await self._live(key, turn, content, attachments, state)
        except TimeoutError:
            await self._retire(key)
            raise ArchiveAssistantError(504, "assistant_turn_timeout", "本轮已达到时间上限，可以发新消息继续。") from None
        except asyncio.CancelledError:
            await self._retire(key)
            if turn.stopped:
                raise AssistantRuntimeStopped from None
            raise
        except Exception:
            await self._retire(key)
            raise
        finally:
            if turn.sdk:
                turn.sdk.clear_turn()
            try:
                await self._dismiss(turn)
            finally:
                async with self._gate:
                    self._active.pop(key, None)
                    if key in self._sessions:
                        self._idle_at[key] = time.monotonic()

    async def answer(self, user_id, thread_id, request_id, answer_result):
        key = self._key(user_id, thread_id)
        try:
            request_id = UUID(request_id).hex
        except (ValueError, AttributeError, TypeError):
            raise ArchiveAssistantError(409, "assistant_question_closed", "该问题已关闭或已回答。") from None
        turn = self._active.get(key)
        question = turn.question if turn else None
        if not question or question.resolved or question.request_id != request_id or turn.stopped:
            raise ArchiveAssistantError(409, "assistant_question_closed", "该问题已关闭或已回答。")
        result = _answer_payload(question, answer_result)
        question.resolved = True
        if question.wire_id is not None:
            if "answers" in result:
                result = {"answers": [{**row, **({"custom": turn.sdk.redact(row["custom"])} if "custom" in row else {})}
                                      for row in result["answers"]]}
            await turn.sdk.respond(question.wire_id, result)
        elif question.response and not question.response.done():
            question.response.set_result(result)
        turn.question = None

    async def cancel(self, user_id, thread_id):
        key = self._key(user_id, thread_id)
        if (turn := self._active.get(key)) is not None:
            turn.stopped = True
            turn.task.cancel()
            with suppress(AssistantRuntimeStopped, asyncio.CancelledError, ArchiveAssistantError):
                await turn.task
        await self._retire(key)

    async def _retire(self, key, *, graceful=False):
        async with self._gate:
            session = self._sessions.pop(key, None)
            self._idle_at.pop(key, None)
            if session is not None:
                await session.close(graceful=graceful)

    async def close(self):
        self._closed = True
        if self._reaper:
            self._reaper.cancel()
            with suppress(asyncio.CancelledError):
                await self._reaper
        await asyncio.gather(*(self.cancel(*key) for key in list(self._active)))
        await asyncio.gather(*(self._retire(key, graceful=True) for key in list(self._sessions)))

    async def _sweep(self):
        while True:
            await asyncio.sleep(min(30, self.idle / 4))
            async with self._gate:
                expired = [key for key, touched in self._idle_at.items() if key not in self._active and time.monotonic() - touched >= self.idle]
                for key in expired:
                    session = self._sessions.pop(key)
                    self._idle_at.pop(key)
                    await session.close(graceful=True)

    async def _session(self, key, turn):
        async with self._gate:
            if self._reaper is None:
                self._reaper = asyncio.create_task(self._sweep(), name="archive-harness-idle-reaper")
            session = self._sessions.get(key)
            if session is not None and session.alive:
                return session
            if session is not None:
                await session.close()
                self._sessions.pop(key)
                self._idle_at.pop(key, None)
            if len(self._sessions) >= self.max_processes:
                candidates = {other: last for other, last in self._idle_at.items() if other not in self._active}
                if not candidates:
                    raise ArchiveAssistantError(429, "assistant_runtime_busy", "档案助手正在处理其他对话，请稍后重试。")
                oldest = min(candidates, key=candidates.get)
                await self._sessions.pop(oldest).close(graceful=True)
                self._idle_at.pop(oldest)
            owner, thread = key
            directory = self.library.store.resolve(f"assistant-chat/{owner}/{thread}")
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)

            async def receive(source, frame):
                active = self._active.get(key)
                await self._receive(source, active, frame)

            session = HarnessSdkProcess(directory, thread, receive)
            self._sessions[key] = session
        await session.start(self.library, owner)
        return session

    async def _live(self, key, turn, content, attachments, state):
        sdk = turn.sdk = await self._session(key, turn)
        blocks = [{"type": "text", "text": sdk.redact(content)}] if content else []
        if context := _attachment_context(attachments, state):
            blocks.append({"type": "text", "text": sdk.redact(context)})
        sdk.bind_turn(turn.scope, turn.deadline_ms, self.max_tool_steps + 2, self.max_tool_steps)
        turn.sent = True
        await sdk.request("session/prompt", {"sessionId": sdk.session_id, "contentBlocks": blocks})
        await sdk.request("session/wait", {"sessionId": sdk.session_id})
        await self._settled(turn)
        if turn.terminal != "completed":
            raise runtime_error("assistant_sdk_turn_failed", "本轮未完整结束，可以发新消息继续。")

    async def _settled(self, turn):
        ledger = self.library.store.resolve("assistant-calls/ledger.sqlite3")
        if not ledger.is_file():
            return
        for _ in range(30):
            with closing(sqlite3.connect(ledger, timeout=1)) as db:
                states = [row[0] for row in db.execute("SELECT state FROM calls WHERE operation='archive_harness_model' "
                          "AND json_extract(evidence, '$.turn_id')=?", (turn.scope,))]
            if "reserved" in states:
                await asyncio.sleep(.05)
            elif all(state == "completed" for state in states):
                return
            else:
                break
        raise runtime_error("assistant_sdk_usage_unreconciled", "本轮官网用量未能核清，已保留保守预留。")

    async def _receive(self, sdk, turn, frame):
        params = frame.get("params")
        if not isinstance(params, dict) or params.get("sessionId") != sdk.session_id:
            raise runtime_error("assistant_sdk_session_mismatch")
        method = frame["method"]
        if method == "session.status":
            if params.get("status") in {"idle", "running"}:
                sdk.trace("session_status", status=params["status"])
            return
        if not turn or not turn.sent or turn.stopped:
            if method == "user-question/ask":
                await sdk.respond(frame["id"], {"cancelled": True})
            return
        if method == "user-question/ask":
            if turn.question is not None or type(frame.get("id")) not in {int, str}:
                raise runtime_error("assistant_question_invalid")
            request_id, questions = _question_payload(params, sdk.redact)
            turn.question = _Question(request_id, questions, wire_id=frame["id"], sdk_request=params["requestId"])
            sdk.trace("question_requested", turn_id=turn.scope, question_count=len(questions))
            await turn.emit("question", {"request_id": request_id, "questions": questions})
            return
        if method == "user-question.cancelled":
            if turn.question and params.get("requestId") == turn.question.sdk_request:
                await self._dismiss(turn)
            return
        event = params.get("event")
        if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
            raise runtime_error("assistant_sdk_protocol_invalid")
        kind, data = event.get("type"), event["data"]
        if kind == "turn/start":
            turn.started = True
        if not turn.started or kind not in _EVENTS:
            return
        identity = {key: value for key, value in {"seq": event.get("seq"), "time_ms": event.get("time"),
                    "turn": data.get("turn"), "step": data.get("step")}.items() if type(value) is int}
        sdk.trace(kind, turn_id=turn.scope, **identity)
        if kind in {"llm/retry", "llm/retry-started"}:
            raise runtime_error("assistant_sdk_retry_blocked")
        if kind == "tool/call":
            name = data.get("name", "").removeprefix("mcp__archive__")
            call_id = data.get("callId", "")
            if name not in _LABELS or not _TOKEN.fullmatch(call_id) or sdk.redact(call_id) != call_id:
                raise runtime_error("assistant_sdk_tool_invalid")
            turn.tool_count += 1
            if turn.tool_count > self.max_tool_steps:
                raise runtime_error("assistant_turn_tool_limit", "本轮已达到工具调用上限。")
            call_hint = _call_summary(name, data.get("arguments"))
            if call_hint:
                call_hint = sdk.redact(call_hint)
            turn.opened[call_id] = name, time.monotonic(), call_hint
            await turn.emit("tool_start", _tool_event(call_id, name, "running", summary=call_hint))
        elif kind == "tool/result":
            message = data["message"]
            call_id = message.get("toolCallId")
            if call_id in turn.opened:
                name, started, call_hint = turn.opened.pop(call_id)
                status = "error" if message.get("isError") else "completed"
                blocks = message.get("content") or []
                summary = call_hint
                if status == "completed" and len(blocks) == 1 and blocks[0].get("type") == "text":
                    with suppress(ValueError, TypeError):
                        summary = _result_summary(name, json.loads(blocks[0]["text"]), call_hint)
                if summary:
                    summary = sdk.redact(summary)
                await turn.emit("tool_end", _tool_event(call_id, name, status, summary=summary,
                                                        elapsed_ms=round((time.monotonic() - started) * 1000)))
        elif kind == "assistant/message":
            if receipt := sdk_terminal_receipt(data):
                sdk.trace("sdk_terminal_receipt", turn_id=turn.scope, **identity, **receipt)
            text = "\n".join(block["text"] for block in data["message"]["content"] if block.get("type") == "text")
            if text:
                await turn.emit("assistant_segment", {"text": sdk.redact(text), "append": True})
        elif kind == "turn/end":
            turn.terminal = data.get("reason", {}).get("kind")

    @staticmethod
    async def _dismiss(turn):
        question, turn.question = turn.question, None
        if question and not question.resolved:
            if question.response and not question.response.done():
                question.response.cancel()
            await turn.emit("question_cancelled", {"request_id": question.request_id})

    async def _offline(self, key, turn, content, attachments, state):
        from .archive_assistant_export import _offline_plan
        from .archive_assistant_tools import invoke_tool

        async def text(message):
            await turn.emit("assistant_segment", {"text": message, "append": True})

        async def tool(name, args):
            turn.tool_count += 1
            if turn.tool_count > self.max_tool_steps:
                raise runtime_error("assistant_turn_tool_limit", "本轮已达到工具调用上限。")
            call_id, started = uuid4().hex, time.monotonic()
            call_hint = _call_summary(name, args)
            await turn.emit("tool_start", _tool_event(call_id, name, "running", summary=call_hint))
            try:
                if self.offline_tool is None:
                    result = await asyncio.to_thread(invoke_tool, self.library, *key, name, args)
                elif inspect.iscoroutinefunction(self.offline_tool):
                    result = await self.offline_tool(*key, name, args)
                else:
                    result = await asyncio.to_thread(self.offline_tool, *key, name, args)
            except ArchiveAssistantError:
                await turn.emit("tool_end", _tool_event(call_id, name, "error", summary=call_hint,
                                                        elapsed_ms=round((time.monotonic() - started) * 1000)))
                raise
            await turn.emit("tool_end", _tool_event(call_id, name, "completed", summary=_result_summary(name, result, call_hint),
                                                    elapsed_ms=round((time.monotonic() - started) * 1000)))
            return result

        async def ask(question, labels):
            request_id = uuid4().hex
            future = asyncio.get_running_loop().create_future()
            payload = [{"id": "choice", "header": "请确认", "question": question, "options": [{"label": label} for label in labels],
                        "multiSelect": False, "allow_custom": False}]
            turn.question = _Question(request_id, payload, response=future)
            await turn.emit("question", {"request_id": request_id, "questions": payload})
            result = await future
            return None if result.get("cancelled") else result["answers"][0]["selected"][0]

        sources = [item["attachment_id"] for item in attachments if item.get("kind") == "intake_source"]
        templates = [item["attachment_id"] for item in attachments if item.get("kind") == "reference_docx"]
        query = content.strip()
        if sources:
            quote = await tool("intake_inspect_uploads", {"attachment_ids": sources})
            if quote.get("requires_ocr_confirmation"):
                await text(quote["message"])
            else:
                await tool("intake_run_ocr_and_draft", {})
                await text("资料已识别并整理，请核对原件和入库草案。")
        if templates:
            template = await tool("word_inspect_template", {"attachment_id": templates[0]})
            tables = template.get("tables", [])
            if len(tables) > 1:
                choices = {f"表格 {table['table_index'] + 1}（{table['column_count']} 列）": table['table_index'] for table in tables}
                picked = await ask("请选择需要填充的参考表格。", list(choices))
                if picked is None:
                    await text("已关闭这次提问。")
                    return
                await tool("word_update_template_mapping", {"table_index": choices[picked]})
            await text("请核对参考表的字段映射，再生成 Word。")
        if sources or templates:
            return
        if query == "确认开始识别":
            await tool("intake_run_ocr_and_draft", {})
            await text("资料已整理，请核对原件和入库草案。")
        elif query == "确认写入档案库":
            await tool("intake_commit_draft", {})
            await text("已按本次确认写入档案库。")
        elif any(word in query for word in ("导出", "导成", "导 Word", "生成 Word")) and state.get("selected_group_keys"):
            await tool("word_export_docx", {"mode": "template" if "参考" in query else "default"})
            await text("Word 已生成，可从下载卡领取。")
        elif any(word in query for word in ("体检", "盘点", "到期")):
            await tool("archive_audit_gaps", {})
            await text("已列出档案标注缺口与有效期提示，请对照原件。")
        elif any(word in query for word in ("概览", "总览", "档案概况")):
            await tool("archive_overview", {})
            await text("已读取公司档案概况。")
        else:
            plan = _offline_plan(query)
            if any(word in query for word in ("先问", "让我选", "先确认", "请提问")):
                await tool("archive_overview", {})
                selected = await ask("本次希望优先查看哪类档案？", ["业绩档案", "人员档案", "全部档案"])
                if selected is None:
                    await text("已关闭这次提问。")
                    return
                categories = {"业绩档案": ["performance_contract"], "人员档案": ["personnel_social_security"], "全部档案": []}
                plan = plan.model_copy(update={"categories": categories[selected], "keywords": []})
            await tool("archive_search", {**plan.model_dump(), "show_card": True})
            await text("已按本轮筛选条件检索，请核对命中档案的原件。")
