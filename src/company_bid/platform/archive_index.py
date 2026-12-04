"""Shared package identities and reviewed-card bindings for the platform library."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from .library_m3 import _COMPANY_TIMEZONE, _MATERIALS, _structured_facts_summary


def active_material_rows(connection):
    return connection.execute(_MATERIALS + """
        WHERE v.availability = 'active' AND
          v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
        ORDER BY v.material_id
    """).fetchall()


def group_id(category: str, key: str) -> str:
    return f"library-group-{category}-{key}"


def archive_documents(rows, *, formats=frozenset({"png", "jpeg"}), include_outside_validity=False):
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
        if len(members) == 1 and first["source_metadata"].get("basis") not in {"bulk_archive_ingest", "archive_assistant_intake"}:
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
            evidence[eid] = {
                "evidence_id": eid, "group_id": gid, "source_id": f"library-{identity}",
                "sha256": row["sha256"], "title": title, "description": description,
                "page_role": facts.get("page_role") or "", "page_index": position,
            }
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


def package_index(groups, evidence, overrides=None):
    return package_index_class()(groups, evidence, verified_cards=overrides)


def company_archive_summary(library, actor_id):
    with library.db._transaction() as connection:
        library.db._actor(connection, actor_id)
        library._company(connection)
        groups, evidence = archive_documents(active_material_rows(connection))
        overrides = archive_overrides(connection, package_hashes(groups, evidence))
    return package_index(groups, evidence, overrides).summary()
