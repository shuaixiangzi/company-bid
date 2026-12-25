"""FastAPI routes for the Standalone Final Bid Audit Center (zero-library direct upload)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
import logging
import os
from pathlib import Path
import re
import shutil
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, FastAPI, File, Form, Path as ApiPath, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from .audit_harvest import (
    commit_audit_harvest,
    commit_audit_harvest_batch,
    preview_audit_harvest,
    preview_audit_harvest_batch,
)
from .bid_proof_auditor import deepseek_vision_status
from .dashscope_ocr import configured_audit_vision_engine, dashscope_ocr_status
from .db import Conflict, NotFound
from .final_bid_ai_review import FinalBidAiReviewError
from .final_bid_audit import FinalBidValidationError
from .intranet_paddle_ocr import check_intranet_ocr_health, intranet_ocr_url
from .module_handoff import (
    HandoffNotReadyError,
    build_audit_handoff_preview,
    load_delivery_output_handoff,
    load_run_handoff_bid_file,
    load_run_handoff_tender_files,
)
from .standalone_audit_export import (
    DOCX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    build_export_filename,
    render_standalone_audit_docx,
    render_standalone_audit_xlsx,
)
from .standalone_audit_progress import (
    dismiss_standalone_audit_progress,
    get_standalone_audit_progress,
    list_standalone_audit_progress,
)
from .standalone_bid_audit import (
    add_standalone_audit_version,
    archive_standalone_audit_case,
    create_standalone_audit_case_and_run,
    get_standalone_audit_case,
    list_standalone_audit_cases,
    load_standalone_audit_file,
    resolve_standalone_audit_source_path,
    run_standalone_bid_ai_review,
    start_standalone_audit_case_async,
    start_standalone_audit_version_async,
)
from .tender_unpack import TenderUnpackNotReadyError, load_tender_unpack_for_audit_handoff
from .uploads import LibraryProblem

try:  # Landed alongside persistent progress storage (Worker B); keep route install tolerant.
    from .standalone_audit_progress import recover_interrupted_standalone_audit_progress
except ImportError:  # pragma: no cover
    recover_interrupted_standalone_audit_progress = None  # type: ignore[assignment]

try:
    from .standalone_bid_audit import cleanup_stale_standalone_audit_staging
except ImportError:  # pragma: no cover
    cleanup_stale_standalone_audit_staging = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

OpaqueId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
FileKind = Annotated[str, ApiPath(pattern=r"^(tender_file|source_file|source_docx|source_pdf|refreshed_docx|refreshed_pdf)$")]

_MAX_BID_BYTES = 1024 * 1024 * 1024
_MAX_TENDER_BYTES = 1024 * 1024 * 1024
_MAX_TENDER_FILES = 15
_MAX_TENDER_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
_ALLOWED_TENDER_EXTS = (".pdf", ".docx", ".xlsx", ".xlsm", ".txt")
_BID_MAX_BYTES_ENV = "COMPANY_BID_STANDALONE_AUDIT_MAX_BID_MB"
_STREAM_CHUNK_SIZE = 1024 * 1024


def _effective_max_bid_bytes() -> int:
    raw = (os.environ.get(_BID_MAX_BYTES_ENV) or "").strip()
    if not raw:
        return _MAX_BID_BYTES
    try:
        limit_mb = int(raw)
    except ValueError:
        try:
            limit_mb = int(Decimal(raw))
        except (InvalidOperation, ValueError):
            logger.warning("Invalid %s=%r; falling back to default bid upload limit", _BID_MAX_BYTES_ENV, raw)
            return _MAX_BID_BYTES
    if limit_mb <= 0:
        logger.warning("Invalid %s=%r; falling back to default bid upload limit", _BID_MAX_BYTES_ENV, raw)
        return _MAX_BID_BYTES
    return limit_mb * 1024 * 1024


class StandaloneAiReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False


class AuditHarvestCommitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    harvest_ids: list[str] | None = None


class AuditHarvestBatchTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    audit_id: str


class AuditHarvestBatchPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[AuditHarvestBatchTarget]


class AuditHarvestBatchSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    audit_id: str
    harvest_ids: list[str] | None = None


class AuditHarvestBatchCommitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selections: list[AuditHarvestBatchSelection]


def _error_json(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"detail": message, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _parse_bool(raw: str | None, default: bool = True) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _parse_ceiling(raw: str | None) -> tuple[Decimal | None, JSONResponse | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    if len(text) > 32 or "e" in text or "E" in text:
        return None, _error_json(422, "standalone_audit_invalid_ceiling", "最高限价（万元）必须为正数")
    try:
        val = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, _error_json(422, "standalone_audit_invalid_ceiling", "最高限价（万元）必须为正数")
    if not val.is_finite() or val <= 0 or val >= Decimal("1000000000000"):
        return None, _error_json(422, "standalone_audit_invalid_ceiling", "最高限价（万元）必须为正数")
    if val.normalize().as_tuple().exponent < -6:
        return None, _error_json(
            422,
            "standalone_audit_invalid_ceiling",
            "最高限价（万元）最多支持 6 位小数（精确到分）",
        )
    return val, None


def _parse_deadline(raw: str | None) -> tuple[date | None, JSONResponse | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", text, flags=re.ASCII):
        return None, _error_json(422, "standalone_audit_invalid_deadline", "开标截止日期格式应为 YYYY-MM-DD")
    try:
        return date.fromisoformat(text), None
    except ValueError:
        return None, _error_json(422, "standalone_audit_invalid_deadline", "开标截止日期格式应为 YYYY-MM-DD")


async def _read_bounded_upload(
    upload: UploadFile,
    max_bytes: int,
    label: str,
    allowed_exts: tuple[str, ...] = (".docx", ".pdf"),
) -> tuple[str, bytes]:
    filename = (upload.filename or "").strip()
    lower = filename.lower()
    if not any(lower.endswith(ext) for ext in allowed_exts):
        if lower.endswith((".doc", ".xls")):
            fmt_hint = " / ".join(allowed_exts)
            raise FinalBidValidationError(f"{label}《{filename}》为旧版 Office 格式，请另存为 {fmt_hint} 后上传")
        fmt_list = "、".join(allowed_exts)
        raise FinalBidValidationError(f"{label}仅支持上传 {fmt_list} 格式")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise FinalBidValidationError(f"{label}体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise FinalBidValidationError(f"{label}为空文件")
    return filename, data


async def _collect_tender_uploads(
    tender_file: UploadFile | None,
    tender_files: list[UploadFile] | None,
) -> list[tuple[str, bytes]]:
    raw_uploads: list[UploadFile] = []
    if tender_files:
        raw_uploads.extend(f for f in tender_files if f is not None and (f.filename or "").strip())
    if tender_file is not None and (tender_file.filename or "").strip():
        raw_uploads.append(tender_file)
    if len(raw_uploads) > _MAX_TENDER_FILES:
        raise FinalBidValidationError(f"单次最多上传 {_MAX_TENDER_FILES} 份招标文件及附件")
    out: list[tuple[str, bytes]] = []
    total_bytes = 0
    for up in raw_uploads:
        name, data = await _read_bounded_upload(up, _MAX_TENDER_BYTES, "招标文件/附件", _ALLOWED_TENDER_EXTS)
        total_bytes += len(data)
        if total_bytes > _MAX_TENDER_TOTAL_BYTES:
            raise FinalBidValidationError(f"招标文件包总大小超过上限（最大 {_MAX_TENDER_TOTAL_BYTES // (1024 * 1024)} MB）")
        out.append((name, data))
    return out


async def _stream_bounded_upload_to_file(
    upload: UploadFile,
    max_bytes: int,
    label: str,
    dest_dir: Path,
    target_stem: str,
    allowed_exts: tuple[str, ...] = (".docx", ".pdf"),
) -> tuple[str, Path, int]:
    filename = (upload.filename or "").strip()
    lower = filename.lower()
    matched_ext = next((ext for ext in allowed_exts if lower.endswith(ext)), None)
    if matched_ext is None:
        if lower.endswith((".doc", ".xls")):
            fmt_hint = " / ".join(allowed_exts)
            raise FinalBidValidationError(f"{label}《{filename}》为旧版 Office 格式，请另存为 {fmt_hint} 后上传")
        fmt_list = "、".join(allowed_exts)
        raise FinalBidValidationError(f"{label}仅支持上传 {fmt_list} 格式")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{target_stem}{matched_ext}"
    total = 0
    try:
        with dest_path.open("wb") as handle:
            while True:
                chunk = await upload.read(_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FinalBidValidationError(
                        f"{label}体积超过上限（最大 {max_bytes // (1024 * 1024)} MB），"
                        "建议先到「交标工具 → 体积瘦身」无损压缩后再上传"
                    )
                handle.write(chunk)
            if total == 0:
                raise FinalBidValidationError(f"{label}为空文件")
    except BaseException:
        dest_path.unlink(missing_ok=True)
        raise
    return filename, dest_path, total


async def _collect_tender_uploads_to_files(
    tender_file: UploadFile | None,
    tender_files: list[UploadFile] | None,
    dest_dir: Path,
) -> list[tuple[str, Path]]:
    raw_uploads: list[UploadFile] = []
    if tender_files:
        raw_uploads.extend(f for f in tender_files if f is not None and (f.filename or "").strip())
    if tender_file is not None and (tender_file.filename or "").strip():
        raw_uploads.append(tender_file)
    if len(raw_uploads) > _MAX_TENDER_FILES:
        raise FinalBidValidationError(f"单次最多上传 {_MAX_TENDER_FILES} 份招标文件及附件")
    out: list[tuple[str, Path]] = []
    written: list[Path] = []
    total_bytes = 0
    try:
        for index, up in enumerate(raw_uploads, start=1):
            name, path, size = await _stream_bounded_upload_to_file(
                up,
                _MAX_TENDER_BYTES,
                "招标文件/附件",
                dest_dir,
                f"tender_{index}",
                _ALLOWED_TENDER_EXTS,
            )
            written.append(path)
            total_bytes += size
            if total_bytes > _MAX_TENDER_TOTAL_BYTES:
                raise FinalBidValidationError(
                    f"招标文件包总大小超过上限（最大 {_MAX_TENDER_TOTAL_BYTES // (1024 * 1024)} MB）"
                )
            out.append((name, path))
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return out


def _str_param(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _handoff_bid_suffix(filename: str) -> str:
    lower = (filename or "").strip().lower()
    if lower.endswith(".pdf"):
        return ".pdf"
    if lower.endswith(".docx"):
        return ".docx"
    return ""


def _stage_handoff_bid_file(handoff: dict, staging_dir: Path, max_bytes: int) -> tuple[str, Path]:
    """Copy a handoff bid into the request staging dir (never reference/mutate the immutable source)."""
    filename = str(handoff.get("filename") or "").strip() or "投标文件.docx"
    suffix = _handoff_bid_suffix(filename)
    if not suffix:
        raise HandoffNotReadyError("仅支持将 .docx 或 .pdf 成品标书带入成品审标")
    try:
        size_bytes = int(handoff.get("size_bytes") or 0)
    except (TypeError, ValueError):
        size_bytes = 0
    if size_bytes <= 0:
        raise HandoffNotReadyError("交付件原文件缺失或不可读")
    if size_bytes > max_bytes:
        raise FinalBidValidationError(f"成品标书体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
    src_path = Path(str(handoff.get("path") or ""))
    staging_dir.mkdir(parents=True, exist_ok=True)
    dest_path = staging_dir / f"bid{suffix}"
    try:
        if not src_path.is_file():
            raise HandoffNotReadyError("交付件原文件缺失或不可读")
        shutil.copyfile(src_path, dest_path)
        copied = dest_path.stat().st_size
    except HandoffNotReadyError:
        dest_path.unlink(missing_ok=True)
        raise
    except OSError as exc:
        dest_path.unlink(missing_ok=True)
        raise HandoffNotReadyError("交付件原文件缺失或不可读") from exc
    if copied <= 0:
        dest_path.unlink(missing_ok=True)
        raise HandoffNotReadyError("交付件原文件缺失或不可读")
    if copied > max_bytes:
        dest_path.unlink(missing_ok=True)
        raise FinalBidValidationError(f"成品标书体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
    return filename, dest_path


def _read_handoff_bid_bytes(handoff: dict, max_bytes: int) -> tuple[str, bytes]:
    """Read a handoff bid into memory for the synchronous audit path."""
    filename = str(handoff.get("filename") or "").strip() or "投标文件.docx"
    suffix = _handoff_bid_suffix(filename)
    if not suffix:
        raise HandoffNotReadyError("仅支持将 .docx 或 .pdf 成品标书带入成品审标")
    try:
        size_bytes = int(handoff.get("size_bytes") or 0)
    except (TypeError, ValueError):
        size_bytes = 0
    if size_bytes <= 0:
        raise HandoffNotReadyError("交付件原文件缺失或不可读")
    if size_bytes > max_bytes:
        raise FinalBidValidationError(f"成品标书体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
    src_path = Path(str(handoff.get("path") or ""))
    try:
        if not src_path.is_file():
            raise HandoffNotReadyError("交付件原文件缺失或不可读")
        data = src_path.read_bytes()
    except HandoffNotReadyError:
        raise
    except OSError as exc:
        raise HandoffNotReadyError("交付件原文件缺失或不可读") from exc
    if not data:
        raise HandoffNotReadyError("交付件原文件缺失或不可读")
    if len(data) > max_bytes:
        raise FinalBidValidationError(f"成品标书体积超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
    return filename, data


def _stage_handoff_tender_files(files: list[dict], staging_dir: Path) -> list[tuple[str, Path]]:
    """Copy run-frozen tender files into the request staging dir, enforcing upload limits."""
    if not files:
        return []
    if len(files) > _MAX_TENDER_FILES:
        raise FinalBidValidationError(f"招标文件包最多支持 {_MAX_TENDER_FILES} 份文件（含附件）")
    staging_dir.mkdir(parents=True, exist_ok=True)
    out: list[tuple[str, Path]] = []
    written: list[Path] = []
    total_bytes = 0
    try:
        for index, item in enumerate(files, start=1):
            filename = str(item.get("filename") or "").strip()
            lower = filename.lower()
            matched_ext = next((ext for ext in _ALLOWED_TENDER_EXTS if lower.endswith(ext)), None)
            if matched_ext is None:
                continue
            src_path = Path(str(item.get("path") or ""))
            if not src_path.is_file():
                continue
            dest_path = staging_dir / f"tender_{index}{matched_ext}"
            try:
                shutil.copyfile(src_path, dest_path)
                size_bytes = dest_path.stat().st_size
            except OSError:
                dest_path.unlink(missing_ok=True)
                continue
            if size_bytes <= 0:
                dest_path.unlink(missing_ok=True)
                continue
            written.append(dest_path)
            if size_bytes > _MAX_TENDER_BYTES:
                raise FinalBidValidationError(
                    f"招标文件/附件《{filename}》体积超过上限（最大 {_MAX_TENDER_BYTES // (1024 * 1024)} MB）"
                )
            total_bytes += size_bytes
            if total_bytes > _MAX_TENDER_TOTAL_BYTES:
                raise FinalBidValidationError(
                    f"招标文件包总大小超过上限（最大 {_MAX_TENDER_TOTAL_BYTES // (1024 * 1024)} MB）"
                )
            out.append((filename, dest_path))
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return out


def _read_handoff_tender_bytes(files: list[dict]) -> list[tuple[str, bytes]]:
    """Read run-frozen tender files into memory for the synchronous audit path."""
    if not files:
        return []
    if len(files) > _MAX_TENDER_FILES:
        raise FinalBidValidationError(f"招标文件包最多支持 {_MAX_TENDER_FILES} 份文件（含附件）")
    out: list[tuple[str, bytes]] = []
    total_bytes = 0
    for item in files:
        filename = str(item.get("filename") or "").strip()
        lower = filename.lower()
        if not any(lower.endswith(ext) for ext in _ALLOWED_TENDER_EXTS):
            continue
        src_path = Path(str(item.get("path") or ""))
        if not src_path.is_file():
            continue
        try:
            data = src_path.read_bytes()
        except OSError:
            continue
        if not data:
            continue
        if len(data) > _MAX_TENDER_BYTES:
            raise FinalBidValidationError(
                f"招标文件/附件《{filename}》体积超过上限（最大 {_MAX_TENDER_BYTES // (1024 * 1024)} MB）"
            )
        total_bytes += len(data)
        if total_bytes > _MAX_TENDER_TOTAL_BYTES:
            raise FinalBidValidationError(
                f"招标文件包总大小超过上限（最大 {_MAX_TENDER_TOTAL_BYTES // (1024 * 1024)} MB）"
            )
        out.append((filename, data))
    return out


def install_standalone_bid_audit_routes(app: FastAPI, db, library, current_user) -> None:
    store = getattr(library, "store", None)
    if store is not None:
        if callable(recover_interrupted_standalone_audit_progress):
            try:
                recover_interrupted_standalone_audit_progress(store)
            except Exception as exc:
                logger.warning("Recover interrupted standalone audit progress failed: %s", exc)
        if callable(cleanup_stale_standalone_audit_staging):
            try:
                cleanup_stale_standalone_audit_staging(store)
            except Exception as exc:
                logger.warning("Cleanup stale standalone audit staging failed: %s", exc)

    router = APIRouter(prefix="/standalone-audits", tags=["standalone-bid-audit"])

    @router.get("/capabilities")
    def get_capabilities(actor: dict = Depends(current_user)):
        """Return live availability of OCR and WPS refresh for UI hints."""
        from .semi_finished_runner import harness_dir
        import sys

        hdir = harness_dir()
        if str(hdir.parent) not in sys.path:
            sys.path.insert(0, str(hdir.parent))
        from deepseek_harness import preview

        wps_reason = preview.wps_registration_reason()
        cfg_ocr = configured_audit_vision_engine()
        if cfg_ocr in {"deepseek", "deepseek_vision"}:
            dsv = deepseek_vision_status()
            return {
                "wps_configured": wps_reason is None,
                "wps_reason": wps_reason,
                "active_ocr_engine": "deepseek",
                "ocr_ready": bool(dsv.get("ok")),
                "ocr_label": (
                    "智能看图已就绪（同图自动复用缓存）"
                    if dsv.get("ok")
                    else "智能看图未配置密钥（本次仅执行正文与规则核验）"
                ),
                "intranet_ocr_configured": False,
                "intranet_ocr_ok": False,
                "intranet_ocr_engine": str(dsv.get("model") or "deepseek-flash"),
                "intranet_ocr_device": "cloud_deepseek",
            }
        if cfg_ocr == "dashscope":
            ds = dashscope_ocr_status()
            return {
                "wps_configured": wps_reason is None,
                "wps_reason": wps_reason,
                "active_ocr_engine": "dashscope",
                "ocr_ready": bool(ds.get("ok")),
                "ocr_label": (
                    "扫描图识别已就绪（同图自动复用缓存）"
                    if ds.get("ok")
                    else "扫描图识别未配置密钥（本次仅执行正文与规则核验）"
                ),
                "intranet_ocr_configured": False,
                "intranet_ocr_ok": False,
                "intranet_ocr_engine": str(ds.get("model") or "qwen3.5-ocr"),
                "intranet_ocr_device": "cloud_dashscope",
            }
        ocr_url = intranet_ocr_url()
        ocr_health = check_intranet_ocr_health(ocr_url, timeout=2.0) if ocr_url else {
            "configured": False,
            "ok": False,
            "url": "",
            "error": "未配置内网 GPU OCR",
        }
        return {
            "wps_configured": wps_reason is None,
            "wps_reason": wps_reason,
            "active_ocr_engine": "intranet_paddle",
            "ocr_ready": bool(ocr_health.get("ok")),
            "ocr_label": (
                "内网扫描图识别已就绪（原图不出内网）"
                if ocr_health.get("ok")
                else (
                    "内网扫描图识别暂不可用（本次仅执行正文与规则核验）"
                    if ocr_health.get("configured")
                    else "未配置扫描图识别（将基于正文、表格与规则完成核验）"
                )
            ),
            "intranet_ocr_configured": bool(ocr_health.get("configured")),
            "intranet_ocr_ok": bool(ocr_health.get("ok")),
            "intranet_ocr_engine": ocr_health.get("engine") or "intranet_paddle",
            "intranet_ocr_device": ocr_health.get("device") or "",
        }

    @router.get("/progress/active")
    async def list_active_progress(actor: dict = Depends(current_user)):
        """Return the current user's running and recently finished audit progress records."""
        return {"items": list_standalone_audit_progress(actor["user_id"], store=store)}

    @router.delete("/progress/{progress_id}")
    async def dismiss_progress(progress_id: OpaqueId, actor: dict = Depends(current_user)):
        """Dismiss a finished/failed progress record owned by the current user."""
        dismissed = dismiss_standalone_audit_progress(actor["user_id"], progress_id, store=store)
        return {"ok": True, "progress_id": progress_id, "dismissed": dismissed}

    @router.get("/progress/{progress_id}")
    async def get_progress(progress_id: OpaqueId, actor: dict = Depends(current_user)):
        """Return live in-memory stage & OCR/LLM progress for an in-flight audit owned by `actor`."""
        snap = get_standalone_audit_progress(actor["user_id"], progress_id, store=store)
        if snap is None:
            return {"found": False, "progress_id": progress_id}
        return {"found": True, **snap}

    @router.get("/cases")
    def list_cases(actor: dict = Depends(current_user)):
        return {"items": list_standalone_audit_cases(db, actor["user_id"])}

    @router.get("/handoff-preview")
    async def handoff_preview(
        from_project_id: str = Query(default=""),
        from_run_id: str = Query(default=""),
        from_delivery_record_id: str = Query(default=""),
        from_delivery_output_id: str = Query(default=""),
        actor: dict = Depends(current_user),
    ):
        """Return a sanitized preview of a source carried into standalone audit (no local disk paths)."""
        try:
            return await run_in_threadpool(
                partial(
                    build_audit_handoff_preview,
                    db,
                    store,
                    actor["user_id"],
                    from_project_id=_str_param(from_project_id),
                    from_run_id=_str_param(from_run_id),
                    from_delivery_record_id=_str_param(from_delivery_record_id),
                    from_delivery_output_id=_str_param(from_delivery_output_id),
                )
            )
        except NotFound:
            return _error_json(404, "handoff_source_not_found", "引用的来源文件不存在或无权访问")
        except HandoffNotReadyError as exc:
            return _error_json(422, "handoff_source_not_ready", str(exc))

    @router.post("/cases", status_code=201)
    async def create_case(
        bid_file: UploadFile | None = File(default=None),
        tender_file: UploadFile | None = File(default=None),
        tender_files: list[UploadFile] | None = File(default=None),
        title: str = Form(default=""),
        company_name_hint: str = Form(default=""),
        ceiling_wan: str = Form(default=""),
        bid_deadline: str = Form(default=""),
        run_wps: str = Form(default="true"),
        run_proof_ocr: str = Form(default="true"),
        strict_pricing_redaction: str = Form(default="false"),
        notes: str = Form(default=""),
        progress_id: str = Form(default=""),
        from_unpack_id: str = Form(default=""),
        from_project_id: str = Form(default=""),
        from_run_id: str = Form(default=""),
        from_delivery_record_id: str = Form(default=""),
        from_delivery_output_id: str = Form(default=""),
        async_mode: str = Form(default="false"),
        actor: dict = Depends(current_user),
    ):
        parsed_ceiling, err = _parse_ceiling(ceiling_wan)
        if err is not None:
            return err
        parsed_deadline, err = _parse_deadline(bid_deadline)
        if err is not None:
            return err
        uploaded_bid = bid_file is not None and hasattr(bid_file, "read") and bool((getattr(bid_file, "filename", None) or "").strip())
        src_project_id = _str_param(from_project_id)
        src_run_id = _str_param(from_run_id)
        src_record_id = _str_param(from_delivery_record_id)
        src_output_id = _str_param(from_delivery_output_id)
        has_project_ref = bool(src_project_id or src_run_id)
        has_delivery_ref = bool(src_record_id or src_output_id)
        if has_project_ref and has_delivery_ref:
            return _error_json(
                422,
                "handoff_source_not_ready",
                "一次只能选择一种来源带入成品审标，请勿同时传入 AI 写标与交标工具来源",
            )
        if has_project_ref and not (src_project_id and src_run_id):
            return _error_json(
                422,
                "handoff_source_not_ready",
                "AI 写标来源参数不完整，请同时提供项目与标书版本",
            )
        if has_delivery_ref and not (src_record_id and src_output_id):
            return _error_json(
                422,
                "handoff_source_not_ready",
                "交标工具来源参数不完整，请同时提供记录与产出文件",
            )
        if not uploaded_bid and not has_project_ref and not has_delivery_ref:
            return _error_json(
                422,
                "standalone_audit_missing_bid_file",
                "请上传成品标书文件（.docx / .pdf），或从 AI 写标 / 交标工具一键带入",
            )
        store = getattr(library, "store", None)
        async_enabled = _parse_bool(async_mode, False)
        effective_title = title

        if async_enabled and store is not None:
            staging_dir = store.resolve(f"standalone-audit-staging/api_{uuid4().hex[:16]}")
            staging_dir.mkdir(parents=True, exist_ok=True)
            keep_staging = False
            try:
                try:
                    max_bid_bytes = _effective_max_bid_bytes()
                    if uploaded_bid and bid_file is not None:
                        bid_name, bid_path, _bid_size = await _stream_bounded_upload_to_file(
                            bid_file,
                            max_bid_bytes,
                            "成品标书",
                            staging_dir,
                            "bid",
                        )
                        collected_tender_paths = await _collect_tender_uploads_to_files(
                            tender_file, tender_files, staging_dir
                        )
                    elif has_project_ref:
                        handoff_bid = await run_in_threadpool(
                            load_run_handoff_bid_file,
                            db,
                            store,
                            actor["user_id"],
                            src_project_id,
                            src_run_id,
                        )
                        if not (effective_title or "").strip():
                            effective_title = str(handoff_bid.get("project_name") or "").strip()
                        bid_name, bid_path = await run_in_threadpool(
                            _stage_handoff_bid_file,
                            handoff_bid,
                            staging_dir,
                            max_bid_bytes,
                        )
                        collected_tender_paths = await _collect_tender_uploads_to_files(
                            tender_file, tender_files, staging_dir
                        )
                        if not collected_tender_paths and not from_unpack_id.strip():
                            handoff_tenders = await run_in_threadpool(
                                load_run_handoff_tender_files,
                                db,
                                store,
                                actor["user_id"],
                                src_project_id,
                                src_run_id,
                            )
                            collected_tender_paths = await run_in_threadpool(
                                _stage_handoff_tender_files,
                                handoff_tenders,
                                staging_dir,
                            )
                    else:
                        handoff_bid = await run_in_threadpool(
                            load_delivery_output_handoff,
                            db,
                            store,
                            actor["user_id"],
                            src_record_id,
                            src_output_id,
                        )
                        bid_name, bid_path = await run_in_threadpool(
                            _stage_handoff_bid_file,
                            handoff_bid,
                            staging_dir,
                            max_bid_bytes,
                        )
                        collected_tender_paths = await _collect_tender_uploads_to_files(
                            tender_file, tender_files, staging_dir
                        )
                except FinalBidValidationError as exc:
                    return _error_json(422, "standalone_audit_invalid_file", str(exc))
                except NotFound:
                    return _error_json(404, "handoff_source_not_found", "引用的来源文件不存在或无权访问")
                except HandoffNotReadyError as exc:
                    return _error_json(422, "handoff_source_not_ready", str(exc))

                collected_tenders: list[tuple[str, bytes]] | None = None
                precomputed_criteria = None
                if not collected_tender_paths and from_unpack_id.strip():
                    try:
                        handoff_files, handoff_criteria = await run_in_threadpool(
                            load_tender_unpack_for_audit_handoff,
                            db,
                            store,
                            actor["user_id"],
                            from_unpack_id.strip(),
                        )
                        collected_tenders = handoff_files
                        precomputed_criteria = handoff_criteria
                    except Exception as exc:
                        if isinstance(exc, NotFound):
                            return _error_json(404, "tender_unpack_not_found", "引用的招标速拆记录不存在或无权访问")
                        if isinstance(exc, TenderUnpackNotReadyError):
                            return _error_json(422, "tender_unpack_not_ready", str(exc))
                        raise
                try:
                    accepted = await run_in_threadpool(
                        start_standalone_audit_case_async,
                        db,
                        store,
                        actor["user_id"],
                        bid_filename=bid_name,
                        bid_bytes=None,
                        bid_path=bid_path,
                        tender_files=collected_tenders or None,
                        tender_paths=collected_tender_paths or None,
                        staging_dir=staging_dir,
                        precomputed_tender_criteria=precomputed_criteria,
                        title=effective_title,
                        company_name_hint=company_name_hint,
                        ceiling_wan=parsed_ceiling,
                        bid_deadline=parsed_deadline,
                        run_wps=_parse_bool(run_wps, True),
                        run_proof_ocr=_parse_bool(run_proof_ocr, True),
                        strict_pricing_redaction=False,
                        notes=notes,
                        progress_id=progress_id.strip() or None,
                    )
                except FinalBidValidationError as exc:
                    return _error_json(422, "standalone_audit_validation_error", str(exc))
                except Exception as exc:
                    if isinstance(exc, NotFound):
                        raise
                    logger.exception("Standalone bid audit async start failed")
                    return _error_json(500, "standalone_audit_failed", "标书审核启动异常，请稍后重试。")
                keep_staging = True
                return JSONResponse(status_code=202, content=accepted)
            finally:
                if not keep_staging:
                    shutil.rmtree(staging_dir, ignore_errors=True)

        try:
            max_bid_bytes = _effective_max_bid_bytes()
            if uploaded_bid and bid_file is not None:
                bid_name, bid_bytes = await _read_bounded_upload(
                    bid_file, max_bid_bytes, "成品标书"
                )
                collected_tenders = await _collect_tender_uploads(tender_file, tender_files)
            elif has_project_ref:
                handoff_bid = await run_in_threadpool(
                    load_run_handoff_bid_file,
                    db,
                    store,
                    actor["user_id"],
                    src_project_id,
                    src_run_id,
                )
                if not (effective_title or "").strip():
                    effective_title = str(handoff_bid.get("project_name") or "").strip()
                bid_name, bid_bytes = await run_in_threadpool(
                    _read_handoff_bid_bytes,
                    handoff_bid,
                    max_bid_bytes,
                )
                collected_tenders = await _collect_tender_uploads(tender_file, tender_files)
                if not collected_tenders and not from_unpack_id.strip():
                    handoff_tenders = await run_in_threadpool(
                        load_run_handoff_tender_files,
                        db,
                        store,
                        actor["user_id"],
                        src_project_id,
                        src_run_id,
                    )
                    collected_tenders = await run_in_threadpool(
                        _read_handoff_tender_bytes,
                        handoff_tenders,
                    )
            else:
                handoff_bid = await run_in_threadpool(
                    load_delivery_output_handoff,
                    db,
                    store,
                    actor["user_id"],
                    src_record_id,
                    src_output_id,
                )
                bid_name, bid_bytes = await run_in_threadpool(
                    _read_handoff_bid_bytes,
                    handoff_bid,
                    max_bid_bytes,
                )
                collected_tenders = await _collect_tender_uploads(tender_file, tender_files)
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_invalid_file", str(exc))
        except NotFound:
            return _error_json(404, "handoff_source_not_found", "引用的来源文件不存在或无权访问")
        except HandoffNotReadyError as exc:
            return _error_json(422, "handoff_source_not_ready", str(exc))

        precomputed_criteria = None
        if not collected_tenders and from_unpack_id.strip():
            try:
                handoff_files, handoff_criteria = await run_in_threadpool(
                    load_tender_unpack_for_audit_handoff,
                    db,
                    store,
                    actor["user_id"],
                    from_unpack_id.strip(),
                )
                collected_tenders = handoff_files
                precomputed_criteria = handoff_criteria
            except Exception as exc:
                if isinstance(exc, NotFound):
                    return _error_json(404, "tender_unpack_not_found", "引用的招标速拆记录不存在或无权访问")
                if isinstance(exc, TenderUnpackNotReadyError):
                    return _error_json(422, "tender_unpack_not_ready", str(exc))
                raise

        if async_enabled:
            try:
                accepted = await run_in_threadpool(
                    start_standalone_audit_case_async,
                    db,
                    store,
                    actor["user_id"],
                    bid_filename=bid_name,
                    bid_bytes=bid_bytes,
                    tender_files=collected_tenders or None,
                    precomputed_tender_criteria=precomputed_criteria,
                    title=effective_title,
                    company_name_hint=company_name_hint,
                    ceiling_wan=parsed_ceiling,
                    bid_deadline=parsed_deadline,
                    run_wps=_parse_bool(run_wps, True),
                    run_proof_ocr=_parse_bool(run_proof_ocr, True),
                    strict_pricing_redaction=False,
                    notes=notes,
                    progress_id=progress_id.strip() or None,
                )
            except FinalBidValidationError as exc:
                return _error_json(422, "standalone_audit_validation_error", str(exc))
            except Exception as exc:
                if isinstance(exc, NotFound):
                    raise
                logger.exception("Standalone bid audit async start failed")
                return _error_json(500, "standalone_audit_failed", "标书审核启动异常，请稍后重试。")
            return JSONResponse(status_code=202, content=accepted)

        try:
            return await run_in_threadpool(
                create_standalone_audit_case_and_run,
                db,
                store,
                actor["user_id"],
                bid_filename=bid_name,
                bid_bytes=bid_bytes,
                tender_files=collected_tenders or None,
                precomputed_tender_criteria=precomputed_criteria,
                title=effective_title,
                company_name_hint=company_name_hint,
                ceiling_wan=parsed_ceiling,
                bid_deadline=parsed_deadline,
                run_wps=_parse_bool(run_wps, True),
                run_proof_ocr=_parse_bool(run_proof_ocr, True),
                strict_pricing_redaction=False,
                notes=notes,
                progress_id=progress_id.strip() or None,
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except Exception as exc:
            if isinstance(exc, NotFound):
                raise
            logger.exception("Standalone bid audit creation failed")
            return _error_json(500, "standalone_audit_failed", "标书审核处理异常，请稍后重试。")

    @router.get("/cases/{case_id}")
    def get_case(case_id: OpaqueId, audit_id: str | None = None, actor: dict = Depends(current_user)):
        return get_standalone_audit_case(db, actor["user_id"], case_id, audit_id=audit_id)

    @router.delete("/cases/{case_id}", status_code=204)
    def delete_case(case_id: OpaqueId, actor: dict = Depends(current_user)):
        archive_standalone_audit_case(db, actor["user_id"], case_id)
        return Response(status_code=204)

    @router.post("/cases/{case_id}/versions", status_code=201)
    async def upload_revision(
        case_id: OpaqueId,
        bid_file: UploadFile = File(...),
        tender_file: UploadFile | None = File(default=None),
        tender_files: list[UploadFile] | None = File(default=None),
        company_name_hint: str = Form(default=""),
        ceiling_wan: str = Form(default=""),
        bid_deadline: str = Form(default=""),
        run_wps: str = Form(default="true"),
        run_proof_ocr: str = Form(default="true"),
        strict_pricing_redaction: str = Form(default="false"),
        notes: str = Form(default=""),
        progress_id: str = Form(default=""),
        async_mode: str = Form(default="false"),
        actor: dict = Depends(current_user),
    ):
        parsed_ceiling, err = _parse_ceiling(ceiling_wan)
        if err is not None:
            return err
        parsed_deadline, err = _parse_deadline(bid_deadline)
        if err is not None:
            return err
        store = getattr(library, "store", None)
        async_enabled = _parse_bool(async_mode, False)

        if async_enabled and store is not None:
            staging_dir = store.resolve(f"standalone-audit-staging/api_{uuid4().hex[:16]}")
            staging_dir.mkdir(parents=True, exist_ok=True)
            keep_staging = False
            try:
                try:
                    bid_name, bid_path, _bid_size = await _stream_bounded_upload_to_file(
                        bid_file,
                        _effective_max_bid_bytes(),
                        "成品标书",
                        staging_dir,
                        "bid",
                    )
                    collected_tender_paths = await _collect_tender_uploads_to_files(
                        tender_file, tender_files, staging_dir
                    )
                except FinalBidValidationError as exc:
                    return _error_json(422, "standalone_audit_invalid_file", str(exc))
                try:
                    accepted = await run_in_threadpool(
                        start_standalone_audit_version_async,
                        db,
                        store,
                        actor["user_id"],
                        case_id,
                        bid_filename=bid_name,
                        bid_bytes=None,
                        bid_path=bid_path,
                        tender_files=None,
                        tender_paths=collected_tender_paths or None,
                        staging_dir=staging_dir,
                        company_name_hint=company_name_hint or None,
                        ceiling_wan=parsed_ceiling,
                        bid_deadline=parsed_deadline,
                        run_wps=_parse_bool(run_wps, True),
                        run_proof_ocr=_parse_bool(run_proof_ocr, True),
                        strict_pricing_redaction=False,
                        notes=notes,
                        progress_id=progress_id.strip() or None,
                    )
                except Conflict as exc:
                    return _error_json(409, "standalone_audit_conflict", str(exc))
                except FinalBidValidationError as exc:
                    return _error_json(422, "standalone_audit_validation_error", str(exc))
                except Exception as exc:
                    from .db import NotFound

                    if isinstance(exc, NotFound):
                        raise
                    logger.exception("Standalone bid audit async revision start failed for case %s", case_id)
                    return _error_json(500, "standalone_audit_failed", "修订版标书审核启动异常，请稍后重试。")
                keep_staging = True
                return JSONResponse(status_code=202, content=accepted)
            finally:
                if not keep_staging:
                    shutil.rmtree(staging_dir, ignore_errors=True)

        try:
            bid_name, bid_bytes = await _read_bounded_upload(
                bid_file, _effective_max_bid_bytes(), "成品标书"
            )
            collected_tenders = await _collect_tender_uploads(tender_file, tender_files)
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_invalid_file", str(exc))

        if async_enabled:
            try:
                accepted = await run_in_threadpool(
                    start_standalone_audit_version_async,
                    db,
                    store,
                    actor["user_id"],
                    case_id,
                    bid_filename=bid_name,
                    bid_bytes=bid_bytes,
                    tender_files=collected_tenders or None,
                    company_name_hint=company_name_hint or None,
                    ceiling_wan=parsed_ceiling,
                    bid_deadline=parsed_deadline,
                    run_wps=_parse_bool(run_wps, True),
                    run_proof_ocr=_parse_bool(run_proof_ocr, True),
                    strict_pricing_redaction=False,
                    notes=notes,
                    progress_id=progress_id.strip() or None,
                )
            except Conflict as exc:
                return _error_json(409, "standalone_audit_conflict", str(exc))
            except FinalBidValidationError as exc:
                return _error_json(422, "standalone_audit_validation_error", str(exc))
            except Exception as exc:
                from .db import NotFound

                if isinstance(exc, NotFound):
                    raise
                logger.exception("Standalone bid audit async revision start failed for case %s", case_id)
                return _error_json(500, "standalone_audit_failed", "修订版标书审核启动异常，请稍后重试。")
            return JSONResponse(status_code=202, content=accepted)

        try:
            return await run_in_threadpool(
                add_standalone_audit_version,
                db,
                store,
                actor["user_id"],
                case_id,
                bid_filename=bid_name,
                bid_bytes=bid_bytes,
                tender_files=collected_tenders or None,
                company_name_hint=company_name_hint or None,
                ceiling_wan=parsed_ceiling,
                bid_deadline=parsed_deadline,
                run_wps=_parse_bool(run_wps, True),
                run_proof_ocr=_parse_bool(run_proof_ocr, True),
                strict_pricing_redaction=False,
                notes=notes,
                progress_id=progress_id.strip() or None,
            )
        except Conflict as exc:
            return _error_json(409, "standalone_audit_conflict", str(exc))
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Standalone bid audit revision failed for case %s", case_id)
            return _error_json(500, "standalone_audit_failed", "修订版标书审核异常，请稍后重试。")

    @router.post("/cases/{case_id}/versions/{audit_id}/ai-review")
    async def trigger_ai_review(
        case_id: OpaqueId,
        audit_id: OpaqueId,
        body: StandaloneAiReviewBody | None = Body(default=None),
        actor: dict = Depends(current_user),
    ):
        force = bool(body.force) if body is not None else False
        try:
            return await run_in_threadpool(
                run_standalone_bid_ai_review,
                db,
                library,
                actor["user_id"],
                case_id,
                audit_id,
                force=force,
            )
        except FinalBidAiReviewError as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Standalone bid AI review failed for audit %s", audit_id)
            return _error_json(500, "standalone_audit_ai_failed", "智能深度复核异常，请稍后重试。")

    @router.get("/cases/{case_id}/versions/{audit_id}/files/{kind}")
    def download_file(
        case_id: OpaqueId,
        audit_id: OpaqueId,
        kind: FileKind,
        file_id: str | None = None,
        actor: dict = Depends(current_user),
    ):
        try:
            blob, media_type, filename = load_standalone_audit_file(
                db, store, actor["user_id"], case_id, audit_id, kind, file_id=file_id
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_invalid_file_kind", str(exc))
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        }
        return Response(content=blob, media_type=media_type, headers=headers)

    @router.get("/cases/{case_id}/versions/{audit_id}/export")
    async def export_audit_report(
        case_id: OpaqueId,
        audit_id: OpaqueId,
        format: Literal["docx", "xlsx"] = Query(default="docx"),
        actor: dict = Depends(current_user),
    ):
        detail = await run_in_threadpool(
            get_standalone_audit_case, db, actor["user_id"], case_id, audit_id=audit_id
        )
        if not detail.get("active_audit"):
            raise NotFound("未找到指定的审核版本")
        source_path = await run_in_threadpool(
            resolve_standalone_audit_source_path, db, store, actor["user_id"], case_id, audit_id
        )
        if format == "xlsx":
            blob = await run_in_threadpool(render_standalone_audit_xlsx, detail, source_path=source_path)
            media_type = XLSX_MEDIA_TYPE
        else:
            blob = await run_in_threadpool(render_standalone_audit_docx, detail, source_path=source_path)
            media_type = DOCX_MEDIA_TYPE
        filename = build_export_filename(detail, format)
        try:
            with db._transaction() as conn:
                db._audit(
                    conn,
                    "standalone_audit.exported",
                    actor_id=actor["user_id"],
                    provenance={"case_id": case_id, "audit_id": audit_id, "format": format},
                )
        except Exception:
            pass
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        }
        return Response(content=blob, media_type=media_type, headers=headers)

    @router.get("/cases/{case_id}/versions/{audit_id}/harvest-preview")
    async def harvest_preview(
        case_id: OpaqueId,
        audit_id: OpaqueId,
        actor: dict = Depends(current_user),
    ):
        try:
            return await run_in_threadpool(
                preview_audit_harvest, db, store, actor["user_id"], case_id, audit_id
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except LibraryProblem as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Audit harvest preview failed for audit %s", audit_id)
            return _error_json(
                500, "audit_harvest_preview_failed", "解析可沉淀证明原件失败，请稍后重试。"
            )

    @router.post("/cases/{case_id}/versions/{audit_id}/harvest")
    async def harvest_commit(
        case_id: OpaqueId,
        audit_id: OpaqueId,
        body: AuditHarvestCommitBody | None = Body(default=None),
        actor: dict = Depends(current_user),
    ):
        try:
            return await run_in_threadpool(
                commit_audit_harvest,
                db,
                library,
                actor["user_id"],
                case_id,
                audit_id,
                harvest_ids=(body.harvest_ids if body is not None else None),
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except LibraryProblem as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Audit harvest commit failed for audit %s", audit_id)
            return _error_json(
                500, "audit_harvest_commit_failed", "沉淀入库处理异常，请稍后重试。"
            )

    @router.post("/harvest-batch-preview")
    async def harvest_batch_preview(
        body: AuditHarvestBatchPreviewBody,
        actor: dict = Depends(current_user),
    ):
        try:
            targets = [(t.case_id, t.audit_id) for t in body.targets]
            return await run_in_threadpool(
                preview_audit_harvest_batch,
                db,
                store,
                actor["user_id"],
                targets,
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except LibraryProblem as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Audit harvest batch preview failed")
            return _error_json(
                500,
                "audit_harvest_batch_preview_failed",
                "批量解析可沉淀证明原件失败，请稍后重试。",
            )

    @router.post("/harvest-batch")
    async def harvest_batch_commit(
        body: AuditHarvestBatchCommitBody,
        actor: dict = Depends(current_user),
    ):
        try:
            selections = [
                {
                    "case_id": s.case_id,
                    "audit_id": s.audit_id,
                    "harvest_ids": s.harvest_ids,
                }
                for s in body.selections
            ]
            return await run_in_threadpool(
                commit_audit_harvest_batch,
                db,
                library,
                actor["user_id"],
                selections,
            )
        except FinalBidValidationError as exc:
            return _error_json(422, "standalone_audit_validation_error", str(exc))
        except LibraryProblem as exc:
            return _error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            from .db import NotFound

            if isinstance(exc, NotFound):
                raise
            logger.exception("Audit harvest batch commit failed")
            return _error_json(
                500,
                "audit_harvest_batch_commit_failed",
                "批量沉淀入库处理异常，请稍后重试。",
            )

    app.include_router(router)
