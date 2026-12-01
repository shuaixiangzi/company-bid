"""Authenticate purchased responses when resuming a standard CLI lineage."""
import json
import os
import re
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .diagnostic_replay import _OriginRun, _one, _require
from .local_payment_rejection import CONFIG_KEY as BALANCE_REISSUE_KEY, authorize_balance_reissue
from .observability import redact_payload
from .provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from .runtime import call_budget_summary
from .storage import StorageError, digest
from .writing_reference_reuse import WritingReferenceProofs


CONFIG_KEY = "reuse_ancestor_model_responses"
VERSION = "local-ancestor-model-response.v4"
_WRITING_SYNTAX_FAILURE = "PROVIDER_SCHEMA_INVALID"


def frozen_policy():
    implementation = Path(__file__)
    balance_path = implementation.with_name("local_payment_rejection.py")
    writing_decoder = implementation.with_name("writing_response_json.py")
    writing_references = implementation.with_name("writing_reference_reuse.py")
    return {"schema_version": VERSION, "implementation_sha256": sha256(implementation.read_bytes()).hexdigest(),
            "payment_rejection_sha256": sha256(balance_path.read_bytes()).hexdigest(),
            "writing_decoder_sha256": sha256(writing_decoder.read_bytes()).hexdigest(),
            "writing_references_sha256": sha256(writing_references.read_bytes()).hexdigest()}


def balance_reissue_approval(store, run_id, call_id, from_node):
    state = store.read_state(run_id)
    matches = [row for row in _model_reservations(state) if row["call_id"] == call_id]
    if (not _standard(state) or state["status"] != "failed" or len(matches) != 1
            or not re.fullmatch(r"[a-f0-9]{32}", call_id)):
        raise ProviderFailure("LOCAL_MODEL_BALANCE_REISSUE_ORIGIN_INVALID")
    row = matches[0]
    if row["node_key"] != from_node or not re.fullmatch(r"[a-f0-9]{64}", row.get("input_hash") or ""):
        raise ProviderFailure("LOCAL_MODEL_BALANCE_REISSUE_ORIGIN_INVALID")
    return {"origin_run_id": run_id, "origin_call_id": call_id, "request_sha256": row["input_hash"]}


def bind_local_model_response_reuse(executor, run_id):
    if CONFIG_KEY not in executor.execution_config:
        return
    try:
        state = executor.store.read_state(run_id)
        remaining = [node["key"] for node in state["nodes"][state.get("cursor", 0):]
                     if node.get("status") != "succeeded"]
    except Exception:  # noqa: BLE001 - an unreadable state is reported by the executor itself
        remaining = None
    if remaining is not None and not set(remaining) & {"N0", "N1", "N2", "N3", "N4"}:
        # Only the renderer is left (for example an admitted N6-only reissue).
        # No provider request can be issued, so a changed reuse implementation
        # is not a reason to refuse the remaining deterministic node.
        return
    if executor.execution_config[CONFIG_KEY] != frozen_policy():
        raise ProviderFailure("LOCAL_MODEL_REUSE_CONFIG_INVALID")
    replay = _AncestorResponses(executor.store, run_id)
    executor.store.replay_model_response = replay.revalidate
    executor.store.ancestor_paid_writing_units = frozenset(unit_id for node, unit_id in replay.by_unit if node == "N4")


def _standard(state):
    config = state["execution_config"]
    return (state.get("artifact_scope", "standard") == "standard"
            and config.get("pipeline") == "automatic"
            and config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN
            and not config.get("diagnostic_replay")
            and config.get("platform_backend") is None
            and config.get("debug_capture", True) is True
            and state.get("capture_policy") is True
            and state.get("config_hash") == digest(config))


def _model_reservations(state):
    budget = state.get("call_budget", {})
    call_budget_summary(budget)
    return [row for row in budget.get("reservations", []) if row["input_usd_per_million"] is not None]


class _LocalOrigin(_OriginRun):
    """Check the frozen capture alongside the independent transport digest."""

    def __init__(self, root, run_id):
        super().__init__("local-ancestor", root, run_id)
        self.request = None

    def wire_capture(self, node, unit_id, attempt, row, payload):
        name = f"request-{row['call_id']}-{row['call_attempt']}"
        captured = super().capture(self.captures(node, unit_id, attempt), name)
        # The capture writer also canonicalizes URLs in string-valued prompt
        # fields. Do not guess the wire using only a normalized capture.
        _require(digest(payload) == row["input_hash"] and redact_payload(payload) == captured)
        return name, digest(captured)

    def verified_call(self, node, unit_id, attempt, row, payload):
        name, capture_hash = self.wire_capture(node, unit_id, attempt, row, payload)
        self.request = (name, payload)
        try:
            return self.call(node, unit_id, attempt, row["call_id"], row["call_attempt"], passed=True), capture_hash
        finally:
            self.request = None

    def failed_writing_call(self, node, unit_id, attempt, row, payload):
        """Authenticate a settled, complete response rejected by JSON decoding."""
        call_id, call_attempt = row["call_id"], row["call_attempt"]
        _require(re.fullmatch(r"[0-9a-f]{32}", call_id) and type(call_attempt) is int and call_attempt == 1)
        _, capture_hash = self.wire_capture(node, unit_id, attempt, row, payload)
        suffix = f"{call_id}-{call_attempt}"
        captures = self.captures(node, unit_id, attempt)
        related = [capture for capture in captures if call_id in capture["name"]]
        names = {f"{kind}-{suffix}" for kind in ("request", "response", "failure")}
        _require(len(related) == len(names) and {item["name"] for item in related} == names
                 and all(item["ref"]["path"].startswith(f"runs/{self.run_id}/artifacts/") for item in related))
        response = self.capture(related, f"response-{suffix}")
        failure = self.capture(related, f"failure-{suffix}")
        _require(failure == {"status": "failed", "error_code": _WRITING_SYNTAX_FAILURE,
                             "call_id": call_id, "call_attempt": call_attempt, "unit_id": unit_id})

        node_attempt = _one(item for item in node["attempts"] if item["attempt_id"] == attempt["node_attempt_id"])
        job = _one(item for item in self.state["execution_attempts"] if item["attempt_id"] == node_attempt["job_attempt_id"])
        _require(node_attempt["status"] in {"succeeded", "failed"} and job["status"] in {"succeeded", "failed", "paused_debug"}
                 and node_attempt.get("ended_at") and job.get("ended_at") and job["trace_status"] == "captured"
                 and job["trace_id"] == node_attempt["trace_id"] == attempt["trace_id"])
        previous = None
        if attempt["status"] == "succeeded":
            recovery = _one(item for item in captures if item["name"] == "writing-syntax-revalidated")
            _require(recovery["ref"]["path"].startswith(f"runs/{self.run_id}/artifacts/")
                     and recovery.get("job_attempt_id") == job["attempt_id"] and recovery.get("node_key") == "N4")
            previous = self.capture([recovery], recovery["name"])
            expected = {"unit_id": unit_id, "origin_call_id": call_id, "origin_call_attempt": call_attempt,
                        "origin_response_sha256": row["response_sha256"]}
            _require(set(previous) == set(expected) | {"recovered_candidate_sha256", "validated_output_sha256"}
                     and all(previous[key] == value for key, value in expected.items())
                     and all(re.fullmatch(r"[0-9a-f]{64}", previous[key]) for key in
                             ("recovered_candidate_sha256", "validated_output_sha256")))
        else:
            _require(self.state["status"] == node["status"] == node_attempt["status"] == job["status"] == "failed"
                     and attempt["error_type"] == "ProviderFailure" and attempt["error_code"] == _WRITING_SYNTAX_FAILURE
                     and not {"output_hash", "output_ref"}.intersection(node["units"][unit_id]))
        events = [event for event in self.events if event.get("call_id") == call_id and event["event"].startswith("call.")]
        _require([event["event"] for event in events] ==
                 ["call.reserved", "call.started", "call.usage_recorded", "call.failed"])
        reserved, started, paid, terminal = events
        identity = {"run_id": self.run_id, "node_key": "N4", "node_attempt_id": node_attempt["attempt_id"],
                    "job_attempt_id": job["attempt_id"], "unit_id": unit_id, "unit_attempt_id": attempt["attempt_id"],
                    "trace_id": attempt["trace_id"], "call_id": call_id, "call_attempt": call_attempt}
        _require(all(all(event.get(key) == value for key, value in identity.items()) for event in events)
                 and reserved.get("status") == "admitted" and reserved.get("span_id") == attempt["span_id"]
                 and started["span_id"] == paid["span_id"] == terminal["span_id"] and "http_status" not in terminal)
        for key in ("input_hash", "model", "operation", "prompt_version", "provider"):
            _require(started.get(key) == terminal.get(key))
        span = self.span(terminal["trace_id"], terminal["span_id"])
        span_keys = (identity.keys() - {"run_id", "trace_id"}) | {"input_hash", "output_hash", "validation_status",
                                                                 "error_code", "operation", "prompt_version", "model"}
        _require(span["name"] == "provider.call" and span["status"] == "ERROR"
                 and span["parent_span_id"] == attempt["span_id"]
                 and all(span["attributes"].get(key) == terminal.get(key) for key in span_keys))
        usage = {"input_tokens": response["usage"]["prompt_tokens"], "output_tokens": response["usage"]["completion_tokens"],
                 "total_tokens": response["usage"]["total_tokens"]}
        response_hash = digest(response)
        _require(terminal.get("validation_status") == "failed" and terminal.get("error_code") == _WRITING_SYNTAX_FAILURE
                 and row["input_hash"] == terminal.get("input_hash") == paid.get("input_hash")
                 and response_hash == terminal.get("output_hash") == paid.get("output_hash")
                 and paid.get("status") == "known_usage_cost_estimate" and usage == row["usage"]
                 and all(paid.get(key) == value for key, value in usage.items()))
        choice = _one(response["choices"])
        content = choice["message"]["content"]
        _require(choice.get("finish_reason") == "stop" and isinstance(content, str))
        try:
            json.loads(content)
        except json.JSONDecodeError:
            pass
        else:
            raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_SYNTAX_NOT_PROVEN")
        return {"request": payload, "response": response, "terminal": terminal, "content": content,
                "failure_sha256": digest(failure), "previous_recovery": previous}, capture_hash

    def capture(self, captures, name):
        if self.request is not None and self.request[0] == name:
            return self.request[1]
        return super().capture(captures, name)


def _origin_provider(settings, node, operation):
    writer = settings.get("provider", {})
    structured = settings.get("structured_provider", writer)
    if node == "N2" or node == "N3" and operation in {
            "resolve_format_ambiguity", "extract_high_risk_checklist", "verify_high_risk_equivalence"}:
        return structured
    if node == "N3" and operation == "map_form_fields":
        return settings.get("mapping_provider") or structured
    if node == "N3" and operation == "material_semantic_recall":
        recall = settings["planning"]["semantic_material_recall"]
        _require(recall.get("enabled") is True and recall.get("recorded_source") is None)
        return {"mode": "chat_completions", **recall["provider"]}
    if node == "N4" and operation == "writing":
        return writer
    raise ProviderFailure("LOCAL_MODEL_REUSE_OPERATION_UNSUPPORTED")


def _require_direct_provider(config, origin, node, operation):
    provider = _origin_provider(origin.state["execution_config"], node, operation)
    _require(config.endpoint == DEEPSEEK_DIRECT_ENDPOINT and config.model == DEEPSEEK_DIRECT_MODEL
             and provider.get("mode") == "chat_completions"
             and provider.get("endpoint") == config.endpoint and provider.get("model") == config.model)


def walk_unit_trace(origin, node_key, unit_id, *, leaf_status="succeeded"):
    # A completed leaf can precede a failure in its enclosing orchestration.
    # Authenticate each enclosing span against its own outcome and checkpoint.
    node, unit, _, _, _ = origin.unit(node_key, unit_id, successful=False)
    node_attempts = {attempt["attempt_id"]: attempt for attempt in node["attempts"]}
    enclosing = {attempt["span_id"]: (other_id, attempt) for other_id, other in node["units"].items()
                 for attempt in other["attempts"] if attempt.get("span_id")}
    seen = set()
    active_attempt = unit["attempts"][-1]
    _require(unit["status"] == active_attempt["status"] == leaf_status)
    attempt = active_attempt
    outer_attempt = node_attempts[active_attempt["node_attempt_id"]]
    while unit_id not in seen:
        seen.add(unit_id)
        _require(attempt.get("ended_at") and attempt["input_hash"] == unit["input_hash"]
                 and attempt["node_attempt_id"] == outer_attempt["attempt_id"] and attempt["trace_id"] == outer_attempt["trace_id"])
        span = origin.span(attempt["trace_id"], attempt["span_id"])
        attrs = span["attributes"]
        _require(span["name"] == "unit." + node_key and attrs.get("node_key") == node_key
                 and attrs.get("unit_id") == unit_id and attrs.get("unit_attempt_id") == attempt["attempt_id"]
                 and attrs.get("node_attempt_id") == attempt["node_attempt_id"] and attrs.get("input_hash") == unit["input_hash"])
        if attempt["status"] == "succeeded":
            checkpoint = origin.checkpoint(unit, node_key, unit_id)
            _require(span["status"] != "ERROR" and attempt["output_hash"] == attrs.get("output_hash") == unit["output_hash"]
                     and checkpoint["node_attempt_id"] == attempt["node_attempt_id"])
        else:
            _require(attempt["status"] == "failed" and span["status"] == "ERROR" and "output_hash" not in attempt)
            failed = _one(event for event in origin.events if event["event"] == "unit.failed"
                          and event.get("unit_attempt_id") == attempt["attempt_id"])
            _require(failed.get("error_code") == attempt["error_code"] and failed.get("unit_id") == unit_id
                     and failed.get("trace_id") == attempt["trace_id"] and failed.get("span_id") == attempt["span_id"]
                     and failed.get("input_hash") == unit["input_hash"] and failed.get("node_attempt_id") == attempt["node_attempt_id"]
                     and failed.get("node_key") == node_key)
        outer_span = span.get("parent_span_id")
        if outer_span == outer_attempt["span_id"]:
            _require(origin.span(attempt["trace_id"], outer_span)["name"] == "node." + node_key)
            return node, active_attempt
        _require(outer_span in enclosing)
        unit_id, attempt = enclosing[outer_span]
        _, unit, _, _, _ = origin.unit(node_key, unit_id, successful=False)
    raise ProviderFailure("LOCAL_MODEL_REUSE_UNIT_TRACE_CYCLE")


class _AncestorResponses:
    def __init__(self, store, run_id):
        self.by_wire = {}
        self.by_unit = {}
        self.proof_lock = Lock()
        self.writing_reference_proofs = WritingReferenceProofs()
        state = store.read_state(run_id)
        if not _standard(state) or not state.get("parent_run_id"):
            raise ProviderFailure("LOCAL_MODEL_REUSE_STANDARD_FORK_REQUIRED")
        if state["status"] in {"failed", "running"} and _model_reservations(state):
            # A failed or interrupted paid attempt remains inspectable and
            # reusable only from an explicitly created child of that run.
            raise ProviderFailure("LOCAL_MODEL_REUSE_NEW_FORK_REQUIRED")
        scope = state["initial_input_hash"]
        seen = {run_id}
        while parent_id := state.get("parent_run_id"):
            if parent_id in seen:
                raise ProviderFailure("LOCAL_MODEL_REUSE_LINEAGE_INVALID")
            seen.add(parent_id)
            state = store.read_state(parent_id)
            if (not _standard(state) or state["initial_input_hash"] != scope
                    or state["status"] not in {"failed", "succeeded", "paused_debug"}):
                raise ProviderFailure("LOCAL_MODEL_REUSE_LINEAGE_INVALID")
            reservations = _model_reservations(state)
            if not reservations:
                continue
            origin = _LocalOrigin(store.root, parent_id)
            for row in reservations:
                key = (row["node_key"], row["unit_id"])
                self.by_unit.setdefault(key, []).append((origin, row))
                self.by_wire.setdefault(row["input_hash"], []).append((origin, row))

    def revalidate(self, ctx, config, unit_id, operation, prompt_version, payload, validate):
        wire = digest(payload)
        key = (ctx.node_key, unit_id)
        by_wire = self.by_wire.get(wire, [])
        if not by_wire and key not in self.by_unit:
            return None
        selected_run_id = None
        try:
            matches = [(origin, row) for origin, row in by_wire if (row["node_key"], row["unit_id"]) == key]
            _require(bool(matches), "LOCAL_PAID_SCOPE_CHANGED")
            # Multiple historical attempts may exist. Never dispatch a paid
            # request if an earlier authentic response cannot be recovered.
            candidates = [(origin, row) for origin, row in matches
                          if any(e.get("event") == "call.completed" and e.get("call_id") == row["call_id"]
                                 and e.get("call_attempt") == row["call_attempt"] for e in origin.events)]
            if not candidates and len(by_wire) == 1:
                approval = ctx.execution_config.get(BALANCE_REISSUE_KEY)
                origin, row = matches[0]
                expected = {"origin_run_id": origin.run_id, "origin_call_id": row["call_id"], "request_sha256": wire}
                if approval == expected and origin.run_id == ctx._state.get("parent_run_id"):
                    self.authorize_balance_reissue(ctx, config, unit_id, operation, prompt_version, payload, origin, row, approval)
                    return None
            failed_writing = not candidates and ctx.node_key == "N4" and operation == "writing" and len(matches) == 1
            if failed_writing:
                candidates = matches
            _require(bool(candidates), "LOCAL_PAID_RESPONSE_UNAVAILABLE")
            origin, row = candidates[0]
            selected_run_id = origin.run_id
            with self.proof_lock:
                candidate, receipt = self.authenticate(ctx, config, unit_id, operation, prompt_version, payload, origin, row,
                                                       failed_writing=failed_writing, writing_references=self.writing_reference_proofs)
        except (ProviderFailure, StorageError, OSError, ValueError, KeyError, TypeError) as error:
            rejected = {"schema_version": VERSION, "request_sha256": wire,
                        "error_code": getattr(error, "code", "LOCAL_MODEL_REUSE_EVIDENCE_INVALID"),
                        "unit_id": unit_id, "origin_run_id": selected_run_id,
                        "new_external_calls": 0}
            _capture(ctx, "model-response-rejected", rejected)
            raise ProviderFailure("LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED") from error

        _capture(ctx, "model-response-origin", receipt)
        metadata = {"reused_from_run_id": origin.run_id, "call_id": row["call_id"], "operation": operation,
                    "prompt_version": prompt_version, "input_hash": wire, "output_hash": row["response_sha256"]}
        with ctx._observer.span("provider.revalidate", ctx._metadata(**metadata), links=[receipt["origin_trace"]]):
            try:
                if failed_writing:
                    from .writing_response_json import decode_writing_candidate

                    try:
                        candidate = decode_writing_candidate(candidate)
                    except (TypeError, ValueError) as error:
                        raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_JSON_UNRESOLVED") from error
                    if not isinstance(candidate, dict):
                        raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_RECOVERY_INVALID")
                    previous = receipt["origin_failure"].get("previous_recovery")
                    if previous is not None and digest(candidate) != previous["recovered_candidate_sha256"]:
                        raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_RECOVERY_CHANGED")
                    _capture(ctx, "model-writing-response-recovered", {
                        "schema_version": VERSION, "origin_call_id": row["call_id"], "origin_response_sha256": row["response_sha256"],
                        "recovered_candidate_sha256": digest(candidate), "new_external_calls": 0})
                proposal = validate(candidate)
                if not isinstance(proposal, dict):
                    raise ProviderFailure("PROVIDER_VALIDATOR_CONTRACT_INVALID")
                if failed_writing and previous is not None and digest(proposal) != previous["validated_output_sha256"]:
                    raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_RECOVERY_CHANGED")
            except Exception:
                ctx.call_event("candidate.revalidation_failed", {**metadata, "validation_status": "failed"})
                raise
            _capture(ctx, "model-response-revalidated", {"schema_version": VERSION,
                "origin_call_id": row["call_id"], "request_sha256": wire, "validated_output_sha256": digest(proposal)})
            ctx.call_event("candidate.revalidated", {**metadata, "validation_status": "passed"})
        return proposal

    def authorize_balance_reissue(self, ctx, config, unit_id, operation, prompt_version, payload, origin, row, approval):
        if not os.environ.get(config.auth_env):
            raise ProviderFailure("PROVIDER_CREDENTIAL_MISSING")
        with self.proof_lock:
            receipt = authorize_balance_reissue(ctx, config, unit_id, operation, prompt_version, payload, origin, row,
                                               approval, walk_unit_trace=walk_unit_trace, origin_provider=_origin_provider)
        _capture(ctx, "model-balance-reissue-authorized", receipt)

    @staticmethod
    def authenticate(ctx, config, unit_id, operation, prompt_version, payload, origin, row, *, failed_writing=False,
                     writing_references=None):
        active = ctx._active_unit
        _require(active is not None and active["unit_id"] == unit_id)
        leaf_status = origin.node(ctx.node_key)["units"][unit_id]["status"] if failed_writing else "succeeded"
        _require(leaf_status in {"failed", "succeeded"})
        node, attempt = walk_unit_trace(origin, ctx.node_key, unit_id, leaf_status=leaf_status)
        unit = node["units"][unit_id]
        current_unit = ctx._record["units"][unit_id]
        rebound = None
        if unit["input_hash"] != current_unit["input_hash"]:
            _require(ctx.node_key == "N4" and operation == "writing" and writing_references is not None)
            rebound = writing_references.prove(ctx, origin, unit, current_unit)
        _require(row["unit_attempt_id"] == attempt["attempt_id"] and row["node_attempt_id"] == attempt["node_attempt_id"])
        _require_direct_provider(config, origin, ctx.node_key, operation)
        if failed_writing:
            _require(config.max_attempts == 1 and config.max_json_syntax_retries == 0)
            call, capture_hash = origin.failed_writing_call(node, unit_id, attempt, row, payload)
        else:
            call, capture_hash = origin.verified_call(node, unit_id, attempt, row, payload)
        terminal = call["terminal"]
        _require(call["request"] == payload and terminal.get("provider") == "chat_completions"
                 and terminal.get("model") == config.model and terminal.get("operation") == operation
                 and terminal.get("prompt_version") == prompt_version
                 and terminal.get("provider_request_id") == call["response"].get("id")
                 and bool(terminal.get("provider_request_id")))
        _require(row["settlement_status"] == "known_usage_cost_estimate"
                 and not row["exceeds_reserved_upper"] and row["response_sha256"] == terminal["output_hash"]
                 and all(terminal.get(key) == value for key, value in row["usage"].items()))
        origin.unchanged()
        receipt = {"schema_version": VERSION, "origin_run_id": origin.run_id,
            "origin_call_id": row["call_id"], "origin_call_attempt": row["call_attempt"], "origin_unit_id": unit_id,
            "origin_unit_input_sha256": unit["input_hash"], "request_sha256": row["input_hash"],
            "origin_request_capture_sha256": capture_hash,
            "response_sha256": row["response_sha256"], "original_known_usage_cost_estimate_usd": row["known_usage_cost_estimate_usd"],
            "origin_trace": {key: terminal[key] for key in ("trace_id", "span_id")}, "new_external_calls": 0}
        if rebound is not None:
            receipt["writing_reference_rebinding"] = rebound
        if failed_writing:
            receipt["origin_failure"] = {"error_code": _WRITING_SYNTAX_FAILURE, "unit_status": unit["status"],
                                         "failure_capture_sha256": call["failure_sha256"]}
            if call["previous_recovery"] is not None:
                receipt["origin_failure"]["previous_recovery"] = call["previous_recovery"]
            return call["content"], receipt
        return call["candidate"], receipt


def _capture(ctx, name, payload):
    if ctx.capture(name, payload)["status"] != "captured":
        raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
