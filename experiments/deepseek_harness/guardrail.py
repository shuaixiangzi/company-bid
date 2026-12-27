"""Zero-cost deterministic semi-finished business guardrail for draft_publish."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import unicodedata


GUARDRAIL_VERSION = "semi-finished-guardrail.v13"

# Structural, rendering, evidence-integrity, and explicit unauthorized final claims/overreach
# hard-block publication. Ordinary navigation/semantic heuristics remain soft_high_risk
# (P0-pinned in degraded delivery) or soft_warning.
STRUCTURAL_HARD_RULES = frozenset({
    "tender_source_unavailable",
    "unknown_evidence",
    "docx_source_table_invalid",
    "pdf_source_table_invalid",
    "docx_source_section_invalid",
    "toc_required",
    "dangling_pageref",
    "duplicate_anchor",
    "unfilled_template_key",
})

SOFT_HIGH_RISK_RULES = frozenset({
    "unmatched_p0_todo_anchor",
    "missing_native_docx_response_form",
    "native_response_form_replaced",
    "missing_issued_form_signature",
    "missing_official_xlsx_commercial_term",
    "prescribed_response_order",
    "prescribed_response_number_mismatch",
    "archive_credential_falsely_reported_missing",
    "tech_l1_missing_spec_response_table",
    "tech_l1_unverified_full_compliance",
    "missing_p0_in_checklist",
    # Downgraded from hard: still surfaced on 1st publish & pinned as P0 high-risk in degraded delivery.
    "missing_mandatory_fixed_amount",
    # Explicit unauthorized claims/overreach (qualification, scores, identity, delivery
    # commitments, quotes, current credit) are intentionally NOT listed here: they are
    # non-degradable hard blocks.
})
SOFT_WARNING_RULES = frozenset({
    "missing_evaluation_index_table",
    "review_navigation",
    "nonstandard_todo_marker",
    "todo_clearance_notice",
    "cover_handling_note",
    "stale_field_refresh_note",
    "bid_internal_meta_leakage",
    "duplicate_paste_box_grid",
    "empty_shell_mandatory_self_draft",
    "template_parenthesis_truncation",
    "performance_sequence_mismatch",
    "performance_attachment_order",
    "missing_gap_in_checklist",
    "unread_ocr_page_missing_in_checklist",
    "checklist_bloated",
    "empty_checklist",
    "continuation_chapter_h1",
    "tech_l1_empty_placeholder",
    # Downgraded from hard: regex-inferred semantic checks should advise rather than abort delivery.
    "cover_date_filled",
    "checklist_vs_bid_clause_contradiction",
    "unilateral_conflict_resolution",
    "unverified_credit_form_pending",
    "unverified_submission_completion",
})

VALID_WRITE_SCOPES = ("business_only", "business_plus_tech_l1")


def resolve_write_scope(raw: str | None = None) -> str:
    """Normalize the semi-finished write scope; unknown or empty values fall back safely."""
    if raw is None:
        raw = os.environ.get("DSH_BID_WRITE_SCOPE", "business_only")
    value = raw.strip() if isinstance(raw, str) else ""
    return value if value in VALID_WRITE_SCOPES else "business_only"


def rule_tier(rule: str | None) -> str:
    """Classify a guardrail rule into hard, soft_high_risk, or soft_warning (fail-closed)."""
    if rule in SOFT_HIGH_RISK_RULES:
        return "soft_high_risk"
    if rule in SOFT_WARNING_RULES:
        return "soft_warning"
    return "hard"


def summarize_tiers(findings: list[dict]) -> dict:
    """Group findings by tier and report whether degraded semi-finished publish is permitted."""
    buckets = {"hard": [], "soft_high_risk": [], "soft_warning": []}
    for item in findings:
        buckets[rule_tier(item.get("rule"))].append(item)
    counts = {key: len(value) for key, value in buckets.items()}
    return {
        **buckets,
        "counts": counts,
        "degradable": counts["hard"] == 0 and bool(findings),
    }


def findings_signature(findings: list[dict]) -> str:
    """Stable digest of unresolved findings for stagnation detection."""
    rows = sorted(
        [
            str(item.get("rule") or ""),
            str(item.get("doc") or ""),
            str(item.get("key") or ""),
            str(item.get("location") or ""),
            str(item.get("dimension") or ""),
            str(item.get("matched") or ""),
        ]
        for item in findings
    )
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()

_REF_RE = re.compile(r"\[\[page:([A-Za-z][A-Za-z0-9_]{0,38})\]\]")
_LINK_RE = re.compile(r"\[\[link:([A-Za-z][A-Za-z0-9_]{0,38})\|(?P<label>[^\[\]\r\n]+)\]\]")
TODO_MARKER_RE = re.compile(
    r"【待办-(?P<priority>P[0-3])(?:(?:-(?P<anchor_with_body>#\d{1,3}))?[：:](?=[^【】]*[^\s【】])[^【】]{1,400}|-(?P<anchor>#\d{1,3}))】"
)
TODO_CLEAR_NOTICE = "定稿前请在《投标文件》中 Ctrl+F 搜索 【待办-P 并逐项处理清理至 0 处（正文已自动红字黄底高亮）"
_TODO_SEARCH_LITERAL = re.compile(
    r"(?:Ctrl\s*\+\s*F\s*|搜索\s*|检索\s*|查找\s*)[“\"「']?\s*【待办-P[”\"」']?(?=\s|并|标签|标记|应|清零|逐项|[，。；,.;]|$)",
    re.I,
)
_MANUAL_TAG = re.compile(
    r"【(?:待(?:办|报价|补|填|编|定|核|签|决策|确认|经办|采购人|澄清)|技术正文待编|可选补充"
    r"|经办(?:提示|核对|据实|确认)|有\s*[/／]\s*无)[^【】]*(?:】|(?=【|$))"
)


_TODO_LEVEL_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9])P(?P<priority>[0-3])\s*(?:[-－—–]\s*#?|#)\s*(?P<number>\d{1,3})(?!\d)",
    re.I,
)
_TODO_BARE_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9#])#\s*(?P<number>\d{1,3})(?!\d)")
_TODO_SEQ_HEADER_TOKENS = frozenset({"#", "序", "序号", "编号", "条号", "项号", "no", "no."})


def _todo_level_numbers(text: str) -> tuple[set[tuple[str, int]], set[int]]:
    """Return exact (priority, number) references plus unqualified #N anchors."""
    normalized = _norm(text)
    explicit: set[tuple[str, int]] = set()
    spans: list[tuple[int, int]] = []
    for match in _TODO_LEVEL_NUMBER_RE.finditer(normalized):
        explicit.add((f"P{match['priority']}", int(match["number"])))
        spans.append(match.span())
    generic: set[int] = set()
    for match in _TODO_BARE_NUMBER_RE.finditer(normalized):
        if any(start <= match.start() < end for start, end in spans):
            continue
        generic.add(int(match["number"]))
    return explicit, generic


_TODO_CLAUSE_SEPARATORS = "\n\r。；;！？!?"
_EXPLANATION_SCAFFOLD_RE = re.compile(
    r"(?:表下说明|说明|备注|注意|注|待办|事项|如下|以下|详见|参见|见|对应|编号|序号|清单|附表|(?i:P[0-3](?!\d)))"
)
_EXPLANATION_PUNCT_RE = re.compile(
    r"[\s\u3000()（）\[\]【】{}｛｝<>《》#\-—–_=~·.,，。;；:：、/\\|！？!?\"'“”‘’]+"
)


def _segment_has_todo_explanation(segment: str) -> bool:
    cleaned = _TODO_LEVEL_NUMBER_RE.sub(" ", segment)
    cleaned = _TODO_BARE_NUMBER_RE.sub(" ", cleaned)
    cleaned = _EXPLANATION_SCAFFOLD_RE.sub(" ", cleaned)
    cleaned = _EXPLANATION_PUNCT_RE.sub("", cleaned)
    return bool(cleaned)


def _todo_explanation_after(text: str, end: int, stops: list[int]) -> bool:
    limit = len(text)
    for pos in stops:
        if pos >= end:
            limit = min(limit, pos)
            break
    for char in _TODO_CLAUSE_SEPARATORS:
        pos = text.find(char, end)
        if pos != -1:
            limit = min(limit, pos)
    return _segment_has_todo_explanation(text[end:max(end, limit)])


def _explained_todo_level_numbers(text: str):
    """Return explicit/generic todo references that carry an actual explanation."""
    normalized = _norm(text)
    explicit_matches = list(_TODO_LEVEL_NUMBER_RE.finditer(normalized))
    generic_matches = list(_TODO_BARE_NUMBER_RE.finditer(normalized))
    explicit_spans = [match.span() for match in explicit_matches]
    marker_spans = [(marker.start(), marker.end(), marker["priority"])
                    for marker in TODO_MARKER_RE.finditer(normalized)]
    stops = sorted([match.start() for match in explicit_matches] + [match.start() for match in generic_matches])
    explicit: set[tuple[str, int]] = set()
    for match in explicit_matches:
        if _todo_explanation_after(normalized, match.end(), stops):
            explicit.add((f"P{match['priority']}", int(match["number"])))
    generic_any: set[int] = set()
    generic_by_priority: set[tuple[str, int]] = set()
    for match in generic_matches:
        if any(start <= match.start() < end for start, end in explicit_spans):
            continue
        number = int(match["number"])
        marker = next((span for span in marker_spans
                       if span[0] <= match.start() < span[1]), None)
        if marker is not None:
            start, end, priority = marker
            if _segment_has_todo_explanation(normalized[start:end]):
                generic_by_priority.add((priority, number))
        elif _todo_explanation_after(normalized, match.end(), stops):
            generic_any.add(number)
    return explicit, generic_any, generic_by_priority


def _issue_table_level_numbers(docs) -> set[tuple[str, int]]:
    """Collect checklist table row numbers scoped by the current P0-P3 section."""
    entries: set[tuple[str, int]] = set()
    for _key, blocks in docs.get("issues", []):
        current: str | None = None
        current_level = 0
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in {"heading", "title"}:
                text = _norm(block.get("text"))
                match = re.search(r"(?<![A-Za-z0-9])P([0-3])(?![A-Za-z0-9])", text)
                level = block.get("level", 1)
                level = level if isinstance(level, int) else 1
                if match and len(text) < 80:
                    current = f"P{match[1]}"
                    current_level = level
                elif current is not None and level > current_level:
                    continue
                else:
                    current = None
                    current_level = 0
                continue
            if kind != "table" or current is None:
                continue
            rows = block.get("rows") or []
            if len(rows) < 2:
                continue
            headers = [_norm(str(c) if c is not None else "") for c in rows[0]]
            seq_idx = next((idx for idx, header in enumerate(headers)
                            if header.strip().lower() in _TODO_SEQ_HEADER_TOKENS
                            or header.strip().startswith(("序号", "编号"))), None)
            if seq_idx is None:
                continue
            for row in rows[1:]:
                cells = [_norm(str(c) if c is not None else "").strip() for c in row]
                if seq_idx >= len(cells) or not any(cells):
                    continue
                if not _segment_has_todo_explanation(
                        " ".join(cell for idx, cell in enumerate(cells) if idx != seq_idx)):
                    continue
                code = cells[seq_idx]
                explicit_match = _TODO_LEVEL_NUMBER_RE.fullmatch(code)
                if explicit_match:
                    entries.add((f"P{explicit_match['priority']}", int(explicit_match["number"])))
                    continue
                digits_match = re.fullmatch(r"#?\s*(\d{1,3})[.、)）]?", code)
                if digits_match:
                    entries.add((current, int(digits_match[1])))
    return entries


def _todo_anchor_number(anchor: str) -> int | None:
    match = re.fullmatch(r"#?(\d{1,3})", anchor.strip())
    return int(match[1]) if match else None


def _check_todo_markers(docs, findings):
    counts = dict.fromkeys(("P0", "P1", "P2", "P3"), 0)
    chapter_anchors: dict[str, list[tuple[str, str]]] = {}
    chapter_non_cell_text: dict[str, list[str]] = {}
    for doc, key, loc, raw, ctx in _iter_doc_texts(docs):
        if doc not in {"bid", "issues"}:
            continue
        raw_clean = _TODO_SEARCH_LITERAL.sub("", raw)
        if doc == "bid" and ctx.get("type") not in {"table_cell", "source_fill"}:
            chapter_non_cell_text.setdefault(key, []).append(raw_clean)
        for tag in _MANUAL_TAG.finditer(raw_clean):
            if valid := TODO_MARKER_RE.fullmatch(tag[0]):
                if doc == "bid":
                    counts[valid["priority"]] += 1
                    if valid.group("anchor"):
                        chapter_anchors.setdefault(key, []).append((valid["priority"], valid.group("anchor")))
                    # anchor_with_body (e.g. 【待办-P1-#1：说明】) carries its explanation inline.
            else:
                findings.append({"doc": doc, "key": key, "location": loc, "rule": "nonstandard_todo_marker",
                                 "matched": tag[0], "issue": f"人工处理标签 {tag[0]} 缺少规范优先级或事项。",
                                 "action": "改用【待办-P0：事项】至【待办-P3：事项】（表格窄格可用【待办-P1-#1】并在表下注明 #1 说明）。"})
    issues = docs.get("issues", [])
    issue_texts = [text for _, _, _, text, _ in _iter_doc_texts({"issues": issues})]
    notice = " ".join(issue_texts)
    issues_explicit, _issues_generic_any, issues_generic_by = _explained_todo_level_numbers("\n".join(issue_texts))
    issues_table_entries = _issue_table_level_numbers(docs)
    for key, anchors_used in chapter_anchors.items():
        chapter_explicit, chapter_generic, chapter_generic_by = _explained_todo_level_numbers(
            "\n".join(chapter_non_cell_text.get(key, [])))
        for priority, anc in sorted(set(anchors_used), key=lambda item: (item[0], _todo_anchor_number(item[1]) or 0, item[1])):
            number = _todo_anchor_number(anc)
            if number is None:
                continue
            matched = (
                (priority, number) in chapter_explicit
                or (priority, number) in issues_explicit
                or (priority, number) in issues_table_entries
                or number in chapter_generic
                or (priority, number) in chapter_generic_by
                or (priority, number) in issues_generic_by
            )
            if not matched:
                label = f"{priority}-{anc}"
                findings.append({
                    "doc": "bid", "key": key, "location": "table_footer",
                    "rule": "unmatched_p0_todo_anchor" if priority == "P0" else "nonstandard_todo_marker",
                    "matched": anc,
                    "issue": f"表格中使用了短待办锚号 {anc}（{label}），但表下说明、正文带说明待办或待办清单中均未找到 {label} 对应的具体事项说明。",
                    "action": f"在表格紧下方补充包含 {anc} 的【待办-P…：{anc} 具体核填要求】说明段，并在《待办与风险清单》{priority} 清单中写入对应编号事项。",
                })
    wording = re.sub(r"\s+", "", _norm(notice)).casefold()
    if not all(term in wording for term in ("【待办-p", "ctrl+f", "清理至0处")):
        findings.append({"doc": "issues", "key": issues[0][0] if issues else "issues", "location": "document",
                         "rule": "todo_clearance_notice", "issue": "清单缺少投标文件定稿前的待办清零提示。",
                         "action": TODO_CLEAR_NOTICE})
    return counts


_SEQ_HEAD_RE = re.compile(r"^\s*序号\s*(\d+)\s*[：:.\-、]?\s*$")
_ATTACHMENT_SEQ_RE = re.compile(r"序号\s*:?\s*(\d{1,8})(?!\d|\s*[.、,~～—–－至到-]\s*\d)")
_PERFORMANCE_TITLE_RE = re.compile(r"业绩|类似项目(?:合同|证明|原件)")
_ATTACHMENT_PARAGRAPH_TITLE_RE = re.compile(r"^(?:(?:业绩(?:原件|证明(?:材料)?)?|类似项目(?:合同|证明|原件))[\s:(·-]*)?序号")
_TEMPLATE_FIELD_RE = re.compile(
    r"(?:投标人|响应人|供应商|报价人|法定代表人|代理人|授权代表|联系人|项目编号|招标编号|"
    r"项目名称|单位名称|地址|电话|日期|授权委托书|签字|签名|签章|盖章|公章)$"
)
_SIGNATURE_TERM = r"(?:签字|签名|签章|盖章|(?:加盖)?(?:本单位|单位|企业|电子)?公章)"
_TEMPLATE_PAREN_TERM_RE = re.compile(
    rf"(?:{_SIGNATURE_TERM}(?:\s*(?:或|并|及|/|、)\s*{_SIGNATURE_TERM})?"
    r"(?:处|栏|位)?|大写|小写|必填|选填|如适用)(?:\s*:\s*[_—-]*)?$"
)
_TEMPLATE_SIGN_END_RE = re.compile(rf"{_SIGNATURE_TERM}(?:处|栏|位)?$")
_NEGATION_PREFIX_RE = re.compile(
    r"(?:尚不|暂不|并不|未|未能|不能|无法|不可|不得|切勿|严禁|禁止|是否|能否|有待|须经|待经办|待核|若|如|假定|假设|否则|尚不足以|暂不足以)"
)
_QUAL_CLAUSE_BREAK = re.compile(r"[，,。；;!?！？\n]")
_QUAL_REVIEW_ISSUE = "请仅列证书主体、等级、编号、有效期及对应招标口径，是否满足资格条件交经办和评审小组核定。"

# High-risk overreach patterns (business semi-finished contract)
_OVERREACH_QUAL_PATTERNS = (
    (re.compile(r"满足[（(]远超[）)]"), "禁止使用“满足（远超）”等未证实的资格结论，请改写为候选清单与待核状态。"),
    (re.compile(r"远超.{0,12}(?:资格|评分|满分|要求)"), "禁止宣称材料“远超资格/满分要求”，请仅列候选与原件缺口。"),
    (re.compile(r"(?:硬性条件|资格条件|业绩要求|资格要求|项目经理资格).{0,10}(?:已稳固满足|已完全满足|均已满足)"),
     "禁止总括宣称资格/硬性条件已稳固或完全满足，请逐项区分已核基本事实与待补项。"),
    (re.compile(r"(?:^|[，。；：、\s])(?:已|可)?满足[“\"「]?至少\s*\d+\s*[个项].{0,10}资格"),
     "禁止在未完成原件逐项核验前宣称满足业绩资格门槛，请标明候选套包、缺页状态并留待经办核验。"),
    (re.compile(r"(?:属于?|系|构成)[^，,。；;!?！？\n]{0,16}?(?<!不)(?P<claim>满足)"
                r"[^，,。；;!?！？\n]{0,8}?(?:其中一项|一项|资格|资质|条件|要求|门槛)"),
     _QUAL_REVIEW_ISSUE),
    (re.compile(r"(?<!不)(?P<claim>(?:已经?|可|均|即)?满足)"
                r"(?:本标(?:段)?|本项目|本项|该项目|该标(?:段)?|该项|该条件|"
                r"该[“”‘’\"'「」]?或[“”‘’\"'「」]?关系|(?:本|该)?采购(?:文件|公告)?)(?:的)?"
                r"(?:要求的?|规定的?)?(?:资格|资质|条件|门槛|其中一项|一项)"),
     _QUAL_REVIEW_ISSUE),
    (re.compile(r"(?:我司|我方|本公司|本企业|本单位|供应商|投标人|响应人|"
                r"(?:项目负责人|项目经理|技术负责人|安全负责人|拟派人员|人员)(?:[\u4e00-\u9fff·]{2,4})?|"
                r"(?:上述|该|本|资质|资格|职称|执业资格|安全生产)?证书)\s*[:：]?\s*"
                r"(?<!应)(?P<claim>(?:已经?|可|均|即)?满足)(?:本标(?:段)?|本项目|该项目|采购(?:文件|公告)?)(?:的)?要求"),
     _QUAL_REVIEW_ISSUE),
)

_OVERREACH_SCORE_PATTERNS = (
    (re.compile(r"(?:现有|已附|本册|上述|这批|该)\s*\d+\s*[项个套组份].{0,14}(?:足以满足|足够|可拿满|稳拿).{0,10}满分"),
     "禁止宣称现有候选数量“已足以满足满分”，请改为列明招标满分口径与各候选当前缺页，交经办核算。"),
    (re.compile(r"(?:稳妥(?:可得|计|拿|得)?|预计(?:可得|可获|得|支撑)?|可(?:自主)?支撑|已支撑)\s*(?:约\s*)?(?!0(?:\.0+)?\s*分)\d+(?:\.\d+)?\s*分"),
     "半成品禁止预估或宣称“稳妥可得/预计/可支撑 X 分”，请保留招标分值规则并将本公司得分留待经办核算。"),
    (re.compile(r"(?:商务部分|技术部分|人员资质|企业业绩).{0,24}(?:合计|约)\s*(?!0(?:\.0+)?\s*分)\d+(?:\.\d+)?\s*分.{0,12}(?:可由现有材料支撑|可支撑|稳妥)"),
     "禁止汇总宣称“合计/约 X 分可由现有材料支撑”，请改为列出缺口（如社保/盖章/签章页/发票）并留待核算。"),
)

_SELF_SCORE_COL_RE = re.compile(r"自评|自我评分|预估(?:得分|分)?|拟得分|预计得分")
_PENDING_SCORE_CELL_RE = re.compile(
    TODO_MARKER_RE.pattern + r"|待核算|待经办|待定|待决策|待补|待编|待报价|待确认|待评委|不预估|不计分|暂不计|暂缓|留空|0\s*分?[（(]待|^\s*[-—/]*\s*$"
)
_BARE_SCORE_CLAIM_RE = re.compile(
    r"^\s*(?:(?:自评|自我评分|预估得分|预估|拟得分|拟得|预计得分|得分|评分|分值|合计)\s*[:：]?\s*)?"
    r"\d+(?:\.\d+)?\s*(?:分)?\s*(?:[（(](?:满分|上限|待核实|目标)[^）)]*[）)])?\s*$"
    r"|(?:约|预计|稳妥)\s*\d+(?:\.\d+)?\s*分"
    r"|\d+\s*分目标"
    r"|^\s*已承诺\s*$"
)

_QUAL_STATUS_COL_RE = re.compile(r"^(?:状态|结论|自检结论|核验结论|满足性)$")
_QUAL_SENSITIVE_ROW_RE = re.compile(r"业绩|项目经理|负责人|财务|审计|信誉|信用中国|信用记录|失信|严重违法|截图|授权|制造|代理|承诺|保证金|社保|劳动合同|检测报告")
_BARE_QUAL_PASS_RE = re.compile(r"^\s*(?:满足|已具备|合格|完全满足|已满足|已声明|已承诺|符合)\s*(?:[（(][^待核补签]*[）)])?\s*$")

_UNILATERAL_MANUFACTURER_RE = re.compile(r"(?:拟以|作为)制造商身份响应")
_SIMULTANEOUS_SATISFY_RE = re.compile(r"(?:两项|两者)同时满足|按[“\"「][^”\"」]{2,30}[”\"」]同时满足两者")
_FIRST_BATCH_COMMIT_RE = re.compile(
    r"(?:保证并承诺|完全响应|本册按|交付|交货|签订之日起).{0,24}(?:首批|余批).{0,16}\d+\s*[周天日]"
    r"|\d+\s*[周天日]\s*[（(]\s*(?:首批|余批)"
    r"|(?:首批|余批)\s*(?:\d+\s*[路台套批个项])?\s*\d+\s*[周天日]"
)
_NOTICE_DEADLINE_RE = re.compile(r"通知后\s*(\d+)\s*([周天日])内?")

_COVER_PREFIX = r"(?:(?:投标|响应)文件)?封面"
_COVER_DATE_PURPOSE = rf"{_COVER_PREFIX}|(?:投标|响应)(?:文件(?:递交|提交)?)?|递交|提交"
_SIGNING_DATE_PURPOSE = rf"(?:{_COVER_PREFIX})?(?:签署|签字|签章|盖章|落款)"
_DATE_LABEL_RE = re.compile(
    rf"(?:(?P<cover>{_COVER_DATE_PURPOSE})|(?P<signing>{_SIGNING_DATE_PURPOSE}))?"
    r"(?:日期|时间)(?P<annotation>\([^)]*\))?[:：]?"
)
_COVER_DATE_RE = re.compile(
    r"(?P<year>[0-9]{4}|[〇○零一二三四五六七八九]{4})"
    r"(?:年(?P<cn_month>0?[1-9]|1[0-2]|十[一二]?|[一二三四五六七八九])月"
    r"(?:(?P<cn_day>[0-9]{1,2}|[二三]?十[一二三四五六七八九]?|[一二三四五六七八九])[日号])?"
    r"|(?P<sep>[-/.])(?P<month>0?[1-9]|1[0-2])"
    r"(?:(?P=sep)(?P<day>[12][0-9]|3[01]|0?[1-9]))?(?![0-9]|[./-][0-9]))"
)
_DATE_SLOT_END_RE = re.compile(r"(?:[_—\-]*日)?(?:\([^()]*\)|【[^【】]*】)?[)】\]]?[。.;]?$")
_DATE_DECISION_PREFIX_RE = re.compile(r"(?:本次|本项目)?(?:已确认|确认|确定|同意)?(?:本次|本项目)?")
_DATE_DECISION_VALUE_RE = re.compile(r"(?:确定为|定为|填写为?|填为|为|是|=)?")
_CHINESE_DATE_DIGITS = str.maketrans("〇○零一二三四五六七八九", "000123456789")

_FIXED_FEE_TERM_RE = re.compile(
    r"(?:暂估(?:价|项|费|金额|款)?|暂列(?:金额|费|项)?|不可竞争(?:费|费用|项目)?|"
    r"安全文明施工费|安全生产费|临时占地|临占|青苗补偿|指定金额|固定费用)"
)

_TEMPLATE_KEY = re.compile(r"(?<![A-Za-z0-9_-])input\d+(?![A-Za-z0-9_-])", re.IGNORECASE)
_FIELD_REFRESH_NOTE = re.compile(
    r"(?:右键|手动|请)[^。；;\n]{0,16}?(?:更新|刷新)\s*(?:整个|全部)?\s*(?:目录|域|页码)"
    r"|(?:在\s*)?(?:WPS|Word)\s*中\s*(?:手动)?(?:刷新|更新)\s*(?:整个|全部)?\s*(?:目录|域|页码)"
    r"|(?:按(?:下)?|使用)\s*F9(?![0-9])"
    r"|(?:目录|域|页码)\s*(?:待|须|需)\s*(?:手动)?\s*(?:更新|刷新)", re.IGNORECASE,
)
_BID_INTERNAL_TECH_RE = re.compile(
    r"(?:DOCX|Word)\s*(?:第\s*\d+\s*块|块\s*\d+)"
    r"|\b(?:bid_company_\w+|bid_tender_\w+|bid_sources_list|draft_write|draft_edit|draft_publish|draft_status"
    r"|source_table|issued_form|fillable_slots|page_count|with_invoice|core_credentials|tender-[0-9a-f]{8,})\b",
    re.IGNORECASE,
)
_BID_XLSX_COORD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:Sheet\d+|[\u4e00-\u9fff]{1,12})!\$?[A-Z]{1,3}\d{1,4}(?![A-Za-z0-9_])"
)
_BID_META_PREFIX_RE = re.compile(
    r"^【(?:依据|编制依据|编制说明|适用说明|核对说明|填报提示|经办提示|经办说明|内部说明|来源|来源依据|说明|备注)(?:[，,、:：\s][^【】]{0,36})?】"
    r"|^(?:编制依据|编制说明|核对说明|填报提示|经办提示|内部说明|可供引用的原件信息|拟引用承诺)(?:[（(][^）)]{0,36}[）)])?\s*[：:]"
    r"|^依据\s*[：:]\s*(?:采购文件|招标文件|比选文件|询比文件|谈判文件|需求一览表|技术规范书)"
)
_BID_UNMARKED_META_PROSE_RE = re.compile(
    r"本(?:文件|稿|表|索引|项)(?:仅作编制说明|不作结论|未作结论|不做结论|不作判定|未代算(?:任何)?自评分|不作得分预估|不自评)"
    r"|原件参考格式\s*[（(]原文转录"
    r"|本目录为\s*Word\s*自动目录域"
    r"|与[《<]待办与风险清单[》>]P[0-3]\s*一一对应"
)
_BID_TODO_BLACK_TAIL_RE = re.compile(
    r"】\s*——\s*[^【】\n]{4,120}?(?:本稿|库内|请经办|请采购人|待办清单|未约定|口径差异|存在差异|按原件|不自写)"
)
_COVER_REMINDER = re.compile(
    r"(?:请|交由|须由|需由)\s*(?:经办|编制人员)|经办(?:人)?(?:核[查对签实]|填写|补齐|确认|提醒|提示)"
    r"|(?:定稿|封标|出稿|发文|提交)前(?:再)?(?:请|核[查对实]|检查|填写|补齐|删除|更新)"
    r"|(?:待经办|待核|待补|待签|待填)|(?:内部|编制|经办|操作|排版|填写)(?:提示|备注|说明)\s*[:：]"
)
_TENDER_FILE = r"(?:本(?:次|项目))?(?:招标|采购|询比|比选|谈判)文件(?:电子版)?"
_CA_CERTIFICATE = r"(?:CA(?:数字)?(?:证书|电子钥匙)?(?![A-Za-z])|数字证书)"
_SUBMISSION_OPERATIONS = (
    ("tender_download", r"(?:获取|下载|取得|领取|购领)", _TENDER_FILE, "确认已下载招标文件"),
    ("ca_issue", r"(?:办(?:理|妥)?|申领|取得|开通)", _CA_CERTIFICATE, "确认已办理 CA 数字证书"),
    ("ca_activation", "激活", _CA_CERTIFICATE, "确认已激活 CA 数字证书"),
    ("platform_signup", r"(?:办理|完成)", r"(?:本项目)?(?:交易|电子招投标|采购)?平台(?:投标)?报名", "确认已完成平台报名"),
    ("tender_fee", r"(?:缴纳|缴付|交纳|支付|交付)", r"(?:本项目)?(?:标书费|招标文件(?:工本)?费|采购文件(?:工本)?费)", "确认已缴纳标书费"),
)
_COMPLETION = r"(?:已(?:经)?(?:成功|正式)?(?:完成)?|完成了)(?:于[^，。；;\n]{1,45}?(?:期间|当日|前))?(?:按[^，。；;\n]{0,10}?要求)?"
_COMPLETION_TESTS = {
    step: (re.compile(rf"(?:{_COMPLETION}(?:{verb}(?:了)?{obj}|{obj}{verb})|{obj}[:：]?{_COMPLETION}{verb}"
                      rf"|(?:{verb}(?:了)?{obj}|{obj}{verb})[:：]?(?:已完成|已办妥|已办结))", re.IGNORECASE),
           re.compile(rf"^(?:同时)?{verb}(?:了)?{obj}", re.IGNORECASE), action)
    for step, verb, obj, action in _SUBMISSION_OPERATIONS
}
_COMPLETION_NONFACT = re.compile(r"未|尚待|待(?:核|确认|检查|经办|办)|是否|能否|如果|若|如需|如已|如未|(?<!申)请|须|需要")
_COMPLETION_CONDITION = re.compile(r"^(?:的(?:投标人|响应人|供应商|申请人|单位)|后(?:方可|才能|再|须)|吗)")
_COMPLETION_CHAIN = re.compile(r"并(?:且)?|以及|、")
_VETO_MANDATORY_RE = re.compile(
    r"(?:否决|废标|无效响应|无效投标|不得修改|不得更改|不得调整|不得变动|不得遗漏|"
    r"不按(?:此|规定|上述|要求)?(?:金额|数额|标准)?(?:填报|计入|报价)|必须(?:按|计入|包含))"
)
_CONTROL_PRICE_PREFIX_RE = re.compile(r"(?:最高(?:投标|响应)?限价|采购控制价|招标控制价|控制价|限价|预算金额|概算)\s*[:：为是]?\s*$")
_AMOUNT_TOKEN_RE = re.compile(
    r"(?<!\d)(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,4})?|\d{3,}(?:\.\d{1,4})?)\s*(?P<unit>万元|元)?"
)
_EXPLICIT_CURRENCY_RE = re.compile(
    r"(?<!\d)(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,4})?|\d+(?:\.\d{1,4})?)\s*(?P<unit>万元|元)"
)


def _norm(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _compact(text: str | None) -> str:
    return re.sub(r"[\s《》〈〉「」『』“”\"'（）()【】\[\]、，。；：:.,\-_/]+", "", _norm(text)).casefold()


def _date_value(match: re.Match) -> tuple[int, int, int | None]:
    def number(value: str) -> int:
        tens, separator, ones = value.translate(_CHINESE_DATE_DIGITS).partition("十")
        if separator:
            return 10 * int(tens or "1") + int(ones or "0")
        return int(tens)

    day = match["cn_day"] or match["day"]
    return number(match["year"]), number(match["cn_month"] or match["month"]), number(day) if day else None


def _authorized_cover_dates(authorizations) -> set[tuple[str, tuple[int, int, int | None]]]:
    """Recognize affirmative, date-specific decisions without borrowing unrelated dates."""
    approved = set()
    for authorization in authorizations:
        clauses = re.split(r"[\n，,。；;]", _norm(authorization.get("statement")))
        for clause in clauses:
            clause = re.sub(r"\s+", "", clause)
            prefix = _DATE_DECISION_PREFIX_RE.match(clause)
            label = _DATE_LABEL_RE.match(clause, prefix.end())
            if not label or label["annotation"] or not (label["cover"] or label["signing"]):
                continue
            value_prefix = _DATE_DECISION_VALUE_RE.match(clause, label.end())
            value = _COVER_DATE_RE.match(clause, value_prefix.end())
            if not value or clause[value.end():] not in ("", "."):
                continue
            purpose = "signing" if label["signing"] else "cover"
            year, month, day = _date_value(value)
            approved.add((purpose, (year, month, day)))
            approved.add((purpose, (year, month, None)))
    return approved


def _cover_date_label(text: str | None) -> re.Match | None:
    return _DATE_LABEL_RE.fullmatch(re.sub(r"\s+", "", _norm(text)))


def _table_date_label(ctx: dict, loaded_knowledge) -> re.Match | None:
    col = ctx["col_index"] - 1
    if ctx["type"] == "table_cell":
        row, headers = ctx["row"], ctx["headers"]
        original = ""
    else:
        if loaded_knowledge is None:
            return None
        block = ctx["block"]
        effective = _effective_source_table(loaded_knowledge, block)
        if effective is None:
            return None
        rows = effective["rows"]
        row_index = ctx["row_index"] - 1
        if not (0 <= row_index < len(rows) and 0 <= col < len(rows[row_index])):
            return None
        row, headers = list(rows[row_index]), rows[0]
        original = effective["original"][row_index][col]
    left = next((cell for cell in reversed(row[:col]) if _norm(cell)), "")
    header = headers[col] if ctx["row_index"] > 1 and col < len(headers) else ""
    return _cover_date_label(original) or _cover_date_label(left) or _cover_date_label(header)


def _check_cover_dates(docs: dict, loaded_knowledge, authorizations, findings: list[dict]):
    cover = [(key, blocks) for key, blocks in docs.get("bid", []) if key == "cover"]
    if not cover:
        return
    approved = _authorized_cover_dates(authorizations)
    for doc, key, loc, text, ctx in _iter_doc_texts({"bid": cover}):
        prior_label = None
        for line in _norm(text).splitlines():
            line = re.sub(r"\s+", "", line)
            label = _DATE_LABEL_RE.match(line)
            if label and label["annotation"] and _COVER_DATE_RE.match(label["annotation"][1:]):
                candidate = label["annotation"]
            else:
                candidate = line[label.end():] if label else line
            candidate = candidate.lstrip("([【")
            date = _COVER_DATE_RE.match(candidate)
            if not date or (not label and not _DATE_SLOT_END_RE.fullmatch(candidate[date.end():])):
                prior_label = _cover_date_label(line)
                continue
            slot = label or prior_label
            if not slot and ctx["type"] in {"table_cell", "source_fill"}:
                slot = _table_date_label(ctx, loaded_knowledge)
            purpose = "signing" if slot and slot["signing"] else "cover"
            if (purpose, _date_value(date)) not in approved:
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "cover_date_filled",
                    "matched": date.group(0),
                    "issue": "封面日期需要对应本次项目的明确日期决定。",
                    "action": "使用经办确认的日期，或保留日期空槽并在《待办与风险清单》列核签事项。",
                })
                break
            prior_label = None


def _has_negation_before(text: str, start: int) -> bool:
    window = text[max(0, start - 16):start]
    return bool(_NEGATION_PREFIX_RE.search(window))


def _original_source_text(ctx: dict) -> str:
    value = ctx.get("source_original")
    return _norm(value) if isinstance(value, str) and value.strip() else ""


def _match_is_original(matched: str, ctx: dict) -> bool:
    """True when a matched phrase is unchanged wording from the frozen original/template."""
    original = ctx.get("source_original")
    if not isinstance(original, str) or not original.strip():
        return False
    needle = _norm(matched)
    if not needle:
        return False
    haystack = _norm(original)
    return needle in haystack or _compact(needle) in _compact(haystack)


def _effective_source_table(loaded_knowledge, block):
    """Reconstruct effective rows with fills, cell_edits and append_rows applied."""
    if loaded_knowledge is None or not isinstance(block, dict) or block.get("type") != "source_table":
        return None
    try:
        native = _read_source_table(loaded_knowledge, block)
        raw_rows = native.get("rows") or []
        rows = [["" if cell is None else str(cell) for cell in row] for row in raw_rows]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    original = [list(row) for row in rows]
    modified: dict[tuple[int, int], str] = {}
    edited: set[tuple[int, int]] = set()

    def touch(r: int, c: int) -> None:
        if (r, c) not in modified:
            modified[(r, c)] = original[r][c]

    for fill in block.get("fills", []) or []:
        if isinstance(fill, (list, tuple)) and len(fill) == 3:
            r, c, value = fill
            if type(r) is int and type(c) is int and 0 <= r < len(rows) and 0 <= c < len(rows[r]):
                touch(r, c)
                rows[r][c] = "" if value is None else str(value)
    for edit in block.get("cell_edits", []) or []:
        if isinstance(edit, (list, tuple)) and len(edit) == 4:
            r, c, before, after = edit
            if type(r) is not int or type(c) is not int:
                continue
            if not (0 <= r < len(rows) and 0 <= c < len(rows[r])):
                continue
            cur = rows[r][c].replace("\r\n", "\n")
            replacement = "" if after is None else str(after).replace("\r\n", "\n")
            if isinstance(before, str) and before:
                needle = before.replace("\r\n", "\n")
                if needle in cur:
                    cur = cur.replace(needle, replacement, 1)
            touch(r, c)
            edited.add((r, c))
            rows[r][c] = cur
    appended: list[tuple[int, list[str]]] = []
    for a_idx, extra_row in enumerate(block.get("append_rows", []) or [], 1):
        if isinstance(extra_row, list):
            appended.append((a_idx, ["" if c is None else str(c) for c in extra_row]))
    return {"rows": rows, "original": original, "modified": modified, "edited": edited, "appended": appended}


def _iter_doc_texts(docs: dict[str, list[tuple[str, list[dict]]]], loaded_knowledge=None):
    """Yield (doc, key, location, text, context) for every text paragraph and table cell."""
    for doc, chapters in docs.items():
        for key, blocks in chapters:
            for b_idx, block in enumerate(blocks, 1):
                btype = block["type"]
                if btype in {"title", "heading", "p"}:
                    yield doc, key, f"block:{b_idx}", block.get("text", ""), {"type": btype, "block": block}
                elif btype in {"evidence", "group", "issued_form"}:
                    if block.get("caption"):
                        yield doc, key, f"block:{b_idx}:caption", block["caption"], {"type": btype, "block": block}
                    if btype == "issued_form":
                        for field, value in block.get("replacements", {}).items():
                            yield doc, key, f"block:{b_idx}:replacement:{field}", value, {"type": btype, "block": block}
                elif btype == "evidence_card":
                    if block.get("caption"):
                        yield doc, key, f"block:{b_idx}:caption", block["caption"], {"type": btype, "block": block}
                    for r_idx, row in enumerate(block.get("header_rows") or [], 1):
                        for c_idx, cell in enumerate(row, 1):
                            yield doc, key, f"block:{b_idx}:header:{r_idx}:{c_idx}", cell or "", {
                                "type": "table_cell", "headers": (block.get("header_rows") or [[]])[0],
                                "row_index": r_idx, "col_index": c_idx, "row": row,
                            }
                    if block.get("placeholder"):
                        yield doc, key, f"block:{b_idx}:placeholder", block["placeholder"], {"type": btype, "block": block}
                elif btype == "image_grid":
                    if block.get("caption"):
                        yield doc, key, f"block:{b_idx}:caption", block["caption"], {"type": btype, "block": block}
                    for c_idx, cell in enumerate(block.get("cells") or [], 1):
                        if not isinstance(cell, dict):
                            continue
                        if cell.get("label"):
                            yield doc, key, f"block:{b_idx}:cell:{c_idx}:label", cell["label"], {"type": btype, "block": block}
                        if cell.get("placeholder"):
                            yield doc, key, f"block:{b_idx}:cell:{c_idx}:placeholder", cell["placeholder"], {"type": btype, "block": block}
                elif btype == "table":
                    rows = block.get("rows", [])
                    headers = rows[0] if rows else []
                    for r_idx, row in enumerate(rows, 1):
                        for c_idx, cell in enumerate(row, 1):
                            yield doc, key, f"block:{b_idx}:row:{r_idx}:col:{c_idx}", cell or "", {
                                "type": "table_cell",
                                "headers": headers,
                                "row_index": r_idx,
                                "col_index": c_idx,
                                "row": row,
                            }
                elif btype == "source_table":
                    effective = _effective_source_table(loaded_knowledge, block)
                    if effective is not None:
                        rows = effective["rows"]
                        headers = rows[0] if rows else []
                        for (r0, c0), original_text in sorted(effective["modified"].items()):
                            marker = "cell_edit" if (r0, c0) in effective["edited"] else "fill"
                            yield doc, key, f"block:{b_idx}:{marker}:{r0 + 1}:{c0 + 1}", rows[r0][c0] or "", {
                                "type": "source_fill",
                                "block": block,
                                "row_index": r0 + 1,
                                "col_index": c0 + 1,
                                "row": rows[r0],
                                "headers": headers,
                                "source_original": original_text,
                            }
                        for a_idx, a_row in effective["appended"]:
                            for c_idx, val in enumerate(a_row, 1):
                                yield doc, key, f"block:{b_idx}:append:{a_idx}:col:{c_idx}", val or "", {
                                    "type": "source_fill",
                                    "block": block,
                                    "row_index": len(rows) + a_idx,
                                    "col_index": c_idx,
                                    "row": a_row,
                                    "headers": headers,
                                    "source_original": "",
                                }
                        continue
                    for fill in block.get("fills", []):
                        if len(fill) == 3:
                            r0, c0, val = fill
                            yield doc, key, f"block:{b_idx}:fill:{r0 + 1}:{c0 + 1}", val or "", {
                                "type": "source_fill",
                                "block": block,
                                "row_index": r0 + 1,
                                "col_index": c0 + 1,
                            }
                    for edit in block.get("cell_edits", []):
                        if isinstance(edit, list) and len(edit) == 4:
                            r0, c0, _before, after = edit
                            yield doc, key, f"block:{b_idx}:cell_edit:{r0 + 1}:{c0 + 1}", after or "", {
                                "type": "source_fill",
                                "block": block,
                                "row_index": r0 + 1,
                                "col_index": c0 + 1,
                            }
                    for a_idx, a_row in enumerate(block.get("append_rows", []), 1):
                        if isinstance(a_row, list):
                            for c_idx, val in enumerate(a_row, 1):
                                yield doc, key, f"block:{b_idx}:append:{a_idx}:col:{c_idx}", val or "", {
                                    "type": "source_fill",
                                    "block": block,
                                    "row_index": a_idx,
                                    "col_index": c_idx,
                                }
                elif btype == "source_section":
                    rendered_ok = False
                    if loaded_knowledge is not None:
                        try:
                            if __package__:
                                from . import draft
                            else:
                                import draft
                            source_id = block.get("source_id")
                            sec_info = loaded_knowledge.docx_section_blocks(
                                source_id, block.get("start_block"), block.get("end_block"))
                            docx_bytes = loaded_knowledge.tender_docx_bytes(source_id)
                            rendered = draft.rendered_form_paragraph_texts(
                                block, docx_bytes=docx_bytes, section_info=sec_info)
                            rendered_list = list(rendered) if rendered is not None and not isinstance(rendered, str) else []
                            try:
                                original = draft.rendered_form_paragraph_texts(
                                    {**block, "edits": []}, docx_bytes=docx_bytes, section_info=sec_info)
                                original_list = list(original) if original is not None and not isinstance(original, str) else []
                            except Exception:
                                original_list = []
                            if rendered_list:
                                for p_idx, text in enumerate(rendered_list, 1):
                                    if not isinstance(text, str):
                                        continue
                                    original_text = (
                                        original_list[p_idx - 1]
                                        if p_idx - 1 < len(original_list) and isinstance(original_list[p_idx - 1], str)
                                        else ""
                                    )
                                    yield doc, key, f"block:{b_idx}:section:paragraph:{p_idx}", text, {
                                        "type": "source_section_paragraph",
                                        "block": block,
                                        "source_original": original_text,
                                    }
                                rendered_ok = True
                        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                            rendered_ok = False
                    if not rendered_ok:
                        for e_idx, edit in enumerate(block.get("edits", []), 1):
                            if isinstance(edit, list) and len(edit) in {2, 3}:
                                after = edit[-1]
                                if isinstance(after, str):
                                    yield doc, key, f"block:{b_idx}:edit:{e_idx}", after, {
                                        "type": "source_section_edit",
                                        "block": block,
                                    }


def _visible_text(text):
    return _REF_RE.sub("", _LINK_RE.sub(lambda match: match["label"], text))


def _completed_submission_steps(text):
    """Extract affirmative completions, including verbs sharing the same '已' in a clause."""
    text = re.sub(r"[^\S\r\n]+", "", _norm(TODO_MARKER_RE.sub("", _visible_text(text))))
    for clause in re.findall(r"[^，,。；;!?\n]+[?]?", text):
        if clause.endswith("?"):
            continue
        completed = False
        for part in _COMPLETION_CHAIN.split(clause):
            matches = {}
            for step, (explicit, continued, _) in _COMPLETION_TESTS.items():
                match = explicit.search(part) or (continued.match(part) if completed else None)
                if (match and not _COMPLETION_NONFACT.search(part[:match.start()])
                        and not _COMPLETION_CONDITION.match(part[match.end():])):
                    matches[step] = match[0]
            completed = bool(matches)
            yield from matches.items()


def _supported_submission_steps(loaded, authorizations):
    steps = {step for entry in authorizations for step, _ in _completed_submission_steps(entry["statement"])}
    for fact in getattr(loaded, "facts", ()):
        if fact.get("status") != "verified_company_original" or not isinstance(fact.get("value"), str):
            continue
        matches = {step for step, _ in _completed_submission_steps(f"{fact.get('label', '')}：{fact['value']}")}
        if not matches - steps:
            continue
        evidence_id = fact.get("evidence_id")
        original = loaded.evidence.get(evidence_id)
        if (original and fact.get("source_sha256") == original["sha256"]
                and original["source_id"] in fact.get("source_refs", ())):
            try:
                loaded.evidence_image(evidence_id)
            except (OSError, ValueError):
                continue
            steps.update(matches)
    return steps


def _check_submission_text(docs, loaded, authorizations, tender_compact, findings):
    supported = _supported_submission_steps(loaded, authorizations)
    for doc, key, location, raw, _ in _iter_doc_texts({"bid": docs.get("bid", [])}):
        for step, phrase in _completed_submission_steps(raw):
            if step not in supported:
                action = _COMPLETION_TESTS[step][2]
                findings.append({"doc": doc, "key": key, "location": location,
                                 "rule": "unverified_submission_completion", "step": step, "matched": phrase,
                                 "issue": f"主稿声明已完成投标手续“{phrase}”，冻结来源中缺少相应凭证或本项目完成决定。",
                                 "action": f"改为【待办-P0：{action}】，在《待办与风险清单》列明需核对的凭据。"})
        text = _norm(_visible_text(raw))
        if match := _FIELD_REFRESH_NOTE.search(text):
            findings.append({"doc": doc, "key": key, "location": location, "rule": "stale_field_refresh_note",
                             "matched": match[0], "issue": "主稿残留手工刷新目录、域或页码的提示，发布流程已安排 WPS 刷域。",
                             "action": "删除手工刷新提示，保留可刷新的目录和页码域。"})
        if key == "cover":
            reminder = _COVER_REMINDER.search(text)
            if TODO_MARKER_RE.search(text) or (reminder and _compact(text) not in tender_compact):
                findings.append({"doc": doc, "key": key, "location": location, "rule": "cover_handling_note",
                                 "issue": "封面包含经办待办或原件之外的提示。",
                                 "action": "将提示移至《待办与风险清单》，封面保留原行项和所需日期空槽。"})
        _check_bid_internal_leakage_block(doc, key, location, raw, text, tender_compact, findings)


def _check_bid_internal_leakage_block(doc: str, key: str, location: str, raw: str, text: str,
                                      tender_compact: str, findings: list[dict]) -> None:
    """Flag unmarked AI working notes, provenance block/cell coords, or tool jargon in bid text."""
    visible_raw = _visible_text(raw)
    if (match := _BID_INTERNAL_TECH_RE.search(text)) and _compact(match[0]) not in tender_compact:
        findings.append({
            "doc": doc, "key": key, "location": location, "rule": "bid_internal_meta_leakage",
            "matched": match[0],
            "issue": f"《投标文件》正文或标题混入了内部解析编号或工具字段“{match[0]}”，无法直接交给采购人。",
            "action": "删除《投标文件》中的 DOCX 块号、内部来源 ID 与工具字段名，将其移入《待办与风险清单》或 sources 参数。",
        })
        return
    if (match := _BID_XLSX_COORD_RE.search(visible_raw)) and _compact(match[0]) not in tender_compact:
        findings.append({
            "doc": doc, "key": key, "location": location, "rule": "bid_internal_meta_leakage",
            "matched": match[0],
            "issue": f"《投标文件》正文或标题混入了表格坐标“{match[0]}”，无法直接交给采购人。",
            "action": "删除《投标文件》中的工作表单元格坐标（如 Sheet1!B68、谈判!H62），保留规范商务表述并将坐标移入《待办与风险清单》。",
        })
        return
    if match := _BID_TODO_BLACK_TAIL_RE.search(visible_raw):
        findings.append({
            "doc": doc, "key": key, "location": location, "rule": "bid_internal_meta_leakage",
            "matched": match[0][:40],
            "issue": "《投标文件》在红字黄底待办标签后拖带了未高亮的普通黑字内部说明，定稿清零标签时极易误留。",
            "action": "将“——”后的内部依据、口径差异或经办说明移入《待办与风险清单》，《投标文件》仅留简洁的标准【待办-P*：...】高亮标签。",
        })
        return
    for line in visible_raw.splitlines():
        stripped = line.strip()
        if not stripped or _compact(stripped) in tender_compact:
            continue
        if match := _BID_META_PREFIX_RE.match(stripped):
            findings.append({
                "doc": doc, "key": key, "location": location, "rule": "bid_internal_meta_leakage",
                "matched": match[0],
                "issue": f"《投标文件》出现未高亮的内部编制元说明“{match[0]}”，与正式投标黑字混排，经办难以判断是否需要删除。",
                "action": "将依据说明、端口上传提示与编制备注移入《待办与风险清单》；确需在正文临时提醒删除或核对的，一律改用红字黄底【待办-P*：...】标签。",
            })
            return
        plain_line = TODO_MARKER_RE.sub("", stripped)
        if match := _BID_UNMARKED_META_PROSE_RE.search(plain_line):
            findings.append({
                "doc": doc, "key": key, "location": location, "rule": "bid_internal_meta_leakage",
                "matched": match[0],
                "issue": f"《投标文件》黑字正文中混入写给经办人看的内部说明“{match[0]}”，未标明是否需在定稿前删除。",
                "action": "将此类内部说明、不作结论声明、备选清单或上传路径移入《待办与风险清单》；若确需正文提醒，请包入标准【待办-P*：...】高亮标签。",
            })
            return


def _check_template_keys(docs, loaded, findings):
    def check(key, location, text):
        if match := _TEMPLATE_KEY.search(_norm(_visible_text(text))):
            findings.append({"doc": "bid", "key": key, "location": location, "rule": "unfilled_template_key",
                             "matched": match[0], "issue": f"投标文件显示了未填写的模板键 {match[0]}。",
                             "action": "用有凭据的事实填入该字段，或改为【待办-P2：核填原表字段】。"})

    bid = docs.get("bid", [])
    for _, key, location, text, _ in _iter_doc_texts({"bid": bid}):
        check(key, location, text)
    if loaded is None:
        return
    if __package__:
        from . import draft
    else:
        import draft
    for key, blocks in bid:
        for index, block in enumerate(blocks, 1):
            kind = block["type"]
            if kind not in {"issued_form", "source_table", "source_section"}:
                continue
            try:
                if kind == "source_section":
                    sec_info = loaded.docx_section_blocks(block["source_id"], block["start_block"], block["end_block"])
                    texts = draft.rendered_form_paragraph_texts(
                        block, docx_bytes=loaded.tender_docx_bytes(block["source_id"]), section_info=sec_info,
                    )
                    for paragraph, text in enumerate(texts, 1):
                        check(key, f"block:{index}:section:paragraph:{paragraph}", text)
                    continue
                native = _read_source_table(loaded, block) if kind == "source_table" else None
                if kind == "issued_form" or "block" in block:
                    texts = draft.rendered_form_paragraph_texts(
                        block, docx_bytes=loaded.tender_docx_bytes(block["source_id"]), native=native,
                    )
                    for paragraph, text in enumerate(texts, 1):
                        check(key, f"block:{index}:form:paragraph:{paragraph}", text)
                else:
                    filled = {(r, c) for r, c, _ in block.get("fills", [])}
                    for r, row in enumerate(native["rows"]):
                        for c, text in enumerate(row):
                            if (r, c) not in filled:
                                check(key, f"block:{index}:row:{r + 1}:col:{c + 1}", text)
            except (KeyError, ValueError):
                # Invalid source references and non-embeddable form fields are rejected by assembly.
                continue


def _check_toc_and_bookmarks(docs: dict, findings: list[dict]):
    bid_chapters = docs.get("bid", [])
    has_toc = any(b.get("type") == "toc" for _, blocks in bid_chapters for b in blocks)
    if not has_toc:
        first_key = bid_chapters[0][0] if bid_chapters else "toc"
        findings.append({
            "doc": "bid",
            "key": first_key,
            "location": "document",
            "rule": "toc_required",
            "issue": "《投标文件》缺少可刷新的 Word 目录域（type=\"toc\"）。",
            "action": "在封面章节之后添加目录章节，并在 blocks 中加入 {\"type\": \"toc\"}。",
        })

    for doc, chapters in docs.items():
        anchors = set()
        for key, blocks in chapters:
            if key in anchors:
                findings.append({
                    "doc": doc, "key": key, "location": "chapter", "rule": "duplicate_anchor",
                    "issue": f"书签重名：{key}。", "action": "使用唯一章节 key 与 block anchor。",
                })
            anchors.add(key)
            for b_idx, block in enumerate(blocks, 1):
                anc = block.get("anchor")
                if anc and anc != key:
                    if anc in anchors:
                        findings.append({
                            "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "duplicate_anchor",
                            "issue": f"书签重名：{anc}。", "action": "为该块设置唯一的 anchor 名称。",
                        })
                    anchors.add(anc)

        for _, key, loc, text, _ in _iter_doc_texts({doc: chapters}):
            for m in (*_REF_RE.finditer(text), *_LINK_RE.finditer(text)):
                target = m.group(1)
                if target not in anchors:
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "dangling_pageref",
                        "issue": f"引用 {m[0]} 在本文档中找不到对应章节或书签。",
                        "action": f"修正书签名或在目标块补充 anchor=\"{target}\"。",
                    })


def _check_performance_sequence(docs: dict, findings: list[dict]):
    """Verify 1-to-1 correspondence between performance summary table rows and numbered detail cards."""
    summary_rows: dict[int, tuple[str, str, str]] = {}  # seq -> (title, key, loc)
    detail_rows: dict[int, tuple[str, str, str]] = {}

    for key, blocks in docs.get("bid", []):
        pending_seq: int | None = None
        for b_idx, block in enumerate(blocks, 1):
            btype = block["type"]
            if btype in {"p", "heading"}:
                txt = _norm(block.get("text", ""))
                if m := _SEQ_HEAD_RE.match(txt):
                    pending_seq = int(m.group(1))
                elif not txt:
                    continue
                else:
                    # Also handle "序号1：项目名" inline or reset pending if unrelated long heading
                    if len(txt) > 30:
                        pending_seq = None
            elif btype == "table":
                rows = block.get("rows", [])
                if not rows:
                    continue
                header_line = " ".join(_norm(c) for c in rows[0])
                # Case A: Summary table with 序号 + 业绩/项目名称
                seq_col = next((i for i, c in enumerate(rows[0]) if "序号" in _norm(c)), None)
                name_col = next((i for i, c in enumerate(rows[0])
                                 if any(k in _norm(c) for k in ("业绩项目名称", "类似业绩", "项目名称", "业绩名称"))), None)
                if len(rows) >= 2 and seq_col is not None and name_col is not None and len(rows[0]) >= 3 and ("业绩" in header_line or "发包人" in header_line or "业主" in header_line):
                    for r_idx, row in enumerate(rows[1:], 2):
                        s_raw = _norm(row[seq_col]) if seq_col < len(row) else ""
                        n_raw = _norm(row[name_col]) if name_col < len(row) else ""
                        if s_raw.isdigit() and n_raw:
                            summary_rows[int(s_raw)] = (n_raw, key, f"block:{b_idx}:row:{r_idx}")
                    pending_seq = None
                    continue

                # Case B: Key-value detail card following "序号N："
                if pending_seq is not None and len(rows[0]) == 2:
                    proj_name = None
                    for row in rows:
                        if "项目名称" in _norm(row[0]):
                            proj_name = _norm(row[1])
                            break
                    if proj_name:
                        detail_rows[pending_seq] = (proj_name, key, f"block:{b_idx}")
                    pending_seq = None

    for seq in sorted(set(summary_rows) & set(detail_rows)):
        sum_name, sum_key, sum_loc = summary_rows[seq]
        det_name, det_key, det_loc = detail_rows[seq]
        cs, cd = _compact(sum_name), _compact(det_name)
        if not cs or not cd:
            continue
        if cs != cd and cs not in cd and cd not in cs:
            findings.append({
                "doc": "bid",
                "key": det_key,
                "location": det_loc,
                "rule": "performance_sequence_mismatch",
                "issue": f"业绩汇总表与详表序号 {seq} 指向不同项目：汇总表（{sum_key} {sum_loc}）为“{sum_name}”，详表为“{det_name}”。",
                "action": f"将详表序号 {seq} 与汇总表序号 {seq} 对齐为同一项目，保持编号一一对应。",
            })


def _numbered_attachment(text: str) -> int | None:
    text = _norm(text)
    matches = list(_ATTACHMENT_SEQ_RE.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    if re.search(r"(?:见|参照|参考)\s*$", text[:match.start()]):
        return None
    return int(match.group(1))


def _check_performance_attachment_order(docs: dict, loaded_knowledge, findings: list[dict]):
    cards = loaded_knowledge.package_index.cards if loaded_knowledge is not None else {}
    evidence = loaded_knowledge.evidence if loaded_knowledge is not None else {}
    for doc, chapters in docs.items():
        previous = None
        for key, blocks in chapters:
            for index, block in enumerate(blocks):
                kind = block["type"]
                if kind not in {"group", "evidence", "evidence_card"}:
                    continue
                if kind == "group":
                    gid = block.get("group_id")
                elif kind == "evidence":
                    gid = evidence.get(block.get("evidence_id"), {}).get("group_id")
                else:
                    gid = block.get("group_id") or (
                        evidence.get((block.get("evidence_ids") or [None])[0], {}).get("group_id")
                    )
                card = cards.get(gid)
                if card is not None and card["kind"] != "performance":
                    continue
                preceding = blocks[index - 1] if index else {}
                adjacent = _norm(preceding.get("text")) if preceding.get("type") in {"p", "heading", "title"} else ""
                if preceding.get("type") == "p" and not _ATTACHMENT_PARAGRAPH_TITLE_RE.match(adjacent):
                    adjacent = ""
                caption = block.get("caption", "")
                if card is None and not _PERFORMANCE_TITLE_RE.search(f"{caption}\n{adjacent}"):
                    continue
                number = _numbered_attachment(caption)
                location = f"block:{index + 1}:caption"
                if number is None:
                    number = _numbered_attachment(adjacent)
                    location = f"block:{index}"
                if number is None:
                    continue
                if previous is not None and number < previous[0]:
                    earlier_number, earlier_key, earlier_location = previous
                    findings.append({
                        "doc": doc, "key": key, "location": location, "rule": "performance_attachment_order",
                        "issue": f"业绩原件序号 {number} 排在序号 {earlier_number}（{earlier_key} {earlier_location}）之后。",
                        "action": f"按业绩汇总表顺序调整挂载，将序号 {number} 置于序号 {earlier_number} 之前。",
                    })
                previous = (number, key, location)


def _template_parenthesis_fragment(text: str) -> str | None:
    text = _norm(text)
    opened = []
    stray_closing = []
    for match in re.finditer(r"[()]", text):
        if match.group() == "(":
            opened.append(match.start())
        elif opened:
            opened.pop()
        else:
            stray_closing.append(match.start())
    for index in opened:
        prefix, suffix = text[:index].rstrip(), text[index + 1:].strip()
        if _TEMPLATE_PAREN_TERM_RE.fullmatch(suffix) or (not suffix and _TEMPLATE_FIELD_RE.search(prefix)):
            return text[max(0, index - 24):][:64]
    for index in stray_closing:
        prefix, suffix = text[:index].rstrip(), text[index + 1:].strip()
        if _TEMPLATE_SIGN_END_RE.search(prefix) and (not suffix or suffix.startswith(":")):
            return text[max(0, index - 24):][:64]
    return None


_COMMITMENT_NUMBER = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节]|\d+(?:\.\d+)*(?:\s+|(?=[\u4e00-\u9fff]))|\(?[一二三四五六七八九十百\d]+\)?[.、:)])\s*")
_COMMITMENT_TITLE = re.compile(r"[\u4e00-\u9fff]{0,24}(?:承诺|声明|保证)(?:书|函)?")
_COMMITMENT_COLON_NOTE = re.compile(
    r"(?:格式自拟|表式自拟|自拟格式|如有|如适用|可选|(?:参?见|详见)附件(?:\s*[A-Za-z0-9一二三四五六七八九十]+)?)"
    r"(?:\s*[,、]\s*(?:格式自拟|表式自拟|如有|如适用|可选))*"
)
_COMMITMENT_SELF_DRAFT = re.compile(r"(?:格式|表式)[：:\s]*(?:由[^，。；\n]{0,10})?(?:自拟|自行(?:拟定|编制|编写))|(?:自行)?自拟格式|自行(?:拟定|编制|编写)格式")
_COMMITMENT_OPTIONAL = re.compile(r"如有|如适用|可选|(?:非|无需|不必)提交|自愿提供")
_COMMITMENT_OPTIONAL_NOTE = re.compile(
    r"^[([【\s]*(?:格式自拟[，,。;；\s]*)?(?:本(?:函|章|件|表)(?:为|属|可)?\s*)?"
    r"(?:如有|如适用|可选(?!补充|增强|待定)|非必交|(?:无需|不必)提交|自愿提供)"
)
_COMMITMENT_FORMAT_NOTE = re.compile(
    r"^[([【\s]*(?:格式|表式|自拟格式|自行(?:拟定|编制|编写)格式|固定(?:全文|文本|格式)|(?:请|应|须)?按(?:照)?(?:以下|下列|所附|附件)格式|不得(?:改动|修改))"
)
_COMMITMENT_FIXED = re.compile(r"固定(?:全文|文本|格式)|按(?:照)?(?:以下|下列|所附|附件)格式|不得(?:改动|修改)(?:正文|原文|格式)")
_COMMITMENT_BODY_ACTION = re.compile(
    r"执行|遵守|按(?:照|期)|负责|承担|履行|提供|采用|配合|落实|(?:免费)?(?:修复|修正|修改|改正|整改|维修|更换)|"
    r"不得|不擅|确保|(?:接受|组织|通过)验收|保留|归还|返还|赔偿|保密|质保期|质量保证期|保修期|服务期|服务期限"
)
_COMMITMENT_PLACEHOLDER = re.compile(r"占位|待编|待补|由[^。；]{0,18}(?:经办|人员)[^。；]{0,16}(?:填写|起草|编制)|不代为承诺|可选补充")
_COMMITMENT_SIGNATURE = re.compile(
    rf"^(?:投标人|响应人|供应商|单位(?:名称)?|法定代表人(?:或授权代表)?|授权(?:代表|代理人)|委托代理人|日期|签署日期|签章|{_SIGNATURE_TERM})"
    rf"(?:\s*\([^)]*\))?(?:\s*[:：][^。；\n]{{0,50}}|\s*{_SIGNATURE_TERM}[_\s]*)?$|^[_\s年月至日\d/.-]+$"
)
_CLAUSE_BASELINE_TERMS = {
    "质保期": r"质量保证期|质量保修期|质保期|保修期",
    "质量标准": r"质量标准|质量要求|适用(?:技术)?标准|验收标准",
    "服务期": r"服务期限|服务期|服务周期",
    "验收整改": r"验收(?:不合格(?:的)?(?:整改|修改|改正)?|整改|修改|改正)",
}
_CLAUSE_TERM = re.compile("|".join(f"(?P<term{index}>{pattern})" for index, pattern in enumerate(_CLAUSE_BASELINE_TERMS.values())))
_CLAUSE_KINDS = tuple(_CLAUSE_BASELINE_TERMS)
_CLAUSE_UNKNOWN = re.compile(
    r"(?:原件|招标(?:文件)?|采购(?:文件)?|合同(?:条款)?)?(?:(?:中|内|正文|条款中))?(?:均|尚|仍|并)?"
    r"(?:未(?:在(?:采购文件|招标文件|招标原件|采购原件|原件|合同)(?:中|内)?)?(?:明确|规定|约定|载明|写明|列明)|"
    r"没有(?:明确|规定|约定|载明)|无明确(?:规定|约定)?)"
)
_CLAUSE_SOURCE_WORD = re.compile(r"原件|(?:招标|采购)文件|合同")
_CLAUSE_MODIFIER = re.compile(r"延(?:长|保)|额外|附加|可选|是否|上限|延保|备选|如需|若需")
_CLAUSE_DETAIL = re.compile(r"(?:的)?(?:起算|起止|故障|响应|到场|小时|赔偿|费用|质保金|选择|延长|延保|补充|额外|是否|期间|届满|内)")
_CLAUSE_DURATION = re.compile(r"(?<![A-Za-z0-9_.年月])(?:\d{1,3}(?:\.\d+)?|[一二三四五六七八九十百两]+)(?:个)?(?:月|年|日|天)(?![\d年月号])")
_CLAUSE_STANDARD = re.compile(r"(?<![A-Z])[A-Z]{1,8}(?:\s*/\s*[A-Z]{1,8})?\s*\d{2,}(?:[.-]\d+)*")
_CLAUSE_SOURCE_PAGE = re.compile(r"(?<![A-Za-z])(?:P\s*(\d+)|(?:物理\s*)?第\s*(\d+)\s*页)", re.I)


def _commitment_title(text):
    text = _COMMITMENT_NUMBER.sub("", _norm(text))
    label = re.split(r"[(:]", text, maxsplit=1)[0]
    title = re.sub(r"\s+", "", label)
    if not _COMMITMENT_TITLE.fullmatch(title):
        return ""
    suffix = text[len(label):]
    # A colon after the title can introduce either a short format note or the
    # actual numbered clause. Parenthetical notes may themselves contain colons.
    if annotation := re.match(r"(?:\((?:[^()]|\([^()]*\))*\)\s*)+", suffix):
        suffix = suffix[annotation.end():]
    if suffix.startswith(":"):
        note = suffix[1:].strip("()[]【】 ")
        if note and (len(note) > 32 or not _COMMITMENT_COLON_NOTE.fullmatch(note)):
            return ""
    return re.sub(r"[书函]$", "", title)


def _commitment_source_formats(line_groups, *, adjacent_paragraphs=False):
    formats = {}
    for lines in line_groups:
        for index, line in enumerate(lines):
            # Dotted TOC leaders and table cells can follow a heading on the same line.
            text = re.split(r"\t|\.{2,}|…{2,}", line, maxsplit=1)[0]
            instruction = re.search(r"(?:须|应|必须|需)(?:随(?:投标|响应)文件)?(?:提交|提供|出具|编制)\s*[《\"“]?", text)
            if instruction:
                text = text[instruction.end():].replace("》", "").replace("”", "")
                text = re.split(r"[，,。；;]", text, maxsplit=1)[0]
            title = _commitment_title(text)
            if not title:
                continue
            scope = line
            for following in lines[index + 1:index + 3]:
                if _COMMITMENT_NUMBER.match(following) or _commitment_title(following):
                    break
                if (_COMMITMENT_FORMAT_NOTE.match(following) or _COMMITMENT_OPTIONAL_NOTE.match(following)
                        or not adjacent_paragraphs and re.match(r"^(?:[(（]|请按|按|应按|须按|须提交|必须提交)", following)):
                    scope += "\n" + following
                else:
                    break
            flags = formats.setdefault(title, set())
            for flag, pattern in (("self_draft", _COMMITMENT_SELF_DRAFT), ("fixed", _COMMITMENT_FIXED),
                                  ("optional", _COMMITMENT_OPTIONAL)):
                if pattern.search(scope):
                    flags.add(flag)
    return formats


def _commitment_sections(docs):
    for key, blocks in docs.get("bid", []):
        headings = [index for index, block in enumerate(blocks) if block["type"] in {"heading", "title"}
                    or (block["type"] == "p" and (index == 0 or _COMMITMENT_NUMBER.match(_norm(block["text"])))
                        and _commitment_title(block["text"]))]
        for index, start in enumerate(headings):
            title = _norm(blocks[start]["text"])
            if _commitment_title(title) or re.search(r"(?:商务|条款|质量|售后|履约|服务|合同).*?响应|响应(?:函|表|承诺)", title):
                level = blocks[start].get("level", 1)
                end = next((other for other in headings[index + 1:]
                            if blocks[other].get("level", 1) <= level or _commitment_title(blocks[other]["text"])), len(blocks))
                yield key, start, title, blocks[start + 1:end]


def _main_source_id(loaded_knowledge):
    row = getattr(loaded_knowledge, "main_row", None) or getattr(loaded_knowledge, "pdf_row", None) or {}
    return row.get("source_id")


def _official_docx(loaded_knowledge):
    sources = getattr(loaded_knowledge, "docx_rows", {})
    for source_id, blocks in getattr(loaded_knowledge, "docx_blocks", {}).items():
        source = sources.get(source_id, {})
        if source.get("role", "tender") == "tender":
            yield source_id, source, blocks


def _official_xlsx(loaded_knowledge):
    sources = getattr(loaded_knowledge, "xlsx_rows", {})
    for source_id, sheets in getattr(loaded_knowledge, "xlsx_sheets", {}).items():
        if sources.get(source_id, {}).get("role", "tender") == "tender":
            yield source_id, sheets


def _xlsx_values(row):
    return "\t".join(str(cell["value"]) for cell in row["cells"] if cell.get("value") is not None)


def _docx_lines(block):
    return [block["text"]] if block["type"] == "paragraph" else ["\t".join(row) for row in block.get("rows", ())]


def _read_source_table(loaded_knowledge, block):
    if "block" in block:
        return loaded_knowledge.docx_table_block(block["source_id"], block["block"])
    locator = {"source_id": block["source_id"]} if "source_id" in block else {}
    return loaded_knowledge.tender_table(block["page"], block["table"], **locator)


def _commitment_clause_lines(block, loaded_knowledge):
    if block["type"] == "p":
        return _norm(block.get("text")).splitlines()
    if block["type"] == "table":
        return ["\t".join(row) for row in block["rows"]]
    if block["type"] == "source_table" and loaded_knowledge is not None:
        effective = _effective_source_table(loaded_knowledge, block)
        if effective is None:
            return []  # Rendering handles invalid table references.
        rows = [list(row) for row in effective["rows"]]
        for _a_idx, extra_row in effective["appended"]:
            rows.append(list(extra_row))
        return ["\t".join(row) for row in rows]
    if block["type"] == "source_section" and loaded_knowledge is not None:
        try:
            if __package__:
                from . import draft
            else:
                import draft
            sec_info = loaded_knowledge.docx_section_blocks(block["source_id"], block["start_block"], block["end_block"])
            texts = draft.rendered_form_paragraph_texts(
                block, docx_bytes=loaded_knowledge.tender_docx_bytes(block["source_id"]), section_info=sec_info,
            )
            return [ln for txt in texts for ln in _norm(txt).splitlines() if ln.strip()]
        except (AttributeError, IndexError, KeyError, ValueError):
            return []
    return []


def _commitment_substantive(line):
    text = _norm(TODO_MARKER_RE.sub("", line))
    if _COMMITMENT_NUMBER.match(text):
        # A drafting note in a numbered label does not qualify the duty after the colon.
        text = re.sub(r"\([^()]*\)(?=\s*:)", lambda m: "" if _COMMITMENT_SELF_DRAFT.search(m[0]) else m[0], text)
    text = re.sub(r"【[^】]*】", lambda match: "" if _COMMITMENT_PLACEHOLDER.search(match[0]) else match[0], text)
    for clause in re.split(r"[。；;]", text):
        if (_COMMITMENT_PLACEHOLDER.search(clause) or _COMMITMENT_SIGNATURE.fullmatch(clause.strip())
                or _COMMITMENT_SELF_DRAFT.search(clause) or _CLAUSE_UNKNOWN.search(clause)):
            continue
        if next(_commitment_known_clauses(clause), None):
            return True
        if len(re.findall(r"[\u4e00-\u9fff]", clause)) >= 10 and _COMMITMENT_BODY_ACTION.search(clause):
            if not re.fullmatch(r"\s*(?:(?:我方|本公司|本单位)?(?:承诺|保证))?(?:严格|全面)?(?:遵守|履行|执行)(?:招标|采购|合同|相关|全部|文件|规定|要求|义务|约定|上述|各项)+\s*", clause):
                return True
    return False


def _commitment_known_clauses(text):
    for clause in re.split(r"[。；;\n]", _norm(text)):
        for match in _CLAUSE_TERM.finditer(clause):
            kind = _CLAUSE_KINDS[int(match.lastgroup[4:])]
            before, after = clause[max(0, match.start() - 10):match.start()], clause[match.end():match.end() + 55]
            current, _, next_cells = after.partition("\t")
            after = current if current.strip(" :") else next_cells.partition("\t")[0]
            after = _CLAUSE_TERM.split(after, maxsplit=1)[0]
            if _CLAUSE_MODIFIER.search(before) or _CLAUSE_UNKNOWN.search(after) or _CLAUSE_DETAIL.match(after.strip()):
                continue
            if kind in {"质保期", "服务期"}:
                after = re.split(r"[，,]", after, maxsplit=1)[0]
                duration = _CLAUSE_DURATION.search(after)
                if duration and not re.search(r"另(?:行|作)|待定|待确认|商定|未定", after[:duration.start()]) and not _CLAUSE_MODIFIER.search(after[:duration.start()]):
                    yield kind, f"{match[0]} {duration[0]}"
            elif kind == "质量标准" and (standard := _CLAUSE_STANDARD.search(after)):
                yield kind, f"{match[0]} {standard[0]}"
            elif kind == "验收整改" and re.search(r"应|须|负责|要求|免费", before + after) and re.search(r"改正|整改|修改|重新验收", match[0] + after):
                yield kind, clause.strip()[:65]


def _commitment_denied_clauses(line):
    # The predicate must govern the baseline term itself, not a detail such as
    # extra warranty, its starting date, or a fault response during the period.
    for clause in re.split(r"[。；;]", _norm(line)):
        for unknown in _CLAUSE_UNKNOWN.finditer(clause):
            if not _CLAUSE_SOURCE_WORD.search(clause):
                continue
            for match in _CLAUSE_TERM.finditer(clause):
                if match.end() <= unknown.start():
                    between = clause[match.end():unknown.start()]
                    subject_tail = re.split(r"[、,，及和与或等]", between, maxsplit=1)[0].strip()
                    if (len(between) > 36 or _CLAUSE_DETAIL.match(subject_tail)
                            or re.search(r"已经?|明确|另行|[，,]|(?:为|是|约定|规定|\d+个?月)$", between)):
                        continue
                elif unknown.end() <= match.start():
                    between = clause[unknown.end():match.start()]
                    subject_tail = clause[match.end():].strip()
                    if len(between) > 12 or re.search(r"[，,:：]", between) or _CLAUSE_DETAIL.match(subject_tail):
                        continue
                else:
                    continue
                before = clause[max(0, match.start() - 9):match.start()]
                if _CLAUSE_MODIFIER.search(before) or re.search(r"若|如果|如(?:原件|合同|招标文件|采购文件)", clause[:min(unknown.start(), match.start())]):
                    continue
                yield _CLAUSE_KINDS[int(match.lastgroup[4:])]


def _check_commitment_clauses(docs, loaded_knowledge, findings):
    pages = list(loaded_knowledge.tender_pages()) if loaded_knowledge is not None else []
    formats = _commitment_source_formats([line.strip() for line in _norm(page).splitlines() if line.strip()]
                                         for _, _, page in pages)
    known = {}
    main_source_id = _main_source_id(loaded_knowledge)
    for source_id, page, text in pages:
        # Native PDF wraps can split a term or its unit. Keep visible clause
        # punctuation and numbered paragraph boundaries when joining lines.
        source_text = re.sub(r"\n(?=\s*(?:\(?\d+(?:\.\d+|[.)、])|第[一二三四五六七八九十\d]+[章节条]))", "；", text)
        source_text = re.sub(r"\s*\n\s*", "", source_text)
        for kind, value in _commitment_known_clauses(source_text):
            source_label = "招标原件" if source_id == main_source_id else f"招标附件（{source_id}）"
            known.setdefault(kind, (value, f"{source_label}物理第 {page} 页"))
    for source_id, source, blocks in _official_docx(loaded_knowledge):
        if source.get("role") == "tender":
            # Keep non-paragraph blocks as boundaries, so only adjacent
            # purchase paragraphs can qualify a DOCX commitment heading.
            paragraphs = [_norm(block["text"]) if block["type"] == "paragraph" else "" for block in blocks]
            for title, flags in _commitment_source_formats([paragraphs], adjacent_paragraphs=True).items():
                formats.setdefault(title, set()).update(flags)
        for block in blocks:
            for line in _docx_lines(block):
                for kind, value in _commitment_known_clauses(line):
                    known.setdefault(kind, (value, f"随附采购 DOCX {source_id} 第 {block['block']} 块"))
    for source_id, sheets in _official_xlsx(loaded_knowledge):
        for sheet in sheets:
            for row in sheet["rows"]:
                for kind, value in _commitment_known_clauses(_xlsx_values(row)):
                    known.setdefault(kind, (value, f"招标 XLSX {source_id} 的 {sheet['name']} 第 {row['row']} 行"))
    for _, blocks in docs.get("issues", []):
        for block in blocks:
            for line in _commitment_clause_lines(block, loaded_knowledge):
                page = _CLAUSE_SOURCE_PAGE.search(line)
                evidence = f"待办注明原件物理第 {page[1] or page[2]} 页" if page else "待办同一事项"
                for kind, value in _commitment_known_clauses(line):
                    known.setdefault(kind, (value, evidence))
    for key, start, title, blocks in _commitment_sections(docs):
        location = f"block:{start + 1}"
        lines = [line for block in blocks for line in _commitment_clause_lines(block, loaded_knowledge)]
        title_key = _commitment_title(title)
        flags = formats.get(title_key, set())
        opening = "\n".join([title, *lines[:2]])
        self_draft = "self_draft" in flags or _COMMITMENT_SELF_DRAFT.search(opening)
        optional_draft = "self_draft" not in flags and (_COMMITMENT_OPTIONAL.search(title)
                                                        or any(_COMMITMENT_OPTIONAL_NOTE.match(line) for line in lines[:2]))
        if (title_key and self_draft and not optional_draft
                and not {"optional", "fixed"} & flags
                and not _COMMITMENT_FIXED.search(opening)
                and not any(_commitment_substantive(line) for line in lines)):
            findings.append({
                "doc": "bid", "key": key, "location": location, "rule": "empty_shell_mandatory_self_draft",
                "severity": "mandatory_submission", "matched": title,
                "issue": f"《{title}》为格式自拟承诺或声明，当前仅有说明、占位或签章栏，缺少实质草稿。",
                "action": "通读原件技术要求及合同质量、质保、验收和履约条款，逐条起草原件明确的义务，另列可选待定槽并保留签章栏。",
            })
        denied = dict.fromkeys(kind for line in lines for kind in _commitment_denied_clauses(TODO_MARKER_RE.sub("", line)) if kind in known)
        if denied:
            contradictions = "；".join(f"{evidence}明确载明“{value}”" for value, evidence in (known[kind] for kind in denied))
            findings.append({
                "doc": "bid", "key": key, "location": location, "rule": "checklist_vs_bid_clause_contradiction",
                "severity": "mandatory_submission", "matched": "、".join(denied),
                "issue": f"《{title}》宣称“{'、'.join(denied)}”未明确，但{contradictions}。",
                "action": "对照冻结原件恢复明确条款及适用条件，并与同一待办口径核对；仅将额外增强条件列为待决。",
            })


def _check_template_parentheses(docs: dict, findings: list[dict]):
    for doc, key, location, text, _ in _iter_doc_texts({"bid": docs.get("bid", [])}):
        fragment = _template_parenthesis_fragment(text)
        if fragment:
            findings.append({
                "doc": doc, "key": key, "location": location, "rule": "template_parenthesis_truncation",
                "matched": fragment,
                "issue": "表单文字出现未配对的括号，签章位或填槽说明疑似截断。",
                "action": "对照招标原表恢复完整字段、括号及签章位，保留待填写空槽。",
            })


def _docx_fill_context(ctx, loaded_knowledge):
    if ctx.get("type") != "source_fill" or loaded_knowledge is None:
        return ctx
    block = ctx.get("block")
    if not isinstance(block, dict) or block.get("type") != "source_table":
        return ctx
    effective = _effective_source_table(loaded_knowledge, block)
    if effective is None:
        return ctx
    try:
        rows = effective["rows"]
        r, c = ctx["row_index"] - 1, ctx["col_index"] - 1
        if not (0 <= r < len(rows) and 0 <= c < len(rows[r])):
            return ctx
        row = rows[r]
        labels = [_norm(candidate[c]) for candidate in rows[:min(r, 6)] if c < len(candidate)]
        if c:
            labels.append(_norm(row[c - 1]))
        header = next((label for label in labels if _SELF_SCORE_COL_RE.search(label) or _QUAL_STATUS_COL_RE.match(label)), "")
        headers = [""] * len(row)
        headers[c] = header
        return {**ctx, "type": "table_cell", "row_index": max(2, ctx["row_index"]), "headers": headers, "row": row}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return ctx  # The native-form rule reports an invalid source or slot.


_CREDIT_CLAIM = re.compile(
    r"(?P<credit>信用(?:状况|情况|状态|记录)?\s*(?:(?:目前|总体|一直|持续|均|为|保持)\s*)*良好)"
    r"|(?P<serious>(?:未(?:曾|被)?(?:列入|纳入)|不在|无)\s*[^，。；;!?！？\n]{0,10}?严重违法(?:企业)?失信(?:企业)?名单)"
    r"|(?P<abnormal>(?:未(?:曾|被)?(?:列入|纳入)|不在|无)\s*[^，。；;!?！？\n]{0,10}?经营异常(?:名录|名单))"
    r"|(?P<penalty>(?:无|没有|不存在|未(?:曾)?(?:受到?|发生|有))\s*(?:重大)?行政处罚(?:记录)?"
    r"(?:\s*(?:或|及|与|和|、)\s*不良行为(?:记录)?)?)"
    r"|(?P<misconduct>(?:无|没有|不存在|未(?:曾)?(?:发生|有))\s*不良行为(?:记录)?)"
)
_CREDIT_NONFACT = re.compile(r"待(?:核|查|确认|经办|签)|是否|能否|若|如果|"
                             r"(?:应当|应|须|需|请)(?:(?:确保|核实|核对|确认|查询|证明)|(?:投标人|供应商|响应人|本公司))?\s*$")
_CREDIT_SUBJECT_CONDITION = re.compile(r"^(?:内)?的(?:投标人|响应人|供应商|企业)(?:可|方|才能)")
_CREDIT_QUERY_PROOF = re.compile(r"(?:信用|信(?:用中国|息公示系统)|失信).{0,18}(?:查询|公示|报告|截图|凭证|PDF)", re.I)
_CURRENT_PROJECT_QUERY = re.compile(r"本次|本项目|本标(?:段)?|当期")
_CHECKED_QUERY = re.compile(r"(?:已|经)(?:经办)?核[对验实]|核验(?:通过|确认)")
_CREDIT_FORM_TITLE = re.compile(r"[\u4e00-\u9fff]{0,25}(?:声明函|声明书|承诺函|承诺书)")
_CREDIT_TODO = re.compile(r"信用|信誉|失信|经营异常|行政处罚|不良行为|核签")


def _credit_assertions(raw):
    for clause in _QUAL_CLAUSE_BREAK.split(_norm(_visible_text(TODO_MARKER_RE.sub("", raw)))):
        for match in _CREDIT_CLAIM.finditer(clause):
            if (_CREDIT_NONFACT.search(clause[:match.start()])
                    or _CREDIT_SUBJECT_CONDITION.match(clause[match.end():])):
                continue
            categories = {match.lastgroup}
            if "penalty" in categories and "不良行为" in match[0]:
                categories.add("misconduct")
            yield categories, match[0], _compact(clause)


def _supported_credit_claims(loaded, authorizations):
    supported = set()
    for entry in authorizations:
        statement = _norm(entry["statement"])
        if _CREDIT_QUERY_PROOF.search(statement) and _CURRENT_PROJECT_QUERY.search(statement) and _CHECKED_QUERY.search(statement):
            for categories, _, _ in _credit_assertions(statement):
                supported.update(categories)
    for fact in getattr(loaded, "facts", ()):
        value = fact.get("value")
        if fact.get("status") != "verified_company_original" or not isinstance(value, str):
            continue
        text = _norm(f"{fact.get('label', '')} {value}")
        if not _CURRENT_PROJECT_QUERY.search(text):
            continue
        evidence_id = fact.get("evidence_id")
        original = loaded.evidence.get(evidence_id)
        if (not original or fact.get("source_sha256") != original["sha256"]
                or original["source_id"] not in fact.get("source_refs", ())
                or not _CREDIT_QUERY_PROOF.search(_norm(f"{original.get('title', '')} {original.get('description', '')}"))):
            continue
        try:
            loaded.evidence_image(evidence_id)
        except (OSError, ValueError):
            continue
        for categories, _, _ in _credit_assertions(value):
            supported.update(categories)
    return supported


def _credit_form_title(text):
    label = _response_form_heading(text).strip("《》")
    return label if _CREDIT_FORM_TITLE.fullmatch(label) else None


def _credit_template_clauses(loaded):
    pages = {}
    for source_id, _, text in loaded.tender_pages():
        pages.setdefault(source_id, []).extend(text.splitlines())
    originals = list(pages.values())
    originals.extend([re.sub(r"\.docx$", "", source.get("title", ""), flags=re.I),
                      *(line for block in blocks for text in _docx_lines(block) for line in text.splitlines())]
                     for _, source, blocks in _official_docx(loaded))
    templates = {}
    for lines in originals:
        title, body = None, []
        for line in lines:
            if heading := _credit_form_title(line):
                title, body = heading, []
            elif title and _OUTSIDE_FORM_SLOT.search(_norm(line).strip()):
                templates.setdefault(title, set()).update(clause for _, _, clause in _credit_assertions("".join(body)))
                title = None
            elif title:
                body.append(line)
                if len(body) > 40:
                    title = None
    return templates


def _check_credit_claims(docs, loaded, authorizations, tender_compact, findings):
    supported = _supported_credit_claims(loaded, authorizations)
    bid = {"bid": docs.get("bid", [])}
    generated = []
    for _, key, loc, raw, ctx in _iter_doc_texts(bid, loaded_knowledge=loaded):
        claims = [claim for claim in _credit_assertions(raw)
                  if not claim[0] <= supported and not _match_is_original(claim[1], ctx)]
        if claims:
            generated.append((key, loc, ctx, claims))
    issues = "\n".join(text for _, _, _, text, _ in _iter_doc_texts({"issues": docs.get("issues", [])}))
    checklist = bool(_CREDIT_TODO.search(issues) and re.search(r"核[对实签验]|查[询验]|签章", issues))
    pending_sections = {}
    for key, blocks in bid["bid"]:
        for index, block in enumerate(blocks):
            if block["type"] not in {"heading", "title"} or not (title := _credit_form_title(block["text"])):
                continue
            start = index + 1
            end = next((n for n in range(start, len(blocks)) if blocks[n]["type"] in {"heading", "title"}), len(blocks))
            texts = [paragraph.get("text", "") for paragraph in blocks[start:end]]
            if (checklist and any(_OUTSIDE_FORM_SLOT.search(_norm(text).strip()) for text in texts)
                    and any(_CREDIT_TODO.search(todo[0]) for text in texts for todo in TODO_MARKER_RE.finditer(text))):
                pending_sections.update({(key, f"block:{n + 1}"): title for n in range(start, end)})
    templates = _credit_template_clauses(loaded) if loaded is not None and generated and pending_sections else {}
    for key, loc, ctx, claims in generated:
        exact = templates.get(pending_sections.get((key, loc)), ()) if ctx["type"] == "p" else ()
        headers = ctx.get("headers", ())
        col = ctx.get("col_index", 0) - 1
        label = _compact(headers[col]) if 0 <= col < len(headers) else ""
        source_standard = _EVALUATION_STANDARD.fullmatch(label) or label in {"招标要求", "采购要求", "招标原文", "资格要求"}
        if matched := next((claim for _, claim, clause in claims if clause not in exact and not (
                source_standard and clause in tender_compact and not re.search(r"本公司|我公司|我方|我司|本单位", clause))), None):
            findings.append({"doc": "bid", "key": key, "location": loc, "rule": "unverified_current_credit",
                             "matched": matched, "issue": f"本次缺少支持“{matched}”的当期信用查询凭证。",
                             "action": "综述和响应说明改写为待核事项。招标声明函保留原文、签章槽及经办核签待办。"})

    for key, blocks in bid["bid"]:
        for index, block in enumerate(blocks):
            if block["type"] != "issued_form":
                continue
            source_id = block["source_id"]
            form = getattr(loaded, "docx_blocks", {}).get(source_id, [])
            if not any(not categories <= supported for row in form for line in _docx_lines(row)
                       for categories, _, _ in _credit_assertions(line)):
                continue
            if checklist and any(_CREDIT_TODO.search(todo[0]) for todo in TODO_MARKER_RE.finditer(block.get("caption", ""))):
                continue
            findings.append({"doc": "bid", "key": key, "location": f"block:{index + 1}",
                             "rule": "unverified_credit_form_pending", "source_id": source_id,
                             "issue": "官方信用声明含当期信用结论，缺少原式核签待办。",
                             "action": "保留整件原式和签章槽，在表单说明及清单标明经办查取当期凭证后核签。"})


_QUOTE_CLAIM_CONTEXT_RE = re.compile(
    r"投标总价|投标报价|响应总价|响应报价|报价总价|总报价|报价金额|报价总额|含税总价|含税报价|"
    r"不含税总价|不含税报价|报价|总价"
)
_QUOTE_CLAIM_EXCLUDE_RE = re.compile(
    r"最高|限价|控制价|预算|概算|估算|评分|评审|评标|分值|满分|标准分|得分|权重|业绩|历史|类似项目?|案例|"
    r"中标|合同(?:金额|报价|总价|价格)|注册资本|注册资金|实收资本|保证金|投标有效期|有效期|单价|数量|上限|下限|"
    r"不超过|不得超过|不高于|不得低于|报价唯一|基准价|评标价|报价得分|价格分|示例|模板|原文"
)
_DELIVERY_CLAIM_CONTEXT_RE = re.compile(
    r"交货期|交货时间|交付期|交付时间|供货期|供货周期|工期|服务期限|服务期|履约期限|交货|交付|供货|到货|完工|竣工"
)
_DELIVERY_CLAIM_EXCLUDE_RE = re.compile(
    r"质保|保修|质量保证期|有效期|评分|评审|评标|分值|满分|标准分|得分|权重|业绩|历史|类似项目?|案例|中标|"
    r"合同金额|上限|不超过|不得超过|不高于|下限|提前.{0,8}(?:得|加)分|每.{0,8}得.{0,6}分|偏差|偏离|示例|模板|原文"
)
_CLAIM_PENDING_RE = re.compile(
    r"待(?:填|报|定|确认|核|决策|补|经办|编制|澄清|办|签)|由(?:经办|人员|投标人|响应人|供应商|采购人)|"
    r"留空|空槽|不填|不报价|是否|能否|另行|另定|商定|以.{0,8}为准|详见|见第|见附件|空白|_{2,}|＿{2,}|"
    r"不预估|不自评|不计分|暂不|暂缓|样例|示例"
)
_CLAIM_CONFLICT_RE = re.compile(r"口径|张力|冲突|争议|矛盾|澄清|能否|是否|原文两处|分批|暂定|待定")
_TENDER_REQUIREMENT_RE = re.compile(
    r"招标文件|采购文件|询比文件|比选文件|谈判文件|采购需求|用户需求|技术规格|采购人要求|招标人要求|"
    r"(?:投标人|响应人|供应商|报价人)(?:应|须|需|应当|必须)"
)
_SELF_COMMIT_RE = re.compile(r"我方|我公司|本公司|我司|本单位|投标人承诺|响应人承诺|供应商承诺|本投标人")
_LABEL_REQUIREMENT_RE = re.compile(
    r"招标要求|采购要求|招标文件|采购文件|原件|原文|评分标准|评审标准|评分项|评审因素"
)
_MONEY_TOKEN_RE = re.compile(
    r"(?<![\d.])(?:人民币\s*)?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(?P<unit>万元|元))?(?![\d.])(?!,\d)(?!\s*[%％‰])"
)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;!?！？\n，]|(?<!\d),(?!\d)")
_DURATION_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.年月])(?P<num>\d{1,3}(?:\.\d+)?|[一二三四五六七八九十百两]+)\s*"
    r"(?P<unit>个工作日|工作日|日历天|个月|月|周|天|日|年)(?![\d年月号])"
)


def _canonical_money(num: str, unit: str | None) -> str | None:
    try:
        value = Decimal(str(num).replace(",", ""))
    except Exception:
        return None
    if unit == "万元":
        value *= 10000
    if value <= 0:
        return None
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or None


def _canonical_duration(num_token: str, unit: str) -> str | None:
    raw = str(num_token).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        number = format(Decimal(raw).normalize(), "f") if "." in raw else str(int(raw))
    else:
        parsed = _parse_cn_or_arabic_num(raw)
        if parsed is None:
            return None
        number = str(parsed)
    unit = str(unit).strip()
    if unit in {"日", "天"}:
        unit = "天"
    elif unit in {"月", "个月"}:
        unit = "个月"
    return f"{number}{unit}" if unit else None


def _duration_claims(text: str):
    normed = _norm(text)
    results = []
    seen = set()
    for match in _DURATION_TOKEN_RE.finditer(normed):
        canonical = _canonical_duration(match.group("num"), match.group("unit"))
        if canonical and canonical not in seen:
            seen.add(canonical)
            results.append((canonical, match.group(0).strip()))
    return results


def _quote_amount_claims(text: str, *, allow_bare: bool = False, default_unit: str | None = None):
    normed = _norm(text)
    if default_unit is None:
        default_unit = "万元" if re.search(r"(?:（|\()\s*万元\s*(?:）|\))", normed) else "元"
    unit_hint = bool(re.search(r"(?:（|\()\s*(?:万元|元|人民币)\s*(?:）|\))", normed)) or "人民币" in normed
    results = []
    seen = set()
    for match in _MONEY_TOKEN_RE.finditer(normed):
        num, unit = match.group("num"), match.group("unit")
        if unit is None:
            if not (allow_bare or unit_hint):
                continue
            after = normed[match.end():match.end() + 1]
            if after and after not in "（(，,。；;：:）)】] \t":
                continue
            plain = num.replace(",", "")
            if re.fullmatch(r"(?:19|20)\d{2}", plain):
                continue
            unit = default_unit
        canonical = _canonical_money(num, unit)
        if canonical and canonical not in seen:
            seen.add(canonical)
            results.append((canonical, match.group(0).strip()))
    return results


def _split_claim_clauses(text: str):
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(_norm(text)) if part and part.strip()]


def _collect_commercial_values(texts):
    quotes: set[str] = set()
    deliveries: set[str] = set()
    for text in texts:
        for clause in _split_claim_clauses(text):
            if (_QUOTE_CLAIM_CONTEXT_RE.search(clause) and not _QUOTE_CLAIM_EXCLUDE_RE.search(clause)
                    and not _CLAIM_PENDING_RE.search(clause)):
                quotes.update(canonical for canonical, _ in _quote_amount_claims(clause, allow_bare=True))
            if (_DELIVERY_CLAIM_CONTEXT_RE.search(clause) and not _DELIVERY_CLAIM_EXCLUDE_RE.search(clause)
                    and not _CLAIM_PENDING_RE.search(clause) and not _CLAIM_CONFLICT_RE.search(clause)):
                deliveries.update(canonical for canonical, _ in _duration_claims(clause))
    return quotes, deliveries


def _authorized_commercial_values(loaded_knowledge, auth_compact: str):
    statements = []
    authorizations = getattr(loaded_knowledge, "authorizations", None) if loaded_knowledge is not None else None
    if isinstance(authorizations, (list, tuple)):
        for entry in authorizations:
            if isinstance(entry, dict) and isinstance(entry.get("statement"), str):
                statements.append(entry["statement"])
            elif isinstance(entry, str):
                statements.append(entry)
    if not statements and auth_compact:
        statements = [str(auth_compact)]
    return _collect_commercial_values(statements)


def _xlsx_commercial_lines(sheets):
    result = []
    for sheet in sheets:
        column_headers: dict[int, str] = {}
        for row in sheet["rows"]:
            cells = row.get("cells") or []
            result.append(_norm(_xlsx_values(row)))
            for index, cell in enumerate(cells, 1):
                raw_value = cell.get("value")
                if raw_value is None:
                    continue
                value = _norm(str(raw_value))
                if not value:
                    continue
                column = cell.get("column")
                column = column if isinstance(column, int) and column > 0 else index
                header = column_headers.get(column, "")
                looks_like_value = bool(
                    _duration_claims(value) or _quote_amount_claims(value, allow_bare=True)
                )
                if header and looks_like_value:
                    result.append(f"{header}\t{value}")
                if not looks_like_value:
                    column_headers[column] = value
    return result


def _tender_commercial_basis(loaded_knowledge, tender_compact: str):
    lines = []
    if loaded_knowledge is not None:
        pages = getattr(loaded_knowledge, "tender_pages", None)
        if callable(pages):
            try:
                for _, _, text in pages():
                    lines.extend(_norm(text).splitlines())
            except (AttributeError, KeyError, TypeError, ValueError):
                pass
        try:
            for _, _, blocks in _official_docx(loaded_knowledge):
                for block in blocks:
                    lines.extend(_norm(line) for line in _docx_lines(block))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        try:
            for _, sheets in _official_xlsx(loaded_knowledge):
                lines.extend(_xlsx_commercial_lines(sheets))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    if not lines and tender_compact:
        lines = [_norm(str(tender_compact))]
    return _collect_commercial_values(lines)


def _claim_kind_for_label(label: str):
    text = _norm(label)
    if not text or _LABEL_REQUIREMENT_RE.search(text):
        return None
    if _QUOTE_CLAIM_CONTEXT_RE.search(text) and not _QUOTE_CLAIM_EXCLUDE_RE.search(text):
        return "quote"
    if _DELIVERY_CLAIM_CONTEXT_RE.search(text) and not _DELIVERY_CLAIM_EXCLUDE_RE.search(text):
        return "delivery"
    return None


_TABLE_NON_CLAIM_HEADER_RE = re.compile(
    r"评分|分值|评审|评标|得分|满分|标准分|权重|页码|页次|序号|编号|税率|费率|比例"
)


def _table_claim_labels(ctx: dict):
    row = ctx.get("row")
    col = ctx.get("col_index")
    if not isinstance(row, (list, tuple)) or not isinstance(col, int) or col < 2:
        return []
    c_idx = col - 1
    headers = ctx.get("headers")
    header = ""
    if (ctx.get("row_index", 1) > 1 and isinstance(headers, (list, tuple))
            and 0 <= c_idx < len(headers)):
        header = _norm(str(headers[c_idx] or ""))
    if header:
        if _claim_kind_for_label(header):
            return [header]
        if (_QUOTE_CLAIM_EXCLUDE_RE.search(header) or _DELIVERY_CLAIM_EXCLUDE_RE.search(header)
                or _LABEL_REQUIREMENT_RE.search(header)
                or _TABLE_NON_CLAIM_HEADER_RE.search(header)):
            return []
    # Only the nearest non-empty cell to the left can label a key/value cell;
    # never scan every left cell (a row item such as "总报价" may belong to
    # another column and must not label a score or page-number cell).
    label = ""
    for index in range(c_idx - 1, -1, -1):
        if index < len(row):
            candidate = _norm(str(row[index] or ""))
            if candidate:
                label = candidate
                break
    return [label] if label else []


def _pair_quote_claims(value_text: str, label: str):
    normalized = _norm(value_text)
    if not normalized.strip() or _CLAIM_PENDING_RE.search(normalized) or _CLAIM_CONFLICT_RE.search(normalized):
        return []
    default_unit = "万元" if "万元" in _norm(label) else "元"
    claims = _quote_amount_claims(normalized, allow_bare=False, default_unit=default_unit)
    if not claims:
        claims = _quote_amount_claims(normalized, allow_bare=True, default_unit=default_unit)
    return claims


def _check_commercial_claims(doc, key, loc, raw_text, ctx, quote_auth, delivery_auth,
                             quote_basis, delivery_basis, findings, emitted):
    if doc != "bid":
        return
    visible = _norm(TODO_MARKER_RE.sub("", _visible_text(raw_text)))
    if not visible.strip():
        return

    def add_claim(rule, matched, kind, clause):
        signature = (loc, rule)
        if signature in emitted:
            return
        emitted.add(signature)
        if kind == "quote":
            findings.append({
                "doc": doc, "key": key, "location": loc, "rule": "unapproved_quote",
                "matched": matched[:80],
                "issue": f"未见项目报价决定或招标原件对应依据，却在《投标文件》中填报报价“{matched[:60]}”。",
                "action": "将报价改为【待办-P1：经办确认投标报价】；仅在项目明确决定或冻结招标依据授权该金额后填写。",
            })
        else:
            findings.append({
                "doc": doc, "key": key, "location": loc, "rule": "unapproved_delivery_commitment",
                "matched": matched[:80],
                "issue": f"未见项目决定或招标原件依据，却在《投标文件》中承诺交货期“{matched[:60]}”。",
                "action": "删除未授权交货期承诺，改为【待办-P3：经办确认交货期】并保留招标原文口径。",
            })

    def quote_allowed(canonical, matched):
        return canonical in quote_auth or canonical in quote_basis or _match_is_original(matched, ctx)

    def delivery_allowed(canonical, matched):
        return canonical in delivery_auth or canonical in delivery_basis or _match_is_original(matched, ctx)

    for clause in _split_claim_clauses(visible):
        if (_QUOTE_CLAIM_CONTEXT_RE.search(clause) and not _QUOTE_CLAIM_EXCLUDE_RE.search(clause)
                and not _CLAIM_PENDING_RE.search(clause)
                and not (_TENDER_REQUIREMENT_RE.search(clause) and not _SELF_COMMIT_RE.search(clause))):
            for canonical, display in _quote_amount_claims(clause, allow_bare=False):
                if not quote_allowed(canonical, display):
                    add_claim("unapproved_quote", display, "quote", clause)
                    break
        if (_DELIVERY_CLAIM_CONTEXT_RE.search(clause) and not _DELIVERY_CLAIM_EXCLUDE_RE.search(clause)
                and not _CLAIM_PENDING_RE.search(clause) and not _CLAIM_CONFLICT_RE.search(clause)
                and not (_TENDER_REQUIREMENT_RE.search(clause) and not _SELF_COMMIT_RE.search(clause))):
            durations = _duration_claims(clause)
            if len({canonical for canonical, _ in durations}) == 1:
                canonical, display = durations[0]
                if not delivery_allowed(canonical, display):
                    add_claim("unapproved_delivery_commitment", display, "delivery", clause)

    if ctx.get("type") in {"table_cell", "source_fill"}:
        for label in _table_claim_labels(ctx):
            kind = _claim_kind_for_label(label)
            if not kind:
                continue
            if kind == "quote":
                for canonical, display in _pair_quote_claims(visible, label):
                    if not quote_allowed(canonical, display):
                        add_claim("unapproved_quote", display, "quote", label)
                        break
            else:
                normalized = _norm(visible)
                if _CLAIM_PENDING_RE.search(normalized) or _CLAIM_CONFLICT_RE.search(normalized):
                    continue
                durations = _duration_claims(normalized)
                if len({canonical for canonical, _ in durations}) == 1:
                    canonical, display = durations[0]
                    if not delivery_allowed(canonical, display):
                        add_claim("unapproved_delivery_commitment", display, "delivery", label)


def _check_overreach(docs: dict, tender_compact: str, auth_compact: str, findings: list[dict], loaded_knowledge=None):
    quote_auth, delivery_auth = _authorized_commercial_values(loaded_knowledge, auth_compact)
    quote_basis, delivery_basis = _tender_commercial_basis(loaded_knowledge, tender_compact)
    emitted_commercial = set()
    for doc, key, loc, raw_text, ctx in _iter_doc_texts(docs, loaded_knowledge=loaded_knowledge):
        text = _norm(TODO_MARKER_RE.sub("", raw_text))
        if not text:
            continue

        # 1. Qualification overreach phrases
        for pat, msg in _OVERREACH_QUAL_PATTERNS:
            for m in pat.finditer(text):
                if _match_is_original(m.group(0), ctx):
                    continue
                if "claim" in pat.groupindex:
                    before_claim = _QUAL_CLAUSE_BREAK.split(text[:m.start("claim")])[-1]
                    negated = (_has_negation_before(before_claim, len(before_claim))
                               or before_claim.rstrip().endswith(("应", "须", "需")))
                else:
                    negated = _has_negation_before(text, m.start())
                if not negated:
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_qualification",
                        "matched": m.group(0), "issue": msg,
                        "action": "改为客观陈述已挂载候选与缺页情况，删除未经核验的资格满足结论。",
                    })
                    break

        # 2. Score overreach phrases
        for pat, msg in _OVERREACH_SCORE_PATTERNS:
            for m in pat.finditer(text):
                if not _has_negation_before(text, m.start()) and not _match_is_original(m.group(0), ctx):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_score",
                        "matched": m.group(0), "issue": msg,
                        "action": "删除自估分数与满分断言，仅保留招标评分规则并将本公司得分标为【待办-P1：经办核算】。",
                    })
                    break

        # 3. Table-cell specialized checks (self-score column & sensitive qualification status column)
        commercial_ctx = ctx
        ctx = _docx_fill_context(ctx, loaded_knowledge)
        if ctx.get("type") == "table_cell" and ctx["row_index"] > 1:
            headers = [_norm(h) for h in ctx.get("headers", [])]
            c_idx = ctx["col_index"] - 1
            col_header = headers[c_idx] if 0 <= c_idx < len(headers) else ""
            row_text = " ".join(_norm(c) for c in ctx.get("row", []))

            if _SELF_SCORE_COL_RE.search(col_header):
                if (not _PENDING_SCORE_CELL_RE.search(text) and _BARE_SCORE_CLAIM_RE.search(text)
                        and not _match_is_original(text, ctx)):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_self_score_cell",
                        "matched": text[:60],
                        "issue": f"自评/预估列（“{col_header}”）写入了确定或预估分值“{text[:40]}”，违反半成品不替人算分原则。",
                        "action": "将该自评单元格改为“【待办-P1：经办核算】”（或“待报价/待决策/待编”），不在稿中预填得分。",
                    })

            if _QUAL_STATUS_COL_RE.match(col_header) and _QUAL_SENSITIVE_ROW_RE.search(row_text):
                qual_text = re.sub(r"^(?:状态|结论|自检结论|核验结论|满足性)\s*[:：]\s*", "", text)
                if _BARE_QUAL_PASS_RE.match(qual_text) and not _match_is_original(text, ctx):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_qual_status_cell",
                        "matched": text[:40],
                        "issue": f"资格/评审自检表敏感项的状态栏直接填写了“{text}”，未体现待补件/待签章/待经办确认状态。",
                        "action": "改为具体现状（如“候选在册，缺签章页/待经办核验”或“文本在册，待签章”），不得直接标“满足/已具备”。",
                    })

            if not _SELF_SCORE_COL_RE.search(col_header) and not _QUAL_STATUS_COL_RE.match(col_header):
                left_text = " ".join(_norm(c) for c in ctx.get("row", [])[:c_idx])
                qual_label = re.search(r"资格条件|资格要求|资质要求|业绩要求|项目经理资格|资格审查", left_text)
                qual_cell = re.sub(r"^(?:状态|结论|是否满足|审查结果|核验结果)\s*[:：]\s*", "", text)
                if (qual_label and _BARE_QUAL_PASS_RE.match(qual_cell)
                        and not _match_is_original(text, ctx)):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_qualification",
                        "matched": text[:60],
                        "issue": f"“{qual_label[0]}”栏直接填了“{text[:40]}”，属于未经核验的资格满足结论。",
                        "action": "改为客观陈述候选材料与缺页/待核状态，不代为判定资格满足。",
                    })

        # 4. Unilateral conflict resolution / unapproved manufacturer identity / fabricated notice deadline
        identity = _UNILATERAL_MANUFACTURER_RE.search(text)
        if (doc == "bid" and identity and "制造商" not in auth_compact
                and not _has_negation_before(text, identity.start())
                and not _match_is_original(identity.group(0), ctx)):
            findings.append({
                "doc": doc, "key": key, "location": loc, "rule": "unapproved_identity",
                "matched": identity.group(0),
                "issue": "缺少公司本次明确决定时，不得仅凭营业执照经营范围宣称“拟以制造商身份响应”。",
                "action": "改为“【待办-P0：核实制造商或代理商响应身份】”，并在待办清单列为 P0 决策项。",
            })

        if _SIMULTANEOUS_SATISFY_RE.search(text) and "能否同时满足" not in text and "是否同时满足" not in text:
            m = _SIMULTANEOUS_SATISFY_RE.search(text)
            if not _has_negation_before(text, m.start()) and not _match_is_original(m.group(0), ctx):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unilateral_conflict_resolution",
                    "matched": m.group(0),
                    "issue": "招标条款存在冲突时，禁止自行宣称“两项同时满足”，须保留原文分歧并提请澄清。",
                    "action": "将冲突条款正文响应改为【待办-P3：采购人澄清后确认】，并在待办清单列明冲突原件物理页与澄清问句。",
                })

        if doc == "bid" and _FIRST_BATCH_COMMIT_RE.search(text):
            m = _FIRST_BATCH_COMMIT_RE.search(text)
            if ("首批" not in tender_compact and "首批" not in auth_compact
                    and not _has_negation_before(text, m.start()) and not _match_is_original(m.group(0), ctx)):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unapproved_delivery_commitment",
                    "matched": m.group(0),
                    "issue": "采购原件未写明“首批”交付划分且无公司授权决定，禁止在响应函/报价表/响应表中对外承诺首批交付时限。",
                    "action": "保留招标两处原文物理页与口径冲突提示，交付期填位改标【待办-P3：澄清后填写】。",
                })

        if doc == "bid" and (m := _NOTICE_DEADLINE_RE.search(text)):
            phrase = _compact(m.group(0))
            if (phrase not in tender_compact and phrase not in auth_compact
                    and not _has_negation_before(text, m.start()) and not _match_is_original(m.group(0), ctx)):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unapproved_delivery_commitment",
                    "matched": m.group(0),
                    "issue": f"采购原件未出现“{m.group(0)}”的起算约定且无公司决定，禁止擅自新增交付时限承诺。",
                    "action": "删除自行拟定的通知起算时限，改为引用原件分批要求并标【待办-P3：澄清后确认】。",
                })

        _check_commercial_claims(
            doc, key, loc, raw_text, commercial_ctx, quote_auth, delivery_auth, quote_basis, delivery_basis,
            findings, emitted_commercial)


_PRIORITY_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])P[0-3](?![A-Za-z0-9])")
_P0_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])P0(?![A-Za-z0-9])")
_P0_DESC_PREFIX_RE = re.compile(
    r"^\s*(?:(?:[（(]?\s*(?:[一二三四五六七八九十]+|\d{1,3})\s*[、.．)）]|[-*•·])\s*)*"
    r"[【\[（(]?\s*(?:待办\s*[-－—–]?\s*)?P0(?![A-Za-z0-9])"
    r"(?!\s*[/／、,，]\s*P[1-3])"
    r"\s*(?:[】\]）)])?\s*(?:[-－—–:：、.．]\s*)?(?P<rest>.*)$"
)
_ISSUE_EMPTY_COMPACT = frozenset({
    "", "无", "暂无", "待补充", "待补", "略", "无事项", "暂无事项", "不涉及", "无p0事项",
})
_ISSUE_LABEL_COMPACT = frozenset({
    "p0", "p1", "p2", "p3",
    "事项", "待办", "待办事项", "问题", "风险", "说明", "清单", "要求", "提示", "备注",
})
_ISSUE_LEAD_RE = re.compile(
    r"^(?:(?:以下|下列|如下)(?:为|是)?(?:p0|本级)?(?:事项|问题|风险|清单|内容|条目|待办)?"
    r"|(?:p0|本级)?(?:事项|问题|风险|清单|内容|条目|待办)(?:如下|如下所示)?)$"
)


def _substantive_issue_text(text: str | None) -> str:
    compact = _compact(text).replace(_compact(TODO_CLEAR_NOTICE), "")
    if compact in _ISSUE_EMPTY_COMPACT or compact in _ISSUE_LABEL_COMPACT or _ISSUE_LEAD_RE.fullmatch(compact):
        return ""
    return compact if len(compact) >= 2 else ""


def _issue_cell_content(cell) -> str:
    return _substantive_issue_text(_PRIORITY_TOKEN_RE.sub("", str(cell or "")))


def _p0_description_has_content(text: str) -> bool:
    match = _P0_DESC_PREFIX_RE.match(text)
    return bool(match and _substantive_issue_text(match.group("rest")))


def _p0_table_has_content(rows) -> bool:
    if not isinstance(rows, list) or len(rows) < 2:
        return False
    header = rows[0] if isinstance(rows[0], (list, tuple)) else []
    data_rows = [row for row in rows[1:] if isinstance(row, (list, tuple))]
    for col, cell in enumerate(header):
        if set(_PRIORITY_TOKEN_RE.findall(_norm(str(cell or "")))) == {"P0"}:
            if any(col < len(row) and _issue_cell_content(row[col]) for row in data_rows):
                return True
    for row in data_rows:
        cells = [str(cell or "") for cell in row]
        if not any(_issue_cell_content(cell) for cell in cells):
            continue
        for idx, cell in enumerate(cells):
            norm = _norm(cell)
            if set(_PRIORITY_TOKEN_RE.findall(norm)) != {"P0"}:
                continue
            if any(_issue_cell_content(other) for j, other in enumerate(cells) if j != idx):
                return True
            if _substantive_issue_text(_P0_TOKEN_RE.sub("", norm)):
                return True
    return False


def _issues_have_actual_p0(docs: dict) -> bool:
    for _key, blocks in docs.get("issues", []):
        p0_level: int | None = None
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in {"heading", "title"}:
                text = _norm(block.get("text"))
                level = block.get("level", 1)
                level = level if isinstance(level, int) else 1
                tokens = set(_PRIORITY_TOKEN_RE.findall(text))
                if tokens == {"P0"} and len(_compact(text)) < 80:
                    p0_level = level
                elif p0_level is not None and level > p0_level and not (tokens - {"P0"}):
                    if _substantive_issue_text(text):
                        return True
                else:
                    p0_level = None
                continue
            if kind == "table":
                rows = block.get("rows") or []
                if isinstance(rows, list) and len(rows) >= 2:
                    if p0_level is not None and any(
                        isinstance(row, (list, tuple)) and any(_issue_cell_content(c) for c in row)
                        for row in rows[1:]
                    ):
                        return True
                    if _p0_table_has_content(rows):
                        return True
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            norm = _norm(text)
            if p0_level is not None:
                other = set(_PRIORITY_TOKEN_RE.findall(norm)) - {"P0"}
                if not other and _substantive_issue_text(norm):
                    return True
            if _p0_description_has_content(norm):
                return True
    return False


def _check_p0_checklist_coverage(docs: dict, findings: list[dict], issues_key: str):
    has_full_p0 = False
    for _doc, _key, _loc, raw, _ctx in _iter_doc_texts({"bid": docs.get("bid", [])}):
        for match in TODO_MARKER_RE.finditer(_TODO_SEARCH_LITERAL.sub("", raw)):
            if match["priority"] == "P0" and not match.group("anchor"):
                has_full_p0 = True
                break
        if has_full_p0:
            break
    if not has_full_p0 or _issues_have_actual_p0(docs):
        return
    findings.append({
        "doc": "issues", "key": issues_key, "location": "document", "rule": "missing_p0_in_checklist",
        "issue": "《投标文件》正文存在完整 P0 待办事项，但《待办与风险清单》未列出实际 P0 事项（仅见清零提示、较低优先级事项或空 P0 标题）。",
        "action": "在《待办与风险清单》的 P0 部分逐条列明正文全部 P0 待办标记对应的具体事项、责任人与办理要求。",
    })


def _check_evidence_and_gaps(docs: dict, loaded_knowledge, findings: list[dict]):
    if loaded_knowledge is None:
        return
    pkg_idx = loaded_knowledge.package_index
    mounted_groups: list[str] = []
    used_issued_forms: set[str] = set()

    for doc, chapters in docs.items():
        for key, blocks in chapters:
            for b_idx, block in enumerate(blocks, 1):
                btype = block["type"]
                if btype == "group":
                    gid = block["group_id"]
                    if gid not in loaded_knowledge.groups:
                        findings.append({
                            "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                            "issue": f"引用了冻结清单中不存在的资料组 {gid}。", "action": "仅引用已冻结档案中的 group_id。",
                        })
                    elif doc == "bid":
                        mounted_groups.append(gid)
                elif btype == "evidence":
                    eid = block["evidence_id"]
                    if eid not in loaded_knowledge.evidence:
                        findings.append({
                            "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                            "issue": f"引用了冻结清单中不存在的公司原件 {eid}。", "action": "仅引用已冻结档案中的 evidence_id。",
                        })
                    elif doc == "bid":
                        mounted_groups.append(loaded_knowledge.evidence[eid]["group_id"])
                elif btype == "evidence_card":
                    if gid := block.get("group_id"):
                        if gid not in loaded_knowledge.groups:
                            findings.append({
                                "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                                "issue": f"引用了冻结清单中不存在的资料组 {gid}。", "action": "仅引用已冻结档案中的 group_id。",
                            })
                        elif doc == "bid":
                            mounted_groups.append(gid)
                    for eid in (block.get("evidence_ids") or []):
                        if eid not in loaded_knowledge.evidence:
                            findings.append({
                                "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                                "issue": f"引用了冻结清单中不存在的公司原件 {eid}。", "action": "仅引用已冻结档案中的 evidence_id。",
                            })
                        elif doc == "bid":
                            mounted_groups.append(loaded_knowledge.evidence[eid]["group_id"])
                elif btype == "image_grid":
                    for cell in (block.get("cells") or []):
                        if not isinstance(cell, dict):
                            continue
                        if gid := cell.get("group_id"):
                            if gid not in loaded_knowledge.groups:
                                findings.append({
                                    "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                                    "issue": f"引用了冻结清单中不存在的资料组 {gid}。", "action": "仅引用已冻结档案中的 group_id。",
                                })
                            elif doc == "bid":
                                mounted_groups.append(gid)
                        ceids = ([cell["evidence_id"]] if cell.get("evidence_id") else []) + list(cell.get("evidence_ids") or [])
                        for eid in ceids:
                            if eid not in loaded_knowledge.evidence:
                                findings.append({
                                    "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                                    "issue": f"引用了冻结清单中不存在的公司原件 {eid}。", "action": "仅引用已冻结档案中的 evidence_id。",
                                })
                            elif doc == "bid":
                                mounted_groups.append(loaded_knowledge.evidence[eid]["group_id"])
                elif btype == "issued_form":
                    sid = block["source_id"]
                    if sid not in loaded_knowledge.docx_rows:
                        findings.append({
                            "doc": doc, "key": key, "location": f"block:{b_idx}", "rule": "unknown_evidence",
                            "issue": f"引用了不存在的官方随附 DOCX {sid}。", "action": "核对 bid_sources_list 返回的 source_id。",
                        })
                    else:
                        used_issued_forms.add(sid)

    # Check mounted evidence critical known gaps are surfaced in issues (待办与风险清单)
    issues_text = "\n".join(text for _, _, _, text, _ in _iter_doc_texts({"issues": docs.get("issues", [])}))
    issues_compact = _compact(issues_text)
    if not issues_compact:
        findings.append({
            "doc": "issues", "key": "todo", "location": "document", "rule": "empty_checklist",
            "issue": "《待办与风险清单》缺少实质经办事项内容。",
            "action": "按 P0/P1/P2/P3 列出报价、签章、人选、缺页及招标条款冲突事项。",
        })
        return

    missing_stamp_groups = []
    missing_audit_groups = []
    missing_ss_groups = []
    for gid in dict.fromkeys(mounted_groups):
        card = pkg_idx.cards.get(gid)
        if not card:
            continue
        if card["kind"] == "performance" and not card["page_roles"].get("has_contract_stamp"):
            missing_stamp_groups.append(gid)
        elif card["kind"] == "financial_audit" and card.get("known_gaps"):
            missing_audit_groups.append(gid)
        elif card["kind"] == "personnel" and not card.get("has_recent_social_security"):
            missing_ss_groups.append(gid)

    first_issue_key = docs["issues"][0][0] if docs.get("issues") else "todo"
    _check_p0_checklist_coverage(docs, findings, first_issue_key)
    if missing_stamp_groups and not any(k in issues_compact for k in ("签章页", "签署页", "合同签章", "合同签署")):
        findings.append({
            "doc": "issues", "key": first_issue_key, "location": "document", "rule": "missing_gap_in_checklist",
            "issue": f"主稿挂载的业绩组（{', '.join(missing_stamp_groups[:6])}）缺少合同签章页，但《待办与风险清单》未列补扫合同签章页事项。",
            "action": "在《待办与风险清单》中明确列出须从合同正本补扫签章页的业绩清单。",
        })
    if missing_audit_groups and not any(k in issues_compact for k in ("附注", "执业证书", "审计机构", "审计单位")):
        findings.append({
            "doc": "issues", "key": first_issue_key, "location": "document", "rule": "missing_gap_in_checklist",
            "issue": f"主稿挂载的财务审计组（{', '.join(missing_audit_groups[:4])}）存在缺页（附注/审计机构证照），但《待办与风险清单》未提示核补。",
            "action": "在《待办与风险清单》中明确提示核查并补齐财务报表附注及审计机构证照。",
        })
    if missing_ss_groups and "社保" not in issues_compact:
        findings.append({
            "doc": "issues", "key": first_issue_key, "location": "document", "rule": "missing_gap_in_checklist",
            "issue": f"主稿挂载的人员组（{', '.join(missing_ss_groups[:6])}）缺少社保缴纳证明，但《待办与风险清单》未列补交社保事项。",
            "action": "在《待办与风险清单》中按招标原件口径明确列出拟投入人员的社保缴纳证明或劳动合同补件事项。",
        })

    # Conciseness sanity bound (avoid 60-page noisy dump)
    if len(issues_text) > 45_000:
        findings.append({
            "doc": "issues", "key": first_issue_key, "location": "document", "rule": "checklist_bloated",
            "issue": f"《待办与风险清单》正文达 {len(issues_text)} 字，过于冗长不利于经办人快速接手。",
            "action": "按 P0/P1/P2/P3 合并同类待办，控制在精简可读的 3～8 页内。",
        })


_UNREAD_PAGE_NUMBER = re.compile(
    r"(?:(?<![A-Za-z0-9])P\s*(?P<p>\d+)(?:\s*[-~—–～至]\s*P?\s*(?P<p_end>\d+))?(?![\dA-Za-z])"
    r"|第\s*(?P<page>\d+)(?:\s*页?\s*[-~—–～至]\s*第?\s*(?P<page_end>\d+))?\s*页)", re.I
)
_REVIEW_UNREAD_ORIGINAL = re.compile(r"核[对实查验]|复核|查[阅看验]|比对|审阅")


def _check_unread_ocr_pages(docs, loaded, findings):
    unread = getattr(loaded, "unread_ocr_pages", {})
    if not any(unread.values()):
        return
    issues = docs.get("issues", [])
    items = [_norm(text) for _, _, _, text, context in _iter_doc_texts({"issues": issues})
             if context["type"] in {"p", "heading"}]
    items.extend(_norm(" ".join(row)) for _, blocks in issues for block in blocks if block["type"] == "table"
                 for row in block["rows"])
    actions = [clause for item in items for clause in re.split(r"[。；;\n]", item)
               if _REVIEW_UNREAD_ORIGINAL.search(clause) and re.search(r"原件|原图|扫描件", clause)]
    titles = [_compact(re.sub(r"\.pdf$", "", row["title"], flags=re.I)) for row in loaded.pdf_rows.values()]
    for source_id, pages in unread.items():
        if not pages:
            continue
        title = loaded.pdf_rows[source_id]["title"]
        source_token = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(source_id)}(?![A-Za-z0-9_-])")
        name = _compact(re.sub(r"\.pdf$", "", title, flags=re.I))
        covered = []
        for action in actions:
            if not (source_token.search(action) or name and titles.count(name) == 1 and name in _compact(action)):
                continue
            for match in _UNREAD_PAGE_NUMBER.finditer(action):
                first = int(match["p"] or match["page"])
                last = int(match["p_end"] or match["page_end"] or first)
                covered.append((first, last))
        for page in sorted(pages):
            if any(first <= page <= last for first, last in covered):
                continue
            findings.append({"doc": "issues", "key": issues[0][0] if issues else "todo",
                             "location": f"tender:{source_id}:page:{page}", "rule": "unread_ocr_page_missing_in_checklist",
                             "severity": "mandatory_submission", "source_id": source_id, "pages": [page],
                             "issue": f"《{title}》物理第 {page} 页没有可用转录，清单缺少原件核对事项。",
                             "action": f"在清单写明【待办-P2：核对《{title}》物理第 {page} 页的扫描原件】。"})


_EVALUATION_TITLE = re.compile(
    r"(?P<scope>[\u4e00-\u9fffA-Za-z/·]{0,14}?)(?:详细评审|详细评分|详评|评分|评审)(?:标准|细则)?表"
)
_EVALUATION_ITEM = re.compile(r"(?:(?:评审|评分|评价|评标|评估|考核|审查|检查)(?:项目(?:名称)?|细?项|因素|要素|内容|指标|因子)|审查项)")
_EVALUATION_STANDARD = re.compile(r"(?:(?:评审|评分|评价|评标|计分|打分|审查)?(?:标准|细则|规则|办法|依据)(?:及说明)?|评审要求)")
_EVALUATION_SCORE = re.compile(r"(?:标准分(?:值)?|分数|分值|满分|最高分(?:值)?|权重(?:分值|占比)?|得分|分)")
_EVALUATION_POSITION = re.compile(
    r"(?:本稿|本册|本文|本文件|投标文件|响应文件)?(?:中的?)?(?:对应|所在|响应|证明材料|评审)?"
    r"(?:位置(?:与|及)?页码|页码(?:与|及)?位置|位置|页码|导航|索引|章节(?:与|及)?页码|正文章节|正文|章节)"
)
_EVALUATION_SEPARATOR = re.compile(r"\t+|[|│¦]| {2,}")
_EVALUATION_ROW_NUMBER = re.compile(r"(?:\d+(?:[.．]\d+)*|[一二三四五六七八九十]+)[、.．)）]?")
_EVALUATION_TOTAL = re.compile(r"(?:合计|总计|小计|总分|总得分|说明|备注)(?:[：:].*)?")
_EVALUATION_DIMENSION_COL = re.compile(r"(?:评审|评分|评价)?(?:维度|类别|部分)")
_EVALUATION_NAV_TITLE = re.compile(
    r"(?P<scope>[\u4e00-\u9fffA-Za-z]{0,14}?)(?:详细)?(?:评审|评分|评价)?(?:标准|细则|一览)?表?(?:逐项|逐条|汇总|分项|全量)?(?:导航|索引|对照)表?"
)
_EVALUATION_HEADING_NUMBER = re.compile(r"^(?:\d+(?:\.\d+)*[.、\s]+|[一二三四五六七八九十]+[、.])")
_EVALUATION_TABLE_PREFIX = re.compile(
    r"^(?:附表|表|附件)(?:\d+(?:[-.．之]\d+)*|[一二三四五六七八九十]+(?:之[一二三四五六七八九十]+)?)"
)
_SUBSECTION_NUMBER = re.compile(r"^(?:(?:参见|详见|见|对应位置[:：]?)\s*)?(?:第\s*)?(\d+\.\d+)(?!\d|\.\d)")
_PRELIMINARY_SCOPE = "初步评审"
_PRELIMINARY_TITLE = re.compile(
    r"(?:(?:初步|形式|资格|响应性|符合性)(?:评审|审查)|初评|初审)"
    r"(?:(?:标准|细则|一览)?(?:逐项|逐条|汇总|分项|全量)?(?:(?:导航|索引|对照)?表(?:导航|索引|对照)?|(?:导航|索引|对照)))"
    r"(?:[/／兼及]废标一览表)?|废标一览表"
)
_PRELIMINARY_GROUP = re.compile(r"(?:初步|形式|资格|响应性|符合性)(?:评审|审查)(?:标准|要求)?")
_PRELIMINARY_NAV_KEYWORDS = ("初步", "初审", "初评", "形式", "资格", "响应性", "符合性")


def _evaluation_dimension(line):
    cleaned = re.sub(r"\([^()]*\)", "", _norm(line))
    text = _compact(_EVALUATION_HEADING_NUMBER.sub("", cleaned))
    text = _EVALUATION_TABLE_PREFIX.sub("", text)
    if _PRELIMINARY_TITLE.fullmatch(text):
        return _PRELIMINARY_SCOPE
    match = _EVALUATION_TITLE.fullmatch(text)
    if not match or text in {"评审表", "评分表"}:
        return None
    scope = re.sub(r"(?:部分|分项|标段|标|组)$", "", match["scope"])
    if scope in {"价格", "报价", "投标价格", "投标报价"}:
        return "价格"
    if any(word in scope for word in ("初步", "初审", "资格", "符合性", "形式", "自评")):
        return "excluded"
    if any(word in scope for word in ("关于", "详见", "参见", "附见", "见下", "应附", "详见附件")):
        return None
    return scope or "详细评审"


def _evaluation_navigation_dimension(line):
    cleaned = re.sub(r"\([^()]*\)", "", _norm(line))
    text = _EVALUATION_HEADING_NUMBER.sub("", cleaned)
    dimension = _evaluation_dimension(text)
    if dimension == _PRELIMINARY_SCOPE:
        return dimension
    stripped = _EVALUATION_TABLE_PREFIX.sub("", _compact(text))
    if match := _EVALUATION_NAV_TITLE.fullmatch(stripped):
        raw_scope = re.sub(r"(?:逐项|逐条|汇总|分项|全量)$", "", match["scope"])
        if "自评" in stripped or "自评" in raw_scope:
            return "excluded"
        if any(word in raw_scope for word in _PRELIMINARY_NAV_KEYWORDS):
            return _PRELIMINARY_SCOPE
        return _evaluation_dimension(raw_scope + "详细评分表")
    return dimension


def _evaluation_parts(text):
    parts = [(None, [])]
    for line in text.splitlines():
        title = _evaluation_dimension(line.strip(" |│¦"))
        if title:
            parts.append((title, []))
        else:
            parts[-1][1].append(line)
    return parts


def _evaluation_columns(rows, *, navigation=False, preliminary=False):
    required = ((_EVALUATION_ITEM, _EVALUATION_POSITION) if navigation else
                (_EVALUATION_ITEM, _EVALUATION_STANDARD) if preliminary else
                (_EVALUATION_ITEM, _EVALUATION_STANDARD, _EVALUATION_SCORE))
    for index, row in enumerate(rows[:6]):
        labels = [_compact(re.sub(r"\([^()]*\)$", "", _norm(value))) for value in row]
        columns = [next((c for c, label in enumerate(labels) if pattern.fullmatch(label)), None)
                   for pattern in required]
        if None not in columns and len(set(columns)) == len(columns):
            if preliminary and not navigation:
                item, standard = columns
                # A merged item header can cover both a category and its individual item column.
                if item + 1 < standard and not labels[item + 1] and any(
                        len(tail) > item + 1 and _PRELIMINARY_GROUP.fullmatch(_compact(tail[item]))
                        and _norm(tail[item + 1]) for tail in rows[index + 1:]):
                    columns[0] = item + 1
            return index, columns
    if navigation:
        for index, row in enumerate(rows[:6]):
            labels = [_compact(re.sub(r"\([^()]*\)$", "", _norm(value))) for value in row]
            item = next((c for c, label in enumerate(labels) if _EVALUATION_ITEM.fullmatch(label)), None)
            if item is None:
                continue
            ref_counts = {}
            for tail in rows[index + 1:]:
                for c, cell in enumerate(tail):
                    if c == item:
                        continue
                    text = str(cell or "")
                    if _LINK_RE.search(text) or _REF_RE.search(text):
                        ref_counts[c] = ref_counts.get(c, 0) + 1
            if ref_counts:
                best_col = max(ref_counts, key=lambda c: (ref_counts[c], c))
                return index, [item, best_col]
    return None


def _banner_section_text(row):
    cells = [str(value or "").strip() for value in row if str(value or "").strip()]
    if not cells:
        return None
    if len(cells) == 1 or len(set(cells)) == 1:
        return cells[0]
    if any(_LINK_RE.search(cell) or _REF_RE.search(cell) for cell in cells):
        return None
    first = cells[0]
    tail = set(cells[1:])
    if len(tail) == 1:
        repeated = next(iter(tail))
        if repeated in first and (
            _evaluation_navigation_dimension(first)
            or _evaluation_dimension(repeated + "表")
            or _evaluation_dimension(repeated + "评分表")
        ):
            return first
    return None


def _evaluation_item_name(value):
    name = re.sub(r"\s+", "", _norm(value))
    name = re.sub(r"\((?:满分|最高|标准分)?\d+(?:\.\d+)?分\)$", "", name)
    name = re.sub(r"^(?:\(\d+\)|\d+[.、]|[一二三四五六七八九十]+[、.])", "", name)
    name = re.sub(r"^(?:初步|形式|资格|响应性|符合性)(?:评审|审查)(?:标准|要求)?[—–\-:：·/／]+(?=.{2,})", "", name)
    return name


def _evaluation_items(rows, columns):
    item, standard = columns[:2]
    names = []
    for row in rows:
        if len(row) <= max(columns) or not _norm(row[standard]):
            continue
        name = _evaluation_item_name(row[item])
        if (2 <= len(name) <= 80 and not _EVALUATION_TOTAL.fullmatch(name)
                and not _EVALUATION_ITEM.fullmatch(_compact(name))
                and not _EVALUATION_ROW_NUMBER.fullmatch(name)
                and not _evaluation_dimension(name)):
            names.append(name)
    return names


def _evaluation_text_rows(lines, header, columns):
    rows = []
    for line in lines:
        cells = _EVALUATION_SEPARATOR.split(line.strip(" |│¦\t"))
        if len(cells) != len(header) and len(header) == 4 and columns == [1, 2, 3]:
            inline = re.fullmatch(r"(\d+[.、]?)\s+(\S{2,40})\s+(.+)\s+(\d+(?:\.\d+)?(?:分|%)?)", line.strip())
            cells = list(inline.groups()) if inline else []
        if len(cells) == len(header) and not all(re.fullmatch(r"[-:]+", cell.strip()) for cell in cells):
            rows.append(cells)
    return rows


def _evaluation_text_grid(lines, attested_shapes=(), *, preliminary=False):
    """Use text rows only when separators or aligned serial/item/score fields recover the columns."""
    for index, line in enumerate(lines):
        header = _EVALUATION_SEPARATOR.split(line.strip(" |│¦\t"))
        if len(header) <= 1:
            header = line.split()
        match = _evaluation_columns([header], preliminary=preliminary)
        if not match:
            continue
        columns = match[1]
        return header, columns, _evaluation_text_rows(lines[index + 1:], header, columns)
    for shape in attested_shapes:
        header = shape["headers"]
        if len(header) == shape["column_count"] and (match := _evaluation_columns([header], preliminary=preliminary)):
            return header, match[1], _evaluation_text_rows(lines, header, match[1])
    return None


def _evaluation_native_dimensions(parts, tables, previous):
    """Associate geometry-backed score grids with nearby ordered captions."""
    captions = [(scope, _compact("\n".join(lines))) for scope, lines in parts if scope]
    with_header = [(scope, text) for scope, text in captions
                   if _EVALUATION_ITEM.search(text) and _EVALUATION_STANDARD.search(text)]
    if len(with_header) == len(tables):
        return [scope for scope, _ in with_header]
    if len(captions) == len(tables):
        return [scope for scope, _ in captions]
    if not captions and previous and len(tables) == 1:
        return [previous[0]]
    result = []
    for _, names in tables:
        prefixes = [_compact(name)[:4] for name in names]
        matches = [scope for scope, text in captions if any(prefix in text for prefix in prefixes)]
        result.append(matches[0] if len(matches) == 1 else None)
    return result


def _evaluation_continuation(grid, previous):
    _, columns, widths, last_number = previous
    more_widths = grid.get("widths", [])
    rows = grid["rows"]
    if (not widths or not more_widths or len(more_widths) != len(widths)
            or any(abs(a / sum(widths) - b / sum(more_widths)) > 0.06 for a, b in zip(widths, more_widths))
            or not rows or len(rows[0]) <= max(columns)):
        return []
    first = rows[0]
    sequence = next((_compact(row[0]) for row in rows if _compact(row[0]).isdigit()), None)
    if sequence and (last_number is None or int(sequence) != last_number + 1):
        return []
    if not sequence and (any(_norm(first[c]) for c in (0, *columns[::2]))
                         or not _norm(first[columns[1]])):
        return []
    return rows


def _evaluation_serials(rows):
    return [int(number) for row in rows if (number := _compact(row[0])).isdigit()]


def _evaluation_sources(loaded_knowledge):
    """Collect confirmed item labels and their original frozen source positions."""
    tables = {}

    def register(scope, source_id, position, names, *, unit="pages"):
        if not scope or scope == "excluded":
            return
        entry = tables.get(scope)
        items = {_compact(name): name for name in names}
        if entry is None and items:
            entry = tables.setdefault(scope, {"items": {}, "sources": {}})
        if entry is None:
            return
        where = entry["sources"]
        locations = (source_id, unit)
        if locations in where or items.keys() - entry["items"].keys():
            where.setdefault(locations, set()).add(position)
        for key, name in items.items():
            entry["items"].setdefault(key, name)

    previous = text_previous = None
    for source_id, page, text in loaded_knowledge.tender_pages():
        carry = previous[2] if previous and previous[:2] == (source_id, page - 1) else None
        text_carry = text_previous[2:] if text_previous and text_previous[:2] == (source_id, page - 1) else None
        previous = text_previous = None
        parts = _evaluation_parts(text)
        if not any(scope and scope != "excluded" for scope, _ in parts) and carry is None and text_carry is None:
            continue
        ocr = getattr(loaded_knowledge, "tender_ocr", {}).get(source_id, {})
        read_grids = getattr(loaded_knowledge, "_page_grids", None)
        grids = read_grids(page, source_id) if read_grids is not None and page not in ocr else []
        has_preliminary = any(scope == _PRELIMINARY_SCOPE for scope, _ in parts) or (
            carry is not None and carry[0] == _PRELIMINARY_SCOPE)
        scored = []
        for grid in grids:
            rows = grid["rows"]
            if header := (_evaluation_columns(rows) or (has_preliminary and _evaluation_columns(rows, preliminary=True))):
                index, columns = header
                body = rows[index + 1:]
                names = _evaluation_items(body, columns)
                scored.append(((columns, grid.get("widths", []), body), names))
            elif carry and not scored and (more := _evaluation_continuation(grid, carry)):
                scope, columns, _, _ = carry
                register(scope, source_id, page, _evaluation_items(more, columns))
                numbers = _evaluation_serials(more)
                carry = (scope, columns, grid.get("widths", []), max(numbers) if numbers else carry[3])
                previous = (source_id, page, carry)
        dimensions = _evaluation_native_dimensions(parts, scored, carry)
        for scope, ((columns, widths, body), names) in zip(dimensions, scored):
            if not scope or not names or (len(columns) == 2 and scope != _PRELIMINARY_SCOPE):
                continue
            numbers = _evaluation_serials(body)
            if len(parts) == 1 and (not numbers or carry[3] is None or numbers[0] != carry[3] + 1):
                continue
            register(scope, source_id, page, names)
            previous = (source_id, page, (scope, columns, widths, max(numbers) if numbers else None))
        if text_carry:
            scope, header, columns, last_number = text_carry
            rows = _evaluation_text_rows(parts[0][1], header, columns)
            numbers = _evaluation_serials(rows)
            if numbers and numbers[0] == last_number + 1:
                register(scope, source_id, page, _evaluation_items(rows, columns))
                text_previous = (source_id, page, scope, header, columns, max(numbers))
        scored_parts = [scope for scope, _ in parts if scope]
        for scope, lines in parts:
            if not scope or scope in dimensions or scope == "excluded":
                continue
            shapes = ocr.get(page, {}).get("tables", []) if len(scored_parts) == 1 else []
            if text_grid := _evaluation_text_grid(lines, shapes, preliminary=scope == _PRELIMINARY_SCOPE):
                header, columns, rows = text_grid
                names = _evaluation_items(rows, columns)
                register(scope, source_id, page, names)
                numbers = _evaluation_serials(rows)
                if names and numbers:
                    text_previous = (source_id, page, scope, header, columns, max(numbers))

    for source_id, _, blocks in _official_docx(loaded_knowledge):
        scope = None
        for block in blocks:
            if block["type"] == "paragraph":
                if text := block["text"].strip():
                    scope = _evaluation_dimension(text)
                continue
            rows = block.get("rows", [])
            inner = next((name for row in rows[:6] for cell in row if (name := _evaluation_dimension(cell))), None)
            dimension = inner or scope
            if header := _evaluation_columns(rows, preliminary=dimension == _PRELIMINARY_SCOPE):
                index, columns = header
                register(dimension, source_id, block["block"], _evaluation_items(rows[index + 1:], columns), unit="blocks")
            scope = None
    for source_id, sheets in _official_xlsx(loaded_knowledge):
        for sheet in sheets:
            leading_rows = _xlsx_table_matrix(sheet["rows"][:6])
            name = sheet["name"]
            scope = _evaluation_dimension(name) or _evaluation_dimension(name + "表")
            if not (header := _evaluation_columns(leading_rows, preliminary=scope == _PRELIMINARY_SCOPE)):
                continue
            index, columns = header
            dimension = next((col for col, value in enumerate(leading_rows[index])
                              if _EVALUATION_DIMENSION_COL.fullmatch(_compact(value))), None)
            for row in sheet["rows"][index + 1:]:
                grid, = _xlsx_table_matrix([row])
                items = _evaluation_items([grid], columns)
                if not items:
                    continue
                if cell := next((cell for cell in row["cells"] if cell["column"] == columns[0] + 1), None):
                    row_scope = (_evaluation_dimension(grid[dimension] + "评分表")
                                 if dimension is not None and dimension < len(grid) and grid[dimension].strip()
                                 else None)
                    register(row_scope or scope or "详细评审", source_id, cell["coordinate"], items, unit="cells")
    return tables


def _xlsx_table_matrix(source_rows):
    width = max((cell["column"] for row in source_rows for cell in row["cells"]), default=0)
    rows = []
    for source_row in source_rows:
        row = [""] * width
        for cell in source_row["cells"]:
            row[cell["column"] - 1] = str(cell["value"]) if cell.get("value") is not None else ""
        rows.append(row)
    return rows


def _navigation_heading_anchors(chapters):
    parents = {}
    numbered = {}
    for key, blocks in chapters:
        parent = key
        parents.setdefault(key, set())
        for block in blocks:
            if block["type"] != "heading":
                continue
            level = block.get("level", 1)
            if level == 1:
                parent = block.get("anchor") or key
                parents.setdefault(parent, set())
            elif level == 2 and (anchor := block.get("anchor")):
                parents[parent].add(anchor)
                parents[key].add(anchor)
                if match := _SUBSECTION_NUMBER.match(_norm(block["text"])):
                    numbered.setdefault(match[1], set()).add(anchor)
    return parents, numbered


def _evaluation_row_problem(text, key, index, anchors, toc_anchors, parents, numbered):
    pages = set(_REF_RE.findall(text))
    link_matches = list(_LINK_RE.finditer(text))
    links = {match[1] for match in link_matches if match["label"].strip()}
    for ref in sorted(pages | links):
        if ref in toc_anchors:
            return ("toc_anchor", f"锚点 {ref} 为目录章本身或目录域，不能作为评分项的正文落点。",
                    "请改指封面、对应正文或编制说明子节锚点，文字链接和页码使用同一目标。")
        if ref not in anchors:
            return ("unknown_anchor", f"锚点 {ref} 在本稿中不存在。",
                    "请改指已有的正文或证明材料书签，或先在对应内容块设置书签。")
        if ref == key or anchors[ref] == (key, index):
            return ("self_reference", f"锚点 {ref} 指回本导航章或本表。",
                    "请改指实际正文或证明材料的位置，文字链接和页码使用同一目标。")
    if not (pages and links):
        missing = "可点击文字链接与页码域" if not (pages or links) else "可点击文字链接" if not links else "页码域"
        return ("missing_navigation_fields", f"位置单元格缺少{missing}。",
                "请在该格同时写入 [[link:anchor|子节名]] 与 [[page:anchor]]，指向同一实际书签。")
    if links != pages:
        return ("mismatched_targets", "跳转文字与页码目标不一致。", "将链接与对应页码指向同一实际子节书签。")
    labels = [(match[1], match["label"]) for match in link_matches]
    plain = _REF_RE.sub("", _LINK_RE.sub("", text))
    labels.extend((target, plain) for target in links)
    for target, label in labels:
        if target not in parents or not (match := _SUBSECTION_NUMBER.match(_norm(label))):
            continue
        number = match[1]
        choices = numbered.get(number, set())
        if choices and target not in choices:
            candidates = "、".join(sorted((choices & parents[target]) or choices))
            return ("section_anchor_too_broad", f"位置写明二级子节 {number}，链接和页码仍指向一级章 {target}。",
                    f"请将链接和页码改指二级子节 {number} 的书签 {candidates}。")
    return None


def _evaluation_navigation(docs, loaded_knowledge, sources, findings=None, *, rejected=None):
    chapters = docs.get("bid", [])
    toc_anchors = {key for key, blocks in chapters if any(block["type"] == "toc" for block in blocks)}
    toc_anchors.update(block["anchor"] for _, blocks in chapters for block in blocks
                       if block["type"] == "toc" and block.get("anchor"))
    anchors = {key: (key, None) for key, _ in chapters}
    anchors.update({block["anchor"]: (key, index) for key, blocks in chapters for index, block in enumerate(blocks)
                    if block.get("anchor") and block["type"] != "toc"})
    parents, numbered = _navigation_heading_anchors(chapters)
    scopes_by_item = {}
    for scope, table in sources.items():
        for item_name in table["items"]:
            scopes_by_item.setdefault(item_name, []).append(scope)
    linked = set()
    for key, blocks in chapters:
        scope = None
        for index, block in enumerate(blocks):
            kind = block["type"]
            if kind in {"title", "heading", "p"}:
                if found := _evaluation_navigation_dimension(block.get("text", "")):
                    scope = found
                elif kind in {"title", "heading"}:
                    scope = None
            source_allowed_slots = None
            source_orig_row_count = 0
            if kind == "table":
                rows = block.get("rows", [])
            elif kind == "source_table":
                try:
                    native = _read_source_table(loaded_knowledge, block)
                except (AttributeError, KeyError, ValueError):
                    continue
                rows = [list(row) for row in native["rows"]]
                source_orig_row_count = len(rows)
                if "block" in block and isinstance(native.get("fillable_slots"), list):
                    source_allowed_slots = {(slot["row"], slot["column"]) for slot in native["fillable_slots"]}
                for row, col, value in block.get("fills", []):
                    if 0 <= row < len(rows) and 0 <= col < len(rows[row]):
                        rows[row][col] = value
                for edit in block.get("cell_edits", []):
                    if isinstance(edit, list) and len(edit) == 4:
                        r0, c0, before, after = edit
                        if 0 <= r0 < len(rows) and 0 <= c0 < len(rows[r0]) and isinstance(before, str) and before:
                            cur = str(rows[r0][c0] or "").replace("\r\n", "\n")
                            b_norm = before.replace("\r\n", "\n")
                            if cur.count(b_norm) == 1:
                                rows[r0][c0] = cur.replace(b_norm, str(after or "").replace("\r\n", "\n"), 1)
                for extra_row in block.get("append_rows", []):
                    if isinstance(extra_row, list):
                        rows.append([str(c or "") for c in extra_row])
            else:
                continue
            header = _evaluation_columns(rows, navigation=True)
            leading = rows[:header[0] if header else 3]
            title_scope = next((found for row in leading for cell in row
                                if (found := _evaluation_navigation_dimension(cell))), scope)
            if header is None and title_scope == _PRELIMINARY_SCOPE:
                header = _evaluation_columns(rows, preliminary=True)
            if header:
                offset, (item, position) = header
                dimension = next((col for col, label in enumerate(rows[offset])
                                  if _EVALUATION_DIMENSION_COL.fullmatch(_compact(label))), None)
                broad_items = {}
                section_scope = title_scope
                for row_index, row in enumerate(rows[offset + 1:], offset + 2):
                    if (section := _banner_section_text(row)) is not None:
                        dimension_title = _evaluation_navigation_dimension(section)
                        dimension_label = _evaluation_dimension(section + "表") or _evaluation_dimension(section + "评分表")
                        if dimension_title or (not scopes_by_item.get(_compact(section)) and (
                                dimension_label in sources or dimension_label in {"商务", "技术", "价格", "excluded", _PRELIMINARY_SCOPE})):
                            section_scope = dimension_title or dimension_label
                            continue
                    if item >= len(row):
                        continue
                    name = _evaluation_item_name(row[item])
                    item_name = _compact(name)
                    if not item_name or _EVALUATION_TOTAL.fullmatch(name) or _EVALUATION_ROW_NUMBER.fullmatch(name):
                        continue
                    row_scope = section_scope
                    if dimension is not None and dimension < len(row) and _norm(row[dimension]):
                        row_scope = _evaluation_dimension(row[dimension] + "表") or _evaluation_dimension(row[dimension] + "评分表")
                    if row_scope == "excluded":
                        continue
                    preliminary = row_scope == _PRELIMINARY_SCOPE
                    if row_scope not in sources and not preliminary:
                        if row_scope in {"商务", "技术", "价格"} and title_scope in sources and title_scope != _PRELIMINARY_SCOPE:
                            row_scope = title_scope
                        else:
                            matches = scopes_by_item.get(item_name, [])
                            if row_scope in {"商务", "技术", "价格"}:
                                non_prelim = [s for s in matches if s != _PRELIMINARY_SCOPE]
                                row_scope = non_prelim[0] if len(non_prelim) == 1 else (matches[0] if len(matches) == 1 else None)
                            else:
                                row_scope = matches[0] if len(matches) == 1 else None
                    col = len(row) - 1 if preliminary or row_scope == _PRELIMINARY_SCOPE else position
                    text = row[col] if col < len(row) else ""
                    if (source_allowed_slots is not None
                            and 0 <= (row_index - 1) < source_orig_row_count
                            and (row_index - 1, col) not in source_allowed_slots):
                        # Locked non-empty original cell in a DOCX source_table (e.g. "示例：商务第2页")
                        # cannot legally be overwritten by fills; skip to avoid an impossible deadlock.
                        continue
                    if problem := _evaluation_row_problem(text, key, index, anchors, toc_anchors, parents, numbered):
                        if rejected is not None and row_scope is not None:
                            rejected.add((row_scope, item_name))
                        if findings is not None:
                            reason, issue, action = problem
                            findings.append({"doc": "bid", "key": key,
                                             "location": f"block:{index + 1}:row:{row_index}:col:{col + 1}",
                                             "rule": "review_navigation", "severity": "review_navigation",
                                             "reason": reason, "matched": name,
                                             "issue": f"评审项目《{name}》{issue}", "action": action})
                        continue
                    targets = set(_REF_RE.findall(text))
                    if len(targets) == 1 and len(parents.get(target := next(iter(targets)), ())) >= 2:
                        broad_items.setdefault(target, set()).add(name)
                    if row_scope is not None:
                        linked.add((row_scope, item_name))
                for target, names in broad_items.items():
                    if findings is not None and len(names) >= 3:
                        findings.append({"doc": "bid", "key": key, "location": f"block:{index + 1}:{target}",
                                         "rule": "review_navigation", "matched": "、".join(sorted(names)),
                                         "issue": f"{len(names)} 个评审项目均指向一级章 {target}，该章已有多个子节书签。",
                                         "action": "将各项目的跳转链接与页码指向对应子节或证明材料。"})
    return linked


def _skipped_navigation_hints(docs):
    hints = []
    for key, blocks in docs.get("bid", []):
        for index, block in enumerate(blocks):
            if block.get("type") != "table":
                continue
            rows = block.get("rows") or []
            if len(rows) < 2 or _evaluation_columns(rows, navigation=True) is not None:
                continue
            first_row = [str(cell or "").strip() for cell in rows[0]]
            has_item = any(_EVALUATION_ITEM.fullmatch(_compact(re.sub(r"\([^()]*\)$", "", _norm(c)))) for c in first_row)
            has_ref = any(_LINK_RE.search(str(c or "")) or _REF_RE.search(str(c or "")) for r in rows[1:] for c in r)
            if has_item or (key in {"toc", "review_index", "index", "review"} and has_ref):
                hints.append(f"{key} 第 {index + 1} 块表（表头：{' / '.join(first_row[:8])}）")
                if len(hints) >= 3:
                    return hints
    return hints


def _check_evaluation_index(docs, loaded_knowledge, findings):
    if loaded_knowledge is None:
        return
    sources = _evaluation_sources(loaded_knowledge)
    rejected = set()
    linked = _evaluation_navigation(docs, loaded_knowledge, sources, findings, rejected=rejected)
    skipped_hints = _skipped_navigation_hints(docs)
    chapters = docs.get("bid", [])
    toc_key = next((key for key, blocks in chapters if any(block["type"] == "toc" for block in blocks)), "toc")
    primary = _main_source_id(loaded_knowledge)
    for scope, table in sources.items():
        missing = [
            name for normalized, name in table["items"].items()
            if (scope, normalized) not in linked and (scope, normalized) not in rejected
        ]
        if not missing:
            continue
        positions = [{"source_id": source_id, unit: sorted(numbers)}
                     for (source_id, unit), numbers in table["sources"].items()]
        first = positions[0]
        source_id = first["source_id"]
        pages = first.get("pages", [])
        unit = "page" if pages else "block" if "blocks" in first else "cell"
        number = first[unit + "s"][0]
        ref = "tender" if source_id == primary else f"tender:{source_id}"
        origin = "；".join(
            f"{'招标原件' if source['source_id'] == primary else source['source_id']}"
            + ("物理页 " + "、".join(map(str, source["pages"])) if "pages" in source
               else " DOCX 块 " + "、".join(map(str, source["blocks"])) if "blocks" in source
               else " XLSX 单元格 " + "、".join(source["cells"]))
            for source in positions
        )
        hint_text = (
            f" 诊断：已跳过未识别到标准列头或双链接的候选表：{'；'.join(skipped_hints)}。"
            "推荐使用表头：序号 | 评审项目 | 评审标准 | 标准分 | 本稿对应位置与页码。"
            if skipped_hints else ""
        )
        findings.append({
            "doc": "bid", "key": toc_key, "location": f"{ref}:{unit}:{number}",
            "rule": "missing_evaluation_index_table", "severity": "review_navigation",
            "matched": "、".join(missing), "dimension": scope, "missing_items": missing,
            "source_id": source_id, "pages": pages, "sources": positions,
            "issue": f"{origin}的{scope}项目缺少有效的本稿导航：{'、'.join(missing)}。",
            "action": "请在目录后补齐对应评审导航表，保留原件评分项目、标准与分值口径。"
                      "逐项用 [[link:anchor|子节名]] 与 [[page:anchor]] 指向本稿实际位置，暂缓的技术项标记【待办-P1：技术正文待编】，不得代算得分。"
                      + hint_text,
        })


_RESPONSE_FORMAT_HEADING = re.compile(
    r"^(?:投标|响应|报价|应答|比选|申请|参选)文件[^。；]{0,18}格式(?:[^。；]{0,12})$"
)
_RESPONSE_PART = re.compile(r"^第\s*[0-9一二三四五六七八九十百]+\s*(?:章|篇|部分)\s*")
_RESPONSE_NUMBERING = re.compile(
    r"^(?:第\s*[0-9一二三四五六七八九十百]+\s*(?:章|节|篇|部分)\s*"
    r"|[0-9]+(?:\.[0-9]+)*(?:\s+|[、.](?![0-9])\s*)"
    r"|[一二三四五六七八九十百]+[、.]\s*|\([0-9一二三四五六七八九十百]+\)\s*)"
)


def _response_form_label(value):
    return re.sub(r"[^\w\u4e00-\u9fff]|_", "", _norm(value)).casefold()


def _response_form_heading(value):
    text = _RESPONSE_NUMBERING.sub("", _norm(value).strip())
    # A short editor note such as “（原件格式）” is not part of the issued heading.
    text = re.sub(r"\s*\((?:原件|原表|招标文件|采购文件|续)[^()]*\)\s*$", "", text)
    return _response_form_label(text)


def _response_form_windows(docs):
    flat = [(key, block) for key, blocks in docs.get("bid", []) for block in blocks]
    windows = {}
    for index, (key, block) in enumerate(flat):
        if block["type"] not in {"heading", "title"}:
            continue
        level = block.get("level", 1)
        stop = next((end for end in range(index + 1, len(flat))
                     if flat[end][1]["type"] in {"heading", "title"} and flat[end][1].get("level", 1) <= level),
                    len(flat))
        title = _response_form_heading(block.get("text", ""))
        candidates = [item for _, item in flat[index + 1:stop]
                      if item["type"] in {"source_table", "issued_form", "table"}]
        if title and candidates:
            windows.setdefault(title, []).append((key, candidates))
    return windows


def _response_form_source_groups(loaded_knowledge, windows):
    """Pair a source-page heading with the corresponding authored section."""
    in_format = {}
    previously_matched = {}
    for source_id, page, text in loaded_knowledge.tender_pages():
        lines = [line.strip() for line in _norm(text).splitlines() if line.strip()][:7]
        section_index = next((index + 1 for index, line in enumerate(lines[:3])
                              if _RESPONSE_FORMAT_HEADING.fullmatch(_response_form_heading(line))), 0)
        if section_index:
            in_format[source_id] = True
            previously_matched.pop(source_id, None)
        elif any(_RESPONSE_PART.match(line) and _response_form_heading(line) not in windows for line in lines[:2]):
            in_format[source_id] = False
            previously_matched.pop(source_id, None)
        if not in_format.get(source_id):
            continue

        matched_titles = list(dict.fromkeys(
            item for line in lines[section_index:]
            if (item := _response_form_heading(line)) in windows and len(windows[item]) == 1
        ))
        if matched_titles:
            previously_matched[source_id] = matched_titles[0]
            key = windows[matched_titles[-1]][0][0]
            seen = set()
            merged = []
            for title in matched_titles:
                for block in windows[title][0][1]:
                    if id(block) not in seen:
                        seen.add(id(block))
                        merged.append(block)
            yield source_id, page, key, merged
        elif any(re.match(r"^(?:续表|接上页|上页续|表续)", line) for line in lines[:2]):
            prev = previously_matched.get(source_id)
            if prev is not None and len(windows.get(prev, ())) == 1:
                key, blocks = windows[prev][0]
                yield source_id, page, key, blocks


def _preserves_response_form(native, rendered):
    expected, actual = native["rows"], rendered.get("rows", [])
    if not actual or len(actual[0]) != len(expected[0]):
        return False
    if min(len(expected), len(expected[0])) == 1 and len(actual) != len(expected):
        return False
    # Blank rows and serial numbers can be filled or extended. Fixed cell
    # labels must stay in their original column and relative row order.
    row_map = {}
    cursor = 0
    for expected_index, row in enumerate(expected):
        labels = [(index, text) for index, item in enumerate(row)
                  if (text := _response_form_label(item)) and not text.isdigit()]
        if not labels:
            continue
        matched = next(
            (idx for idx in range(cursor, len(actual))
             if all(index < len(actual[idx]) and text in _response_form_label(actual[idx][index])
                    for index, text in labels)),
            None,
        )
        if matched is None:
            return False
        row_map[expected_index] = matched
        cursor = matched + 1
    expected_merges = [tuple(box) for box in native.get("merges", ())]
    actual_merges = {tuple(box) for box in rendered.get("merges", ())}
    if len(actual) == len(expected) or min(len(expected), len(expected[0])) == 1:
        return set(expected_merges) <= actual_merges
    for r0, c0, r1, c1 in expected_merges:
        if (r0, c0, r1, c1) in actual_merges:
            continue
        height = r1 - r0
        mapped = row_map.get(r0)
        if mapped is not None and (mapped, c0, mapped + height, c1) in actual_merges:
            continue
        if mapped is None and any(a_r0 >= r0 and a_c0 == c0 and a_c1 == c1 and (a_r1 - a_r0) == height
                                  for a_r0, a_c0, a_r1, a_c1 in actual_merges):
            continue
        return False
    return True


def _is_pdf_page_border_frame(native, page, other_grids):
    """Detect outer PDF page-border frames (wrapping headings/instructions + page number)
    that PyMuPDF detects as a 2x1 or 2x2 grid but are NOT fillable response forms."""
    rows = native.get("rows") or []
    if not rows or len(rows) > 2:
        return False
    non_empty_cols = {
        c_idx
        for row in rows
        for c_idx, cell in enumerate(row)
        if str(cell or "").strip()
    }
    if len(non_empty_cols) > 1:
        return False
    all_text = "\n".join(str(cell or "").strip() for row in rows for cell in row if str(cell or "").strip())
    if not all_text:
        return False
    # Case 1: Outer wrapper box containing another real inner table's labels on the same page
    for other in other_grids:
        if other is native:
            continue
        other_labels = [
            lbl for r in other.get("rows") or [] for c in r
            if (lbl := _response_form_label(c)) and len(lbl) >= 2 and not lbl.isdigit()
        ]
        if len(other_labels) >= 2 and all(lbl in _response_form_label(all_text) for lbl in other_labels[:4]):
            return True
    # Case 2: 2-row single-column page frame whose bottom row is/ends with the physical page number
    # and whose top row is a multi-line heading/instruction block without tabular column headers.
    last_row_text = "\n".join(str(c or "").strip() for c in rows[-1] if str(c or "").strip()).strip()
    page_str = str(page)
    ends_with_page = (
        last_row_text == page_str
        or last_row_text.endswith(f"\n{page_str}")
        or bool(re.search(rf"(?:^|\s|第){re.escape(page_str)}\s*页?$", last_row_text))
    )
    if ends_with_page:
        first_row_lines = [ln.strip() for ln in "\n".join(str(c or "") for c in rows[0]).splitlines() if ln.strip()]
        if len(first_row_lines) >= 2:
            return True
    return False


def _docx_source_table_matches_native(native, docx_table):
    """Official DOCX source_table cloned directly from the tender already preserves native form geometry.
    PDF grid extraction occasionally adds a trailing blank row or merges differently from OOXML,
    so accept either strict form preservation or high fixed-label overlap."""
    trimmed_native = dict(native)
    n_rows = list(native.get("rows") or [])
    while len(n_rows) > 1 and not any(str(c or "").strip() for c in n_rows[-1]):
        n_rows.pop()
    trimmed_native["rows"] = n_rows
    if _preserves_response_form(native, docx_table) or _preserves_response_form(trimmed_native, docx_table):
        return True
    native_labels = list(dict.fromkeys(
        lbl for row in n_rows for cell in row
        if (lbl := _response_form_label(cell)) and len(lbl) >= 2 and not lbl.isdigit()
    ))
    if not native_labels:
        return False
    docx_joined = "\n".join(
        _response_form_label(cell) for row in docx_table.get("rows") or [] for cell in row
    )
    if not docx_joined:
        return False
    hits = sum(1 for lbl in native_labels if lbl in docx_joined)
    return hits >= max(1, int(len(native_labels) * 0.7 + 0.999))


def _check_native_response_forms(loaded_knowledge, docs, findings):
    read_grids = getattr(loaded_knowledge, "_page_grids", None)
    if not callable(read_grids):
        return
    windows = _response_form_windows(docs)
    if not windows:
        return
    main = (getattr(loaded_knowledge, "pdf_row", None) or {}).get("source_id")
    docx_blocks_map = getattr(loaded_knowledge, "docx_blocks", {}) or {}
    consumed = set()
    for source_id, page, key, blocks in _response_form_source_groups(loaded_knowledge, windows):
        raw = [draft for draft in blocks if draft["type"] == "table"]
        if not raw:
            continue
        page_grids = list(read_grids(page, source_id))
        docx_sources = []
        for blk in blocks:
            if blk["type"] != "source_table" or blk.get("block") is None:
                continue
            sid = blk.get("source_id")
            doc_blks = docx_blocks_map.get(sid, ())
            b_idx = blk.get("block")
            if isinstance(b_idx, int) and 1 <= b_idx <= len(doc_blks):
                cand = doc_blks[b_idx - 1]
                if cand.get("type") == "table":
                    docx_sources.append(cand)
        issued = [item for block in blocks if block["type"] == "issued_form"
                  for item in docx_blocks_map.get(block.get("source_id"), ())
                  if item["type"] == "table"]
        for number, native in enumerate(page_grids, 1):
            if _is_pdf_page_border_frame(native, page, page_grids):
                continue
            if any(item["type"] == "source_table" and item.get("source_id", main) == source_id
                   and item.get("page") == page and item.get("table") == number for item in blocks):
                continue
            if any(_docx_source_table_matches_native(native, dt) for dt in docx_sources):
                continue
            match = next((table for table in [*raw, *issued]
                          if id(table) not in consumed and _preserves_response_form(native, table)), None)
            if match is not None:
                consumed.add(id(match))
                continue
            rows, columns = len(native["rows"]), len(native["rows"][0])
            geometry = f"{rows}×{columns}"
            shapes = [f"{len(table['rows'])}×{len(table['rows'][0])}"
                      for table in raw if table.get("rows") and table["rows"][0]]
            shape_summary = "、".join(shapes[:5]) + (f"等 {len(shapes)} 张" if len(shapes) > 5 else "")
            location = f"tender:page:{page}:table:{number}" if source_id == main else f"tender:{source_id}:page:{page}:table:{number}"
            origin = "招标原件" if source_id == main else "招标附件"
            findings.append({
                "doc": "bid", "key": key, "location": location, "rule": "native_response_form_replaced",
                "severity": "mandatory_submission",
                "issue": f"{origin}物理第 {page} 页表 {number} 为 {geometry} 的原生响应表，本稿手写表（{shape_summary or '空表'}）未保留原件列次、关键表头或粘贴框布局。",
                "action": f"请用 source_table 复用物理第 {page} 页表 {number}，按 fillable_slots 只填原件允许的槽位；官方随附同一表式时可使用 issued_form。",
            })


_STANDALONE_WORD_FORM = re.compile(
    r"(?:开标一览表|(?:投标|报价|响应|应答|偏离|授权委托|身份|签章)"
    r"(?:函|书|声明|一览表|明细表|格式表|表)(?:格式|模板)?)$"
)
_OUTSIDE_FORM_SLOT = re.compile(
    r"^.{0,24}?(?:签字|签名|签章|盖章|公章|盖(?:单位|公司)章)(?:处|栏|位)?[)）】_：:\s。]*$"
    r"|^(?:[\w]{0,10})?日期(?:\s*[:：]|[\s_年月日（(]|$)|^[_\s]+年[_\s]+月[_\s]+日"
)


def word_response_attachments(loaded_knowledge):
    """Standalone official Word forms whose signing or dating slots are outside the grid."""
    primary = _main_source_id(loaded_knowledge)
    for source_id, source, blocks in _official_docx(loaded_knowledge):
        first_table = next((index for index, block in enumerate(blocks) if block["type"] == "table"), None)
        if source_id == primary or first_table is None:
            continue
        title = _response_form_heading(re.sub(r"\.docx$", "", source.get("title", ""), flags=re.I))
        leading = [_response_form_heading(line) for block in blocks[:first_table] for line in block["text"].splitlines()]
        if not any(_STANDALONE_WORD_FORM.search(label) for label in [title, *leading]):
            continue
        slots = [block["block"] for block in blocks if block["type"] == "paragraph" and any(
            _OUTSIDE_FORM_SLOT.search(_norm(line).strip()) for line in block["text"].splitlines())]
        if slots:
            yield source_id, slots


def _docx_table_mountable(loaded_knowledge, source_id, native, doc_cache) -> bool:
    """Return False when a DOCX table cannot be safely assembled by draft._prepared_docx_table."""
    body_index = native.get("body_index") if isinstance(native, dict) else None
    if body_index is None or not callable(getattr(loaded_knowledge, "tender_docx_bytes", None)):
        return True
    if source_id not in doc_cache:
        try:
            from io import BytesIO
            from docx import Document
            doc_cache[source_id] = Document(BytesIO(loaded_knowledge.tender_docx_bytes(source_id)))
        except Exception:
            doc_cache[source_id] = None
    original = doc_cache[source_id]
    if original is None:
        return True
    try:
        from docx.oxml.ns import qn
        if __package__:
            from . import draft
        else:
            import draft
        source_table = original.element.body[body_index]
        return source_table.tag == qn("w:tbl") and not draft._has_unsupported_rel(source_table, original)
    except Exception:
        return False


def _is_response_part_boundary_line(line: str) -> bool:
    stripped = _norm(line).strip()
    if not stripped or len(stripped) > 40:
        return False
    if stripped.endswith((";", ",", "、", "。", ":")) or "。" in stripped or ";" in stripped:
        return False
    if _TOC_DOT_LEADER_RE.search(stripped):
        return False
    return bool(_RESPONSE_PART.match(stripped))


def word_response_tables(loaded_knowledge):
    """Identify native DOCX tables inside an issued response-format section."""
    primary = _main_source_id(loaded_knowledge)
    doc_cache = {}
    for source_id, source, blocks in _official_docx(loaded_knowledge):
        title = _response_form_heading(re.sub(r"\.docx$", "", source.get("title", ""), flags=re.I))
        standalone = source_id != primary and bool(_STANDALONE_WORD_FORM.search(title))
        response_section = standalone or bool(_RESPONSE_FORMAT_HEADING.fullmatch(title))
        response_level = None
        for block in blocks:
            if block["type"] == "paragraph":
                level = block.get("heading_level")
                lines = _norm(block["text"]).splitlines()
                if any(_is_response_format_section_start(line)[0] for line in lines):
                    if not response_section:
                        response_section = True
                        response_level = level
                    elif level is not None and (response_level is None or level < response_level):
                        response_level = level
                elif response_section and not standalone and (
                    any(_is_response_part_boundary_line(line) for line in lines)
                    or (level is not None and response_level is not None and level <= response_level)
                ):
                    response_section = False
                    response_level = None
            elif block["type"] == "table" and response_section:
                if _docx_table_mountable(loaded_knowledge, source_id, block, doc_cache):
                    yield source_id, block["block"]


def _validate_source_table_edits(block, original_rows, *, fillable_allowed=None, pdf=False, deferred=None):
    """Validate fills/cell_edits against original cells with draft's edit semantics."""
    if __package__:
        from . import draft
    else:
        import draft
    fills = block.get("fills", []) or []
    if not isinstance(fills, list):
        raise ValueError()
    fill_coords = []
    for fill in fills:
        if not isinstance(fill, (list, tuple)) or len(fill) != 3:
            raise ValueError()
        row, col, text = fill
        if (type(row) is not int or type(col) is not int
                or not (0 <= row < len(original_rows) and 0 <= col < len(original_rows[row]))):
            raise ValueError()
        if not isinstance(text, str):
            raise ValueError()
        original_cell = original_rows[row][col]
        original_text = "" if original_cell is None else str(original_cell)
        if pdf:
            if original_text.strip():
                raise ValueError()
        elif fillable_allowed is not None and (row, col) not in fillable_allowed:
            raise ValueError()
        fill_coords.append((row, col))
    if len(fill_coords) != len(set(fill_coords)):
        raise ValueError()
    raw_edits = block.get("cell_edits", []) or []
    if not isinstance(raw_edits, list):
        raise ValueError()
    fill_set = set(fill_coords)
    edits_by_cell = {}
    for edit in raw_edits:
        if (not isinstance(edit, list) or len(edit) != 4
                or type(edit[0]) is not int or type(edit[1]) is not int):
            raise ValueError()
        er, ec, ebefore, eafter = edit
        if (er, ec) in fill_set or not (0 <= er < len(original_rows) and 0 <= ec < len(original_rows[er])):
            raise ValueError()
        if not isinstance(ebefore, str) or not ebefore or not isinstance(eafter, str):
            raise ValueError()
        edits_by_cell.setdefault((er, ec), []).append(
            (ebefore, eafter, f"source_table.cell_edits 第{er}行第{ec}列"))
    for (er, ec), ops in edits_by_cell.items():
        original_cell = original_rows[er][ec]
        original_text = "" if original_cell is None else str(original_cell)
        draft._apply_plain_text_edits(original_text, ops, deferred=deferred)


def _check_docx_response_tables(loaded_knowledge, docs, findings, *, root=None, approved_hashes=None):
    docx = {source_id: (source, blocks) for source_id, source, blocks in _official_docx(loaded_knowledge)}
    primary = _main_source_id(loaded_knowledge)
    bid = docs.get("bid", [])
    mounted = set()
    whole_attachments = set()
    doc_cache = {}
    if __package__:
        from . import clean_room as _clean_room
    else:
        import clean_room as _clean_room
    use_semantic_audit = _clean_room.has_semantic_audit_credential()
    pending_semantic: list[dict] = []

    def _enqueue_deferred(deferred_items, *, key, index, rule, extra_fields, issue_prefix, action, context):
        for item in deferred_items:
            pending_semantic.append({
                "id": f"{key}:block:{index}:{len(pending_semantic) + 1}",
                "location": item["label"],
                "before": item["before"],
                "after": item["after"],
                "pair_hash": item["pair_hash"],
                "fast_error": item.get("fast_error") or "",
                "context": context,
                "finding_base": {
                    "doc": "bid", "key": key, "location": f"block:{index}",
                    "rule": rule, **extra_fields, "action": action,
                },
                "issue_prefix": issue_prefix,
            })

    for key, blocks in bid:
        chapter_heading = next((str(b.get("text") or "").strip()[:60] for b in blocks if b.get("type") in {"heading", "title"}), key)
        for index, block in enumerate(blocks, 1):
            if block["type"] == "issued_form" and block.get("source_id") != primary:
                whole_attachments.add(block.get("source_id"))
            if block["type"] == "source_section":
                source_id = block.get("source_id")
                try:
                    if source_id not in docx:
                        raise ValueError("未知的招标 DOCX 来源编号")
                    sec_info = loaded_knowledge.docx_section_blocks(source_id, block.get("start_block"), block.get("end_block"))
                    if source_id not in doc_cache:
                        from io import BytesIO
                        from docx import Document
                        doc_cache[source_id] = Document(BytesIO(loaded_knowledge.tender_docx_bytes(source_id)))
                    if __package__:
                        from . import draft
                    else:
                        import draft
                    local_deferred = [] if use_semantic_audit else None
                    draft._prepared_docx_section(block, doc_cache[source_id], sec_info, deferred=local_deferred)
                    if local_deferred:
                        _enqueue_deferred(
                            local_deferred, key=key, index=index, rule="docx_source_section_invalid",
                            extra_fields={"source_id": source_id},
                            issue_prefix="source_section 克隆原段语义复核未通过",
                            action="核对 source_section.edits，确保仅替换模板占位/示范文字，不篡改招标固定条款、数字或单位。",
                            context=f"章节《{chapter_heading}》source_section 原段",
                        )
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    findings.append({
                        "doc": "bid", "key": key, "location": f"block:{index}",
                        "rule": "docx_source_section_invalid", "source_id": source_id,
                        "issue": f"source_section 克隆原段校验失败：{exc}",
                        "action": "用 bid_tender_docx 核对纯段落起止块号（不含表格）及 edits 中的唯一原文片段 before。",
                    })
                continue
            if block["type"] != "source_table":
                continue
            if "block" not in block:
                if not block.get("cell_edits") and not block.get("fills"):
                    continue
                try:
                    native = _read_source_table(loaded_knowledge, block)
                    original_rows = [list(row) for row in (native.get("rows") or [])]
                    if not original_rows:
                        raise ValueError()
                    local_deferred = [] if use_semantic_audit else None
                    _validate_source_table_edits(block, original_rows, pdf=True, deferred=local_deferred)
                    if local_deferred:
                        _enqueue_deferred(
                            local_deferred, key=key, index=index, rule="pdf_source_table_invalid",
                            extra_fields={
                                "source_id": block.get("source_id"),
                                "page": block.get("page"), "table": block.get("table"),
                            },
                            issue_prefix="PDF 原表 cell_edits 语义复核未通过",
                            action="仅在原格替换占位或示范文字，严禁改写招标固定数字、单位或条文。",
                            context=f"章节《{chapter_heading}》PDF原表",
                        )
                except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                    findings.append({
                        "doc": "bid", "key": key, "location": f"block:{index}",
                        "rule": "pdf_source_table_invalid",
                        "source_id": block.get("source_id"),
                        "page": block.get("page"), "table": block.get("table"),
                        "issue": "PDF 原表定位缺少有效冻结原表，或 fills/cell_edits 越界、改写了固定文字/单位/数字，或与填槽冲突。",
                        "action": "用投标原件核对 source_id/page/table；fills 仅填空白格，cell_edits 仅在原格原文上做唯一且不改固定文字/单位/数字的占位替换。",
                    })
                continue
            source_id, number = block.get("source_id"), block["block"]
            try:
                if source_id not in docx:
                    raise ValueError()
                native = loaded_knowledge.docx_table_block(source_id, number)
                if not _docx_table_mountable(loaded_knowledge, source_id, native, doc_cache):
                    findings.append({
                        "doc": "bid", "key": key, "location": f"block:{index}",
                        "rule": "docx_source_table_invalid", "source_id": source_id, "blocks": [number],
                        "issue": "该 DOCX 原表含外部链接或不可直接装配的关系部件，无法通过 source_table 装配。",
                        "action": "请改用普通 table 照录该表结构与表头内容，勿继续引用该 source_table。",
                    })
                    continue
                allowed = {(slot["row"], slot["column"]) for slot in native.get("fillable_slots", [])}
                original_rows = [list(row) for row in (native.get("rows") or [])]
                mounted.add((source_id, number))
                local_deferred = [] if use_semantic_audit else None
                _validate_source_table_edits(
                    block, original_rows, fillable_allowed=allowed, pdf=False, deferred=local_deferred
                )
                extra_rows = block.get("append_rows", [])
                if extra_rows:
                    expected_cols = len(native["rows"][0]) if native.get("rows") else 0
                    if not isinstance(extra_rows, list) or any(
                        not isinstance(r, list) or len(r) != expected_cols for r in extra_rows
                    ):
                        raise ValueError()
                if local_deferred:
                    _enqueue_deferred(
                        local_deferred, key=key, index=index, rule="docx_source_table_invalid",
                        extra_fields={"source_id": source_id, "blocks": [number]},
                        issue_prefix="DOCX 原表 cell_edits 语义复核未通过",
                        action="仅在原格替换占位或示范文字，严禁改写固定表头、单位或既定数字。",
                        context=f"章节《{chapter_heading}》DOCX原表块{number}",
                    )
            except (AttributeError, KeyError, TypeError, ValueError):
                findings.append({
                    "doc": "bid", "key": key, "location": f"block:{index}",
                    "rule": "docx_source_table_invalid", "source_id": source_id, "blocks": [number],
                    "issue": "DOCX 表格定位缺少有效冻结原表，填槽越过可填范围，或 cell_edits 改写了固定文字/单位/数字或引用先前编辑结果。",
                    "action": "用 bid_tender_docx 核对 source_id、表格块号和 fillable_slots，保留固定文字及合并区；cell_edits 均须基于原格原文定位。",
                })
                continue
        # Structural anti-duplication guard (zero keyword regex): if a chapter already clones a
        # tender source_section containing embedded OOXML textbox frames (<w:txbxContent>),
        # adding a placeholder-only image_grid in the same chapter duplicates pasting boxes.
        section_frames = []
        for blk in blocks:
            if blk.get("type") != "source_section":
                continue
            sid = blk.get("source_id")
            sb, eb = blk.get("start_block"), blk.get("end_block")
            if sid in docx and isinstance(sb, int) and isinstance(eb, int):
                for item in docx[sid][1][max(0, sb - 1):eb]:
                    if item.get("type") == "paragraph" and item.get("textbox_frames"):
                        section_frames.extend(item["textbox_frames"])
        if section_frames:
            for index, blk in enumerate(blocks, 1):
                if blk.get("type") != "image_grid":
                    continue
                cells = blk.get("cells") or []
                has_real_image = any(
                    isinstance(c, dict) and (c.get("evidence_id") or c.get("evidence_ids") or c.get("group_id"))
                    for c in cells
                )
                if not has_real_image:
                    preview = "、".join(dict.fromkeys(f[:24] for f in section_frames[:4]))
                    findings.append({
                        "doc": "bid", "key": key, "location": f"block:{index}",
                        "rule": "duplicate_paste_box_grid",
                        "issue": f"本章所克隆的招标原段已自带原件文本框粘贴框（{preview}），下方又追加了空白 image_grid，会导致证件粘贴框重复。",
                        "action": "删除多余的 image_grid，保留原件文本框粘贴框，并在下方用简洁红黄待办提醒经办粘贴扫描件即可。",
                    })
    if pending_semantic:
        verdicts, _audit_summary = _clean_room.audit_template_edits(pending_semantic, root=root)
        for rec in pending_semantic:
            verdict = verdicts.get(rec["id"]) or {}
            if verdict.get("decision") == "allow":
                if approved_hashes is not None:
                    approved_hashes.add(rec["pair_hash"])
            else:
                reason = verdict.get("reason") or rec["fast_error"] or "改写了招标固定文字、单位或既定数字"
                findings.append({
                    **rec["finding_base"],
                    "issue": f"{rec['issue_prefix']}（{rec['location']}：{reason}）。",
                })
    for source_id, number in word_response_tables(loaded_knowledge):
        if source_id not in whole_attachments and (source_id, number) not in mounted:
            findings.append({
                "doc": "bid", "key": bid[0][0] if bid else "forms", "location": f"tender:{source_id}:block:{number}",
                "rule": "missing_native_docx_response_form", "severity": "mandatory_submission",
                "source_id": source_id, "blocks": [number],
                "issue": f"招标 DOCX 第 {number} 块的响应原表尚未装配。",
                "action": f"调用 bid_tender_docx 核对第 {number} 块，再用 source_table 保留原表及可填槽。",
            })
    for source_id, slots in word_response_attachments(loaded_knowledge):
        if source_id not in whole_attachments:
            title = docx[source_id][0]["title"]
            findings.append({"doc": "bid", "key": bid[0][0] if bid else "forms",
                             "location": f"tender:{source_id}:block:{slots[0]}", "rule": "missing_issued_form_signature",
                             "severity": "mandatory_submission", "source_id": source_id, "blocks": slots,
                             "issue": f"《{title}》的指定表单在表外还有签章或日期段，主稿缺少整件原表装配。",
                             "action": "用 issued_form 整件装配，保留表外段落。已核字段用 replacements，未知字段保留待办。"})


def _canonical_amount(raw_num: str, unit: str | None) -> str | None:
    cleaned = raw_num.replace(",", "")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value <= 0:
        return None
    if unit == "万元":
        value *= 10000.0
    if value < 100.0:
        return None
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _extract_amount_canonicals(text: str, pattern=_AMOUNT_TOKEN_RE) -> set[str]:
    found: set[str] = set()
    normed = _norm(text)
    for m in pattern.finditer(normed):
        raw = m.group("num")
        unit = m.group("unit")
        canonical = _canonical_amount(raw, unit)
        if canonical:
            found.add(canonical)
    return found


_COMMERCIAL_TERMS = {
    "最高限价": re.compile(r"最高(?:(?:投标|响应|报价|采购))?(?:单价)?限价|最高(?:(?:投标|响应|报价))?折扣率"),
    "估算价": re.compile(r"估算(?:价|金额)"),
    "服务期限": re.compile(r"服务(?:期(?:限)?|周期)|履约期限|交货期|工期"),
}
_COMMERCIAL_NUMBER = re.compile(r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万元|元|%)?")
_COMMERCIAL_DURATION = re.compile(
    r"(?<![A-Za-z0-9_.年月])(?:\d+(?:\.\d+)?|[一二三四五六七八九十百两]+)"
    r"(?:个)?(?:工作日|日历天|月|年|日|天)(?![\d年月号])"
)
_COMMERCIAL_RANGE = re.compile(
    r"\d(?:\s*(?:万元|元|%|个?(?:工作日|日历天|月|年|日|天)))?\s*(?:至|到|[~～—–-])\s*\d"
)
_COMMERCIAL_HEADER_UNIT = re.compile(r"(?:\(|/)(万元|元|%|工作日|日历天|月|年|日|天)\)?$")


def _commercial_value(kind, text, label):
    clean = _norm(text)
    if kind == "服务期限":
        periods = _COMMERCIAL_DURATION.findall(clean)
        if len(periods) == 1:
            period = periods[0].replace("个", "")
            if period.endswith("日") and not period.endswith("工作日"):
                period = period.removesuffix("日") + "天"
            return "duration", period
        return None
    if not (match := _COMMERCIAL_NUMBER.search(clean)):
        return None
    value = match[0].replace(",", "").strip()
    if "万元" in value or (value[-1].isdigit() and "万元" in label):
        return "amount", Decimal(value.removesuffix("万元")) * 10000
    if "%" in value:
        return "rate", Decimal(value.removesuffix("%")) / 100
    if "元" in value:
        return "amount", Decimal(value.removesuffix("元"))
    number = Decimal(value)
    if "折扣率" in label and 0 < number <= 1:
        return "rate", number
    return "number", number


def _xlsx_commercial_cell(kind, display, label):
    clean = _norm(display)
    numbers = list(_COMMERCIAL_NUMBER.finditer(clean))
    if _COMMERCIAL_RANGE.search(clean) or (kind != "服务期限" and len(numbers) != 1):
        return None
    if numbers and numbers[0][0].strip() == clean and clean[-1].isdigit():
        unit = _COMMERCIAL_HEADER_UNIT.search(label)
        if unit is not None:
            display = clean + unit[1]
    if value := _commercial_value(kind, display, label):
        return value, display


def xlsx_commercial_terms(sheet):
    """Yield unambiguous (term, normalized value, physical cell, display value)."""
    columns = {}
    candidates = {}
    for row in sheet["rows"]:
        cells = {c["column"]: c for c in row["cells"] if c.get("value") is not None}
        text = _xlsx_values(row)
        declared = {}
        for column, cell in cells.items():
            label = _norm(str(cell["value"]))
            for kind, pattern in _COMMERCIAL_TERMS.items():
                if pattern.search(_compact(label)) and not _COMMERCIAL_NUMBER.search(label):
                    declared[column] = (kind, label)
        if len(declared) >= 2 or (declared and {"包号", "分标编号"} & {str(c["value"]) for c in cells.values()}):
            columns = declared
            continue
        if len(declared) == 1 and not columns:
            column, term = next(iter(declared.items()))
            if column + 1 in cells:
                columns_for_row = {column + 1: term}
            else:
                continue
        else:
            columns_for_row = columns
        for column, (kind, label) in columns_for_row.items():
            if (cell := cells.get(column)) is None:
                continue
            if kind == "最高限价" and "折扣率" in text and "折扣率" not in label:
                label = "折扣率 " + label
            if parsed := _xlsx_commercial_cell(kind, str(cell["value"]), label):
                value, display = parsed
                candidates.setdefault(kind, {}).setdefault(value, (cell["coordinate"], display))
    # A multi-package table may attest several different values, but cannot
    # establish which package the current draft represents on its own.
    for kind, values in candidates.items():
        if len(values) == 1:
            value, (where, display) = next(iter(values.items()))
            yield kind, value, where, display


def _commercial_matches(lines, kind, expected):
    for line in lines:
        clean = _norm(line)
        for match in _COMMERCIAL_TERMS[kind].finditer(clean):
            tail = re.split(r"[。；;]|\n", clean[match.end():match.end() + 85], maxsplit=1)[0]
            if _COMMERCIAL_RANGE.search(tail):
                continue
            value = _commercial_value(kind, tail, match[0])
            if value == expected:
                return True
            # A source may omit a unit. A literal-number match still
            # preserves the number without inferring a conversion.
            if expected[0] == "number" and value is not None and value[1] == expected[1]:
                return True
    return False


def _check_xlsx_commercial_coverage(docs, loaded_knowledge, findings):
    sources = list(_official_xlsx(loaded_knowledge))
    if not sources:
        return
    drafts = [text for _, _, _, text, _ in _iter_doc_texts(docs)]
    for _, chapters in docs.items():
        for _, blocks in chapters:
            for block in blocks:
                if block["type"] in {"table", "source_table"}:
                    drafts.extend(_commitment_clause_lines(block, loaded_knowledge))
    bid_key = docs["bid"][0][0] if docs.get("bid") else "quote"
    for source_id, sheets in sources:
        for sheet in sheets:
            for kind, value, location, display in xlsx_commercial_terms(sheet):
                if _commercial_matches(drafts, kind, value):
                    continue
                findings.append({
                    "doc": "bid", "key": bid_key, "location": f"tender:{source_id}:cell:{location}",
                    "rule": "missing_official_xlsx_commercial_term", "source_id": source_id, "cells": [location],
                    "issue": f"官方招标附件 {location} 的{kind}（{display}）未在主稿或风险清单落位。",
                    "action": "按单元格冻结原值、口径与标包写入相应商务段落，留出经办核填槽。",
                })


def _fixed_amount_sources(loaded_knowledge):
    for source_id, page, text in loaded_knowledge.tender_pages():
        yield source_id, "page", page, text
    for source_id, _, blocks in _official_docx(loaded_knowledge):
        for block in blocks:
            yield source_id, "block", block["block"], "\n".join(_docx_lines(block))
    for source_id, sheets in _official_xlsx(loaded_knowledge):
        for sheet in sheets:
            for row in sheet["rows"]:
                term = next((cell for cell in row["cells"] if _FIXED_FEE_TERM_RE.search(_norm(cell.get("value")))), None)
                if term is not None:
                    yield source_id, "cell", term["coordinate"], _xlsx_values(row)


def _check_mandatory_fixed_amounts(docs: dict, loaded_knowledge, findings: list[dict]):
    """Block publish when a tender page declares a veto-linked fixed/provisional amount absent from both docs."""
    if loaded_knowledge is None:
        return

    all_doc_text = "\n".join(text for _, _, _, text, _ in _iter_doc_texts(docs))
    covered_amounts = _extract_amount_canonicals(all_doc_text)
    explicitly_covered = _extract_amount_canonicals(all_doc_text, _EXPLICIT_CURRENCY_RE)
    first_bid_key = docs["bid"][0][0] if docs.get("bid") else "quote"

    for source_id, position_kind, position, source_text in _fixed_amount_sources(loaded_knowledge):
        page_text = _norm(source_text)
        if not page_text:
            continue
        if not (_FIXED_FEE_TERM_RE.search(page_text) and _VETO_MANDATORY_RE.search(page_text)):
            continue
        lines = [line.strip() for line in page_text.splitlines() if line.strip()]
        required_on_page: list[tuple[str, str]] = []
        seen_canon: set[str] = set()
        for idx, line in enumerate(lines):
            window = line if idx + 1 >= len(lines) else f"{line} {lines[idx + 1]}"
            if not _FIXED_FEE_TERM_RE.search(line):
                continue
            pattern = _AMOUNT_TOKEN_RE if position_kind == "page" else _EXPLICIT_CURRENCY_RE
            for m in pattern.finditer(window):
                raw_num = m.group("num")
                unit = m.group("unit")
                prefix = window[max(0, m.start() - 20):m.start()]
                suffix = window[m.end():m.end() + 4]
                # Skip dates/years/codes/percentages and overall control prices
                if re.match(r"^(?:年|月|日|%|％)", suffix):
                    continue
                if _CONTROL_PRICE_PREFIX_RE.search(prefix):
                    continue
                if unit is None:
                    # Without explicit 元/万元, require decimal or comma or >=1000 non-year integer on fee line
                    plain_num = raw_num.replace(",", "")
                    if plain_num.isdigit() and 1990 <= int(plain_num) <= 2099:
                        continue
                    if not ("," in raw_num or "." in raw_num or (plain_num.isdigit() and 1000 <= int(plain_num) <= 99_999_999)):
                        continue
                    # Avoid code columns like 01010100401001
                    if plain_num.startswith("0") or len(plain_num.split(".")[0]) >= 9:
                        continue
                canon = _canonical_amount(raw_num, unit)
                if not canon or canon in seen_canon:
                    continue
                seen_canon.add(canon)
                display = f"{raw_num}{unit or '元'}"
                required_on_page.append((canon, display))

        covered = covered_amounts if position_kind == "page" else explicitly_covered
        missing = [display for canon, display in required_on_page if canon not in covered]
        if missing:
            primary = source_id == _main_source_id(loaded_knowledge)
            source_label = "招标原件" if primary else f"招标附件（{source_id}）"
            if position_kind == "page":
                location = f"tender:page:{position}" if primary else f"tender:{source_id}:page:{position}"
                location_label = f"物理第 {position} 页"
                source_arg = "" if primary else f", source_id={source_id!r}"
                instruction = f"调用 bid_tender_page(page={position}{source_arg}) 核读该页全部内容及前后报价表"
            elif position_kind == "block":
                location = f"tender:{source_id}:block:{position}"
                location_label = f"DOCX 第 {position} 块"
                instruction = f"调用 bid_tender_docx(source_id={source_id!r}, block={position}) 核读原件前后块"
            else:
                location = f"tender:{source_id}:cell:{position}"
                location_label = f"XLSX 单元格 {position}"
                instruction = f"调用 bid_tender_xlsx(source_id={source_id!r}) 核读原工作表对应行"
            findings.append({
                "doc": "bid",
                "key": first_bid_key,
                "location": location,
                "rule": "missing_mandatory_fixed_amount",
                "matched": ", ".join(missing[:4]),
                "issue": (
                    f"{source_label}{location_label}载有与否决/不得更改条款关联的固定或暂估金额"
                    f"（{'、'.join(missing[:4])}），但《投标文件》与《待办与风险清单》均未列出该金额。"
                ),
                "action": (
                    f"请{instruction}，"
                    "在《投标文件》报价章保留对应固定/暂估金额及独立填报槽，并在《待办与风险清单》P0/P1 明列提醒。"
                ),
            })


_CN_NUM_MAP = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CONTINUATION_H1_RE = re.compile(
    r"[（(]\s*续(?:[一二三四五六七八九十百\d]+)?\s*[）)]|[\s—–\-:：]续[一二三四五六七八九十百\d]*$"
)
_PREAMBLE_H1_RE = re.compile(
    r"^(?:目录|投标文件目录|响应文件目录|报价文件目录|(?:评审|评标|评分)(?:索引|导航|对照))"
)
_SUB_ITEM_H1_RE = re.compile(r"^(?:\d+\.\d+(?:\.\d+)*\b|\([0-9一二三四五六七八九十百]+\))")
_NON_FORMAT_CHAPTER_KW = (
    "合同条款", "合同协议", "合同格式", "评标办法", "评审办法",
    "技术标准", "招标人要求", "采购人要求", "工程量清单",
    "投标人须知", "响应人须知", "招标公告", "采购公告",
)
_NOISE_PRESCRIBED_TITLE_RE = re.compile(
    r"^(?:目录|投标文件目录|响应文件目录|报价文件目录|(?:评审|评标|评分)(?:索引|导航)|"
    r"封面|总则|说明|注|附件\d*)$|"
    r"(?:响应文件|投标文件|报价文件)的?(?:组成|编制|封面格式|密封|递交)"
)
_CLAUSE_SENTENCE_RE = re.compile(
    r"应当|不得|必须|严禁|我方|我公司|本公司|本人|采购文件如有|招标文件如有|"
    r"本页无正文|未被列入|在[“\"「]|按照.*规定|参加.*活动|具有良好的|具有履行|"
    r"有依法缴纳|不存在同其他|与(?:采购人|招标人)不存在|没有重大|承诺提供"
)
_PACKAGE_WRAPPER_TITLES = frozenset({"价格文件", "商务文件", "技术文件", "资格文件", "商务部分", "技术部分", "价格部分"})
_EXPLICIT_FORMAT_HINT_RE = re.compile(r"\((?:(?:响应|投标|报价|应答)文件)?格式\s*([0-9]+|[一二三四五六七八九十]+)\)")
_BID_LEADING_NUM_RE = re.compile(
    r"^(?:第\s*([0-9]+|[一二三四五六七八九十百]+)\s*(?:章|部分|篇)\s*|"
    r"([一二三四五六七八九十百]+)\s*[、.．]\s*|"
    r"([0-9]{1,2})\s*(?:[.．、]\s*(?![0-9])|\s+))"
)
_TOC_DOT_LEADER_RE = re.compile(r"(?:\.{4,}|…{2,}|\t\s*\d+\s*$)")
_PAGE_NOISE_LINE_RE = re.compile(r"^(?:[-—–\s]*\d{1,4}[-—–\s]*|第\s*\d+\s*页|[<>|·•]+)$")


def _parse_cn_or_arabic_num(token: str) -> int | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return val if 1 <= val <= 99 else None
    if raw in _CN_NUM_MAP and _CN_NUM_MAP[raw] > 0:
        return _CN_NUM_MAP[raw]
    if "十" in raw:
        parts = raw.split("十", 1)
        tens = _CN_NUM_MAP.get(parts[0], 1 if parts[0] == "" else None)
        ones = _CN_NUM_MAP.get(parts[1], 0 if parts[1] == "" else None)
        if tens is not None and ones is not None:
            val = tens * 10 + ones
            return val if 1 <= val <= 99 else None
    return None


def _is_response_format_section_start(line: str) -> tuple[bool, int | None]:
    text = _norm(line).strip()
    if not text or len(text) > 32:
        return False, None
    if text.startswith("(") or text.endswith((";", ",", "、", "。", ":")):
        return False, None
    if _TOC_DOT_LEADER_RE.search(text):
        return False, None
    # Reject decimal sub-clauses like "1.2 响应文件封面格式"
    if re.match(r"^\d+\.\d+", text):
        return False, None
    if not _RESPONSE_FORMAT_HEADING.fullmatch(_response_form_heading(text)):
        return False, None
    part_match = re.match(r"^第\s*([0-9一二三四五六七八九十百]+)\s*(?:章|篇|部分)\s*", text)
    chap_num = _parse_cn_or_arabic_num(part_match[1]) if part_match else None
    return True, chap_num


def _is_response_format_section_end(line: str, start_chap_num: int | None) -> bool:
    text = _norm(line).strip()
    if not text or len(text) > 40 or _TOC_DOT_LEADER_RE.search(text):
        return False
    if text.endswith((";", ",", "、", "。", ":")) or "。" in text or ";" in text:
        return False
    part_match = re.match(r"^第\s*([0-9一二三四五六七八九十百]+)\s*(?:章|篇|部分)\s*(.*)$", text)
    if not part_match:
        return False
    chap_num = _parse_cn_or_arabic_num(part_match[1])
    rest = part_match[2].strip()
    if start_chap_num is not None and chap_num is not None and chap_num > start_chap_num:
        return True
    if any(kw in rest for kw in _NON_FORMAT_CHAPTER_KW):
        return True
    return False


def _clean_prescribed_title(raw: str) -> str:
    text = _norm(raw).strip()
    # Strip TOC dot-leaders and trailing page numbers (e.g. "1. 法人代表授权书........33")
    text = re.sub(r"(?:\.{2,}|…+)\s*\d*\s*$", "", text).strip()
    text = re.sub(r"\t+\s*\d+\s*$", "", text).strip()
    return text


def _parse_prescribed_item_line(line: str, *, allow_chapter: bool = False) -> tuple[str, int, str] | None:
    text = _clean_prescribed_title(line)
    if not text or len(text) > 55:
        return None
    if text.endswith((";", ",", "。", ":")):
        return None
    if "。" in text or ";" in text:
        return None
    style = None
    num = None
    title = ""
    if m := re.match(r"^([一二三四五六七八九十百]+)\s*[、.．]\s*(.+)$", text):
        style, num, title = "cn_dun", _parse_cn_or_arabic_num(m[1]), m[2].strip()
    elif m := re.match(r"^(?:(?:响应|投标|报价|应答)文件)?格式\s*([0-9]+|[一二三四五六七八九十]+)\s*[:：、.\s]\s*(.+)$", text):
        style, num, title = "format_tag", _parse_cn_or_arabic_num(m[1]), m[2].strip()
    elif m := re.match(r"^([0-9]{1,2})\s*(?:[.．、]\s*(?![0-9])|\s+)(.+)$", text):
        style, num, title = "arabic", _parse_cn_or_arabic_num(m[1]), m[2].strip()
    elif allow_chapter and (m := re.match(r"^第\s*([0-9一二三四五六七八九十百]+)\s*(?:章|节)\s*(.+)$", text)):
        style, num, title = "cn_chapter", _parse_cn_or_arabic_num(m[1]), m[2].strip()
    else:
        return None

    if num is None or not title or len(title) > 36:
        return None
    if title.startswith(("(", "年", "月", "日")):
        return None
    if _CLAUSE_SENTENCE_RE.search(title):
        return None
    compact_title = _compact(title)
    if not compact_title or compact_title.isdigit() or _NOISE_PRESCRIBED_TITLE_RE.search(compact_title):
        return None
    return style, num, title


def _order_title_key(value: str) -> str:
    text = _norm(value).strip()
    text = _RESPONSE_NUMBERING.sub("", text)
    text = re.sub(r"^(?:(?:响应|投标|报价|应答)文件)?格式\s*[0-9一二三四五六七八九十]+\s*[:：、.\s]*", "", text)
    # Strip trailing editor/template annotations in parentheses (possibly multiple)
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\s*\([^()]{0,28}\)\s*$", "", text).strip()
    key = _response_form_label(text)
    key = key.replace("法人代表人", "法定代表人").replace("法人代表", "法定代表人")
    key = key.replace("偏差表", "偏离表").replace("资格审查资料", "资格审查材料")
    return key


def _top_non_noise_lines(text: str, limit: int = 4) -> list[str]:
    raw_lines = [ln.strip() for ln in _norm(text).splitlines() if ln.strip()]
    cleaned = [ln for ln in raw_lines if not _PAGE_NOISE_LINE_RE.fullmatch(ln)]
    # Repair PDF-split Chinese numeral heading: e.g. line[0]='、资格审查材料', line[1]='六'
    if len(cleaned) >= 2 and cleaned[0].startswith(("、", ".")) and _parse_cn_or_arabic_num(cleaned[1]) is not None:
        cleaned = [f"{cleaned[1]}{cleaned[0]}", *cleaned[2:]]
    return cleaned[:limit]


def _assemble_prescribed_sequence(toc_items: list[dict], heading_items: list[dict]) -> list[dict]:
    """Build a monotone ordered prescribed list from TOC and/or page/section headings."""
    if toc_items:
        dominant_style = toc_items[0]["style"]
        ordered = []
        by_num = {}
        for item in toc_items:
            entry = {
                "printed_num": item["printed_num"],
                "title": item["title"],
                "aliases": [item["title"]],
                "norm_aliases": {item["norm"]},
                "location": item["location"],
                "source_id": item["source_id"],
                "style": item["style"],
            }
            ordered.append(entry)
            by_num.setdefault(item["printed_num"], []).append(entry)
        last_num = ordered[-1]["printed_num"]
        for item in heading_items:
            if item["style"] != dominant_style:
                continue
            num = item["printed_num"]
            if num in by_num:
                # Merge alternate wording for the same numbered format (e.g. 分项报价表 vs 分项报价明细表)
                for target in by_num[num]:
                    if item["norm"] not in target["norm_aliases"] and (
                        len(target["norm_aliases"]) < 3
                    ):
                        # Only enrich if same printed number and not a completely unrelated sub-form
                        existing = next(iter(target["norm_aliases"]))
                        if (
                            existing[:2] == item["norm"][:2]
                            or existing[-2:] == item["norm"][-2:]
                            or existing in item["norm"]
                            or item["norm"] in existing
                        ):
                            target["aliases"].append(item["title"])
                            target["norm_aliases"].add(item["norm"])
            elif last_num < num <= last_num + 2:
                # Capture trailing formats omitted from the tender's own mini-TOC (e.g. 11 承诺函)
                entry = {
                    "printed_num": num,
                    "title": item["title"],
                    "aliases": [item["title"]],
                    "norm_aliases": {item["norm"]},
                    "location": item["location"],
                    "source_id": item["source_id"],
                    "style": item["style"],
                }
                ordered.append(entry)
                by_num.setdefault(num, []).append(entry)
                last_num = num
        result = ordered
    else:
        # Pick the dominant style that actually starts at 1
        by_style: dict[str, list[dict]] = {}
        for item in heading_items:
            by_style.setdefault(item["style"], []).append(item)
        best: list[dict] = []
        for style, items in by_style.items():
            start_idx = next((idx for idx, it in enumerate(items) if it["printed_num"] == 1), None)
            if start_idx is None:
                continue
            seq: list[dict] = []
            seen_keys: set[tuple[int, str]] = set()
            prev_num = 0
            for it in items[start_idx:]:
                num = it["printed_num"]
                if prev_num == 0:
                    if num != 1:
                        continue
                elif num < prev_num or num > prev_num + 2:
                    continue
                sig = (num, it["norm"])
                if sig in seen_keys:
                    continue
                seen_keys.add(sig)
                seq.append({
                    "printed_num": num,
                    "title": it["title"],
                    "aliases": [it["title"]],
                    "norm_aliases": {it["norm"]},
                    "location": it["location"],
                    "source_id": it["source_id"],
                    "style": style,
                })
                prev_num = num
            if len(seq) > len(best):
                best = seq
        result = best

    if len(result) < 3:
        return []
    # Reject pure package-wrapper lists like ["价格文件", "商务文件", "技术文件"]
    if all(next(iter(item["norm_aliases"])) in _PACKAGE_WRAPPER_TITLES for item in result):
        return []
    for idx, item in enumerate(result, 1):
        item["seq"] = idx
    return result


def _extract_prescribed_response_items(loaded_knowledge) -> list[dict]:
    """Extract the tender's prescribed ordered response-format directory (PDF or DOCX)."""
    if loaded_knowledge is None:
        return []
    primary = _main_source_id(loaded_knowledge)

    # 1. Try PDF sources
    pdf_by_source: dict[str, list[tuple[int, str]]] = {}
    for source_id, page, text in loaded_knowledge.tender_pages():
        pdf_by_source.setdefault(source_id, []).append((page, text))

    for source_id, pages in pdf_by_source.items():
        # Find the response-format section span; if multiple starts exist (e.g. mention then real chapter),
        # keep the section that yields the richest prescribed sequence.
        section_pages: list[tuple[int, str]] = []
        in_format = False
        start_chap_num = None
        candidates_sections: list[list[tuple[int, str]]] = []
        for page, text in pages:
            top = _top_non_noise_lines(text, limit=4)
            started = False
            for ln in top[:3]:
                ok, chap_num = _is_response_format_section_start(ln)
                if ok:
                    if section_pages:
                        candidates_sections.append(section_pages)
                    section_pages = [(page, text)]
                    in_format = True
                    start_chap_num = chap_num
                    started = True
                    break
            if started:
                continue
            if in_format:
                if any(_is_response_format_section_end(ln, start_chap_num) for ln in top[:2]):
                    candidates_sections.append(section_pages)
                    section_pages = []
                    in_format = False
                    start_chap_num = None
                    continue
                section_pages.append((page, text))
        if section_pages:
            candidates_sections.append(section_pages)

        best_pdf_result: list[dict] = []
        for sec in candidates_sections:
            toc_items: list[dict] = []
            heading_items: list[dict] = []
            toc_page_no = None
            for page, text in sec:
                lines = [ln.strip() for ln in _norm(text).splitlines() if ln.strip()]
                top = _top_non_noise_lines(text, limit=4)
                loc = f"tender:page:{page}" if source_id == primary else f"tender:{source_id}:page:{page}"
                # Check explicit response TOC page (e.g. "目 录" followed by >=3 numbered items)
                if not toc_items and top and re.fullmatch(r"目\s*录(?:[(（][^()（）]{0,16}[)）])?", top[0]):
                    parsed_toc: list[dict] = []
                    toc_style = None
                    for ln in lines[1:]:
                        if _PAGE_NOISE_LINE_RE.fullmatch(ln):
                            continue
                        parsed = _parse_prescribed_item_line(ln)
                        if not parsed:
                            continue
                        st, num, title = parsed
                        if toc_style is None:
                            if num != 1:
                                continue
                            toc_style = st
                        elif st != toc_style:
                            continue
                        norm = _order_title_key(title)
                        if norm:
                            parsed_toc.append({
                                "style": st, "printed_num": num, "title": title,
                                "norm": norm, "location": loc, "source_id": source_id,
                            })
                    if len(parsed_toc) >= 3:
                        toc_items = parsed_toc
                        toc_page_no = page
                        continue
                # Skip the section opener page if it just lists composition clauses, and skip the TOC page
                if page == toc_page_no:
                    continue
                for ln in top[:3]:
                    if _is_response_format_section_start(ln)[0]:
                        continue
                    parsed = _parse_prescribed_item_line(ln)
                    if parsed:
                        st, num, title = parsed
                        norm = _order_title_key(title)
                        if norm:
                            heading_items.append({
                                "style": st, "printed_num": num, "title": title,
                                "norm": norm, "location": loc, "source_id": source_id,
                            })
                        break
            assembled = _assemble_prescribed_sequence(toc_items, heading_items)
            if len(assembled) > len(best_pdf_result):
                best_pdf_result = assembled
        if best_pdf_result:
            return best_pdf_result

    # 2. Try DOCX sources
    for source_id, _source, blocks in _official_docx(loaded_knowledge):
        # Find the LAST body response-format heading (skips full-document TOC entry at the front)
        start_idx = None
        start_chap_num = None
        for idx, blk in enumerate(blocks):
            if blk.get("type") != "paragraph":
                continue
            for ln in _norm(blk.get("text", "")).splitlines():
                ok, chap_num = _is_response_format_section_start(ln)
                if ok:
                    start_idx = idx
                    start_chap_num = chap_num
        if start_idx is None:
            continue

        sec_paras: list[tuple[int, str, str]] = []
        for blk in blocks[start_idx + 1:]:
            if blk.get("type") != "paragraph":
                continue
            text = _norm(blk.get("text", "")).strip()
            if not text:
                continue
            first_ln = text.splitlines()[0].strip()
            if _is_response_format_section_end(first_ln, start_chap_num):
                break
            sec_paras.append((blk.get("block", 0), str(blk.get("style") or ""), first_ln))

        toc_items = []
        heading_items = []
        # Check for an explicit "目 录" followed by consecutive numbered paragraphs
        for p_idx, (bnum, _style, ln) in enumerate(sec_paras):
            if re.fullmatch(r"目\s*录(?:[(（][^()（）]{0,16}[)）])?", ln):
                parsed_toc = []
                toc_style = None
                prev_num = 0
                for sub_bnum, _sub_style, sub_ln in sec_paras[p_idx + 1:p_idx + 35]:
                    parsed = _parse_prescribed_item_line(sub_ln)
                    if not parsed:
                        if parsed_toc:
                            break
                        continue
                    st, num, title = parsed
                    if toc_style is None:
                        if num != 1:
                            continue
                        toc_style = st
                    elif st != toc_style or num < prev_num or num > prev_num + 2:
                        break
                    norm = _order_title_key(title)
                    if norm:
                        parsed_toc.append({
                            "style": st, "printed_num": num, "title": title,
                            "norm": norm, "location": f"tender:{source_id}:block:{sub_bnum}",
                            "source_id": source_id,
                        })
                        prev_num = num
                if len(parsed_toc) >= 3:
                    toc_items = parsed_toc
                    break

        for bnum, style, ln in sec_paras:
            parsed = _parse_prescribed_item_line(ln)
            if not parsed:
                continue
            st, num, title = parsed
            # For DOCX body paragraphs, prefer cn_dun / format_tag or styled headings to skip numbered prose
            if st == "arabic" and not ("Heading" in style or "标题" in style):
                continue
            norm = _order_title_key(title)
            if norm:
                heading_items.append({
                    "style": st, "printed_num": num, "title": title,
                    "norm": norm, "location": f"tender:{source_id}:block:{bnum}",
                    "source_id": source_id,
                })

        assembled = _assemble_prescribed_sequence(toc_items, heading_items)
        if assembled:
            return assembled

    return []


def _extract_bid_leading_num(raw_text: str) -> int | None:
    text = _norm(raw_text).strip()
    if _SUB_ITEM_H1_RE.match(text):
        return None
    m = _BID_LEADING_NUM_RE.match(text)
    if not m:
        return None
    token = m[1] or m[2] or m[3]
    return _parse_cn_or_arabic_num(token)


def _match_bid_h1_to_prescribed(raw_text: str, prescribed: list[dict]) -> list[dict]:
    """Match a bid Heading 1 to one or more prescribed items (supports merged adjacent items)."""
    norm_text = _norm(raw_text).strip()
    bid_key = _order_title_key(norm_text)
    if not bid_key:
        return []

    # 1. Exact alias match
    exact = [item for item in prescribed if bid_key in item["norm_aliases"]]
    if exact:
        return exact[:1]

    # 2. Explicit parenthetical format tag hint like "（响应文件格式1）"
    hint_match = _EXPLICIT_FORMAT_HINT_RE.search(norm_text)
    if hint_match:
        hint_num = _parse_cn_or_arabic_num(hint_match[1])
        hint_items = [item for item in prescribed if item["printed_num"] == hint_num]
        if len(hint_items) == 1:
            aliases = hint_items[0]["norm_aliases"]
            if any(
                (len(a) >= 2 and (a in bid_key or bid_key in a))
                or (len(set(a) & set(bid_key)) >= min(3, len(a)))
                for a in aliases
            ):
                return hint_items

    # 3. Containment match (len >= 3) with subsumption pruning so "分项报价明细表" doesn't also match "报价表"
    matched_pairs: list[tuple[dict, str]] = []
    for item in prescribed:
        best_alias = ""
        for alias in item["norm_aliases"]:
            if len(alias) < 3 or len(bid_key) < 3:
                continue
            # Avoid matching generic "其他资料"/"其他材料" to unrelated titles
            if alias in {"其他资料", "其他材料"} and "其他" not in bid_key:
                continue
            if alias in bid_key or bid_key in alias:
                if len(alias) > len(best_alias):
                    best_alias = alias
        if best_alias:
            matched_pairs.append((item, best_alias))

    if len(matched_pairs) > 1:
        pruned = [
            (item, alias)
            for item, alias in matched_pairs
            if not any(
                other_item is not item and alias != other_alias and alias in other_alias
                for other_item, other_alias in matched_pairs
            )
        ]
        if pruned:
            matched_pairs = pruned

    return [item for item, _ in matched_pairs]


def _check_prescribed_response_order(docs, loaded_knowledge, findings):
    """Check Heading 1 hierarchy against continuation pollution and the tender's prescribed chapter order."""
    bid_chapters = docs.get("bid", [])
    if not bid_chapters:
        return

    toc_keys = {key for key, blocks in bid_chapters if any(b.get("type") == "toc" for b in blocks)}
    h1_entries: list[dict] = []
    for key, blocks in bid_chapters:
        if key == "cover" or key in toc_keys:
            continue
        for index, block in enumerate(blocks):
            if block.get("type") == "heading" and block.get("level", 1) == 1:
                raw = str(block.get("text") or "").strip()
                if raw:
                    h1_entries.append({"key": key, "index": index, "raw": raw})

    if not h1_entries:
        return

    # 1. Always flag continuation Heading 1 pollution (e.g. "第10章 资格审查材料（续一）")
    non_cont_entries: list[dict] = []
    for entry in h1_entries:
        if _CONTINUATION_H1_RE.search(entry["raw"]):
            findings.append({
                "doc": "bid",
                "key": entry["key"],
                "location": f"block:{entry['index'] + 1}",
                "rule": "continuation_chapter_h1",
                "matched": entry["raw"],
                "issue": f"一级标题《{entry['raw']}》使用“续/续一”拆分章节，会在 Word 自动目录中产生重复一级章。",
                "action": "大章拆分为多次 draft_write 写入时，仅首段写 level: 1 一级标题；后续续段删除“（续）”一级标题，直接从 level: 2 二级子标题开始编写。",
            })
        else:
            non_cont_entries.append(entry)

    # 2. Check against the tender's prescribed response-format directory (if present)
    prescribed = _extract_prescribed_response_items(loaded_knowledge)
    if len(prescribed) < 3:
        return

    # Official attached DOCX/XLSX stems (e.g. 开标一览表) are allowed as standalone chapters when mounted
    official_attach_keys: set[str] = set()
    primary = _main_source_id(loaded_knowledge)
    for source_id, source, _blocks in _official_docx(loaded_knowledge):
        if source_id != primary:
            stem = _order_title_key(re.sub(r"\.docx$", "", str(source.get("title") or ""), flags=re.I))
            if len(stem) >= 3:
                official_attach_keys.add(stem)

    body_entries = [
        entry for entry in non_cont_entries
        if not _PREAMBLE_H1_RE.match(_compact(entry["raw"]))
    ]
    if not body_entries:
        return

    matched_rows: list[tuple[dict, list[dict]]] = []
    for entry in body_entries:
        matches = _match_bid_h1_to_prescribed(entry["raw"], prescribed)
        matched_rows.append((entry, matches))

    matched_prescribed_seqs = {item["seq"] for _, matches in matched_rows for item in matches}
    if len(matched_prescribed_seqs) < max(2, len(prescribed) // 3):
        return

    item1 = prescribed[0]
    first_item1_pos = next(
        (idx for idx, (_, matches) in enumerate(matched_rows) if any(m["seq"] == 1 for m in matches)),
        None,
    )
    first_matched_pos = next((idx for idx, (_, matches) in enumerate(matched_rows) if matches), None)
    last_matched_pos = next(
        (idx for idx in range(len(matched_rows) - 1, -1, -1) if matched_rows[idx][1]),
        None,
    )

    # 2A. Leading unprescribed chapters before Prescribed Item #1
    leading_cutoff = first_item1_pos if first_item1_pos is not None else first_matched_pos
    if leading_cutoff is not None and leading_cutoff > 0:
        extras = [
            entry for entry, matches in matched_rows[:leading_cutoff]
            if not matches
            and not _SUB_ITEM_H1_RE.match(_norm(entry["raw"]).strip())
            and not any(k in _order_title_key(entry["raw"]) for k in official_attach_keys)
        ]
        if extras:
            extra_titles = "、".join(f"《{e['raw']}》" for e in extras[:5])
            findings.append({
                "doc": "bid",
                "key": extras[0]["key"],
                "location": f"block:{extras[0]['index'] + 1}",
                "rule": "prescribed_response_order",
                "matched": extra_titles,
                "issue": (
                    f"在采购文件指定响应目录第 1 项《{item1['printed_num']} {item1['title']}》（{item1['location']}）"
                    f"之前插入了 {len(extras)} 个未规定的前置一级章：{extra_titles}，导致整本标书章节结构与招标原件不一致。"
                ),
                "action": (
                    f"目录与评审索引之后，正文第 1 章必须直接从《{item1['printed_num']} {item1['title']}》开始；"
                    "严禁在指定目录第 1 项前自造《响应函》《报价说明》《合同条款响应》《编制说明》等一级章。"
                    "请删除多余前置章，将确需保留的报价或商务说明并入对应指定章作为二级子节，或移至末尾《其他资料（如有）》，并恢复官方章号。"
                ),
            })

    # 2B. Out-of-order prescribed chapters
    prev_seq = 0
    prev_title = ""
    out_of_order: list[str] = []
    first_ooo_entry = None
    for entry, matches in matched_rows:
        if not matches:
            continue
        cur_min_seq = min(m["seq"] for m in matches)
        cur_max_seq = max(m["seq"] for m in matches)
        if cur_min_seq < prev_seq:
            if first_ooo_entry is None:
                first_ooo_entry = entry
            out_of_order.append(f"《{entry['raw']}》（应在《{prev_title}》之前）")
        else:
            prev_seq = max(prev_seq, cur_max_seq)
            prev_title = entry["raw"]
    if out_of_order and first_ooo_entry is not None:
        expected_preview = " → ".join(f"{it['printed_num']} {it['title']}" for it in prescribed[:8])
        if len(prescribed) > 8:
            expected_preview += f" …（共 {len(prescribed)} 项）"
        findings.append({
            "doc": "bid",
            "key": first_ooo_entry["key"],
            "location": f"block:{first_ooo_entry['index'] + 1}",
            "rule": "prescribed_response_order",
            "matched": "、".join(out_of_order[:4]),
            "issue": f"指定响应章次序与采购文件不一致：{'；'.join(out_of_order[:4])}。",
            "action": f"请严格按采购文件指定响应目录次序重排各章：{expected_preview}。",
        })

    # 2C. Unprescribed chapters interleaved between prescribed chapters
    if first_matched_pos is not None and last_matched_pos is not None and last_matched_pos > first_matched_pos:
        interleaved = [
            entry for entry, matches in matched_rows[first_matched_pos + 1:last_matched_pos]
            if not matches
            and not _SUB_ITEM_H1_RE.match(_norm(entry["raw"]).strip())
            and not any(k in _order_title_key(entry["raw"]) for k in official_attach_keys)
        ]
        if interleaved:
            titles = "、".join(f"《{e['raw']}》" for e in interleaved[:5])
            findings.append({
                "doc": "bid",
                "key": interleaved[0]["key"],
                "location": f"block:{interleaved[0]['index'] + 1}",
                "rule": "prescribed_response_order",
                "matched": titles,
                "issue": f"在采购文件指定响应章之间插入了未规定的自编一级章：{titles}。",
                "action": "自编内容不得插在指定项之间；请将其并入对应指定章作为二级子节，或移至全部指定章之后的《其他资料（如有）》中。",
            })

    # 2D. Shifted official chapter numbers (e.g. "第4章 法人代表授权书（响应文件格式1）")
    shifted: list[tuple[dict, int, int]] = []
    for entry, matches in matched_rows:
        if not matches:
            continue
        bid_num = _extract_bid_leading_num(entry["raw"])
        if bid_num is None:
            continue
        allowed = {m["printed_num"] for m in matches} | {m["seq"] for m in matches}
        if bid_num not in allowed:
            shifted.append((entry, bid_num, matches[0]["printed_num"]))
    if shifted:
        summary = "、".join(f"《{e['raw']}》（官方为 {exp}）" for e, _got, exp in shifted[:5])
        if len(shifted) > 5:
            summary += f" 等共 {len(shifted)} 章"
        findings.append({
            "doc": "bid",
            "key": shifted[0][0]["key"],
            "location": f"block:{shifted[0][0]['index'] + 1}",
            "rule": "prescribed_response_number_mismatch",
            "matched": summary,
            "issue": f"指定响应章编号与采购文件指定目录顺延错位：{summary}。",
            "action": "请删除多余前置或插队章，并按采购文件指定响应目录恢复每章的官方编号与标题。",
        })


_ARCHIVE_ABSENCE_RE = re.compile(
    r"(?:本次)?(?:档案库|资料库|公司库|库内|公司档案|档案)(?:中)?(?:均)?(?:未见|未收录|暂无|无此|无该|未入库|未查询到)"
    r"|(?:本次库内|库内|档案库|资料库)未(?:能)?(?:查见|找到|检索到)"
)
_POSITIVE_PRESENCE_RE = re.compile(r"(?:已见|已有|已附|已挂载|已提供|已收录|库内有|已上传)")
_SUB_CLAUSE_SPLIT_RE = re.compile(r"[。；;\r\n]+|(?=[，,]\s*(?:但|而|不过|其余|上述|另|唯独|仅))")
_CERT_LEVEL_TAIL_RE = re.compile(r"(?:特级|壹级|一级|贰级|二级|叁级|三级|甲级|乙级|丙级|[A-Z]\d类)$")
_CERT_SUFFIX_RE = re.compile(r"(?:认证证书|资格证书|资质证书|安全证书|许可证|登记证|证书|扫描件|原件|副本)$")
_AUDIT_SUBPAGE_GAP_RE = re.compile(r"附注|执业证书|审计机构|审计单位|会计师|签章|盖章|营业执照")
_ISO_SYSTEM_SIGNATURES = (
    (("9001", "质量管理体系"), lambda text: "9001" in text or ("质量" in text and "管理体系" in text)),
    (("14001", "环境管理体系"), lambda text: "14001" in text or ("环境" in text and "管理体系" in text)),
    (("45001", "18001", "职业健康安全"), lambda text: "45001" in text or "18001" in text or "职业健康安全" in text),
    (("27001", "信息安全管理体系"), lambda text: "27001" in text or "信息安全管理体系" in text),
)


def _credential_matches_absence_clause(card: dict, clause_compact: str) -> bool:
    """Return True when an archive-absence clause unambiguously names this unmounted company credential."""
    cat = card.get("category", "")
    title_compact = _compact(card.get("title", "")).casefold()
    clause = clause_compact.casefold()
    if not title_compact or not clause:
        return False

    if cat == "business_license":
        if "营业执照" not in clause:
            return False
        if any(k in clause for k in ("审计机构营业执照", "会计师事务所营业执照", "分包商营业执照", "第三方营业执照")):
            return False
        return True

    if cat == "financial_audit":
        if _AUDIT_SUBPAGE_GAP_RE.search(clause):
            return False
        if not any(k in clause for k in ("审计报告", "财务报告", "财务审计", "审计")):
            return False
        years = re.findall(r"20\d{2}", title_compact)
        return bool(years) and any(y in clause for y in years)

    if cat == "qualification_certificate":
        # 1. Standard management-system certifications (ISO 9001 / 14001 / 45001 / 27001)
        for card_markers, clause_pred in _ISO_SYSTEM_SIGNATURES:
            if any(m in title_compact for m in card_markers):
                if clause_pred(clause):
                    return True
                return False

        # 2. General certificate core-title matching (preserve type qualifiers like 资质/资格/设计/施工/安全)
        base = re.sub(r"(?:扫描件|原件|副本|证书)$", "", title_compact)
        base = _CERT_LEVEL_TAIL_RE.sub("", base)
        if len(base) >= 4 and base in clause:
            return True
        stripped = _CERT_SUFFIX_RE.sub("", title_compact)
        stripped = _CERT_LEVEL_TAIL_RE.sub("", stripped)
        if len(stripped) >= 4 and stripped in clause:
            qualifiers = [q for q in ("设计", "施工", "安全", "资质", "资格", "许可", "认证") if q in title_compact]
            if not qualifiers:
                return True
            if all(
                re.search(re.escape(stripped) + r"[^、,，及和与/／]{0,8}" + re.escape(q), clause)
                for q in qualifiers
            ):
                return True
    return False


def _check_missed_archive_credentials(docs: dict, loaded_knowledge, findings: list[dict]):
    """Reject drafts that claim a company license/qualification/audit is absent from archive when it actually exists."""
    if loaded_knowledge is None:
        return
    pkg_idx = getattr(loaded_knowledge, "package_index", None)
    if pkg_idx is None:
        return

    mounted_groups: set[str] = set()
    for _key, blocks in docs.get("bid", []):
        for block in blocks:
            btype = block.get("type")
            if btype == "group" and block.get("group_id"):
                mounted_groups.add(block["group_id"])
            elif btype == "evidence" and (eid := block.get("evidence_id")) in loaded_knowledge.evidence:
                mounted_groups.add(loaded_knowledge.evidence[eid]["group_id"])
            elif btype == "evidence_card":
                if block.get("group_id"):
                    mounted_groups.add(block["group_id"])
                for eid in (block.get("evidence_ids") or []):
                    if eid in loaded_knowledge.evidence:
                        mounted_groups.add(loaded_knowledge.evidence[eid]["group_id"])
            elif btype == "image_grid":
                for cell in (block.get("cells") or []):
                    if not isinstance(cell, dict):
                        continue
                    if cell.get("group_id"):
                        mounted_groups.add(cell["group_id"])
                    for eid in ([cell["evidence_id"]] if cell.get("evidence_id") else []) + list(cell.get("evidence_ids") or []):
                        if eid in loaded_knowledge.evidence:
                            mounted_groups.add(loaded_knowledge.evidence[eid]["group_id"])

    unmounted = [
        card for card in getattr(pkg_idx, "others", [])
        if card.get("category") in {"business_license", "qualification_certificate", "financial_audit"}
        and card.get("group_id") not in mounted_groups
    ]
    if not unmounted:
        return

    reported_groups: set[str] = set()
    for doc in ("bid", "issues"):
        for _, key, loc, raw, _ in _iter_doc_texts({doc: docs.get(doc, [])}):
            if not _ARCHIVE_ABSENCE_RE.search(raw):
                continue
            for sub in _SUB_CLAUSE_SPLIT_RE.split(raw):
                sub_clean = sub.strip(" ，,、:：")
                if not sub_clean or not _ARCHIVE_ABSENCE_RE.search(sub_clean):
                    continue
                # Strip parenthetical "已见..." aside inside the same clause
                sub_neg = re.sub(r"[（(][^（）()]{0,40}(?:已见|已有|已附|已挂载)[^（）()]{0,40}[）)]", "", sub_clean)
                if _POSITIVE_PRESENCE_RE.search(sub_neg):
                    # Split around the negative phrase so only the absent items are checked
                    parts = re.split(r"[，,](?=[^，,]*(?:未见|未收录|暂无|无此|无该|未入库|未查询到))", sub_neg)
                    sub_neg = " ".join(p for p in parts if _ARCHIVE_ABSENCE_RE.search(p) and not _POSITIVE_PRESENCE_RE.search(p))
                    if not sub_neg:
                        continue
                clause_compact = _compact(sub_neg)
                matched = [
                    card for card in unmounted
                    if card["group_id"] not in reported_groups
                    and _credential_matches_absence_clause(card, clause_compact)
                ]
                if not matched:
                    continue
                for card in matched:
                    reported_groups.add(card["group_id"])
                summary = "、".join(f"《{c['title']}》（group_id={c['group_id']}）" for c in matched[:6])
                findings.append({
                    "doc": doc,
                    "key": key,
                    "location": loc,
                    "rule": "archive_credential_falsely_reported_missing",
                    "matched": "、".join(c["title"] for c in matched[:6]),
                    "issue": (
                        f"正文称相关证照“库内未见/未收录”，但冻结公司档案库中实际收录了以下未挂载原件：{summary}。"
                    ),
                    "action": (
                        "请先查看 bid_company_archive_summary 返回的 core_credentials 清单（或调用 bid_sources_list(scope='company', category='qualification_certificate')），"
                        "用 bid_company_evidence 核看上述原图后按本标要求以 group 挂载到资质/评审章节，并删除错误的“库内未见”表述（仅保留库内确实缺失的证书待办）。"
                    ),
                })


_TECH_CHAPTER_KEY_RE = re.compile(r"tech|technical", re.IGNORECASE)
_TECH_CHAPTER_TITLE_RE = re.compile(r"技术方案|技术部分|技术文件|服务方案|施工组织设计|实施方案|技术标")
_TECH_TENDER_SPEC_RE = re.compile(r"技术规范|技术规格|技术要求|技术参数|技术偏离|服务内容与技术要求|采购需求|★|▲")
_TECH_RESPONSE_TITLE_RE = re.compile(
    r"技术.{0,8}(?:偏离|应答|响应)|规范.{0,6}(?:偏离|应答|响应)"
    r"|参数.{0,6}(?:偏离|应答|响应)|点对点|偏离表"
)
_PURE_COMMERCIAL_DEV_RE = re.compile(r"商务.{0,8}(?:偏离|应答|响应)")
_TECH_CONTEXT_HINT_RE = re.compile(r"技术|规范|规格|参数|点对点")
_TECH_PLACEHOLDER_RE = re.compile(r"技术正文待编|技术正文暂缓|正文暂缓|正文待补|暂缓|占位|待编|另行编制")
_TECH_FULL_COMPLIANCE_EXACT_RE = re.compile(r"^(?:无偏离|完全满足|全部满足|完全响应|全部响应|正偏离|均满足|完全符合)$")
_TECH_FULL_COMPLIANCE_PHRASES = ("无偏离", "完全满足", "全部满足", "完全响应", "全部响应", "正偏离", "均满足", "完全符合")
_TECH_COMPLIANCE_NEGATION_RE = re.compile(r"不|未|非|否|无法|不能|难以|负偏离|存在偏离|有偏离|部分满足|部分响应|部分偏离")
_TECH_DEVIATION_AUTH_RE = re.compile(r"技术偏离|无偏离|技术指标已确认")


def _heading_level(block: dict) -> int:
    try:
        return max(int(block.get("level", 1)), 1)
    except (TypeError, ValueError):
        return 1


def _tech_chapter_entries(docs: dict):
    entries = []
    for key, blocks in docs.get("bid", []):
        matched_title = ""
        for block in blocks:
            if block.get("type") in {"heading", "title"} and _heading_level(block) <= 2:
                text = _norm(block.get("text"))
                if _TECH_CHAPTER_TITLE_RE.search(text):
                    matched_title = text
                    break
        if _TECH_CHAPTER_KEY_RE.search(str(key)) or matched_title:
            entries.append((key, blocks, matched_title or str(key)))
    return entries


def _chapter_is_empty_tech_placeholder(blocks: list[dict]) -> bool:
    has_subheading = False
    has_table = False
    texts = []
    for block in blocks:
        btype = block.get("type")
        if btype in {"heading", "title"}:
            if _heading_level(block) >= 2:
                has_subheading = True
            texts.append(str(block.get("text") or ""))
        elif btype in {"table", "source_table", "issued_form"}:
            has_table = True
        elif btype == "toc":
            continue
        else:
            for field in ("text", "caption"):
                value = block.get(field)
                if isinstance(value, str):
                    texts.append(value)
    if has_subheading or has_table:
        return False
    plain = "\n".join(texts)
    compact = _compact(plain)
    return len(compact) <= 120 or (
        bool(_TECH_PLACEHOLDER_RE.search(_norm(plain))) and len(compact) <= 240
    )


def _tech_table_context_texts(chapter_key: str, blocks: list[dict], index: int, block: dict,
                              loaded_knowledge) -> list[str]:
    texts = [str(chapter_key or "")]
    first_heading = next((item for item in blocks if item.get("type") in {"heading", "title"}), None)
    if first_heading:
        texts.append(str(first_heading.get("text") or ""))
    previous_heading = next(
        (blocks[pos] for pos in range(index - 1, -1, -1)
         if blocks[pos].get("type") in {"heading", "title"}),
        None,
    )
    if previous_heading:
        texts.append(str(previous_heading.get("text") or ""))
    for field in ("caption", "title", "header", "headers"):
        value = block.get(field)
        if isinstance(value, (list, tuple)):
            texts.append(" ".join(str(item) for item in value))
        elif value:
            texts.append(str(value))
    rows = None
    if block.get("type") == "table":
        rows = block.get("rows") or []
    elif block.get("type") == "source_table":
        if loaded_knowledge is not None:
            try:
                rows = _read_source_table(loaded_knowledge, block)["rows"]
            except Exception:
                rows = None
        if not rows:
            rows = block.get("rows") or []
    if block.get("type") in {"source_table", "issued_form"} and loaded_knowledge is not None:
        sid = block.get("source_id")
        if sid:
            meta = loaded_knowledge.docx_rows.get(sid) or loaded_knowledge.pdf_rows.get(sid)
            if isinstance(meta, dict) and meta.get("title"):
                texts.append(str(meta["title"]))
    if rows and isinstance(rows[0], (list, tuple)):
        texts.append(" ".join(str(cell) for cell in rows[0]))
    return [_compact(text) for text in texts if text]


def _tech_response_tables(docs: dict, loaded_knowledge):
    tables = []
    for key, blocks in docs.get("bid", []):
        for index, block in enumerate(blocks):
            if block.get("type") not in {"table", "source_table", "issued_form"}:
                continue
            contexts = _tech_table_context_texts(key, blocks, index, block, loaded_knowledge)
            joined = " ".join(contexts)
            if not any(_TECH_RESPONSE_TITLE_RE.search(context) for context in contexts):
                continue
            if _PURE_COMMERCIAL_DEV_RE.search(joined) and not _TECH_CONTEXT_HINT_RE.search(joined):
                continue
            tables.append((key, block, index + 1))
    return tables


def _is_unverified_full_compliance_cell(value: str) -> bool:
    if not value:
        return False
    normalized = _norm(str(value))
    if "【待办-P" in value or "【待办-P" in normalized:
        return False
    stripped = re.sub(r"[\s。；;，,、.！!？?：:（）()【】\[\]“”\"']+", "", normalized)
    if not stripped:
        return False
    if _TECH_FULL_COMPLIANCE_EXACT_RE.fullmatch(stripped):
        return True
    if not any(phrase in stripped for phrase in _TECH_FULL_COMPLIANCE_PHRASES):
        return False
    return not bool(_TECH_COMPLIANCE_NEGATION_RE.search(stripped))


def _check_tech_l1_deliverables(docs, loaded_knowledge, tender_compact, auth_compact, findings):
    """Check L1 technical deliverables only when business_plus_tech_l1 scope is active."""
    tech_chapters = _tech_chapter_entries(docs)
    if not tech_chapters:
        first_key = docs["bid"][0][0] if docs.get("bid") else "tech"
        findings.append({
            "doc": "bid", "key": first_key, "location": "document",
            "rule": "tech_l1_empty_placeholder", "matched": "未找到技术方案章节",
            "issue": "未在《投标文件》中定位到技术方案、技术部分、服务方案、施工组织设计等章节。",
            "action": (
                "请按技术标 L1 要求在招标目录指定位置建立技术章节，展开 2～3 级技术评分子节并设置稳定 anchor，"
                "补齐技术条款点对点应答/偏离表、分节编制提纲与图表占位。"
            ),
        })
    else:
        for key, blocks, matched_title in tech_chapters:
            if not _chapter_is_empty_tech_placeholder(blocks):
                continue
            location = "document"
            for block_index, block in enumerate(blocks, 1):
                if block.get("type") in {"heading", "title", "p", "table", "source_table", "issued_form"}:
                    location = f"block:{block_index}"
                    break
            findings.append({
                "doc": "bid", "key": key, "location": location,
                "rule": "tech_l1_empty_placeholder", "matched": matched_title[:80],
                "issue": "技术标 L1 章节仍为空壳占位，或缺少 2～3 级技术子节与表格，未形成评分对齐骨架与可核定成果。",
                "action": (
                    "请按技术标 L1 要求补齐 2～3 级技术评分对齐子节及稳定 anchor、技术条款点对点应答/偏离表、"
                    "分节编制提纲与图表占位；待技术负责人核定处保留【待办-P1：...】标签。"
                ),
            })

    response_tables = _tech_response_tables(docs, loaded_knowledge)
    spec_match = _TECH_TENDER_SPEC_RE.search(_compact(tender_compact))
    if spec_match and not response_tables:
        first_key = tech_chapters[0][0] if tech_chapters else (docs["bid"][0][0] if docs.get("bid") else "tech")
        findings.append({
            "doc": "bid", "key": first_key, "location": "tender:tech_spec",
            "rule": "tech_l1_missing_spec_response_table", "matched": spec_match.group(0),
            "issue": "招标原件含技术规范、技术要求、技术参数、★/▲等条款，但《投标文件》未见技术条款点对点应答表/技术偏离表。",
            "action": (
                "请按技术标 L1 要求建立技术条款点对点应答表/技术偏离表：有原表时用 source_table/issued_form 还原，"
                "无原表时建规范可编辑表格；响应指标统一留【待办-P1：技术负责人核定响应指标与偏离结论】。"
            ),
        })

    if not response_tables:
        return
    if _TECH_DEVIATION_AUTH_RE.search(_compact(auth_compact)):
        return
    for key, block, block_no in response_tables:
        samples = []
        if block.get("type") == "table":
            rows = block.get("rows") or []
            for row_index, row in enumerate(rows[1:], 2):
                if not isinstance(row, (list, tuple)):
                    continue
                for col_index, cell in enumerate(row, 1):
                    text = "" if cell is None else str(cell)
                    if not _is_unverified_full_compliance_cell(text):
                        continue
                    samples.append((f"block:{block_no}:row:{row_index}:col:{col_index}", text.strip()))
                    if len(samples) >= 3:
                        break
                if len(samples) >= 3:
                    break
        elif block.get("type") == "source_table":
            for fill in block.get("fills") or []:
                if not (isinstance(fill, (list, tuple)) and len(fill) == 3):
                    continue
                row, col, value = fill
                text = "" if value is None else str(value)
                if not _is_unverified_full_compliance_cell(text):
                    continue
                row_label = int(row) + 1 if isinstance(row, int) else row
                col_label = int(col) + 1 if isinstance(col, int) else col
                samples.append((f"block:{block_no}:fill:{row_label}:{col_label}", text.strip()))
                if len(samples) >= 3:
                    break
            if len(samples) < 3:
                for append_index, append_row in enumerate(block.get("append_rows") or [], 1):
                    if not isinstance(append_row, (list, tuple)):
                        continue
                    for col_index, value in enumerate(append_row, 1):
                        text = "" if value is None else str(value)
                        if not _is_unverified_full_compliance_cell(text):
                            continue
                        samples.append((f"block:{block_no}:append:{append_index}:col:{col_index}", text.strip()))
                        if len(samples) >= 3:
                            break
                    if len(samples) >= 3:
                        break
        for location, matched in samples:
            findings.append({
                "doc": "bid", "key": key, "location": location,
                "rule": "tech_l1_unverified_full_compliance", "matched": matched[:80],
                "issue": "技术应答/偏离表数据行直接断言无偏离、完全满足或全部响应，但未见本项目明确的技术偏离核定授权。",
                "action": (
                    "在取得项目明确授权或技术负责人逐条核定前，请将响应情况与偏离结论改为"
                    "【待办-P1：技术负责人核定响应指标与偏离结论】，并保留招标原文条款与出处说明。"
                ),
            })


def verify_semi_finished(manifest_path, docs: dict, root, title: str, *, write_scope: str | None = None) -> dict:
    """Run deterministic zero-cost guardrail checks on semi-finished business docs."""
    if __package__:
        from . import knowledge
    else:
        import knowledge

    active_scope = resolve_write_scope(write_scope)
    findings: list[dict] = []
    loaded_knowledge = None
    tender_compact = ""
    auth_compact = ""
    authorizations = []
    try:
        loaded_knowledge = knowledge._knowledge(manifest_path)
        pdf_text = _compact("\n".join(text for _, _, text in loaded_knowledge.tender_pages()))
        docx_text = (_compact("\n".join(line for block in blocks for line in _docx_lines(block)))
                     for _, _, blocks in _official_docx(loaded_knowledge))
        xlsx_text = (_compact(_xlsx_values(row)) for _, sheets in _official_xlsx(loaded_knowledge)
                     for sheet in sheets for row in sheet["rows"])
        tender_compact = "\x1f".join((pdf_text, *docx_text, *xlsx_text))
        authorizations = loaded_knowledge.authorizations
        auth_compact = _compact("\n".join(a.get("statement", "") for a in authorizations))
    except Exception:
        loaded_knowledge = None
        first_key = docs["bid"][0][0] if docs.get("bid") else "cover"
        findings.append({
            "doc": "bid", "key": first_key, "location": "tender:manifest", "rule": "tender_source_unavailable",
            "issue": "招标原件及认证转录读取失败，本次无法核对来源。",
            "action": "请检查冻结来源清单、原件完整性及扫描页 OCR 记录后重新核验。",
        })

    approved_hashes: set[str] = set()
    todo_counts = _check_todo_markers(docs, findings)
    _check_toc_and_bookmarks(docs, findings)
    _check_prescribed_response_order(docs, loaded_knowledge, findings)
    _check_native_response_forms(loaded_knowledge, docs, findings)
    _check_docx_response_tables(
        loaded_knowledge, docs, findings,
        root=Path(root) if root else None, approved_hashes=approved_hashes,
    )
    _check_performance_sequence(docs, findings)
    _check_performance_attachment_order(docs, loaded_knowledge, findings)
    _check_template_parentheses(docs, findings)
    _check_template_keys(docs, loaded_knowledge, findings)
    _check_overreach(docs, tender_compact, auth_compact, findings, loaded_knowledge)
    _check_credit_claims(docs, loaded_knowledge, authorizations, tender_compact, findings)
    _check_submission_text(docs, loaded_knowledge, authorizations, tender_compact, findings)
    _check_cover_dates(docs, loaded_knowledge, authorizations, findings)
    _check_evidence_and_gaps(docs, loaded_knowledge, findings)
    _check_missed_archive_credentials(docs, loaded_knowledge, findings)
    _check_unread_ocr_pages(docs, loaded_knowledge, findings)
    _check_mandatory_fixed_amounts(docs, loaded_knowledge, findings)
    _check_xlsx_commercial_coverage(docs, loaded_knowledge, findings)
    _check_evaluation_index(docs, loaded_knowledge, findings)
    _check_commitment_clauses(docs, loaded_knowledge, findings)
    if active_scope == "business_plus_tech_l1":
        _check_tech_l1_deliverables(docs, loaded_knowledge, tender_compact, auth_compact, findings)

    # Deduplicate identical (doc, key, location, rule) findings
    deduped = []
    seen = set()
    for item in findings:
        sig = (item.get("doc"), item.get("key"), item.get("location"), item.get("rule"), item.get("dimension"), item.get("step"))
        if sig not in seen:
            seen.add(sig)
            deduped.append(item)

    tiers = summarize_tiers(deduped)
    units_by_doc = {role: sum(len(blocks) for _, blocks in chapters) for role, chapters in docs.items()}
    result = {
        "passed": not deduped,
        "version": GUARDRAIL_VERSION,
        "mode": "semi_finished",
        "write_scope": active_scope,
        "todo_marker_counts": todo_counts,
        "tier_counts": tiers["counts"],
        "degradable": tiers["degradable"],
        "findings_signature": findings_signature(deduped),
        "costs": {
            "new_requests": 0,
            "new_known_estimated_usd_peak_upper": "0",
            "engine": "deterministic_local",
        },
        "coverage": {
            "by_doc": units_by_doc,
            "total_blocks": sum(units_by_doc.values()),
        },
        "findings": deduped,
    }
    if approved_hashes:
        result["approved_template_edit_hashes"] = sorted(approved_hashes)
    return result
