"""Unit & integration tests for local itemized-pricing extraction, AES-256-GCM vault,
redaction (tables, cross-page schedules, native e-VAT invoices, prose), bid-page exclusion,
and two-tier audited LLM queries.
"""

from __future__ import annotations

from pathlib import Path
import pytest

from company_bid.platform import archive_batch_enricher as enricher
from company_bid.platform import intranet_paddle_ocr as intranet_ocr
from company_bid.platform import protected_pricing as pp


# ---------------------------------------------------------------------------
# 1. AES-256-GCM Vault & Integrity Tests
# ---------------------------------------------------------------------------

def test_encrypt_decrypt_roundtrip_and_tamper_detection(tmp_path: Path):
    payload = {
        "schema": "bid.protected-pricing.v1",
        "entity_id": "library-group-performance_contract-demo",
        "source_pages": [2, 3],
        "items": [
            {"source": "contract_table", "item_name": "固态去耦合器", "quantity": 2, "unit_price": 3800.0, "line_total": 7600.0, "price_unit": "元"},
        ],
    }
    sealed = pp.encrypt_pricing_payload(payload, store_root=tmp_path)
    # Plaintext secrets must not appear in ciphertext
    assert "3800" not in sealed["ciphertext_b64"]
    assert "固态去耦合器" not in sealed["ciphertext_b64"]
    assert sealed["item_count"] == 1
    assert sealed["has_unit_prices"] is True
    assert (tmp_path / ".secrets" / "pricing-master-v1.key").is_file()

    restored = pp.decrypt_pricing_payload(sealed, store_root=tmp_path)
    assert restored == payload

    # Tampered ciphertext must fail authentication
    tampered = {**sealed, "ciphertext_b64": "AAAA" + sealed["ciphertext_b64"][4:]}
    with pytest.raises(pp.ProtectedPricingError):
        pp.decrypt_pricing_payload(tampered, store_root=tmp_path)


# ---------------------------------------------------------------------------
# 2. Markdown Tables (Standard, Multi-Row Header, Rowspan Shift, Cross-Page)
# ---------------------------------------------------------------------------

def test_cross_page_contract_table_extraction_and_redaction():
    page2 = """## 1 合同标的
| 序号 | 物资名称 | 规格型号 及材质 | 单 位 | 数 量 | 技术要求 | 执行标准 | 税价 （元） | 含总 （元） | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 电压开关型电涌保护器 | 带防爆接线箱 | 套 | 4 | 详见规格书 |  | 4200 | 16800 | 设备 |
| 2 | 固态去耦合器 | (±2V) | 套 | 2 | 详见规格书 |  | 3800 | 7600 | 设备 |
"""
    page3 = """| 5 | 预包装高硅铸铁阳极 | 石油焦炭 | 支 | 35 | 详见规格书 |  | 1700 | 59500 | 区域阴极保护 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 6 | 长效硫酸铜参比电极 | 带PE测试管 | 支 | 8 | 详见规格书 |  | 600 | 4800 | 区域阴极保护 |
| 不含税总价：101504.42元 合计 |  |  | 合计 |  |  |  |  |  |  |
| 含税总价：114700.00元 |  |  |  |  |  |  |  |  |  |
"""
    res = pp.extract_and_redact_pages([
        {"document_id": "doc1", "filename": "c.pdf", "page_no": 2, "text": page2},
        {"document_id": "doc1", "filename": "c.pdf", "page_no": 3, "text": page3},
    ])
    assert len(res["items"]) == 4
    assert [it["unit_price"] for it in res["items"]] == [4200.0, 3800.0, 1700.0, 600.0]
    assert [it["line_total"] for it in res["items"]] == [16800.0, 7600.0, 59500.0, 4800.0]

    red2 = res["redacted_by_key"][("doc1", 2)]
    red3 = res["redacted_by_key"][("doc1", 3)]
    for forbidden in ("4200", "16800", "3800", "7600"):
        assert forbidden not in red2
    for forbidden in ("1700", "59500", "600", "4800"):
        assert forbidden not in red3
    # Non-sensitive specs, qty, and grand totals MUST survive
    assert "电压开关型电涌保护器" in red2
    assert "预包装高硅铸铁阳极" in red3
    assert "101504.42" in red3
    assert "114700.00" in red3


def test_merged_header_and_rowspan_shifted_table_wan_units():
    table_text = """报价明细表

| 序号 | 项目名称 | 分项名称 | 数量 （处） | 价格（万元） |  | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| 单价 | 总价 |  |  |  |  |  |
| 1 | 外加电流保护系统 | 外加电流保护系统（3支） | 3 | 21.5 | 64.5 |  |
| 外加电流保护系统（5支） | 1 | 22.5 | 22.5 | 城焦线 |  |  |
| 2 | 智能检终端 | 智能检测终端：旧桩更换 | 33 | 1.05 | 34.65 | 旧桩更换 |
| 智能检测终端：新增终端 | 17 | 1.25 | 21.25 | 新增终端 |  |  |
| 智能检测终端（含ER） | 2 | 1.8 | 3.6 | / |  |  |
| 3 | 交/直流排流措施 | 交/直流干扰排流治理 | 2 | 8.5 | 17 |  |
| 4 | 胶州门站恒电位仪 | 胶州门站智能恒电位仪更换 | 1 | 6 | 6 |  |
| 5 | 合计 |  |  |  | 169.5 |  |
"""
    red, items, cnt, _ = pp.redact_itemized_pricing_text(table_text, document_id="d", filename="c.pdf", page_no=6)
    assert len(items) == 7
    assert cnt == 7
    assert round(sum(it["line_total_wan"] for it in items), 2) == 169.5
    assert all(it["price_unit"] == "万元" for it in items)
    for forbidden in ("21.5", "64.5", "22.5", "1.05", "34.65", "1.25", "21.25", "1.8", "3.6", "8.5"):
        assert forbidden not in red
    # Grand total row MUST remain intact
    assert "169.5" in red
    assert "智能检测终端：新增终端" in red


def test_non_pricing_tables_are_untouched():
    personnel_tbl = """| 序号 | 姓名 | 专业分工 | 专业职称 | 工龄 |
| --- | --- | --- | --- | --- |
| 1 | 王力志 | 项目经理 | 中级工程师 | 13 |
| 2 | 高桂飞 | 技术负责人 | 高级工程师 | 13 |
"""
    red, items, cnt, _ = pp.redact_itemized_pricing_text(personnel_tbl)
    assert items == []
    assert cnt == 0
    assert red == personnel_tbl


# ---------------------------------------------------------------------------
# 3. Native e-VAT Invoice & Inline Prose Redaction
# ---------------------------------------------------------------------------

def test_native_vat_invoice_glued_and_spaced_digits():
    inv_glued = """电子发票（增值税专用发票） 发票号码：26922000001246892836
¥101504.43 ¥13195.57
壹拾壹万肆仟柒佰圆整 ¥114700.00
*配电控制设备*电压开关型电涌保护器
带防爆接线箱 13%套 14867.26 1932.743716.814159292044
*金属制品*非预包装高硅铸铁阳极
13%支 21238.94 2761.06707.96460176991230
"""
    red, items, cnt, _ = pp.redact_itemized_pricing_text(inv_glued)
    assert cnt == 2
    assert len(items) == 2
    assert items[0]["quantity"] == 4.0
    assert abs(items[0]["unit_price"] - 3716.814159) < 0.01
    assert items[0]["line_total"] == 16800.0
    assert items[1]["quantity"] == 30.0
    assert items[1]["line_total"] == 24000.0
    assert "3716.81" not in red
    assert "14867.26" not in red
    assert "707.96" not in red
    # Invoice grand totals preserved
    assert "¥101504.43 ¥13195.57" in red
    assert "¥114700.00" in red

    inv_spaced = """电子发票（增值税专用发票）
¥5 4 8 . 6 7 ¥7 1 . 3 3
陆佰 贰拾圆整 ¥6 2 0 . 0 0
* 有色金属压延材* 参比电极
P VC 1 3 %个 4 4 2 . 4 8 5 7 . 5 24 4 2 . 4 7 7 8 7 6 1 0 6 1 9 51
"""
    red2, items2, cnt2, _ = pp.redact_itemized_pricing_text(inv_spaced)
    assert cnt2 == 1
    assert items2[0]["line_total"] == 500.0
    assert "442.48" not in red2
    assert "¥6 2 0 . 0 0" in red2

    # Format A: pypdfium2 visual left-to-right order (`unit qty unit_price amount rate% tax`)
    inv_visual = """电子发票（增值税专用发票）
¥15044.25 ¥1955.75
壹万柒仟圆整 ¥17000.00
*工业仪表*智能测试桩
YH-DCW 套 2 7522.12389380531 15044.25 13% 1955.75
"""
    red3, items3, cnt3, _ = pp.redact_itemized_pricing_text(inv_visual)
    assert cnt3 == 1
    assert items3[0]["quantity"] == 2.0
    assert abs(items3[0]["unit_price"] - 7522.123894) < 0.01
    assert items3[0]["line_total"] == 17000.0
    assert "7522.12" not in red3
    assert "15044.25 13%" not in red3
    assert "¥17000.00" in red3
    assert "YH-DCW 套 2 [已加密-分项报价] 13%" in red3


def test_award_notice_table_does_not_double_count_contract_table():
    contract_page = """报价明细表
| 序号 | 项目名称 | 分项名称 | 数量 | 价格（万元） |  | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| 单价 | 总价 |  |  |  |  |  |
| 1 | 胶州门站 | 胶州门站恒电位仪 | 1 | 6 | 6 |  |
"""
    award_page = """## 中标通知书
| 序号 | 项目名称 | 分项名称 | 数量 | 中标价（万元） |  | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| 单项价格 | 小计 |  |  |  |  |  |
| 1 | 胶州门站 | 胶州门站恒电位仪 | 1 | 6 | 6 |  |
"""
    res = pp.extract_and_redact_pages([
        {"document_id": "d-contract", "filename": "合同扫描件.pdf", "page_no": 3, "text": contract_page},
        {"document_id": "d-award", "filename": "中标通知书.pdf", "page_no": 1, "text": award_page},
    ])
    assert len(res["items"]) == 2
    assert {it["source"] for it in res["items"]} == {"contract_table", "award_notice_table"}
    canon, src = pp._select_canonical_items(res["items"])
    assert src == "contract_table"
    assert len(canon) == 1
    assert canon[0]["line_total_wan"] == 6.0


def test_inline_prose_unit_price_redacted_but_penalties_and_grand_totals_preserved():
    prose = (
        "签约合同价款为：人民币（大写）：壹佰陆拾玖万伍仟元整（￥1695000.00元）。\n"
        "阴保电缆YJV1*10mm2 200米,单价15元/米,总价3000元。\n"
        "高空作业未设安全网的，视情节处以违约金1000～2000元/次。\n"
    )
    red, counts = intranet_ocr.redact_sensitive_text_for_llm(prose)
    assert counts["itemized_prices"] >= 1
    assert "1695000.00" in red
    assert "15元/米" not in red
    assert "3000元" not in red
    assert "违约金1000～2000元/次" in red

    cleaned = pp.sanitize_sub_item_summary("阴保电缆YJV1*10mm2 200米,单价15元/米,总价3000元。")
    assert "15元" not in cleaned
    assert "3000元" not in cleaned
    assert "阴保电缆YJV1*10mm2 200米" in cleaned


# ---------------------------------------------------------------------------
# 4. Page-Role Exclusion & Sub-Item Verification Policy
# ---------------------------------------------------------------------------

def test_pricing_sheet_excluded_from_default_bid_selection_pages():
    page_texts = [
        {"document_id": "d1", "filename": "c.pdf", "page_no": 1, "total_doc_pages": 4, "text": "合同封面", "pre_role": "合同封面"},
        {"document_id": "d1", "filename": "c.pdf", "page_no": 2, "total_doc_pages": 4, "text": "分项报价清单", "pre_role": "分项报价清单"},
        {"document_id": "d1", "filename": "c.pdf", "page_no": 4, "total_doc_pages": 4, "text": "合同签章页", "pre_role": "合同签章页", "has_red_seal": True},
    ]
    verified_kp = [
        {"document_id": "d1", "page_no": 1, "page_role": "合同封面"},
        {"document_id": "d1", "page_no": 2, "page_role": "分项报价清单"},
        {"document_id": "d1", "page_no": 4, "page_role": "合同签章页"},
    ]
    merged = enricher.merge_two_stage_page_roles(page_texts, verified_kp, llm_refined=True)
    # Still classified on archive_pages for intranet browsing
    assert merged["all_page_roles"][("d1", 2)] == "分项报价清单"
    # Excluded from default selection.pages so it is never auto-attached to a bid
    assert merged["core_key_pages_by_doc"]["d1"] == [1, 4]


def test_verify_enrichment_strips_sub_item_prices():
    extracted = enricher.ContractEnrichmentOutput(
        contract_code="HT-26-08",
        project_title="阴保采集仪采购合同",
        client_name="示例业主有限公司",
        contract_amount_wan=7.56,
        service_scope="智能采集仪及阴保电缆，单价15元/米，总价3000元",
        sub_items=[
            enricher.ExtractedSubItem(
                discipline_tag="阴极保护",
                title_or_summary="阴保电缆YJV1*10mm2 200米,单价15元/米,总价3000元。",
                amount_wan=0.3,
                source_pages=[1],
                source_quote="阴保电缆YJV1*10mm2 200米,单价15元/米,总价3000元",
            )
        ],
    )
    src = "合同编号 HT-26-08 示例业主有限公司 合同总价75600元 阴保电缆YJV1*10mm2 200米,单价15元/米,总价3000元"
    verified = enricher.verify_enrichment_against_text(extracted, src, valid_doc_pages={"d1": 2})
    assert verified["verified_facts"]["contract_amount_wan"] == 7.56
    assert "15元" not in verified["verified_facts"]["service_scope"]
    assert len(verified["verified_sub_items"]) == 1
    assert verified["verified_sub_items"][0]["amount_wan"] is None
    assert "15元" not in verified["verified_sub_items"][0]["title_or_summary"]
    assert "3000元" not in verified["verified_sub_items"][0]["title_or_summary"]


# ---------------------------------------------------------------------------
# 5. Two-Tier Audited LLM Query Tests (In-Memory Fake PG Connection)
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, entity: dict):
        self.entity = entity
        self.vault: dict[str, dict] = {}
        self.audits: list[dict] = []

    def execute(self, sql: str, params=()):
        q = " ".join(sql.split()).upper()
        if q.startswith("INSERT INTO CONTRACT_PROTECTED_PRICING"):
            eid, kid, nonce, ct, sha, cnt, pages, has_up, has_inv = params
            self.vault[eid] = {
                "entity_id": eid,
                "key_id": kid,
                "nonce_b64": nonce,
                "ciphertext_b64": ct,
                "payload_sha256": sha,
                "item_count": cnt,
                "source_pages": list(pages),
                "has_unit_prices": has_up,
                "has_invoice_lines": has_inv,
            }
            return _FakeCursor()
        if q.startswith("DELETE FROM CONTRACT_PROTECTED_PRICING"):
            self.vault.pop(params[0], None)
            return _FakeCursor()
        if q.startswith("INSERT INTO PROTECTED_PRICING_ACCESS_AUDIT"):
            self.audits.append({
                "actor_id": params[0],
                "channel": params[1],
                "context_id": params[2],
                "entity_id": params[3],
                "access_tier": params[4],
                "authorized": params[5],
                "reason": params[6],
            })
            return _FakeCursor()
        if "FROM ARCHIVE_ENTITIES" in q:
            if params[0] in {self.entity["entity_id"], self.entity["group_key"]}:
                return _FakeCursor(self.entity)
            return _FakeCursor(None)
        if "FROM CONTRACT_PROTECTED_PRICING" in q:
            return _FakeCursor(self.vault.get(params[0]))
        raise AssertionError(f"Unexpected SQL: {sql}")


def test_two_tier_protected_pricing_queries_and_audit(tmp_path: Path):
    entity = {
        "entity_id": "library-group-performance_contract-ht2647",
        "group_key": "ht2647",
        "category": "performance_contract",
        "title": "高压、次高压燃气管道阴极保护项目",
        "contract_code": "HT-26-47",
        "amount_wan": 169.5,
    }
    conn = _FakeConn(entity)
    items = [
        {"source": "contract_table", "page_no": 6, "item_name": "智能检测终端：旧桩更换", "spec": "", "unit": "处", "quantity": 33.0, "unit_price": 1.05, "line_total": 34.65, "price_unit": "万元", "line_total_wan": 34.65, "remark": "旧桩更换"},
        {"source": "contract_table", "page_no": 6, "item_name": "智能检测终端：新增终端", "spec": "", "unit": "处", "quantity": 17.0, "unit_price": 1.25, "line_total": 21.25, "price_unit": "万元", "line_total_wan": 21.25, "remark": "新增终端"},
        {"source": "contract_table", "page_no": 6, "item_name": "智能检测终端（含ER）", "spec": "", "unit": "处", "quantity": 2.0, "unit_price": 1.8, "line_total": 3.6, "price_unit": "万元", "line_total_wan": 3.6, "remark": ""},
        {"source": "contract_table", "page_no": 6, "item_name": "胶州门站智能恒电位仪更换", "spec": "", "unit": "处", "quantity": 1.0, "unit_price": 6.0, "line_total": 6.0, "price_unit": "万元", "line_total_wan": 6.0, "remark": ""},
    ]
    pp.upsert_protected_pricing(conn, entity["entity_id"], items=items, source_pages=[6], store_root=tmp_path)

    # Tier 1 multi-item check: passes >= 50万, returns aggregated category subtotal, ZERO unit prices
    t1_multi = pp.query_protected_pricing_check(
        conn,
        group_key="ht2647",
        keywords=["智能检测终端"],
        min_amount_wan=50.0,
        actor_id="u1",
        channel="bid_harness",
        context_id="run-1",
        reason="招标要求智能终端分项金额>=50万元",
        store_root=tmp_path,
    )
    assert t1_multi["found"] is True
    assert t1_multi["unit_prices_disclosed"] is False
    assert t1_multi["matched_item_count"] == 3
    assert t1_multi["meets_threshold"] is True
    assert t1_multi["matched_category_subtotal_wan"] == 59.5
    assert all("unit_price" not in it and "line_total" not in it for it in t1_multi["matched_items"])

    # Tier 1 single-item check: threshold works, exact subtotal withheld to prevent qty-division attack
    t1_single = pp.query_protected_pricing_check(
        conn,
        group_key="ht2647",
        keywords=["胶州门站"],
        min_amount_wan=5.0,
        actor_id="u1",
        channel="archive_assistant",
        context_id="thread-1",
        store_root=tmp_path,
    )
    assert t1_single["matched_item_count"] == 1
    assert t1_single["meets_threshold"] is True
    assert t1_single["matched_category_subtotal_wan"] is None
    assert t1_single["subtotal_withheld_reason"]

    # Tier 2 unauthorized: strictly denied + audited
    t2_denied = pp.read_protected_pricing_detail(
        conn,
        group_key="ht2647",
        authorized=False,
        actor_id="u1",
        channel="archive_assistant",
        context_id="thread-1",
        reason="查看单价",
        store_root=tmp_path,
    )
    assert t2_denied["authorized"] is False
    assert "items" not in t2_denied

    # Tier 2 authorized: returns full decrypted detail + audited
    t2_ok = pp.read_protected_pricing_detail(
        conn,
        group_key="ht2647",
        authorized=True,
        actor_id="u1",
        channel="archive_assistant",
        context_id="thread-1",
        reason="经办人授权核对历史投标单价",
        store_root=tmp_path,
    )
    assert t2_ok["authorized"] is True
    assert len(t2_ok["items"]) == 4
    assert t2_ok["items"][0]["unit_price"] == 1.05

    # Verify all 4 access attempts were logged in audit table
    assert len(conn.audits) == 4
    assert [a["access_tier"] for a in conn.audits] == [
        "threshold_check", "threshold_check", "plaintext_detail", "plaintext_detail"
    ]
    assert [a["authorized"] for a in conn.audits] == [True, True, False, True]


def test_bid_harness_knowledge_tool_specs_and_ocr_redaction():
    import knowledge
    from company_bid.platform.archive_assistant_tool_schema import CheckProtectedPricing

    specs = {s["name"]: s for s in knowledge.tool_specs()}
    assert "bid_company_check_protected_pricing" in specs
    assert "bid_company_read_protected_pricing_detail" in specs
    check_schema = specs["bid_company_check_protected_pricing"]["inputSchema"]
    assert check_schema["additionalProperties"] is False
    assert {"item_indices", "items_offset", "items_limit"} <= set(check_schema["properties"])
    assert specs["bid_company_read_protected_pricing_detail"]["inputSchema"]["additionalProperties"] is False

    # Archive assistant Pydantic schema also accepts the two-step pagination & index parameters
    parsed = CheckProtectedPricing(
        group_key="ht2647",
        item_indices=[1, 2, 5],
        min_amount_wan=50.0,
        items_offset=0,
        items_limit=50,
        reason="语义对齐后按行号汇总",
    )
    assert parsed.item_indices == [1, 2, 5]
    assert parsed.items_limit == 50

    # Company OCR evidence view redacts itemized prices by default while preserving grand total
    raw_row = {
        "locator": "full_image",
        "image_sha256": "a" * 64,
        "text": (
            "| 序号 | 物资名称 | 数量 | 单价 | 总价 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| 1 | 固态去耦合器 | 2 | 3800 | 7600 |\n"
            "| 合计 | | | | 114700 |\n"
        ),
    }
    redacted_view = knowledge.Knowledge._ocr_text(raw_row, 0, 6000, redact_pricing=True)
    assert "3800" not in redacted_view["text"]
    assert "7600" not in redacted_view["text"]
    assert "114700" in redacted_view["text"]
    assert redacted_view["pricing_redacted_count"] == 1


def test_protected_pricing_two_step_semantic_alignment_and_validation(tmp_path: Path):
    entity = {
        "entity_id": "library-group-performance_contract-ht-align",
        "group_key": "ht-align",
        "category": "performance_contract",
        "title": "燃气管网综合改造工程合同",
        "contract_code": "HT-26-88",
        "amount_wan": 110.0,
    }
    conn = _FakeConn(entity)
    # None of these items literally contain "阴极保护", simulating terminology mismatch with tender text.
    items = [
        {"source": "contract_table", "page_no": 4, "item_name": "外加电流保护系统（3支）", "spec": "深井阳极", "unit": "处", "quantity": 3.0, "unit_price": 21.5, "line_total": 64.5, "price_unit": "万元", "line_total_wan": 64.5, "remark": "城焦线，单价21.5万元/处"},
        {"source": "contract_table", "page_no": 4, "item_name": "外加电流保护系统（5支）", "spec": "深井阳极", "unit": "处", "quantity": 1.0, "unit_price": 22.5, "line_total": 22.5, "price_unit": "万元", "line_total_wan": 22.5, "remark": "南线"},
        {"source": "contract_table", "page_no": 5, "item_name": "胶州门站智能恒电位仪更换", "spec": "50A/50V", "unit": "台", "quantity": 1.0, "unit_price": 6.0, "line_total": 6.0, "price_unit": "万元", "line_total_wan": 6.0, "remark": "站场设备"},
        {"source": "contract_table", "page_no": 5, "item_name": "交/直流干扰排流治理", "spec": "固态去耦合", "unit": "处", "quantity": 2.0, "unit_price": 8.5, "line_total": 17.0, "price_unit": "万元", "line_total_wan": 17.0, "remark": "杂散电流治理"},
    ]
    pp.upsert_protected_pricing(conn, entity["entity_id"], items=items, source_pages=[4, 5], store_root=tmp_path)

    # Step 1: literal keyword misses -> automatically returns price-free catalog_preview with 1-based item_index
    miss = pp.query_protected_pricing_check(
        conn,
        group_key="ht-align",
        keywords=["阴极保护"],
        min_amount_wan=80.0,
        actor_id="u1",
        channel="bid_harness",
        context_id="run-align",
        reason="核验阴极保护分项是否>=80万元",
        store_root=tmp_path,
    )
    assert miss["selection_mode"] == "keywords"
    assert miss["matched_item_count"] == 0
    assert miss["meets_threshold"] is None
    assert miss["unit_prices_disclosed"] is False
    assert "catalog_preview" in miss
    assert [it["item_index"] for it in miss["catalog_preview"]] == [1, 2, 3, 4]
    assert "21.5" not in miss["catalog_preview"][0]["remark"]
    assert "城焦线" in miss["catalog_preview"][0]["remark"]
    assert all("unit_price" not in it and "line_total" not in it for it in miss["catalog_preview"])
    assert "item_indices" in miss["next_step_hint"]

    # Step 2: model aligns items 1, 2, 3 semantically and queries exact item_indices (deduplicates repeated index 2)
    aligned = pp.query_protected_pricing_check(
        conn,
        group_key="ht-align",
        item_indices=[1, 2, 3, 2],
        min_amount_wan=80.0,
        actor_id="u1",
        channel="bid_harness",
        context_id="run-align",
        reason="语义对齐外加电流系统与恒电位仪对应阴极保护专业",
        store_root=tmp_path,
    )
    assert aligned["selection_mode"] == "item_indices"
    assert aligned["matched_item_count"] == 3
    assert [it["item_index"] for it in aligned["matched_items"]] == [1, 2, 3]
    assert aligned["meets_threshold"] is True
    assert aligned["matched_category_subtotal_wan"] == 93.0
    assert aligned["unit_prices_disclosed"] is False

    # Single-item index selection still withholds subtotal to block qty-division attack
    single_idx = pp.query_protected_pricing_check(
        conn,
        group_key="ht-align",
        item_indices=[3],
        min_amount_wan=5.0,
        actor_id="u1",
        channel="bid_harness",
        context_id="run-align",
        store_root=tmp_path,
    )
    assert single_idx["matched_item_count"] == 1
    assert single_idx["meets_threshold"] is True
    assert single_idx["matched_category_subtotal_wan"] is None
    assert single_idx["subtotal_withheld_reason"]

    # Fail-closed when both keywords and item_indices are passed simultaneously
    both_err = pp.query_protected_pricing_check(
        conn,
        group_key="ht-align",
        keywords=["阳极"],
        item_indices=[1, 2],
        actor_id="u1",
        channel="bid_harness",
        context_id="run-align",
        store_root=tmp_path,
    )
    assert "error" in both_err
    assert "meets_threshold" not in both_err

    # Fail-closed when item_indices contains out-of-range or boolean values
    oob_err = pp.query_protected_pricing_check(
        conn,
        group_key="ht-align",
        item_indices=[1, 99],
        actor_id="u1",
        channel="bid_harness",
        context_id="run-align",
        store_root=tmp_path,
    )
    assert "error" in oob_err
    assert "99" in oob_err["error"]


def test_protected_pricing_catalog_pagination_over_large_schedule(tmp_path: Path):
    entity = {
        "entity_id": "library-group-performance_contract-ht-large",
        "group_key": "ht-large",
        "category": "performance_contract",
        "title": "大型综合设备供货合同",
        "contract_code": "HT-26-99",
        "amount_wan": 450.0,
    }
    conn = _FakeConn(entity)
    items = [
        {
            "source": "contract_table",
            "page_no": 1 + (i // 15),
            "item_name": f"专业设备项-{i}",
            "spec": f"DN{100 + i}",
            "unit": "台",
            "quantity": 2.0,
            "unit_price": 5.0,
            "line_total": 10.0,
            "price_unit": "万元",
            "line_total_wan": 10.0,
            "remark": "特殊专业" if i in {1, 35, 45} else "常规项",
        }
        for i in range(1, 46)
    ]
    pp.upsert_protected_pricing(conn, entity["entity_id"], items=items, source_pages=[1, 2, 3], store_root=tmp_path)

    # Page 1..3 of full price-free catalog (45 items, page size 20)
    p1 = pp.query_protected_pricing_check(
        conn, group_key="ht-large", items_offset=0, items_limit=20,
        actor_id="u1", channel="archive_assistant", context_id="t-large", store_root=tmp_path,
    )
    assert p1["selection_mode"] == "catalog_all"
    assert p1["total_item_count"] == 45
    assert [it["item_index"] for it in p1["matched_items"]] == list(range(1, 21))
    assert p1["next_items_offset"] == 20
    assert "next_step_hint" in p1

    p2 = pp.query_protected_pricing_check(
        conn, group_key="ht-large", items_offset=20, items_limit=20,
        actor_id="u1", channel="archive_assistant", context_id="t-large", store_root=tmp_path,
    )
    assert [it["item_index"] for it in p2["matched_items"]] == list(range(21, 41))
    assert p2["next_items_offset"] == 40

    p3 = pp.query_protected_pricing_check(
        conn, group_key="ht-large", items_offset=40, items_limit=20,
        actor_id="u1", channel="archive_assistant", context_id="t-large", store_root=tmp_path,
    )
    assert [it["item_index"] for it in p3["matched_items"]] == list(range(41, 46))
    assert p3["next_items_offset"] is None
    assert all("unit_price" not in it and "line_total" not in it for it in p3["matched_items"])

    # Sum across items discovered on pages 1, 2, and 3 via exact item_indices
    picked = pp.query_protected_pricing_check(
        conn, group_key="ht-large", item_indices=[1, 35, 45], min_amount_wan=25.0,
        actor_id="u1", channel="archive_assistant", context_id="t-large", store_root=tmp_path,
    )
    assert picked["matched_item_count"] == 3
    assert picked["meets_threshold"] is True
    assert picked["matched_category_subtotal_wan"] == 30.0
    assert [it["item_index"] for it in picked["matched_items"]] == [1, 35, 45]


