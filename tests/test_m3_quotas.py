"""Cross-worker admission and frozen run cutoff against real PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from multiprocessing import get_context
import os
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest

from company_bid.storage import digest


@pytest.fixture
def database():
    dsn = os.environ.get("COMPANY_BID_M3_TEST_DSN") or os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M3_TEST_DSN to an isolated PostgreSQL test cluster.")

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from company_bid.platform.db import Database

    assert Database(dsn).database_name.startswith(("company_bid_m2_test", "company_bid_m3_test"))
    name = "company_bid_m3_quota_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        db = Database(make_conninfo(dsn, dbname=name))
        db.migrate()
        actor = db.create_user("quota-user", "not-a-login-fixture")
        project = db.create_project(actor["user_id"], "Quota fixtures")
        yield db, actor["user_id"], project["project_id"]
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def _stage(database, engine):
    db, actor, project = database
    nonce = uuid4().hex
    staged = engine.stage_new({"nonce": nonce}, fixture=True)
    return db.create_run(actor, project, nonce, digest(nonce), state_ref=staged.state_ref, state=staged.state)


def _view(database, run_id):
    db, actor, project = database
    return db.get_run(actor, project, run_id)


def _wait_for_reason(database, run_id, expected, *, timeout=5):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        row = _view(database, run_id)
        if row["wait_reason"] == expected:
            return
        last = (row["status"], row["cursor"], row["error_code"])
        sleep(0.1)
    raise AssertionError(f"Run did not show {expected}, last state was {last}.")


def test_active_run_cap_serializes_concurrent_claimers(database, tmp_path):
    from company_bid.platform.engine import Engine

    db, _, _ = database
    engine = Engine(db, tmp_path)
    for _ in range(4):
        _stage(database, engine)
    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(lambda index: db.claim(f"worker-{index}", 30), range(4)))
    assert sum(claim is not None for claim in claims) == 3
    queued = next(run for run in db.list_runs(*database[1:]) if run["status"] == "queued")
    assert queued["wait_reason"] == "queued_active_run_slot"
    db.fail(next(claim for claim in claims if claim is not None), "TEST_RELEASED")
    assert db.claim("next-worker", 30).run_id == queued["run_id"]


def test_default_quota_capacities_after_migration(database):
    db, _, _ = database
    with db._transaction() as conn:
        rows = {row["kind"]: row["capacity"]
                for row in conn.execute("SELECT kind, capacity FROM platform_quota_limits")}
    assert rows == {"active_run": 3, "model": 12, "ocr": 4, "render": 1}


@pytest.mark.parametrize(("kind", "capacity"), [("model", 2), ("ocr", 1), ("render", 1)])
def test_slot_waiting_and_release(database, tmp_path, kind, capacity):
    from company_bid.platform.engine import Engine
    from company_bid.platform.quotas import Quota, work_slot
    from company_bid.platform.store import LeaseGuard

    db, _, _ = database
    with db._transaction() as conn:
        conn.execute("UPDATE platform_quota_limits SET capacity = %s WHERE kind = %s", (capacity, kind))
    engine = Engine(db, tmp_path)
    claims = []
    for i in range(capacity + 1):
        _stage(database, engine)
        claims.append(db.claim(f"worker-{i}", 20))

    entered = [Event() for _ in claims]
    release = [Event() for _ in claims]

    def operate(i):
        quota = Quota(db, claims[i], LeaseGuard())
        ctx = SimpleNamespace(executor=SimpleNamespace(store=SimpleNamespace(quota=quota)))
        with work_slot(kind, ctx=ctx):
            entered[i].set()
            assert release[i].wait(timeout=8)

    with ThreadPoolExecutor(len(claims)) as pool:
        futures = []
        try:
            for i in range(capacity):
                futures.append(pool.submit(operate, i))
                assert entered[i].wait(timeout=5)
            futures.append(pool.submit(operate, capacity))
            _wait_for_reason(database, claims[-1].run_id, f"waiting_{kind}_slot")
            assert not entered[-1].is_set()
            release[0].set()
            assert entered[-1].wait(timeout=5)
            assert _view(database, claims[-1].run_id)["wait_reason"] is None
        finally:
            for event in release:
                event.set()
        for future in futures:
            future.result(timeout=5)


def _render_process(name, root, entered, release):
    from psycopg.conninfo import make_conninfo

    from company_bid.platform.db import Database
    from company_bid.platform.engine import Engine, simulation_nodes
    from company_bid.platform.quotas import work_slot
    from company_bid.platform.worker import Worker

    dsn = os.environ.get("COMPANY_BID_M3_TEST_DSN") or os.environ["COMPANY_BID_M2_TEST_DSN"]
    db = Database(make_conninfo(dsn, dbname=name))
    nodes = simulation_nodes()
    original = nodes[-1]

    def render(ctx, data):
        with work_slot("render", ctx=ctx):
            entered.set()
            assert release.wait(timeout=45)
            return original.handler(ctx, data)

    nodes[-1] = replace(original, handler=render)
    assert Worker(db, Engine(db, root, nodes=nodes), uuid4().hex).run_once()


def test_two_worker_processes_share_one_render_slot(database, tmp_path):
    from company_bid.platform.engine import Engine

    db, _, _ = database
    engine = Engine(db, tmp_path)
    first, second = (_stage(database, engine) for _ in range(2))
    process_context = get_context("spawn")
    entered = [process_context.Event() for _ in range(2)]
    release = [process_context.Event() for _ in range(2)]
    workers = [process_context.Process(target=_render_process,
                                       args=(db.database_name, tmp_path, entered[i], release[i])) for i in range(2)]
    try:
        workers[0].start()
        assert entered[0].wait(timeout=30)
        workers[1].start()
        _wait_for_reason(database, second["run_id"], "waiting_render_slot", timeout=30)
        assert not entered[1].is_set()
        release[0].set()
        assert entered[1].wait(timeout=10)
        release[1].set()
    finally:
        for event in release:
            event.set()
        for worker in workers:
            if worker.pid is not None:
                worker.join(timeout=10)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
    assert all(worker.exitcode == 0 for worker in workers)
    assert all(_view(database, run["run_id"])["status"] == "succeeded" for run in (first, second))


def test_expiry_keeps_in_flight_ocr_slot_and_cancellation_removes_waiter(database, tmp_path):
    from company_bid.platform.db import CancelRequested
    from company_bid.platform.engine import Engine
    from company_bid.platform.quotas import Quota, work_slot
    from company_bid.platform.store import LeaseGuard

    db, actor, project = database
    with db._transaction() as conn:
        conn.execute("UPDATE platform_quota_limits SET capacity = 1 WHERE kind = 'ocr'")
    engine = Engine(db, tmp_path)
    _stage(database, engine)
    first = db.claim("original", 1.2)
    _stage(database, engine)
    second = db.claim("queued", 25)
    entered = Event()

    def ctx(claim):
        return SimpleNamespace(executor=SimpleNamespace(store=SimpleNamespace(quota=Quota(db, claim, LeaseGuard()))))

    def wait():
        with work_slot("ocr", ctx=ctx(second)):
            entered.set()

    with ThreadPoolExecutor(1) as pool, work_slot("ocr", ctx=ctx(first)):
        next_call = pool.submit(wait)
        _wait_for_reason(database, second.run_id, "waiting_ocr_slot")
        sleep(1.3)
        assert not entered.is_set()
        row = _view(database, second.run_id)
        db.cancel(actor, project, second.run_id, "cancel", digest("cancel"), expected_revision=row["revision"])
        with pytest.raises(CancelRequested):
            next_call.result(timeout=5)
    assert _view(database, second.run_id)["wait_reason"] is None
    db.relinquish_cancelled(second)
    assert db.claim("replacement", 10).fencing_token == first.fencing_token + 1


@pytest.mark.parametrize(("kind", "changes", "error"), [
    ("model", {"max_model_calls": 1}, "RUN_BUDGET_MODEL_CALLS"),
    ("ocr", {"max_ocr_pages": 1}, "RUN_BUDGET_OCR_PAGES"),
    ("model", {"max_estimated_usd": Decimal("0.011")}, "RUN_BUDGET_ESTIMATED_USD"),
])
def test_frozen_budget_stops_before_second_transport(database, tmp_path, kind, changes, error):
    from company_bid.platform.db import Conflict
    from company_bid.platform.engine import Engine, M2_CONFIG, simulation_nodes
    from company_bid.platform.quotas import RunBudget, work_slot
    from company_bid.platform.worker import Worker

    db, actor, project = database
    transports = []

    def read(ctx, data):
        for call_id in ("first-attempt", "denied-attempt"):
            with work_slot(kind, ctx=ctx) as slot:
                ctx.reserve_call(call_id, 1, "0.01", 10, 10, call_kind=kind)
                slot.transport(call_id, 1, transports.append, call_id, simulated=True)
        return data

    nodes = simulation_nodes()
    nodes[1] = replace(nodes[1], handler=read)
    frozen = replace(RunBudget(), **changes).as_dict()
    engine = Engine(db, tmp_path, nodes=nodes, execution_config={**M2_CONFIG, "platform_budget": frozen})
    run = _stage(database, engine)
    assert Worker(db, engine, "budget-worker").run_once()
    row = _view(database, run["run_id"])
    assert (row["status"], row["error_code"], row["cursor"], row["platform_budget"]) == ("failed", error, 1, frozen)
    assert transports == ["first-attempt"]
    with db.connect() as connection:
        calls = connection.execute("SELECT * FROM provider_call_attempts").fetchall()
    assert len(calls) == 1
    assert (calls[0]["call_kind"], calls[0]["simulated"], calls[0]["transport_status"]) == (kind, True, "response_received")
    assert calls[0]["reserved_at"] <= calls[0]["transport_started_at"] <= calls[0]["transport_finished_at"]
    with pytest.raises(Conflict, match="Fork"):
        db.resume(actor, project, run["run_id"], "resume", digest("resume"), expected_revision=row["revision"])


def test_execution_cutoff_preserves_previous_checkpoint(database, tmp_path):
    from company_bid.platform.engine import Engine, M2_CONFIG, simulation_nodes
    from company_bid.platform.quotas import RunBudget
    from company_bid.platform.worker import Worker

    db, _, _ = database

    def slow(ctx, data):
        sleep(5.1)
        return data

    nodes = simulation_nodes()
    nodes[1] = replace(nodes[1], handler=slow)
    budget = replace(RunBudget(), max_execution_seconds=5).as_dict()
    engine = Engine(db, tmp_path, nodes=nodes, execution_config={**M2_CONFIG, "platform_budget": budget})
    run = _stage(database, engine)
    assert Worker(db, engine, "slow-worker").run_once()
    row = _view(database, run["run_id"])
    assert (row["status"], row["error_code"], row["cursor"]) == ("failed", "RUN_BUDGET_EXECUTION_SECONDS", 1)
    assert row["execution_seconds"] >= 5


def test_live_dispatch_uses_current_run_ceiling_and_shared_ledger(database, tmp_path):
    from company_bid.platform.engine import Engine, M2_CONFIG, simulation_nodes
    from company_bid.platform.quotas import RunBudget, RunBudgetExceeded, work_slot
    from company_bid.platform.worker import Worker

    db, _, _ = database
    db.run_transport_ceiling = Decimal("0.015")
    db.provider_ceiling = Decimal("0.025")
    db.reserve_standalone_ocr(uuid4().hex, Decimal("0.005"))
    dispatched = []

    def read(ctx, data):
        for call_id in ("first", "second"):
            with work_slot("model", ctx=ctx) as slot:
                ctx.reserve_call(call_id, 1, "0.01", 10, 10)
                slot.transport(call_id, 1, dispatched.append, (ctx.run_id, call_id))
        return data

    nodes = simulation_nodes()
    nodes[1] = replace(nodes[1], handler=read)
    config = {**M2_CONFIG, "platform_budget": RunBudget().as_dict()}
    engine = Engine(db, tmp_path, nodes=nodes, execution_config=config)
    worker = Worker(db, engine, "budget-worker")

    first = _stage(database, engine)
    assert worker.run_once()
    assert _view(database, first["run_id"])["error_code"] == "RUN_BUDGET_ESTIMATED_USD"
    assert dispatched == [(first["run_id"], "first")]

    db.run_transport_ceiling = None
    second = _stage(database, engine)
    assert worker.run_once()
    assert _view(database, second["run_id"])["error_code"] == "RUN_BUDGET_PLATFORM_ESTIMATED_USD"
    assert dispatched == [(first["run_id"], "first"), (second["run_id"], "first")]
    with pytest.raises(RunBudgetExceeded, match="RUN_BUDGET_PLATFORM_ESTIMATED_USD"):
        db.reserve_standalone_ocr(uuid4().hex, Decimal("0.001"))
    with db.connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM standalone_ocr_dispatches").fetchone()["n"] == 1
        assert connection.execute("""SELECT count(*) AS n FROM provider_call_attempts
            WHERE transport_started_at IS NOT NULL AND simulated IS FALSE""").fetchone()["n"] == 2
