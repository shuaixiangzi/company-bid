"""Start an isolated loopback demo, exercise its HTTP workflow and shut down.

Pass --serve to keep the populated demo running until Ctrl+C. The demo creates
its own temporary database under a caller-supplied company_bid_m2_test cluster.
"""
import argparse
from contextlib import contextmanager
from getpass import getpass
from hashlib import sha256
from io import BytesIO
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import signal
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import unquote
from uuid import uuid4
from zipfile import ZipFile

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import uvicorn

from company_bid.platform.api import create_app
from company_bid.platform.auth import new_password_hash
from company_bid.platform.bulk_archive_ingest import bulk_archive_ingest
from company_bid.platform.db import Database
from company_bid.platform.engine import Engine
from company_bid.platform.library_m3 import Library
from company_bid.platform.worker import Worker


@contextmanager
def temporary_database(dsn):
    if not Database(dsn).database_name.startswith("company_bid_m2_test"):
        raise ValueError("Supply an isolated company_bid_m2_test cluster.")
    database = "company_bid_m2_test_demo_" + uuid4().hex
    name = sql.Identifier(database)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
        try:
            yield make_conninfo(dsn, dbname=database)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(name))


def generation_worker(dsn, root, stopped):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    db = Database(dsn)
    Worker(db, Engine(db, root, backend="offline"), "offline-demo", role="generation").run_forever(stop_event=stopped)


def seed_archive(db, root, actor_id):
    from PIL import Image, ImageDraw

    source = root / "synthetic-archive"
    for category, group, name, label in (
        ("performances", "合成业绩", "合同签章页", "Synthetic contract evidence"),
        ("personnel", "合成人员", "社保缴费证明", "Synthetic personnel evidence"),
    ):
        directory = source / category / group
        directory.mkdir(parents=True)
        page = Image.new("RGB", (450, 140), "white")
        ImageDraw.Draw(page).text((20, 50), label, fill="black")
        page.save(directory / (name + ".png"))
    bulk_archive_ingest(Library(db, root), actor_id, source, root / "synthetic-report")


@contextmanager
def local_service(dsn, root, port, password):
    db = Database(dsn)
    db.migrate()
    actor = db.create_user("demo", new_password_hash(password), "superadmin")
    seed_archive(db, root, actor["user_id"])
    app = create_app(db, Engine(db, root, backend="offline"), staging_root=root / "staging",
                     session_secret=secrets.token_hex(32), secure_cookies=False)
    ctx = multiprocessing.get_context("spawn")
    stopped = ctx.Event()
    worker = ctx.Process(target=generation_worker, args=(dsn, root, stopped))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        http = Thread(target=server.run, kwargs={"sockets": [sock]})
        worker.start()
        http.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                if not http.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("HTTP startup failed.")
                time.sleep(0.05)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}", worker
        finally:
            server.should_exit = True
            stopped.set()
            http.join(20)
            worker.join(30)
            if worker.is_alive():
                worker.terminate()
                worker.join()
                raise RuntimeError("Worker did not shut down within 30 seconds.")
            if http.is_alive() or worker.exitcode != 0:
                raise RuntimeError("The demo service did not shut down cleanly.")


def tender_pdf():
    from reportlab.pdfgen.canvas import Canvas

    buffer = BytesIO()
    pdf = Canvas(buffer, invariant=True)
    pdf.drawString(70, 760, "Offline demonstration - procurement for general services")
    pdf.drawString(70, 730, "Prepare an editable bid form. Leave price and signing date open.")
    pdf.save()
    return buffer.getvalue()


def exercise(client, password, worker):
    page = client.get("/app")
    page.raise_for_status()
    if "html" not in page.headers["content-type"] or 'id="app"' not in page.text:
        raise RuntimeError("The Vue application is missing from the configured dist directory.")
    client.post("/auth/login", json={"username": "demo", "password": password}).raise_for_status()
    archive = client.get("/company/archive-summary").raise_for_status().json()
    if archive["performances"]["total"] != 1 or archive["personnel"]["total"] != 1:
        raise RuntimeError("The uploaded company packages were not visible to the HTTP client.")
    project = client.post("/projects", json={"name": "离线商务演示"}).raise_for_status().json()["project_id"]
    base = f"/projects/{project}"
    original = tender_pdf()
    upload = client.post(base + "/inputs", data={"purpose": "tender"},
                         files={"file": ("demo.pdf", original, "application/pdf")}).raise_for_status().json()
    if upload["sha256"] != sha256(original).hexdigest():
        raise RuntimeError("Upload hash mismatch.")
    run = client.post(base + "/runs", headers={"Idempotency-Key": uuid4().hex}, json={
        "pipeline": "semi_finished_agent", "backend": "offline", "tender_input_id": upload["input_id"],
    }).raise_for_status().json()
    deadline = time.monotonic() + 90
    while True:
        detail = client.get(base + "/runs/" + run["run_id"]).raise_for_status().json()
        if detail["status"] == "succeeded":
            break
        if detail["status"] not in {"running", "queued"} or time.monotonic() >= deadline or not worker.is_alive():
            raise RuntimeError(f"Offline run ended with {detail['status']} / {detail.get('error_code')}.")
        time.sleep(0.15)
    summary = detail["semi_finished_summary"]
    files = {}
    for item in summary["files"]:
        download = client.get(item["download_url"]).raise_for_status()
        content = download.content
        with ZipFile(BytesIO(content)) as docx:
            valid = docx.testzip() is None and "word/document.xml" in docx.namelist()
        if (not valid or sha256(content).hexdigest() != item["sha256"] or len(content) != item["size_bytes"]
                or item["filename"] not in unquote(download.headers["Content-Disposition"])):
            raise RuntimeError("Published download identity mismatch.")
        files[item["filename"]] = item["sha256"]
    if set(files) != {"投标文件.docx", "待办与风险清单.docx"} or summary["guardrail_status"] != "passed":
        raise RuntimeError("Incomplete release.")
    return {"run_id": run["run_id"], "status": detail["status"], "app_http": page.status_code,
            "archive_groups": archive["total_groups"], "upload_sha256": upload["sha256"],
            "backend": detail["backend"], "summary": {k: v for k, v in summary.items() if k != "files"},
            "downloads_sha256": files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", type=Path, help="Controlled PostgreSQL DSN, defaults to COMPANY_BID_M2_TEST_DSN")
    parser.add_argument("--postgres-port", type=int, help="Override the port of the local test cluster")
    parser.add_argument("--port", type=int, default=0, help="Loopback HTTP port (default: allocated automatically)")
    parser.add_argument("--serve", action="store_true", help="Keep the demo online; sign in as demo")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    dsn = args.dsn_file.read_text(encoding="utf-8-sig").strip() if args.dsn_file else os.environ["COMPANY_BID_M2_TEST_DSN"]
    if args.postgres_port:
        dsn = make_conninfo(dsn, port=args.postgres_port)
    password = getpass("Choose a demo password (12-128 characters): ") if args.serve else secrets.token_urlsafe(32)
    with temporary_database(dsn) as isolated, TemporaryDirectory(prefix="bid-demo-") as temporary:
        with local_service(isolated, Path(temporary), args.port, password) as (url, worker):
            with httpx.Client(base_url=url, headers={"Origin": url}, trust_env=False, timeout=20) as client:
                report = exercise(client, password, worker)
            if args.serve:
                print(f"{url}/app  |  user: demo  |  Ctrl+C to stop", flush=True)
                try:
                    while worker.is_alive():
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    pass
    report["shutdown"] = "graceful"
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        args.report.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
