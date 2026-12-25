"""Shared package identities and reviewed-card bindings for the platform library."""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from datetime import datetime
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
import logging
import math
from pathlib import Path
import struct
from threading import RLock
from weakref import WeakKeyDictionary

from ..archive_personnel import personnel_fields
from ..embeddings import EmbeddingBackend, VectorStoreAdapter, get_embedding_backend
from ..storage import digest
from .library_m3 import _COMPANY_TIMEZONE, _MATERIALS, _structured_facts_summary


ARCHIVE_SEARCH_FORMATS = frozenset({"png", "jpeg", "pdf"})
_LOGGER = logging.getLogger(__name__)


def active_material_rows(connection, *, category=None, group_key=None):
    return connection.execute(_MATERIALS + """
        WHERE v.availability = 'active' AND (%s::text IS NULL OR v.category = %s)
          AND (%s::text IS NULL OR v.group_key = %s) AND
          v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
        ORDER BY v.material_id
    """, (category, category, group_key, group_key)).fetchall()


def group_id(category: str, key: str) -> str:
    return f"library-group-{category}-{key}"


def archive_documents(rows, *, formats=frozenset({"png", "jpeg"}), include_outside_validity=False,
                      embedding_library=None, ocr_by_sha=None):
    """Map supported current or frozen library rows to one package per group."""
    today = datetime.now(_COMPANY_TIMEZONE).date()
    grouped = defaultdict(list)
    for row in rows:
        selection = row["selection"] or {}
        outside_validity = ((row["valid_from"] and row["valid_from"] > today)
                            or (row["valid_through"] and row["valid_through"] < today))
        if (row["category"] == "technical_reference" or row["format"] not in formats
                or selection.get("crop_box_normalized") or selection.get("rotate_clockwise")
                or outside_validity and not include_outside_validity):
            continue
        identity = f"{row['material_id']}-{row['version']}"
        gid = group_id(row["category"], row["group_key"]) if row["group_key"] else f"library-image-{identity}"
        grouped[gid].append(row)
    groups, evidence = {}, {}
    for gid, members in sorted(grouped.items()):
        members.sort(key=lambda row: (row["name"], f"{row['material_id']}-{row['version']}"))
        first = members[0]
        if len(members) == 1 and first["source_metadata"].get("basis") not in {
            "bulk_archive_ingest", "archive_assistant_intake", "contract_drive_sync", "standalone_audit_harvest"
        }:
            gid = f"library-image-{first['material_id']}-{first['version']}"
        title = first["group_title"] or first["name"]
        if first["category"] == "business_license":
            title = "营业执照"
        group = {"group_id": gid, "category": first["category"], "title": title, "evidence_ids": []}
        for position, row in enumerate(members, 1):
            identity = f"{row['material_id']}-{row['version']}"
            eid = f"library-image-{identity}"
            facts = row["structured_facts"]
            description = _structured_facts_summary(facts, row["group_title"], row["tags"])
            document = {
                "evidence_id": eid, "group_id": gid, "source_id": f"library-{identity}",
                "sha256": row["sha256"], "title": title, "description": description,
                "page_role": facts.get("page_role") or "", "page_index": position,
                "structured_facts": facts,
            }
            if first["category"] == "performance_contract" and row["format"] == "png":
                cached_text = ocr_by_sha.get(row["sha256"]) if ocr_by_sha is not None else None
                if cached_text:
                    document["certified_ocr_excerpt"] = {"image_sha256": row["sha256"], "text": cached_text[:1200]}
                elif embedding_library and (ocr_by_sha is None or row["sha256"] not in ocr_by_sha):
                    from .archive_assistant_ocr import certified_archive_excerpt

                    if text := certified_archive_excerpt(embedding_library, row):
                        document["certified_ocr_excerpt"] = {"image_sha256": row["sha256"], "text": text}
            evidence[eid] = document
            group["evidence_ids"].append(eid)
        groups[gid] = group
    return groups, evidence


def package_hashes(groups, evidence):
    return {gid: [evidence[eid]["sha256"] for eid in group["evidence_ids"]] for gid, group in groups.items()}


def archive_overrides(connection, bindings):
    """Only present the latest review when every ordered page still matches."""
    if not bindings:
        return {}
    rows = connection.execute("""
        SELECT DISTINCT ON (group_id) group_id, source_sha256::text[] AS source_sha256, card
          FROM company_archive_card_overrides WHERE group_id = ANY(%s)
         ORDER BY group_id, revision DESC
    """, (list(bindings),))
    return {row["group_id"]: {**row["card"], "source_sha256": row["source_sha256"]} for row in rows
            if row["source_sha256"] == bindings[row["group_id"]]}


def archive_personnel_statuses(connection, rows):
    rows = [row for row in rows if row["category"] == "personnel_social_security" and row["status"] == "active"]
    groups, evidence = archive_documents(rows, formats=ARCHIVE_SEARCH_FORMATS, include_outside_validity=True)
    overrides = archive_overrides(connection, package_hashes(groups, evidence))
    result = {}
    for gid, group in groups.items():
        ids = group["evidence_ids"]
        status = personnel_fields([evidence[eid]["structured_facts"] for eid in ids], overrides.get(gid))
        result.update({eid: status for eid in ids})
    return result


@cache
def package_index_class():
    try:
        from deepseek_harness.package_index import PackageIndex
    except ModuleNotFoundError as exc:
        if exc.name != "deepseek_harness":
            raise
        source = Path(__file__).resolve().parents[3] / "experiments/deepseek_harness/package_index.py"
        if not source.is_file():
            raise RuntimeError("The installed Harness archive index is unavailable.") from exc
        spec = spec_from_file_location("_company_bid_harness_package_index", source)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        PackageIndex = module.PackageIndex
    return PackageIndex


def package_index(groups, evidence, overrides=None, **options):
    return package_index_class()(groups, evidence, verified_cards=overrides, **options)


class PostgresArchiveVectorStore:
    def __init__(self, connection):
        self.connection = connection

    def fingerprints(self, model_id):
        rows = self.connection.execute("""SELECT group_id, content_sha256 FROM company_archive_embeddings
            WHERE model_id = %s""", (model_id,))
        return {row["group_id"]: row["content_sha256"] for row in rows}

    def read(self, model_id, group_ids):
        if not group_ids:
            return {}
        rows = self.connection.execute("""SELECT group_id, content_sha256, dimensions, vector_f32
            FROM company_archive_embeddings WHERE model_id = %s AND group_id = ANY(%s)""", (model_id, list(group_ids)))
        return {row["group_id"]: (row["content_sha256"], row["dimensions"], bytes(row["vector_f32"])) for row in rows}

    def upsert(self, model_id, rows):
        if rows:
            self.connection.cursor().executemany("""INSERT INTO company_archive_embeddings
                (group_id, model_id, content_sha256, dimensions, vector_f32) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (group_id, model_id) DO UPDATE SET content_sha256 = EXCLUDED.content_sha256,
                    dimensions = EXCLUDED.dimensions, vector_f32 = EXCLUDED.vector_f32, updated_at = clock_timestamp()
                WHERE company_archive_embeddings.content_sha256 <> EXCLUDED.content_sha256""",
                [(gid, model_id, fingerprint, dimensions, vector) for gid, (fingerprint, dimensions, vector) in rows.items()])

    def remove_inactive(self, active_group_ids):
        stale = "FROM company_archive_embeddings WHERE NOT (group_id = ANY(%s))"
        params = (list(active_group_ids),)
        if not self.connection.execute(f"SELECT 1 {stale} LIMIT 1", params).fetchone():
            return 0
        return self.connection.execute(f"DELETE {stale}", params).rowcount


def _embedding_inputs(groups, evidence, index):
    bindings = package_hashes(groups, evidence)
    return {gid: (digest(["archive-embedding-text.v1", bindings[gid], text]), text)
            for gid, text in index.embedding_documents().items() if text}


def sync_archive_embeddings(connection, groups, evidence, overrides, embedder: EmbeddingBackend | None):
    """Rebuild only changed embeddings inside the caller's company write transaction."""
    if embedder is None:
        return {"encoded": 0, "unchanged": 0, "removed": 0, "status": "bm25"}
    store: VectorStoreAdapter = PostgresArchiveVectorStore(connection)
    index = package_index(groups, evidence, overrides, build_lexical=False)
    inputs = _embedding_inputs(groups, evidence, index)
    saved = store.fingerprints(embedder.model_id)
    pending = [(gid, fingerprint, text) for gid, (fingerprint, text) in inputs.items() if saved.get(gid) != fingerprint]
    writes = {}
    if pending:
        try:
            vectors = embedder.encode_documents([text for _, _, text in pending])
            for (gid, fingerprint, _), vector in zip(pending, vectors, strict=True):
                if len(vector) != embedder.dimensions or not math.isclose(math.hypot(*vector), 1.0, abs_tol=1e-4):
                    raise ValueError("Invalid archive embedding dimensions or norm.")
                writes[gid] = fingerprint, embedder.dimensions, struct.pack(f"<{embedder.dimensions}f", *vector)
        except Exception as exc:
            _LOGGER.warning("Archive document embedding failed (%s); changed packages use BM25.", type(exc).__name__)
            return {"encoded": 0, "unchanged": len(inputs) - len(pending),
                    "removed": store.remove_inactive(inputs), "status": "embedding_failed"}
        store.upsert(embedder.model_id, writes)
    return {"encoded": len(writes), "unchanged": len(inputs) - len(writes),
            "removed": store.remove_inactive(inputs), "status": "ready"}


def sync_current_archive_embeddings(connection, *, rows=None, library=None):
    embedder = get_embedding_backend()
    if embedder is None:
        return {"encoded": 0, "unchanged": 0, "removed": 0, "status": "bm25"}
    resolved_rows = active_material_rows(connection) if rows is None else rows
    ocr_by_sha = None
    perf_shas = [r["sha256"] for r in resolved_rows if r["category"] == "performance_contract" and r["format"] == "png"]
    if perf_shas:
        try:
            from .archive_entities import cached_page_ocr_texts

            ocr_by_sha = cached_page_ocr_texts(connection, perf_shas) or None
        except Exception:
            ocr_by_sha = None
    groups, evidence = archive_documents(resolved_rows,
                                         formats=ARCHIVE_SEARCH_FORMATS, include_outside_validity=True,
                                         embedding_library=library, ocr_by_sha=ocr_by_sha)
    overrides = archive_overrides(connection, package_hashes(groups, evidence))
    return sync_archive_embeddings(connection, groups, evidence, overrides, embedder)


def sync_scoped_archive_embeddings(connection, targets, *, library=None, embedder: EmbeddingBackend | None = None,
                                   mark_outbox_done: bool = True):
    """O(group_size) incremental embedding sync for specific mutated (category, group_key, material_id) targets."""
    backend = get_embedding_backend() if embedder is None else embedder
    if backend is None:
        return {"encoded": 0, "unchanged": 0, "removed": 0, "status": "bm25"}
    if not targets:
        return {"encoded": 0, "unchanged": 0, "removed": 0, "status": "ready"}

    group_pairs: list[tuple[str, str]] = []
    material_ids: set[str] = set()
    stale_exact_gids: set[str] = set()
    entity_ids: set[str] = set()
    for cat, gkey, mid in targets:
        if cat and gkey:
            group_pairs.append((cat, gkey))
            gid = group_id(cat, gkey)
            stale_exact_gids.add(gid)
            entity_ids.add(gid)
        if mid:
            material_ids.add(mid)
            if not gkey:
                entity_ids.add(f"library-single-{mid}")

    rows_by_mid: dict[str, dict] = {}
    for cat, gkey in sorted(set(group_pairs)):
        for row in active_material_rows(connection, category=cat, group_key=gkey):
            rows_by_mid[row["material_id"]] = row
            material_ids.add(row["material_id"])
    if material_ids:
        extra = connection.execute(
            _MATERIALS + """
            WHERE v.material_id = ANY(%s)
              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
            """,
            (sorted(material_ids),),
        ).fetchall()
        for row in extra:
            if row["status"] == "active":
                rows_by_mid[row["material_id"]] = row
            if row["group_key"]:
                stale_exact_gids.add(group_id(row["category"], row["group_key"]))
                if (row["category"], row["group_key"]) not in group_pairs:
                    for peer in active_material_rows(connection, category=row["category"], group_key=row["group_key"]):
                        rows_by_mid[peer["material_id"]] = peer
                        material_ids.add(peer["material_id"])

    scoped_rows = list(rows_by_mid.values())
    ocr_by_sha = None
    perf_shas = [r["sha256"] for r in scoped_rows if r["category"] == "performance_contract" and r["format"] == "png"]
    if perf_shas:
        try:
            from .archive_entities import cached_page_ocr_texts

            ocr_by_sha = cached_page_ocr_texts(connection, perf_shas) or None
        except Exception:
            ocr_by_sha = None

    groups, evidence = archive_documents(
        scoped_rows, formats=ARCHIVE_SEARCH_FORMATS, include_outside_validity=True,
        embedding_library=library, ocr_by_sha=ocr_by_sha,
    )
    overrides = archive_overrides(connection, package_hashes(groups, evidence))
    index = package_index(groups, evidence, overrides, build_lexical=False)
    inputs = _embedding_inputs(groups, evidence, index)

    store = PostgresArchiveVectorStore(connection)
    saved_rows = store.read(backend.model_id, list(inputs)) if inputs else {}
    pending = [
        (gid, fp, text)
        for gid, (fp, text) in inputs.items()
        if gid not in saved_rows or saved_rows[gid][0] != fp or saved_rows[gid][1] != backend.dimensions
    ]
    writes = {}
    if pending:
        try:
            vectors = backend.encode_documents([text for _, _, text in pending])
            for (gid, fp, _), vector in zip(pending, vectors, strict=True):
                if len(vector) != backend.dimensions or not math.isclose(math.hypot(*vector), 1.0, abs_tol=1e-4):
                    raise ValueError("Invalid archive embedding dimensions or norm.")
                writes[gid] = fp, backend.dimensions, struct.pack(f"<{backend.dimensions}f", *vector)
        except Exception as exc:
            _LOGGER.warning("Scoped archive embedding failed (%s); changed packages use BM25.", type(exc).__name__)
            return {"encoded": 0, "unchanged": len(inputs) - len(pending), "removed": 0, "status": "embedding_failed"}
        store.upsert(backend.model_id, writes)

    # Remove stale embeddings ONLY for these mutated group_ids / material_ids (never scanning unrelated groups).
    removed = 0
    obsolete_gids = sorted(gid for gid in stale_exact_gids if gid not in inputs)
    if obsolete_gids:
        removed += connection.execute(
            "DELETE FROM company_archive_embeddings WHERE group_id = ANY(%s)",
            (obsolete_gids,),
        ).rowcount
    if material_ids:
        patterns = [f"library-image-{mid}-%" for mid in sorted(material_ids)]
        keep = list(inputs)
        if keep:
            removed += connection.execute(
                """DELETE FROM company_archive_embeddings
                    WHERE group_id LIKE ANY(%s) AND NOT (group_id = ANY(%s))""",
                (patterns, keep),
            ).rowcount
        else:
            removed += connection.execute(
                "DELETE FROM company_archive_embeddings WHERE group_id LIKE ANY(%s)",
                (patterns,),
            ).rowcount

    if mark_outbox_done and entity_ids:
        try:
            connection.execute(
                """UPDATE archive_index_outbox
                      SET status = 'done', processed_at = clock_timestamp(), last_error = NULL
                    WHERE entity_id = ANY(%s) AND status = 'pending'""",
                (sorted(entity_ids),),
            )
        except Exception:
            pass

    return {"encoded": len(writes), "unchanged": len(inputs) - len(writes), "removed": removed, "status": "ready"}


def current_archive_vectors(connection, groups, evidence, index, backend: EmbeddingBackend):
    inputs = _embedding_inputs(groups, evidence, index)
    rows = PostgresArchiveVectorStore(connection).read(backend.model_id, inputs)
    return {gid: vector for gid, (fingerprint, dimensions, vector) in rows.items()
            if dimensions == backend.dimensions and fingerprint == inputs[gid][0]}


def frozen_archive_vectors(connection, groups, evidence, overrides):
    backend = get_embedding_backend()
    if backend is None:
        return None
    index = package_index(groups, evidence, overrides, build_lexical=False)
    vectors = current_archive_vectors(connection, groups, evidence, index, backend)
    if vectors:
        hashes = package_hashes(groups, evidence)
        return {"schema_version": 1, "model_id": backend.model_id, "dimensions": backend.dimensions,
                "vectors": {gid: {"source_sha256": hashes[gid], "vector_f32": b64encode(vector).decode("ascii")}
                            for gid, vector in vectors.items()}}


def archive_catalog_version(connection, model_id):
    row = connection.execute("""SELECT revision,
        (SELECT max(revision) FROM company_archive_card_overrides) AS review_revision,
        (SELECT max(updated_at) FROM company_archive_embeddings WHERE model_id = %s) AS embedding_updated_at
        FROM company_archive_catalog_version WHERE singleton FOR SHARE""", (model_id,)).fetchone()
    return (row["revision"], row["review_revision"], row["embedding_updated_at"], model_id)


_SUMMARY_LOCK = RLock()
_SUMMARY_CACHE: WeakKeyDictionary = WeakKeyDictionary()


def company_archive_summary(library, actor_id):
    today = datetime.now(_COMPANY_TIMEZONE).date()
    with library.db._transaction() as connection:
        library.db._actor(connection, actor_id)
        library._company(connection)
        version = None
        try:
            row = connection.execute("""SELECT revision,
                (SELECT max(revision) FROM company_archive_card_overrides) AS review_revision
                FROM company_archive_catalog_version WHERE singleton FOR SHARE""").fetchone()
            if row is not None:
                version = (row["revision"], row["review_revision"], today)
        except Exception:
            version = None
        if version is not None:
            with _SUMMARY_LOCK:
                cached = _SUMMARY_CACHE.get(library)
                if cached is not None and cached[0] == version:
                    return cached[1]
        groups, evidence = archive_documents(active_material_rows(connection), formats=ARCHIVE_SEARCH_FORMATS)
        overrides = archive_overrides(connection, package_hashes(groups, evidence))
    summary = package_index(groups, evidence, overrides, build_lexical=False).summary()
    if version is not None:
        with _SUMMARY_LOCK:
            _SUMMARY_CACHE[library] = (version, summary)
    return summary


def main(argv=None):
    import argparse
    import json
    import os

    from .db import Database
    from .library_m3 import Library

    parser = argparse.ArgumentParser(description="Backfill offline vectors for the selected company archive.")
    parser.add_argument("--backfill", action="store_true", required=True)
    parser.parse_args(argv)
    if not (dsn := os.environ.get("COMPANY_BID_M2_DSN")):
        parser.error("Set COMPANY_BID_M2_DSN to the intended independent archive database.")
    db = Database(dsn)
    library = Library(db, Path(root)) if (root := os.environ.get("COMPANY_BID_M2_ROOT")) else None
    with db._transaction() as connection:
        Library._company(connection, write=True)
        result = sync_current_archive_embeddings(connection, library=library)
    print(json.dumps(result))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
