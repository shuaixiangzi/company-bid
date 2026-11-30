import json

import pytest

from company_bid import writing_reference_reuse
from company_bid.local_model_response_reuse import CONFIG_KEY, bind_local_model_response_reuse, frozen_policy
from company_bid.provider import ChatConfig, ChatProposalProvider, DEEPSEEK_DIRECT_ENDPOINT
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import digest


@pytest.mark.parametrize(("variant", "failure"), [
    ("equivalent", None),
    ("changed_data", "LOCAL_MODEL_REUSE_WRITING_PREFIX_DATA_CHANGED"),
    ("borrowed_artifact", "LOCAL_MODEL_REUSE_WRITING_PREFIX_REFERENCE_UNVERIFIED"),
    ("tampered_artifact", "LOCAL_MODEL_REUSE_WRITING_PREFIX_EVIDENCE_UNAVAILABLE"),
    ("wrong_source", "LOCAL_MODEL_REUSE_WRITING_PREFIX_UPSTREAM_BINDING_CHANGED"),
    ("changed_unit_input", "LOCAL_MODEL_REUSE_WRITING_INPUT_CHANGED"),
])
def test_paid_writing_reuse_binds_only_real_equivalent_prefix_artifacts(tmp_path, monkeypatch, variant, failure):
    options = {"endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": "deepseek-flash", "max_attempts": 1,
               "max_run_calls": 4, "max_run_usd": 1.0}
    settings = {"pipeline": "automatic", "run_purpose": "default_automatic_chain", "debug_capture": True,
                "provider": {"mode": "chat_completions", **options}}
    monkeypatch.setenv("COMPANY_BID_API_KEY", "test-key")
    calls = []

    def transport(endpoint, payload, key, timeout):
        calls.append(digest(payload))
        return {"id": "recorded-response", "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}

    provider = ChatProposalProvider(ChatConfig(**options), transport=transport)
    plan = {"sources": [], "tasks": {}}
    actual = {"manifest": {"tender": "one"}, "parsed": {"pages": [1]}}
    old_ref = None
    verified_prefixes = []
    verify_prefix = writing_reference_reuse._verify_prefix

    def verify(store, state):
        verified_prefixes.append(state["run_id"])
        return verify_prefix(store, state)

    monkeypatch.setattr(writing_reference_reuse, "_verify_prefix", verify)

    def specifications(*, historical):
        def extract(ctx, value):
            return {"extracted": {"requirements": ["requirement-1"]},
                    "diagnostic": "changed" if not historical and variant == "changed_data" else "identical"}

        def prepare(ctx, value):
            parsed_hash = digest(actual["parsed"])
            output = {"prepared": {"sections": ["section-1"]},
                      "report": {"parsed_hash": parsed_hash, "project_constraints": plan}}
            source = {"requirements": ["wrong"]} if not historical and variant == "wrong_source" else value["extracted"]
            selected = ctx.run_unit("plan-assemble", {"manifest": actual["manifest"], "parsed_hash": parsed_hash,
                                    "extracted": source}, lambda: output)
            return {"prepared": selected["prepared"]}

        def write(ctx, value):
            nodes = {node["key"]: node for node in ctx._state["nodes"]}
            unit = nodes["N3"]["units"]["plan-assemble"]
            n2 = old_ref if not historical and variant == "borrowed_artifact" else nodes["N2"]["output_ref"]
            if not historical and variant == "tampered_artifact":
                ctx.executor.store.resolve(n2["path"]).write_bytes(b"{}")
            selected = {"N1": nodes["N1"]["output_ref"], "N2": n2, "N3_plan_input": unit["input_ref"],
                        "N3_plan_output": unit["output_ref"]}
            for unit_id in ("write-1", "write-2"):
                unit_input = {"project_constraint_artifact_refs": selected, "project_constraint_plan_sha256": digest(plan),
                              "scope": "modified" if not historical and variant == "changed_unit_input" else "same"}
                ctx.run_unit(unit_id, unit_input, lambda: provider.generate_json(ctx, {"unit": unit_id},
                    unit_id=unit_id, prompt_version="writer-v1", system_prompt="Write from the project sources.",
                    validate=lambda proposal: proposal, task_type="writing"))
            return {"verified": True}

        version = "1" if historical else "2"
        return [NodeSpec("N1", "stable", lambda ctx, value: actual, config_keys=()),
                NodeSpec("N2", version, extract, config_keys=()), NodeSpec("N3", version, prepare, config_keys=()),
                NodeSpec("N4", version, write, config_keys=("provider",))]

    original = Executor(tmp_path, specifications(historical=True), settings)
    old_id = original.create_run({"project": "one"})
    old = original.execute(old_id)
    assert old["status"] == "succeeded" and len(calls) == 2
    old_ref = old["nodes"][1]["output_ref"]
    earlier = {name: (original.store.run_dir(old_id) / name).read_bytes() for name in ("state.json", "events.jsonl", "spans.jsonl")}
    replay = Executor(tmp_path, specifications(historical=False), {**settings, CONFIG_KEY: frozen_policy()})
    run_id = replay.fork(old_id, "N2")
    bind_local_model_response_reuse(replay, run_id)
    state = replay.execute(run_id)
    assert len(calls) == 2
    assert not state.get("call_budget")
    assert all((original.store.run_dir(old_id) / name).read_bytes() == content for name, content in earlier.items())
    captures = state["nodes"][-1]["attempts"][-1]["captures"]
    if failure:
        assert state["status"] == "failed"
        assert state["error_code"] == "LOCAL_MODEL_REUSE_PAID_REQUEST_BLOCKED"
        rejected, = [replay.store.read_json(row["ref"]) for row in captures if row["name"] == "model-response-rejected"]
        assert rejected["error_code"] == failure and rejected["origin_run_id"] == old_id
    else:
        assert state["status"] == "succeeded"
        proofs = [replay.store.read_json(row["ref"]) for row in captures if row["name"] == "model-response-origin"]
        assert {row["request_sha256"] for row in proofs} == set(calls)
        assert verified_prefixes == [old_id, run_id]
        for row in proofs:
            refs = row["writing_reference_rebinding"]["artifacts"]
            assert refs["N1"]["origin"] == refs["N1"]["current"]
            assert refs["N2"]["origin"]["producer_run_id"] == old_id
            assert refs["N2"]["current"]["producer_run_id"] == run_id
            assert refs["N3_plan_input"]["origin"]["sha256"] == refs["N3_plan_input"]["current"]["sha256"]
            assert refs["N3_plan_input"]["origin"]["artifact_id"] != refs["N3_plan_input"]["current"]["artifact_id"]
