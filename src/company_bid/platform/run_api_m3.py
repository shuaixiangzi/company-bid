"""Authorized pre-writing commands and the result preview used by the UI."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re
from threading import Lock

from fastapi import Depends, Request
from pydantic import Field, JsonValue, model_validator

from ..deepseek_pricing import (
    DEEPSEEK_PRICING_SOURCE,
    OCR_PAGE_PRICE_CNY,
    legacy_usd_to_peak_cny,
    recalculate_run_cny,
)
from ..project_review import UPLOAD_ALIAS
from ..provider import ProviderFailure
from ..storage import ArtifactIntegrityError
from .api import (CommandKey, OpaqueID, RequestBody, Revision, _DELIVERY_NAMES, _artifact_view,
                  _command_fingerprint, _problem, _run_result, delivery_name)
from .db import Conflict
from .engine import PRE_WRITING
from .store import SnapshotStore


_PRIORITY_CACHE_LOCK = Lock()
_PRIORITY_CACHE: OrderedDict[tuple[str, str, str, int], dict] = OrderedDict()
_PRIORITY_CACHE_LIMIT = 64


def _cached_priority_details(store, issues_ref: dict) -> dict:
    from .semi_finished_checklist import extract_priority_details

    key = (
        str(getattr(store, "root", "")),
        str(issues_ref.get("path") or ""),
        str(issues_ref.get("sha256") or ""),
        int(issues_ref.get("size_bytes") or 0),
    )
    with _PRIORITY_CACHE_LOCK:
        cached = _PRIORITY_CACHE.get(key)
        if cached is not None:
            _PRIORITY_CACHE.move_to_end(key)
            return deepcopy(cached)
    details = extract_priority_details(store.read_bytes(issues_ref))
    with _PRIORITY_CACHE_LOCK:
        _PRIORITY_CACHE[key] = deepcopy(details)
        while len(_PRIORITY_CACHE) > _PRIORITY_CACHE_LIMIT:
            _PRIORITY_CACHE.popitem(last=False)
    return details


class PreWritingSubmission(RequestBody):
    expected_revision: Revision | None = None
    questions_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    skip: bool = Field(default=False, strict=True)
    answers: dict[str, JsonValue] = Field(default_factory=dict, max_length=35)
    payment_proof_input_id: OpaqueID | None = None

    @model_validator(mode="after")
    def selection(self):
        if self.skip and (self.answers or self.payment_proof_input_id) or not self.skip and not self.answers:
            raise ValueError("Choose skip or submit at least one answer.")
        return self


def _snapshot(db, engine, row):
    return SnapshotStore(engine.store.root, db)._load_snapshot(row["run_id"], row["state_ref"])


def _require_pre_writing(db, engine, row):
    if (row["status"] != "paused_debug" or row["pause_after"] != "N3" or row["cursor"] != 4 or
            _snapshot(db, engine, row)["execution_config"].get(PRE_WRITING) is not True):
        raise Conflict("Writing review is not available for this run.")


def register_pre_writing(app, db, engine, library, current_user, owned_project):
    @app.get("/projects/{project_id}/runs/{run_id}/pre-writing-questions")
    def questions(project_id: OpaqueID, run_id: OpaqueID, actor: dict = Depends(current_user)):
        parent = db.get_run(actor["user_id"], project_id, run_id)
        _require_pre_writing(db, engine, parent)
        return {**engine.pre_writing_questions(run_id), "revision": parent["revision"]}

    @app.post("/projects/{project_id}/runs/{run_id}/pre-writing-answers", status_code=201)
    def submit(request: Request, project_id: OpaqueID, run_id: OpaqueID, body: PreWritingSubmission,
               key: CommandKey, actor: dict = Depends(current_user)):
        owned_project(project_id, actor)
        actor_id = actor["user_id"]
        parent = db.get_run(actor_id, project_id, run_id)
        request_hash = _command_fingerprint("pre_writing_submit", body, run_id)
        replay = db.command_replay(actor_id, project_id, key, request_hash)
        if replay is not None:
            return _run_result(request, replay)
        _require_pre_writing(db, engine, parent)
        revision = parent["revision"]
        if body.expected_revision is not None and body.expected_revision != revision:
            raise Conflict("The pre-writing review has changed.")
        if body.questions_sha256 is not None and body.questions_sha256 != engine.pre_writing_questions(run_id)["questions_sha256"]:
            raise Conflict("The pre-writing review has changed.")
        if body.skip:
            staged = engine.stage_fork(run_id, "N4")
        else:
            answers = dict(body.answers)
            proof_path = None
            proof_sha256 = None
            if body.payment_proof_input_id:
                proof = library.get_input(actor_id, project_id, body.payment_proof_input_id, purpose="supplement")
                payment = answers.get("payment_evidence")
                if not isinstance(payment, dict) or payment.get("source_ref") != UPLOAD_ALIAS:
                    return _problem(422, "PROJECT_PAYMENT_UPLOAD_UNBOUND")
                if proof["format"] not in {"png", "jpg", "jpeg"}:
                    return _problem(422, "PROJECT_PAYMENT_IMAGE_INVALID")
                proof_path = proof["path"]
                proof_sha256 = proof["sha256"]
            try:
                staged = engine.stage_answered(run_id, reviewer=actor["username"], answers=answers,
                                              payment_proof=proof_path, payment_proof_sha256=proof_sha256)
            except ProviderFailure as exc:
                return _problem(422, exc.code)
        trace_id, span_id = getattr(request.state, "trace_ids", (None, None))
        return _run_result(request, db.create_run(actor_id, project_id, key, request_hash, state_ref=staged.state_ref,
            state=staged.state, expected_revision=revision, require_pre_writing=True,
            extra_input_ids=(body.payment_proof_input_id,) if body.payment_proof_input_id else (),
            trace_id=trace_id, span_id=span_id))


_L1_ITEM_FIELDS = frozenset({"title", "display_id", "display_ids", "action_display_ids", "contact", "next_steps",
                             "destinations", "action", "risk_type", "status", "section_titles", "locations", "reason"})


def _l1_sections(summary):
    return [{"key": group["key"], "title": group["title"], "items": [
        {key: value for key, value in item.items() if key in _L1_ITEM_FIELDS}
        for item in group["items"]]} for group in summary["sections"]]


def _recorded_capture(store, run_id, capture):
    ref = capture.get("ref") or {}
    if (not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or
            capture.get("hash") != ref.get("sha256") or
            not re.fullmatch(rf"runs/{run_id}/artifacts/[0-9a-f]{{32}}-capture\.json", ref["path"])):
        return None
    try:
        return store.read_json(ref)
    except ArtifactIntegrityError:
        return None


def _ocr_fee_receipt(store, run_id, capture, call):
    """Read only the frozen billing fields of a returned, non-simulated dispatch."""
    if not capture or call["transport_status"] != "response_received":
        return None
    receipt = _recorded_capture(store, run_id, capture)
    try:
        billing = receipt["billing"]
        pages = billing["provider_returned_pages"]
        fee = Decimal(billing["official_page_fee_estimate_cny"])
        if (receipt["call_id"] == call["call_id"] and receipt["http_status"] == 200 and
                billing["fee_status"] == "estimated_returned_pages" and type(pages) is int and pages == 1
                and fee.is_finite() and fee >= 0):
            return pages, fee
    except (KeyError, TypeError, InvalidOperation):
        pass
    return None


def _historical_ocr_location(store, snapshot):
    """Recover a pre-milestone failure locator from the last attempt and its frozen input."""
    from .tender_ocr import ocr_source_title

    attempts = snapshot["nodes"][-1]["attempts"]
    if not attempts:
        return {}
    capture = next((c for c in reversed(attempts[-1].get("captures", []))
                    if c["name"] == "semi-finished-tender-ocr-error" and c["status"] in {"partial", "captured"}), None)
    if not capture:
        return {}
    error = _recorded_capture(store, snapshot["run_id"], capture)
    if not isinstance(error, dict) or type(error.get("page")) is not int or error["page"] <= 0:
        return {}
    try:
        sources = store.read_json(snapshot["initial_input_ref"])["manifest"]["sources"]
        for source in sources:
            if source["source_id"] == error["source_id"] and source["sha256"] == error["source_sha256"]:
                return {"ocr_source_title": ocr_source_title(source), "ocr_page": error["page"]}
    except (ArtifactIntegrityError, KeyError, TypeError):
        pass
    return {}


def _failure_costs(db, store, actor_id, row, snapshot, progress):
    sdk, calls, model_calls = db.semi_finished_cost_records(actor_id, row["project_id"], row["run_id"])
    captures = {(attempt["attempt_id"], c["name"]): c for node in snapshot["nodes"] if node["key"] == "SEMI_FINISHED"
                for attempt in node["attempts"] for c in attempt.get("captures", [])
                if c["status"] == "captured" and c["name"].startswith("response-")}
    pages = unresolved = 0
    cny = reserve = Decimal(0)
    for call in calls:
        reserve += call["estimated_upper_usd"]
        capture = captures.get((call["node_attempt_id"], "response-" + call["call_id"]))
        charge = _ocr_fee_receipt(store, row["run_id"], capture, call)
        if charge is None:
            unresolved += 1
        else:
            pages += charge[0]
            cny += charge[1]
    # A historical model event without a settlement cannot substantiate a zero charge.
    model = sdk["settled_usd"] if sdk else 0
    if not sdk and (progress or {}).get("counts", {}).get("model_calls"):
        model = None
    classified = None
    if model_calls:
        if all(call["settlement_status"] == "known_usage_cost_estimate"
               and call["known_usage_cost_estimate_usd"] is not None for call in model_calls):
            classified = sum((Decimal(str(call["known_usage_cost_estimate_usd"])) for call in model_calls), Decimal(0))
        model = None if model is None or classified is None else model + classified
    recalc = recalculate_run_cny(store.root, row["run_id"], snapshot)
    ocr_reserved_cny = OCR_PAGE_PRICE_CNY * len(calls)
    if recalc is not None and model is not None:
        model_cny = Decimal(recalc["known_usage_cost_cny"])
        model_peak_cny = Decimal(recalc["peak_list_cost_cny"])
        off_peak_saved_cny = Decimal(recalc["off_peak_saved_cny"])
        cache_saved_cny = Decimal(recalc["cache_saved_cny"])
        peak_calls = recalc["peak_calls"]
        off_peak_calls = recalc["off_peak_calls"]
        pricing_basis = recalc["pricing_basis"]
        if model_calls:
            classified_cny = legacy_usd_to_peak_cny(classified) or Decimal(0)
            model_cny += classified_cny
            model_peak_cny += classified_cny
            pricing_basis += "+classification_legacy_peak_conversion"
    elif model is not None:
        model_cny = legacy_usd_to_peak_cny(model) or Decimal(0)
        model_peak_cny = model_cny
        off_peak_saved_cny = Decimal(0)
        cache_saved_cny = Decimal(0)
        peak_calls = off_peak_calls = 0
        pricing_basis = "deepseek_official_cny_zero" if model_cny == 0 else "legacy_peak_conversion"
        if model_calls:
            pricing_basis += "+classification_legacy_peak_conversion"
    else:
        model_cny = model_peak_cny = off_peak_saved_cny = cache_saved_cny = None
        peak_calls = off_peak_calls = 0
        pricing_basis = "unsettled"
    total_settled_cny = (model_cny + cny) if model_cny is not None else None
    return {
        "currency": "CNY",
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
        "pricing_basis": pricing_basis,
        "model_settled_usd": str(model) if model is not None else None,
        "model_settled_cny": str(model_cny) if model_cny is not None else None,
        "model_peak_cny": str(model_peak_cny) if model_peak_cny is not None else None,
        "off_peak_saved_cny": str(off_peak_saved_cny) if off_peak_saved_cny is not None else None,
        "cache_saved_cny": str(cache_saved_cny) if cache_saved_cny is not None else None,
        "peak_calls": peak_calls,
        "off_peak_calls": off_peak_calls,
        "ocr_billed_pages": pages,
        "ocr_estimated_cny": str(cny),
        "ocr_reserved_cny": str(ocr_reserved_cny),
        "ocr_reserved_usd": str(reserve),
        "ocr_unconfirmed_calls": unresolved,
        "total_settled_cny": str(total_settled_cny) if total_settled_cny is not None else None,
    }


def result_view(db, engine, actor_id, row) -> dict:
    """Expose the published L1 projection, and only owner-visible timing metadata."""
    snapshot = _snapshot(db, engine, row)
    pipeline = snapshot["execution_config"].get("pipeline")
    timeline = []
    for node in snapshot["nodes"]:
        attempts = node["attempts"]
        attempt = attempts[-1] if attempts else {}
        timeline.append({"node_key": node["key"], "status": node["status"],
                         "started_at": attempt.get("started_at"), "ended_at": attempt.get("ended_at"),
                         "duration_ms": attempt.get("duration_ms"), "attempt_count": len(attempts),
                         "error_code": attempt.get("error_code"), "reused": bool(node.get("reused_from_run_id"))})
    warnings = [item["error_code"] for item in timeline if item["error_code"]]
    result = {"node_timeline": timeline, "warnings": warnings,
              "duration_ms": sum(attempt.get("duration_ms") or 0 for node in snapshot["nodes"]
                                 for attempt in node["attempts"]),
              "pause_reason": ("pre_writing_review" if row["status"] == "paused_debug" and row["pause_after"] == "N3"
                               and snapshot["execution_config"].get(PRE_WRITING) is True else None)}
    if pipeline == "semi_finished_agent":
        from .semi_finished_progress import read_live_progress

        write_scope = snapshot["execution_config"].get("write_scope") or "business_only"
        result["write_scope"] = write_scope
        result["semi_finished_progress"] = read_live_progress(
            engine.store.root, row["run_id"], snapshot, status=row["status"]
        )
        if row["status"] == "failed":
            progress = result["semi_finished_progress"]
            if (row["error_code"] or "").startswith("SEMI_FINISHED_TENDER_OCR") and not progress.get("ocr_page"):
                progress.update(_historical_ocr_location(engine.store, snapshot))
            result["semi_finished_costs"] = _failure_costs(
                db, engine.store, actor_id, row, snapshot, progress
            )
        if row["status"] in {"failed", "cancelled", "succeeded"}:
            from .semi_finished_runner import locate_republishable_draft

            draft_info = locate_republishable_draft(engine.store.root, snapshot)
            result["semi_finished_republish_available"] = draft_info is not None
            if draft_info is not None:
                result["semi_finished_republish_draft"] = {
                    "bid_chapters": draft_info["bid_chapters"],
                    "issues_chapters": draft_info["issues_chapters"],
                }
    if row["status"] != "succeeded" or pipeline not in {"automatic", "semi_finished_agent"}:
        return result
    node_output = engine.store.read_json(snapshot["nodes"][-1]["output_ref"])["data"]
    files = [{**_artifact_view(file), "filename": delivery_name(file["role"], pipeline),
              "download_url": f"/projects/{row['project_id']}/runs/{row['run_id']}/artifacts/{file['artifact_id']}"}
             for file in db.list_artifacts(actor_id, row["project_id"], row["run_id"]) if file["role"] in _DELIVERY_NAMES]
    if pipeline == "semi_finished_agent":
        summary = node_output["semi_finished_summary"]
        fields = ("guardrail_status", "guardrail_warnings", "published_via", "republished_from_run_id",
                  "confirmation_applied", "priority_counts", "elapsed_seconds", "estimated_cost_usd", "version",
                  "provider_calls", "ocr_calls", "claim_review_calls", "known_usage_calls", "unknown_usage_calls",
                  "unread_supplement_count", "currency", "pricing_source", "pricing_basis",
                  "estimated_cost_cny", "known_usage_cost_cny", "peak_list_cost_cny",
                  "off_peak_saved_cny", "cache_saved_cny", "peak_calls", "off_peak_calls",
                  "cache_hit_tokens", "cache_miss_tokens", "output_tokens",
                  "ocr_page_fee_estimate_cny", "total_cost_cny", "write_scope")
        projected = {**{k: summary[k] for k in fields if k in summary},
                     "model_calls": summary["provider_calls"], "files": files}
        if isinstance(raw_delivery := summary.get("bid_delivery"), dict):
            projected["bid_delivery"] = {
                k: raw_delivery[k]
                for k in ("status", "refresh_error_reason", "toc_refresh_pending", "toc_entry_count")
                if k in raw_delivery
            }
        projected.setdefault("write_scope", write_scope)
        ocr_cny = Decimal(str(summary.get("ocr_page_fee_estimate_cny") or "0"))
        if projected.get("estimated_cost_cny") is None:
            recalc = recalculate_run_cny(engine.store.root, row["run_id"], snapshot)
            if recalc is not None:
                est_cny = Decimal(recalc["known_usage_cost_cny"])
                projected.update({
                    "currency": "CNY",
                    "pricing_source": recalc["pricing_source"],
                    "pricing_basis": recalc["pricing_basis"],
                    "estimated_cost_cny": round(float(est_cny), 9),
                    "known_usage_cost_cny": round(float(est_cny), 9),
                    "peak_list_cost_cny": round(float(Decimal(recalc["peak_list_cost_cny"])), 9),
                    "off_peak_saved_cny": round(float(Decimal(recalc["off_peak_saved_cny"])), 9),
                    "cache_saved_cny": round(float(Decimal(recalc["cache_saved_cny"])), 9),
                    "peak_calls": recalc["peak_calls"],
                    "off_peak_calls": recalc["off_peak_calls"],
                    "cache_hit_tokens": recalc["cache_hit_tokens"],
                    "cache_miss_tokens": recalc["cache_miss_tokens"],
                    "output_tokens": recalc["output_tokens"],
                    "ocr_page_fee_estimate_cny": str(ocr_cny),
                    "total_cost_cny": round(float(est_cny + ocr_cny), 9),
                })
            else:
                est_cny = legacy_usd_to_peak_cny(summary.get("estimated_cost_usd", 0)) or Decimal(0)
                projected.update({
                    "currency": "CNY",
                    "pricing_source": DEEPSEEK_PRICING_SOURCE,
                    "pricing_basis": "deepseek_official_cny_zero" if est_cny == 0 else "legacy_peak_conversion",
                    "estimated_cost_cny": round(float(est_cny), 9),
                    "known_usage_cost_cny": round(float(est_cny), 9),
                    "peak_list_cost_cny": round(float(est_cny), 9),
                    "off_peak_saved_cny": 0,
                    "cache_saved_cny": 0,
                    "peak_calls": 0,
                    "off_peak_calls": 0,
                    "ocr_page_fee_estimate_cny": str(ocr_cny),
                    "total_cost_cny": round(float(est_cny + ocr_cny), 9),
                })
        issues_ref = (node_output.get("files") or {}).get("issues_docx")
        if issues_ref is not None:
            try:
                details = _cached_priority_details(engine.store, issues_ref)
                projected["priority_details"] = details
                projected["priority_counts"] = details["counts"]
            except Exception:
                pass
        result["semi_finished_summary"] = projected
        return result
    index = engine.store.read_json(node_output["review_document_index"]["ref"])
    if index.get("mode") != "layered":
        raise ArtifactIntegrityError("The published checklist is missing its layered index.")
    summary = index["operator_summary"]
    result.update(warnings=[*warnings, *node_output["warnings"]],
                  generation_mode=node_output["generation_mode"],
                  l1_summary={"schema_version": summary["schema_version"], "sections": _l1_sections(summary),
                              "high_risk_count": sum(item.get("bucket") == "risk" for item in index["findings"]),
                              "audit_scope_status": summary["audit_scope_status"],
                              "issue_ids": [item["display_id"] for item in index["issues"]], "files": files})
    return result
