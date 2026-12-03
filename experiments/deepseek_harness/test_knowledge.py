import base64
import hashlib
import io
import json

import pytest
from docx import Document
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from experiments.deepseek_harness import knowledge


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    def file(name, raw):
        path = tmp_path / name
        path.write_bytes(raw)
        return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}

    pdf = io.BytesIO()
    page = Canvas(pdf, pagesize=(200, 200))
    page.drawString(20, 170, "Contract Conditions")
    for x in (20, 100, 180):
        page.line(x, 30, x, 130)
    for y in (30, 80, 130):
        page.line(20, y, 180, y)
    page.drawString(25, 90, "Contract No.")
    page.drawString(105, 90, "Date")
    page.showPage()
    page.save()

    word = Document()
    word.add_paragraph("Official attachment")
    table = word.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Fee"
    docx = io.BytesIO()
    word.save(docx)

    image = io.BytesIO()
    Image.new("RGB", (120, 80), (0, 120, 180)).save(image, format="PNG")
    photo = file("original.png", image.getvalue())
    manifest = {"schema_version": 1,
                "pdf": {**file("tender.pdf", pdf.getvalue()), "source_id": "T1", "title": "Tender"},
                "docx": [{**file("attachment.docx", docx.getvalue()), "source_id": "D1", "parent_id": "T1", "title": "Attachment"}],
                "groups": [{"group_id": "G001", "category": "certificate", "title": "Certificate", "evidence_ids": ["E001"]}],
                "evidence": [{**photo, "evidence_id": "E001", "source_id": "S1", "group_id": "G001",
                              "title": "Certificate", "description": "A permitted catalog hint", "category": "certificate",
                              "page_index": 1, "mime_type": "image/png"}],
                "facts": file("facts.json", json.dumps([{"fact_id": "fact-company", "value": "Example", "source_refs": ["P1"]}]).encode())}
    binding = file("manifest.json", json.dumps(manifest).encode())
    monkeypatch.setenv("DSH_BID_MANIFEST", binding["path"])
    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
    return tmp_path, manifest


def result(name, **args):
    content = knowledge.call(name, args)
    return json.loads(content[0]["text"]), content[1:]


def test_written_project_decision_must_match_original_and_tender(corpus):
    from experiments.deepseek_harness.freeze_blind import project_decisions

    root, manifest = corpus
    tender = manifest["pdf"]["sha256"]
    raw = json.dumps({"tender_sha256":tender, "decisions":[{"id":"delivery", "statement":"Confirm lot A."}]}).encode()
    source_id, decisions = project_decisions(raw, tender)
    def store_file(name, value):
        path = root / name
        path.write_bytes(value)
        return {"path":str(path), "sha256":hashlib.sha256(value).hexdigest()}
    manifest["authorization_source"] = dict(store_file("original.json", raw), source_id=source_id)
    manifest["authorizations"] = store_file("decisions.json", json.dumps(decisions).encode())
    (root/"manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    facts, _ = result("bid_company_facts")
    assert facts["items"][-1]["statement"] == "Confirm lot A."
    with pytest.raises(ValueError, match="different procurement"):
        project_decisions(raw, "0"*64)
    decisions[0]["statement"] = "Confirm another lot."
    manifest["authorizations"] = store_file("decisions.json", json.dumps(decisions).encode())
    (root/"manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    denied, _ = result("bid_company_facts")
    assert "不一致" in denied["error"]

def test_original_pdf_and_official_word(corpus):
    sources, _ = result("bid_sources_list", scope="tender")
    assert [item["format"] for item in sources["items"]] == ["pdf", "docx"]
    assert sources["items"][0]["physical_pages"] == 1
    hits, _ = result("bid_tender_search", query="contract conditions")
    assert [item["page"] for item in hits["items"]] == [1]
    assert knowledge.tender_table(1, 1)["rows"][0] == ["Contract No.", "Date"]
    official, _ = result("bid_tender_docx", block=2)
    assert official["rows"][0] == ["Fee", ""]
    assert official["merges"] == [[0, 0, 0, 1]]
    image, blocks = result("bid_tender_page", page=1, view="image", crop=[0, 0.25, 1, 0.75])
    assert image["page"] == 1
    with Image.open(io.BytesIO(base64.b64decode(blocks[0]["data"]))) as png:
        assert png.width == 2 * png.height


def test_corpus_browsing_and_image_integrity(corpus, monkeypatch):
    tmp_path, manifest = corpus
    sources, _ = result("bid_sources_list", scope="company", limit=1)
    assert sources["items"][0]["group_id"] == "G001"
    hits, _ = result("bid_company_search", query="catalog hint")
    assert hits["items"][0]["matches"][0]["origin"] == "catalog_hint"
    nonexistent, _ = result("bid_company_search", query="does not occur")
    assert nonexistent["items"] == []
    group, _ = result("bid_company_group", group_id="G001")
    assert group["items"][0]["evidence_id"] == "E001"
    assert "path" not in group["items"][0]
    proof, blocks = result("bid_company_evidence", evidence_id="E001")
    assert not proof["ocr_available"] and blocks[0]["type"] == "image"
    facts, _ = result("bid_company_facts")
    assert facts["items"][0]["source_refs"] == ["P1"]
    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "0")
    fallback, blocks = result("bid_company_evidence", evidence_id="E001", view="image")
    assert "view=ocr" in fallback["image_delivery"] and not blocks
    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
    (tmp_path / "original.png").write_bytes(b"changed")
    rejected, blocks = result("bid_company_evidence", evidence_id="E001")
    assert "完整性" in rejected["error"] and not blocks


def test_on_demand_ocr_uses_single_frozen_source_and_durable_result(corpus, monkeypatch):
    from company_bid import material_deepseek_ocr

    tmp_path, manifest = corpus
    credential = tmp_path / "synthetic-credential"
    credential.write_text("fixture-private-value-not-a-key", "utf-8")
    monkeypatch.setenv("DSH_BID_OCR_CREDENTIAL_FILE", str(credential))
    attempts = []

    def offline(ctx, *, image_path, image_sha256, identity, options):
        attempts.append(identity)
        assert image_sha256 == manifest["evidence"][0]["sha256"]
        assert "fixture-private-value" not in json.dumps(options)
        raw = b'{"text":"Visible example on the original"}'
        return {"reading_status": "candidate_text_unverified", "provider": "deepseek_official_ocr",
                "text": "Visible example on the original", "response_raw_sha256": hashlib.sha256(raw).hexdigest(),
                "response_raw_ref": ctx.store_bytes("ocr-response-raw.bin", raw), "billing": {}, "usage": {}}

    monkeypatch.setattr(material_deepseek_ocr, "recognize", offline)
    proof, _ = result("bid_company_evidence", evidence_id="E001", view="ocr")
    cached, _ = result("bid_company_evidence", evidence_id="E001", view="ocr")
    assert proof == cached and len(attempts) == 1
    assert proof["ocr_unverified_transcription"][0]["text"] == "Visible example on the original"
    hits, _ = result("bid_company_search", query="visible example")
    assert hits["items"][0]["matches"][0]["origin"] == "ocr_transcription"
