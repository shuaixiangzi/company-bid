"""Company Standard Letter / Commitment Templates library.

Provides a lightweight, admin-editable repository of standard formal commitment
letters and declarations (e.g. 保密承诺书, 项目经理无在建承诺书, 不拖欠农民工工资承诺书,
企业信誉承诺函, 财务状况声明, 廉洁承诺书, 真实性承诺书, 质量与售后服务承诺书).

Precedence iron rule:
  Tender-provided response format ALWAYS wins over company templates.
  These templates are ONLY exposed as an optional index to the drafting LLM for
  items where the tender specifies "格式自拟" or omits a prescribed template, and
  the LLM must still verify and merge every tender-specific clause/timeframe.
"""

from __future__ import annotations

from io import BytesIO
import re
from typing import Any
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .uploads import LibraryProblem

LETTER_PRECEDENCE_RULE_ZH = (
    "【第一导向铁律】凡本次招标文件已给出原格式的承诺书、声明或函件，必须无条件沿用招标原式，"
    "严禁使用公司模板库覆盖；仅在招标要求提交相关承诺/声明但未给格式或注明“格式自拟”时，"
    "按需选用下方模板作底稿，并逐条核补本次招标特有的年限、主体及专项条款，绝不盲目照抄。"
)

LETTER_CATEGORIES: tuple[str, ...] = (
    "保密与廉洁",
    "人员与在建",
    "劳务与工资",
    "信誉与合规",
    "财务与资质",
    "质量与服务",
    "通用声明",
)

STANDARD_PLACEHOLDERS: tuple[dict[str, str], ...] = (
    {"token": "{{采购人名称}}", "label": "采购人/招标人全称"},
    {"token": "{{项目名称}}", "label": "本次招标项目名称"},
    {"token": "{{项目编号}}", "label": "本次招标/采购编号"},
    {"token": "{{响应人名称}}", "label": "我公司全称"},
    {"token": "{{法定代表人}}", "label": "法定代表人姓名"},
    {"token": "{{项目经理姓名}}", "label": "拟派项目经理姓名"},
    {"token": "{{证书编号}}", "label": "项目经理注册证号/资格证号"},
    {"token": "{{质保期}}", "label": "招标/合同约定的质保或保修期限"},
)

DEFAULT_SIGNOFF_LINES: tuple[str, ...] = (
    "响应人（盖章）：{{响应人名称}}",
    "法定代表人或其委托代理人（签字）：",
    "____年__月__日",
)

_SKIP_DEFAULT = (
    "若本次招标文件已给出本承诺书/声明的固定格式或官方原段，必须无条件沿用招标原式，跳过本模板。"
)

DEFAULT_LETTER_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "template_id": "confidentiality_commitment",
        "title": "保密承诺书",
        "category": "保密与廉洁",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 10,
        "trigger_hint": "招标要求提交保密承诺书且未提供固定格式（或注明格式自拟）时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "鉴于{{项目名称}}（项目编号：{{项目编号}}）采购过程中，涉及贵公司的商业或技术秘密，"
            "为保证秘密不致外泄，我方做出以下保密承诺：\n"
            "1．此所述及的保密信息是指我方在响应及后续履约过程中直接或间接获得的所有商业或技术信息（包括口头、书面信息及电子资料）。\n"
            "2．我方获得的保密信息只用于本次采购及项目履约工作，绝不用于其他用途。\n"
            "3．我方将对从贵公司处得到的信息进行严格保密管理，采取有效措施防止信息的全部或任一部分泄露给第三方。\n"
            "4．我方采取严格措施防止与本次工作无关的我方人员接触保密信息，如因我方原因发生泄密，我方愿依法承担相应责任。\n"
            "5．我方对内部因工作原因接触到保密信息的人员进行保密教育与管理，防止泄露信息。\n"
            "6．如我方有幸成交，此承诺书将持续生效。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "若招标文件对保密期限（如合同终止后 X 年）或涉密载体销毁有额外要求，须按原文补入条款。",
    },
    {
        "template_id": "pm_no_ongoing_projects",
        "title": "项目经理及主要人员无在建项目承诺书",
        "category": "人员与在建",
        "bid_types": ["工程施工", "服务类", "通用"],
        "enabled": True,
        "sort_order": 20,
        "trigger_hint": "招标要求承诺拟派项目经理（或技术负责人、安全负责人）未在其他在建项目任职且未提供固定格式时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方参加{{项目名称}}（项目编号：{{项目编号}}）的响应，现就拟派项目经理（项目负责人）无在建项目情况郑重承诺如下：\n"
            "1．我方拟派{{项目经理姓名}}（执业/资格证书编号：{{证书编号}}）担任本项目项目经理。截至本承诺书出具之日，"
            "该人员现阶段未在其他在施建设工程项目中担任项目经理（项目负责人）。\n"
            "2．如我方成交，在项目实施至竣工验收完成前，未经贵公司书面同意，我方不擅自更换项目经理，不兼任其他在建工程项目经理职务。\n"
            "3．我方保证上述承诺内容真实、准确。若存在虚假承诺，自愿接受采购人按采购文件及有关规定作出的处理，并承担相应责任。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "若招标要求同时承诺技术负责人、安全负责人无在建，或要求附身份证号/本人签字栏，须按招标原文一并补全；项目经理未定稿时留红黄待办。",
    },
    {
        "template_id": "no_wage_arrears",
        "title": "不拖欠参建施工人员工资（报酬）承诺书",
        "category": "劳务与工资",
        "bid_types": ["工程施工", "服务类", "通用"],
        "enabled": True,
        "sort_order": 30,
        "trigger_hint": "招标要求承诺不拖欠农民工或参建施工人员工资（报酬）且格式自拟时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方如成为{{项目名称}}（项目编号：{{项目编号}}）的成交人，愿严格遵守《保障农民工工资支付条例》及相关法律法规，郑重承诺如下：\n"
            "1．我方依法与参建施工人员签订劳动合同，实行现场用工实名制管理，按时足额发放参建施工人员的月工资或劳动报酬，绝不克扣、拖欠。\n"
            "2．我方严格按照合同约定及当地主管部门要求落实农民工工资支付保障措施，确保工资发放可查、可追溯，并主动配合贵公司监督检查。\n"
            "3．如因我方原因发生拖欠参建施工人员工资情形并给贵公司造成不良影响或损失的，我方无条件及时妥善处置并承担由此产生的全部责任。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "若招标文件写明了具体的农民工工资专户比例、保证金要求或违约条款，须按原文核对补入，不擅自加码未约定比例。",
    },
    {
        "template_id": "credit_no_violation",
        "title": "企业信誉及无重大违法违规承诺函",
        "category": "信誉与合规",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 40,
        "trigger_hint": "招标要求提供企业信誉良好、无重大质量安全环境事故或未被列入失信黑名单承诺函且格式自拟时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方参加{{项目名称}}（项目编号：{{项目编号}}）的响应，现就本企业信誉及合规情况郑重承诺如下：\n"
            "1．我方未被“国家企业信用信息公示系统”列入严重违法失信企业名单，未被“信用中国”网站列入失信被执行人名单。\n"
            "2．在采购文件规定的核查期限内，我方及法定代表人经“中国裁判文书网”查询无行贿犯罪记录。\n"
            "3．在采购文件规定的核查期限内，我方未发生重大质量、安全、环境事故并因此受到行政主管部门处罚。\n"
            "4．我方未被采购人及其上级集团暂停响应资格或取消供应商资格。\n"
            "5．我方承诺上述声明真实有效，如有不实愿承担相应法律责任。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "务必把第 2、3 条中的“采购文件规定的核查期限”替换为本次招标原文载明的具体起止日期（如 2023 年 1 月 1 日至响应截止日），并逐项对齐招标指定的查询网站与特殊黑名单口径；缺少当期网站查询凭证时在待办 P2 提醒核签。",
    },
    {
        "template_id": "financial_standing_declaration",
        "title": "财务状况良好声明",
        "category": "财务与资质",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 50,
        "trigger_hint": "招标要求声明未被责令停产停业、未进入清算/破产程序且未提供固定声明格式时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "关于{{项目名称}}（项目编号：{{项目编号}}），我方现就企业财务与经营状况郑重声明如下：\n"
            "我方未被责令停产停业、暂扣或者吊销许可证、暂扣或者吊销营业执照；未进入清算程序，未被宣告破产，"
            "不存在其他丧失履约能力的情形；财务状况良好，相关年度审计报告及财务报表附后。\n"
            "特此声明！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "按本次招标财务要求核对审计报告年度（如 2024/2025 年度）与是否须附财务报表盖章件，不虚构未收录的审计年份。",
    },
    {
        "template_id": "integrity_anti_bribery",
        "title": "廉洁诚信与无关联关系承诺书",
        "category": "保密与廉洁",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 60,
        "trigger_hint": "招标要求提供廉洁自律、无围标串标、无控股/管理关联关系及遵守供应商失信管理承诺且格式自拟时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方参加{{项目名称}}（项目编号：{{项目编号}}）采购活动，现郑重承诺如下：\n"
            "1．我方严格遵守国家招投标及反商业贿赂相关法律法规，诚实守信，绝不向采购人、采购代理机构及评审人员行贿或输送任何不正当利益。\n"
            "2．我方不存在与采购人存在利害关系可能影响采购公正性的情形，不存在单位负责人为同一人或存在控股、管理关系的不同单位同时参加本项目同一标段响应的情形。\n"
            "3．我方绝不参与围标、串标、出借资质、恶意低价竞标等扰乱市场秩序的行为。\n"
            "4．如在评审、公示期至合同签订前发生采购人失信行为管理规定所列失信行为的，我方自愿承担相应后果。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "若招标文件写明了具体的集团制度名称（如《国家管网集团失信行为管理规定》）或亲属任职回避要求，须按原文精确补入。",
    },
    {
        "template_id": "bid_authenticity_commitment",
        "title": "投标文件及资料真实性承诺书",
        "category": "信誉与合规",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 70,
        "trigger_hint": "招标要求单独出具投标文件、资质、业绩、人员证明资料真实有效及不转包不违法分包承诺且格式自拟时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方参加{{项目名称}}（项目编号：{{项目编号}}）的响应，现就提交材料的真实性及合规履约郑重承诺如下：\n"
            "1．我方在响应文件中提交的企业资质、财务资料、类似项目业绩、拟派人员证书及社保等全部资料均真实、合法、有效，绝无伪造、篡改或隐瞒。\n"
            "2．如我方成交，将严格依照响应文件及合同约定独立组织实施，绝不挂靠、不转包、不违法分包。\n"
            "3．我方愿意配合采购人及评审委员会对上述资料进行核查；若查实存在弄虚作假情形，我方自愿放弃成交资格并承担相应法律责任。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "若招标同时要求承诺开具合规增值税专用发票或配合原件备查，可按原文增补对应条款。",
    },
    {
        "template_id": "quality_and_service_commitment",
        "title": "质量保证与售后服务承诺书",
        "category": "质量与服务",
        "bid_types": ["工程施工", "服务类", "货物类", "通用"],
        "enabled": True,
        "sort_order": 80,
        "trigger_hint": "招标要求提供质量保证、工期保障或售后服务承诺书且未提供固定格式时选用。",
        "when_to_skip": _SKIP_DEFAULT,
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "关于{{项目名称}}（项目编号：{{项目编号}}），我方严格响应采购文件及合同条款要求，现就质量保证与售后服务郑重承诺如下：\n"
            "1．质量标准：严格执行国家、行业现行技术规范及采购文件约定的质量标准，确保工程/服务成果一次验收合格，过程检测记录与竣工资料完整、真实、可追溯。\n"
            "2．人员与设备保障：严格按响应文件配置项目负责人及专业技术团队，投入经校验合格并在有效期内的施工与检测仪器设备，确保按期保质完成全部工作内容。\n"
            "3．质保与整改服务：在采购文件及合同约定的质量保证期（{{质保期}}）内，凡因我方施工、检测或服务质量原因造成的缺陷或不符合项，我方无条件免费整改、复核并完善至验收合格。\n"
            "4．沟通与配合：项目实施及质保期间指定专人对接贵公司需求，积极配合现场检查、隐患复核、资料归档与验收移交工作。\n"
            "特此承诺！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "严禁擅自虚构招标原文未约定的“1小时响应/24小时到场/终身免费”等超口径承诺；{{质保期}}必须按本次招标或合同原文填入（原文未明确时留【待办-P1】）。",
    },
    {
        "template_id": "non_consortium_declaration",
        "title": "独立投标（非联合体）声明",
        "category": "通用声明",
        "bid_types": ["通用"],
        "enabled": True,
        "sort_order": 90,
        "trigger_hint": "招标明确要求提交书面非联合体声明（而非仅在联合体协议书章写不适用）且未提供格式时选用。",
        "when_to_skip": "若招标已有《联合体协议书》固定章节且不接受联合体时仅需标注“本项目不适用”，无需额外套用本声明。",
        "salutation": "致：{{采购人名称}}",
        "body_text": (
            "我方参加{{项目名称}}（项目编号：{{项目编号}}）采购项目，现郑重声明：\n"
            "我方系中华人民共和国境内合法注册的独立法人单位，本次响应由我方独立参加，不组成任何形式的联合体，独立承担本项目采购文件及合同约定的全部权利与义务。\n"
            "特此声明！"
        ),
        "signoff_lines": list(DEFAULT_SIGNOFF_LINES),
        "adapt_notes": "仅当招标明确要求单独提交独立法人/非联合体声明时使用。",
    },
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")


def _clean_str_list(values: list[str] | None, *, default: list[str], max_items: int = 10, max_len: int = 80) -> list[str]:
    out: list[str] = []
    for v in values or ():
        s = str(v or "").strip()
        if s and s not in out:
            out.append(s[:max_len])
        if len(out) >= max_items:
            break
    return out or list(default)


class LetterTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=80)
    category: str = Field(default="通用声明", min_length=1, max_length=40)
    bid_types: list[str] = Field(default_factory=lambda: ["通用"])
    enabled: bool = True
    sort_order: int = Field(default=100, ge=0, le=9999)
    trigger_hint: str = Field(min_length=1, max_length=240)
    when_to_skip: str = Field(default=_SKIP_DEFAULT, max_length=400)
    salutation: str = Field(default="致：{{采购人名称}}", max_length=160)
    body_text: str = Field(min_length=10, max_length=6000)
    signoff_lines: list[str] = Field(default_factory=lambda: list(DEFAULT_SIGNOFF_LINES))
    adapt_notes: str = Field(default="", max_length=600)

    @field_validator("template_id")
    @classmethod
    def _validate_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        v = value.strip().lower()
        if not v:
            return None
        if not _ID_RE.fullmatch(v):
            raise ValueError("template_id 仅支持小写字母、数字、下划线或连字符（2-63位）")
        return v


class LetterTemplatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=80)
    category: str | None = Field(default=None, min_length=1, max_length=40)
    bid_types: list[str] | None = None
    enabled: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=9999)
    trigger_hint: str | None = Field(default=None, min_length=1, max_length=240)
    when_to_skip: str | None = Field(default=None, max_length=400)
    salutation: str | None = Field(default=None, max_length=160)
    body_text: str | None = Field(default=None, min_length=10, max_length=6000)
    signoff_lines: list[str] | None = None
    adapt_notes: str | None = Field(default=None, max_length=600)


class LetterTemplateSampleRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(default="承诺书样稿", max_length=80)
    salutation: str = Field(default="致：{{采购人名称}}", max_length=160)
    body_text: str = Field(default="", max_length=6000)
    signoff_lines: list[str] = Field(default_factory=lambda: list(DEFAULT_SIGNOFF_LINES))
    company_name: str = Field(default="青岛雅合科技发展有限公司", max_length=120)


def _row_to_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "template_id": row["template_id"],
        "title": row["title"],
        "category": row["category"],
        "bid_types": list(row.get("bid_types") or ["通用"]),
        "enabled": bool(row["enabled"]),
        "is_builtin": bool(row["is_builtin"]),
        "sort_order": int(row["sort_order"]),
        "trigger_hint": row["trigger_hint"],
        "when_to_skip": row.get("when_to_skip") or "",
        "salutation": row.get("salutation") or "",
        "body_text": row["body_text"],
        "signoff_lines": list(row.get("signoff_lines") or DEFAULT_SIGNOFF_LINES),
        "adapt_notes": row.get("adapt_notes") or "",
        "updated_by": row.get("updated_by"),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }


def _frozen_template_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "template_id": item["template_id"],
        "title": item["title"],
        "category": item.get("category", "通用声明"),
        "bid_types": list(item.get("bid_types") or ["通用"]),
        "trigger_hint": item["trigger_hint"],
        "when_to_skip": item.get("when_to_skip") or _SKIP_DEFAULT,
        "salutation": item.get("salutation") or "",
        "body_text": item["body_text"],
        "signoff_lines": list(item.get("signoff_lines") or DEFAULT_SIGNOFF_LINES),
        "adapt_notes": item.get("adapt_notes") or "",
    }


def seed_builtin_letter_templates(connection, *, overwrite_existing: bool = False) -> int:
    inserted = 0
    for item in DEFAULT_LETTER_TEMPLATES:
        if overwrite_existing:
            connection.execute(
                """INSERT INTO company_letter_templates
                   (template_id, title, category, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, salutation, body_text, signoff_lines, adapt_notes)
                   VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (template_id) DO UPDATE SET
                       title = EXCLUDED.title,
                       category = EXCLUDED.category,
                       bid_types = EXCLUDED.bid_types,
                       enabled = EXCLUDED.enabled,
                       is_builtin = TRUE,
                       sort_order = EXCLUDED.sort_order,
                       trigger_hint = EXCLUDED.trigger_hint,
                       when_to_skip = EXCLUDED.when_to_skip,
                       salutation = EXCLUDED.salutation,
                       body_text = EXCLUDED.body_text,
                       signoff_lines = EXCLUDED.signoff_lines,
                       adapt_notes = EXCLUDED.adapt_notes,
                       updated_at = clock_timestamp()""",
                (
                    item["template_id"], item["title"], item["category"], list(item["bid_types"]),
                    bool(item["enabled"]), int(item["sort_order"]), item["trigger_hint"],
                    item["when_to_skip"], item["salutation"], item["body_text"],
                    list(item["signoff_lines"]), item["adapt_notes"],
                ),
            )
            inserted += 1
        else:
            cur = connection.execute(
                """INSERT INTO company_letter_templates
                   (template_id, title, category, bid_types, enabled, is_builtin, sort_order,
                    trigger_hint, when_to_skip, salutation, body_text, signoff_lines, adapt_notes)
                   VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (template_id) DO NOTHING""",
                (
                    item["template_id"], item["title"], item["category"], list(item["bid_types"]),
                    bool(item["enabled"]), int(item["sort_order"]), item["trigger_hint"],
                    item["when_to_skip"], item["salutation"], item["body_text"],
                    list(item["signoff_lines"]), item["adapt_notes"],
                ),
            )
            if cur.rowcount:
                inserted += 1
    return inserted


def list_letter_templates(connection, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    total = int(connection.execute("SELECT count(*) AS n FROM company_letter_templates").fetchone()["n"])
    if total == 0:
        seed_builtin_letter_templates(connection, overwrite_existing=False)
    where = "WHERE enabled = TRUE" if enabled_only else ""
    rows = connection.execute(
        f"SELECT * FROM company_letter_templates {where} ORDER BY sort_order ASC, template_id ASC"
    ).fetchall()
    return [_row_to_view(r) for r in rows]


def load_frozen_letter_templates(connection) -> list[dict[str, Any]]:
    """Load enabled company letter templates for run snapshot freezing; never crashes on unmigrated DB."""
    try:
        rows = list_letter_templates(connection, enabled_only=True)
    except Exception:
        return [_frozen_template_item(item) for item in DEFAULT_LETTER_TEMPLATES if item["enabled"]]
    return [_frozen_template_item(item) for item in rows]


def get_letter_template(connection, template_id: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM company_letter_templates WHERE template_id = %s", (template_id,)
    ).fetchone()
    if row is None:
        raise LibraryProblem(404, "letter_template_not_found", "未找到指定的常用函件模板。")
    return _row_to_view(row)


def create_letter_template(connection, actor_id: str, body: LetterTemplateCreate) -> dict[str, Any]:
    template_id = body.template_id or f"custom_letter_{uuid4().hex[:10]}"
    existing = connection.execute(
        "SELECT 1 FROM company_letter_templates WHERE template_id = %s", (template_id,)
    ).fetchone()
    if existing is not None:
        raise LibraryProblem(409, "letter_template_exists", "该函件模板编号已存在。")
    bid_types = _clean_str_list(body.bid_types, default=["通用"], max_items=8, max_len=24)
    signoff = _clean_str_list(body.signoff_lines, default=list(DEFAULT_SIGNOFF_LINES), max_items=8, max_len=80)
    row = connection.execute(
        """INSERT INTO company_letter_templates
           (template_id, title, category, bid_types, enabled, is_builtin, sort_order,
            trigger_hint, when_to_skip, salutation, body_text, signoff_lines, adapt_notes, updated_by)
           VALUES (%s, %s, %s, %s, %s, FALSE, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (
            template_id, body.title.strip(), body.category.strip(), bid_types,
            bool(body.enabled), int(body.sort_order), body.trigger_hint.strip(),
            (body.when_to_skip or _SKIP_DEFAULT).strip(), body.salutation.strip(),
            body.body_text.strip(), signoff, body.adapt_notes.strip(), actor_id,
        ),
    ).fetchone()
    return _row_to_view(row)


def update_letter_template(connection, actor_id: str, template_id: str, body: LetterTemplatePatch) -> dict[str, Any]:
    current = connection.execute(
        "SELECT * FROM company_letter_templates WHERE template_id = %s", (template_id,)
    ).fetchone()
    if current is None:
        raise LibraryProblem(404, "letter_template_not_found", "未找到指定的常用函件模板。")
    updates: dict[str, Any] = {}
    if body.title is not None:
        updates["title"] = body.title.strip()
    if body.category is not None:
        updates["category"] = body.category.strip()
    if body.bid_types is not None:
        updates["bid_types"] = _clean_str_list(body.bid_types, default=["通用"], max_items=8, max_len=24)
    if body.enabled is not None:
        updates["enabled"] = bool(body.enabled)
    if body.sort_order is not None:
        updates["sort_order"] = int(body.sort_order)
    if body.trigger_hint is not None:
        updates["trigger_hint"] = body.trigger_hint.strip()
    if body.when_to_skip is not None:
        updates["when_to_skip"] = body.when_to_skip.strip()
    if body.salutation is not None:
        updates["salutation"] = body.salutation.strip()
    if body.body_text is not None:
        updates["body_text"] = body.body_text.strip()
    if body.signoff_lines is not None:
        updates["signoff_lines"] = _clean_str_list(
            body.signoff_lines, default=list(DEFAULT_SIGNOFF_LINES), max_items=8, max_len=80
        )
    if body.adapt_notes is not None:
        updates["adapt_notes"] = body.adapt_notes.strip()
    if not updates:
        return _row_to_view(current)
    updates["updated_by"] = actor_id
    cols = [f"{k} = %s" for k in updates]
    cols.append("updated_at = clock_timestamp()")
    params = [*updates.values(), template_id]
    row = connection.execute(
        f"UPDATE company_letter_templates SET {', '.join(cols)} WHERE template_id = %s RETURNING *",
        tuple(params),
    ).fetchone()
    return _row_to_view(row)


def delete_letter_template(connection, template_id: str) -> None:
    current = connection.execute(
        "SELECT is_builtin FROM company_letter_templates WHERE template_id = %s", (template_id,)
    ).fetchone()
    if current is None:
        raise LibraryProblem(404, "letter_template_not_found", "未找到指定的常用函件模板。")
    if current["is_builtin"]:
        raise LibraryProblem(409, "letter_template_builtin_protected", "内置常用模板不支持直接删除，可关闭启用开关。")
    connection.execute("DELETE FROM company_letter_templates WHERE template_id = %s", (template_id,))


def render_letter_template_sample_docx(req: LetterTemplateSampleRequest) -> tuple[bytes, str]:
    """Render a real A4 Word (.docx) preview matching the company's default typography."""
    from docx.oxml.ns import qn

    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(2.54)
        section.bottom_margin = Cm(2.54)
        section.left_margin = Cm(3.18)
        section.right_margin = Cm(3.18)

    def _set_songti(run, size_pt: float, *, bold: bool = False):
        run.font.name = "宋体"
        run.font.size = Pt(size_pt)
        run.bold = bold
        rpr = run._r.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            from docx.oxml import OxmlElement
            rfonts = OxmlElement("w:rFonts")
            rpr.insert(0, rfonts)
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rfonts.set(qn(attr), "宋体")

    def _fill_sample(text: str) -> str:
        sample_map = {
            "{{采购人名称}}": "某某采购单位（示例）",
            "{{项目名称}}": "某某管道防腐及阴极保护技术服务项目（示例）",
            "{{项目编号}}": "DEMO-2026-001",
            "{{响应人名称}}": req.company_name or "青岛雅合科技发展有限公司",
            "{{法定代表人}}": "王红军",
            "{{项目经理姓名}}": "王力志",
            "{{证书编号}}": "鲁2372022202270996",
            "{{质保期}}": "1年",
        }
        out = text
        for tok, val in sample_map.items():
            out = out.replace(tok, val)
        return out

    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_p.paragraph_format.space_before = Pt(0)
    title_p.paragraph_format.space_after = Pt(12)
    title_p.paragraph_format.line_spacing = 1.5
    _set_songti(title_p.add_run(req.title.strip() or "承诺书样稿"), 15.0, bold=True)

    sal = _fill_sample(req.salutation.strip())
    if sal:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.5
        _set_songti(p.add_run(sal), 12.0)

    for raw_line in (req.body_text or "").splitlines():
        line = _fill_sample(raw_line.strip())
        if not line:
            continue
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.5
        p.paragraph_format.first_line_indent = Pt(24)
        _set_songti(p.add_run(line), 12.0)

    signoff = [ln.strip() for ln in (req.signoff_lines or DEFAULT_SIGNOFF_LINES) if ln.strip()]
    for idx, raw_line in enumerate(signoff):
        line = _fill_sample(raw_line)
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Cm(7.2)
        p.paragraph_format.first_line_indent = Pt(0)
        p.paragraph_format.space_before = Pt(14 if idx == 0 else 0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.5
        p.paragraph_format.keep_with_next = idx < len(signoff) - 1
        _set_songti(p.add_run(line), 12.0)

    buf = BytesIO()
    doc.save(buf)
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", (req.title or "函件模板").strip())[:48] or "函件模板"
    return buf.getvalue(), f"{safe_name}-样稿预览.docx"
