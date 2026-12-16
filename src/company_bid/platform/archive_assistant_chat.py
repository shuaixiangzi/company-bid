"""Account-scoped archive chat HTTP API and durable SSE delivery."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from shutil import rmtree
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from starlette.datastructures import UploadFile

from ..storage import _sync_directory
from .archive_assistant_chat_store import BUSY, PREFIX, ChatStore, public_attachment
from .archive_assistant_intake import _image_path, _session_page_lookup, _session_path, preview_image_response
from .archive_assistant_intake_sources import FORMATS, MAX_ARCHIVE_BYTES, _store_original, multipart
from .archive_assistant_provider import ArchiveAssistantError
from .db import NotFound
from .uploads import FILE_TYPES, LibraryProblem, _zip_structure, detect_type, safe_filename


OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120,
                                        pattern=r"^[^\x00-\x1f\x7f]+$")]
MAX_CONTENT = 20_000
MAX_CURSOR = 2**63 - 1
_TYPES = {**{key: value[1] for key, value in FILE_TYPES.items()}, "zip": "application/zip"}
_ACTION_RECEIPTS = {
    "confirm_ocr": "识别和草案已完成。", "prepare_draft": "入库草案已生成。", "reject_ocr": "已暂缓识别。",
    "patch_draft": "草案改动已保存。",
    "commit_draft": "已按核对结果写入档案库。", "toggle_selection": "已更新工作篮。",
    "select_all_search": "已更新工作篮。", "clear_selection": "已清空工作篮。", "reorder_selection": "已调整工作篮顺序。",
    "rerun_search": "已按调整后的筛选条件重新检索。",
    "patch_template_mapping": "已保存列映射与导出设置。", "export_word": "Word 已生成，可从卡片下载。",
    "export_zip": "原件 ZIP 压缩包已生成，可从卡片下载。",
    "confirm_mutation": "已按确认卡更新公司公共档案，并同步发送团队通知。",
    "cancel_mutation": "已取消本次变更，公司档案未改动。",
}


class RequestData(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewThread(RequestData):
    title: Title = "新对话"


class Rename(RequestData):
    title: Title


class PricingAccessUpdate(RequestData):
    allow_protected_pricing_detail: bool = Field(strict=True)


class Answer(RequestData):
    id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    selected: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]] = Field(max_length=30)
    custom: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None


class Reply(RequestData):
    answers: list[Answer] | None = Field(None, min_length=1, max_length=12)
    cancelled: Literal[True] | None = None

    @model_validator(mode="after")
    def one_result(self):
        if (self.answers is None) == (self.cancelled is None):
            raise ValueError("Provide answers or a cancellation.")
        return self


class Action(RequestData):
    action: Literal["confirm_ocr", "prepare_draft", "reject_ocr", "patch_draft", "commit_draft", "toggle_selection",
                    "select_all_search", "clear_selection", "reorder_selection", "rerun_search",
                    "patch_template_mapping", "export_word", "export_zip", "confirm_mutation", "cancel_mutation"]
    card_id: Annotated[str, StringConstraints(max_length=120)] | None = None
    payload: dict = Field(default_factory=dict)


def _scope(library, user_id, thread_id):
    relative = f"assistant-chat/{user_id}/{thread_id}"
    scope = library.store.resolve(relative)
    if scope != library.store.root / relative:
        raise ArchiveAssistantError(409, "assistant_storage_integrity", "当前对话存储位置无法核对。")
    return scope


def _stage_files(library, scratch, scope, form, complete):
    content = form.get("content", "")
    purpose_raw = str(form.get("attachment_purpose", "auto") or "auto").strip().lower()
    if purpose_raw not in {"auto", "archive_original", "export_template"}:
        raise ArchiveAssistantError(422, "assistant_message_invalid", "附件用途参数无效。")
    files = form.getlist("files")
    if (not complete or not isinstance(content, str) or len(content) > MAX_CONTENT or "\0" in content
            or (not content.strip() and not files) or any(not isinstance(item, UploadFile) for item in files)):
        raise ArchiveAssistantError(422, "assistant_message_invalid", "请填写消息或添加受支持的附件。")
    wants_archive_docx = (
        purpose_raw == "archive_original"
        or (
            purpose_raw == "auto"
            and any(k in content for k in ("入库", "归档", "录入", "技术方案", "参考资料"))
            and not any(k in content for k in ("模板", "套用", "导出", "填表"))
        )
    )
    staged, size = [], 0
    for upload in files:
        incoming = _store_original(upload.file, upload.filename or "", scratch,
                                   min(library.max_upload_bytes, MAX_ARCHIVE_BYTES - size))
        size += incoming.size_bytes
        if Path(incoming.filename).suffix.lower() == ".zip":
            _zip_structure(incoming.temporary)
            format = "zip"
        else:
            format = detect_type(incoming, FORMATS | {"docx"})
        attachment_id = incoming.temporary.name
        target = scope / "attachments" / attachment_id
        if format == "docx":
            doc_purpose = "archive_original" if wants_archive_docx else "export_template"
            kind = "intake_source" if purpose_raw == "archive_original" else "reference_docx"
        else:
            doc_purpose = "archive_original"
            kind = "intake_source"
        staged.append((incoming.temporary, target, {"attachment_id": attachment_id, "filename": incoming.filename,
            "format": format, "kind": kind, "doc_purpose": doc_purpose,
            "storage_key": target.relative_to(library.store.root).as_posix(), "sha256": incoming.sha256,
            "size_bytes": incoming.size_bytes}))
    return content.strip(), staged


def _publish_files(staged):
    published = []
    try:
        for source, target, _ in staged:
            target.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
            with source.open("r+b") as stream:
                os.fsync(stream.fileno())
            source.rename(target)
            published.append(target)
        if published:
            _sync_directory(published[0].parent)
    except BaseException:
        for target in published:
            target.unlink(missing_ok=True)
        raise
    return published


def _delete_private_files(library, user_id, thread_id, state):
    scope = _scope(library, user_id, thread_id)
    if scope.is_dir():
        rmtree(scope)
    for key, prefix, manifest in (("owned_intake_sessions", "assistant-intake", "session.json"),
                                  ("owned_templates", "assistant-export", "manifest.json")):
        for value in state.get(key, []):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
                continue
            target = library.store.resolve(f"{prefix}/{value}")
            if target != library.store.root / prefix / value:
                raise ArchiveAssistantError(409, "assistant_storage_integrity", "当前对话附件位置无法核对。")
            try:
                recorded = json.loads((target / manifest).read_bytes())
            except FileNotFoundError:
                continue
            if recorded.get("actor_id") == user_id and (key != "owned_intake_sessions" or recorded.get("chat_thread_id") == thread_id):
                rmtree(target)


def _download(library, reference, expected_path, filename, media_type):
    if reference["storage_key"] != expected_path.relative_to(library.store.root).as_posix():
        raise NotFound()
    path = library._checked_path({**reference, "path": reference["storage_key"]})
    if path != expected_path:
        raise NotFound()
    return FileResponse(path, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_filename(filename))}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@dataclass
class ActiveTurn:
    lease: object
    message_id: str
    task: asyncio.Task | None = None


class ChatService:
    def __init__(self, library):
        self.library = library
        self.store = ChatStore(library)
        self.turns = {}
        self._runtime = None
        self._waiters: dict[str, set[asyncio.Event]] = {}

    def _notify(self, thread_id: str) -> None:
        for waiter in list(self._waiters.get(thread_id) or ()):
            waiter.set()

    @property
    def runtime(self):
        if self._runtime is None:
            from .archive_assistant_runtime import ArchiveAssistantRuntime
            from .archive_assistant_tools import invoke_tool

            async def offline_tool(user_id, thread_id, name, arguments):
                run = self.turns.get((user_id, thread_id))
                if run is None:
                    raise ArchiveAssistantError(409, "assistant_turn_stale", "当前操作所属的对话轮次已经结束。")
                return await asyncio.to_thread(invoke_tool, self.library, user_id, thread_id, name, arguments,
                                               expected_message_id=run.message_id)

            self._runtime = ArchiveAssistantRuntime(self.library, offline_tool=offline_tool)
        return self._runtime

    async def message(self, request, user_id, thread_id):
        from .archive_assistant_tools import approve_text

        lease = await asyncio.to_thread(self.store.acquire_turn, user_id, thread_id)
        published = []
        accepted = False
        try:
            scope = _scope(self.library, user_id, thread_id)
            scope.mkdir(parents=True, exist_ok=True, mode=0o700)
            with TemporaryDirectory(prefix="upload-", dir=scope) as directory:
                form, complete = await multipart(request, directory, self.library.max_upload_bytes,
                                                 text_field="content", max_text_bytes=4 * MAX_CONTENT)
                try:
                    content, staged = await asyncio.to_thread(_stage_files, self.library, Path(directory), scope, form, complete)
                finally:
                    await form.close()
                published = await asyncio.to_thread(_publish_files, staged)
            attachments = [item for _, _, item in staged]
            user, assistant, state = await asyncio.to_thread(self.store.begin, user_id, thread_id, content=content,
                                                              attachments=attachments, approve_text=approve_text)
            self._notify(thread_id)
            accepted = True
            run = ActiveTurn(lease, assistant["message_id"])
            self.turns[user_id, thread_id] = run
            run.task = asyncio.create_task(self._drive(user_id, thread_id, run, content,
                                                        [public_attachment(thread_id, item) for item in attachments], state))
            return {"user_message": user, "assistant_message": assistant, "stream_url": f"{PREFIX}/threads/{thread_id}/events"}
        finally:
            if not accepted:
                lease.close()
                for target in published:
                    target.unlink(missing_ok=True)

    async def _drive(self, user_id, thread_id, run, content, attachments, state):
        status, error = "completed", None
        try:
            from .archive_assistant_runtime import AssistantRuntimeStopped
            from .archive_assistant_tools import bind_approval_question

            async def emit(kind, payload):
                await asyncio.to_thread(self.store.runtime_event, user_id, thread_id, run.message_id, kind, payload,
                                        bind_question=bind_approval_question)
                self._notify(thread_id)

            try:
                await self.runtime.run_turn(user_id, thread_id, content, attachments, emit, state=state)
            except AssistantRuntimeStopped:
                status = "stopped"
        except asyncio.CancelledError:
            status = "stopped"
        except ArchiveAssistantError as exc:
            status, error = "error", {"code": exc.code, "message": exc.message}
        except Exception:
            status, error = "error", {"code": "assistant_runtime_failed", "message": "本轮对话中断，请稍后续聊。"}
        finally:
            try:
                await asyncio.to_thread(self.store.finish, user_id, thread_id, run.message_id, status, error=error)
                self._notify(thread_id)
            finally:
                self._close_turn(user_id, thread_id, run)

    def _close_turn(self, user_id, thread_id, run):
        run.lease.close()
        if self.turns.get((user_id, thread_id)) is run:
            self.turns.pop((user_id, thread_id))

    async def action(self, user_id, thread_id, body):
        # A disconnected caller cannot release the turn lease while its committed action is finishing.
        task = asyncio.create_task(self._action(user_id, thread_id, body))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with suppress(Exception):
                await task
            raise

    async def _action(self, user_id, thread_id, body):
        from .archive_assistant_tools import apply_action

        lease = await asyncio.to_thread(self.store.acquire_turn, user_id, thread_id)
        try:
            _, assistant, _ = await asyncio.to_thread(self.store.begin, user_id, thread_id)
            self._notify(thread_id)
            try:
                outcome = await asyncio.to_thread(apply_action, self.library, user_id, thread_id, body.action, body.payload,
                                                  expected_message_id=assistant["message_id"], card_id=body.card_id)
            except (ArchiveAssistantError, LibraryProblem) as exc:
                await asyncio.to_thread(self.store.finish, user_id, thread_id, assistant["message_id"], "error",
                                        error={"code": exc.code, "message": exc.message},
                                        recoverable=400 <= exc.status < 500)
                self._notify(thread_id)
                raise
            except Exception:
                await asyncio.to_thread(self.store.finish, user_id, thread_id, assistant["message_id"], "error",
                                        error={"code": "assistant_action_failed", "message": "操作中断，请核对当前对话状态。"})
                self._notify(thread_id)
                raise
            receipt = outcome.get("receipt") if isinstance(outcome, dict) and isinstance(outcome.get("receipt"), str) else None
            await asyncio.to_thread(self.store.finish, user_id, thread_id, assistant["message_id"], "completed",
                                    content=receipt or _ACTION_RECEIPTS[body.action])
            self._notify(thread_id)
            return await asyncio.to_thread(self.store.detail, user_id, thread_id)
        finally:
            lease.close()

    async def answer(self, user_id, thread_id, request_id, body):
        from .archive_assistant_tools import approve_question

        await asyncio.to_thread(self.store.thread, user_id, thread_id)
        if (user_id, thread_id) not in self.turns:
            await asyncio.to_thread(self.store.recover, user_id, thread_id)
            raise ArchiveAssistantError(409, "assistant_question_stale", "该问题已经处理或失效。")
        result = body.model_dump(exclude_none=True)
        await asyncio.to_thread(self.store.answer, user_id, thread_id, request_id, result, approve_question)
        self._notify(thread_id)
        await self.runtime.answer(user_id, thread_id, request_id, result)
        return await asyncio.to_thread(self.store.detail, user_id, thread_id)

    async def stop(self, user_id, thread_id):
        await asyncio.to_thread(self.store.thread, user_id, thread_id)
        run = self.turns.get((user_id, thread_id))
        if run is None:
            row = await asyncio.to_thread(self.store.recover, user_id, thread_id)
            if row["status"] in BUSY:
                raise ArchiveAssistantError(409, "assistant_thread_busy", "当前操作正在完成，请稍后重试。")
            return
        if self._runtime is not None:
            await self._runtime.cancel(user_id, thread_id)
        if not run.task.done():
            run.task.cancel()
        with suppress(asyncio.CancelledError):
            await run.task
        await asyncio.to_thread(self.store.finish, user_id, thread_id, run.message_id, "stopped")
        self._notify(thread_id)
        self._close_turn(user_id, thread_id, run)

    async def delete(self, user_id, thread_id):
        await self.stop(user_id, thread_id)
        lease = await asyncio.to_thread(self.store.acquire_turn, user_id, thread_id)
        try:
            if self._runtime is not None:
                await self._runtime.cancel(user_id, thread_id)
            row = await asyncio.to_thread(self.store.thread, user_id, thread_id)
            await asyncio.to_thread(_delete_private_files, self.library, user_id, thread_id, row["state_json"])
            await asyncio.to_thread(self.store.delete, user_id, thread_id)
        finally:
            lease.close()

    async def close(self):
        for user_id, thread_id in list(self.turns):
            await self.stop(user_id, thread_id)
        if self._runtime is not None:
            await self._runtime.close()


def install_chat_routes(app, library, current_user):
    service = ChatService(library)
    app.state.archive_assistant_chat = service
    store = service.store
    router = APIRouter(prefix=PREFIX)

    @router.get("/threads")
    def threads(actor: dict = Depends(current_user)):
        return {"threads": store.list(actor["user_id"])}

    @router.post("/threads", status_code=201)
    def create(body: NewThread | None = None, actor: dict = Depends(current_user)):
        return {"thread": store.create(actor["user_id"], (body or NewThread()).title)}

    @router.get("/threads/{thread_id}")
    def detail(thread_id: OpaqueId, actor: dict = Depends(current_user)):
        return store.detail(actor["user_id"], thread_id)

    @router.patch("/threads/{thread_id}")
    def rename(thread_id: OpaqueId, body: Rename, actor: dict = Depends(current_user)):
        return {"thread": store.rename(actor["user_id"], thread_id, body.title)}

    @router.patch("/threads/{thread_id}/pricing-access")
    def pricing_access(thread_id: OpaqueId, body: PricingAccessUpdate, actor: dict = Depends(current_user)):
        state = store.set_pricing_access(actor["user_id"], thread_id, body.allow_protected_pricing_detail)
        return {"thread_id": thread_id, "state": state}

    @router.delete("/threads/{thread_id}", status_code=204)
    async def delete(thread_id: OpaqueId, actor: dict = Depends(current_user)):
        await service.delete(actor["user_id"], thread_id)
        return Response(status_code=204)

    @router.post("/threads/{thread_id}/messages", status_code=201)
    async def message(thread_id: OpaqueId, request: Request, actor: dict = Depends(current_user)):
        return await service.message(request, actor["user_id"], thread_id)

    @router.post("/threads/{thread_id}/actions")
    async def action(thread_id: OpaqueId, body: Action, actor: dict = Depends(current_user)):
        return await service.action(actor["user_id"], thread_id, body)

    @router.post("/threads/{thread_id}/questions/{request_id}/answer")
    async def answer(thread_id: OpaqueId, request_id: OpaqueId, body: Reply, actor: dict = Depends(current_user)):
        return await service.answer(actor["user_id"], thread_id, request_id, body)

    @router.post("/threads/{thread_id}/cancel")
    async def cancel(thread_id: OpaqueId, actor: dict = Depends(current_user)):
        await service.stop(actor["user_id"], thread_id)
        return await asyncio.to_thread(store.detail, actor["user_id"], thread_id)

    @router.get("/threads/{thread_id}/events")
    async def events(thread_id: OpaqueId, request: Request, after: Annotated[int, Query(ge=0, le=MAX_CURSOR)] = 0,
                     once: bool = False, actor: dict = Depends(current_user)):
        user_id = actor["user_id"]
        row = await asyncio.to_thread(store.recover, user_id, thread_id)
        raw = request.headers.get("Last-Event-ID", "0")
        if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) > MAX_CURSOR:
            raise ArchiveAssistantError(400, "assistant_event_cursor_invalid", "无法读取消息流位置。")
        cursor = min(max(after, int(raw)), row["event_cursor"])

        async def stream():
            nonlocal cursor
            heartbeat = monotonic()
            waiter = asyncio.Event()
            service._waiters.setdefault(thread_id, set()).add(waiter)
            try:
                while True:
                    waiter.clear()
                    try:
                        batch = await asyncio.to_thread(store.events_after, user_id, thread_id, cursor)
                    except NotFound:
                        return
                    for item in batch:
                        cursor = item["id"]
                        data = json.dumps(item["data"], ensure_ascii=False, separators=(",", ":"))
                        yield f"id: {cursor}\nevent: {item['event']}\ndata: {data}\n\n"
                    if once or await request.is_disconnected():
                        return
                    if monotonic() - heartbeat >= 10:
                        yield ": keepalive\n\n"
                        heartbeat = monotonic()
                    timeout = 0.25 if ((user_id, thread_id) in service.turns or batch) else 2.0
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(waiter.wait(), timeout=timeout)
            finally:
                waiters = service._waiters.get(thread_id)
                if waiters is not None:
                    waiters.discard(waiter)
                    if not waiters:
                        service._waiters.pop(thread_id, None)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @router.get("/threads/{thread_id}/attachments/{attachment_id}/download")
    def attachment(thread_id: OpaqueId, attachment_id: OpaqueId, actor: dict = Depends(current_user)):
        user_id = actor["user_id"]
        row = store.thread(user_id, thread_id)
        ref = next((item for item in row["state_json"].get("staged_uploads", []) if item["attachment_id"] == attachment_id), None)
        if ref is None:
            raise NotFound()
        path = _scope(library, user_id, thread_id) / "attachments" / attachment_id
        return _download(library, ref, path, ref["filename"], _TYPES[ref["format"]])

    @router.get("/threads/{thread_id}/intake/{session_id}/pages/{page_id}/image")
    def preview(
        thread_id: OpaqueId,
        session_id: OpaqueId,
        page_id: OpaqueId,
        thumb: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        user_id = actor["user_id"]
        if not store.owns_intake_session(user_id, thread_id, session_id):
            raise NotFound()
        try:
            root, page = _session_page_lookup(library, user_id, session_id, page_id, chat_thread_id=thread_id)
        except ArchiveAssistantError as exc:
            if exc.status == 404:
                raise NotFound() from None
            raise
        return preview_image_response(library, root, page, thumb=thumb)

    @router.get("/exports/{export_id}/download")
    def export(export_id: OpaqueId, actor: dict = Depends(current_user)):
        user_id = actor["user_id"]
        ref = store.export(user_id, export_id)
        is_zip = ref.get("mode") == "zip"
        ext = ".zip" if is_zip else ".docx"
        media_type = _TYPES["zip"] if is_zip else _TYPES["docx"]
        path = _scope(library, user_id, ref["thread_id"]) / "exports" / (export_id + ext)
        return _download(library, ref, path, ref["filename"], media_type)

    app.include_router(router)
