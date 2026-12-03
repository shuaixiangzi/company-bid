"""One explicit first purchase after a sealed tender OCR truncation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .. import material_deepseek_ocr as official
from ..provider import ProviderFailure
from ..runtime import ProviderBudgetLedgerError, call_budget_summary
from ..storage import StorageError, digest
from . import tender_ocr as current
from .db import Conflict, NotFound
from .tender_ocr_recovery import _capture_ref, _wires


CONFIG_KEY = "semi_finished_ocr_page_overrides"
_ERROR = "SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID"
_TRUNCATION = "MATERIAL_OCR_OUTPUT_INCOMPLETE"
_FIELDS = {"source_sha256", "page", "origin_run_id", "origin_call_id", "rotate_cw", "purpose"}
_CORRUPT = (Conflict, NotFound, StorageError, ProviderBudgetLedgerError, OSError, KeyError, TypeError,
            ValueError, ArithmeticError, official.MaterialDeepSeekOCRFailure)


def _require(condition):
    if not condition:
        raise ProviderFailure(_ERROR)


def _specs(value):
    _require(isinstance(value, list))
    normalized = []
    for row in value:
        _require(isinstance(row, dict) and set(row) == _FIELDS
                 and isinstance(row["source_sha256"], str) and current._SHA.fullmatch(row["source_sha256"])
                 and all(isinstance(row[key], str) and current._ID.fullmatch(row[key]) for key in ("origin_run_id", "origin_call_id"))
                 and type(row["page"]) is int and row["page"] > 0
                 and type(row["rotate_cw"]) is int and row["rotate_cw"] in (0, 90, 180, 270)
                 and row["purpose"] in ("rich_layout_recognition", "text_recognition")
                 and (row["rotate_cw"], row["purpose"]) != (0, "rich_layout_recognition"))
        normalized.append(dict(row))
    _require(len({(row["source_sha256"], row["page"]) for row in normalized}) == len(normalized))
    _require(len({(row["origin_run_id"], row["origin_call_id"]) for row in normalized}) == len(normalized))
    return sorted(normalized, key=lambda row: (row["source_sha256"], row["page"]))


def freeze_overrides(value, initial_input):
    """Validate only request shape and tender ownership before staging."""
    specs = _specs(value)
    manifest = initial_input["manifest"]
    allowed = {row["sha256"] for row in manifest["sources"] if manifest["source_roles"][row["source_id"]] == "tender"}
    _require(all(spec["source_sha256"] in allowed for spec in specs))
    return specs


def overrides_for_source(value, source_sha256):
    return {spec["page"]: spec for spec in _specs(value) if spec["source_sha256"] == source_sha256}


@dataclass(frozen=True)
class CertifiedOverride:
    spec: dict
    key: dict
    allowed_intent: dict
    evidence: dict


def _origin(store, claim, db, spec, page, source):
    run_id, call_id = spec["origin_run_id"], spec["origin_call_id"]
    origin, calls = db.semi_finished_ocr_recovery_origin(claim, run_id)
    state = store._load_snapshot(run_id, origin["state_ref"])
    config = state["execution_config"]["semi_finished_ocr"]
    _require(state["run_id"] == run_id and state["status"] == origin["status"] == "failed"
             and state["config_hash"] == origin["config_hash"] and state["initial_input_hash"] == origin["initial_input_hash"]
             and config in (current.ocr_configuration(), current.ocr_configuration(legacy=True)))
    initial = store.read_json(state["initial_input_ref"])
    _require(digest(initial) == state["initial_input_hash"] and freeze_overrides([spec], initial) == [spec])
    _require(not any((prior["source_sha256"], prior["page"]) == (spec["source_sha256"], spec["page"])
                     for prior in state["execution_config"].get(CONFIG_KEY, [])))
    ledger = state["call_budget"]
    call_budget_summary(ledger)
    reservations = [entry for entry in ledger["reservations"] if entry["call_id"] == call_id]
    dispatches = [entry for entry in calls if entry["call_id"] == call_id]
    _require(len(reservations) == len(dispatches) == 1)
    reservation, dispatch = reservations[0], dispatches[0]
    _require(dispatch["call_attempt"] == reservation["call_attempt"] == 1
             and dispatch["call_kind"] == reservation["call_kind"] == "ocr"
             and dispatch["node_key"] == reservation["node_key"] == "SEMI_FINISHED"
             and dispatch["node_attempt_id"] == reservation["node_attempt_id"]
             and dispatch["simulated"] is False and dispatch["standalone_conflict"] is False
             and dispatch["transport_status"] == "response_received" and dispatch["transport_started_at"] is not None
             and dispatch["transport_finished_at"] is not None and dispatch["transport_finished_at"] >= dispatch["transport_started_at"]
             and dispatch["estimated_upper_usd"] == Decimal(reservation["estimated_upper_usd"]) == current.PAGE_RESERVE
             and dispatch["settlement_status"] == reservation["settlement_status"] == "reserved_unknown_actual_cost")
    captures = [item for node in state["nodes"] if node["key"] == "SEMI_FINISHED"
                for attempt in node["attempts"] if attempt["attempt_id"] == reservation["node_attempt_id"]
                for item in attempt["captures"]]
    refs = {}
    for label in ("request", "response", "validation"):
        matches = [item for item in captures if item["name"] == label + "-" + call_id]
        _require(len(matches) == 1 and matches[0]["status"] == "captured" and matches[0]["hash"] == matches[0]["ref"]["sha256"])
        refs[label + "_ref"] = _capture_ref(matches[0]["ref"], run_id)
    response = store.read_json(refs["response_ref"])
    original_key = current._key(source, page, config)
    _require(original_key["source_sha256"] == spec["source_sha256"] and original_key["page"] == spec["page"]
             and dispatch["response_sha256"] in (None, response["raw_received_sha256"]))
    raw_anchor = {"run_id": run_id, "call_id": call_id, "response_sha256": response["raw_received_sha256"], **refs}
    try:
        request, raw_ref, payload, validation, width, height = _wires(store, raw_anchor, original_key, page.png, config)
    except ProviderFailure:
        raise ProviderFailure(_ERROR) from None
    _require(response["response"] == payload and request["body_sha256"] == reservation["input_hash"]
             and validation["http_status"] == 200
             and validation["validation_status"] == "failed" and validation["error_code"] == _TRUNCATION
             and validation["raw_response_available"] is True and validation["fee_pages"] == 1
             and validation["automatic_retry"] is False and validation["local_fallback"] is False
             and payload["page_count"] == 1 and len(payload["pages"]) == 1
             and payload["pages"][0]["index"] == 0 and payload["pages"][0]["finish_reason"] == "length")
    try:
        official.parse_response(payload, width=width, height=height, image_sha256=original_key["rendered_png_sha256"],
                                identity=current._identity(original_key), options=config["adapter"], call_id=call_id,
                                operation=current._OPERATION)
    except official.MaterialDeepSeekOCRFailure as exc:
        _require(exc.code == _TRUNCATION)
    else:
        raise ProviderFailure(_ERROR)
    old_receipt, intent_path, _ = current._paths(store, original_key, False)
    expected_intent = {"schema_version": current._INTENT, "key": original_key, "run_id": run_id, "call_id": call_id,
                       "simulated": False, "input_hash": reservation["input_hash"]}
    _require(not old_receipt.exists() and current._json(intent_path.read_bytes()) == expected_intent)
    return expected_intent, {**raw_anchor, "original_key": original_key, "origin_state_sha256": origin["state_ref"]["sha256"],
                             "request_body_sha256": request["body_sha256"], "response_raw_ref": raw_ref,
                             "ledger_table": "provider_call_attempts", "standalone_same_call_id_count": 0,
                             "ledger_reserved_usd": str(dispatch["estimated_upper_usd"]),
                             "transport_started_at": dispatch["transport_started_at"].isoformat(),
                             "transport_finished_at": dispatch["transport_finished_at"].isoformat(),
                             "http_status": 200, "origin_error_code": _TRUNCATION, "finish_reason": "length"}


def _renders(path, pages, guard, *, rotations=None):
    with current.pdf_pages(path, guard, render=pages, rotations=rotations) as (total, candidates):
        _require(max(pages) <= total)
        results = {}
        for page in candidates:
            if page.number in pages:
                _require(page.image_only and page.png is not None)
                results[page.number] = page
                if len(results) == len(pages):
                    break
    _require(set(results) == pages)
    return results


def certify_overrides(ctx, tender_rows, guard):
    """Certify every selected input and spend guard before the first OCR request."""
    active = None
    try:
        specs = _specs(ctx.execution_config.get(CONFIG_KEY, []))
        if not specs:
            return {}
        store = ctx.executor.store
        quota = getattr(store, "quota", None)
        _require(ctx.execution_config.get("platform_model_backend") == "deepseek" and quota is not None
                 and getattr(store, "ocr_transport", None) is None)
        sources = {row["sha256"]: row for row in tender_rows if row["role"] == "tender"}
        by_source = defaultdict(list)
        for spec in specs:
            by_source[spec["source_sha256"]].append(spec)
        certified = {}
        for sha, group in by_source.items():
            active = group[0]
            source = sources[sha]
            path = current._verify_source(source, store)
            selected = {spec["page"] for spec in group}
            originals = _renders(path, selected, guard)
            rotations = {spec["page"]: spec["rotate_cw"] for spec in group if spec["rotate_cw"] != 0}
            rotated = _renders(path, set(rotations), guard, rotations=rotations) if rotations else {}
            for spec in group:
                guard()
                active = spec
                page = spec["page"]
                old_intent, proof = _origin(store, quota.claim, quota.db, spec, originals[page], source)
                config = current.ocr_configuration(purpose=spec["purpose"])
                target = rotated.get(page, originals[page])
                key = current._key(source, target, config)
                _require(key != old_intent["key"])
                receipt, intent_path, lock_path = current._paths(store, key, False)
                with current._page_lock(current._source_page_lock(store, key), guard), current._page_lock(lock_path, guard):
                    current._check_cross_version_intents(store, key, allowed_intent=old_intent)
                    current._override_cache_state(ctx, receipt, intent_path, key, target.png, config)
                certified[(sha, page)] = CertifiedOverride(spec, key, old_intent, {**spec, **proof, "override_key": key})
            current._verify_source(source, store)
            active = None
        guard()
        record = ctx.capture("semi-finished-ocr-page-overrides", {"pages": [value.evidence for value in certified.values()]})
        if record["status"] != "captured":
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_DIAGNOSTICS_REQUIRED")
        return certified
    except (ProviderFailure, *_CORRUPT) as exc:
        code = getattr(exc, "code", _ERROR) if isinstance(exc, ProviderFailure) else _ERROR
        ctx.capture("semi-finished-ocr-page-overrides-rejected", {"page_override": active, "error_code": code}, partial=True)
        if code == "SEMI_FINISHED_TENDER_OCR_ALREADY_ATTEMPTED":
            code = "SEMI_FINISHED_TENDER_OCR_FAILED"
        raise ProviderFailure(code) from None
