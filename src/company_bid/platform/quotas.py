"""Run limits and FIFO PostgreSQL admission for expensive Worker operations."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import os
from time import sleep


CAPACITY_ENV = {
    "active_run": "COMPANY_BID_M3_MAX_ACTIVE_RUNS",
    "model": "COMPANY_BID_M3_MODEL_SLOTS",
    "ocr": "COMPANY_BID_M3_OCR_SLOTS",
    "render": "COMPANY_BID_M3_RENDER_SLOTS",
}
_SLOT_NAMESPACES = {"model": 1724970411, "ocr": 1724970412, "render": 1724970413}


class RunBudgetExceeded(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RunBudget:
    max_model_calls: int = 150
    max_ocr_pages: int = 300
    max_estimated_usd: Decimal = Decimal("2.50")
    max_execution_seconds: int = 3600

    def __post_init__(self):
        if (type(self.max_model_calls) is not int or not 0 <= self.max_model_calls <= 1_000_000 or
                type(self.max_ocr_pages) is not int or not 0 <= self.max_ocr_pages <= 1_000_000 or
                type(self.max_execution_seconds) is not int or not 1 <= self.max_execution_seconds <= 604800 or
                not isinstance(self.max_estimated_usd, Decimal) or not self.max_estimated_usd.is_finite() or
                not 0 <= self.max_estimated_usd <= 1_000_000):
            raise ValueError("Invalid frozen platform run budget.")

    def as_dict(self) -> dict:
        return {"max_model_calls": self.max_model_calls, "max_ocr_pages": self.max_ocr_pages,
                "max_estimated_usd": str(self.max_estimated_usd), "max_execution_seconds": self.max_execution_seconds}

    @classmethod
    def from_dict(cls, value: dict) -> RunBudget:
        try:
            return cls(**{**value, "max_estimated_usd": Decimal(value["max_estimated_usd"])})
        except (InvalidOperation, KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("Invalid frozen platform run budget.") from None

    @classmethod
    def from_environment(cls) -> RunBudget:
        defaults = cls().as_dict()
        keys = {"max_model_calls": "MAX_MODEL_CALLS", "max_ocr_pages": "MAX_OCR_PAGES",
                "max_estimated_usd": "MAX_ESTIMATED_USD", "max_execution_seconds": "MAX_EXECUTION_SECONDS"}
        value = {}
        for key, suffix in keys.items():
            setting = os.environ.get(f"COMPANY_BID_M3_{suffix}", defaults[key])
            value[key] = setting if key == "max_estimated_usd" else int(setting)
        return cls.from_dict(value)


def configure_capacities(connection) -> None:
    """Apply explicitly configured capacity overrides to the shared database."""
    overrides = [(int(os.environ[setting]), kind) for kind, setting in CAPACITY_ENV.items() if setting in os.environ]
    if any(not 1 <= capacity <= 256 for capacity, _ in overrides):
        raise ValueError("Each platform capacity must be between 1 and 256.")
    for capacity, kind in overrides:
        connection.execute("UPDATE platform_quota_limits SET capacity = %s WHERE kind = %s", (capacity, kind))


@dataclass(frozen=True)
class Quota:
    db: object
    claim: object
    guard: object

    def check(self) -> None:
        self.guard.check()

    def before_call(self, kind: str, estimated_upper_usd: Decimal) -> None:
        self.check()
        self.db.check_provider_budget(self.claim, kind, estimated_upper_usd)


class Slot:
    def __init__(self, connection=None, namespace: int = 0, index: int = 0, quota: Quota | None = None):
        self.connection, self.namespace, self.index, self.quota = connection, namespace, index, quota

    def release(self) -> None:
        if self.index:
            self.connection.execute("SELECT pg_advisory_unlock(%s, %s)", (self.namespace, self.index))
            self.connection.commit()
            self.index = 0

    def transport(self, call_id, attempt, fn, *args, simulated=False, **kwargs):
        if self.quota is None:
            return fn(*args, **kwargs)
        self.quota.check()
        self.quota.db.start_provider_transport(self.quota.claim, call_id, attempt, simulated)
        try:
            result = fn(*args, **kwargs)
        except Exception:
            self.quota.db.finish_provider_transport(self.quota.claim, call_id, attempt, "transport_failed")
            raise
        self.quota.db.finish_provider_transport(self.quota.claim, call_id, attempt, "response_received")
        return result

    def timeout(self, timeout_seconds: float) -> float:
        if self.quota is None:
            return timeout_seconds
        self.quota.check()
        remaining = self.quota.db.remaining_execution(self.quota.claim)
        return min(timeout_seconds, remaining) if math.isfinite(remaining) else timeout_seconds


@contextmanager
def _acquire(db, kind: str, *, quota: Quota | None = None, check=None):
    namespace = _SLOT_NAMESPACES[kind]
    claim = quota.claim if quota is not None else None
    connection = db.connect()
    ticket = None
    try:
        # This backend connection owns the advisory lock while the operation is
        # in flight. Lease expiry fences persistence but cannot free its slot
        # while its original Worker is still executing.
        with connection.transaction():
            connection.execute("SELECT capacity FROM platform_quota_limits WHERE kind = %s FOR UPDATE", (kind,))
            ticket = connection.execute("""INSERT INTO work_slot_waiters (kind, run_id, fencing_token, pid, backend_start)
                SELECT %s, %s, %s, pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()
                RETURNING ticket""", (kind, claim.run_id if claim else None, claim.fencing_token if claim else None)).fetchone()["ticket"]
        while True:
            if check is not None:
                check()
            if quota is not None:
                quota.check()
                db.remaining_execution(claim)
            acquired = 0
            with connection.transaction():
                limit = connection.execute("SELECT capacity FROM platform_quota_limits WHERE kind = %s FOR UPDATE",
                                           (kind,)).fetchone()["capacity"]
                # A dead backend cannot hold a session lock or wait for a slot.
                # Match the start time as well as the PID to tolerate PID reuse.
                connection.execute("""DELETE FROM work_slot_waiters w WHERE kind = %s AND (
                    NOT EXISTS (SELECT 1 FROM pg_stat_activity p WHERE p.pid = w.pid AND p.backend_start = w.backend_start)
                    OR (w.run_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM jobs j WHERE j.run_id = w.run_id AND j.fencing_token = w.fencing_token
                        AND j.status = 'running' AND j.cancel_requested_at IS NULL AND j.lease_expires_at > clock_timestamp())))""",
                                   (kind,))
                first = connection.execute("SELECT min(ticket) AS ticket FROM work_slot_waiters WHERE kind = %s", (kind,)).fetchone()
                if first["ticket"] == ticket:
                    held = connection.execute("""SELECT count(*) AS n FROM pg_locks
                        WHERE locktype = 'advisory' AND classid = %s AND objsubid = 2 AND granted
                        AND database = (SELECT oid FROM pg_database WHERE datname = current_database())""",
                                              (namespace,)).fetchone()["n"]
                    if held < limit:
                        for index in range(1, limit + 1):
                            locked = connection.execute("SELECT pg_try_advisory_lock(%s, %s) AS locked",
                                                        (namespace, index)).fetchone()["locked"]
                            if locked:
                                acquired = index
                                break
                if acquired:
                    connection.execute("DELETE FROM work_slot_waiters WHERE ticket = %s", (ticket,))
            if acquired:
                ticket = None
                if check is not None:
                    check()
                if quota is not None:
                    quota.check()
                    db.remaining_execution(claim)
                slot = Slot(connection, namespace, acquired, quota)
                try:
                    yield slot
                finally:
                    slot.release()
                return
            sleep(0.1)
    finally:
        try:
            if ticket is not None and not connection.closed:
                with connection.transaction():
                    connection.execute("DELETE FROM work_slot_waiters WHERE ticket = %s", (ticket,))
        finally:
            connection.close()


def standalone_slot(db, kind: str, *, check=None):
    """Acquire a shared slot for ingestion jobs outside the generation queue."""
    return _acquire(db, kind, check=check)


@contextmanager
def work_slot(kind: str, *, ctx=None, check=None):
    executor = getattr(ctx, "executor", None)
    quota = getattr(getattr(executor, "store", None), "quota", None)
    if quota is None:
        if check is not None:
            check()
        yield Slot()
    else:
        with _acquire(quota.db, kind, quota=quota, check=check) as slot:
            yield slot
