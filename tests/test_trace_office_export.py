from io import BytesIO
import json
from shutil import copyfile

import pytest
from docx import Document
from pypdf import PdfWriter

from company_bid.runtime import Executor, NodeSpec
from scripts import trace_office_export as qa


@pytest.fixture
def publication(tmp_path):
    root = tmp_path / "runtime"

    def publish(ctx, value):
        files = {}
        for role in qa.OFFICE_FILES:
            document = Document()
            document.add_paragraph("PRIVATE_WORD_CONTENT_TEST")
            buffer = BytesIO()
            document.save(buffer)
            files[role] = ctx.store_bytes(f"{role}.docx", buffer.getvalue(), qa.DOCX_MEDIA)
        return {"files": files}

    executor = Executor(root, [NodeSpec("N6", "qa-tests", publish)], {})
    run_id = executor.create_run({})
    assert executor.execute(run_id)["status"] == "succeeded"
    node = executor.store.read_state(run_id)["nodes"][0]
    files = executor.store.read_json(node["output_ref"])["data"]["files"]
    return root, run_id, node["attempts"][-1], files, executor.store


def _safety_result(word, pdf, engine, *, verified=True):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=200)
    writer.write(pdf)
    word_hash = qa._file_identity(word)["sha256"]
    safety = {
        "engine": engine, "requested_engine": engine, "application_identity": {"engine": engine},
        "pdf_identity": {"engine": engine if verified else "unknown"},
        "engine_verification": "verified" if verified else "unverified", "failure": None,
        "export_completed": True, "input_unchanged": True, "document_opened_readonly_hidden_without_mru": True,
        "document_closed_without_saving": True, "initial_documents_still_open": True,
        "initial_office_processes_still_running": True, "application_global_settings_written": False,
        "existing_office_process_ids": [666], "application_quit": False,
        "input_sha256_before": word_hash, "input_sha256_after": word_hash, "pdf_sha256": qa._file_identity(pdf)["sha256"],
    }
    receipt = pdf.with_name(pdf.name + ".com-safety.json")
    receipt.write_text(json.dumps(safety), encoding="utf-8-sig")
    return 0


def test_office_qa_authenticates_roles_and_links_independent_root_span(publication, tmp_path, monkeypatch):
    root, run_id, attempt, files, store = publication
    output = tmp_path / "office"
    originals = {name: (store.run_dir(run_id) / name).read_bytes() for name in ("state.json", "events.jsonl", "spans.jsonl")}
    roles = []

    def export(word, pdf, engine, stdout, stderr):
        roles.append(pdf.stem)
        assert word == store.resolve(files[pdf.stem]["path"])
        return _safety_result(word, pdf, engine)

    monkeypatch.setattr(qa, "_run_export", export)
    receipt = qa.export_publication(root, run_id, output, engine="WPS")
    assert receipt == json.loads((output / "office-qa.json").read_bytes())
    assert roles == list(qa.OFFICE_FILES)
    assert all(row["status"] == "verified" and row["pdf"]["page_count"] == 1
               and row["word"]["artifact_id"] == files[role]["artifact_id"] for role, row in receipt["files"].items())
    trace_text = (output / "spans.jsonl").read_text(encoding="utf-8")
    spans = [json.loads(line) for line in trace_text.splitlines()]
    batch, = [span for span in spans if span["name"] == "qa.office.export"]
    assert batch["links"] == [{key: attempt[key] for key in ("trace_id", "span_id")}]
    assert batch["trace_id"] != attempt["trace_id"] and batch["parent_span_id"] is None
    assert all(span["parent_span_id"] == batch["span_id"] for span in spans if span["name"] == "qa.office.export.file")
    assert {span["attributes"]["operation"]: span["attributes"]["output_hash"] for span in spans
            if span["name"] == "qa.office.export.file"} == {role: row["pdf"]["sha256"] for role, row in receipt["files"].items()}
    assert str(root) not in trace_text and "PRIVATE_WORD_CONTENT_TEST" not in trace_text and ".docx" not in trace_text
    assert originals == {name: (store.run_dir(run_id) / name).read_bytes() for name in originals}
    with pytest.raises(FileExistsError):
        qa.export_publication(root, run_id, output, engine="WPS")
    assert roles == list(qa.OFFICE_FILES)


def test_office_qa_rejects_wrong_copy_before_any_office_call(publication, tmp_path, monkeypatch):
    root, run_id, _, files, store = publication
    copies = tmp_path / "copies"
    copies.mkdir()
    for role, ref in files.items():
        copyfile(store.resolve(ref["path"]), copies / f"{role}.docx")
    (copies / "review_appendix_docx.docx").write_text("wrong")
    monkeypatch.setattr(qa, "_run_export", lambda *args: pytest.fail("Must not open unauthenticated documents"))
    output = tmp_path / "office"
    with pytest.raises(qa.OfficeQaError, match="QA_WORD_IDENTITY_MISMATCH"):
        qa.export_publication(root, run_id, output, engine="WPS", word_dir=copies)
    assert not list(output.glob("*.pdf"))
    receipt = json.loads((output / "office-qa.json").read_bytes())
    assert receipt["files"]["review_appendix_docx"]["status"] == "failed"
    assert receipt["files"]["bid_docx"]["status"] == "not_started"
    assert json.loads((output / "spans.jsonl").read_bytes())["status"] == "ERROR"


@pytest.mark.parametrize("process_failure,expected", [(True, "QA_OFFICE_EXPORT_FAILED"), (False, "QA_OFFICE_ENGINE_UNVERIFIED")])
def test_office_qa_preserves_partial_pdf_and_stops_after_failed_role(publication, tmp_path, monkeypatch, process_failure, expected):
    root, run_id, _, _, _ = publication
    calls = []

    def export(word, pdf, engine, stdout, stderr):
        calls.append(pdf.stem)
        _safety_result(word, pdf, engine, verified=pdf.stem == "bid_docx")
        stderr.write(b"controlled diagnostic")
        return 1 if process_failure and pdf.stem == "issues_docx" else 0

    monkeypatch.setattr(qa, "_run_export", export)
    output = tmp_path / "office"
    with pytest.raises(qa.OfficeQaError, match=expected):
        qa.export_publication(root, run_id, output, engine="WPS")
    assert calls == ["bid_docx", "issues_docx"]
    receipt = json.loads((output / "office-qa.json").read_bytes())
    assert receipt["status"] == "failed" and receipt["error_code"] == expected
    failed = receipt["files"]["issues_docx"]
    assert failed["status"] == "failed" and failed["safety_receipt"]["size_bytes"] > 0
    assert (output / failed["diagnostics"]["stderr"]).read_bytes() == b"controlled diagnostic"
    assert (output / "issues_docx.pdf").is_file()
    assert receipt["files"]["review_appendix_docx"]["status"] == "not_started"


def test_office_qa_rejects_publication_with_missing_n6_span(publication, tmp_path, monkeypatch):
    root, run_id, _, _, store = publication
    (store.run_dir(run_id) / "spans.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(qa, "_run_export", lambda *args: pytest.fail("No authenticated publication"))
    output = tmp_path / "office"
    with pytest.raises(qa.OfficeQaError, match="QA_PUBLICATION_SPAN_UNVERIFIED"):
        qa.export_publication(root, run_id, output, engine="WPS")
    receipt = json.loads((output / "office-qa.json").read_bytes())
    assert "qa_span" not in receipt and receipt["status"] == "failed"
