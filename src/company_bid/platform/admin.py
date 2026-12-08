"""Local account provisioning and API process startup."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from .auth import canonical_username, new_password_hash
from .db import Conflict, Database


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Missing configuration: {name}")
    return value


def _create_user(db: Database, username: str, role: str) -> None:
    username = canonical_username(username)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("PASSWORD_MISMATCH")
    row = db.create_user(username, new_password_hash(password), role=role)
    print(row["user_id"])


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
    uvicorn.run(app, host=host, port=port, access_log=False, forwarded_allow_ips="127.0.0.1")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("migrate")
    provision = actions.add_parser("create-user")
    provision.add_argument("username")
    provision.add_argument("--role", choices=["member", "superadmin"], default="member")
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
    serve.add_argument("--plaintext-http", action="store_true", help="Allow the session cookie on loopback HTTP.")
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
            _create_user(db, args.username, args.role)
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
        if args.plaintext_http and args.host not in {"localhost", "127.0.0.1", "::1"}:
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
