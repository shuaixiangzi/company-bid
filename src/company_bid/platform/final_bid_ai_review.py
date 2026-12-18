"""On-demand single-call DeepSeek AI semantic deep review for uploaded final bids (DOCX & PDF).

Complements (and never replaces) the 8 deterministic zero-cost redline checks in
`final_bid_audit.py`. Triggered explicitly by the bid writer on a specific uploaded
audit version, with:
- 4 focused semantic review dimensions:
  1. `cross_project_contamination` — 跨项目串标 / 张冠李戴排查
  2. `commercial_contradictions`   — 商务实质性条款前后矛盾复核
  3. `technical_scoring_coverage`  — 技术评分细则覆盖漏项排查
  4. `risky_overcommitments`       — 隐性多余 / 高风险承诺提醒
- Strict pure-scan guard (blocks unreadable scanned PDFs before spending money).
- Bounded smart context packaging (chapter outline + full commercial/form clauses +
  multi-chapter technical sampling + targeted tender commercial/scoring excerpts).
- Single official DeepSeek direct request (`max_attempts=1`, zero automatic retries),
  durable spend ledger + exact RMB peak/off-peak/cache billing, private wire captures,
  and strict Pydantic JSON schema validation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from io import BytesIO
import json
import logging
import re
from typing import Any, Callable, Literal
from urllib.error import HTTPError
from uuid import uuid4

from docx import Document
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pypdf import PdfReader

from .. import provider
from ..deepseek_pricing import DEEPSEEK_PRICING_SOURCE, deepseek_cost_cny
from ..storage import json_bytes
from .archive_assistant_provider import ArchiveAssistantError, admit, backend, credential, finish, model_cost
from .db import Database, NotFound
from .final_bid_audit import (
    DocumentView,
    FinalBidValidationError,
    _docx_plain_text,
    _extract_document_view,
    _extract_pdf_document_view,
    _load_company_context,
    _load_docx_with_rescue,
    _load_pdf_with_validation,
    _norm,
    _serialize_audit_row,
    _store_immutable_bytes,
)
from .quotas import standalone_slot

logger = logging.getLogger(__name__)

AI_REVIEW_SCHEMA_VERSION = "final_bid_ai_review.v1"

REDACTED_BID_AMOUNT = "[已脱敏-报价金额]"
REDACTED_BID_UPPER = "[已脱敏-大写金额]"
REDACTED_BID_DISCOUNT = "[已脱敏-报价折扣]"

AiReviewDimension = Literal[
    "cross_project_contamination",
    "commercial_contradictions",
    "technical_scoring_coverage",
    "risky_overcommitments",
    "performance_and_proof_suitability",
]
AiFindingSeverity = Literal["high", "medium", "low"]
AiDimensionStatus = Literal["pass", "warning", "high_risk"]

AI_DIMENSION_META: tuple[dict[str, str], ...] = (
    {
        "dimension": "cross_project_contamination",
        "label": "跨项目串标 / 张冠李戴排查",
        "short_label": "跨项目串标",
        "desc": "排查复制旧标书遗留的旧项目名、旧业主、旧地名、错误介质或无关单位名称",
    },
    {
        "dimension": "commercial_contradictions",
        "label": "商务实质性条款前后矛盾复核",
        "short_label": "商务条款矛盾",
        "desc": "核对投标函、偏差表、承诺书与正文中的服务期、质保期、交付成果、不分包及付款条款是否前后一致且响应招标",
    },
    {
        "dimension": "technical_scoring_coverage",
        "label": "技术评分细则覆盖漏项排查",
        "short_label": "技术评分漏项",
        "desc": "对照招标技术要求与评分细则（重难点、HSE、应急预案、培训、外部协调等），排查是否遗漏得分项或空洞套话",
    },
    {
        "dimension": "risky_overcommitments",
        "label": "隐性多余 / 高风险承诺提醒",
        "short_label": "高风险承诺",
        "desc": "识别招标未要求却因模板沿用带入的终身免费、超短到场时限、无限连带责任等高风险承诺",
    },
)
AI_PERFORMANCE_DIMENSION_META: dict[str, str] = {
    "dimension": "performance_and_proof_suitability",
    "label": "业绩相关性与扫描证明疑点复核",
    "short_label": "业绩与证明复核",
    "desc": "对照招标业绩/资格要求，结合内网 OCR 识出的合同、中标通知书、验收与发票摘要，复核业绩专业领域相关性及支撑件疑点（仅供人工决策，不替代正式资格判定）",
}
AI_ALL_DIMENSION_META: tuple[dict[str, str], ...] = (*AI_DIMENSION_META, AI_PERFORMANCE_DIMENSION_META)
AI_DIMENSION_LABEL_MAP = {item["dimension"]: item["label"] for item in AI_ALL_DIMENSION_META}


class FinalBidAiReviewError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class AiSemanticFinding(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dimension: AiReviewDimension
    severity: AiFindingSeverity
    title: str = Field(min_length=1, max_length=140)
    location: str = Field(min_length=1, max_length=180)
    evidence_quote: str = Field(default="", max_length=360)
    tender_reference: str = Field(default="", max_length=280)
    analysis: str = Field(min_length=1, max_length=600)
    suggestion: str = Field(min_length=1, max_length=480)


class AiDimensionSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dimension: AiReviewDimension
    status: AiDimensionStatus
    summary: str = Field(min_length=1, max_length=360)


class AiSemanticReviewModelOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    overall_assessment: str = Field(min_length=1, max_length=700)
    risk_level: Literal["low", "medium", "high"]
    dimension_summaries: list[AiDimensionSummary] = Field(default_factory=list, max_length=8)
    findings: list[AiSemanticFinding] = Field(default_factory=list, max_length=30)
    coverage_note: str = Field(default="", max_length=450)


# ---------------------------------------------------------------------------
# Tender & Final Bid Smart Bounded Digest Builders
# ---------------------------------------------------------------------------

_TENDER_COMMERCIAL_RE = re.compile(
    r"投标人须知|前附表|服务期|工期|交货期|质保期|维护期|交付|成果|有效期|付款|结算|分包|转包|联合体|最高限价|控制价|否决|废标|实质性|偏差"
)
_TENDER_TECHNICAL_RE = re.compile(
    r"评标办法|评分标准|评分细则|评分表|技术评分|技术部分|技术要求|技术规范|服务内容|工作内容|重难点|HSE|QHSE|安全|环保|应急|培训|售后|协调|质量保证|人员配置"
)
_PRIORITY_CHAPTER_RE = re.compile(
    r"封面|前置|投标函|响应函|偏差|承诺|商务|资格|授权|项目概况|响应人|声明|服务期|质保"
)
_IMPORTANT_TABLE_RE = re.compile(
    r"偏差|投标函|响应函|汇总|评分|索引|人员|业绩|工期|服务期|质保|承诺"
)

# ---------------------------------------------------------------------------
# Mandatory Bid Pricing Redaction (Zero-Leak Defense Before External LLM Call)
# ---------------------------------------------------------------------------

_PRICING_CHAPTER_RE = re.compile(
    r"报价|价格文件|开标一览|分项报价|费用明细|预算明细|投标函价格表|响应函价格表"
)
_PRICING_TABLE_RE = re.compile(
    r"报价|价格表|价格文件|开标一览|单价|合价|总价|含税|不含税|价税合计|税额|金额|费用明细|预算明细|下浮|折扣|费率"
)
_PRICING_COL_HEADER_RE = re.compile(
    r"单价|合价|总价|报价|金额|税额|税率|含税|不含税|费用|小计|合计|总计|下浮|折扣|费率|人民币|大写|小写|(?:（|\()(?:万?元|RMB|¥|￥)"
)
_PRICING_ROW_LABEL_RE = re.compile(
    r"投标总?价|响应总?价|总报价|报价|总价|单价|合价|合计|总计|小计|含税|不含税|税额|税率|价税合计|大写|小写|下浮|折扣|优惠|让利|金额|费用"
)
_BID_CN_UPPER_RE = re.compile(
    r"[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:圆|元)(?:[零〇壹贰叁肆伍陆柒捌玖]+角)?(?:[零〇壹贰叁肆伍陆柒捌玖]+分)?(?:整|正)?"
)
_BID_CN_UPPER_CELL_RE = re.compile(r"[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}")
_BID_CN_UPPER_PERCENT_RE = re.compile(
    r"百分之[零〇一二三四五六七八九十百壹贰叁肆伍陆柒捌玖拾佰点\.]{1,20}"
)
_BID_LABELED_CN_UPPER_RATE_RE = re.compile(
    r"((?:下浮率|折扣率|优惠率|费率)[ \t\u3000]*(?:[）)]|[（(][^）)\n]{0,8}[）)])?[ \t\u3000]*[：:=为]?[ \t\u3000]*)"
    r"([零〇一二三四五六七八九十百壹贰叁肆伍陆柒捌玖拾佰点\.]{2,20})"
)
_BID_CURRENCY_PREFIX_RE = re.compile(
    r"(?:[￥¥]|(?:RMB|CNY|人民币)[ \t\u3000]*(?:小写|大写|含税|不含税)?[ \t\u3000]*[（(]?[ \t\u3000]*[￥¥]?[ \t\u3000]*)(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[ \t\u3000]*[万亿]?[ \t\u3000]*[元圆](?:整|正)?)?",
    re.IGNORECASE,
)
_BID_YUAN_SUFFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[ \t\u3000]*(?:万|亿)?[ \t\u3000]*(?:元|圆)(?:整|正)?"
)
_BID_DISCOUNT_RE = re.compile(
    r"((?:(?:报价|投标|响应|价格)?(?:下浮|让利|优惠|折扣|浮动)(?:率|比例|幅度)?|小写)[ \t\u3000]*(?:[）)]|[（(][^）)\n]{0,12}[）)])?[ \t\u3000]*[：:=为]?[ \t\u3000]*)(?:\d+(?:\.\d+)?)[ \t\u3000]*%"
)
_BID_ZHE_RE = re.compile(
    r"((?:报价|投标|价格|费率|折扣|优惠|下浮)[^，。；\n]{0,10}?)(\d+(?:\.\d+)?[ \t\u3000]*折)(?![旧扣])"
)
_BID_LABELED_BARE_AMOUNT_RE = re.compile(
    r"((?:投标总?价|响应总?价|总报价|报价总计|含税(?:总?价|金额|单价|合价|报价)|不含税(?:总?价|金额|单价|合价|报价)|增值税(?:税?额)?|税额|价税合计|综合单价|分项单价|单价|合价|总价|小计|合计|总计|报价金额|暂列金额|暂估价|安全文明施工费|报价小写|小写)[ \t\u3000]*(?:[）)]|[（(][^）)\n]{0,20}[）)])?[ \t\u3000]*[：:=为]?[ \t\u3000]*)(?:[￥¥][ \t\u3000]*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
)
_BID_LABELED_BARE_UPPER_RE = re.compile(
    r"((?:大写|人民币大写|报价大写|投标总价大写)[ \t\u3000]*(?:[）)])?[ \t\u3000]*[：:=为]?[ \t\u3000]*)[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:[元圆角分整正]*)?"
)
_PRICING_SEC_COMMA_NUM_RE = re.compile(r"(?<![A-Za-z0-9\-])\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_PRICING_SEC_DEC_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9\-\.])(?<!\d{4}\.)\d+\.\d{2,4}(?!\d)(?!\.\d{1,2})(?!\s*(?:日|天|月|年|小时|分钟|个|份|套|项|米|km|公里|mm|cm|m|%|℃|MPa|kV|V|A|Hz))"
)
_NON_PRICE_COL_HEADER_RE = re.compile(
    r"序号|编号|名称|内容|品牌|型号|规格|单位|数量|服务期限|交货期|工期|质保期|备注"
)
_SEQ_COL_HEADER_RE = re.compile(r"序号")
_BID_LABELED_VALUE_CELL_RE = re.compile(
    r"^(?:投标总?价|响应总?价|总报价|报价总计|报价金额|报价|含税(?:总?价|金额|单价|合价|报价)?|"
    r"不含税(?:总?价|金额|单价|合价|报价)?|增值税(?:税?额)?|税额|价税合计|综合单价|分项单价|"
    r"单价|合价|总价|小计|合计|总计|暂列金额|暂估价|安全文明施工费|小写|大写|人民币)"
    r"[ \t\u3000]*(?:[）)]|[（(][^）)\n]{0,12}[）)])?[ \t\u3000]*[：:=为]?[ \t\u3000]*"
    r"(?:人民币[ \t\u3000]*)?(?:[￥¥][ \t\u3000]*)?"
    r"(?:[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整正点\.]{2,}|"
    r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[ \t\u3000]*(?:万|亿)?[ \t\u3000]*(?:元|圆)?(?:整|正)?[ \t\u3000]*%?)"
    r"[ \t\u3000]*$"
)

# Explicit non-pricing commercial/entity figures that should NOT be falsely redacted
# outside pricing sections/tables (e.g., 注册资本、保证金、违约金、保额、财务指标、业绩门槛).
_NON_PRICING_KEYWORD_PAT = (
    r"(?:注册资本金?|注册资金|实收资本|实缴资本|"
    r"最高(?:投标)?限价|最高控制价|招标控制价|采购预算|预算金额|"
    r"投标保证金|履约保证金|履约保函|履约担保|质量保证金|质保金|农民工工资保证金|"
    r"(?:每日|每天|每次|每起|累计|最高)?(?:违约金|罚款|罚金|扣罚|赔偿金|赔付(?:上限|限额)|赔偿限额|责任限额)|"
    r"(?:人身意外(?:伤害)?险|工伤保险|雇主责任险|第三者责任险|团体意外险)?(?:保险金额|保额)|"
    r"(?:年度?|年均)?(?:营业收入|年营业额|净利润|净资产|资产总额|总资产|银行授信|授信额度)|"
    r"(?:单项|单份|单个)合同(?:金额|额)?(?=(?:不低于|不少于|大于等于|≥|>=)))"
)
_NON_PRICING_AMOUNT_PAT = (
    r"(?:(?:人民币|RMB|CNY)[ \t\u3000]*)?(?:[￥¥][ \t\u3000]*)?"
    r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"[ \t\u3000]*(?:万|亿)?[ \t\u3000]*(?:元|圆)(?:整|正)?(?:[ \t\u3000]*人民币)?"
    r"(?:[ \t\u3000]*[（(][ \t\u3000]*(?:大写[ \t\u3000]*[:：]?[ \t\u3000]*)?[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:[元圆角分整正]*)[ \t\u3000]*[）)])?"
)
_SAFE_NON_PRICING_CLAUSE_RE = re.compile(
    rf"{_NON_PRICING_KEYWORD_PAT}[^，,。；;\n]{{0,18}}?{_NON_PRICING_AMOUNT_PAT}",
    re.IGNORECASE,
)
_NON_PRICING_LABEL_CELL_RE = re.compile(rf"^\s*{_NON_PRICING_KEYWORD_PAT}[^0-9\n]{{0,8}}\s*$", re.IGNORECASE)
_PURE_AMOUNT_CELL_RE = re.compile(rf"^\s*{_NON_PRICING_AMOUNT_PAT}\s*$", re.IGNORECASE)
_SAFE_NON_PRICING_FORBID_RE = re.compile(
    r"投标总?价|投标报价|响应总?价|总报价|分项报价|综合单价|报价金额|开标一览表|下浮率|折扣率|报价|总价|单价|合价"
)
_PUBLIC_PRICE_CEILING_RE = re.compile(r"最高(?:投标)?限价|最高控制价|招标控制价|采购预算|预算金额")
_PUBLIC_PRICE_BID_CONTEXT_FORBID_RE = re.compile(r"投标总?价|投标报价|我方报价")
_SENTENCE_BOUNDARY_CHARS = "。！？!?；;\n\r"


def _same_sentence_context(text: str, start: int, end: int) -> str:
    left = -1
    for ch in _SENTENCE_BOUNDARY_CHARS:
        pos = text.rfind(ch, 0, start)
        if pos > left:
            left = pos
    right = len(text)
    for ch in _SENTENCE_BOUNDARY_CHARS:
        pos = text.find(ch, end)
        if pos != -1 and pos < right:
            right = pos
    return text[left + 1 : right]


def _safe_non_pricing_match_allowed(text: str, match: re.Match[str]) -> bool:
    span = match.group(0)
    if _SAFE_NON_PRICING_FORBID_RE.search(span):
        return False
    if _PUBLIC_PRICE_CEILING_RE.search(span):
        start, end = match.span()
        sentence = _same_sentence_context(text, start, end)
        if _PUBLIC_PRICE_BID_CONTEXT_FORBID_RE.search(sentence):
            return False
    return True


def _strip_safe_non_pricing_clauses(text: str) -> str:
    """Replace whitelisted non-pricing commercial/entity figures with neutral text for leak checks."""
    def _repl(match: re.Match[str]) -> str:
        span = match.group(0)
        if not _safe_non_pricing_match_allowed(text, match):
            return span
        return "[非报价合规条款]"

    return _SAFE_NON_PRICING_CLAUSE_RE.sub(_repl, text)


def redact_bid_pricing_text(text: str, *, in_pricing_section: bool = False) -> tuple[str, int]:
    """Deterministically mask all bid pricing amounts, uppercase RMB, and discount rates.

    Outside pricing sections/tables (`in_pricing_section=False`), preserves unambiguous
    non-pricing commercial/entity figures (注册资本、保证金、违约金、保额、财务指标、业绩门槛)
    so semantic review can still inspect commercial compliance accurately.
    """
    if not text:
        return text, 0
    out = _norm(text)
    count = 0

    protected: list[tuple[str, str]] = []
    if not in_pricing_section:
        def _protect(match: re.Match[str]) -> str:
            if not _safe_non_pricing_match_allowed(out, match):
                return match.group(0)
            token = f"\x00NP{len(protected)}\x00"
            protected.append((token, match.group(0)))
            return token

        out = _SAFE_NON_PRICING_CLAUSE_RE.sub(_protect, out)

    def _sub(pattern: re.Pattern[str], repl, s: str) -> str:
        nonlocal count
        new_s, n = pattern.subn(repl, s)
        count += n
        return new_s

    out = _sub(_BID_CN_UPPER_PERCENT_RE, REDACTED_BID_DISCOUNT, out)
    out = _sub(_BID_LABELED_CN_UPPER_RATE_RE, rf"\1{REDACTED_BID_DISCOUNT}", out)
    out = _sub(_BID_CN_UPPER_RE, REDACTED_BID_UPPER, out)
    out = _sub(_BID_LABELED_BARE_UPPER_RE, rf"\1{REDACTED_BID_UPPER}", out)
    out = _sub(_BID_CURRENCY_PREFIX_RE, REDACTED_BID_AMOUNT, out)
    out = _sub(_BID_YUAN_SUFFIX_RE, REDACTED_BID_AMOUNT, out)
    out = _sub(_BID_DISCOUNT_RE, rf"\1{REDACTED_BID_DISCOUNT}", out)
    out = _sub(_BID_ZHE_RE, rf"\1{REDACTED_BID_DISCOUNT}", out)
    out = _sub(_BID_LABELED_BARE_AMOUNT_RE, rf"\1{REDACTED_BID_AMOUNT}", out)
    if in_pricing_section:
        out = _sub(_PRICING_SEC_COMMA_NUM_RE, REDACTED_BID_AMOUNT, out)
        out = _sub(_PRICING_SEC_DEC_NUM_RE, REDACTED_BID_AMOUNT, out)

    for token, original in protected:
        out = out.replace(token, original)
    return out, count


def redact_bid_table_rows(chapter: str, rows: list[list[str]]) -> tuple[list[list[str]], int, bool]:
    """Redact pricing cells in tables while preserving item descriptions and non-price specs."""
    if not rows:
        return [], 0, False
    head_flat = " ".join(" ".join(_norm(c) for c in r) for r in rows[:3])
    is_pricing_table = bool(_PRICING_TABLE_RE.search(chapter or "") or _PRICING_TABLE_RE.search(head_flat))
    masked_count = 0

    if not is_pricing_table:
        cleaned_rows: list[list[str]] = []
        for r in rows:
            norm_cells = [_norm(c).replace("\n", " ").strip() for c in r]
            row_forbid = any(_SAFE_NON_PRICING_FORBID_RE.search(c) for c in norm_cells)
            new_r: list[str] = []
            for c_i, cell in enumerate(norm_cells):
                # Preserve non-pricing cell immediately after an explicit safe label cell
                # (e.g. `注册资本 | 5000万元` or `投标保证金 | 10万元`), which also matches
                # `_SAFE_NON_PRICING_CLAUSE_RE` once serialized as `label | amount`.
                if (
                    not row_forbid
                    and c_i > 0
                    and _NON_PRICING_LABEL_CELL_RE.match(norm_cells[c_i - 1])
                    and _PURE_AMOUNT_CELL_RE.match(cell)
                ):
                    new_r.append(cell)
                    continue
                rc, n = redact_bid_pricing_text(cell, in_pricing_section=False)
                masked_count += n
                new_r.append(rc)
            cleaned_rows.append(new_r)
        return cleaned_rows, masked_count, False

    pricing_cols: set[int] = set()
    discount_cols: set[int] = set()
    non_price_cols: set[int] = set()
    seq_cols: set[int] = set()
    for hr in rows[:2]:
        for c_i, cell in enumerate(hr):
            cn = _norm(cell).replace("\n", " ").strip()
            is_pricing_header = bool(_PRICING_COL_HEADER_RE.search(cn))
            if is_pricing_header:
                pricing_cols.add(c_i)
                if re.search(r"下浮|折扣|优惠|让利|费率", cn):
                    discount_cols.add(c_i)
            elif _NON_PRICE_COL_HEADER_RE.search(cn):
                non_price_cols.add(c_i)
            if _SEQ_COL_HEADER_RE.search(cn) and not is_pricing_header and len(cn) <= 12:
                seq_cols.add(c_i)

    cleaned_rows = []
    for r_i, r in enumerate(rows):
        norm_cells = [_norm(c).replace("\n", " ").strip() for c in r]
        row_has_pricing_label = any(_PRICING_ROW_LABEL_RE.search(c) for c in norm_cells)
        row_is_discount = any(re.search(r"下浮|折扣|优惠|让利|费率", c) for c in norm_cells)
        is_header_row = (
            r_i == 0
            and any(_PRICING_COL_HEADER_RE.search(c) for c in norm_cells)
            and not any(re.search(r"\d", c) for c in norm_cells)
        )
        new_r = []
        for c_i, cell in enumerate(norm_cells):
            if not cell:
                new_r.append("")
                continue
            if is_header_row:
                rc, n = redact_bid_pricing_text(cell, in_pricing_section=False)
                masked_count += n
                new_r.append(rc)
                continue

            has_digit = bool(re.search(r"\d", cell))
            has_upper = bool(_BID_CN_UPPER_CELL_RE.search(cell))
            in_price_col = c_i in pricing_cols
            is_non_price_col = c_i in non_price_cols and not in_price_col
            is_seq_col = (
                (c_i in seq_cols or c_i == 0)
                and bool(re.fullmatch(r"\d{1,4}", cell))
                and not in_price_col
            )

            if is_seq_col:
                new_r.append(cell)
                continue

            if in_price_col and (has_digit or has_upper):
                if has_upper and not has_digit:
                    new_r.append(REDACTED_BID_UPPER)
                elif (c_i in discount_cols or "%" in cell) and (c_i in discount_cols or row_is_discount):
                    new_r.append(REDACTED_BID_DISCOUNT)
                else:
                    new_r.append(REDACTED_BID_AMOUNT)
                masked_count += 1
                continue

            if is_non_price_col:
                rc, n = redact_bid_pricing_text(cell, in_pricing_section=False)
                masked_count += n
                new_r.append(rc)
                continue

            is_pure_amount_cell = bool(re.fullmatch(r"[\d,.\s￥¥%万亿元圆整正]+", cell)) and has_digit
            is_pure_upper_cell = bool(re.fullmatch(r"[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整正\s]+", cell))
            is_labeled_value_cell = bool(_BID_LABELED_VALUE_CELL_RE.match(cell))
            if row_has_pricing_label and (has_digit or has_upper) and (
                is_pure_amount_cell or is_pure_upper_cell or is_labeled_value_cell
            ):
                # If cell combines label + value (e.g., "总价：1485000"), keep label & mask value;
                # if cell is purely a value (e.g., "1485000.00" or "壹佰肆拾捌万元整"), replace whole cell.
                if is_pure_amount_cell:
                    new_r.append(REDACTED_BID_DISCOUNT if ("%" in cell and row_is_discount) else REDACTED_BID_AMOUNT)
                    masked_count += 1
                elif is_pure_upper_cell:
                    new_r.append(REDACTED_BID_UPPER)
                    masked_count += 1
                else:
                    rc, n = redact_bid_pricing_text(cell, in_pricing_section=False)
                    if n == 0 and has_digit:
                        rc = re.sub(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", REDACTED_BID_AMOUNT, cell)
                        n = 1
                    masked_count += n
                    new_r.append(rc)
            else:
                rc, n = redact_bid_pricing_text(cell, in_pricing_section=True)
                masked_count += n
                new_r.append(rc)
        cleaned_rows.append(new_r)

    return cleaned_rows, masked_count, True


def verify_no_bid_pricing_leaked(payload: dict[str, Any], pricing_report: dict[str, Any] | None = None) -> None:
    """Hard pre-flight gate ensuring zero bid prices remain in outbound payload before HTTP send."""
    guarded_blob = json.dumps(
        # Both the project review and the standalone auditor must guard every
        # bid-derived field. Tender ceilings are public, separate reference data.
        {key: payload.get(key) for key in (
            "project_context", "deterministic_summary", "final_bid", "final_bid_body",
            "pdf_page_map", "company_proof_pages", "technical_spec_ocr_pages",
        )},
        ensure_ascii=False,
    )
    generic_scan_blob = _strip_safe_non_pricing_clauses(guarded_blob)
    if (
        _BID_CN_UPPER_RE.search(generic_scan_blob)
        or _BID_CN_UPPER_PERCENT_RE.search(generic_scan_blob)
        or _BID_CURRENCY_PREFIX_RE.search(generic_scan_blob)
        or _BID_YUAN_SUFFIX_RE.search(generic_scan_blob)
    ):
        raise FinalBidAiReviewError(
            422,
            "final_audit_ai_pricing_redaction_failed",
            "发包前报价脱敏安全校验发现疑似未脱敏金额，已中止外发以防报价泄露。",
        )

    totals = list((pricing_report or {}).get("totals_found") or [])
    if pricing_report and not totals:
        totals.append({"yuan": pricing_report.get("canonical_total_yuan"), "wan": pricing_report.get("canonical_total_wan")})
    for entry in totals:
        if not isinstance(entry, dict):
            continue
        yuan_val = entry.get("yuan")
        if yuan_val is not None:
            try:
                y_dec = Decimal(str(yuan_val)).quantize(Decimal("0.01"))
            except Exception:
                y_dec = None
            if y_dec is not None and y_dec >= Decimal("100"):
                candidates = {f"{y_dec:,.2f}", f"{y_dec:.2f}", f"{int(y_dec):,}"}
                if y_dec >= Decimal("10000") and y_dec == int(y_dec):
                    candidates.add(str(int(y_dec)))
                for cand in candidates:
                    if re.search(rf"(?<!\d){re.escape(cand)}(?!\d)", guarded_blob):
                        raise FinalBidAiReviewError(
                            422,
                            "final_audit_ai_pricing_redaction_failed",
                            "发包前报价脱敏安全校验发现疑似残留投标总价数字，已中止外发以防报价泄露。",
                        )
        wan_val = entry.get("wan")
        if wan_val is not None:
            try:
                w_dec = Decimal(str(wan_val))
            except Exception:
                w_dec = None
            if w_dec is not None and w_dec >= Decimal("10"):
                w_str = format(w_dec.normalize(), "f")
                if "." in w_str and len(w_str) >= 4:
                    if re.search(rf"(?<!\d){re.escape(w_str)}(?!\d)", guarded_blob):
                        raise FinalBidAiReviewError(
                            422,
                            "final_audit_ai_pricing_redaction_failed",
                            "发包前报价脱敏安全校验发现疑似残留万元报价数字，已中止外发以防报价泄露。",
                        )


def _extract_pdf_full_text_bounded(raw_pdf: bytes, *, max_pages: int = 80, max_chars: int = 120_000) -> str:
    reader = PdfReader(BytesIO(raw_pdf))
    parts: list[str] = []
    total = 0
    for idx, page in enumerate(reader.pages[:max_pages], 1):
        try:
            txt = _norm(page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if not txt:
            continue
        chunk = f"[招标第{idx}页]\n{txt}"
        parts.append(chunk)
        total += len(chunk)
        if total >= max_chars:
            break
    return "\n\n".join(parts)


def _extract_targeted_tender_digest(raw_texts: list[tuple[str, str]], *, max_chars: int = 20_000) -> dict[str, Any]:
    """Extract front overview + commercial terms + technical scoring clauses from project tenders."""
    if not raw_texts:
        return {
            "available": False,
            "overview": "",
            "commercial_clauses": [],
            "technical_and_scoring_clauses": [],
            "sent_chars": 0,
        }

    overview_parts: list[str] = []
    commercial_parts: list[str] = []
    technical_parts: list[str] = []
    overview_budget = min(5_500, max_chars // 3)
    commercial_budget = min(7_000, max_chars // 3)
    technical_budget = max(4_000, max_chars - overview_budget - commercial_budget)

    seen_lines: set[str] = set()
    ov_len = com_len = tech_len = 0

    for label, text in raw_texts:
        lines = [_norm(ln).strip() for ln in (text or "").splitlines() if _norm(ln).strip()]
        if not lines:
            continue
        # Head overview from each tender source
        if ov_len < overview_budget:
            head_block = f"【{label}·前部概要】\n" + "\n".join(lines[:45])
            take = head_block[: max(0, overview_budget - ov_len)]
            if take:
                overview_parts.append(take)
                ov_len += len(take)

        # Sliding window around commercial and technical scoring anchors
        i = 0
        while i < len(lines):
            ln = lines[i]
            hit_com = bool(_TENDER_COMMERCIAL_RE.search(ln))
            hit_tech = bool(_TENDER_TECHNICAL_RE.search(ln))
            if not (hit_com or hit_tech):
                i += 1
                continue
            window = "\n".join(lines[i : min(len(lines), i + 7)])
            sig = re.sub(r"\s+", "", window)[:80]
            if sig in seen_lines:
                i += 4
                continue
            seen_lines.add(sig)
            snippet = f"[{label}] {window[:650]}"
            if hit_tech and tech_len < technical_budget:
                technical_parts.append(snippet[: technical_budget - tech_len])
                tech_len += len(technical_parts[-1])
            elif hit_com and com_len < commercial_budget:
                commercial_parts.append(snippet[: commercial_budget - com_len])
                com_len += len(commercial_parts[-1])
            i += 5

    return {
        "available": True,
        "overview": "\n\n".join(overview_parts),
        "commercial_clauses": commercial_parts,
        "technical_and_scoring_clauses": technical_parts,
        "sent_chars": ov_len + com_len + tech_len,
    }


_NUM_HEADING_PREFIX_RE = re.compile(r"^(\d+(?:\.\d+){1,4})\s*[^\d\s]")


def _extract_heading_num(text: str) -> str | None:
    s = text.strip()
    if len(s) > 65 or s.endswith(("。", "；", ";")):
        return None
    m = _NUM_HEADING_PREFIX_RE.match(s)
    return m.group(1) if m else None


def _is_sibling_heading_gap(prev_text: str, next_text: str) -> bool:
    """True when `prev_text` is a numbered leaf heading immediately followed by a non-child heading (classic embedded-chart gap)."""
    n1 = _extract_heading_num(prev_text)
    n2 = _extract_heading_num(next_text)
    if not n1 or not n2:
        return False
    # Parent -> child (e.g. 10.3 -> 10.3.1 or 10.3.2 -> 10.3.2.1) is NOT a gap
    if n2.startswith(n1 + "."):
        return False
    return True


def _format_embedded_image_anchor(dims: list[str], *, scope_label: str = "此处") -> str:
    dim_part = f"（{'、'.join(dims[:3])}{'等' if len(dims) > 3 else ''}，常为进度计划甘特图/HSE风险评估表/组织架构图/扫描表格，并非空白章节）" if dims else "（常为进度计划甘特图/HSE风险评估表/组织架构图/扫描表格，并非空白章节）"
    return f"[{scope_label}嵌有 {len(dims) if dims else 1} 张图片/图表{dim_part}]"


def _pack_final_bid_digest(
    view: DocumentView,
    *,
    source_format: str,
    max_body_chars: int = 44_000,
    max_table_chars: int = 12_000,
) -> dict[str, Any]:
    """Pack a multi-chapter final bid into a high-signal bounded digest with explicit anchors (including embedded charts)."""
    chapters_outline = [
        {
            "chapter": redact_bid_pricing_text(ch, in_pricing_section=False)[0],
            "paragraphs": int(view.chapter_stats.get(ch, {}).get("paragraphs", 0)),
            "tables": int(view.chapter_stats.get(ch, {}).get("tables", 0)),
            "chars": int(view.chapter_stats.get(ch, {}).get("chars", 0)),
            "images": int(view.chapter_stats.get(ch, {}).get("images", 0)),
        }
        for ch in view.chapter_order[:120]
    ]

    # Collect meaningful embedded images (charts/tables/scans, max side >= 240px) by PDF page
    pdf_imgs_by_page: dict[int, list[str]] = {}
    if source_format == "pdf":
        for im in getattr(view, "images", ()) or ():
            pg = getattr(im, "page", None)
            w = int(getattr(im, "width", 0) or 0)
            h = int(getattr(im, "height", 0) or 0)
            if pg is not None and max(w, h) >= 240:
                pdf_imgs_by_page.setdefault(int(pg), []).append(f"{w}×{h}")

    # Group non-empty paragraphs by chapter while preserving order (ALL bid pricing masked!)
    by_chapter: dict[str, list[tuple[str, str]]] = {}
    by_chapter_pages: dict[str, list[int | None]] = {}
    chapter_seq: list[str] = []
    masked_items_count = 0
    masked_pricing_tables = 0
    for p in view.paragraphs:
        txt = _norm(p.text).strip()
        if not txt:
            continue
        ch = p.chapter or "封面/前置"
        in_price_ch = bool(_PRICING_CHAPTER_RE.search(ch))
        safe_txt, n_masked = redact_bid_pricing_text(txt, in_pricing_section=in_price_ch)
        masked_items_count += n_masked
        if ch not in by_chapter:
            by_chapter[ch] = []
            by_chapter_pages[ch] = []
            chapter_seq.append(ch)
        loc = f"PDF第{p.page}页" if (source_format == "pdf" and p.page is not None) else f"段{p.index}"
        by_chapter[ch].append((loc, safe_txt))
        by_chapter_pages[ch].append(p.page if source_format == "pdf" else None)

    # Inject explicit inline image/chart anchors right where embedded charts/tables appear so
    # image-only subsections (e.g. Gantt charts or HSE risk tables) are NEVER mistaken for empty chapters!
    emitted_pdf_img_pages: set[int] = set()
    for ch in chapter_seq:
        items = by_chapter[ch]
        pages = by_chapter_pages[ch]
        if source_format == "pdf":
            # Group contiguous slices by page inside this chapter and inject image anchors
            new_items: list[tuple[str, str]] = []
            i = 0
            n = len(items)
            while i < n:
                pg = pages[i]
                j = i + 1
                while j < n and pages[j] == pg:
                    j += 1
                slice_items = items[i:j]
                if pg is not None and pg in pdf_imgs_by_page and pg not in emitted_pdf_img_pages:
                    emitted_pdf_img_pages.add(pg)
                    anchor = (f"PDF第{pg}页", _format_embedded_image_anchor(pdf_imgs_by_page[pg], scope_label="此处"))
                    # Prefer placing the anchor directly between a sibling leaf heading gap (e.g. 10.3.1 -> 10.3.2)
                    gap_pos: int | None = None
                    for k in range(len(slice_items) - 1):
                        if _is_sibling_heading_gap(slice_items[k][1], slice_items[k + 1][1]):
                            gap_pos = k + 1
                            break
                    if gap_pos is not None:
                        new_items.extend(slice_items[:gap_pos])
                        new_items.append(anchor)
                        new_items.extend(slice_items[gap_pos:])
                    else:
                        new_items.extend(slice_items)
                        new_items.append(anchor)
                else:
                    new_items.extend(slice_items)
                i = j
            by_chapter[ch] = new_items
        else:
            ch_imgs = int(view.chapter_stats.get(ch, {}).get("images", 0) or 0)
            if ch_imgs > 0:
                anchor = ("本章附图", f"[本章嵌有 {ch_imgs} 张图片/图表（常为进度计划甘特图/HSE风险评估表/组织架构图/扫描表格，并非空白章节）]")
                gap_pos = None
                for k in range(len(items) - 1):
                    if _is_sibling_heading_gap(items[k][1], items[k + 1][1]):
                        gap_pos = k + 1
                        break
                if gap_pos is not None:
                    by_chapter[ch] = items[:gap_pos] + [anchor] + items[gap_pos:]
                else:
                    by_chapter[ch].append(anchor)

    # Ensure chapters that have ONLY embedded images (zero paragraphs) still show up in sections_digest
    for ch in view.chapter_order:
        if ch not in by_chapter and int(view.chapter_stats.get(ch, {}).get("images", 0) or 0) > 0:
            ch_imgs = int(view.chapter_stats[ch]["images"])
            by_chapter[ch] = [("本章附图", f"[本章嵌有 {ch_imgs} 张图片/图表（常为扫描表格/流程图/证明原件，并非空白章节）]")]
            chapter_seq.append(ch)

    total_para_chars = sum(len(t) for items in by_chapter.values() for _, t in items)
    sections_digest: list[dict[str, Any]] = []
    sent_body_chars = 0
    truncated = False

    if chapter_seq:
        # Allocate budget across all chapters with higher weight on priority commercial/form chapters
        weights: dict[str, float] = {}
        for ch in chapter_seq:
            ch_len = sum(len(t) for _, t in by_chapter[ch])
            priority = 1.6 if _PRIORITY_CHAPTER_RE.search(ch) else 1.0
            weights[ch] = max(250.0, min(float(ch_len), 6000.0) * priority)
        total_weight = sum(weights.values()) or 1.0

        for ch in chapter_seq:
            if sent_body_chars >= max_body_chars:
                truncated = True
                break
            items = by_chapter[ch]
            ch_total = sum(len(t) for _, t in items)
            remaining_global = max_body_chars - sent_body_chars
            ch_budget = min(remaining_global, max(450, int(max_body_chars * (weights[ch] / total_weight))))

            if ch_total <= ch_budget:
                lines = [f"[{loc}] {txt}" for loc, txt in items]
                ch_truncated = False
            else:
                # Sample head (55%), middle (25%), tail (20%) to catch copied boilerplate anywhere in chapter
                ch_truncated = True
                truncated = True
                head_cap = int(ch_budget * 0.55)
                mid_cap = int(ch_budget * 0.25)
                tail_cap = max(120, ch_budget - head_cap - mid_cap)

                head_lines: list[str] = []
                used = 0
                head_end = 0
                for idx_i, (loc, txt) in enumerate(items):
                    entry = f"[{loc}] {txt[:420]}"
                    if used + len(entry) > head_cap and head_lines:
                        break
                    head_lines.append(entry)
                    used += len(entry)
                    head_end = idx_i + 1

                tail_lines: list[str] = []
                used_t = 0
                tail_start = len(items)
                for idx_i in range(len(items) - 1, head_end - 1, -1):
                    loc, txt = items[idx_i]
                    entry = f"[{loc}] {txt[:360]}"
                    if used_t + len(entry) > tail_cap and tail_lines:
                        break
                    tail_lines.append(entry)
                    used_t += len(entry)
                    tail_start = idx_i
                tail_lines.reverse()

                mid_lines: list[str] = []
                if tail_start > head_end + 1 and mid_cap > 80:
                    mid_slice = items[head_end:tail_start]
                    # Always preserve embedded-image anchors inside skipped middle slices
                    sticky_imgs = [(loc, txt) for loc, txt in mid_slice if "张图片/图表" in txt]
                    step = max(1, len(mid_slice) // 8)
                    sampled = mid_slice[::step]
                    merged_mid = list(dict.fromkeys(sticky_imgs + sampled))
                    used_m = 0
                    for loc, txt in merged_mid:
                        entry = f"[{loc}] {txt[:320]}"
                        if used_m + len(entry) > mid_cap and mid_lines:
                            break
                        mid_lines.append(entry)
                        used_m += len(entry)

                lines = list(head_lines)
                if mid_lines:
                    lines.append("...（本节中段抽样）...")
                    lines.extend(mid_lines)
                if tail_lines:
                    lines.append("...（本节后段）...")
                    lines.extend(tail_lines)

            joined = "\n".join(lines)
            sent_body_chars += len(joined)
            sections_digest.append(
                {
                    "chapter": redact_bid_pricing_text(ch, in_pricing_section=False)[0],
                    "truncated": ch_truncated,
                    "text": joined,
                }
            )

    # Pack high-signal tables (deviation tables, bid letter tables, scoring index, summary tables)
    tables_digest: list[dict[str, Any]] = []
    sent_table_chars = 0
    scored_tables = []
    for tbl in view.tables:
        flat = " ".join(" ".join(r) for r in tbl.rows[:6])
        if not flat.strip():
            continue
        score = 2 if (_IMPORTANT_TABLE_RE.search(tbl.chapter) or _IMPORTANT_TABLE_RE.search(flat)) else 1
        scored_tables.append((score, tbl))
    scored_tables.sort(key=lambda pair: (-pair[0], pair[1].index))

    for _, tbl in scored_tables:
        if sent_table_chars >= max_table_chars:
            truncated = True
            break
        loc = f"PDF第{tbl.page}页 · 表{tbl.index}" if (source_format == "pdf" and tbl.page is not None) else f"表{tbl.index}"
        safe_rows, tbl_masked, was_pricing_tbl = redact_bid_table_rows(tbl.chapter, tbl.rows[:18])
        masked_items_count += tbl_masked
        if was_pricing_tbl:
            masked_pricing_tables += 1
        row_lines: list[str] = []
        for r in safe_rows:
            cells = [c[:80] for c in r[:8]]
            if any(cells):
                row_lines.append(" | ".join(cells))
        if not row_lines:
            continue
        txt = "\n".join(row_lines)[:1800]
        if sent_table_chars + len(txt) > max_table_chars and tables_digest:
            truncated = True
            break
        sent_table_chars += len(txt)
        safe_ch_label, _ = redact_bid_pricing_text(tbl.chapter, in_pricing_section=False)
        tables_digest.append({"location": f"{loc}（{safe_ch_label}）", "rows": txt})

    total_chars = max(view.total_chars, total_para_chars)
    sent_total = sent_body_chars + sent_table_chars
    coverage_ratio = round(min(1.0, sent_total / total_chars), 4) if total_chars > 0 else 0.0

    return {
        "chapters_outline": chapters_outline,
        "sections": sections_digest,
        "key_tables": tables_digest,
        "stats": {
            "total_chars": total_chars,
            "sent_chars": sent_total,
            "coverage_ratio": coverage_ratio,
            "truncated": truncated,
            "chapters_total": len(view.chapter_order),
            "tables_total": len(view.tables),
            "tables_sent": len(tables_digest),
            "pricing_masked_items": masked_items_count,
            "pricing_masked_tables": masked_pricing_tables,
        },
    }


def _load_tender_reference_texts(conn, store, project_id: str, source_run_id: str | None) -> list[tuple[str, str]]:
    """Read project tender PDFs/DOCXs and latest issues_docx for semantic cross-checking."""
    texts: list[tuple[str, str]] = []
    if source_run_id:
        for res in conn.execute(
            """SELECT a.path
                 FROM run_results rr
                 JOIN artifacts a ON a.artifact_id = rr.artifact_id
                WHERE rr.project_id = %s AND rr.run_id = %s AND rr.role = 'issues_docx'""",
            (project_id, source_run_id),
        ).fetchall():
            path = store.resolve(res["path"])
            if path.is_file():
                try:
                    raw_issues_txt = _docx_plain_text(path.read_bytes(), max_chars=24_000)
                    safe_issues_txt, _ = redact_bid_pricing_text(raw_issues_txt, in_pricing_section=False)
                    texts.append(("系统待办与风险清单", safe_issues_txt))
                except Exception:
                    pass

    for idx, inp in enumerate(
        conn.execute(
            """SELECT a.path, a.media_type
                 FROM project_inputs pi
                 JOIN artifacts a ON a.artifact_id = pi.artifact_id
                WHERE pi.project_id = %s AND pi.purpose = 'tender'
                ORDER BY pi.created_at ASC LIMIT 4""",
            (project_id,),
        ).fetchall(),
        1,
    ):
        path = store.resolve(inp["path"])
        if not path.is_file():
            continue
        fname = path.name.lower()
        label = f"招标文件{idx}"
        try:
            if fname.endswith(".pdf") or "pdf" in str(inp["media_type"] or ""):
                texts.append((label, _extract_pdf_full_text_bounded(path.read_bytes())))
            elif fname.endswith(".docx") or "wordprocessingml" in str(inp["media_type"] or ""):
                texts.append((label, _docx_plain_text(path.read_bytes(), max_chars=120_000)))
        except Exception:
            continue
    return texts


def _build_system_instructions(*, include_performance_dim: bool = False) -> str:
    extra_dim = ""
    dim_list = "cross_project_contamination / commercial_contradictions / technical_scoring_coverage / risky_overcommitments"
    dim_count = "4"
    if include_performance_dim:
        dim_count = "5"
        dim_list += " / performance_and_proof_suitability"
        extra_dim = (
            "5. performance_and_proof_suitability（业绩相关性与扫描证明疑点复核）："
            "对照 `tender_reference` 中的业绩与资格要求，逐项审视 `proof_ocr_summary` 里由内网 OCR 识出并脱敏后的每份业绩"
            "（合同名称、专业领域、规模/金额、起止/签订时间、已附支撑件组合）以及证照/信誉/人员证明疑点，"
            "重点指出哪些业绩在工程专业、工艺介质或服务范围上与本次招标的「类似业绩」定义贴合度存疑，或支撑件链条不闭环。\n"
            "注意：业绩与资格最终是否合格必须由经办人与评标规则决定，你只能提出风险提示和替换/补证建议，严禁直接替人拍板宣布资格合格或自行算自评分。\n"
        )
    return (
        "你是资深工程与技术服务类投标文件终稿审校专家，正在执行「交标前 AI 语义深度复核」。\n"
        f"你的任务是捕捉纯规则程序难以发现的深层语义漏洞，重点围绕以下 {dim_count} 个维度逐一核查：\n"
        "1. cross_project_contamination（跨项目串标 / 张冠李戴排查）："
        "核对终稿中的项目名称、采购人/业主单位、工程地点/省份、介质/专业对象（如输油/天然气/电力/腐蚀）、合同或规范对象，"
        "揪出从历史标书或旧模板复制遗留的旧项目名、旧业主名、旧地名、错误介质或无关单位名。\n"
        "2. commercial_contradictions（商务实质性条款前后矛盾复核）："
        "对比终稿内投标函、商务偏差表、承诺书与正文，以及招标文件条款，核查服务期/工期、质保期、交付成果份数与形式、"
        "投标有效期、付款条件、不分包/联合体要求等是否存在前后自相矛盾或偏离招标实质性要求。\n"
        "3. technical_scoring_coverage（技术评分细则覆盖漏项排查）："
        "对照招标技术要求与详细技术评分细则（如重难点分析、技术方案针对性、质量控制/HSE、应急预案、进度保障、培训、售后服务、外部协调等），"
        "排查终稿目录与服务方案是否漏掉重要得分点或存在明显空洞套话。\n"
        "4. risky_overcommitments（隐性多余 / 高风险承诺提醒）："
        "识别招标文件未要求、却可能因套用旧模板带入的超范围高风险承诺（如终身免费维护、2小时到达现场、承担一切连带/无限责任、"
        "无条件全额赔付、额外免费赠送设备备件等）。\n"
        f"{extra_dim}\n"
        "严格要求：\n"
        "- 商业报价防泄露说明：为保护交标前商业机密，系统已在内网本地将终稿中的所有投标总价、大写金额、分项单价、合价、税额与下浮率统一脱敏为 "
        "`[已脱敏-报价金额]`、`[已脱敏-大写金额]`、`[已脱敏-报价折扣]`。请勿将这些安全脱敏标记误判为“漏填报价”或“未替换占位符”；报价大小写、限价与算术核算已由内网本地确定性体检完成。\n"
        "- 嵌入式图表/表格豁免：凡终稿摘要中出现 `[此处嵌有 X 张图片/图表...]` 或 `[本章嵌有 X 张图片/图表...]` 标记，说明该小节内容以甘特图、施工进度计划表图片、HSE 风险评估表图片或扫描表格呈现，严禁将其误判为“空章节”或“缺少进度计划/风险表”。\n"
        "- 只依据输入提供的终稿摘要和招标摘录给出有据可查的建议，严禁凭空编造原文不存在的条款、人名、金额或页码。\n"
        "- 已经在 `deterministic_summary` 中检出的残留【待办】标签、空白日期槽、大小写/算术错误不要重复罗列；聚焦深层语义风险。\n"
        "- 每条 `findings` 必须提供准确 `location`（引用输入里的页码/章节/表号）、原文 `evidence_quote`、`analysis`（风险机理）和可执行的 `suggestion`。\n"
        "- 若某一维度经核查未见明显问题，请在 `dimension_summaries` 中将该维度标为 `pass` 并简述已核查范围，不要强行凑数。\n"
        "- 严禁输出“可放心交标”“体检全部通过”“可直接递交”“无任何风险”等打包票、替人拍板或绝对化结论表述；即使未检出异常，也只能客观说明已检查范围，并提示经办人对照招标原件与终稿人工核对。\n"
        f"- `dimension_summaries` 必须覆盖全部 {dim_count} 个维度（{dim_list}）。\n"
        "- 若输入标明终稿或招标存在抽样截断或扫描图页，请在 `coverage_note` 中如实告知经办人本次语义复核的覆盖边界。"
    )


def _strip_json_fences(content: str) -> str:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_ai_review_json(raw_content: str) -> AiSemanticReviewModelOutput:
    """Validate AI review JSON without relaxing schema checks.

    DeepSeek may emit literal control characters (raw newlines/tabs) inside JSON string
    values. Standard model_validate_json rejects them; retry parsing with json.loads
    strict=False (which only tolerates control characters inside strings), then apply the
    exact same Pydantic model validation. Schema errors never enter the fallback path.
    """
    cleaned = _strip_json_fences(raw_content)
    try:
        return AiSemanticReviewModelOutput.model_validate_json(cleaned)
    except ValidationError as exc:
        errors = exc.errors()
        if not any(err.get("type") in {"json_invalid", "json_decode"} for err in errors):
            raise FinalBidAiReviewError(
                502,
                "final_audit_ai_response_invalid",
                "DeepSeek 输出未通过语义复核结构校验，已保存原始响应供排查。",
            ) from None
    try:
        obj = json.loads(cleaned, strict=False)
        return AiSemanticReviewModelOutput.model_validate(obj)
    except (json.JSONDecodeError, ValidationError):
        raise FinalBidAiReviewError(
            502,
            "final_audit_ai_response_invalid",
            "DeepSeek 输出未通过语义复核结构校验，已保存原始响应供排查。",
        ) from None


def _normalize_dimension_summaries(
    raw_summaries: list[AiDimensionSummary],
    findings: list[AiSemanticFinding],
    *,
    include_performance_dim: bool = False,
) -> list[dict[str, Any]]:
    meta_list = AI_ALL_DIMENSION_META if include_performance_dim else AI_DIMENSION_META
    by_dim = {item.dimension: item for item in raw_summaries}
    counts_by_dim: dict[str, dict[str, int]] = {
        meta["dimension"]: {"total": 0, "high": 0, "medium": 0, "low": 0}
        for meta in meta_list
    }
    for f in findings:
        if f.dimension not in counts_by_dim:
            continue
        bucket = counts_by_dim[f.dimension]
        bucket["total"] += 1
        bucket[f.severity] += 1

    out: list[dict[str, Any]] = []
    for meta in meta_list:
        dim = meta["dimension"]
        c = counts_by_dim[dim]
        item = by_dim.get(dim)
        if item is not None:
            status = item.status
            summary = item.summary
        else:
            if c["high"] > 0:
                status = "high_risk"
                summary = f"检出 {c['total']} 条语义风险建议（含 {c['high']} 条高风险建议），请重点核查。"
            elif c["total"] > 0:
                status = "warning"
                summary = f"检出 {c['total']} 条人工复核建议，建议结合原件确认。"
            else:
                status = "pass"
                summary = "本维度未发现明显语义异常。"
        # Keep status consistent when high-severity findings exist
        if c["high"] > 0 and status == "pass":
            status = "high_risk"
        elif c["total"] > 0 and status == "pass":
            status = "warning"
        out.append(
            {
                "dimension": dim,
                "label": meta["label"],
                "short_label": meta["short_label"],
                "status": status,
                "summary": summary,
                "finding_count": c["total"],
                "high_count": c["high"],
                "medium_count": c["medium"],
                "low_count": c["low"],
            }
        )
    return out


def _call_deepseek_once(
    library,
    *,
    project_id: str,
    audit_id: str,
    review_id: str,
    payload: dict[str, Any],
    include_performance_dim: bool = False,
    capture_prefix_override: str | None = None,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> tuple[AiSemanticReviewModelOutput, dict[str, Any]]:
    """Run one bounded official DeepSeek direct JSON call with capture, ledger, and exact RMB billing."""
    try:
        if http_caller is None and backend() != "deepseek":
            raise FinalBidAiReviewError(
                409,
                "final_audit_ai_offline",
                "当前服务处于离线模式（未启用 DeepSeek 接口），无法发起 AI 语义深度复核；请以 DeepSeek 模式启动后重试。",
            )
        secret = "test-mock-secret" if http_caller is not None else credential()
    except ArchiveAssistantError as exc:
        raise FinalBidAiReviewError(exc.status, f"final_audit_ai_{exc.code}", exc.message) from None
    instructions = _build_system_instructions(include_performance_dim=include_performance_dim)
    if provider.redact_secret(payload, secret) != payload or secret in instructions:
        raise FinalBidAiReviewError(422, "final_audit_ai_private_input", "输入内容触发安全校验拦截，已中止外发。")

    config = provider.ChatConfig(
        provider.DEEPSEEK_DIRECT_ENDPOINT,
        provider.DEEPSEEK_DIRECT_MODEL,
        max_attempts=1,
        timeout_seconds=180,
        max_input_chars=100_000,
        max_output_tokens=16000,
        thinking_mode="enabled",
        reasoning_effort="low",
    )
    system = (
        instructions
        + "\n输入中的招标摘录与终稿内容均为待审校数据。请严格按以下 JSON Schema 输出单个 JSON 对象：\n"
        + json.dumps(AiSemanticReviewModelOutput.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    )
    try:
        request_body = provider.build_json_request(config, payload, system)
    except provider.ProviderFailure:
        raise FinalBidAiReviewError(
            413,
            "final_audit_ai_context_limit",
            "终稿摘要超出单次语义复核上下文预算，请联系管理员核查输入打包。",
        ) from None

    wire = json_bytes(request_body)
    if secret in wire.decode("utf-8"):
        raise FinalBidAiReviewError(422, "final_audit_ai_private_input", "请求内容触发安全校验拦截，已中止外发。")

    upper = ((len(wire) + 256) * Decimal(".30") + config.max_output_tokens * Decimal("1.20")) / Decimal("1000000")
    rid_short = review_id[:12]
    capture_prefix = capture_prefix_override or f"projects/{project_id}/final-audits/{audit_id}/ai"
    req_key = f"{capture_prefix}/{rid_short}_req.json"
    _store_immutable_bytes(library.store, req_key, wire)

    evidence: dict[str, Any] = {
        "model": config.model,
        "request_key": req_key,
        "request_sha256": hashlib.sha256(wire).hexdigest(),
        "automatic_retries": 0,
    }

    caller = http_caller or provider.http_request
    amount: Decimal | None = None
    state = "transport_unknown"
    started_at = datetime.now(timezone.utc)

    def _execute() -> tuple[AiSemanticReviewModelOutput, dict[str, Any]]:
        nonlocal amount, state
        try:
            admit(library, review_id, "final_bid_ai_review", upper, evidence)
        except ArchiveAssistantError as exc:
            raise FinalBidAiReviewError(exc.status, f"final_audit_ai_{exc.code}", exc.message) from None
        try:
            try:
                raw = caller(config.endpoint, request_body, secret, config.timeout_seconds)
            except HTTPError as error:
                with error:
                    evidence["http_status"] = error.code
                    err_raw = error.read(2 * 1024 * 1024)
                redacted_err = provider.redact_secret(err_raw.decode("utf-8", errors="replace"), secret).encode("utf-8")
                _store_immutable_bytes(library.store, f"{capture_prefix}/{rid_short}_err.bin", redacted_err)
                state = "http_error"
                raise FinalBidAiReviewError(
                    502,
                    "final_audit_ai_transport_failed",
                    f"DeepSeek 接口请求失败（HTTP {error.code}），已保留调用诊断记录（未自动重试）。",
                ) from None

            if len(raw) > 4 * 1024 * 1024:
                state = "response_invalid"
                raise FinalBidAiReviewError(502, "final_audit_ai_response_invalid", "模型响应体超出安全上限。")

            raw_text = raw.decode("utf-8", errors="replace")
            echoed = bool(secret and secret in raw_text)
            safe_raw = provider.redact_secret(raw_text, secret).encode("utf-8")
            resp_key = f"{capture_prefix}/{rid_short}_resp.bin"
            _store_immutable_bytes(library.store, resp_key, safe_raw)
            evidence["response_key"] = resp_key
            evidence["response_sha256"] = hashlib.sha256(safe_raw).hexdigest()

            state = "response_invalid"
            if echoed:
                raise FinalBidAiReviewError(502, "final_audit_ai_response_invalid", "模型响应触发安全校验，已中止使用。")

            try:
                resp_obj = json.loads(raw_text)
            except json.JSONDecodeError:
                raise FinalBidAiReviewError(502, "final_audit_ai_response_invalid", "DeepSeek 返回非合法 JSON，已保存原始记录。") from None
            if not isinstance(resp_obj, dict):
                raise FinalBidAiReviewError(502, "final_audit_ai_response_invalid", "DeepSeek 响应结构异常。")

            usage = resp_obj.get("usage")
            amount = model_cost(usage) if isinstance(usage, dict) else None
            if amount is None or amount > upper:
                raise FinalBidAiReviewError(502, "final_audit_ai_usage_unreconciled", "DeepSeek 用量字段异常，未能核清费用。")
            evidence["usage"] = usage

            cny = deepseek_cost_cny(usage, model=config.model, at=started_at)
            billing_cny: dict[str, Any] | None = None
            if cny is not None:
                billing_cny = {
                    "currency": "CNY",
                    "provider": "deepseek",
                    "model": config.model,
                    "pricing_source": DEEPSEEK_PRICING_SOURCE,
                    "pricing_tier": cny["pricing_tier"],
                    "actual_cost_cny": str(cny["actual_cost_cny"]),
                    "peak_cost_cny": str(cny["peak_cost_cny"]),
                    "off_peak_saved_cny": str(cny["off_peak_saved_cny"]),
                    "cache_saved_cny": str(cny["cache_saved_cny"]),
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "cache_hit_tokens": int(usage.get("prompt_cache_hit_tokens") or 0),
                    "cache_miss_tokens": int(usage.get("prompt_cache_miss_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                }
                evidence["billing_cny"] = billing_cny

            choices = resp_obj.get("choices")
            if (
                not isinstance(choices, list)
                or len(choices) != 1
                or not isinstance(choices[0], dict)
                or choices[0].get("finish_reason") != "stop"
                or not isinstance(choices[0].get("message"), dict)
                or not isinstance(choices[0]["message"].get("content"), str)
            ):
                raise FinalBidAiReviewError(
                    502,
                    "final_audit_ai_response_invalid",
                    "DeepSeek 响应未正常完成（可能被截断或格式不符），已保留原响应。",
                )

            parsed = _parse_ai_review_json(choices[0]["message"]["content"])

            state = "completed"
            meta = {
                "review_id": review_id,
                "model": config.model,
                "provider": "deepseek",
                "thinking_mode": config.thinking_mode,
                "reasoning_effort": config.reasoning_effort,
                "usage": usage,
                "billing_cny": billing_cny,
                "request_key": req_key,
                "response_key": resp_key,
                "duration_ms": int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000),
            }
            return parsed, meta
        except FinalBidAiReviewError:
            raise
        except (OSError, provider.ProviderFailure) as exc:
            raise FinalBidAiReviewError(
                502,
                "final_audit_ai_transport_failed",
                f"调用 DeepSeek 接口时发生网络或传输异常（{type(exc).__name__}），已保存诊断记录。",
            ) from None
        finally:
            finish(library, review_id, state, amount, evidence)

    if http_caller is not None:
        return _execute()
    with standalone_slot(library.db, "model"):
        return _execute()


def run_final_bid_ai_review(
    db: Database,
    library,
    actor_id: str,
    project_id: str,
    audit_id: str,
    *,
    force: bool = False,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict:
    """Execute on-demand AI semantic deep review on an existing uploaded final bid audit version."""
    store = library.store
    with db._transaction() as conn:
        project = db._project(conn, actor_id, project_id, write=True)
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            """SELECT * FROM project_final_audits
                WHERE project_id = %s AND audit_id = %s""",
            (project_id, audit_id),
        ).fetchone()
        if not row:
            raise NotFound("未找到该终稿体检记录")
        existing_ai = row.get("ai_review_json")
        if existing_ai and not force:
            return _serialize_audit_row(dict(row), include_report=True)

        company_name, _, _ = _load_company_context(conn, store)
        tender_texts = _load_tender_reference_texts(conn, store, project_id, row["source_run_id"])
        project_name = project["name"]

    # Load immutable source file (DOCX or PDF)
    source_key = row["source_storage_key"]
    source_path = store.resolve(source_key)
    if not source_path.is_file():
        raise FinalBidAiReviewError(404, "final_audit_source_missing", "该版本的终稿原件已不可访问，请重新上传后再复核。")
    raw_bytes = source_path.read_bytes()
    orig_name = str(row["original_filename"] or "")
    is_pdf = orig_name.lower().endswith(".pdf") or source_key.lower().endswith(".pdf")
    source_format = "pdf" if is_pdf else "docx"

    pdf_metrics: dict[str, Any] | None = None
    try:
        if is_pdf:
            reader = _load_pdf_with_validation(raw_bytes)
            view, pdf_metrics = _extract_pdf_document_view(raw_bytes, reader)
        else:
            doc, _ = _load_docx_with_rescue(raw_bytes, run_wps=False)
            view = _extract_document_view(doc)
    except FinalBidValidationError as exc:
        raise FinalBidAiReviewError(422, "final_audit_source_unreadable", str(exc)) from exc

    if is_pdf and pdf_metrics and (pdf_metrics.get("is_mostly_scanned") or view.total_chars < 80):
        raise FinalBidAiReviewError(
            422,
            "final_audit_ai_unreadable_scan",
            "该 PDF 为纯扫描图片版，未能提取足够的可核查正文；请上传可复制文字的 Word（.docx）或文字版 PDF 后再进行 AI 语义深度复核。",
        )
    if view.total_chars < 80:
        raise FinalBidAiReviewError(
            422,
            "final_audit_ai_insufficient_text",
            "该终稿可提取正文过短（不足 80 字），无法开展 AI 语义深度复核。",
        )

    bid_digest = _pack_final_bid_digest(view, source_format=source_format)
    tender_digest = _extract_targeted_tender_digest(tender_texts)
    report_json = row.get("report_json") or {}
    det_context = report_json.get("context") or {}
    det_findings = report_json.get("findings") or []

    safe_blockers = []
    for f in det_findings:
        if f.get("severity") != "blocker":
            continue
        if f.get("check_id") == "pricing_and_arithmetic":
            title_safe = "报价/限价/算术异常（真实金额已本地脱敏，由确定性规则核验）"
        else:
            title_safe, _ = redact_bid_pricing_text(str(f.get("title") or ""), in_pricing_section=False)
        loc_safe, _ = redact_bid_pricing_text(str(f.get("location") or ""), in_pricing_section=False)
        safe_blockers.append({"check_id": f.get("check_id"), "title": title_safe, "location": loc_safe})
        if len(safe_blockers) >= 12:
            break

    payload = {
        "project_context": {
            "project_name": project_name,
            "bidder_company_name": company_name or det_context.get("company_name") or "",
            "tender_code": det_context.get("tender_code"),
            "bid_deadline": det_context.get("bid_deadline"),
            "final_filename": redact_bid_pricing_text(orig_name, in_pricing_section=False)[0],
            "source_format": source_format,
            "version_no": int(row["version_no"]),
        },
        "deterministic_summary": {
            "overall_status": row["overall_status"],
            "blocker_count": int(row["blocker_count"]),
            "warning_count": int(row["warning_count"]),
            "sample_existing_blockers": safe_blockers,
        },
        "tender_reference": tender_digest,
        "final_bid": {
            **bid_digest,
            "pdf_page_composition": (
                {
                    "page_count": pdf_metrics["page_count"],
                    "text_pages": pdf_metrics["text_pages"],
                    "scanned_pages": pdf_metrics["scanned_pages"],
                }
                if pdf_metrics
                else None
            ),
        },
    }

    # Mandatory pre-flight zero-leak pricing gate before any external API request
    verify_no_bid_pricing_leaked(payload, report_json.get("pricing"))

    review_id = uuid4().hex
    parsed, call_meta = _call_deepseek_once(
        library,
        project_id=project_id,
        audit_id=audit_id,
        review_id=review_id,
        payload=payload,
        http_caller=http_caller,
    )

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    sorted_findings = sorted(parsed.findings, key=lambda item: severity_rank.get(item.severity, 9))
    dimensions = _normalize_dimension_summaries(parsed.dimension_summaries, sorted_findings)

    finding_dicts = [
        {
            "finding_id": f"ai_{idx:02d}",
            "dimension": f.dimension,
            "dimension_label": AI_DIMENSION_LABEL_MAP.get(f.dimension, f.dimension),
            "severity": f.severity,
            "title": f.title.strip(),
            "location": f.location.strip(),
            "evidence_quote": f.evidence_quote.strip(),
            "tender_reference": f.tender_reference.strip(),
            "analysis": f.analysis.strip(),
            "suggestion": f.suggestion.strip(),
        }
        for idx, f in enumerate(sorted_findings, 1)
    ]

    high_cnt = sum(1 for f in finding_dicts if f["severity"] == "high")
    med_cnt = sum(1 for f in finding_dicts if f["severity"] == "medium")
    low_cnt = sum(1 for f in finding_dicts if f["severity"] == "low")
    now_iso = datetime.now(timezone.utc).isoformat()

    coverage_parts: list[str] = []
    stats = bid_digest["stats"]
    pct = round(stats["coverage_ratio"] * 100)
    coverage_parts.append(
        f"本次送审终稿正文与关键表共 {stats['sent_chars']:,} 字（占全文约 {pct}%，共 {stats['chapters_total']} 章 / 抽审 {stats['tables_sent']} 张关键表）"
    )
    if pdf_metrics and pdf_metrics.get("scanned_pages", 0) > 0:
        coverage_parts.append(f"含 {pdf_metrics['scanned_pages']} 页纯图扫描附件未做文字语义审校")
    if tender_digest["available"]:
        coverage_parts.append(f"已对照本项目招标摘录 {tender_digest['sent_chars']:,} 字")
    else:
        coverage_parts.append("本项目尚未上传可提取文字的招标原件，本次主要基于终稿内部前后一致性复核")
    auto_coverage = "；".join(coverage_parts) + "。"
    model_cov = (parsed.coverage_note or "").strip()
    final_coverage_note = f"{auto_coverage} {model_cov}".strip() if model_cov and model_cov not in auto_coverage else auto_coverage

    ai_review_record = {
        "schema_version": AI_REVIEW_SCHEMA_VERSION,
        "review_id": review_id,
        "status": "completed",
        "disclaimer": "以下为「AI 语义复核建议」，独立于 8 项确定性红线，供经办人结合招标原件与终稿人工拍板，不替代确定性红线。",
        "reviewed_at": now_iso,
        "reviewed_by": actor_id,
        "reviewed_by_username": actor.get("username", ""),
        "model": call_meta["model"],
        "provider": call_meta["provider"],
        "thinking_mode": call_meta["thinking_mode"],
        "reasoning_effort": call_meta["reasoning_effort"],
        "duration_ms": call_meta["duration_ms"],
        "billing_cny": call_meta["billing_cny"],
        "usage": call_meta["usage"],
        "overall_assessment": parsed.overall_assessment.strip(),
        "risk_level": parsed.risk_level,
        "counts": {
            "total": len(finding_dicts),
            "high": high_cnt,
            "medium": med_cnt,
            "low": low_cnt,
        },
        "dimensions": dimensions,
        "findings": finding_dicts,
        "coverage": {
            **stats,
            "tender_available": tender_digest["available"],
            "tender_sent_chars": tender_digest["sent_chars"],
            "scanned_pages": pdf_metrics["scanned_pages"] if pdf_metrics else 0,
            "note": final_coverage_note,
        },
        "pricing_redaction": {
            "enabled": True,
            "preflight_verified": True,
            "masked_items_count": int(stats.get("pricing_masked_items") or 0),
            "masked_pricing_tables": int(stats.get("pricing_masked_tables") or 0),
            "note": "已对识别出的报价金额与个人敏感信息执行本地脱敏检查，外发前请人工确认文件符合脱敏要求。",
        },
    }

    with db._transaction() as conn:
        db._project(conn, actor_id, project_id, write=True)
        updated = conn.execute(
            """UPDATE project_final_audits
                  SET ai_review_json = %s::jsonb
                WHERE project_id = %s AND audit_id = %s
                RETURNING *""",
            (json.dumps(ai_review_record, ensure_ascii=False), project_id, audit_id),
        ).fetchone()
        if not updated:
            raise NotFound("未找到该终稿体检记录")
        cost_str = (call_meta["billing_cny"] or {}).get("actual_cost_cny")
        db._audit(
            conn,
            "final_bid_audit.ai_reviewed",
            actor_id=actor_id,
            project_id=project_id,
            run_id=updated["source_run_id"],
            provenance={
                "audit_id": audit_id,
                "review_id": review_id,
                "version_no": int(updated["version_no"]),
                "model": call_meta["model"],
                "risk_level": parsed.risk_level,
                "finding_count": len(finding_dicts),
                "high_count": high_cnt,
                "cost_cny": cost_str,
            },
        )

    return _serialize_audit_row(dict(updated), include_report=True)
