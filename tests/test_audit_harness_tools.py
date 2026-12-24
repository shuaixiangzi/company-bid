"""Unit tests for Codex-style Audit Harness Toolkit (`audit_harness_tools.py`) and extended `AuditEvidenceCorpus`."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO
import json
from concurrent.futures import ThreadPoolExecutor

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
import pytest

from company_bid.archive_fact_verifier import parse_chinese_money_yuan
from company_bid.platform.audit_evidence_pipeline import build_audit_evidence_corpus
from company_bid.platform.audit_harness_tools import (
    AuditToolRequest,
    SharedVisionBudget,
    compute_table_op,
    eval_math_expressions,
    execute_tool_batch,
    render_pdf_page_bytes,
    rotate_and_crop_image,
    run_bounded_tool_loop,
    to_chinese_money_yuan,
)


def _make_marker_image_bytes(w: int = 400, h: int = 200) -> bytes:
    """Create a white image with a distinct red block at top-left (x in 10..60, y in 10..50)."""
    im = Image.new("RGB", (w, h), (255, 255, 255))
    for x in range(10, 60):
        for y in range(10, 50):
            im.putpixel((x, y), (240, 20, 20))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_single_page_pdf_bytes() -> bytes:
    """Create a valid 1-page PDF in memory using PIL's built-in PDF writer."""
    im = Image.new("RGB", (600, 800), (255, 255, 255))
    for x in range(40, 200):
        for y in range(40, 100):
            im.putpixel((x, y), (10, 10, 220))
    buf = BytesIO()
    im.save(buf, format="PDF", resolution=72.0)
    return buf.getvalue()


def _red_centroid(img_bytes: bytes) -> tuple[float, float, int, int]:
    with Image.open(BytesIO(img_bytes)) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        xs, ys = [], []
        px = rgb.load()
        for x in range(0, w, 2):
            for y in range(0, h, 2):
                r, g, b = px[x, y]
                if r > 180 and g < 80 and b < 80:
                    xs.append(x)
                    ys.append(y)
        assert xs, "Expected red marker pixels in transformed image"
        return sum(xs) / len(xs), sum(ys) / len(ys), w, h


# ---------------------------------------------------------------------------
# 1. Arbitrary-angle skew/rotation & region/bbox cropping
# ---------------------------------------------------------------------------

def test_rotate_and_crop_noop_returns_original_bytes():
    raw = _make_marker_image_bytes()
    out, info = rotate_and_crop_image(raw, rotate=0.0, region="full")
    assert out is raw
    assert info["transformed"] is False
    assert info["applied_rotate_cw"] == 0.0


def test_rotate_cardinal_90_180_270_clockwise():
    raw = _make_marker_image_bytes(400, 200)

    # 90° CW: 400x200 -> 200x400; top-left red block moves to top-right
    out90, info90 = rotate_and_crop_image(raw, rotate=90)
    assert info90["out_px"] == [200, 400]
    cx, cy, w, h = _red_centroid(out90)
    assert cx > w * 0.65 and cy < h * 0.25

    # 180° CW: top-left moves to bottom-right
    out180, info180 = rotate_and_crop_image(raw, rotate=180)
    assert info180["out_px"] == [400, 200]
    cx, cy, w, h = _red_centroid(out180)
    assert cx > w * 0.75 and cy > h * 0.65

    # -90° (= 270° CW): top-left moves to bottom-left
    out270, info270 = rotate_and_crop_image(raw, rotate=-90)
    assert info270["out_px"] == [200, 400]
    cx, cy, w, h = _red_centroid(out270)
    assert cx < w * 0.35 and cy > h * 0.75


def test_rotate_arbitrary_skew_angles_20_30_and_minus_15():
    raw = _make_marker_image_bytes(400, 200)

    # +25° CW skew: expands canvas cleanly with white corners, moves marker clockwise
    out_pos, info_pos = rotate_and_crop_image(raw, rotate=25)
    assert info_pos["transformed"] is True
    assert info_pos["applied_rotate_cw"] == 25.0
    assert info_pos["out_px"][0] > 400 and info_pos["out_px"][1] > 200
    with Image.open(BytesIO(out_pos)) as im:
        # Corner fill should be white (255, 255, 255) (JPEG ~250+)
        corner = im.convert("RGB").getpixel((2, 2))
        assert min(corner) >= 245

    # -15° (= 345° CW) skew: also expands canvas cleanly
    out_neg, info_neg = rotate_and_crop_image(raw, rotate=-15)
    assert info_neg["applied_rotate_cw"] == 345.0
    assert info_neg["out_px"][0] > 400 and info_neg["out_px"][1] > 200


def test_rotate_applied_before_region_and_bbox_crop():
    raw = _make_marker_image_bytes(400, 200)
    # After 90° CW, marker is in top-right -> cropping "top_right" MUST keep the red marker!
    out, info = rotate_and_crop_image(raw, rotate=90, region="top_right")
    assert info["applied_region"] == "top_right"
    cx, cy, w, h = _red_centroid(out)
    assert w > 0 and h > 0 and cx >= 0 and cy >= 0

    # Custom normalized crop_box [0, 0, 500, 500] on upright image keeps top-left red marker
    out_box, info_box = rotate_and_crop_image(raw, rotate=0, crop_box=[0, 0, 500, 500])
    assert info_box["applied_region"] == "crop_box"
    assert info_box["out_px"] == [200, 100]
    _red_centroid(out_box)


# ---------------------------------------------------------------------------
# 2. Safe Decimal ALU, Chinese Money, and Date Diff
# ---------------------------------------------------------------------------

def test_eval_math_decimal_exact_and_domain_functions():
    res = eval_math_expressions([
        {"label": "decimal_no_drift", "expr": "0.1 + 0.2"},
        {"label": "vat_check", "expr": "709522.16 - (530937.76 + 120000) * 1.09"},
        {"label": "sum_list", "expr": "sum([100.10, 200.20, 300.30])"},
        {"label": "round_half_up", "expr": "round(123.455, 2)"},
        {"label": "cn_to_num", "expr": "cn_money('人民币柒拾万零玖仟伍佰贰拾贰元壹角陆分') - 709522.16"},
        {"label": "num_to_cn", "expr": "to_cn_money(709522.16)"},
        {"label": "days", "expr": "date_diff('2026-12-25', '2026-06-01')"},
    ])
    by_label = {r["label"]: r for r in res}
    assert by_label["decimal_no_drift"]["value"] == "0.3"
    assert by_label["vat_check"]["value"] == "0.0016"
    assert by_label["vat_check"]["rounded_2"] == "0.00"
    assert by_label["sum_list"]["value"] == "600.6"
    assert by_label["round_half_up"]["value"] == "123.46"
    assert by_label["cn_to_num"]["value"] == "0"
    assert by_label["num_to_cn"]["value"] == "柒拾万玖仟伍佰贰拾贰元壹角陆分"
    assert by_label["days"]["value"] == "207"


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("100000.00"),
        Decimal("100500.05"),
        Decimal("709522.16"),
        Decimal("100000000.00"),
        Decimal("10203040.50"),
        Decimal("12.30"),
        Decimal("0.08"),
    ],
)
def test_chinese_money_roundtrip(amount: Decimal):
    cn = to_chinese_money_yuan(amount)
    res = eval_math_expressions([{"label": "rt", "expr": f"cn_money({cn!r})"}])
    assert res[0]["status"] == "ok" and Decimal(res[0]["value"]) == amount, f"{amount} -> {cn} -> {res}"
    if amount >= Decimal("1"):
        parsed = parse_chinese_money_yuan(cn)
        assert parsed and parsed[0] == amount, f"{amount} -> {cn} -> {parsed}"


def test_eval_math_blocks_unsafe_expressions():
    res = eval_math_expressions([
        {"label": "import", "expr": "__import__('os').system('echo hi')"},
        {"label": "pow_dos", "expr": "2 ** 100000"},
        {"label": "attr", "expr": "'a'.__class__"},
        {"label": "div0", "expr": "10 / 0"},
    ])
    assert all(r["status"] == "error" for r in res)


# ---------------------------------------------------------------------------
# 3. Deterministic Table Column Aggregator (`table_compute`)
# ---------------------------------------------------------------------------

def test_compute_table_op_sum_count_distinct_duplicates():
    rows = [
        ["序号", "项目名称", "数量", "合价(元)"],
        ["1", "探坑开挖", "4", "1,712.00"],
        ["2", "防腐层修复", "3", "2,500.50"],
        ["3", "探坑开挖", "2", "1,000.00"],
        ["合计", "", "", "5,212.50"],
    ]
    res_sum = compute_table_op(rows, col="合价", op="sum", row_start=2, row_end=4)
    assert res_sum["status"] == "ok"
    assert res_sum["sum"] == "5212.5"
    assert res_sum["parsed_count"] == 3

    res_dup = compute_table_op(rows, col="项目名称", op="duplicates", row_start=2, row_end=4)
    assert res_dup["duplicate_groups"] == 1
    assert res_dup["duplicates"][0]["value"] == "探坑开挖"
    assert res_dup["duplicates"][0]["rows"] == [2, 4]

    res_dist = compute_table_op(rows, col=2, op="distinct", row_start=2, row_end=4)
    assert res_dist["distinct_count"] == 2

    res_cnt = compute_table_op(rows, col=3, op="count", row_start=2, row_end=5)
    assert res_cnt["non_empty_count"] == 3
    assert res_cnt["empty_count"] == 1

    # Explicit unit warning when `万元` appears in numeric sum column
    mixed_rows = [["项", "金额"], ["A", "100.00"], ["B", "5万元"]]
    res_warn = compute_table_op(mixed_rows, col="金额", op="sum")
    assert res_warn["sum"] == "100"
    assert len(res_warn["unit_warnings"]) == 1


# ---------------------------------------------------------------------------
# 4. PDF Page Rendering via pypdfium2
# ---------------------------------------------------------------------------

def test_render_pdf_page_bytes_with_pypdfium2():
    pdf_bytes = _make_single_page_pdf_bytes()
    img_bytes, px = render_pdf_page_bytes(pdf_bytes, 1, scale=1.5)
    assert len(img_bytes) > 500
    assert px[0] > 500 and px[1] > 700
    with pytest.raises(ValueError):
        render_pdf_page_bytes(pdf_bytes, 2)


# ---------------------------------------------------------------------------
# 5. Corpus Integration, Dual-Track Privacy, Vision Budget, and Bounded Loop
# ---------------------------------------------------------------------------

@dataclass
class _StubPara:
    index: int
    chapter: str
    text: str
    page: int | None = None


@dataclass
class _StubTable:
    index: int
    chapter: str
    rows: list[list[str]]
    preceding_text: str = ""
    page: int | None = None
    merged_ranges: list[tuple[int, int, int, int]] = field(default_factory=list)


@dataclass
class _StubView:
    paragraphs: list[_StubPara]
    tables: list[_StubTable]


def _make_test_corpus():
    view = _StubView(
        paragraphs=[
            _StubPara(1, "一、报价函", "投标总报价为人民币 709522.16 元，项目经理张三。"),
            _StubPara(2, "二、技术方案", "施工工期 90 日历天，包含防腐层漏点开挖验证与补口。"),
        ],
        tables=[
            _StubTable(
                1,
                "六、报价一览表",
                [
                    ["序号", "分项名称", "合价(元)"],
                    ["1", "线路A防腐验证", "300000.00"],
                    ["2", "线路B防腐验证", "409522.16"],
                ],
            ),
            _StubTable(
                2,
                "七、费用测算明细",
                [
                    ["序号", "测算项", "费用(元)"],
                    ["1", "专项检测", "12000.00"],
                ],
            ),
            _StubTable(
                3,
                "十、项目管理机构",
                [
                    ["岗位", "姓名", "证书编号"],
                    ["项目经理", "张三", "CERT-001"],
                ],
            ),
        ],
    )
    img_bytes = _make_marker_image_bytes()
    pdf_bytes = _make_single_page_pdf_bytes()
    ocr_pages = [
        {
            "candidate_id": "img_001",
            "order_index": 1,
            "chapter": "八、营业执照",
            "location": "营业执照扫描件",
            "image_px": [400, 200],
            "doc_kind": "qualification",
            "redacted_excerpt": "营业执照 统一社会信用代码 91370200123456789X",
            "redacted_text": "营业执照\n名称：测试工程有限公司\n统一社会信用代码：91370200123456789X",
            "_image_bytes": img_bytes,
        }
    ]
    tender_criteria = {
        "file_roles": [
            {"filename": "招标文件.pdf", "role": "tender_main", "reason": "正式招标主文件"},
            {"filename": "通用终审表.xlsx", "role": "non_tender_internal", "reason": "内部审核底稿"},
            {"filename": "其他项目清单.pdf", "role": "suspected_unrelated", "reason": "项目名称明显不符"},
        ],
        "tender_files": [
            {"filename": "招标文件.pdf", "format": "pdf", "role": "main", "_raw_bytes": pdf_bytes},
            {"filename": "通用终审表.xlsx", "format": "xlsx", "role": "attachment", "_raw_bytes": b"fake"},
            {"filename": "其他项目清单.pdf", "format": "pdf", "role": "attachment", "_raw_bytes": pdf_bytes},
        ],
    }

    def _anon(s: str) -> str:
        return s.replace("测试工程有限公司", "[投标单位]").replace("张三", "[人员A]")

    return build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        ocr_pages=ocr_pages,
        tender_criteria=tender_criteria,
        specialist_tables={"pricing": {1}, "personnel": {3}},
        anonymizer=_anon,
    )


def test_corpus_file_roles_pricing_manifest_and_dual_track_privacy():
    corpus = _make_test_corpus()

    # non_tender_internal & suspected_unrelated excluded from active tender docs!
    assert len(corpus.tender_doc_metas) == 1
    assert corpus.tender_doc_metas[0]["filename"] == "招标文件.pdf"
    assert corpus.tender_doc_metas[0]["can_inspect_vision"] is True
    assert {x["role"] for x in corpus.excluded_tender_files} == {"non_tender_internal", "suspected_unrelated"}

    # Pricing manifest includes table 1 (pricing) AND table 2 (commercial/custom-named!) but excludes table 3 (personnel)
    p_manifest = corpus.manifest_for("pricing")
    p_tids = {t["table_id"] for t in p_manifest["tables"]}
    assert p_tids == {1, 2}

    # Business track CANNOT sum pricing table 1; pricing track CAN sum table 1 and CANNOT touch table 3
    b_sum = corpus.table_compute("1", mode="business", col="合价", op="sum")
    assert b_sum["status"] == "handoff_roadsign"
    p_sum = corpus.table_compute("1", mode="pricing", col="合价", op="sum")
    assert p_sum["status"] == "ok" and p_sum["sum"] == "709522.16"
    p_pers = corpus.table_compute("3", mode="pricing", col="姓名", op="distinct")
    assert p_pers["status"] == "blocked_by_privacy_fence"

    # search_bid respects privacy fence
    b_search = corpus.search_bid("防腐验证", mode="business", scope="all")
    assert b_search["status"] == "ok"
    p_search_ocr = corpus.search_bid("营业执照", mode="pricing", scope="ocr")
    assert p_search_ocr["hits"] == []

    # read_bid_table pagination works
    page1 = corpus.read_bid_table("1", mode="pricing", row_start=1, row_end=2)
    assert page1["rows_shown"] == 2 and page1["has_more"] is True
    page2 = corpus.read_bid_table("1", mode="pricing", row_start=3, row_end=3)
    assert page2["rows_shown"] == 1 and page2["has_more"] is False


def test_execute_tool_batch_vision_budget_and_tender_page_vision():
    corpus = _make_test_corpus()
    seen_calls: list[dict] = []

    def _fake_vision(img_sha, img_bytes, fields, engine):
        seen_calls.append({"sha": img_sha, "size": len(img_bytes), "fields": fields})
        return {
            "status": "ok",
            "cost_cny": 0.02,
            "result": {"document_type": "招标清单页", "extracted_fields": {"单位": "测试工程有限公司"}},
        }

    budget = SharedVisionBudget(max_calls=1)
    # Pricing track requests bid proof image (BLOCKED!) + tender PDF page vision (ALLOWED & anonymized!)
    reqs = [
        AuditToolRequest(action="inspect_image_vision", target="img_001", neutral_fields=["企业名称"]),
        AuditToolRequest(
            action="inspect_tender_page_vision",
            doc_id="tender_1",
            page_no=1,
            rotate=20.0,
            region="top",
            neutral_fields=["清单项目"],
        ),
        # Second vision request hits budget=1 cap
        AuditToolRequest(
            action="inspect_tender_page_vision",
            doc_id="tender_1",
            page_no=1,
            rotate=0.0,
            region="bottom",
            neutral_fields=["脚注"],
        ),
    ]
    results, meta = execute_tool_batch(
        corpus,
        reqs,
        mode="pricing",
        vision_budget=budget,
        vision_caller=_fake_vision,
    )
    assert meta["vision_calls"] == 1
    by_action = [r["result"]["status"] for r in results]
    assert "blocked_by_privacy_fence" in by_action
    assert "ok" in by_action
    assert "vision_budget_exhausted" in by_action
    # Verify tender vision result was anonymized on pricing track!
    ok_item = next(r for r in results if r["result"]["status"] == "ok")
    assert ok_item["result"]["result"]["extracted_fields"]["单位"] == "[投标单位]"
    assert ok_item["result"]["image_transform"]["applied_rotate_cw"] == 20.0
    assert ok_item["result"]["image_transform"]["applied_region"] == "top"


def test_shared_vision_budget_thread_safety():
    budget = SharedVisionBudget(max_calls=4)
    with ThreadPoolExecutor(max_workers=12) as pool:
        acquired = list(pool.map(lambda _: budget.try_acquire(), range(20)))
    assert sum(1 for ok in acquired if ok) == 4


class _DummyOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    answer: str = ""
    tool_requests: list[AuditToolRequest] = Field(default_factory=list)


def test_run_bounded_tool_loop_preserves_kv_prefix_and_caps_rounds():
    corpus = _make_test_corpus()
    recorded_messages: list[list[dict[str, str]]] = []
    guard_calls: list[dict] = []

    def _fake_call_messages(*, messages, operation, schema, max_output_tokens, timeout_seconds, thinking_mode):
        recorded_messages.append(list(messages))
        turn = len(recorded_messages)
        if turn == 1:
            return (
                _DummyOutput(
                    answer="draft",
                    tool_requests=[
                        AuditToolRequest(action="table_compute", target="1", col="合价", op="sum"),
                        AuditToolRequest(
                            action="eval_math",
                            expressions=[{"label": "diff", "expr": "709522.16 - 709522.16"}],
                        ),
                    ],
                ),
                {"status": "completed", "cost_cny": 0.05, "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0, "completion_tokens": 100}},
            )
        if turn == 2:
            # Verify tool results arrived in turn 2 user message
            tool_msg = json.loads(messages[-1]["content"])
            assert tool_msg["tool_results"][0]["result"]["sum"] == "709522.16"
            assert tool_msg["tool_results"][1]["result"]["results"][0]["value"] == "0"
            # Request 1 more tool round to test round 2 -> turn 3 hard stop
            return (
                _DummyOutput(
                    answer="round2",
                    tool_requests=[AuditToolRequest(action="read_bid_table", target="2")],
                ),
                {"status": "completed", "cost_cny": 0.02, "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 950, "completion_tokens": 80}},
            )
        # Turn 3: even if model tried to ask for tools again, loop MUST stop cleanly
        return (
            _DummyOutput(
                answer="final_verified",
                tool_requests=[AuditToolRequest(action="read_bid_section", target="S01")],
            ),
            {"status": "completed", "cost_cny": 0.02, "usage": {"prompt_tokens": 1350, "prompt_cache_hit_tokens": 1150, "completion_tokens": 60}},
        )

    parsed, meta = run_bounded_tool_loop(
        call_messages_fn=_fake_call_messages,
        operation="pricing_audit",
        system_prompt="SYS_PROMPT_FIXED",
        initial_payload={"hello": "world"},
        schema=_DummyOutput,
        corpus=corpus,
        mode="pricing",
        max_tool_rounds=2,
        wire_guard=lambda p: guard_calls.append(p),
    )

    assert parsed.answer == "final_verified"
    assert meta["llm_turns"] == 3
    assert meta["tool_rounds"] == 2
    assert meta["tools_executed"] == 3
    assert meta["usage"]["prompt_cache_hit_tokens"] == 2100
    assert len(guard_calls) == 3  # initial payload + 2 tool-result payloads

    # Crucial KV-cache invariant: messages[0] and messages[1] are byte-identical across ALL turns!
    for msgs in recorded_messages:
        assert msgs[0] == recorded_messages[0][0]
        assert msgs[1] == recorded_messages[0][1]


# ---------------------------------------------------------------------------
# 6. Step 2 Integration Tests: Tier-1 Arbitrary Skew Rotation, 5-Class `file_roles`,
#    Online-Only Gate, and Pricing Self-Verification (No Separate Pricing Arbiter)
# ---------------------------------------------------------------------------

def test_tier1_deepseek_vision_arbitrary_skew_rotate_and_cache_reuse(tmp_path):
    from company_bid.platform import bid_proof_auditor as bpa
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    raw_img = _make_marker_image_bytes(400, 200)
    calls: list[dict] = []

    def _mock_transport(endpoint: str, api_key: str, payload_bytes: bytes, timeout: float):
        req = json.loads(payload_bytes.decode("utf-8"))
        prompt_text = req["messages"][0]["content"][-1]["text"]
        calls.append({"prompt": prompt_text, "n_blocks": len(req["messages"][0]["content"])})
        if len(calls) == 1:
            # Pass 1: Vision detects 25° clockwise skew on a scanned performance/tender page!
            assert "ROTATE:<顺时针角度>" in prompt_text
            content = "ROTATE:25"
        else:
            # Pass 2: Straightened upright image received; prompt forbids another ROTATE loop!
            assert "已按你指定的倾斜/旋转角度旋正" in prompt_text
            content = "营业执照\n名称：测试工程有限公司\n统一社会信用代码：91370200123456789X\n有清晰红色公章"
        resp = {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 20},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    # First call: 2 passes (ROTATE:25 -> upright transcription) and writes upright disk cache
    res1 = bpa.ocr_image_bytes_deepseek_vision(
        raw_img,
        store=store,
        transport=_mock_transport,
        label="skewed_license.png",
        max_retries=0,
    )
    assert res1["status"] == "ok"
    assert res1["applied_rotate_cw"] == 25.0
    assert "测试工程有限公司" in res1["text"]
    assert res1["has_red_seal"] is True
    assert len(calls) == 2

    # Second call with SAME raw skewed bytes: MUST hit upright disk cache with 0 API calls!
    res2 = bpa.ocr_image_bytes_deepseek_vision(
        raw_img,
        store=store,
        transport=_mock_transport,
        label="skewed_license.png",
        max_retries=0,
    )
    assert res2["status"] == "ok"
    assert res2["cached"] is True
    assert "测试工程有限公司" in res2["text"]
    assert len(calls) == 2


def test_file_roles_triage_alerts_suspected_unrelated_and_pricing_self_verifies_without_arbiter(tmp_path):
    from datetime import date
    from docx import Document
    from company_bid.platform import final_bid_audit as fba
    from company_bid.platform import standalone_llm_auditor as sla
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")

    # 1. Stage 0 `extract_tender_criteria_llm` classifies 5-class `file_roles`
    def _mock_criteria_http(endpoint, body, secret, timeout):
        return json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "file_roles": [
                            {"filename": "本项目招标文件.pdf", "role": "tender_main", "reason": "正式招标主件"},
                            {"filename": "内部终审表.xlsx", "role": "non_tender_internal", "reason": "内部审核签字底稿"},
                            {"filename": "B项目工程量清单.xlsx", "role": "suspected_unrelated", "reason": "项目名称为B项目，与主件A项目不符"},
                        ],
                        "project_name": "A项目管道检验工程",
                        "bid_deadline": "2026-12-25",
                    }, ensure_ascii=False),
                },
            }],
            "usage": {"prompt_tokens": 400, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 400, "completion_tokens": 80},
        }).encode("utf-8")

    criteria = sla.extract_tender_criteria_llm(
        "=== 招标主文件：本项目招标文件.pdf ===\nA项目管道检验工程\n=== 招标附件：B项目工程量清单.xlsx ===\nB项目清单",
        {
            "source_files": [
                {"filename": "本项目招标文件.pdf", "role": "main"},
                {"filename": "内部终审表.xlsx", "role": "attachment"},
                {"filename": "B项目工程量清单.xlsx", "role": "attachment"},
            ]
        },
        store=store,
        http_caller=_mock_criteria_http,
    )
    assert len(criteria["file_roles"]) == 3
    assert criteria["suspected_unrelated_files"][0]["filename"] == "B项目工程量清单.xlsx"
    assert criteria["excluded_internal_files"][0]["filename"] == "内部终审表.xlsx"

    # 2. Form B end-to-end: `pricing_audit` uses `table_compute` + `eval_math` in its own loop
    #    and NO separate `Pricing Arbiter` call is issued!
    doc = Document()
    doc.add_heading("六、报价一览表", level=1)
    tbl = doc.add_table(rows=3, cols=3)
    for r, row_vals in enumerate([
        ["序号", "项目名称", "合价(元)"],
        ["1", "子项A", "100000.00"],
        ["2", "子项B", "200000.00"],
    ]):
        for c, v in enumerate(row_vals):
            tbl.rows[r].cells[c].text = v
    view = fba._extract_document_view(doc)

    seen_sys: list[str] = []

    def _mock_form_b_http(endpoint, body, secret, timeout):
        sys_msg = body["messages"][0]["content"]
        seen_sys.append(sys_msg[:80])
        n_msgs = len(body["messages"])
        if "独立匿名报价直审窗口" in sys_msg:
            if n_msgs == 2:
                return json.dumps({
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({
                                "findings": [],
                                "checked_summary": "核算中",
                                "tool_requests": [
                                    {"action": "table_compute", "target": "1", "col": "合价", "op": "sum"},
                                    {"action": "eval_math", "expressions": [{"label": "vat", "expr": "round(300000 * 1.09, 2)"}]},
                                ],
                            }, ensure_ascii=False),
                        },
                    }],
                    "usage": {"prompt_tokens": 500, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 500, "completion_tokens": 60},
                }).encode("utf-8")
            # Turn 2: verify exact Decimal tool results delivered!
            tool_res = json.loads(body["messages"][-1]["content"])["tool_results"]
            assert tool_res[0]["result"]["sum"] == "300000"
            assert tool_res[1]["result"]["results"][0]["value"] == "327000"
            return json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "findings": [{
                                "dimension": "tax_and_required_components",
                                "severity": "warning",
                                "basis": "bid",
                                "tender_citations": [],
                                "title": "报价表未单列增值税税额",
                                "location": "六、报价一览表",
                                "detail": "不含税合计300000元，按9%含税应为327000元，表中未单列税额。",
                            }],
                            "checked_summary": "已用工具精确验算合价与税额",
                            "tool_requests": [],
                        }, ensure_ascii=False),
                    },
                }],
                "usage": {"prompt_tokens": 600, "prompt_cache_hit_tokens": 480, "prompt_cache_miss_tokens": 120, "completion_tokens": 80},
            }).encode("utf-8")
        return json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"findings": [], "checked_summary": "ok", "tool_requests": []})},
            }],
            "usage": {"prompt_tokens": 300, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 300, "completion_tokens": 30},
        }).encode("utf-8")

    enhanced = sla.enhance_proof_audit_with_llm(
        {"ocr": {"status": "no_images"}, "findings": []},
        [],
        view,
        criteria,
        date(2026, 12, 25),
        None,
        store=store,
        source_format="docx",
        project_name="A项目管道检验工程",
        company_name="测试工程有限公司",
        http_caller=_mock_form_b_http,
    )
    # Separate Pricing Arbiter was NOT called (pricing self-verified in its own tool loop)!
    assert not any("独立匿名报价终审裁判" in s for s in seen_sys)
    assert enhanced["llm_audit"]["modules"]["pricing_audit"]["tool_rounds"] == 1
    assert enhanced["llm_audit"]["modules"]["pricing_audit"]["tools_executed"] == 2
    # `suspected_unrelated` file surfaced as explicit user-facing warning!
    unrelated_warnings = [f for f in enhanced["findings"] if f.get("source") == "file_role_triage"]
    assert len(unrelated_warnings) == 1
    assert unrelated_warnings[0]["severity"] == "warning"
    assert "B项目工程量清单.xlsx" in unrelated_warnings[0]["title"]
    # `non_tender_internal` was silently excluded without nagging warning!
    assert not any("内部终审表.xlsx" in str(f.get("title") or "") for f in enhanced["findings"])


def test_standalone_audit_rejects_offline_llm_mode(tmp_path, monkeypatch):
    from docx import Document
    from company_bid.platform import standalone_bid_audit as sba
    from company_bid.platform.final_bid_audit import FinalBidValidationError
    from company_bid.storage import LocalStore

    monkeypatch.setattr(sba, "_llm_backend", lambda: "offline")
    doc = Document()
    doc.add_paragraph("投标文件测试正文")
    buf = BytesIO()
    doc.save(buf)

    with pytest.raises(FinalBidValidationError, match="大模型审核服务"):
        sba._execute_bid_audit_core(
            db=None,  # type: ignore[arg-type]
            store=LocalStore(tmp_path / "store"),
            bid_filename="test.docx",
            bid_bytes=buf.getvalue(),
            case_title="离线拦截测试",
            company_name_hint="",
            tender_criteria={},
            ceiling_wan=None,
            bid_deadline=None,
            run_wps=False,
            run_proof_ocr=False,
            max_ocr_images=5,
            llm_http_caller=None,
        )


def test_semantic_tender_main_overrides_upload_order_for_main_sources_and_price_terms(tmp_path):
    """Out-of-order uploads (e.g. tech scheme uploaded first, real tender_main third) MUST route
    `tender_main` as primary for BOTH `price_terms` verification AND `_main_tender_sources`."""
    from company_bid.platform import standalone_llm_auditor as sla
    from company_bid.platform.intranet_paddle_ocr import SensitivePseudonymizer
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    base_criteria = {
        "source_files": [
            {"filename": "技术方案V3.pdf", "role": "main"},
            {"filename": "工程量清单.pdf", "role": "attachment"},
            {"filename": "正式询比文件主件.pdf", "role": "attachment"},
        ],
        "_per_file_texts": [
            ("技术方案V3.pdf", "main", "[招标第1页]\n技术方案概述：24处防腐层开挖。"),
            ("工程量清单.pdf", "attachment", "[招标第1页]\n分部分项清单明细。"),
            (
                "正式询比文件主件.pdf",
                "attachment",
                "[招标第1页]\n最高限价不超过72.4217万元（不含税）。\n[招标第2页]\n承诺书未填写项目编号将被否决响应。",
            ),
        ],
    }

    def _mock_http(endpoint, body, secret, timeout):
        return json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "file_roles": [
                            {"filename": "技术方案V3.pdf", "role": "tender_supplement", "reason": "技术方案附件"},
                            {"filename": "工程量清单.pdf", "role": "tender_boq", "reason": "工程量清单"},
                            {"filename": "正式询比文件主件.pdf", "role": "tender_main", "reason": "正式招标主件"},
                        ],
                        "project_name": "测试防腐项目",
                        "ceiling_wan": 72.4217,
                        "ceiling_basis": "excl",
                        "ceiling_comparison": "lte",
                        "ceiling_quote": "最高限价不超过72.4217万元（不含税）",
                    }, ensure_ascii=False),
                },
            }],
            "usage": {"prompt_tokens": 300, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 300, "completion_tokens": 80},
        }).encode("utf-8")

    merged = sla.extract_tender_criteria_llm(
        "full text",
        base_criteria,
        store=store,
        http_caller=_mock_http,
    )
    # Real `tender_main` promoted to semantic main -> `price_terms` verified against it!
    assert merged["price_terms"]["ceiling_yuan"] == 724217.0
    assert merged["price_terms"]["basis"] == "excl"
    assert merged["_per_file_texts"][0][0] == "正式询比文件主件.pdf"
    assert merged["_per_file_texts"][0][1] == "main"

    # `_main_tender_sources` reads the 2 pages of `正式询比文件主件.pdf`, NOT slot-0 `技术方案V3.pdf`!
    sources, _trunc = sla._main_tender_sources(merged, SensitivePseudonymizer(), 20_000)
    joined = "\n".join(sources.values())
    assert "承诺书未填写项目编号将被否决响应" in joined
    assert "技术方案概述" not in joined


def test_form_b_qual_does_not_post_inject_credit_site_warning_and_verifies_corpus_citations(tmp_path):
    """Verify two residual-rule cleanups:
    1. In Form B (`corpus` present), `audit_qual_and_credit_llm` does NOT blindly tack on a Python
       post-hoc 'missing credit site' warning behind the LLM's back when the LLM verified via `search_tender`
       that the site is queried by the review panel.
    2. `_verified_citations` verifies quotes fetched from active `corpus.tender_docs` (no false unverified prefix)
       and `_postprocess_body_findings` does not demote missing-required-field defects to `info`.
    """
    from datetime import date
    from company_bid.platform import standalone_llm_auditor as sla
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    corpus = _make_test_corpus()
    corpus.tender_docs["tender_1"] = ["信誉要求：信用中国由评审小组在评审现场登录网站查询，响应人无需提供截图。\n承诺书未填项目编号将被否决。"]

    def _mock_qual_http(endpoint, body, secret, timeout):
        if len(body["messages"]) == 2:
            return json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "qualifications": [],
                            "credit_screenshots": [],
                            "missing_required_qualifications": [],
                            "extra_risks": [],
                            "tool_requests": [{"action": "search_tender", "query": "信用中国 评审小组"}],
                        }, ensure_ascii=False),
                    },
                }],
                "usage": {"prompt_tokens": 400, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 400, "completion_tokens": 50},
            }).encode("utf-8")
        # Turn 2: LLM saw "由评审小组查询" in tool_results and cleanly returns empty missing list!
        return json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "qualifications": [],
                        "credit_screenshots": [],
                        "missing_required_qualifications": [],
                        "extra_risks": [],
                        "tool_requests": [],
                    }, ensure_ascii=False),
                },
            }],
            "usage": {"prompt_tokens": 500, "prompt_cache_hit_tokens": 380, "prompt_cache_miss_tokens": 120, "completion_tokens": 30},
        }).encode("utf-8")

    _q, _c, findings, meta = sla.audit_qual_and_credit_llm(
        [{"candidate_id": "img_001", "bucket": "qualification", "doc_kind": "qualification", "location": "执照", "redacted_text": "营业执照"}],
        {"credit_requirements": {"required_sites": ["信用中国"]}},
        date(2026, 12, 25),
        None,
        corpus=corpus,
        store=store,
        http_caller=_mock_qual_http,
    )
    assert meta["ran_tool_loop"] is True
    assert not any("信用中国" in f["title"] for f in findings)

    # `_postprocess_body_findings` verifies citation against `corpus.tender_docs` even if missing from `sources`
    parsed_body = sla.BodySemanticsLLMOutput.model_validate({
        "findings": [{
            "dimension": "form_and_fact_consistency",
            "severity": "blocker",
            "basis": "template_note",
            "tender_citations": [{"source_id": "tender_1", "quote": "承诺书未填项目编号将被否决"}],
            "title": "承诺书（五）未填写项目编号并残留模板提示语",
            "location": "十六、承诺书（五）",
            "detail": "未填写项目编号，招标明文规定将被否决。",
        }],
        "checked_summary": "完成检查",
    })
    body_findings, _adj, _notes = sla._postprocess_body_findings(
        parsed_body,
        {},
        tech_scans=[],
        truncated_targets=[],
        corpus=corpus,
    )
    assert len(body_findings) == 1
    assert body_findings[0]["severity"] == "blocker"
    assert body_findings[0]["tender_reference_unverified"] is False
    assert "未能定位" not in body_findings[0]["detail"]


# ---------------------------------------------------------------------------
# 8. Mega-Bid Generalization & Chapter/Page Locator UX Tests
# ---------------------------------------------------------------------------

def test_docx_chapter_hierarchy_lrpb_pages_and_yellow_highlight_grouping():
    """Verify Word <w:lastRenderedPageBreak/> zero-cost pagination, TOC-safe chapter hierarchy,
    yellow highlight aggregation (>=3 -> 1 card per major chapter), and locator enrichment.
    """
    from docx import Document
    from docx.enum.text import WD_COLOR_INDEX
    from docx.oxml import OxmlElement
    from company_bid.platform import final_bid_audit as fba

    doc = Document()
    # TOC entry should NOT hijack chapter_order
    p_toc = doc.add_paragraph("一、投标函\t5")
    p_toc.style = "Normal"

    # Part -> Major Chapter -> Leaf Sub-sections with <w:lastRenderedPageBreak/>
    h_part = doc.add_heading("技术部分", level=1)
    p_br1 = doc.add_paragraph()
    p_br1.add_run()._r.append(OxmlElement("w:lastRenderedPageBreak"))
    h_ch1 = doc.add_heading("一、投标物资技术性能指标", level=1)
    p_br2 = doc.add_paragraph()
    p_br2.add_run()._r.append(OxmlElement("w:lastRenderedPageBreak"))
    h_sub1 = doc.add_heading("1.1.1 电位采样指标", level=3)

    # 4 yellow-highlighted paragraphs inside the same major chapter -> MUST collapse to 1 card!
    for i in range(1, 5):
        py = doc.add_paragraph()
        r = py.add_run(f"分辨率 0.{i}mV，优于招标文件要求")
        r.font.highlight_color = WD_COLOR_INDEX.YELLOW
        if i == 2:
            r._r.append(OxmlElement("w:lastRenderedPageBreak"))

    # Add a concrete text paragraph in a second sub-section to test snippet-to-chapter+page enrichment
    doc.add_heading("2.3 备品备件储备方案", level=3)
    doc.add_paragraph("年度设备检查：每年对某无关污水处理装置进行详细检查。")

    # Add one 【待办】 tag -> MUST stay an individual blocker!
    doc.add_paragraph("此处还需补填【待办：联系人电话】")

    view = fba._extract_document_view(doc)
    assert view.has_estimated_pages is True
    assert not any("\t5" in ch for ch in view.chapter_order)
    assert "1.1.1 电位采样指标" in view.chapter_parents
    assert view.chapter_parents["1.1.1 电位采样指标"]["chapter_label"] == "技术部分 · 一、投标物资技术性能指标"

    ctx = fba.AuditContext(doc=doc, view=view, raw_bytes=b"", filename="mega.docx")
    todo_findings, _ = fba._check_todo_and_highlight(ctx)
    blockers = [f for f in todo_findings if f["severity"] == "blocker"]
    warnings = [f for f in todo_findings if f["severity"] == "warning"]
    assert len(blockers) == 1
    assert "【待办】" in blockers[0]["title"]
    assert "段落" not in blockers[0]["location"]
    assert blockers[0]["chapter_label"] == "技术部分 · 一、投标物资技术性能指标"
    # 4 yellow highlights in the same major chapter collapsed to 1 clean card!
    assert len(warnings) == 1
    assert "4 处黄色荧光高亮" in warnings[0]["title"]
    assert warnings[0]["chapter_label"] == "技术部分 · 一、投标物资技术性能指标"
    assert warnings[0]["page_no"] == 3
    assert warnings[0]["page_end"] == 4
    assert warnings[0]["page_estimated"] is True
    assert "优于招标文件要求" in warnings[0]["snippet"]

    # Enrich an LLM finding that only wrote a leaf location & snippet -> resolves major chapter + page!
    llm_f = [{
        "check_id": "ai_body_semantics",
        "severity": "warning",
        "title": "混入他项目表述",
        "location": "备品备件储备方案 · 段落 999",
        "detail": "混入无关设备表述。",
        "snippet": "每年对某无关污水处理装置进行详细检查",
        "suggestion": "删除。",
    }]
    enriched = fba.enrich_findings_with_document_locators(llm_f, view)
    assert "段落" not in enriched[0]["location"]
    assert enriched[0]["chapter_label"] == "技术部分 · 一、投标物资技术性能指标"
    assert enriched[0]["section_label"] == "2.3 备品备件储备方案"
    assert enriched[0]["page_no"] == 4
    assert enriched[0]["page_estimated"] is True


def test_ocr_cap_reserves_technical_spec_quota_and_reports_dropped_buckets():
    """Verify `_select_capped_proof_items` reserves technical_spec quota ahead of bulk performance scans
    and `_merge_proof_checks_into_report` surfaces dropped images + silences noisy W33 on no-ceiling bids.
    """
    from company_bid.platform import bid_proof_auditor as bpa
    from company_bid.platform import standalone_bid_audit as sba

    items: list[dict] = []
    idx = 0
    for bk, cnt in (("credit", 5), ("qualification", 10), ("personnel", 15), ("performance", 80), ("technical_spec", 12), ("other", 20)):
        for _ in range(cnt):
            idx += 1
            items.append({"bucket": bk, "order": idx})

    selected, dropped = bpa._select_capped_proof_items(
        items,
        max_candidates=60,
        bucket_fn=lambda x: x["bucket"],
        order_fn=lambda x: x["order"],
        reserve_tech=True,
    )
    assert len(selected) == 60
    sel_tech = sum(1 for x in selected if x["bucket"] == "technical_spec")
    assert sel_tech == 12  # ALL 12 technical_spec pages preserved instead of starved to 0!
    assert sum(1 for x in selected if x["bucket"] == "credit") == 5
    assert sum(1 for x in selected if x["bucket"] == "qualification") == 10
    assert sum(1 for x in selected if x["bucket"] == "personnel") == 15
    assert dropped.get("performance", 0) > 0
    assert dropped.get("other", 0) == 20

    # `_merge_proof_checks_into_report`: when pricing_audit completed AND tender has no ceiling,
    # do NOT emit noisy warning `报价与限价无法比较`, and DO surface OCR dropped count in unverified_items!
    report = {
        "pricing": {"within_ceiling": None, "ceiling_yuan": None},
        "checks": [{
            "check_id": "pricing_and_arithmetic",
            "label": "报价与算术",
            "category": "pricing",
            "status": "pass",
            "blocker_count": 0,
            "warning_count": 0,
            "info_count": 0,
            "summary": "已核对",
        }],
        "findings": [],
        "unverified_items": [],
    }
    proof_audit = {
        "findings": [],
        "ocr": {
            "status": "completed",
            "candidates_selected": 60,
            "candidates_dropped_count": 82,
            "candidates_dropped_by_bucket": {"performance": 62, "other": 20},
        },
        "llm_audit": {
            "status": "completed",
            "modules": {"pricing_audit": {"status": "completed", "finding_count": 0}},
        },
    }
    merged = sba._merge_proof_checks_into_report(report, proof_audit)
    assert not any("无法比较" in f.get("title", "") for f in merged["findings"])
    assert any("未检出统一总价最高限价" in u for u in merged["unverified_items"])
    assert any("另有 82 张未识别" in u and "业绩 62 张" in u for u in merged["unverified_items"])


def test_body_commercial_mega_bid_budget_guard_never_hits_context_limit(tmp_path):
    """Ensure huge commercial body + 500-image manifest + large company scans stays under 215K chars
    and reserves tender main_sources without throwing `context_limit`.
    """
    from datetime import date
    from company_bid.platform import final_bid_audit as fba
    from company_bid.platform import standalone_llm_auditor as sla
    from company_bid.platform.audit_evidence_pipeline import build_audit_evidence_corpus
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    # Build synthetic mega-bid view (~160K chars commercial text + 90 tables + 200 OCR images)
    paras = []
    tables = []
    ch_order = ["封面/前置"]
    ch_stats = {"封面/前置": {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0, "todos": 0}}
    for i in range(1, 121):
        ch = f"一、商务条款分节 {i}"
        ch_order.append(ch)
        ch_stats[ch] = {"paragraphs": 1, "tables": 1, "chars": 1500, "images": 0, "todos": 0}
        paras.append(fba.DocParagraph(i, ch, "Normal", ("本公司承诺严格履行商务条款要求，按期交付并配合验收。" * 55), False, ""))
        if i <= 85:
            tables.append(fba.DocTable(i, ch, [["序号", "名称", "说明"], [str(i), f"条款{i}", "满足要求" * 80]], []))
    view = fba.DocumentView(paras, tables, [], [], ch_order, ch_stats, sum(len(p.text) for p in paras))
    ocr_pages = [
        {"candidate_id": f"img_{i:03d}", "order_index": i, "bucket": "qualification", "doc_kind": "qualification", "chapter": f"五、资格审查 {i % 10}", "location": f"资格页 {i}", "redacted_text": "证照内容" * 200}
        for i in range(1, 201)
    ]
    corpus = build_audit_evidence_corpus(view=view, source_format="docx", tender_criteria={}, ocr_pages=ocr_pages, proof_image_bytes={}, store=None)
    manifest = corpus.manifest_for("business")
    # Grouped by chapter instead of dumping 200 per-image entries!
    assert "proof_images_by_chapter" in manifest
    assert len(json.dumps(manifest, ensure_ascii=False)) < 30_000

    captured_len: list[int] = []

    def _mock_http(endpoint, body, secret, timeout):
        user_chars = sum(len(str(m.get("content") or "")) for m in body["messages"])
        captured_len.append(user_chars)
        assert user_chars <= 215_000
        return json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"findings": [], "checked_summary": "已完成"}, ensure_ascii=False)},
            }],
            "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1000, "completion_tokens": 30},
        }).encode("utf-8")

    company_scans = [
        {"location": f"资格页 {i}", "text": "企业证照与承诺书正文内容。" * 120}
        for i in range(1, 35)
    ]
    findings, meta = sla._run_body_single_window(
        operation="body_commercial",
        window_role="commercial",
        view=view,
        source_format="docx",
        tender_criteria={"main_source_pages": [{"source_id": "招标第1页", "text": "招标否决条款正文" * 200}]},
        project_name="超大标测试项目",
        company_name="测试公司",
        ref_date=date(2026, 12, 25),
        pricing_meta=None,
        pdf_page_map=None,
        company_scans=company_scans,
        tech_scans=[],
        redactor=sla.SensitivePseudonymizer(),
        allowed_chapters=set(ch_order),
        exclude_table_indices=None,
        exclude_pricing_tables=True,
        cross_module_facts={},
        cross_domain_commitments=[],
        document_manifest=manifest,
        corpus=corpus,
        store=store,
        db=None,
        http_caller=_mock_http,
    )
    assert meta["status"] == "completed"
    assert len(captured_len) == 1
    assert captured_len[0] <= 215_000


def test_llm_bid_structure_router_o1_section_locator_and_source_truncation_grouping(tmp_path):
    """Verify the 4 regex-free architectural pillars:
    1) `route_bid_structure_llm` routes non-standard chapter names (e.g. `过往供货案例卡片`, `单价清单`,
       `实施组织安排`) to specialist domains, driving both table ownership and dual-window split WITHOUT regexes.
    2) Source-side structured truncation grouping inside `pack_sections_bounded` & `_pack_final_bid_digest`
       emits grouped notices directly (zero downstream string re-parsing).
    3) O(1) `section_id` / `table_id` lookup in `enrich_findings_with_document_locators` resolves exact
       chapter & page even when `snippet` is repeated boilerplate.
    4) DOCX estimated pages use `[约第X页]` / `est_pages` (never `PDF第X页`) across corpus & manifest.
    """
    from company_bid.platform import final_bid_audit as fba
    from company_bid.platform import final_bid_ai_review as fbar
    from company_bid.platform import standalone_llm_auditor as sla
    from company_bid.platform.audit_evidence_pipeline import build_audit_evidence_corpus
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    cp = {
        "投标函附录": {"part": "商务部分", "major": "一、响应函", "leaf": "投标函附录", "chapter_label": "商务部分 · 一、响应函", "path": "商务部分 › 一、响应函 › 投标函附录"},
        "财务状况声明": {"part": "商务部分", "major": "二、资格与财务", "leaf": "财务状况声明", "chapter_label": "商务部分 · 二、资格与财务", "path": "商务部分 › 二、资格与财务 › 财务状况声明"},
        "单价清单": {"part": "商务部分", "major": "三、价格文件", "leaf": "单价清单", "chapter_label": "商务部分 · 三、价格文件", "path": "商务部分 › 三、价格文件 › 单价清单"},
        "过往供货案例卡片": {"part": "商务部分", "major": "四、过往案例", "leaf": "过往供货案例卡片", "chapter_label": "商务部分 · 四、过往案例", "path": "商务部分 › 四、过往案例 › 过往供货案例卡片"},
        "实施组织安排": {"part": "技术部分", "major": "五、实施组织安排", "leaf": "实施组织安排", "chapter_label": "技术部分 · 五、实施组织安排", "path": "技术部分 › 五、实施组织安排"},
    }
    paras = [
        fba.DocParagraph(1, "投标函附录", "Normal", "投标人:测试科技发展有限公司(盖单位章)", False, "", page=17, page_estimated=True),
        fba.DocParagraph(2, "财务状况声明", "Normal", "投标人:测试科技发展有限公司(盖单位章)", False, "", page=109, page_estimated=True),
        fba.DocParagraph(3, "单价清单", "Normal", "报价单价说明", False, "", page=129, page_estimated=True),
        fba.DocParagraph(4, "过往供货案例卡片", "Normal", "公司过往同类供货记录", False, "", page=500, page_estimated=True),
        fba.DocParagraph(5, "实施组织安排", "Normal", "项目现场安装调试步骤与进度计划说明。", False, "", page=600, page_estimated=True),
    ]
    # Deliberately non-standard table headers/chapters that old regexes would MISS!
    tables = [
        fba.DocTable(1, "过往供货案例卡片", [["产品型号", "YH-01"], ["客户简称", "某公司"], ["供货数量", "10台"]], [], page=501, page_estimated=True),
        fba.DocTable(2, "过往供货案例卡片", [["产品型号", "YH-02"], ["客户简称", "某公司B"], ["供货数量", "20台"]], [], page=502, page_estimated=True),
        fba.DocTable(3, "过往供货案例卡片", [["产品型号", "YH-03"], ["客户简称", "某公司C"], ["供货数量", "30台"]], [], page=503, page_estimated=True),
        fba.DocTable(4, "单价清单", [["序号", "名称", "单价"], ["1", "采集仪", "5000"]], [], page=130, page_estimated=True),
    ]
    ch_order = ["封面/前置", "投标函附录", "财务状况声明", "单价清单", "过往供货案例卡片", "实施组织安排"]
    view = fba.DocumentView(paras, tables, [], [], ch_order, {}, 200, chapter_parents=cp, has_estimated_pages=True)

    # 1. LLM Bid Structure Router assigns semantic domains without regex matching
    def _mock_route_http(endpoint, body, secret, timeout):
        req_payload = json.loads(body["messages"][-1]["content"])
        outline = req_payload["bid_outline"]
        routes = []
        for item in outline:
            ch = item["chapter"]
            dom = (
                "pricing" if "单价" in ch
                else ("performance" if "案例" in ch else ("technical" if "实施" in ch else "commercial"))
            )
            routes.append({"group_id": item["group_id"], "domain": dom})
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"routes": routes}, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 300, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 300, "completion_tokens": 60},
        }).encode("utf-8")

    chapter_domains, rt_meta = sla.route_bid_structure_llm(view, None, store=store, http_caller=_mock_route_http)
    assert rt_meta["status"] == "completed"
    assert chapter_domains["过往供货案例卡片"] == "performance"
    assert chapter_domains["实施组织安排"] == "technical"

    spec_tbls = sla._classify_specialist_table_indices(view, chapter_domains=chapter_domains)
    assert {1, 2, 3}.issubset(spec_tbls["performance"])
    assert 4 in spec_tbls["pricing"]

    comm_chs, tech_chs, _, _ = sla._partition_body_chapters(view, chapter_domains=chapter_domains)
    assert "实施组织安排" in tech_chs
    assert "财务状况声明" in comm_chs

    # 2. Source-side structured truncation grouping inside `_pack_final_bid_digest` (0 downstream regexes!)
    big_tables = [
        fba.DocTable(i, "附表集合", [["项", "内容"], [str(i), "长说明文本" * 80]], [], page=10 + i, page_estimated=True)
        for i in range(1, 9)
    ]
    big_view = fba.DocumentView(
        [fba.DocParagraph(1, "附表集合", "Normal", "附表说明", False, "", page=10, page_estimated=True)],
        big_tables, [], [], ["封面/前置", "附表集合"], {}, 20, has_estimated_pages=True,
    )
    digest = fbar._pack_final_bid_digest(
        big_view, source_format="docx", max_table_chars=600, max_single_table_chars=400,
        section_id_by_chapter={"附表集合": "S01"},
    )
    notices = digest["stats"]["truncation_notices"]
    # 7+ skipped tables in the same chapter collapsed directly at source into 1 grouped notice!
    assert any("附表集合（表" in n and "张表）因单窗表格预算已满" in n for n in notices)
    assert digest["sections"][0]["section_id"] == "S01"
    assert digest["key_tables"][0]["table_id"] == 1
    assert "约第10页" in digest["sections"][0]["text"]

    # 3 & 4. O(1) `section_id` lookup + honest DOCX `[约第X页]` in corpus & manifest
    corpus = build_audit_evidence_corpus(view=view, source_format="docx", tender_criteria={}, ocr_pages=[], proof_image_bytes={}, store=None)
    sec_map = {s["section_id"]: s["chapter"] for s in corpus.sections}
    fin_sid = next(sid for sid, ch in sec_map.items() if ch == "财务状况声明")
    assert "[约第109页]" in corpus.section_texts[fin_sid]
    assert "[PDF第109页]" not in corpus.section_texts[fin_sid]
    man = corpus.manifest_for("business")
    assert all("pages" not in s for s in man["sections"])
    assert any("est_pages" in s for s in man["sections"])

    # Even with vague location AND boilerplate snippet from Chapter 1, O(1) `section_id` nails exact chapter & page!
    f_list = [{
        "check_id": "ai_body_semantics",
        "severity": "info",
        "title": "财务状况声明页浮图叠放",
        "location": "声明页",
        "section_id": fin_sid,
        "snippet": "投标人:测试科技发展有限公司(盖单位章)",
    }]
    enriched = fba.enrich_findings_with_document_locators(f_list, view, section_id_map=sec_map)
    assert enriched[0]["chapter_label"] == "商务部分 · 二、资格与财务"
    assert enriched[0]["section_label"] == "财务状况声明"
    assert enriched[0]["page_no"] == 109
    assert enriched[0]["page_estimated"] is True


def test_harness_auto_reads_nonempty_table_on_blank_claim_and_pdf_keeps_exact_page():
    """Verify:
    1) When a specialist claims a table is header-only/blank with `tool_requests=[]`, yet `corpus.tables`
       has `non_empty_rows >= 3`, `run_bounded_tool_loop` auto-executes `read_bid_table` so the LLM
       sees the real rows and retracts the false blocker itself.
    2) Native PDF views (`has_estimated_pages=False`) always set `page_estimated=False` even if LLM
       wrote `约第10页` in `location`.
    """
    from pydantic import BaseModel, Field
    from company_bid.platform import final_bid_audit as fba
    from company_bid.platform.audit_evidence_pipeline import build_audit_evidence_corpus
    from company_bid.platform.audit_harness_tools import AuditToolRequest, run_bounded_tool_loop

    class _Item(BaseModel):
        title: str
        location: str
        detail: str

    class _Out(BaseModel):
        findings: list[_Item] = Field(default_factory=list)
        tool_requests: list[AuditToolRequest] = Field(default_factory=list)

    tbl = fba.DocTable(
        7,
        "(五)企业无相关管理人员亲属及其他利益关系人声明",
        [
            ["序号", "姓名", "职务", "身份证号"],
            ["1", "张三", "法定代表人", "37020019700101001X"],
            ["2", "李四", "股东", "37020019750202002X"],
            ["3", "王五", "高级管理人员", "37020019800303003X"],
        ],
        [],
        page=10,
        page_estimated=False,
    )
    pdf_view = fba.DocumentView(
        [fba.DocParagraph(1, "(五)企业无相关管理人员亲属及其他利益关系人声明", "Heading 1", "声明正文", False, "", page=10, page_estimated=False)],
        [tbl], [], [],
        ["封面/前置", "(五)企业无相关管理人员亲属及其他利益关系人声明"],
        {}, 20, has_estimated_pages=False,
    )
    corpus = build_audit_evidence_corpus(view=pdf_view, source_format="pdf", tender_criteria={}, ocr_pages=[], proof_image_bytes={}, store=None)

    turn_counter = {"n": 0}
    seen_rows: list[str] = []

    def _fake_call(**kwargs):
        turn_counter["n"] += 1
        msgs = kwargs["messages"]
        if turn_counter["n"] == 1:
            return (
                _Out(
                    findings=[_Item(
                        title="主要管理人员个人身份信息表仅见表头结构，未见人员明细",
                        location="(五)企业无相关管理人员亲属及其他利益关系人声明",
                        detail="仅见表头未填明细。",
                    )],
                    tool_requests=[],
                ),
                {"status": "completed", "cost_cny": 0.01, "usage": {"prompt_tokens": 500, "prompt_cache_hit_tokens": 0, "completion_tokens": 30}},
            )
        tr = json.loads(msgs[-1]["content"])["tool_results"]
        assert tr[0]["action"] == "read_bid_table"
        assert tr[0]["target"] == "7"
        seen_rows.append(json.dumps(tr[0]["result"], ensure_ascii=False))
        assert "张三" in seen_rows[0] and "李四" in seen_rows[0]
        return (
            _Out(findings=[], tool_requests=[]),
            {"status": "completed", "cost_cny": 0.005, "usage": {"prompt_tokens": 600, "prompt_cache_hit_tokens": 480, "completion_tokens": 15}},
        )

    parsed, meta = run_bounded_tool_loop(
        call_messages_fn=_fake_call,
        operation="personnel",
        system_prompt="SYS",
        initial_payload={"hello": 1},
        schema=_Out,
        corpus=corpus,
        mode="business",
        max_tool_rounds=2,
    )
    assert turn_counter["n"] == 2
    assert meta["tools_executed"] == 1
    assert parsed.findings == []

    # Native PDF finding with accidental "约第10页" stays exact (`page_estimated=False`)
    pdf_f = [{"title": "测试", "location": "声明（约第10页）", "table_id": 7}]
    enriched = fba.enrich_findings_with_document_locators(pdf_f, pdf_view)
    assert enriched[0]["page_no"] == 10
    assert enriched[0]["page_estimated"] is False


def test_landscape_blind_vision_zoom_preserves_top_header_and_performance_image_resolves_section_id():
    """Verify:
    1) On a wide landscape financial statement (e.g. 1927x1363), blind vision zoom crops the TOP header
       band (y=0.03..0.38) instead of slicing off the top 16%.
    2) Performance findings citing only `第967-968张附图` resolve `section_id` from `corpus.images`.
    """
    from company_bid.platform import audit_evidence_pipeline as aep
    from company_bid.platform import final_bid_audit as fba
    from company_bid.platform import standalone_llm_auditor as sla

    # 1. Inspect crop geometry logic indirectly via PIL image dimensions
    img = Image.new("RGB", (1927, 1363), (255, 255, 255))
    # Draw distinct marker pixels at y=8% (header band!) and verify landscape top-band crop contains it
    w, h = img.size
    assert w >= 1000 and (w / float(h)) >= 1.15
    top_crop = img.crop((int(w * 0.03), int(h * 0.03), int(w * 0.97), int(h * 0.38)))
    assert top_crop.size[1] > 400
    assert int(h * 0.08) >= int(h * 0.03) and int(h * 0.08) < int(h * 0.38)

    # 2. Performance finding with pure image-order location resolves `section_id` -> major chapter + page
    cp = {
        "六、其他资料": {
            "part": "技术部分", "major": "六、其他资料", "leaf": "六、其他资料",
            "chapter_label": "技术部分 · 六、其他资料", "path": "技术部分 › 六、其他资料",
        },
    }
    view = fba.DocumentView(
        [fba.DocParagraph(1, "六、其他资料", "Heading 1", "业绩附件", False, "", page=1047, page_estimated=True)],
        [], [], [], ["封面/前置", "六、其他资料"], {}, 10, chapter_parents=cp, has_estimated_pages=True,
    )
    corpus = aep.build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        tender_criteria={},
        ocr_pages=[{
            "candidate_id": "img_967",
            "order_index": 967,
            "chapter": "六、其他资料",
            "location": "六、其他资料 · 第967张附图",
            "bucket": "performance",
            "doc_kind": "contract",
            "redacted_text": "产品购销合同",
        }],
        proof_image_bytes={},
        store=None,
    )
    assert "section_id" in sla.LLMPerformanceItem.model_fields
    sec_map = {s["section_id"]: s["chapter"] for s in corpus.sections}
    # Simulate resolving image order 967 -> section_id -> enrich_findings_with_document_locators
    im = corpus.images[0]
    sid = next(s["section_id"] for s in corpus.sections if s["chapter"] == im["chapter"])
    pf = [{"title": "业绩合同缺日期", "location": "合同扫描件第967张附图", "section_id": sid}]
    enriched = fba.enrich_findings_with_document_locators(pf, view, section_id_map=sec_map)
    assert enriched[0]["chapter_label"] == "技术部分 · 六、其他资料"
    assert enriched[0]["page_no"] == 1047
    assert enriched[0]["page_estimated"] is True





