"""Package-level structured archive cards and hybrid retrieval for 1,000+ scale."""

from __future__ import annotations

from collections import Counter
import math
import re
import unicodedata


CARD_SCHEMA_VERSION = "bid.package-cards.v1"

_TITLE_RANK = {"初级": 1, "助理": 1, "中级": 2, "副高": 3, "高级": 3, "正高": 4}
_CP_RANK = {"CP1": 1, "CPL1": 1, "CP2": 2, "CPL2": 2, "CP3": 3, "CPL3": 3, "CP4": 4, "CPL4": 4}

_YEAR_RE = re.compile(r"签订年份[：:]\s*(20\d{2})")
_DATE_RE = re.compile(r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})")
_AMOUNT_RE = re.compile(r"合同金额[（(]万元[）)][：:]\s*([0-9]+(?:\.[0-9]+)?)")
_OWNER_RE = re.compile(r"业主/采购单位[：:]\s*([^|\n]+)")
_SCOPE_RE = re.compile(r"服务范围/专业[：:]\s*([^|\n]+)")
_NOTE_RE = re.compile(r"补充说明[：:]\s*([^|\n]+)")
_PERSON_RE = re.compile(r"人员姓名[：:]\s*([^|\n]+)")
_ROLE_HINT_RE = re.compile(r"岗位/专业角色[：:]\s*([^|\n]+)")
_LEVEL_RE = re.compile(r"资质/职称等级[：:]\s*([^|\n]+)")
_CERT_RE = re.compile(r"证书名称[：:]\s*([^|\n]+)")
_PAGE_ROLE_PAREN_RE = re.compile(r"第\s*\d+/\d+\s*页[：:]\s*[^）)]*?[－-]\s*([^）)]+)")
_PAGE_ROLE_FIELD_RE = re.compile(r"页面/文件角色[：:]\s*([^|\n]+)")
_PM_ATTEST_RE = re.compile(r"项目经理[：:]\s*([\u4e00-\u9fff]{2,4})")
_VALID_UNTIL_RE = re.compile(r"有效期[^0-9]{0,6}(20\d{2}[-年./]\d{1,2}(?:[-月./]\d{1,2})?)")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._/-]*")


def _norm(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _extract_page_role_text(row: dict) -> str:
    """Return the per-page role caption (not the group-wide tag bag)."""
    desc = _norm(row.get("description", ""))
    parts = []
    if m := _PAGE_ROLE_PAREN_RE.search(desc):
        parts.append(m.group(1).strip())
    if m := _PAGE_ROLE_FIELD_RE.search(desc):
        parts.append(m.group(1).strip())
    if row.get("page_role"):
        parts.append(_norm(str(row["page_role"])))
    return " | ".join(parts) if parts else _norm(row.get("title", ""))


def _classify_performance_page(role_text: str, ocr_text: str = "") -> set[str]:
    """Deterministically classify one evidence page's role; never confuse acceptance with contract stamp."""
    roles = set()
    rt = role_text
    combined = f"{rt}\n{ocr_text[:600]}"
    if any(k in rt for k in ("合同首页", "合同封面", "正文首页")):
        roles.add("cover")
    if any(k in rt for k in ("范围", "工程内容", "工作内容", "服务内容", "合同标的", "项目概况")):
        roles.add("scope")
    if any(k in rt for k in ("金额", "合同价", "价款", "工程款")):
        roles.add("amount")
    if any(k in rt for k in ("合同签署页", "合同签章页", "签字盖章页", "签署盖章页")):
        roles.add("contract_stamp")
    if any(k in rt for k in ("发票", "增值税")):
        roles.add("invoice")
    if any(k in rt for k in ("验收", "完工报告", "竣工", "交工")):
        roles.add("acceptance")
    if any(k in rt for k in ("中标通知书", "成交通知书")):
        roles.add("award_notice")
    if "用户证明" in rt:
        roles.add("user_proof")

    # Conservative OCR-assisted fallback ONLY for clear unambiguous headers when catalog role text lacked it
    if not roles and ocr_text:
        head = ocr_text[:400]
        if any(k in head for k in ("签字盖章页", "以下为签署页", "合同专用章")):
            roles.add("contract_stamp")
        if any(k in head for k in ("增值税专用发票", "增值税普通发票", "电子发票")):
            roles.add("invoice")
        if any(k in head for k in ("验收报告", "验收证明", "竣工验收", "交工验收单", "完工报告")):
            roles.add("acceptance")
        if any(k in head for k in ("中标通知书", "成交通知书")):
            roles.add("award_notice")
    # Also check OCR for embedded scope/amount on combined cover+scope pages
    if "cover" in roles and any(k in combined for k in ("委托范围", "工程概况", "承包范围", "工程内容")):
        roles.add("scope")
    return roles


def _build_performance_card(group: dict, pages: list[dict], ocr_by_sha: dict[str, str]) -> dict:
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    ocrs = [ocr_by_sha.get(p.get("sha256", ""), "") for p in pages]
    joined_ocr = "\n".join(o for o in ocrs if o)

    owner = m.group(1).strip() if (m := _OWNER_RE.search(joined_desc)) else None
    scope = m.group(1).strip() if (m := _SCOPE_RE.search(joined_desc)) else ""
    note = m.group(1).strip() if (m := _NOTE_RE.search(joined_desc)) else ""
    sign_year = int(m.group(1)) if (m := _YEAR_RE.search(joined_desc)) else None
    amount_wan = float(m.group(1)) if (m := _AMOUNT_RE.search(joined_desc)) else None
    sign_date = None
    if m := _DATE_RE.search(joined_ocr):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 2000 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31:
            sign_date = f"{y:04d}-{mo:02d}-{d:02d}"
            sign_year = sign_year or y
    if sign_year is None:
        if m := re.search(r"(20\d{2})年", _norm(group.get("title", ""))):
            sign_year = int(m.group(1))

    role_map: dict[str, list[str]] = {
        "cover": [], "scope": [], "amount": [], "contract_stamp": [],
        "invoice": [], "acceptance": [], "award_notice": [], "user_proof": [],
    }
    for page, ocr_text in zip(pages, ocrs):
        eid = page["evidence_id"]
        role_text = _extract_page_role_text(page)
        for role in _classify_performance_page(role_text, ocr_text):
            if eid not in role_map[role]:
                role_map[role].append(eid)

    page_roles = {f"has_{k}": bool(v) for k, v in role_map.items()}
    pm_names = sorted(set(_PM_ATTEST_RE.findall(joined_ocr)))

    known_gaps = []
    if not page_roles["has_cover"]:
        known_gaps.append("缺合同首页")
    elif "替代单独封面" in note or "正文首" in joined_desc:
        known_gaps.append("无独立合同封面页（以正文首页替代，严审时待核）")
    if not page_roles["has_scope"]:
        known_gaps.append("缺合同范围/内容页")
    if not page_roles["has_contract_stamp"]:
        known_gaps.append("缺合同双方签章页（仅有验收/用户证明章不能替代合同签章页）"
                          if (page_roles["has_acceptance"] or page_roles["has_user_proof"])
                          else "缺合同双方签章页")
    if not page_roles["has_invoice"]:
        known_gaps.append("缺对应合同发票")
    if not page_roles["has_award_notice"]:
        known_gaps.append("缺中标/成交通知书")

    return {
        "kind": "performance",
        "group_id": group["group_id"],
        "title": _norm(group.get("title", "")),
        "category": group.get("category", "performance_contract"),
        "owner": owner,
        "sign_year": sign_year,
        "sign_date": sign_date,
        "amount_wan": amount_wan,
        "scope_summary": scope or _norm(group.get("title", "")),
        "note": note,
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "page_roles": page_roles,
        "page_role_map": {k: v for k, v in role_map.items() if v},
        "pm_names": pm_names,
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
    }


def _build_personnel_card(group: dict, pages: list[dict], ocr_by_sha: dict[str, str]) -> dict:
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    ocrs = [ocr_by_sha.get(p.get("sha256", ""), "") for p in pages]
    joined_all = joined_desc + "\n" + "\n".join(ocrs)

    person_name = m.group(1).strip() if (m := _PERSON_RE.search(joined_desc)) else _norm(group.get("title", "")).split("·")[0].strip()
    role_hint = m.group(1).strip() if (m := _ROLE_HINT_RE.search(joined_desc)) else None

    certs = []
    for p in pages:
        desc = _norm(p.get("description", ""))
        if m := re.search(r"第\s*\d+/\d+\s*页[：:]\s*([^）)]+)", desc):
            label = m.group(1).strip()
            if label and label not in certs:
                certs.append(label)
        elif m := _CERT_RE.search(desc):
            label = m.group(1).strip()
            if label and label not in certs:
                certs.append(label)

    # Extract highest title & CP level conservatively from descriptions/OCR
    highest_title = None
    best_title_rank = 0
    for kw, rank in _TITLE_RANK.items():
        if f"{kw}职称" in joined_all or f"{kw}工程师" in joined_all or f"职称等级：{kw}" in joined_all or f"职称等级:{kw}" in joined_all:
            if rank > best_title_rank:
                best_title_rank = rank
                highest_title = "正高" if rank == 4 else ("高级" if rank == 3 else ("中级" if rank == 2 else "初级"))

    cp_level = None
    best_cp_rank = 0
    for m in re.finditer(r"\b(CPL?[1-4])\b", joined_all, re.I):
        code = m.group(1).upper()
        rank = _CP_RANK.get(code, 0)
        if rank > best_cp_rank:
            best_cp_rank = rank
            cp_level = code

    page_role_texts = [_extract_page_role_text(p) for p in pages]
    has_labor = any("劳动合同" in t for t in page_role_texts)
    has_ss = any(any(k in t for k in ("社保", "社会保险", "参保证明", "缴费证明")) for t in page_role_texts)

    known_gaps = []
    if not has_labor:
        known_gaps.append("缺本单位劳动合同原件")
    if not has_ss:
        known_gaps.append("缺投标截止前近6个月本单位社保缴纳证明（工伤/失业/养老+社保公章）")
    known_gaps.append("原图证书未加盖本标公章（须线下补盖）")
    known_gaps.append("档案岗位仅作历史参考，本标实际拟派岗位须经办确认")

    return {
        "kind": "personnel",
        "group_id": group["group_id"],
        "person_name": person_name,
        "title": _norm(group.get("title", "")),
        "category": group.get("category", "personnel_social_security"),
        "historical_role_hint": role_hint,
        "certificates": certs,
        "highest_title": highest_title,
        "cp_level": cp_level,
        "has_labor_contract": has_labor,
        "has_recent_social_security": has_ss,
        "pm_performance_groups": [],
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
    }


def _build_general_card(group: dict, pages: list[dict], ocr_by_sha: dict[str, str]) -> dict:
    cat = group.get("category", "other")
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    joined_ocr = "\n".join(ocr_by_sha.get(p.get("sha256", ""), "") for p in pages)
    level = m.group(1).strip() if (m := _LEVEL_RE.search(joined_desc)) else None
    valid_until = m.group(1).strip() if (m := _VALID_UNTIL_RE.search(joined_desc + "\n" + joined_ocr)) else None
    known_gaps = []
    if cat == "financial_audit":
        role_texts = " ".join(_extract_page_role_text(p) for p in pages)
        if "附注" not in role_texts and "附注" not in joined_ocr:
            known_gaps.append("未见财务报表附注页（若招标要求须补齐）")
        if "营业执照" not in role_texts and "执业证书" not in role_texts:
            known_gaps.append("未见审计机构营业执照及注册会计师执业证书页（若招标要求须补齐）")
    return {
        "kind": cat,
        "group_id": group["group_id"],
        "title": _norm(group.get("title", "")),
        "category": cat,
        "level": level,
        "valid_until": valid_until,
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
    }


def _apply_verified_overlay(card: dict, overlay: dict) -> dict:
    """Merge a hash-bound human-verified card overlay onto an auto-indexed card."""
    merged = dict(card)
    for key in (
        "owner", "sign_year", "sign_date", "amount_wan", "scope_summary", "note",
        "pm_names", "known_gaps", "person_name", "certificates", "highest_title",
        "cp_level", "has_labor_contract", "has_recent_social_security",
        "pm_performance_groups", "level", "valid_until",
    ):
        if key in overlay:
            merged[key] = overlay[key]
    if isinstance(overlay.get("page_roles"), dict):
        merged["page_roles"] = {**merged.get("page_roles", {}), **overlay["page_roles"]}
    status = overlay.get("verification_status", "human_verified")
    if status in {"human_verified", "auto_indexed", "unverified"}:
        merged["verification_status"] = status
    return merged


def _tokenize(text: str) -> Counter:
    """Language-agnostic tokenizer: ASCII/numeric tokens + CJK character bigrams."""
    norm = _norm(text).casefold()
    counts: Counter = Counter()
    for tok in _ASCII_TOKEN_RE.findall(norm):
        counts[tok] += 1
    for seg in _CJK_RE.findall(norm):
        if len(seg) == 1:
            counts[seg] += 1
        else:
            for i in range(len(seg) - 1):
                counts[seg[i:i + 2]] += 1
            if len(seg) <= 6:
                counts[seg] += 1
    return counts


class PackageIndex:
    """In-memory package-level index designed to scale cleanly from 10s to 1,000+ records."""

    def __init__(self, groups: dict[str, dict], evidence: dict[str, dict],
                 ocr_rows: list[dict] | None = None,
                 verified_cards: dict[str, dict] | None = None):
        ocr_by_sha: dict[str, list[str]] = {}
        for row in ocr_rows or []:
            if "page" not in row and row.get("text"):
                ocr_by_sha.setdefault(row["source_sha256"], []).append(str(row["text"]))
        ocr_joined = {sha: "\n".join(chunks) for sha, chunks in ocr_by_sha.items()}
        overlays = verified_cards or {}

        self.cards: dict[str, dict] = {}
        self.performances: list[dict] = []
        self.personnel: list[dict] = []
        self.others: list[dict] = []

        for gid, group in groups.items():
            pages = [evidence[eid] for eid in group.get("evidence_ids", []) if eid in evidence]
            cat = group.get("category", "")
            if cat == "performance_contract":
                card = _build_performance_card(group, pages, ocr_joined)
            elif cat in {"personnel_social_security", "personnel"}:
                card = _build_personnel_card(group, pages, ocr_joined)
            else:
                card = _build_general_card(group, pages, ocr_joined)
            if gid in overlays:
                card = _apply_verified_overlay(card, overlays[gid])
            self.cards[gid] = card
            if card["kind"] == "performance":
                self.performances.append(card)
            elif card["kind"] == "personnel":
                self.personnel.append(card)
            else:
                self.others.append(card)

        # Cross-link attested PM names from performance cards to personnel cards
        pm_to_groups: dict[str, list[str]] = {}
        for perf in self.performances:
            for pm in perf.get("pm_names", []):
                pm_to_groups.setdefault(pm, []).append(perf["group_id"])
        for person in self.personnel:
            linked = sorted(set(person.get("pm_performance_groups", [])) | set(pm_to_groups.get(person["person_name"], [])))
            person["pm_performance_groups"] = linked

        # Precompute IDF & document vectors for fast BM25-style ranking across 1,000+ records
        self._perf_docs = self._index_docs(self.performances, self._perf_searchable_text)
        self._pers_docs = self._index_docs(self.personnel, self._pers_searchable_text)

    @staticmethod
    def _perf_searchable_text(card: dict) -> str:
        return " ".join(filter(None, [
            card.get("title"), card.get("title"),  # title weighted 2x
            card.get("scope_summary"), card.get("owner"), card.get("note"),
            " ".join(card.get("pm_names", [])),
        ]))

    @staticmethod
    def _pers_searchable_text(card: dict) -> str:
        return " ".join(filter(None, [
            card.get("person_name"), card.get("title"),
            card.get("historical_role_hint"), card.get("highest_title"), card.get("cp_level"),
            " ".join(card.get("certificates", [])),
        ]))

    @staticmethod
    def _index_docs(cards: list[dict], text_fn):
        tf_list = []
        df: Counter = Counter()
        lengths = []
        for card in cards:
            tf = _tokenize(text_fn(card))
            tf_list.append(tf)
            lengths.append(sum(tf.values()) or 1)
            for term in tf:
                df[term] += 1
        n = len(cards) or 1
        avg_len = sum(lengths) / n
        idf = {term: math.log((n - freq + 0.5) / (freq + 0.5) + 1.0) for term, freq in df.items()}
        return {"tf": tf_list, "len": lengths, "avg_len": avg_len, "idf": idf}

    @staticmethod
    def _bm25_score(query_text: str, raw_text: str, doc_tf: Counter, doc_len: int, avg_len: float, idf: dict[str, float]) -> float:
        q_norm = _norm(query_text).casefold()
        if not q_norm:
            return 0.0
        q_tokens = _tokenize(q_norm)
        k1, b = 1.2, 0.75
        score = 0.0
        for term, qf in q_tokens.items():
            tf = doc_tf.get(term, 0)
            if tf:
                term_idf = idf.get(term, 0.5)
                score += qf * term_idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * doc_len / max(avg_len, 1.0)))
        # Exact whitespace-split phrase match bonus
        raw_compact = re.sub(r"\s+", "", _norm(raw_text).casefold())
        for phrase in q_norm.split():
            if len(phrase) >= 2 and phrase in raw_compact:
                score += 2.5
        return round(score, 4)

    def summary(self) -> dict:
        by_cat = Counter(c["category"] for c in self.cards.values())
        by_status = Counter(c["verification_status"] for c in self.cards.values())
        perf_roles = Counter()
        for p in self.performances:
            for k, v in p["page_roles"].items():
                if v:
                    perf_roles[k] += 1
        pers_with_ss = sum(1 for p in self.personnel if p["has_recent_social_security"])
        pers_with_labor = sum(1 for p in self.personnel if p["has_labor_contract"])
        scope_note = (
            "当前档案库仅含已授权导入的示范子集；若未命中符合本标全部条件的业绩、发票或人员，"
            "请在《待办与风险清单》注明“当前受限于已入库示范资料范围，扩充公司全量业绩与人员库后可自动补配”。"
            if len(self.performances) <= 30 else
            "当前档案库已载入批量规模资料；检索时优先用结构化硬条件筛选并结合原图核验。"
        )
        return {
            "schema_version": CARD_SCHEMA_VERSION,
            "total_groups": len(self.cards),
            "by_category": dict(sorted(by_cat.items())),
            "by_verification_status": dict(sorted(by_status.items())),
            "performances": {
                "total": len(self.performances),
                "with_contract_stamp": perf_roles["has_contract_stamp"],
                "with_invoice": perf_roles["has_invoice"],
                "with_acceptance": perf_roles["has_acceptance"],
                "with_award_notice": perf_roles["has_award_notice"],
            },
            "personnel": {
                "total": len(self.personnel),
                "with_recent_social_security": pers_with_ss,
                "with_labor_contract": pers_with_labor,
            },
            "archive_scope_note": scope_note,
        }

    def search_performances(
        self,
        *,
        query: str = "",
        min_year: int | None = None,
        max_year: int | None = None,
        min_amount_wan: float | None = None,
        require_contract_stamp: bool = False,
        require_invoice: bool = False,
        require_acceptance: bool = False,
        require_award_notice: bool = False,
        only_verified: bool = False,
        offset: int = 0,
        limit: int = 12,
    ) -> dict:
        scored = []
        idx = self._perf_docs
        for i, card in enumerate(self.performances):
            if min_year is not None and (card["sign_year"] is None or card["sign_year"] < min_year):
                continue
            if max_year is not None and (card["sign_year"] is None or card["sign_year"] > max_year):
                continue
            if min_amount_wan is not None and (card["amount_wan"] is None or card["amount_wan"] < min_amount_wan):
                continue
            if require_contract_stamp and not card["page_roles"].get("has_contract_stamp"):
                continue
            if require_invoice and not card["page_roles"].get("has_invoice"):
                continue
            if require_acceptance and not card["page_roles"].get("has_acceptance"):
                continue
            if require_award_notice and not card["page_roles"].get("has_award_notice"):
                continue
            if only_verified and card["verification_status"] != "human_verified":
                continue

            rel = self._bm25_score(
                query, self._perf_searchable_text(card),
                idx["tf"][i], idx["len"][i], idx["avg_len"], idx["idf"],
            )
            if query.strip() and rel <= 0:
                continue
            # Deterministic completeness tie-breaker (does NOT override relevance)
            verified_bonus = 1 if card["verification_status"] == "human_verified" else 0
            stamp_bonus = 1 if card["page_roles"].get("has_contract_stamp") else 0
            year_key = card["sign_year"] or 0
            amount_key = card["amount_wan"] or 0.0
            scored.append(((rel, verified_bonus, stamp_bonus, year_key, amount_key, card["group_id"]), rel, card))

        scored.sort(key=lambda item: item[0], reverse=True)
        total = len(scored)
        window = scored[offset:offset + limit]
        items = [
            {
                "group_id": c["group_id"],
                "title": c["title"],
                "owner": c["owner"],
                "sign_year": c["sign_year"],
                "sign_date": c["sign_date"],
                "amount_wan": c["amount_wan"],
                "scope_summary": c["scope_summary"],
                "page_count": c["page_count"],
                "page_roles": c["page_roles"],
                "page_role_map": c["page_role_map"],
                "pm_names": c["pm_names"],
                "known_gaps": c["known_gaps"],
                "verification_status": c["verification_status"],
                "evidence_ids": c["evidence_ids"],
                "relevance": rel,
            }
            for _, rel, c in window
        ]
        return {
            "items": items,
            "offset": offset,
            "total": total,
            "total_in_archive": len(self.performances),
            "next_offset": offset + limit if offset + limit < total else None,
        }

    def search_personnel(
        self,
        *,
        query: str = "",
        cert_keywords: list[str] | None = None,
        min_title: str | None = None,
        min_cp_level: str | None = None,
        require_social_security: bool = False,
        require_labor_contract: bool = False,
        only_pm_attested: bool = False,
        offset: int = 0,
        limit: int = 12,
    ) -> dict:
        min_title_rank = _TITLE_RANK.get(min_title or "", 0) if min_title else 0
        min_cp_rank = _CP_RANK.get((min_cp_level or "").upper(), 0) if min_cp_level else 0
        req_certs = [_norm(k).casefold() for k in (cert_keywords or []) if _norm(k)]

        scored = []
        idx = self._pers_docs
        for i, card in enumerate(self.personnel):
            if min_title_rank and _TITLE_RANK.get(card["highest_title"] or "", 0) < min_title_rank:
                continue
            if min_cp_rank and _CP_RANK.get(card["cp_level"] or "", 0) < min_cp_rank:
                continue
            if require_social_security and not card["has_recent_social_security"]:
                continue
            if require_labor_contract and not card["has_labor_contract"]:
                continue
            if only_pm_attested and not card["pm_performance_groups"]:
                continue
            if req_certs:
                cert_blob = " ".join(card["certificates"]).casefold() + " " + (card["cp_level"] or "").casefold() + " " + (card["highest_title"] or "").casefold()
                if not all(k in cert_blob for k in req_certs):
                    continue

            rel = self._bm25_score(
                query, self._pers_searchable_text(card),
                idx["tf"][i], idx["len"][i], idx["avg_len"], idx["idf"],
            )
            if query.strip() and rel <= 0:
                continue
            pm_bonus = len(card["pm_performance_groups"])
            cp_rank = _CP_RANK.get(card["cp_level"] or "", 0)
            t_rank = _TITLE_RANK.get(card["highest_title"] or "", 0)
            scored.append(((rel, pm_bonus, cp_rank, t_rank, card["group_id"]), rel, card))

        scored.sort(key=lambda item: item[0], reverse=True)
        total = len(scored)
        window = scored[offset:offset + limit]
        items = [
            {
                "group_id": c["group_id"],
                "person_name": c["person_name"],
                "historical_role_hint": c["historical_role_hint"],
                "certificates": c["certificates"],
                "highest_title": c["highest_title"],
                "cp_level": c["cp_level"],
                "has_labor_contract": c["has_labor_contract"],
                "has_recent_social_security": c["has_recent_social_security"],
                "pm_performance_groups": c["pm_performance_groups"],
                "known_gaps": c["known_gaps"],
                "verification_status": c["verification_status"],
                "evidence_ids": c["evidence_ids"],
                "relevance": rel,
            }
            for _, rel, c in window
        ]
        return {
            "items": items,
            "offset": offset,
            "total": total,
            "total_in_archive": len(self.personnel),
            "next_offset": offset + limit if offset + limit < total else None,
        }
