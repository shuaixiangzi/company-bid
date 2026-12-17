"""FastAPI routes for Last-Mile Delivery Toolbox (`/delivery-tools`)."""

from __future__ import annotations

import logging
from pathlib import Path
import tempfile
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, File, Form, Path as ApiPath, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response

from .delivery_tools import (
    archive_delivery_tool_record,
    compare_word_and_stamped_pdf,
    compress_bid_file_path,
    deliver_docx_with_wps,
    finish_delivery_tool_task,
    get_delivery_tool_output_file,
    get_delivery_tool_record,
    get_ephemeral_download_resource,
    list_active_delivery_tool_tasks,
    list_delivery_tool_records,
    save_delivery_tool_record,
    start_delivery_tool_task,
)
from .final_bid_audit import FinalBidValidationError
from .standalone_bid_audit_api import _error_json, _read_bounded_upload

logger = logging.getLogger(__name__)
TokenId = Annotated[str, ApiPath(pattern=r"^[a-f0-9]{32}$")]
OpaqueId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
_MAX_TOOL_FILE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB for oversized raw bid files awaiting compression


async def _stream_upload_to_tempfile(
    upload: UploadFile,
    max_bytes: int,
    label: str,
    allowed_exts: tuple[str, ...],
) -> tuple[str, Path]:
    filename = (upload.filename or "").strip()
    lower = filename.lower()
    if not any(lower.endswith(ext) for ext in allowed_exts):
        if lower.endswith((".doc", ".xls")):
            fmt_hint = " / ".join(allowed_exts)
            raise FinalBidValidationError(f"{label}《{filename}》为旧版 Office 格式，请另存为 {fmt_hint} 后上传")
        fmt_list = "、".join(allowed_exts)
        raise FinalBidValidationError(f"{label}仅支持上传 {fmt_list} 格式")

    suffix = Path(filename).suffix.lower() or ".bin"
    with tempfile.NamedTemporaryFile(prefix="delivery_up_", suffix=suffix, delete=False) as tf:
        tmp_path = Path(tf.name)
    total = 0
    try:
        with tmp_path.open("wb") as fout:
            while True:
                chunk = await upload.read(2 * 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FinalBidValidationError(f"{label}体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
                fout.write(chunk)
        if total <= 0:
            raise FinalBidValidationError(f"{label}为空文件")
        return filename, tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def install_delivery_tools_routes(app: FastAPI, db, library, current_user) -> None:
    router = APIRouter(prefix="/delivery-tools", tags=["delivery-tools"])
    store = getattr(library, "store", None)

    @router.get("/active")
    def list_active_tasks(actor: dict = Depends(current_user)):
        return {"items": list_active_delivery_tool_tasks(actor["user_id"])}

    @router.get("/records")
    def list_records(
        tool_type: str | None = Query(default=None),
        actor: dict = Depends(current_user),
    ):
        items = list_delivery_tool_records(db, store, actor["user_id"], tool_type=tool_type)
        return {"items": items}

    @router.get("/records/{record_id}")
    def get_record(record_id: OpaqueId, actor: dict = Depends(current_user)):
        if db is None:
            return _error_json(404, "delivery_tool_record_not_found", "记录不存在")
        return get_delivery_tool_record(db, store, actor["user_id"], record_id)

    @router.get("/records/{record_id}/outputs/{output_id}")
    def download_record_output(
        record_id: OpaqueId,
        output_id: OpaqueId,
        actor: dict = Depends(current_user),
    ):
        if db is None or store is None:
            return _error_json(404, "delivery_tool_download_expired", "文件不存在或已清理")
        hit = get_delivery_tool_output_file(db, store, actor["user_id"], record_id, output_id)
        if hit is None:
            return _error_json(404, "delivery_tool_download_expired", "文件不存在或已被清理")
        file_path, media_type, filename = hit
        disp = f"attachment; filename*=UTF-8''{quote(filename)}"
        return FileResponse(
            path=file_path,
            media_type=media_type,
            headers={"Content-Disposition": disp, "Cache-Control": "no-store"},
        )

    @router.delete("/records/{record_id}")
    def delete_record(record_id: OpaqueId, actor: dict = Depends(current_user)):
        if db is not None:
            archive_delivery_tool_record(db, store, actor["user_id"], record_id)
        return JSONResponse(status_code=200, content={"ok": True, "record_id": record_id})

    @router.post("/dual-compare")
    async def dual_compare(
        word_file: UploadFile = File(...),
        pdf_file: UploadFile = File(...),
        actor: dict = Depends(current_user),
    ):
        task_id: str | None = None
        task_finished = False
        try:
            w_name, w_bytes = await _read_bounded_upload(word_file, _MAX_TOOL_FILE_BYTES, "Word 定稿", (".docx",))
            p_name, p_bytes = await _read_bounded_upload(pdf_file, _MAX_TOOL_FILE_BYTES, "盖章扫描 PDF", (".pdf",))
            task_id = start_delivery_tool_task(actor["user_id"], "dual_compare", f"{w_name} ↔ {p_name}")
            res = await run_in_threadpool(compare_word_and_stamped_pdf, w_name, w_bytes, p_name, p_bytes)
            if db is not None:
                saved = await run_in_threadpool(
                    save_delivery_tool_record,
                    db,
                    store,
                    actor["user_id"],
                    tool_type="dual_compare",
                    title=f"{w_name} ↔ {p_name}",
                    status="completed",
                    summary={
                        "overall_status": res.get("overall_status"),
                        "word_filename": w_name,
                        "pdf_filename": p_name,
                        **(res.get("summary") or {}),
                    },
                    result=res,
                )
                res["record_id"] = saved.get("record_id")
            finish_delivery_tool_task(task_id, status="completed", record_id=res.get("record_id"), error=None)
            task_finished = True
            return res
        except FinalBidValidationError as exc:
            finish_delivery_tool_task(task_id, status="failed", error=str(exc))
            task_finished = True
            return _error_json(422, "dual_compare_validation_failed", str(exc))
        except Exception as exc:
            finish_delivery_tool_task(task_id, status="failed", error=f"{type(exc).__name__}: {exc}")
            task_finished = True
            logger.exception("Dual compare failed")
            return _error_json(500, "dual_compare_failed", "双稿比对失败，请确认 Word 与 PDF 文件未加密且未损坏")
        finally:
            if task_id and not task_finished:
                finish_delivery_tool_task(task_id, status="failed", error="任务已中断")

    @router.post("/wps-deliver")
    async def wps_deliver(
        docx_file: UploadFile = File(...),
        actor: dict = Depends(current_user),
    ):
        task_id: str | None = None
        task_finished = False
        try:
            name, data = await _read_bounded_upload(docx_file, _MAX_TOOL_FILE_BYTES, "Word 标书", (".docx",))
            task_id = start_delivery_tool_task(actor["user_id"], "wps_deliver", name)
            res = await run_in_threadpool(deliver_docx_with_wps, actor["user_id"], name, data)
            if db is not None:
                specs: list[tuple[str, str, str, str, bytes | Path]] = []
                if res.get("status") == "refreshed":
                    has_field_errors = bool(res.get("field_errors"))
                    docx_label = "待修正 Word" if has_field_errors else "目录更新版 Word"
                    pdf_label = "待修正 PDF" if has_field_errors else "目录更新版 PDF"
                    for oid, lbl, dl_key in (
                        ("docx", docx_label, "docx_download_id"),
                        ("pdf", pdf_label, "pdf_download_id"),
                    ):
                        tok = res.get(dl_key)
                        if tok:
                            hit = get_ephemeral_download_resource(actor["user_id"], tok, is_superadmin=True)
                            if hit is not None:
                                payload, media_type, out_name = hit
                                specs.append((oid, lbl, out_name, media_type, payload))
                # Keep text samples and instructions out of the records list and audit log.
                report = res.get("change_report")
                common = {key: res.get(key) for key in (
                    "status", "page_count", "toc_entry_count", "error_reason",
                    "original_docx_bytes", "refreshed_docx_bytes", "refreshed_pdf_bytes",
                )}
                errors = res.get("field_errors") or []
                summary = {**common, "field_errors_count": len(errors)}
                if report:
                    toc = report["toc"]
                    summary.update(
                        original_page_count=report["original_page_count"],
                        toc_changed_count=toc["page_changed_count"],
                        toc_added_count=toc["added_count"],
                        toc_removed_count=toc["removed_count"],
                        field_changed_count=report["fields"]["changed_count"],
                        body_text_unchanged=None if report["parse_warning"] else report["body_text"]["unchanged"],
                    )
                saved = await run_in_threadpool(
                    save_delivery_tool_record,
                    db,
                    store,
                    actor["user_id"],
                    tool_type="wps_deliver",
                    title=name,
                    status="completed" if res.get("status") == "refreshed" else "failed",
                    summary=summary,
                    result={**common, "field_errors": errors, "change_report": report},
                    output_specs=specs,
                    ephemeral_download_tokens=[
                        tok for tok in (res.get("docx_download_id"), res.get("pdf_download_id")) if tok
                    ],
                )
                res["record_id"] = saved.get("record_id")
                res["outputs"] = saved.get("outputs") or []
            if res.get("status") != "refreshed":
                task_status = "failed"
            elif res.get("field_errors"):
                task_status = "warning"
            else:
                task_status = "completed"
            finish_delivery_tool_task(
                task_id,
                status=task_status,
                record_id=res.get("record_id"),
                error=res.get("error_reason") if task_status == "failed" else None,
            )
            task_finished = True
            return res
        except FinalBidValidationError as exc:
            finish_delivery_tool_task(task_id, status="failed", error=str(exc))
            task_finished = True
            return _error_json(422, "wps_deliver_validation_failed", str(exc))
        except Exception as exc:
            finish_delivery_tool_task(task_id, status="failed", error=f"{type(exc).__name__}: {exc}")
            task_finished = True
            logger.exception("WPS deliver failed")
            return _error_json(500, "wps_deliver_failed", "WPS 刷域导出失败，请检查 Windows WPS 节点状态")
        finally:
            if task_id and not task_finished:
                finish_delivery_tool_task(task_id, status="failed", error="任务已中断")

    @router.post("/compress")
    async def compress_file(
        bid_file: UploadFile = File(...),
        max_edge: int = Form(default=1800),
        jpeg_quality: int = Form(default=82),
        actor: dict = Depends(current_user),
    ):
        src_path: Path | None = None
        task_id: str | None = None
        task_finished = False
        try:
            name, src_path = await _stream_upload_to_tempfile(bid_file, _MAX_TOOL_FILE_BYTES, "标书文件", (".docx", ".pdf"))
            task_id = start_delivery_tool_task(actor["user_id"], "compress", name)
            res = await run_in_threadpool(
                compress_bid_file_path,
                actor["user_id"],
                name,
                src_path,
                max_edge=max_edge,
                jpeg_quality=jpeg_quality,
            )
            if db is not None:
                specs: list[tuple[str, str, str, str, bytes | Path]] = []
                tok = res.get("download_id")
                if tok:
                    hit = get_ephemeral_download_resource(actor["user_id"], tok, is_superadmin=True)
                    if hit is not None:
                        payload, media_type, out_name = hit
                        specs.append(("compressed", "瘦身版文件", out_name, media_type, payload))
                saved_bytes = res.get("saved_bytes")
                saved_pct = res.get("saved_pct")
                saved_label = (
                    "体积未降（暂无可压缩空间）"
                    if (isinstance(saved_bytes, (int, float)) and saved_bytes <= 0)
                    or (isinstance(saved_pct, (int, float)) and saved_pct <= 0)
                    else None
                )
                saved = await run_in_threadpool(
                    save_delivery_tool_record,
                    db,
                    store,
                    actor["user_id"],
                    tool_type="compress",
                    title=name,
                    status="completed",
                    summary={
                        "format": res.get("format"),
                        "output_filename": res.get("output_filename"),
                        "original_bytes": res.get("original_bytes"),
                        "compressed_bytes": res.get("compressed_bytes"),
                        "saved_bytes": saved_bytes,
                        "saved_pct": saved_pct,
                        "saved_label": saved_label,
                        "images_seen": res.get("images_seen"),
                        "images_compressed": res.get("images_compressed"),
                        "max_edge": res.get("max_edge", max(900, min(3200, int(max_edge)))),
                        "jpeg_quality": res.get("jpeg_quality", max(55, min(95, int(jpeg_quality)))),
                    },
                    result={},
                    output_specs=specs,
                    ephemeral_download_tokens=[tok] if tok else None,
                )
                res["record_id"] = saved.get("record_id")
                res["outputs"] = saved.get("outputs") or []
            finish_delivery_tool_task(task_id, status="completed", record_id=res.get("record_id"), error=None)
            task_finished = True
            return res
        except FinalBidValidationError as exc:
            finish_delivery_tool_task(task_id, status="failed", error=str(exc))
            task_finished = True
            return _error_json(422, "compress_validation_failed", str(exc))
        except Exception as exc:
            finish_delivery_tool_task(task_id, status="failed", error=f"{type(exc).__name__}: {exc}")
            task_finished = True
            logger.exception("Bid file compression failed")
            return _error_json(500, "compress_failed", "文件瘦身压缩失败，请确认文件未损坏且未加密")
        finally:
            if task_id and not task_finished:
                finish_delivery_tool_task(task_id, status="failed", error="任务已中断")
            if src_path is not None:
                src_path.unlink(missing_ok=True)

    @router.get("/downloads/{token}")
    def download_result(token: TokenId, actor: dict = Depends(current_user)):
        hit = get_ephemeral_download_resource(
            actor["user_id"], token, is_superadmin=(actor.get("role") == "superadmin")
        )
        if hit is None:
            return _error_json(404, "delivery_tool_download_expired", "下载链接已过期或无权访问，请重新执行处理")
        payload, media_type, filename = hit
        disp = f"attachment; filename*=UTF-8''{quote(filename)}"
        if isinstance(payload, Path):
            return FileResponse(
                path=payload,
                media_type=media_type,
                headers={"Content-Disposition": disp, "Cache-Control": "no-store"},
            )
        return Response(
            content=payload,
            media_type=media_type,
            headers={"Content-Disposition": disp, "Cache-Control": "no-store"},
        )

    app.include_router(router)
