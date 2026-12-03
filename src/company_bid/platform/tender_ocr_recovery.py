"""Authenticate an explicitly selected sealed, paid tender OCR origin."""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import re

from .. import material_deepseek_ocr as official
from ..material_ocr_quality import MaterialOCRQualityFailure
from ..provider import ProviderFailure
from ..runtime import call_budget_summary, ProviderBudgetLedgerError
from ..storage import digest, StorageError
from . import tender_ocr as current
from .db import Conflict, NotFound


CONFIG_KEY = "semi_finished_ocr_recovery"
RECEIPT_SCHEMA = "bid.tender-ocr-recovery.v1"
_COORDINATE_FAILURE = "MATERIAL_OCR_COORDINATES_INVALID"
_ERROR = "SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"


def _require(test):
    if not test:
        raise ProviderFailure(_ERROR)


def freeze_origin(value, initial_input):
    if (not isinstance(value, dict) or set(value) != {"origin_run_id", "source_sha256"}
            or not isinstance(value["origin_run_id"], str) or not current._ID.fullmatch(value["origin_run_id"])
            or not isinstance(value["source_sha256"], str) or not current._SHA.fullmatch(value["source_sha256"])):
        raise ProviderFailure(_ERROR)
    manifest = initial_input["manifest"]
    _require(any(row["sha256"] == value["source_sha256"] and manifest["source_roles"][row["source_id"]] == "tender"
                 for row in manifest["sources"]))
    return dict(value)


def _capture_ref(ref, run_id):
    _require(re.fullmatch(rf"runs/{run_id}/artifacts/[0-9a-f]{{32}}-capture\.json", ref["path"]))
    return ref


def _wires(store, receipt, legacy_key, png, legacy_config):
    origin, call = receipt["run_id"], receipt["call_id"]
    _require(current._ID.fullmatch(origin) and current._ID.fullmatch(call))
    request, response, validation = [store.read_json(_capture_ref(receipt[kind + "_ref"], origin))
                                     for kind in ("request", "response", "validation")]
    old_options = legacy_config["adapter"]
    body, media_type = official.multipart(png, legacy_key["rendered_png_sha256"], old_options["purpose"])
    body_sha256 = sha256(body).hexdigest()
    width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    body_ref = request["request_body_ref"]
    _require(request["call_id"] == response["call_id"] == validation["call_id"] == call
             and request["operation"] == current._OPERATION and request["endpoint"] == official.ENDPOINT
             and request["purpose"] == old_options["purpose"]
             and request["purchase_key"] == digest(legacy_key) and request["body_sha256"] == body_sha256
             and request["identity"] == current._identity(legacy_key) and request["image_sha256"] == legacy_key["rendered_png_sha256"]
             and request["image_dimensions"] == [width, height] and request["expected_pages"] == 1
             and request["automatic_retry"] is False and request["local_fallback"] is False
             and request["engine_fingerprint"] == old_options["expected_engine_fingerprint"]
             and re.fullmatch(rf"runs/{origin}/artifacts/[0-9a-f]{{32}}-ocr-request-body\.bin", body_ref["path"])
             and body_ref["media_type"] == media_type and store.read_bytes(body_ref) == body)
    raw_ref = response["raw_response_ref"]
    _require(re.fullmatch(rf"runs/{origin}/artifacts/[0-9a-f]{{32}}-ocr-response-raw-{call}\.bin", raw_ref["path"])
             and 0 < raw_ref["size_bytes"] <= official.MAX_RESPONSE_BYTES
             and raw_ref["sha256"] == response["raw_received_sha256"] == receipt["response_sha256"]
             and response["http_status"] == 200 and response["raw_capture_status"] == "captured")
    raw = store.read_bytes(raw_ref)
    payload = current._json(raw)
    billing = response["billing"]
    _require(official.returned_billable_pages(200, payload, old_options["purpose"]) == 1
             and billing["provider_returned_pages"] == 1 and billing["fee_status"] == "estimated_returned_pages"
             and Decimal(billing["official_page_fee_estimate_cny"]) == official.PAGE_PRICE_CNY
             and Decimal(billing["reserve_usd_retained"]) == current.PAGE_RESERVE)
    return request, raw_ref, payload, validation, width, height


def authenticate_receipt(store, receipt, key, png, config, *, verify_text_hash=True):
    """Reproduce both historical validation and the separately bound current result."""
    try:
        legacy_config = current.ocr_configuration(legacy=True)
        legacy_key = {**key, "engine_fingerprint_sha256": legacy_config["engine_fingerprint_sha256"]}
        _require(receipt["schema_version"] == RECEIPT_SCHEMA and receipt["key"] == key and receipt["legacy_key"] == legacy_key
                 and receipt["simulated"] is False and config == current.ocr_configuration()
                 and sha256(png).hexdigest() == key["rendered_png_sha256"])
        _request, raw_ref, payload, validation, width, height = _wires(store, receipt, legacy_key, png, legacy_config)
        call_id = receipt["call_id"]
        hints = {"width": width, "height": height, "image_sha256": key["rendered_png_sha256"],
                 "identity": current._identity(legacy_key), "options": legacy_config["adapter"], "call_id": call_id}
        original_text = None
        try:
            old = official.parse_response(payload, **hints)
        except MaterialOCRQualityFailure as error:
            _require(error.code == _COORDINATE_FAILURE == validation.get("error_code") == receipt["origin_error_code"]
                     and validation["validation_status"] == receipt["origin_validation_status"] == "failed"
                     and validation["details"] == error.details and validation["http_status"] == 200
                     and validation["raw_response_available"] is True and validation["fee_pages"] == 1
                     and validation["automatic_retry"] is False and validation["local_fallback"] is False)
        else:
            accepted = validation["validated_output"]
            original_text = current._ocr_text(old)
            _require(validation["validation_status"] == receipt["origin_validation_status"] == "passed"
                     and receipt["origin_error_code"] is None
                     and validation["validated_output_hash"] == digest(accepted) and accepted["call_id"] == call_id
                     and accepted["actual_external_call"] is True and accepted["response_raw_ref"] == raw_ref
                     and accepted["response_raw_sha256"] == receipt["response_sha256"]
                     and accepted["image_sha256"] == legacy_key["rendered_png_sha256"]
                     and accepted["tender_ocr_response"] == original_text)
        hints.update(identity=current._identity(key), options=config["adapter"])
        new = official.parse_response(payload, operation=current._OPERATION, **hints)
        text = current._ocr_text(new)
        _require(original_text is None or original_text == text)
        if verify_text_hash:
            _require(receipt["text_sha256"] == digest(text))
        return text
    except (StorageError, OSError, KeyError, TypeError, ValueError, ArithmeticError,
            official.MaterialDeepSeekOCRFailure, MaterialOCRQualityFailure):
        raise ProviderFailure(_ERROR) from None


def _origin_entries(ctx, row):
    store = ctx.executor.store
    selected = ctx.execution_config[CONFIG_KEY]
    run_id = selected["origin_run_id"]
    quota = getattr(store, "quota", None)
    _require(quota is not None and selected["source_sha256"] == row["sha256"])
    origin, calls = quota.db.semi_finished_ocr_recovery_origin(quota.claim, run_id)
    state = store._load_snapshot(run_id, origin["state_ref"])
    _require(state["run_id"] == run_id and state["status"] == origin["status"]
             and state["config_hash"] == origin["config_hash"] and state["initial_input_hash"] == origin["initial_input_hash"]
             and state["execution_config"]["semi_finished_ocr"] == current.ocr_configuration(legacy=True))
    initial = store.read_json(state["initial_input_ref"])
    _require(digest(initial) == state["initial_input_hash"] and freeze_origin(selected, initial) == selected)
    budget = state["call_budget"]
    call_budget_summary(budget)
    reservations = {r["call_id"]: r for r in budget["reservations"]}
    _require(bool(calls) and len(reservations) == len(calls) == len(budget["reservations"]) and set(reservations) == {c["call_id"] for c in calls})
    attempts = {attempt["attempt_id"]: attempt for node in state["nodes"] if node["key"] == "SEMI_FINISHED"
                for attempt in node["attempts"]}
    entries = {}
    for dispatch in calls:
        call = dispatch["call_id"]
        reservation = reservations[call]
        _require(dispatch["call_attempt"] == reservation["call_attempt"] == 1
                 and dispatch["call_kind"] == reservation["call_kind"] == "ocr"
                 and dispatch["node_key"] == reservation["node_key"] == "SEMI_FINISHED"
                 and dispatch["node_attempt_id"] == reservation["node_attempt_id"]
                 and dispatch["estimated_upper_usd"] == Decimal(reservation["estimated_upper_usd"]) == current.PAGE_RESERVE
                 and dispatch["simulated"] is False and dispatch["transport_status"] == "response_received"
                 and dispatch["transport_started_at"] is not None and dispatch["transport_finished_at"] is not None
                 and dispatch["transport_finished_at"] >= dispatch["transport_started_at"]
                 and dispatch["settlement_status"] == reservation["settlement_status"] == "reserved_unknown_actual_cost")
        refs = {}
        for kind in ("request", "response", "validation"):
            saved = [item for item in attempts[dispatch["node_attempt_id"]]["captures"]
                     if item["name"] == kind + "-" + call and item["status"] == "captured"]
            _require(len(saved) == 1 and saved[0]["ref"]["sha256"] == saved[0]["hash"])
            refs[kind + "_ref"] = _capture_ref(saved[0]["ref"], run_id)
        request = store.read_json(refs["request_ref"])
        response = store.read_json(refs["response_ref"])
        validation = store.read_json(refs["validation_ref"])
        identity = request["identity"]
        page = identity["page"]
        _require(type(page) is int and page > 0 and page not in entries and identity["source_sha256"] == row["sha256"]
                 and request["body_sha256"] == reservation["input_hash"]
                 and dispatch["response_sha256"] in {None, response["raw_received_sha256"]})
        legacy_key = {name: identity[name] for name in ("source_sha256", "page", "rendered_png_sha256", "engine_fingerprint_sha256")}
        _cache, intent_path, _lock = current._paths(store, legacy_key, False)
        intent = current._json(intent_path.read_bytes())
        _require(intent == {"schema_version": current._INTENT, "key": legacy_key, "run_id": run_id, "call_id": call,
                            "simulated": False, "input_hash": reservation["input_hash"]})
        entries[page] = {"schema_version": RECEIPT_SCHEMA, "legacy_key": legacy_key, "run_id": run_id, "call_id": call,
                         "response_sha256": response["raw_received_sha256"], "origin_validation_status": validation["validation_status"],
                         "origin_error_code": validation.get("error_code"),
                         "origin_dispatch": {"started_at": dispatch["transport_started_at"].isoformat(),
                                             "finished_at": dispatch["transport_finished_at"].isoformat(),
                                             "status": dispatch["transport_status"], "call_attempt": dispatch["call_attempt"],
                                             "reserved_usd": str(dispatch["estimated_upper_usd"]),
                                             "settlement_status": dispatch["settlement_status"]},
                         "origin_state_sha256": origin["state_ref"]["sha256"], "simulated": False, **refs}
    return entries


def certify_origin(ctx, row, config, guard):
    """Re-render and certify every bought origin page without dispatch or cache writes."""
    try:
        entries = _origin_entries(ctx, row)
        store = ctx.executor.store
        path = current._verify_source(row, store)
        validated = {}
        with current.pdf_pages(path, guard, render=set(entries)) as (total, pages):
            _require(max(entries) <= total)
            for page in pages:
                if page.number not in entries:
                    continue
                guard()
                _require(page.image_only and page.png is not None)
                key = current._key(row, page, config)
                receipt = {**entries[page.number], "key": key}
                text = authenticate_receipt(store, receipt, key, page.png, config, verify_text_hash=False)
                validated[page.number] = ({**receipt, "text_sha256": digest(text)}, text)
        _require(set(validated) == set(entries))
        current._verify_source(row, store)
        return validated
    except (Conflict, NotFound, StorageError, ProviderBudgetLedgerError, OSError, KeyError, TypeError, ValueError, ArithmeticError):
        raise ProviderFailure(_ERROR) from None
