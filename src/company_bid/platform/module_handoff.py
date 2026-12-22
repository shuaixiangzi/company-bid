"""Server-side controlled handoff between AI bid writing, delivery tools and standalone audit.

All handoff loaders reuse the caller's existing server-side artifacts (zero re-upload) while
keeping strict per-account isolation (cross-account lookups raise ``NotFound`` so the API
layer can return 404) and never mutate the immutable source files.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from ..storage import LocalStore
from . import delivery_tools
from .db import Database

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PDF_MEDIA_TYPE = "application/pdf"
_TENDER_EXTS = (".pdf", ".docx", ".xlsx", ".xlsm", ".txt")
_AUDIT_OUTPUT_EXTS = (".docx", ".pdf")


class HandoffNotReadyError(ValueError):
    """Raised when a handoff source is missing, incomplete or not ready (HTTP 422)."""

    pass


def _require_opaque_id(value: str, label: str) -> str:
    text = value if isinstance(value, str) else str(value or "")
    if not _OPAQUE_ID_RE.fullmatch(text):
        raise HandoffNotReadyError(f"{label}格式不合法，无法定位来源文件")
    return text


def _safe_project_filename(project_name: str) -> str:
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (project_name or "").strip())[:60]
    return f"{safe_name}_投标文件.docx" if safe_name else "投标文件.docx"


def _resolve_existing_file(store: LocalStore, raw_path: str) -> tuple[Path, int] | None:
    path_text = str(raw_path or "").strip()
    if not path_text:
        return None
    try:
        resolved = Path(store.resolve(path_text))
        if not resolved.is_file():
            return None
        size_bytes = resolved.stat().st_size
    except (OSError, ValueError, TypeError):
        return None
    if size_bytes <= 0:
        return None
    return resolved, int(size_bytes)


def load_run_handoff_bid_file(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    project_id: str,
    run_id: str,
) -> dict[str, Any]:
    """Locate the succeeded run's immutable formal bid DOCX for downstream handoff."""
    project_id = _require_opaque_id(project_id, "项目标识")
    run_id = _require_opaque_id(run_id, "标书版本标识")
    if db is None or store is None:
        raise HandoffNotReadyError("服务存储未就绪")
    # Access control: NotFound from db must propagate unchanged so the API returns 404.
    project = db.get_project(actor_id, project_id)
    run = db.get_run(actor_id, project_id, run_id)
    if (run.get("status") or "") != "succeeded":
        raise HandoffNotReadyError("该标书版本尚未完成出稿，暂不可直接带入下游工具")
    artifacts = db.list_artifacts(actor_id, project_id, run_id)
    artifact = next(
        (row for row in (artifacts or []) if (row.get("role") or "") == "bid_docx"),
        None,
    )
    if artifact is None:
        raise HandoffNotReadyError("该版本未找到正式《投标文件.docx》交付件")
    located = _resolve_existing_file(store, str(artifact.get("path") or ""))
    if located is None:
        raise HandoffNotReadyError("交付件原文件缺失或不可读")
    resolved_path, stat_size = located
    project_name = project.get("name") or ""
    filename = _safe_project_filename(project_name)
    return {
        "project_id": project_id,
        "project_name": project_name,
        "run_id": run_id,
        "filename": filename,
        "path": resolved_path,
        "size_bytes": stat_size,
        "sha256": artifact.get("sha256") or "",
        "media_type": artifact.get("media_type") or _DOCX_MEDIA_TYPE,
    }


def load_run_handoff_tender_files(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    project_id: str,
    run_id: str,
) -> list[dict[str, Any]]:
    """Load the run-frozen tender inputs (``purpose = 'tender'`` only, never supplements)."""
    project_id = _require_opaque_id(project_id, "项目标识")
    run_id = _require_opaque_id(run_id, "标书版本标识")
    if db is None or store is None:
        raise HandoffNotReadyError("服务存储未就绪")
    # Access control: NotFound from db must propagate unchanged so the API returns 404.
    db.get_project(actor_id, project_id)
    db.get_run(actor_id, project_id, run_id)
    with db._transaction() as conn:
        rows = conn.execute(
            """SELECT pi.input_id, pi.original_filename, pi.file_format, a.path, a.sha256, a.size_bytes
                 FROM run_project_inputs rpi
                 JOIN project_inputs pi ON pi.project_id = rpi.project_id
                  AND pi.input_id = rpi.input_id AND pi.version = rpi.input_version
                 JOIN artifacts a ON a.artifact_id = rpi.artifact_id
                WHERE rpi.project_id = %s AND rpi.run_id = %s AND pi.purpose = 'tender'
                ORDER BY pi.created_at, pi.input_id""",
            (project_id, run_id),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows or []:
        raw_path = str(row.get("path") or "").strip()
        if not raw_path:
            continue
        try:
            resolved = Path(store.resolve(raw_path))
        except (OSError, ValueError, TypeError):
            continue
        if not resolved.is_file():
            continue
        filename = str(row.get("original_filename") or "").strip()
        if not filename:
            filename = resolved.name or "招标文件.pdf"
        fmt = str(row.get("file_format") or "").strip().lower().lstrip(".")
        if fmt and not Path(filename).suffix:
            filename = f"{filename}.{fmt}"
        if not filename.lower().endswith(_TENDER_EXTS):
            continue
        try:
            size_bytes = int(row.get("size_bytes") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        if size_bytes <= 0:
            try:
                size_bytes = resolved.stat().st_size
            except OSError:
                continue
        out.append({
            "input_id": str(row.get("input_id") or ""),
            "filename": filename,
            "path": resolved,
            "size_bytes": size_bytes,
            "sha256": row.get("sha256") or "",
        })
    return out


def load_delivery_output_handoff(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    record_id: str,
    output_id: str,
) -> dict[str, Any]:
    """Locate an auditable (.docx / .pdf) delivery-tool output file for standalone audit handoff."""
    record_id = _require_opaque_id(record_id, "交标工具记录标识")
    output_id = _require_opaque_id(output_id, "交标工具产出标识")
    if db is None or store is None:
        raise HandoffNotReadyError("服务存储未就绪")
    # Access control: NotFound from delivery_tools must propagate unchanged so the API returns 404.
    rec = delivery_tools.get_delivery_tool_record(db, store, actor_id, record_id)
    hit = delivery_tools.get_delivery_tool_output_file(db, store, actor_id, record_id, output_id)
    if hit is None:
        raise HandoffNotReadyError("该交标工具产出文件不存在或已被清理")
    file_path_raw, media_type_raw, out_name = hit
    file_path = Path(file_path_raw)
    if not file_path.is_file():
        raise HandoffNotReadyError("该交标工具产出文件不存在或已被清理")
    filename = str(out_name or "").strip() or file_path.name
    lower = filename.lower()
    if not lower.endswith(_AUDIT_OUTPUT_EXTS):
        raise HandoffNotReadyError("仅支持将 .docx 或 .pdf 交标产物直接送入成品审标")
    try:
        size_bytes = file_path.stat().st_size
    except OSError as exc:
        raise HandoffNotReadyError("该交标工具产出文件不存在或已被清理") from exc
    if size_bytes <= 0:
        raise HandoffNotReadyError("仅支持将 .docx 或 .pdf 交标产物直接送入成品审标")
    media_type = str(media_type_raw or "").strip()
    if not media_type or media_type == "application/octet-stream":
        media_type = _PDF_MEDIA_TYPE if lower.endswith(".pdf") else _DOCX_MEDIA_TYPE
    rec_title = str(rec.get("title") or "") if isinstance(rec, dict) else ""
    tool_type = str(rec.get("tool_type") or "") if isinstance(rec, dict) else ""
    return {
        "record_id": record_id,
        "output_id": output_id,
        "tool_type": tool_type,
        "record_title": rec_title,
        "filename": filename,
        "path": file_path,
        "size_bytes": int(size_bytes),
        "media_type": media_type,
    }


def build_audit_handoff_preview(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    *,
    from_project_id: str = "",
    from_run_id: str = "",
    from_delivery_record_id: str = "",
    from_delivery_output_id: str = "",
) -> dict[str, Any]:
    """Return a sanitized (no local disk path) preview of the source to carry into standalone audit."""
    project_id = str(from_project_id or "").strip()
    run_id = str(from_run_id or "").strip()
    record_id = str(from_delivery_record_id or "").strip()
    output_id = str(from_delivery_output_id or "").strip()
    has_project_source = bool(project_id or run_id)
    has_delivery_source = bool(record_id or output_id)
    if has_project_source and has_delivery_source:
        raise HandoffNotReadyError("一次只能选择一种来源带入成品审标，请勿同时传入 AI 写标与交标工具来源")
    if not has_project_source and not has_delivery_source:
        raise HandoffNotReadyError("请先选择要带入成品审标的来源（AI 写标交付件或交标工具产出）")
    if has_project_source:
        if not (project_id and run_id):
            raise HandoffNotReadyError("AI 写标来源参数不完整，请同时提供项目与标书版本")
        bid = load_run_handoff_bid_file(db, store, actor_id, project_id, run_id)
        tender_files = load_run_handoff_tender_files(db, store, actor_id, project_id, run_id)
        project_name = str(bid.get("project_name") or "")
        return {
            "source_kind": "project_run",
            "source_label": "AI 写标交付件",
            "title": project_name.strip() or str(bid.get("filename") or ""),
            "project_id": bid["project_id"],
            "project_name": project_name,
            "run_id": bid["run_id"],
            "from_project_id": bid["project_id"],
            "from_run_id": bid["run_id"],
            "bid_file": {
                "filename": bid["filename"],
                "size_bytes": bid["size_bytes"],
            },
            "tender_files": [
                {"filename": item["filename"], "size_bytes": item["size_bytes"]}
                for item in tender_files
            ],
        }
    if not (record_id and output_id):
        raise HandoffNotReadyError("交标工具来源参数不完整，请同时提供记录与产出文件")
    bid = load_delivery_output_handoff(db, store, actor_id, record_id, output_id)
    record_title = str(bid.get("record_title") or "")
    return {
        "source_kind": "delivery_tool",
        "source_label": "交标工具产出",
        "title": record_title.strip() or str(bid.get("filename") or ""),
        "record_id": bid["record_id"],
        "output_id": bid["output_id"],
        "from_delivery_record_id": bid["record_id"],
        "from_delivery_output_id": bid["output_id"],
        "tool_type": bid.get("tool_type") or "",
        "record_title": record_title,
        "bid_file": {
            "filename": bid["filename"],
            "size_bytes": bid["size_bytes"],
        },
        "tender_files": [],
    }


def build_delivery_handoff_preview(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    *,
    from_project_id: str,
    from_run_id: str,
) -> dict[str, Any]:
    """Return a sanitized (no local disk path) preview of a project run's formal bid for delivery tools."""
    project_id = str(from_project_id or "").strip()
    run_id = str(from_run_id or "").strip()
    if not project_id and not run_id:
        raise HandoffNotReadyError("请先选择要带入交标工具的 AI 写标交付件")
    if not (project_id and run_id):
        raise HandoffNotReadyError("AI 写标来源参数不完整，请同时提供项目与标书版本")
    bid = load_run_handoff_bid_file(db, store, actor_id, project_id, run_id)
    return {
        "source_kind": "project_run",
        "source_label": "AI 写标交付件",
        "project_id": bid["project_id"],
        "project_name": bid.get("project_name") or "",
        "run_id": bid["run_id"],
        "bid_file": {
            "filename": bid["filename"],
            "size_bytes": bid["size_bytes"],
        },
    }
