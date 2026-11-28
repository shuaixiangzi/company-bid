"""Keep a generated draft's confirmation link with its opening status."""

from .commitment_planning import PENDING_LABEL, _instruction, _letter_title, _signing_blocks, _whole_native
from .models import IssueBlock, ParagraphBlock


def inline_confirmation_issue(package, section, issues, sources):
    """Recognize the source-bound, free-format draft and its exact confirmation issue."""
    if (section.document_role != "response" or section.native_format is not None
            or section.section_id == package.prescribed_cover_section_id or not section.blocks):
        return None
    opening = section.blocks[0]
    if (not isinstance(opening, ParagraphBlock) or opening.text != PENDING_LABEL
            or opening.content_role != "neutral" or opening.fact_refs or opening.issue_refs):
        return None
    title = _letter_title(section.title)
    if not title or any(not isinstance(block, (ParagraphBlock, IssueBlock)) for block in section.blocks):
        return None

    marker_start = next((index for index, block in enumerate(section.blocks)
                         if isinstance(block, IssueBlock)), len(section.blocks))
    marker_blocks = section.blocks[marker_start:]
    signing_texts = [block["text"] for block in _signing_blocks([], set(), [])]
    signing_blocks = section.blocks[marker_start - len(signing_texts):marker_start]
    if (marker_start <= len(signing_texts) or any(not isinstance(block, IssueBlock) for block in marker_blocks)
            or [block.text for block in signing_blocks] != signing_texts
            or any(block.content_role != "neutral" or block.fact_refs or block.issue_refs
                   or block.source_refs != opening.source_refs for block in signing_blocks)):
        return None

    matching = []
    for block in marker_blocks:
        candidate = issues[block.issue_id]
        # The source draft registers this exact action. A changed action can carry a separate obligation.
        if (not (block.fact_refs or block.source_refs or block.issue_refs)
                and block.requirement_refs == candidate.requirement_refs
                and candidate.section_id == section.section_id
                and candidate.severity == "warning"
                and candidate.title == "拟承诺待公司确认并签章"
                and candidate.reason == "本章附依据冻结招标条款生成的待确认草稿。"
                and candidate.action == "核对完整适用条款、拟承诺内容和实际履约安排，确认后办理签署。"
                and _instruction(candidate.source_requirement, title)):
            matching.append(candidate)
    if len(matching) != 1:
        return None
    issue, = matching
    if (sum(block.issue_id == issue.issue_id for block in marker_blocks) != 1
            or any(issue.issue_id in block.issue_refs for block in section.blocks)):
        return None

    issue_quote = issue.source_requirement.replace("\r\n", "\n").strip()
    bound_requirements = set(section.requirement_refs) & set(opening.requirement_refs) & set(issue.requirement_refs)
    for requirement in package.requirements:
        if requirement.requirement_id not in bound_requirements:
            continue
        quote = requirement.text.replace("\r\n", "\n")
        if issue_quote not in (quote.strip(), *(line.strip() for line in quote.splitlines())):
            continue
        source_refs = [ref for ref in requirement.source_refs
                       if ref in opening.source_refs and sources[ref].kind == "tender"]
        scoped = requirement.model_copy(update={"text": quote, "source_refs": source_refs})
        if _instruction(quote, title) and _whole_native(scoped, sources):
            return issue
    return None
