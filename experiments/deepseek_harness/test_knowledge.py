import base64
import hashlib
import io
import json
import sys

import pypdfium2
import pytest
from docx import Document
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from experiments.deepseek_harness import freeze_blind, guardrail, knowledge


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
    native, _ = result("bid_tender_page", page=1)
    assert native["text_source"] == "native" and "Contract Conditions" in native["native"]["text"]
    assert native["native_tables"] == [{"table": 1, "row_count": 2, "column_count": 2, "merges_count": 0}]
    table, _ = result("bid_tender_page", page=1, view="table", rows_offset=1, limit=1)
    assert table["row_heights_cm"] == pytest.approx([50 * 2.54 / 72] * 2, abs=.001)
    assert table["fillable_slots"] == [
        {"cell": [1, 0], "range": [1, 0, 1, 0], "left_label": "", "above_label": "Contract No."},
        {"cell": [1, 1], "range": [1, 1, 1, 1], "left_label": "", "above_label": "Date"},
    ]
    assert knowledge.tender_table(1, 1)["rows"][0] == ["Contract No.", "Date"]
    official, _ = result("bid_tender_docx", block=2)
    assert official["rows"][0] == ["Fee", ""]
    assert official["merges"] == [[0, 0, 0, 1]]
    image, blocks = result("bid_tender_page", page=1, view="image", crop=[0, 0.25, 1, 0.75])
    assert image["page"] == 1
    with Image.open(io.BytesIO(base64.b64decode(blocks[0]["data"]))) as png:
        assert png.width == 2 * png.height


def test_docx_long_paragraph_preview_marks_omitted_text(corpus):
    root, manifest = corpus
    source = manifest["docx"][0]
    path = root / "attachment.docx"
    document = Document(path)
    text = "请查询全部信用类别。" * 18 + "提交网站生成的 PDF。"
    document.add_paragraph(text)
    document.save(path)
    source.update(_binding(path))
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    listing, _ = result("bid_tender_docx")
    assert "truncated" not in listing["items"][0]
    summary = listing["items"][-1]
    assert summary["preview"] == text[:150] and summary["truncated"] is True
    assert summary["text_length"] == len(text)
    full, _ = result("bid_tender_docx", block=summary["block"])
    assert full["text"] == text and full["next_text_offset"] is None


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


_SCAN_AMOUNT_TEXT = "临时占地补偿费暂估价 34,608 元，必须按此金额计入总报价，否则否决其响应。"


def _binding(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _scan_pdf(path, *, native_first, rotate_cw=0):
    from company_bid.platform.tender_ocr import render_png

    pdf = Canvas(str(path), pagesize=(200, 200))
    if native_first:
        pdf.drawString(20, 170, "Contract Conditions")
        pdf.showPage()
    image = Image.new("RGB", (180, 180), (10, 120, 180))
    pdf.drawImage(ImageReader(image), 10, 10, 180, 180)
    pdf.drawString(90, 3, str(1 + native_first))
    pdf.showPage()
    pdf.save()
    with pypdfium2.PdfDocument(path) as document:
        scan = document[int(native_first)]
        try:
            png_hash = hashlib.sha256(render_png(scan, rotate_cw=rotate_cw)).hexdigest()
        finally:
            scan.close()
    return png_hash


def _scan_record(pdf, page, png_hash):
    return {"source_id": pdf["source_id"], "source_sha256": pdf["sha256"], "page": page,
            "rendered_png_sha256": png_hash, "response_sha256": "c" * 64,
            "engine_fingerprint_sha256": "e" * 64, "reading_source": "deepseek_official_ocr",
            "text": _SCAN_AMOUNT_TEXT}


def _write_manifest(path, manifest, rows):
    transcripts = path.parent / "tender-ocr.json"
    transcripts.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    path.write_text(json.dumps({**manifest, "tender_ocr": _binding(transcripts)}), encoding="utf-8")


@pytest.mark.parametrize("primary", [True, False])
def test_certified_tender_ocr_feeds_search_page_and_fixed_amount_guardrail(corpus, primary):
    root, manifest = corpus
    pdf = root / "mixed.pdf"
    png_hash = _scan_pdf(pdf, native_first=primary)
    source_id = "T1" if primary else "T2"
    row = {**_binding(pdf), "source_id": source_id, "title": "Scanned tender", "role": "tender"}
    page = 2 if primary else 1
    if primary:
        manifest["pdf"] = row
    else:
        manifest["pdfs"] = [row]
    manifest_path = root / "manifest.json"
    padding = {"code": "OCR_TABLE_TRAILING_CELLS_PADDED", "region_index": 0, "table_index": 0,
               "row_index": 2, "first_padded_column": 2, "padded_cell_count": 1, "disposition": "verify_original_image"}
    _write_manifest(manifest_path, manifest, [{**_scan_record(row, page, png_hash), "layout_findings": [padding]}])

    hits, _ = result("bid_tender_search", query="补偿费 暂估价")
    hit, = hits["items"]
    assert hit["source_id"] == source_id and hit["page"] == page
    assert hit["origin"] == "ocr_transcription" and hit["text_source"] == "deepseek_official_ocr"
    native_hits, _ = result("bid_tender_search", query="contract conditions")
    native, = native_hits["items"]
    assert native["page"] == 1 and native["text_source"] == "native"
    transcribed, _ = result("bid_tender_page", source_id=source_id, page=page, limit=12)
    assert transcribed["text_source"] == "deepseek_official_ocr"
    assert transcribed["ocr_transcription"]["text"] == _SCAN_AMOUNT_TEXT[:12]
    assert transcribed["ocr_transcription"]["next_text_offset"] == 12
    assert transcribed["ocr_transcription"]["rendered_png_sha256"] == png_hash
    assert transcribed["layout_findings"] == [padding] and "原页图" in transcribed["layout_notice"]
    tables, _ = result("bid_tender_page", source_id=source_id, page=page, view="tables")
    assert tables["layout_findings"] == [padding]
    image, blocks = result("bid_tender_page", source_id=source_id, page=page, view="image")
    assert image["page"] == page and blocks[0]["mimeType"] == "image/jpeg"

    docs = {"bid": [("toc", [{"type": "toc"}]), ("quote", [{"type": "p", "text": "待报价"}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "P1：填报单价。"}])]}
    blocked = guardrail.verify_semi_finished(manifest_path, docs, root, "测试")
    finding, = [item for item in blocked["findings"] if item["rule"] == "missing_mandatory_fixed_amount"]
    assert finding["location"] == ("tender:page:2" if primary else "tender:T2:page:1")
    assert finding["matched"] == "34,608元"
    docs["issues"][0][1][1]["text"] = "P0：固定暂估价 34608 元"
    cleared = guardrail.verify_semi_finished(manifest_path, docs, root, "测试")
    assert cleared["passed"]


@pytest.mark.parametrize("tamper", ["pdf_hash", "png_hash", "native_page", "duplicate", "missing_page", "binding"])
def test_tender_ocr_attestation_errors_block_knowledge_and_publish(corpus, tamper):
    root, manifest = corpus
    pdf = root / "mixed.pdf"
    png_hash = _scan_pdf(pdf, native_first=True)
    manifest["pdf"] = {**manifest["pdf"], **_binding(pdf)}
    row = _scan_record(manifest["pdf"], 2, png_hash)
    rows = [row]
    if tamper == "pdf_hash":
        row["source_sha256"] = "0" * 64
    elif tamper == "png_hash":
        row["rendered_png_sha256"] = "0" * 64
    elif tamper == "native_page":
        row["page"] = 1
    elif tamper == "duplicate":
        rows.append(row)
    elif tamper == "missing_page":
        rows.clear()
    path = root / "manifest.json"
    _write_manifest(path, manifest, rows)
    if tamper == "binding":
        (root / "tender-ocr.json").write_text("[]", encoding="utf-8")

    with pytest.raises(knowledge.EvidenceError):
        knowledge.Knowledge(path)
    result = guardrail.verify_semi_finished(path, {"bid": [("toc", [{"type": "toc"}])]}, root, "测试")
    assert not result["passed"]
    assert any(item["rule"] == "tender_source_unavailable" for item in result["findings"])


@pytest.mark.parametrize("tamper", [None, "rotate", "hash", "omit", "invalid_angle", "boolean"])
def test_tender_ocr_manifest_authenticates_each_frozen_page_rotation(corpus, tamper):
    root, manifest = corpus
    pdf = root / "rotated.pdf"
    png_hash = _scan_pdf(pdf, native_first=True, rotate_cw=90)
    manifest["pdf"] = {**manifest["pdf"], **_binding(pdf)}
    row = {**_scan_record(manifest["pdf"], 2, png_hash), "rotate_cw": 90,
           "purpose": "text_recognition"}
    if tamper == "rotate":
        row["rotate_cw"] = 180
    elif tamper == "hash":
        row["rendered_png_sha256"] = "0" * 64
    elif tamper == "omit":
        del row["rotate_cw"]
    elif tamper == "invalid_angle":
        row["rotate_cw"] = 45
    elif tamper == "boolean":
        row["rotate_cw"] = False
    path = root / "manifest.json"
    _write_manifest(path, manifest, [row])

    if tamper is None:
        page, _ = result("bid_tender_page", page=2)
        assert page["text_source"] == "deepseek_official_ocr"
        assert page["ocr_transcription"]["rendered_png_sha256"] == png_hash
        assert page["ocr_transcription"]["text"] == _SCAN_AMOUNT_TEXT
    else:
        error = "旋转角无效" if tamper in {"invalid_angle", "boolean"} else "与原件渲染图不符"
        with pytest.raises(knowledge.EvidenceError, match=error):
            knowledge.Knowledge(path)


def test_freeze_blind_admits_pure_scan_only_with_bound_transcript(corpus, monkeypatch, capsys):
    root, _ = corpus
    monkeypatch.setattr(freeze_blind, "REPO", root)
    pdf = root / "scanned.pdf"
    png_hash = _scan_pdf(pdf, native_first=False)
    source = _binding(pdf)
    source["source_id"] = "tender-" + source["sha256"][:24]
    path = root / "scanned-transcript.json"
    path.write_text(json.dumps([_scan_record(source, 1, png_hash)]), encoding="utf-8")
    out = root / ".local" / "pure-scan"
    args = ["freeze_blind", "--pdf", str(pdf), "--pdf-sha256", source["sha256"],
            "--company-manifest", str(root / "manifest.json"), "--output", str(out)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="缺少已认证的官方 OCR"):
        freeze_blind.main()
    assert not out.exists()

    monkeypatch.setattr(sys, "argv", args + ["--tender-ocr", str(path), "--tender-ocr-sha256", _binding(path)["sha256"]])
    freeze_blind.main()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["pages_with_native_text"] == 0 and receipt["pages_with_certified_ocr"] == 1
    monkeypatch.setenv("DSH_BID_MANIFEST", str(out / "manifest.private.local.json"))
    transcribed, _ = result("bid_tender_page", page=1)
    assert transcribed["ocr_transcription"]["text"] == _SCAN_AMOUNT_TEXT


@pytest.mark.parametrize(("rows", "cols", "height", "expected_cm"), [
    (1, 2, 420, 14.0), (2, 1, 8, 0.4), (1, 1, 10, None),
])
def test_native_one_dimensional_grid(rows, cols, height, expected_cm):
    pdf = io.BytesIO()
    canvas = Canvas(pdf, pagesize=(300, 800))
    for col in range(cols + 1):
        canvas.line(20 + 70 * col, 20, 20 + 70 * col, 20 + height * rows)
    for row in range(rows + 1):
        canvas.line(20, 20 + height * row, 20 + 70 * cols, 20 + height * row)
    canvas.showPage()
    canvas.save()
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf.getvalue())) as document:
        page = document.pages[0]
        if expected_cm is None:
            assert page.find_tables() == []
        else:
            candidate, = page.find_tables()
            grid = knowledge._pdf_grid(page, candidate)
            assert grid["rows"] == [[""] * cols for _ in range(rows)]
            assert grid["row_heights_cm"] == [expected_cm] * rows


def test_fillable_slots_exclude_merge_interiors_and_read_neighbor_owner():
    grid = {"rows": [["负责岗位", "人员姓名", ""], ["", "", ""], ["", "", ""]],
            "merges": [[0, 0, 2, 0], [0, 1, 0, 2], [1, 1, 2, 2]]}
    assert knowledge._fillable_slots(grid, 1, 2) == [
        {"cell": [1, 1], "range": [1, 1, 2, 2], "left_label": "负责岗位", "above_label": "人员姓名"}]


def test_vision_tools_support_arbitrary_rotation_named_region_and_ocr_fallback(corpus, monkeypatch):
    import base64

    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
    monkeypatch.delenv("DSH_BID_OCR_CREDENTIAL_FILE", raising=False)
    # 1. Company evidence supports 90° and arbitrary tilt + named region
    header, blocks = result("bid_company_evidence", evidence_id="E001", view="image", rotate_cw=90, region="top_right")
    assert header["rotate_cw"] == 90.0 and header["region"] == "top_right"
    assert len(blocks) == 1 and blocks[0]["type"] == "image"
    with Image.open(io.BytesIO(base64.b64decode(blocks[0]["data"]))) as im:
        assert im.width > 0 and im.height > 0

    header_tilt, blocks_tilt = result("bid_tender_page", page=1, view="image", rotate_cw=-18.5, region="center")
    assert header_tilt["rotate_cw"] == 341.5 and header_tilt["region"] == "center"
    assert len(blocks_tilt) == 1 and blocks_tilt[0]["type"] == "image"

    # 2. view="ocr" without OCR credential gracefully falls back to multimodal image when images are enabled
    fb_header, fb_blocks = result("bid_company_evidence", evidence_id="E001", view="ocr")
    assert "ocr_fallback_notice" in fb_header
    assert len(fb_blocks) == 1 and fb_blocks[0]["type"] == "image"


def test_bid_tender_map_returns_structure_and_unpack_blueprint(corpus):
    root, manifest = corpus
    unpack_file = root / "tender-unpack.json"
    unpack_payload = {
        "schema_version": "tender_unpack_blueprint.v1",
        "source_unpack_id": "unpack-001",
        "reference_only": True,
        "key_facts": {"project_name": "测试阴保标", "ceiling_wan": 120.5},
        "hard_gates": [{"title": "防水防腐保温一级"}],
        "scoring_items": [{"dimension": "商务", "item": "类似业绩", "max_score": 20}],
    }
    raw = json.dumps(unpack_payload, ensure_ascii=False).encode("utf-8")
    unpack_file.write_bytes(raw)
    manifest["tender_unpack"] = {"path": str(unpack_file), "sha256": hashlib.sha256(raw).hexdigest()}
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    knowledge._loaded.cache_clear()

    tmap, _ = result("bid_tender_map")
    assert tmap["main_tender"]["format"] == "pdf"
    assert len(tmap["pdf_maps"]) == 1
    assert tmap["pdf_maps"][0]["physical_pages"] >= 1
    assert tmap["unpack_blueprint"]["source_unpack_id"] == "unpack-001"
    assert tmap["unpack_blueprint"]["reference_only"] is True
    assert tmap["unpack_blueprint"]["key_facts"]["ceiling_wan"] == 120.5


def test_validate_integer_array_accepts_item_indices_and_rejects_invalid(corpus, monkeypatch):
    monkeypatch.delenv("COMPANY_BID_M2_DSN", raising=False)
    monkeypatch.delenv("COMPANY_BID_M2_ROOT", raising=False)
    ok_res, _ = result("bid_company_check_protected_pricing", group_id="G001", item_indices=[1, 3, 5])
    assert "参数" not in str(ok_res.get("error", ""))
    assert ok_res.get("found") is False

    for bad in ([0], [True], [1.5], list(range(1, 202))):
        err, _ = result("bid_company_check_protected_pricing", group_id="G001", item_indices=bad)
        assert "item_indices" in err.get("error", "")


def test_bid_tender_map_populates_writing_preflight(corpus):
    root, manifest = corpus
    form = Document()
    form.add_paragraph("报价一览表")
    tbl = form.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "项目名称"
    tbl.cell(0, 1).text = "投标总价"
    form.add_paragraph("投标人名称（盖章）：________")
    form.add_paragraph("法定代表人或授权代表（签字）：________")
    form_path = root / "附件1-报价一览表格式.docx"
    form.save(form_path)
    manifest["docx"].append({
        **_binding(form_path),
        "source_id": "D-FORM-1",
        "title": form_path.name,
        "role": "tender",
    })
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    knowledge._loaded.cache_clear()

    tmap, _ = result("bid_tender_map")
    preflight = tmap.get("writing_preflight") or {}
    issued_ids = [item["source_id"] for item in preflight.get("required_issued_forms", [])]
    assert "D-FORM-1" in issued_ids


def test_multi_page_pdf_and_docx_range_reading(corpus):
    root, manifest = corpus
    multi_pdf = root / "multi.pdf"
    c = Canvas(str(multi_pdf), pagesize=(200, 200))
    for i in range(1, 9):
        c.drawString(20, 170, f"Chapter {i}: mandatory clause payload {i * 111}")
        c.showPage()
    c.save()
    manifest["pdf"] = {**_binding(multi_pdf), "source_id": "T1", "title": "MultiTender", "role": "tender"}

    multi_docx = root / "multi.docx"
    d = Document()
    for i in range(1, 9):
        d.add_paragraph(f"Paragraph block {i} detailed requirement text.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "ColA"
    tbl.cell(0, 1).text = "ColB"
    tbl.cell(1, 0).text = "ValA"
    d.save(multi_docx)
    manifest["docx"] = [{**_binding(multi_docx), "source_id": "D1", "title": "MultiDocx", "role": "tender"}]
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    knowledge._loaded.cache_clear()

    batch, _ = result("bid_tender_page", page=1, end_page=8)
    assert batch["start_page"] == 1
    assert batch["read_until_page"] == 6
    assert batch["next_page"] == 7
    assert [p["page"] for p in batch["pages"]] == [1, 2, 3, 4, 5, 6]
    assert "Chapter 6" in batch["pages"][-1]["text"]

    tail, _ = result("bid_tender_page", page=7, end_page=8)
    assert [p["page"] for p in tail["pages"]] == [7, 8]
    assert tail["next_page"] is None

    capped, _ = result("bid_tender_page", page=1, end_page=6, limit=70)
    assert capped["read_until_page"] < 6 and capped["next_page"] == capped["read_until_page"] + 1

    bad_view, _ = result("bid_tender_page", page=1, end_page=3, view="image")
    assert "end_page" in bad_view["error"]
    bad_order, _ = result("bid_tender_page", page=4, end_page=2)
    assert "end_page" in bad_order["error"]

    wide_list, _ = result("bid_tender_docx", limit=50)
    assert len(wide_list["items"]) == 9 and wide_list["next_offset"] is None

    blk_range, _ = result("bid_tender_docx", block=1, end_block=9)
    assert blk_range["start_block"] == 1 and blk_range["read_until_block"] == 9 and blk_range["next_block"] is None
    assert len(blk_range["blocks"]) == 9
    assert blk_range["blocks"][0]["full"] is True and "Paragraph block 1" in blk_range["blocks"][0]["text"]
    assert blk_range["blocks"][-1]["type"] == "table" and blk_range["blocks"][-1]["full"] is True

    missing_start, _ = result("bid_tender_docx", end_block=4)
    assert "end_block" in missing_start["error"]
