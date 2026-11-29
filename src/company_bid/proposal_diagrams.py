"""Render proposed engineering figures from the editable technical section."""
from __future__ import annotations

import os
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .models import HeadingBlock, ListBlock, ParagraphBlock, TableBlock, TableCell, TableSpec


_SIZE = (1800, 1050)
_NAVY, _BLUE, _STEEL, _INK = "#142D49", "#2F6588", "#7199B2", "#203A50"
_PALE, _LINE = "#EDF4F8", "#B8CEDC"
_ZONE_COLORS = ("#D7E9F5", "#C9DFEE", "#E1EDF4", "#DBECEB", "#D9E2F0", "#DAE9F1")
_ORG = re.compile(r"组织机构|项目管理机构")
_SCHEDULE = re.compile(r"进度计划|施工进度|进度保障|工期计划|进度网络图|进度横道图|计划工期|施工进度表|开[、，,]?竣工日期")
_SITE = re.compile(r"施工总平面图|总平面布置")
_WORKFLOW = re.compile(r"施工方案|技术(?:服务)?方案|实施方案|技术实施|技术响应|技术部分|检测(?:方案|流程|工序)|施工工艺|实施流程")
_TECHNICAL = re.compile(r"施工组织设计|技术(?:服务)?方案|实施方案|技术部分|技术响应")
_SCHEDULE_META = re.compile(r"^(?:计划)?开[、，,]?竣工日期|(?:进度网络图|进度横道图)$|^交付递交$|^偏差与变更控制$")
_PROGRESS_CONTROL = (r"(?:进度|工期)(?:的)?(?:跟踪|监控|监测|检查|复核|纠偏)|偏差|纠偏|赶工|"
                     r"(?:日常|定期|例行|每日|每周|每月)(?:巡查|检查|核查|复核)")
_QUALITY_CONTROL = r"质量(?:检查|核查|复核|控制|管控|保障|保证|管理)"
_CROSSCUTTING_CONTROL = re.compile(rf"{_PROGRESS_CONTROL}|{_QUALITY_CONTROL}")
_CROSSCUTTING_LABEL = re.compile(rf"{_PROGRESS_CONTROL}|^(?:施工|工程|过程|现场|全面|阶段性)?{_QUALITY_CONTROL}")
_SEQUENCE_TITLE = re.compile(
    r"(?:实施|作业|施工|工作)(?:阶段|流程|步骤|工序)|(?:阶段|工序|里程碑)(?:划分|计划|安排)|"
    r"(?:检验|验收|检测)(?:阶段|流程|步骤|工序)")
_PHASE_NUMBER = r"[一二三四五六七八九十\d]+"
_NUMBERED_ITEM = rf"(?:[（(]?{_PHASE_NUMBER}[）).．、]|(?:第{_PHASE_NUMBER}(?:阶段|步)|(?:阶段|步骤){_PHASE_NUMBER})[：:、])"
_NUMBERED_LINE = re.compile(rf"^\s*{_NUMBERED_ITEM}\s*([^：:\r\n]+)", re.M)
_LABEL_PUNCTUATION = re.compile(r"[，,。；;：:\r\n]")
_PRIVATE_VALUE = re.compile(r"\d{4}\s*[-./年]\s*\d|[¥￥]|\d+\s*(?:元|万元)|姓名|签字|签名|【待")
_ORG_ROLE = re.compile(r"项目经理部|项目管理部|项目经理|项目负责人|项目管理层|执行层|"
                       r"(?:设备物资|物资设备|技术|质量|安全|物资|设备|进度|资料)(?:管理层|管理组|管理岗|负责人|管理|员)|"
                       r"(?:现场作业|施工|资料执行|应急|安装|检测执行|试运调试|检测|检验)(?:班组|组)")
_PHASE = re.compile(r"启动|踏勘|勘察|交底|准备|进场|巡检|检测|评价|测试|试验|整改|改造|更新|施工|实施|安装|"
                    r"调试|联调|复核|检查|检验|验收|移交|交接|交付|收尾|退场")
_META_ACTION = re.compile(r"核对|绘制|校审|报审|递交|汇总编制|编制计划|计划编制|(?:报告|文件|方案|图表)编制|编制(?:报告|文件|方案|图表)")
_PHASE_COLUMNS = r"(?:实施|施工|工作|进度|计划|主要)?(?:阶段|工序|里程碑|关键节点|节点)(?:名称)?|工作内容"
_WORKFLOW_COLUMNS = _PHASE_COLUMNS + r"|(?:实施|作业|检测|施工)?步骤|(?:施工|作业)?工艺(?:流程)?|(?:检测|作业)内容"
_SCHEDULE_CHILD = re.compile(r"阶段|工序|里程碑|节点|时间|计划|进度|工期|横道|关键路径|开竣工|附表|进场|交接|验收")
_WORKFLOW_CHILD = re.compile(r"步骤|流程|工序|工艺|方法|作业|实施|检测|验收|质量控制")
_FACILITY = re.compile(r"作业区|施工区|堆放(?:区|场)?|检验区|办公(?:区|点)?|交底区|消防|"
                       r"应急通道|警示区|围挡|出入口|仓库|通道|道路|料场|配电|排水|临时水电|加工区")
_SITE_SCHEMATIC = (
    (r"堆放|仓储|储存|仓库|料场", "材料设备堆放区"),
    (r"加工|检验|临时设施", "临时加工检验区"),
    (r"施工作业|作业面|施工区域|施工场地|现场施工", "施工核心作业区"),
    (r"办公|交底|临时设施", "现场办公与生活卫生区"),
    (r"消防|应急|道路|通道|安全", "消防与应急通道"),
    (r"出入口|场内道路|交通组织", "出入口与场内道路"),
    (r"临时设施|临时用电|临时用水|供电|供水|水电|配电", "临时水电接口"),
)
SITE_LAYOUT_NOTE = "说明：施工总平面布置示意图，进场后结合现场踏勘实测优化"
_SOURCE_DURATION = re.compile(r"^\s*(?:招标|要求|计划)?工期[：:]\s*(\d{1,4}\s*(?:个)?(?:日历天|工作日|月|天|日))\s*[。；;]?\s*$",
                              re.M)
_COMPLETION_REQUIREMENT = re.compile(r"^(?:\d+[.、]?)?(?:计划|项目|施工|合同|招标|要求)?(?:完工期|竣工期|工期|施工期限)(?:要求)?[：:]?(.*)$")
_COMPLETION_RANGE = re.compile(r"\d+(?:个)?(?:日历[日天]|工作日|日|天|月)")
_PLAN_START = re.compile(r"开始(?:时间|日期|日)|起始(?:时间|日期|日)|计划开始|相对开始")
_PLAN_END = re.compile(r"(?:结束|完成|完工)(?:时间|日期|日)|计划完成|相对完成")


@lru_cache(maxsize=16)
def _font(size, bold=False):
    windows = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    names = ("msyhbd.ttc", "simhei.ttf", "msyh.ttc", "simsun.ttc") if bold else (
        "msyh.ttc", "simsun.ttc", "simhei.ttf", "msyhbd.ttc")
    candidates = [*(windows / name for name in names),
                  Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                  Path("/System/Library/Fonts/PingFang.ttc")]
    for path in candidates:
        try:
            return ImageFont.truetype(str(path), size), True
        except OSError:
            continue
    return ImageFont.load_default(size=size), False


def _text(draw, xy, label, *, size=32, color=_INK, bold=False, anchor="mm", fallback=""):
    font, cjk = _font(size, bold)
    draw.text(xy, label if cjk or label.isascii() else fallback, font=font, fill=color, anchor=anchor)


def _label(draw, bounds, text, *, size=35, fallback=""):
    left, top, right, bottom = bounds
    max_chars = max(1, int((right - left - 32) / size))
    lines = [text[index:index + max_chars] for index in range(0, len(text), max_chars)]
    for index, line in enumerate(lines):
        _text(draw, ((left + right) / 2, (top + bottom) / 2 + (index - (len(lines) - 1) / 2) * (size + 8)),
              line, size=size, bold=True, fallback=fallback if not index else "")


def _canvas(title, note, fallback):
    image = Image.new("RGB", _SIZE, "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, _SIZE[0], 142), fill=_NAVY)
    draw.rectangle((65, 40, 75, 102), fill=_STEEL)
    _text(draw, (102, 73), title, size=55, color="white", bold=True, anchor="lm", fallback=fallback)
    draw.rounded_rectangle((65, 942, 1735, 1002), radius=12, fill=_PALE)
    _text(draw, (92, 972), note, size=27, anchor="lm", fallback="Proposed illustration")
    return image, draw


def _png(image):
    output = BytesIO()
    image.save(output, format="PNG", dpi=(300, 300))
    return output.getvalue()


def render_org_chart_png(levels):
    """Draw one row per proposed management level."""
    image, draw = _canvas("项目管理组织机构图", "说明：拟设项目管理架构示意图，具体人员姓名待经办确认后补填",
                          "Proposed organization chart")
    parents = []
    for row, labels in enumerate(levels[:3]):
        if not labels:
            continue
        width, gap = min(484, (1540 - (len(labels) - 1) * 32) // len(labels)), 32
        left = (1800 - len(labels) * width - (len(labels) - 1) * gap) // 2
        y = 218 + row * 222
        cards = [(left + index * (width + gap), y, left + index * (width + gap) + width, y + 126)
                 for index in range(len(labels))]
        centers = [(a + c) // 2 for a, _, c, _ in cards]
        if parents:
            branch = (parent_bottom + y) // 2
            draw.line((min(*parents, *centers), branch, max(*parents, *centers), branch), fill=_STEEL, width=5)
            for x in parents:
                draw.line((x, parent_bottom, x, branch), fill=_STEEL, width=5)
            for x in centers:
                draw.line((x, branch, x, y), fill=_STEEL, width=5)
        for index, (box, label) in enumerate(zip(cards, labels, strict=True), 1):
            a, b, c, d = box
            draw.rounded_rectangle(box, radius=14, fill=_PALE, outline=_LINE, width=3)
            draw.rectangle((a + 12, b + 5, c - 12, b + 19), fill=_NAVY if not row else _BLUE)
            _label(draw, (a, b + 18, c, d), label, size=29 if len(labels) > 4 else 35,
                   fallback=f"{row + 1}.{index}")
        parents, parent_bottom = centers, y + 126
    return _png(image)


def render_schedule_gantt_png(phases, *, stated_duration=None, start_anchor=None, deadline=None):
    """Draw the proposed sequence along relative progress, without dates or durations."""
    note = "说明：拟定实施进度横道示意图"
    if start_anchor:
        note += "，起算依据：" + start_anchor
    if deadline:
        note += "，履约截止：" + deadline
    image, draw = _canvas("实施进度横道图", note, "Proposed schedule")
    phases = phases[:8]
    left, right = 567, 1694
    height = min(111, 590 // max(1, len(phases)))
    for tick in range(5):
        x = left + (right - left) * tick / 4
        draw.line((x, 268, x, 875), fill=_LINE, width=3)
    _text(draw, (left, 228), start_anchor.split("（")[0] if start_anchor else "实施起点",
          size=30, bold=True, fallback="Start")
    _text(draw, (right, 228), "实施完成", size=30, bold=True, anchor="rm", fallback="Finish")
    for index, phase in enumerate(phases):
        y = 278 + index * height
        start = left + (right - left) * index / len(phases)
        end = left + (right - left) * (index + 1) / len(phases)
        draw.rounded_rectangle((76, y, left - 26, y + height - 8), radius=8, fill=_PALE)
        _label(draw, (76, y, left - 26, y + height - 8), phase, size=29, fallback=f"Stage {index + 1}")
        mid = y + (height - 8) / 2
        draw.rounded_rectangle((start + 5, mid - 13, end, mid + 13), radius=9, fill=_BLUE)
        draw.polygon(((end, mid - 19), (end + 19, mid), (end, mid + 19), (end - 19, mid)), fill=_NAVY)
    _text(draw, (94, 904), "横轴仅表示拟定阶段顺序", size=24, anchor="lm", fallback="Relative phase sequence")
    if stated_duration:
        _text(draw, (1694, 904), f"招标原文工期：{stated_duration}", size=24, anchor="rm")
    return _png(image)


def render_site_layout_png(zones):
    """Draw a schematic zoning plan, without asserting surveyed positions."""
    image, draw = _canvas("施工总平面布置图", SITE_LAYOUT_NOTE,
                          "Proposed site layout")
    draw.rounded_rectangle((80, 205, 1180, 887), radius=18, fill="#F5F9FC", outline=_BLUE, width=5)
    for column in range(110, 1160, 35):
        draw.line((column, 230, column, 862), fill="#E5EFF6", width=1)
    for row in range(230, 880, 35):
        draw.line((105, row, 1155, row), fill="#E5EFF6", width=1)
    draw.rectangle((130, 272, 1129, 829), outline=_NAVY, width=4)
    draw.line((628, 272, 628, 829), fill=_LINE, width=17)
    rows = max(3, (len(zones) + 1) // 2)
    for index in range(1, rows):
        y = 272 + index * 557 // rows
        draw.line((130, y, 1129, y), fill=_LINE, width=17)
    _text(draw, (1105, 232), "N", size=26, bold=True)
    draw.polygon(((1105, 249), (1096, 271), (1114, 271)), fill=_NAVY)
    _text(draw, (1240, 249), "功能区图例", size=36, bold=True, anchor="lm", fallback="Legend")
    for index, zone in enumerate(zones):
        row, col = divmod(index, 2)
        x, y = 154 + col * 500, 293 + row * (521 // rows)
        box = (x, y, x + 448, y + (521 // rows) - 40)
        color = _ZONE_COLORS[index % len(_ZONE_COLORS)]
        draw.rounded_rectangle(box, radius=10, fill=color, outline=_STEEL, width=3)
        _label(draw, box, zone, size=33, fallback=f"Zone {index + 1}")
        key_y = 300 + index * min(87, 540 // max(1, len(zones) - 1))
        draw.rounded_rectangle((1240, key_y, 1297, key_y + 44), radius=6, fill=color, outline=_STEEL, width=2)
        _label(draw, (1300, key_y - 12, 1730, key_y + 56), zone, size=28, fallback=f"Zone {index + 1}")
    return _png(image)


def render_workflow_diagram_png(steps):
    """Draw the proposed workflow in the order stated in the technical section."""
    note = "说明：流程按技术正文所列步骤绘制，作业细节见相应章节。"
    image, draw = _canvas("技术实施流程图", note, "Proposed workflow")
    steps = steps[:8]
    first_row = 464 if len(steps) <= 4 else 250
    positions = [(145 + 400 * (i if i < 4 else 7 - i), first_row if i < 4 else 620)
                 for i in range(len(steps))]
    for index, (x, y) in enumerate(positions):
        box = (x, y, x + 305, y + 150)
        draw.rounded_rectangle(box, radius=16, fill=_PALE, outline=_BLUE, width=4)
        _label(draw, box, steps[index], size=29, fallback=f"Step {index + 1}")
        if index == 0:
            continue
        px, py = positions[index - 1]
        if py != y:
            start, end, arrow = (x + 152, py + 150), (x + 152, y - 10), ((-13, -18), (13, -18))
        elif px < x:
            start, end, arrow = (px + 306, y + 75), (x - 10, y + 75), ((-18, -13), (-18, 13))
        else:
            start, end, arrow = (px, y + 75), (x + 315, y + 75), ((18, -13), (18, 13))
        draw.line((*start, *end), fill=_STEEL, width=5)
        draw.polygon((end, *((end[0] + dx, end[1] + dy) for dx, dy in arrow)), fill=_NAVY)
    return _png(image)


def _table_headings(table):
    if table.header_from_columns:
        return [table.columns], table.rows
    start = table.repeat_header_rows
    return [[cell.text for cell in row] for row in table.rows[:start]], table.rows[start:]


def _figure_label(text, trigger, terms):
    text = re.sub(rf"^\s*{_NUMBERED_ITEM}\s*", "", text).strip()
    if (2 <= len(text) <= 25 and terms.search(text) and not trigger.fullmatch(text)
            and not _PRIVATE_VALUE.search(text) and not _LABEL_PUNCTUATION.search(text)):
        return text
    return ""


def _phase_label(text, trigger):
    label = _figure_label(text, trigger, _PHASE)
    if (not label or _CROSSCUTTING_LABEL.search(label) or _SCHEDULE_META.search(label)
            or re.search(r"\d+\s*(?:台|套|人|次|小时|天|个?月|米|[%％])", label)
            or (_META_ACTION.search(label) and not re.match(r"(?:现场)?(?:巡检|检测|测试|施工|安装|验收|复核|整改)", label))):
        return ""
    return label


def _control_context(text):
    return _CROSSCUTTING_CONTROL.search(text) and not _SEQUENCE_TITLE.search(text)


def _sequence_inputs(title, blocks, trigger, columns, source_map):
    minimum = 2 if trigger is _SCHEDULE else 4
    selected = bool(trigger.search(title))
    heading = title
    candidates = []
    prose = []
    prose_end = -1
    for index, block in enumerate(blocks):
        if isinstance(block, HeadingBlock):
            heading = block.text
        if _control_context(heading):
            continue
        if isinstance(block, TableBlock):
            table = block.table
            if (not (selected or trigger.search(table.title)) or _control_context(table.title)
                    or table.proposal_note is None and (trigger is _WORKFLOW or source_map is not None
                        and not all(ref in source_map and source_map[ref].kind == "tender" for ref in table.source_refs))):
                continue
            headers, rows = _table_headings(table)
            for column in range(len(table.columns)):
                names = [name.strip() for header in headers for name in re.split(r"[/／、|]", header[column])]
                names = [name for name in names if re.fullmatch(columns, name)]
                if not names:
                    continue
                labels = list(dict.fromkeys(label for row in rows if (label := _phase_label(row[column].text, trigger))))
                if len(labels) >= minimum:
                    explicit = any(not name.endswith("内容") for name in names)
                    candidates.append(((2 if explicit else 1, len(labels)), labels, index))
        elif selected and isinstance(block, (ListBlock, ParagraphBlock)) and block.content_role == "proposal":
            if isinstance(block, ListBlock):
                values = block.items if block.ordered else []
            else:
                values = _NUMBERED_LINE.findall(block.text)
            labels = [label for value in values if (label := _phase_label(value, trigger))]
            if labels:
                prose.extend(labels)
                prose_end = index

    prose = list(dict.fromkeys(prose))
    if len(prose) >= minimum:
        candidates.append(((0, len(prose)), prose, prose_end))
    return max(candidates, key=lambda item: item[0], default=((0, 0), [], -1))


def _diagram_inputs(title, blocks, trigger, columns, terms, *, exact_terms=False):
    labels = []
    last = -1
    selected = bool(trigger.search(title))
    for index, block in enumerate(blocks):
        values = []
        if isinstance(block, TableBlock) and (selected or trigger.search(block.table.title)):
            headers, rows = _table_headings(block.table)
            indexes = {index for header in headers for index, column in enumerate(header)
                       if any(re.fullmatch(columns, name.strip()) for name in re.split(r"[/／、|]", column))}
            values = [row[column].text for row in rows for column in sorted(indexes)]
        elif selected and exact_terms and isinstance(block, ParagraphBlock) and block.content_role == "proposal":
            values = [block.text]
        elif selected and isinstance(block, ListBlock) and block.content_role == "proposal":
            values = block.items
        found = ([label for value in values for label in terms.findall(value)] if exact_terms else
                 [label for value in values if (label := _figure_label(value, trigger, terms))])
        if found:
            labels.extend(found)
            last = index
    return list(dict.fromkeys(labels)), last


def _diagram_contexts(section, trigger):
    following = {_SCHEDULE: _SCHEDULE_CHILD, _WORKFLOW: _WORKFLOW_CHILD,
                 _ORG: re.compile(r"职责|岗位|班组|层级|分工|配置"),
                 _SITE: re.compile(r"场地|功能区|布置|临时设施")}[trigger]
    def belongs(text):
        return trigger.search(text) or following.search(text) or (
            trigger is _SCHEDULE and _CROSSCUTTING_CONTROL.search(text))

    blocks = section.blocks
    if trigger.search(section.title):
        stop = next((i for i, block in enumerate(blocks) if isinstance(block, HeadingBlock)
                     and not belongs(block.text)), len(blocks))
        yield section.title, blocks[:stop], stop - 1
    else:
        yield section.title, blocks, len(blocks) - 1

    for index, block in enumerate(blocks):
        if not isinstance(block, HeadingBlock) or not trigger.search(block.text):
            continue
        end = next((i for i in range(index + 1, len(blocks))
                    if isinstance(blocks[i], HeadingBlock) and blocks[i].level <= block.level
                    and not belongs(blocks[i].text)), len(blocks))
        yield block.text, blocks[index + 1:end], end - 1


def _schedule_source_options(texts):
    corpus = "\n".join(texts)
    options = {}
    contract_start = re.search(r"(?:自|以|从)\s*合同(?:签订|签署|生效)(?:之)?(?:日|日期)|合同(?:签订|签署|生效)(?:之)?日\s*(?:起|为起点)", corpus)
    opening_order = re.search(r"(?:自|以|从)[^。；\n]{0,24}(?:开工令|开工通知)[^。；\n]{0,20}(?:起|为准)|"
                              r"(?:开工令|开工通知)[^。；\n]{0,18}(?:之日|为准|起算)", corpus)
    if contract_start and not opening_order:
        options["start_anchor"] = "T0（合同" + re.search(r"签订|签署|生效", contract_start[0])[0] + "日）"
    elif opening_order and not contract_start:
        instrument = "开工通知" if "开工通知" in opening_order[0] else "开工令"
        medium = "书面" if "书面" in opening_order[0] else ""
        options["start_anchor"] = f"D0（{medium}{instrument}）"
    date = r"((?:19|20)\d{2}(?:\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|[-/.]\d{1,2}[-/.]\d{1,2}))"
    dates = list(dict.fromkeys(re.sub(r"\s+", "", value) for value in re.findall(
        rf"(?:服务截止|服务结束|竣工日期|完工日期|交付截止|(?:服务|工期|期限)[^。；\n]{{0,45}}?(?:至|到|截止))\s*(?:日期)?[：:]?\s*{date}",
        corpus)))
    if len(dates) == 1:
        options["deadline"] = dates[0]
    durations = list(dict.fromkeys(re.sub(r"\s+", "", match)
                for match in _SOURCE_DURATION.findall(corpus)))
    lots = list(dict.fromkeys(re.sub(r"\s+", "", f"{label}：{duration}") for label, duration in re.findall(
        r"((?:第[一二三四五六七八九十\d]+标段|标段[一二三四五六七八九十\d]+|[一二三四五六七八九十\d]+标段))"
        r"\s*(?:[：:]|[^。；\n]{0,12}?(?:工期|服务期限)\s*[：:]?)\s*(\d{1,4}\s*(?:个)?(?:日历天|工作日|月|天|日))", corpus)))
    if lots:
        options["stated_duration"] = "、".join(lots)
    elif durations:
        options["stated_duration"] = "、".join(durations)
    return options


def section_diagram_specs(section, source_map=None, *, schedule_sources=()):
    """Return validated figure inputs and local anchors before rasterization."""
    for kind, trigger, terms, columns, caption, renderer in (
        ("org_chart", _ORG, _ORG_ROLE, r"岗位(?:名称)?|角色|管理岗位|组织层级|班组|责任岗位|职责岗位",
         "拟设项目管理组织机构图", render_org_chart_png),
        ("schedule_gantt", _SCHEDULE, _PHASE, _PHASE_COLUMNS,
         "拟定实施进度横道图", render_schedule_gantt_png),
        ("site_layout", _SITE, _FACILITY, r"(?:功能|设施|平面)?(?:分区|区域)|功能区(?:名称)?|场地|临时设施",
         "施工总平面布置示意图", render_site_layout_png),
        ("workflow_diagram", _WORKFLOW, _PHASE, _WORKFLOW_COLUMNS,
         "技术实施流程图（拟定示意）", render_workflow_diagram_png),
    ):
        candidates = []
        for title, blocks, end in _diagram_contexts(section, trigger):
            if trigger in {_SCHEDULE, _WORKFLOW}:
                score, labels, last = _sequence_inputs(title, blocks, trigger, columns, source_map)
            else:
                labels, last = _diagram_inputs(title, blocks, trigger, columns, terms, exact_terms=trigger is _ORG)
                score = (bool(labels), len(labels))
            if trigger is _SITE and trigger.search(title):
                prose = " ".join(block.text for block in blocks if isinstance(block, ParagraphBlock) and (
                    block.content_role == "proposal" or source_map and block.source_refs and
                    all(source_map[ref].kind == "tender" for ref in block.source_refs)))
                zones = [zone for pattern, zone in _SITE_SCHEMATIC if re.search(pattern, prose)]
                labels.extend(zone for zone in zones if zone not in labels)
                score = (score[0], len(labels))
                if last < 0:
                    last = len(blocks) - 1
            if not labels:
                continue
            after = end - len(blocks) + 1 + last
            candidates.append((score, labels, after))
        if not candidates:
            continue
        score, labels, after = max(candidates, key=lambda item: item[0])
        if trigger is _ORG:
            leaders = [label for label in labels if re.fullmatch(r"项目(?:经理部?|管理部|负责人|管理层)", label)]
            crews = [label for label in labels if label.endswith(("组", "执行层")) and not label.endswith("管理组")]
            managers = [label for label in labels if label not in leaders and label not in crews]
            labels = [group for group in (leaders, managers, crews) if group]
        options = {"_after_block": after}
        if trigger is _SCHEDULE:
            own = [block.text for block in section.blocks if isinstance(block, ParagraphBlock)
                   and block.content_role == "neutral" and block.source_refs and source_map
                   and all(source_map[ref].kind == "tender" for ref in block.source_refs)]
            options.update(_schedule_source_options([*own, *schedule_sources]))
        yield kind, score, caption, renderer, labels, options


def section_diagrams(section, source_map=None):
    """Render diagrams supplied by an individual section."""
    for _, _, caption, renderer, labels, options in section_diagram_specs(section, source_map):
        yield caption, renderer(labels, **{key: value for key, value in options.items() if key != "_after_block"})


def select_bid_diagrams(sections, sources, requirements=()):
    best = {}
    outline = []
    schedule_sources = [item.text for item in requirements if item.source_refs
                        and all(sources[ref].kind == "tender" for ref in item.source_refs)]
    requires_site = any(_SITE.search(section.title) or any(
        isinstance(block, (HeadingBlock, ParagraphBlock)) and _SITE.search(block.text)
        and (isinstance(block, HeadingBlock) or block.content_role == "neutral") for block in section.blocks)
        for section in sections) or any(_SITE.search(text) for text in schedule_sources)
    for section in sections:
        while outline and outline[-1].level >= section.level:
            outline.pop()
        outline.append(section)
        technical = any(_TECHNICAL.search(parent.title) for parent in outline)
        for kind, score, caption, renderer, labels, options in section_diagram_specs(section, sources, schedule_sources=schedule_sources):
            if kind == "workflow_diagram" and requires_site:
                continue
            rank = (technical, *score)
            if kind not in best or rank > best[kind][0]:
                best[kind] = (rank, section.section_id, caption, renderer, labels, options)
    selected = {}
    for _, section_id, caption, renderer, labels, options in best.values():
        selected.setdefault(section_id, []).append((caption, renderer, labels, options))
    return selected


def _same_tender_completion(package, sources, findings):
    relevant = [item for item in findings if item.get("risk_type") == "business_completion_deadline"]
    if len(relevant) != 1:
        return None
    finding = relevant[0]
    evidence = finding.get("structured_source") or {}
    term = evidence.get("completion_deadline") or {}
    trigger, duration, finish = (term.get(name, "") for name in ("trigger", "duration", "finish"))
    if not (trigger and finish and re.fullmatch(r"[1-9]\d{0,3}日历[日天]", duration)):
        return None
    positions = finding.get("locations", ())
    keys = ("source_id", "source_sha256", "locator", "page", "block_id", "row")
    scope = {tuple(position.get(key) for key in keys) for position in positions}
    if len(scope) != 1:
        return None
    source_id, source_hash, locator, page, block_id, row = scope.pop()
    source = sources.get(source_id)
    anchor = evidence.get("row_anchor") or {}
    project_origins = {(sources[ref].path, sources[ref].sha256) for ref in package.project.source_refs
                       if sources[ref].kind == "tender" and sources[ref].provenance == "original"}
    if (evidence.get("basis") != "hard_business" or not source or source.kind != "tender"
            or source.provenance != "original" or source.synthetic or source.sha256 != source_hash
            or project_origins != {(source.path, source.sha256)} or not isinstance(page, int) or page < 1
            or not isinstance(row, int) or anchor.get("block_id") != block_id or anchor.get("row") != row):
        return None

    def compact(value):
        return re.sub(r"\s+", "", value).rstrip("。；;")

    columns = [position.get("column") for position in positions]
    if not all(isinstance(column, int) for column in columns) or len(set(columns)) != len(columns):
        return None
    original_row = compact("".join(position.get("quote", "") for position in sorted(positions, key=lambda item: item["column"])))
    expected = _COMPLETION_REQUIREMENT.fullmatch(original_row)
    if not expected or not all(value in expected[1] for value in (trigger, duration)) or not expected[1].endswith(finish):
        return None
    requirement_refs = set(finding.get("requirement_refs", ()))
    aligned_source_refs = set()
    declared_terms = set()
    for requirement in package.requirements:
        refs = [sources[ref] for ref in requirement.source_refs]
        if not refs or any(ref.kind != "tender" or ref.provenance != "original" for ref in refs):
            continue
        for line in requirement.text.splitlines():
            candidate = _COMPLETION_REQUIREMENT.fullmatch(compact(line))
            if not candidate or not _COMPLETION_RANGE.search(candidate[1]):
                continue
            declared_terms.add(candidate[1])
            if candidate[1] == expected[1] and requirement.requirement_id in requirement_refs:
                aligned_source_refs.update(ref.source_id for ref in refs if ref.path == source.path and ref.sha256 == source_hash
                                           and ref.locator.split(";", 1)[0] == locator)
    if declared_terms != {expected[1]} or not aligned_source_refs:
        return None
    return f"招标原件第{page}页完工期：{expected[1]}。", finish, sorted(aligned_source_refs)


def use_editable_progress_table(package, sources, diagrams, findings):
    """Use the selected, source-linked phase table without allocating days."""
    completion = _same_tender_completion(package, sources, findings)
    if not completion:
        return
    note, finish, completion_refs = completion
    sections = {section.section_id: section for section in package.sections}
    for section_id, items in diagrams.items():
        section = sections[section_id]
        for _, renderer, labels, options in items:
            if renderer is not render_schedule_gantt_png or section.native_format is not None:
                continue
            if any(isinstance(block, TableBlock) and any(_PLAN_START.search(column) for column in block.table.columns)
                   and any(_PLAN_END.search(column) for column in block.table.columns) for block in section.blocks):
                continue
            anchor = options["_after_block"]
            block = section.blocks[anchor] if 0 <= anchor < len(section.blocks) else None
            if not isinstance(block, TableBlock) or not block.table.proposal_note or block.table.merges:
                continue
            draft = block.table
            phases = [i for i, column in enumerate(draft.columns) if any(
                re.fullmatch(_PHASE_COLUMNS, value.strip()) for value in re.split(r"[/／、|]", column))]
            controls = [i for i, column in enumerate(draft.columns) if column in {"控制点", "检查对象", "检查或验收判据", "完成条件"}]
            if len(phases) != 1 or not controls:
                continue
            values = {label: row[controls[0]].text for row in draft.rows
                      if (label := _phase_label(row[phases[0]].text, _SCHEDULE)) in labels}
            if set(values) != set(labels) or not all(values.values()):
                continue
            proposed_rows = [(label, values[label]) for label in labels]
            if finish not in labels and finish.removeprefix("完成") not in labels:
                proposed_rows.append(("招标要求终点", finish))
            table = TableSpec(table_id="N6-RELATIVE-" + draft.table_id, section_id=section_id,
                title="相对进度安排表（拟定，阶段时间待填）",
                columns=["阶段或工序", draft.columns[controls[0]], "开始（T0+日）", "完成（T0+日）", "历时（日）", "并行或衔接"],
                rows=[[TableCell(text=value) for value in (label, control, "待填", "待填", "待填", "待确认")]
                      for label, control in proposed_rows], column_widths=[1.15, 2.15, 0.85, 0.85, 0.8, 1.05],
                source_refs=list(dict.fromkeys([*draft.source_refs, *completion_refs])),
                requirement_refs=draft.requirement_refs, proposal_note="拟定")
            options["_editable_progress"] = table, note
