"""Codex-style Universal Read-Only Harness Toolkit & Bounded Multi-Turn Loop for Standalone Bid Audit.

Design philosophy ("Harness-First / Codex Specialists"):
- Give LLM specialists clean eyes, hands, and exact calculators instead of restricting them
  with brittle regex judges or defensive prompt walls.
- 10 universal read-only primitives (11 concrete actions) obeying strict dual-track privacy:
  1. `search_bid` — full-text search over bid paragraphs, XML-clean tables, and (business track) OCR.
  2. `read_bid_section` — read full chapter text.
  3. `read_bid_table` — read XML-clean table with 1-based row pagination.
  4. `read_image_ocr` — read full primary OCR text of a specific bid proof image (business track only).
  5. `read_adjacent_images` — list neighbor proof scans around a target image (business track only).
  6. `search_tender` — full-text keyword search over active tender files (auto-attaching hit + next page).
  7. `read_tender_pages` — read specific page range of an active tender file.
  8. `inspect_tender_page_vision` — render a scanned/stamped tender PDF page via `pypdfium2`,
     apply arbitrary-angle skew/rotation & region/bbox crop, and run blind vision read.
  9. `inspect_image_vision` — visually inspect a bid proof scan with arbitrary-angle rotation
     (e.g. 20°, 30°, -15°, 90°, 180°) & region/bbox crop (business track only).
  10. `eval_math` — exact `Decimal` AST calculator + `cn_money` + `to_cn_money` + `date_diff`.
  11. `table_compute` — exact `Decimal` column `sum` / `count` / `distinct` / `duplicates` on XML-clean rows.
- Bounded in-specialist multi-turn JSON loop (`max_tool_rounds = 2`, mandatory final output on
  Turn 3) preserving byte-identical `[system, user(initial_payload)]` prefix across turns for
  90%+ DeepSeek automatic KV-cache hit rate.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
import json
import logging
import math
import re
import threading
from time import perf_counter
from typing import Any, Callable, Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from ..archive_fact_verifier import parse_chinese_money_yuan
from ..storage import LocalStore

logger = logging.getLogger(__name__)

HARNESS_TOOLS_VERSION = "audit_harness_tools.v1"
DEFAULT_MAX_TOOL_ROUNDS = 2
DEFAULT_MAX_REQUESTS_PER_ROUND = 8
DEFAULT_MAX_TOTAL_VISION_CALLS = 10
MAX_MATH_EXPRESSIONS_PER_CALL = 20

# Normalized 0..1000 crop boxes applied AFTER arbitrary-angle rotation.
NAMED_REGIONS: dict[str, tuple[int, int, int, int]] = {
    "full": (0, 0, 1000, 1000),
    "top": (0, 0, 1000, 450),
    "center": (100, 160, 900, 780),
    "bottom": (0, 550, 1000, 1000),
    "left": (0, 0, 550, 1000),
    "right": (450, 0, 1000, 1000),
    "top_left": (0, 0, 550, 500),
    "top_right": (450, 0, 1000, 500),
    "bottom_left": (0, 500, 550, 1000),
    "bottom_right": (450, 500, 1000, 1000),
}

_CN_UPPER_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_CN_SMALL_UNITS = ("", "拾", "佰", "仟")
_CN_BIG_UNITS = ("", "万", "亿", "兆")

_CELL_NUM_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_DATE_RE = re.compile(r"(19\d{2}|20\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})")


# ---------------------------------------------------------------------------
# 1. Arbitrary-Angle Skew/Rotation & Region/BBox Image Transform
# ---------------------------------------------------------------------------

def normalize_clockwise_degrees(angle: float | int | str | None) -> float:
    """Normalize an arbitrary rotation angle into `[0.0, 360.0)` clockwise degrees."""
    if angle is None or isinstance(angle, bool):
        return 0.0
    try:
        val = float(angle)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    deg = val % 360.0
    if deg < 0.5 or abs(deg - 360.0) < 0.5:
        return 0.0
    return round(deg, 2)


def _resolve_crop_box(
    width: int,
    height: int,
    *,
    region: str = "full",
    crop_box: list[float] | tuple[float, ...] | None = None,
) -> tuple[int, int, int, int] | None:
    """Convert a normalized 0..1000 crop_box or named region into pixel `(left, top, right, bottom)`."""
    norm_box: tuple[float, float, float, float] | None = None
    if crop_box is not None and len(crop_box) == 4:
        try:
            vals = [float(v) for v in crop_box]
            if all(math.isfinite(v) for v in vals):
                x1, y1, x2, y2 = vals
                x1 = max(0.0, min(1000.0, x1))
                y1 = max(0.0, min(1000.0, y1))
                x2 = max(0.0, min(1000.0, x2))
                y2 = max(0.0, min(1000.0, y2))
                if x2 > x1 + 10.0 and y2 > y1 + 10.0:
                    norm_box = (x1, y1, x2, y2)
        except (TypeError, ValueError):
            norm_box = None

    if norm_box is None:
        reg_key = str(region or "full").strip().lower()
        if reg_key in {"", "full"}:
            return None
        preset = NAMED_REGIONS.get(reg_key)
        if preset is None:
            return None
        norm_box = tuple(float(v) for v in preset)  # type: ignore[assignment]

    if norm_box == (0.0, 0.0, 1000.0, 1000.0):
        return None
    left = max(0, min(width - 1, int(round(width * norm_box[0] / 1000.0))))
    top = max(0, min(height - 1, int(round(height * norm_box[1] / 1000.0))))
    right = max(left + 1, min(width, int(round(width * norm_box[2] / 1000.0))))
    bottom = max(top + 1, min(height, int(round(height * norm_box[3] / 1000.0))))
    # Guard against unusable microscopic crops
    if (right - left) < 40 or (bottom - top) < 40:
        return None
    return (left, top, right, bottom)


def rotate_and_crop_image(
    img_bytes: bytes,
    *,
    rotate: float = 0.0,
    region: str = "full",
    crop_box: list[float] | tuple[float, ...] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Rotate by an arbitrary clockwise angle (supporting both 90° multiples and arbitrary skew
    like 20°, 30°, -15°) and optionally crop to a named region or normalized `[x1, y1, x2, y2]` box.

    Rotation is always applied BEFORE cropping so region names (`top`, `bottom_right`, etc.)
    match the upright human reading orientation.
    Returns `(output_bytes, transform_info)`. If no transform is needed, returns `img_bytes` untouched.
    """
    deg = normalize_clockwise_degrees(rotate)
    reg_key = str(region or "full").strip().lower() or "full"
    has_custom_box = crop_box is not None and len(crop_box) == 4

    with Image.open(BytesIO(img_bytes)) as raw_im:
        orig_w, orig_h = raw_im.size
        if deg == 0.0 and reg_key == "full" and not has_custom_box:
            return img_bytes, {
                "transformed": False,
                "applied_rotate_cw": 0.0,
                "applied_region": "full",
                "orig_px": [orig_w, orig_h],
                "out_px": [orig_w, orig_h],
            }

        im = raw_im.convert("RGB")
        # Step 1: Arbitrary clockwise rotation
        if deg != 0.0:
            if abs(deg - 90.0) <= 0.5:
                im = im.transpose(Image.Transpose.ROTATE_270)
            elif abs(deg - 180.0) <= 0.5:
                im = im.transpose(Image.Transpose.ROTATE_180)
            elif abs(deg - 270.0) <= 0.5:
                im = im.transpose(Image.Transpose.ROTATE_90)
            else:
                # PIL `rotate` takes counter-clockwise degrees -> negate for clockwise!
                im = im.rotate(
                    -deg,
                    expand=True,
                    resample=Image.Resampling.BICUBIC,
                    fillcolor=(255, 255, 255),
                )

        # Step 2: Optional region/bbox crop on the rotated upright image
        rot_w, rot_h = im.size
        px_box = _resolve_crop_box(rot_w, rot_h, region=reg_key, crop_box=crop_box)
        if px_box is not None:
            im = im.crop(px_box)

        out_w, out_h = im.size
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=94, optimize=True)
        return buf.getvalue(), {
            "transformed": True,
            "applied_rotate_cw": deg,
            "applied_region": "crop_box" if (px_box is not None and has_custom_box) else (reg_key if px_box is not None else "full"),
            "applied_crop_px": list(px_box) if px_box is not None else None,
            "orig_px": [orig_w, orig_h],
            "out_px": [out_w, out_h],
        }


# ---------------------------------------------------------------------------
# 2. PDF Tender Page Renderer (pypdfium2)
# ---------------------------------------------------------------------------

def render_pdf_page_bytes(pdf_bytes: bytes, page_no: int, *, scale: float = 2.2) -> tuple[bytes, list[int]]:
    """Render 1-based `page_no` of a PDF into crisp JPEG bytes using `pypdfium2`."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        total = len(doc)
        if page_no < 1 or page_no > total:
            raise ValueError(f"页码超出范围：请求第 {page_no} 页，文件共 {total} 页")
        page = doc[page_no - 1]
        try:
            bitmap = page.render(scale=max(1.0, min(float(scale), 3.5)))
            try:
                pil_img = bitmap.to_pil().convert("RGB")
                w, h = pil_img.size
                buf = BytesIO()
                pil_img.save(buf, format="JPEG", quality=92, optimize=True)
                return buf.getvalue(), [w, h]
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# 3. Exact Decimal Math ALU + Chinese Money + Date Diff
# ---------------------------------------------------------------------------

def to_chinese_money_yuan(value: Decimal | int | float | str) -> str:
    """Convert an exact yuan amount to standard Chinese financial uppercase representation."""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"无效金额: {value}") from exc
    if not dec.is_finite():
        raise ValueError("金额必须为有限数值")
    neg = dec < 0
    dec = abs(dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_fen = int((dec * 100).to_integral_value(rounding=ROUND_HALF_UP))
    yuan_int, fen_rem = divmod(total_fen, 100)
    jiao, fen = divmod(fen_rem, 10)

    if yuan_int == 0 and jiao == 0 and fen == 0:
        return "零元整"

    def _section_to_cn(sec: int) -> str:
        out: list[str] = []
        zero_pending = False
        for pos in range(3, -1, -1):
            digit = (sec // (10 ** pos)) % 10
            if digit == 0:
                if out:
                    zero_pending = True
            else:
                if zero_pending:
                    out.append("零")
                    zero_pending = False
                out.append(_CN_UPPER_DIGITS[digit] + _CN_SMALL_UNITS[pos])
        return "".join(out)

    int_str = ""
    if yuan_int > 0:
        groups: list[int] = []
        rem = yuan_int
        while rem > 0:
            rem, g = divmod(rem, 10000)
            groups.append(g)
        if len(groups) > len(_CN_BIG_UNITS):
            raise ValueError("金额超出万亿级上限")
        parts: list[str] = []
        need_zero = False
        for idx in range(len(groups) - 1, -1, -1):
            g = groups[idx]
            if g == 0:
                if parts:
                    need_zero = True
                continue
            if parts and (need_zero or g < 1000):
                parts.append("零")
            need_zero = False
            parts.append(_section_to_cn(g) + _CN_BIG_UNITS[idx])
        int_str = "".join(parts) + "元"

    if jiao == 0 and fen == 0:
        res = int_str + "整"
    elif jiao > 0 and fen == 0:
        res = f"{int_str}{_CN_UPPER_DIGITS[jiao]}角整"
    elif jiao == 0 and fen > 0:
        res = f"{int_str}零{_CN_UPPER_DIGITS[fen]}分" if int_str else f"零元零{_CN_UPPER_DIGITS[fen]}分"
    else:
        res = f"{int_str}{_CN_UPPER_DIGITS[jiao]}角{_CN_UPPER_DIGITS[fen]}分"
    return f"负{res}" if neg else res


def _parse_date_strict(raw: str) -> date:
    m = _DATE_RE.search(str(raw or "").strip())
    if not m:
        raise ValueError(f"无法识别日期格式: {raw!r}")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


_SUB_YUAN_CN_RE = re.compile(
    r"(?:[零〇][元圆])?(?:([零一壹二贰三叁四肆五伍六陆七柒八捌九玖])角)?"
    r"(?:[零〇]?([零一壹二贰三叁四肆五伍六陆七柒八捌九玖])分)?"
)
_CN_DIGIT_VAL = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "三": 3, "叁": 3,
    "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7,
    "八": 8, "捌": 8, "九": 9, "玖": 9,
}


def _fn_cn_money(text: Any) -> Decimal:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("cn_money 需要非空中文大写金额字符串")
    parsed = parse_chinese_money_yuan(text)
    if parsed:
        return parsed[0]
    cleaned = re.sub(r"\s+", "", text)
    if cleaned in {"零元整", "零圆整", "人民币零元整"}:
        return Decimal("0")
    m = _SUB_YUAN_CN_RE.search(cleaned)
    if m and (m.group(1) or m.group(2)):
        val = Decimal("0")
        if m.group(1):
            val += Decimal(_CN_DIGIT_VAL[m.group(1)]) * Decimal("0.1")
        if m.group(2):
            val += Decimal(_CN_DIGIT_VAL[m.group(2)]) * Decimal("0.01")
        return val
    raise ValueError(f"无法解析中文大写金额: {text!r}")


def _fn_to_cn_money(val: Any) -> str:
    if not isinstance(val, Decimal):
        raise ValueError("to_cn_money 需要数值参数")
    return to_chinese_money_yuan(val)


def _fn_date_diff(d1: Any, d2: Any) -> Decimal:
    if not isinstance(d1, str) or not isinstance(d2, str):
        raise ValueError("date_diff 需要两个日期字符串参数，如 date_diff('2026-12-25', '2026-06-01')")
    return Decimal((_parse_date_strict(d1) - _parse_date_strict(d2)).days)


def _flatten_decimals(args: list[Any], fn_name: str) -> list[Decimal]:
    out: list[Decimal] = []
    for a in args:
        if isinstance(a, list):
            for x in a:
                if not isinstance(x, Decimal):
                    raise ValueError(f"{fn_name} 仅支持数值参数")
                out.append(x)
        elif isinstance(a, Decimal):
            out.append(a)
        else:
            raise ValueError(f"{fn_name} 仅支持数值或数值列表")
    if len(out) > 500:
        raise ValueError(f"{fn_name} 参数过多（上限 500）")
    return out


def _eval_ast_node(node: ast.AST, depth: int = 0) -> Any:
    if depth > 40:
        raise ValueError("表达式嵌套层级过深")
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            raise ValueError("不支持布尔常量")
        if isinstance(node.value, (int, float)):
            dec = Decimal(str(node.value))
            if not dec.is_finite():
                raise ValueError("不支持非有限数值")
            return dec
        if isinstance(node.value, str):
            if len(node.value) > 160:
                raise ValueError("字符串常量过长")
            return node.value
        raise ValueError(f"不支持的常量类型: {type(node.value).__name__}")
    if isinstance(node, (ast.List, ast.Tuple)):
        if len(node.elts) > 500:
            raise ValueError("列表元素超过 500 上限")
        return [_eval_ast_node(e, depth + 1) for e in node.elts]
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast_node(node.operand, depth + 1)
        if not isinstance(val, Decimal):
            raise ValueError("一元运算符仅支持数值")
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.USub):
            return -val
        raise ValueError("不支持的一元运算符")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left, depth + 1)
        right = _eval_ast_node(node.right, depth + 1)
        if not isinstance(left, Decimal) or not isinstance(right, Decimal):
            raise ValueError("二元算术运算符仅支持数值")
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise ZeroDivisionError("除数不能为 0")
            return left / right
        raise ValueError(f"不支持的运算符: {type(node.op).__name__}")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise ValueError("仅支持白名单无关键字函数调用")
        fn = node.func.id
        args = [_eval_ast_node(a, depth + 1) for a in node.args]
        if fn == "sum":
            vals = _flatten_decimals(args, "sum")
            return sum(vals, Decimal("0"))
        if fn == "abs":
            if len(args) != 1 or not isinstance(args[0], Decimal):
                raise ValueError("abs 需要单个数值")
            return abs(args[0])
        if fn == "min":
            vals = _flatten_decimals(args, "min")
            if not vals:
                raise ValueError("min 至少需要 1 个数值")
            return min(vals)
        if fn == "max":
            vals = _flatten_decimals(args, "max")
            if not vals:
                raise ValueError("max 至少需要 1 个数值")
            return max(vals)
        if fn == "round":
            if not (1 <= len(args) <= 2) or not isinstance(args[0], Decimal):
                raise ValueError("round 需要 1~2 个数值参数")
            ndigits = int(args[1]) if len(args) == 2 else 0
            if ndigits < -6 or ndigits > 10:
                raise ValueError("round 小数位数须在 -6..10 之间")
            quant = Decimal("1") if ndigits == 0 else Decimal(f"1e{-ndigits}")
            return args[0].quantize(quant, rounding=ROUND_HALF_UP)
        if fn == "cn_money":
            if len(args) != 1:
                raise ValueError("cn_money 需要 1 个字符串参数")
            return _fn_cn_money(args[0])
        if fn == "to_cn_money":
            if len(args) != 1:
                raise ValueError("to_cn_money 需要 1 个数值参数")
            return _fn_to_cn_money(args[0])
        if fn == "date_diff":
            if len(args) != 2:
                raise ValueError("date_diff 需要 2 个日期字符串参数")
            return _fn_date_diff(args[0], args[1])
        raise ValueError(f"不支持的函数: {fn}")
    raise ValueError(f"不支持的语法节点: {type(node).__name__}")


def _format_decimal_clean(val: Decimal) -> str:
    """Format Decimal cleanly without scientific notation or trailing fractional zeros."""
    s = format(val.normalize() if val != 0 else Decimal("0"), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def eval_math_expressions(
    expressions: list[dict[str, Any]] | list[str],
) -> list[dict[str, Any]]:
    """Evaluate a batch of exact Decimal expressions safely via AST whitelist."""
    out: list[dict[str, Any]] = []
    for idx, item in enumerate((expressions or ())[:MAX_MATH_EXPRESSIONS_PER_CALL], 1):
        if isinstance(item, str):
            label = f"expr_{idx}"
            expr = item.strip()
        elif isinstance(item, dict):
            label = str(item.get("label") or f"expr_{idx}")[:60]
            expr = str(item.get("expr") or item.get("expression") or "").strip()
        else:
            continue
        if not expr:
            out.append({"label": label, "expr": "", "status": "error", "error": "空表达式"})
            continue
        if len(expr) > 2000:
            out.append({"label": label, "expr": expr[:120], "status": "error", "error": "表达式过长"})
            continue
        try:
            tree = ast.parse(expr, mode="eval")
            val = _eval_ast_node(tree)
            if isinstance(val, Decimal):
                out.append({
                    "label": label,
                    "expr": expr,
                    "status": "ok",
                    "value": _format_decimal_clean(val),
                    "rounded_2": str(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                })
            elif isinstance(val, str):
                out.append({
                    "label": label,
                    "expr": expr,
                    "status": "ok",
                    "value": val,
                })
            else:
                out.append({
                    "label": label,
                    "expr": expr,
                    "status": "error",
                    "error": "表达式结果须为数值或金额字符串",
                })
        except Exception as exc:
            out.append({
                "label": label,
                "expr": expr[:200],
                "status": "error",
                "error": str(exc)[:160],
            })
    return out


# ---------------------------------------------------------------------------
# 4. Deterministic Table Column Aggregator (`table_compute`)
# ---------------------------------------------------------------------------

def _parse_table_cell_decimal(raw: str) -> tuple[Decimal | None, str]:
    """Parse a clean numeric cell into Decimal; flag explicit `万元` / `亿元` units without silently mixing."""
    s = str(raw or "").strip()
    if not s or s in {"-", "—", "/", "\\", "无", "空", "不适用"}:
        return None, ""
    unit_warn = ""
    if "亿元" in s or "万元" in s or s.endswith("万"):
        unit_warn = "contains_wan_or_yi_unit"
        return None, unit_warn
    cleaned = s.replace("￥", "").replace("¥", "").replace("元", "").replace(" ", "").strip()
    if cleaned.endswith("%"):
        return None, "percent_cell"
    if not _CELL_NUM_RE.fullmatch(cleaned):
        return None, ""
    try:
        dec = Decimal(cleaned.replace(",", ""))
        return (dec if dec.is_finite() else None), ""
    except InvalidOperation:
        return None, ""


def compute_table_op(
    rows: list[list[str]],
    *,
    col: int | str,
    op: Literal["sum", "count", "distinct", "duplicates"],
    row_start: int | None = None,
    row_end: int | None = None,
) -> dict[str, Any]:
    """Run deterministic exact aggregation on one column of XML-clean table rows."""
    if not rows:
        return {"status": "empty", "error": "表格为空"}

    # Resolve column index (0-based internally, reported as 1-based externally)
    col_idx: int | None = None
    matched_header_row: int | None = None
    matched_header_text: str = ""

    if isinstance(col, int) and not isinstance(col, bool):
        col_idx = col - 1
    else:
        col_str = str(col or "").strip()
        m_num = re.fullmatch(r"第?\s*(\d+)\s*列?", col_str)
        if m_num:
            col_idx = int(m_num.group(1)) - 1
        elif col_str:
            # Search top 3 header rows: exact match first, then substring match
            hdr_rows = rows[: min(3, len(rows))]
            for r_i, r in enumerate(hdr_rows):
                for c_i, cell in enumerate(r):
                    if cell.strip() == col_str:
                        col_idx = c_i
                        matched_header_row = r_i + 1
                        matched_header_text = cell.strip()
                        break
                if col_idx is not None:
                    break
            if col_idx is None:
                for r_i, r in enumerate(hdr_rows):
                    for c_i, cell in enumerate(r):
                        if col_str in cell:
                            col_idx = c_i
                            matched_header_row = r_i + 1
                            matched_header_text = cell.strip()
                            break
                    if col_idx is not None:
                        break

    if col_idx is None or col_idx < 0:
        return {
            "status": "not_found",
            "error": f"未在表头中匹配到列 {col!r}",
            "headers_preview": [r[:12] for r in rows[:2]],
        }

    total_rows = len(rows)
    default_start = (matched_header_row + 1) if matched_header_row is not None else (2 if total_rows > 1 else 1)
    s_row = max(1, int(row_start)) if row_start is not None else default_start
    e_row = min(total_rows, int(row_end)) if row_end is not None else total_rows
    if s_row > e_row:
        return {"status": "empty", "error": f"行范围无效: {s_row}..{e_row}（总行数 {total_rows}）"}

    if not matched_header_text and rows and col_idx < len(rows[0]):
        matched_header_text = rows[0][col_idx].strip()

    base_info: dict[str, Any] = {
        "status": "ok",
        "op": op,
        "col_index_1based": col_idx + 1,
        "header": matched_header_text,
        "row_start": s_row,
        "row_end": e_row,
        "rows_checked": e_row - s_row + 1,
    }

    if op == "sum":
        total = Decimal("0")
        parsed_count = 0
        skipped: list[dict[str, Any]] = []
        unit_warnings: list[dict[str, Any]] = []
        for r_no in range(s_row, e_row + 1):
            r = rows[r_no - 1]
            cell = r[col_idx].strip() if col_idx < len(r) else ""
            if not cell:
                continue
            val, warn = _parse_table_cell_decimal(cell)
            if val is not None:
                total += val
                parsed_count += 1
            else:
                entry = {"row": r_no, "raw": cell[:60]}
                if warn:
                    entry["note"] = warn
                    unit_warnings.append(entry)
                if len(skipped) < 15:
                    skipped.append(entry)
        return {
            **base_info,
            "sum": _format_decimal_clean(total),
            "sum_rounded_2": str(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "parsed_count": parsed_count,
            "skipped_non_numeric": skipped,
            "unit_warnings": unit_warnings[:10],
        }

    if op == "count":
        non_empty = 0
        empty = 0
        for r_no in range(s_row, e_row + 1):
            r = rows[r_no - 1]
            cell = r[col_idx].strip() if col_idx < len(r) else ""
            if cell:
                non_empty += 1
            else:
                empty += 1
        return {**base_info, "non_empty_count": non_empty, "empty_count": empty}

    if op == "distinct":
        seen: list[str] = []
        seen_set: set[str] = set()
        for r_no in range(s_row, e_row + 1):
            r = rows[r_no - 1]
            cell = re.sub(r"\s+", " ", r[col_idx]).strip() if col_idx < len(r) else ""
            if cell and cell not in seen_set:
                seen_set.add(cell)
                seen.append(cell[:100])
        return {
            **base_info,
            "distinct_count": len(seen),
            "values": seen[:100],
            "truncated": len(seen) > 100,
        }

    if op == "duplicates":
        occ: dict[str, list[int]] = {}
        for r_no in range(s_row, e_row + 1):
            r = rows[r_no - 1]
            cell = re.sub(r"\s+", " ", r[col_idx]).strip() if col_idx < len(r) else ""
            if cell:
                occ.setdefault(cell, []).append(r_no)
        dups = [
            {"value": val[:100], "rows": rnos[:20], "count": len(rnos)}
            for val, rnos in occ.items()
            if len(rnos) >= 2
        ]
        return {
            **base_info,
            "duplicate_groups": len(dups),
            "duplicates": dups[:40],
        }

    return {"status": "error", "error": f"不支持的聚合操作: {op}"}


# ---------------------------------------------------------------------------
# 5. Thread-Safe Global Vision Budget
# ---------------------------------------------------------------------------

class SharedVisionBudget:
    """Thread-safe atomic vision budget shared across all parallel specialists in one audit."""

    def __init__(self, max_calls: int = DEFAULT_MAX_TOTAL_VISION_CALLS):
        self.max_calls = max(0, int(max_calls))
        self._lock = threading.Lock()
        self._reserved = 0
        self._completed = 0
        self._cost_cny = 0.0

    def try_acquire(self) -> bool:
        with self._lock:
            if self._reserved >= self.max_calls:
                return False
            self._reserved += 1
            return True

    def release_unused(self) -> None:
        with self._lock:
            if self._reserved > self._completed:
                self._reserved -= 1

    def record_completed(self, cost_cny: float = 0.0) -> None:
        with self._lock:
            self._completed += 1
            self._cost_cny += float(cost_cny or 0.0)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_calls": self.max_calls,
                "reserved": self._reserved,
                "completed": self._completed,
                "remaining": max(0, self.max_calls - self._reserved),
                "cost_cny": round(self._cost_cny, 6),
            }


# ---------------------------------------------------------------------------
# 6. Universal Tool Request Schema & Dual-Track Executor
# ---------------------------------------------------------------------------

class AuditToolRequest(BaseModel):
    """Universal read-only tool call emitted by any Codex-style specialist."""

    model_config = ConfigDict(extra="ignore")

    action: Literal[
        "search_bid",
        "read_bid_section",
        "read_bid_table",
        "read_image_ocr",
        "read_adjacent_images",
        "search_tender",
        "read_tender_pages",
        "inspect_tender_page_vision",
        "inspect_image_vision",
        "eval_math",
        "table_compute",
    ]
    target: str = Field(default="", max_length=120)
    query: str = Field(default="", max_length=160)
    scope: Literal["all", "paragraphs", "tables", "ocr"] = "all"
    doc_id: str = Field(default="", max_length=80)
    page_no: int | None = None
    start_page: int | None = None
    end_page: int | None = None
    row_start: int | None = None
    row_end: int | None = None
    radius: int = 3
    neutral_fields: list[str] = Field(default_factory=list, max_length=8)
    rotate: float = 0.0
    region: str = Field(default="full", max_length=24)
    crop_box: list[float] | None = None
    expressions: list[dict[str, str]] = Field(default_factory=list, max_length=MAX_MATH_EXPRESSIONS_PER_CALL)
    col: int | str = ""
    op: Literal["sum", "count", "distinct", "duplicates"] = "sum"
    reason: str = Field(default="", max_length=240)


def _tool_signature(rq: AuditToolRequest) -> str:
    """Stable deduplication key for an exact tool invocation."""
    key_obj = {
        "a": rq.action,
        "t": rq.target.strip(),
        "q": rq.query.strip(),
        "sc": rq.scope,
        "d": rq.doc_id.strip(),
        "p": rq.page_no,
        "sp": rq.start_page,
        "ep": rq.end_page,
        "rs": rq.row_start,
        "re": rq.row_end,
        "rad": rq.radius,
        "rot": normalize_clockwise_degrees(rq.rotate),
        "reg": rq.region.strip().lower(),
        "box": [round(float(x), 1) for x in rq.crop_box] if rq.crop_box else None,
        "col": str(rq.col).strip(),
        "op": rq.op,
        "exprs": rq.expressions if rq.action == "eval_math" else None,
    }
    return json.dumps(key_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def execute_tool_batch(
    corpus: Any,
    requests: list[AuditToolRequest],
    *,
    mode: Literal["business", "pricing"],
    vision_budget: SharedVisionBudget | None = None,
    store: LocalStore | None = None,
    forbidden_blind_tokens: list[str] | None = None,
    vision_caller: Callable[..., dict[str, Any]] | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS_PER_ROUND,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Execute one batch of universal read-only tool requests under strict dual-track privacy isolation."""
    from .audit_evidence_pipeline import blind_vision_recheck

    t0 = perf_counter()
    budget = vision_budget if vision_budget is not None else SharedVisionBudget(DEFAULT_MAX_TOTAL_VISION_CALLS)

    deduped: list[AuditToolRequest] = []
    seen_sigs: set[str] = set()
    for rq in requests or ():
        eff = rq
        if rq.action in {"inspect_image_vision", "read_image_ocr"} and corpus is not None:
            im_rec, _ = corpus.resolve_image_record(rq.target)
            if im_rec is not None:
                eff = rq.model_copy(update={"target": im_rec["candidate_id"]})
        sig = _tool_signature(eff)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        deduped.append(eff)
        if len(deduped) >= max_requests:
            break

    results: list[dict[str, Any]] = []
    vision_reqs: list[AuditToolRequest] = []

    for rq in deduped:
        # Strict privacy fence on pricing track: NEVER touch bid proof images / OCR!
        if mode == "pricing" and rq.action in {"inspect_image_vision", "read_image_ocr", "read_adjacent_images"}:
            results.append({
                "action": rq.action,
                "target": rq.target,
                "reason": rq.reason,
                "result": {
                    "status": "blocked_by_privacy_fence",
                    "error": "匿名报价专窗禁止读取投标实名证照图片或 OCR，如需查看招标盖章清单扫描页请用 inspect_tender_page_vision。",
                },
            })
            continue

        if rq.action in {"inspect_image_vision", "inspect_tender_page_vision"}:
            vision_reqs.append(rq)
            continue

        if rq.action == "eval_math":
            res = {"status": "ok", "results": eval_math_expressions(rq.expressions)}
        elif corpus is None:
            res = {"status": "unavailable", "error": "证据索引不可用"}
        elif rq.action == "search_bid":
            res = corpus.search_bid(rq.query or rq.target, mode=mode, scope=rq.scope)
        elif rq.action == "read_bid_section":
            res = corpus.read_bid_section(rq.target, mode=mode)
        elif rq.action == "read_bid_table":
            res = corpus.read_bid_table(
                rq.target,
                mode=mode,
                row_start=rq.row_start,
                row_end=rq.row_end,
                max_rows=120 if mode == "pricing" else 60,
            )
        elif rq.action == "read_image_ocr":
            res = corpus.read_image_ocr(rq.target)
        elif rq.action == "read_adjacent_images":
            res = corpus.read_adjacent_images(rq.target, radius=rq.radius)
        elif rq.action == "search_tender":
            res = corpus.search_tender(rq.query or rq.target, mode=mode, doc_id=rq.doc_id)
        elif rq.action == "read_tender_pages":
            res = corpus.read_tender_pages(rq.doc_id or rq.target, rq.start_page, rq.end_page, mode=mode)
        elif rq.action == "table_compute":
            res = corpus.table_compute(
                rq.target,
                mode=mode,
                col=rq.col,
                op=rq.op,
                row_start=rq.row_start,
                row_end=rq.row_end,
            )
        else:
            res = {"status": "error", "error": f"未知工具动作: {rq.action}"}

        results.append({
            "action": rq.action,
            "target": rq.target or rq.query or rq.doc_id,
            "reason": rq.reason,
            "result": res,
        })

    vision_calls_run = 0
    vision_cost_cny = 0.0

    def _run_one_vision(rq: AuditToolRequest) -> dict[str, Any]:
        if corpus is None:
            return {
                "action": rq.action,
                "target": rq.target or rq.doc_id,
                "reason": rq.reason,
                "result": {"status": "unavailable", "error": "证据索引不可用"},
            }
        if not budget.try_acquire():
            return {
                "action": rq.action,
                "target": rq.target or f"{rq.doc_id}:p{rq.page_no}",
                "reason": rq.reason,
                "result": {
                    "status": "vision_budget_exhausted",
                    "error": f"本轮整标视觉复看配额已用满（上限 {budget.max_calls} 次），请结合现有文本/OCR 客观表述并提示人工核对原件。",
                },
            }

        called_external = False
        try:
            if rq.action == "inspect_image_vision":
                im_rec, raw_bytes = corpus.resolve_image_record(rq.target)
                if im_rec is None or not raw_bytes:
                    return {
                        "action": "inspect_image_vision",
                        "target": rq.target,
                        "reason": rq.reason,
                        "result": {"status": "not_found", "error": f"未找到附图原图字节 {rq.target}"},
                    }
                called_external = True
                vres = blind_vision_recheck(
                    raw_bytes,
                    rq.neutral_fields,
                    primary_ocr_engine=corpus.primary_ocr_engine,
                    forbidden_tokens=forbidden_blind_tokens,
                    store=store,
                    vision_caller=vision_caller,
                    rotate=rq.rotate,
                    region=rq.region,
                    crop_box=rq.crop_box,
                )
                return {
                    "action": "inspect_image_vision",
                    "target": im_rec["candidate_id"],
                    "location": corpus._transform_text(im_rec["location"], "business"),
                    "px": im_rec["image_px"],
                    "reason": rq.reason,
                    "result": vres,
                }

            # `inspect_tender_page_vision`
            doc_id = rq.doc_id or rq.target
            page_no = int(rq.page_no or rq.start_page or 1)
            page_bytes, page_info = corpus.render_tender_page_bytes(doc_id, page_no, store=store)
            if not page_bytes:
                return {
                    "action": "inspect_tender_page_vision",
                    "target": f"{doc_id}:p{page_no}",
                    "reason": rq.reason,
                    "result": {"status": "not_found", "error": page_info.get("error") or "无法渲染该招标 PDF 页"},
                }
            called_external = True
            vres = blind_vision_recheck(
                page_bytes,
                rq.neutral_fields or ["页面标题与表头", "核心条款/清单/数值明细", "脚注与备注", "图像清晰度"],
                primary_ocr_engine="",
                forbidden_tokens=forbidden_blind_tokens,
                store=store,
                vision_caller=vision_caller,
                rotate=rq.rotate,
                region=rq.region,
                crop_box=rq.crop_box,
            )
            # Enforce track transformation on tender vision output (pricing track anonymizes all strings!)
            if mode == "pricing" and isinstance(vres.get("result"), dict):
                vres = dict(vres)
                vres["result"] = _transform_nested_strings(vres["result"], lambda s: corpus._transform_text(s, "pricing"))
            elif mode == "business" and isinstance(vres.get("result"), dict):
                # Tender ceiling/BOQ text is tender-side (not bid pricing), keep intact.
                pass
            return {
                "action": "inspect_tender_page_vision",
                "target": f"{page_info.get('doc_id', doc_id)}:p{page_no}",
                "filename": corpus._transform_text(str(page_info.get("filename") or ""), mode),
                "page_no": page_no,
                "reason": rq.reason,
                "result": vres,
            }
        finally:
            if not called_external:
                budget.release_unused()

    if vision_reqs:
        with ThreadPoolExecutor(max_workers=min(4, len(vision_reqs))) as pool:
            vis_items = list(pool.map(_run_one_vision, vision_reqs))
        for item in vis_items:
            results.append(item)
            r_dict = item.get("result") or {}
            if r_dict.get("status") == "ok":
                cost = float(r_dict.get("cost_cny") or 0.0)
                budget.record_completed(cost)
                vision_calls_run += 1
                vision_cost_cny += cost
            elif r_dict.get("status") in {"failed", "unavailable", "budget_exceeded"}:
                # Failed external call still consumed a slot (zero retry policy)
                budget.record_completed(0.0)

    meta = {
        "mode": mode,
        "requests_executed": len(results),
        "vision_calls": vision_calls_run,
        "vision_cost_cny": round(vision_cost_cny, 6),
        "duration_ms": int((perf_counter() - t0) * 1000),
    }
    return results, meta


def _transform_nested_strings(val: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(val, str):
        return fn(val)
    if isinstance(val, list):
        return [_transform_nested_strings(x, fn) for x in val]
    if isinstance(val, dict):
        return {k: _transform_nested_strings(v, fn) for k, v in val.items()}
    return val


# ---------------------------------------------------------------------------
# 7. Bounded Multi-Turn In-Specialist Tool Loop (Form B, Prefix KV-Cache Safe)
# ---------------------------------------------------------------------------

def _extract_tool_requests_from_output(parsed: Any) -> list[AuditToolRequest]:
    """Read `tool_requests` (and backward-compatible `evidence_requests`) from a specialist output model."""
    out: list[AuditToolRequest] = []
    for attr in ("tool_requests", "evidence_requests"):
        items = getattr(parsed, attr, None)
        if not items:
            continue
        for item in items:
            if isinstance(item, AuditToolRequest):
                out.append(item)
            elif isinstance(item, BaseModel):
                out.append(AuditToolRequest.model_validate(item.model_dump()))
            elif isinstance(item, dict):
                try:
                    out.append(AuditToolRequest.model_validate(item))
                except Exception:
                    continue
    return out


_BLANK_TABLE_CLAIM_CUES = (
    "仅见表头", "只有表头", "空白表", "表格为空", "空表",
    "未填明细", "未见人员明细", "未填写明细", "未填报内容", "表内空白",
)


def _auto_verify_uninspected_nonempty_tables(
    parsed: Any,
    corpus: AuditEvidenceCorpus,
    executed_sigs: set[str],
) -> list[AuditToolRequest]:
    """Harness safety net: if a specialist claims a table is blank / header-only without calling
    `read_bid_table`, yet `corpus.tables` shows `non_empty_rows >= 3`, auto-fetch those real rows
    so the LLM itself sees the actual content and revises/retracts any hallucinated blank-table blocker.
    """
    if parsed is None or not getattr(corpus, "tables", None):
        return []
    candidates: list[Any] = []
    for attr in ("findings", "extra_risks", "general_anomalies"):
        vals = getattr(parsed, attr, None)
        if isinstance(vals, list):
            candidates.extend(vals)
    pers_list = getattr(parsed, "personnel", None)
    if isinstance(pers_list, list):
        for p in pers_list:
            anoms = getattr(p, "anomalies", None)
            if isinstance(anoms, list):
                candidates.extend(anoms)
    if not candidates:
        return []

    auto_reqs: list[AuditToolRequest] = []
    queued_tids: set[int] = set()
    for item in candidates:
        title = str(getattr(item, "title", "") or "")
        loc = str(getattr(item, "location", "") or "")
        detail = str(getattr(item, "detail", "") or "")
        blob = f"{title} {loc} {detail}"
        if not any(cue in blob for cue in _BLANK_TABLE_CLAIM_CUES):
            continue
        matched_tids: list[int] = []
        raw_tid = getattr(item, "table_id", None)
        if isinstance(raw_tid, int) and raw_tid in corpus.tables:
            matched_tids.append(raw_tid)
        if not matched_tids:
            # Match by explicit section_id or chapter/header substring against non-empty tables in corpus
            raw_sid = str(getattr(item, "section_id", "") or "").strip().upper()
            sid_ch = next((s["chapter"] for s in corpus.sections if s["section_id"] == raw_sid), "") if raw_sid else ""
            norm_blob = re.sub(r"[\s·•（）()【】\[\]《》：:,，。；;]+", "", blob)
            for tid, tbl in corpus.tables.items():
                if int(tbl.get("non_empty_rows") or 0) < 3:
                    continue
                ch = str(tbl.get("chapter") or "").strip()
                norm_ch = re.sub(r"[\s·•（）()【】\[\]《》：:,，。；;]+", "", ch)
                if (sid_ch and ch == sid_ch) or (len(norm_ch) >= 4 and norm_ch in norm_blob):
                    matched_tids.append(tid)
        for tid in matched_tids:
            if tid in queued_tids:
                continue
            tbl = corpus.tables.get(tid)
            if tbl is None or int(tbl.get("non_empty_rows") or 0) < 3:
                continue
            rq = AuditToolRequest(
                action="read_bid_table",
                target=str(tid),
                row_start=1,
                row_end=30,
                reason="harness_auto_verify_nonempty_table",
            )
            if _tool_signature(rq) in executed_sigs:
                continue
            queued_tids.add(tid)
            auto_reqs.append(rq)
            if len(auto_reqs) >= 3:
                return auto_reqs
    return auto_reqs


def run_bounded_tool_loop(
    *,
    call_messages_fn: Callable[..., tuple[Any, dict[str, Any]]],
    operation: str,
    system_prompt: str,
    initial_payload: dict[str, Any],
    schema: type[BaseModel],
    corpus: Any | None,
    mode: Literal["business", "pricing"],
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    max_requests_per_round: int = DEFAULT_MAX_REQUESTS_PER_ROUND,
    vision_budget: SharedVisionBudget | None = None,
    store: LocalStore | None = None,
    forbidden_blind_tokens: list[str] | None = None,
    vision_caller: Callable[..., dict[str, Any]] | None = None,
    wire_guard: Callable[[Any], None] | None = None,
    on_tool_round: Callable[[int, list[str]], None] | None = None,
    max_output_tokens: int = 8192,
    timeout_seconds: int = 120,
    thinking_mode: Literal["enabled", "disabled"] = "enabled",
) -> tuple[Any, dict[str, Any]]:
    """Run one specialist in a bounded multi-turn Codex tool loop (Turn 1 -> Tools -> Turn 2 -> ... -> Final).

    Prefix-cache invariant:
    - Messages `[0]` (`system`) and `[1]` (`user` with serialized `initial_payload`) are constructed
      ONCE and never mutated across turns, maximizing DeepSeek automatic prefix KV-cache hit rate.
    - If Turn 1 returns empty `tool_requests` (and empty `evidence_requests`), exits immediately
      after 1 turn with zero extra tokens or latency.
    - Hard cap: `max_tool_rounds` tool execution rounds (default 2 -> at most 3 LLM turns total).
    """
    t0 = perf_counter()
    eff_max_rounds = max(0, min(int(max_tool_rounds), 3))
    if wire_guard is not None:
        wire_guard(initial_payload)

    initial_user_text = json.dumps(initial_payload, ensure_ascii=False)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": initial_user_text},
    ]

    total_llm_cost_cny = 0.0
    total_vision_cost_cny = 0.0
    total_vision_calls = 0
    total_tools_executed = 0
    total_prompt_tokens = 0
    total_cache_hit_tokens = 0
    total_completion_tokens = 0
    executed_sigs: set[str] = set()
    tool_trace: list[dict[str, Any]] = []
    turn_metas: list[dict[str, Any]] = []
    last_parsed: Any = None
    degraded_turn_error: str | None = None

    for round_idx in range(eff_max_rounds + 1):
        turn_op = operation if round_idx == 0 else f"{operation}_r{round_idx + 1}"
        try:
            parsed, turn_meta = call_messages_fn(
                messages=list(messages),
                operation=turn_op,
                schema=schema,
                max_output_tokens=max_output_tokens,
                timeout_seconds=timeout_seconds,
                thinking_mode=thinking_mode,
            )
        except Exception as exc:
            # Never discard a completed Turn-1 result if a follow-up tool turn fails due to transient error,
            # EXCEPT always re-raise hard safety/budget/auth/offline/privacy errors!
            err_code = getattr(exc, "code", "")
            hard_codes = {"offline", "budget_exceeded", "private_input", "auth_failed", "pricing_leak"}
            if round_idx == 0 or err_code in hard_codes or last_parsed is None:
                raise
            degraded_turn_error = f"turn_{round_idx + 1}_{err_code or type(exc).__name__}"
            logger.warning(
                "Bounded tool loop (%s) turn %d degraded (%s); keeping previous valid turn output",
                operation,
                round_idx + 1,
                degraded_turn_error,
            )
            break

        last_parsed = parsed
        turn_metas.append(turn_meta)
        total_llm_cost_cny += float(turn_meta.get("cost_cny") or 0.0)
        usage = turn_meta.get("usage") if isinstance(turn_meta.get("usage"), dict) else {}
        total_prompt_tokens += int(usage.get("prompt_tokens") or 0)
        total_cache_hit_tokens += int(usage.get("prompt_cache_hit_tokens") or 0)
        total_completion_tokens += int(usage.get("completion_tokens") or 0)

        reqs = _extract_tool_requests_from_output(parsed)
        if not reqs and round_idx < eff_max_rounds and corpus is not None:
            reqs = _auto_verify_uninspected_nonempty_tables(parsed, corpus, executed_sigs)
        if not reqs or round_idx >= eff_max_rounds or corpus is None:
            break

        # Filter out exact duplicates already executed in earlier rounds of this specialist
        fresh_reqs: list[AuditToolRequest] = []
        for rq in reqs:
            sig = _tool_signature(rq)
            if sig not in executed_sigs:
                executed_sigs.add(sig)
                fresh_reqs.append(rq)
        if not fresh_reqs:
            break

        if on_tool_round is not None:
            try:
                on_tool_round(round_idx + 1, [rq.action for rq in fresh_reqs])
            except Exception:
                pass

        batch_results, batch_meta = execute_tool_batch(
            corpus,
            fresh_reqs,
            mode=mode,
            vision_budget=vision_budget,
            store=store,
            forbidden_blind_tokens=forbidden_blind_tokens,
            vision_caller=vision_caller,
            max_requests=max_requests_per_round,
        )
        total_tools_executed += int(batch_meta.get("requests_executed") or 0)
        total_vision_calls += int(batch_meta.get("vision_calls") or 0)
        total_vision_cost_cny += float(batch_meta.get("vision_cost_cny") or 0.0)
        tool_trace.append({
            "round": round_idx + 1,
            "actions": [
                {"action": r.get("action"), "target": r.get("target"), "status": (r.get("result") or {}).get("status")}
                for r in batch_results
            ],
            "vision_calls": batch_meta.get("vision_calls", 0),
            "vision_cost_cny": batch_meta.get("vision_cost_cny", 0.0),
            "duration_ms": batch_meta.get("duration_ms", 0),
        })

        remaining = eff_max_rounds - round_idx - 1
        followup_payload: dict[str, Any] = {
            "tool_round": round_idx + 1,
            "remaining_tool_rounds": remaining,
            "tool_results": batch_results,
            "instruction": (
                "以上是你调用工具拿到的真实核验结果。请据此修正判断、更新或撤销已被工具推翻的疑点；"
                "若确实还需再追查一步（如对歪斜/倒置原图指定 rotate 角度或局部裁剪 crop_box 重看，或进一步算术验算/查招标页），"
                "最多可再发起 1 轮 tool_requests；否则请将 tool_requests 置空 []，输出最终完整结论 JSON。"
                if remaining > 0
                else "以上是本专窗最后一轮工具核验结果。请综合全部已核实证据输出最终完整结论 JSON，本轮 tool_requests 必须为空列表 []。"
            ),
        }
        if wire_guard is not None:
            wire_guard(followup_payload)

        messages.append({"role": "assistant", "content": parsed.model_dump_json()})
        messages.append({"role": "user", "content": json.dumps(followup_payload, ensure_ascii=False)})

    last_meta = turn_metas[-1] if turn_metas else {}
    aggregated_meta: dict[str, Any] = {
        "status": "completed",
        "call_id": last_meta.get("call_id", ""),
        "model": last_meta.get("model", ""),
        "cost_cny": round(total_llm_cost_cny + total_vision_cost_cny, 6),
        "llm_cost_cny": round(total_llm_cost_cny, 6),
        "vision_cost_cny": round(total_vision_cost_cny, 6),
        "vision_calls": total_vision_calls,
        "tool_rounds": len(tool_trace),
        "tools_executed": total_tools_executed,
        "llm_turns": len(turn_metas),
        "tool_trace": tool_trace,
        "duration_ms": int((perf_counter() - t0) * 1000),
        "usage": {
            "prompt_tokens": total_prompt_tokens,
            "prompt_cache_hit_tokens": total_cache_hit_tokens,
            "completion_tokens": total_completion_tokens,
        },
    }
    if degraded_turn_error:
        aggregated_meta["tool_loop_degraded"] = degraded_turn_error
    return last_parsed, aggregated_meta
