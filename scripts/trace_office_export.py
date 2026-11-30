"""Render the three authenticated CLI publication files with Office and keep independent QA evidence."""

from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from pypdf import PdfReader

from company_bid.observability import Observer, utc_now
from company_bid.storage import LocalStore, atomic_json, digest


OFFICE_FILES = ("bid_docx", "issues_docx", "review_appendix_docx")
DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class OfficeQaError(RuntimeError):
    """A stable public error code with evidence left in the QA directory."""


def _require(condition, code):
    if not condition:
        raise OfficeQaError(code)


def _records(path):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def _publication(store, run_id):
    state = store.read_state(run_id)
    nodes = [node for node in state["nodes"] if node["key"] == "N6"]
    _require(state["status"] == "succeeded" and len(nodes) == 1, "QA_PUBLICATION_UNAVAILABLE")
    node, = nodes
    _require(node["status"] == "succeeded" and node["attempts"] and not node.get("reused_from_run_id"),
             "QA_LOCAL_N6_ATTEMPT_REQUIRED")
    attempt = node["attempts"][-1]
    ref = node["output_ref"]
    envelope = store.read_json(ref)
    data = envelope["data"]
    output_hash = node["output_hash"]
    attempt_id = attempt["attempt_id"]
    trace_id, span_id = attempt["trace_id"], attempt["span_id"]
    _require(attempt["status"] == "succeeded" and attempt["output_hash"] == output_hash
             and envelope["schema_version"] == "m1.checkpoint.v1" and envelope["run_id"] == run_id
             and envelope["node_key"] == "N6" and envelope["unit_id"] is None and envelope["node_attempt_id"] == attempt_id
             and envelope["input_hash"] == node["input_hash"] and envelope["producer_version"] == node["version"]
             and envelope["output_hash"] == output_hash == digest(data),
             "QA_PUBLICATION_CHECKPOINT_MISMATCH")
    _require(re.fullmatch(r"[a-f0-9]{32}", trace_id) and int(trace_id, 16)
             and re.fullmatch(r"[a-f0-9]{16}", span_id) and int(span_id, 16),
             "QA_PUBLICATION_SPAN_UNAVAILABLE")
    folder = store.run_dir(run_id)
    identity = {"trace_id": trace_id, "span_id": span_id}

    def same_span(row):
        return all(row.get(key) == value for key, value in identity.items())

    events = [row for row in _records(folder / "events.jsonl") if row.get("event") == "artifact.published"
              and row.get("artifact_id") == ref["artifact_id"] and same_span(row)]
    _require(len(events) == 1 and all(events[0].get(key) == value for key, value in {
        "run_id": run_id, "node_key": "N6", "node_attempt_id": attempt_id, "output_hash": output_hash
    }.items()), "QA_PUBLICATION_EVENT_UNVERIFIED")
    spans = [row for row in _records(folder / "spans.jsonl") if row.get("name") == "node.N6" and same_span(row)]
    _require(len(spans) == 1 and spans[0].get("status") in {"OK", "UNSET"}
             and all(spans[0].get("attributes", {}).get(key) == value for key, value in {
                 "node_key": "N6", "node_attempt_id": attempt_id, "output_hash": output_hash, "validation_status": "passed"
             }.items()), "QA_PUBLICATION_SPAN_UNVERIFIED")
    files = data.get("files", {})
    _require(set(files) == set(OFFICE_FILES) and len({item["artifact_id"] for item in files.values()}) == len(OFFICE_FILES),
             "QA_THREE_PUBLISHED_ROLES_REQUIRED")
    return files, {**identity, "node_attempt_id": attempt_id, "output_hash": output_hash,
                   "checkpoint_artifact_id": ref["artifact_id"], "checkpoint_sha256": ref["sha256"]}


def _file_identity(path):
    with path.open("rb") as handle:
        return {"sha256": file_digest(handle, "sha256").hexdigest(), "size_bytes": os.fstat(handle.fileno()).st_size}


def _word_identity(path, ref):
    _require(path.is_file() and path.suffix.lower() == ".docx", "QA_WORD_UNAVAILABLE")
    identity = _file_identity(path)
    _require(identity["sha256"] == ref.get("sha256") and identity["size_bytes"] == ref.get("size_bytes"),
             "QA_WORD_IDENTITY_MISMATCH")
    return identity


def _run_export(word, pdf, engine, stdout, stderr):
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    tool = Path(__file__).resolve().with_name("export_word_pdf.ps1")
    return subprocess.run([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", str(tool), "-InputPath", str(word), "-OutputPath", str(pdf), "-Engine", engine],
                          stdout=stdout, stderr=stderr, check=False).returncode


def _check_export(pdf, safety_path, engine, word_hash):
    _require(pdf.is_file() and safety_path.is_file(), "QA_PDF_OR_SAFETY_RECEIPT_MISSING")
    with safety_path.open(encoding="utf-8-sig") as handle:
        safety = json.load(handle)
    _require(safety.get("engine") == safety.get("requested_engine") == engine
             and (safety.get("application_identity") or {}).get("engine") == engine
             and (safety.get("pdf_identity") or {}).get("engine") == engine
             and safety.get("engine_verification") == "verified", "QA_OFFICE_ENGINE_UNVERIFIED")
    positive = ("export_completed", "input_unchanged", "document_opened_readonly_hidden_without_mru",
                "document_closed_without_saving", "initial_documents_still_open", "initial_office_processes_still_running")
    _require(safety.get("failure") is None and all(safety.get(key) is True for key in positive)
             and safety.get("application_global_settings_written") is False
             and (not safety.get("existing_office_process_ids") or safety.get("application_quit") is False),
             "QA_OFFICE_SAFETY_UNVERIFIED")
    _require(safety["input_sha256_before"] == safety["input_sha256_after"] == word_hash, "QA_WORD_CHANGED_DURING_EXPORT")
    identity = _file_identity(pdf)
    _require(identity["sha256"] == safety.get("pdf_sha256"), "QA_PDF_IDENTITY_MISMATCH")
    with pdf.open("rb") as handle:
        page_count = len(PdfReader(handle).pages)
    _require(page_count > 0, "QA_PDF_EMPTY")
    return {**identity, "path": pdf.name, "page_count": page_count}


def export_publication(root, run_id, output, *, engine, word_dir=None):
    root = Path(root).resolve(strict=True)
    output = Path(output).resolve()
    word_dir = Path(word_dir).resolve() if word_dir is not None else None
    _require(not output.is_relative_to(root / "runs"), "QA_OUTPUT_MUST_BE_INDEPENDENT")
    output.mkdir(parents=True, exist_ok=False)
    qa_id = uuid4().hex
    receipt = {"schema_version": "office.export.qa.v1", "qa_id": qa_id, "run_id": run_id,
               "engine": engine, "started_at": utc_now(), "status": "started",
               "files": {role: {"status": "not_started"} for role in OFFICE_FILES}}
    receipt_path = output / "office-qa.json"
    atomic_json(receipt_path, receipt)
    observer = Observer(output, run_id)
    metadata = {"phase": "office_qa", "unit_id": qa_id}
    current_role = None
    try:
        store = LocalStore(root)
        files, source = _publication(store, run_id)
        receipt["n6"] = source
        metadata["node_key"] = "N6"
        metadata["node_attempt_id"] = source["node_attempt_id"]
        with observer.span("qa.office.export", metadata, links=[source]) as batch_span:
            context = batch_span.get_span_context()
            receipt["qa_span"] = {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"}
            observer.event("qa.office.started", metadata)
            words = {}
            for role, item in files.items():
                current_role = role
                _require(item.get("media_type") == DOCX_MEDIA, "QA_WORD_MEDIA_TYPE_UNVERIFIED")
                original = store.resolve(item["path"])
                identity = _word_identity(original, item)
                word = original if word_dir is None else (word_dir / f"{role}.docx").resolve()
                if word_dir is not None:
                    _require(word.is_relative_to(word_dir), "QA_WORD_COPY_OUTSIDE_DIRECTORY")
                    _word_identity(word, item)
                words[role] = (original, word)
                receipt["files"][role]["word"] = {**identity, "artifact_id": item["artifact_id"],
                                                       "source": "verified_copy" if word_dir is not None else "publication"}
            atomic_json(receipt_path, receipt)
            for role in OFFICE_FILES:
                current_role = role
                original, word = words[role]
                item = files[role]
                row = receipt["files"][role]
                row.update(status="started", diagnostics={"stdout": f"{role}.export.json", "stderr": f"{role}.export.stderr",
                                                          "safety": f"{role}.pdf.com-safety.json"})
                atomic_json(receipt_path, receipt)
                values = {**metadata, "operation": role, "artifact_id": item["artifact_id"], "sha256": item["sha256"]}
                with observer.span("qa.office.export.file", values) as file_span:
                    context = file_span.get_span_context()
                    row["span_id"] = f"{context.span_id:016x}"
                    pdf = output / f"{role}.pdf"
                    with (output / row["diagnostics"]["stdout"]).open("xb") as stdout, (
                            output / row["diagnostics"]["stderr"]).open("xb") as stderr:
                        row["process_exit_code"] = _run_export(word, pdf, engine, stdout, stderr)
                    safety_path = output / row["diagnostics"]["safety"]
                    if safety_path.is_file():
                        row["safety_receipt"] = _file_identity(safety_path)
                    _require(row["process_exit_code"] == 0, "QA_OFFICE_EXPORT_FAILED")
                    _word_identity(word, item)
                    if original != word:
                        _word_identity(original, item)
                    row["pdf"] = _check_export(pdf, safety_path, engine, item["sha256"])
                    file_span.set_attribute("validation_status", "passed")
                    file_span.set_attribute("count", row["pdf"]["page_count"])
                    file_span.set_attribute("output_hash", row["pdf"]["sha256"])
                    file_span.set_attribute("size_bytes", row["pdf"]["size_bytes"])
                    observer.event("qa.office.file_verified", {**values, "count": row["pdf"]["page_count"],
                                                               "output_hash": row["pdf"]["sha256"],
                                                               "size_bytes": row["pdf"]["size_bytes"]})
                row["status"] = "verified"
                observer.check()
                atomic_json(receipt_path, receipt)
            current_role = None
            observer.event("qa.office.verified", {**metadata, "count": len(OFFICE_FILES)})
        observer.check()
        receipt["status"] = "verified"
        return receipt
    except BaseException as error:
        code = str(error) if isinstance(error, OfficeQaError) else (
            "QA_INTERRUPTED" if isinstance(error, KeyboardInterrupt) else "QA_EVIDENCE_UNAVAILABLE")
        receipt.update(status="failed", error_code=code)
        if current_role and receipt["files"][current_role]["status"] != "verified":
            receipt["files"][current_role].update(status="failed", error_code=code)
        observer.event("qa.office.failed", {**metadata, **receipt.get("qa_span", {}),
                                            "operation": current_role, "error_code": code})
        if isinstance(error, OfficeQaError):
            raise
        raise OfficeQaError(code) from error
    finally:
        observer.close()
        receipt["trace_status"] = observer.trace_status
        if observer.export_error or observer.event_error:
            receipt.update(status="failed", error_code=observer.export_error or observer.event_error)
        receipt["finished_at"] = utc_now()
        atomic_json(receipt_path, receipt)
        if receipt["status"] == "failed" and not receipt.get("error_code", "").startswith("QA_"):
            raise OfficeQaError(receipt["error_code"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Local CLI runtime of the formal publication")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True, help="New independent QA directory")
    parser.add_argument("--engine", required=True, choices=["WPS", "Word"])
    parser.add_argument("--word-dir", type=Path, help="Optional directory with verified ROLE.docx copies")
    args = parser.parse_args(argv)
    try:
        receipt = export_publication(args.root, args.run_id, args.output, engine=args.engine, word_dir=args.word_dir)
    except (OfficeQaError, OSError) as error:
        print(json.dumps({"status": "failed", "error_code": str(error) if isinstance(error, OfficeQaError)
                          else "QA_DIRECTORY_UNAVAILABLE"}))
        return 1
    print(json.dumps({"status": "verified", "run_id": args.run_id,
                      "pages": {role: row["pdf"]["page_count"] for role, row in receipt["files"].items()}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
