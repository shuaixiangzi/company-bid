"""PostgreSQL authority for queued runs and immutable artifact references."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from importlib.resources import files
import math
import queue
import re
import time
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..runtime import call_budget_summary
from ..storage import digest, json_bytes
from .quotas import RunBudget, RunBudgetExceeded, configure_capacities


SCHEMA = "company_bid_platform"
_IDENTITY = r"[0-9a-f]{32}"
_HASH = r"[0-9a-f]{64}"
_TOKEN = r"[A-Za-z0-9_.:-]{1,100}"
_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_MAX_AUTO_RETRIES = 2
_PROJECT = """
    SELECT p.*, CASE WHEN latest.run_id IS NOT NULL THEN 'with_runs' ELSE 'without_runs' END AS status,
           latest.run_id AS latest_run_id, latest.status AS latest_run_status,
           latest.pipeline AS latest_run_pipeline, published.run_id AS latest_published_run_id,
           published.run_id IS NOT NULL AS has_published_release,
           COALESCE(activity.active, false) AS has_active_run,
           inputs.has_tender_input, inputs.has_main_tender_input, inputs.main_tender_format,
           GREATEST(p.updated_at, activity.last_update, inputs.last_upload) AS last_active_at
    FROM projects p
    LEFT JOIN LATERAL (
        SELECT r.run_id, j.status, r.pipeline
        FROM generation_runs r JOIN jobs j USING (project_id, run_id)
        WHERE r.project_id = p.project_id
        ORDER BY r.created_at DESC, r.run_id DESC LIMIT 1
    ) latest ON true
    LEFT JOIN LATERAL (
        SELECT r.run_id
        FROM generation_runs r JOIN jobs j USING (project_id, run_id)
        WHERE r.project_id = p.project_id AND j.status = 'succeeded'
          AND EXISTS (SELECT 1 FROM run_results d WHERE d.run_id = r.run_id AND d.role = 'bid_docx')
        ORDER BY j.updated_at DESC, r.run_id DESC LIMIT 1
    ) published ON true
    LEFT JOIN LATERAL (
        SELECT max(j.updated_at) AS last_update,
               bool_or(j.status IN ('queued', 'running', 'retry_wait')) AS active
        FROM jobs j WHERE j.project_id = p.project_id
    ) activity ON true
    LEFT JOIN LATERAL (
        SELECT max(i.created_at) AS last_upload,
               count(*) FILTER (WHERE i.purpose = 'tender') > 0 AS has_tender_input,
               count(i.main_format) > 0 AS has_main_tender_input,
               CASE WHEN count(DISTINCT i.main_format) = 1 THEN min(i.main_format) END AS main_tender_format
        FROM (SELECT DISTINCT ON (input_id) created_at, purpose,
                     CASE WHEN purpose = 'tender' AND file_format IN ('pdf', 'docx') THEN file_format END AS main_format
              FROM project_inputs WHERE project_id = p.project_id AND owner_user_id = p.owner_user_id
              ORDER BY input_id, version DESC) i
    ) inputs ON true
"""
_RUN = """
    SELECT r.run_id, r.project_id, r.parent_run_id, r.fork_from_node, r.config_hash,
           r.initial_input_hash, r.node_manifest, r.trace_id, r.span_id, r.created_at, r.platform_budget,
           r.platform_pre_writing, r.pipeline, r.backend,
           j.job_id, j.status, j.revision, j.cursor, j.pause_after, j.fencing_token,
           j.lease_expires_at, j.cancel_requested_at, j.error_code, j.updated_at,
           CASE WHEN j.status = 'running' AND j.cancel_requested_at IS NULL AND j.lease_expires_at > clock_timestamp()
                THEN (SELECT 'waiting_' || w.kind || '_slot' FROM work_slot_waiters w
                      JOIN pg_stat_activity p ON p.pid = w.pid AND p.backend_start = w.backend_start
                      WHERE w.run_id = j.run_id AND w.fencing_token = j.fencing_token ORDER BY w.ticket LIMIT 1)
                WHEN j.status IN ('queued', 'retry_wait') AND j.available_at <= clock_timestamp()
                AND (SELECT count(*) FROM jobs active WHERE active.status = 'running'
                     AND active.lease_expires_at > clock_timestamp()) >=
                    (SELECT capacity FROM platform_quota_limits WHERE kind = 'active_run')
                THEN 'queued_active_run_slot'
           END AS wait_reason,
           (SELECT COALESCE(sum(extract(epoch FROM (COALESCE(a.ended_at,
                        LEAST(clock_timestamp(), j.lease_expires_at)) - a.started_at))), 0)::double precision
            FROM job_attempts a WHERE a.run_id = j.run_id) AS execution_seconds,
           jsonb_build_object('artifact_id', a.artifact_id, 'path', a.path, 'sha256', a.sha256,
                              'size_bytes', a.size_bytes, 'media_type', a.media_type) AS state_ref
    FROM generation_runs r
    JOIN jobs j USING (project_id, run_id)
    JOIN artifacts a ON a.artifact_id = j.state_artifact_id
"""


def result_roles(pipeline):
    if pipeline == "semi_finished_agent":
        return {"bid_docx", "issues_docx"}
    return {"bid_docx", "issues_docx", "review_appendix_docx"}


class NotFound(RuntimeError):
    pass


class Conflict(RuntimeError):
    pass


class ProjectDeleteConflict(Conflict):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class AdminUserConflict(Conflict):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class LeaseLost(RuntimeError):
    pass


class CancelRequested(RuntimeError):
    pass


@dataclass(frozen=True)
class Claim:
    job_id: str
    run_id: str
    project_id: str
    fencing_token: int
    pause_after: str | None
    state_ref: dict
    trace_id: str | None = None
    span_id: str | None = None


def _match(value, pattern):
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise Conflict("Invalid platform metadata.")
    return value


def _optional(value, pattern):
    return None if value is None else _match(value, pattern)


def _number(value, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise Conflict("Invalid platform metadata number.")
    return value


def _interval(value):
    if type(value) not in (int, float) or not 0 <= value <= 3600:
        raise ValueError("Invalid queue interval.")
    return value


def _timestamp(value):
    if not isinstance(value, str):
        raise Conflict("Invalid attempt timestamp.")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise Conflict("Invalid attempt timestamp.") from None
    if result.utcoffset() is None:
        raise Conflict("Attempt timestamps require a time zone.")
    return result


def _ref(reference):
    if not isinstance(reference, dict):
        raise Conflict("Invalid artifact reference.")
    artifact_id = _match(reference.get("artifact_id"), _IDENTITY)
    path = _match(reference.get("path"), rf"runs/{_IDENTITY}/artifacts/{artifact_id}-[A-Za-z0-9_.-]{{1,64}}")
    return {"artifact_id": artifact_id, "path": path, "sha256": _match(reference.get("sha256"), _HASH),
            "size_bytes": _number(reference.get("size_bytes")),
            "media_type": _match(reference.get("media_type"), r"[A-Za-z0-9.+-]{1,32}/[A-Za-z0-9.+-]{1,90}")}


def _state_ref(reference, state):
    ref = _ref(reference)
    body = json_bytes(state)
    if (ref["path"] != f"runs/{state['run_id']}/artifacts/{ref['artifact_id']}-executor-state.json" or
            ref["media_type"] != "application/json" or ref["size_bytes"] != len(body) or ref["sha256"] != sha256(body).hexdigest()):
        raise Conflict("The immutable executor snapshot does not match its reference.")
    return ref


def _manifest(state):
    source = state["node_manifest"]
    if not isinstance(source, list) or not source:
        raise Conflict("A frozen node manifest is required.")
    manifest = []
    for item in source:
        keys = item.get("config_keys")
        if keys is not None and not isinstance(keys, list):
            raise Conflict("Invalid frozen node configuration keys.")
        manifest.append({"key": _match(item["key"], _TOKEN), "version": _match(item["version"], _TOKEN),
                         "config_keys": None if keys is None else [_match(key, _TOKEN) for key in keys]})
    if len({item["key"] for item in manifest}) != len(manifest):
        raise Conflict("Frozen node keys must be unique.")
    return manifest


def _cursor(state, manifest):
    records = state["nodes"]
    if not isinstance(records, list) or len(records) != len(manifest):
        raise Conflict("Node state and the frozen manifest differ.")
    cursor = _number(state["cursor"], maximum=len(manifest))
    for index, (record, spec) in enumerate(zip(records, manifest, strict=True)):
        if (record["key"] != spec["key"] or record["version"] != spec["version"]
                or (record["status"] == "succeeded") != (index < cursor)):
            raise Conflict("The successful checkpoint prefix is inconsistent.")
    return cursor


def _pause_node(pause_after, manifest, cursor):
    if pause_after is not None and pause_after not in {item["key"] for item in manifest[cursor:]}:
        raise Conflict("The pause node must be a pending node.")


def _revision(actual, expected):
    if actual != _number(expected):
        raise Conflict("The revision has changed.")


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or "\x00" in value:
        raise Conflict("Invalid project name.")
    return value.strip()


class Database:
    def __init__(self, dsn: str, *, provider_ceiling: Decimal | None = None,
                 run_transport_ceiling: Decimal | None = None):
        if not isinstance(dsn, str):
            raise ValueError("An explicit independent PostgreSQL database is required.")
        try:
            options = conninfo_to_dict(dsn)
        except psycopg.ProgrammingError:
            raise ValueError("Invalid PostgreSQL connection settings.") from None
        # Require a literal database name before any connection. A nested URI,
        # service override or libpq's implicit database fallback is ambiguous.
        database = options.get("dbname", "")
        if (re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}", database) is None
                or database.lower() == "ai_bid" or "service" in options):
            raise ValueError("An explicit independent PostgreSQL database is required.")
        self._dsn = dsn
        self.database_name = database
        for limit in (provider_ceiling, run_transport_ceiling):
            if limit is not None and (not isinstance(limit, Decimal) or not limit.is_finite() or limit < 0):
                raise ValueError("Invalid provider transport ceiling.")
        self.provider_ceiling = provider_ceiling
        self.run_transport_ceiling = run_transport_ceiling
        self._pool: queue.LifoQueue | None = None
        self._pool_idle_seconds = 120.0
        self._pool_closed = False

    def enable_pool(self, max_size: int = 8, idle_seconds: float = 120.0):
        """Enable bounded LIFO connection reuse for short ``_transaction()`` calls."""
        if max_size < 1:
            return
        self._pool_idle_seconds = float(idle_seconds)
        self._pool_closed = False
        if self._pool is None:
            self._pool = queue.LifoQueue(maxsize=max_size)

    def close(self):
        """Drain and close all pooled PostgreSQL connections cleanly."""
        self._pool_closed = True
        pool = self._pool
        if pool is None:
            return
        while True:
            try:
                _, connection = pool.get_nowait()
            except queue.Empty:
                break
            try:
                connection.close()
            except Exception:
                pass

    def connect(self):
        connection = psycopg.connect(self._dsn, dbname=self.database_name, row_factory=dict_row, autocommit=True)
        try:
            connection.execute("SET search_path TO company_bid_platform, pg_catalog")
            connection.autocommit = False
        except BaseException:
            connection.close()
            raise
        return connection

    def _checkout(self):
        pool = self._pool
        if pool is None or self._pool_closed:
            return self.connect(), False
        now = time.monotonic()
        while True:
            try:
                stored_at, connection = pool.get_nowait()
            except queue.Empty:
                return self.connect(), True
            stale = (now - stored_at) > self._pool_idle_seconds
            bad = connection.closed or getattr(connection, "broken", False) or connection.info.transaction_status != TransactionStatus.IDLE
            if stale or bad:
                try:
                    connection.close()
                except Exception:
                    pass
                continue
            return connection, True

    def _checkin(self, connection, pooled: bool):
        pool = self._pool
        if not pooled or pool is None or self._pool_closed:
            try:
                connection.close()
            except Exception:
                pass
            return
        try:
            if connection.closed or getattr(connection, "broken", False):
                connection.close()
                return
            if connection.info.transaction_status != TransactionStatus.IDLE:
                connection.rollback()
            pool.put_nowait((time.monotonic(), connection))
        except Exception:
            try:
                connection.close()
            except Exception:
                pass

    @contextmanager
    def _transaction(self):
        connection, pooled = self._checkout()
        try:
            yield connection
            connection.commit()
        except BaseException:
            try:
                if not connection.closed:
                    connection.rollback()
            except Exception:
                pass
            raise
        finally:
            self._checkin(connection, pooled)

    def migrate(self):
        directory = files(__package__).joinpath("migrations")
        migrations = sorted((path for path in directory.iterdir() if re.fullmatch(r"\d{3}_[a-z][a-z0-9_]*\.sql", path.name)),
                            key=lambda path: path.name)
        if not migrations:
            raise RuntimeError("The platform migrations are unavailable.")
        with self._transaction() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(1974162531, 2)")
            connection.execute("CREATE SCHEMA IF NOT EXISTS company_bid_platform")
            connection.execute("SET LOCAL search_path TO company_bid_platform, pg_catalog")
            connection.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
            applied = {row["version"]: row["sha256"] for row in connection.execute("SELECT version, sha256 FROM schema_migrations")}
            if not set(applied) <= {path.name for path in migrations}:
                raise Conflict("An applied platform migration is unavailable in this build.")
            for path in migrations:
                source = path.read_bytes()
                fingerprint = sha256(source).hexdigest()
                if path.name in applied:
                    if applied[path.name] != fingerprint:
                        raise Conflict("An applied platform migration has changed.")
                    continue
                connection.execute(source.decode("utf-8"), prepare=False)
                connection.execute("INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)", (path.name, fingerprint))
            configure_capacities(connection)

    def create_user(self, username, password_hash, role="member", *, display_name="", active=True):
        clean_display = (display_name or "").strip()[:80]
        with self._transaction() as connection:
            row = connection.execute("""INSERT INTO users (user_id, username, display_name, password_hash, role, active)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (username) DO NOTHING RETURNING *""",
                                     (uuid4().hex, username, clean_display, password_hash, role, bool(active))).fetchone()
            if row is None:
                raise Conflict("The account name is unavailable.")
            return row

    def sync_legacy_user(
        self,
        *,
        username: str,
        password_hash: str,
        role: str = "member",
        display_name: str = "",
        active: bool = True,
        update_existing_hash: bool = False,
    ) -> tuple[dict | None, str]:
        """Idempotently import a legacy account without disturbing already-active accounts."""
        clean_display = (display_name or "").strip()[:80]
        with self._transaction() as connection:
            row = connection.execute(
                """INSERT INTO users (user_id, username, display_name, password_hash, role, active)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (username) DO NOTHING
                   RETURNING user_id, username, COALESCE(display_name, '') AS display_name, role, active""",
                (uuid4().hex, username, clean_display, password_hash, role, bool(active)),
            ).fetchone()
            if row is not None:
                return row, "created"
            existing = connection.execute(
                """SELECT user_id, username, COALESCE(display_name, '') AS display_name, role, active, password_hash
                     FROM users
                    WHERE username = %s
                      FOR UPDATE""",
                (username,),
            ).fetchone()
            if existing is None:
                return None, "skipped"
            if update_existing_hash and str(existing.get("password_hash") or "").startswith(("pbkdf2$", "legacy_pbkdf2_sha256$")):
                updated = connection.execute(
                    """UPDATE users
                          SET password_hash = %s,
                              updated_at = clock_timestamp()
                        WHERE user_id = %s
                    RETURNING user_id, username, COALESCE(display_name, '') AS display_name, role, active""",
                    (password_hash, existing["user_id"]),
                ).fetchone()
                return updated, "updated_hash"
            return {k: existing[k] for k in ("user_id", "username", "display_name", "role", "active")}, "exists"

    def upgrade_user_password_hash(self, user_id: str, password_hash: str) -> None:
        """Silently upgrade a verified legacy password hash to Argon2id on login."""
        with self._transaction() as connection:
            connection.execute(
                """UPDATE users
                      SET password_hash = %s,
                          updated_at = clock_timestamp()
                    WHERE user_id = %s""",
                (password_hash, user_id),
            )

    def find_user(self, username):
        with self._transaction() as connection:
            return connection.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()

    def get_user(self, user_id):
        with self._transaction() as connection:
            return connection.execute("SELECT * FROM users WHERE user_id = %s", (user_id,)).fetchone()

    @staticmethod
    def _actor(connection, actor_id, *, lock=False):
        suffix = " FOR SHARE" if lock else ""
        actor = connection.execute("SELECT user_id, username, role FROM users WHERE user_id = %s AND active" + suffix, (actor_id,)).fetchone()
        if actor is None:
            raise NotFound("Resource unavailable.")
        return actor

    def _project(self, connection, actor_id, project_id, *, write=False, admin=False):
        actor = self._actor(connection, actor_id, lock=write or admin)
        superadmin = actor["role"] == "superadmin"
        if admin and not superadmin:
            raise NotFound("Resource unavailable.")
        # Serialize project commands without blocking the key-share locks that
        # Worker transactions acquire when inserting project-scoped artifacts.
        suffix = " FOR NO KEY UPDATE OF p" if write else ""
        query = "SELECT p.* FROM projects p" if write else _PROJECT
        row = connection.execute(query + " WHERE p.project_id = %s AND p.deleted_at IS NULL AND (p.owner_user_id = %s OR %s)" + suffix,
                                 (project_id, actor_id, superadmin and not write)).fetchone()
        if row is None:
            raise NotFound("Resource unavailable.")
        return row

    @staticmethod
    def _audit(connection, action, *, actor_id=None, project_id=None, run_id=None, token=None, provenance=None):
        if provenance is None:
            connection.execute("""INSERT INTO audit_events (action, actor_id, project_id, run_id, fencing_token)
                                  VALUES (%s, %s, %s, %s, %s)""", (action, actor_id, project_id, run_id, token))
        else:
            connection.execute("""INSERT INTO audit_events (action, actor_id, project_id, run_id, fencing_token, provenance)
                                  VALUES (%s, %s, %s, %s, %s, %s)""",
                               (action, actor_id, project_id, run_id, token, Jsonb(provenance)))

    def record_auth_event(self, action: str, *, actor_id: str | None = None, provenance: dict | None = None,
                          touch_login_ip: str | None = None) -> None:
        """Record login/logout/rate-limit audit event and update last_login metadata on success."""
        with self._transaction() as connection:
            if touch_login_ip is not None and actor_id is not None:
                connection.execute(
                    """UPDATE users
                          SET last_login_at = clock_timestamp(),
                              last_login_ip = %s
                        WHERE user_id = %s""",
                    (touch_login_ip[:64], actor_id),
                )
            self._audit(connection, action, actor_id=actor_id, provenance=provenance)

    def create_project(self, actor_id, name):
        with self._transaction() as connection:
            self._actor(connection, actor_id, lock=True)
            row = connection.execute("INSERT INTO projects (project_id, owner_user_id, name) VALUES (%s, %s, %s) RETURNING *",
                                     (uuid4().hex, actor_id, _name(name))).fetchone()
            self._audit(connection, "project.created", actor_id=actor_id, project_id=row["project_id"])
            return {
                **row, "status": "without_runs", "latest_run_id": None, "latest_run_status": None,
                "latest_run_pipeline": None, "latest_published_run_id": None, "has_published_release": False,
                "has_active_run": False, "has_tender_input": False, "has_main_tender_input": False, "main_tender_format": None,
                "last_active_at": row["updated_at"],
            }

    def list_projects(self, actor_id):
        with self._transaction() as connection:
            actor = self._actor(connection, actor_id)
            return connection.execute(_PROJECT + " WHERE p.deleted_at IS NULL AND (p.owner_user_id = %s OR %s)"
                                      " ORDER BY last_active_at DESC, p.created_at DESC, p.project_id DESC",
                                      (actor_id, actor["role"] == "superadmin")).fetchall()

    def get_project(self, actor_id, project_id):
        with self._transaction() as connection:
            return self._project(connection, actor_id, project_id)

    def update_project(self, actor_id, project_id, name, expected_revision):
        with self._transaction() as connection:
            project = self._project(connection, actor_id, project_id, write=True)
            _revision(project["revision"], expected_revision)
            connection.execute("""UPDATE projects SET name = %s, revision = revision + 1, updated_at = clock_timestamp()
                                  WHERE project_id = %s""", (_name(name), project_id))
            self._audit(connection, "project.updated", actor_id=actor_id, project_id=project_id)
            return connection.execute(_PROJECT + " WHERE p.project_id = %s", (project_id,)).fetchone()

    def delete_project(self, actor_id, project_id, expected_revision):
        with self._transaction() as connection:
            project = self._project(connection, actor_id, project_id, write=True)
            _revision(project["revision"], expected_revision)
            # Use one snapshot for both checks: a Worker may finish an active
            # job while deletion holds the project lock against new commands.
            summary = connection.execute(_PROJECT + " WHERE p.project_id = %s", (project_id,)).fetchone()
            if summary["has_published_release"]:
                raise ProjectDeleteConflict("project_has_published_release", "该项目已有正式出稿版本，需保留归档，不可删除。")
            if summary["has_active_run"]:
                raise ProjectDeleteConflict("project_has_active_run", "该项目当前有正在制作中的任务，请先取消制作或等待完成后再删除。")
            row = connection.execute("""UPDATE projects
                SET deleted_at = clock_timestamp(), deleted_by = %s, revision = revision + 1, updated_at = clock_timestamp()
                WHERE project_id = %s AND deleted_at IS NULL RETURNING project_id""",
                                     (actor_id, project_id)).fetchone()
            if row is None:
                raise NotFound("Resource unavailable.")
            self._audit(connection, "project.deleted", actor_id=actor_id, project_id=project_id)

    @staticmethod
    def _run(connection, project_id, run_id):
        row = connection.execute(_RUN + " WHERE r.project_id = %s AND r.run_id = %s", (project_id, run_id)).fetchone()
        if row is None:
            raise NotFound("Resource unavailable.")
        return row

    def list_runs(self, actor_id, project_id):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id)
            return connection.execute(_RUN + " WHERE r.project_id = %s ORDER BY r.created_at, r.run_id", (project_id,)).fetchall()

    def get_run(self, actor_id, project_id, run_id):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id)
            return self._run(connection, project_id, run_id)

    def state_ref(self, run_id):
        with self._transaction() as connection:
            row = connection.execute(_RUN + " WHERE r.run_id = %s", (run_id,)).fetchone()
            if row is None:
                raise NotFound("Resource unavailable.")
            return row["state_ref"]

    def semi_finished_cost_records(self, actor_id, project_id, run_id):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id)
            self._run(connection, project_id, run_id)
            sdk = connection.execute(
                "SELECT settled_usd FROM sdk_budget_reservations WHERE run_id = %s", (run_id,)
            ).fetchone()
            ocr = connection.execute("""SELECT call_id, node_attempt_id, estimated_upper_usd, transport_status
                FROM provider_call_attempts WHERE run_id = %s AND call_kind = 'ocr'
                AND simulated IS FALSE AND transport_started_at IS NOT NULL""", (run_id,)).fetchall()
            classified = connection.execute("""SELECT known_usage_cost_estimate_usd, settlement_status
                FROM provider_call_attempts WHERE run_id = %s AND call_kind = 'model'
                AND simulated IS FALSE AND transport_started_at IS NOT NULL""", (run_id,)).fetchall()
            return sdk, ocr, classified

    def tender_ocr_origin(self, claim, run_id, call_id):
        """Locate the sealed journal of a completed real OCR dispatch in this project."""
        with self._transaction() as connection:
            self._fence(connection, claim)
            origin = connection.execute(_RUN + " WHERE r.run_id = %s AND r.project_id = %s",
                (run_id, claim.project_id)).fetchone()
            if origin is None:
                return None
            if origin["status"] not in {"succeeded", "failed", "paused_debug"}:
                return origin["state_ref"], None, None
            transport = connection.execute("""SELECT n.fencing_token
                FROM provider_call_attempts p JOIN node_attempts n
                ON n.run_id = p.run_id AND n.attempt_id = p.node_attempt_id
                WHERE p.run_id = %s AND p.call_id = %s AND p.call_attempt = 1
                AND p.call_kind = 'ocr' AND p.simulated = false AND n.node_key = 'N1'
                AND p.transport_status = 'response_received'""", (run_id, call_id)).fetchone()
            if transport is None:
                return origin["state_ref"], None, None
            freeze = connection.execute("""SELECT current.artifact_run_id, current.reused_from_run_id,
                    current.node_version, current.input_hash, current.output_hash,
                    jsonb_build_object('artifact_id', a.artifact_id, 'path', a.path, 'sha256', a.sha256,
                                       'size_bytes', a.size_bytes, 'media_type', a.media_type) AS output_ref
                FROM node_checkpoints current JOIN artifacts a USING (artifact_id, project_id)
                JOIN node_checkpoints original ON original.project_id = current.project_id
                     AND original.run_id = current.artifact_run_id AND original.node_key = 'N0'
                     AND original.artifact_id = current.artifact_id AND original.reused_from_run_id IS NULL
                WHERE current.project_id = %s AND current.run_id = %s AND current.node_key = 'N0'""",
                (claim.project_id, run_id)).fetchone()
            return origin["state_ref"], transport["fencing_token"], (origin, freeze)

    @staticmethod
    def _replay(connection, actor_id, project_id, idempotency_key, request_hash):
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
            raise Conflict("An idempotency key is required.")
        key_hash = sha256(idempotency_key.encode()).hexdigest()
        _match(request_hash, _HASH)
        row = connection.execute("""SELECT result_run_id, request_hash FROM command_keys
                                    WHERE actor_id = %s AND project_id = %s AND key_hash = %s""",
                                 (actor_id, project_id, key_hash)).fetchone()
        if row and row["request_hash"] != request_hash:
            raise Conflict("The idempotency key belongs to a different command.")
        return key_hash, row["result_run_id"] if row else None

    def command_replay(self, actor_id, project_id, idempotency_key, request_hash):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, write=True)
            _, replay = self._replay(connection, actor_id, project_id, idempotency_key, request_hash)
            return self._run(connection, project_id, replay) if replay else None

    @staticmethod
    def _record_command(connection, actor_id, project_id, key_hash, request_hash, run_id):
        connection.execute("""INSERT INTO command_keys (actor_id, project_id, key_hash, request_hash, result_run_id)
                              VALUES (%s, %s, %s, %s, %s)""", (actor_id, project_id, key_hash, request_hash, run_id))

    @staticmethod
    def _locked_job(connection, project_id, run_id):
        row = connection.execute("SELECT * FROM jobs WHERE project_id = %s AND run_id = %s FOR UPDATE", (project_id, run_id)).fetchone()
        if row is None:
            raise NotFound("Resource unavailable.")
        return row

    @staticmethod
    def _register(connection, project_id, run_id, kind, reference):
        ref = _ref(reference)
        if ref["path"].split("/")[1] != run_id:
            raise Conflict("The artifact has a different owning run.")
        connection.execute("""INSERT INTO artifacts (artifact_id, project_id, run_id, kind, path, sha256, size_bytes, media_type)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (artifact_id) DO NOTHING""",
                           (ref["artifact_id"], project_id, run_id, kind, ref["path"], ref["sha256"], ref["size_bytes"], ref["media_type"]))
        row = connection.execute("""SELECT project_id, run_id, kind, artifact_id, path, sha256, size_bytes, media_type
                                     FROM artifacts WHERE artifact_id = %s""", (ref["artifact_id"],)).fetchone()
        if row != {**ref, "project_id": project_id, "run_id": run_id, "kind": kind}:
            raise Conflict("An immutable artifact reference has changed.")
        return ref["artifact_id"]

    def create_run(self, actor_id, project_id, idempotency_key, request_hash, *, state_ref=None, state=None,
                   pause_after=None, expected_revision=None, trace_id=None, span_id=None, stage_factory=None,
                   require_pre_writing=False, extra_input_ids=()):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, write=True)
            key_hash, replay = self._replay(connection, actor_id, project_id, idempotency_key, request_hash)
            if replay:
                return self._run(connection, project_id, replay)
            binder = None
            if stage_factory is not None:
                if state_ref is not None or state is not None:
                    raise Conflict("Supply either a stage factory or a staged run.")
                staged, binder = stage_factory(connection)
                state_ref, state = staged.state_ref, staged.state
            run_id = _match(state["run_id"], _IDENTITY)
            manifest = _manifest(state)
            cursor = _cursor(state, manifest)
            parent_id = _optional(state.get("parent_run_id"), _IDENTITY)
            fork_at = _optional(state.get("fork_from_node"), _TOKEN)
            config = state["execution_config"]
            pre_writing = parent_id is None and pause_after == "N3" and config.get("platform_pre_writing") is True
            if pause_after is not None and not pre_writing:
                self._project(connection, actor_id, project_id, write=True, admin=True)
            if (state["status"] != "queued" or state["execution_attempts"] or
                    (parent_id is None and (cursor != 0 or expected_revision is not None or fork_at is not None))):
                raise Conflict("A new run must start queued with a valid checkpoint prefix.")
            if parent_id is not None:
                parent = self._locked_job(connection, project_id, parent_id)
                _revision(parent["revision"], expected_revision)
                if cursor >= len(manifest) or cursor > parent["cursor"] or manifest[cursor]["key"] != fork_at:
                    raise Conflict("The selected fork prefix is unavailable.")
                reason = state.get("fork_reason")
                if reason in {"execution_budget_recovery", "render_reissue", "semi_finished_republish"}:
                    cutoff = RunBudget.from_dict(config["platform_budget"])
                    if cutoff.max_model_calls or cutoff.max_ocr_pages or cutoff.max_estimated_usd:
                        raise Conflict("This child requires a zero-dispatch budget.")
                if reason == "render_reissue" and (fork_at != "N6" or cursor != 6):
                    raise Conflict("The render reissue must reuse all six preceding checkpoints.")
                if reason == "execution_budget_recovery":
                    if (parent["status"] != "failed" or parent["error_code"] != "RUN_BUDGET_EXECUTION_SECONDS"
                            or parent["cursor"] != cursor or fork_at not in {"N4", "N5", "N6"}):
                        raise Conflict("The parent is no longer eligible for execution recovery.")
                    self._verify_recovery_units(connection, project_id, parent_id, state["nodes"][cursor])
            if require_pre_writing:
                if (parent_id is None or parent["status"] != "paused_debug" or parent["pause_after"] != "N3" or
                        parent["cursor"] != cursor or fork_at != "N4" or not self._run(connection, project_id, parent_id)["platform_pre_writing"]):
                    raise Conflict("The parent has not paused at the project-information checkpoint.")
            if extra_input_ids and (not require_pre_writing or binder is not None):
                raise Conflict("Extra project inputs require a pre-writing fork.")
            _pause_node(pause_after, manifest, cursor)
            initial = _ref(state["initial_input_ref"])
            if initial["sha256"] != _match(state["initial_input_hash"], _HASH):
                raise Conflict("The frozen input identity is inconsistent.")
            self._register(connection, project_id, run_id, "initial_input", initial)
            state_id = self._register(connection, project_id, run_id, "executor_state", _state_ref(state_ref, state))
            config_hash = _match(state["config_hash"], _HASH)
            if digest(config) != config_hash:
                raise Conflict("The frozen execution configuration identity is inconsistent.")
            budget = config.get("platform_budget")
            platform_budget = Jsonb(RunBudget.from_dict(budget).as_dict()) if budget is not None else None
            connection.execute("""INSERT INTO generation_runs (run_id, project_id, parent_run_id, fork_from_node, initial_input_artifact_id,
                                  initial_input_hash, config_hash, node_manifest, trace_id, span_id, platform_budget, platform_pre_writing,
                                  pipeline, backend)
                                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                               (run_id, project_id, parent_id, fork_at, initial["artifact_id"], initial["sha256"],
                                config_hash, Jsonb(manifest), _optional(trace_id, _IDENTITY),
                                _optional(span_id, r"[0-9a-f]{16}"), platform_budget, pre_writing,
                                config.get("pipeline", "automatic"), config.get("platform_model_backend")))
            connection.execute("""INSERT INTO jobs (job_id, project_id, run_id, status, cursor, state_revision, state_artifact_id, pause_after)
                                  VALUES (%s, %s, %s, 'queued', %s, %s, %s, %s)""",
                               (uuid4().hex, project_id, run_id, cursor, _number(state["revision"]), state_id, pause_after))
            self._checkpoints(connection, project_id, run_id, state, parent_id)
            if binder is not None:
                binder(connection, run_id)
            elif parent_id is not None:
                from .library_m3 import Library

                Library.inherit_run(connection, project_id, parent_id, run_id, extra_input_ids=extra_input_ids)
            self._record_command(connection, actor_id, project_id, key_hash, request_hash, run_id)
            self._audit(connection, "run.forked" if parent_id else "run.queued", actor_id=actor_id, project_id=project_id, run_id=run_id)
            return self._run(connection, project_id, run_id)

    @staticmethod
    def _verify_recovery_units(connection, project_id, parent_id, record):
        for unit_id, unit in record["units"].items():
            origin = _match(unit["reused_from_artifact_id"], _IDENTITY)
            source = connection.execute("""SELECT a.sha256, a.size_bytes, a.media_type, n.input_hash, n.output_hash
                FROM artifacts a JOIN node_attempts n ON n.run_id = a.run_id
                WHERE a.project_id = %s AND a.run_id = %s AND a.artifact_id = %s AND a.kind = 'checkpoint'
                  AND n.node_key = %s AND n.unit_id = %s AND n.attempt_id = %s AND n.status = 'succeeded'""",
                (project_id, parent_id, origin, record["key"], unit_id, unit["attempts"][-1]["attempt_id"])).fetchone()
            ref = _ref(unit["output_ref"])
            if (unit["status"] != "succeeded" or unit["reused_from_run_id"] != parent_id
                    or source != {**{field: ref[field] for field in ("sha256", "size_bytes", "media_type")},
                                  "input_hash": unit["input_hash"], "output_hash": unit["output_hash"]}):
                raise Conflict("A recovered unit does not match the parent's completed checkpoint.")

    def resume(self, actor_id, project_id, run_id, idempotency_key, request_hash, *, expected_revision, pause_after=None):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, write=True, admin=pause_after is not None)
            key_hash, replay = self._replay(connection, actor_id, project_id, idempotency_key, request_hash)
            if replay:
                return self._run(connection, project_id, replay)
            job = self._locked_job(connection, project_id, run_id)
            _revision(job["revision"], expected_revision)
            if job["status"] not in {"failed", "paused_debug", "retry_wait"}:
                raise Conflict("This run cannot be resumed in its current state.")
            if job["error_code"] == "RUN_BUDGET_PLATFORM_ESTIMATED_USD":
                raise Conflict("The shared provider budget has been exhausted.")
            if (job["error_code"] or "").startswith("RUN_BUDGET_"):
                raise Conflict("The frozen run budget is exhausted. Fork from the failed node to use a new budget.")
            run = self._run(connection, project_id, run_id)
            if run["platform_pre_writing"]:
                if job["status"] == "paused_debug" and job["pause_after"] == "N3":
                    raise Conflict("Submit or skip the project-information review to create the writing run.")
                if pause_after not in {None, "N3"}:
                    raise Conflict("The run is scheduled to pause at the project-information checkpoint.")
                pause_after = "N3"
            _pause_node(pause_after, run["node_manifest"], job["cursor"])
            connection.execute("""UPDATE jobs SET status = 'queued', pause_after = %s, auto_retry_count = 0,
                                  available_at = clock_timestamp(), error_code = NULL, revision = revision + 1,
                                  updated_at = clock_timestamp() WHERE job_id = %s""", (pause_after, job["job_id"]))
            self._record_command(connection, actor_id, project_id, key_hash, request_hash, run_id)
            self._audit(connection, "run.resumed", actor_id=actor_id, project_id=project_id, run_id=run_id)
            return self._run(connection, project_id, run_id)

    def cancel(self, actor_id, project_id, run_id, idempotency_key, request_hash, *, expected_revision):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, write=True)
            key_hash, replay = self._replay(connection, actor_id, project_id, idempotency_key, request_hash)
            if replay:
                return self._run(connection, project_id, replay)
            job = self._locked_job(connection, project_id, run_id)
            if job["status"] not in {"succeeded", "cancelled"} and job["cancel_requested_at"] is None:
                _revision(job["revision"], expected_revision)
                connection.execute("""UPDATE jobs SET status = %s, cancel_requested_at = clock_timestamp(),
                                      revision = revision + 1, updated_at = clock_timestamp() WHERE job_id = %s""",
                                   ("running" if job["status"] == "running" else "cancelled", job["job_id"]))
                self._audit(connection, "run.cancel_requested", actor_id=actor_id, project_id=project_id, run_id=run_id)
            self._record_command(connection, actor_id, project_id, key_hash, request_hash, run_id)
            return self._run(connection, project_id, run_id)

    @staticmethod
    def _close_attempt(connection, job, status, error_code=None):
        identity = (job["run_id"], job["fencing_token"])
        connection.execute("""UPDATE job_attempts SET status = %s, error_code = %s,
                              ended_at = LEAST(clock_timestamp(), %s::timestamptz)
                              WHERE run_id = %s AND fencing_token = %s AND status = 'running'""",
                           (status, error_code, job["lease_expires_at"], *identity))
        connection.execute("""UPDATE node_attempts SET status = 'interrupted', error_code = %s, ended_at = clock_timestamp()
                              WHERE run_id = %s AND fencing_token = %s AND status = 'running'""",
                           (error_code or "ATTEMPT_CLOSED", *identity))

    def _release(self, connection, job, status, *, error_code=None, delay=0):
        connection.execute("""UPDATE jobs SET status = %s, error_code = %s, worker_id = NULL, lease_expires_at = NULL,
                              revision = revision + 1, updated_at = clock_timestamp(),
                              available_at = clock_timestamp() + make_interval(secs => %s),
                              auto_retry_count = auto_retry_count + %s WHERE job_id = %s""",
                           (status, error_code, delay, int(status == "retry_wait"), job["job_id"]))
        self._close_attempt(connection, job, status, error_code)
        self._audit(connection, "run." + status, project_id=job["project_id"], run_id=job["run_id"], token=job["fencing_token"])

    def claim(self, worker_id, lease_seconds):
        _match(worker_id, _TOKEN)
        lease_seconds = self._lease_duration(lease_seconds)
        # Finish a bounded number of abandoned cancellations before returning.
        # Each iteration releases its row lock before selecting another job.
        for _ in range(8):
            with self._transaction() as connection:
                capacity = connection.execute("""SELECT capacity FROM platform_quota_limits
                    WHERE kind = 'active_run' FOR UPDATE""").fetchone()["capacity"]
                active = connection.execute("""SELECT count(*) AS n FROM jobs
                    WHERE status = 'running' AND lease_expires_at > clock_timestamp()""").fetchone()["n"]
                if active >= capacity:
                    return None
                job = connection.execute("""SELECT j.* FROM jobs j
                    WHERE (status IN ('queued', 'retry_wait') AND available_at <= clock_timestamp())
                       OR (status = 'running' AND lease_expires_at <= clock_timestamp())
                    ORDER BY CASE WHEN status = 'running' THEN lease_expires_at ELSE available_at END, created_at, job_id
                    FOR UPDATE OF j SKIP LOCKED LIMIT 1""").fetchone()
                if job is None:
                    return None
                if job["cancel_requested_at"] is not None:
                    self._release(connection, job, "cancelled", error_code="CANCEL_REQUESTED")
                    continue
                if job["status"] == "running":
                    self._close_attempt(connection, job, "lease_expired", "LEASE_EXPIRED")
                    self._audit(connection, "run.lease_expired", project_id=job["project_id"],
                                run_id=job["run_id"], token=job["fencing_token"])
                token = job["fencing_token"] + 1
                connection.execute("""UPDATE jobs SET status = 'running', worker_id = %s, fencing_token = %s,
                                      lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                                      error_code = NULL, revision = revision + 1, updated_at = clock_timestamp()
                                      WHERE job_id = %s""", (worker_id, token, lease_seconds, job["job_id"]))
                connection.execute("""INSERT INTO job_attempts (run_id, fencing_token, worker_id, status)
                                      VALUES (%s, %s, %s, 'running')""", (job["run_id"], token, worker_id))
                self._audit(connection, "run.claimed", project_id=job["project_id"], run_id=job["run_id"], token=token)
                run = self._run(connection, job["project_id"], job["run_id"])
                return Claim(job["job_id"], job["run_id"], job["project_id"], token, job["pause_after"],
                             run["state_ref"], run["trace_id"], run["span_id"])
        return None

    @staticmethod
    def _lease_duration(seconds):
        if not _interval(seconds):
            raise ValueError("Invalid lease duration.")
        return seconds

    @staticmethod
    def _fence(connection, claim, *, cancelling=False):
        job = connection.execute("""SELECT * FROM jobs WHERE job_id = %s AND run_id = %s AND project_id = %s
                                  FOR UPDATE""", (claim.job_id, claim.run_id, claim.project_id)).fetchone()
        now = connection.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if (job is None or job["status"] != "running" or job["fencing_token"] != claim.fencing_token
                or job["lease_expires_at"] <= now):
            raise LeaseLost("The worker no longer holds the job lease.")
        if job["cancel_requested_at"] is not None and not cancelling:
            raise CancelRequested("Cancellation was requested.")
        return job

    def heartbeat(self, claim, lease_seconds):
        seconds = self._lease_duration(lease_seconds)
        with self._transaction() as connection:
            connection.execute("SELECT capacity FROM platform_quota_limits WHERE kind = 'active_run' FOR SHARE")
            self._fence(connection, claim)
            connection.execute("UPDATE jobs SET lease_expires_at = clock_timestamp() + make_interval(secs => %s) WHERE job_id = %s",
                               (seconds, claim.job_id))

    def relinquish_cancelled(self, claim):
        with self._transaction() as connection:
            job = self._fence(connection, claim, cancelling=True)
            if job["cancel_requested_at"] is None:
                raise Conflict("Cancellation has not been requested.")
            self._release(connection, job, "cancelled", error_code="CANCEL_REQUESTED")

    @staticmethod
    def _remaining_execution(connection, job, budget):
        if budget is None:
            return math.inf
        elapsed = connection.execute("""SELECT COALESCE(sum(extract(epoch FROM
            (COALESCE(ended_at, clock_timestamp()) - started_at))), 0)::double precision AS seconds
            FROM job_attempts WHERE run_id = %s""", (job["run_id"],)).fetchone()["seconds"]
        remaining = budget.max_execution_seconds - elapsed
        if remaining <= 0:
            raise RunBudgetExceeded("RUN_BUDGET_EXECUTION_SECONDS")
        return remaining

    @staticmethod
    def _run_budget(connection, run_id):
        value = connection.execute("SELECT platform_budget FROM generation_runs WHERE run_id = %s",
                                   (run_id,)).fetchone()["platform_budget"]
        return RunBudget.from_dict(value) if value is not None else None

    def remaining_execution(self, claim):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            return self._remaining_execution(connection, job, self._run_budget(connection, claim.run_id))

    def check_provider_budget(self, claim, kind, estimated_upper_usd):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            budget = self._run_budget(connection, claim.run_id)
            if budget is None:
                return
            self._remaining_execution(connection, job, budget)
            used = connection.execute("""SELECT count(*) FILTER (WHERE call_kind = %s) AS calls,
                    COALESCE(sum(COALESCE(known_usage_cost_estimate_usd, estimated_upper_usd)), 0) AS costs
                    FROM provider_call_attempts WHERE run_id = %s""", (kind, claim.run_id)).fetchone()
            model = kind == "model"
            if used["calls"] >= (budget.max_model_calls if model else budget.max_ocr_pages):
                raise RunBudgetExceeded("RUN_BUDGET_MODEL_CALLS" if model else "RUN_BUDGET_OCR_PAGES")
            if used["costs"] + estimated_upper_usd > budget.max_estimated_usd:
                raise RunBudgetExceeded("RUN_BUDGET_ESTIMATED_USD")

    def start_provider_transport(self, claim, call_id, attempt, simulated):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            self._remaining_execution(connection, job, self._run_budget(connection, claim.run_id))
            if not simulated and self.provider_ceiling is not None:
                connection.execute("SELECT pg_advisory_xact_lock(1974162531, 3)")
            row = connection.execute("""UPDATE provider_call_attempts p
                SET transport_started_at = clock_timestamp(), simulated = %s
                FROM node_attempts n
                WHERE p.run_id = %s AND p.call_id = %s AND p.call_attempt = %s
                  AND n.run_id = p.run_id AND n.attempt_id = p.node_attempt_id AND n.fencing_token = %s
                  AND p.transport_started_at IS NULL RETURNING p.call_id""",
                                     (simulated, claim.run_id, call_id, attempt, claim.fencing_token)).fetchone()
            if row is None:
                raise Conflict("Provider dispatch requires one unstarted reservation under the current lease.")
            if not simulated and self.run_transport_ceiling is not None:
                if self._run_dispatched_usd(connection, claim.run_id) > self.run_transport_ceiling:
                    raise RunBudgetExceeded("RUN_BUDGET_ESTIMATED_USD")
            if not simulated and self.provider_ceiling is not None:
                self._check_provider_ceiling(connection)

    @staticmethod
    def _run_dispatched_usd(connection, run_id):
        return connection.execute("""SELECT
            (SELECT COALESCE(sum(COALESCE(known_usage_cost_estimate_usd, estimated_upper_usd)), 0)
             FROM provider_call_attempts WHERE run_id = %s AND simulated IS FALSE AND transport_started_at IS NOT NULL)
            + (SELECT COALESCE(sum(COALESCE(settled_usd, reserved_usd)), 0)
               FROM sdk_budget_reservations WHERE run_id = %s) AS usd""", (run_id, run_id)).fetchone()["usd"]

    def semi_finished_ocr_dispatched(self, claim, run_id, call_id):
        """Authenticate dispatch of an internal cache intent while holding the page lock."""
        with self._transaction() as connection:
            self._fence(connection, claim)
            return connection.execute("""SELECT EXISTS (SELECT 1 FROM provider_call_attempts p
                JOIN node_attempts n ON (n.run_id, n.attempt_id) = (p.run_id, p.node_attempt_id)
                WHERE p.run_id = %s AND p.call_id = %s AND p.call_attempt = 1 AND p.call_kind = 'ocr'
                  AND n.node_key = 'SEMI_FINISHED' AND p.transport_started_at IS NOT NULL) AS used""",
                (_match(run_id, _IDENTITY), _match(call_id, _IDENTITY))).fetchone()["used"]

    def semi_finished_ocr_recovery_origin(self, claim, run_id):
        """Read sealed same-project dispatch evidence under the new run's lease."""
        with self._transaction() as connection:
            self._fence(connection, claim)
            if run_id == claim.run_id:
                raise Conflict("The current run cannot be its own OCR origin.")
            return self._sealed_tender_ocr_origin(connection, claim.project_id, run_id)

    def _sealed_tender_ocr_origin(self, connection, project_id, run_id):
        origin = self._run(connection, project_id, _match(run_id, _IDENTITY))
        if (origin["status"] not in {"failed", "succeeded"} or origin["pipeline"] != "semi_finished_agent"
                or origin["backend"] != "deepseek"):
            raise Conflict("The OCR origin is not a sealed same-project formal run.")
        calls = connection.execute("""SELECT p.call_id, p.call_attempt, p.node_attempt_id, p.call_kind,
                    p.simulated, p.estimated_upper_usd, p.settlement_status, p.response_sha256,
                    p.transport_status, p.transport_started_at, p.transport_finished_at, n.node_key,
                    EXISTS (SELECT 1 FROM standalone_ocr_dispatches s WHERE s.call_id = p.call_id)
                        AS standalone_conflict
                FROM provider_call_attempts p JOIN node_attempts n ON (n.run_id, n.attempt_id) = (p.run_id, p.node_attempt_id)
                WHERE p.run_id = %s ORDER BY p.reserved_at, p.call_id""", (run_id,)).fetchall()
        return origin, calls

    @staticmethod
    def tender_ocr_purchase_history(connection, project_id):
        """Find only this project's real dispatches, including those whose disk intent went missing."""
        return connection.execute("""SELECT r.run_id, r.config_hash, j.status, s.artifact_id, s.path,
                s.sha256, s.size_bytes, s.media_type, array_agg(p.call_id) AS dispatched_calls
            FROM generation_runs r JOIN jobs j USING (project_id, run_id)
            JOIN artifacts s ON s.artifact_id = j.state_artifact_id
            JOIN provider_call_attempts p ON p.run_id = r.run_id
            WHERE r.project_id = %s AND r.pipeline = 'semi_finished_agent' AND r.backend = 'deepseek'
              AND p.call_kind = 'ocr' AND p.simulated IS FALSE AND p.transport_started_at IS NOT NULL
            GROUP BY r.run_id, j.status, s.artifact_id""",
            (project_id,)).fetchall()

    def _check_provider_ceiling(self, connection):
        used = connection.execute("""SELECT
            (SELECT COALESCE(sum(COALESCE(known_usage_cost_estimate_usd, estimated_upper_usd)), 0)
             FROM provider_call_attempts WHERE simulated IS FALSE AND transport_started_at IS NOT NULL)
            + (SELECT COALESCE(sum(estimated_upper_usd), 0) FROM standalone_ocr_dispatches)
            + (SELECT COALESCE(sum(COALESCE(settled_usd, reserved_usd)), 0) FROM sdk_budget_reservations) AS usd
            """).fetchone()["usd"]
        if used > self.provider_ceiling:
            raise RunBudgetExceeded("RUN_BUDGET_PLATFORM_ESTIMATED_USD")

    def reserve_sdk_budget(self, claim, amount):
        """Charge the whole isolated SDK ceiling before dispatch; retain it across lease loss."""
        with self._transaction() as connection:
            self._fence(connection, claim)
            run = self._run(connection, claim.project_id, claim.run_id)
            budget = RunBudget.from_dict(run["platform_budget"])
            if run["pipeline"] != "semi_finished_agent" or run["backend"] != "deepseek":
                raise Conflict("Only the live SDK pipeline may reserve a generation budget.")
            run_ceiling = budget.max_estimated_usd
            if self.run_transport_ceiling is not None:
                run_ceiling = min(run_ceiling, self.run_transport_ceiling)
            if amount <= 0 or amount > Decimal("2.50") or self._run_dispatched_usd(connection, claim.run_id) + amount > run_ceiling:
                raise RunBudgetExceeded("RUN_BUDGET_ESTIMATED_USD")
            connection.execute("SELECT pg_advisory_xact_lock(1974162531, 3)")
            inserted = connection.execute("""INSERT INTO sdk_budget_reservations (run_id, reserved_usd)
                VALUES (%s, %s) ON CONFLICT (run_id) DO NOTHING RETURNING run_id""", (claim.run_id, amount)).fetchone()
            if not inserted:
                raise Conflict("This run already holds an SDK reservation.")
            if self.provider_ceiling is not None:
                self._check_provider_ceiling(connection)

    def settle_sdk_budget(self, claim, amount):
        with self._transaction() as connection:
            self._fence(connection, claim)
            row = connection.execute("""UPDATE sdk_budget_reservations SET settled_usd = %s
                WHERE run_id = %s AND (settled_usd IS NULL OR settled_usd = %s)
                  AND %s BETWEEN 0 AND reserved_usd
                RETURNING run_id""", (amount, claim.run_id, amount, amount)).fetchone()
            if row is None:
                raise Conflict("SDK settlement does not match the active reservation.")

    def reserve_standalone_ocr(self, call_id: str, amount: Decimal):
        # Standalone ingestion uses a separate executor and has no generation run.
        # Hold the conservative page reserve even if the transport later fails.
        with self._transaction() as connection:
            if self.provider_ceiling is not None:
                connection.execute("SELECT pg_advisory_xact_lock(1974162531, 3)")
            connection.execute("""INSERT INTO standalone_ocr_dispatches (call_id, estimated_upper_usd)
                                  VALUES (%s, %s)""", (_match(call_id, _IDENTITY), amount))
            if self.provider_ceiling is not None:
                self._check_provider_ceiling(connection)

    def form_mapping_calls(self, claim, unit_id):
        with self._transaction() as connection:
            self._fence(connection, claim)
            return connection.execute("""SELECT p.call_id, p.call_attempt, p.node_attempt_id, p.unit_attempt_id,
                    p.transport_status, p.settlement_status, p.response_sha256,
                    u.status AS unit_status, u.error_code AS unit_error
                FROM provider_call_attempts p JOIN node_attempts u
                ON (u.run_id, u.attempt_id) = (p.run_id, p.unit_attempt_id)
                WHERE p.run_id = %s AND u.node_key = 'N3' AND u.unit_id = %s
                  AND p.call_kind = 'model' AND p.simulated IS FALSE AND p.transport_started_at IS NOT NULL
                ORDER BY p.transport_started_at LIMIT 2""", (claim.run_id, unit_id)).fetchall()

    def model_response_origins(self, claim, selected_run_id):
        """Read the chosen run and its ancestors under the current project's lease."""
        with self._transaction() as connection:
            self._fence(connection, claim)
            current = self._run(connection, claim.project_id, claim.run_id)
            roots = list(dict.fromkeys(_match(run, _IDENTITY) for run in (current["parent_run_id"], selected_run_id)
                                       if run is not None))
            if not roots:
                return [], []
            lineage = connection.execute("""WITH RECURSIVE lineage AS (
                    SELECT r.run_id, r.parent_run_id, 0 AS depth, roots.position FROM generation_runs r
                    JOIN unnest(%s::text[]) WITH ORDINALITY AS roots(run_id, position) ON roots.run_id = r.run_id
                    WHERE r.project_id = %s
                    UNION ALL
                    SELECT r.run_id, r.parent_run_id, l.depth + 1, l.position FROM generation_runs r
                    JOIN lineage l ON r.run_id = l.parent_run_id
                    WHERE r.project_id = %s AND l.depth < 63
                ) SELECT * FROM lineage ORDER BY position, depth""",
                (roots, claim.project_id, claim.project_id)).fetchall()
            if ({row["run_id"] for row in lineage if row["depth"] == 0} != set(roots)
                    or sum(row["parent_run_id"] is None for row in lineage) != len(roots)
                    or any(row["run_id"] == claim.run_id for row in lineage)):
                raise Conflict("Invalid model response source lineage.")
            runs = [self._run(connection, claim.project_id, run_id)
                    for run_id in dict.fromkeys(row["run_id"] for row in lineage)]
            calls = connection.execute("""SELECT p.*, n.node_key, n.node_version, n.fencing_token,
                    n.status AS node_status, n.trace_id AS node_trace_id, n.span_id AS node_span_id,
                    u.unit_id, u.node_version AS unit_version, u.parent_node_attempt_id,
                    u.status AS unit_status, u.input_hash AS unit_input_hash, u.output_hash AS unit_output_hash,
                    u.trace_id AS unit_trace_id, u.span_id AS unit_span_id, j.status AS job_attempt_status,
                    j.trace_status AS job_trace_status
                FROM provider_call_attempts p
                JOIN node_attempts n ON (n.run_id, n.attempt_id) = (p.run_id, p.node_attempt_id)
                JOIN job_attempts j ON (j.run_id, j.fencing_token) = (n.run_id, n.fencing_token)
                LEFT JOIN node_attempts u ON (u.run_id, u.attempt_id) = (p.run_id, p.unit_attempt_id)
                WHERE p.run_id = ANY(%s) AND p.call_kind = 'model' AND n.node_key IN ('N2','N3','N4')""",
                ([row["run_id"] for row in runs],)).fetchall()
            return runs, calls

    def finish_provider_transport(self, claim, call_id, attempt, status):
        with self._transaction() as connection:
            self._fence(connection, claim, cancelling=True)
            connection.execute("""UPDATE provider_call_attempts p
                SET transport_finished_at = clock_timestamp(), transport_status = %s
                FROM node_attempts n
                WHERE p.run_id = %s AND p.call_id = %s AND p.call_attempt = %s
                  AND n.run_id = p.run_id AND n.attempt_id = p.node_attempt_id AND n.fencing_token = %s
                  AND p.transport_started_at IS NOT NULL AND p.transport_finished_at IS NULL""",
                               (status, claim.run_id, call_id, attempt, claim.fencing_token))

    def _checkpoints(self, connection, project_id, run_id, state, parent_id):
        expected = state["initial_input_hash"]
        for index, record in enumerate(state["nodes"][:state["cursor"]]):
            input_hash = _match(record["input_hash"], _HASH)
            output_hash = _match(record["output_hash"], _HASH)
            ref = _ref(record["output_ref"])
            origin = ref["path"].split("/")[1]
            reused = record.get("reused_from_run_id")
            key, version = record["key"], record["version"]
            if input_hash != expected:
                raise Conflict("The checkpoint does not bind the prior output.")
            expected = output_hash
            if reused is None:
                self._register(connection, project_id, run_id, "checkpoint", ref)
                trace = record["attempts"][-1]
            else:
                source = connection.execute("""SELECT c.node_index, c.node_version, c.input_hash, c.output_hash,
                        c.artifact_id, c.artifact_run_id, c.trace_id, c.span_id, a.path, a.sha256, a.size_bytes, a.media_type
                    FROM node_checkpoints c JOIN artifacts a ON a.artifact_id = c.artifact_id
                    WHERE c.run_id = %s AND c.project_id = %s AND c.node_key = %s""", (parent_id, project_id, key)).fetchone()
                if (parent_id != reused or source is None or record.get("reused_from_artifact_id") != ref["artifact_id"] or
                        source != {**ref, "artifact_run_id": origin, "node_index": index, "node_version": version,
                                   "input_hash": input_hash, "output_hash": output_hash,
                                   "trace_id": record["reused_trace"].get("trace_id"), "span_id": record["reused_trace"].get("span_id")}):
                    raise Conflict("The fork does not reuse the parent's exact checkpoint.")
                trace = source
            trace_id = _optional(trace.get("trace_id"), _IDENTITY)
            span_id = _optional(trace.get("span_id"), r"[0-9a-f]{16}")
            fields = (index, version, input_hash, output_hash, origin, ref["artifact_id"], reused, trace_id, span_id)
            row = connection.execute("""SELECT node_index, node_version, input_hash, output_hash, artifact_run_id,
                                         artifact_id, reused_from_run_id, trace_id, span_id
                                         FROM node_checkpoints WHERE run_id = %s AND node_key = %s""", (run_id, key)).fetchone()
            if row is None:
                connection.execute("""INSERT INTO node_checkpoints (project_id, run_id, node_key, node_index, node_version,
                                      input_hash, output_hash, artifact_run_id, artifact_id, reused_from_run_id, trace_id, span_id)
                                      VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                                   (project_id, run_id, key, *fields))
            elif tuple(row.values()) != fields:
                raise Conflict("A successful node checkpoint is immutable.")

    @staticmethod
    def _execution_attempt(connection, job, state):
        attempts = state["execution_attempts"]
        mappings = {row["executor_attempt_id"]: row["fencing_token"] for row in connection.execute(
            "SELECT executor_attempt_id, fencing_token FROM job_attempts WHERE run_id = %s AND executor_attempt_id IS NOT NULL",
            (job["run_id"],))}
        if not attempts:
            return mappings
        attempt = attempts[-1]
        executor_id = _match(attempt["attempt_id"], _IDENTITY)
        token = mappings.get(executor_id)
        if token is None:
            token = job["fencing_token"]
            mappings[executor_id] = token
        # A recovery can reconcile an already-written terminal checkpoint
        # without a new local execution. Never rebind its previous attempt.
        if token == job["fencing_token"]:
            row = connection.execute("""UPDATE job_attempts SET executor_attempt_id = %s, trace_id = %s, span_id = %s,
                                          trace_status = %s WHERE run_id = %s AND fencing_token = %s
                                          AND (executor_attempt_id IS NULL OR executor_attempt_id = %s) RETURNING run_id""",
                                       (executor_id, _optional(attempt.get("trace_id"), _IDENTITY),
                                        _optional(attempt.get("span_id"), r"[0-9a-f]{16}"), attempt.get("trace_status"),
                                        job["run_id"], token, executor_id)).fetchone()
            if row is None:
                raise Conflict("An executor attempt cannot change its lease identity.")
        return mappings

    @staticmethod
    def _node_attempt(connection, job, token, record, attempt, *, unit=None):
        attempt_id = _match(attempt["attempt_id"], _IDENTITY)
        duration = attempt.get("duration_ms")
        if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0):
            raise Conflict("Invalid node attempt duration.")
        row = connection.execute("""INSERT INTO node_attempts (run_id, attempt_id, fencing_token, node_key, node_version,
                parent_node_attempt_id, unit_id, status, started_at, ended_at, duration_ms, input_hash, output_hash, trace_id, span_id, error_code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, attempt_id) DO UPDATE SET status = EXCLUDED.status, ended_at = EXCLUDED.ended_at,
                duration_ms = EXCLUDED.duration_ms, output_hash = EXCLUDED.output_hash, trace_id = EXCLUDED.trace_id,
                span_id = EXCLUDED.span_id, error_code = EXCLUDED.error_code
            WHERE node_attempts.status = 'running' AND node_attempts.fencing_token = EXCLUDED.fencing_token
                  AND node_attempts.input_hash = EXCLUDED.input_hash RETURNING attempt_id""",
            (job["run_id"], attempt_id, token, record["key"], record["version"],
             _match(attempt["node_attempt_id"], _IDENTITY) if unit is not None else None, unit,
             attempt["status"], _timestamp(attempt["started_at"]), _timestamp(attempt["ended_at"]) if attempt.get("ended_at") else None,
             duration, _match(attempt["input_hash"], _HASH), _optional(attempt.get("output_hash"), _HASH),
             _optional(attempt.get("trace_id"), _IDENTITY), _optional(attempt.get("span_id"), r"[0-9a-f]{16}"),
             _optional(attempt.get("error_code"), r"[A-Z0-9_]{1,80}"))).fetchone()
        return row is not None

    def _attempts(self, connection, job, state):
        mapping = self._execution_attempt(connection, job, state)
        project_id, run_id = job["project_id"], job["run_id"]
        existing_artifacts = {
            row["artifact_id"]: row
            for row in connection.execute(
                """SELECT project_id, run_id, kind, artifact_id, path, sha256, size_bytes, media_type
                   FROM artifacts WHERE run_id = %s""",
                (run_id,),
            )
        }
        terminal_attempts = {
            row["attempt_id"]
            for row in connection.execute(
                "SELECT attempt_id FROM node_attempts WHERE run_id = %s AND status <> 'running'",
                (run_id,),
            )
        }

        def register_cached(kind, reference):
            ref = _ref(reference)
            expected = {**ref, "project_id": project_id, "run_id": run_id, "kind": kind}
            if existing_artifacts.get(ref["artifact_id"]) == expected:
                return ref["artifact_id"]
            aid = self._register(connection, project_id, run_id, kind, reference)
            existing_artifacts[aid] = expected
            return aid

        for record in state["nodes"]:
            if record.get("reused_from_run_id"):
                continue
            node_tokens = {}
            for attempt in record["attempts"]:
                token = mapping[attempt["job_attempt_id"]]
                node_tokens[attempt["attempt_id"]] = token
                if token != job["fencing_token"]:
                    continue
                if attempt["attempt_id"] not in terminal_attempts:
                    self._node_attempt(connection, job, token, record, attempt)
                    if attempt["status"] != "running":
                        terminal_attempts.add(attempt["attempt_id"])
                for capture in attempt.get("captures", []):
                    if capture.get("ref") is not None:
                        register_cached("capture", capture["ref"])
            for unit_id, unit in record["units"].items():
                _match(unit_id, _TOKEN)
                register_cached("unit_input", unit["input_ref"])
                if unit["status"] == "succeeded":
                    register_cached("checkpoint", unit["output_ref"])
                if unit.get("reused_from_run_id") == state.get("parent_run_id") and unit.get("reused_from_run_id"):
                    # A recovery copied the authenticated checkpoint bytes.
                    # Its execution attempt still belongs to the original run.
                    continue
                for attempt in unit["attempts"]:
                    token = node_tokens[attempt["node_attempt_id"]]
                    if token == job["fencing_token"] and attempt["attempt_id"] not in terminal_attempts:
                        self._node_attempt(connection, job, token, record, attempt, unit=unit_id)
                        if attempt["status"] != "running":
                            terminal_attempts.add(attempt["attempt_id"])

    @staticmethod
    def _ledger(connection, run_id, state):
        budget = state.get("call_budget", {})
        call_budget_summary(budget)
        reservations = budget.get("reservations", [])
        if not reservations:
            return
        settled = {
            (row["call_id"], row["call_attempt"])
            for row in connection.execute(
                """SELECT call_id, call_attempt FROM provider_call_attempts
                   WHERE run_id = %s AND settlement_status <> 'reserved_unknown_actual_cost'""",
                (run_id,),
            )
        }
        for item in reservations:
            key = (item["call_id"], item["call_attempt"])
            if key in settled:
                continue
            usage = item.get("usage", {})
            connection.execute("""INSERT INTO provider_call_attempts (run_id, call_id, call_attempt, node_attempt_id, unit_attempt_id,
                    reserved_at, estimated_upper_usd, settlement_status, known_usage_cost_estimate_usd,
                    input_tokens, output_tokens, total_tokens, response_sha256, call_kind)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, call_id, call_attempt) DO UPDATE SET settlement_status = EXCLUDED.settlement_status,
                    known_usage_cost_estimate_usd = EXCLUDED.known_usage_cost_estimate_usd, input_tokens = EXCLUDED.input_tokens,
                    output_tokens = EXCLUDED.output_tokens, total_tokens = EXCLUDED.total_tokens, response_sha256 = EXCLUDED.response_sha256
                WHERE provider_call_attempts.settlement_status = 'reserved_unknown_actual_cost'
                    AND provider_call_attempts.node_attempt_id = EXCLUDED.node_attempt_id
                    AND provider_call_attempts.estimated_upper_usd = EXCLUDED.estimated_upper_usd
                    AND provider_call_attempts.call_kind = EXCLUDED.call_kind""",
                (run_id, item["call_id"], item["call_attempt"], item["node_attempt_id"], item.get("unit_attempt_id"),
                 _timestamp(item["reserved_at"]), Decimal(item["estimated_upper_usd"]),
                 item.get("settlement_status", "reserved_unknown_actual_cost"), item.get("known_usage_cost_estimate_usd"),
                 usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"), item.get("response_sha256"),
                 item.get("call_kind", "model")))

    def _persist(self, connection, job, state_ref, state, status):
        run = self._run(connection, job["project_id"], job["run_id"])
        if (state["status"] != status or state["run_id"] != job["run_id"] or
                state["config_hash"] != run["config_hash"] or state["initial_input_hash"] != run["initial_input_hash"] or
                digest(state["execution_config"]) != run["config_hash"] or
                state.get("parent_run_id") != run["parent_run_id"] or state.get("fork_from_node") != run["fork_from_node"] or
                _manifest(state) != run["node_manifest"]):
            raise Conflict("Executor state does not match the frozen run.")
        cursor = _cursor(state, run["node_manifest"])
        revision = _number(state["revision"])
        if revision <= job["state_revision"] or cursor < job["cursor"]:
            raise Conflict("Executor progress cannot rewind or replace a snapshot.")
        if run["platform_budget"] is not None and (cursor > job["cursor"] or status in {"succeeded", "paused_debug"}):
            self._remaining_execution(connection, job, RunBudget.from_dict(run["platform_budget"]))
        if status == "succeeded" and cursor != len(run["node_manifest"]):
            raise Conflict("All frozen nodes must succeed before publication.")
        if status == "paused_debug" and (cursor == 0 or run["node_manifest"][cursor - 1]["key"] != job["pause_after"]):
            raise Conflict("The pause does not match the requested checkpoint.")
        state_id = self._register(connection, job["project_id"], job["run_id"], "executor_state", _state_ref(state_ref, state))
        self._attempts(connection, job, state)
        self._checkpoints(connection, job["project_id"], job["run_id"], state, run["parent_run_id"])
        self._ledger(connection, job["run_id"], state)
        connection.execute("""UPDATE jobs SET state_artifact_id = %s, state_revision = %s, cursor = %s,
                              revision = revision + 1, updated_at = clock_timestamp() WHERE job_id = %s""",
                           (state_id, revision, cursor, job["job_id"]))

    def checkpoint(self, claim, state_ref, state):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            self._persist(connection, job, state_ref, state, "running")

    def pause(self, claim, state_ref, state):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            self._persist(connection, job, state_ref, state, "paused_debug")
            self._release(connection, job, "paused_debug")

    def finish(self, claim, state_ref, state, results):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            required = result_roles(state["execution_config"].get("pipeline"))
            if not isinstance(results, dict) or set(results) != required or state.get("artifact_scope", "standard") != "standard":
                raise Conflict("Publication requires a complete standard result package.")
            refs = {role: _ref(reference) for role, reference in results.items()}
            if (len({ref["artifact_id"] for ref in refs.values()}) != len(required) or
                    any(ref["media_type"] != _DOCX_MEDIA_TYPE or ref["size_bytes"] == 0 for ref in refs.values())):
                raise Conflict("The result package contains an invalid Word reference.")
            self._persist(connection, job, state_ref, state, "succeeded")
            for role, reference in sorted(refs.items()):
                artifact_id = self._register(connection, claim.project_id, claim.run_id, "result", reference)
                connection.execute("INSERT INTO run_results (project_id, run_id, role, artifact_id) VALUES (%s, %s, %s, %s)",
                                   (claim.project_id, claim.run_id, role, artifact_id))
            self._release(connection, job, "succeeded")

    def fail(self, claim, error_code, *, state_ref=None, state=None, retry_delay_seconds=None):
        with self._transaction() as connection:
            job = self._fence(connection, claim)
            _match(error_code, r"[A-Z0-9_]{1,80}")
            if (state_ref is None) != (state is None):
                raise Conflict("A failed snapshot must include its artifact reference.")
            if state is not None:
                self._persist(connection, job, state_ref, state, "failed")
            retry = retry_delay_seconds is not None and job["auto_retry_count"] < _MAX_AUTO_RETRIES
            delay = _interval(retry_delay_seconds) if retry_delay_seconds is not None else 0
            self._release(connection, job, "retry_wait" if retry else "failed", error_code=error_code, delay=delay)

    _RESULT_SELECT = """SELECT a.artifact_id, a.path, a.sha256, a.size_bytes, a.media_type, x.role, r.pipeline
                        FROM run_results x JOIN artifacts a USING (artifact_id)
                        JOIN jobs j ON j.project_id = x.project_id AND j.run_id = x.run_id
                        JOIN generation_runs r ON r.project_id = x.project_id AND r.run_id = x.run_id
                        WHERE j.status = 'succeeded' AND x.project_id = %s AND x.run_id = %s"""
    _DIAGNOSTIC_SELECT = """SELECT a.artifact_id, a.path, a.sha256, a.size_bytes, a.media_type, a.kind AS role
                            FROM artifacts a WHERE a.project_id = %s AND a.run_id = %s
                            AND a.kind IN ('capture', 'checkpoint', 'initial_input', 'unit_input')"""

    def list_artifacts(self, actor_id, project_id, run_id, *, diagnostic=False):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, admin=diagnostic)
            self._run(connection, project_id, run_id)
            query = self._DIAGNOSTIC_SELECT if diagnostic else self._RESULT_SELECT
            rows = connection.execute(query + " ORDER BY role, a.artifact_id", (project_id, run_id)).fetchall()
            if diagnostic:
                self._audit(connection, "diagnostics.listed", actor_id=actor_id, project_id=project_id, run_id=run_id)
            return rows

    def get_artifact(self, actor_id, project_id, run_id, artifact_id, *, diagnostic=False):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, admin=diagnostic)
            query = self._DIAGNOSTIC_SELECT if diagnostic else self._RESULT_SELECT
            row = connection.execute(query + " AND a.artifact_id = %s", (project_id, run_id, artifact_id)).fetchone()
            if row is None:
                raise NotFound("Resource unavailable.")
            if diagnostic:
                self._audit(connection, "diagnostics.downloaded", actor_id=actor_id, project_id=project_id, run_id=run_id)
            return row

    def get_diagnostics(self, actor_id, project_id, run_id):
        with self._transaction() as connection:
            self._project(connection, actor_id, project_id, admin=True)
            self._run(connection, project_id, run_id)
            tables = {"job_attempts": "fencing_token", "node_attempts": "started_at, attempt_id",
                      "node_checkpoints": "node_index", "provider_call_attempts": "reserved_at, call_id, call_attempt"}
            result = {table: connection.execute(f"SELECT * FROM {table} WHERE run_id = %s ORDER BY {order}", (run_id,)).fetchall()
                      for table, order in tables.items()}
            self._audit(connection, "diagnostics.viewed", actor_id=actor_id, project_id=project_id, run_id=run_id)
            return result

    # -----------------------------------------------------------------------
    # Superadmin: User Management & Audit Log Queries
    # -----------------------------------------------------------------------

    @staticmethod
    def _require_superadmin(connection, actor_id: str, *, lock: bool = False) -> dict:
        actor = Database._actor(connection, actor_id, lock=lock)
        if actor["role"] != "superadmin":
            raise NotFound("Resource unavailable.")
        return actor

    def list_users_admin(self, actor_id: str) -> dict:
        with self._transaction() as connection:
            self._require_superadmin(connection, actor_id)
            rows = connection.execute(
                """SELECT u.user_id, u.username, COALESCE(u.display_name, '') AS display_name,
                          u.role, u.active, u.created_at, u.updated_at,
                          u.last_login_at, u.last_login_ip, u.password_changed_at,
                          COALESCE(proj.project_count, 0) AS project_count,
                          COALESCE(runs.run_count, 0) AS run_count,
                          act.last_activity_at
                     FROM users u
                     LEFT JOIN LATERAL (
                         SELECT count(*)::int AS project_count
                           FROM projects p
                          WHERE p.owner_user_id = u.user_id AND p.deleted_at IS NULL
                     ) proj ON true
                     LEFT JOIN LATERAL (
                         SELECT count(*)::int AS run_count
                           FROM generation_runs r
                           JOIN projects p ON p.project_id = r.project_id
                          WHERE p.owner_user_id = u.user_id AND p.deleted_at IS NULL
                     ) runs ON true
                     LEFT JOIN LATERAL (
                         SELECT max(e.created_at) AS last_activity_at
                           FROM audit_events e
                          WHERE e.actor_id = u.user_id
                     ) act ON true
                    ORDER BY u.active DESC, (u.role = 'superadmin') DESC, u.created_at ASC, u.username ASC"""
            ).fetchall()
            summary = {
                "total": len(rows),
                "active_count": sum(1 for r in rows if r["active"]),
                "disabled_count": sum(1 for r in rows if not r["active"]),
                "superadmin_count": sum(1 for r in rows if r["role"] == "superadmin"),
                "member_count": sum(1 for r in rows if r["role"] == "member"),
            }
            return {"items": rows, "summary": summary}

    def create_user_admin(
        self,
        actor_id: str,
        *,
        username: str,
        password_hash: str,
        role: str = "member",
        display_name: str = "",
    ) -> dict:
        clean_display = (display_name or "").strip()[:80]
        with self._transaction() as connection:
            self._require_superadmin(connection, actor_id, lock=True)
            row = connection.execute(
                """INSERT INTO users (user_id, username, display_name, password_hash, role, active, password_changed_at)
                   VALUES (%s, %s, %s, %s, %s, true, clock_timestamp())
                   ON CONFLICT (username) DO NOTHING
                   RETURNING user_id, username, display_name, role, active, created_at, updated_at,
                             last_login_at, last_login_ip, password_changed_at""",
                (uuid4().hex, username, clean_display, password_hash, role),
            ).fetchone()
            if row is None:
                raise AdminUserConflict("username_taken", f"用户名「{username}」已存在，请更换其他用户名。")
            self._audit(
                connection,
                "admin.user.created",
                actor_id=actor_id,
                provenance={
                    "target_user_id": row["user_id"],
                    "target_username": row["username"],
                    "display_name": row["display_name"],
                    "role": row["role"],
                },
            )
            return {**row, "project_count": 0, "run_count": 0, "last_activity_at": None}

    def update_user_admin(
        self,
        actor_id: str,
        target_user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        active: bool | None = None,
    ) -> dict:
        with self._transaction() as connection:
            self._require_superadmin(connection, actor_id, lock=True)
            target = connection.execute(
                """SELECT user_id, username, COALESCE(display_name, '') AS display_name, role, active
                     FROM users
                    WHERE user_id = %s
                      FOR UPDATE""",
                (target_user_id,),
            ).fetchone()
            if target is None:
                raise NotFound("目标用户不存在。")

            next_display = target["display_name"] if display_name is None else display_name.strip()[:80]
            next_role = target["role"] if role is None else role
            next_active = target["active"] if active is None else bool(active)

            if target_user_id == actor_id and not next_active:
                raise AdminUserConflict("cannot_disable_self", "不能停用当前正在登录的管理员账号。")

            was_active_superadmin = target["role"] == "superadmin" and target["active"]
            remains_active_superadmin = next_role == "superadmin" and next_active
            if was_active_superadmin and not remains_active_superadmin:
                other_admins = connection.execute(
                    """SELECT count(*)::int AS n
                         FROM users
                        WHERE role = 'superadmin' AND active AND user_id <> %s""",
                    (target_user_id,),
                ).fetchone()["n"]
                if other_admins <= 0:
                    raise AdminUserConflict(
                        "last_superadmin_required",
                        "系统至少需要保留 1 位启用中的超级管理员，不能停用或降级最后一位管理员。",
                    )

            changes: dict[str, object] = {}
            if next_display != target["display_name"]:
                changes["display_name"] = {"from": target["display_name"], "to": next_display}
            if next_role != target["role"]:
                changes["role"] = {"from": target["role"], "to": next_role}
            if next_active != target["active"]:
                changes["active"] = {"from": target["active"], "to": next_active}

            row = connection.execute(
                """UPDATE users
                      SET display_name = %s,
                          role = %s,
                          active = %s,
                          updated_at = clock_timestamp()
                    WHERE user_id = %s
                    RETURNING user_id, username, display_name, role, active, created_at, updated_at,
                              last_login_at, last_login_ip, password_changed_at""",
                (next_display, next_role, next_active, target_user_id),
            ).fetchone()

            if changes:
                if "active" in changes and len(changes) == 1:
                    action = "admin.user.enabled" if next_active else "admin.user.disabled"
                else:
                    action = "admin.user.updated"
                self._audit(
                    connection,
                    action,
                    actor_id=actor_id,
                    provenance={
                        "target_user_id": row["user_id"],
                        "target_username": row["username"],
                        "changes": changes,
                    },
                )
            proj_count = connection.execute(
                "SELECT count(*)::int AS n FROM projects WHERE owner_user_id = %s AND deleted_at IS NULL",
                (target_user_id,),
            ).fetchone()["n"]
            run_count = connection.execute(
                """SELECT count(*)::int AS n
                     FROM generation_runs r JOIN projects p ON p.project_id = r.project_id
                    WHERE p.owner_user_id = %s AND p.deleted_at IS NULL""",
                (target_user_id,),
            ).fetchone()["n"]
            last_act = connection.execute(
                "SELECT max(created_at) AS ts FROM audit_events WHERE actor_id = %s",
                (target_user_id,),
            ).fetchone()["ts"]
            return {**row, "project_count": proj_count, "run_count": run_count, "last_activity_at": last_act}

    def reset_user_password_admin(self, actor_id: str, target_user_id: str, *, password_hash: str) -> dict:
        with self._transaction() as connection:
            self._require_superadmin(connection, actor_id, lock=True)
            row = connection.execute(
                """UPDATE users
                      SET password_hash = %s,
                          password_changed_at = clock_timestamp(),
                          updated_at = clock_timestamp()
                    WHERE user_id = %s
                    RETURNING user_id, username, COALESCE(display_name, '') AS display_name,
                              role, active, updated_at, password_changed_at""",
                (password_hash, target_user_id),
            ).fetchone()
            if row is None:
                raise NotFound("目标用户不存在。")
            self._audit(
                connection,
                "admin.user.password_reset",
                actor_id=actor_id,
                provenance={
                    "target_user_id": row["user_id"],
                    "target_username": row["username"],
                },
            )
            return row

    def list_audit_events_admin(
        self,
        actor_id: str,
        *,
        category: str | None = None,
        action: str | None = None,
        filter_actor_id: str | None = None,
        keyword: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        cat_prefixes: dict[str, tuple[str, ...]] = {
            "auth": ("auth.",),
            "admin": ("admin.", "diagnostics."),
            "project": ("project.",),
            "run": ("run.",),
            "audit_check": ("final_bid_audit.",),
            "library": ("company.profile", "company.material", "company.personnel", "company.archive"),
            "assistant": ("company.assistant.",),
        }
        bounded_limit = max(1, min(int(limit), 200))
        bounded_offset = max(0, int(offset))

        where_clauses: list[str] = ["TRUE"]
        params: list[object] = []

        if category and category in cat_prefixes:
            prefixes = cat_prefixes[category]
            or_parts = []
            for pfx in prefixes:
                or_parts.append("e.action LIKE %s")
                params.append(pfx + "%")
            where_clauses.append("(" + " OR ".join(or_parts) + ")")

        if action:
            where_clauses.append("e.action = %s")
            params.append(action.strip())

        if filter_actor_id:
            if filter_actor_id == "__system__":
                where_clauses.append("e.actor_id IS NULL")
            else:
                where_clauses.append("e.actor_id = %s")
                params.append(filter_actor_id)

        if date_from:
            where_clauses.append("e.created_at >= (%s::date)::timestamptz")
            params.append(date_from)
        if date_to:
            where_clauses.append("e.created_at < ((%s::date + 1))::timestamptz")
            params.append(date_to)

        if keyword and keyword.strip():
            kw = f"%{keyword.strip()}%"
            where_clauses.append(
                """(
                    e.action ILIKE %s
                    OR COALESCE(u.username, '') ILIKE %s
                    OR COALESCE(u.display_name, '') ILIKE %s
                    OR COALESCE(p.name, '') ILIKE %s
                    OR COALESCE(e.provenance::text, '') ILIKE %s
                )"""
            )
            params.extend([kw, kw, kw, kw, kw])

        where_sql = " AND ".join(where_clauses)

        with self._transaction() as connection:
            self._require_superadmin(connection, actor_id)
            total = connection.execute(
                f"""SELECT count(*)::int AS n
                      FROM audit_events e
                      LEFT JOIN users u ON u.user_id = e.actor_id
                      LEFT JOIN projects p ON p.project_id = e.project_id
                     WHERE {where_sql}""",
                tuple(params),
            ).fetchone()["n"]

            rows = connection.execute(
                f"""SELECT e.event_id, e.action, e.actor_id, e.project_id, e.run_id,
                           e.fencing_token, e.provenance, e.created_at,
                           u.username AS actor_username,
                           COALESCE(u.display_name, '') AS actor_display_name,
                           u.role AS actor_role,
                           p.name AS project_name
                      FROM audit_events e
                      LEFT JOIN users u ON u.user_id = e.actor_id
                      LEFT JOIN projects p ON p.project_id = e.project_id
                     WHERE {where_sql}
                     ORDER BY e.created_at DESC, e.event_id DESC
                     LIMIT %s OFFSET %s""",
                tuple([*params, bounded_limit, bounded_offset]),
            ).fetchall()

            stats = connection.execute(
                """SELECT
                       count(*)::int AS total_all,
                       count(*) FILTER (WHERE created_at >= date_trunc('day', clock_timestamp()))::int AS today_total,
                       count(*) FILTER (
                           WHERE action = 'auth.login_succeeded'
                             AND created_at >= date_trunc('day', clock_timestamp())
                       )::int AS today_logins,
                       count(*) FILTER (
                           WHERE action IN ('auth.login_failed', 'auth.login_rate_limited')
                             AND created_at >= date_trunc('day', clock_timestamp())
                       )::int AS today_login_failures,
                       count(*) FILTER (
                           WHERE created_at >= clock_timestamp() - INTERVAL '24 hours'
                       )::int AS last_24h_total
                     FROM audit_events"""
            ).fetchone()

            actors = connection.execute(
                """SELECT user_id, username, COALESCE(display_name, '') AS display_name, role, active
                     FROM users
                    ORDER BY active DESC, username ASC"""
            ).fetchall()

            return {
                "items": rows,
                "total": total,
                "limit": bounded_limit,
                "offset": bounded_offset,
                "stats": stats,
                "actors": actors,
            }
