"""Chat intake reuses the immutable Wave G source, OCR, draft and commit records."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from starlette.datastructures import FormData, UploadFile

from ..storage import atomic_json
from . import archive_assistant_provider as provider
from .archive_assistant_intake import Analyze, Commit, CommitGroup, _preflight, analyze_session
from .archive_assistant_intake_commit import commit_session
from .archive_assistant_intake_sources import stage_sources
from .archive_assistant_provider import ArchiveAssistantError
from .archive_index import active_material_rows
from .library_m3 import _clean_structured_facts
from .uploads import IncomingFile


def fail(code, message, status=409):
    raise ArchiveAssistantError(status, code, message)


def attachments(ctx, kind, ids):
    rows = [a for a in ctx.state.get("staged_uploads", []) if a["kind"] == kind]
    by_id = {a["attachment_id"]: a for a in rows}
    if not ids:
        latest = ctx.state.get("latest_attachment_ids", [])
        ids = [key for key in latest if key in by_id]
        if not ids and rows:
            ids = [rows[-1]["attachment_id"]]
    if not ids or len(set(ids)) != len(ids) or any(key not in by_id for key in ids):
        fail("attachment_unavailable", "当前对话没有这些原件。", 404)
    return [by_id[key] for key in ids]


def incoming(ctx, row):
    path = ctx.library._checked_path({"path": row["storage_key"], "sha256": row["sha256"], "size_bytes": row["size_bytes"]})
    scope = ctx.library.store.resolve(f"assistant-chat/{ctx.user}/{ctx.thread}")
    if not path.resolve().is_relative_to(scope):
        fail("attachment_unavailable", "原件不属于当前对话。", 404)
    return IncomingFile(path, row["filename"], row["sha256"], row["size_bytes"])


def inspect(ctx, ids):
    rows = attachments(ctx, "intake_source", ids)
    ids = [row["attachment_id"] for row in rows]
    if ids == ctx.state.get("inspected_attachment_ids") and ctx.state.get("ocr_quote"):
        return ctx.state["ocr_quote"]
    parent = ctx.library.store.resolve("assistant-intake")
    parent.mkdir(exist_ok=True, parents=True)
    sid = uuid4().hex
    with TemporaryDirectory(dir=parent) as temporary, ExitStack() as files:
        work = Path(temporary) / "batch"
        work.mkdir()
        uploads = []
        for row in rows:
            source = incoming(ctx, row)
            stream = files.enter_context(source.temporary.open("rb"))
            uploads.append(("files", UploadFile(stream, filename=row["filename"])))
        _, total, pages = stage_sources(FormData(uploads), True, work, ctx.library.max_upload_bytes)
        mode = provider.backend()
        quote = _preflight(ctx.library, work, sid, mode, total, pages)
        with ctx.library.db._transaction() as connection:
            known = active_material_rows(connection)
        duplicates = []
        exact_dup_page_ids = set()
        by_sha: dict[str, list[dict]] = {}
        by_title: dict[str, list[dict]] = {}
        for item in known:
            if sha := item.get("sha256"):
                by_sha.setdefault(sha, []).append(item)
            for key_name in ("name", "group_title"):
                label = str(item.get(key_name) or "").casefold()
                if label:
                    bucket = by_title.setdefault(label, [])
                    if not bucket or bucket[-1]["material_id"] != item["material_id"]:
                        bucket.append(item)
        for page in pages:
            title = Path(page["filename"]).stem.casefold()
            page_shas = {s for s in (page.get("source_sha256"), page.get("image_sha256")) if s}
            seen_material_ids: set[str] = set()
            for sha in page_shas:
                for item in by_sha.get(sha, ()):
                    mid = item["material_id"]
                    if mid in seen_material_ids:
                        continue
                    seen_material_ids.add(mid)
                    duplicates.append({"page_id": page["page_id"], "material_id": mid,
                                       "group_key": item["group_key"], "basis": "sha256"})
                    exact_dup_page_ids.add(page["page_id"])
            if title:
                for item in by_title.get(title, ()):
                    mid = item["material_id"]
                    if mid in seen_material_ids:
                        continue
                    seen_material_ids.add(mid)
                    duplicates.append({"page_id": page["page_id"], "material_id": mid,
                                       "group_key": item["group_key"], "basis": "title"})
        if exact_dup_page_ids:
            for qp in quote["pages"]:
                if qp["page_id"] in exact_dup_page_ids and qp["ocr_status"] == "pending":
                    qp["ocr_status"] = "cached"
            pending_count = sum(1 for qp in quote["pages"] if qp["ocr_status"] == "pending")
            cached_count = sum(1 for qp in quote["pages"] if qp["ocr_status"] == "cached")
            quote["pending_ocr_pages"] = pending_count
            quote["cached_ocr_pages"] = cached_count
            quote["estimated_ocr_cny"] = str(pending_count * provider.Decimal("0.0015"))
        quote["duplicates"] = duplicates
        dup_pages = len({item["page_id"] for item in duplicates})
        exact_note = f"（其中 {len(exact_dup_page_ids)} 页命中库内同图将自动跳过识别与勾选）" if exact_dup_page_ids else ""
        dup_note = f"（发现 {dup_pages} 页疑似重复{exact_note}，请核对）" if dup_pages else ""
        if n := quote["pending_ocr_pages"]:
            quote["message"] = f"已完成预检查重：共 {len(pages)} 页，含 {n} 页待识别扫描页，可直接识别并生成草案{dup_note}。"
        elif dup_note:
            quote["message"] = f"原件已完成预检查重{dup_note}，可以开始生成录入草案。"
        for page in quote["pages"]:
            page["preview_url"] = preview(ctx, sid, page["page_id"])
        atomic_json(work / "session.json", {"actor_id": ctx.user, "chat_thread_id": ctx.thread, "backend": mode,
                    "instruction": "", "pages": pages, "summary": quote, "version": 1})
        work.rename(parent / sid)
    ctx.state.setdefault("owned_intake_sessions", []).append(sid)
    ctx.state.update(inspected_attachment_ids=ids, active_intake_session_id=sid, ocr_quote=quote, ocr_declined=False,
                     ocr_confirmed_sessions=[],
                     draft_groups=[], draft_revision=None, draft=None, intake_receipt=None, commit_approval=None)
    return quote


def preview(ctx, sid, page_id):
    return f"/company/assistant/chat/threads/{ctx.thread}/intake/{sid}/pages/{page_id}/image"


def require_session(ctx, sid=None):
    current = ctx.state.get("active_intake_session_id")
    if not current or (sid is not None and sid != current):
        fail("intake_session_changed", "请查看当前批次的预检结果。")
    return current


def draft(ctx):
    sid = require_session(ctx)
    if ctx.state.get("draft"):
        return ctx.state["draft"]
    result = analyze_session(ctx.library, ctx.user, sid, Analyze(confirm_ocr=True), chat_thread_id=ctx.thread)
    ctx.state["ocr_confirmed_sessions"] = [s for s in ctx.state.get("ocr_confirmed_sessions", []) if s != sid]
    for group in result["groups"]:
        for page in group["items"]:
            page["preview_url"] = preview(ctx, sid, page["page_id"])
    return save(ctx, result)


def save(ctx, result):
    rev = uuid4().hex
    result["draft_revision"] = rev
    ctx.state.update(draft_groups=result["groups"], draft_revision=rev, draft=result, commit_approval=None)
    return result


def require_editable(ctx, revision=None):
    current = ctx.state.get("draft")
    if not current or ctx.state.get("intake_receipt") or (revision is not None and revision != current["draft_revision"]):
        fail("draft_changed", "草案已变更或已入库，请刷新后核对。")
    return current


def commit_groups(groups):
    normalized = []
    for group in groups:
        data = {key: group[key] for key in CommitGroup.model_fields if key in group}
        data["items"] = [{key: item[key] for key in ("page_id", "name", "page_role", "structured_facts",
                         "valid_from", "valid_through", "include") if key in item} for item in group["items"]]
        normalized.append(CommitGroup.model_validate(data).model_dump(mode="json"))
    return normalized


def edit(ctx, change):
    result = require_editable(ctx)
    groups = result["groups"]
    index = change.pop("group_index", 0)
    if not 0 <= index < len(groups):
        fail("draft_group_unknown", "请选择当前草案中的套包。", 422)
    group = groups[index]
    previous_target = (group["category"], group.get("target_group_key"))
    page_id, updates = change.pop("page_id", None), change.pop("page", None)
    if updates is not None or page_id is not None:
        page = next((item for item in group["items"] if item["page_id"] == page_id), None)
        if not page or updates is None:
            fail("draft_page_unknown", "请选择当前套包中的页面和字段。", 422)
        if "structured_facts" in updates:
            facts = updates["structured_facts"]
            try:
                updates["structured_facts"] = _clean_structured_facts({**page["structured_facts"], **(facts or {})})
            except ValueError as exc:
                raise ArchiveAssistantError(422, "draft_facts_invalid", "请核对结构化字段和取值。") from exc
        page.update(updates)
    group.update(change)
    if group["action"] == "create_new":
        if change.get("target_group_key") or change.get("deactivate_material_ids"):
            fail("draft_target_invalid", "新建套包不能指定追加目标或停用现有资料。", 422)
        group.update(target_group_key=None, deactivate_material_ids=[])
    if previous_target != (group["category"], group.get("target_group_key")):
        group["suggested_deactivate_material_ids"] = []
        if "deactivate_material_ids" not in change:
            group["deactivate_material_ids"] = []
    commit_groups(groups)
    return save(ctx, result)


def replace_groups(ctx, raw):
    result = require_editable(ctx)
    submitted = [CommitGroup.model_validate(item).model_dump(mode="json") for item in raw]
    original = result["groups"]
    if len(submitted) != len(original):
        fail("draft_groups_invalid", "请保留本批次的套包与页面，通过勾选控制是否收录。", 422)
    for group, updated in zip(original, submitted, strict=True):
        if updated["draft_group_id"] != group["draft_group_id"]:
            fail("draft_groups_invalid", "套包来源不一致。", 422)
        pages = updated.pop("items")
        if [p["page_id"] for p in pages] != [p["page_id"] for p in group["items"]]:
            fail("draft_pages_invalid", "核对页与本批原件不一致。", 422)
        if (group["category"], group.get("target_group_key")) != (updated["category"], updated["target_group_key"]):
            group["suggested_deactivate_material_ids"] = []
        group.update(updated)
        for page, new in zip(group["items"], pages, strict=True):
            page.update(new)
    return save(ctx, result)


def publish(ctx, verified=False):
    sid = require_session(ctx)
    if ctx.state.get("intake_receipt"):
        return ctx.state["intake_receipt"]
    data = require_editable(ctx)
    if ctx.state.get("commit_approval") != [sid, data["draft_revision"]]:
        fail("INTAKE_CONFIRMATION_REQUIRED", "请核对本版草案并点击确认写入档案库。")
    body = Commit(groups=commit_groups(data["groups"]), mark_human_verified=verified)
    receipt = commit_session(ctx.library, ctx.user, sid, body, chat_thread_id=ctx.thread, transaction=ctx.conn)
    receipt.update(session_id=sid, mark_human_verified=verified)
    ctx.state.update(intake_receipt=receipt, commit_approval=None)
    return receipt
