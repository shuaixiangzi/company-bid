"""Independent Worker for PostgreSQL-fenced Executor runs and ingestion."""

from __future__ import annotations

import json
import os
import sys
import time
from argparse import ArgumentParser
from contextlib import contextmanager, nullcontext
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import psycopg
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, use_span

from ..observability import ObservabilityWriteError, utc_now
from ..runtime import _safe_error
from .db import CancelRequested, Claim, Database, LeaseLost
from .engine import Engine
from .quotas import Quota
from .store import AttemptStopped, FencedStore, LeaseGuard


def _process_event(event: str, code: str) -> None:
    print(json.dumps({"time": utc_now(), "event": event, "error_code": code}), file=sys.stderr, flush=True)


def _enqueue_trace(claim: Claim):
    if not claim.trace_id or not claim.span_id:
        return nullcontext()
    context = SpanContext(int(claim.trace_id, 16), int(claim.span_id, 16), is_remote=True,
                          trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return use_span(NonRecordingSpan(context), end_on_exit=False)


class Worker:
    def __init__(self, db: Database, engine: Engine, worker_id: str, *,
                 lease_seconds: float = 30, heartbeat_seconds: float | None = None,
                 role: str = "all", outbox_interval_seconds: float = 30.0,
                 outbox_batch_size: int = 25):
        interval = lease_seconds / 3 if heartbeat_seconds is None else heartbeat_seconds
        if not 0 < interval < lease_seconds:
            raise ValueError("The heartbeat interval must be shorter than the positive lease duration.")
        if role not in {"all", "generation", "ingest"}:
            raise ValueError("Worker role must be one of: all, generation, ingest.")
        self.db, self.engine, self.worker_id, self.role = db, engine, worker_id, role
        self.lease_seconds, self.heartbeat_seconds = lease_seconds, interval
        self.outbox_interval_seconds = max(0.0, float(outbox_interval_seconds))
        self.outbox_batch_size = max(1, int(outbox_batch_size))
        self._last_outbox_check: float = 0.0
        self._outbox_library = None

    @contextmanager
    def _heartbeat(self, claim: Claim, guard: LeaseGuard):
        done = Event()

        def renew():
            while not done.wait(self.heartbeat_seconds):
                try:
                    self.db.heartbeat(claim, self.lease_seconds)
                except Exception as exc:
                    guard.stop(exc)
                    return

        heart = Thread(target=renew, name="company-bid-lease-heartbeat", daemon=True)
        heart.start()
        try:
            yield
        finally:
            done.set()
            heart.join(timeout=self.heartbeat_seconds)

    @staticmethod
    def _event(store: FencedStore, name: str, metadata: dict | None = None) -> None:
        try:
            store.event(name, metadata)
        except ObservabilityWriteError:
            _process_event("worker.event_write_failed", "OBSERVABILITY_WRITE_FAILED")

    def _aborted(self, store: FencedStore, exc: BaseException | None) -> None:
        if isinstance(exc, CancelRequested):
            try:
                self.db.relinquish_cancelled(store.claim)
            except LeaseLost:
                self._event(store, "job.lease_lost", {"error_code": "LEASE_LOST"})
            except psycopg.Error:
                self._event(store, "job.persistence_uncertain", {"error_code": "DATABASE_UNAVAILABLE"})
            else:
                self._event(store, "job.cancelled", {"status": "cancelled"})
        elif isinstance(exc, LeaseLost):
            self._event(store, "job.lease_lost", {"error_code": "LEASE_LOST"})
        elif isinstance(exc, psycopg.Error) or exc is None:
            self._event(store, "job.persistence_uncertain", {"error_code": "DATABASE_UNAVAILABLE"})
        else:
            self._fail(store, _safe_error(exc)["error_code"])

    def _fail(self, store: FencedStore, code: str) -> None:
        try:
            self.db.fail(store.claim, code)
        except (CancelRequested, LeaseLost, psycopg.Error) as exc:
            self._aborted(store, exc)
        else:
            self._event(store, "job.failed", {"error_code": code, "status": "failed"})

    def _terminal_events(self, store: FencedStore, state: dict) -> None:
        status = store.terminal_status
        if status == "failed":
            self._event(store, "job.failed", {"error_code": state["error_code"], "status": "failed"})
            return
        node = state["nodes"][state["cursor"] - 1]
        attempt = node["attempts"][-1] if node["attempts"] else node.get("reused_trace", {})
        metadata = {"node_key": node["key"], "node_version": node["version"],
                    "node_attempt_id": attempt.get("attempt_id"), "job_attempt_id": attempt.get("job_attempt_id"),
                    "trace_id": attempt.get("trace_id"), "span_id": attempt.get("span_id"),
                    "input_hash": node["input_hash"], "output_hash": node["output_hash"],
                    "artifact_id": node["output_ref"]["artifact_id"], "duration_ms": attempt.get("duration_ms"),
                    "status": status}
        self._event(store, "node.checkpointed", metadata)
        self._event(store, "artifact.published" if status == "succeeded" else "node.paused", metadata)

    def run_once(self) -> bool:
        if self.role == "ingest":
            from .library_m3 import Library

            return Library(self.db, self.engine.store.root).process_ingest_once(
                self.worker_id, lease_seconds=self.lease_seconds, ocr_options=self.engine.ocr_options(),
                bind_transports=self.engine.bind_transports)
        claim = self.db.claim(self.worker_id, self.lease_seconds)
        if claim is None:
            if self.role == "generation":
                return False
            from .library_m3 import Library

            return Library(self.db, self.engine.store.root).process_ingest_once(
                self.worker_id, lease_seconds=self.lease_seconds, ocr_options=self.engine.ocr_options(),
                bind_transports=self.engine.bind_transports)

        guard = LeaseGuard()
        with self._heartbeat(claim, guard), _enqueue_trace(claim):
            try:
                self.db.remaining_execution(claim)
                executor, store = self.engine.for_claim(claim, guard)
            except Exception as exc:
                self._failed_setup(claim, exc)
                return True
            store.quota = Quota(self.db, claim, guard)
            self._event(store, "worker.claimed", {"status": "running", "trace_id": claim.trace_id, "span_id": claim.span_id})
            try:
                state = self.engine.execute_claim(executor, store)
            except AttemptStopped as exc:
                self._aborted(store, exc.__cause__)
            except (CancelRequested, LeaseLost, psycopg.Error) as exc:
                self._aborted(store, exc)
            except Exception as exc:
                if store.terminal_status is None:
                    if guard.stopped.is_set():
                        self._aborted(store, guard.reason)
                    else:
                        self._fail(store, _safe_error(exc)["error_code"])
                elif store.terminal_status == "failed":
                    self._event(store, "job.failed", {**_safe_error(exc), "status": "failed"})
                else:
                    self._event(store, "worker.executor_stopped", _safe_error(exc))
            else:
                if store.terminal_status is None:
                    self._fail(store, "EXECUTOR_INCOMPLETE")
                else:
                    self._terminal_events(store, state)
        return True

    def _failed_setup(self, claim: Claim, exc: Exception) -> None:
        try:
            if isinstance(exc, psycopg.Error):
                raise exc
            if isinstance(exc, CancelRequested):
                self.db.relinquish_cancelled(claim)
            else:
                self.db.fail(claim, _safe_error(exc)["error_code"])
        except CancelRequested:
            try:
                self.db.relinquish_cancelled(claim)
            except (LeaseLost, psycopg.Error):
                _process_event("worker.setup_resolution_uncertain", "WORKER_OWNERSHIP_UNAVAILABLE")
        except LeaseLost:
            _process_event("worker.setup_lease_lost", "LEASE_LOST")
        except psycopg.Error:
            _process_event("worker.setup_persistence_uncertain", "DATABASE_UNAVAILABLE")

    def drain_archive_outbox_once(self, *, force: bool = False, limit: int | None = None) -> dict[str, int] | None:
        """Best-effort throttled drain of deferred/pending archive_index_outbox rows when idle."""
        if self.role == "generation":
            return None
        if not force and self.outbox_interval_seconds <= 0:
            return None
        now = time.monotonic()
        if not force and self._last_outbox_check and (now - self._last_outbox_check) < self.outbox_interval_seconds:
            return None
        self._last_outbox_check = now
        try:
            from .archive_entities import drain_archive_index_outbox
            from .library_m3 import Library

            if self._outbox_library is None:
                self._outbox_library = Library(self.db, self.engine.store.root)
            batch = self.outbox_batch_size if limit is None else max(1, int(limit))
            with self.db._transaction() as conn:
                return drain_archive_index_outbox(
                    conn, library=self._outbox_library, limit=batch, retry_deferred=True
                )
        except psycopg.Error:
            _process_event("worker.outbox_drain_failed", "DATABASE_UNAVAILABLE")
            return None
        except Exception as exc:
            _process_event("worker.outbox_drain_failed", _safe_error(exc)["error_code"])
            return None

    def run_forever(self, *, idle_seconds: float = 0.5, stop_event=None) -> None:
        idle = stop_event if stop_event is not None else Event()
        while not idle.is_set():
            try:
                if self.run_once():
                    continue
                self.drain_archive_outbox_once()
            except psycopg.Error:
                _process_event("worker.poll_failed", "DATABASE_UNAVAILABLE")
            idle.wait(idle_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description="Run the company-bid Worker.")
    parser.add_argument("--once", action="store_true", help="Process one available job and exit.")
    parser.add_argument("--id", default=uuid4().hex)
    parser.add_argument("--role", choices=["all", "generation", "ingest"], default="all",
                        help="Queue scope for this Worker process.")
    args = parser.parse_args(argv)
    dsn = os.environ.get("COMPANY_BID_M2_DSN")
    root = os.environ.get("COMPANY_BID_M2_ROOT")
    if not dsn or not root:
        parser.error("Set COMPANY_BID_M2_DSN and COMPANY_BID_M2_ROOT before starting the Worker.")
    try:
        platform_limit = os.environ.get("COMPANY_BID_M3_MAX_PLATFORM_ESTIMATED_USD")
        run_limit = os.environ.get("COMPANY_BID_M3_MAX_ESTIMATED_USD")
        db = Database(dsn, provider_ceiling=Decimal(platform_limit) if platform_limit is not None else None,
                      run_transport_ceiling=Decimal(run_limit) if run_limit is not None else None)
        worker = Worker(db, Engine.from_environment(db, Path(root)), args.id, role=args.role)
        if args.once:
            worker.run_once()
        else:
            worker.run_forever()
    except (InvalidOperation, ValueError, OSError, psycopg.Error):
        _process_event("worker.start_failed", "WORKER_START_FAILED")
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
