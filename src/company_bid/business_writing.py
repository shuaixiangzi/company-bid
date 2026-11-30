"""Scope an explicitly requested business draft to source-bound writing units."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .models import Issue, ParagraphBlock, PreparedBid


BUSINESS_FIRST = "business_first"
DEFERRED = "deferred_for_business_stage"
CONDITION_PREFIX = "【采购条款待核 "

_TECHNICAL_WORK = re.compile(
    r"施工|作业|工序|巡检|检查|测量|检测|复测|监测|试验|测试|设备|仪器|安装|调试|布设|运维|"
    r"开挖|回填|拆除|焊接|防护|防腐|工艺|技术响应|"
    r"技术(?:方案|路线|措施|方法|图表|图纸)|实施(?:方案|方法|步骤)"
)
_BUSINESS_CONDITION = re.compile(
    r"商务|供应商|投标人|响应人|(?:采购|施工|工作|服务)(?:范围|内容|规模)|报价|计价|价格|限价|价税|税率|税金|费用|安全(?:生产)?费|"
    r"价款|结算|暂估|暂列|付款|支付|工程量|工作量|计量单位|清单|数量|工期|交付期限|"
    r"开工日期|完工日期|合同|质保|质量(?:目标|标准|要求|承诺|保证)|验收|改为|"
    r"人员|负责人|项目经理|用工|社保|工资|资质|资格|业绩|证照|持证|证书|证明|"
    r"承诺|保证金|保函|保险|偏离|授权|签字|签章|盖章|签署|署名|提交|递交|上传|审批|批准|许可|"
    r"否决|废标|无效|拒绝|不予受理|履约|违约|分包|联合体|严禁|禁止|不得|"
    r"[0-9零一二两三四五六七八九十百千万]+(?:[.．][0-9]+)?"
    r"(?:支|台|套|座|处|项|人|班|日历天|天|周|月|批|根|块|[厘毫]*米|[立平]方米|(?:km|cm|mm|m|m²|m³)(?![A-Za-z]))",
    re.IGNORECASE,
)
_BUSINESS_ACTIONS = (
    (re.compile(r"报价|计价|价格|限价|价税|费用|结算|暂估|暂列|付款|工程量|工作量|计量|数量|范围"),
     "对照响应函、报价表和工程量清单，核准本项范围、计量口径及含税或不含税的填报值。"),
    (re.compile(r"工期|交付期限|开工|完工|验收|质量(?:目标|标准|要求|承诺|保证)|质保"),
     "在响应函、交付与验收响应中核对适用时点、质量标准及需经公司确认的承诺。"),
    (re.compile(r"人员|负责人|经理|资质|资格|持证|证书|证明|社保|用工|业绩|保险"),
     "核对适用人员、资格、证明条件及阶段，按原件规定备齐对应材料。"),
    (re.compile(r"授权|签字|签章|盖章|签署|提交|递交|上传|审批|批准|许可|保函|保证金"),
     "按原件核明投标或履约阶段、办理人、时点及所需凭据。原件明确要求随标提交时，纳入递交清单。"),
    (re.compile(r"偏离|承诺|履约|违约|分包|联合体|严禁|禁止|不得|否决|废标|无效"),
     "核对原文的适用范围、偏离与否决条件，并确认原件是否要求承诺或履约证明。"),
)


@dataclass(frozen=True)
class DeferredTechnicalWriting:
    issue: Issue
    condition_block: ParagraphBlock | None


def writing_scope(config: dict) -> str:
    from .pipeline import PipelineFailure

    settings = config.get("writing")
    scope = settings.get("response_scope", "full") if isinstance(settings, dict) else "full"
    if scope not in ("full", BUSINESS_FIRST):
        raise PipelineFailure("WRITING_RESPONSE_SCOPE_INVALID")
    if scope == BUSINESS_FIRST and (
        config.get("pipeline") != "automatic" or config.get("run_purpose") != DEFAULT_AUTOMATIC_CHAIN
        or config.get("provider", {}).get("mode", "prepared") not in {"prepared", "chat_completions"}
    ):
        raise PipelineFailure("BUSINESS_WRITING_REQUIRES_AUTOMATIC_PIPELINE")
    return scope


def paid_writing_units(ctx) -> frozenset[str]:
    from .local_model_response_reuse import CONFIG_KEY
    from .pipeline import PipelineFailure

    store = ctx.executor.store
    if CONFIG_KEY not in ctx.execution_config:
        return frozenset()
    units = getattr(store, "ancestor_paid_writing_units", None)
    if units is None or not callable(getattr(store, "replay_model_response", None)):
        raise PipelineFailure("BUSINESS_WRITING_PAID_LINEAGE_NOT_BOUND")
    return units


def _free_technical(requirement):
    return (
        requirement.category == "technical"
        and requirement.response_mode == "writing"
        and requirement.evaluation_category in (None, "technical")
        and not requirement.source_contexts
    )


def _eligible_units(prepared, project_constraints):
    requirements = {item.requirement_id: item for item in prepared.requirements}
    constraint_tasks = project_constraints["plan"]["tasks"] if project_constraints else {}
    protected = {ref for action in prepared.review_actions for ref in action.requirement_refs}
    for section in prepared.sections:
        if section.kind != "technical" or section.document_role != "response" or not section.render_body:
            continue
        if section.writing_tasks:
            units = ((task.unit_id, task.title, task.requirement_refs, task.must_cover)
                     for task in section.writing_tasks if task.format_status == "not_prescribed"
                     and not any(binding["constraints"] for binding in constraint_tasks.get(task.unit_id, ())))
        elif not section.fixed_content and section.native_format is None:
            units = [(section.section_id, section.title, section.requirement_refs, ())]
        else:
            continue
        for unit_id, title, refs, must_cover in units:
            items = [requirements[ref] for ref in refs]
            if items and not protected.intersection(refs) and all(_free_technical(item) for item in items):
                yield section.section_id, unit_id, title, refs, must_cover, items


def deferred_technical_issues(prepared: PreparedBid, project_constraints: dict | None, *,
                              paid_unit_ids=()) -> dict[str, DeferredTechnicalWriting]:
    """Keep purchased, prescribed and commercial writing active in business drafts."""
    sources = {item.source_id: item for item in prepared.sources}
    next_number = max((int(item.issue_id[2:]) for item in prepared.issues), default=0) + 1
    deferred = {}
    for section_id, unit_id, title, refs, must_cover, items in _eligible_units(prepared, project_constraints):
        if unit_id in paid_unit_ids:
            continue
        source_text = "\n".join(dict.fromkeys(item.text for item in items))
        context = re.sub(r"\s+", "", "\n".join([title, source_text, *must_cover]))
        is_cross_condition = bool(_BUSINESS_CONDITION.search(context)
                                  or any(not _TECHNICAL_WORK.search(item.text) for item in items))
        actions = [action for pattern, action in _BUSINESS_ACTIONS if pattern.search(context)]
        if is_cross_condition and not actions:
            actions = ["对照引用条款确认范围、适用条件及对应商务表或办理位置，记录复核依据。"]
        required = any(item.mandatory for item in items)
        finish = ("补齐本处技术正文及采购人要求的对应必交件，核对原文与指定表式后方可递交整标。"
                  if required else "核对原文和评分要求，线下补写本处技术正文。")
        issue = Issue(
            issue_id=f"M-{next_number:03d}", title=f"技术正文暂缓编写（{title}）", section_id=section_id,
            requirement_refs=refs, source_requirement=source_text,
            reason=("本处保留采购条款，所列商务条件及办理结果待核。对应技术正文暂缓编写。"
                    if is_cross_condition else "商务阶段稿保留对应章位及现有表式。技术正文尚未编写。"),
            action="".join([*actions, finish]), severity="missing" if required else "warning",
        )
        condition_block = None
        if is_cross_condition:
            source_refs = list(dict.fromkeys(ref for item in items for ref in item.source_refs))
            locations = dict.fromkeys(f"{sources[ref].title} · {sources[ref].locator.split(';', 1)[0]}（{ref}）"
                                       for ref in source_refs)
            condition_block = ParagraphBlock(
                text=f"{CONDITION_PREFIX}{issue.issue_id}】\n{source_text}\n来源定位　{'；'.join(locations)}\n经办核对　{''.join(actions)}",
                content_role="neutral", requirement_refs=refs, source_refs=source_refs, issue_refs=[issue.issue_id],
            )
        deferred[unit_id] = DeferredTechnicalWriting(issue, condition_block)
        next_number += 1
    return deferred


def business_writing_review(prepared: PreparedBid, deferred: dict[str, DeferredTechnicalWriting], paid_unit_ids,
                            project_constraints) -> dict:
    mandatory_ids = {item.requirement_id for item in prepared.requirements if item.mandatory}
    mandatory_refs = list(dict.fromkeys(ref for item in deferred.values() for ref in item.issue.requirement_refs
                                       if ref in mandatory_ids))
    return {
        "response_scope": BUSINESS_FIRST,
        "whole_bid_submission_status": "mandatory_technical_content_pending" if mandatory_refs else "requires_review",
        "deferred_units": {unit_id: item.issue.issue_id for unit_id, item in deferred.items()},
        "business_conditions_pending": {unit_id: item.issue.issue_id for unit_id, item in deferred.items()
                                        if item.condition_block is not None},
        "retained_paid_unit_ids": sorted(unit_id for _, unit_id, *_ in _eligible_units(prepared, project_constraints)
                                         if unit_id in paid_unit_ids),
        "deferred_mandatory_requirement_refs": mandatory_refs,
    }
