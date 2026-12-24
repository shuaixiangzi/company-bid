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
