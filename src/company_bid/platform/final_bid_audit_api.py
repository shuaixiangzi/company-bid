"""FastAPI routes for pre-submission final bid upload audit (V1)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import logging
import re
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, FastAPI, Path as ApiPath, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from .final_bid_ai_review import FinalBidAiReviewError, run_final_bid_ai_review
from .final_bid_audit import (
    FinalBidValidationError,
    get_final_bid_audit,
    list_final_bid_audits,
    load_final_bid_audit_file,
    run_final_bid_audit,
)
from .uploads import LibraryProblem, stream_upload

logger = logging.getLogger(__name__)

OpaqueId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
FileKind = Annotated[str, ApiPath(pattern=r"^(source_file|source_docx|source_pdf|refreshed_docx|refreshed_pdf)$")]

_MAX_FINAL_BID_BYTES = 1024 * 1024 * 1024  # 1 GiB for image-heavy final bids


class AiReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False


def _error_json(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"detail": message, "error": {"code": code, "message": message}},
        status_code=status,
    )


def install_final_bid_audit_routes(app: FastAPI, db, library, current_user) -> None:
    router = APIRouter(tags=["final-bid-audit"])

    @router.post("/projects/{project_id}/final-audits", status_code=201)
    async def create_final_audit(
        project_id: OpaqueId,
        request: Request,
        actor: dict = Depends(current_user),
    ):
        fields = frozenset({"source_run_id", "ceiling_wan", "bid_deadline", "run_wps", "notes"})
        max_bytes = max(int(getattr(library, "max_upload_bytes", 0) or 0), _MAX_FINAL_BID_BYTES)
        try:
            async with stream_upload(
                request, library.temporary_root, fields=fields, max_bytes=max_bytes
            ) as (incoming, values):
                lower_name = incoming.filename.lower()
                if not (lower_name.endswith(".docx") or lower_name.endswith(".pdf")):
                    return _error_json(422, "final_audit_invalid_ext", "仅支持上传 .docx（Word）或 .pdf 格式的终稿文件")
                raw_bytes = incoming.temporary.read_bytes()
                filename = incoming.filename
        except LibraryProblem as exc:
            return _error_json(exc.status, exc.code, exc.message)

        source_run_id = (values.get("source_run_id") or "").strip() or None
        ceiling_wan: Decimal | None = None
        raw_ceiling = (values.get("ceiling_wan") or "").strip()
        if raw_ceiling:
            if len(raw_ceiling) > 32 or "e" in raw_ceiling or "E" in raw_ceiling:
                return _error_json(422, "final_audit_invalid_ceiling", "最高限价（万元）必须为正数")
            try:
                ceiling_wan = Decimal(raw_ceiling)
            except (InvalidOperation, ValueError):
                return _error_json(422, "final_audit_invalid_ceiling", "最高限价（万元）必须为正数")
            if (
                not ceiling_wan.is_finite()
                or ceiling_wan <= 0
                or ceiling_wan >= Decimal("1000000000000")
            ):
                return _error_json(422, "final_audit_invalid_ceiling", "最高限价（万元）必须为正数")
            if ceiling_wan.normalize().as_tuple().exponent < -6:
                return _error_json(
                    422,
                    "final_audit_invalid_ceiling",
                    "最高限价（万元）最多支持 6 位小数（精确到分）",
                )

        bid_deadline: date | None = None
        raw_deadline = (values.get("bid_deadline") or "").strip()
        if raw_deadline:
            if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", raw_deadline, flags=re.ASCII):
                return _error_json(422, "final_audit_invalid_deadline", "开标截止日期格式应为 YYYY-MM-DD")
            try:
                bid_deadline = date.fromisoformat(raw_deadline)
            except ValueError:
                return _error_json(422, "final_audit_invalid_deadline", "开标截止日期格式应为 YYYY-MM-DD")

        run_wps = (values.get("run_wps") or "true").strip().lower() not in {"0", "false", "no", "off"}
        notes = (values.get("notes") or "").strip()

        try:
            return await run_in_threadpool(
                run_final_bid_audit,
                db,
                library.store,
                actor["user_id"],
                project_id,
                filename=filename,
                raw_bytes=raw_bytes,
                source_run_id=source_run_id,
                ceiling_wan=ceiling_wan,
                bid_deadline=bid_deadline,
                run_wps=run_wps,
                notes=notes,
            )
        except FinalBidValidationError as exc:
            err_code = "final_audit_invalid_pdf" if filename.lower().endswith(".pdf") else "final_audit_invalid_docx"
            return _error_json(422, err_code, str(exc))
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Unexpected error during final bid audit for project %s", project_id)
            return _error_json(
                500,
                "final_audit_failed",
                "终稿体检处理异常，请稍后重试。",
            )

    @router.get("/projects/{project_id}/final-audits")
    def list_audits(project_id: OpaqueId, actor: dict = Depends(current_user)):
        return {"items": list_final_bid_audits(db, actor["user_id"], project_id)}

    @router.get("/projects/{project_id}/final-audits/{audit_id}")
    def get_audit(project_id: OpaqueId, audit_id: OpaqueId, actor: dict = Depends(current_user)):
        return get_final_bid_audit(db, actor["user_id"], project_id, audit_id)

    @router.post("/projects/{project_id}/final-audits/{audit_id}/ai-review")
    async def trigger_ai_review(
        project_id: OpaqueId,
        audit_id: OpaqueId,
        body: AiReviewRequest | None = Body(default=None),
        actor: dict = Depends(current_user),
    ):
        force = bool(body.force) if body is not None else False
        try:
            return await run_in_threadpool(
                run_final_bid_ai_review,
                db,
                library,
                actor["user_id"],
                project_id,
                audit_id,
                force=force,
            )
        except FinalBidAiReviewError as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Unexpected error during final bid AI semantic review for audit %s", audit_id)
            return _error_json(
                500,
                "final_audit_ai_failed",
                "AI 语义深度复核处理异常，请稍后重试。",
            )

    @router.get("/projects/{project_id}/final-audits/{audit_id}/files/{kind}")
    def download_audit_file(
        project_id: OpaqueId,
        audit_id: OpaqueId,
        kind: FileKind,
        actor: dict = Depends(current_user),
    ):
        try:
            blob, media_type, filename = load_final_bid_audit_file(
                db, library.store, actor["user_id"], project_id, audit_id, kind
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "final_audit_invalid_file_kind", str(exc))
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        }
        return Response(content=blob, media_type=media_type, headers=headers)

    app.include_router(router)
