"""Exercise personnel handoff, project questions and proof routing on frozen inputs.

The audit uses an in-memory context and makes no model or OCR requests. Historical
checkpoints are read-only, and an independent PDF is only read in the supplied
physical page range. The report is exclusive-create under the controlled directory.
"""

import argparse
import copy
import hashlib
import json
import re
import socket
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from audit_n2_source_items import authenticate, checkpoint, deny_network, replay
from audit_n2_window_baseline import check
from company_bid import extraction, source_item_review
from company_bid.evidence import prepare_evidence
from company_bid.personnel_proof_routes import build_personnel_proof_routes
from company_bid.personnel_source_handoff import (
    build_personnel_source_items, personnel_scope_notices, register_personnel_proof_issues,
)
from company_bid.planning import _material_match_report
from company_bid.project_questions import build_project_questions
from company_bid.reading import ReadingFailure, read_documents
from company_bid.storage import LocalStore, digest


QUALIFICATION_KEY = "personnel_qualification_manager"
SCORING_KEYS = {"personnel_scoring_manager", "personnel_scoring_technical_lead", "personnel_scoring_site_staff"}


class MemoryContext:
    execution_config = {"run_purpose": "diagnostic_replay"}
    artifact_scope = "diagnostic"

    def run_unit(self, _key, _inputs, execute):
        return execute()

    def capture(self, *_args, **_kwargs):
        pass

    def store_bytes(self, _name, data, _media_type):
        sha256 = hashlib.sha256(data).hexdigest()
        return {"sha256": sha256, "path": "in-memory/" + sha256}


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_items(n1_data, extracted):
    blocks, _, documents = extraction._index(n1_data["parsed"], n1_data["manifest"])
    discovered = source_item_review.discover_source_items({"documents": documents})
    reviewed = source_item_review.review_source_items(
        discovered, extracted["requirements"], extracted["window_results"], blocks)
    return blocks, discovered, reviewed


def consume(n1_data, extracted, blocks, review, *, material_report=None, query_ids=()):
    manifest, requirements = n1_data["manifest"], extracted["requirements"]
    sources = {item["source_id"]: item for item in manifest["sources"]}

    def scoped_source(citation):
        identity = extraction._id("SCOPE-", citation)
        if identity not in sources:
            parent = sources[citation["source_id"]]
            coords = "selected_row_view_chars" if citation.get("table_row_id") else "chars"
            start, end = citation["start"], citation["end"]
            locator = (f"{citation['locator']}; basis={citation['basis']}; {coords}[{start}:{end}]; "
                       f"quote_sha256={citation['quote_sha256']}")
            sources[identity] = {**parent, "source_id": identity, "locator": locator}
        return identity

    projected = []
    for row in requirements:
        fields = {key: row[key] for key in ("requirement_id", "text", "category", "mandatory", "response_mode")}
        projected.append({**fields, "source_refs": list(dict.fromkeys(scoped_source(c) for c in row["citations"]))})
    handoff = build_personnel_source_items(review, blocks, scoped_source, requirements)
    prepared = {"input_kind": "automatic", "sources": list(sources.values()), "requirements": projected,
                "personnel_source_items": handoff, "sections": [], "tables": [], "issues": [],
                "attachments": [], "facts": []}
    questions = {q["key"]: q for q in build_project_questions(prepared) if q["key"].startswith("personnel_")}
    if material_report is None:
        relevant = set(query_ids)
        relevant.update(rid for item in handoff for rid in item["requirement_ids"])
        material_report = _material_match_report(MemoryContext(),
            [row for row in requirements if row["requirement_id"] in relevant], manifest, n1_data["parsed"])
    routes = build_personnel_proof_routes(handoff, requirements, material_report, manifest)
    proof_queries = {row["requirement_id"]: row["status"] for row in material_report["proof_queries"]}
    return {"handoff": handoff, "questions": questions, "proof_queries": proof_queries, "proof_routes": routes,
            "role_scope_notices": personnel_scope_notices(handoff)}, material_report


def run_owner(record):
    return record["output_ref"]["path"].split("/")[1]


def historical_checkpoints(store, state):
    n1, n2 = (next(n for n in state["nodes"] if n["key"] == key) for key in ("N1", "N2"))
    check(state["status"] == "succeeded" and n1["output_hash"] == n2["input_hash"]
          and digest(state["execution_config"]) == state["config_hash"], "Invalid historical checkpoint chain")
    n1_data = checkpoint(store, n1, node="N1", run=run_owner(n1))
    store.validate_embedded_artifacts(n1_data)
    extracted = checkpoint(store, n2, node="N2", run=run_owner(n2))["extracted"]
    check(digest(n1_data["parsed"]) == extracted["parsed_hash"], "Historical extraction input mismatch")
    hashes = {d["source_id"]: d["sha256"] for d in n1_data["parsed"]["documents"] if d["role"] == "tender"}
    check(extracted["source_hashes"] == hashes, "Historical tender digest mismatch")
    return n1_data, extracted


def verify_first_candidate_assets(root, manifest, material):
    sources = {row["source_id"]: row for row in manifest["sources"]}
    selections = {row["selection_id"]: row for row in manifest["evidence_selections"]}
    attachments = {row["attachment_id"]: row for row in manifest["attachments"]}
    candidate_ids = {gid for query in material["proof_queries"] for gid in query["candidate_group_ids"]}
    evidence = []
    for group in material["proof_groups"]:
        if group["group_id"] not in candidate_ids:
            continue
        origin = group["origin"] or {}
        if not group["source_bound"] or origin.get("selection_id") not in selections:
            continue
        source = sources[origin["source_id"]]
        selection = selections[origin["selection_id"]]
        frozen = [attachments[identity] for identity in group["attachment_ids"]]
        for asset in [source, *frozen]:
            path = Path(asset["path"]).resolve()
            check(path.is_relative_to(root) and file_digest(path) == asset["sha256"],
                  "Frozen inspection proof bytes or location changed")
        rebuilt = prepare_evidence(MemoryContext(), [source], [selection], root)
        check([(r["attachment_id"], r["sha256"]) for r in rebuilt["attachments"]]
              == [(r["attachment_id"], r["sha256"]) for r in frozen],
              "Inspection evidence images differ from their selected original")
        evidence.append({"group_id": group["group_id"], "original_sha256": source["sha256"],
                         "selection_id": selection["selection_id"], "source_format": selection["format"],
                         "assets": [{"locator": page["locator"], "sha256": page["image"]["sha256"]}
                                    for page in rebuilt["pages"]], "role_or_eligibility_confirmed": False})
    check(bool(evidence), "The inspection comparison did not verify any actual company evidence assets")
    return evidence


def project_issue_placement(output):
    routes = copy.deepcopy(output["proof_routes"])
    linked = list(dict.fromkeys(rid for route in routes for rid in route["requirement_ids"]))
    roster = list(dict.fromkeys(rid for route in routes if route["kind"] == "personnel_roster"
                               for rid in route["requirement_ids"]))
    sections = [{"section_id": "QA-RESPONSE", "requirement_refs": linked},
                {"section_id": "QA-ROSTER-TABLE", "requirement_refs": roster}]
    tables = [{"section_id": "QA-ROSTER-TABLE", "requirement_refs": roster}]
    issues = []

    def issue(owner, rids, title, reason, action):
        identity = f"QA-ISSUE-{len(issues) + 1}"
        issues.append({"issue_id": identity, "section_id": owner["section_id"],
                       "requirement_refs": rids, "title": title, "reason": reason, "action": action})
        return identity

    register_personnel_proof_issues(routes, output["handoff"], sections, tables, [], issues, issue)
    check(len(issues) == len(routes) and all(issue["severity"] in {"warning", "missing"} for issue in issues),
          "Expected each projected route to produce a pending proof issue")
    check(all(route["issue_locations"][0]["section_id"] == "QA-ROSTER-TABLE"
              for route in routes if route["kind"] == "personnel_roster"), "The roster note lost its table connection")
    return {"scope": "production_issue_registrar_with_projected_sections_and_table", "issues": issues}


def manager_status(output):
    return output["questions"].get(QUALIFICATION_KEY, {}).get("conditions", {}).get("source_item_status")


def verify_jq(baseline, state, n1_data, published, output, review):
    nodes = {row["key"]: row for row in state["nodes"]}
    check(baseline["source_run"] == state["run_id"] and baseline["published_extraction_sha256"] == digest(published)
          and all(nodes[key]["output_ref"] == ref for key, ref in baseline["checkpoints"].items()),
          "The baseline refers to another sealed input")
    check(all(nodes[key]["status"] == expected == "pending" for key, expected in baseline["formal_node_statuses"].items()),
          "The sealed run has already proceeded beyond N2")
    manifest = n1_data["manifest"]
    inventory = {field: len(manifest.get(field, [])) for field in baseline["frozen_inventory_counts"]}
    check(inventory == baseline["frozen_inventory_counts"] and inventory["material_records"] == inventory["attachments"] == 0,
          "The personnel comparison must preserve the frozen empty company inventory")
    question = output["questions"].get(QUALIFICATION_KEY, {})
    check(set(output["questions"]) == {QUALIFICATION_KEY, *SCORING_KEYS} and manager_status(output) == "covered",
          "Expected exactly the qualification and three scoring questions")
    retirement = next(item for item in review["items"] if item["kind"] == "qualification"
                      and item.get("subject") == "项目经理" and "退休返聘" in re.sub(r"\s+", "", item["text"]))
    check(len(retirement["requirement_ids"]) == 2 and set(retirement["requirement_ids"]) <= set(question["requirement_ids"])
          and retirement["item_id"] in question["source_item_ids"], "The repeated retirement evidence lost its original links")
    check("retirement_rehire" in question["conditions"] and bool(question.get("conditional_answer_fields")),
          "The qualified retirement branch must request separate conditional proof fields")
    old = {item["key"]: item for item in baseline["observed_personnel_questions"]}
    check(set(old) == SCORING_KEYS and all(output["questions"][key]["conditions"] == old[key]["conditions"]
              for key in SCORING_KEYS), "The new handoff changed the pre-existing scoring question conditions")
    routes = output["proof_routes"]
    check(Counter(item["kind"] for item in routes) == {"staff_score": 3, "personnel_roster": 1}
          and all(item["status"] == "pending" and not item["candidate_attachment_ids"]
                  and item["qualification_result"] == item["scoring_result"] == "not_determined" for item in routes),
          "Expected three scoped scoring proof requests and one unresolved roster proof request")
    scoring = {(route["subject"], route["certificate_operator"], frozenset(
        (option["family"], option["level"], option["comparison"]) for option in route["certificate_options"]))
        for route in routes if route["kind"] == "staff_score"}
    check(scoring == {("项目负责人", "or", frozenset({("CP", "1", "exact"), ("CPL", "1", "exact")})),
                      ("项目负责人", "or", frozenset({("CP", "2", "exact"), ("CPL", "2", "at_least")})),
                      ("技术负责人", "single", frozenset({("职称", "中级", "at_least")}))},
          "A scoring certificate tier, relation, or role differs from the actual scoring row")
    for query in baseline["material_report"]["proof_queries"]:
        check(output["proof_queries"].get(query["requirement_id"]) == query["status"],
              "The independently routed proof changed the baseline match result")
    return retirement, inventory


def verify_segmentation(plan, n1_data, extracted, blocks, discovered, review, baseline):
    _, _, documents = extraction._index(n1_data["parsed"], n1_data["manifest"])
    original = [copy.deepcopy(row["task"]["window"]) for row in plan["rows"]]
    alternate, _ = extraction._windows(documents, blocks, {"window_max_chars": 100000, "window_max_blocks": 23},
                                        manifest=n1_data["manifest"])

    def catalog(windows):
        source_item_review.bind_review_items(windows, discovered)
        content, owners = {}, {}
        for window in windows:
            for item in window.get(source_item_review.CATALOG, []):
                identity = item["item_id"]
                content[identity] = digest(item)
                owners.setdefault(identity, []).append(window["window_id"])
        return content, owners

    before, own_before = catalog(original)
    after, own_after = catalog(alternate)
    changed = sum(own_before[key] != own_after[key] for key in before)
    check(len(original) != len(alternate) and before == after and changed > 0,
          "Real source item contents depend on artificial window boundaries")
    repeated, _ = consume(n1_data, extracted, blocks, review, material_report=baseline[1])
    check(repeated == baseline[0], "Downstream production consumers changed during the segmentation probe")
    return {"status": "same_source_catalog", "frozen_windows": len(original), "alternate_windows": len(alternate),
            "source_item_catalog_sha256": digest(before), "source_items_with_changed_window_owners": changed,
            "reused_frozen_extraction": True,
            "alternate_model_responses": 0}


def verify_negative_controls(n1_data, extracted, blocks, discovered, review, retirement, report):
    no_retirement = {**extracted, "requirements": [row for row in extracted["requirements"]
                     if row["requirement_id"] not in retirement["requirement_ids"]]}
    no_retirement_review = source_item_review.review_source_items(
        discovered, no_retirement["requirements"], no_retirement["window_results"], blocks)
    missing, _ = consume(n1_data, no_retirement, blocks, no_retirement_review, material_report=report)
    check(manager_status(missing) == "pending_review"
          and not missing["questions"][QUALIFICATION_KEY].get("conditional_answer_fields"),
          "Dropping the original proof fragment transferred retirement wording into a confirmed question")
    wrong_role_review = copy.deepcopy(review)
    wrong_role = next(row for row in wrong_role_review["items"] if row["item_id"] == retirement["item_id"])
    wrong_role["role_scope_status"] = "role_mismatch"
    wrong_role["findings"] = [*wrong_role["findings"], "role_scope_role_mismatch"]
    mismatched, _ = consume(n1_data, extracted, blocks, wrong_role_review, material_report=report)
    check(manager_status(mismatched) == "pending_review"
          and not mismatched["questions"][QUALIFICATION_KEY].get("conditional_answer_fields"),
          "A conflicting role claim retained the proof branch")
    roster = next(row for row in review["items"] if row["kind"] == "qualification_note"
                  and row.get("subject") == "项目人员" and {ref["page"] for ref in row["refs"]} == {34})
    no_roster = {**review, "items": [row for row in review["items"] if row["item_id"] != roster["item_id"]]}
    removed, _ = consume(n1_data, extracted, blocks, no_roster, material_report=report)
    check(all(row["kind"] != "personnel_roster" for row in removed["proof_routes"]),
          "The roster proof route survived after the source-indexed note was removed")
    ref, = roster["refs"]
    block = blocks[ref["block_id"]]
    start, end = ref["start_char"], ref["end_char"]
    removed_text = block["text"][:start] + " " * (end - start) + block["text"][end:]
    changed_blocks = {**blocks, block["block_id"]: {**block, "text": removed_text}}
    mismatch, _ = consume(n1_data, extracted, changed_blocks, review, material_report=report)
    check(mismatch["proof_routes"] == removed["proof_routes"],
          "The roster proof route trusted the prior review when its own native span was removed")
    return {"missing_retirement_requirement_selection": {"status": "detected", "affected_ids": retirement["requirement_ids"],
              "question_status": manager_status(missing)},
            "synthetic_wrong_role_review_status": {"status": "detected", "source_item": wrong_role["item_id"],
              "question_status": manager_status(mismatched)},
            "roster_note_removed_from_review_or_native_span": {"status": "detected", "source_item": roster["item_id"],
                                                                "mutations_executed_independently": 2}}


def independent_read(path, first, last, visual_review):
    sha256 = file_digest(path)
    source = {"source_id": "INDEPENDENT-TENDER", "role": "tender", "kind": "tender", "path": path,
              "title": path.stem, "locator": "file", "sha256": sha256, "provenance": "original", "synthetic": False}
    config = {"diagnostic_pdf_range": {"source_id": source["source_id"], "source_sha256": sha256,
              "first_page": first, "last_page": last}}
    reading_error = None
    try:
        parsed = read_documents(MemoryContext(), [source], config, ocr=None)
    except ReadingFailure as exc:
        if not exc.result:
            raise
        parsed, reading_error = exc.result, exc.code
    check(file_digest(path) == sha256, "Independent original changed during the audit")
    extracted = {"requirements": [], "window_results": []}
    n1_data = {"parsed": parsed, "manifest": {"sources": [{**source, "path": str(path)}]}}
    blocks, discovered, review = source_items(n1_data, extracted)
    personnel_sections = {row["section"] for row in discovered if row.get("subject")}
    scoped = [row for row in discovered if row.get("section") in personnel_sections]
    check(bool(scoped) and all(first <= ref["page"] <= last for row in scoped for ref in row["refs"]),
          "Independent sample yielded no native personnel clauses in the selected scope")
    output = None
    if reading_error is None:
        output, _ = consume(n1_data, extracted, blocks, review)
        check(manager_status(output) != "covered" and all(
            route["status"] != "has_candidates" for route in output["proof_routes"]),
            "A source-only reading became a confirmed downstream condition")
    visual = None
    if visual_review:
        evidence = json.loads(visual_review.read_bytes())
        renders = evidence["renders"]
        check(evidence["source_sha256"] == sha256 and set(map(int, renders)) == set(range(first, last + 1)),
              "Independent visual review references a different original or page range")
        for render in renders.values():
            image = visual_review.parent / render["path"]
            check(image.resolve().is_relative_to(visual_review.parent.resolve()) and file_digest(image) == render["sha256"],
                  "Independent visual evidence failed page image authentication")
        by_span = {digest(row["refs"]): row for row in scoped}
        notices = {row["item_id"]: row for row in output["role_scope_notices"]} if output else {}
        comparisons = []
        for reviewed in evidence["checks"]:
            refs = [{key: value for key, value in ref.items() if key != "locator"} for ref in reviewed["source_refs"]]
            observed = by_span.get(digest(refs))
            check(observed is not None and observed["text"] == reviewed["source_text"],
                  "A visually reviewed independent clause no longer matches a native source span")
            subjects = observed.get("subjects", [observed["subject"]] if observed.get("subject") else [])
            notice = notices.get(observed["item_id"])
            if subjects != reviewed["manual_subjects"] and output:
                check(notice is not None and notice["roles"] == reviewed["manual_subjects"]
                      and notice["native_refs"] == observed["refs"] and not notice["candidates"],
                      "Independent source assignment gap did not become a bounded scope notice")
            comparisons.append({"ordinal": reviewed["ordinal"], "manual_subjects": reviewed["manual_subjects"],
                                "observed_subjects": subjects, "source_item_id": observed["item_id"],
                                "scope_notice": notice is not None,
                                "status": "matched" if subjects == reviewed["manual_subjects"] else "role_assignment_gap"})
        visual = {"evidence_sha256": file_digest(visual_review), "page_png_sha256": {p: r["sha256"] for p, r in renders.items()},
                  "checks": comparisons}
    return {"original_sha256": sha256, "native_read_error": reading_error, "coverage": parsed["coverage"], "visual_review": visual,
            "source_item_counts": review["counts"], "source_item_digest": review["source_item_digest"],
            "personnel_source_items": scoped, "consumer_projection_with_no_model_selections": output,
            "scope": "independent_original_native_pdf_page_range_only"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("runtime", "plan", "baseline", "first-runtime", "independent-pdf", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--independent-review", type=Path)
    for key in ("run", "first-run"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--first-page", type=int, required=True)
    parser.add_argument("--last-page", type=int, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    local = Path(__file__).resolve().parents[1] / ".local"
    check(output.is_relative_to(local) and output.name.endswith(".private.local.json") and output.parent.is_dir()
          and not output.exists(), "Use a fresh private report path under the controlled directory")
    check(args.runtime.is_dir() and args.first_runtime.is_dir(), "The frozen runtime directory is missing")

    with ExitStack() as stack:
        for socket_owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            stack.enter_context(patch.object(socket_owner, name, deny_network))
        jq_store, first_store = LocalStore(args.runtime), LocalStore(args.first_runtime)
        state_files = [jq_store.run_dir(args.run) / "state.json", first_store.run_dir(args.first_run) / "state.json"]
        before = [file_digest(path) for path in state_files]
        state, first_state = jq_store.read_state(args.run), first_store.read_state(args.first_run)
        plan, baseline = (json.loads(path.read_bytes()) for path in (args.plan, args.baseline))
        n1_data, published, windows = authenticate(jq_store, plan, state)
        check(len(windows) == 59, "Expected 59 original request and response pairs")
        extracted, review = replay(n1_data, published, plan, state["execution_config"]["extraction"])
        blocks, discovered, recomputed = source_items(n1_data, extracted)
        check(review == recomputed, "Downstream review differs from the replayed production N2 review")
        queries = [row["requirement_id"] for row in baseline["material_report"]["proof_queries"]]
        jq_output, material = consume(n1_data, extracted, blocks, review, query_ids=queries)
        retirement, inventory = verify_jq(baseline, state, n1_data, published, jq_output, review)
        placement = project_issue_placement(jq_output)
        controls = verify_negative_controls(n1_data, extracted, blocks, discovered, review, retirement, material)
        controls["window_boundaries"] = verify_segmentation(plan, n1_data, extracted, blocks, discovered, review,
                                                             (jq_output, material))
        first_n1, first_n2 = historical_checkpoints(first_store, first_state)
        first_blocks, _, first_review = source_items(first_n1, first_n2)
        first_ids = {rid for item in first_review["items"] if item.get("subject") for rid in item["requirement_ids"]}
        first_output, first_material = consume(first_n1, first_n2, first_blocks, first_review, query_ids=first_ids)
        first_candidates = {row["requirement_id"]: row["candidate_group_ids"] for row in first_material["proof_queries"]}
        first_inventory = {key: len(first_n1["manifest"].get(key, [])) for key in ("material_records", "attachments", "facts")}
        first_candidate_assets = verify_first_candidate_assets(first_store.root, first_n1["manifest"], first_material)
        check(all(query["qualification_result"] == "not_determined" and query["project_assignment"] == "not_made"
                  for query in first_material["proof_queries"]), "Historic company inventory became proof of assignment")
        check(first_review["counts"]["by_source_status"] == {"covered": 15, "other_use_only": 1}
              and not first_output["proof_routes"] and not SCORING_KEYS & first_output["questions"].keys(),
              "The personnel handoff misapplied Jiuquan scoring or roster evidence to the inspection sample")
        first_question = first_output["questions"].get(QUALIFICATION_KEY, {})
        check("retirement_rehire" not in first_question.get("conditions", {}),
              "The inspection sample unexpectedly inherited the Jiuquan retirement clause")
        independent = independent_read(args.independent_pdf, args.first_page, args.last_page, args.independent_review)
        check([file_digest(path) for path in state_files] == before, "A historical state file changed")

    report = {"schema_version": "personnel-route-audit-v1", "external_requests": 0, "ocr_requests": 0,
              "formal_n3_executed": False, "historical_state_sha256": before,
              "jiuquan": {"run": args.run, "published_n2_sha256": digest(published), "replayed_n2_sha256": digest(extracted),
                           "baseline_sha256": file_digest(args.baseline), "authenticated_original_windows": windows,
                           "formal_node_statuses": baseline["formal_node_statuses"], "frozen_inventory": inventory,
                           "consumer_scope": "in_memory_projection_and_requirement_scoped_match",
                           "issue_placement": placement, **jq_output},
              "inspection": {"run": args.first_run, "published_n2_sha256": digest(first_n2),
                              "stored_n2_windows": len(first_n2["window_results"]), "source_item_counts": first_review["counts"],
                              "frozen_inventory": first_inventory, "candidate_groups_by_requirement": first_candidates,
                              "verified_candidate_assets": first_candidate_assets,
                              "consumer_scope": "authenticated_checkpoint_projection", **first_output},
              "independent": independent, "controls": controls}
    with output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
    print(json.dumps({"authenticated_original_windows": len(windows), "jiuquan_questions": sorted(jq_output["questions"]),
                      "jiuquan_proof_routes": len(jq_output["proof_routes"]),
                      "inspection_questions": sorted(first_output["questions"]),
                      "inspection_proof_routes": len(first_output["proof_routes"]),
                      "independent_read_error": independent["native_read_error"],
                      "controls": {key: row["status"] for key, row in controls.items()},
                      "report_sha256": file_digest(output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
