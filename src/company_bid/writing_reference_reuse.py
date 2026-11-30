"""Authenticate equivalent project-constraint checkpoints after an N2/N3 rerun."""

from .provider import ProviderFailure
from .storage import StorageError, digest


_REFS = "project_constraint_artifact_refs"
_PLAN_SHA = "project_constraint_plan_sha256"
_PRODUCER_FIELDS = {"run_id", "node_attempt_id", "producer_version"}


def _require(condition, case):
    if not condition:
        raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_" + case)


def _node(state, key):
    matches = [node for node in state["nodes"] if node["key"] == key]
    _require(len(matches) == 1 and matches[0]["status"] == "succeeded", "PREFIX_UNVERIFIED")
    return matches[0]


def _references(state):
    n3 = _node(state, "N3")
    unit = n3["units"]["plan-assemble"]
    _require(unit["status"] == "succeeded" and unit["unit_id"] == "plan-assemble"
             and unit["version"] == n3["version"], "PREFIX_UNVERIFIED")
    return {"N1": _node(state, "N1")["output_ref"], "N2": _node(state, "N2")["output_ref"],
            "N3_plan_input": unit["input_ref"], "N3_plan_output": unit["output_ref"]}


def _producer(store, state, key, *, unit_id=None):
    node = _node(state, key)
    seen = set()
    relevant = ("status", "version", "input_hash", "output_hash", "output_ref")
    while parent_id := node.get("reused_from_run_id"):
        _require(parent_id == state.get("parent_run_id") and parent_id not in seen
                 and not node["attempts"] and node.get("reused_from_artifact_id") == node["output_ref"]["artifact_id"],
                 "PREFIX_LINEAGE_UNVERIFIED")
        seen.add(parent_id)
        state = store.read_state(parent_id)
        prior = _node(state, key)
        _require(all(node[name] == prior[name] for name in relevant)
                 and (unit_id is None or node["units"][unit_id] == prior["units"][unit_id]), "PREFIX_LINEAGE_UNVERIFIED")
        node = prior
    return state["run_id"], node


def _belongs_to(reference, run_id):
    path = reference["path"]
    return (path.startswith(f"runs/{run_id}/artifacts/{reference['artifact_id']}-")
            and path.count("/") == 3 and "\\" not in path)


def _checkpoint(store, record, run_id, node_key, *, unit_id=None, node_attempt_id=None):
    ref = record["output_ref"]
    _require(_belongs_to(ref, run_id) and record["status"] == "succeeded" and record["attempts"], "PREFIX_UNVERIFIED")
    attempt = record["attempts"][-1]
    expected_attempt = node_attempt_id if unit_id is not None else attempt["attempt_id"]
    envelope = store.read_json(ref)
    _require(attempt["status"] == "succeeded" and attempt["input_hash"] == record["input_hash"]
             and attempt["output_hash"] == record["output_hash"]
             and (unit_id is None or attempt["node_attempt_id"] == expected_attempt)
             and envelope["schema_version"] == "m1.checkpoint.v1" and envelope["run_id"] == run_id
             and envelope["node_key"] == node_key and envelope["unit_id"] == unit_id
             and envelope["producer_version"] == record["version"] and envelope["node_attempt_id"] == expected_attempt
             and envelope["input_hash"] == record["input_hash"]
             and envelope["output_hash"] == record["output_hash"] == digest(envelope["data"]), "PREFIX_CHECKPOINT_INVALID")
    return envelope


def _fingerprint(envelope):
    return digest({key: value for key, value in envelope.items() if key not in _PRODUCER_FIELDS})


def _verify_prefix(store, state):
    n1_run, n1_node = _producer(store, state, "N1")
    n2_run, n2_node = _producer(store, state, "N2")
    n3_run, n3_node = _producer(store, state, "N3", unit_id="plan-assemble")
    unit = n3_node["units"]["plan-assemble"]
    n1 = _checkpoint(store, n1_node, n1_run, "N1")
    n2 = _checkpoint(store, n2_node, n2_run, "N2")
    n3 = _checkpoint(store, n3_node, n3_run, "N3")
    unit_attempt = unit["attempts"][-1]
    _require(any(attempt["attempt_id"] == unit_attempt["node_attempt_id"]
                 and attempt["status"] in {"succeeded", "failed"}
                 and attempt["trace_id"] == unit_attempt["trace_id"] for attempt in n3_node["attempts"]),
             "PREFIX_LINEAGE_UNVERIFIED")
    plan = _checkpoint(store, unit, n3_run, "N3", unit_id="plan-assemble",
                       node_attempt_id=unit_attempt["node_attempt_id"])
    _require(_belongs_to(unit["input_ref"], n3_run), "PREFIX_REFERENCE_UNVERIFIED")
    plan_input = store.read_json(unit["input_ref"])
    p1, p2, p3 = n1["data"], n2["data"], n3["data"]
    _require(digest(plan_input) == unit["input_hash"] and n2["input_hash"] == n1["output_hash"]
             and n3["input_hash"] == n2["output_hash"] and digest(plan_input["manifest"]) == digest(p1["manifest"])
             and digest(plan_input["extracted"]) == digest(p2["extracted"])
             and plan_input["parsed_hash"] == plan["data"]["report"]["parsed_hash"] == digest(p1["parsed"])
             and digest(plan["data"]["prepared"]) == digest(p3["prepared"]), "PREFIX_UPSTREAM_BINDING_CHANGED")
    plan_sha = digest(plan["data"]["report"]["project_constraints"])
    return {
        "prefix_sha256": {"N1": _fingerprint(n1), "N2": _fingerprint(n2), "N3": _fingerprint(n3),
                          "N3_plan_input": digest(plan_input), "N3_plan_output": _fingerprint(plan)},
        "project_constraint_plan_sha256": plan_sha,
        "producer_run_ids": {"N1": n1_run, "N2": n2_run, "N3_plan_input": n3_run, "N3_plan_output": n3_run},
    }


class WritingReferenceProofs:
    """One prefix proof per immutable artifact set in this replay instance."""

    def __init__(self):
        self._prefixes = {}

    def _side(self, store, state, references):
        _require(digest(references) == digest(_references(state)), "PREFIX_REFERENCE_UNVERIFIED")
        key = state["run_id"], digest(references)
        if key not in self._prefixes:
            try:
                self._prefixes[key] = _verify_prefix(store, state)
            except (StorageError, OSError, KeyError, TypeError, ValueError) as error:
                raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_PREFIX_EVIDENCE_UNAVAILABLE") from error
        return self._prefixes[key]

    def prove(self, ctx, origin, origin_unit, current_unit):
        store = ctx.executor.store
        _require(ctx._state["initial_input_hash"] == origin.state["initial_input_hash"], "PREFIX_LINEAGE_UNVERIFIED")
        try:
            before, after = [store.read_json(unit["input_ref"]) for unit in (origin_unit, current_unit)]
        except (StorageError, OSError, KeyError, TypeError, ValueError) as error:
            raise ProviderFailure("LOCAL_MODEL_REUSE_WRITING_UNIT_INPUT_UNVERIFIED") from error
        _require(isinstance(before, dict) and isinstance(after, dict)
                 and digest(before) == origin_unit["input_hash"] and digest(after) == current_unit["input_hash"],
                 "UNIT_INPUT_UNVERIFIED")
        _require(all(isinstance(value.get(_REFS), dict) and set(value[_REFS]) ==
                     {"N1", "N2", "N3_plan_input", "N3_plan_output"} for value in (before, after)),
                 "PREFIX_REFERENCE_UNVERIFIED")
        _require(digest({key: value for key, value in before.items() if key != _REFS})
                 == digest({key: value for key, value in after.items() if key != _REFS}), "INPUT_CHANGED")
        old_refs, new_refs = before[_REFS], after[_REFS]
        _require(digest(old_refs["N1"]) == digest(new_refs["N1"]), "N1_REFERENCE_CHANGED")
        old = self._side(store, origin.state, old_refs)
        new = self._side(store, ctx._state, new_refs)
        _require(old["prefix_sha256"] == new["prefix_sha256"]
                 and old["project_constraint_plan_sha256"] == new["project_constraint_plan_sha256"] == after[_PLAN_SHA],
                 "PREFIX_DATA_CHANGED")
        return {
            "rule": "verified_project_constraint_reference_rebinding_v1",
            "current_unit_input_sha256": current_unit["input_hash"],
            "project_constraint_plan_sha256": new["project_constraint_plan_sha256"],
            "verified_prefix_sha256": new["prefix_sha256"],
            "artifacts": {key: {
                label: {"artifact_id": refs[key]["artifact_id"], "sha256": refs[key]["sha256"],
                        "producer_run_id": proof["producer_run_ids"][key]}
                for label, refs, proof in (("origin", old_refs, old), ("current", new_refs, new))
            } for key in old_refs},
        }
