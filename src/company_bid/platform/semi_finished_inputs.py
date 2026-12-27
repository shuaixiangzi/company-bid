"""Translate a frozen platform intake into the read-only bid MCP manifest."""

from __future__ import annotations

from collections import defaultdict
from functools import partial
from hashlib import file_digest, sha256
import importlib
import json
import os
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

from ..evidence import prepare_evidence
from ..embeddings import decode_frozen_vectors
from ..intake import IntakeManifest
from ..provider import ProviderFailure
from ..storage import _sync_directory, json_bytes
from .pdf_embedded import embedded_files
from .tender_embedded_intake import ORIGINS_KEY, TenderEmbeddedOrigin, child_source_id
from .tender_ocr import (
    TEXT_UNREADABLE,
    is_plain_scan_placeholder,
    ocr_source_title,
    pdf_pages,
    read_tender_pdf,
)
from .tender_ocr_overrides import certify_overrides
from .uploads import CHUNK_BYTES, FILE_TYPES


def verified_path(source, root: Path) -> Path:
    path = Path(source["path"]).resolve(strict=True)
    if not path.is_file() or not path.is_relative_to(root.resolve()):
        raise ProviderFailure("SEMI_FINISHED_SOURCE_OUTSIDE_STORE")
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != source["sha256"]:
            raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
    return path


def verified_path_lazy(source, root: Path) -> Path:
    """Fast O(1) stat/containment check for unused archive images at run startup.

    Full SHA-256 verification runs lazily when an image is actually read, OCR'd,
    embedded into Word, or exported (or during standalone integrity audits).
    """
    try:
        path = Path(source["path"]).resolve(strict=True)
    except OSError as exc:
        raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY") from exc
    if not path.is_file() or not path.is_relative_to(root.resolve()):
        raise ProviderFailure("SEMI_FINISHED_SOURCE_OUTSIDE_STORE")
    expected_size = source.get("size_bytes")
    if isinstance(expected_size, int) and expected_size >= 0:
        try:
            if path.stat().st_size != expected_size:
                raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
        except OSError as exc:
            raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY") from exc
    return path


def write_json_binding(work: Path, name: str, value) -> dict:
    return write_binding(work, name, json_bytes(value))


def write_binding(work: Path, name: str, raw: bytes) -> dict:
    target = work / name
    with target.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(work)
    return {"path": str(target), "sha256": sha256(raw).hexdigest()}


def _proof_item_sort_key(entry) -> tuple:
    row, src, _ = entry
    sf = src.get("library_structured_facts") or {}
    role = str(sf.get("page_role") or row.get("title") or "")
    if "合同" in role and "发票" not in role and "验收" not in role and "中标" not in role and "成交" not in role:
        prio = 0
    elif "中标" in role or "成交" in role:
        prio = 1
    elif "验收" in role or "完工" in role or "竣工" in role or "交工" in role:
        prio = 2
    elif "发票" in role:
        prio = 3
    else:
        prio = 4
    return (prio, str(row.get("bundle_id") or ""), int(row.get("page_index") or 1), str(row.get("attachment_id") or ""))


def proof_groups(sources, attachments):
    """Keep page-specific source hints and unify multi-PDF/PNG files sharing one library package."""
    from .protected_pricing import sanitize_sub_item_summary

    by_id = {row["source_id"]: row for row in sources}
    groups = defaultdict(list)
    for row in attachments:
        src = by_id[row["source_refs"][0]]
        category = src.get("library_category") or "other"
        if category != "technical_reference":
            gid = src.get("library_group_id") or row.get("bundle_id") or row["attachment_id"]
            groups[gid].append((row, src, category))
    result, images = [], []
    for gid, items in groups.items():
        entries = []
        sub_items: list[dict] = []
        seen_sub_keys: set[tuple] = set()
        personnel_roles: list[dict] = []
        seen_role_keys: set[tuple] = set()
        multi_source = len({row.get("bundle_id") or row["attachment_id"] for row, _, _ in items}) > 1
        ordered = sorted(items, key=_proof_item_sort_key if multi_source else (lambda entry: entry[0].get("page_index") or 1))
        for seq_idx, (row, src, category) in enumerate(ordered, 1):
            suffix = Path(row["path"]).suffix.lower()
            pdf_page = row.get("pdf_page")
            if pdf_page is not None and suffix == ".pdf":
                media = "image/png"
            else:
                media = "image/png" if suffix == ".png" else "image/jpeg" if suffix in {".jpg", ".jpeg"} else None
            if media is None:
                raise ProviderFailure("SEMI_FINISHED_EVIDENCE_FORMAT")
            summary = src.get("library_summary", "")
            description = " | ".join(item for item in (summary, row.get("description", "")) if item)
            locator = f"pdf/page[{int(pdf_page)}]" if pdf_page is not None else src["locator"]
            image = {**{key: row[key] for key in ("title", "path", "sha256")},
                     "evidence_id": row["attachment_id"], "source_id": src["source_id"],
                     "source_sha256": src["sha256"], "locator": locator, "group_id": gid,
                     "category": category, "mime_type": media, "description": description,
                     "page_index": seq_idx if multi_source else (row.get("page_index") or 1)}
            if pdf_page is not None:
                image["pdf_page"] = int(pdf_page)
            if src.get("library_structured_facts"):
                image["structured_facts"] = src["library_structured_facts"]
                if src["library_structured_facts"].get("page_role"):
                    image["page_role"] = str(src["library_structured_facts"]["page_role"])
            if row.get("page_role"):
                image["page_role"] = str(row["page_role"])
            if "发票" in str(image.get("page_role") or "") or "发票" in str(row.get("title") or ""):
                image["contains_invoice_unit_prices"] = True
            if "分项报价" in str(image.get("page_role") or ""):
                image["contains_itemized_pricing_image"] = True
            for si in src.get("library_sub_items") or ():
                if not isinstance(si, dict):
                    continue
                clean_title = sanitize_sub_item_summary(str(si.get("title_or_summary") or ""))
                skey = (si.get("discipline_tag") or "", clean_title)
                if clean_title and skey not in seen_sub_keys:
                    seen_sub_keys.add(skey)
                    safe_si = {k: v for k, v in si.items() if k != "amount_wan"}
                    safe_si["title_or_summary"] = clean_title
                    safe_si["amount_wan"] = None
                    sub_items.append(safe_si)
            for pr in src.get("library_personnel_roles") or ():
                if not isinstance(pr, dict):
                    continue
                rkey = (pr.get("person_entity_id") or pr.get("person_name") or "", pr.get("role_category") or "", pr.get("role_name") or "")
                if pr.get("person_name") and rkey not in seen_role_keys:
                    seen_role_keys.add(rkey)
                    personnel_roles.append(pr)
            # A grouped Library description repeats a group's merged role.
            # Keep that prose available while stripping role signals from it.
            if row.get("bundle_id") and Path(src["path"]).suffix.lower() in {".png", ".jpg", ".jpeg"}:
                image["description"] = summary
                if "页面/文件角色" not in summary and not image.get("page_role"):
                    image["page_role"] = "本页未独立标注角色"
            elif src["locator"].startswith(("pdf/page[", "docx/")):
                image["description"] = row.get("description", "")
            images.append(image)
            entries.append(image["evidence_id"])
        first = ordered[0]
        if any(category != first[2] for _, _, category in ordered):
            raise ProviderFailure("SEMI_FINISHED_EVIDENCE_CATEGORY")
        group_row = {"group_id": gid, "category": first[2], "title": first[0]["title"], "evidence_ids": entries}
        if sub_items:
            group_row["sub_items"] = sub_items
        if personnel_roles:
            group_row["personnel_roles"] = personnel_roles
        result.append(group_row)
    return result, images


def verified_cards(cards, groups, images):
    candidates = {item["evidence_id"]: item["sha256"] for item in images}
    return {g["group_id"]: card for g in groups if isinstance(card := (cards or {}).get(g["group_id"]), dict)
            and card.get("verification_status", "human_verified") in {"human_verified", "auto_indexed", "unverified"}
            and card.get("source_sha256") == [candidates[key] for key in g["evidence_ids"]]}


def _freeze_archive_vectors(reference, groups, images, root, work):
    raw = verified_path(reference, root).read_bytes()
    if sha256(raw).hexdigest() != reference["sha256"]:
        raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
    try:
        payload = json.loads(raw)
        source_hashes = {row["evidence_id"]: row["sha256"] for row in images}
        bindings = {group["group_id"]: [source_hashes[key] for key in group["evidence_ids"]] for group in groups}
        decode_frozen_vectors(payload, bindings)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ProviderFailure("SEMI_FINISHED_ARCHIVE_EMBEDDING_INTEGRITY") from exc
    return write_binding(work, "archive-embeddings.private.json", raw)


def _tender_row(source, role):
    return {**{key: source[key] for key in ("source_id", "title", "path", "sha256")}, "role": role}


def _embedded_tenders(pdfs, sources, selected, work, guard):
    result = []
    known = {row["sha256"] for row in sources}
    selected_by_parent = defaultdict(dict)
    for item in selected:
        selected_by_parent[item.parent_source_id][item.sha256] = item
    parents = {row["source_id"] for row in pdfs if row["role"] == "tender"}
    if not selected_by_parent.keys() <= parents:
        raise ProviderFailure("SEMI_FINISHED_EMBEDDED_SOURCE_MISMATCH")
    for parent in pdfs:
        if parent["role"] != "tender":
            continue
        guard()
        explicit = selected_by_parent.get(parent["source_id"], {})
        initial = embedded_files(parent["path"], parent_sha256=parent["sha256"], max_bytes=30 * CHUNK_BYTES,
                                 temporary_root=work)
        inventory = {row.sha256: row for row in initial}
        if any(origin.parent_sha256 != parent["sha256"] or digest not in inventory
               or not origin.member_matches(inventory[digest]) for digest, origin in explicit.items()):
            raise ProviderFailure("SEMI_FINISHED_EMBEDDED_SOURCE_MISMATCH")
        approved = set(explicit) if explicit else {row.sha256 for row in initial if row.format in {"pdf", "docx"}}
        needed = approved - known
        if not needed:
            continue
        members = embedded_files(parent["path"], parent_sha256=parent["sha256"], max_bytes=30 * CHUNK_BYTES,
                                 temporary_root=work, include_content=needed)
        for member in members:
            if member.sha256 not in needed:
                continue
            guard()
            if member.content is None or member.format not in {"pdf", "docx"}:
                raise ProviderFailure("SEMI_FINISHED_EMBEDDED_SOURCE_MISMATCH")
            suffix, _ = FILE_TYPES[member.format]
            binding = write_binding(work, member.sha256 + suffix, member.content)
            if binding["sha256"] != member.sha256:
                raise ProviderFailure("SEMI_FINISHED_EMBEDDED_SOURCE_MISMATCH")
            result.append({**binding, "source_id": child_source_id(member.sha256), "title": member.filename,
                           "parent_id": parent["source_id"], "role": "tender"})
            known.add(member.sha256)
    return result


def _native_pdf_check(row, guard):
    with pdf_pages(row["path"], guard, render=False) as (total, pages):
        pages = list(pages)
    return {"source_id": row["source_id"], "source_sha256": row["sha256"], "total_pages": total,
            "native_text_pages": sum(page.has_native_text for page in pages),
            "image_only_pages": [page.number for page in pages if page.image_only]}


def _capture_main_ocr_error(ctx, row, page, error_code, read_scan_pages):
    ctx.capture("semi-finished-tender-ocr-error", {
        "source_id": row["source_id"], "source_sha256": row["sha256"],
        "source_title": ocr_source_title(row), "page": page,
        "error_code": error_code, "read_scan_pages": read_scan_pages,
    }, partial=True)


def freeze_inputs(ctx, data, work, guard, *, backend=None, credential=None, on_progress=None):
    from .tender_ocr_recovery import certify_recoveries

    root = ctx.executor.store.root
    if backend is None:
        backend = ctx.execution_config.get("platform_model_backend", "offline")
    intake = IntakeManifest.model_validate(data["manifest"]).model_dump(mode="json")
    roles = intake["source_roles"]
    source_ids = {s["source_id"]: s for s in intake["sources"]}
    sources = list(source_ids.values())
    tender, docx, xlsx, unread_supplements = [], [], [], []
    for source in sources:
        guard()
        role = roles[source["source_id"]]
        if role not in {"tender", "project_supplement"}:
            if role == "provenance_only" and source["source_id"].startswith("project-supplement-"):
                verified_path(source, root)
                unread_supplements.append({key: source[key] for key in ("source_id", "title", "sha256")})
            continue
        src = verified_path(source, root)
        row = _tender_row(source, role)
        if src.suffix.lower() == ".pdf":
            tender.append(row)
        elif src.suffix.lower() == ".docx":
            docx.append(row)
        elif src.suffix.lower() == ".xlsx" and role == "tender":
            xlsx.append(row)
        elif role == "tender":
            raise ProviderFailure("SEMI_FINISHED_TENDER_FORMAT")
        else:
            unread_supplements.append({key: source[key] for key in ("source_id", "title", "sha256")})
    main = next((row for row in [*tender, *docx] if row["role"] == "tender"
                 and row["source_id"] in intake["project"]["source_refs"]), None)
    if main is None:
        raise ProviderFailure("SEMI_FINISHED_MAIN_TENDER_REQUIRED")
    main_format = Path(main["path"]).suffix.lower()[1:]
    if main_format == "docx":
        docx.remove(main)
        docx.insert(0, main)
    origins = [TenderEmbeddedOrigin.model_validate(item) for item in data.get(ORIGINS_KEY, [])]
    for row in _embedded_tenders(tender, sources, origins, work, guard):
        (tender if Path(row["path"]).suffix == ".pdf" else docx).append(row)
    # Count the same physical blocks and worksheets that the reading tools expose.
    docx_blocks = 0
    main_blocks = 0
    for row in docx:
        guard()
        body = Document(row["path"]).element.body
        count = len(body.findall(qn("w:p"))) + len(body.findall(qn("w:tbl")))
        docx_blocks += count
        if row is main:
            main_blocks = count
    sheet_count = 0
    if xlsx:
        from ..tender_xlsx import read_workbook

    for row in xlsx:
        guard()
        sheet_count += len(read_workbook(Path(row["path"]), materialize=False))
    inventory = [_native_pdf_check(row, guard) for row in tender]
    project_pages_total = sum(row["total_pages"] for row in inventory)
    project_ocr_total = sum(len(row["image_only_pages"]) for row in inventory)
    finished = {"ocr_done": 0, "ocr_live": 0, "ocr_cached": 0}

    def report_progress(*, event, source=None, total_pages=0, page=None, ocr_done=0, ocr_live=0, ocr_cached=0,
                        error_code=None):
        if on_progress is not None:
            on_progress(event=event, total_pages=total_pages, page=page,
                        docx_blocks_total=docx_blocks, xlsx_sheets_total=sheet_count,
                        source_title=ocr_source_title(source) if source else None,
                        project_pages_total=project_pages_total, project_ocr_total=project_ocr_total,
                        ocr_total=project_ocr_total,
                        ocr_done=finished["ocr_done"] + ocr_done,
                        ocr_live=finished["ocr_live"] + ocr_live, ocr_cached=finished["ocr_cached"] + ocr_cached,
                        error_code=error_code)

    report_progress(event="project_open")
    overrides = certify_overrides(ctx, tender, guard)
    recoveries = certify_recoveries(ctx, tender, guard, overrides=overrides)
    scans, unread_ocr_pages, readings = [], [], []
    verified_pdf_cache: dict[str, dict] = {}
    tender_pdf_count = sum(1 for row in tender if row.get("role") == "tender")
    tender_docx_count = sum(1 for row in docx if row.get("role") == "tender")
    for row in tender:
        guard()
        # Only fail-fast per file when it is the sole tender document; multi-file bundles enforce
        # bundle-level readability after reading all files so upload order never causes a false stop.
        per_file_is_main = row is main and tender_pdf_count == 1 and tender_docx_count == 0
        records, unread, reading = read_tender_pdf(ctx, row, work, backend, guard, credential=credential,
                                                  is_main=per_file_is_main, overrides=overrides, recoveries=recoveries,
                                                  on_progress=partial(report_progress, source=row) if on_progress else None,
                                                  verified_cache_sink=verified_pdf_cache)
        scans.extend(records)
        unread_ocr_pages.extend(unread)
        readings.append(reading)
        finished["ocr_done"] += len(records) + len(unread)
        finished["ocr_live"] += reading["ocr_live_pages"]
        finished["ocr_cached"] += reading["ocr_cache_hits"] + reading["simulated_ocr_cache_hits"]
    if tender_pdf_count > 0 and tender_docx_count == 0:
        total_readable = sum(
            r["native_text_pages"] + r["ocr_read_pages"]
            for row, r in zip(tender, readings) if row.get("role") == "tender"
        )
        if total_readable == 0:
            raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED")

    # Semantic content-based tender file role classification (shared 5-role taxonomy with standalone audit;
    # zero filename regexes). Runs only on role=="tender" sources using already-read/OCR'd head text.
    from .tender_file_roles import (
        classify_tender_bundle_roles,
        extract_docx_head_excerpt,
        extract_pdf_head_excerpt,
        extract_xlsx_head_excerpt,
    )

    all_tender_sha256s = {
        row["sha256"] for row in (*tender, *docx, *xlsx) if row.get("role") == "tender"
    }
    scans_by_sid: dict[str, list[dict]] = defaultdict(list)
    for rec in scans:
        scans_by_sid[rec["source_id"]].append(rec)
    parent_sha_map = {row["source_id"]: row["sha256"] for row in (*tender, *docx, *xlsx)}
    bundle_entries: list[dict] = []
    for row in tender:
        if row.get("role") != "tender":
            continue
        excerpt, units = extract_pdf_head_excerpt(Path(row["path"]), scans_by_sid.get(row["source_id"]))
        bundle_entries.append({
            "source_id": row["source_id"],
            "sha256": row["sha256"],
            "filename": row["title"],
            "format": "pdf",
            "is_embedded": bool(row.get("parent_id")),
            "parent_id": row.get("parent_id"),
            "parent_sha256": parent_sha_map.get(row.get("parent_id") or "", ""),
            "readable_units": units,
            "head_excerpt": excerpt,
        })
    for row in docx:
        if row.get("role") != "tender":
            continue
        excerpt, units = extract_docx_head_excerpt(Path(row["path"]))
        bundle_entries.append({
            "source_id": row["source_id"],
            "sha256": row["sha256"],
            "filename": row["title"],
            "format": "docx",
            "is_embedded": bool(row.get("parent_id")),
            "parent_id": row.get("parent_id"),
            "parent_sha256": parent_sha_map.get(row.get("parent_id") or "", ""),
            "readable_units": units,
            "head_excerpt": excerpt,
        })
    for row in xlsx:
        if row.get("role") != "tender":
            continue
        excerpt, units = extract_xlsx_head_excerpt(Path(row["path"]))
        bundle_entries.append({
            "source_id": row["source_id"],
            "sha256": row["sha256"],
            "filename": row["title"],
            "format": "xlsx",
            "is_embedded": False,
            "parent_id": None,
            "parent_sha256": "",
            "readable_units": units,
            "head_excerpt": excerpt,
        })
    role_usage: dict = {}
    role_classification = classify_tender_bundle_roles(
        bundle_entries,
        backend=backend,
        credential=credential,
        cache_dir=root / "tender-file-roles-cache",
        billing_ctx=ctx,
        guard=guard,
        usage_out=role_usage,
    )
    excluded_tender_files: list[dict] = []
    if role_classification.get("classification_source") in {"llm", "llm_cached"}:
        excluded_ids = set(role_classification.get("excluded_source_ids") or [])
        role_by_sid = {r["source_id"]: r for r in role_classification.get("file_roles") or []}
        if excluded_ids:
            for row in (*tender, *docx, *xlsx):
                if row["source_id"] in excluded_ids:
                    info = role_by_sid.get(row["source_id"]) or {}
                    excluded_tender_files.append({
                        "source_id": row["source_id"],
                        "filename": row["title"],
                        "sha256": row["sha256"],
                        "role": str(info.get("role") or "suspected_unrelated"),
                        "reason": str(info.get("reason") or ""),
                    })
            tender = [row for row in tender if row["source_id"] not in excluded_ids]
            docx = [row for row in docx if row["source_id"] not in excluded_ids]
            xlsx = [row for row in xlsx if row["source_id"] not in excluded_ids]
            scans = [rec for rec in scans if rec["source_id"] not in excluded_ids]
            unread_ocr_pages = [rec for rec in unread_ocr_pages if rec["source_id"] not in excluded_ids]
        semantic_main_id = role_classification.get("main_source_id")
        if semantic_main_id:
            semantic_main = next(
                (row for row in (*tender, *docx) if row["source_id"] == semantic_main_id and row.get("role") == "tender"),
                None,
            )
            if semantic_main is not None:
                main = semantic_main
                main_format = Path(main["path"]).suffix.lower()[1:]
                if main_format == "docx":
                    docx.remove(main)
                    docx.insert(0, main)
                    body = Document(main["path"]).element.body
                    main_blocks = len(body.findall(qn("w:p"))) + len(body.findall(qn("w:tbl")))
    elif role_classification.get("file_roles"):
        # In offline/fallback mode, keep caller's explicit main_tender for deterministic test contracts.
        role_classification["main_source_id"] = main["source_id"]

    # The finally selected main tender must carry its own readable content after
    # role classification; attachments never lend readability to the main file.
    if main_format == "docx":
        body = Document(main["path"]).element.body
        if not "".join(body.itertext()).strip():
            raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED")
    elif main_format == "pdf":
        reading_by_source = {reading["source_id"]: reading for reading in readings}
        main_reading = reading_by_source.get(main["source_id"])
        if main_reading is None:
            raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED")
        main_read_scans = sum(1 for row in scans if row["source_id"] == main["source_id"])
        main_readable = main_reading["native_text_pages"] + main_reading["ocr_read_pages"]
        main_unread = sorted(
            (item for item in unread_ocr_pages if item["source_id"] == main["source_id"]),
            key=lambda item: item["page"],
        )
        if main_readable == 0:
            if main_unread:
                _capture_main_ocr_error(ctx, main, main_unread[0]["page"], TEXT_UNREADABLE, main_read_scans)
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_FAILED")
            _capture_main_ocr_error(ctx, main, main_reading.get("total_pages") or None,
                                    "SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED", main_read_scans)
            raise ProviderFailure("SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED")
        for item in main_unread:
            if is_plain_scan_placeholder(Path(main["path"]), item["page"], guard=guard):
                continue
            _capture_main_ocr_error(ctx, main, item["page"], TEXT_UNREADABLE, main_read_scans)
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_FAILED")
        if main_reading.get("unread_native_pages", 0) > 0:
            with pdf_pages(Path(main["path"]), guard, render=False) as (_, main_pages):
                painted_unread = [page.number for page in main_pages
                                  if not page.has_native_text and not page.image_only and not page.blank]
            for page in painted_unread:
                if is_plain_scan_placeholder(Path(main["path"]), page, guard=guard):
                    continue
                _capture_main_ocr_error(ctx, main, page, TEXT_UNREADABLE, main_read_scans)
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_FAILED")
            if not painted_unread:
                _capture_main_ocr_error(ctx, main, main_reading.get("total_pages") or None,
                                        TEXT_UNREADABLE, main_read_scans)
                raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_FAILED")

    attachments = list(intake["attachments"])
    selections = [item for item in intake["evidence_selections"]
                  if source_ids[item["source_id"]].get("library_category") != "technical_reference"]
    selected_sids = {item["source_id"] for item in selections}
    if selections:
        for item in selections:
            verified_path(source_ids[item["source_id"]], root)
        converted = prepare_evidence(ctx, sources, selections, root)
        sources.extend(converted["sources"])
        attachments.extend(converted["attachments"])
    for src in list(sources):
        lazy_pages = src.get("library_lazy_pdf_pages")
        if (not lazy_pages or src["source_id"] in selected_sids
                or src.get("library_category") == "technical_reference"):
            continue
        gid = src.get("library_group_id") or src["source_id"]
        total_p = len(lazy_pages)
        title = "营业执照" if src.get("library_category") == "business_license" else src["title"]
        for entry in lazy_pages:
            pno = int(entry["page"])
            role_hint = str(entry.get("page_role") or "").strip()
            desc = f"固定资料库 PDF 原件（第{pno}/{total_p}页" + (f"：{role_hint}" if role_hint else "") + "）。"
            attachments.append({
                "attachment_id": f"{src['source_id']}-p{pno:03d}",
                "title": title,
                "path": src["path"],
                "sha256": src["sha256"],
                "source_refs": [src["source_id"]],
                "description": desc,
                "bundle_id": gid,
                "page_index": pno,
                "page_count": total_p,
                "pdf_page": pno,
                **({"page_role": role_hint} if role_hint else {}),
            })
    group_rows, image_rows = proof_groups(sources, attachments)
    eager_hash = os.environ.get("COMPANY_BID_EAGER_ARCHIVE_HASH", "").strip().lower() in {"1", "true", "yes"}
    check_image = verified_path if eager_hash else verified_path_lazy
    checked_files: set[tuple[str, str]] = set()
    for image in image_rows:
        file_key = (image["path"], image["sha256"])
        if file_key in checked_files:
            continue
        guard()
        check_image(image, root)
        checked_files.add(file_key)

    # Facts submitted to the profile are claims with an explicit source,
    # distinct from a model inference or an imported historical archive card.
    relevant = {ref for fact in intake["facts"] for ref in fact["source_refs"]}
    for ref in sorted(relevant):
        guard()
        verified_path(source_ids[ref], root)
    facts = [{**fact, "status": "verified_company_profile"} for fact in intake["facts"]]
    overlay = verified_cards(data.get("platform_archive_cards", {}), group_rows, image_rows)
    company_ocr_rows = [
        row for row in (data.get("platform_archive_pdf_ocr") or [])
        if isinstance(row, dict) and row.get("source_sha256") and row.get("text")
    ]
    from .tender_ocr import PDF_READING_POLICY_CURRENT

    def frozen_pdf(row):
        return {**row, "pdf_reading_policy": PDF_READING_POLICY_CURRENT}

    manifest = {"schema_version": 1, "main_tender": {"format": main_format, "source_id": main["source_id"]},
                "pdf": frozen_pdf(main) if main_format == "pdf" else None,
                "pdfs": [frozen_pdf(row) for row in tender if row is not main],
                "docx": docx, "xlsx": xlsx, "groups": group_rows, "evidence": image_rows,
                "unread_supplements": unread_supplements,
                "run_id": getattr(ctx, "run_id", ""),
                "allow_protected_pricing_detail": bool(ctx.execution_config.get("allow_protected_pricing_detail") is True),
                "company": intake["company"], "facts": write_json_binding(work, "facts.private.json", facts),
                "ocr": write_json_binding(work, "ocr.private.json", company_ocr_rows)}
    snapshot_meta = data.get("platform_library_snapshot") or {}
    if snapshot_meta.get("frozen_catalog_revision") is not None:
        manifest["frozen_catalog_revision"] = snapshot_meta["frozen_catalog_revision"]
        manifest["snapshot_mode"] = snapshot_meta.get("snapshot_mode", "full")
    if scans:
        manifest["tender_ocr"] = write_json_binding(work, "tender-ocr.private.json",
            sorted(scans, key=lambda item: (item["source_id"], item["page"])))
    if unread_ocr_pages:
        manifest["unread_ocr_pages"] = unread_ocr_pages
    if overlay:
        manifest["verified_cards"] = write_json_binding(work, "verified-cards.private.json", {"cards": overlay})
    if reference := data.get("platform_archive_embeddings"):
        manifest["archive_embeddings"] = _freeze_archive_vectors(reference, group_rows, image_rows, root, work)
    if role_classification.get("file_roles"):
        manifest["tender_file_roles"] = write_json_binding(work, "tender-file-roles.private.json", role_classification)
    if excluded_tender_files:
        manifest["excluded_tender_files"] = excluded_tender_files
    if writing_habits := data.get("platform_writing_habits"):
        manifest["writing_habits"] = write_json_binding(work, "writing-habits.private.json", list(writing_habits))
    if letter_templates := data.get("platform_letter_templates"):
        manifest["letter_templates"] = write_json_binding(work, "letter-templates.private.json", list(letter_templates))
    active_pdf_ids = {row["source_id"] for row in tender}
    filtered_pdf_cache = {sid: entry for sid, entry in verified_pdf_cache.items() if sid in active_pdf_ids}
    if filtered_pdf_cache:
        write_json_binding(work, "tender-pdf-verified.private.json", filtered_pdf_cache)
    raw_expired = data.get("platform_expired_certificates")
    if raw_expired is None:
        raw_expired = data.get("platform_expired_credentials")
    if isinstance(raw_expired, list):
        expired_certs = [item for item in raw_expired if isinstance(item, dict)]
        if expired_certs:
            manifest["expired_certificates"] = write_json_binding(
                work, "expired-certificates.private.json", expired_certs
            )
    if unpack_ref := data.get("platform_tender_unpack"):
        raw_unpack = verified_path(unpack_ref, root).read_bytes()
        if sha256(raw_unpack).hexdigest() != unpack_ref["sha256"]:
            raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
        manifest["tender_unpack"] = write_binding(work, "tender-unpack.private.json", raw_unpack)
    if decision := data.get("platform_project_decisions"):
        raw = verified_path(decision, root).read_bytes()
        if sha256(raw).hexdigest() != decision["sha256"]:
            raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
        package = importlib.import_module("deepseek_harness.freeze_blind")
        source_id, authorizations = package.project_decisions(raw, all_tender_sha256s or main["sha256"])
        manifest["authorization_source"] = {"source_id": source_id,
            **write_binding(work, "project-decisions-original.private.json", raw)}
        manifest["authorizations"] = write_json_binding(work, "project-decisions.private.json", authorizations)
    binding = write_json_binding(work, "manifest.private.local.json", manifest)
    ocr_summary = {key: sum(reading[key] for reading in readings) for key in (
        "ocr_calls", "ocr_cache_hits", "simulated_ocr_calls", "simulated_ocr_cache_hits", "native_text_pages",
        "blank_pages", "pua_symbol_pages", "pua_symbol_count", "unread_native_pages", "ocr_read_pages", "ocr_unread_pages")}
    ocr_summary.update(project_pages_total=project_pages_total, project_ocr_total=project_ocr_total)
    ocr_summary.update(tender_docx_blocks_total=docx_blocks, tender_xlsx_sheets_total=sheet_count,
                       main_tender_format=main_format, docx_default_source_id=docx[0]["source_id"] if docx else None,
                       xlsx_default_source_id=xlsx[0]["source_id"] if xlsx else None)
    if main_format == "docx":
        ocr_summary["tender_main_docx_blocks_total"] = main_blocks
    ocr_summary["tender_file_roles_usage"] = role_usage
    capture = ctx.capture("semi-finished-tender-ocr-summary", {"manifest_sha256": binding["sha256"],
                          "sources": readings, **ocr_summary})
    if (scans or unread_ocr_pages) and capture["status"] != "captured":
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
    return binding, intake["project"]["name"], ocr_summary
