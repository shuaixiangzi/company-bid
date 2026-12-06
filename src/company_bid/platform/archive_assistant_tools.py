"""Account-bound archive tools. Only the authenticated HTTP surface issues approvals."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
import os
from urllib.parse import unquote
from uuid import uuid4

from pydantic import ValidationError

from . import archive_assistant_chat_intake as intake
from .archive_assistant_export import (ExportRequest, SearchPlan, _catalog, _download, _inspect_template,
                                      _match_result, _matched_packages, _selection)
from .archive_assistant_provider import ArchiveAssistantError
from .archive_assistant_tool_schema import TOOLS, Mapping, Selection, Word
from .archive_assistant_word import FIELD_LABELS
from .archive_index import company_archive_summary
from .library_m3 import _COMPANY_TIMEZONE


_MAX_TOOL_QUOTE_PAGES = 60


@dataclass
class Context:
    library: object
    store: object
    conn: object
    row: dict

    @property
    def user(self):
        return self.row["owner_user_id"]

    @property
    def thread(self):
        return self.row["thread_id"]

    @property
    def state(self):
        return self.row["state_json"]

    def card(self, kind, payload, identity=None, resolved=False):
        self.store.upsert_card(self.conn, self.row, {"card_id": identity or uuid4().hex, "kind": kind,
                               "payload": payload, "resolved": resolved})
        return payload

    def keys(self):
        return self.state.get("selected_group_keys", [])


def approve_text(state, content):
    """Called exclusively at authenticated ingress, before dispatch of an accepted turn."""
    sid = state.get("active_intake_session_id")
    if (sid and content.strip() == "确认开始识别" and not state.get("draft")
            and (state.get("ocr_quote") or {}).get("pending_ocr_pages")):
        state["ocr_confirmed_sessions"] = list(dict.fromkeys([*state.get("ocr_confirmed_sessions", []), sid]))
        state["ocr_declined"] = False
    if sid and content.strip() == "确认写入档案库" and state.get("draft_revision") and not state.get("intake_receipt"):
        state["commit_approval"] = [sid, state["draft_revision"]]
    return state


def bind_approval_question(state, pending):
    """Only an exact canonical host quote can be bound to a native question."""
    questions = pending.get("questions", [])
    if len(questions) != 1:
        return pending
    q = questions[0]
    sid = state.get("active_intake_session_id")
    quote = state.get("ocr_quote") or {}
    label = q.get("question")
    revision = None
    if sid and not state.get("draft") and quote.get("pending_ocr_pages") and label == quote.get("message"):
        confirmation = "确认开始识别"
    elif sid and state.get("draft_revision") and not state.get("intake_receipt") and label == "请核对本版草案，确认写入档案库？":
        confirmation, revision = "确认写入档案库", state["draft_revision"]
    else:
        return pending
    labels = [option["label"] for option in q.get("options", [])]
    if q.get("multi_select") or labels.count(confirmation) != 1 or len(labels) != len(set(labels)):
        return pending
    # The authorization card must display the host action without model-written qualifications.
    visible = {**q, "header": "请确认", "detail": None, "allow_custom": False,
               "options": [{"label": option} for option in labels]}
    return {**pending, "questions": [visible], "_approval": [sid, revision, confirmation, q["id"]]}


def approve_question(state, pending, result):
    binding = pending.get("_approval")
    answers = result.get("answers") or []
    if binding and not result.get("cancelled") and len(answers) == 1:
        sid, revision, label, question_id = binding
        answer = answers[0]
        if (state.get("active_intake_session_id") == sid and (revision is None or state.get("draft_revision") == revision)
                and answer.get("id") == question_id and answer.get("selected") == [label] and not answer.get("custom")):
            return approve_text(state, label)
    return state


def _overview(ctx):
    summary = company_archive_summary(ctx.library, ctx.user)
    health = ctx.library.library_health(ctx.user)
    packages, _ = _catalog(ctx.library, ctx.user)
    return {"total_groups": len(packages), "categories": dict(Counter(p.category for p in packages.values())),
            "summary": summary, "health": {k: v for k, v in health.items() if not isinstance(v, list)},
            "selected_group_keys": ctx.keys()}


def _search(ctx, args):
    packages, index = _catalog(ctx.library, ctx.user)
    matches, stats = _matched_packages(packages, index, args)
    items = [_match_result(package, args, match) for package, match in matches[:args.target_count or 20]]
    plan_payload = args.model_dump(exclude={"show_card"}, exclude_none=True)
    result = {"plan": plan_payload, "items": items, "total": len(matches), **stats}
    ctx.state["last_search"] = {"group_keys": [item["group_key"] for item in items], "plan": plan_payload}
    if args.show_card:
        ctx.card("search_results", result)
    return {**result, "card_shown": bool(args.show_card),
            "items": [{k: v for k, v in item.items() if k not in {"materials", "page_roles"}}
                      for item in items], "selected_group_keys": ctx.keys()}


def _show_results_card(ctx, keys):
    packages, index = _catalog(ctx.library, ctx.user)
    last = ctx.state.get("last_search") or {}
    if keys:
        selected = _selection(packages, keys)
        plan = SearchPlan()
        items = [_match_result(package, plan) for package in selected]
        result = {"plan": plan.model_dump(exclude_none=True), "items": items, "total": len(items)}
    else:
        saved_keys = last.get("group_keys") or []
        if not saved_keys:
            intake.fail("search_required", "当前对话还没有可展示的检索结果，请先按条件检索档案。", 422)
        try:
            plan = SearchPlan.model_validate(last.get("plan") or {})
        except ValidationError:
            plan = SearchPlan()
        matches, stats = _matched_packages(packages, index, plan)
        by_key = {package.group_key: (package, match) for package, match in matches}
        ordered = [by_key[key] for key in saved_keys if key in by_key]
        if not ordered:
            ordered = [(packages[key], None) for key in saved_keys if key in packages]
        if not ordered:
            intake.fail("archive_group_unavailable", "最近一次检索的套包已停用或发生变化，请重新检索。", 409)
        items = [_match_result(package, plan, match) for package, match in ordered]
        result = {"plan": plan.model_dump(exclude_none=True), "items": items, "total": len(items), **stats}
    ctx.card("search_results", result)
    return {"card_shown": True, "total": result["total"], "group_keys": [item["group_key"] for item in result["items"]],
            "selected_group_keys": ctx.keys()}


def _detail(ctx, keys):
    packages, _ = _catalog(ctx.library, ctx.user)
    results = []
    for package in _selection(packages, keys):
        entry = _match_result(package, SearchPlan())
        for item, row in zip(entry["materials"], package.materials, strict=True):
            for key in ("filename", "valid_from", "valid_through", "structured_facts", "version"):
                value = row[key]
                item[key] = value.isoformat() if hasattr(value, "isoformat") else value
            item["verification_status"] = row["source_metadata"].get("verification_status", "pending_review")
        results.append(entry)
    return {"items": results}


def _audit(ctx, args):
    packages, _ = _catalog(ctx.library, ctx.user)
    today = datetime.now(_COMPANY_TIMEZONE).date()
    flags = {"contract_stamp": ("has_contract_stamp", "合同签章"), "invoice": ("has_invoice", "发票"),
             "acceptance": ("has_acceptance", "验收"), "social_security": ("has_social_security", "社保")}
    items = []
    for p in packages.values():
        if args.category and p.category != args.category:
            continue
        issues = []
        for risk, (flag, label) in flags.items():
            if (not args.risks or risk in args.risks) and flag in p.page_roles and not p.page_roles[flag]:
                issues.append((2, f"档案未标注{label}，请核对原件"))
        if not args.risks or "expiry" in args.risks:
            for row in p.materials:
                if row["valid_through"] is not None:
                    days = (row["valid_through"] - today).days
                    if days <= args.within_days:
                        issues.append((0 if days < 0 else 1, f"{row['name']}有效期至 {row['valid_through']}"))
        if issues:
            items.append({"priority": min(i for i, _ in issues), "group_key": p.group_key, "title": p.title,
                          "issues": [s for _, s in sorted(issues)]})
    items.sort(key=lambda e: (e["priority"], e["title"], e["group_key"]))
    return {"as_of": today.isoformat(), "total": len(items), "items": items[:args.limit]}


def _select(ctx, operation, keys):
    old = ctx.keys()
    if len(set(keys)) != len(keys):
        intake.fail("duplicate_selection", "工作篮不能重复选择套包。", 422)
    if operation == "reorder" and set(keys) != set(old):
        intake.fail("invalid_order", "排序时请保留工作篮的全部套包。", 422)
    if operation == "clear":
        new = []
    elif operation == "remove":
        new = [k for k in old if k not in keys]
    elif operation == "add":
        new = list(dict.fromkeys([*old, *keys]))
    else:
        new = keys
    if len(new) > 50:
        intake.fail("selection_limit", "一次最多导出 50 套资料。", 422)
    packages, _ = _catalog(ctx.library, ctx.user)
    _selection(packages, new)
    ctx.state["selected_group_keys"] = new
    return {"selected_group_keys": new}


def _reference(ctx, attachment_id):
    row, = intake.attachments(ctx, "reference_docx", [attachment_id] if attachment_id else [])
    previous = ctx.state.get("active_template") or {}
    if previous.get("attachment_id") == row["attachment_id"]:
        return previous
    result = _inspect_template(ctx.library, ctx.user, intake.incoming(ctx, row), ctx.keys(), use_model=False)
    first = result["column_mappings"][0]
    result.update(attachment_id=row["attachment_id"], table_index=first["table_index"], fields=first["fields"],
                  title="公司档案摘录", attachment_mode="none", include_gap_note=True, field_labels=FIELD_LABELS)
    ctx.state.setdefault("owned_templates", []).append(result["template_id"])
    ctx.state["active_template"] = result
    return result


def _mapping(ctx, args):
    template = ctx.state.get("active_template")
    if not template:
        intake.fail("template_required", "请先添加并解析参考 Word。")
    table = next((t for t in template["tables"] if t["table_index"] == args.get("table_index", template["table_index"])), None)
    if table is None:
        intake.fail("table_unknown", "请指定参考 Word 中的表格。", 422)
    mapping = next(m for m in template["column_mappings"] if m["table_index"] == table["table_index"])
    fields = args.get("fields", mapping["fields"])
    if len(fields) != table["column_count"]:
        intake.fail("mapping_invalid", "字段数与原表列数不一致。", 422)
    mapping["fields"] = fields
    template.update(args, fields=fields)
    return template


def _word(ctx, args):
    kwargs = {"title": "公司档案摘录", "group_keys": ctx.keys(), "mode": args.mode}
    if not ctx.keys():
        intake.fail("selection_required", "请先选择需要导出的套包。")
    if args.mode == "template":
        t = _mapping(ctx, {})
        kwargs.update({k: t[k] for k in ("title", "template_id", "table_index", "attachment_mode", "include_gap_note")})
        kwargs["column_mappings"] = t["fields"]
    body = ExportRequest(**(kwargs | args.model_dump(exclude_none=True)))
    response = _download(ctx.library, ctx.user, body)
    eid = uuid4().hex
    filename = unquote(response.headers["content-disposition"].split("UTF-8''", 1)[1])
    key = f"assistant-chat/{ctx.user}/{ctx.thread}/exports/{eid}.docx"
    path = ctx.library.store.resolve(key)
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("xb") as output:
        output.write(response.body)
        output.flush()
        os.fsync(output.fileno())
    meta = {"export_id": eid, "filename": filename, "group_count": len(ctx.keys()), "mode": body.mode}
    ctx.store.add_export(ctx.conn, ctx.row, **meta, storage_key=key,
                         sha256=sha256(response.body).hexdigest(), size_bytes=len(response.body))
    return ctx.card("word_download", {**meta, "include_gap_note": body.include_gap_note,
                    "download_url": f"/company/assistant/chat/exports/{eid}/download"})


def _quote_card(ctx):
    result = ctx.state["ocr_quote"]
    return ctx.card("ocr_quote", result, "quote-" + result["session_id"],
                    bool(ctx.state.get("draft") or ctx.state.get("ocr_declined")))


def _inspection_result(ctx):
    quote = _quote_card(ctx)
    if quote["total_pages"] <= _MAX_TOOL_QUOTE_PAGES:
        return quote
    duplicates = quote.get("duplicates", [])
    return {**{key: quote[key] for key in ("session_id", "total_files", "total_pages", "native_pages",
                                          "cached_ocr_pages", "pending_ocr_pages", "estimated_ocr_cny",
                                          "requires_ocr_confirmation", "message")},
            "quote_resolved": bool(ctx.state.get("draft") or ctx.state.get("ocr_declined")),
            "page_details_in_card": True,
            "duplicate_summary": {"page_count": len({item["page_id"] for item in duplicates}),
                                  "candidate_count": len(duplicates),
                                  "candidates_by_basis": dict(Counter(item["basis"] for item in duplicates))}}


def _draft_card(ctx, result):
    _quote_card(ctx)
    ctx.card("intake_draft", result, "draft-" + result["session_id"], bool(ctx.state.get("intake_receipt")))
    # The model needs editable source-bound field values, not browser URLs or all possible existing groups.
    return {k: result[k] for k in ("session_id", "draft_revision", "groups")}


def _receipt_card(ctx, result):
    _draft_card(ctx, ctx.state["draft"])
    return ctx.card("intake_receipt", result, "receipt-" + result["session_id"], True)


def _run(ctx, name, args):
    if name == "archive_overview":
        return _overview(ctx)
    if name == "archive_search":
        return _search(ctx, args)
    if name == "archive_show_results_card":
        return _show_results_card(ctx, args.group_keys)
    if name == "archive_get_group_detail":
        return _detail(ctx, args.group_keys)
    if name == "archive_audit_gaps":
        return _audit(ctx, args)
    if name == "archive_manage_selection":
        return _select(ctx, args.operation, args.group_keys)
    if name == "intake_inspect_uploads":
        previous_quote, previous_draft = ctx.state.get("ocr_quote"), ctx.state.get("draft")
        result = intake.inspect(ctx, args.attachment_ids)
        if previous_quote and previous_quote["session_id"] != result["session_id"]:
            sid = previous_quote["session_id"]
            ctx.card("ocr_quote", previous_quote, "quote-" + sid, True)
            if previous_draft:
                ctx.card("intake_draft", previous_draft, "draft-" + sid, True)
        return _inspection_result(ctx)
    if name == "intake_run_ocr_and_draft":
        return _draft_card(ctx, intake.draft(ctx))
    if name == "intake_update_draft":
        return _draft_card(ctx, intake.edit(ctx, args.model_dump(exclude_unset=True)))
    if name == "intake_commit_draft":
        return _receipt_card(ctx, intake.publish(ctx))
    if name == "word_inspect_template":
        result = _reference(ctx, args.attachment_id)
    elif name == "word_update_template_mapping":
        result = _mapping(ctx, args.model_dump(exclude_none=True))
    else:
        return _word(ctx, args)
    return ctx.card("template_mapping", result, "mapping-" + result["template_id"])


def _action(ctx, action, payload, *, card_id):
    if action == "prepare_draft":
        if not payload.get("session_id"):
            intake.fail("session_required", "请选择要操作的批次。", 422)
        intake.require_session(ctx, payload["session_id"])
        return _draft_card(ctx, intake.draft(ctx))
    if action in {"confirm_ocr", "reject_ocr", "patch_draft", "commit_draft"}:
        if not payload.get("session_id"):
            intake.fail("session_required", "请选择要操作的批次。", 422)
        sid = intake.require_session(ctx, payload["session_id"])
        if action in {"confirm_ocr", "reject_ocr"}:
            if action == "reject_ocr":
                if ctx.state.get("draft"):
                    intake.fail("ocr_quote_resolved", "当前批次已经生成草案。")
                ctx.state["ocr_confirmed_sessions"] = [s for s in ctx.state.get("ocr_confirmed_sessions", []) if s != sid]
                ctx.state["ocr_declined"] = True
                _quote_card(ctx)
                return {"status": "declined"}
            approve_text(ctx.state, "确认开始识别")
            return _draft_card(ctx, intake.draft(ctx))
        if not payload.get("draft_revision"):
            intake.fail("draft_revision_required", "请重新核对本版草案。", 409)
        intake.require_editable(ctx, payload["draft_revision"])
        if "groups" in payload:
            result = intake.replace_groups(ctx, payload["groups"])
        if action == "patch_draft":
            return _draft_card(ctx, intake.require_editable(ctx))
        verified = payload.get("mark_human_verified", False)
        if type(verified) is not bool:
            intake.fail("invalid_review_flag", "请核对人工核验选项。", 422)
        approve_text(ctx.state, "确认写入档案库")
        return _receipt_card(ctx, intake.publish(ctx, verified))
    if action in {"toggle_selection", "clear_selection", "select_all_search", "reorder_selection"}:
        if action == "toggle_selection":
            keys = [payload.get("group_key")]
            op = "remove" if keys[0] in ctx.keys() else "add"
        elif action == "select_all_search":
            visible = (ctx.state.get("last_search") or {}).get("group_keys", [])
            keys, op = payload.get("group_keys", visible), "add"
        else:
            keys, op = payload.get("group_keys", []), "clear" if action == "clear_selection" else "reorder"
        a = Selection(operation=op, group_keys=keys)
        return _select(ctx, a.operation, a.group_keys)
    if action == "patch_template_mapping":
        payload = dict(payload)
        if payload.pop("template_id", None) != (ctx.state.get("active_template") or {}).get("template_id"):
            intake.fail("template_changed", "参考 Word 已变更，请重新核对。")
        return _run(ctx, "word_update_template_mapping", Mapping.model_validate(payload))
    if action == "export_word":
        export = Word.model_validate(payload)
        template = ctx.state.get("active_template")
        if export.mode == "template" and card_id is not None and (
                not template or card_id != "mapping-" + template["template_id"]):
            intake.fail("template_changed", "参考 Word 已变更，请重新核对。")
        return _word(ctx, export)
    intake.fail("unknown_action", "不支持该操作。", 422)


def _execute(library, user_id, thread_id, handler, name, args, expected_message_id):
    from .archive_assistant_chat_store import ChatStore

    store = ChatStore(library)
    try:
        with store.locked(user_id, thread_id) as (conn, row):
            active = row["active_message_id"]
            if row["status"] != "running" or not active or (expected_message_id is not None and active != expected_message_id):
                intake.fail("assistant_turn_stale", "当前操作所属的对话轮次已经结束。")
            ctx = Context(library, store, conn, row)
            result = handler(ctx, name, args)
            store.set_state(conn, row, ctx.state)
            return result
    except (ValidationError, KeyError, TypeError) as exc:
        raise ArchiveAssistantError(422, "archive_arguments_invalid", "请核对该操作所需的字段和类型。") from exc


def invoke_tool(library, user_id, thread_id, name, arguments, *, expected_message_id=None):
    if name not in TOOLS:
        intake.fail("unknown_tool", "不支持该档案工具。", 422)
    try:
        args = TOOLS[name][0].model_validate(arguments)
    except ValidationError:
        raise ArchiveAssistantError(422, "archive_arguments_invalid", "请核对该工具的参数。") from None
    return _execute(library, user_id, thread_id, _run, name, args, expected_message_id)


def apply_action(library, user_id, thread_id, action, payload, *, expected_message_id=None, card_id=None):
    return _execute(library, user_id, thread_id, partial(_action, card_id=card_id), action, payload,
                    expected_message_id)
