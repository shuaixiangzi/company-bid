"""Aliyun DashScope text-embedding-v4 (512d) & qwen3-rerank client with strict timeout,
automatic local fallback, compact f16/SQ8 vector serialization, and independent spend ledger.

Credentials are read ONLY from `COMPANY_BID_DASHSCOPE_API_KEY` or `COMPANY_BID_DASHSCOPE_KEY_FILE`
(defaulting to project-local `.local/credentials/dashscope.key`). Never references legacy workspaces
and never logs or returns raw API keys.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sqlite3
import struct
import time
import urllib.error
import urllib.request

import numpy as np

_LOGGER = logging.getLogger(__name__)

DASHSCOPE_EMBED_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
DASHSCOPE_RERANK_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
DEFAULT_EMBED_MODEL = "text-embedding-v4"
DEFAULT_EMBED_DIMENSIONS = 512
DEFAULT_RERANK_MODEL = "qwen3-rerank"
DEFAULT_QUERY_TIMEOUT_SECONDS = 2.5
DEFAULT_DOC_TIMEOUT_SECONDS = 10.0
DASHSCOPE_MAX_BATCH_SIZE = 10

# Conservative CNY / 1k tokens estimates (kept strictly separate from DeepSeek ledger)
_PRICE_CNY_PER_1K = {
    "text-embedding-v4": Decimal("0.0005"),
    "text-embedding-v3": Decimal("0.0005"),
    "qwen3-rerank": Decimal("0.0008"),
    "gte-rerank-v2": Decimal("0.0008"),
}


class DashScopeError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, is_timeout: bool = False):
        super().__init__(message or code)
        self.code = code
        self.is_timeout = is_timeout


@dataclass(frozen=True)
class RerankHit:
    index: int
    relevance_score: float


@dataclass(frozen=True)
class DashScopeUsageRecord:
    operation: str
    model_id: str
    provider: str
    input_count: int
    total_tokens: int
    estimated_cny: Decimal
    latency_ms: int
    degraded: bool
    status: str
    error_code: str | None = None


# ---------------------------------------------------------------------------
# Compact vector quantization (proven 0.0000 ranking loss in Exp 1)
# ---------------------------------------------------------------------------

def pack_vector(vec: np.ndarray | Sequence[float], dtype: str = "f16") -> bytes:
    """Serialize an L2-normalized float vector into compact f16, SQ8 (int8), or f32 bytes."""
    arr = np.asarray(vec, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("Vector must be non-empty 1-D.")
    if dtype == "f16":
        return arr.astype("<f2").tobytes()
    if dtype == "f32":
        return arr.astype("<f4").tobytes()
    if dtype == "sq8":
        vmin = float(arr.min())
        vmax = float(arr.max())
        scale = (vmax - vmin) / 255.0 if vmax > vmin else 1.0
        q = np.clip(np.round((arr - vmin) / scale), 0, 255).astype(np.uint8)
        return struct.pack("<2f", vmin, scale) + q.tobytes()
    raise ValueError(f"Unsupported storage_dtype: {dtype}")


def unpack_vector(raw: bytes, dimensions: int, dtype: str = "f16") -> np.ndarray:
    """Decode f16, SQ8, or f32 bytes back into a contiguous float32 L2-normalized vector."""
    if dtype == "f16":
        if len(raw) != dimensions * 2:
            raise ValueError("Invalid f16 vector length.")
        arr = np.frombuffer(raw, dtype="<f2").astype(np.float32)
    elif dtype == "f32":
        if len(raw) != dimensions * 4:
            raise ValueError("Invalid f32 vector length.")
        arr = np.frombuffer(raw, dtype="<f4").copy()
    elif dtype == "sq8":
        if len(raw) != dimensions + 8:
            raise ValueError("Invalid sq8 vector length.")
        vmin, scale = struct.unpack("<2f", raw[:8])
        q = np.frombuffer(raw[8:], dtype=np.uint8).astype(np.float32)
        arr = vmin + q * scale
    else:
        raise ValueError(f"Unsupported storage_dtype: {dtype}")
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm == 0.0:
        raise ValueError("Invalid zero or non-finite vector norm.")
    return (arr / norm).astype(np.float32, copy=False)


# ---------------------------------------------------------------------------
# Controlled credential loading & provider selection
# ---------------------------------------------------------------------------

def resolve_dashscope_api_key(*, workspace_root: Path | None = None) -> str | None:
    """Resolve DashScope key from env or project-local .local/credentials/dashscope.key."""
    if os.environ.get("COMPANY_BID_DASHSCOPE_DISABLED", "").strip() == "1":
        return None
    env_key = os.environ.get("COMPANY_BID_DASHSCOPE_API_KEY", "").strip()
    if env_key:
        return env_key
    key_file_env = os.environ.get("COMPANY_BID_DASHSCOPE_KEY_FILE", "").strip()
    candidates: list[Path] = []
    if key_file_env:
        candidates.append(Path(key_file_env))
    if workspace_root is not None:
        candidates.append(workspace_root / ".local" / "credentials" / "dashscope.key")
    for parent in (Path.cwd(), *Path(__file__).resolve().parents):
        candidates.append(parent / ".local" / "credentials" / "dashscope.key")
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            try:
                content = resolved.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except OSError:
                continue
    return None


def retrieval_provider_mode() -> str:
    """Return configured retrieval provider mode: 'dashscope', 'local', or 'hybrid'."""
    raw = os.environ.get("COMPANY_BID_EMBEDDING_PROVIDER", "local").strip().lower()
    if raw in {"dashscope", "local", "hybrid"}:
        return raw
    return "local"


def _estimate_cny(model: str, tokens: int) -> Decimal:
    rate = _PRICE_CNY_PER_1K.get(model, Decimal("0.0008"))
    return (Decimal(max(0, int(tokens))) * rate / Decimal(1000)).quantize(Decimal("0.000001"))


# ---------------------------------------------------------------------------
# Independent ledger recording (PostgreSQL or standalone SQLite)
# ---------------------------------------------------------------------------

def record_dashscope_ledger_pg(connection, rec: DashScopeUsageRecord) -> None:
    try:
        connection.execute(
            """INSERT INTO dashscope_retrieval_ledger
               (operation, model_id, provider, input_count, total_tokens, estimated_cny,
                latency_ms, degraded, status, error_code)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (rec.operation, rec.model_id, rec.provider, rec.input_count, rec.total_tokens,
             rec.estimated_cny, rec.latency_ms, rec.degraded, rec.status, rec.error_code),
        )
    except Exception:
        pass


def record_dashscope_ledger_sqlite(db_path: Path, rec: DashScopeUsageRecord) -> None:
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_path), timeout=5) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS dashscope_retrieval_ledger (
                       call_id INTEGER PRIMARY KEY AUTOINCREMENT,
                       operation TEXT NOT NULL,
                       model_id TEXT NOT NULL,
                       provider TEXT NOT NULL,
                       input_count INTEGER NOT NULL,
                       total_tokens INTEGER NOT NULL,
                       estimated_cny TEXT NOT NULL,
                       latency_ms INTEGER NOT NULL,
                       degraded INTEGER NOT NULL,
                       status TEXT NOT NULL,
                       error_code TEXT,
                       created_at TEXT NOT NULL DEFAULT (datetime('now'))
                   )"""
            )
            conn.execute(
                """INSERT INTO dashscope_retrieval_ledger
                   (operation, model_id, provider, input_count, total_tokens,
                    estimated_cny, latency_ms, degraded, status, error_code)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (rec.operation, rec.model_id, rec.provider, rec.input_count, rec.total_tokens,
                 str(rec.estimated_cny), rec.latency_ms, int(rec.degraded), rec.status, rec.error_code),
            )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# DashScope HTTP client (stdlib urllib, strict timeout, bounded retry)
# ---------------------------------------------------------------------------

class DashScopeRetrievalClient:
    """Thin, testable HTTP client for DashScope text-embedding-v4 and qwen3-rerank."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        embed_model: str = DEFAULT_EMBED_MODEL,
        dimensions: int = DEFAULT_EMBED_DIMENSIONS,
        rerank_model: str = DEFAULT_RERANK_MODEL,
        query_timeout: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
        doc_timeout: float = DEFAULT_DOC_TIMEOUT_SECONDS,
        transport=None,
        ledger_callback=None,
    ):
        self._api_key = api_key if api_key is not None else resolve_dashscope_api_key()
        self.embed_model = embed_model
        self.dimensions = int(dimensions)
        self.model_id = f"dashscope/{embed_model}@{self.dimensions}"
        self.rerank_model = rerank_model
        self.query_timeout = float(query_timeout)
        self.doc_timeout = float(doc_timeout)
        self._transport = transport
        self._ledger_callback = ledger_callback
        self.usage_records: list[DashScopeUsageRecord] = []
        self._http_client = None

    def _get_http_client(self):
        if self._http_client is None:
            try:
                import httpx

                self._http_client = httpx.Client(
                    limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
                )
            except Exception:
                self._http_client = False
        return self._http_client if self._http_client is not False else None

    def close(self) -> None:
        if self._http_client and self._http_client is not False:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _emit_ledger(self, rec: DashScopeUsageRecord) -> None:
        self.usage_records.append(rec)
        if self._ledger_callback is not None:
            try:
                self._ledger_callback(rec)
            except Exception:
                pass

    def _post_json(self, url: str, payload: dict, *, timeout: float) -> dict:
        if not self._api_key:
            raise DashScopeError("DASHSCOPE_KEY_MISSING", "DashScope API key is not configured.")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if self._transport is not None:
            return self._transport(url, payload, headers, timeout)
        client = self._get_http_client()
        if client is not None:
            import httpx

            try:
                resp = client.post(url, content=body, headers=headers, timeout=timeout)
                if resp.status_code >= 400:
                    raise DashScopeError(f"DASHSCOPE_HTTP_{resp.status_code}", f"DashScope HTTP {resp.status_code}")
                return resp.json()
            except httpx.TimeoutException as exc:
                raise DashScopeError("DASHSCOPE_TIMEOUT", "DashScope request timed out.", is_timeout=True) from exc
            except httpx.HTTPError as exc:
                raise DashScopeError("DASHSCOPE_NETWORK_ERROR", type(exc).__name__) from exc
            except ValueError as exc:
                raise DashScopeError("DASHSCOPE_INVALID_RESPONSE", type(exc).__name__) from exc
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except TimeoutError as exc:
            raise DashScopeError("DASHSCOPE_TIMEOUT", "DashScope request timed out.", is_timeout=True) from exc
        except urllib.error.HTTPError as exc:
            code = f"DASHSCOPE_HTTP_{exc.code}"
            raise DashScopeError(code, f"DashScope HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            is_to = isinstance(getattr(exc, "reason", None), TimeoutError) or "timed out" in str(exc).lower()
            raise DashScopeError("DASHSCOPE_TIMEOUT" if is_to else "DASHSCOPE_NETWORK_ERROR", str(exc), is_timeout=is_to) from exc
        except (OSError, ValueError) as exc:
            raise DashScopeError("DASHSCOPE_INVALID_RESPONSE", type(exc).__name__) from exc

    def _embed_batch(self, texts: list[str], *, operation: str, timeout: float, retries: int = 0) -> list[list[float]]:
        payload = {
            "model": self.embed_model,
            "input": texts,
            "dimensions": self.dimensions,
            "encoding_format": "float",
        }
        last_exc: DashScopeError | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                resp = self._post_json(DASHSCOPE_EMBED_ENDPOINT, payload, timeout=timeout)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                data = resp.get("data")
                if not isinstance(data, list) or len(data) != len(texts):
                    raise DashScopeError("DASHSCOPE_EMBED_SHAPE", "Unexpected embedding count.")
                ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
                vecs: list[list[float]] = []
                for item in ordered:
                    arr = np.asarray(item["embedding"], dtype=np.float32)
                    if arr.shape != (self.dimensions,):
                        raise DashScopeError("DASHSCOPE_EMBED_DIM", f"Expected {self.dimensions}d, got {arr.shape}")
                    norm = float(np.linalg.norm(arr))
                    if not np.isfinite(norm) or norm == 0.0:
                        raise DashScopeError("DASHSCOPE_EMBED_NORM", "Zero/non-finite embedding.")
                    vecs.append((arr / norm).tolist())
                tokens = int((resp.get("usage") or {}).get("total_tokens") or 0)
                self._emit_ledger(DashScopeUsageRecord(
                    operation=operation,
                    model_id=self.embed_model,
                    provider="dashscope",
                    input_count=len(texts),
                    total_tokens=tokens,
                    estimated_cny=_estimate_cny(self.embed_model, tokens),
                    latency_ms=latency_ms,
                    degraded=False,
                    status="ok",
                ))
                return vecs
            except DashScopeError as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                last_exc = exc
                self._emit_ledger(DashScopeUsageRecord(
                    operation=operation,
                    model_id=self.embed_model,
                    provider="dashscope",
                    input_count=len(texts),
                    total_tokens=0,
                    estimated_cny=Decimal("0"),
                    latency_ms=latency_ms,
                    degraded=True,
                    status="timeout" if exc.is_timeout else "error",
                    error_code=exc.code,
                ))
                if attempt < retries and not exc.code.startswith("DASHSCOPE_HTTP_4"):
                    time.sleep(0.25)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def encode_documents(self, texts: Sequence[str], *, retries: int = 1) -> list[list[float]]:
        cleaned = [str(t or "").strip()[:8000] or "空" for t in texts]
        if not cleaned:
            return []
        out: list[list[float]] = []
        for start in range(0, len(cleaned), DASHSCOPE_MAX_BATCH_SIZE):
            chunk = cleaned[start:start + DASHSCOPE_MAX_BATCH_SIZE]
            out.extend(self._embed_batch(chunk, operation="embedding_doc", timeout=self.doc_timeout, retries=retries))
        return out

    def embed_query(self, text: str) -> list[float]:
        cleaned = str(text or "").strip()[:2000] or "查询"
        return self._embed_batch([cleaned], operation="embedding_query", timeout=self.query_timeout, retries=0)[0]

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
        timeout: float | None = None,
        retries: int = 0,
    ) -> list[RerankHit]:
        docs = [str(d or "").strip()[:2000] or "无摘要" for d in documents]
        if not docs:
            return []
        q = str(query or "").strip()[:1000]
        if not q:
            return [RerankHit(i, 1.0) for i in range(len(docs))]
        payload = {
            "model": self.rerank_model,
            "input": {"query": q, "documents": docs},
            "parameters": {
                "top_n": min(len(docs), int(top_n)) if top_n else len(docs),
                "return_documents": False,
            },
        }
        to = self.query_timeout if timeout is None else float(timeout)
        last_exc: DashScopeError | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                resp = self._post_json(DASHSCOPE_RERANK_ENDPOINT, payload, timeout=to)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                results = (resp.get("output") or {}).get("results")
                if not isinstance(results, list):
                    raise DashScopeError("DASHSCOPE_RERANK_SHAPE", "Missing output.results in rerank response.")
                hits = [
                    RerankHit(index=int(r["index"]), relevance_score=float(r["relevance_score"]))
                    for r in results
                    if 0 <= int(r["index"]) < len(docs)
                ]
                hits.sort(key=lambda h: (-h.relevance_score, h.index))
                tokens = int((resp.get("usage") or {}).get("total_tokens") or 0)
                self._emit_ledger(DashScopeUsageRecord(
                    operation="rerank",
                    model_id=self.rerank_model,
                    provider="dashscope",
                    input_count=len(docs),
                    total_tokens=tokens,
                    estimated_cny=_estimate_cny(self.rerank_model, tokens),
                    latency_ms=latency_ms,
                    degraded=False,
                    status="ok",
                ))
                return hits
            except DashScopeError as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                last_exc = exc
                self._emit_ledger(DashScopeUsageRecord(
                    operation="rerank",
                    model_id=self.rerank_model,
                    provider="dashscope",
                    input_count=len(docs),
                    total_tokens=0,
                    estimated_cny=Decimal("0"),
                    latency_ms=latency_ms,
                    degraded=True,
                    status="timeout" if exc.is_timeout else "error",
                    error_code=exc.code,
                ))
                if attempt < retries and not exc.code.startswith("DASHSCOPE_HTTP_4"):
                    time.sleep(0.2)
                    continue
                raise
        assert last_exc is not None
        raise last_exc
