"""Company Writing Habits Playbook ("公司写标习惯手册").

Stores configurable, toggleable company bid-writing conventions extracted from real
company bids and exposed to the AI bid-writing harness via a compact Turn-1 capability
index + on-demand pull tool (`bid_writing_playbook`).

Precedence invariant (always enforced):
    1. Tender-specified response format / native tables / paste-boxes (ABSOLUTE FIRST)
    2. Enabled company writing habits (only where the tender is silent or "格式自拟")
    3. Default Word typography & guardrail baselines
"""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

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

DEFAULT_WRITING_HABITS: tuple[dict[str, Any], ...] = (
    {
        "habit_id": "personnel_proof_card",
        "title": "人员证照跨页表头卡",
        "chapter_scope": "人员管理",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 10,
        "trigger_hint": "附拟派人员证书、社保、劳动合同原件时，每人用 3×2 跨页重复表头卡归集原图。",
        "when_to_skip": "若招标文件格式章已为人员证书提供专用原表/固定粘贴框，或明确要求将不同证书拆分到独立章节分别放置，必须优先遵循招标原式，跳过本习惯。",
        "guidance": (
            "1. 按岗位主次排序：项目经理（项目负责人）→ 技术负责人 → 安全负责人 → 现场技术员/资料员。\n"
            "2. 每名拟派人员单设子标题（如「项目经理—王力志」或按招标编号排「1. 项目经理」），紧接使用 evidence_card 块："
            "header_rows 固定为 [[\"姓名\", \"职务\"], [\"<人名>\", \"<本次拟任职务>\"]]，repeat_header=true，传入该人员的 group_id 或有序 evidence_ids。\n"
            "3. 职务务必写本次投标拟任职务（与《项目管理机构组成表》完全一致），严禁沿用历史档案岗位或复制错岗。\n"
            "4. 若某人员缺当期社保或劳动合同原件，可在 card 的 placeholder 补红字待办（或紧跟待办提示）提醒经办补页。"
        ),
        "block_types": ["evidence_card"],
        "example_json": json.dumps(
            {
                "type": "evidence_card",
                "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]],
                "repeat_header": True,
                "group_id": "<人员资料组ID>",
            },
            ensure_ascii=False,
        ),
    },
    {
        "habit_id": "personnel_resume_and_card_pairing",
        "title": "简历表与证照卡一对一紧邻 + 填实已知项",
        "chapter_scope": "人员管理",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 20,
        "trigger_hint": "招标含《主要人员简历表》时，按核心岗位每人独立一表，紧跟该人证照卡，并填实已核信息。",
        "when_to_skip": "若招标文件明确将「简历表」与「证书复印件」分设在不同大章（且要求分离编排），则保持招标分章，仅复用“填实已知字段”原则。",
        "guidance": (
            "1. 招标要求“每人一表”填报《主要人员简历表》时，为项目经理、技术负责人、安全负责人等核心岗位分别生成独立简历表（优先复用 source_table 并在每表下紧邻挂载该人的 evidence_card 证照卡，避免前堆表、后堆图）。\n"
            "2. 严禁整张简历表留空：凡公司档案原图或结构化事实已核清的姓名、拟任职务、职称、注册建造师等级/专业、安全生产考核证号、已核个人业绩，全部直接填入对应单元格。\n"
            "3. 仅对原件未载明的字段（如年龄、毕业院校、学历、完整工作经历）填精准【待办-P1/P2：具体核填项】。"
        ),
        "block_types": ["source_table", "evidence_card"],
        "example_json": "",
    },
    {
        "habit_id": "id_card_pair_grid",
        "title": "身份证正反面双列并排框",
        "chapter_scope": "身份与授权",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 30,
        "trigger_hint": "法定代表人身份证明或授权委托书附身份证复印件，且招标未提供原表粘贴框时，用 2 列并排框紧凑排布。",
        "when_to_skip": "【重点退让】若招标文件格式章已提供自带的身份证粘贴框原表（如 DOCX/PDF 原表，见 writing_preflight.required_docx_response_tables），或文字明确要求单面独立成页、上下排列、居中签章等特定摆放方式，必须严格沿用招标原表/规定，禁止用 image_grid 替代。",
        "guidance": (
            "1. 仅当招标文件在法定代表人身份证明或授权委托书下只写了“附：身份证复印件”而未给固定表格时使用 image_grid（columns=2）。\n"
            "2. 单人（仅法定代表人）时：左格「法定代表人身份证正面」、右格「法定代表人身份证反面」。\n"
            "3. 双人（法人 + 委托代理人）时：左列放法人身份证正反面、右列放被授权人身份证正反面（或 2 行 × 2 列：第 1 行法人正/反、第 2 行代理人正/反）。\n"
            "4. 暂无扫描件时在各格写 placeholder 红字待办并保留 5cm 空白粘贴高度，方便经办直接拖图盖章。"
        ),
        "block_types": ["image_grid"],
        "example_json": json.dumps(
            {
                "type": "image_grid",
                "columns": 2,
                "min_row_height_cm": 5.2,
                "cells": [
                    {"label": "法定代表人身份证正面", "placeholder": "【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】"},
                    {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】"},
                ],
            },
            ensure_ascii=False,
        ),
    },
    {
        "habit_id": "performance_showcase",
        "title": "业绩总表 + 独立编号小节成套排布",
        "chapter_scope": "企业业绩",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 40,
        "trigger_hint": "展示企业或项目经理业绩时，先列汇总表，再按“业绩1/业绩2…”独立设子标题并与单项目表、合同原件成套排放。",
        "when_to_skip": "若招标文件格式章已规定具体业绩编号方式、禁止拆分组别或提供了合并单表格式，优先严格按招标指定格式编排。",
        "guidance": (
            "1. 资格业绩、商务评分业绩与项目经理个人业绩清晰分区展示（若招标允许共用且未要求分列，则在汇总表备注清晰对应）。\n"
            "2. 每区先放《业绩汇总表》（招标有原表用 source_table；无原表自建标准列：序号 | 项目名称 | 委托人/发包人 | 合同金额 | 签订/服务时间 | 备注）。\n"
            "3. 随后逐项设独立子标题（如「业绩1：<项目简称>」或「业绩1」），自动进入目录便于评委定位；如招标要求“一项目一表”，严格按「子标题 → 该项目情况表 → 该项目合同/中标/验收/发票原件」连续成套排布，序号严格递增且与汇总表一一对应。"
        ),
        "block_types": ["table", "source_table", "group"],
        "example_json": "",
    },
    {
        "habit_id": "qualification_subheadings_order",
        "title": "证照分项子标题 + 固定重要度排序",
        "chapter_scope": "证照资质",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 50,
        "trigger_hint": "集中放置营业执照、资质及体系认证原件时，每张主证照单设子标题并按公司习惯顺序排列。",
        "when_to_skip": "若招标文件目录或响应格式章明确规定了各证照的先后次序、独立章号或合并放置规则，必须严格按招标次序排布，不可擅自调序。",
        "guidance": (
            "1. 严禁把十几张证照堆在一段里裸贴图；每张核心证照单设二级/三级子标题（自动进入目录，且便于评审索引表精准跳转）。\n"
            "2. 招标未指定先后次序时，按以下固定重要度排序：\n"
            "   ① 营业执照 → ② 主营施工/承包资质（如防水防腐保温工程专业承包壹级） → ③ 安全生产许可证 → "
            "④ 管理体系三证（质量 ISO9001 → 环境 ISO14001 → 职业健康安全 ISO45001） → ⑤ 腐蚀控制/行业专项资质 → ⑥ 开户许可证及其他荣誉证书。\n"
            "3. 每张证照下方一行简注证书载明的名称、编号与有效期（纯客观陈述，不写“满足资格”结论）；库内原件已过期时在对应小节标 P0 待补换新。"
        ),
        "block_types": ["group"],
        "example_json": "",
    },
    {
        "habit_id": "credit_section_structure",
        "title": "信誉承诺 + 分网站独立截图小节",
        "chapter_scope": "信誉情况",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 60,
        "trigger_hint": "编制企业信誉/信用章节时，先列信用承诺函，再按招标要求的查验网站逐个单设截图子标题。",
        "when_to_skip": "若招标文件仅要求签署单一固定承诺函且明确声明由评审委员会自行查询、无需供应商附截图，则按招标口径执行，勿多余增设截图小节。",
        "guidance": (
            "1. 信誉章节清晰分为两部分：①《信用/信誉承诺函》（严格按招标原件条款逐条起草，落款留盖章签字日期位，不擅自断言当期信用无不良记录）；"
            "② 分网站独立截图子节。\n"
            "2. 按招标要求查验的网站逐一单列子标题（如「（一）“国家企业信用信息公示系统”网站查询截图」「（二）“信用中国”网站查询截图」"
            "「（三）“中国执行信息公开网”查询截图」「（四）“中国裁判文书网”查询截图」「（五）“全国建筑市场监管公共服务平台”查询截图」）。\n"
            "3. 缺当期截图时在每个子标题下放置清晰红字待办（写明具体网站、查询栏目与时间窗），经办直接往各标题下贴图即可，绝不漏站。"
        ),
        "block_types": [],
        "example_json": "",
    },
    {
        "habit_id": "financial_audit_structure",
        "title": "财务声明 / 赋码查验位 + 完整审计报告",
        "chapter_scope": "财务审计",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 70,
        "trigger_hint": "编制近年财务状况章时，按「财务状况声明 → 审计报告赋码查验位（如需）→ 年度审计报告原件 → 财务报表补件位（如需）」分节。",
        "when_to_skip": "若招标文件提供了固定《财务状况表》原表或另有明确编排次序，优先按招标原表与次序装配。",
        "guidance": (
            "1. 若招标要求“未处于责令停业/破产清算/资不抵债”等财务声明，前置《财务状况声明/承诺函》子节。\n"
            "2. 若招标要求审计报告可在财政部注册会计师行业统一监管平台赋码查验，单设「财务审计报告赋码查询截图」子节（缺图留 P2 待补位）。\n"
            "3. 按年度完整挂载库内最新有效财务审计报告原件（同一年度仅挂最完整版 1 份，不重复挂载意见页摘录）；"
            "若招标另要求公司财务部门盖章的三张报表或审计报告缺附注/事务所执业证，单列子节并标明对应 P0/P2 待办。"
        ),
        "block_types": ["group"],
        "example_json": "",
    },
    {
        "habit_id": "review_index_fine_links",
        "title": "评审索引直跳细分证照与人员小节",
        "chapter_scope": "评审索引",
        "bid_types": ["通用"],
        "enabled": True,
        "is_builtin": True,
        "sort_order": 80,
        "trigger_hint": "填写初步评审/详细评审索引表页码栏时，尽量精准超链到具体三级子节（如营业执照、具体资质、项目经理简历表）。",
        "when_to_skip": "若招标文件已提供官方评审索引表，优先用 source_table 沿用原表结构（不重复自建第二套表），仅在页码槽位应用本精准链接习惯。",
        "guidance": (
            "1. 评审索引表的「响应文件页码/对应位置」栏统一采用动态链接与页码域：[[link:anchor|具体小节名]]（第 [[page:anchor]] 页），禁止写死静态页码（如 P76）。\n"
            "2. 尽量指向具体三级子标题的 anchor（例如「营业执照」「防水防腐保温壹级」「2025年度财务审计报告」「拟派项目经理简历表」），"
            "减少评委翻页查找成本，避免整张表全部笼统指向大章首页。\n"
            "3. 严格遵守事实边界：不得在“偏离情况”栏未经确认代填“完全响应/无偏离”，留红字待办由经办复核定稿。"
        ),
        "block_types": ["source_table", "table"],
        "example_json": "",
    },
)

_HABIT_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_ALLOWED_BLOCK_TYPES = frozenset({"evidence_card", "image_grid", "table", "source_table", "group", "evidence", "issued_form"})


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
    guidance: str = Field(min_length=6, max_length=2000)
    block_types: list[str] = Field(default_factory=list, max_length=8)
    example_json: str = Field(default="", max_length=1500)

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


class WritingHabitPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=2, max_length=80)
    chapter_scope: str | None = Field(default=None, min_length=1, max_length=40)
    bid_types: list[str] | None = Field(default=None, max_length=8)
    enabled: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=9999)
    trigger_hint: str | None = Field(default=None, min_length=4, max_length=240)
    when_to_skip: str | None = Field(default=None, max_length=400)
    guidance: str | None = Field(default=None, min_length=6, max_length=2000)
    block_types: list[str] | None = Field(default=None, max_length=8)
    example_json: str | None = Field(default=None, max_length=1500)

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


def _row_to_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "habit_id": str(row["habit_id"]),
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
        "updated_at": row["updated_at"].isoformat() if hasattr(row.get("updated_at"), "isoformat") else row.get("updated_at"),
    }


def _frozen_habit_item(row: dict[str, Any]) -> dict[str, Any]:
    """Minimal clean dict stored inside frozen run manifest (no user_id/timestamps)."""
    item = {
        "habit_id": str(row["habit_id"]),
        "title": str(row["title"]),
        "chapter_scope": str(row.get("chapter_scope") or "通用"),
        "bid_types": list(row.get("bid_types") or ["通用"]),
        "trigger_hint": str(row.get("trigger_hint") or ""),
        "when_to_skip": str(row.get("when_to_skip") or ""),
        "guidance": str(row.get("guidance") or ""),
        "block_types": list(row.get("block_types") or []),
    }
    if row.get("example_json"):
        item["example_json"] = str(row["example_json"])
    return item


def seed_builtin_writing_habits(connection, *, overwrite_existing: bool = False) -> int:
    """Seed the 8 builtin writing habits. When overwrite_existing=False, only inserts missing builtins."""
    count = 0
    for item in DEFAULT_WRITING_HABITS:
        if overwrite_existing:
            connection.execute(
                """INSERT INTO company_writing_habits
                   (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, guidance, block_types, example_json, updated_at)
                   VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s,%s,clock_timestamp())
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
                       updated_at = clock_timestamp()""",
                (
                    item["habit_id"], item["title"], item["chapter_scope"], item["bid_types"],
                    item["enabled"], item["sort_order"], item["trigger_hint"], item["when_to_skip"],
                    item["guidance"], item["block_types"], item["example_json"],
                ),
            )
            count += 1
        else:
            res = connection.execute(
                """INSERT INTO company_writing_habits
                   (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, guidance, block_types, example_json)
                   VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (habit_id) DO NOTHING""",
                (
                    item["habit_id"], item["title"], item["chapter_scope"], item["bid_types"],
                    item["enabled"], item["sort_order"], item["trigger_hint"], item["when_to_skip"],
                    item["guidance"], item["block_types"], item["example_json"],
                ),
            )
            count += int(res.rowcount or 0)
    return count


def list_writing_habits(connection, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    """Return writing habits ordered by sort_order; auto-seeds builtins if table is brand new & empty."""
    total = int(connection.execute("SELECT count(*) AS n FROM company_writing_habits").fetchone()["n"])
    if total == 0:
        seed_builtin_writing_habits(connection, overwrite_existing=False)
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
        return [_frozen_habit_item(item) for item in DEFAULT_WRITING_HABITS if item["enabled"]]
    return [_frozen_habit_item(r) for r in rows]


def create_writing_habit(connection, actor_id: str, body: WritingHabitCreate) -> dict[str, Any]:
    habit_id = body.habit_id or f"custom_{uuid4().hex[:10]}"
    existing = connection.execute(
        "SELECT 1 FROM company_writing_habits WHERE habit_id = %s", (habit_id,)
    ).fetchone()
    if existing is not None:
        raise Conflict("已存在相同编号的写标习惯。")
    row = connection.execute(
        """INSERT INTO company_writing_habits
           (habit_id, title, chapter_scope, bid_types, enabled, is_builtin, sort_order,
            trigger_hint, when_to_skip, guidance, block_types, example_json, updated_by)
           VALUES (%s,%s,%s,%s,%s,FALSE,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (
            habit_id, body.title, body.chapter_scope, body.bid_types, body.enabled,
            body.sort_order, body.trigger_hint, body.when_to_skip, body.guidance,
            body.block_types, body.example_json, actor_id,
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
