"""Publish human-reviewed intake pages in the existing company library transaction."""

from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4
import json

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .archive_assistant_intake import (_image_path, _session_operation, _session_path, checked_session_file,
                                       older_social_security, target_groups)
from .archive_assistant_provider import ArchiveAssistantError
from .archive_index import (active_material_rows, archive_documents, archive_overrides, group_id, package_hashes,
                            package_index, sync_current_archive_embeddings)
from .bulk_archive_ingest import ReviewedCards, _archive_object, _update_overrides
from .library_m3 import _MATERIALS, MaterialWrite
from .uploads import IncomingFile, safe_filename


def _error(code, message, status=422):
    return ArchiveAssistantError(status, code, message)


def _validate_selection(body, pages):
    seen_pages = set()
    seen_deactivation = set()
    groups = []
    for group in body.groups:
        selected = []
        if len(set(group.deactivate_material_ids)) != len(group.deactivate_material_ids):
            raise _error("intake_duplicate_material", "同一旧资料只能选择停用一次。")
        for material in group.deactivate_material_ids:
            if material in seen_deactivation:
                raise _error("intake_duplicate_material", "同一旧资料只能选择停用一次。")
            seen_deactivation.add(material)
        for item in group.items:
            if item.page_id in seen_pages or item.page_id not in pages:
                raise _error("intake_invalid_page_selection", "页面不属于该会话或被重复选择。")
            seen_pages.add(item.page_id)
            if item.include:
                selected.append(item)
        if not selected and group.deactivate_material_ids:
            raise _error("intake_replacement_required", "请保留对应新社保页后再选择停用旧页。")
        if selected:
            groups.append((group, selected))
    if not groups:
        raise _error("intake_no_selected_pages", "请至少保留一页后提交档案。")
    return groups


def _prepare_values(group, items, existing, pages, new_group_keys=None):
    if group.action == "append_existing":
        target = existing.get((group.category, group.target_group_key))
        if target is None:
            raise _error("intake_target_group_unavailable", "指定套包已变更，请重新核对归组。", 409)
        key, title = target["group_key"], target["group_title"]
    else:
        if group.target_group_key or group.deactivate_material_ids:
            raise _error("intake_invalid_new_group", "只有归入已有套包时才可选择停用旧资料。")
        title = group.group_title.strip()
        merge_sig = (group.category, title.casefold())
        if new_group_keys is not None and merge_sig in new_group_keys:
            key = new_group_keys[merge_sig]
        else:
            key = "assist-" + uuid4().hex
            if new_group_keys is not None:
                new_group_keys[merge_sig] = key
    prepared = []
    for item in items:
        facts = {name: value for name, value in item.structured_facts.items() if name != "page_role"}
        if item.page_role:
            facts["page_role"] = item.page_role
        try:
            material = MaterialWrite(name=item.name, category=group.category, status="active", group_key=key,
                                     group_title=title, valid_from=item.valid_from, valid_through=item.valid_through,
                                     structured_facts=facts)
        except ValidationError as exc:
            raise _error("intake_invalid_material_fields", "请核对资料字段、选定角色及有效期。") from exc
        prepared.append((pages[item.page_id], material))
    return key, prepared


def _deactivation_rows(group, prepared, current, stored, viewed_versions):
    rows = []
    if not group.deactivate_material_ids:
        return rows
    for material_id in group.deactivate_material_ids:
        row = current.get(material_id)
        old_facts = row["structured_facts"] if row else {}
        if (row is None or row["version"] != viewed_versions.get(material_id)
                or row["category"] != "personnel_social_security" or row["group_key"] != group.target_group_key
                or not any(page["image_sha256"] != row["sha256"]
                    and stored.get((group.category, group.target_group_key, page["image_sha256"]), {}).get("status", "active")
                    in {"active", "inactive"}
                    and older_social_security(
                    old_facts.get("page_role", ""), old_facts,
                    values.structured_facts.get("page_role", ""), values.structured_facts,
                ) for page, values in prepared)):
            raise _error("intake_deactivation_unavailable", "只能停用同一套包中同一人员较早的社保页，请重新核对。", 409)
        rows.append(row)
    return rows


def _publish_page(library, connection, actor_id, session_id, paths, page, values, read, known, verified, *, previous=None):
    original_path, image_path = paths
    original_ref = (previous["source_metadata"] or {}).get("original") if previous else None
    if original_ref and original_ref["sha256"] == page["source_sha256"]:
        library._checked_path(original_ref)
    else:
        original = IncomingFile(original_path, page["filename"], page["source_sha256"], page["source_size"])
        original_ref = _archive_object(library, connection, original, page["source_format"], known)
    name = safe_filename(f"{Path(page['filename']).stem[:170]}-p{page['physical_page']:03d}.png")
    if previous is None:
        image = IncomingFile(image_path, name, page["image_sha256"], page["image_size"])
        reference = _archive_object(library, connection, image, "png", known)
        material_id, version = uuid4().hex, 1
    else:
        reference = previous
        material_id, version = previous["material_id"], previous["version"] + 1
    origin = {"basis": "archive_assistant_intake", "intake_session_id": session_id, "actor_id": actor_id,
              "source_page": page["physical_page"], "source_page_count": page["source_pages"],
              "relative_path": page["relative_path"], "source_filename": page["filename"], "original": original_ref,
              "page_sha256": page["image_sha256"], "container": page["container"],
              "ocr_status": read["ocr_status"], "ocr_error_code": read["ocr_error_code"],
              "verification_status": "human_verified" if verified else "auto_indexed"}
    library._insert_material(connection, actor_id, material_id, version, reference["artifact_id"], values, name, "png", origin)
    return {**reference, "material_id": material_id, "version": version, "status": values.status}


def _card_reviews(bindings, reviewed_pages, active):
    active_pages = defaultdict(set)
    for row in active:
        if row["group_key"]:
            active_pages[group_id(row["category"], row["group_key"])].add(row["sha256"])
    return ReviewedCards(schema_version="bid.package-cards.v1", cards={
        group: {"source_sha256": hashes, "verification_status": "human_verified",
                "review_note": "经办在档案辅助录入时确认本套包全部在用原图。"}
        for group, hashes in bindings.items()
        if group in reviewed_pages and (set(hashes) | active_pages[group]) <= reviewed_pages[group]
    })


def commit_session(library, actor_id, session_id, body, *, chat_thread_id=None, transaction=None):
    root, state = _session_path(library, actor_id, session_id)
    if state.get("chat_thread_id") != chat_thread_id:
        raise _error("intake_session_unavailable", "该录入会话不可用。", 404)
    pages = {page["page_id"]: page for page in state["pages"]}
    with _session_operation(library, session_id), (nullcontext(transaction) if transaction is not None
                                                  else library.db._transaction()) as connection:
        library.db._actor(connection, actor_id, lock=True)
        library._company(connection, write=True)
        if connection.execute("SELECT 1 FROM company_assistant_intake_commits WHERE session_id = %s", (session_id,)).fetchone():
            raise _error("intake_already_committed", "该录入会话已提交档案库。", 409)
        if not (root / "draft.json").is_file():
            raise _error("intake_analysis_required", "请先完成录入草案并核对。", 409)
        reads = json.loads((root / "readings.json").read_bytes())
        version_file = root / "analysis-material-versions.json"
        viewed_versions = json.loads(version_file.read_bytes()) if version_file.is_file() else {}
        groups = _validate_selection(body, pages)
        active = active_material_rows(connection)
        current = {row["material_id"]: row for row in active}
        existing = target_groups(active)
        prepared = []
        new_group_keys = {}
        for group, items in groups:
            key, values = _prepare_values(group, items, existing, pages, new_group_keys)
            prepared.append((group, key, values))
        latest = connection.execute(_MATERIALS + """
            WHERE v.group_key = ANY(%s) AND
              v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
        """, (list({key for _, key, _ in prepared}),)).fetchall()
        existing_pages = {}
        for row in latest:
            identity = row["category"], row["group_key"], row["sha256"]
            if row["status"] == "active" or identity not in existing_pages:
                existing_pages[identity] = row
        deactivations = [_deactivation_rows(group, views, current, existing_pages, viewed_versions)
                         for group, _, views in prepared]
        known_objects = {}
        checked_originals = {}
        reviewed_pages = defaultdict(set)
        result = {"created_count": 0, "reused_count": 0, "deactivated_count": 0, "group_keys": [], "groups": []}
        group_summaries = {}
        provenance = {"schema_version": "bid.assistant-intake-commit-audit.v1", "session_id": session_id,
                      "pages": [], "deactivated_material_ids": []}
        for (group, key, views), old_rows in zip(prepared, deactivations, strict=True):
            result["group_keys"].append(key)
            title = views[0][1].group_title or group.group_title
            summary = group_summaries.setdefault(
                (group.category, key),
                {"group_key": key, "category": group.category, "group_title": title,
                 "action": group.action, "created_count": 0, "reused_count": 0},
            )
            for page, values in views:
                identity = group.category, key, page["image_sha256"]
                image_path = _image_path(library, root, page)
                source_file = page["source_file"]
                if source_file not in checked_originals:
                    checked_originals[source_file] = checked_session_file(
                        library, root, f"originals/{source_file}", page["source_sha256"], page["source_size"])
                material = existing_pages.get(identity)
                if material is not None:
                    library._checked_path(material)
                    result["reused_count"] += 1
                    summary["reused_count"] += 1
                else:
                    result["created_count"] += 1
                    summary["created_count"] += 1
                disposition = "reused"
                if material is None or material["status"] == "inactive":
                    disposition = "created" if material is None else "reactivated"
                    material = _publish_page(library, connection, actor_id, session_id,
                                             (checked_originals[source_file], image_path), page, values,
                                             reads[page["page_id"]], known_objects, body.mark_human_verified, previous=material)
                    existing_pages[identity] = material
                provenance["pages"].append({"page_id": page["page_id"], "source_sha256": page["source_sha256"],
                                            "physical_page": page["physical_page"], "rendered_png_sha256": page["image_sha256"],
                                            "material_id": material["material_id"], "material_version": material["version"],
                                            "disposition": disposition})
                if body.mark_human_verified:
                    reviewed_pages[group_id(group.category, key)].add(page["image_sha256"])
            for row in old_rows:
                library._append_status_version(connection, actor_id, row, "inactive")
                result["deactivated_count"] += 1
                provenance["deactivated_material_ids"].append(row["material_id"])
        result["group_keys"] = list(dict.fromkeys(result["group_keys"]))
        result["groups"] = list(group_summaries.values())
        from .archive_entities import async_index_enabled, sync_entity_from_materials
        from .archive_index import sync_scoped_archive_embeddings
        from .archive_retrieval import sync_hybrid_multi_vectors_best_effort

        touched_targets = sorted({(group.category, key, None) for group, key, _ in prepared})
        touched_eids = []
        for cat, gkey, mid in touched_targets:
            eid = sync_entity_from_materials(
                connection, category=cat, group_key=gkey, material_id=mid,
                actor_id=actor_id, store=library.store, reason="assistant_intake_commit", enqueue_outbox=True,
            )
            if eid:
                touched_eids.append(eid)
        fresh_active = active_material_rows(connection)
        archive_groups, evidence = archive_documents(fresh_active)
        bindings = package_hashes(archive_groups, evidence)
        if reviewed_pages:
            _update_overrides(connection, actor_id, _card_reviews(bindings, reviewed_pages, fresh_active), bindings)
        if not async_index_enabled():
            hv = sync_hybrid_multi_vectors_best_effort(connection, library, touched_eids)
            sync_scoped_archive_embeddings(
                connection, touched_targets, library=library, mark_outbox_done=bool(hv.get("dashscope_ok", True))
            )
        result["archive_summary"] = package_index(archive_groups, evidence, archive_overrides(connection, bindings)).summary()
        connection.execute("INSERT INTO company_assistant_intake_commits (session_id, actor_id, receipt) VALUES (%s,%s,%s)",
                           (session_id, actor_id, Jsonb(result)))
        connection.execute("INSERT INTO audit_events (action, actor_id, provenance) VALUES (%s,%s,%s)",
                           ("company.assistant.intake_commit", actor_id, Jsonb(provenance)))
        return result
