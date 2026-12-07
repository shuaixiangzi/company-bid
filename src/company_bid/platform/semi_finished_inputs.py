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
from .tender_ocr import ocr_source_title, pdf_pages, read_tender_pdf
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


def proof_groups(sources, attachments):
    """Keep page-specific source hints and the installed library's bundle IDs."""
    by_id = {row["source_id"]: row for row in sources}
    groups = defaultdict(list)
    for row in attachments:
        src = by_id[row["source_refs"][0]]
        category = src.get("library_category") or "other"
        if category != "technical_reference":
            groups[row.get("bundle_id") or row["attachment_id"]].append((row, src, category))
    result, images = [], []
    for gid, items in groups.items():
        entries = []
        for row, src, category in sorted(items, key=lambda entry: entry[0].get("page_index") or 1):
            suffix = Path(row["path"]).suffix.lower()
            media = "image/png" if suffix == ".png" else "image/jpeg" if suffix in {".jpg", ".jpeg"} else None
            if media is None:
                raise ProviderFailure("SEMI_FINISHED_EVIDENCE_FORMAT")
            summary = src.get("library_summary", "")
            description = " | ".join(item for item in (summary, row.get("description", "")) if item)
            image = {**{key: row[key] for key in ("title", "path", "sha256")},
                     "evidence_id": row["attachment_id"], "source_id": src["source_id"],
                     "source_sha256": src["sha256"], "locator": src["locator"], "group_id": gid,
                     "category": category, "mime_type": media, "description": description,
                     "page_index": row.get("page_index") or 1}
            if src.get("library_structured_facts"):
                image["structured_facts"] = src["library_structured_facts"]
            # A grouped Library description repeats a group's merged role.
            # Keep that prose available while stripping role signals from it.
            if row.get("bundle_id") and Path(src["path"]).suffix.lower() in {".png", ".jpg", ".jpeg"}:
                image["description"] = summary
                if "页面/文件角色" not in summary:
                    image["page_role"] = "本页未独立标注角色"
            elif src["locator"].startswith(("pdf/page[", "docx/")):
                image["description"] = row.get("description", "")
            images.append(image)
            entries.append(image["evidence_id"])
        first = items[0]
        if any(category != first[2] for _, _, category in items):
            raise ProviderFailure("SEMI_FINISHED_EVIDENCE_CATEGORY")
        result.append({"group_id": gid, "category": first[2], "title": first[0]["title"], "evidence_ids": entries})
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
    for row in tender:
        guard()
        records, unread, reading = read_tender_pdf(ctx, row, work, backend, guard, credential=credential,
                                                  is_main=row is main, overrides=overrides, recoveries=recoveries,
                                                  on_progress=partial(report_progress, source=row) if on_progress else None)
        scans.extend(records)
        unread_ocr_pages.extend(unread)
        readings.append(reading)
        finished["ocr_done"] += len(records) + len(unread)
        finished["ocr_live"] += reading["ocr_live_pages"]
        finished["ocr_cached"] += reading["ocr_cache_hits"] + reading["simulated_ocr_cache_hits"]

    attachments = list(intake["attachments"])
    selections = [item for item in intake["evidence_selections"]
                  if source_ids[item["source_id"]].get("library_category") != "technical_reference"]
    if selections:
        for item in selections:
            verified_path(source_ids[item["source_id"]], root)
        converted = prepare_evidence(ctx, sources, selections, root)
        sources.extend(converted["sources"])
        attachments.extend(converted["attachments"])
    group_rows, image_rows = proof_groups(sources, attachments)
    eager_hash = os.environ.get("COMPANY_BID_EAGER_ARCHIVE_HASH", "").strip().lower() in {"1", "true", "yes"}
    check_image = verified_path if eager_hash else verified_path_lazy
    for image in image_rows:
        guard()
        check_image(image, root)

    # Facts submitted to the profile are claims with an explicit source,
    # distinct from a model inference or an imported historical archive card.
    relevant = {ref for fact in intake["facts"] for ref in fact["source_refs"]}
    for ref in sorted(relevant):
        guard()
        verified_path(source_ids[ref], root)
    facts = [{**fact, "status": "verified_company_profile"} for fact in intake["facts"]]
    overlay = verified_cards(data.get("platform_archive_cards", {}), group_rows, image_rows)
    manifest = {"schema_version": 1, "main_tender": {"format": main_format, "source_id": main["source_id"]},
                "pdf": main if main_format == "pdf" else None, "pdfs": [row for row in tender if row is not main],
                "docx": docx, "xlsx": xlsx, "groups": group_rows, "evidence": image_rows,
                "unread_supplements": unread_supplements,
                "company": intake["company"], "facts": write_json_binding(work, "facts.private.json", facts),
                "ocr": write_json_binding(work, "ocr.private.json", [])}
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
    if decision := data.get("platform_project_decisions"):
        raw = verified_path(decision, root).read_bytes()
        if sha256(raw).hexdigest() != decision["sha256"]:
            raise ProviderFailure("SEMI_FINISHED_SOURCE_INTEGRITY")
        package = importlib.import_module("deepseek_harness.freeze_blind")
        source_id, authorizations = package.project_decisions(raw, main["sha256"])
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
    capture = ctx.capture("semi-finished-tender-ocr-summary", {"manifest_sha256": binding["sha256"],
                          "sources": readings, **ocr_summary})
    if (scans or unread_ocr_pages) and capture["status"] != "captured":
        raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
    return binding, intake["project"]["name"], ocr_summary
