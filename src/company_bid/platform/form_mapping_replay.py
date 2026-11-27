"""Revalidate a paid table-mapping response from this run without dispatch."""

from __future__ import annotations

import json

from ..provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ChatConfig, ProviderFailure, build_json_request
from ..storage import ArtifactIntegrityError, digest
from ..structured import SYSTEM_PROMPT


_REPLAYABLE_ERROR = "TABLE_MAPPING_LABEL_INVALID"


def replay_form_mapping(ctx, gateway, unit_id, payload, validate, calls):
    if not calls:
        return None
    if len(calls) != 1:
        raise ProviderFailure("FORM_MAPPING_REPLAY_AMBIGUOUS")
    call = calls[0]
    if (call["unit_status"] != "failed" or call["unit_error"] != _REPLAYABLE_ERROR
            or call["transport_status"] != "response_received" or call["call_attempt"] != 1
            or call["settlement_status"] != "known_usage_cost_estimate" or not call["response_sha256"]):
        raise ProviderFailure("FORM_MAPPING_REPLAY_UNAVAILABLE")
    try:
        config = ChatConfig(**{key: value for key, value in gateway.options.items()
                              if key not in {"mode", "validation_repair_attempts"}})
        if (gateway.options.get("mode") != "chat_completions" or config.service != "generic"
                or (config.endpoint, config.model) != (DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL)):
            raise ValueError("Unsupported replay provider.")
        wire = build_json_request(config, {**payload, "task_type": "map_form_fields"}, SYSTEM_PROMPT)
        record = ctx.node_record_snapshot()
        original, = (attempt for attempt in record["attempts"] if attempt["attempt_id"] == call["node_attempt_id"])
        suffix = f'{call["call_id"]}-{call["call_attempt"]}'
        items = {}
        for kind in ("request", "response", "failure"):
            capture, = (item for item in original["captures"] if item["name"] == f"{kind}-{suffix}"
                        and item.get("status") == "captured" and item.get("unit_id") == unit_id
                        and item.get("unit_attempt_id") == call["unit_attempt_id"]
                        and item.get("node_attempt_id") == call["node_attempt_id"])
            items[kind] = ctx.executor.store.read_json(capture["ref"])
        if (digest(items["request"]) != digest(wire) or digest(items["response"]) != call["response_sha256"]
                or items["failure"] != {"status": "failed", "error_code": _REPLAYABLE_ERROR,
                                       "call_id": call["call_id"], "call_attempt": 1, "unit_id": unit_id}):
            raise ValueError("Inconsistent replay evidence.")
        response = items["response"]
        choice = response["choices"][0]
        candidate = json.loads(choice["message"]["content"])
        if choice.get("finish_reason") != "stop" or not isinstance(candidate, dict):
            raise ValueError("Incomplete replay candidate.")
    except (ArtifactIntegrityError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ProviderFailure("FORM_MAPPING_REPLAY_INTEGRITY_FAILED") from None
    receipt = ctx.capture("form-mapping-replay", {
        "origin_run_id": ctx.run_id, "origin_call_id": call["call_id"], "origin_call_attempt": 1,
        "origin_unit_attempt_id": call["unit_attempt_id"], "request_sha256": digest(wire),
        "response_sha256": call["response_sha256"], "original_error_code": _REPLAYABLE_ERROR,
        "new_external_calls": 0,
    })
    if receipt["status"] != "captured":
        raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
    ctx.call_event("candidate.revalidated", {"operation": "map_form_fields", "call_id": call["call_id"],
                                             "input_hash": digest(wire), "output_hash": call["response_sha256"]})
    return validate(candidate)
