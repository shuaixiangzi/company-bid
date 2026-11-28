"""Pure source-bound planning of proposed commitment letters.

No provider construction, runtime, filesystem, or external calls. Existing
technical tasks and their prompt remain untouched.
"""
from __future__ import annotations

from copy import deepcopy
import re
import hashlib

from .models import PreparedBid, WritingTask
from .provider import ProviderFailure
from .storage import digest

PENDING_LABEL = "【拟承诺草稿，待公司确认并签章】"


def _require(condition, code):
    if not condition:
        raise ProviderFailure("COMMITMENT_" + code)


def _compact(text):
    return re.sub(r"\s+", "", text)


def _category(title):
    title = re.sub(r"^[\d一二三四五六七八九十\s、.．()（）]+", "", title)
    return {"质量保证承诺书": "quality", "质量保证承诺": "quality",
            "售后服务承诺书": "after_service", "售后服务承诺": "after_service"}.get(title)


def _source_categories(text):
    """Select whole frozen clauses, never reconstruct or trim their conditions."""
    text = _compact(text)
    result = set()
    if "质量保证期" in text and ("验收" in text or "质量标准" in text):
        result.add("warranty")
    if "咨询" in text and ("答复" in text or "回复" in text):
        result.add("consultation")
    if "免费服务" in text and ("报告" in text or "项目结束" in text):
        result.add("free_support")
    if "返还" in text and "资料" in text and "留存" in text:
        result.add("return_materials")
    if re.search(r"验收标准[：:]", text) and "技术服务" in text:
        result.add("acceptance_standard")
    if "验收程序" in text and "验收不合格" in text and ("修改" in text or "重新" in text):
        result.add("acceptance_correction")
    if "任何一方未履行" in text and "全部损失" in text and "义务" in text:
        result.add("liability")
    if "技术服务内容：" in text or "技术服务内容:" in text or "技术服务要求" in text and ("GB/T" in text or "Q/" in text):
        result.add("service_scope")
    return result


def commitment_nonwriting_heading_refs(prepared) -> dict[str, list[str]]:
    """Prove only redundant format headings, not substantive chapter duties."""
    prepared = PreparedBid.model_validate(prepared)
    requirements = {item.requirement_id: item for item in prepared.requirements}
    sources = {item.source_id: item for item in prepared.sources}
    result = {}
    for section in prepared.sections:
        if _category(section.title) is None or section.document_role != "response" or not section.render_body:
            continue
        refs = []
        for ref in section.requirement_refs:
            item = requirements[ref]
            if not ref.startswith("R-FORM-") or item.text != section.title:
                continue
            quote_hash = hashlib.sha256(item.text.encode("utf-8")).hexdigest()
            _require(item.category == "procedure" and item.response_mode == "fixed_text" and not item.source_contexts
                     and all(sources[sid].kind == "tender" and
                         re.search(r"(?:^|; )quote_sha256=" + quote_hash + r"(?:;|$)", sources[sid].locator)
                         and f"chars[0:{len(item.text)}]" in sources[sid].locator for sid in item.source_refs),
                     "FORMAT_HEADING_PROOF_INVALID")
            refs.append(ref)
        result[section.section_id] = refs
    return result


def _readonly_scope_requirements(prepared, section):
    sources = {item.source_id: item for item in prepared.sources}
    tagged = [(item, _source_categories(item.text)) for item in prepared.requirements
              if all(sources[ref].kind == "tender" for ref in item.source_refs)]
    # Prefer complete atomic clauses when an extraction review also retained a
    # parent container with the identical clause. This is deduplication only:
    # never truncate a selected requirement or drop unique source conditions.
    tagged = [(item, {tag for tag in tags if not any(
        tag in other_tags and len(_compact(other.text)) < len(_compact(item.text))
        and _compact(other.text) in _compact(item.text) for other, other_tags in tagged)})
        for item, tags in tagged]
    found = set().union(*(tags for _, tags in tagged))
    _require({"warranty", "consultation", "free_support", "return_materials"} <= found,
             "SOURCE_SCOPE_INCOMPLETE")
    wanted = {"warranty", "consultation", "free_support", "return_materials", "acceptance_standard",
              "acceptance_correction", "liability", "service_scope"}
    wanted_refs = set(section.requirement_refs) | {item.requirement_id for item, tags in tagged if tags & wanted}
    selected = [item for item in prepared.requirements if item.requirement_id in wanted_refs]
    _require(len(selected) <= 30, "SOURCE_SCOPE_TOO_LARGE")
    return selected


_FREE_FORMAT = r"格式(?:自拟|自制|自定|自行拟定|自行编制)|(?:自拟|自制|自定|自行拟定|自行编制)格式"
_NUMBER = re.compile(r"^(?:[（(](?:\d+|[一二三四五六七八九十]+)[）)]|(?:\d+|[一二三四五六七八九十]+)[、.．\s]+)\s*")
_TITLE = re.compile(r"[^，,。；;！？!?：:（）()\d]{0,24}承诺(?:书|函)?")
_SIGN_MARK = r"[（(](?:签字或盖章|签[字章]|盖(?:单位章|公章|章)|加盖公章)[）)]"
_SIGN_ROLE = (r"(?:投标人|响应人|供应商|承包人|法定代表人|法人代表|委托代理人|授权代表|签字|盖章|签章)"
              r"(?:(?:或|及)(?:其)?(?:委托代理人|授权代表|签字|盖章))?")
_BLANK = r"[_＿﹍﹎—\s]*"
_SIGN_SLOT = re.compile(rf"{_SIGN_ROLE}(?:{_SIGN_MARK})?[：:]?{_BLANK}(?:{_SIGN_MARK})?{_BLANK}")
_DATE_SLOT = re.compile(rf"(?:(?:签署|签字)?日期[：:])?{_BLANK}年{_BLANK}月{_BLANK}日")
_SCORE = re.compile(r"评分标准|评审标准|无相关内容得[零0]分|得[（(\[\d零][^。；]{0,22}分")
_PRIOR_SERVICES = re.compile(r"前期准备|项目前期|招标准备|前期工作|监理工作|工程监理|监理服务")
_AFFILIATION = re.compile(r"附属机构|附属单位|隶属|下属")
_RELATED_UNITS = re.compile(r"控股|控制关系|管理关系|共同负责人|负责人.{0,5}(?:相同|同一)|同一.{0,5}负责人")
_INTERESTS = re.compile(r"利害关系|利益关联|利益冲突")
_MANAGER = re.compile(r"项目经理|项目负责人")
_CONTRACT_PREFIX = "招标合同适用条款（原文，空栏待确认）："
_DRAFTING_INSTRUCTION = re.compile(
    rf"(?:请|应)?(?:按|根据|按照)(?:本项目|本)?招标文件(?:的)?(?:有关)?(?:技术|服务|施工)?要求编制[，,；;](?:{_FREE_FORMAT})[。.]?")
_PROPOSED_ACTIONS = {
    "quality": [
        "拟按本项目招标文件、合同及适用技术标准编制质量检查和验收记录，登记依据、对象、实测结果、复核意见及放行条件。适用依据有疑义时，按约定提交澄清。",
        "发现影响验收的缺项、异常或不符合项，拟登记问题和影响范围，按约定报送处置及复验意见，复验通过并完成记录后再办理交付或关闭。相关责任按适用合同约定处理。",
    ],
    "after_service": [
        "拟对本项目成果相关的咨询、问题反馈和复核请求，登记对应成果、问题及联系渠道，核对是否属于本项目和合同约定的服务范围。",
        "属于本项目服务事项的，拟按合同与采购人确认的安排核对原始记录并反馈处理意见。需要更正或复测时，明确办理条件和交付记录；修订及确认结果一并留档。",
        "联络方式、到场安排以及合同未明确的服务期限和费用，按适用合同和公司确认结果填写。",
    ],
    "technical": [
        "拟依据招标文件规定的实施范围和适用技术要求核对工序、实施条件及交付物。发现缺项或冲突时，提交需确认事项和依据。",
        "拟对实际实施和复核结果保留记录，按适用条件办理问题整改、复验及交付。相应责任按适用合同约定处理。",
    ],
}


def _letter_title(text):
    title = _NUMBER.sub("", text.strip())
    title = re.sub(rf"[（(](?:{_FREE_FORMAT})[）)]$", "", _compact(title))
    return title if _TITLE.fullmatch(title) and not re.search(r"不得|无需|无须|示例|范例|资格", title) else None


def _instruction(text, title):
    compact = _compact(_NUMBER.sub("", text.strip()))
    return bool(re.fullmatch(rf"(?:{re.escape(title)})?[（(](?:{_FREE_FORMAT})(?:[，,][^。；;！？]*)?[）)]", compact)
                or _DRAFTING_INSTRUCTION.fullmatch(compact))


def _frame_role(text):
    text = text.strip()
    if _DATE_SLOT.fullmatch(text):
        return "date"
    if _SIGN_SLOT.fullmatch(text) and re.search(r"[：:]|[（(]|[_＿﹍﹎—]", text):
        return "seal" if re.match(r"投标人|响应人|供应商|承包人|盖章", text) else "signature"
    if re.fullmatch(r"(?:致[：:]?[^，,。；;！？\n]{2,80}|[^，,。；;！？\n]{2,80}(?:公司|单位|招标人|采购人)[：:])", text):
        return "addressee"
    if re.fullmatch(r"(?:项目名称|工程名称|项目编号|招标编号|标段)[：:][^。；;！？]{0,140}"
                    r"|[（(](?:项目名称|工程名称|项目编号|招标编号|标段)[）)]", text):
        return "identity"
    if re.fullmatch(r"(?:(?:我|本)(?:公司|方|单位)(?:郑重)?)?(?:承诺|声明|保证)(?:如下)?[：:]", text):
        return "intro"
    return None


def _draft_frame(section, permissions):
    prefix, suffix, roles = [], [], set()
    for block in section.fixed_content:
        if block in permissions and not suffix:
            continue
        role = _frame_role(block.text) if block.kind == "paragraph" else None
        if role in {"seal", "signature", "date"}:
            suffix.append(block)
        elif role and not suffix:
            prefix.append(block)
        else:
            return None
        roles.add(role)
    return prefix, suffix, roles


def _tender_requirement(item, sources):
    refs = [*item.source_refs, *(ref for context in item.source_contexts for ref in context.source_refs)]
    return all(sources[ref].kind == "tender" and sources[ref].provenance in {"original", "synthetic"} for ref in refs)


def _whole_native(item, sources):
    quote_hash = hashlib.sha256(item.text.encode()).hexdigest()
    return (not item.source_contexts and "\t" not in item.text and any(
        sources[ref].provenance == "original"
        and f"quote_sha256={quote_hash}" in sources[ref].locator.split("; ")
        and f"chars[0:{len(item.text)}]" in sources[ref].locator.split("; ")
        and re.search(r"; basis=(?:native_block_text_v1|consecutive_blocks_lf_v1);", sources[ref].locator)
        for ref in item.source_refs))


def _direct_scope(section, own, sources):
    title = _letter_title(section.title)
    if title is None:
        return [], []
    instructions = [item for item in own if _instruction(item.text, title)]
    clauses = [item for item in own if item not in instructions and item.mandatory and "\t" not in item.text
               and not item.evaluation_category and not _SCORE.search(_compact(item.text))
               and item.response_mode in {"writing", "fixed_text"} and item.category in {"technical", "commercial"}
               and not item.source_contexts and re.search(r"[。；.]$", item.text.strip())
               and not re.search(r"服务范围[：:]|技术服务内容[：:]|采购程序|评审|投标分项|否决|保证金|开评标", _compact(item.text))
               and (_whole_native(item, sources) or all(sources[ref].provenance == "synthetic" for ref in item.source_refs))]
    return instructions, clauses


def _mixed_scope(section, own, sources):
    if _letter_title(section.title) or not any(item.text == section.title
            and item.requirement_id.startswith("R-FORM-") and _whole_native(item, sources) for item in own):
        return []
    return [item for item in own if item.mandatory and item.category in {"qualification", "commercial", "technical"}
            and item.response_mode != "procedure" and not item.evaluation_category and _whole_native(item, sources)
            and re.search(rf"[（(](?:提供(?:承诺|声明)(?:书|函)?[，,])?(?:{_FREE_FORMAT})[）)][。.]?$", _compact(item.text))
            and re.search(r"承诺|声明|说明|须|应|不得|不可|禁止", _compact(item.text))
            and not _SCORE.search(_compact(item.text))]


def _readonly_contract_scope(category, instructions, requirements, sources):
    """Attach whole operative contract clauses, with their unknowns still open."""
    topics = {"quality": {"acceptance_standard", "acceptance_correction", "warranty"},
              "after_service": {"warranty", "consultation", "free_support"}}.get(category, set())
    tender_files = {sources[ref].sha256 for item in instructions for ref in item.source_refs}
    candidates = [item for item in requirements if item.mandatory and item.category == "commercial"
                  and _whole_native(item, sources)
                  and all(sources[ref].sha256 in tender_files for ref in item.source_refs)
                  and not item.evaluation_category and not _SCORE.search(_compact(item.text))
                  and _operative_contract_topics(item.text) & topics
                  and re.search(r"甲方|乙方|技术服务工作成果", item.text)
                  and re.search(r"[。；.]$", item.text.strip())]
    unique = {_compact(item.text): item for item in candidates}
    return [item for text, item in unique.items() if not any(text != other and text in other for other in unique)]


def _operative_contract_topics(text):
    topics = _source_categories(text)
    if not re.search(r"(?:质量保证期|质保期)(?:为|自)|在(?:质量保证期|质保期)(?:间|内)", _compact(text)):
        topics.discard("warranty")
    return topics


def _block(text, refs):
    return {"kind": "paragraph", "text": text, "source_refs": refs}


def _mixed_answer(text):
    compact = _compact(text)
    if _RELATED_UNITS.search(compact) and re.search(r"单位|机构|公司", compact):
        return ("单位负责人相同或有控股、管理关系的单位核查结果（据实填写）：____________。"
                "涉及单位名称、关系类型及核查依据：____________。")
    if _PRIOR_SERVICES.search(compact) and re.search(r"设计|咨询|服务", compact):
        affiliation = "相关法人或附属机构关系（按原文适用范围）：____________。" if _AFFILIATION.search(compact) else ""
        return ("按原文核对前期准备、监理等相关服务，逐项填写核查结果：____________。"
                "有关单位、实际业务及核查依据：____________。" + affiliation)
    if _INTERESTS.search(compact):
        return ("可能影响招标公正性的利害关系核查结果（据实填写）：____________。"
                "涉及主体、关系及核查依据：____________。")
    if (role := _MANAGER.search(compact)) and re.search(r"任职|兼职|兼任|更换|替换|变更", compact):
        return (f"拟派{role[0]}：____________。按原文填写任职、实施期间等核查结果及依据：____________。"
                "适用的变更条件及需履行的确认手续：____________。")
    return "本条适用情况及拟承诺或拟声明内容：____________。核查依据及待确认条件：____________。"


def _cross_reference_warranty(drafts, sections, requirements):
    qualities = {sid: set(draft["readonly_requirement_refs"]) for sid, draft in drafts.items()
                 if _category(_letter_title(sections[sid].title) or "") == "quality"}
    for sid, draft in drafts.items():
        if _category(_letter_title(sections[sid].title) or "") != "after_service":
            continue
        for ref in draft["readonly_requirement_refs"]:
            item = requirements[ref]
            owners = [sections[target].title for target, refs in qualities.items()
                      if ref in refs and "warranty" in _operative_contract_topics(item.text)]
            if len(owners) != 1:
                continue
            for block in draft["fixed_content"]:
                if block["text"] == _CONTRACT_PREFIX + item.text:
                    (title,) = owners
                    block["text"] = (f"验收合格后的质量保证期及其起算、适用条件、费用和违约责任，见本稿《{title}》"
                                     "所引合同原文。办理售后事项时另核是否属于质保适用范围。")
                    draft["cross_reference_requirement_refs"].append(ref)
        draft["paragraphs"] = [block["text"] for block in draft["fixed_content"]]


def _signing_blocks(suffix, roles, refs):
    signing_defaults = {"seal": "投标人（盖章）：________________", "signature": "法定代表人或委托代理人（签字）：________________"}
    blocks = [_block(text, refs) for role, text in signing_defaults.items() if role not in roles]
    blocks.extend(block.model_dump(mode="json") for block in suffix)
    if "date" not in roles:
        blocks.append(_block("日期：　　年　　月　　日", refs))
    return blocks


def commitment_review_only_sections(prepared):
    """Route whole mixed qualification tables away from detached letter headings."""
    prepared = PreparedBid.model_validate(prepared)
    requirements = {item.requirement_id: item for item in prepared.requirements}
    sources = {item.source_id: item for item in prepared.sources}
    result = {}
    for section in prepared.sections:
        title = _compact(_NUMBER.sub("", section.title))
        if (section.document_role != "response" or not section.render_body or section.native_format
                or section.table_refs or section.attachment_refs or section.fact_refs or section.writing_tasks
                or not re.fullmatch(rf"承诺(?:书|函)[（(](?:{_FREE_FORMAT})[）)]|自拟承诺待补", title)):
            continue
        own = [requirements[ref] for ref in section.requirement_refs]
        if not all(item.category in {"qualification", "commercial"} and _tender_requirement(item, sources)
                   and len(re.findall(r"(?:^|\n)\d+\t(?:资质|业绩|人员|信誉)[^\t\n]*\t", item.text)) >= 2
                   and all("; basis=table_rows_tsv_v1;" in sources[ref].locator for ref in item.source_refs)
                   for item in own):
            continue
        quotes = {item.text.strip() for item in own}
        if section.fixed_content and all(block.kind == "paragraph" and
                re.sub(r"^(?:响应要求[（(]招标原文[）)][：:]|[（(]\d+[）)](?=\t))", "", block.text).strip() in quotes
                for block in section.fixed_content):
            result[section.section_id] = [item.requirement_id for item in own]
    return result


def _plan_source_commitment_drafts(prepared):
    from .bidder_form_slots import frozen_tender_form_values

    sources = {source.source_id: source for source in prepared.sources}
    identity = frozen_tender_form_values((fact.model_dump() for fact in prepared.facts),
                                         {ref: item.model_dump() for ref, item in sources.items()})
    frozen = {item.requirement_id: item for item in prepared.requirements if _tender_requirement(item, sources)}
    result = {}
    for section in prepared.sections:
        if not (section.document_role == "response" and section.render_body and not section.writing_tasks
                and not section.table_refs and section.native_format is None):
            continue
        own = [frozen[ref] for ref in section.requirement_refs if ref in frozen]
        title = _letter_title(section.title)
        instructions, stated = _direct_scope(section, own, sources)
        category = _category(title or "")
        permissions = [block for block in section.fixed_content if title and block.kind == "paragraph"
                       and _instruction(block.text, title) and all(
                           sources[ref].kind == "tender" and sources[ref].provenance in {"original", "synthetic"}
                           for ref in block.source_refs)]
        if permissions and not instructions:
            instructions = [item for item in own if item.text == section.title and item.requirement_id.startswith("R-FORM-")]
        if not category and title and re.search(r"技术|履约|施工", title) and any(
            _DRAFTING_INSTRUCTION.fullmatch(_compact(block.text)) for block in permissions
        ):
            category = "technical"
        frame = _draft_frame(section, permissions)
        if (not instructions and category in {"quality", "after_service"} and frame is not None
                and {"identity", "date"} <= frame[2] and frame[2] & {"seal", "signature"}):
            instructions = [item for item in own if _letter_title(item.text) == title and _whole_native(item, sources)]
        mixed = _mixed_scope(section, own, sources)
        if not mixed and (not instructions or frame is None or not (category or stated)):
            continue
        addressee = identity.get("purchaser_name")
        project = identity.get("project_name", "本项目")
        number = f"（项目编号：{identity['project_number']}）" if "project_number" in identity else ""
        identity_refs = [ref for fact in prepared.facts if identity.get(fact.label) == fact.value
                         for ref in fact.source_refs if sources[ref].kind == "tender"]
        if mixed:
            instructions = stated = mixed
        readonly = _readonly_contract_scope(category, instructions, frozen.values(), sources)
        prefix, suffix, roles = (section.fixed_content, [], set()) if mixed else frame
        frame_blocks = [block.model_dump(mode="json") for block in prefix]
        instruction_refs = list(dict.fromkeys(ref for item in [*instructions, *permissions] for ref in item.source_refs))
        content = [*frame_blocks, _block(PENDING_LABEL, instruction_refs)] if mixed else [
            _block(PENDING_LABEL, instruction_refs), *frame_blocks]
        identity_scope = list(dict.fromkeys([*instruction_refs, *identity_refs]))
        if addressee and "addressee" not in roles:
            content.append(_block(f"致：{addressee}", identity_scope))
        content.append(_block(f"关于{project}{number}，拟按下列适用事项办理，待公司核对并确认签署。",
                              identity_scope))
        content.extend(_block(text, instruction_refs) for text in _PROPOSED_ACTIONS.get(category, []))
        for item in readonly:
            content.append(_block(_CONTRACT_PREFIX + item.text, item.source_refs))
        for item in {item.text: item for item in stated}.values():
            action = _mixed_answer(item.text) if mixed else "拟按原条款的适用条件和交付要求办理，留存核对及执行记录。"
            content.extend((_block(f"招标原文（签审核对）：{item.text}", item.source_refs), _block(action, item.source_refs)))
        content.extend(_signing_blocks(suffix, roles, instruction_refs))
        result[section.section_id] = {
            "paragraphs": [block["text"] for block in content],
            "fixed_content": content,
            "mixed_chapter": bool(mixed),
            "requirement_refs": [item.requirement_id for item in stated or instructions],
            "instruction_refs": [item.requirement_id for item in instructions],
            "readonly_requirement_refs": [item.requirement_id for item in readonly],
            "cross_reference_requirement_refs": [],
            "source_refs": list(dict.fromkeys([*section.source_refs, *identity_refs,
                *(ref for block in content for ref in block["source_refs"])])),
        }
    _cross_reference_warranty(result, {section.section_id: section for section in prepared.sections}, frozen)
    return result


def apply_source_commitment_plan(prepared, register_issue):
    """Apply source-bound drafts and retain the audit path for mixed quotations."""
    drafts = plan_commitment_tasks(prepared, source_drafts=True)
    review_only = commitment_review_only_sections(prepared)
    report = {"status": "planned_pending_company_confirmation" if drafts else "no_matching_source_formats",
              "tasks": [], "review_only": [], "issue_changes": []}
    sections = {section["section_id"]: section for section in prepared["sections"]}
    sources = {source["source_id"]: source for source in prepared["sources"]}

    def source_files(refs):
        return {sources[ref]["sha256"] for ref in refs if sources[ref]["kind"] == "tender"}

    for sid, refs in review_only.items():
        section = sections[sid]
        files = source_files(section["source_refs"])
        recipients = [sections[target] for target, draft in drafts.items() if draft["mixed_chapter"]
                      and files and files <= source_files(draft["source_refs"])]
        if len(recipients) != 1:
            continue
        recipient, = recipients
        section["document_role"] = "review"
        recipient["requirement_refs"] = list(dict.fromkeys([*recipient["requirement_refs"], *refs]))
        issue_id = register_issue(recipient, refs, "组合资格原文及专属承诺待核",
            "来源引文跨多个资格事项，已保留于诊断附录。逐项资格、证明及签章仍须核对。",
            "按原件逐项区分事实、证明及承诺范围，完成对应资格办理后确认本章。")
        report["review_only"].append({"section_id": sid, "requirement_refs": refs, "response_section_id": recipient["section_id"],
            "issue_id": issue_id, "reason": "mixed_qualification_table_quote_is_not_a_commitment", "satisfaction_status": "not_determined"})
    for section in prepared["sections"]:
        sid = section["section_id"]
        draft = drafts.get(sid)
        if draft is None:
            continue
        section["fixed_content"] = draft["fixed_content"]
        section["source_refs"] = draft["source_refs"]
        markers = [item for item in prepared["issues"] if item["section_id"] == sid
                   and item["title"] == "本章节完整响应正文待补"]
        title = "拟承诺待公司确认并签章"
        reason = "本章附依据冻结招标条款生成的待确认草稿。"
        action = "核对完整适用条款、拟承诺内容和实际履约安排，确认后办理签署。"
        if not markers:
            register_issue(section, draft["instruction_refs"], title, reason, action)
            prepared["issues"][-1]["severity"] = "warning"
        for item in markers:
            before = deepcopy(item)
            item.update(title=title, severity="warning", reason=reason, action=action)
            report["issue_changes"].append({"before": before, "after": deepcopy(item)})
        report["tasks"].append({"section_id": sid, "operation": "source_bound_draft",
            "requirement_refs": draft["requirement_refs"], "instruction_refs": draft["instruction_refs"],
            "readonly_requirement_refs": draft["readonly_requirement_refs"],
            "cross_reference_requirement_refs": draft["cross_reference_requirement_refs"],
            "draft_sha256": digest(draft), "company_confirmation": "pending", "satisfaction_status": "not_determined"})
    return report


def plan_commitment_tasks(prepared: PreparedBid | dict, *, source_drafts=None) -> dict[str, WritingTask] | dict[str, dict]:
    """Pure N3 helper. Only chapter duties are writing-task requirement refs.

    Complete contract clauses are must-cover readonly context. Their existing
    pending duties/blank fields stay in their original review/manual pathway;
    producing these proposed letters cannot mark those duties as drafted/met.
    Project-constraint forbidden suffixes are appended by the existing N3
    constraint planner and independently rebuilt by the partition preflight.
    """
    prepared = PreparedBid.model_validate(prepared)
    if source_drafts is None:
        historical_pair = {_category(section.title) for section in prepared.sections
                           if section.document_role == "response" and section.render_body}
        source_drafts = not {"quality", "after_service"} <= historical_pair
    if source_drafts:
        return _plan_source_commitment_drafts(prepared)
    requirements = {item.requirement_id: item for item in prepared.requirements}
    sources = {item.source_id: item for item in prepared.sources}
    nonwriting = commitment_nonwriting_heading_refs(prepared)
    targets = {}
    for section in prepared.sections:
        category = _category(section.title)
        if category is None or section.document_role != "response" or not section.render_body:
            continue
        _require(category not in targets, "SECTION_AMBIGUOUS")
        own = [requirements[ref] for ref in section.requirement_refs]
        instructions = [item for item in own if "格式自拟" in _compact(item.text)
                        and _category(re.split(r"[\n（(]", item.text.strip())[0]) == category]
        if not instructions:
            continue
        _require(all(sources[ref].kind == "tender" for item in own for ref in item.source_refs),
                 "FORMAT_SOURCE_INVALID")
        # A contract clause cannot be smuggled into the primary chapter refs.
        _require(not any(_source_categories(item.text) for item in own), "CONTRACT_REFERENCE_NOT_READONLY")
        targets[category] = section
    if set(targets) != {"quality", "after_service"}:
        return {}
    result = {}
    for category, section in targets.items():
        selected = _readonly_scope_requirements(prepared, section)
        own = [item for item in prepared.requirements if item.requirement_id in section.requirement_refs
               and item.requirement_id not in nonwriting.get(section.section_id, [])]
        refs = [item.requirement_id for item in own]
        unit_id = "COMMIT-" + digest({"section_id": section.section_id, "category": category})[:20]
        task = WritingTask(unit_id=unit_id,
            title="质量保证拟承诺（待公司确认）" if category == "quality" else "售后服务拟承诺（待公司确认）",
            objective="依据完整冻结招标条款形成独立拟承诺函正文，明确条件、流程、责任与记录；待公司确认并签章后方可采用。",
            must_cover=[item.text for item in selected], requirement_refs=refs,
            operation="bounded_new_draft", format_status="not_prescribed",
            no_reference_reason="仅借鉴人工稿函件结构与具体条款深度；其额外商业承诺、既有事实及旧日期未经本项目确认，不作为事实来源或原文改编。",
            source_context_refs=[context.context_id for item in own for context in item.source_contexts],
            forbidden_fields=["不得宣称公司已经承诺、已满足或已签章；不得编造当前人员设备、资质、价格、日期。",
                "不得新增冻结招标未支持的响应时限、到场时限、长期免费或终身服务承诺。",
                "原合同空白是待补范围，不是读取失败；不得猜填。保留源条款条件、费用、起算及例外。"],
            completion_criteria=[PENDING_LABEL, "独立函件：称谓/项目事项、具体条款、责任边界、待签章结尾。",
                "每条有适用对象、条件、拟执行动作及记录或交付；质量和售后各有主题，不以泛泛套话代替。",
                "覆盖完整原条款，coverage仅定位待审内容；公司确认和要求满足均未确定。"])
        existing = [item for item in section.writing_tasks if item.unit_id != unit_id]
        _require(not existing, "TARGET_ALREADY_HAS_WRITING")
        result[section.section_id] = task
    return result


def commitment_source_scope(prepared, task):
    prepared = PreparedBid.model_validate(prepared)
    sources = {item.source_id: item for item in prepared.sources}
    sid = next(sid for sid, planned in plan_commitment_tasks(prepared, source_drafts=False).items() if planned.unit_id == task.unit_id)
    section = next(section for section in prepared.sections if section.section_id == sid)
    selected = [item.model_dump(mode="json") for item in _readonly_scope_requirements(prepared, section)]
    refs = list(dict.fromkeys(ref for item in selected for ref in [*item["source_refs"],
        *(ref for context in item.get("source_contexts", []) for ref in context["source_refs"])]))
    return {"role": "readonly_frozen_tender_requirements", "requirements": selected,
        "sources": [{"source_id": ref, "source_sha256": sources[ref].sha256,
                     "locator": sources[ref].locator} for ref in refs]}


def commitment_allowlist(prepared):
    """Pin the final task including independently checked constraint suffixes.

    This builder is not authorization: preflight compares the actual task to the
    independently rebuilt base task plus proved project constraints.
    """
    prepared = PreparedBid.model_validate(prepared)
    actual = {task.unit_id: task for section in prepared.sections for task in section.writing_tasks}
    return {task.unit_id: {"section_id": sid,
                          "task_sha256": digest(actual.get(task.unit_id, task).model_dump(mode="json")),
                          "source_scope_sha256": digest(commitment_source_scope(prepared, task)),
                          "identity_sha256": digest(commitment_identity(prepared))}
            for sid, task in plan_commitment_tasks(prepared, source_drafts=False).items()}


def commitment_identity(prepared):
    """Frozen known names; pending confirmation applies to promises, not names."""
    prepared = PreparedBid.model_validate(prepared)
    sources = {item.source_id: item for item in prepared.sources}
    result = {"role": "frozen_known_project_company_identity"}
    for key in ("project", "company"):
        identity = getattr(prepared, key)
        result[key] = {"value": identity.model_dump(mode="json"),
            "sources": [{"source_id": ref, "source_sha256": sources[ref].sha256,
                         "locator": sources[ref].locator} for ref in identity.source_refs]}
    return result


