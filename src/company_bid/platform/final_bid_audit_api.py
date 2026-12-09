"""FastAPI routes for pre-submission final bid upload audit (V1)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path as ApiPath, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from .final_bid_audit import (
    get_final_bid_audit,
    list_final_bid_audits,
    load_final_bid_audit_file,
    run_final_bid_audit,
)
from .uploads import LibraryProblem, stream_upload

OpaqueId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
FileKind = Annotated[str, ApiPath(pattern=r"^(source_docx|refreshed_docx|refreshed_pdf)$")]

_MAX_FINAL_BID_BYTES = 100 * 1024 * 1024  # 100 MiB for image-heavy final bids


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
                if not incoming.filename.lower().endswith(".docx"):
                    raise HTTPException(status_code=422, detail="仅支持上传 .docx 格式的 Word 终稿文件")
                raw_docx = incoming.temporary.read_bytes()
                filename = incoming.filename
        except LibraryProblem as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from exc

        source_run_id = (values.get("source_run_id") or "").strip() or None
        ceiling_wan: Decimal | None = None
        raw_ceiling = (values.get("ceiling_wan") or "").strip()
        if raw_ceiling:
            try:
                ceiling_wan = Decimal(raw_ceiling)
                if ceiling_wan <= 0:
                    raise ValueError
            except (InvalidOperation, ValueError) as exc:
                raise HTTPException(status_code=422, detail="最高限价（万元）必须为正数") from exc

        bid_deadline: date | None = None
        raw_deadline = (values.get("bid_deadline") or "").strip()
        if raw_deadline:
            try:
                bid_deadline = date.fromisoformat(raw_deadline[:10])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="开标截止日期格式应为 YYYY-MM-DD") from exc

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
                raw_docx=raw_docx,
                source_run_id=source_run_id,
                ceiling_wan=ceiling_wan,
                bid_deadline=bid_deadline,
                run_wps=run_wps,
                notes=notes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/projects/{project_id}/final-audits")
    def list_audits(project_id: OpaqueId, actor: dict = Depends(current_user)):
        return {"items": list_final_bid_audits(db, actor["user_id"], project_id)}

    @router.get("/projects/{project_id}/final-audits/{audit_id}")
    def get_audit(project_id: OpaqueId, audit_id: OpaqueId, actor: dict = Depends(current_user)):
        return get_final_bid_audit(db, actor["user_id"], project_id, audit_id)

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
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        }
        return Response(content=blob, media_type=media_type, headers=headers)

    app.include_router(router)
