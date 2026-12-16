"""Account-bound archive tools. Only the authenticated HTTP surface issues approvals."""

import calendar
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
from urllib.parse import unquote
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import ValidationError

from ..archive_personnel import PERSONNEL_FIELDS, personnel_fields
from . import archive_assistant_chat_intake as intake
from .archive_assistant_export import (ExportRequest, SearchPlan, _catalog, _download, _inspect_template,
                                      _match_result, _matched_packages, _selection)
from .archive_assistant_provider import ArchiveAssistantError
from .archive_assistant_tool_schema import TOOLS, ExportZip, Mapping, Selection, Word
from .archive_assistant_word import FIELD_LABELS
from .archive_index import company_archive_summary
from .db import Conflict, NotFound
from .library_m3 import (BatchMaterialStatusItem, BatchMaterialStatusRequest, CORE_PROFILE_KEYS,
                         MaterialGroupRenameRequest, MaterialPatch, PROFILE_LABELS,
                         PersonnelGroupStatusRequest, ProfileWrite, STRUCTURED_FACT_LABELS,
                         _COMPANY_TIMEZONE, _SENSITIVE_FACT_KEYS, _STATUS_LABELS_ZH, _fmt_fact_val)
from .uploads import CHUNK_BYTES, safe_filename


_MAX_TOOL_QUOTE_PAGES = 60
_MAX_PENDING_MUTATIONS = 30
_CAT_LABELS_ZH = {
    "business_license": "营业执照",
    "qualification_certificate": "资质证书",
    "personnel_social_security": "人员与社保",
    "performance_contract": "业绩合同与验收",
    "financial_audit": "财务审计",
    "technical_reference": "技术参考",
    "other": "其他资料",
}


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


def _search(ctx, args, *, card_identity=None):
    from .archive_retrieval import build_active_filter_chips, hybrid_search_for_plan

    packages, index = _catalog(ctx.library, ctx.user, include_vectors=False)
    hybrid = hybrid_search_for_plan(ctx.library, ctx.user, packages, args)
    if hybrid is not None:
        matches, stats, meta = hybrid
        items = [_match_result(package, args, match) for package, match in matches[:args.target_count or 20]]
        plan_payload = args.model_dump(exclude={"show_card"}, exclude_none=True)
        result = {"plan": plan_payload, **meta, "items": items, "total": len(matches), **stats}
    else:
        if args.keywords:
            packages, index = _catalog(ctx.library, ctx.user, include_vectors=True)
        matches, stats = _matched_packages(packages, index, args)
        items = [_match_result(package, args, match) for package, match in matches[:args.target_count or 20]]
        plan_payload = args.model_dump(exclude={"show_card"}, exclude_none=True)
        active_filters = build_active_filter_chips(
            category=args.categories[0] if len(args.categories) == 1 else None,
            year_from=args.year_from,
            year_to=args.year_to,
            amount_min=args.min_amount_wan,
            employment_status=args.employment_status,
            dispatch_status=args.dispatch_status,
            include_resigned=args.include_resigned,
            min_title=args.min_title,
            min_cp_level=args.min_cp_level,
            require_flags=args.require_flags,
            filter_mode=args.filter_mode,
        )
        # Attach matched comprehensive-contract sub-item snippet & page refs when keywords hit sub-items.
        if args.keywords and items:
            gkeys = [item["group_key"] for item in items if item.get("category") == "performance_contract"]
            if gkeys:
                try:
                    eids = [f"library-group-performance_contract-{gk}" for gk in gkeys]
                    kw_lower = [k.casefold() for k in args.keywords if k]
                    with ctx.library.db._transaction() as conn:
                        subs = conn.execute(
                            """SELECT entity_id, sub_item_id, title_or_summary, source_pages, discipline_tag
                                 FROM contract_sub_items
                                WHERE to_rev IS NULL AND entity_id = ANY(%s)
                                ORDER BY entity_id, position""",
                            (eids,),
                        ).fetchall()
                    by_eid: dict[str, dict] = {}
                    for s in subs:
                        txt = (s["title_or_summary"] or "").casefold()
                        if any(k in txt for k in kw_lower):
                            by_eid.setdefault(s["entity_id"], {
                                "sub_item_id": s["sub_item_id"],
                                "snippet": s["title_or_summary"],
                                "source_pages": list(s.get("source_pages") or ()),
                                "discipline_tag": s.get("discipline_tag"),
                            })
                    for item in items:
                        eid = f"library-group-performance_contract-{item['group_key']}"
                        if eid in by_eid:
                            item["matched_sub_item"] = by_eid[eid]
                except Exception:
                    pass
        result = {
            "plan": plan_payload,
            "retrieval_mode": "local_hybrid" if args.keywords else "structured_filter",
            "active_filters": active_filters,
            "items": items,
            "total": len(matches),
            **stats,
        }
    ctx.state["last_search"] = {"group_keys": [item["group_key"] for item in items], "plan": plan_payload}
    if args.show_card:
        ctx.card("search_results", result, identity=card_identity)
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


def _read_page_text(ctx, args):
    from .archive_retrieval import read_archive_page_text

    if not args.entity_id and not args.group_key:
        intake.fail("archive_target_required", "请提供 entity_id 或 group_key 以定位要读取的原件套包。", 422)
    with ctx.library.db._transaction() as conn:
        ctx.library.db._actor(conn, ctx.user)
        ctx.library._company(conn)
        result = read_archive_page_text(
            conn,
            entity_id=args.entity_id,
            group_key=args.group_key,
            category=args.category,
            page_no=args.page_no,
            offset=args.offset,
            limit=args.limit,
        )
    if result is None:
        intake.fail("archive_entity_not_found", "未找到对应套包或档案主档，请先检索确认。", 404)
    return result


def _check_protected_pricing(ctx, args):
    from .protected_pricing import query_protected_pricing_check

    if not args.entity_id and not args.group_key:
        intake.fail("archive_target_required", "请提供 entity_id 或 group_key 以定位要核验的合同档案。", 422)
    with ctx.library.db._transaction() as conn:
        ctx.library.db._actor(conn, ctx.user)
        ctx.library._company(conn)
        return query_protected_pricing_check(
            conn,
            entity_id=args.entity_id,
            group_key=args.group_key,
            keywords=args.keywords or None,
            item_indices=args.item_indices or None,
            min_amount_wan=args.min_amount_wan,
            include_category_subtotal=args.include_category_subtotal,
            items_offset=args.items_offset,
            items_limit=args.items_limit,
            actor_id=ctx.user,
            channel="archive_assistant",
            context_id=ctx.row["thread_id"],
            reason=args.reason,
            store_root=ctx.library.store.root,
        )


def _read_protected_pricing_detail(ctx, args):
    from .protected_pricing import read_protected_pricing_detail

    if not args.entity_id and not args.group_key:
        intake.fail("archive_target_required", "请提供 entity_id 或 group_key 以定位要解密查看的合同档案。", 422)
    authorized = bool(ctx.state.get("allow_protected_pricing_detail") is True)
    with ctx.library.db._transaction() as conn:
        ctx.library.db._actor(conn, ctx.user)
        ctx.library._company(conn)
        return read_protected_pricing_detail(
            conn,
            entity_id=args.entity_id,
            group_key=args.group_key,
            authorized=authorized,
            actor_id=ctx.user,
            channel="archive_assistant",
            context_id=ctx.row["thread_id"],
            reason=args.reason,
            store_root=ctx.library.store.root,
        )


def _aggregate(ctx, args):
    from .archive_retrieval import aggregate_archive_entities

    with ctx.library.db._transaction() as conn:
        ctx.library.db._actor(conn, ctx.user)
        ctx.library._company(conn)
        return aggregate_archive_entities(
            conn,
            group_by=args.group_by,
            category=args.category,
            status=args.status or "active",
            year_from=args.year_from,
            year_to=args.year_to,
            amount_min=args.amount_min,
            amount_max=args.amount_max,
            include_resigned=args.include_resigned,
            limit=args.limit,
        )


def _parse_available_date(raw: str | None) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}", text):
        try:
            year, month = int(text[:4]), int(text[5:7])
            return date(year, month, calendar.monthrange(year, month)[1])
        except ValueError:
            return None
    return None


def _parse_optional_iso_date(raw: str | None, field_label: str) -> date | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        intake.fail("invalid_date", f"{field_label}格式无效，请使用 YYYY-MM-DD。", 422)
    try:
        return date.fromisoformat(text)
    except ValueError:
        intake.fail("invalid_date", f"{field_label}日期不存在：{text}。", 422)


def _display_val(value) -> str:
    if value is None or value == "":
        return "（空）"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return "、".join(str(item) for item in value) if value else "（空）"
    return str(value)


def _safe_zip_segment(raw: str | None, *, fallback: str, limit: int = 60) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', "_", str(raw or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback
    return cleaned[:limit].rstrip(" .") or fallback


def _get_profile(ctx):
    profile = ctx.library.profile(ctx.user)
    fields = dict(profile.get("fields") or {})
    missing_core = [key for key in CORE_PROFILE_KEYS if not fields.get(key)]
    return {
        "revision": profile.get("revision", 0),
        "fields": fields,
        "field_labels": PROFILE_LABELS,
        "missing_core_keys": missing_core,
        "missing_core_labels": [PROFILE_LABELS.get(key, key) for key in missing_core],
    }


def _save_proposal(ctx, proposal: dict, card_payload: dict) -> dict:
    proposal.setdefault("status", "pending")
    pending = ctx.state.setdefault("pending_mutations", {})
    pending[proposal["proposal_id"]] = proposal
    while len(pending) > _MAX_PENDING_MUTATIONS:
        oldest = next((k for k, v in pending.items() if v.get("status") != "pending"), next(iter(pending)))
        pending.pop(oldest, None)
    ctx.card("mutation_proposal", card_payload, "mutation-" + proposal["proposal_id"], False)
    return {
        **card_payload,
        "pending_confirmation": True,
        "instruction": "仅已生成待确认变更卡，尚未写入档案库；请提示用户核对旧值与新值并点击卡片上的「确认执行」。",
    }


def _propose_personnel_status(ctx, args):
    keys = [item.group_key for item in args.items]
    if len(set(keys)) != len(keys):
        intake.fail("duplicate_personnel_group", "同一次人员状态变更中不能重复指定同一套包。", 422)
    rows = ctx.library.materials_by_group(ctx.user, group_keys=keys, category="personnel_social_security")
    by_group: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("category") == "personnel_social_security" and row.get("group_key"):
            by_group.setdefault(row["group_key"], []).append(row)
    planned = []
    diffs = []
    has_resigned = False
    for item in args.items:
        peers = by_group.get(item.group_key)
        if not peers:
            intake.fail("personnel_group_not_found", f"未找到人员档案套包（{item.group_key}），请先检索确认。", 404)
        sample = sorted(peers, key=lambda r: (r.get("status") != "active", r.get("material_id", "")))[0]
        current = personnel_fields([r.get("structured_facts") or {} for r in peers])
        label = sample.get("group_title") or current.get("person_name") or item.group_key
        emp = item.employment_status if item.employment_status is not None else (current.get("employment_status") or "unknown")
        disp = item.dispatch_status if item.dispatch_status is not None else (current.get("dispatch_status") or "unknown")
        if item.current_project is not None:
            proj = item.current_project.strip() or None
        else:
            proj = current.get("current_project")
        if item.available_after is not None:
            avail = item.available_after.strip() or None
        else:
            avail = current.get("available_after")
        try:
            req = PersonnelGroupStatusRequest(
                employment_status=emp,
                dispatch_status=disp,
                current_project=proj,
                available_after=avail,
                source_note=args.source_note,
            )
        except ValidationError as exc:
            raise ArchiveAssistantError(422, "invalid_personnel_status", f"{label} 的状态参数无效，请核对日期与选项。") from exc
        next_vals = {k: getattr(req, k) for k in PERSONNEL_FIELDS}
        item_diffs = []
        for field_key in PERSONNEL_FIELDS:
            before_str = _display_val(_fmt_fact_val(field_key, current.get(field_key)))
            after_str = _display_val(_fmt_fact_val(field_key, next_vals.get(field_key)))
            if before_str != after_str:
                item_diffs.append({
                    "target": label,
                    "field": STRUCTURED_FACT_LABELS.get(field_key, field_key),
                    "before": before_str,
                    "after": after_str,
                })
        if item_diffs or args.source_note:
            if next_vals.get("employment_status") == "resigned" and current.get("employment_status") != "resigned":
                has_resigned = True
            planned.append({
                "group_key": item.group_key,
                "label": label,
                "total_count": len(peers),
                "request": req.model_dump(mode="json"),
            })
            diffs.extend(item_diffs)
    if not diffs:
        intake.fail("mutation_no_change", "所提人员状态与当前档案一致，无需修改。", 422)
    pid = uuid4().hex
    labels = [entry["label"] for entry in planned]
    title = (f"变更人员状态：{labels[0]}" if len(labels) == 1
             else f"批量变更 {len(labels)} 位人员状态")
    summary = (f"涉及：{'、'.join(labels[:4])}{' 等' if len(labels) > 4 else ''}；"
               f"将同步整套 {sum(e['total_count'] for e in planned)} 件资料。")
    card_payload = {
        "proposal_id": pid,
        "kind": "personnel_status",
        "title": title,
        "summary": summary,
        "severity": "high" if has_resigned else "warning",
        "target_count": len(planned),
        "diffs": diffs,
        "source_note": args.source_note,
        "status": "pending",
    }
    return _save_proposal(ctx, {
        "proposal_id": pid,
        "kind": "personnel_status",
        "status": "pending",
        "items": planned,
        "card": card_payload,
    }, card_payload)


def _propose_group_action(ctx, args):
    peers = ctx.library.materials_by_group(
        ctx.user, group_keys=[args.group_key], category=args.category or None
    )
    is_standalone = False
    if not peers:
        raw_key = args.group_key
        stripped_key = raw_key[7:] if raw_key.startswith("single:") else raw_key
        if re.fullmatch(r"[0-9a-f]{32}", stripped_key):
            peers = ctx.library.materials_by_group(
                ctx.user, material_id=stripped_key, category=args.category or None
            )
        if not peers:
            peers = ctx.library.materials_by_group(
                ctx.user, name=raw_key, category=args.category or None
            )
        is_standalone = bool(peers)
    if not peers:
        intake.fail("archive_group_not_found", f"未找到套包或资料（{args.group_key}），请先检索确认。", 404)
    old_title = peers[0].get("group_title") or peers[0].get("name") or args.group_key
    pid = uuid4().hex
    if args.operation == "rename":
        if is_standalone:
            intake.fail("standalone_rename_use_material_edit", "该资料为独立单件（未成套），请改用 archive_propose_material_edit 修改名称。", 422)
        if not args.group_title:
            intake.fail("group_title_required", "重命名套包必须提供新的 group_title。", 422)
        if old_title == args.group_title:
            intake.fail("mutation_no_change", "新套包名称与当前一致，无需修改。", 422)
        req = MaterialGroupRenameRequest(group_title=args.group_title, category=args.category, source_note=args.source_note)
        card_payload = {
            "proposal_id": pid,
            "kind": "group_action",
            "title": f"重命名套包：{old_title}",
            "summary": f"将同步更新整套 {len(peers)} 件资料的套包名称。",
            "severity": "info",
            "target_count": len(peers),
            "diffs": [{"target": old_title, "field": "套包名称", "before": old_title, "after": args.group_title}],
            "source_note": args.source_note,
            "status": "pending",
        }
        return _save_proposal(ctx, {
            "proposal_id": pid,
            "kind": "group_action",
            "operation": "rename",
            "group_key": args.group_key,
            "request": req.model_dump(mode="json"),
            "card": card_payload,
        }, card_payload)

    target_status = "active" if args.operation == "activate" else "inactive"
    to_change = [r for r in peers if r.get("status") != target_status]
    if not to_change:
        st_zh = _STATUS_LABELS_ZH.get(target_status, target_status)
        intake.fail("mutation_no_change", f"套包「{old_title}」内全部 {len(peers)} 件资料均已为{st_zh}状态。", 422)
    req = BatchMaterialStatusRequest(
        items=[BatchMaterialStatusItem(material_id=r["material_id"], expected_version=r["version"]) for r in to_change],
        status=target_status,
        source_note=args.source_note,
    )
    action_zh = "启用" if target_status == "active" else "停用"
    diffs = [
        {
            "target": r["name"],
            "field": "启用状态",
            "before": _STATUS_LABELS_ZH.get(r["status"], r["status"]),
            "after": _STATUS_LABELS_ZH.get(target_status, target_status),
        }
        for r in to_change[:20]
    ]
    if len(to_change) > 20:
        diffs.append({"target": f"其余 {len(to_change) - 20} 件", "field": "启用状态", "before": "原状态",
                      "after": _STATUS_LABELS_ZH.get(target_status, target_status)})
    card_payload = {
        "proposal_id": pid,
        "kind": "group_action",
        "title": f"{action_zh}套包：{old_title}",
        "summary": f"将{action_zh}该套包内 {len(to_change)}/{len(peers)} 件资料（生成新版本，历史原件保留）。",
        "severity": "warning" if target_status == "inactive" else "info",
        "target_count": len(to_change),
        "diffs": diffs,
        "source_note": args.source_note,
        "status": "pending",
    }
    return _save_proposal(ctx, {
        "proposal_id": pid,
        "kind": "group_action",
        "operation": args.operation,
        "group_key": args.group_key,
        "request": req.model_dump(mode="json"),
        "card": card_payload,
    }, card_payload)


def _propose_material_edit(ctx, args):
    try:
        row = ctx.library.material(ctx.user, args.material_id)
    except NotFound:
        intake.fail("material_not_found", f"未找到资料（{args.material_id}）。", 404)
    patch_data: dict = {"expected_version": row["version"]}
    diffs = []
    sensitive = False
    resigned_hit = False
    if args.name is not None and args.name != row["name"]:
        patch_data["name"] = args.name
        diffs.append({"field": "资料名称", "before": _display_val(row["name"]), "after": args.name})
    if args.status is not None and args.status != row["status"]:
        patch_data["status"] = args.status
        diffs.append({
            "field": "启用状态",
            "before": _STATUS_LABELS_ZH.get(row["status"], row["status"]),
            "after": _STATUS_LABELS_ZH.get(args.status, args.status),
        })
        if args.status == "inactive":
            sensitive = True
    prev_from = row.get("valid_from")
    prev_through = row.get("valid_through")
    if isinstance(prev_from, str):
        prev_from = date.fromisoformat(prev_from)
    if isinstance(prev_through, str):
        prev_through = date.fromisoformat(prev_through)
    next_from = prev_from
    next_through = prev_through
    if args.valid_from is not None:
        next_from = _parse_optional_iso_date(args.valid_from, "有效期起")
        if next_from != prev_from:
            patch_data["valid_from"] = next_from.isoformat() if next_from else None
            diffs.append({"field": "有效期起", "before": _display_val(prev_from), "after": _display_val(next_from)})
    if args.valid_through is not None:
        next_through = _parse_optional_iso_date(args.valid_through, "有效期至")
        if next_through != prev_through:
            patch_data["valid_through"] = next_through.isoformat() if next_through else None
            diffs.append({"field": "有效期至", "before": _display_val(prev_through), "after": _display_val(next_through)})
            sensitive = True
    if next_from and next_through and next_from > next_through:
        intake.fail("invalid_validity_period", "有效期起不能晚于有效期至。", 422)
    if args.structured_facts is not None:
        unknown = set(args.structured_facts) - set(STRUCTURED_FACT_LABELS)
        if unknown:
            intake.fail("unsupported_fact_key", f"不支持的结构化字段：{', '.join(sorted(unknown))}。", 422)
        old_facts = dict(row.get("structured_facts") or {})
        merged = dict(old_facts)
        for fk, fv in args.structured_facts.items():
            if fv is None or (isinstance(fv, str) and not fv.strip()):
                merged.pop(fk, None)
            else:
                merged[fk] = fv
        try:
            validated = MaterialPatch.model_validate({"expected_version": row["version"], "structured_facts": merged})
        except ValidationError as exc:
            raise ArchiveAssistantError(422, "invalid_structured_facts", "结构化字段取值不符合规范，请检查格式与长度。") from exc
        cleaned = validated.structured_facts or {}
        fact_changed = False
        for fk in sorted(set(old_facts) | set(cleaned)):
            if old_facts.get(fk) != cleaned.get(fk):
                fact_changed = True
                diffs.append({
                    "field": STRUCTURED_FACT_LABELS.get(fk, fk),
                    "before": _display_val(_fmt_fact_val(fk, old_facts.get(fk))),
                    "after": _display_val(_fmt_fact_val(fk, cleaned.get(fk))),
                })
                if fk in _SENSITIVE_FACT_KEYS:
                    sensitive = True
                if fk == "employment_status" and cleaned.get(fk) == "resigned" and old_facts.get(fk) != "resigned":
                    resigned_hit = True
        if fact_changed:
            patch_data["structured_facts"] = cleaned
    if args.source_note is not None:
        patch_data["source_note"] = args.source_note
    if not diffs:
        intake.fail("mutation_no_change", "所提资料字段与当前版本一致，无需修改。", 422)
    try:
        MaterialPatch.model_validate(patch_data)
    except ValidationError as exc:
        raise ArchiveAssistantError(422, "invalid_material_patch", "资料修改参数无效。") from exc
    pid = uuid4().hex
    severity = "high" if resigned_hit else ("warning" if sensitive else "info")
    card_payload = {
        "proposal_id": pid,
        "kind": "material_edit",
        "title": f"修改资料：{row['name']}（当前 v{row['version']}）",
        "summary": f"所属套包：{row.get('group_title') or '独立单件'}；共 {len(diffs)} 处字段变更，确认后生成 v{row['version'] + 1}。",
        "severity": severity,
        "target_count": 1,
        "diffs": diffs,
        "source_note": args.source_note,
        "status": "pending",
    }
    return _save_proposal(ctx, {
        "proposal_id": pid,
        "kind": "material_edit",
        "material_id": args.material_id,
        "patch": patch_data,
        "card": card_payload,
    }, card_payload)


def _propose_profile_update(ctx, args):
    unknown = set(args.fields) - set(PROFILE_LABELS)
    if unknown:
        intake.fail("unsupported_profile_field", f"不支持的公司基础档案字段：{', '.join(sorted(unknown))}。", 422)
    profile = ctx.library.profile(ctx.user)
    prev_fields = dict(profile.get("fields") or {})
    prev_sources = dict(profile.get("sources") or {})
    next_fields = {**prev_fields, **args.fields}
    next_sources = {key: prev_sources.get(key, args.source_note) for key in next_fields}
    for key in args.fields:
        next_sources[key] = args.source_note
    diffs = [
        {
            "field": PROFILE_LABELS.get(key, key),
            "before": _display_val(prev_fields.get(key)),
            "after": _display_val(args.fields[key]),
        }
        for key in sorted(args.fields)
        if prev_fields.get(key) != args.fields[key]
    ]
    if not diffs:
        intake.fail("mutation_no_change", "所提公司基础档案字段与当前版本一致，无需修改。", 422)
    revision = profile.get("revision", 0)
    try:
        req = ProfileWrite(
            expected_revision=revision,
            fields=next_fields,
            sources=next_sources,
            source_note=args.source_note,
        )
    except ValidationError as exc:
        raise ArchiveAssistantError(422, "invalid_profile_update", "公司基础档案修改参数无效。") from exc
    pid = uuid4().hex
    card_payload = {
        "proposal_id": pid,
        "kind": "profile_update",
        "title": f"修改公司基础档案（v{revision} → v{revision + 1}）",
        "summary": f"高敏感变更：共修改 {len(diffs)} 项公司核心信息，确认后立即向全员推送变更通知。",
        "severity": "high",
        "target_count": len(diffs),
        "diffs": diffs,
        "source_note": args.source_note,
        "status": "pending",
    }
    return _save_proposal(ctx, {
        "proposal_id": pid,
        "kind": "profile_update",
        "request": req.model_dump(mode="json"),
        "card": card_payload,
    }, card_payload)


def _lookup_proposal(ctx, payload, *, card_id):
    pid = payload.get("proposal_id")
    if not pid and isinstance(card_id, str) and card_id.startswith("mutation-"):
        pid = card_id[len("mutation-"):]
    if not isinstance(pid, str) or not pid:
        intake.fail("proposal_required", "缺少待确认的变更编号。", 422)
    pending = ctx.state.get("pending_mutations") or {}
    proposal = pending.get(pid)
    if not proposal:
        intake.fail("mutation_not_found", "该变更提案已过期或不存在，请重新发起。", 404)
    if proposal.get("status") != "pending":
        intake.fail("mutation_already_resolved", "该变更提案已处理，不能重复执行。", 409)
    return pid, proposal


def _cancel_mutation(ctx, payload, *, card_id):
    pid, proposal = _lookup_proposal(ctx, payload, card_id=card_id)
    proposal["status"] = "cancelled"
    receipt = "已取消本次变更，公司档案未改动。"
    card = {**proposal["card"], "status": "cancelled", "receipt": receipt}
    proposal["card"] = card
    ctx.card("mutation_proposal", card, "mutation-" + pid, True)
    return {"proposal_id": pid, "status": "cancelled", "receipt": receipt}


def _confirm_mutation(ctx, payload, *, card_id):
    pid, proposal = _lookup_proposal(ctx, payload, card_id=card_id)
    require_admin = getattr(ctx.library, "require_admin", None)
    if callable(require_admin):
        try:
            require_admin(ctx.user)
        except NotFound as exc:
            raise ArchiveAssistantError(403, "assistant_admin_required", "仅管理员账号可修改公司公共档案。") from exc
    kind = proposal["kind"]
    try:
        if kind == "personnel_status":
            total_updated = 0
            for item in proposal["items"]:
                req = PersonnelGroupStatusRequest.model_validate(item["request"])
                res = ctx.library.update_personnel_group_status(ctx.user, item["group_key"], req, source_channel="assistant")
                total_updated += int((res or {}).get("updated_count", item.get("total_count", 0)))
            receipt = f"已更新 {len(proposal['items'])} 位人员状态（同步 {total_updated} 件资料），并已推送团队通知。"
        elif kind == "group_action":
            op = proposal["operation"]
            if op == "rename":
                req = MaterialGroupRenameRequest.model_validate(proposal["request"])
                res = ctx.library.rename_material_group(ctx.user, proposal["group_key"], req, source_channel="assistant")
                receipt = f"已重命名套包为「{req.group_title}」（更新 {res.get('updated_count', 0)} 件资料），并已推送团队通知。"
            else:
                req = BatchMaterialStatusRequest.model_validate(proposal["request"])
                res = ctx.library.batch_update_status(ctx.user, req, source_channel="assistant")
                verb = "启用" if op == "activate" else "停用"
                receipt = f"已{verb}套包内 {res.get('updated_count', len(req.items))} 件资料，并已推送团队通知。"
        elif kind == "material_edit":
            patch = MaterialPatch.model_validate(proposal["patch"])
            res = ctx.library.edit_material(ctx.user, proposal["material_id"], patch, source_channel="assistant")
            ver = (res or {}).get("version")
            receipt = f"已保存资料修改{f'（新版本 v{ver}）' if ver else ''}，并已推送团队通知。"
        elif kind == "profile_update":
            req = ProfileWrite.model_validate(proposal["request"])
            res = ctx.library.put_profile(ctx.user, req, source_channel="assistant")
            rev = (res or {}).get("revision")
            receipt = f"已更新公司基础档案{f'（v{rev}）' if rev else ''}，并已向全员推送高敏感变更通知。"
        else:
            intake.fail("unknown_mutation_kind", "不支持的变更类型。", 422)
    except Conflict as exc:
        raise ArchiveAssistantError(409, "archive_conflict", "目标资料在确认前已被他人修改，请重新生成确认卡。") from exc
    except NotFound as exc:
        raise ArchiveAssistantError(404, "archive_target_not_found", "目标档案记录已不存在，请刷新后重试。") from exc
    except (ArchiveAssistantError, ValidationError):
        raise
    except Exception as exc:
        logging.getLogger(__name__).exception("Archive assistant mutation execution failed (kind=%s)", kind)
        raise ArchiveAssistantError(500, "archive_mutation_failed", "执行档案写入时发生内部错误，请查看服务端日志。") from exc
    proposal["status"] = "applied"
    card = {**proposal["card"], "status": "applied", "receipt": receipt, "notified_team": True}
    proposal["card"] = card
    ctx.card("mutation_proposal", card, "mutation-" + pid, True)
    return {"proposal_id": pid, "status": "applied", "receipt": receipt, "notified_team": True}


def _audit(ctx, args):
    packages, _ = _catalog(ctx.library, ctx.user)
    today = datetime.now(_COMPANY_TIMEZONE).date()
    flags = {
        "contract_stamp": ("has_contract_stamp", "合同签章"),
        "invoice": ("has_invoice", "发票"),
        "acceptance": ("has_acceptance", "验收"),
        "social_security": ("has_social_security", "社保"),
        "labor_contract": ("has_labor_contract", "劳动合同"),
    }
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
        if (not args.risks or "dispatch" in args.risks) and p.category == "personnel_social_security":
            p_status = personnel_fields([row.get("structured_facts") or {} for row in p.materials])
            if p_status.get("employment_status") != "resigned" and p_status.get("dispatch_status") == "assigned":
                avail = p_status.get("available_after")
                proj = p_status.get("current_project")
                avail_date = _parse_available_date(avail)
                if avail_date is not None and avail_date < today:
                    issues.append((1, f"在建占用已过预计释放日期 {avail}，请核对是否可改为可拟派"))
                if not proj and not avail:
                    issues.append((2, "已标记在建占用，但未填写当前项目与预计释放日期"))
                elif not proj:
                    issues.append((2, "已标记在建占用，但未填写当前项目名称"))
                elif not avail:
                    issues.append((2, "已标记在建占用，但未填写预计释放日期"))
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
    src_path = getattr(response, "path", None)
    hasher = sha256()
    size_bytes = 0
    try:
        with path.open("xb") as output:
            if src_path is not None:
                with Path(src_path).open("rb") as src:
                    while chunk := src.read(65536):
                        output.write(chunk)
                        hasher.update(chunk)
                        size_bytes += len(chunk)
            else:
                body_bytes = response.body
                output.write(body_bytes)
                hasher.update(body_bytes)
                size_bytes = len(body_bytes)
            output.flush()
            os.fsync(output.fileno())
    finally:
        if src_path is not None:
            try:
                Path(src_path).unlink(missing_ok=True)
            except OSError:
                pass
    meta = {"export_id": eid, "filename": filename, "group_count": len(ctx.keys()), "mode": body.mode}
    ctx.store.add_export(ctx.conn, ctx.row, **meta, storage_key=key,
                         sha256=hasher.hexdigest(), size_bytes=size_bytes)
    return ctx.card("word_download", {**meta, "include_gap_note": body.include_gap_note,
                    "download_url": f"/company/assistant/chat/exports/{eid}/download"})


def _export_zip(ctx, title: str | None = None):
    if not ctx.keys():
        intake.fail("selection_required", "请先选择需要打包的套包。")
    packages, _ = _catalog(ctx.library, ctx.user)
    selected = _selection(packages, ctx.keys())
    display_title = (title or "公司档案原件打包").strip() or "公司档案原件打包"
    stem = re.sub(r"\.zip$", "", safe_filename(display_title), flags=re.IGNORECASE).strip(" .") or "公司档案原件打包"
    filename = f"{stem[:120]}.zip"
    eid = uuid4().hex
    key = f"assistant-chat/{ctx.user}/{ctx.thread}/exports/{eid}.zip"
    path = ctx.library.store.resolve(key)
    path.parent.mkdir(exist_ok=True, parents=True)
    today_str = datetime.now(_COMPANY_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    manifest_lines = [
        f"标题：{display_title}",
        f"导出时间：{today_str}",
        f"套包数量：{len(selected)} 套",
        "",
        "说明：本压缩包按工作篮顺序导出公司公共档案已启用的原始文件；缺件与待核项均如实保留，请结合原件核对。",
        "=" * 64,
        "",
    ]
    file_count = 0
    try:
        with ZipFile(path, "w", compression=ZIP_DEFLATED, allowZip64=True) as zf:
            for idx, pkg in enumerate(selected, 1):
                folder = f"{idx:02d}_{_safe_zip_segment(pkg.title, fallback=pkg.group_key)}"
                cat_zh = _CAT_LABELS_ZH.get(pkg.category, pkg.category)
                manifest_lines.append(f"[{idx:02d}] {pkg.title}  （分类：{cat_zh} | 标识：{pkg.group_key}）")
                manifest_lines.append(f"     目录：{folder}/")
                used_names: set[str] = set()
                for file_idx, row in enumerate(pkg.materials, 1):
                    src_path = ctx.library._checked_path(row)
                    raw_fn = safe_filename(row.get("filename") or src_path.name)
                    raw_p = Path(raw_fn)
                    ext = raw_p.suffix if raw_p.suffix else src_path.suffix
                    looks_hashed = bool(re.fullmatch(r"[0-9a-f]{16,}(?:[-_][a-z]+)?", raw_p.stem, re.IGNORECASE))
                    display_label = str(row.get("name") or "").strip()
                    page_role = str((row.get("structured_facts") or {}).get("page_role") or row.get("page_role") or "").strip()
                    if looks_hashed and display_label:
                        preferred = f"{display_label}_{page_role}" if (page_role and page_role not in display_label) else display_label
                    else:
                        preferred = raw_p.stem or display_label
                    base_name = _safe_zip_segment(preferred, fallback=row.get("material_id", "file")[:8], limit=80)
                    numbered_base = base_name if re.match(r"^\d{2}_", base_name) else f"{file_idx:02d}_{base_name}"
                    candidate = f"{numbered_base}{ext}"
                    seq = 2
                    while candidate.casefold() in used_names:
                        candidate = f"{numbered_base}_{seq}{ext}"
                        seq += 1
                    used_names.add(candidate.casefold())
                    zf.write(src_path, f"{folder}/{candidate}")
                    file_count += 1
                    valid_str = f" | 有效期至 {row['valid_through']}" if row.get("valid_through") else ""
                    manifest_lines.append(f"     - {candidate}  （{row.get('name', candidate)} · v{row.get('version', 1)}{valid_str}）")
                if pkg.known_gaps:
                    manifest_lines.append(f"     ⚠ 已知缺件/待核：{'；'.join(pkg.known_gaps)}")
                else:
                    manifest_lines.append("     ✓ 当前套包无系统标注缺件提示（仍请人工核对原件）。")
                manifest_lines.append("")
            manifest_lines.insert(3, f"原件总数：{file_count} 件")
            zf.writestr("00_资料清单与缺件说明.txt", ("\r\n".join(manifest_lines)).encode("utf-8-sig"))
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
        with path.open("rb") as stream:
            checksum = sha256()
            size_bytes = 0
            while chunk := stream.read(CHUNK_BYTES):
                checksum.update(chunk)
                size_bytes += len(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    meta = {"export_id": eid, "filename": filename, "group_count": len(selected), "mode": "zip"}
    ctx.store.add_export(ctx.conn, ctx.row, **meta, storage_key=key,
                         sha256=checksum.hexdigest(), size_bytes=size_bytes)
    return ctx.card("word_download", {
        **meta,
        "file_count": file_count,
        "size_bytes": size_bytes,
        "include_gap_note": True,
        "download_url": f"/company/assistant/chat/exports/{eid}/download",
    })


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
    if name == "archive_get_company_profile":
        return _get_profile(ctx)
    if name == "archive_search":
        return _search(ctx, args)
    if name == "archive_show_results_card":
        return _show_results_card(ctx, args.group_keys)
    if name == "archive_get_group_detail":
        return _detail(ctx, args.group_keys)
    if name == "archive_read_page_text":
        return _read_page_text(ctx, args)
    if name == "archive_check_protected_pricing":
        return _check_protected_pricing(ctx, args)
    if name == "archive_read_protected_pricing_detail":
        return _read_protected_pricing_detail(ctx, args)
    if name == "archive_aggregate":
        return _aggregate(ctx, args)
    if name == "archive_audit_gaps":
        return _audit(ctx, args)
    if name == "archive_manage_selection":
        return _select(ctx, args.operation, args.group_keys)
    if name == "archive_propose_personnel_status":
        return _propose_personnel_status(ctx, args)
    if name == "archive_propose_group_action":
        return _propose_group_action(ctx, args)
    if name == "archive_propose_material_edit":
        return _propose_material_edit(ctx, args)
    if name == "archive_propose_profile_update":
        return _propose_profile_update(ctx, args)
    if name == "archive_export_zip":
        return _export_zip(ctx, args.title)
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
    if action == "rerun_search":
        raw_plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
        if not isinstance(raw_plan, dict):
            intake.fail("archive_arguments_invalid", "请提供有效的筛选条件。")
        allowed_keys = set(TOOLS["archive_search"][0].model_fields) - {"show_card"}
        clean_plan = {k: v for k, v in raw_plan.items() if k in allowed_keys and v is not None}
        clean_plan["show_card"] = True
        search_args = TOOLS["archive_search"][0].model_validate(clean_plan)
        return _search(ctx, search_args, card_identity=card_id)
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
    if action == "export_zip":
        export = ExportZip.model_validate(payload)
        return _export_zip(ctx, export.title)
    if action == "confirm_mutation":
        return _confirm_mutation(ctx, payload, card_id=card_id)
    if action == "cancel_mutation":
        return _cancel_mutation(ctx, payload, card_id=card_id)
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
