"""Authenticated N6-only reissue of a frozen predecessor run.

An old successful run cannot be re-rendered by the current code through the
ordinary fork: the prefix node versions and configuration dependencies belong to
the code that produced them, and the current renderer also consumes new frozen
inputs (for example a field-review receipt).  Relaxing that check inside the
Executor would let any run reuse any checkpoint.

This module keeps the guard.  A *release package* is a controlled input created
from the parent by a read-only command.  It records the exact parent identity
(state bytes, configuration digest, per-node producer version, configuration
dependencies, checkpoint file hashes and output content digests, reused units)
and the code fingerprints seen when it was built.  Admission re-reads all of
those facts from the parent, re-hashes the checkpoint bytes, and requires the
current manifest to equal the one recorded at build time.  Only then may the
prefix producer identities be carried into a child that re-runs N6 alone.

Nothing here rewrites a parent, substitutes source files, edits a frozen
configuration, or hand-writes a publication receipt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .storage import LocalStore, digest

RELEASE_REISSUE_VERSION = "release-reissue-v1"
RENDER_NODE = "N6"


class ReleaseReissueError(RuntimeError):
    code = "RELEASE_REISSUE_REJECTED"

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(code + ((": " + detail) if detail else ""))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def code_fingerprint(root: Path | None = None) -> dict:
    """Commit and dirty flag of this checkout, or an explicit unknown state."""
    root = root or repository_root()
    record = {"commit": None, "dirty": None, "source": "git_unavailable"}
    try:
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=20, check=False)
        if head.returncode != 0:
            return record
        record.update(commit=head.stdout.strip(), source="git_HEAD")
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"],
                                capture_output=True, text=True, timeout=30, check=False)
        if status.returncode == 0:
            record["dirty"] = bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None, "source": "git_unavailable"}
    if record["commit"] and not re.fullmatch(r"[0-9a-f]{7,40}", record["commit"]):
        record["commit"] = None
    return record


def _payload(package: dict) -> dict:
    return {key: value for key, value in package.items() if key != "package_sha256"}


def package_digest(package: dict) -> str:
    return digest(_payload(package))


def _unit_counts(node: dict) -> dict:
    counts = {"succeeded": 0, "failed": 0, "other": 0}
    for unit in (node.get("units") or {}).values():
        status = unit.get("status")
        counts[status if status in ("succeeded", "failed") else "other"] += 1
    return counts


def _node_identity(node: dict, config_keys) -> dict:
    reference = node.get("output_ref") or {}
    return {"key": node["key"], "status": node["status"], "version": node["version"],
            "config_keys": config_keys,
            "output_hash": node.get("output_hash"),
            "output_sha256": reference.get("sha256"), "artifact_id": reference.get("artifact_id"),
            "units": _unit_counts(node)}


def _state_identity(store, run_id: str) -> tuple[dict, str, str | None]:
    """The parent state, its canonical digest, and its file hash when it has one.

    The local CLI stores a run's state as ``runs/<id>/state.json``; the platform
    keeps an immutable state snapshot and resolves it through the database.
    The canonical digest covers the same facts in both layouts, and the file
    hash is additionally pinned wherever the file exists.
    """
    state = store.read_state(run_id)
    canonical = digest(state)
    path = store.run_dir(run_id) / "state.json"
    file_hash = _sha256(path.read_bytes()) if path.is_file() else None
    return state, canonical, file_hash


def build_package(store: LocalStore, parent_run_id: str, manifest: list[dict], *, root: Path | None = None) -> dict:
    """Record everything a later admission must re-verify.  Read-only."""
    state, state_digest, state_file = _state_identity(store, parent_run_id)
    nodes = state["nodes"]
    if len(nodes) != len(manifest):
        raise ReleaseReissueError("RELEASE_PACKAGE_NODE_COUNT_MISMATCH")
    if state.get("status") != "succeeded" or state.get("cursor") != len(nodes):
        raise ReleaseReissueError("RELEASE_PARENT_NOT_COMPLETE")
    prefix = []
    for index, node in enumerate(nodes[:-1]):
        entry = _node_identity(node, state["node_manifest"][index].get("config_keys"))
        if node["status"] != "succeeded":
            raise ReleaseReissueError("RELEASE_PARENT_PREFIX_INCOMPLETE", node["key"])
        prefix.append(entry)
    render = nodes[-1]
    n5 = nodes[-2]
    n5_path = store.resolve(n5["output_ref"]["path"])
    n5_bytes = n5_path.read_bytes()
    plan_unit = (nodes[2].get("units") or {}).get("plan-assemble") or {}
    package_document = None
    try:
        checkpoint = json.loads(n5_bytes)
        package_document = checkpoint["data"]["package"]
    except (ValueError, KeyError, TypeError):
        package_document = None
    code = code_fingerprint(root)
    package = {
        "schema_version": RELEASE_REISSUE_VERSION,
        "kind": "n6_reissue",
        "created_at": _utc_now(),
        "code": code,
        "parent": {"run_id": parent_run_id, "state_sha256": state_digest,
                   "state_file_sha256": state_file,
                   "config_hash": state["config_hash"],
                   "execution_config_sha256": digest(state["execution_config"]),
                   "initial_input_hash": state["initial_input_hash"],
                   "status": state["status"], "cursor": state["cursor"],
                   "node_count": len(nodes), "artifact_scope": state.get("artifact_scope", "standard")},
        "prefix": prefix,
        "n5": {"output_hash": n5["output_hash"], "checkpoint_sha256": n5["output_ref"]["sha256"],
               "artifact_id": n5["output_ref"]["artifact_id"], "size_bytes": n5["output_ref"]["size_bytes"]},
        "planning_unit": {"unit_id": "plan-assemble", "status": plan_unit.get("status"),
                          "output_hash": plan_unit.get("output_hash"),
                          "artifact_id": (plan_unit.get("output_ref") or {}).get("artifact_id")},
        "render": {"node": RENDER_NODE, "historical_version": render["version"],
                   "current_version": manifest[-1]["version"],
                   "historical_config_keys": state["node_manifest"][-1].get("config_keys"),
                   "current_config_keys": manifest[-1].get("config_keys")},
        "current_manifest": _manifest_public(manifest),
        "interface": {"document_package_valid": package_document is not None,
                      "package_schema_version": (package_document or {}).get("schema_version"),
                      "requirement_count": len((package_document or {}).get("requirements") or ()),
                      "section_count": len((package_document or {}).get("sections") or ()),
                      "attachment_count": len((package_document or {}).get("attachments") or ()),
                      "issue_count": len((package_document or {}).get("issues") or ())},
        "external_calls": 0,
        "reuse_basis": ("prefix checkpoints stay byte-identical to the parent; only the renderer runs again "
                        "with the current code and the frozen configuration"),
    }
    package["package_sha256"] = package_digest(package)
    return package


def _manifest_public(manifest: list[dict]) -> list[dict]:
    return [{"key": node["key"], "version": node["version"],
             "config_keys": node.get("config_keys")} for node in manifest]


def verify_package(store: LocalStore, package: dict, manifest: list[dict]) -> dict:
    """Re-read every recorded fact from the live parent and from this code."""
    if not isinstance(package, dict) or package.get("schema_version") != RELEASE_REISSUE_VERSION:
        raise ReleaseReissueError("RELEASE_PACKAGE_SCHEMA")
    if package.get("kind") != "n6_reissue":
        raise ReleaseReissueError("RELEASE_PACKAGE_KIND")
    if package.get("package_sha256") != package_digest(package):
        raise ReleaseReissueError("RELEASE_PACKAGE_DIGEST_MISMATCH")
    parent = package.get("parent") or {}
    parent_run = parent.get("run_id")
    if not isinstance(parent_run, str) or not re.fullmatch(r"[0-9a-f]{32}", parent_run):
        raise ReleaseReissueError("RELEASE_PACKAGE_PARENT_INVALID")
    state_path = store.run_dir(parent_run) / "state.json"
    try:
        state = store.read_state(parent_run)
    except Exception as error:  # noqa: BLE001 - any unresolved parent rejects the package
        raise ReleaseReissueError("RELEASE_PARENT_MISSING") from error
    if digest(state) != parent.get("state_sha256"):
        raise ReleaseReissueError("RELEASE_PARENT_STATE_CHANGED")
    recorded_file = parent.get("state_file_sha256")
    if recorded_file is not None and state_path.is_file():
        raw = state_path.read_bytes()
        if _sha256(raw) != recorded_file:
            # The platform keeps the same run as a content-addressed snapshot, so
            # ``runs/<id>/state.json`` may hold a different serialization of the
            # same state.  Only the canonical state has to match in that case.
            try:
                same = digest(json.loads(raw)) == parent.get("state_sha256")
            except ValueError:
                same = False
            if not same:
                raise ReleaseReissueError("RELEASE_PARENT_STATE_CHANGED")
    if state.get("status") != "succeeded" or state.get("cursor") != len(state["nodes"]):
        raise ReleaseReissueError("RELEASE_PARENT_NOT_COMPLETE")
    if digest(state["execution_config"]) != parent.get("execution_config_sha256"):
        raise ReleaseReissueError("RELEASE_PARENT_CONFIG_CHANGED")
    if state["config_hash"] != parent.get("config_hash"):
        raise ReleaseReissueError("RELEASE_PARENT_CONFIG_CHANGED")
    if state["initial_input_hash"] != parent.get("initial_input_hash"):
        raise ReleaseReissueError("RELEASE_PARENT_INPUT_CHANGED")
    if len(state["nodes"]) != parent.get("node_count") or len(state["nodes"]) != len(manifest):
        raise ReleaseReissueError("RELEASE_PACKAGE_NODE_COUNT_MISMATCH")
    recorded = package.get("prefix") or []
    if len(recorded) != len(manifest) - 1:
        raise ReleaseReissueError("RELEASE_PACKAGE_NODE_COUNT_MISMATCH")
    for index, entry in enumerate(recorded):
        node = state["nodes"][index]
        current = state["node_manifest"][index]
        if node["key"] != entry["key"] or manifest[index]["key"] != entry["key"]:
            raise ReleaseReissueError("RELEASE_PACKAGE_NODE_ORDER", entry["key"])
        if node["status"] != "succeeded" or node.get("output_hash") != entry["output_hash"]:
            raise ReleaseReissueError("RELEASE_PARENT_PREFIX_OUTPUT_CHANGED", entry["key"])
        if (node.get("output_ref") or {}).get("sha256") != entry["output_sha256"]:
            raise ReleaseReissueError("RELEASE_PARENT_PREFIX_FILE_CHANGED", entry["key"])
        if current.get("version") != entry["version"] or current.get("config_keys") != entry["config_keys"]:
            raise ReleaseReissueError("RELEASE_PACKAGE_PARENT_MANIFEST_MISMATCH", entry["key"])
        try:
            store.read_bytes(node["output_ref"])  # size and hash of the checkpoint file
        except Exception as error:  # noqa: BLE001 - any integrity failure rejects the package
            raise ReleaseReissueError("RELEASE_PARENT_PREFIX_FILE_CHANGED", entry["key"]) from error
    n5 = state["nodes"][-2]
    n5_recorded = package.get("n5") or {}
    try:
        n5_bytes = store.read_bytes(n5["output_ref"])
    except Exception as error:  # noqa: BLE001 - any integrity failure rejects the package
        raise ReleaseReissueError("RELEASE_N5_FILE_CHANGED") from error
    if _sha256(n5_bytes) != n5_recorded.get("checkpoint_sha256"):
        raise ReleaseReissueError("RELEASE_N5_FILE_CHANGED")
    if n5["output_hash"] != n5_recorded.get("output_hash"):
        raise ReleaseReissueError("RELEASE_N5_OUTPUT_CHANGED")
    if package.get("current_manifest") != _manifest_public(manifest):
        # Only the executed renderer is bound to this code.  A different prefix
        # entry point (for example the platform's embedded-intake N0) may have a
        # different natural manifest without changing the reused checkpoints.
        recorded_manifest = package.get("current_manifest") or []
        if [node.get("key") for node in recorded_manifest] != [
                node.get("key") for node in _manifest_public(manifest)]:
            raise ReleaseReissueError("RELEASE_PACKAGE_NODE_ORDER")
    render = package.get("render") or {}
    if render.get("node") != RENDER_NODE or state["nodes"][-1]["key"] != RENDER_NODE:
        raise ReleaseReissueError("RELEASE_PACKAGE_RENDER_NODE")
    if render.get("current_version") != manifest[-1]["version"]:
        raise ReleaseReissueError("RELEASE_PACKAGE_CODE_CHANGED")
    if render.get("current_config_keys") != manifest[-1].get("config_keys"):
        raise ReleaseReissueError("RELEASE_RENDER_CONFIG_DEPENDENCIES_CHANGED")
    try:
        checkpoint = json.loads(n5_bytes)
        document_package = checkpoint["data"]["package"]
    except (ValueError, KeyError, TypeError) as error:
        raise ReleaseReissueError("RELEASE_N5_PACKAGE_UNREADABLE") from error
    from .models import DocumentPackage
    try:
        DocumentPackage.model_validate(document_package)
    except Exception as error:  # noqa: BLE001 - the model raises its own error types
        raise ReleaseReissueError("RELEASE_N5_PACKAGE_INCOMPATIBLE", type(error).__name__) from error
    if not document_package.get("requirements") or not document_package.get("sections"):
        raise ReleaseReissueError("RELEASE_N5_PACKAGE_EMPTY")
    declared = package.get("interface") or {}
    if (declared.get("requirement_count") != len(document_package["requirements"]) or
            declared.get("section_count") != len(document_package["sections"])):
        raise ReleaseReissueError("RELEASE_PACKAGE_INTERFACE_CHANGED")
    if package.get("external_calls") != 0:
        raise ReleaseReissueError("RELEASE_PACKAGE_EXTERNAL_CALLS")
    return {"parent_run": parent_run, "parent_state_sha256": parent["state_sha256"],
            "inherited_prefix": [{"key": entry["key"], "version": entry["version"],
                                  "config_keys": entry.get("config_keys")} for entry in recorded],
            "n5_sha256": n5_recorded["checkpoint_sha256"], "n5_output_hash": n5_recorded["output_hash"],
            "render_version": manifest[-1]["version"], "package_sha256": package["package_sha256"]}


def verify_single_factor(package: dict, manifest: list[dict], *, parent_run: str | None = None,
                         n5_sha256: str | None = None) -> None:
    """Reject a package whose certified parent or N5 file hash was altered alone."""
    if parent_run is not None and (package.get("parent") or {}).get("run_id") != parent_run:
        raise ReleaseReissueError("RELEASE_PACKAGE_PARENT_MISMATCH")
    if n5_sha256 is not None and (package.get("n5") or {}).get("checkpoint_sha256") != n5_sha256:
        raise ReleaseReissueError("RELEASE_PACKAGE_N5_MISMATCH")


def record_for_child(verified: dict, *, field_review_sha256: str | None = None) -> dict:
    """The child's frozen receipt of the admitted compatibility decision."""
    return {"schema_version": RELEASE_REISSUE_VERSION, "kind": "n6_reissue",
            "package_sha256": verified["package_sha256"], "parent_run": verified["parent_run"],
            "parent_state_sha256": verified["parent_state_sha256"],
            "n5_sha256": verified["n5_sha256"], "n5_output_hash": verified["n5_output_hash"],
            "inherited_prefix": verified["inherited_prefix"], "render_version": verified["render_version"],
            "field_review_receipts": [field_review_sha256] if field_review_sha256 else [],
            "external_calls_authorized": 0, "admitted_at": _utc_now()}


def inherited_prefix_from_state(state: dict) -> list[dict] | None:
    """The prefix identities a release-reissue child must be rebuilt with."""
    record = state.get("release_reissue")
    if state.get("fork_reason") != "release_reissue" or not isinstance(record, dict):
        return None
    prefix = record.get("inherited_prefix")
    if not isinstance(prefix, list) or not prefix:
        return None
    return prefix


def external_call_events(run_dir: Path) -> list[str]:
    """Event names that represent an outbound model or OCR request."""
    path = Path(run_dir) / "events.jsonl"
    if not path.is_file():
        return []
    names = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line).get("event")
        except (ValueError, AttributeError):
            continue
        if isinstance(event, str) and event.split(".")[0] in {"provider", "ocr", "model", "call"}:
            names.append(event)
    return names


def load_package(path: Path) -> dict:
    raw = Path(path).read_bytes()
    if len(raw) > 1024 * 1024:
        raise ReleaseReissueError("RELEASE_PACKAGE_TOO_LARGE")
    try:
        package = json.loads(raw)
    except ValueError as error:
        raise ReleaseReissueError("RELEASE_PACKAGE_JSON") from error
    return package


def environment_default() -> dict | None:
    """Platform hook: a controlled package file named by the environment."""
    path = os.environ.get("COMPANY_BID_PLATFORM_RELEASE_PACKAGE")
    if not path:
        return None
    return load_package(Path(path))


