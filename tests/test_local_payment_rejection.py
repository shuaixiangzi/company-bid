"""Local recovery requires an authentic unsuccessful rejection and a single claim."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from urllib.error import HTTPError, URLError

import pytest

from company_bid.local_model_response_reuse import _LocalOrigin, _origin_provider, walk_unit_trace
from company_bid.local_payment_rejection import CONFIG_KEY, authorize_balance_reissue
from company_bid.provider import ChatConfig, ChatProposalProvider, DEEPSEEK_DIRECT_ENDPOINT, build_json_request
from company_bid.runtime import Executor, NodeSpec, ProviderBudgetError, call_budget_summary
from company_bid.storage import digest


_UNIT = "audit-verification"
_OPERATION = "verify_high_risk_equivalence"
_PROMPT_VERSION = "structured-v1"
_PROMPT = "Check the required response."
_INPUT = {"scope": "frozen source evidence"}
_UNIT_INPUT = {"checked_source": "frozen source"}
_REQUEST_ID = "00000001-2fea-4147-8f9e-e2898d28bcae"
_ERROR_BODY = {"error": {"message": f"Insufficient Balance (request_id: {_REQUEST_ID})",
                         "type": "insufficient_balance_error", "param": None, "code": "invalid_request_error"}}


def rejected_origin(tmp_path, monkeypatch, *, status=402, body=_ERROR_BODY, success=False, endpoint=DEEPSEEK_DIRECT_ENDPOINT):
    monkeypatch.setenv("TEST_BALANCE_KEY", "synthetic-only")
    options = {"endpoint": endpoint, "model": "deepseek-flash", "auth_env": "TEST_BALANCE_KEY",
               "max_attempts": 1, "max_run_calls": 6, "max_run_usd": 1.0}
    settings = {"pipeline": "automatic", "run_purpose": "default_automatic_chain",
                "provider": {"mode": "chat_completions", **options}, "debug_capture": True}
    config = ChatConfig(**options)
    calls = []

    def transport(url, payload, key, timeout):
        calls.append(digest(payload))
        if success:
            return {"id": "fixture-result", "choices": [{"finish_reason": "stop",
                     "message": {"content": '{"found": true}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}
        if status is None:
            raise URLError("fixture transport unknown")
        raise HTTPError(url, status, "fixture payment rejection", {}, io.BytesIO(json.dumps(body).encode()))

    caller = ChatProposalProvider(config, transport=transport)

    def node(ctx, value):
        return ctx.run_unit(_UNIT, _UNIT_INPUT, lambda: caller.generate_json(ctx, _INPUT, unit_id=_UNIT,
            prompt_version=_PROMPT_VERSION, system_prompt=_PROMPT, validate=lambda proposal: proposal, task_type=_OPERATION))

    executor = Executor(tmp_path, [NodeSpec("N3", "fixture-v1", node, config_keys=())], settings)
    parent = executor.create_run({"source": "immutable"})
    state = executor.execute(parent)
    reservation, = state["call_budget"]["reservations"]
    assert calls == [reservation["input_hash"]]
    return executor, state, settings, config, reservation


def child_run(executor, parent, settings, config, reservation, *, test_case=None):
    root = executor.store.root
    expected = {"origin_run_id": parent["run_id"], "origin_call_id": reservation["call_id"],
                "request_sha256": reservation["input_hash"]}
    approval = {**expected, "origin_run_id": "f" * 32} if test_case == "other_parent" else expected

    def node(ctx, value):
        def authorize():
            origin = _LocalOrigin(root, parent["run_id"])
            if test_case == "missing_error_capture":
                for row in origin.node("N3")["attempts"][-1]["captures"]:
                    if row["name"].startswith("response-error-"):
                        row["name"] = "not-the-required-error"
            if test_case == "invented_usage":
                failure = next(row for row in origin.events if row["event"] == "call.failed")
                failure["input_tokens"] = 0
            if test_case == "other_failure":
                origin.events.append({"event": "call.failed", "error_code": "PROVIDER_NETWORK_ERROR", "call_id": "c" * 32})
            task = {**_INPUT, "extra": True} if test_case == "changed_wire" else _INPUT
            receipt = authorize_balance_reissue(ctx, config, _UNIT, _OPERATION, _PROMPT_VERSION,
                build_json_request(config, task, _PROMPT), origin, reservation, approval,
                walk_unit_trace=walk_unit_trace, origin_provider=_origin_provider)
            if test_case in {"zero_transport_budget_failure", "budget_failure_missing_proof"}:
                if test_case == "zero_transport_budget_failure":
                    ctx.capture("model-balance-reissue-authorized", receipt)
                raise ProviderBudgetError("Fixture budget declined before transport.")
            return receipt

        unit_input = {**_UNIT_INPUT, "extra": True} if test_case == "changed_unit" else _UNIT_INPUT
        return ctx.run_unit(_UNIT, unit_input, authorize)

    child = Executor(root, [NodeSpec("N3", "fixture-v1", node, config_keys=())],
                     {**settings, **({CONFIG_KEY: approval} if test_case != "no_approval" else {})})
    return child, child.fork(parent["run_id"], "N3")


def test_one_authentic_claim_is_shared_across_concurrent_sibling_runs(tmp_path, monkeypatch):
    executor, parent, settings, config, reservation = rejected_origin(tmp_path, monkeypatch)
    origin_path = executor.store.run_dir(parent["run_id"])
    files = ("state.json", "events.jsonl", "spans.jsonl")
    evidence = {name: (origin_path / name).read_bytes() for name in files}
    children = [child_run(executor, parent, settings, config, reservation) for _ in range(2)]

    def run(pair):
        child, identity = pair
        return child.execute(identity)

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(run, children))
    accepted, = [state for state in states if state["status"] == "succeeded"]
    assert len([state for state in states if state["status"] == "failed"]) == 1
    assert all(not state.get("call_budget") for state in states)
    claim_path = tmp_path / "deepseek-balance-reissue" / f"{reservation['call_id']}.json"
    claim = json.loads(claim_path.read_bytes())
    assert claim["target_run_id"] == accepted["run_id"]
    assert claim["origin_provider_request_id"] == _REQUEST_ID
    assert claim["origin_reserved_upper_usd"] == reservation["estimated_upper_usd"]
    assert call_budget_summary(parent["call_budget"])["unknown_reserved_upper_usd"] == reservation["estimated_upper_usd"]
    assert all((origin_path / name).read_bytes() == binary for name, binary in evidence.items())

    later, identity = child_run(executor, parent, settings, config, reservation)
    assert later.execute(identity)["error_code"] == "LOCAL_BALANCE_REISSUE_ALREADY_CLAIMED"
    assert json.loads(claim_path.read_bytes()) == claim


def test_localized_provider_message_needs_no_provider_request_id(tmp_path, monkeypatch):
    body = {"error": {**_ERROR_BODY["error"], "message": "当前账户余额不足，请充值。"}}
    executor, parent, settings, config, reservation = rejected_origin(tmp_path, monkeypatch, body=body)
    child, identity = child_run(executor, parent, settings, config, reservation)
    assert child.execute(identity)["status"] == "succeeded"
    assert "origin_provider_request_id" not in child.output(identity)


@pytest.mark.parametrize("predecessor_is_verified", [True, False])
def test_claim_can_move_to_a_sibling_only_with_proof_of_no_matching_transport(tmp_path, monkeypatch, predecessor_is_verified):
    executor, parent, settings, config, reservation = rejected_origin(tmp_path, monkeypatch)
    case = "zero_transport_budget_failure" if predecessor_is_verified else "budget_failure_missing_proof"
    claimant, old_id = child_run(executor, parent, settings, config, reservation, test_case=case)
    before = claimant.execute(old_id)
    assert before["error_code"] == "PROVIDER_RUN_BUDGET_EXCEEDED" and not before.get("call_budget")
    claim_path = tmp_path / "deepseek-balance-reissue" / f"{reservation['call_id']}.json"
    initial = json.loads(claim_path.read_bytes())
    replacement, replaced_id = child_run(executor, parent, settings, config, reservation)
    after = replacement.execute(replaced_id)
    actual = json.loads(claim_path.read_bytes())
    if predecessor_is_verified:
        assert after["status"] == "succeeded" and actual["target_run_id"] == replaced_id
        prior, = actual["pretransport_abandonments"]
        assert prior == {"receipt": initial, "previous_run_error_code": before["error_code"],
                         "previous_run_state_sha256": digest(before), "verified_no_matching_reservation_or_transport": True}
    else:
        assert after["status"] == "failed"
        assert actual == initial


@pytest.mark.parametrize("test_case", [
    "no_approval", "other_parent", "changed_wire", "changed_unit", "other_failure",
    "missing_error_capture", "invented_usage", "bad_status", "wrong_error_type",
    "network_unknown", "successful_original", "unofficial_endpoint",
])
def test_refuse_incomplete_evidence_and_nonpayment_failures(tmp_path, monkeypatch, test_case):
    options = {
        "bad_status": {"status": 403}, "wrong_error_type": {"body": {"error": {"type": "different"}}},
        "network_unknown": {"status": None}, "successful_original": {"success": True},
        "unofficial_endpoint": {"endpoint": "https://example.invalid/chat/completions"},
    }.get(test_case, {})
    executor, parent, settings, config, reservation = rejected_origin(tmp_path, monkeypatch, **options)
    child, identity = child_run(executor, parent, settings, config, reservation, test_case=test_case)
    assert child.execute(identity)["status"] == "failed"
    assert not (tmp_path / "deepseek-balance-reissue" / f"{reservation['call_id']}.json").exists()
