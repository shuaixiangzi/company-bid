"""Reproduce a sealed N2 from frozen captures and audit its source-item review offline.

Write the report to a fresh file in a controlled evidence directory. It contains
source excerpts. Standard output contains counts and audit statuses only.
"""

import argparse
import copy
import json
import socket
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from audit_n2_window_baseline import check, original_call
from company_bid import extraction, source_item_review
from company_bid.storage import LocalStore, digest


def checkpoint(store, record, *, node, run, unit=None):
    reference = record["output_ref"]
    saved = store.read_json(reference)
    check(record["status"] == "succeeded" and saved["schema_version"] == "m1.checkpoint.v1"
          and saved["node_key"] == node and saved["run_id"] == run and saved["unit_id"] == unit
          and reference["path"].startswith(f"runs/{run}/artifacts/")
          and saved["producer_version"] == record["version"] and saved["input_hash"] == record["input_hash"]
          and digest(saved["data"]) == saved["output_hash"] == record["output_hash"],
          "Saved checkpoint identity or digest mismatch")
    return saved["data"]


def authenticate(store, plan, state):
    n1 = next(node for node in state["nodes"] if node["key"] == "N1")
    n2 = next(node for node in state["nodes"] if node["key"] == "N2")
    check(n1["output_ref"] == plan["n1_checkpoint"] and n1["version"] == plan["n1_version"]
          and n1["output_hash"] == n2["input_hash"], "N2 does not inherit the frozen N1 checkpoint")
    n1_data = checkpoint(store, n1, node="N1", run=plan["n1_run"])
    store.validate_embedded_artifacts(n1_data)
    documents = n1_data["parsed"]["documents"]
    source_digests = {doc["sha256"] for doc in documents if doc["role"] == "tender"}
    check(source_digests == {plan["source_sha256"]} and any(
        ref["sha256"] in source_digests for ref in n1_data["source_artifacts"]), "Frozen tender digest mismatch")
    check(state["status"] in {"succeeded", "paused_debug"} and state["config_hash"] == digest(state["execution_config"]),
          "Run is unsealed or has inconsistent settings")
    published = checkpoint(store, n2, node="N2", run=state["run_id"])["extracted"]
    check(published["parsed_hash"] == digest(n1_data["parsed"])
          and set(published["source_hashes"].values()) == source_digests,
          "Published N2 has a different reading input")
    frozen_ids = [row["window_id"] for row in plan["rows"]]
    check(len(frozen_ids) == len(n2["units"]) and set(frozen_ids) == set(n2["units"])
          and frozen_ids == [row["window_id"] for row in published["window_results"]]
          and len(frozen_ids) == published["coverage"]["window_count"] == published["coverage"]["completed_window_count"],
          "Frozen, published and saved unit inventories differ")

    bindings = state["execution_config"]["diagnostic_replay"]["bindings"]
    origins = {}
    evidence = []
    for index, (frozen, result) in enumerate(zip(plan["rows"], published["window_results"], strict=True), 1):
        unit = frozen["window_id"]
        check(frozen["index"] == index and frozen["task"]["task_type"] == "extract_requirements"
              and digest(frozen["task"]) == frozen["task_sha256"], "Frozen task order or digest mismatch")
        record = n2["units"][unit]
        saved = checkpoint(store, record, node="N2", run=state["run_id"], unit=unit)
        payload = {key: value for key, value in frozen["task"].items() if key != "task_type"}
        check(record["unit_id"] == unit and record["version"] == n2["version"]
              and digest(payload) == frozen["unit_input_sha256"] == record["input_hash"]
              and store.read_json(record["input_ref"]) == payload and saved == result,
              "Saved unit differs from the frozen input or published result")
        binding = bindings["extract_requirements:" + unit]
        check(binding["node_key"] == "N2" and binding["unit_id"] == unit, "Invalid original call binding")
        origin_id = binding["run_id"]
        if origin_id not in origins:
            origins[origin_id] = store.read_state(origin_id)
        raw = saved["raw_model_candidate"]
        validation = original_call(store, origins[origin_id], frozen, raw)
        evidence.append({"window": index, "window_id": unit, "original_run": origin_id,
                         "http_body_sha256": frozen["http_body_sha256"], "candidate_sha256": digest(raw),
                         "saved_unit_sha256": record["output_hash"], "original_validation": validation["status"],
                         "original_validation_error": validation.get("error_code")})
    return n1_data, published, evidence


def replay(n1_data, published, plan, config):
    input_pairs = iter(zip(plan["rows"], published["window_results"], strict=True))

    def captured_answer(_ctx, task, unit, payload, validate):
        pair = next(input_pairs, None)
        check(pair is not None, "Replay requested an extra window")
        frozen, result = pair
        check(unit == result["window_id"] == frozen["window_id"]
              and {**payload, "task_type": task} == frozen["task"], "Replay request differs from frozen input")
        return validate(copy.deepcopy(result["raw_model_candidate"]))

    actual = extraction.extract_requirements(None, n1_data["parsed"], n1_data["manifest"], captured_answer, config)
    check(next(input_pairs, None) is None, "Replay did not consume every frozen request")
    check(actual["schema_version"] == "1.1" and published["schema_version"] == "1.0",
          "Expected source-item review on the current extraction and pre-review history")
    new_review = actual["source_item_review"]
    check({key: value for key, value in actual.items() if key not in {"schema_version", "source_item_review"}}
          == {key: value for key, value in published.items() if key != "schema_version"},
          "Replay changed a published extraction field outside source-item review")
    return actual, new_review


def verify_controls(n1_data, output, plan):
    parsed, manifest = n1_data["parsed"], n1_data["manifest"]
    blocks, _, documents = extraction._index(parsed, manifest)
    items = source_item_review.discover_source_items({"documents": documents})
    requirements, results = output["requirements"], output["window_results"]
    baseline = output["source_item_review"]

    def review_variant(changed_requirements, changed_results):
        changed = source_item_review.review_source_items(items, changed_requirements, changed_results, blocks)
        check(changed["source_item_digest"] == baseline["source_item_digest"],
              "The negative control changed the independently discovered sources")
        return {item["item_id"]: item for item in changed["items"]}

    controls = {}
    qualification = next((item for item in baseline["items"] if item["kind"] == "qualification"
                          and item["source_status"] == "covered" and len(item["requirement_ids"]) == 1), None)
    if qualification:
        requirement_id, = qualification["requirement_ids"]
        variant = [row for row in requirements if row["requirement_id"] != requirement_id]
        after = review_variant(variant, results)[qualification["item_id"]]
        check(len(variant) == len(requirements) - 1 and after["source_status"] in {"missing", "partial", "wrong_category"},
              "The reviewer did not detect a dropped mandatory qualification selection")
        controls["qualification_selection_removed"] = {
            "status": "detected", "changed_layer": "merged_requirements", "item_id": qualification["item_id"],
            "removed_requirement_id": requirement_id, "before": qualification["source_status"],
            "after": after["source_status"], "findings": after["findings"],
        }
    else:
        controls["qualification_selection_removed"] = {"status": "no_eligible_sample"}

    scoring = next((item for item in baseline["items"] if item["kind"] == "staff_score"
                    and item["source_status"] == "covered" and item["material_hints"]["present"]
                    and item["model_candidates"]), None)
    if not scoring:
        controls["scoring_attachment_hints_removed"] = {"status": "no_eligible_sample"}
    else:
        controls["scoring_attachment_hints_removed"] = review_hint_control(scoring, requirements, results, review_variant)
    controls.update(verify_role_controls(items, output, plan, review_variant))
    return controls


def review_hint_control(scoring, requirements, results, review_variant):
    scoring_ids = set(scoring["requirement_ids"])
    exact_citations = {(unit, citation["quote_sha256"], citation.get("table_row_id"))
                       for row in requirements if row["requirement_id"] in scoring_ids
                       for unit in row["window_ids"] for citation in row["citations"]}
    variant = [({**row, "attachment_keywords": []} if row["requirement_id"] in scoring_ids else row)
               for row in requirements]
    by_window = {window["window_id"]: window for window in copy.deepcopy(results)}
    for candidate in scoring["model_candidates"]:
        unit, index = candidate["window_id"], candidate["candidate_index"]
        window = by_window[unit]
        raw = window["raw_model_candidate"]["requirements"][index]
        validated = window["validated"]["requirements"][candidate.get("validated_index", index)]
        citation = validated["citation"]
        check((unit, citation["quote_sha256"], citation.get("table_row_id")) in exact_citations
              and raw.get("attachment_keywords") == validated.get("attachment_keywords"),
              "The hint control cannot identify the same candidate at each extraction layer")
        raw["attachment_keywords"] = []
        validated["attachment_keywords"] = []
    after = review_variant(variant, list(by_window.values()))[scoring["item_id"]]
    missing_hints = set(scoring["material_hints"]["present"]) & set(after["material_hints"]["missing"])
    check(after["source_status"] == "covered" and after["requirement_ids"] == scoring["requirement_ids"]
          and missing_hints == set(scoring["material_hints"]["present"])
          and "material_terms_absent_from_model_hints" in after["findings"],
          "The reviewer did not distinguish missing scoring hints from a missing citation")
    return {"status": "detected", "changed_layer": "merged_validated_and_linked_original_candidate_copies", "item_id": scoring["item_id"],
            "requirement_ids": scoring["requirement_ids"], "source_status": after["source_status"],
            "before": scoring["material_hints"], "after": after["material_hints"], "findings": after["findings"]}


def verify_role_controls(items, output, plan, review_variant):
    covered = [item for item in output["source_item_review"]["items"]
               if item["source_status"] == "covered" and item["model_candidates"]]
    shared = next((item for item in covered if item["kind"] == "staff_score_note" and len(item.get("subjects", [])) > 1
                   and all(term in item["text"] for term in ("工伤", "失业", "养老"))), None)
    retirement = next((item for item in covered if item["kind"] == "qualification" and item["subject"] == "项目经理"
                       and all(term in "".join(item["text"].split()) for term in ("退休返聘", "退休证明", "返聘劳务合同"))), None)
    if not shared or not retirement:
        return {"shared_scoring_note_wrong_role": {"status": "no_eligible_sample"},
                "qualification_retirement_wrong_role": {"status": "no_eligible_sample"}}

    windows = [copy.deepcopy(row["task"]["window"]) for row in plan["rows"]]
    source_item_review.bind_review_items(windows, items)
    by_item = {item["item_id"]: (window["window_id"], window[source_item_review.CATALOG])
               for window in windows for item in window.get(source_item_review.CATALOG, [])}
    results = output["window_results"]
    site_role = next((name for name in shared["subjects"] if name.startswith("现场")), None)
    check(site_role is not None, "The role control requires an independently identified site role")

    def verify(item, correct_roles, wrong_roles):
        identity = item["item_id"]
        unit, catalog = by_item[identity]
        linked = [ref["candidate_index"] for ref in item["model_candidates"] if ref["window_id"] == unit]
        check(bool(linked), "The role control has no actual candidate in the source item's owning window")
        snapshots = {}
        for outcome, subjects in (("matched", correct_roles), ("role_mismatch", wrong_roles)):
            changed = []
            claim = {"item_id": identity, "subjects": subjects, "requirement_indices": linked}
            for result in results:
                if result["window_id"] == unit:
                    raw = result["raw_model_candidate"]
                    claims = [row for row in raw.get(source_item_review.CLAIMS, []) if row["item_id"] != identity] + [claim]
                    check(source_item_review.valid_claims(claims, catalog, raw["requirements"]),
                          "The role control violates the optional review claim contract")
                    result = {**result, "raw_model_candidate": {**raw, source_item_review.CLAIMS: claims}}
                changed.append(result)
            actual = review_variant(output["requirements"], changed)[identity]
            check(actual["source_status"] == item["source_status"] and actual["material_hints"] == item["material_hints"]
                  and actual["requirement_ids"] == item["requirement_ids"] and actual["role_scope_status"] == outcome,
                  "The role reviewer did not distinguish a wrongly scoped claim with complete citations")
            snapshots[outcome] = {"claim": claim, "source_status": actual["source_status"], "findings": actual["findings"]}
        return {"status": "detected", "changed_layer": "synthetic_optional_role_claim_only", "item_id": identity,
                "window_id": unit, "actual_candidate_indices": linked, "variants": snapshots}

    return {"shared_scoring_note_wrong_role": verify(shared, shared["subjects"], [site_role]),
            "qualification_retirement_wrong_role": verify(retirement, [retirement["subject"]], [site_role])}


def deny_network(*_args, **_kwargs):
    raise RuntimeError("Offline audit attempted network access")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--run", required=True)
    parser.add_argument("--output", required=True, type=Path, help="New file in the controlled evidence directory")
    args = parser.parse_args()

    check(args.runtime.is_dir(), "Runtime directory missing")
    check(args.output.parent.is_dir() and not args.output.exists(), "Provide a new report file in an existing directory")
    with ExitStack() as stack:
        for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            stack.enter_context(patch.object(owner, name, deny_network))
        store = LocalStore(args.runtime)
        state_file = store.run_dir(args.run) / "state.json"
        state_bytes = state_file.read_bytes()
        state = store.read_state(args.run)
        plan = json.loads(args.plan.read_bytes())
        n1_data, published, evidence = authenticate(store, plan, state)
        reproduced, review = replay(n1_data, published, plan, state["execution_config"]["extraction"])
        controls = verify_controls(n1_data, reproduced, plan)
        check(state_file.read_bytes() == state_bytes, "Run state changed during the offline audit")
    counts = {"frozen_windows": len(evidence), "requirements": len(reproduced["requirements"]),
              "formats": len(reproduced["format_chapters"]), "source_items": len(review["items"]),
              "source_status": dict(Counter(item["source_status"] for item in review["items"])),
              "finding_codes": dict(Counter(code for item in review["items"] for code in item["findings"])),
              "controls": {name: control["status"] for name, control in controls.items()},
              "review_status": review["status"]}
    report = {"schema_version": "source-item-offline-audit-v1", "run": state["run_id"],
              "n1_checkpoint_sha256": plan["n1_checkpoint"]["sha256"], "previous_extracted_sha256": digest(published),
              "reproduced_extracted_sha256": digest(reproduced), "published_fields_match": True,
              "windows": evidence, "source_item_review": review, "controls": controls, "summary": counts}
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
    print(json.dumps(counts, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
