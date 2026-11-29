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
