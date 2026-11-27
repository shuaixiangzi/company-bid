"""Independent recall of mechanically identifiable tender gates and score rows."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class StructuredRisk:
    item: dict
    metadata: dict


_INTRO = re.compile(r"(?:下列|以下)(?:的)?(?:(?:情形|情况|事项|行为)(?:之)?一|(?:任一|任意一)(?:种)?(?:情形|情况|事项|行为))")
_GATE = re.compile(r"无效|废标|否决|视为串通|不予受理|取消.{0,10}资格")
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_CN_NUMBERS = "一二三四五六七八九十"
_MARKER = re.compile(
    rf"(?:^|(?<=[\n：:；;。]))[ \t]*(?P<marker>"
    rf"[（(](?P<paren>[0-9０-９]+|[{_CN_NUMBERS}]+)[）)]|"
    rf"(?P<plain>[0-9０-９]+|[{_CN_NUMBERS}]+)[、．.]|(?P<circled>[{_CIRCLED}]))(?![\d．.])"
)
_HEADING = re.compile(r"^\s*(?:第[一二三四五六七八九十\d]+[章节]|\d+(?:[.．]\d+)+\s*\S)")
_BOUNDARY = re.compile(r"[。；;]\s*$")
_HAN_BREAK = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")

_SCORE_HEADER = re.compile(r"^(?:评分|计分|评审|评标)?(?:分值(?:上限)?|分数|权重|标准分|满分|最高分|得分)(?:[/（(]?(?:分|%)[）)]?)?$")
_RULE_HEADER = re.compile(r"^(?:评分|计分|打分|评审|评标)(?:依据|标准|准则|办法|方法|规则|说明|细则)$")
_TOPIC_HEADER = re.compile(r"^(?:序号|条款号|评分项(?:目)?|内容|类别|分项|评审因素|评审项目|评审内容|评审项|评分内容|评分因素|"
                           r"评分项目|评标因素|项目|评分指标|指标|分项名称|评分分项|[一二三四]级(?:指标|项目))$")
_SCORE_CUE = re.compile(r"评分|分值|权重|标准分|评审标准|评分准则|得分|扣分|加分")
_SCORE_RULE = re.compile(r"(?:得|加|减|扣)\s*\d+(?:\.\d+)?\s*分|满分|不得分|评分准则|评分依据|评审依据|不计分|计分")
_SCORE_NO_PROOF = re.compile(r"(?:无需|无须|不必|不需(?:要)?)(?:另行|单独)?(?:提供|提交|附上)(?:任何|相关)?(?:证明|材料|凭证)")
_SCORE_DECISIVE_DETAIL = re.compile(r"不得分|不计分|(?:得|为|计)\s*[0０]\s*分|(?:不存在|没有).{0,20}满分|"
                                    r"(?:开标|评标|评审|递交)(?:当日|当天)|" + _SCORE_NO_PROOF.pattern)
_SCORE_OUTCOME_ONLY = re.compile(r"(?:否则|本项|该项|均|一律|未提供者|未提交者|未附者)*(?:不得分|不计分|(?:得|为|计)\s*[0０]\s*分)[。；]?")
_DISPLAY_CITATION = re.compile(r"《[^》]+》(?:[（(][^）)]+[）)])?")
_SCORE_DETAILS_CAP = 156
_POINT = re.compile(r"^(?:[0-9０-９]+(?:[.．][0-9０-９]+)?\s*(?:[%％]|分)?|[一二三四五六七八九十]+\s*分)$")
_SYMBOLIC_SCORE = re.compile(r"^(?:[A-Z]\s*\d+|[-—/／])$")
_TOTAL = re.compile(r"^(?:(?:本项|本表|总分值)?(?:总计|小计|合计|总分|满分)|各项(?:小计|合计))\s*[:：]?(?:\s*\d+(?:\.\d+)?\s*(?:分|%)?)?$")
_PRICE_TOPIC = re.compile(r"^(?:投标|响应|磋商|最终)?(?:报价|价格)(?:分|评分|评审)?$")
_PRICE_RULE = re.compile(r"(?:报价|价格).{0,20}(?:[=＝]|计算公式)|(?:评标|磋商|评审|价格)基准价")
_PROOF_TERM = re.compile(r"《[^《》\n]{2,25}》|(?:身份证|获奖证书|荣誉证书|合同关键页|证明材料|扫描件|原件备查|格式自拟|年龄|"
                         r"(?:由[低高]到[高低])?排序|一般行政处罚信息|一般违法失信记录|无需提供|讲标|承诺)")
_SHORT_TOPIC_DETAIL = re.compile(r"(?:同类|类似|相关)(?:项目)?业绩|(?:最终|磋商|评标|响应|投标)?(?:报价|价格)(?:分值|得分)|"
                                 r"(?:评标|磋商|评审)基准价|(?:现场|投标人)?讲标内容|(?:人员|机构)资质")
_HARD_PRICE = re.compile(r"最高(?:投标|采购|报价)?限价|财政限额|控制金额|控制价|(?:采购|项目|标段|标包|报价|最高)预算(?:金额|价|上限)?|"
                         r"预算(?:金额|价|上限|\s*[:：]|\s*为[人民币0-9])|(?:总价|服务费|报价|费用).{0,12}包干|包干制|低于.{0,14}成本")
_HARD_DEADLINE = re.compile(r"截止时间\s*[:：]|截止时间.{0,16}\d{1,2}(?:时|:|：)\d{2}|(?:逾期|迟交).{0,24}(?:拒|不予|无效)|"
                            r"(?:签订?|签署|接到).{0,14}(?:合同|通知书?|通知).{0,16}"
                            r"[0-9一二两三四五六七八九十]+\s*(?:个)?\s*(?:工作日|天|日|小时|周|月).{0,8}(?:内|前).{0,12}(?:进场|开工|签订|签署|履行)|"
                            r"(?:进场|开工|签订合同|签署合同|交付).{0,10}(?:[0-9一二两三四五六七八九十]+\s*(?:个)?(?:工作日|天|日|小时|周|月)|期限|截止)|"
                            r"(?:服务期限?|投标有效期|响应有效期|磋商有效期)\s*(?:[:：]|为|自|见|不少于|不得|至少)|"
                            r"(?:服务期限?|投标有效期|响应有效期|磋商有效期).{0,12}[0-9一二两三四五六七八九十]+\s*(?:个)?(?:年|月|天|日)")
_HARD_SEAL = re.compile(r"密封|封装.{0,20}(?:盖章|盖.{0,5}公章|加盖)|(?:封套|外包封|封袋|包装).{0,20}(?:盖章|盖.{0,5}公章|加盖)")
_NO_SEAL_GATE = re.compile(r"^(?:\d+(?:\.\d+)+(?:[、.])?|\d+[、.])?(?:投标|响应)?(?:文件的?)?(?:封装|密封)(?:和?标记|要求)?[：:。]?$|"
                           r"(?:中标|成交)(?:后|供应商).{0,20}(?:档案|包装)")
_SENTENCE = re.compile(r"[^。；;]+[。；;]?")
_PRICE_NATURE = re.compile(r"最高限价|(?:采购|财政|项目)限额|控制金额|控制价|预算(?:金额|价|上限|[:：])|包干|低于.{0,14}成本")
_SEAL_NATURE = re.compile(r"投标|响应|文件|递交|提交|盖章|公章|封套|封袋|外包封|封装|密封件")
_REF_ONLY = re.compile(r"[:：]?(?:详)?见(?:本)?(?:招标文件|磋商文件|采购文件|第二章|投标人须知|供应商须知|前附表).*[。；;]?$")


def _display(text: str) -> str:
    return _HAN_BREAK.sub("", " ".join(text.split()))


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", "".join(text.split()))


def _selection(block_id, quote, *, row=None, column=None):
    return {"block_id": block_id, "row": row, "column": column, "quote": quote.strip()}


def _candidate(kind, spans, metadata, constraints=()):
    return StructuredRisk({"risk_type": kind, "summary": metadata["criterion"][:60],
                           "source_block_ids": list(dict.fromkeys(span["block_id"] for span in spans)),
                           "source_spans": spans, "key_constraints": list(dict.fromkeys(constraints))}, metadata)


def _chinese_number(value):
    if "十" not in value:
        return _CN_NUMBERS.index(value) + 1 if len(value) == 1 else 0
    tens, _, ones = value.partition("十")
    return 10 * (_CN_NUMBERS.index(tens) + 1 if len(tens) == 1 else 1) + (
        _CN_NUMBERS.index(ones) + 1 if len(ones) == 1 else 0
    )


def _marker_key(match):
    style = next(name for name in ("paren", "plain", "circled") if match[name] is not None)
    value = unicodedata.normalize("NFKC", match[style])
    if style == "circled":
        return style, int(value)
    return style + ("_digits" if value.isdecimal() else "_han"), (
        int(value) if value.isdecimal() else _chinese_number(value)
    )


def _paragraph_segments(text):
    markers = list(_MARKER.finditer(text))
    if markers and markers[0].start() > 0:
        yield None, 0, text[:markers[0].start()]
    elif not markers:
        yield None, 0, text
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        yield marker, marker.start("marker"), text[marker.start("marker"):end]


def _gate_lists(blocks, scope, margins):
    intro = None
    active = None
    for block_id, block in blocks.items():
        if block_id in margins:
            continue
        if block_id not in scope or block["kind"] != "paragraph":
            if active:
                yield from _gate_candidates(active)
            intro, active = None, None
            continue
        text = block.get("text", "")
        if not text.strip():
            continue
        for marker, start, fragment in _paragraph_segments(text):
            fragment = fragment.strip()
            if not fragment:
                continue
            if _INTRO.search(_normalized(fragment)):
                if active:
                    yield from _gate_candidates(active)
                intro, active = (block_id, start, fragment, block["source_id"]), None
                continue
            if intro and intro[3] != block["source_id"]:
                if active:
                    yield from _gate_candidates(active)
                intro, active = None, None
            if marker and intro and _GATE.search(_normalized(intro[2])):
                style, number = _marker_key(marker)
                if not active and number == 1:
                    active = {"intro": intro, "style": style, "children": []}
                if active and style == active["style"] and number == len(active["children"]) + 1:
                    active["children"].append((marker["marker"], [_selection(block_id, fragment)]))
                    continue
            if active:
                last = active["children"][-1][1]
                if not _BOUNDARY.search(last[-1]["quote"]) and not _HEADING.search(fragment) and (
                    marker is None or _marker_key(marker)[0] != active["style"]
                ):
                    last.append(_selection(block_id, fragment))
                    continue
                yield from _gate_candidates(active)
                intro, active = None, None
            if intro and marker is None and not _HEADING.search(fragment) and not _BOUNDARY.search(intro[2]):
                prior = intro[2] + fragment
                intro = (*intro[:2], prior, intro[3]) if len(prior) <= 220 else None
            else:
                intro = None
    if active:
        yield from _gate_candidates(active)


def _gate_candidates(active):
    block_id, start, title, _ = active["intro"]
    for marker, spans in active["children"]:
        criterion = _display("".join(span["quote"] for span in spans)).removeprefix(marker).strip("。；; ")
        if not criterion:
            continue
        yield _candidate("disqualification_gate", spans, {
            "basis": "enumerated_gate", "criterion": criterion, "group": f"{block_id}:{start}",
            "group_title": _display(title), "group_number": marker,
            "action": "按原文逐条核查本次投标，发现触发条件时提交经办负责人处理。",
        })


def _header(cells, *, native_header=False):
    labels = {column: _normalized(cell) for column, cell in cells.items()}
    if not native_header and not all(_TOPIC_HEADER.fullmatch(cell) or _SCORE_HEADER.fullmatch(cell)
                                    or _RULE_HEADER.fullmatch(cell) for cell in labels.values()):
        return None
    points = {column: text for column, text in labels.items() if _SCORE_HEADER.fullmatch(text)}
    rules = {column for column, text in labels.items() if _RULE_HEADER.fullmatch(text)}
    return points, rules


def _score_details(rule):
    parts = [part.strip("。；; ") for part in re.split(r"[。；;]|\n(?=(?:[（(][一二三四1-4][）)]|[1-9][、.]))", rule)
             if part.strip()]
    compact_parts = [_display(part) for part in parts]
    compact_parts = [part for part in compact_parts if not _RULE_HEADER.fullmatch(part.strip("：:"))]
    if not compact_parts:
        return ""
    # Keep the actual condition when short. In long rubrics preserve the opening
    # condition and the proof/exception cues. The exact complete rule stays in the audit span.
    full_rule = "；".join(compact_parts)
    if len(full_rule) <= _SCORE_DETAILS_CAP:
        return full_rule
    first = re.sub(r"^(?:[（(][一二三四1-4][）)])?(?:评审|评分|计分)(?:内容|依据)\s*[:：]", "", compact_parts[0]).strip()
    if len(first) <= 90:
        choices = [first]
    else:
        short = re.split(r"[，,]", first)
        choices = [next((part for part in short if 10 <= len(part) <= 70), "")]
    decisive = []
    for part in compact_parts:
        fragments = [fragment.strip() for fragment in re.split(r"(?<!\d)[，,]|[，,](?!\d)", part)]
        for index, fragment in enumerate(fragments):
            if not _SCORE_DECISIVE_DETAIL.search(fragment):
                continue
            if _SCORE_OUTCOME_ONLY.fullmatch(fragment):
                if not index or not fragments[index - 1]:
                    continue
                condition = fragments[index - 1]
                if len(condition) > 75:
                    condition = _DISPLAY_CITATION.sub("原文规定", condition)
                fragment = condition + "，" + fragment
            if len(fragment) <= 86:
                decisive.append(fragment)
    if decisive:
        choices = list(dict.fromkeys([*decisive, *choices]))
    for part in compact_parts[1:]:
        if len(part) <= 62 and _PROOF_TERM.search(part) and not any(part in value for value in choices):
            choices.append(part)
    kept = []
    for part in choices:
        if (part and not _SCORE_OUTCOME_ONLY.fullmatch(part) and not any(part in previous for previous in kept)
                and sum(map(len, kept)) + len(kept) + len(part) <= _SCORE_DETAILS_CAP):
            kept.append(part)
    return "；".join(kept).rstrip("，、；")


def _score_row(block_id, row_number, row, header, vertical_categories, price_context):
    cells = {column: cell for column, cell in enumerate(row) if cell.strip() and column not in vertical_categories}
    point_columns, rule_columns = header or ({}, set())
    if not cells or any(_TOTAL.fullmatch(_normalized(cell)) for column, cell in cells.items()
                        if column not in point_columns and column not in rule_columns):
        return None
    points = {column: _display(cell) for column, cell in cells.items() if column in point_columns and
              (_POINT.fullmatch(_normalized(cell)) or _SYMBOLIC_SCORE.fullmatch(_normalized(cell)))}
    if not points:
        points = {column: _display(cell) for column, cell in cells.items()
                  if re.fullmatch(r"\d+(?:\.\d+)?(?:分|%)", _normalized(cell))}
    rules = {column: cell for column, cell in cells.items() if column in rule_columns and column not in points and
             not _POINT.fullmatch(_normalized(cell)) and not _SYMBOLIC_SCORE.fullmatch(_normalized(cell))}
    if not rules:
        rules = {column: cell for column, cell in cells.items() if column not in points and
                 (_SCORE_RULE.search(_display(cell)) or _PRICE_RULE.search(_display(cell))) and
                 len(_normalized(cell)) >= 8}
    # Explicit score columns also occur with detailed prose without repeating the
    # scoring words. Treat it as a rule only when the row still has a separate topic.
    if points and not rules:
        prose = [(column, cell) for column, cell in cells.items() if column not in points and
                 not _normalized(cell).isdecimal()]
        if len(prose) >= 2 and len(_normalized(prose[-1][1])) >= 8:
            rules = dict(prose[-1:])
    topics = [(column, _display(cell)) for column, cell in cells.items()
              if column not in points and column not in rules and not _normalized(cell).isdecimal()
              and not _TOPIC_HEADER.fullmatch(_normalized(cell))]
    if not topics:
        return None
    topic_column, topic = topics[-1]
    point = next(iter(points.values()), None)
    linked_price_rule = bool(point and _PRICE_TOPIC.fullmatch(_normalized(topic)) and price_context)
    if not rules and not linked_price_rule:
        return None
    details = "；".join(filter(None, (_score_details(rule) for rule in rules.values())))
    if linked_price_rule and not details:
        details = _score_details("。".join(span["quote"] for span in price_context))
    spans = [_selection(block_id, cells[column], row=row_number, column=column)
             for column in sorted({topic_column, *points, *rules})]
    if linked_price_rule and not rules:
        spans.extend(price_context)
    point_column = next(iter(points), None)
    point_label = point
    if point and _normalized(point).replace(".", "").isdigit() and point_columns.get(point_column) == "权重":
        point_label = "权重" + point
    elif point and _normalized(point).replace(".", "").isdigit():
        point_label = point + "分"
    criterion = topic + (f"（{point_label}）" if point_label else "") + ("：" + details if details else "")
    proof_terms = list(dict.fromkeys(match[0] for rule in rules.values() for match in _PROOF_TERM.finditer(_display(rule))
                                    if match[0] not in {"证明材料", "扫描件", "原件备查", "承诺", "无需提供"}))
    omitted_terms = [term for term in proof_terms if term not in details]
    if omitted_terms:
        criterion += "；核对" + "、".join(omitted_terms)
    extra_topics = [match[0] for span in spans for match in _SHORT_TOPIC_DETAIL.finditer(_display(span["quote"]))]
    topic_terms = list(dict.fromkeys([topic, *(extra_topics if len(_normalized(topic)) <= 2 else [])]))
    metadata = {"basis": "scoring_row", "criterion": criterion, "criterion_terms": topic_terms,
                "row_anchor": {"block_id": block_id, "row": row_number},
                "action": ("按原文核对计分条件、查询时间和免交材料范围。"
                           if any(_SCORE_NO_PROOF.search(_display(rule)) for rule in rules.values())
                           else "按该评分行核对对应响应、分值与证明，补齐原文要求的材料或安排。")}
    if proof_terms:
        metadata["supporting_terms"] = proof_terms
    if point_label:
        metadata["point_value"] = point_label
    return _candidate("scoring_criterion", spans, metadata, (topic,))


def _scoring_rows(blocks, scope, margins):
    header = None
    pending = None
    price_context = []
    source_id = None
    for block_id, block in blocks.items():
        if block_id in margins:
            continue
        if source_id != block["source_id"] or block_id not in scope or block["kind"] not in {"paragraph", "table"}:
            if pending:
                yield pending
            header, pending, price_context = None, None, []
        source_id = block["source_id"]
        if block_id not in scope:
            continue
        if block["kind"] == "paragraph":
            text = block.get("text", "")
            if scope[block_id] == "evaluation_scoring" and _PRICE_RULE.search(_display(text)):
                price_context = [*price_context[-2:], _selection(block_id, text)]
            elif price_context and (scope[block_id] != "evaluation_scoring" or
                                    block["ordinal"] - blocks[price_context[-1]["block_id"]]["ordinal"] > 8):
                price_context = []
            if text.strip():
                if pending:
                    yield pending
                header, pending = None, None
            continue
        if block["kind"] != "table":
            continue
        if block.get("origin", "native") != "native":
            if pending:
                yield pending
            header, pending, price_context = None, None, []
            continue
        rows = block["rows"]
        width = max((len(row) for row in rows), default=0)
        inherited = header is not None and header[0] == width
        current = header[1] if inherited else None
        vertical = {merge["column"] for merge in block.get("merges", []) if merge.get("row_span", 1) > 1}
        known_headers = set(block.get("header_rows", []))
        nonempty_rows = [{column: cell for column, cell in enumerate(row) if cell.strip()} for row in rows]
        headers = [_header(cells, native_header=index in known_headers) if cells else None
                   for index, cells in enumerate(nonempty_rows)]
        has_score_layout = any(header_row and header_row[0] for header_row in headers)
        has_score_language = _SCORE_CUE.search(block.get("text", "")) and any(
            _SCORE_RULE.search(_display(cell)) for row in rows for cell in row
        )
        if not (has_score_layout or has_score_language or inherited):
            if pending:
                yield pending
            header, pending, price_context = None, None, []
            continue
        for row_number, (row, nonempty, found_header) in enumerate(zip(rows, nonempty_rows, headers, strict=True)):
            if not nonempty:
                continue
            if found_header is not None:
                current = found_header
                continue
            if (row_number == 0 and inherited and not has_score_layout and pending and current and
                    set(nonempty) <= current[1] and any(_SCORE_RULE.search(_display(cell)) for cell in nonempty.values())):
                for column, cell in nonempty.items():
                    pending.item["source_spans"].append(_selection(block_id, cell, row=row_number, column=column))
                pending.item["source_block_ids"].append(block_id)
                details = _score_details("。".join(nonempty.values()))
                if details:
                    pending.metadata["criterion"] += "；" + details
                continue
            candidate = _score_row(block_id, row_number, row, current, vertical, price_context)
            if candidate:
                if pending:
                    yield pending
                pending = candidate
        header = (width, current) if current is not None else None
        price_context = []
    if pending:
        yield pending


def _business_kinds(quote):
    normalized = _normalized(quote)
    if not normalized or len(normalized) <= 5:
        return
    if _REF_ONLY.search(normalized) and not re.search(r"不得|必须|具备|不超过|\d+(?:元|月|年|日)", normalized):
        return
    if match := _HARD_PRICE.search(normalized):
        price_detail = normalized[match.start():]
        # Avoid headings and incidental planning commentary. Retain both actual
        # constraints and operative references to a limit in another clause.
        if (len(price_detail) > len(match[0]) or _PRICE_NATURE.search(normalized)) and not re.fullmatch(
                r"(?:[一二三四五六七八九十\d]+[、.])?(?:项目|采购)?(?:预算金额|最高限价|报价要求)[:：]?", normalized
        ):
            yield "quotation_or_price_cap"
    if _HARD_DEADLINE.search(normalized) and not re.search(r"^(?:澄清|修改|异议|质疑)(?:[／/](?:修改|澄清))?事项", normalized):
        yield "disqualification_gate"
    if _HARD_SEAL.search(normalized) and _SEAL_NATURE.search(normalized) and not _NO_SEAL_GATE.search(normalized):
        yield "signing_or_authorization"


def _business_action(kind, quote):
    if kind == "quotation_or_price_cap":
        if "包干" in quote:
            return "按原文逐项核对包干费用范围及最终报价。"
        if re.search(r"低于.{0,14}成本", _normalized(quote)):
            return "以本项目成本测算核对报价，按原文保留说明和证明。"
        return "按原文核对限价、计价口径及最终报价表。"
    if kind == "signing_or_authorization":
        return "按原文核对密封件、封装位置和应盖印章。"
    if re.search(r"进场|开工|签订合同|签署合同|服务期|有效期", quote):
        return "核对原文的期限和起算点，落实在本次响应和办理计划中。"
    return "按原文核对递交截止时间、迟交后果与递交安排。"


def _business_candidate(kind, spans):
    quote = " ".join(span["quote"] for span in spans)
    criterion = _display(quote).strip("。；; ")
    if not criterion:
        return None
    return _candidate(kind, spans, {"basis": "hard_business", "criterion": criterion,
                                    "action": _business_action(kind, quote)})


def _business_parts(blocks, ranges, allowed):
    def order(entry):
        block_id, row, column = entry
        return blocks[block_id]["ordinal"], row if row is not None else -1, column if column is not None else -1

    for block_id, row, column in sorted(ranges, key=order):
        if block_id not in allowed:
            continue
        block = blocks[block_id]
        if row is None:
            raw = block.get("text", "")
        else:
            raw = block["rows"][row][column]
        for start, end in sorted(set(ranges[block_id, row, column])):
            if raw[start:end].strip():
                yield block_id, row, column, start, raw[start:end]


def _business_units(blocks, ranges, allowed, margins):
    current = []
    by_order = list(blocks)
    for part in _business_parts(blocks, ranges, allowed):
        block_id, row, _, _, text = part
        if current:
            prior_block, prior_row, _, _, prior_text = current[-1]
            previous, block = blocks[prior_block], blocks[block_id]
            intervening = by_order[previous["ordinal"] + 1:block["ordinal"]]
            joins_line = (prior_row is None and row is None and block_id != prior_block and
                          previous.get("page") is not None and block.get("page") is not None and
                          block["source_id"] == previous["source_id"] and all(key in margins for key in intervening) and
                          not _BOUNDARY.search(prior_text) and not _HEADING.search(text) and not _MARKER.match(text))
            if len(current) >= 24 or (block_id, row) != (prior_block, prior_row) and not joins_line:
                yield current
                current = []
        current.append(part)
    if current:
        yield current


def _business_unit_kind(unit):
    row = unit[0][1]
    text = " ".join(part[4] for part in unit)
    normalized = _normalized(text)
    if row is not None and not re.search(r"[0-9]|应当|要求|不得|无效|拒收|必须|盖章|不超过|未超过|包干|低于", normalized):
        return
    yield from _business_kinds(text)


def _hard_business(blocks, scope, indexed, landed, allowed, margins):
    cited = {}
    emitted = set()
    for rid, (requirement, ranges) in indexed.items():
        if requirement.get("ignored"):
            continue
        placements = {place["kind"] for place in landed.get(rid, [])}
        l3_only = placements == {"review_action"}
        for unit in _business_units(blocks, ranges, allowed, margins):
            for kind in _business_unit_kind(unit):
                proof = []
                for block_id, row, column, start, text in unit:
                    key = block_id, row, column, kind
                    left = start + len(text) - len(text.lstrip())
                    right = start + len(text.rstrip())
                    cited.setdefault(key, []).append((left, right))
                    proof.append((key, left, right))
                identity = tuple(proof)
                if l3_only and identity not in emitted:
                    emitted.add(identity)
                    spans = [_selection(block_id, text, row=row, column=column) for block_id, row, column, _, text in unit]
                    yield _business_candidate(kind, spans)
    # Recall explicit constraints missing from N2 only from already selected
    # tender paragraphs. A score or an unselected contract clause cannot enter
    # through this path. Technical-spec clauses require authenticated N2 scopes.
    for block_id, role in scope.items():
        block = blocks[block_id]
        if block_id in margins or block["kind"] != "paragraph" or role in {"evaluation_scoring", "qualification"}:
            continue
        for sentence in _SENTENCE.finditer(block.get("text", "")):
            text = sentence[0].strip()
            if not text:
                continue
            left = sentence.start() + len(sentence[0]) - len(sentence[0].lstrip())
            right = left + len(text)
            for kind in _business_kinds(text):
                if any(start <= left and end >= right for start, end in cited.get((block_id, None, None, kind), [])):
                    continue
                yield _business_candidate(kind, [_selection(block_id, text)])


def scan_high_risk_sources(blocks, scope, indexed, landed, *, hard_business_scope=None, safe_skips=()) -> list[StructuredRisk]:
    """Return source selections for grounding and placement comparison by N3."""
    margins = set(safe_skips or ())
    allowed = hard_business_scope if hard_business_scope is not None else scope
    return [*_gate_lists(blocks, scope, margins), *_scoring_rows(blocks, scope, margins),
            *_hard_business(blocks, scope, indexed, landed, allowed, margins)]
