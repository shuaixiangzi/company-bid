"""Acceptance tests against the isolated PostgreSQL database supplied by the caller."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from multiprocessing import get_context
import json
import os
import re
import threading
import time
from uuid import uuid4
from zipfile import ZipFile

import pytest

from company_bid.storage import LocalStore


@pytest.fixture
def platform(tmp_path, monkeypatch):
    dsn = os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M2_TEST_DSN to an isolated M2 test database")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from company_bid.platform.db import Database
    from company_bid.platform.engine import Engine

    base = Database(dsn)
    assert base.database_name.startswith("company_bid_m2_test")
    database = "company_bid_m2_test_" + uuid4().hex
    name = sql.Identifier(database)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(name))
    try:
        isolated_dsn = make_conninfo(dsn, dbname=database)
        monkeypatch.setenv("COMPANY_BID_M2_TEST_DSN", isolated_dsn)
        db = Database(isolated_dsn)
        db.migrate()
        engine = Engine(db, tmp_path / "store")
        yield db, engine, tmp_path
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(name))


def _command(client, route, payload, key=None):
    return client.post(route, json=payload, headers={"Idempotency-Key": key or uuid4().hex})


def _login(app, db, role="member"):
    from fastapi.testclient import TestClient
    from argon2 import PasswordHasher

    name = "fixture_" + uuid4().hex
    password = uuid4().hex
    user = db.create_user(name, PasswordHasher().hash(password), role)
    client = TestClient(app, base_url="https://testserver", headers={"Origin": "https://testserver"})
    login = client.post("/auth/login", json={"username": name, "password": password})
    assert login.status_code == 200
    assert "HttpOnly" in login.headers["set-cookie"] and "Secure" in login.headers["set-cookie"]
    return user, client


def _project(client):
    response = client.post("/projects", json={"name": "Deterministic source fixture"})
    assert response.status_code in (200, 201), response.text
    return response.json()["project_id"]


def _fixture(staging, owner, body=None):
    token = uuid4().hex
    path = staging / str(owner) / f"{token}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body if body is not None else {"source": "synthetic"}, ensure_ascii=False),
                    encoding="utf-8")
    return token


def _request_run(client, project, fixture, idem=None):
    response = _command(client, f"/projects/{project}/runs", {"fixture_id": fixture}, idem)
    assert response.status_code in (200, 201, 202), response.text
    return response.json()


def _run_route(project, run_id):
    return f"/projects/{project}/runs/{run_id}"


def _view(client, route):
    response = client.get(route)
    assert response.status_code == 200, response.text
    return response.json()


def _items(data):
    return data["items"] if isinstance(data, dict) else data


def _worker(db, engine, worker_id="fixture-worker", **kwargs):
    from company_bid.platform.worker import Worker

    return Worker(db, engine, worker_id, **kwargs)


@contextmanager
def _schema(db):
    with db.connect() as connection:
        connection.execute("SET LOCAL search_path TO company_bid_platform, pg_catalog")
        yield connection


@pytest.fixture
def web(platform):
    from company_bid.platform.api import create_app
    from company_bid.platform.observe import PlatformObserver

    db, engine, path = platform
    staging = path / "staging"
    observer = PlatformObserver(path / "observability" / "api")
    app = create_app(db, engine, staging_root=staging, session_secret=uuid4().hex + uuid4().hex,
                     observer=observer)
    try:
        yield db, engine, path, staging, app
    finally:
        observer.close()


def _replace_handler(engine, node_key, transform):
    nodes = list(engine.nodes)
    index = next(i for i, node in enumerate(nodes) if node.key == node_key)
    nodes[index] = replace(nodes[index], handler=transform(nodes[index].handler))
    return nodes


def _crash_or_recover_n3(handler, *, crash):
    def wrapper(context, value):
        def compute():
            if not crash:
                raise AssertionError("A committed N3 unit must not be executed twice")
            return {"checkpoint": "before_process_exit"}

        assert context.run_unit("acceptance-n3-prefix", {"input": value}, compute) == {
            "checkpoint": "before_process_exit"
        }
        if crash:
            os._exit(73)
        return handler(context, value)
    return wrapper


def _crash_worker_process(dsn, root):
    from company_bid.platform.db import Database
    from company_bid.platform.engine import Engine

    database = Database(dsn)
    base = Engine(database, root)
    nodes = _replace_handler(base, "N3", lambda handler: _crash_or_recover_n3(handler, crash=True))
    _worker(database, Engine(database, root, nodes=nodes), "crashed-worker",
            lease_seconds=2, heartbeat_seconds=0.25).run_once()


def _poll_claim(worker, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if worker.run_once():
            return
        time.sleep(0.1)
    pytest.fail("A replacement worker did not claim the expired job")


def test_postgresql_migrations_and_connection_guard(platform):
    from company_bid.platform.db import Database

    db, _, _ = platform
    with pytest.raises(ValueError):
        Database("host=127.0.0.1 port=1 dbname=ai_bid")
    db.migrate()
    with _schema(db) as connection:
        schema = connection.execute("SELECT current_schema() AS name").fetchone()["name"]
        tables = {row["table_name"] for row in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,)
        )}
        assert {"users", "projects", "generation_runs", "jobs", "job_attempts", "node_attempts",
                "artifacts", "audit_events"} <= tables
        assert connection.execute("SHOW server_version").fetchone()["server_version"]


def test_archive_intake_audit_provenance_upgrades_009_history(tmp_path, monkeypatch):
    dsn = os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M2_TEST_DSN to an isolated M2 test database")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from company_bid.platform import db as database_module

    assert database_module.Database(dsn).database_name.startswith("company_bid_m2_test")
    name = "company_bid_m2_test_audit_" + uuid4().hex
    identifier = sql.Identifier(name)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
    try:
        db = database_module.Database(make_conninfo(dsn, dbname=name))
        legacy_package = tmp_path / "platform-through-009"
        legacy_migrations = legacy_package / "migrations"
        legacy_migrations.mkdir(parents=True)
        current_migrations = database_module.files(database_module.__package__).joinpath("migrations")
        for source in current_migrations.iterdir():
            if source.name.endswith(".sql") and source.name[:3].isdigit() and int(source.name[:3]) <= 9:
                (legacy_migrations / source.name).write_bytes(source.read_bytes())
        with monkeypatch.context() as previous:
            previous.setattr(database_module, "files", lambda _: legacy_package)
            db.migrate()
        actor = db.create_user("before_provenance", "not-used-for-login")["user_id"]
        with db._transaction() as connection:
            db._audit(connection, "company.assistant.intake_commit", actor_id=actor)
            historical = connection.execute("SELECT * FROM audit_events").fetchone()
            applied = connection.execute("SELECT version, sha256 FROM schema_migrations ORDER BY version").fetchall()
            assert len(applied) == 9 and "provenance" not in historical

        db.migrate()
        db.migrate()
        with db._transaction() as connection:
            assert connection.execute("SELECT * FROM audit_events").fetchone() == {**historical, "provenance": None}
            upgraded = connection.execute("SELECT version, sha256 FROM schema_migrations ORDER BY version").fetchall()
            assert upgraded[:len(applied)] == applied
            assert upgraded[len(applied)]["version"] == "010_archive_assistant_audit_provenance.sql"
            db._audit(connection, "company.material_version_added", actor_id=actor)
            assert connection.execute("SELECT provenance FROM audit_events WHERE action = 'company.material_version_added'").fetchone()["provenance"] is None
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def test_process_crash_recovers_n3_and_reuses_committed_unit(web):
    from company_bid.platform.engine import Engine

    db, engine, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    created = _request_run(client, project, _fixture(stage, user["user_id"]))
    run_id = created["run_id"]
    root = path / "store"
    process = get_context("spawn").Process(
        target=_crash_worker_process, args=(os.environ["COMPANY_BID_M2_TEST_DSN"], root)
    )
    process.start()
    try:
        process.join(18)
        assert process.exitcode == 73
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)

    before = _view(client, _run_route(project, run_id))
    assert before["status"] == "running"
    nodes = _replace_handler(engine, "N3", lambda handler: _crash_or_recover_n3(handler, crash=False))
    replacement = _worker(db, Engine(db, root, nodes=nodes), "replacement-worker")
    _poll_claim(replacement)
    assert _view(client, _run_route(project, run_id))["status"] == "succeeded"
    with _schema(db) as connection:
        attempts = list(connection.execute(
            "SELECT node_key, unit_id, status, input_hash, output_hash FROM node_attempts WHERE run_id = %s",
            (run_id,),
        ))
        for node in ("N0", "N1", "N2"):
            assert sum(a["node_key"] == node and not a["unit_id"] and a["status"] == "succeeded"
                       for a in attempts) == 1
        unit = [a for a in attempts if a["node_key"] == "N3" and a["unit_id"] == "acceptance-n3-prefix"]
        assert len(unit) == 1 and unit[0]["status"] == "succeeded" and unit[0]["output_hash"]
        assert any(a["node_key"] == "N3" and a["status"] == "interrupted" for a in attempts)


def test_expired_worker_cannot_checkpoint_or_publish(web):
    from company_bid.platform.db import LeaseLost

    db, engine, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    run_id = _request_run(client, project, _fixture(stage, user["user_id"]))["run_id"]
    old = db.claim("old-worker", 1)
    assert old.run_id == run_id
    state = LocalStore(path / "store").read_json(old.state_ref)
    timeout = time.monotonic() + 8
    fresh = None
    while fresh is None and time.monotonic() < timeout:
        fresh = db.claim("replacement-worker", 30)
        if fresh is None:
            time.sleep(0.1)
    assert fresh and fresh.run_id == run_id and fresh.fencing_token == old.fencing_token + 1
    with pytest.raises(LeaseLost):
        db.checkpoint(old, old.state_ref, state)
    with pytest.raises(LeaseLost):
        db.finish(old, old.state_ref, state, {})
    with _schema(db) as connection:
        count = connection.execute(
            "SELECT count(*) AS n FROM run_results WHERE run_id = %s",
            (run_id,),
        ).fetchone()["n"]
    assert count == 0
    route = _run_route(project, run_id)
    cancelled = _command(client, route + "/cancel", {"expected_revision": _view(client, route)["revision"]})
    assert cancelled.status_code in (200, 202)
    db.relinquish_cancelled(fresh)
    assert _view(client, route)["status"] == "cancelled"


def test_retry_wait_is_not_claimed_early(web):
    db, engine, _, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    run = _request_run(client, project, _fixture(stage, user["user_id"]))["run_id"]
    first = db.claim("first-worker", 30)
    assert first is not None and first.run_id == run
    db.fail(first, "SIMULATED_RETRY_WAIT", retry_delay_seconds=1.5)
    route = _run_route(project, run)
    state = _view(client, route)
    assert state["status"] == "retry_wait" and state["error_code"] == "SIMULATED_RETRY_WAIT"
    replacement = _worker(db, engine, "retry-worker")
    assert not replacement.run_once()
    _poll_claim(replacement)
    assert _view(client, route)["status"] == "succeeded"
    with _schema(db) as connection:
        attempts = list(connection.execute(
            "SELECT fencing_token, status FROM job_attempts WHERE run_id = %s ORDER BY fencing_token", (run,)
        ))
    assert attempts == [{"fencing_token": first.fencing_token, "status": "retry_wait"},
                        {"fencing_token": first.fencing_token + 1, "status": "succeeded"}]


@pytest.mark.parametrize("cancel_first", [True, False, None], ids=["cancel-wins", "publish-wins", "simultaneous"])
def test_cancel_and_atomic_publish_with_concurrent_transactions(web, cancel_first):
    from company_bid.platform.engine import Engine

    db, engine, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    run_id = _request_run(client, project, _fixture(stage, user["user_id"]))["run_id"]
    route = _run_route(project, run_id)
    ready = threading.Event()
    release = threading.Event()

    def block_after_render(handler):
        def wrapped(context, value):
            result = handler(context, value)
            ready.set()
            if not release.wait(12):
                raise AssertionError("Test did not release the final render checkpoint")
            return result
        return wrapped

    nodes = _replace_handler(engine, "N6", block_after_render)
    worker = _worker(db, Engine(db, path / "store", nodes=nodes))
    with ThreadPoolExecutor(max_workers=2) as executor:
        future = executor.submit(worker.run_once)
        try:
            assert ready.wait(12)
            if cancel_first is True:
                cancellation = executor.submit(_command, client, route + "/cancel",
                                               {"expected_revision": _view(client, route)["revision"]})
                assert cancellation.result(10).status_code in (200, 202)
                release.set()
            elif cancel_first is None:
                payload = {"expected_revision": _view(client, route)["revision"]}
                join = threading.Barrier(2)

                def simultaneous_cancel():
                    join.wait(5)
                    return _command(client, route + "/cancel", payload)

                cancellation = executor.submit(simultaneous_cancel)
                join.wait(5)
                release.set()
                assert cancellation.result(10).status_code in (200, 202, 409)
            else:
                release.set()
            assert future.result(15)
            if cancel_first is False:
                cancellation = _command(client, route + "/cancel", {"expected_revision": _view(client, route)["revision"]})
                assert cancellation.status_code in (200, 409)
        finally:
            release.set()

    status = _view(client, route)["status"]
    outputs = _items(_view(client, route + "/artifacts"))
    if cancel_first is not None:
        assert status == ("cancelled" if cancel_first else "succeeded")
    assert status in {"cancelled", "succeeded"}
    assert len(outputs) == (0 if status == "cancelled" else 3)
    with _schema(db) as connection:
        published = connection.execute(
            "SELECT count(*) AS n FROM run_results WHERE run_id = %s",
            (run_id,),
        ).fetchone()["n"]
    assert published == len(outputs)


def test_idempotent_create_cancel_resume_and_immutable_child(web):
    from company_bid.platform.engine import Engine

    db, engine, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    fixture = _fixture(stage, user["user_id"])
    key = uuid4().hex
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_request_run, client, project, fixture, key) for _ in range(2)]
        first, second = [future.result(20) for future in futures]
    run = first["run_id"]
    assert run == second["run_id"]
    route = _run_route(project, run)

    def fail(_):
        def handler(context, value):
            raise RuntimeError("simulated controlled N3 failure")
        return handler

    failing = Engine(db, path / "store", nodes=_replace_handler(engine, "N3", fail))
    assert _worker(db, failing).run_once()
    state = _view(client, route)
    assert state["status"] == "failed"
    payload = {"expected_revision": state["revision"]}
    resume_key = uuid4().hex
    a = _command(client, route + "/resume", payload, resume_key)
    b = _command(client, route + "/resume", payload, resume_key)
    assert a.status_code in (200, 202) and a.json() == b.json()
    assert _worker(db, engine).run_once()
    state = _view(client, route)
    assert state["status"] == "succeeded"
    files = _items(_view(client, route + "/artifacts"))
    target = route + "/artifacts/" + files[0]["artifact_id"]
    before = client.get(target)
    assert before.status_code == 200

    fork = _command(client, route + "/rerun", {"from_node": "N3", "expected_revision": state["revision"]})
    assert fork.status_code in (200, 201, 202), fork.text
    child = fork.json()["run_id"]
    assert child != run
    assert _worker(db, engine).run_once()
    assert _view(client, _run_route(project, child))["status"] == "succeeded"
    assert client.get(target).content == before.content
    with _schema(db) as connection:
        count = connection.execute("SELECT count(*) AS n FROM jobs WHERE run_id = %s", (run,)).fetchone()["n"]
        reused = list(connection.execute(
            "SELECT node_key, reused_from_run_id FROM node_checkpoints WHERE run_id = %s ORDER BY node_index",
            (child,),
        ))
    assert count == 1
    assert [row["node_key"] for row in reused] == [f"N{i}" for i in range(7)]
    assert [row["reused_from_run_id"] for row in reused] == [run] * 3 + [None] * 4

    to_cancel = _request_run(client, project, fixture)["run_id"]
    cancel_route = _run_route(project, to_cancel)
    payload = {"expected_revision": _view(client, cancel_route)["revision"]}
    cancel_key = uuid4().hex
    a = _command(client, cancel_route + "/cancel", payload, cancel_key)
    b = _command(client, cancel_route + "/cancel", payload, cancel_key)
    assert a.status_code in (200, 202) and a.json() == b.json()
    assert _view(client, cancel_route)["status"] == "cancelled"


def test_owner_isolation_and_admin_read_only_access(web):
    db, engine, _, stage, app = web
    _, client = _login(app, db)
    bob, other = _login(app, db)
    _, admin = _login(app, db, "superadmin")
    own = _project(client)
    foreign = _project(other)
    token = _fixture(stage, bob["user_id"])
    created = _request_run(other, foreign, token)
    run = created["run_id"]
    route = _run_route(foreign, run)
    assert _worker(db, engine).run_once()
    artifact = _items(_view(other, route + "/artifacts"))[0]["artifact_id"]
    revision = _view(other, route)["revision"]
    projects = _items(_view(client, "/projects"))
    assert own in {p["project_id"] for p in projects} and foreign not in {p["project_id"] for p in projects}
    absent = client.get(f"/projects/{uuid4().hex}")
    assert absent.status_code == 404
    for forbidden in (f"/projects/{foreign}", f"/projects/{foreign}/runs", route, route + "/artifacts",
                      route + "/artifacts/" + artifact, _run_route(own, run), route + "/diagnostics"):
        response = client.get(forbidden)
        assert response.status_code == 404 and response.json() == absent.json()
    for action, body in (("cancel", {"expected_revision": revision}),
                         ("resume", {"expected_revision": revision}),
                         ("rerun", {"expected_revision": revision, "from_node": "N2"})):
        response = _command(client, route + "/" + action, body)
        assert response.status_code == 404 and response.json() == absent.json()
        assert _command(admin, route + "/" + action, body).status_code == 404
    assert _command(client, f"/projects/{own}/runs", {"fixture_id": token}).status_code == 404
    assert other.get(route + "/diagnostics").status_code == 404
    assert _view(admin, route)["status"] == "succeeded"
    assert admin.get(route + "/diagnostics").status_code == 200


def test_project_list_reports_latest_run_separately_from_latest_publication(web):
    db, engine, _, stage, app = web
    user, client = _login(app, db)
    _, admin = _login(app, db, "superadmin")
    project = _project(client)

    def assert_summary(expected_status, *, latest=None, run_status=None, published=None):
        expected = {
            "status": expected_status,
            "latest_run_id": latest,
            "latest_run_status": run_status,
            "latest_run_pipeline": "automatic" if latest else None,
            "latest_published_run_id": published,
            "has_published_release": published is not None,
        }
        for actor in (client, admin):
            row = next(row for row in _items(_view(actor, "/projects")) if row["project_id"] == project)
            detail = _view(actor, f"/projects/{project}")
            assert {key: row[key] for key in expected} == expected
            assert {key: detail[key] for key in expected} == expected

    assert_summary("without_runs")
    first = _request_run(client, project, _fixture(stage, user["user_id"]))
    assert_summary("with_runs", latest=first["run_id"], run_status="queued")
    assert _worker(db, engine).run_once()
    assert_summary("with_runs", latest=first["run_id"], run_status="succeeded", published=first["run_id"])

    second = _request_run(client, project, _fixture(stage, user["user_id"]))
    assert_summary("with_runs", latest=second["run_id"], run_status="queued", published=first["run_id"])
    cancel = _command(client, _run_route(project, second["run_id"]) + "/cancel",
                      {"expected_revision": second["revision"]})
    assert cancel.status_code in (200, 202)
    assert_summary("with_runs", latest=second["run_id"], run_status="cancelled", published=first["run_id"])
    url = f"/projects/{project}"
    revision = _view(client, url)["revision"]
    assert admin.delete(url, params={"expected_revision": revision}).status_code == 404
    deleted = client.delete(url, params={"expected_revision": revision})
    assert deleted.status_code == 409
    assert deleted.json()["error"] == {
        "code": "project_has_published_release",
        "message": "该项目已有正式出稿版本，需保留归档，不可删除。",
    }
    assert_summary("with_runs", latest=second["run_id"], run_status="cancelled", published=first["run_id"])


def test_project_list_orders_by_rename_upload_and_latest_job_activity(web):
    from docx import Document

    db, _, _, stage, app = web
    user, client = _login(app, db)
    renamed, uploaded, generated = [_project(client) for _ in range(3)]

    def assert_order(*project_ids):
        rows = _view(client, "/projects")
        assert [row["project_id"] for row in rows] == list(project_ids)
        times = [row["last_active_at"] for row in rows]
        assert times == sorted(times, reverse=True)

    assert_order(generated, uploaded, renamed)
    new = _view(client, f"/projects/{uploaded}")
    assert new["last_active_at"] == new["updated_at"] and new["has_tender_input"] is False
    assert new["main_tender_format"] is None
    url = f"/projects/{renamed}"
    edit = client.patch(url, json={"name": "Recently renamed", "expected_revision": _view(client, url)["revision"]})
    assert edit.status_code == 200
    assert_order(renamed, generated, uploaded)

    document = Document()
    document.add_paragraph("Deterministic tender fixture")
    source = BytesIO()
    document.save(source)
    upload = client.post(f"/projects/{uploaded}/inputs", files={"file": ("tender.docx", source.getvalue())},
                         data={"purpose": "tender"})
    assert upload.status_code == 201
    assert_order(uploaded, renamed, generated)
    detail = _view(client, f"/projects/{uploaded}")
    assert detail["last_active_at"] == upload.json()["created_at"]
    assert detail["has_tender_input"] is True and detail["main_tender_format"] == "docx"

    run = _request_run(client, generated, _fixture(stage, user["user_id"]))
    assert_order(generated, uploaded, renamed)
    with _schema(db) as connection:
        # A newer upload can temporarily outrank the job, until the job's next update.
        connection.execute("""UPDATE jobs SET updated_at = '2000-01-01T00:00:00Z'
                              WHERE run_id = %s""", (run["run_id"],))
    assert_order(uploaded, renamed, generated)
    cancelled = _command(client, _run_route(generated, run["run_id"]) + "/cancel", {"expected_revision": run["revision"]})
    assert cancelled.status_code == 200
    assert_order(generated, uploaded, renamed)

    from test_m3_platform import _pdf, _upload

    assert _upload(client, renamed, "supplement.pdf", _pdf(), purpose="supplement").status_code == 201
    assert _view(client, url)["has_tender_input"] is False
    assert _upload(client, renamed, "main.pdf", _pdf()).status_code == 201
    assert _view(client, url)["main_tender_format"] == "pdf"
    assert _upload(client, uploaded, "other.pdf", _pdf()).status_code == 201
    assert _view(client, f"/projects/{uploaded}")["main_tender_format"] is None


def test_superadmin_pause_resume_and_project_crud(web):
    db, engine, _, stage, app = web
    user, admin = _login(app, db, "superadmin")
    project = _project(admin)
    url = f"/projects/{project}"
    detail = _view(admin, url)
    assert detail["status"] == "without_runs"
    edited = admin.patch(url, json={"name": "Updated fixture project", "expected_revision": detail["revision"]})
    assert edited.status_code == 200 and edited.json()["name"] == "Updated fixture project"
    temporary = _project(admin)
    temp_url = f"/projects/{temporary}"
    removed = admin.delete(temp_url, params={"expected_revision": _view(admin, temp_url)["revision"]})
    assert removed.status_code in (200, 204) and admin.get(temp_url).status_code == 404
    fixture = _fixture(stage, user["user_id"])
    created = _command(admin, url + "/runs", {"fixture_id": fixture, "stop_after_node": "N3"})
    assert created.status_code in (200, 201, 202), created.text
    run = created.json()["run_id"]
    assert _view(admin, url)["status"] == "with_runs"
    run_url = _run_route(project, run)
    assert _worker(db, engine).run_once()
    paused = _view(admin, run_url)
    assert paused["status"] == "paused_debug" and paused["cursor"] == 4
    assert not _items(_view(admin, run_url + "/artifacts"))
    step = _command(admin, run_url + "/step",
                    {"expected_revision": paused["revision"], "stop_after_node": "N4"})
    assert step.status_code in (200, 202)
    assert _worker(db, engine).run_once()
    paused = _view(admin, run_url)
    assert paused["status"] == "paused_debug" and paused["cursor"] == 5
    continued = _command(admin, run_url + "/resume", {"expected_revision": paused["revision"]})
    assert continued.status_code in (200, 202)
    assert _worker(db, engine).run_once()
    assert _view(admin, run_url)["status"] == "succeeded"
    assert len(_items(_view(admin, run_url + "/artifacts"))) == 3


def test_canaries_remain_in_controlled_artifacts_only(web, capsys, caplog):
    db, engine, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    kinds = ("tender", "company_material", "prompt", "response", "api_key")
    markers = {kind: "m2_canary_" + kind + "_" + uuid4().hex for kind in kinds}
    fixture = _fixture(stage, user["user_id"], markers)
    run_id = _request_run(client, project, fixture)["run_id"]
    route = _run_route(project, run_id)
    assert _worker(db, engine).run_once()
    responses = [client.get(route), client.get(route + "/artifacts"), client.get(route + "/diagnostics"),
                 _command(client, f"/projects/{project}/runs",
                          {"fixture_id": fixture, "api_key": markers["api_key"]})]
    assert [response.status_code for response in responses] == [200, 200, 404, 422]
    assert client.get("/auth/me").status_code == 200
    for item in _items(responses[1].json()):
        download = client.get(route + "/artifacts/" + item["artifact_id"])
        assert download.status_code == 200
        with ZipFile(BytesIO(download.content)) as docx:
            assert docx.testzip() is None
            assert all(marker.encode() not in docx.read(entry)
                       for entry in docx.namelist() for marker in markers.values())
    output = capsys.readouterr()
    ordinary = [output.out, output.err, caplog.text, *(response.text for response in responses)]
    ordinary_files = [p for p in path.rglob("*") if p.is_file() and p.suffix in (".log", ".jsonl")]
    for file in ordinary_files:
        ordinary.append(file.read_text(encoding="utf-8"))
    assert any(p.name == "spans.jsonl" for p in ordinary_files)
    assert any(p.name == "events.jsonl" for p in ordinary_files)
    assert all(marker not in text for text in ordinary for marker in markers.values())
    immutable = [p.read_bytes() for p in (path / "store").glob(f"runs/{run_id}/artifacts/*.json")]
    for kind in kinds[:-1]:
        assert any(markers[kind].encode() in file for file in immutable)
    assert all(markers["api_key"].encode() not in file for file in immutable)
    with _schema(db) as connection:
        tables = connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        )
        table_names = [row["table_name"] for row in tables]
        for name in table_names:
            assert re.fullmatch("[a-z_]+", name)
            values = "\n".join(str(row) for row in connection.execute(f'SELECT * FROM "{name}"'))
            assert all(marker not in values for marker in markers.values())


def test_project_soft_delete_preserves_history_and_blocks_active_runs(web):
    db, _, _, stage, app = web
    owner_user, owner = _login(app, db, "member")
    _, admin = _login(app, db, "superadmin")
    project = _project(owner)
    url = f"/projects/{project}"
    fixture = _fixture(stage, owner_user["user_id"])
    created = _command(owner, url + "/runs", {"fixture_id": fixture})
    assert created.status_code == 201
    run_id = created.json()["run_id"]
    run_rev = created.json()["revision"]
    proj_rev = _view(owner, url)["revision"]

    # A cancelled latest run must not hide an older active job from the list or the delete check.
    newer = _request_run(owner, project, _fixture(stage, owner_user["user_id"]))
    newer_id = newer["run_id"]
    cancelled_newer = _command(owner, f"{url}/runs/{newer_id}/cancel", {"expected_revision": newer["revision"]})
    assert cancelled_newer.status_code == 200
    for row in (_view(owner, url), _view(owner, "/projects")[0]):
        assert row["latest_run_status"] == "cancelled" and row["has_active_run"] is True

    # Superadmin viewing a member project cannot delete it; owner cannot delete while a job is active.
    assert admin.delete(url, params={"expected_revision": proj_rev}).status_code == 404
    blocked = owner.delete(url, params={"expected_revision": proj_rev})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == {
        "code": "project_has_active_run",
        "message": "该项目当前有正在制作中的任务，请先取消制作或等待完成后再删除。",
    }

    # After cancelling the active job, soft-delete succeeds while preserving historical rows.
    cancelled = _command(owner, f"{url}/runs/{run_id}/cancel", {"expected_revision": run_rev})
    assert cancelled.status_code == 200
    assert _view(owner, url)["has_active_run"] is False
    removed = owner.delete(url, params={"expected_revision": proj_rev})
    assert removed.status_code == 204
    assert owner.get(url).status_code == 404
    assert owner.get(url + "/runs").status_code == 404
    assert admin.get(url).status_code == 404
    assert all(item["project_id"] != project for item in _view(owner, "/projects"))
    assert all(item["project_id"] != project for item in _view(admin, "/projects"))

    with _schema(db) as connection:
        row = connection.execute("SELECT deleted_at, deleted_by, revision FROM projects WHERE project_id = %s",
                                 (project,)).fetchone()
        assert row is not None and row["deleted_at"] is not None
        assert row["deleted_by"] == owner_user["user_id"] and row["revision"] == proj_rev + 1
        runs = connection.execute("SELECT run_id FROM generation_runs WHERE project_id = %s", (project,)).fetchall()
        assert {r["run_id"] for r in runs} == {run_id, newer_id}
        audit = connection.execute("SELECT action FROM audit_events WHERE project_id = %s AND action = 'project.deleted'",
                                   (project,)).fetchone()
        assert audit is not None


def test_project_soft_delete_retains_failed_job_and_uploaded_source(web):
    from docx import Document

    db, _, path, stage, app = web
    user, client = _login(app, db)
    project = _project(client)
    url = f"/projects/{project}"
    document = Document()
    document.add_paragraph("Archived source fixture")
    source = BytesIO()
    document.save(source)
    upload = client.post(url + "/inputs", files={"file": ("tender.docx", source.getvalue())}, data={"purpose": "tender"})
    assert upload.status_code == 201
    run = _request_run(client, project, _fixture(stage, user["user_id"]))
    claim = db.claim("fixture-failure", lease_seconds=30)
    assert claim is not None and claim.run_id == run["run_id"]
    db.fail(claim, "SIMULATED_TERMINAL_FAILURE")

    row = _view(client, url)
    assert row["latest_run_status"] == "failed" and row["has_published_release"] is False
    stale = client.delete(url, params={"expected_revision": row["revision"] + 1})
    assert stale.status_code == 409 and stale.json() == {"detail": "conflict"}
    assert client.delete(url, params={"expected_revision": row["revision"]}).status_code == 204
    assert client.get(url + "/inputs").status_code == 404

    with _schema(db) as connection:
        kept_source = connection.execute("""SELECT a.path FROM project_inputs i JOIN artifacts a USING (artifact_id)
                                           WHERE i.project_id = %s AND i.input_id = %s""",
                                         (project, upload.json()["input_id"])).fetchone()
        assert (path / "store" / kept_source["path"]).read_bytes() == source.getvalue()
        job = connection.execute("SELECT status, error_code FROM jobs WHERE run_id = %s", (run["run_id"],)).fetchone()
        assert job == {"status": "failed", "error_code": "SIMULATED_TERMINAL_FAILURE"}
