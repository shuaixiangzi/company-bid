"""Archive chat turn orchestration for the pinned SDK and offline tool driver."""

from __future__ import annotations

import asyncio
import inspect
import json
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
    "archive_overview": "读取档案概况", "archive_search": "检索公司档案", "archive_get_group_detail": "核对套包原件",
    "archive_audit_gaps": "检查档案缺件与有效期", "archive_manage_selection": "调整工作篮", "intake_inspect_uploads": "预检上传资料",
    "intake_run_ocr_and_draft": "识别资料并整理草案", "intake_update_draft": "更新入库草案", "intake_commit_draft": "写入已确认资料",
    "word_inspect_template": "读取参考 Word 表格", "word_update_template_mapping": "更新参考表映射", "word_export_docx": "生成 Word",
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


def _result_summary(tool, value):
    fields = {"archive_search": ("total", "命中 {} 套"), "archive_audit_gaps": ("total", "{} 套需核对"),
              "intake_inspect_uploads": ("pending_ocr_pages", "{} 页待识别"),
              "word_export_docx": ("group_count", "已导出 {} 套"), "intake_commit_draft": ("created_count", "新增 {} 页")}
    if tool not in fields or not isinstance(value, dict):
        return None
    field, pattern = fields[tool]
    n = value.get(field)
    return pattern.format(n) if type(n) is int and n >= 0 else None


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

    def __init__(self, library, *, offline_tool=None, timeout_seconds=180, idle_seconds=600, max_processes=6, max_tool_steps=12):
        self.library, self.offline_tool = library, offline_tool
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
            turn.opened[call_id] = name, time.monotonic()
            await turn.emit("tool_start", _tool_event(call_id, name, "running"))
        elif kind == "tool/result":
            message = data["message"]
            call_id = message.get("toolCallId")
            if call_id in turn.opened:
                name, started = turn.opened.pop(call_id)
                status = "error" if message.get("isError") else "completed"
                blocks = message.get("content") or []
                summary = None
                if status == "completed" and len(blocks) == 1 and blocks[0].get("type") == "text":
                    with suppress(ValueError, TypeError):
                        summary = _result_summary(name, json.loads(blocks[0]["text"]))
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
            await turn.emit("tool_start", _tool_event(call_id, name, "running"))
            try:
                if self.offline_tool is None:
                    result = await asyncio.to_thread(invoke_tool, self.library, *key, name, args)
                elif inspect.iscoroutinefunction(self.offline_tool):
                    result = await self.offline_tool(*key, name, args)
                else:
                    result = await asyncio.to_thread(self.offline_tool, *key, name, args)
            except ArchiveAssistantError:
                await turn.emit("tool_end", _tool_event(call_id, name, "error", elapsed_ms=round((time.monotonic() - started) * 1000)))
                raise
            await turn.emit("tool_end", _tool_event(call_id, name, "completed", summary=_result_summary(name, result),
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
            if quote.get("pending_ocr_pages"):
                await text(quote["message"])
            else:
                await tool("intake_run_ocr_and_draft", {})
                await text("资料已整理，请核对原件和入库草案。")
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
            await tool("archive_search", plan.model_dump())
            await text("已按本轮筛选条件检索，请核对命中档案的原件。")
