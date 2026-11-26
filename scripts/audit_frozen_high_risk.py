"""Check a source-anchored mandatory requirement before and after in-memory deletion."""

import argparse
import json
from pathlib import Path
import platform

from audit_frozen_planning import ReplayContext, controlled_existing, no_external_access, sha256
from audit_n2_source_items import authenticate
from audit_n2_window_baseline import check
from company_bid.document_map import build_document_map
from company_bid.extraction import _index, _pdf_footer_skips
from company_bid.high_risk_audit import run_high_risk_audit
from company_bid.planning import plan_bid, verify_extraction_inputs
from company_bid.storage import LocalStore, digest


def read_controlled(path, controlled):
    content = controlled_existing(path, controlled).read_bytes()
    return json.loads(content), sha256(content)


def selector(item, blocks):
    spans = []
    for ref in item["refs"]:
        block = blocks[ref["block_id"]]
        check(block["source_id"] == item["source_id"] and block["page"] == ref["page"],
              "Independent annotation has a different source identity")
        row, column = ref.get("row"), ref.get("col")
        content = block["text"] if row is None else block["rows"][row][column]
        start, end = ref["start_char"], ref["end_char"]
        check(0 <= start < end <= len(content), "Invalid independent source range")
        spans.append({"block_id": ref["block_id"], "row": row, "column": column, "quote": content[start:end]})
    return {"risk_type": "qualification_requirement", "summary": " ".join(item["text"].split())[:60],
            "source_block_ids": list(dict.fromkeys(span["block_id"] for span in spans)),
            "source_spans": spans, "key_constraints": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--frozen-plan", type=Path, required=True)
    parser.add_argument("--source-review", type=Path, required=True)
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    controlled = (Path(__file__).resolve().parents[1] / ".local").resolve(strict=True)
    runtime = controlled_existing(args.runtime, controlled)
    output = controlled_existing(args.output.parent, controlled) / args.output.name
    if output.is_relative_to(runtime) or output.exists() or not output.name.endswith(".private.local.json"):
        parser.error("Use a new .private.local.json outside the historical runtime")
    frozen_plan, request_plan_sha = read_controlled(args.frozen_plan, controlled)
    source_report, source_review_sha = read_controlled(args.source_review, controlled)
    items = [item for item in source_report["source_item_review"]["items"] if item["item_id"] == args.item_id]
    check(len(items) == 1 and items[0]["kind"] == "qualification", "Expected one independently annotated qualification")
    item, = items
    store = LocalStore(runtime)
    state_path = store.resolve(f"runs/{args.run}/state.json")
    before_sha = sha256(state_path.read_bytes())
    state = store.read_state(args.run)
    context = ReplayContext({"run_purpose": "default_automatic_chain"})
    baseline_context = ReplayContext(context.execution_config)
    negative_context = ReplayContext(context.execution_config)
    platform.system()
    with no_external_access(context):
        frozen, extracted, evidence = authenticate(store, frozen_plan, state)
        n1_checkpoint = next(row for row in state["nodes"] if row["key"] == "N1")["output_ref"]
        check(source_report["run"] == args.run and source_report["n1_checkpoint_sha256"] == n1_checkpoint["sha256"]
              and source_report["previous_extracted_sha256"] == digest(extracted), "Independent review is not tied to this checkpoint")
        parsed, manifest = frozen["parsed"], frozen["manifest"]
        blocks, _, _ = _index(parsed, manifest)
        annotation = selector(item, blocks)
        outline = build_document_map(context, parsed, footer_block_ids=_pdf_footer_skips(blocks))
        verified = verify_extraction_inputs(extracted, parsed, manifest, legacy_sources=True)
        prepared = plan_bid(context, extracted, parsed, manifest, context.call, {}, certified_extraction=verified)
        requirements = extracted["requirements"]
        baseline = run_high_risk_audit(baseline_context, parsed, outline, requirements, prepared, annotated_items=[annotation])
        reference = baseline["items"][0]
        check(reference["status"] == "covered" and len(reference["requirement_refs"]) == 1,
              "Independent requirement does not have one complete baseline placement")
        removed, = reference["requirement_refs"]
        check(item["requirement_ids"] == [removed] and any(
            req["requirement_id"] == removed and req["mandatory"] for req in requirements), "Baseline placement must match the reviewed mandatory requirement")
        edited = [req for req in requirements if req["requirement_id"] != removed]
        negative = run_high_risk_audit(negative_context, parsed, outline, edited, prepared, annotated_items=[annotation])
        finding = negative["findings"][0]
        check(len(edited) + 1 == len(requirements) and len(negative["findings"]) == 1
              and finding["status"] == "critical_gap" and finding["audit_item_id"] == reference["audit_item_id"]
              and finding["locations"] == reference["locations"], "Deletion control failed to detect the unchanged source item")
    unchanged = before_sha == sha256(state_path.read_bytes())
    check(unchanged and not context.denied and not baseline_context.denied and not negative_context.denied,
          "Offline evidence or historical state altered")
    summary = {"authenticated_windows": len(evidence), "source_items": 1, "deleted_requirements": 1,
               "baseline": reference["status"], "negative": finding["status"], "detected": 1,
               "external_calls": 0, "historical_state_unchanged": unchanged,
               "prepared_sha256": digest(prepared), "frozen_map_sha256": digest(outline),
               "request_plan_sha256": request_plan_sha, "source_review_sha256": source_review_sha}
    report = {"summary": summary, "baseline": baseline, "negative": negative, "removed_requirement_id": removed,
              "source_review_item_id": args.item_id, "prepared": prepared, "authenticated_windows": evidence}
    content = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with output.open("xb") as handle:
        handle.write(content)
    print(json.dumps(summary | {"evidence_sha256": sha256(content)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
