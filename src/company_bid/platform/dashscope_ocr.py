"""Alibaba Cloud Bailian (DashScope) `qwen3.5-ocr` client for company archive maintenance.

Design contracts:
- Zero auto-retries: at most 1 external HTTP request per uncached page image.
- Deterministic SHA-256 caching on disk (`assistant-ocr/dashscope/<sha[:2]>/<sha>/success.json`)
  and in PostgreSQL (`archive_page_ocr` with `mode='dashscope'`), isolated from intranet & DeepSeek OCR.
- Independent spend logging in `dashscope_retrieval_ledger` (`operation='ocr'`), never mixed with
  the DeepSeek ledger.
- Credentials come ONLY from `resolve_dashscope_api_key()` (`COMPANY_BID_DASHSCOPE_API_KEY`,
  `COMPANY_BID_DASHSCOPE_KEY_FILE`, or `.local/credentials/dashscope.key`). Never logged or echoed.
- Output preserves full top-to-bottom reading order and standard Markdown pipe tables so local
  itemized-pricing extraction & redaction (`protected_pricing.py`) works seamlessly downstream.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
from time import perf_counter
from typing import Any, Callable
import urllib.error
import urllib.request
from uuid import uuid4

from PIL import Image, ImageOps

from ..dashscope_retrieval import (
    DashScopeUsageRecord,
    record_dashscope_ledger_pg,
    resolve_dashscope_api_key,
)
from ..storage import atomic_json, digest
from . import tender_ocr

_LOGGER = logging.getLogger(__name__)

DASHSCOPE_OCR_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DEFAULT_DASHSCOPE_OCR_MODEL = "qwen3.5-ocr"
DEFAULT_DASHSCOPE_OCR_TIMEOUT_SECONDS = 60.0
DASHSCOPE_OCR_CNY_PER_PAGE = 0.003  # conservative preflight estimate (~¥0.0022 observed on dense page)
_INPUT_CNY_PER_1M = Decimal("0.50")
_OUTPUT_CNY_PER_1M = Decimal("2.00")

_OCR_PROMPT = (
    "请按从上到下的阅读顺序，完整逐字转录图片中的全部内容（包括所有段落、标题、编号条款、"
    "页眉页脚、签章文字及表格，绝对不要遗漏表格上方或下方的正文）。"
    "其中表格使用标准 Markdown 管道表（| 列1 | 列2 |）表示，保持原行列对应，"
    "不要省略、总结或编造任何数字；直接输出纯文本/Markdown，不要用代码块包裹。"
)

_OUTER_FENCE_RE = re.compile(r"^\s*```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)


def dashscope_ocr_model() -> str:
    return os.environ.get("COMPANY_BID_DASHSCOPE_OCR_MODEL", "").strip() or DEFAULT_DASHSCOPE_OCR_MODEL


def dashscope_ocr_endpoint() -> str:
    return os.environ.get("COMPANY_BID_DASHSCOPE_OCR_URL", "").strip() or DASHSCOPE_OCR_ENDPOINT


def configured_archive_ocr_engine() -> str:
    """Return host-configured default archive/legacy OCR engine (`dashscope`, `intranet_paddle`, `deepseek`, `deepseek_vision`, `offline`, or ``)."""
    raw = os.environ.get("COMPANY_BID_ARCHIVE_OCR_ENGINE", "").strip().lower()
    if raw in {"dashscope", "intranet_paddle", "deepseek", "deepseek_vision", "offline"}:
        return raw
    return ""


def configured_audit_vision_engine() -> str:
    """Return host-configured vision/OCR engine for Standalone Final Bid Audit (`/app/audit`).

    Independently controlled by `COMPANY_BID_AUDIT_VISION_ENGINE` so archive/legacy OCR can run on
    intranet GPU PaddleOCR (`intranet_paddle`) while Standalone Bid Audit keeps DeepSeek native
    multimodal vision (`deepseek`). Falls back to `configured_archive_ocr_engine()` when unset.
    """
    raw = os.environ.get("COMPANY_BID_AUDIT_VISION_ENGINE", "").strip().lower()
    if raw in {"dashscope", "intranet_paddle", "deepseek", "deepseek_vision", "offline"}:
        return raw
    return configured_archive_ocr_engine()


def use_dashscope_for_archive_ocr() -> bool:
    return configured_archive_ocr_engine() == "dashscope"


def dashscope_ocr_status() -> dict[str, Any]:
    """Zero-network config readiness check for UI preflight banners."""
    key = resolve_dashscope_api_key()
    model = dashscope_ocr_model()
    return {
        "configured": bool(key),
        "ok": bool(key),
        "model": model,
        "endpoint": dashscope_ocr_endpoint(),
        "estimated_cny_per_page": DASHSCOPE_OCR_CNY_PER_PAGE,
        "error": "" if key else "未配置阿里云百炼密钥（.local/credentials/dashscope.key 或 COMPANY_BID_DASHSCOPE_API_KEY）",
    }


def _cache_dir(library, image_sha: str) -> Path:
    return library.store.resolve(f"assistant-ocr/dashscope/{image_sha[:2]}/{image_sha}")


def _engine_fingerprint(model: str) -> str:
    return f"dashscope:{model}"


def lookup_dashscope_cache(library, image_sha: str, *, model: str | None = None) -> dict[str, Any] | None:
    """Return cached DashScope OCR record if verified on disk for `image_sha`."""
    folder = _cache_dir(library, image_sha)
    path = folder / "success.json"
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("image_sha256") != image_sha:
            return None
        if model and rec.get("model") and rec.get("model") != model:
            return None
        text = str(rec.get("text") or "")
        if rec.get("text_sha256") and digest(text) != rec["text_sha256"]:
            return None
        return rec
    except Exception:
        return None


def _encode_image_jpeg_data_url(image_path: Path, *, max_edge: int = 2200, quality: int = 88) -> tuple[str, int]:
    """Encode local PNG/JPG scan into a compact RGB JPEG data URL for fast DashScope transfer."""
    with Image.open(image_path) as im:
        oriented = ImageOps.exif_transpose(im)
        rgb = oriented.convert("RGB") if oriented.mode != "RGB" else oriented.copy()
        w, h = rgb.size
        if max(w, h) > max_edge:
            ratio = max_edge / float(max(w, h))
            rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        rgb.close()
        if oriented is not im:
            oriented.close()
    raw = buf.getvalue()
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"), len(raw)


def _clean_ocr_output(content: str) -> str:
    txt = (content or "").strip()
    m = _OUTER_FENCE_RE.match(txt)
    if m:
        txt = m.group(1).strip()
    return txt


def _estimate_ocr_cny(prompt_tokens: int, completion_tokens: int) -> Decimal:
    in_cost = Decimal(max(0, int(prompt_tokens))) * _INPUT_CNY_PER_1M / Decimal(1_000_000)
    out_cost = Decimal(max(0, int(completion_tokens))) * _OUTPUT_CNY_PER_1M / Decimal(1_000_000)
    return (in_cost + out_cost).quantize(Decimal("0.000001"))


def _default_transport(
    endpoint: str,
    api_key: str,
    payload_bytes: bytes,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(
        endpoint,
        data=payload_bytes,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), body


def _persist_dashscope_ocr_pg(
    library,
    *,
    image_sha256: str,
    model: str,
    call_id: str,
    request_sha256: str,
    response_sha256: str,
    text_sha256: str,
    cleaned_text: str,
    usage_rec: DashScopeUsageRecord | None = None,
) -> None:
    db = getattr(library, "db", None)
    if db is None or not hasattr(db, "_transaction"):
        return
    try:
        from .archive_entities import record_verified_page_ocr

        with db._transaction() as conn:
            record_verified_page_ocr(
                conn,
                image_sha256=image_sha256,
                mode="dashscope",
                engine_fingerprint=_engine_fingerprint(model),
                call_id=call_id,
                request_sha256=request_sha256,
                response_sha256=response_sha256,
                text_sha256=text_sha256,
                cleaned_text=cleaned_text,
            )
            if usage_rec is not None:
                record_dashscope_ledger_pg(conn, usage_rec)
    except Exception:
        pass


def read_page_dashscope(
    library,
    png_path: Path,
    image_sha: str,
    *,
    model: str | None = None,
    endpoint: str | None = None,
    api_key: str | None = None,
    timeout: float = DEFAULT_DASHSCOPE_OCR_TIMEOUT_SECONDS,
    transport: Callable[[str, str, bytes, float], tuple[int, bytes]] | None = None,
) -> dict[str, Any]:
    """Read one scan page via Alibaba Cloud Bailian (`qwen3.5-ocr`) with SHA-256 caching and zero retries."""
    use_model = (model or dashscope_ocr_model()).strip()
    use_endpoint = (endpoint or dashscope_ocr_endpoint()).strip()
    folder = _cache_dir(library, image_sha)

    with tender_ocr._page_lock(folder / "dashscope.lock", lambda: None):
        cached = lookup_dashscope_cache(library, image_sha, model=use_model)
        if cached is not None:
            return {
                "text": str(cached.get("text") or ""),
                "items": [],
                "ocr_status": "cached",
                "ocr_error_code": None,
                "called": 0,
                "model": cached.get("model") or use_model,
                "estimated_cny": 0.0,
            }

        key = api_key if api_key is not None else resolve_dashscope_api_key()
        if not key:
            return {
                "text": "",
                "items": [],
                "ocr_status": "failed",
                "ocr_error_code": "DASHSCOPE_OCR_KEY_MISSING",
                "called": 0,
                "model": use_model,
                "estimated_cny": 0.0,
            }

        try:
            data_url, _ = _encode_image_jpeg_data_url(png_path)
        except Exception as exc:
            _LOGGER.warning("DashScope OCR failed to encode image %s: %s", image_sha[:12], type(exc).__name__)
            return {
                "text": "",
                "items": [],
                "ocr_status": "failed",
                "ocr_error_code": "DASHSCOPE_OCR_IMAGE_INVALID",
                "called": 0,
                "model": use_model,
                "estimated_cny": 0.0,
            }

        payload = {
            "model": use_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_url}},
                        {"type": "text", "text": _OCR_PROMPT},
                    ],
                }
            ],
            "temperature": 0.0,
        }
        payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_sha = hashlib.sha256(payload_bytes).hexdigest()
        call_id = uuid4().hex
        send = transport or _default_transport

        started = perf_counter()
        try:
            status_code, raw_resp = send(use_endpoint, key, payload_bytes, timeout)
        except Exception as exc:
            latency_ms = int((perf_counter() - started) * 1000)
            _LOGGER.warning("DashScope OCR transport error (%s): %s", type(exc).__name__, str(exc)[:180])
            atomic_json(folder / "failure.json", {
                "call_id": call_id,
                "image_sha256": image_sha,
                "model": use_model,
                "error_code": "DASHSCOPE_OCR_UNREACHABLE",
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            })
            return {
                "text": "",
                "items": [],
                "ocr_status": "failed",
                "ocr_error_code": "DASHSCOPE_OCR_UNREACHABLE",
                "called": 1,
                "model": use_model,
                "latency_ms": latency_ms,
                "estimated_cny": 0.0,
            }

        latency_ms = int((perf_counter() - started) * 1000)
        resp_sha = hashlib.sha256(raw_resp).hexdigest()
        if status_code != 200:
            err_code = f"DASHSCOPE_OCR_HTTP_{status_code}"
            _LOGGER.warning("DashScope OCR returned HTTP %s for %s", status_code, image_sha[:12])
            atomic_json(folder / "failure.json", {
                "call_id": call_id,
                "image_sha256": image_sha,
                "model": use_model,
                "error_code": err_code,
                "http_status": status_code,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            })
            return {
                "text": "",
                "items": [],
                "ocr_status": "failed",
                "ocr_error_code": err_code,
                "called": 1,
                "model": use_model,
                "latency_ms": latency_ms,
                "estimated_cny": 0.0,
            }

        try:
            body = json.loads(raw_resp.decode("utf-8"))
            choices = body.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices else {}
            content = msg.get("content")
            if isinstance(content, list):
                content = "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
            cleaned_text = _clean_ocr_output(str(content or ""))
            usage = body.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
            cost_cny = _estimate_ocr_cny(prompt_tokens, completion_tokens)
        except Exception as exc:
            _LOGGER.warning("DashScope OCR response parse error (%s)", type(exc).__name__)
            atomic_json(folder / "failure.json", {
                "call_id": call_id,
                "image_sha256": image_sha,
                "model": use_model,
                "error_code": "DASHSCOPE_OCR_RESPONSE_INVALID",
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            })
            return {
                "text": "",
                "items": [],
                "ocr_status": "failed",
                "ocr_error_code": "DASHSCOPE_OCR_RESPONSE_INVALID",
                "called": 1,
                "model": use_model,
                "latency_ms": latency_ms,
                "estimated_cny": 0.0,
            }

        text_sha = digest(cleaned_text)
        record = {
            "schema": "bid.dashscope-ocr.v1",
            "call_id": call_id,
            "image_sha256": image_sha,
            "model": use_model,
            "endpoint": use_endpoint,
            "request_sha256": req_sha,
            "response_sha256": resp_sha,
            "text_sha256": text_sha,
            "text": cleaned_text,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "estimated_cny": str(cost_cny),
            "latency_ms": latency_ms,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        atomic_json(folder / "success.json", record)
        usage_rec = DashScopeUsageRecord(
            operation="ocr",
            model_id=use_model,
            provider="dashscope",
            input_count=1,
            total_tokens=total_tokens,
            estimated_cny=cost_cny,
            latency_ms=latency_ms,
            degraded=False,
            status="ok",
        )
        _persist_dashscope_ocr_pg(
            library,
            image_sha256=image_sha,
            model=use_model,
            call_id=call_id,
            request_sha256=req_sha,
            response_sha256=resp_sha,
            text_sha256=text_sha,
            cleaned_text=cleaned_text,
            usage_rec=usage_rec,
        )
        return {
            "text": cleaned_text,
            "items": [],
            "ocr_status": "recognized",
            "ocr_error_code": None,
            "called": 1,
            "model": use_model,
            "total_tokens": total_tokens,
            "estimated_cny": float(cost_cny),
            "latency_ms": latency_ms,
        }
