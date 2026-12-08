"""Unit & integration tests for P2 multi-vector MaxSim, DashScope client + fallback,
4-stage precision retrieval, SQL aggregation, and page-text drill-down assistant tools.

All pytest cases here are strictly offline (zero external network calls).
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from psycopg import errors

from company_bid.archive_vector_cache import ContiguousVectorCache, VectorEntry, upsert_archive_vectors_pg
from company_bid.dashscope_retrieval import (
    DashScopeError,
    DashScopeRetrievalClient,
    pack_vector,
    unpack_vector,
)
from company_bid.platform.archive_assistant_chat_store import ChatStore
from company_bid.platform.archive_assistant_tools import invoke_tool
from company_bid.platform.archive_entities import entity_id_for, record_verified_page_ocr
from company_bid.platform.archive_retrieval import (
    aggregate_archive_entities,
    read_archive_page_text,
    search_archive_entities,
    sync_entity_multi_vectors,
)
from company_bid.platform.library_m3 import Library, MaterialWrite
from company_bid.platform.uploads import IncomingFile
from test_archive_assistant_export import _png, _source, actors  # noqa: F401
from test_archive_assistant_intake import pdf
from test_m2_platform import platform, web  # noqa: F401


def _unit_vec(dim: int, hot_idx: int, extra: dict[int, float] | None = None) -> np.ndarray:
    v = np.zeros((dim,), dtype=np.float32)
    v[hot_idx] = 1.0
    for k, val in (extra or {}).items():
        v[k] = val
    return v / np.linalg.norm(v)


def test_p2_compact_vector_quantization_and_mmap_maxsim(tmp_path):
    rng = np.random.default_rng(42)
    raw = rng.standard_normal(512).astype(np.float32)
    raw /= np.linalg.norm(raw)

    for dtype, max_err in (("f32", 1e-6), ("f16", 2e-3), ("sq8", 8e-3)):
        packed = pack_vector(raw, dtype=dtype)
        restored = unpack_vector(packed, 512, dtype=dtype)
        assert restored.shape == (512,)
        assert float(np.max(np.abs(restored - raw))) < max_err
        assert float(np.dot(restored, raw)) > 0.999

    cache = ContiguousVectorCache("dashscope/text-embedding-v4@512", 512, cache_dir=tmp_path)
    # Contract A has generic main vector (dim 0) + 18th late sub-item matching dim 18 (AC mitigation)
    cache.upsert_entries([
        VectorEntry("ent-a", "entity_main", "main", _unit_vec(512, 0), snippet="年度综合维保主合同"),
        VectorEntry("ent-a", "contract_sub_item", "sub-18", _unit_vec(512, 18), snippet="高压输电走廊交流干扰排流治理", source_pages=(42, 43)),
        VectorEntry("ent-b", "entity_main", "main", _unit_vec(512, 1), snippet="普通储罐喷砂防腐合同"),
    ])
    assert cache.active_count == 3

    # Query aligned with sub-item #18 -> MaxSim ranks ent-a #1 with exact sub-item snippet & pages!
    hits = cache.search_maxsim(_unit_vec(512, 18), top_k=5)
    assert hits[0].entity_id == "ent-a"
    assert hits[0].granularity == "contract_sub_item"
    assert hits[0].source_pages == (42, 43)
    assert "交流干扰排流" in hits[0].snippet

    # Persist mmap & reload cleanly
    cache.save_mmap(tmp_path)
    reloaded = ContiguousVectorCache.load_mmap("dashscope/text-embedding-v4@512", 512, tmp_path)
    assert reloaded is not None and reloaded.active_count == 3
    hits2 = reloaded.search_maxsim(_unit_vec(512, 18), top_k=5)
    assert hits2[0].entity_id == "ent-a" and hits2[0].source_pages == (42, 43)

    # Soft-delete removes entity immediately without rebuilding matrix
    assert reloaded.soft_delete_entity("ent-a") == 2
    assert reloaded.active_count == 1
    hits3 = reloaded.search_maxsim(_unit_vec(512, 18), top_k=5)
    assert all(h.entity_id != "ent-a" for h in hits3)


def test_p2_dashscope_client_batching_rerank_timeout_and_ledger():
    calls = []

    def fake_transport(url, payload, headers, timeout):
        assert headers["Authorization"] == "Bearer sk-fake-dashscope"
        calls.append((url, payload, timeout))
        if "embeddings" in url:
            n = len(payload["input"])
            assert n <= 10
            return {
                "data": [{"index": i, "embedding": [1.0] + [0.0] * 63} for i in range(n)],
                "usage": {"total_tokens": n * 20},
            }
        # Rerank endpoint
        n = len(payload["input"]["documents"])
        return {
            "output": {
                "results": [
                    {"index": n - 1 - i, "relevance_score": round(0.95 - i * 0.2, 4)}
                    for i in range(n)
                ]
            },
            "usage": {"total_tokens": 120},
        }

    client = DashScopeRetrievalClient(api_key="sk-fake-dashscope", dimensions=64, transport=fake_transport)
    vecs = client.encode_documents([f"文档{i}" for i in range(13)])
    assert len(vecs) == 13
    assert [len(c[1]["input"]) for c in calls] == [10, 3]
    rr = client.rerank("测试查询", ["低相关", "高相关"])
    assert rr[0].index == 1 and rr[0].relevance_score == pytest.approx(0.95)
    assert len(client.usage_records) == 3
    assert all(r.status == "ok" and r.estimated_cny > 0 for r in client.usage_records)

    # Timeout raises DashScopeError(is_timeout=True) and logs degraded ledger record
    def timeout_transport(url, payload, headers, timeout):
        raise DashScopeError("DASHSCOPE_TIMEOUT", "timeout", is_timeout=True)

    slow_client = DashScopeRetrievalClient(api_key="sk-fake", dimensions=64, transport=timeout_transport)
    with pytest.raises(DashScopeError) as exc_info:
        slow_client.embed_query("超时查询")
    assert exc_info.value.is_timeout is True
    assert slow_client.usage_records[-1].status == "timeout"
    assert slow_client.usage_records[-1].degraded is True


def test_p2_four_stage_retrieval_degradation_aggregate_and_page_text_tools(actors, tmp_path):
    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")
    db.migrate()

    with db._transaction() as conn:
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = %s",
            ("018_archive_multi_vectors.sql",),
        ).fetchone()
        # Verify archive_vectors byte-length check constraint for f16
        with pytest.raises(errors.CheckViolation), conn.transaction():
            conn.execute(
                """INSERT INTO archive_vectors
                   (entity_id, granularity, item_key, model_id, content_sha256, dimensions, storage_dtype, vector_bytes)
                   VALUES ('e1','entity_main','main','m1',%s,64,'f16',%s)""",
                ("0" * 64, b"\x00" * 10),
            )

    # Seed realistic comprehensive contract (PDF with native text + 2 sub-items), another contract,
    # an active engineer, a resigned engineer, and a technical_reference!
    pdf_path = pdf(
        tmp_path,
        "西部综合合同.pdf",
        [
            ["技术服务合同", "合同编号：HT-2025-CP88", "甲方：国家管网西部管道公司"],
            ["第二页 质保期24个月，总里程186公里，高压输电走廊交流干扰排流治理"],
        ],
    )
    pdf_bytes = pdf_path.read_bytes()
    m_comp, _ = library.add_material(
        admin_user["user_id"],
        IncomingFile(pdf_path, pdf_path.name, sha256(pdf_bytes).hexdigest(), len(pdf_bytes)),
        MaterialWrite(
            name="西部综合合同.pdf",
            category="performance_contract",
            status="active",
            group_key="west-cp88",
            group_title="国家管网西部管道2025年度综合维保合同",
            structured_facts={
                "client_name": "国家管网西部管道公司",
                "signed_year": 2025,
                "contract_amount_wan": 480,
                "has_contract_stamp": True,
                "has_acceptance": True,
                "service_scope": "站场常规巡检及综合运维",
                "remarks": "合同编号 HT-2025-CP88",
                "sub_items": [
                    {"discipline_tag": "储罐场站", "title_or_summary": "储罐区常规防腐涂层修补", "amount_wan": 200, "source_pages": [1]},
                    {"discipline_tag": "阴极保护", "title_or_summary": "高压输电走廊交流干扰排流治理及固态去耦合器安装", "amount_wan": 280, "source_pages": [2]},
                ],
            },
        ),
    )
    _source(
        admin,
        key="tank-2024",
        title="华东储罐喷砂涂装合同",
        name="首页.png",
        data=_png("blue"),
        category="performance_contract",
        facts={
            "client_name": "中石化华东管道储运分公司",
            "signed_year": 2024,
            "contract_amount_wan": 120,
            "has_contract_stamp": True,
            "service_scope": "地上储罐外壁喷砂除锈与漆膜涂装",
            "remarks": "合同编号 HT-2024-TK01",
        },
    )
    _source(
        admin,
        key="eng-active",
        title="张照东 · 人员资质",
        name="CP2证书.png",
        data=_png("green"),
        category="personnel_social_security",
        facts={
            "person_name": "张照东",
            "certificate_name": "AMPP CP2",
            "certificate_level": "CP2",
            "certificate_no": "AMPP-208905",
            "employment_status": "active",
            "dispatch_status": "available",
            "has_social_security": True,
            "has_labor_contract": True,
        },
    )
    _source(
        admin,
        key="eng-resigned",
        title="离职员工 · 人员资质",
        name="CP3证书.png",
        data=_png("red"),
        category="personnel_social_security",
        facts={
            "person_name": "李离职",
            "certificate_name": "AMPP CP3",
            "certificate_level": "CP3",
            "employment_status": "resigned",
            "dispatch_status": "restricted",
        },
    )
    _source(
        admin,
        key="tech-ref-1",
        title="交流干扰排流施工工艺方案（技术参考）",
        name="方案.png",
        data=_png("gray"),
        category="technical_reference",
        facts={"service_scope": "高压输电走廊交流干扰排流治理施工工艺参考"},
    )

    comp_eid = entity_id_for("performance_contract", "west-cp88")
    tank_eid = entity_id_for("performance_contract", "tank-2024")
    eng_eid = entity_id_for("personnel_social_security", "eng-active")

    # Deterministic mock DashScope client: maps AC-mitigation sub-item to axis 5, tank to axis 9
    def _vec_for_text(t: str) -> list[float]:
        if any(k in t for k in ("交流干扰", "固态去耦合", "高压输电", "强电诱导")):
            return _unit_vec(64, 5).tolist()
        if any(k in t for k in ("储罐", "喷砂", "漆膜", "涂装")):
            return _unit_vec(64, 9).tolist()
        if any(k in t for k in ("食堂", "幼儿园", "CT机")):
            return _unit_vec(64, 30).tolist()
        return _unit_vec(64, 1).tolist()

    def mock_dashscope_transport(url, payload, headers, timeout):
        if "embeddings" in url:
            texts = payload["input"]
            return {
                "data": [{"index": i, "embedding": _vec_for_text(txt)} for i, txt in enumerate(texts)],
                "usage": {"total_tokens": len(texts) * 30},
            }
        q = payload["input"]["query"]
        docs = payload["input"]["documents"]
        results = []
        for idx, doc in enumerate(docs):
            if "食堂" in q:
                sc = 0.12  # Out-of-domain negative -> below 0.45 threshold!
            elif "强电诱导" in q and "交流干扰" in doc:
                sc = 0.91
            elif "喷砂" in q and "喷砂" in doc:
                sc = 0.88
            else:
                sc = 0.25
            results.append({"index": idx, "relevance_score": sc})
        return {"output": {"results": results}, "usage": {"total_tokens": 150}}

    ds_client = DashScopeRetrievalClient(api_key="sk-test", dimensions=64, transport=mock_dashscope_transport)
    ds_cache = ContiguousVectorCache(ds_client.model_id, 64)

    with db._transaction() as conn:
        sync_res = sync_entity_multi_vectors(conn, embedder=ds_client, storage_dtype="f16", cache=ds_cache)
        assert sync_res["encoded"] >= 5  # 4 active entities + 2 sub-items (plus tech_ref)

        # 1) L2 Exact pass-through by contract_code & cert_no
        ex1 = search_archive_entities(
            conn, query="HT-2025-CP88", provider_mode="dashscope",
            dashscope_client=ds_client, dashscope_cache=ds_cache,
        )
        assert ex1["items"][0]["entity_id"] == comp_eid
        assert ex1["items"][0]["match_reason"] == "exact_passthrough"

        ex2 = search_archive_entities(
            conn, query="AMPP-208905", category="personnel_social_security", provider_mode="local",
        )
        assert ex2["items"][0]["entity_id"] == eng_eid
        assert ex2["items"][0]["match_reason"] == "exact_passthrough"

        # 2) L3 + L4 Cross-term semantic query hitting buried comprehensive sub-item + qwen3-rerank!
        # Also verifies technical_reference is NEVER returned in qualification search!
        cross = search_archive_entities(
            conn, query="输电线路强电诱导电压排流治理", category="performance_contract",
            provider_mode="dashscope", dashscope_client=ds_client, dashscope_cache=ds_cache,
        )
        assert cross["retrieval_mode"] == "online_rerank"
        assert cross["low_confidence"] is False
        assert cross["items"][0]["entity_id"] == comp_eid
        assert cross["items"][0]["matched_sub_item"] is not None
        assert cross["items"][0]["matched_sub_item"]["source_pages"] == [2]
        assert all(it["category"] != "technical_reference" for it in cross["items"])

        # 3) Out-of-domain negative rejection
        neg = search_archive_entities(
            conn, query="单位职工食堂配餐服务", category="performance_contract",
            provider_mode="dashscope", dashscope_client=ds_client, dashscope_cache=ds_cache,
        )
        assert neg["low_confidence"] is True
        assert neg["low_confidence_hint"]

        # 4) Timeout graceful degradation -> retrieval_mode = 'degraded_local' + ledger recorded
        def fail_timeout(url, payload, headers, timeout):
            raise DashScopeError("DASHSCOPE_TIMEOUT", "timed out", is_timeout=True)

        bad_ds = DashScopeRetrievalClient(api_key="sk-test", dimensions=64, transport=fail_timeout)
        deg = search_archive_entities(
            conn, query="喷砂", category="performance_contract",
            provider_mode="dashscope", dashscope_client=bad_ds, dashscope_cache=ds_cache,
        )
        assert deg["retrieval_mode"] == "degraded_local"
        assert deg["degraded_reason"] == "DASHSCOPE_TIMEOUT"
        assert deg["items"][0]["entity_id"] == tank_eid
        ledger_rows = conn.execute("SELECT operation, status, degraded FROM dashscope_retrieval_ledger").fetchall()
        assert any(r["status"] == "ok" for r in ledger_rows)
        assert any(r["status"] == "timeout" and r["degraded"] for r in ledger_rows)

        # 5) Resigned personnel default isolation
        pers_default = search_archive_entities(conn, category="personnel_social_security", provider_mode="local")
        assert [p["person_name"] for p in pers_default["items"]] == ["张照东"]
        pers_all = search_archive_entities(conn, category="personnel_social_security", include_resigned=True, provider_mode="local")
        assert len(pers_all["items"]) == 2

    # 6) New assistant tools: archive_read_page_text & archive_aggregate via invoke_tool
    store = ChatStore(library)
    thread = store.create(member_user["user_id"], "P2 助手工具验证")["thread_id"]
    store.begin(member_user["user_id"], thread, content="查统计与合同明细")

    agg_year = invoke_tool(library, member_user["user_id"], thread, "archive_aggregate", {
        "group_by": "year", "category": "performance_contract",
    })
    assert agg_year["total_entities"] == 2
    assert agg_year["grand_total_amount_wan"] == pytest.approx(600.0)
    by_yr = {b["bucket"]: b for b in agg_year["buckets"]}
    assert by_yr["2025"]["entity_count"] == 1 and by_yr["2025"]["total_amount_wan"] == pytest.approx(480.0)
    assert by_yr["2024"]["entity_count"] == 1 and by_yr["2024"]["total_amount_wan"] == pytest.approx(120.0)

    # Resigned staff excluded from default aggregate
    agg_disp = invoke_tool(library, member_user["user_id"], thread, "archive_aggregate", {
        "group_by": "dispatch_status", "category": "personnel_social_security",
    })
    assert agg_disp["total_entities"] == 1

    # Read page 2 native PDF text with paging (offset/limit)
    p2_a = invoke_tool(library, member_user["user_id"], thread, "archive_read_page_text", {
        "group_key": "west-cp88", "category": "performance_contract", "page_no": 2, "offset": 0, "limit": 100,
    })
    assert p2_a["text_source"] == "native_text"
    assert "质保期24个月" in p2_a["text"] and "186公里" in p2_a["text"]

    # Also verify HTTP /company/entities/aggregate endpoint
    http_agg = member.get("/company/entities/aggregate?group_by=owner&category=performance_contract")
    assert http_agg.status_code == 200
    assert http_agg.json()["grand_total_amount_wan"] == pytest.approx(600.0)


def test_p2_hybrid_mode_end_to_end_http_assistant_write_sync_and_timeout(actors, monkeypatch):
    from company_bid.platform import archive_retrieval as ret_mod

    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")
    ret_mod.reset_hybrid_runtimes()

    state = {"fail": False, "calls": 0}

    def _vec(t: str) -> list[float]:
        if any(k in t for k in ("排流", "交流干扰", "强电诱导")):
            return _unit_vec(64, 7).tolist()
        if any(k in t for k in ("喷砂", "涂装")):
            return _unit_vec(64, 12).tolist()
        return _unit_vec(64, 2).tolist()

    def transport(url, payload, headers, timeout):
        state["calls"] += 1
        if state["fail"]:
            raise DashScopeError("DASHSCOPE_TIMEOUT", "simulated timeout", is_timeout=True)
        if "embeddings" in url:
            inputs = payload["input"]
            return {
                "data": [{"index": i, "embedding": _vec(x)} for i, x in enumerate(inputs)],
                "usage": {"total_tokens": len(inputs) * 15},
            }
        q = payload["input"]["query"]
        docs = payload["input"]["documents"]
        res = []
        for i, d in enumerate(docs):
            if "医院手术室" in q:
                sc = 0.18
            elif "强电诱导" in q and "交流干扰" in d:
                sc = 0.93
            else:
                sc = 0.22
            res.append({"index": i, "relevance_score": sc})
        return {"output": {"results": res}, "usage": {"total_tokens": 80}}

    monkeypatch.setenv("COMPANY_BID_EMBEDDING_PROVIDER", "hybrid")
    monkeypatch.setenv("COMPANY_BID_EMBEDDING_DISABLED", "1")
    monkeypatch.setattr(
        ret_mod,
        "_create_dashscope_client",
        lambda: DashScopeRetrievalClient(api_key="sk-hybrid-test", dimensions=64, transport=transport),
    )

    try:
        # 1) Write automatically syncs DashScope multi-vectors (entity_main + contract_sub_item)
        _source(
            admin,
            key="hyb-comp",
            title="西部综合运维合同",
            name="合同首页.png",
            data=_png("blue"),
            category="performance_contract",
            facts={
                "client_name": "西部管道公司",
                "signed_year": 2025,
                "contract_amount_wan": 320,
                "has_contract_stamp": True,
                "service_scope": "常规巡检维护",
                "sub_items": [
                    {"discipline_tag": "阴极保护", "title_or_summary": "高压线路交流干扰排流治理", "source_pages": [9]},
                ],
            },
        )
        _source(
            admin,
            key="hyb-paint",
            title="储罐喷砂涂装合同",
            name="首页.png",
            data=_png("green"),
            category="performance_contract",
            facts={"client_name": "华东管道", "signed_year": 2024, "contract_amount_wan": 80, "service_scope": "喷砂涂装"},
        )
        with db._transaction() as conn:
            vcount = conn.execute(
                "SELECT count(*) AS n FROM archive_vectors WHERE model_id = 'dashscope/text-embedding-v4@64' AND is_active"
            ).fetchone()["n"]
            assert vcount == 3  # 2 entity_main + 1 contract_sub_item

        # 2) HTTP POST /company/assistant/search uses 4-stage online_rerank
        r_http = member.post("/company/assistant/search", json={"query": "强电诱导电压排流"})
        assert r_http.status_code == 200, r_http.text
        hbody = r_http.json()
        assert hbody["retrieval_mode"] == "online_rerank"
        assert hbody["low_confidence"] is False
        assert hbody["matches"][0]["group_key"] == "hyb-comp"
        assert hbody["matches"][0]["matched_sub_item"]["source_pages"] == [9]

        # 3) HTTP GET /company/entities/search works directly too
        r_ent = member.get("/company/entities/search?query=强电诱导电压排流&category=performance_contract")
        assert r_ent.status_code == 200
        assert r_ent.json()["retrieval_mode"] == "online_rerank"
        assert r_ent.json()["items"][0]["group_key"] == "hyb-comp"

        # 4) Conversational assistant `archive_search` tool uses online_rerank & pushes low_confidence_hint
        store = ChatStore(library)
        thread = store.create(member_user["user_id"], "hybrid 检索验证")["thread_id"]
        store.begin(member_user["user_id"], thread, content="查业绩")
        res_pos = invoke_tool(library, member_user["user_id"], thread, "archive_search", {
            "categories": ["performance_contract"], "keywords": ["强电诱导"], "show_card": True,
        })
        assert res_pos["retrieval_mode"] == "online_rerank"
        assert res_pos["items"][0]["group_key"] == "hyb-comp"
        assert res_pos["items"][0]["matched_sub_item"]["source_pages"] == [9]

        res_neg = invoke_tool(library, member_user["user_id"], thread, "archive_search", {
            "categories": ["performance_contract"], "keywords": ["医院手术室净化空调"],
        })
        assert res_neg["low_confidence"] is True and res_neg["low_confidence_hint"]

        # 5) Pure structured query (no keywords) makes ZERO DashScope calls
        calls_before = state["calls"]
        res_struct = invoke_tool(library, member_user["user_id"], thread, "archive_search", {
            "categories": ["performance_contract"], "year_from": 2025,
        })
        assert res_struct["retrieval_mode"] == "structured_filter"
        assert state["calls"] == calls_before

        # 6) DashScope timeout: material write STILL succeeds (outbox stays pending) & search degrades gracefully!
        state["fail"] = True
        _source(
            admin,
            key="hyb-during-outage",
            title="断网期间录入合同",
            name="首页.png",
            data=_png("yellow"),
            category="performance_contract",
            facts={"client_name": "测试业主", "signed_year": 2025, "contract_amount_wan": 55, "service_scope": "阴保巡检"},
        )
        with db._transaction() as conn:
            pending = conn.execute(
                "SELECT entity_id FROM archive_index_outbox WHERE status = 'pending' AND entity_id = %s",
                (entity_id_for("performance_contract", "hyb-during-outage"),),
            ).fetchone()
            assert pending is not None

        res_deg = invoke_tool(library, member_user["user_id"], thread, "archive_search", {
            "categories": ["performance_contract"], "keywords": ["喷砂"],
        })
        assert res_deg["retrieval_mode"] == "degraded_local"
        assert res_deg["degraded_reason"] == "DASHSCOPE_TIMEOUT"
        assert res_deg["items"][0]["group_key"] == "hyb-paint"
    finally:
        ret_mod.reset_hybrid_runtimes()


def test_p2_sdk_and_harness_env_forwarding_without_secret_leak(tmp_path, monkeypatch):
    """Ensure both archive_assistant_sdk and bid harness forward hybrid retrieval env vars
    strictly in memory without ever writing raw DSN or DashScope API keys to YAML overlays."""
    import runpy
    from types import SimpleNamespace
    from company_bid.platform import archive_assistant_sdk as asdk
    from company_bid.platform import semi_finished_runner as sfr

    fake_dsn = "host=127.0.0.1 port=5432 dbname=fake user=u password=SUPER_SECRET_PG_PASS"
    fake_ds_key = "sk-dashscope-SUPER-SECRET-TEST-TOKEN"
    fake_key_file = tmp_path / "dashscope.key"
    fake_key_file.write_text("placeholder", encoding="utf-8")

    monkeypatch.setenv("COMPANY_BID_EMBEDDING_PROVIDER", "hybrid")
    monkeypatch.setenv("COMPANY_BID_DASHSCOPE_KEY_FILE", str(fake_key_file))
    monkeypatch.setenv("COMPANY_BID_DASHSCOPE_API_KEY", fake_ds_key)
    monkeypatch.setenv("COMPANY_BID_M2_DSN", fake_dsn)
    monkeypatch.setenv("COMPANY_BID_M2_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("COMPANY_BID_HARNESS_LIGHT_SEARCH", "1")

    # 1) Archive assistant SDK MCP_ENV + _setup forwarding & redaction
    for var in ("COMPANY_BID_EMBEDDING_PROVIDER", "COMPANY_BID_DASHSCOPE_KEY_FILE", "COMPANY_BID_DASHSCOPE_API_KEY"):
        assert var in asdk.MCP_ENV

    monkeypatch.setattr(asdk, "sdk_configuration", lambda: {"node": str(tmp_path / "node.exe"), "cli": str(tmp_path / "bin.js")})
    monkeypatch.setattr(asdk, "credential", lambda: "sk-deepseek-TEST")
    fake_store = SimpleNamespace(root=tmp_path / "store", resolve=lambda rel: tmp_path / "store" / rel)
    fake_lib = SimpleNamespace(db=SimpleNamespace(_dsn=fake_dsn), store=fake_store)
    _cmd, _ws, env, secrets = asdk._setup(fake_lib, "a" * 32, "b" * 32, tmp_path / "chat-root")
    assert env["COMPANY_BID_EMBEDDING_PROVIDER"] == "hybrid"
    assert env["COMPANY_BID_DASHSCOPE_KEY_FILE"] == str(fake_key_file.resolve())
    assert env["COMPANY_BID_DASHSCOPE_API_KEY"] == fake_ds_key
    assert fake_ds_key in secrets
    overlay_text = (tmp_path / "chat-root" / "archive-agent.cordis.patch.yml").read_text(encoding="utf-8")
    assert "SUPER_SECRET_PG_PASS" not in overlay_text
    assert fake_ds_key not in overlay_text

    # 2) Bid harness semi_finished_runner._environment & run_sdk overlay / runtime_environment
    h_env = sfr._environment(sfr.harness_dir())
    assert h_env["COMPANY_BID_EMBEDDING_PROVIDER"] == "hybrid"
    assert h_env["COMPANY_BID_DASHSCOPE_KEY_FILE"] == str(fake_key_file.resolve())
    assert "COMPANY_BID_M2_DSN" not in h_env
    assert "COMPANY_BID_DASHSCOPE_API_KEY" not in h_env

    sdk_mod = runpy.run_path(str(sfr.harness_dir() / "runner/run_sdk.py"))
    args = SimpleNamespace(
        node=tmp_path / "node.exe",
        platform_budget=tmp_path / "budget.json",
        enable_mcp_ocr=False,
        enable_claim_review=False,
        mcp_namespace="bid",
        mcp_command="python",
        mcp_arg=["server.py"],
    )
    bid_overlay = sdk_mod["profile_setup"](args, tmp_path).decode("utf-8")
    assert "COMPANY_BID_EMBEDDING_PROVIDER" in bid_overlay
    assert "COMPANY_BID_M2_DSN" in bid_overlay
    assert "SUPER_SECRET_PG_PASS" not in bid_overlay
    assert fake_ds_key not in bid_overlay

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rt_env = sdk_mod["runtime_environment"](args, run_dir, "sk-deepseek-TEST")
    assert rt_env["COMPANY_BID_EMBEDDING_PROVIDER"] == "hybrid"
    assert rt_env["COMPANY_BID_M2_DSN"] == fake_dsn
    assert rt_env["COMPANY_BID_DASHSCOPE_API_KEY"] == fake_ds_key


def test_p2_harness_light_search_isolation_outbox_recovery_health_and_integrity(actors, tmp_path, monkeypatch):
    """Verify:
    1) Harness light archive search callback enforces SCD Type 2 `frozen_catalog_revision` & excludes resigned/tech ref;
    2) Admin-only `/company/archive/health`, `/outbox/drain` (auto-retrying DASHSCOPE_DEFERRED), `/integrity-audit`;
    3) Worker.drain_archive_outbox_once honors role and throttle interval.
    """
    from types import SimpleNamespace
    from company_bid.platform import archive_retrieval as ret_mod
    from company_bid.platform.archive_entities import current_catalog_revision
    from company_bid.platform.worker import Worker

    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")
    state = {"fail": False}

    def fake_transport(url, payload, headers, timeout):
        if state["fail"]:
            raise DashScopeError("DASHSCOPE_TIMEOUT", "simulated timeout", is_timeout=True)
        if "embeddings" in url:
            inputs = payload["input"]
            data = []
            for idx, txt in enumerate(inputs):
                v = np.full(512, 0.01, dtype=np.float32)
                if any(k in txt for k in ("阴保", "排流", "强电", "防腐")):
                    v[0] = 1.0
                else:
                    v[1] = 1.0
                v /= float(np.linalg.norm(v))
                data.append({"index": idx, "embedding": v.tolist()})
            return {"data": data, "usage": {"total_tokens": len(inputs) * 8}}
        docs = payload["input"]["documents"]
        results = [
            {"index": i, "relevance_score": 0.91 if ("排流" in d or "阴保" in d) else 0.15}
            for i, d in enumerate(docs)
        ]
        results.sort(key=lambda r: -r["relevance_score"])
        return {"output": {"results": results}, "usage": {"total_tokens": 120}}

    monkeypatch.setenv("COMPANY_BID_EMBEDDING_PROVIDER", "hybrid")
    monkeypatch.setenv("COMPANY_BID_DASHSCOPE_API_KEY", "sk-test-offline-mock")
    monkeypatch.setattr(
        ret_mod,
        "_create_dashscope_client",
        lambda: DashScopeRetrievalClient(api_key="sk-test-offline-mock", transport=fake_transport),
    )
    ret_mod.reset_hybrid_runtimes()

    try:
        r_before = _source(
            admin,
            key="iso-old",
            title="西部管道高压交流排流治理项目",
            name="合同首页.png",
            data=_png("blue"),
            category="performance_contract",
            facts={
                "client_name": "国家管网西部管道",
                "signed_year": 2024,
                "contract_amount_wan": 320,
                "service_scope": "阴保有效性及交流排流治理",
                "has_contract_stamp": True,
            },
        )
        assert r_before["material_id"]
        _source(
            admin,
            key="iso-tech",
            title="高压交流排流治理技术规范参考手册",
            name="规范.png",
            data=_png("gray"),
            category="technical_reference",
            facts={"service_scope": "阴保排流技术参考"},
        )
        with db._transaction() as conn:
            frozen_rev = current_catalog_revision(conn)

        # Upload a NEW contract AFTER frozen_rev — must NOT appear when querying `revision=frozen_rev`
        _source(
            admin,
            key="iso-after",
            title="冻结后新增阴保排流合同",
            name="新合同.png",
            data=_png("green"),
            category="performance_contract",
            facts={
                "client_name": "新增业主",
                "signed_year": 2025,
                "contract_amount_wan": 880,
                "service_scope": "阴保交流排流",
            },
        )
        with db._transaction() as conn:
            latest_rev = current_catalog_revision(conn)
        assert latest_rev > frozen_rev

        cb = ret_mod.build_harness_light_archive_search(db._dsn, store_root / "store", library=library)
        res_frozen = cb(
            category="performance_contract",
            revision=frozen_rev,
            include_technical_reference=False,
            query="强电排流",
        )
        assert res_frozen["retrieval_mode"] == "online_rerank"
        assert res_frozen["frozen_catalog_revision"] == frozen_rev
        gkeys_frozen = [item["group_key"] for item in res_frozen["items"]]
        assert "iso-old" in gkeys_frozen
        assert "iso-after" not in gkeys_frozen
        assert "iso-tech" not in gkeys_frozen
        assert res_frozen["total_in_archive"] == 1

        res_latest = cb(
            category="performance_contract",
            revision=latest_rev,
            include_technical_reference=False,
            query="强电排流",
        )
        gkeys_latest = [item["group_key"] for item in res_latest["items"]]
        assert {"iso-old", "iso-after"}.issubset(gkeys_latest)
        assert "iso-tech" not in gkeys_latest

        # RBAC: non-admin member is rejected (platform require_admin returns 404 non-disclosure)
        assert member.get("/company/archive/health").status_code in {403, 404}
        assert member.post("/company/archive/outbox/drain").status_code in {403, 404}
        assert member.post("/company/archive/integrity-audit").status_code in {403, 404}

        # Simulate outage write -> drain while still down (DASHSCOPE_DEFERRED) -> recover -> auto-retry to done
        state["fail"] = True
        _source(
            admin,
            key="iso-deferred",
            title="断网延迟补向量合同",
            name="首页.png",
            data=_png("red"),
            category="performance_contract",
            facts={"client_name": "延迟业主", "signed_year": 2025, "contract_amount_wan": 120, "service_scope": "阴保检测"},
        )
        d1 = admin.post("/company/archive/outbox/drain?limit=20")
        assert d1.status_code == 200
        assert d1.json()["deferred"] >= 1

        h_mid = admin.get("/company/archive/health")
        assert h_mid.status_code == 200
        hb = h_mid.json()
        assert hb["provider_mode"] == "hybrid"
        assert hb["dashscope_key_configured"] is True
        assert hb["outbox"]["dashscope_deferred"] >= 1
        assert hb["dashscope_ledger"]["totals"]["calls"] >= 1

        # Recover DashScope: Worker generation role ignores outbox; admin drain retries DASHSCOPE_DEFERRED -> done
        state["fail"] = False
        fake_engine = SimpleNamespace(store=SimpleNamespace(root=store_root / "store"))
        gen_worker = Worker(db, fake_engine, "w-gen", role="generation")
        assert gen_worker.drain_archive_outbox_once(force=True) is None

        all_worker = Worker(db, fake_engine, "w-all", role="all", outbox_interval_seconds=60.0)
        w_res = all_worker.drain_archive_outbox_once()
        assert w_res is not None and w_res["done"] >= 1
        # Throttled second call within interval returns None
        assert all_worker.drain_archive_outbox_once() is None

        h_after = admin.get("/company/archive/health").json()
        assert h_after["outbox"]["dashscope_deferred"] == 0
        assert h_after["outbox"]["pending"] == 0

        # Integrity audit: clean first, then detect a tampered artifact byte
        ia_ok = admin.post("/company/archive/integrity-audit?limit=100")
        assert ia_ok.status_code == 200
        assert ia_ok.json()["checked"] >= 4
        assert ia_ok.json()["missing_count"] == 0
        assert ia_ok.json()["corrupted_count"] == 0

        with db._transaction() as conn:
            art = conn.execute(
                "SELECT path FROM artifacts WHERE kind = 'public_material' ORDER BY artifact_id LIMIT 1"
            ).fetchone()
        target_file = library.store.resolve(art["path"])
        raw_bytes = target_file.read_bytes()
        target_file.write_bytes(raw_bytes[:-1] + bytes([raw_bytes[-1] ^ 0xFF]))
        try:
            ia_bad = admin.post("/company/archive/integrity-audit?limit=100")
            assert ia_bad.status_code == 200
            assert ia_bad.json()["corrupted_count"] == 1
        finally:
            target_file.write_bytes(raw_bytes)
    finally:
        ret_mod.reset_hybrid_runtimes()


def test_p2_sub_items_crud_personnel_compliance_alerts_and_rerun_search(actors):
    """Verify:
    1) PUT /company/entities/{id}/sub-items (admin-only SCD2 replace preserving prior revision);
    2) GET /company/personnel/compliance-alerts (expired/30/60/90d certs, daterange SS gap/stale/missing, resigned excluded);
    3) Assistant `rerun_search` card action removes a filter chip and updates the card in place (zero LLM call).
    """
    from datetime import date, timedelta
    from company_bid.platform.archive_entities import personnel_compliance_alerts
    from psycopg.types.range import Range

    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")

    # 1) Sub-items SCD2 CRUD
    _source(
        admin,
        key="sub-edit-perf",
        title="华北油气综合维保总包",
        name="首页.png",
        data=_png("blue"),
        category="performance_contract",
        facts={"client_name": "中石化华北油气", "signed_year": 2025, "contract_amount_wan": 1200},
    )
    eid = entity_id_for("performance_contract", "sub-edit-perf")
    # Non-admin rejected
    assert member.put(f"/company/entities/{eid}/sub-items", json={"sub_items": []}).status_code in {403, 404}

    r1 = admin.put(
        f"/company/entities/{eid}/sub-items",
        json={
            "sub_items": [
                {"discipline_tag": "交流排流", "title_or_summary": "500kV固态去耦合器安装调试", "amount_wan": 180.5, "source_pages": [12, 13]},
                {"discipline_tag": "深井阳极", "title_or_summary": "储罐底板深井阳极钻孔施工", "amount_wan": 95, "source_pages": [21]},
            ]
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["count"] == 2
    rev1 = b1["revision"]

    r2 = admin.put(
        f"/company/entities/{eid}/sub-items",
        json={"sub_items": [{"discipline_tag": "外检测", "title_or_summary": "PCM+ACVG全线外检测", "amount_wan": 210, "source_pages": [8]}]},
    )
    assert r2.status_code == 200
    assert r2.json()["count"] == 1
    assert r2.json()["revision"] > rev1

    # Old SCD2 revision still retains original 2 rows
    with db._transaction() as conn:
        old_cnt = conn.execute(
            """SELECT count(*) AS n FROM contract_sub_items
                WHERE entity_id = %s AND from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)""",
            (eid, rev1, rev1),
        ).fetchone()["n"]
        assert old_cnt == 2

    pages_resp = member.get(f"/company/entities/{eid}/pages")
    assert pages_resp.status_code == 200
    assert len(pages_resp.json()["sub_items"]) == 1
    assert pages_resp.json()["sub_items"][0]["discipline_tag"] == "外检测"

    # 2) Personnel compliance alerts (cert expiry buckets + SS gap / stale / missing + resigned excluded)
    ref = date(2026, 12, 8)
    _source(
        admin,
        key="pa-gap",
        title="张工 · 人员资质",
        name="证.png",
        data=_png("green"),
        category="personnel_social_security",
        facts={"person_name": "张工", "employment_status": "active", "dispatch_status": "available"},
    )
    _source(
        admin,
        key="pa-miss",
        title="李工 · 人员资质",
        name="证.png",
        data=_png("red"),
        category="personnel_social_security",
        facts={"person_name": "李工", "employment_status": "active", "has_social_security": False},
    )
    _source(
        admin,
        key="pa-res",
        title="离职王工 · 人员资质",
        name="证.png",
        data=_png("gray"),
        category="personnel_social_security",
        facts={"person_name": "离职王工", "employment_status": "resigned"},
    )
    eid_gap = entity_id_for("personnel_social_security", "pa-gap")
    eid_miss = entity_id_for("personnel_social_security", "pa-miss")
    eid_res = entity_id_for("personnel_social_security", "pa-res")
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO personnel_certificates (cert_id, entity_id, person_name, cert_name, valid_through, is_active)
               VALUES ('c-exp', %s, '张工', '注册安全工程师', %s, true),
                      ('c-20',  %s, '张工', 'AMPP CP3', %s, true),
                      ('c-50',  %s, '李工', '高处作业证', %s, true),
                      ('c-80',  %s, '李工', '无损检测证', %s, true),
                      ('c-res', %s, '离职王工', '已过期离职证', %s, true)""",
            (
                eid_gap, ref - timedelta(days=5),
                eid_gap, ref + timedelta(days=20),
                eid_miss, ref + timedelta(days=50),
                eid_miss, ref + timedelta(days=80),
                eid_res, ref - timedelta(days=10),
            ),
        )
        # Gap between 2026-06-30 and 2026-08-01 (July missing = 31 days), and stale (ended 2026-09-30 -> 69d ago)
        conn.execute(
            """INSERT INTO personnel_social_security (record_id, entity_id, person_name, coverage_range, period_label, is_active)
               VALUES ('ss-1', %s, '张工', %s, '2026-01至2026-06', true),
                      ('ss-2', %s, '张工', %s, '2026-08至2026-09', true)""",
            (
                eid_gap, Range(date(2026, 1, 1), date(2026, 7, 1), "[)"),
                eid_gap, Range(date(2026, 8, 1), date(2026, 10, 1), "[)"),
            ),
        )
        rep = personnel_compliance_alerts(conn, window_days=90, ss_stale_days=60, today=ref)
    s = rep["summary"]
    assert s["total_personnel"] == 2  # resigned excluded!
    assert s["expired_certs"] == 1
    assert s["expiring_30"] == 1
    assert s["expiring_60"] == 1
    assert s["expiring_90"] == 1
    assert s["ss_gap_count"] == 1
    assert s["ss_stale_count"] == 1
    assert s["ss_missing_count"] == 1
    gap_item = next(x for x in rep["social_security_alerts"] if x["kind"] == "gap")
    assert gap_item["gap_from"] == "2026-07-01" and gap_item["gap_to"] == "2026-07-31" and gap_item["gap_days"] == 31

    http_alerts = member.get("/company/personnel/compliance-alerts?window_days=90")
    assert http_alerts.status_code == 200
    assert http_alerts.json()["summary"]["total_personnel"] == 2

    # 3) Assistant `rerun_search` action updates existing search_results card in place
    _source(
        admin,
        key="sub-edit-old",
        title="华北油气早期维保合同",
        name="旧首页.png",
        data=_png("yellow"),
        category="performance_contract",
        facts={"client_name": "中石化华北油气", "signed_year": 2021, "contract_amount_wan": 400},
    )
    store = ChatStore(library)
    th = store.create(member_user["user_id"], "删标签重查")["thread_id"]
    _, assistant_msg, _ = store.begin(member_user["user_id"], th, content="查2025年业绩")
    first = invoke_tool(library, member_user["user_id"], th, "archive_search", {
        "categories": ["performance_contract"], "year_from": 2025, "show_card": True,
    })
    assert first["total"] == 1
    store.finish(member_user["user_id"], th, assistant_msg["message_id"], "completed", content="已找到 1 套")
    detail_before = store.detail(member_user["user_id"], th)
    search_card = next(
        c for m in detail_before["messages"] for c in m["cards"] if c["kind"] == "search_results"
    )
    # Remove year_from chip via real HTTP endpoint -> rerun_search updates the same card_id in place
    rerun_resp = member.post(
        f"/company/assistant/chat/threads/{th}/actions",
        json={
            "action": "rerun_search",
            "card_id": search_card["card_id"],
            "payload": {"plan": {"categories": ["performance_contract"], "keywords": []}},
        },
    )
    assert rerun_resp.status_code == 200
    detail_after = rerun_resp.json()
    cards_after = [c for m in detail_after["messages"] for c in m["cards"] if c["kind"] == "search_results"]
    assert len(cards_after) == 1
    assert cards_after[0]["card_id"] == search_card["card_id"]
    assert cards_after[0]["payload"]["total"] == 2


def test_lazy_local_embedder_fallback_and_accurate_scope_counts(actors, monkeypatch):
    """Online DashScope hybrid search must NOT eagerly load local bge-small;
    rerank results must report true scope_total & relevant_total and trim low-conf filler.
    """
    from company_bid.platform import archive_assistant_runtime as rt_mod
    from company_bid.platform import archive_retrieval as ret_mod

    db, store_root, _, (admin_user, admin), (member_user, _member) = actors
    library = Library(db, store_root / "store")
    ret_mod.reset_hybrid_runtimes()

    # Seed 10 active performance contracts (1 exact craft match + 9 unrelated)
    _source(
        admin,
        key="lazy-hit",
        title="西气东输500kV固态去耦合器交流排流治理项目",
        name="首页.png",
        data=_png("blue"),
        category="performance_contract",
        facts={"client_name": "国家管网西气东输", "signed_year": 2025, "contract_amount_wan": 580},
    )
    for i in range(9):
        _source(
            admin,
            key=f"lazy-other-{i:02d}",
            title=f"常规储罐防腐涂装维护项目-{i:02d}",
            name="首页.png",
            data=_png("gray"),
            category="performance_contract",
            facts={"client_name": "测试业主", "signed_year": 2024, "contract_amount_wan": 100 + i},
        )

    fail_ds = {"flag": False}
    local_load_calls = {"count": 0}

    def _vec(t: str) -> list[float]:
        return _unit_vec(64, 5 if "固态去耦合器" in t or "排流" in t else 1).tolist()

    def transport(url, payload, headers, timeout):
        if fail_ds["flag"]:
            raise DashScopeError("DASHSCOPE_TIMEOUT", "simulated timeout", is_timeout=True)
        if "embeddings" in url:
            inputs = payload["input"]
            return {
                "data": [{"index": i, "embedding": _vec(x)} for i, x in enumerate(inputs)],
                "usage": {"total_tokens": len(inputs) * 10},
            }
        q = payload["input"]["query"]
        docs = payload["input"]["documents"]
        res = []
        for idx, d in enumerate(docs):
            if "定向钻" in q:
                sc = 0.12
            elif "固态去耦合器" in d:
                sc = 0.92
            else:
                sc = 0.10
            res.append({"index": idx, "relevance_score": sc})
        return {"output": {"results": res}, "usage": {"total_tokens": 50}}

    monkeypatch.setenv("COMPANY_BID_EMBEDDING_PROVIDER", "hybrid")
    monkeypatch.setattr(
        ret_mod,
        "_create_dashscope_client",
        lambda: DashScopeRetrievalClient(api_key="sk-lazy-test", dimensions=64, transport=transport),
    )

    try:
        # Warm DashScope vectors in DB first
        ds_client = ret_mod._create_dashscope_client()
        with db._transaction() as conn:
            ret_mod.sync_entity_multi_vectors(conn, embedder=ds_client, storage_dtype="f16")
        ret_mod.reset_hybrid_runtimes()

        def spy_local_backend():
            local_load_calls["count"] += 1
            return None

        from company_bid.platform import archive_assistant_export as exp_mod
        monkeypatch.setattr(ret_mod, "get_embedding_backend", spy_local_backend)
        monkeypatch.setattr(exp_mod, "get_embedding_backend", spy_local_backend)

        # 0) Full assistant tool `archive_search` in hybrid mode MUST NOT load local bge-small via _catalog!
        store = ChatStore(library)
        th = store.create(member_user["user_id"], "懒加载测速")["thread_id"]
        store.begin(member_user["user_id"], th, content="查固态去耦合器")
        tool_hit = invoke_tool(library, member_user["user_id"], th, "archive_search", {
            "categories": ["performance_contract"],
            "keywords": ["固态去耦合器", "交流排流"],
        })
        assert local_load_calls["count"] == 0
        assert tool_hit["retrieval_mode"] == "online_rerank"
        assert tool_hit["relevant_total"] == 1
        assert tool_hit["scope_total"] == 10

        # 0b) Harness light archive search in hybrid mode MUST ALSO skip eager local bge-small load!
        with db._transaction() as conn:
            cur_rev = int(conn.execute("SELECT COALESCE(max(from_rev), 0) AS r FROM archive_entities").fetchone()["r"])
        light_cb = ret_mod.build_harness_light_archive_search(
            "", store_root / "store", library=library
        )
        light_hit = light_cb(
            category="performance_contract",
            revision=cur_rev,
            query="固态去耦合器 交流排流",
            limit=5,
        )
        assert local_load_calls["count"] == 0
        assert light_hit["retrieval_mode"] == "online_rerank"
        assert light_hit["items"] and "固态去耦合器" in light_hit["items"][0]["title"]

        # 1) Online positive search: local_embedder MUST NOT be loaded!
        hit = ret_mod.search_entities_with_runtime(
            library,
            member_user["user_id"],
            query="500kV固态去耦合器交流排流",
            categories=["performance_contract"],
            provider_mode="hybrid",
        )
        assert local_load_calls["count"] == 0
        assert hit["retrieval_mode"] == "online_rerank"
        assert hit["low_confidence"] is False
        assert hit["scope_total"] == 10
        assert hit["relevant_total"] == 1
        assert hit["items"][0]["group_key"] == "lazy-hit"

        # Step summary displays 语义精排 and relevant vs candidate counts
        summary_hit = rt_mod._result_summary(
            "archive_search",
            {
                "plan": {"categories": ["performance_contract"], "keywords": ["固态去耦合器"]},
                "retrieval_mode": "online_rerank",
                "total": hit["total_matched"],
                "relevant_total": hit["relevant_total"],
                "scope_total": hit["scope_total"],
                "low_confidence": False,
                "items": hit["items"],
            },
        )
        assert "语义精排" in summary_hit and "高相关 1 套" in summary_hit

        # 2) Online out-of-domain negative search: low_confidence trims tail to <=5 & reports true scope_total=10
        neg = ret_mod.search_entities_with_runtime(
            library,
            member_user["user_id"],
            query="水平定向钻穿越施工",
            categories=["performance_contract"],
            provider_mode="hybrid",
        )
        assert local_load_calls["count"] == 0
        assert neg["low_confidence"] is True
        assert neg["relevant_total"] == 0
        assert neg["scope_total"] == 10
        assert len(neg["items"]) <= 5

        summary_neg = rt_mod._result_summary(
            "archive_search",
            {
                "plan": {"categories": ["performance_contract"], "keywords": ["定向钻"]},
                "retrieval_mode": "online_rerank",
                "total": neg["total_matched"],
                "relevant_total": 0,
                "scope_total": 10,
                "low_confidence": True,
                "items": neg["items"],
            },
        )
        assert "暂无高相关命中" in summary_neg and "扫描 10 套在用档案" in summary_neg and "语义精排" in summary_neg

        # 3) Simulated DashScope timeout: lazy fallback MUST now invoke get_embedding_backend()!
        fail_ds["flag"] = True
        deg = ret_mod.search_entities_with_runtime(
            library,
            member_user["user_id"],
            query="固态去耦合器",
            categories=["performance_contract"],
            provider_mode="hybrid",
        )
        assert local_load_calls["count"] == 1
        assert deg["retrieval_mode"] == "degraded_local"
        assert deg["degraded_reason"] == "DASHSCOPE_TIMEOUT"
    finally:
        ret_mod.reset_hybrid_runtimes()


def test_harness_run_sdk_overlay_yaml_parses_cleanly_with_colon_spaces(tmp_path):
    """Regression guard: `!!js` env expression in run_sdk.profile_setup must use a YAML block scalar
    so JSON colons (`"PYTHONPATH": ...`) never trigger YAMLException in dsh-app-boot.
    """
    import importlib.util
    from types import SimpleNamespace
    import yaml

    spec = importlib.util.spec_from_file_location(
        "dsh_run_sdk_under_test",
        Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness" / "runner" / "run_sdk.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    args = SimpleNamespace(
        mcp_namespace="bid",
        mcp_command=r"F:\company-bid\.local\m2-venv\Scripts\python.exe",
        mcp_arg=["-B", r"F:\company-bid\experiments\deepseek_harness\server.py", "--mode", "semi-finished"],
        platform_budget="meter.json",
        enable_mcp_ocr=False,
        enable_claim_review=False,
        key_file=None,
    )
    raw = mod.profile_setup(args, tmp_path).decode("utf-8")

    class _PatchLoader(yaml.SafeLoader):
        pass

    _PatchLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: {"__jsExpr": loader.construct_scalar(node)})
    parsed = yaml.load(raw, Loader=_PatchLoader)
    assert isinstance(parsed, list)
    insert = next(row["insert"][0] for row in parsed if isinstance(row, dict) and "insert" in row)
    expr = insert["config"]["env"]["__jsExpr"]
    assert "PYTHONPATH" in expr and "COMPANY_BID_EMBEDDING_PROVIDER" in expr
    assert "sk-" not in raw


def test_archive_retrieval_cert_keywords_family_or_and_and():
    from company_bid.platform import archive_retrieval as ret_mod

    assert ret_mod._cert_keywords_match("AMPP CP2 阴极保护技术员", ["CP2", "CP3", "CP4"])
    assert ret_mod._cert_keywords_match("AMPP CP4 阴极保护专家证", ["CP2", "CP3", "CP4"])
    assert not ret_mod._cert_keywords_match("特种设备无损检测UT-II", ["CP2", "CP3", "CP4"])
    assert ret_mod._cert_keywords_match("高级工程师 AMPP CP3 安全生产考核合格证", ["CP2", "CP3", "安全"])
    assert not ret_mod._cert_keywords_match("高级工程师 AMPP CP3", ["CP2", "CP3", "安全"])
    assert ret_mod._cert_keywords_match("山东省高级职称证书 二级建造师", ["中级", "高级", "建造师"])
    assert not ret_mod._cert_keywords_match("山东省高级职称证书", ["中级", "高级", "建造师"])


