"""Conservative, source-bound refinement of N3 technical writing units.

This module changes the plan, never an N2 requirement or its source. Closed
administrative sentences become linked pending controls; unsupported language
keeps its original unit. A reference is optional and never proves company facts.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from collections import defaultdict


WRITING_PLAN_VERSION = "writing-plan-v57"
NATIVE_TECHNICAL_SCORE_VERSION = "native-technical-score-v1"


def _compact(text):
    return re.sub(r"\s+", "", text)


def _unique(values):
    return list(dict.fromkeys(values))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _identity(prefix, value):
    return prefix + _sha(json.dumps(value, ensure_ascii=False, sort_keys=True))[:20]


def _source_checked(detail, blocks, units, sources):
    """Require the complete frozen quote in its declared, readable source span.

    N2 has already checked the full citation/catalog contract. This additional
    gate checks its local inputs rather than trusting a classification or hash
    in the refinement report. Selected native table rows remain complete TSV.
    """
    citations = detail.get("citations", [])
    if not citations:
        return False
    for citation in citations:
        ids = citation.get("block_ids") or [citation.get("block_id")]
        if not ids or ids[0] != citation.get("block_id") or len(set(ids)) != len(ids):
            return False
        span = [blocks.get(key) for key in ids]
        if any(block is None for block in span):
            return False
        source_id = citation.get("source_id")
        source = sources.get(source_id, {})
        if not source.get("sha256") or any(block.get("source_id") != source_id for block in span):
            return False
        if span[0].get("locator") != citation.get("locator"):
            return False
        if any(units.get(block.get("unit_id"), {}).get("role") != "tender" or
               units.get(block.get("unit_id"), {}).get("coverage", {}).get("status") != "read" or
               block.get("read_disposition") for block in span):
            return False
        if ids != [b["block_id"] for b in sorted(span, key=lambda b: b.get("ordinal", -1))]:
            return False
        quote = citation.get("quote")
        text = "\n".join(block.get("text", "") for block in span)
        if (quote != detail.get("text") or not quote or text.count(quote) != 1 or
                citation.get("quote_sha256") != _sha(quote)):
            return False
    return True


def _control(text):
    text = _compact(text)
    if re.fullmatch(r"(?:\d+(?:\.\d+)*[、.．]?)?技术服务方案[（(]格式自拟[，,]"
                    r"根据技术方案及详细评审中的技术部分要求编制[）)]", text):
        return "section_compilation"
    if re.fullmatch(r"(?:序号评审项目评审标准)?技术标准和要求符合(?:采购|招标)文件技术标准及要求的规定[，,]"
                    r"无重大偏离[（(]不满足施工或技术服务核心要求的[，,]视为重大偏离[）)]"
                    r"[、，,]无实质性不响应[。.]?", text):
        return "initial_technical_conformity"
    if re.fullmatch(r"[①②③④⑤⑥⑦⑧⑨⑩]?与技术要求对应的服务方案[，,](?:响应人|投标人|供应商)"
                    r"为完成本(?:项)?项目而计划采取的措施和方案[，,]包括工期计划安排[、，,]"
                    r"质量保证措施等必要内容[。.]?", text):
        return "service_assembly"
    return None


def _standards_key(text):
    text = _compact(text)
    match = re.fullmatch(r"(?:[一二三四五六七八九十百]+[、.．]|\d+[、.．])?"
                         r"(?:主要)?技术要求或技术方案[：:]?(满足《.+》.+等规范要求[，,]详见技术方案[。.]?)", text)
    if match and match[1].count("《") >= 2:
        return match[1]
    return None


_SCORE_TOPICS = {
    "management": r"组织机构|机构设置|组织管理|岗位职责|人员配置|管理团队|项目班子",
    "schedule": r"进度|工期|里程碑|进场计划",
    "quality": r"质量|检验与验收|质量验收",
    "equipment": r"机具|机械设备|设备投入|设备配置|仪器配置|设备计划",
    "safety": r"安全|应急|危险源|职业健康",
    "environment": r"文明施工|环保|环境保护|绿色施工|水土保持",
    "training": r"售后|培训|运维服务|保修服务",
    "technical_route": r"施工方案|施工方法|施工组织设计|技术方案|技术措施|实施方案|服务方案|安装方案|调试方案|工艺",
}
_TECHNICAL_CHAPTER = re.compile(r"施工组织设计|技术方案|技术服务方案|实施方案|施工方案")
_SCORE_WORDS = re.compile(r"评分|得[\d一二三四五六七八九十零]*分|扣[\d一二三四五六七八九十零]*分|给[\d一二三四五六七八九十零]*分|[满总]分|分值|\d+(?:\.\d+)?\s*分")
_SCORE_NUMBER = re.compile(r"\d+(?:\.\d+)?(?:\s*分)?")
_ROW_NUMBER = re.compile(r"[（(]?(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[、.)）]?")
_SCORE_HEADER = re.compile(r"(?:评分|评审)(?:标准|因素|内容|项目)|分值(?:[（(]分[）)])?")
_TECHNICAL_SCORE_CONTAINER = re.compile(r"技术(?:部分|标|方案)?(?:评分|评审)(?:标准|办法|细则)")
_TOTAL = re.compile(r"(?:合计|总计|小计)\s*[：:]?")
_WRITING_ITEM = re.compile(r"^(?:[（(](?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[）)]|"
                           r"(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[）)、.．](?!\d))")
_CLAUSE_LEAD = re.compile(r"^(?:按照|依据|根据|参照|对照|针对|对于|对(?=[《〈\d]|本|该|所|各)|"
                          r"若|如果|如遇|遇到|须|必须|不得|应当|应按|应在|应由|应提供|应包括|逐项|"
                          r"本[条节章表](?=用于|列出|说明|适用|包括|记载)|"
                          r"(?:本[条节章表]|投标人|招标人|采购人|供应商)(?=应|须|按|需|负责|可|不得))")
_CLAUSE_PREDICATE = re.compile(r"应当|必须|不得|须按|应采用|应提供|应满足|应符合")
_EXPLANATION = re.compile(r"^(?:其中[，,]|具体(?:见|包括)|详见|请)")
_NUMBER_CONTINUATION = re.compile(r"^(?:至|到|[-—–~～])\s*\d")
_NOMINAL_TITLE = re.compile(r"的(?:[^的，。；！？]{0,12})(?:方案|计划|标准|规则|规范|要求|说明|报告|清单|表)$")
_TITLE_PUNCTUATION = re.compile(r"[，,。；;！？!?]")
_TITLE_PAIRS = dict(zip("《〈（(【[“‘", "》〉）)】]”’"))
_ACTION = r"检查|复核|复检|核对|验证|测试|监测|验收|评估|校验|检验"
_ACTION_TITLE = re.compile(rf"(?:(?:开展|实施|{_ACTION}).{{2,}}|对(?!照).{{2,}}进行(?:{_ACTION}))")
_ACTION_AS_SUBJECT = re.compile(rf"^(?:开展|实施|{_ACTION})(?:结果|报告|记录|数据|方案)"
                                r"(?:纳入|计入|列入|由|用于|作为|另附|应|须|需|留存|保存|包括)")
_CONDITIONAL_ACTION = re.compile(r"^(?:若|如果|如(?!下|此)|倘若|遇到|发生|出现|当(?!前)|只有|除|仅|可|未|待|"
                                 r"必要时|视情况)|[前后时]$|"
                                 r"(?:情况下|条件下|时方可|否则|或|任选|择一|不得|无须|无需|"
                                 r"(?:经|获|取得|征得|报经)[^，。；]{0,20}(?:批准|同意|授权))")


def _title_separators(text, separators):
    """Find separators outside bracketed names and references."""
    closing = []
    for index, char in enumerate(text):
        if char in _TITLE_PAIRS:
            closing.append(_TITLE_PAIRS[char])
        elif closing and char == closing[-1]:
            closing.pop()
        elif not closing and char in separators:
            yield index


def _join_title_lines(lines):
    # Preserve the space between Latin words, and rejoin Chinese text at a wrap.
    result = lines[0]
    for line in lines[1:]:
        separator = " " if re.search(r"[A-Za-z]$", result) and re.match(r"[A-Za-z]", line) else ""
        result += separator + line
    return result


def _title_before_body(text):
    end = next(_title_separators(text, "：:\t"), len(text))
    lines = [line.strip() for line in text[:end].strip().splitlines()]
    if len(lines) <= 1:
        return text[:end]
    if text[end:end + 1] in ("：", ":") and lines[-1] in ("注", "说明"):
        lines.pop()

    first = lines[0]
    heading = [first]
    for line in lines[1:]:
        if not line or _WRITING_ITEM.match(line) or _EXPLANATION.match(line) or _CLAUSE_LEAD.match(line):
            break
        heading.append(line)

    joined = _join_title_lines(heading)
    subject = _WRITING_ITEM.sub("", joined, count=1).lstrip()
    if _CLAUSE_LEAD.match(subject) and not _NOMINAL_TITLE.search(subject):
        return ""
    if len(heading) == 1:
        return first
    if (re.search(r"\d$", first) and _NUMBER_CONTINUATION.match(heading[1])) or (
            _CLAUSE_PREDICATE.search(first) and not _NOMINAL_TITLE.search(subject)):
        return ""
    if _TITLE_PUNCTUATION.search(joined):
        return ""
    return joined


def _wrapped_action_title(source):
    """Use one complete source action only when no conditional reading is evident."""
    text = _WRITING_ITEM.sub("", source, count=1).strip()
    flat = _join_title_lines([line.strip() for line in text.splitlines()])
    boundaries = [-1, *_title_separators(flat, "，,。；;！？!?：:\t"), len(flat)]
    actions = [flat[start + 1:end].strip() for start, end in zip(boundaries, boundaries[1:])]
    if any(_CONDITIONAL_ACTION.search(action) for action in actions):
        return ""
    candidates = [action for action in actions if _ACTION_TITLE.fullmatch(action) and not _ACTION_AS_SUBJECT.search(action)]
    return candidates[0] if len(candidates) == 1 else ""


def _clean_writing_title(raw_title, fallback):
    """Keep a short source heading while leaving the entire quote in the task."""
    source = re.sub(r"^附表[一二三四五六七八九十百\d]+\s*[：:]\s*", "", raw_title.strip())
    title = _title_before_body(source)
    number = _WRITING_ITEM.match(source)
    prefix = number[0] if number and len(number[0]) < 16 else ""
    if not title and "\n" in source:
        action = _wrapped_action_title(source)
        if action:
            title = prefix + action
    title = re.sub(r"\s+", " ", title).strip().rstrip("。；！？")
    if (not 2 <= len(title) <= 32 or _TOTAL.fullmatch(title) or _ROW_NUMBER.fullmatch(title)
            or re.search(r"[。；！？]", title)):
        fallback = re.sub(r"\s+", " ", fallback).strip()
        if not fallback or len(prefix + fallback) > 32 or _TOTAL.fullmatch(fallback):
            fallback = "技术响应"
        return prefix + fallback
    return title


def _score_topic(label):
    return next((topic for topic, pattern in _SCORE_TOPICS.items() if re.search(pattern, label)), None)


def _score_label(row, *, table=False):
    cells = [_compact(cell) for cell in row.split("\t") if cell.strip()]
    if len(cells) >= 2:
        numbered = bool(_ROW_NUMBER.fullmatch(cells[0]))
        labels = cells[1:] if numbered else cells
        label = labels[0]
        # A native table may lead with a merged category such as 技术部分.
        if len(labels) > 2 and re.fullmatch(r"技术(?:部分|评审|评分|标)(?:[（(]?.*?分[）)]?)?", label):
            label = labels[1]
        if (2 <= len(label) <= 48 and not _SCORE_NUMBER.fullmatch(label) and not _TOTAL.fullmatch(label) and
                (any(_SCORE_NUMBER.fullmatch(cell) for cell in labels[1:]) or _SCORE_WORDS.search(row)) and
                (numbered or table or _score_topic(label))):
            return label
    elif _SCORE_WORDS.search(row):
        pieces = re.split(r"[：:]", re.sub(r"^\s*(?:[（(]?\d+[、.)）]|[一二三四五六七八九十]+、)\s*", "", row), maxsplit=1)
        if len(pieces) == 2 and 2 <= len(pieces[0]) <= 48 and _score_topic(pieces[0]):
            return pieces[0]
    return None


def technical_score_rows(text):
    """Return labeled score spans as exact substrings, including wrapped cells."""
    if "\t" not in text and "\n" in text:
        return []
    lines = text.split("\n")
    numbered = [i for i, line in enumerate(lines) if "\t" in line and
                _ROW_NUMBER.fullmatch(line.split("\t", 1)[0].strip())]
    starts = []
    if numbered:
        boundaries = [*numbered, len(lines)]
        for start, end in zip(boundaries, boundaries[1:]):
            # Totals and repeated headers may be part of the source span, but
            # their cells must not be used to identify the preceding row.
            row = []
            for line in lines[start:end]:
                first = next((_compact(cell) for cell in line.split("\t") if cell.strip()), "")
                if row and (_TOTAL.fullmatch(first) or first == "序号" or line.strip() == "序"):
                    break
                row.append(line)
            label = _score_label("\n".join(row))
            if label:
                starts.append((start, label))
    else:
        # Native grids can omit the numbering column. Recognize those only
        # from a header band or the technical topic of a complete row.
        header = False
        for index, line in enumerate(lines):
            if not line.strip() or line.startswith("\t") or _TOTAL.fullmatch(_compact(line.split("\t", 1)[0])):
                continue
            cells = [_compact(cell) for cell in line.split("\t")]
            if any(_SCORE_HEADER.fullmatch(cell) for cell in cells):
                header = header or "\t" in line
                continue
            label = _score_label(line, table=header or bool(starts))
            if label:
                starts.append((index, label))
    spans = []
    for index, (start, label) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
        spans.append((label, "\n".join(lines[start if index else 0:end])))
    return spans


def _topic(detail, *, generic=False):
    text = _compact(detail["text"])
    rows = technical_score_rows(detail["text"])
    if len(rows) == 1:
        return _score_topic(rows[0][0])
    if _standards_key(detail["text"]):
        return "standards"
    if generic:
        return None
    if ("阴极保护系统" in text and "恒电位仪" in text and "牺牲阳极" in text and
            "填写" in text and "巡检内容检查表" in text):
        return "cp_inspection"
    if "杂散电流" in text and "排流器" in text and "调查评价报告" in text:
        return "stray_current"
    if "阴保站标准化建设" in text and "上墙文件" in text and "标识" in text and "填写" in text:
        return "standardization"
    if all(word in text for word in ("整改", "复核", "问题反复", "长效管控机制")):
        return "rectification_review"
    if re.fullmatch(r"(?:\d+[）)]|[（(]\d+[）)])?提供防腐专业巡检培训[。.]?", text):
        return "training"
    return None


_TITLES = {
    "technical_route": "技术依据 实施路线与成果交付",
    "cp_inspection": "阴极保护系统设备巡检",
    "stray_current": "杂散电流防护效果与排流器测试",
    "standardization": "阴保站标准化建设检查",
    "rectification_review": "历史巡检问题整改复核",
    "training": "售后服务与培训",
    "management": "项目管理机构与岗位职责",
    "schedule": "工程进度计划与控制措施",
    "quality": "质量管理 风险控制与保证措施",
    "equipment": "拟投入设备机具及保障",
    "safety": "安全生产与应急处置",
    "environment": "文明施工与环境保护",
    "standards": "技术标准与适用依据",
}

_CRITERIA = {
    "technical_route": ["说明技术标准与工作对象的对应关系、各工序前置条件及交接控制，引用可核对的原文参数。",
                        "给出具体操作、过程记录、异常复核与成果审核，让每个评分点有落位。"],
    "cp_inspection": ["恒电位仪、阳极地床、长效参比、绝缘接头、牺牲阳极逐项有检查或测试动作、记录字段和异常复核。",
                      "说明完好性及运行状态评价、巡检内容检查表填写和结果交付；停送电、拆接线和调参须先取得运行与作业许可。"],
    "stray_current": ["核对任务大表、治理管段和作业区现状，说明防护效果与排流器有效性测试、数据可比性和异常复核。",
                      "形成有原始记录依据的调查评价报告；参考测试时长、采样值与阈值未经适用性核对不得变成强制承诺或合格判据。"],
    "standardization": ["对照手册逐项核对上墙文件与设备设施标识，说明现场比对、差异记录、照片依据和汇总复核。",
                        "填写阴保站标准化建设检查表并交付检查结果；不以参考中的其他统计表替代指定表，不扩大制作安装或维修范围。"],
    "rectification_review": ["关联历史问题与整改凭据，分别核对完成情况、措施有效性、问题反复和长效管控机制，形成可追溯复核记录。",
                            "缺历史台账或整改依据明确待补，未闭合问题按授权上报并纳入要求规定的考核用途，不承诺代为整改至到位。"],
    "training": ["说明培训需求与对象确认、具体课程、演示或案例、考核或反馈、培训记录和资料交付。",
                 "课程关联实际作业对象与异常处理；未知时间地点、规模和人员明确待补，不虚构签到或合格成绩。"],
    "management": ["按拟配置岗位说明组织、职责分工、协调接口、工序交接与成果审核责任，不能仅列组织口号。",
                   "实际人员、数量、证号及资质仅来自明确事实，缺配置或任命保留待补；组织描述不替代人员评分所需证明。"],
    "schedule": ["依据冻结期限安排准备、现场实施、复核和验收交接的先后依赖及里程碑，缺签署日或工作量不得猜填日期。",
                 "说明准入协调、天气、仪器故障、数据复测等进度风险的记录、预警、责任与调整方法，不移用参考旧日程。"],
    "quality": ["明确质量职责与程序，将仪器状态、方法适用、原始记录、异常复测、数据报告一致和交付审核落实到本项目对象。",
                "给出漏项、数据失真、记录不全、方法误用和异常误判等风险的控制与复核记录；保留质量承诺和违约责任评分要素。",
                "质量及违约承诺以本次招标文件和合同约定为边界，未约定值待核；不引入终身、无条件、额外时限或绝对质量指标。"],
    "standards": ["逐字保留冻结标准名称与编号并说明适用工作对象，不从参考猜补年版、条款号、阈值或合格结论。"],
    "equipment": ["列出工序与拟投入机具的关联、使用前检查、校验、调配和故障替代方案。"],
    "safety": ["逐工序列危险源、预防控制、停工条件、应急职责、报告链路和复工确认。"],
    "environment": ["按现场作业条件给出污染防治、巡查记录、异常响应和场地恢复措施。"],
}

_OBJECTS = {
    "technical_route": ("巡检报告", "成果文件", "技术方案"),
    "cp_inspection": ("恒电位仪", "阳极地床", "参比电极", "绝缘接头", "牺牲阳极"),
    "stray_current": ("杂散电流", "排流器", "排流设施", "固态去耦合器"),
    "standardization": ("上墙文件", "设备标识", "阴保站标准化", "阴极保护间"),
    "rectification_review": ("整改情况", "整改复核", "复核记录"),
    "training": ("培训",),
    "management": ("岗位职责", "项目经理", "技术负责人"),
    "quality": ("原始记录", "质量风险", "检测数据", "成果文件", "报告"),
}


def _concrete_method(topic, text):
    """Exclude headings, lists of subjects and a duty named out of context."""
    if topic == "technical_route":
        return (bool(re.search(r"收集|汇总|整理", text)) and "报告" in text and
                bool(re.search(r"编制|形成", text)) and bool(re.search(r"审核|复核", text)) and
                bool(re.search(r"上报|提交|呈送|交付", text)))
    if topic == "cp_inspection":
        return bool(re.search(r"逐项检测|(?:采用|使用|用).{0,35}(?:测试|测量)|对.{0,25}(?:校核|测量|校准)", text))
    if topic == "stray_current":
        return (bool(re.search(r"使用|采用|通过|进行", text)) and
                bool(re.search(r"测量|检测|测试", text)) and bool(re.search(r"记录|导出|汇总|复核|评价", text)))
    if topic == "standardization":
        return bool(re.search(r"检查|核对|核查", text)) and bool(re.search(r"记录|拍照|建档|汇总", text))
    if topic == "rectification_review":
        return "整改" in text and bool(re.search(r"复核|复查|验证", text)) and bool(re.search(r"记录|台账|报告", text))
    if topic == "training":
        return "培训" in text and bool(re.search(r"考试|实操|考核", text)) and bool(re.search(r"评价|记录|反馈|结果", text))
    if topic == "management":
        return (bool(re.search(r"组织|职责|岗位|分工", text)) and bool(re.search(r"负责|承担|协调", text)) and
                bool(re.search(r"记录|台账|接口|报告", text)))
    if topic == "quality":
        return bool(re.search(r"审核|核对|复核|抽检", text)) and bool(re.search(r"依据|一致|异常|质量", text))
    return False


def _method_reference(topic, details, blocks, units, sources):
    """Select one complete self-contained block, with no numeric parameter reuse.

    This deliberately falls back to bounded drafting for diagrams, abbreviated
    steps, old commitments, generic keyword hits and merely repeated requests.
    """
    originals = {_compact(detail["text"]).rstrip("。；;.") for detail in details}
    candidates = []
    for block in blocks.values():
        unit = units.get(block.get("unit_id"), {})
        source = sources.get(block.get("source_id"), {})
        text = block.get("text", "")
        if (unit.get("role") != "reference_bid" or unit.get("coverage", {}).get("status") != "read" or
                not source.get("sha256") or block.get("kind") != "paragraph" or block.get("read_disposition") or
                not 20 <= len(text) <= 3500 or _compact(text).rstrip("。；;.") in originals):
            continue
        hits = [word for word in _OBJECTS.get(topic, ()) if word in text]
        if (not hits or not _concrete_method(topic, text) or
                not re.search(r"记录|比对|复核|审核|报告|评价|反馈|考核|考试|检验|建档", text) or
                re.search(r"我公司|本公司|有限公司|责任公司|业绩|报价|身份证|开户|已配备|现有|拥有|成立于|"
                          r"终身|无条件|免费|直至|\d|如下|下图|上图|以上|见表|见图|[：:]\s*$", text)):
            continue
        # A full source paragraph which restates one required sentence is still
        # not a method, even when prefixed with an item number in either file.
        bare = re.sub(r"^(?:\d+[）)]|[（(]\d+[）)])", "", _compact(text)).rstrip("。；;.")
        if any(bare in original or original in bare for original in originals):
            continue
        candidates.append((len(hits), -block.get("ordinal", 0), block, hits))
    if not candidates:
        return None
    _, _, block, hits = max(candidates, key=lambda value: value[:2])
    text = block["text"]
    return {"reference_id": _identity("REF-", [block["source_id"], block["locator"], text]),
            "source_id": block["source_id"], "locator": block["locator"], "text": text, "text_sha256": _sha(text),
            "applicability": "仅作为本任务对象的拟实施方法参考：" + "、".join(hits) + "；不证明公司既有事实，条件与判据仍待来源核对。",
            "retained_points": hits,
            "excluded_points": ["历史公司、项目、人员、设备和完成事实", "参考旧日期、阈值、报价与未经本次要求授权的服务承诺"]}


def _merge(tasks, section_id):
    result = copy.deepcopy(tasks[0])
    for field in ("must_cover", "requirement_refs", "reference_refs", "forbidden_fields", "completion_criteria", "table_refs", "source_context_refs"):
        result[field] = _unique(value for task in tasks for value in task.get(field, []))
    result["unit_id"] = _identity("WRITE-", [WRITING_PLAN_VERSION, section_id, "technical_route", sorted(result["requirement_refs"])])
    return result


def _short_topic(text):
    return (_score_topic(text) or ("inspection" if re.search(r"检查|检测|测试|测量|巡检", text) else None))


def consolidate_technical_sections(sections, details, blocks, planned_formats, document_map, issues):
    """Group short drafting units within one source chapter without removing obligations."""
    protected = {_identity("SEC-", form["format_id"]) for form in planned_formats}
    scope_for_block = {}
    zones = (document_map or {}).get("document_zones", [])
    for zone in zones:
        first, last = blocks[zone["start_block_id"]], blocks[zone["end_block_id"]]
        for identity, block in blocks.items():
            if block["source_id"] == first["source_id"] and first["ordinal"] <= block["ordinal"] <= last["ordinal"]:
                scope_for_block[identity] = zone["zone_id"]
    by_scope = {}
    for section in sections:
        tasks = section["writing_tasks"]
        if (section["section_id"] in protected or len(tasks) != 1 or section["level"] != 1 or
                any(section[field] for field in ("fixed_content", "table_refs", "attachment_refs", "fact_refs", "nonwriting_requirement_refs"))):
            continue
        task = tasks[0]
        if task["format_status"] != "not_prescribed" or task["table_refs"] or task.get("source_context_refs"):
            continue
        refs = task["requirement_refs"]
        if (section["requirement_refs"] != refs or len(refs) != 1 or len(task["must_cover"]) != 1
                or details[refs[0]]["category"] != "technical"):
            continue
        text = task["must_cover"][0]
        topic = _short_topic(text)
        if not topic or len(text) > 300 or technical_score_rows(text):
            continue
        sources = {(blocks[c["block_id"]]["source_id"], scope_for_block.get(c["block_id"]))
                   for rid in refs for c in details[rid].get("citations", ())}
        if len(sources) != 1:
            continue
        source, zone = next(iter(sources))
        by_scope.setdefault((source, zone, topic, task["operation"], tuple(task["reference_refs"])), []).append(section)
    replacements, removed, report = {}, {}, []
    issues_by_section = {}
    for issue in issues:
        issues_by_section.setdefault(issue["section_id"], []).append(issue)

    def combine(group, zone_title):
        if len(group) < 2:
            return
        refs = _unique(rid for item in group for rid in item["requirement_refs"])
        original_ids = [item["section_id"] for item in group]
        identity = _identity("SEC-", ["technical-source-group-v1", original_ids])
        result = {**group[0], "section_id": identity, "title": zone_title, "requirement_refs": refs,
                  "source_refs": _unique(ref for item in group for ref in item["source_refs"])}
        task = _merge([item["writing_tasks"][0] for item in group], identity)
        task["title"] = zone_title
        result["writing_tasks"] = [task]
        replacements[original_ids[0]] = result
        removed.update({original: identity for original in original_ids})
        for original in original_ids:
            for issue in issues_by_section.get(original, []):
                issue["section_id"] = identity
        report.append({"section_id": identity, "source_section_ids": original_ids,
                       "source_unit_ids": [item["writing_tasks"][0]["unit_id"] for item in group],
                       "writing_unit_id": task["unit_id"], "requirement_refs": refs,
                       "must_cover_sha256": [_sha(text) for text in task["must_cover"]]})

    for (_, _, topic, _, _), candidates in by_scope.items():
        title = _TITLES.get(topic, "现场检查与记录控制")
        group, requirements, chars = [], 0, 0
        for section in candidates:
            task = section["writing_tasks"][0]
            count = len(task["must_cover"])
            size = sum(len(text) for text in task["must_cover"])
            if group and (requirements + count > 3 or chars + size > 750):
                combine(group, title)
                group, requirements, chars = [], 0, 0
            group.append(section)
            requirements += count
            chars += size
        combine(group, title)
    sections[:] = [replacements.get(item["section_id"], item) for item in sections
                   if item["section_id"] not in removed or item["section_id"] in replacements]
    return report


def structure_technical_scoring(sections, details, blocks, units, sources, planned_formats, issues):
    """Split source scoring rows and place drafting in the unique open chapter."""
    formats = {_identity("SEC-", form["format_id"]): form for form in planned_formats}
    targets = []
    for section in sections:
        chapter = formats.get(section["section_id"])
        if not chapter or section["level"] >= 3 or section.get("document_role", "response") != "response":
            continue
        title = re.sub(r"^\s*(?:第[一二三四五六七八九十\d]+[章节篇]|[一二三四五六七八九十\d]+(?:[、.．]|\s+))", "", chapter["title"])
        title = re.sub(r"[（(](?:格式)?自拟(?:格式)?[）)]$", "", _compact(title))
        open_role = chapter.get("document_map_role") == "self_drafted_technical"
        prose_only = not section["table_refs"] and not section["attachment_refs"] and all(
            item["kind"] == "paragraph" and re.search(r"自拟|自行编[制写]", item["text"])
            and not re.search(r"不得|不可|不能|不允许|禁止|无需|无须", item["text"]) for item in section["fixed_content"])
        if open_role or (_TECHNICAL_CHAPTER.fullmatch(title) and prose_only):
            targets.append((section, chapter["citation"]["source_id"]))

    moves, splits, canonical = [], [], {}
    removed = set()
    original_tasks = [(section, section["writing_tasks"][:]) for section in sections]
    for section, tasks in original_tasks:
        if not tasks:
            continue
        refs = section["requirement_refs"]
        source_ids = {citation["source_id"] for rid in refs for citation in details[rid].get("citations", ())}
        eligible = [target for target, source_id in targets if source_ids == {source_id}]
        movable = (section["section_id"] not in formats and len(eligible) == 1 and
                   all(not section[field] for field in ("fixed_content", "fact_refs", "table_refs", "attachment_refs", "nonwriting_requirement_refs"))
                   and all(details[rid].get("citations") and details[rid]["category"] == "technical"
                           and details[rid]["response_mode"] == "writing" for rid in refs))
        target = eligible[0] if movable else section
        outputs = []
        duplicate_owners = {}
        for task in tasks:
            detail = details[task["requirement_refs"][0]]
            if (len(task["requirement_refs"]) != 1 or task["must_cover"] != [detail["text"]] or
                    task["table_refs"] or not _source_checked(detail, blocks, units, sources)):
                outputs.append(task)
                continue
            rows = technical_score_rows(detail["text"])
            if (not rows and detail.get("category") == "technical" and _SCORE_WORDS.search(detail["text"]) and
                    _TECHNICAL_SCORE_CONTAINER.search(detail["text"])):
                rows = [("技术评分响应", detail["text"])]
            if not rows:
                outputs.append(task)
                continue
            for index, (label, span) in enumerate(rows):
                span = span if len(rows) > 1 else detail["text"]
                span_hash = _sha(span)
                keys = [(source_id, span_hash) for source_id in
                        dict.fromkeys(c["source_id"] for c in detail["citations"])]
                duplicate = next((canonical[key] for key in keys if key in canonical), None)
                if duplicate:
                    existing, owner, record = duplicate
                    for field in ("requirement_refs", "must_cover", "source_context_refs", "reference_refs",
                                  "forbidden_fields", "completion_criteria"):
                        if field in existing or field in task:
                            existing[field] = _unique([*existing.get(field, []),
                                *(task.get(field, []) if field != "must_cover" else [span])])
                    owner["requirement_refs"] = _unique([*owner["requirement_refs"], *task["requirement_refs"]])
                    owner["source_refs"] = _unique([*owner["source_refs"], *section["source_refs"]])
                    record["requirement_refs"] = existing["requirement_refs"]
                    for citation in detail["citations"]:
                        if citation not in record["source_citations"]:
                            record["source_citations"].append(copy.deepcopy(citation))
                    for ref in task["requirement_refs"]:
                        duplicate_owners.setdefault(ref, owner)
                    for key in keys:
                        canonical.setdefault(key, duplicate)
                    continue
                topic = _score_topic(label)
                unit_id = task["unit_id"] if len(rows) == 1 else _identity("WRITE-", [task["unit_id"], index, span_hash])
                title = _clean_writing_title(label, _TITLES.get(topic, f"技术评分响应 {index + 1}"))
                result = {**task, "unit_id": unit_id, "title": title,
                                "must_cover": [span], "completion_criteria": _unique([
                                    *task["completion_criteria"], *_CRITERIA.get(topic, []),
                                    "逐项落实本评分行的实施措施、分值条件及扣分点，并给出可供复核的记录。"])}
                record = {"unit_id": unit_id, "parent_unit_id": task["unit_id"], "section_id": target["section_id"],
                          "requirement_refs": result["requirement_refs"], "score_span_sha256": span_hash,
                          "source_citations": copy.deepcopy(detail["citations"])}
                outputs.append(result)
                splits.append(record)
                for key in keys:
                    canonical[key] = (result, target, record)
        empty_duplicate = (not outputs and duplicate_owners and section["section_id"] not in formats and
            len(section["writing_tasks"]) == len(tasks) and all(ref in duplicate_owners for ref in refs) and
            not any(section[field] for field in ("fixed_content", "fact_refs", "table_refs", "attachment_refs",
                                                 "nonwriting_requirement_refs")))
        if movable:
            target["kind"] = "technical"
            target["render_body"] = True
            target["nonwriting_requirement_refs"] = _unique([*target["nonwriting_requirement_refs"],
                *(rid for rid in target["requirement_refs"] if not any(rid in task["requirement_refs"] for task in target["writing_tasks"]))])
            target["requirement_refs"] = _unique([*target["requirement_refs"], *refs])
            target["source_refs"] = _unique([*target["source_refs"], *section["source_refs"]])
            target["writing_tasks"].extend(outputs)
            moves.append({"from_section_id": section["section_id"], "section_id": target["section_id"],
                          "requirement_refs": refs, "writing_unit_ids": [task["unit_id"] for task in outputs]})
        else:
            # Retain any tasks already moved here from preceding sections.
            section["writing_tasks"] = [*outputs, *section["writing_tasks"][len(tasks):]]
            own_refs = {ref for task in section["writing_tasks"] for ref in task["requirement_refs"]}
            section["nonwriting_requirement_refs"] = _unique([*section["nonwriting_requirement_refs"],
                *(ref for ref in duplicate_owners if ref not in own_refs)])
            if outputs and section["section_id"] not in formats and re.search(r"技术.*(?:评分|评审)标准", section["title"]):
                section["title"] = "技术评分响应"
        if movable or empty_duplicate:
            if not movable:
                target = next(iter(duplicate_owners.values()))
                target["requirement_refs"] = _unique([*target["requirement_refs"], *refs])
                target["source_refs"] = _unique([*target["source_refs"], *section["source_refs"]])
                written = {rid for task in target["writing_tasks"] for rid in task["requirement_refs"]}
                target["nonwriting_requirement_refs"] = _unique([*target["nonwriting_requirement_refs"],
                    *(rid for rid in refs if duplicate_owners[rid] is not target and rid not in written)])
                moves.append({"from_section_id": section["section_id"], "section_id": target["section_id"],
                              "requirement_refs": refs, "writing_unit_ids": []})
            for issue in issues:
                if issue["section_id"] == section["section_id"]:
                    owner = next((duplicate_owners[ref] for ref in issue.get("requirement_refs", refs)
                                  if ref in duplicate_owners), target)
                    issue["section_id"] = owner["section_id"]
            removed.add(section["section_id"])
    sections[:] = [section for section in sections if section["section_id"] not in removed]
    return {"moves": moves, "score_rows": splits}


_TECHNICAL_SCORE_TITLE = re.compile(r"(?:方案|措施|计划|方法|流程|设计|工艺|组织架构|组织机构|岗位职责)$")
_NONTECHNICAL_SCORE_BAND = re.compile(r"^(?:商务|价格|报价|资信|资格|业绩)(?:部分|评分|评审|分|\(|$)")
_FACT_SCORING = re.compile(
    r"资质|业绩|职称|证书|社保|社会保险|身份证|证照|证明材料|证明文件|原件备查|扫描件|盖章|签字|"
    r"报价|基准价|姓名|承诺函|承诺书|声明函|法定代表人|(?:须|需|应|必须)(?:已)?(?:具备|拥有|持有)|"
    r"(?:提供|附上|提交).{0,12}(?:复印件|清单凭证|验收单)"
)
_SCORE_SUFFIX = re.compile(r"\(\d+(?:\.\d+)?分\)+$")
_HEADING_PREFIX = re.compile(r"^\s*(?:第[一二三四五六七八九十百\d]+[章节部分篇]|"
                             r"[一二三四五六七八九十百]+[、.]|\d+(?:\.\d+)*(?:[、.]?\s+|[、.](?!\d)))\s*")


def _score_text(value):
    return _compact(unicodedata.normalize("NFKC", value))


def _score_heading(value):
    value = unicodedata.normalize("NFKC", value).strip()
    return _score_text(_HEADING_PREFIX.sub("", value)).rstrip("。；;:：")


def _technical_score_rule(item, block):
    """Accept an intact native factor/score/rule row without borrowing cells."""
    metadata = item["structured_source"]
    anchor = metadata["row_anchor"]
    locations = item["locations"]
    if (any(loc["block_id"] != anchor["block_id"] or loc["row"] != anchor["row"] or loc["column"] is None
            for loc in locations) or block.get("origin") != "native" or block.get("read_disposition")
            or block.get("text_basis") != "table_rows_tsv_v1"):
        return None
    row = block["rows"][anchor["row"]]
    selected = {loc["column"]: loc["quote"] for loc in locations}
    if not selected or any(row[col] != quote for col, quote in selected.items()):
        return None
    left, right = min(selected), max(selected)
    if set(selected) != {col for col in range(left, len(row)) if row[col].strip()}:
        return None
    bands = row[:left] + [block["rows"][merge["row"]][merge["column"]] for merge in block.get("merges", [])
                          if merge["column"] < left and merge["row"] <= anchor["row"]
                          < merge["row"] + merge.get("row_span", 1)]
    if any(_NONTECHNICAL_SCORE_BAND.match(_score_text(value)) for value in bands):
        return None
    if any(merge["row"] <= anchor["row"] < merge["row"] + merge.get("row_span", 1)
           and any(merge["column"] <= col < merge["column"] + merge.get("col_span", 1) for col in selected)
           and merge.get("row_span", 1) > 1 for merge in block.get("merges", [])):
        return None
    topic = _score_text(metadata["criterion_terms"][0])
    point = _score_text(metadata.get("point_value", "")).removesuffix("分")
    if not re.fullmatch(r"\d+(?:\.\d+)?", point):
        return None
    if (sum(_score_text(quote) == topic for quote in selected.values()) != 1 or
            sum(_score_text(quote).removesuffix("分") == point for quote in selected.values()) != 1):
        return None
    rule_quotes = [quote for quote in selected.values() if _score_text(quote) != topic
                   and _score_text(quote).removesuffix("分") != point]
    if not rule_quotes or any(not re.search(r"[。！？；;）)】]$", quote.rstrip()) or
                              _score_text(quote).count("(") != _score_text(quote).count(")") for quote in rule_quotes):
        return None
    quote = "\t".join(row[left:right + 1])
    start = sum(len("\t".join(prior)) + 1 for prior in block["rows"][:anchor["row"]])
    start += sum(len(cell) + 1 for cell in row[:left])
    if block["text"].count(quote) != 1 or block["text"][start:start + len(quote)] != quote:
        return None
    return rule_quotes, {key: block[key] for key in ("block_id", "source_id", "locator")} | {"quote": quote}


def land_native_technical_scores(parsed, document_map, sections, requirements, details, blocks, units, sources,
                                 scoped_source, *, safe_skips=None):
    """Bind unique open response headings to independent, precisely cited score conditions."""
    from .high_risk_audit import grounded_native_score_rows

    open_sections = {form["section_key"] for form in document_map["format_sections"]
                     if form["format_role"] == "self_drafted_technical" and form["allows_free_technical_writing"]
                     and not (form["reading_incomplete"] or form["requires_manual_signing_or_seal"])}
    headings = defaultdict(set)
    for assignment in document_map["format_block_assignments"]:
        if assignment["section_key"] not in open_sections or assignment["status"] != "in_section":
            continue
        block = blocks[assignment["block_id"]]
        if (block["kind"] != "paragraph" or block.get("origin") != "native" or block.get("read_disposition")
                or block["block_id"] in (safe_skips or ())):
            continue
        key = _score_heading(block["text"])
        if 3 <= len(key) <= 48 and _TECHNICAL_SCORE_TITLE.search(key):
            headings[(block["source_id"], key)].add(block["block_id"])

    destinations = defaultdict(list)
    writing_owners = defaultdict(set)
    prepared = {item["requirement_id"]: item for item in requirements}
    for section in sections:
        for task in section["writing_tasks"]:
            for rid in task["requirement_refs"]:
                writing_owners[rid].add(section["section_id"])
        if (section.get("document_role", "response") != "response" or not section["render_body"] or
                section["level"] >= 3 or section.get("native_format") or any(
                    section[field] for field in ("fact_refs", "table_refs", "attachment_refs"))):
            continue
        title = _score_heading(section["title"])
        for rid in section["requirement_refs"]:
            detail = details.get(rid)
            if detail is None:
                continue
            citations = detail.get("citations", [])
            if (detail["category"] != "technical" or detail["response_mode"] != "writing" or detail.get("ignored")
                    or detail.get("format_status") != "not_prescribed" or len(citations) != 1):
                continue
            citation = citations[0]
            key = citation["source_id"], title
            if (citation["block_id"] in headings.get(key, ()) and _score_heading(citation["quote"]) == title
                    and not prepared[rid].get("source_contexts") and _source_checked(detail, blocks, units, sources)):
                destinations[key].append((section, rid))

    score_zones = [(blocks[zone["start_block_id"]], blocks[zone["end_block_id"]])
                   for zone in document_map["document_zones"] if zone["zone_role"] == "evaluation_scoring"]
    routes, pending = [], []
    candidates = defaultdict(list)
    for item in grounded_native_score_rows(parsed, document_map, safe_skips=safe_skips):
        metadata = item["structured_source"]
        block = blocks[metadata["row_anchor"]["block_id"]]
        if not any(block["source_id"] == first["source_id"] and first["ordinal"] <= block["ordinal"] <= last["ordinal"]
                   for first, last in score_zones):
            continue
        topic = _SCORE_SUFFIX.sub("", _score_text(metadata["criterion_terms"][0]))
        candidates[(block["source_id"], topic)].append((item, block))

    for key, items in candidates.items():
        for item, block in items:
            record = {"audit_item_id": item["audit_item_id"], "locations": item["locations"],
                      "satisfaction_status": "not_determined"}
            row = _technical_score_rule(item, block)
            if any(_FACT_SCORING.search(_score_text(loc["quote"])) for loc in item["locations"]):
                pending.append({**record, "reason": "business_evidence_requires_review"})
                continue
            if row is None:
                pending.append({**record, "reason": "native_rule_row_not_proven_complete"})
                continue
            if not _TECHNICAL_SCORE_TITLE.search(key[1]):
                pending.append({**record, "reason": "not_a_standalone_technical_method"})
                continue
            targets = destinations[key]
            if len(items) != 1 or len(headings.get(key, ())) != 1 or len(targets) != 1:
                pending.append({**record, "reason": "no_unique_issuer_response_heading"})
                continue
            section, rid = targets[0]
            matching = [task for task in section["writing_tasks"] if rid in task["requirement_refs"]
                        or _score_heading(task["title"]) == key[1]]
            if (writing_owners[rid] - {section["section_id"]} or len(matching) > 1 or any(
                    task["format_status"] != "not_prescribed" or task["table_refs"] or task.get("source_context_refs")
                    for task in matching)):
                pending.append({**record, "reason": "no_unique_compatible_writing_unit"})
                continue
            rule_quotes, citation = row
            task = matching[0] if matching else None
            conditions = _unique([*(task["must_cover"] if task else []), *rule_quotes])
            if len(conditions) > 30:
                pending.append({**record, "reason": "writing_coverage_limit"})
                continue
            source_ref = scoped_source(citation)
            requirement = prepared[rid]
            requirement["source_refs"] = _unique([*requirement["source_refs"], source_ref])
            section["source_refs"] = _unique([*section["source_refs"], source_ref])
            section["kind"] = "technical"
            guards = ["仅写拟实施的方法和安排；没有明确来源的实际人选、数量、设备、金额及签署情况保持待核。",
                      "不得改变招标原表、指定格式或原条款；计分及扣分说明用来核对方案完整性。"]
            criterion = "逐项回应所引评分行的具体条件，给出项目拟实施步骤、责任和可核查记录。"
            if task:
                task["must_cover"] = conditions
                task["requirement_refs"] = _unique([*task["requirement_refs"], rid])
                task["forbidden_fields"] = _unique([*task["forbidden_fields"], *guards])
                task["completion_criteria"] = _unique([*task["completion_criteria"], criterion])
            else:
                task = {"unit_id": _identity("WRITE-", ["native_technical_score", section["section_id"], rid]),
                        "title": "实施方法与措施", "objective": "按招标原文逐项编写本章节的拟实施方案。",
                        "must_cover": conditions, "requirement_refs": [rid], "reference_refs": [], "table_refs": [],
                        "forbidden_fields": guards, "completion_criteria": [criterion],
                        "operation": "bounded_new_draft", "format_status": "not_prescribed",
                        "no_reference_reason": "本任务直接依据同源招标评分行及指定响应标题。"}
                section["writing_tasks"].append(task)
            written = {ref for task in section["writing_tasks"] for ref in task["requirement_refs"]}
            section["nonwriting_requirement_refs"] = [ref for ref in section["requirement_refs"] if ref not in written]
            writing_owners[rid].add(section["section_id"])
            routes.append({**record, "section_id": section["section_id"], "requirement_id": rid,
                           "unit_id": task["unit_id"], "source_ref": source_ref, "citation": citation,
                           "rule_quotes": rule_quotes, "decision": "reused_unit" if matching else "new_unit"})
    return {"version": NATIVE_TECHNICAL_SCORE_VERSION, "routes": routes, "pending": pending,
            "n2_candidate_mutation": False}


def _schedule_context(task, section, details, blocks, units, sources, report):
    """Link a read service-period requirement without interpreting its dates.

    A schedule score alone does not supply a service period. Keep the complete
    original requirement and its existing pending action, including ambiguous
    or conflicting text; the writer may not choose between competing periods.
    """
    selected = [detail for detail in details.values()
                if re.match(r"^(?:\d+[、.．])?服务期限[：:]", _compact(detail.get("text", "")))
                and not detail.get("source_contexts")
                and _source_checked(detail, blocks, units, sources)]
    if len(task["must_cover"]) + len(selected) > 30:
        selected = []
    if not selected:
        task["completion_criteria"].append("本任务未取得已校验的服务期限原文，仅写相对阶段安排并明确期限待核，不猜定日期。")
    else:
        task["completion_criteria"].append("服务期限以本任务附带的招标原字要求为边界；签署日未知不得猜填，多个期限矛盾时全部保留待核，不择一承诺。")
    for detail in selected:
        rid = detail["requirement_id"]
        task["requirement_refs"] = _unique([*task["requirement_refs"], rid])
        task["must_cover"] = _unique([*task["must_cover"], detail["text"]])
        section["requirement_refs"] = _unique([*section["requirement_refs"], rid])
        report["schedule_context"].append({"unit_id": task["unit_id"], "requirement_id": rid,
            "text_sha256": _sha(detail["text"]), "source_citations": copy.deepcopy(detail["citations"]),
            "source_hashes": {c["source_id"]: sources[c["source_id"]]["sha256"] for c in detail["citations"]},
            "source_proven": True, "interpretation": "verbatim_only", "review_status": "not_checked",
            "satisfaction_status": "not_determined"})


def refine_writing_plan(sections, details, blocks, units, sources, references, *, generic=False):
    """Refine dictionaries in place and return an independently inspectable report.

    Call after the source-context attachment pass and before instruction
    placement and project-constraint plans. Context-bearing control requirements
    remain on the overview unit to satisfy the existing exact context contract;
    they never receive a separate paid unit. Other units inherit explicit
    constraints without falsely claiming those context references as their own.
    """
    source_map = sources if isinstance(sources, dict) else {s["source_id"]: s for s in sources}
    report = {"schema_version": WRITING_PLAN_VERSION, "controls": [], "groups": [], "references": [], "schedule_context": [],
              "unsupported": [], "n2_candidate_mutation": False, "review_status": "not_checked",
              "satisfaction_status": "not_determined"}
    for section in sections:
        original = section.get("writing_tasks", [])
        if section.get("kind") != "technical" or not original:
            continue
        entries = []
        for task in original:
            rids = task.get("requirement_refs", [])
            detail = details.get(rids[0]) if len(rids) == 1 else None
            checked = bool(detail and detail.get("category") == "technical" and detail.get("response_mode") == "writing" and
                           task.get("must_cover") == [detail.get("text")] and
                           _source_checked(detail, blocks, units, source_map))
            entries.append({"task": copy.deepcopy(task), "detail": detail, "topic": _topic(detail, generic=generic) if checked else None,
                            "control": _control(detail["text"]) if checked else None})
        standard_entries = [e for e in entries if e["topic"] == "standards"]
        routes = [e for e in entries if e["topic"] == "technical_route"]
        overview = None
        keys = {_standards_key(e["detail"]["text"]) for e in standard_entries}
        if standard_entries and len(keys) == 1 and len(routes) == 1:
            members = [e for e in entries if e in standard_entries or e in routes]
            overview = {"task": _merge([e["task"] for e in members], section["section_id"]), "topic": "technical_route",
                        "detail": None, "control": None}
            entries = [e for e in entries if e not in members]
            entries.insert(0, overview)
        substantive = [e for e in entries if e["topic"] and not e["control"]]
        removed = []
        for entry in list(entries):
            if not entry["control"] or not substantive or entry["task"].get("table_refs"):
                continue
            task = entry["task"]
            # Without an overview, keep a context-bound original unit intact.
            if task.get("source_context_refs") and overview is None:
                continue
            if task.get("source_context_refs"):
                for field in ("requirement_refs", "must_cover", "source_context_refs", "forbidden_fields", "completion_criteria"):
                    overview["task"][field] = _unique([*overview["task"].get(field, []), *task.get(field, [])])
            entries.remove(entry)
            removed.append(entry)
            section["nonwriting_requirement_refs"] = _unique([*section.get("nonwriting_requirement_refs", []), *task["requirement_refs"]])
        inherited = [field for entry in removed for field in entry["task"].get("forbidden_fields", [])]
        if any(e["control"] == "service_assembly" and e["task"].get("source_context_refs") for e in removed):
            inherited.append("本任务受技术部分服务类适用及不带商务报价的父条件约束，适用性尚未核验；不得输出商务报价或声称已确认符合。")
        for entry in entries:
            task, topic = entry["task"], entry["topic"]
            if not topic:
                report["unsupported"].append({"section_id": section["section_id"], "unit_id": task["unit_id"],
                                               "requirement_refs": task["requirement_refs"], "decision": "original_unit_preserved"})
                continue
            task["title"] = _TITLES[topic]
            task["completion_criteria"] = _unique([*task.get("completion_criteria", []), *_CRITERIA[topic]])
            task["forbidden_fields"] = _unique([*task.get("forbidden_fields", []), *inherited])
            if topic == "schedule":
                _schedule_context(task, section, details, blocks, units, source_map, report)
            task_details = [details[rid] for rid in task["requirement_refs"]]
            reference = _method_reference(topic, task_details, blocks, units, source_map)
            task["reference_refs"] = [reference["reference_id"]] if reference else []
            task["operation"] = "reference_adaptation" if reference else "bounded_new_draft"
            task["no_reference_reason"] = None if reference else "冻结参考中未证成同时具有本任务对象、具体方法与完整记录或复核步骤且不混入旧事实承诺的独立片段。"
            if reference and reference["reference_id"] not in {r["reference_id"] for r in references}:
                references.append(reference)
            report["groups"].append({"section_id": section["section_id"], "unit_id": task["unit_id"], "topic": topic,
                                     "requirement_refs": task["requirement_refs"], "must_cover_sha256": [_sha(t) for t in task["must_cover"]],
                                     "source_context_refs": task.get("source_context_refs", []), "review_status": "not_checked"})
            if reference:
                report["references"].append({"unit_id": task["unit_id"], "reference_id": reference["reference_id"],
                    "source_id": reference["source_id"], "source_sha256": source_map[reference["source_id"]]["sha256"],
                    "locator": reference["locator"], "text_sha256": reference["text_sha256"], "complete_source_block": True})
        section["writing_tasks"] = [entry["task"] for entry in entries]
        linked = [task["unit_id"] for task in section["writing_tasks"]]
        for entry in removed:
            task = entry["task"]
            for rid in task["requirement_refs"]:
                report["controls"].append({"requirement_id": rid, "section_id": section["section_id"],
                    "control": entry["control"], "linked_writing_unit_ids": linked,
                    "original_writing_unit_id": task["unit_id"], "source_citations": copy.deepcopy(details[rid]["citations"]),
                    "source_hashes": {c["source_id"]: source_map[c["source_id"]]["sha256"] for c in details[rid]["citations"]},
                    "source_context_refs": task.get("source_context_refs", []), "original_must_cover": task["must_cover"],
                    "parent_condition_handling": {
                        "source_context_refs": task.get("source_context_refs", []),
                        "source_contexts": copy.deepcopy(details[rid].get("source_contexts", [])),
                        "original_constraint_fields": task.get("forbidden_fields", []),
                        "original_completion_criteria": task.get("completion_criteria", []),
                        "propagated_constraint_fields": inherited if task.get("source_context_refs") else [],
                        "review_status": "not_checked"},
                    "retained_on_overview_for_context_contract": bool(task.get("source_context_refs")),
                    "source_proven": True, "decision": "linked_pending_control_without_independent_writing_unit",
                    "review_status": "not_checked", "satisfaction_status": "not_determined"})
        before = {rid for task in original for rid in task["requirement_refs"]}
        after = {rid for task in section["writing_tasks"] for rid in task["requirement_refs"]}
        retained = set(section.get("nonwriting_requirement_refs", []))
        if not before <= after | retained:
            raise ValueError("WRITING_REFINEMENT_REQUIREMENT_LOSS")
    used = {rid for section in sections for task in section.get("writing_tasks", []) for rid in task.get("reference_refs", [])}
    references[:] = [reference for reference in references if reference["reference_id"] in used]
    return report
