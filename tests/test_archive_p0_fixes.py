"""Focused regression tests for P0 archive summary, intake verification, retrieval and caching fixes."""
from __future__ import annotations

from datetime import date
import json
import struct
from types import SimpleNamespace

import pytest

from company_bid.archive_fact_verifier import (
    as_optional_bool,
    as_truthy_bool,
    infer_filename_hints,
    verify_amount_wan,
    verify_date,
    verify_year,
)
from company_bid.platform import archive_assistant_intake as intake_mod
from company_bid.platform import archive_assistant_provider as provider_mod
from company_bid.platform.library_m3 import _clean_structured_facts, _structured_facts_summary
from experiments.deepseek_harness import knowledge
from experiments.deepseek_harness.package_index import PackageIndex


@pytest.mark.parametrize(
    ("proposed", "source", "expected"),
    [
        (18.896938, "合同含税总价：¥188,969.38元", True),
        (18.90, "含税金额为 188,969.38 元", True),
        (18.896938, "人民币壹拾捌万捌仟玖佰陆拾玖元叁角捌分", True),
        (132.762, "总价款：人民币壹佰叁拾贰万柒仟陆佰贰拾元整", True),
        (43.577651, "| 合计(元) | 435,776.51 |", True),
        (12500, "合同金额：1.25亿元", True),
        (19.8969, "含税金额：188,969.38元", False),
        (188.97, "含税金额：188,969.38元", False),
        (18.95, "含税金额：188,969.38元", False),
        (18.90, "", False),
        (True, "含税金额：1万元", False),
    ],
)
def test_verify_amount_wan_normalization_and_hallucination_rejection(proposed, source, expected):
    ok, _ = verify_amount_wan(proposed, source)
    assert ok is expected


@pytest.mark.parametrize(
    ("proposed", "source", "expected"),
    [
        ("2024-05-23", "签署日期：二〇二四年五月二十三日", True),
        ("2029-03-19", "Expires: March 19, 2029", True),
        ("2028-11-05", "Valid through 5th Nov, 2028", True),
        ("2028-01", "有效期至 2028年1月31日", True),
        ("2029-03-20", "Expires: March 19, 2029", False),
        ("2025-05-23", "签署日期：二〇二四年五月二十三日", False),
        ("2025-03-22", "有效期至 2028-03-22", False),
    ],
)
def test_verify_date_normalization_and_back_calculation_rejection(proposed, source, expected):
    ok, _ = verify_date(proposed, source)
    assert ok is expected


def test_verify_year_and_bool_helpers():
    assert verify_year(2024, "签署日期：二〇二四年五月二十三日")[0] is True
    assert verify_year(2025, "签署日期：二〇二四年五月二十三日")[0] is False
    assert as_truthy_bool(True) is True
    assert as_truthy_bool("是") is True
    assert as_truthy_bool("否") is False
    assert as_optional_bool("是") is True
    assert as_optional_bool("否") is False
    assert as_optional_bool("未知") is None


def test_infer_filename_hints_for_personnel_and_qualifications():
    h1 = infer_filename_hints("02_谢超_中级职称证书_腐蚀与防护.png", "personnel_social_security")
    assert h1["person_name"] == "谢超"
    assert h1["certificate_level"] == "中级"
    assert h1["page_role"] == "职称证书"

    h2 = infer_filename_hints("04_谢超_CAP阴极保护二级_CPL2.png", "personnel_social_security")
    assert h2["person_name"] == "谢超"
    assert h2["certificate_level"] == "CPL2"
    assert h2["page_role"] == "专业认证"

    h3 = infer_filename_hints("03_孙善飞_预算员证_安装电气_有效期2028-03-21.png", "personnel_social_security")
    assert h3["valid_through"] == "2028-03-21"
    assert h3["certificate_name"] == "预算员证"

    h4 = infer_filename_hints("04_孙善飞_历史单位参保证明_2025-10至2026-12.png", "personnel_social_security")
    assert h4["has_social_security"] is True
    assert h4["page_role"] == "社保证明"
    assert h4["social_security_period"] == "2025-10至2026-12"

    h5 = infer_filename_hints("02_安全生产许可证_已过期_2026-10-16.png", "qualification_certificate")
    assert h5["valid_through"] == "2026-10-16"
    assert h5["certificate_name"] == "安全生产许可证"


def test_package_index_fixes_ss_bool_legacy_chinese_and_cert_dedup():
    groups = {
        "g-sun": {"group_id": "g-sun", "category": "personnel_social_security", "title": "孙善飞 · 人员资质",
                  "evidence_ids": ["e1", "e2"]},
        "g-perf": {"group_id": "g-perf", "category": "performance_contract", "title": "管道检测项目",
                   "evidence_ids": ["p1"]},
    }
    evidence = {
        "e1": {
            "evidence_id": "e1", "group_id": "g-sun", "sha256": "1" * 64, "page_role": "专业技术资格证书",
            "description": "证书名称：专业技术资格证书（腐蚀与防护工程师·检测）",
            "structured_facts": {
                "person_name": "孙善飞",
                "certificate_name": "专业技术资格证书（腐蚀与防护工程师·检测）",
                "employment_status": "active",
                "dispatch_status": "available",
            },
        },
        "e2": {
            "evidence_id": "e2", "group_id": "g-sun", "sha256": "2" * 64, "page_role": "",
            "description": "套包：孙善飞 · 人员资质 | 含社保证明：是",
            "structured_facts": {"has_social_security": True, "has_labor_contract": "是"},
        },
        "p1": {
            "evidence_id": "p1", "group_id": "g-perf", "sha256": "3" * 64, "page_role": "其他页",
            "description": "套包：管道检测项目 | 业主/采购单位：某分公司 | 服务范围/专业：阴保检测 | 补充说明：合同编号 HT-2025-0001",
            "structured_facts": {
                "client_name": "某分公司",
                "service_scope": "阴保检测",
                "has_acceptance": "是",
                "has_contract_stamp": "否",
                "remarks": "合同编号 HT-2025-0001",
            },
        },
    }
    index = PackageIndex(groups, evidence)
    person = index.cards["g-sun"]
    assert person["has_recent_social_security"] is True
    assert person["has_labor_contract"] is True
    assert len(person["certificates"]) == 1
    assert index.summary()["personnel"]["with_recent_social_security"] == 1
    assert index.summary()["personnel"]["with_labor_contract"] == 1

    perf = index.cards["g-perf"]
    assert perf["page_roles"]["has_acceptance"] is True
    assert perf["page_roles"]["has_contract_stamp"] is False
    # Clean embedding text drops duplicate title and contract code; BM25 still finds exact code.
    emb = index.embedding_documents()["g-perf"]
    assert emb.count("管道检测项目") == 1
    assert "HT-2025-0001" not in emb
    assert index.search_performances(query="HT-2025-0001")["items"][0]["group_id"] == "g-perf"


def test_package_index_semantic_threshold_keeps_042_and_caps_top_k():
    groups, evidence, vectors = {}, {}, {}
    # Create 10 performances with cosines descending from 0.90 to 0.36, plus 1 orthogonal (0.0)
    for i in range(11):
        gid = f"p-{i:02d}"
        eid = f"e-{i:02d}"
        groups[gid] = {"group_id": gid, "category": "performance_contract", "title": f"合同{i}", "evidence_ids": [eid]}
        evidence[eid] = {"evidence_id": eid, "group_id": gid, "sha256": f"{i:064x}", "page_role": "合同首页",
                         "description": "", "structured_facts": {}}
        x = 0.0 if i == 10 else round(0.45 - i * 0.01, 4)  # all below old 0.48 threshold!
        y = (1.0 - x * x) ** 0.5
        vec = [x, y] + [0.0] * 62
        vectors[gid] = struct.pack("<64f", *vec)
    index = PackageIndex(groups, evidence, vectors=vectors, embed_query=lambda _: [1.0] + [0.0] * 63, semantic_top_k=5)
    hits = index.search_performances(query="跨词检索", limit=20)["items"]
    assert len(hits) == 5
    assert [h["group_id"] for h in hits] == ["p-00", "p-01", "p-02", "p-03", "p-04"]


def test_library_clean_facts_coerces_bools_and_chinese_status_summary():
    cleaned = _clean_structured_facts({
        "has_acceptance": "是",
        "has_award_notice": "否",
        "employment_status": "active",
        "dispatch_status": "available",
    })
    assert cleaned["has_acceptance"] is True
    assert cleaned["has_award_notice"] is False
    summary = _structured_facts_summary(cleaned, "张三 · 人员资质")
    assert "在职状态：在职" in summary
    assert "当前可派状态：可拟派" in summary
    assert "active" not in summary and "available" not in summary


def test_intake_supported_facts_and_validity_normalize_without_hallucination():
    src = (
        "技术服务合同\n"
        "总价款人民币壹拾捌万捌仟玖佰陆拾玖元叁角捌分（¥188,969.38元）\n"
        "签署日期：二〇二四年五月二十三日\n"
        "有效期至 2028年03月22日"
    )
    facts = intake_mod._supported_facts(
        src,
        "合同首页、合同签章页",
        {
            "contract_amount_wan": 18.896938,
            "signed_year": 2024,
            "has_contract_stamp": True,
            "has_invoice": True,  # not in role -> must be dropped
            "person_name": "凭空捏造",
        },
    )
    assert facts["contract_amount_wan"] == pytest.approx(18.896938)
    assert facts["signed_year"] == 2024
    assert facts["has_contract_stamp"] is True
    assert "has_invoice" not in facts
    assert "person_name" not in facts

    bad = intake_mod._supported_facts(src, "合同首页", {"contract_amount_wan": 19.89, "signed_year": 2025})
    assert "contract_amount_wan" not in bad and "signed_year" not in bad

    edits = SimpleNamespace(valid_from=date(2025, 3, 22), valid_through=date(2028, 3, 22))
    vf, vt = intake_mod._verified_model_validity(src, edits, None, None)
    assert vf is None  # back-calculated start date rejected!
    assert vt == "2028-03-22"


def test_intake_draft_merges_same_person_and_fixes_business_license_category():
    pages = [
        {"page_id": "a" * 32, "filename": "1_学位.png", "relative_path": "1_学位.png", "physical_page": 1,
         "source_pages": 1, "source_file": "s1", "source_sha256": "1" * 64, "image_sha256": "1" * 64},
        {"page_id": "b" * 32, "filename": "2_CP2.png", "relative_path": "2_CP2.png", "physical_page": 1,
         "source_pages": 1, "source_file": "s2", "source_sha256": "2" * 64, "image_sha256": "2" * 64},
        {"page_id": "c" * 32, "filename": "3_执照.png", "relative_path": "3_执照.png", "physical_page": 1,
         "source_pages": 1, "source_file": "s3", "source_sha256": "3" * 64, "image_sha256": "3" * 64},
    ]
    reads = {
        "a" * 32: {"text": "学位证书\n姓名：张照东", "ocr_status": "recognized", "ocr_error_code": None},
        "b" * 32: {"text": "AMPP CP2\n姓名：张照东", "ocr_status": "recognized", "ocr_error_code": None},
        "c" * 32: {"text": "营业执照\n统一社会信用代码：91370200000000000X", "ocr_status": "recognized", "ocr_error_code": None},
    }
    plan = intake_mod.Plan.model_validate({
        "groups": [
            {"action": "create_new", "group_title": "张照东学位", "category": "personnel_social_security",
             "items": [{"page_id": "a" * 32, "name": "学位", "page_role": "学历学位", "structured_facts": {"person_name": "张照东"}}]},
            {"action": "create_new", "group_title": "张照东CP2", "category": "personnel_social_security",
             "items": [{"page_id": "b" * 32, "name": "CP2", "page_role": "专业认证", "structured_facts": {"person_name": "张照东"}}]},
            {"action": "create_new", "group_title": "公司营业执照", "category": "qualification_certificate",
             "items": [{"page_id": "c" * 32, "name": "营业执照", "page_role": "营业执照", "structured_facts": {}}]},
        ]
    })
    groups, _ = intake_mod._draft("sess1", pages, reads, [], plan)
    by_cat = {g["category"]: g for g in groups}
    assert set(by_cat) == {"personnel_social_security", "business_license"}
    assert len(by_cat["personnel_social_security"]["items"]) == 2
    assert by_cat["personnel_social_security"]["group_title"] == "张照东 · 人员资质"


def test_intake_provider_disables_thinking_only_for_archive_intake(monkeypatch, tmp_path):
    captured = {}

    class DummyStore:
        def resolve(self, rel):
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            return p

        def put_json(self, cid, name, data):
            return {"path": f"{cid}/{name}.json", "sha256": "0" * 64, "size_bytes": 2}

    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    monkeypatch.setattr(provider_mod, "credential", lambda: "sk-test-secret-value")
    monkeypatch.setattr(provider_mod, "standalone_slot", lambda _db, _k: SimpleNamespace(
        __enter__=lambda s: None, __exit__=lambda s, *a: None))
    monkeypatch.setattr(provider_mod, "admit", lambda *a, **k: None)
    monkeypatch.setattr(provider_mod, "finish", lambda *a, **k: None)

    def fake_build(config, payload, system):
        captured["thinking_mode"] = config.thinking_mode
        captured["reasoning_effort"] = config.reasoning_effort
        raise provider_mod.provider.ProviderFailure("stop_early")

    monkeypatch.setattr(provider_mod.provider, "build_json_request", fake_build)
    lib = SimpleNamespace(store=DummyStore(), db=None)
    with pytest.raises(provider_mod.ArchiveAssistantError):
        provider_mod.json_call(lib, "archive_intake", {"pages": []}, "inst", intake_mod.Plan)
    assert captured == {"thinking_mode": "disabled", "reasoning_effort": None}

    with pytest.raises(provider_mod.ArchiveAssistantError):
        provider_mod.json_call(lib, "archive_search", {"query": "x"}, "inst", intake_mod.Plan)
    assert captured == {"thinking_mode": "enabled", "reasoning_effort": "low"}


def test_knowledge_manifest_digest_caches_and_invalidates_on_change(tmp_path):
    knowledge._MANIFEST_STAT_CACHE.clear()
    mf = tmp_path / "manifest.json"
    mf.write_text(json.dumps({"a": 1}), encoding="utf-8")
    d1 = knowledge._manifest_digest(str(mf))
    d2 = knowledge._manifest_digest(str(mf))
    assert d1 == d2
    mf.write_text(json.dumps({"a": 123456}), encoding="utf-8")
    d3 = knowledge._manifest_digest(str(mf))
    assert d3 != d1


def test_analyze_session_chat_mode_uses_llm_and_batches_over_12_pages(monkeypatch, tmp_path):
    from contextlib import nullcontext

    session_id = "1" * 32
    thread_id = "thread-chat-1"
    sroot = tmp_path / "assistant-intake" / session_id
    sroot.mkdir(parents=True)
    pages = [
        {
            "page_id": f"{i:032x}",
            "filename": f"doc_{i:02d}.png",
            "relative_path": f"doc_{i:02d}.png",
            "physical_page": 1,
            "source_pages": 1,
            "source_file": f"doc_{i:02d}.png",
            "source_sha256": f"{i:064x}",
            "image_sha256": f"{i:064x}",
            "image_relpath": f"pages/{i:02d}.png",
        }
        for i in range(15)
    ]
    (sroot / "session.json").write_text(
        json.dumps({
            "actor_id": "u1",
            "backend": "deepseek",
            "instruction": "整理入库",
            "chat_thread_id": thread_id,
            "pages": pages,
            "summary": {"estimated_ocr_cny": 0.0},
            "version": 1,
        }),
        encoding="utf-8",
    )
    reads = {
        p["page_id"]: {
            "text": f"营业执照 第{idx}页",
            "ocr_status": "cached",
            "ocr_error_code": None,
            "called": 0,
        }
        for idx, p in enumerate(pages)
    }
    (sroot / "readings.json").write_text(json.dumps(reads), encoding="utf-8")

    class DummyStore:
        def resolve(self, rel):
            return tmp_path / rel

    class DummyDB:
        def _transaction(self):
            return nullcontext(object())

        def _actor(self, _conn, _actor_id):
            pass

    lib = SimpleNamespace(store=DummyStore(), db=DummyDB(), _company=lambda _c: None)
    monkeypatch.setattr(intake_mod, "_session_operation", lambda _lib, _sid: nullcontext())
    monkeypatch.setattr(intake_mod.provider, "backend", lambda: "deepseek")
    monkeypatch.setattr(intake_mod, "active_material_rows", lambda _c: [])

    batch_sizes = []

    def fake_json_call(_lib, op, payload, _inst, _model, **_kwargs):
        assert op == "archive_intake"
        batch_sizes.append(len(payload["pages"]))
        return intake_mod.Plan.model_validate({
            "groups": [
                {
                    "action": "create_new",
                    "group_title": "营业执照",
                    "category": "business_license",
                    "items": [
                        {"page_id": pg["page_id"], "name": pg["filename"], "page_role": "营业执照", "structured_facts": {}}
                        for pg in payload["pages"]
                    ],
                }
            ]
        })

    monkeypatch.setattr(intake_mod.provider, "json_call", fake_json_call)
    draft = intake_mod.analyze_session(
        lib, "u1", session_id, intake_mod.Analyze(confirm_ocr=False), chat_thread_id=thread_id
    )
    assert batch_sizes == [12, 3]
    assert sum(len(g["items"]) for g in draft["groups"]) == 15
