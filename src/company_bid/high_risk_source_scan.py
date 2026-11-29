"""Independent recall of mechanically identifiable tender gates and score rows."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .grounding import _compact as _compact_with_offsets, match_grounded_span_normalized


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
_PRICE_FORMULA = re.compile(r"(?:报价|价格)(?:评分|得分|分)\s*[=＝]|"
                            r"(?:评标|磋商|评审|价格)基准价.{0,45}(?:计算|满分|[=＝])|"
                            r"(?:报价|价格)(?:评分|得分|分).{0,22}(?:公式(?:为|如下)|根据.{0,16}计算)")
_AUDIT_SECTION = re.compile(r"^(?:招标公告|采购公告|投标人须知|供应商须知|投标文件格式|响应文件格式|"
                             r"合同(?:文本|条款|格式|附件)|(?:采购|技术|服务|商务)(?:要求|需求))(?:[：:]|$)")
_QUAL_TITLE = re.compile(r"^(?:投标文件|响应文件|评标|评审)?(?:资格性?|符合性|响应性|形式|初步)"
                         r"(?:审查|检查|评审|审核)(?:标准|表|项目|要素)*[：:]?$")
_QUAL_FACTOR = re.compile(r"^(?:资格|评审|审查|检查|审核)(?:因素|项目|内容|要点|指标)$")
_QUAL_STANDARD = re.compile(r"^(?:资格|评审|审查|检查|审核)(?:标准|条件|要求|依据)$")
_QUAL_RULE = re.compile(r"必须|应(?:当|提供|具备|符合|提交|为)|须|具备|提供|符合|满足|不得|不(?:接受|允许|存在)|"
                        r"[未无]被列入|[未无]有|没有|有效|齐全|按.{0,20}(?:要求|规定)|" + _GATE.pattern)
_RESPONSE_COLUMN = re.compile(r"^(?:(?:投标人|响应人|供应商|投标|响应|应答)(?:响应|应答|填写|填报|偏离|说明|情况|内容|说明栏)|"
                              r"(?:正|负|无)?偏离(?:情况|说明|对照|表)|是否(?:响应|偏离)|对应(?:材料|证明)?页码|证明材料所在页码)[：:]?$")
_RESPONSE_GRID_TITLE = re.compile(r"^(?:(?:资格性?|符合性|响应性|形式|初步)(?:审查|检查|评审)应答|"
                                  r"(?:技术|商务|合同条款)(?:偏离|响应|对照|应答)|(?:投标人|供应商|响应人)应答)表[：:]?$")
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
_BUSINESS_SECTION_NUMBER = re.compile(r"^(?:第[一二三四五六七八九十\d]+(?:章|节|部分)|[IVX]+[.、]?|[一二三四五六七八九十]+[.、]|\d+(?:\.\d+)*[.、])")
_BUSINESS_SECTION = re.compile(r"(?:项目|采购|招标)?商务(?:要求|需求|条款|条件)")
_BUSINESS_SECTION_END = re.compile(r"(?:技术|施工|质量|服务|工程|采购)(?:要求|需求|方案|条件|条款)|"
                                   r"(?:拟签订的|采购|施工|工程|服务|供货|建设)?合同(?:范本|样本|模板|文本|格式|协议书|条款|附件)|"
                                   r"(?:投标|响应)文件格式")
_COMPLETION_LABEL = re.compile(r"(?:(?:总|计划|施工|建筑|建设|工程|合同|交货)?工期|(?:完工|竣工|履约|合同履行|交付)期(?:限)?)(?:要求)?")
_COMPLETION_NAME_COLUMN = re.compile(r"条款(?:名称|项目)|项目(?:名称)?|事项(?:名称)?|商务(?:条款|项目|要求|事项)|要求项目")
_COMPLETION_VALUE_COLUMN = re.compile(r"说明|内容|要求|条款内容|具体(?:要求|内容)|(?:商务|采购)(?:要求|条款)|"
                                      r"起算(?:时间|点|条件|事件)|起始(?:时间|条件)|时长|期限|工期|(?:完成|验收|交付)(?:条件|要求|标准|事项)")
_COMPLETION_ALTERNATIVE = re.compile(r"或|二选一|任选|以下任一")
_COMPLETION_DEADLINE = re.compile(
    r"(?P<trigger>(?:自|从)?(?:合同(?:签订(?:并)?生效|签署(?:并)?生效|签订|签署|生效)|"
    r"(?:收到|接到|下达|发出)(?:(?:发包人|采购人|招标人)(?:的)?)?(?:开工令|开工通知书?)|"
    r"(?:开工令|开工通知书?)(?:下达|发出)|(?:实际|正式)?开工)"
    r"(?:之日(?:起|后|算起)|当日起|起|后)?(?:开始计算|起算|算起|计算)?)"
    r"[,:]?(?:(?:总|计划|施工|工程)?(?:工期|履约期限)(?:为|:)?)?(?:不超过|不得超过|最长为|应于|应在|须在|限于)?"
    r"(?P<duration>(?:\d+(?:\.\d+)?|[〇零一二两三四五六七八九十百千]+)(?:个)?(?:日历日|日历天|工作日|自然日|天|日|周|月))"
    r"(?:以内|之内|内)?[,:]?(?:应|须|必须|并)?"
    r"(?P<finish>(?:完成(?:本项目|全部|工程|项目)?(?:竣工验收|交工验收|交付验收|施工|交付|履约|验收|竣工)|"
    r"(?:全部)?完工|竣工验收(?:合格)?|交工验收(?:合格)?|交付(?:使用)?|竣工)"
    r"(?:(?:并|且|[,、])(?:完成|通过)?(?:竣工|交工|交付)?验收(?:合格)?)?)"
)
_SUBMISSION = re.compile(r"(?:递交|送达|提交)(?:本次)?(?:投标|响应|磋商)(?:文件|材料)|"
                         r"(?:投标|响应|磋商)(?:文件|材料)(?:的)?(?:递交|送达|提交)")
_SUBMISSION_DETAILS = {
    "site": re.compile(r"\d+\s*(?:号楼|室|房|号)|(?:递交|送达|提交)(?:地点|地址)[：:]\S{4,}"),
    "mail": re.compile(r"邮寄|快递|收件(?:人|地址)|签收"),
    "papers": re.compile(r"(?:携带|随附|随同|出示|现场提交).{0,155}(?:身份证|营业执照|授权委托书|公函|证明材料)"),
}
_HARD_SEAL = re.compile(r"密封|封装.{0,20}(?:盖章|盖.{0,5}公章|加盖)|(?:封套|外包封|封袋|包装).{0,20}(?:盖章|盖.{0,5}公章|加盖)")
_NO_SEAL_GATE = re.compile(r"^(?:\d+(?:\.\d+)+(?:[、.])?|\d+[、.])?(?:投标|响应)?(?:文件的?)?(?:封装|密封)(?:和?标记|要求)?[：:。]?$|"
                           r"(?:中标|成交)(?:后|供应商).{0,20}(?:档案|包装)")
_SENTENCE = re.compile(r"[^。；;]+[。；;]?")
_PRICE_NATURE = re.compile(r"最高限价|(?:采购|财政|项目)限额|控制金额|控制价|预算(?:金额|价|上限|[:：])|包干|低于.{0,14}成本")
_SEAL_NATURE = re.compile(r"投标|响应|文件|递交|提交|盖章|公章|封套|封袋|外包封|封装|密封件")
_REF_ONLY = re.compile(r"[:：]?(?:详)?见(?:本)?(?:招标文件|磋商文件|采购文件|第二章|投标人须知|供应商须知|前附表).*[。；;]?$")
_INSURANCE_ACTION = r"(?:缴纳|交纳|购买|办理|参加|缴交|投保)"
_INSURANCE_DUTY = r"(?:依法|依照.{0,15}(?:法|规定)|按.{0,15}(?:法|规定)|须|应(?:当)?|必须)"
_INSURANCE_COVERAGE = (r"(?:五险一金|社会保险|社保(?!卡|查询|截图|凭证|证明|政策|记录|资料|险种|系统)|工伤保险|住房公积金|"
                       r"(?:意外伤害|雇主责任)(?:保险|险))")
_LABOR_INSURANCE = re.compile(rf"{_INSURANCE_DUTY}.{{0,35}}?{_INSURANCE_ACTION}.{{0,16}}?{_INSURANCE_COVERAGE}|"
                              rf"{_INSURANCE_COVERAGE}[^，,]{{0,18}}?(?:{_INSURANCE_DUTY}|由).{{0,26}}?{_INSURANCE_ACTION}")
_INSURANCE_NOT_REQUIRED = re.compile(rf"(?:不必|无需|无须|不需|不须|免于|未|不再|不得|不应)"
                                     rf"[^，,]{{0,24}}?{_INSURANCE_ACTION}")
_LABOR_WORKERS = re.compile(r"用工|劳动者|人员|员工|职工|雇员|劳务|派遣|劳动法")
_LABOR_PAY = re.compile(r"(?:工资|薪酬|薪资|应发(?:工资|待遇|报酬)?|劳动报酬|工资待遇|薪资待遇)")
_LABOR_FLOOR = re.compile(r"(?:不得低于|不低于|不得少于|不少于|最低(?:限额|标准)?(?:为|[:：])?|至少|≥)"
                          r".{0,22}(?:[0-9一二两三四五六七八九十百千万]+(?:[.,]\d+)*\s*(?:万)?元|"
                          r"(?:当地|本地|法定|[市省区县]规定的)?(?:最低)?(?:工资|工资待遇|薪资|劳动报酬)标准)")


def _display(text: str) -> str:
    return _HAN_BREAK.sub("", " ".join(text.split()))


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", "".join(text.split()))


def completion_business_tables(blocks, block_ids, title):
    def heading(text):
        return _BUSINESS_SECTION_NUMBER.sub("", _normalized(text)).rstrip(":")

    active = bool(_BUSINESS_SECTION.fullmatch(heading(title or "")))
    for block_id in block_ids:
        block = blocks[block_id]
        if block["kind"] == "paragraph":
            label = heading(block.get("text", ""))
            if _BUSINESS_SECTION.fullmatch(label):
                active = True
            elif _BUSINESS_SECTION_END.fullmatch(label):
                active = False
        elif active and block["kind"] == "table" and block.get("origin", "native") == "native":
            yield block_id


def _completion_value_parts(row, labels, name_column, header):
    if header:
        group = []
        for i in range(name_column + 1, len(row)):
            if _COMPLETION_VALUE_COLUMN.fullmatch(header[i]):
                group.append(i)
            elif group and not header[i]:
                group.append(i)  # native fragments under the same heading
            elif group:
                yield group
                group = []
        if group:
            yield group
    elif len([label for label in labels[name_column + 1:] if label]) == 1 and (
        name_column == 0 or name_column == 1 and labels[0].isdecimal()
    ):
        yield [i for i in range(name_column + 1, len(row)) if labels[i]]


def _completion_selection(row, indexes):
    stream, offsets = [], []
    for column in indexes:
        compacted, raw_offsets = _compact_with_offsets(row[column])
        if stream and stream[-1][-1:].isdecimal() and compacted[:1].isdecimal():
            stream.append(" ")
            offsets.append((column, raw_offsets[0]))
        for offset, character in zip(raw_offsets, compacted):
            normalized = unicodedata.normalize("NFKC", character)
            stream.append(normalized)
            offsets.extend([(column, offset)] * len(normalized))
    text = "".join(stream)
    matches = list(_COMPLETION_DEADLINE.finditer(text))
    if len(matches) != 1:
        return None
    match, = matches
    clause = next(sentence[0] for sentence in _SENTENCE.finditer(text) if sentence.start() <= match.start() < sentence.end())
    if _COMPLETION_ALTERNATIVE.search(clause):
        return None
    spans = {}
    for column, index in offsets[match.start():match.end()]:
        first, _ = spans.get(column, (index, index))
        spans[column] = first, index + 1
    return match.groupdict(), [(column, row[column][start:end]) for column, (start, end) in spans.items()]


def _completion_rows(blocks, allowed, margins):
    for block_id, block in blocks.items():
        if block_id not in allowed or block_id in margins or block["kind"] != "table" or block.get("origin", "native") != "native":
            continue
        header, header_name_column = None, None
        for row_number, row in enumerate(block["rows"]):
            labels = [_normalized(cell).rstrip(":") for cell in row]
            names = [i for i, label in enumerate(labels) if _COMPLETION_NAME_COLUMN.fullmatch(label)
                     and any(_COMPLETION_VALUE_COLUMN.fullmatch(later) for later in labels[i + 1:])]
            if len(names) == 1:
                header, header_name_column = labels, names[0]
                continue
            labels_of_scope = [i for i, label in enumerate(labels) if _COMPLETION_LABEL.fullmatch(label)]
            if len(labels_of_scope) != 1:
                continue
            column = labels_of_scope[0]
            if header and (column != header_name_column or len(header) != len(row)):
                continue
            candidates = [match for part in _completion_value_parts(row, labels, column, header)
                          if (match := _completion_selection(row, part)) is not None]
            if len(candidates) != 1:
                continue
            (deadline, spans), = candidates
            selections = [_selection(block_id, value, row=row_number, column=col) for col, value in [(column, row[column]), *spans]]
            original_clause = "".join(value for _, value in spans)
            yield _candidate("business_completion_deadline", selections,
                {"basis": "hard_business", "criterion": f"{_display(row[column])}：{_display(original_clause)}",
                 "criterion_terms": [row[column], deadline["finish"]], "row_anchor": {"block_id": block_id, "row": row_number},
                 "completion_deadline": deadline,
                 "action": "按原件核对工期响应和进度安排的起算事件、持续期限及完工或验收条件。"})


def covers_completion_deadline(deadline, evidence):
    return all(any(match_grounded_span_normalized(_normalized(value), boundary) for value in evidence)
               for boundary in deadline.values())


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


def _response_columns(rows):
    columns = set()
    for row in rows[:4]:
        labels = [_normalized(cell) for cell in row]
        if any(header.fullmatch(label) for label in labels for header in (
                _TOPIC_HEADER, _SCORE_HEADER, _RULE_HEADER, _QUAL_FACTOR, _QUAL_STANDARD)):
            columns.update(column for column, label in enumerate(labels) if _RESPONSE_COLUMN.fullmatch(label))
    return columns


def _response_grid(rows):
    if any(_RESPONSE_GRID_TITLE.fullmatch(_normalized(cell)) for row in rows[:4] for cell in row):
        return True
    response_columns = _response_columns(rows)
    return bool(response_columns) and not any(
        _QUAL_RULE.search(_normalized(cell)) or _SCORE_RULE.search(_display(cell)) or _PRICE_RULE.search(_display(cell))
        for row in rows for column, cell in enumerate(row) if column not in response_columns)


def _score_layout(block):
    rows = block["rows"]
    known_headers = set(block.get("header_rows", []))
    response_columns = _response_columns(rows)
    nonempty_rows = [{column: cell for column, cell in enumerate(row) if cell.strip() and column not in response_columns}
                     for row in rows]
    headers = [_header(cells, native_header=index in known_headers) if cells else None
               for index, cells in enumerate(nonempty_rows)]
    vertical = response_columns | {merge["column"] for merge in block.get("merges", []) if merge.get("row_span", 1) > 1}
    return nonempty_rows, headers, vertical


def _nearby_price_context(block, blocks, ordered, allowed, margins, excluded):
    spans = []
    table_page = block.get("page")
    start = block["ordinal"]
    for neighbors in (reversed(ordered[max(0, start - 8):start]), ordered[start + 1:start + 9]):
        for key in neighbors:
            if key in margins:
                continue
            near = blocks[key]
            page = near.get("page")
            if (key in excluded or near["source_id"] != block["source_id"] or near["kind"] != "paragraph" or
                    table_page is not None and page is not None and abs(table_page - page) > 1):
                break
            quote = near.get("text", "")
            if key in allowed and _PRICE_FORMULA.search(_display(quote)):
                spans.append((near["ordinal"], _selection(key, quote)))
            elif _HEADING.search(quote) or _AUDIT_SECTION.match(_normalized(quote)):
                break
    nearest = sorted(spans, key=lambda entry: abs(entry[0] - start))[:3]
    return [span for _, span in sorted(nearest)]


def _qual_rows(block):
    rows = block["rows"]
    if _response_grid(rows):
        return
    response_columns = _response_columns(rows)
    nonempty = [{column: (cell, _normalized(cell)) for column, cell in enumerate(row)
                 if cell.strip() and column not in response_columns} for row in rows]
    explicit = any(_QUAL_TITLE.fullmatch(text) for row in nonempty[:4] for _, text in row.values())
    criteria_columns = {column for row in nonempty[:4] for column, (_, text) in row.items()
                        if _QUAL_STANDARD.fullmatch(text)}
    if not explicit and (not criteria_columns or not any(_QUAL_FACTOR.fullmatch(text)
                        for row in nonempty[:4] for _, text in row.values())):
        return
    block_id = block["block_id"]
    group = ""
    for row_number, cells in enumerate(nonempty):
        titles = [text for _, text in cells.values() if _QUAL_TITLE.fullmatch(text)]
        if titles:
            group = titles[0]
        values = {column: (raw, text) for column, (raw, text) in cells.items() if not (
            _QUAL_TITLE.fullmatch(text) or _QUAL_FACTOR.fullmatch(text) or _QUAL_STANDARD.fullmatch(text) or
            _TOPIC_HEADER.fullmatch(text) or re.fullmatch(r"\d+(?:\.\d+)*[.、]?|[-—/／…]+", text))}
        if not values:
            continue
        last = next(reversed(values))
        rule, normalized = values[last]
        if not _QUAL_RULE.search(normalized) or len(normalized) < 5 or criteria_columns and last not in criteria_columns:
            continue
        labels = [raw for column, (raw, _) in values.items() if column != last and len(raw) <= 60]
        clause = _display(rule).strip("。；; ")
        criterion = "：".join([*map(_display, labels[-1:]), clause])
        kind = "disqualification_gate" if _GATE.search(normalized) or "符合性" in group or "响应性" in group else "qualification_requirement"
        # The standard cell is independently citable. The original row supplies
        # the label for comparing an entire-table N2 citation with the N3 placement.
        metadata = {"basis": "qualification_row", "criterion": criterion, "criterion_terms": [*map(_display, labels[-1:]), clause],
                    "row_anchor": {"block_id": block_id, "row": row_number},
                    "action": "按该评审行逐项核对本次响应、原件及具体办理要求。"}
        yield _candidate(kind, [_selection(block_id, rule, row=row_number, column=last)], metadata)


def native_evaluation_scope(blocks, excluded=(), *, safe_skips=()):
    """Find reviewer-authored native grids using the same row rules as the audit."""
    selected = {}
    ordered = list(blocks)
    allowed = blocks.keys() - set(excluded)
    for block_id, block in blocks.items():
        if (block_id not in allowed or block["kind"] != "table" or block.get("origin", "native") != "native" or
                _response_grid(block["rows"])):
            continue
        _, headers, vertical = _score_layout(block)
        explicit_score = any(header and header[0] for header in headers)
        header = None
        context = _nearby_price_context(block, blocks, ordered, allowed, safe_skips, excluded)
        for row_number, (row, found) in enumerate(zip(block["rows"], headers, strict=True)):
            if found is not None:
                header = found
                continue
            risk = _score_row(block_id, row_number, row, header, vertical, context)
            if risk and (explicit_score or risk.metadata.get("point_value") and
                         any(_SCORE_RULE.search(_display(cell)) for cell in row)):
                selected[block_id] = "evaluation_scoring"
                selected.update((span["block_id"], "evaluation_scoring") for span in context)
                break
        if block_id not in selected and next(_qual_rows(block), None):
            selected[block_id] = "qualification"
    return selected


def _scoring_rows(blocks, scope, margins, excluded):
    header = None
    pending = None
    source_id = None
    ordered = list(blocks)
    for block_id, block in blocks.items():
        if block_id in margins:
            continue
        if source_id != block["source_id"] or block_id not in scope or block["kind"] not in {"paragraph", "table"}:
            if pending:
                yield pending
            header, pending = None, None
        source_id = block["source_id"]
        if block_id not in scope:
            continue
        if block["kind"] == "paragraph":
            if block.get("text", "").strip():
                if pending:
                    yield pending
                header, pending = None, None
            continue
        if block["kind"] != "table":
            continue
        if block.get("origin", "native") != "native" or _response_grid(block["rows"]):
            if pending:
                yield pending
            header, pending = None, None
            continue
        rows = block["rows"]
        width = max((len(row) for row in rows), default=0)
        inherited = header is not None and header[0] == width
        current = header[1] if inherited else None
        nonempty_rows, headers, vertical = _score_layout(block)
        has_score_layout = any(header_row and header_row[0] for header_row in headers)
        has_score_language = _SCORE_CUE.search(block.get("text", "")) and any(
            _SCORE_RULE.search(_display(cell)) for row in rows for cell in row
        )
        if not (has_score_layout or has_score_language or inherited):
            if pending:
                yield pending
            header, pending = None, None
            continue
        price_context = _nearby_price_context(block, blocks, ordered, scope, margins, excluded)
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
    if (_HARD_DEADLINE.search(normalized) or submission_details(quote)) and not re.search(r"^(?:澄清|修改|异议|质疑)(?:[／/](?:修改|澄清))?事项", normalized):
        yield "disqualification_gate"
    if _HARD_SEAL.search(normalized) and _SEAL_NATURE.search(normalized) and not _NO_SEAL_GATE.search(normalized):
        yield "signing_or_authorization"
    if _labor_floors(normalized) != (False, False):
        yield "personnel_or_social_security"


def submission_details(quote):
    text = _normalized(quote)
    return {kind for kind, pattern in _SUBMISSION_DETAILS.items() if pattern.search(text)} if _SUBMISSION.search(text) else set()


def covers_submission(quote, evidence):
    required = submission_details(quote)
    if not required:
        return True
    return required <= set().union(*(submission_details(value) for value in evidence or ()))


def _labor_floors(normalized):
    insurance = pay = False
    for sentence in _SENTENCE.finditer(normalized):
        clause = sentence[0]
        if not insurance and _LABOR_WORKERS.search(clause):
            insurance = any((match.start() == 0 or clause[match.start() - 1] not in "不无免") and
                            not _INSURANCE_NOT_REQUIRED.search(match[0]) for match in _LABOR_INSURANCE.finditer(clause))
        if not pay:
            pay = any(_LABOR_FLOOR.search(clause, match.end(), min(len(clause), match.end() + 50))
                      for match in _LABOR_PAY.finditer(clause))
    return insurance, pay


def _business_action(kind, quote):
    if kind == "personnel_or_social_security":
        normalized = _normalized(quote)
        insurance, pay = _labor_floors(normalized)
        enrollment = ("核对拟派用工人员的参保对象、险种与公积金要求，落实缴纳安排。"
                      if "五险一金" in normalized or "住房公积金" in normalized else
                      "核对拟派用工人员的参保对象、险种及保额，落实投保或缴纳安排。")
        compensation = "对照原文核算人均应发工资底线及纳入、排除的费用，复核人工成本和报价。"
        return (enrollment if insurance else "") + (compensation if pay else "")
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
        placements = landed.get(rid, [])
        kinds = {place["kind"] for place in placements}
        for unit in _business_units(blocks, ranges, allowed, margins):
            text = " ".join(part[4] for part in unit)
            unplaced = (submission_details(text) and not any(
                place["kind"] != "review_action" and covers_submission(text, place.get("evidence"))
                for place in placements
            ))
            for kind in _business_unit_kind(unit):
                proof = []
                for block_id, row, column, start, text in unit:
                    key = block_id, row, column, kind
                    left = start + len(text) - len(text.lstrip())
                    right = start + len(text.rstrip())
                    cited.setdefault(key, []).append((left, right))
                    proof.append((key, left, right))
                identity = tuple(proof)
                if (kinds == {"review_action"} or kind == "disqualification_gate" and unplaced) and identity not in emitted:
                    emitted.add(identity)
                    spans = [_selection(block_id, text, row=row, column=column) for block_id, row, column, _, text in unit]
                    yield _business_candidate(kind, spans)
    # Recall explicit constraints missing from N2 only from already selected
    # tender paragraphs. A score or an unselected contract clause cannot enter
    # through this path. Technical-spec clauses require authenticated N2 scopes.
    for block_id, role in scope.items():
        block = blocks[block_id]
        if block_id in margins or block["kind"] != "paragraph":
            continue
        for sentence in _SENTENCE.finditer(block.get("text", "")):
            text = sentence[0].strip()
            if not text:
                continue
            left = sentence.start() + len(sentence[0]) - len(sentence[0].lstrip())
            right = left + len(text)
            for kind in _business_kinds(text):
                if kind != "personnel_or_social_security" and role in {"evaluation_scoring", "qualification"}:
                    continue
                if any(start <= left and end >= right for start, end in cited.get((block_id, None, None, kind), [])):
                    continue
                yield _business_candidate(kind, [_selection(block_id, text)])


def scan_high_risk_sources(blocks, scope, indexed, landed, *, hard_business_scope=None, completion_table_scope=(),
                           safe_skips=(), source_excluded=()) -> list[StructuredRisk]:
    """Return source selections for grounding and placement comparison by N3."""
    margins = set(safe_skips or ())
    allowed = hard_business_scope if hard_business_scope is not None else scope
    qualification = (item for key in scope if key not in margins and blocks[key]["kind"] == "table"
                     and blocks[key].get("origin", "native") == "native" for item in _qual_rows(blocks[key]))
    return [*_gate_lists(blocks, scope, margins), *_scoring_rows(blocks, scope, margins, source_excluded), *qualification,
            *_completion_rows(blocks, completion_table_scope, margins), *_hard_business(blocks, scope, indexed, landed, allowed, margins)]
