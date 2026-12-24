"""Normalized anti-hallucination evidence verifier and filename hint helpers for archive intake.

Every numeric amount, date, year, or text field proposed by a model during archive intake
must match the actual source text (native PDF text or authenticated OCR transcription) —
never solely inferred from unverified dates, arithmetic back-calculation, or filename guesses.
Filename hints are strictly separated from original-text-verified facts.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import unicodedata

_CN_DIGITS = {
    "零": 0, "〇": 0, "○": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "两": 2,
    "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6,
    "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_SMALL_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_EN_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_CN_MONEY_CHARS = "零〇一壹二贰两三叁四肆五伍六陆七柒八捌九玖十拾百佰千仟万亿"
_CN_MONEY_WRAP_RE = re.compile(
    rf"(?<=[{_CN_MONEY_CHARS}元圆角分])\s+(?=[{_CN_MONEY_CHARS}元圆角分整])"
)
_CN_MONEY_RE = re.compile(
    rf"([{_CN_MONEY_CHARS}]{{2,32}})[元圆]"
    r"(?:([零一壹二贰三叁四肆五伍六陆七柒八捌九玖])角)?"
    r"(?:[零〇]?([零一壹二贰三叁四肆五伍六陆七柒八捌九玖])分)?"
)
_NUM_AMOUNT_RE = re.compile(
    r"(?:[¥￥]|RMB\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,6}))?\s*(亿元|万元|万|元)?",
    re.I,
)
_EN_MONTH_PAT = "|".join(sorted(_EN_MONTHS, key=len, reverse=True))
_COMPACT_RE = re.compile(r"[\s_\-—–·:：,，。;；、()（）\[\]【】\"'“”‘’《》<>|]+")
_TRUTHY_STRINGS = frozenset({"是", "true", "yes"})
_FALSY_STRINGS = frozenset({"否", "false", "no"})

_NON_PERSON_TOKENS = frozenset({
    "人员", "社保", "历史", "毕业证", "毕业证书", "学位证", "学位证书", "职称证", "职称证书",
    "中级职称", "高级职称", "初级职称", "职业证书", "资格证书", "培训证书", "劳动合同",
    "社会保险", "参保证明", "参保明细", "缴费证明", "资料员", "施工员", "预算员", "质量员",
    "安全员", "技术员", "项目经理", "营业执照", "开户许可", "资质证书", "合同", "业绩",
    "附件", "扫描", "原件", "副本", "正面", "反面", "人员资质", "阴极保护",
})


def as_truthy_bool(value: object) -> bool:
    """Return True for boolean True or legacy Chinese/ASCII truthy strings ('是'/'true'/'yes')."""
    if value is True:
        return True
    if isinstance(value, str):
        return unicodedata.normalize("NFKC", value).strip().casefold() in _TRUTHY_STRINGS
    return False


def as_optional_bool(value: object) -> bool | None:
    """Normalize boolean or legacy '是'/'否' strings into bool | None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = unicodedata.normalize("NFKC", value).strip().casefold()
        if norm in _TRUTHY_STRINGS:
            return True
        if norm in _FALSY_STRINGS:
            return False
    return None


def compact_text(value: str | None) -> str:
    """Normalize text for punctuation- and whitespace-insensitive exact containment checks."""
    return _COMPACT_RE.sub("", unicodedata.normalize("NFKC", value or "")).casefold()


def _parse_cn_int_section(section: str) -> int:
    total = 0
    num = 0
    for ch in section:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            if num == 0 and unit == 10 and total == 0:
                num = 1
            total += num * unit
            num = 0
    return total + num


def parse_chinese_money_yuan(text: str) -> list[Decimal]:
    """Parse Chinese financial uppercase/lowercase currency expressions into yuan."""
    stitched = _CN_MONEY_WRAP_RE.sub("", text or "")
    results: list[Decimal] = []
    for match in _CN_MONEY_RE.finditer(stitched):
        body, jiao, fen = match.group(1), match.group(2), match.group(3)
        # Skip truncated line-wrap tail fragments starting with a large unit like `千零肆拾伍元`
        if body[0] in {"百", "佰", "千", "仟", "万", "亿"}:
            continue
        yi_parts = body.split("亿")
        if len(yi_parts) > 2:
            continue
        val = 0
        if len(yi_parts) == 2:
            val += _parse_cn_int_section(yi_parts[0]) * 100_000_000
            rem = yi_parts[1]
        else:
            rem = body
        wan_parts = rem.split("万")
        if len(wan_parts) > 2:
            continue
        if len(wan_parts) == 2:
            val += _parse_cn_int_section(wan_parts[0]) * 10_000 + _parse_cn_int_section(wan_parts[1])
        else:
            val += _parse_cn_int_section(rem)
        dec = Decimal(val)
        if jiao:
            dec += Decimal(_CN_DIGITS[jiao]) * Decimal("0.1")
        if fen:
            dec += Decimal(_CN_DIGITS[fen]) * Decimal("0.01")
        if dec > 0:
            results.append(dec)
    return results


def extract_amounts_wan(text: str) -> list[Decimal]:
    """Extract candidate monetary amounts normalized to 万元 (10,000 RMB) from source text."""
    norm = unicodedata.normalize("NFKC", text or "")
    out: list[Decimal] = []
    for match in _NUM_AMOUNT_RE.finditer(norm):
        raw_int = match.group(1).replace(",", "")
        if len(raw_int) > 16:
            continue
        raw = raw_int + (("." + match.group(2)) if match.group(2) else "")
        unit = (match.group(3) or "").lower()
        try:
            dec = Decimal(raw)
        except InvalidOperation:
            continue
        if not dec.is_finite() or dec <= 0:
            continue
        if unit == "亿元":
            out.append(dec * Decimal("10000"))
        elif unit in {"万元", "万"}:
            out.append(dec)
        elif unit == "元":
            out.append(dec / Decimal("10000"))
        else:
            # Bare numbers inside table cells whose header carries (元) or (万元)
            out.append(dec)
            if dec >= 100:
                out.append(dec / Decimal("10000"))
    for yuan in parse_chinese_money_yuan(norm):
        out.append(yuan / Decimal("10000"))
    return out


def verify_amount_wan(proposed: object, source_text: str) -> tuple[bool, str]:
    """Verify a proposed contract amount (in 万元) against original document text."""
    if isinstance(proposed, bool) or proposed is None or proposed == "":
        return False, "invalid_number"
    try:
        target = Decimal(str(proposed).strip())
    except InvalidOperation:
        return False, "invalid_number"
    if not target.is_finite() or target <= 0:
        return False, "non_positive"
    if not source_text or not source_text.strip():
        return False, "empty_source"
    for candidate in extract_amounts_wan(source_text):
        diff = abs(candidate - target)
        if diff <= Decimal("0.0001") or (
            candidate > 0 and diff / candidate <= Decimal("0.0005") and diff <= Decimal("0.01")
        ):
            return True, f"matched_normalized({candidate:.6f}w)"
    return False, "amount_not_found_in_source"


def extract_dates(text: str) -> set[str]:
    """Extract normalized ISO dates (YYYY-MM-DD and YYYY-MM) from Chinese/English/numeric source text."""
    norm = unicodedata.normalize("NFKC", text or "")
    found: set[str] = set()
    for y, m, d in re.findall(
        r"(?<!\d)((?:19|20)\d{2})\s*[-./年]\s*(1[0-2]|0?[1-9])\s*[-./月]\s*(3[01]|[12]\d|0?[1-9])(?!\d)",
        norm,
    ):
        try:
            found.add(date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            pass
    for y, m in re.findall(r"(?<!\d)((?:19|20)\d{2})\s*[-./年]\s*(1[0-2]|0?[1-9])(?!\d)\s*月?", norm):
        found.add(f"{int(y):04d}-{int(m):02d}")
    for cy, cm, cd in re.findall(
        r"([零〇○一二三四五六七八九]{4})年([一二三四五六七八九十]{1,2})月([一二三四五六七八九十]{1,3})日?",
        norm,
    ):
        y = int("".join(str(_CN_DIGITS[c]) for c in cy))
        m = _parse_cn_int_section(cm)
        d = _parse_cn_int_section(cd)
        try:
            found.add(date(y, m, d).isoformat())
        except ValueError:
            pass
    for mon, day, y in re.findall(
        rf"\b({_EN_MONTH_PAT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{{2}})\b",
        norm,
        re.I,
    ):
        try:
            found.add(date(int(y), _EN_MONTHS[mon.casefold()], int(day)).isoformat())
        except ValueError:
            pass
    for day, mon, y in re.findall(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_EN_MONTH_PAT})\.?,?\s+((?:19|20)\d{{2}})\b",
        norm,
        re.I,
    ):
        try:
            found.add(date(int(y), _EN_MONTHS[mon.casefold()], int(day)).isoformat())
        except ValueError:
            pass
    for mon, y in re.findall(rf"\b({_EN_MONTH_PAT})\.?,?\s+((?:19|20)\d{{2}})\b", norm, re.I):
        found.add(f"{int(y):04d}-{_EN_MONTHS[mon.casefold()]:02d}")
    return found


def verify_date(proposed: str | None, source_text: str) -> tuple[bool, str]:
    """Verify a proposed ISO date (YYYY-MM-DD or YYYY-MM) appears verbatim or normalized in source_text."""
    val = (proposed or "").strip()
    if not val or not source_text or not source_text.strip():
        return False, "empty_input"
    dates = extract_dates(source_text)
    if val in dates:
        return True, "exact_normalized_date"
    if re.fullmatch(r"\d{4}-\d{2}", val) and any(d.startswith(val) for d in dates):
        return True, "month_matched"
    return False, "date_not_found_in_source"


def verify_year(proposed: object, source_text: str) -> tuple[bool, str]:
    """Verify a 4-digit year appears directly or inside a normalized date in source_text."""
    if isinstance(proposed, bool) or proposed is None:
        return False, "invalid_year"
    raw = str(proposed).strip()
    if not re.fullmatch(r"(?:19|20)\d{2}|2100", raw):
        return False, "invalid_year"
    if not source_text or not source_text.strip():
        return False, "empty_source"
    norm = unicodedata.normalize("NFKC", source_text)
    if re.search(rf"(?<!\d){re.escape(raw)}(?!\d)", norm):
        return True, "year_in_source"
    if any(d.startswith(raw) for d in extract_dates(norm)):
        return True, "year_in_normalized_date"
    return False, "year_not_found_in_source"


def verify_text_value(value: str | None, source_text: str) -> bool:
    """Verify a short text fact is supported inside original source_text (ignoring punctuation/spaces)."""
    needle = compact_text(value)
    return bool(needle) and needle in compact_text(source_text)


def verify_quote(quote: str | None, source_text: str) -> bool:
    """Verify a model-supplied evidence quote (min 2 compacted chars) exists in source_text."""
    needle = compact_text(quote)
    return len(needle) >= 2 and needle in compact_text(source_text)


def infer_filename_hints(filename: str, category: str = "") -> dict[str, object]:
    """Extract zero-cost UNVERIFIED candidate metadata strictly from a filename.

    Callers MUST label these as `filename_hint` (pending human/original verification)
    and MUST NOT upgrade them into verified original facts automatically.
    """
    stem = unicodedata.normalize("NFKC", Path(filename or "").stem).strip()
    if not stem:
        return {}
    hints: dict[str, object] = {}
    parts = [p.strip() for p in re.split(r"[_\-\s·]+", stem) if p.strip()]
    if parts and re.fullmatch(r"[A-Za-z]?\d{1,3}", parts[0]):
        parts = parts[1:]

    # Validity date embedded in filename, e.g. 有效期2028-03-21 / 已过期_2026-10-16
    if m := re.search(
        r"(?:有效期至?|到期|已过期)[_:\-：]?\s*((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])[-./月](3[01]|[12]\d|0?[1-9])(?!\d)",
        stem,
    ):
        try:
            hints["valid_through"] = date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass

    # Social security period embedded in filename, e.g. 2025-09至2026-03
    if m := re.search(
        r"(?<!\d)((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])月?\s*(?:至|到|~|～)\s*((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])(?!\d)月?",
        stem,
    ):
        hints["social_security_period"] = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}至{int(m.group(3)):04d}-{int(m.group(4)):02d}"

    is_personnel = category == "personnel_social_security" or any(
        k in stem for k in ("参保证明", "参保明细", "社保证明", "社保", "劳动合同", "毕业证", "学位证", "职称证", "资料员", "预算员", "施工员", "安全员", "建造师")
    )
    if is_personnel and parts:
        first = parts[0]
        if (re.fullmatch(r"[\u4e00-\u9fff]{2,4}", first) and first not in _NON_PERSON_TOKENS
                and not any(ch in first for ch in "证表图单页函章书")):
            hints["person_name"] = first
            rest = parts[1:]
        else:
            rest = parts

        rest_joined = " ".join(rest)
        if any(k in stem for k in ("社保", "社会保险", "参保证明", "参保明细", "缴费证明")):
            hints["page_role"] = "社保证明"
            hints["has_social_security"] = True
        elif "劳动合同" in stem:
            hints["page_role"] = "劳动合同"
            hints["has_labor_contract"] = True
        elif any(k in stem for k in ("毕业证", "学位证", "学历")):
            hints["page_role"] = "学历学位"
            cert_part = next((p for p in rest if any(k in p for k in ("毕业证", "学位证"))), rest[0] if rest else "")
            if cert_part:
                hints["certificate_name"] = cert_part
        elif any(k in stem for k in ("职称",)):
            hints["page_role"] = "职称证书"
            cert_part = next((p for p in rest if "职称" in p), rest[0] if rest else "")
            if cert_part:
                hints["certificate_name"] = cert_part
        elif any(k in rest_joined.upper() for k in ("CP1", "CP2", "CP3", "CP4", "CPL1", "CPL2", "CPL3", "CPL4", "AMPP", "NACE")):
            hints["page_role"] = "专业认证"
            cert_part = next((p for p in rest if not re.match(r"^(?:有效期|已过期|\d{4})", p)), "")
            if cert_part:
                hints["certificate_name"] = cert_part
        elif any(k in stem for k in ("建造师", "安全员", "安全生产考核", "资料员", "预算员", "施工员", "质量员", "资格证", "上岗证")):
            hints["page_role"] = "职业证书"
            cert_part = next((p for p in rest if any(k in p for k in ("证", "师", "员"))), "")
            if cert_part:
                hints["certificate_name"] = cert_part

        # Level extraction (title or CP level)
        if cp := re.search(r"(?<![A-Za-z0-9])(CPL?[1-4])(?![A-Za-z0-9])", stem, re.I):
            hints["certificate_level"] = cp.group(1).upper()
        else:
            for lvl in ("正高", "副高", "高级", "中级", "初级", "助理"):
                if f"{lvl}职称" in stem or f"{lvl}工程师" in stem:
                    hints["certificate_level"] = "高级" if lvl == "副高" else ("初级" if lvl == "助理" else lvl)
                    break

    elif category == "qualification_certificate":
        clean_parts = [p for p in parts if not re.match(r"^(?:已过期|有效期|发证|\d{4}[-./]\d{1,2})", p)]
        if clean_parts:
            hints["certificate_name"] = clean_parts[0]
        hints["page_role"] = "资质证书"

    return hints
