"""Locate mounted company originals for a single evaluation row."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from docx.text.paragraph import Paragraph

from .models import Attachment
from .review_index_targets import quoted_tender_origins


_LEGAL_PROOF = re.compile(r"营业执照|事业单位法人证书")
_SYSTEM_PROOF = re.compile(r"(?:质量|环境|职业健康安全)(?:管理)?体系证书")
_CERTIFICATE = re.compile(r"[\w（）()·-]{2,45}(?:许可证|资质证书|资格证书|认证证书|认定证书)|高新技术企业证书")
_EXACT_FINANCIAL_PROOF = {"财务审计报告", "审计报告", "资产负债表", "利润表", "现金流量表", "报表附注"}
_OTHER_ENTITY = re.compile(r"联合体|分包|制造商|生产厂家|供应商之外|项目经理|负责人|法定代表人|从业人员|项目组人员|人员(?:资格|资质|证书|要求)")
_NON_PROOF = re.compile(r"样[张表例稿]|示例|模板|目录|(?:申请|续期)(?:申报|说明|材料|表)|(?:证书|证照)(?:清单|截图示例)")
_LEVEL = re.compile(r"(?:特|[一二三四壹贰叁肆甲乙丙丁])级")
_QUALIFICATION_FACTOR = re.compile(r"(?:(?:企业|投标人|响应人|供应商)(?:的)?)?资质(?:要求|条件|证明)?")
_QUALIFICATION_CLAUSE = re.compile(
    r"(?:^|[:：])(?:投标人|响应人|应答人|供应商|企业)(?:必须|应当|应|须|需)?(?:具有|具备|持有)"
    r"(?:有效的?)?(?P<title>[\u4e00-\u9fffA-Za-z0-9·-]{2,45}?)(?P<grade>特|[一二三四壹贰叁肆甲乙丙丁])级"
    r"(?P<bound>(?:及|或)?以上|(?:及|或)?以下)?(?:的)?资质(?:证书)?(?=[。(（,，；;]|$)")
_GRADE_NUMERALS = str.maketrans("壹贰叁肆", "一二三四")
_NEGATED = re.compile(r"无需|无须|不必|不用|可免|豁免|免(?:于|予)?(?:交|附|提交|提供)|可不|不需要|不具有|"
                      r"未(?:取得|获得?|持有|附|提交|提供)|不(?:要求|得)(?:具有|持有|提交|提供|附)")
_PERFORMANCE_FACTOR = re.compile(
    r"(?:(?:投标单位|投标人|响应人|供应商|企业|公司|类似项目)的?"
    r"|(?:拟派)?(?:项目经理|项目负责人|技术负责人)(?:\([^)]*\))?的?)?"
    r"业绩(?:要求|情况|证明|材料|评分)?")
_AUDIT_FACTOR = re.compile(r"财务(?:要求|状况|能力|报告|审计)|(?:财务)?审计报告")
_PERFORMANCE_RULE = re.compile(r"业绩|合同|验收|类似项目|中标通知书")
_AUDIT_RULE = re.compile(r"(?:审计的)?财务(?:会计)?报告|审计报告|资产负债表|现金流量表|利润表")
_AUDIT_CLAUSE = re.compile(r"^(?:\d+(?:\.\d+)*[.、 ]*|[（(][一二三四五六七八九十\d]+[）)]\s*)?"
                           r"财务(?:状况|资格|能力)?要求[：:\s]")
_AUDIT_SUBMISSION = re.compile(r"(?<![无不])(?:须|需|必须|应当?|需要)(?:提供|提交|附)[^。；]{0,120}"
                               r"(?:审计报告|财务(?:会计)?报告|审计机构审计|财务审计|资产负债表)")
_AUDIT_NATIVE_QUOTE = re.compile(
    r"pdf/page\[[1-9]\d*\]/line\[\d+\]; basis=(?P<basis>native_block_text_v1|consecutive_blocks_lf_v1);"
    r" chars\[(?P<start>\d+):(?P<end>\d+)\]; quote_sha256=[0-9a-f]{64}"
    r"(?P<range>; through=pdf/page\[[1-9]\d*\]/line\[\d+\]; blocks=b-[0-9a-f]{24}(?:,b-[0-9a-f]{24})*)?"
)
_AUDIT_FIRST_PAGE = re.compile(r"审计(?:报告|意见)首页|\baudit_first_page\b", re.I)
_AUDIT_CONTINUATION = re.compile(r"\(?续(?:页|表)?\)?$|[_ -]continuation$", re.I)
_AUDIT_STATEMENTS = {"资产负债表", "利润表", "现金流量表"}
_SYSTEM_FAMILY = re.compile(r"体系认证|三体系|管理体系认证|认证证书")
_PROOF_INDEX_TITLES = {"financial_audit": "财务审计证明页索引", "performance_contract": "业绩证明页索引"}
_SYSTEM_KINDS = (("质量", re.compile(r"质量(?:管理)?(?:保证)?体系")),
                 ("环境", re.compile(r"环境(?:管理)?体系")),
                 ("职业健康安全", re.compile(r"职业健康安全(?:管理)?体系")))
_SYSTEM_ROLE = re.compile(r"(?:证书|证照)?(?:独立)?(?:原件(?:副本|正本)?|副本|正本)(?:扫描件?)?|(?:证书|证照)扫描件?|证书原件扫描")


def mounted_system_certificates(factors, mounted, sources):
    """Every mounted management-system certificate for a family evaluation row.

    A row named “体系认证” scores several certificates; one attachment per
    certificate is the page to link, and the certificates are a closed family
    (quality, environment, occupational health and safety).  Only pages whose
    registered name, role and holder are already source-bound are returned.
    """
    factor = _key("".join(factors))
    if not _SYSTEM_FAMILY.fullmatch(factor):
        return []
    found = {}
    for attachment, paragraph in mounted:
        if attachment.synthetic:
            continue
        images = [sources[ref] for ref in attachment.source_refs
                  if sources[ref].sha256 == attachment.sha256 and sources[ref].path == attachment.path]
        if not images:
            continue
        names = {name for source in images for name in _registered_values(source.library_summary or "", "证书名称")}
        if len(names) != 1:
            continue
        name = _key(next(iter(names)))
        kind = next((label for label, pattern in _SYSTEM_KINDS if pattern.search(name)), None)
        if kind is None:
            continue
        if any(source.kind != "company_material" or source.synthetic or _NON_PROOF.search(source.title)
               for source in images):
            continue
        role = {_registered_value(source.library_summary or "", "页面/文件角色") for source in images}
        if len(role) != 1 or not _SYSTEM_ROLE.fullmatch(role.pop()):
            continue
        found.setdefault(kind, []).append((name, paragraph))
    return [(kind, entries[0][1]) for kind, entries in found.items() if len(entries) == 1]


@dataclass(frozen=True)
class MountedPage:
    attachment: Attachment
    role: str
    paragraph: Paragraph


def _key(text):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    text = re.sub(r"((?:质量|环境|职业健康安全)(?:管理)?体系)(?:认证)?(?:证书|证)+", r"\1证书", text)
    return text.replace("管理体系证书", "体系证书")


def requires_mounted_company_proof(factors, details):
    """An explicitly named document must point to the document itself."""
    factor = _key("".join(factors))
    if _LEGAL_PROOF.fullmatch(factor) and details and all(re.fullmatch(
            r"(?:核对|比对|核查)(?:(?:投标人|响应人|供应商)?主体(?:信息|名称)|(?:投标人|响应人|供应商)名称)(?:一致性)?[。.]?",
            _key(detail)) for _, detail in details):
        return False  # the row asks for the company identity entry
    return bool((_QUALIFICATION_FACTOR.fullmatch(factor) and any(_qualification_clause(text) for _, text in details))
                or _LEGAL_PROOF.fullmatch(factor) or _SYSTEM_PROOF.fullmatch(factor) or
                _CERTIFICATE.fullmatch(factor) or factor in _EXACT_FINANCIAL_PROOF or
                (_OTHER_ENTITY.search(factor) or _NEGATED.search(factor)) and _LEGAL_PROOF.search(factor))


def _registered_values(summary, label):
    pattern = r"(?:^|\|)\s*" + re.escape(label) + r"\s*[：:]\s*([^|]+)"
    return {value.strip() for value in re.findall(pattern, summary) if value.strip()}


def _registered_value(summary, label):
    matches = _registered_values(summary, label)
    return next(iter(matches)) if len(matches) == 1 else ""


def _proof_name(name, company_name):
    name = _key(name).removeprefix(_key(company_name)).lstrip("-·:")
    if re.fullmatch(r"(?:企业)?营业执照(?:正本|副本|扫描件|复印件)?", name):
        return "营业执照"
    name = re.sub(r"(?<=证书)(?:正本|副本|扫描件|复印件)$|(?<=许可证)(?:正本|副本|扫描件|复印件)$", "", name)
    name = re.sub(r"^ISO\d+(?=(?:质量|环境|职业健康安全))", "", name, flags=re.I)
    if (_LEGAL_PROOF.fullmatch(name) or _SYSTEM_PROOF.fullmatch(name) or
            _CERTIFICATE.fullmatch(name) or name in _EXACT_FINANCIAL_PROOF):
        if not _OTHER_ENTITY.search(name) and not _NON_PROOF.search(name):
            return name
    return ""


def _page_type(attachment, source, company_name):
    summary = source.library_summary or ""
    holders = {_key(holder) for label in ("证书持有人", "持证单位", "证书主体", "材料主体")
               for holder in _registered_values(summary, label)}
    if holders - {_key(company_name)}:
        return ""
    labels = (source.title, *_registered_values(summary, "证书名称"))
    names = {_proof_name(label, company_name) for label in labels} - {""}
    attachment_name = _proof_name(attachment.title, company_name)
    if any(_LEGAL_PROOF.search(label) and not _proof_name(label, company_name) for label in (*labels, attachment.title)):
        return ""  # an unrecognized qualifier on a registration document may name a different holder
    if len(names) == 1 and (not attachment_name or attachment_name in names):
        return next(iter(names))
    return ""


def _requested(name, factor, criteria, level):
    pattern = re.escape(name)
    if level and name.endswith("资质证书"):
        pattern = re.escape(name[:-4]) + "(?:" + re.escape(level) + ")?资质证书"
    if _NEGATED.search(factor) or any(_NEGATED.search(clause) and (name in clause or re.search(pattern, clause))
                                      for clause in re.split(r"[。；;，,]", criteria)):
        return False
    if re.fullmatch(pattern, factor):
        return not (criteria and _NEGATED.search(criteria) and not re.search(pattern, criteria))
    if name in _EXACT_FINANCIAL_PROOF:
        return False  # report/statement descriptions may refer to several years or parts of a package
    prefix = r"(?:^|[，,、；;。:：(（]|(?:具有|持有|具备|提交|提供|附有|附上|出具|颁发的|有效的?))"
    return bool(re.search(prefix + pattern, criteria))


def _qualification_clause(text):
    text = _key(text)
    if _OTHER_ENTITY.search(text) or _NEGATED.search(text) or len(_LEVEL.findall(text)) != 1:
        return None
    match = _QUALIFICATION_CLAUSE.search(text)
    if not match:
        return None
    return (match["title"], match["grade"].translate(_GRADE_NUMERALS),
            (match["bound"] or "").lstrip("及或"))


def qualification_bindings(factors, row_sources, requirements, sources):
    """Bridge an evaluation row to its independently quoted qualification clause in the same tender."""
    if not _QUALIFICATION_FACTOR.fullmatch(_key("".join(factors))) or not row_sources:
        return {}
    demands = {_qualification_clause(text) for _, text in row_sources}
    if len(demands) != 1 or not (demand := demands.pop()):
        return {}
    origins = set()
    for rid, _ in row_sources:
        req = requirements[rid]
        row_origins = quoted_tender_origins(req.text, req.source_refs, sources)
        if len(row_origins) != 1:
            return {}
        origins.update(row_origins)
    if len(origins) != 1:
        return {}
    bindings = {rid for rid, _ in row_sources}
    bindings.update(req.requirement_id for req in requirements.values()
                    if req.mandatory and req.category == "qualification" and req.response_mode == "attachment"
                    and _qualification_clause(req.text) == demand
                    and quoted_tender_origins(req.text, req.source_refs, sources) == origins)
    return dict.fromkeys(bindings, demand[0] + "资质证书")


def mounted_company_proofs(factors, row_sources, mounted, sources, company_name, *, qualification_rules=None):
    """Return the mounted pages whose document types and association are established.

    The selector gives a location only. Validity, coverage, eligibility and score
    are outside this operation. A historical company-library scan additionally
    requires a named page role and a binding to the row or its authenticated
    qualification clause. The grade stated on a certificate is never scored here.
    """
    factor = _key("".join(factors))
    if _OTHER_ENTITY.search(factor) or re.fullmatch(
            r"(?:投标人|响应人|供应商)名称", factor):
        return []
    texts = [(requirement, _key(criteria)) for requirement, criteria in row_sources]
    if any(_OTHER_ENTITY.search(criteria) for _, criteria in texts):
        return []
    matches = {}
    for attachment, paragraph in mounted:
        if attachment.synthetic or _NON_PROOF.search(attachment.title):
            continue
        images = [sources[ref] for ref in attachment.source_refs if sources[ref].sha256 == attachment.sha256 and
                  sources[ref].path == attachment.path]
        roles = {role for source in images for role in _registered_values(source.library_summary or "", "页面/文件角色")}
        names = {_page_type(attachment, source, company_name) for source in images}
        if len(roles) > 1 or len(names) != 1 or not (name := next(iter(names))):
            continue
        for source in images:
            if (source.kind != "company_material" or source.synthetic or _NON_PROOF.search(source.title) or
                    source.provenance not in {"original", "user_authorized_fact", "derived_from_bid"}):
                break
            summary = source.library_summary or ""
            role = _registered_value(summary, "页面/文件角色")
            archived = source.provenance == "derived_from_bid"
            if _NON_PROOF.search(role):
                break
            if name in _EXACT_FINANCIAL_PROOF:
                if _key(role) != name:
                    break
            elif (attachment.page_count > 1 or archived or role) and not re.fullmatch(
                    r"(?:证书|证照)?(?:独立)?(?:原件(?:副本|正本)?|副本|正本)(?:扫描件?)?|(?:证书|证照)扫描件?", role):
                break
            level = _key(_registered_value(summary, "资质/职称等级"))
            level = level if _LEVEL.fullmatch(level) else ""
            applicable = [criteria for req, criteria in texts if req in attachment.requirement_refs or
                          not archived and _LEGAL_PROOF.fullmatch(name)]
            qualification_match = qualification_rules and any(
                qualification_rules.get(rid) == name for rid in attachment.requirement_refs)
            if not qualification_match and not any(_requested(name, factor, criteria, level) for criteria in applicable):
                break
        else:
            matches.setdefault(name, {})[attachment.attachment_id] = paragraph
    # Distinct bundles for the same name require a choice by the reviewer.
    return [(name, next(iter(pages.values()))) for name, pages in matches.items() if len(pages) == 1]


def proof_index_kind(factors, row_sources):
    """Identify an explicit company proof row, independently of any candidate."""
    factor = _key("".join(factors))
    criteria = [_key(text) for _, text in row_sources]
    if _OTHER_ENTITY.search(factor) or any(_OTHER_ENTITY.search(text) or _NEGATED.search(text) for text in criteria):
        return None
    if _AUDIT_FACTOR.fullmatch(factor) and any(_AUDIT_RULE.search(text) for text in criteria):
        return "financial_audit"
    if _PERFORMANCE_FACTOR.fullmatch(factor) and any(_PERFORMANCE_RULE.search(text) for text in criteria):
        return "performance_contract"
    return None


_PERSON_PERFORMANCE_FACTOR = re.compile(
    r"(?:拟派)?(?:项目经理|项目负责人|技术负责人)(?:\([^)]*\))?的?"
    r"业绩(?:要求|情况|证明|材料|评分)?")


def person_performance_index_kind(factors, row_sources):
    """A manager's personal performance row still needs a filing entry.

    ``proof_index_kind`` deliberately refuses a person row: no company
    certificate can prove one individual's record.  The attached contract pages
    are nevertheless the only place the row can be checked, so it points at the
    same mounted page index and keeps the person-specific evidence pending.
    """
    factor = _key("".join(factors))
    if not _PERSON_PERFORMANCE_FACTOR.fullmatch(factor):
        return None
    criteria = [_key(text) for _, text in row_sources]
    if not criteria or any(_NEGATED.search(text) for text in criteria):
        return None
    if not any(_PERFORMANCE_RULE.search(text) for text in criteria):
        return None
    return "performance_contract"


def _audit_index_page_label(sources):
    from .rendering import _AUDIT_PAGES

    labels = set()
    for source in sources:
        title = unicodedata.normalize("NFKC", source.title).strip()
        if _NON_PROOF.search(title) or _NEGATED.search(title):
            continue
        continued = _AUDIT_CONTINUATION.search(title)
        role_title = title[:continued.start()].rstrip() if continued else title
        if _AUDIT_FIRST_PAGE.search(role_title) and not continued:
            labels.add("审计报告首页")
            continue
        role = next((label for pattern, label in _AUDIT_PAGES if re.search(pattern, role_title, re.I)), "")
        if role and continued:
            role = role.removesuffix("页") + "续页"
        if role:
            labels.add(role)
    return next(iter(labels)) if len(labels) == 1 else "页别待核"


def mounted_proof_indexes(mounted, sources, *, performance_report=None):
    """Inventory audit and contract proof pages actually embedded in the bid."""
    from .rendering import _attachment_group
    from .review_document import _performance_page_label, _present_performance_page, performance_group_pages

    indexes = {}
    seen = set()
    reviewed = performance_group_pages(performance_report)
    for attachment, paragraph in mounted:
        if attachment.synthetic or attachment.attachment_id in seen or _NON_PROOF.search(attachment.title):
            continue
        direct = {ref: sources[ref] for ref in attachment.source_refs if
                  sources[ref].sha256 == attachment.sha256 and sources[ref].path == attachment.path}
        categories = {source.library_category for source in direct.values()}
        if len(categories) != 1 or any(source.synthetic or source.kind not in {"company_material", "attachment"} or
                source.provenance not in {"original", "user_authorized_fact", "derived_from_bid"} for source in direct.values()):
            continue
        kind = next(iter(categories))
        if kind not in _PROOF_INDEX_TITLES:
            continue
        group = _attachment_group(attachment)
        if kind == "financial_audit":
            role = _audit_index_page_label(direct.values())
        else:
            page = reviewed.get(group, {}).get(attachment.page_index)
            if page and page.get("image_sha256") == attachment.sha256:
                role = page["label"]
            else:
                label, roles, pending = _performance_page_label(attachment, direct.values())
                role = _present_performance_page({"label": label, "roles": roles, "pending_roles": pending})["label"]
        indexes.setdefault(kind, {}).setdefault(group, []).append(
            MountedPage(attachment, role, paragraph))
        seen.add(attachment.attachment_id)
    return indexes


def _financial_clause(package, groups):
    """Use a uniquely scoped, exact N5 qualification quote common to the mounted groups."""
    from .review_document import _location
    from .review_index_targets import quoted_tender_origins

    candidates = [item for item in package.requirements if item.category == "qualification" and item.mandatory
                  and _AUDIT_CLAUSE.match(item.text)]
    if len(candidates) != 1:
        return None
    clause, = candidates
    text = "".join(line.strip() for line in clause.text.splitlines())
    if len(text) > 360 or not _AUDIT_SUBMISSION.search(text) or not all(
            clause.requirement_id in page.attachment.requirement_refs for pages in groups.values() for page in pages):
        return None
    sources = {source.source_id: source for source in package.sources}
    project_origins = {(source.path, source.sha256) for ref in package.project.source_refs if
                       (source := sources[ref]).kind == "tender" and source.provenance == "original" and not source.synthetic}
    locations = {}
    for ref in clause.source_refs:
        source = sources[ref]
        identity = (source.path, source.sha256)
        scope = _AUDIT_NATIVE_QUOTE.fullmatch(source.locator)
        if (identity not in project_origins or source.kind != "tender" or source.provenance != "original" or source.synthetic
                or source.path.suffix.lower() != ".pdf" or not scope or int(scope["end"]) - int(scope["start"]) != len(clause.text)
                or (scope["basis"] == "consecutive_blocks_lf_v1") != bool(scope["range"])
                or not quoted_tender_origins(clause.text, [ref], sources)):
            return None
        locations[(*identity, source.locator)] = _location(source)
    if len(locations) != 1:
        return None
    return text, next(iter(locations.values()))


def write_mounted_proof_index(document, kind, groups, style, *, package, title_bookmark, image_bookmark, start_on_new_page):
    from .rendering import _field, _font, _format_table, _plain

    heading = _plain(document, _PROOF_INDEX_TITLES[kind], style, size=style.heading_pt[1], bold=True, keep_next=True)
    if start_on_new_page:
        heading.paragraph_format.page_break_before = True
    title_bookmark(heading)
    note = ("按资格和评分条款分别核对原图中的项目范围、凭证条件和日期。见《办理与诊断附录》业绩逐包核验。"
            if kind == "performance_contract" else "按招标要求核适用年度、审计意见、签署、财务报表及报告完整性。")
    _plain(document, note, style, size=style.table_pt, keep_next=True)
    clause = _financial_clause(package, groups) if kind == "financial_audit" else None
    if clause:
        text, location = clause
        _plain(document, f"完整财务要求｜{location}（采购原件物理页）", style, size=style.table_pt, bold=True, keep_next=True)
        _plain(document, text, style, size=style.table_pt, keep_next=True)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "证明组", "证明页及投标文件页码"
    for pages in groups.values():
        group_cell, page_cell = table.add_row().cells
        group_cell.text = pages[0].attachment.title
        # Audit attachments are collected when the image is emitted, after the
        # renderer has ordered the report and statement pages in the body.
        ordered = pages if kind == "financial_audit" else sorted(pages, key=lambda item: item.attachment.page_index)
        previous_role = ""
        for position, item in enumerate(ordered):
            if clause and previous_role in _AUDIT_STATEMENTS and item.role == previous_role + "续页":
                _font(paragraph.add_run("　｜　"), name=style.font_family, size=style.table_pt)
            else:
                paragraph = page_cell.add_paragraph() if position else page_cell.paragraphs[0]
            sheet = item.attachment
            label = item.role if kind == "financial_audit" else f"{sheet.page_index}/{sheet.page_count} {item.role}"
            _font(paragraph.add_run(label + "　"), name=style.font_family, size=style.table_pt)
            _field(paragraph, f"PAGEREF {image_bookmark(item.paragraph)} \\h", font=style.font_family, size=style.table_pt)
            previous_role = item.role
    _format_table(document, table, [3.5, 5.0], style)

