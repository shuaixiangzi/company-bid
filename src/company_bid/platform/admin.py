"""Local account provisioning and API process startup."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sqlite3
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from .auth import canonical_username, format_legacy_pbkdf2_hash, new_password_hash
from .db import Conflict, Database


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Missing configuration: {name}")
    return value


def _create_user(
    db: Database,
    username: str,
    role: str,
    *,
    display_name: str = "",
    password_env: str | None = None,
) -> None:
    username = canonical_username(username)
    if password_env:
        password = os.environ.get(password_env) or ""
        if not password:
            raise ValueError(f"Missing password env: {password_env}")
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Password: ")
            if password != getpass.getpass("Confirm password: "):
                raise ValueError("PASSWORD_MISMATCH")
    row = db.create_user(username, new_password_hash(password), role=role, display_name=display_name)
    print(row["user_id"])


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff\u3400-\u4dbf]", text))


def _sync_legacy_users(
    db: Database,
    sqlite_path: Path,
    *,
    pbkdf2_iterations: int | None = None,
    default_password_env: str | None = None,
    update_existing_hash: bool = False,
    dry_run: bool = False,
) -> dict:
    source = sqlite_path.resolve(strict=True)
    default_hash: str | None = None
    if default_password_env:
        raw_default = os.environ.get(default_password_env) or ""
        if not raw_default:
            raise ValueError(f"Missing password env: {default_password_env}")
        default_hash = new_password_hash(raw_default)
    uri = f"file:{source.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT username, password_hash, role, enabled FROM app_user ORDER BY created_at ASC, username ASC"
        ).fetchall()
    finally:
        conn.close()
    summary = {"source": str(source), "total": len(rows), "created": 0, "updated_hash": 0, "exists": 0, "items": []}
    for raw_username, raw_hash, raw_role, raw_enabled in rows:
        username = canonical_username(str(raw_username))
        role = "superadmin" if str(raw_role or "").strip().lower() in {"admin", "superadmin"} else "member"
        active = bool(raw_enabled)
        display_name = username if _has_cjk(username) else ("系统管理员" if username == "admin" else "")
        stored_hash = (
            default_hash
            if default_hash is not None
            else format_legacy_pbkdf2_hash(str(raw_hash or ""), iterations=pbkdf2_iterations)
        )
        if dry_run:
            summary["items"].append({"username": username, "role": role, "active": active, "status": "dry_run"})
            continue
        _, status = db.sync_legacy_user(
            username=username,
            password_hash=stored_hash,
            role=role,
            display_name=display_name,
            active=active,
            update_existing_hash=update_existing_hash,
        )
        if status in summary:
            summary[status] += 1
        summary["items"].append({"username": username, "role": role, "active": active, "status": status})
    return summary


def _trace_exporter():
    endpoint = os.environ.get("COMPANY_BID_M2_OTLP_TRACES_ENDPOINT")
    if not endpoint:
        return None
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"https", "http"} or not parsed.hostname
        or parsed.username is not None or parsed.query or parsed.fragment
    ):
        raise ValueError("INVALID_OTLP_TRACES_ENDPOINT")
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=endpoint, timeout=2)


def _serve(db: Database, host: str, port: int, *, plaintext_http: bool) -> None:
    import uvicorn

    from .api import create_app
    from .engine import Engine
    from .observe import PlatformObserver

    root = Path(_required("COMPANY_BID_M2_ROOT")).resolve()
    staging_root = Path(os.environ.get("COMPANY_BID_M2_STAGING_ROOT") or root / "staging")
    session_secret = _required("COMPANY_BID_M2_SESSION_SECRET").encode("utf-8")
    observer = PlatformObserver(root / "observability" / "api", exporter=_trace_exporter())
    app = create_app(
        db, Engine.from_environment(db, root), staging_root=staging_root, session_secret=session_secret,
        secure_cookies=not plaintext_http, observer=observer,
    )
    forwarded_allow_ips = os.environ.get("COMPANY_BID_FORWARDED_ALLOW_IPS", "127.0.0.1")
    uvicorn.run(app, host=host, port=port, access_log=False, forwarded_allow_ips=forwarded_allow_ips)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("migrate")
    provision = actions.add_parser("create-user")
    provision.add_argument("username")
    provision.add_argument("--role", choices=["member", "superadmin"], default="member")
    provision.add_argument("--display-name", default="")
    provision.add_argument("--password-env", default=None, help="Read initial password from an environment variable.")
    sync_legacy = actions.add_parser("sync-legacy-users", help="Idempotently import accounts from legacy tenderparse.db.")
    sync_legacy.add_argument("sqlite_path", type=Path)
    sync_legacy.add_argument("--pbkdf2-iterations", type=int, default=None)
    sync_legacy.add_argument("--default-password-env", default=None)
    sync_legacy.add_argument("--update-existing-hash", action="store_true")
    sync_legacy.add_argument("--dry-run", action="store_true")
    snapshots = actions.add_parser("import-company-snapshot")
    snapshots.add_argument("manifest", type=Path)
    snapshots.add_argument("--source-root", type=Path, required=True)
    snapshots.add_argument("--actor-id", required=True)
    grouped = actions.add_parser("import-company-materials")
    grouped.add_argument("manifest", type=Path)
    grouped.add_argument("--source-root", type=Path, required=True)
    grouped.add_argument("--actor-id", required=True)
    serve = actions.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--plaintext-http", action="store_true", help="Allow the session cookie on HTTP.")
    serve.add_argument("--allow-lan-http", action="store_true",
                       help="Explicitly allow --plaintext-http on a non-loopback intranet bind address.")
    health_cmd = actions.add_parser("archive-health", help="Print archive vector coverage, outbox and DashScope ledger.")
    health_cmd.add_argument("--recent-limit", type=int, default=20)
    drain_cmd = actions.add_parser("drain-archive-outbox", help="Drain pending/deferred archive index outbox items.")
    drain_cmd.add_argument("--limit", type=int, default=100)
    drain_cmd.add_argument("--retry-failed", action="store_true")
    drain_cmd.add_argument("--max-attempts", type=int, default=5)
    audit_cmd = actions.add_parser("audit-archive-integrity", help="Run low-priority SHA-256 disk integrity patrol.")
    audit_cmd.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    try:
        dsn = _required("COMPANY_BID_M2_DSN")
        db = Database(dsn)
        if args.action == "migrate":
            db.migrate()
            print("Platform schema is current.")
            return
        if args.action == "create-user":
            _create_user(db, args.username, args.role, display_name=args.display_name, password_env=args.password_env)
            return
        if args.action == "sync-legacy-users":
            result = _sync_legacy_users(
                db,
                args.sqlite_path,
                pbkdf2_iterations=args.pbkdf2_iterations,
                default_password_env=args.default_password_env,
                update_existing_hash=bool(args.update_existing_hash),
                dry_run=bool(args.dry_run),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if args.action in {"import-company-snapshot", "import-company-materials"}:
            from uuid import UUID
            from .library_import import import_grouped_materials
            from .library_m3 import Library, import_company_snapshot
            from .uploads import LibraryProblem

            library = Library(db, Path(_required("COMPANY_BID_M2_ROOT")))
            importer = import_company_snapshot if args.action == "import-company-snapshot" else import_grouped_materials
            try:
                result = importer(library, UUID(args.actor_id).hex, args.manifest, args.source_root)
            except LibraryProblem as problem:
                parser.exit(1, json.dumps({"error": problem.code, "message": problem.message}, ensure_ascii=False) + "\n")
            print(json.dumps(result, sort_keys=True))
            return
        if args.action == "archive-health":
            from .archive_retrieval import archive_retrieval_health

            with db._transaction() as conn:
                print(json.dumps(archive_retrieval_health(conn, recent_limit=args.recent_limit), ensure_ascii=False, indent=2))
            return
        if args.action == "drain-archive-outbox":
            from .archive_entities import drain_archive_index_outbox
            from .library_m3 import Library

            library = Library(db, Path(_required("COMPANY_BID_M2_ROOT")))
            with db._transaction() as conn:
                result = drain_archive_index_outbox(
                    conn,
                    library=library,
                    limit=args.limit,
                    retry_deferred=True,
                    retry_failed=bool(args.retry_failed),
                    max_attempts=args.max_attempts,
                )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return
        if args.action == "audit-archive-integrity":
            from .archive_entities import audit_archive_integrity
            from .library_m3 import Library

            library = Library(db, Path(_required("COMPANY_BID_M2_ROOT")))
            result = audit_archive_integrity(library, limit=args.limit)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        allow_lan_http = bool(getattr(args, "allow_lan_http", False)) or os.environ.get("COMPANY_BID_ALLOW_LAN_HTTP") == "1"
        if args.plaintext_http and not allow_lan_http and args.host not in {"localhost", "127.0.0.1", "::1"}:
            parser.error("--plaintext-http requires a loopback listen address.")
        _serve(db, args.host, args.port, plaintext_http=args.plaintext_http)
    except Conflict:
        message = "Account already exists." if args.action == "create-user" else "Platform schema verification failed."
        parser.exit(1, message + "\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "Stopped.\n")
    except Exception:
        parser.exit(1, "Platform startup failed. Check the platform environment and database.\n")


if __name__ == "__main__":
    main()
