"""Conservative template markers; never rewrite protected labels or units."""
from __future__ import annotations

import re


_EMPTY = r"(?:[_＿]{2,}|[（(]\s*[）)])"
_MARKER = re.compile(_EMPTY + r"|[（(](?:请?填(?:写|入)?[^（）()\n]{0,40}|(?:响应人|投标人|供应商|单位|公司|项目|工程)名称)[）)]")


def whole_cell_slot(text: str) -> bool:
    """Only a whole blank target may be replaced with one known fact value."""
    return not text.strip() or re.fullmatch(r"\s*" + _EMPTY + r"\s*", text) is not None


def structural_total_slots(rows, header_rows):
    """Identify unused unit, quantity and rate slots on subtotal and total rows."""
    if not rows or not header_rows:
        return set()
    quantities = re.compile(r"(?:计量)?单位|(?:工程)?数量|(?:综合|含税|不含税|投标|报价)?单价|最高(?:投标)?限价")
    total = re.compile(r"(?:报价|金额|费用)?(?:小计|合计|总计)(?:[：:]|（[^）]+）|\([^)]*\))*")
    columns = [c for c in range(len(rows[0])) if any(
        quantities.fullmatch(re.sub(r"\s+|[（(][^）)]*[）)]", "", row[c])) for row in rows[:header_rows])]
    return {(r, c) for r, row in enumerate(rows[header_rows:], header_rows)
            if any(total.fullmatch(re.sub(r"\s+", "", value)) for value in row)
            for c in columns if whole_cell_slot(row[c])}


def has_fill_marker(text: str) -> bool:
    """Unknown composite slots remain original text plus an explicit Issue."""
    return _MARKER.search(text) is not None
