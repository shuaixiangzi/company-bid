from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from company_bid.observability import Observer
from company_bid.platform.model_response_reuse import (
    ModelResponseIndex, _HIGH_RISK_FAILURE_PROOF_VERSION, _HIGH_RISK_SELECTION_INVALID,
)
from company_bid.provider import ProviderFailure
from company_bid.storage import LocalStore, digest


MIDDLE = "b" * 32
UNIT = "n3-high-risk-audit-extract-02"
OPERATION = "extract_high_risk_checklist"
WIRE = {"messages": [{"role": "system", "content": "system"}, {"role": "user", "content": "current wire"}]}


def failed_origin():
    reservation = {"call_id": "historical-call", "call_attempt": 1, "node_key": "N3", "unit_id": UNIT, "call_kind": "model"}
    row = {"run_id": "parent", "status": "failed", "error_code": _HIGH_RISK_SELECTION_INVALID}
    attempt = {"attempt_id": "failed-unit", "status": "failed", "error_type": "ProviderFailure",
               "error_code": _HIGH_RISK_SELECTION_INVALID}
    unit = {"status": "failed", "attempts": [attempt]}
    node = {"key": "N3", "units": {UNIT: unit}}
    state = {"run_id": "parent", "status": "failed", "nodes": [node], "call_budget": {"reservations": [reservation]}}
    call = {"node_key": "N3", "unit_id": UNIT, "call_attempt": 1, "unit_status": "failed",
            "unit_attempt_id": attempt["attempt_id"], "node_status": "failed", "job_attempt_status": "failed",
            "job_trace_status": "captured", "transport_status": "response_received", "simulated": False,
            "settlement_status": "known_usage_cost_estimate"}
    return (row, state, reservation, call), unit


def replay_context():
    captures, links = [], []

    class Context:
        node_key = "N3"
        _state = {"run_id": "child", "parent_run_id": "parent", "fork_from_node": "N3"}

        def capture(self, name, data):
            captures.append((name, data))
            return {"status": "captured"}

        def call_event(self, event, metadata):
            pass

        def _metadata(self, **metadata):
            return metadata

    ctx = Context()
    ctx._observer = SimpleNamespace(span=lambda *args, **kwargs: links.extend(kwargs["links"]) or nullcontext())
    return ctx, captures, links


def make_index(tmp_path):
    store = LocalStore(tmp_path)
    store.claim = SimpleNamespace()
    store.db = SimpleNamespace(model_response_origins=lambda *args: ([], []))
    return ModelResponseIndex(store, {})


@pytest.mark.parametrize("current_accepts", [True, False])
def test_paid_high_risk_failure_has_new_validated_output_only_if_current_validator_accepts(tmp_path, monkeypatch, current_accepts):
    index = make_index(tmp_path)
    ctx, captures, links = replay_context()
    evidence, historical = failed_origin()
    original = deepcopy(evidence)
    trace = {"trace_id": "old-trace", "span_id": "old-provider-span"}
    candidate = {"items": [{"historical_candidate": True}]}

    def authentication(context, evidence, config, unit, operation, prompt, payload, request_hash, *, source_selection_failure):
        assert context is ctx and source_selection_failure and evidence == original
        assert (unit, operation, payload, request_hash) == (UNIT, OPERATION, WIRE, digest(WIRE))
        return candidate, {"origin_run_id": "parent", "origin_call_id": "historical-call", "response_sha256": digest(candidate),
                           "origin_trace": trace, "origin_unit_output_sha256": None,
                           "origin_failure": {"error_code": _HIGH_RISK_SELECTION_INVALID}}

    def validate(raw):
        assert raw is candidate
        if not current_accepts:
            raise ProviderFailure("CURRENT_VALIDATOR_REJECTED")
        return {"items": [{"new_validated_candidate": True}]}

    index.matches["N3", UNIT, digest(WIRE)] = [evidence]
    monkeypatch.setattr(index, "_authenticate", authentication)
    if current_accepts:
        assert index.revalidate(ctx, None, UNIT, OPERATION, "prompt", WIRE, validate) == {
            "items": [{"new_validated_candidate": True}]}
        assert captures[-1][0] == "model-response-revalidated"
        assert ctx._revalidated_model_units == {UNIT}
    else:
        with pytest.raises(ProviderFailure, match="CURRENT_VALIDATOR_REJECTED"):
            index.revalidate(ctx, None, UNIT, OPERATION, "prompt", WIRE, validate)
        assert not hasattr(ctx, "_revalidated_model_units")
        assert [name for name, _ in captures] == ["model-response-origin"]
    assert evidence == original and historical.get("output_ref") is None and links == [trace]


@pytest.mark.parametrize("defect", [
    "grandparent", "same_run", "wrong_fork_node", "different_operation", "transport_error",
    "unknown_cost", "unsealed_job", "other_error", "second_call", "prior_checkpoint",
])
def test_other_paid_failures_cannot_revalidate_or_fall_through_to_transport(tmp_path, defect):
    index = make_index(tmp_path)
    ctx, captures, _ = replay_context()
    evidence, historical = failed_origin()
    row, state, reservation, call = evidence
    operation = OPERATION
    if defect == "grandparent":
        ctx._state["parent_run_id"] = "intermediate"
    elif defect == "same_run":
        ctx._state["run_id"] = row["run_id"]
    elif defect == "wrong_fork_node":
        ctx._state["fork_from_node"] = "N2"
    elif defect == "different_operation":
        operation = "verify_high_risk_equivalence"
    elif defect == "transport_error":
        call["transport_status"] = "transport_failed"
    elif defect == "unknown_cost":
        call["settlement_status"] = "unknown_may_be_charged"
    elif defect == "unsealed_job":
        row["status"] = "running"
    elif defect == "other_error":
        historical["attempts"][0]["error_code"] = "HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE"
    elif defect == "second_call":
        state["call_budget"]["reservations"].append({**reservation, "call_attempt": 2})
    else:
        historical["output_ref"] = {"path": "unsafe output"}
    index.matches["N3", UNIT, digest(WIRE)] = [evidence]
    with pytest.raises(ProviderFailure, match="MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE"):
        index.revalidate(ctx, None, UNIT, operation, "prompt", WIRE, None)
    assert captures[0][0] == "model-response-rejected"
    assert captures[0][1]["evidence"] == "paid_response_unavailable"


@pytest.mark.parametrize("defect", [None, "broken_trace_link", "wrong_ancestor", "changed_current_validation"])
def test_later_child_requires_parent_owned_checkpoint_and_link_to_original_paid_failure(tmp_path, monkeypatch, defect):
    index = make_index(tmp_path)
    ctx, _, _ = replay_context()
    ctx._state.update(parent_run_id=MIDDLE)
    origin, _ = failed_origin()
    job, original_state, reservation, call = origin
    inputs = {"request_sha256": "audit-batch-input"}
    call["unit_input_hash"] = digest(inputs)
    recorded = {"items": [{"proven": "example"}]}
    original_trace = {"trace_id": "f" * 32, "span_id": "e" * 16}
    original_receipt = {"origin_run_id": "parent", "origin_call_id": reservation["call_id"], "origin_call_attempt": 1,
                        "origin_unit_attempt_id": call["unit_attempt_id"], "origin_unit_output_sha256": None,
                        "origin_failure": {"version": _HIGH_RISK_FAILURE_PROOF_VERSION,
                                           "error_code": _HIGH_RISK_SELECTION_INVALID, "unit_status": "failed"},
                        "operation": OPERATION, "current_node_version": "n3-v1", "prompt_version": "prompt",
                        "new_external_calls": 0, "request_sha256": digest(WIRE), "response_sha256": digest(recorded),
                        "origin_trace": original_trace, "origin_request_capture_sha256": digest(WIRE)}
    identities = {"node_key": "N3", "node_attempt_id": "middle-node", "unit_id": UNIT, "unit_attempt_id": "middle-unit"}
    replay_meta = {"reused_from_run_id": "parent", "call_id": reservation["call_id"], "operation": OPERATION,
                   "prompt_version": "prompt", "input_hash": digest(WIRE), "output_hash": digest(recorded)}
    observer = Observer(index.store.root/"runs"/MIDDLE/"attempts"/"1", MIDDLE)
    try:
        with observer.span("unit.N3", identities) as unit_span:
            span_context = unit_span.get_span_context()
            trace_id = format(span_context.trace_id, "032x")
            unit_span_id = format(span_context.span_id, "016x")
            with observer.span("provider.revalidate", {**identities, "trace_id": trace_id, **replay_meta},
                               links=[] if defect == "broken_trace_link" else [original_trace]):
                observer.event("candidate.revalidated", {**identities, **replay_meta, "validation_status": "passed"})
            observer.event("unit.checkpointed", {**identities, "input_hash": digest(inputs), "output_hash": digest(recorded)})
    finally:
        observer.close()
    captures = []
    for name, value in [
        ("model-response-origin", original_receipt),
        ("model-response-revalidated", {"origin_call_id": reservation["call_id"], "request_sha256": digest(WIRE),
                                         "validated_output_sha256": digest(recorded)}),
    ]:
        ref = index.store.put_json(MIDDLE, name, value)
        captures.append({"name": name, "status": "captured", "ref": ref, "hash": ref["sha256"], "trace_id": trace_id,
                         "node_attempt_id": identities["node_attempt_id"], "unit_id": UNIT,
                         "unit_attempt_id": identities["unit_attempt_id"]})
    attempt = {"attempt_id": identities["unit_attempt_id"], "node_attempt_id": identities["node_attempt_id"],
               "trace_id": trace_id, "span_id": unit_span_id, "ended_at": "timestamp", "status": "succeeded",
               "input_hash": digest(inputs), "output_hash": digest(recorded)}
    checkpoint_ref = index.store.put_json(MIDDLE, "checkpoint", {
        "schema_version": "m1.checkpoint.v1", "run_id": MIDDLE, "node_key": "N3", "unit_id": UNIT,
        "node_attempt_id": identities["node_attempt_id"], "producer_version": "n3-v1",
        "data": recorded, "input_hash": digest(inputs), "output_hash": digest(recorded)})
    unit = {"status": "succeeded", "version": "n3-v1", "attempts": [attempt], "input_hash": digest(inputs),
            "output_hash": digest(recorded), "output_ref": checkpoint_ref,
            "input_ref": index.store.put_json(MIDDLE, "unit-input", inputs)}
    node = {"key": "N3", "version": "n3-v1", "units": {UNIT: unit},
            "attempts": [{"attempt_id": identities["node_attempt_id"], "captured": True, "captures": captures,
                          "trace_id": trace_id, "ended_at": "timestamp"}]}
    index.origin_states = {"parent": original_state, MIDDLE: {"run_id": MIDDLE, "status": "failed", "nodes": [node]}}
    index.origin_runs = {"parent": job, MIDDLE: {"status": "failed", "fencing_token": 1,
                                                  "parent_run_id": None if defect == "wrong_ancestor" else "parent"}}
    index.matches["N3", UNIT, digest(WIRE)] = [origin]
    monkeypatch.setattr(index, "_authenticate", lambda *args, **kwargs: (recorded, deepcopy(original_receipt)))
    validator = lambda candidate: ({"items": []} if defect == "changed_current_validation" else candidate)
    if defect:
        with pytest.raises(ProviderFailure, match="MODEL_REUSE_EVIDENCE_INVALID"):
            index.revalidate(ctx, None, UNIT, OPERATION, "prompt", WIRE, validator)
    else:
        assert index.revalidate(ctx, None, UNIT, OPERATION, "prompt", WIRE, validator) == recorded

