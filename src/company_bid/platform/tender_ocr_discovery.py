"""Plan same-project OCR recovery at admission. The Worker authenticates the actual page receipts."""

from __future__ import annotations

from collections import defaultdict

from ..provider import ProviderFailure
from ..storage import StorageError, digest
from . import tender_ocr as ocr
from .db import Conflict
from .store import load_run_snapshot
from .tender_ocr_recovery import RECEIPT_SCHEMA, _capture_ref, frozen_tender_pdf_hashes


class RecoveryRequired(Conflict):
    code = "SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED"


def _require(condition):
    if not condition:
        raise RecoveryRequired()


def _records(store, source, fingerprints):
    for fingerprint in fingerprints:
        folder = ocr._cache_directory(store, source, fingerprint, simulation=False)
        try:
            paths = list(folder.iterdir())
        except FileNotFoundError:
            continue
        for path in paths:
            if path.suffix not in {".intent", ".json"}:
                continue
            record = ocr._json(store.resolve(path.relative_to(store.root).as_posix()).read_bytes())
            key = record["key"]
            intent = path.suffix == ".intent"
            _require(key["source_sha256"] == source and key["engine_fingerprint_sha256"] == fingerprint
                     and type(key["page"]) is int and key["page"] > 0 and ocr._SHA.fullmatch(key["rendered_png_sha256"])
                     and record["simulated"] is False and ocr._ID.fullmatch(record["run_id"])
                     and ocr._ID.fullmatch(record["call_id"]) and ocr._paths(store, key, False)[int(intent)] == path
                     and (record["schema_version"] == ocr._INTENT if intent
                          else record["schema_version"] in {ocr._SCHEMA, RECEIPT_SCHEMA}))
            yield intent, (record["run_id"], record["call_id"])


def _cache_claims(store, sources, older, other):
    legacy = {source: list(_records(store, source, older)) for source in sources}
    if not any(legacy.values()):
        return {}
    claims = {}
    for source, records in legacy.items():
        # A later run can have bought other PDFs for the first time under the current policy.
        records.extend(_records(store, source, other))
        if records:
            purchases = {pair for intent, pair in records if intent}
            _require(purchases and all(pair in purchases for _, pair in records))
            claims[source] = purchases
    return claims


def _paid_requests(store, state, calls):
    """Bind each real dispatch to its source, even if the entire old cache directory was lost."""
    pending = set(calls)
    _require(len(pending) == len(calls))
    for node in state["nodes"]:
        if node["key"] != "SEMI_FINISHED":
            continue
        for attempt in node["attempts"]:
            for capture in attempt.get("captures", ()):
                call = capture["name"].removeprefix("request-")
                if call not in pending or capture["name"] != "request-" + call:
                    continue
                _require(capture["status"] == "captured" and capture["hash"] == capture["ref"]["sha256"])
                request = store.read_json(_capture_ref(capture["ref"], state["run_id"]))
                _require(request["call_id"] == call and request["operation"] == ocr._OPERATION)
                pending.remove(call)
                yield call, request["identity"]
    _require(not pending)


def discover_recovery(store, db, connection, project_id, initial_input):
    """Called inside the owner-authorized create transaction. Never writes a receipt or dispatches."""
    current = ocr.ocr_configuration()
    version = ocr.ocr_config_version(current)
    if version == 1:
        return None
    try:
        sources = frozen_tender_pdf_hashes(initial_input)
        if not sources:
            return None
        older = {ocr.ocr_configuration(version=v)["engine_fingerprint_sha256"] for v in range(1, version)}
        other = {current["engine_fingerprint_sha256"], ocr.ocr_configuration(purpose=ocr.TEXT_PURPOSE)["engine_fingerprint_sha256"]}
        claims = _cache_claims(store, sources, older, other)
        matched = defaultdict(set)
        for history in db.tender_ocr_purchase_history(connection, project_id):
            run = history["run_id"]
            ref = {k: history[k] for k in ("path", "sha256", "artifact_id", "size_bytes", "media_type")}
            state = load_run_snapshot(store, run, ref)
            _require(state["config_hash"] == history["config_hash"])
            original = store.read_json(state["initial_input_ref"])
            _require(digest(original) == state["initial_input_hash"])
            frozen_sources = frozen_tender_pdf_hashes(original)
            if sources.isdisjoint(frozen_sources):
                continue
            sealed = state["status"] == history["status"] and history["status"] in {"failed", "succeeded"}
            for call, identity in _paid_requests(store, state, history["dispatched_calls"]):
                source = identity["source_sha256"]
                if source not in sources or source not in frozen_sources:
                    continue
                # Even a latest-policy empty response is a purchase. Its
                # missing intent must never be mistaken for a first request.
                fingerprint = identity["engine_fingerprint_sha256"]
                page = identity["page"]
                image = identity["rendered_png_sha256"]
                _require(fingerprint in older | other and type(page) is int and page > 0 and ocr._SHA.fullmatch(image))
                key = {"source_sha256": source, "page": page, "rendered_png_sha256": image,
                       "engine_fingerprint_sha256": fingerprint}
                _require(identity == ocr._identity(key))
                _, intent_path, _ = ocr._paths(store, key, False)
                intent = ocr._json(intent_path.read_bytes())
                _require(intent["key"] == key and intent["run_id"] == run and intent["call_id"] == call
                         and intent["schema_version"] == ocr._INTENT and intent["simulated"] is False)
                if sealed:
                    matched[source].add((run, call))
        result = []
        for source, purchases in sorted(claims.items()):
            _require(purchases <= matched[source])
            runs = sorted({run for run, _ in purchases})
            origins = {"origin_run_id": runs[0]} if len(runs) == 1 else {"origin_run_ids": runs}
            result.append({"source_sha256": source, **origins})
        if len(result) == 1:
            return result[0]
        return {"sources": result} if result else None
    except (StorageError, ProviderFailure, OSError, ValueError, KeyError, TypeError) as exc:
        raise RecoveryRequired() from exc
