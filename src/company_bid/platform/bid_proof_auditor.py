"""Zero-library bid proof OCR & performance suitability auditor.

Designed for standalone pre-submission final bid reviews where the company archive
may be empty or incomplete:
1. Extracts structured tender criteria (project/code/ceiling/deadline, performance
   date/amount/count/proof-bundle/scope rules, credit website rules, personnel &
   social security rules, qualification keywords, disqualification & scoring excerpts).
2. Locates embedded proof images in DOCX (preserving chapter + nearby caption) and
   image/scanned proof pages in PDF (rendered via pypdfium2).
3. Sends ONLY proof images to the company intranet GPU PaddleOCR service
   (`COMPANY_BID_INTRANET_OCR_URL`, e.g. `http://192.168.1.91:9000`) with SHA-256
   disk caching and zero silent fallback to cloud OCR.
4. Evaluates four high-value proof categories without requiring any company library:
   - Performance suitability (date window, single-contract amount threshold, required
     proof bundle completeness, summary-table vs OCR amount match, scope keyword fit)
   - Qualification & license expiry dates vs bid deadline
   - Credit query screenshot freshness & site coverage
   - Key personnel certificate & social security consistency
5. Produces bid-proof summaries ready for optional DeepSeek semantic review (never
   fabricating facts and never auto-certifying formal qualification; sensitive-data redaction
   for standalone final bid audits covers bid pricing only).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import html
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable
from uuid import uuid4

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
from pypdf import PdfReader
import pypdfium2 as pdfium

from ..archive_fact_verifier import parse_chinese_money_yuan
from ..dashscope_retrieval import resolve_dashscope_api_key
from ..deepseek_pricing import deepseek_cost_cny
from ..material_deepseek_ocr import (
    ENDPOINT as DEEPSEEK_OCR_ENDPOINT,
    PAGE_PRICE_CNY as DEEPSEEK_OCR_PAGE_PRICE_CNY,
    multipart as _deepseek_ocr_multipart,
)
from ..provider import (
    DEEPSEEK_DIRECT_ENDPOINT,
    DEEPSEEK_DIRECT_MODEL,
    ProviderFailure,
    redact_secret,
)
from ..storage import LocalStore, atomic_json
from .archive_assistant_provider import (
    ArchiveAssistantError,
    admit,
    finish,
    model_cost,
)
from .dashscope_ocr import (
    _clean_ocr_output as _clean_dashscope_ocr_output,
    _default_transport as _dashscope_default_transport,
    _estimate_ocr_cny as _estimate_dashscope_ocr_cny,
    _OCR_PROMPT as _DASHSCOPE_OCR_PROMPT,
    configured_archive_ocr_engine,
    configured_audit_vision_engine,
    dashscope_ocr_endpoint,
    dashscope_ocr_model,
    dashscope_ocr_status,
)
from .intranet_paddle_ocr import (
    analyze_intranet_page_quality,
    check_intranet_ocr_health,
    intranet_ocr_url,
)
from .semi_finished_runner import _credential as _resolve_deepseek_credential

logger = logging.getLogger(__name__)


def _env_positive_int(name: str, default: int, *, minimum: int = 1, maximum: int = 5000) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


PROOF_AUDIT_SCHEMA_VERSION = "standalone_proof_audit.v1"
TENDER_CRITERIA_SCHEMA_VERSION = "standalone_tender_criteria.v1"
DEFAULT_MAX_OCR_IMAGES = _env_positive_int("COMPANY_BID_AUDIT_MAX_OCR_IMAGES", 500, minimum=1, maximum=2000)
DEFAULT_MAX_TENDER_OCR_PAGES = _env_positive_int("COMPANY_BID_AUDIT_MAX_TENDER_OCR_PAGES", 80, minimum=1, maximum=400)
STANDALONE_AUDIT_MAX_AUTOMATIC_RETRIES = 2
DEEPSEEK_VISION_RESERVATION_USD = Decimal("0.015")
_MAX_IMAGE_LONG_EDGE = 2400
_MIN_PROOF_IMAGE_SIDE = 180
_MIN_PROOF_IMAGE_BYTES = 1024

_DATE_YMD_RE = re.compile(r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?")
_DATE_YM_RE = re.compile(r"(20\d{2})\s*[年\-/.]\s*(0?[1-9]|1[0-2])\s*月?(?!\s*\d)")
_EXPIRY_RANGE_RE = re.compile(
    r"(?:有效期(?:限)?|营业期限|有效日期)\s*[:：]?\s*"
    r"(?:自\s*)?20\d{2}\s*[年\-/.]\s*\d{1,2}\s*[月\-/.]\s*\d{1,2}\s*日?\s*"
    r"(?:至|到|~|～|-|—|–)\s*"
    r"(?:(长期|无固定期限|永久)|(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?)"
)
_EXPIRY_RE = re.compile(
    r"(?:有效期至|有效期限至|营业期限至|有效日期至|至)\s*[:：]?\s*"
    r"(?:(长期|无固定期限|永久)|(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?)"
)
_MONEY_WAN_RE = re.compile(
    r"(?:(?:合同(?:总)?(?:金额|价款|价)|中标(?:金额|价)|成交(?:金额|价)|价税合计|金额|不低于|不少于|达到|大于等于|≥|>=)\s*[:：]?\s*[¥￥RMB人民币（(]*\s*)?"
    r"((?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d{1,4})?)\s*(万元|万|元)",
    re.I,
)
_CN_UPPER_MONEY_RE = re.compile(
    r"([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:圆|元)(?:[零〇壹贰叁肆伍陆柒捌玖]+角)?(?:[零〇壹贰叁肆伍陆柒捌玖]+分)?(?:整|正)?)"
)
_TENDER_CODE_RE = re.compile(
    r"(?:招标编号|项目编号|采购编号|文件编号|标段编号)\s*[:：]?\s*"
    r"("
    r"(?=[^\s，,。；;：:\n]{3,})"
    r"(?=[^\s，,。；;：:\n]*\d)"
    r"(?:(?!(?:详见|参见|见|按|如|无|暂无|待|请|本|该|采购|招标|项目))[\u4e00-\u9fff]{1,12})?"
    r"(?:[A-Za-z0-9\-_/]+"
    r"|\([^()\s，,。；;：:\n]{1,12}\)"
    r"|（[^（）\s，,。；;：:\n]{1,12}）"
    r"|\[[^\[\]\s，,。；;：:\n]{1,12}\]"
    r"|〔[^〔〕\s，,。；;：:\n]{1,12}〕"
    r"|【[^【】\s，,。；;：:\n]{1,12}】"
    r"|第\d+号)+"
    r"(?:\s*号)?"
    r")"
)
_CEILING_RE = re.compile(
    r"(?:最高(?:投标)?限价|控制价|最高控制价|预算金额|采购预算)[^0-9\n]{0,28}?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(万)?\s*元"
)
_CEIL_GAP = r"[^\S\n]*(?:\n[^\S\n]*)?"
_CEILING_TIER1_LABEL = r"最高(?:投标)?限价|最高控制价|招标控制价|控制价|拦标价"
_CEILING_TIER2_LABEL = r"预算金额|项目预算|采购预算"
_CEILING_TIER1_RE = re.compile(
    rf"(?P<label>{_CEILING_TIER1_LABEL})(?:[（(][^）)\n]{{0,12}}[）)])?"
    rf"{_CEIL_GAP}(?:为|是)?{_CEIL_GAP}[:：]?{_CEIL_GAP}(?:人民币\s*)?[￥¥]?{_CEIL_GAP}"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,6})?|\d+(?:\.\d{1,6})?)"
    r"[^\S\n]*(?P<unit>亿元|亿|万元|万)?\s*(?P<yuan>元)?"
)
_CEILING_TIER2_RE = re.compile(
    rf"(?P<label>{_CEILING_TIER2_LABEL})(?:[（(][^）)\n]{{0,12}}[）)])?"
    rf"{_CEIL_GAP}(?:为|是)?{_CEIL_GAP}[:：]?{_CEIL_GAP}(?:人民币\s*)?[￥¥]?{_CEIL_GAP}"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,6})?|\d+(?:\.\d{1,6})?)"
    r"[^\S\n]*(?P<unit>亿元|亿|万元|万)?\s*(?P<yuan>元)?"
)
_DEADLINE_RE = re.compile(
    r"(?P<kw>"
    r"(?:提交|递交)?(?:投标|响应)文件(?:递交|提交)?截止(?:时间|日期)?"
    r"|(?:投标|响应)(?:文件)?截止(?:时间|日期)?"
    r"|递交截止(?:时间|日期)?"
    r"|开标(?:时间|日期)?"
    r"|(?:响应文件)?开启(?:时间|日期)?"
    r")"
    r"(?P<gap>[^0-9\n]{0,36}?(?:\n[^0-9\n]{0,36}?)?)"
    r"(?P<y>20\d{2})\s*[年\-/.]\s*(?P<m>\d{1,2})\s*[月\-/.]\s*(?P<d>\d{1,2})"
)
_ANNOUNCE_DATE_RE = re.compile(
    r"(?:公告发布|发布|发出|招标文件发售)(?:时间|日期)[^0-9\n]{0,24}?(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})"
)

_PROOF_LABELS = {
    "contract": "合同关键页",
    "award_notice": "中标/成交通知书",
    "acceptance": "竣工/完工验收证明",
    "invoice": "增值税发票",
    "owner_eval": "业主评价/履约证明",
}

_CREDIT_SITES = (
    ("信用中国", ("信用中国", "creditchina")),
    ("中国执行信息公开网", ("中国执行信息公开网", "zxgk.court", "失信被执行人")),
    ("国家企业信用信息公示系统", ("国家企业信用信息公示系统", "gsxt.gov")),
    ("中国政府采购网", ("中国政府采购网", "ccgp.gov", "政府采购严重违法失信")),
    ("中国裁判文书网", ("中国裁判文书网", "裁判文书网", "wenshu.court")),
    ("全国建筑市场监管公共服务平台", ("全国建筑市场监管公共服务平台", "建筑市场监管公共服务平台", "jzsc.mohurd.gov.cn", "四库一平台")),
)

_STANDARD_VAT_RATES = (1, 3, 5, 6, 9, 13)


def is_vat_tax_basis_difference(a_wan: float, b_wan: float, note: str = "") -> tuple[bool, int | None]:
    """Return (is_tax_basis_diff, vat_rate_pct) when two contract amounts differ strictly by standard Chinese VAT."""
    if a_wan <= 0 or b_wan <= 0:
        return False, None
    lo, hi = (a_wan, b_wan) if a_wan <= b_wan else (b_wan, a_wan)
    ratio = hi / lo
    for rate in _STANDARD_VAT_RATES:
        target = 1.0 + rate / 100.0
        if abs(ratio - target) <= 0.004:
            return True, rate
    if note and any(k in note for k in ("不含税", "含税", "税率", "增值税")) and 1.005 <= ratio <= 1.16:
        nearest = min(_STANDARD_VAT_RATES, key=lambda r: abs(ratio - (1.0 + r / 100.0)))
        return True, nearest
    return False, None


def infer_perf_proof_match_mode(perf_text: str, req_proofs: list[str]) -> str:
    """Infer whether tender performance proof list means 'any' (任选其一/或) or 'all' (须同时提供/及)."""
    if len(req_proofs) <= 1:
        return "all"
    norm = _norm(perf_text)
    if re.search(r"(?:须|需|必须|应)?同时提供|均须提供|缺一不可|上述.{0,8}均需|两者同时|同时具备|并(?:同时)?附", norm):
        return "all"
    if re.search(
        r"(?:以下|下列).{0,14}(?:证明|资料|材料|文件).{0,4}之一|"
        r"任选其一|提供其一|满足其一|"
        r"(?:合同|协议)[^\n。；;]{0,36}或[^\n。；;]{0,16}(?:中标|成交|验收|竣工|完工|发票|评价|证明)|"
        r"(?:中标|成交)通知书[^\n。；;]{0,24}或[^\n。；;]{0,16}(?:合同|协议|验收|竣工|完工)",
        norm,
    ):
        return "any"
    return "all"


_TECH_PRODUCT_PARAM_ANCHOR_RE = re.compile(
    r"(?:型式试验报告|第三方检测报告|第三方检验报告|权威检测机构出具.{0,12}(?:检测|检验)报告|"
    r"产品(?:技术)?参数|设备(?:技术)?参数|规格型号偏离|主要技术指标|性能指标要求|"
    r"防护等级\s*[:：]?\s*IP\d|防爆等级|防爆合格证|测量精度|工作温度范围|额定电压|额定功率|输出电流|绝缘电阻)",
    re.I,
)


def _extract_technical_spec_requirements(full_text: str) -> dict[str, Any]:
    """Heuristically detect whether the tender specifies verifiable hardware/product parameters or test reports."""
    norm = _norm(full_text or "")
    params: list[str] = []
    seen: set[str] = set()
    star_tech_hits = 0
    for raw_ln in norm.splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if not ln or len(ln) < 6:
            continue
        is_star_param = bool(
            re.search(r"[*★▲]", ln)
            and re.search(r"(?:\d+(?:\.\d+)?\s*(?:mV|V|kV|mA|A|Ω|Hz|℃|%|mm|cm|m|h|小时|IP\d\d)|精度|防护等级|防爆|检测报告|检验报告|型式试验)", ln, re.I)
        )
        if is_star_param:
            star_tech_hits += 1
        if is_star_param or _TECH_PRODUCT_PARAM_ANCHOR_RE.search(ln):
            sig = ln[:60]
            if sig not in seen:
                seen.add(sig)
                params.append(_clean_line(ln, 200))
                if len(params) >= 15:
                    break
    has_product_params = star_tech_hits >= 1 or len(params) >= 2
    return {
        "has_product_param_requirements": has_product_params,
        "key_params": params[:12],
    }

_DOMAIN_KEYWORDS = (
    "机电安装", "石油化工", "化工", "检维修", "检修", "维保", "运维", "管道", "仪表", "电气",
    "自动化", "防腐", "保温", "钢结构", "土建", "建筑工程", "市政", "电力", "输变电", "新能源",
    "光伏", "风电", "储能", "消防", "环保", "水处理", "污水处理", "暖通", "空调", "弱电",
    "智能化", "信息化", "软件", "系统集成", "EPC", "施工总承包", "专业承包", "设计", "监理",
    "勘察", "测绘", "检测", "试验", "安全评价", "咨询", "招标代理", "设备供货", "成套设备",
    "泵", "压缩机", "锅炉", "压力容器", "压力管道", "起重", "吊装", "焊接", "储罐", "长输管道",
)

_KEY_ROLE_PATTERNS = (
    ("项目经理", re.compile(r"项目经理|项目负责人|拟任项目负责人")),
    ("技术负责人", re.compile(r"技术负责人|项目总工")),
    ("安全负责人", re.compile(r"安全负责人|专职安全员|安全员|HSE")),
    ("施工负责人", re.compile(r"施工员|现场负责人")),
    ("质量负责人", re.compile(r"质检员|质量员|质量负责人")),
)

_CERT_KEYWORDS = (
    "一级建造师", "二级建造师", "注册建造师", "安全考核合格证", "安全生产考核合格证", "安全B证", "B证", "C证",
    "高级工程师", "中级工程师", "注册安全工程师", "造价工程师", "监理工程师", "特种作业",
)

_QUAL_DOC_PATTERNS = (
    ("安全生产许可证", re.compile(r"安全生产许可证")),
    ("质量管理体系认证", re.compile(r"质量管理体系认证|ISO\s*9001|GB/T\s*19001", re.I)),
    ("环境管理体系认证", re.compile(r"环境管理体系认证|ISO\s*14001|GB/T\s*24001", re.I)),
    ("职业健康安全管理体系认证", re.compile(r"职业健康安全管理体系|ISO\s*45001|GB/T\s*45001", re.I)),
    ("企业资质证书", re.compile(r"建筑业企业资质证书|工程设计资质证书|承装[（(]修[、,]试[）)]电力设施许可证|特种设备生产许可证|企业资质证书|资质证书")),
    ("开户许可证/基本存款账户信息", re.compile(r"基本存款账户信息|开户许可证")),
    ("营业执照", re.compile(r"营业执照")),
)


def _extract_expiry_from_text(text: str) -> tuple[bool, date | None]:
    """Extract (is_long_term, valid_through) prioritizing explicit date ranges so start dates are never mistaken for expiry."""
    norm = _norm(text)
    m_range = _EXPIRY_RANGE_RE.search(norm)
    if m_range:
        if m_range.group(1):
            return True, None
        return False, _safe_date(int(m_range.group(2)), int(m_range.group(3)), int(m_range.group(4)))
    m_exp = _EXPIRY_RE.search(norm)
    if m_exp:
        if m_exp.group(1):
            return True, None
        return False, _safe_date(int(m_exp.group(2)), int(m_exp.group(3)), int(m_exp.group(4)))
    if re.search(r"(?:营业期限|有效期限|有效期)\s*[:：]?\s*(?:长期|无固定期限|永久)", norm):
        return True, None
    return False, None


_DS_OCR_REF_BLOCK_RE = re.compile(r"<[|｜]\s*(?:ref|box|det)\s*[|｜]>.*?<[|｜]\s*/\s*(?:ref|box|det)\s*[|｜]>", re.S | re.I)
_DS_OCR_STRAY_TAG_RE = re.compile(r"<[|｜][^<>]{1,40}[|｜]>")
_HTML_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.S | re.I)
_HTML_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_HTML_CELL_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.S | re.I)
_HTML_BR_RE = re.compile(r"<(?:br|/p|/div|/li|/h[1-6])\b[^>]*>", re.I)
_HTML_ANY_TAG_RE = re.compile(r"</?(?:table|thead|tbody|tfoot|tr|td|th|p|div|span|b|strong|i|em|u|sup|sub|br|hr|ul|ol|li|h[1-6]|img|font|center|colgroup|col)\b[^>]*>", re.I)


_INLINE_REPEAT_RE = re.compile(
    r"((?=[^\s]*[A-Za-z\u4e00-\u9fff\\$])[^\s]{2,40})(?:[ \t,，;；|]*\1){7,}"
)


def _sanitize_ocr_repetitions(text: str) -> tuple[str, bool]:
    """Collapse runaway OCR repetition loops (e.g. `互动交流` x 500 or `$\\surd$` x 500) without harming real tables."""
    if not text:
        return "", False
    had_loop = False
    raw_lines = text.splitlines()

    # Pass 1: Collapse consecutive identical lines (>= 4 repeats -> 1 line; >= 8 flags loop)
    dedup1: list[str] = []
    prev_key = ""
    streak = 0
    for ln in raw_lines:
        ln_clean = _INLINE_REPEAT_RE.sub(lambda m: m.group(1), ln)
        if ln_clean != ln:
            had_loop = True
            ln = ln_clean
        key = re.sub(r"\s+", " ", ln).strip()
        if not key:
            continue
        if key == prev_key:
            streak += 1
            if streak >= 8:
                had_loop = True
            continue
        prev_key = key
        streak = 1
        dedup1.append(ln)

    # Pass 2: Collapse 2-line / 3-line alternating repetition loops (e.g. `首页\n互动交流\n首页\n互动交流...`)
    out: list[str] = []
    i = 0
    n = len(dedup1)
    while i < n:
        collapsed = False
        for period in (2, 3):
            if i + period * 4 <= n:
                chunk = [re.sub(r"\s+", " ", x).strip() for x in dedup1[i : i + period]]
                reps = 1
                j = i + period
                while j + period <= n and [re.sub(r"\s+", " ", x).strip() for x in dedup1[j : j + period]] == chunk:
                    reps += 1
                    j += period
                if reps >= 4:
                    out.extend(dedup1[i : i + period])
                    i = j
                    had_loop = True
                    collapsed = True
                    break
        if not collapsed:
            out.append(dedup1[i])
            i += 1
    return "\n".join(out), had_loop


def clean_ocr_markup(text: str | None) -> str:
    """Strip DeepSeek OCR grounding tags (`<｜ref｜>...<｜box｜>...`), convert HTML tables, and neutralize repetition loops."""
    if not text:
        return ""
    s = _DS_OCR_REF_BLOCK_RE.sub("", text)
    s = _DS_OCR_STRAY_TAG_RE.sub("", s)

    def _convert_table(match: re.Match[str]) -> str:
        inner = match.group(1)
        row_lines: list[str] = []
        for tr_m in _HTML_TR_RE.finditer(inner):
            cells: list[str] = []
            for cell_m in _HTML_CELL_RE.finditer(tr_m.group(1)):
                raw_c = _HTML_BR_RE.sub(" ", cell_m.group(1))
                raw_c = _HTML_ANY_TAG_RE.sub("", raw_c)
                raw_c = html.unescape(raw_c)
                c_txt = re.sub(r"\s+", " ", raw_c).strip()
                if c_txt:
                    cells.append(c_txt)
            if cells:
                row_lines.append(" | ".join(cells))
        return "\n" + "\n".join(row_lines) + "\n" if row_lines else ""

    s = _HTML_TABLE_RE.sub(_convert_table, s)
    s = _HTML_BR_RE.sub("\n", s)
    s = _HTML_ANY_TAG_RE.sub("", s)
    s = html.unescape(s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    cleaned_lines = [ln for ln in lines if ln]
    sanitized, _ = _sanitize_ocr_repetitions("\n".join(cleaned_lines))
    return sanitized


def _norm(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _clean_line(text: str, limit: int = 220) -> str:
    stripped = clean_ocr_markup(text)
    compact = re.sub(r"\s+", " ", _norm(stripped)).strip()
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        if 1990 <= y <= 2099:
            return date(y, m, d)
    except ValueError:
        return None
    return None


def _extract_dates(text: str) -> list[date]:
    out: list[date] = []
    seen: set[date] = set()
    for m in _DATE_YMD_RE.finditer(_norm(text)):
        dt = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if dt and dt not in seen:
            seen.add(dt)
            out.append(dt)
    return out


def _extract_year_months(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in _DATE_YM_RE.finditer(_norm(text)):
        y, mo = int(m.group(1)), int(m.group(2))
        if 2015 <= y <= 2035:
            ym = f"{y:04d}-{mo:02d}"
            if ym not in seen:
                seen.add(ym)
                out.append(ym)
    return sorted(out)


def _parse_amount_wan(text: str) -> float | None:
    """Extract the most likely contract/performance total in 万元 from OCR or table text."""
    norm = _norm(text)
    candidates: list[float] = []
    for m in _MONEY_WAN_RE.finditer(norm):
        raw_num = m.group(1).replace(",", "").replace("，", "")
        unit = m.group(2).strip()
        try:
            val = Decimal(raw_num)
        except InvalidOperation:
            continue
        if val <= 0:
            continue
        wan = float(val) if unit in {"万元", "万"} else float(val / Decimal(10_000))
        # Filter obvious non-contract numbers (e.g. < 0.5万 = 5000元 or absurd > 100亿 = 1_000_000万)
        if 0.5 <= wan <= 1_000_000:
            candidates.append(round(wan, 4))
    for uy in parse_chinese_money_yuan(norm):
        wan = float(uy / Decimal(10_000))
        if 0.5 <= wan <= 1_000_000:
            candidates.append(round(wan, 4))
    if not candidates:
        return None
    # Prefer the largest plausible total (grand total > tax/sub-item)
    return max(candidates)


def _normalize_image_to_png(raw_bytes: bytes) -> tuple[bytes, int, int] | None:
    try:
        with Image.open(BytesIO(raw_bytes)) as im:
            w, h = im.size
            if w <= 0 or h <= 0:
                return None
            long_edge = max(w, h)
            # Fast path: already an RGB PNG within max edge — zero redundant re-encoding!
            if im.format == "PNG" and im.mode == "RGB" and long_edge <= _MAX_IMAGE_LONG_EDGE:
                return raw_bytes, w, h
            rgb = im.convert("RGB")
            if long_edge > _MAX_IMAGE_LONG_EDGE:
                scale = _MAX_IMAGE_LONG_EDGE / float(long_edge)
                rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            buf = BytesIO()
            rgb.save(buf, format="PNG", compress_level=1, optimize=False)
            return buf.getvalue(), w, h
    except Exception:
        return None


def ocr_image_bytes_intranet(
    raw_image_bytes: bytes,
    *,
    store: LocalStore | None = None,
    base_url: str | None = None,
    timeout: float = 60.0,
    transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    label: str = "proof.png",
) -> dict[str, Any]:
    """Send a single proof image strictly to the intranet GPU PaddleOCR endpoint with SHA-256 disk cache."""
    url = (base_url if base_url is not None else intranet_ocr_url()).strip().rstrip("/")
    if not url and transport is None:
        return {
            "status": "unconfigured",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "INTRANET_OCR_NOT_CONFIGURED",
        }

    norm = _normalize_image_to_png(raw_image_bytes)
    if norm is None:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": ["图片格式无法解码"],
            "math_issues": [],
            "cached": False,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "IMAGE_DECODE_FAILED",
        }
    png_bytes, orig_w, orig_h = norm
    image_sha = sha256(png_bytes).hexdigest()

    cache_path: Path | None = None
    if store is not None:
        cache_path = store.resolve(f"standalone-audit-ocr/intranet_paddle/{image_sha[:2]}/{image_sha}.json")
        if cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("image_sha256") == image_sha and isinstance(cached.get("text"), str):
                    return {
                        "status": "ok",
                        "text": cached["text"],
                        "items": cached.get("items") or [],
                        "avg_score": cached.get("avg_score"),
                        "quality_reasons": cached.get("quality_reasons") or [],
                        "math_issues": cached.get("math_issues") or [],
                        "has_red_seal": bool(cached.get("has_red_seal")),
                        "cached": True,
                        "image_sha256": image_sha,
                        "width": orig_w,
                        "height": orig_h,
                        "error_code": None,
                    }
            except Exception:
                pass

    endpoint = f"{url}/ocr" if url else "http://intranet-ocr.test/ocr"
    try:
        if transport is not None:
            status_code, resp_bytes = transport(endpoint, png_bytes, label, timeout)
        else:
            boundary = f"----CompanyBidAuditOCR{uuid4().hex[:12]}"
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{label}"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode("utf-8") + png_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            # Bypass external proxies for intranet LAN OCR server.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                status_code = int(resp.status)
                resp_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "image_sha256": image_sha,
            "error_code": f"INTRANET_OCR_HTTP_{exc.code}",
        }
    except Exception as exc:
        logger.warning("Standalone audit intranet OCR failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return {
            "status": "unreachable",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "image_sha256": image_sha,
            "error_code": "INTRANET_OCR_UNREACHABLE",
        }

    if status_code != 200:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "image_sha256": image_sha,
            "error_code": f"INTRANET_OCR_HTTP_{status_code}",
        }

    try:
        payload = json.loads(resp_bytes.decode("utf-8"))
        pages = payload.get("pages") if isinstance(payload, dict) else None
        has_red_seal = False
        if isinstance(pages, list) and pages:
            p0 = pages[0] or {}
            text = str(p0.get("text") if p0.get("text") is not None else payload.get("text") or "")
            raw_items = p0.get("items") if isinstance(p0.get("items"), list) else []
            has_red_seal = bool(p0.get("has_red_seal") or p0.get("seals") or payload.get("seals"))
        elif isinstance(payload, dict):
            text = str(payload.get("text") or "")
            raw_items = payload.get("items") if isinstance(payload.get("items"), list) else []
            has_red_seal = bool(payload.get("has_red_seal") or payload.get("seals"))
        else:
            raise ValueError("unexpected payload")
    except Exception:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "image_sha256": image_sha,
            "error_code": "INTRANET_OCR_RESPONSE_INVALID",
        }

    items: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        t = str(it.get("text") or "").strip()
        try:
            sc = round(float(it.get("score")), 4)
        except (TypeError, ValueError):
            sc = 1.0
        if t:
            items.append({"text": t, "score": sc})

    clean_text = text.strip()
    quality = analyze_intranet_page_quality(
        document_id=image_sha[:12],
        filename=label,
        page_no=1,
        text=clean_text,
        items=items,
        has_red_seal=has_red_seal,
        page_tier="core",
    )

    result = {
        "status": "ok",
        "text": clean_text,
        "items": items,
        "avg_score": quality.get("avg_score"),
        "quality_reasons": quality.get("reasons") or [],
        "math_issues": quality.get("math_issues") or [],
        "has_red_seal": has_red_seal,
        "cached": False,
        "image_sha256": image_sha,
        "width": orig_w,
        "height": orig_h,
        "error_code": None,
    }
    if cache_path is not None:
        try:
            atomic_json(
                cache_path,
                {
                    "image_sha256": image_sha,
                    "endpoint": endpoint,
                    "text": clean_text,
                    "items": items,
                    "avg_score": result["avg_score"],
                    "quality_reasons": result["quality_reasons"],
                    "math_issues": result["math_issues"],
                    "has_red_seal": has_red_seal,
                },
            )
        except Exception:
            pass
    return result


def ocr_image_bytes_dashscope(
    raw_image_bytes: bytes,
    *,
    store: LocalStore | None = None,
    timeout: float = 60.0,
    transport: Callable[[str, str, bytes, float], tuple[int, bytes]] | None = None,
    label: str = "proof.png",
) -> dict[str, Any]:
    """Explicit opt-in Bailian (DashScope `qwen3.5-ocr`) reader for home/off-LAN testing.

    Never called automatically as a fallback from `intranet_paddle`; only invoked when
    `COMPANY_BID_ARCHIVE_OCR_ENGINE=dashscope`. Uses isolated SHA-256 disk caching and zero retries.
    """
    import base64

    model = dashscope_ocr_model()
    endpoint = dashscope_ocr_endpoint()
    key = resolve_dashscope_api_key()
    if not key and transport is None:
        return {
            "status": "unconfigured",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "DASHSCOPE_OCR_KEY_MISSING",
        }

    norm = _normalize_image_to_png(raw_image_bytes)
    if norm is None:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": ["图片格式无法解码"],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "IMAGE_DECODE_FAILED",
        }
    png_bytes, orig_w, orig_h = norm
    image_sha = sha256(png_bytes).hexdigest()

    cache_path: Path | None = None
    if store is not None:
        cache_path = store.resolve(f"standalone-audit-ocr/dashscope/{image_sha[:2]}/{image_sha}.json")
        if cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    isinstance(cached, dict)
                    and cached.get("image_sha256") == image_sha
                    and cached.get("model") == model
                    and isinstance(cached.get("text"), str)
                ):
                    cached_text, _ = _sanitize_ocr_repetitions(cached["text"])
                    return {
                        "status": "ok",
                        "text": cached_text,
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": cached.get("quality_reasons") or [],
                        "math_issues": cached.get("math_issues") or [],
                        "has_red_seal": False,
                        "cached": True,
                        "estimated_cny": 0.0,
                        "model": model,
                        "image_sha256": image_sha,
                        "width": orig_w,
                        "height": orig_h,
                        "error_code": None,
                    }
            except Exception:
                pass

    # Re-encode PNG to high-quality JPEG data URL for fast DashScope transfer while keeping tiny timestamps crisp
    with Image.open(BytesIO(png_bytes)) as im:
        jbuf = BytesIO()
        im.convert("RGB").save(jbuf, format="JPEG", quality=92, optimize=True)
    data_url = "data:image/jpeg;base64," + base64.b64encode(jbuf.getvalue()).decode("ascii")

    req_body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": _DASHSCOPE_OCR_PROMPT},
                ],
            }
        ],
    }
    payload_bytes = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
    caller = transport or _dashscope_default_transport
    try:
        status_code, resp_bytes = caller(endpoint, key or "test-key", payload_bytes, timeout)
    except Exception as exc:
        logger.warning("Standalone audit DashScope OCR failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return {
            "status": "unreachable",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": "DASHSCOPE_OCR_UNREACHABLE",
        }

    if status_code != 200:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": f"DASHSCOPE_OCR_HTTP_{status_code}",
        }

    try:
        resp_obj = json.loads(resp_bytes.decode("utf-8"))
        choices = resp_obj.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        content = msg.get("content")
        if isinstance(content, list):
            raw_text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
        else:
            raw_text = str(content or "")
        clean_text, ds_had_loop = _sanitize_ocr_repetitions(_clean_dashscope_ocr_output(raw_text))
        usage = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
        est_cny = float(_estimate_dashscope_ocr_cny(int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)))
    except Exception:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": "DASHSCOPE_OCR_RESPONSE_INVALID",
        }

    quality = analyze_intranet_page_quality(
        document_id=image_sha[:12],
        filename=label,
        page_no=1,
        text=clean_text,
        items=[],
        has_red_seal=False,
        page_tier="core",
    )
    q_reasons = list(quality.get("reasons") or [])
    if ds_had_loop:
        q_reasons.append("检测到 OCR 复读循环已自动截断，请目视复核原图")
    result = {
        "status": "ok",
        "text": clean_text,
        "items": [],
        "avg_score": None,
        "quality_reasons": q_reasons,
        "math_issues": quality.get("math_issues") or [],
        "has_red_seal": False,
        "cached": False,
        "estimated_cny": est_cny,
        "model": model,
        "image_sha256": image_sha,
        "width": orig_w,
        "height": orig_h,
        "error_code": None,
    }
    if cache_path is not None:
        try:
            atomic_json(
                cache_path,
                {
                    "image_sha256": image_sha,
                    "model": model,
                    "text": clean_text,
                    "quality_reasons": result["quality_reasons"],
                    "math_issues": result["math_issues"],
                },
            )
        except Exception:
            pass
    return result


def deepseek_ocr_status() -> dict[str, Any]:
    """Zero-network config readiness check for DeepSeek Official OCR (`¥0.0015/page`)."""
    try:
        key = _resolve_deepseek_credential()
    except (ProviderFailure, Exception):
        key = ""
    return {
        "configured": bool(key),
        "ok": bool(key),
        "model": "deepseek_official_ocr",
        "endpoint": DEEPSEEK_OCR_ENDPOINT,
        "estimated_cny_per_page": float(DEEPSEEK_OCR_PAGE_PRICE_CNY),
        "error": "" if key else "尚未配置智能识图服务密钥，请联系管理员配置",
    }


def _deepseek_ocr_default_transport(
    endpoint: str,
    api_key: str,
    body: bytes,
    content_type: str,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        err_body = exc.read(1024 * 1024) if hasattr(exc, "read") else b""
        return int(exc.code), err_body


_DS_OCR_IMAGE_BOX_RE = re.compile(
    r"<[|｜]\s*ref\s*[|｜]>\s*(?:image|image_block|figure)\s*<[|｜]\s*/\s*ref\s*[|｜]>\s*"
    r"<[|｜]\s*box\s*[|｜]>\s*(\[\[.*?\]\])\s*<[|｜]\s*/\s*box\s*[|｜]>",
    re.S | re.I,
)


def _extract_large_image_boxes(raw_text: str) -> list[tuple[int, int, int, int]]:
    """Find large embedded `<｜ref｜>image<｜/ref｜><｜box｜>[[x1,y1,x2,y2]]<｜/box｜>` regions skipped by layout OCR."""
    boxes: list[tuple[int, int, int, int]] = []
    if not raw_text:
        return boxes
    for m in _DS_OCR_IMAGE_BOX_RE.finditer(raw_text):
        try:
            parsed = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(parsed, list):
            continue
        for item in parsed:
            if not (isinstance(item, list) and len(item) == 4):
                continue
            try:
                x1, y1, x2, y2 = (int(item[0]), int(item[1]), int(item[2]), int(item[3]))
            except (TypeError, ValueError):
                continue
            w = max(0, x2 - x1)
            h = max(0, y2 - y1)
            area_ratio = (w * h) / 1_000_000.0
            if area_ratio >= 0.10 or (w >= 350 and h >= 180):
                boxes.append((max(0, x1), max(0, y1), min(1000, x2), min(1000, y2)))
    return boxes


def _crop_union_box_png(png_bytes: bytes, boxes: list[tuple[int, int, int, int]]) -> bytes | None:
    """Crop the union of normalized (0..1000) boxes from `png_bytes` with slight padding for pure text OCR."""
    if not boxes:
        return None
    try:
        with Image.open(BytesIO(png_bytes)) as im:
            w, h = im.size
            if w < 100 or h < 100:
                return None
            ux1 = min(b[0] for b in boxes)
            uy1 = min(b[1] for b in boxes)
            ux2 = max(b[2] for b in boxes)
            uy2 = max(b[3] for b in boxes)
            pad_x = int(w * 0.015)
            pad_y = int(h * 0.015)
            px1 = max(0, int(w * ux1 / 1000.0) - pad_x)
            py1 = max(0, int(h * uy1 / 1000.0) - pad_y)
            px2 = min(w, int(w * ux2 / 1000.0) + pad_x)
            py2 = min(h, int(h * uy2 / 1000.0) + pad_y)
            if (px2 - px1) < 120 or (py2 - py1) < 100:
                return None
            cropped = im.convert("RGB").crop((px1, py1, px2, py2))
            buf = BytesIO()
            cropped.save(buf, format="PNG", compress_level=1, optimize=False)
            return buf.getvalue()
    except Exception:
        return None


def ocr_image_bytes_deepseek(
    raw_image_bytes: bytes,
    *,
    store: LocalStore | None = None,
    timeout: float = 90.0,
    purpose: str = "rich_layout_recognition",
    rescue_embedded_images: bool = True,
    transport: Callable[[str, str, bytes, str, float], tuple[int, bytes]] | None = None,
    label: str = "proof.png",
) -> dict[str, Any]:
    """Explicit opt-in DeepSeek Official OCR (`/v1/tools/ocr`, ¥0.0015/page) with isolated SHA-256 disk cache.

    Never invoked automatically as a fallback from `intranet_paddle`; only called when
    `COMPANY_BID_ARCHIVE_OCR_ENGINE=deepseek`. Zero automatic retries (`max_attempts=1`).
    When `purpose="rich_layout_recognition"` skips a large embedded certificate/screenshot as an
    `<｜ref｜>image<｜/ref｜>` box leaving little text on the page, automatically crops that exact
    bounding box and runs one bounded `text_recognition` pass so embedded certs & credit screenshots
    are read completely.
    """
    try:
        key = _resolve_deepseek_credential()
    except (ProviderFailure, Exception):
        key = ""
    if not key and transport is None:
        return {
            "status": "unconfigured",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "DEEPSEEK_OCR_KEY_MISSING",
        }

    norm = _normalize_image_to_png(raw_image_bytes)
    if norm is None:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": ["图片格式无法解码"],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "IMAGE_DECODE_FAILED",
        }
    png_bytes, orig_w, orig_h = norm
    image_sha = sha256(png_bytes).hexdigest()

    def _maybe_rescue_embedded(raw_layout_text: str, base_clean: str, base_cny: float) -> tuple[str, float]:
        if not (rescue_embedded_images and purpose == "rich_layout_recognition"):
            return base_clean, base_cny
        if len(base_clean) >= 260:
            return base_clean, base_cny
        img_boxes = _extract_large_image_boxes(raw_layout_text)
        if not img_boxes:
            return base_clean, base_cny
        cropped_png = _crop_union_box_png(png_bytes, img_boxes)
        if not cropped_png:
            return base_clean, base_cny
        rescued = ocr_image_bytes_deepseek(
            cropped_png,
            store=store,
            timeout=timeout,
            purpose="text_recognition",
            rescue_embedded_images=False,
            transport=transport,
            label=f"{label}_crop.png",
        )
        add_cny = float(rescued.get("estimated_cny") or 0.0)
        if rescued.get("status") == "ok" and (rescued.get("text") or "").strip():
            extra = rescued["text"].strip()
            combined = f"{base_clean}\n{extra}".strip() if base_clean else extra
            return combined, round(base_cny + add_cny, 6)
        return base_clean, round(base_cny + add_cny, 6)

    cache_ns = "deepseek" if purpose == "rich_layout_recognition" else "deepseek-text"
    cache_path: Path | None = None
    if store is not None:
        cache_path = store.resolve(f"standalone-audit-ocr/{cache_ns}/{image_sha[:2]}/{image_sha}.json")
        if cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    isinstance(cached, dict)
                    and cached.get("image_sha256") == image_sha
                    and cached.get("purpose", "rich_layout_recognition") == purpose
                    and isinstance(cached.get("text"), str)
                ):
                    raw_cached = cached["text"]
                    cleaned_cached = clean_ocr_markup(raw_cached)
                    final_text, rescue_cny = _maybe_rescue_embedded(raw_cached, cleaned_cached, 0.0)
                    return {
                        "status": "ok",
                        "text": final_text,
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": cached.get("quality_reasons") or [],
                        "math_issues": cached.get("math_issues") or [],
                        "has_red_seal": False,
                        "cached": rescue_cny == 0.0,
                        "estimated_cny": rescue_cny,
                        "model": "deepseek_official_ocr",
                        "image_sha256": image_sha,
                        "width": orig_w,
                        "height": orig_h,
                        "error_code": None,
                    }
            except Exception:
                pass

    body, media_type = _deepseek_ocr_multipart(png_bytes, image_sha, purpose=purpose)
    caller = transport or _deepseek_ocr_default_transport
    try:
        status_code, resp_bytes = caller(DEEPSEEK_OCR_ENDPOINT, key or "test-key", body, media_type, timeout)
    except Exception as exc:
        logger.warning("Standalone audit DeepSeek OCR failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return {
            "status": "unreachable",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": "DEEPSEEK_OCR_UNREACHABLE",
        }

    if status_code != 200:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": f"DEEPSEEK_OCR_HTTP_{status_code}",
        }

    try:
        resp_obj = json.loads(resp_bytes.decode("utf-8"))
        if not isinstance(resp_obj, dict) or "error" in resp_obj:
            raise ValueError("body error")
        pages = resp_obj.get("pages")
        if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
            raise ValueError("missing pages")
        raw_text = str(pages[0].get("text") or "")
        if key:
            raw_text = redact_secret(raw_text, key)
        base_clean = clean_ocr_markup(raw_text)
        base_cny = float(DEEPSEEK_OCR_PAGE_PRICE_CNY)
    except Exception:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": image_sha,
            "error_code": "DEEPSEEK_OCR_RESPONSE_INVALID",
        }

    clean_text, est_cny = _maybe_rescue_embedded(raw_text, base_clean, base_cny)
    quality = analyze_intranet_page_quality(
        document_id=image_sha[:12],
        filename=label,
        page_no=1,
        text=clean_text,
        items=[],
        has_red_seal=False,
        page_tier="core",
    )
    result = {
        "status": "ok",
        "text": clean_text,
        "items": [],
        "avg_score": None,
        "quality_reasons": quality.get("reasons") or [],
        "math_issues": quality.get("math_issues") or [],
        "has_red_seal": False,
        "cached": False,
        "estimated_cny": est_cny,
        "model": "deepseek_official_ocr",
        "image_sha256": image_sha,
        "width": orig_w,
        "height": orig_h,
        "error_code": None,
    }
    if cache_path is not None:
        try:
            atomic_json(
                cache_path,
                {
                    "image_sha256": image_sha,
                    "purpose": purpose,
                    "model": "deepseek_official_ocr",
                    "text": raw_text if purpose == "rich_layout_recognition" else clean_text,
                    "quality_reasons": result["quality_reasons"],
                    "math_issues": result["math_issues"],
                },
            )
        except Exception:
            pass
    return result


DEEPSEEK_VISION_ESTIMATED_CNY_PER_PAGE = 0.005

_VISION_ORIENTATION_PREFIX = (
    "【方向预判】若整页画面倒置、横向 90°/270° 或明显歪斜（倾斜超过 ±15°）导致文字无法正常水平阅读，"
    "请仅输出单行 `ROTATE:<顺时针角度>`（例如 `ROTATE:90`、`ROTATE:180`、`ROTATE:270`、`ROTATE:25`、`ROTATE:-20`，"
    "正数为顺时针旋转、负数为逆时针旋转），不要输出其他任何内容；否则直接按正立方向逐字转录。\n"
)
_VISION_ROTATE_CMD_RE = re.compile(r"^\s*ROTATE\s*[:：]\s*([+-]?\d+(?:\.\d+)?)\s*(?:度|°)?\s*$", re.IGNORECASE)

_DEEPSEEK_VISION_PROMPT = (
    _VISION_ORIENTATION_PREFIX
    + "请按从上到下的阅读顺序，完整、逐字转录这张投标证明扫描件/网页截图中的全部关键文字与表格内容。\n"
    "严格要求：\n"
    "0. 严禁抄录证书四周的装饰花纹边框、循环印制的重复机构缩写（如边框重复 CCCTA 等）及底纹水印，直接从证照/文件主标题和正文核心字段开始转录！\n"
    "1. 表格用标准 Markdown 管道表（| 列1 | 列2 |）保留原行列对应，绝不省略末尾行、总计行、页尾说明、单位编号对应单位名称和打印时间；"
    "证照或合同务必保留完整有效期区间、金额大小写、项目名称、甲方名称及签订/完工日期。"
    "被印章遮挡或模糊的个别字标 `[模糊]`，严禁臆造无关公司名。\n"
    "2. 如果是电脑网页信用查询截图（如信用中国、国家企业信用信息公示系统、中国执行信息公开网、中国政府采购网）："
    "① 准确转录网站名称、查询条件中的完整企业名称/个人姓名与统一社会信用代码/证件号、以及查询结果提示；"
    "② 务必准确转录网页内日期及屏幕右下角任务栏精确日期时间（看不清请注明“[任务栏日期模糊]”，严禁猜测日期）；"
    "③ 网站首页滚动展示的无关第三方“最新公布/示例失信名单”无需逐条抄录。\n"
    "3. 在末尾单起一行简明注明：是否有清晰红色公章（含印章主体名称）或手写签名。\n"
    "直接输出纯文本/Markdown，不要代码块包裹。"
)

_DEEPSEEK_VISION_TENDER_PROMPT = (
    _VISION_ORIENTATION_PREFIX
    + "请按从上到下的阅读顺序，完整、忠实逐字转录这张招标文件扫描页中的全部文字与表格内容。\n"
    "严格要求：\n"
    "1. 表格用标准 Markdown 管道表（| 列1 | 列2 |）保留原行列对应，绝不省略末尾行、表尾说明、签章栏、日期与时分；"
    "被印章遮挡或模糊的个别字标 `[模糊]`，严禁臆造。\n"
    "2. 忠实逐字转录原文，保留章节编号、星号（★/▲）、分值、日期、时分与金额，不做概括、改写或补充解释。\n"
    "3. 严禁在末尾附加任何印章、签名等与原文无关的评注或说明。\n"
    "直接输出纯文本/Markdown，不要代码块包裹。"
)
# Intentionally keep version stable across orientation-check upgrade so existing valid upright disk caches stay hit!
_DEEPSEEK_VISION_PROMPT_VERSION = "2026-12-18.v1"


def deepseek_vision_status() -> dict[str, Any]:
    """Zero-network config readiness check for DeepSeek native multimodal vision (`deepseek-flash`)."""
    try:
        key = _resolve_deepseek_credential()
    except (ProviderFailure, Exception):
        key = ""
    return {
        "configured": bool(key),
        "ok": bool(key),
        "model": DEEPSEEK_DIRECT_MODEL,
        "endpoint": DEEPSEEK_DIRECT_ENDPOINT,
        "estimated_cny_per_page": DEEPSEEK_VISION_ESTIMATED_CNY_PER_PAGE,
        "error": "" if key else "尚未配置智能识图服务密钥，请联系管理员配置",
    }


def _parse_vision_red_seal_flag(text: str) -> bool:
    for ln in reversed([x.strip() for x in (text or "").splitlines() if x.strip()][-4:]):
        if "红" in ln and "章" in ln:
            # Inspect the value part after `：` / `:` so label text `有无红色公章：` never matches `无红色公章`!
            val = re.split(r"[:：]", ln, maxsplit=1)[-1].strip() if re.search(r"[:：]", ln) else ln
            if any(neg in val for neg in ("无红色公章", "无清晰红色公章", "未见红色公章", "无公章")) or val.startswith(("无", "否", "未见")):
                return False
            if any(pos in val for pos in ("有红色公章", "有清晰红色公章", "盖有红色", "红章")) or val.startswith(("有", "是")):
                return True
    return False


class _VisionStoreHolder:
    def __init__(self, store: LocalStore):
        self.store = store


def _is_retryable_http_status(status_code: int) -> bool:
    return status_code in {408, 429} or 500 <= status_code <= 599


def ocr_image_bytes_deepseek_vision(
    raw_image_bytes: bytes,
    *,
    store: LocalStore | None = None,
    timeout: float = 90.0,
    transport: Callable[[str, str, bytes, float], tuple[int, bytes]] | None = None,
    label: str = "proof.png",
    bucket_hint: str = "",
    max_retries: int = STANDALONE_AUDIT_MAX_AUTOMATIC_RETRIES,
) -> dict[str, Any]:
    """Native multimodal vision reader using `deepseek-flash` (`thinking=disabled`, `detail=high`) with SHA-256 disk cache.

    Never invoked automatically as a fallback from `intranet_paddle`; only called when explicitly configured
    (`COMPANY_BID_AUDIT_VISION_ENGINE=deepseek` or `deepseek_vision`). Retries transient transport,
    408/429/5xx HTTP, and malformed-response errors up to `max_retries` times (default 2).
    """
    import base64

    eff_retries = max(0, min(int(max_retries), 2))

    try:
        key = _resolve_deepseek_credential()
    except (ProviderFailure, Exception):
        key = ""
    if not key and transport is None:
        return {
            "status": "unconfigured",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": [],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "DEEPSEEK_VISION_KEY_MISSING",
            "attempts": 0,
            "automatic_retries": 0,
        }

    norm = _normalize_image_to_png(raw_image_bytes)
    if norm is None:
        return {
            "status": "failed",
            "text": "",
            "items": [],
            "avg_score": None,
            "quality_reasons": ["图片格式无法解码"],
            "math_issues": [],
            "cached": False,
            "estimated_cny": 0.0,
            "image_sha256": sha256(raw_image_bytes).hexdigest(),
            "error_code": "IMAGE_DECODE_FAILED",
            "attempts": 0,
            "automatic_retries": 0,
        }
    png_bytes, orig_w, orig_h = norm
    image_sha = sha256(png_bytes).hexdigest()
    model = DEEPSEEK_DIRECT_MODEL
    want_credit_zoom = bucket_hint == "credit" and orig_w >= 1400 and orig_h >= 800

    prompt_kind = (
        "tender"
        if bucket_hint == "tender"
        else ("credit_zoom" if want_credit_zoom else "proof")
    )
    cache_scope = (
        f"{model}|prompt={_DEEPSEEK_VISION_PROMPT_VERSION}|kind={prompt_kind}"
    )
    cache_key = sha256(f"{image_sha}|{cache_scope}".encode("utf-8")).hexdigest()
    cache_path: Path | None = None
    if store is not None:
        if prompt_kind == "tender":
            cache_dir = "standalone-audit-ocr/deepseek-vision-tender"
        elif prompt_kind == "credit_zoom":
            cache_dir = "standalone-audit-ocr/deepseek-vision-credit"
        else:
            cache_dir = "standalone-audit-ocr/deepseek-vision"
        cache_path = store.resolve(f"{cache_dir}/{image_sha[:2]}/{image_sha}.json")
        if cache_path.is_file():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    isinstance(cached, dict)
                    and cached.get("image_sha256") == image_sha
                    and cached.get("cache_key") == cache_key
                    and cached.get("prompt_version") == _DEEPSEEK_VISION_PROMPT_VERSION
                    and cached.get("model") == model
                    and isinstance(cached.get("text"), str)
                ):
                    cached_text, _ = _sanitize_ocr_repetitions(cached["text"])
                    cached_reasons = cached.get("quality_reasons") or []
                    is_loop_stub = len(cached_text) < 180 and any("复读循环" in str(r) for r in cached_reasons)
                    needs_zoom_upgrade = want_credit_zoom and not bool(cached.get("credit_zoom"))
                    if not is_loop_stub and not needs_zoom_upgrade:
                        return {
                            "status": "ok",
                            "text": cached_text,
                            "items": [],
                            "avg_score": None,
                            "quality_reasons": cached_reasons,
                            "math_issues": cached.get("math_issues") or [],
                            "has_red_seal": bool(cached.get("has_red_seal")),
                            "cached": True,
                            "estimated_cny": 0.0,
                            "model": model,
                            "image_sha256": image_sha,
                            "width": orig_w,
                            "height": orig_h,
                            "error_code": None,
                            "attempts": 0,
                            "automatic_retries": 0,
                        }
            except Exception:
                pass

    from .audit_harness_tools import normalize_clockwise_degrees, rotate_and_crop_image

    def _build_vision_payload(img_source_bytes: bytes, *, allow_rotate_cmd: bool) -> bytes:
        blocks: list[dict[str, Any]] = []
        with Image.open(BytesIO(img_source_bytes)) as im:
            rgb = im.convert("RGB")
            jbuf = BytesIO()
            rgb.save(jbuf, format="JPEG", quality=92, optimize=True)
            data_url = "data:image/jpeg;base64," + base64.b64encode(jbuf.getvalue()).decode("ascii")
            blocks.append({"type": "image_url", "image_url": {"url": data_url, "detail": "high"}})
            if want_credit_zoom and allow_rotate_cmd:
                # Attach zoomed center query box crop so tiny 9px browser input text (e.g. Credit China) reads 100% accurately
                w_im, h_im = rgb.size
                crop = rgb.crop((int(w_im * 0.20), int(h_im * 0.28), int(w_im * 0.80), int(h_im * 0.74)))
                cbuf = BytesIO()
                crop.save(cbuf, format="JPEG", quality=94, optimize=True)
                crop_url = "data:image/jpeg;base64," + base64.b64encode(cbuf.getvalue()).decode("ascii")
                blocks.append({"type": "image_url", "image_url": {"url": crop_url, "detail": "high"}})

        base_prompt = _DEEPSEEK_VISION_TENDER_PROMPT if bucket_hint == "tender" else _DEEPSEEK_VISION_PROMPT
        if allow_rotate_cmd:
            prompt_txt = base_prompt
            if want_credit_zoom:
                prompt_txt += "\n（注：第 2 张附图为第 1 张网页截图中央查询条件区域的局部放大特写，请结合精准转录查询输入框中的完整企业名称/个人姓名与证照号。）"
        else:
            prompt_txt = (
                base_prompt.replace(_VISION_ORIENTATION_PREFIX, "", 1)
                + "\n（说明：该页已按你指定的倾斜/旋转角度旋正，请直接完整逐字转录全部文字与表格，不要再输出 ROTATE 指令。）"
            )
        blocks.append({"type": "text", "text": prompt_txt})
        req_body = {
            "model": model,
            "temperature": 0,
            "max_tokens": 4096,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": blocks}],
        }
        return json.dumps(req_body, ensure_ascii=False).encode("utf-8")

    caller = transport or _dashscope_default_transport
    upper = DEEPSEEK_VISION_RESERVATION_USD
    holder = _VisionStoreHolder(store) if store is not None else None
    base_call_id = uuid4().hex
    total_est_cny = 0.0
    total_attempts = 0
    total_retries = 0
    applied_rotate_cw = 0.0
    current_img_bytes = png_bytes
    last_failure: dict[str, Any] = {
        "status": "failed",
        "text": "",
        "items": [],
        "avg_score": None,
        "quality_reasons": [],
        "math_issues": [],
        "cached": False,
        "estimated_cny": 0.0,
        "image_sha256": image_sha,
        "error_code": "DEEPSEEK_VISION_FAILED",
        "attempts": 0,
        "automatic_retries": 0,
    }

    for rot_pass in range(2):
        payload_bytes = _build_vision_payload(current_img_bytes, allow_rotate_cmd=(rot_pass == 0))
        pass_ok = False
        clean_text = ""
        had_loop = False

        for attempt in range(eff_retries + 1):
            total_attempts += 1
            if attempt > 0:
                total_retries += 1
            call_id: str | None = None
            evidence: dict[str, Any] = {}
            state = "transport_unknown"
            amount: Decimal | None = None
            if holder is not None:
                pass_tag = "" if rot_pass == 0 else "_rot"
                call_id = f"{base_call_id}{pass_tag}" if attempt == 0 else f"{base_call_id}{pass_tag}_r{attempt}"
                evidence = {
                    "model": model,
                    "operation": "standalone_audit_vision",
                    "image_sha256": image_sha,
                    "label": label[:80],
                    "rot_pass": rot_pass,
                    "applied_rotate_cw": applied_rotate_cw,
                    "attempt": attempt + 1,
                    "max_automatic_retries": eff_retries,
                    "automatic_retries": attempt,
                }
                try:
                    admit(holder, call_id, "standalone_audit_vision", upper, evidence)
                except ArchiveAssistantError as exc:
                    return {
                        "status": "budget_exceeded",
                        "text": "",
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": [],
                        "math_issues": [],
                        "cached": False,
                        "estimated_cny": round(total_est_cny, 6),
                        "image_sha256": image_sha,
                        "error_code": exc.code,
                        "attempts": total_attempts - 1,
                        "automatic_retries": total_retries,
                    }

            retryable = False
            try:
                try:
                    status_code, resp_bytes = caller(DEEPSEEK_DIRECT_ENDPOINT, key or "test-key", payload_bytes, timeout)
                except Exception as exc:
                    if holder is not None:
                        state = "transport_failed"
                    logger.warning(
                        "Standalone audit DeepSeek vision attempt %d/%d failed (%s): %s",
                        attempt + 1,
                        eff_retries + 1,
                        type(exc).__name__,
                        str(exc)[:160],
                    )
                    last_failure = {
                        "status": "unreachable",
                        "text": "",
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": [],
                        "math_issues": [],
                        "cached": False,
                        "estimated_cny": round(total_est_cny, 6),
                        "image_sha256": image_sha,
                        "error_code": "DEEPSEEK_VISION_UNREACHABLE",
                        "attempts": total_attempts,
                        "automatic_retries": total_retries,
                    }
                    retryable = True
                    continue

                if status_code != 200:
                    if holder is not None:
                        state = "http_error"
                        evidence["http_status"] = status_code
                    last_failure = {
                        "status": "failed",
                        "text": "",
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": [],
                        "math_issues": [],
                        "cached": False,
                        "estimated_cny": round(total_est_cny, 6),
                        "image_sha256": image_sha,
                        "error_code": f"DEEPSEEK_VISION_HTTP_{status_code}",
                        "attempts": total_attempts,
                        "automatic_retries": total_retries,
                    }
                    retryable = _is_retryable_http_status(status_code)
                    if retryable:
                        continue
                    return last_failure

                try:
                    resp_obj = json.loads(resp_bytes.decode("utf-8"))
                    choices = resp_obj.get("choices") or []
                    msg = (choices[0].get("message") or {}) if choices else {}
                    content = msg.get("content")
                    if isinstance(content, list):
                        raw_text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
                    else:
                        raw_text = str(content or "")
                    if key:
                        raw_text = redact_secret(raw_text, key)
                    clean_text, had_loop = _sanitize_ocr_repetitions(_clean_dashscope_ocr_output(raw_text))
                    raw_usage = resp_obj.get("usage")
                    usage = raw_usage if isinstance(raw_usage, dict) else {}
                    cny_info = deepseek_cost_cny(usage, model=model)
                    est_cny = float(cny_info["actual_cost_cny"]) if cny_info is not None else DEEPSEEK_VISION_ESTIMATED_CNY_PER_PAGE
                    total_est_cny += est_cny
                    if holder is not None and isinstance(raw_usage, dict):
                        evidence["usage"] = raw_usage
                        if cny_info is not None:
                            evidence["actual_cost_cny"] = str(cny_info["actual_cost_cny"])
                        actual = model_cost(raw_usage)
                        if actual is not None and actual <= upper * Decimal("3"):
                            amount = actual
                    state = "completed"
                    pass_ok = True
                except Exception:
                    state = "response_invalid"
                    last_failure = {
                        "status": "failed",
                        "text": "",
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": [],
                        "math_issues": [],
                        "cached": False,
                        "estimated_cny": round(total_est_cny, 6),
                        "image_sha256": image_sha,
                        "error_code": "DEEPSEEK_VISION_RESPONSE_INVALID",
                        "attempts": total_attempts,
                        "automatic_retries": total_retries,
                    }
                    retryable = True
                    continue
            finally:
                if holder is not None and call_id is not None:
                    try:
                        finish(holder, call_id, state, amount, evidence)
                    except Exception:
                        logger.warning("Failed to finalize standalone audit vision ledger entry", exc_info=True)
                if retryable and attempt < eff_retries and transport is None:
                    time.sleep(0.5 * (2 ** attempt))

            if pass_ok:
                break

        if not pass_ok:
            return last_failure

        # On Pass 0, check if the vision model requested arbitrary-angle deskew/rotation (`ROTATE:<angle>`)
        if rot_pass == 0:
            m_rot = _VISION_ROTATE_CMD_RE.match(clean_text.strip())
            if m_rot:
                deg_req = normalize_clockwise_degrees(float(m_rot.group(1)))
                if deg_req >= 5.0 and abs(deg_req - 360.0) >= 5.0:
                    try:
                        rotated_bytes, rot_info = rotate_and_crop_image(png_bytes, rotate=deg_req)
                        current_img_bytes = rotated_bytes
                        applied_rotate_cw = float(rot_info.get("applied_rotate_cw") or deg_req)
                        logger.info(
                            "Tier-1 vision deskew/rotate applied (%s): rotate_cw=%.1f°",
                            label[:60],
                            applied_rotate_cw,
                        )
                        continue
                    except Exception:
                        logger.warning("Tier-1 vision rotation failed for %s", label[:60], exc_info=True)

        has_red_seal = _parse_vision_red_seal_flag(clean_text)
        quality = analyze_intranet_page_quality(
            document_id=image_sha[:12],
            filename=label,
            page_no=1,
            text=clean_text,
            items=[],
            has_red_seal=has_red_seal,
            page_tier="core",
        )
        q_reasons = list(quality.get("reasons") or [])
        if had_loop:
            q_reasons.append("检测到多模态转录复读循环已自动截断，请目视复核原图")
        result = {
            "status": "ok",
            "text": clean_text,
            "items": [],
            "avg_score": None,
            "quality_reasons": q_reasons,
            "math_issues": quality.get("math_issues") or [],
            "has_red_seal": has_red_seal,
            "applied_rotate_cw": applied_rotate_cw,
            "cached": False,
            "estimated_cny": round(total_est_cny, 6),
            "model": model,
            "image_sha256": image_sha,
            "width": orig_w,
            "height": orig_h,
            "error_code": None,
            "attempts": total_attempts,
            "automatic_retries": total_retries,
        }
        if cache_path is not None and not (had_loop and len(clean_text) < 180):
            try:
                atomic_json(
                    cache_path,
                    {
                        "image_sha256": image_sha,
                        "cache_key": cache_key,
                        "prompt_version": _DEEPSEEK_VISION_PROMPT_VERSION,
                        "bucket_hint": bucket_hint,
                        "model": model,
                        "text": clean_text,
                        "has_red_seal": has_red_seal,
                        "applied_rotate_cw": applied_rotate_cw,
                        "credit_zoom": want_credit_zoom,
                        "quality_reasons": result["quality_reasons"],
                        "math_issues": result["math_issues"],
                    },
                )
            except Exception:
                pass
        return result

    return last_failure


def prune_ocr_cache(
    store: LocalStore | None,
    *,
    max_bytes: int | None = None,
    max_files: int | None = None,
) -> dict[str, int]:
    """Bound the standalone audit OCR disk cache by evicting oldest `.json` files first."""
    empty = {"removed_files": 0, "removed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    if store is None:
        return empty
    root = store.resolve("standalone-audit-ocr")
    if not root.is_dir():
        return empty

    if max_bytes is not None:
        eff_max_bytes = max(0, int(max_bytes))
    else:
        raw_mb = os.environ.get("COMPANY_BID_OCR_CACHE_MAX_MB")
        try:
            mb = int(raw_mb) if raw_mb is not None else 1024
        except (TypeError, ValueError):
            mb = 1024
        eff_max_bytes = max(1, mb) * 1024 * 1024

    if max_files is not None:
        eff_max_files = max(0, int(max_files))
    else:
        raw_files = os.environ.get("COMPANY_BID_OCR_CACHE_MAX_FILES")
        try:
            files_limit = int(raw_files) if raw_files is not None else 20000
        except (TypeError, ValueError):
            files_limit = 20000
        eff_max_files = max(10, files_limit)

    entries: list[tuple[float, int, Path]] = []
    total_bytes = 0
    for path in root.rglob("*.json"):
        try:
            if not path.is_file():
                continue
            st = path.stat()
        except OSError:
            continue
        size = int(st.st_size)
        entries.append((float(st.st_mtime), size, path))
        total_bytes += size
    entries.sort(key=lambda item: (item[0], str(item[2])))
    remaining_files = len(entries)
    remaining_bytes = total_bytes
    if remaining_bytes <= eff_max_bytes and remaining_files <= eff_max_files:
        return {
            "removed_files": 0,
            "removed_bytes": 0,
            "remaining_files": remaining_files,
            "remaining_bytes": remaining_bytes,
        }

    target_bytes = max(0, int(eff_max_bytes * 0.9))
    target_files = eff_max_files if eff_max_files < 10 else int(eff_max_files * 0.9)
    removed_files = 0
    removed_bytes = 0
    for _mtime, size, path in entries:
        if remaining_bytes <= target_bytes and remaining_files <= target_files:
            break
        try:
            path.unlink()
        except OSError:
            continue
        removed_files += 1
        removed_bytes += size
        remaining_files -= 1
        remaining_bytes = max(0, remaining_bytes - size)
    return {
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "remaining_files": remaining_files,
        "remaining_bytes": remaining_bytes,
    }


# ---------------------------------------------------------------------------
# 1. Tender Audit Criteria Extraction (works on DOCX & text/scanned PDF)
# ---------------------------------------------------------------------------

def _lenient_extract_xlsx_xml(raw_bytes: bytes) -> tuple[str, int]:
    """Lenient pure-XML fallback extractor for `.xlsx` / `.xlsm` (ignores macros, styles, XFD merges)."""
    import zipfile
    from lxml import etree

    if raw_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("Excel 文件已加密或为旧版 .xls 二进制格式，请取消密码或另存为 .xlsx 后重试。")
    try:
        zin = zipfile.ZipFile(BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Excel 文件结构损坏或不是有效的 .xlsx/.xlsm 文件。") from exc

    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
    with zin:
        names = set(zin.namelist())
        # 1. Shared strings table (optional)
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            try:
                ss_root = etree.fromstring(zin.read("xl/sharedStrings.xml"), parser=parser)
                for si in ss_root.xpath("./*[local-name()='si']"):
                    txt = "".join(si.xpath(".//*[local-name()='t']/text()"))
                    shared_strings.append(re.sub(r"\s+", " ", txt).strip())
            except Exception:
                pass

        # 2. Resolve sheet order & human names from workbook.xml + rels
        sheet_entries: list[tuple[str, str]] = []
        try:
            if "xl/workbook.xml" in names:
                wb_root = etree.fromstring(zin.read("xl/workbook.xml"), parser=parser)
                rel_map: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rels_root = etree.fromstring(zin.read("xl/_rels/workbook.xml.rels"), parser=parser)
                    for rel in rels_root:
                        rid = rel.get("Id") or ""
                        tgt = (rel.get("Target") or "").lstrip("/")
                        if rid and tgt:
                            rel_map[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
                for sh in wb_root.xpath(".//*[local-name()='sheet']"):
                    sname = (sh.get("name") or "Sheet").strip()
                    rid = ""
                    for ak, av in sh.attrib.items():
                        if ak.endswith("}id") or ak == "r:id":
                            rid = av
                            break
                    target = rel_map.get(rid, "")
                    if target in names:
                        sheet_entries.append((sname, target))
        except Exception:
            sheet_entries = []

        if not sheet_entries:
            ws_files = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            sheet_entries = [(f"Sheet{i}", wf) for i, wf in enumerate(ws_files, 1)]
        if not sheet_entries:
            raise ValueError("Excel 文件不含任何可读取的工作表。")

        parts: list[str] = []
        for sname, spath in sheet_entries[:40]:
            parts.append(f"[工作表：{sname}]")
            try:
                ws_root = etree.fromstring(zin.read(spath), parser=parser)
            except Exception:
                continue
            sheet_lines: list[str] = []
            for row in ws_root.xpath(".//*[local-name()='sheetData']/*[local-name()='row']"):
                vals: list[str] = []
                for c in row.xpath("./*[local-name()='c']"):
                    ctype = (c.get("t") or "").strip()
                    val_str = ""
                    if ctype == "s":
                        v_nodes = c.xpath("./*[local-name()='v']/text()")
                        if v_nodes:
                            try:
                                idx = int(v_nodes[0].strip())
                                if 0 <= idx < len(shared_strings):
                                    val_str = shared_strings[idx]
                            except ValueError:
                                val_str = v_nodes[0].strip()
                    elif ctype == "inlineStr":
                        val_str = "".join(c.xpath("./*[local-name()='is']//*[local-name()='t']/text()"))
                    else:
                        v_nodes = c.xpath("./*[local-name()='v']/text()")
                        val_str = v_nodes[0] if v_nodes else ""
                    val_str = re.sub(r"\s+", " ", val_str).strip()
                    if val_str:
                        vals.append(val_str)
                if vals:
                    sheet_lines.append(" | ".join(vals))
            if len(sheet_lines) <= 2400:
                parts.extend(sheet_lines)
            else:
                omitted = len(sheet_lines) - 1800
                parts.extend(sheet_lines[:1400])
                parts.append(
                    f"...[工作表「{sname}」共 {len(sheet_lines)} 行，超长保留首 1400 行与尾 400 行，"
                    f"已省略中间 {omitted} 行，请对照原始 Excel 核对]..."
                )
                parts.extend(sheet_lines[-400:])
        return "\n".join(parts), len(sheet_entries)


def _read_xlsx_bytes_text(raw_bytes: bytes) -> tuple[str, int]:
    """Read sheet names & cell text from a native XLSX/XLSM attachment (strict first, lenient XML fallback)."""
    import tempfile
    from ..tender_xlsx import read_workbook

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tf:
            tf.write(raw_bytes)
            tmp_path = Path(tf.name)
        sheets = read_workbook(tmp_path, materialize=True)
    except Exception:
        return _lenient_extract_xlsx_xml(raw_bytes)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    parts: list[str] = []
    for sheet in sheets:
        sname = str(sheet.get("name") or "Sheet")
        parts.append(f"[工作表：{sname}]")
        sheet_lines: list[str] = []
        for row in (sheet.get("rows") or []):
            vals = [
                re.sub(r"\s+", " ", str(c.get("value") or "")).strip()
                for c in (row.get("cells") or [])
            ]
            non_empty = [v for v in vals if v]
            if non_empty:
                sheet_lines.append(" | ".join(non_empty))
        # Fit-first up to 2400 non-empty rows per sheet; if truly massive, preserve head+tail (totals!) with explicit sentinel
        if len(sheet_lines) <= 2400:
            parts.extend(sheet_lines)
        else:
            omitted = len(sheet_lines) - 1800
            parts.extend(sheet_lines[:1400])
            parts.append(
                f"...[工作表「{sname}」共 {len(sheet_lines)} 行，超长保留首 1400 行与尾 400 行，"
                f"已省略中间 {omitted} 行，请对照原始 Excel 核对]..."
            )
            parts.extend(sheet_lines[-400:])
    return "\n".join(parts), len(sheets)


def _extract_docx_natural_order_text(tender_bytes: bytes) -> str:
    """Extract DOCX paragraphs and tables in exact document order (with lenient XML fallback)."""
    import zipfile
    from docx.oxml.ns import qn
    from lxml import etree

    try:
        doc = Document(BytesIO(tender_bytes))
        para_map = {p._p: p for p in doc.paragraphs}
        tbl_map = {t._tbl: t for t in doc.tables}
        parts: list[str] = []
        for child in doc.element.body:
            if child.tag == qn("w:p"):
                p = para_map.get(child)
                txt = re.sub(r"\s+", " ", (p.text if p is not None else "".join(child.itertext()))).strip()
                if txt:
                    parts.append(txt)
            elif child.tag == qn("w:tbl"):
                tbl = tbl_map.get(child)
                if tbl is not None:
                    for row in tbl.rows:
                        dedup: list[str] = []
                        for c in row.cells:
                            v = re.sub(r"\s+", " ", c.text).strip()
                            if v and (not dedup or v != dedup[-1]):
                                dedup.append(v)
                        if dedup:
                            parts.append(" | ".join(dedup))
        if parts:
            return "\n".join(parts)
    except Exception:
        pass

    # Lenient pure-XML fallback for quirky WPS/Word OOXML files
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
    with zipfile.ZipFile(BytesIO(tender_bytes), "r") as zin:
        if "word/document.xml" not in zin.namelist():
            raise ValueError("Word 文件缺少正文结构（word/document.xml）")
        root = etree.fromstring(zin.read("word/document.xml"), parser=parser)
        body = root.xpath(".//*[local-name()='body']")
        if not body:
            return ""
        parts = []
        for child in body[0]:
            lname = child.tag.split("}")[-1]
            if lname == "p":
                txt = re.sub(r"\s+", " ", "".join(child.xpath(".//*[local-name()='t']/text()"))).strip()
                if txt:
                    parts.append(txt)
            elif lname == "tbl":
                for tr in child.xpath("./*[local-name()='tr']"):
                    dedup = []
                    for tc in tr.xpath("./*[local-name()='tc']"):
                        v = re.sub(r"\s+", " ", "".join(tc.xpath(".//*[local-name()='t']/text()"))).strip()
                        if v and (not dedup or v != dedup[-1]):
                            dedup.append(v)
                    if dedup:
                        parts.append(" | ".join(dedup))
        return "\n".join(parts)


_TENDER_MARKER_RE = re.compile(r"\[招标(?:第\s*\d+\s*页|主文件|附件)[^\]]*\]")
_TENDER_PAGE_EXPR_RES = (
    re.compile(r"第\s*[0-9０-９一二三四五六七八九十百零〇]+\s*页(?:\s*[/／]?\s*共\s*[0-9０-９]+\s*页)?"),
    re.compile(r"共\s*[0-9０-９]+\s*页"),
    re.compile(r"(?:页码|页数)\s*[:：]?\s*[0-9０-９]+(?:\s*[/／]\s*[0-9０-９]+)?"),
    re.compile(r"(?:页码|页数)"),
    re.compile(r"(?<![A-Za-z])Page\s*\d+(?:\s*(?:of|/)\s*\d+)?(?![A-Za-z])", re.IGNORECASE),
    re.compile(r"(?<![0-9A-Za-z])\d{1,4}\s*[/／]\s*\d{1,4}(?![0-9A-Za-z])"),
    re.compile(r"(?<![0-9A-Za-z])\d{1,4}(?![0-9A-Za-z])"),
)


def _tender_ocr_has_readable(text: str) -> bool:
    cleaned = _TENDER_MARKER_RE.sub("", text or "")
    for pattern in _TENDER_PAGE_EXPR_RES:
        cleaned = pattern.sub("", cleaned)
    return bool(re.search(r"[0-9A-Za-z\u4e00-\u9fff]", cleaned))


def _page_has_embedded_images(page: Any) -> bool:
    try:
        try:
            images = page.images
        except Exception:
            return True
        if images is not None and len(images) > 0:
            return True
        resources = page.get("/Resources")
        if resources is not None and hasattr(resources, "get_object"):
            resources = resources.get_object()
        xobjs = resources.get("/XObject") if resources else None
        if xobjs is not None:
            if hasattr(xobjs, "get_object"):
                xobjs = xobjs.get_object()
            for _, ref in xobjs.items():
                obj = ref.get_object() if hasattr(ref, "get_object") else ref
                if obj.get("/Subtype") == "/Image":
                    return True
        return False
    except Exception:
        return True


def _read_tender_text(
    tender_bytes: bytes,
    filename: str,
    *,
    store: LocalStore | None = None,
    run_ocr: bool = True,
    max_ocr_pages: int = DEFAULT_MAX_TENDER_OCR_PAGES,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    on_ocr_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[str, dict[str, Any]]:
    lower = (filename or "").lower()
    if lower.endswith((".xlsx", ".xlsm")):
        text, sheet_cnt = _read_xlsx_bytes_text(tender_bytes)
        return text, {"format": "xlsx", "pages": sheet_cnt, "ocr_pages": 0, "ocr_status": "not_needed"}
    if lower.endswith(".txt"):
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = tender_bytes.decode(enc)
                return text, {"format": "txt", "pages": 1, "ocr_pages": 0, "ocr_status": "not_needed"}
            except UnicodeDecodeError:
                continue
        return tender_bytes.decode("utf-8", errors="ignore"), {"format": "txt", "pages": 1, "ocr_pages": 0, "ocr_status": "not_needed"}

    is_pdf = lower.endswith(".pdf") or (not lower.endswith(".docx") and b"%PDF-" in tender_bytes[:1024])
    meta: dict[str, Any] = {
        "format": "pdf" if is_pdf else "docx",
        "pages": 0,
        "ocr_pages": 0,
        "ocr_attempted_pages": 0,
        "ocr_status": "not_needed",
    }

    if not is_pdf:
        return _extract_docx_natural_order_text(tender_bytes), meta

    reader = PdfReader(BytesIO(tender_bytes))
    total_pages = len(reader.pages)
    meta["pages"] = total_pages
    page_texts: list[str] = []
    scanned_indices: list[int] = []
    for idx, page in enumerate(reader.pages):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        page_texts.append(txt)
        if not _tender_ocr_has_readable(txt):
            scanned_indices.append(idx)
        elif len(re.sub(r"\s+", "", txt)) < 40 and _page_has_embedded_images(page):
            scanned_indices.append(idx)

    meta["ocr_unread_pages"] = [i + 1 for i in scanned_indices]
    meta["ocr_failures"] = []

    # If the tender PDF has any scanned/unreadable pages and OCR is enabled, OCR within budget.
    # Even a handful of scanned pages in a mostly native PDF must be attempted; prioritize pages by
    # keyword/neighboring context (avoid covers/TOC consuming the budget), then fill in page order.
    _ocr_priority_re = re.compile(
        r"投标截止|截止时间|开标|最高限价|最高控制价|招标控制价|控制价|预算金额|采购预算|"
        r"资格|资质|业绩|评分|评标|保证金|项目名称|项目编号|招标编号|采购编号|"
        r"技术要求|合同|工期|社保|信用|人员|项目经理|施工|服务|货物"
    )
    _ocr_cover_toc_re = re.compile(r"目\s*录|封面|投标文件封面")
    should_ocr = bool(run_ocr and max_ocr_pages > 0 and scanned_indices)
    ocr_ok_pages: set[int] = set()
    if not should_ocr:
        if scanned_indices:
            meta["ocr_reason"] = "ocr_disabled"
        else:
            meta["ocr_reason"] = "text_readable"
    else:
        cfg_engine = configured_archive_ocr_engine() if ocr_transport is None else "intranet_paddle"
        use_deepseek_vision = cfg_engine in {"deepseek", "deepseek_vision"}
        use_ds = cfg_engine == "dashscope"
        url = intranet_ocr_url()
        dsv_ready = use_deepseek_vision and bool(deepseek_vision_status().get("ok"))
        ds_ready = use_ds and bool(dashscope_ocr_status().get("ok"))
        if dsv_ready or ds_ready or (not use_deepseek_vision and not use_ds and (url or ocr_transport is not None)):
            meta["ocr_status"] = "attempted"
            meta["ocr_engine"] = "deepseek" if dsv_ready else ("dashscope" if ds_ready else "intranet_paddle")
            eng_lbl = "DeepSeek 看图" if dsv_ready else ("百炼 OCR" if ds_ready else "内网 GPU OCR")

            def _ocr_page_priority(p_idx: int) -> int:
                own = page_texts[p_idx] or ""
                context_parts = [own]
                if p_idx > 0:
                    context_parts.append(page_texts[p_idx - 1] or "")
                if p_idx + 1 < total_pages:
                    context_parts.append(page_texts[p_idx + 1] or "")
                context_blob = "\n".join(context_parts)
                hits = len(_ocr_priority_re.findall(context_blob))
                score = hits * 2
                if own and _ocr_cover_toc_re.search(own):
                    score -= 5
                if p_idx == 0 and not _ocr_priority_re.search(context_blob):
                    score -= 1
                return score

            prioritized = sorted(scanned_indices, key=lambda i: (-_ocr_page_priority(i), i))
            target_pages = sorted(prioritized[:max_ocr_pages])
            meta["ocr_target_pages"] = [p + 1 for p in target_pages]
            unread_pages = set(meta["ocr_unread_pages"])
            for p_num in sorted(unread_pages - set(meta["ocr_target_pages"])):
                meta["ocr_failures"].append({
                    "page": p_num,
                    "status": "skipped",
                    "error_code": "OCR_BUDGET_EXHAUSTED",
                    "reason": "超出 OCR 页数预算，未识别",
                })
            pdf_doc = pdfium.PdfDocument(tender_bytes)
            failures = 0
            try:
                for ocr_i, p_idx in enumerate(target_pages, 1):
                    if failures >= 2:
                        meta["ocr_status"] = "unreachable"
                        meta["ocr_reason"] = "consecutive_unreachable"
                        for rem_idx in target_pages[ocr_i - 1:]:
                            meta["ocr_failures"].append({
                                "page": rem_idx + 1,
                                "status": "unreachable",
                                "error_code": "OCR_ABORTED_UNREACHABLE",
                                "reason": "连续 OCR 服务不可达，停止后续页识别",
                            })
                        break
                    if on_ocr_progress is not None:
                        on_ocr_progress(ocr_i, len(target_pages), eng_lbl)
                    page_obj = pdf_doc[p_idx]
                    pil = page_obj.render(scale=2.0).to_pil()
                    buf = BytesIO()
                    pil.save(buf, format="PNG")
                    meta["ocr_attempted_pages"] += 1
                    if dsv_ready:
                        res = ocr_image_bytes_deepseek_vision(
                            buf.getvalue(),
                            store=store,
                            label=f"tender_p{p_idx + 1}.png",
                            bucket_hint="tender",
                        )
                    elif ds_ready:
                        res = ocr_image_bytes_dashscope(
                            buf.getvalue(),
                            store=store,
                            label=f"tender_p{p_idx + 1}.png",
                        )
                    else:
                        res = ocr_image_bytes_intranet(
                            buf.getvalue(),
                            store=store,
                            base_url=url if url else None,
                            transport=ocr_transport,
                            label=f"tender_p{p_idx + 1}.png",
                        )
                    res_text = str(res.get("text") or "")
                    if res["status"] == "ok" and _tender_ocr_has_readable(res_text):
                        page_texts[p_idx] = res_text
                        meta["ocr_pages"] += 1
                        unread_pages.discard(p_idx + 1)
                        ocr_ok_pages.add(p_idx)
                    elif res["status"] == "unreachable":
                        failures += 1
                        meta["ocr_failures"].append({
                            "page": p_idx + 1,
                            "status": "unreachable",
                            "error_code": str(res.get("error_code") or "OCR_UNREACHABLE"),
                            "reason": "OCR 服务不可达",
                        })
                    elif res["status"] == "ok":
                        meta["ocr_failures"].append({
                            "page": p_idx + 1,
                            "status": "empty",
                            "error_code": "OCR_EMPTY_TEXT",
                            "reason": "OCR 返回空文或仅含分隔符",
                        })
                    else:
                        meta["ocr_failures"].append({
                            "page": p_idx + 1,
                            "status": str(res.get("status") or "failed"),
                            "error_code": str(res.get("error_code") or "OCR_FAILED"),
                            "reason": "OCR 识别失败",
                        })
            finally:
                pdf_doc.close()
            meta["ocr_unread_pages"] = sorted(unread_pages)
            if meta["ocr_status"] == "attempted":
                if meta["ocr_pages"] > 0 and not unread_pages:
                    meta["ocr_status"] = "ok"
                elif meta["ocr_pages"] > 0:
                    meta["ocr_status"] = "partial"
                    meta["ocr_reason"] = "ocr_partial_unread"
                else:
                    meta["ocr_reason"] = "ocr_no_readable_text"
        else:
            meta["ocr_status"] = "unconfigured"
            meta["ocr_reason"] = "ocr_engine_unconfigured"
    if meta["ocr_failures"]:
        meta["ocr_failed_pages"] = sorted({int(f["page"]) for f in meta["ocr_failures"]})

    combined = "\n".join(
        f"[招标第{i + 1}页]\n{t.strip()}"
        for i, t in enumerate(page_texts)
        if t.strip() and _tender_ocr_has_readable(t)
    )
    return combined, meta


def _parse_relative_since_date(text: str, ref_date: date) -> tuple[date | None, str]:
    norm = _norm(text)
    m_abs = re.search(
        r"(?:自|从)?(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]?\s*(\d{1,2})?\s*日?\s*(?:至|起|以来|至今)",
        norm,
    )
    if m_abs:
        y = int(m_abs.group(1))
        mo = int(m_abs.group(2))
        d = int(m_abs.group(3)) if m_abs.group(3) else 1
        dt = _safe_date(y, mo, d)
        if dt:
            return dt, m_abs.group(0)
    m_year_only = re.search(r"(?:自|从)?(20\d{2})\s*年\s*(?:1\s*月\s*1\s*日)?\s*(?:以来|至今|起)", norm)
    if m_year_only:
        dt = _safe_date(int(m_year_only.group(1)), 1, 1)
        if dt:
            return dt, m_year_only.group(0)
    m_rel = re.search(r"近\s*([一二三四五六七八九十1-9])\s*年", norm)
    if m_rel:
        cn_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        raw = m_rel.group(1)
        years = cn_map.get(raw) or int(raw)
        try:
            # Exact calendar-year rollback keeps May 31 etc.; only Feb 29 clamps in non-leap years.
            dt = ref_date.replace(year=ref_date.year - years)
        except ValueError:
            target_year = ref_date.year - years
            if ref_date.month == 2 and ref_date.day == 29:
                dt = date(target_year, 2, 28)
            else:
                dt = date(target_year, 1, 1)
        return dt, f"近{years}年（推算起算日 {dt.isoformat()}）"
    return None, ""


_ADDENDUM_NAME_RE = re.compile(
    r"答疑|补遗|澄清|更正|变更|补充通知|addendum|clarification|amendment|supplement|corrigendum",
    re.I,
)
_ADDENDUM_BODY_RE = re.compile(r"澄清补遗|补遗第|澄清第|答疑纪要|更正公告|变更通知|补充通知")

_TIME_HHMM_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*(?:[:：]|时|点)\s*([0-5]\d)(?:\s*分)?(?!\d)")


def _normalize_bid_deadline_time(raw: Any) -> str | None:
    """Normalize an explicitly stated HH:MM deadline time; never invent missing minutes."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or len(s) > 60:
        return None
    m = _TIME_HHMM_RE.search(s)
    if not m:
        return None
    prefix = s[:m.start()]
    if re.search(r"保证金|保函|评标", prefix):
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    if any(k in prefix for k in ("下午", "晚上")) and hour < 12:
        hour += 12
    if hour > 23:
        return None
    return f"{hour:02d}:{minute:02d}"


def _explicit_time_after_date(text: str, pos: int) -> str | None:
    """Read HH:MM only when attached to the same date expression (no cross-line guessing)."""
    line_end = text.find("\n", pos)
    hard_end = pos + 40 if line_end < 0 else min(pos + 40, line_end)
    tail = text[pos:hard_end]
    m_t = _TIME_HHMM_RE.search(tail)
    if not m_t:
        return None
    between = tail[:m_t.start()]
    if len(between) > 16:
        return None
    if re.search(r"保证金|保函|截止|开标|评标|递交|响应|投标|时间|日期|[；;。：:]", between):
        return None
    return _normalize_bid_deadline_time(tail)


_DEADLINE_EXCLUDE_RE = re.compile(
    r"保证金|保函|发售|发放|获取(?:招标|采购|询比)?文件|下载(?:招标|采购|询比)?文件|报名|答疑|质疑|异议|澄清|踏勘|公示"
)


def _extract_deadline_parts(text: str, limit: int | None = None) -> tuple[date | None, str | None]:
    """Extract bid/submission deadline date and optional attached HH:MM; skip bond/other non-bid deadlines."""
    segment = text[:limit] if limit is not None else text
    fallback: tuple[date, str | None] | None = None
    for m in _DEADLINE_RE.finditer(segment):
        line_start = segment.rfind("\n", 0, m.start()) + 1
        # Only inspect the immediate clause before the keyword so an earlier unrelated clause
        # (e.g. 获取招标文件时间...) does not suppress a genuine bid deadline later on the same line.
        clause_prefix = re.split(r"[，,。；;\n]", segment[line_start:m.start()])[-1]
        if _DEADLINE_EXCLUDE_RE.search(clause_prefix + " " + m.group(0)):
            continue
        dt = _safe_date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
        if dt is None:
            continue
        parts = (dt, _explicit_time_after_date(segment, m.end()))
        kw = m.group("kw") or ""
        if any(
            k in kw
            for k in (
                "投标截止",
                "投标文件截止",
                "投标文件递交截止",
                "提交投标文件截止",
                "响应文件递交截止",
                "响应文件提交截止",
                "递交截止",
            )
        ):
            return parts
        if fallback is None:
            fallback = parts
    if fallback is not None:
        return fallback
    return None, None


def _decimal_amount_to_ceiling_pair(v: Decimal, unit: str) -> tuple[float, float] | None:
    if v <= 0:
        return None
    if unit in ("万元", "万"):
        yuan = v * Decimal(10_000)
        wan = v
    elif unit in ("亿元", "亿"):
        yuan = v * Decimal(100_000_000)
        wan = v * Decimal(10_000)
    else:
        yuan = v
        wan = v / Decimal(10_000)
    if yuan <= 0:
        return None
    return (
        float(yuan.quantize(Decimal("0.01"))),
        float(wan.quantize(Decimal("0.000001"))),
    )


def _ceiling_match_to_pair(m: re.Match[str]) -> tuple[float, float] | None:
    try:
        v = Decimal(m.group("num").replace(",", ""))
    except InvalidOperation:
        return None
    if v <= 0:
        return None
    prefix = m.group(0)[: m.start("num") - m.start(0)]
    unit = m.group("unit") or ""
    yuan_marker = m.group("yuan") or ""
    if not unit and not yuan_marker:
        if "万元" in prefix:
            unit = "万元"
        elif "亿元" in prefix:
            unit = "亿元"
        elif "元" in prefix:
            unit = "元"
        else:
            # Bare number without unit: accept only clearly monetary formatting (avoid list ordinals / dates).
            num_raw = m.group("num")
            tail_char = m.string[m.end(): m.end() + 1] if m.end() < len(m.string) else ""
            if tail_char in "年月日%％.、":
                return None
            if "," not in num_raw and "." not in num_raw and len(num_raw) < 3:
                return None
            unit = "元"
    return _decimal_amount_to_ceiling_pair(v, unit)


def _extract_ceiling_from_text(norm_text: str) -> tuple[float | None, float | None]:
    segment = (norm_text or "")[:80_000]
    # Tier 1 (explicit ceiling/control price) always wins over Tier 2 (budget fallback), even if later in text.
    for pattern in (_CEILING_TIER1_RE, _CEILING_TIER2_RE):
        for m in pattern.finditer(segment):
            pair = _ceiling_match_to_pair(m)
            if pair is not None:
                return pair
    return None, None


_ADDENDUM_TRANSITION_RE = re.compile(
    r"现更正为|现调整为|现变更为|现修改为|延期更正为|更正为|调整为|变更为|修改为|延期至|延期为|顺延至|推迟至"
)
_AMOUNT_WITH_UNIT_RE = re.compile(
    r"(?:人民币\s*)?[￥¥]?\s*(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,6})?|\d+(?:\.\d{1,6})?)\s*"
    r"(?P<unit>亿元|亿|万元|万|元)"
)


def _extract_amount_pair_from_clause(clause: str) -> tuple[float, float] | None:
    cy, cw = _extract_ceiling_from_text(clause)
    if cw is not None and cy is not None:
        return cy, cw
    for m in _AMOUNT_WITH_UNIT_RE.finditer(clause):
        try:
            v = Decimal(m.group("num").replace(",", ""))
        except InvalidOperation:
            continue
        pair = _decimal_amount_to_ceiling_pair(v, m.group("unit") or "元")
        if pair is not None:
            return pair
    return None


def _extract_deadline_from_clause(clause: str) -> tuple[date | None, str | None]:
    dt, tm = _extract_deadline_parts(clause, 500)
    if dt is not None:
        return dt, tm
    m_date = _DATE_YMD_RE.search(clause)
    if m_date:
        dt = _safe_date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
        if dt is not None:
            return dt, _explicit_time_after_date(clause, m_date.end())
    return None, None


def _split_addendum_transition_clauses(text: str) -> list[str]:
    clauses: list[str] = []
    for m in _ADDENDUM_TRANSITION_RE.finditer(text):
        tail = text[m.end(): m.end() + 160]
        cut = re.search(r"[\n。；;，,]", tail)
        piece = tail[: cut.start()] if cut else tail
        piece = piece.strip(" ：:、")
        if piece:
            clauses.append(piece)
    return clauses


def _extract_addendum_ceiling_and_deadline(
    add_norm: str,
) -> tuple[float | None, float | None, date | None, str | None]:
    """Return (ceiling_yuan, ceiling_wan, deadline_date, deadline_time) amended by a correction/addendum notice.

    Values after correction transition words (e.g. 现更正为/延期至) take precedence over original values quoted before them.
    """
    text = _norm(add_norm or "")
    new_ceiling: tuple[float, float] | None = None
    new_deadline: tuple[date, str | None] | None = None
    for clause in _split_addendum_transition_clauses(text):
        if new_ceiling is None:
            new_ceiling = _extract_amount_pair_from_clause(clause)
        if new_deadline is None:
            dt, tm = _extract_deadline_from_clause(clause)
            if dt is not None:
                new_deadline = (dt, tm)
        if new_ceiling is not None and new_deadline is not None:
            break
    if new_ceiling is None:
        cy, cw = _extract_ceiling_from_text(text)
        if cw is not None and cy is not None:
            new_ceiling = (cy, cw)
    if new_deadline is None:
        dt, tm = _extract_deadline_parts(text, 80_000)
        if dt is not None:
            new_deadline = (dt, tm)
    cy_out, cw_out = new_ceiling if new_ceiling is not None else (None, None)
    dt_out, tm_out = new_deadline if new_deadline is not None else (None, None)
    return cy_out, cw_out, dt_out, tm_out


def _parse_small_cn_number(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        try:
            return int(s)
        except ValueError:
            return None
    digits = {
        "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    }
    total = 0
    current = 0
    for ch in s:
        if ch in digits:
            current = digits[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    total += current
    return total if total > 0 else None


def _extract_addendum_seq(fname: str, text: str) -> int | None:
    probe = _norm(f"{Path(fname or '').stem} {text[:500]}")
    patterns = (
        r"第\s*([一二三四五六七八九十百零两0-9]+)\s*(?:号|次)",
        r"(?:补遗|更正|澄清|答疑)(?:文件|通知|公告)?\s*第?\s*([一二三四五六七八九十百零两0-9]+)\s*(?=[号次（(]|$|[\s_\-])",
    )
    for pat in patterns:
        m = re.search(pat, probe)
        if m:
            n = _parse_small_cn_number(m.group(1))
            if n is not None:
                return n
    return None


def _extract_addendum_issue_date(norm_text: str) -> date | None:
    segment = (norm_text or "")[:20_000]
    m = _ANNOUNCE_DATE_RE.search(segment)
    if not m:
        m = re.search(
            r"(?:发文日期|成文日期|更正日期|补遗日期|发布日期|发布时间)\s*[:：]?\s*"
            r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})",
            segment,
        )
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


_LOT_LABEL_RE = re.compile(
    r"(?P<full>第\s*[一二三四五六七八九十百零两0-9]+\s*(?:标段|合同包|包))"
    r"|(?P<kind>标段|合同包)\s*(?P<num>[一二三四五六七八九十百零两0-9]+)"
)


_MULTI_LOT_DECL_RE = re.compile(
    r"(?:"
    r"(?:共分|分为|划分|分成)\s*(?:[2-9]|\d{2,}|[二两三四五六七八九十]+)\s*个?(?:标段|包|合同包|分包)"
    r"|第?\s*1\s*[-~～至]\s*(?:[2-9]|\d{2,})\s*(?:标段|包|合同包)"
    r"|包号[^\n]{0,40}(?:包预算金额|包最高限价)"
    r")"
)


def _extract_lot_ceilings(norm_text: str) -> list[dict[str, Any]]:
    text = (norm_text or "")[:120_000]
    matches = list(_LOT_LABEL_RE.finditer(text))
    if not matches:
        return []
    found: dict[str, dict[str, Any]] = {}
    for m_i, m in enumerate(matches):
        raw_full = re.sub(r"\s+", "", m.group("full") or m.group(0))
        if m.group("full"):
            kind = "标段" if "标段" in raw_full else "包"
            num_match = re.search(r"[一二三四五六七八九十百零两0-9]+", raw_full)
            lot_label = raw_full
        else:
            kind_raw = m.group("kind") or "标段"
            kind = "标段" if "标段" in kind_raw else "包"
            num_match = re.search(r"[一二三四五六七八九十百零两0-9]+", m.group("num") or "")
            lot_label = f"{kind_raw}{m.group('num') or ''}"
        num_val = _parse_small_cn_number(num_match.group(0)) if num_match else None
        lot_key = f"{kind}{num_val}" if num_val is not None else lot_label
        next_start = matches[m_i + 1].start() if m_i + 1 < len(matches) else len(text)
        segment = text[m.end(): min(next_start, m.end() + 180)]
        cy, cw = _extract_ceiling_from_text(segment)
        if cy is None or cw is None:
            continue
        pair = (cy, cw)
        if lot_key in found:
            continue
        found[lot_key] = {
            "lot": lot_label,
            "ceiling_yuan": pair[0],
            "ceiling_wan": pair[1],
        }
    return list(found.values())


def extract_tender_bundle_criteria(
    tender_items: list[tuple[str, bytes]],
    *,
    store: LocalStore | None = None,
    run_ocr: bool = True,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    include_full_text: bool = False,
    on_file_progress: Callable[[int, int, str], None] | None = None,
    on_ocr_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Parse one or more tender files (main PDF/DOCX + attachments/addenda/XLSX) into unified audit criteria."""
    if not tender_items:
        return {}

    primary_filename = tender_items[0][0]
    remaining_ocr = DEFAULT_MAX_TENDER_OCR_PAGES
    per_file_texts: list[tuple[str, str, str]] = []  # (filename, role, text)
    source_files: list[dict[str, Any]] = []
    primary_meta: dict[str, Any] = {}

    total_files = len(tender_items)
    for idx, (fname, blob) in enumerate(tender_items):
        if on_file_progress is not None:
            on_file_progress(idx + 1, total_files, fname)
        role = "main" if idx == 0 else "attachment"
        txt, fmeta = _read_tender_text(
            blob,
            fname,
            store=store,
            run_ocr=run_ocr,
            max_ocr_pages=max(0, remaining_ocr),
            ocr_transport=ocr_transport,
            on_ocr_progress=on_ocr_progress,
        )
        raw_attempted = fmeta.get("ocr_attempted_pages")
        attempted_pages = int(raw_attempted if raw_attempted is not None else (fmeta.get("ocr_pages") or 0))
        remaining_ocr -= max(0, attempted_pages)
        if idx == 0:
            primary_meta = fmeta
        per_file_texts.append((fname, role, txt))
        source_files.append({
            "filename": fname,
            "role": role,
            "format": fmeta.get("format") or "pdf",
            "pages": int(fmeta.get("pages") or 0),
            "ocr_pages": int(fmeta.get("ocr_pages") or 0),
            "ocr_attempted_pages": attempted_pages,
            "ocr_status": fmeta.get("ocr_status") or "not_needed",
            "ocr_reason": fmeta.get("ocr_reason") or "",
            "ocr_unread_pages": list(fmeta.get("ocr_unread_pages") or []),
            "ocr_failures": list(fmeta.get("ocr_failures") or []),
            "chars": len(txt),
        })

    combined_blocks = [
        f"[{'招标主文件' if role == 'main' else '招标附件'}：{fname}]\n{txt}"
        for fname, role, txt in per_file_texts
        if txt.strip()
    ]
    full_text = "\n\n".join(combined_blocks)
    norm_text = _norm(full_text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in norm_text.splitlines() if ln.strip()]

    # Basic metadata: classify files into main tender docs vs addenda/corrections regardless of upload order.
    addendum_records: list[dict[str, Any]] = []
    main_records: list[tuple[str, str]] = []
    for idx_f, (fname, _role, txt) in enumerate(per_file_texts):
        is_addendum = bool(
            _ADDENDUM_NAME_RE.search(fname or "")
            or _ADDENDUM_BODY_RE.search((txt or "")[:600])
        )
        if is_addendum:
            addendum_records.append({
                "fname": fname,
                "txt": txt,
                "idx": idx_f,
                "norm": _norm(txt),
            })
        else:
            main_records.append((fname, txt))
    if not main_records and per_file_texts:
        # Addendum-only upload (or all filenames matched): still parse the first file as base text.
        main_records = [(per_file_texts[0][0], per_file_texts[0][2])]
        addendum_records = [rec for rec in addendum_records if rec["idx"] != 0]
    main_norm = "\n".join(_norm(txt) for _fname, txt in main_records) if main_records else norm_text
    if not main_norm.strip():
        main_norm = _norm(per_file_texts[0][2]) if per_file_texts else norm_text
    primary_main_norm = _norm(main_records[0][1]) if main_records else main_norm
    main_lines = [re.sub(r"\s+", " ", ln).strip() for ln in main_norm.splitlines() if ln.strip()]

    project_name = ""
    for ln in main_lines[:80] + lines[:80]:
        m_pn = re.search(r"(?:项目名称|标段名称)\s*[:：]\s*(.{4,90})", ln)
        if m_pn:
            project_name = m_pn.group(1).strip(" 。；;，,")
            break
    if not project_name:
        project_name = Path(primary_filename).stem[:120]

    tender_code = None
    m_code = (
        _TENDER_CODE_RE.search(primary_main_norm[:40_000])
        or _TENDER_CODE_RE.search(main_norm[:60_000])
        or _TENDER_CODE_RE.search(norm_text[:60_000])
    )
    if m_code:
        tender_code = m_code.group(1).strip().rstrip(" \t\r\n，,。；;、：:").strip()

    ceiling_yuan, ceiling_wan = _extract_ceiling_from_text(primary_main_norm)
    if ceiling_wan is None:
        ceiling_yuan, ceiling_wan = _extract_ceiling_from_text(main_norm)
    if ceiling_wan is None:
        ceiling_yuan, ceiling_wan = _extract_ceiling_from_text(norm_text)

    bid_deadline: date | None = None
    bid_deadline_time: str | None = None
    bid_deadline, bid_deadline_time = _extract_deadline_parts(primary_main_norm, 80_000)
    if bid_deadline is None:
        bid_deadline, bid_deadline_time = _extract_deadline_parts(main_norm, 80_000)
    if bid_deadline is None:
        bid_deadline, bid_deadline_time = _extract_deadline_parts(norm_text, 80_000)

    # Apply all addenda/corrections in addendum number (or issue date) order, preferring post-transition values.
    def _addendum_sort_key(rec: dict[str, Any]) -> tuple[int, int, date, int]:
        seq = _extract_addendum_seq(str(rec.get("fname") or ""), str(rec.get("txt") or ""))
        issue_date = _extract_addendum_issue_date(str(rec.get("norm") or ""))
        return (
            0 if seq is not None else 1,
            seq if seq is not None else 0,
            issue_date or date.max,
            int(rec.get("idx") or 0),
        )

    for rec in sorted(addendum_records, key=_addendum_sort_key):
        cy, cw, add_dt, add_time = _extract_addendum_ceiling_and_deadline(str(rec.get("norm") or ""))
        if cw is not None:
            ceiling_yuan, ceiling_wan = cy, cw
        if add_dt is not None:
            bid_deadline = add_dt
            bid_deadline_time = add_time

    lot_ceilings = _extract_lot_ceilings(primary_main_norm)
    if not lot_ceilings:
        lot_ceilings = _extract_lot_ceilings(main_norm)
    if not lot_ceilings:
        lot_ceilings = _extract_lot_ceilings(norm_text)
    is_multi_lot = len(lot_ceilings) >= 2 or bool(_MULTI_LOT_DECL_RE.search(primary_main_norm[:25_000]))

    announcement_date: date | None = None
    m_ann = _ANNOUNCE_DATE_RE.search(main_norm[:40_000]) or _ANNOUNCE_DATE_RE.search(norm_text[:60_000])
    if m_ann:
        announcement_date = _safe_date(int(m_ann.group(1)), int(m_ann.group(2)), int(m_ann.group(3)))

    ref_date = bid_deadline or date.today()

    # Collect thematic snippets across ALL files (deduplicated)
    perf_lines: list[str] = []
    credit_lines: list[str] = []
    personnel_lines: list[str] = []
    qual_lines: list[str] = []
    disqual_lines: list[str] = []
    scoring_lines: list[str] = []

    def _add_unique(bucket: list[str], line: str, limit: int) -> None:
        cleaned = _clean_line(line, 240)
        if len(bucket) < limit and cleaned not in bucket:
            bucket.append(cleaned)

    for ln in lines:
        if len(ln) < 6:
            continue
        if any(k in ln for k in ("业绩", "类似项目", "类似工程", "合同业绩", "单项合同")):
            _add_unique(perf_lines, ln, 24)
        if any(k in ln for k in ("信用中国", "失信被执行人", "政府采购严重违法", "信誉要求", "信用记录", "企业信用信息公示")):
            _add_unique(credit_lines, ln, 12)
        if any(k in ln for k in ("项目经理", "项目负责人", "技术负责人", "社保证明", "社会保险", "建造师", "安全考核")):
            _add_unique(personnel_lines, ln, 18)
        if any(k in ln for k in ("营业执照", "安全生产许可证", "资质要求", "资质证书", "资格条件", "ISO9001", "体系认证")):
            _add_unique(qual_lines, ln, 16)
        if any(k in ln for k in ("★", "▲", "否决投标", "无效投标", "废标", "实质性要求", "一票否决")):
            _add_unique(disqual_lines, ln, 20)
        if any(k in ln for k in ("评分标准", "评分细则", "评标办法", "分值", "满分", "扣分", "得分")):
            _add_unique(scoring_lines, ln, 20)

    perf_blob = "\n".join(perf_lines)
    since_date, since_expr = _parse_relative_since_date(perf_blob, ref_date)

    # Min single-contract amount in 万元
    min_amount_wan: float | None = None
    m_min_amt = re.search(
        r"(?:单项|单份|单个|每项|合同)?(?:金额|价款|合同额)?[^0-9\n]{0,14}(?:不低于|不少于|达到|大于等于|≥|>=|以上)\s*([0-9]+(?:\.[0-9]+)?)\s*(万)?\s*元",
        perf_blob,
    )
    if not m_min_amt:
        m_min_amt = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(万)?\s*元\s*(?:及以上|以上)", perf_blob)
    if m_min_amt:
        try:
            v = Decimal(m_min_amt.group(1))
            if v > 0:
                min_amount_wan = float(v) if m_min_amt.group(2) == "万" else float(v / Decimal(10_000))
        except InvalidOperation:
            pass

    # Min performance count
    min_count: int | None = None
    cn_num = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    m_cnt = re.search(r"(?:至少|不少于|具备|具有|提供)\s*([一二两三四五六七八九十1-9]\d?)\s*(?:项|个|份)(?:及以上|以上)?[^\n]{0,12}(?:业绩|项目|合同)", perf_blob)
    if m_cnt:
        raw_c = m_cnt.group(1)
        min_count = cn_num.get(raw_c) or (int(raw_c) if raw_c.isdigit() else None)
        if min_count is not None and min_count > 20:
            min_count = None

    required_proofs: list[str] = []
    if re.search(r"合同|协议", perf_blob):
        required_proofs.append("contract")
    if re.search(r"中标通知书|成交通知书", perf_blob):
        required_proofs.append("award_notice")
    if re.search(r"验收|竣工|完工|交工", perf_blob):
        required_proofs.append("acceptance")
    if re.search(r"发票|增值税", perf_blob):
        required_proofs.append("invoice")
    if re.search(r"业主评价|履约评价|用户证明", perf_blob):
        required_proofs.append("owner_eval")

    proof_match_mode = infer_perf_proof_match_mode(perf_blob, required_proofs)
    tech_spec_req = _extract_technical_spec_requirements(full_text)

    scope_keywords = [kw for kw in _DOMAIN_KEYWORDS if kw.lower() in perf_blob.lower() or kw.lower() in project_name.lower()][:12]
    requires_pm_match = bool(re.search(r"项目经理.{0,10}业绩|项目负责人.{0,10}业绩|体现项目经理|体现项目负责人", perf_blob))

    credit_blob = "\n".join(credit_lines)
    required_credit_sites = [
        site_name for site_name, aliases in _CREDIT_SITES
        if any(a.lower() in credit_blob.lower() for a in aliases)
    ]

    pers_blob = "\n".join(personnel_lines)
    required_roles = [role for role, pat in _KEY_ROLE_PATTERNS if pat.search(pers_blob)]
    cert_keywords = [kw for kw in _CERT_KEYWORDS if kw.lower() in pers_blob.lower()][:10]
    ss_months: int | None = None
    m_ss = re.search(r"(?:近|连续|至少|不少于)\s*([一二三四五六七八九十1-9]\d?)\s*个?月[^\n]{0,14}(?:社保|社会保险|养老保险)", pers_blob)
    if not m_ss:
        m_ss = re.search(r"(?:社保|社会保险)[^\n]{0,16}(?:近|连续|至少|不少于)\s*([一二三四五六七八九十1-9]\d?)\s*个?月", pers_blob)
    if m_ss:
        raw_m = m_ss.group(1)
        ss_months = cn_num.get(raw_m) or (int(raw_m) if raw_m.isdigit() else None)
        if ss_months is not None and ss_months > 36:
            ss_months = None

    qual_blob = "\n".join(qual_lines)
    qual_keywords = [name for name, pat in _QUAL_DOC_PATTERNS if pat.search(qual_blob)]

    file_names_summary = "；".join(
        f"{'主件' if sf['role'] == 'main' else '附件'}：{sf['filename']}" for sf in source_files
    )
    digest_sections: list[str] = [f"招标文件包（共 {len(source_files)} 份）：{file_names_summary}"]
    if project_name:
        digest_sections.append(f"项目名称：{project_name}")
    if tender_code:
        digest_sections.append(f"招标编号：{tender_code}")
    if ceiling_wan is not None:
        digest_sections.append(f"最高限价：{ceiling_wan} 万元")
    if bid_deadline is not None:
        digest_sections.append(
            f"开标截止日期：{bid_deadline.isoformat()}"
            + (f" {bid_deadline_time}" if bid_deadline_time else "")
        )
    if disqual_lines:
        digest_sections.append("【废标与实质性条款】\n" + "\n".join(disqual_lines[:14]))
    if perf_lines:
        digest_sections.append("【业绩要求原文】\n" + "\n".join(perf_lines[:14]))
    if qual_lines:
        digest_sections.append("【资格与证照要求】\n" + "\n".join(qual_lines[:10]))
    if personnel_lines:
        digest_sections.append("【人员与社保要求】\n" + "\n".join(personnel_lines[:10]))
    if scoring_lines:
        digest_sections.append("【评分细则摘录】\n" + "\n".join(scoring_lines[:14]))

    return {
        "schema_version": TENDER_CRITERIA_SCHEMA_VERSION,
        "filename": primary_filename,
        "file_count": len(source_files),
        "source_files": source_files,
        "read_meta": primary_meta,
        "project_name": project_name,
        "tender_code": tender_code,
        "ceiling_yuan": ceiling_yuan,
        "ceiling_wan": ceiling_wan,
        "lot_ceilings": lot_ceilings,
        "is_multi_lot": is_multi_lot,
        "bid_deadline": bid_deadline.isoformat() if bid_deadline else None,
        "bid_deadline_time": bid_deadline_time,
        "announcement_date": announcement_date.isoformat() if announcement_date else None,
        "performance_requirements": {
            "has_requirement": bool(perf_lines),
            "since_date": since_date.isoformat() if since_date else None,
            "since_expr": since_expr,
            "min_amount_wan": min_amount_wan,
            "min_count": min_count,
            "required_proofs": required_proofs,
            "required_proof_labels": [_PROOF_LABELS[k] for k in required_proofs if k in _PROOF_LABELS],
            "proof_match_mode": proof_match_mode,
            "scope_keywords": scope_keywords,
            "requires_pm_match": requires_pm_match,
            "excerpts": perf_lines[:10],
        },
        "credit_requirements": {
            "required_sites": required_credit_sites,
            "excerpts": credit_lines[:6],
        },
        "personnel_requirements": {
            "required_roles": required_roles,
            "cert_keywords": cert_keywords,
            "social_security_months": ss_months,
            "excerpts": personnel_lines[:8],
        },
        "qualification_requirements": {
            "keywords": qual_keywords,
            "excerpts": qual_lines[:8],
        },
        "technical_spec_requirements": tech_spec_req,
        "disqualification_excerpts": disqual_lines[:14],
        "scoring_excerpts": scoring_lines[:14],
        "reference_digest": "\n\n".join(digest_sections)[:28_000],
        **({"_full_text": full_text, "_per_file_texts": per_file_texts} if include_full_text else {}),
    }


def extract_tender_audit_criteria(
    tender_bytes: bytes,
    filename: str,
    *,
    store: LocalStore | None = None,
    run_ocr: bool = True,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
) -> dict[str, Any]:
    """Parse a single uploaded tender DOCX/PDF/XLSX/TXT into structured audit criteria without LLM cost."""
    return extract_tender_bundle_criteria(
        [(filename, tender_bytes)],
        store=store,
        run_ocr=run_ocr,
        ocr_transport=ocr_transport,
    )


# ---------------------------------------------------------------------------
# 2. Extract Proof Image Candidates from Uploaded Bid (DOCX & PDF)
# ---------------------------------------------------------------------------

@dataclass
class ProofImageCandidate:
    candidate_id: str
    order_index: int
    chapter: str
    nearby_text: str
    location: str
    bucket: str  # performance | qualification | credit | personnel | technical_spec | other
    image_bytes: bytes
    image_sha256: str
    width: int
    height: int
    page_no: int | None = None
    page_native_text: str = ""
    paragraph_index: int | None = None
    docx_placement: str | None = None
    extra_locations: list[str] = field(default_factory=list)


def _classify_bucket(chapter: str, nearby: str, *, top_chapter: str = "") -> str:
    """Classify proof image bucket, prioritizing explicit current chapter over stale previous-paragraph text."""
    ch = _norm(chapter or "")
    nb = _norm(nearby or "")
    top = _norm(top_chapter or "")

    def _match_strict(text: str) -> str | None:
        if any(
            k in text
            for k in (
                "劳动合同", "聘用合同", "社保证明", "社保", "社会保险", "身份证", "身份证明",
                "安全员", "安全负责人", "HSE负责人", "QHSE负责人", "安全总监", "质量总监",
                "资料负责人", "竣工资料负责人", "施工负责人",
                "资料员", "施工员", "质检员", "质量员", "质量负责人", "材料员", "造价员",
                "作业人员", "现场人员", "人员资质", "主要人员", "拟投入人员",
                "简历", "执业", "职称", "建造师", "岗位证", "上岗证", "特种作业",
            )
        ):
            return "personnel"
        if any(
            k in text
            for k in (
                "信誉", "信用中国", "信用记录", "信用信息", "信用截图", "公示系统",
                "建筑市场", "监管公共服务平台", "查询截图", "执行信息公开",
                "失信", "违法", "诉讼", "裁判文书", "企查查", "天眼查",
            )
        ):
            return "credit"
        if any(
            k in text
            for k in ("业绩", "同类项目", "同类业绩", "类似项目", "类似工程", "近年完成", "中标通知", "发票", "竣工", "完工", "履约证明")
        ):
            return "performance"
        if any(
            k in text
            for k in ("财务", "审计", "营业执照", "安全生产许可", "安全许可", "开户许可", "基本存款账户", "体系认证", "ISO", "企业技术实力", "技术实力", "高新技术企业", "资质材料", "资质证书")
        ):
            return "qualification"
        return None

    # 1. Explicit current chapter wins before stale nearby text (e.g. `7.3、财务要求材料` right after `业绩10`)
    ch_hit = _match_strict(ch)
    if ch_hit is not None:
        return ch_hit

    # 2. Explicit personnel/team chapter (including `8.2 项目管理机构`) or personnel header table (`姓名 职务`)
    if any(k in ch for k in ("人员", "项目经理", "项目负责人", "技术负责人", "团队", "项目组", "项目管理机构", "现场机构")):
        return "personnel"
    if ("姓名" in nb and any(k in nb for k in ("职务", "岗位", "职称", "角色", "学历", "证书"))):
        return "personnel"

    # 3. Technical proposal chapters (diagrams, Gantt charts, product spec/test report scans)
    tech_ch_kws = (
        "技术方案", "技术服务方案", "技术措施", "施工组织", "施工方案", "实施方案",
        "进度计划", "质量管理", "安全管理", "现场巡检", "巡检方案",
        "产品介绍", "产品参数", "产品规格", "技术规格", "设备配置", "设备参数",
        "型式试验", "第三方检测报告", "检测方案", "试验方案",
    )
    if any(k in ch for k in tech_ch_kws) or (top and any(k in top for k in tech_ch_kws)):
        # Allow explicit personnel/credit/qualification/performance proof pages embedded inside a technical chapter
        nb_strict = _match_strict(nb)
        if nb_strict in {"personnel", "credit", "performance"}:
            return nb_strict
        return "technical_spec"

    # 4. Fall back to combined chapter + nearby text for generic headings (e.g. `附件` / `资格审查材料`)
    combined = f"{ch} {nb}"
    comb_strict = _match_strict(combined)
    if comb_strict is not None:
        return comb_strict
    if any(k in combined for k in ("合同", "验收")):
        return "performance"
    if any(k in combined for k in ("人员", "项目经理", "项目负责人", "技术负责人", "团队", "项目组", "项目管理机构", "现场机构")):
        return "personnel"
    if any(
        k in combined
        for k in ("证明材料", "资质", "许可", "纳税", "开户", "资格审查", "资格证明", "其他证书", "证书", "检测报告")
    ):
        return "qualification"
    return "other"


_TECH_SPEC_KEEP_RE = re.compile(
    r"检测报告|检验报告|型式试验|规格|参数|指标|铭牌|防爆|防护等级|IP\d|合格证|认证|说明书|彩页|性能|配置|清单|设备表|仪器表|试验报告|校准|检定",
    re.I,
)
_TECH_DIAGRAM_SKIP_RE = re.compile(
    r"示意图|原理图|接线图|流程图|组织架构|组织机构图|现场照片|实景图|横道图|进度计划图|进度图|甘特图|网络图|路线图|平面布置",
    re.I,
)


def _should_ocr_technical_image(chapter: str, nearby: str, width: int, height: int) -> bool:
    """When tender has product/hardware parameter requirements, select likely spec/report images and skip schematics."""
    # DOCX keeps the last two paragraphs in reading order. A caption or a new
    # heading supersedes keywords in the previous section.
    for context in [*reversed(_norm(nearby).split(" / ")), _norm(chapter)]:
        if _TECH_DIAGRAM_SKIP_RE.search(context):
            return False
        if _TECH_SPEC_KEEP_RE.search(context):
            return True
    # Portrait A4-like scanned report/datasheet pages (height > width * 1.15 and reasonably high-res) are often test reports/spec sheets
    if height >= 700 and width >= 500 and height > width * 1.12:
        return True
    return False


_HEADING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百0-9]+[章节部分篇]|附件\s*[一二三四五六七八九十0-9]+|[一二三四五六七八九十]+、|\d+(?:\.\d+){0,2}\s*[^\d\s])"
)


_CURRENT_BID_PRICING_CHAPTER_RE = re.compile(
    r"(?:^|[\s\d\.、一二三四五六七八九十（）()]+)(?:投标|响应|商务)?"
    r"(?:报价函|报价表|报价汇总|报价明细|分项报价|开标一览表|投标报价|价格明细)"
)


def _is_heading_text(text: str, style_name: str = "") -> bool:
    if "heading" in style_name.lower() or "标题" in style_name:
        return True
    t = text.strip()
    if 2 <= len(t) <= 60 and _HEADING_RE.match(t) and not t.endswith(("。", "；", ";")):
        return True
    return False


_PDF_XOBJ_DO_RE = re.compile(rb"/([A-Za-z0-9_.+\-]+)\s+Do(?![A-Za-z0-9_])")
_PDF_MAX_UNSEEN_XOBJS_PER_PAGE = 24
_PDF_MAX_DECODED_XOBJECTS_TOTAL = 400
_PDF_XOBJECT_DECODE_TIME_BUDGET_S = 30.0


def _page_referenced_xobject_names(page: Any) -> list[str]:
    """Return `/XObject` names actually drawn via `Do` in this page's content stream (empty if unknown)."""
    try:
        getter = getattr(page, "get_contents", None)
        contents = getter() if callable(getter) else page.get("/Contents")
        if contents is None:
            return []
        if hasattr(contents, "get_object"):
            try:
                contents = contents.get_object()
            except Exception:
                pass
        data: Any = None
        if hasattr(contents, "get_data"):
            data = contents.get_data()
        elif isinstance(contents, (bytes, bytearray)):
            data = bytes(contents)
        elif isinstance(contents, list):
            chunks: list[bytes] = []
            for part in contents:
                p = part.get_object() if hasattr(part, "get_object") else part
                if hasattr(p, "get_data"):
                    chunk = p.get_data()
                    if isinstance(chunk, (bytes, bytearray)):
                        chunks.append(bytes(chunk))
            data = b"\n".join(chunks) if chunks else None
        if not data:
            return []
        if isinstance(data, str):
            data = data.encode("latin-1", errors="ignore")
        names: list[str] = []
        seen: set[str] = set()
        for m in _PDF_XOBJ_DO_RE.finditer(bytes(data)):
            nm = m.group(1).decode("latin-1", errors="ignore")
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)
        return names
    except Exception:
        return []


def _xobject_ref_key(ref: Any, obj: Any) -> tuple[int, int] | None:
    for cand in (ref, getattr(obj, "indirect_reference", None)):
        if cand is None:
            continue
        idnum = getattr(cand, "idnum", None)
        if isinstance(idnum, int):
            try:
                gen = int(getattr(cand, "generation", 0) or 0)
            except (TypeError, ValueError):
                gen = 0
            return (idnum, gen)
    return None


def _list_page_image_xobjects(page: Any) -> list[tuple[str, Any, tuple[int, int] | None]]:
    """List image XObjects on a page, prioritizing names referenced by the content stream (no pixel decoding)."""
    try:
        resources = page.get("/Resources")
        if resources is not None and hasattr(resources, "get_object"):
            resources = resources.get_object()
        if not resources:
            return []
        xobjs = resources.get("/XObject") if hasattr(resources, "get") else None
        if xobjs is not None and hasattr(xobjs, "get_object"):
            xobjs = xobjs.get_object()
        if xobjs is None or not hasattr(xobjs, "items"):
            return []
        key_map = {str(k): k for k in xobjs.keys()}
        all_keys = list(key_map.keys())
        ref_names = _page_referenced_xobject_names(page)
        ordered_names: list[str] = []
        if ref_names:
            ordered_names = [f"/{nm}" for nm in ref_names if f"/{nm}" in key_map]

        def _collect(keys: list[str]) -> list[tuple[str, Any, tuple[int, int] | None]]:
            collected: list[tuple[str, Any, tuple[int, int] | None]] = []
            for key in keys:
                orig_key = key_map.get(key, key)
                try:
                    ref = xobjs.get(orig_key)
                except Exception:
                    try:
                        ref = xobjs[orig_key]
                    except Exception:
                        continue
                if ref is None:
                    continue
                try:
                    obj = ref.get_object() if hasattr(ref, "get_object") else ref
                except Exception:
                    continue
                try:
                    if obj.get("/Subtype") != "/Image":
                        continue
                except Exception:
                    continue
                collected.append((key.lstrip("/"), obj, _xobject_ref_key(ref, obj)))
            return collected

        entries = _collect(ordered_names) if ordered_names else []
        if entries:
            return entries
        # Unknown content stream or images nested in Form XObjects: fall back to resource dictionary scan.
        return _collect([k for k in all_keys if k not in ordered_names] if ordered_names else all_keys)
    except Exception:
        return []


def _decode_pdf_image_xobject(xobj: Any) -> Image.Image | None:
    """Decode a single found PDF image XObject to PIL without touching other page resources."""
    try:
        filt = xobj.get("/Filter")
        if filt is not None and "JPXDecode" in str(filt):
            # Avoid Pillow's JPEG2000 plugin hang loops; caller falls back to fast pdfium full-page rendering.
            return None
        if "/SMask" in xobj or "/Mask" in xobj:
            # XObjects with PDF soft/stencil masks (e.g. transparent tables/charts over white pages)
            # lose background compositing when extracted raw via pypdf and can turn solid black;
            # fall back to pdfium full-page rendering which composites onto white accurately.
            return None
    except Exception:
        pass
    for mod_name in ("pypdf._page", "pypdf._xobj_image_helpers"):
        try:
            mod = __import__(mod_name, fromlist=["_xobj_to_image"])
            fn = getattr(mod, "_xobj_to_image", None)
            if not callable(fn):
                continue
            got = fn(xobj)
            img: Image.Image | None = None
            if isinstance(got, Image.Image):
                img = got
            elif isinstance(got, tuple):
                for part in got:
                    if isinstance(part, Image.Image):
                        img = part
                        break
                if img is None:
                    for part in got:
                        if isinstance(part, (bytes, bytearray)):
                            try:
                                with Image.open(BytesIO(bytes(part))) as tmp:
                                    img = tmp.copy()
                                break
                            except Exception:
                                continue
            if img is not None:
                return img
        except Exception:
            continue
    raw: Any = None
    try:
        raw = xobj.get_data()
    except Exception:
        raw = None
    if not isinstance(raw, (bytes, bytearray)):
        raw = getattr(xobj, "_data", None)
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if (
            b.startswith(b"\xff\xd8")
            or b.startswith(b"\x89PNG\r\n\x1a\n")
            or b.startswith(b"\x00\x00\x00\x0cjP")
            or b.startswith(b"\xff\x4f\xff\x51")
        ):
            try:
                with Image.open(BytesIO(b)) as tmp:
                    return tmp.copy()
            except Exception:
                return None
    return None


def extract_bid_proof_candidates(
    raw_bytes: bytes,
    source_format: str,
    *,
    doc: Document | None = None,
    max_candidates: int = DEFAULT_MAX_OCR_IMAGES,
    include_technical_images: bool = False,
) -> tuple[list[ProofImageCandidate], dict[str, int]]:
    """Locate proof-bearing embedded images (DOCX) or scan pages (PDF) in reading order.

    Technical chapter schematics/Gantt charts (`bucket="technical_spec"`) are skipped unless
    `include_technical_images=True` (triggered when the tender specifies verifiable product/hardware
    parameters or third-party test reports), and even then only likely spec/report pages are selected.
    """
    candidates: list[ProofImageCandidate] = []
    seen_hashes: set[str] = set()
    seen_hash_cand: dict[str, ProofImageCandidate] = {}
    stats = {
        "total_images_seen": 0,
        "skipped_small_or_dup": 0,
        "skipped_technical_diagrams": 0,
        "selected_for_ocr": 0,
    }

    if source_format == "docx":
        document = doc if doc is not None else Document(BytesIO(raw_bytes))
        rels = document.part.rels
        top_chapter = "封面/前置"
        current_chapter = "封面/前置"
        recent_texts: list[str] = []
        order = 0

        def _is_top_level_heading(txt: str, style_name: str) -> bool:
            sl = style_name.lower()
            if sl in {"heading 1", "heading1", "1", "标题 1", "标题1"}:
                return True
            t = txt.strip()
            return bool(
                len(t) <= 45
                and re.match(r"^(?:第[一二三四五六七八九十百0-9]+[章节部分篇]|[一二三四五六七八九十]+、|\d+\s+[^\d\s]|\d+[\u4e00-\u9fff])", t)
                and not re.match(r"^\d+\.\d+", t)
            )

        def _handle_rids(rids: list[tuple[str, str | None]], loc_prefix: str, paragraph_index: int | None = None) -> None:
            nonlocal order
            for rid, placement in rids:
                rel = rels.get(rid)
                if rel is None or getattr(rel, "is_external", False):
                    continue
                if "image" not in (rel.reltype or ""):
                    continue
                try:
                    blob = rel.target_part.blob
                except Exception:
                    continue
                stats["total_images_seen"] += 1
                if len(blob) < _MIN_PROOF_IMAGE_BYTES:
                    stats["skipped_small_or_dup"] += 1
                    continue
                digest = sha256(blob).hexdigest()
                if digest in seen_hashes:
                    stats["skipped_small_or_dup"] += 1
                    prev_cand = seen_hash_cand.get(digest)
                    if prev_cand is not None and len(prev_cand.extra_locations) < 8:
                        nearby_tag = _clean_line(" / ".join(recent_texts[-2:]), 40) if loc_prefix.startswith("表") else ""
                        extra_loc = (
                            f"{current_chapter}（{loc_prefix} · {nearby_tag}）"
                            if nearby_tag
                            else f"{current_chapter}（{loc_prefix}）"
                        )
                        if extra_loc != prev_cand.location and extra_loc not in prev_cand.extra_locations:
                            prev_cand.extra_locations.append(extra_loc)
                    continue
                try:
                    with Image.open(BytesIO(blob)) as im:
                        w, h = im.size
                except Exception:
                    stats["skipped_small_or_dup"] += 1
                    continue
                if min(w, h) < _MIN_PROOF_IMAGE_SIDE:
                    stats["skipped_small_or_dup"] += 1
                    continue
                seen_hashes.add(digest)
                order += 1
                nearby = " / ".join(recent_texts[-2:])
                bucket = _classify_bucket(current_chapter, nearby, top_chapter=top_chapter)
                if bucket == "technical_spec":
                    if not include_technical_images or not _should_ocr_technical_image(current_chapter, nearby, w, h):
                        stats["skipped_technical_diagrams"] += 1
                        continue
                cand = ProofImageCandidate(
                    candidate_id=f"img_{order:03d}",
                    order_index=order,
                    paragraph_index=paragraph_index,
                    docx_placement=placement,
                    chapter=current_chapter,
                    nearby_text=_clean_line(nearby, 140),
                    location=(
                        f"{current_chapter}（{loc_prefix} · 第{order}张图）"
                        if loc_prefix.startswith("表")
                        else (
                            f"{current_chapter} · 第{order}张附图"
                            if loc_prefix.startswith("段落")
                            else f"{current_chapter} · 图{order}（{loc_prefix}）"
                        )
                    ),
                    bucket=bucket,
                    image_bytes=blob,
                    image_sha256=digest,
                    width=w,
                    height=h,
                )
                seen_hash_cand[digest] = cand
                candidates.append(cand)

        def _extract_rids(elem) -> list[tuple[str, str | None]]:
            found: list[tuple[str, str | None]] = []
            for blip in elem.iter(qn("a:blip")):
                rid = blip.get(qn("r:embed"))
                if rid:
                    placement = None
                    for parent in blip.iterancestors():
                        if parent.tag == qn("wp:inline"):
                            placement = "inline"
                            break
                        if parent.tag == qn("wp:anchor"):
                            placement = "floating"
                            if parent.find(qn("wp:wrapNone")) is not None:
                                behind = parent.get("behindDoc")
                                if behind in ("1", "true", "on"):
                                    placement = "behind_text"
                                elif behind in ("0", "false", "off"):
                                    placement = "in_front_of_text"
                            break
                    found.append((rid, placement))
            for imdata in elem.iter("{urn:schemas-microsoft-com:vml}imagedata"):
                rid = imdata.get(qn("r:id"))
                if rid:
                    found.append((rid, None))
            return found

        def _is_toc_sdt(sdt_el) -> bool:
            for el in sdt_el.iter(qn("w:docPartGallery")):
                val = str(el.get(qn("w:val")) or "").lower()
                if "table of contents" in val or "toc" in val:
                    return True
            return False

        def _elem_text(el) -> str:
            return "".join(t.text or "" for t in el.iter(qn("w:t"))).strip()

        def _para_style_val(p_el) -> str:
            ppr = p_el.find(qn("w:pPr"))
            if ppr is None:
                return ""
            pst = ppr.find(qn("w:pStyle"))
            return str(pst.get(qn("w:val")) or "") if pst is not None else ""

        def _iter_body_blocks_with_toc(parent, in_toc: bool = False):
            """Yield (block_elem, in_toc_sdt) matching final_bid_audit._iter_body_blocks paragraph indexing."""
            for child in parent:
                tag = child.tag
                if tag in (qn("w:p"), qn("w:tbl")):
                    yield child, in_toc
                elif tag in (qn("w:sdt"), qn("w:sdtContent")):
                    toc_flag = in_toc or (tag == qn("w:sdt") and _is_toc_sdt(child))
                    content = child.find(qn("w:sdtContent")) if tag == qn("w:sdt") else child
                    if content is not None:
                        yield from _iter_body_blocks_with_toc(content, toc_flag)

        para_idx = 0
        tbl_idx = 0
        for child, in_toc_sdt in _iter_body_blocks_with_toc(document.element.body):
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                para_idx += 1
                txt = _elem_text(child)
                style_name = _para_style_val(child)
                is_toc_para = in_toc_sdt or style_name.lower().startswith("toc") or "目录" in style_name
                if txt and not is_toc_para:
                    if _is_heading_text(txt, style_name):
                        clean_h = _clean_line(txt, 60)
                        current_chapter = clean_h
                        if _is_top_level_heading(txt, style_name):
                            top_chapter = clean_h
                    recent_texts.append(_clean_line(txt, 90))
                    if len(recent_texts) > 6:
                        recent_texts = recent_texts[-4:]
                rids = _extract_rids(child)
                if rids and not is_toc_para and not _CURRENT_BID_PRICING_CHAPTER_RE.search(current_chapter):
                    _handle_rids(rids, f"段落{para_idx}", paragraph_index=para_idx)
            elif tag == "tbl":
                tbl_idx += 1
                for r_idx, tr in enumerate(child.findall(qn("w:tr")), 1):
                    row_txt = " ".join(
                        _elem_text(tc) for tc in tr.findall(qn("w:tc"))
                    ).strip()
                    if row_txt and not in_toc_sdt:
                        recent_texts.append(_clean_line(row_txt, 90))
                        if len(recent_texts) > 6:
                            recent_texts = recent_texts[-4:]
                    rids = _extract_rids(tr)
                    if rids and not in_toc_sdt and not _CURRENT_BID_PRICING_CHAPTER_RE.search(current_chapter):
                        _handle_rids(rids, f"表{tbl_idx}行{r_idx}")
    else:
        # PDF mode: Pass 1 scans lightweight page metadata; Pass 2 renders ONLY kept pages at fast compress_level=1
        reader = PdfReader(BytesIO(raw_bytes))
        top_chapter = "封面/前置"
        current_chapter = "封面/前置"
        order = 0
        pending_pdf: list[dict[str, Any]] = []
        page_img_meta_cache: dict[tuple[int, int], tuple[int, int]] = {}
        for p_idx, page in enumerate(reader.pages):
            page_no = p_idx + 1
            try:
                ptxt = (page.extract_text() or "").strip()
            except Exception:
                ptxt = ""
            first_lines = [ln.strip() for ln in ptxt.splitlines() if ln.strip()][:4]
            for ln in first_lines:
                if _is_heading_text(ln):
                    clean_h = _clean_line(ln, 60)
                    current_chapter = clean_h
                    if len(ln) <= 45 and re.match(r"^(?:第[一二三四五六七八九十百0-9]+[章节部分篇]|[一二三四五六七八九十]+、|\d+\s+[^\d\s])", ln) and not re.match(r"^\d+\.\d+", ln):
                        top_chapter = clean_h
                    break
            nearby = " / ".join(first_lines[:2])
            bucket = _classify_bucket(current_chapter, nearby, top_chapter=top_chapter)
            char_len = len(re.sub(r"\s+", "", ptxt))
            has_large_image = False
            max_img_w = 0
            max_img_h = 0
            try:
                img_meta_entries = _list_page_image_xobjects(page)
            except Exception:
                img_meta_entries = []
            for _img_name, img_obj, ref_key in img_meta_entries:
                try:
                    if ref_key is not None and ref_key in page_img_meta_cache:
                        w, h = page_img_meta_cache[ref_key]
                    else:
                        w = int(img_obj.get("/Width") or 0)
                        h = int(img_obj.get("/Height") or 0)
                        if ref_key is not None:
                            page_img_meta_cache[ref_key] = (w, h)
                except Exception:
                    continue
                if min(w, h) >= 240:
                    has_large_image = True
                    if w * h > max_img_w * max_img_h:
                        max_img_w, max_img_h = w, h

            if bucket == "technical_spec" and has_large_image:
                if not include_technical_images or not _should_ocr_technical_image(current_chapter, nearby, max_img_w, max_img_h):
                    stats["total_images_seen"] += 1
                    stats["skipped_technical_diagrams"] += 1
                    continue

            should_ocr = (
                not _CURRENT_BID_PRICING_CHAPTER_RE.search(current_chapter)
                and (
                    (char_len < 120 and has_large_image)
                    or (bucket in {"performance", "qualification", "credit", "personnel", "technical_spec"} and has_large_image and char_len < 400)
                )
            )
            if not should_ocr:
                continue
            stats["total_images_seen"] += 1
            order += 1
            pending_pdf.append({
                "p_idx": p_idx,
                "page_no": page_no,
                "order_index": order,
                "chapter": current_chapter,
                "nearby": nearby,
                "bucket": bucket,
                "page_native_text": ptxt[:600].strip(),
            })

        # Trim middle accounting-footnote pages ONLY for very long financial audit reports (> 35 pages in one audit chapter):
        # keep first 14 pages (cover, audit opinion, balance sheet/income/cashflow/equity) + last 6 pages (firm license & CPA certs).
        audit_by_ch_pdf: dict[str, list[int]] = {}
        for idx_p, item in enumerate(pending_pdf):
            if any(k in item["chapter"] for k in ("审计", "财务报告", "财务报表")):
                audit_by_ch_pdf.setdefault(item["chapter"], []).append(idx_p)
        drop_pdf: set[int] = set()
        for idxs in audit_by_ch_pdf.values():
            if len(idxs) > 35:
                drop_pdf.update(idxs[14:-6])
        if drop_pdf:
            pending_pdf = [item for idx_p, item in enumerate(pending_pdf) if idx_p not in drop_pdf]
            stats["skipped_audit_footnotes"] = len(drop_pdf)

        selected_pdf, dropped_pdf_counts = _select_capped_proof_items(
            pending_pdf,
            max_candidates=max_candidates,
            bucket_fn=lambda it: str(it["bucket"]),
            order_fn=lambda it: int(it["order_index"]),
            reserve_tech=include_technical_images,
        )
        pending_pdf = selected_pdf
        if dropped_pdf_counts:
            stats["dropped_by_bucket"] = dropped_pdf_counts
            stats["candidates_dropped_count"] = sum(dropped_pdf_counts.values())

        seen_xobj_refs: set[tuple[int, int]] = set()
        decoded_xobj_cache: dict[tuple[int, int], tuple[bytes, str, int, int] | None] = {}
        xobj_decode_state: dict[str, Any] = {
            "decoded_total": 0,
            "started_at": time.monotonic(),
            "capped": False,
        }

        def _mark_xobj_extraction_capped(reason: str) -> None:
            if not xobj_decode_state["capped"]:
                xobj_decode_state["capped"] = True
                stats["extraction_capped"] = 1
                logger.info("PDF XObject extraction capped: %s", reason)

        def _extract_native_page_proof_images(pdf_page, page_no: int) -> list[tuple[bytes, str, int, int]]:
            """Extract lossless native embedded `/XObject` proof images at original resolution (e.g. 1920x1080 screenshots).

            Uses content-stream referenced XObject names and a global indirect-reference cache so shared image
            resources across hundreds of scan pages are decoded/normalized at most once.
            """
            try:
                if int(getattr(pdf_page, "rotation", 0) or 0) % 360 != 0:
                    return []
                xobj_entries = _list_page_image_xobjects(pdf_page)
            except Exception:
                return []
            if not xobj_entries:
                return []
            extracted: list[tuple[bytes, str, int, int]] = []
            page_seen: set[str] = set()
            page_unseen_checked = 0
            for _img_name, img_obj, ref_key in xobj_entries:
                if ref_key is not None and ref_key in decoded_xobj_cache:
                    cached_item = decoded_xobj_cache[ref_key]
                    if cached_item is not None and cached_item[1] not in page_seen:
                        page_seen.add(cached_item[1])
                        extracted.append(cached_item)
                        if len(extracted) > 3:
                            return []
                    continue
                try:
                    pre_w = int(img_obj.get("/Width") or 0)
                    pre_h = int(img_obj.get("/Height") or 0)
                except Exception:
                    pre_w, pre_h = 0, 0
                if pre_w and pre_h and (min(pre_w, pre_h) < 360 or max(pre_w, pre_h) < 600):
                    if ref_key is not None:
                        decoded_xobj_cache[ref_key] = None
                    continue
                if page_unseen_checked >= _PDF_MAX_UNSEEN_XOBJS_PER_PAGE:
                    _mark_xobj_extraction_capped(f"page {page_no} exceeds per-page unseen XObject check cap")
                    break
                page_unseen_checked += 1
                if xobj_decode_state["decoded_total"] >= _PDF_MAX_DECODED_XOBJECTS_TOTAL:
                    _mark_xobj_extraction_capped("global decoded XObject cap reached")
                    break
                if time.monotonic() - float(xobj_decode_state["started_at"]) > _PDF_XOBJECT_DECODE_TIME_BUDGET_S:
                    _mark_xobj_extraction_capped("global XObject decode time budget reached")
                    break
                if ref_key is not None:
                    seen_xobj_refs.add(ref_key)
                xobj_decode_state["decoded_total"] = int(xobj_decode_state["decoded_total"]) + 1
                norm_item: tuple[bytes, str, int, int] | None = None
                try:
                    pil_im = _decode_pdf_image_xobject(img_obj)
                    if pil_im is not None:
                        w, h = pil_im.size
                        # Skip small logos, red stamp overlays (<360px), decorative dividers, or QR codes
                        if min(w, h) >= 360 and max(w, h) >= 600:
                            if pil_im.mode in {"RGBA", "LA"} or (pil_im.mode == "P" and "transparency" in pil_im.info):
                                rgba = pil_im.convert("RGBA")
                                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                                bg.paste(rgba, mask=rgba.getchannel("A"))
                                rgb = bg
                            else:
                                rgb = pil_im.convert("RGB")
                            # Reject solid/blank overlay layers (e.g. invisible white/alpha masks)
                            extrema = rgb.getextrema()
                            if not all(lo == hi for lo, hi in extrema):
                                buf = BytesIO()
                                rgb.save(buf, format="PNG", compress_level=1, optimize=False)
                                blob = buf.getvalue()
                                dig = sha256(blob).hexdigest()
                                norm_item = (blob, dig, w, h)
                except Exception:
                    norm_item = None
                if ref_key is not None:
                    decoded_xobj_cache[ref_key] = norm_item
                if norm_item is None:
                    continue
                blob, dig, w, h = norm_item
                if dig in page_seen:
                    continue
                page_seen.add(dig)
                extracted.append(norm_item)
                # > 3 large images usually means tiled scan strips -> fall back to rendered page
                if len(extracted) > 3:
                    return []
            return extracted

        pdf_doc: pdfium.PdfDocument | None = None
        emit_order = 0
        try:
            for item in pending_pdf:
                page_no = item["page_no"]
                ch = item["chapter"]
                native_txt = item.get("page_native_text") or ""
                native_imgs = _extract_native_page_proof_images(reader.pages[item["p_idx"]], page_no)
                if native_imgs:
                    stats["native_xobject_images"] = stats.get("native_xobject_images", 0) + len(native_imgs)
                    multi = len(native_imgs) > 1
                    for img_i, (blob, digest, w, h) in enumerate(native_imgs, 1):
                        if digest in seen_hashes:
                            stats["skipped_small_or_dup"] += 1
                            continue
                        seen_hashes.add(digest)
                        emit_order += 1
                        cid = f"pdf_p{page_no:03d}_i{img_i}" if multi else f"pdf_p{page_no:03d}"
                        loc = f"第 {page_no} 页·图{img_i}（{ch}）" if multi else f"第 {page_no} 页（{ch}）"
                        candidates.append(
                            ProofImageCandidate(
                                candidate_id=cid,
                                order_index=emit_order,
                                chapter=ch,
                                nearby_text=_clean_line(item["nearby"], 140),
                                location=loc,
                                bucket=item["bucket"],
                                image_bytes=blob,
                                image_sha256=digest,
                                width=w,
                                height=h,
                                page_no=page_no,
                                page_native_text=native_txt,
                            )
                        )
                    continue

                # Fallback: full-page crisp 2.0x render when native /XObject extraction isn't applicable
                if pdf_doc is None:
                    pdf_doc = pdfium.PdfDocument(raw_bytes)
                page_obj = pdf_doc[item["p_idx"]]
                pil = page_obj.render(scale=2.0).to_pil().convert("RGB")
                buf = BytesIO()
                pil.save(buf, format="PNG", compress_level=1, optimize=False)
                blob = buf.getvalue()
                digest = sha256(blob).hexdigest()
                if digest in seen_hashes:
                    stats["skipped_small_or_dup"] += 1
                    prev_cand = seen_hash_cand.get(digest)
                    if prev_cand is not None and len(prev_cand.extra_locations) < 8:
                        nearby_tag = _clean_line(" / ".join(recent_texts[-2:]), 40) if loc_prefix.startswith("表") else ""
                        extra_loc = (
                            f"{current_chapter}（{loc_prefix} · {nearby_tag}）"
                            if nearby_tag
                            else f"{current_chapter}（{loc_prefix}）"
                        )
                        if extra_loc != prev_cand.location and extra_loc not in prev_cand.extra_locations:
                            prev_cand.extra_locations.append(extra_loc)
                    continue
                seen_hashes.add(digest)
                emit_order += 1
                candidates.append(
                    ProofImageCandidate(
                        candidate_id=f"pdf_p{page_no:03d}",
                        order_index=emit_order,
                        chapter=ch,
                        nearby_text=_clean_line(item["nearby"], 140),
                        location=f"第 {page_no} 页（{ch}）",
                        bucket=item["bucket"],
                        image_bytes=blob,
                        image_sha256=digest,
                        width=pil.width,
                        height=pil.height,
                        page_no=page_no,
                        page_native_text=native_txt,
                    )
                )
        finally:
            if pdf_doc is not None:
                pdf_doc.close()

    # Trim middle accounting-footnote pages ONLY for very long financial audit reports (> 35 image pages in one audit chapter):
    # keep first 14 pages (cover, audit opinion, balance sheet/income/cashflow/equity) + last 6 pages (firm license & CPA certs).
    audit_by_ch: dict[str, list[int]] = {}
    for idx_c, cand in enumerate(candidates):
        if any(k in cand.chapter for k in ("审计", "财务报告", "财务报表")):
            audit_by_ch.setdefault(cand.chapter, []).append(idx_c)
    drop_indices: set[int] = set()
    for idxs in audit_by_ch.values():
        if len(idxs) > 35:
            drop_indices.update(idxs[14:-6])
    if drop_indices:
        candidates = [c for idx_c, c in enumerate(candidates) if idx_c not in drop_indices]
        stats["skipped_audit_footnotes"] = stats.get("skipped_audit_footnotes", 0) + len(drop_indices)

    selected, dropped_docx_counts = _select_capped_proof_items(
        candidates,
        max_candidates=max_candidates,
        bucket_fn=lambda c: str(c.bucket),
        order_fn=lambda c: int(c.order_index),
        reserve_tech=include_technical_images,
    )
    if dropped_docx_counts:
        prev_dropped = stats.get("dropped_by_bucket") if isinstance(stats.get("dropped_by_bucket"), dict) else {}
        merged_drop = dict(prev_dropped)
        for bk, cnt in dropped_docx_counts.items():
            merged_drop[bk] = merged_drop.get(bk, 0) + cnt
        stats["dropped_by_bucket"] = merged_drop
        stats["candidates_dropped_count"] = sum(merged_drop.values())
    stats["selected_for_ocr"] = len(selected)
    return selected, stats


def _select_capped_proof_items(
    items: list[Any],
    *,
    max_candidates: int,
    bucket_fn: Callable[[Any], str],
    order_fn: Callable[[Any], int],
    reserve_tech: bool = False,
) -> tuple[list[Any], dict[str, int]]:
    """Select up to `max_candidates` proof items in priority order, reserving quota for `technical_spec`
    when enabled so 500+ bulk performance contract scans never starve product test reports to zero.

    Returns `(selected_in_reading_order, dropped_counts_by_bucket)`.
    """
    if len(items) <= max_candidates:
        return list(items), {}

    priority = {"credit": 0, "qualification": 1, "personnel": 2, "performance": 3, "technical_spec": 4, "other": 5}
    selected_ids: set[int] = set()
    chosen: list[Any] = []

    # Step 1: Always keep highest-priority core buckets first (credit, qualification, personnel)
    core_items = sorted(
        [it for it in items if bucket_fn(it) in {"credit", "qualification", "personnel"}],
        key=lambda it: (priority.get(bucket_fn(it), 9), order_fn(it)),
    )
    for it in core_items:
        if len(chosen) >= max_candidates:
            break
        selected_ids.add(id(it))
        chosen.append(it)

    # Step 2: Reserve bounded quota for `technical_spec` (test reports / spec sheets) before bulk performance
    if reserve_tech and len(chosen) < max_candidates:
        remaining = max_candidates - len(chosen)
        tech_items = sorted(
            [it for it in items if id(it) not in selected_ids and bucket_fn(it) == "technical_spec"],
            key=order_fn,
        )
        if tech_items:
            tech_quota = min(len(tech_items), max(25, max_candidates // 10), remaining)
            for it in tech_items[:tech_quota]:
                selected_ids.add(id(it))
                chosen.append(it)

    # Step 3: Fill remaining budget by standard priority (performance -> remaining technical_spec -> other)
    if len(chosen) < max_candidates:
        rest = sorted(
            [it for it in items if id(it) not in selected_ids],
            key=lambda it: (priority.get(bucket_fn(it), 9), order_fn(it)),
        )
        for it in rest[: max_candidates - len(chosen)]:
            selected_ids.add(id(it))
            chosen.append(it)

    chosen.sort(key=order_fn)
    dropped_by_bucket: dict[str, int] = {}
    for it in items:
        if id(it) not in selected_ids:
            bk = bucket_fn(it)
            dropped_by_bucket[bk] = dropped_by_bucket.get(bk, 0) + 1
    return chosen, dropped_by_bucket


# ---------------------------------------------------------------------------
# 3. Classify OCR'd Proof Pages & Evaluate Performance / Qual / Credit / Staff
# ---------------------------------------------------------------------------

def _detect_ocr_doc_kind(text: str, bucket_hint: str) -> str:
    norm = _norm(text)
    if any(k in norm for k in ("劳动合同", "聘用合同", "用人单位", "劳动者", "试用期")):
        return "labor_contract"
    if any(k in norm for k in ("居民身份证", "公民身份号码")):
        return "id_card"
    if any(k in norm for k in ("增值税专用发票", "增值税普通发票", "电子发票", "价税合计", "发票号码")):
        return "invoice"
    if any(k in norm for k in ("中标通知书", "成交通知书", "确定贵单位为中标人", "中标人名称")):
        return "award_notice"
    if any(k in norm for k in ("竣工验收", "完工验收", "交工验收", "验收报告", "验收证书", "工程验收单", "验收合格")):
        return "acceptance"
    if any(k in norm for k in ("业主评价", "履约评价", "良好履约证明")):
        return "owner_eval"
    if any(alias.lower() in norm.lower() for _, aliases in _CREDIT_SITES for alias in aliases) or any(
        k in norm for k in ("失信被执行人", "重大税收违法", "行政处罚", "经营异常名录")
    ):
        return "credit"
    if any(k in norm for k in ("社会保险", "参保证明", "养老保险", "缴费明细", "参保缴费", "社保个人权益")):
        return "social_security"
    if any(k in norm for k in ("建造师执业资格", "注册建造师", "安全生产考核合格证", "专业技术职务", "职称证书", "职业资格证书", "岗位证书", "特种作业操作证")):
        return "personnel_cert"
    if any(pat.search(norm) for _, pat in _QUAL_DOC_PATTERNS):
        return "qualification"
    if any(k in norm for k in ("合同协议书", "发包人", "承包人", "甲方", "乙方", "合同金额", "合同价款", "合同编号", "签订日期")):
        return "contract"
    if bucket_hint == "performance":
        return "contract"
    if bucket_hint == "credit":
        return "credit"
    if bucket_hint == "qualification":
        return "qualification"
    if bucket_hint == "personnel":
        return "personnel_cert"
    return "other"


def _extract_contract_title_and_client(text: str, nearby: str) -> tuple[str, str]:
    norm = _norm(text)
    title = ""
    client = ""
    for pat in (
        r"(?:工程名称|项目名称|合同名称|标段名称)\s*[:：]\s*([^\n]{4,70})",
        r"《([^》]{4,60}(?:合同|协议|工程|项目|服务|采购)[^》]{0,20})》",
    ):
        m = re.search(pat, norm)
        if m:
            title = m.group(1).strip(" 。；;，,")
            break
    if not title:
        for ln in [x.strip() for x in norm.splitlines() if 6 <= len(x.strip()) <= 65]:
            if any(k in ln for k in ("项目", "工程", "服务", "检修", "安装", "采购", "合同")):
                title = ln
                break
    if not title and nearby:
        title = nearby.split("/")[-1].strip()[:60]

    for pat in (
        r"(?:甲方|发包人|采购人|招标人|委托人|购买方名称|买方)\s*(?:（[^）]{0,10}）)?\s*[:：]\s*([^\n]{3,50})",
    ):
        m = re.search(pat, norm)
        if m:
            cand = m.group(1).strip(" 。；;，,（(")
            if len(cand) >= 3:
                client = cand
                break
    return _clean_line(title, 90), _clean_line(client, 60)


def _extract_claimed_performance_rows(view) -> list[dict[str, Any]]:
    """Extract performance rows from bid summary tables (works even with zero OCR)."""
    rows_out: list[dict[str, Any]] = []
    if view is None:
        return rows_out
    for tbl in getattr(view, "tables", ()):
        if not tbl.rows or len(tbl.rows) < 2:
            continue
        header = " ".join(tbl.rows[0])
        if not any(k in header for k in ("业绩", "合同名称", "项目名称", "工程名称")) or not any(
            k in header for k in ("金额", "合同价", "甲方", "发包人", "签订", "时间", "日期")
        ):
            continue
        # Map column indices
        cols = [c.strip() for c in tbl.rows[0]]
        idx_title = next((i for i, c in enumerate(cols) if any(k in c for k in ("项目名称", "工程名称", "合同名称", "业绩名称"))), None)
        idx_client = next((i for i, c in enumerate(cols) if any(k in c for k in ("甲方", "发包人", "业主", "建设单位", "委托方", "采购人"))), None)
        idx_amt = next((i for i, c in enumerate(cols) if any(k in c for k in ("金额", "合同价", "价款", "造价"))), None)
        idx_date = next((i for i, c in enumerate(cols) if any(k in c for k in ("时间", "日期", "年份", "完工", "竣工", "签订"))), None)
        if idx_title is None:
            continue
        header_is_wan = idx_amt is not None and ("万" in cols[idx_amt])
        for r_idx, row in enumerate(tbl.rows[1:], 2):
            if idx_title >= len(row):
                continue
            title = _clean_line(row[idx_title], 90)
            if len(title) < 4 or any(k in title for k in ("合计", "总计", "小计", "注：")):
                continue
            client = _clean_line(row[idx_client], 60) if (idx_client is not None and idx_client < len(row)) else ""
            amt_wan: float | None = None
            if idx_amt is not None and idx_amt < len(row):
                raw_amt = _norm(row[idx_amt]).replace(",", "").replace("，", "").strip()
                amt_wan = _parse_amount_wan(raw_amt)
                if amt_wan is None:
                    m_num = re.search(r"(\d+(?:\.\d{1,4})?)", raw_amt)
                    if m_num:
                        v = float(m_num.group(1))
                        amt_wan = round(v if (header_is_wan or v < 50000) else v / 10000.0, 4)
            dt_found = _extract_dates(row[idx_date]) if (idx_date is not None and idx_date < len(row)) else []
            rows_out.append({
                "title": title,
                "client": client,
                "claimed_amount_wan": amt_wan,
                "claimed_date": dt_found[0].isoformat() if dt_found else None,
                "location": f"{tbl.chapter} · 表{tbl.index}行{r_idx}",
            })
    return rows_out[:40]


def _extract_claimed_key_personnel(view) -> list[dict[str, Any]]:
    """Extract key personnel names & roles from bid tables (zero-library standalone)."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    if view is None:
        return found
    for tbl in getattr(view, "tables", ()):
        if not tbl.rows:
            continue
        flat = " ".join(" ".join(r) for r in tbl.rows[:3])
        if not any(k in flat for k in ("项目经理", "项目负责人", "技术负责人", "拟委任", "项目管理机构", "主要人员")):
            continue
        # Columnar personnel table
        header = tbl.rows[0]
        idx_name = next((i for i, c in enumerate(header) if "姓名" in c), None)
        idx_role = next((i for i, c in enumerate(header) if any(k in c for k in ("职务", "岗位", "拟任", "角色"))), None)
        if idx_name is not None and idx_role is not None:
            for r_idx, row in enumerate(tbl.rows[1:], 2):
                if max(idx_name, idx_role) >= len(row):
                    continue
                role_txt = _norm(row[idx_role]).strip()
                name_txt = _norm(row[idx_name]).strip()
                if not re.fullmatch(r"[\u4e00-\u9fff]{2,4}", name_txt):
                    continue
                matched_role = next((r for r, pat in _KEY_ROLE_PATTERNS if pat.search(role_txt)), role_txt[:20])
                key = (matched_role, name_txt)
                if key not in seen:
                    seen.add(key)
                    found.append({"role": matched_role, "name": name_txt, "location": f"{tbl.chapter} · 表{tbl.index}行{r_idx}"})
        else:
            # Key-value resume table (e.g. "姓名 | 张三")
            role_label = next((r for r, pat in _KEY_ROLE_PATTERNS if pat.search(tbl.chapter + " " + flat)), "核心人员")
            for r_idx, row in enumerate(tbl.rows, 1):
                for c_idx, cell in enumerate(row[:-1]):
                    if re.fullmatch(r"姓\s*名", _norm(cell).strip()):
                        cand_name = _norm(row[c_idx + 1]).strip()
                        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", cand_name):
                            key = (role_label, cand_name)
                            if key not in seen:
                                seen.add(key)
                                found.append({"role": role_label, "name": cand_name, "location": f"{tbl.chapter} · 表{tbl.index}行{r_idx}"})
    return found[:15]


def _token_overlap(a: str, b: str) -> float:
    sa = set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{3,}", _norm(a).lower()))
    sb = set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{3,}", _norm(b).lower()))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(min(len(sa), len(sb)))


def _ocr_failure_findings(failed_items: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Reading failures survive replacement of the semantic conclusions for their check."""
    by_check: dict[str, list[str]] = {}
    for item in failed_items:
        check = {
            "personnel": "proof_personnel_consistency",
            "performance": "proof_performance_suitability",
            "technical_spec": "ai_body_semantics",
        }.get(item.get("bucket"), "proof_qual_and_credit")
        by_check.setdefault(check, []).append(item.get("location") or item.get("candidate_id") or "扫描证明页")
    findings = []
    for check, locations in by_check.items():
        for start in range(0, len(locations), 6):
            group = locations[start:start + 6]
            findings.append({
                "check_id": check,
                "category": "proof_ocr",
                "source": "ocr_failure",
                "severity": "warning",
                "title": f"有 {len(group)} 张扫描证明图未能识别文字，未完成原件核验",
                "location": "、".join(group),
                "detail": "这些扫描页未取得可核对的文字，不能据此认定证明缺失、已核验或参数不符合。",
                "snippet": "",
                "suggestion": "请人工核查上述原图的清晰度、内容一致性与有效期。",
            })
    return findings


def audit_bid_proofs(
    raw_bytes: bytes,
    source_format: str,
    *,
    view: Any,
    doc: Document | None = None,
    tender_criteria: dict[str, Any] | None = None,
    bid_deadline: date | None = None,
    store: LocalStore | None = None,
    run_ocr: bool = True,
    max_ocr_images: int = DEFAULT_MAX_OCR_IMAGES,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    include_ocr_pages: bool = False,
    progress: Any = None,
) -> dict[str, Any]:
    """Run zero-library proof & performance verification using configured OCR engine + deterministic checks."""
    criteria = tender_criteria or {}
    eff_deadline = bid_deadline
    if eff_deadline is None and criteria.get("bid_deadline"):
        try:
            eff_deadline = date.fromisoformat(str(criteria["bid_deadline"])[:10])
        except ValueError:
            eff_deadline = None
    ref_date = eff_deadline or date.today()

    announcement_date: date | None = None
    if criteria.get("announcement_date"):
        try:
            announcement_date = date.fromisoformat(str(criteria["announcement_date"])[:10])
        except ValueError:
            announcement_date = None

    include_tech_imgs = bool(
        (criteria.get("technical_spec_requirements") or {}).get("has_product_param_requirements")
    )
    if progress is not None and run_ocr and max_ocr_images > 0:
        progress.update_ocr_prepare("正在整理扫描证明页…", "自动跳过非关键示意图与冗长审计附注", percent=24)
    if not run_ocr or max_ocr_images <= 0:
        candidates = []
        img_stats = {
            "total_images_seen": 0,
            "skipped_small_or_dup": 0,
            "skipped_technical_diagrams": 0,
            "selected_for_ocr": 0,
            "candidates_total": 0,
            "extraction_skipped_reason": "ocr_disabled",
        }
    else:
        candidates, img_stats = extract_bid_proof_candidates(
            raw_bytes,
            source_format,
            doc=doc,
            max_candidates=max_ocr_images,
            include_technical_images=include_tech_imgs,
        )

    cfg_engine = configured_audit_vision_engine() if ocr_transport is None else "intranet_paddle"
    use_deepseek_vision = cfg_engine in {"deepseek", "deepseek_vision"}
    use_dashscope = cfg_engine == "dashscope"
    ocr_url = intranet_ocr_url()
    dsv_status = deepseek_vision_status() if use_deepseek_vision else {"ok": False, "configured": False, "model": ""}
    ds_status = dashscope_ocr_status() if use_dashscope else {"ok": False, "configured": False, "model": ""}
    if use_deepseek_vision:
        active_engine = "deepseek"
        active_model = str(dsv_status.get("model") or DEEPSEEK_DIRECT_MODEL)
        endpoint_ready = bool(dsv_status.get("ok"))
        engine_label = "DeepSeek 多模态看图"
    elif use_dashscope:
        active_engine = "dashscope"
        active_model = str(ds_status.get("model") or "qwen3.5-ocr")
        endpoint_ready = bool(ds_status.get("ok"))
        engine_label = "百炼 OCR"
    else:
        active_engine = "intranet_paddle"
        active_model = "intranet_paddle"
        endpoint_ready = bool(ocr_url or ocr_transport is not None)
        engine_label = "内网 GPU OCR"

    ocr_summary: dict[str, Any] = {
        "enabled": bool(run_ocr),
        "engine": active_engine,
        "model": active_model,
        "endpoint_configured": endpoint_ready,
        "status": "skipped" if (not run_ocr or max_ocr_images <= 0) else ("unconfigured" if not endpoint_ready else "ready"),
        "candidates_total": img_stats["total_images_seen"],
        "candidates_selected": img_stats["selected_for_ocr"],
        "candidates_dropped_count": int(img_stats.get("candidates_dropped_count") or 0),
        "candidates_dropped_by_bucket": dict(img_stats.get("dropped_by_bucket") or {}),
        "skipped_technical_diagrams": int(img_stats.get("skipped_technical_diagrams") or 0),
        "extraction_capped": bool(img_stats.get("extraction_capped")),
        "extraction_skipped_reason": str(img_stats.get("extraction_skipped_reason") or ""),
        "technical_param_ocr_enabled": include_tech_imgs,
        "recognized_count": 0,
        "cached_count": 0,
        "failed_count": 0,
        "failed_locations": [],
        "estimated_cny": 0.0,
        "unreachable": False,
        "budget_exceeded": False,
        "budget_stopped_count": 0,
        "message": "",
    }

    failed_items: list[dict[str, str]] = []
    ocr_records: list[dict[str, Any]] = []
    budget_hit = threading.Event()
    budget_stopped = 0
    if run_ocr and candidates and endpoint_ready:
        # Quick pre-check health when using intranet LAN so unreachable LAN doesn't stall
        reachable = True
        if active_engine == "intranet_paddle" and ocr_transport is None:
            health = check_intranet_ocr_health(ocr_url, timeout=3.0)
            if not health.get("ok"):
                reachable = False
                ocr_summary["status"] = "unreachable"
                ocr_summary["unreachable"] = True
                ocr_summary["message"] = "内网识图服务暂时无法连接，本次已跳过扫描图识别。"
        if reachable:
            results_map: dict[int, dict[str, Any]] = {}
            consecutive_unreachable = 0

            def _worker(cand: ProofImageCandidate) -> tuple[int, dict[str, Any]]:
                if active_engine == "deepseek" and budget_hit.is_set():
                    return cand.order_index, {
                        "status": "budget_exceeded",
                        "text": "",
                        "items": [],
                        "avg_score": None,
                        "quality_reasons": [],
                        "math_issues": [],
                        "cached": False,
                        "estimated_cny": 0.0,
                        "image_sha256": cand.image_sha256,
                        "error_code": "assistant_budget_exceeded",
                    }
                if active_engine == "deepseek":
                    res = ocr_image_bytes_deepseek_vision(
                        cand.image_bytes,
                        store=store,
                        label=f"{cand.candidate_id}.png",
                        bucket_hint=cand.bucket,
                    )
                elif active_engine == "dashscope":
                    res = ocr_image_bytes_dashscope(
                        cand.image_bytes,
                        store=store,
                        label=f"{cand.candidate_id}.png",
                    )
                else:
                    res = ocr_image_bytes_intranet(
                        cand.image_bytes,
                        store=store,
                        base_url=ocr_url if ocr_url else None,
                        transport=ocr_transport,
                        label=f"{cand.candidate_id}.png",
                    )
                return cand.order_index, res

            workers = 10 if active_engine == "deepseek" else (6 if active_engine == "dashscope" else 3)
            total_cands = len(candidates)
            completed_cands = 0
            if progress is not None:
                skipped_note = (
                    f"（已跳过 {img_stats['skipped_audit_footnotes']} 页审计附注）"
                    if img_stats.get("skipped_audit_footnotes")
                    else ""
                )
                progress.update_ocr_prepare(
                    f"开始识别 {total_cands} 张扫描证明图…",
                    f"共 {total_cands} 页{skipped_note}，正在并发识别",
                    percent=26,
                )
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_worker, c) for c in candidates]
                for fut in as_completed(futures):
                    idx, res = fut.result()
                    results_map[idx] = res
                    completed_cands += 1
                    if res["status"] == "ok":
                        ocr_summary["recognized_count"] += 1
                        ocr_summary["estimated_cny"] = round(
                            float(ocr_summary["estimated_cny"]) + float(res.get("estimated_cny") or 0.0),
                            6,
                        )
                        if res.get("cached"):
                            ocr_summary["cached_count"] += 1
                    elif res["status"] == "budget_exceeded":
                        budget_hit.set()
                        budget_stopped += 1
                        ocr_summary["failed_count"] += 1
                    elif res["status"] == "unreachable":
                        ocr_summary["failed_count"] += 1
                        consecutive_unreachable += 1
                    else:
                        ocr_summary["failed_count"] += 1
                    if progress is not None and (completed_cands == 1 or completed_cands % 2 == 0 or completed_cands == total_cands):
                        progress.update_ocr_progress(
                            done=completed_cands,
                            total=total_cands,
                            cached=ocr_summary["cached_count"],
                            estimated_cny=float(ocr_summary["estimated_cny"]),
                            engine_label=engine_label,
                        )

            for cand in candidates:
                res = results_map.get(cand.order_index)
                if not res or res["status"] != "ok":
                    failed_items.append({
                        "candidate_id": cand.candidate_id,
                        "location": cand.location,
                        "bucket": cand.bucket,
                        "error_code": str((res or {}).get("error_code") or (res or {}).get("status") or "ocr_failed"),
                    })
                    continue
                ocr_txt = str(res.get("text") or "").strip()
                native_hdr = _norm(cand.page_native_text or "").strip()
                if native_hdr:
                    # Keep page's native Word heading/table (e.g. `姓名 | 某人员 | 职务 | 安全员`) alongside native XObject scan
                    hdr_probe = re.sub(r"\s+", "", native_hdr)[:24]
                    if hdr_probe and hdr_probe not in re.sub(r"\s+", "", ocr_txt):
                        ocr_txt = f"[页面原生文字]\n{native_hdr}\n[扫描原图OCR]\n{ocr_txt}" if ocr_txt else native_hdr
                # A technical test report may contain invoice or contract wording.
                # Keep it out of business-proof verdicts, including rule fallback.
                doc_kind = "technical_spec" if cand.bucket == "technical_spec" else _detect_ocr_doc_kind(ocr_txt, cand.bucket)
                # Standalone audit sensitive-data redaction is scoped to current bid pricing only
                # (enforced downstream by pricing-page stripping & verify_no_bid_pricing_leaked).
                redacted_text = ocr_txt
                ocr_records.append({
                    "candidate_id": cand.candidate_id,
                    "order_index": cand.order_index,
                    "paragraph_index": cand.paragraph_index,
                    "docx_placement": cand.docx_placement,
                    "image_px": [cand.width, cand.height],
                    "page_no": cand.page_no,
                    "chapter": cand.chapter,
                    "location": cand.location,
                    "extra_locations": list(cand.extra_locations),
                    "nearby_text": cand.nearby_text,
                    "bucket": cand.bucket,
                    "doc_kind": doc_kind,
                    "image_sha256": res["image_sha256"],
                    "avg_score": res.get("avg_score"),
                    "quality_reasons": res.get("quality_reasons") or [],
                    "math_issues": res.get("math_issues") or [],
                    "has_red_seal": bool(res.get("has_red_seal")),
                    "raw_text": ocr_txt,
                    "redacted_text": redacted_text,
                    "redacted_excerpt": _clean_line(redacted_text, 240),
                })

            ocr_summary["budget_exceeded"] = bool(budget_hit.is_set())
            ocr_summary["budget_stopped_count"] = int(budget_stopped)
            if ocr_summary["recognized_count"] > 0:
                ocr_summary["status"] = "completed"
                if active_engine in {"deepseek", "dashscope"}:
                    ocr_summary["message"] = (
                        f"已识别 {ocr_summary['recognized_count']} 张扫描证明图"
                        f"（复用缓存 {ocr_summary['cached_count']} 张）"
                    )
                else:
                    ocr_summary["message"] = (
                        f"已识别 {ocr_summary['recognized_count']} 张扫描证明图"
                        f"（复用缓存 {ocr_summary['cached_count']} 张 · 内网识别）"
                    )
                if budget_hit.is_set():
                    ocr_summary["message"] += "；已达到当前费用保护上限，剩余扫描页已自动暂停识别，请核对费用上限或人工查看原图。"
            elif budget_hit.is_set():
                ocr_summary["status"] = "budget_exceeded"
                ocr_summary["message"] = "已达到当前费用保护上限，扫描证明图已自动暂停识别，请调整预算上限后复审或人工核对原图。"
            elif consecutive_unreachable > 0:
                ocr_summary["status"] = "unreachable"
                ocr_summary["unreachable"] = True
                ocr_summary["message"] = "扫描图识别服务连接失败，已基于正文与表格完成核验。"
            else:
                ocr_summary["status"] = "failed"
                ocr_summary["message"] = "扫描证明图识别未能提取有效文字，请人工抽查扫描件清晰度。"
    elif not run_ocr or max_ocr_images <= 0:
        ocr_summary["status"] = "skipped"
        ocr_summary["message"] = "本次未开启扫描件自动识图核验。"
    elif not candidates:
        ocr_summary["status"] = "no_images"
        ocr_summary["message"] = "未在标书中检出需 OCR 识别的扫描证明图（已基于正文与表格执行核验）。"
    else:
        ocr_summary["message"] = "当前未配置扫描图识别服务，本次仅基于正文与表格完成核验。"

    if failed_items:
        ocr_summary["failed_locations"] = [fi["location"] for fi in failed_items[:12]]

    findings = _ocr_failure_findings(failed_items)

    # ------------------------------------------------------------------
    # A. Performance Suitability Audit (Summary Table + OCR Proof Bundles)
    # ------------------------------------------------------------------
    perf_req = criteria.get("performance_requirements") or {}
    req_proof_mode = str(perf_req.get("proof_match_mode") or "").strip().lower()
    if req_proof_mode not in {"any", "all"}:
        req_proof_mode = infer_perf_proof_match_mode(
            " ".join(str(x) for x in (perf_req.get("excerpts") or [])),
            list(perf_req.get("required_proofs") or []),
        )
    req_since: date | None = None
    if perf_req.get("since_date"):
        try:
            req_since = date.fromisoformat(str(perf_req["since_date"])[:10])
        except ValueError:
            req_since = None
    req_min_wan = perf_req.get("min_amount_wan")
    req_min_count = perf_req.get("min_count")
    req_proofs: list[str] = list(perf_req.get("required_proofs") or [])
    req_keywords: list[str] = list(perf_req.get("scope_keywords") or [])

    claimed_rows = _extract_claimed_performance_rows(view)
    perf_ocr_pages = [r for r in ocr_records if r["doc_kind"] in {"contract", "award_notice", "acceptance", "invoice", "owner_eval"}]

    # Group OCR performance pages into bundles
    ocr_bundles: list[dict[str, Any]] = []
    for rec in perf_ocr_pages:
        title, client = _extract_contract_title_and_client(rec["raw_text"], rec["nearby_text"])
        amt_wan = _parse_amount_wan(rec["raw_text"])
        dates = _extract_dates(rec["raw_text"])
        primary_dt = max(dates) if dates else None

        # Attach to previous bundle if same chapter & closely related
        # (supporting docs like invoice/acceptance/award_notice, OR continuation price/signature pages of same contract)
        attached = None
        if ocr_bundles:
            prev = ocr_bundles[-1]
            same_chapter = prev["chapter"] == rec["chapter"]
            close_order = (rec["order_index"] - prev["last_order"]) <= 3
            has_explicit_title = bool(re.search(r"(?:工程名称|项目名称|合同名称|标段名称)\s*[:：]", _norm(rec["raw_text"])))
            same_title = bool(title and prev["title"] and _token_overlap(title, prev["title"]) >= 0.5)
            is_supporting = (
                rec["doc_kind"] in {"award_notice", "acceptance", "invoice", "owner_eval"}
                and rec["doc_kind"] not in prev["proof_types"]
            )
            is_contract_continuation = (
                rec["doc_kind"] == "contract"
                and "contract" in prev["proof_types"]
                and same_chapter
                and close_order
                and not has_explicit_title
                and (prev["ocr_amount_wan"] is None or prev["ocr_date"] is None)
            )
            if same_title or (same_chapter and close_order and is_supporting) or is_contract_continuation:
                attached = prev

        if attached is None:
            ocr_bundles.append({
                "title": title or rec["nearby_text"] or f"扫描业绩 #{len(ocr_bundles) + 1}",
                "client": client,
                "chapter": rec["chapter"],
                "last_order": rec["order_index"],
                "ocr_amount_wan": amt_wan,
                "ocr_date": primary_dt.isoformat() if primary_dt else None,
                "proof_types": [rec["doc_kind"]],
                "locations": [rec["location"]],
                "redacted_excerpts": [rec["redacted_excerpt"]] if rec["redacted_excerpt"] else [],
                "math_issues": list(rec["math_issues"]),
                "quality_reasons": list(rec["quality_reasons"]),
                "full_redacted_text": rec["redacted_excerpt"],
            })
        else:
            attached["last_order"] = rec["order_index"]
            if rec["doc_kind"] not in attached["proof_types"]:
                attached["proof_types"].append(rec["doc_kind"])
            if rec["location"] not in attached["locations"]:
                attached["locations"].append(rec["location"])
            if not attached["title"] and title:
                attached["title"] = title
            if not attached["client"] and client:
                attached["client"] = client
            if amt_wan is not None and (attached["ocr_amount_wan"] is None or rec["doc_kind"] == "contract"):
                attached["ocr_amount_wan"] = amt_wan
            if primary_dt is not None and (attached["ocr_date"] is None or rec["doc_kind"] in {"contract", "acceptance"}):
                attached["ocr_date"] = primary_dt.isoformat()
            if rec["redacted_excerpt"] and len(attached["redacted_excerpts"]) < 3:
                attached["redacted_excerpts"].append(rec["redacted_excerpt"])
                attached["full_redacted_text"] += " " + rec["redacted_excerpt"]
            attached["math_issues"].extend(rec["math_issues"])
            attached["quality_reasons"].extend(rec["quality_reasons"])

    # Reconcile claimed performance table rows with OCR bundles
    performance_items: list[dict[str, Any]] = []
    used_bundles: set[int] = set()

    def _build_perf_verdict(
        *,
        idx: int,
        title: str,
        client: str,
        claimed_wan: float | None,
        ocr_wan: float | None,
        claimed_date: str | None,
        ocr_date: str | None,
        proof_types: list[str],
        locations: list[str],
        excerpts: list[str],
        math_issues: list[dict],
        quality_reasons: list[str],
        source_mode: str,
    ) -> dict[str, Any]:
        eff_wan = ocr_wan if ocr_wan is not None else claimed_wan
        eff_date_str = ocr_date or claimed_date
        eff_date: date | None = None
        if eff_date_str:
            try:
                eff_date = date.fromisoformat(eff_date_str[:10])
            except ValueError:
                eff_date = None

        issues_fail: list[str] = []
        issues_warn: list[str] = []

        # 1. Date window check
        date_status = "unknown"
        if req_since is not None:
            if eff_date is None:
                date_status = "unknown"
                issues_warn.append(f"未识别到明确签订/完工日期（招标要求 {req_since.isoformat()} 起）")
            elif eff_date < req_since:
                date_status = "fail"
                issues_fail.append(f"业绩日期 {eff_date.isoformat()} 早于招标要求起算日 {req_since.isoformat()}")
            else:
                date_status = "pass"
        elif eff_date is not None:
            date_status = "pass"

        # 2. Single-contract amount check
        amount_status = "unknown"
        if req_min_wan is not None:
            if eff_wan is None:
                amount_status = "unknown"
                issues_warn.append(f"未识别到合同金额（招标门槛 ≥ {req_min_wan} 万元）")
            elif eff_wan + 1e-6 < float(req_min_wan):
                amount_status = "fail"
                issues_fail.append(f"合同金额 {eff_wan:.2f} 万元低于招标单笔门槛 {req_min_wan} 万元")
            else:
                amount_status = "pass"
        elif eff_wan is not None:
            amount_status = "pass"

        # 3. Table vs OCR amount cross-check (VAT tax-basis aware)
        table_match_status = "unknown"
        if claimed_wan is not None and ocr_wan is not None and claimed_wan > 0:
            rel_diff = abs(claimed_wan - ocr_wan) / max(claimed_wan, ocr_wan)
            if rel_diff > 0.05:
                is_vat_diff, vat_rate = is_vat_tax_basis_difference(claimed_wan, ocr_wan)
                if is_vat_diff:
                    table_match_status = "warning"
                    issues_warn.append(
                        f"业绩表填报金额（{claimed_wan:.2f}万）与扫描原件金额（{ocr_wan:.2f}万）相差约 {vat_rate}%，"
                        "疑似含税/不含税口径不一致，请核对并统一全表填报口径"
                    )
                else:
                    table_match_status = "fail"
                    issues_fail.append(f"业绩表填报金额（{claimed_wan:.2f}万）与扫描原件识别金额（{ocr_wan:.2f}万）偏差超过 5%")
            else:
                table_match_status = "pass"

        # 4. Required proof bundle check (respecting 'any' vs 'all' tender wording)
        missing_proofs: list[str] = []
        proof_bundle_status = "unknown"
        if req_proofs:
            if not proof_types and ocr_summary["status"] != "completed":
                proof_bundle_status = "unknown"
            elif req_proof_mode == "any":
                if any(p in proof_types for p in req_proofs):
                    proof_bundle_status = "pass"
                else:
                    missing_proofs = list(req_proofs)
                    proof_bundle_status = "warning"
                    issues_warn.append(
                        "未在扫描件中检出招标要求的任一支撑件：" + " 或 ".join(_PROOF_LABELS.get(p, p) for p in req_proofs)
                    )
            else:
                missing_proofs = [p for p in req_proofs if p not in proof_types]
                if missing_proofs:
                    proof_bundle_status = "warning"
                    issues_warn.append(
                        "未在扫描件中检出招标要求的支撑件：" + "、".join(_PROOF_LABELS.get(p, p) for p in missing_proofs)
                    )
                else:
                    proof_bundle_status = "pass"
        elif proof_types:
            proof_bundle_status = "pass"

        # 5. Scope keyword relevance
        text_for_kw = f"{title} {client} {' '.join(excerpts)}".lower()
        matched_kws = [kw for kw in req_keywords if kw.lower() in text_for_kw]
        if req_keywords:
            if matched_kws:
                relevance = "high" if len(matched_kws) >= 2 else "medium"
            else:
                relevance = "low"
                issues_warn.append(f"标题与摘要未直接命中招标领域关键词（{'/'.join(req_keywords[:4])}），建议人工或 AI 复核相关性")
        else:
            relevance = "unknown"

        for mi in math_issues[:2]:
            issues_warn.append(mi.get("message") or "原件金额勾稽异常")
        for qr in quality_reasons[:2]:
            if qr not in issues_warn:
                issues_warn.append(qr)

        if issues_fail:
            verdict = "likely_unqualified"
        elif issues_warn:
            verdict = "needs_review"
        else:
            verdict = "preliminary_pass"

        return {
            "item_id": f"perf_{idx:02d}",
            "title": title,
            "client": client,
            "source_mode": source_mode,
            "claimed_amount_wan": claimed_wan,
            "ocr_amount_wan": ocr_wan,
            "effective_amount_wan": eff_wan,
            "claimed_date": claimed_date,
            "ocr_date": ocr_date,
            "effective_date": eff_date.isoformat() if eff_date else None,
            "proof_types": proof_types,
            "proof_labels": [_PROOF_LABELS.get(p, p) for p in proof_types],
            "missing_proofs": missing_proofs,
            "missing_proof_labels": [_PROOF_LABELS.get(p, p) for p in missing_proofs],
            "date_status": date_status,
            "amount_status": amount_status,
            "table_match_status": table_match_status,
            "proof_bundle_status": proof_bundle_status,
            "keyword_relevance": relevance,
            "matched_keywords": matched_kws,
            "verdict": verdict,
            "fail_reasons": issues_fail,
            "warn_reasons": issues_warn,
            "locations": locations,
            "redacted_excerpts": excerpts[:2],
        }

    for row in claimed_rows:
        best_idx = None
        best_score = 0.0
        for b_idx, b in enumerate(ocr_bundles):
            if b_idx in used_bundles:
                continue
            sc = _token_overlap(row["title"], b["title"] + " " + b["full_redacted_text"])
            if row["claimed_amount_wan"] and b["ocr_amount_wan"]:
                if abs(row["claimed_amount_wan"] - b["ocr_amount_wan"]) / max(row["claimed_amount_wan"], b["ocr_amount_wan"]) <= 0.05:
                    sc += 0.35
            if sc > best_score:
                best_score = sc
                best_idx = b_idx
        if best_idx is not None and best_score >= 0.30:
            used_bundles.add(best_idx)
            b = ocr_bundles[best_idx]
            item = _build_perf_verdict(
                idx=len(performance_items) + 1,
                title=row["title"],
                client=row["client"] or b["client"],
                claimed_wan=row["claimed_amount_wan"],
                ocr_wan=b["ocr_amount_wan"],
                claimed_date=row["claimed_date"],
                ocr_date=b["ocr_date"],
                proof_types=b["proof_types"],
                locations=[row["location"], *b["locations"]],
                excerpts=b["redacted_excerpts"],
                math_issues=b["math_issues"],
                quality_reasons=b["quality_reasons"],
                source_mode="table_and_ocr",
            )
        else:
            item = _build_perf_verdict(
                idx=len(performance_items) + 1,
                title=row["title"],
                client=row["client"],
                claimed_wan=row["claimed_amount_wan"],
                ocr_wan=None,
                claimed_date=row["claimed_date"],
                ocr_date=None,
                proof_types=[],
                locations=[row["location"]],
                excerpts=[],
                math_issues=[],
                quality_reasons=["业绩汇总表列报项尚未匹配到对应扫描合同/发票原件，请人工核查附件页"] if ocr_summary["status"] == "completed" else [],
                source_mode="table_only",
            )
        performance_items.append(item)

    for b_idx, b in enumerate(ocr_bundles):
        if b_idx in used_bundles:
            continue
        item = _build_perf_verdict(
            idx=len(performance_items) + 1,
            title=b["title"],
            client=b["client"],
            claimed_wan=None,
            ocr_wan=b["ocr_amount_wan"],
            claimed_date=None,
            ocr_date=b["ocr_date"],
            proof_types=b["proof_types"],
            locations=b["locations"],
            excerpts=b["redacted_excerpts"],
            math_issues=b["math_issues"],
            quality_reasons=b["quality_reasons"],
            source_mode="ocr_only",
        )
        performance_items.append(item)

    # Emit performance-level findings
    for item in performance_items:
        if item["verdict"] == "likely_unqualified":
            findings.append({
                "check_id": "proof_performance_suitability",
                "category": "proof_ocr",
                "severity": "blocker",
                "title": f"业绩疑似不满足招标条件：{item['title'][:36]}",
                "location": " / ".join(item["locations"][:2]),
                "detail": "；".join(item["fail_reasons"]),
                "snippet": item["redacted_excerpts"][0] if item["redacted_excerpts"] else "",
                "suggestion": "请核对原件金额、签订/完工日期或更换符合招标门槛的类似业绩。",
            })
        elif item["verdict"] == "needs_review" and item["missing_proof_labels"]:
            findings.append({
                "check_id": "proof_performance_suitability",
                "category": "proof_ocr",
                "severity": "warning",
                "title": f"业绩支撑件待补核：{item['title'][:36]}",
                "location": " / ".join(item["locations"][:2]),
                "detail": "；".join(item["warn_reasons"][:2]),
                "snippet": item["redacted_excerpts"][0] if item["redacted_excerpts"] else "",
                "suggestion": "请对照招标要求补齐缺失的中标通知书/验收证明/发票扫描件并人工复核。",
            })

    if req_min_count is not None:
        qual_count = sum(1 for x in performance_items if x["verdict"] != "likely_unqualified")
        if qual_count < int(req_min_count):
            findings.append({
                "check_id": "proof_performance_suitability",
                "category": "proof_ocr",
                "severity": "blocker" if (performance_items or ocr_summary["status"] == "completed") else "warning",
                "title": f"有效/待核业绩数量可能不足（检出 {qual_count} 项，招标要求 ≥ {req_min_count} 项）",
                "location": "业绩章节",
                "detail": f"招标文件要求不少于 {req_min_count} 项符合条件的类似业绩，当前标书中未触犯硬门槛的业绩共 {qual_count} 项。",
                "snippet": "",
                "suggestion": "请核查是否遗漏粘贴业绩合同或存在超期/金额不足的业绩。",
            })

    # ------------------------------------------------------------------
    # B. Qualification & License Expiry Check (OCR, zero-library)
    # ------------------------------------------------------------------
    qualification_items: list[dict[str, Any]] = []
    for rec in ocr_records:
        if rec["doc_kind"] != "qualification":
            continue
        doc_label = next((name for name, pat in _QUAL_DOC_PATTERNS if pat.search(rec["raw_text"])), "企业证照")
        is_long_term, valid_through = _extract_expiry_from_text(rec["raw_text"])

        status = "unknown"
        note = "未识别到明确有效期截止日，请目视复核原图"
        if is_long_term:
            status = "pass"
            note = "长期有效"
        elif valid_through is not None:
            if valid_through < ref_date:
                status = "expired"
                note = f"有效期至 {valid_through.isoformat()}，已早于基准/开标日期 {ref_date.isoformat()}"
                findings.append({
                    "check_id": "proof_qual_and_credit",
                    "category": "proof_ocr",
                    "severity": "blocker",
                    "title": f"扫描证照已过期：{doc_label}",
                    "location": rec["location"],
                    "detail": note,
                    "snippet": rec["redacted_excerpt"],
                    "suggestion": "请立即替换为最新有效期的证照扫描件，避免资格审查废标。",
                })
            elif valid_through <= ref_date + timedelta(days=30):
                status = "expiring_soon"
                note = f"有效期至 {valid_through.isoformat()}（距开标/当前不足 30 天）"
                findings.append({
                    "check_id": "proof_qual_and_credit",
                    "category": "proof_ocr",
                    "severity": "warning",
                    "title": f"扫描证照临近到期：{doc_label}",
                    "location": rec["location"],
                    "detail": note,
                    "snippet": rec["redacted_excerpt"],
                    "suggestion": "请确认评标及合同签署期证照仍有效或附续期受理证明。",
                })
            else:
                status = "pass"
                note = f"有效期至 {valid_through.isoformat()}（有效）"

        qualification_items.append({
            "doc_label": doc_label,
            "location": rec["location"],
            "valid_through": "长期" if is_long_term else (valid_through.isoformat() if valid_through else None),
            "status": status,
            "note": note,
            "redacted_excerpt": rec["redacted_excerpt"],
        })

    # ------------------------------------------------------------------
    # C. Credit Query Screenshot Freshness Check
    # ------------------------------------------------------------------
    credit_items: list[dict[str, Any]] = []
    seen_credit_sites: set[str] = set()
    for rec in ocr_records:
        if rec["doc_kind"] != "credit":
            continue
        matched_sites = [
            site_name for site_name, aliases in _CREDIT_SITES
            if any(a.lower() in rec["raw_text"].lower() for a in aliases)
        ]
        site_label = " / ".join(matched_sites) if matched_sites else "信誉查询截图"
        seen_credit_sites.update(matched_sites)
        dates = _extract_dates(rec["raw_text"])
        query_date = max(dates) if dates else None

        status = "unknown"
        note = "未在截图中识别到查询时间戳，请确认截图包含浏览器/系统查询日期"
        if query_date is not None:
            if announcement_date is not None and query_date < announcement_date:
                status = "stale"
                note = f"截图查询日期 {query_date.isoformat()} 早于招标公告发布日 {announcement_date.isoformat()}"
                findings.append({
                    "check_id": "proof_qual_and_credit",
                    "category": "proof_ocr",
                    "severity": "blocker",
                    "title": f"信誉截图疑为旧图：{site_label}",
                    "location": rec["location"],
                    "detail": note,
                    "snippet": rec["redacted_excerpt"],
                    "suggestion": "请在公告发布后至截标前重新查询并替换清晰带时间戳的完整截图。",
                })
            elif query_date < ref_date - timedelta(days=30):
                status = "stale"
                note = f"截图查询日期 {query_date.isoformat()} 距开标/当前已超 30 天"
                findings.append({
                    "check_id": "proof_qual_and_credit",
                    "category": "proof_ocr",
                    "severity": "warning",
                    "title": f"信誉截图日期偏旧：{site_label}",
                    "location": rec["location"],
                    "detail": note,
                    "snippet": rec["redacted_excerpt"],
                    "suggestion": "建议截标前重新查询最新信誉截图，防止评标专家按时效否决。",
                })
            else:
                status = "pass"
                note = f"查询日期 {query_date.isoformat()}（时效正常）"

        credit_items.append({
            "site": site_label,
            "location": rec["location"],
            "query_date": query_date.isoformat() if query_date else None,
            "status": status,
            "note": note,
            "redacted_excerpt": rec["redacted_excerpt"],
        })

    req_credit_sites = list((criteria.get("credit_requirements") or {}).get("required_sites") or [])
    if req_credit_sites and ocr_summary["status"] == "completed":
        missing_sites = [s for s in req_credit_sites if s not in seen_credit_sites]
        if missing_sites:
            findings.append({
                "check_id": "proof_qual_and_credit",
                "category": "proof_ocr",
                "severity": "warning",
                "title": f"未在扫描截图中检出招标提及的信用网站：{'、'.join(missing_sites)}",
                "location": "信誉/资格证明章节",
                "detail": f"招标文件提及需提供 {'、'.join(req_credit_sites)} 查询记录，当前已识别截图覆盖：{'、'.join(sorted(seen_credit_sites)) or '无'}。",
                "snippet": "",
                "suggestion": "请核对标书中是否已完整粘贴全部要求的信用查询截图。",
            })

    # ------------------------------------------------------------------
    # D. Key Personnel Certificate & Social Security Consistency
    # ------------------------------------------------------------------
    claimed_personnel = _extract_claimed_key_personnel(view)
    cert_records = [r for r in ocr_records if r["doc_kind"] == "personnel_cert"]
    ss_records = [r for r in ocr_records if r["doc_kind"] == "social_security"]
    req_ss_months = (criteria.get("personnel_requirements") or {}).get("social_security_months")

    personnel_items: list[dict[str, Any]] = []
    for person in claimed_personnel:
        pname = person["name"]
        matched_certs = [r for r in cert_records if pname in r["raw_text"]]
        matched_ss = [r for r in ss_records if pname in r["raw_text"]]
        ss_months_found: list[str] = []
        for sr in matched_ss:
            ss_months_found.extend(_extract_year_months(sr["raw_text"]))
        ss_months_found = sorted(set(ss_months_found))

        cert_expired = False
        cert_notes: list[str] = []
        for cr in matched_certs:
            is_lt, exp_dt = _extract_expiry_from_text(cr["raw_text"])
            if not is_lt and exp_dt and exp_dt < ref_date:
                cert_expired = True
                cert_notes.append(f"证书有效期至 {exp_dt.isoformat()}（已过期）")

        issues: list[str] = []
        status = "pass"
        if cert_expired:
            status = "fail"
            issues.extend(cert_notes)
            findings.append({
                "check_id": "proof_personnel_consistency",
                "category": "proof_ocr",
                "severity": "blocker",
                "title": f"关键人员扫描证书已过期：{person['role']} {pname}",
                "location": person["location"],
                "detail": "；".join(cert_notes),
                "snippet": "",
                "suggestion": "请更换有效期内的注册/执业/安全证书扫描件。",
            })
        elif ocr_summary["status"] == "completed":
            if not matched_certs:
                status = "warning"
                issues.append("未在已识别扫描件中匹配到该姓名的执业/职称/安全证书")
            if not matched_ss:
                status = "warning"
                issues.append("未在已识别扫描件中匹配到该姓名的社保证明")
            elif req_ss_months and ss_months_found and len(ss_months_found) < int(req_ss_months):
                status = "warning"
                issues.append(f"社保证明识别到 {len(ss_months_found)} 个缴费月（{ss_months_found[0]}～{ss_months_found[-1]}），少于招标要求的 {req_ss_months} 个月")
            if status == "warning":
                findings.append({
                    "check_id": "proof_personnel_consistency",
                    "category": "proof_ocr",
                    "severity": "warning",
                    "title": f"关键人员证明待补核：{person['role']} {pname}",
                    "location": person["location"],
                    "detail": "；".join(issues),
                    "snippet": "",
                    "suggestion": "请核对标书中是否完整附上该人员的资格证书与连续社保证明，且姓名无错别字。",
                })
        else:
            status = "unknown"
            issues.append("未开启扫描件识图，待人工核对证书与社保原件")

        proof_locations: list[str] = []
        for _rec in (*matched_certs, *matched_ss):
            _loc = str(_rec.get("location") or "").strip()
            if _loc and _loc not in proof_locations:
                proof_locations.append(_loc)
                if len(proof_locations) >= 24:
                    break
        personnel_items.append({
            "role": person["role"],
            "name": pname,
            "location": person["location"],
            "proof_locations": proof_locations,
            "matched_cert_count": len(matched_certs),
            "matched_ss_count": len(matched_ss),
            "ss_months": ss_months_found[-24:],
            "status": status,
            "notes": issues or ["证书与社保证明姓名匹配正常"],
        })

    # Summary stats
    perf_counts = {
        "total": len(performance_items),
        "preliminary_pass": sum(1 for x in performance_items if x["verdict"] == "preliminary_pass"),
        "needs_review": sum(1 for x in performance_items if x["verdict"] == "needs_review"),
        "likely_unqualified": sum(1 for x in performance_items if x["verdict"] == "likely_unqualified"),
    }

    out: dict[str, Any] = {
        "schema_version": PROOF_AUDIT_SCHEMA_VERSION,
        "reference_date": ref_date.isoformat(),
        "ocr": ocr_summary,
        "performance": {
            "counts": perf_counts,
            "items": performance_items,
        },
        "qualifications": qualification_items,
        "credit_screenshots": credit_items,
        "personnel": personnel_items,
        "findings": findings,
    }
    if include_ocr_pages:
        out["_ocr_pages"] = [
            {
                "candidate_id": r["candidate_id"],
                "order_index": r["order_index"],
                "paragraph_index": r["paragraph_index"],
                "docx_placement": r["docx_placement"],
                "image_px": r["image_px"],
                "page_no": r.get("page_no"),
                "chapter": r["chapter"],
                "location": r["location"],
                "extra_locations": list(r.get("extra_locations") or []),
                "nearby_text": r["nearby_text"],
                "bucket": r["bucket"],
                "doc_kind": r["doc_kind"],
                "image_sha256": r.get("image_sha256") or "",
                "redacted_text": r["redacted_text"],
                "redacted_excerpt": r["redacted_excerpt"],
                "math_issues": r["math_issues"],
                "quality_reasons": r["quality_reasons"],
            }
            for r in ocr_records
        ]
        out["_proof_image_bytes"] = {
            cand.candidate_id: cand.image_bytes
            for cand in candidates
            if getattr(cand, "image_bytes", None)
        }
        out["_redactor"] = None
        out["_ocr_failed_items"] = failed_items
    if store is not None and ocr_summary["recognized_count"] > ocr_summary["cached_count"]:
        try:
            prune_ocr_cache(store)
        except Exception:
            logger.warning("Pruning standalone audit OCR cache failed", exc_info=True)
    return out
