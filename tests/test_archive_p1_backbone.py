"""Integration & regression tests for P1 archive entities backbone, SCD Type 2 light snapshots,
lazy PDF rendering, OCR DB cache, async outbox, hash sharding, and server-side pagination.
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from docx import Document
from PIL import Image
import pytest

from company_bid.platform import archive_index
from company_bid.platform.archive_entities import (
    audit_archive_integrity,
    backfill_archive_entities,
    cached_page_ocr_texts,
    current_catalog_revision,
    drain_archive_index_outbox,
    entity_id_for,
    evict_preview_cache_lru,
    infer_sub_type,
    parse_ss_daterange,
    query_entities,
    record_cited_evidence,
    record_verified_page_ocr,
)
from company_bid.platform.library_m3 import BatchMaterialStatusRequest, Library, MaterialPatch, MaterialWrite
from company_bid.platform.semi_finished_inputs import verified_path, verified_path_lazy
from company_bid.platform.uploads import IncomingFile
from company_bid.provider import ProviderFailure
from test_archive_assistant_export import _png, _source, actors  # noqa: F401
from test_archive_assistant_intake import pdf
from test_m2_platform import platform, web  # noqa: F401


class _StubEmbedder:
    model_id = "p1-stub-64"
    dimensions = 64

    def __init__(self):
        self.batches = []

    def encode_documents(self, texts):
        self.batches.append(list(texts))
        return [[1.0] + [0.0] * 63 for _ in texts]

    def embed_query(self, text):
        return [1.0] + [0.0] * 63


def test_p1_sub_type_and_ss_daterange_helpers():
    assert infer_sub_type("qualification_certificate", "基本存款账户开户许可证", {}, ["资质证书"]) == "bank_account_permit"
    assert infer_sub_type("qualification_certificate", "安全生产许可证", {}, ["资质证书"]) == "safety_license"
    assert infer_sub_type("qualification_certificate", "ISO9001质量管理体系认证", {}, ["资质证书"]) == "iso_system"
    assert infer_sub_type("qualification_certificate", "银行AAA资信证明", {}, ["资质证书"]) == "bank_credit"
    assert infer_sub_type("performance_contract", "年度维保综合合同", {}, [], sub_item_count=3) == "comprehensive_contract"

    parsed = parse_ss_daterange("2025-10至2026-03")
    assert parsed is not None
    rng, label = parsed
    assert label == "2025-10至2026-03"
    assert rng.lower.isoformat() == "2025-10-01"
    assert rng.upper.isoformat() == "2026-04-01"


def test_p1_entities_scd2_light_snapshot_pdf_preview_and_pagination(actors, tmp_path, monkeypatch):
    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")

    # 1. Verify migration 017 & idempotent re-migrate
    db.migrate()
    with db._transaction() as conn:
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = %s",
            ("017_archive_entities_and_light_snapshots.sql",),
        ).fetchone()

    # 2. Upload multi-page PDF contract + comprehensive sub-items + personnel with two SS ranges + technical_reference
    contract_pdf = pdf(
        tmp_path,
        "中石油管道综合合同.pdf",
        [
            ["技术服务合同", "合同编号：HT-2025-9001", "甲方：中石油管道分公司"],
            ["第二页 合同工作内容：阴极保护检测与交流干扰排流施工", "含税金额：260万元"],
        ],
    )
    pdf_bytes = contract_pdf.read_bytes()
    mat_contract, created = library.add_material(
        admin_user["user_id"],
        IncomingFile(contract_pdf, contract_pdf.name, sha256(pdf_bytes).hexdigest(), len(pdf_bytes)),
        MaterialWrite(
            name="中石油管道综合合同.pdf",
            category="performance_contract",
            status="active",
            group_key="cnpc-9001",
            group_title="中石油管道阴保综合合同",
            structured_facts={
                "client_name": "中石油管道分公司",
                "signed_year": 2025,
                "contract_amount_wan": 260,
                "has_contract_stamp": True,
                "project_manager_name": "谢超",
                "service_scope": "阴极保护检测、交流干扰排流",
                "remarks": "合同编号 HT-2025-9001",
                "sub_items": [
                    {"discipline_tag": "阴极保护", "title_or_summary": "埋地管道密间隔电位CIPS检测120公里", "amount_wan": 140, "source_pages": [2]},
                    {"discipline_tag": "管道检测", "title_or_summary": "高压输电走廊交流干扰排流改造", "amount_wan": 120, "source_pages": [2]},
                ],
            },
        ),
    )
    assert created
    # Verify two-level hash sharding on published object
    with db._transaction() as conn:
        art = conn.execute(
            "SELECT a.path FROM company_material_versions v JOIN artifacts a ON a.artifact_id = v.artifact_id WHERE v.material_id = %s",
            (mat_contract["material_id"],),
        ).fetchone()
        sha = mat_contract["sha256"]
        assert f"library-objects/company/{sha[:2]}/{sha[2:4]}/" in art["path"]

    # Bank permit under qualification_certificate gets sub_type=bank_account_permit
    _source(
        admin,
        key="bank-permit",
        title="基本存款账户开户许可证",
        name="开户许可证.png",
        data=_png("yellow"),
        category="qualification_certificate",
        facts={"certificate_name": "开户许可证", "page_role": "资质证书"},
    )
    # Personnel with two distinct SS periods -> continuous history preserved in personnel_social_security
    p_ss1 = _source(
        admin,
        key="xiechao",
        title="谢超 · 人员资质",
        name="谢超_社保_2025-04至2025-09.png",
        data=_png("blue"),
        category="personnel_social_security",
        facts={
            "person_name": "谢超",
            "page_role": "社保证明",
            "has_social_security": True,
            "social_security_period": "2025-04至2025-09",
            "employment_status": "active",
            "dispatch_status": "available",
        },
    )
    _source(
        admin,
        key="xiechao",
        title="谢超 · 人员资质",
        name="谢超_社保_2025-10至2026-03.png",
        data=_png("green"),
        category="personnel_social_security",
        facts={
            "person_name": "谢超",
            "page_role": "社保证明",
            "has_social_security": True,
            "social_security_period": "2025-10至2026-03",
            "certificate_name": "中级职称证书",
            "certificate_level": "中级",
            "employment_status": "active",
            "dispatch_status": "available",
        },
    )
    # Technical reference is searchable in /company/entities, NOT excluded
    _source(
        admin,
        key="tech-scheme-1",
        title="深井阳极施工技术方案模板",
        name="技术方案.png",
        data=_png("gray"),
        category="technical_reference",
        facts={"service_scope": "深井阳极施工组织设计参考"},
    )

    # 3. Verify GET /company/entities pagination, filtering, sub_type, and lazy pages + PDF WebP/JPEG preview
    all_ents = member.get("/company/entities?page=1&page_size=20")
    assert all_ents.status_code == 200, all_ents.text
    body = all_ents.json()
    assert body["total"] == 4
    by_eid = {item["entity_id"]: item for item in body["items"]}
    contract_eid = entity_id_for("performance_contract", "cnpc-9001")
    assert by_eid[contract_eid]["sub_type"] == "comprehensive_contract"
    assert by_eid[contract_eid]["contract_code"] == "HT-2025-9001"
    assert by_eid[contract_eid]["amount_wan"] == pytest.approx(260.0)
    assert by_eid[contract_eid]["sign_year"] == 2025
    assert "acceptance" in by_eid[contract_eid]["missing_flags"]
    assert "contract_stamp" not in by_eid[contract_eid]["missing_flags"]
    assert by_eid[entity_id_for("qualification_certificate", "bank-permit")]["sub_type"] == "bank_account_permit"

    # Filter by keyword (contract code), sub_type, category, missing_flag
    kw_resp = member.get("/company/entities?keyword=HT-2025-9001").json()
    assert [i["entity_id"] for i in kw_resp["items"]] == [contract_eid]
    tech_excl = member.get("/company/entities?include_technical_reference=false").json()
    assert all(i["category"] != "technical_reference" for i in tech_excl["items"])

    # Lazy page expansion + sub-items + extracted PDF native_text
    pages_resp = member.get(f"/company/entities/{contract_eid}/pages?include_text=true")
    assert pages_resp.status_code == 200, pages_resp.text
    pdata = pages_resp.json()
    assert len(pdata["items"]) == 2
    assert len(pdata["sub_items"]) == 2
    assert "HT-2025-9001" in pdata["items"][0]["native_text"]
    assert "260万元" in pdata["items"][1]["native_text"]

    # Lazy PDF page 2 preview returns WebP or JPEG and creates bounded cache file
    doc_id = pdata["items"][1]["document_id"]
    prev_resp = member.get(f"/company/entities/{contract_eid}/documents/{doc_id}/pages/2/preview?max_edge=600")
    assert prev_resp.status_code == 200
    assert prev_resp.headers["content-type"] in {"image/webp", "image/jpeg"}
    assert len(prev_resp.content) > 100
    cache_dir = library.store.root / "preview-cache"
    assert any(cache_dir.rglob("*.*"))
    evicted = evict_preview_cache_lru(cache_dir, max_bytes=1)
    assert evicted["removed_files"] >= 1

    # Verify personnel SS history preserved both ranges
    with db._transaction() as conn:
        ss_rows = conn.execute(
            "SELECT period_label FROM personnel_social_security WHERE entity_id = %s ORDER BY period_label",
            (entity_id_for("personnel_social_security", "xiechao"),),
        ).fetchall()
        assert [r["period_label"] for r in ss_rows] == ["2025-04至2025-09", "2025-10至2026-03"]
        pm_roles = conn.execute(
            "SELECT person_name, role_name, person_entity_id FROM contract_personnel_roles WHERE contract_entity_id = %s",
            (contract_eid,),
        ).fetchall()
        assert pm_roles and pm_roles[0]["person_name"] == "谢超"

    # 4. SCD Type 2 immutability + O(1) Light Run Snapshot
    with db._transaction() as conn:
        rev_before = current_catalog_revision(conn)

    project = db.create_project(member_user["user_id"], "轻快照验证项目")
    word = Document()
    word.add_paragraph("测试招标文件")
    buf = BytesIO()
    word.save(buf)
    tender_path = tmp_path / "tender.docx"
    tender_path.write_bytes(buf.getvalue())
    tender = library.add_input(
        member_user["user_id"],
        project["project_id"],
        IncomingFile(tender_path, tender_path.name, sha256(buf.getvalue()).hexdigest(), len(buf.getvalue())),
        "tender",
    )
    with db._transaction() as conn:
        frozen = library.freeze_for_run(
            conn, member_user["user_id"], project["project_id"], tender["input_id"],
            pipeline="semi_finished_agent", light_snapshot=True,
        )
        assert frozen.snapshot_mode == "light"
        assert frozen.frozen_catalog_revision == rev_before
        assert frozen.material_rows == ()
        run_id = uuid4().hex
        init_ref = library.store.put_json(run_id, "initial-input", frozen.initial_input)
        conn.execute(
            """INSERT INTO artifacts (artifact_id, project_id, run_id, kind, path, sha256, size_bytes, media_type)
               VALUES (%s,%s,%s,'initial_input',%s,%s,%s,%s)""",
            (init_ref["artifact_id"], project["project_id"], run_id, init_ref["path"],
             init_ref["sha256"], init_ref["size_bytes"], init_ref["media_type"]),
        )
        conn.execute(
            """INSERT INTO generation_runs
               (run_id, project_id, initial_input_artifact_id, config_hash, initial_input_hash, node_manifest, trace_id, span_id, pipeline, backend)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'semi_finished_agent','offline')""",
            (run_id, project["project_id"], init_ref["artifact_id"], "0" * 64, init_ref["sha256"], '[{"name":"N0"}]', uuid4().hex, uuid4().hex[:16]),
        )
        frozen.persist(conn, project["project_id"], run_id)
        record_cited_evidence(
            conn, run_id=run_id, entity_id=contract_eid, sha256_hex=mat_contract["sha256"],
            usage_role="cited", material_id=mat_contract["material_id"], material_version=1,
        )
        rar = conn.execute("SELECT * FROM run_archive_revisions WHERE run_id = %s", (run_id,)).fetchone()
        assert rar["frozen_catalog_revision"] == rev_before and rar["snapshot_mode"] == "light"

    # Mutate & deactivate contract AFTER rev_before
    library.edit_material(
        admin_user["user_id"],
        mat_contract["material_id"],
        MaterialPatch(group_title="已改名合同", status="inactive"),
    )
    with db._transaction() as conn:
        current_view = query_entities(conn, category="performance_contract")["items"]
        assert current_view[0]["title"] == "已改名合同" and current_view[0]["status"] == "inactive"
        historical_view = query_entities(conn, revision=rev_before, category="performance_contract")["items"]
        assert len(historical_view) == 1
        assert historical_view[0]["title"] == "中石油管道阴保综合合同"
        assert historical_view[0]["status"] == "active"

    # 5. Once-verified OCR DB cache + Backfill idempotency
    with db._transaction() as conn:
        record_verified_page_ocr(
            conn,
            image_sha256=p_ss1["sha256"],
            mode="deepseek",
            engine_fingerprint={"adapter": "deepseek-ocr", "version": 1},
            call_id="a" * 32,
            request_sha256="b" * 64,
            response_sha256="c" * 64,
            text_sha256="d" * 64,
            cleaned_text="已认证参保证明原文内容",
        )
        assert cached_page_ocr_texts(conn, [p_ss1["sha256"]])[p_ss1["sha256"]] == "已认证参保证明原文内容"
        bf = backfill_archive_entities(conn, library=library)
        assert bf["entities_synced"] == 4


def test_p1_async_outbox_and_lazy_hash_tamper_detection(actors, tmp_path, monkeypatch):
    db, store_root, _, (admin_user, admin), _ = actors
    library = Library(db, store_root / "store")
    embedder = _StubEmbedder()
    monkeypatch.setattr(archive_index, "get_embedding_backend", lambda: embedder)
    monkeypatch.setattr("company_bid.platform.library_m3.get_embedding_backend", lambda: embedder)
    monkeypatch.setenv("COMPANY_BID_ASYNC_ARCHIVE_INDEX", "1")

    mat = _source(
        admin,
        key="outbox-perf",
        title="异步索引合同",
        name="首页.png",
        data=_png("purple"),
        category="performance_contract",
        facts={"client_name": "测试业主", "signed_year": 2025, "contract_amount_wan": 50},
    )
    # Async mode: write lock did NOT run embedder synchronously, but enqueued outbox!
    assert embedder.batches == []
    with db._transaction() as conn:
        pending = conn.execute("SELECT entity_id, status FROM archive_index_outbox WHERE status = 'pending'").fetchall()
        assert len(pending) == 1
        drained = drain_archive_index_outbox(conn, library=library, embedder=embedder, limit=50)
        assert drained["claimed"] == 1 and drained["done"] == 1 and drained["encoded"] == 1
        assert len(embedder.batches) == 1

    # Lazy hash check skips reading full bytes at startup, while actual verified read & integrity patrol detect 1-byte tamper
    with db._transaction() as conn:
        art = conn.execute(
            "SELECT a.path, a.sha256, a.size_bytes FROM company_material_versions v JOIN artifacts a ON a.artifact_id = v.artifact_id WHERE v.material_id = %s",
            (mat["material_id"],),
        ).fetchone()
    file_path = library.store.resolve(art["path"])
    src = {"path": str(file_path), "sha256": art["sha256"], "size_bytes": art["size_bytes"]}
    assert verified_path_lazy(src, library.store.root) == file_path.resolve()
    assert audit_archive_integrity(library)["corrupted"] == []

    # Flip 1 byte preserving exact file size
    original = bytearray(file_path.read_bytes())
    original[-1] ^= 0xFF
    file_path.write_bytes(bytes(original))
    # Lazy check passes same-size check at startup, while full verified_path and audit_archive_integrity catch tamper immediately!
    assert verified_path_lazy(src, library.store.root) == file_path.resolve()
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_SOURCE_INTEGRITY"):
        verified_path(src, library.store.root)
    audit = audit_archive_integrity(library)
    assert len(audit["corrupted"]) == 1
