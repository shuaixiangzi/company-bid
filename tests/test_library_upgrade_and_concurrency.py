"""Regression tests for M4.5 concurrency acceleration and upgraded company library."""

from __future__ import annotations

from datetime import date, timedelta
import hashlib
import io
import json
import os
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from company_bid.high_risk_audit import _run_extraction
from company_bid.material_matching import material_candidate_report
from company_bid.models import ProposalContent, PreparedBid, file_sha256
from company_bid.pipeline import build_executor
from company_bid.platform.engine import _automatic_config
from company_bid.platform.library_import import import_grouped_materials
from company_bid.platform.uploads import LibraryProblem
from company_bid.runtime import Executor, NodeSpec
from company_bid.semantic_materials import build_catalog, semantic_probe
from company_bid.storage import digest


def _png_bytes(color=(30, 90, 140), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_automatic_config_enables_bounded_concurrency(monkeypatch):
    monkeypatch.delenv("COMPANY_BID_PLATFORM_WINDOW_CONCURRENCY", raising=False)
    monkeypatch.delenv("COMPANY_BID_PLATFORM_WRITING_CONCURRENCY", raising=False)
    monkeypatch.delenv("COMPANY_BID_PLATFORM_AUDIT_CONCURRENCY", raising=False)
    monkeypatch.delenv("COMPANY_BID_PLATFORM_RECALL_CONCURRENCY", raising=False)
    cfg = _automatic_config("deepseek", pause_before_writing=False, recordings={})
    assert cfg["extraction"]["window_concurrency"] == 6
    assert cfg["writing"]["unit_concurrency"] == 6
    assert cfg["planning"]["audit_concurrency"] == 4
    assert cfg["planning"]["semantic_material_recall"]["query_concurrency"] == 6

    monkeypatch.setenv("COMPANY_BID_PLATFORM_WINDOW_CONCURRENCY", "4")
    monkeypatch.setenv("COMPANY_BID_PLATFORM_WRITING_CONCURRENCY", "3")
    monkeypatch.setenv("COMPANY_BID_PLATFORM_AUDIT_CONCURRENCY", "2")
    monkeypatch.setenv("COMPANY_BID_PLATFORM_RECALL_CONCURRENCY", "5")
    custom = _automatic_config("offline", pause_before_writing=False, recordings={})
    assert custom["extraction"]["window_concurrency"] == 4
    assert custom["writing"]["unit_concurrency"] == 3
    assert custom["planning"]["audit_concurrency"] == 2
    assert custom["planning"]["semantic_material_recall"]["query_concurrency"] == 5

    monkeypatch.setenv("COMPANY_BID_PLATFORM_WINDOW_CONCURRENCY", "99")
    with pytest.raises(ValueError, match="between 1 and 8"):
        _automatic_config("deepseek", pause_before_writing=False, recordings={})


def test_n4_parallel_writing_matches_serial_and_runs_concurrently(monkeypatch, tmp_path):
    from company_bid.provider import PreparedProposalProvider

    source_file = tmp_path / "tender.txt"
    source_file.write_text("测试招标原文", encoding="utf-8")
    source_sha = file_sha256(source_file)

    sections = []
    requirements = []
    for i in range(1, 5):
        rid = f"REQ-{i:03d}"
        requirements.append({
            "requirement_id": rid, "text": f"提供第 {i} 项技术方案说明。",
            "category": "technical", "source_refs": ["SRC-1"],
        })
        sections.append({
            "section_id": f"SEC-{i:02d}", "title": f"第{i}章 技术方案",
            "level": 1, "kind": "technical", "requirement_refs": [rid],
            "writing_tasks": [{
                "unit_id": f"write-sec-{i:02d}", "title": f"任务{i}",
                "objective": f"编写第{i}章内容", "must_cover": [f"要点{i}"],
                "requirement_refs": [rid], "forbidden_fields": ["报价"],
                "completion_criteria": ["覆盖要点"],
                "operation": "bounded_new_draft", "no_reference_reason": "测试无参考",
            }],
        })
    prepared = PreparedBid.model_validate({
        "project": {"project_id": "P1", "name": "测试项目", "source_refs": ["SRC-1"]},
        "company": {"company_id": "C1", "name": "测试公司", "source_refs": ["SRC-1"]},
        "sources": [{"source_id": "SRC-1", "title": "招标原件", "path": str(source_file),
                     "sha256": source_sha, "kind": "tender", "locator": "第1页"}],
        "requirements": requirements, "sections": sections,
        "preparation_note": "N4 并发回归测试样本。",
    }).model_dump(mode="json")

    proposals = {
        f"write-sec-{i:02d}": {
            "paragraphs": [f"第{i}章正文段落内容，覆盖要点{i}。"],
            "steps": [f"第{i}章步骤一：落实要点{i}。"],
            "coverage": [{"item_index": 0, "paragraph_indices": [0], "step_indices": [0]}],
        }
        for i in range(1, 5)
    }
    initial = {"prepared": prepared, "proposals": proposals}

    orig_generate = PreparedProposalProvider.generate
    active = 0
    max_active = 0
    lock = threading.Lock()

    def tracked_generate(self, ctx, section, reqs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        try:
            return orig_generate(self, ctx, section, reqs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(PreparedProposalProvider, "generate", tracked_generate)

    ex_serial = build_executor(tmp_path / "serial", {"provider": {"mode": "prepared"}, "writing": {"unit_concurrency": 1}})
    r_serial = ex_serial.create_run(initial)
    s_serial = ex_serial.execute(r_serial, "N4")
    assert s_serial["status"] == "paused_debug"
    out_serial = ex_serial.store.read_json(s_serial["nodes"][1]["output_ref"])["data"]
    assert max_active == 1

    max_active = 0
    ex_parallel = build_executor(tmp_path / "parallel", {"provider": {"mode": "prepared"}, "writing": {"unit_concurrency": 4}})
    r_parallel = ex_parallel.create_run(initial)
    s_parallel = ex_parallel.execute(r_parallel, "N4")
    assert s_parallel["status"] == "paused_debug"
    out_parallel = ex_parallel.store.read_json(s_parallel["nodes"][1]["output_ref"])["data"]

    assert max_active >= 2
    assert out_parallel["package"]["sections"] == out_serial["package"]["sections"]
    assert out_parallel["writing_review"] == out_serial["writing_review"]


def test_semantic_probe_parallel_matches_serial_and_includes_maintained_notes(tmp_path):
    img1 = tmp_path / "contract_p1.png"
    img2 = tmp_path / "contract_p2.png"
    img1.write_bytes(_png_bytes((40, 80, 120)))
    img2.write_bytes(_png_bytes((50, 90, 130)))
    sha1, sha2 = file_sha256(img1), file_sha256(img2)

    manifest = {
        "sources": [
            {"source_id": "src-1", "title": "合同首页", "path": str(img1), "sha256": sha1,
             "kind": "company_material", "locator": "原件", "provenance": "user_authorized_fact"},
            {"source_id": "src-2", "title": "验收报告", "path": str(img2), "sha256": sha2,
             "kind": "company_material", "locator": "原件", "provenance": "user_authorized_fact"},
        ],
        "attachments": [
            {"attachment_id": "att-1", "section_id": "unassigned", "title": "2025酒泉阴保运维业绩包",
             "path": str(img1), "sha256": sha1, "source_refs": ["src-1"], "requirement_refs": ["unassigned"],
             "description": "固定资料库成套原件图像（第1/2页）。套包：2025酒泉阴保运维业绩包 | 合同金额（万元）：320 | 签订年份：2025",
             "bundle_id": "library-group-performance_contract-perf-jiuquan-2025", "page_index": 1, "page_count": 2},
            {"attachment_id": "att-2", "section_id": "unassigned", "title": "2025酒泉阴保运维业绩包",
             "path": str(img2), "sha256": sha2, "source_refs": ["src-2"], "requirement_refs": ["unassigned"],
             "description": "固定资料库成套原件图像（第2/2页）。套包：2025酒泉阴保运维业绩包 | 含验收报告：是",
             "bundle_id": "library-group-performance_contract-perf-jiuquan-2025", "page_index": 2, "page_count": 2},
        ],
        "material_records": [],
    }
    requirements = [
        {"requirement_id": f"REQ-{i}", "text": f"提供近三年类似阴极保护运维合同业绩证明材料第{i}项。",
         "category": "qualification", "response_mode": "attachment"}
        for i in range(1, 5)
    ]

    report = material_candidate_report(
        requirements, [], attachments=manifest["attachments"], sources=manifest["sources"],
    )
    assert len(report["proof_groups"]) == 1
    grp = report["proof_groups"][0]
    assert grp["source_bound"] is True
    assert grp["bundle_complete"] is True
    assert grp["origin"]["format"] == "grouped_images"
    assert len(grp["origin"]["image_sources"]) == 2
    assert grp.get("maintained_notes")

    catalog = build_catalog(report)
    assert len(catalog["items"]) == 1
    ev_roles = catalog["items"][0]["evidence_roles"]
    assert "note:0" in ev_roles
    assert ev_roles["note:0"] == "maintained_declaration_not_independent_proof"

    active = 0
    max_active = 0
    lock = threading.Lock()

    class FakeProvider:
        def generate_json(self, ctx, payload, *, unit_id, prompt_version, system_prompt, task_type, validate):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            item = payload["catalog"][0]
            return validate({
                "query_id": payload["query_id"],
                "catalog_sha256": payload["catalog_sha256"],
                "candidates": [{
                    "group_id": item["group_id"],
                    "item_sha256": item["item_sha256"],
                    "reason": "套包标题与合同年份相近，待核原件。",
                    "evidence": [{"evidence_id": "title", "quote": item["evidence"][0]["quote"]}],
                }],
                "unresolved_conditions": ["需核对原件签章与金额"],
            })

    def run_probe(root, conc):
        ex = Executor(
            root,
            [NodeSpec("N3", "v1", lambda ctx, val: semantic_probe(
                ctx, val, FakeProvider(), matching_report=report, query_limit=8, concurrency=conc,
            ))],
            {"debug_capture": True},
        )
        rid = ex.create_run({"manifest": manifest, "requirements": requirements})
        st = ex.execute(rid)
        assert st["status"] == "succeeded"
        return ex.store.read_json(st["nodes"][0]["output_ref"])["data"]

    out_serial = run_probe(tmp_path / "sem-serial", 1)
    max_active = 0
    out_parallel = run_probe(tmp_path / "sem-parallel", 4)
    assert max_active >= 2
    assert out_parallel["queries"] == out_serial["queries"]


def test_high_risk_audit_parallel_extraction_matches_serial(tmp_path):
    blocks = {
        f"B-{i}": {
            "block_id": f"B-{i}", "source_id": "S1", "source_sha256": "a" * 64,
            "kind": "paragraph", "text": f"第{i}条 投标人必须具备有效安全生产许可证，否则作废标处理。",
            "locator": f"pdf/page[{i}]/line[0]", "page": i, "logical_page": i, "ordinal": i - 1,
        }
        for i in range(1, 4)
    }
    scope = list(blocks)
    requests = [
        {"batch": i, "sources": [[f"B-{i}", f"pdf/page[{i}]/line[0]", i, None, None, blocks[f"B-{i}"]["text"]]]}
        for i in range(1, 4)
    ]

    def fake_call_json(ctx, task, unit_id, payload, validate):
        time.sleep(0.03)
        row = payload["sources"][0]
        return validate({"items": [{
            "risk_type": "disqualification_gate",
            "summary": f"第{payload['batch']}条废标条款",
            "source_block_ids": [row[0]],
            "source_spans": [{"block_id": row[0], "row": None, "column": None, "quote": row[5]}],
            "key_constraints": ["安全生产许可证", "废标"],
        }]})

    def run_extract(root, conc):
        def handler(ctx, _):
            rej, warn = [], []
            items = _run_extraction(ctx, fake_call_json, requests, blocks, scope, rej, warn, concurrency=conc)
            return {"items": items, "rejected": rej, "warnings": warn}

        ex = Executor(root, [NodeSpec("N3", "v1", handler)], {"debug_capture": True})
        rid = ex.create_run({})
        st = ex.execute(rid)
        assert st["status"] == "succeeded"
        return ex.store.read_json(st["nodes"][0]["output_ref"])["data"]

    assert run_extract(tmp_path / "hr-par", 3) == run_extract(tmp_path / "hr-ser", 1)


@pytest.fixture
def pg_env(tmp_path):
    dsn = os.environ.get("COMPANY_BID_M3_TEST_DSN") or os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M3_TEST_DSN to an isolated PostgreSQL test cluster.")

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from company_bid.platform.api import create_app
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.db import Database
    from company_bid.platform.engine import Engine
    from company_bid.platform.library_m3 import Library

    assert Database(dsn).database_name.startswith(("company_bid_m2_test", "company_bid_m3_test"))
    name = "company_bid_m3_lib_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        db = Database(make_conninfo(dsn, dbname=name))
        db.migrate()
        admin = db.create_user("admin", new_password_hash("AdminPass#2026"), role="superadmin")
        member = db.create_user("member", new_password_hash("MemberPass#2026"), role="member")
        store_root = tmp_path / "store"
        engine = Engine(db, store_root, backend="offline")
        app = create_app(db, engine, staging_root=tmp_path / "staging", session_secret=b"test-secret-key-32-bytes-minimum!",
                         secure_cookies=False)
        yield db, Library(db, store_root), engine, app, admin, member
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def test_upgraded_company_library_api_import_health_preview_and_worker_roles(pg_env, tmp_path):
    from company_bid.platform.worker import Worker

    db, library, engine, app, admin, member = pg_env
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": "admin", "password": "AdminPass#2026"})
    assert r.status_code == 200

    # 1. Expanded 18-field profile save
    prof = client.put("/company/profile", json={
        "expected_revision": 0,
        "fields": {
            "company_name": "测试阴保科技有限公司",
            "unified_social_credit_code": "91370200MA12345678",
            "legal_representative": "张明",
            "registered_address": "青岛市崂山区测试路1号",
            "established_date": "2014-06-01",
            "registered_capital": "5000万元",
            "enterprise_scale": "小型企业",
            "taxpayer_status": "增值税一般纳税人",
        },
        "source_note": "核对营业执照原件与税务登记",
    })
    assert prof.status_code == 200
    assert prof.json()["revision"] == 1
    assert prof.json()["fields"]["registered_capital"] == "5000万元"

    # 2. Grouped upload + structured_facts + expiring date
    soon = (date.today() + timedelta(days=10)).isoformat()
    img_a = _png_bytes((20, 60, 100))
    img_b = _png_bytes((40, 80, 120))
    up1 = client.post("/company/materials", files={"file": ("contract_p1.png", img_a, "image/png")}, data={
        "metadata": json.dumps({
            "name": "酒泉合同首页", "category": "performance_contract", "status": "pending_review",
            "group_key": "perf-jiuquan-2025", "group_title": "2025酒泉阴保运维合同",
            "tags": ["阴保", "国家管网"], "valid_through": soon,
            "structured_facts": {"client_name": "酒泉分公司", "contract_amount_wan": 280.5,
                                 "signed_year": "2025", "has_acceptance": True, "page_role": "合同首页"},
        }, ensure_ascii=False),
    })
    assert up1.status_code == 201, up1.text
    m1 = up1.json()
    assert m1["group_key"] == "perf-jiuquan-2025"
    assert m1["structured_facts"]["contract_amount_wan"] == 280.5

    up2 = client.post("/company/materials", files={"file": ("contract_p2.png", img_b, "image/png")}, data={
        "metadata": json.dumps({
            "name": "酒泉验收报告", "category": "performance_contract", "status": "pending_review",
            "group_key": "perf-jiuquan-2025", "group_title": "2025酒泉阴保运维合同",
            "structured_facts": {"page_role": "验收报告", "has_acceptance": True},
        }, ensure_ascii=False),
    })
    assert up2.status_code == 201
    m2 = up2.json()

    # 3. Online file preview endpoint works for admin & member with nosniff
    preview = client.get(f"/company/materials/{m1['material_id']}/file")
    assert preview.status_code == 200
    assert preview.content == img_a
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert "inline" in preview.headers["content-disposition"]

    # 4. Atomic batch status activation
    batch = client.post("/company/materials/batch-status", json={
        "items": [
            {"material_id": m1["material_id"], "expected_version": m1["version"]},
            {"material_id": m2["material_id"], "expected_version": m2["version"]},
        ],
        "status": "active",
        "source_note": "人工核对原件后批量启用",
    })
    assert batch.status_code == 200
    assert batch.json()["updated_count"] == 2
    assert all(row["status"] == "active" and row["version"] == 2 for row in batch.json()["materials"])

    # Stale version conflict rejects cleanly
    stale = client.post("/company/materials/batch-status", json={
        "items": [{"material_id": m1["material_id"], "expected_version": 1}],
        "status": "inactive",
    })
    assert stale.status_code == 409

    # 5. Library health dashboard reflects groups, active counts, and 30-day expiry warning
    health = client.get("/company/library/health")
    assert health.status_code == 200
    h = health.json()
    assert h["counts"]["active"] == 2
    assert h["counts"]["groups"] == 1
    assert h["counts"]["expiring_30d_active"] == 1
    assert len(h["expiring_items"]) == 1
    assert h["profile"]["filled_count"] == 8

    # 6. Curated v2 grouped import strictly enforces pending_review and idempotency
    import_root = tmp_path / "curated"
    (import_root / "certs").mkdir(parents=True)
    cert_bytes = _png_bytes((90, 40, 40))
    cert_path = import_root / "certs" / "license.png"
    cert_path.write_bytes(cert_bytes)
    cert_sha = hashlib.sha256(cert_bytes).hexdigest()

    bad_manifest = tmp_path / "bad-manifest.json"
    bad_manifest.write_text(json.dumps({
        "schema_version": "company.library.import.v2",
        "batch_id": "test-batch-bad",
        "entries": [{
            "origin_key": "lic-1", "relative_path": "certs/license.png", "sha256": cert_sha,
            "size_bytes": len(cert_bytes), "name": "营业执照副本", "category": "business_license",
            "status": "active", "source_provenance": {"source_bid": "原件目录"},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(LibraryProblem):
        import_grouped_materials(library, admin["user_id"], bad_manifest, import_root)

    good_manifest = tmp_path / "good-manifest.json"
    good_manifest.write_text(json.dumps({
        "schema_version": "company.library.import.v2",
        "batch_id": "test-batch-1",
        "entries": [{
            "origin_key": "lic-1", "relative_path": "certs/license.png", "sha256": cert_sha,
            "size_bytes": len(cert_bytes), "name": "营业执照副本", "category": "business_license",
            "group_key": "core-license", "group_title": "营业执照正副本",
            "tags": ["营业执照"], "structured_facts": {"page_role": "副本原件"},
            "source_provenance": {"source_bid": "原件目录", "source_locator": "营业执照/副本.png"},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    res1 = import_grouped_materials(library, admin["user_id"], good_manifest, import_root)
    assert res1["imported"] == 1 and res1["already_imported"] == 0 and res1["group_count"] == 1
    res2 = import_grouped_materials(library, admin["user_id"], good_manifest, import_root)
    assert res2["imported"] == 0 and res2["already_imported"] == 1

    # 7. Worker role separation: ingest-only worker processes material ingest without claiming generation runs
    staged = engine.stage_new({"nonce": "gen-1"}, fixture=True)
    proj = db.create_project(admin["user_id"], "Role test")
    run = db.create_run(admin["user_id"], proj["project_id"], "k1", digest("k1"),
                        state_ref=staged.state_ref, state=staged.state)
    library.queue_ingest(admin["user_id"], m1["material_id"], 2)

    ingest_worker = Worker(db, engine, "w-ingest", role="ingest")
    assert ingest_worker.run_once() is True
    assert db.get_run(admin["user_id"], proj["project_id"], run["run_id"])["status"] == "queued"
    assert ingest_worker.run_once() is False

    gen_worker = Worker(db, engine, "w-gen", role="generation")
    assert gen_worker.run_once() is True
    assert db.get_run(admin["user_id"], proj["project_id"], run["run_id"])["status"] == "succeeded"

    # 8. Member can read library health and preview public files, but cannot batch-update status
    member_client = TestClient(app)
    assert member_client.post("/auth/login", json={"username": "member", "password": "MemberPass#2026"}).status_code == 200
    assert member_client.get("/company/library/health").status_code == 200
    assert member_client.get(f"/company/materials/{m1['material_id']}/file").status_code == 200
    assert member_client.post("/company/materials/batch-status", json={
        "items": [{"material_id": m1["material_id"], "expected_version": 2}],
        "status": "inactive",
    }).status_code == 404


def test_detect_type_accepts_jpeg_without_n_frames(tmp_path):
    import hashlib
    from PIL import Image
    from company_bid.platform.uploads import OTHER_FORMATS, detect_type, verified_copy

    jpg_path = tmp_path / "sample.jpg"
    Image.new("RGB", (16, 16), color=(12, 34, 56)).save(jpg_path, format="JPEG")
    sha = hashlib.sha256(jpg_path.read_bytes()).hexdigest()
    with verified_copy(jpg_path, "sample.jpg", tmp_path / "tmp", max_bytes=1024 * 1024, expected_sha256=sha) as incoming:
        assert detect_type(incoming, OTHER_FORMATS) == "jpeg"
