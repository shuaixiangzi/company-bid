"""Offline comparison for a completed N2 replay with a frozen request manifest.

Keep the original answers and request boundaries fixed. Compare the configuration
available before the first request with the configuration of the completed run.
Additionally test whether a locally removed mandatory selection is detected.
The deletion is a negative control, never a proposed correction or a checkpoint.
"""
import argparse
import copy
import hashlib
import json
import socket
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from company_bid import extraction
from company_bid.provider import ChatConfig, build_json_request
from company_bid.storage import LocalStore, digest
from company_bid.structured import SYSTEM_PROMPT


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def check_window(raw, window, config, predecessor, frozen):
    def captured_answer(_ctx, task, unit, payload, validate):
        check(unit == frozen["window_id"] and {**payload, "task_type": task} == frozen["task"],
              "Frozen request input has changed")
        return validate(copy.deepcopy(raw))

    try:
        result = extraction.run_extraction_window(None, window, config, captured_answer,
                                                  predecessor_result=predecessor)
        extraction._validate_normalized_window_result(result, window, predecessor_result=predecessor)
    except extraction.PlanningError as error:
        return None, error.code
    return result, None


def original_call(store, origin, frozen, raw):
    unit = frozen["window_id"]
    node = next(n for n in origin["nodes"] if n["key"] == "N2")
    captures = [c for attempt in node["attempts"] for c in attempt["captures"] if c.get("unit_id") == unit]
    request, = [c for c in captures if c["name"].startswith("request-")]
    suffix = request["name"].removeprefix("request-")
    check(suffix.endswith("-1"), "Baseline expects first attempts")
    response, = [c for c in captures if c["name"] == "response-" + suffix]
    validation, = [c for c in captures if c["name"] == "validation-" + suffix]
    body = store.read_json(request["ref"])
    options = origin["execution_config"]["structured_provider"]
    chat = ChatConfig(**{k: v for k, v in options.items() if k not in {"mode", "validation_repair_attempts"}})
    # Captured JSON is stored with sorted keys. Rebuild the provider's actual serialization order.
    generated = build_json_request(chat, frozen["task"], SYSTEM_PROMPT)
    wire = json.dumps(generated, ensure_ascii=False).encode()
    check(generated == body and digest(body) == frozen["provider_request_sha256"] and
          hashlib.sha256(wire).hexdigest() == frozen["http_body_sha256"], "Provider request mismatch")
    choice, = store.read_json(response["ref"])["choices"]
    check(choice["finish_reason"] == "stop" and json.loads(choice["message"]["content"]) == raw,
          "Original response mismatch")
    status = store.read_json(validation["ref"])
    check(status.get("unit_id") == unit and status.get("call_attempt") == 1 and
          (status["status"], bool(status.get("error_code"))) in {("passed", False), ("failed", True)},
          "Missing first-attempt validation")
    return status


def deletion_candidate(raw, window):
    requirements = raw["requirements"]
    if len(requirements) < 2:
        return None
    targets = {block["block_id"] for block in window["blocks"]}
    counts = Counter()
    for req in requirements:
        counts.update(set(req["citation"]["block_ids"]))
    for form in raw["format_chapters"]:
        counts.update(set(form["citation"]["block_ids"]) | set(form["content_block_ids"]))
    for index, req in enumerate(requirements):
        if req["mandatory"] and any(key in targets and counts[key] == 1 for key in req["citation"]["block_ids"]):
            return index
    return None


def whole_book_control(n1_data, config, frozen_rows, rows, saved_units, published):
    """Simulate one missing qualification at ingestion, before any checkpoint is made."""
    choices = {}
    for req in published["requirements"]:
        if req["category"] == "qualification" and req["mandatory"] and len(req["window_ids"]) == 1:
            for cite in req["citations"]:
                key = (req["window_ids"][0], tuple(cite["block_ids"]))
                choices.setdefault(key, set()).add(req["requirement_id"])
    by_unit = {row["window_id"]: row for row in frozen_rows}
    selection = None
    for row, frozen in zip(rows, frozen_rows, strict=True):
        if row["first_validation"] or row["baseline_error"]:
            continue
        uid = frozen["window_id"]
        original = saved_units[uid]["raw_model_candidate"]
        for i, req in enumerate(original["requirements"]):
            matches = choices.get((uid, tuple(req["citation"]["block_ids"])), set())
            if len(matches) == 1 and req["mandatory"] and req["category"] == "qualification":
                selection = (uid, i, next(iter(matches)))
                break
        if selection:
            break
    if selection is None:
        return {"tested": False}

    target, candidate, req_id = selection

    def run_whole_book(remove_candidate):
        def from_memory(_ctx, task, unit, payload, validate):
            check({**payload, "task_type": task} == by_unit[unit]["task"], "Whole-book request mismatch")
            raw = copy.deepcopy(saved_units[unit]["raw_model_candidate"])
            if remove_candidate and unit == target:
                del raw["requirements"][candidate]
            return validate(raw)
        return extraction.extract_requirements(None, n1_data["parsed"], n1_data["manifest"], from_memory, config)

    facts = {"tested": True, "window": by_unit[target]["index"], "candidate": candidate,
             "published_requirement_id": req_id}
    replayed = run_whole_book(False)
    if published.get("schema_version") == "1.0" and replayed.get("schema_version") == "1.1":
        # The v1.1 source audit is additive. Compare every field in the original output.
        replayed = replayed.copy()
        replayed.pop("source_item_review")
        replayed["schema_version"] = "1.0"
    check(replayed == published, "Unmodified full-book control differs from the published extraction")
    try:
        output = run_whole_book(True)
    except extraction.PlanningError as error:
        return {**facts, "rejected": True, "error": error.code}
    before = {r["requirement_id"] for r in published["requirements"]}
    after = {r["requirement_id"] for r in output["requirements"]}
    return {**facts, "rejected": False, "coverage": output["coverage"]["status"],
            "semantic_review": output["coverage"]["semantic_review"],
            "original_requirement_retained": req_id in after, "ids_missing": len(before - after),
            "ids_added": len(after - before), "formats_unchanged": output["format_chapters"] == published["format_chapters"]}


def compare(store, plan, state):
    n1 = next(n for n in state["nodes"] if n["key"] == "N1")
    n2 = next(n for n in state["nodes"] if n["key"] == "N2")
    check(n1["output_ref"] == plan["n1_checkpoint"] and n2["status"] == "succeeded", "Expected completed N2")
    n1_data = store.read_json(n1["output_ref"])["data"]
    blocks, _, documents = extraction._index(n1_data["parsed"], n1_data["manifest"])
    indexes = extraction.build_contract_clause_indexes(documents, blocks)
    final_config = state["execution_config"]
    bindings = final_config["diagnostic_replay"]["bindings"]
    first = bindings["extract_requirements:" + plan["rows"][0]["window_id"]]["run_id"]
    origins = {first: store.read_state(first)}
    configs = [extraction.extraction_window_config(c) for c in (plan["window_config"], final_config["extraction"])]
    check(configs[0] == extraction.extraction_window_config(origins[first]["execution_config"]["extraction"]),
          "Baseline must use the extraction settings of the first actual request")
    windows = [extraction._windows(documents, blocks, cfg, manifest=n1_data["manifest"],
                                   contract_clause_indexes=indexes)[0] for cfg in configs]
    check(set(n2["units"]) == {r["window_id"] for r in plan["rows"]}, "Incomplete window inventory")
    saved_units = {}
    rows = []
    prior_base = prior_final = None
    for num, (frozen, base, final) in enumerate(zip(plan["rows"], *windows, strict=True), 1):
        unit = frozen["window_id"]
        check(base["window_id"] == final["window_id"] == unit and num == frozen["index"], "Order mismatch")
        for w, cfg in zip((base, final), configs, strict=True):
            payload = extraction.extraction_window_payload(w, cfg)
            check({**payload, "task_type": "extract_requirements"} == frozen["task"] and
                  digest(payload) == frozen["unit_input_sha256"], "Frozen task mismatch")
        record = n2["units"][unit]
        saved = store.read_json(record["output_ref"])["data"]
        saved_units[unit] = saved
        check(record["status"] == "succeeded" and saved["window_id"] == unit and
              digest(saved) == record["output_hash"], "Published unit mismatch")
        raw = saved["raw_model_candidate"]
        binding = bindings["extract_requirements:" + unit]
        check(binding["node_key"] == "N2" and binding["unit_id"] == unit, "Wrong replay owner")
        origin_id = binding["run_id"]
        if origin_id not in origins:
            origins[origin_id] = store.read_state(origin_id)
        validation = original_call(store, origins[origin_id], frozen, raw)
        base_result, error = check_window(raw, base, configs[0], prior_base, frozen)
        final_result, final_error = check_window(raw, final, configs[1], prior_final, frozen)
        check(final_error is None and final_result == saved, "Final reviewed result was not reproduced")
        row = {"window": num, "first_validation": validation.get("error_code"), "baseline_error": error}
        if base_result is not None:
            i = deletion_candidate(raw, base)
            if i is not None:
                variant = copy.deepcopy(raw)
                del variant["requirements"][i]
                _, deletion_error = check_window(variant, base, configs[0], prior_base, frozen)
                row["deletion_control"] = {"candidate": i, "rejected": deletion_error is not None}
        rows.append(row)
        # Continue the experiment after a failed window without supplying its reviewed answer.
        prior_base, prior_final = base_result, final_result
    published = store.read_json(n2["output_ref"])["data"]["extracted"]
    return {
        "run": state["run_id"], "frozen_windows": len(rows), "final_reproduced": len(rows),
        "original_errors": dict(Counter(r["first_validation"] for r in rows if r["first_validation"])),
        "baseline_errors": dict(Counter(r["baseline_error"] for r in rows if r["baseline_error"])),
        "deletions_tested": sum("deletion_control" in r for r in rows),
        "deletions_accepted": sum(not r["deletion_control"]["rejected"] for r in rows if "deletion_control" in r),
        "whole_book_deletion": whole_book_control(n1_data, final_config["extraction"], plan["rows"],
                                                  rows, saved_units, published),
        "windows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--run", required=True)
    args = parser.parse_args()

    def deny_network(*_args, **_kwargs):
        raise RuntimeError("Offline audit attempted network access")

    with ExitStack() as stack:
        for owner, key in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            stack.enter_context(patch.object(owner, key, deny_network))
        check(args.runtime.is_dir(), "Runtime directory missing")
        store = LocalStore(args.runtime)
        result = compare(store, json.loads(args.plan.read_bytes()), store.read_state(args.run))
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
