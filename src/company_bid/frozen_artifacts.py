"""Bind paths in a sealed N0 inventory to immutable run-relative artifacts."""
from pathlib import PurePosixPath, PureWindowsPath
import re


class FrozenArtifactBindingError(ValueError):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__("Inconsistent frozen source evidence.")


def _require(condition, evidence):
    if not condition:
        raise FrozenArtifactBindingError(evidence)


def checkpoint_owner(record, state):
    ref = record["output_ref"]
    owner = ref["path"].split("/")[1]
    inherited = record.get("reused_from_run_id")
    _require(re.fullmatch(r"[0-9a-f]{32}", owner)
             and (owner == state["run_id"] if inherited is None else
                  inherited == state["parent_run_id"] and record["reused_from_artifact_id"] == ref["artifact_id"]),
             "source_checkpoint_owner")
    return owner


def frozen_sources(manifest):
    sources = {source["source_id"]: source for source in manifest["sources"]}
    _require(len(sources) == len(manifest["sources"]) and sources.keys() == manifest["source_roles"].keys(),
             "source_identity")
    return sources


def frozen_artifact_paths(frozen, owner):
    refs = {}
    artifact_ids = set()
    for ref in frozen["source_artifacts"]:
        artifact_id, relative = ref["artifact_id"], ref["path"]
        _require(re.fullmatch(r"[0-9a-f]{32}", artifact_id)
                 and re.fullmatch(rf"runs/{owner}/artifacts/{artifact_id}-[A-Za-z0-9_.-]{{1,64}}", relative)
                 and artifact_id not in artifact_ids, "source_artifact_identity")
        artifact_ids.add(artifact_id)
        refs[PurePosixPath(relative).parts] = ref

    # A restored store can have a different root. The N0 checkpoint binds a
    # complete inventory written under a single root, with exact run-relative
    # paths. Treat the recorded absolute paths solely as data.
    roots, used, paths = set(), set(), {}
    manifest = frozen["manifest"]
    for item in (*manifest["sources"], *manifest["attachments"]):
        recorded = item["path"]
        windows_path = PureWindowsPath(recorded)
        path = windows_path if windows_path.drive else PurePosixPath(recorded)
        relative = path.parts[-4:]
        _require(path.is_absolute() and ".." not in path.parts and len(path.parts) > 4
                 and relative in refs, "source_artifact_path")
        ref = refs[relative]
        _require(item["sha256"] == ref["sha256"], "source_artifact_hash")
        roots.add(str(path.parents[3]))
        used.add(relative)
        paths[recorded] = ref
    _require(len(roots) == 1 and used == refs.keys(), "source_artifact_inventory")
    return paths
