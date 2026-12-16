"""Local intranet itemized-pricing extractor, AES-256-GCM vault, redactor, and two-tier LLM query service.

Security contract:
1. Unit prices and itemized line subtotals are sensitive; contract grand totals and invoice
   grand totals (`合同总价` / `价税合计`) are NOT sensitive and are preserved.
2. Itemized pricing is parsed locally inside the intranet from Markdown tables (`PP-StructureV3`),
   native Chinese electronic VAT invoices, and inline prose, then encrypted at rest with AES-256-GCM
   in `contract_protected_pricing`. The master key stays outside PostgreSQL and Git.
3. Default paths (DeepSeek card extraction, archive assistant intake/read_page_text, DashScope
   embeddings, bid harness evidence text, default `selection.pages`) only receive redacted text
   with `[已加密-分项报价]`.
4. Dedicated LLM tools provide two tiers:
   - Tier 1 (`threshold_check`, enabled by default): decrypts & computes locally inside the intranet
     and returns ONLY matched item specs/quantities + boolean threshold satisfaction (and multi-item
     category subtotals) — zero unit prices leave the intranet.
   - Tier 2 (`plaintext_detail`, disabled by default): requires an explicit per-thread or per-run
     authorization toggle plus a non-empty reason, and records every attempt in
     `protected_pricing_access_audit`.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import unicodedata
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.types.json import Jsonb


REDACTED_PRICING_TOKEN = "[已加密-分项报价]"
DEFAULT_KEY_ID = "v1"
_MASTER_KEY_ENV = "COMPANY_BID_PRICING_MASTER_KEY"
_MASTER_KEY_FILE_ENV = "COMPANY_BID_PRICING_KEY_FILE"
_DEFAULT_STORE_KEY_REL = Path(".secrets") / "pricing-master-v1.key"


class ProtectedPricingError(RuntimeError):
    """Safe error raised when encrypted pricing vault operations fail."""


# ---------------------------------------------------------------------------
# Master Key & AES-256-GCM Vault
# ---------------------------------------------------------------------------

def _decode_key_material(raw: str) -> bytes:
    text = raw.strip()
    if not text:
        raise ProtectedPricingError("分项报价加密主密钥为空。")
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return bytes.fromhex(text)
    try:
        decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    try:
        decoded = base64.b64decode(text, validate=True)
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    return hashlib.sha256(text.encode("utf-8")).digest()


def resolve_pricing_master_key(store_root: Path | None = None) -> tuple[str, bytes]:
    """Resolve the 32-byte AES-256 master key from env, key file, or controlled runtime store."""
    env_key = os.environ.get(_MASTER_KEY_ENV, "").strip()
    if env_key:
        return DEFAULT_KEY_ID, _decode_key_material(env_key)

    key_file_env = os.environ.get(_MASTER_KEY_FILE_ENV, "").strip()
    if key_file_env:
        key_path = Path(key_file_env)
        if not key_path.is_file():
            raise ProtectedPricingError("指定的分项报价加密密钥文件不存在。")
        return DEFAULT_KEY_ID, _decode_key_material(key_path.read_text(encoding="utf-8"))

    effective_root = store_root
    if effective_root is None:
        root_env = os.environ.get("COMPANY_BID_M2_ROOT", "").strip()
        if root_env:
            effective_root = Path(root_env)
    if effective_root is None:
        raise ProtectedPricingError("未配置分项报价加密主密钥或受控存储目录。")

    key_path = effective_root / _DEFAULT_STORE_KEY_REL
    if key_path.is_file():
        return DEFAULT_KEY_ID, _decode_key_material(key_path.read_text(encoding="utf-8"))

    key_path.parent.mkdir(parents=True, exist_ok=True)
    raw_key = os.urandom(32)
    encoded = base64.urlsafe_b64encode(raw_key).decode("ascii")
    tmp_path = key_path.with_suffix(".tmp")
    tmp_path.write_text(encoded + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, key_path)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return DEFAULT_KEY_ID, raw_key


def encrypt_pricing_payload(
    payload: dict[str, Any],
    *,
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Encrypt a structured itemized-pricing dict with AES-256-GCM."""
    key_id, key = resolve_pricing_master_key(store_root)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload_sha = hashlib.sha256(canonical).hexdigest()
    nonce = os.urandom(12)
    aad = f"company-bid:protected-pricing:{key_id}".encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, canonical, aad)
    items = payload.get("items") or []
    pages = sorted({int(p) for p in (payload.get("source_pages") or []) if isinstance(p, int) and p >= 1})
    return {
        "key_id": key_id,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
        "payload_sha256": payload_sha,
        "item_count": len(items),
        "source_pages": pages,
        "has_unit_prices": any(it.get("unit_price") is not None for it in items if isinstance(it, dict)),
        "has_invoice_lines": any(it.get("source") == "invoice_line" for it in items if isinstance(it, dict)),
    }


def decrypt_pricing_payload(
    record: dict[str, Any],
    *,
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Decrypt and verify integrity of a stored `contract_protected_pricing` row."""
    _, key = resolve_pricing_master_key(store_root)
    key_id = str(record.get("key_id") or DEFAULT_KEY_ID)
    nonce = base64.b64decode(str(record["nonce_b64"]))
    ciphertext = base64.b64decode(str(record["ciphertext_b64"]))
    aad = f"company-bid:protected-pricing:{key_id}".encode("utf-8")
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise ProtectedPricingError("分项报价密文解密失败（密钥不匹配或密文已损坏）。") from exc
    if hashlib.sha256(plaintext).hexdigest() != str(record.get("payload_sha256") or ""):
        raise ProtectedPricingError("分项报价明文摘要完整性校验失败。")
    return json.loads(plaintext.decode("utf-8"))


# ---------------------------------------------------------------------------
# Deterministic Local Parser & Redactor (Tables + Native e-VAT Invoices + Prose)
# ---------------------------------------------------------------------------

def _norm_header(cell: str) -> str:
    txt = unicodedata.normalize("NFKC", cell or "")
    return re.sub(r"\s+", "", txt)


def _clean_cell(cell: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", cell or "")).strip()


_NUM_RE = re.compile(r"^[¥￥]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:万元|万|元)?$")


def _parse_number(cell: str) -> float | None:
    s = unicodedata.normalize("NFKC", cell or "").strip()
    if not s:
        return None
    s = re.sub(r"\s+", "", s)
    m = _NUM_RE.match(s)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _is_separator_row(line: str) -> bool:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return False
    cells = [c.strip() for c in s[1:-1].split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def _split_md_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _join_md_row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


# Header matchers (normalized: NFKC + no whitespace)
_UNIT_PRICE_HEADER_RE = re.compile(
    r"(?:含税|不含税|未税|综合|固定|投标|控制|采购|签约|市场)?单价"
    r"|单项价格|单项报价|单项单价"
    r"|^(?:税价|含税价|不含税价)(?:[（(][^）)]*[）)])?$"
    r"|元/[套台支个件米项批次组根处吨km公里㎡m]"
)
_LINE_TOTAL_HEADER_RE = re.compile(
    r"(?:含税|不含税|未税|分项|单项)?(?:合价|总价|金额|小计|报价)"
    r"|^(?:含总|税额|费用|总费用)(?:[（(][^）)]*[）)])?$"
)
_PARENT_PRICE_HEADER_RE = re.compile(
    r"^(?:价格|报价|费用|金额|价款|中标价|成交价|签约价|合同价)(?:[（(][^）)]*[）)])?$"
)
_SUBHEADER_PRICE_TOKENS = frozenset({
    "单价", "含税单价", "不含税单价", "单项价格", "单项报价", "单项单价", "单项金额",
    "总价", "含税总价", "不含税总价", "合价", "含税合价", "不含税合价",
    "金额", "税额", "小计", "税价", "含总",
})
_NAME_HEADER_RE = re.compile(r"(?:物资|货物|项目|产品|设备|材料|分项|服务|工程)名称|^名称$|^品名$|^分项$|工作内容|服务内容")
_SPEC_HEADER_RE = re.compile(r"规格|型号|材质|技术参数")
_UNIT_HEADER_RE = re.compile(r"^(?:计量)?单位$")
_QTY_HEADER_RE = re.compile(r"^(?:采购|采购|工程|收货)?数量(?:[（(][^）)]*[）)])?$|^工程量")
_REMARK_HEADER_RE = re.compile(r"^备注$|^说明$")

_GRAND_TOTAL_ROW_RE = re.compile(
    r"^(?:合\s*计|总\s*计|价税合计|合同总价|合同金额|总金额|不含税总价|含税总价|不含税合计|含税合计|合计总价|总价\s*[:：]|小计\s*[（(]总)"
)
_KNOWN_UNITS = frozenset({
    "套", "台", "支", "个", "件", "米", "m", "km", "公里", "项", "批", "次",
    "组", "根", "处", "吨", "t", "块", "副", "条", "口", "座", "点", "天",
    "月", "年", "kg", "千克", "平方米", "㎡", "m2", "m²", "立方米", "m³",
})


def _is_grand_total_row(cells: list[str]) -> bool:
    non_empty = [_norm_header(c) for c in cells if _norm_header(c)]
    if not non_empty:
        return False
    # Check first 3 non-empty cells (handles `| 5 | 合计 | ... |` and `| 总价：72600元 | ... |`)
    for token in non_empty[:3]:
        if _GRAND_TOTAL_ROW_RE.search(token):
            return True
    # Also check row where one cell says `合计` and another says `不含税总价` / `大写`
    joined = " ".join(non_empty)
    if any(k in joined for k in ("价税合计", "不含税总价", "含税总价", "合同总价", "合计总价")):
        return True
    if "合计" in non_empty[:4] and not any(u in non_empty for u in _KNOWN_UNITS):
        return True
    return False


def _detect_price_unit(headers: list[str], surrounding_text: str = "") -> str:
    joined = " ".join(_norm_header(h) for h in headers)
    if "万元" in joined or "(万)" in joined or "（万）" in joined:
        return "万元"
    if "元" in joined:
        return "元"
    if "万元" in surrounding_text[-120:]:
        return "万元"
    return "元"


def _analyze_table_header(rows: list[list[str]], surrounding_text: str = "") -> dict[str, Any] | None:
    """Locate real column header row(s) in the first 3 rows of a Markdown table."""
    if not rows:
        return None
    scan_limit = min(3, len(rows))
    for r_idx in range(scan_limit):
        row = rows[r_idx]
        if _is_grand_total_row(row):
            continue
        # Skip rows whose cells look like prose sentences with colons/values rather than headers
        if any(len(_norm_header(c)) > 26 or ("：" in c or ":" in c) for c in row):
            continue
        norms = [_norm_header(c) for c in row]
        unit_price_cols: list[int] = []
        line_total_cols: list[int] = []
        tax_cols: list[int] = []
        parent_price_cols: list[int] = []
        name_cols: list[int] = []
        spec_col: int | None = None
        unit_col: int | None = None
        qty_col: int | None = None
        remark_col: int | None = None

        for ci, h in enumerate(norms):
            if not h:
                continue
            if _UNIT_PRICE_HEADER_RE.search(h) and "方式" not in h and "形式" not in h:
                unit_price_cols.append(ci)
            elif _LINE_TOTAL_HEADER_RE.search(h) and "大写" not in h:
                if "税额" in h:
                    tax_cols.append(ci)
                else:
                    line_total_cols.append(ci)
            elif _PARENT_PRICE_HEADER_RE.search(h):
                parent_price_cols.append(ci)
            if _NAME_HEADER_RE.search(h):
                name_cols.append(ci)
            if spec_col is None and _SPEC_HEADER_RE.search(h):
                spec_col = ci
            if unit_col is None and _UNIT_HEADER_RE.search(h):
                unit_col = ci
            if qty_col is None and _QTY_HEADER_RE.search(h):
                qty_col = ci
            if remark_col is None and _REMARK_HEADER_RE.search(h):
                remark_col = ci

        data_start = r_idx + 1

        # Handle 2-row merged price header like `| 序号 | 项目名称 | 分项名称 | 数量 | 价格（万元） |  | 备注 |`
        # followed by `| 单价 | 总价 |  |  |  |  |  |` (PP-StructureV3 shifts colspan children left).
        if parent_price_cols and not unit_price_cols and not line_total_cols:
            pcol = parent_price_cols[0]
            # Span covers pcol and any immediately trailing empty header cells
            span = [pcol]
            nxt = pcol + 1
            while nxt < len(norms) and norms[nxt] == "":
                span.append(nxt)
                nxt += 1
            if r_idx + 1 < len(rows):
                sub_norms = [_norm_header(c) for c in rows[r_idx + 1]]
                sub_non_empty = [t for t in sub_norms if t]
                if sub_non_empty and all(t in _SUBHEADER_PRICE_TOKENS for t in sub_non_empty):
                    data_start = r_idx + 2
                    for offset, tok in enumerate(sub_non_empty):
                        target_col = span[offset] if offset < len(span) else (pcol + offset)
                        if target_col < len(row):
                            if "单价" in tok or "税价" in tok or "单项价" in tok or "单项报" in tok:
                                unit_price_cols.append(target_col)
                            elif "税额" in tok:
                                tax_cols.append(target_col)
                            else:
                                line_total_cols.append(target_col)
            if not unit_price_cols and not line_total_cols:
                if len(span) >= 2:
                    unit_price_cols.append(span[0])
                    line_total_cols.append(span[1])
                else:
                    line_total_cols.append(span[0])

        price_cols = sorted(set(unit_price_cols + line_total_cols + tax_cols))
        if price_cols:
            # Make sure this isn't a 1-column summary or signature box without data rows
            return {
                "header_row_idx": r_idx,
                "data_start": data_start,
                "col_count": len(row),
                "unit_price_cols": unit_price_cols,
                "line_total_cols": line_total_cols,
                "tax_cols": tax_cols,
                "price_cols": price_cols,
                "name_cols": name_cols,
                "spec_col": spec_col,
                "unit_col": unit_col,
                "qty_col": qty_col,
                "remark_col": remark_col,
                "price_unit": _detect_price_unit(row, surrounding_text),
            }
    return None


def _infer_headerless_pricing_table(
    rows: list[list[str]],
    prev_ctx: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Detect headerless continuation pricing tables (e.g. page 2+ of a split contract schedule)."""
    if not rows:
        return None
    col_count = len(rows[0])

    # Strategy A: Inherit column mapping from previous page's pricing table when col count matches
    if prev_ctx is not None and abs(int(prev_ctx["col_count"]) - col_count) <= 1:
        first_non_total = next((r for r in rows if not _is_grand_total_row(r)), None)
        if first_non_total is not None:
            pcols = [c for c in prev_ctx["price_cols"] if c < len(first_non_total)]
            if pcols and any(_parse_number(first_non_total[c]) is not None for c in pcols):
                # Require col 0 looks like a continuation item index or name (not a header word)
                c0 = _norm_header(first_non_total[0])
                if re.fullmatch(r"\d{1,3}", c0) or (
                    prev_ctx.get("unit_col") is not None
                    and prev_ctx["unit_col"] < len(first_non_total)
                    and _norm_header(first_non_total[prev_ctx["unit_col"]]).lower() in _KNOWN_UNITS
                ):
                    return {
                        **prev_ctx,
                        "header_row_idx": -1,
                        "data_start": 0,
                        "col_count": col_count,
                        "unit_price_cols": [c for c in prev_ctx["unit_price_cols"] if c < col_count],
                        "line_total_cols": [c for c in prev_ctx["line_total_cols"] if c < col_count],
                        "tax_cols": [c for c in prev_ctx["tax_cols"] if c < col_count],
                        "price_cols": pcols,
                    }

    # Strategy B: Self-contained arithmetic detection (qty * unit_price == line_total) across rows
    candidate_hits: dict[tuple[int, int, int], int] = {}
    unit_col_guess: int | None = None
    for row in rows:
        if _is_grand_total_row(row) or len(row) < 4:
            continue
        nums: dict[int, float] = {}
        for ci, cell in enumerate(row):
            val = _parse_number(cell)
            if val is not None and val > 0:
                nums[ci] = val
            elif unit_col_guess is None and _norm_header(cell).lower() in _KNOWN_UNITS:
                unit_col_guess = ci
        # Look for triple (q_idx, up_idx, tot_idx) in ascending column order where q * up ≈ tot
        num_cols = sorted(nums)
        for i in range(len(num_cols)):
            qi = num_cols[i]
            if qi == 0:
                continue  # skip sequence number col 0
            q = nums[qi]
            for j in range(i + 1, len(num_cols)):
                upi = num_cols[j]
                up = nums[upi]
                for k in range(j + 1, len(num_cols)):
                    ti = num_cols[k]
                    tot = nums[ti]
                    if ti != upi + 1:
                        continue
                    # Reject trivial q=1 unless unit_col was seen or up >= 100
                    if q == 1 and unit_col_guess is None and up < 100:
                        continue
                    if abs(q * up - tot) <= max(0.05, 0.02 * tot):
                        key = (qi, upi, ti)
                        candidate_hits[key] = candidate_hits.get(key, 0) + 1
    if candidate_hits:
        best_triple, hit_count = max(candidate_hits.items(), key=lambda kv: kv[1])
        non_total_rows = sum(1 for r in rows if not _is_grand_total_row(r))
        if hit_count >= 1 and (hit_count >= 2 or unit_col_guess is not None or non_total_rows <= 2):
            qi, upi, ti = best_triple
            return {
                "header_row_idx": -1,
                "data_start": 0,
                "col_count": col_count,
                "unit_price_cols": [upi],
                "line_total_cols": [ti],
                "tax_cols": [],
                "price_cols": [upi, ti],
                "name_cols": [1] if col_count > 1 else [0],
                "spec_col": 2 if col_count > 2 and 2 not in (qi, upi, ti, unit_col_guess) else None,
                "unit_col": unit_col_guess,
                "qty_col": qi,
                "remark_col": (ti + 1) if (ti + 1) < col_count else None,
                "price_unit": "元",
            }
    return None


def _resolve_row_shift(row: list[str], meta: dict[str, Any]) -> int:
    """Detect left-shifted cells caused by merged `rowspan` columns in PP-StructureV3 Markdown output."""
    price_cols = meta["price_cols"]
    if any(c < len(row) and _parse_number(row[c]) is not None for c in price_cols):
        return 0
    trailing_empty = 0
    for cell in reversed(row):
        if not cell.strip():
            trailing_empty += 1
        else:
            break
    if trailing_empty <= 0:
        return 0
    for shift in range(1, min(trailing_empty, 3) + 1):
        shifted_pcols = [c - shift for c in price_cols if c - shift >= 0]
        if not shifted_pcols:
            continue
        pvals = [_parse_number(row[c]) for c in shifted_pcols]
        if not all(v is not None for v in pvals):
            continue
        # Validate arithmetic with shifted qty if available
        qty_col = meta.get("qty_col")
        if qty_col is not None and qty_col - shift >= 0 and len(pvals) >= 2:
            q = _parse_number(row[qty_col - shift])
            if q is not None and q > 0 and pvals[0] is not None and pvals[1] is not None:
                if abs(q * pvals[0] - pvals[1]) <= max(0.05, 0.02 * pvals[1]):
                    return shift
        # Even without qty arithmetic, accept if first cell is descriptive text (not seq int) and prices are numeric
        if not re.fullmatch(r"\d{1,3}", _norm_header(row[0])):
            return shift
    return 0


def _to_wan(val: float | None, price_unit: str) -> float | None:
    if val is None:
        return None
    if price_unit == "万元":
        return round(val, 6)
    return round(val / 10000.0, 6)


def _classify_table_source(filename: str, page_text: str) -> str:
    """Distinguish signed contract schedules from award notices and invoices to avoid double-counting."""
    fname = (filename or "").strip()
    head = (page_text or "")[:300]
    if any(k in fname for k in ("中标通知", "成交通知")) or any(k in head for k in ("中标通知书", "成交通知书")):
        return "award_notice_table"
    if "发票" in fname or any(k in head for k in ("电子发票", "增值税专用发票", "增值税普通发票")):
        return "invoice_table"
    return "contract_table"


def _process_markdown_tables(
    text: str,
    *,
    document_id: str,
    filename: str,
    page_no: int,
    prev_table_ctx: dict[str, Any] | None,
) -> tuple[str, list[dict[str, Any]], int, dict[str, Any] | None]:
    lines = text.splitlines()
    out_lines: list[str] = []
    extracted: list[dict[str, Any]] = []
    redacted_count = 0
    last_table_ctx = prev_table_ctx
    table_source = _classify_table_source(filename, text)
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if (
            line.strip().startswith("|")
            and line.strip().endswith("|")
            and i + 1 < n
            and _is_separator_row(lines[i + 1])
        ):
            sep_line = lines[i + 1]
            # Collect raw table rows (row 0 before sep, rows 1..k after sep)
            raw_rows: list[list[str]] = [_split_md_row(line)]
            j = i + 2
            while j < n and lines[j].strip().startswith("|") and lines[j].strip().endswith("|"):
                raw_rows.append(_split_md_row(lines[j]))
                j += 1

            surrounding = "\n".join(out_lines[-3:])
            meta = _analyze_table_header(raw_rows, surrounding)
            if meta is None:
                meta = _infer_headerless_pricing_table(raw_rows, last_table_ctx)

            if meta is None:
                out_lines.append(line)
                out_lines.append(sep_line)
                for r in raw_rows[1:]:
                    out_lines.append(_join_md_row(r))
                i = j
                continue

            last_table_ctx = meta
            new_rows = [list(r) for r in raw_rows]
            data_start = int(meta["data_start"])
            price_unit = str(meta.get("price_unit") or "元")

            for r_idx in range(data_start, len(new_rows)):
                row = new_rows[r_idx]
                if _is_grand_total_row(row):
                    continue
                shift = _resolve_row_shift(row, meta)
                eff_up_cols = [c - shift for c in meta["unit_price_cols"] if 0 <= c - shift < len(row)]
                eff_tot_cols = [c - shift for c in meta["line_total_cols"] if 0 <= c - shift < len(row)]
                eff_tax_cols = [c - shift for c in meta["tax_cols"] if 0 <= c - shift < len(row)]
                eff_price_cols = sorted(set(eff_up_cols + eff_tot_cols + eff_tax_cols))
                if not eff_price_cols:
                    continue

                unit_price_val = next((_parse_number(row[c]) for c in eff_up_cols if _parse_number(row[c]) is not None), None)
                line_total_val = next((_parse_number(row[c]) for c in eff_tot_cols if _parse_number(row[c]) is not None), None)
                if unit_price_val is None and line_total_val is None:
                    # Still redact numeric tax cells if present, otherwise skip blank/note rows
                    has_any_num = any(_parse_number(row[c]) is not None for c in eff_price_cols)
                    if not has_any_num:
                        continue

                # Extract item metadata BEFORE redacting
                name_parts: list[str] = []
                for nc in meta.get("name_cols") or []:
                    enc = nc - shift
                    if 0 <= enc < len(row):
                        v = _clean_cell(row[enc])
                        if v and v not in name_parts:
                            name_parts.append(v)
                if not name_parts:
                    # Fallback to first non-numeric descriptive cell before price cols
                    for ci, cell in enumerate(row):
                        if ci in eff_price_cols:
                            break
                        v = _clean_cell(cell)
                        if v and not re.fullmatch(r"\d{1,3}", v) and v.lower() not in _KNOWN_UNITS:
                            name_parts.append(v)
                            break
                item_name = " / ".join(name_parts)[:240]

                spec = ""
                if meta.get("spec_col") is not None:
                    sc = int(meta["spec_col"]) - shift
                    if 0 <= sc < len(row):
                        spec = _clean_cell(row[sc])[:200]
                unit = ""
                if meta.get("unit_col") is not None:
                    uc = int(meta["unit_col"]) - shift
                    if 0 <= uc < len(row):
                        unit = _clean_cell(row[uc])[:30]
                qty_val: float | None = None
                if meta.get("qty_col") is not None:
                    qc = int(meta["qty_col"]) - shift
                    if 0 <= qc < len(row):
                        qty_val = _parse_number(row[qc])
                remark = ""
                if meta.get("remark_col") is not None:
                    rc = int(meta["remark_col"]) - shift
                    if 0 <= rc < len(row):
                        remark = _clean_cell(row[rc])[:160]

                # Infer line_total from qty * unit_price if only unit_price existed
                eff_total = line_total_val
                if eff_total is None and unit_price_val is not None and qty_val is not None and qty_val > 0:
                    eff_total = round(unit_price_val * qty_val, 4)

                extracted.append({
                    "source": table_source,
                    "document_id": document_id,
                    "filename": filename,
                    "page_no": page_no,
                    "item_name": item_name or "未命名分项",
                    "spec": spec,
                    "unit": unit,
                    "quantity": qty_val,
                    "unit_price": unit_price_val,
                    "line_total": eff_total,
                    "price_unit": price_unit,
                    "line_total_wan": _to_wan(eff_total, price_unit),
                    "remark": remark,
                })

                # Redact price cells in place
                row_redacted = False
                for c in eff_price_cols:
                    if _parse_number(row[c]) is not None:
                        row[c] = REDACTED_PRICING_TOKEN
                        row_redacted = True
                if row_redacted:
                    redacted_count += 1

            # Emit table back (row 0, separator, rows 1..)
            out_lines.append(_join_md_row(new_rows[0]))
            out_lines.append(sep_line)
            for r in new_rows[1:]:
                out_lines.append(_join_md_row(r))
            i = j
            continue

        out_lines.append(line)
        i += 1

    return "\n".join(out_lines), extracted, redacted_count, last_table_ctx


# ---------------------------------------------------------------------------
# Pass 2: Chinese Native e-VAT Invoice Line Parser & Redactor
# ---------------------------------------------------------------------------

_INVOICE_MARKER_RE = re.compile(r"电子发票|增值税专用发票|增值税普通发票|发票号码")
# Visual left-to-right layout produced by pypdfium2 (`unit qty unit_price amount rate% tax`)
_INVOICE_LINE_VISUAL_ORDER_RE = re.compile(
    r"(?:^|\s)([\u4e00-\u9fffA-Za-z²³]{1,6})\s+"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s+"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s+"
    r"([0-9][0-9,]*\.[0-9]{2})\s+"
    r"(\d{1,2}%|免税|不征税)\s+"
    r"([0-9][0-9,]*\.[0-9]{2})\s*$"
)
# Glued layout produced by pypdf (`rate%unit amount tax+unit_price+qty`)
_INVOICE_LINE_TAIL_RE = re.compile(
    r"((?:\d{1,2}%|免税|不征税)\s*[\u4e00-\u9fffA-Za-z²³]{0,6})\s+"
    r"([0-9][0-9,]*\.[0-9]{2})\s+"
    r"([0-9][0-9.,]*(?:\s+[0-9][0-9.,]*){0,3})\s*$"
)
_INVOICE_ITEM_HEAD_RE = re.compile(r"^\*\s*[^*\n]{1,30}\*")


def _compact_spaced_digits(line: str) -> str:
    """Collapse pypdf intra-number single-digit spacing like `1 3 %个 4 4 2 . 4 8` without merging normal numbers."""
    if len(re.findall(r"(?:(?<=\s)|^)\d (?=\d(?:\s|\.|$))|\d\s+\.\s+\d", line)) < 3:
        return line
    s = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", line)
    s = re.sub(r"(\.\d) (\d)", r"\1\2", s)
    # Mark ONLY the separator after the first `.dd` following `%` (end of `amount`, before `tax`)
    pct_pos = s.find("%")
    if pct_pos >= 0:
        head, tail = s[:pct_pos], s[pct_pos:]
        tail = re.sub(r"(\.\d{2}) (?=\d)", lambda m: m.group(1) + "\x00", tail, count=1)
        s = head + tail
    else:
        s = re.sub(r"(\.\d{2}) (?=\d)", lambda m: m.group(1) + "\x00", s, count=1)
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"(?<=\d) (?=[\d%])", "", s)
        s = re.sub(r"(?<=\.) (?=\d)", "", s)
    return s.replace("\x00", " ")


def _decode_glued_invoice_tail(amount: float, rate_str: str, tail: str) -> tuple[float | None, float | None, float | None]:
    """Decode `tax`, `unit_price`, and `quantity` from native pypdf e-VAT invoice lines.

    Example real tail from Chinese digital VAT invoices:
      amount=14867.26, rate='13%', tail='1932.743716.814159292044'
      -> tax=1932.74, unit_price=3716.81415929204, qty=4
    """
    parts = tail.split()
    if len(parts) >= 2:
        nums = [_parse_number(p) for p in parts]
        tax = nums[0] if len(nums) > 0 else None
        up = nums[1] if len(nums) > 1 else None
        qty = nums[2] if len(nums) > 2 else None
        return tax, up, qty

    raw = tail.strip().replace(",", "")
    m_rate = re.match(r"(\d{1,2})%", rate_str)
    rate = (int(m_rate.group(1)) / 100.0) if m_rate else None

    tax_val: float | None = None
    rem = raw
    if rate is not None:
        expected_tax = round(amount * rate, 2)
        for delta in (0.0, 0.01, -0.01, 0.02, -0.02):
            cand = f"{expected_tax + delta:.2f}"
            if raw.startswith(cand):
                tax_val = round(expected_tax + delta, 2)
                rem = raw[len(cand):]
                break
    if tax_val is None:
        m_tax = re.match(r"^(\d+\.\d{2})(.*)$", raw)
        if m_tax:
            tax_val = float(m_tax.group(1))
            rem = m_tax.group(2)

    if not rem:
        return tax_val, None, None

    # Solve glued `unit_price` + `qty` (e.g. `3716.81415929204` + `4`)
    best: tuple[float, float, float] | None = None  # (rel_err, unit_price, qty)
    for q_len in range(1, min(6, len(rem))):
        q_str = rem[-q_len:]
        up_str = rem[:-q_len]
        if not q_str.isdigit() or q_str.startswith("0"):
            continue
        try:
            q = float(int(q_str))
            up = float(up_str)
        except ValueError:
            continue
        if q <= 0 or up <= 0:
            continue
        rel_err = abs(up * q - amount) / max(amount, 1.0)
        if rel_err <= 0.015:
            if best is None or rel_err < best[0]:
                best = (rel_err, up, q)
    if best is not None:
        return tax_val, round(best[1], 6), best[2]

    up_only = _parse_number(rem)
    return tax_val, up_only, None


def _process_native_vat_invoice(
    text: str,
    *,
    document_id: str,
    filename: str,
    page_no: int,
) -> tuple[str, list[dict[str, Any]], int]:
    if not _INVOICE_MARKER_RE.search(text):
        return text, [], 0
    lines = text.splitlines()
    out_lines: list[str] = []
    extracted: list[dict[str, Any]] = []
    redacted_count = 0

    # Track the most recent `*tax_cat*item_name` header lines above the numeric tail
    current_item_lines: list[str] = []
    in_item_block = False

    for line in lines:
        stripped = line.strip()

        # Format A: pypdfium2 clean visual left-to-right layout (check raw line first!)
        #   e.g. `YH-DCW 套 2 7522.12389380531 15044.25 13% 1955.75`
        mv = _INVOICE_LINE_VISUAL_ORDER_RE.search(line)
        if mv:
            unit_part = mv.group(1).strip()
            qty_val = _parse_number(mv.group(2))
            up_val = _parse_number(mv.group(3))
            amount_val = float(mv.group(4).replace(",", ""))
            rate_part = mv.group(5).strip()
            tax_val = float(mv.group(6).replace(",", ""))
            prefix = line[:mv.start()].strip()

            if _INVOICE_ITEM_HEAD_RE.match(stripped):
                item_name = prefix
                spec_part = ""
            else:
                item_name = " ".join(current_item_lines).strip() or prefix or "发票明细项"
                spec_part = prefix

            gross_total = round(amount_val + tax_val, 2)
            clean_name = re.sub(r"^\*\s*[^*]+\*\s*", "", item_name).strip() or item_name
            extracted.append({
                "source": "invoice_line",
                "document_id": document_id,
                "filename": filename,
                "page_no": page_no,
                "item_name": clean_name[:240],
                "spec": spec_part[:200],
                "unit": unit_part[:20],
                "quantity": qty_val,
                "unit_price": up_val,
                "unit_price_tax_excluded": True,
                "line_total": gross_total,
                "line_total_net": amount_val,
                "tax_amount": tax_val,
                "tax_rate": rate_part,
                "price_unit": "元",
                "line_total_wan": _to_wan(gross_total, "元"),
                "remark": "",
            })
            lead = f"{prefix} " if prefix else ""
            out_lines.append(f"{lead}{unit_part} {mv.group(2)} {REDACTED_PRICING_TOKEN} {rate_part}".strip())
            redacted_count += 1
            current_item_lines = []
            in_item_block = False
            continue

        # Format B: pypdf glued tail layout
        norm_line = _compact_spaced_digits(line)
        m = _INVOICE_LINE_TAIL_RE.search(norm_line)
        if m:
            rate_unit = m.group(1).strip()
            amount_str = m.group(2).replace(",", "")
            tail_str = m.group(3).strip()
            prefix = norm_line[:m.start()].strip()

            if _INVOICE_ITEM_HEAD_RE.match(stripped):
                # Item header and numeric tail are on the same line: use ONLY prefix before rate/amount
                item_name = prefix
                spec_part = ""
            else:
                item_name = " ".join(current_item_lines).strip() or prefix or "发票明细项"
                spec_part = prefix

            amount_val = float(amount_str)
            m_ru = re.match(r"(\d{1,2}%|免税|不征税)\s*(.*)$", rate_unit)
            rate_part = m_ru.group(1) if m_ru else rate_unit
            unit_part = (m_ru.group(2) if m_ru else "").strip()
            tax_val, up_val, qty_val = _decode_glued_invoice_tail(amount_val, rate_part, tail_str)

            # Tax-inclusive line total for consistent comparison against contract totals
            gross_total = round(amount_val + (tax_val or 0.0), 2)
            # Strip `*税目*` prefix cleanly for readable name while preserving full meaning
            clean_name = re.sub(r"^\*\s*[^*]+\*\s*", "", item_name).strip() or item_name

            extracted.append({
                "source": "invoice_line",
                "document_id": document_id,
                "filename": filename,
                "page_no": page_no,
                "item_name": clean_name[:240],
                "spec": spec_part[:200],
                "unit": unit_part[:20],
                "quantity": qty_val,
                "unit_price": up_val,
                "unit_price_tax_excluded": True,
                "line_total": gross_total,
                "line_total_net": amount_val,
                "tax_amount": tax_val,
                "tax_rate": rate_part,
                "price_unit": "元",
                "line_total_wan": _to_wan(gross_total, "元"),
                "remark": "",
            })

            new_line = f"{norm_line[:m.start()]}{rate_unit} {REDACTED_PRICING_TOKEN}".strip()
            out_lines.append(new_line)
            redacted_count += 1
            current_item_lines = []
            in_item_block = False
            continue

        if _INVOICE_ITEM_HEAD_RE.match(stripped):
            current_item_lines = [stripped]
            in_item_block = True
        elif in_item_block and stripped and len(current_item_lines) < 4:
            current_item_lines.append(stripped)
        out_lines.append(line)

    return "\n".join(out_lines), extracted, redacted_count


# ---------------------------------------------------------------------------
# Pass 3: Prose / Inline Unit Price Redactor (Outside Tables)
# ---------------------------------------------------------------------------

_INLINE_UNIT_PRICE_RE = re.compile(
    r"((?:含税|不含税|未税|综合|固定|投标)?单价|分项(?:报价|金额|合价))"
    r"(\s*[:：为是]?\s*)"
    r"(?:人民币\s*)?[¥￥]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|万|元|RMB)?"
    r"(?:\s*/\s*[\u4e00-\u9fffA-Za-z²³]+)?"
    r"(?:\s*[,，、;；]\s*(?:合价|小计|分项总价|总价|金额)\s*[:：为是]?\s*(?:人民币\s*)?[¥￥]?\s*[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:万元|万|元)?)?"
)

_INLINE_RATE_RE = re.compile(
    r"(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|元)\s*/\s*"
    r"(?:套|台|支|个|件|米|m|km|公里|项|批|组|根|吨|平方米|㎡|m2|m²|立方米|m³|千克|kg)"
)
_PENALTY_CONTEXT_RE = re.compile(r"违约金|罚款|处罚|扣除|扣款|赔偿|赔付|保额|滞纳金|保证金")


def _process_inline_unit_prices(
    text: str,
    *,
    document_id: str,
    filename: str,
    page_no: int,
) -> tuple[str, list[dict[str, Any]], int]:
    lines = text.splitlines()
    out_lines: list[str] = []
    extracted: list[dict[str, Any]] = []
    redacted_count = 0

    for line in lines:
        s = line.strip()
        # Never touch Markdown table lines already processed in Pass 1
        if s.startswith("|") and s.endswith("|"):
            out_lines.append(line)
            continue

        def _sub_labeled(m: re.Match) -> str:
            nonlocal redacted_count
            redacted_count += 1
            num = _parse_number(m.group(3))
            p_unit = "万元" if (m.group(4) or "") in {"万元", "万"} else "元"
            snippet = _clean_cell(line)[:160]
            extracted.append({
                "source": "inline_prose",
                "document_id": document_id,
                "filename": filename,
                "page_no": page_no,
                "item_name": snippet[:120],
                "spec": "",
                "unit": "",
                "quantity": None,
                "unit_price": num,
                "line_total": None,
                "price_unit": p_unit,
                "line_total_wan": None,
                "remark": "",
            })
            return f"{m.group(1)}{m.group(2)}{REDACTED_PRICING_TOKEN}"

        def _sub_rate(m: re.Match) -> str:
            nonlocal redacted_count
            redacted_count += 1
            num = _parse_number(m.group(1))
            p_unit = "万元" if (m.group(2) or "") == "万元" else "元"
            extracted.append({
                "source": "inline_prose",
                "document_id": document_id,
                "filename": filename,
                "page_no": page_no,
                "item_name": _clean_cell(line)[:120],
                "spec": "",
                "unit": "",
                "quantity": None,
                "unit_price": num,
                "line_total": None,
                "price_unit": p_unit,
                "line_total_wan": None,
                "remark": "",
            })
            return REDACTED_PRICING_TOKEN

        updated = _INLINE_UNIT_PRICE_RE.sub(_sub_labeled, line)
        if not _PENALTY_CONTEXT_RE.search(line):
            updated = _INLINE_RATE_RE.sub(_sub_rate, updated)
        out_lines.append(updated)

    return "\n".join(out_lines), extracted, redacted_count


def redact_itemized_pricing_text(
    text: str,
    *,
    document_id: str = "",
    filename: str = "",
    page_no: int = 1,
    prev_table_ctx: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], int, dict[str, Any] | None]:
    """Extract itemized pricing rows locally and return redacted text preserving grand totals."""
    if not text:
        return "", [], 0, prev_table_ctx

    t1, items1, cnt1, next_ctx = _process_markdown_tables(
        text, document_id=document_id, filename=filename, page_no=page_no, prev_table_ctx=prev_table_ctx
    )
    t2, items2, cnt2 = _process_native_vat_invoice(
        t1, document_id=document_id, filename=filename, page_no=page_no
    )
    t3, items3, cnt3 = _process_inline_unit_prices(
        t2, document_id=document_id, filename=filename, page_no=page_no
    )
    if text.endswith("\n") and not t3.endswith("\n"):
        t3 += "\n"
    return t3, [*items1, *items2, *items3], cnt1 + cnt2 + cnt3, next_ctx


def extract_and_redact_pages(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Process an ordered list of `{document_id, filename, page_no, text}` across pages of a contract.

    Carries Markdown table column context across consecutive pages of the same document so
    headerless cross-page continuation pricing schedules are also cleanly extracted and redacted.
    """
    redacted_by_key: dict[tuple[str, int], str] = {}
    all_items: list[dict[str, Any]] = []
    source_pages: set[int] = set()
    total_redacted = 0
    prev_ctx_by_doc: dict[str, dict[str, Any] | None] = {}

    ordered = sorted(
        pages,
        key=lambda p: (str(p.get("document_id") or ""), int(p.get("page_no") or 1)),
    )
    for pg in ordered:
        doc_id = str(pg.get("document_id") or "")
        pno = int(pg.get("page_no") or 1)
        fname = str(pg.get("filename") or "")
        raw_text = str(pg.get("text") or "")
        redacted, items, cnt, next_ctx = redact_itemized_pricing_text(
            raw_text,
            document_id=doc_id,
            filename=fname,
            page_no=pno,
            prev_table_ctx=prev_ctx_by_doc.get(doc_id),
        )
        prev_ctx_by_doc[doc_id] = next_ctx
        redacted_by_key[(doc_id, pno)] = redacted
        if items:
            all_items.extend(items)
            source_pages.add(pno)
        total_redacted += cnt

    return {
        "redacted_by_key": redacted_by_key,
        "items": all_items,
        "source_pages": sorted(source_pages),
        "redacted_count": total_redacted,
    }


def sanitize_sub_item_summary(text: str) -> str:
    """Strip any residual unit price or inline sub-item quote before storing/embedding summaries."""
    if not text:
        return ""
    cleaned, _, _, _ = redact_itemized_pricing_text(text)
    cleaned = cleaned.replace(REDACTED_PRICING_TOKEN, "").strip()
    cleaned = re.sub(r"[,，、;；\s]*[,，、;；]\s*(?=[。；;]|$)", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,，、;；")
    return cleaned


# ---------------------------------------------------------------------------
# PostgreSQL Persistence & Two-Tier Audited LLM Query Service
# ---------------------------------------------------------------------------

def upsert_protected_pricing(
    conn,
    entity_id: str,
    *,
    items: list[dict[str, Any]],
    source_pages: list[int],
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Encrypt and upsert itemized pricing rows for an archive entity."""
    if not items:
        conn.execute("DELETE FROM contract_protected_pricing WHERE entity_id = %s", (entity_id,))
        return {"entity_id": entity_id, "stored": False, "item_count": 0, "source_pages": []}

    payload = {
        "schema": "bid.protected-pricing.v1",
        "entity_id": entity_id,
        "extracted_at": datetime.now(timezone.utc).isoformat(),
        "source_pages": sorted({int(p) for p in source_pages if isinstance(p, int) and p >= 1}),
        "items": items,
    }
    sealed = encrypt_pricing_payload(payload, store_root=store_root)
    conn.execute(
        """INSERT INTO contract_protected_pricing (
               entity_id, key_id, nonce_b64, ciphertext_b64, payload_sha256,
               item_count, source_pages, has_unit_prices, has_invoice_lines, updated_at
           ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
           ON CONFLICT (entity_id) DO UPDATE SET
               key_id = EXCLUDED.key_id,
               nonce_b64 = EXCLUDED.nonce_b64,
               ciphertext_b64 = EXCLUDED.ciphertext_b64,
               payload_sha256 = EXCLUDED.payload_sha256,
               item_count = EXCLUDED.item_count,
               source_pages = EXCLUDED.source_pages,
               has_unit_prices = EXCLUDED.has_unit_prices,
               has_invoice_lines = EXCLUDED.has_invoice_lines,
               updated_at = clock_timestamp()""",
        (
            entity_id,
            sealed["key_id"],
            sealed["nonce_b64"],
            sealed["ciphertext_b64"],
            sealed["payload_sha256"],
            sealed["item_count"],
            sealed["source_pages"],
            sealed["has_unit_prices"],
            sealed["has_invoice_lines"],
        ),
    )
    return {
        "entity_id": entity_id,
        "stored": True,
        "item_count": sealed["item_count"],
        "source_pages": sealed["source_pages"],
        "has_unit_prices": sealed["has_unit_prices"],
        "has_invoice_lines": sealed["has_invoice_lines"],
    }


def _record_access_audit(
    conn,
    *,
    actor_id: str,
    channel: str,
    context_id: str,
    entity_id: str,
    access_tier: str,
    authorized: bool,
    reason: str,
    query_params: dict[str, Any],
) -> None:
    conn.execute(
        """INSERT INTO protected_pricing_access_audit (
               actor_id, channel, context_id, entity_id, access_tier,
               authorized, reason, query_params
           ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            (actor_id or "system")[:128],
            channel,
            (context_id or "unknown")[:128],
            entity_id[:200],
            access_tier,
            bool(authorized),
            (reason or "")[:500],
            Jsonb(query_params or {}),
        ),
    )


def resolve_entity_id(
    conn,
    *,
    entity_id: str | None = None,
    group_key: str | None = None,
    category: str | None = None,
) -> dict[str, Any] | None:
    """Resolve active archive entity metadata by `entity_id` or `group_key`."""
    if entity_id:
        row = conn.execute(
            """SELECT entity_id, group_key, category, title, contract_code, amount_wan
                 FROM archive_entities
                WHERE entity_id = %s AND to_rev IS NULL
                LIMIT 1""",
            (entity_id,),
        ).fetchone()
        if row is not None:
            return dict(row)
        # Accept `group_key` passed into `entity_id` slot by LLM convenience
        group_key = entity_id
    if group_key:
        row = conn.execute(
            """SELECT entity_id, group_key, category, title, contract_code, amount_wan
                 FROM archive_entities
                WHERE group_key = %s AND (%s::text IS NULL OR category = %s) AND to_rev IS NULL
                ORDER BY (status = 'active') DESC
                LIMIT 1""",
            (group_key, category, category),
        ).fetchone()
        if row is not None:
            return dict(row)
    return None


def _select_canonical_items(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Avoid double-counting across signed contract schedules, award notices, and invoices."""
    for src in ("contract_table", "award_notice_table", "invoice_table", "invoice_line"):
        subset = [it for it in items if it.get("source") == src]
        if subset:
            return subset, src
    return list(items), "inline_prose"


def _normalize_kw_terms(keywords: list[str] | str | None) -> list[str]:
    if keywords is None:
        return []
    if isinstance(keywords, str):
        raw = re.split(r"[\s,，、/|]+", keywords)
    else:
        raw = [str(k) for k in keywords]
    out: list[str] = []
    for tok in raw:
        t = _norm_header(tok).casefold()
        if t and t not in out:
            out.append(t)
    return out


def _safe_item_view(idx: int, it: dict[str, Any]) -> dict[str, Any]:
    """Return a price-free item view with stable 1-based `item_index` for semantic alignment."""
    return {
        "item_index": idx,
        "item_name": sanitize_sub_item_summary(str(it.get("item_name") or "")),
        "spec": sanitize_sub_item_summary(str(it.get("spec") or "")),
        "unit": str(it.get("unit") or ""),
        "quantity": it.get("quantity"),
        "page_no": it.get("page_no"),
        "remark": sanitize_sub_item_summary(str(it.get("remark") or "")),
    }


def query_protected_pricing_check(
    conn,
    *,
    entity_id: str | None = None,
    group_key: str | None = None,
    keywords: list[str] | str | None = None,
    item_indices: list[int] | None = None,
    min_amount_wan: float | None = None,
    include_category_subtotal: bool = True,
    items_offset: int = 0,
    items_limit: int = 30,
    actor_id: str,
    channel: str,
    context_id: str,
    reason: str = "",
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Tier-1 zero-leak intranet pricing check.

    Decrypts inside the intranet server and evaluates keyword or exact 1-based
    `item_indices` + subtotal threshold conditions. Never returns individual unit
    prices or single-item prices. Supports paginated price-free catalog browsing
    and automatic `catalog_preview` fallback on zero keyword matches so the caller
    can align differing discipline/item terminology and re-query with `item_indices`.
    """
    ent = resolve_entity_id(conn, entity_id=entity_id, group_key=group_key)
    if ent is None:
        return {"found": False, "error": "未找到对应的合同档案，请先检索确认 entity_id 或 group_key。"}

    eid = ent["entity_id"]
    terms = _normalize_kw_terms(keywords)
    raw_indices = list(item_indices) if item_indices else []
    offset = items_offset if (type(items_offset) is int and items_offset >= 0) else 0
    limit = min(items_limit, 100) if (type(items_limit) is int and items_limit >= 1) else 30

    _record_access_audit(
        conn,
        actor_id=actor_id,
        channel=channel,
        context_id=context_id,
        entity_id=eid,
        access_tier="threshold_check",
        authorized=True,
        reason=reason,
        query_params={
            "keywords": terms,
            "item_indices": raw_indices,
            "min_amount_wan": min_amount_wan,
            "items_offset": offset,
            "items_limit": limit,
        },
    )

    if terms and raw_indices:
        return {
            "found": True,
            "access_tier": "threshold_check",
            "unit_prices_disclosed": False,
            "entity_id": eid,
            "group_key": ent["group_key"],
            "title": ent["title"],
            "error": "keywords 与 item_indices 不可同时传入；请二选一（先空参浏览无价品名目录，再传精确 item_indices 核算）。",
        }

    row = conn.execute(
        """SELECT entity_id, key_id, nonce_b64, ciphertext_b64, payload_sha256,
                  item_count, source_pages, has_unit_prices, has_invoice_lines
             FROM contract_protected_pricing
            WHERE entity_id = %s""",
        (eid,),
    ).fetchone()
    if row is None or int(row["item_count"] or 0) == 0:
        return {
            "found": True,
            "entity_id": eid,
            "group_key": ent["group_key"],
            "title": ent["title"],
            "contract_code": ent["contract_code"],
            "contract_amount_wan": float(ent["amount_wan"]) if ent.get("amount_wan") is not None else None,
            "has_protected_pricing": False,
            "message": "该合同未提取到加密分项报价表（可能为纯总价合同、尚未重新识别，或原件无分项表）。",
        }

    payload = decrypt_pricing_payload(dict(row), store_root=store_root)
    canonical_items, data_source = _select_canonical_items(payload.get("items") or [])
    total_count = len(canonical_items)

    if raw_indices:
        invalid = [x for x in raw_indices if type(x) is not int or not (1 <= x <= total_count)]
        if invalid:
            return {
                "found": True,
                "access_tier": "threshold_check",
                "unit_prices_disclosed": False,
                "entity_id": eid,
                "group_key": ent["group_key"],
                "title": ent["title"],
                "total_item_count": total_count,
                "error": f"item_indices 包含无效或越界行号（有效范围 1..{total_count}）：{invalid[:10]}",
            }
        selection_mode = "item_indices"
        selected_indices = sorted(set(raw_indices))
        matched_indexed = [(idx, canonical_items[idx - 1]) for idx in selected_indices]
    elif terms:
        selection_mode = "keywords"
        matched_indexed = []
        for idx, it in enumerate(canonical_items, 1):
            hay = _norm_header(f"{it.get('item_name', '')} {it.get('spec', '')} {it.get('remark', '')}").casefold()
            if any(t in hay for t in terms):
                matched_indexed.append((idx, it))
    else:
        selection_mode = "catalog_all"
        matched_indexed = [(idx, it) for idx, it in enumerate(canonical_items, 1)]

    known_totals_wan = [float(it["line_total_wan"]) for _, it in matched_indexed if it.get("line_total_wan") is not None]
    subtotal_wan = round(sum(known_totals_wan), 4) if known_totals_wan else None
    meets_threshold: bool | None = None
    if min_amount_wan is not None:
        if subtotal_wan is not None:
            meets_threshold = subtotal_wan >= float(min_amount_wan)
        else:
            meets_threshold = None

    # Protect single-item exact price from division attack (`subtotal / qty = unit_price`):
    # only expose exact aggregate subtotal when >= 2 items are summed together.
    exposed_subtotal_wan: float | None = None
    subtotal_withheld_reason: str | None = None
    if include_category_subtotal and subtotal_wan is not None:
        if len(known_totals_wan) >= 2:
            exposed_subtotal_wan = subtotal_wan
        else:
            subtotal_withheld_reason = "仅命中单条明细，为防止按数量反推单价已隐去明细金额；阈值判断结果仍准确有效。"

    page_slice = matched_indexed[offset : offset + limit]
    safe_items = [_safe_item_view(idx, it) for idx, it in page_slice]
    next_items_offset = (offset + limit) if (offset + limit) < len(matched_indexed) else None

    result: dict[str, Any] = {
        "found": True,
        "access_tier": "threshold_check",
        "selection_mode": selection_mode,
        "unit_prices_disclosed": False,
        "entity_id": eid,
        "group_key": ent["group_key"],
        "title": ent["title"],
        "contract_code": ent["contract_code"],
        "contract_amount_wan": float(ent["amount_wan"]) if ent.get("amount_wan") is not None else None,
        "has_protected_pricing": True,
        "data_source": data_source,
        "total_item_count": total_count,
        "matched_item_count": len(matched_indexed),
        "items_offset": offset,
        "items_limit": limit,
        "next_items_offset": next_items_offset,
        "matched_items": safe_items,
        "min_amount_wan": min_amount_wan,
        "meets_threshold": meets_threshold,
        "matched_category_subtotal_wan": exposed_subtotal_wan,
        "subtotal_withheld_reason": subtotal_withheld_reason,
        "source_pages": list(row["source_pages"] or []),
        "security_note": "已在内网完成解密核验，未向外暴露逐项单价或单条分项报价；专业归类边界以经办人工核对为准。",
    }

    if selection_mode == "keywords" and not matched_indexed and canonical_items:
        result["catalog_preview"] = [_safe_item_view(idx, it) for idx, it in enumerate(canonical_items[:limit], 1)]
        result["catalog_next_offset"] = limit if total_count > limit else None
        result["next_step_hint"] = (
            "关键词未命中任何明细（可能是合同品名/专业叫法与招标口径不同）。"
            "已随本次响应返回无价品名目录 catalog_preview（零单价外发）；"
            "若总条数超出本页，请不传 keywords 并传 items_offset 翻页看全。"
            "请按语义挑选属于目标专业的 item_index，再次调用并传入 item_indices 与 min_amount_wan 完成内网精确核算。"
        )
    elif selection_mode == "keywords" and 0 < len(matched_indexed) < total_count:
        result["next_step_hint"] = (
            f"本合同共 {total_count} 条明细，当前关键词命中 {len(matched_indexed)} 条；"
            "如合同中可能存在不同叫法的同专业条目，可不传 keywords 与 item_indices 浏览无价品名目录，再用 item_indices 精确合并核算。"
        )
    elif selection_mode == "catalog_all" and min_amount_wan is None:
        result["next_step_hint"] = (
            "当前为无价品名目录（零单价外发）。请根据语义选出属于目标专业的 item_index，"
            "再次调用传入 item_indices（与 min_amount_wan）完成内网精确加总核验。"
        )

    return result


def read_protected_pricing_detail(
    conn,
    *,
    entity_id: str | None = None,
    group_key: str | None = None,
    authorized: bool,
    actor_id: str,
    channel: str,
    context_id: str,
    reason: str,
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Tier-2 explicitly authorized & audited plaintext itemized-pricing lookup."""
    ent = resolve_entity_id(conn, entity_id=entity_id, group_key=group_key)
    if ent is None:
        return {"found": False, "authorized": bool(authorized), "error": "未找到对应的合同档案，请先检索确认 entity_id 或 group_key。"}

    eid = ent["entity_id"]
    clean_reason = (reason or "").strip()
    is_allowed = bool(authorized and clean_reason)
    _record_access_audit(
        conn,
        actor_id=actor_id,
        channel=channel,
        context_id=context_id,
        entity_id=eid,
        access_tier="plaintext_detail",
        authorized=is_allowed,
        reason=clean_reason,
        query_params={"requested_entity_id": eid},
    )

    if not authorized:
        return {
            "found": True,
            "authorized": False,
            "entity_id": eid,
            "group_key": ent["group_key"],
            "title": ent["title"],
            "error": (
                "当前会话/任务未开启「允许解密查看分项报价明细」授权。"
                "如只需判断某专业分项是否满足金额门槛，请直接改用默认开放的零外发条件核验工具；"
                "如确需查看逐项单价，请提示经办人在界面显式开启本次解密授权后再试。"
            ),
        }

    if not clean_reason:
        return {
            "found": True,
            "authorized": False,
            "entity_id": eid,
            "error": "解密查看分项报价明细必须提供明确的查询原因（reason）。",
        }

    row = conn.execute(
        """SELECT entity_id, key_id, nonce_b64, ciphertext_b64, payload_sha256,
                  item_count, source_pages, has_unit_prices, has_invoice_lines
             FROM contract_protected_pricing
            WHERE entity_id = %s""",
        (eid,),
    ).fetchone()
    if row is None or int(row["item_count"] or 0) == 0:
        return {
            "found": True,
            "authorized": True,
            "entity_id": eid,
            "group_key": ent["group_key"],
            "title": ent["title"],
            "has_protected_pricing": False,
            "items": [],
            "message": "该合同暂无已加密的分项报价明细记录。",
        }

    payload = decrypt_pricing_payload(dict(row), store_root=store_root)
    return {
        "found": True,
        "authorized": True,
        "access_tier": "plaintext_detail",
        "entity_id": eid,
        "group_key": ent["group_key"],
        "title": ent["title"],
        "contract_code": ent["contract_code"],
        "contract_amount_wan": float(ent["amount_wan"]) if ent.get("amount_wan") is not None else None,
        "has_protected_pricing": True,
        "source_pages": list(row["source_pages"] or []),
        "items": payload.get("items") or [],
        "security_notice": "本次解密已记入审计日志；以下分项单价仅限当次核对回答，严禁写入公共档案摘要、向量库或未经脱敏直接贴入标书。",
    }
