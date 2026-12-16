from datetime import date
from io import BytesIO
import zipfile

from company_bid.platform.bid_proof_auditor import (
    _extract_deadline_parts,
    _normalize_bid_deadline_time,
    extract_tender_bundle_criteria,
)
from company_bid.platform.tender_unpack import (
    _deterministic_fallback_unpack,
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
