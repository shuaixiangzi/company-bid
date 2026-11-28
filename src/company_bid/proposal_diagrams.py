"""Render proposed engineering figures from the editable technical section."""
from __future__ import annotations

import os
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .models import HeadingBlock, ListBlock, ParagraphBlock, TableBlock


_SIZE = (1800, 1050)
_NAVY, _BLUE, _STEEL, _INK = "#142D49", "#2F6588", "#7199B2", "#203A50"
_PALE, _LINE = "#EDF4F8", "#B8CEDC"
_ZONE_COLORS = ("#D7E9F5", "#C9DFEE", "#E1EDF4", "#DBECEB", "#D9E2F0", "#DAE9F1")
_ORG = re.compile(r"组织机构|项目管理机构")
_SCHEDULE = re.compile(r"进度计划|施工进度|进度保障|工期计划|进度网络图|进度横道图|开[、，,]?竣工日期")
_SITE = re.compile(r"施工总平面图|总平面布置")
_TECHNICAL = re.compile(r"施工组织设计|技术(?:服务)?方案|实施方案|技术部分|技术响应")
_SCHEDULE_META = re.compile(r"^(?:计划)?开[、，,]?竣工日期|(?:进度网络图|进度横道图)$|^交付递交$|^偏差与变更控制$")
_PRIVATE_VALUE = re.compile(r"\d{4}\s*[-./年]\s*\d|[¥￥]|\d+\s*(?:元|万元)|姓名|签字|签名|【待")
_ORG_ROLE = re.compile(r"项目经理部|项目管理部|项目经理|项目负责人|项目管理层|执行层|"
                       r"(?:技术|质量|安全|物资|设备|进度|资料)(?:管理层|管理组|管理岗|负责人|员)|"
                       r"(?:现场作业|施工|资料执行|应急|安装|检测|检验)(?:组|班组)")
_PHASE = re.compile(r"准备|踏勘|勘察|交底|进场|实施|施工|安装|调试|检查|验收|移交|交付|收尾|退场")
_FACILITY = re.compile(r"作业区|施工区|堆放(?:区|场)?|检验区|办公(?:区|点)?|交底区|消防|"
                       r"应急通道|警示区|围挡|出入口|仓库|通道|道路|料场|配电|排水|临时水电|加工区")
_SITE_SCHEMATIC = (
    (r"堆放|仓储|储存|仓库|料场", "材料设备堆放区"),
    (r"加工|检验|临时设施", "临时加工检验区"),
    (r"施工作业|作业面|施工区域|施工场地|现场施工", "施工核心作业区"),
    (r"办公|交底|临时设施", "现场办公交底区"),
    (r"消防|应急|道路|通道|安全", "消防与应急通道"),
    (r"临时设施|临时用电|临时用水|供电|供水|水电|配电", "临时水电接口"),
)
SITE_LAYOUT_NOTE = "说明：施工总平面布置示意图，进场后结合现场踏勘实测优化"
_SOURCE_DURATION = re.compile(r"^\s*(?:招标|要求|计划)?工期[：:]\s*(\d{1,4}\s*(?:个)?(?:日历天|工作日|月|天|日))\s*[。；;]?\s*$",
                              re.M)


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
        labels = labels[:4]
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
            _label(draw, (a, b + 18, c, d), label, fallback=f"{row + 1}.{index}")
        parents, parent_bottom = centers, y + 126
    return _png(image)


def render_schedule_gantt_png(phases, *, stated_duration=None):
    """Draw the proposed sequence along relative progress, without dates or durations."""
    image, draw = _canvas("实施进度横道图", "说明：拟定实施进度横道示意图，开工日期以招标人书面开工令（D0）为准",
                          "Proposed schedule")
    phases = phases[:8]
    left, right = 567, 1694
    height = min(111, 590 // max(1, len(phases)))
    for tick in range(5):
        x = left + (right - left) * tick / 4
        _text(draw, (x, 228), f"{tick * 25}%" if tick else "D0", size=30, bold=True)
        draw.line((x, 268, x, 875), fill=_LINE, width=3)
    for index, phase in enumerate(phases):
        y = 278 + index * height
        start = left + (right - left) * index / len(phases)
        end = left + (right - left) * (index + 1) / len(phases)
        draw.rounded_rectangle((76, y, left - 26, y + height - 8), radius=8, fill=_PALE)
        _label(draw, (76, y, left - 26, y + height - 8), phase, size=29, fallback=f"Stage {index + 1}")
        mid = y + (height - 8) / 2
        draw.rounded_rectangle((start + 5, mid - 13, end, mid + 13), radius=9, fill=_BLUE)
        draw.polygon(((end, mid - 19), (end + 19, mid), (end, mid + 19), (end - 19, mid)), fill=_NAVY)
    _text(draw, (94, 904), "相对进度刻度仅表示拟定阶段顺序", size=24, anchor="lm", fallback="Relative phase sequence")
    if stated_duration:
        _text(draw, (1694, 904), f"招标原文工期：{stated_duration}", size=24, anchor="rm")
    return _png(image)


def render_site_layout_png(zones):
    """Draw a schematic zoning plan, without asserting surveyed positions."""
    image, draw = _canvas("施工总平面布置图", SITE_LAYOUT_NOTE,
                          "Proposed site layout")
    zones = zones[:6]
    draw.rounded_rectangle((80, 205, 1180, 887), radius=18, fill="#F5F9FC", outline=_BLUE, width=5)
    for column in range(110, 1160, 35):
        draw.line((column, 230, column, 862), fill="#E5EFF6", width=1)
    for row in range(230, 880, 35):
        draw.line((105, row, 1155, row), fill="#E5EFF6", width=1)
    draw.rectangle((130, 272, 1129, 829), outline=_NAVY, width=4)
    draw.line((628, 272, 628, 829), fill=_LINE, width=17)
    for y in (447, 621):
        draw.line((130, y, 1129, y), fill=_LINE, width=17)
    _text(draw, (1105, 232), "N", size=26, bold=True)
    draw.polygon(((1105, 249), (1096, 271), (1114, 271)), fill=_NAVY)
    _text(draw, (1240, 249), "功能区图例", size=36, bold=True, anchor="lm", fallback="Legend")
    for index, zone in enumerate(zones):
        row, col = divmod(index, 2)
        x, y = 154 + col * 500, 293 + row * 174
        box = (x, y, x + 448, y + 135)
        color = _ZONE_COLORS[index]
        draw.rounded_rectangle(box, radius=10, fill=color, outline=_STEEL, width=3)
        _label(draw, box, zone, size=33, fallback=f"Zone {index + 1}")
        key_y = 312 + index * 87
        draw.rounded_rectangle((1240, key_y, 1297, key_y + 44), radius=6, fill=color, outline=_STEEL, width=2)
        _label(draw, (1300, key_y - 12, 1730, key_y + 56), zone, size=28, fallback=f"Zone {index + 1}")
    return _png(image)


def _diagram_inputs(title, blocks, trigger, columns, terms, *, exact_terms=False):
    values = []

    def add(text):
        if exact_terms:
            values.extend(terms.findall(text))
        else:
            text = re.sub(r"^\s*(?:[（(]?[一二三四五六七八九十\d]+[）).．、]|阶段[一二三四五六七八九十\d]+[：:])\s*", "", text)
            if (2 <= len(text) <= 25 and not _PRIVATE_VALUE.search(text) and terms.search(text) and
                    not trigger.fullmatch(text) and not (trigger is _SCHEDULE and _SCHEDULE_META.search(text))):
                if not re.search(r"[，,。；;：:\r\n]", text):
                    values.append(text)

    selected = bool(trigger.search(title))
    for block in blocks:
        if (isinstance(block, TableBlock) and (block.table.proposal_note is not None or trigger is _SITE) and
              (selected or trigger.search(block.table.title))):
            headers = [block.table.columns] if block.table.header_from_columns else [
                [cell.text for cell in row] for row in block.table.rows[:block.table.repeat_header_rows]]
            indexes = {index for header in headers for index, column in enumerate(header)
                       if re.fullmatch(columns, column.strip())}
            for row in block.table.rows:
                for index in sorted(indexes):
                    add(row[index].text)
        elif selected and exact_terms and isinstance(block, ParagraphBlock) and block.content_role == "proposal":
            add(block.text)
        elif selected and isinstance(block, ListBlock) and block.content_role == "proposal":
            for item in block.items:
                add(item)
        elif selected and trigger is _SCHEDULE and isinstance(block, ParagraphBlock) and block.content_role == "proposal":
            for step in re.findall(r"(?:^|\n)\s*[（(]?[一二三四五六七八九十\d]+[）).．、]\s*([^：:\n]+)", block.text):
                add(step)
    return list(dict.fromkeys(values))


def section_diagram_specs(section, source_map=None):
    """Return figure inputs without rendering candidates that will be discarded."""
    for kind, trigger, terms, columns, caption, renderer in (
        ("org_chart", _ORG, _ORG_ROLE, r"岗位(?:名称)?|角色|管理岗位|组织层级|班组", "拟设项目管理组织机构图", render_org_chart_png),
        ("schedule_gantt", _SCHEDULE, _PHASE, r"(?:实施|施工|工作|进度|计划)?阶段(?:名称)?|工序|里程碑|工作内容",
         "拟定实施进度横道图", render_schedule_gantt_png),
        ("site_layout", _SITE, _FACILITY, r"(?:功能|设施|平面)?(?:分区|区域)|功能区(?:名称)?|场地|临时设施",
         "施工总平面布置示意图", render_site_layout_png),
    ):
        labels = _diagram_inputs(section.title, section.blocks, trigger, columns, terms, exact_terms=trigger is _ORG)
        contexts = [section.blocks] if trigger.search(section.title) else []
        if not trigger.search(section.title):
            for index, block in enumerate(section.blocks):
                if not isinstance(block, HeadingBlock) or not trigger.search(block.text):
                    continue
                end = next((i for i in range(index + 1, len(section.blocks))
                            if isinstance(section.blocks[i], HeadingBlock) and section.blocks[i].level <= block.level),
                           len(section.blocks))
                labels.extend(_diagram_inputs(block.text, section.blocks[index + 1:end], trigger, columns, terms,
                                              exact_terms=trigger is _ORG))
                contexts.append(section.blocks[index + 1:end])
            labels = list(dict.fromkeys(labels))
        structured_count = len(labels)
        if not labels and trigger is _SITE:
            prose = " ".join(block.text for context in contexts for block in context
                             if isinstance(block, ParagraphBlock) and (block.content_role == "proposal" or
                                 source_map and any(source_map[ref].kind == "tender" for ref in block.source_refs)))
            labels = [zone for pattern, zone in _SITE_SCHEMATIC if re.search(pattern, prose)]
        if not labels:
            continue
        score = (bool(structured_count), len(labels))
        if trigger is _ORG:
            leaders = [label for label in labels if re.fullmatch(r"项目(?:经理部?|管理部|负责人|管理层)", label)]
            crews = [label for label in labels if label.endswith(("组", "执行层")) and not label.endswith("管理组")]
            managers = [label for label in labels if label not in leaders and label not in crews]
            labels = [group for group in (leaders, managers, crews) if group]
        options = {}
        if trigger is _SCHEDULE and source_map:
            durations = {re.sub(r"\s+", "", duration)
                         for block in section.blocks if isinstance(block, ParagraphBlock)
                         and block.content_role == "neutral" and block.source_refs
                         and all(source_map[ref].kind == "tender" for ref in block.source_refs)
                         for duration in _SOURCE_DURATION.findall(block.text)}
            if len(durations) == 1:
                options["stated_duration"] = durations.pop()
        yield kind, score, caption, renderer, labels, options


def section_diagrams(section, source_map=None):
    """Render diagrams supplied by an individual section."""
    for _, _, caption, renderer, labels, options in section_diagram_specs(section, source_map):
        yield caption, renderer(labels, **options)


def select_bid_diagrams(sections, sources):
    best = {}
    outline = []
    for section in sections:
        while outline and outline[-1].level >= section.level:
            outline.pop()
        outline.append(section)
        technical = any(_TECHNICAL.search(parent.title) for parent in outline)
        for kind, score, caption, renderer, labels, options in section_diagram_specs(section, sources):
            rank = (technical, *score)
            if kind not in best or rank > best[kind][0]:
                best[kind] = (rank, section.section_id, caption, renderer, labels, options)
    selected = {}
    for _, section_id, caption, renderer, labels, options in best.values():
        selected.setdefault(section_id, []).append((caption, renderer, labels, options))
    return selected
