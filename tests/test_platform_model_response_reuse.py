"""Exercise the actual platform ledger with a local, synthetic response adapter."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from io import BytesIO
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from company_bid.observability import redact_payload
from company_bid.platform import model_response_reuse as reuse
from company_bid.platform.model_response_reuse import ModelResponseIndex, _EvidenceMismatch, _request_capture_binding, _scope
from company_bid.provider import ProviderFailure
from company_bid.semantic_materials import PROMPT_VERSION, SEMANTIC_VERSION, _catalog_payloads
from company_bid.storage import ArtifactIntegrityError, LocalStore, digest
from test_m2_platform import platform  # noqa: F401
from test_m3_platform import _pdf, _post, _project, _ready, _sql, _upload


_WORKER = """
import json
import os
import sys

from company_bid.platform.offline import model_transport
from company_bid.platform.worker import main
from company_bid.provider import ChatProposalProvider, ProviderFailure

original = ChatProposalProvider.__init__

def no_provider_network(event, args):
    if event.startswith("socket.") and event != "socket.__new__":
        raise AssertionError("Fixture transport must stay offline.")

sys.addaudithook(no_provider_network)

def local_recording(endpoint, wire, secret, timeout, **kwargs):
    with open(os.environ["REUSE_TEST_CALLS"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"request": json.loads(wire["messages"][1]["content"]).get("task_type", "writing")}) + "\\n")
    response = model_transport(endpoint, wire, secret, timeout, **kwargs)
    response["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    return response

def configure(provider, config, **kwargs):
    original(provider, config, transport=local_recording)

ChatProposalProvider.__init__ = configure
if os.environ.get("REUSE_TEST_REJECT_WRITING"):
    generate = ChatProposalProvider.generate_json

    def reject_writing(provider, ctx, user_input, *, validate, task_type, **kwargs):
        def reject(raw):
            raise ProviderFailure("TEST_CURRENT_VALIDATOR_REJECTED")
        return generate(provider, ctx, user_input, validate=reject if task_type == "writing" else validate,
                        task_type=task_type, **kwargs)

    ChatProposalProvider.generate_json = reject_writing
raise SystemExit(main(["--once"]))
"""


@pytest.fixture
def frozen_sources(tmp_path):
    store = LocalStore(tmp_path / "original")
    owner = uuid4().hex
    primary = store.put_bytes(owner, "tender.pdf", b"original tender")
    proof = store.put_bytes(owner, "proof.png", b"original proof")
    sources = [{"source_id": "tender", "sha256": primary["sha256"],
                "path": str(store.root / primary["path"])}]
    attachments = [{"attachment_id": "proof", "sha256": proof["sha256"],
                    "path": str(store.root / proof["path"])}]
    frozen = {
        "manifest": {"project": {"project_id": uuid4().hex, "source_refs": ["tender"]},
                     "company": {"company_id": "fixed-company"}, "synthetic": False,
                     "sources": sources, "source_roles": {"tender": "tender"}, "attachments": attachments},
        "source_artifacts": [primary, proof],
    }
    return store, owner, frozen


def _seal_n0(store, owner, frozen):
    record = {"status": "succeeded", "key": "N0", "version": digest("producer"),
              "input_hash": digest("input"), "output_hash": digest(frozen)}
    record["output_ref"] = store.put_json(owner, "checkpoint-N0", {
        "schema_version": "m1.checkpoint.v1", "run_id": owner, "node_key": "N0", "unit_id": None,
        "producer_version": record["version"], "input_hash": record["input_hash"],
        "output_hash": record["output_hash"], "data": frozen,
    })
    return {"run_id": owner, "nodes": [record]}


def _empty_index(store):
    store.db = SimpleNamespace(model_response_origins=lambda *args: ([], []))
    store.claim = SimpleNamespace()
    return ModelResponseIndex(store, {})


@pytest.mark.parametrize("defect", [None, "active_run", "old_fence", "live_transport", "late_transport", "running_job"])
def test_cancelled_origin_boundary_requires_retired_fence_and_completed_transport(defect):
    now = datetime.now(timezone.utc)
    row = {"status": "cancelled", "cancel_requested_at": now, "fencing_token": 3}
    state = {"status": "running"}
    call = {"job_attempt_status": "cancelled", "node_status": "interrupted", "job_trace_status": "partial",
            "fencing_token": 3, "transport_finished_at": now - timedelta(seconds=1)}
    if defect == "active_run":
        row["status"] = "running"
    elif defect == "old_fence":
        call["fencing_token"] = 2
    elif defect == "live_transport":
        call["transport_finished_at"] = None
    elif defect == "late_transport":
        call["transport_finished_at"] = now + timedelta(seconds=1)
    elif defect == "running_job":
        call["job_attempt_status"] = "running"
    assert reuse._cancelled_origin(row, state, call) == (defect is None)


@pytest.mark.parametrize("defect", [None, "conditions", "candidate_catalog", "citation", "material_source", "inventory"])
def test_semantic_recall_scope_excludes_only_uncited_tender_inputs(tmp_path, monkeypatch, defect):
    index = _empty_index(LocalStore(tmp_path))
    tender = {"source_id": "tender", "path": "tender-path", "sha256": digest("tender")}
    material = {"source_id": "proof", "path": "proof-path", "sha256": digest("proof")}
    annex = {"source_id": "annex", "path": "annex-path", "sha256": digest("annex")}
    old_roles = {"tender": "tender", "proof": "company_material"}
    old = {"sources": [tender, material], "attachments": [], "source_roles": old_roles}
    current = {"sources": [tender, annex, material], "attachments": [], "source_roles": {**old_roles, "annex": "tender"}}
    if defect == "material_source":
        current["sources"][-1] = {**material, "sha256": digest("different proof")}
    requirement = {"requirement_id": "request", "text": "要求提供证明",
                   "citations": [{"source_id": "tender", "block_id": "quoted-block"}], "window_ids": ["old"]}
    after = {**requirement, "window_ids": ["current"]}
    if defect == "citation":
        after["citations"] = [{"source_id": "annex", "block_id": "unrelated"}]
    items = [{"group_id": "package", "item_sha256": digest("material candidate"), "evidence": []}]
    catalog = {"version": SEMANTIC_VERSION, "catalog_scope": "all_frozen_proof_groups",
               "catalog_truncated": False, "items": items, "catalog_sha256": digest(items)}
    body, = _catalog_payloads(requirement, catalog, 30000)
    origin_unit = {"route": "semantic_recall_needed", "prompt_version": PROMPT_VERSION, "payload": body,
                   "deterministic_query_sha256": digest("prior conditions"), "payload_sha256s": [digest(body)],
                   "catalog_sha256": catalog["catalog_sha256"], "source_files_sha256": reuse._semantic_inventory_digest(old)}
    current_unit = {**origin_unit, "source_files_sha256": reuse._semantic_inventory_digest(current)}
    if defect == "conditions":
        current_unit["deterministic_query_sha256"] = digest("changed conditions")
    elif defect == "inventory":
        current_unit["source_files_sha256"] = digest("unregistered material inventory")
    current_catalog = deepcopy(catalog)
    if defect == "candidate_catalog":
        current_catalog["items"][0]["group_id"] = "unrelated candidate"

    manifests = {"old": old, "current": current}
    query_units = {"old": origin_unit, "current": current_unit}
    catalogs = {"old": catalog, "current": current_catalog}
    requirements = {"old": requirement, "current": after}

    def scope(state, node_key):
        manifest = manifests[state["run_id"]]
        return ("project", "tender", tender["sha256"]), (
            {item["source_id"]: item for item in manifest["sources"]}, manifest["source_roles"], {}, manifest)

    def semantic_inputs(state):
        key = state["run_id"]
        return {"request": requirements[key]}, catalogs[key], {
            "version": SEMANTIC_VERSION, "report_sha256": digest(key),
            "source_files_sha256": query_units[key]["source_files_sha256"]}

    verified = set()
    index.store.claim = SimpleNamespace(project_id="project")
    monkeypatch.setattr(index, "_frozen_scope", scope)
    monkeypatch.setattr(index, "_semantic_inputs", semantic_inputs)
    monkeypatch.setattr(index, "_verify_source", lambda source, scope: verified.add(source["source_id"]))
    ctx = SimpleNamespace(node_key="N3", _state={"run_id": "current"})
    wire = {"messages": [{}, {"content": json.dumps(body)}]}
    args = (ctx, {"run_id": "old"}, current_unit, origin_unit, wire, "material_semantic_recall",
            PROMPT_VERSION, SimpleNamespace(max_input_chars=30000))
    if defect is None:
        assert index._bindings(*args) == {"tender": tender["sha256"], "proof": material["sha256"]}
        assert verified == {"tender", "proof"}
    else:
        with pytest.raises((_EvidenceMismatch, reuse._SourceScopeChanged)):
            index._bindings(*args)


@pytest.mark.parametrize(("defect", "code", "reason"), [
    ("scope", "MODEL_REUSE_PAID_SOURCE_SCOPE_CHANGED", "paid_request_source_scope_changed"),
    ("unit", "MODEL_REUSE_PAID_UNIT_CHANGED", "paid_request_unit_changed"),
    ("failed", "MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE", "paid_response_unavailable"),
    ("new_wire", None, None),
])
def test_only_uncharged_requests_fall_through_after_paid_reuse_checks(tmp_path, monkeypatch, defect, code, reason):
    index = _empty_index(LocalStore(tmp_path))
    wire = {"messages": [{"content": "paid request"}]}
    request_hash = digest(wire)
    row = {"run_id": "previous"}
    reservation = {"call_id": "previous-call", "call_attempt": 1}
    evidence = (row, {}, reservation, {})
    index.paid_wires["N3", request_hash] = evidence
    if defect != "unit":
        index.matches["N3", "unit", request_hash] = [evidence]

    def scope_changed(*args):
        raise reuse._SourceScopeChanged()

    captures = []
    ctx = SimpleNamespace(node_key="N3", call_event=lambda *args: None,
                          capture=lambda name, data: captures.append((name, data)) or {"status": "captured"})
    monkeypatch.setattr(reuse, "_recorded_success", lambda *args: defect != "failed")
    monkeypatch.setattr(index, "_authenticate", scope_changed)
    args = (ctx, None, "unit", "material_semantic_recall", PROMPT_VERSION,
            {"messages": [{"content": "new request"}]} if defect == "new_wire" else wire, None)
    if code is None:
        assert index.revalidate(*args) is None and not captures
    else:
        with pytest.raises(ProviderFailure, match=code):
            index.revalidate(*args)
        name, captured = captures[0]
        assert name == "model-response-rejected" and captured["evidence"] == reason
        assert captured["request_sha256"] == request_hash and captured["new_external_calls"] == 0


def test_request_capture_projection_requires_the_same_original_ledger_hash():
    def wire(fragment, path="tender"):
        return {"messages": [{"role": "user", "content": f"原文 https://example.invalid/{path}#{fragment}"}]}

    original = wire("source-one")
    unrelated = wire("source-two")
    captured = redact_payload(original)
    assert captured != original and captured == redact_payload(unrelated)
    assert _request_capture_binding(original, original, digest(original)) == "exact"
    assert _request_capture_binding(captured, original, digest(original)) == "diagnostic_projection"

    with pytest.raises(_EvidenceMismatch, match="Inconsistent model response evidence"):
        _request_capture_binding(captured, unrelated, digest(original))
    with pytest.raises(_EvidenceMismatch, match="Inconsistent model response evidence"):
        _request_capture_binding(redact_payload(wire("source-one", "other-source")), original, digest(original))


def test_frozen_source_authentication_after_store_relocation(frozen_sources, tmp_path):
    original, owner, frozen = frozen_sources
    source = frozen["manifest"]["sources"][0]
    # N0 deduplicates bytes, so distinct manifest identities can refer to one artifact.
    frozen["manifest"]["sources"].append({**source, "source_id": "other"})
    frozen["manifest"]["source_roles"]["other"] = "company_material"
    state = _seal_n0(original, owner, frozen)
    _, scope = _scope(original, state, "N2")
    _empty_index(original)._verify_source(source, scope)

    restored = LocalStore(shutil.copytree(original.root, tmp_path / "restored"))
    Path(source["path"]).unlink()
    _, restored_scope = _scope(restored, state, "N2")
    index = _empty_index(restored)
    index._verify_source(source, restored_scope)
    index._verify_source(frozen["manifest"]["sources"][1], restored_scope)
    relative = frozen["source_artifacts"][0]["path"]
    restored.resolve(relative).write_bytes(b"x" * frozen["source_artifacts"][0]["size_bytes"])
    with pytest.raises(ArtifactIntegrityError) as error:
        _empty_index(restored)._verify_source(source, restored_scope)
    assert error.value.reason == "hash_mismatch"


@pytest.mark.parametrize("defect, evidence", [
    ("wrong_run", "source_artifact_path"),
    ("wrong_directory", "source_artifact_path"),
    ("mixed_roots", "source_artifact_inventory"),
    ("traversal", "source_artifact_path"),
    ("duplicate_reference", "source_artifact_identity"),
    ("wrong_owner", "source_artifact_identity"),
    ("unused_reference", "source_artifact_inventory"),
    ("wrong_hash", "source_artifact_hash"),
    ("duplicate_source_id", "source_identity"),
    ("foreign_checkpoint", "source_checkpoint_owner"),
])
def test_ambiguous_or_unbound_frozen_source_is_rejected(frozen_sources, tmp_path, defect, evidence):
    store, owner, frozen = frozen_sources
    source = frozen["manifest"]["sources"][0]
    artifact = frozen["source_artifacts"][0]
    relative = Path(artifact["path"])
    if defect == "wrong_run":
        source["path"] = str(store.root / "runs" / uuid4().hex / "artifacts" / relative.name)
    elif defect == "wrong_directory":
        source["path"] = str(store.root / "archive" / owner / "artifacts" / relative.name)
    elif defect == "mixed_roots":
        source["path"] = str(tmp_path / "another-store" / relative)
    elif defect == "traversal":
        source["path"] = str(store.root / "unknown" / ".." / relative)
    elif defect == "duplicate_reference":
        frozen["source_artifacts"].append(dict(artifact))
    elif defect == "wrong_owner":
        artifact["path"] = str(Path("runs", uuid4().hex, "artifacts", relative.name).as_posix())
    elif defect == "unused_reference":
        frozen["manifest"]["attachments"].clear()
    elif defect == "wrong_hash":
        source["sha256"] = "a" * 64
    elif defect == "duplicate_source_id":
        frozen["manifest"]["sources"].append(dict(source))
    state = _seal_n0(store, owner, frozen)
    if defect == "foreign_checkpoint":
        state["run_id"] = uuid4().hex
    with pytest.raises(_EvidenceMismatch) as error:
        _scope(store, state, "N2")
    assert error.value.evidence == evidence


@pytest.fixture
def workbench(platform):
    import httpx
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.store import SnapshotStore

    db, _, root = platform
    clients = []
    logfile = root / "local-transport.jsonl"
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("COMPANY_BID_", "DEEPSEEK_", "OTEL_"))}
    env.update(COMPANY_BID_M2_DSN=os.environ["COMPANY_BID_M2_TEST_DSN"], COMPANY_BID_M2_ROOT=str(root / "store"),
               COMPANY_BID_M2_SESSION_SECRET=uuid4().hex + uuid4().hex, COMPANY_BID_PLATFORM_BACKEND="deepseek",
               COMPANY_BID_DEEPSEEK_API_KEY="local-fixture", REUSE_TEST_CALLS=str(logfile), PYTHONUTF8="1")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    api = subprocess.Popen(
        [sys.executable, "-m", "company_bid.platform.admin", "serve", "--host", "127.0.0.1",
         "--port", str(port), "--plaintext-http"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", creationflags=flags,
    )
    try:
        for _ in range(2):
            username, password = f"reuse_{uuid4().hex}", uuid4().hex
            db.create_user(username, new_password_hash(password), "member")
            client = httpx.Client(base_url=base, headers={"Origin": base}, trust_env=False, timeout=30)
            clients.append(client)
            for _ in range(100):
                try:
                    _ready(client.post("/auth/login", json={"username": username, "password": password}))
                    break
                except httpx.ConnectError:
                    if api.poll() is not None:
                        pytest.fail(api.communicate()[0])
                    time.sleep(0.1)
            else:
                pytest.fail("The HTTP server failed to start.")

        def execute(*, reject_writing=False, no_credential=False):
            worker_env = {**env, **({"REUSE_TEST_REJECT_WRITING": "1"} if reject_writing else {}),
                          **({"COMPANY_BID_DEEPSEEK_API_KEY": ""} if no_credential else {})}
            attempt = subprocess.run([sys.executable, "-c", _WORKER], env=worker_env, capture_output=True,
                                     text=True, encoding="utf-8", timeout=150, creationflags=flags)
            assert attempt.returncode == 0, attempt.stdout + attempt.stderr

        yield db, SnapshotStore(root / "store", db), clients, execute
    finally:
        for client in clients:
            client.close()
        api.terminate()
        try:
            api.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            api.kill()
            api.communicate()


def _completed(client, route, run, execute):
    execute()
    state = _ready(client.get(f'{route}/{run["run_id"]}'))
    assert state["status"] == "succeeded", state
    return state


def _origin_captures(store, db, run, node):
    run_id = run["run_id"]
    state = store._load_snapshot(run_id, db.state_ref(run_id))
    record, = (item for item in state["nodes"] if item["key"] == node)
    return [store.read_json(cap["ref"]) for attempt in record["attempts"] for cap in attempt["captures"]
            if cap["name"] == "model-response-origin"]


def _transports(db, run):
    return _sql(db, """SELECT p.call_id, p.call_attempt, p.simulated, p.known_usage_cost_estimate_usd, n.node_key
        FROM provider_call_attempts p JOIN node_attempts n
        ON (p.run_id, p.node_attempt_id) = (n.run_id, n.attempt_id)
        WHERE p.run_id = %s ORDER BY p.call_id, p.call_attempt""", (run["run_id"],))


def test_explicit_same_project_response_reuse_on_real_http_worker(workbench):
    db, store, (member, other), execute = workbench
    project = _project(member)
    route = f"/projects/{project}/runs"
    document = _pdf()
    primary = _ready(_upload(member, project, "主件.pdf", document), 201)["input_id"]
    first = _completed(member, route, _post(member, route, {"tender_input_id": primary}), execute)
    first_ledger = _transports(db, first)
    assert any(row["node_key"] == "N4" and row["known_usage_cost_estimate_usd"] > 0 for row in first_ledger)

    other_project = _project(other)
    other_primary = _ready(_upload(other, other_project, "主件.pdf", document), 201)["input_id"]
    chosen = {"reuse_model_responses_from_run_id": first["run_id"]}
    _post(other, f"/projects/{other_project}/runs", {"tender_input_id": other_primary, **chosen}, status=404)
    alternate = _ready(_upload(member, project, "不同主件.pdf", _pdf(marker="修订")), 201)["input_id"]
    assert _post(member, route, {"tender_input_id": alternate, **chosen}, status=409) == {
        "detail": "model_response_source_unavailable"}

    body = {"tender_input_id": primary, **chosen}
    command = uuid4().hex
    new = _post(member, route, body, key=command)
    assert _post(member, route, body, key=command)["run_id"] == new["run_id"]
    frozen = store._load_snapshot(new["run_id"], db.state_ref(new["run_id"]))["execution_config"]
    from company_bid.platform.model_response_reuse import CONFIG_KEY, ORIGIN_SNAPSHOT_KEY, POLICY_KEY, VERSION
    assert frozen[CONFIG_KEY] == first["run_id"]
    assert frozen[ORIGIN_SNAPSHOT_KEY] == db.state_ref(first["run_id"])["sha256"]
    assert frozen[POLICY_KEY] == VERSION
    new = _completed(member, route, new, lambda: execute(no_credential=True))
    for node, operations in (("N2", {"extract_requirements", "build_document_map"}),
                             ("N3", {"extract_high_risk_checklist"}), ("N4", {"writing"})):
        receipts = _origin_captures(store, db, new, node)
        assert {item["operation"] for item in receipts} == operations
        assert all(item["origin_run_id"] == first["run_id"] and item["new_external_calls"] == 0 for item in receipts)
    assert _transports(db, new) == []
    assert _transports(db, first) == first_ledger

    forked = _post(member, f'{route}/{first["run_id"]}/rerun', {"expected_revision": first["revision"], "from_node": "N3"})
    forked = _completed(member, route, forked, lambda: execute(no_credential=True))
    assert forked["parent_run_id"] == first["run_id"] and forked["fork_from_node"] == "N3"
    assert [node["node_key"] for node in forked["nodes"] if node["reused"]] == ["N0", "N1", "N2"]
    assert all(_origin_captures(store, db, forked, node) for node in ("N3", "N4"))
    assert _transports(db, forked) == []

    rejected = _post(member, route, body)
    execute(reject_writing=True)
    failed = _ready(member.get(f'{route}/{rejected["run_id"]}'))
    assert failed["status"] == "failed" and failed["error_code"] == "TEST_CURRENT_VALIDATOR_REJECTED"
    assert _origin_captures(store, db, rejected, "N4")
    assert not any(row["node_key"] == "N4" for row in _transports(db, rejected))

    annex = _ready(_upload(member, project, "技术附件.pdf", _pdf(marker="新附件")), 201)["input_id"]
    with_attachment = _post(member, route, {**body, "tender_attachment_input_ids": [annex]})
    snapshot = store._load_snapshot(with_attachment["run_id"], db.state_ref(with_attachment["run_id"]))
    manifest = store.read_json(snapshot["initial_input_ref"])["manifest"]
    assert [source["source_id"] for source in manifest["sources"] if source["kind"] == "tender"] == [
        "tender-" + primary, "tender-" + annex]
    with_attachment = _completed(member, route, with_attachment, execute)
    assert any(row["node_key"] == "N2" for row in _transports(db, with_attachment))
    assert _transports(db, first) == first_ledger

    from docx import Document

    cover_note = Document()
    cover_note.add_paragraph("本页为印制登记留存页。")
    docx = BytesIO()
    cover_note.save(docx)
    ancillary = _ready(_upload(member, project, "印制登记.docx", docx.getvalue()), 201)["input_id"]
    with_ancillary = _post(member, route, {**body, "tender_attachment_input_ids": [ancillary]})
    with_ancillary = _completed(member, route, with_ancillary, execute)
    receipts = _origin_captures(store, db, with_ancillary, "N4")
    assert receipts and all(row["writing_scope_revalidation"]["ignored_unsupported_constraint_sources"] ==
                            [["tender-" + ancillary], []] for row in receipts)
    assert set(row["origin_run_id"] for row in receipts) == {first["run_id"]}
    assert not any(row["node_key"] == "N4" for row in _transports(db, with_ancillary))

    source = store._load_snapshot(first["run_id"], db.state_ref(first["run_id"]))
    historical_response = next(cap["ref"] for attempt in source["nodes"][4]["attempts"] for cap in attempt["captures"]
                               if cap["name"].startswith("response-"))
    store.resolve(historical_response["path"]).write_bytes(b"{}")
    tampered = _post(member, route, body)
    execute()
    failed = _ready(member.get(f'{route}/{tampered["run_id"]}'))
    assert failed["status"] == "failed" and failed["error_code"] == "MODEL_REUSE_EVIDENCE_INVALID"
    assert not any(row["node_key"] == "N4" for row in _transports(db, tampered))
