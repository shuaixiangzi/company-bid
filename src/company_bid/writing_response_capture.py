"""Recover a complete, already-settled writing response in its original unit."""
import json

from .provider import ProviderFailure
from .storage import digest
from .writing_response_json import decode_writing_candidate


def revalidate_current_writing_response(ctx, unit_id, validate):
    # This path follows the gateway's terminal schema failure. A separate
    # transaction has already saved the response and settled its usage.
    attempt_id = ctx._active_unit.get("unit_attempt_id")
    if not attempt_id or ctx._active_unit.get("unit_id") != unit_id:
        raise ProviderFailure("WRITING_RESPONSE_EVIDENCE_INVALID")
    with ctx._state_lock:
        records = [row for row in ctx._state["call_budget"]["reservations"]
                   if row.get("node_key") == "N4" and row.get("unit_id") == unit_id
                   and row.get("unit_attempt_id") == attempt_id]
        captures = [row for row in ctx._attempt["captures"] if row.get("unit_attempt_id") == attempt_id]
    if len(records) != 1:
        raise ProviderFailure("WRITING_RESPONSE_EVIDENCE_INVALID")
    row = records[0]
    if (row["call_attempt"] != 1 or row["settlement_status"] != "known_usage_cost_estimate"
            or row["exceeds_reserved_upper"]):
        raise ProviderFailure("WRITING_RESPONSE_EVIDENCE_INVALID")
    suffix = f'{row["call_id"]}-{row["call_attempt"]}'

    def captured(label):
        matches = [item for item in captures if item["name"] == f"{label}-{suffix}"]
        if (len(matches) != 1 or matches[0]["status"] != "captured"
                or matches[0]["hash"] != matches[0]["ref"]["sha256"]):
            raise ProviderFailure("WRITING_RESPONSE_EVIDENCE_INVALID")
        return json.loads(ctx.read_artifact(matches[0]["ref"]))

    failure = captured("failure")
    response = captured("response")
    if (failure != {"status": "failed", "error_code": "PROVIDER_SCHEMA_INVALID", "call_id": row["call_id"],
                    "call_attempt": 1, "unit_id": unit_id} or digest(response) != row["response_sha256"]
            or len(response.get("choices", [])) != 1 or response["choices"][0].get("finish_reason") != "stop"):
        raise ProviderFailure("WRITING_RESPONSE_EVIDENCE_INVALID")
    raw = response["choices"][0]["message"]["content"]
    try:
        json.loads(raw)
    except json.JSONDecodeError:
        pass
    else:
        # A well-formed response that failed content validation must keep
        # its original failure, including field and business-rule errors.
        raise ProviderFailure("PROVIDER_SCHEMA_INVALID")
    try:
        candidate = decode_writing_candidate(raw)
        proposal = validate(candidate)
    except (TypeError, ValueError):
        raise ProviderFailure("PROVIDER_SCHEMA_INVALID") from None
    receipt = {"unit_id": unit_id, "origin_call_id": row["call_id"], "origin_call_attempt": 1,
               "origin_response_sha256": row["response_sha256"], "recovered_candidate_sha256": digest(candidate),
               "validated_output_sha256": digest(proposal)}
    if ctx.capture("writing-syntax-revalidated", receipt)["status"] != "captured":
        raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
    ctx.call_event("candidate.revalidated", {"unit_id": unit_id, "call_id": row["call_id"],
                   "call_attempt": 1, "operation": "writing", "validation_status": "passed"})
    return proposal
