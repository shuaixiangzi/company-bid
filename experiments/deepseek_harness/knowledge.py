"""Read-only tender and company evidence tools for a DeepSeek Harness run."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import os
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import re
import unicodedata

import pdfplumber
import pypdfium2
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from PIL import Image, ImageOps

from company_bid.embeddings import decode_frozen_vectors, get_embedding_backend


class EvidenceError(ValueError):
    """A safe evidence error that can be sent to the model."""


_INT = {"type": "integer", "minimum": 0}
_POS = {"type": "integer", "minimum": 1}
_BOOL = {"type": "boolean"}
_NUM = {"type": "number", "minimum": 0}
_STRING = {"type": "string"}
_STR_LIST = {"type": "array", "maxItems": 10, "items": _STRING}
_PAGING = {"offset": _INT, "limit": {**_POS, "maximum": 25}}
_CROP = {"type": "array", "minItems": 4, "maxItems": 4,
         "items": {"type": "number", "minimum": 0, "maximum": 1},
         "description": "[left,top,right,bottom], fractions of displayed (post-rotation) page or photo, origin top left."}
_ROTATE_CW = {"type": "number", "minimum": -360, "maximum": 360,
              "description": "Clockwise rotation in degrees applied BEFORE crop/region (supports 90/180/270 for sideways tables/stamps AND arbitrary tilt angles like 15, -20, 30 for skewed scans)."}
_NAMED_REGIONS = {
    "full": (0.0, 0.0, 1.0, 1.0),
    "top": (0.0, 0.0, 1.0, 0.45),
    "center": (0.10, 0.16, 0.90, 0.78),
    "bottom": (0.0, 0.55, 1.0, 1.0),
    "left": (0.0, 0.0, 0.55, 1.0),
    "right": (0.45, 0.0, 1.0, 1.0),
    "top_left": (0.0, 0.0, 0.55, 0.50),
    "top_right": (0.45, 0.0, 1.0, 0.50),
    "bottom_left": (0.0, 0.50, 0.55, 1.0),
    "bottom_right": (0.45, 0.50, 1.0, 1.0),
}
_REGION = {"type": "string", "enum": list(_NAMED_REGIONS.keys()),
           "description": "Named zoom region applied AFTER rotate_cw (ignored if explicit crop is given)."}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OFFICIAL_OCR = "deepseek_official_ocr"
_DOCX_PREVIEW_LENGTH = 150
_LOGGER = logging.getLogger(__name__)


def _images_enabled():
    return os.environ.get("DSH_BID_MCP_IMAGES", "1") == "1"


def _enum(*values):
    return {"type": "string", "enum": list(values)}


def tool_specs() -> list[dict]:
    image_note = "当前会话发送图片块。" if _images_enabled() else "当前模型连接使用文本证据，image 返回文字入口和可用文字。"
    definitions = [
        ("bid_tender_map", "【推荐首步调用】一次性获取全部冻结招标文件的结构化全本导航地图：主件/附件清单、DOCX 章节目录与原表索引、PDF 书签/章节页码与关键区域定位（公告/资格/评分/报价/响应格式/技术规范/合同）、XLSX 工作表表头预览、写标预检摘要，以及前置「招标速拆」结构化参考蓝图（如有）。大幅减少盲翻，具体条款与原表仍须回查对应原件核实。",
         {}, ()),
        ("bid_sources_list", "分页枚举冻结目录。tender 列 PDF、DOCX 和 XLSX 及其来源角色；company 列公司原件组及原件页数（优先排营业执照、资质/体系认证和审计报告，可传 category 精准筛选）。",
         {"scope": _enum("all", "tender", "company"), "category": _STRING, **_PAGING}, ()),
        ("bid_tender_search", "搜索 PDF 原生文字/OCR、DOCX 块及 XLSX 单元格。结果标明来源角色、物理页、块或工作表和单元格。可用空格分隔多个词。",
         {"query": _STRING, "scope": _enum("all", "pdf", "docx", "xlsx"), **_PAGING}, ("query",)),
        ("bid_tender_page", "按从 1 起的物理页查看原生文字或官方 OCR 转录，text_source 标明文字来源，native_tables 列出可复用的原生网格。view='text' 时可传 end_page 一次连续核读最多 6 页（总字符上限约 10000，超限时返回 next_page 续读），大幅减少翻页次数；tables 枚举原生表或官方 OCR 行列摘要，含空白填写行数；table 读指定原生表（表从 1 起，行列从 0 起），fillable_slots 列出本次窗口空槽的左上坐标、合并范围和相邻标签；image 查看原页渲染图，支持 rotate_cw 任意角度顺时针旋正（如 90/180/270 或 ±15°～30° 倾斜纠偏）及 region/crop 局部高清放大。" + image_note,
         {"page": _POS, "end_page": _POS, "source_id": _STRING, "view": _enum("text", "tables", "table", "image"), "table": _POS,
          "rows_offset": _INT, "text_offset": _INT, "limit": _POS, "rotate_cw": _ROTATE_CW, "region": _REGION, "crop": _CROP}, ("page",)),
        ("bid_tender_docx", "查看 DOCX 正文原序块及可填表槽。列表模式默认返回 25 块（limit 最大 60），truncated 为 true 的段落只显示预览，须按 block 核读全文；传 block 与 end_block 可一次连续核读最多 30 个连续块（总字符上限约 10000，超限时返回 next_block 续读），大幅减少逐块翻阅轮次。block 从 1 起，行列坐标从 0 起。默认取 DOCX 主件或首份 DOCX。",
         {"source_id": _STRING, "block": _POS, "end_block": _POS, "rows_offset": _INT,
          "offset": _INT, "limit": {**_POS, "maximum": 60}}, ()),
        ("bid_tender_xlsx", "查看 XLSX 工作表目录或按行列分页读取原生坐标、合并范围、缓存显示值和公式原文。没有缓存时不计算。传 cell 可单读某个长单元格。",
         {"source_id": _STRING, "sheet": _STRING, "rows_offset": _INT, "columns_offset": _INT,
          "columns_limit": {**_POS, "maximum": 40}, "cell": _STRING, **_PAGING}, ()),
        ("bid_company_search", "搜索冻结公司原件的目录提示及逐图认证的官方 OCR 转录，可传 category（如 qualification_certificate）精准过滤。目录匹配只用于导航。可通过目录和套包继续查看未命中的资料。",
         {"query": _STRING, "category": _STRING, **_PAGING}, ("query",)),
        ("bid_company_group", "按冻结组编号分页列出图像证据编号及原件页序。",
         {"group_id": _STRING, **_PAGING}, ("group_id",)),
        ("bid_company_evidence", "查看冻结公司证明图及已有官方 OCR 转录。支持 rotate_cw 任意角度顺时针旋正（如横放 90° 或倾斜 ±20° 扫描件）及 region/crop 局部高清放大。" + image_note,
         {"evidence_id": _STRING, "view": {**_enum("text", "image", "both", "ocr"), "description":
           "优先使用 both 或 image 直接查看高清原图（配合 rotate_cw/region/crop 旋正放大）；text 仅返回已有文字；ocr 返回已缓存或按需 OCR（未启用按需 OCR 时若会话支持多模态将自动回退返回原图）。"},
          "rotate_cw": _ROTATE_CW, "region": _REGION, "crop": _CROP, "text_offset": _INT, "limit": _POS}, ("evidence_id",)),
        ("bid_company_facts", "列出公司已核档案事实和经办人明确提供的本次项目决定，各项均有来源编号。",
         _PAGING, ()),
        ("bid_company_archive_summary", "查看冻结公司档案库收录范围、分类数量、全部有效营业执照/资质/体系认证/财务审计清单（core_credentials）、已过期证照提醒（expired_certificates）、业绩和人员统计、公司写标习惯能力表（writing_playbook_index），以及公司常用函件/承诺书模板目录（letter_template_index，仅限招标未给格式或格式自拟时按需选用）。",
         {}, ()),
        ("bid_writing_playbook", "【按需拉取】读取公司已启用的写标习惯卡详细做法、退让条件（招标要求冲突时无条件让位于招标原式）及 draft_write 排版积木示例（如 evidence_card 跨页重复表头卡、image_grid 多列并排粘贴框）。请先看 bid_company_archive_summary 返回的 writing_playbook_index 简表，审清本次招标响应格式后，一次批量传入不冲突的 habit_ids 拉取细则。",
         {"habit_ids": {"type": "array", "maxItems": 20, "items": _STRING,
                        "description": "从 writing_playbook_index 中选出的 habit_id 列表；省略或传 ['all'] 返回全部已启用习惯。"}}, ()),
        ("bid_company_letter_templates", "【仅限格式自拟·按需拉取】读取公司标准承诺书/声明范本全文与核补要点。凡招标文件已给出原格式的函件严禁调用本工具覆盖；仅当招标要求提交某项承诺书/声明但未给格式或注明“格式自拟”时，从 letter_template_index 选中匹配 template_ids 一次批量拉取作底稿，并逐条核补本次招标特有的年限、主体及专项条款。",
         {"template_ids": {"type": "array", "maxItems": 15, "items": _STRING,
                           "description": "从 letter_template_index 中选出的 template_id 列表；省略或传 ['all'] 返回全部已启用模板。"}}, ()),
        ("bid_company_search_performances", "按年份、金额、业主单位、人员岗位和必备证明页检索业绩套包（可按 limit<=20 或 offset 翻页凑满初评+详评所需项数）。涉及指定业主时优先传 owner（多个业主可用空格分隔按任一匹配）。查拟派人员个人业绩时传 person_name 与可选 person_role（如 项目经理/技术负责人/安全员/参与；不传 person_name 则按企业业绩检索，不产生人员提示）。个人业绩结果按三梯队返回：attested_personal（原件载明可直接引用）> claimed_needs_proof（内部认领须在待办提示补业主证明）> unassigned_potential（未登记人员的同类大合同，严禁直接写成已完成个人业绩，仅作待办参考）。若返回 low_confidence=true 说明库内无高相关业绩，禁止强行凑数。",
         {"query": _STRING, "owner": _STRING, "person_name": _STRING, "person_role": _STRING,
          "include_unassigned_candidates": {**_BOOL, "default": True},
          "min_year": _INT, "max_year": _INT, "min_amount_wan": _NUM,
          "require_contract_stamp": _BOOL, "require_invoice": _BOOL,
          "require_acceptance": _BOOL, "require_award_notice": _BOOL,
          "only_verified": _BOOL, "filter_mode": {**_enum("include_unknown", "strict"), "default": "include_unknown"},
          **_PAGING}, ()),
        ("bid_company_search_personnel", "按职称、证书、劳动合同、社保和派驻状态检索人员（支持 limit<=20 与 offset 翻页以配齐完整团队）。等级下限优先用 min_title/min_cp_level；cert_keywords 同类等级（如 ['CP2','CP3','CP4'] 或 ['中级','高级']）按任一满足(OR)匹配，不同证照按同时满足(AND)匹配。默认优先可拟派候选。include_resigned 只用于明确查询离职档案，禁止用于拟派。",
         {"query": _STRING, "cert_keywords": _STR_LIST,
          "min_title": _enum("初级", "中级", "高级", "正高"),
          "min_cp_level": _enum("CP1", "CP2", "CP3", "CP4"),
          "require_social_security": _BOOL, "require_labor_contract": _BOOL,
          "only_pm_attested": _BOOL, "filter_mode": {**_enum("include_unknown", "strict"), "default": "include_unknown"},
          "dispatch_filter": {**_enum("prefer_available", "available_only", "all"), "default": "prefer_available"},
          "include_resigned": {**_BOOL, "default": False},
          "employment_status": _enum("active", "retired_rehire", "resigned", "unknown"),
          "dispatch_status": _enum("available", "assigned", "restricted", "unknown"), **_PAGING}, ()),
        ("bid_company_check_protected_pricing", "【默认开放·零单价外发】在内网本地解密核验指定业绩合同的加密分项报价表并判断是否满足 min_amount_wan（万元）门槛（多条合并时可返回大类小计，绝不暴露逐项单价或单条分项报价）。支持两步语义对齐以解决合同叫法与招标口径差异：① 首次可传同义词 keywords（OR 匹配），若 0 命中会自动返回脱敏无价品名目录 catalog_preview 及 1 基 item_index；② 也可直接不传 keywords 与 item_indices（配合 items_offset/items_limit 分页看全）浏览全部无价品名/规格/备注，按语义选定属于目标专业的行号后再传精确 item_indices（不可与 keywords 同传）由内网精准合并核算。",
         {"group_id": _STRING, "keywords": _STR_LIST,
          "item_indices": {"type": "array", "maxItems": 200, "items": _POS},
          "min_amount_wan": _NUM,
          "include_category_subtotal": {**_BOOL, "default": True},
          "items_offset": _INT,
          "items_limit": {"type": "integer", "minimum": 1, "maximum": 100},
          "reason": _STRING}, ("group_id",)),
        ("bid_company_read_protected_pricing_detail", "【默认关闭·需经办人显式授权且审计留痕】仅当本次写标任务在启动时开启了「允许本次写标解密查分项报价」开关时，才允许解密读取指定合同的逐项单价与分项合价明细（须写明 reason）。返回内容仅限当次核对，严禁直接贴入标书正文或泄露单价。",
         {"group_id": _STRING, "reason": _STRING}, ("group_id", "reason")),
    ]
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                             "additionalProperties": False}}
            for name, description, properties, required in definitions]


def _bytes(row):
    try:
        blob = Path(row["path"]).read_bytes()
    except OSError:
        raise EvidenceError("冻结证据文件不可读。") from None
    if hashlib.sha256(blob).hexdigest() != row["sha256"]:
        raise EvidenceError("冻结证据文件完整性失败。")
    return blob


def _json_bytes(row):
    return json.loads(_bytes(row).decode("utf-8-sig"))


def _archive_vectors(binding, groups, evidence):
    if not binding:
        return {}
    try:
        hashes = {gid: [evidence[eid]["sha256"] for eid in group["evidence_ids"]] for gid, group in groups.items()}
        model_id, dimensions, vectors = decode_frozen_vectors(_json_bytes(binding), hashes)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise EvidenceError("冻结档案向量或原件绑定无法核对。") from exc
    backend = get_embedding_backend()
    if backend is None or backend.model_id != model_id or backend.dimensions != dimensions:
        _LOGGER.warning("The frozen archive embedding model is unavailable; using BM25.")
        return {}
    return {"vectors": vectors, "embed_query": backend.embed_query}


def _validate_ocr_tables(tables, page):
    from company_bid.material_ocr_quality import valid_table_caption

    def invalid():
        raise EvidenceError(f"冻结招标 OCR 物理第 {page} 页表格摘要格式无效。")

    # Keep the same bounds as the authenticated OCR table parser.
    if not isinstance(tables, list) or not 1 <= len(tables) <= 10:
        invalid()
    for index, shape in enumerate(tables, 1):
        if (not isinstance(shape, dict)
                or set(shape) - {"caption"} != {"table", "row_count", "column_count", "blank_rows", "headers"}
                or "caption" in shape and not valid_table_caption(shape["caption"])
                or any(type(shape[key]) is not int for key in ("table", "row_count", "column_count", "blank_rows"))):
            invalid()
        headers = shape["headers"]
        if (shape["table"] != index or not 1 <= shape["row_count"] <= 200 or not 1 <= shape["column_count"] <= 40
                or not 0 <= shape["blank_rows"] <= shape["row_count"] or not isinstance(headers, list)
                or not 1 <= len(headers) <= shape["column_count"] or not all(isinstance(header, str) for header in headers)
                or (shape["blank_rows"] == shape["row_count"] and any(header.strip() for header in headers))):
            invalid()


def tender_ocr_by_source(rows, pdf_sources):
    """Index hash-bound OCR attestations by their frozen source and physical page."""
    if not isinstance(rows, list):
        raise EvidenceError("冻结招标 OCR 清单必须是页记录列表。")
    indexed = {key: {} for key in pdf_sources}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(source_id := row.get("source_id"), str):
            raise EvidenceError("冻结招标 OCR 记录格式无效。")
        pdf = pdf_sources.get(source_id)
        if (pdf is None or row.get("source_sha256") != pdf["sha256"]
                or row.get("reading_source") != _OFFICIAL_OCR
                or any(not isinstance(row.get(key), str) or not _SHA256.fullmatch(row[key]) for key in
                       ("source_sha256", "rendered_png_sha256", "engine_fingerprint_sha256", "response_sha256"))
                or not isinstance(row.get("text"), str) or not row["text"].strip()):
            raise EvidenceError("冻结招标 OCR 记录缺少有效转录或与采购原件绑定不符。")
        page = row.get("page")
        if type(page) is not int or page < 1 or page in indexed[source_id]:
            raise EvidenceError("冻结招标 OCR 物理页号无效或重复。")
        rotation = row.get("rotate_cw", 0)
        if type(rotation) is not int or rotation not in {0, 90, 180, 270}:
            raise EvidenceError(f"冻结招标 OCR 物理第 {page} 页旋转角无效。")
        if "purpose" in row and row["purpose"] not in ("rich_layout_recognition", "text_recognition"):
            raise EvidenceError(f"冻结招标 OCR 物理第 {page} 页读取用途无效。")
        if "tables" in row:
            _validate_ocr_tables(row["tables"], page)
        indexed[source_id][page] = row
    return indexed


def _unread_ocr_by_source(rows, pdf_sources, main_id):
    from company_bid.platform.tender_ocr import TEXT_UNREADABLE

    if not isinstance(rows, list):
        raise EvidenceError("待核扫描页清单格式无效。")
    indexed = {key: {} for key in pdf_sources}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
                "source_id", "source_sha256", "page", "rendered_png_sha256", "reason"}:
            raise EvidenceError("待核扫描页记录格式无效。")
        source_id, page = row["source_id"], row["page"]
        if (not isinstance(source_id, str) or source_id not in indexed
                or row["source_sha256"] != pdf_sources[source_id]["sha256"] or row["reason"] != TEXT_UNREADABLE
                or not isinstance(row["rendered_png_sha256"], str) or not _SHA256.fullmatch(row["rendered_png_sha256"])
                or type(page) is not int or page < 1 or page in indexed[source_id]):
            raise EvidenceError("待核扫描页与冻结附件的原件、页号或失败原因不符。")
        indexed[source_id][page] = row
    return indexed


def _pdf_reading_policy(pdf):
    from company_bid.platform.tender_ocr import PDF_READING_POLICY_CURRENT, PDF_READING_POLICY_LEGACY

    if "pdf_reading_policy" not in pdf:
        return PDF_READING_POLICY_LEGACY
    policy = pdf["pdf_reading_policy"]
    if policy not in {PDF_READING_POLICY_LEGACY, PDF_READING_POLICY_CURRENT}:
        raise EvidenceError("冻结招标 PDF 阅读策略版本未知。")
    return policy


def verify_tender_pdf(pdf, data, ocr_pages, *, unread_pages=None, symbol_counts=None):
    """Verify scan coverage and reproduction of each authenticated page image."""
    from company_bid.platform.tender_ocr import pdf_pages
    from company_bid.provider import ProviderFailure

    reading_version = _pdf_reading_policy(pdf)
    required = pdf.get("role", "tender") == "tender"
    ordinary_texts = []
    unread_pages = unread_pages or {}
    if ocr_pages.keys() & unread_pages.keys() or any(
            row["source_id"] != pdf["source_id"] or row["source_sha256"] != pdf["sha256"] or row["page"] != number
            for number, row in unread_pages.items()):
        raise EvidenceError("待核扫描页与冻结原件或已认证转录冲突。")
    scan_pages = ocr_pages | unread_pages
    rotations = {page: row["rotate_cw"] for page, row in ocr_pages.items() if "rotate_cw" in row}
    try:
        with pdf_pages(data, lambda: None, render=set(scan_pages), rotations=rotations,
                       reading_version=reading_version) as (total, pages):
            if any(not 1 <= page <= total for page in scan_pages):
                raise EvidenceError("冻结招标 OCR 物理页超出原件范围。")
            for page in pages:
                row = scan_pages.get(page.number)
                if required and page.image_only and row is None:
                    raise EvidenceError(f"招标扫描原件物理第 {page.number} 页缺少已认证的官方 OCR 转录。")
                if row is not None and (page.png is None or hashlib.sha256(page.png).hexdigest() != row["rendered_png_sha256"]):
                    raise EvidenceError(f"冻结招标 OCR 物理第 {page.number} 页与原件渲染图不符。")
                if symbol_counts is not None and page.pua_symbol_count:
                    symbol_counts[page.number] = page.pua_symbol_count
                ordinary_texts.append("" if page.image_only else page.native_text)
    except ProviderFailure:
        raise EvidenceError("冻结采购 PDF 无法读取。") from None
    return ordinary_texts


def _by_id(rows, key):
    ids = {row[key]: row for row in rows}
    if len(ids) != len(rows):
        raise EvidenceError("证据清单含重复编号。")
    return ids


def _fetch(rows, key, label):
    if not isinstance(key, str) or key not in rows:
        raise EvidenceError(f"未知的{label}编号。")
    return rows[key]


def _public(row, *keys):
    return {key: row[key] for key in keys if key in row}


_PATH = re.compile(r"(?i)(?:[A-Z]:[/\\]|file:///)[^\s\"<>]+|(?<!\w)(?:/(?:home|Users|mnt|workspace|tmp)/|\\\\)[^\s\"<>]+")


def _scrub(value):
    if isinstance(value, str):
        return _PATH.sub("[本机路径]", value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    return value


def _text_block(value):
    return {"type": "text", "text": json.dumps(_scrub(value), ensure_ascii=False, separators=(",", ":"))}


def _window(items, offset, limit):
    return {"items": items[offset:offset + limit], "offset": offset, "total": len(items),
            "next_offset": offset + limit if offset + limit < len(items) else None}


def _text_window(text, offset, limit):
    return {"text": text[offset:offset + limit], "text_offset": offset, "text_length": len(text),
            "next_text_offset": offset + limit if offset + limit < len(text) else None}


def _normalize_rotate_cw(angle) -> float:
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


def _image_block(image, crop, *, rotate_cw=0.0, region=None):
    image = image.convert("RGB")
    deg = _normalize_rotate_cw(rotate_cw)
    if deg != 0.0:
        if abs(deg - 90.0) <= 0.5:
            image = image.transpose(Image.Transpose.ROTATE_270)
        elif abs(deg - 180.0) <= 0.5:
            image = image.transpose(Image.Transpose.ROTATE_180)
        elif abs(deg - 270.0) <= 0.5:
            image = image.transpose(Image.Transpose.ROTATE_90)
        else:
            image = image.rotate(
                -deg,
                expand=True,
                resample=Image.Resampling.BICUBIC,
                fillcolor=(255, 255, 255),
            )
    effective_crop = crop
    if effective_crop is None and isinstance(region, str) and region in _NAMED_REGIONS and region != "full":
        effective_crop = list(_NAMED_REGIONS[region])
    zoomed = False
    if effective_crop is not None:
        left, top, right, bottom = effective_crop
        width, height = image.size
        edges = (int(left * width), int(top * height), int(right * width), int(bottom * height))
        if not 0 <= left < right <= 1 or not 0 <= top < bottom <= 1 or edges[0] == edges[2] or edges[1] == edges[3]:
            raise EvidenceError("裁剪坐标未形成有效区域。")
        image = image.crop(edges)
        zoomed = True
    max_dim = 2000 if zoomed else 1600
    image.thumbnail((max_dim, max_dim))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=92 if zoomed else 88)
    return {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(out.getvalue()).decode("ascii")}


def _terms(query):
    if not 1 <= len(query.strip()) <= 120:
        raise EvidenceError("请输入 1 至 120 字的搜索词。")
    normalized = unicodedata.normalize("NFKC", query).casefold().strip()
    return tuple(dict.fromkeys(normalized.split()))


def _snippet(text, terms):
    comparable = unicodedata.normalize("NFKC", text).casefold()
    compact = re.sub(r"\s+", "", comparable)
    if not all(term in compact for term in terms):
        return None
    pattern = r"\s*".join(map(re.escape, terms[0]))
    match = re.search(pattern, comparable)
    start = max(0, match.start() - 55) if match else 0
    return text[start:start + 170]


def _nearest(edges, value):
    index = min(range(len(edges)), key=lambda i: abs(edges[i] - value))
    if abs(edges[index] - value) > 1:
        raise EvidenceError("原生表网格边界无法确认。")
    return index


def _edges(values):
    merged = []
    for edge in sorted(set(values)):
        if not merged or edge - merged[-1] > 0.75:
            merged.append(edge)
    return merged


def _pdf_grid(page, table):
    lefts = _edges(x for left, _, right, _ in table.cells for x in (left, right))
    tops = _edges(y for _, top, _, bottom in table.cells for y in (top, bottom))
    nrows, ncols = len(tops) - 1, len(lefts) - 1
    if min(nrows, ncols) < 1 or not 2 <= nrows * ncols <= 4000:
        raise EvidenceError("未发现可确认的二维网格。")
    rows = [[""] * ncols for _ in range(nrows)]
    occupied = set()
    merges = []
    for cell in table.cells:
        x0, y0, x1, y1 = cell
        c0, c1 = _nearest(lefts, x0), _nearest(lefts, x1) - 1
        r0, r1 = _nearest(tops, y0), _nearest(tops, y1) - 1
        rectangle = {(row, col) for row in range(r0, r1 + 1) for col in range(c0, c1 + 1)}
        if not rectangle or occupied & rectangle:
            raise EvidenceError("原生表网格含重叠或中断边界。")
        occupied.update(rectangle)
        if r0 != r1 or c0 != c1:
            merges.append([r0, c0, r1, c1])
        rows[r0][c0] = page.crop(cell, strict=False).extract_text() or ""
    if len(occupied) != nrows * ncols:
        raise EvidenceError("原生表网格边界中断，请查图。")
    return {"rows": rows, "widths": [round(right - left, 3) for left, right in zip(lefts, lefts[1:])],
            "row_heights_cm": [min(14.0, max(0.4, round((b - a) * 2.54 / 72, 3))) for a, b in zip(tops, tops[1:])],
            "merges": sorted(merges), "bbox": [round(edge, 3) for edge in table.bbox]}


def _fillable_slots(grid, offset, count):
    rows = grid["rows"]
    anchors = grid.get("_cell_anchors")
    merged = {(r, c): (r0, c0, r1, c1) for r0, c0, r1, c1 in grid["merges"]
              for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)}

    def label(r, c):
        if r < 0 or c < 0:
            return ""
        r0, c0, *_ = merged.get((r, c), (r, c))
        return rows[r0][c0].strip()

    slots = []
    for r in range(offset, offset + count):
        for c, value in enumerate(rows[r]):
            r0, c0, r1, c1 = merged.get((r, c), (r, c, r, c))
            if (r, c) == (r0, c0) and not value.strip() and (anchors is None or (r, c) in anchors):
                slots.append({"cell": [r, c], "range": [r, c, r1, c1],
                              "left_label": label(r, c - 1), "above_label": label(r - 1, c)})
    return slots


def _docx_table(table):
    columns = len(table.columns)
    rows, locations = [], {}
    for row_index, row in enumerate(table.rows):
        values = [""] * columns
        for index, cell in enumerate(row.cells, row.grid_cols_before):
            if index >= columns:
                raise EvidenceError("官方 Word 表的网格边界超出列定义。")
            box = locations.setdefault(cell._tc, [row_index, index, row_index, index])
            if box[:2] == [row_index, index]:
                values[index] = cell.text
            box[2:] = [row_index, max(index, box[3])]
        rows.append(values)
    merges = [box for box in locations.values() if box[:2] != box[2:]]
    return {"rows": rows, "widths": [col.width.pt if col.width is not None else None for col in table.columns],
            "row_heights_cm": [row.height.cm if row.height is not None else None for row in table.rows],
            "merges": sorted(merges), "_cell_anchors": {tuple(box[:2]) for box in locations.values()}}


_MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _extract_docx_textboxes(p_elem):
    """Extract visible text from OOXML TextBox shapes (<w:txbxContent>) inside a paragraph.

    Walks <mc:AlternateContent> using only <mc:Choice> (falling back to <mc:Fallback>
    only when Choice is absent) so dual DrawingML+VML boxes are never double-counted.
    """
    frames = []

    def _collect(node):
        tag = node.tag
        if tag == f"{_MC_NS}AlternateContent":
            choice = node.find(f"{_MC_NS}Choice")
            if choice is not None:
                _collect(choice)
                return
            fallback = node.find(f"{_MC_NS}Fallback")
            if fallback is not None:
                _collect(fallback)
            return
        if tag == f"{_W_NS}txbxContent":
            parts = []
            for p_node in node.findall(f"{_W_NS}p"):
                pt = "".join(t.text or "" for t in p_node.findall(f".//{_W_NS}t")).strip()
                if pt:
                    parts.append(pt)
            joined = " ".join(parts).strip()
            if joined:
                frames.append(joined)
            return
        for child in node:
            _collect(child)

    _collect(p_elem)
    return frames


def _docx_paragraph(paragraph):
    style = paragraph.style
    result = {"type": "paragraph", "text": paragraph.text, "paragraph_kind": "paragraph"}
    textbox_frames = _extract_docx_textboxes(paragraph._p)
    if textbox_frames:
        result["textbox_frames"] = textbox_frames
    if style is not None:
        result["style"] = style.name
    direct_ppr = paragraph._p.find(qn("w:pPr"))
    # Objective OOXML layout cues (only emitted when truthy/non-default so standard body blocks stay compact)
    has_page_break = False
    if direct_ppr is not None:
        pbb = direct_ppr.find(qn("w:pageBreakBefore"))
        if pbb is not None and pbb.get(qn("w:val"), "1").lower() not in {"0", "false", "off"}:
            has_page_break = True
        sect_pr = direct_ppr.find(qn("w:sectPr"))
        if sect_pr is not None:
            sect_type = sect_pr.find(qn("w:type"))
            if sect_type is None or sect_type.get(qn("w:val")) != "continuous":
                has_page_break = True
        ind = direct_ppr.find(qn("w:ind"))
        if ind is not None:
            chars_vals = [
                int(ind.get(qn("w:" + k)))
                for k in ("firstLineChars", "leftChars")
                if (ind.get(qn("w:" + k)) or "").lstrip("-").isdigit()
            ]
            twip_vals = [
                int(ind.get(qn("w:" + k)))
                for k in ("firstLine", "left")
                if (ind.get(qn("w:" + k)) or "").lstrip("-").isdigit()
            ]
            if chars_vals and max(chars_vals) >= 600:
                result["indent_chars"] = round(max(chars_vals) / 100.0, 1)
            elif not chars_vals and twip_vals and max(twip_vals) >= 1440:
                result["indent_chars"] = round(max(twip_vals) / 240.0, 1)
    if not has_page_break and paragraph._p.xpath(".//w:br[@w:type='page']"):
        has_page_break = True
    if has_page_break:
        result["page_break"] = True

    prop = direct_ppr
    seen = set()
    jc_resolved = False
    heading_resolved = False
    while prop is not None or style is not None:
        if prop is not None and not jc_resolved:
            jc = prop.find(qn("w:jc"))
            if jc is not None:
                jc_val = (jc.get(qn("w:val")) or "").lower()
                if jc_val in {"center", "right"}:
                    result["align"] = jc_val
                jc_resolved = True
        if not heading_resolved:
            outline = prop.find(qn("w:outlineLvl")) if prop is not None else None
            if outline is not None:
                value = outline.get(qn("w:val"), "")
                if len(value) == 1 and value in "012345678":
                    result.update(paragraph_kind="heading", heading_level=int(value) + 1)
                heading_resolved = True
            elif style is not None:
                if match := re.fullmatch(r"(?:heading|标题)\s*([1-9])", style.style_id or "", re.IGNORECASE):
                    result.update(paragraph_kind="heading", heading_level=int(match[1]))
                    heading_resolved = True
        if (jc_resolved and heading_resolved) or style is None or style.style_id in seen:
            break
        seen.add(style.style_id)
        prop = style.element.find(qn("w:pPr"))
        style = style.base_style
    return result


class Knowledge:
    def __init__(self, manifest_path):
        try:
            path = Path(manifest_path)
            manifest = json.loads(path.read_text("utf-8-sig"))
            self._manifest_dir = path.parent
            self._pdf_verified_cache = {}
            vc_path = self._manifest_dir / "tender-pdf-verified.private.json"
            if vc_path.is_file():
                try:
                    raw_vc = json.loads(vc_path.read_text("utf-8"))
                    if isinstance(raw_vc, dict):
                        self._pdf_verified_cache = raw_vc
                except (OSError, ValueError):
                    self._pdf_verified_cache = {}
            self.ocr_root = path.parent / "company-ocr-runtime"
            self.rendered_evidence_root = path.parent / "rendered-evidence-runtime"
            self._verified_pdf_cache: set[tuple[str, str]] = set()
            if manifest["schema_version"] != 1:
                raise EvidenceError("证据清单版本不受支持。")
            self.pdf_row = manifest["pdf"]
            self.pdf_rows = _by_id(([self.pdf_row] if self.pdf_row is not None else []) + manifest.get("pdfs", []), "source_id")
            self.docx_rows = _by_id(manifest["docx"], "source_id")
            self.xlsx_rows = _by_id(manifest.get("xlsx", []), "source_id")
            if any(source.get("role") != "tender" for source in self.xlsx_rows.values()):
                raise EvidenceError("只有正式招标 XLSX 附件可以进入工作表读取工具。")
            if len(self.pdf_rows.keys() | self.docx_rows.keys() | self.xlsx_rows.keys()) != sum(
                    len(rows) for rows in (self.pdf_rows, self.docx_rows, self.xlsx_rows)):
                raise EvidenceError("不同冻结来源格式包含重复编号。")
            self.main_tender = manifest.get("main_tender")
            if self.main_tender is None and self.pdf_row is not None:
                self.main_tender = {"format": "pdf", "source_id": self.pdf_row["source_id"]}
            if not isinstance(self.main_tender, dict) or self.main_tender.get("format") not in {"pdf", "docx"}:
                raise EvidenceError("冻结招标主件格式无效。")
            main_id = self.main_tender["source_id"]
            self.main_tender = {"format": self.main_tender["format"], "source_id": main_id}
            if self.main_tender["format"] == "pdf":
                if self.pdf_row is None or self.pdf_row["source_id"] != main_id:
                    raise EvidenceError("冻结 PDF 主件与来源不一致。")
                self.main_row = self.pdf_row
            else:
                if self.pdf_row is not None:
                    raise EvidenceError("冻结 DOCX 主件与来源不一致。")
                self.main_row = _fetch(self.docx_rows, main_id, "招标 DOCX 主件")
            if self.main_row.get("role", "tender") != "tender":
                raise EvidenceError("冻结招标主件角色无效。")
            self.unread_supplements = manifest.get("unread_supplements", [])
            if self.xlsx_rows.keys() & {source["source_id"] for source in self.unread_supplements}:
                raise EvidenceError("冻结 XLSX 来源同时登记为正式招标和项目补充。")
            self.groups = _by_id(manifest["groups"], "group_id")
            self.evidence = _by_id(manifest["evidence"], "evidence_id")
            self.frozen_catalog_revision = manifest.get("frozen_catalog_revision")
            self.run_id = str(manifest.get("run_id") or "")
            self.allow_protected_pricing_detail = bool(manifest.get("allow_protected_pricing_detail") is True)
            self._light_archive_search = None
            self.company = manifest.get("company")
            self.facts = _json_bytes(manifest["facts"])
            self.excluded_tender_files = list(manifest.get("excluded_tender_files") or [])
            self.tender_file_roles = (
                _json_bytes(manifest["tender_file_roles"]) if manifest.get("tender_file_roles") else None
            )
            self.authorizations = []
            if "authorizations" in manifest:
                if __package__:
                    from .freeze_blind import project_decisions
                else:
                    from freeze_blind import project_decisions
                original = manifest["authorization_source"]
                allowed_shas = {
                    row["sha256"]
                    for row in (*self.pdf_rows.values(), *self.docx_rows.values(), *self.xlsx_rows.values())
                    if row.get("role", "tender") == "tender" and row.get("sha256")
                } | {
                    row["sha256"] for row in self.excluded_tender_files if isinstance(row, dict) and row.get("sha256")
                } | {self.main_row["sha256"]}
                source_id, decisions = project_decisions(_bytes(original), allowed_shas)
                if original["source_id"] != source_id or _json_bytes(manifest["authorizations"]) != decisions:
                    raise EvidenceError("本次项目办理决定与冻结原始输入不一致。")
                self.authorizations = decisions
            self.ocr = _json_bytes(manifest["ocr"]) if manifest.get("ocr") else []
            self.tender_unpack = _json_bytes(manifest["tender_unpack"]) if manifest.get("tender_unpack") else None
            self.writing_habits = _json_bytes(manifest["writing_habits"]) if manifest.get("writing_habits") else []
            self.letter_templates = _json_bytes(manifest["letter_templates"]) if manifest.get("letter_templates") else []
            exp_binding = manifest.get("expired_certificates") or manifest.get("expired_credentials")
            raw_exp = _json_bytes(exp_binding) if exp_binding else []
            self.expired_certificates = [item for item in raw_exp if isinstance(item, dict)] if isinstance(raw_exp, list) else []
            verified_cards = {}
            if manifest.get("verified_cards"):
                vc_raw = _json_bytes(manifest["verified_cards"])
                verified_cards = vc_raw.get("cards", vc_raw) if isinstance(vc_raw, dict) else {}
            if __package__:
                from .package_index import PackageIndex
            else:
                from package_index import PackageIndex
            self.package_index = PackageIndex(self.groups, self.evidence, self.ocr, verified_cards,
                                              **_archive_vectors(manifest.get("archive_embeddings"), self.groups, self.evidence))
            self._supplement_missing_local_vectors()
            self._departed_groups = {card["group_id"] for card in self.package_index.personnel
                                     if card["employment_status"] == "resigned"}
            self.pdf_data = {key: _bytes(row) for key, row in self.pdf_rows.items()}
            self.pdf = self.pdf_data[main_id] if self.pdf_row is not None else None
            self.docx_bytes = {key: _bytes(row) for key, row in self.docx_rows.items()}
            self.docx_blocks = {key: self._docx_blocks(data) for key, data in self.docx_bytes.items()}
            self.xlsx_sheets = {}
            if self.xlsx_rows:
                from company_bid.tender_xlsx import read_workbook

                self.xlsx_sheets = {key: read_workbook(_bytes(row)) for key, row in self.xlsx_rows.items()}
            rows = _json_bytes(manifest["tender_ocr"]) if "tender_ocr" in manifest else []
            self.tender_ocr = tender_ocr_by_source(rows, self.pdf_rows)
            self.unread_ocr_pages = _unread_ocr_by_source(manifest.get("unread_ocr_pages", []), self.pdf_rows, main_id)
            self.pdf_symbol_counts = {key: {} for key in self.pdf_rows}
            self.pdf_texts = {key: self._read_pdf(key, data) for key, data in self.pdf_data.items()}
            self._page_texts = self.pdf_texts[main_id] if self.pdf_row is not None else []
            self._grids = {}
        except EvidenceError:
            raise
        except (OSError, KeyError, ValueError, TypeError):
            raise EvidenceError("证据清单缺失或格式无效。") from None

    @staticmethod
    def _docx_blocks(data):
        document = Document(io.BytesIO(data))
        blocks = []
        for body_index, node in enumerate(document.element.body):
            if node.tag == qn("w:p"):
                blocks.append({"body_index": body_index, **_docx_paragraph(Paragraph(node, document))})
            if node.tag == qn("w:tbl"):
                blocks.append({"body_index": body_index, "type": "table", **_docx_table(Table(node, document))})
        return [{"block": index, **block} for index, block in enumerate(blocks, 1)]

    def _read_pdf(self, source_id, data):
        transcripts = self.tender_ocr[source_id]
        unread_pages = getattr(self, "unread_ocr_pages", {}).get(source_id) or {}
        symbol_counts = self.pdf_symbol_counts[source_id]
        pdf_row = self.pdf_rows[source_id]
        native = None
        cached = self._pdf_verified_cache.get(source_id)
        if isinstance(cached, dict):
            ocr_digest = hashlib.sha256(
                json.dumps(
                    sorted([p, r["rendered_png_sha256"], int(r.get("rotate_cw", 0))] for p, r in transcripts.items()),
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            unread_digest = hashlib.sha256(
                json.dumps(
                    sorted([p, r["rendered_png_sha256"]] for p, r in unread_pages.items()),
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            scan_pages = transcripts.keys() | unread_pages.keys()
            ordinary = cached.get("ordinary_texts")
            if (cached.get("source_sha256") == pdf_row["sha256"]
                    and cached.get("role") == pdf_row.get("role", "tender")
                    and cached.get("reading_version") == _pdf_reading_policy(pdf_row)
                    and cached.get("ocr_entries_sha256") == ocr_digest
                    and cached.get("unread_entries_sha256") == unread_digest
                    and isinstance(ordinary, list)
                    and all(isinstance(t, str) for t in ordinary)
                    and (not scan_pages or (1 <= min(scan_pages) and max(scan_pages) <= len(ordinary)))):
                native = ordinary
                for k, v in (cached.get("symbol_counts") or {}).items():
                    if str(k).isdigit() and type(v) is int and v > 0:
                        symbol_counts[int(k)] = v
        if native is None:
            native = verify_tender_pdf(pdf_row, data, transcripts,
                                       unread_pages=unread_pages,
                                       symbol_counts=symbol_counts)
        with pdfplumber.open(io.BytesIO(data)) as document:
            if len(document.pages) != len(native):
                raise EvidenceError("冻结采购 PDF 的物理页计数不一致。")
            readings = []
            for number, (page, text) in enumerate(zip(document.pages, native), 1):
                if number in transcripts:
                    readings.append(transcripts[number]["text"])
                elif not text or number in symbol_counts:
                    readings.append(text)
                else:
                    readings.append(page.dedupe_chars().extract_text() or text)
            return readings

    def tender_pages(self):
        for source_id, row in self.pdf_rows.items():
            if row.get("role", "tender") != "tender":
                continue
            texts = self._page_texts if self.pdf_row is not None and source_id == self.pdf_row["source_id"] else self.pdf_texts[source_id]
            for page, text in enumerate(texts, 1):
                yield source_id, page, text

    def _pdf_source(self, source_id):
        if source_id is not None:
            return source_id
        if self.pdf_row is not None:
            return self.pdf_row["source_id"]
        raise EvidenceError("DOCX 主件没有默认 PDF。读取 PDF 附件时请提供来源编号。")

    def _page(self, number, source_id=None):
        pages = _fetch(self.pdf_texts, self._pdf_source(source_id), "采购 PDF")
        if not 1 <= number <= len(pages):
            raise EvidenceError("物理页超出冻结 PDF 范围。")
        return pages[number - 1]

    def _page_grids(self, number, source_id=None):
        source_id = self._pdf_source(source_id)
        self._page(number, source_id)
        if number in getattr(self, "unread_ocr_pages", {}).get(source_id, {}):
            return []
        key = (source_id, number)
        if key not in self._grids:
            with pdfplumber.open(io.BytesIO(self.pdf_data[source_id])) as document:
                page = document.pages[number - 1].dedupe_chars()
                tables = []
                for candidate in page.find_tables():
                    try:
                        tables.append(_pdf_grid(page, candidate))
                    except EvidenceError:
                        continue
                self._grids[key] = tables
        return self._grids[key]

    def tender_table(self, page, table, source_id=None):
        grids = self._page_grids(page, source_id)
        if not 1 <= table <= len(grids):
            raise EvidenceError("该物理页上没有此编号的可确认原生表，请查看原页。")
        return grids[table - 1]

    def tender_docx_bytes(self, source_id=None):
        source_id = self._docx_source(source_id)
        if _fetch(self.docx_rows, source_id, "官方随附 DOCX").get("role", "tender") != "tender":
            raise EvidenceError("项目补充 DOCX 不能作为采购人发布的随附表式嵌入。")
        return self.docx_bytes[source_id]

    def _ocr(self, sha256, page=None):
        return [row for row in self.ocr if row["source_sha256"] == sha256 and row.get("page") == page]

    def _company_ocr_rows(self, row):
        pdf_page = row.get("pdf_page")
        historical = self._ocr(row["sha256"], page=pdf_page)
        if historical:
            return historical
        cache_key = f"{row['sha256']}-p{int(pdf_page):04d}" if pdf_page is not None else row["sha256"]
        binding = self.ocr_root / "by-image" / (cache_key + ".json")
        if not binding.is_file():
            return []
        from company_bid.storage import LocalStore

        store = LocalStore(self.ocr_root)
        run_id = json.loads(binding.read_text("utf-8"))["run_id"]
        snapshot = store.read_state(run_id)
        if snapshot["status"] != "succeeded":
            return [{"status": "ocr_unresolved",
                     "locator": f"pdf/page[{int(pdf_page)}]" if pdf_page is not None else "full_image",
                     "image_sha256": row["sha256"],
                     "provider": "deepseek_official_ocr", "text": ""}]
        output = store.read_json(snapshot["nodes"][0]["output_ref"])["data"]
        if pdf_page is None:
            if output["source_sha256"] != row["sha256"] or output["image_sha256"] != row["sha256"]:
                raise EvidenceError("历史 OCR 的原图绑定完整性失败。")
        else:
            if output["source_sha256"] != row["sha256"] or output.get("locator") != f"pdf/page[{int(pdf_page)}]":
                raise EvidenceError("历史 OCR 的原图绑定完整性失败。")
        if hashlib.sha256(store.read_bytes(output["raw_ref"])).hexdigest() != output["response_sha256"]:
            raise EvidenceError("历史 OCR 的原响应完整性失败。")
        return [output]

    def _render_company_pdf_page(self, row) -> tuple[Path, bytes]:
        pdf_page = int(row["pdf_page"])
        pdf_path = Path(row["path"])
        expected_sha = row["sha256"]
        cache_key = (str(pdf_path), expected_sha)
        if cache_key not in self._verified_pdf_cache:
            try:
                with pdf_path.open("rb") as stream:
                    actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError:
                raise EvidenceError("冻结证据文件不可读。") from None
            if actual_sha != expected_sha:
                raise EvidenceError("冻结证据文件完整性失败。")
            self._verified_pdf_cache.add(cache_key)
        target = self.rendered_evidence_root / f"{expected_sha[:24]}-p{pdf_page:04d}.png"
        if target.is_file():
            try:
                cached = target.read_bytes()
                if cached:
                    return target, cached
            except OSError:
                pass
        self.rendered_evidence_root.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".tmp-{os.getpid()}-{pdf_page}-{os.urandom(4).hex()}.png")
        try:
            with pypdfium2.PdfDocument(str(pdf_path)) as doc:
                if not (1 <= pdf_page <= len(doc)):
                    raise EvidenceError("公司 PDF 证明页码超出原件范围。")
                with closing(doc[pdf_page - 1]) as page:
                    w, h = page.get_size()
                    scale = max(0.5, min(160.0 / 72.0, 2400.0 / max(w, h, 1.0)))
                    with closing(page.render(scale=scale)) as bitmap:
                        with bitmap.to_pil() as rendered:
                            rgb = rendered.convert("RGB")
                            rw, rh = rgb.size
                            if rw * rh > 18_000_000:
                                shrink = math.sqrt(18_000_000 / float(rw * rh))
                                rgb = rgb.resize(
                                    (max(1, int(rw * shrink)), max(1, int(rh * shrink))),
                                    Image.Resampling.LANCZOS,
                                )
                            buf = io.BytesIO()
                            rgb.save(buf, format="PNG", compress_level=3)
                            png_bytes = buf.getvalue()
            tmp.write_bytes(png_bytes)
            os.replace(tmp, target)
            return target, png_bytes
        except EvidenceError:
            tmp.unlink(missing_ok=True)
            raise
        except Exception:
            tmp.unlink(missing_ok=True)
            raise EvidenceError("公司 PDF 证明页渲染失败。") from None

    def _read_official_company_ocr(self, row):
        from company_bid.material_deepseek_ocr import engine_fingerprint, recognize
        from company_bid.runtime import Executor, NodeSpec
        from company_bid.storage import process_lock

        sha256 = row["sha256"]
        pdf_page = row.get("pdf_page")
        cache_key = f"{sha256}-p{int(pdf_page):04d}" if pdf_page is not None else sha256
        binding = self.ocr_root / "by-image" / (cache_key + ".json")
        binding.parent.mkdir(parents=True, exist_ok=True)
        with process_lock(binding.with_suffix(".lock")):
            if prior := self._company_ocr_rows(row):
                return prior
            key_file = os.environ.get("DSH_BID_OCR_CREDENTIAL_FILE")
            if not key_file:
                raise EvidenceError("本次运行尚未启用按需官网 OCR。")
            try:
                with Path(key_file).open("rb") as source:
                    key = source.read(513).decode("utf-8-sig").strip()
            except (OSError, UnicodeError):
                raise EvidenceError("官网 OCR 凭据不可读。") from None
            if not 15 < len(key) < 512 or any(char.isspace() for char in key):
                raise EvidenceError("官网 OCR 凭据格式无效。")
            key_name = "DSH_BID_INTERNAL_OCR_KEY"
            if pdf_page is not None:
                rendered_path, png_bytes = self._render_company_pdf_page(row)
                target_image_path = str(rendered_path)
                target_image_sha = hashlib.sha256(png_bytes).hexdigest()
                locator = f"pdf/page[{int(pdf_page)}]"
            else:
                self.evidence_image(row["evidence_id"])
                target_image_path = row["path"]
                target_image_sha = sha256
                locator = "full_image"
            options = {"engine": "deepseek_ocr", "auth_env": key_name, "max_attempts": 1, "max_run_calls": 1,
                       "max_run_usd": "0.0015", "reserve_usd_per_page": "0.0015", "timeout_seconds": 75}
            options["expected_engine_fingerprint"] = engine_fingerprint(options)
            identity = {"source_id": row["source_id"], "source_sha256": sha256, "target": locator,
                        "image_sha256": target_image_sha, "crop_box_normalized": None, "rotate_clockwise": 0,
                        "usage_scope": "bid_comparison_evidence_reading"}

            def transcribe(ctx, initial):
                result = recognize(ctx, image_path=target_image_path, image_sha256=target_image_sha,
                                   identity=initial, options=options)
                return {"status": result["reading_status"], "source_sha256": sha256, "image_sha256": target_image_sha,
                        "locator": locator, "provider": result["provider"], "text": result["text"],
                        "response_sha256": result["response_raw_sha256"], "raw_ref": result["response_raw_ref"],
                        "billing": result["billing"], "usage": result["usage"]}

            executor = Executor(self.ocr_root, [NodeSpec("OCR", "dsh-company-ocr.v1", transcribe)],
                                {"run_purpose": "bid_comparison_evidence_reading", "debug_capture": True,
                                 "options": options})
            run_id = executor.create_run(identity)
            staging = binding.with_suffix(".staging")
            staging.write_text(json.dumps({"run_id": run_id, "source_sha256": sha256}), encoding="utf-8")
            os.replace(staging, binding)
            prior_key = os.environ.get(key_name)
            os.environ[key_name] = key
            try:
                executor.execute(run_id)
            finally:
                if prior_key is None:
                    os.environ.pop(key_name, None)
                else:
                    os.environ[key_name] = prior_key
            return self._company_ocr_rows(row)

    def _pdf_image(self, page_number, crop, source_id=None, *, rotate_cw=0.0, region=None):
        with pypdfium2.PdfDocument(self.pdf_data[self._pdf_source(source_id)]) as pdf:
            with closing(pdf[page_number - 1]) as page:
                with closing(page.render(scale=min(3, 2400 / max(page.get_size())))) as bitmap:
                    return _image_block(bitmap.to_pil(), crop, rotate_cw=rotate_cw, region=region)

    def _page_range_view(self, page, end_page, *, source_id=None, limit=None):
        source_id = self._pdf_source(source_id)
        pdf = _fetch(self.pdf_rows, source_id, "采购 PDF")
        total_pages = len(self.pdf_texts[source_id])
        if not 1 <= page <= total_pages:
            raise EvidenceError("物理页超出冻结 PDF 范围。")
        if end_page < page:
            raise EvidenceError("end_page 不得小于 page。")
        requested_end = min(end_page, total_pages)
        batch_end = min(requested_end, page + 5)
        char_budget = min(limit or 10000, 12000)
        pages_out = []
        used_chars = 0
        next_page = None
        unread_map = getattr(self, "unread_ocr_pages", {}).get(source_id, {})
        symbol_map = self.pdf_symbol_counts.get(source_id, {})
        for pno in range(page, batch_end + 1):
            unread = unread_map.get(pno)
            if unread is not None:
                entry = {
                    "page": pno,
                    "text_source": "unread_ocr",
                    "unread_ocr_page": unread,
                    "notice": "该扫描页自动识别返回空文本或不可读，请单页调用 view=image 核看原图并在清单列待核。",
                }
                pages_out.append(entry)
                used_chars += 120
                continue
            text = self._page(pno, source_id)
            transcript = self.tender_ocr[source_id].get(pno)
            grids = self._page_grids(pno, source_id)
            summaries = [{"table": idx, "row_count": len(g["rows"]), "column_count": len(g["widths"]),
                          "merges_count": len(g["merges"])} for idx, g in enumerate(grids, 1)]
            cost = max(len(text), 40)
            if pages_out and used_chars + cost > char_budget:
                next_page = pno
                break
            entry = {
                "page": pno,
                "text_source": _OFFICIAL_OCR if transcript is not None else "native",
                "native_tables": summaries,
            }
            if len(text) > char_budget:
                entry["text"] = text[:char_budget]
                entry["truncated"] = True
                entry["text_length"] = len(text)
                entry["next_text_offset"] = char_budget
                used_chars += char_budget
            else:
                entry["text"] = text
                used_chars += cost
            if transcript is not None:
                entry["ocr_provenance"] = _public(transcript, "rendered_png_sha256", "response_sha256", "purpose")
                if ocr_tables := transcript.get("tables"):
                    entry["ocr_tables"] = ocr_tables
                if transcript.get("layout_findings"):
                    entry["layout_findings"] = transcript["layout_findings"]
                    entry["layout_notice"] = "OCR 表格有行尾空占位格，请查看原页图核对相应行列。"
            if count := symbol_map.get(pno):
                entry["pua_symbol_count"] = count
                entry["symbol_notice"] = "原生文字含未确认的勾选框或公式符号，请单页 view=image 核对原图。"
            pages_out.append(entry)
        if next_page is None and batch_end < requested_end:
            next_page = batch_end + 1
        return [_text_block({
            "source_id": source_id,
            "source_sha256": pdf["sha256"],
            **_public(pdf, "role"),
            "start_page": page,
            "read_until_page": pages_out[-1]["page"],
            "total_pages": total_pages,
            "next_page": next_page,
            "pages": pages_out,
        })]

    def _page_view(self, page, view="text", table=1, rows_offset=0, text_offset=0, limit=None,
                   crop=None, source_id=None, rotate_cw=0.0, region=None, end_page=None):
        if end_page is not None and end_page != page:
            if view != "text":
                raise EvidenceError("连续多页读取（end_page）仅支持 view='text'；查看原图或表网格请单页调用。")
            return self._page_range_view(page, end_page, source_id=source_id, limit=limit)
        source_id = self._pdf_source(source_id)
        pdf = _fetch(self.pdf_rows, source_id, "采购 PDF")
        text = self._page(page, source_id)
        header = {"source_id": source_id, "source_sha256": pdf["sha256"], "page": page, **_public(pdf, "role")}
        transcript = self.tender_ocr[source_id].get(page)
        unread = getattr(self, "unread_ocr_pages", {}).get(source_id, {}).get(page)
        if unread is not None:
            header.update(unread_ocr_page=unread, text_source="unread_ocr",
                          notice="该扫描页自动识别返回空文本或不可读，未编造正文。请用 view=image 核看原图（支持 rotate_cw/region/crop 旋正放大），"
                                 "并在《待办与风险清单》注明来源名称及物理页码，交经办核对原件。")
        ocr_tables = transcript.get("tables", []) if transcript is not None else []
        if transcript and transcript.get("layout_findings"):
            header.update(layout_findings=transcript["layout_findings"],
                          layout_notice="OCR 表格有行尾空占位格，请查看原页图核对相应行列。")
        if view == "image":
            if _images_enabled():
                img_header = {**header, "crop": crop}
                if _normalize_rotate_cw(rotate_cw):
                    img_header["rotate_cw"] = _normalize_rotate_cw(rotate_cw)
                if region and region != "full":
                    img_header["region"] = region
                return [_text_block(img_header), self._pdf_image(page, crop, source_id, rotate_cw=rotate_cw, region=region)]
            header["image_delivery"] = "当前模型使用文本工具。以下为本原页原生文字和已认证的 OCR 转录；网格使用 view=tables 或 table。"
        if unread is not None:
            return [_text_block(header)]
        if count := self.pdf_symbol_counts.get(source_id, {}).get(page):
            header.update(pua_symbol_count=count,
                          symbol_notice="原生文字含未确认的勾选框或公式符号。请用 view=\"image\" 核对原图；"
                                        "文字工具无法查看原图时，将具体选项或运算符列为经办待核。")
        grids = self._page_grids(page, source_id)
        summaries = [{"table": index, "row_count": len(grid["rows"]), "column_count": len(grid["widths"]),
                      "merges_count": len(grid["merges"])} for index, grid in enumerate(grids, 1)]
        if view == "tables":
            tables = [{**summary, "bbox": grid["bbox"]} for summary, grid in zip(summaries, grids)]
            if not tables and ocr_tables:
                tables = [{**shape, "source": _OFFICIAL_OCR} for shape in ocr_tables]
            return [_text_block({**header, "tables": tables})]
        if view == "table":
            grid = self.tender_table(page, table, source_id)
            window = self._grid_page(grid, rows_offset, limit or 12)
            slots = _fillable_slots(grid, rows_offset, len(window["rows"]))
            return [_text_block({**header, "table": table, **window, "fillable_slots": slots})]
        header["native_tables"] = summaries
        window = _text_window(text, text_offset, min(limit or 6000, 10000))
        if transcript is not None:
            provenance = _public(transcript, "rendered_png_sha256", "response_sha256", "purpose")
            output = {**header, "text_source": _OFFICIAL_OCR, "ocr_transcription": {**provenance, **window}}
            if ocr_tables:
                output["ocr_tables"] = ocr_tables
            return [_text_block(output)]
        ocr = self._ocr(pdf["sha256"], page)
        return [_text_block({**header, "text_source": "native", "native": window,
                             "ocr_unverified_transcription": [self._ocr_text(row, text_offset, limit) for row in ocr]})]

    @staticmethod
    def _grid_page(grid, offset, limit):
        rows = _window(grid["rows"], offset, min(limit, 25))
        return {**_public(grid, "widths", "merges", "bbox", "row_heights_cm"), "rows": rows["items"],
                "rows_offset": offset, "total_rows": rows["total"], "next_rows_offset": rows["next_offset"]}

    @staticmethod
    def _ocr_text(row, offset, limit, *, redact_pricing: bool = False):
        raw_text = str(row.get("text") or "")
        pricing_redacted = 0
        if redact_pricing and raw_text:
            try:
                from company_bid.platform.protected_pricing import redact_itemized_pricing_text

                raw_text, _, pricing_redacted, _ = redact_itemized_pricing_text(raw_text)
            except Exception:
                pass
        out = {**_public(row, "locator", "image_sha256", "response_sha256", "provider", "status", "usage", "billing"),
               **_text_window(raw_text, offset, min(limit or 6000, 10000))}
        if pricing_redacted:
            out["pricing_redacted_count"] = pricing_redacted
        return out

    def _docx_source(self, source_id):
        if source_id is not None:
            return source_id
        return (self.main_tender["source_id"] if self.main_tender["format"] == "docx"
                else next(iter(self.docx_blocks), None))

    def _docx_block(self, source_id, block):
        blocks = _fetch(self.docx_blocks, source_id, "招标 DOCX")
        if type(block) is not int or not 1 <= block <= len(blocks):
            raise EvidenceError("DOCX 块编号超出冻结来源范围。")
        return blocks[block - 1]

    @staticmethod
    def _docx_slots(item, offset, count):
        return [{**slot, "row": slot["cell"][0], "column": slot["cell"][1]}
                for slot in _fillable_slots(item, offset, count)]

    def docx_table_block(self, source_id, block):
        """Return the native grid and physical body index for same-source XML assembly."""
        source_id = self._docx_source(source_id)
        self.tender_docx_bytes(source_id)
        item = self._docx_block(source_id, block)
        if item["type"] != "table":
            raise EvidenceError("指定 DOCX 块不是原生表格。")
        return {**{key: value for key, value in item.items() if not key.startswith("_")},
                "source_id": source_id, "fillable_slots": self._docx_slots(item, 0, len(item["rows"]))}

    def docx_section_blocks(self, source_id, start_block, end_block):
        """Return a contiguous paragraph-only range and physical body indices for native XML cloning."""
        source_id = self._docx_source(source_id)
        self.tender_docx_bytes(source_id)
        blocks = _fetch(self.docx_blocks, source_id, "招标 DOCX")
        if (type(start_block) is not int or type(end_block) is not int
                or not 1 <= start_block <= end_block <= len(blocks)):
            raise EvidenceError("source_section 块号范围超出冻结 DOCX 范围。")
        if end_block - start_block + 1 > 80:
            raise EvidenceError("source_section 单次最多引用 80 个连续段落块，请按小节拆分。")
        selected = blocks[start_block - 1:end_block]
        non_para = [item["block"] for item in selected if item["type"] != "paragraph"]
        if non_para:
            raise EvidenceError(
                f"source_section 仅支持纯段落区间（第 {non_para[0]} 块为表格，请用 source_table 装配并在表前后分段引用）。"
            )
        return {
            "source_id": source_id,
            "start_block": start_block,
            "end_block": end_block,
            "blocks": [
                {"block": item["block"], "body_index": item["body_index"], "text": item["text"]}
                for item in selected
            ],
        }

    def _docx_view(self, source_id=None, block=None, end_block=None, offset=0, limit=None, rows_offset=0):
        source_id = self._docx_source(source_id)
        blocks = _fetch(self.docx_blocks, source_id, "官方随附 DOCX")
        header = _public(self.docx_rows[source_id], "source_id", "sha256", "title", "parent_id", "role")
        header.update(is_main=self.main_tender == {"format": "docx", "source_id": source_id}, block_count=len(blocks))
        structure_keys = (
            "block", "type", "paragraph_kind", "heading_level", "style",
            "page_break", "align", "indent_chars", "textbox_frames",
        )
        if block is None:
            if end_block is not None:
                raise EvidenceError("指定 end_block 时须同时提供起始 block。")
            list_limit = 25 if limit is None else min(limit, 60)
            summaries = []
            for item in blocks:
                if item["type"] == "paragraph":
                    text = item["text"]
                    if not text.strip() and item.get("textbox_frames"):
                        preview_src = "[原件文本框] " + " / ".join(item["textbox_frames"])
                        summary = {"preview": preview_src[:_DOCX_PREVIEW_LENGTH]}
                    else:
                        summary = {"preview": text[:_DOCX_PREVIEW_LENGTH]}
                    if len(text) > _DOCX_PREVIEW_LENGTH:
                        summary.update(truncated=True, text_length=len(text))
                else:
                    summary = {"row_count": len(item["rows"]), "column_count": len(item["widths"]),
                               "first_row": [cell[:80] for cell in item["rows"][0]] if item["rows"] else []}
                summaries.append({**_public(item, *structure_keys), **summary})
            return {**header, **_window(summaries, offset, list_limit)}
        if end_block is not None and end_block != block:
            if end_block < block:
                raise EvidenceError("end_block 不得小于 block。")
            self._docx_block(source_id, block)
            requested_end = min(end_block, len(blocks))
            batch_end = min(requested_end, block + 29)
            char_budget = 10000
            items_out = []
            used_chars = 0
            next_block = None
            for bno in range(block, batch_end + 1):
                item = blocks[bno - 1]
                if item["type"] == "paragraph":
                    txt = item["text"]
                    cost = max(len(txt), 30)
                    if items_out and used_chars + cost > char_budget:
                        next_block = bno
                        break
                    if len(txt) > char_budget:
                        items_out.append({
                            **_public(item, *structure_keys),
                            "text": txt[:char_budget],
                            "truncated": True,
                            "text_length": len(txt),
                            "next_text_offset": char_budget,
                            "full": False,
                        })
                        used_chars += char_budget
                    else:
                        items_out.append({**_public(item, *structure_keys), "text": txt, "full": True})
                        used_chars += cost
                else:
                    all_rows = item["rows"]
                    preview_rows = []
                    table_chars = 0
                    max_preview_rows = min(len(all_rows), 15)
                    for row in all_rows[:max_preview_rows]:
                        row_cost = sum(len(cell) for cell in row) + 12
                        if preview_rows and items_out and used_chars + table_chars + row_cost > char_budget:
                            break
                        if preview_rows and table_chars + row_cost > char_budget:
                            break
                        preview_rows.append(row)
                        table_chars += row_cost
                    if not preview_rows and all_rows:
                        if items_out and used_chars + 200 > char_budget:
                            next_block = bno
                            break
                        preview_rows.append(all_rows[0])
                        table_chars += sum(len(cell) for cell in all_rows[0]) + 12
                    is_full_table = len(preview_rows) == len(all_rows)
                    entry = {
                        **_public(item, *structure_keys),
                        "row_count": len(all_rows),
                        "column_count": len(item["widths"]),
                        "merges_count": len(item["merges"]),
                        "fillable_slots_count": len(self._docx_slots(item, 0, len(all_rows))),
                        "rows": preview_rows,
                        "full": is_full_table,
                    }
                    if not is_full_table:
                        entry["truncated_rows"] = True
                        entry["note"] = "表行已截断；如需完整网格或 fillable_slots 坐标，请单块调用 bid_tender_docx(block=...)"
                    items_out.append(entry)
                    used_chars += max(table_chars, 60)
            if next_block is None and batch_end < requested_end:
                next_block = batch_end + 1
            return {
                **header,
                "start_block": block,
                "read_until_block": items_out[-1]["block"],
                "next_block": next_block,
                "blocks": items_out,
            }
        item = self._docx_block(source_id, block)
        if item["type"] == "table":
            data = self._grid_page(item, rows_offset, 12 if limit is None else limit)
            data["fillable_slots"] = self._docx_slots(item, rows_offset, len(data["rows"]))
        else:
            data = _text_window(item["text"], offset, 6000)
        return {**header, **_public(item, *structure_keys), **data}

    @staticmethod
    def _sheet_summary(sheet):
        return _public(sheet, "name", "row_count", "column_count", "visibility")

    @staticmethod
    def _xlsx_cell_preview(cell):
        preview = dict(cell)
        for key in ("value", "raw_value", "formula"):
            value = cell.get(key)
            if value is not None and len(value) > 400:
                preview[key] = value[:400]
                preview[key + "_length"] = len(value)
        return preview

    def _xlsx_view(self, source_id=None, sheet=None, rows_offset=0, columns_offset=0,
                   columns_limit=30, cell=None, offset=0, limit=12):
        source_id = source_id or next(iter(self.xlsx_rows), None)
        source = _fetch(self.xlsx_rows, source_id, "招标 XLSX")
        from company_bid.tender_xlsx import cell_position
        from company_bid.platform.uploads import LibraryProblem

        sheets = self.xlsx_sheets[source_id]
        header = _public(source, "source_id", "sha256", "title", "parent_id", "role")
        if sheet is None:
            if cell is not None:
                raise EvidenceError("读取单元格时须指定工作表名称。")
            return {**header, **_window([self._sheet_summary(tab) for tab in sheets], offset, limit)}
        selected = next((tab for tab in sheets if tab["name"] == sheet), None)
        if selected is None:
            raise EvidenceError("工作表不在冻结 XLSX 来源内。")
        header.update(sheet=sheet, total_rows=selected["row_count"], total_columns=selected["column_count"])
        if cell is not None:
            try:
                row_number, column = cell_position(cell)
            except LibraryProblem:
                raise EvidenceError("请提供工作表内有效的 A1 单元格坐标。") from None
            row = next((item for item in selected["rows"] if item["row"] == row_number), None)
            match = next((item for item in row["cells"] if item["column"] == column), None) if row else None
            return {**header, "cell": match, "coordinate": f"{sheet}!{cell}"}
        end_row = min(rows_offset + limit, selected["row_count"])
        end_column = min(columns_offset + columns_limit, selected["column_count"])
        visible = [{"row": row["row"], "cells": [self._xlsx_cell_preview(item) for item in row["cells"]
                                                  if columns_offset < item["column"] <= end_column]}
                   for row in selected["rows"] if rows_offset < row["row"] <= end_row]

        def overlaps(address):
            (r0, c0), (r1, c1) = map(cell_position, address.split(":"))
            return r0 <= end_row and r1 > rows_offset and c0 <= end_column and c1 > columns_offset

        return {**header, "rows": visible, "merges": [span for span in selected["merges"] if overlaps(span)],
                "rows_offset": rows_offset, "columns_offset": columns_offset,
                "next_rows_offset": end_row if end_row < selected["row_count"] else None,
                "next_columns_offset": end_column if end_column < selected["column_count"] else None}

    @staticmethod
    def _classify_tender_zone(text: str) -> str | None:
        sample = unicodedata.normalize("NFKC", text or "").strip()
        if not sample:
            return None
        if re.search(r"(?:响应文件|投标文件|比选文件|询比文件).{0,6}格式|格式要求|范本|附件格式", sample):
            return "response_format"
        if re.search(r"工程量清单|报价表|报价要求|开标一览表|分项报价|最高(?:投标|响应)?限价|控制价|暂估价|暂列金额", sample):
            return "pricing"
        if re.search(r"评标办法|评审标准|评审办法|评分标准|评分细则|综合评分|初步评审|详细评审|废标|否决", sample):
            return "evaluation"
        if re.search(r"技术规范|技术要求|采购需求|服务需求|工程技术|施工技术|技术标准|验收标准", sample):
            return "technical"
        if re.search(r"合同条款|合同协议|专用合同|通用合同|合同范本", sample):
            return "contract"
        if re.search(r"资格要求|资格条件|合格投标人|资质要求|供应商资格", sample):
            return "qualification"
        if re.search(r"招标公告|采购公告|询比公告|比选公告|谈判公告|投标人须知|供应商须知|前附表", sample):
            return "announcement"
        return None

    @staticmethod
    def _pdf_outline_bookmarks(pdf_bytes: bytes) -> list[dict]:
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            raw_outline = reader.outline
            if not raw_outline:
                return []
            items: list[dict] = []

            def walk(entries, depth=1):
                for entry in entries:
                    if len(items) >= 60:
                        return
                    if isinstance(entry, list):
                        walk(entry, min(depth + 1, 3))
                        continue
                    title = str(getattr(entry, "title", "") or "").strip()
                    if not title:
                        continue
                    try:
                        page_no = reader.get_destination_page_number(entry) + 1
                    except Exception:
                        continue
                    items.append({"page": page_no, "level": depth, "title": title[:80]})

            walk(raw_outline)
            return items
        except Exception:
            return []

    def _tender_map(self) -> dict:
        """Build a zero-cost, single-call structural map across all frozen tender sources."""
        heading_line_re = re.compile(
            r"^\s*(?:第[一二三四五六七八九十百\d]+[章节部分篇卷]\s*[^\n]{1,50}|"
            r"[一二三四五六七八九十]+、\s*[^\n]{1,48}|"
            r"(?:附[件录表]\s*\d*[\s:：、.-]*[^\n]{1,48}))\s*$"
        )
        files = []
        pdf_maps = []
        for sid, row in self.pdf_rows.items():
            texts = self.pdf_texts[sid]
            unread = sorted(self.unread_ocr_pages[sid])
            files.append({
                **_public(row, "source_id", "title", "role"),
                "format": "pdf",
                "is_main": self.main_tender == {"format": "pdf", "source_id": sid},
                "physical_pages": len(texts),
                **({"unread_ocr_pages": unread} if unread else {}),
            })
            headings = []
            key_zones: dict[str, list[int]] = {}
            for page_no, page_text in enumerate(texts, 1):
                lines = [ln.strip() for ln in unicodedata.normalize("NFKC", page_text or "").splitlines() if ln.strip()]
                page_zone = self._classify_tender_zone(" ".join(lines[:12]))
                if page_zone:
                    zone_pages = key_zones.setdefault(page_zone, [])
                    if len(zone_pages) < 25:
                        zone_pages.append(page_no)
                for ln in lines[:10]:
                    if len(headings) >= 80:
                        break
                    if 2 <= len(ln) <= 65 and heading_line_re.match(ln):
                        z = self._classify_tender_zone(ln)
                        entry = {"page": page_no, "title": ln}
                        if z:
                            entry["zone"] = z
                        headings.append(entry)
            bookmarks = self._pdf_outline_bookmarks(self.pdf_data[sid])
            pdf_maps.append({
                "source_id": sid,
                "title": row["title"],
                "physical_pages": len(texts),
                "bookmarks": bookmarks,
                "headings": headings,
                "key_zones": key_zones,
                "unread_ocr_pages": unread,
            })

        docx_maps = []
        for sid, row in self.docx_rows.items():
            blocks = self.docx_blocks[sid]
            files.append({
                **_public(row, "source_id", "title", "role"),
                "format": "docx",
                "is_main": self.main_tender == {"format": "docx", "source_id": sid},
                "block_count": len(blocks),
            })
            headings = []
            tables = []
            for item in blocks:
                if item["type"] == "paragraph":
                    txt = item["text"].strip()
                    is_heading = item.get("paragraph_kind") == "heading" or (
                        2 <= len(txt) <= 65 and bool(heading_line_re.match(txt))
                    )
                    if is_heading and txt and len(headings) < 80:
                        entry = {
                            "block": item["block"],
                            "level": item.get("heading_level") or 2,
                            "title": txt[:80],
                        }
                        if zone := self._classify_tender_zone(txt):
                            entry["zone"] = zone
                        headings.append(entry)
                elif item["type"] == "table":
                    if len(tables) < 40:
                        first_row = [cell.strip()[:40] for cell in (item["rows"][0] if item["rows"] else [])[:6]]
                        tables.append({
                            "block": item["block"],
                            "row_count": len(item["rows"]),
                            "column_count": len(item["widths"]),
                            "fillable_slots": len(self._docx_slots(item, 0, len(item["rows"]))),
                            "first_row": first_row,
                        })
            for idx, hd in enumerate(headings):
                next_blk = headings[idx + 1]["block"] - 1 if idx + 1 < len(headings) else len(blocks)
                hd["end_block"] = max(hd["block"], next_blk)
            docx_maps.append({
                "source_id": sid,
                "title": row["title"],
                "block_count": len(blocks),
                "headings": headings,
                "tables": tables,
                "total_tables": sum(1 for item in blocks if item["type"] == "table"),
            })

        xlsx_maps = []
        for sid, row in self.xlsx_rows.items():
            sheets = self.xlsx_sheets[sid]
            files.append({
                **_public(row, "source_id", "title", "role"),
                "format": "xlsx",
                "sheet_count": len(sheets),
            })
            sheet_summaries = []
            for tab in sheets[:30]:
                header_preview = []
                for r in tab.get("rows", [])[:3]:
                    vals = [str(c.get("value") or "").strip()[:36] for c in r.get("cells", [])[:8] if str(c.get("value") or "").strip()]
                    if vals:
                        header_preview.append(vals)
                sheet_summaries.append({
                    **self._sheet_summary(tab),
                    "header_preview": header_preview[:2],
                })
            xlsx_maps.append({
                "source_id": sid,
                "title": row["title"],
                "sheets": sheet_summaries,
                "total_sheets": len(sheets),
            })

        out = {
            "main_tender": self.main_tender,
            "files": files,
            "pdf_maps": pdf_maps,
            "docx_maps": docx_maps,
            "xlsx_maps": xlsx_maps,
            "unread_supplements_count": len(self.unread_supplements),
        }
        if preflight := self._writing_preflight():
            out["writing_preflight"] = preflight
        if self.tender_file_roles and self.tender_file_roles.get("file_roles"):
            out["file_roles"] = self.tender_file_roles["file_roles"]
        if self.excluded_tender_files:
            out["excluded_tender_files"] = self.excluded_tender_files
            out["excluded_tender_files_notice"] = (
                "以下上传文件经语义归类判定为非招标内部底稿或疑似其他项目无关文件，已自动隔离不作为招标依据，"
                "请在《待办与风险清单》P0/P3 提醒经办核对是否误传。"
            )
        if self.tender_unpack is not None:
            out["unpack_blueprint"] = self.tender_unpack
        return out

    def _sources(self, scope="all", category=None, offset=0, limit=12):
        tender = [{**_public(row, "source_id", "title", "sha256", "parent_id", "role"), "format": "pdf",
                   "physical_pages": len(self.pdf_texts[key])} for key, row in self.pdf_rows.items()]
        for source in tender:
            if pages := self.unread_ocr_pages[source["source_id"]]:
                source["unread_ocr_pages"] = sorted(pages)
        tender.extend({**_public(row, "source_id", "title", "sha256", "parent_id", "role"), "format": "docx",
                       "is_main": self.main_tender == {"format": "docx", "source_id": key},
                       "block_count": len(self.docx_blocks[key])} for key, row in self.docx_rows.items())
        tender.extend({**_public(row, "source_id", "title", "sha256", "parent_id", "role"), "format": "xlsx",
                       "sheets": [self._sheet_summary(tab) for tab in self.xlsx_sheets[key]]}
                      for key, row in self.xlsx_rows.items())
        tender.extend({**_public(row, "source_id", "title", "sha256"), "role": "project_supplement",
                       "status": "项目补充资料待经办读取。原生 XLSX 工具仅用于正式招标附件。"}
                      for row in self.unread_supplements)
        cat_priority = {
            "business_license": 0,
            "qualification_certificate": 1,
            "financial_audit": 2,
            "other": 3,
            "personnel_social_security": 4,
            "performance_contract": 5,
        }
        groups = [
            {**_public(row, "group_id", "title", "category"), "image_count": len(row["evidence_ids"])}
            for row in self.groups.values()
            if row["group_id"] not in self._departed_groups
            and (not category or row.get("category") == category)
        ]
        groups.sort(key=lambda item: cat_priority.get(item.get("category", ""), 9))
        page = _window({"all": tender + groups, "tender": tender, "company": groups}[scope], offset, limit)
        if scope in {"all", "tender"} and offset == 0:
            preflight = self._writing_preflight()
            if preflight:
                page["writing_preflight"] = preflight
        return page

    def _writing_preflight(self):
        """Deterministic list of mandatory response forms and scoring items for turn-1 planning."""
        try:
            if __package__:
                from . import guardrail
            else:
                import guardrail
            issued = dict(guardrail.word_response_attachments(self))
            docx_by_source = {}
            for sid, block_no in guardrail.word_response_tables(self):
                if sid not in issued:
                    docx_by_source.setdefault(sid, []).append(block_no)
            eval_sources = guardrail._evaluation_sources(self)
        except Exception:
            return None
        info = {}
        if issued:
            info["required_issued_forms"] = [
                {"source_id": sid, "title": self.docx_rows[sid]["title"]}
                for sid in issued if sid in self.docx_rows
            ]
        if docx_by_source:
            info["required_docx_response_tables"] = [
                {"source_id": sid, "title": self.docx_rows[sid]["title"], "blocks": sorted(blocks)}
                for sid, blocks in docx_by_source.items() if sid in self.docx_rows
            ]
        if eval_sources:
            info["evaluation_dimensions"] = [
                {"dimension": dim, "item_count": len(tbl["items"]), "items": list(tbl["items"].values())[:25]}
                for dim, tbl in eval_sources.items()
            ]
            info["recommended_index_headers"] = ["序号", "评审项目", "评审标准", "标准分", "本稿对应位置与页码"]
        return info or None

    def _tender_search(self, query, scope="all", offset=0, limit=12):
        terms = _terms(query)
        hits = []
        if scope in {"all", "pdf"}:
            for source_id, texts in self.pdf_texts.items():
                unread = getattr(self, "unread_ocr_pages", {}).get(source_id, {})
                for page, text in enumerate(texts, 1):
                    if page in unread:
                        continue
                    transcript = self.tender_ocr[source_id].get(page)
                    if (excerpt := _snippet(text, terms)) is not None:
                        hits.append({"source_id": source_id, "page": page,
                                     "origin": "ocr_transcription" if transcript else "pdf_native",
                                     "text_source": _OFFICIAL_OCR if transcript else "native", "excerpt": excerpt})
                    if transcript:
                        continue
                    for ocr in self._ocr(self.pdf_rows[source_id]["sha256"], page):
                        if (excerpt := _snippet(ocr["text"], terms)) is not None:
                            hits.append({"source_id": source_id, "page": page, "origin": "ocr_transcription",
                                         "locator": ocr["locator"], "excerpt": excerpt})
        if scope in {"all", "docx"}:
            for source_id, blocks in self.docx_blocks.items():
                for block in blocks:
                    text = block["text"] if block["type"] == "paragraph" else "\n".join(" | ".join(row) for row in block["rows"])
                    if (excerpt := _snippet(text, terms)) is not None:
                        hits.append({"source_id": source_id, "block": block["block"], "origin": "docx_native", "excerpt": excerpt,
                                     "role": self.docx_rows[source_id].get("role", "tender")})
        if scope in {"all", "xlsx"}:
            for source_id, sheets in self.xlsx_sheets.items():
                role = self.xlsx_rows[source_id].get("role", "tender")
                for sheet in sheets:
                    for row in sheet["rows"]:
                        for cell in row["cells"]:
                            matches = dict.fromkeys([cell["value"], cell.get("formula")])
                            if cell["value_type"] in {"number", "date", "datetime", "time"}:
                                matches[cell["raw_value"]] = None
                            text = "\n".join(value for value in matches if value is not None)
                            if text and (excerpt := _snippet(text, terms)) is not None:
                                hits.append({"source_id": source_id, "sheet": sheet["name"],
                                             **_public(cell, "cell", "row", "column", "coordinate", "formula_cache_status"),
                                             "role": role, "origin": "xlsx_native", "excerpt": excerpt})
        return _window(hits, offset, limit)

    def _evidence_header(self, row):
        return {**_public(row, "evidence_id", "source_id", "group_id", "title", "category", "page_index", "pdf_page", "page_role", "sha256"),
                "catalog_hint": row.get("description", ""),
                "ocr_available": any(match["text"].strip() for match in self._company_ocr_rows(row))}

    def _company_search(self, query, category=None, offset=0, limit=12):
        terms = _terms(query)
        cat_priority = {
            "business_license": 0,
            "qualification_certificate": 1,
            "financial_audit": 2,
            "other": 3,
            "performance_contract": 4,
            "personnel_social_security": 5,
        }
        ranked = []
        for idx, row in enumerate(self.evidence.values()):
            if row["group_id"] in self._departed_groups:
                continue
            if category and row.get("category") != category:
                continue
            header = self._evidence_header(row)
            catalog = " ".join(str(header[key]) for key in ("title", "category", "catalog_hint") if key in header)
            fragments = []
            for ocr in self._company_ocr_rows(row):
                ocr_txt = str(ocr.get("text") or "")
                if ocr_txt:
                    try:
                        from company_bid.platform.protected_pricing import redact_itemized_pricing_text

                        ocr_txt, _, _, _ = redact_itemized_pricing_text(ocr_txt)
                    except Exception:
                        pass
                if (excerpt := _snippet(ocr_txt, terms)) is not None:
                    fragments.append(dict(origin="ocr_transcription", excerpt=excerpt, locator=ocr["locator"]))
            if (excerpt := _snippet(catalog, terms)) is not None:
                fragments.append({"origin": "catalog_hint", "excerpt": excerpt})
            if fragments:
                title_lower = str(header.get("title") or "").casefold()
                title_hits = sum(1 for term in terms if term in title_lower)
                ranked.append((
                    (cat_priority.get(row.get("category", ""), 9), 0 if title_hits else 1, -title_hits, idx),
                    {**_public(header, "evidence_id", "group_id", "title", "category", "page_index"), "matches": fragments},
                ))
        ranked.sort(key=lambda item: item[0])
        hits = [item[1] for item in ranked]
        return _window(hits, offset, limit)

    def evidence_group(self, group_id):
        if group_id in self._departed_groups:
            raise EvidenceError("已离职人员档案不可用作投标证明。")
        group = _fetch(self.groups, group_id, "资料组")
        return [self._evidence_header(self.evidence[key]) for key in group["evidence_ids"]]

    def evidence_image(self, evidence_id):
        row = _fetch(self.evidence, evidence_id, "公司原件")
        if row["group_id"] in self._departed_groups:
            raise EvidenceError("已离职人员档案不可用作投标证明。")
        if row.get("pdf_page") is not None:
            _, png_bytes = self._render_company_pdf_page(row)
            return png_bytes, "image/png"
        return _bytes(row), row["mime_type"]

    def _company_group(self, group_id, offset=0, limit=12):
        group = _fetch(self.groups, group_id, "资料组")
        return {**_public(group, "group_id", "title", "category"), **_window(self.evidence_group(group_id), offset, limit)}

    def _company_facts(self, offset=0, limit=12):
        result = _window(self.facts + self.authorizations, offset, limit)
        if self.company:
            result["fixed_company"] = _public(self.company, "name", "source_refs")
        return result

    def _archive_summary(self):
        from company_bid.platform.writing_habits import LAYOUT_BLOCK_CAPABILITIES, PRECEDENCE_RULE_ZH

        out = dict(self.package_index.summary())
        if self.expired_certificates:
            out["expired_certificates"] = list(self.expired_certificates)
            out["expired_certificates_notice"] = (
                "以下公司证照库内已有原件但已过有效期，系统已自动拦截不可挂载："
                + "；".join(
                    f"{c.get('title')}（有效期至 {c.get('valid_through')}，已过期 {c.get('days_expired')} 天）"
                    for c in self.expired_certificates
                )
                + "。若本标需要，请在正文与《待办与风险清单》P0 明确注明「库内原件已于对应日期过期，须更换最新有效扫描件」，切勿误报为「库内未收录」。"
            )
        out["writing_playbook_index"] = {
            "precedence_rule": PRECEDENCE_RULE_ZH,
            "layout_blocks": list(LAYOUT_BLOCK_CAPABILITIES),
            "habits": [
                {
                    "habit_id": h["habit_id"],
                    "title": h["title"],
                    "chapter_scope": h.get("chapter_scope", "通用"),
                    "bid_types": h.get("bid_types", ["通用"]),
                    "trigger_hint": h.get("trigger_hint", ""),
                    "block_types": h.get("block_types", []),
                }
                for h in self.writing_habits
            ],
            "how_to_use": (
                "审清本次招标响应格式后，严格以招标原表和摆放要求为第一导向；"
                "对招标未限定细节的章节，一次批量调用 bid_writing_playbook(habit_ids=[...]) 拉取适用习惯的详细做法与积木示例。"
            ),
        }
        if self.letter_templates:
            from company_bid.platform.letter_templates import LETTER_PRECEDENCE_RULE_ZH

            out["letter_template_index"] = {
                "precedence_rule": LETTER_PRECEDENCE_RULE_ZH,
                "templates": [
                    {
                        "template_id": t["template_id"],
                        "title": t["title"],
                        "category": t.get("category", "通用声明"),
                        "bid_types": t.get("bid_types", ["通用"]),
                        "trigger_hint": t.get("trigger_hint", ""),
                    }
                    for t in self.letter_templates
                ],
                "how_to_use": (
                    "仅限招标文件未提供固定格式或注明“格式自拟”的承诺书/声明章节使用；"
                    "招标已给原式时严禁使用。匹配时一次批量调用 bid_company_letter_templates(template_ids=[...]) 拉取底稿并逐条核补本次招标特有条款。"
                ),
            }
        return out

    def _writing_playbook(self, habit_ids=None):
        from company_bid.platform.writing_habits import LAYOUT_BLOCK_CAPABILITIES, PRECEDENCE_RULE_ZH

        by_id = {h["habit_id"]: h for h in self.writing_habits}
        if not habit_ids or "all" in habit_ids:
            matched = list(self.writing_habits)
            unknown = []
        else:
            matched = [by_id[hid] for hid in dict.fromkeys(habit_ids) if hid in by_id]
            unknown = [hid for hid in dict.fromkeys(habit_ids) if hid not in by_id]
        result = {
            "precedence_rule": PRECEDENCE_RULE_ZH,
            "layout_blocks": list(LAYOUT_BLOCK_CAPABILITIES),
            "habits": matched,
        }
        if unknown:
            result["unknown_habit_ids"] = unknown
        return result

    def _letter_templates(self, template_ids=None):
        from company_bid.platform.letter_templates import LETTER_PRECEDENCE_RULE_ZH

        by_id = {t["template_id"]: t for t in self.letter_templates}
        if not template_ids or "all" in template_ids:
            matched = list(self.letter_templates)
            unknown = []
        else:
            matched = [by_id[tid] for tid in dict.fromkeys(template_ids) if tid in by_id]
            unknown = [tid for tid in dict.fromkeys(template_ids) if tid not in by_id]
        result = {
            "precedence_rule": LETTER_PRECEDENCE_RULE_ZH,
            "templates": matched,
        }
        if unknown:
            result["unknown_template_ids"] = unknown
        return result

    def bind_light_archive_search(self, callback):
        """Bind a revision-isolated archive search callback (frozen_catalog_revision) for light snapshots."""
        self._light_archive_search = callback

    def _supplement_missing_local_vectors(self):
        """Encode any rendered-PDF or sub-item vectors missing from the pre-render PNG-only snapshot."""
        idx = self.package_index
        if not idx.performances and not idx.personnel:
            return
        sub_docs = idx.sub_item_embedding_documents()
        all_emb_docs = idx.embedding_documents()
        missing_main = False
        for cards in (idx.performances, idx.personnel):
            if not cards:
                continue
            existing_pos = set()
            for dim_pos, _ in (idx._vector_lanes.get(id(cards)) or {}).values():
                existing_pos.update(dim_pos)
            if any(
                pos not in existing_pos and all_emb_docs.get(card["group_id"])
                for pos, card in enumerate(cards)
            ):
                missing_main = True
                break
        if not missing_main and not sub_docs:
            return
        backend = get_embedding_backend()
        if backend is None:
            return
        try:
            vectors_map = {}
            # Preserve already-loaded vectors only when dimension matches the active backend.
            target_dim = int(getattr(backend, "dimensions", 0) or 0)
            for cards in (idx.performances, idx.personnel):
                for dim, (positions, mat) in (idx._vector_lanes.get(id(cards)) or {}).items():
                    if target_dim and dim != target_dim:
                        continue
                    for row_i, pos in enumerate(positions):
                        vec = mat[row_i].tolist() if hasattr(mat[row_i], "tolist") else list(mat[row_i])
                        vectors_map[cards[pos]["group_id"]] = vec
            to_encode_gids = [
                gid for gid, text in all_emb_docs.items()
                if gid not in vectors_map and text
            ]
            if to_encode_gids:
                encoded = backend.encode_documents([all_emb_docs[gid] for gid in to_encode_gids])
                for gid, vec in zip(to_encode_gids, encoded, strict=True):
                    vectors_map[gid] = vec
            sub_vectors = None
            if sub_docs:
                flat_meta = []
                flat_texts = []
                for gid, rows in sub_docs.items():
                    for item_key, text, pages in rows:
                        flat_meta.append((gid, item_key, text, pages))
                        flat_texts.append(text)
                if flat_texts:
                    sub_vecs = backend.encode_documents(flat_texts)
                    sub_vectors = {}
                    for (gid, item_key, text, pages), vec in zip(flat_meta, sub_vecs, strict=True):
                        sub_vectors.setdefault(gid, []).append((item_key, text, pages, vec))
            idx.load_vectors(vectors_map, backend.embed_query, sub_vectors=sub_vectors)
        except Exception as exc:
            _LOGGER.warning("Supplementary local archive vector encoding skipped (%s).", type(exc).__name__)

    def _search_performances(self, **kwargs):
        if self._light_archive_search is not None and self.frozen_catalog_revision is not None:
            return self._light_archive_search(
                category="performance_contract",
                revision=self.frozen_catalog_revision,
                include_technical_reference=False,
                **kwargs,
            )
        return self.package_index.search_performances(**kwargs)

    def _search_personnel(self, **kwargs):
        if self._light_archive_search is not None and self.frozen_catalog_revision is not None:
            return self._light_archive_search(
                category="personnel_social_security",
                revision=self.frozen_catalog_revision,
                include_technical_reference=False,
                **kwargs,
            )
        return self.package_index.search_personnel(**kwargs)

    def _company_evidence(self, evidence_id, view="both", crop=None, text_offset=0, limit=None,
                          rotate_cw=0.0, region=None):
        row = _fetch(self.evidence, evidence_id, "公司原件")
        if row["group_id"] in self._departed_groups:
            raise EvidenceError("已离职人员档案不可用作投标证明。")
        header = self._evidence_header(row)
        if view == "ocr" and crop is not None:
            raise EvidenceError("官网 OCR 绑定整张原图。查看裁剪区域可使用 image。")
        if view in {"both", "image"} and not _images_enabled():
            view = "text"
            header["image_delivery"] = "当前模型使用文本工具。相关候选如无文字，可调用本工具 view=ocr 按需读取原图。"
        fallback_to_image = False
        if view in {"text", "both", "ocr"}:
            if view == "ocr":
                cached_rows = self._company_ocr_rows(row)
                if cached_rows:
                    rows = cached_rows
                elif os.environ.get("DSH_BID_OCR_CREDENTIAL_FILE"):
                    rows = self._read_official_company_ocr(row)
                elif _images_enabled():
                    rows = []
                    fallback_to_image = True
                    header["ocr_fallback_notice"] = (
                        "本次会话直接使用多模态原图识读（未单独挂载按需 OCR），已直接返回原图；"
                        "如需旋正或放大请传 view='image' 配合 rotate_cw / region / crop。"
                    )
                else:
                    rows = self._read_official_company_ocr(row)
            else:
                rows = self._company_ocr_rows(row)
            header["ocr_available"] = any(match["text"].strip() for match in rows)
            header["ocr_unverified_transcription"] = [
                self._ocr_text(match, text_offset, limit, redact_pricing=True) for match in rows
            ]
            if row.get("contains_invoice_unit_prices"):
                header["invoice_unit_price_notice"] = "该页为增值税发票原图（印有明细单价），如附入标书请在《待办与风险清单》提示经办确认是否需遮盖单价列。"
            if row.get("contains_itemized_pricing_image"):
                header["pricing_image_notice"] = "该页原图含分项报价表（印有明细单价），如确需附入标书请在《待办与风险清单》提示经办确认是否需遮盖单价列。"
        if view in {"text", "ocr"} and not fallback_to_image:
            return [_text_block(header)]
        header["crop"] = crop
        if _normalize_rotate_cw(rotate_cw):
            header["rotate_cw"] = _normalize_rotate_cw(rotate_cw)
        if region and region != "full":
            header["region"] = region
        image, _ = self.evidence_image(evidence_id)
        with Image.open(io.BytesIO(image)) as original:
            return [_text_block(header), _image_block(ImageOps.exif_transpose(original), crop, rotate_cw=rotate_cw, region=region)]

    def _check_protected_pricing(self, group_id, keywords=None, item_indices=None, min_amount_wan=None,
                                 include_category_subtotal=True, items_offset=0, items_limit=30, reason=""):
        dsn = os.environ.get("COMPANY_BID_M2_DSN", "").strip()
        root = os.environ.get("COMPANY_BID_M2_ROOT", "").strip()
        if not dsn or not root:
            return {"found": False, "error": "当前离线/独立运行环境未连接内网加密报价库，无法执行分项门槛核验。"}
        from company_bid.platform.db import Database
        from company_bid.platform.protected_pricing import query_protected_pricing_check

        # Normalize harness group_id (may be `library-group-<cat>-<key>`, `group_key`, or `entity_id`)
        gkey = group_id
        if group_id in self.groups:
            gkey = group_id
        with Database(dsn)._transaction() as conn:
            return query_protected_pricing_check(
                conn,
                entity_id=gkey,
                group_key=gkey,
                keywords=keywords or None,
                item_indices=item_indices or None,
                min_amount_wan=min_amount_wan,
                include_category_subtotal=bool(include_category_subtotal),
                items_offset=items_offset,
                items_limit=items_limit,
                actor_id="bid-harness",
                channel="bid_harness",
                context_id=self.run_id or "bid-run",
                reason=str(reason or ""),
                store_root=Path(root),
            )

    def _read_protected_pricing_detail(self, group_id, reason):
        dsn = os.environ.get("COMPANY_BID_M2_DSN", "").strip()
        root = os.environ.get("COMPANY_BID_M2_ROOT", "").strip()
        if not dsn or not root:
            return {"found": False, "authorized": False, "error": "当前离线/独立运行环境未连接内网加密报价库。"}
        from company_bid.platform.db import Database
        from company_bid.platform.protected_pricing import read_protected_pricing_detail

        with Database(dsn)._transaction() as conn:
            return read_protected_pricing_detail(
                conn,
                entity_id=group_id,
                group_key=group_id,
                authorized=bool(self.allow_protected_pricing_detail),
                actor_id="bid-harness",
                channel="bid_harness",
                context_id=self.run_id or "bid-run",
                reason=str(reason or ""),
                store_root=Path(root),
            )


def _maybe_bind_light_archive_search(loaded: Knowledge) -> None:
    """Auto-bind revision-isolated PostgreSQL hybrid search when launched by the platform."""
    if loaded.frozen_catalog_revision is None:
        return
    dsn = os.environ.get("COMPANY_BID_M2_DSN")
    root = os.environ.get("COMPANY_BID_M2_ROOT")
    if not dsn or not root:
        return
    flag = os.environ.get("COMPANY_BID_HARNESS_LIGHT_SEARCH", "").strip()
    if flag == "0":
        return
    try:
        from company_bid.platform.archive_retrieval import build_harness_light_archive_search
    except ImportError:
        return
    loaded.bind_light_archive_search(
        build_harness_light_archive_search(dsn, root, fallback_index=loaded.package_index)
    )


@lru_cache(maxsize=2)
def _loaded(manifest_path, manifest_sha256):
    loaded = Knowledge(manifest_path)
    if hashlib.sha256(Path(manifest_path).read_bytes()).hexdigest() != manifest_sha256:
        raise EvidenceError("载入时冻结清单已变化。")
    _maybe_bind_light_archive_search(loaded)
    return loaded


_MANIFEST_STAT_CACHE: dict[str, tuple[int, int, int, str]] = {}


def _manifest_digest(path: str) -> str:
    file_path = Path(path)
    try:
        stat = file_path.stat()
    except OSError:
        return hashlib.sha256(file_path.read_bytes()).hexdigest()
    key = str(file_path)
    sig = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    cached = _MANIFEST_STAT_CACHE.get(key)
    if cached is not None and cached[:3] == sig:
        return cached[3]
    digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
    if len(_MANIFEST_STAT_CACHE) > 8:
        _MANIFEST_STAT_CACHE.clear()
    _MANIFEST_STAT_CACHE[key] = (*sig, digest)
    return digest


def _knowledge(manifest_path=None):
    path = str(manifest_path) if manifest_path is not None else os.environ.get("DSH_BID_MANIFEST")
    if not path:
        raise EvidenceError("本次运行未配置冻结证据清单。")
    return _loaded(path, _manifest_digest(path))


def tender_table(page: int, table: int, source_id=None) -> dict:
    """Read confirmed PDF grid with one-based page/table and zero-based cells."""
    return _knowledge().tender_table(page, table, source_id)


def tender_docx_bytes(source_id: str | None = None) -> bytes:
    return _knowledge().tender_docx_bytes(source_id)


def docx_table_block(source_id: str, block: int) -> dict:
    return _knowledge().docx_table_block(source_id, block)


def docx_section_blocks(source_id: str, start_block: int, end_block: int) -> dict:
    return _knowledge().docx_section_blocks(source_id, start_block, end_block)


def evidence_image(evidence_id: str) -> tuple[bytes, str]:
    return _knowledge().evidence_image(evidence_id)


def evidence_group(group_id: str) -> list[dict]:
    return _knowledge().evidence_group(group_id)


def package_index():
    return _knowledge().package_index


def authorizations() -> list[dict]:
    return list(_knowledge().authorizations)


def docx_source_ids() -> list[str]:
    return list(_knowledge().docx_rows.keys())


def _validate(args, schema):
    properties = schema["properties"]
    if not isinstance(args, dict) or not set(args).issubset(properties) or not set(schema["required"]).issubset(args):
        raise EvidenceError("参数缺失或包含未支持的字段。")
    for key, value in args.items():
        rule = properties[key]
        valid = False
        if rule["type"] == "string":
            valid = isinstance(value, str) and len(value) <= 200 and ("enum" not in rule or value in rule["enum"])
        elif rule["type"] == "integer":
            valid = type(value) is int and rule["minimum"] <= value <= rule.get("maximum", 10_000_000)
        elif rule["type"] == "number":
            valid = (type(value) in {int, float} and math.isfinite(value)
                     and rule.get("minimum", -1e12) <= value <= rule.get("maximum", 1e12))
        elif rule["type"] == "boolean":
            valid = type(value) is bool
        elif rule["type"] == "array":
            item_rule = rule.get("items") or {}
            item_type = item_rule.get("type")
            min_items = rule.get("minItems", 0)
            max_items = rule.get("maxItems", 20)
            if item_type == "string":
                valid = (isinstance(value, list) and min_items <= len(value) <= max_items
                         and all(isinstance(v, str) and 1 <= len(v.strip()) <= 80 for v in value))
            elif item_type == "integer":
                lo = item_rule.get("minimum", -10_000_000)
                hi = item_rule.get("maximum", 10_000_000)
                valid = (isinstance(value, list) and min_items <= len(value) <= max_items
                         and all(type(v) is int and lo <= v <= hi for v in value))
            else:
                valid = (isinstance(value, list) and len(value) == 4
                         and all(type(v) in {int, float} and math.isfinite(v) and 0 <= v <= 1 for v in value))
        if not valid:
            raise EvidenceError(f"参数 {key} 超出允许范围。")


def call(name: str, args: dict) -> list[dict]:
    try:
        spec = next((item for item in tool_specs() if item["name"] == name), None)
        if spec is None:
            raise EvidenceError("未知证据工具。")
        _validate(args, spec["inputSchema"])
        knowledge = _knowledge()
        methods = {"bid_tender_map": knowledge._tender_map,
                   "bid_sources_list": knowledge._sources, "bid_tender_search": knowledge._tender_search,
                   "bid_tender_page": knowledge._page_view, "bid_tender_docx": knowledge._docx_view,
                   "bid_tender_xlsx": knowledge._xlsx_view,
                   "bid_company_search": knowledge._company_search, "bid_company_group": knowledge._company_group,
                   "bid_company_evidence": knowledge._company_evidence,
                   "bid_company_facts": knowledge._company_facts,
                   "bid_company_archive_summary": knowledge._archive_summary,
                   "bid_writing_playbook": knowledge._writing_playbook,
                   "bid_company_letter_templates": knowledge._letter_templates,
                   "bid_company_search_performances": knowledge._search_performances,
                   "bid_company_search_personnel": knowledge._search_personnel,
                   "bid_company_check_protected_pricing": knowledge._check_protected_pricing,
                   "bid_company_read_protected_pricing_detail": knowledge._read_protected_pricing_detail}
        result = methods[name](**args)
        return result if name in {"bid_tender_page", "bid_company_evidence"} else [_text_block(result)]
    except EvidenceError as error:
        return [_text_block({"error": str(error)})]
    except Exception:
        return [_text_block({"error": "冻结证据读取失败。"})]
