"""HTTP endpoints for the M3 company library and uploaded project files."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from ..models import Sha256
from ..provider import ProviderFailure
from .library_m3 import (BatchMaterialStatusRequest, BatchVerifyEntitiesRequest, GroupKey, Library,
                         MaterialGroupRenameRequest, MaterialPatch, MaterialWrite, PackageCardUpdateRequest,
                         PersonnelGroupStatusRequest, ProfileWrite)
from .uploads import FILE_TYPES, LibraryProblem, stream_upload
from .letter_templates import LetterTemplateCreate, LetterTemplatePatch, LetterTemplateSampleRequest
from .writing_habits import WritingHabitCreate, WritingHabitPatch, WritingHabitSampleRequest


def _opaque_id(value):
    return UUID(value).hex


OpaqueId = Annotated[str, BeforeValidator(_opaque_id)]
_UPLOAD_SCHEMA = {
    "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "properties": {"file": {"type": "string", "format": "binary"},
                                         "metadata": {"type": "string", "description": "资料元数据 JSON"}},
        "required": ["file", "metadata"],
    }}}},
}
_INPUT_SCHEMA = {
    "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "properties": {"file": {"type": "string", "format": "binary"},
                                         "purpose": {"type": "string", "enum": ["tender", "supplement"],
                                                     "description": "招标区 PDF、DOCX 可作主件，XLSX 仅作官方附件。"}},
        "required": ["file", "purpose"],
    }}}},
}


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContractSubItemWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sub_item_id: str | None = Field(default=None, max_length=220)
    discipline_tag: str | None = Field(default=None, max_length=64)
    title_or_summary: str = Field(min_length=1, max_length=600)
    amount_wan: float | None = Field(default=None, ge=0)
    source_pages: list[int] = Field(default_factory=list, max_length=50)
    source_quote: str | None = Field(default=None, max_length=400)


class ContractSubItemsReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sub_items: list[ContractSubItemWrite] = Field(default_factory=list, max_length=100)
    version: int | None = Field(None, ge=1, le=2**31 - 1)


class ContractPersonnelRoleWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person_entity_id: str | None = Field(default=None, max_length=200)
    person_name: str = Field(default="", max_length=80)
    role_category: str | None = Field(default=None, max_length=40)
    role_name: str = Field(default="", max_length=80)
    binding_status: str | None = Field(default=None, max_length=40)
    evidence_source: str | None = Field(default=None, max_length=40)
    source_pages: list[int] = Field(default_factory=list, max_length=30)
    source_quote: str | None = Field(default=None, max_length=300)


class ContractPersonnelRolesReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[ContractPersonnelRoleWrite] = Field(default_factory=list, max_length=50)


class PdfPageRoleUpdateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_no: int = Field(ge=1, le=10000)
    page_role: str = Field(default="", max_length=80)


class PdfPageRolesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str = Field(min_length=1, max_length=200)
    pages: list[PdfPageRoleUpdateItem] = Field(min_length=1, max_length=200)


class DriveSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_path: str = Field(min_length=1, max_length=500)
    ledger_path: str | None = Field(default=None, max_length=500)
    hot_since_year: int = Field(default=2023, ge=1990, le=2100)
    hot_only: bool = False
    include_unclassified: bool = False


class BatchEnrichRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    entity_ids: list[str] | None = Field(default=None, max_length=200)
    category: str = Field(default="performance_contract", max_length=64)
    hot_since_year: int = Field(default=2023, ge=1990, le=2100)
    only_unverified: bool = True
    include_ai_extracted: bool = False
    limit: int = Field(default=10, ge=1, le=500)
    full_ocr_limit: int = Field(default=40, ge=5, le=120)
    ocr_engine: Literal["auto", "intranet_paddle", "dashscope", "deepseek", "offline"] = "auto"
    redact_sensitive: bool = True


def _allowed_sync_roots() -> list[Path]:
    raw = os.environ.get("COMPANY_BID_SYNC_ALLOWED_ROOTS", "").strip()
    if not raw:
        return []
    out: list[Path] = []
    for part in raw.split(os.pathsep):
        cleaned = part.strip()
        if not cleaned:
            continue
        p = Path(cleaned)
        if p.is_dir() and not p.is_symlink():
            resolved = p.resolve()
            if resolved not in out:
                out.append(resolved)
    return out


def _resolve_within_allowed_roots(raw_path: str, *, expect_dir: bool) -> Path:
    roots = _allowed_sync_roots()
    if not roots:
        raise LibraryProblem("sync_root_not_configured")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise LibraryProblem("sync_path_forbidden")
    if candidate.is_symlink():
        raise LibraryProblem("sync_path_forbidden")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise LibraryProblem("sync_path_not_found") from exc
    if not any(resolved.is_relative_to(r) for r in roots):
        raise LibraryProblem("sync_path_forbidden")
    if expect_dir and not resolved.is_dir():
        raise LibraryProblem("sync_path_not_found")
    if not expect_dir and not resolved.is_file():
        raise LibraryProblem("sync_path_not_found")
    return resolved


def install_library_routes(app: FastAPI, library: Library, current_user):
    from .archive_assistant_export import install_export_routes
    from .archive_assistant_intake import install_intake_routes
    from .archive_assistant_provider import ArchiveAssistantError

    @app.exception_handler(ArchiveAssistantError)
    async def assistant_error(_, exc: ArchiveAssistantError):
        return JSONResponse({"detail": exc.code, "error": {"code": exc.code, "message": exc.message}},
                            status_code=exc.status)

    install_intake_routes(app, library, current_user)
    install_export_routes(app, library, current_user)
    router = APIRouter()

    @app.exception_handler(LibraryProblem)
    async def library_error(_, exc: LibraryProblem):
        return JSONResponse(
            {"detail": exc.code, "error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status,
        )

    @router.get("/company/profile")
    def company_profile(actor: dict = Depends(current_user)):
        return library.profile(actor["user_id"])

    @router.put("/company/profile")
    def revise_company_profile(body: ProfileWrite, actor: dict = Depends(current_user)):
        return library.put_profile(actor["user_id"], body)

    @router.get("/company/writing-habits")
    def company_writing_habits(
        enabled_only: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        return library.list_writing_habits(actor["user_id"], enabled_only=enabled_only)

    @router.post("/company/writing-habits", status_code=201)
    def create_company_writing_habit(body: WritingHabitCreate, actor: dict = Depends(current_user)):
        return library.create_writing_habit(actor["user_id"], body)

    @router.patch("/company/writing-habits/{habit_id}")
    def update_company_writing_habit(habit_id: str, body: WritingHabitPatch, actor: dict = Depends(current_user)):
        return library.update_writing_habit(actor["user_id"], habit_id, body)

    @router.delete("/company/writing-habits/{habit_id}", status_code=204)
    def delete_company_writing_habit(habit_id: str, actor: dict = Depends(current_user)):
        library.delete_writing_habit(actor["user_id"], habit_id)
        return Response(status_code=204)

    @router.post("/company/writing-habits/reset-defaults")
    def reset_company_writing_habits(actor: dict = Depends(current_user)):
        return library.reset_writing_habits(actor["user_id"])

    @router.post("/company/writing-habits/sample-docx")
    def preview_writing_habit_sample_docx(body: WritingHabitSampleRequest, actor: dict = Depends(current_user)):
        content, filename = library.render_writing_habit_sample(actor["user_id"], body)
        return Response(content, media_type=FILE_TYPES["docx"][1], headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        })

    @router.get("/company/writing-habits/{habit_id}/sample-docx")
    def download_writing_habit_sample_docx(habit_id: str, actor: dict = Depends(current_user)):
        content, filename = library.render_writing_habit_sample(actor["user_id"], habit_id=habit_id)
        return Response(content, media_type=FILE_TYPES["docx"][1], headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        })

    @router.post("/company/writing-habits/extract-from-docx")
    async def extract_company_writing_habit_from_docx(request: Request, actor: dict = Depends(current_user)):
        from .writing_habit_extractor import MAX_HABIT_SNIPPET_BYTES

        await run_in_threadpool(library.require_admin, actor["user_id"])
        async with stream_upload(
            request,
            library.temporary_root,
            fields=frozenset({"user_hint"}),
            max_bytes=min(library.max_upload_bytes, MAX_HABIT_SNIPPET_BYTES),
        ) as (incoming, values):
            return await run_in_threadpool(
                library.extract_writing_habit_from_docx,
                actor["user_id"],
                incoming,
                user_hint=str(values.get("user_hint") or ""),
            )

    @router.get("/company/letter-templates")
    def company_letter_templates(
        enabled_only: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        return library.list_letter_templates(actor["user_id"], enabled_only=enabled_only)

    @router.post("/company/letter-templates", status_code=201)
    def create_company_letter_template(body: LetterTemplateCreate, actor: dict = Depends(current_user)):
        return library.create_letter_template(actor["user_id"], body)

    @router.patch("/company/letter-templates/{template_id}")
    def update_company_letter_template(template_id: str, body: LetterTemplatePatch, actor: dict = Depends(current_user)):
        return library.update_letter_template(actor["user_id"], template_id, body)

    @router.delete("/company/letter-templates/{template_id}", status_code=204)
    def delete_company_letter_template(template_id: str, actor: dict = Depends(current_user)):
        library.delete_letter_template(actor["user_id"], template_id)
        return Response(status_code=204)

    @router.post("/company/letter-templates/reset-defaults")
    def reset_company_letter_templates(actor: dict = Depends(current_user)):
        return library.reset_letter_templates(actor["user_id"])

    @router.post("/company/letter-templates/sample-docx")
    def preview_letter_template_sample_docx(body: LetterTemplateSampleRequest, actor: dict = Depends(current_user)):
        content, filename = library.render_letter_template_sample(actor["user_id"], body)
        return Response(content, media_type=FILE_TYPES["docx"][1], headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        })

    @router.get("/company/letter-templates/{template_id}/sample-docx")
    def download_letter_template_sample_docx(template_id: str, actor: dict = Depends(current_user)):
        content, filename = library.render_letter_template_sample(actor["user_id"], template_id=template_id)
        return Response(content, media_type=FILE_TYPES["docx"][1], headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        })

    @router.post("/company/letter-templates/extract-from-docx")
    async def extract_company_letter_template_from_docx(request: Request, actor: dict = Depends(current_user)):
        from .letter_template_extractor import MAX_LETTER_SNIPPET_BYTES

        await run_in_threadpool(library.require_admin, actor["user_id"])
        async with stream_upload(
            request,
            library.temporary_root,
            fields=frozenset({"user_hint"}),
            max_bytes=min(library.max_upload_bytes, MAX_LETTER_SNIPPET_BYTES),
        ) as (incoming, values):
            return await run_in_threadpool(
                library.extract_letter_template_from_docx,
                actor["user_id"],
                incoming,
                user_hint=str(values.get("user_hint") or ""),
            )

    @router.post("/company/personnel-resume/extract")
    async def extract_company_personnel_resume(request: Request, actor: dict = Depends(current_user)):
        from .personnel_resume_extractor import MAX_RESUME_UPLOAD_BYTES

        await run_in_threadpool(library.require_admin, actor["user_id"])
        async with stream_upload(
            request,
            library.temporary_root,
            fields=frozenset({"person_name_hint", "user_hint"}),
            max_bytes=min(library.max_upload_bytes, MAX_RESUME_UPLOAD_BYTES),
        ) as (incoming, values):
            return await run_in_threadpool(
                library.extract_personnel_resume,
                actor["user_id"],
                incoming,
                person_name_hint=str(values.get("person_name_hint") or ""),
                user_hint=str(values.get("user_hint") or ""),
            )

    @router.get("/company/library/health")
    def company_library_health(actor: dict = Depends(current_user)):
        return library.library_health(actor["user_id"])

    @router.get("/company/archive-summary")
    def company_archive_summary(actor: dict = Depends(current_user)):
        from .archive_index import company_archive_summary as summarize

        return summarize(library, actor["user_id"])

    @router.get("/company/materials")
    def materials(
        limit: int | None = Query(default=None, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
        actor: dict = Depends(current_user),
    ):
        return library.materials(actor["user_id"], limit=limit, offset=offset)

    @router.get("/company/entities")
    def entities(
        category: str | None = Query(default=None),
        sub_type: str | None = Query(default=None),
        status: str | None = Query(default=None),
        verification_status: str | None = Query(default=None),
        missing_flag: str | None = Query(default=None),
        has_missing: bool | None = Query(default=None),
        expiring_only: bool = Query(default=False),
        year_from: int | None = Query(default=None, ge=1950, le=2100),
        year_to: int | None = Query(default=None, ge=1950, le=2100),
        amount_min: float | None = Query(default=None, ge=0),
        amount_max: float | None = Query(default=None, ge=0),
        keyword: str | None = Query(default=None, max_length=200),
        discipline_tag: str | None = Query(default=None, max_length=64),
        employment_status: str | None = Query(default=None),
        dispatch_status: str | None = Query(default=None),
        personnel_binding: str | None = Query(default=None),
        person_name: str | None = Query(default=None, max_length=80),
        person_role: str | None = Query(default=None, max_length=80),
        include_resigned: bool = Query(default=False),
        include_technical_reference: bool = Query(default=True),
        revision: int | None = Query(default=None, ge=0),
        sort_by: str = Query(default="updated_desc"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        actor: dict = Depends(current_user),
    ):
        return library.entities(
            actor["user_id"],
            revision=revision,
            category=category,
            sub_type=sub_type,
            status=status,
            verification_status=verification_status,
            missing_flag=missing_flag,
            has_missing=has_missing,
            expiring_only=expiring_only,
            year_from=year_from,
            year_to=year_to,
            amount_min=amount_min,
            amount_max=amount_max,
            keyword=keyword,
            discipline_tag=discipline_tag,
            employment_status=employment_status,
            dispatch_status=dispatch_status,
            personnel_binding=personnel_binding if personnel_binding in {"pending", "bound", "unassigned"} else None,
            person_name=person_name,
            person_role=person_role,
            include_resigned=include_resigned,
            include_technical_reference=include_technical_reference,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
        )

    @router.get("/company/entities/facets")
    def entities_facets(
        hot_since_year: int = Query(default=2023, ge=1990, le=2100),
        actor: dict = Depends(current_user),
    ):
        return library.entity_facets(actor["user_id"], hot_since_year=hot_since_year)

    @router.get("/company/entities/search")
    def search_entities(
        query: str = Query(default="", max_length=300),
        owner: str | None = Query(default=None, max_length=200),
        person_name: str | None = Query(default=None, max_length=80),
        person_role: str | None = Query(default=None, max_length=80),
        include_unassigned_candidates: bool = Query(default=True),
        category: str | None = Query(default=None),
        sub_type: str | None = Query(default=None),
        status: str = Query(default="active"),
        year_from: int | None = Query(default=None, ge=1950, le=2100),
        year_to: int | None = Query(default=None, ge=1950, le=2100),
        amount_min: float | None = Query(default=None, ge=0),
        amount_max: float | None = Query(default=None, ge=0),
        discipline_tag: str | None = Query(default=None, max_length=64),
        employment_status: str | None = Query(default=None),
        dispatch_status: str | None = Query(default=None),
        include_resigned: bool = Query(default=False),
        include_technical_reference: bool = Query(default=False),
        min_title: str | None = Query(default=None),
        min_cp_level: str | None = Query(default=None),
        filter_mode: str = Query(default="prefer_confirmed"),
        revision: int | None = Query(default=None, ge=0),
        limit: int = Query(default=20, ge=1, le=100),
        actor: dict = Depends(current_user),
    ):
        from .archive_retrieval import search_entities_with_runtime

        return search_entities_with_runtime(
            library,
            actor["user_id"],
            query=query,
            owner=owner,
            person_name=person_name,
            person_role=person_role,
            include_unassigned_candidates=include_unassigned_candidates,
            revision=revision,
            category=category,
            sub_type=sub_type,
            status=status,
            year_from=year_from,
            year_to=year_to,
            amount_min=amount_min,
            amount_max=amount_max,
            discipline_tag=discipline_tag,
            employment_status=employment_status,
            dispatch_status=dispatch_status,
            include_resigned=include_resigned,
            include_technical_reference=include_technical_reference,
            min_title=min_title,
            min_cp_level=min_cp_level,
            filter_mode=filter_mode if filter_mode in {"strict", "prefer_confirmed"} else "prefer_confirmed",
            limit=limit,
        )

    @router.get("/company/entities/aggregate")
    def aggregate_entities(
        group_by: str = Query(...),
        category: str | None = Query(default=None),
        status: str = Query(default="active"),
        year_from: int | None = Query(default=None, ge=1950, le=2100),
        year_to: int | None = Query(default=None, ge=1950, le=2100),
        amount_min: float | None = Query(default=None, ge=0),
        amount_max: float | None = Query(default=None, ge=0),
        include_resigned: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=200),
        actor: dict = Depends(current_user),
    ):
        from .archive_retrieval import ALLOWED_GROUP_BY, aggregate_archive_entities

        if group_by not in ALLOWED_GROUP_BY:
            raise LibraryProblem("upload_invalid_metadata")
        with library.db._transaction() as conn:
            library.db._actor(conn, actor["user_id"])
            library._company(conn)
            return aggregate_archive_entities(
                conn,
                group_by=group_by,
                category=category,
                status=status,
                year_from=year_from,
                year_to=year_to,
                amount_min=amount_min,
                amount_max=amount_max,
                include_resigned=include_resigned,
                limit=limit,
            )

    @router.get("/company/archive/health")
    def archive_health(
        recent_limit: int = Query(default=20, ge=1, le=100),
        actor: dict = Depends(current_user),
    ):
        from .archive_retrieval import archive_retrieval_health

        library.require_admin(actor["user_id"])
        with library.db._transaction() as conn:
            return archive_retrieval_health(conn, recent_limit=recent_limit)

    @router.post("/company/archive/outbox/drain")
    def drain_archive_outbox(
        limit: int = Query(default=50, ge=1, le=200),
        retry_failed: bool = Query(default=False),
        max_attempts: int = Query(default=5, ge=1, le=20),
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import drain_archive_index_outbox

        library.require_admin(actor["user_id"])
        with library.db._transaction() as conn:
            result = drain_archive_index_outbox(
                conn,
                library=library,
                limit=limit,
                retry_deferred=True,
                retry_failed=retry_failed,
                max_attempts=max_attempts,
            )
            library.db._audit(conn, "company.archive.outbox_drain", actor_id=actor["user_id"])
            return result

    @router.post("/company/archive/integrity-audit")
    def archive_integrity_audit(
        limit: int | None = Query(default=200, ge=1, le=10000),
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import audit_archive_integrity

        library.require_admin(actor["user_id"])
        result = audit_archive_integrity(library, limit=limit)
        with library.db._transaction() as conn:
            library.db._audit(conn, "company.archive.integrity_audit", actor_id=actor["user_id"])
        return {
            "checked": result["checked"],
            "ok": result["ok"],
            "missing_count": len(result["missing"]),
            "corrupted_count": len(result["corrupted"]),
            "missing": result["missing"][:100],
            "corrupted": result["corrupted"][:100],
        }

    @router.get("/company/archive/drive-sync/roots")
    def drive_sync_roots(actor: dict = Depends(current_user)):
        library.require_admin(actor["user_id"])
        roots = _allowed_sync_roots()
        items = []
        for root in roots:
            subfolders: list[str] = []
            ledgers: list[str] = []
            try:
                for child in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
                    if child.is_symlink():
                        continue
                    if child.is_dir():
                        subfolders.append(str(child))
                        if "合同统计" in child.name or "台账" in child.name:
                            for lf in sorted(child.iterdir(), key=lambda p: p.name.casefold()):
                                if lf.is_file() and lf.suffix.lower() in {".xlsx", ".csv"} and not lf.name.startswith("~$"):
                                    ledgers.append(str(lf))
                    elif child.is_file() and child.suffix.lower() in {".xlsx", ".csv"} and not child.name.startswith("~$"):
                        ledgers.append(str(child))
            except OSError:
                pass
            items.append({
                "root": str(root),
                "name": root.name,
                "subfolders": subfolders[:30],
                "ledgers": ledgers[:20],
            })
        return {"configured": bool(items), "roots": items}

    @router.post("/company/archive/drive-sync/preview")
    async def drive_sync_preview(body: DriveSyncRequest, actor: dict = Depends(current_user)):
        from .contract_drive_sync import DriveSyncError, _public_result, preview_contract_drive_sync

        await run_in_threadpool(library.require_admin, actor["user_id"])
        src = _resolve_within_allowed_roots(body.source_path, expect_dir=True)
        ledger = _resolve_within_allowed_roots(body.ledger_path, expect_dir=False) if body.ledger_path else None
        try:
            raw = await run_in_threadpool(
                preview_contract_drive_sync,
                src,
                ledger_path=ledger,
                hot_since_year=body.hot_since_year,
                hot_only=body.hot_only,
                include_unclassified=body.include_unclassified,
                library=library,
            )
            return _public_result(raw)
        except DriveSyncError as exc:
            return JSONResponse({"detail": "drive_sync_invalid", "error": {"code": "drive_sync_invalid", "message": str(exc)}}, status_code=422)

    @router.post("/company/archive/drive-sync/apply")
    async def drive_sync_apply(body: DriveSyncRequest, actor: dict = Depends(current_user)):
        from .contract_drive_sync import DriveSyncError, apply_contract_drive_sync

        await run_in_threadpool(library.require_admin, actor["user_id"])
        src = _resolve_within_allowed_roots(body.source_path, expect_dir=True)
        ledger = _resolve_within_allowed_roots(body.ledger_path, expect_dir=False) if body.ledger_path else None
        try:
            return await run_in_threadpool(
                apply_contract_drive_sync,
                library,
                actor["user_id"],
                src,
                ledger_path=ledger,
                hot_since_year=body.hot_since_year,
                hot_only=body.hot_only,
                include_unclassified=body.include_unclassified,
                defer_embeddings=True,
            )
        except DriveSyncError as exc:
            return JSONResponse({"detail": "drive_sync_invalid", "error": {"code": "drive_sync_invalid", "message": str(exc)}}, status_code=422)

    @router.post("/company/archive/batch-enrich/estimate")
    async def batch_enrich_estimate(body: BatchEnrichRequest, actor: dict = Depends(current_user)):
        from .archive_batch_enricher import estimate_batch_enrichment

        return await run_in_threadpool(
            estimate_batch_enrichment,
            library,
            actor["user_id"],
            entity_ids=body.entity_ids,
            category=body.category,
            hot_since_year=body.hot_since_year,
            only_unverified=body.only_unverified,
            include_ai_extracted=body.include_ai_extracted,
            limit=body.limit,
            full_ocr_limit=body.full_ocr_limit,
            ocr_engine=body.ocr_engine,
            redact_sensitive=body.redact_sensitive,
        )

    @router.post("/company/archive/batch-enrich/start", status_code=202)
    async def batch_enrich_start(body: BatchEnrichRequest, actor: dict = Depends(current_user)):
        from .archive_batch_enricher import start_batch_enrichment_background

        return await run_in_threadpool(
            start_batch_enrichment_background,
            library,
            actor["user_id"],
            entity_ids=body.entity_ids,
            category=body.category,
            hot_since_year=body.hot_since_year,
            only_unverified=body.only_unverified,
            include_ai_extracted=body.include_ai_extracted,
            limit=body.limit,
            full_ocr_limit=body.full_ocr_limit,
            ocr_engine=body.ocr_engine,
            redact_sensitive=body.redact_sensitive,
        )

    @router.get("/company/archive/batch-enrich/jobs")
    def batch_enrich_jobs(limit: int = Query(default=10, ge=1, le=50), actor: dict = Depends(current_user)):
        from .archive_batch_enricher import list_recent_enrichment_jobs

        library.require_admin(actor["user_id"])
        return {"items": list_recent_enrichment_jobs(library, limit=limit)}

    @router.get("/company/archive/batch-enrich/jobs/{job_id}")
    def batch_enrich_job_status(job_id: str, actor: dict = Depends(current_user)):
        from .archive_batch_enricher import get_enrichment_job
        from .db import NotFound

        library.require_admin(actor["user_id"])
        job = get_enrichment_job(library, job_id)
        if job is None:
            raise NotFound("Enrichment job not found.")
        return job

    @router.post("/company/archive/batch-enrich/jobs/{job_id}/stop")
    def batch_enrich_job_stop(job_id: str, actor: dict = Depends(current_user)):
        from .archive_batch_enricher import request_stop_enrichment_job

        library.require_admin(actor["user_id"])
        return {"job_id": job_id, "stop_requested": request_stop_enrichment_job(job_id)}

    @router.post("/company/entities/batch-verify")
    def batch_verify_entities(body: BatchVerifyEntitiesRequest, actor: dict = Depends(current_user)):
        return library.batch_verify_entities(actor["user_id"], body)

    @router.patch("/company/entities/{entity_id}/card")
    def update_entity_card(entity_id: str, body: PackageCardUpdateRequest, actor: dict = Depends(current_user)):
        return library.update_entity_card(actor["user_id"], entity_id, body)

    @router.patch("/company/entities/{entity_id}/pages/roles")
    def update_entity_pages_roles(entity_id: str, body: PdfPageRolesUpdateRequest, actor: dict = Depends(current_user)):
        try:
            return library.update_entity_page_roles(
                actor["user_id"],
                entity_id,
                body.document_id,
                [item.model_dump() for item in body.pages],
            )
        except ValueError as exc:
            return JSONResponse({"detail": "upload_invalid_metadata", "error": {"code": "upload_invalid_metadata", "message": str(exc)}}, status_code=422)

    @router.post("/company/personnel-groups/{group_key}/social-security", status_code=201)
    async def upload_personnel_ss(group_key: GroupKey, request: Request, actor: dict = Depends(current_user)):
        await run_in_threadpool(library.require_admin, actor["user_id"])
        async with stream_upload(
            request, library.temporary_root, fields=frozenset({"metadata"}), max_bytes=library.max_upload_bytes
        ) as (incoming, values):
            try:
                meta = json.loads(values["metadata"])
                period = str(meta.get("social_security_period") or "").strip()
                deactivate_prev = bool(meta.get("deactivate_previous", True))
                note = str(meta.get("source_note") or "").strip() or None
                if not period:
                    raise ValueError("Missing period")
            except (KeyError, ValueError, TypeError) as exc:
                raise LibraryProblem("upload_invalid_metadata") from exc
            return await run_in_threadpool(
                library.upload_personnel_social_security,
                actor["user_id"],
                group_key,
                incoming,
                social_security_period=period,
                deactivate_previous=deactivate_prev,
                source_note=note,
            )

    @router.get("/company/entities/{entity_id}/pages")
    def entity_pages(
        entity_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        include_text: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        return library.entity_pages(
            actor["user_id"], entity_id, page=page, page_size=page_size, include_text=include_text
        )

    @router.put("/company/entities/{entity_id}/sub-items")
    def replace_entity_sub_items(
        entity_id: str,
        body: ContractSubItemsReplaceRequest,
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import replace_contract_sub_items
        from .archive_retrieval import sync_hybrid_multi_vectors_best_effort

        library.require_admin(actor["user_id"])
        cleaned = [item.model_dump() for item in body.sub_items if item.title_or_summary.strip()]
        with library.db._transaction() as conn:
            result = replace_contract_sub_items(conn, entity_id, cleaned)
            hv = sync_hybrid_multi_vectors_best_effort(conn, library, [entity_id])
            if hv.get("dashscope_ok", True):
                conn.execute(
                    """UPDATE archive_index_outbox
                          SET status = 'done', processed_at = clock_timestamp(), last_error = NULL
                        WHERE entity_id = %s AND status = 'pending'""",
                    (entity_id,),
                )
            library.db._audit(conn, "company.archive.sub_items_update", actor_id=actor["user_id"])
            return {**result, "vector_sync": hv}

    @router.get("/company/entities/{entity_id}/personnel-roles")
    def entity_personnel_roles(
        entity_id: str,
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import get_entity_personnel_roles
        from .db import NotFound

        with library.db._transaction() as conn:
            library.db._actor(conn, actor["user_id"])
            library._company(conn)
            result = get_entity_personnel_roles(conn, entity_id)
        if result["entity"] is None:
            raise NotFound()
        return result

    @router.put("/company/entities/{entity_id}/personnel-roles")
    def replace_entity_personnel_roles_api(
        entity_id: str,
        body: ContractPersonnelRolesReplaceRequest,
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import replace_entity_personnel_roles

        library.require_admin(actor["user_id"])
        cleaned = [item.model_dump() for item in body.roles]
        try:
            with library.db._transaction() as conn:
                result = replace_entity_personnel_roles(conn, entity_id, cleaned)
                library.db._audit(conn, "company.archive.personnel_roles_update", actor_id=actor["user_id"])
                return result
        except ValueError as exc:
            return JSONResponse(
                {"detail": "upload_invalid_metadata", "error": {"code": "upload_invalid_metadata", "message": str(exc)}},
                status_code=422,
            )

    @router.get("/company/personnel/compliance-alerts")
    def personnel_alerts(
        window_days: int = Query(default=90, ge=1, le=365),
        ss_stale_days: int = Query(default=60, ge=1, le=365),
        include_resigned: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        from .archive_entities import personnel_compliance_alerts

        with library.db._transaction() as conn:
            library.db._actor(conn, actor["user_id"])
            library._company(conn)
            return personnel_compliance_alerts(
                conn,
                window_days=window_days,
                ss_stale_days=ss_stale_days,
                include_resigned=include_resigned,
            )

    @router.get("/company/entities/{entity_id}/documents/{document_id}/pages/{page_no}/preview")
    def entity_document_page_preview(
        entity_id: str,
        document_id: str,
        page_no: int,
        max_edge: int = Query(default=1200, ge=128, le=2400),
        actor: dict = Depends(current_user),
    ):
        path, media_type, filename = library.get_entity_document_page_preview(
            actor["user_id"], entity_id, document_id, page_no, max_edge=max_edge
        )
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
        }
        return FileResponse(path, media_type=media_type, headers=headers)

    @router.post("/company/materials/batch-status")
    def batch_material_status(body: BatchMaterialStatusRequest, actor: dict = Depends(current_user)):
        return library.batch_update_status(actor["user_id"], body)

    @router.patch("/company/personnel-groups/{group_key}/status")
    def update_personnel_group_status(
        group_key: GroupKey,
        body: PersonnelGroupStatusRequest,
        actor: dict = Depends(current_user),
    ):
        return library.update_personnel_group_status(actor["user_id"], group_key, body)

    @router.patch("/company/material-groups/{group_key}")
    def rename_material_group(
        group_key: GroupKey,
        body: MaterialGroupRenameRequest,
        actor: dict = Depends(current_user),
    ):
        return library.rename_material_group(actor["user_id"], group_key, body)

    @router.get("/company/materials/{material_id}/file")
    def material_file(
        material_id: OpaqueId,
        version: int | None = Query(default=None, ge=1, le=2**31 - 1),
        download: bool = Query(default=False),
        thumb: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        if thumb and not download:
            path, media_type, filename = library.get_material_thumbnail(actor["user_id"], material_id, version=version)
            cache_control = "private, max-age=86400"
        else:
            path, media_type, filename = library.get_material_file(actor["user_id"], material_id, version=version)
            cache_control = "private, max-age=300"
        disposition = "attachment" if download else "inline"
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": cache_control,
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename)}",
        }
        return FileResponse(path, media_type=media_type, headers=headers)

    async def save_material(request, actor_id, material_id=None):
        await run_in_threadpool(library.require_admin, actor_id)
        async with stream_upload(request, library.temporary_root, fields=frozenset({"metadata"}),
                                 max_bytes=library.max_upload_bytes) as (incoming, values):
            try:
                metadata = MaterialWrite.model_validate_json(values["metadata"])
            except (KeyError, ValidationError) as exc:
                raise LibraryProblem("upload_invalid_metadata") from exc
            row, _ = await run_in_threadpool(
                library.add_material, actor_id, incoming, metadata, material_id=material_id,
            )
            return row

    @router.post("/company/materials", status_code=201, openapi_extra=_UPLOAD_SCHEMA)
    async def new_material(request: Request, actor: dict = Depends(current_user)):
        return await save_material(request, actor["user_id"])

    @router.get("/company/materials/{material_id}")
    def material(material_id: OpaqueId, actor: dict = Depends(current_user)):
        return library.material(actor["user_id"], material_id)

    @router.patch("/company/materials/{material_id}")
    def revise_material(material_id: OpaqueId, body: MaterialPatch, actor: dict = Depends(current_user)):
        return library.edit_material(actor["user_id"], material_id, body)

    @router.post("/company/materials/{material_id}/versions", status_code=201, openapi_extra=_UPLOAD_SCHEMA)
    async def upload_version(request: Request, material_id: OpaqueId, actor: dict = Depends(current_user)):
        return await save_material(request, actor["user_id"], material_id=material_id)

    @router.post("/company/materials/{material_id}/ingest", status_code=202)
    def ingest(material_id: OpaqueId, body: IngestRequest | None = None, actor: dict = Depends(current_user)):
        return library.queue_ingest(actor["user_id"], material_id, body.version if body else None)

    @router.get("/projects/{project_id}/inputs")
    def inputs(project_id: OpaqueId, actor: dict = Depends(current_user)):
        return library.inputs(actor["user_id"], project_id)

    @router.get("/projects/{project_id}/inputs/{input_id}/embedded")
    def input_embedded(project_id: OpaqueId, input_id: OpaqueId, actor: dict = Depends(current_user)):
        return library.input_embedded(actor["user_id"], project_id, input_id)

    @router.get("/projects/{project_id}/inputs/{input_id}/page-composition")
    def input_page_composition(project_id: OpaqueId, input_id: OpaqueId, actor: dict = Depends(current_user)):
        from .tender_ocr import probe_tender_pdf

        row = library.get_input(actor["user_id"], project_id, input_id, purpose="tender")
        if row["format"] != "pdf":
            raise LibraryProblem("tender_pdf_required")
        try:
            return probe_tender_pdf({**row, "source_id": "tender-" + input_id}, library.store)
        except ProviderFailure as exc:
            if exc.code == "SEMI_FINISHED_TENDER_PDF_INVALID":
                raise LibraryProblem("upload_corrupted") from exc
            raise LibraryProblem("tender_ocr_probe_failed") from exc

    @router.get("/projects/{project_id}/inputs/{input_id}/embedded/{sha256}/download")
    def download_embedded(project_id: OpaqueId, input_id: OpaqueId, sha256: Sha256, actor: dict = Depends(current_user)):
        file = library.input_embedded(actor["user_id"], project_id, input_id, download_sha256=sha256)
        return Response(file.content, media_type=FILE_TYPES[file.format][1], headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.filename)}",
        })

    @router.post("/projects/{project_id}/inputs", status_code=201, openapi_extra=_INPUT_SCHEMA)
    async def upload_input(request: Request, project_id: OpaqueId, actor: dict = Depends(current_user)):
        await run_in_threadpool(library.require_project_owner, actor["user_id"], project_id)
        async with stream_upload(request, library.temporary_root, fields=frozenset({"purpose"}),
                                 max_bytes=library.max_upload_bytes) as (incoming, values):
            return await run_in_threadpool(library.add_input, actor["user_id"], project_id, incoming,
                                           values.get("purpose"))

    @router.delete("/projects/{project_id}/inputs/{input_id}", status_code=204)
    def delete_input(project_id: OpaqueId, input_id: OpaqueId, actor: dict = Depends(current_user)):
        library.delete_input(actor["user_id"], project_id, input_id)
        return Response(status_code=204)

    app.include_router(router)
