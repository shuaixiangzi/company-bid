"""Revalidate paid platform candidates inside the normal generation units."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
from pathlib import PurePosixPath
import re
from threading import Lock

from ..chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from ..frozen_artifacts import FrozenArtifactBindingError, checkpoint_owner, frozen_artifact_paths, frozen_sources
from ..observability import redact_payload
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
_MATERIAL_RECALL = "material_semantic_recall"
_FORM_MAPPING = "map_form_fields"
_HIGH_RISK_EXTRACT = "extract_high_risk_checklist"
_HIGH_RISK_SELECTION_INVALID = "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"
_HIGH_RISK_FAILURE_PROOF_VERSION = "high-risk-source-failure-v1"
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


def _request_capture_binding(captured, payload, ledger_hash):
    _require(digest(payload) == ledger_hash, "request_response_validation")
    if captured == payload:
        return "exact"
    # The historical diagnostic capture normalizes URLs and removes credentials.
    # The paid reservation and trace still bind the complete original wire.
    _require(captured == redact_payload(payload), "request_response_validation")
    return "diagnostic_projection"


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


def _recorded_high_risk_source_failure(evidence, origin_run_id, node_key, operation, unit_id):
    row, state, reservation, call = evidence
    if (node_key != "N3" or operation != _HIGH_RISK_EXTRACT
            or origin_run_id != row["run_id"] or row["status"] != "failed" or state["status"] != "failed"
            or row["error_code"] != _HIGH_RISK_SELECTION_INVALID
            or not _matches(call, node_key=node_key, unit_id=unit_id, call_attempt=1, unit_status="failed",
                            node_status="failed", job_attempt_status="failed", job_trace_status="captured",
                            simulated=False, transport_status="response_received",
                            settlement_status="known_usage_cost_estimate")):
        return False
    record = _node(state, node_key)["units"].get(unit_id, {})
    attempts = record.get("attempts", [])
    reservations = [entry for entry in state["call_budget"]["reservations"] if _matches(
        entry, node_key=node_key, unit_id=unit_id, call_kind="model")]
    return (record.get("status") == "failed" and len(attempts) == 1 and not record.get("output_ref")
            and not record.get("output_hash") and reservations == [reservation]
            and _matches(attempts[0], error_code=_HIGH_RISK_SELECTION_INVALID, error_type="ProviderFailure",
                         attempt_id=call["unit_attempt_id"], status="failed"))


def _cancelled_origin(row, state, call):
    cancelled_at = row.get("cancel_requested_at")
    return (cancelled_at is not None and row["status"] == "cancelled"
            and state["status"] in {"running", "cancelled"}
            and _matches(call, job_attempt_status="cancelled", node_status="interrupted")
            and call["job_trace_status"] in {"captured", "partial"}
            and call["fencing_token"] == row["fencing_token"]
            and call["transport_finished_at"] is not None and call["transport_finished_at"] <= cancelled_at)


def _scope(store, state, node_key):
    record = _node(state, "N0")
    try:
        owner = checkpoint_owner(record, state)
        frozen = _checkpoint(store, record, owner, "N0")["data"]
        manifest = frozen["manifest"]
        sources = frozen_sources(manifest)
        artifacts = frozen_artifact_paths(frozen, owner)
    except FrozenArtifactBindingError as exc:
        raise _EvidenceMismatch(exc.evidence) from exc
    roles = dict(manifest["source_roles"])
    if node_key == "N4":
        plan = _node(state, "N3")
        plan_owner = plan["output_ref"]["path"].split("/")[1]
        prepared = _checkpoint(store, plan, plan_owner, "N3")["data"]["prepared"]
        for source in prepared["sources"]:
            source_id = source["source_id"]
            if source_id not in sources:
                sources[source_id] = source
                roles[source_id] = "n3_prepared_scope"
    return _primary_scope(frozen), (sources, roles, artifacts, manifest)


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


def _semantic_inventory_digest(manifest):
    # Match the semantic adapter's frozen inventory without resolving the
    # historical absolute paths. Each path already binds to an N0 artifact.
    return digest([{"kind": group, "id": item.get("source_id", item.get("attachment_id")),
                    "path": item["path"], "sha256": item["sha256"]}
                   for group in ("sources", "attachments") for item in manifest[group]])


def _journal(store, run_id, token, filename):
    relative = f"runs/{run_id}/attempts/{token}/{filename}"
    path = store.resolve(relative)
    _require(path == store.root / relative and path.stat().st_size <= 32 * 1024 * 1024)
    return [json.loads(line) for line in path.read_bytes().splitlines()]


class ModelResponseIndex:
    def __init__(self, store, config):
        self.store = store
        self.matches = {}
        self.paid_wires = {}
        self.scopes = {}
        self.semantic_scopes = {}
        self.planning_scopes = {}
        self.writing_scopes = {}
        self.writing_inputs = {}
        self.origin_states = {}
        self.origin_runs = {}
        self.ocr_pages = {}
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
                self.origin_states[run_id] = state
                self.origin_runs[run_id] = row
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
                    evidence = (row, state, reservation, call)
                    self.matches.setdefault(address, []).append(evidence)
                    self.paid_wires.setdefault((node_key, reservation["input_hash"]), evidence)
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

    def _verify_operation_scope(self, current, old, operation, source_ids=None):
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
                if source_ids is not None:
                    source_set = {key for key, role in scope[1].items() if role != "tender"} | source_ids
                    inputs["sources"] = [item for item in manifest["sources"] if item["source_id"] in source_set]
                    inputs["source_roles"] = {key: role for key, role in scope[1].items() if key in source_set}
                for group in ("sources", "attachments"):
                    for source in inputs[group]:
                        self._verify_source(source, scope)
                    inputs[group] = [{k: v for k, v in source.items() if k != "path"} for source in inputs[group]]
                identities.append(inputs)
        if identities[0] != identities[1]:
            raise _SourceScopeChanged()

    def _semantic_inputs(self, state):
        with self.lock:
            run_id = state["run_id"]
            if run_id not in self.semantic_scopes:
                extract = _node(state, "N2")
                try:
                    owner = checkpoint_owner(extract, state)
                except FrozenArtifactBindingError as exc:
                    raise _EvidenceMismatch("semantic_requirement_checkpoint") from exc
                requirements = _checkpoint(self.store, extract, owner, "N2")["data"]["extracted"]["requirements"]
                indexed = {item["requirement_id"]: item for item in requirements}
                _require(len(indexed) == len(requirements), "semantic_requirement_checkpoint")
                record = _node(state, "N3")["units"]["semantic-catalog"]
                catalog = _checkpoint(self.store, record, run_id, "N3", "semantic-catalog")["data"]
                inputs = _owned_json(self.store, record["input_ref"], run_id)
                _require(digest(inputs) == record["input_hash"], "semantic_catalog_checkpoint")
                self.semantic_scopes[run_id] = indexed, catalog, inputs
            return self.semantic_scopes[run_id]

    def _planning_inputs(self, state, manifest):
        from ..planning import verify_extraction_inputs

        with self.lock:
            run_id = state["run_id"]
            if run_id not in self.planning_scopes:
                try:
                    reading_record = _node(state, "N1")
                    extract_record = _node(state, "N2")
                    reading = _checkpoint(self.store, reading_record, checkpoint_owner(reading_record, state), "N1")["data"]
                    extracted = _checkpoint(self.store, extract_record, checkpoint_owner(extract_record, state), "N2")["data"]
                except FrozenArtifactBindingError as exc:
                    raise _EvidenceMismatch("planning_source_checkpoint") from exc
                plan_unit = _node(state, "N3")["units"]["plan-assemble"]
                inputs = _owned_json(self.store, plan_unit["input_ref"], run_id)
                _require(digest(inputs) == plan_unit["input_hash"] and
                         reading_record["output_hash"] == extract_record["input_hash"] and
                         reading["parsed"] == extracted["parsed"] and
                         reading["manifest"] == extracted["manifest"] == manifest and
                         _matches(inputs, manifest=manifest, parsed_hash=digest(reading["parsed"]),
                                  extracted=extracted["extracted"], config=state["execution_config"].get("planning", {}))
                         and "material_manifest" not in inputs and "certified_document_map_sha256" not in inputs,
                         "planning_source_checkpoint")
                verified = verify_extraction_inputs(extracted["extracted"], reading["parsed"], manifest, degrade=True)
                self.planning_scopes[run_id] = extracted, inputs["config"], verified
            return self.planning_scopes[run_id]

    def _full_page_ocr(self, state, document, unit, block):
        reading = _node(state, "N1")
        try:
            owner = checkpoint_owner(reading, state)
        except FrozenArtifactBindingError as exc:
            raise _EvidenceMismatch("high_risk_ocr_extent") from exc
        historical = state if owner == state["run_id"] else self.origin_states[owner]
        owner_read = _node(historical, "N1")
        _require(owner_read["output_ref"] == reading["output_ref"], "high_risk_ocr_extent")
        locator = block["locator"].split("/ocr/", 1)[0]
        _require(document["format"] == "pdf" and "/ocr/" in block["locator"]
                 and unit["coverage"]["origin"] in {"ocr", "mixed"}
                 and sum(item.get("kind") == "ocr_full_page_replacement" and item.get("locator") == locator
                         for item in unit["coverage"].get("transformations", [])) == 1, "high_risk_ocr_extent")
        key = owner, unit["unit_id"], locator
        with self.lock:
            if key not in self.ocr_pages:
                proof = []
                for unit_id, record in owner_read["units"].items():
                    if not unit_id.startswith("tender-ocr-") or record["status"] != "succeeded":
                        continue
                    inputs = _owned_json(self.store, record["input_ref"], owner)
                    identity = inputs["identity"]
                    if not _matches(identity, source_id=document["source_id"], source_sha256=document["sha256"],
                                    unit_id=unit["unit_id"], locator=locator, page=unit["page"],
                                    object_kind="pdf_page", bbox=None):
                        continue
                    output = _checkpoint(self.store, record, owner, "N1", unit_id)["data"]
                    _require(digest(inputs) == record["input_hash"] and unit_id == "tender-ocr-" + digest(identity)
                             and output["identity"] == identity
                             and output["image"]["sha256"] == identity["image_sha256"]
                             and output["response_raw_ref"]["sha256"] == output["response_raw_sha256"],
                             "high_risk_ocr_extent")
                    for ref in (output["image"], output["response_raw_ref"]):
                        _require(re.fullmatch(rf"runs/{owner}/artifacts/[^/\\]+", ref["path"]) and
                                 self.store.resolve(ref["path"]) == self.store.root / ref["path"], "high_risk_ocr_extent")
                        self.store.read_bytes(ref)
                    proof.append({"identity": identity, "renderer": inputs["renderer"],
                                  "raw_response_sha256": output["response_raw_sha256"],
                                  "reply_sha256": digest(output["reply"])})
                self.ocr_pages[key] = _one(proof)
            return self.ocr_pages[key]

    def _semantic_sources(self, state, origin, current_unit, origin_unit, body, prompt_version, provider, source_ids):
        from ..semantic_materials import SEMANTIC_VERSION, _catalog_payloads

        current_scope, old_scope = self._semantic_inputs(state), self._semantic_inputs(origin)
        _require({k: v for k, v in current_unit.items() if k != "source_files_sha256"} ==
                 {k: v for k, v in origin_unit.items() if k != "source_files_sha256"}, "semantic_query_binding")
        _require(current_scope[1] == old_scope[1], "semantic_catalog_checkpoint")
        for (_, catalog, inputs), unit in ((current_scope, current_unit), (old_scope, origin_unit)):
            _require(_matches(inputs, version=SEMANTIC_VERSION, source_files_sha256=unit["source_files_sha256"])
                     and re.fullmatch(r"[0-9a-f]{64}", unit["deterministic_query_sha256"])
                     and re.fullmatch(r"[0-9a-f]{64}", inputs["report_sha256"])
                     and _matches(catalog, version=SEMANTIC_VERSION, catalog_scope="all_frozen_proof_groups",
                                  catalog_truncated=False, catalog_sha256=digest(catalog["items"]))
                     and _matches(unit, route="semantic_recall_needed", prompt_version=prompt_version,
                                  catalog_sha256=catalog["catalog_sha256"], payload=body),
                     "semantic_catalog_checkpoint")
        query_id = body["query_id"]
        potential = [scope[0].get(query_id) for scope in (current_scope, old_scope)]
        requirement = {"requirement_id": query_id, "text": body["requirement"]}
        payloads = _catalog_payloads(requirement, current_scope[1], provider.max_input_chars)
        _require(body in payloads and current_unit["payload_sha256s"] == [digest(item) for item in payloads],
                 "semantic_catalog_wire_binding")
        # N3-derived queries retain the whole-manifest contract. A verified
        # N2 requirement can use its own immutable citations as the read set.
        if potential == [None, None]:
            return None
        _require(all(item is not None for item in potential), "semantic_requirement_binding")
        new, old = potential
        _require(new["text"] == requirement["text"] and new["citations"]
                 and {k: v for k, v in new.items() if k != "window_ids"} ==
                     {k: v for k, v in old.items() if k != "window_ids"}, "semantic_requirement_binding")
        source_ids.update(item["source_id"] for item in new["citations"])
        return source_ids

    def _bindings(self, ctx, state, current_unit, origin_unit, payload, operation, prompt_version, provider, unit_id=None):
        current_scope, current = self._frozen_scope(ctx._state, ctx.node_key)
        origin_scope, old = self._frozen_scope(state, ctx.node_key)
        _require(current_scope == origin_scope and current_scope[0] == self.store.claim.project_id)
        source_ids = {current_scope[1]}
        body = json.loads(payload["messages"][1]["content"])
        universe = old[0].keys() | current[0].keys()
        _source_ids(body, universe, source_ids)
        read_set_sources = None
        if operation == _MATERIAL_RECALL:
            for scope, unit in ((current, current_unit), (old, origin_unit)):
                _require(unit["source_files_sha256"] == _semantic_inventory_digest(scope[3]), "semantic_inventory")
                for key, value in scope[3].items():
                    if key not in {"sources", "source_roles"}:
                        _source_ids(value, universe, source_ids)
            read_set_sources = self._semantic_sources(ctx._state, state, current_unit, origin_unit, body,
                                                      prompt_version, provider, source_ids)
        elif operation in {_FORM_MAPPING, _HIGH_RISK_EXTRACT}:
            from .form_mapping_scope import form_mapping_read_set
            from .high_risk_reuse_scope import high_risk_extraction_read_set

            expected = {key: value for key, value in body.items() if key != "task_type"}
            _require(body["task_type"] == operation and current_unit == origin_unit,
                     "planning_request_unit_binding")
            read_sets = []
            for source_state, scope in ((ctx._state, current), (state, old)):
                frozen, options, verified = self._planning_inputs(source_state, scope[3])
                if operation == _FORM_MAPPING:
                    _require(expected == current_unit, "form_mapping_wire_binding")
                    read_sets.append(form_mapping_read_set(unit_id, body, frozen, options, verified))
                else:
                    audit = _node(source_state, "N3")["units"]["n3-high-risk-audit"]
                    inputs = _owned_json(self.store, audit["input_ref"], source_state["run_id"])
                    _require(digest(inputs) == audit["input_hash"], "high_risk_batch_inventory")
                    read_sets.append(high_risk_extraction_read_set(
                        unit_id, expected, current_unit, inputs, frozen, verified, provider.max_input_chars,
                        lambda document, unit, block: self._full_page_ocr(source_state, document, unit, block)))
            _require(read_sets[0] == read_sets[1], "planning_operation_read_set_changed")
            source_ids.update(read_sets[0]["source_ids"])
            read_set_sources = source_ids
        if ctx.node_key == "N3" or operation == "build_document_map":
            self._verify_operation_scope(current, old, operation, read_set_sources)
            if ctx.node_key == "N3":
                source_ids.update(key for key, role in current[1].items() if read_set_sources is None or role != "tender")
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

    def _writing_plan(self, state):
        from .writing_reuse_scope import FrozenWritingPlan

        with self.lock:
            run_id = state["run_id"]
            if run_id not in self.writing_scopes:
                n1, n2, n3 = (_node(state, "N" + str(number)) for number in (1, 2, 3))
                _require(_node(state, "N0")["output_hash"] == n1["input_hash"]
                         and n1["output_hash"] == n2["input_hash"] and n2["output_hash"] == n3["input_hash"],
                         "writing_prefix_binding")
                ids = [checkpoint_owner(record, state) for record in (n1, n2, n3)]
                reading, extraction, plan = (_checkpoint(self.store, node, owner, node["key"])["data"]
                                             for node, owner in zip((n1, n2, n3), ids, strict=True))
                plan_state = state if ids[2] == run_id else self.origin_states[ids[2]]
                assembly = _node(plan_state, "N3")["units"]["plan-assemble"]
                assembled = _checkpoint(self.store, assembly, ids[2], "N3", "plan-assemble")["data"]
                inputs = _owned_json(self.store, assembly["input_ref"], ids[2])
                _require(digest(inputs) == assembly["input_hash"] and inputs["extracted"] == extraction["extracted"]
                         and inputs["parsed_hash"] == digest(reading["parsed"]) == assembled["report"]["parsed_hash"]
                         and inputs["manifest"] == reading["manifest"] == extraction["manifest"], "writing_plan_binding")
                refs = {"N1": n1["output_ref"], "N2": n2["output_ref"], "N3_plan_input": assembly["input_ref"],
                        "N3_plan_output": assembly["output_ref"]}
                self.writing_scopes[run_id] = FrozenWritingPlan(reading, extraction, plan, assembled,
                                                              state["execution_config"], refs)
            return self.writing_scopes[run_id]

    def _writing_paid_input(self, state, unit_id):
        with self.lock:
            identity = (state["run_id"], unit_id)
            if identity not in self.writing_inputs:
                record = _node(state, "N4")["units"][unit_id]
                inputs = _owned_json(self.store, record["input_ref"], state["run_id"])
                _require(digest(inputs) == record["input_hash"], "writing_origin_input")
                self.writing_inputs[identity] = inputs
            return self.writing_inputs[identity]

    def _writing_revalidation(self, ctx, config, unit_id, prompt_version, payload, request_hash):
        from .writing_reuse_scope import WritingScopeChanged, WritingScopeError, _task_seed, writing_scope_equivalence, writing_wire

        if ctx._state["execution_config"].get("project_answer_snapshot") or not any(key[0] == "N4" for key in self.matches):
            return None
        current = self._writing_paid_input(ctx._state, unit_id)
        if "writing_task" not in current.get("context", {}) or "project_constraints" not in current["context"]:
            return None
        seed = _task_seed(current)
        variants = []
        unavailable = None
        for (node_key, old_id, _), matches in self.matches.items():
            if node_key != "N4":
                continue
            for evidence in matches:
                row, state, reservation, call = evidence
                if state["execution_config"].get("project_answer_snapshot"):
                    continue
                try:
                    old = self._writing_paid_input(state, old_id)
                    if "writing_task" not in old.get("context", {}) or _task_seed(old) != seed:
                        continue
                    offsets, sources, ignored = writing_scope_equivalence(current, old)
                except WritingScopeError as error:
                    variants.append((evidence, error.evidence))
                    continue
                except _READ_ERRORS as error:
                    if old_id != unit_id:
                        continue
                    self._reject_paid(ctx, evidence, request_hash, getattr(error, "evidence", "writing_input_evidence"))
                    raise ProviderFailure("MODEL_REUSE_EVIDENCE_INVALID") from error
                if not _recorded_success(evidence, "N4"):
                    if unavailable is None:
                        unavailable = evidence
                    continue
                try:
                    node = _node(state, "N4")
                    parent = _one(item for item in node["attempts"] if item["attempt_id"] == call["node_attempt_id"])
                    name = f'request-{reservation["call_id"]}-{reservation["call_attempt"]}'
                    capture = _one(item for item in parent["captures"] if item["name"] == name)
                    wire = _owned_json(self.store, capture["ref"], row["run_id"])
                    writing_wire(current, payload)
                    writing_wire(old, wire)
                    candidate, receipt = self._authenticate(ctx, evidence, config, unit_id, "writing", prompt_version,
                        wire, reservation["input_hash"], writing_adjustment=(old_id, request_hash, offsets, sources, ignored))
                    return evidence, candidate, receipt
                except WritingScopeChanged as error:
                    variants.append((evidence, error.evidence))
                except _READ_ERRORS as error:
                    self._reject_paid(ctx, evidence, request_hash, getattr(error, "evidence", "writing_origin_evidence"))
                    raise ProviderFailure("MODEL_REUSE_EVIDENCE_INVALID") from error
        if unavailable is not None:
            self._reject_paid(ctx, unavailable, request_hash, "paid_writing_response_unavailable")
            raise ProviderFailure("MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE")
        if variants:
            evidence, _ = variants[0]
            row, _, reservation, _ = evidence
            if ctx.capture("model-response-writing-scope-changed", {"schema_version": VERSION,
                    "origin_run_id": row["run_id"], "origin_unit_id": reservation["unit_id"],
                    "origin_request_sha256": reservation["input_hash"], "request_sha256": request_hash,
                    "evidence": sorted({reason for _, reason in variants})})["status"] != "captured":
                raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
        return None

    def _writing_source_binding(self, ctx, state, current, old, sources, ignored):
        current_primary, current_scope = self._frozen_scope(ctx._state, "N4")
        old_primary, old_scope = self._frozen_scope(state, "N4")
        _require(current_primary == old_primary and current_primary[0] == self.store.claim.project_id,
                 "writing_primary_tender_changed")
        selected = set(sources) | {current_primary[1]}
        for scope, unit, unsupported in zip((current_scope, old_scope), (current, old), ignored, strict=True):
            for binding in unit["sources"]:
                sid = binding["source_id"]
                source = scope[0][sid]
                _require(source["sha256"] == binding["sha256"] and sid in selected | unsupported, "writing_source_inventory")
                self._verify_source(source, scope)
        for sid in selected:
            _require(current_scope[1][sid] == old_scope[1][sid]
                     and {k: v for k, v in current_scope[0][sid].items() if k != "path"}
                     == {k: v for k, v in old_scope[0][sid].items() if k != "path"}, "writing_source_identity_changed")
            self._verify_source(current_scope[0][sid], current_scope)
            self._verify_source(old_scope[0][sid], old_scope)
        return {sid: current_scope[0][sid]["sha256"] for sid in sorted(selected)}

    def _traces(self, run_id, node, call, attempt, request_hash, operation, prompt_version, unit_id, *, cancelled=False,
                source_selection_failure=False):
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
        validation_status = "failed" if source_selection_failure else "passed"
        failure = {"error_code": _HIGH_RISK_SELECTION_INVALID} if source_selection_failure else {}
        _require(_matches(completed, **identity, **wire_identity, **failure,
                          event="call.failed" if source_selection_failure else "call.completed", run_id=run_id,
                          validation_status=validation_status, output_hash=call["response_sha256"],
                          span_id=started["span_id"], usage_status="known"))
        call_span = _one(span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=started["span_id"]))
        unit_span = _one(span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=attempt["span_id"]))
        _require(_matches(call_span, name="provider.call", parent_span_id=attempt["span_id"])
                 and (call_span["status"] == "ERROR") == source_selection_failure
                 and _matches(call_span["attributes"], **identity, **wire_identity, **failure, validation_status=validation_status,
                              output_hash=call["response_sha256"]))
        _require(_matches(unit_span, name="unit." + call["node_key"])
                 and (unit_span["status"] == "ERROR") == source_selection_failure
                 and _matches(unit_span["attributes"], **identity, input_hash=call["unit_input_hash"],
                              output_hash=call["unit_output_hash"]))
        if source_selection_failure:
            paid = _one(item for item in events if _matches(item, **identity, event="call.usage_recorded",
                run_id=run_id, span_id=started["span_id"], call_id=call["call_id"], call_attempt=call["call_attempt"],
                input_hash=request_hash, usage_status="known", output_hash=call["response_sha256"],
                status=call["settlement_status"], input_tokens=call["input_tokens"], output_tokens=call["output_tokens"],
                total_tokens=call["total_tokens"]))
            cost = paid.get("cost")
            _require(type(cost) in (int, float) and Decimal(str(cost)) == call["known_usage_cost_estimate_usd"],
                     "historical_usage_trace")
            _one(item for item in events if _matches(item, **identity, **failure, event="unit.failed", run_id=run_id,
                input_hash=call["unit_input_hash"], span_id=attempt["span_id"]))
            _require(not any(item.get("event") == "unit.checkpointed" and _matches(item, **identity) for item in events),
                     "failed_unit_has_checkpoint")
        node_identity = {"node_key": call["node_key"], "node_attempt_id": call["node_attempt_id"],
                         "trace_id": attempt["trace_id"], "span_id": call["node_span_id"]}
        node_spans = [span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=call["node_span_id"])]
        if not node_spans:
            # A later interruption can leave the outer span unfinished even
            # after the successful unit, its transport, and its usage committed.
            _require(call["node_status"] == "interrupted" and not cancelled, "node_trace_ancestry")
            _one(event for event in events if _matches(event, **node_identity, event="node.started", run_id=run_id))
        else:
            node_span = _one(node_spans)
            _require(node_span["name"] == "node." + call["node_key"]
                     and _matches(node_span["attributes"], node_attempt_id=call["node_attempt_id"])
                     and (not cancelled or node_span["status"] == "ERROR"), "node_trace_ancestry")
        parents = set()
        parent_id = unit_span["parent_span_id"]
        while parent_id != call["node_span_id"]:
            _require(parent_id not in parents and len(parents) < 8, "unit_trace_ancestry")
            parents.add(parent_id)
            outer_id, outer = _one((unit_id, item) for unit_id, unit in node["units"].items()
                                   for item in unit["attempts"] if item.get("span_id") == parent_id)
            unfinished = cancelled and outer["status"] == "running" and not outer.get("ended_at")
            _require((unfinished or outer.get("ended_at") and outer["status"] in {"succeeded", "failed", "interrupted"})
                     and _matches(outer, trace_id=attempt["trace_id"], node_attempt_id=call["node_attempt_id"]),
                     "unit_trace_ancestry")
            parent_spans = [span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=parent_id)]
            if not parent_spans:
                _require(outer["status"] == "interrupted" and call["node_status"] == "interrupted" and not cancelled,
                         "unit_trace_ancestry")
                _one(event for event in events if _matches(event, event="unit.started", run_id=run_id,
                    node_key=call["node_key"], node_attempt_id=call["node_attempt_id"], unit_id=outer_id,
                    unit_attempt_id=outer["attempt_id"], trace_id=attempt["trace_id"], span_id=parent_id))
                break
            parent = _one(parent_spans)
            _require(parent["name"] == "unit." + call["node_key"] and
                     _matches(parent["attributes"], unit_attempt_id=outer["attempt_id"]) and
                     (not unfinished or parent["status"] == "ERROR"), "unit_trace_ancestry")
            parent_id = parent["parent_span_id"]
        return {"trace_id": attempt["trace_id"], "span_id": started["span_id"]}

    def _prove_old_high_risk_source_failure(self, state, payload, candidate):
        from ..high_risk_audit import HighRiskAuditError, _Checklist, _cross_source_review, _ground_item, _index_source, _strict

        _, scope = self._frozen_scope(state, "N3")
        frozen, _, _ = self._planning_inputs(state, scope[3])
        blocks = _index_source(frozen["parsed"])
        body = json.loads(payload["messages"][1]["content"])
        allowed_parts = {(block_id, row, column) for block_id, _, _, row, column, _ in body["sources"]}
        allowed = {part[0] for part in allowed_parts}
        failed = []
        for index, item in enumerate(_strict(_Checklist, candidate).items):
            try:
                _ground_item(item, blocks, allowed, allowed_parts)
            except HighRiskAuditError as exc:
                if exc.code != _HIGH_RISK_SELECTION_INVALID:
                    raise
                reviews = _cross_source_review(item, blocks, allowed, allowed_parts)
                _require(len(reviews) >= 2, "historical_multi_source_grounding")
                failed.append({"candidate_index": index, "selection_count": len(item.source_spans),
                               "source_proofs": [{"source_id": review["source_id"], "locations": len(review["locations"]),
                                                  "proof_sha256": digest(review)} for review in reviews]})
        _require(failed, "historical_multi_source_grounding")
        return failed

    def _parent_failure_revalidation(self, parent_id, unit_id, request_hash):
        parent = self.origin_states.get(parent_id)
        if parent is None or parent["status"] not in _SEALED:
            return None
        node = _node(parent, "N3")
        unit = node["units"].get(unit_id)
        if not unit or unit["status"] != "succeeded":
            return None
        attempt = unit["attempts"][-1]
        outer = _one(item for item in node["attempts"] if item["attempt_id"] == attempt["node_attempt_id"])
        names = {"model-response-origin", "model-response-revalidated"}
        proof_captures = [cap for cap in outer["captures"] if cap["name"] in names
                          and cap.get("unit_attempt_id") == attempt["attempt_id"]]
        if not proof_captures:
            return None
        artifacts = {}
        for name in sorted(names):
            cap = _one(cap for cap in proof_captures if cap["name"] == name)
            _require(_matches(cap, status="captured", unit_id=unit_id, trace_id=attempt["trace_id"],
                              node_attempt_id=outer["attempt_id"], hash=cap["ref"]["sha256"]),
                     "parent_revalidation_capture")
            artifacts[name] = _owned_json(self.store, cap["ref"], parent_id)
        original = artifacts["model-response-origin"]
        validated = artifacts["model-response-revalidated"]
        if not original.get("origin_failure"):
            return None
        row = self.origin_runs[parent_id]
        checkpoint = _checkpoint(self.store, unit, parent_id, "N3", unit_id)
        inputs = _owned_json(self.store, unit["input_ref"], parent_id)
        _require(row["status"] == parent["status"] and node["version"] == unit["version"]
                 and _matches(attempt, status="succeeded", input_hash=unit["input_hash"], output_hash=unit["output_hash"])
                 and attempt["ended_at"] and outer["ended_at"] and outer["trace_id"] == attempt["trace_id"]
                 and checkpoint["node_attempt_id"] == outer["attempt_id"] and digest(inputs) == unit["input_hash"]
                 and _matches(original, operation=_HIGH_RISK_EXTRACT, request_sha256=request_hash,
                              origin_unit_output_sha256=None, new_external_calls=0, current_node_version=node["version"])
                 and _matches(original["origin_failure"], version=_HIGH_RISK_FAILURE_PROOF_VERSION,
                              error_code=_HIGH_RISK_SELECTION_INVALID, unit_status="failed")
                 and _matches(validated, origin_call_id=original["origin_call_id"], request_sha256=request_hash,
                              validated_output_sha256=unit["output_hash"])
                 and not any(_matches(entry, node_key="N3", unit_id=unit_id, call_kind="model")
                             for entry in parent.get("call_budget", {}).get("reservations", [])),
                 "parent_revalidation_checkpoint")
        ancestry = parent_id
        for _ in range(64):
            previous = self.origin_runs.get(ancestry, {}).get("parent_run_id")
            if previous is None or previous == original["origin_run_id"]:
                break
            ancestry = previous
        _require(previous is not None and previous == original["origin_run_id"], "parent_revalidation_lineage")
        key = parent_id, row["fencing_token"]
        with self.lock:
            if key not in self.journals:
                self.journals[key] = tuple(_journal(self.store, *key, name) for name in ("events.jsonl", "spans.jsonl"))
            events, spans = self.journals[key]
        identity = {"node_key": "N3", "node_attempt_id": outer["attempt_id"], "trace_id": attempt["trace_id"],
                    "unit_id": unit_id, "unit_attempt_id": attempt["attempt_id"]}
        replay_metadata = {"reused_from_run_id": original["origin_run_id"], "call_id": original["origin_call_id"],
                           "operation": _HIGH_RISK_EXTRACT, "prompt_version": original["prompt_version"],
                           "input_hash": request_hash, "output_hash": original["response_sha256"]}
        done = _one(event for event in events if _matches(event, **identity, **replay_metadata, run_id=parent_id,
                                                        event="candidate.revalidated", validation_status="passed"))
        span = _one(span for span in spans if _matches(span, trace_id=attempt["trace_id"], span_id=done["span_id"]))
        _require(_matches(span, name="provider.revalidate", parent_span_id=attempt["span_id"],
                          links=[original["origin_trace"]]) and span["status"] != "ERROR"
                 and _matches(span["attributes"], **identity, **replay_metadata), "parent_revalidation_trace")
        _one(event for event in events if _matches(event, **identity, run_id=parent_id, event="unit.checkpointed",
                        input_hash=unit["input_hash"], output_hash=unit["output_hash"], span_id=attempt["span_id"]))
        return {"receipt": original, "output_sha256": unit["output_hash"], "run_id": parent_id,
                "unit_attempt_id": attempt["attempt_id"], "input_sha256": unit["input_hash"],
                "checkpoint_sha256": unit["output_ref"]["sha256"], "trace_id": attempt["trace_id"],
                "span_id": done["span_id"]}

    def _authenticate(self, ctx, evidence, config, unit_id, operation, prompt_version, payload, request_hash,
                      *, source_selection_failure=False, writing_adjustment=None):
        row, state, reservation, call = evidence
        run_id, node_key = row["run_id"], ctx.node_key
        version, config_path = _CONTRACTS[node_key, operation]
        execution_config = state["execution_config"]
        origin_config = execution_config
        for field in config_path:
            origin_config = origin_config.get(field, {})
        if operation == "map_form_fields" and not origin_config:
            origin_config = execution_config["structured_provider"]
        origin_mode = origin_config.get("mode", "chat_completions" if operation == _MATERIAL_RECALL else None)
        cancelled = _cancelled_origin(row, state, call)
        _require(call is not None and (cancelled or state["status"] == row["status"] and row["status"] in _SEALED)
                 and state["capture_policy"] is True and state.get("artifact_scope", "standard") == "standard"
                 and prompt_version == version and config.service == "generic"
                 and (config.endpoint, config.model) == (DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL)
                 and origin_mode == "chat_completions"
                 and _matches(origin_config, endpoint=config.endpoint, model=config.model,
                              auth_env=config.auth_env) and origin_config.get("service", "generic") == "generic",
                 "provider_contract")
        origin_unit_status = "failed" if source_selection_failure else "succeeded"
        origin_unit_id = writing_adjustment[0] if writing_adjustment else unit_id
        _require(_matches(call, node_key=node_key, unit_id=origin_unit_id, simulated=False, transport_status="response_received",
                          settlement_status="known_usage_cost_estimate", unit_status=origin_unit_status)
                 and call["transport_started_at"] is not None and call["transport_finished_at"] is not None
                 and call["node_status"] in {"succeeded", "failed", "interrupted"}
                 and (cancelled or call["job_attempt_status"] in _SEALED | {"retry_wait", "lease_expired"})
                 and call["job_trace_status"] in ({"captured", "partial"} if call["node_status"] == "interrupted" else {"captured"})
                 and _matches(reservation, call_id=call["call_id"], call_attempt=call["call_attempt"],
                              node_attempt_id=call["node_attempt_id"], unit_attempt_id=call["unit_attempt_id"],
                              settlement_status=call["settlement_status"], response_sha256=call["response_sha256"],
                              input_hash=request_hash, exceeds_reserved_upper=False)
                 and Decimal(reservation["estimated_upper_usd"]) == call["estimated_upper_usd"]
                 and Decimal(reservation["known_usage_cost_estimate_usd"]) == call["known_usage_cost_estimate_usd"],
                 "transport_ledger")
        node = _node(state, node_key)
        unit = node["units"][origin_unit_id]
        attempt = unit["attempts"][-1]
        parent = _one(item for item in node["attempts"] if item["attempt_id"] == call["node_attempt_id"])
        manifest = _one(item for item in row["node_manifest"] if item["key"] == node_key)
        parent_bound = (parent["status"] == call["node_status"] and parent.get("ended_at") or
                        cancelled and parent["status"] == "running" and not parent.get("ended_at"))
        _require(node["version"] == unit["version"] == manifest["version"] == call["node_version"] == call["unit_version"]
                 and _matches(unit, unit_id=origin_unit_id, input_hash=call["unit_input_hash"], output_hash=call["unit_output_hash"])
                 and _matches(attempt, status=origin_unit_status, attempt_id=call["unit_attempt_id"],
                              node_attempt_id=call["parent_node_attempt_id"], trace_id=call["unit_trace_id"],
                              span_id=call["unit_span_id"], input_hash=unit["input_hash"], output_hash=unit.get("output_hash"))
                 and _matches(parent, trace_id=call["node_trace_id"], span_id=call["node_span_id"])
                 and attempt["ended_at"] and parent_bound and attempt["trace_id"] == parent["trace_id"]
                 and (not cancelled or datetime.fromisoformat(attempt["ended_at"]) <= row["cancel_requested_at"])
                 and call["parent_node_attempt_id"] == call["node_attempt_id"], "unit_attempt")
        origin_unit = _owned_json(self.store, unit["input_ref"], run_id)
        _require(digest(origin_unit) == unit["input_hash"], "unit_artifacts")
        if not source_selection_failure:
            checkpoint = _checkpoint(self.store, unit, run_id, node_key, origin_unit_id)
            _require(checkpoint["node_attempt_id"] == parent["attempt_id"], "unit_artifacts")
        suffix = f'{call["call_id"]}-{call["call_attempt"]}'
        captures = {}
        status_capture = "failure" if source_selection_failure else "validation"
        for kind in ("request", "response", status_capture):
            capture = _one(item for item in parent["captures"] if item["name"] == f"{kind}-{suffix}")
            _require(_matches(capture, status="captured", node_attempt_id=parent["attempt_id"], unit_id=origin_unit_id,
                              unit_attempt_id=attempt["attempt_id"], trace_id=attempt["trace_id"], hash=capture["ref"]["sha256"]),
                     "capture_binding")
            captures[kind] = _owned_json(self.store, capture["ref"], run_id)
        response, validation = captures["response"], captures[status_capture]
        request_capture_binding = _request_capture_binding(captures["request"], payload, reservation["input_hash"])
        _require(digest(response) == call["response_sha256"]
                 and _matches(validation, status="failed" if source_selection_failure else "passed",
                              call_id=call["call_id"], call_attempt=call["call_attempt"], unit_id=origin_unit_id),
                 "request_response_validation")
        if source_selection_failure:
            _require(validation.get("error_code") == _HIGH_RISK_SELECTION_INVALID and "validated_output" not in validation
                     and not any(item["name"] == f"validation-{suffix}" for item in parent["captures"]),
                     "historical_failure_capture")
        else:
            _require(isinstance(validation.get("validated_output"), dict), "request_response_validation")
        usage = {"input_tokens": response["usage"]["prompt_tokens"], "output_tokens": response["usage"]["completion_tokens"],
                 "total_tokens": response["usage"]["total_tokens"]}
        _require(reservation["usage"] == usage and _matches(call, **usage), "usage_proof")
        choice = _one(response["choices"]) if source_selection_failure else response["choices"][0]
        candidate = json.loads(choice["message"]["content"])
        _require(choice["finish_reason"] == "stop" and isinstance(candidate, dict), "complete_response")
        trace = self._traces(run_id, node, call, attempt, request_hash, operation, prompt_version, origin_unit_id,
                            cancelled=cancelled, source_selection_failure=source_selection_failure)
        current_unit = ctx._record["units"][unit_id]
        _require(ctx._active_unit["unit_id"] == unit_id)
        current_inputs = _owned_json(self.store, current_unit["input_ref"], ctx.run_id)
        _require(digest(current_inputs) == current_unit["input_hash"])
        if writing_adjustment:
            from .writing_reuse_scope import prove_writing_equivalence

            _, current_request_hash, offsets, scoped, ignored = writing_adjustment
            sources = self._writing_source_binding(ctx, state, current_inputs, origin_unit, scoped, ignored)
            candidate, writing_proof = prove_writing_equivalence(current_inputs, self._writing_plan(ctx._state),
                origin_unit, self._writing_plan(state), checkpoint["data"], validation["validated_output"], candidate, offsets, ignored)
        else:
            current_request_hash = request_hash
            sources = self._bindings(ctx, state, current_inputs, origin_unit, payload, operation, prompt_version, config, unit_id)
        receipt = {"schema_version": VERSION, "origin_run_id": run_id, "origin_call_id": call["call_id"],
                   "origin_call_attempt": call["call_attempt"], "origin_unit_attempt_id": attempt["attempt_id"],
                   "origin_unit_output_sha256": unit.get("output_hash"), "origin_node_version": node["version"],
                   "current_node_version": ctx._record["version"], "origin_trace": trace, "request_sha256": current_request_hash,
                   "origin_request_capture_binding": request_capture_binding,
                   "origin_request_capture_sha256": digest(captures["request"]),
                   "origin_job_cancelled_after_unit": cancelled,
                   "response_sha256": call["response_sha256"], "source_sha256": sources, "operation": operation,
                   "prompt_version": prompt_version, "new_external_calls": 0}
        if writing_adjustment:
            receipt["writing_scope_revalidation"] = {**writing_proof, "origin_unit_id": origin_unit_id,
                "origin_request_sha256": request_hash, "ignored_unsupported_constraint_sources": [sorted(items) for items in ignored]}
        if source_selection_failure:
            receipt["origin_failure"] = {"version": _HIGH_RISK_FAILURE_PROOF_VERSION,
                "error_code": _HIGH_RISK_SELECTION_INVALID, "unit_status": origin_unit_status,
                "failure_capture_sha256": digest(validation), "original_reserved_upper_usd": str(call["estimated_upper_usd"]),
                "original_known_usage_cost_estimate_usd": str(call["known_usage_cost_estimate_usd"]),
                "grounding_proof": self._prove_old_high_risk_source_failure(state, payload, candidate)}
        return candidate, receipt

    def _reject_paid(self, ctx, evidence, request_hash, reason):
        row, _, reservation, _ = evidence
        if ctx.capture("model-response-rejected", {"schema_version": VERSION, "origin_run_id": row["run_id"],
                "origin_call_id": reservation["call_id"], "origin_call_attempt": reservation["call_attempt"],
                "request_sha256": request_hash, "evidence": reason, "new_external_calls": 0})["status"] != "captured":
            raise ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")

    def revalidate(self, ctx, config, unit_id, operation, prompt_version, payload, validate):
        request_hash = digest(payload)
        found = self.matches.get((ctx.node_key, unit_id, request_hash))
        if found is None:
            paid = self.paid_wires.get((ctx.node_key, request_hash))
            if paid is not None:
                self._reject_paid(ctx, paid, request_hash, "paid_request_unit_changed")
                raise ProviderFailure("MODEL_REUSE_PAID_UNIT_CHANGED")
            if ctx.node_key == "N4" and operation == "writing":
                adjusted = self._writing_revalidation(ctx, config, unit_id, prompt_version, payload, request_hash)
                if adjusted is not None:
                    origin, candidate, receipt = adjusted
                    return self._record_revalidation(ctx, unit_id, operation, prompt_version, request_hash,
                                                     validate, origin, candidate, receipt)
            return None
        if (ctx.node_key, operation) not in _CONTRACTS:
            raise ProviderFailure("MODEL_REUSE_OPERATION_UNSUPPORTED")
        # Prefer the nearest eligible paid success. A paid match with no
        # authentic success cannot silently fall through to another purchase.
        origin = next((item for item in found if _recorded_success(item, ctx.node_key)), None)
        parent_revalidation = None
        try:
            recovering = origin is None and ctx.node_key == "N3" and operation == _HIGH_RISK_EXTRACT
            if recovering and ctx._state.get("fork_from_node") == "N3":
                parent_id = ctx._state.get("parent_run_id")
                if parent_id != ctx._state.get("run_id"):
                    origin = next((item for item in found if _recorded_high_risk_source_failure(
                        item, parent_id, ctx.node_key, operation, unit_id)), None)
                    if origin is None:
                        parent_revalidation = self._parent_failure_revalidation(parent_id, unit_id, request_hash)
                    if parent_revalidation is not None:
                        previous = parent_revalidation["receipt"]
                        origin = _one(item for item in found if _recorded_high_risk_source_failure(
                            item, previous["origin_run_id"], ctx.node_key, operation, unit_id)
                            and _matches(item[2], call_id=previous["origin_call_id"], call_attempt=previous["origin_call_attempt"])
                            and item[3]["unit_input_hash"] == parent_revalidation["input_sha256"])
            if origin is None:
                self._reject_paid(ctx, found[0], request_hash, "paid_response_unavailable")
                raise ProviderFailure("MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE")
            if recovering:
                candidate, receipt = self._authenticate(ctx, origin, config, unit_id, operation, prompt_version,
                                                        payload, request_hash, source_selection_failure=True)
                if parent_revalidation is not None:
                    _require(all(parent_revalidation["receipt"].get(key) == receipt[key] for key in (
                        "origin_failure", "origin_trace", "origin_request_capture_sha256", "origin_unit_attempt_id",
                        "response_sha256")), "parent_revalidation_original_response")
                    receipt["parent_revalidation"] = {key: value for key, value in parent_revalidation.items()
                                                       if key != "receipt"}
            else:
                candidate, receipt = self._authenticate(ctx, origin, config, unit_id, operation, prompt_version, payload, request_hash)
        except _SourceScopeChanged as error:
            self._reject_paid(ctx, origin or found[0], request_hash, "paid_request_source_scope_changed")
            ctx.call_event("candidate.source_scope_changed", {"operation": operation, "input_hash": request_hash,
                                                             "call_id": origin[2]["call_id"], "status": "source_changed"})
            raise ProviderFailure("MODEL_REUSE_PAID_SOURCE_SCOPE_CHANGED") from error
        except _READ_ERRORS as error:
            self._reject_paid(ctx, origin or found[0], request_hash,
                              getattr(error, "evidence", getattr(error, "code", type(error).__name__)))
            raise ProviderFailure("MODEL_REUSE_EVIDENCE_INVALID") from error
        return self._record_revalidation(ctx, unit_id, operation, prompt_version, request_hash,
                                         validate, origin, candidate, receipt, parent_revalidation)

    def _record_revalidation(self, ctx, unit_id, operation, prompt_version, request_hash, validate,
                             origin, candidate, receipt, parent_revalidation=None):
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
                if parent_revalidation is not None and digest(proposal) != parent_revalidation["output_sha256"]:
                    self._reject_paid(ctx, origin, request_hash, "parent_revalidation_output_changed")
                    raise ProviderFailure("MODEL_REUSE_EVIDENCE_INVALID")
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
