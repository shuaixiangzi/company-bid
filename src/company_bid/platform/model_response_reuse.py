"""Revalidate paid platform candidates inside the normal generation units."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
from threading import Lock

from ..chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from ..provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from ..runtime import ProviderBudgetLedgerError, call_budget_summary
from ..storage import ArtifactIntegrityError, digest
from .db import Conflict


CONFIG_KEY = "platform_model_response_origin_run_id"
ORIGIN_SNAPSHOT_KEY = "platform_model_response_origin_state_sha256"
POLICY_KEY = "platform_model_response_reuse_version"
VERSION = "platform-model-response-v1"
_STRUCTURED = ("chain-json-candidates-v1", ("structured_provider",))
_CONTRACTS = {
    ("N2", "extract_requirements"): _STRUCTURED,
    ("N2", "build_document_map"): _STRUCTURED,
    ("N3", "resolve_format_ambiguity"): _STRUCTURED,
    ("N3", "extract_high_risk_checklist"): _STRUCTURED,
    ("N3", "verify_high_risk_equivalence"): _STRUCTURED,
    ("N3", "map_form_fields"): ("chain-json-candidates-v1", ("mapping_provider",)),
    ("N3", "material_semantic_recall"): ("semantic-material-candidates.v3", ("planning", "semantic_material_recall", "provider")),
    ("N4", "writing"): ("writing-unit-8", ("provider",)),
}
REPLAY_NODES = frozenset(node for node, _ in _CONTRACTS)
_SEALED = {"succeeded", "failed", "paused_debug"}
_READ_ERRORS = (ArtifactIntegrityError, ProviderBudgetLedgerError, AttributeError, IndexError, KeyError,
                OSError, TypeError, ValueError)


class ModelResponseSourceConflict(Conflict):
    pass


class _EvidenceMismatch(ValueError):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__("Inconsistent model response evidence.")


class _SourceScopeChanged(ValueError):
    pass


def _require(condition, evidence="source_scope"):
    if not condition:
        raise _EvidenceMismatch(evidence)


def _matches(record, **fields):
    return isinstance(record, dict) and all(record.get(key) == value for key, value in fields.items())


def _one(items):
    selected = list(items)
    _require(len(selected) == 1)
    return selected[0]


def is_real_generation(config):
    return _matches(config, pipeline="automatic", run_purpose=DEFAULT_AUTOMATIC_CHAIN, platform_model_backend="deepseek")


def _primary_scope(value):
    manifest = value["manifest"]
    project = manifest["project"]
    primary = _one(item for item in manifest["sources"] if item["source_id"] in project["source_refs"]
                   and manifest["source_roles"][item["source_id"]] == "tender")
    _require(not manifest["synthetic"] and manifest["company"]["company_id"] == "fixed-company")
    return project["project_id"], primary["source_id"], primary["sha256"]


def _initial(store, row, state):
    _require(_matches(state, initial_input_hash=row["initial_input_hash"], config_hash=row["config_hash"],
                      node_manifest=row["node_manifest"]))
    initial = store.read_json(state["initial_input_ref"])
    _require(digest(initial) == row["initial_input_hash"] and _primary_scope(initial)[0] == row["project_id"])
    return initial


def check_selected_source(store, row, config, initial_input):
    if not is_real_generation(config):
        raise ModelResponseSourceConflict("A real generation run is required to reuse model responses.")
    try:
        state = store._load_snapshot(row["run_id"], row["state_ref"])
        _require(row["status"] in _SEALED and is_real_generation(state["execution_config"]))
        _require(_primary_scope(_initial(store, row, state)) == _primary_scope(initial_input))
    except _READ_ERRORS:
        raise ModelResponseSourceConflict("The selected model response source requires a sealed run of the same primary tender.") from None


def _owned_json(store, ref, run_id):
    _require(re.fullmatch(rf"runs/{run_id}/artifacts/[^/\\]+", ref["path"]) is not None)
    return store.read_json(ref)


def _checkpoint(store, record, run_id, node_key, unit_id=None):
    _require(record["status"] == "succeeded")
    value = _owned_json(store, record["output_ref"], run_id)
    _require(_matches(value, schema_version="m1.checkpoint.v1", run_id=run_id, node_key=node_key, unit_id=unit_id,
                      producer_version=record["version"], input_hash=record["input_hash"],
                      output_hash=record["output_hash"]) and digest(value["data"]) == record["output_hash"])
    return value


def _node(state, node_key):
    return _one(record for record in state["nodes"] if record["key"] == node_key)


def _recorded_success(evidence, node_key):
    _, state, reservation, call = evidence
    if not _matches(call, unit_status="succeeded", transport_status="response_received",
                    settlement_status="known_usage_cost_estimate"):
        return False
    suffix = f'{reservation["call_id"]}-{reservation["call_attempt"]}'
    names = {capture["name"] for parent in _node(state, node_key)["attempts"]
             if parent["attempt_id"] == call["node_attempt_id"] for capture in parent["captures"]}
    return "validation-" + suffix in names and "failure-" + suffix not in names


def _frozen_artifacts(frozen, owner):
    refs = {}
    artifact_ids = set()
    for ref in frozen["source_artifacts"]:
        artifact_id, relative = ref["artifact_id"], ref["path"]
        _require(re.fullmatch(r"[0-9a-f]{32}", artifact_id)
                 and re.fullmatch(rf"runs/{owner}/artifacts/{artifact_id}-[A-Za-z0-9_.-]{{1,64}}", relative)
                 and artifact_id not in artifact_ids, "source_artifact_identity")
        artifact_ids.add(artifact_id)
        refs[PurePosixPath(relative).parts] = ref

    # A restored store can have a different root. The N0 checkpoint binds a
    # complete inventory written under a single root, with exact run-relative
    # paths. Treat the recorded paths only as data and read via the active store.
    roots, used, paths = set(), set(), {}
    manifest = frozen["manifest"]
    for item in (*manifest["sources"], *manifest["attachments"]):
        recorded = item["path"]
        windows_path = PureWindowsPath(recorded)
        path = windows_path if windows_path.drive else PurePosixPath(recorded)
        relative = path.parts[-4:]
        _require(path.is_absolute() and ".." not in path.parts and len(path.parts) > 4
                 and relative in refs, "source_artifact_path")
        ref = refs[relative]
        _require(item["sha256"] == ref["sha256"], "source_artifact_hash")
        roots.add(str(path.parents[3]))
        used.add(relative)
        paths[recorded] = ref
    _require(len(roots) == 1 and used == refs.keys(), "source_artifact_inventory")
    return paths


def _scope(store, state, node_key):
    record = _node(state, "N0")
    owner = record["output_ref"]["path"].split("/")[1]
    inherited = record.get("reused_from_run_id")
    _require(re.fullmatch(r"[0-9a-f]{32}", owner)
             and (owner == state["run_id"] if inherited is None else
                  inherited == state["parent_run_id"]
                  and record["reused_from_artifact_id"] == record["output_ref"]["artifact_id"]),
             "source_checkpoint_owner")
    frozen = _checkpoint(store, record, owner, "N0")["data"]
    manifest = frozen["manifest"]
    sources = {source["source_id"]: source for source in manifest["sources"]}
    roles = dict(manifest["source_roles"])
    _require(len(sources) == len(manifest["sources"]) and sources.keys() == roles.keys(), "source_identity")
    if node_key == "N4":
        plan = _node(state, "N3")
        plan_owner = plan["output_ref"]["path"].split("/")[1]
        prepared = _checkpoint(store, plan, plan_owner, "N3")["data"]["prepared"]
        for source in prepared["sources"]:
            source_id = source["source_id"]
            if source_id not in sources:
                sources[source_id] = source
                roles[source_id] = "n3_prepared_scope"
    return _primary_scope(frozen), (sources, roles, _frozen_artifacts(frozen, owner), manifest)


def _source_ids(value, source_ids, result):
    if isinstance(value, dict):
        if isinstance(value.get("source_id"), str):
            result.add(value["source_id"])
        if isinstance(value.get("source_refs"), list):
            result.update(item for item in value["source_refs"] if isinstance(item, str))
        for item in value.values():
            _source_ids(item, source_ids, result)
    elif isinstance(value, list):
        for item in value:
            _source_ids(item, source_ids, result)
    elif isinstance(value, str) and value in source_ids:
        result.add(value)


def _journal(store, run_id, token, filename):
    relative = f"runs/{run_id}/attempts/{token}/{filename}"
    path = store.resolve(relative)
    _require(path == store.root / relative and path.stat().st_size <= 32 * 1024 * 1024)
    return [json.loads(line) for line in path.read_bytes().splitlines()]


class ModelResponseIndex:
    def __init__(self, store, config):
        self.store = store
        self.matches = {}
        self.scopes = {}
        self.journals = {}
        self.verified_sources = set()
        self.lock = Lock()
        try:
            selected = config.get(CONFIG_KEY)
            _require(config.get(POLICY_KEY, VERSION) == VERSION, "policy_version")
            runs, calls = store.db.model_response_origins(store.claim, selected)
            call_rows = {(row["run_id"], row["call_id"], row["call_attempt"]): row for row in calls}
            for row in runs:
                run_id = row["run_id"]
                state = store._load_snapshot(run_id, row["state_ref"])
                if run_id == selected and config.get(ORIGIN_SNAPSHOT_KEY) is not None:
                    _require(row["state_ref"]["sha256"] == config[ORIGIN_SNAPSHOT_KEY], "selected_snapshot")
                if not is_real_generation(state["execution_config"]):
                    _require(run_id != selected)
                    continue
                _initial(store, row, state)
                budget = state.get("call_budget", {})
                call_budget_summary(budget)
                for reservation in budget.get("reservations", []):
                    node_key = reservation["node_key"]
                    if node_key not in REPLAY_NODES or reservation.get("call_kind") != "model":
                        continue
                    key = (run_id, reservation["call_id"], reservation["call_attempt"])
                    call = call_rows.pop(key, None)
                    if call is not None and (call["simulated"] is True or call["transport_started_at"] is None):
                        continue
                    address = (node_key, reservation["unit_id"], reservation["input_hash"])
                    self.matches.setdefault(address, []).append((row, state, reservation, call))
            # A real ledger dispatch missing its immutable reservation cannot
            # be assigned to a wire request. It makes the chosen lineage unsafe.
            _require(not any(call["simulated"] is False and call["transport_started_at"] is not None
                             for call in call_rows.values()))
        except (*_READ_ERRORS, Conflict):
            raise ProviderFailure("MODEL_REUSE_ORIGIN_INVALID") from None

    def _verify_source(self, source, scope):
        ref = scope[2].get(source["path"])
        _require(ref is not None and ref["sha256"] == source["sha256"], "source_artifact_hash")
        relative = ref["path"]
        identity = (relative, ref["sha256"], ref["size_bytes"])
        with self.lock:
            if identity not in self.verified_sources:
                _require(self.store.resolve(relative).parts[-4:] == PurePosixPath(relative).parts,
                         "source_artifact_location")
                self.store.read_bytes(ref)
                self.verified_sources.add(identity)

    def _verify_operation_scope(self, current, old, operation):
        """Opaque map/catalog wire IDs need the complete contributing inventory."""
        if operation == "build_document_map":
            identities = []
            for scope in (current, old):
                tender = [item for item in scope[3]["sources"] if scope[1][item["source_id"]] == "tender"]
                for source in tender:
                    self._verify_source(source, scope)
                identities.append([{k: v for k, v in source.items() if k != "path"} for source in tender])
        else:
            identities = []
            for scope in (current, old):
                manifest = scope[3]
                inputs = {**manifest}
                for group in ("sources", "attachments"):
                    for source in manifest[group]:
                        self._verify_source(source, scope)
                    inputs[group] = [{k: v for k, v in source.items() if k != "path"} for source in manifest[group]]
                identities.append(inputs)
        if identities[0] != identities[1]:
            raise _SourceScopeChanged()

    def _bindings(self, ctx, state, current_unit, origin_unit, payload, operation):
        current_scope, current = self._frozen_scope(ctx._state, ctx.node_key)
        origin_scope, old = self._frozen_scope(state, ctx.node_key)
        _require(current_scope == origin_scope and current_scope[0] == self.store.claim.project_id)
        source_ids = {current_scope[1]}
        body = json.loads(payload["messages"][1]["content"])
        _source_ids(body, old[0].keys() | current[0].keys(), source_ids)
        if ctx.node_key == "N3" or operation == "build_document_map":
            self._verify_operation_scope(current, old, operation)
            if ctx.node_key == "N3":
                source_ids.update(current[0])
            else:
                source_ids.update(source_id for source_id, role in current[1].items() if role == "tender")
                _require(current_unit == origin_unit, "document_map_unit_binding")
        current_sources = current_unit.get("sources", [])
        origin_sources = origin_unit.get("sources", [])
        _require({item["source_id"]: item["sha256"] for item in current_sources}
                 == {item["source_id"]: item["sha256"] for item in origin_sources})
        source_ids.update(item["source_id"] for item in current_sources)
        if operation == "extract_requirements":
            _require(body["source_sha256"] == current[0][body["window"]["source_id"]]["sha256"])
        for item in current_sources:
            _require(current[0][item["source_id"]]["sha256"] == item["sha256"])
        for source_id in sorted(source_ids):
            new_source, old_source = current[0][source_id], old[0][source_id]
            _require({k: v for k, v in new_source.items() if k != "path"} ==
                     {k: v for k, v in old_source.items() if k != "path"}
                     and current[1][source_id] == old[1][source_id])
            for source, scope in ((old_source, old), (new_source, current)):
                self._verify_source(source, scope)
        return {source_id: current[0][source_id]["sha256"] for source_id in sorted(source_ids)}

    def _frozen_scope(self, state, node_key):
        with self.lock:
            key = (state["run_id"], node_key)
            if key not in self.scopes:
                self.scopes[key] = _scope(self.store, state, node_key)
            return self.scopes[key]

    def _traces(self, run_id, node, call, attempt, request_hash, operation, prompt_version, unit_id):
        key = (run_id, call["fencing_token"])
        with self.lock:
            if key not in self.journals:
                self.journals[key] = tuple(_journal(self.store, *key, name) for name in ("events.jsonl", "spans.jsonl"))
            events, spans = self.journals[key]
        identity = {"node_key": call["node_key"], "node_attempt_id": call["node_attempt_id"],
                    "unit_id": unit_id, "unit_attempt_id": call["unit_attempt_id"], "trace_id": attempt["trace_id"]}
        wire_identity = {"call_id": call["call_id"], "call_attempt": call["call_attempt"],
                         "provider": "chat_completions", "operation": operation, "model": DEEPSEEK_DIRECT_MODEL,
                         "prompt_version": prompt_version, "input_hash": request_hash}
        started, completed = [item for item in events if item.get("event") in {"call.started", "call.completed", "call.failed"}
                              and _matches(item, call_id=call["call_id"], call_attempt=call["call_attempt"])]
        _require(_matches(started, **identity, **wire_identity, event="call.started", run_id=run_id))
        _require(_matches(completed, **identity, **wire_identity, event="call.completed", run_id=run_id,
                          validation_status="passed", output_hash=call["response_sha256"],
                          span_id=started["span_id"], usage_status="known"))
        call_span = _one(span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=started["span_id"]))
        unit_span = _one(span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=attempt["span_id"]))
        _require(_matches(call_span, name="provider.call", parent_span_id=attempt["span_id"])
                 and call_span["status"] != "ERROR"
                 and _matches(call_span["attributes"], **identity, **wire_identity, validation_status="passed",
                              output_hash=call["response_sha256"]))
        _require(_matches(unit_span, name="unit." + call["node_key"])
                 and unit_span["status"] != "ERROR"
                 and _matches(unit_span["attributes"], **identity, input_hash=call["unit_input_hash"],
                              output_hash=call["unit_output_hash"]))
        node_identity = {"node_key": call["node_key"], "node_attempt_id": call["node_attempt_id"],
                         "trace_id": attempt["trace_id"], "span_id": call["node_span_id"]}
        node_spans = [span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=call["node_span_id"])]
        if not node_spans:
            # A later interruption can leave the outer span unfinished even
            # after the successful unit, its transport, and its usage committed.
            _require(call["node_status"] == "interrupted", "node_trace_ancestry")
            _one(event for event in events if _matches(event, **node_identity, event="node.started", run_id=run_id))
        else:
            node_span = _one(node_spans)
            _require(node_span["name"] == "node." + call["node_key"]
                     and _matches(node_span["attributes"], node_attempt_id=call["node_attempt_id"]), "node_trace_ancestry")
        parents = set()
        parent_id = unit_span["parent_span_id"]
        while parent_id != call["node_span_id"]:
            _require(parent_id not in parents and len(parents) < 8, "unit_trace_ancestry")
            parents.add(parent_id)
            outer_id, outer = _one((unit_id, item) for unit_id, unit in node["units"].items()
                                   for item in unit["attempts"] if item.get("span_id") == parent_id)
            _require(outer["ended_at"] and outer["status"] in {"succeeded", "failed", "interrupted"}
                     and _matches(outer, trace_id=attempt["trace_id"], node_attempt_id=call["node_attempt_id"]),
                     "unit_trace_ancestry")
            parent_spans = [span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=parent_id)]
            if not parent_spans:
                _require(outer["status"] == "interrupted" and call["node_status"] == "interrupted",
                         "unit_trace_ancestry")
                _one(event for event in events if _matches(event, event="unit.started", run_id=run_id,
                    node_key=call["node_key"], node_attempt_id=call["node_attempt_id"], unit_id=outer_id,
                    unit_attempt_id=outer["attempt_id"], trace_id=attempt["trace_id"], span_id=parent_id))
                break
            parent = _one(parent_spans)
            _require(parent["name"] == "unit." + call["node_key"] and
                     _matches(parent["attributes"], unit_attempt_id=outer["attempt_id"]), "unit_trace_ancestry")
            parent_id = parent["parent_span_id"]
        return {"trace_id": attempt["trace_id"], "span_id": started["span_id"]}

    def _authenticate(self, ctx, evidence, config, unit_id, operation, prompt_version, payload, request_hash):
        row, state, reservation, call = evidence
        run_id, node_key = row["run_id"], ctx.node_key
        version, config_path = _CONTRACTS[node_key, operation]
        execution_config = state["execution_config"]
        origin_config = execution_config
        for field in config_path:
            origin_config = origin_config.get(field, {})
        if operation == "map_form_fields" and not origin_config:
            origin_config = execution_config["structured_provider"]
        origin_mode = origin_config.get("mode", "chat_completions" if operation == "material_semantic_recall" else None)
        _require(call is not None and state["status"] == row["status"] and row["status"] in _SEALED
                 and state["capture_policy"] is True and state.get("artifact_scope", "standard") == "standard"
                 and prompt_version == version and config.service == "generic"
                 and (config.endpoint, config.model) == (DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL)
                 and origin_mode == "chat_completions"
                 and _matches(origin_config, endpoint=config.endpoint, model=config.model,
                              auth_env=config.auth_env) and origin_config.get("service", "generic") == "generic",
                 "provider_contract")
        _require(_matches(call, node_key=node_key, unit_id=unit_id, simulated=False, transport_status="response_received",
                          settlement_status="known_usage_cost_estimate", unit_status="succeeded")
                 and call["transport_started_at"] is not None and call["transport_finished_at"] is not None
                 and call["node_status"] in {"succeeded", "failed", "interrupted"}
                 and call["job_attempt_status"] in _SEALED | {"retry_wait", "lease_expired"}
                 and call["job_trace_status"] in ({"captured", "partial"} if call["node_status"] == "interrupted" else {"captured"})
                 and _matches(reservation, call_id=call["call_id"], call_attempt=call["call_attempt"],
                              node_attempt_id=call["node_attempt_id"], unit_attempt_id=call["unit_attempt_id"],
                              settlement_status=call["settlement_status"], response_sha256=call["response_sha256"],
                              input_hash=request_hash, exceeds_reserved_upper=False)
                 and Decimal(reservation["estimated_upper_usd"]) == call["estimated_upper_usd"]
                 and Decimal(reservation["known_usage_cost_estimate_usd"]) == call["known_usage_cost_estimate_usd"],
                 "transport_ledger")
        node = _node(state, node_key)
        unit = node["units"][unit_id]
        attempt = unit["attempts"][-1]
        parent = _one(item for item in node["attempts"] if item["attempt_id"] == call["node_attempt_id"])
        manifest = _one(item for item in row["node_manifest"] if item["key"] == node_key)
        _require(node["version"] == unit["version"] == manifest["version"] == call["node_version"] == call["unit_version"]
                 and _matches(unit, unit_id=unit_id, input_hash=call["unit_input_hash"], output_hash=call["unit_output_hash"])
                 and _matches(attempt, status="succeeded", attempt_id=call["unit_attempt_id"],
                              node_attempt_id=call["parent_node_attempt_id"], trace_id=call["unit_trace_id"],
                              span_id=call["unit_span_id"], input_hash=unit["input_hash"], output_hash=unit["output_hash"])
                 and _matches(parent, status=call["node_status"], trace_id=call["node_trace_id"], span_id=call["node_span_id"])
                 and attempt["ended_at"] and parent["ended_at"] and attempt["trace_id"] == parent["trace_id"]
                 and call["parent_node_attempt_id"] == call["node_attempt_id"], "unit_attempt")
        checkpoint = _checkpoint(self.store, unit, run_id, node_key, unit_id)
        origin_unit = _owned_json(self.store, unit["input_ref"], run_id)
        _require(checkpoint["node_attempt_id"] == parent["attempt_id"] and digest(origin_unit) == unit["input_hash"],
                 "unit_artifacts")
        suffix = f'{call["call_id"]}-{call["call_attempt"]}'
        captures = {}
        for kind in ("request", "response", "validation"):
            capture = _one(item for item in parent["captures"] if item["name"] == f"{kind}-{suffix}")
            _require(_matches(capture, status="captured", node_attempt_id=parent["attempt_id"], unit_id=unit_id,
                              unit_attempt_id=attempt["attempt_id"], trace_id=attempt["trace_id"], hash=capture["ref"]["sha256"]),
                     "capture_binding")
            captures[kind] = _owned_json(self.store, capture["ref"], run_id)
        response, validation = captures["response"], captures["validation"]
        _require(digest(captures["request"]) == request_hash and captures["request"] == payload
                 and digest(response) == call["response_sha256"]
                 and _matches(validation, status="passed", call_id=call["call_id"], call_attempt=call["call_attempt"],
                              unit_id=unit_id) and isinstance(validation.get("validated_output"), dict),
                 "request_response_validation")
        usage = {"input_tokens": response["usage"]["prompt_tokens"], "output_tokens": response["usage"]["completion_tokens"],
                 "total_tokens": response["usage"]["total_tokens"]}
        _require(reservation["usage"] == usage and _matches(call, **usage), "usage_proof")
        choice = response["choices"][0]
        candidate = json.loads(choice["message"]["content"])
        _require(choice["finish_reason"] == "stop" and isinstance(candidate, dict), "complete_response")
        trace = self._traces(run_id, node, call, attempt, request_hash, operation, prompt_version, unit_id)
        current_unit = ctx._record["units"][unit_id]
        _require(ctx._active_unit["unit_id"] == unit_id)
        current_inputs = _owned_json(self.store, current_unit["input_ref"], ctx.run_id)
        _require(digest(current_inputs) == current_unit["input_hash"])
        sources = self._bindings(ctx, state, current_inputs, origin_unit, payload, operation)
        receipt = {"schema_version": VERSION, "origin_run_id": run_id, "origin_call_id": call["call_id"],
                   "origin_call_attempt": call["call_attempt"], "origin_unit_attempt_id": attempt["attempt_id"],
                   "origin_unit_output_sha256": unit["output_hash"], "origin_node_version": node["version"],
                   "current_node_version": ctx._record["version"], "origin_trace": trace, "request_sha256": request_hash,
                   "response_sha256": call["response_sha256"], "source_sha256": sources, "operation": operation,
                   "prompt_version": prompt_version, "new_external_calls": 0}
        return candidate, receipt

    def revalidate(self, ctx, config, unit_id, operation, prompt_version, payload, validate):
        request_hash = digest(payload)
        found = self.matches.get((ctx.node_key, unit_id, request_hash))
        if found is None:
            return None
        if (ctx.node_key, operation) not in _CONTRACTS:
            raise ProviderFailure("MODEL_REUSE_OPERATION_UNSUPPORTED")
        # Prefer the nearest eligible paid success. A paid match with no
        # authentic success cannot silently fall through to another purchase.
        successful = next((item for item in found if _recorded_success(item, ctx.node_key)), None)
        if successful is None:
            raise ProviderFailure("MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE")
        try:
            candidate, receipt = self._authenticate(ctx, successful, config, unit_id, operation, prompt_version, payload, request_hash)
        except _SourceScopeChanged:
            ctx.call_event("candidate.source_scope_changed", {"operation": operation, "input_hash": request_hash,
                                                             "call_id": successful[2]["call_id"], "status": "source_changed"})
            return None
        except _READ_ERRORS as error:
            row, _, reservation, _ = successful
            ctx.capture("model-response-rejected", {"schema_version": VERSION, "origin_run_id": row["run_id"],
                "origin_call_id": reservation["call_id"], "origin_call_attempt": reservation["call_attempt"],
                "request_sha256": request_hash, "evidence": getattr(error, "evidence", type(error).__name__),
                "new_external_calls": 0})
            raise ProviderFailure("MODEL_REUSE_EVIDENCE_INVALID") from error
        if ctx.capture("model-response-origin", receipt)["status"] != "captured":
            raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
        metadata = {"reused_from_run_id": receipt["origin_run_id"], "call_id": receipt["origin_call_id"],
                    "operation": operation, "prompt_version": prompt_version, "input_hash": request_hash,
                    "output_hash": receipt["response_sha256"]}
        with ctx._observer.span("provider.revalidate", ctx._metadata(**metadata), links=[receipt["origin_trace"]]):
            try:
                proposal = validate(candidate)
                if not isinstance(proposal, dict):
                    raise ProviderFailure("PROVIDER_VALIDATOR_CONTRACT_INVALID")
            except Exception:
                ctx.call_event("candidate.revalidation_failed", {**metadata, "validation_status": "failed"})
                raise
            if ctx.capture("model-response-revalidated", {"schema_version": VERSION,
                    "origin_call_id": receipt["origin_call_id"], "request_sha256": request_hash,
                    "validated_output_sha256": digest(proposal)})["status"] != "captured":
                raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
            ctx.call_event("candidate.revalidated", {**metadata, "validation_status": "passed"})
        reused = getattr(ctx, "_revalidated_model_units", None)
        if reused is None:
            ctx._revalidated_model_units = {unit_id}
        else:
            reused.add(unit_id)
        return proposal
