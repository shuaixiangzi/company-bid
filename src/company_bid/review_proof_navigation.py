"""Locate mounted company originals for a single evaluation row."""

from __future__ import annotations

import re
import unicodedata


_LEGAL_PROOF = re.compile(r"营业执照|事业单位法人证书")
_SYSTEM_PROOF = re.compile(r"(?:质量|环境|职业健康安全)(?:管理)?体系证书")
_CERTIFICATE = re.compile(r"[\w（）()·-]{2,45}(?:许可证|资质证书|资格证书|认证证书|认定证书)|高新技术企业证书")
_EXACT_FINANCIAL_PROOF = {"财务审计报告", "审计报告", "资产负债表", "利润表", "现金流量表", "报表附注"}
_OTHER_ENTITY = re.compile(r"联合体|分包|制造商|生产厂家|供应商之外|项目经理|负责人|法定代表人|从业人员|项目组人员|人员(?:资格|资质|证书|要求)")
_NON_PROOF = re.compile(r"样[张表例稿]|示例|模板|目录|(?:申请|续期)(?:申报|说明|材料|表)|(?:证书|证照)(?:清单|截图示例)")
_LEVEL = re.compile(r"(?:特|[一二三四壹贰叁肆甲乙丙丁])级")
_NEGATED = re.compile(r"无需|无须|不必|不用|可免|豁免|免(?:于|予)?(?:交|附|提交|提供)|可不|不需要|不具有|"
                      r"未(?:取得|获得?|持有|附|提交|提供)|不(?:要求|得)(?:具有|持有|提交|提供|附)")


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
    return bool(_LEGAL_PROOF.fullmatch(factor) or _SYSTEM_PROOF.fullmatch(factor) or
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


def mounted_company_proofs(factors, row_sources, mounted, sources, company_name):
    """Return the mounted pages whose document types and association are established.

    The selector gives a location only. Validity, coverage, eligibility and score
    are outside this operation. A historical company-library scan additionally
    requires a direct binding to the evaluated requirement and a named page role.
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
            if not any(_requested(name, factor, criteria, level) for criteria in applicable):
                break
        else:
            matches.setdefault(name, {})[attachment.attachment_id] = paragraph
    # Distinct bundles for the same name require a choice by the reviewer.
    return [(name, next(iter(pages.values()))) for name, pages in matches.items() if len(pages) == 1]
