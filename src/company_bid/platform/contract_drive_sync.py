"""Smart read-only corporate contract drive triage, Excel ledger join, and lazy-PDF incremental sync.

Designed for real multi-year corporate contract directories (e.g. 800+ contracts/year across
`YYYY年合同扫描件/HT-24-01` or `23-103` nested layouts) without requiring staff to reorganize folders:
- Source root is strictly READ-ONLY (refuses reports inside source; rejects escaping symlinks).
- Whitelist/blacklist triage keeps core bidding proof (contract PDF, invoices, acceptance/user proof,
  award notice, settlement) while auto-skipping operational clutter (备货单, 报价单, 发货单, 回签单,
  竣工文件分册, 财务结算资料).
- Same-source deduplication suppresses redundant `*_页面_001.jpg` exports next to a contract PDF and
  twin `.jpg`/`.png` copies next to a same-stem `.pdf`.
- Lazy PDF archival stores original PDFs once (zero full-page PNG explosion) and extracts native page
  count/text lazily into `archive_documents` / `archive_pages`.
- Optional Excel (`.xlsx`) / CSV contract ledger join (`合同统计`) aligns structured metadata
  (title, client, amount_wan, sign_year, project_manager, service_scope) by contract code.
- SHA-256 idempotent incremental sync skips already-imported files and preserves `human_verified` cards.
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import perf_counter
import unicodedata
from uuid import uuid4

from ..storage import _sync_directory, atomic_json
from ..tender_xlsx import read_workbook
from .archive_entities import (
    bump_catalog_revision,
    extract_discipline_tags,
    sync_entity_from_materials,
)
from .archive_index import group_id as archive_group_id
from .db import Database
from .library_m3 import Library, MaterialWrite, _register
from .uploads import FILE_TYPES, OTHER_FORMATS, IncomingFile, LibraryProblem, detect_type, safe_filename


SYNC_SCHEMA = "bid.contract-drive-sync.v1"
CORE_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg"})
JUNK_FILENAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store", "ehthumbs.db"})

# Top-level non-contract operational folders on a corporate contract-admin PC
TOP_LEVEL_SKIP_KEYWORDS = (
    "备货单", "发货单", "调账申请", "调账", "各平台发货", "合同价格审核",
    "合同收寄登记表", "合同统计", "技术规格书", "检验报告", "鉴定报告",
    "结算及送货要求", "投标项目明细", "应收账款", "变更申请单",
    "9000", "人员与资质测试包", "增量测试包",
)

# Subdirectories inside a single contract folder that contain non-bidding clutter or giant dossiers
CONTRACT_CLUTTER_DIR_KEYWORDS = (
    "竣工文件", "竣工图", "竣工资料", "财务结算资料", "结算资料",
    "回签单", "发货单", "备货单", "调账", "物流", "快递",
    "施工日志", "施工组织", "现场照片", "过程资料", "过程文件",
    "技术规格书", "数据单", "规格书",
)

# Filenames inside a contract folder that are non-bidding operational clutter
CONTRACT_CLUTTER_FILE_KEYWORDS = (
    "备货单", "发货单", "回签单", "回单", "收据", "调账", "二次报价", "报价单", "报价表",
    "成本测算", "审批表", "评审表", "项目评审", "会议纪要", "联系单", "周报", "月报",
    "日报", "考勤", "安全交底", "作废", "废标", "招标文件", "磋商文件", "询比文件",
)

YEAR_DIR_RE = re.compile(r"(?:^|[^0-9])(20[0-3]\d)(?:年|\s*[-~—至]\s*20[0-3]\d)?.*(?:合同|扫描)")
PRE_YEAR_DIR_RE = re.compile(r"(?:12年之前|2012之前|早期|历史老合同)")
TOPIC_CONTRACT_DIR_RE = re.compile(r"(?:储罐合同|专项合同|框架合同|施工合同|1\.1合同|年度合同|合同扫描件)")
PAGE_EXPORT_RE = re.compile(r"(?:_|-)页面[_-]?\d+$|(?:_|-)页[_-]?\d+$|(?:_|-)page[_-]?\d+$", re.I)
TWIN_SUFFIX_RE = re.compile(r"[_-]0{1,2}\d?$")

FORMAL_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(HT[-_ ]?\d{2,4}(?:[-_ ]?[A-Za-z]{1,4})?[-_ ]?\d{1,5})(?![A-Za-z0-9])", re.I)
SHORT_CODE_RE = re.compile(r"(?<!\d)((?:1\d|2\d)-\d{2,4})(?!\d)")
INVOICE_YUAN_RE = re.compile(r"(?:[¥￥]|发票)\s*([0-9][0-9,]*(?:\.\d{1,2})?)\s*(万)?")
_GENERIC_CONTRACT_TITLES = frozenset({
    "合同", "采购合同", "框架采购合同", "框架合同", "购销合同", "产品购销合同",
    "销售合同", "施工合同", "技术服务合同", "订货单", "采购订单", "订单", "补货单",
})

_LEDGER_HEADER_ALIASES = {
    "contract_code": ("合同编号", "合同号", "正式合同号", "合同编码", "编号"),
    "short_code": ("简码", "短号", "简称编号", "内部编号", "旧编号"),
    "title": ("项目名称", "合同名称", "工程名称", "项目简称", "标的"),
    "client_name": ("甲方/业主", "业主/采购单位", "采购单位", "甲方", "业主", "客户名称", "发包人", "委托单位"),
    "client_contact_name": ("发包人联系人", "业主联系人", "甲方联系人", "客户联系人", "联系人"),
    "client_contact_phone": ("发包人联系电话", "发包人电话", "业主联系电话", "业主电话", "甲方电话", "甲方联系电话", "联系电话"),
    "amount": ("合同金额(万元)", "合同金额（万元）", "金额(万元)", "金额（万元）", "合同金额(元)", "合同金额（元）", "含税金额", "合同金额", "合同总价", "金额"),
    "sign_date": ("签订日期", "签约日期", "签订时间", "合同日期", "签署日期"),
    "sign_year": ("签订年份", "年份", "年度"),
    "project_manager_name": ("项目经理", "项目负责人", "项目总负责"),
    "service_scope": ("专业范围", "服务范围", "工程内容", "工作内容", "业务类型", "专业"),
    "project_overview": ("工程概况", "工程概况说明", "项目概况", "主要工程量"),
}


class DriveSyncError(ValueError):
    """Controlled validation or safety error for contract drive sync."""


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while chunk := fh.read(262_144):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _clean_text(value: object, limit: int = 200) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", _norm(value)).strip()
    return cleaned[:limit]


def _normalize_code_key(code: str) -> str:
    return re.sub(r"[\s_]+", "-", _norm(code).upper()).strip("-")


def _code_lookup_variants(code: str) -> list[str]:
    """Generate canonical keys for joining `HT-24-01`, `HT-24-001`, `23-103`, `HT-2303C0103`."""
    norm = _normalize_code_key(code)
    if not norm:
        return []
    out = [norm]
    # Compact without dashes
    compact = norm.replace("-", "")
    if compact and compact not in out:
        out.append(compact)
    # Handle zero-padding variants on trailing number, e.g., HT-24-01 <-> HT-24-1 <-> HT-24-001
    m = re.fullmatch(r"(HT-\d{2}-)0*(\d+)", norm)
    if m:
        prefix, num = m.group(1), int(m.group(2))
        for width in (1, 2, 3, 4):
            v = f"{prefix}{num:0{width}d}"
            if v not in out:
                out.append(v)
    # Extract short YY-NNN from HT-2303C0103 -> 23-103
    m2 = re.fullmatch(r"HT-(\d{2})\d{2}[A-Z]+0*(\d+)", norm)
    if m2:
        yy, num = m2.group(1), int(m2.group(2))
        for width in (2, 3, 4):
            v = f"{yy}-{num:0{width}d}"
            if v not in out:
                out.append(v)
    # Short code 23-103 zero-padding variants
    m3 = re.fullmatch(r"(\d{2})-0*(\d+)", norm)
    if m3:
        yy, num = m3.group(1), int(m3.group(2))
        for width in (2, 3, 4):
            v = f"{yy}-{num:0{width}d}"
            if v not in out:
                out.append(v)
    return out


def extract_code_and_year(folder_name: str, ancestor_year: int | None = None) -> tuple[str | None, int | None, str]:
    """Extract (contract_code, sign_year, residual_title) from a contract folder name."""
    raw = _norm(folder_name)
    code: str | None = None
    residual = raw
    m = FORMAL_CODE_RE.search(raw)
    if m:
        code = _normalize_code_key(m.group(1))
        residual = (raw[:m.start()] + " " + raw[m.end():]).strip(" -_·")
    else:
        m2 = SHORT_CODE_RE.search(raw)
        if m2:
            code = _normalize_code_key(m2.group(1))
            residual = (raw[:m2.start()] + " " + raw[m2.end():]).strip(" -_·")

    year = ancestor_year
    if year is None and code:
        ym = re.match(r"(?:HT-)?(\d{2})(?:-|\d{2}[A-Z])", code)
        if ym:
            yy = int(ym.group(1))
            if 10 <= yy <= 39:
                year = 2000 + yy
    if year is None:
        ym2 = re.search(r"(?<!\d)(20[0-3]\d)(?!\d)", raw)
        if ym2:
            year = int(ym2.group(1))
    return code, year, _clean_text(residual, 180)


def _safe_group_key(contract_code: str | None, rel_path: str) -> str:
    """Stable, readable group_key matching `^[a-z0-9][a-z0-9_-]{0,79}$`."""
    if contract_code:
        slug = re.sub(r"[^a-z0-9_-]+", "-", contract_code.lower()).strip("-_")
        if slug and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,60}", slug):
            return f"ht-{slug}" if not slug.startswith("ht-") else slug
    return "drive-" + _sha256_bytes(rel_path.encode("utf-8"))[:28]


def _ensure_safe_dir(path: Path, root: Path) -> None:
    if path.is_symlink():
        raise DriveSyncError(f"拒绝访问符号链接目录：{path}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise DriveSyncError(f"目录越出允许范围：{path}")


def _ensure_out_outside_source(source: Path, report_dir: Path) -> None:
    if report_dir.resolve().is_relative_to(source.resolve()):
        raise DriveSyncError("报告输出目录不能位于待同步源目录内部（确保源目录严格只读）。")


# ---------------------------------------------------------------------------
# Excel (.xlsx) / CSV Ledger Loader
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LedgerRecord:
    contract_code: str
    short_code: str = ""
    title: str = ""
    client_name: str = ""
    client_contact_name: str = ""
    client_contact_phone: str = ""
    amount_wan: float | None = None
    sign_year: int | None = None
    sign_date: str | None = None
    project_manager_name: str = ""
    service_scope: str = ""
    project_overview: str = ""
    row_no: int = 0


def _parse_amount_number(raw: object) -> float | None:
    text = _norm(raw).replace(",", "").replace("¥", "").replace("￥", "").replace("元", "").strip()
    if not text:
        return None
    is_wan = False
    if text.endswith("万"):
        is_wan = True
        text = text[:-1].strip()
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    val = float(dec)
    return val * 10000.0 if is_wan else val


def _parse_year_and_date(raw_date: object, raw_year: object) -> tuple[int | None, str | None]:
    d_str = _norm(raw_date)
    y_str = _norm(raw_year)
    iso: str | None = None
    year: int | None = None
    if d_str:
        m = re.search(r"(19\d{2}|20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})", d_str)
        if m:
            y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12 and 1 <= da <= 31:
                year = y
                iso = f"{y:04d}-{mo:02d}-{da:02d}"
        else:
            ym = re.search(r"(19\d{2}|20\d{2})", d_str)
            if ym:
                year = int(ym.group(1))
    if year is None and y_str:
        ym = re.search(r"(19\d{2}|20\d{2})", y_str)
        if ym:
            year = int(ym.group(1))
    return year, iso


def _read_tabular_rows(ledger_path: Path) -> list[list[str]]:
    suffix = ledger_path.suffix.lower()
    if suffix == ".xlsx":
        sheets = read_workbook(ledger_path, materialize=True)
        if not sheets:
            return []
        # Pick the sheet with the most non-empty rows
        best = max(sheets, key=lambda s: len(s.get("rows") or []))
        table: list[list[str]] = []
        for row in best.get("rows") or []:
            cells = row.get("cells") or []
            if not cells:
                continue
            max_col = max(int(c["column"]) for c in cells)
            line = [""] * max_col
            for c in cells:
                val = c.get("value")
                if val is not None:
                    line[int(c["column"]) - 1] = _norm(val)
            if any(line):
                table.append(line)
        return table
    if suffix in {".csv", ".tsv"}:
        raw_bytes = ledger_path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise DriveSyncError("无法解码 CSV 台账文件，请另存为 UTF-8 或 XLSX。")
        delim = "\t" if suffix == ".tsv" else ","
        return [[_norm(cell) for cell in row] for row in csv.reader(text.splitlines(), delimiter=delim) if any(row)]
    raise DriveSyncError(f"台账文件仅支持 .xlsx / .csv：{ledger_path.name}")


def _match_header_field(header_cell: str) -> str | None:
    clean = re.sub(r"\s+", "", _norm(header_cell))
    if not clean:
        return None
    # Pass 1: exact alias match wins regardless of dictionary order
    for field_name, aliases in _LEDGER_HEADER_ALIASES.items():
        if clean in aliases:
            return field_name
    # Pass 2: longest substring alias wins (so "发包人联系电话" beats "发包人")
    best_field: str | None = None
    best_len = 0
    for field_name, aliases in _LEDGER_HEADER_ALIASES.items():
        for alias in aliases:
            if alias in clean and len(alias) > best_len:
                best_field = field_name
                best_len = len(alias)
    return best_field


def load_contract_ledger(ledger_path: Path) -> tuple[dict[str, LedgerRecord], list[LedgerRecord], dict]:
    """Load an Excel/CSV contract ledger and return (lookup_by_variant, all_records, meta)."""
    if not ledger_path.is_file():
        raise DriveSyncError(f"台账文件不存在：{ledger_path}")
    rows = _read_tabular_rows(ledger_path)
    if not rows:
        return {}, [], {"rows_read": 0, "amount_unit": "unknown"}

    header_idx = -1
    col_map: dict[str, int] = {}
    amount_header_raw = ""
    for idx, row in enumerate(rows[:10]):
        candidate: dict[str, int] = {}
        amt_hdr = ""
        for c_idx, cell in enumerate(row):
            matched = _match_header_field(cell)
            if matched and matched not in candidate:
                candidate[matched] = c_idx
                if matched == "amount":
                    amt_hdr = cell
        if len(candidate) >= 2 and ("contract_code" in candidate or "short_code" in candidate):
            header_idx = idx
            col_map = candidate
            amount_header_raw = amt_hdr
            break
    if header_idx < 0:
        raise DriveSyncError("未在台账前 10 行识别到「合同编号」等表头列，请检查台账格式。")

    # Determine whether amount column is in yuan or wan-yuan
    raw_amounts: list[float] = []
    for row in rows[header_idx + 1:]:
        if "amount" in col_map and col_map["amount"] < len(row):
            val = _parse_amount_number(row[col_map["amount"]])
            if val is not None:
                raw_amounts.append(val)
    if "万元" in amount_header_raw or "万" in amount_header_raw:
        unit = "wan"
    elif "元" in amount_header_raw:
        unit = "yuan"
    else:
        med = sorted(raw_amounts)[len(raw_amounts) // 2] if raw_amounts else 0.0
        unit = "yuan" if med >= 20_000 else "wan"

    def _cell(row: list[str], key: str) -> str:
        c = col_map.get(key)
        if c is None or c >= len(row):
            return ""
        return _clean_text(row[c], 200)

    records: list[LedgerRecord] = []
    lookup: dict[str, LedgerRecord] = {}
    for r_no, row in enumerate(rows[header_idx + 1:], header_idx + 2):
        code = _normalize_code_key(_cell(row, "contract_code"))
        short_code = _normalize_code_key(_cell(row, "short_code"))
        if not code and not short_code:
            continue
        primary_code = code or short_code
        raw_amt = _parse_amount_number(_cell(row, "amount"))
        amt_wan: float | None = None
        if raw_amt is not None:
            amt_wan = round(raw_amt / 10000.0, 4) if unit == "yuan" else round(raw_amt, 4)
        year, sign_iso = _parse_year_and_date(_cell(row, "sign_date"), _cell(row, "sign_year"))
        rec = LedgerRecord(
            contract_code=primary_code,
            short_code=short_code,
            title=_cell(row, "title"),
            client_name=_cell(row, "client_name"),
            client_contact_name=_cell(row, "client_contact_name"),
            client_contact_phone=_cell(row, "client_contact_phone"),
            amount_wan=amt_wan,
            sign_year=year,
            sign_date=sign_iso,
            project_manager_name=_cell(row, "project_manager_name"),
            service_scope=_cell(row, "service_scope"),
            project_overview=_cell(row, "project_overview"),
            row_no=r_no,
        )
        records.append(rec)
        for token in (rec.contract_code, rec.short_code):
            for variant in _code_lookup_variants(token):
                lookup.setdefault(variant, rec)

    return lookup, records, {
        "rows_read": len(records),
        "amount_unit": unit,
        "header_row": header_idx + 1,
        "columns_matched": sorted(col_map.keys()),
    }


# ---------------------------------------------------------------------------
# Folder Discovery & Whitelist/Blacklist/Dedup Triage
# ---------------------------------------------------------------------------

@dataclass
class SelectedContractFile:
    path: Path
    rel_path: str
    role: str
    ext: str
    size_bytes: int
    sha256: str | None = None
    invoice_amount_hint_wan: float | None = None


@dataclass
class TriagedContract:
    folder: Path
    rel_folder: str
    group_key: str
    contract_code: str | None
    title: str
    sign_year: int | None
    tier: str  # "hot" | "cold"
    client_name: str | None = None
    client_contact_name: str | None = None
    client_contact_phone: str | None = None
    amount_wan: float | None = None
    amount_source: str = ""
    sign_date: str | None = None
    project_manager_name: str | None = None
    service_scope: str | None = None
    project_overview: str | None = None
    ledger_matched: bool = False
    selected_files: list[SelectedContractFile] = field(default_factory=list)
    skipped_clutter: list[str] = field(default_factory=list)
    skipped_dup_page_exports: list[str] = field(default_factory=list)
    skipped_twin_images: list[str] = field(default_factory=list)
    unclassified_files: list[str] = field(default_factory=list)
    item_sheet_files: list[str] = field(default_factory=list)
    has_contract_pdf: bool = False
    has_invoice: bool = False
    has_acceptance: bool = False
    has_award_notice: bool = False


def _is_top_level_skip(name: str) -> bool:
    clean = _norm(name)
    return any(kw in clean for kw in TOP_LEVEL_SKIP_KEYWORDS)


def _year_from_container_name(name: str) -> tuple[bool, int | None]:
    clean = _norm(name)
    if PRE_YEAR_DIR_RE.search(clean):
        return True, 2011
    m = YEAR_DIR_RE.search(clean)
    if m:
        return True, int(m.group(1))
    if TOPIC_CONTRACT_DIR_RE.search(clean):
        return True, None
    return False, None


def _looks_like_contract_folder(folder: Path) -> bool:
    """Detect whether a directory represents one single contract package."""
    name = _norm(folder.name)
    if FORMAL_CODE_RE.search(name) or SHORT_CODE_RE.search(name):
        return True
    try:
        children = list(folder.iterdir())
    except OSError:
        return False
    child_names = [_norm(c.name) for c in children]
    if any(c.is_dir() and (_norm(c.name) == "合同" or "发票" in _norm(c.name) or "竣工验收" in _norm(c.name)) for c in children):
        return True
    if any(c.is_file() and c.suffix.lower() in CORE_EXTENSIONS for c in children):
        if any(k in n for n in child_names for k in ("合同", "协议", "扫描件", "发票", "验收", "中标", "成交", "结算")):
            return True
    return False


def discover_contract_folders(source_root: Path) -> list[tuple[Path, int | None]]:
    """Find all single-contract directories inside a corporate drive or year folder (read-only)."""
    root = source_root.resolve(strict=True)
    if not root.is_dir():
        raise DriveSyncError(f"源目录不存在或不是文件夹：{source_root}")

    # Case 0: user pointed directly at a single contract folder (e.g. `23-103`)
    root_children = [c for c in root.iterdir() if c.is_dir() and not c.is_symlink()]
    has_child_containers = any(
        _year_from_container_name(c.name)[0]
        or FORMAL_CODE_RE.search(_norm(c.name))
        or SHORT_CODE_RE.search(_norm(c.name))
        for c in root_children
    )
    if _looks_like_contract_folder(root) and not has_child_containers:
        _, yr, _ = extract_code_and_year(root.name)
        return [(root, yr)]

    found: list[tuple[Path, int | None]] = []

    def _walk_container(container: Path, ancestor_year: int | None, depth: int) -> None:
        if depth > 4:
            return
        _ensure_safe_dir(container, root)
        try:
            entries = sorted(container.iterdir(), key=lambda p: (p.name.casefold(), p.name))
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir():
                continue
            if entry.is_symlink():
                continue
            if _is_top_level_skip(entry.name):
                continue
            # Check if this directory itself is a year/topic wrapper (e.g. `2012年开始合同扫描件`, `2024年合同扫描件`, `储罐合同`)
            is_wrapper, dir_year = _year_from_container_name(entry.name)
            if is_wrapper:
                # Could be an outer wrapper (`2012年开始合同扫描件`) OR a year folder (`2024年合同扫描件`)
                _walk_container(entry, dir_year if dir_year is not None else ancestor_year, depth + 1)
                continue
            # If we are inside a year/topic container (depth >= 1) OR entry looks like a contract folder:
            if ancestor_year is not None or _looks_like_contract_folder(entry):
                found.append((entry, ancestor_year))
                continue
            # Otherwise allow descending one level if it contains year containers
            if depth == 0:
                try:
                    sub_has_year = any(c.is_dir() and _year_from_container_name(c.name)[0] for c in entry.iterdir())
                except OSError:
                    sub_has_year = False
                if sub_has_year:
                    _walk_container(entry, ancestor_year, depth + 1)

    is_root_wrapper, root_year = _year_from_container_name(root.name)
    _walk_container(root, root_year if is_root_wrapper else None, 0)
    return found


def _is_clutter_dir(dir_name: str) -> bool:
    clean = _norm(dir_name)
    return any(kw in clean for kw in CONTRACT_CLUTTER_DIR_KEYWORDS)


def _is_clutter_file(filename: str) -> bool:
    clean = _norm(filename)
    low = clean.casefold()
    if low in JUNK_FILENAMES or clean.startswith("~$") or clean.startswith("."):
        return True
    return any(kw in clean for kw in CONTRACT_CLUTTER_FILE_KEYWORDS)


def _classify_core_role(rel_parts: tuple[str, ...], filename: str) -> tuple[str | None, float | None]:
    """Return `(role, invoice_amount_hint_wan)` if file is a bidding core proof, else `(None, None)`."""
    dir_blob = "/".join(_norm(p) for p in rel_parts[:-1])
    name_norm = _norm(filename)
    combined = f"{dir_blob}/{name_norm}"

    # Invoice
    if "发票" in combined:
        amt_hint: float | None = None
        m = INVOICE_YUAN_RE.search(combined)
        if m:
            try:
                num = float(m.group(1).replace(",", ""))
                amt_hint = round(num if m.group(2) else num / 10000.0, 4)
            except ValueError:
                amt_hint = None
        return "发票", amt_hint

    # Award notice
    if any(k in combined for k in ("中标通知书", "成交通知书")):
        return "中标通知书", None

    # Acceptance / completion report / user evaluation
    if any(k in combined for k in (
        "竣工验收", "交工验收", "验收单", "验收报告", "验收证明", "完工报告", "竣工报告",
        "用户评价", "真实评价", "客户评价", "业主评价", "用户证明", "履约评价",
    )):
        return "验收报告", None

    # Settlement statement (concise)
    if any(k in name_norm for k in ("结算书", "结算单", "结算审核")):
        return "结算书", None

    # Main contract / formal purchase order scan
    if any(p == "合同" or "合同" in p for p in rel_parts[:-1]) or any(
        k in name_norm for k in ("合同", "协议", "扫描件", "订货单", "采购订单", "补货单", "订单")
    ):
        return "合同扫描件", None

    return None, None


def _normalized_stem(filename: str) -> str:
    stem = _norm(Path(filename).stem)
    return re.sub(r"\s+", "", stem).casefold()


def triage_contract_folder(
    contract_dir: Path,
    source_root: Path,
    *,
    ancestor_year: int | None = None,
    ledger_lookup: dict[str, LedgerRecord] | None = None,
    hot_since_year: int = 2023,
    include_unclassified: bool = False,
) -> TriagedContract:
    """Inspect one contract directory read-only and classify every file into core / skipped / deduped."""
    rel_folder = contract_dir.relative_to(source_root).as_posix() if contract_dir != source_root else contract_dir.name
    code, year, residual_title = extract_code_and_year(contract_dir.name, ancestor_year)

    # Match against Excel ledger if provided
    ledger_rec: LedgerRecord | None = None
    if ledger_lookup:
        search_tokens: list[str] = []
        if code:
            search_tokens.extend(_code_lookup_variants(code))
        # Also scan immediate filenames for formal codes like HT-2303C0103
        try:
            for child in contract_dir.iterdir():
                m = FORMAL_CODE_RE.search(_norm(child.name))
                if m:
                    search_tokens.extend(_code_lookup_variants(m.group(1)))
        except OSError:
            pass
        for tok in search_tokens:
            if tok in ledger_lookup:
                ledger_rec = ledger_lookup[tok]
                break

    eff_code = (ledger_rec.contract_code if ledger_rec and ledger_rec.contract_code else code)
    eff_year = (ledger_rec.sign_year if ledger_rec and ledger_rec.sign_year else year)
    tier = "hot" if (eff_year is not None and eff_year >= hot_since_year) else "cold"
    group_key = _safe_group_key(eff_code, rel_folder)

    # Walk directory level-by-level so per-directory dedup works cleanly
    selected: list[SelectedContractFile] = []
    skipped_clutter: list[str] = []
    skipped_dup_pages: list[str] = []
    skipped_twins: list[str] = []
    unclassified: list[str] = []
    item_sheets: list[str] = []
    invoice_amount_hint: float | None = None
    filename_title_hint = ""

    def _walk(cur_dir: Path) -> None:
        nonlocal invoice_amount_hint, filename_title_hint
        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: (p.name.casefold(), p.name))
        except OSError:
            return
        dirs: list[Path] = []
        files: list[Path] = []
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if _is_clutter_dir(entry.name):
                    # Count every file inside skipped clutter subtree
                    for sub in entry.rglob("*"):
                        if sub.is_file():
                            skipped_clutter.append(sub.relative_to(contract_dir).as_posix())
                else:
                    dirs.append(entry)
            elif entry.is_file():
                files.append(entry)

        # Pre-index PDFs in this directory for same-source dedup
        pdf_stems = {
            _normalized_stem(f.name)
            for f in files
            if f.suffix.lower() == ".pdf" and not _is_clutter_file(f.name)
        }
        has_any_pdf = bool(pdf_stems)

        for f in files:
            rel_in_contract = f.relative_to(contract_dir).as_posix()
            rel_parts = f.relative_to(contract_dir).parts
            ext = f.suffix.lower()
            if _is_clutter_file(f.name):
                skipped_clutter.append(rel_in_contract)
                continue
            # Keep track of itemized contract Excel sheets without ingesting them as proof images
            if ext == ".xlsx" and ("合同清单" in _norm(f.name) or "工程量清单" in _norm(f.name)):
                item_sheets.append(rel_in_contract)
                continue
            if ext not in CORE_EXTENSIONS:
                skipped_clutter.append(rel_in_contract)
                continue

            # Same-source dedup 1: exported page images (`*_页面_001.jpg`) next to a PDF in the same dir
            if ext in {".jpg", ".jpeg", ".png"} and has_any_pdf:
                stem_raw = _norm(f.stem)
                if PAGE_EXPORT_RE.search(stem_raw):
                    skipped_dup_pages.append(rel_in_contract)
                    continue
                # Same-source dedup 2: twin image next to same-stem PDF (or `_00.png` / suffix variant)
                norm_s = _normalized_stem(f.name)
                stripped_s = TWIN_SUFFIX_RE.sub("", norm_s)
                if norm_s in pdf_stems or (stripped_s and stripped_s in pdf_stems) or (
                    stripped_s and len(stripped_s) >= 4 and any(ps.endswith(stripped_s) or stripped_s in ps for ps in pdf_stems)
                ):
                    skipped_twins.append(rel_in_contract)
                    continue

            role, inv_hint = _classify_core_role(rel_parts, f.name)
            if role is None:
                if include_unclassified:
                    role = "待核原件"
                else:
                    unclassified.append(rel_in_contract)
                    continue
            if inv_hint is not None and invoice_amount_hint is None:
                invoice_amount_hint = inv_hint
            if role == "合同扫描件" and not filename_title_hint:
                cleaned = re.sub(r"合同扫描件|扫描件|合同正本|合同副本|已盖章|盖章版", "", _norm(f.stem))
                if code:
                    cleaned = cleaned.replace(code, "")
                cleaned = SHORT_CODE_RE.sub("", cleaned)
                cleaned = re.sub(r"\s*[（(]\d+[)）]\s*$", "", cleaned).strip(" -_·()（）")
                if len(cleaned) >= 4 and cleaned not in _GENERIC_CONTRACT_TITLES:
                    filename_title_hint = cleaned[:180]
            try:
                size = f.stat().st_size
            except OSError:
                size = 0
            selected.append(SelectedContractFile(
                path=f, rel_path=rel_in_contract, role=role, ext=ext,
                size_bytes=size, invoice_amount_hint_wan=inv_hint,
            ))

        for d in dirs:
            _walk(d)

    _walk(contract_dir)

    # Assemble best display title
    if ledger_rec and ledger_rec.title:
        title = ledger_rec.title
    elif residual_title and len(residual_title) >= 4:
        title = residual_title
    elif filename_title_hint:
        title = filename_title_hint
    else:
        title = f"{eff_code or contract_dir.name}（合同名称待补）"
    if eff_code and eff_code not in title and not title.startswith(eff_code):
        display_title = _clean_text(f"{eff_code} {title}", 200)
    else:
        display_title = _clean_text(title, 200)

    amount_wan: float | None = None
    amount_source = ""
    if ledger_rec and ledger_rec.amount_wan is not None:
        amount_wan = ledger_rec.amount_wan
        amount_source = "ledger"
    elif invoice_amount_hint is not None:
        amount_wan = invoice_amount_hint
        amount_source = "invoice_folder_hint"

    roles_present = {sf.role for sf in selected}
    return TriagedContract(
        folder=contract_dir,
        rel_folder=rel_folder,
        group_key=group_key,
        contract_code=eff_code,
        title=display_title,
        sign_year=eff_year,
        tier=tier,
        client_name=(ledger_rec.client_name or None) if ledger_rec else None,
        client_contact_name=(ledger_rec.client_contact_name or None) if ledger_rec else None,
        client_contact_phone=(ledger_rec.client_contact_phone or None) if ledger_rec else None,
        amount_wan=amount_wan,
        amount_source=amount_source,
        sign_date=(ledger_rec.sign_date if ledger_rec else None),
        project_manager_name=(ledger_rec.project_manager_name or None) if ledger_rec else None,
        service_scope=(ledger_rec.service_scope or None) if ledger_rec else None,
        project_overview=(ledger_rec.project_overview or None) if ledger_rec else None,
        ledger_matched=ledger_rec is not None,
        selected_files=selected,
        skipped_clutter=skipped_clutter,
        skipped_dup_page_exports=skipped_dup_pages,
        skipped_twin_images=skipped_twins,
        unclassified_files=unclassified,
        item_sheet_files=item_sheets,
        has_contract_pdf=("合同扫描件" in roles_present),
        has_invoice=("发票" in roles_present),
        has_acceptance=("验收报告" in roles_present),
        has_award_notice=("中标通知书" in roles_present),
    )


def _drive_import_key(group_key: str, file_sha256: str) -> str:
    gid = archive_group_id("performance_contract", group_key)
    return _sha256_bytes(f"drive-sync-v1\0{gid}\0{file_sha256}".encode("utf-8"))


# ---------------------------------------------------------------------------
# Public Dry-Run Preview & Incremental Lazy-PDF Apply
# ---------------------------------------------------------------------------

def preview_contract_drive_sync(
    source_root: Path,
    *,
    ledger_path: Path | None = None,
    hot_since_year: int = 2023,
    hot_only: bool = False,
    include_unclassified: bool = False,
    library: Library | None = None,
    report_dir: Path | None = None,
    sample_limit: int = 40,
) -> dict:
    """Strictly read-only scan and triage preview. Writes zero records to the database."""
    started = perf_counter()
    source = Path(source_root).resolve(strict=True)
    if report_dir is not None:
        _ensure_out_outside_source(source, Path(report_dir))

    ledger_lookup: dict[str, LedgerRecord] = {}
    ledger_records: list[LedgerRecord] = []
    ledger_meta: dict = {"loaded": False}
    if ledger_path is not None:
        ledger_lookup, ledger_records, lmeta = load_contract_ledger(Path(ledger_path).resolve(strict=True))
        ledger_meta = {"loaded": True, "path": str(Path(ledger_path).resolve()), **lmeta}

    discovered = discover_contract_folders(source)
    triaged: list[TriagedContract] = []
    matched_ledger_codes: set[str] = set()

    for folder, anc_year in discovered:
        tc = triage_contract_folder(
            folder,
            source,
            ancestor_year=anc_year,
            ledger_lookup=ledger_lookup,
            hot_since_year=hot_since_year,
            include_unclassified=include_unclassified,
        )
        if hot_only and tc.tier != "hot":
            continue
        triaged.append(tc)
        if tc.ledger_matched and tc.contract_code:
            matched_ledger_codes.add(tc.contract_code)

    # Compute SHA-256 and check existing imports if library is provided
    existing_keys: set[str] = set()
    all_keys: list[str] = []
    for tc in triaged:
        for sf in tc.selected_files:
            sha, sz = _sha256_file(sf.path)
            sf.sha256 = sha
            sf.size_bytes = sz
            all_keys.append(_drive_import_key(tc.group_key, sha))

    if library is not None and all_keys:
        with library.db._transaction() as conn:
            rows = conn.execute(
                "SELECT origin_key FROM company_snapshot_imports WHERE origin_key = ANY(%s)",
                (list(set(all_keys)),),
            ).fetchall()
            existing_keys = {r["origin_key"] for r in rows}

    new_files = 0
    reused_files = 0
    by_year: Counter[str] = Counter()
    by_role: Counter[str] = Counter()
    total_core_bytes = 0
    for tc in triaged:
        by_year[str(tc.sign_year or "未知")] += 1
        for sf in tc.selected_files:
            by_role[sf.role] += 1
            total_core_bytes += sf.size_bytes
            key = _drive_import_key(tc.group_key, sf.sha256 or "")
            if key in existing_keys:
                reused_files += 1
            else:
                new_files += 1

    unmatched_ledger = [
        {"contract_code": r.contract_code, "title": r.title, "client_name": r.client_name, "sign_year": r.sign_year}
        for r in ledger_records
        if r.contract_code not in matched_ledger_codes
    ]
    folder_only = [
        {"rel_folder": tc.rel_folder, "contract_code": tc.contract_code, "title": tc.title, "sign_year": tc.sign_year}
        for tc in triaged
        if not tc.ledger_matched
    ]
    unclassified_samples: list[dict] = []
    for tc in triaged:
        for u in tc.unclassified_files:
            if len(unclassified_samples) < 40:
                unclassified_samples.append({"contract_code": tc.contract_code, "rel_folder": tc.rel_folder, "file": u})

    counts = {
        "discovered_contracts": len(triaged),
        "hot_contracts": sum(1 for tc in triaged if tc.tier == "hot"),
        "cold_contracts": sum(1 for tc in triaged if tc.tier == "cold"),
        "matched_with_ledger": sum(1 for tc in triaged if tc.ledger_matched),
        "folder_only_no_ledger": len(folder_only),
        "ledger_only_no_folder": len(unmatched_ledger),
        "core_files_selected": sum(len(tc.selected_files) for tc in triaged),
        "new_files_to_import": new_files,
        "already_in_archive_files": reused_files,
        "skipped_clutter_files": sum(len(tc.skipped_clutter) for tc in triaged),
        "skipped_duplicate_page_exports": sum(len(tc.skipped_dup_page_exports) for tc in triaged),
        "skipped_twin_images": sum(len(tc.skipped_twin_images) for tc in triaged),
        "unclassified_files": sum(len(tc.unclassified_files) for tc in triaged),
        "with_contract_pdf": sum(1 for tc in triaged if tc.has_contract_pdf),
        "with_invoice": sum(1 for tc in triaged if tc.has_invoice),
        "with_acceptance": sum(1 for tc in triaged if tc.has_acceptance),
        "with_award_notice": sum(1 for tc in triaged if tc.has_award_notice),
        "core_total_mb": round(total_core_bytes / (1024 * 1024), 2),
        "elapsed_seconds": round(perf_counter() - started, 3),
    }

    # Prioritize interesting/rich contracts in samples (those with dedup/clutter/visual showcase first)
    ordered_samples = sorted(
        triaged,
        key=lambda tc: (
            -(len(tc.skipped_dup_page_exports) + len(tc.skipped_twin_images) + len(tc.skipped_clutter)),
            -(tc.sign_year or 0),
            tc.rel_folder,
        ),
    )[:sample_limit]
    samples = [
        {
            "group_key": tc.group_key,
            "contract_code": tc.contract_code,
            "title": tc.title,
            "rel_folder": tc.rel_folder,
            "sign_year": tc.sign_year,
            "tier": tc.tier,
            "client_name": tc.client_name,
            "amount_wan": tc.amount_wan,
            "amount_source": tc.amount_source,
            "ledger_matched": tc.ledger_matched,
            "selected_files": [
                {"role": sf.role, "rel_path": sf.rel_path, "size_kb": round(sf.size_bytes / 1024, 1)}
                for sf in tc.selected_files
            ],
            "skipped_clutter_count": len(tc.skipped_clutter),
            "skipped_dup_pages_count": len(tc.skipped_dup_page_exports),
            "skipped_twin_images_count": len(tc.skipped_twin_images),
            "unclassified_count": len(tc.unclassified_files),
            "has_invoice": tc.has_invoice,
            "has_acceptance": tc.has_acceptance,
            "has_award_notice": tc.has_award_notice,
        }
        for tc in ordered_samples
    ]

    result = {
        "schema_version": SYNC_SCHEMA,
        "mode": "dry_run",
        "source_root": str(source),
        "hot_since_year": hot_since_year,
        "hot_only": hot_only,
        "ledger": ledger_meta,
        "counts": counts,
        "by_year": dict(sorted(by_year.items())),
        "by_role": dict(by_role),
        "samples": samples,
        "folder_only_samples": folder_only[:30],
        "ledger_only_samples": unmatched_ledger[:30],
        "unclassified_samples": unclassified_samples,
        "_triaged": triaged,  # stripped before JSON serialization
    }
    if report_dir is not None:
        _write_sync_reports(Path(report_dir), result)
    return result


def _public_result(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "_triaged"}


def _write_sync_reports(report_dir: Path, result: dict) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    pub = _public_result(result)
    atomic_json(report_dir / "sync-preview.json", pub)
    c = pub["counts"]
    lines = [
        f"# 合同目录智能分拣同步报告（{pub['mode']}）",
        "",
        f"- 扫描目录：`{pub['source_root']}`",
        f"- 发现合同套包：**{c['discovered_contracts']}** 份（热区 {c['hot_contracts']} / 历史冷档 {c['cold_contracts']}）",
        f"- 台账匹配：**{c['matched_with_ledger']}** 份命中，{c['folder_only_no_ledger']} 份仅目录无台账，{c['ledger_only_no_folder']} 份仅台账无扫描目录",
        f"- 拟收编核心文件：**{c['core_files_selected']}** 件（新增 {c['new_files_to_import']} / 复用已有 {c['already_in_archive_files']}，合计 {c['core_total_mb']} MB）",
        f"- 自动过滤噪音：**{c['skipped_clutter_files']}** 件过程文件（备货单/报价单/竣工分册/回签单等）",
        f"- 自动同源去重：**{c['skipped_duplicate_page_exports']}** 张重复导出页图（`_页面_xxx.jpg`）＋ **{c['skipped_twin_images']}** 张同名副本图",
        f"- 未分类文件：{c['unclassified_files']} 件（默认未入库，供核对）",
        f"- 核心齐备初筛：含合同PDF {c['with_contract_pdf']} · 含发票 {c['with_invoice']} · 含验收/评价 {c['with_acceptance']} · 含中标/成交通知 {c['with_award_notice']}",
        "",
        "## 典型合同分拣示例",
        "",
    ]
    for s in pub["samples"][:15]:
        lines.append(
            f"- **{s['title']}**（`{s['group_key']}`，{s['sign_year'] or '年份待补'}，{s['tier']}）："
            f"收核心件 {len(s['selected_files'])} 件，跳噪音 {s['skipped_clutter_count']}，去重页图 {s['skipped_dup_pages_count']}，去重副本图 {s['skipped_twin_images_count']}"
        )
    (report_dir / "sync-preview.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _store_lazy_object(library: Library, connection, staged: IncomingFile, fmt: str, known: dict[str, dict]) -> dict:
    if staged.sha256 in known:
        return known[staged.sha256]
    suffix, media_type = FILE_TYPES[fmt]
    sha = staged.sha256.lower()
    artifact_id = _sha256_bytes(f"drive-sync-object-v1\0{sha}".encode("utf-8"))[:32]
    rel = f"library-objects/{sha[:2]}/{sha[2:4]}/{sha}{suffix}"
    existing = connection.execute("SELECT * FROM artifacts WHERE artifact_id = %s", (artifact_id,)).fetchone()
    ref = {
        "artifact_id": artifact_id,
        "path": existing["path"] if existing is not None else rel,
        "sha256": sha,
        "size_bytes": staged.size_bytes,
        "media_type": media_type,
    }
    target = library.store.resolve(ref["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if existing is None:
        if not target.exists():
            with staged.temporary.open("r+b") as stream:
                os.fsync(stream.fileno())
            try:
                os.link(staged.temporary, target)
            except OSError:
                target.write_bytes(staged.temporary.read_bytes())
            _sync_directory(target.parent)
        _register(connection, "public_material", ref)
    known[sha] = ref
    return ref


def apply_contract_drive_sync(
    library: Library,
    actor_id: str,
    source_root: Path,
    *,
    ledger_path: Path | None = None,
    hot_since_year: int = 2023,
    hot_only: bool = False,
    include_unclassified: bool = False,
    report_dir: Path | None = None,
    defer_embeddings: bool = True,
) -> dict:
    """Incrementally import triaged core files (lazy PDF, zero PNG burst) into the company archive."""
    library.require_admin(actor_id)
    started = perf_counter()
    preview = preview_contract_drive_sync(
        source_root,
        ledger_path=ledger_path,
        hot_since_year=hot_since_year,
        hot_only=hot_only,
        include_unclassified=include_unclassified,
        library=library,
        report_dir=None,
    )
    triaged: list[TriagedContract] = preview["_triaged"]
    library.temporary_root.mkdir(parents=True, exist_ok=True)

    created_files = 0
    reused_files = 0
    failures: list[dict] = []
    touched_groups: set[str] = set()
    preserved_verified_groups: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="drive-sync-", dir=library.temporary_root) as tmp_dir:
        stage_dir = Path(tmp_dir)
        with library.db._transaction() as conn:
            library._admin(conn, actor_id)
            library._company(conn, write=True)

            # Preload existing human_verified entities so incremental sync NEVER overwrites verified metadata
            verified_rows = conn.execute(
                """SELECT group_key, title
                     FROM archive_entities
                    WHERE to_rev IS NULL AND category = 'performance_contract'
                      AND verification_status = 'human_verified' AND group_key IS NOT NULL"""
            ).fetchall()
            verified_titles = {r["group_key"]: r["title"] for r in verified_rows}

            # Preload existing drive-sync import keys
            candidate_keys = [
                _drive_import_key(tc.group_key, sf.sha256)
                for tc in triaged
                for sf in tc.selected_files
                if sf.sha256
            ]
            prior_keys = (
                {
                    r["origin_key"]
                    for r in conn.execute(
                        "SELECT origin_key FROM company_snapshot_imports WHERE origin_key = ANY(%s)",
                        (list(set(candidate_keys)),),
                    ).fetchall()
                }
                if candidate_keys
                else set()
            )
            known_objects: dict[str, dict] = {}

            for tc in triaged:
                if not tc.selected_files:
                    continue
                is_verified = tc.group_key in verified_titles
                if is_verified:
                    preserved_verified_groups.add(tc.group_key)
                effective_title = verified_titles[tc.group_key] if is_verified else tc.title
                ver_status = "auto_indexed" if tc.tier == "hot" else "scanned_raw"
                base_tags = ["历史冷档"] if tc.tier == "cold" else []
                if tc.service_scope:
                    base_tags.extend(extract_discipline_tags(tc.service_scope))
                base_tags = list(dict.fromkeys(base_tags))[:12]

                # Package-level facts placed on the primary contract document (and role flags on each file)
                pkg_facts: dict[str, object] = {}
                if not is_verified:
                    if tc.contract_code:
                        pkg_facts["contract_code"] = tc.contract_code
                    if tc.client_name:
                        pkg_facts["client_name"] = tc.client_name
                    if tc.client_contact_name:
                        pkg_facts["client_contact_name"] = tc.client_contact_name
                    if tc.client_contact_phone:
                        pkg_facts["client_contact_phone"] = tc.client_contact_phone
                    if tc.amount_wan is not None:
                        pkg_facts["contract_amount_wan"] = tc.amount_wan
                    if tc.sign_year is not None:
                        pkg_facts["signed_year"] = str(tc.sign_year)
                    if tc.project_manager_name:
                        pkg_facts["project_manager_name"] = tc.project_manager_name
                    if tc.service_scope:
                        pkg_facts["service_scope"] = tc.service_scope[:200]
                    if tc.project_overview:
                        pkg_facts["project_overview"] = tc.project_overview[:200]
                    if tc.has_invoice:
                        pkg_facts["has_invoice"] = True
                    if tc.has_acceptance:
                        pkg_facts["has_acceptance"] = True
                    if tc.has_award_notice:
                        pkg_facts["has_award_notice"] = True
                    if tc.amount_source == "invoice_folder_hint":
                        pkg_facts["remarks"] = "金额取自发票目录名候选，请核对原件"

                for idx, sf in enumerate(tc.selected_files):
                    if not sf.sha256:
                        continue
                    ikey = _drive_import_key(tc.group_key, sf.sha256)
                    if ikey in prior_keys:
                        reused_files += 1
                        continue
                    try:
                        raw = sf.path.read_bytes()
                        if len(raw) > library.max_upload_bytes:
                            raise LibraryProblem("upload_too_large")
                        tmp_path = stage_dir / f"{sf.sha256}_{idx}"
                        if not tmp_path.exists():
                            tmp_path.write_bytes(raw)
                        staged = IncomingFile(tmp_path, safe_filename(sf.path.name), sf.sha256, len(raw))
                        fmt = detect_type(staged, OTHER_FORMATS)
                    except (OSError, ValueError, LibraryProblem) as exc:
                        failures.append({
                            "path": f"{tc.rel_folder}/{sf.rel_path}",
                            "code": exc.code if isinstance(exc, LibraryProblem) else type(exc).__name__,
                        })
                        continue

                    ref = _store_lazy_object(library, conn, staged, fmt, known_objects)
                    file_facts: dict[str, object] = {"page_role": sf.role}
                    if idx == 0 or sf.role == "合同扫描件":
                        file_facts.update(pkg_facts)
                    if sf.role == "发票":
                        file_facts["has_invoice"] = True
                    elif sf.role == "验收报告":
                        file_facts["has_acceptance"] = True
                    elif sf.role == "中标通知书":
                        file_facts["has_award_notice"] = True
                    if tc.contract_code and "contract_code" not in file_facts:
                        file_facts["contract_code"] = tc.contract_code

                    mat_name = _clean_text(f"{sf.role} · {sf.path.name}", 196)
                    spec = MaterialWrite(
                        name=mat_name,
                        category="performance_contract",
                        tags=base_tags,
                        status="active",
                        group_key=tc.group_key,
                        group_title=effective_title,
                        structured_facts=file_facts,
                    )
                    provenance = {
                        "basis": "contract_drive_sync",
                        "verification_status": ver_status,
                        "tier": tc.tier,
                        "ledger_matched": tc.ledger_matched,
                        "source_relative_folder": tc.rel_folder,
                        "source_relative_file": sf.rel_path,
                        "page_role": sf.role,
                    }
                    material_id = uuid4().hex
                    library._insert_material(
                        conn, actor_id, material_id, 1, ref["artifact_id"],
                        spec, staged.filename, fmt, provenance,
                    )
                    conn.execute(
                        """INSERT INTO company_snapshot_imports
                           (origin_key, source_sha256, material_id, material_version)
                           VALUES (%s, %s, %s, 1)""",
                        (ikey, sf.sha256, material_id),
                    )
                    prior_keys.add(ikey)
                    created_files += 1
                    touched_groups.add(tc.group_key)

            if touched_groups:
                bump_catalog_revision(conn)
                for gkey in sorted(touched_groups):
                    sync_entity_from_materials(
                        conn,
                        category="performance_contract",
                        group_key=gkey,
                        actor_id=actor_id,
                        store=library.store,
                        reason="contract_drive_sync",
                        enqueue_outbox=True,
                    )
                if not defer_embeddings:
                    from .archive_index import sync_scoped_archive_embeddings
                    targets = [("performance_contract", gkey, None) for gkey in sorted(touched_groups)]
                    sync_scoped_archive_embeddings(conn, targets, library=library, mark_outbox_done=True)
                library.db._audit(conn, "company.archive_drive_synced", actor_id=actor_id)

    result = _public_result(preview)
    result["mode"] = "apply"
    result["apply_counts"] = {
        "created_files": created_files,
        "reused_files": reused_files,
        "touched_contracts": len(touched_groups),
        "preserved_verified_contracts": len(preserved_verified_groups),
        "failures": len(failures),
        "elapsed_seconds": round(perf_counter() - started, 3),
    }
    result["failures"] = failures[:100]
    if report_dir is not None:
        _write_sync_reports(Path(report_dir), result)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Read-only corporate contract folder root.")
    parser.add_argument("--ledger", type=Path, default=None, help="Optional Excel (.xlsx) or CSV contract ledger.")
    parser.add_argument("--hot-since", type=int, default=2023, help="Minimum year considered hot tier (default 2023).")
    parser.add_argument("--hot-only", action="store_true", help="Only preview/import hot-tier contracts.")
    parser.add_argument("--include-unclassified", action="store_true", help="Also import unclassified PDF/images.")
    parser.add_argument("--reports", type=Path, default=None, help="Output directory for JSON/Markdown preview reports.")
    parser.add_argument("--apply", action="store_true", help="Actually write new files to the archive DB (default is dry-run).")
    parser.add_argument("--actor-id", default="", help="Superadmin user_id (required with --apply).")
    parser.add_argument("--sync-embeddings", action="store_true", help="Synchronously compute local embeddings (default defers to outbox).")
    args = parser.parse_args()

    library = None
    dsn = os.environ.get("COMPANY_BID_M2_DSN")
    root = os.environ.get("COMPANY_BID_M2_ROOT")
    if dsn and root:
        library = Library(Database(dsn), Path(root))

    try:
        if args.apply:
            if library is None:
                parser.error("--apply requires COMPANY_BID_M2_DSN and COMPANY_BID_M2_ROOT.")
            if not args.actor_id:
                parser.error("--apply requires --actor-id.")
            res = apply_contract_drive_sync(
                library,
                args.actor_id,
                args.source,
                ledger_path=args.ledger,
                hot_since_year=args.hot_since,
                hot_only=args.hot_only,
                include_unclassified=args.include_unclassified,
                report_dir=args.reports,
                defer_embeddings=not args.sync_embeddings,
            )
        else:
            res = _public_result(
                preview_contract_drive_sync(
                    args.source,
                    ledger_path=args.ledger,
                    hot_since_year=args.hot_since,
                    hot_only=args.hot_only,
                    include_unclassified=args.include_unclassified,
                    library=library,
                    report_dir=args.reports,
                )
            )
    except (DriveSyncError, LibraryProblem, ValueError) as exc:
        parser.error(str(exc))

    summary_out = {
        "mode": res["mode"],
        "counts": res["counts"],
        **({"apply_counts": res["apply_counts"]} if "apply_counts" in res else {}),
    }
    print(json.dumps(summary_out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
