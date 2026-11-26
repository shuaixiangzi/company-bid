"""Verify that the complete automatic chain does not load historical patch code."""
import builtins
import hashlib
from pathlib import Path

import pytest

from company_bid.pipeline import PipelineFailure, build_executor
from company_bid.storage import LocalStore, digest
from test_automatic_pipeline import (
    test_complete_chain_preserves_original_grid_and_trace_and_rerenders_without_calls as _run_complete_chain,
)


LEGACY_MODULES = frozenset({
    "legacy_chain", "extraction_replay_scope", "extraction_failed_scoring_replay",
    "extraction_numbered_clause_replay", "extraction_optional_fields_replay", "extraction_window_lineage",
    "contract_annex_sources", "contract_annex_intro", "contract_annex_list", "contract_annex_numbered_items",
    "contract_annex_predecessor", "contract_operative_line", "contract_operative_line_scope",
    "contract_performance_record", "contract_attachment_citation_split", "contract_acceptance_sources",
    "contract_interested_parties_sources", "contract_heading_only_annex", "contract_optional_fields",
    "native_numbered_clause_spans", "native_reviewed_label_wrap", "response_authority_tail",
    "price_scoring_sources", "response_cover_sources", "response_cell_reflow_sources", "response_letter_sources",
    "response_review_table_sources", "scoring_row_sources",
})


def forbid_history(monkeypatch):
    original_import = builtins.__import__
    original_read = Path.read_text

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("company_bid."):
            modules = {name.split(".")[1]}
        elif level == 1 and (globals or {}).get("__package__") == "company_bid":
            modules = {name} if name else set(fromlist)
        else:
            modules = set()
        if modules & LEGACY_MODULES:
            pytest.fail(f"Default chain imported historical modules: {sorted(modules & LEGACY_MODULES)}")
        return original_import(name, globals, locals, fromlist, level)

    def guarded_read(path, *args, **kwargs):
        if path.suffix == ".py" and path.parent.name == "company_bid" and path.stem in LEGACY_MODULES:
            pytest.fail(f"Default chain read historical implementation: {path.name}")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(Path, "read_text", guarded_read)


def test_default_executor_runs_n0_to_n6_without_history(tmp_path, monkeypatch):
    forbid_history(monkeypatch)
    _run_complete_chain(tmp_path, monkeypatch)
    states = [LocalStore(tmp_path / "runtime").read_state(path.name)
              for path in (tmp_path / "runtime" / "runs").iterdir() if path.is_dir()]
    assert states and all(state["execution_config"]["run_purpose"] == "default_automatic_chain" for state in states)


@pytest.mark.parametrize("purpose", [None, "default_automatic_chain", "diagnostic_replay"])
@pytest.mark.parametrize("key", ["failed_cell_wrap_replay", "response_cover_source_resolution", "contract_annex_intro_source"])
def test_old_keys_require_explicit_legacy_purpose_before_loading_code(tmp_path, monkeypatch, purpose, key):
    forbid_history(monkeypatch)
    config = {"pipeline": "automatic", "extraction": {key: {"unvalidated": True}}}
    if purpose is not None:
        config["run_purpose"] = purpose
    with pytest.raises(PipelineFailure, match="^LEGACY_EXTRACTION_PURPOSE_REQUIRED$"):
        build_executor(tmp_path, config)


def test_fork_cannot_bypass_purpose_isolation(tmp_path, monkeypatch):
    forbid_history(monkeypatch)
    config = {"pipeline": "automatic", "provider": {"mode": "prepared"}}
    executor = build_executor(tmp_path, config)
    parent = executor.create_run({})
    with pytest.raises(PipelineFailure, match="^LEGACY_EXTRACTION_PURPOSE_REQUIRED$"):
        executor.fork(parent, "N0", execution_config={**config, "extraction": {"contract_annex_intro_source": {}}})
    with pytest.raises(PipelineFailure, match="^RUN_PURPOSE_CHANGED_REBUILD_EXECUTOR$"):
        executor.fork(parent, "N0", execution_config={**config, "run_purpose": "legacy_diagnostic_replay"})
    assert len(list((tmp_path / "runs").iterdir())) == 1


@pytest.fixture
def real_frozen_input():
    # Existing controlled checkpoint. It is never copied into fixtures or Git.
    root = Path(__file__).resolve().parents[1] / ".local" / "v74-second" / "runtime"
    run_id = "30c24ba968a94522baaaa47c872295e3"
    store = LocalStore(root)
    state_file = store.run_dir(run_id) / "state.json"
    if not state_file.is_file():
        pytest.skip("Controlled v95 checkpoint is unavailable")
    return root, run_id, store, state_file


def test_clean_request_planning_uses_real_frozen_n1_without_history(tmp_path, monkeypatch, real_frozen_input):
    _, run_id, store, state_file = real_frozen_input
    from company_bid.extraction import _index, _windows, build_contract_clause_indexes, extraction_window_config, extraction_window_payload

    state_sha = hashlib.sha256(state_file.read_bytes()).digest()
    state = store.read_state(run_id)
    n1, n2 = state["nodes"][1:3]
    checkpoint = store.read_json(n1["output_ref"])
    frozen = checkpoint["data"]
    assert n1["status"] == "succeeded" and checkpoint["node_key"] == "N1"
    assert digest(frozen) == checkpoint["output_hash"] == n1["output_hash"] == n2["input_hash"]
    store.validate_embedded_artifacts(frozen)

    forbid_history(monkeypatch)
    executor = build_executor(tmp_path, {"pipeline": "automatic", "provider": {"mode": "chat_completions"}})
    assert executor.execution_config["run_purpose"] == "default_automatic_chain"
    config = extraction_window_config(executor.execution_config["extraction"])
    blocks, _, documents = _index(frozen["parsed"], frozen["manifest"])
    indexes = build_contract_clause_indexes(documents, blocks)
    windows, ledger = _windows(documents, blocks, config, manifest=frozen["manifest"], contract_clause_indexes=indexes)
    assert len(ledger) == 100
    assert windows
    for window in windows:
        payload = extraction_window_payload(window, config)
        assert payload["window_config"] == config
    assert hashlib.sha256(state_file.read_bytes()).digest() == state_sha


def test_old_frozen_legacy_config_can_be_inspected_without_refreezing(real_frozen_input):
    root, run_id, store, state_file = real_frozen_input
    state_sha = hashlib.sha256(state_file.read_bytes()).digest()
    config = store.read_state(run_id)["execution_config"]
    assert config["run_purpose"] == "diagnostic_replay"
    with pytest.raises(PipelineFailure, match="^LEGACY_EXTRACTION_PURPOSE_REQUIRED$"):
        build_executor(root, config)
    executor = build_executor(root, config, frozen_run_id=run_id)
    assert executor.inspect(run_id)["status"] == "paused_debug"
    assert executor.artifact_scope(run_id) == "diagnostic"
    assert digest(executor.execution_config) == digest(config)
    with pytest.raises(PipelineFailure, match="^LEGACY_EXTRACTION_PURPOSE_REQUIRED$"):
        executor.create_run({})
    assert hashlib.sha256(state_file.read_bytes()).digest() == state_sha
