"""Four-stage precision archive retrieval engine, controlled SQL aggregation, and page-text drill-down (P2).

Pipeline:
  L1: PostgreSQL hard filter + three-state semantics (confirmed / needs_verification / excluded)
      with SCD Type 2 `revision` support and resigned-personnel default isolation.
  L2: Exact pass-through on contract_code, certificate_no, person_name, exact owner/title.
  L3: Dual-path union recall: lexical Top-25 (pg_trgm + contract_sub_items) ∪ vector MaxSim Top-35
      (entity_main + contract_sub_item, NO bigram RRF poisoning!).
  L4: DashScope qwen3-rerank precision ranking (2.5s timeout, low-confidence negative rejection)
      with automatic graceful fallback to local bge-small-zh-v1.5 + lexical (`degraded_local`).
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
import hashlib
import logging
import os
from pathlib import Path
import re
from threading import Lock, RLock
import time
import unicodedata
from weakref import WeakKeyDictionary

import numpy as np

from ..archive_vector_cache import ContiguousVectorCache, MaxSimHit, VectorEntry, upsert_archive_vectors_pg
from ..dashscope_retrieval import (
    DashScopeError,
    DashScopeRetrievalClient,
    DashScopeUsageRecord,
    record_dashscope_ledger_pg,
    retrieval_provider_mode,
)
from ..embeddings import EmbeddingBackend, get_embedding_backend
from ..personnel_roles import parse_required_role, role_matches_requirement
from .archive_entities import (
    FLAG_ACCEPTANCE,
    FLAG_AWARD_NOTICE,
    FLAG_CONTRACT_STAMP,
    FLAG_INVOICE,
    FLAG_LABOR_CONTRACT,
    FLAG_SOCIAL_SECURITY,
    current_catalog_revision,
)

_LOGGER = logging.getLogger(__name__)

# Proven threshold right in the middle of Exp 1 qwen3-rerank gap (pos_min=0.7124 vs neg_max=0.3218)
DEFAULT_RERANK_LOW_CONFIDENCE_THRESHOLD = 0.45

_CATEGORY_LABELS_ZH = {
    "business_license": "营业执照",
    "qualification_certificate": "资质与体系证书",
    "personnel_social_security": "人员与资质档案",
    "performance_contract": "业绩合同与验收",
    "financial_audit": "财务审计报告",
    "technical_reference": "技术方案与参考素材",
    "other": "其他资料",
}
_EMP_LABELS_ZH = {
    "active": "在职",
    "resigned": "已离职",
    "retired_rehire": "退休返聘",
    "external": "外聘/合作",
    "unknown": "在职状态待核",
}
_DISP_LABELS_ZH = {
    "available": "可拟派",
    "assigned": "在建占用",
    "restricted": "暂不可派",
    "unknown": "可派状态待核",
}
_FLAG_LABELS_ZH = {
    "require_contract_stamp": "含合同签章",
    "require_acceptance": "含验收证明",
    "require_invoice": "含发票",
    "require_award_notice": "含中标通知书",
    "require_social_security": "含社保证明",
    "require_labor_contract": "含劳动合同",
}
_TITLE_ORDER = {"初级": 1, "助理": 1, "中级": 2, "副高": 3, "高级": 3, "正高": 4}
_CP_ORDER = {"CP1": 1, "CPL1": 1, "CP2": 2, "CPL2": 2, "CP3": 3, "CPL3": 3, "CP4": 4, "CPL4": 4}
_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_/\.]{3,63}$")
_OWNER_SPLIT_RE = re.compile(r"[\s,，、;；/|]+|(?<=[\u4e00-\u9fff])或(?=[\u4e00-\u9fff])")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._/-]*")
_GENERIC_DOMAIN_TERMS = frozenset({
    "施工", "工程", "项目", "合同", "服务", "采购", "供货", "材料", "设备", "系统",
    "技术", "建设", "管理", "改造", "治理", "维护", "检测", "评价", "评估", "咨询",
    "设计", "安装", "调试", "公司", "有限", "责任", "集团", "分公", "综合", "专业",
    "方案", "标准", "要求", "业绩", "类似", "同类", "年度", "产品", "购销", "万元",
    "单位", "工作", "内容", "主要", "相关", "配套", "附属", "配件", "现场", "运行",
    "安全", "质量", "检验", "测试", "保护", "防护", "整改", "隐患", "承包", "总承",
    "分包", "投标", "响应", "招标", "供应", "甲方", "乙方", "业主",
})
LOCAL_SEMANTIC_CONFIDENCE_FLOOR = 0.50


def _parse_owner_terms(owner: str | None) -> list[str]:
    raw = _norm(owner).casefold()
    if not raw:
        return []
    return [tok.strip() for tok in _OWNER_SPLIT_RE.split(raw) if len(tok.strip()) >= 2]


def _domain_lexical_hits(query: str, text: str) -> int:
    q_norm = _norm(query).casefold()
    compact = re.sub(r"\s+", "", _norm(text).casefold())
    if not q_norm or not compact:
        return 0
    hits = 0
    for tok in set(_ASCII_TOKEN_RE.findall(q_norm)):
        if len(tok) >= 2 and tok in compact:
            hits += 1
    seen_bi: set[str] = set()
    for seg in _CJK_RE.findall(q_norm):
        if len(seg) < 2:
            continue
        for i in range(len(seg) - 1):
            bi = seg[i:i + 2]
            if bi in seen_bi or bi in _GENERIC_DOMAIN_TERMS:
                continue
            seen_bi.add(bi)
            if bi in compact:
                hits += 1
    return hits


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Clean multi-granularity embedding text builders (no title*2, no contract code noise)
# ---------------------------------------------------------------------------

def build_entity_main_text(entity: dict) -> str:
    """Build clean embedding passage for entity_main (strips contract code & duplicate title)."""
    parts: list[str] = []
    tags = entity.get("discipline_tags") or []
    if tags:
        parts.append("专业：" + "、".join(str(t) for t in tags[:8]))
    title = _norm(entity.get("title"))
    if title:
        parts.append(title)
    client = _norm(entity.get("client_name"))
    if client and client not in title:
        parts.append(f"业主：{client}")
    sf = entity.get("structured_facts") or {}
    if scope := _norm(sf.get("service_scope")):
        parts.append(f"服务范围：{scope[:300]}")
    if cert := _norm(sf.get("certificate_name")):
        parts.append(f"证书：{cert[:160]}")
    if major := _norm(sf.get("major") or sf.get("registered_major")):
        parts.append(f"专业方向：{major[:80]}")
    if lvl := _norm(sf.get("certificate_level") or sf.get("title_level") or sf.get("cp_level")):
        parts.append(f"等级：{lvl}")
    summary = _norm(entity.get("summary_text"))
    if summary and title and summary.startswith(title):
        summary = summary[len(title):].lstrip(" |｜：:")
    # Strip contract code tokens from semantic embedding text (handled by L2 exact pass-through)
    code = _norm(entity.get("contract_code"))
    text = " | ".join(p for p in parts if p)
    if summary and summary[:60] not in text:
        text = f"{text} | {summary[:240]}" if text else summary[:240]
    if code:
        text = text.replace(code, "").strip()
    return text[:1200]


def build_sub_item_text(entity: dict, sub_item: dict) -> str:
    """Build focused short embedding passage for one comprehensive-contract sub-item."""
    from .protected_pricing import sanitize_sub_item_summary

    parts: list[str] = []
    if disc := _norm(sub_item.get("discipline_tag")):
        parts.append(f"专业：{disc}")
    summary = sanitize_sub_item_summary(_norm(sub_item.get("title_or_summary")))
    if summary:
        parts.append(summary)
    params = sub_item.get("key_params") or {}
    if isinstance(params, dict) and params:
        p_txt = " ".join(f"{k}:{v}" for k, v in list(params.items())[:8] if "price" not in str(k).lower() and "单价" not in str(k))
        if p_txt:
            parts.append(p_txt)
    if client := _norm(entity.get("client_name")):
        parts.append(f"业主：{client}")
    return " | ".join(parts)[:600]


def sync_entity_multi_vectors(
    connection,
    entity_ids: Sequence[str] | None = None,
    *,
    embedder: EmbeddingBackend | DashScopeRetrievalClient,
    storage_dtype: str = "f16",
    cache: ContiguousVectorCache | None = None,
) -> dict[str, int]:
    """Encode entity_main + contract_sub_item vectors for specified (or all active) entities."""
    if entity_ids is not None:
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return {"encoded": 0, "unchanged": 0, "deactivated": 0}
        entities = connection.execute(
            """SELECT entity_id, category, title, status, summary_text, contract_code,
                      client_name, discipline_tags, structured_facts
                 FROM archive_entities
                WHERE to_rev IS NULL AND entity_id = ANY(%s)""",
            (ids,),
        ).fetchall()
        sub_rows = connection.execute(
            """SELECT sub_item_id, entity_id, discipline_tag, title_or_summary, key_params, source_pages
                 FROM contract_sub_items
                WHERE to_rev IS NULL AND entity_id = ANY(%s)
                ORDER BY entity_id, position""",
            (ids,),
        ).fetchall()
    else:
        entities = connection.execute(
            """SELECT entity_id, category, title, status, summary_text, contract_code,
                      client_name, discipline_tags, structured_facts
                 FROM archive_entities
                WHERE to_rev IS NULL AND status = 'active'""",
        ).fetchall()
        sub_rows = connection.execute(
            """SELECT sub_item_id, entity_id, discipline_tag, title_or_summary, key_params, source_pages
                 FROM contract_sub_items
                WHERE to_rev IS NULL
                ORDER BY entity_id, position""",
        ).fetchall()

    subs_by_entity: dict[str, list[dict]] = {}
    for s in sub_rows:
        subs_by_entity.setdefault(s["entity_id"], []).append(s)

    target_items: list[tuple[str, str, str, str, str, tuple[int, ...]]] = []
    inactive_eids: list[str] = []
    for ent in entities:
        eid = ent["entity_id"]
        if ent["status"] != "active":
            inactive_eids.append(eid)
            continue
        main_text = build_entity_main_text(ent)
        if main_text:
            target_items.append((eid, "entity_main", "main", main_text, _text_sha(main_text), ()))
        for sub in subs_by_entity.get(eid, ()):
            sub_text = build_sub_item_text(ent, sub)
            if sub_text:
                pages = tuple(int(p) for p in (sub.get("source_pages") or ()))
                target_items.append((eid, "contract_sub_item", sub["sub_item_id"], sub_text, _text_sha(sub_text), pages))

    deactivated = 0
    if inactive_eids:
        deactivated = connection.execute(
            """UPDATE archive_vectors SET is_active = false, updated_at = clock_timestamp()
                WHERE model_id = %s AND entity_id = ANY(%s) AND is_active""",
            (embedder.model_id, inactive_eids),
        ).rowcount
        if cache is not None:
            for eid in inactive_eids:
                cache.soft_delete_entity(eid)

    if not target_items:
        return {"encoded": 0, "unchanged": 0, "deactivated": deactivated}

    touched_eids = sorted({t[0] for t in target_items})
    existing = {
        (r["entity_id"], r["granularity"], r["item_key"]): (r["content_sha256"], r["is_active"])
        for r in connection.execute(
            """SELECT entity_id, granularity, item_key, content_sha256, is_active
                 FROM archive_vectors
                WHERE model_id = %s AND entity_id = ANY(%s)""",
            (embedder.model_id, touched_eids),
        ).fetchall()
    }

    pending = [
        item for item in target_items
        if existing.get((item[0], item[1], item[2])) != (item[4], True)
    ]
    if not pending:
        return {"encoded": 0, "unchanged": len(target_items), "deactivated": deactivated}

    vectors = embedder.encode_documents([item[3] for item in pending])
    entries: list[VectorEntry] = []
    for (eid, gran, ikey, text, sha, pages), vec in zip(pending, vectors, strict=True):
        entries.append(VectorEntry(
            entity_id=eid,
            granularity=gran,
            item_key=ikey,
            vector=np.asarray(vec, dtype=np.float32),
            snippet=text[:400],
            source_pages=pages,
            content_sha256=sha,
        ))
    upsert_archive_vectors_pg(connection, embedder.model_id, embedder.dimensions, entries, storage_dtype=storage_dtype)
    if cache is not None:
        cache.upsert_entries(entries)
    return {"encoded": len(entries), "unchanged": len(target_items) - len(entries), "deactivated": deactivated}


# ---------------------------------------------------------------------------
# Transparent active_filters chips
# ---------------------------------------------------------------------------

def build_active_filter_chips(
    *,
    category: str | None = None,
    sub_type: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    discipline_tag: str | None = None,
    employment_status: str | None = None,
    dispatch_status: str | None = None,
    include_resigned: bool = False,
    min_title: str | None = None,
    min_cp_level: str | None = None,
    require_flags: Sequence[str] = (),
    filter_mode: str = "prefer_confirmed",
) -> list[dict[str, str]]:
    chips: list[dict[str, str]] = []
    if category:
        chips.append({"key": "category", "label": f"分类：{_CATEGORY_LABELS_ZH.get(category, category)}"})
    if sub_type:
        chips.append({"key": "sub_type", "label": f"子类：{sub_type}"})
    if year_from is not None and year_to is not None:
        chips.append({"key": "year_range", "label": f"年份：{year_from}–{year_to}"})
    elif year_from is not None:
        chips.append({"key": "year_from", "label": f"年份 ≥ {year_from}"})
    elif year_to is not None:
        chips.append({"key": "year_to", "label": f"年份 ≤ {year_to}"})
    if amount_min is not None and amount_max is not None:
        chips.append({"key": "amount_range", "label": f"金额：{amount_min:g}–{amount_max:g}万元"})
    elif amount_min is not None:
        chips.append({"key": "amount_min", "label": f"金额 ≥ {amount_min:g}万元"})
    elif amount_max is not None:
        chips.append({"key": "amount_max", "label": f"金额 ≤ {amount_max:g}万元"})
    if discipline_tag:
        chips.append({"key": "discipline_tag", "label": f"专业：{discipline_tag}"})
    if employment_status:
        chips.append({"key": "employment_status", "label": f"在职：{_EMP_LABELS_ZH.get(employment_status, employment_status)}"})
    elif include_resigned:
        chips.append({"key": "include_resigned", "label": "包含已离职人员"})
    if dispatch_status:
        chips.append({"key": "dispatch_status", "label": f"可派：{_DISP_LABELS_ZH.get(dispatch_status, dispatch_status)}"})
    if min_title:
        chips.append({"key": "min_title", "label": f"职称 ≥ {min_title}"})
    if min_cp_level:
        chips.append({"key": "min_cp_level", "label": f"阴保认证 ≥ {min_cp_level}"})
    for flag in require_flags:
        chips.append({"key": flag, "label": _FLAG_LABELS_ZH.get(flag, flag)})
    if filter_mode == "strict":
        chips.append({"key": "filter_mode", "label": "仅显示已核实满足条件"})
    return chips


# ---------------------------------------------------------------------------
# Three-state evaluation helper (preserves confirmed / needs_verification / excluded)
# ---------------------------------------------------------------------------

def _evaluate_three_state(
    ent: dict,
    *,
    owner_terms: Sequence[str] = (),
    year_from: int | None,
    year_to: int | None,
    amount_min: float | None,
    amount_max: float | None,
    min_title: str | None,
    min_cp_level: str | None,
    require_flags: set[str],
    filter_mode: str,
) -> tuple[str, list[str]]:
    """Return ('confirmed' | 'needs_verification' | 'excluded', unverified_conditions)."""
    unverified: list[str] = []
    yr = ent.get("sign_year")
    amt = float(ent["amount_wan"]) if ent.get("amount_wan") is not None else None
    mask = int(ent.get("evidence_flags_mask") or 0)
    sf = ent.get("structured_facts") or {}

    if owner_terms:
        cname = _norm(ent.get("client_name") or sf.get("client_name")).casefold()
        etitle = _norm(ent.get("title")).casefold()
        if any(tok in cname or tok in etitle for tok in owner_terms):
            pass
        elif not cname:
            unverified.append(f"业主单位待核（要求匹配：{'/'.join(owner_terms)}）")
        else:
            return "excluded", []

    if year_from is not None:
        if yr is None:
            unverified.append(f"签署年份待核（要求≥{year_from}）")
        elif yr < year_from:
            return "excluded", []
    if year_to is not None:
        if yr is None:
            unverified.append(f"签署年份待核（要求≤{year_to}）")
        elif yr > year_to:
            return "excluded", []
    if amount_min is not None:
        if amt is None:
            unverified.append(f"合同金额待核（要求≥{amount_min:g}万元）")
        elif amt < amount_min:
            return "excluded", []
    if amount_max is not None:
        if amt is None:
            unverified.append(f"合同金额待核（要求≤{amount_max:g}万元）")
        elif amt > amount_max:
            return "excluded", []

    flag_bits = {
        "require_contract_stamp": (FLAG_CONTRACT_STAMP, "has_contract_stamp", "合同签章页待核"),
        "require_acceptance": (FLAG_ACCEPTANCE, "has_acceptance", "验收证明待核"),
        "require_invoice": (FLAG_INVOICE, "has_invoice", "发票待核"),
        "require_award_notice": (FLAG_AWARD_NOTICE, "has_award_notice", "中标通知书待核"),
        "require_social_security": (FLAG_SOCIAL_SECURITY, "has_social_security", "社保证明待核"),
        "require_labor_contract": (FLAG_LABOR_CONTRACT, "has_labor_contract", "劳动合同待核"),
    }
    for req_key in require_flags:
        if req_key not in flag_bits:
            continue
        bit, sf_key, msg = flag_bits[req_key]
        if mask & bit:
            continue
        if sf.get(sf_key) is False:
            return "excluded", []
        unverified.append(msg)

    if min_title:
        req_rank = _TITLE_ORDER.get(min_title, 0)
        raw_t = _norm(sf.get("title_level") or sf.get("certificate_level"))
        actual_rank = next((r for k, r in _TITLE_ORDER.items() if k in raw_t), 0)
        if actual_rank == 0:
            unverified.append(f"职称等级待核（要求≥{min_title}）")
        elif actual_rank < req_rank:
            return "excluded", []

    if min_cp_level:
        req_rank = _CP_ORDER.get(min_cp_level.upper(), 0)
        raw_cp = _norm(sf.get("cp_level") or sf.get("certificate_level") or ent.get("search_text")).upper()
        matched = [r for k, r in _CP_ORDER.items() if re.search(rf"(?<![A-Z0-9]){k}(?![A-Z0-9])", raw_cp)]
        actual_rank = max(matched) if matched else 0
        if actual_rank == 0:
            unverified.append(f"阴保认证等级待核（要求≥{min_cp_level}）")
        elif actual_rank < req_rank:
            return "excluded", []

    if unverified:
        return ("excluded", []) if filter_mode == "strict" else ("needs_verification", unverified)
    return "confirmed", []


# ---------------------------------------------------------------------------
# Four-Stage Precision Retrieval Engine
# ---------------------------------------------------------------------------

def search_archive_entities(
    connection,
    *,
    query: str = "",
    owner: str | None = None,
    person_name: str | None = None,
    person_role: str | None = None,
    include_unassigned_candidates: bool = True,
    revision: int | None = None,
    category: str | None = None,
    categories: Sequence[str] | None = None,
    sub_type: str | None = None,
    status: str = "active",
    year_from: int | None = None,
    year_to: int | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    discipline_tag: str | None = None,
    employment_status: str | None = None,
    dispatch_status: str | None = None,
    include_resigned: bool = False,
    include_technical_reference: bool = False,
    min_title: str | None = None,
    min_cp_level: str | None = None,
    require_flags: Sequence[str] = (),
    filter_mode: str = "prefer_confirmed",
    limit: int = 20,
    lexical_top_k: int = 25,
    semantic_top_k: int = 35,
    rerank_threshold: float = DEFAULT_RERANK_LOW_CONFIDENCE_THRESHOLD,
    provider_mode: str | None = None,
    dashscope_client: DashScopeRetrievalClient | None = None,
    dashscope_cache: ContiguousVectorCache | None = None,
    local_embedder: EmbeddingBackend | None = None,
    local_cache: ContiguousVectorCache | None = None,
    local_fallback_loader=None,
    use_rerank: bool = True,
) -> dict:
    """Execute the 4-stage precision retrieval pipeline over archive_entities + multi-vectors."""
    t_start = time.perf_counter()
    q = _norm(query)
    owner_terms = _parse_owner_terms(owner)
    target_person = _norm(person_name)
    limit = max(1, min(100, int(limit)))
    req_flag_set = set(require_flags or ())
    mode = (provider_mode or retrieval_provider_mode()).lower()

    active_filters = build_active_filter_chips(
        category=category, sub_type=sub_type, year_from=year_from, year_to=year_to,
        amount_min=amount_min, amount_max=amount_max, discipline_tag=discipline_tag,
        employment_status=employment_status, dispatch_status=dispatch_status,
        include_resigned=include_resigned, min_title=min_title, min_cp_level=min_cp_level,
        require_flags=sorted(req_flag_set), filter_mode=filter_mode,
    )
    if owner_terms:
        active_filters.append({"key": "owner", "label": f"业主：{' / '.join(owner_terms)}"})
    if target_person:
        role_lbl = _norm(person_role) or "任意参与岗位"
        active_filters.append({"key": "person", "label": f"人员：{target_person}（{role_lbl}）"})

    # ---- L1: SQL Hard Filter (fast B-tree / GIN pre-filter preserving unknown values in prefer_confirmed) ----
    where: list[str] = []
    params: list[object] = []
    if revision is None:
        where.append("to_rev IS NULL")
    else:
        where.append("from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)")
        params.extend([int(revision), int(revision)])
    if status:
        where.append("status = %s")
        params.append(status)
    cat_list = [c for c in (categories or ()) if c]
    if category and not cat_list:
        cat_list = [category]
    if len(cat_list) == 1:
        where.append("category = %s")
        params.append(cat_list[0])
    elif len(cat_list) > 1:
        where.append("category = ANY(%s)")
        params.append(cat_list)
    elif not include_technical_reference:
        where.append("category <> 'technical_reference'")
    if sub_type:
        where.append("sub_type = %s")
        params.append(sub_type)
    if discipline_tag:
        where.append("discipline_tags @> ARRAY[%s]::text[]")
        params.append(discipline_tag)
    if employment_status:
        where.append("employment_status = %s")
        params.append(employment_status)
    elif not include_resigned:
        where.append("(category <> 'personnel_social_security' OR COALESCE(employment_status, 'unknown') <> 'resigned')")
    if dispatch_status:
        where.append("dispatch_status = %s")
        params.append(dispatch_status)
    # In strict mode push year/amount bounds directly into SQL; in prefer_confirmed keep NULLs as needs_verification!
    if year_from is not None:
        where.append("sign_year >= %s" if filter_mode == "strict" else "(sign_year IS NULL OR sign_year >= %s)")
        params.append(int(year_from))
    if year_to is not None:
        where.append("sign_year <= %s" if filter_mode == "strict" else "(sign_year IS NULL OR sign_year <= %s)")
        params.append(int(year_to))
    if amount_min is not None:
        where.append("amount_wan >= %s" if filter_mode == "strict" else "(amount_wan IS NULL OR amount_wan >= %s)")
        params.append(Decimal(str(amount_min)))
    if amount_max is not None:
        where.append("amount_wan <= %s" if filter_mode == "strict" else "(amount_wan IS NULL OR amount_wan <= %s)")
        params.append(Decimal(str(amount_max)))
    if owner_terms:
        owner_ors: list[str] = []
        for tok in owner_terms:
            esc_o = tok.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_o = f"%{esc_o}%"
            owner_ors.append("client_name ILIKE %s ESCAPE '\\' OR title ILIKE %s ESCAPE '\\'")
            params.extend([like_o, like_o])
        owner_clause = "(" + " OR ".join(owner_ors) + ")"
        where.append(owner_clause if filter_mode == "strict" else f"(client_name IS NULL OR {owner_clause})")

    where_sql = " AND ".join(where)
    base_cols = """entity_id, group_key, category, sub_type, title, status, verification_status,
                   summary_text, search_text, contract_code, client_name, sign_year, amount_wan,
                   person_name, employment_status, dispatch_status, discipline_tags, structured_facts,
                   evidence_flags_mask, missing_flags, page_count, valid_from, valid_through"""

    # No free-text query -> pure L1 structured filter + deterministic sort
    if not q:
        scope_row = connection.execute(
            f"SELECT count(*) AS n FROM archive_entities WHERE {where_sql}",
            tuple(params),
        ).fetchone()
        scope_total = int(scope_row["n"]) if scope_row else 0
        rows = connection.execute(
            f"""SELECT {base_cols} FROM archive_entities
                 WHERE {where_sql}
                 ORDER BY sign_year DESC NULLS LAST, amount_wan DESC NULLS LAST, entity_id ASC
                 LIMIT %s""",
            (*params, max(limit * 4, 200)),
        ).fetchall()
        return _finalize_results(
            rows, query=q, owner_terms=owner_terms, active_filters=active_filters,
            year_from=year_from, year_to=year_to, amount_min=amount_min, amount_max=amount_max,
            min_title=min_title, min_cp_level=min_cp_level, req_flag_set=req_flag_set,
            filter_mode=filter_mode, limit=limit,
            retrieval_mode="structured_filter", degraded_reason=None,
            low_confidence=False, low_confidence_hint=None,
            exact_ids=set(), maxsim_by_eid={}, rerank_scores={},
            elapsed_ms=(time.perf_counter() - t_start) * 1000,
            catalog_revision=current_catalog_revision(connection) if revision is None else int(revision),
            scope_total=scope_total,
            rerank_threshold=rerank_threshold,
            connection=connection,
            person_name=target_person,
            person_role=_norm(person_role),
            include_unassigned_candidates=include_unassigned_candidates,
        )

    # ---- L2: Exact Pass-Through (contract_code, cert_no, person_name, exact owner/title) ----
    exact_rows = connection.execute(
        f"""SELECT {base_cols} FROM archive_entities
             WHERE {where_sql}
               AND (
                   lower(contract_code) = lower(%s)
                   OR person_name = %s
                   OR lower(client_name) = lower(%s)
                   OR lower(title) = lower(%s)
                   OR entity_id IN (
                       SELECT entity_id FROM personnel_certificates
                        WHERE lower(cert_no) = lower(%s) AND is_active
                   )
               )
             LIMIT 25""",
        (*params, q, q, q, q, q),
    ).fetchall()
    exact_ids = {r["entity_id"] for r in exact_rows}
    candidates_by_eid: dict[str, dict] = {r["entity_id"]: dict(r) for r in exact_rows}

    # ---- L3a: Lexical Recall Top-K (pg_trgm ILIKE + contract_sub_items ILIKE) ----
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{esc}%"
    lexical_rows = connection.execute(
        f"""SELECT {base_cols} FROM archive_entities
             WHERE {where_sql}
               AND (search_text ILIKE %s ESCAPE '\\' OR title ILIKE %s ESCAPE '\\')
             ORDER BY (lower(COALESCE(contract_code, '')) = lower(%s)) DESC,
                      (title ILIKE %s ESCAPE '\\') DESC,
                      sign_year DESC NULLS LAST, amount_wan DESC NULLS LAST
             LIMIT %s""",
        (*params, like, like, q, like, lexical_top_k),
    ).fetchall()
    lexical_order: list[str] = []
    for r in lexical_rows:
        eid = r["entity_id"]
        lexical_order.append(eid)
        candidates_by_eid.setdefault(eid, dict(r))

    # Also lexical-match comprehensive contract sub-items directly!
    sub_lex_hits: dict[str, dict] = {}
    sub_rows = connection.execute(
        """SELECT s.sub_item_id, s.entity_id, s.title_or_summary, s.source_pages, s.discipline_tag
             FROM contract_sub_items s
            WHERE s.to_rev IS NULL AND s.title_or_summary ILIKE %s ESCAPE '\\'
            LIMIT %s""",
        (like, lexical_top_k),
    ).fetchall()
    if sub_rows:
        sub_eids = sorted({r["entity_id"] for r in sub_rows if r["entity_id"] not in candidates_by_eid})
        for sr in sub_rows:
            sub_lex_hits.setdefault(sr["entity_id"], {
                "sub_item_id": sr["sub_item_id"],
                "snippet": sr["title_or_summary"],
                "source_pages": list(sr.get("source_pages") or ()),
                "discipline_tag": sr.get("discipline_tag"),
            })
        if sub_eids:
            fetched_sub_ents = connection.execute(
                f"SELECT {base_cols} FROM archive_entities WHERE {where_sql} AND entity_id = ANY(%s)",
                (*params, sub_eids),
            ).fetchall()
            for r in fetched_sub_ents:
                eid = r["entity_id"]
                candidates_by_eid.setdefault(eid, dict(r))
                if eid not in lexical_order:
                    lexical_order.append(eid)

    # When filtering performances by person_name, also ensure all L1-eligible contracts linked to
    # that person enter the candidate pool so they aren't missed by top-K truncation.
    if target_person and (category in (None, "performance_contract")):
        bound_rows = connection.execute(
            f"""SELECT {base_cols} FROM archive_entities
                 WHERE {where_sql}
                   AND entity_id IN (
                       SELECT contract_entity_id FROM contract_personnel_roles
                        WHERE person_name = %s AND binding_status <> 'external_ignored'
                   )
                 LIMIT 60""",
            (*params, target_person),
        ).fetchall()
        for r in bound_rows:
            eid = r["entity_id"]
            candidates_by_eid.setdefault(eid, dict(r))
            if eid not in lexical_order:
                lexical_order.append(eid)

    # Also pg_trgm similarity recall when exact ILIKE returned fewer than lexical_top_k
    if len(lexical_order) < lexical_top_k and len(q) >= 3 and not _CODE_PATTERN.match(q):
        try:
            with connection.transaction():
                sim_rows = connection.execute(
                    f"""SELECT {base_cols}, similarity(search_text, %s) AS sim_score
                          FROM archive_entities
                         WHERE {where_sql} AND search_text %% %s
                         ORDER BY sim_score DESC
                         LIMIT %s""",
                    (q, *params, q, lexical_top_k),
                ).fetchall()
            for r in sim_rows:
                eid = r["entity_id"]
                candidates_by_eid.setdefault(eid, dict(r))
                if eid not in lexical_order:
                    lexical_order.append(eid)
        except Exception:
            pass

    # ---- L3b: Semantic Multi-Vector MaxSim Top-35 (DashScope v4 with automatic local bge-small fallback) ----
    retrieval_mode = "lexical_only"
    degraded_reason: str | None = None
    maxsim_hits: list[MaxSimHit] = []
    used_dashscope = False

    # Pre-compute allowed entity set only if strict L1 filters narrow scope; otherwise search full matrix & filter after!
    has_l1_filter = bool(cat_list) or bool(owner_terms) or any(x is not None for x in (sub_type, year_from, year_to, amount_min, amount_max, discipline_tag, employment_status, dispatch_status)) or revision is not None
    allowed_ids: set[str] | None = None
    if has_l1_filter:
        allowed_rows = connection.execute(
            f"SELECT entity_id FROM archive_entities WHERE {where_sql}",
            tuple(params),
        ).fetchall()
        allowed_ids = {r["entity_id"] for r in allowed_rows}
        scope_total = len(allowed_ids)
    else:
        scope_row = connection.execute(
            f"SELECT count(*) AS n FROM archive_entities WHERE {where_sql}",
            tuple(params),
        ).fetchone()
        scope_total = int(scope_row["n"]) if scope_row else 0

    if mode in {"dashscope", "hybrid"} and dashscope_client is not None and dashscope_client.configured and dashscope_cache is not None and dashscope_cache.active_count > 0:
        try:
            qvec = dashscope_client.embed_query(q)
            if dashscope_client.usage_records:
                record_dashscope_ledger_pg(connection, dashscope_client.usage_records[-1])
            maxsim_hits = dashscope_cache.search_maxsim(qvec, allowed_entity_ids=allowed_ids, top_k=semantic_top_k)
            used_dashscope = True
            retrieval_mode = "dashscope_vector"
        except DashScopeError as exc:
            degraded_reason = exc.code
            if dashscope_client.usage_records:
                record_dashscope_ledger_pg(connection, dashscope_client.usage_records[-1])
            _LOGGER.warning("DashScope query embedding failed (%s); falling back to local vector/lexical.", exc.code)

    if not used_dashscope:
        loc_emb = local_embedder
        loc_cache = local_cache
        if loc_emb is None and local_fallback_loader is not None:
            loc_emb, loc_cache = local_fallback_loader()
        elif loc_emb is None and loc_cache is not None:
            loc_emb = get_embedding_backend()
        if loc_emb is not None and loc_cache is not None and loc_cache.active_count > 0:
            try:
                qvec = loc_emb.embed_query(q)
                maxsim_hits = loc_cache.search_maxsim(qvec, allowed_entity_ids=allowed_ids, top_k=semantic_top_k)
                retrieval_mode = "degraded_local" if degraded_reason else "local_hybrid"
            except Exception as exc:
                degraded_reason = degraded_reason or type(exc).__name__
                retrieval_mode = "degraded_local"
        elif degraded_reason:
            retrieval_mode = "degraded_local"

    maxsim_by_eid: dict[str, MaxSimHit] = {h.entity_id: h for h in maxsim_hits}
    missing_sem_eids = [h.entity_id for h in maxsim_hits if h.entity_id not in candidates_by_eid]
    if missing_sem_eids:
        sem_rows = connection.execute(
            f"SELECT {base_cols} FROM archive_entities WHERE {where_sql} AND entity_id = ANY(%s)",
            (*params, missing_sem_eids),
        ).fetchall()
        for r in sem_rows:
            candidates_by_eid[r["entity_id"]] = dict(r)

    # Build deduplicated candidate union (L2 exact + L3a lexical Top-25 + L3b semantic MaxSim Top-35, cap <=32 for fast rerank)
    union_order: list[str] = []
    for eid in [*exact_ids, *lexical_order[:lexical_top_k], *(h.entity_id for h in maxsim_hits[:semantic_top_k])]:
        if eid in candidates_by_eid and eid not in union_order:
            union_order.append(eid)
            if len(union_order) >= 32:
                break

    # ---- L4: qwen3-rerank Cross-Encoder Precision Ranking + Low-Confidence Rejection ----
    rerank_scores: dict[str, float] = {}
    low_confidence = False
    low_confidence_hint: str | None = None

    if (
        use_rerank
        and union_order
        and mode in {"dashscope", "hybrid"}
        and dashscope_client is not None
        and dashscope_client.configured
        and degraded_reason is None
    ):
        passages: list[str] = []
        for eid in union_order:
            ent = candidates_by_eid[eid]
            hit = maxsim_by_eid.get(eid)
            sub_hit = sub_lex_hits.get(eid)
            if hit is not None and hit.granularity == "contract_sub_item" and hit.snippet:
                passages.append(f"{ent['title'][:100]}｜命中分项：{hit.snippet[:160]}")
            elif sub_hit is not None:
                passages.append(f"{ent['title'][:100]}｜命中分项：{sub_hit['snippet'][:160]}")
            else:
                passages.append(f"{ent['title'][:100]}｜{(ent.get('summary_text') or '')[:160]}")
        try:
            rr_hits = dashscope_client.rerank(q, passages, top_n=len(union_order))
            if dashscope_client.usage_records:
                record_dashscope_ledger_pg(connection, dashscope_client.usage_records[-1])
            for rh in rr_hits:
                rerank_scores[union_order[rh.index]] = rh.relevance_score
            retrieval_mode = "online_rerank"
            top_rr = max(rerank_scores.values()) if rerank_scores else 0.0
            if not exact_ids and top_rr < rerank_threshold:
                low_confidence = True
                low_confidence_hint = "库内暂无高相关匹配业绩/档案，请核对关键词或人工复核原件。"
        except DashScopeError as exc:
            degraded_reason = exc.code
            if dashscope_client.usage_records:
                record_dashscope_ledger_pg(connection, dashscope_client.usage_records[-1])
            retrieval_mode = "degraded_local"
            _LOGGER.warning("DashScope qwen3-rerank failed (%s); keeping local/lexical order.", exc.code)

    # Order candidates cleanly: exact pass-through first, then rerank score (online) or semantic+lexical score (local)
    lex_rank = {eid: idx for idx, eid in enumerate(lexical_order)}
    q_cf = q.casefold()

    def _sort_key(eid: str):
        is_exact = 1 if eid in exact_ids else 0
        if eid in rerank_scores:
            return (-is_exact, -rerank_scores[eid], eid)
        ent = candidates_by_eid[eid]
        owner_match = 1 if (q_cf and len(q_cf) >= 2 and q_cf in _norm(ent.get("client_name")).casefold()) else 0
        sem = maxsim_by_eid[eid].score if eid in maxsim_by_eid else 0.0
        lex_boost = 0.25 / (1.0 + lex_rank[eid]) if eid in lex_rank else 0.0
        return (-is_exact, -owner_match, -(sem + lex_boost), eid)

    ordered_rows = [candidates_by_eid[eid] for eid in sorted(union_order, key=_sort_key)]
    if not rerank_scores and not exact_ids and ordered_rows and q:
        top_dom = max(
            (
                _domain_lexical_hits(
                    q,
                    f"{r.get('title') or ''} {r.get('client_name') or ''} {r.get('summary_text') or ''} "
                    f"{(maxsim_by_eid[r['entity_id']].snippet if r['entity_id'] in maxsim_by_eid else '')}",
                )
                for r in ordered_rows[:8]
            ),
            default=0,
        )
        top_sem = max((maxsim_by_eid[eid].score for eid in union_order if eid in maxsim_by_eid), default=0.0)
        if top_dom == 0 and top_sem < LOCAL_SEMANTIC_CONFIDENCE_FLOOR:
            low_confidence = True
            low_confidence_hint = "库内未检索到与本查询专业高度匹配的业绩/档案（仅存在弱语义参考候选，请核对关键词或确认为本公司缺项，禁止强行凑数）。"

    # Attach sub_lex_hits where maxsim didn't already carry a sub-item hit
    for eid, sh in sub_lex_hits.items():
        if eid not in maxsim_by_eid or maxsim_by_eid[eid].granularity != "contract_sub_item":
            maxsim_by_eid[eid] = MaxSimHit(
                entity_id=eid,
                score=maxsim_by_eid[eid].score if eid in maxsim_by_eid else 0.5,
                granularity="contract_sub_item",
                item_key=sh["sub_item_id"],
                snippet=sh["snippet"],
                source_pages=tuple(sh["source_pages"]),
            )

    return _finalize_results(
        ordered_rows, query=q, owner_terms=owner_terms, active_filters=active_filters,
        year_from=year_from, year_to=year_to, amount_min=amount_min, amount_max=amount_max,
        min_title=min_title, min_cp_level=min_cp_level, req_flag_set=req_flag_set,
        filter_mode=filter_mode, limit=limit,
        retrieval_mode=retrieval_mode, degraded_reason=degraded_reason,
        low_confidence=low_confidence, low_confidence_hint=low_confidence_hint,
        exact_ids=exact_ids, maxsim_by_eid=maxsim_by_eid, rerank_scores=rerank_scores,
        elapsed_ms=(time.perf_counter() - t_start) * 1000,
        catalog_revision=current_catalog_revision(connection) if revision is None else int(revision),
        scope_total=scope_total,
        rerank_threshold=rerank_threshold,
        connection=connection,
        person_name=target_person,
        person_role=_norm(person_role),
        include_unassigned_candidates=include_unassigned_candidates,
    )


def _evaluate_personal_role_tier(
    roles: Sequence[dict],
    *,
    target_person: str,
    person_role: str,
    include_unassigned_candidates: bool,
    filter_mode: str,
) -> tuple[str | None, list[str], dict | None, str | None]:
    """Return `(personal_tier | 'excluded', extra_unverified, matched_role, todo_hint)`."""
    active_roles = [r for r in roles if r.get("binding_status") != "external_ignored"]
    matched = [
        r for r in active_roles
        if _norm(r.get("person_name")).casefold() == target_person.casefold()
        and role_matches_requirement(r.get("role_category"), r.get("role_name"), person_role)
    ]
    if matched:
        attested = [r for r in matched if r.get("evidence_source") == "document_attested"]
        chosen = attested[0] if attested else matched[0]
        if attested:
            bstatus = chosen.get("binding_status")
            if bstatus in {"ambiguous", "unlinked"}:
                if filter_mode == "strict":
                    return "excluded", [], None, None
                return (
                    "attested_personal",
                    ["人员绑定待消歧（重名或尚未关联员工档案）"],
                    chosen,
                    "原件载明该姓名，但档案库内存在重名或尚未关联具体员工档案，请在档案中心确认具体绑定人员。",
                )
            return "attested_personal", [], chosen, None
        if filter_mode == "strict":
            return "excluded", [], None, None
        return (
            "claimed_needs_proof",
            ["个人业绩原件证明待补（内部人工认领）"],
            chosen,
            (
                f"系统内已人工认领为「{target_person}（{chosen['role_name']}）」业绩，"
                "但合同原件未载明该人员姓名；若招标要求原件体现姓名，须补充业主盖章业绩证明或任命文件。"
            ),
        )

    req_cat, _ = parse_required_role(person_role)
    if req_cat in {"project_manager", "technical_lead"}:
        has_other_in_role = any(
            role_matches_requirement(r.get("role_category"), r.get("role_name"), person_role)
            for r in active_roles
        )
    else:
        has_other_in_role = bool(active_roles)

    if not has_other_in_role and include_unassigned_candidates and filter_mode != "strict":
        return (
            "unassigned_potential",
            ["原件未登记相关人员（待认领确认）"],
            None,
            (
                f"该合同原件未登记相关实施人员，暂不可直接作为「{target_person}」已证实个人业绩；"
                "如确由其承担且可补开业主盖章证明，请先在档案库认领绑定后再引用。"
            ),
        )
    return "excluded", [], None, None


def _finalize_results(
    rows: list[dict],
    *,
    query: str,
    owner_terms: Sequence[str] = (),
    active_filters: list[dict[str, str]],
    year_from: int | None,
    year_to: int | None,
    amount_min: float | None,
    amount_max: float | None,
    min_title: str | None,
    min_cp_level: str | None,
    req_flag_set: set[str],
    filter_mode: str,
    limit: int,
    retrieval_mode: str,
    degraded_reason: str | None,
    low_confidence: bool,
    low_confidence_hint: str | None,
    exact_ids: set[str],
    maxsim_by_eid: dict[str, MaxSimHit],
    rerank_scores: dict[str, float],
    elapsed_ms: float,
    catalog_revision: int,
    scope_total: int | None = None,
    rerank_threshold: float = DEFAULT_RERANK_LOW_CONFIDENCE_THRESHOLD,
    connection=None,
    person_name: str = "",
    person_role: str = "",
    include_unassigned_candidates: bool = True,
    roles_by_contract: dict[str, list[dict]] | None = None,
) -> dict:
    target_person = _norm(person_name)
    contract_roles_map: dict[str, list[dict]] = dict(roles_by_contract or {})
    if target_person and not contract_roles_map and connection is not None:
        perf_eids = [r["entity_id"] for r in rows if r.get("category") == "performance_contract"]
        if perf_eids:
            cpr_rows = connection.execute(
                """SELECT role_id, contract_entity_id, person_entity_id, person_name,
                          role_category, role_name, binding_status, evidence_source, source_pages
                     FROM contract_personnel_roles
                    WHERE contract_entity_id = ANY(%s)
                      AND binding_status <> 'external_ignored'""",
                (perf_eids,),
            ).fetchall()
            for cr in cpr_rows:
                contract_roles_map.setdefault(cr["contract_entity_id"], []).append({
                    "role_id": cr["role_id"],
                    "person_entity_id": cr["person_entity_id"],
                    "person_name": cr["person_name"],
                    "role_category": cr.get("role_category") or "project_manager",
                    "role_name": cr["role_name"],
                    "binding_status": cr.get("binding_status") or ("confirmed" if cr["person_entity_id"] else "unlinked"),
                    "evidence_source": cr.get("evidence_source") or "document_attested",
                    "source_pages": [int(p) for p in (cr.get("source_pages") or ())],
                })

    # Live-hydrate personnel related contracts from contract_personnel_roles
    pers_pm_map: dict[str, set[str]] = {}
    pers_rel_map: dict[str, list[dict]] = {}
    if connection is not None:
        pers_rows = [r for r in rows if r.get("category") == "personnel_social_security"]
        if pers_rows:
            p_eids = [r["entity_id"] for r in pers_rows]
            p_names = [r["person_name"] for r in pers_rows if r.get("person_name")]
            name_to_eids: dict[str, list[str]] = {}
            for pr in pers_rows:
                if pr.get("person_name"):
                    name_to_eids.setdefault(pr["person_name"], []).append(pr["entity_id"])
            rel_rows = connection.execute(
                """SELECT r.contract_entity_id, r.person_entity_id, r.person_name,
                          r.role_category, r.role_name, r.binding_status, r.evidence_source,
                          e.title AS contract_title, e.sign_year, e.amount_wan
                     FROM contract_personnel_roles r
                     JOIN archive_entities e
                       ON e.entity_id = r.contract_entity_id
                      AND e.to_rev IS NULL
                      AND e.category = 'performance_contract'
                    WHERE r.binding_status <> 'external_ignored'
                      AND (r.person_entity_id = ANY(%s) OR (r.person_entity_id IS NULL AND r.person_name = ANY(%s)))""",
                (p_eids, p_names),
            ).fetchall()
            for rr in rel_rows:
                targets = [rr["person_entity_id"]] if rr["person_entity_id"] else name_to_eids.get(rr["person_name"], [])
                rcat = rr.get("role_category") or "project_manager"
                for teid in targets:
                    if rcat == "project_manager":
                        pers_pm_map.setdefault(teid, set()).add(rr["contract_entity_id"])
                    pers_rel_map.setdefault(teid, []).append({
                        "group_id": rr["contract_entity_id"],
                        "title": rr["contract_title"],
                        "role_category": rcat,
                        "role_name": rr["role_name"],
                        "evidence_source": rr.get("evidence_source") or "document_attested",
                        "binding_status": rr.get("binding_status") or "confirmed",
                        "sign_year": rr["sign_year"],
                        "amount_wan": float(rr["amount_wan"]) if rr.get("amount_wan") is not None else None,
                    })

    confirmed: list[dict] = []
    needs_ver: list[dict] = []
    excluded = 0
    personal_counts = {"attested_personal": 0, "claimed_needs_proof": 0, "unassigned_potential": 0}

    for ent in rows:
        tier, unverified = _evaluate_three_state(
            ent,
            owner_terms=owner_terms,
            year_from=year_from, year_to=year_to, amount_min=amount_min, amount_max=amount_max,
            min_title=min_title, min_cp_level=min_cp_level, require_flags=req_flag_set,
            filter_mode=filter_mode,
        )
        if tier == "excluded":
            excluded += 1
            continue
        eid = ent["entity_id"]
        personal_tier = None
        matched_role = None
        todo_hint = None
        if target_person and ent.get("category") == "performance_contract":
            p_roles = list(contract_roles_map.get(eid) or ())
            if not p_roles:
                sf_pm = _norm((ent.get("structured_facts") or {}).get("project_manager_name"))
                if sf_pm:
                    p_roles = [{
                        "person_name": sf_pm,
                        "role_category": "project_manager",
                        "role_name": "项目经理",
                        "binding_status": "unlinked",
                        "evidence_source": "document_attested",
                        "source_pages": [],
                    }]
            personal_tier, p_unv, matched_role, todo_hint = _evaluate_personal_role_tier(
                p_roles,
                target_person=target_person,
                person_role=person_role,
                include_unassigned_candidates=include_unassigned_candidates,
                filter_mode=filter_mode,
            )
            if personal_tier == "excluded":
                excluded += 1
                continue
            if p_unv:
                unverified = [*unverified, *p_unv]
                tier = "needs_verification"

        hit = maxsim_by_eid.get(eid)
        matched_sub = None
        if hit is not None and hit.granularity == "contract_sub_item" and hit.snippet:
            matched_sub = {
                "sub_item_id": hit.item_key,
                "snippet": hit.snippet,
                "source_pages": list(hit.source_pages),
                "score": round(hit.score, 4),
            }
        rr = rerank_scores.get(eid)
        item = {
            "entity_id": eid,
            "group_key": ent["group_key"],
            "category": ent["category"],
            "sub_type": ent["sub_type"],
            "title": ent["title"],
            "summary_text": ent["summary_text"],
            "contract_code": ent["contract_code"],
            "client_name": ent["client_name"],
            "sign_year": ent["sign_year"],
            "amount_wan": float(ent["amount_wan"]) if ent.get("amount_wan") is not None else None,
            "person_name": ent["person_name"],
            "employment_status": ent["employment_status"],
            "dispatch_status": ent["dispatch_status"],
            "discipline_tags": list(ent.get("discipline_tags") or ()),
            "missing_flags": list(ent.get("missing_flags") or ()),
            "page_count": int(ent.get("page_count") or 0),
            "match_tier": tier,
            "unverified_conditions": unverified,
            "match_reason": "exact_passthrough" if eid in exact_ids else (
                "rerank" if rr is not None else ("vector_maxsim" if hit is not None else "lexical")
            ),
            "relevance_score": round(rr, 4) if rr is not None else (round(hit.score, 4) if hit is not None else 0.0),
            "matched_sub_item": matched_sub,
            "confidence_tier": "low" if (low_confidence and eid not in exact_ids) else "normal",
        }
        if personal_tier is not None:
            item["personal_match_tier"] = personal_tier
            if matched_role is not None:
                item["matched_personnel_role"] = matched_role
            if todo_hint:
                item["personnel_todo_hint"] = todo_hint
        if ent.get("category") == "personnel_social_security":
            if eid in pers_pm_map:
                item["pm_performance_groups"] = sorted(pers_pm_map[eid])
            if eid in pers_rel_map:
                item["related_performances"] = pers_rel_map[eid]
        if tier == "confirmed":
            confirmed.append(item)
        else:
            needs_ver.append(item)

    merged = confirmed + needs_ver
    if target_person:
        tier_rank = {"attested_personal": 0, "claimed_needs_proof": 1, "unassigned_potential": 2}
        merged.sort(key=lambda it: (tier_rank.get(it.get("personal_match_tier", ""), 3), it["match_tier"] != "confirmed"))
        capped: list[dict] = []
        unassigned_kept = 0
        for it in merged:
            pt = it.get("personal_match_tier")
            if pt == "unassigned_potential":
                if unassigned_kept >= 3:
                    continue
                unassigned_kept += 1
            if pt in personal_counts:
                personal_counts[pt] += 1
            capped.append(it)
        merged = capped
        confirmed = [it for it in merged if it["match_tier"] == "confirmed"]
        needs_ver = [it for it in merged if it["match_tier"] != "confirmed"]
    candidate_pool_size = len(merged)

    # Trim low-relevance vector-recall filler after online cross-encoder rerank so
    # callers & UI don't mistake the internal 32-item rerank pool for total matches.
    if retrieval_mode == "online_rerank":
        if low_confidence:
            relevant_total = 0
            merged = merged[:5]
        else:
            high_rel = [
                it for it in merged
                if it["match_reason"] == "exact_passthrough" or it["relevance_score"] >= rerank_threshold
            ]
            relevant_total = len(high_rel)
            # Keep all high-confidence items plus modest near-miss context (>=0.25, or up to 8 total)
            min_keep = max(relevant_total, min(len(merged), 8))
            kept: list[dict] = []
            for idx, it in enumerate(merged):
                if (
                    it["match_reason"] == "exact_passthrough"
                    or it["relevance_score"] >= 0.25
                    or idx < min_keep
                ):
                    kept.append(it)
            merged = kept
        confirmed_total = sum(1 for it in merged if it["match_tier"] == "confirmed")
        needs_ver_total = len(merged) - confirmed_total
    else:
        if low_confidence:
            relevant_total = 0
            merged = [] if filter_mode == "strict" else merged[:5]
            confirmed_total = sum(1 for it in merged if it["match_tier"] == "confirmed")
            needs_ver_total = len(merged) - confirmed_total
        else:
            relevant_total = len(merged)
            confirmed_total = len(confirmed)
            needs_ver_total = len(needs_ver)

    return {
        "query": query,
        "retrieval_mode": retrieval_mode,
        "degraded_reason": degraded_reason,
        "low_confidence": low_confidence,
        "low_confidence_hint": low_confidence_hint,
        "active_filters": active_filters,
        "confirmed_total": confirmed_total,
        "needs_verification_total": needs_ver_total,
        "excluded_count": excluded,
        "total_matched": len(merged),
        "relevant_total": relevant_total,
        "scope_total": scope_total,
        "candidate_pool_size": candidate_pool_size,
        "elapsed_ms": round(elapsed_ms, 2),
        "catalog_revision": catalog_revision,
        **({"personal_search_summary": {
            "person_name": target_person,
            "person_role": person_role or "any",
            **personal_counts,
        }} if target_person else {}),
        "items": merged[:limit],
    }


# ---------------------------------------------------------------------------
# Controlled SQL Aggregation (0-error statistics at 10k+ scale)
# ---------------------------------------------------------------------------

ALLOWED_GROUP_BY = frozenset({
    "year", "owner", "category", "sub_type", "discipline_tag",
    "missing_flag", "dispatch_status", "employment_status",
})


def aggregate_archive_entities(
    connection,
    *,
    group_by: str,
    category: str | None = None,
    status: str = "active",
    year_from: int | None = None,
    year_to: int | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    include_resigned: bool = False,
    include_technical_reference: bool = False,
    revision: int | None = None,
    limit: int = 50,
) -> dict:
    """Zero-error controlled read-only SQL GROUP BY over archive_entities."""
    if group_by not in ALLOWED_GROUP_BY:
        raise ValueError(f"Unsupported group_by: {group_by}")
    limit = max(1, min(200, int(limit)))

    where: list[str] = []
    params: list[object] = []
    if revision is None:
        where.append("to_rev IS NULL")
    else:
        where.append("from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)")
        params.extend([int(revision), int(revision)])
    if status:
        where.append("status = %s")
        params.append(status)
    if category:
        where.append("category = %s")
        params.append(category)
    elif not include_technical_reference:
        where.append("category <> 'technical_reference'")
    if year_from is not None:
        where.append("sign_year >= %s")
        params.append(int(year_from))
    if year_to is not None:
        where.append("sign_year <= %s")
        params.append(int(year_to))
    if amount_min is not None:
        where.append("amount_wan >= %s")
        params.append(Decimal(str(amount_min)))
    if amount_max is not None:
        where.append("amount_wan <= %s")
        params.append(Decimal(str(amount_max)))
    if not include_resigned:
        where.append("(category <> 'personnel_social_security' OR COALESCE(employment_status, 'unknown') <> 'resigned')")

    where_sql = " AND ".join(where)
    totals = connection.execute(
        f"""SELECT count(*) AS total_entities,
                   COALESCE(sum(amount_wan), 0) AS total_amount_wan,
                   count(*) FILTER (WHERE 'contract_stamp' = ANY(missing_flags)) AS missing_stamp_count,
                   count(*) FILTER (WHERE 'acceptance' = ANY(missing_flags)) AS missing_acceptance_count,
                   count(*) FILTER (WHERE 'invoice' = ANY(missing_flags)) AS missing_invoice_count
              FROM archive_entities WHERE {where_sql}""",
        tuple(params),
    ).fetchone()

    if group_by in {"discipline_tag", "missing_flag"}:
        arr_col = "discipline_tags" if group_by == "discipline_tag" else "missing_flags"
        rows = connection.execute(
            f"""SELECT tag AS bucket,
                       count(*) AS entity_count,
                       COALESCE(sum(amount_wan), 0) AS total_amount_wan,
                       count(*) FILTER (WHERE array_length(missing_flags, 1) > 0) AS with_missing_count
                  FROM archive_entities, LATERAL unnest({arr_col}) AS tag
                 WHERE {where_sql}
                 GROUP BY tag
                 ORDER BY entity_count DESC, bucket ASC
                 LIMIT %s""",
            (*params, limit),
        ).fetchall()
    else:
        col_map = {
            "year": "COALESCE(sign_year::text, '未知年份')",
            "owner": "COALESCE(NULLIF(client_name, ''), '未知业主')",
            "category": "category",
            "sub_type": "COALESCE(NULLIF(sub_type, ''), '未细分')",
            "dispatch_status": "COALESCE(NULLIF(dispatch_status, ''), 'unknown')",
            "employment_status": "COALESCE(NULLIF(employment_status, ''), 'unknown')",
        }
        expr = col_map[group_by]
        order_sql = "bucket DESC" if group_by == "year" else "entity_count DESC, total_amount_wan DESC, bucket ASC"
        rows = connection.execute(
            f"""SELECT {expr} AS bucket,
                       count(*) AS entity_count,
                       COALESCE(sum(amount_wan), 0) AS total_amount_wan,
                       count(*) FILTER (WHERE array_length(missing_flags, 1) > 0) AS with_missing_count
                  FROM archive_entities
                 WHERE {where_sql}
                 GROUP BY {expr}
                 ORDER BY {order_sql}
                 LIMIT %s""",
            (*params, limit),
        ).fetchall()

    buckets = [
        {
            "bucket": str(r["bucket"]),
            "entity_count": int(r["entity_count"]),
            "total_amount_wan": round(float(r["total_amount_wan"] or 0), 4),
            "with_missing_count": int(r["with_missing_count"]),
        }
        for r in rows
    ]
    return {
        "group_by": group_by,
        "total_entities": int(totals["total_entities"]),
        "grand_total_amount_wan": round(float(totals["total_amount_wan"] or 0), 4),
        "missing_stamp_count": int(totals["missing_stamp_count"]),
        "missing_acceptance_count": int(totals["missing_acceptance_count"]),
        "missing_invoice_count": int(totals["missing_invoice_count"]),
        "buckets": buckets,
        "active_filters": build_active_filter_chips(
            category=category, year_from=year_from, year_to=year_to,
            amount_min=amount_min, amount_max=amount_max, include_resigned=include_resigned,
        ),
        "catalog_revision": current_catalog_revision(connection) if revision is None else int(revision),
    }


# ---------------------------------------------------------------------------
# Read-only Page Text Drill-Down (native text + certified OCR)
# ---------------------------------------------------------------------------

def read_archive_page_text(
    connection,
    *,
    entity_id: str | None = None,
    group_key: str | None = None,
    category: str | None = None,
    page_no: int = 1,
    offset: int = 0,
    limit: int = 2000,
    redact_pricing: bool = True,
) -> dict | None:
    """Read native PDF text and/or once-verified OCR text for a specific page of an archive entity."""
    page_no = max(1, int(page_no))
    offset = max(0, int(offset))
    limit = max(100, min(6000, int(limit)))

    if entity_id:
        ent = connection.execute(
            "SELECT entity_id, group_key, category, title, status FROM archive_entities WHERE entity_id = %s AND to_rev IS NULL",
            (entity_id,),
        ).fetchone()
    elif group_key:
        ent = connection.execute(
            """SELECT entity_id, group_key, category, title, status
                 FROM archive_entities
                WHERE group_key = %s AND (%s::text IS NULL OR category = %s) AND to_rev IS NULL
                ORDER BY (status = 'active') DESC LIMIT 1""",
            (group_key, category, category),
        ).fetchone()
    else:
        return None
    if ent is None:
        return None

    pages = connection.execute(
        """SELECT p.page_id, p.document_id, p.page_no, p.page_role, p.native_text, p.image_sha256,
                  d.original_filename, d.file_format, o.cleaned_text AS ocr_text
             FROM archive_pages p
             JOIN archive_documents d ON d.document_id = p.document_id
             LEFT JOIN archive_page_ocr o ON o.image_sha256 = p.image_sha256
            WHERE p.entity_id = %s AND p.status <> 'inactive'
            ORDER BY d.original_filename ASC, p.page_no ASC, p.page_id ASC""",
        (ent["entity_id"],),
    ).fetchall()
    total_pages = len(pages)
    if total_pages == 0 or page_no > total_pages:
        return {
            "entity_id": ent["entity_id"],
            "group_key": ent["group_key"],
            "title": ent["title"],
            "page_no": page_no,
            "total_pages": total_pages,
            "page_role": "",
            "original_filename": "",
            "text_source": "none",
            "text": "",
            "offset": offset,
            "total_chars": 0,
            "has_more": False,
            "next_offset": None,
        }

    pg = pages[page_no - 1]
    native = (pg.get("native_text") or "").strip()
    ocr = (pg.get("ocr_text") or "").strip()
    if ocr and native and ocr != native:
        combined = f"[原生文本]\n{native}\n\n[已认证OCR]\n{ocr}"
        source = "both"
    elif ocr:
        combined = ocr
        source = "certified_ocr"
    elif native:
        combined = native
        source = "native_text"
    else:
        combined = ""
        source = "none"

    pricing_redacted_count = 0
    if redact_pricing and combined:
        from .protected_pricing import redact_itemized_pricing_text

        combined, _, pricing_redacted_count, _ = redact_itemized_pricing_text(
            combined,
            document_id=str(pg.get("document_id") or ""),
            filename=str(pg.get("original_filename") or ""),
            page_no=int(pg.get("page_no") or page_no),
        )

    sliced = combined[offset:offset + limit]
    has_more = (offset + len(sliced)) < len(combined)
    result_dict = {
        "entity_id": ent["entity_id"],
        "group_key": ent["group_key"],
        "title": ent["title"],
        "page_no": page_no,
        "total_pages": total_pages,
        "page_role": pg.get("page_role") or "",
        "original_filename": pg.get("original_filename") or "",
        "file_format": pg.get("file_format") or "",
        "text_source": source,
        "text": sliced,
        "offset": offset,
        "total_chars": len(combined),
        "has_more": has_more,
        "next_offset": (offset + len(sliced)) if has_more else None,
        "pricing_redacted_count": pricing_redacted_count,
    }
    if pricing_redacted_count > 0:
        result_dict["pricing_notice"] = (
            f"本页已自动加密隐藏 {pricing_redacted_count} 处敏感分项报价（合同总价已保留）。"
            "如需核验某专业分项金额是否满足门槛，请调用专用条件核验工具。"
        )
    return result_dict


# ---------------------------------------------------------------------------
# Per-Library Hybrid Runtime Cache & Write/Search Bridges
# ---------------------------------------------------------------------------

_RUNTIME_LOCK = RLock()
_RUNTIMES: WeakKeyDictionary = WeakKeyDictionary()


def _create_dashscope_client() -> DashScopeRetrievalClient:
    """Factory seam so tests can inject a mocked DashScopeRetrievalClient."""
    return DashScopeRetrievalClient()


class HybridRetrievalRuntime:
    """Manages persistent HTTP Keep-Alive DashScope client & warm mmap/RAM vector caches per Library."""

    def __init__(self, library):
        self.library = library
        self._lock = RLock()
        store = getattr(library, "store", None)
        self.cache_dir: Path | None = (Path(store.root) / "vector-cache") if store is not None else None
        self._ds_client: DashScopeRetrievalClient | None = None
        self._caches: dict[str, tuple[tuple, ContiguousVectorCache]] = {}

    def dashscope_client(self) -> DashScopeRetrievalClient:
        with self._lock:
            if self._ds_client is None:
                self._ds_client = _create_dashscope_client()
            return self._ds_client

    def close(self) -> None:
        with self._lock:
            if self._ds_client is not None:
                self._ds_client.close()
                self._ds_client = None
            self._caches.clear()

    @staticmethod
    def _vector_stamp(connection, model_id: str) -> tuple:
        row = connection.execute(
            """SELECT count(*) AS n, max(updated_at) AS ts
                 FROM archive_vectors
                WHERE model_id = %s AND is_active""",
            (model_id,),
        ).fetchone()
        return (int(row["n"] or 0), row["ts"]) if row else (0, None)

    def vector_cache(self, connection, model_id: str, dimensions: int) -> ContiguousVectorCache:
        stamp = self._vector_stamp(connection, model_id)
        with self._lock:
            cached = self._caches.get(model_id)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            # Try instant mmap reload when row count matches and cache isn't yet loaded
            loaded: ContiguousVectorCache | None = None
            if cached is None and stamp[0] > 0 and self.cache_dir is not None:
                mm = ContiguousVectorCache.load_mmap(model_id, dimensions, self.cache_dir)
                if mm is not None and mm.active_count == stamp[0]:
                    loaded = mm
            if loaded is None:
                loaded = ContiguousVectorCache(model_id, dimensions, cache_dir=self.cache_dir)
                if stamp[0] > 0:
                    loaded.load_from_postgres(connection, only_active=True)
                    if self.cache_dir is not None and loaded.active_count > 0:
                        try:
                            loaded.save_mmap(self.cache_dir)
                        except OSError:
                            pass
            self._caches[model_id] = (stamp, loaded)
            return loaded

    def invalidate(self, model_id: str | None = None) -> None:
        with self._lock:
            if model_id is None:
                self._caches.clear()
            else:
                self._caches.pop(model_id, None)


def get_hybrid_runtime(library) -> HybridRetrievalRuntime:
    with _RUNTIME_LOCK:
        rt = _RUNTIMES.get(library)
        if rt is None:
            rt = HybridRetrievalRuntime(library)
            _RUNTIMES[library] = rt
        return rt


def reset_hybrid_runtimes() -> None:
    """Close and drop cached runtimes (useful for test isolation or clean shutdown)."""
    with _RUNTIME_LOCK:
        for rt in list(_RUNTIMES.values()):
            rt.close()
        _RUNTIMES.clear()


def sync_hybrid_multi_vectors_best_effort(
    connection,
    library,
    entity_ids: Sequence[str],
    *,
    storage_dtype: str = "f16",
) -> dict[str, object]:
    """Incrementally sync multi-granularity vectors (local bge-small + DashScope v4 in hybrid mode).

    Never raises on DashScope transient failure/timeout so material edits/uploads are never blocked.
    Returns `dashscope_ok=False` when DashScope failed so callers keep `archive_index_outbox` pending.
    """
    ids = list(dict.fromkeys(e for e in entity_ids if e))
    mode = retrieval_provider_mode()
    if not ids or mode not in {"hybrid", "dashscope"}:
        return {"mode": mode, "dashscope_ok": True, "dashscope_encoded": 0, "local_encoded": 0}

    rt = get_hybrid_runtime(library)
    local_encoded = 0
    ds_encoded = 0
    dashscope_ok = True

    # 1. Warm local bge-small multi-vectors (0 cost, keeps degraded_local fresh)
    local_emb = get_embedding_backend()
    if local_emb is not None and mode == "hybrid":
        try:
            with connection.transaction():
                loc_res = sync_entity_multi_vectors(
                    connection, ids, embedder=local_emb, storage_dtype=storage_dtype
                )
            local_encoded = int(loc_res.get("encoded", 0))
            if local_encoded or loc_res.get("deactivated"):
                rt.invalidate(local_emb.model_id)
        except Exception as exc:
            _LOGGER.warning("Local multi-vector sync skipped (%s).", type(exc).__name__)

    # 2. Sync DashScope text-embedding-v4 multi-vectors (best-effort; never fail the caller's write tx)
    ds_client = rt.dashscope_client()
    if ds_client.configured:
        before_idx = len(ds_client.usage_records)
        try:
            with connection.transaction():
                ds_res = sync_entity_multi_vectors(
                    connection, ids, embedder=ds_client, storage_dtype=storage_dtype
                )
            ds_encoded = int(ds_res.get("encoded", 0))
            if ds_encoded or ds_res.get("deactivated"):
                rt.invalidate(ds_client.model_id)
        except DashScopeError as exc:
            dashscope_ok = False
            _LOGGER.warning(
                "DashScope multi-vector sync deferred to outbox (%s); local fallback remains active.",
                exc.code,
            )
        except Exception as exc:
            dashscope_ok = False
            _LOGGER.warning("DashScope multi-vector sync deferred to outbox (%s).", type(exc).__name__)
        finally:
            for rec in ds_client.usage_records[before_idx:]:
                try:
                    with connection.transaction():
                        record_dashscope_ledger_pg(connection, rec)
                except Exception:
                    pass
    return {
        "mode": mode,
        "dashscope_ok": dashscope_ok,
        "dashscope_encoded": ds_encoded,
        "local_encoded": local_encoded,
    }


def search_entities_with_runtime(library, actor_id: str, **kwargs) -> dict:
    """Execute 4-stage retrieval using the library's persistent HybridRetrievalRuntime."""
    mode = (kwargs.pop("provider_mode", None) or retrieval_provider_mode()).lower()
    rt = get_hybrid_runtime(library)
    ds_client = rt.dashscope_client() if mode in {"hybrid", "dashscope"} else None
    use_online = ds_client is not None and ds_client.configured
    with library.db._transaction() as conn:
        library.db._actor(conn, actor_id)
        library._company(conn)
        ds_cache = (
            rt.vector_cache(conn, ds_client.model_id, ds_client.dimensions)
            if use_online
            else None
        )

        def _load_local_fallback():
            emb = get_embedding_backend()
            if emb is None:
                return None, None
            return emb, rt.vector_cache(conn, emb.model_id, emb.dimensions)

        if use_online and ds_cache is not None and ds_cache.active_count > 0:
            # Lazily load local bge-small ONLY if online DashScope fails/degrades,
            # avoiding ~12-14s PyTorch cold start on every fresh MCP subprocess!
            local_emb = None
            loc_cache = None
            fallback_loader = _load_local_fallback
        else:
            local_emb, loc_cache = _load_local_fallback()
            fallback_loader = None

        return search_archive_entities(
            conn,
            provider_mode=mode,
            dashscope_client=ds_client,
            dashscope_cache=ds_cache,
            local_embedder=local_emb,
            local_cache=loc_cache,
            local_fallback_loader=fallback_loader,
            **kwargs,
        )


def hybrid_search_for_plan(library, actor_id: str, packages: dict, plan) -> tuple[list[tuple], dict, dict] | None:
    """Bridge SearchPlan (HTTP /company/assistant/search & assistant archive_search) into 4-stage hybrid search.

    Returns `(ordered_package_match_pairs, counts, meta)` when hybrid/dashscope mode is active and
    the query carries free-text keywords; returns `None` for local mode or pure structured filter queries.
    """
    mode = retrieval_provider_mode()
    query = " ".join(plan.keywords).strip()
    if mode not in {"hybrid", "dashscope"} or not query:
        return None

    flag_map = {
        "has_contract_stamp": "require_contract_stamp",
        "has_invoice": "require_invoice",
        "has_acceptance": "require_acceptance",
        "has_award_notice": "require_award_notice",
        "has_social_security": "require_social_security",
        "has_labor_contract": "require_labor_contract",
    }
    req_flags = [flag_map[f] for f in (plan.require_flags or ()) if f in flag_map]
    perf_only = bool(
        {"has_contract_stamp", "has_invoice", "has_acceptance", "has_award_notice"} & set(plan.require_flags or ())
        or plan.min_amount_wan is not None
        or plan.project_manager_name is not None
    )
    pers_only = bool(
        {"has_social_security", "has_labor_contract"} & set(plan.require_flags or ())
        or any(v is not None for v in (plan.employment_status, plan.dispatch_status, plan.min_title, plan.min_cp_level, plan.registered_major))
        or plan.dispatch_filter == "available_only"
    )
    if plan.categories:
        cats = list(plan.categories)
    elif pers_only and not perf_only:
        cats = ["personnel_social_security"]
    elif perf_only and not pers_only:
        cats = ["performance_contract"]
    else:
        cats = []

    dispatch_status = plan.dispatch_status
    if plan.dispatch_filter == "available_only" and dispatch_status is None:
        dispatch_status = "available"

    raw = search_entities_with_runtime(
        library,
        actor_id,
        query=query,
        categories=cats or None,
        year_from=plan.year_from,
        year_to=plan.year_to,
        amount_min=plan.min_amount_wan,
        employment_status=plan.employment_status,
        dispatch_status=dispatch_status,
        include_resigned=plan.include_resigned,
        include_technical_reference=("technical_reference" in cats),
        min_title=plan.min_title,
        min_cp_level=plan.min_cp_level,
        require_flags=req_flags,
        filter_mode=plan.filter_mode,
        limit=max(int(plan.target_count or 20), 50),
        provider_mode=mode,
    )

    # Index `packages` by both entity_id (`library-group-<cat>-<gkey>` / `library-single-<mid>`) and group_key
    by_entity_id: dict[str, object] = {}
    by_group_key: dict[str, object] = {}
    for pkg in packages.values():
        by_group_key[pkg.group_key] = pkg
        if pkg.group_id.startswith("library-group-"):
            by_entity_id[pkg.group_id] = pkg
        elif pkg.group_key.startswith("single:"):
            by_entity_id[f"library-single-{pkg.group_key[7:]}"] = pkg
        elif pkg.materials:
            by_entity_id[f"library-single-{pkg.materials[0]['material_id']}"] = pkg

    def _pkg_contains(pkg, keys, needle: str) -> bool:
        n = _norm(needle).casefold()
        parts = [pkg.title]
        for k in keys:
            if pkg.facts.get(k):
                parts.append(str(pkg.facts[k]))
        for row in pkg.materials:
            parts.append(str(row.get("name") or ""))
            sf = row.get("structured_facts") or {}
            for k in keys:
                if sf.get(k):
                    parts.append(str(sf[k]))
        return n in _norm(" ".join(parts)).casefold()

    pairs: list[tuple] = []
    seen_gk: set[str] = set()
    confirmed = 0
    needs_ver = 0
    excluded = int(raw.get("excluded_count", 0))

    for item in raw.get("items", []):
        pkg = by_entity_id.get(item["entity_id"]) or (
            by_group_key.get(item["group_key"]) if item.get("group_key") else None
        )
        if pkg is None or pkg.group_key in seen_gk:
            continue
        if plan.registered_major and not _pkg_contains(pkg, ("major", "registered_major", "certificate_name", "service_scope"), plan.registered_major):
            excluded += 1
            continue
        if plan.project_manager_name and not _pkg_contains(pkg, ("project_manager_name", "person_name", "remarks"), plan.project_manager_name):
            excluded += 1
            continue
        seen_gk.add(pkg.group_key)
        match_dict = {
            "match_tier": item["match_tier"],
            "unverified_conditions": list(item.get("unverified_conditions") or ()),
            "match_source": item["match_reason"],
            "relevance": float(item.get("relevance_score") or 0.0),
            "sign_year": item.get("sign_year"),
            "amount_wan": item.get("amount_wan"),
            "dispatch_status": item.get("dispatch_status"),
            "confidence_tier": item.get("confidence_tier", "normal"),
        }
        if item.get("matched_sub_item"):
            match_dict["matched_sub_item"] = item["matched_sub_item"]
        pairs.append((pkg, match_dict))
        if item["match_tier"] == "confirmed":
            confirmed += 1
        else:
            needs_ver += 1

    if plan.sort_by == "year_desc":
        pairs.sort(key=lambda pair: (pair[1]["match_tier"] != "confirmed", -(pair[1].get("sign_year") or 0), -pair[1]["relevance"], pair[0].title))
    elif plan.sort_by == "amount_desc":
        pairs.sort(key=lambda pair: (pair[1]["match_tier"] != "confirmed", -(pair[1].get("amount_wan") if pair[1].get("amount_wan") is not None else -1), -pair[1]["relevance"], pair[0].title))
    elif plan.sort_by == "title_asc":
        pairs.sort(key=lambda pair: (pair[1]["match_tier"] != "confirmed", pair[0].title, pair[0].group_id))

    counts = {
        "confirmed_total": confirmed,
        "needs_verification_total": needs_ver,
        "excluded_count": excluded,
    }
    meta = {
        "retrieval_mode": raw["retrieval_mode"],
        "degraded_reason": raw.get("degraded_reason"),
        "low_confidence": bool(raw.get("low_confidence")),
        "low_confidence_hint": raw.get("low_confidence_hint"),
        "active_filters": raw.get("active_filters") or [],
        "relevant_total": raw.get("relevant_total"),
        "scope_total": raw.get("scope_total"),
        "elapsed_ms": raw.get("elapsed_ms"),
    }
    return pairs, counts, meta


def _synthesize_harness_card(item: dict, *, fallback_card: dict | None = None) -> dict:
    """Project a search_archive_entities row into PackageIndex card shape."""
    if fallback_card is not None:
        base = {k: v for k, v in fallback_card.items() if k not in {"note", "verified_absent_roles"}}
    else:
        cat = item.get("category")
        sf = item.get("structured_facts") if isinstance(item.get("structured_facts"), dict) else {}
        missing = set(item.get("missing_flags") or ())
        base = {
            "group_id": item["entity_id"],
            "group_key": item.get("group_key") or "",
            "category": cat,
            "title": item.get("title") or "",
            "verification_status": item.get("verification_status") or "auto_indexed",
            "summary": item.get("summary_text") or "",
            "evidence_ids": [],
            "page_count": int(item.get("page_count") or 0),
        }
        if cat == "performance_contract":
            base.update({
                "owner": item.get("client_name") or sf.get("client_name") or sf.get("owner") or "",
                "contract_no": item.get("contract_no") or sf.get("contract_no") or "",
                "sign_year": item.get("sign_year"),
                "amount_wan": item.get("amount_wan"),
                "page_roles": {
                    "has_contract_stamp": (False if "contract_stamp" in missing else sf.get("has_contract_stamp")),
                    "has_invoice": (False if "invoice" in missing else sf.get("has_invoice")),
                    "has_acceptance": (False if "acceptance" in missing else sf.get("has_acceptance")),
                    "has_award_notice": (False if "award_notice" in missing else sf.get("has_award_notice")),
                },
            })
        elif cat == "personnel_social_security":
            certs = item.get("certificates") or sf.get("certificates") or []
            pm_groups = list(item.get("pm_performance_groups") or sf.get("pm_performance_groups") or ())
            rel_perfs = list(item.get("related_performances") or ())
            base.update({
                "person_name": item.get("person_name") or item.get("title") or sf.get("person_name") or "",
                "employment_status": item.get("employment_status") or "unknown",
                "dispatch_status": item.get("dispatch_status") or "unknown",
                "highest_title": item.get("highest_title") or sf.get("highest_title") or "",
                "cp_level": item.get("cp_level") or sf.get("cp_level") or "",
                "certificates": list(certs) if isinstance(certs, (list, tuple)) else [],
                "pm_performance_groups": pm_groups,
                "related_performances": rel_perfs,
                "has_recent_social_security": sf.get("has_social_security"),
                "has_labor_contract": sf.get("has_labor_contract"),
            })
    if item.get("pm_performance_groups"):
        merged_pm = sorted(set(base.get("pm_performance_groups") or ()) | set(item["pm_performance_groups"]))
        base["pm_performance_groups"] = merged_pm
    if item.get("related_performances"):
        base["related_performances"] = list(item["related_performances"])
    projected = {
        **base,
        "match_tier": item["match_tier"],
        "unverified_conditions": list(item.get("unverified_conditions") or ()),
        "match_source": item.get("match_reason"),
        "lexical_score": round(float(item.get("lexical_score") or 0.0), 4),
        "semantic_score": item.get("semantic_score"),
        "relevance": float(item.get("relevance_score") or 0.0),
        "confidence_tier": item.get("confidence_tier", "normal"),
    }
    if item.get("matched_sub_item"):
        projected["matched_sub_item"] = item["matched_sub_item"]
    if item.get("personal_match_tier"):
        projected["personal_match_tier"] = item["personal_match_tier"]
    if item.get("matched_personnel_role"):
        projected["matched_personnel_role"] = item["matched_personnel_role"]
    if item.get("personnel_todo_hint"):
        projected["personnel_todo_hint"] = item["personnel_todo_hint"]
    return projected


_CP_CERT_FAMILY = frozenset({"cp1", "cp2", "cp3", "cp4"})
_TITLE_CERT_FAMILY = frozenset({
    "初级", "中级", "高级", "正高",
    "助理工程师", "工程师", "高级工程师", "正高级工程师",
})


def _cert_keywords_match(haystack: str, req_certs: Sequence[str]) -> bool:
    """Match personnel certificate keywords with family-aware OR for mutually exclusive tiers."""
    hay = _norm(haystack).casefold()
    cp_reqs: list[str] = []
    title_reqs: list[str] = []
    other_reqs: list[str] = []
    for raw in req_certs:
        tok = _norm(raw).casefold()
        if not tok:
            continue
        if tok in _CP_CERT_FAMILY:
            cp_reqs.append(tok)
        elif tok in _TITLE_CERT_FAMILY:
            title_reqs.append(tok)
        else:
            other_reqs.append(tok)
    if cp_reqs and not any(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", hay) for k in cp_reqs):
        return False
    if title_reqs and not any(k in hay for k in title_reqs):
        return False
    return all(k in hay for k in other_reqs)


def build_harness_light_archive_search(
    dsn: str,
    store_root: str | Path,
    *,
    fallback_index=None,
    library=None,
):
    """Build a revision-isolated search callback for `deepseek_harness.knowledge.Knowledge`.

    Every query executes against PostgreSQL `archive_entities` pinned strictly to the run's
    `frozen_catalog_revision` (SCD Type 2), reusing the persistent `HybridRetrievalRuntime`
    (`text-embedding-v4@512` MaxSim + `qwen3-rerank` with automatic local fallback).
    """
    from .db import Database
    from .library_m3 import Library

    state_lock = Lock()
    holder: dict[str, object] = {"library": library, "owned_db": None}
    root_path = Path(store_root)

    perf_cards: dict[str, dict] = {}
    pers_cards: dict[str, dict] = {}
    if fallback_index is not None:
        for c in getattr(fallback_index, "performances", ()) or ():
            gid = c.get("group_id")
            if gid:
                perf_cards[gid] = c
        for c in getattr(fallback_index, "personnel", ()) or ():
            gid = c.get("group_id")
            if gid:
                pers_cards[gid] = c

    def _get_library():
        with state_lock:
            lib = holder["library"]
            if lib is None:
                db = Database(dsn)
                lib = Library(db, root_path)
                holder["library"] = lib
                holder["owned_db"] = db
            return lib

    def _callback(
        *,
        category: str,
        revision: int,
        include_technical_reference: bool = False,
        query: str = "",
        offset: int = 0,
        limit: int = 12,
        filter_mode: str = "include_unknown",
        # performance_contract filters
        owner: str | None = None,
        person_name: str | None = None,
        person_role: str | None = None,
        include_unassigned_candidates: bool = True,
        min_year: int | None = None,
        max_year: int | None = None,
        min_amount_wan: float | None = None,
        require_contract_stamp: bool = False,
        require_invoice: bool = False,
        require_acceptance: bool = False,
        require_award_notice: bool = False,
        only_verified: bool = False,
        # personnel_social_security filters
        cert_keywords: list[str] | None = None,
        min_title: str | None = None,
        min_cp_level: str | None = None,
        require_social_security: bool = False,
        require_labor_contract: bool = False,
        only_pm_attested: bool = False,
        dispatch_filter: str = "prefer_available",
        include_resigned: bool = False,
        employment_status: str | None = None,
        dispatch_status: str | None = None,
    ) -> dict:
        lib = _get_library()
        rev = int(revision)
        off = max(0, int(offset))
        lim = max(1, min(100, int(limit)))
        mapped_mode = "strict" if filter_mode == "strict" else "prefer_confirmed"

        req_flags: list[str] = []
        if category == "performance_contract":
            if require_contract_stamp:
                req_flags.append("require_contract_stamp")
            if require_invoice:
                req_flags.append("require_invoice")
            if require_acceptance:
                req_flags.append("require_acceptance")
            if require_award_notice:
                req_flags.append("require_award_notice")
        elif category == "personnel_social_security":
            if require_social_security:
                req_flags.append("require_social_security")
            if require_labor_contract:
                req_flags.append("require_labor_contract")
            if dispatch_filter == "available_only" and dispatch_status is None:
                dispatch_status = "available"

        rt = get_hybrid_runtime(lib)
        mode = retrieval_provider_mode()
        fetch_cap = min(200, max(off + lim + 25, 60))

        with lib.db._transaction() as conn:
            ds_client = rt.dashscope_client() if mode in {"hybrid", "dashscope"} else None
            use_online = ds_client is not None and ds_client.configured
            ds_cache = (
                rt.vector_cache(conn, ds_client.model_id, ds_client.dimensions)
                if use_online
                else None
            )

            def _load_local_fallback():
                emb = get_embedding_backend()
                if emb is None:
                    return None, None
                return emb, rt.vector_cache(conn, emb.model_id, emb.dimensions)

            if use_online and ds_cache is not None and ds_cache.active_count > 0:
                # Lazily load local bge-small ONLY if online DashScope fails/degrades,
                # avoiding ~8-12s PyTorch cold start in fresh bid-generation MCP subprocesses.
                local_emb = None
                loc_cache = None
                fallback_loader = _load_local_fallback
            else:
                local_emb, loc_cache = _load_local_fallback()
                fallback_loader = None

            raw = search_archive_entities(
                conn,
                query=query,
                owner=owner,
                person_name=person_name,
                person_role=person_role,
                include_unassigned_candidates=include_unassigned_candidates,
                category=category,
                status="active",
                year_from=min_year,
                year_to=max_year,
                amount_min=min_amount_wan,
                employment_status=employment_status,
                dispatch_status=dispatch_status,
                include_resigned=include_resigned,
                include_technical_reference=bool(include_technical_reference),
                min_title=min_title,
                min_cp_level=min_cp_level,
                require_flags=req_flags,
                filter_mode=mapped_mode,
                revision=rev,
                limit=fetch_cap,
                provider_mode=mode,
                dashscope_client=ds_client,
                dashscope_cache=ds_cache,
                local_embedder=local_emb,
                local_cache=loc_cache,
                local_fallback_loader=fallback_loader,
            )
            if category == "personnel_social_security" and not include_resigned:
                tot_row = conn.execute(
                    """SELECT count(*) AS n FROM archive_entities
                        WHERE category = %s AND status = 'active'
                          AND from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)
                          AND COALESCE(employment_status, 'unknown') <> 'resigned'""",
                    (category, rev, rev),
                ).fetchone()
            else:
                tot_row = conn.execute(
                    """SELECT count(*) AS n FROM archive_entities
                        WHERE category = %s AND status = 'active'
                          AND from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)""",
                    (category, rev, rev),
                ).fetchone()
            total_in_archive = int(tot_row["n"] or 0) if tot_row else 0

        card_map = perf_cards if category == "performance_contract" else pers_cards
        req_certs = [_norm(k).casefold() for k in (cert_keywords or ()) if _norm(k)]
        excluded = int(raw.get("excluded_count", 0))
        projected_all: list[dict] = []
        for item in raw.get("items", []):
            fb = card_map.get(item["entity_id"])
            card = _synthesize_harness_card(item, fallback_card=fb)
            if only_verified and card.get("verification_status") != "human_verified":
                excluded += 1
                continue
            if category == "personnel_social_security":
                if only_pm_attested and not card.get("pm_performance_groups"):
                    excluded += 1
                    continue
                if req_certs:
                    hay = _norm(
                        " ".join(
                            [*(str(x) for x in (card.get("certificates") or ())),
                             str(card.get("cp_level") or ""),
                             str(card.get("highest_title") or ""),
                             str(card.get("summary") or "")]
                        )
                    ).casefold()
                    if not _cert_keywords_match(hay, req_certs):
                        excluded += 1
                        continue
            projected_all.append(card)

        if category == "personnel_social_security" and dispatch_filter == "prefer_available":
            d_rank = {"available": 0, "unknown": 1, "assigned": 2, "restricted": 2}
            if not _norm(query):
                projected_all.sort(
                    key=lambda c: (
                        c["match_tier"] != "confirmed",
                        d_rank.get(str(c.get("dispatch_status") or "unknown"), 1),
                        -len(c.get("pm_performance_groups") or ()),
                        str(c.get("group_id") or ""),
                    )
                )
            else:
                projected_all.sort(
                    key=lambda c: (
                        c["match_tier"] != "confirmed",
                        d_rank.get(str(c.get("dispatch_status") or "unknown"), 1),
                    )
                )

        total = len(projected_all)
        needs_ver = sum(1 for c in projected_all if c["match_tier"] == "needs_verification")
        window = projected_all[off:off + lim]
        return {
            "items": window,
            "offset": off,
            "total": total,
            "total_in_archive": total_in_archive,
            "next_offset": off + lim if off + lim < total else None,
            "confirmed_total": total - needs_ver,
            "needs_verification_total": needs_ver,
            "excluded_count": excluded,
            "retrieval_mode": raw["retrieval_mode"],
            "degraded_reason": raw.get("degraded_reason"),
            "low_confidence": bool(raw.get("low_confidence")),
            "low_confidence_hint": raw.get("low_confidence_hint"),
            **({"personal_search_summary": raw["personal_search_summary"]} if raw.get("personal_search_summary") else {}),
            "frozen_catalog_revision": rev,
        }

    def _close() -> None:
        with state_lock:
            lib = holder["library"]
            db = holder["owned_db"]
            holder["library"] = None
            holder["owned_db"] = None
        if lib is not None:
            with _RUNTIME_LOCK:
                rt = _RUNTIMES.pop(lib, None)
            if rt is not None:
                rt.close()
        if db is not None and hasattr(db, "close"):
            try:
                db.close()
            except Exception:
                pass

    _callback.close = _close  # type: ignore[attr-defined]
    return _callback


def archive_retrieval_health(connection, *, recent_limit: int = 20) -> dict:
    """Read-only summary of archive entities, vector coverage, outbox queue and DashScope ledger."""
    lim = max(1, min(100, int(recent_limit)))
    cat_rows = connection.execute(
        """SELECT category, count(*) AS cnt
             FROM archive_entities
            WHERE to_rev IS NULL AND status = 'active'
            GROUP BY category
            ORDER BY category"""
    ).fetchall()
    active_by_cat = {r["category"]: int(r["cnt"]) for r in cat_rows}
    active_total = sum(active_by_cat.values())

    rev_row = connection.execute(
        "SELECT COALESCE(max(from_rev), 0) AS rev FROM archive_entities"
    ).fetchone()
    catalog_rev = int(rev_row["rev"] or 0) if rev_row else 0

    vec_rows = connection.execute(
        """SELECT v.model_id,
                  v.dimensions,
                  v.storage_dtype,
                  count(*) AS slot_count,
                  count(DISTINCT v.entity_id) FILTER (WHERE v.granularity = 'entity_main') AS main_entities,
                  count(*) FILTER (WHERE v.granularity = 'contract_sub_item') AS sub_item_slots,
                  COALESCE(sum(octet_length(v.vector_bytes)), 0) AS total_bytes,
                  max(v.updated_at) AS last_updated_at
             FROM archive_vectors v
             JOIN archive_entities e
               ON e.entity_id = v.entity_id AND e.to_rev IS NULL AND e.status = 'active'
            WHERE v.is_active
            GROUP BY v.model_id, v.dimensions, v.storage_dtype
            ORDER BY v.model_id"""
    ).fetchall()
    vectors = [
        {
            "model_id": r["model_id"],
            "dimensions": int(r["dimensions"]),
            "storage_dtype": r["storage_dtype"],
            "slot_count": int(r["slot_count"]),
            "main_entities": int(r["main_entities"]),
            "coverage_ratio": round(int(r["main_entities"]) / active_total, 4) if active_total else 1.0,
            "sub_item_slots": int(r["sub_item_slots"]),
            "total_bytes": int(r["total_bytes"]),
            "last_updated_at": r["last_updated_at"].isoformat() if r["last_updated_at"] else None,
        }
        for r in vec_rows
    ]

    ob_rows = connection.execute(
        """SELECT status, count(*) AS cnt,
                  count(*) FILTER (WHERE last_error = 'DASHSCOPE_DEFERRED') AS dashscope_deferred
             FROM archive_index_outbox
            GROUP BY status"""
    ).fetchall()
    outbox_counts = {"pending": 0, "processing": 0, "failed": 0, "done": 0}
    deferred_count = 0
    for r in ob_rows:
        outbox_counts[r["status"]] = int(r["cnt"])
        deferred_count += int(r["dashscope_deferred"] or 0)

    ledger_rows = connection.execute(
        """SELECT operation, status, model_id,
                  count(*) AS calls,
                  COALESCE(sum(input_count), 0) AS input_count,
                  COALESCE(sum(total_tokens), 0) AS total_tokens,
                  COALESCE(sum(estimated_cny), 0)::float8 AS estimated_cny,
                  COALESCE(avg(latency_ms), 0)::float8 AS avg_latency_ms
             FROM dashscope_retrieval_ledger
            GROUP BY operation, status, model_id
            ORDER BY operation, status, model_id"""
    ).fetchall()
    ledger_by_op = [
        {
            "operation": r["operation"],
            "status": r["status"],
            "model_id": r["model_id"],
            "calls": int(r["calls"]),
            "input_count": int(r["input_count"]),
            "total_tokens": int(r["total_tokens"]),
            "estimated_cny": round(float(r["estimated_cny"]), 6),
            "avg_latency_ms": round(float(r["avg_latency_ms"]), 1),
        }
        for r in ledger_rows
    ]
    tot_ledger = connection.execute(
        """SELECT count(*) AS calls,
                  COALESCE(sum(total_tokens), 0) AS total_tokens,
                  COALESCE(sum(estimated_cny), 0)::float8 AS estimated_cny,
                  count(*) FILTER (WHERE degraded OR status <> 'ok') AS degraded_or_error_calls
             FROM dashscope_retrieval_ledger"""
    ).fetchone()
    recent_rows = connection.execute(
        """SELECT call_id, operation, model_id, provider, input_count, total_tokens,
                  estimated_cny::float8 AS estimated_cny, latency_ms, degraded, status,
                  error_code, created_at
             FROM dashscope_retrieval_ledger
            ORDER BY call_id DESC
            LIMIT %s""",
        (lim,),
    ).fetchall()
    recent = [
        {
            "call_id": int(r["call_id"]),
            "operation": r["operation"],
            "model_id": r["model_id"],
            "provider": r["provider"],
            "input_count": int(r["input_count"]),
            "total_tokens": int(r["total_tokens"]),
            "estimated_cny": round(float(r["estimated_cny"]), 6),
            "latency_ms": int(r["latency_ms"]),
            "degraded": bool(r["degraded"]),
            "status": r["status"],
            "error_code": r["error_code"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in recent_rows
    ]
    return {
        "provider_mode": retrieval_provider_mode(),
        "dashscope_key_configured": bool(
            os.environ.get("COMPANY_BID_DASHSCOPE_API_KEY")
            or (
                os.environ.get("COMPANY_BID_DASHSCOPE_KEY_FILE")
                and Path(os.environ["COMPANY_BID_DASHSCOPE_KEY_FILE"]).is_file()
            )
        ),
        "catalog_revision": catalog_rev,
        "active_entities": {"total": active_total, "by_category": active_by_cat},
        "vectors": vectors,
        "outbox": {**outbox_counts, "dashscope_deferred": deferred_count},
        "dashscope_ledger": {
            "totals": {
                "calls": int(tot_ledger["calls"] or 0) if tot_ledger else 0,
                "total_tokens": int(tot_ledger["total_tokens"] or 0) if tot_ledger else 0,
                "estimated_cny": round(float(tot_ledger["estimated_cny"] or 0.0), 6) if tot_ledger else 0.0,
                "degraded_or_error_calls": int(tot_ledger["degraded_or_error_calls"] or 0) if tot_ledger else 0,
            },
            "by_operation": ledger_by_op,
            "recent": recent,
        },
    }
