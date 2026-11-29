"""Authenticate purchased responses when resuming a standard CLI lineage."""
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .diagnostic_replay import _OriginRun, _require
from .observability import redact_payload
from .provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from .runtime import call_budget_summary
from .storage import StorageError, digest


CONFIG_KEY = "reuse_ancestor_model_responses"
VERSION = "local-ancestor-model-response.v1"


def frozen_policy():
    return {"schema_version": VERSION, "implementation_sha256": sha256(Path(__file__).read_bytes()).hexdigest()}


def bind_local_model_response_reuse(executor, run_id):
    if CONFIG_KEY not in executor.execution_config:
        return
    if executor.execution_config[CONFIG_KEY] != frozen_policy():
        raise ProviderFailure("LOCAL_MODEL_REUSE_CONFIG_INVALID")
    executor.store.replay_model_response = _AncestorResponses(executor.store, run_id).revalidate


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

    def verified_call(self, node, unit_id, attempt, row, payload):
        name = f"request-{row['call_id']}-{row['call_attempt']}"
        captured = super().capture(self.captures(node, unit_id, attempt), name)
        # The capture writer also canonicalizes URLs in string-valued prompt
        # fields. Do not guess the wire using only a normalized capture.
        _require(digest(payload) == row["input_hash"] and redact_payload(payload) == captured)
        self.request = (name, payload)
        try:
            return self.call(node, unit_id, attempt, row["call_id"], row["call_attempt"], passed=True), digest(captured)
        finally:
            self.request = None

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


def _successful_unit(origin, node_key, unit_id):
    # Some gateway calls (for example, Document Map segments) sit under
    # a successful enclosing unit span instead of directly below the node.
    node, unit, _, _, _ = origin.unit(node_key, unit_id, successful=False)
    node_attempts = {attempt["attempt_id"]: attempt for attempt in node["attempts"]}
    enclosing = {attempt["span_id"]: (other_id, other) for other_id, other in node["units"].items()
                 for attempt in other["attempts"][-1:] if attempt.get("span_id")}
    seen = set()
    outer_span = None
    active_attempt = unit["attempts"][-1]
    outer_attempt = node_attempts[active_attempt["node_attempt_id"]]
    while unit_id not in seen:
        seen.add(unit_id)
        _require(unit["status"] == "succeeded")
        attempt = unit["attempts"][-1]
        checkpoint = origin.checkpoint(unit, node_key, unit_id)
        _require(attempt["status"] == "succeeded" and attempt["input_hash"] == unit["input_hash"]
                 and attempt["output_hash"] == unit["output_hash"]
                 and checkpoint["node_attempt_id"] == attempt["node_attempt_id"] == outer_attempt["attempt_id"]
                 and attempt["trace_id"] == outer_attempt["trace_id"])
        span = origin.span(attempt["trace_id"], attempt["span_id"])
        attrs = span["attributes"]
        _require(span["name"] == "unit." + node_key and span["status"] != "ERROR"
                 and attrs.get("unit_id") == unit_id and attrs.get("unit_attempt_id") == attempt["attempt_id"]
                 and attrs.get("input_hash") == unit["input_hash"] and attrs.get("output_hash") == unit["output_hash"]
                 and (outer_span is None or outer_span == span["span_id"]))
        outer_span = span.get("parent_span_id")
        if outer_span == outer_attempt["span_id"]:
            _require(origin.span(attempt["trace_id"], outer_span)["name"] == "node." + node_key)
            return node, active_attempt
        _require(outer_span in enclosing)
        unit_id, unit = enclosing[outer_span]
    raise ProviderFailure("LOCAL_MODEL_REUSE_UNIT_TRACE_CYCLE")


class _AncestorResponses:
    def __init__(self, store, run_id):
        self.by_wire = {}
        self.by_unit = {}
        self.proof_lock = Lock()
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
        try:
            matches = [(origin, row) for origin, row in by_wire if (row["node_key"], row["unit_id"]) == key]
            _require(bool(matches), "LOCAL_PAID_SCOPE_CHANGED")
            # Multiple historical attempts may exist. Never dispatch a paid
            # request if an earlier authentic response cannot be recovered.
            candidates = [(origin, row) for origin, row in matches
                          if any(e.get("event") == "call.completed" and e.get("call_id") == row["call_id"]
                                 and e.get("call_attempt") == row["call_attempt"] for e in origin.events)]
            _require(bool(candidates), "LOCAL_PAID_RESPONSE_UNAVAILABLE")
            origin, row = candidates[0]
            with self.proof_lock:
                candidate, receipt = self.authenticate(ctx, config, unit_id, operation, prompt_version, payload, origin, row)
        except (ProviderFailure, StorageError, OSError, ValueError, KeyError, TypeError) as error:
            rejected = {"schema_version": VERSION, "request_sha256": wire,
                        "error_code": getattr(error, "code", "LOCAL_MODEL_REUSE_EVIDENCE_INVALID"),
                        "new_external_calls": 0}
            _capture(ctx, "model-response-rejected", rejected)
            raise ProviderFailure("LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED") from error

        _capture(ctx, "model-response-origin", receipt)
        metadata = {"reused_from_run_id": origin.run_id, "call_id": row["call_id"], "operation": operation,
                    "prompt_version": prompt_version, "input_hash": wire, "output_hash": row["response_sha256"]}
        with ctx._observer.span("provider.revalidate", ctx._metadata(**metadata), links=[receipt["origin_trace"]]):
            try:
                proposal = validate(candidate)
                if not isinstance(proposal, dict):
                    raise ProviderFailure("PROVIDER_VALIDATOR_CONTRACT_INVALID")
            except Exception:
                ctx.call_event("candidate.revalidation_failed", {**metadata, "validation_status": "failed"})
                raise
            _capture(ctx, "model-response-revalidated", {"schema_version": VERSION,
                "origin_call_id": row["call_id"], "request_sha256": wire, "validated_output_sha256": digest(proposal)})
            ctx.call_event("candidate.revalidated", {**metadata, "validation_status": "passed"})
        return proposal

    @staticmethod
    def authenticate(ctx, config, unit_id, operation, prompt_version, payload, origin, row):
        active = ctx._active_unit
        _require(active is not None and active["unit_id"] == unit_id)
        node, attempt = _successful_unit(origin, ctx.node_key, unit_id)
        unit = node["units"][unit_id]
        _require(unit["input_hash"] == ctx._record["units"][unit_id]["input_hash"])
        _require(row["unit_attempt_id"] == attempt["attempt_id"] and row["node_attempt_id"] == attempt["node_attempt_id"])
        provider = _origin_provider(origin.state["execution_config"], ctx.node_key, operation)
        _require(config.endpoint == DEEPSEEK_DIRECT_ENDPOINT and config.model == DEEPSEEK_DIRECT_MODEL
                 and provider.get("mode") == "chat_completions"
                 and provider.get("endpoint") == config.endpoint and provider.get("model") == config.model)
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
        return call["candidate"], {"schema_version": VERSION, "origin_run_id": origin.run_id,
            "origin_call_id": row["call_id"], "origin_call_attempt": row["call_attempt"], "origin_unit_id": unit_id,
            "origin_unit_input_sha256": unit["input_hash"], "request_sha256": row["input_hash"],
            "origin_request_capture_sha256": capture_hash,
            "response_sha256": row["response_sha256"], "original_known_usage_cost_estimate_usd": row["known_usage_cost_estimate_usd"],
            "origin_trace": {key: terminal[key] for key in ("trace_id", "span_id")}, "new_external_calls": 0}


def _capture(ctx, name, payload):
    if ctx.capture(name, payload)["status"] != "captured":
        raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
