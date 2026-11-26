"""Check a frozen N1/N2 pair with current planning while blocking all external I/O."""
import argparse
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import platform

from audit_frozen_planning import ReplayContext, controlled_existing, no_external_access, sha256
from audit_n2_source_items import authenticate
from company_bid.document_map import build_document_map, document_map_preflight_stats
from company_bid.extraction import _pdf_footer_skips
from company_bid.planning import plan_bid, verify_extraction_inputs
from company_bid.storage import LocalStore, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--frozen-plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--with-document-map", action="store_true")
    parser.add_argument("--document-map-max-input-chars", type=int, default=30000)
    args = parser.parse_args()
    controlled = (Path(__file__).resolve().parents[1] / ".local").resolve(strict=True)
    runtime = controlled_existing(args.runtime, controlled)
    output = controlled_existing(args.output.parent, controlled) / args.output.name
    if output.is_relative_to(runtime) or output.exists() or not output.name.endswith(".private.local.json"):
        parser.error("Use a new .private.local.json outside the historical runtime")
    request_plan = json.loads(controlled_existing(args.frozen_plan, controlled).read_bytes())
    store = LocalStore(runtime)
    state_path = store.resolve(f"runs/{args.run}/state.json")
    state_sha = sha256(state_path.read_bytes())
    state = store.read_state(args.run)
    context = ReplayContext({"run_purpose": "default_automatic_chain"})
    platform.system()
    with no_external_access(context):
        frozen, extracted, source_evidence = authenticate(store, request_plan, state)
        parsed, manifest = frozen["parsed"], frozen["manifest"]
        verified = verify_extraction_inputs(extracted, parsed, manifest, legacy_sources=True)
        if args.with_document_map:
            footer_ids = _pdf_footer_skips(verified.blocks)
            map_wire = document_map_preflight_stats(parsed, footer_block_ids=footer_ids,
                                                    max_input_chars=args.document_map_max_input_chars)
            document_map = build_document_map(context, parsed, footer_block_ids=footer_ids)
            verified = replace(verified, document_map=document_map)
        prepared = plan_bid(context, extracted, parsed, manifest, context.call, {}, certified_extraction=verified)
    report = context.captures["n3-planning-report"]["value"]
    findings = report["format_review_findings"]
    a2_status = {"status": report["status"], "counts": report["counts"],
        "findings": len(findings), "findings_by_reason": dict(Counter(row["reason"] for row in findings)),
        "findings_physical_pages": sorted({location["page"] for row in findings for location in row["locations"]
                                           if location["page"] is not None}),
        "historical_state_unchanged": state_sha == sha256(state_path.read_bytes()),
        "external_calls": len(context.denied), "frozen_windows": len(source_evidence),
        "material_records": len(manifest.get("material_records", [])), "planning_config": {}}
    if verified.document_map:
        audit = report["high_risk_audit"]
        a2_status["document_map"] = {"basis": verified.document_map["basis"],
            "format_sections": len(verified.document_map["format_sections"]),
            "unmapped_blocks": len(verified.document_map["unmapped_format_blocks"]), "model_request_preflight": map_wire}
        a2_status["audit"] = {"basis": audit["basis"], "scope_status": audit["scope_status"],
                              "items": len(audit["items"]), "findings": len(audit["findings"])}
    evidence = {"summary": a2_status, "report": report, "input_sha256": verified.input_sha256,
                "n3_prepared_sha256": digest(prepared), "units": context.units,
                "source_evidence": source_evidence, "denied": context.denied}
    data = (json.dumps(evidence, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with output.open("xb") as handle:
        handle.write(data)
    print(json.dumps(a2_status | {"evidence_sha256": sha256(data)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
