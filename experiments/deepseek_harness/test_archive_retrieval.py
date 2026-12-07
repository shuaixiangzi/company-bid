from base64 import b64encode
from hashlib import sha256
import json
import struct

import pytest

from experiments.deepseek_harness import knowledge
from experiments.deepseek_harness.package_index import PackageIndex
from experiments.deepseek_harness.retrieval_benchmark import safety_results, synthetic_archive


def _unit(first, second=0):
    return [first, second] + [0.0] * 62


def test_thousand_package_filters_and_personnel_safety():
    groups, evidence, reviews, _, truth, staff = synthetic_archive()
    index = PackageIndex(groups, evidence, verified_cards=reviews)
    report = safety_results(index, truth, staff)
    assert report["three_state"] == {
        "correct": 1000, "total": 1000, "expected": {"confirmed": 400, "needs_verification": 300, "excluded": 300},
        "unknown_false_exclusions": 0, "known_excluded": 300, "human_missing_invoice_correct": 100,
        "strict_total": 400, "strict_confirmed": 400,
    }
    assert report["personnel"] == {"resigned_default_leaks": 0, "assigned_and_restricted": 30,
                                  "with_dispatch_warning": 30, "available_before_assigned": True}
    staff = index.search_personnel(limit=100, include_resigned=True, employment_status="resigned", filter_mode="strict")
    assert staff["total"] == 10 and all(row["employment_status"] == "resigned" for row in staff["items"])
    available = index.search_personnel(dispatch_filter="available_only", limit=100)
    assert {row["dispatch_status"] for row in available["items"]} == {"available", "unknown"}
    assert all(row["unverified_conditions"] == ["dispatch_filter"] for row in available["items"] if row["dispatch_status"] == "unknown")
    assert index.search_personnel(dispatch_filter="available_only", filter_mode="strict", limit=100)["total"] == 20


def test_review_hashes_personnel_filters_and_known_absences():
    groups, evidence, _, _, _, _ = synthetic_archive()
    gids = [f"library-group-person-{idx:03d}" for idx in (0, 1, 4, 5)]
    groups = {gid: groups[gid] for gid in gids}
    eid = groups[gids[0]]["evidence_ids"][0]
    evidence[eid]["structured_facts"]["employment_status"] = "resigned"
    reviews = {
        gids[0]: {"source_sha256": [evidence[e]["sha256"] for e in groups[gids[0]]["evidence_ids"]],
                  "verification_status": "human_verified", "employment_status": "retired_rehire", "dispatch_status": "assigned",
                  "current_project": "已核在建项目", "available_after": "2027-06-05", "highest_title": "高级", "cp_level": "CP3",
                  "verified_absent_roles": ["social_security", "labor_contract"]},
        gids[3]: {"source_sha256": ["0" * 64], "employment_status": "resigned"},
    }
    index = PackageIndex(groups, evidence, verified_cards=reviews)
    reviewed = index.cards[gids[0]]
    assert "退休返聘人员须按招标要求核验返聘协议、退休证及社保免缴说明" in reviewed["known_gaps"]
    assert "已核在建项目" in reviewed["dispatch_warning"] and "2027-06-05" in reviewed["dispatch_warning"]
    assert index.cards[gids[3]]["employment_status"] == "unknown"
    matches = index.search_personnel(min_title="高级", min_cp_level="CP3", require_social_security=True,
                                     require_labor_contract=True, include_resigned=True, limit=20)
    assert matches["items"] == [] and matches["excluded_count"] == 4
    assert index.search_personnel(min_title="高级", min_cp_level="CP3", filter_mode="strict")["total"] == 1
    assert index.search_personnel(employment_status="retired_rehire", filter_mode="strict")["total"] == 1
    assert "在职/可派状态未维护，拟派前须经办核实" in index.cards[gids[3]]["known_gaps"]


def test_structured_facts_and_reviewed_personnel_roles_do_not_depend_on_description():
    groups = {
        "staff": {"group_id": "staff", "category": "personnel_social_security", "title": "人员套包",
                  "evidence_ids": ["s"], "structured_facts": {"employment_status": "active"}},
        "perf": {"group_id": "perf", "category": "performance_contract", "title": "2026年运维", "evidence_ids": ["p"]},
    }
    evidence = {"s": {"evidence_id": "s", "sha256": "1" * 64,
                      "structured_facts": {"person_name": "张三", "certificate_level": "中级 AMPP CP3证书"}},
                "p": {"evidence_id": "p", "sha256": "2" * 64,
                      "structured_facts": {"contract_amount_wan": "100.25", "has_acceptance": True}}}
    records = {"staff": {"source_sha256": ["1" * 64], "verification_status": "human_verified",
                         "page_roles": {"has_social_security": True}}}
    index = PackageIndex(groups, evidence, verified_cards=records)
    person = index.search_personnel(min_title="中级", min_cp_level="CP3", require_social_security=True,
                                     filter_mode="strict")["items"][0]
    assert (person["person_name"], person["employment_status"]) == ("张三", "active")
    assert index.search_personnel(require_labor_contract=True)["excluded_count"] == 1
    perf = index.search_performances(min_amount_wan=100, min_year=2025, require_acceptance=True)["items"][0]
    assert perf["unverified_conditions"] == ["min_year"]
    assert perf["page_roles"]["has_acceptance"] and "acceptance" not in perf["page_role_map"]


def test_rrf_union_threshold_exactness_and_fallback():
    groups, evidence, _, _, _, _ = synthetic_archive()
    gids = [f"library-group-perf-{pos:04d}" for pos in range(4)]
    groups = {gid: groups[gid] for gid in gids}
    encoded = dict(zip(gids, [_unit(1), _unit(.8, .6), _unit(0, 1), _unit(0, 1)], strict=True))
    vectors = {gid: struct.pack("<64f", *value) for gid, value in encoded.items()}
    index = PackageIndex(groups, evidence, vectors=vectors, embed_query=lambda _: _unit(1))
    hit = index.search_performances(query="藏文")["items"]
    assert [(row["group_id"], row["match_source"]) for row in hit] == [(gids[0], "semantic"), (gids[1], "semantic")]
    exact = index.search_performances(query="HT2026-0003")["items"]
    assert exact[0]["group_id"] == gids[3] and exact[0]["match_source"] == "lexical"
    tagged = index.search_performances(query="镁合金棒", min_year=2024)["items"]
    assert tagged[0]["match_source"] == "lexical+semantic"
    assert tagged[0]["relevance"] == pytest.approx(2 / 61)
    assert tagged[-1]["match_tier"] == "needs_verification"
    index.load_vectors(vectors, lambda _: (_ for _ in ()).throw(RuntimeError("local failure")))
    assert index.search_performances(query="藏文")["total"] == 0


def test_frozen_archive_vector_load_checks_bytes_model_and_source(tmp_path, monkeypatch):
    class Backend:
        model_id = "test-model"
        dimensions = 64

        def embed_query(self, text):
            return _unit(1)

    monkeypatch.setattr(knowledge, "get_embedding_backend", Backend)
    groups, evidence, _, _, _, _ = synthetic_archive()
    gid = "library-group-perf-0000"
    encoded = b64encode(struct.pack("<64f", *_unit(1))).decode("ascii")
    expected = [evidence[eid]["sha256"] for eid in groups[gid]["evidence_ids"]]
    body = {"schema_version": 1, "model_id": Backend.model_id, "dimensions": 64,
            "vectors": {gid: {"source_sha256": expected, "vector_f32": encoded}}}
    path = tmp_path / "archive-embeddings.private.json"

    def save():
        data = json.dumps(body).encode()
        path.write_bytes(data)
        return {"path": str(path), "sha256": sha256(data).hexdigest()}

    reference = save()
    args = knowledge._archive_vectors(reference, groups, evidence)
    index = PackageIndex(groups, evidence, **args)
    assert index.search_performances(query="藏文")["items"][0]["group_id"] == gid
    body["model_id"] = "another-model"
    assert knowledge._archive_vectors(save(), groups, evidence) == {}
    with pytest.raises(knowledge.EvidenceError):
        knowledge._archive_vectors(reference, groups, evidence)
    body["vectors"][gid]["source_sha256"] = ["0" * 64]
    with pytest.raises(knowledge.EvidenceError):
        knowledge._archive_vectors(save(), groups, evidence)


def test_ocr_summary_prioritizes_scope_skips_noise_and_cleans_boilerplate():
    cover_sha, stamp_sha, invoice_sha, scope_sha, accept_sha = (
        "a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64,
    )
    groups = {
        "perf-1": {
            "group_id": "perf-1",
            "category": "performance_contract",
            "title": "2025年某分公司维保合同",
            "evidence_ids": ["p1_cover", "p2_stamp", "p3_invoice", "p4_accept", "p5_scope"],
        },
        "perf-mixed": {
            "group_id": "perf-mixed",
            "category": "performance_contract",
            "title": "2025年站场简式合同",
            "evidence_ids": ["m1_combined", "m2_unlabeled_invoice"],
        },
    }
    long_cover_padding = "合同封面通用条款说明" * 70
    evidence = {
        "p1_cover": {
            "evidence_id": "p1_cover", "group_id": "perf-1", "sha256": cover_sha,
            "page_role": "合同封面", "description": "合同封面",
            "certified_ocr_excerpt": {"image_sha256": cover_sha, "text": f"封面抬头 {long_cover_padding}"},
        },
        "p2_stamp": {
            "evidence_id": "p2_stamp", "group_id": "perf-1", "sha256": stamp_sha,
            "page_role": "合同签章页", "description": "合同签章页",
            "certified_ocr_excerpt": {"image_sha256": stamp_sha, "text": "以下无正文 合同专用章 签字盖章页"},
        },
        "p3_invoice": {
            "evidence_id": "p3_invoice", "group_id": "perf-1", "sha256": invoice_sha,
            "page_role": "发票", "description": "增值税专用发票",
            "certified_ocr_excerpt": {"image_sha256": invoice_sha, "text": "增值税专用发票 购买方纳税人识别号 91110000"},
        },
        "p4_accept": {
            "evidence_id": "p4_accept", "group_id": "perf-1", "sha256": accept_sha,
            "page_role": "验收报告", "description": "竣工验收报告",
            "certified_ocr_excerpt": {"image_sha256": accept_sha, "text": "验收结论：阴极保护测试桩与排流站运行正常。"},
        },
        "p5_scope": {
            "evidence_id": "p5_scope", "group_id": "perf-1", "sha256": scope_sha,
            "page_role": "合同范围", "description": "合同范围页",
            "certified_ocr_excerpt": {
                "image_sha256": scope_sha,
                "text": (
                    "根据《中华人民共和国民法典》及相关法律法规，遵循平等自愿原则，双方协商一致，签订本合同。\n"
                    "甲方开户银行：中国工商银行某支行\n"
                    "乙方银行账号：622202000000123456\n"
                    "法定代表人：张某\n"
                    "第 2 页 共 10 页\n"
                    "第一条 服务内容：长输管道智能恒电位仪改造与杂散电流排流监测。\n"
                    "（本页无正文）\n"
                ),
            },
        },
        "m1_combined": {
            "evidence_id": "m1_combined", "group_id": "perf-mixed", "sha256": "f" * 64,
            "page_role": "合同范围、合同签章页", "description": "合同范围与签章同页",
            "certified_ocr_excerpt": {
                "image_sha256": "f" * 64,
                "text": "工程内容：站场埋地钢质管道外防腐层检测与补口修复。\n以下无正文",
            },
        },
        "m2_unlabeled_invoice": {
            "evidence_id": "m2_unlabeled_invoice", "group_id": "perf-mixed", "sha256": "9" * 64,
            "page_role": "", "description": "扫描件第2页",
            "certified_ocr_excerpt": {
                "image_sha256": "9" * 64,
                "text": "增值税专用发票 开票日期 2025年05月01日 价税合计 100000",
            },
        },
    }

    index = PackageIndex(groups, evidence)
    docs = index.embedding_documents()
    perf_doc = docs["perf-1"]
    assert "长输管道智能恒电位仪改造与杂散电流排流监测" in perf_doc
    assert "阴极保护测试桩与排流站运行正常" in perf_doc
    assert perf_doc.index("长输管道智能恒电位仪改造") < perf_doc.index("阴极保护测试桩与排流站运行正常")
    assert "民法典" not in perf_doc
    assert "中国工商银行" not in perf_doc
    assert "622202000000123456" not in perf_doc
    assert "法定代表人" not in perf_doc
    assert "增值税专用发票" not in perf_doc
    assert "合同专用章" not in perf_doc

    mixed_doc = docs["perf-mixed"]
    assert "站场埋地钢质管道外防腐层检测与补口修复" in mixed_doc
    assert "增值税专用发票" not in mixed_doc
    assert "以下无正文" not in mixed_doc
