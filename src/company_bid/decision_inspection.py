"""Read controlled decision batches, including the original producer of a reused node."""
from __future__ import annotations

import json
from collections import Counter

from .decision_trace import CAPTURE, SCHEMA
from .storage import StorageError


def _contains(value, key):
    if isinstance(value, dict):
        return key in value or any(_contains(entry, key) for entry in value.values())
    if isinstance(value, list):
        return any(_contains(entry, key) for entry in value)
    return value == key


def _receipt_index(directory):
    """Stream only the decision events/spans. Shared platform API streams are outside this run."""
    paths = [directory]
    if (directory / "attempts").is_dir():
        paths.extend(path for path in (directory / "attempts").iterdir() if path.is_dir())
    receipts = {}
    for path in paths:
        for name in ("events", "spans"):
            stream = path / (name + ".jsonl")
            if not stream.is_file():
                continue
            with stream.open("rb") as handle:
                for line in handle:
                    if b'"decision.' not in line:
                        continue
                    row = json.loads(line)
                    kind = row.get("event", row.get("name"))
                    if kind not in {"decision.started", "decision.batch_stored", "decision.persist_batch", "decision.disabled"}:
                        continue
                    meta = row.get("attributes", row)
                    attempt = meta.get("node_attempt_id")
                    index = receipts.setdefault(attempt, {"started": 0, "disabled": 0, "events": [], "spans": []})
                    if kind in {"decision.started", "decision.disabled"}:
                        index[kind.split(".")[1]] += 1
                    else:
                        index[name].append((meta.get("artifact_id"), meta.get("sha256"), meta.get("count"),
                                            meta.get("status"), row.get("trace_id"), row.get("span_id")))
    return receipts


def inspect_decisions(store, run_id, *, subject=None, rule=None):
    state = store.read_state(run_id)
    states = {run_id: state}
    receipts = {}
    report = {"run_id": run_id, "status": state["status"], "schema": SCHEMA, "nodes": [], "rows": []}
    for node in state["nodes"]:
        if node["key"] not in {"N2", "N3", "N4", "N5", "N6"}:
            continue
        owner = state
        seen = {run_id}
        while parent := node.get("reused_from_run_id"):
            if parent in seen or parent != owner.get("parent_run_id"):
                raise StorageError("Invalid decision provenance.")
            seen.add(parent)
            if parent not in states:
                states[parent] = store.read_state(parent)
            owner = states[parent]
            producer = next((item for item in owner["nodes"] if item["key"] == node["key"]), {})
            if not node.get("output_ref") or any(node.get(k) != producer.get(k)
                    for k in ("version", "input_hash", "output_ref", "output_hash")):
                raise StorageError("Decision provenance differs from the consumed checkpoint.")
            node = producer
        producer_id = owner["run_id"]
        if producer_id not in receipts:
            receipts[producer_id] = _receipt_index(store.run_dir(producer_id))
        summary = {"node": node["key"], "producer": producer_id, "reused": producer_id != run_id,
                   "node_status": node["status"], "attempts": []}
        report["nodes"].append(summary)
        for attempt in node["attempts"]:
            observed, batches, matched = 0, 0, 0
            status = "no_decision_record" if owner.get("capture_policy") else "disabled_by_policy"
            counts = Counter()
            expected = []
            for capture in attempt.get("captures", []):
                if capture["name"] != CAPTURE:
                    continue
                if capture["status"] not in {"captured", "partial"}:
                    status = capture["status"]
                    continue
                packet = store.read_json(capture["ref"])
                batches += 1
                if (packet["schema"] != SCHEMA or packet["run_id"] != producer_id or
                        packet["node_key"] != node["key"] or packet["node_version"] != node["version"] or
                        packet["node_attempt_id"] != attempt["attempt_id"] or packet["trace_id"] != attempt["trace_id"] or
                        packet["node_input_hash"] != attempt["input_hash"] or packet["batch"] != batches or
                        status in {"handler_returned", "handler_failed"}):
                    raise StorageError("Decision batch identity or ordering is invalid.")
                status = packet["status"]
                expected.append((capture["ref"]["artifact_id"], capture["ref"]["sha256"], len(packet["rows"]),
                                 status, attempt["trace_id"]))
                if status not in {"open", "handler_returned", "handler_failed"}:
                    raise StorageError("Decision batch status is invalid.")
                for row in packet["rows"]:
                    observed += 1
                    if row["sequence"] != observed:
                        raise StorageError("Decision sequence is incomplete.")
                    counts[row["rule"]] += 1
                    if (subject or rule) and (not subject or _contains(row, subject)) and (not rule or row["rule"] == rule):
                        report["rows"].append({**row, "producer": producer_id, "node": node["key"],
                            "attempt": attempt["attempt_id"], "trace_id": attempt["trace_id"],
                            "batch_artifact_id": capture["ref"]["artifact_id"]})
                        matched += 1
                if packet["observed_through"] != observed or (
                        status != "open" and packet["counts_by_rule"] != dict(counts)):
                    raise StorageError("Decision batch counts are inconsistent.")
            receipt = receipts[producer_id].get(attempt["attempt_id"], {})
            events, spans = receipt.get("events", []), receipt.get("spans", [])
            paired = (Counter(events) == Counter(spans) and
                      Counter(row[:-1] for row in events) == Counter(expected))
            summary["attempts"].append({"id": attempt["attempt_id"], "execution": attempt["status"],
                "recording": status, "batches": batches, "count": observed, "matched": matched, "rules": dict(counts),
                "start_events": receipt.get("started", 0), "disabled_events": receipt.get("disabled", 0),
                "batch_events": len(events), "batch_spans": len(spans),
                "batch_receipts": ("mismatch" if not paired else "verified" if expected else "none")})
    return report
