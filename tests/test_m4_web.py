"""M4 same-origin SPA hosting, deep-link refresh, and security boundary tests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from company_bid.platform.api import create_app
from company_bid.platform.engine import Engine, _automatic_config
from company_bid.platform.form_mapping_replay import replay_form_mapping
from company_bid.platform.store import SnapshotStore
from company_bid.platform.web import resolve_web_dist
from company_bid.provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ChatConfig, ProviderFailure, build_json_request
from company_bid.runtime import ConfigurationChangedError
from company_bid.storage import LocalStore, digest
from company_bid.structured import SYSTEM_PROMPT


class _StubDB:
    def get_user(self, _user_id):
        return None


def _make_client(tmp_path: Path, dist_dir: Path | None) -> TestClient:
    root = tmp_path / "store"
    root.mkdir(parents=True, exist_ok=True)
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    engine = SimpleNamespace(store=SimpleNamespace(root=root))
    app = create_app(
        _StubDB(),  # type: ignore[arg-type]
        engine,
        staging_root=staging,
        session_secret=b"m4-test-session-secret-at-least-32-bytes-long",
        secure_cookies=False,
        web_dist=dist_dir,
    )
    return TestClient(app)


def test_m4_spa_deep_links_assets_and_traversal_defense(tmp_path: Path):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='app'>M4</div>", encoding="utf-8")
    (assets / "main.js").write_text("console.log('ok');", encoding="utf-8")
    (assets / "main.css").write_text("body{margin:0;}", encoding="utf-8")
    secret = tmp_path / "outside.txt"
    secret.write_text("SECRET_OUTSIDE_DIST", encoding="utf-8")

    client = _make_client(tmp_path, dist)

    # Root redirects into /app/projects
    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == "/app/projects"

    # Deep links return index.html so browser refreshes never lose SPA state
    for path in (
        "/app",
        "/app/login",
        "/app/projects",
        "/app/projects/0123456789abcdef0123456789abcdef/runs/fedcba9876543210fedcba9876543210",
        "/app/company",
        "/app/debug",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert "text/html" in resp.headers["content-type"]
        assert "M4" in resp.text
        assert resp.headers["x-content-type-options"] == "nosniff"

    # Built assets keep explicit safe MIME types under nosniff
    js_resp = client.get("/app/assets/main.js")
    assert js_resp.status_code == 200
    assert "text/javascript" in js_resp.headers["content-type"]
    css_resp = client.get("/app/assets/main.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]

    # Missing assets must return 404 (never HTML)
    assert client.get("/app/assets/missing.js").status_code == 404

    # Path traversal cannot escape dist root
    for probe in ("/app/assets/../outside.txt", "/app/..%2Foutside.txt", "/app/../outside.txt"):
        resp = client.get(probe)
        assert "SECRET_OUTSIDE_DIST" not in resp.text

    # REST endpoints remain protected and unshadowed
    assert client.get("/auth/me").status_code == 401
    assert client.get("/projects").status_code == 401
    assert client.get("/company/profile").status_code == 401


def test_m4_built_frontend_dist_is_discoverable():
    dist = resolve_web_dist()
    if dist is None:
        pytest.skip("frontend/dist has not been built yet")
    assert (dist / "index.html").is_file()
    assets = list((dist / "assets").glob("*.js"))
    assert assets, "Built Vite JS bundle missing from frontend/dist/assets"


def test_equivalent_checkpoint_manifests_keep_existing_producer_identity(tmp_path):
    config = _automatic_config("offline", pause_before_writing=False, recordings={})
    default = Engine(_StubDB(), tmp_path)
    current = default._executor(default.store, config)._manifest()
    previous = deepcopy(current)
    previous[0]["version"] = "a" * 64
    compatible = Engine(_StubDB(), tmp_path, compatible_manifests={"previous": previous, "current": current})
    original = compatible._executor(compatible.store, config, frozen_manifest=previous)
    original_state = original.store.read_state(original.create_run({"fixture": True}))

    with pytest.raises(ConfigurationChangedError):
        default._executor(default.store, config)._check_config(original_state)
    resumed = compatible._executor(compatible.store, config, frozen_manifest=original_state["node_manifest"])
    resumed._check_config(original_state)
    resumed._validate(original_state)
    assert compatible._executor(compatible.store, config)._manifest() == current

    unapproved = deepcopy(previous)
    unapproved[0]["version"] = "b" * 64
    assert compatible._executor(compatible.store, config, frozen_manifest=unapproved)._manifest() == current


def test_replay_paid_form_candidate_binds_wire_response_and_failed_unit(tmp_path):
    store = LocalStore(tmp_path)
    run_id, call_id, node_attempt, unit_attempt = (character * 32 for character in "abcd")
    unit_id = "form-map-example"
    payload = {"grid_sha256": "e" * 64}
    options = {"endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": DEEPSEEK_DIRECT_MODEL, "max_attempts": 1}
    gateway = SimpleNamespace(options={**options, "mode": "chat_completions"})
    request = build_json_request(ChatConfig(**options), {**payload, "task_type": "map_form_fields"}, SYSTEM_PROMPT)
    candidate = {**payload, "fills": []}
    response = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(candidate)}}]}
    failure = {"status": "failed", "error_code": "TABLE_MAPPING_LABEL_INVALID", "call_id": call_id,
               "call_attempt": 1, "unit_id": unit_id}
    captures = [{"name": f"{kind}-{call_id}-1", "status": "captured", "unit_id": unit_id,
                 "unit_attempt_id": unit_attempt, "node_attempt_id": node_attempt,
                 "ref": store.put_json(run_id, "capture", body)}
                for kind, body in (("request", request), ("response", response), ("failure", failure))]
    replay_evidence = []

    def capture(name, metadata):
        replay_evidence.append((name, metadata))
        return {"status": "captured"}

    ctx = SimpleNamespace(run_id=run_id, executor=SimpleNamespace(store=store), capture=capture,
                          node_record_snapshot=lambda: {"attempts": [{"attempt_id": node_attempt, "captures": captures}]},
                          call_event=lambda *args: None)
    row = {"call_id": call_id, "call_attempt": 1, "node_attempt_id": node_attempt, "unit_attempt_id": unit_attempt,
           "unit_status": "failed", "unit_error": "TABLE_MAPPING_LABEL_INVALID", "response_sha256": digest(response),
           "transport_status": "response_received", "settlement_status": "known_usage_cost_estimate"}

    assert replay_form_mapping(ctx, gateway, unit_id, payload, lambda raw: raw, [row]) == candidate
    assert replay_evidence[0][1]["new_external_calls"] == 0
    assert replay_form_mapping(ctx, gateway, unit_id, payload, lambda raw: raw, []) is None
    with pytest.raises(ProviderFailure, match="FORM_MAPPING_REPLAY_INTEGRITY_FAILED"):
        replay_form_mapping(ctx, gateway, unit_id, {**payload, "changed": True}, lambda raw: raw, [row])
    with pytest.raises(ProviderFailure, match="FORM_MAPPING_REPLAY_INTEGRITY_FAILED"):
        replay_form_mapping(ctx, gateway, unit_id, payload, lambda raw: raw, [{**row, "response_sha256": "0" * 64}])
    with pytest.raises(ProviderFailure, match="FORM_MAPPING_REPLAY_UNAVAILABLE"):
        replay_form_mapping(ctx, gateway, unit_id, payload, lambda raw: raw, [{**row, "transport_status": "transport_failed"}])
    assert len(replay_evidence) == 1


def test_render_reissue_keeps_approved_prefix_and_uses_current_n6(tmp_path):
    config = _automatic_config("offline", pause_before_writing=False, recordings={})
    db = _StubDB()
    current = Engine(db, tmp_path)._executor(LocalStore(tmp_path), config)
    before_render_fix = current._manifest()
    before_render_fix[-1]["version"] = "b" * 64
    previous = deepcopy(before_render_fix)
    previous[0]["version"] = "a" * 64
    engine = Engine(db, tmp_path, compatible_manifests={"previous": previous, "current": before_render_fix})

    original = engine._executor(engine.store, config)
    original.nodes = [replace(spec, version=old["version"], handler=lambda ctx, value: value)
                      for spec, old in zip(original.nodes, previous, strict=True)]
    parent_id = original.create_run({"fixture": True})
    parent = original.execute(parent_id)
    assert parent["status"] == "succeeded"
    snapshot = SnapshotStore(tmp_path, db)._publish_snapshot(parent)
    db.state_ref = lambda run_id: snapshot

    child = engine.stage_fork(parent_id, "N6").state
    assert child["node_manifest"] == [*previous[:-1], current._manifest()[-1]]
    assert child["cursor"] == 6 and child["fork_reason"] == "render_reissue"
    assert child["execution_config"]["platform_budget"] == {
        **config["platform_budget"], "max_model_calls": 0, "max_ocr_pages": 0, "max_estimated_usd": "0",
    }
    assert [node["output_ref"] for node in child["nodes"][:-1]] == [
        node["output_ref"] for node in parent["nodes"][:-1]
    ]
    assert original.store.read_state(parent_id) == parent
    worker = engine._render_reissue_executor(engine.store, child["execution_config"], child["node_manifest"])
    worker._check_config(child)
    worker._validate(child)

    unapproved = deepcopy(previous)
    unapproved[0]["version"] = "c" * 64
    with pytest.raises(ConfigurationChangedError):
        engine._render_reissue_executor(engine.store, config, unapproved)
