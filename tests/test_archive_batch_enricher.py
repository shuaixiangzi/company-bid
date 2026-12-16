"""Tests for hot-tier batch OCR + anti-hallucination AI structured card enricher."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from PIL import Image, ImageDraw
from pydantic import ValidationError
import pytest

from company_bid.archive_fact_verifier import parse_chinese_money_yuan
from company_bid.platform.archive_batch_enricher import (
    ContractEnrichmentOutput,
    ExtractedKeyPage,
    ExtractedSubItem,
    MAX_PROMPT_CHARS,
    PlannedEntity,
    _assemble_prompt_payload,
    _offline_extract_contract,
    _prepare_image_as_png,
    _render_pdf_page_png,
    _select_pdf_pages_for_ocr,
    classify_page_role_at_ocr,
    estimate_batch_enrichment,
    merge_two_stage_page_roles,
    resolve_ocr_engine,
    run_batch_enrichment,
    verify_enrichment_against_text,
)
from company_bid.platform.intranet_paddle_ocr import (
    analyze_intranet_page_quality,
    check_chinese_uppercase_vs_arabic_amount,
    check_invoice_arithmetic,
    read_page_intranet,
    redact_sensitive_text_for_llm,
)
from company_bid.storage import LocalStore
from company_bid.platform.archive_entities import entity_id_for, is_auxiliary_page_role
from company_bid.platform.contract_drive_sync import (
    apply_contract_drive_sync,
    discover_contract_folders,
)
from company_bid.platform.library_api import BatchEnrichRequest, install_library_routes
from company_bid.platform.library_m3 import BatchVerifyEntitiesRequest, Library, strip_auto_review_remarks
from scripts.generate_sim_archive_drive import (
    _create_showcase_23_103,
    _make_fast_text_pdf,
    write_simple_xlsx,
)
from test_archive_assistant_export import actors  # noqa: F401
from test_m2_platform import platform, web  # noqa: F401


def _make_sample_text() -> str:
    return (
        "建设工程施工合同\n"
        "合同编号：HT-2303C0103\n"
        "发包人（甲方）：国家管网集团西部管道有限责任公司独山子输油气分公司\n"
        "承包人（乙方）：青岛雅合科技发展有限公司\n"
        "一、服务范围：输油气管道阴极保护整改及杂散电流排流治理工程，包含阴极保护系统改造与交流排流测试。\n"
        "二、合同价款：人民币 1,043,400.00 元（大写：壹佰零肆万叁仟肆佰元整）。\n"
        "其中：1. 阴极保护阳极床改造分项 68.50 万元；2. 杂散电流排流治理分项 35.84 万元。\n"
        "三、项目经理：郑朋磊\n"
        "四、服务期限：2023年04月01日至2023年11月30日。\n"
        "签订日期：2023年03月28日\n"
        "（甲方盖章）（乙方盖章）\n"
    )


def test_verify_enrichment_accepts_grounded_facts_and_rejects_hallucinations():
    src = _make_sample_text()
    extracted = ContractEnrichmentOutput(
        contract_code="HT-2303C0103",
        project_title="独山子输油气分公司阴极保护整改及杂散电流治理项目",
        client_name="国家管网集团西部管道有限责任公司独山子输油气分公司",
        contract_amount_wan=104.34,
        amount_evidence_quote="合同价款：人民币 1,043,400.00 元",
        signed_date="2023-03-28",
        signed_year=2023,
        service_start_date="2023-04-01",
        service_end_date="2023-11-30",
        project_manager_name="郑朋磊",
        service_scope="阴极保护整改及杂散电流治理",
        has_contract_stamp=True,
        has_invoice=True,
        has_acceptance=True,
        has_award_notice=False,
        key_pages=[
            ExtractedKeyPage(document_id="mat-doc1", page_no=1, page_role="合同封面"),
            ExtractedKeyPage(document_id="mat-doc1", page_no=1, page_role="合同首页"),  # duplicate page_no -> deduped
            ExtractedKeyPage(document_id="mat-doc1", page_no=10, page_role="合同签章页"),
            ExtractedKeyPage(document_id="mat-doc1", page_no=99, page_role="合同金额"),  # out of bounds -> dropped
            ExtractedKeyPage(document_id="unknown-doc", page_no=1, page_role="发票"),  # unknown doc -> dropped
        ],
        sub_items=[
            ExtractedSubItem(
                discipline_tag="阴极保护",
                title_or_summary="阴极保护阳极床改造工程",
                amount_wan=68.5,
                source_pages=[2, 3, 99],
                source_quote="阴极保护阳极床改造分项 68.50 万元",
            ),
            ExtractedSubItem(
                discipline_tag="排流治理",
                title_or_summary="杂散电流排流治理工程",
                amount_wan=999.99,  # hallucinated sub-item amount -> nulled
                source_pages=[4],
                source_quote="这是一句完全编造的原件里不存在的话",  # hallucinated quote -> nulled
            ),
        ],
    )

    out = verify_enrichment_against_text(
        extracted,
        src,
        valid_doc_pages={"mat-doc1": 10},
        existing_facts={"contract_amount_wan": 104.34, "signed_year": "2023"},
    )
    vf = out["verified_facts"]
    assert vf["contract_code"] == "HT-2303C0103"
    assert vf["client_name"] == "国家管网集团西部管道有限责任公司独山子输油气分公司"
    assert vf["contract_amount_wan"] == pytest.approx(104.34)
    assert vf["signed_year"] == "2023"
    assert vf["service_start_date"] == "2023-04-01"
    assert vf["service_end_date"] == "2023-11-30"
    assert vf["project_manager_name"] == "郑朋磊"
    assert vf["has_contract_stamp"] is True
    assert out["rejected_fields"] == {}
    assert out["conflicts"] == []

    # Key pages: out-of-bounds & unknown doc & duplicate page_no removed
    assert out["verified_key_pages"] == [
        {"document_id": "mat-doc1", "page_no": 1, "page_role": "合同封面"},
        {"document_id": "mat-doc1", "page_no": 10, "page_role": "合同签章页"},
    ]

    # Sub-items: itemized amounts stripped for encrypted vault, grounded quote kept (redacted), page 99 dropped
    assert len(out["verified_sub_items"]) == 2
    assert out["verified_sub_items"][0]["amount_wan"] is None
    assert out["verified_sub_items"][0]["source_pages"] == [2, 3]
    assert out["verified_sub_items"][0]["source_quote"] is not None
    assert out["verified_sub_items"][1]["amount_wan"] is None
    assert out["verified_sub_items"][1]["source_quote"] is None


def test_verify_enrichment_rejects_hallucinated_core_fields_and_flags_ledger_conflicts():
    src = _make_sample_text()

    # Case A: completely hallucinated values must be rejected and NEVER enter verified_facts
    hallucinated = ContractEnrichmentOutput(
        contract_code="HT-FAKE-9999",
        client_name="虚构的不存在石油有限公司",
        contract_amount_wan=555.55,
        signed_date="2025-09-09",
        signed_year=2025,
        service_start_date="2025-10-01",
        service_end_date="2026-01-01",
        project_manager_name="张三丰",
    )
    res_bad = verify_enrichment_against_text(
        hallucinated, src, valid_doc_pages={"doc1": 5}, existing_facts={}
    )
    for key in (
        "contract_code",
        "client_name",
        "contract_amount_wan",
        "signed_year",
        "service_start_date",
        "service_end_date",
        "project_manager_name",
    ):
        assert key not in res_bad["verified_facts"]
    assert set(res_bad["rejected_fields"].keys()) >= {
        "contract_code",
        "client_name",
        "contract_amount_wan",
        "signed_date",
        "signed_year",
        "service_start_date",
        "service_end_date",
        "project_manager_name",
    }

    # Case B: grounded OCR values differ from REAL Excel ledger -> conflicts explicitly surfaced!
    grounded = ContractEnrichmentOutput(
        contract_code="HT-2303C0103",
        client_name="国家管网集团西部管道有限责任公司独山子输油气分公司",
        contract_amount_wan=104.34,
        signed_date="2023-03-28",
    )
    res_conflict = verify_enrichment_against_text(
        grounded,
        src,
        valid_doc_pages={"doc1": 10},
        existing_facts={
            "client_name": "中国石化胜利油田分公司",
            "contract_amount_wan": 98.0,  # >1% diff vs 104.34
            "signed_year": "2024",
        },
        has_real_ledger=True,
    )
    conflict_fields = {c["field"] for c in res_conflict["conflicts"]}
    assert conflict_fields == {"client_name", "contract_amount_wan", "signed_year"}

    # Case C: NO real Excel ledger (e.g. filename/folder invoice hint) -> never raises fake ledger conflicts!
    res_no_ledger = verify_enrichment_against_text(
        grounded,
        src,
        valid_doc_pages={"doc1": 10},
        existing_facts={
            "client_name": "目录名猜测业主",
            "contract_amount_wan": 98.0,
            "signed_year": "2024",
        },
        has_real_ledger=False,
    )
    assert res_no_ledger["conflicts"] == []


def test_pdf_page_selector_image_png_prep_offline_extractor_and_routes(tmp_path):
    # 1. <=40 page visual PDF (showcase 23-103: 10 pages with red seal on page 10) -> selects ALL 10 pages + detects red seal
    showcase_parent = tmp_path / "2023年合同扫描件"
    showcase_parent.mkdir()
    _create_showcase_23_103(showcase_parent)
    contract_pdf = next((showcase_parent / "23-103" / "合同").glob("*.pdf"))

    selected_small, red_small = _select_pdf_pages_for_ocr(contract_pdf, 10)
    assert selected_small == list(range(1, 11))
    assert 10 in red_small

    # Render page 10 to PNG and verify format & SHA-256 determinism
    rendered_path = tmp_path / "p10.png"
    png_bytes, png_sha = _render_pdf_page_png(contract_pdf, 10, rendered_path)
    assert png_sha == sha256(png_bytes).hexdigest()
    with Image.open(rendered_path) as im:
        assert im.format == "PNG"
        assert max(im.size) <= 2500

    # 2. >40 page PDF (55 pages) -> selects bounded key pages (<=24) including head & tail
    big_pdf = tmp_path / "giant_55p.pdf"
    big_pages = [[f"Page {i} general technical clause"] for i in range(1, 56)]
    big_pages[0] = ["Cover Page Contract HT-24-88"]
    big_pages[15] = ["Contract Price 1,280,000.00 RMB Scope of Work"]
    big_pages[54] = ["Signature Page Official Seal 2024-06-15"]
    big_pdf.write_bytes(_make_fast_text_pdf(big_pages))

    selected_big, _ = _select_pdf_pages_for_ocr(big_pdf, 55, full_ocr_limit=40, giant_max_pages=24)
    assert len(selected_big) <= 24
    assert 1 in selected_big
    assert 55 in selected_big

    # 3. Standalone JPEG -> converted cleanly to single-frame PNG satisfying DeepSeek OCR requirements
    jpg_path = tmp_path / "scan_invoice.jpg"
    im_jpg = Image.new("RGB", (600, 400), "white")
    ImageDraw.Draw(im_jpg).rectangle((20, 20, 580, 380), outline="black", width=3)
    im_jpg.save(jpg_path, format="JPEG", quality=90)
    jpg_sha = sha256(jpg_path.read_bytes()).hexdigest()

    conv_path, conv_sha = _prepare_image_as_png(
        jpg_path, tmp_path / "conv.png", src_sha=jpg_sha, file_format="jpeg"
    )
    assert conv_path == tmp_path / "conv.png"
    assert conv_sha != jpg_sha
    with Image.open(conv_path) as im_out:
        assert im_out.format == "PNG"
        assert getattr(im_out, "n_frames", 1) == 1

    # Already-valid PNG -> reused directly with zero re-encoding
    direct_path, direct_sha = _prepare_image_as_png(
        conv_path, tmp_path / "reconv.png", src_sha=conv_sha, file_format="png"
    )
    assert direct_path == conv_path
    assert direct_sha == conv_sha

    # 4. Offline extractor & bounded prompt assembly
    pe = PlannedEntity(
        entity_id="ent-1",
        group_key="ht-2303c0103",
        title="23-103 测试合同",
        contract_code="HT-2303C0103",
        sign_year=2023,
        verification_status="auto_indexed",
        ledger_facts={"contract_code": "HT-2303C0103", "contract_amount_wan": 104.34},
        doc_count=2,
    )
    page_texts = [
        {"document_id": "d1", "filename": "23-103合同.pdf", "page_no": 1, "total_doc_pages": 10, "has_red_seal": False, "text": "合同封面 HT-2303C0103 Date: 2023-03-28"},
        {"document_id": "d1", "filename": "23-103合同.pdf", "page_no": 3, "total_doc_pages": 10, "has_red_seal": False, "text": "合同价款 Amount WAN: 104.34 服务范围"},
        {"document_id": "d1", "filename": "23-103合同.pdf", "page_no": 10, "total_doc_pages": 10, "has_red_seal": True, "text": "签署页 盖章"},
        {"document_id": "d2", "filename": "发票.pdf", "page_no": 1, "total_doc_pages": 1, "has_red_seal": False, "text": "增值税专用发票 1043400"},
        {"document_id": "d3", "filename": "验收报告.pdf", "page_no": 1, "total_doc_pages": 1, "has_red_seal": False, "text": "竣工验收单 合格"},
    ]
    off_out = _offline_extract_contract(pe, page_texts)
    assert off_out.contract_amount_wan == pytest.approx(104.34)
    assert off_out.signed_date == "2023-03-28"
    assert off_out.has_contract_stamp is True
    assert off_out.has_invoice is True
    assert off_out.has_acceptance is True
    roles = {(kp.document_id, kp.page_no): kp.page_role for kp in off_out.key_pages}
    assert roles[("d1", 1)] == "合同封面"
    assert roles[("d1", 10)] == "合同签章页"
    assert roles[("d2", 1)] == "发票"
    assert roles[("d3", 1)] == "验收报告"

    # Prompt stays bounded even with huge body pages
    huge_pages = [
        {"document_id": "d1", "filename": "big合同.pdf", "page_no": i, "total_doc_pages": 40, "has_red_seal": i == 40, "text": "X" * 4000}
        for i in range(1, 41)
    ]
    prompt_json, redacted_counts = _assemble_prompt_payload(pe, huge_pages)
    assert len(prompt_json) <= MAX_PROMPT_CHARS + 6000
    assert redacted_counts == {"id_cards": 0, "bank_accounts": 0, "phones": 0, "itemized_prices": 0}

    # 5. Flat 10-contract pilot directory discovery works even without `2012年开始合同扫描件` wrapper
    pilot_root = tmp_path / "24-10试点目录"
    for name in ("HT-24-01", "HT-24-02", "新疆油田阴保工程"):
        d = pilot_root / name
        d.mkdir(parents=True)
        (d / f"{name}_合同扫描件.pdf").write_bytes(_make_fast_text_pdf([[f"Contract {name}"]]))
    discovered = sorted(p.name for p, _ in discover_contract_folders(pilot_root))
    assert discovered == ["HT-24-01", "HT-24-02", "新疆油田阴保工程"]

    # 6. Request model bounds & FastAPI OpenAPI routes
    req = BatchEnrichRequest(hot_since_year=2023, limit=10, ocr_engine="intranet_paddle", redact_sensitive=True)
    assert req.limit == 10
    assert req.ocr_engine == "intranet_paddle"
    with pytest.raises(ValidationError):
        BatchEnrichRequest(limit=0)
    with pytest.raises(ValidationError):
        BatchEnrichRequest(limit=999)
    with pytest.raises(ValidationError):
        BatchEnrichRequest(ocr_engine="invalid_engine")  # type: ignore[arg-type]

    bv_req = BatchVerifyEntitiesRequest(entity_ids=["ent-1", "ent-2"], verification_status="human_verified")
    assert bv_req.entity_ids == ["ent-1", "ent-2"]
    with pytest.raises(ValidationError):
        BatchVerifyEntitiesRequest(entity_ids=[])
    with pytest.raises(ValidationError):
        BatchVerifyEntitiesRequest(entity_ids=["ent-1"], verification_status="invalid")  # type: ignore[arg-type]

    app = FastAPI()
    install_library_routes(app, SimpleNamespace(), lambda: {"user_id": "0" * 32, "role": "superadmin"})
    paths = set(app.openapi()["paths"].keys())
    assert {
        "/company/entities/batch-verify",
        "/company/archive/batch-enrich/estimate",
        "/company/archive/batch-enrich/start",
        "/company/archive/batch-enrich/jobs",
        "/company/archive/batch-enrich/jobs/{job_id}",
        "/company/archive/batch-enrich/jobs/{job_id}/stop",
    } <= paths


def test_scheme_a_intranet_ocr_cache_four_layer_quality_and_redaction(tmp_path, monkeypatch):
    # 1. Engine resolution follows Scheme A (LAN default in deepseek mode, zero silent fallback)
    monkeypatch.setenv("COMPANY_BID_INTRANET_OCR_URL", "http://192.168.1.91:9000")
    assert resolve_ocr_engine("auto", backend="deepseek") == "intranet_paddle"
    assert resolve_ocr_engine("auto", backend="offline") == "offline"
    assert resolve_ocr_engine("intranet_paddle", backend="offline") == "intranet_paddle"
    assert resolve_ocr_engine("deepseek", backend="deepseek") == "deepseek"
    monkeypatch.delenv("COMPANY_BID_INTRANET_OCR_URL", raising=False)
    assert resolve_ocr_engine("auto", backend="deepseek") == "deepseek"

    # 2. Isolated SHA-256 disk cache + explicit failure without cloud fallback
    fake_lib = SimpleNamespace(store=LocalStore(tmp_path / "store"), db=None)
    png_path = tmp_path / "sample.png"
    buf = BytesIO()
    Image.new("RGB", (200, 120), "white").save(buf, format="PNG")
    png_bytes = buf.getvalue()
    png_path.write_bytes(png_bytes)
    img_sha = sha256(png_bytes).hexdigest()

    # Without URL configured -> explicit failure, zero network calls
    res_unconf = read_page_intranet(fake_lib, png_path, img_sha, base_url="")
    assert res_unconf["ocr_status"] == "failed"
    assert res_unconf["ocr_error_code"] == "INTRANET_OCR_NOT_CONFIGURED"

    # Transport error -> explicit failure, never falls back to cloud
    def _fail_transport(_url, _data, _fname, _timeout):
        raise OSError("connection refused")

    res_down = read_page_intranet(
        fake_lib, png_path, img_sha, base_url="http://192.168.1.91:9000", transport=_fail_transport
    )
    assert res_down["ocr_status"] == "failed"
    assert res_down["ocr_error_code"] == "INTRANET_OCR_UNREACHABLE"

    # Healthy intranet OCR call -> persists cache; second call reuses cache with called=0
    calls = {"n": 0}

    def _ok_transport(url, _data, _fname, _timeout):
        assert url == "http://192.168.1.91:9000/ocr"
        calls["n"] += 1
        body = {
            "filename": "sample.png",
            "text": "合同编号：HT-24-01\n合同价款：人民币1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）",
            "pages": [{
                "page_index": None,
                "text": "合同编号：HT-24-01\n合同价款：人民币1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）",
                "items": [
                    {"text": "合同编号：HT-24-01", "score": 0.996},
                    {"text": "合同价款：人民币1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）", "score": 0.985},
                ],
            }],
        }
        return 200, json.dumps(body, ensure_ascii=False).encode("utf-8")

    r1 = read_page_intranet(
        fake_lib, png_path, img_sha, base_url="http://192.168.1.91:9000", transport=_ok_transport
    )
    assert r1["ocr_status"] == "recognized"
    assert r1["called"] == 1
    assert len(r1["items"]) == 2
    assert calls["n"] == 1

    r2 = read_page_intranet(
        fake_lib, png_path, img_sha, base_url="http://192.168.1.91:9000", transport=_fail_transport
    )
    assert r2["ocr_status"] == "cached"
    assert r2["called"] == 0
    assert r2["text"] == r1["text"]
    assert len(r2["items"]) == 2

    # 3. 4-layer quality/consistency traps
    # 3a. Clean high-score consistent page -> no review needed
    qa_clean = analyze_intranet_page_quality(
        document_id="d1",
        filename="contract.pdf",
        page_no=1,
        text="合同编号：HT-24-01\n合同价款：人民币 1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）",
        items=[
            {"text": "合同编号：HT-24-01", "score": 0.995},
            {"text": "合同价款：人民币 1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）", "score": 0.988},
        ],
        has_red_seal=False,
    )
    assert qa_clean["needs_review"] is False
    assert qa_clean["reasons"] == []

    # 3b. Classic high-score red-seal overlap garble -> MUST catch!
    qa_stamp = analyze_intranet_page_quality(
        document_id="d1",
        filename="contract.pdf",
        page_no=10,
        text="乙方（盖章合同专青岛雅合科技发展有限公司\n签订日期：2023年03月28日",
        items=[
            {"text": "乙方（盖章合同专青岛雅合科技发展有限公司", "score": 0.9927},
            {"text": "签订日期：2023年03月28日", "score": 0.998},
        ],
        has_red_seal=True,
    )
    assert qa_stamp["needs_review"] is True
    assert any("红章压字" in r for r in qa_stamp["reasons"])

    # 3c. Low confidence on critical amount line -> catches core page, ignores aux page!
    qa_low = analyze_intranet_page_quality(
        document_id="d1",
        filename="contract.pdf",
        page_no=3,
        text="合同价款：人民币 1,043,400.00元\n其他通用条款内容说明文字齐全",
        items=[
            {"text": "合同价款：人民币 1,043,400.00元", "score": 0.84},
            {"text": "其他通用条款内容说明文字齐全", "score": 0.99},
        ],
        page_tier="core",
    )
    assert qa_low["needs_review"] is True
    assert any("关键金额/日期行" in r for r in qa_low["reasons"])

    qa_aux_low = analyze_intranet_page_quality(
        document_id="d1",
        filename="contract.pdf",
        page_no=14,
        text="第八条 保密与不可抗力条款\n违约责任按合同价款5%计算",
        items=[
            {"text": "第八条 保密与不可抗力条款", "score": 0.82},
            {"text": "违约责任按合同价款5%计算", "score": 0.81},
        ],
        page_tier="aux",
    )
    assert qa_aux_low["needs_review"] is False

    # 3d. Uppercase vs Arabic yuan mismatch -> catches real mismatch, handles line-wrapped uppercase & ignores credit codes!
    assert check_chinese_uppercase_vs_arabic_amount("合同价款：￥1,043,400.00元（大写：壹佰零肆万叁仟肆佰元整）") == []
    assert [float(x) for x in parse_chinese_money_yuan("大写：壹佰伍拾伍万伍\n仟零肆拾伍元捌角柒分")] == [pytest.approx(1555045.87)]
    wrapped_ok = (
        "统一社会信用代码：91340124MA8Q831B3N\n"
        "不含税价：¥1,555,045.87元（大写：壹佰伍拾伍万伍\n仟零肆拾伍元捌角柒分）"
    )
    assert check_chinese_uppercase_vs_arabic_amount(wrapped_ok) == []
    bad_amt = check_chinese_uppercase_vs_arabic_amount("合同价款：￥1,048,400.00元（大写：壹佰零肆万叁仟肆佰元整）")
    assert len(bad_amt) == 1
    assert bad_amt[0]["kind"] == "uppercase_arabic_amount_mismatch"

    # 3e. Invoice arithmetic check (net + tax == total) -> MUST catch mismatch, pass valid!
    good_inv = "增值税专用发票 价税合计（小写）¥1,043,400.00 税额 59,060.38 不含税金额 984,339.62"
    bad_inv = "增值税专用发票 价税合计（小写）¥1,048,400.00 税额 59,060.38 不含税金额 984,339.62"
    assert check_invoice_arithmetic(good_inv) == []
    inv_err = check_invoice_arithmetic(bad_inv)
    assert len(inv_err) == 1
    assert inv_err[0]["kind"] == "invoice_math_mismatch"

    # 3f. Ordinary price table does NOT raise noisy false alarms
    table_text = "工程量分项明细单价合价\n10\n20.50\n300.00\n45\n68.50\n35.84\n104.34"
    qa_tbl = analyze_intranet_page_quality(
        document_id="d1", filename="price.pdf", page_no=5, text=table_text, items=[], page_tier="core"
    )
    assert qa_tbl["needs_review"] is False

    # 3g. Stale auto-review remarks stripper wipes system alerts while preserving human notes
    assert strip_auto_review_remarks("金额取自发票目录名候选，请核对原件") == ""
    assert strip_auto_review_remarks(
        "重要示范项目 | 【内网OCR低可信/风险页待核(2页)】第2页:复杂多列表格 | 【需核对】缺合同金额"
    ) == "重要示范项目"
    assert strip_auto_review_remarks("框架协议按实结算") == "框架协议按实结算"

    # 4. Sensitive-data redactor scrubs ID/bank/phone while preserving contract code, amounts, dates, and 20-digit invoice no
    raw_sensitive = (
        "合同编号：HT-2303C0103 签订日期：2023-03-28\n"
        "发票号码：24372000000188962315 合同金额：1,043,400.00元\n"
        "项目经理身份证号：37020319880512123X 联系电话：13866889900\n"
        "开户账号：6222021702008899123 备用手机 15912345678\n"
    )
    redacted, rcounts = redact_sensitive_text_for_llm(raw_sensitive)
    assert rcounts == {"id_cards": 1, "bank_accounts": 1, "phones": 2, "itemized_prices": 0}
    assert "37020319880512123X" not in redacted
    assert "6222021702008899123" not in redacted
    assert "13866889900" not in redacted
    assert "15912345678" not in redacted
    assert "[已脱敏-身份证号]" in redacted
    assert "[已脱敏-银行账号]" in redacted
    assert "[已脱敏-手机号]" in redacted
    # Critical bidding facts MUST stay completely intact!
    assert "HT-2303C0103" in redacted
    assert "2023-03-28" in redacted
    assert "24372000000188962315" in redacted
    assert "1,043,400.00" in redacted


def test_two_stage_per_page_classification_priority_prompt_and_selection_isolation():
    # 1. Stage-1 zero-cost classifier distinguishes core bidding pages vs auxiliary pages accurately
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=1, total_doc_pages=35,
        text="建设工程技术服务合同\n发包人：国家管网\n承包人：青岛雅合",
    )["role"] == "合同封面"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=2, total_doc_pages=35,
        text="目 录\n第一章 合同范围......1\n第二章 合同价款......3\n第三章 验收标准......12",
    )["role"] == "目录页"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=4, total_doc_pages=35,
        text="第三条 合同价款：签约合同价为人民币 1,850,000.00 元（大写：壹佰捌拾伍万元整）",
    )["role"] == "合同金额"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=18, total_doc_pages=35,
        text="分项报价明细表\n阴极保护阳极床 单价 120000 合价 600000\n1\n2\n3\n4",
    )["role"] == "分项报价清单"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=24, total_doc_pages=35,
        text="拟投入主要人员名单\n项目经理：郑朋磊 职称：高级工程师 执业证书：CP3",
    )["role"] == "关键人员页"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=29, total_doc_pages=35,
        text="附件2 技术规范与执行标准 GB/T 21448-2017 埋地钢质管道阴极保护技术规范",
    )["role"] == "技术规范/附件"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=31, total_doc_pages=35,
        text="（以下无正文，为合同签署页）甲方盖章 乙方盖章 法定代表人签字",
        has_red_seal=True,
    )["role"] == "合同签章页"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=33, total_doc_pages=35,
        text="国家税务总局 增值税专用发票 发票号码：24372000000188962315 价税合计 ¥1,850,000.00 税额 104,716.98",
    )["role"] == "发票"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=34, total_doc_pages=35,
        text="工程竣工验收单 验收结论：合格，同意交付使用",
    )["role"] == "验收报告"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=12, total_doc_pages=35,
        text="第八条 保密与不可抗力：双方应当严格遵守保密义务，因不可抗力导致的延误双方协商处理。",
    )["role"] == "通用/专用条款"
    assert classify_page_role_at_ocr(
        filename="HT-24-01合同.pdf", page_no=35, total_doc_pages=35,
        text="  ",
    )["role"] == "空白/无字页"

    # 2. Priority-protected prompt assembly: even when pages 2..30 have huge general clauses exceeding MAX_PROMPT_CHARS,
    #    late core pages (p31 BOQ, p33 stamp, p34 embedded invoice, p35 acceptance) MUST survive and stay in reading order!
    pe = PlannedEntity(
        entity_id="ent-mixed",
        group_key="ht-24-mixed",
        title="混扫大合同测试",
        contract_code="HT-24-99",
        sign_year=2024,
        verification_status="auto_indexed",
        ledger_facts={},
        doc_count=1,
    )
    pages_36 = []
    pages_36.append({
        "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 1, "total_doc_pages": 36,
        "has_red_seal": False, "text": "建设工程合同 封面 HT-24-99",
        "pre_role": "合同封面", "pre_tier": "core", "pre_priority": 92,
    })
    for pno in range(2, 31):
        pages_36.append({
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": pno, "total_doc_pages": 36,
            "has_red_seal": False, "text": f"通用条款第{pno}页 " + ("保密与违约责任条款内容。" * 300),
            "pre_role": "通用/专用条款", "pre_tier": "aux", "pre_priority": 20,
        })
    pages_36.extend([
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 31, "total_doc_pages": 36,
            "has_red_seal": False, "text": "分项报价明细表 阴极保护 68.50万元 排流治理 35.84万元",
            "pre_role": "分项报价清单", "pre_tier": "core", "pre_priority": 95,
        },
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 32, "total_doc_pages": 36,
            "has_red_seal": False, "text": " ",
            "pre_role": "空白/无字页", "pre_tier": "aux", "pre_priority": 0,
        },
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 33, "total_doc_pages": 36,
            "has_red_seal": True, "text": "签署页 甲方盖章 乙方盖章 2024-05-12",
            "pre_role": "合同签章页", "pre_tier": "core", "pre_priority": 99,
        },
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 34, "total_doc_pages": 36,
            "has_red_seal": False, "text": "增值税专用发票 价税合计 ¥1,043,400.00",
            "pre_role": "发票", "pre_tier": "core", "pre_priority": 100,
        },
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 35, "total_doc_pages": 36,
            "has_red_seal": False, "text": "竣工验收单 合格",
            "pre_role": "验收报告", "pre_tier": "core", "pre_priority": 98,
        },
        {
            "document_id": "doc-mix", "filename": "混扫合同.pdf", "page_no": 36, "total_doc_pages": 36,
            "has_red_seal": False, "text": "项目经理：郑朋磊 CP3 职称证书",
            "pre_role": "关键人员页", "pre_tier": "core", "pre_priority": 93,
        },
    ])

    payload_str, _ = _assemble_prompt_payload(pe, pages_36)
    payload_obj = json.loads(payload_str)
    included_pnos = [blk["page_no"] for blk in payload_obj["pages"]]
    assert included_pnos == sorted(included_pnos)
    for must_keep in (1, 31, 33, 34, 35, 36):
        assert must_keep in included_pnos
    assert 32 not in included_pnos
    assert any(blk["page_no"] == 31 and blk["pre_role"] == "分项报价清单" for blk in payload_obj["pages"])

    # 3. Two-stage merge: EVERY page keeps its role (core or aux), DeepSeek refines core pages,
    #    unconfirmed Stage-1 body guesses demote cleanly, and ONLY core pages enter `core_key_pages_by_doc`!
    stage1_pages = [
        {"document_id": "d1", "page_no": 1, "pre_role": "合同封面", "has_red_seal": False},
        {"document_id": "d1", "page_no": 2, "pre_role": "目录页", "has_red_seal": False},
        {"document_id": "d1", "page_no": 4, "pre_role": "合同金额", "has_red_seal": False},
        {"document_id": "d1", "page_no": 9, "pre_role": "合同金额", "has_red_seal": False},
        {"document_id": "d1", "page_no": 12, "pre_role": "通用/专用条款", "has_red_seal": False},
        {"document_id": "d1", "page_no": 20, "pre_role": "合同签章页", "has_red_seal": True},
        {"document_id": "d1", "page_no": 21, "pre_role": "发票", "has_red_seal": False},
    ]
    stage2_verified = [
        {"document_id": "d1", "page_no": 1, "page_role": "合同封面"},
        {"document_id": "d1", "page_no": 4, "page_role": "分项报价清单"},
        {"document_id": "d1", "page_no": 20, "page_role": "合同签章页"},
    ]
    merged = merge_two_stage_page_roles(stage1_pages, stage2_verified, llm_refined=True)
    assert merged["all_page_roles"][("d1", 1)] == "合同封面"
    assert merged["all_page_roles"][("d1", 2)] == "目录页"
    assert merged["all_page_roles"][("d1", 4)] == "分项报价清单"
    assert merged["all_page_roles"][("d1", 9)] == "通用/专用条款"
    assert merged["all_page_roles"][("d1", 12)] == "通用/专用条款"
    assert merged["all_page_roles"][("d1", 20)] == "合同签章页"
    assert merged["all_page_roles"][("d1", 21)] == "发票"
    # `分项报价清单` (page 4) stays tagged on archive_pages but is excluded from default bid selection.pages
    assert merged["core_key_pages_by_doc"] == {"d1": [1, 20, 21]}
    assert is_auxiliary_page_role("通用/专用条款") is True
    assert is_auxiliary_page_role("分项报价清单") is False


def test_uploads_detect_type_accepts_benign_startxref_pdf_and_rejects_corrupt_or_encrypted(tmp_path):
    from pypdf import PdfWriter
    from company_bid.platform.uploads import IncomingFile, LibraryProblem, detect_type

    # 1. Valid PDF whose startxref pointer is off by +1 byte (real-world WPS/scanner quirk that fails pypdf strict=True)
    good_pdf = _make_fast_text_pdf([["Order HT-26-13 Reference Electrode"]])
    # Perturb the startxref numeric offset slightly so strict=True raises PdfReadError while strict=False + pypdfium2 recover cleanly
    idx = good_pdf.rfind(b"startxref\n")
    assert idx > 0
    end_idx = good_pdf.find(b"\n%%EOF", idx)
    orig_off = int(good_pdf[idx + len(b"startxref\n"):end_idx])
    shifted_pdf = good_pdf[:idx + len(b"startxref\n")] + str(orig_off + 2).encode("ascii") + good_pdf[end_idx:]
    p_shifted = tmp_path / "wps_quirk.pdf"
    p_shifted.write_bytes(shifted_pdf)
    inc_shifted = IncomingFile(p_shifted, p_shifted.name, sha256(shifted_pdf).hexdigest(), len(shifted_pdf))
    assert detect_type(inc_shifted, frozenset({"pdf"})) == "pdf"

    # 2. Truly corrupted %PDF- file MUST still be rejected with upload_corrupted
    corrupt_bytes = b"%PDF-1.7\nthis is definitely not a valid pdf structure\n%%EOF"
    p_corrupt = tmp_path / "broken.pdf"
    p_corrupt.write_bytes(corrupt_bytes)
    inc_corrupt = IncomingFile(p_corrupt, p_corrupt.name, sha256(corrupt_bytes).hexdigest(), len(corrupt_bytes))
    with pytest.raises(LibraryProblem) as exc_corrupt:
        detect_type(inc_corrupt, frozenset({"pdf"}))
    assert exc_corrupt.value.code == "upload_corrupted"

    # 3. Password-encrypted PDF MUST still be rejected with upload_encrypted
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret123")
    enc_buf = BytesIO()
    writer.write(enc_buf)
    enc_bytes = enc_buf.getvalue()
    p_enc = tmp_path / "encrypted.pdf"
    p_enc.write_bytes(enc_bytes)
    inc_enc = IncomingFile(p_enc, p_enc.name, sha256(enc_bytes).hexdigest(), len(enc_bytes))
    with pytest.raises(LibraryProblem) as exc_enc:
        detect_type(inc_enc, frozenset({"pdf"}))
    assert exc_enc.value.code == "upload_encrypted"


def test_batch_enricher_offline_end_to_end_pg(actors, tmp_path, monkeypatch):
    db, store_root, _, (admin_user, admin), (_, member) = actors
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    library = Library(db, store_root / "store")

    # Build tiny 2-contract pilot folder (1 hot 2023 showcase + 1 hot 2024 contract)
    drive = tmp_path / "pilot-drive"
    y23 = drive / "2023年合同扫描件"
    y24 = drive / "2024年合同扫描件"
    y23.mkdir(parents=True)
    y24.mkdir(parents=True)
    sc = _create_showcase_23_103(y23)

    c24 = y24 / "HT-24-01"
    c24.mkdir()
    (c24 / "HT-24-01_合同扫描件.pdf").write_bytes(_make_fast_text_pdf([
        ["Contract HT-24-01 Cover Date: 2024-05-12"],
        ["Amount WAN: 185.00 Scope of Work"],
        ["Signature Page Official Seal"],
    ]))

    ledger = drive / "合同统计" / "台账.xlsx"
    write_simple_xlsx(
        ledger,
        "合同统计",
        [
            ["合同编号", "简码", "项目名称", "甲方", "合同金额(元)", "签订日期"],
            [sc["contract_code"], sc["short_code"], sc["title"], sc["client"], sc["amount_yuan"], sc["sign_date"]],
            ["HT-24-01", "", "2024阴保试点项目", "国家管网西北公司", 1850000, "2024-05-12"],
        ],
    )
    apply_contract_drive_sync(library, admin_user["user_id"], drive, ledger_path=ledger, hot_since_year=2023)

    # Mark HT-24-01 as human_verified to guarantee enricher NEVER touches it
    ht24_eid = entity_id_for("performance_contract", "ht-24-01")
    admin.patch(
        f"/company/entities/{ht24_eid}/card",
        json={"verification_status": "human_verified", "review_note": "已人工锁定"},
    )

    # Member must get 404 on batch enrich endpoints
    assert member.post("/company/archive/batch-enrich/estimate", json={"limit": 10}).status_code == 404

    # Estimate only targets unverified 23-103 (skips human_verified HT-24-01)
    est = estimate_batch_enrichment(library, admin_user["user_id"], hot_since_year=2023, limit=10)
    assert est["counts"]["target_entities"] == 1
    assert est["entities"][0]["contract_code"] == "HT-2303C0103"

    # Run offline enrichment
    job = run_batch_enrichment(library, admin_user["user_id"], hot_since_year=2023, limit=10)
    assert job["status"] == "completed"
    assert job["enriched_entities"] == 1
    assert job["failed_entities"] == 0

    # Verify entity upgraded to ai_extracted and key pages tagged
    ent_list = admin.get("/company/entities?keyword=HT-2303C0103").json()["items"]
    assert len(ent_list) == 1
    assert ent_list[0]["verification_status"] == "ai_extracted"
    assert "contract_stamp" not in ent_list[0]["missing_flags"]

    # Second estimate skips already ai_extracted unless include_ai_extracted=True
    est2 = estimate_batch_enrichment(library, admin_user["user_id"], hot_since_year=2023, limit=10)
    assert est2["counts"]["target_entities"] == 0
    est3 = estimate_batch_enrichment(
        library, admin_user["user_id"], hot_since_year=2023, limit=10, include_ai_extracted=True
    )
    assert est3["counts"]["target_entities"] == 1
