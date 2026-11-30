"""Attempt-scoped business decisions. Only references escape the controlled store."""
from __future__ import annotations

import json
from collections import Counter
from contextvars import ContextVar
from threading import RLock

from opentelemetry.trace import get_current_span

from .runtime import CaptureFailedError
from .storage import json_bytes


SCHEMA = "business.decisions.v1"
CAPTURE = "business-decisions"
_active = ContextVar("business_decision_recorder", default=None)
_ROWS_PER_BATCH = 256
_BYTES_PER_BATCH = 512 * 1024


def decisions_active() -> bool:
    return _active.get() is not None


def record_decision(stage: str, rule: str, subject: str, outcome: str, reason: str, **details) -> None:
    recorder = _active.get()
    if recorder is None:
        return
    # Copy the actual decision now. Some callers later normalize the same lists
    # for export. A reference retained until flush could give the wrong reason.
    span = get_current_span()
    origin = span.get_span_context()
    row = {"stage": stage, "rule": rule, "subject": subject, "outcome": outcome,
           "reason": reason, "details": details}
    if origin.is_valid:
        row["span_id"] = format(origin.span_id, "016x")
    metadata = getattr(span, "attributes", None) or {}
    for key in ("unit_id", "unit_attempt_id", "call_id"):
        if key in metadata:
            row[key] = metadata[key]
    recorder.append(row)


class _DecisionRecorder:
    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = RLock()
        self.rows = []
        self.bytes = 0
        self.total = 0
        self.batch = 0
        self.failed = False
        self.counts = Counter()

    def append(self, row):
        payload = json_bytes(row)
        with self.lock:
            if self.failed:
                raise CaptureFailedError("Business decision recording failed.")
            if self.rows and self.bytes + len(payload) > _BYTES_PER_BATCH:
                self.flush("open")
            self.total += 1
            self.counts[row["rule"]] += 1
            self.rows.append({"sequence": self.total, **json.loads(payload)})
            self.bytes += len(payload)
            if len(self.rows) >= _ROWS_PER_BATCH or self.bytes >= _BYTES_PER_BATCH:
                self.flush("open")

    def flush(self, status):
        with self.lock:
            if self.failed:
                raise CaptureFailedError("Business decision recording failed.")
            self.batch += 1
            ctx = self.ctx
            packet = {"schema": SCHEMA, "run_id": ctx.run_id, "node_key": ctx.node_key,
                      "node_attempt_id": ctx.attempt_id, "trace_id": ctx.trace_id,
                      "node_version": ctx._record["version"], "node_input_hash": ctx._attempt["input_hash"],
                      "batch": self.batch, "status": status, "observed_through": self.total, "rows": self.rows}
            if status != "open":
                packet["counts_by_rule"] = dict(self.counts)
            # 'open' batches stay immutable if the process is killed. Only the
            # final receipt attests that the handler returned or raised.
            with ctx._observer.span("decision.persist_batch", ctx._metadata(count=len(self.rows), status=status)) as span:
                try:
                    saved = ctx.capture(CAPTURE, packet, partial=status == "handler_failed")
                    if saved["status"] not in {"captured", "partial"}:
                        raise CaptureFailedError("Business decision capture did not persist.")
                    ref = saved["ref"]
                    span.set_attribute("artifact_id", ref["artifact_id"])
                    span.set_attribute("sha256", ref["sha256"])
                    ctx.call_event("decision.batch_stored", {"artifact_id": ref["artifact_id"], "sha256": ref["sha256"],
                                   "count": len(self.rows), "status": status})
                except BaseException:
                    self.failed = True
                    raise
            self.rows = []
            self.bytes = 0


def observed_handler(handler):
    def observed(ctx, value):
        if not hasattr(ctx, "_observer"):  # Direct use outside an Executor has no storage or trace.
            return handler(ctx, value)
        if not ctx._state["capture_policy"]:
            ctx.call_event("decision.disabled", {"capture_status": "disabled_by_policy"})
            return handler(ctx, value)
        recorder = _DecisionRecorder(ctx)
        token = _active.set(recorder)
        try:
            ctx.call_event("decision.started", {"schema_version": SCHEMA})
            try:
                output = handler(ctx, value)
            except Exception:
                if not recorder.failed:
                    recorder.flush("handler_failed")
                raise
            recorder.flush("handler_returned")
            return output
        finally:
            _active.reset(token)
    return observed
