"""Company Writing Habits Playbook ("公司写标习惯手册").

Human-first visual configuration + live Word sample (.docx) renderer + automatic AI
compiler so bid managers configure styles with zero code/JSON while the AI harness
receives crisp, unambiguous layout instructions and draft_write block examples.

Precedence invariant (always enforced):
    1. Tender-specified response format / native tables / paste-boxes (ABSOLUTE FIRST)
    2. Enabled company writing habits (only where the tender is silent or "格式自拟")
    3. Default Word typography & guardrail baselines
"""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import re
import sys
from threading import Lock
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .db import Conflict, NotFound
from .uploads import LibraryProblem

PRECEDENCE_RULE_ZH = (
    "【第一导向原则】本次招标文件指定的响应格式、原表、贴图框、摆放方式及章节顺序具有绝对优先权；"
    "以下公司写标习惯卡仅作为招标未限定细节或注明“格式自拟”时的默认编排能力。"
    "任何习惯卡只要与招标文件的具体格式要求冲突，必须无条件以招标文件为准并跳过该习惯。"
)

LAYOUT_BLOCK_CAPABILITIES: tuple[dict[str, str], ...] = (
    {
        "type": "evidence_card",
        "title": "跨页重复表头证明卡片框",
        "summary": "顶部 1–4 行表头跨页自动重复（如 姓名|职务 + 人名|拟任职务），底部合并格连续贴入该人/该业绩全部扫描原件，适合多页人员证照或单业绩卡片。",
    },
    {
        "type": "image_grid",
        "title": "多列并排贴图/粘贴框",
        "summary": "1–3 列并排展示多张扫描件或带标签空白粘贴框（如 2 列并排粘贴法人与授权代表身份证正反面），紧凑排布不拉长页数。",
    },
)

_RAW_DEFAULT_WRITING_HABITS: tuple[dict[str, Any], ...] = (
    {
        "habit_id": "personnel_proof_card",
        "title": "人员证照跨页表头卡",
        "chapter_scope": "人员管理",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 10,
        "trigger_hint": "附拟派人员证书、社保、劳动合同扫描件时，每人用带跨页重复表头的卡片框归集原件。",
        "when_to_skip": "若招标文件格式章已为人员证书提供专用原表或固定粘贴框，或要求将不同证书拆分到独立章节放置，必须优先遵循招标原式，跳过本习惯。",
        "visual_config": {
            "kind": "proof_card",
            "columns": [
                {"label": "姓名", "sample": "王力志", "field_hint": "拟派人员姓名"},
                {"label": "职务", "sample": "项目经理", "field_hint": "本次投标拟任职务"},
            ],
            "repeat_header": True,
            "role_order": ["项目经理（项目负责人）", "技术负责人", "安全负责人", "现场技术员", "资料员"],
            "missing_placeholder": "【待办-P1：补齐该人员近三个月社保证明或劳动合同扫描件】",
            "extra_notes": "表头中的职务须与《项目管理机构组成表》完全一致，严禁沿用历史档案旧岗位；即使项目未预选人选，也应对优选出的核心岗位候选人先挂载本跨页表头证照卡（表下留 P1 核定人选提醒），避免人员章一张扫描件都不挂。",
        },
    },
    {
        "habit_id": "personnel_resume_and_card_pairing",
        "title": "简历表与证照卡一对一紧邻 + 填实已知项",
        "chapter_scope": "人员管理",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 20,
        "trigger_hint": "招标含《主要人员简历表》时，核心岗位每人独立一表、紧跟该人证照卡，并填实已核证号。",
        "when_to_skip": "若招标文件明确将「简历表」与「证书复印件」分设在不同大章且要求分离编排，则保持招标分章，仅沿用“填实已知字段”原则。",
        "visual_config": {
            "kind": "paired_layout",
            "variant": "resume_and_card",
            "pair_detail_and_proof": True,
            "prefill_known_facts": True,
            "extra_notes": "凡公司档案原图或台账已核清的姓名、拟任职务、职称、注册建造师等级/专业、安考证号和已核个人业绩，直接填入对应单元格；未预选人选时先按优选候选预填并紧跟跨页表头证照卡挂原件，仅未知小项在格内留极短编号待办（如【待办-P2-#1】）并在表下注明，绝不把长句待办塞进窄格撑坏表格。",
        },
    },
    {
        "habit_id": "id_card_pair_grid",
        "title": "身份证正反面双列并排粘贴框",
        "chapter_scope": "身份与授权",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 30,
        "trigger_hint": "法定代表人身份证明或授权委托书附身份证复印件，且招标未提供原表粘贴框时，双列并排紧凑展示。",
        "when_to_skip": "若招标文件格式章已自带身份证粘贴框原表或段落内嵌文本框（bid_tender_docx 标有 textbox_frames），或文字明确要求单面独立成页、上下排列等特定摆放方式，必须严格沿用招标原式，跳过本习惯。",
        "visual_config": {
            "kind": "image_grid",
            "columns": 2,
            "min_row_height_cm": 5.2,
            "cells": [
                {"label": "法定代表人身份证正面", "placeholder": "【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】"},
                {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】"},
            ],
            "extra_notes": "有委托代理人时可增设第 2 行左右格，分别粘贴被授权人身份证正面与反面。",
        },
    },
    {
        "habit_id": "performance_showcase",
        "title": "业绩总表 + 独立编号小节成套排布",
        "chapter_scope": "企业业绩",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 40,
        "trigger_hint": "展示企业或项目经理业绩时，先列汇总表，再按“业绩1/业绩2…”独立分节并与单项目表、合同原件成套摆放。",
        "when_to_skip": "若招标文件格式章已规定具体业绩编号方式、禁止分区或提供了合并单表格式，优先严格按招标指定格式编排。",
        "visual_config": {
            "kind": "paired_layout",
            "variant": "performance_showcase",
            "summary_columns": ["序号", "项目名称", "委托人/发包人", "合同金额", "签订/服务时间", "备注"],
            "item_prefix": "业绩",
            "pair_detail_and_proof": True,
            "separate_buckets": True,
            "extra_notes": "资格业绩、商务评分业绩与项目经理业绩清晰分区展示；如招标要求“一项目一表”，严格按「业绩N标题 → 该项目情况表 → 该项目合同/验收/发票原件」成套连续排列；字面精确命中不足满分件数时，按相关度补挂最相近候选至满分件数并在表下留 P1 核对删留提醒。",
        },
    },
    {
        "habit_id": "qualification_subheadings_order",
        "title": "证照分项子标题 + 固定重要度排序",
        "chapter_scope": "证照资质",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 50,
        "trigger_hint": "集中放置营业执照、资质及体系认证原件时，每张主证照独占子标题并按重要度依次排列。",
        "when_to_skip": "若招标文件目录或响应格式章明确规定了各证照的先后次序或独立章号，必须严格按招标次序排布，不可擅自调序。",
        "visual_config": {
            "kind": "ordered_sections",
            "lead_section": "",
            "one_heading_per_item": True,
            "items": [
                {"title": "营业执照", "note": "简注统一社会信用代码与主体名称"},
                {"title": "主营施工/承包资质（防水防腐保温工程专业承包壹级）", "note": "简注等级、证书编号与有效期"},
                {"title": "安全生产许可证", "note": "如库内原件已过期则留 P0 换新待办"},
                {"title": "管理体系三证（质量 ISO9001 → 环境 ISO14001 → 职业健康安全 ISO45001）", "note": "三证各自独立设子标题"},
                {"title": "腐蚀控制及行业专项资质", "note": "按与本标相关性依次附原件"},
                {"title": "开户许可证及其他荣誉证书", "note": "按需附原件"},
            ],
            "extra_notes": "每张主证照单设子标题自动进入目录，便于评委从评审索引直跳；下方仅作客观证照信息简注，不擅自下“满足资格”结论。",
        },
    },
    {
        "habit_id": "credit_section_structure",
        "title": "信誉承诺 + 分网站独立截图小节",
        "chapter_scope": "信誉情况",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 60,
        "trigger_hint": "编制企业信誉章时，先放信用承诺函，再按招标要求的查验网站逐个单设截图子标题。",
        "when_to_skip": "若招标文件仅要求签署单一固定承诺函且明确说明由评审委员会自行查询、无需供应商附截图，则按招标口径执行，不多余增设截图小节。",
        "visual_config": {
            "kind": "ordered_sections",
            "lead_section": "信用承诺函（按招标条款逐条起草，留盖章签字日期位）",
            "one_heading_per_item": True,
            "items": [
                {"title": "“国家企业信用信息公示系统”网站查询截图", "note": "严重违法失信 / 经营异常名录"},
                {"title": "“信用中国”网站查询截图", "note": "失信被执行人 / 重大税收违法失信"},
                {"title": "“中国执行信息公开网”查询截图", "note": "公司及法定代表人失信查询"},
                {"title": "“中国裁判文书网”查询截图", "note": "近三年无行贿犯罪查询"},
                {"title": "“全国建筑市场监管公共服务平台”查询截图", "note": "如招标要求时单列"},
            ],
            "extra_notes": "仅保留本次招标实际要求的查验网站；缺当期截图时在对应子标题下放置清晰红字待办，方便经办直接粘图不漏站。",
        },
    },
    {
        "habit_id": "financial_audit_structure",
        "title": "财务声明 / 赋码查验位 + 完整审计报告",
        "chapter_scope": "财务审计",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 70,
        "trigger_hint": "编制近年财务状况章时，按财务声明、审计赋码查验位、年度审计报告原件及财务部门报表补件位清晰分节。",
        "when_to_skip": "若招标文件提供了固定《财务状况表》原表或另有明确编排次序，优先按招标原表与次序装配。",
        "visual_config": {
            "kind": "ordered_sections",
            "lead_section": "财务状况声明/承诺函（招标要求无破产/资不抵债承诺时前置）",
            "one_heading_per_item": True,
            "items": [
                {"title": "财务审计报告赋码查询截图", "note": "招标要求监管平台查验时单列占位"},
                {"title": "年度财务审计报告原件", "note": "同一年度仅挂最完整版 1 份，不重复挂意见页摘录"},
                {"title": "公司财务部门盖章三张报表（资产负债表/利润表/现金流量表）", "note": "招标另行要求时单列并标 P0 补件"},
            ],
            "extra_notes": "若审计报告缺财务报表附注或事务所执业证，在待办清单 P2 提示经办核补。",
        },
    },
    {
        "habit_id": "review_index_fine_links",
        "title": "评审索引直跳细分证照与人员小节",
        "chapter_scope": "评审索引",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 80,
        "trigger_hint": "填写初步评审/详细评审索引表页码栏时，精准超链到具体三级子节并自动刷新页码。",
        "when_to_skip": "若招标文件已提供官方评审索引表，必须沿用官方原表（不重复自建第二套表），仅在页码槽位应用本精准链接习惯。",
        "visual_config": {
            "kind": "index_links",
            "link_granularity": "subsection",
            "keep_deviation_todo": True,
            "extra_notes": "优先精准链接到具体证照、审计报告或拟派人员简历子节，避免整表笼统指向大章首页；动态生成页码域，不写死静态页码；偏离情况栏留经办复核待办，不擅自代填“无偏离”。",
        },
    },
)

_HABIT_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_ALLOWED_BLOCK_TYPES = frozenset({"evidence_card", "image_grid", "table", "source_table", "group", "evidence", "issued_form"})
_ALLOWED_VISUAL_KINDS = frozenset({"proof_card", "image_grid", "ordered_sections", "paired_layout", "index_links", "custom_rule"})


def compile_visual_config(
    visual_config: dict[str, Any] | None,
    *,
    fallback_guidance: str = "",
    fallback_block_types: list[str] | None = None,
    fallback_example_json: str = "",
) -> tuple[str, list[str], str]:
    """Compile a human-friendly visual_config into AI-ready (guidance, block_types, example_json)."""
    cfg = visual_config if isinstance(visual_config, dict) else {}
    kind = str(cfg.get("kind") or "").strip()

    if kind == "proof_card":
        raw_cols = cfg.get("columns") if isinstance(cfg.get("columns"), list) else []
        cols = [
            {
                "label": str(c.get("label") or "").strip()[:24],
                "sample": str(c.get("sample") or "").strip()[:32],
                "field_hint": str(c.get("field_hint") or "").strip()[:48],
            }
            for c in raw_cols
            if isinstance(c, dict) and str(c.get("label") or "").strip()
        ][:6]
        if not cols:
            cols = [
                {"label": "姓名", "sample": "王力志", "field_hint": "拟派人员姓名"},
                {"label": "职务", "sample": "项目经理", "field_hint": "本次投标拟任职务"},
            ]
        repeat = bool(cfg.get("repeat_header", True))
        role_order = [str(r).strip() for r in (cfg.get("role_order") or []) if str(r).strip()][:12]
        missing_ph = str(cfg.get("missing_placeholder") or "").strip()
        extra = str(cfg.get("extra_notes") or "").strip()

        labels_row = [c["label"] for c in cols]
        placeholder_row = [f"<{c['label']}>" for c in cols]
        sample_row = [c["sample"] or f"<{c['label']}>" for c in cols]
        field_desc = "、".join(
            f"「{c['label']}」（填{c['field_hint'] or c['label']}）" for c in cols
        )
        lines = []
        if role_order:
            lines.append(f"1. 按岗位主次排序：{' → '.join(role_order)}。")
        lines.append(
            f"{len(lines) + 1}. 每人单设子标题，紧接使用 evidence_card 块装配该人全部扫描原件："
            f"header_rows 设为 {json.dumps([labels_row, placeholder_row], ensure_ascii=False)}（对应字段：{field_desc}），"
            f"repeat_header={'true' if repeat else 'false'}，传入该人员的 group_id 或有序 evidence_ids。"
        )
        if missing_ph:
            lines.append(f"{len(lines) + 1}. 若该人员缺少当期社保或合同等原件，可在 card 的 placeholder 或紧邻段落写：{missing_ph}")
        if extra:
            lines.append(f"{len(lines) + 1}. 补充要求：{extra}")
        example = json.dumps(
            {
                "type": "evidence_card",
                "header_rows": [labels_row, sample_row],
                "repeat_header": repeat,
                "group_id": "<人员资料组ID>",
            },
            ensure_ascii=False,
        )
        return "\n".join(lines), ["evidence_card"], example

    if kind == "image_grid":
        cols_n = int(cfg.get("columns") or 2)
        cols_n = max(1, min(3, cols_n))
        try:
            min_h = float(cfg.get("min_row_height_cm") or 5.2)
        except (TypeError, ValueError):
            min_h = 5.2
        min_h = round(max(1.0, min(6.0, min_h)), 1)
        raw_cells = cfg.get("cells") if isinstance(cfg.get("cells"), list) else []
        cells = [
            {
                "label": str(c.get("label") or "").strip()[:40],
                "placeholder": str(c.get("placeholder") or "").strip()[:120],
            }
            for c in raw_cells
            if isinstance(c, dict) and (str(c.get("label") or "").strip() or str(c.get("placeholder") or "").strip())
        ][:12]
        if not cells:
            cells = [
                {"label": "法定代表人身份证正面", "placeholder": "【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】"},
                {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】"},
            ]
        extra = str(cfg.get("extra_notes") or "").strip()
        cell_labels = "、".join(f"「{c['label']}」" for c in cells if c["label"])
        lines = [
            f"1. 仅当招标文件未提供自带粘贴框原表（如未出现在 writing_preflight.required_docx_response_tables）且未限定其他摆放方式时，使用 image_grid 块（columns={cols_n}，min_row_height_cm={min_h}）。",
            f"2. 默认粘贴格配置：{cell_labels}；有扫描件时传入对应 evidence_id/group_id，暂无扫描件时保留 placeholder 红字待办以便经办直接贴图。",
        ]
        if extra:
            lines.append(f"3. 补充要求：{extra}")
        example_cells = [
            {
                **({"label": c["label"]} if c["label"] else {}),
                **({"placeholder": c["placeholder"]} if c["placeholder"] else {}),
            }
            for c in cells
        ]
        example = json.dumps(
            {
                "type": "image_grid",
                "columns": cols_n,
                "min_row_height_cm": min_h,
                "cells": example_cells,
            },
            ensure_ascii=False,
        )
        return "\n".join(lines), ["image_grid"], example

    if kind == "ordered_sections":
        lead = str(cfg.get("lead_section") or "").strip()
        one_h = bool(cfg.get("one_heading_per_item", True))
        raw_items = cfg.get("items") if isinstance(cfg.get("items"), list) else []
        items = [
            {
                "title": str(it.get("title") or "").strip()[:80],
                "note": str(it.get("note") or "").strip()[:120],
            }
            for it in raw_items
            if isinstance(it, dict) and str(it.get("title") or "").strip()
        ][:20]
        extra = str(cfg.get("extra_notes") or "").strip()
        lines = []
        if lead:
            lines.append(f"1. 章节开头前置小节：{lead}。")
        if items:
            order_desc = "\n".join(
                f"   ({i}) {it['title']}" + (f" —— {it['note']}" if it["note"] else "")
                for i, it in enumerate(items, 1)
            )
            heading_rule = "每项独立设二级/三级子标题（自动进入目录，便于评审索引直跳）" if one_h else "按顺序清晰分段列示"
            lines.append(f"{len(lines) + 1}. 招标未限定次序时，{heading_rule}，按以下顺序排列：\n{order_desc}")
        if extra:
            lines.append(f"{len(lines) + 1}. 补充要求：{extra}")
        return ("\n".join(lines) or fallback_guidance), ["group"], ""

    if kind == "paired_layout":
        variant = str(cfg.get("variant") or "performance_showcase")
        extra = str(cfg.get("extra_notes") or "").strip()
        if variant == "resume_and_card":
            pair = bool(cfg.get("pair_detail_and_proof", True))
            prefill = bool(cfg.get("prefill_known_facts", True))
            lines = []
            if pair:
                lines.append("1. 招标要求“每人一表”填报《主要人员简历表》时，为核心岗位分别装配独立简历表（优先复用 source_table），并在每张简历表正下方紧邻挂载该人的 evidence_card 证照卡，避免前堆表、后堆图。")
            else:
                lines.append("1. 为各核心岗位分别装配独立《主要人员简历表》（优先复用 source_table）。")
            if prefill:
                lines.append("2. 严禁整张简历表留空：凡公司档案原图或结构化事实已核清的姓名、拟任职务、职称、建造师等级/专业、安考证号、个人业绩均直接填入对应格，仅未知项留精准红字待办。")
            if extra:
                lines.append(f"{len(lines) + 1}. 补充要求：{extra}")
            return "\n".join(lines), ["source_table", "evidence_card"], ""
        else:
            sum_cols = [str(c).strip() for c in (cfg.get("summary_columns") or []) if str(c).strip()][:10]
            prefix = str(cfg.get("item_prefix") or "业绩").strip()[:12]
            pair = bool(cfg.get("pair_detail_and_proof", True))
            sep = bool(cfg.get("separate_buckets", True))
            lines = []
            if sep:
                lines.append("1. 资格业绩、商务评分业绩与项目经理个人业绩清晰分区展示。")
            if sum_cols:
                lines.append(f"{len(lines) + 1}. 每区先放《业绩汇总表》（招标有原表用 source_table；无原表自建列：{' | '.join(sum_cols)}）。")
            if pair:
                lines.append(
                    f"{len(lines) + 1}. 随后逐项按「{prefix}1」「{prefix}2」…独立设子标题（自动进目录）；"
                    "若招标要求“一项目一表”，严格按「子标题 → 该项目情况表 → 该项目合同/验收/发票原件」连续成套排放，序号严格递增且与汇总表一一对应。"
                )
            else:
                lines.append(f"{len(lines) + 1}. 随后按「{prefix}1」「{prefix}2」…独立设子标题依次附合同与验收原件，序号严格递增。")
            if extra:
                lines.append(f"{len(lines) + 1}. 补充要求：{extra}")
            return "\n".join(lines), ["table", "source_table", "group"], ""

    if kind == "index_links":
        gran = str(cfg.get("link_granularity") or "subsection")
        keep_todo = bool(cfg.get("keep_deviation_todo", True))
        extra = str(cfg.get("extra_notes") or "").strip()
        lines = [
            "1. 评审索引表的「响应文件页码/对应位置」栏统一采用动态链接与页码域：[[link:anchor|小节名]]（第 [[page:anchor]] 页），严禁写死静态页码（如 P76）。",
            (
                "2. 尽量精准指向具体三级子标题的 anchor（如营业执照、防水防腐保温壹级、2025年度财务审计报告、拟派项目经理简历表），而非整表笼统指到大章首页。"
                if gran == "subsection"
                else "2. 清晰链接到对应一级/二级章节书签 anchor。"
            ),
        ]
        if keep_todo:
            lines.append("3. 严格遵守事实边界：不得在偏离列未经确认代填“完全响应/无偏离”，统一留红字待办由经办复核。")
        if extra:
            lines.append(f"{len(lines) + 1}. 补充要求：{extra}")
        return "\n".join(lines), ["source_table", "table"], ""

    # custom_rule or empty visual_config
    extra = str(cfg.get("extra_notes") or "").strip()
    guidance = fallback_guidance or extra
    return guidance, list(fallback_block_types or []), fallback_example_json or ""


def _enrich_builtin_defaults(raw_items: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    out = []
    for raw in raw_items:
        item = dict(raw)
        guidance, blocks, example = compile_visual_config(item.get("visual_config"))
        item["guidance"] = guidance
        item["block_types"] = blocks
        item["example_json"] = example
        out.append(item)
    return out


_COMPILED_DEFAULTS: list[dict[str, Any]] = _enrich_builtin_defaults(_RAW_DEFAULT_WRITING_HABITS)
DEFAULT_WRITING_HABITS: tuple[dict[str, Any], ...] = tuple(_COMPILED_DEFAULTS)
_DEFAULT_BY_ID: dict[str, dict[str, Any]] = {d["habit_id"]: d for d in _COMPILED_DEFAULTS}


def _sanitize_visual_config(raw: Any) -> dict[str, Any]:
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("visual_config 必须为对象")
    kind = str(raw.get("kind") or "").strip()
    if kind and kind not in _ALLOWED_VISUAL_KINDS:
        raise ValueError(f"不支持的样式模板类型：{kind}")
    # Bound serialized payload size safely
    encoded = json.dumps(raw, ensure_ascii=False)
    if len(encoded) > 12000:
        raise ValueError("visual_config 配置内容过长")
    return raw


class WritingHabitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    habit_id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=2, max_length=80)
    chapter_scope: str = Field(default="通用", min_length=1, max_length=40)
    bid_types: list[str] = Field(default_factory=lambda: ["通用"], max_length=8)
    enabled: bool = True
    sort_order: int = Field(default=100, ge=0, le=9999)
    trigger_hint: str = Field(min_length=4, max_length=240)
    when_to_skip: str = Field(default="", max_length=400)
    guidance: str = Field(default="", max_length=2000)
    block_types: list[str] = Field(default_factory=list, max_length=8)
    example_json: str = Field(default="", max_length=1500)
    visual_config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("habit_id")
    @classmethod
    def _validate_habit_id(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not _HABIT_ID_RE.fullmatch(value):
            raise ValueError("habit_id 须为小写字母开头的字母/数字/下划线标识（2-63位）")
        return value

    @field_validator("bid_types")
    @classmethod
    def _clean_bid_types(cls, value: list[str]) -> list[str]:
        cleaned = [v.strip()[:24] for v in (value or []) if isinstance(v, str) and v.strip()]
        return list(dict.fromkeys(cleaned)) or ["通用"]

    @field_validator("block_types")
    @classmethod
    def _clean_block_types(cls, value: list[str]) -> list[str]:
        cleaned = [v.strip() for v in (value or []) if isinstance(v, str) and v.strip() in _ALLOWED_BLOCK_TYPES]
        return list(dict.fromkeys(cleaned))

    @field_validator("example_json")
    @classmethod
    def _validate_example_json(cls, value: str) -> str:
        s = (value or "").strip()
        if not s:
            return ""
        try:
            json.loads(s)
        except Exception as exc:
            raise ValueError("example_json 必须为合法 JSON（或留空）") from exc
        return s

    @field_validator("visual_config")
    @classmethod
    def _validate_visual_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _sanitize_visual_config(value)


class WritingHabitPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=2, max_length=80)
    chapter_scope: str | None = Field(default=None, min_length=1, max_length=40)
    bid_types: list[str] | None = Field(default=None, max_length=8)
    enabled: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=9999)
    trigger_hint: str | None = Field(default=None, min_length=4, max_length=240)
    when_to_skip: str | None = Field(default=None, max_length=400)
    guidance: str | None = Field(default=None, max_length=2000)
    block_types: list[str] | None = Field(default=None, max_length=8)
    example_json: str | None = Field(default=None, max_length=1500)
    visual_config: dict[str, Any] | None = None

    @field_validator("bid_types")
    @classmethod
    def _clean_bid_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [v.strip()[:24] for v in value if isinstance(v, str) and v.strip()]
        return list(dict.fromkeys(cleaned)) or ["通用"]

    @field_validator("block_types")
    @classmethod
    def _clean_block_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [v.strip() for v in value if isinstance(v, str) and v.strip() in _ALLOWED_BLOCK_TYPES]
        return list(dict.fromkeys(cleaned))

    @field_validator("example_json")
    @classmethod
    def _validate_example_json(cls, value: str | None) -> str | None:
        if value is None:
            return None
        s = value.strip()
        if not s:
            return ""
        try:
            json.loads(s)
        except Exception as exc:
            raise ValueError("example_json 必须为合法 JSON（或留空）") from exc
        return s

    @field_validator("visual_config")
    @classmethod
    def _validate_visual_config(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return _sanitize_visual_config(value)


class WritingHabitSampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(default="公司写标习惯样例", min_length=1, max_length=80)
    chapter_scope: str = Field(default="通用", max_length=40)
    trigger_hint: str = Field(default="", max_length=240)
    when_to_skip: str = Field(default="", max_length=400)
    guidance: str = Field(default="", max_length=2000)
    visual_config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("visual_config")
    @classmethod
    def _validate_visual_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _sanitize_visual_config(value)


def _row_to_view(row: dict[str, Any]) -> dict[str, Any]:
    hid = str(row["habit_id"])
    raw_vc = row.get("visual_config")
    vc = dict(raw_vc) if isinstance(raw_vc, dict) and raw_vc else {}
    if not vc and hid in _DEFAULT_BY_ID:
        vc = dict(_DEFAULT_BY_ID[hid]["visual_config"])
    return {
        "habit_id": hid,
        "title": str(row["title"]),
        "chapter_scope": str(row.get("chapter_scope") or "通用"),
        "bid_types": list(row.get("bid_types") or ["通用"]),
        "enabled": bool(row.get("enabled", True)),
        "is_builtin": bool(row.get("is_builtin", False)),
        "sort_order": int(row.get("sort_order", 100)),
        "trigger_hint": str(row.get("trigger_hint") or ""),
        "when_to_skip": str(row.get("when_to_skip") or ""),
        "guidance": str(row.get("guidance") or ""),
        "block_types": list(row.get("block_types") or []),
        "example_json": str(row.get("example_json") or ""),
        "visual_config": vc,
        "updated_at": row["updated_at"].isoformat() if hasattr(row.get("updated_at"), "isoformat") else row.get("updated_at"),
    }


def _frozen_habit_item(row: dict[str, Any]) -> dict[str, Any]:
    """Minimal clean dict stored inside frozen run manifest (AI-facing compiled spec)."""
    vc = row.get("visual_config") if isinstance(row.get("visual_config"), dict) else {}
    guidance = str(row.get("guidance") or "")
    block_types = list(row.get("block_types") or [])
    example_json = str(row.get("example_json") or "")
    if vc.get("kind") and vc.get("kind") != "custom_rule":
        guidance, block_types, example_json = compile_visual_config(
            vc,
            fallback_guidance=guidance,
            fallback_block_types=block_types,
            fallback_example_json=example_json,
        )
    item = {
        "habit_id": str(row["habit_id"]),
        "title": str(row["title"]),
        "chapter_scope": str(row.get("chapter_scope") or "通用"),
        "bid_types": list(row.get("bid_types") or ["通用"]),
        "trigger_hint": str(row.get("trigger_hint") or ""),
        "when_to_skip": str(row.get("when_to_skip") or ""),
        "guidance": guidance,
        "block_types": block_types,
    }
    if example_json:
        item["example_json"] = example_json
    return item


def seed_builtin_writing_habits(connection, *, overwrite_existing: bool = False) -> int:
    """Seed the 8 builtin writing habits with clean human copy & visual_config."""
    count = 0
    for item in _COMPILED_DEFAULTS:
        if overwrite_existing:
            connection.execute(
                """INSERT INTO company_writing_habits
                   (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, guidance, block_types, example_json, visual_config, updated_at)
                   VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
                   ON CONFLICT (habit_id) DO UPDATE SET
                       title = EXCLUDED.title,
                       chapter_scope = EXCLUDED.chapter_scope,
                       bid_types = EXCLUDED.bid_types,
                       enabled = EXCLUDED.enabled,
                       is_builtin = TRUE,
                       sort_order = EXCLUDED.sort_order,
                       trigger_hint = EXCLUDED.trigger_hint,
                       when_to_skip = EXCLUDED.when_to_skip,
                       guidance = EXCLUDED.guidance,
                       block_types = EXCLUDED.block_types,
                       example_json = EXCLUDED.example_json,
                       visual_config = EXCLUDED.visual_config,
                       updated_at = clock_timestamp()""",
                (
                    item["habit_id"], item["title"], item["chapter_scope"], item["bid_types"],
                    item["enabled"], item["sort_order"], item["trigger_hint"], item["when_to_skip"],
                    item["guidance"], item["block_types"], item["example_json"], Jsonb(item["visual_config"]),
                ),
            )
            count += 1
        else:
            res = connection.execute(
                """INSERT INTO company_writing_habits
                   (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, guidance, block_types, example_json, visual_config)
                   VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (habit_id) DO NOTHING""",
                (
                    item["habit_id"], item["title"], item["chapter_scope"], item["bid_types"],
                    item["enabled"], item["sort_order"], item["trigger_hint"], item["when_to_skip"],
                    item["guidance"], item["block_types"], item["example_json"], Jsonb(item["visual_config"]),
                ),
            )
            count += int(res.rowcount or 0)
    return count


def _backfill_empty_builtin_visual_configs(connection) -> None:
    """Upgrade pre-032 builtin rows that still have empty visual_config & technical copy."""
    rows = connection.execute(
        "SELECT habit_id FROM company_writing_habits WHERE is_builtin AND (visual_config IS NULL OR visual_config = '{}'::jsonb)"
    ).fetchall()
    for r in rows:
        default = _DEFAULT_BY_ID.get(str(r["habit_id"]))
        if not default:
            continue
        connection.execute(
            """UPDATE company_writing_habits
                  SET visual_config = %s,
                      trigger_hint = %s,
                      when_to_skip = %s,
                      guidance = %s,
                      block_types = %s,
                      example_json = %s,
                      updated_at = clock_timestamp()
                WHERE habit_id = %s""",
            (
                Jsonb(default["visual_config"]),
                default["trigger_hint"],
                default["when_to_skip"],
                default["guidance"],
                default["block_types"],
                default["example_json"],
                default["habit_id"],
            ),
        )


def list_writing_habits(connection, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    """Return writing habits ordered by sort_order; auto-seeds builtins if empty."""
    total = int(connection.execute("SELECT count(*) AS n FROM company_writing_habits").fetchone()["n"])
    if total == 0:
        seed_builtin_writing_habits(connection, overwrite_existing=False)
    else:
        _backfill_empty_builtin_visual_configs(connection)
    where = "WHERE enabled" if enabled_only else ""
    rows = connection.execute(
        f"SELECT * FROM company_writing_habits {where} ORDER BY sort_order ASC, habit_id ASC"
    ).fetchall()
    return [_row_to_view(r) for r in rows]


def load_frozen_writing_habits(connection) -> list[dict[str, Any]]:
    """Load enabled writing habits for run snapshot freezing; never crashes on legacy/unmigrated DB."""
    try:
        rows = list_writing_habits(connection, enabled_only=True)
    except Exception:
        return [_frozen_habit_item(item) for item in _COMPILED_DEFAULTS if item["enabled"]]
    return [_frozen_habit_item(r) for r in rows]


def get_writing_habit(connection, habit_id: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM company_writing_habits WHERE habit_id = %s", (habit_id,)
    ).fetchone()
    if row is None:
        raise NotFound("未找到对应写标习惯。")
    return _row_to_view(row)


def create_writing_habit(connection, actor_id: str, body: WritingHabitCreate) -> dict[str, Any]:
    habit_id = body.habit_id or f"custom_{uuid4().hex[:10]}"
    existing = connection.execute(
        "SELECT 1 FROM company_writing_habits WHERE habit_id = %s", (habit_id,)
    ).fetchone()
    if existing is not None:
        raise Conflict("已存在相同编号的写标习惯。")
    vc = dict(body.visual_config or {})
    if vc.get("kind") and vc.get("kind") != "custom_rule":
        guidance, block_types, example_json = compile_visual_config(
            vc,
            fallback_guidance=body.guidance,
            fallback_block_types=body.block_types,
            fallback_example_json=body.example_json,
        )
    else:
        if not vc:
            vc = {"kind": "custom_rule", "extra_notes": body.guidance}
        guidance = body.guidance or str(vc.get("extra_notes") or "")
        block_types = body.block_types
        example_json = body.example_json
    if len(guidance.strip()) < 4:
        raise ValueError("请填写具体做法或样式配置。")
    row = connection.execute(
        """INSERT INTO company_writing_habits
           (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
            trigger_hint, when_to_skip, guidance, block_types, example_json, visual_config, updated_by)
           VALUES (%s,%s,%s,%s,%s,FALSE,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (
            habit_id, body.title, body.chapter_scope, body.bid_types, body.enabled,
            body.sort_order, body.trigger_hint, body.when_to_skip, guidance,
            block_types, example_json, Jsonb(vc), actor_id,
        ),
    ).fetchone()
    return _row_to_view(row)


def update_writing_habit(connection, actor_id: str, habit_id: str, body: WritingHabitPatch) -> dict[str, Any]:
    current = connection.execute(
        "SELECT * FROM company_writing_habits WHERE habit_id = %s", (habit_id,)
    ).fetchone()
    if current is None:
        raise NotFound("未找到对应写标习惯。")
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        return _row_to_view(current)

    # Whenever visual_config is updated with a structured visual kind, recompile AI guidance/blocks/example cleanly
    if "visual_config" in updates and isinstance(updates["visual_config"], dict):
        vc = updates["visual_config"]
        if vc.get("kind") and vc.get("kind") != "custom_rule":
            g, b, e = compile_visual_config(
                vc,
                fallback_guidance=str(updates.get("guidance") or current.get("guidance") or ""),
                fallback_block_types=updates.get("block_types") if "block_types" in updates else list(current.get("block_types") or []),
                fallback_example_json=str(updates.get("example_json") or current.get("example_json") or ""),
            )
            updates["guidance"] = g
            updates["block_types"] = b
            updates["example_json"] = e
        updates["visual_config"] = Jsonb(vc)

    cols = []
    params: list[Any] = []
    for key, val in updates.items():
        cols.append(f"{key} = %s")
        params.append(val)
    cols.append("updated_by = %s")
    params.append(actor_id)
    cols.append("updated_at = clock_timestamp()")
    params.append(habit_id)
    row = connection.execute(
        f"UPDATE company_writing_habits SET {', '.join(cols)} WHERE habit_id = %s RETURNING *",
        tuple(params),
    ).fetchone()
    return _row_to_view(row)


def delete_writing_habit(connection, habit_id: str) -> None:
    current = connection.execute(
        "SELECT is_builtin FROM company_writing_habits WHERE habit_id = %s", (habit_id,)
    ).fetchone()
    if current is None:
        raise NotFound("未找到对应写标习惯。")
    if current["is_builtin"]:
        raise LibraryProblem("builtin_habit_cannot_delete")
    connection.execute("DELETE FROM company_writing_habits WHERE habit_id = %s", (habit_id,))


# ---------------------------------------------------------------------------
# Real Word (.docx) Sample Renderer using the exact draft.py production engine
# ---------------------------------------------------------------------------

def _make_demo_scan_png(title: str, subtitle: str, *, size: tuple[int, int] = (960, 1280), accent: tuple[int, int, int] = (180, 62, 42)) -> bytes:
    """Render a clean realistic wireframe scan placeholder image (portrait certificate / landscape ID)."""
    w, h = size
    im = Image.new("RGB", (w, h), (250, 249, 246))
    draw = ImageDraw.Draw(im)
    # Outer & inner certificate frame
    draw.rectangle([28, 28, w - 28, h - 28], outline=(185, 178, 168), width=4)
    draw.rectangle([44, 44, w - 44, h - 44], outline=(215, 210, 202), width=2)
    # Header bar
    draw.rectangle([80, 96, w - 80, 118], fill=accent)
    # Subtle placeholder text lines
    y = 220
    for i in range(6):
        bar_w = int((w - 220) * (0.85 if i % 2 == 0 else 0.65))
        draw.rectangle([110, y, 110 + bar_w, y + 22], fill=(224, 220, 212))
        y += 58
    # Red circular seal mockup bottom-right
    sx, sy, sr = w - 210, h - 210, 74
    draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], outline=(196, 45, 45), width=6)
    draw.ellipse([sx - sr + 14, sy - sr + 14, sx + sr - 14, sy + sr - 14], outline=(196, 45, 45), width=2)
    # Try loading a CJK font if available on host; fall back safely to default bitmap font
    font_lg = None
    font_sm = None
    for cand in (
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    ):
        if Path(cand).is_file():
            try:
                font_lg = ImageFont.truetype(cand, 38)
                font_sm = ImageFont.truetype(cand, 26)
                break
            except Exception:
                pass
    if font_lg is None:
        font_lg = ImageFont.load_default()
        font_sm = ImageFont.load_default()
    draw.text((110, 145), title, fill=(40, 38, 35), font=font_lg)
    draw.text((110, h - 120), subtitle, fill=(120, 114, 106), font=font_sm)
    buf = BytesIO()
    im.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


_SAMPLE_RENDER_LOCK = Lock()


def render_habit_sample_docx(sample: WritingHabitSampleRequest) -> tuple[bytes, str]:
    """Generate a real 1–2 page .docx sample using draft.py so users can inspect exact Word/WPS layout."""
    harness_dir = Path(__file__).resolve().parents[3] / "experiments" / "deepseek_harness"
    if str(harness_dir) not in sys.path:
        sys.path.insert(0, str(harness_dir))
    import draft  # type: ignore
    import knowledge  # type: ignore

    from ..models import DocumentStyle
    from ..rendering import _base_document, _index_bookmark

    cfg = sample.visual_config if isinstance(sample.visual_config, dict) else {}
    kind = str(cfg.get("kind") or "custom_rule")

    demo_images = {
        "demo-cert-1": _make_demo_scan_png("示例扫描件（第 1 页 · 执业资格证书）", "示例样例图 · 正式写标自动替换为公司真实档案原件", size=(960, 1280)),
        "demo-cert-2": _make_demo_scan_png("示例扫描件（第 2 页 · 社保缴费证明）", "跨页示例 · 第 2 页顶部自动重复卡片表头", size=(960, 1280), accent=(58, 108, 158)),
        "demo-id-front": _make_demo_scan_png("身份证正面（示例）", "示例样例图", size=(860, 540), accent=(62, 118, 168)),
        "demo-id-back": _make_demo_scan_png("身份证反面（示例）", "示例样例图", size=(860, 540), accent=(62, 118, 168)),
        "demo-perf-1": _make_demo_scan_png("示例业绩合同扫描件", "示例样例图 · 正式写标自动挂载公司真实合同", size=(960, 1280), accent=(72, 130, 96)),
    }

    class _DemoKnowledge:
        def evidence_image(self, eid: str) -> tuple[bytes, str]:
            return demo_images.get(eid, demo_images["demo-cert-1"]), "image/png"

        def evidence_group(self, gid: str) -> list[dict[str, str]]:
            if gid == "demo-group-perf":
                return [{"evidence_id": "demo-perf-1"}]
            return [{"evidence_id": "demo-cert-1"}, {"evidence_id": "demo-cert-2"}]

    blocks: list[dict[str, Any]] = [
        {"type": "heading", "level": 1, "text": f"写标习惯排版样例：{sample.title}"},
        {"type": "p", "text": "说明：本文件由标书正式排版引擎直接生成，用于直观预览在 Word / WPS 中的真实表格、字体、红黄高亮待办与跨页表头效果。正式写标时，若招标文件已指定原表或摆放方式，将无条件以招标文件为准。"},
    ]

    if kind == "proof_card":
        raw_cols = cfg.get("columns") if isinstance(cfg.get("columns"), list) else []
        cols = [c for c in raw_cols if isinstance(c, dict) and str(c.get("label") or "").strip()][:6]
        if not cols:
            cols = [{"label": "姓名", "sample": "王力志"}, {"label": "职务", "sample": "项目经理"}]
        labels = [str(c["label"]).strip() for c in cols]
        samples = [str(c.get("sample") or f"示例{c['label']}").strip() for c in cols]
        role_order = [str(r).strip() for r in (cfg.get("role_order") or []) if str(r).strip()]
        if role_order:
            blocks.append({"type": "p", "text": f"岗位排布顺序：{' → '.join(role_order)}"})
        blocks.append({"type": "heading", "level": 2, "text": f"{samples[1] if len(samples) > 1 else '拟派人员'}—{samples[0]}"})
        card: dict[str, Any] = {
            "type": "evidence_card",
            "header_rows": [labels, samples],
            "repeat_header": bool(cfg.get("repeat_header", True)),
            "group_id": "demo-group-pers",
        }
        if cfg.get("missing_placeholder"):
            card["placeholder"] = str(cfg["missing_placeholder"])
        blocks.append(card)
    elif kind == "image_grid":
        cols_n = max(1, min(3, int(cfg.get("columns") or 2)))
        try:
            min_h = max(1.0, min(6.0, float(cfg.get("min_row_height_cm") or 5.2)))
        except (TypeError, ValueError):
            min_h = 5.2
        raw_cells = cfg.get("cells") if isinstance(cfg.get("cells"), list) else []
        cells = []
        for idx, c in enumerate(raw_cells[:12]):
            if not isinstance(c, dict):
                continue
            cell_obj: dict[str, Any] = {}
            if c.get("label"):
                cell_obj["label"] = str(c["label"])
            if c.get("placeholder"):
                cell_obj["placeholder"] = str(c["placeholder"])
            elif idx == 0:
                cell_obj["evidence_id"] = "demo-id-front"
            elif idx == 1:
                cell_obj["evidence_id"] = "demo-id-back"
            if cell_obj:
                cells.append(cell_obj)
        if not cells:
            cells = [
                {"label": "法定代表人身份证正面", "placeholder": "【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】"},
                {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】"},
            ]
        blocks.append({"type": "heading", "level": 2, "text": "附：身份证复印件粘贴区（样例）"})
        blocks.append({"type": "image_grid", "columns": cols_n, "min_row_height_cm": min_h, "cells": cells})
    elif kind == "ordered_sections":
        lead = str(cfg.get("lead_section") or "").strip()
        if lead:
            blocks.append({"type": "heading", "level": 2, "text": f"（一）{lead}"})
            blocks.append({"type": "p", "text": "【待办-P2：按本次招标原件口径核签承诺函并加盖单位公章】"})
        items = [it for it in (cfg.get("items") or []) if isinstance(it, dict) and str(it.get("title") or "").strip()]
        offset = 1 if lead else 0
        for idx, it in enumerate(items[:12], 1 + offset):
            blocks.append({"type": "heading", "level": 2, "text": f"{idx}. {it['title']}"})
            note = str(it.get("note") or "").strip()
            blocks.append({"type": "p", "text": note or f"【待办-P1：粘贴或挂载「{it['title']}」原件】"})
    elif kind == "paired_layout":
        variant = str(cfg.get("variant") or "performance_showcase")
        if variant == "resume_and_card":
            blocks.append({"type": "heading", "level": 2, "text": "1. 项目经理—王力志"})
            blocks.append({
                "type": "table",
                "header_rows": 0,
                "rows": [
                    ["姓 名", "王力志", "年 龄", "【待办-P2：核填年龄】", "学 历", "【待办-P2：核填学历】"],
                    ["职 称", "工程师", "拟任职务", "项目经理", "建造师证号", "鲁2372022202270996"],
                    ["安考B证号", "鲁建安B(2023)8019853", "主要工作经历", "【待办-P1：经办核填主要工作经历】", "", ""],
                ],
                "merges": [[2, 3, 2, 5]],
            })
            if cfg.get("pair_detail_and_proof", True):
                blocks.append({
                    "type": "evidence_card",
                    "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]],
                    "repeat_header": True,
                    "group_id": "demo-group-pers",
                })
        else:
            cols_hdr = [str(c).strip() for c in (cfg.get("summary_columns") or []) if str(c).strip()] or [
                "序号", "项目名称", "委托人/发包人", "合同金额", "签订时间", "备注"
            ]
            prefix = str(cfg.get("item_prefix") or "业绩").strip()
            sample_row = ["1", "XX分公司阴极保护整改项目", "国家管网集团XX分公司", "116.21万元", "2025-04", "附合同与验收"]
            row1 = (sample_row + [""] * len(cols_hdr))[:len(cols_hdr)]
            blocks.append({"type": "heading", "level": 2, "text": "（一）近年完成的类似项目汇总表"})
            blocks.append({"type": "table", "header_rows": 1, "rows": [cols_hdr, row1]})
            blocks.append({"type": "heading", "level": 2, "text": f"（二）{prefix}1：XX分公司阴极保护整改项目"})
            if cfg.get("pair_detail_and_proof", True):
                blocks.append({
                    "type": "table",
                    "header_rows": 0,
                    "rows": [
                        ["项目名称", "XX分公司阴极保护整改项目"],
                        ["项目业主名称", "国家管网集团XX分公司"],
                        ["合同价格", "116.21万元"],
                        ["实际服务起止日期", "【待办-P2：核填实际服务起止日期】"],
                    ],
                })
            blocks.append({"type": "evidence", "evidence_id": "demo-perf-1", "caption": f"{prefix}1 合同扫描件（样例）"})
    elif kind == "index_links":
        blocks.append({"type": "heading", "level": 2, "text": "初步评审索引表（动态跳转样例）"})
        dev_val = "【待办-P1：经办逐项核对偏离情况后填写】" if cfg.get("keep_deviation_todo", True) else "响应"
        blocks.append({
            "type": "table",
            "header_rows": 1,
            "rows": [
                ["评审因素", "具体应答偏离情况", "响应文件对应位置与页码"],
                ["营业执照", dev_val, "[[link:demo_lic|（一）营业执照]]（第 [[page:demo_lic]] 页）"],
                ["项目经理资格", dev_val, "[[link:demo_pm|1. 项目经理简历与证照]]（第 [[page:demo_pm]] 页）"],
            ],
        })
        blocks.append({"type": "heading", "level": 2, "text": "（一）营业执照", "anchor": "demo_lic"})
        blocks.append({"type": "p", "text": "（此处为营业执照原件位置）"})
        blocks.append({"type": "heading", "level": 2, "text": "1. 项目经理简历与证照", "anchor": "demo_pm"})
        blocks.append({"type": "p", "text": "（此处为项目经理简历表与证照卡位置）"})
    else:
        if sample.trigger_hint:
            blocks.append({"type": "heading", "level": 2, "text": "适用场景"})
            blocks.append({"type": "p", "text": sample.trigger_hint})
        if sample.when_to_skip:
            blocks.append({"type": "heading", "level": 2, "text": "退让条件（招标文件第一导向）"})
            blocks.append({"type": "p", "text": sample.when_to_skip})
        body_text = sample.guidance or str(cfg.get("extra_notes") or "")
        if body_text:
            blocks.append({"type": "heading", "level": 2, "text": "期望排版与编写要求"})
            for ln in body_text.splitlines():
                if ln.strip():
                    blocks.append({"type": "p", "text": ln.strip()})

    style = DocumentStyle()
    doc = _base_document(
        SimpleNamespace(style=style, project=SimpleNamespace(name=sample.title)),
        f"写标习惯排版样例：{sample.title}",
    )
    with _SAMPLE_RENDER_LOCK:
        orig_k = knowledge._knowledge
        knowledge._knowledge = lambda manifest_path=None: _DemoKnowledge()
        try:
            bm_id = 1
            for blk in blocks:
                draft._check_block(blk)
                p = draft._block(doc, blk, style)
                if blk.get("anchor"):
                    _index_bookmark(p, bm_id, blk["anchor"])
                    bm_id += 1
        finally:
            knowledge._knowledge = orig_k

    out = BytesIO()
    doc.save(out)
    safe_stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", sample.title).strip() or "写标习惯样例"
    return out.getvalue(), f"写标样例-{safe_stem[:40]}.docx"
