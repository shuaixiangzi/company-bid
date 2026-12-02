import json

import pytest

from company_bid.local_model_response_reuse import CONFIG_KEY, bind_local_model_response_reuse, frozen_policy
from company_bid.provider import ChatConfig, ChatProposalProvider, DEEPSEEK_DIRECT_ENDPOINT, ProviderFailure
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import digest


@pytest.mark.parametrize("case", ["reused", "reused_failed_container", "changed_wire", "wrong_endpoint", "rejected"])
def test_paid_nested_unit_reuse_has_no_second_transport(tmp_path, monkeypatch, case):
    settings = {"mode": "chat_completions", "endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": "deepseek-flash",
                "max_attempts": 1, "max_run_calls": 6, "max_run_usd": 1.0}
    config = {"pipeline": "automatic", "run_purpose": "default_automatic_chain", "provider": settings,
              "debug_capture": True}
    parent_settings = {**settings, "endpoint": "https://other.example.test/chat/completions"} if case == "wrong_endpoint" else settings
    parent_config = {**config, "structured_provider": parent_settings}
    monkeypatch.setenv("COMPANY_BID_API_KEY", "test-key")
    calls = []

    def transport(endpoint, payload, key, timeout):
        calls.append(digest(payload))
        return {"id": "provider-test-result", "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps({"candidate": 42})}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}

    def node(options, *, original=False):
        provider = ChatProposalProvider(ChatConfig(**{key: value for key, value in options.items() if key != "mode"}),
                                        transport=transport)

        def run(ctx, _):
            def validate(candidate):
                if not original and case == "rejected":
                    raise ProviderFailure("CURRENT_VALIDATOR_REJECTED")
                return candidate

            url = "https://example.test/a?q=one%20two#reference"
            if not original and case == "changed_wire":
                url += "-changed"
            def call():
                return provider.generate_json(ctx, {"url": url}, unit_id="segment", prompt_version="v1",
                                              system_prompt="Extract from the cited text.", validate=validate,
                                              task_type="build_document_map")
            def complete_map():
                result = ctx.run_unit("segment", {"scope": 1}, call)
                if original and case == "reused_failed_container":
                    raise ProviderFailure("LATER_NODE_FAILURE")
                return result

            result = ctx.run_unit("map", {"structure": 1}, complete_map)
            if original:
                raise ProviderFailure("LATER_NODE_FAILURE")
            return result

        return NodeSpec("N2", "original" if original else "updated", run, config_keys=("structured_provider",))

    prefix = NodeSpec("N1", "stable", lambda ctx, value: value, config_keys=())
    old = Executor(tmp_path, [prefix, node(parent_settings, original=True)], parent_config)
    parent_id = old.create_run({"tender": "frozen"})
    assert old.execute(parent_id)["error_code"] == "LATER_NODE_FAILURE"
    assert len(calls) == 1
    evidence_names = ("state.json", "events.jsonl", "spans.jsonl")
    initial_evidence = {name: (old.store.run_dir(parent_id) / name).read_bytes() for name in evidence_names}

    child_config = {**config, "structured_provider": settings, CONFIG_KEY: frozen_policy()}
    child = Executor(tmp_path, [prefix, node(settings)], child_config)
    child_id = child.fork(parent_id, "N2")
    bind_local_model_response_reuse(child, child_id)
    state = child.resume(child_id)

    assert len(calls) == 1
    assert not state.get("call_budget")
    assert state["nodes"][0]["reused_from_run_id"] == parent_id
    assert all((old.store.run_dir(parent_id) / name).read_bytes() == content for name, content in initial_evidence.items())
    if case.startswith("reused"):
        assert state["status"] == "succeeded"
        assert child.output(child_id) == {"candidate": 42}
        captures = state["nodes"][1]["attempts"][-1]["captures"]
        origin = next(child.store.read_json(capture["ref"]) for capture in captures if capture["name"] == "model-response-origin")
        assert origin["request_sha256"] == calls[0] != origin["origin_request_capture_sha256"]
        assert origin["new_external_calls"] == 0
    else:
        assert state["status"] == "failed"
        assert state["error_code"] == ("CURRENT_VALIDATOR_REJECTED" if case == "rejected" else "LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED")


@pytest.mark.parametrize("case", ["sealed_failure", "recovered_leaf", "changed_recovery", "truncated"])
def test_paid_writing_syntax_failure_replays_only_authenticated_content(tmp_path, monkeypatch, case):
    from company_bid import writing_response_json

    settings = {"mode": "chat_completions", "endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": "deepseek-flash",
                "max_attempts": 1, "max_json_syntax_retries": 0, "max_run_calls": 1, "max_run_usd": 1.0}
    config = {"pipeline": "automatic", "run_purpose": "default_automatic_chain", "provider": settings, "debug_capture": True}
    monkeypatch.setenv("COMPANY_BID_API_KEY", "test-key")
    wire_content = '{"candidate":[42}'
    normalized = {"candidate": [42]}
    calls = []
    decoded = []

    def decode(content):
        decoded.append(content)
        assert content == wire_content
        return normalized

    monkeypatch.setattr(writing_response_json, "decode_writing_candidate", decode)

    def transport(endpoint, payload, key, timeout):
        calls.append(digest(payload))
        return {"id": "provider-syntax-error-test", "choices": [
            {"finish_reason": "length" if case == "truncated" else "stop", "message": {"content": wire_content}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}

    def writing_node(*, original):
        provider = ChatProposalProvider(ChatConfig(**{key: value for key, value in settings.items() if key != "mode"}),
                                        transport=transport)

        def run(ctx, _):
            def write():
                try:
                    return provider.generate_json(ctx, {"data": 1}, unit_id="write-1", prompt_version="writing-test-v1",
                                                  system_prompt="Write only from supplied evidence.", validate=lambda value: value,
                                                  task_type="writing")
                except ProviderFailure:
                    if not original or case not in {"recovered_leaf", "changed_recovery"}:
                        raise
                    [row] = ctx._state["call_budget"]["reservations"]
                    ctx.capture("writing-syntax-revalidated", {"unit_id": "write-1", "origin_call_id": row["call_id"],
                        "origin_call_attempt": row["call_attempt"], "origin_response_sha256": row["response_sha256"],
                        "recovered_candidate_sha256": digest(normalized),
                        "validated_output_sha256": digest({"candidate": [43]}) if case == "changed_recovery" else digest(normalized)})
                    return normalized
            return ctx.run_unit("write-1", {"input": "stable"}, write)

        return NodeSpec("N4", "original" if original else "updated", run, config_keys=("provider",))

    prefix = NodeSpec("N3", "stable", lambda ctx, value: value, config_keys=())
    old = Executor(tmp_path, [prefix, writing_node(original=True)], config)
    parent_id = old.create_run({"tender": "frozen"})
    prior = old.execute(parent_id)
    assert prior["status"] == ("succeeded" if case in {"recovered_leaf", "changed_recovery"} else "failed")
    evidence_names = ("state.json", "events.jsonl", "spans.jsonl")
    evidence = {name: (old.store.run_dir(parent_id) / name).read_bytes() for name in evidence_names}

    child = Executor(tmp_path, [prefix, writing_node(original=False)], {**config, CONFIG_KEY: frozen_policy()})
    child_id = child.fork(parent_id, "N4")
    bind_local_model_response_reuse(child, child_id)
    assert child.store.ancestor_paid_writing_units == frozenset({"write-1"})
    state = child.resume(child_id)
    assert len(calls) == 1
    assert not state.get("call_budget")
    assert decoded == ([] if case == "truncated" else [wire_content])
    assert all((old.store.run_dir(parent_id) / name).read_bytes() == content for name, content in evidence.items())
    if case in {"sealed_failure", "recovered_leaf"}:
        assert state["status"] == "succeeded"
        assert child.output(child_id) == normalized
        captures = state["nodes"][1]["attempts"][-1]["captures"]
        proof = next(child.store.read_json(cap["ref"]) for cap in captures if cap["name"] == "model-response-origin")
        assert "failure_capture_sha256" in proof["origin_failure"]
        assert ("previous_recovery" in proof["origin_failure"]) == (case == "recovered_leaf")
    else:
        assert state["status"] == "failed"
        assert state["error_code"] == ("LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED" if case == "truncated"
                                       else "LOCAL_MODEL_REUSE_WRITING_RECOVERY_CHANGED")


@pytest.mark.parametrize("case", ["same_response", "changed_wire", "current_rejection", "unrelated_partial"])
def test_paid_high_risk_source_failure_requires_same_wire_and_authentic_interruption(tmp_path, monkeypatch, case):
    from company_bid.decision_trace import observed_handler, record_decision
    from company_bid.high_risk_audit import AUDIT_UNIT, AUDIT_VERSION, EXTRACT_TASK

    provider = {"endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": "deepseek-flash", "max_attempts": 1,
                "max_run_calls": 1, "max_run_usd": 1.0}
    settings = {"pipeline": "automatic", "run_purpose": "default_automatic_chain", "debug_capture": True,
                "provider": {"mode": "chat_completions", **provider}}
    monkeypatch.setenv("COMPANY_BID_API_KEY", "test-key")
    failure = "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"
    unit_id = f"{AUDIT_UNIT}-extract-02"
    answer = {"items": [{"evidence": "原文"}]}
    transported, validated = [], []

    def transport(endpoint, payload, key, timeout):
        transported.append(digest(payload))
        return {"id": "fixture-n3-failure", "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}

    def planning_node(*, old):
        caller = ChatProposalProvider(ChatConfig(**provider), transport=transport)

        @observed_handler
        def plan(ctx, _):
            record_decision("N3", "fixture", "source", "read", "frozen")
            if old and case == "unrelated_partial":
                ctx.capture("other-evidence", {"unrelated": True}, partial=True)
            data = {"producer_version": AUDIT_VERSION, "batch": 2,
                    "sources": [["block", "tender", 1, None, None, "原件"]]}
            if not old and case == "changed_wire":
                data["sources"][0][-1] += "变化"

            def check(candidate):
                if old:
                    raise ProviderFailure(failure)
                validated.append(candidate)
                if case == "current_rejection":
                    raise ProviderFailure("HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE")
                return candidate

            def request():
                return caller.generate_json(ctx, {**data, "task_type": EXTRACT_TASK}, unit_id=unit_id,
                    prompt_version="test-audit-v1", system_prompt="Select original source.", validate=check, task_type=EXTRACT_TASK)

            return ctx.run_unit(unit_id, {"producer_version": AUDIT_VERSION, "request_sha256": digest(data)}, request)

        return NodeSpec("N3", "old" if old else "updated", plan, config_keys=("provider",))

    n2 = NodeSpec("N2", "frozen", lambda ctx, received: received, config_keys=())
    parent = Executor(tmp_path, [n2, planning_node(old=True)], settings)
    parent_id = parent.create_run({"source": "frozen"})
    assert parent.execute(parent_id)["error_code"] == failure
    files = ("state.json", "events.jsonl", "spans.jsonl")
    original = {name: (parent.store.run_dir(parent_id) / name).read_bytes() for name in files}
    child = Executor(tmp_path, [n2, planning_node(old=False)], {**settings, CONFIG_KEY: frozen_policy()})
    child_id = child.fork(parent_id, "N3")

    if case == "unrelated_partial":
        with pytest.raises(ProviderFailure, match="DIAGNOSTIC_REPLAY_SOURCE_DIAGNOSTICS_INCOMPLETE"):
            bind_local_model_response_reuse(child, child_id)
    else:
        bind_local_model_response_reuse(child, child_id)
        state = child.resume(child_id)
        assert not state.get("call_budget")
        if case == "same_response":
            assert state["status"] == "succeeded" and child.output(child_id) == answer
            capture, = [row for row in state["nodes"][1]["attempts"][-1]["captures"] if row["name"] == "model-response-origin"]
            proof = child.store.read_json(capture["ref"])
            assert proof["origin_failure"]["error_code"] == failure
            assert proof["origin_failure"]["n2_output_sha256"] == state["nodes"][0]["output_hash"]
            assert proof["origin_interrupted_decisions"]["status"] == "handler_failed"
            assert proof["new_external_calls"] == 0
        else:
            assert state["status"] == "failed"
            assert state["error_code"] == ("HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE" if case == "current_rejection"
                                           else "LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED")

    assert len(transported) == 1
    assert validated == ([answer] if case in {"same_response", "current_rejection"} else [])
    assert all((parent.store.run_dir(parent_id) / name).read_bytes() == content for name, content in original.items())
