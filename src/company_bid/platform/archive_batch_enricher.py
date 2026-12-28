"""Hot-tier batch OCR + anti-hallucination AI structured card enricher for company archives.

Pipeline per contract package (resumable, idempotent, zero blind writes):
1. Plan pages: <= 40 pages -> full PDF OCR; > 40 pages -> head/tail + red-seal + TOC/keyword key pages.
   Reuses native text (>= 40 chars) and existing `archive_page_ocr` / `assistant-ocr` caches at $0.
2. Read uncached scan pages via `archive_assistant_ocr.read_page` (DeepSeek official OCR in `deepseek`
   mode, deterministic simulated OCR in `offline` mode; zero auto-retries; SHA-256 cached forever).
3. Run one structured JSON extraction call (`archive_assistant_provider.json_call`, Flash non-thinking)
   to extract full card facts, per-page roles (cover/scope/amount/stamp/invoice/acceptance/award),
   and comprehensive contract sub-items (`contract_sub_items`).
4. Run deterministic anti-hallucination verification (`archive_fact_verifier.py`) against actual
   source text (amounts, dates, years, PM name, contract code, sub-item amounts/quotes).
5. Cross-check against existing Excel ledger values and explicitly record conflicts (never silently
   overwrite discrepancies; never overwrite `human_verified` packages).
6. Persist per-entity atomically (SCD2 entity + page roles + sub-items + outbox), enabling instant
   crash/pause resume without repurchasing any OCR page.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from time import perf_counter
import unicodedata
from typing import Literal
from uuid import uuid4

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field
import pypdfium2 as pdfium

from ..archive_fact_verifier import (
    verify_amount_wan,
    verify_date,
    verify_quote,
    verify_text_value,
    verify_year,
)
from ..archive_share_scanner import (
    HOT_FULL_OCR_PAGE_LIMIT,
    LLM_CNY_PER_CONTRACT_PEAK,
    OCR_CNY_PER_PAGE,
    inspect_pdf_and_locate_key_pages,
    red_seal_ratio,
)
from ..storage import atomic_json
from . import archive_assistant_ocr as assistant_ocr
from . import archive_assistant_provider as assistant_provider
from . import dashscope_ocr
from . import intranet_paddle_ocr as intranet_ocr
from . import protected_pricing
from .archive_assistant_provider import ArchiveAssistantError
from .audit_text_packer import head_tail_trim_explicit
from ..personnel_roles import (
    is_non_technical_signatory_role,
    normalize_personnel_role_category,
)
from .archive_entities import (
    bump_catalog_revision,
    cached_page_ocr_texts,
    sync_entity_from_materials,
    upsert_contract_personnel_roles,
    upsert_contract_sub_items,
)
from .db import Database
from .library_m3 import Library, MaterialSelection, MaterialWrite, _MATERIALS, strip_auto_review_remarks

_LOGGER = logging.getLogger(__name__)

ENRICHER_SCHEMA = "bid.archive-batch-enricher.v1"
NATIVE_TEXT_MIN_CHARS = 40
GIANT_PDF_MAX_KEY_PAGES = 24
MAX_PROMPT_CHARS = 120_000

VALID_PAGE_ROLES = frozenset({
    "合同封面", "合同首页", "合同范围", "合同金额", "分项报价清单", "合同签章页",
    "关键人员页", "发票", "验收报告", "中标通知书", "结算书",
})
CORE_PAGE_ROLES = VALID_PAGE_ROLES
# Sensitive itemized-pricing pages remain classified in `archive_pages.page_role` for intranet
# browsing, but are NEVER auto-added to default bid-attachment `selection.pages`.
BID_DEFAULT_SELECTION_ROLES = CORE_PAGE_ROLES - {"分项报价清单"}
AUX_PAGE_ROLES = frozenset({
    "目录页", "技术规范/附件", "通用/专用条款", "空白/无字页",
})

_ENRICH_INSTRUCTIONS = """你是中国工程与技术服务招投标公司的档案结构化建卡员。
请严格根据提供的【合同及相关证明原件文本（按文档与物理页标注，并附带零费用初分类 `pre_role` 提示；文中敏感分项单价与分项合价已由内网加密并替换为 `[已加密-分项报价]`，合同总价与发票价税合计已保留）】提取这份业绩合同的结构化档案卡片、关键页角色和综合合同专业分项。

必须遵守以下硬性规则：
1. 所有数字（合同总价、发票总价）、日期、年份、项目经理姓名、业主全称必须直接来自原件文本，严禁推测、反推或编造；原件未出现的字段一律输出 null。
2. 合同总价统一换算为「万元」（例如 1,043,400.00 元 -> 104.34）；并在 `amount_evidence_quote` 摘录原件里载明合同总价的原句。
3. 区分「签订日期（signed_date）」与「实际服务起止日期（service_start_date / service_end_date）」，原件未写明实际服务期时置为 null，不得用签约日期代替。
4. `has_contract_stamp` 仅在确实看到合同签章页/签署盖章内容（或该页检测到红章且含双方落款）时填 true；否则填 false。
5. `key_pages` 只标注真正用于投标引用的核心关键页（合同封面、合同首页、合同范围、合同金额、分项报价清单、合同签章页、关键人员页、发票、验收报告、中标通知书、结算书），不要把普通通用条款、目录或空白页放进 `key_pages`。输入中的 `pre_role` 仅是规则初筛提示，请以实际页面文字为准复核纠偏；`document_id` 与 `page_no` 必须与输入完全一致。
6. 如果合同包含多个不同专业或清晰分项（如既含阴极保护又含管道外检测/交流排流/防腐施工/储罐场站等），请拆出 `sub_items`，每项只写实际实施的品名、规格型号、数量和工程内容（严禁写“不含某某服务”）。**严禁在 `sub_items`、`service_scope` 或 `source_quote` 中写入任何单价、分项合价或估算分项金额**；`sub_items[].amount_wan` 一律输出 `null`（分项报价已在内网独立加密保管）。单一简单合同可留空数组 `[]`。
7. 若输入中附带了 `ledger_reference`（Excel台账参考），仅作核对参考；如原件扫描文本与台账不一致，以原件文本提取结果为准，并在 `evidence_notes` 简要说明差异。
8. 若合同正文、关键人员表或竣工验收单中**明确印有**本方实施人员姓名及岗位（如项目经理/项目负责人、技术负责人/项目总工、安全/质量/检测/阴保工程师、主要项目组成员），请在 `personnel_roles` 列出每人姓名、标准岗位分类（`project_manager` / `technical_lead` / `specialist` / `participant`）、原文岗位名与所在页码；**严禁**把法定代表人、委托代理人、授权签约代表、商务业务员或甲方联系人写入 `personnel_roles` 或 `project_manager_name`。
9. 若合同首页/签章页/验收单明确写有甲方/发包人联系人姓名或未脱敏联系电话，请写入 `client_contact_name` / `client_contact_phone`（严禁填 `[已脱敏]` 占位符）；并在 `project_overview` 用 1 句简明工程概况概括主要工程量或技术内容（不含任何分项单价）。
"""


class ExtractedKeyPage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    document_id: str = Field(min_length=1, max_length=200)
    page_no: int = Field(ge=1, le=10000)
    page_role: Literal[
        "合同封面", "合同首页", "合同范围", "合同金额", "分项报价清单", "合同签章页",
        "关键人员页", "发票", "验收报告", "中标通知书", "结算书",
    ]


class ExtractedSubItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    discipline_tag: str | None = Field(default=None, max_length=64)
    title_or_summary: str = Field(min_length=1, max_length=500)
    amount_wan: float | None = Field(default=None, ge=0)
    source_pages: list[int] = Field(default_factory=list, max_length=20)
    source_quote: str | None = Field(default=None, max_length=300)


class ExtractedPersonnelRole(BaseModel):
    model_config = ConfigDict(extra="ignore")
    person_name: str = Field(min_length=2, max_length=40)
    role_category: Literal["project_manager", "technical_lead", "specialist", "participant"] = "participant"
    role_name: str = Field(min_length=1, max_length=60)
    source_pages: list[int] = Field(default_factory=list, max_length=20)
    source_quote: str | None = Field(default=None, max_length=300)


class ContractEnrichmentOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    contract_code: str | None = Field(default=None, max_length=80)
    project_title: str | None = Field(default=None, max_length=200)
    client_name: str | None = Field(default=None, max_length=200)
    client_contact_name: str | None = Field(default=None, max_length=60)
    client_contact_phone: str | None = Field(default=None, max_length=60)
    contract_amount_wan: float | None = Field(default=None, ge=0)
    amount_evidence_quote: str | None = Field(default=None, max_length=300)
    signed_date: str | None = Field(default=None, max_length=20)
    signed_year: int | None = Field(default=None, ge=1950, le=2100)
    service_start_date: str | None = Field(default=None, max_length=20)
    service_end_date: str | None = Field(default=None, max_length=20)
    project_manager_name: str | None = Field(default=None, max_length=60)
    service_scope: str | None = Field(default=None, max_length=300)
    project_overview: str | None = Field(default=None, max_length=200)
    has_contract_stamp: bool = False
    has_invoice: bool = False
    invoice_total_wan: float | None = Field(default=None, ge=0)
    has_acceptance: bool = False
    has_award_notice: bool = False
    key_pages: list[ExtractedKeyPage] = Field(default_factory=list, max_length=40)
    sub_items: list[ExtractedSubItem] = Field(default_factory=list, max_length=20)
    personnel_roles: list[ExtractedPersonnelRole] = Field(default_factory=list, max_length=15)
    evidence_notes: list[str] = Field(default_factory=list, max_length=12)


@dataclass
class PlannedPage:
    document_id: str
    material_id: str | None
    original_filename: str
    file_format: str
    storage_path: str
    doc_sha256: str
    page_no: int
    total_doc_pages: int
    existing_role: str
    native_text: str
    existing_image_sha: str | None
    source_mode: str  # "native" | "cached" | "pending_ocr"
    has_red_seal: bool = False


@dataclass
class PlannedEntity:
    entity_id: str
    group_key: str | None
    title: str
    contract_code: str | None
    sign_year: int | None
    verification_status: str
    ledger_facts: dict
    doc_count: int
    category: str = "performance_contract"
    has_real_ledger: bool = False
    pages: list[PlannedPage] = field(default_factory=list)

    @property
    def native_count(self) -> int:
        return sum(1 for p in self.pages if p.source_mode == "native")

    @property
    def cached_count(self) -> int:
        return sum(1 for p in self.pages if p.source_mode == "cached")

    @property
    def pending_ocr_count(self) -> int:
        return sum(1 for p in self.pages if p.source_mode == "pending_ocr")


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _clean_text(value: object, limit: int = 200) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", _norm(value)).strip()[:limit]


_TOC_HEAD_RE = re.compile(r"(?:^|\n)\s*目\s*录\s*(?:\n|$)")
_TOC_LINE_RE = re.compile(r"(?:\.{3,}|…{2,}|第[一二三四五六七八九十\d]+[章篇节条])")
_SHORT_NUM_CELL_RE = re.compile(r"^[¥￥]?\s*\d[\d,]*(?:\.\d{1,4})?\s*(?:元|万元|%|项|套|台|米|公里)?$")


def classify_page_role_at_ocr(
    *,
    filename: str,
    page_no: int,
    total_doc_pages: int,
    text: str,
    has_red_seal: bool = False,
) -> dict:
    """Stage-1 zero-cost per-page content classifier run immediately at OCR time.

    Assigns every page a deterministic role + priority tier:
    - `tier='core'`: high-value bidding evidence pages (protected from LLM prompt truncation &
      eligible for bid attachment selection).
    - `tier='aux'`: structural/archive pages (`目录页`, `技术规范/附件`, `通用/专用条款`, `空白/无字页`)
      stored in `archive_pages.page_role` for fast browsing/search without cluttering bid pages.
    """
    fname = _norm(filename)
    txt = _norm(text)
    compact_len = len(re.sub(r"\s+", "", txt))

    # 1. Invoice (standalone or embedded inside a mixed-scan PDF)
    if (
        ("发票" in fname and (compact_len >= 4 or total_doc_pages == 1))
        or any(k in txt for k in ("增值税专用发票", "增值税普通发票", "电子发票", "发票号码", "国家税务总局", "VAT Invoice"))
        or ("价税合计" in txt and ("税额" in txt or "税率" in txt or "购买方" in txt))
    ):
        return {"role": "发票", "tier": "core", "priority": 100}

    # 2. Acceptance / completion report / owner evaluation
    if (
        (any(k in fname for k in ("验收", "竣工报告", "用户评价")) and (compact_len >= 4 or total_doc_pages == 1))
        or any(k in txt for k in ("竣工验收单", "竣工验收报告", "项目验收报告", "工程验收证书", "验收结论", "验收意见", "用户评价表", "Acceptance"))
    ):
        return {"role": "验收报告", "tier": "core", "priority": 98}

    # 3. Award / bid winning notice
    if (
        (any(k in fname for k in ("中标通知书", "成交通知书", "中标结果")) and (compact_len >= 4 or total_doc_pages == 1))
        or any(k in txt for k in ("中标通知书", "成交通知书", "中标结果通知", "Award Notice"))
    ):
        return {"role": "中标通知书", "tier": "core", "priority": 96}

    # 4. Settlement statement
    if (
        (any(k in fname for k in ("结算书", "结算单", "结算审核")) and (compact_len >= 4 or total_doc_pages == 1))
        or any(k in txt for k in ("工程结算书", "结算审核报告", "结算汇总表", "竣工结算书", "最终结算金额"))
    ):
        return {"role": "结算书", "tier": "core", "priority": 94}

    # 5. Blank / virtually empty scan page (unless stamped or standalone proof above)
    if compact_len < 12 and not has_red_seal:
        return {"role": "空白/无字页", "tier": "aux", "priority": 0}

    # 5. Contract signature & official seal page (red-seal aware!)
    has_sig_words = any(
        k in txt for k in ("签署页", "签字盖章", "盖章页", "以下无正文", "Signature", "Official Seal")
    )
    has_party_sig = (
        any(k in txt for k in ("法定代表人", "委托代理人", "授权代表"))
        and any(k in txt for k in ("甲方", "发包人", "乙方", "承包人", "盖章", "签章", "签订日期"))
    )
    if (has_red_seal and (has_sig_words or has_party_sig or "盖章" in txt or "签章" in txt or page_no >= max(2, total_doc_pages - 2))) or has_sig_words or has_party_sig:
        return {"role": "合同签章页", "tier": "core", "priority": 99}

    # 6. Table of contents (early pages only)
    if page_no <= 5 and _TOC_HEAD_RE.search(txt) and len(_TOC_LINE_RE.findall(txt)) >= 3:
        return {"role": "目录页", "tier": "aux", "priority": 35}

    # 7. Bill of quantities / itemized pricing breakdown table
    short_num_lines = sum(1 for ln in txt.splitlines() if _SHORT_NUM_CELL_RE.match(ln.strip()))
    if (
        any(k in txt for k in ("分项报价", "报价明细表", "工程量清单", "费用明细表", "价格清单", "分项计价", "合同价格清单"))
        or (all(k in txt for k in ("单价", "合价")) and short_num_lines >= 4)
        or (any(k in txt for k in ("分项名称", "项目名称", "工程量")) and short_num_lines >= 6)
    ):
        return {"role": "分项报价清单", "tier": "core", "priority": 95}

    # 8. Contract amount / pricing clause page
    if (
        any(k in txt for k in ("合同价款", "合同总价", "合同金额", "签约合同价", "含税总价", "合同含税金额", "Amount WAN"))
        and any(k in txt for k in ("人民币", "万元", "元整", "¥", "￥", "大写", "Amount WAN"))
    ):
        return {"role": "合同金额", "tier": "core", "priority": 97}

    # 9. Key personnel roster / project manager page
    if (
        any(k in txt for k in ("项目经理", "项目负责人", "技术负责人", "拟投入主要人员", "项目管理机构", "主要人员名单"))
        and any(k in txt for k in ("职称", "证书", "执业", "岗位", "职责", "简历", "人员名单", "姓名", "资格"))
    ):
        return {"role": "关键人员页", "tier": "core", "priority": 93}

    # 10. Contract cover (page 1 short/title layout)
    if page_no == 1 and ("合同" in fname or "合同" in txt or "协议" in txt):
        if compact_len <= 420 or not any(k in txt for k in ("第一条", "第二条", "第三条", "1.1", "2.1")):
            return {"role": "合同封面", "tier": "core", "priority": 92}

    # 11. Contract scope / work content page
    if (
        any(k in txt for k in ("服务范围", "工作内容", "工程范围", "承包范围", "服务内容", "工程概况", "Scope of Work", "Scope"))
        and any(k in txt for k in ("第一条", "第二条", "一、", "二、", "工程", "管道", "阴极保护", "检测", "施工", "服务", "Scope"))
    ):
        return {"role": "合同范围", "tier": "core", "priority": 91}

    # 12. Contract first/parties agreement page (early pages)
    if (
        page_no <= 4
        and any(k in txt for k in ("甲方", "发包人", "委托方", "买方"))
        and any(k in txt for k in ("乙方", "承包人", "受托方", "卖方"))
        and any(k in txt for k in ("合同", "协议", "签订", "依照", "民法典"))
    ):
        return {"role": "合同首页", "tier": "core", "priority": 90}

    # 13. Technical specification / annex
    if any(k in txt for k in ("技术规范", "技术规格书", "技术要求", "技术协议", "执行标准", "验收标准", "GB/T", "SY/T", "附件")):
        return {"role": "技术规范/附件", "tier": "aux", "priority": 45}

    # 14. Default general/special contract clauses
    return {"role": "通用/专用条款", "tier": "aux", "priority": 20}


def _select_pdf_pages_for_ocr(
    pdf_path: Path,
    total_pages: int,
    *,
    full_ocr_limit: int = HOT_FULL_OCR_PAGE_LIMIT,
    giant_max_pages: int = GIANT_PDF_MAX_KEY_PAGES,
) -> tuple[list[int], set[int]]:
    """Return `(selected_1based_pages, red_seal_pages)` using full OCR <=40p or key pages >40p."""
    if total_pages <= 0:
        return [], set()
    if total_pages <= full_ocr_limit:
        # Fast low-res red-seal hint pass only on last 4 pages + all pages selected
        red_pages: set[int] = set()
        try:
            with pdfium.PdfDocument(str(pdf_path)) as doc:
                for pno in range(max(1, total_pages - 3), total_pages + 1):
                    with closing(doc[pno - 1]) as pg:
                        with closing(pg.render(scale=0.25)) as bmp:
                            with bmp.to_pil() as im:
                                if red_seal_ratio(im) >= 0.0018:
                                    red_pages.add(pno)
        except Exception:
            pass
        return list(range(1, total_pages + 1)), red_pages

    # >40 pages: use existing red-seal + TOC + structural key-page locator
    inspected = inspect_pdf_and_locate_key_pages(pdf_path, red_seal_scan=True)
    red_set = {pno for pno, _ in inspected.get("red_seal_pages") or ()}
    picked: set[int] = set(range(1, min(7, total_pages + 1)))
    picked.update(range(max(1, total_pages - 3), total_pages + 1))
    picked.update(red_set)
    for cand in inspected.get("key_pages") or ():
        if len(picked) >= giant_max_pages:
            break
        picked.add(int(cand["page"]))
    ordered = sorted(p for p in picked if 1 <= p <= total_pages)[:giant_max_pages]
    return ordered, red_set


def _render_pdf_page_png(pdf_path: Path, page_no: int, dest_path: Path) -> tuple[bytes, str]:
    """Render one PDF page deterministically to PNG bytes for OCR submission and SHA-256 caching."""
    with pdfium.PdfDocument(str(pdf_path)) as doc:
        if not (1 <= page_no <= len(doc)):
            raise ValueError(f"Page {page_no} out of range 1..{len(doc)}")
        with closing(doc[page_no - 1]) as page:
            w, h = page.get_size()
            scale = max(0.25, min(2.2, 2200.0 / max(w, h, 1.0)))
            with closing(page.render(scale=scale)) as raster:
                with raster.to_pil() as img:
                    rgb = img.convert("RGB") if img.mode not in ("RGB", "L") else img
                    buf = BytesIO()
                    rgb.save(buf, format="PNG")
                    if rgb is not img:
                        rgb.close()
    png_bytes = buf.getvalue()
    sha = hashlib.sha256(png_bytes).hexdigest()
    dest_path.write_bytes(png_bytes)
    return png_bytes, sha


def _prepare_image_as_png(
    src_path: Path,
    dest_path: Path,
    *,
    src_sha: str,
    file_format: str,
    max_edge: int = 3000,
) -> tuple[Path, str]:
    """Ensure standalone JPG/PNG scans satisfy DeepSeek OCR's single-frame PNG + dimension/byte limits."""
    try:
        if file_format == "png" and src_path.stat().st_size <= 19_000_000:
            with Image.open(src_path) as im:
                if (
                    im.format == "PNG"
                    and getattr(im, "n_frames", 1) == 1
                    and max(im.size) <= 6000
                    and (im.size[0] * im.size[1]) <= 36_000_000
                ):
                    return src_path, src_sha
    except Exception:
        pass

    with Image.open(src_path) as im:
        normalized = ImageOps.exif_transpose(im)
        if normalized.mode not in ("RGB", "L"):
            rgb = normalized.convert("RGB")
        else:
            rgb = normalized.copy()
        w, h = rgb.size
        if max(w, h) > max_edge:
            ratio = max_edge / float(max(w, h))
            rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
        buf = BytesIO()
        rgb.save(buf, format="PNG")
        rgb.close()
        if normalized is not im:
            normalized.close()
    png_bytes = buf.getvalue()
    sha = hashlib.sha256(png_bytes).hexdigest()
    dest_path.write_bytes(png_bytes)
    return dest_path, sha


def _select_target_entity_rows(
    connection,
    *,
    entity_ids: list[str] | None = None,
    category: str = "performance_contract",
    hot_since_year: int = 2023,
    only_unverified: bool = True,
    include_ai_extracted: bool = False,
    limit: int = 10,
) -> list[dict]:
    cap = max(1, min(500, int(limit)))
    if entity_ids:
        clean_ids = list(dict.fromkeys(_norm(eid) for eid in entity_ids if _norm(eid)))[:cap]
        if not clean_ids:
            return []
        rows = connection.execute(
            """SELECT entity_id, group_key, category, title, contract_code, client_name, sign_year,
                      amount_wan, verification_status, structured_facts, status
                 FROM archive_entities
                WHERE to_rev IS NULL AND entity_id = ANY(%s)
                  AND verification_status <> 'human_verified'
                ORDER BY sign_year DESC NULLS LAST, updated_at DESC, entity_id ASC""",
            (clean_ids,),
        ).fetchall()
        return [dict(r) for r in rows]

    where = ["to_rev IS NULL", "status = 'active'", "category = %s"]
    params: list[object] = [category]
    if category == "performance_contract" and hot_since_year > 0:
        where.append("(sign_year IS NULL OR sign_year >= %s)")
        params.append(int(hot_since_year))
    if only_unverified:
        if include_ai_extracted:
            where.append("verification_status <> 'human_verified'")
        else:
            where.append("verification_status NOT IN ('human_verified', 'ai_extracted')")
    rows = connection.execute(
        f"""SELECT entity_id, group_key, category, title, contract_code, client_name, sign_year,
                   amount_wan, verification_status, structured_facts, status
              FROM archive_entities
             WHERE {' AND '.join(where)}
             ORDER BY sign_year DESC NULLS LAST, amount_wan DESC NULLS LAST, entity_id ASC
             LIMIT %s""",
        (*params, cap),
    ).fetchall()
    return [dict(r) for r in rows]


VALID_OCR_ENGINES = frozenset({"auto", "intranet_paddle", "dashscope", "deepseek", "offline"})


def resolve_ocr_engine(requested: str | None = None, *, backend: str) -> str:
    """Resolve effective OCR engine without ever silently falling back between LAN and cloud OCR."""
    req = (requested or "auto").strip().lower()
    if req not in VALID_OCR_ENGINES:
        req = "auto"
    if req in {"intranet_paddle", "dashscope", "deepseek", "offline"}:
        return req
    if backend == "offline":
        return "offline"
    configured_default = dashscope_ocr.configured_archive_ocr_engine()
    if configured_default:
        return configured_default
    if intranet_ocr.intranet_ocr_url():
        return "intranet_paddle"
    return "deepseek"


def _allowed_cache_modes(ocr_engine: str) -> tuple[str, ...]:
    if ocr_engine == "intranet_paddle":
        return ("intranet_paddle", "deepseek", "tender_reuse")
    if ocr_engine == "dashscope":
        return ("dashscope", "deepseek", "tender_reuse")
    if ocr_engine == "deepseek":
        return ("deepseek", "tender_reuse")
    return ("offline", "intranet_paddle", "dashscope", "deepseek", "tender_reuse")


def _plan_entity(
    library: Library,
    connection,
    ent_row: dict,
    *,
    ocr_engine: str,
    full_ocr_limit: int = HOT_FULL_OCR_PAGE_LIMIT,
    intranet_server_engine: str | None = None,
) -> PlannedEntity:
    eid = ent_row["entity_id"]
    docs = connection.execute(
        """SELECT document_id, material_id, original_filename, file_format, sha256, storage_path, page_count
             FROM archive_documents
            WHERE entity_id = %s AND status = 'active'
            ORDER BY original_filename ASC, document_id ASC""",
        (eid,),
    ).fetchall()
    existing_pages_rows = connection.execute(
        """SELECT document_id, page_no, page_role, native_text, image_sha256
             FROM archive_pages
            WHERE entity_id = %s AND status = 'active'""",
        (eid,),
    ).fetchall()
    page_by_key = {(r["document_id"], int(r["page_no"])): r for r in existing_pages_rows}
    known_img_shas = [r["image_sha256"] for r in existing_pages_rows if r.get("image_sha256")]
    known_img_shas.extend(d["sha256"] for d in docs if d["file_format"] in {"png", "jpeg"})
    cached_ocr = cached_page_ocr_texts(
        connection,
        known_img_shas,
        allowed_modes=_allowed_cache_modes(ocr_engine),
        intranet_engine_tag=intranet_server_engine if ocr_engine == "intranet_paddle" else None,
    )

    planned_pages: list[PlannedPage] = []
    for doc in docs:
        fmt = doc["file_format"]
        if fmt not in {"pdf", "png", "jpeg"}:
            continue
        try:
            disk_path = library.store.resolve(doc["storage_path"])
        except Exception:
            continue
        if not disk_path.is_file():
            continue

        if fmt == "pdf":
            total_p = int(doc["page_count"] or 1)
            selected_pnos, red_pages = _select_pdf_pages_for_ocr(
                disk_path, total_p, full_ocr_limit=full_ocr_limit
            )
            for pno in selected_pnos:
                pr = page_by_key.get((doc["document_id"], pno)) or {}
                ntext = _norm(pr.get("native_text"))
                ish = pr.get("image_sha256")
                if len(re.sub(r"\s+", "", ntext)) >= NATIVE_TEXT_MIN_CHARS:
                    mode = "native"
                elif ish and ish in cached_ocr:
                    mode = "cached"
                else:
                    mode = "pending_ocr"
                planned_pages.append(PlannedPage(
                    document_id=doc["document_id"],
                    material_id=doc["material_id"],
                    original_filename=doc["original_filename"],
                    file_format=fmt,
                    storage_path=doc["storage_path"],
                    doc_sha256=doc["sha256"],
                    page_no=pno,
                    total_doc_pages=total_p,
                    existing_role=_norm(pr.get("page_role")),
                    native_text=ntext,
                    existing_image_sha=ish,
                    source_mode=mode,
                    has_red_seal=(pno in red_pages),
                ))
        else:
            pr = page_by_key.get((doc["document_id"], 1)) or {}
            ish = pr.get("image_sha256") or doc["sha256"]
            mode = "cached" if (ish in cached_ocr or doc["sha256"] in cached_ocr) else "pending_ocr"
            has_red = False
            try:
                with Image.open(disk_path) as im:
                    has_red = red_seal_ratio(im) >= 0.0018
            except Exception:
                pass
            planned_pages.append(PlannedPage(
                document_id=doc["document_id"],
                material_id=doc["material_id"],
                original_filename=doc["original_filename"],
                file_format=fmt,
                storage_path=doc["storage_path"],
                doc_sha256=doc["sha256"],
                page_no=1,
                total_doc_pages=1,
                existing_role=_norm(pr.get("page_role")),
                native_text="",
                existing_image_sha=ish,
                source_mode=mode,
                has_red_seal=has_red,
            ))

    mat_ids = [d["material_id"] for d in docs if d.get("material_id")]
    has_real_ledger = False
    if mat_ids:
        lr = connection.execute(
            """SELECT bool_or((v.source_metadata->>'ledger_matched') = 'true') AS has_ledger
                 FROM company_material_versions v
                WHERE v.material_id = ANY(%s)
                  AND v.version = (
                      SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id
                  )""",
            (mat_ids,),
        ).fetchone()
        has_real_ledger = bool(lr and lr.get("has_ledger"))

    return PlannedEntity(
        entity_id=eid,
        group_key=ent_row["group_key"],
        title=ent_row["title"],
        contract_code=ent_row["contract_code"],
        sign_year=ent_row["sign_year"],
        verification_status=ent_row["verification_status"],
        ledger_facts=dict(ent_row.get("structured_facts") or {}),
        doc_count=len(docs),
        category=str(ent_row.get("category") or "performance_contract"),
        has_real_ledger=has_real_ledger,
        pages=planned_pages,
    )


def estimate_batch_enrichment(
    library: Library,
    actor_id: str,
    *,
    entity_ids: list[str] | None = None,
    category: str = "performance_contract",
    hot_since_year: int = 2023,
    only_unverified: bool = True,
    include_ai_extracted: bool = False,
    limit: int = 10,
    full_ocr_limit: int = HOT_FULL_OCR_PAGE_LIMIT,
    ocr_engine: str = "auto",
    redact_sensitive: bool = True,
) -> dict:
    """Zero-cost preflight cost & page estimate before launching OCR + Flash enrichment."""
    library.require_admin(actor_id)
    backend = assistant_provider.backend()
    effective_ocr = resolve_ocr_engine(ocr_engine, backend=backend)
    ds_status = dashscope_ocr.dashscope_ocr_status()
    if effective_ocr == "intranet_paddle":
        intranet_health = intranet_ocr.check_intranet_ocr_health()
    else:
        lan_url = intranet_ocr.intranet_ocr_url()
        intranet_health = {
            "configured": bool(lan_url),
            "ok": False,
            "url": lan_url,
            "device": "",
            "error": "当前使用阿里云百炼 OCR，未探测内网 OCR" if (effective_ocr == "dashscope" and lan_url) else "",
        }
    started = perf_counter()

    with library.db._transaction() as conn:
        rows = _select_target_entity_rows(
            conn,
            entity_ids=entity_ids,
            category=category,
            hot_since_year=hot_since_year,
            only_unverified=only_unverified,
            include_ai_extracted=include_ai_extracted,
            limit=limit,
        )
        intranet_engine_tag = (intranet_health.get("engine") or None) if intranet_health.get("ok") else None
        planned = [
            _plan_entity(
                library,
                conn,
                r,
                ocr_engine=effective_ocr,
                full_ocr_limit=full_ocr_limit,
                intranet_server_engine=intranet_engine_tag,
            )
            for r in rows
        ]

    total_pages = sum(len(pe.pages) for pe in planned)
    native_pages = sum(pe.native_count for pe in planned)
    cached_pages = sum(pe.cached_count for pe in planned)
    pending_pages = sum(pe.pending_ocr_count for pe in planned)
    if effective_ocr == "deepseek":
        est_ocr_cny = round(pending_pages * OCR_CNY_PER_PAGE, 4)
    elif effective_ocr == "dashscope":
        est_ocr_cny = round(pending_pages * dashscope_ocr.DASHSCOPE_OCR_CNY_PER_PAGE, 4)
    else:
        est_ocr_cny = 0.0
    est_llm_cny = round(len(planned) * LLM_CNY_PER_CONTRACT_PEAK * 1.5, 4) if backend == "deepseek" else 0.0
    est_total_cny = round(est_ocr_cny + est_llm_cny, 2)
    sec_per_page = (
        0.45 if effective_ocr == "intranet_paddle"
        else 3.2 if effective_ocr == "dashscope"
        else 1.4 if effective_ocr == "deepseek"
        else 0.08
    )
    est_minutes = round((pending_pages * sec_per_page + len(planned) * (2.5 if backend == "deepseek" else 0.3)) / 60.0, 1)

    return {
        "schema_version": ENRICHER_SCHEMA,
        "backend": backend,
        "ocr_engine": effective_ocr,
        "redact_sensitive": bool(redact_sensitive),
        "intranet_ocr": intranet_health,
        "dashscope_ocr": ds_status,
        "hot_since_year": hot_since_year,
        "full_ocr_page_limit": full_ocr_limit,
        "counts": {
            "target_entities": len(planned),
            "total_pages_selected": total_pages,
            "native_text_pages": native_pages,
            "cached_ocr_pages": cached_pages,
            "pending_ocr_pages": pending_pages,
            "estimated_ocr_cny": round(est_ocr_cny, 2),
            "estimated_llm_cny": round(est_llm_cny, 2),
            "estimated_total_cny": est_total_cny,
            "estimated_minutes": est_minutes,
            "elapsed_seconds": round(perf_counter() - started, 3),
        },
        "entities": [
            {
                "entity_id": pe.entity_id,
                "group_key": pe.group_key,
                "contract_code": pe.contract_code,
                "title": pe.title,
                "sign_year": pe.sign_year,
                "verification_status": pe.verification_status,
                "doc_count": pe.doc_count,
                "selected_pages": len(pe.pages),
                "native_pages": pe.native_count,
                "cached_pages": pe.cached_count,
                "pending_ocr_pages": pe.pending_ocr_count,
            }
            for pe in planned
        ],
    }


# ---------------------------------------------------------------------------
# Deterministic Anti-Hallucination Fact Verification & Ledger Reconciliation
# ---------------------------------------------------------------------------

def verify_enrichment_against_text(
    extracted: ContractEnrichmentOutput,
    source_text: str,
    *,
    valid_doc_pages: dict[str, int],
    existing_facts: dict | None = None,
    has_real_ledger: bool = False,
) -> dict:
    """Verify every model-proposed numeric, date, name, and sub-item fact against actual source text.

    Ledger-conflict alerts are ONLY raised when `has_real_ledger=True` (i.e. an actual Excel/CSV
    ledger row matched this contract), never against filename/folder heuristic hints.
    """
    existing = existing_facts or {}
    verified_facts: dict[str, object] = {}
    rejected_fields: dict[str, str] = {}
    conflicts: list[dict] = []

    if extracted.contract_code:
        cc = _clean_text(extracted.contract_code, 80)
        if verify_text_value(cc, source_text) or cc == _norm(existing.get("contract_code")):
            verified_facts["contract_code"] = cc
        else:
            rejected_fields["contract_code"] = "not_found_in_source"

    if extracted.client_name:
        cn = _clean_text(extracted.client_name, 190)
        # Accept if full name OR its leading 6 chars appear in OCR text (handles minor line breaks/suffixes)
        if verify_text_value(cn, source_text) or (len(cn) >= 6 and verify_text_value(cn[:6], source_text)):
            verified_facts["client_name"] = cn
            if has_real_ledger:
                old_cn = _norm(existing.get("client_name"))
                if old_cn and old_cn != cn and not (old_cn in cn or cn in old_cn):
                    conflicts.append({"field": "client_name", "ledger": old_cn, "original_ocr": cn})
        else:
            rejected_fields["client_name"] = "not_found_in_source"

    if extracted.contract_amount_wan is not None:
        ok, reason = verify_amount_wan(extracted.contract_amount_wan, source_text)
        if ok:
            amt = round(float(extracted.contract_amount_wan), 4)
            verified_facts["contract_amount_wan"] = amt
            if has_real_ledger:
                old_raw = existing.get("contract_amount_wan")
                if old_raw not in (None, "") and not isinstance(old_raw, bool):
                    try:
                        old_amt = float(old_raw)
                        if old_amt > 0 and abs(old_amt - amt) / max(old_amt, amt) > 0.01:
                            conflicts.append({"field": "contract_amount_wan", "ledger": old_amt, "original_ocr": amt})
                    except (TypeError, ValueError):
                        pass
        else:
            rejected_fields["contract_amount_wan"] = reason

    if extracted.signed_date:
        ok, reason = verify_date(extracted.signed_date, source_text)
        if ok:
            verified_facts["signed_year"] = extracted.signed_date[:4]
        else:
            rejected_fields["signed_date"] = reason

    if "signed_year" not in verified_facts and extracted.signed_year is not None:
        ok, reason = verify_year(extracted.signed_year, source_text)
        if ok:
            verified_facts["signed_year"] = str(extracted.signed_year)
        else:
            rejected_fields["signed_year"] = reason

    if has_real_ledger and "signed_year" in verified_facts and existing.get("signed_year"):
        old_yr = str(existing["signed_year"]).strip()
        if old_yr and old_yr != str(verified_facts["signed_year"]):
            conflicts.append({"field": "signed_year", "ledger": old_yr, "original_ocr": str(verified_facts["signed_year"])})

    for date_key in ("service_start_date", "service_end_date"):
        val = getattr(extracted, date_key)
        if val:
            ok, reason = verify_date(val, source_text)
            if ok:
                verified_facts[date_key] = val
            else:
                rejected_fields[date_key] = reason

    if extracted.project_manager_name:
        pm = _clean_text(extracted.project_manager_name, 60)
        if verify_text_value(pm, source_text):
            verified_facts["project_manager_name"] = pm
        else:
            rejected_fields["project_manager_name"] = "not_found_in_source"

    if extracted.service_scope:
        scope = _clean_text(protected_pricing.sanitize_sub_item_summary(extracted.service_scope), 200)
        if scope:
            verified_facts["service_scope"] = scope

    if extracted.project_overview:
        ov = _clean_text(protected_pricing.sanitize_sub_item_summary(extracted.project_overview), 200)
        if ov:
            verified_facts["project_overview"] = ov

    if extracted.client_contact_name:
        ccn = _clean_text(extracted.client_contact_name, 60)
        if ccn and "脱敏" not in ccn and verify_text_value(ccn, source_text):
            verified_facts["client_contact_name"] = ccn

    if extracted.client_contact_phone:
        ccp = _clean_text(extracted.client_contact_phone, 60)
        if ccp and "脱敏" not in ccp and "[" not in ccp and verify_text_value(ccp, source_text):
            verified_facts["client_contact_phone"] = ccp

    # Evidence flags (only upgrade to True when supported)
    if extracted.has_contract_stamp:
        verified_facts["has_contract_stamp"] = True
    if extracted.has_invoice:
        verified_facts["has_invoice"] = True
    if extracted.has_acceptance:
        verified_facts["has_acceptance"] = True
    if extracted.has_award_notice:
        verified_facts["has_award_notice"] = True

    # Verify key pages against actual (document_id, page_count)
    verified_key_pages: list[dict] = []
    seen_kp: set[tuple[str, int]] = set()
    for kp in extracted.key_pages:
        max_p = valid_doc_pages.get(kp.document_id)
        if max_p is None or not (1 <= kp.page_no <= max_p):
            continue
        if (kp.document_id, kp.page_no) in seen_kp:
            continue
        seen_kp.add((kp.document_id, kp.page_no))
        verified_key_pages.append({"document_id": kp.document_id, "page_no": kp.page_no, "page_role": kp.page_role})

    # Verify comprehensive contract sub-items (strictly strip itemized prices — stored encrypted separately)
    max_any_page = max(valid_doc_pages.values(), default=1)
    verified_sub_items: list[dict] = []
    for si in extracted.sub_items:
        summary = _clean_text(protected_pricing.sanitize_sub_item_summary(si.title_or_summary), 500)
        if not summary:
            continue
        amt_val: float | None = None
        quote_val: str | None = None
        if si.source_quote:
            clean_quote, _, _, _ = protected_pricing.redact_itemized_pricing_text(si.source_quote)
            if verify_quote(si.source_quote, source_text) or verify_quote(clean_quote, source_text):
                quote_val = _clean_text(clean_quote, 300)
        pages_clean = sorted({int(p) for p in si.source_pages if 1 <= int(p) <= max_any_page})[:20]
        verified_sub_items.append({
            "discipline_tag": _clean_text(si.discipline_tag, 64) or None,
            "title_or_summary": summary,
            "amount_wan": amt_val,
            "source_pages": pages_clean,
            "source_quote": quote_val,
        })

    # Verify extracted multi-role project delivery personnel strictly against source_text
    verified_personnel_roles: list[dict] = []
    seen_pr: set[tuple[str, str]] = set()
    for pr in extracted.personnel_roles:
        pname = _clean_text(pr.person_name, 40)
        if len(pname) < 2 or not verify_text_value(pname, source_text):
            continue
        if is_non_technical_signatory_role(pr.role_name):
            continue
        rcat, rname = normalize_personnel_role_category(pr.role_name, pr.role_category)
        if (pname, rcat) in seen_pr:
            continue
        seen_pr.add((pname, rcat))
        pages_clean = sorted({int(p) for p in pr.source_pages if 1 <= int(p) <= max_any_page})[:20]
        quote_val = _clean_text(pr.source_quote, 300) if (pr.source_quote and verify_quote(pr.source_quote, source_text)) else None
        verified_personnel_roles.append({
            "person_name": pname,
            "role_category": rcat,
            "role_name": rname,
            "evidence_source": "document_attested",
            "source_pages": pages_clean,
            "source_quote": quote_val,
        })
    if verified_facts.get("project_manager_name"):
        pm_v = str(verified_facts["project_manager_name"])
        if (pm_v, "project_manager") not in seen_pr:
            verified_personnel_roles.insert(0, {
                "person_name": pm_v,
                "role_category": "project_manager",
                "role_name": "项目经理",
                "evidence_source": "document_attested",
                "source_pages": [],
                "source_quote": None,
            })
    else:
        first_pm = next((r["person_name"] for r in verified_personnel_roles if r["role_category"] == "project_manager"), None)
        if first_pm:
            verified_facts["project_manager_name"] = first_pm

    # Clean project title if verified (or fallback to existing)
    verified_title = _clean_text(extracted.project_title, 180) if extracted.project_title else None

    return {
        "verified_title": verified_title,
        "verified_facts": verified_facts,
        "verified_key_pages": verified_key_pages,
        "verified_sub_items": verified_sub_items,
        "verified_personnel_roles": verified_personnel_roles,
        "rejected_fields": rejected_fields,
        "conflicts": conflicts,
        "evidence_notes": [_clean_text(n, 200) for n in extracted.evidence_notes if _clean_text(n, 200)],
    }


def _offline_extract_contract(pe: PlannedEntity, page_texts: list[dict]) -> ContractEnrichmentOutput:
    """Deterministic zero-cost offline extractor reusing Stage-1 OCR page pre-classification."""
    combined = "\n".join(pt["text"] for pt in page_texts)
    key_pages: list[ExtractedKeyPage] = []
    has_stamp = False
    has_inv = False
    has_acc = False
    has_award = False

    for pt in page_texts:
        role = pt.get("pre_role") or ""
        if not role:
            role = classify_page_role_at_ocr(
                filename=pt["filename"],
                page_no=pt["page_no"],
                total_doc_pages=pt["total_doc_pages"],
                text=pt["text"],
                has_red_seal=bool(pt.get("has_red_seal")),
            )["role"]
        doc_id = pt["document_id"]
        pno = pt["page_no"]
        if role == "发票":
            has_inv = True
        elif role == "验收报告":
            has_acc = True
        elif role == "中标通知书":
            has_award = True
        elif role == "合同签章页":
            has_stamp = True
        if role in CORE_PAGE_ROLES:
            key_pages.append(ExtractedKeyPage(document_id=doc_id, page_no=pno, page_role=role))

    # Parse simple patterns from offline native/simulated text
    amt_wan: float | None = None
    m_wan = re.search(r"Amount WAN:\s*([0-9]+(?:\.[0-9]+)?)", combined)
    if m_wan:
        amt_wan = float(m_wan.group(1))
    elif pe.ledger_facts.get("contract_amount_wan") is not None:
        try:
            cand = float(pe.ledger_facts["contract_amount_wan"])
            if verify_amount_wan(cand, combined)[0]:
                amt_wan = cand
        except (TypeError, ValueError):
            pass

    sign_date: str | None = None
    m_date = re.search(r"(?:Date:|签订日期[：:]?)\s*(\d{4}-\d{2}-\d{2})", combined)
    if m_date:
        sign_date = m_date.group(1)

    return ContractEnrichmentOutput(
        contract_code=pe.contract_code,
        project_title=None,
        client_name=None,
        contract_amount_wan=amt_wan,
        signed_date=sign_date,
        signed_year=int(sign_date[:4]) if sign_date else pe.sign_year,
        has_contract_stamp=has_stamp,
        has_invoice=has_inv,
        has_acceptance=has_acc,
        has_award_notice=has_award,
        key_pages=key_pages[:40],
        sub_items=[],
        evidence_notes=["离线确定性模式预演完成（已执行全页初分类，未调用外部模型）"],
    )


def _assemble_prompt_payload(
    pe: PlannedEntity,
    page_texts: list[dict],
    *,
    redact_sensitive: bool = True,
    redacted_text_by_key: dict[tuple[str, int], str] | None = None,
    pricing_redacted_count: int = 0,
) -> tuple[str, dict[str, int]]:
    """Build bounded JSON prompt payload protecting Stage-1 core & red-seal pages from truncation.

    Allocates MAX_PROMPT_CHARS in priority order (`core` + `red_seal` first, then `技术规范/附件`,
    `目录页`, and `通用/专用条款` last; drops `空白/无字页`), then restores natural document/page order.
    """
    candidates: list[tuple[int, int, dict]] = []
    for idx, pt in enumerate(page_texts):
        txt = pt["text"].strip()
        if not txt:
            continue
        pre_role = pt.get("pre_role") or ""
        if pre_role == "空白/无字页":
            continue
        prio = int(pt.get("pre_priority") or 0)
        if prio <= 0:
            cls = classify_page_role_at_ocr(
                filename=pt["filename"],
                page_no=pt["page_no"],
                total_doc_pages=pt["total_doc_pages"],
                text=txt,
                has_red_seal=bool(pt.get("has_red_seal")),
            )
            pre_role = cls["role"]
            prio = cls["priority"]
        if pt.get("has_red_seal"):
            prio = max(prio, 96)
        if pt["page_no"] <= 4 or pt["page_no"] >= max(1, pt["total_doc_pages"] - 2):
            prio = max(prio, 80)
        candidates.append((prio, idx, {**pt, "pre_role": pre_role, "pre_priority": prio}))

    # Allocate budget to highest-value pages FIRST so long middle clauses never push out core pages
    candidates.sort(key=lambda item: (-item[0], item[1]))
    # Fit-first check: when the entire contract fits inside MAX_PROMPT_CHARS, send 100% verbatim
    # without arbitrary per-page tail chopping (4500/1800) so bottom seals/dates/totals survive!
    prepared_texts: list[str] = []
    for _prio, _orig_idx, pt in candidates:
        key = (pt["document_id"], int(pt["page_no"]))
        raw_page_txt = (
            redacted_text_by_key[key].strip()
            if (redact_sensitive and redacted_text_by_key is not None and key in redacted_text_by_key)
            else pt["text"].strip()
        )
        prepared_texts.append(raw_page_txt)
    fits_all_pages = sum(len(t) for t in prepared_texts) <= MAX_PROMPT_CHARS

    chosen_with_order: list[tuple[int, dict]] = []
    omitted_pages_meta: list[dict[str, object]] = []
    used_chars = 0
    total_redacted = {
        "id_cards": 0,
        "bank_accounts": 0,
        "phones": 0,
        "itemized_prices": int(pricing_redacted_count or 0) if redacted_text_by_key is not None else 0,
    }
    for (prio, orig_idx, pt), raw_page_txt in zip(candidates, prepared_texts):
        key = (pt["document_id"], int(pt["page_no"]))
        txt = raw_page_txt
        was_trimmed = False
        omitted_chars = 0
        if fits_all_pages:
            snippet = txt
        else:
            max_page_chars = 6500 if prio >= 80 else 2400
            if len(txt) > max_page_chars:
                snippet, was_trimmed, omitted_chars = head_tail_trim_explicit(
                    txt, max_page_chars, head_ratio=0.45, unit_hint="合同扫描页"
                )
            else:
                snippet = txt
            if used_chars + len(snippet) > MAX_PROMPT_CHARS:
                if prio >= 85:
                    remaining = MAX_PROMPT_CHARS - used_chars
                    if remaining >= 400:
                        snippet, was_trimmed, omitted_chars = head_tail_trim_explicit(
                            txt, min(2400, remaining), head_ratio=0.45, unit_hint="合同核心页"
                        )
                    else:
                        omitted_pages_meta.append({"filename": pt["filename"], "page_no": pt["page_no"], "pre_role": pt["pre_role"]})
                        continue
                else:
                    omitted_pages_meta.append({"filename": pt["filename"], "page_no": pt["page_no"], "pre_role": pt["pre_role"]})
                    continue
        if redact_sensitive:
            already_pricing_redacted = redacted_text_by_key is not None and key in redacted_text_by_key
            snippet, rc = intranet_ocr.redact_sensitive_text_for_llm(
                snippet,
                redact_itemized_pricing=(not already_pricing_redacted),
            )
            for k in total_redacted:
                total_redacted[k] += int(rc.get(k, 0))
        blk: dict[str, object] = {
            "document_id": pt["document_id"],
            "filename": pt["filename"],
            "page_no": pt["page_no"],
            "total_pages": pt["total_doc_pages"],
            "pre_role": pt["pre_role"],
            "red_seal_detected": bool(pt.get("has_red_seal")),
            "text": snippet,
        }
        if was_trimmed:
            blk["truncated"] = True
            blk["omitted_chars"] = omitted_chars
        chosen_with_order.append((orig_idx, blk))
        used_chars += len(snippet)

    # Restore original document + physical page reading order for DeepSeek
    chosen_with_order.sort(key=lambda item: item[0])
    selected_blocks = [blk for _, blk in chosen_with_order]

    payload_obj: dict[str, object] = {
        "existing_entity_title": pe.title,
        "existing_contract_code": pe.contract_code,
        "ledger_reference": {
            k: pe.ledger_facts.get(k)
            for k in ("contract_code", "client_name", "contract_amount_wan", "signed_year", "project_manager_name", "service_scope")
            if pe.ledger_facts.get(k) not in (None, "")
        },
        "pages": selected_blocks,
    }
    if omitted_pages_meta:
        payload_obj["omitted_pages_count"] = len(omitted_pages_meta)
        payload_obj["omitted_pages_sample"] = omitted_pages_meta[:12]
    return json.dumps(payload_obj, ensure_ascii=False), total_redacted


def merge_two_stage_page_roles(
    page_texts: list[dict],
    verified_key_pages: list[dict],
    *,
    llm_refined: bool,
) -> dict:
    """Reconcile Stage-1 OCR full-page pre-classifications with Stage-2 DeepSeek core key pages.

    Returns:
      - `all_page_roles`: `{(document_id, page_no): final_role}` for EVERY classified page (core + aux)
      - `core_key_pages_by_doc`: `{document_id: [sorted core page_nos]}` for bid `selection.pages`
      - `first_role_by_doc`: `{document_id: primary_role}` (for single-image PNG/JPEG materials)
      - `role_summary`: `{role: count}` ordered by count desc
    """
    verified_map = {(kp["document_id"], int(kp["page_no"])): kp["page_role"] for kp in verified_key_pages}
    has_llm_key_pages = bool(llm_refined and verified_map)

    all_page_roles: dict[tuple[str, int], str] = {}
    core_pages_by_doc: dict[str, set[int]] = {}
    first_role_by_doc: dict[str, str] = {}

    for pt in page_texts:
        key = (pt["document_id"], int(pt["page_no"]))
        pre_role = str(pt.get("pre_role") or "").strip() or "通用/专用条款"
        if key in verified_map:
            final_role = verified_map[key]
        elif has_llm_key_pages and pre_role in CORE_PAGE_ROLES:
            # Keep standalone proof & red-seal signature pages if Stage 2 omitted them; demote unconfirmed body guesses
            if pre_role in {"发票", "验收报告", "中标通知书", "结算书"} or (pre_role == "合同签章页" and pt.get("has_red_seal")):
                final_role = pre_role
            else:
                final_role = "通用/专用条款"
        else:
            final_role = pre_role
        all_page_roles[key] = final_role
        if final_role in BID_DEFAULT_SELECTION_ROLES:
            core_pages_by_doc.setdefault(pt["document_id"], set()).add(int(pt["page_no"]))
            first_role_by_doc.setdefault(pt["document_id"], final_role)

    # Also honor any verified key page whose page wasn't in page_texts (edge guard)
    for (did, pno), role in verified_map.items():
        if (did, pno) not in all_page_roles:
            all_page_roles[(did, pno)] = role
        if role in BID_DEFAULT_SELECTION_ROLES:
            core_pages_by_doc.setdefault(did, set()).add(pno)
            first_role_by_doc.setdefault(did, role)

    counts: dict[str, int] = {}
    for role in all_page_roles.values():
        counts[role] = counts.get(role, 0) + 1
    role_summary = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    return {
        "all_page_roles": all_page_roles,
        "core_key_pages_by_doc": {did: sorted(pnos) for did, pnos in core_pages_by_doc.items()},
        "first_role_by_doc": first_role_by_doc,
        "role_summary": role_summary,
    }


def enrich_single_entity(
    library: Library,
    actor_id: str,
    pe: PlannedEntity,
    *,
    backend: str,
    ocr_engine: str = "auto",
    redact_sensitive: bool = True,
    intranet_server_engine: str | None = None,
    progress_cb: Callable[[dict], None] | None = None,
) -> dict:
    """Run OCR (intranet/cached/live) + Stage-1 per-page classification + Stage-2 DeepSeek refinement + persist."""
    started = perf_counter()
    effective_ocr = resolve_ocr_engine(ocr_engine, backend=backend)
    cache_modes = _allowed_cache_modes(effective_ocr)
    ocr_called = 0
    ocr_cached = 0
    ocr_native = 0
    ocr_failed: list[dict] = []
    page_texts: list[dict] = []
    review_pages: list[dict] = []
    page_scores: list[float] = []
    valid_doc_pages: dict[str, int] = {}
    bound_image_shas: list[tuple[str, str, int]] = []
    redacted_counts = {"id_cards": 0, "bank_accounts": 0, "phones": 0, "itemized_prices": 0}
    total_planned_pages = len(pe.pages)

    def _report_progress(
        stage: str,
        *,
        page_index: int = 0,
        completed_pages: int = 0,
        filename: str = "",
        page_no: int = 0,
    ) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb({
                "stage": stage,
                "page_index": page_index,
                "page_total": total_planned_pages,
                "completed_pages": completed_pages,
                "page_filename": filename,
                "page_no": page_no,
                "ocr_native": ocr_native,
                "ocr_cached": ocr_cached,
                "ocr_called": ocr_called,
            })
        except Exception:
            pass

    def _append_classified_page(pp: PlannedPage, text: str) -> dict:
        cls = classify_page_role_at_ocr(
            filename=pp.original_filename,
            page_no=pp.page_no,
            total_doc_pages=pp.total_doc_pages,
            text=text,
            has_red_seal=pp.has_red_seal,
        )
        page_texts.append({
            "document_id": pp.document_id,
            "filename": pp.original_filename,
            "page_no": pp.page_no,
            "total_doc_pages": pp.total_doc_pages,
            "has_red_seal": pp.has_red_seal,
            "text": text,
            "pre_role": cls["role"],
            "pre_tier": cls["tier"],
            "pre_priority": cls["priority"],
        })
        return cls

    library.temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="enrich-ocr-", dir=library.temporary_root) as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, pp in enumerate(pe.pages, start=1):
            valid_doc_pages[pp.document_id] = max(valid_doc_pages.get(pp.document_id, 1), pp.total_doc_pages)
            _report_progress(
                "ocr",
                page_index=idx,
                completed_pages=idx - 1,
                filename=pp.original_filename,
                page_no=pp.page_no,
            )
            if pp.source_mode == "native":
                ocr_native += 1
                _append_classified_page(pp, pp.native_text)
                _report_progress(
                    "ocr",
                    page_index=idx,
                    completed_pages=idx,
                    filename=pp.original_filename,
                    page_no=pp.page_no,
                )
                continue

            disk_path = library.store.resolve(pp.storage_path)
            if pp.file_format == "pdf":
                png_path = tmp_root / f"{pp.document_id}_p{pp.page_no:05d}.png"
                _, img_sha = _render_pdf_page_png(disk_path, pp.page_no, png_path)
            else:
                png_path, img_sha = _prepare_image_as_png(
                    disk_path,
                    tmp_root / f"{pp.document_id}_img.png",
                    src_sha=pp.doc_sha256,
                    file_format=pp.file_format,
                )

            bound_image_shas.append((img_sha, pp.document_id, pp.page_no))
            # Bind rendered image_sha256 onto archive_pages so subsequent runs hit PG cache directly
            if img_sha != pp.existing_image_sha:
                with library.db._transaction() as conn:
                    conn.execute(
                        """UPDATE archive_pages
                              SET image_sha256 = %s, updated_at = clock_timestamp()
                            WHERE entity_id = %s AND document_id = %s AND page_no = %s""",
                        (img_sha, pe.entity_id, pp.document_id, pp.page_no),
                    )

            # Fast check PG archive_page_ocr first (isolated by engine policy)
            cached_text = None
            with library.db._transaction() as conn:
                cached_text = cached_page_ocr_texts(
                    conn,
                    [img_sha],
                    allowed_modes=cache_modes,
                    intranet_engine_tag=intranet_server_engine if effective_ocr == "intranet_paddle" else None,
                ).get(img_sha)

            if cached_text is not None:
                ocr_cached += 1
                cls = _append_classified_page(pp, cached_text)
                cached_items = None
                if effective_ocr == "intranet_paddle":
                    disk_hit = intranet_ocr.lookup_intranet_cache(
                        library, img_sha, server_engine=intranet_server_engine
                    )
                    if disk_hit is not None:
                        cached_items = disk_hit.get("items")
                    qa = intranet_ocr.analyze_intranet_page_quality(
                        document_id=pp.document_id,
                        filename=pp.original_filename,
                        page_no=pp.page_no,
                        text=cached_text,
                        items=cached_items,
                        has_red_seal=pp.has_red_seal,
                        page_tier=cls["tier"],
                    )
                    if qa["avg_score"] is not None:
                        page_scores.append(qa["avg_score"])
                    if qa["needs_review"]:
                        review_pages.append(qa)
                _report_progress(
                    "ocr",
                    page_index=idx,
                    completed_pages=idx,
                    filename=pp.original_filename,
                    page_no=pp.page_no,
                )
                continue

            if effective_ocr == "intranet_paddle":
                res = intranet_ocr.read_page_intranet(
                    library, png_path, img_sha, server_engine=intranet_server_engine
                )
            elif effective_ocr == "dashscope":
                res = dashscope_ocr.read_page_dashscope(library, png_path, img_sha)
            else:
                res = assistant_ocr.read_page(library, png_path, img_sha, effective_ocr)
            ocr_called += int(res.get("called") or 0)
            status = res.get("ocr_status")
            if status == "cached":
                ocr_cached += 1
            if status == "failed":
                ocr_failed.append({
                    "document_id": pp.document_id,
                    "filename": pp.original_filename,
                    "page_no": pp.page_no,
                    "error_code": res.get("ocr_error_code") or "OCR_FAILED",
                })
                _report_progress(
                    "ocr",
                    page_index=idx,
                    completed_pages=idx,
                    filename=pp.original_filename,
                    page_no=pp.page_no,
                )
                continue
            recognized_text = str(res.get("text") or "")
            cls = _append_classified_page(pp, recognized_text)
            if effective_ocr in {"intranet_paddle", "dashscope"}:
                qa = intranet_ocr.analyze_intranet_page_quality(
                    document_id=pp.document_id,
                    filename=pp.original_filename,
                    page_no=pp.page_no,
                    text=recognized_text,
                    items=res.get("items") if effective_ocr == "intranet_paddle" else [],
                    has_red_seal=pp.has_red_seal,
                    page_tier=cls["tier"],
                )
                if qa["avg_score"] is not None:
                    page_scores.append(qa["avg_score"])
                if qa["needs_review"]:
                    review_pages.append(qa)
            _report_progress(
                "ocr",
                page_index=idx,
                completed_pages=idx,
                filename=pp.original_filename,
                page_no=pp.page_no,
            )

    combined_source_text = "\n".join(pt["text"] for pt in page_texts if pt["text"].strip())
    llm_called = 0
    if not combined_source_text.strip():
        return {
            "entity_id": pe.entity_id,
            "title": pe.title,
            "status": "skipped_no_text",
            "ocr_engine": effective_ocr,
            "ocr_native": ocr_native,
            "ocr_cached": ocr_cached,
            "ocr_called": ocr_called,
            "ocr_failed": ocr_failed,
            "review_pages": review_pages,
            "needs_human_review": True,
            "redacted_counts": redacted_counts,
            "llm_called": 0,
            "elapsed_seconds": round(perf_counter() - started, 2),
        }

    # Local intranet itemized-pricing extraction & redaction (carries table context across pages)
    pricing_extraction = protected_pricing.extract_and_redact_pages(page_texts)

    prompt_omitted_pages = 0
    if backend == "deepseek":
        _report_progress("llm", page_index=total_planned_pages, completed_pages=total_planned_pages)
        prompt_payload, redacted_counts = _assemble_prompt_payload(
            pe,
            page_texts,
            redact_sensitive=redact_sensitive,
            redacted_text_by_key=pricing_extraction["redacted_by_key"] if redact_sensitive else None,
            pricing_redacted_count=pricing_extraction["redacted_count"] if redact_sensitive else 0,
        )
        try:
            prompt_omitted_pages = int((json.loads(prompt_payload) or {}).get("omitted_pages_count") or 0)
        except Exception:
            prompt_omitted_pages = 0
        extracted = assistant_provider.json_call(
            library,
            "archive_batch_enrich",
            prompt_payload,
            _ENRICH_INSTRUCTIONS,
            ContractEnrichmentOutput,
            max_tokens=3000,
        )
        llm_called = 1
    else:
        if redact_sensitive:
            redacted_counts["itemized_prices"] = int(pricing_extraction["redacted_count"] or 0)
        extracted = _offline_extract_contract(pe, page_texts)

    _report_progress("saving", page_index=total_planned_pages, completed_pages=total_planned_pages)

    verified = verify_enrichment_against_text(
        extracted,
        combined_source_text,
        valid_doc_pages=valid_doc_pages,
        existing_facts=pe.ledger_facts,
        has_real_ledger=pe.has_real_ledger,
    )
    merged_roles = merge_two_stage_page_roles(
        page_texts,
        verified["verified_key_pages"],
        llm_refined=(llm_called > 0),
    )
    merged_check_facts = {**pe.ledger_facts, **verified["verified_facts"]}
    missing_core_fields: list[str] = []
    if pe.category == "performance_contract":
        if not _norm(merged_check_facts.get("client_name")):
            missing_core_fields.append("缺业主名称")
        amt_val = merged_check_facts.get("contract_amount_wan")
        if amt_val in (None, "") or isinstance(amt_val, bool):
            missing_core_fields.append("缺合同金额")
        if not _norm(merged_check_facts.get("signed_year")):
            missing_core_fields.append("缺签订年份")

    needs_human_review = bool(
        ocr_failed or review_pages or verified["conflicts"] or missing_core_fields or prompt_omitted_pages > 0
    )
    quality_summary = {
        "ocr_engine": effective_ocr,
        "avg_page_score": round(sum(page_scores) / len(page_scores), 4) if page_scores else None,
        "min_page_score": round(min(page_scores), 4) if page_scores else None,
        "flagged_pages_count": len(review_pages),
        "ocr_failed_count": len(ocr_failed),
        "prompt_omitted_pages_count": prompt_omitted_pages,
    }

    # Atomic per-entity persistence
    with library.db._transaction() as conn:
        library._admin(conn, actor_id)
        library._company(conn, write=True)

        # Guard: re-verify not human_verified before writing
        cur_ent = conn.execute(
            "SELECT entity_id, category, group_key, title, verification_status FROM archive_entities WHERE entity_id = %s AND to_rev IS NULL",
            (pe.entity_id,),
        ).fetchone()
        if cur_ent is None or cur_ent["verification_status"] == "human_verified":
            return {
                "entity_id": pe.entity_id,
                "title": pe.title,
                "status": "skipped_human_verified",
                "ocr_native": ocr_native,
                "ocr_cached": ocr_cached,
                "ocr_called": ocr_called,
                "ocr_failed": ocr_failed,
                "llm_called": llm_called,
                "elapsed_seconds": round(perf_counter() - started, 2),
            }

        cat = cur_ent["category"]
        gkey = cur_ent["group_key"]

        # 1. Persist ALL two-stage page roles (core + aux) onto archive_pages; only core roles enter selection.pages
        for (doc_id, pno), role in merged_roles["all_page_roles"].items():
            conn.execute(
                """UPDATE archive_pages
                      SET page_role = %s, updated_at = clock_timestamp()
                    WHERE entity_id = %s AND document_id = %s AND page_no = %s""",
                (role, pe.entity_id, doc_id, pno),
            )
        key_pages_by_doc = merged_roles["core_key_pages_by_doc"]
        first_role_by_doc = merged_roles["first_role_by_doc"]

        # 2. Load member materials & update anchor material with verified facts + selection.pages
        if gkey:
            peers = conn.execute(
                _MATERIALS + """
                WHERE v.category = %s AND v.group_key = %s
                  AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                ORDER BY (v.availability = 'active') DESC, v.title ASC, v.material_id ASC
                """,
                (cat, gkey),
            ).fetchall()
        else:
            mid = pe.entity_id.removeprefix("library-single-")
            peers = conn.execute(
                _MATERIALS + """
                WHERE v.material_id = %s
                  AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                """,
                (mid,),
            ).fetchall()

        if peers:
            anchor = peers[0]
            for p in peers:
                role = str((p.get("structured_facts") or {}).get("page_role") or "")
                if p["status"] == "active" and ("合同" in role or p["format"] == "pdf"):
                    anchor = p
                    break

            conflict_field_zh = {
                "client_name": "业主",
                "contract_amount_wan": "金额(万元)",
                "signed_year": "签订年份",
            }
            review_items: list[str] = []
            if verified["conflicts"]:
                parts = [
                    f"{conflict_field_zh.get(c['field'], c['field'])} 原件={c['original_ocr']}/台账={c['ledger']}"
                    for c in verified["conflicts"]
                ]
                review_items.append("台账差异：" + "、".join(parts))
            if review_pages:
                brief = "、".join(
                    f"第{rp['page_no']}页{rp['reasons'][0]}"
                    for rp in review_pages[:2]
                    if rp.get("reasons")
                )
                suffix = f"等{len(review_pages)}页" if len(review_pages) > 2 else ""
                review_items.append(f"{brief}{suffix}")
            if ocr_failed:
                review_items.append(f"{len(ocr_failed)}页原件读取失败")
            if missing_core_fields:
                review_items.append("、".join(missing_core_fields))
            review_remark = ("【需核对】" + "；".join(review_items)) if review_items else ""

            new_group_title = cur_ent["title"]
            should_upgrade_title = (
                "待补" in new_group_title
                or len(new_group_title) < 12
                or cur_ent["verification_status"] == "scanned_raw"
            )
            if verified["verified_title"] and should_upgrade_title:
                cc = verified["verified_facts"].get("contract_code") or pe.contract_code
                vt = verified["verified_title"]
                new_group_title = _clean_text(f"{cc} {vt}" if cc and str(cc) not in vt else vt, 198)

            for peer in peers:
                is_anchor = peer["material_id"] == anchor["material_id"]
                doc_id = f"mat-{peer['material_id']}"
                doc_kpages = sorted(set(key_pages_by_doc.get(doc_id) or []))
                values = {k: peer[k] for k in MaterialWrite.model_fields if k in peer}
                next_facts = dict(peer.get("structured_facts") or {})
                changed = False

                if gkey and new_group_title != values.get("group_title"):
                    values["group_title"] = new_group_title
                    changed = True

                # Always wipe stale system-generated review remarks across ALL peers first
                raw_prev_rem = next_facts.get("remarks")
                clean_prev_rem = strip_auto_review_remarks(raw_prev_rem)
                if is_anchor:
                    for fk, fv in verified["verified_facts"].items():
                        if next_facts.get(fk) != fv:
                            next_facts[fk] = fv
                            changed = True
                    desired_rem = _clean_text(
                        (clean_prev_rem + " | " + review_remark).strip(" |"), 200
                    ) if review_remark else clean_prev_rem
                    if desired_rem != _norm(raw_prev_rem):
                        if desired_rem:
                            next_facts["remarks"] = desired_rem
                        else:
                            next_facts.pop("remarks", None)
                        changed = True
                elif raw_prev_rem is not None and clean_prev_rem != _norm(raw_prev_rem):
                    if clean_prev_rem:
                        next_facts["remarks"] = clean_prev_rem
                    else:
                        next_facts.pop("remarks", None)
                    changed = True

                if doc_kpages and peer["format"] == "pdf":
                    prev_sel = peer["selection"] or {}
                    next_sel = MaterialSelection(
                        pages=doc_kpages[:100],
                        package_parts=list(prev_sel.get("package_parts") or []),
                        crop_box_normalized=prev_sel.get("crop_box_normalized"),
                        rotate_clockwise=prev_sel.get("rotate_clockwise") or 0,
                    )
                    if next_sel.model_dump(mode="json") != peer["selection"]:
                        values["selection"] = next_sel
                        changed = True
                elif peer["format"] in {"png", "jpeg"} and doc_id in first_role_by_doc:
                    if next_facts.get("page_role") != first_role_by_doc[doc_id]:
                        next_facts["page_role"] = first_role_by_doc[doc_id]
                        changed = True

                provenance = dict(peer.get("source_metadata") or {})
                if provenance.get("verification_status") != "ai_extracted":
                    provenance["verification_status"] = "ai_extracted"
                    changed = True
                if is_anchor:
                    provenance["enrichment_receipt"] = {
                        "schema": ENRICHER_SCHEMA,
                        "backend": backend,
                        "ocr_engine": effective_ocr,
                        "redact_sensitive": bool(redact_sensitive),
                        "redacted_counts": redacted_counts,
                        "protected_pricing_items": len(pricing_extraction["items"]),
                        "enriched_at": datetime.now(timezone.utc).isoformat(),
                        "ocr_native": ocr_native,
                        "ocr_cached": ocr_cached,
                        "ocr_called": ocr_called,
                        "ocr_failed_count": len(ocr_failed),
                        "needs_human_review": needs_human_review,
                        "quality_summary": quality_summary,
                        "review_pages": [
                            {
                                "document_id": rp["document_id"],
                                "filename": rp["filename"],
                                "page_no": rp["page_no"],
                                "avg_score": rp["avg_score"],
                                "min_score": rp["min_score"],
                                "reasons": rp["reasons"][:4],
                            }
                            for rp in review_pages[:15]
                        ],
                        "verified_fields": sorted(verified["verified_facts"].keys()),
                        "pages_classified": len(merged_roles["all_page_roles"]),
                        "page_role_summary": merged_roles["role_summary"],
                        "rejected_fields": verified["rejected_fields"],
                        "conflicts": verified["conflicts"],
                        "missing_core_fields": missing_core_fields,
                        "evidence_notes": verified["evidence_notes"],
                    }
                    changed = True

                if not changed:
                    continue
                values["structured_facts"] = next_facts
                model = MaterialWrite.model_validate(values)
                new_ver = peer["version"] + 1
                library._insert_material(
                    conn, actor_id, peer["material_id"], new_ver, peer["artifact_id"],
                    model, peer["filename"], peer["format"], provenance,
                )

        # 3. Sync entity + child records at new revision, then persist verified AI sub-items last so they win
        rev = bump_catalog_revision(conn)
        sync_entity_from_materials(
            conn,
            category=cat,
            group_key=gkey,
            material_id=None if gkey else pe.entity_id.removeprefix("library-single-"),
            actor_id=actor_id,
            store=library.store,
            reason="archive_batch_enriched",
            enqueue_outbox=True,
        )
        if cat == "performance_contract" and (llm_called > 0 or verified["verified_sub_items"]):
            upsert_contract_sub_items(conn, pe.entity_id, verified["verified_sub_items"], revision=rev)
        if cat == "performance_contract":
            protected_pricing.upsert_protected_pricing(
                conn,
                pe.entity_id,
                items=pricing_extraction["items"],
                source_pages=pricing_extraction["source_pages"],
                store_root=library.store.root,
            )
        if cat == "performance_contract" and verified.get("verified_personnel_roles"):
            upsert_contract_personnel_roles(
                conn,
                pe.entity_id,
                verified["verified_personnel_roles"],
                replace_source="document_attested",
                preserve_manual=True,
            )
        for img_sha_val, doc_id_val, pno_val in bound_image_shas:
            conn.execute(
                """UPDATE archive_pages
                      SET image_sha256 = %s, updated_at = clock_timestamp()
                    WHERE entity_id = %s AND document_id = %s AND page_no = %s""",
                (img_sha_val, pe.entity_id, doc_id_val, pno_val),
            )
        library.db._audit(conn, "company.archive.entity_enriched", actor_id=actor_id)

    return {
        "entity_id": pe.entity_id,
        "contract_code": verified["verified_facts"].get("contract_code") or pe.contract_code,
        "title": verified["verified_title"] or pe.title,
        "status": "enriched",
        "ocr_engine": effective_ocr,
        "ocr_native": ocr_native,
        "ocr_cached": ocr_cached,
        "ocr_called": ocr_called,
        "ocr_failed": ocr_failed,
        "llm_called": llm_called,
        "needs_human_review": needs_human_review,
        "quality_summary": quality_summary,
        "review_pages": [
            {
                "document_id": rp["document_id"],
                "filename": rp["filename"],
                "page_no": rp["page_no"],
                "avg_score": rp["avg_score"],
                "min_score": rp["min_score"],
                "reasons": rp["reasons"][:3],
            }
            for rp in review_pages[:10]
        ],
        "redacted_counts": redacted_counts,
        "protected_pricing_items": len(pricing_extraction["items"]),
        "verified_fields": sorted(verified["verified_facts"].keys()),
        "pages_classified": len(merged_roles["all_page_roles"]),
        "key_pages_tagged": sum(len(v) for v in merged_roles["core_key_pages_by_doc"].values()),
        "page_role_summary": merged_roles["role_summary"],
        "sub_items_extracted": len(verified["verified_sub_items"]),
        "rejected_fields": verified["rejected_fields"],
        "conflicts": verified["conflicts"],
        "missing_core_fields": missing_core_fields,
        "elapsed_seconds": round(perf_counter() - started, 2),
    }


# ---------------------------------------------------------------------------
# Resumable Background Batch Job Manager (for Web UI & CLI)
# ---------------------------------------------------------------------------

_JOBS_LOCK = threading.Lock()
_ACTIVE_JOBS: dict[str, dict] = {}
_STOP_FLAGS: dict[str, threading.Event] = {}


def _persist_job_snapshot(library: Library, job: dict) -> None:
    try:
        jdir = library.store.resolve("enrichment-jobs")
        jdir.mkdir(parents=True, exist_ok=True)
        atomic_json(jdir / f"{job['job_id']}.json", job)
    except Exception:
        pass


def get_enrichment_job(library: Library, job_id: str) -> dict | None:
    with _JOBS_LOCK:
        mem = _ACTIVE_JOBS.get(job_id)
        if mem is not None:
            return json.loads(json.dumps(mem))
    path = library.store.resolve(f"enrichment-jobs/{job_id}.json")
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def list_recent_enrichment_jobs(library: Library, limit: int = 10) -> list[dict]:
    jdir = library.store.resolve("enrichment-jobs")
    jobs: dict[str, dict] = {}
    if jdir.is_dir():
        for p in sorted(jdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit * 2]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                jobs[data["job_id"]] = data
            except Exception:
                continue
    with _JOBS_LOCK:
        for jid, data in _ACTIVE_JOBS.items():
            jobs[jid] = json.loads(json.dumps(data))
    ordered = sorted(jobs.values(), key=lambda j: j.get("created_at") or "", reverse=True)[:limit]
    return ordered


def request_stop_enrichment_job(job_id: str) -> bool:
    with _JOBS_LOCK:
        ev = _STOP_FLAGS.get(job_id)
        if ev is not None:
            ev.set()
            return True
    return False


def run_batch_enrichment(
    library: Library,
    actor_id: str,
    *,
    entity_ids: list[str] | None = None,
    category: str = "performance_contract",
    hot_since_year: int = 2023,
    only_unverified: bool = True,
    include_ai_extracted: bool = False,
    limit: int = 10,
    full_ocr_limit: int = HOT_FULL_OCR_PAGE_LIMIT,
    ocr_engine: str = "auto",
    redact_sensitive: bool = True,
    job_id: str | None = None,
    stop_event: threading.Event | None = None,
) -> dict:
    """Execute batch OCR + AI card enrichment synchronously (used by CLI and background worker thread)."""
    library.require_admin(actor_id)
    backend = assistant_provider.backend()
    effective_ocr = resolve_ocr_engine(ocr_engine, backend=backend)
    jid = job_id or uuid4().hex[:16]
    started = perf_counter()

    intranet_health = intranet_ocr.check_intranet_ocr_health() if effective_ocr == "intranet_paddle" else None
    intranet_engine_tag = (intranet_health.get("engine") or None) if intranet_health and intranet_health.get("ok") else None

    with library.db._transaction() as conn:
        rows = _select_target_entity_rows(
            conn,
            entity_ids=entity_ids,
            category=category,
            hot_since_year=hot_since_year,
            only_unverified=only_unverified,
            include_ai_extracted=include_ai_extracted,
            limit=limit,
        )
        planned = [
            _plan_entity(
                library,
                conn,
                r,
                ocr_engine=effective_ocr,
                full_ocr_limit=full_ocr_limit,
                intranet_server_engine=intranet_engine_tag,
            )
            for r in rows
        ]

    total_pages_planned = sum(len(pe.pages) for pe in planned)
    job: dict = {
        "job_id": jid,
        "schema_version": ENRICHER_SCHEMA,
        "backend": backend,
        "ocr_engine": effective_ocr,
        "redact_sensitive": bool(redact_sensitive),
        "status": "running",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "total_entities": len(planned),
        "processed_entities": 0,
        "enriched_entities": 0,
        "failed_entities": 0,
        "conflicts_entities": 0,
        "review_entities": 0,
        "redacted_total": 0,
        "redacted_pricing_total": 0,
        "protected_pricing_items_total": 0,
        "total_pages_planned": total_pages_planned,
        "processed_pages": 0,
        "ocr_native_pages": 0,
        "ocr_cached_pages": 0,
        "ocr_called_pages": 0,
        "llm_called": 0,
        "estimated_spent_cny": 0.0,
        "current_title": "",
        "current_stage": "",
        "current_page_index": 0,
        "current_page_total": 0,
        "current_page_filename": "",
        "current_page_no": 0,
        "stop_reason": None,
        "results": [],
    }
    with _JOBS_LOCK:
        _ACTIVE_JOBS[jid] = job
    _persist_job_snapshot(library, job)

    # Scheme A strict guard: if intranet_paddle is selected and pending pages exist, fail fast if LAN OCR is offline (never fallback to cloud!)
    if effective_ocr == "intranet_paddle" and any(pe.pending_ocr_count > 0 for pe in planned):
        health = intranet_health or intranet_ocr.check_intranet_ocr_health()
        if not health["ok"]:
            with _JOBS_LOCK:
                job["status"] = "stopped"
                job["stop_reason"] = f"intranet_ocr_unreachable: {health.get('error') or health.get('url')}"
                job["finished_at"] = datetime.now(timezone.utc).isoformat()
                job["elapsed_seconds"] = round(perf_counter() - started, 2)
                snap = json.loads(json.dumps(job))
            _persist_job_snapshot(library, snap)
            return snap

    if effective_ocr == "dashscope" and any(pe.pending_ocr_count > 0 for pe in planned):
        ds_st = dashscope_ocr.dashscope_ocr_status()
        if not ds_st["ok"]:
            with _JOBS_LOCK:
                job["status"] = "stopped"
                job["stop_reason"] = f"dashscope_ocr_key_missing: {ds_st.get('error')}"
                job["finished_at"] = datetime.now(timezone.utc).isoformat()
                job["elapsed_seconds"] = round(perf_counter() - started, 2)
                snap = json.loads(json.dumps(job))
            _persist_job_snapshot(library, snap)
            return snap

    base_native = 0
    base_cached = 0
    base_called = 0
    base_pages = 0

    for pe in planned:
        if stop_event is not None and stop_event.is_set():
            with _JOBS_LOCK:
                job["status"] = "paused"
                job["stop_reason"] = "user_requested_stop"
            break
        with _JOBS_LOCK:
            job["current_title"] = pe.title
            job["current_stage"] = "ocr"
            job["current_page_index"] = 0
            job["current_page_total"] = len(pe.pages)
            job["current_page_filename"] = ""
            job["current_page_no"] = 0
            snap = json.loads(json.dumps(job))
        _persist_job_snapshot(library, snap)

        def _on_entity_progress(ev: dict, _bn=base_native, _bc=base_cached, _bk=base_called, _bp=base_pages) -> None:
            with _JOBS_LOCK:
                job["current_stage"] = str(ev.get("stage") or "")
                job["current_page_index"] = int(ev.get("page_index") or 0)
                job["current_page_total"] = int(ev.get("page_total") or 0)
                job["current_page_filename"] = str(ev.get("page_filename") or "")
                job["current_page_no"] = int(ev.get("page_no") or 0)
                job["processed_pages"] = _bp + int(ev.get("completed_pages") or 0)
                job["ocr_native_pages"] = _bn + int(ev.get("ocr_native") or 0)
                job["ocr_cached_pages"] = _bc + int(ev.get("ocr_cached") or 0)
                job["ocr_called_pages"] = _bk + int(ev.get("ocr_called") or 0)

        try:
            res = enrich_single_entity(
                library,
                actor_id,
                pe,
                backend=backend,
                ocr_engine=effective_ocr,
                redact_sensitive=redact_sensitive,
                intranet_server_engine=intranet_engine_tag,
                progress_cb=_on_entity_progress,
            )
            base_native += int(res.get("ocr_native") or 0)
            base_cached += int(res.get("ocr_cached") or 0)
            base_called += int(res.get("ocr_called") or 0)
            base_pages += len(pe.pages)
            with _JOBS_LOCK:
                job["processed_entities"] += 1
                if res["status"] == "enriched":
                    job["enriched_entities"] += 1
                if res.get("conflicts"):
                    job["conflicts_entities"] += 1
                if res.get("needs_human_review"):
                    job["review_entities"] += 1
                rc = res.get("redacted_counts") or {}
                job["redacted_total"] += sum(int(v or 0) for v in rc.values())
                job["redacted_pricing_total"] += int(rc.get("itemized_prices") or 0)
                job["protected_pricing_items_total"] += int(res.get("protected_pricing_items") or 0)
                job["processed_pages"] = base_pages
                job["ocr_native_pages"] = base_native
                job["ocr_cached_pages"] = base_cached
                job["ocr_called_pages"] = base_called
                job["llm_called"] += int(res.get("llm_called") or 0)
                if effective_ocr == "deepseek":
                    ocr_cost = job["ocr_called_pages"] * OCR_CNY_PER_PAGE
                elif effective_ocr == "dashscope":
                    ocr_cost = job["ocr_called_pages"] * dashscope_ocr.DASHSCOPE_OCR_CNY_PER_PAGE
                else:
                    ocr_cost = 0.0
                llm_cost = job["llm_called"] * LLM_CNY_PER_CONTRACT_PEAK * 1.5 if backend == "deepseek" else 0.0
                job["estimated_spent_cny"] = round(ocr_cost + llm_cost, 4)
                job["results"].append(res)
                snap = json.loads(json.dumps(job))
        except ArchiveAssistantError as exc:
            base_pages += len(pe.pages)
            with _JOBS_LOCK:
                job["processed_entities"] += 1
                job["failed_entities"] += 1
                job["processed_pages"] = base_pages
                job["results"].append({
                    "entity_id": pe.entity_id,
                    "title": pe.title,
                    "status": "failed",
                    "error_code": exc.code,
                    "error_message": exc.message,
                })
                if exc.code in {"assistant_budget_exceeded", "assistant_credential_missing", "assistant_backend_changed"}:
                    job["status"] = "stopped"
                    job["stop_reason"] = exc.code
                    snap = json.loads(json.dumps(job))
                    _persist_job_snapshot(library, snap)
                    break
                snap = json.loads(json.dumps(job))
        except Exception as exc:
            _LOGGER.warning("Batch enrich failed for %s: %s", pe.entity_id, type(exc).__name__)
            base_pages += len(pe.pages)
            with _JOBS_LOCK:
                job["processed_entities"] += 1
                job["failed_entities"] += 1
                job["processed_pages"] = base_pages
                job["results"].append({
                    "entity_id": pe.entity_id,
                    "title": pe.title,
                    "status": "failed",
                    "error_code": type(exc).__name__,
                    "error_message": str(exc)[:240],
                })
                snap = json.loads(json.dumps(job))
        _persist_job_snapshot(library, snap)

    with _JOBS_LOCK:
        if job["status"] == "running":
            job["status"] = "completed"
        job["current_title"] = ""
        job["current_stage"] = ""
        job["current_page_index"] = 0
        job["current_page_total"] = 0
        job["current_page_filename"] = ""
        job["current_page_no"] = 0
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["elapsed_seconds"] = round(perf_counter() - started, 2)
        final_snap = json.loads(json.dumps(job))
    _persist_job_snapshot(library, final_snap)
    return final_snap


def start_batch_enrichment_background(
    library: Library,
    actor_id: str,
    *,
    entity_ids: list[str] | None = None,
    category: str = "performance_contract",
    hot_since_year: int = 2023,
    only_unverified: bool = True,
    include_ai_extracted: bool = False,
    limit: int = 10,
    full_ocr_limit: int = HOT_FULL_OCR_PAGE_LIMIT,
    ocr_engine: str = "auto",
    redact_sensitive: bool = True,
) -> dict:
    """Launch a controlled background enrichment thread and return its job_id immediately."""
    library.require_admin(actor_id)
    backend = assistant_provider.backend()
    effective_ocr = resolve_ocr_engine(ocr_engine, backend=backend)
    jid = uuid4().hex[:16]
    stop_ev = threading.Event()
    initial = {
        "job_id": jid,
        "schema_version": ENRICHER_SCHEMA,
        "backend": backend,
        "ocr_engine": effective_ocr,
        "redact_sensitive": bool(redact_sensitive),
        "status": "running",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "total_entities": 0,
        "processed_entities": 0,
        "enriched_entities": 0,
        "failed_entities": 0,
        "conflicts_entities": 0,
        "review_entities": 0,
        "redacted_total": 0,
        "total_pages_planned": 0,
        "processed_pages": 0,
        "ocr_native_pages": 0,
        "ocr_cached_pages": 0,
        "ocr_called_pages": 0,
        "llm_called": 0,
        "estimated_spent_cny": 0.0,
        "current_title": "正在规划待识别页…",
        "current_stage": "planning",
        "current_page_index": 0,
        "current_page_total": 0,
        "current_page_filename": "",
        "current_page_no": 0,
        "stop_reason": None,
        "results": [],
    }
    with _JOBS_LOCK:
        _ACTIVE_JOBS[jid] = initial
        _STOP_FLAGS[jid] = stop_ev
    _persist_job_snapshot(library, initial)

    def _runner():
        try:
            run_batch_enrichment(
                library,
                actor_id,
                entity_ids=entity_ids,
                category=category,
                hot_since_year=hot_since_year,
                only_unverified=only_unverified,
                include_ai_extracted=include_ai_extracted,
                limit=limit,
                full_ocr_limit=full_ocr_limit,
                ocr_engine=effective_ocr,
                redact_sensitive=redact_sensitive,
                job_id=jid,
                stop_event=stop_ev,
            )
        except Exception as exc:
            _LOGGER.warning("Background batch enrichment %s aborted: %s", jid, type(exc).__name__)
            with _JOBS_LOCK:
                cur = _ACTIVE_JOBS.get(jid, initial)
                cur["status"] = "failed"
                cur["stop_reason"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                cur["current_title"] = ""
                cur["finished_at"] = datetime.now(timezone.utc).isoformat()
                _ACTIVE_JOBS[jid] = cur
                snap = json.loads(json.dumps(cur))
            _persist_job_snapshot(library, snap)
        finally:
            with _JOBS_LOCK:
                _STOP_FLAGS.pop(jid, None)

    t = threading.Thread(target=_runner, name=f"archive-enrich-{jid}", daemon=True)
    t.start()
    return json.loads(json.dumps(initial))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actor-id", required=True, help="Superadmin user_id.")
    parser.add_argument("--category", default="performance_contract")
    parser.add_argument("--hot-since", type=int, default=2023)
    parser.add_argument("--limit", type=int, default=10, help="Max contracts to enrich in this run (default 10 for pilot).")
    parser.add_argument("--entity-id", action="append", default=[], help="Explicit entity_id(s) to target.")
    parser.add_argument("--ocr-engine", choices=["auto", "intranet_paddle", "deepseek", "offline"], default="auto")
    parser.add_argument("--no-redact", action="store_true", help="Disable sensitive-field redaction before cloud LLM.")
    parser.add_argument("--include-ai-extracted", action="store_true", help="Re-run even on already ai_extracted entities.")
    parser.add_argument("--apply", action="store_true", help="Run enrichment (default is zero-cost estimate only).")
    args = parser.parse_args(argv)

    dsn = os.environ.get("COMPANY_BID_M2_DSN")
    root = os.environ.get("COMPANY_BID_M2_ROOT")
    if not dsn or not root:
        parser.error("Set COMPANY_BID_M2_DSN and COMPANY_BID_M2_ROOT.")
    library = Library(Database(dsn), Path(root))

    if args.apply:
        res = run_batch_enrichment(
            library,
            args.actor_id,
            entity_ids=args.entity_id or None,
            category=args.category,
            hot_since_year=args.hot_since,
            include_ai_extracted=args.include_ai_extracted,
            limit=args.limit,
            ocr_engine=args.ocr_engine,
            redact_sensitive=(not args.no_redact),
        )
    else:
        res = estimate_batch_enrichment(
            library,
            args.actor_id,
            entity_ids=args.entity_id or None,
            category=args.category,
            hot_since_year=args.hot_since,
            include_ai_extracted=args.include_ai_extracted,
            limit=args.limit,
            ocr_engine=args.ocr_engine,
            redact_sensitive=(not args.no_redact),
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
