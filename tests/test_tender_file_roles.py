"""Unit tests for semantic content-based tender file role classification & bundle alignment."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from company_bid.platform import tender_file_roles as tfr
from company_bid.platform.tender_unpack import load_matching_unpack_blueprint


def _mock_llm_response(file_roles: list[dict]) -> bytes:
    payload = {
        "choices": [{
            "message": {
                "content": json.dumps({"file_roles": file_roles}, ensure_ascii=False),
            }
        }]
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_semantic_classification_realigns_out_of_order_uploads_and_caches(tmp_path: Path):
    # Intentionally opaque filenames (a.pdf/b.pdf/c.pdf/d.pdf) — zero filename regexes!
    files = [
        {"source_id": "s1", "sha256": "1" * 64, "filename": "a.pdf", "format": "pdf", "is_embedded": False,
         "readable_units": 19, "head_excerpt": "防腐蚀开挖验证项目技术方案 V3"},
        {"source_id": "s2", "sha256": "2" * 64, "filename": "b.pdf", "format": "pdf", "is_embedded": False,
         "readable_units": 5, "head_excerpt": "工程量清单及最高限价汇总表"},
        {"source_id": "s3", "sha256": "3" * 64, "filename": "c.pdf", "format": "pdf", "is_embedded": False,
         "readable_units": 98, "head_excerpt": "询比采购文件 第一章 采购公告 第二章 评审办法"},
        {"source_id": "s4", "sha256": "4" * 64, "filename": "d.pdf", "format": "pdf", "is_embedded": False,
         "readable_units": 12, "head_excerpt": "某无关建筑工程项目投标文件"},
    ]
    calls = []

    def fake_http(endpoint, body, secret, timeout):
        calls.append((endpoint, body, timeout))
        return _mock_llm_response([
            {"source_id": "s1", "filename": "a.pdf", "role": "tender_supplement", "reason": "本项目技术方案附件"},
            {"source_id": "s2", "filename": "b.pdf", "role": "tender_boq", "reason": "本项目工程量清单"},
            {"source_id": "s3", "filename": "c.pdf", "role": "tender_main", "reason": "正式采购主文件"},
            {"source_id": "s4", "filename": "d.pdf", "role": "suspected_unrelated", "reason": "项目名称与主文件完全不符"},
        ])

    cache_dir = tmp_path / "cache"
    res1 = tfr.classify_tender_bundle_roles(files, backend="deepseek", cache_dir=cache_dir, http_caller=fake_http)
    assert res1["classification_source"] == "llm"
    assert res1["main_source_id"] == "s3"
    assert res1["excluded_source_ids"] == ["s4"]
    assert len(calls) == 1

    # Second call with different source_ids but identical SHA-256s hits disk cache (0 LLM calls).
    files_renamed = [{**f, "source_id": "new_" + f["source_id"]} for f in files]
    res2 = tfr.classify_tender_bundle_roles(files_renamed, backend="deepseek", cache_dir=cache_dir, http_caller=fake_http)
    assert res2["classification_source"] == "llm_cached"
    assert res2["main_source_id"] == "new_s3"
    assert res2["excluded_source_ids"] == ["new_s4"]
    assert len(calls) == 1


def test_reconcile_safety_guards_xlsx_main_all_excluded_and_parent_child(tmp_path: Path):
    # 1. XLSX marked as tender_main is demoted to tender_boq and active PDF promoted to tender_main.
    files = [
        {"source_id": "p1", "sha256": "a" * 64, "filename": "1.pdf", "format": "pdf", "is_embedded": False, "readable_units": 30, "head_excerpt": "采购正文"},
        {"source_id": "x1", "sha256": "b" * 64, "filename": "2.xlsx", "format": "xlsx", "is_embedded": False, "readable_units": 3, "head_excerpt": "报价清单"},
    ]
    res = tfr.classify_tender_bundle_roles(
        files,
        backend="deepseek",
        http_caller=lambda *_a: _mock_llm_response([
            {"source_id": "p1", "filename": "1.pdf", "role": "tender_supplement", "reason": "正文"},
            {"source_id": "x1", "filename": "2.xlsx", "role": "tender_main", "reason": "误标主件"},
        ]),
    )
    assert res["main_source_id"] == "p1"
    roles = {r["source_id"]: r["role"] for r in res["file_roles"]}
    assert roles["x1"] == "tender_boq" and roles["p1"] == "tender_main"

    # 2. If LLM excludes every PDF/DOCX, guard falls back safely to keeping all files active.
    res_all_excl = tfr.classify_tender_bundle_roles(
        files,
        backend="deepseek",
        http_caller=lambda *_a: _mock_llm_response([
            {"source_id": "p1", "filename": "1.pdf", "role": "suspected_unrelated", "reason": "误判"},
            {"source_id": "x1", "filename": "2.xlsx", "role": "non_tender_internal", "reason": "误判"},
        ]),
    )
    assert res_all_excl["classification_source"] == "fallback_all_excluded_guard"
    assert res_all_excl["main_source_id"] == "p1"
    assert res_all_excl["excluded_source_ids"] == []

    # 3. Excluding a parent PDF cascades to its embedded child DOCX (unless child is tender_main).
    parent_child = [
        {"source_id": "p1", "sha256": "a" * 64, "filename": "main.pdf", "format": "pdf", "is_embedded": False, "readable_units": 40, "head_excerpt": "主文件"},
        {"source_id": "p2", "sha256": "b" * 64, "filename": "other.pdf", "format": "pdf", "is_embedded": False, "readable_units": 10, "head_excerpt": "无关项目"},
        {"source_id": "c2", "sha256": "c" * 64, "filename": "child.docx", "format": "docx", "is_embedded": True, "parent_id": "p2", "readable_units": 5, "head_excerpt": "内嵌表"},
    ]
    res_cascade = tfr.classify_tender_bundle_roles(
        parent_child,
        backend="deepseek",
        http_caller=lambda *_a: _mock_llm_response([
            {"source_id": "p1", "filename": "main.pdf", "role": "tender_main", "reason": "主招标文件"},
            {"source_id": "p2", "filename": "other.pdf", "role": "suspected_unrelated", "reason": "另一项目"},
            {"source_id": "c2", "filename": "child.docx", "role": "tender_supplement", "reason": "内嵌附件"},
        ]),
    )
    assert set(res_cascade["excluded_source_ids"]) == {"p2", "c2"}


def test_error_and_offline_fall_back_gracefully():
    files = [
        {"source_id": "p1", "sha256": "a" * 64, "filename": "small.pdf", "format": "pdf", "is_embedded": False, "readable_units": 5, "head_excerpt": "清单"},
        {"source_id": "p2", "sha256": "b" * 64, "filename": "big.pdf", "format": "pdf", "is_embedded": False, "readable_units": 80, "head_excerpt": "招标正文"},
    ]
    offline = tfr.classify_tender_bundle_roles(files, backend="offline")
    assert offline["classification_source"] == "structural_fallback"
    assert offline["main_source_id"] == "p2"

    def broken(*_a):
        raise TimeoutError("simulated timeout")

    errored = tfr.classify_tender_bundle_roles(files, backend="deepseek", http_caller=broken)
    assert errored["classification_source"] == "fallback_after_error"
    assert errored["main_source_id"] == "p2"
    assert errored["excluded_source_ids"] == []


def test_load_matching_unpack_blueprint_accepts_bundle_sha_list():
    target_sha = "d" * 64
    fake_row = {
        "unpack_id": "u-multi-1",
        "owner_user_id": "u1",
        "tender_files_json": [{"filename": "real-main.pdf", "sha256": target_sha}],
        "result_json": {"project_name": "测试项目", "hard_gates": [{"title": "营业执照"}]},
    }

    class _FakeCursor:
        def fetchall(self):
            return [fake_row]

    class _FakeConn:
        def execute(self, *_a, **_k):
            return _FakeCursor()

    fake_db = SimpleNamespace(_actor=lambda _c, uid: {"user_id": uid, "role": "member"})
    bp = load_matching_unpack_blueprint(fake_db, "u1", ["0" * 64, target_sha], connection=_FakeConn())
    assert bp is not None and bp["source_unpack_id"] == "u-multi-1"


def test_knowledge_tender_map_exposes_file_roles_and_excluded_and_bundle_decisions(tmp_path: Path, monkeypatch):
    from experiments.deepseek_harness import freeze_blind, knowledge
    from reportlab.pdfgen.canvas import Canvas

    pdf1 = tmp_path / "main.pdf"
    c = Canvas(str(pdf1), pagesize=(200, 200))
    c.drawString(20, 170, "Main tender")
    c.showPage()
    c.save()
    sha1 = hashlib.sha256(pdf1.read_bytes()).hexdigest()
    other_sha = "f" * 64

    roles_file = tmp_path / "roles.json"
    roles_payload = {
        "schema_version": "tender-file-roles.v1",
        "classification_source": "llm",
        "main_source_id": "T1",
        "file_roles": [
            {"source_id": "T1", "filename": "main.pdf", "role": "tender_main", "reason": "主招标文件"},
            {"source_id": "T_BAD", "filename": "wrong.pdf", "role": "suspected_unrelated", "reason": "项目不符"},
        ],
        "excluded_source_ids": ["T_BAD"],
    }
    roles_raw = json.dumps(roles_payload, ensure_ascii=False).encode("utf-8")
    roles_file.write_bytes(roles_raw)

    # Project decision bound to `other_sha` (an originally-uploaded file later excluded or non-main)
    dec_raw = json.dumps({"tender_sha256": other_sha, "decisions": [{"id": "d1", "statement": "确认分包A"}]}).encode("utf-8")
    dec_orig = tmp_path / "dec-orig.json"
    dec_orig.write_bytes(dec_raw)
    src_id, dec_list = freeze_blind.project_decisions(dec_raw, {sha1, other_sha})
    dec_parsed = tmp_path / "dec-parsed.json"
    dec_parsed.write_bytes(json.dumps(dec_list, ensure_ascii=False).encode("utf-8"))

    facts_file = tmp_path / "facts.json"
    facts_file.write_text("[]", encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "pdf": {"source_id": "T1", "title": "main.pdf", "path": str(pdf1), "sha256": sha1, "role": "tender"},
        "docx": [],
        "groups": [],
        "evidence": [],
        "facts": {"path": str(facts_file), "sha256": hashlib.sha256(facts_file.read_bytes()).hexdigest()},
        "tender_file_roles": {"path": str(roles_file), "sha256": hashlib.sha256(roles_raw).hexdigest()},
        "excluded_tender_files": [
            {"source_id": "T_BAD", "filename": "wrong.pdf", "sha256": other_sha,
             "role": "suspected_unrelated", "reason": "项目不符"},
        ],
        "authorization_source": {"source_id": src_id, "path": str(dec_orig), "sha256": hashlib.sha256(dec_raw).hexdigest()},
        "authorizations": {"path": str(dec_parsed), "sha256": hashlib.sha256(dec_parsed.read_bytes()).hexdigest()},
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(mpath))
    knowledge._loaded.cache_clear()

    tmap = json.loads(knowledge.call("bid_tender_map", {})[0]["text"])
    assert len(tmap["file_roles"]) == 2
    assert tmap["excluded_tender_files"][0]["filename"] == "wrong.pdf"
    assert "自动隔离" in tmap["excluded_tender_files_notice"]
    facts = json.loads(knowledge.call("bid_company_facts", {})[0]["text"])
    assert facts["items"][0]["statement"] == "确认分包A"


from decimal import Decimal

from company_bid import provider
from company_bid.runtime import ProviderBudgetError, usage_cost_estimate


class _FakeSpan:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_span_context(self):
        return SimpleNamespace(trace_id=0x1234, span_id=0x5678)

    def set_attributes(self, attributes):
        self.attributes = attributes

    def set_status(self, status):
        self.status = status


class _FakePlatformContext:
    def __init__(self, tmp_path: Path, *, fail_capture_prefix=None, reserve_error=None):
        self.execution_config = {"platform_budget": {
            "max_model_calls": 5, "max_ocr_pages": 5,
            "max_estimated_usd": "2.50", "max_execution_seconds": 3600,
        }}
        self.run_id = "run-1"
        self.node_key = "SEMI_FINISHED"
        self.attempt_id = "attempt-1"
        self.state = {}
        self.reserve_calls = []
        self.settle_calls = []
        self.captures = []
        self.events = []
        self.order = []
        self.fail_capture_prefix = fail_capture_prefix
        self.reserve_error = reserve_error
        self.executor = SimpleNamespace(store=SimpleNamespace(
            root=tmp_path, quota=None, read_state=lambda _run_id: self.state))

    def reserve_call(self, call_id, call_attempt, estimated_upper_usd, max_run_usd, max_run_calls, **kwargs):
        self.order.append("reserve")
        record = {"call_id": call_id, "call_attempt": call_attempt,
                  "estimated_upper_usd": estimated_upper_usd, "max_run_usd": max_run_usd,
                  "max_run_calls": max_run_calls, **kwargs}
        self.reserve_calls.append(record)
        if self.reserve_error is not None:
            raise self.reserve_error

    def settle_call_usage(self, call_id, call_attempt, input_tokens, output_tokens, total_tokens,
                          *, response_sha256, unit_id=None):
        self.order.append("settle")
        reserve = next(r for r in self.reserve_calls if r["call_id"] == call_id)
        cost = usage_cost_estimate(input_tokens, output_tokens,
                                   reserve["input_usd_per_million"], reserve["output_usd_per_million"])
        self.settle_calls.append({"call_id": call_id, "call_attempt": call_attempt,
                                  "input_tokens": input_tokens, "output_tokens": output_tokens,
                                  "total_tokens": total_tokens, "response_sha256": response_sha256,
                                  "cost": cost})
        return {"known_usage_cost_estimate_usd": str(cost),
                "exceeds_reserved_upper": cost > Decimal(str(reserve["estimated_upper_usd"]))}

    def capture(self, name, payload, *, partial=False):
        self.captures.append((name, payload, partial))
        if self.fail_capture_prefix and name.startswith(self.fail_capture_prefix):
            return {"status": "write_failed"}
        return {"status": "partial" if partial else "captured"}

    def call_span(self, metadata):
        return _FakeSpan()

    def call_event(self, event, metadata=None):
        self.events.append((event, metadata))


def _multi_files() -> list[dict]:
    return [
        {"source_id": "s1", "sha256": "1" * 64, "filename": "a.pdf", "format": "pdf",
         "is_embedded": False, "readable_units": 19, "head_excerpt": "防腐蚀开挖验证项目技术方案"},
        {"source_id": "s2", "sha256": "2" * 64, "filename": "b.pdf", "format": "pdf",
         "is_embedded": False, "readable_units": 98, "head_excerpt": "询比采购文件 第一章 采购公告"},
        {"source_id": "s3", "sha256": "3" * 64, "filename": "c.pdf", "format": "pdf",
         "is_embedded": False, "readable_units": 5, "head_excerpt": "工程量清单及最高限价汇总表"},
        {"source_id": "s4", "sha256": "4" * 64, "filename": "d.pdf", "format": "pdf",
         "is_embedded": False, "readable_units": 12, "head_excerpt": "某无关建筑工程项目投标文件"},
    ]


def _platform_llm_response(*, prompt_tokens=100, completion_tokens=50) -> bytes:
    payload = {
        "id": "req-1",
        "choices": [{"message": {"content": json.dumps({"file_roles": [
            {"source_id": "s1", "filename": "a.pdf", "role": "tender_supplement", "reason": "技术方案附件"},
            {"source_id": "s2", "filename": "b.pdf", "role": "tender_main", "reason": "正式采购主文件"},
            {"source_id": "s3", "filename": "c.pdf", "role": "tender_boq", "reason": "工程量清单"},
            {"source_id": "s4", "filename": "d.pdf", "role": "suspected_unrelated", "reason": "项目不符"},
        ]}, ensure_ascii=False)}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_platform_billing_success_captures_redacts_settles_and_caches(tmp_path: Path, monkeypatch):
    files = _multi_files()
    ctx = _FakePlatformContext(tmp_path)
    secret = "platform-secret-value"
    http_calls = []

    def fake_http(endpoint, payload, used_secret, timeout):
        ctx.order.append("http")
        http_calls.append((endpoint, payload, used_secret, timeout))
        return _platform_llm_response()

    monkeypatch.setattr(provider, "http_request", fake_http)
    usage = {}
    result = tfr.classify_tender_bundle_roles(
        files, backend="deepseek", credential=lambda: secret, cache_dir=tmp_path / "cache",
        billing_ctx=ctx, guard=lambda: None, usage_out=usage,
    )
    assert result["classification_source"] == "llm"
    assert result["main_source_id"] == "s2"
    assert result["excluded_source_ids"] == ["s4"]
    assert len(http_calls) == 1
    endpoint, request_body, used_secret, timeout = http_calls[0]
    assert endpoint == provider.DEEPSEEK_DIRECT_ENDPOINT
    assert used_secret == secret
    assert timeout == 30
    assert len(ctx.reserve_calls) == 1
    reserve = ctx.reserve_calls[0]
    assert reserve["call_attempt"] == 1
    assert reserve["estimated_upper_usd"] > 0
    assert reserve["input_usd_per_million"] == 0.30
    assert reserve["output_usd_per_million"] == 1.20
    assert reserve["input_hash"] == provider.digest(request_body)
    assert ctx.order.index("reserve") < ctx.order.index("http") < ctx.order.index("settle")
    assert len(ctx.settle_calls) == 1
    settlement = ctx.settle_calls[0]
    assert (settlement["input_tokens"], settlement["output_tokens"], settlement["total_tokens"]) == (100, 50, 150)
    assert len(settlement["response_sha256"]) == 64
    expected_cost = usage_cost_estimate(100, 50, 0.30, 1.20)
    assert usage["provider_calls"] == 1
    assert usage["known_usage_calls"] == 1
    assert usage["unknown_usage_calls"] == 0
    assert Decimal(usage["estimated_cost_usd"]) == expected_cost
    assert Decimal(usage["known_usage_cost_estimate_usd"]) == expected_cost
    assert Decimal(usage["unknown_reserved_usd"]) == 0
    assert Decimal(usage["reserved_upper_usd"]) > expected_cost
    assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (100, 50, 150)
    captured_blob = json.dumps([payload for _, payload, _ in ctx.captures], ensure_ascii=False, default=str)
    assert secret not in captured_blob
    assert any(name.startswith("request-") for name, _, _ in ctx.captures)
    assert any(name.startswith("response-") for name, _, _ in ctx.captures)
    event_names = [name for name, _ in ctx.events]
    assert "call.started" in event_names and "call.completed" in event_names
    # The reservation carries frozen input/output rates, so ocr_run_reserve must ignore it.
    from company_bid.platform.tender_ocr import ocr_run_reserve

    ctx.state["call_budget"] = {
        "max_run_usd": "2.50", "max_run_calls": 5,
        "reserved_upper_usd": str(reserve["estimated_upper_usd"]),
        "reservation_count": 1,
        "reservations": [{
            "call_id": reserve["call_id"], "call_attempt": 1,
            "estimated_upper_usd": str(reserve["estimated_upper_usd"]),
            "node_key": "SEMI_FINISHED", "node_attempt_id": "attempt-1",
            "input_usd_per_million": str(reserve["input_usd_per_million"]),
            "output_usd_per_million": str(reserve["output_usd_per_million"]),
            "settlement_status": "reserved_unknown_actual_cost",
        }],
    }
    assert ocr_run_reserve(ctx) == Decimal(0)
    # Cache hit makes zero provider/billing/capture calls.
    ctx2 = _FakePlatformContext(tmp_path)
    usage2 = {}
    cached = tfr.classify_tender_bundle_roles(
        files, backend="deepseek", credential=lambda: secret, cache_dir=tmp_path / "cache",
        billing_ctx=ctx2, guard=lambda: None, usage_out=usage2,
    )
    assert cached["classification_source"] == "llm_cached"
    assert len(http_calls) == 1
    assert ctx2.reserve_calls == [] and ctx2.captures == [] and ctx2.events == []
    assert usage2["provider_calls"] == 0


def test_platform_billing_failure_keeps_reservation_and_never_retries(tmp_path: Path, monkeypatch):
    ctx = _FakePlatformContext(tmp_path)
    secret = "platform-secret-value"
    attempts = []

    def broken(*_a):
        attempts.append(1)
        raise TimeoutError("simulated timeout")

    monkeypatch.setattr(provider, "http_request", broken)
    usage = {}
    result = tfr.classify_tender_bundle_roles(
        _multi_files(), backend="deepseek", credential=lambda: secret,
        billing_ctx=ctx, guard=lambda: None, usage_out=usage,
    )
    assert result["classification_source"] == "fallback_after_error"
    assert len(attempts) == 1
    assert len(ctx.reserve_calls) == 1
    assert ctx.settle_calls == []
    assert usage["provider_calls"] == 1
    assert usage["known_usage_calls"] == 0
    assert usage["unknown_usage_calls"] == 1
    assert Decimal(usage["unknown_reserved_usd"]) > 0
    assert Decimal(usage["estimated_cost_usd"]) == Decimal(usage["unknown_reserved_usd"])
    captured_blob = json.dumps([payload for _, payload, _ in ctx.captures], ensure_ascii=False, default=str)
    assert secret not in captured_blob
    assert any(name.startswith("failure-") for name, _, _ in ctx.captures)
    assert any(name == "call.failed" for name, _ in ctx.events)


def test_platform_billing_platform_failures_propagate_and_unregistered_http_blocked(tmp_path: Path, monkeypatch):
    files = _multi_files()
    http_calls = []
    monkeypatch.setattr(provider, "http_request", lambda *_a: http_calls.append(1))

    ctx = _FakePlatformContext(tmp_path, fail_capture_prefix="request-")
    try:
        tfr.classify_tender_bundle_roles(files, backend="deepseek", credential=lambda: "secret", billing_ctx=ctx)
        raise AssertionError("diagnostics failure must raise")
    except provider.ProviderFailure as exc:
        assert exc.code == "DIAGNOSTICS_CAPTURE_FAILED"
    assert http_calls == [] and ctx.reserve_calls == []

    budget_ctx = _FakePlatformContext(tmp_path, reserve_error=ProviderBudgetError("budget"))
    try:
        tfr.classify_tender_bundle_roles(files, backend="deepseek", credential=lambda: "secret", billing_ctx=budget_ctx)
        raise AssertionError("budget failure must raise")
    except ProviderBudgetError:
        pass
    assert http_calls == []

    lease_ctx = _FakePlatformContext(tmp_path)

    def lease_fail():
        raise provider.ProviderFailure("LEASE_LOST")

    try:
        tfr.classify_tender_bundle_roles(files, backend="deepseek", credential=lambda: "secret",
                                         billing_ctx=lease_ctx, guard=lease_fail)
        raise AssertionError("lease failure must raise")
    except provider.ProviderFailure as exc:
        assert exc.code == "LEASE_LOST"
    assert http_calls == [] and lease_ctx.reserve_calls == []

    try:
        tfr.classify_tender_bundle_roles(files, backend="deepseek", credential=lambda: "secret",
                                         billing_ctx=SimpleNamespace())
        raise AssertionError("missing billing facilities must raise")
    except provider.ProviderFailure as exc:
        assert exc.code == "SEMI_FINISHED_TENDER_FILE_ROLES_BILLING_REQUIRED"
    assert http_calls == []

    fallback = tfr.classify_tender_bundle_roles(files, backend="deepseek", credential=lambda: "secret")
    assert fallback["classification_source"] == "fallback_no_billing"
    assert http_calls == []


def test_single_file_and_offline_make_zero_billing_calls(tmp_path: Path):
    ctx = _FakePlatformContext(tmp_path)
    single = tfr.classify_tender_bundle_roles(
        _multi_files()[:1], backend="deepseek", credential=lambda: "secret", billing_ctx=ctx,
    )
    assert single["classification_source"] == "single_file"
    offline = tfr.classify_tender_bundle_roles(
        _multi_files(), backend="offline", credential=lambda: "secret", billing_ctx=ctx,
    )
    assert offline["classification_source"] == "structural_fallback"
    assert ctx.reserve_calls == [] and ctx.captures == [] and ctx.events == []
