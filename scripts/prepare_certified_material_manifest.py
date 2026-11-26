"""Combine a sealed tender intake with verified shared-company originals."""
import argparse
import copy
import hashlib
import json
from pathlib import Path

from audit_frozen_planning import controlled_existing
from company_bid.frozen_source_reuse import _read_checkpoint
from company_bid.intake import IntakeManifest
from company_bid.models import file_sha256
from company_bid.storage import LocalStore, digest, json_bytes


_COMPANY_FIELDS = ("company", "facts", "material_records", "attachments", "evidence_selections", "proof_derivations")


def _validated_input(runtime, run_id):
    store = LocalStore(runtime)
    state = store.read_state(run_id)
    value = store.read_json(state["initial_input_ref"])
    if digest(state["execution_config"]) != state["config_hash"] or digest(value) != state["initial_input_hash"]:
        raise ValueError("Frozen origin input or configuration changed")
    _, checkpoint = _read_checkpoint(store, state, "N0")
    store.validate_embedded_artifacts(checkpoint)
    return IntakeManifest.model_validate(value["manifest"]).model_dump(mode="json"), checkpoint["manifest"]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _combine(tender, tender_snapshot, company, company_snapshot, controlled):
    fields = set(_COMPANY_FIELDS) - {"company", "attachments"}
    if any(company[key] != company_snapshot[key] for key in fields | {"company"}):
        raise ValueError("Shared declarations changed between the frozen input and N0")
    if any(tender[key] for key in fields) or tender["attachments"] or company["attachments"]:
        raise ValueError("Material transfer requires an empty tender inventory and uncopied page selections")
    company_sources = {row["source_id"]: row for row in company["sources"]}
    used = {source_id for key in _COMPANY_FIELDS for source_id in _strings(company[key]) if source_id in company_sources}
    if set(tender["source_roles"]) & used or any(company_sources[source_id]["kind"] != "company_material" or
            company["source_roles"][source_id] not in {"provenance_only", "reference_bid"} for source_id in used):
        raise ValueError("Shared sources must be disjoint from the new project and backed by the frozen company scope")
    next_manifest = copy.deepcopy(tender)
    next_manifest.update({key: copy.deepcopy(company[key]) for key in _COMPANY_FIELDS})
    for source in company["sources"]:
        source_id = source["source_id"]
        if source_id in used:
            next_manifest["sources"].append(copy.deepcopy(source))
            next_manifest["source_roles"][source_id] = "provenance_only"
    next_manifest["preparation_note"] = "复用经封存校验的公共资料来源；人员、时间及资格适用条件留待本项目核对。"
    manifest = IntakeManifest.model_validate(next_manifest).model_dump(mode="json")
    originals = {row["source_id"]: row for row in company_snapshot["sources"]}
    originals.update({row["source_id"]: row for row in tender_snapshot["sources"]})
    for source in manifest["sources"]:
        original = originals[source["source_id"]]
        path = controlled_existing(Path(original["path"]), controlled)
        if original["sha256"] != source["sha256"] or file_sha256(path) != source["sha256"]:
            raise ValueError("An immutable original file differs from the transfer scope")
        source["path"] = str(path)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tender-runtime", type=Path, required=True)
    parser.add_argument("--tender-run", required=True)
    parser.add_argument("--material-runtime", type=Path, required=True)
    parser.add_argument("--material-run", required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    args = parser.parse_args()
    controlled = (Path(__file__).resolve().parents[1] / ".local").resolve(strict=True)
    tender_root = controlled_existing(args.tender_runtime, controlled)
    material_root = controlled_existing(args.material_runtime, controlled)
    output = controlled_existing(args.output_directory, controlled)
    if output.is_relative_to(tender_root) or output.is_relative_to(material_root):
        parser.error("Write the manifest outside the historical runtimes")
    manifest = _combine(*_validated_input(tender_root, args.tender_run),
                        *_validated_input(material_root, args.material_run), controlled)
    content = json_bytes(manifest)
    sha = hashlib.sha256(content).hexdigest()
    path = output / f"company-materials-manifest-{sha}.private.local.json"
    try:
        with path.open("xb") as handle:
            handle.write(content)
    except FileExistsError:
        if path.read_bytes() != content:
            raise ValueError("Existing frozen material manifest changed") from None
    print(json.dumps({"manifest_path": str(path), "manifest_sha256": sha, "source_count": len(manifest["sources"]),
        "fact_count": len(manifest["facts"]), "record_count": len(manifest["material_records"]),
        "selection_count": len(manifest["evidence_selections"])}))


if __name__ == "__main__":
    main()
