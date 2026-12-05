"""Offline BGE inference and the archive vector storage contract."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from hashlib import file_digest, sha256
import logging
import os
from pathlib import Path
from threading import Lock
from typing import Protocol


_LOGGER = logging.getLogger(__name__)
_MODEL_NAME = "bge-small-zh-v1.5"
_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_MODEL_CONTRACT = b"bge-cls-l2-query-prefix-512-v1"
EMBEDDING_ENV = ("COMPANY_BID_EMBEDDING_MODEL_DIR", "COMPANY_BID_EMBEDDING_DISABLED")


class EmbeddingBackend(Protocol):
    model_id: str
    dimensions: int

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class VectorStoreAdapter(Protocol):
    def fingerprints(self, model_id: str) -> dict[str, str]: ...

    def read(self, model_id: str, group_ids: Iterable[str]) -> dict[str, tuple[str, int, bytes]]: ...

    def upsert(self, model_id: str, rows: Mapping[str, tuple[str, int, bytes]]) -> None: ...

    def remove_inactive(self, active_group_ids: Iterable[str]) -> int: ...


class OnnxBgeEmbedder:
    """One CPU session per model directory. Load only the local ONNX and tokenizer files."""

    dimensions = 512

    def __init__(self, directory: Path):
        # Disable the tokenizer's global thread pool for short interactive queries.
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        path = directory / "model.onnx"
        if not path.is_file():
            path = directory / "onnx" / "model.onnx"
        tokenizer_path = directory / "tokenizer.json"
        if not path.is_file() or not tokenizer_path.is_file():
            raise FileNotFoundError("The local ONNX model or tokenizer is missing.")
        with path.open("rb") as model, tokenizer_path.open("rb") as tokenizer:
            fingerprint = sha256(_MODEL_CONTRACT + _QUERY_PREFIX.encode() + file_digest(model, "sha256").digest()
                                 + file_digest(tokenizer, "sha256").digest())
        self.model_id = f"BAAI/{_MODEL_NAME}@{fingerprint.hexdigest()}"
        self._numpy = np
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer.enable_truncation(max_length=512)
        self._tokenizer.enable_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.enable_cpu_mem_arena = False
        self._session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        self._input_fields = {"input_ids": "ids", "attention_mask": "attention_mask", "token_type_ids": "type_ids"}
        self._inputs = [node.name for node in self._session.get_inputs()]
        self._output = next((node.name for node in self._session.get_outputs() if len(node.shape) == 3
                             and node.shape[-1] == self.dimensions), None)
        if not self._output or not set(self._inputs) <= self._input_fields.keys():
            raise ValueError("The ONNX graph does not match BGE's token embedding contract.")

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        np = self._numpy
        vectors = []
        for start in range(0, len(texts), 16):
            batch = self._tokenizer.encode_batch(list(texts[start:start + 16]))
            inputs = {name: np.asarray([getattr(row, self._input_fields[name]) for row in batch], dtype=np.int64)
                      for name in self._inputs}
            # BGE uses the first token's last hidden state (CLS), followed by L2 normalization.
            embeddings = self._session.run([self._output], inputs)[0][:, 0, :]
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
            if not np.isfinite(norms).all() or (norms == 0).any():
                raise ValueError("Invalid BGE output norm.")
            vectors.extend((embeddings / norms).tolist())
        return vectors

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._encode(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._encode([_QUERY_PREFIX + text])[0]


_LOAD_LOCK = Lock()


@lru_cache(maxsize=4)
def _local_backend(directory: Path, file_version: tuple) -> EmbeddingBackend | None:
    try:
        return OnnxBgeEmbedder(directory)
    except Exception as exc:
        # Some native ONNX errors do not subclass RuntimeError. Do not log paths or archive input.
        _LOGGER.warning("Archive embedding unavailable (%s); using BM25.", type(exc).__name__)
        return None


@lru_cache(maxsize=4)
def _unavailable(reason: str) -> None:
    _LOGGER.info("Archive embedding %s; using BM25.", reason)


def get_embedding_backend() -> EmbeddingBackend | None:
    if os.environ.get("COMPANY_BID_EMBEDDING_DISABLED") == "1":
        return _unavailable("disabled")
    configured = os.environ.get("COMPANY_BID_EMBEDDING_MODEL_DIR")
    relative = Path(".local/models") / _MODEL_NAME
    candidates = [Path(configured)] if configured else [parent / relative for parent in (Path.cwd(), *Path(__file__).parents)]
    for candidate in candidates:
        directory = candidate.resolve()
        weight = directory / "model.onnx"
        if not weight.is_file():
            weight = directory / "onnx" / "model.onnx"
        try:
            stats = [path.stat() for path in (weight, directory / "tokenizer.json")]
        except OSError:
            continue
        file_version = tuple((stat.st_mtime_ns, stat.st_size) for stat in stats)
        with _LOAD_LOCK:
            return _local_backend(directory, file_version)
    return _unavailable("model missing")


def decode_frozen_vectors(payload, source_hashes):
    """Validate the envelope and every ordered source identity before using stored float32 vectors."""
    model_id, dimensions = payload["model_id"], payload["dimensions"]
    if (payload["schema_version"] != 1 or not isinstance(model_id, str) or not model_id
            or type(dimensions) is not int or not 64 <= dimensions <= 4096):
        raise ValueError("Invalid frozen archive embedding header.")
    vectors = {}
    for gid, row in payload["vectors"].items():
        if gid not in source_hashes or row["source_sha256"] != source_hashes[gid]:
            raise ValueError("Frozen archive embedding source mismatch.")
        vector = b64decode(row["vector_f32"], validate=True)
        if len(vector) != dimensions * 4:
            raise ValueError("Invalid frozen archive embedding length.")
        vectors[gid] = vector
    return model_id, dimensions, vectors
