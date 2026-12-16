from datetime import date
from io import BytesIO
from unittest.mock import patch
import zipfile

from company_bid.platform.bid_proof_auditor import (
    _extract_deadline_parts,
    _normalize_bid_deadline_time,
    extract_tender_bundle_criteria,
)
from company_bid.platform.tender_unpack import (
    TenderUnpackLLMOutput,
    _deterministic_fallback_unpack,
    _enrich_unpack_with_llm,
    _llm_deadline_time_grounded,
    export_tender_unpack_xlsx,
)


def test_deadline_time_chinese_date_and_hhmm():
    dt, tm = _extract_deadline_parts("投标截止时间（开标时间）：2025年6月18日9时30分")
    assert dt == date(2025, 6, 18)
    assert tm == "09:30"

    dt2, tm2 = _extract_deadline_parts("响应文件递交截止时间：2025/6/20 14:05")
    assert dt2 == date(2025, 6, 20)
    assert tm2 == "14:05"


def test_deadline_time_not_guessed_and_bond_deadline_excluded():
    dt, tm = _extract_deadline_parts("开标时间：2025年6月18日")
    assert dt == date(2025, 6, 18)
    assert tm is None

    dt, tm = _extract_deadline_parts("投标保证金递交截止时间：2025年6月17日17:00")
    assert dt is None
    assert tm is None

    text = (
        "投标保证金截止时间：2025年6月17日 17:00\n"
        "投标截止时间：2025年6月18日 9:30"
    )
    dt, tm = _extract_deadline_parts(text)
    assert dt == date(2025, 6, 18)
    assert tm == "09:30"


def test_deadline_prefers_explicit_deadline_over_opening_time():
    dt, tm = _extract_deadline_parts(
        "开标时间：2026年12月31日 10:00；投标截止时间：2026年12月30日 09:30"
    )
    assert dt == date(2026, 12, 30)
    assert tm == "09:30"

    text = (
        "开标时间：2026年12月31日 10:00\n"
        "投标截止时间：2026年12月30日 09:30"
    )
    dt, tm = _extract_deadline_parts(text)
    assert dt == date(2026, 12, 30)
    assert tm == "09:30"

    dt, tm = _extract_deadline_parts("开标时间：2026年12月31日 10:00")
    assert dt == date(2026, 12, 31)
    assert tm == "10:00"


def test_long_bond_deadline_does_not_shadow_bid_deadline():
    text = (
        "投标保证金（须从基本账户转出并注明项目名称）递交截止时间：2026年12月29日 17:00\n"
        "投标截止时间：2026年12月30日 09:30"
    )
    dt, tm = _extract_deadline_parts(text)
    assert dt == date(2026, 12, 30)
    assert tm == "09:30"

    bond_text = (
        "投标保函（须由基本账户开户行出具并注明项目名称）递交截止时间：2026年12月29日 17:00\n"
        "投标截止时间：2026年12月30日 09:30"
    )
    dt, tm = _extract_deadline_parts(bond_text)
    assert dt == date(2026, 12, 30)
    assert tm == "09:30"


def test_bundle_criteria_addendum_overrides_time():
    main = "投标截止时间：2025年6月18日 09:30\n".encode("utf-8")
    addendum = "投标截止时间（开标时间）变更为：2025年6月20日 14:05\n".encode("utf-8")
    criteria = extract_tender_bundle_criteria(
        [("招标文件.txt", main), ("补遗.txt", addendum)],
        run_ocr=False,
    )
    assert criteria["bid_deadline"] == "2025-06-20"
    assert criteria["bid_deadline_time"] == "14:05"

    addendum2 = "投标截止时间变更为：2025年6月21日\n".encode("utf-8")
    criteria2 = extract_tender_bundle_criteria(
        [("招标文件.txt", main), ("补遗.txt", addendum2)],
        run_ocr=False,
    )
    assert criteria2["bid_deadline"] == "2025-06-21"
    assert criteria2["bid_deadline_time"] is None


def test_offline_unpack_and_xlsx_display_time():
    base = {
        "project_name": "测试项目",
        "bid_deadline": "2025-06-20",
        "bid_deadline_time": "14:05",
        "announcement_date": "2025-06-01",
    }
    res = _deterministic_fallback_unpack(base, "招标文件正文")
    assert res["key_facts"]["bid_deadline"] == "2025-06-20"
    assert res["key_facts"]["bid_deadline_time"] == "14:05"

    xlsx = export_tender_unpack_xlsx({"title": "测试项目", "result": res})
    with zipfile.ZipFile(BytesIO(xlsx)) as zf:
        xml_text = "\n".join(
            zf.read(name).decode("utf-8", errors="ignore")
            for name in zf.namelist()
            if name.endswith(".xml")
        )
    assert "2025-06-20 14:05" in xml_text


def test_normalize_deadline_time_rejects_inferred_time():
    assert _normalize_bid_deadline_time("9时30分") == "09:30"
    assert _normalize_bid_deadline_time("09:30") == "09:30"
    assert _normalize_bid_deadline_time("9时") is None
    assert _normalize_bid_deadline_time("保证金17:00") is None


def test_bundle_criteria_english_and_body_title_addendum_override_time():
    main = "投标截止时间：2025年6月18日 09:30\n".encode("utf-8")
    addendum = "投标截止时间（开标时间）变更为：2025年6月20日 14:30\n".encode("utf-8")
    criteria = extract_tender_bundle_criteria(
        [("招标文件.txt", main), ("tender_addendum.txt", addendum)],
        run_ocr=False,
    )
    assert criteria["bid_deadline"] == "2025-06-20"
    assert criteria["bid_deadline_time"] == "14:30"

    body_addendum = (
        "澄清补遗（第1号）\n"
        "投标截止时间（开标时间）变更为：2025年6月22日 15:00\n"
    ).encode("utf-8")
    criteria2 = extract_tender_bundle_criteria(
        [("招标文件.txt", main), ("附件1.txt", body_addendum)],
        run_ocr=False,
    )
    assert criteria2["bid_deadline"] == "2025-06-22"
    assert criteria2["bid_deadline_time"] == "15:00"


def test_llm_deadline_time_requires_same_line_target_date():
    text = (
        "投标截止时间：2025年6月18日 09:30\n"
        "投标截止时间变更为：2025年6月20日 14:30\n"
    )
    assert _llm_deadline_time_grounded(text, "14:30", "2025-06-20") is True
    assert _llm_deadline_time_grounded(text, "14:30", "2025-06-18") is False
    assert _llm_deadline_time_grounded(text, "09:30", "2025-06-20") is False
    assert _llm_deadline_time_grounded(
        "响应文件递交截止时间：2025/6/20 14:30", "14:30", "2025-06-20"
    ) is True
    assert _llm_deadline_time_grounded(
        "开标时间：2025-6-20 14:30", "14:30", "2025-06-20"
    ) is True


def test_enrich_keeps_llm_deadline_time_only_when_new_date_line_has_time():
    meta = {"model": "deepseek-flash", "cost_cny": 0.0, "duration_ms": 1}
    text_ok = (
        "招标文件\n"
        "投标截止时间：2025年6月18日 09:30\n"
        "补遗：投标截止时间变更为：2025年6月20日 14:30\n"
    )
    base_ok = extract_tender_bundle_criteria(
        [("招标文件.txt", text_ok.encode("utf-8"))], run_ocr=False
    )
    parsed_ok = TenderUnpackLLMOutput(bid_deadline="2025-06-20", bid_deadline_time="14:30")
    with patch(
        "company_bid.platform.tender_unpack._call_scoped_deepseek",
        return_value=(parsed_ok, meta),
    ):
        res_ok = _enrich_unpack_with_llm(text_ok, base_ok, store=object())
    assert res_ok["key_facts"]["bid_deadline"] == "2025-06-20"
    assert res_ok["key_facts"]["bid_deadline_time"] == "14:30"

    text_no_time = (
        "招标文件\n"
        "投标截止时间：2025年6月18日 09:30\n"
        "补遗：投标截止时间变更为：2025年6月20日\n"
    )
    base_no_time = extract_tender_bundle_criteria(
        [("招标文件.txt", text_no_time.encode("utf-8"))], run_ocr=False
    )
    parsed_no_time = TenderUnpackLLMOutput(bid_deadline="2025-06-20", bid_deadline_time="09:30")
    with patch(
        "company_bid.platform.tender_unpack._call_scoped_deepseek",
        return_value=(parsed_no_time, meta),
    ):
        res_no_time = _enrich_unpack_with_llm(text_no_time, base_no_time, store=object())
    assert res_no_time["key_facts"]["bid_deadline"] == "2025-06-20"
    assert res_no_time["key_facts"]["bid_deadline_time"] is None
