"""Zero-cost deterministic semi-finished business guardrail for draft_publish."""

from __future__ import annotations

import re
import unicodedata


GUARDRAIL_VERSION = "semi-finished-guardrail.v6"

_REF_RE = re.compile(r"\[\[page:([A-Za-z][A-Za-z0-9_]{0,38})\]\]")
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
    r"待核算|待经办|待定|待决策|待补|待编|待报价|待确认|待评委|不预估|不计分|暂不计|暂缓|留空|0\s*分?[（(]待|^\s*[-—/]*\s*$"
)
_BARE_SCORE_CLAIM_RE = re.compile(
    r"^\s*\d+(?:\.\d+)?\s*(?:分)?\s*(?:[（(](?:满分|上限|待核实|目标)[^）)]*[）)])?\s*$"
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
_VETO_MANDATORY_RE = re.compile(
    r"(?:否决|废标|无效响应|无效投标|不得修改|不得更改|不得调整|不得变动|不得遗漏|"
    r"不按(?:此|规定|上述|要求)?(?:金额|数额|标准)?(?:填报|计入|报价)|必须(?:按|计入|包含))"
)
_CONTROL_PRICE_PREFIX_RE = re.compile(r"(?:最高(?:投标|响应)?限价|采购控制价|招标控制价|控制价|限价|预算金额|概算)\s*[:：为是]?\s*$")
_AMOUNT_TOKEN_RE = re.compile(
    r"(?<!\d)(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,4})?|\d{3,}(?:\.\d{1,4})?)\s*(?P<unit>万元|元)?"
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
        try:
            locator = {"source_id": block["source_id"]} if "source_id" in block else {}
            rows = loaded_knowledge.tender_table(block["page"], block["table"], **locator)["rows"]
        except (KeyError, ValueError):
            # Rendering already rejects invalid frozen table references.
            return None
        row_index = ctx["row_index"] - 1
        if not (0 <= row_index < len(rows) and 0 <= col < len(rows[row_index])):
            return None
        row, headers = list(rows[row_index]), rows[0]
        original = row[col]
        for r, c, value in block["fills"]:
            if r == row_index and 0 <= c < len(row):
                row[c] = value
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
                    "issue": "封面日期栏不得直接填入具体年月（如招标印发年月），无公司明确递交日期决定时请留空为“2026 年   月   日”或“【待填】”。",
                    "action": "请按相应用途留空日期，或使用公司明确确认的本次封面日期。",
                })
                break
            prior_label = None


def _has_negation_before(text: str, start: int) -> bool:
    window = text[max(0, start - 16):start]
    return bool(_NEGATION_PREFIX_RE.search(window))


def _iter_doc_texts(docs: dict[str, list[tuple[str, list[dict]]]]):
    """Yield (doc, key, location, text, context) for every text paragraph and table cell."""
    for doc, chapters in docs.items():
        for key, blocks in chapters:
            for b_idx, block in enumerate(blocks, 1):
                btype = block["type"]
                if btype in {"title", "heading", "p"}:
                    yield doc, key, f"block:{b_idx}", block.get("text", ""), {"type": btype, "block": block}
                elif btype in {"evidence", "group", "issued_form"} and block.get("caption"):
                    yield doc, key, f"block:{b_idx}:caption", block.get("caption", ""), {"type": btype, "block": block}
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
                    for fill in block.get("fills", []):
                        if len(fill) == 3:
                            r0, c0, val = fill
                            yield doc, key, f"block:{b_idx}:fill:{r0 + 1}:{c0 + 1}", val or "", {
                                "type": "source_fill",
                                "block": block,
                                "row_index": r0 + 1,
                                "col_index": c0 + 1,
                            }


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
            for m in _REF_RE.finditer(text):
                target = m.group(1)
                if target not in anchors:
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "dangling_pageref",
                        "issue": f"页码引用 [[page:{target}]] 在本文档中找不到对应章节或书签。",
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
                if kind not in {"group", "evidence"}:
                    continue
                gid = block.get("group_id") if kind == "group" else evidence.get(block.get("evidence_id"), {}).get("group_id")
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


def _check_overreach(docs: dict, tender_compact: str, auth_compact: str, findings: list[dict]):
    for doc, key, loc, raw_text, ctx in _iter_doc_texts(docs):
        text = _norm(raw_text)
        if not text:
            continue

        # 1. Qualification overreach phrases
        for pat, msg in _OVERREACH_QUAL_PATTERNS:
            for m in pat.finditer(text):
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
                if not _has_negation_before(text, m.start()):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_score",
                        "matched": m.group(0), "issue": msg,
                        "action": "删除自估分数与满分断言，仅保留招标评分规则并将本公司得分标为【待经办核算】。",
                    })
                    break

        # 3. Table-cell specialized checks (self-score column & sensitive qualification status column)
        if ctx.get("type") == "table_cell" and ctx["row_index"] > 1:
            headers = [_norm(h) for h in ctx.get("headers", [])]
            c_idx = ctx["col_index"] - 1
            col_header = headers[c_idx] if 0 <= c_idx < len(headers) else ""
            row_text = " ".join(_norm(c) for c in ctx.get("row", []))

            if _SELF_SCORE_COL_RE.search(col_header):
                if not _PENDING_SCORE_CELL_RE.search(text) and _BARE_SCORE_CLAIM_RE.search(text):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_self_score_cell",
                        "matched": text[:60],
                        "issue": f"自评/预估列（“{col_header}”）写入了确定或预估分值“{text[:40]}”，违反半成品不替人算分原则。",
                        "action": "将该自评单元格改为“【待经办核算】”（或“待报价/待决策/待编”），不在稿中预填得分。",
                    })

            if _QUAL_STATUS_COL_RE.match(col_header) and _QUAL_SENSITIVE_ROW_RE.search(row_text):
                if _BARE_QUAL_PASS_RE.match(text):
                    findings.append({
                        "doc": doc, "key": key, "location": loc, "rule": "overreach_qual_status_cell",
                        "matched": text[:40],
                        "issue": f"资格/评审自检表敏感项的状态栏直接填写了“{text}”，未体现待补件/待签章/待经办确认状态。",
                        "action": "改为具体现状（如“候选在册，缺签章页/待经办核验”或“文本在册，待签章”），不得直接标“满足/已具备”。",
                    })

        # 4. Unilateral conflict resolution / unapproved manufacturer identity / fabricated notice deadline
        if doc == "bid" and _UNILATERAL_MANUFACTURER_RE.search(text) and "制造商" not in auth_compact:
            if not _has_negation_before(text, _UNILATERAL_MANUFACTURER_RE.search(text).start()):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unapproved_identity",
                    "matched": _UNILATERAL_MANUFACTURER_RE.search(text).group(0),
                    "issue": "缺少公司本次明确决定时，不得仅凭营业执照经营范围宣称“拟以制造商身份响应”。",
                    "action": "改为“【待经办确认：以制造商还是代理商身份响应】”，并在待办清单列为 P0 决策项。",
                })

        if _SIMULTANEOUS_SATISFY_RE.search(text) and "能否同时满足" not in text and "是否同时满足" not in text:
            m = _SIMULTANEOUS_SATISFY_RE.search(text)
            if not _has_negation_before(text, m.start()):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unilateral_conflict_resolution",
                    "matched": m.group(0),
                    "issue": "招标条款存在冲突时，禁止自行宣称“两项同时满足”，须保留原文分歧并提请澄清。",
                    "action": "将冲突条款正文响应改为【待采购人澄清后经办确认】，并在待办清单列明冲突原件物理页与澄清问句。",
                })

        if doc == "bid" and _FIRST_BATCH_COMMIT_RE.search(text):
            m = _FIRST_BATCH_COMMIT_RE.search(text)
            if "首批" not in tender_compact and "首批" not in auth_compact and not _has_negation_before(text, m.start()):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unapproved_delivery_commitment",
                    "matched": m.group(0),
                    "issue": "采购原件未写明“首批”交付划分且无公司授权决定，禁止在响应函/报价表/响应表中对外承诺首批交付时限。",
                    "action": "保留招标两处原文物理页与口径冲突提示，交付期填位改标【待澄清后经办填写】。",
                })

        if doc == "bid" and (m := _NOTICE_DEADLINE_RE.search(text)):
            phrase = _compact(m.group(0))
            if phrase not in tender_compact and phrase not in auth_compact and not _has_negation_before(text, m.start()):
                findings.append({
                    "doc": doc, "key": key, "location": loc, "rule": "unapproved_delivery_commitment",
                    "matched": m.group(0),
                    "issue": f"采购原件未出现“{m.group(0)}”的起算约定且无公司决定，禁止擅自新增交付时限承诺。",
                    "action": "删除自行拟定的通知起算时限，改为引用原件分批要求并标【待澄清后确认】。",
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


def _extract_amount_canonicals(text: str) -> set[str]:
    found: set[str] = set()
    normed = _norm(text)
    for m in _AMOUNT_TOKEN_RE.finditer(normed):
        raw = m.group("num")
        unit = m.group("unit")
        canonical = _canonical_amount(raw, unit)
        if canonical:
            found.add(canonical)
    return found


def _check_mandatory_fixed_amounts(docs: dict, loaded_knowledge, findings: list[dict]):
    """Block publish when a tender page declares a veto-linked fixed/provisional amount absent from both docs."""
    if loaded_knowledge is None:
        return

    all_doc_text = "\n".join(text for _, _, _, text, _ in _iter_doc_texts(docs))
    covered_amounts = _extract_amount_canonicals(all_doc_text)
    first_bid_key = docs["bid"][0][0] if docs.get("bid") else "quote"

    for source_id, page_no, raw_page in loaded_knowledge.tender_pages():
        page_text = _norm(raw_page)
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
            for m in _AMOUNT_TOKEN_RE.finditer(window):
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

        missing = [display for canon, display in required_on_page if canon not in covered_amounts]
        if missing:
            primary = source_id == loaded_knowledge.pdf_row["source_id"]
            location = f"tender:page:{page_no}" if primary else f"tender:{source_id}:page:{page_no}"
            source_label = "招标原件" if primary else f"招标附件（{source_id}）"
            source_arg = "" if primary else f", source_id={source_id!r}"
            findings.append({
                "doc": "bid",
                "key": first_bid_key,
                "location": location,
                "rule": "missing_mandatory_fixed_amount",
                "matched": ", ".join(missing[:4]),
                "issue": (
                    f"{source_label}物理第 {page_no} 页载有与否决/不得更改条款关联的固定或暂估金额"
                    f"（{'、'.join(missing[:4])}），但《投标文件》与《待办与风险清单》均未列出该金额。"
                ),
                "action": (
                    f"请调用 bid_tender_page(page={page_no}{source_arg}) 核读该页全部内容及前后报价表，"
                    "在《投标文件》报价章保留对应固定/暂估金额及独立填报槽，并在《待办与风险清单》P0/P1 明列提醒。"
                ),
            })


def verify_semi_finished(manifest_path, docs: dict, root, title: str) -> dict:
    """Run deterministic zero-cost guardrail checks on semi-finished business docs."""
    if __package__:
        from . import knowledge
    else:
        import knowledge

    findings: list[dict] = []
    loaded_knowledge = None
    tender_compact = ""
    auth_compact = ""
    authorizations = []
    try:
        loaded_knowledge = knowledge._knowledge(manifest_path)
        tender_compact = _compact("\n".join(text for _, _, text in loaded_knowledge.tender_pages()))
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

    _check_toc_and_bookmarks(docs, findings)
    _check_performance_sequence(docs, findings)
    _check_performance_attachment_order(docs, loaded_knowledge, findings)
    _check_template_parentheses(docs, findings)
    _check_overreach(docs, tender_compact, auth_compact, findings)
    _check_cover_dates(docs, loaded_knowledge, authorizations, findings)
    _check_evidence_and_gaps(docs, loaded_knowledge, findings)
    _check_mandatory_fixed_amounts(docs, loaded_knowledge, findings)

    # Deduplicate identical (doc, key, location, rule) findings
    deduped = []
    seen = set()
    for item in findings:
        sig = (item.get("doc"), item.get("key"), item.get("location"), item.get("rule"))
        if sig not in seen:
            seen.add(sig)
            deduped.append(item)

    units_by_doc = {role: sum(len(blocks) for _, blocks in chapters) for role, chapters in docs.items()}
    return {
        "passed": not deduped,
        "version": GUARDRAIL_VERSION,
        "mode": "semi_finished",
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
