from hashlib import sha256
from io import BytesIO

import pytest
from docx import Document
from psycopg import errors
from psycopg.types.json import Jsonb

from company_bid.platform import archive_assistant_export as exporter, archive_index
from company_bid.platform.library_m3 import BatchMaterialStatusRequest, Library, MaterialPatch, MaterialWrite, _clean_structured_facts
from company_bid.platform.semi_finished_inputs import freeze_inputs
from company_bid.platform.uploads import IncomingFile
from company_bid.runtime import Executor, NodeSpec
from experiments.deepseek_harness.knowledge import Knowledge
from test_archive_assistant_export import _png, _source, actors  # noqa: F401
from test_m2_platform import platform, web  # noqa: F401


class RecordingEmbedder:
    model_id = "test-onnx-64"
    dimensions = 64

    def __init__(self):
        self.batches = []

    def encode_documents(self, texts):
        self.batches.append(texts)
        return [[1.0] + [0.0] * 63 for _ in texts]

    def embed_query(self, text):
        return [1.0] + [0.0] * 63


@pytest.mark.parametrize("key,value", [
    ("employment_status", "working"), ("employment_status", True), ("dispatch_status", ["available"]),
    ("dispatch_status", "busy"), ("current_project", "项" * 201), ("current_project", "A\nB"),
    ("available_after", "2026-02-29"), ("available_after", "2026-2-03"), ("available_after", 20261212),
])
def test_rejects_invalid_personnel_metadata(key, value):
    with pytest.raises(ValueError):
        _clean_structured_facts({key: value})


def test_accepts_personnel_status_with_calendar_validation():
    facts = {"employment_status": " retired_rehire ", "dispatch_status": "restricted",
             "current_project": "项" * 200, "available_after": "2028-02-29"}
    assert _clean_structured_facts(facts) == {**facts, "employment_status": "retired_rehire"}
    assert _clean_structured_facts({"employment_status": None, "available_after": ""}) == {}


def test_014_sync_cache_and_frozen_mcp(actors, monkeypatch):
    db, path, _, (administrator, admin), (operator, member) = actors
    assert db.database_name.startswith("company_bid_m2_test_")
    library = Library(db, path / "store")
    backend = RecordingEmbedder()
    monkeypatch.setattr(archive_index, "get_embedding_backend", lambda: backend)
    monkeypatch.setattr(exporter, "get_embedding_backend", lambda: backend)
    monkeypatch.setattr("company_bid.platform.library_m3.get_embedding_backend", lambda: backend)
    monkeypatch.setattr("experiments.deepseek_harness.knowledge.get_embedding_backend", lambda: backend)

    person = _source(admin, key="field-team", title="测试驻场人员", name="试验岗位",
                     data=_png("red"), category="personnel_social_security",
                     facts={"person_name": "测试员", "dispatch_status": "assigned",
                            "employment_status": "active", "current_project": "现场测试",
                            "available_after": "2027-01-12"})
    proof = path / "proof.png"
    proof_bytes = _png("blue")
    proof.write_bytes(proof_bytes)
    perf, created = library.add_material(
        administrator["user_id"], IncomingFile(proof, proof.name, sha256(proof_bytes).hexdigest(), len(proof_bytes)),
        MaterialWrite(name="合同证据", category="performance_contract", status="active",
                      group_key="field-contract", group_title="测试设备采购"),
        source_metadata={"basis": "archive_assistant_intake"},
    )
    assert created
    staff_gid = f"library-image-{person['material_id']}-1"
    perf_gid = "library-group-performance_contract-field-contract"
    assert [len(batch) for batch in backend.batches] == [1, 1]
    with db._transaction() as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = %s",
                            ("014_archive_embeddings_and_status.sql",)).fetchone()
        old = conn.execute("SELECT group_id, updated_at FROM company_archive_embeddings ORDER BY group_id").fetchall()
        assert {row["group_id"] for row in old} == {staff_gid, perf_gid}
        assert archive_index.sync_current_archive_embeddings(conn, library=library)["unchanged"] == 2
        assert conn.execute("SELECT group_id, updated_at FROM company_archive_embeddings ORDER BY group_id").fetchall() == old
        for gid, dimensions, raw in (("x", 64, bytes(256)), ("library-group-truncated", 64, bytes(255)),
                                      ("library-group-too-short", 63, bytes(252))):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute("""INSERT INTO company_archive_embeddings
                    (group_id, model_id, content_sha256, dimensions, vector_f32) VALUES (%s,%s,%s,%s,%s)""",
                             (gid, backend.model_id, "0" * 64, dimensions, raw))

    # The assistant rechecks access and obtains a new index only when the catalog changes.
    user = operator["user_id"]
    first = exporter._catalog(library, user)
    assert exporter._catalog(library, administrator["user_id"]) is first
    matches, counts = exporter._matched_packages(*first, exporter.SearchPlan(categories=["personnel_social_security"]))
    assert counts["confirmed_total"] == 1
    assert "现场测试" in matches[0][1]["dispatch_warning"]

    with db._transaction() as conn:
        conn.execute("""INSERT INTO company_archive_card_overrides
            (group_id, revision, source_sha256, card, reviewed_by) VALUES (%s,1,%s::sha256_hex[],%s,%s)""",
                     (staff_gid, [person["sha256"]], Jsonb({"verification_status": "human_verified",
                        "employment_status": "resigned", "current_project": "经办修订"}), administrator["user_id"]))
        assert archive_index.sync_current_archive_embeddings(conn, library=library)["encoded"] == 1
    assert [len(batch) for batch in backend.batches] == [1, 1, 1]
    second = exporter._catalog(library, user)
    assert second is not first and exporter._catalog(library, user) is second
    assert not exporter._matched_packages(*second, exporter.SearchPlan(categories=["personnel_social_security"]))[0]
    departed = exporter.SearchPlan(employment_status="resigned", include_resigned=True, filter_mode="strict")
    assert exporter._matched_packages(*second, departed)[0][0][1]["employment_status"] == "resigned"
    assert member.get(f"/company/materials/{person['material_id']}").json()["personnel_status"]["employment_status"] == "resigned"

    # Freeze under the authorized project, then read via the same DB-free MCP loader.
    project = db.create_project(user, "合成招标")
    word = Document()
    word.add_paragraph("合成招标示例")
    stream = BytesIO()
    word.save(stream)
    source = path / "synthetic-tender.docx"
    source.write_bytes(stream.getvalue())
    incoming = IncomingFile(source, source.name, sha256(stream.getvalue()).hexdigest(), len(stream.getvalue()))
    tender = library.add_input(user, project["project_id"], incoming, "tender")
    with db._transaction() as conn:
        frozen = library.freeze_for_run(conn, user, project["project_id"], tender["input_id"], pipeline="semi_finished_agent")
    assert "platform_archive_embeddings" in frozen.initial_input
    library.edit_material(administrator["user_id"], perf["material_id"], MaterialPatch(name="已变更原件名称"))
    assert exporter._catalog(library, user) is not second
    engine_root = library.store.root
    work = engine_root / "archive-vector-freeze-probe"
    work.mkdir()
    captured = []

    def freeze(ctx, data):
        binding, _, _ = freeze_inputs(ctx, data, work, lambda: None, backend="offline")
        captured.append(binding)
        return binding

    executor = Executor(engine_root, [NodeSpec("FREEZE", "archive-vector-test.v1", freeze)], {})
    state = executor.execute(executor.create_run(frozen.initial_input))
    assert state["status"] == "succeeded", state
    loaded = Knowledge(captured[0]["path"])
    assert loaded.package_index.search_performances(query="藏文")["items"][0]["group_id"] == perf_gid
    assert loaded.package_index.search_personnel()["excluded_count"] == 1
    with pytest.raises(ValueError, match="已离职"):
        loaded.evidence_group(staff_gid)

    library.batch_update_status(administrator["user_id"], BatchMaterialStatusRequest.model_validate({
        "status": "inactive", "items": [{"material_id": perf["material_id"], "expected_version": 2}],
    }))
    with db._transaction() as conn:
        rows = archive_index.PostgresArchiveVectorStore(conn).fingerprints(backend.model_id)
        assert list(rows) == [staff_gid]


def test_personnel_status_updates_sync_entire_package_and_preserve_page_roles(actors, monkeypatch):
    db, _, _, (_, admin), (_, member) = actors
    backend = RecordingEmbedder()
    monkeypatch.setattr(archive_index, "get_embedding_backend", lambda: backend)
    monkeypatch.setattr("company_bid.platform.library_m3.get_embedding_backend", lambda: backend)

    p1 = _source(admin, key="staff-sync", title="张工·全套", name="张工-身份证",
                 data=_png("blue"), category="personnel_social_security",
                 facts={"person_name": "张工", "page_role": "身份证"})
    p2 = _source(admin, key="staff-sync", title="张工·全套", name="张工-职称证",
                 data=_png("green"), category="personnel_social_security",
                 facts={"person_name": "张工", "page_role": "高级职称证", "certificate_level": "高级工程师"})

    # 1) Group-level endpoint updates ALL pages atomically while preserving per-page fields
    forbidden = member.patch("/company/personnel-groups/staff-sync/status", json={
        "employment_status": "active", "dispatch_status": "assigned", "current_project": "西部管道项目",
    })
    assert forbidden.status_code == 404
    missing = admin.patch("/company/personnel-groups/not-exist/status", json={
        "employment_status": "active", "dispatch_status": "available",
    })
    assert missing.status_code == 404

    resp = admin.patch("/company/personnel-groups/staff-sync/status", json={
        "employment_status": "active",
        "dispatch_status": "assigned",
        "current_project": "西部管道改造项目",
        "available_after": "2027-06-30",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["total_count"] == 2 and resp.json()["updated_count"] == 2

    d1 = admin.get(f"/company/materials/{p1['material_id']}").json()
    d2 = admin.get(f"/company/materials/{p2['material_id']}").json()
    for d, role in ((d1, "身份证"), (d2, "高级职称证")):
        assert d["structured_facts"]["page_role"] == role
        assert d["structured_facts"]["employment_status"] == "active"
        assert d["structured_facts"]["dispatch_status"] == "assigned"
        assert d["structured_facts"]["current_project"] == "西部管道改造项目"
        assert d["structured_facts"]["available_after"] == "2027-06-30"
        assert d["personnel_status"]["dispatch_status"] == "assigned"
    assert d2["structured_facts"]["certificate_level"] == "高级工程师"

    # 2) Single-material edit on p1 automatically syncs p2 (including clearing current_project/available_after)
    r_single = admin.patch(f"/company/materials/{p1['material_id']}", json={
        "expected_version": d1["version"],
        "structured_facts": {
            "person_name": "张工",
            "page_role": "身份证",
            "employment_status": "active",
            "dispatch_status": "available",
        },
    })
    assert r_single.status_code == 200, r_single.text
    d1_after = admin.get(f"/company/materials/{p1['material_id']}").json()
    d2_after = admin.get(f"/company/materials/{p2['material_id']}").json()
    for d in (d1_after, d2_after):
        assert d["structured_facts"]["employment_status"] == "active"
        assert d["structured_facts"]["dispatch_status"] == "available"
        assert "current_project" not in d["structured_facts"]
        assert "available_after" not in d["structured_facts"]
        assert d["personnel_status"]["dispatch_status"] == "available"
    assert d2_after["structured_facts"]["page_role"] == "高级职称证"
    assert d2_after["structured_facts"]["certificate_level"] == "高级工程师"
