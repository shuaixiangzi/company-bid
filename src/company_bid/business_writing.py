"""Scope an explicitly requested business draft to source-bound writing units."""
from __future__ import annotations

import re

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .models import Issue, PreparedBid


BUSINESS_FIRST = "business_first"
DEFERRED = "deferred_for_business_stage"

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


def _pure_technical(requirement):
    text = re.sub(r"\s+", "", requirement.text)
    return (
        requirement.category == "technical"
        and requirement.response_mode == "writing"
        and requirement.evaluation_category in (None, "technical")
        and not requirement.source_contexts
        and _TECHNICAL_WORK.search(text)
        and not _BUSINESS_CONDITION.search(text)
    )


def deferred_technical_issues(prepared: PreparedBid, project_constraints: dict | None) -> dict[str, Issue]:
    """Use explicit technical requirements, keeping mixed or unclassified units active."""
    requirements = {item.requirement_id: item for item in prepared.requirements}
    constraint_tasks = project_constraints["plan"]["tasks"] if project_constraints else {}
    protected = {ref for action in prepared.review_actions for ref in action.requirement_refs}
    next_number = max((int(item.issue_id[2:]) for item in prepared.issues), default=0) + 1
    deferred = {}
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
            if (not items or protected.intersection(refs) or not all(_pure_technical(item) for item in items)
                    or _BUSINESS_CONDITION.search(re.sub(r"\s+", "", "\n".join([title, *must_cover])))):
                continue
            required = any(item.mandatory for item in items)
            deferred[unit_id] = Issue(
                issue_id=f"M-{next_number:03d}", title=f"技术正文暂缓编写（{title}）", section_id=section.section_id,
                requirement_refs=refs, source_requirement="\n".join(dict.fromkeys(item.text for item in items)),
                reason="本次为商务阶段稿，已保留对应章位及现有表式。技术正文尚未编写。",
                action=("补齐本处技术正文及采购人要求的对应必交件，核对原文与指定表式后方可递交整标。"
                        if required else "核对原文和评分要求，线下补写本处技术正文。"),
                severity="missing" if required else "warning",
            )
            next_number += 1
    return deferred


def business_writing_review(prepared: PreparedBid, deferred: dict[str, Issue]) -> dict:
    mandatory_ids = {item.requirement_id for item in prepared.requirements if item.mandatory}
    mandatory_refs = list(dict.fromkeys(ref for issue in deferred.values() for ref in issue.requirement_refs
                                       if ref in mandatory_ids))
    return {
        "response_scope": BUSINESS_FIRST,
        "whole_bid_submission_status": "mandatory_technical_content_pending" if mandatory_refs else "requires_review",
        "deferred_units": {unit_id: issue.issue_id for unit_id, issue in deferred.items()},
        "deferred_mandatory_requirement_refs": mandatory_refs,
    }
