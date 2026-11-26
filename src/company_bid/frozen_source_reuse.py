"""Read a locally certified N1/N2 pair through the current automatic executor.

The operator pins the reference in the controlled execution configuration.
Project inputs and provider responses cannot select or issue a certificate.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .provider import ProviderFailure
from .storage import digest, json_bytes


CONFIG_KEY = "certified_source_reuse"
SCHEMA_VERSION = "certified-source-reuse-v1"
_CERTIFICATE_DIR = "certified-source-reuse"


def _require(condition, code="FROZEN_SOURCE_REUSE_INVALID"):
    if not condition:
        raise ProviderFailure(code)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _hex(value, length) -> bool:
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{" + str(length) + "}", value) is not None


def validate_reuse_config(config):
    """Validate the opt-in's shape before N0 creates any run artifacts."""
    reference = config.get(CONFIG_KEY)
    if reference is None and CONFIG_KEY not in config:
        return None
    _require(config.get("pipeline") == "automatic" and config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN
             and not config.get("diagnostic_replay"), "FROZEN_SOURCE_REUSE_PURPOSE_INVALID")
    _require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "size_bytes"}
             and _hex(reference.get("sha256"), 64) and type(reference.get("size_bytes")) is int
             and reference["size_bytes"] > 0
             and reference["path"] == f"{_CERTIFICATE_DIR}/{reference['sha256']}.json")
    return reference


def _read_origin(store, run_id, state_sha):
    _require(_hex(run_id, 32) and _hex(state_sha, 64))
    raw = (store.run_dir(run_id) / "state.json").read_bytes()
    _require(_sha(raw) == state_sha, "FROZEN_SOURCE_REUSE_ORIGIN_CHANGED")
    state = json.loads(raw)
    _require(state.get("run_id") == run_id and state.get("schema_version") == "m1.local.v1"
             and state.get("status") in {"paused_debug", "succeeded"}
             and digest(state["execution_config"]) == state.get("config_hash")
             and state.get("capture_policy") is True and state["observability"].get("trace_status") == "captured"
             and state["observability"].get("capture_status") == "captured",
             "FROZEN_SOURCE_REUSE_ORIGIN_INVALID")
    return state


def _read_checkpoint(store, state, node_key):
    records = [record for record in state["nodes"] if record["key"] == node_key]
    _require(len(records) == 1 and records[0].get("status") == "succeeded", "FROZEN_SOURCE_REUSE_ORIGIN_INVALID")
    node = records[0]
    reference = node["output_ref"]
    item = store.read_json(reference)
    owner = item.get("run_id")
    _require(_hex(owner, 32) and reference["path"].startswith(f"runs/{owner}/artifacts/")
             and (owner == state["run_id"] or (node.get("reused_from_run_id") and
                  node.get("reused_from_artifact_id") == reference.get("artifact_id")))
             and item.get("schema_version") == "m1.checkpoint.v1" and item.get("node_key") == node_key
             and item.get("unit_id") is None and item.get("producer_version") == node["version"]
             and item.get("input_hash") == node["input_hash"]
             and digest(item["data"]) == item.get("output_hash") == node["output_hash"],
             "FROZEN_SOURCE_REUSE_CHECKPOINT_INVALID")
    return node, item["data"]


def _read_pair(store, origin_id, origin_sha):
    origin = _read_origin(store, origin_id, origin_sha)
    n1, reading = _read_checkpoint(store, origin, "N1")
    n2, extraction = _read_checkpoint(store, origin, "N2")
    _require(n1["output_hash"] == n2["input_hash"] and extraction.get("parsed") == reading["parsed"]
             and extraction.get("manifest") == reading["manifest"], "FROZEN_SOURCE_REUSE_PAIR_MISMATCH")
    extracted = extraction["extracted"]
    _require(extracted.get("parsed_hash") == digest(reading["parsed"])
             and reading["parsed"].get("coverage", {}).get("required_complete") is True,
             "FROZEN_SOURCE_REUSE_PAIR_MISMATCH")
    store.validate_embedded_artifacts(reading)
    return reading, extracted


def _reading_source_scope(manifest):
    by_id = {source["source_id"]: source for source in manifest["sources"]}
    roles = manifest["source_roles"]
    _require(len(by_id) == len(manifest["sources"]) and set(by_id) == set(roles), "FROZEN_SOURCE_REUSE_SCOPE_MISMATCH")
    return {identity: (row["sha256"], row["kind"], roles[identity])
            for identity, row in by_id.items() if roles[identity] != "provenance_only"}


def issue_reuse_certificate(store, origin_id, origin_sha, verified, source_evidence) -> dict:
    """Persist an immutable operator-side output of the documented offline certification."""
    reading, extracted = _read_pair(store, origin_id, origin_sha)
    _require(verified.input_sha256 == digest([reading["parsed"], extracted, reading["manifest"]])
             and verified.document_map is None and bool(source_evidence)
             and len(source_evidence) == len(extracted["window_results"])
             and all(row["window_id"] == result["window_id"]
                     for row, result in zip(source_evidence, extracted["window_results"], strict=True)),
             "FROZEN_SOURCE_REUSE_CERTIFICATION_MISMATCH")
    projection = asdict(verified)
    projection["reviewed_row_hashes"] = sorted(verified.reviewed_row_hashes)
    data = {"schema_version": SCHEMA_VERSION, "origin_run_id": origin_id, "origin_state_sha256": origin_sha,
            "verified": projection, "source_evidence_sha256": digest(source_evidence)}
    content = json_bytes(data)
    sha = _sha(content)
    reference = {"path": f"{_CERTIFICATE_DIR}/{sha}.json", "sha256": sha, "size_bytes": len(content)}
    target = store.resolve(reference["path"])
    _require(target.parent == store.root / _CERTIFICATE_DIR)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".certificate-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            store.read_bytes(reference)
    finally:
        if temporary is not None:
            temporary.unlink()
    return reference


@dataclass(frozen=True)
class _CertifiedSources:
    reading: dict
    extracted: dict
    verified: dict
    evidence: dict


def _load(ctx, value) -> _CertifiedSources:
    reference = validate_reuse_config(ctx.execution_config)
    _require(reference is not None)
    store = ctx.executor.store
    certificate = store.read_json(reference)
    _require(isinstance(certificate, dict)
             and set(certificate) == {"schema_version", "origin_run_id", "origin_state_sha256",
                                      "verified", "source_evidence_sha256"}
             and certificate["schema_version"] == SCHEMA_VERSION
             and _hex(certificate["source_evidence_sha256"], 64),
             "FROZEN_SOURCE_REUSE_CERTIFICATION_MISMATCH")
    origin_id = certificate["origin_run_id"]
    _require(origin_id != ctx.run_id, "FROZEN_SOURCE_REUSE_ORIGIN_INVALID")
    reading, extracted = _read_pair(store, origin_id, certificate["origin_state_sha256"])
    manifest = value["manifest"]
    active_scope = _reading_source_scope(manifest)
    _require(_reading_source_scope(reading["manifest"]) == active_scope,
             "FROZEN_SOURCE_REUSE_SCOPE_MISMATCH")
    # N0 independently froze these originals for this run. Reusing the parsed
    # pages cannot bypass that byte check or admit a tender outside their scope.
    by_path = {store.resolve(artifact["path"]): artifact for artifact in value["source_artifacts"]}
    for source in manifest["sources"]:
        if source["source_id"] in active_scope:
            artifact = by_path.get(Path(source["path"]).resolve())
            _require(artifact and artifact.get("sha256") == source["sha256"],
                     "FROZEN_SOURCE_REUSE_UNFROZEN_SOURCE")
            store.read_bytes(artifact)
    verified = certificate["verified"]
    _require(verified.get("input_sha256") == digest([reading["parsed"], extracted, reading["manifest"]])
             and verified.get("requirements") == extracted["requirements"]
             and verified.get("window_results") == extracted["window_results"]
             and verified.get("document_map") is None,
             "FROZEN_SOURCE_REUSE_CERTIFICATION_MISMATCH")
    return _CertifiedSources(reading, extracted, verified, {
        "schema_version": SCHEMA_VERSION, "origin_run_id": origin_id,
        "origin_state_sha256": certificate["origin_state_sha256"],
        "source_evidence_sha256": certificate["source_evidence_sha256"],
        "certificate_sha256": reference["sha256"], "read_sha256": digest(reading["parsed"]),
        "extract_sha256": digest(extracted), "verified_window_count": len(extracted["window_results"]),
        "semantic_review": "requires_source_review",
    })


def reuse_frozen_reading(ctx, value):
    """Keep the new N0 material manifest and import only certified N1 reading."""
    inherited = _load(ctx, value)
    ctx.capture("certified-source-reuse-reading", inherited.evidence)
    return {**value, "parsed": inherited.reading["parsed"], CONFIG_KEY: inherited.evidence}


def _check_inherited(value, inherited):
    _require(value.get(CONFIG_KEY) == inherited.evidence and value.get("parsed") == inherited.reading["parsed"],
             "FROZEN_SOURCE_REUSE_PAIR_MISMATCH")


def reuse_frozen_extraction(ctx, value, *, document_map_call=None):
    """Build the current document map and preserve every historical N2 result."""
    from .document_map import build_document_map
    from .pdf_running_chrome import source_safe_skips

    inherited = _load(ctx, value)
    _check_inherited(value, inherited)
    readable_review = ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN
    skips = source_safe_skips(inherited.verified["blocks"], inherited.verified["documents"],
                              readable_source_review=readable_review)
    document_map = build_document_map(ctx, value["parsed"], footer_block_ids=skips, call_json=document_map_call)
    ctx.capture("certified-source-reuse-extraction", {**inherited.evidence, "document_map_sha256": digest(document_map)})
    return {**value, "extracted": inherited.extracted, "certified_document_map": document_map}


def restore_frozen_extraction(ctx, value):
    """Rebind a certified proof projection to the checked active N0 manifest."""
    from .planning import _FrozenExtraction

    inherited = _load(ctx, value)
    _check_inherited(value, inherited)
    _require(value.get("extracted") == inherited.extracted and isinstance(value.get("certified_document_map"), dict),
             "FROZEN_SOURCE_REUSE_PAIR_MISMATCH")
    data = inherited.verified
    projection = _FrozenExtraction(**{**data, "reviewed_row_hashes": set(data["reviewed_row_hashes"])})
    return replace(projection, input_sha256=digest([value["parsed"], value["extracted"], value["manifest"]]),
                   document_map=value["certified_document_map"])
