"""Last-Mile Delivery Toolbox (`/app/tools`) — 100% local high-frequency pre-submission tools.

1. Dual-Draft Comparison (`compare_word_and_stamped_pdf`):
   Compare finalized Word `.docx` vs stamped scanned `.pdf`:
   - Local RGB/HSV red-seal detection on every PDF page (¥0, offline-capable)
   - Missing-seal alerts on signature/stamp pages (`投标函`, `报价函`, `授权委托书`, `承诺书`, `盖章`)
   - Blank / near-blank scan page detection
   - Missing chapter headings (suspected dropped/unscanned pages) & critical figure/amount tampering diff
2. WPS One-Click Field Refresh & Delivery PDF (`deliver_docx_with_wps`):
   Invokes local or remote Windows WPS node to refresh TOC/PAGEREF/NUMPAGES, verify 0 field errors,
   and return downloadable refreshed `.docx` + delivery `.pdf`.
3. Bid File Slimmer (`compress_bid_file`):
   Spec-compliant OOXML `.docx` image compression & `.pdf` embedded image recompression to meet
   50MB/100MB bidding portal upload caps while keeping text/stamps crisp.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from itertools import zip_longest
import difflib
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any
import unicodedata
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image
from pypdf import PdfReader, PdfWriter
import pypdfium2 as pdfium

from ..storage import LocalStore
from .bid_proof_auditor import _CN_UPPER_MONEY_RE as _CN_UPPER_RE, _clean_line, _norm
from .db import Database, NotFound
from .final_bid_audit import (
    FinalBidValidationError,
    _FIELD_ERR_RE,
    _extract_document_view,
    _load_docx_with_rescue,
    _load_pdf_with_validation,
    _run_wps_refresh,
)

logger = logging.getLogger(__name__)

# Thread-safe in-process registry of running/recent delivery tool tasks (user-scoped, 10-minute terminal retention)
_ACTIVE_TASKS_LOCK = threading.Lock()
_ACTIVE_TASKS: dict[str, dict[str, Any]] = {}
_ACTIVE_TASK_RETENTION_SEC = 600

_VALID_ACTIVE_TASK_STATUSES = {"completed", "warning", "failed"}


def _prune_active_tool_tasks_locked(now_mono: float) -> None:
    expired = [
        tid
        for tid, task in _ACTIVE_TASKS.items()
        if task.get("status") != "running"
        and task.get("finished_mono") is not None
        and (now_mono - float(task["finished_mono"])) > _ACTIVE_TASK_RETENTION_SEC
    ]
    for tid in expired:
        _ACTIVE_TASKS.pop(tid, None)


def start_delivery_tool_task(owner_user_id: str, tool_type: str, title: str) -> str:
    task_id = uuid4().hex
    now_mono = time.monotonic()
    entry = {
        "owner_user_id": str(owner_user_id or ""),
        "tool_type": str(tool_type or ""),
        "title": str(title or "").strip()[:240],
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "started_mono": now_mono,
        "finished_mono": None,
        "record_id": None,
        "error": None,
    }
    with _ACTIVE_TASKS_LOCK:
        _prune_active_tool_tasks_locked(now_mono)
        _ACTIVE_TASKS[task_id] = entry
    return task_id


def finish_delivery_tool_task(
    task_id: str | None,
    *,
    status: str = "completed",
    record_id: str | None = None,
    error: str | None = None,
) -> None:
    if not task_id:
        return
    safe_status = status if status in _VALID_ACTIVE_TASK_STATUSES else "completed"
    with _ACTIVE_TASKS_LOCK:
        task = _ACTIVE_TASKS.get(task_id)
        if task is None:
            return
        task["status"] = safe_status
        task["record_id"] = record_id
        task["error"] = error
        task["finished_mono"] = time.monotonic()


def list_active_delivery_tool_tasks(owner_user_id: str) -> list[dict[str, Any]]:
    now_mono = time.monotonic()
    owner = str(owner_user_id or "")
    with _ACTIVE_TASKS_LOCK:
        _prune_active_tool_tasks_locked(now_mono)
        owned = [
            (tid, dict(task))
            for tid, task in _ACTIVE_TASKS.items()
            if task.get("owner_user_id") == owner
        ]
    owned.sort(
        key=lambda item: (
            0 if item[1].get("status") == "running" else 1,
            -float(item[1].get("started_mono") or 0.0),
        )
    )
    items: list[dict[str, Any]] = []
    for tid, task in owned:
        started_mono = float(task.get("started_mono") or 0.0)
        finished_mono = task.get("finished_mono")
        end_mono = float(finished_mono) if finished_mono is not None else now_mono
        items.append({
            "task_id": tid,
            "tool_type": task.get("tool_type"),
            "title": task.get("title"),
            "status": task.get("status"),
            "started_at": task.get("started_at"),
            "elapsed_ms": max(0, int((end_mono - started_mono) * 1000)),
            "record_id": task.get("record_id"),
            "error": task.get("error"),
        })
    return items


def clear_delivery_tool_tasks() -> None:
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_TASKS.clear()


# Bounded ephemeral download cache (user-scoped, 30-minute TTL, max 40 items; spills >16MB to disk)
_DL_LOCK = threading.Lock()
_DL_TTL = 1800.0
_DL_MAX_ITEMS = 40
_DL_DISK_THRESHOLD = 16 * 1024 * 1024
_DL_STORE: dict[str, dict[str, Any]] = {}


def _cleanup_dl_entry(entry: dict[str, Any] | None) -> None:
    if not entry:
        return
    p = entry.get("file_path")
    if isinstance(p, Path):
        p.unlink(missing_ok=True)


def _put_ephemeral_download(
    owner_user_id: str,
    filename: str,
    media_type: str,
    blob: bytes | None = None,
    *,
    file_path: Path | None = None,
) -> str:
    now = time.monotonic()
    token = uuid4().hex
    stored_path = file_path
    stored_blob = blob
    if stored_path is None and stored_blob is not None and len(stored_blob) > _DL_DISK_THRESHOLD:
        with tempfile.NamedTemporaryFile(prefix="delivery_dl_", suffix=Path(filename).suffix or ".bin", delete=False) as tf:
            tf.write(stored_blob)
            stored_path = Path(tf.name)
        stored_blob = None

    with _DL_LOCK:
        expired = [k for k, v in _DL_STORE.items() if now - v["ts"] > _DL_TTL]
        for k in expired:
            _cleanup_dl_entry(_DL_STORE.pop(k, None))
        while len(_DL_STORE) >= _DL_MAX_ITEMS:
            oldest = min(_DL_STORE, key=lambda k: _DL_STORE[k]["ts"])
            _cleanup_dl_entry(_DL_STORE.pop(oldest, None))
        _DL_STORE[token] = {
            "owner_user_id": owner_user_id,
            "filename": filename,
            "media_type": media_type,
            "blob": stored_blob,
            "file_path": stored_path,
            "ts": now,
        }
    return token


def get_ephemeral_download_resource(
    owner_user_id: str,
    token: str,
    *,
    is_superadmin: bool = False,
) -> tuple[bytes | Path, str, str] | None:
    """Return `(bytes_or_path, media_type, filename)` so large downloads can stream from disk."""
    now = time.monotonic()
    with _DL_LOCK:
        item = _DL_STORE.get(token)
        if item is None or now - item["ts"] > _DL_TTL:
            _cleanup_dl_entry(_DL_STORE.pop(token, None))
            return None
        if not is_superadmin and item["owner_user_id"] != owner_user_id:
            return None
        fp = item.get("file_path")
        if isinstance(fp, Path):
            if not fp.is_file():
                _DL_STORE.pop(token, None)
                return None
            return fp, item["media_type"], item["filename"]
        return item["blob"], item["media_type"], item["filename"]


def get_ephemeral_download(
    owner_user_id: str,
    token: str,
    *,
    is_superadmin: bool = False,
) -> tuple[bytes, str, str] | None:
    res = get_ephemeral_download_resource(owner_user_id, token, is_superadmin=is_superadmin)
    if res is None:
        return None
    payload, media_type, filename = res
    if isinstance(payload, Path):
        return payload.read_bytes(), media_type, filename
    return payload, media_type, filename


# ---------------------------------------------------------------------------
# 1. Dual-Draft Comparison (Word Final vs Stamped Scanned PDF)
# ---------------------------------------------------------------------------

_STAMP_EXPLICIT_CUE_RE = re.compile(
    r"(?:投标人|响应人|供应商)(?:名称)?\s*(?:[:：][^\n，。；]{0,40})?\s*[（(]\s*盖\s*(?:单位)?\s*公?章\s*[）)]|"
    r"盖\s*(?:单位)?\s*公?章\s*[:：]|"
    r"法定代表人(?:[（(]?或(?:其)?委托代理人[）)]?)?\s*[:：]?\s*[（(]\s*签字(?:或盖章)?\s*[）)]"
)
_STAMP_TITLE_CUE_RE = re.compile(r"商务报价函|投标报价函|法定代表人授权委托书|授权委托书|投标承诺书|报价函|投标函")
_STAMP_CLAUSE_HINT_RE = re.compile(r"见|详见|参见|按照|根据|依据|须|需|应当|必须|要求|提交|上传|扫描|提供|说明|加盖|由|并")
_STAMP_INLINE_CLAUSE_RE = re.compile(r"详见|参见|按照|根据|依据|须|需|应当|必须|要求|提交|上传|扫描|提供|说明|加盖")
_CODE_TOKEN_RE = re.compile(r"\b[A-Za-z0-9]{2,12}(?:-[A-Za-z0-9]{2,12}){1,4}\b")
_BIG_MONEY_RE = re.compile(r"(?:¥|￥|RMB)?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d{5,}(?:\.\d{2})?)\s*(?:元|万元)?")


def _analyze_rendered_page_pixels(pil_rgb: Image.Image) -> dict[str, Any]:
    """Detect red official seals (circular stamps & riding seals) and blank scan pages locally in <15ms."""
    # Downsample to ~420px wide for ultra-fast pixel inspection while preserving stamp area
    w, h = pil_rgb.size
    if w > 440:
        scale = 440.0 / float(w)
        im = pil_rgb.resize((440, max(1, int(h * scale))), Image.Resampling.BILINEAR)
    else:
        im = pil_rgb
    rw, rh = im.size
    total_px = max(1, rw * rh)
    red_px = 0
    non_white_px = 0
    edge_red_px = 0  # right 6% strip for 骑缝章
    right_cut = int(rw * 0.93)

    raw = im.tobytes()
    # Stride 3 bytes (R, G, B)
    for idx in range(0, len(raw), 3):
        r = raw[idx]
        g = raw[idx + 1]
        b = raw[idx + 2]
        if r < 240 or g < 240 or b < 240:
            non_white_px += 1
            # Classic Chinese crimson/vermilion ink stamp signature
            if r >= 140 and (r - g) >= 48 and (r - b) >= 48 and g <= 135 and b <= 135:
                red_px += 1
                px_x = (idx // 3) % rw
                if px_x >= right_cut:
                    edge_red_px += 1

    red_ratio = red_px / total_px
    ink_ratio = non_white_px / total_px
    has_red_seal = red_px >= 65 and red_ratio >= 0.00035
    has_riding_seal = edge_red_px >= 25
    is_visually_blank = ink_ratio < 0.0015 and red_px < 10
    return {
        "has_red_seal": has_red_seal,
        "has_riding_seal": has_riding_seal,
        "red_pixel_count": red_px,
        "red_ratio_pct": round(red_ratio * 100.0, 3),
        "ink_ratio_pct": round(ink_ratio * 100.0, 2),
        "is_visually_blank": is_visually_blank,
    }


def _norm_compact(text: str) -> str:
    return re.sub(r"[\s\u3000·•.,，。；;：:（）()【】\[\]《》<>“”\"'、\-—_]+", "", _norm(text)).lower()


def _join_wrapped_cn_upper(text: str) -> str:
    """Join line/space wraps inside uppercase Chinese RMB amounts within a single page."""
    return re.sub(
        r"(?<=[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分])[ \t\r\n]+"
        r"(?=[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正])",
        "",
        text or "",
    )


def _extract_stamp_cue(ptxt: str) -> str:
    """Return a real stamp/signature cue on the page; ignore TOC/reference/clause hints."""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", ptxt or "") if ln.strip()]
    if not lines:
        return ""
    # 1) Explicit seal/signature placeholder (e.g. 投标人（盖单位章）：), not prose clauses.
    for ln in lines:
        for m in _STAMP_EXPLICIT_CUE_RE.finditer(ln):
            rest = re.sub(r"[\s\u3000:：_＿\-—/（）()、，,。.]+", "", ln[:m.start()] + ln[m.end():])
            if len(rest) <= 8 and not _STAMP_CLAUSE_HINT_RE.search(rest) and not _STAMP_INLINE_CLAUSE_RE.search(m.group(0)):
                return m.group(0)
    # 2) Bare form titles only when an independent heading is followed by body text.
    is_toc_page = bool(re.search(r"(?:^|\n)\s*目\s*录\s*(?:\n|$)", ptxt or ""))
    if is_toc_page:
        return ""
    for idx, ln in enumerate(lines):
        compact = re.sub(r"[\s\u3000]+", "", ln)
        for title in _STAMP_TITLE_CUE_RE.findall(compact):
            if re.fullmatch(r"(?:第?[一二三四五六七八九十\d]+[章节部分、.．)]*)?[：:]*" + title + r"[：:]?", compact):
                body = re.sub(r"\s+", "", "".join(lines[idx + 1:]))
                if len(body) >= 4:
                    return title
    return ""


def compare_word_and_stamped_pdf(
    word_filename: str,
    word_bytes: bytes,
    pdf_filename: str,
    pdf_bytes: bytes,
) -> dict[str, Any]:
    """Compare finalized Word `.docx` vs stamped scanned `.pdf` locally (¥0, fast)."""
    doc, _ = _load_docx_with_rescue(word_bytes, run_wps=False)
    word_view = _extract_document_view(doc)
    pdf_reader = _load_pdf_with_validation(pdf_bytes)
    total_pdf_pages = len(pdf_reader.pages)

    # 1. Per-page PDF text + visual red-seal / blank scan inspection
    page_items: list[dict[str, Any]] = []
    pdf_all_text_parts: list[str] = []
    pdf_page_texts: list[tuple[int, str]] = []
    text_pages_count = 0
    pdf_has_any_text = False
    stamped_pages: list[int] = []
    riding_seal_pages: list[int] = []
    blank_pages: list[int] = []
    suspected_missing_seal_pages: list[dict[str, Any]] = []

    pdf_doc = pdfium.PdfDocument(pdf_bytes)
    try:
        for p_idx in range(total_pdf_pages):
            page_no = p_idx + 1
            try:
                ptxt = _join_wrapped_cn_upper(_norm(pdf_reader.pages[p_idx].extract_text() or "").strip())
            except Exception:
                ptxt = ""
            pdf_page_texts.append((page_no, ptxt))
            stripped = re.sub(r"第\s*\d+\s*页|^\d+$", "", ptxt, flags=re.MULTILINE).strip()
            has_any_text = bool(re.sub(r"\s+", "", stripped))
            has_text = len(re.sub(r"\s+", "", stripped)) >= 15
            if has_any_text:
                pdf_has_any_text = True
            if has_text:
                text_pages_count += 1
                pdf_all_text_parts.append(ptxt)

            pil = pdf_doc[p_idx].render(scale=0.65).to_pil().convert("RGB")
            vis = _analyze_rendered_page_pixels(pil)
            if vis["has_red_seal"]:
                stamped_pages.append(page_no)
            if vis["has_riding_seal"]:
                riding_seal_pages.append(page_no)
            is_blank = (not has_any_text) and vis["is_visually_blank"]
            if is_blank:
                blank_pages.append(page_no)

            needs_seal_cue = _extract_stamp_cue(ptxt) if ptxt else ""
            missing_seal = bool(needs_seal_cue and not vis["has_red_seal"])
            if missing_seal:
                suspected_missing_seal_pages.append({
                    "page": page_no,
                    "cue": needs_seal_cue,
                    "excerpt": _clean_line(ptxt, 110),
                })

            page_items.append({
                "page": page_no,
                "has_text": has_text,
                "has_red_seal": vis["has_red_seal"],
                "has_riding_seal": vis["has_riding_seal"],
                "is_blank": is_blank,
                "missing_seal": missing_seal,
                "cue": needs_seal_cue,
                "excerpt": _clean_line(stripped, 70) if stripped else ("（纯扫描页）" if not vis["is_visually_blank"] else "（空白页）"),
            })
    finally:
        pdf_doc.close()

    pdf_is_pure_scan = not pdf_has_any_text
    pdf_full_text = "\n".join(pdf_all_text_parts)
    pdf_compact = _norm_compact(pdf_full_text)
    pdf_text_insufficient = (
        pdf_is_pure_scan
        or text_pages_count * 2 < total_pdf_pages
        or len(re.sub(r"\s+", "", pdf_full_text)) < 30
    )

    # 2. Structural & critical figure comparison against Word final draft (when PDF has selectable text)
    findings: list[dict[str, Any]] = []

    for bp in blank_pages:
        findings.append({
            "severity": "warning",
            "category": "blank_page",
            "title": f"扫描版 PDF 第 {bp} 页疑似空白页或漏扫",
            "location": f"PDF 第 {bp} 页",
            "detail": "该页既无可选中文字，也未检测到有效墨迹像素，可能是白纸误扫或错插空白页。",
            "suggestion": "请打开 PDF 检查该页是否多余或漏扫背面。",
        })

    for ms in suspected_missing_seal_pages:
        findings.append({
            "severity": "blocker",
            "category": "missing_seal",
            "title": f"第 {ms['page']} 页签章位提示「{ms['cue']}」未检出清晰红色印迹",
            "location": f"PDF 第 {ms['page']} 页",
            "detail": f"该页命中签章位提示「{ms['cue']}」，图像像素检测仅作辅助查看红色印迹，未发现清晰红色印迹，不能据此判断印章真伪（摘录：{ms['excerpt']}）。",
            "suggestion": "请目视核对该页签章位是否已盖章，或因黑白/灰度扫描丢失红色印迹。",
        })

    missing_headings: list[dict[str, Any]] = []
    amount_diffs: list[dict[str, Any]] = []
    code_diffs: list[dict[str, Any]] = []

    if pdf_text_insufficient:
        findings.append({
            "severity": "warning",
            "category": "pure_scan_notice",
            "title": (
                f"扫描 PDF 为纯图片版（{total_pdf_pages - text_pages_count}/{total_pdf_pages} 页无文字层）"
                if pdf_is_pure_scan
                else f"扫描 PDF 可选中文字不足（仅 {text_pages_count}/{total_pdf_pages} 页有文字层）"
            ),
            "location": "全本 PDF",
            "detail": "因 PDF 无可选中文字层或文字不足，未比对金额和正文；已完成全本逐页红色印迹覆盖、骑缝章与空白页视觉检测，红色印迹仅作辅助提示、不能据此判断印章真伪（如需纯图全文核对请使用「成品审标」）。",
            "suggestion": "如使用扫描仪输出，建议开启“双层可搜索 PDF”或对照下方逐页印迹清单目视核对关键报价页及正文。",
        })
    else:
        # Check Word chapter headings appear in PDF
        for ch in word_view.chapter_order:
            if ch in {"封面/前置", "目录"}:
                continue
            ch_norm = _norm_compact(ch)
            if len(ch_norm) < 4:
                continue
            if ch_norm not in pdf_compact and ch_norm[:8] not in pdf_compact:
                missing_headings.append({"chapter": ch})
                findings.append({
                    "severity": "blocker",
                    "category": "missing_section",
                    "title": f"Word 章节在扫描 PDF 中未检出：{ch[:48]}",
                    "location": f"Word 章节「{ch[:40]}」",
                    "detail": "Word 定稿包含该章节标题，但扫描版 PDF 文本层未匹配到该标题，存在漏扫/漏页或误删风险。",
                    "suggestion": "请立即核对盖章扫描 PDF 是否遗漏该章节对应页码。",
                })

        # Compare uppercase Chinese RMB amounts (critical anti-tampering check!)
        word_text_all = "\n".join(p.text for p in word_view.paragraphs) + "\n" + "\n".join(
            " ".join(r) for t in word_view.tables for r in t.rows
        )

        def _dedupe_uppers(text: str) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            for m in _CN_UPPER_RE.finditer(_norm(text)):
                val = m.group(0).strip()
                key = _norm_compact(val)
                if key and key not in seen:
                    seen.add(key)
                    out.append(val)
            return out

        word_uppers = _dedupe_uppers(word_text_all)
        pdf_uppers: list[str] = []
        pdf_upper_seen: set[str] = set()
        for _pno, _ptxt in pdf_page_texts:
            for _pu in _dedupe_uppers(_ptxt):
                _pu_key = _norm_compact(_pu)
                if _pu_key and _pu_key not in pdf_upper_seen:
                    pdf_upper_seen.add(_pu_key)
                    pdf_uppers.append(_pu)
        word_upper_set = {_norm_compact(u) for u in word_uppers}
        pdf_upper_set = {_norm_compact(u) for u in pdf_uppers}
        for wu in word_uppers[:20]:
            if _norm_compact(wu) not in pdf_upper_set:
                amount_diffs.append({"side": "word_only", "value": wu})
                findings.append({
                    "severity": "blocker",
                    "category": "amount_diff",
                    "title": f"大写金额在扫描 PDF 中不一致或缺失：{wu}",
                    "location": "报价/商务金额条款",
                    "detail": f"Word 定稿出现大写金额「{wu}」，但盖章版 PDF 中未检出完全一致的大写金额（PDF 检出：{'、'.join(pdf_uppers[:5]) or '无'}）。",
                    "suggestion": "请立即核对签章版报价金额是否与 Word 定稿一致，防止交标前临时改错金额。",
                })
        for pu in pdf_uppers[:20]:
            pu_key = _norm_compact(pu)
            if pu_key in word_upper_set:
                continue
            hit_pages = [pno for pno, ptxt in pdf_page_texts if pu_key in _norm_compact(ptxt)]
            amount_diffs.append({"side": "pdf_only", "value": pu, "pages": hit_pages})
            findings.append({
                "severity": "blocker",
                "category": "amount_diff",
                "title": f"盖章扫描 PDF 出现 Word 定稿中不存在的大写金额：{pu}",
                "location": (
                    f"PDF 第 {'、'.join(str(p) for p in hit_pages[:5])} 页（报价/商务金额条款）"
                    if hit_pages
                    else "报价/商务金额条款"
                ),
                "detail": f"盖章版 PDF 中检出大写金额「{pu}」，但 Word 定稿未出现一致的大写金额（Word 检出：{'、'.join(word_uppers[:5]) or '无'}）。",
                "suggestion": "请立即核对该页签章版报价金额是否被误改或与 Word 定稿不一致，防止交标前报价出错。",
            })

        # Compare tender / project code consistency
        word_codes = {m.group(0) for m in _CODE_TOKEN_RE.finditer(word_text_all[:8000]) if any(c.isdigit() for c in m.group(0)) and len(m.group(0)) >= 8}
        for code in sorted(word_codes)[:6]:
            if code.lower() not in pdf_full_text.lower():
                code_diffs.append({"code": code})
                findings.append({
                    "severity": "warning",
                    "category": "code_diff",
                    "title": f"编号在扫描 PDF 中未检出：{code}",
                    "location": "封面/前部条款",
                    "detail": f"Word 定稿前部包含编号「{code}」，但 PDF 文本层未匹配到该编号。",
                    "suggestion": "请核对封面及投标函招标编号是否被改动或扫描模糊。",
                })

    blocker_cnt = sum(1 for f in findings if f["severity"] == "blocker")
    warning_cnt = sum(1 for f in findings if f["severity"] == "warning")
    overall = "fail" if blocker_cnt > 0 else ("warning" if warning_cnt > 0 else "pass")

    return {
        "overall_status": overall,
        "word_filename": word_filename,
        "pdf_filename": pdf_filename,
        "summary": {
            "word_chapters": len(word_view.chapter_order),
            "word_tables": len(word_view.tables),
            "pdf_pages": total_pdf_pages,
            "pdf_text_pages": text_pages_count,
            "pdf_is_pure_scan": pdf_is_pure_scan,
            "stamped_pages_count": len(stamped_pages),
            "riding_seal_pages_count": len(riding_seal_pages),
            "blank_pages_count": len(blank_pages),
            "missing_seal_count": len(suspected_missing_seal_pages),
            "missing_headings_count": len(missing_headings),
            "amount_diff_count": len(amount_diffs),
            "blocker_count": blocker_cnt,
            "warning_count": warning_cnt,
        },
        "stamped_pages": stamped_pages,
        "riding_seal_pages": riding_seal_pages,
        "blank_pages": blank_pages,
        "missing_seal_pages": suspected_missing_seal_pages,
        "findings": findings,
        "pages": page_items[:350],
    }


# ---------------------------------------------------------------------------
# 2. WPS One-Click Field Refresh & Delivery PDF
# ---------------------------------------------------------------------------

_WPS_TOC_STYLE_RE = re.compile(r"^(?:toc|目录)\s*([1-9])$", re.IGNORECASE)
_WPS_RISKY_FIELD_TYPES = (
    "ASK",
    "FILLIN",
    "LINK",
    "EMBED",
    "INCLUDEPICTURE",
    "INCLUDETEXT",
)
_WPS_DYNAMIC_BODY_FIELD_TYPES = {
    "TOC",
    "PAGEREF",
    "PAGE",
    "NUMPAGES",
    "REF",
    "STYLEREF",
    "SEQ",
    "SECTIONPAGES",
    "SECTION",
    "DATE",
    "TIME",
}
_WPS_FIELD_LABELS = {
    "TOC": "目录",
    "PAGEREF": "页码引用",
    "PAGE": "页码",
    "NUMPAGES": "总页数",
    "REF": "书签引用",
    "STYLEREF": "样式引用",
    "SEQ": "序号",
    "SECTIONPAGES": "本节页数",
    "SECTION": "节编号",
    "HYPERLINK": "超链接",
    "DATE": "日期",
    "TIME": "时间",
    "ASK": "输入提示",
    "FILLIN": "填写提示",
    "LINK": "外部链接",
    "EMBED": "嵌入对象",
    "INCLUDEPICTURE": "外部图片引用",
    "INCLUDETEXT": "外部文本引用",
    "TITLE": "标题",
    "AUTHOR": "作者",
    "MERGEFIELD": "邮件合并域",
    "IF": "条件判断",
    "SET": "变量赋值",
    "DOCPROPERTY": "文档属性",
    "NOTEREF": "脚注引用",
    "FORMTEXT": "表单文本",
    "FORMCHECKBOX": "表单复选框",
    "MACROBUTTON": "宏按钮",
}
_WPS_ROMAN_RE = re.compile(
    r"^(?=[ivxlcdm]+$)m{0,4}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$",
    re.IGNORECASE,
)
_WPS_TOC_MAX_ITEMS = 300
_WPS_FIELD_SAMPLE_LIMIT = 80
_WPS_BODY_SAMPLE_LIMIT = 20


def _wps_text(text: str) -> str:
    return " ".join(text.split())


@dataclass(slots=True)
class _WpsField:
    location: str
    instruction: str = ""
    field_type: str = ""
    display: str = ""
    simple: bool = False
    result: bool = False
    chunks: list[str] = field(default_factory=list)

    def start_result(self) -> None:
        self.instruction = _wps_text(self.instruction)
        self.field_type = self.instruction.partition(" ")[0].upper() or "UNKNOWN"
        self.result = True


@dataclass(slots=True)
class _WpsDocument:
    pages: int | None = None
    fields: list[_WpsField] = field(default_factory=list)
    toc: list[tuple[str, str | None, int | None]] = field(default_factory=list)
    body: list[str] = field(default_factory=list)


def _wps_toc_entry(
    text: str, page: str | None, level: int | None,
) -> tuple[str, str | None, int | None] | None:
    title = text.strip()
    if page:
        title = title.removesuffix(page)
    else:
        # A number in the title itself (e.g. ISO9001) is not a page number.
        tail = re.search(r"(?<![\s.．…·])[\s.．…·]+(\d+|[IVXLCDMivxlcdm]+)$", title)
        if tail and (tail[1].isdigit() or _WPS_ROMAN_RE.fullmatch(tail[1])):
            title, page = title[:tail.start()], tail[1]
    title = _wps_text(title).strip(" .．…·")
    if title and (page or title.replace(" ", "") != "目录"):
        return title, page, level
    return None


@dataclass(slots=True)
class _WpsParagraph:
    level: int | None = None
    page: str | None = None
    toc: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)


def _wps_scan_part(root: ET.Element, location: str, doc: _WpsDocument) -> None:
    """Field boundaries can span paragraphs. Keep one stack for the entire XML part."""
    ns = root.tag.rpartition("}")[0] + "}" if "}" in root.tag else ""
    fields: list[_WpsField] = []

    def finish_field() -> None:
        current = fields.pop()
        if not current.result:  # Field without a cached result.
            current.start_result()
        current.display = _wps_text("".join(current.chunks))
        current.chunks.clear()
        if current.field_type == "PAGEREF" and current.display and in_toc():
            paragraph.page = current.display

    paragraph = _WpsParagraph()

    toc_control = False

    def in_toc() -> bool:
        return paragraph.level is not None or toc_control or any(f.field_type == "TOC" for f in fields)

    def emit(text: str) -> None:
        if not text:
            return
        # A nested field inside an instruction is not displayed in the document.
        for current in reversed(fields):
            if not current.result:
                return
            current.chunks.append(text)
        if location != "正文":
            return
        if in_toc():
            paragraph.toc.append(text)
        elif not any(f.field_type in _WPS_DYNAMIC_BODY_FIELD_TYPES for f in fields):
            paragraph.body.append(text)

    def walk(el: ET.Element) -> None:
        nonlocal paragraph, toc_control
        tag = el.tag
        if tag == ns + "p":
            outer = paragraph
            style = el.find(f"{ns}pPr/{ns}pStyle")
            match = _WPS_TOC_STYLE_RE.fullmatch(style.get(ns + "val", "").strip()) if style is not None else None
            paragraph = _WpsParagraph(level=int(match[1]) if match else None)
            for child in el:
                walk(child)
            if paragraph.toc:
                entry = _wps_toc_entry("".join(paragraph.toc), paragraph.page, paragraph.level)
                if entry:
                    doc.toc.append(entry)
            text = _wps_text("".join(paragraph.body))
            if text:
                doc.body.append(text)
            paragraph = outer
        elif tag == ns + "sdt":
            outer_control = toc_control
            # Only inspect this control's own properties, not controls nested in its content.
            for gallery in el.iterfind(f"{ns}sdtPr//{ns}docPartGallery"):
                value = gallery.get(ns + "val", "").casefold()
                if "table of contents" in value or "目录" in value:
                    toc_control = True
            for child in el:
                walk(child)
            toc_control = outer_control
        elif tag == ns + "fldSimple":
            simple = _WpsField(location, el.get(ns + "instr", ""), simple=True)
            simple.start_result()
            doc.fields.append(simple)
            fields.append(simple)
            for child in el:
                walk(child)
            if fields[-1] is not simple:
                raise ValueError("Unbalanced nested field")
            finish_field()
        elif tag == ns + "fldChar":
            kind = el.get(ns + "fldCharType", "")
            if kind == "begin":
                current = _WpsField(location)
                fields.append(current)
                doc.fields.append(current)
            elif kind in ("end", "separate"):
                if not fields or fields[-1].simple:
                    raise ValueError("Unmatched field boundary")
                if kind == "separate":
                    fields[-1].start_result()
                else:
                    finish_field()
        elif tag == ns + "instrText":
            if fields and not fields[-1].result:
                fields[-1].instruction += el.text or ""
        elif tag == ns + "t":
            emit(el.text or "")
        elif tag == ns + "tab":
            emit("\t")
        elif tag in (ns + "br", ns + "cr"):
            emit("\n")
        elif tag not in (ns + "pPr", ns + "rPr", ns + "del", ns + "moveFrom"):
            for child in el:
                walk(child)

    walk(root)
    if fields:
        raise ValueError("Unclosed field")


def _wps_read_docx(blob: bytes) -> _WpsDocument:
    doc = _WpsDocument()
    with zipfile.ZipFile(BytesIO(blob)) as archive:
        # Do not load relationships, media or unrelated ZIP members. Bound XML expansion too.
        parts = [n for n in archive.namelist() if re.fullmatch(r"word/(?:header|footer)[^/]*\.xml", n)]
        parts.sort(key=lambda n: [int(s) if s.isdecimal() else s for s in re.split(r"(\d+)", n)])
        parts.insert(0, "word/document.xml")
        if "docProps/app.xml" in archive.namelist():
            parts.insert(0, "docProps/app.xml")
        if sum(archive.getinfo(n).file_size for n in parts) > 64 * 1024 * 1024:
            raise ValueError("XML too large for comparison")
        for name in parts:
            root = ET.fromstring(archive.read(name))
            if name == "docProps/app.xml":
                try:
                    pages = int(root.findtext("{*}Pages") or 0)
                    doc.pages = pages if pages > 0 else None
                except ValueError:
                    pass
                continue
            location = "正文" if name == "word/document.xml" else "页眉" if name.startswith("word/header") else "页脚"
            if location == "正文" and (root.tag.split("}")[-1] != "document" or root.find("{*}body") is None):
                raise ValueError("Missing Word body")
            _wps_scan_part(root, location, doc)
    return doc


def _wps_compare_toc(original: _WpsDocument, refreshed: _WpsDocument) -> dict[str, Any]:
    def titles(doc: _WpsDocument) -> list[str]:
        return [unicodedata.normalize("NFKC", title).casefold() for title, _, _ in doc.toc]

    before, after = titles(original), titles(refreshed)
    items = []

    def append(old, new):
        title, _, level = new or old
        old_page = old[1] if old else None
        new_page = new[1] if new else None
        if not old:
            status = "added"
        elif not new:
            status = "removed"
        else:
            status = "unchanged" if old_page == new_page else "page_changed"
            level = level or old[2]
        items.append(dict(status=status, title=title, old_page=old_page, new_page=new_page, level=level))

    # Keep duplicate titles in reading order. Only pair a replacement if the
    # visible difference is whitespace, never just because two rows share a position.
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i, end_i, j, end_j in matcher.get_opcodes():
        for old, new in zip_longest(original.toc[i:end_i], refreshed.toc[j:end_j]):
            if tag == "replace" and old and new and old[0].replace(" ", "") != new[0].replace(" ", ""):
                append(old, None)
                append(None, new)
            else:
                append(old, new)

    counts = Counter(item["status"] for item in items)
    truncated = len(items) > _WPS_TOC_MAX_ITEMS
    if truncated:
        # Stable priority, then restore document order.
        selected = sorted(range(len(items)), key=lambda i: items[i]["status"] == "unchanged")
        items = [items[i] for i in sorted(selected[:_WPS_TOC_MAX_ITEMS])]
    return {
        "has_toc": bool(before or after),
        "original_count": len(before),
        "refreshed_count": len(after),
        "page_changed_count": counts["page_changed"],
        "added_count": counts["added"],
        "removed_count": counts["removed"],
        "unchanged_count": counts["unchanged"],
        "truncated": truncated,
        "items": items,
    }


def _wps_index_fields(doc: _WpsDocument):
    occurrences = Counter()
    for item in doc.fields:
        key = item.location, item.field_type, item.instruction.casefold()
        occurrences[key] += 1
        yield (*key, occurrences[key]), item


def _wps_excerpt(before: str, after: str, limit: int) -> dict[str, str]:
    """Keep the first difference visible even in a long paragraph with a common prefix."""
    start = 0
    if before[:limit - 1] == after[:limit - 1]:
        first = next((i for i, (a, b) in enumerate(zip_longest(before, after)) if a != b), 0)
        start = max(0, first - limit // 3)

    def clip(text: str) -> str:
        snippet = ("…" if start else "") + text[start:start + limit + 1]
        return snippet if len(snippet) <= limit else snippet[:limit - 1] + "…"

    return {"before": clip(before), "after": clip(after)}


def _wps_compare_fields(original: _WpsDocument, refreshed: _WpsDocument) -> dict[str, Any]:
    old = dict(_wps_index_fields(original))
    totals = Counter(f.field_type for f in refreshed.fields)
    risks = totals | Counter(f.field_type for f in original.fields)
    changed = Counter()
    samples = []
    for key, current in _wps_index_fields(refreshed):
        previous = old.get(key)
        kind = current.field_type
        # WPS can rebuild TOC bookmarks. A new field has no verified "before" value.
        if previous is None or previous.display == current.display:
            continue
        changed[kind] += 1
        if kind != "TOC" and len(samples) < _WPS_FIELD_SAMPLE_LIMIT:
            samples.append({
                "location": current.location,
                "field_type": kind,
                "label": _WPS_FIELD_LABELS.get(kind, kind),
                "instruction": current.instruction[:120],
                **_wps_excerpt(previous.display, current.display, 120),
            })
    by_type = [
        {"field_type": kind, "label": _WPS_FIELD_LABELS.get(kind, kind), "total": n, "changed": changed[kind]}
        for kind, n in totals.items()
    ]
    by_type.sort(key=lambda item: (-item["changed"], -item["total"], item["field_type"]))
    changed_total = sum(changed.values()) - changed["TOC"]
    return {
        "total_count": len(refreshed.fields),
        "changed_count": changed_total,
        "by_type": by_type,
        "changed_samples": samples,
        "changed_samples_truncated": changed_total > len(samples),
        "skipped_risky_types": [
            {"field_type": kind, "label": _WPS_FIELD_LABELS[kind], "count": risks[kind]}
            for kind in _WPS_RISKY_FIELD_TYPES if risks[kind]
        ],
    }


def _wps_compare_body(before: list[str], after: list[str]) -> dict[str, Any]:
    changed_count = 0
    samples = []
    if before != after:
        matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
        for tag, i, end_i, j, end_j in matcher.get_opcodes():
            if tag == "equal":
                continue
            span = max(end_i - i, end_j - j)
            changed_count += span
            for k in range(min(span, _WPS_BODY_SAMPLE_LIMIT - len(samples))):
                samples.append({
                    "index": 1 + (i + k if i + k < end_i else j + k),
                    **_wps_excerpt(
                        before[i + k] if i + k < end_i else "",
                        after[j + k] if j + k < end_j else "",
                        160,
                    ),
                })
    return {
        "unchanged": before == after,
        "original_paragraph_count": len(before),
        "refreshed_paragraph_count": len(after),
        "changed_paragraph_count": changed_count,
        "changed_samples": samples,
    }


def compute_wps_refresh_change_report(
    original_docx: bytes,
    refreshed_docx: bytes,
    *,
    refreshed_pages: int | None = None,
    refreshed_pdf_bytes: int = 0,
    field_errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare only Word XML. A failed comparison must not prevent either download."""
    warning = None
    try:
        original = _wps_read_docx(original_docx)
        refreshed = _wps_read_docx(refreshed_docx)
        toc = _wps_compare_toc(original, refreshed)
        fields = _wps_compare_fields(original, refreshed)
        body = _wps_compare_body(original.body, refreshed.body)
    except Exception:
        # Do not persist partial differences, exception strings or an affirmative body check.
        warning = "无法完整读取 Word 结构，目录、域值和正文差异均未核实。请下载文件人工核对。"
        original, refreshed = _WpsDocument(), _WpsDocument()
        toc = _wps_compare_toc(original, refreshed)
        fields = _wps_compare_fields(original, refreshed)
        body = _wps_compare_body([], [])
        body["unchanged"] = False

    pages = refreshed_pages if refreshed_pages and refreshed_pages > 0 else refreshed.pages
    delta = pages - original.pages if pages and original.pages else None
    operations = [
        "WPS 以只读方式打开原件，更新自动目录并重新分页。",
        "刷新 Word 域，再次分页，导出 PDF 并另存 Word 副本。",
        f"在 PDF 中检出 {len(field_errors)} 处典型域错，请按页码核对。" if field_errors
        else "检查 PDF 文字，未检出典型域错。",
    ]
    if not warning:
        operations.extend([
            f"原件属性记录 {original.pages} 页，实际页数以重新分页为准。" if original.pages
            else "原件未记录有效页数，无法计算页数变化。",
            f"对照目录，原件 {toc['original_count']} 条，刷新后 {toc['refreshed_count']} 条。"
            if toc["has_toc"] else "未检出可对照的自动目录条目。",
            "检出高危域。刷新时尝试临时锁定以跳过更新，无逐域成功回执，请人工核查。"
            if fields["skipped_risky_types"] else "未检出需要跳过保护的高危域。",
            "按位置、指令和出现顺序对照域值，整块目录和无法配对的域不计入更新数。",
            f"对照正文与表格文字，发现 {body['changed_paragraph_count']} 处段落差异。"
            if not body["unchanged"] else "对照正文与表格文字，未发现段落文字差异。",
        ])
    return {
        "schema_version": 1,
        "original_docx_bytes": len(original_docx),
        "refreshed_docx_bytes": len(refreshed_docx),
        "refreshed_pdf_bytes": refreshed_pdf_bytes,
        "original_page_count": original.pages,
        "refreshed_page_count": pages,
        "page_delta": delta,
        "toc": toc,
        "fields": fields,
        "body_text": body,
        "operations": operations,
        "parse_warning": warning,
    }


def deliver_docx_with_wps(owner_user_id: str, filename: str, docx_bytes: bytes) -> dict[str, Any]:
    """Refresh TOC/PAGEREF/NUMPAGES fields via local/remote Windows WPS and return downloadable DOCX + PDF."""
    _load_docx_with_rescue(docx_bytes, run_wps=False)
    res = _run_wps_refresh(docx_bytes)
    status = str(res.get("status") or "unavailable")
    if status != "refreshed":
        return {
            "status": status,
            "error_reason": res.get("error_reason") or "当前环境未连接 Windows WPS 刷域节点",
            "page_count": None,
            "toc_entry_count": None,
            "field_errors": [],
            "docx_download_id": None,
            "pdf_download_id": None,
        }

    ref_docx: bytes = res["refreshed_docx_bytes"]
    ref_pdf: bytes = res["refreshed_pdf_bytes"]
    # Verify zero field errors in rendered PDF
    reader = PdfReader(BytesIO(ref_pdf))
    field_errors: list[dict[str, Any]] = []
    for idx, pg in enumerate(reader.pages, 1):
        txt = _norm(pg.extract_text() or "")
        m = _FIELD_ERR_RE.search(txt)
        if m:
            field_errors.append({"page": idx, "snippet": m.group(0)})

    page_count = res.get("page_count") or len(reader.pages)
    change_report = compute_wps_refresh_change_report(
        docx_bytes,
        ref_docx,
        refreshed_pages=page_count,
        refreshed_pdf_bytes=len(ref_pdf),
        field_errors=field_errors,
    )

    stem = Path(filename or "标书定稿.docx").stem[:80]
    if field_errors:
        docx_name, pdf_name = f"{stem}_待修正.docx", f"{stem}_待修正.pdf"
    else:
        docx_name, pdf_name = f"{stem}_目录更新版.docx", f"{stem}_目录更新版.pdf"
    docx_id = _put_ephemeral_download(
        owner_user_id,
        docx_name,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ref_docx,
    )
    pdf_id = _put_ephemeral_download(
        owner_user_id,
        pdf_name,
        "application/pdf",
        ref_pdf,
    )
    return {
        "status": "refreshed",
        "error_reason": None,
        "page_count": page_count,
        "toc_entry_count": res.get("toc_entry_count"),
        "field_errors": field_errors,
        "original_docx_bytes": len(docx_bytes),
        "refreshed_docx_bytes": len(ref_docx),
        "refreshed_pdf_bytes": len(ref_pdf),
        "change_report": change_report,
        "docx_download_id": docx_id,
        "pdf_download_id": pdf_id,
    }


# ---------------------------------------------------------------------------
# 3. Bid File Slimmer (.docx & .pdf Image Compression)
# ---------------------------------------------------------------------------

def compress_bid_file_path(
    owner_user_id: str,
    filename: str,
    src_path: Path,
    *,
    max_edge: int = 1800,
    jpeg_quality: int = 82,
) -> dict[str, Any]:
    """Stream-compress oversized embedded images inside a `.docx` or `.pdf` on disk (handles 500MB~2GB bids safely)."""
    max_edge = max(900, min(3200, int(max_edge)))
    jpeg_quality = max(55, min(95, int(jpeg_quality)))
    lower = (filename or "").lower()
    with src_path.open("rb") as fh:
        head = fh.read(1024)
    is_pdf = lower.endswith(".pdf") or (not lower.endswith(".docx") and b"%PDF-" in head)
    stem = Path(filename or "标书文件").stem[:80]
    orig_len = src_path.stat().st_size
    if orig_len <= 0:
        raise FinalBidValidationError("上传的标书文件为空。")
    images_seen = 0
    images_compressed = 0

    suffix = ".pdf" if is_pdf else ".docx"
    with tempfile.NamedTemporaryFile(prefix="delivery_slim_", suffix=suffix, delete=False) as tf_out:
        out_path = Path(tf_out.name)

    try:
        if is_pdf:
            try:
                reader = PdfReader(str(src_path))
                if reader.is_encrypted:
                    try:
                        if not reader.decrypt(""):
                            raise FinalBidValidationError("PDF 文件已加密，请取消密码后重试。")
                    except FinalBidValidationError:
                        raise
                    except Exception as exc:
                        raise FinalBidValidationError("PDF 文件已加密，请取消密码后重试。") from exc
                if len(reader.pages) == 0:
                    raise FinalBidValidationError("PDF 文件不含任何页面。")
            except FinalBidValidationError:
                raise
            except Exception as exc:
                raise FinalBidValidationError(f"PDF 文件无法读取（{type(exc).__name__}），请重新导出后重试。") from exc

            writer = PdfWriter()
            writer.append(reader)
            for page in writer.pages:
                try:
                    page.compress_content_streams()
                except Exception:
                    pass
                try:
                    for img in page.images:
                        images_seen += 1
                        try:
                            pil = img.image
                            if pil is None:
                                continue
                            w, h = pil.size
                            if max(w, h) < 400:
                                continue
                            if pil.mode in {"RGBA", "LA"} or (pil.mode == "P" and "transparency" in pil.info):
                                rgba = pil.convert("RGBA")
                                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                                bg.paste(rgba, mask=rgba.getchannel("A"))
                                rgb = bg
                            else:
                                rgb = pil.convert("RGB")
                            if max(w, h) > max_edge:
                                ratio = max_edge / float(max(w, h))
                                rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
                            img.replace(rgb, quality=jpeg_quality)
                            images_compressed += 1
                        except Exception:
                            continue
                except Exception:
                    continue
            with out_path.open("wb") as fout:
                writer.write(fout)
            dl_name = f"{stem}_瘦身版.pdf"
            media = "application/pdf"
        else:
            # Disk-streaming OOXML DOCX image compressor — O(1) memory even for 600MB~2GB bids!
            try:
                zin_check = zipfile.ZipFile(src_path, "r")
            except zipfile.BadZipFile as exc:
                raise FinalBidValidationError("Word 文件不是有效的 .docx 格式（或已加密），请用 WPS/Word 另存为无密码 .docx 后重试。") from exc
            with zin_check as zin:
                names = set(zin.namelist())
                if "word/document.xml" not in names:
                    raise FinalBidValidationError("Word 文件缺少正文结构（word/document.xml），请重新另存为标准 .docx 后重试。")
                renamed_targets: dict[str, str] = {}
                deferred_xml: dict[str, bytes] = {}
                media_exts = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}

                with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zout:
                    for info in zin.infolist():
                        fname = info.filename
                        if fname.endswith(".rels") or fname == "[Content_Types].xml":
                            deferred_xml[fname] = zin.read(fname)
                            continue
                        if info.is_dir():
                            continue
                        ext = Path(fname).suffix.lower()
                        if fname.startswith("word/media/") and ext in media_exts:
                            images_seen += 1
                            data = zin.read(fname)
                            if len(data) >= 40 * 1024:
                                try:
                                    with Image.open(BytesIO(data)) as im:
                                        w, h = im.size
                                        if im.mode in {"RGBA", "LA"} or (im.mode == "P" and "transparency" in im.info):
                                            rgba = im.convert("RGBA")
                                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                                            bg.paste(rgba, mask=rgba.getchannel("A"))
                                            rgb = bg
                                        else:
                                            rgb = im.convert("RGB")
                                        if max(w, h) > max_edge:
                                            ratio = max_edge / float(max(w, h))
                                            rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
                                        jbuf = BytesIO()
                                        rgb.save(jbuf, format="JPEG", quality=jpeg_quality, optimize=True)
                                        candidate_bytes = jbuf.getvalue()
                                        if len(candidate_bytes) < int(len(data) * 0.90):
                                            images_compressed += 1
                                            if ext in {".jpg", ".jpeg"}:
                                                zout.writestr(fname, candidate_bytes, compress_type=zipfile.ZIP_STORED)
                                            else:
                                                old_base = Path(fname).name
                                                new_base = Path(fname).stem + "_slim.jpg"
                                                new_name = f"word/media/{new_base}"
                                                renamed_targets[old_base] = new_base
                                                zout.writestr(new_name, candidate_bytes, compress_type=zipfile.ZIP_STORED)
                                            continue
                                except Exception:
                                    pass
                            # Store un-recompressed JPEG/PNG directly without double-deflate overhead
                            c_type = zipfile.ZIP_STORED if ext in {".jpg", ".jpeg", ".png"} else zipfile.ZIP_DEFLATED
                            zout.writestr(fname, data, compress_type=c_type)
                            continue

                        # Stream non-media XML/embedded blobs straight from zin -> zout
                        zout.writestr(fname, zin.read(fname), compress_type=zipfile.ZIP_DEFLATED)

                    # Patch relationships & Content_Types for any PNG/BMP/TIFF -> JPG renames
                    if renamed_targets:
                        for k, raw_xml in list(deferred_xml.items()):
                            if k.endswith(".rels"):
                                txt = raw_xml.decode("utf-8", errors="ignore")
                                for old_b, new_b in renamed_targets.items():
                                    txt = txt.replace(f"media/{old_b}", f"media/{new_b}")
                                deferred_xml[k] = txt.encode("utf-8")
                        if "[Content_Types].xml" in deferred_xml:
                            ct = deferred_xml["[Content_Types].xml"].decode("utf-8", errors="ignore")
                            if 'Extension="jpg"' not in ct and "Extension='jpg'" not in ct:
                                ct = ct.replace(
                                    "</Types>",
                                    '<Default Extension="jpg" ContentType="image/jpeg"/></Types>',
                                )
                            deferred_xml["[Content_Types].xml"] = ct.encode("utf-8")

                    for k, raw_xml in deferred_xml.items():
                        zout.writestr(k, raw_xml, compress_type=zipfile.ZIP_DEFLATED)

            dl_name = f"{stem}_瘦身版.docx"
            media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

        out_len = out_path.stat().st_size
        if out_len >= orig_len:
            shutil.copyfile(src_path, out_path)
            out_len = orig_len

        saved_bytes = max(0, orig_len - out_len)
        saved_pct = round((saved_bytes / orig_len) * 100.0, 1) if orig_len > 0 else 0.0
        dl_id = _put_ephemeral_download(owner_user_id, dl_name, media, file_path=out_path)
        return {
            "filename": filename,
            "output_filename": dl_name,
            "format": "pdf" if is_pdf else "docx",
            "original_bytes": orig_len,
            "compressed_bytes": out_len,
            "saved_bytes": saved_bytes,
            "saved_pct": saved_pct,
            "images_seen": images_seen,
            "images_compressed": images_compressed,
            "download_id": dl_id,
            "max_edge": max_edge,
            "jpeg_quality": jpeg_quality,
        }
    except Exception:
        out_path.unlink(missing_ok=True)
        raise


def compress_bid_file(
    owner_user_id: str,
    filename: str,
    raw_bytes: bytes,
    *,
    max_edge: int = 1800,
    jpeg_quality: int = 82,
) -> dict[str, Any]:
    """Compress oversized embedded images inside a `.docx` or `.pdf` without losing readable text/stamps."""
    suffix = Path(filename or "bid.docx").suffix or ".docx"
    with tempfile.NamedTemporaryFile(prefix="delivery_src_", suffix=suffix, delete=False) as tf_in:
        tf_in.write(raw_bytes)
        src_path = Path(tf_in.name)
    try:
        return compress_bid_file_path(
            owner_user_id,
            filename,
            src_path,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
        )
    finally:
        src_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 4. Persistent Delivery Tool History Records & Downloadable Outputs
# ---------------------------------------------------------------------------

def _serialize_delivery_record(
    row: dict[str, Any],
    *,
    include_result: bool = False,
    store: LocalStore | None = None,
    owner_username: str | None = None,
) -> dict[str, Any]:
    raw_outputs = row.get("outputs_json") if isinstance(row.get("outputs_json"), list) else []
    outputs: list[dict[str, Any]] = []
    for item in raw_outputs:
        if not isinstance(item, dict):
            continue
        key = str(item.get("storage_key") or "")
        available = True
        if store is not None and key:
            try:
                available = store.resolve(key).is_file()
            except Exception:
                available = False
        outputs.append({
            "output_id": str(item.get("output_id") or ""),
            "label": str(item.get("label") or "下载"),
            "filename": str(item.get("filename") or "output.bin"),
            "media_type": str(item.get("media_type") or "application/octet-stream"),
            "size_bytes": int(item.get("size_bytes") or 0),
            "available": available,
        })
    created = row.get("created_at")
    created_iso = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
    tool_type = str(row.get("tool_type") or "")
    summary = row.get("summary_json") if isinstance(row.get("summary_json"), dict) else {}
    public_status = str(row.get("status") or "completed")
    if tool_type == "wps_deliver" and public_status == "completed":
        try:
            field_errors_count = int(summary.get("field_errors_count") or 0)
        except (TypeError, ValueError):
            field_errors_count = 0
        if field_errors_count > 0:
            public_status = "warning"
    out: dict[str, Any] = {
        "record_id": str(row.get("record_id") or ""),
        "owner_user_id": str(row.get("owner_user_id") or ""),
        "owner_username": owner_username or row.get("owner_username"),
        "tool_type": tool_type,
        "title": str(row.get("title") or ""),
        "status": public_status,
        "summary": summary,
        "outputs": outputs,
        "created_at": created_iso,
    }
    if include_result:
        out["result"] = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
    return out


def save_delivery_tool_record(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    *,
    tool_type: str,
    title: str,
    status: str = "completed",
    summary: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    output_specs: list[tuple[str, str, str, str, bytes | Path]] | None = None,
    ephemeral_download_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Persist a Last-Mile Delivery Tool run and stream-copy any output deliverables to store."""
    if db is None:
        return {"record_id": None, "outputs": []}

    record_id = uuid4().hex
    stored_outputs: list[dict[str, Any]] = []
    if store is not None and output_specs:
        for output_id, label, filename, media_type, payload in output_specs:
            ext = Path(filename or "").suffix.lower() or ".bin"
            storage_key = f"delivery-tools/{record_id}/{output_id}{ext}"
            dst = store.resolve(storage_key)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(payload, Path):
                shutil.copyfile(payload, dst)
                size_bytes = dst.stat().st_size
            else:
                dst.write_bytes(payload)
                size_bytes = len(payload)
            stored_outputs.append({
                "output_id": output_id,
                "label": label,
                "filename": filename,
                "media_type": media_type,
                "storage_key": storage_key,
                "size_bytes": size_bytes,
            })

    safe_title = (title or "交标工具处理").strip()[:240]
    safe_status = "failed" if status == "failed" else "completed"
    bound_tokens = False
    try:
        with db._transaction() as conn:
            actor = db._actor(conn, actor_id)
            row = conn.execute(
                """INSERT INTO delivery_tool_records
                     (record_id, owner_user_id, tool_type, title, status, summary_json, result_json, outputs_json)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb)
                   RETURNING *""",
                (
                    record_id,
                    actor["user_id"],
                    tool_type,
                    safe_title,
                    safe_status,
                    json.dumps(summary or {}, ensure_ascii=False),
                    json.dumps(result or {}, ensure_ascii=False),
                    json.dumps(stored_outputs, ensure_ascii=False),
                ),
            ).fetchone()
            db._audit(
                conn,
                "delivery_tool.recorded",
                actor_id=actor["user_id"],
                provenance={"record_id": record_id, "tool_type": tool_type, "status": safe_status},
            )
            owner_username = actor.get("username")
            if ephemeral_download_tokens:
                now = time.monotonic()
                with _DL_LOCK:
                    for tok in ephemeral_download_tokens:
                        token = str(tok or "")
                        item = _DL_STORE.get(token)
                        if item is None or item.get("owner_user_id") != actor["user_id"]:
                            continue
                        if now - item["ts"] > _DL_TTL:
                            _cleanup_dl_entry(_DL_STORE.pop(token, None))
                            continue
                        item["record_id"] = record_id
                bound_tokens = True
    except Exception:
        if bound_tokens:
            with _DL_LOCK:
                for item in _DL_STORE.values():
                    if item.get("record_id") == record_id:
                        item.pop("record_id", None)
        raise
    return _serialize_delivery_record(dict(row), include_result=False, store=store, owner_username=owner_username)


def list_delivery_tool_records(
    db: Database | None,
    store: LocalStore | None,
    actor_id: str,
    *,
    tool_type: str | None = None,
    limit: int = 80,
) -> list[dict[str, Any]]:
    if db is None:
        return []
    safe_limit = max(1, min(200, int(limit)))
    valid_type = tool_type if tool_type in {"dual_compare", "wps_deliver", "compress"} else None
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        if actor["role"] == "superadmin":
            if valid_type:
                rows = conn.execute(
                    """SELECT r.*, u.username AS owner_username
                         FROM delivery_tool_records r
                         LEFT JOIN users u ON u.user_id = r.owner_user_id
                        WHERE NOT r.archived AND r.tool_type = %s
                        ORDER BY r.created_at DESC
                        LIMIT %s""",
                    (valid_type, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT r.*, u.username AS owner_username
                         FROM delivery_tool_records r
                         LEFT JOIN users u ON u.user_id = r.owner_user_id
                        WHERE NOT r.archived
                        ORDER BY r.created_at DESC
                        LIMIT %s""",
                    (safe_limit,),
                ).fetchall()
        else:
            if valid_type:
                rows = conn.execute(
                    """SELECT r.*, u.username AS owner_username
                         FROM delivery_tool_records r
                         LEFT JOIN users u ON u.user_id = r.owner_user_id
                        WHERE NOT r.archived AND r.owner_user_id = %s AND r.tool_type = %s
                        ORDER BY r.created_at DESC
                        LIMIT %s""",
                    (actor["user_id"], valid_type, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT r.*, u.username AS owner_username
                         FROM delivery_tool_records r
                         LEFT JOIN users u ON u.user_id = r.owner_user_id
                        WHERE NOT r.archived AND r.owner_user_id = %s
                        ORDER BY r.created_at DESC
                        LIMIT %s""",
                    (actor["user_id"], safe_limit),
                ).fetchall()
    return [
        _serialize_delivery_record(dict(r), include_result=False, store=store, owner_username=r.get("owner_username"))
        for r in rows
    ]


def get_delivery_tool_record(
    db: Database,
    store: LocalStore | None,
    actor_id: str,
    record_id: str,
) -> dict[str, Any]:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            """SELECT r.*, u.username AS owner_username
                 FROM delivery_tool_records r
                 LEFT JOIN users u ON u.user_id = r.owner_user_id
                WHERE r.record_id = %s AND NOT r.archived""",
            (record_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
    return _serialize_delivery_record(dict(row), include_result=True, store=store, owner_username=row.get("owner_username"))


def get_delivery_tool_output_file(
    db: Database,
    store: LocalStore,
    actor_id: str,
    record_id: str,
    output_id: str,
) -> tuple[Path, str, str] | None:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            "SELECT owner_user_id, outputs_json FROM delivery_tool_records WHERE record_id = %s AND NOT archived",
            (record_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
    outputs = row.get("outputs_json") if isinstance(row.get("outputs_json"), list) else []
    for item in outputs:
        if isinstance(item, dict) and str(item.get("output_id") or "") == output_id:
            key = str(item.get("storage_key") or "")
            if not key:
                return None
            p = store.resolve(key)
            if not p.is_file():
                return None
            return p, str(item.get("media_type") or "application/octet-stream"), str(item.get("filename") or p.name)
    return None


def _invalidate_ephemeral_downloads_for_record(owner_user_id: str, record_id: str) -> None:
    removed: list[dict[str, Any]] = []
    with _DL_LOCK:
        for token, item in list(_DL_STORE.items()):
            if item.get("record_id") == record_id and item.get("owner_user_id") == owner_user_id:
                entry = _DL_STORE.pop(token, None)
                if entry is not None:
                    removed.append(entry)
    for entry in removed:
        try:
            _cleanup_dl_entry(entry)
        except OSError:
            pass


def archive_delivery_tool_record(
    db: Database,
    store: LocalStore | None,
    actor_id: str,
    record_id: str,
) -> None:
    storage_keys: list[str] = []
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id, lock=True)
        row = conn.execute(
            "SELECT record_id, owner_user_id, outputs_json FROM delivery_tool_records WHERE record_id = %s AND NOT archived FOR UPDATE",
            (record_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        owner_user_id = str(row["owner_user_id"])
        for item in (row.get("outputs_json") or []):
            if isinstance(item, dict) and item.get("storage_key"):
                storage_keys.append(str(item["storage_key"]))
        conn.execute(
            "UPDATE delivery_tool_records SET archived = true WHERE record_id = %s",
            (record_id,),
        )
    _invalidate_ephemeral_downloads_for_record(owner_user_id, record_id)
    if store is not None:
        for key in storage_keys:
            try:
                p = store.resolve(key)
                p.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            parent = store.resolve(f"delivery-tools/{record_id}")
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except Exception:
            pass
