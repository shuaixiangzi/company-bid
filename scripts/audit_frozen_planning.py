"""Compare the normal planner against the sealed Jiuquan v95 format baseline.

Run with PYTHONPATH=src from the repository root. The audit reads the original
N1 and N2 checkpoints directly and writes one new private diagnostic report.
"""

import argparse
import copy
import hashlib
import json
import os
import sys
import traceback
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from audit_n2_source_items import authenticate
from audit_n2_window_baseline import check
from company_bid.extraction import _index, PlanningError
from company_bid.models import PreparedBid
from company_bid.planning import PLANNING_VERSION, plan_bid
from company_bid.storage import LocalStore, digest


ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / ".local"
RUN_ID = "30c24ba968a94522baaaa47c872295e3"
BASELINE_PREFIX = "jiuquan-v95-normal-planning-"
# The sealed visual review binds the source map, which binds the first-stop capture.
BASELINE_REVIEW_SHA256 = "bdddd8c40453fc02d8e9037847d19eb9e274dee84e5f16b8458da7805cfb8a93"
REVIEWED_PAGE_CHECKS = {
    "5": ("navigation_targets_original_part_iii",),
    "18": ("twelve_source_bound_composition_entries", "first_entry_targets_original_form"),
    "19": ("technical_plan_reference_remains_source_review",),
    "39": ("full_self_authored_commitment_proved", "scope_consumed_with_self_authored_layout"),
}
FORMAT_CAPTURE = "n3-format-coverage"
PLAN_CAPTURE = "n3-planning-report"
FORMAT_CAPTURES = {FORMAT_CAPTURE, "n3-source-format-derivations", "n3-format-associations",
                   "n3-instruction-handling", "n3-format-association-placement", "n3-component-dispositions"}


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def controlled_existing(path, root):
    path = path.resolve(strict=True)
    check(path.is_relative_to(root), "Evidence path leaves its controlled directory")
    return path


def load_baselines(directory, private):
    directory = controlled_existing(directory, private)
    baseline_hashes, records = {}, {}
    for key in ("first-stop", "source-map", "visual-review"):
        path = controlled_existing(directory / (BASELINE_PREFIX + key + ".private.local.json"), directory)
        content = path.read_bytes()
        baseline_hashes[key] = sha256(content)
        records[key] = json.loads(content)
    first, source_map, visual = (records[key] for key in ("first-stop", "source-map", "visual-review"))
    check(baseline_hashes["visual-review"] == BASELINE_REVIEW_SHA256
          and source_map["normal_attempt_sha256"] == baseline_hashes["first-stop"]
          and visual["source_map_sha256"] == baseline_hashes["source-map"], "Broken baseline report binding")
    check(first["exception"]["code"] == "REQUIRED_FORMAT_UNRESOLVED"
          and first["historical_state_unchanged"] and not first["denied_calls"]
          and first["external_calls"] == first["ocr_calls"] == 0 and not first["formal_run_created"],
          "Unexpected conditions for the first-stop baseline")
    captures = {}
    for record in first["captures"]:
        check(record["name"] not in captures and digest(record["value"]) == record["sha256"],
              "Duplicate or altered first-stop capture")
        captures[record["name"]] = record["value"]
    errors = captures[FORMAT_CAPTURE]["errors"]
    check(len(errors) == first["format_counts"]["errors"] == source_map["summary"]["n3_error_count"] == 141
          and visual["observations"].keys() == REVIEWED_PAGE_CHECKS.keys(), "Unexpected baseline inventory")
    for error, source in zip(errors, source_map["source_error_records"], strict=True):
        check(error["reason"] == source["reason"] and
              all(error.get(key) == source.get(key) for key in ("requirement_id", "window_id"))
              and (not error.get("block_id") or error["block_id"] in {row["block_id"] for row in source["source"]}),
              "Baseline error and native source map differ")
    for page, row in visual["observations"].items():
        path = controlled_existing(directory / Path(row["png"].replace("\\", "/")), directory)
        check(path.name == f"physical-page-{int(page):03d}.png" and sha256(path.read_bytes()) == row["png_sha256"],
              "Reviewed original page image changed")
    return first, source_map, visual, captures[FORMAT_CAPTURE], baseline_hashes


class OfflineDenied(RuntimeError):
    code = "OFFLINE_EXECUTION_DENIED"


class ReplayContext:
    artifact_scope = "diagnostic"

    def __init__(self, config):
        self.execution_config = copy.deepcopy(config)
        self.units = []
        self.captures = {}
        self.denied = []

    def deny(self, operation):
        self.denied.append(operation)
        raise OfflineDenied(operation)

    def call(self, _context, task, _unit, _payload, _validate):
        self.deny("mapping" if task == "map_form_fields" else "provider")

    def run_unit(self, key, inputs, execute):
        record = {"key": key, "input_sha256": digest(inputs), "status": "entered"}
        self.units.append(record)
        try:
            output = execute()
        except Exception as exc:
            record.update(status="failed", code=error_code(exc))
            raise
        record.update(status="succeeded", output_sha256=digest(output))
        return output

    def capture(self, name, value, *, partial=False):
        check(name not in self.captures, "Duplicate in-memory diagnostic capture")
        self.captures[name] = {"partial": partial, "value": copy.deepcopy(value)}

    def store_bytes(self, _name, _data, _media_type):
        self.deny("artifact_write")


@contextmanager
def no_external_access(context):
    active_context = context

    def audit(event, args):
        if active_context is None:
            return
        if event.startswith(("socket.", "subprocess.", "urllib.", "os.spawn", "os.exec", "os.startfile")) or event in {
            "os.system", "os.posix_spawn", "os.fork", "os.forkpty"
        }:
            active_context.deny(event)
        if event == "open":
            flags = args[2]
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC):
                active_context.deny("filesystem_write")
        if event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.link", "os.symlink", "os.truncate"}:
            active_context.deny(event)

    sys.addaudithook(audit)
    old_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        active_context = None
        sys.dont_write_bytecode = old_setting


def error_code(exc):
    if isinstance(exc, (PlanningError, OfflineDenied)):
        return exc.code
    return type(exc).__name__


def checkpoint_checks(store, state, first, plan, visual, n1_data, extracted):
    nodes = {node["key"]: node for node in state["nodes"]}
    check(state["status"] in {"succeeded", "paused_debug"} and state["run_id"] == first["run"] and
          all(nodes[key]["status"] == "pending" for key in ("N3", "N4", "N5", "N6")),
          "Historical run is not the sealed N2-only baseline")
    for key in ("N1", "N2"):
        check(nodes[key]["output_ref"]["sha256"] == first[key.lower() + "_checkpoint_sha256"],
              "Historical checkpoint differs from first-stop baseline")
    config = state["execution_config"]
    check(("planning" in config) == first["frozen_config_field_present"]
          and config.get("planning", {}) == first["frozen_planning_config"]
          and config.get("mapping_provider", {}).get("mode") == first["mapping_provider_mode"],
          "Planning configuration changed")
    check(plan["source_sha256"] == visual["original_sha256"]
          and len(plan["rows"]) == extracted["coverage"]["window_count"] == 59
          and extracted["coverage"]["tender_unit_count"] == 100
          and len(extracted["requirements"]) == first["n2_requirements"] == 495
          and len(extracted["format_chapters"]) == first["n2_formats"] == 13, "Unexpected frozen source inventory")
    inventory = {key: len(n1_data["manifest"].get(key, [])) for key in first["frozen_company_inventory"]}
    check(inventory == first["frozen_company_inventory"] and not any(inventory.values()),
          "Company snapshot differs from the frozen empty baseline")
    store.validate_embedded_artifacts(extracted)
    return inventory


def error_identity(error):
    for key in ("requirement_id", "window_id", "block_id", "format_id"):
        if error.get(key):
            return (key, error[key])
    citation = error.get("citation") or {}
    return ("block_id", citation.get("block_id"))


class FormatComparison:
    def __init__(self, blocks, extracted, context):
        self.blocks = blocks
        self.requirements = {item["requirement_id"]: item for item in extracted["requirements"]}
        self.formats = {item["format_id"]: item for item in extracted["format_chapters"]}
        self.window_unread = {item["window_id"]: item["raw_model_candidate"].get("unresolved_block_ids", [])
                              for item in extracted["window_results"]}
        self.window_pages = defaultdict(set)
        unit_pages = {block["unit_id"]: block["page"] for block in blocks.values()}
        for unit in extracted["coverage"]["units"]:
            for window_id in unit["window_ids"]:
                if unit["unit_id"] in unit_pages:
                    self.window_pages[window_id].add(unit_pages[unit["unit_id"]])
        self.coverage = context.captures.get(FORMAT_CAPTURE, {}).get("value")
        self.ledger = (self.coverage or {}).get("blocks", [])
        self.by_block = defaultdict(list)
        self.by_requirement = defaultdict(list)
        self.by_window = defaultdict(list)
        for row in self.ledger:
            self.by_block[row["block_id"]].append(row)
            for item in row.get("instruction_requirements", []):
                self.by_requirement[item["requirement_id"]].append(
                    {"kind": "instruction_requirement", "block_id": row["block_id"], "status": row["status"]})
        for name in (FORMAT_CAPTURE, PLAN_CAPTURE):
            capture = context.captures.get(name, {}).get("value", {})
            for key in ("format_associations", "format_region_resolutions", "remote_format_resolutions",
                        "format_links", "format_association_placements", "requirement_placements",
                        "window_format_resolutions"):
                for row in capture.get(key, []):
                    for field, index in (("requirement_id", self.by_requirement), ("window_id", self.by_window)):
                        if row.get(field):
                            route = {"kind": key, "proof_sha256": digest(row), **{
                                label: row[label] for label in ("basis", "format_id", "section_id", "status",
                                                                 "resolution", "resolved_format_status") if label in row}}
                            if route not in index[row[field]]:
                                index[row[field]].append(route)

    def block_location(self, identity):
        block = self.blocks[identity]
        return {"block_id": identity, **{key: block.get(key) for key in ("source_id", "page", "locator", "kind")}}

    def check_baseline_locations(self, source_map):
        for row in source_map["source_error_records"]:
            for location in row["source"]:
                source = self.block_location(location["block_id"])
                check(source["page"] == location["page"] and source["locator"] == location["locator"]
                      and source["kind"] == location["kind"], "Baseline source coordinate changed")
        check(all(self.blocks[item["source"]["block_id"]]["locator"] == item["source"]["locator"]
                  for item in source_map["historical_format_anchors"]), "A frozen format anchor moved")

    def error_location(self, error):
        kind, identity = error_identity(error)
        citations = [*(error.get("citations") or []), error.get("citation") or {}]
        block_ids = {key for citation in citations
                     for key in (citation.get("block_ids") or [citation.get("block_id")]) if key}
        if kind == "block_id" and identity in self.blocks:
            block_ids.add(identity)
        if kind == "requirement_id" and identity in self.requirements:
            for citation in self.requirements[identity]["citations"]:
                block_ids.update(citation["block_ids"])
        if kind == "format_id" and identity in self.formats:
            block_ids.add(self.formats[identity]["citation"]["block_id"])
        if kind == "window_id":
            block_ids.update(self.window_unread.get(identity, []))
        locations = sorted((self.block_location(key) for key in block_ids if key in self.blocks),
                           key=lambda value: (value["page"], value["locator"]))
        pages = self.window_pages[identity] if kind == "window_id" else {row["page"] for row in locations}
        return {"reason": error["reason"], "identity": {kind: identity}, "pages": sorted(pages),
                "source": locations}

    def baseline_delta(self, old, source_map):
        current = (self.coverage or {}).get("errors", [])
        current_keys = Counter((error["reason"], error_identity(error)) for error in current)
        by_identity = defaultdict(set)
        for error in current:
            by_identity[error_identity(error)].add(error["reason"])
        history = []
        for error, source in zip(old["errors"], source_map["source_error_records"], strict=True):
            kind, identity = error_identity(error)
            routes = []
            if kind == "block_id":
                routes = [row for row in self.by_block[identity] if row["status"] != "unresolved"]
            elif kind == "requirement_id":
                routes = self.by_requirement[identity]
            elif kind == "window_id":
                routes = self.by_window[identity]
            related = sorted(by_identity[(kind, identity)])
            key = (error["reason"], (kind, identity))
            if self.coverage is None:
                status = "not_reached"
            elif current_keys[key]:
                status = "still_reported"
                current_keys[key] -= 1
            elif related:
                status = "related_error"
            else:
                status = "disposition_reported" if routes else "disappeared_without_disposition"
            history.append({"reason": error["reason"], "identity": {kind: identity}, "pages": source["pages"],
                            "status": status, "current_reasons": related, "routes": routes})
        new = []
        for error in current:
            key = (error["reason"], error_identity(error))
            if current_keys[key]:
                new.append(self.error_location(error))
                current_keys[key] -= 1
        return {"baseline": history, "new": new}

    def review_pages(self, visual):
        result = {}
        for page, observation in visual["observations"].items():
            locations = [value for value in self.blocks.values() if value["page"] == int(page)]
            locations.sort(key=lambda row: row["ordinal"])
            check(bool(locations), "Reviewed physical page no longer appears in sealed N1")
            result[page] = {"original_review": observation["review"], "png_sha256": observation["png_sha256"],
                            "native_locations": [
                                {**self.block_location(row["block_id"]), "text_sha256": sha256(row["text"].encode("utf-8")),
                                 "ledger": self.by_block[row["block_id"]]} for row in locations if row["origin"] == "native"]}
        return result


def match_proof_members(proof, blocks, document_hash):
    if proof.get("source_sha256") != document_hash:
        return False
    for member in proof["members"]:
        block = blocks.get(member["block_id"])
        if (not block or block["source_id"] != proof["source_id"]
                or block["locator"] != member["locator"] or block["page"] != member["page"]
                or sha256(block["text"].encode("utf-8")) != member["text_sha256"]):
            return False
    return bool(proof["members"])


def reviewed_page_checks(pages, blocks, captures, document_hash):
    """Test source-specific expectations independently of production routing rules."""
    def at(page, line):
        locator = f"pdf/page[{page}]/line[{line}]"
        return next(item for item in pages[str(page)]["native_locations"] if item["locator"] == locator)

    def route(page, line, role):
        block = at(page, line)
        for row in block["ledger"]:
            proof = row.get("role_proof")
            if (row["status"] == role and proof and proof["role"] == role
                    and row["role_proof_sha256"] == digest(proof)
                    and match_proof_members(proof, blocks, document_hash)
                    and [member["block_id"] for member in proof["members"]] == [block["block_id"]]):
                return row["navigation_route"]
        return {}

    contents = route(5, 3, "document_contents_entry")
    composition = [route(18, index, "response_composition_entry") for index in range(3, 15)]
    preparation = [route(19, index, "response_preparation_instruction") for index in (8, 9, 11, 12)]
    reference_quotes = ["\n".join(blocks[at(19, line)["block_id"]]["text"] for line in lines)
                        for lines in ((8, 9), (11, 12))]
    scopes = captures.get(FORMAT_CAPTURE, {}).get("value", {}).get("self_authored_commitment_scopes", [])
    commitment = next((row for row in scopes if row.get("rule") == "native_pdf_self_authored_commitment_v1"
                       and row.get("title_block_id") == at(39, 0)["block_id"]), {})
    commitment_blocks = [at(39, index) for index in range(22)]
    expected_commitment_ids = [row["block_id"] for row in commitment_blocks]
    return {
        "5": {"navigation_targets_original_part_iii":
              contents.get("status") == "source_target_confirmed" and contents.get("target_block_id") == at(18, 0)["block_id"]},
        "18": {"twelve_source_bound_composition_entries": all(composition),
               "composition_routes": dict(sorted(Counter(row.get("status", "unproven") for row in composition).items())),
               "first_entry_targets_original_form":
               blocks.get(composition[0].get("target_block_id"), {}).get("locator") == "pdf/page[21]/line[0]"},
        "19": {"technical_plan_reference_remains_source_review":
               all(row.get("status") == "destination_needs_source_review" and row.get("reference_texts") == [reference_quotes[i // 2]]
                   for i, row in enumerate(preparation))},
        "39": {"full_self_authored_commitment_proved":
               bool(commitment) and match_proof_members(commitment, blocks, document_hash)
               and commitment["proof_sha256"] == digest({key: value for key, value in commitment.items()
                                                         if key != "proof_sha256"})
               and commitment["content_block_ids"] == expected_commitment_ids
               and [member["block_id"] for member in commitment["members"]] == expected_commitment_ids
               and [row["number"] for row in commitment["numbered_items"]] == list(range(1, 9))
               and commitment["seal_block_ids"] == [at(39, 20)["block_id"]]
               and commitment["date_block_id"] == at(39, 21)["block_id"]
               and blocks.get(commitment["following_block_id"], {}).get("locator") == "pdf/page[40]/line[0]"
               and commitment["satisfaction_status"] == "not_determined",
               "scope_consumed_with_self_authored_layout":
               bool(commitment) and all(any(row.get("self_authored_scope_sha256") == commitment["proof_sha256"]
                    and row.get("source_layout_policy") == "self_authored"
                    and row["status"] != "unresolved" for row in block["ledger"]) for block in commitment_blocks)},
    }


def brief_counts(rows):
    return dict(sorted(Counter(row["reason"] for row in rows).items()))


def verified_page_checks(checks):
    return (isinstance(checks, dict) and checks.keys() == REVIEWED_PAGE_CHECKS.keys()
            and all(isinstance(checks[page], dict) and all(checks[page].get(name) is True for name in names)
                    for page, names in REVIEWED_PAGE_CHECKS.items()))


def run_audit(args, private):
    runtime = controlled_existing(args.runtime, private)
    plan_path = controlled_existing(args.frozen_plan, private)
    plan_bytes = plan_path.read_bytes()
    plan = json.loads(plan_bytes)
    first, source_map, visual, old_coverage, baseline_hashes = load_baselines(args.baselines, private)
    store = LocalStore(runtime)
    state_path = store.resolve(f"runs/{RUN_ID}/state.json")
    runs_path = store.resolve("runs")
    original_runs = {path.name for path in runs_path.iterdir()}
    original_state_hash = sha256(state_path.read_bytes())
    check(original_state_hash == first["historical_state_sha256"], "Frozen run state changed")
    state = store.read_state(RUN_ID)
    n1_data, extracted, windows = authenticate(store, plan, state)
    inventory = checkpoint_checks(store, state, first, plan, visual, n1_data, extracted)
    config = state["execution_config"]
    context = ReplayContext(config)
    manifest, parsed = n1_data["manifest"], n1_data["parsed"]
    before = digest({"parsed": parsed, "manifest": manifest, "extracted": extracted, "planning": config.get("planning", {})})
    prepared, exception = None, None
    with no_external_access(context):
        try:
            value = plan_bid(context, extracted, parsed, manifest, context.call, config.get("planning", {}))
            prepared = PreparedBid.model_validate(value).model_dump(mode="json")
            check(prepared["input_kind"] == "automatic", "Invalid plan origin")
        except Exception as exc:
            exception = {"type": type(exc).__name__, "code": error_code(exc)}
            if isinstance(exc, PlanningError):
                exception["diagnostic_context"] = exc.diagnostic_context
    unchanged = (original_state_hash == sha256(state_path.read_bytes())
                 and original_runs == {path.name for path in runs_path.iterdir()}
                 and before == digest({"parsed": parsed, "manifest": manifest, "extracted": extracted,
                                       "planning": config.get("planning", {})}))
    blocks, _, _ = _index(parsed, manifest)
    comparison = FormatComparison(blocks, extracted, context)
    comparison.check_baseline_locations(source_map)
    delta = comparison.baseline_delta(old_coverage, source_map)
    current_errors = (comparison.coverage or {}).get("errors")
    planning_state = "succeeded" if prepared is not None and exception is None else "failed"
    pages = comparison.review_pages(visual)
    page_checks = reviewed_page_checks(pages, blocks, context.captures, plan["source_sha256"])
    old_dispositions = dict(sorted(Counter(row["status"] for row in delta["baseline"]).items()))
    verified = (planning_state == "succeeded" and unchanged and not context.denied and verified_page_checks(page_checks)
                and comparison.coverage and comparison.coverage.get("status") == "complete" and current_errors == []
                and old_dispositions == {"disposition_reported": len(old_coverage["errors"])})
    report = {
        "schema_version": "frozen_planning_audit_v1", "run": RUN_ID,
        "entry_point": "company_bid.planning.plan_bid", "planning_version": PLANNING_VERSION,
        "planning_code_sha256": {name: sha256(path.read_bytes()) for name in
            ("planning.py", "format_navigation.py", "self_authored_form_scope.py", "source_format_scope.py")
            if (path := ROOT / "src/company_bid" / name).is_file()},
        "baseline_sha256": baseline_hashes, "original_sha256": plan["source_sha256"],
        "historical_state_sha256": original_state_hash, "historical_run_status": state["status"],
        "historical_node_statuses": {row["key"]: row["status"] for row in state["nodes"]},
        "frozen_request_plan_sha256": sha256(plan_bytes),
        "n1_checkpoint_sha256": first["n1_checkpoint_sha256"], "n2_checkpoint_sha256": first["n2_checkpoint_sha256"],
        "n2_requirements_sha256": digest(extracted["requirements"]), "n2_formats_sha256": digest(extracted["format_chapters"]),
        "window_authentication": windows, "frozen_planning_config": config.get("planning", {}),
        "planning_config_field_present": "planning" in config, "frozen_company_inventory": inventory,
        "historical_inputs_unchanged": unchanged, "external_calls": 0, "ocr_calls": 0,
        "denied_operations": context.denied, "formal_run_created": False,
        "units": context.units, "planning_status": planning_state, "exception": exception,
        "audit_status": "verified" if verified else "partial_or_failed",
        "material_matching_reached": "n3-material-matching" in context.captures
        or any(unit["key"] == "material-index" for unit in context.units),
        "prepared_sha256": digest(prepared) if prepared is not None else None,
        "prepared_counts": {key: len(prepared[key]) for key in ("requirements", "sections", "tables", "attachments", "issues")}
        if prepared is not None else None,
        "format_coverage_status": (comparison.coverage or {}).get("status", "not_reached"),
        "old_errors_by_reason": brief_counts(old_coverage["errors"]),
        "current_errors_by_reason": brief_counts(current_errors) if current_errors is not None else None,
        "format_ledger_counts": dict(sorted(Counter(row["status"] for row in comparison.ledger).items())),
        "old_error_dispositions": old_dispositions,
        "current_format_errors": [comparison.error_location(row) for row in current_errors or []],
        "comparison": delta, "reviewed_pages": pages, "reviewed_page_checks": page_checks,
        "capture_hashes": {name: digest(row["value"]) for name, row in context.captures.items()},
        "format_related_captures": {name: row for name, row in context.captures.items() if name in FORMAT_CAPTURES},
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=PRIVATE / "v74-second/runtime")
    parser.add_argument("--frozen-plan", type=Path, default=PRIVATE / "v78/frozen/requests.private.local.json")
    parser.add_argument("--baselines", type=Path, default=PRIVATE / "n2-root-cause-audit")
    parser.add_argument("--output", type=Path, required=True, help="New .private.local.json under the controlled .local directory")
    args = parser.parse_args()
    private = PRIVATE.resolve(strict=True)
    parent = controlled_existing(args.output.parent, private)
    output = parent / args.output.name
    check(output.name.endswith(".private.local.json") and not output.exists() and not output.is_symlink()
          and not output.is_relative_to(args.runtime.resolve()), "Provide a new private report path outside the historical runtime")
    try:
        report = run_audit(args, private)
    except Exception as exc:
        report = {
            "schema_version": "frozen_planning_audit_v1", "run": RUN_ID,
            "audit_status": "evidence_validation_failed", "planning_status": "unverified",
            "exception": {"type": type(exc).__name__, "code": error_code(exc), "locations": [
                {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(exc.__traceback__)]},
        }
    content = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    with output.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    print(json.dumps({key: report[key] for key in ("audit_status", "planning_status", "format_coverage_status",
                                                   "current_errors_by_reason", "old_error_dispositions", "reviewed_page_checks",
                                                   "historical_inputs_unchanged", "denied_operations") if key in report} |
                     {"error_code": (report["exception"] or {}).get("code")},
                     ensure_ascii=False))
    print(f"Private evidence SHA-256 {sha256(content)}")
    return int(report["audit_status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
