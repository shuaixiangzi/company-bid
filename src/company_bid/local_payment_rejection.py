"""One explicit new dispatch for a proved, previously unsuccessful payment rejection."""
from __future__ import annotations

import json
import re

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from .runtime import ProviderBudgetLedgerError, call_budget_summary
from .storage import LocalStore, StorageError, atomic_json, digest, process_lock


CONFIG_KEY = "deepseek_balance_reissue"
VERSION = "local-deepseek-balance-reissue.v1"
_ORIGIN_ERROR = "PROVIDER_HTTP_ERROR"
_UNKNOWN_SETTLEMENT = "reserved_unknown_actual_cost"
_ORIGIN_BODY_TYPE = "insufficient_balance_error"
_PRETRANSPORT_ERRORS = frozenset({"PROVIDER_CREDENTIAL_MISSING", "PROVIDER_RUN_BUDGET_EXCEEDED"})
_USAGE_OR_OUTPUT = frozenset({
    "usage", "input_tokens", "output_tokens", "total_tokens", "cost", "output_hash", "response_sha256",
    "known_usage_cost_estimate_usd", "exceeds_reserved_upper", "provider_request_id",
})
_REQUEST_ID = re.compile(
    r"\brequest_id\s*:\s*([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b", re.IGNORECASE
)


def _require(condition):
    if not condition:
        raise ProviderFailure("LOCAL_BALANCE_REISSUE_EVIDENCE_INVALID")


def _one(records):
    rows = list(records)
    _require(len(rows) == 1)
    return rows[0]


def _unique_json_object(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def _standard(state):
    settings = state["execution_config"]
    return (state.get("artifact_scope", "standard") == "standard" and settings.get("pipeline") == "automatic"
            and settings.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN and not settings.get("diagnostic_replay")
            and settings.get("platform_backend") is None and settings.get("platform_model_backend") is None
            and state.get("capture_policy") is True and settings.get("debug_capture", True) is True
            and digest(settings) == state.get("config_hash"))


def _bind_child(ctx, origin, approval, config, unit_id, operation, wire, origin_provider):
    child = ctx._state
    store = ctx.executor.store
    _require(type(store) is LocalStore and store.root == origin.store.root and
             not getattr(store, "quota", None) and not getattr(store, "model_transport", None))
    _require(_standard(child) and _standard(origin.state) and origin.state["status"] == "failed" and
             child["status"] == "running" and ctx.artifact_scope == "standard" and
             child["run_id"] == ctx.run_id != origin.run_id and origin.state["run_id"] == origin.run_id and
             child.get("parent_run_id") == origin.run_id and child.get("fork_from_node") == ctx.node_key and
             child["initial_input_hash"] == origin.state["initial_input_hash"] and
             child["execution_config"] == ctx.execution_config and ctx.execution_config.get(CONFIG_KEY) == approval)
    _require(isinstance(approval, dict) and set(approval) == {"origin_run_id", "origin_call_id", "request_sha256"} and
             approval["origin_run_id"] == origin.run_id and approval["request_sha256"] == wire and
             isinstance(approval["origin_call_id"], str) and re.fullmatch(r"[0-9a-f]{32}", approval["origin_call_id"]))
    _require(ctx._record["status"] == "running" and ctx._active_unit.get("unit_id") == unit_id and
             config.endpoint == DEEPSEEK_DIRECT_ENDPOINT and config.model == DEEPSEEK_DIRECT_MODEL and
             config.max_attempts == 1 and (operation != "writing" or config.max_json_syntax_retries == 0))
    for state in (origin.state, child):
        provider = origin_provider(state["execution_config"], ctx.node_key, operation)
        _require(provider.get("mode") == "chat_completions" and
                 (provider.get("endpoint"), provider.get("model"), provider.get("auth_env")) ==
                 (config.endpoint, config.model, config.auth_env))
    return store


def _reservation_and_events(origin, node, unit_id, attempt, reservation, call_id, wire, operation, prompt_version):
    budget = origin.state["call_budget"]
    _require(not call_budget_summary(budget)["budget_stopped"])
    row = _one(row for row in budget["reservations"] if row.get("call_id") == call_id)
    competing = [other for other in budget["reservations"]
                 if other.get("input_hash") == wire or (other.get("node_key"), other.get("unit_id")) == (node["key"], unit_id)]
    _require(row == reservation and competing == [row] and type(row["call_attempt"]) is int and row["call_attempt"] == 1 and
             row["settlement_status"] == _UNKNOWN_SETTLEMENT and not (_USAGE_OR_OUTPUT & row.keys()) and
             row.get("input_usd_per_million") is not None and row.get("output_usd_per_million") is not None and
             (row["node_key"], row["node_attempt_id"], row["unit_id"], row["unit_attempt_id"], row["input_hash"]) ==
             (node["key"], attempt["node_attempt_id"], unit_id, attempt["attempt_id"], wire))

    node_attempt = _one(a for a in node["attempts"] if a["attempt_id"] == attempt["node_attempt_id"])
    job = _one(a for a in origin.state["execution_attempts"] if a["attempt_id"] == node_attempt["job_attempt_id"])
    _require(node["status"] == "failed" and "output_ref" not in node and
             all(a.get("status") == "failed" and a.get("error_code") == _ORIGIN_ERROR and
                 a.get("error_type") == "ProviderFailure" and a.get("ended_at") for a in (attempt, node_attempt, job)) and
             origin.state.get("error_code") == _ORIGIN_ERROR and origin.state.get("error_type") == "ProviderFailure" and
             job["trace_status"] == "captured" and job["trace_id"] == node_attempt["trace_id"] == attempt["trace_id"])

    related = [e for e in origin.events if e.get("call_id") == call_id]
    _require([e["event"] for e in related] == ["call.reserved", "call.started", "call.failed"])
    reserved, started, failed = related
    _require([e for e in origin.events if e["event"] == "call.failed"] == [failed])
    identity = {"run_id": origin.run_id, "call_id": call_id, "call_attempt": 1, "node_key": node["key"],
                "node_attempt_id": node_attempt["attempt_id"], "unit_id": unit_id, "unit_attempt_id": attempt["attempt_id"],
                "job_attempt_id": job["attempt_id"], "trace_id": attempt["trace_id"]}
    request = {"provider": "chat_completions", "operation": operation, "model": DEEPSEEK_DIRECT_MODEL,
               "prompt_version": prompt_version, "input_hash": wire, "usage_status": "unknown"}
    rejection = {"error_code": _ORIGIN_ERROR, "validation_status": "failed", "http_status": 402}
    _require(all(all(e.get(k) == v for k, v in identity.items()) and not (_USAGE_OR_OUTPUT & e.keys()) for e in related) and
             reserved.get("status") == "admitted" and reserved.get("span_id") == attempt["span_id"] and
             all(all(e.get(k) == v for k, v in request.items()) for e in (started, failed)) and
             all(failed.get(k) == v for k, v in rejection.items()) and started["span_id"] == failed["span_id"])
    span = origin.span(attempt["trace_id"], failed["span_id"])
    attrs = span["attributes"]
    _require(span["name"] == "provider.call" and span["status"] == "ERROR" and
             span.get("parent_span_id") == attempt["span_id"] and not (_USAGE_OR_OUTPUT & attrs.keys()) and
             all(attrs.get(k) == v for k, v in {**identity, **request, **rejection}.items() if k != "run_id"))
    node_failed = _one(e for e in origin.events if e["event"] == "node.failed" and
                       e.get("node_attempt_id") == node_attempt["attempt_id"])
    _require(all(node_failed.get(k) == identity[k] for k in ("run_id", "node_key", "node_attempt_id", "job_attempt_id", "trace_id")) and
             node_failed.get("span_id") == node_attempt["span_id"] and node_failed.get("error_code") == _ORIGIN_ERROR)
    return failed


def _rejection_captures(origin, node, unit_id, attempt, reservation, payload, failed):
    call_id = failed["call_id"]
    suffix = call_id + "-1"
    captures = origin.captures(node, unit_id, attempt)
    related = [item for item in captures if call_id in item["name"]]
    names = {f"{name}-{suffix}" for name in ("request", "response-error", "failure")}
    _require(len(related) == len(names) and {item["name"] for item in related} == names and
             all(item["ref"]["path"].startswith(f"runs/{origin.run_id}/artifacts/") and
                 item.get("job_attempt_id") == failed["job_attempt_id"] and item.get("node_key") == node["key"] for item in related))
    _, request_hash = origin.wire_capture(node, unit_id, attempt, reservation, payload)
    failure = origin.capture(captures, "failure-" + suffix)
    _require(failure == {"status": "failed", "error_code": _ORIGIN_ERROR, "call_id": call_id, "call_attempt": 1, "unit_id": unit_id})
    response = origin.capture(captures, "response-error-" + suffix)
    _require(set(response) == {"http_status", "body_status", "body"} and type(response["http_status"]) is int and
             response["http_status"] == 402 and
             response["body_status"] == "captured" and isinstance(response["body"], str))
    body = json.loads(response["body"], object_pairs_hook=_unique_json_object)
    _require(isinstance(body, dict) and set(body) == {"error"} and isinstance(body["error"], dict))
    error = body["error"]
    _require(set(error) == {"message", "type", "param", "code"} and error["type"] == _ORIGIN_BODY_TYPE and
             error["code"] == "invalid_request_error" and error["param"] is None and
             isinstance(error["message"], str) and error["message"].strip())
    provider_request = _REQUEST_ID.search(error["message"])
    return {"origin_request_capture_sha256": request_hash, "origin_error_capture_sha256": digest(response),
            "origin_failure_capture_sha256": digest(failure),
            **({"origin_provider_request_id": provider_request[1].lower()} if provider_request else {})}


def _verified_pretransport_abandonment(prior, receipt, approval, origin, walk_unit_trace):
    target_keys = {"target_run_id", "target_node_attempt_id", "target_unit_attempt_id", "pretransport_abandonments"}
    _require({key: value for key, value in prior.items() if key not in target_keys} ==
             {key: value for key, value in receipt.items() if key not in target_keys})
    previous_id = prior["target_run_id"]
    if previous_id == receipt["target_run_id"]:
        raise ProviderFailure("LOCAL_BALANCE_REISSUE_ALREADY_CLAIMED")
    previous_state = origin.store.read_state(previous_id)
    cause = previous_state.get("error_code")
    if previous_state["status"] != "failed" or cause not in _PRETRANSPORT_ERRORS:
        raise ProviderFailure("LOCAL_BALANCE_REISSUE_ALREADY_CLAIMED")
    claimant = type(origin)(origin.store.root, previous_id)
    state = claimant.state
    _require(state == previous_state and _standard(state) and state.get("parent_run_id") == origin.run_id and
             state["initial_input_hash"] == origin.state["initial_input_hash"] and
             state["execution_config"].get(CONFIG_KEY) == approval)
    node_key, unit_id, wire = (prior[key] for key in ("origin_node_key", "origin_unit_id", "request_sha256"))
    node, attempt = walk_unit_trace(claimant, node_key, unit_id, leaf_status="failed")
    _require(node["status"] == "failed" and attempt.get("error_code") == cause and
             (attempt["node_attempt_id"], attempt["attempt_id"]) ==
             (prior["target_node_attempt_id"], prior["target_unit_attempt_id"]) and
             claimant.capture(claimant.captures(node, unit_id, attempt), "model-balance-reissue-authorized") == prior)

    def same_request(row):
        return row.get("input_hash") == wire or (row.get("node_key"), row.get("unit_id")) == (node_key, unit_id)

    budget = state.get("call_budget", {})
    _require(not call_budget_summary(budget)["budget_stopped"] and
             not any(same_request(row) for row in budget.get("reservations", [])) and
             not any(row["event"].startswith("call.") and same_request(row) for row in claimant.events))
    claimant.unchanged()
    return {"receipt": {key: value for key, value in prior.items() if key != "pretransport_abandonments"},
            "previous_run_error_code": cause, "previous_run_state_sha256": digest(state),
            "verified_no_matching_reservation_or_transport": True}


def authorize_balance_reissue(ctx, config, unit_id, operation, prompt_version, payload, origin, reservation, approval,
                              *, walk_unit_trace, origin_provider):
    """Prove and permanently claim this original call before any new transport."""
    try:
        wire = digest(payload)
        store = _bind_child(ctx, origin, approval, config, unit_id, operation, wire, origin_provider)
        node, attempt = walk_unit_trace(origin, ctx.node_key, unit_id, leaf_status="failed")
        unit = node["units"][unit_id]
        current = ctx.node_record_snapshot()["units"][unit_id]
        _require(current["status"] == "running" and current["input_hash"] == unit["input_hash"] and
                 current["attempts"][-1]["attempt_id"] == ctx._active_unit["unit_attempt_id"] and
                 "output_ref" not in unit and "output_hash" not in unit)
        call_id = approval["origin_call_id"]
        failed = _reservation_and_events(origin, node, unit_id, attempt, reservation, call_id, wire, operation, prompt_version)
        captures = _rejection_captures(origin, node, unit_id, attempt, reservation, payload, failed)
        path = store.resolve(f"deepseek-balance-reissue/{call_id}.json")
        receipt = {"schema_version": VERSION, "origin_run_id": origin.run_id, "target_run_id": ctx.run_id,
                   "origin_call_id": call_id, "origin_call_attempt": 1, "origin_node_key": node["key"],
                   "target_node_attempt_id": ctx.attempt_id, "target_unit_attempt_id": ctx._active_unit["unit_attempt_id"],
                   "origin_unit_id": unit_id, "origin_unit_input_sha256": unit["input_hash"], "request_sha256": wire,
                   "operation": operation, "prompt_version": prompt_version,
                   "origin_trace": {key: failed[key] for key in ("trace_id", "span_id")},
                   "origin_http_status": 402, "origin_error_type": _ORIGIN_BODY_TYPE,
                   "origin_reservation_status": _UNKNOWN_SETTLEMENT,
                   "origin_reserved_upper_usd": reservation["estimated_upper_usd"], **captures}
        with process_lock(path.with_suffix(".lock")):
            if path.exists():
                prior = json.loads(path.read_bytes(), object_pairs_hook=_unique_json_object)
                abandoned = _verified_pretransport_abandonment(prior, receipt, approval, origin, walk_unit_trace)
                receipt["pretransport_abandonments"] = [*prior.get("pretransport_abandonments", []), abandoned]
            origin.unchanged()
            atomic_json(path, receipt)
        return receipt
    except (StorageError, ProviderBudgetLedgerError, OSError, ValueError, KeyError, TypeError) as error:
        raise ProviderFailure("LOCAL_BALANCE_REISSUE_EVIDENCE_INVALID") from error
