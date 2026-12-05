"""Authenticate an explicitly selected sealed, paid tender OCR origin."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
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
_REPETITION_FAILURE = "MATERIAL_OCR_REPETITIVE_OUTPUT"
_TABLE_FAILURE = "MATERIAL_OCR_TABLE_INVALID"
_TABLE_GRID_INCOMPLETE = "MATERIAL_OCR_TABLE_GRID_INCOMPLETE"
_TRUNCATION = "MATERIAL_OCR_OUTPUT_INCOMPLETE"
_ERROR = "SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID"


def _require(test):
    if not test:
        raise ProviderFailure(_ERROR)


def _frozen_pdfs(initial_input, roles):
    manifest = initial_input["manifest"]
    return {row["sha256"]: row for row in manifest["sources"]
            if manifest["source_roles"][row["source_id"]] in roles and Path(row["path"]).suffix.lower() == ".pdf"}


def _embedded_selections(initial_input):
    from .tender_embedded_intake import ORIGINS_KEY, _origins, _validate_scope

    if not initial_input.get(ORIGINS_KEY):
        return []
    origins = _origins(initial_input)
    _validate_scope(origins, initial_input["manifest"])
    return origins


def frozen_tender_pdf_hashes(initial_input):
    """Only frozen tender PDFs and explicitly selected embedded PDFs are eligible."""
    return set(_frozen_pdfs(initial_input, {"tender"})) | {
        item.sha256 for item in _embedded_selections(initial_input) if item.format == "pdf"
    }


def _freeze_selection(value, eligible):
    _require(isinstance(value, dict) and set(value) in ({"origin_run_id", "source_sha256"},
                                                        {"origin_run_ids", "source_sha256"})
             and isinstance(value["source_sha256"], str) and current._SHA.fullmatch(value["source_sha256"])
             and value["source_sha256"] in eligible)
    runs = _selected_runs(value)
    _require(isinstance(runs, list) and bool(runs) and all(isinstance(run, str) and current._ID.fullmatch(run) for run in runs)
             and len(set(runs)) == len(runs))
    return {**value, "origin_run_ids": sorted(runs)} if "origin_run_ids" in value else dict(value)


def freeze_origin(value, initial_input):
    if isinstance(value, dict) and set(value) == {"sources"}:
        eligible = frozen_tender_pdf_hashes(initial_input)
        rows = value["sources"]
        _require(isinstance(rows, list) and 0 < len(rows) <= len(eligible))
        sources = [_freeze_selection(row, eligible) for row in rows]
        _require(len({row["source_sha256"] for row in sources}) == len(sources))
        return {"sources": sorted(sources, key=lambda row: row["source_sha256"])}
    # Historical selections bound only the tender hash and role. The Worker
    # still independently verifies that the original is an eligible PDF.
    manifest = initial_input["manifest"]
    eligible = {source["sha256"] for source in manifest["sources"]
                if manifest["source_roles"][source["source_id"]] == "tender"}
    source = value.get("source_sha256") if isinstance(value, dict) else None
    if isinstance(source, str) and source not in eligible:
        eligible.update(item.sha256 for item in _embedded_selections(initial_input) if item.format == "pdf")
    return _freeze_selection(value, eligible)


def _selections(value):
    return value["sources"] if "sources" in value else [value]


def _selected_runs(value):
    return value["origin_run_ids"] if "origin_run_ids" in value else [value["origin_run_id"]]


def recovery_run_ids(value):
    return {run for source in _selections(value) for run in _selected_runs(source)}


def _capture_ref(ref, run_id):
    _require(re.fullmatch(rf"runs/{run_id}/artifacts/[0-9a-f]{{32}}-capture\.json", ref["path"]))
    return ref


def _wires(store, receipt, legacy_key, png, legacy_config, *, simulation=False):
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
    _require(payload == response["response"] and official.returned_billable_pages(200, payload, old_options["purpose"]) == 1
             and Decimal(billing["reserve_usd_retained"]) == current.PAGE_RESERVE)
    if simulation:
        _require(billing["simulated_returned_pages"] == 1 and billing["provider_returned_pages"] is None
                 and billing["fee_status"] == "not_incurred_simulated" and billing["official_page_fee_estimate_cny"] is None)
    else:
        _require(billing["provider_returned_pages"] == 1 and billing["fee_status"] == "estimated_returned_pages"
                 and Decimal(billing["official_page_fee_estimate_cny"]) == official.PAGE_PRICE_CNY)
    return request, raw_ref, payload, validation, width, height


def authenticate_unread_attempt(store, receipt, intent, png, config):
    """Prove a completed single-page response failed only the text usability check."""
    try:
        key = intent["key"]
        simulation = intent["simulated"]
        purpose = config["adapter"]["purpose"]
        _require(key == receipt.get("legacy_key", receipt.get("key")) and type(simulation) is bool
                 and sha256(png).hexdigest() == key["rendered_png_sha256"]
                 and key["engine_fingerprint_sha256"] == config["engine_fingerprint_sha256"])
        request, _, payload, validation, width, height = _wires(store, receipt, key, png, config, simulation=simulation)
        _require(intent == {"schema_version": current._INTENT, "key": key, "run_id": receipt["run_id"],
                            "call_id": receipt["call_id"], "simulated": simulation, "input_hash": request["body_sha256"]}
                 and validation["validation_status"] == "failed" and validation["error_code"] == current.TEXT_UNREADABLE
                 and validation["error_class"] == "ProviderFailure" and validation["details"] == {}
                 and validation["http_status"] == 200 and validation["server_completion"] == "response_received"
                 and validation["raw_response_available"] is True
                 and validation["fee_pages"] == (None if simulation else 1)
                 and (not simulation or validation["simulated_returned_pages"] == 1)
                 and Decimal(validation["reserve_usd_retained"]) == current.PAGE_RESERVE
                 and validation["automatic_retry"] is False and validation["local_fallback"] is False)
        parsed = current.parse_ocr_response(payload, width=width, height=height, image_sha256=key["rendered_png_sha256"],
                                            identity=current._identity(key), config=config, call_id=receipt["call_id"])
        try:
            current._ocr_text(parsed)
        except ProviderFailure as error:
            _require(error.code == current.TEXT_UNREADABLE)
            if purpose == current.TEXT_PURPOSE or not parsed["text"].strip():
                return current.UnreadOCR(receipt, intent)
            return None
        raise ProviderFailure(_ERROR)
    except (StorageError, OSError, KeyError, TypeError, ValueError, ArithmeticError,
            official.MaterialDeepSeekOCRFailure, MaterialOCRQualityFailure):
        raise ProviderFailure(_ERROR) from None


def authenticate_receipt(store, receipt, key, png, config, *, verify_text_hash=True) -> current.OCRPageText:
    """Reproduce both historical validation and the separately bound current result."""
    try:
        purpose = config["adapter"]["purpose"]
        version = current.ocr_config_version(config)
        legacy_key = receipt["legacy_key"]
        candidates = [current.ocr_configuration(version=old, purpose=purpose) for old in range(1, version + 1)]
        previous = next((option for option in candidates if option["engine_fingerprint_sha256"] ==
                         legacy_key["engine_fingerprint_sha256"]), None)
        _require(previous is not None and receipt["schema_version"] == RECEIPT_SCHEMA and receipt["key"] == key
                 and legacy_key == {**key, "engine_fingerprint_sha256": previous["engine_fingerprint_sha256"]}
                 and receipt["simulated"] is False
                 and sha256(png).hexdigest() == key["rendered_png_sha256"])
        old_version = current.ocr_config_version(previous)
        _request, raw_ref, payload, validation, width, height = _wires(store, receipt, legacy_key, png, previous)
        call_id = receipt["call_id"]
        hints = {"width": width, "height": height, "image_sha256": key["rendered_png_sha256"],
                 "identity": current._identity(legacy_key), "config": previous, "call_id": call_id}
        original_text = None
        try:
            old = current.parse_ocr_response(payload, **hints)
        except MaterialOCRQualityFailure as error:
            permitted = (
                old_version == 1 and version >= 2 and error.code == _COORDINATE_FAILURE
                or old_version == 2 and version >= 3 and error.code == _REPETITION_FAILURE
                or old_version == 3 and version >= 4 and error.code == _TABLE_FAILURE
                and error.details.get("table_error_code") == _TABLE_FAILURE
                or old_version == 4 and version >= 5 and (
                    error.code == _TABLE_GRID_INCOMPLETE
                    or error.code == _TABLE_FAILURE and error.details.get("table_error_code") == _TABLE_GRID_INCOMPLETE
                )
            )
            _require(purpose == "rich_layout_recognition" and permitted and payload["pages"][0]["finish_reason"] == "stop"
                     and error.code == validation.get("error_code") == receipt["origin_error_code"]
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
        if previous == config and original_text is not None:
            new = old
        else:
            hints.update(identity=current._identity(key), config=config)
            new = current.parse_ocr_response(payload, **hints)
        text = current._ocr_text(new)
        _require(original_text is None or original_text == text)
        if verify_text_hash:
            _require(receipt["text_sha256"] == digest(text))
        return current.OCRPageText(text, new.get("tables", ()),
                                   layout_findings=new.get("layout_validation", {}).get("findings", ()))
    except (StorageError, OSError, KeyError, TypeError, ValueError, ArithmeticError,
            official.MaterialDeepSeekOCRFailure, MaterialOCRQualityFailure):
        raise ProviderFailure(_ERROR) from None


def _historic_pdf_inputs(ctx, initial, sources, guard):
    """Bind unselected purchased pages to the historical run's frozen originals."""
    store = ctx.executor.store
    direct = _frozen_pdfs(initial, {"tender", "project_supplement"})
    inputs = {source: current._verify_source(direct[source], store) for source in sources if source in direct}
    missing = sources - inputs.keys()
    if not missing:
        return inputs
    from .pdf_embedded import embedded_files
    from .uploads import CHUNK_BYTES

    explicit = defaultdict(dict)
    for origin in _embedded_selections(initial):
        explicit[origin.parent_source_id][origin.sha256] = origin
    for parent in _frozen_pdfs(initial, {"tender"}).values():
        guard()
        approved = explicit.get(parent["source_id"])
        wanted = missing & approved.keys() if approved else missing
        if not wanted:
            continue
        path = current._verify_source(parent, store)
        members = embedded_files(path, parent_sha256=parent["sha256"], max_bytes=30 * CHUNK_BYTES,
                                 temporary_root=ctx.artifact_dir, include_content=wanted)
        for member in members:
            if member.sha256 not in wanted:
                continue
            _require(member.format == "pdf" and member.content is not None
                     and sha256(member.content).hexdigest() == member.sha256
                     and (not approved or approved[member.sha256].member_matches(member)))
            inputs[member.sha256] = member.content
        missing = sources - inputs.keys()
        if not missing:
            break
    _require(not missing)
    return inputs


def _purchase_config(config, purpose):
    return config if purpose == current.RICH_PURPOSE else current.ocr_configuration(
        purpose=current.TEXT_PURPOSE, version=current.ocr_config_version(config))


def _authenticate_unused_purchases(ctx, initial, entries, config, guard):
    """Verify complete dispatch wires even when no page from a source will be reused."""
    if not entries:
        return
    inputs = _historic_pdf_inputs(ctx, initial, entries.keys(), guard)
    store = ctx.executor.store
    for source, by_page in entries.items():
        rotations = {page: spec["rotate_cw"] for page, group in by_page.items() for _, spec, _ in group
                     if spec and spec["rotate_cw"]}
        pending = set(by_page)
        with current.pdf_pages(inputs[source], guard, render=pending.copy(), rotations=rotations) as (total, pages):
            _require(max(pending) <= total)
            for page in pages:
                if page.number not in pending:
                    continue
                guard()
                _require(page.image_only and page.png is not None)
                png_hash = sha256(page.png).hexdigest()
                for receipt, _, _ in by_page[page.number]:
                    key = receipt["legacy_key"]
                    _require(png_hash == key["rendered_png_sha256"])
                    _wires(store, receipt, key, page.png, _purchase_config(config, receipt["purpose"]))
                pending.remove(page.number)
                if not pending:
                    break
        _require(not pending)
        if isinstance(inputs[source], Path):
            current._verify_source({"path": inputs[source], "sha256": source}, store)


def _origin_entries(ctx, run_id, selected_sources, guard):
    store = ctx.executor.store
    quota = getattr(store, "quota", None)
    _require(quota is not None)
    origin, calls = quota.db.semi_finished_ocr_recovery_origin(quota.claim, run_id)
    state = store._load_snapshot(run_id, origin["state_ref"])
    config = state["execution_config"]["semi_finished_ocr"]
    _require(config["adapter"]["purpose"] == "rich_layout_recognition")
    current.ocr_config_version(config)
    _require(state["run_id"] == run_id and state["status"] == origin["status"]
             and state["config_hash"] == origin["config_hash"] == digest(state["execution_config"])
             and state["initial_input_hash"] == origin["initial_input_hash"])
    initial = store.read_json(state["initial_input_ref"])
    _require(digest(initial) == state["initial_input_hash"] and selected_sources <= frozen_tender_pdf_hashes(initial))
    from .tender_ocr_overrides import CONFIG_KEY as OVERRIDES_KEY, overrides_for_source

    declarations = state["execution_config"].get(OVERRIDES_KEY, [])
    declarations_by_source = {}
    budget = state["call_budget"]
    call_budget_summary(budget)
    reservations = {r["call_id"]: r for r in budget["reservations"]}
    _require(bool(calls) and len(reservations) == len(calls) == len(budget["reservations"]) and set(reservations) == {c["call_id"] for c in calls})
    attempts = {attempt["attempt_id"]: attempt for node in state["nodes"] if node["key"] == "SEMI_FINISHED"
                for attempt in node["attempts"]}
    entries = defaultdict(lambda: defaultdict(list))
    for dispatch in calls:
        guard()
        call = dispatch["call_id"]
        reservation = reservations[call]
        _require(dispatch["call_attempt"] == reservation["call_attempt"] == 1
                 and dispatch["call_kind"] == reservation["call_kind"] == "ocr"
                 and dispatch["node_key"] == reservation["node_key"] == "SEMI_FINISHED"
                 and dispatch["node_attempt_id"] == reservation["node_attempt_id"]
                 and dispatch["estimated_upper_usd"] == Decimal(reservation["estimated_upper_usd"]) == current.PAGE_RESERVE
                 and dispatch["simulated"] is False and dispatch["standalone_conflict"] is False
                 and dispatch["transport_status"] == "response_received"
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
        source, page = identity["source_sha256"], identity["page"]
        _require(isinstance(source, str) and current._SHA.fullmatch(source)
                 and type(page) is int and page > 0
                 and request["body_sha256"] == reservation["input_hash"]
                 and dispatch["response_sha256"] in {None, response["raw_received_sha256"]})
        if validation["validation_status"] == "passed":
            accepted = validation["validated_output"]
            _require(validation["validated_output_hash"] == digest(accepted) and accepted["call_id"] == call
                     and accepted["actual_external_call"] is True
                     and accepted["response_raw_ref"] == response["raw_response_ref"]
                     and accepted["response_raw_sha256"] == response["raw_received_sha256"]
                     and accepted["image_sha256"] == identity["rendered_png_sha256"])
        else:
            _require(validation["validation_status"] == "failed" and isinstance(validation["error_code"], str)
                     and validation["http_status"] == 200 and validation["raw_response_available"] is True
                     and validation["fee_pages"] == 1
                     and validation["automatic_retry"] is False and validation["local_fallback"] is False)
        legacy_key = {name: identity[name] for name in ("source_sha256", "page", "rendered_png_sha256", "engine_fingerprint_sha256")}
        if source not in declarations_by_source:
            declarations_by_source[source] = overrides_for_source(declarations, source)
        spec = declarations_by_source[source].get(page)
        purpose = request["purpose"]
        page_config = _purchase_config(config, purpose)
        _require(purpose == page_config["adapter"]["purpose"] and (spec is None or purpose == spec["purpose"])
                 and all(entry[0]["purpose"] != purpose for entry in entries[source][page])
                 and legacy_key["engine_fingerprint_sha256"] == page_config["engine_fingerprint_sha256"])
        _cache, intent_path, _lock = current._paths(store, legacy_key, False)
        intent = current._json(intent_path.read_bytes())
        _require(intent == {"schema_version": current._INTENT, "key": legacy_key, "run_id": run_id, "call_id": call,
                            "simulated": False, "input_hash": reservation["input_hash"]})
        receipt = {"schema_version": RECEIPT_SCHEMA, "legacy_key": legacy_key, "run_id": run_id, "call_id": call, "purpose": purpose,
                         "response_sha256": response["raw_received_sha256"], "origin_validation_status": validation["validation_status"],
                         "origin_error_code": validation.get("error_code"),
                         "origin_dispatch": {"started_at": dispatch["transport_started_at"].isoformat(),
                                             "finished_at": dispatch["transport_finished_at"].isoformat(),
                                             "status": dispatch["transport_status"], "call_attempt": dispatch["call_attempt"],
                                             "reserved_usd": str(dispatch["estimated_upper_usd"]),
                                             "settlement_status": dispatch["settlement_status"]},
                         "origin_state_sha256": origin["state_ref"]["sha256"], "simulated": False, **refs}
        entries[source][page].append((receipt, spec, intent))
    _require(selected_sources <= entries.keys())
    _authenticate_unused_purchases(ctx, initial, {source: group for source, group in entries.items()
                                                   if source not in selected_sources}, config, guard)
    return {source: entries[source] for source in selected_sources}


def _check_inventory(store, source_entries, config, guard):
    """Match spend intents for every frozen source before certifying any page."""
    latest = current.ocr_config_version(current.ocr_configuration())
    configs = [current.ocr_configuration(version=version) for version in range(1, latest + 1)]
    configs.append(current.ocr_configuration(purpose="text_recognition"))
    known = {current._cache_directory(store, source_sha, config["engine_fingerprint_sha256"], simulation=False)
             for source_sha in source_entries for config in configs}
    expected = {digest(intent["key"]): intent for entries in source_entries.values()
                for group in entries.values() for _receipt, _spec, intent in group}
    seen = set()
    current_caches = defaultdict(dict)
    for path in store.resolve("tender-ocr-cache").glob("*/p*-*"):
        if path.suffix not in {".intent", ".json"}:
            continue
        guard()
        try:
            record = current._json(path.read_bytes())
            key = record["key"]
            selected_source = key["source_sha256"] in source_entries
        except (OSError, ValueError, TypeError, KeyError):
            _require(path.parent not in known)
            continue
        if selected_source or path.parent in known:
            purchase = path.suffix == ".intent"
            _require(selected_source and current._paths(store, key, False)[int(purchase)] == path
                     and record["simulated"] is False)
            source = key["source_sha256"]
            if not source_entries[source] and key["engine_fingerprint_sha256"] == config["engine_fingerprint_sha256"]:
                _require(record["schema_version"] == (current._INTENT if purchase else current._SCHEMA))
                page_records = current_caches[source].setdefault(key["page"], {})
                _require(path.suffix not in page_records)
                page_records[path.suffix] = record
                continue
            if purchase:
                identity = digest(key)
                _require(expected.get(identity) == record and identity not in seen)
                seen.add(identity)
            else:
                schema = record["schema_version"]
                _require(schema in {current._SCHEMA, RECEIPT_SCHEMA})
                purchase_key = record["legacy_key"] if schema == RECEIPT_SCHEMA else key
                intent = expected.get(digest(purchase_key))
                _require(intent is not None and intent["run_id"] == record["run_id"] and intent["call_id"] == record["call_id"])
    _require(seen == set(expected))
    for records in current_caches.values():
        for pair in records.values():
            _require(set(pair) == {".intent", ".json"})
            intent, receipt = pair[".intent"], pair[".json"]
            _require(all(intent[key] == receipt[key] for key in ("key", "run_id", "call_id")))
    return current_caches


def _preflight_current_caches(ctx, row, config, guard, records, overrides):
    """Use the normal current-policy cache authentication on unplanned sources."""
    store = ctx.executor.store
    path = current._verify_source(row, store)
    candidates = set(records)
    verified = {}
    with current.pdf_pages(path, guard, render=candidates) as (total, pages):
        _require(max(candidates) <= total)
        for page in pages:
            if page.number not in candidates:
                continue
            guard()
            _require(page.image_only and page.png is not None and page.number not in overrides)
            key = current._key(row, page, config)
            receipt = records[page.number][".json"]
            _require(key == receipt["key"])
            cache_path, intent_path, _ = current._paths(store, key, False)
            found = current._override_cached_receipt(store, cache_path, intent_path, key, page.png, config)
            _require(found is not None and found[0] == receipt)
            verified[page.number] = found
            if len(verified) == len(candidates):
                break
    _require(verified.keys() == candidates)
    current._verify_source(row, store)
    return verified


def _certify_override_page(ctx, page, group, override, rotated, guard):
    """The original truncation and its authorized single alternate must both be in scope."""
    store = ctx.executor.store
    _require(len(group) in {1, 2})
    originals = [entry for entry in group if entry[2] == override.allowed_intent]
    _require(len(originals) == 1)
    original, = originals
    old, old_spec, _old_intent = original
    _require(old_spec is None and old["origin_error_code"] == _TRUNCATION
             and old["run_id"] == override.spec["origin_run_id"] and old["call_id"] == override.spec["origin_call_id"]
             and old["response_sha256"] == override.evidence["response_sha256"]
             and old["origin_state_sha256"] == override.evidence["origin_state_sha256"])
    page_config = current.ocr_configuration(purpose=override.spec["purpose"])
    target = rotated if rotated is not None else page
    paths = current._paths(store, override.key, False)
    with current._page_lock(current._source_page_lock(store, override.key), guard), current._page_lock(paths[2], guard):
        found = current._override_cache_state(ctx, paths[0], paths[1], override.key, target.png, page_config)
        if len(group) == 1:
            _require(found is None)
            return
        _require(found is not None)
        replacement, = [entry for entry in group if entry is not original]
        receipt, spec, _new_intent = replacement
        _require(spec == override.spec and receipt["legacy_key"] == override.key
                 and receipt["origin_validation_status"] == "passed")
        cache, cached_text = found
        verified = authenticate_receipt(store, {**receipt, "key": override.key}, override.key, target.png, page_config,
                                        verify_text_hash=False)
        _require(cache["run_id"] == receipt["run_id"] and cache["call_id"] == receipt["call_id"]
                 and cache["response_sha256"] == receipt["response_sha256"] and cached_text == verified)


def _certify_rich_page(store, row, page, config, entry):
    key = current._key(row, page, config)
    receipt = {**entry, "key": key}
    text = authenticate_receipt(store, receipt, key, page.png, config, verify_text_hash=False)
    # A prior upgrade may already have produced accepted text for a failed
    # origin, even when the current-policy receipt does not yet exist.
    for version in range(1, current.ocr_config_version(config) + 1):
        prior_config = current.ocr_configuration(version=version)
        prior_key = current._key(row, page, prior_config)
        path, _intent, _lock = current._paths(store, prior_key, False)
        if found := current._cached(store, path, prior_key, page.png, prior_config, False):
            cached, cached_text = found
            _require(all(cached[field] == receipt[field] for field in ("run_id", "call_id", "response_sha256"))
                     and cached_text == text)
    return {**receipt, "text_sha256": digest(text)}, text


def _certify_fallback_page(store, row, page, config, rich, alternate):
    receipt, _, intent = rich
    policies = (current.ocr_configuration(version=v) for v in range(1, current.ocr_config_version(config) + 1))
    previous = next((policy for policy in policies if policy["engine_fingerprint_sha256"] ==
                     receipt["legacy_key"]["engine_fingerprint_sha256"]), None)
    _require(previous is not None)
    unread = authenticate_unread_attempt(store, receipt, intent, page.png, previous)
    _require(unread is not None)
    text_config = current.ocr_configuration(purpose=current.TEXT_PURPOSE)
    key = current._key(row, page, text_config)
    current._check_cross_version_intents(store, key, allowed_intent=intent)
    if not alternate:
        return current.OCRFallback(unread)

    receipt, _, text_intent = alternate[0]
    started = datetime.fromisoformat(receipt["origin_dispatch"]["started_at"])
    finished = datetime.fromisoformat(unread.receipt["origin_dispatch"]["finished_at"])
    _require(finished <= started and receipt["legacy_key"] == key)
    cache, _, _ = current._paths(store, key, False)
    found = current._cached(store, cache, key, page.png, text_config, False)
    if receipt["origin_error_code"] == current.TEXT_UNREADABLE:
        rejected = authenticate_unread_attempt(store, receipt, text_intent, page.png, text_config)
        _require(rejected is not None and found is None)
        return current.OCRFallback(unread, rejected)

    receipt = {**receipt, "key": key}
    text = authenticate_receipt(store, receipt, key, page.png, text_config, verify_text_hash=False)
    certified = ({**receipt, "text_sha256": digest(text)}, text)
    if found is not None:
        current._match_recovered(found, certified)
    return current.OCRFallback(unread, certified)


def _certify_source(ctx, row, entries, config, guard, overrides):
    from .tender_ocr_overrides import _renders

    store = ctx.executor.store
    path = current._verify_source(row, store)
    validated = {}
    rotations = {page: item.spec["rotate_cw"] for page, item in overrides.items()
                 if page in entries and item.spec["rotate_cw"]}
    rotated = _renders(path, set(rotations), guard, rotations=rotations) if rotations else {}
    pending = set(entries)
    with current.pdf_pages(path, guard, render=pending.copy()) as (total, pages):
        _require(max(pending) <= total)
        for page in pages:
            if page.number not in pending:
                continue
            guard()
            _require(page.image_only and page.png is not None)
            group = entries[page.number]
            if page.number in overrides:
                _certify_override_page(ctx, page, group, overrides[page.number], rotated.get(page.number), guard)
            else:
                primary = [entry for entry in group if entry[0]["purpose"] == current.RICH_PURPOSE]
                _require(len(primary) == 1 and len(group) <= 2 and all(spec is None for _, spec, _ in group))
                rich, = primary
                if rich[0]["origin_error_code"] == current.TEXT_UNREADABLE:
                    alternate = [entry for entry in group if entry is not rich]
                    validated[page.number] = _certify_fallback_page(store, row, page, config, rich, alternate)
                else:
                    _require(len(group) == 1)
                    validated[page.number] = _certify_rich_page(store, row, page, config, rich[0])
            pending.remove(page.number)
            if not pending:
                break
    _require(not pending)
    current._verify_source(row, store)
    return validated


def _certify_plan(ctx, selected, tender_rows, config, guard, overrides):
    try:
        eligible = {row["sha256"]: row for row in tender_rows if row["role"] == "tender"}
        selections = [_freeze_selection(item, eligible) for item in _selections(selected)]
        _require(bool(selections) and len({item["source_sha256"] for item in selections}) == len(selections))
        current_rows = {row["sha256"]: row for row in tender_rows}
        all_entries = {source: defaultdict(list) for source in current_rows}
        scopes = defaultdict(set)
        for item in selections:
            for run_id in _selected_runs(item):
                scopes[run_id].add(item["source_sha256"])
        for run_id, source_hashes in scopes.items():
            for source, entries in _origin_entries(ctx, run_id, source_hashes, guard).items():
                for page, group in entries.items():
                    all_entries[source][page].extend(group)
        current_caches = _check_inventory(ctx.executor.store, all_entries, config, guard)
        certified = {}
        for source, records in current_caches.items():
            choices = {page: choice for (sha, page), choice in overrides.items() if sha == source}
            pages = _preflight_current_caches(ctx, current_rows[source], config, guard, records, choices)
            certified.update({(source, page): pair for page, pair in pages.items()})
        for source, entries in all_entries.items():
            if not entries:
                continue
            choices = {page: choice for (sha, page), choice in overrides.items() if sha == source}
            pages = _certify_source(ctx, eligible[source], entries, config, guard, choices)
            certified.update({(source, page): pair for page, pair in pages.items()})
        return certified
    except (Conflict, NotFound, StorageError, ProviderBudgetLedgerError, OSError, KeyError, TypeError, ValueError, ArithmeticError):
        raise ProviderFailure(_ERROR) from None


def certify_origin(ctx, row, config, guard, *, overrides=None):
    """Compatibility entry point for a legacy single-source selection."""
    selected = ctx.execution_config[CONFIG_KEY]
    _require("sources" not in selected and selected["source_sha256"] == row["sha256"])
    choices = {(row["sha256"], page): choice for page, choice in (overrides or {}).items()}
    return {page: pair for (_, page), pair in _certify_plan(ctx, selected, [row], config, guard, choices).items()}


def certify_recoveries(ctx, tender_rows, guard, *, overrides=None):
    selected = ctx.execution_config.get(CONFIG_KEY)
    if selected is None:
        return {}
    overrides = overrides or {}
    config = ctx.execution_config["semi_finished_ocr"]
    if "sources" not in selected and len(tender_rows) == 1:
        row, = tender_rows
        choices = {page: choice for (source, page), choice in overrides.items() if source == row["sha256"]}
        pages = (certify_origin(ctx, row, config, guard, overrides=choices) if choices
                 else certify_origin(ctx, row, config, guard))
        return {(row["sha256"], page): recovery for page, recovery in pages.items()}
    return _certify_plan(ctx, selected, tender_rows, config, guard, overrides)
