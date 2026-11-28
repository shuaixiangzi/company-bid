"""Freeze selected PDF members alongside the originals that contain them."""
from __future__ import annotations

import hashlib
import importlib.metadata
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..intake import IntakeManifest
from ..models import Contract, Sha256, Text
from ..observability import redact_payload
from ..provider import ProviderFailure
from .pdf_embedded import embedded_files
from .uploads import CHUNK_BYTES, FILE_TYPES, LibraryProblem


CONFIG_KEY = "platform_tender_embedded_max_bytes"
ORIGINS_KEY = "tender_embedded_origins"


class TenderEmbeddedOrigin(Contract):
    parent_input_id: Text
    parent_input_version: int = Field(ge=1)
    parent_source_id: Text
    parent_sha256: Sha256
    child_source_id: Text
    sha256: Sha256
    filename: str = Field(min_length=1, max_length=240)
    aliases: list[str]
    size_bytes: int = Field(gt=0)
    format: Literal["pdf", "docx"]

    def member_matches(self, file):
        # Snapshot serialization removes credential-shaped text. Compare the
        # same representation, while authenticating the complete raw bytes.
        names = redact_payload({"filename": file.filename, "aliases": list(file.aliases)})
        return (self.sha256, self.filename, self.aliases, self.size_bytes, self.format) == (
            file.sha256, names["filename"], names["aliases"], file.size_bytes, file.format
        )


def child_source_id(sha256):
    return "tender-embedded-" + sha256


def _origins(value):
    try:
        origins = [TenderEmbeddedOrigin.model_validate(item) for item in value[ORIGINS_KEY]]
        if not origins or len(origins) > 32:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ProviderFailure("TENDER_EMBEDDED_ORIGIN_INVALID") from None
    pairs = [(item.parent_input_id, item.sha256) for item in origins]
    if len(set(pairs)) != len(pairs):
        raise ProviderFailure("TENDER_EMBEDDED_ORIGIN_INVALID")
    return origins


def _validate_scope(origins, manifest):
    sources = {source["source_id"]: source for source in manifest["sources"]}
    roles = manifest["source_roles"]
    existing_tender_by_hash = {source["sha256"]: source_id for source_id, source in sources.items()
                               if roles[source_id] == "tender"}
    supplement_hashes = {source["sha256"] for source_id, source in sources.items()
                         if roles[source_id] == "project_supplement"}
    for origin in origins:
        parent = sources.get(origin.parent_source_id)
        resolved_child = existing_tender_by_hash.get(origin.sha256, child_source_id(origin.sha256))
        if (parent is None or roles[origin.parent_source_id] != "tender" or
                origin.parent_source_id != "tender-" + origin.parent_input_id or
                parent["sha256"] != origin.parent_sha256 or Path(parent["path"]).suffix.lower() != ".pdf" or
                origin.child_source_id != resolved_child or origin.sha256 == origin.parent_sha256 or
                origin.sha256 in supplement_hashes):
            raise ProviderFailure("TENDER_EMBEDDED_ORIGIN_INVALID")
    return sources


def _freeze_members(ctx, parent, origins, new_source_ids, max_bytes):
    members = {item.sha256: item for item in origins}
    try:
        files = embedded_files(parent["path"], parent_sha256=parent["sha256"], max_bytes=max_bytes,
                               temporary_root=ctx.artifact_dir, include_content=members)
    except LibraryProblem as exc:
        raise ProviderFailure(exc.code.upper()) from None
    indexed = {file.sha256: file for file in files}
    artifacts = {}
    for sha256, origin in members.items():
        file = indexed.get(sha256)
        if file is None or file.content is None or not origin.member_matches(file):
            raise ProviderFailure("TENDER_EMBEDDED_SOURCE_MISMATCH")
        if origin.child_source_id in new_source_ids:
            suffix, media_type = FILE_TYPES[origin.format]
            ref = ctx.store_bytes("tender-embedded" + suffix, file.content, media_type)
            if ref["sha256"] != origin.sha256 or ref["size_bytes"] != origin.size_bytes:
                raise ProviderFailure("TENDER_EMBEDDED_SOURCE_MISMATCH")
            artifacts[origin.child_source_id] = ref
    return {"artifacts": artifacts}


def add_embedded_intake(executor, version):
    configured_limit = executor.execution_config.get(CONFIG_KEY)
    if configured_limit is None:
        return
    if type(configured_limit) is not int or not 1 <= configured_limit <= 150 * CHUNK_BYTES:
        raise ProviderFailure("TENDER_EMBEDDED_LIMIT_INVALID")
    base = executor.nodes[0]
    provenance = version("platform/tender_embedded_intake.py", "platform/pdf_embedded.py", "platform/uploads.py")
    node_version = hashlib.sha256(f"{base.version}|{provenance}|{importlib.metadata.version('pypdf')}".encode()).hexdigest()

    def freeze(ctx, value):
        origins = _origins(value)
        _validate_scope(origins, value["manifest"])
        frozen = base.handler(ctx, value)
        manifest = frozen["manifest"]
        sources = _validate_scope(origins, manifest)
        groups, new_sources = defaultdict(list), {}
        for origin in origins:
            groups[origin.parent_source_id].append(origin)
            if origin.child_source_id not in sources:
                new_sources.setdefault(origin.child_source_id, origin)
        artifacts = {}
        for parent_id, selected in groups.items():
            parent = sources[parent_id]
            emit = {item.child_source_id for item in selected
                    if new_sources.get(item.child_source_id) == item}
            selection = [item.model_dump(mode="json") for item in selected]

            def verify(parent=parent, selected=selected, emit=emit):
                return _freeze_members(ctx, parent, selected, emit, configured_limit)

            result = ctx.run_unit("freeze-embedded-" + parent_id,
                                  {"parent": parent, "selections": selection, "emit": sorted(emit)}, verify)
            artifacts.update(result["artifacts"])
        embedded_sources = []
        for source_id, origin in new_sources.items():
            ref = artifacts[source_id]
            embedded_sources.append({
                "source_id": source_id, "title": origin.filename,
                "path": str(ctx.executor.store.resolve(ref["path"])), "sha256": origin.sha256,
                "locator": "PDF 内嵌原件", "kind": "tender",
            })
            manifest["source_roles"][source_id] = "tender"
        after_tender = 1 + max(index for index, source in enumerate(manifest["sources"])
                               if manifest["source_roles"][source["source_id"]] == "tender")
        manifest["sources"][after_tender:after_tender] = embedded_sources
        frozen["manifest"] = IntakeManifest.model_validate(manifest).model_dump(mode="json")
        frozen["source_artifacts"].extend(artifacts.values())
        frozen[ORIGINS_KEY] = [item.model_dump(mode="json") for item in origins]
        return frozen

    executor.nodes[0] = replace(base, version=node_version, handler=freeze, config_keys=(*base.config_keys, CONFIG_KEY))
