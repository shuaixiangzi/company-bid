"""FastAPI routes for Tender Rapid Unpack & Division-of-Labor Workbench (`/tender-unpack`)."""

from __future__ import annotations

import logging
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, File, Form, Path as ApiPath, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .final_bid_audit import FinalBidValidationError
from .standalone_audit_progress import get_tender_unpack_progress
from .standalone_bid_audit_api import _collect_tender_uploads, _error_json, _parse_bool
from .tender_unpack import (
    TenderUnpackNotReadyError,
    archive_tender_unpack,
    create_project_from_tender_unpack,
    create_tender_unpack,
    export_tender_unpack_xlsx,
    get_tender_unpack,
    list_tender_unpacks,
    start_tender_unpack_async,
)

logger = logging.getLogger(__name__)
OpaqueId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


def install_tender_unpack_routes(app: FastAPI, db, library, current_user) -> None:
    router = APIRouter(prefix="/tender-unpack", tags=["tender-unpack"])

    @router.get("/progress/{progress_id}")
    async def get_progress(progress_id: OpaqueId, actor: dict = Depends(current_user)):
        """Return live in-memory stage progress for an in-flight tender unpack run owned by `actor`."""
        snap = get_tender_unpack_progress(actor["user_id"], progress_id)
        if snap is None:
            return {"found": False, "progress_id": progress_id}
        return {"found": True, **snap}

    @router.get("")
    def list_records(actor: dict = Depends(current_user)):
        return {"items": list_tender_unpacks(db, actor["user_id"])}

    @router.post("")
    async def create_record(
        tender_file: UploadFile | None = File(default=None),
        tender_files: list[UploadFile] | None = File(default=None),
        title: str | None = Form(default=""),
        run_ocr: str | None = Form(default="true"),
        progress_id: str | None = Form(default=""),
        async_mode: str | None = Form(default="true"),
        actor: dict = Depends(current_user),
    ):
        try:
            collected = await _collect_tender_uploads(tender_file, tender_files)
            if not collected:
                return _error_json(422, "tender_unpack_missing_file", "请至少上传 1 份招标文件（PDF / DOCX / XLSX / XLSM / TXT）")
            runner = start_tender_unpack_async if _parse_bool(async_mode, True) else create_tender_unpack
            result = await run_in_threadpool(
                runner,
                db,
                library.store,
                actor["user_id"],
                tender_files=collected,
                title=title or "",
                run_ocr=_parse_bool(run_ocr, True),
                progress_id=(progress_id or "").strip() or None,
            )
            return result
        except FinalBidValidationError as exc:
            return _error_json(422, "tender_unpack_validation_failed", str(exc))
        except Exception:
            logger.exception("Tender unpack creation failed")
            return _error_json(500, "tender_unpack_failed", "招标文件拆解失败，请稍后重试或检查文件完整性")

    @router.get("/{unpack_id}")
    def get_record(unpack_id: OpaqueId, actor: dict = Depends(current_user)):
        return get_tender_unpack(db, actor["user_id"], unpack_id)

    @router.get("/{unpack_id}/export-xlsx")
    def download_xlsx(unpack_id: OpaqueId, actor: dict = Depends(current_user)):
        record = get_tender_unpack(db, actor["user_id"], unpack_id)
        try:
            xlsx_bytes = export_tender_unpack_xlsx(record)
        except TenderUnpackNotReadyError as exc:
            return _error_json(422, "tender_unpack_not_ready", str(exc))
        safe_base = (record.get("project_name") or record.get("title") or "招标速拆分工表").strip()[:60]
        filename = f"{safe_base}_拆标分工表.xlsx"
        disp = f"attachment; filename=\"tender_unpack.xlsx\"; filename*=UTF-8''{quote(filename)}"
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": disp, "Cache-Control": "no-store"},
        )

    @router.post("/{unpack_id}/create-project")
    async def handoff_to_project(unpack_id: OpaqueId, actor: dict = Depends(current_user)):
        try:
            return await run_in_threadpool(
                create_project_from_tender_unpack,
                db,
                library,
                actor["user_id"],
                unpack_id,
            )
        except TenderUnpackNotReadyError as exc:
            return _error_json(422, "tender_unpack_not_ready", str(exc))

    @router.delete("/{unpack_id}")
    def delete_record(unpack_id: OpaqueId, actor: dict = Depends(current_user)):
        archive_tender_unpack(db, actor["user_id"], unpack_id)
        return JSONResponse(status_code=200, content={"ok": True, "unpack_id": unpack_id})

    app.include_router(router)
