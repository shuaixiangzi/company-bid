"""Import an existing controlled M1 file catalog into the M3 review queue."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path, PurePosixPath

from ..import_sources import IMPORT_VERSION
from ..storage import digest
from .library_m3 import MaterialWrite
from .uploads import CHUNK_BYTES, OTHER_FORMATS, LibraryProblem, detect_type, safe_filename, verified_copy


_HASH = re.compile(r"^[0-9a-f]{64}$")
_CATALOG_KIND = "controlled_local_m1_file_catalog"
_REVIEW_KIND = "local_file_catalog_with_legacy_group_sidecars_not_intake_manifest"
_CATEGORY = {
    "license": "business_license",
    "qualification": "qualification_certificate",
    "staff_resume": "personnel_social_security",
    "case_study": "performance_contract",
    "audit": "financial_audit",
}


def _file_json(path):
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise LibraryProblem("snapshot_import_invalid")
    with path.open("rb") as stream:
        data = stream.read(16 * CHUNK_BYTES + 1)
    if len(data) > 16 * CHUNK_BYTES:
        raise LibraryProblem("snapshot_import_invalid")
    return json.loads(data), hashlib.sha256(data).hexdigest()


def _catalog(manifest_path, root):
    document, _ = _file_json(manifest_path)
    reviews = {}
    if document.get("manifest_kind") == _REVIEW_KIND:
        review = document
        expected = review["catalog_sha256"]
        if not isinstance(expected, str) or not _HASH.fullmatch(expected) or review.get("typed_facts_adopted") is not False:
            raise LibraryProblem("snapshot_import_invalid")
        # The reviewed snapshot references a separately hashed catalog. Use
        # only the current controlled objects and manifest directories.
        candidates = []
        for candidate in sorted((root / "manifests").glob("*.json"))[:1000]:
            payload, sha = _file_json(candidate)
            if sha == expected:
                candidates.append(payload)
        if len(candidates) != 1:
            raise LibraryProblem("snapshot_import_invalid")
        document = candidates[0]
        for row in review["materials"]:
            if (row["current_fact_adoption"] not in {"not_adopted", False}
                    or row["current_status"] != "pending_source_semantic_review"):
                raise LibraryProblem("snapshot_import_invalid")
            key = (row["imported_source_id"], row["source_sha256"])
            reviews.setdefault(key, []).append(row["legacy_material"])
        if set(reviews) != {(row["source_id"], row["sha256"]) for row in document["entries"]}:
            raise LibraryProblem("snapshot_import_invalid")
    if (document.get("catalog_kind") != _CATALOG_KIND or document.get("source_read_only") is not True
            or document.get("schema_version") != "1.0" or document.get("producer_version") != IMPORT_VERSION):
        raise LibraryProblem("snapshot_import_invalid")
    payload = dict(document)
    expected = payload.pop("catalog_id")
    if digest(payload) != expected:
        raise LibraryProblem("snapshot_import_invalid")
    return document, reviews


def _prepared(root, catalog, review):
    seen = set()
    objects = root / "objects"
    if objects.resolve() != objects or not objects.is_dir():
        raise LibraryProblem("snapshot_import_invalid")
    for row in catalog["entries"]:
        source_id, sha = row["source_id"], row["sha256"]
        if (not isinstance(source_id, str) or not source_id or source_id in seen
                or not isinstance(sha, str) or not _HASH.fullmatch(sha)):
            raise LibraryProblem("snapshot_import_invalid")
        seen.add(source_id)
        if row["source_role"] == "tender_requirement":
            continue
        if row["source_role"] not in {"derived_from_bid", "user_authorized_fact"}:
            raise LibraryProblem("snapshot_import_invalid")
        relative = PurePosixPath(row["relative_path"])
        if relative.is_absolute() or any(part == ".." or ":" in part for part in relative.parts) or "\\" in row["relative_path"]:
            raise LibraryProblem("snapshot_import_invalid")
        filename = safe_filename(relative.name)
        source = objects / sha
        if source.resolve(strict=True) != source or not source.is_file() or source.stat().st_size != row["size_bytes"]:
            raise LibraryProblem("snapshot_import_invalid")
        provenance = row["provenance"]
        group_ids = provenance.get("legacy_group_ids", [])
        if not isinstance(group_ids, list) or len(group_ids) > 100 or any(
                not isinstance(key, str) or not 1 <= len(key) <= 160 for key in group_ids):
            raise LibraryProblem("snapshot_import_invalid")
        classifications = review.get((source_id, sha), [])
        categories = {_CATEGORY.get(item.get("material_type"), "other") for item in classifications}
        category = categories.pop() if len(categories) == 1 else "other"
        all_names = {item["name"] for item in classifications if isinstance(item.get("name"), str) and item["name"].strip()}
        name = all_names.pop() if len(all_names) == 1 else filename
        origin = {"basis": "controlled_snapshot", "catalog_id": catalog["catalog_id"], "source_id": source_id,
                  "source_role": row["source_role"], "relative_path": row["relative_path"], "group_ids": group_ids,
                  "original_provenance": {key: provenance[key] for key in
                                          ("parent_source_sha256", "locator", "legacy_dump_sha256",
                                           "legacy_file_object_id", "legacy_material_ids") if key in provenance}}
        yield source, filename, sha, origin, MaterialWrite(name=name[:200], category=category,
                                                           status="pending_review")


def import_company_snapshot(library, actor_id, manifest_path, source_root):
    library.require_admin(actor_id)
    try:
        root = Path(source_root).resolve(strict=True)
        catalog, review = _catalog(Path(manifest_path), root)
        prepared = list(_prepared(root, catalog, review))
        # Verify the complete source set before committing any new versions.
        for source, filename, sha, _, _ in prepared:
            with verified_copy(source, filename, library.temporary_root, max_bytes=library.max_upload_bytes,
                               expected_sha256=sha) as incoming:
                detect_type(incoming, OTHER_FORMATS)
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        raise LibraryProblem("snapshot_import_invalid") from exc
    counts = defaultdict(int)
    for source, filename, sha, origin, values in prepared:
        token = digest({"catalog": catalog["catalog_id"], "source": origin["source_id"]})
        with verified_copy(source, filename, library.temporary_root, max_bytes=library.max_upload_bytes,
                           expected_sha256=sha) as incoming:
            _, created = library.add_material(actor_id, incoming, values, source_metadata=origin, import_key=token)
        counts["imported" if created else "already_imported"] += 1
    return {"imported": counts["imported"], "already_imported": counts["already_imported"],
            "skipped_tender_sources": len(catalog["entries"]) - len(prepared)}
