"""Tests for expanded personnel/performance resume fields, PackageIndex pass-through,
Excel ledger sync columns, enricher verification, and AI resume/certificate extraction.
"""

from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

from docx import Document
from PIL import Image
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "experiments" / "deepseek_harness") not in sys.path:
    sys.path.insert(0, str(ROOT / "experiments" / "deepseek_harness"))

from package_index import PackageIndex  # type: ignore[import-not-found]
from company_bid.platform import api as platform_api
from company_bid.platform import personnel_resume_extractor as prex
from company_bid.platform.archive_batch_enricher import (
    ContractEnrichmentOutput,
    verify_enrichment_against_text,
)
from company_bid.platform.contract_drive_sync import load_contract_ledger
from company_bid.platform.library_m3 import STRUCTURED_FACT_LABELS, _clean_structured_facts


def test_clean_structured_facts_accepts_all_new_resume_and_contact_fields_beyond_32():
    payload = {
        # All 17 new keys + existing keys (total 35+ keys in one card)
        "person_name": "王力志",
        "gender": "男",
        "birth_month": "1978-05",
        "phone": "13800138000",
        "work_start_year": "2001",
        "education": "本科",
        "graduation_year": "2001",
        "graduation_school": "中国石油大学（华东）",
        "graduation_major": "机电一体化技术",
        "role_title": "项目经理",
        "title_level": "工程师（中级）",
        "title_major": "机电工程",
        "title_cert_no": "鲁中201800123",
        "registered_cert_name": "二级注册建造师",
        "registered_major": "机电工程",
        "registered_cert_no": "鲁2372019202388888",
        "safety_cert_no": "鲁建安B(2023)8019853",
        "cp_level": "CP3",
        "certificate_name": "高压电工证",
        "certificate_level": "高级",
        "certificate_no": "DG-2020-001",
        "initial_issue_date": "2019-06-01",
        "social_security_period": "2026-01 至 2026-06",
        "has_social_security": True,
        "has_labor_contract": True,
        "employment_status": "active",
        "dispatch_status": "available",
        "current_project": "",
        "available_after": "2026-12-31",
        "contract_code": "HT-25-01",
        "client_name": "国家管网集团联合管道有限责任公司西部分公司",
        "client_contact_name": "张工",
        "client_contact_phone": "0991-88886666",
        "project_overview": "玛纳斯压气站区域阴极保护智慧化改造",
        "contract_amount_wan": 116.2057,
        "signed_year": "2025",
    }
    cleaned = _clean_structured_facts(payload)
    assert len(cleaned) >= 34
    assert cleaned["education"] == "本科"
    assert cleaned["graduation_school"] == "中国石油大学（华东）"
    assert cleaned["registered_major"] == "机电工程"
    assert cleaned["safety_cert_no"] == "鲁建安B(2023)8019853"
    assert cleaned["client_contact_name"] == "张工"
    assert cleaned["client_contact_phone"] == "0991-88886666"
    assert cleaned["project_overview"] == "玛纳斯压气站区域阴极保护智慧化改造"

    # Unknown keys must still be rejected
    with pytest.raises(ValueError):
        _clean_structured_facts({"unknown_random_key": "abc"})

    # Every key in STRUCTURED_FACT_LABELS includes all new keys
    for key in (
        "gender",
        "phone",
        "work_start_year",
        "education",
        "graduation_year",
        "graduation_school",
        "graduation_major",
        "title_level",
        "title_major",
        "title_cert_no",
        "registered_cert_name",
        "registered_cert_no",
        "safety_cert_no",
        "cp_level",
        "client_contact_name",
        "client_contact_phone",
        "project_overview",
    ):
        assert key in STRUCTURED_FACT_LABELS


def test_package_index_exposes_personnel_resume_fields_and_linked_contract_contacts():
    pers_sha = "a" * 64
    perf_sha = "b" * 64
    evidence = {
        "ev-pers-1": {
            "evidence_id": "ev-pers-1",
            "sha256": pers_sha,
            "description": "王力志 二级建造师 社保证明 劳动合同",
            "structured_facts": {
                "person_name": "王力志",
                "gender": "男",
                "birth_month": "1978-05",
                "phone": "13800138000",
                "work_start_year": "2001",
                "education": "本科",
                "graduation_year": "2001",
                "graduation_school": "中国石油大学（华东）",
                "graduation_major": "机电一体化技术",
                "role_title": "项目经理",
                "title_level": "工程师（中级）",
                "title_major": "机电工程",
                "title_cert_no": "鲁中201800123",
                "registered_cert_name": "二级注册建造师",
                "registered_major": "机电工程",
                "registered_cert_no": "鲁2372019202388888",
                "safety_cert_no": "鲁建安B(2023)8019853",
                "cp_level": "CP3",
                "social_security_period": "2026-01 至 2026-06",
                "has_social_security": True,
                "has_labor_contract": True,
                "employment_status": "active",
                "dispatch_status": "available",
            },
        },
        "ev-perf-1": {
            "evidence_id": "ev-perf-1",
            "sha256": perf_sha,
            "description": "西部管道乌鲁木齐分公司玛纳斯压气站区域阴保智慧化改造项目 合同签章页 发票 验收报告",
            "structured_facts": {
                "contract_code": "HT-25-01",
                "client_name": "国家管网集团联合管道有限责任公司西部分公司",
                "client_contact_name": "李主任",
                "client_contact_phone": "0991-66668888",
                "contract_amount_wan": 116.2057,
                "signed_year": "2025",
                "service_start_date": "2025-03-01",
                "service_end_date": "2025-11-30",
                "project_manager_name": "王力志",
                "project_overview": "玛纳斯压气站区域阴保智慧化改造",
                "has_contract_stamp": True,
                "has_invoice": True,
                "has_acceptance": True,
            },
        },
    }
    groups = {
        "pers-wanglizhi": {
            "group_id": "pers-wanglizhi",
            "category": "personnel_social_security",
            "title": "王力志",
            "evidence_ids": ["ev-pers-1"],
        },
        "perf-manas": {
            "group_id": "perf-manas",
            "category": "performance_contract",
            "title": "西部管道乌鲁木齐分公司玛纳斯压气站区域阴保智慧化改造项目",
            "evidence_ids": ["ev-perf-1"],
            "personnel_roles": [
                {
                    "person_entity_id": "pers-wanglizhi",
                    "person_name": "王力志",
                    "role_category": "project_manager",
                    "role_name": "项目经理",
                    "binding_status": "confirmed",
                    "evidence_source": "document_attested",
                }
            ],
        },
    }

    idx = PackageIndex(groups, evidence, ocr_rows=[])
    p_card = idx.cards["pers-wanglizhi"]
    assert p_card["person_name"] == "王力志"
    assert p_card["gender"] == "男"
    assert p_card["birth_month"] == "1978-05"
    assert p_card["work_start_year"] == "2001"
    assert p_card["education"] == "本科"
    assert p_card["graduation_year"] == "2001"
    assert p_card["graduation_school"] == "中国石油大学(华东)"
    assert p_card["graduation_major"] == "机电一体化技术"
    assert p_card["title_level"] == "工程师(中级)"
    assert p_card["title_major"] == "机电工程"
    assert p_card["title_cert_no"] == "鲁中201800123"
    assert p_card["registered_cert_name"] == "二级注册建造师"
    assert p_card["registered_major"] == "机电工程"
    assert p_card["registered_cert_no"] == "鲁2372019202388888"
    assert p_card["safety_cert_no"] == "鲁建安B(2023)8019853"
    assert p_card["cp_level"] == "CP3"
    assert "二级注册建造师" in p_card["certificates"]
    assert p_card["highest_title"] == "中级"

    # Contract card carries owner contact + overview + dates
    c_card = idx.cards["perf-manas"]
    assert c_card["client_contact_name"] == "李主任"
    assert c_card["client_contact_phone"] == "0991-66668888"
    assert c_card["project_overview"] == "玛纳斯压气站区域阴保智慧化改造"
    assert c_card["service_start_date"] == "2025-03-01"
    assert c_card["service_end_date"] == "2025-11-30"

    # Cross-linked related_performances on personnel card includes owner contact + overview
    assert len(p_card["related_performances"]) == 1
    rp = p_card["related_performances"][0]
    assert rp["owner"] == "国家管网集团联合管道有限责任公司西部分公司"
    assert rp["client_contact_name"] == "李主任"
    assert rp["client_contact_phone"] == "0991-66668888"
    assert rp["project_overview"] == "玛纳斯压气站区域阴保智慧化改造"
    assert rp["service_start_date"] == "2025-03-01"
    assert rp["service_end_date"] == "2025-11-30"

    # Searchable text indexes education / graduation_school / registered_major
    hits = idx.search_personnel(query="中国石油大学 本科 机电工程")
    assert hits["total"] == 1
    assert hits["items"][0]["group_id"] == "pers-wanglizhi"

    # Verified card overlay preserves all new personnel & performance fields
    idx_overlay = PackageIndex(
        groups,
        evidence,
        ocr_rows=[],
        verified_cards={
            "pers-wanglizhi": {
                "source_sha256": [pers_sha],
                "education": "硕士",
                "graduation_school": "山东大学",
                "safety_cert_no": "鲁建安B(2024)9999999",
            },
            "perf-manas": {
                "source_sha256": [perf_sha],
                "client_contact_name": "王科长",
                "client_contact_phone": "0991-77779999",
                "project_overview": "站场阴保智慧改造（核定版）",
            },
        },
    )
    assert idx_overlay.cards["pers-wanglizhi"]["education"] == "硕士"
    assert idx_overlay.cards["pers-wanglizhi"]["graduation_school"] == "山东大学"
    assert idx_overlay.cards["pers-wanglizhi"]["safety_cert_no"] == "鲁建安B(2024)9999999"
    assert idx_overlay.cards["perf-manas"]["client_contact_phone"] == "0991-77779999"
    assert idx_overlay.cards["pers-wanglizhi"]["related_performances"][0]["client_contact_name"] == "王科长"
    assert idx_overlay.cards["pers-wanglizhi"]["related_performances"][0]["client_contact_phone"] == "0991-77779999"


def test_contract_drive_sync_ledger_parses_contact_and_overview_columns(tmp_path: Path):
    csv_path = tmp_path / "ledger.csv"
    csv_path.write_text(
        "合同编号,项目名称,甲方名称,发包人联系人,发包人联系电话,合同金额(万元),签订日期,项目经理,工程概况\n"
        "HT-25-001,玛纳斯站阴保改造,国家管网西部分公司,李主任,0991-66668888,116.2057,2025-04-12,王力志,压气站区域阴保智慧化改造\n",
        encoding="utf-8-sig",
    )
    lookup, records, meta = load_contract_ledger(csv_path)
    assert meta["rows_read"] == 1
    assert len(records) == 1
    rec = records[0]
    assert rec.contract_code == "HT-25-001"
    assert rec.client_contact_name == "李主任"
    assert rec.client_contact_phone == "0991-66668888"
    assert rec.project_overview == "压气站区域阴保智慧化改造"
    assert lookup["HT-25-001"].client_contact_phone == "0991-66668888"


def test_batch_enricher_verifies_client_contact_and_rejects_redacted_placeholders():
    source_text = (
        "合同编号：HT-25-001\n"
        "发包人：国家管网集团西部分公司\n"
        "甲方联系人：张伟 联系电话：0991-55551234\n"
        "工程概况：完成玛纳斯压气站区域阴保智慧化改造。\n"
        "合同总价：116.2057万元\n"
    )
    extracted = ContractEnrichmentOutput(
        contract_code="HT-25-001",
        client_name="国家管网集团西部分公司",
        client_contact_name="张伟",
        client_contact_phone="0991-55551234",
        project_overview="完成玛纳斯压气站区域阴保智慧化改造",
        contract_amount_wan=116.2057,
        signed_year=2025,
    )
    verified = verify_enrichment_against_text(extracted, source_text, valid_doc_pages={})
    assert verified["verified_facts"]["client_contact_name"] == "张伟"
    assert verified["verified_facts"]["client_contact_phone"] == "0991-55551234"
    assert verified["verified_facts"]["project_overview"] == "完成玛纳斯压气站区域阴保智慧化改造"

    # Reject hallucinated / redacted placeholder contact
    bad = ContractEnrichmentOutput(
        client_contact_name="[已脱敏]",
        client_contact_phone="13999999999",
    )
    verified_bad = verify_enrichment_against_text(bad, source_text, valid_doc_pages={})
    assert "client_contact_name" not in verified_bad["verified_facts"]
    assert "client_contact_phone" not in verified_bad["verified_facts"]


def test_docx_resume_extractor_handles_merged_cells_multi_person_focus_and_placeholders(
    tmp_path: Path, monkeypatch
):
    docx_path = tmp_path / "old_resumes.docx"
    doc = Document()
    doc.add_heading("主要人员简历表", level=1)

    # First table: another person (should be deprioritized when hint is 王力志)
    t1 = doc.add_table(rows=2, cols=4)
    t1.rows[0].cells[0].text = "姓名"
    t1.rows[0].cells[1].text = "高桂飞"
    t1.rows[0].cells[2].text = "学历"
    t1.rows[0].cells[3].text = "大专"
    t1.rows[1].cells[0].text = "毕业学校"
    merged_t1 = t1.rows[1].cells[1].merge(t1.rows[1].cells[3])
    merged_t1.text = "2008年毕业于青岛理工大学机械专业"

    # Second table: target person 王力志 with merged graduation cell + experience rows
    t2 = doc.add_table(rows=5, cols=6)
    r0 = t2.rows[0].cells
    r0[0].text, r0[1].text, r0[2].text, r0[3].text, r0[4].text, r0[5].text = (
        "姓名", "王力志", "年龄", "48岁", "学历", "本科"
    )
    r1 = t2.rows[1].cells
    r1[0].text, r1[1].text, r1[2].text, r1[3].text = "职称", "工程师（中级）", "职务", "项目经理"
    r1[4].text, r1[5].text = "建造师专业", "机电工程"
    r2 = t2.rows[2].cells
    r2[0].text = "安全生产考核合格证书"
    r2[1].merge(r2[5]).text = "鲁建安B(2023)8019853"
    r3 = t2.rows[3].cells
    r3[0].text = "毕业学校"
    r3[1].merge(r3[5]).text = "2001年毕业于中国石油大学（华东）机电一体化技术专业"
    r4 = t2.rows[4].cells
    r4[0].text = "2025年"
    r4[1].text = "玛纳斯压气站区域阴保智慧化改造项目"
    r4[2].text = "区域阴保智慧化改造"
    r4[3].text = "项目经理"
    r4[4].merge(r4[5]).text = "国家管网西部分公司 李主任 0991-66668888"

    doc.save(str(docx_path))

    digest = prex.extract_docx_resume_text(docx_path, filename="old_resumes.docx", person_name_hint="王力志")
    assert digest["file_type"] == "docx"
    # 王力志's table must appear BEFORE 高桂飞's table due to person_name_hint prioritization
    assert digest["text"].index("王力志") < digest["text"].index("高桂飞")
    # Horizontal merged cell text should NOT be repeated 5 times on the same row
    assert digest["text"].count("鲁建安B(2023)8019853") == 1

    # Stub json_call to verify normalization, placeholder filtering, and response shape
    captured: dict = {}

    def _fake_json_call(library, operation, payload, instructions, schema_cls, max_tokens=2800):
        captured["operation"] = operation
        captured["payload"] = payload
        return prex.ExtractedPersonnelResumeOutput(
            person_name="王力志",
            gender="男",
            birth_month="1978年5月",
            work_start_year="2001年",
            education="大学本科",
            graduation_year="2001年",
            graduation_school="中国石油大学（华东）",
            graduation_major="机电一体化技术",
            title_level="工程师（中级）",
            title_major="【待办-P2-#9】",  # placeholder must be stripped!
            registered_cert_name="二级注册建造师",
            registered_major="机电工程",
            safety_cert_no="鲁建安B(2023)8019853",
            certificate_no="____",  # placeholder must be stripped!
            project_hints=[
                prex.ExtractedResumeProjectHint(
                    project_name="玛纳斯压气站区域阴保智慧化改造项目",
                    period="2025年",
                    role_name="项目经理",
                    project_overview="区域阴保智慧化改造",
                    client_contact="国家管网西部分公司 李主任 0991-66668888",
                )
            ],
            extraction_summary="已从旧简历表提取王力志的学历、毕业院校、二级建造师专业及安全B证号。",
        )

    monkeypatch.setattr(prex, "json_call", _fake_json_call)
    dummy_lib = SimpleNamespace(temporary_root=tmp_path)
    res = prex.extract_personnel_resume(
        dummy_lib,
        docx_path,
        filename="old_resumes.docx",
        file_kind="docx",
        person_name_hint="王力志",
    )

    assert captured["operation"] == "personnel_resume_extract"
    assert captured["payload"]["person_name_hint"] == "王力志"
    assert res["facts"]["education"] == "本科"
    assert res["facts"]["birth_month"] == "1978-05"
    assert res["facts"]["work_start_year"] == "2001"
    assert res["facts"]["graduation_year"] == "2001"
    assert res["facts"]["graduation_school"] == "中国石油大学（华东）"
    assert res["facts"]["registered_major"] == "机电工程"
    assert res["facts"]["safety_cert_no"] == "鲁建安B(2023)8019853"
    assert "title_major" not in res["facts"]
    assert "certificate_no" not in res["facts"]
    assert len(res["project_hints"]) == 1
    assert "0991-66668888" in res["project_hints"][0]["client_contact"]


def test_image_resume_extractor_uses_official_ocr_cache_pipeline(tmp_path: Path, monkeypatch):
    img_path = tmp_path / "diploma.png"
    Image.new("RGB", (320, 200), color=(255, 255, 255)).save(img_path)

    ocr_called = {"count": 0}

    def _fake_read_page(library, png_path, image_sha, backend):
        ocr_called["count"] += 1
        assert png_path.is_file()
        assert len(image_sha) == 64
        return {
            "text": "毕业证书 姓名：王力志 2001年毕业于中国石油大学（华东）机电一体化技术专业 本科",
            "ocr_status": "recognized",
            "ocr_error_code": None,
            "called": 1,
        }

    def _fake_json_call(library, operation, payload, instructions, schema_cls, max_tokens=2800):
        assert "中国石油大学（华东）" in payload["document_text"]
        return prex.ExtractedPersonnelResumeOutput(
            person_name="王力志",
            education="本科",
            graduation_year="2001",
            graduation_school="中国石油大学（华东）",
            graduation_major="机电一体化技术",
            extraction_summary="已从毕业证书扫描件识别学历与毕业院校专业。",
        )

    monkeypatch.setattr(prex.assistant_provider, "backend", lambda: "offline")
    monkeypatch.setattr(prex.assistant_ocr, "read_page", _fake_read_page)
    monkeypatch.setattr(prex, "json_call", _fake_json_call)

    dummy_lib = SimpleNamespace(temporary_root=tmp_path)
    res = prex.extract_personnel_resume(
        dummy_lib,
        img_path,
        filename="diploma.png",
        file_kind="image",
        person_name_hint="王力志",
    )
    assert ocr_called["count"] == 1
    assert res["file_type"] == "image"
    assert res["facts"]["education"] == "本科"
    assert res["facts"]["graduation_school"] == "中国石油大学（华东）"


def test_upload_path_allows_personnel_resume_extract_above_16kb():
    assert platform_api._UPLOAD_PATH.search("/company/personnel-resume/extract") is not None
