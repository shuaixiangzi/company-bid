"""Run separate material-ingest jobs through the shared N1 reader."""

from __future__ import annotations

import io
import re
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from PIL import Image
from pypdf import PdfReader, PdfWriter

from ..evidence import _selected_png, prepare_evidence
from ..models import file_sha256
from ..ocr import DEEPSEEK_OCR_VERSION
from ..reading import READER_VERSION, ReadingFailure, read_documents
from ..runtime import Executor, NodeSpec, _safe_error
from ..tender_deepseek_ocr import create_deepseek_ocr
from .library_m3 import MaterialSelection, _register
from .quotas import standalone_slot


class IngestLeaseLost(RuntimeError):
    code = "MATERIAL_INGEST_LEASE_LOST"


def _claim(library, worker_id, lease_seconds):
    with library.db._transaction() as connection:
        expired = connection.execute(
            """UPDATE material_ingest_jobs SET status = 'failed', error_code = 'MATERIAL_INGEST_INTERRUPTED',
                   finished_at = clock_timestamp(), worker_id = NULL, lease_expires_at = NULL
               WHERE status = 'running' AND lease_expires_at <= clock_timestamp() RETURNING ingest_id""",
        ).fetchall()
        for _ in expired:
            library.db._audit(connection, "company.material_ingest_interrupted")
        job = connection.execute(
            """WITH picked AS (
                   SELECT ingest_id FROM material_ingest_jobs WHERE status = 'queued'
                   ORDER BY created_at, ingest_id FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE material_ingest_jobs j SET status = 'running', worker_id = %s,
                   started_at = clock_timestamp(), lease_expires_at = clock_timestamp() + make_interval(secs => %s)
               FROM picked WHERE j.ingest_id = picked.ingest_id RETURNING j.*""",
            (worker_id, lease_seconds),
        ).fetchone()
        if job is None:
            return None, bool(expired)
        material = library._material(connection, job["material_id"], job["material_version"])
        library.db._audit(connection, "company.material_ingest_running")
        return (job, material), True


@contextmanager
def _lease(library, job, seconds):
    done, lost = Event(), Event()
    lease_args = (job["ingest_id"], job["worker_id"])

    def renew():
        while not done.wait(seconds / 3):
            try:
                with library.db._transaction() as connection:
                    row = connection.execute(
                        """UPDATE material_ingest_jobs
                           SET lease_expires_at = clock_timestamp() + make_interval(secs => %s)
                           WHERE ingest_id = %s AND worker_id = %s AND status = 'running'
                             AND lease_expires_at > clock_timestamp() RETURNING ingest_id""",
                        (seconds, *lease_args),
                    ).fetchone()
                    if row is not None:
                        continue
            except Exception:
                pass
            lost.set()
            return

    def check():
        if lost.is_set():
            raise IngestLeaseLost()
        with library.db._transaction() as connection:
            active = connection.execute(
                """SELECT 1 FROM material_ingest_jobs WHERE ingest_id = %s AND worker_id = %s
                   AND status = 'running' AND lease_expires_at > clock_timestamp()""",
                lease_args,
            ).fetchone()
        if active is None:
            raise IngestLeaseLost()

    thread = Thread(target=renew, name="company-bid-material-ingest-heartbeat", daemon=True)
    thread.start()
    try:
        yield check
    finally:
        done.set()
        thread.join(timeout=seconds / 3)


def _finish(library, job, result, error_code, trace_id):
    reference = library.store.put_json(job["ingest_id"], "material-ingest-result", result)
    with library.db._transaction() as connection:
        current = connection.execute(
            """SELECT 1 FROM material_ingest_jobs WHERE ingest_id = %s AND worker_id = %s
               AND status = 'running' AND lease_expires_at > clock_timestamp() FOR UPDATE""",
            (job["ingest_id"], job["worker_id"]),
        ).fetchone()
        if current is None:
            raise IngestLeaseLost()
        artifact_id = _register(connection, "public_material", reference)
        status = "failed" if error_code else "succeeded"
        connection.execute(
            """UPDATE material_ingest_jobs SET status = %s, error_code = %s, result_artifact_id = %s,
                   trace_id = %s, finished_at = clock_timestamp(), worker_id = NULL, lease_expires_at = NULL
               WHERE ingest_id = %s""",
            (status, error_code, artifact_id, trace_id, job["ingest_id"]),
        )
        library.db._audit(connection, "company.material_ingest_" + status)


def _raster_pdf(images):
    writer = PdfWriter()
    total = 0
    for data in images:
        with Image.open(io.BytesIO(data)) as source, source.convert("RGB") as frame:
            page = io.BytesIO()
            frame.save(page, format="PDF", resolution=160, creationDate=None, modDate=None)
            total += page.tell()
            if total > 50 * 1024 * 1024:
                raise ReadingFailure("MATERIAL_RASTER_SCOPE_LIMIT")
            page.seek(0)
            writer.add_page(PdfReader(page).pages[0])
    target = io.BytesIO()
    writer.write(target)
    return target.getvalue()


def _read_scope(ctx, value):
    source, format = value["source"], value["format"]
    selection = MaterialSelection.model_validate(value["selection"] or {})
    original = Path(source["path"])
    transformed = selection.crop_box_normalized is not None or selection.rotate_clockwise != 0
    scope = {"original_source_id": source["source_id"], "original_sha256": source["sha256"],
             "original_format": format, "selection": selection.model_dump(mode="json"), "pages": []}
    if format in {"png", "jpeg"}:
        with Image.open(original) as image:
            raster, _ = _selected_png(image, selection)
        data = _raster_pdf([raster])
        scope["pages"] = [{"page": 1, "original_locator": "image/whole"}]
    elif format == "pdf" and not transformed:
        if not selection.pages:
            return source, scope
        with original.open("rb") as stream:
            reader = PdfReader(stream)
            if selection.pages == list(range(1, len(reader.pages) + 1)):
                return source, scope
            writer = PdfWriter()
            for index in selection.pages:
                writer.add_page(reader.pages[index - 1])
            target = io.BytesIO()
            writer.write(target)
            data = target.getvalue()
        scope["pages"] = [{"page": offset, "original_locator": f"pdf/page[{index}]"}
                          for offset, index in enumerate(selection.pages, 1)]
    elif format in {"pdf", "docx"} and value["selection"]:
        evidence = prepare_evidence(ctx, [source], [{
            "selection_id": "ingest-read-scope", "source_id": source["source_id"], "source_sha256": source["sha256"],
            "title": source["title"], "format": "pdf_pages" if format == "pdf" else "docx_images",
            "selection_reason": "超管在本版本指定的读取范围",
            **selection.model_dump(mode="json"),
        }], ctx.executor.store.root)
        data = _raster_pdf(ctx.read_artifact(page["image"]) for page in evidence["pages"])
        scope["pages"] = [{"page": offset, "original_locator": page["locator"],
                           "selected_image_sha256": page["image"]["sha256"]}
                          for offset, page in enumerate(evidence["pages"], 1)]
    elif format == "docx":
        return source, scope
    else:
        raise ReadingFailure("READING_SOURCE_FORMAT_UNSUPPORTED")
    if file_sha256(original) != source["sha256"]:
        raise ReadingFailure("READING_SOURCE_CHANGED_DURING_READ")
    artifact = ctx.store_bytes("selected-company-material.pdf", data, "application/pdf")
    scope["derived_source_sha256"] = artifact["sha256"]
    return {**source, "path": str(ctx.executor.store.resolve(artifact["path"])), "sha256": artifact["sha256"]}, scope


def _clean_candidate_token(raw: str) -> str:
    text = raw.strip()
    text = re.sub(r"^[#>*\-\s]+", "", text)
    text = text.replace("**", "").replace("__", "").strip()
    return text


def _candidate_fields(parsed, scope):
    candidates = []
    locations = {row["page"]: row["original_locator"] for row in scope["pages"]}
    for document in parsed["documents"]:
        for unit in document["units"]:
            for block in unit["blocks"]:
                pairs = []
                if block["kind"] == "table":
                    for row in block["rows"]:
                        if len(row) == 2:
                            pairs.append((row[0], row[1]))
                        elif len(row) == 4:
                            pairs.append((row[0], row[1]))
                            pairs.append((row[2], row[3]))
                elif block["kind"] == "paragraph":
                    for line in block["text"].splitlines():
                        cleaned_line = line.replace("**", "").replace("__", "")
                        if match := re.fullmatch(r"\s*[#>*\-\s]*([^：:]{1,32})\s*[：:]\s*(.{1,160})\s*", cleaned_line):
                            pairs.append(match.groups())
                for raw_label, raw_value in pairs:
                    label = _clean_candidate_token(raw_label)
                    value = _clean_candidate_token(raw_value)
                    if not 0 < len(label) <= 32 or not 0 < len(value) <= 160:
                        continue
                    candidates.append({"label": label, "value": value, "status": "pending_review",
                                       "origin": block["origin"], "source_sha256": scope["original_sha256"],
                                       "locator": locations.get(unit["page"], block["locator"]),
                                       "reading_locator": block["locator"]})
                    if len(candidates) >= 100:
                        return candidates
    return candidates


def process_ingest_once(library, worker_id, lease_seconds, ocr_options, bind_transports):
    claimed, worked = _claim(library, worker_id, lease_seconds)
    if claimed is None:
        return worked
    job, material = claimed
    result = {"schema_version": "m3.material_ingest.v1", "ingest_id": job["ingest_id"],
              "material_id": job["material_id"], "material_version": job["material_version"],
              "verification_status": "pending_review", "source_sha256": material["sha256"], "candidate_fields": []}
    trace_id = job["trace_id"]
    local_run = None
    error_code = None
    with _lease(library, job, lease_seconds) as check:
        try:
            source = {"source_id": f"library-{job['material_id']}-{job['material_version']}",
                      "title": material["name"], "role": "company_material", "kind": "company_material",
                      "path": str(library._checked_path(material)), "sha256": material["sha256"]}
            config = {"debug_capture": True, "pipeline": "material_ingest",
                      "reading": {"required_roles": ["company_material"], "ocr_roles": ["company_material"],
                                  "ocr_version": DEEPSEEK_OCR_VERSION}}
            enable_ocr = ocr_options is not None and bind_transports is not None
            if enable_ocr:
                config["ocr"] = ocr_options

            def read(ctx, value):
                check()
                scoped, scope = _read_scope(ctx, value)
                result["scope"] = scope
                ctx.capture("material-ingest-scope", scope)
                callback = create_deepseek_ocr(ctx, config["ocr"]) if enable_ocr else None

                def recognize(raw_request):
                    with standalone_slot(library.db, "ocr", check=check):
                        if getattr(executor.store, "ocr_transport", None) is None:
                            library.db.reserve_standalone_ocr(uuid4().hex, Decimal(config["ocr"]["reserve_usd_per_page"]))
                        return callback(raw_request)

                try:
                    parsed = read_documents(ctx, [scoped], ctx.execution_config["reading"],
                                            recognize if callback is not None else None)
                except ReadingFailure as exc:
                    if exc.result is not None:
                        result["coverage"] = exc.result["coverage"]
                    raise
                return {"scope": scope, "coverage": parsed["coverage"],
                        "candidate_fields": _candidate_fields(parsed, scope)}

            # Material intake holds its own namespace and never mutates
            # purchase intents or checkpoints of a generation run.
            executor = Executor(library.store.resolve("material-ingests"), [NodeSpec("N1", READER_VERSION, read)], config)
            if enable_ocr:
                bind_transports(executor.store)
            local_run = executor.create_run({"source": source, "format": material["format"],
                                             "selection": material["selection"]})
            try:
                state = executor.execute(local_run)
                if state["status"] == "succeeded":
                    result.update(executor.output(local_run, "N1"))
                else:
                    error_code = state.get("error_code") or "MATERIAL_INGEST_FAILED"
            finally:
                state = executor.store.read_state(local_run)
                if state["execution_attempts"]:
                    trace_id = state["execution_attempts"][-1].get("trace_id") or trace_id
                result["execution_id"] = local_run
        except IngestLeaseLost:
            return True
        except Exception as exc:
            error_code = _safe_error(exc)["error_code"]
            if getattr(exc, "code", "") == "source_integrity_failed":
                error_code = "MATERIAL_SOURCE_INTEGRITY_FAILED"
        try:
            result["status"] = "failed" if error_code else "succeeded"
            _finish(library, job, result, error_code, trace_id)
        except IngestLeaseLost:
            pass
    return True
