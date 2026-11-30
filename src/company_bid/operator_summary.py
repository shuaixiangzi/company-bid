"""Source-bound priority actions for the review checklist."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from .decision_trace import decisions_active, record_decision
from .preparation_rules import manual_signing_submission
from .project_answers import _ROLE_VALUES, _signing_proof_roles
from .project_questions import build_project_questions
from .signing_review import signing_exemption_clauses

if TYPE_CHECKING:
    from .models import DocumentPackage


_PROOF_SECTIONS = {
    "qualification": re.compile(r"(?:企业|公司|单位)?(?:资质|资格审查|财务(?:要求)?|信誉(?:要求)?|信用)(?:材料|证明|资料|审查|要求)?$"),
    "performance": re.compile(r"(?:往年|类似|项目|(?:响应人|投标人|供应商))?业绩(?:材料|证明|资料|要求|统计表|汇总表|一览表)?(?:\(后附业绩材料\))?$"),
    "honors": re.compile(r"(?:企业|公司|单位|投标人)?(?:获奖荣誉|获奖|荣誉|奖项)(?:材料|证明|资料|证书|评分|一览表)?$"),
    "personnel": re.compile(r"(?:拟派|项目组|项目)?人员(?:要求材料|材料|配置|配置表|表|证明|资料)(?:核对)?$|拟派负责人及用工资料核对"),
}
_PRICE_FORM = re.compile(r"(?:投标|响应|采购|应答)?(?:(?:总)?报价|总价)(?:一览|汇总|明细)?表$|(?:分项|分项费用|设备|服务|货物)(?:投标)?(?:报价|价格)(?:明细|汇总)?表$|开标一览表$")
_AGENT_FORM = re.compile(r"(?:法定代表人|法人代表|单位负责人)?授权(?:委托)?书$")
_ID_FORM = re.compile(r"(?:法定代表人|法人代表|单位负责人)身份证明(?:书)?$")
_SIGN_BLANK = re.compile(r"(?:签字|签署|签名|加盖|签章|盖章|盖单位章|公章)")
_NO_SIGN = re.compile(r"(?:不要求|无需|无须|不必|不需(?:要)?|不得|禁止)(?:再|另行|纸质|手写)?(?:签字|签署|签名|签章|盖章)")
_BID_FILE = r"(?:投标|响应|报价|应答)(?:文件|书|函)"
_SUBMISSION = re.compile(rf"(?:递交|提交|送达|上传)(?:最终|电子)?{_BID_FILE}|{_BID_FILE}.{{0,16}}(?:递交|提交|送达|上传)|(?:投标|响应|递交|提交|截标)截止")
_SUBMISSION_CONTEXT = re.compile(r"(?:不予退还|提出异议|签订合同|成交通知|履约保证金|评审结果|不足三家|终止采购|可以修改或撤回)")
_NO_PROOF = re.compile(r"(?:不要求|无需|无须|不必|不需(?:要)?|免予|免于|不适用|不得|禁止)(?:再|另行|重复)?(?:提供|提交|附上?|列出|填报|填写|出具|核对)?")
_BID_EVIDENCE = re.compile(r"营业执照|法人证书|资质(?:证书|等级)|许可证|审计报告|财务报表|信用中国|信誉要求|信用信息")
_PERFORMANCE = re.compile(r"业绩(?:证明|要求|材料|资料)|(?:类似|同类|同等)项目|(?:响应|投标)单位业绩|有效业绩|业绩(?:统计|汇总|一览)表")
_HONORS = re.compile(r"获奖荣誉|(?:获奖|荣誉)(?:证书|证明|材料|文件|评分)|奖项(?:证书|证明|材料|评分)")
_PRICE_TERM = re.compile(r"(?:应|须|需|必须)(?:当)?(?:按[^。；]{1,35})?(?:在[^。；]{1,20}中)?(?:填报|填写|提交|提供|注明|报送)(?:[^。；]{0,14})(?:报价|含税价|税率)|(?:报价有效期|报价方式|最高限价).{0,40}(?:为|：|:|一致|低于)|本项目采用(?:采用)?一次报价")
_PRICE_FIELD = re.compile(r"报价|总价|单价|分项价|价格|税率|税额|标价|金额|费率|合计")
_PRICE_AMOUNT = re.compile(r"报价|总价|单价|分项价|价格|标价|金额|合计")
_CAP = re.compile(r"(?:本项目|本标段)暂估价(?P<amount>[0-9]+(?:\.[0-9]+)?)(?P<unit>万元|元)\((?P<tax>不含税|含税)\)[，,](?:采购人|招标人)只接受小于暂估价的报价[，,]否则视为无效报价")
_SELECTED_CAP = re.compile(r"☑(?:其他类)?限价[:：](?:严格)?(?:低|小)于(?P<tax>不含税|含税)(?P<amount>[0-9]+(?:\.[0-9]+)?)(?P<unit>万元|元)(?=$|[。；;□☐☑])")
_TAX_RATE = re.compile(r"(?:须|应|需|必须)[^。；;!?！？\n]{0,35}(?:注明|标明|列明)税率")
_TAX_BASIS = re.compile(r"(?<!不)(?<!不包)(?<!不计)(?:不?(?:包含|含)(?:增值)?税)")
_MONEY_UNIT = re.compile(r"(?<![一-鿿])(?:人民币)?(万元|元)(?![一-鿿/])")
_PRICE_DETAIL = re.compile(r"分项|明细|^(?:设备|服务|货物)(?:投标)?(?:报价|价格)")
_QUOTE_HASH = re.compile(r"(?:^|;\s*)quote_sha256=([a-f0-9]{64})(?=;|$)")
_VALIDITY_SUBJECT = r"(?P<subject>响应|投标|应答)(?:文件)?有效期"
_VALIDITY_EQUAL = (
    re.compile(rf"报价有效期(?:应当|应|须|必须)?(?:与|同){_VALIDITY_SUBJECT}(?:应|须)?(?:保持|相)?一致"),
    re.compile(rf"{_VALIDITY_SUBJECT}(?:应当|应|须|必须)?(?:与|同)报价有效期(?:应|须)?(?:保持|相)?一致"),
)
_VALIDITY_ORIGIN = re.compile(rf"(?:{_VALIDITY_SUBJECT})(?:为|是|[:：\t]|\s)*$")
_VALIDITY_START = re.compile(r"(?:(?:自|从|以)\s*(?P<event>[\u4e00-\u9fff]{2,28}?)(?:时\s*)?(?:之)?日(?:期)?\s*(?:起|开始)|"
                             r"(?:自|从)\s*(?P<time_event>[\u4e00-\u9fff]{2,28}?)(?:时间|时点)\s*起)"
                             r"\s*(?:计算)?\s*(?:[0-9０-９一二三四五六七八九十百零两]+\s*(?:个?日历日|个工作日|日|天|个月|年)(?:内\s*有效)?)?")
_VALIDITY_EVENTS = {
    "截止": re.compile(r"(?:(?:投标|响应|应答|报价)(?:文件)?)?(?:递交|提交|送达|上传|接收)?截止(?:日期)?|截标"),
    "开标": re.compile(r"(?:公开)?开标"),
    "评审": re.compile(r"(?:采购|投标|响应|评标委员会)?评审|评标"),
    "递交": re.compile(r"(?:(?:投标|响应|应答|报价)(?:文件)?)?(?:递交|提交|送达|上传)"),
}
_DEVIATION_FORM = r"(?:商务(?:条款)?|合同条款)(?:偏离|偏差)(?:对照)?表"
_DEVIATION_TABLE = re.compile(_DEVIATION_FORM)
_DEVIATION_ACTOR = r"(?:响应人|投标人|供应商|应答人)"
_DEVIATION_CONTRACT = r"(?:(?:招标|采购|询比)文件(?:中|所附)的?)?合同(?:条款)?"
_DEVIATION_RULE = re.compile(
    rf"(?:(?:如果|若|如|当|凡)?{_DEVIATION_ACTOR}?对{_DEVIATION_CONTRACT}|{_DEVIATION_CONTRACT}(?:如果|若|如))"
    r"(?:有|存在|提出)(?:任何)?(?:异议|偏离)(?:的|时)?[,，:]"
    rf"(?:则)?{_DEVIATION_ACTOR}?(?:均)?(?:应当|应|须|必须|需)(?P<action>[^。！？；;]{{1,100}})")
_DEVIATION_OPERATION = re.compile(r"填写|填报|填列|列明|列入|提交|递交")
_DEVIATION_BID_STAGE = re.compile(r"(?:随(?:标|投标|响应)|(?:投标|响应|应答)(?:文件|时|截止)|(?:招标|询比|采购)文件(?:中|所)?(?:提供|附))")
_DEVIATION_REVIEW_STAGE = re.compile(r"(?:投标|响应|应答|评审|评价|开标)(?:文件|截止|时|前|阶段)")
_DEVIATION_CONTRACT_STAGE = re.compile(r"(?:中标|成交|定标)后|(?:合同)?(?:签约|签署|签订)(?:时|前|后|阶段|过程)")
_DEVIATION_SCORING = re.compile(r"评分(?:标准|规则|细则)|计分规则|[得扣加][0-9一二三四五六七八九十]+(?:\.\d+)?分")
_DEVIATION_OMISSION = re.compile(rf"(?:未|不)(?:按要求)?(?:提交|递交|报送)(?:该表|本表|{_DEVIATION_FORM})")
_DEVIATION_EXCEPTION = re.compile(r"无需|无须|不要求|不必|免予|不适用|除外|例外|不得(?:提交|递交|填写)|"
                                  r"(?:无异议|无偏离).{0,12}(?:(?:仍|也|亦)?(?:应|须)|填写|填报)")
_DEVIATION_LOT = re.compile(r"(?:第[一二三四五六七八九十\d]+|[A-Z0-9]+)(?:标段|包件)|(?:标段|包件)[一二三四五六七八九十\dA-Z]+")
_CONTACTS = {"personnel": "本项目人员安排及人事经办人", "signing": "本次签署人及用章经办人",
             "quotation": "负责本次报价的经办人", "qualification": "公司资质及证明材料经办人",
             "performance": "业绩档案经办人", "honors": "获奖证明档案经办人", "submission": "本次递交经办人",
             "contract_deviation": "本项目商务及合同经办人"}

_QUOTATION_SIGNALS = {
    "tax_amount": re.compile(r"税额|税金"),
    "tax_rate": re.compile(r"税率"),
    "spreadsheet": re.compile(r"excel|xlsx?|电子表格|表格文件", re.I),
    "software_export": re.compile(r"(?:配套|计价|造价|报价)软件|软件(?:版|文件|格式)"),
    "price_cap": re.compile(r"限价|暂估价"),
    "price_validity": re.compile(r"(?:报价|投标|响应|应答)(?:文件)?有效期"),
    "quote_separation": re.compile(r"(?:不带|不含|不得列入|不要列入)商务报价"),
}


def _compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def quotation_signals(text):
    """Use observable wording cues to find a lost distinction during review."""
    text = _compact(text)
    return [signal for signal, pattern in _QUOTATION_SIGNALS.items() if pattern.search(text)]


def _form_title(text):
    return re.sub(r"^(?:第[一二三四五六七八九十\d]+章|\d+(?:\.\d+)*[.、]?)", "", _compact(text)).rstrip(":")


def _unique_values(values):
    return list(dict.fromkeys(values))


def _source_texts(elements):
    for element in elements:
        if element.kind == "paragraph":
            yield from element.source_texts


class _OperatorSummary:
    def __init__(self, package, catalog):
        self.package = package
        self.catalog = catalog
        self.sources = catalog["sources"]
        self.requirements = catalog["requirements"]
        self.current = {rid: requirement for rid, requirement in self.requirements.items()
                        if all(self.is_tender(ref) for ref in requirement.source_refs)}
        self.visible = {section.section_id: section for section in package.sections
                        if section.document_role == "response" and section.render_body}
        self.issues = {issue.issue_id: issue for issue in package.issues}
        self.actions = {action.action_id: action for action in package.review_actions}
        self.items = []
        self.quote_sizes = {entry["display_id"]: len(entry["text"]) for entry in catalog["entries"]}
        raw = package.model_dump(mode="json", include={"sources", "facts", "sections", "requirements", "attachments", "issues"})
        raw["tables"] = [block["table"] for section in raw["sections"] for block in section["blocks"] if block["kind"] == "table"]
        raw["requirements"] = [item for item in raw["requirements"] if item["requirement_id"] in self.current]
        self.questions = {row["key"]: row for row in build_project_questions(raw)}

    def is_tender(self, ref):
        source = self.sources[ref]
        return source.kind == "tender" and source.provenance in {"original", "synthetic"}

    def refs(self, rids):
        return _unique_values(ref for rid, requirement in self.current.items()
                              if rid in rids for ref in requirement.source_refs)

    def issue_ids(self, rids, sections=()):
        return {issue.issue_id for issue in self.issues.values()
                if issue.section_id in sections or set(issue.requirement_refs) <= rids}

    def action_ids(self, rids):
        return {action.action_id for action in self.actions.values()
                if set(action.requirement_refs) <= rids and all(self.is_tender(ref) for ref in action.source_refs)}

    def sections(self, pattern):
        return {sid for sid, section in self.visible.items() if pattern.fullmatch(_form_title(section.title))}

    def destinations(self, sections, *, cover=False):
        labels = []
        for sid, section in self.visible.items():
            if sid not in sections:
                continue
            title = " ".join(section.title.split()).rstrip("：:")
            if len(title) > 45:
                continue
            if cover and sid == self.package.prescribed_cover_section_id:
                title += "（封面）"
            labels.append(title)
            for block in section.blocks:
                if block.kind == "table" and len(block.table.title) <= 45 and block.table.title != section.title:
                    labels.append("表《" + block.table.title + "》")
        return _unique_values(labels)

    def proof_candidates(self, rids):
        return _unique_values(ref for attachment in self.package.attachments
                              if set(attachment.requirement_refs) & rids
                              for ref in attachment.source_refs if self.sources[ref].kind in {"company_material", "attachment"}
                              and self.sources[ref].provenance in {"original", "derived_from_bid", "synthetic"})

    def add(self, key, title, rids, *, available=(), next_steps=(), sections=(), issue_ids=(),
                action_ids=(), primary_rids=(), evidence_refs=(), cover=False, fallback=None, source_only=False,
                destinations=(), basis_refs=()):
        # Mixed issues remain completely navigable even when several requirements
        # share the same original row. No source text moves into the digest.
        selected_issues = [issue for ident, issue in self.issues.items() if ident in issue_ids
                           and set(issue.requirement_refs) <= self.current.keys()]
        selected_actions = [action for ident, action in self.actions.items() if ident in action_ids]
        if not (selected_issues or selected_actions or source_only) or not rids or not next_steps:
            if decisions_active() and rids:
                record_decision("N6", "operator_summary_item", key, "excluded",
                                "no_action_steps" if not next_steps else "no_eligible_action_or_issue",
                                requirement_ids=sorted(rids), candidate_issue_ids=sorted(issue_ids),
                                candidate_action_ids=sorted(action_ids), source_only=source_only)
            return
        qids = self.catalog["quote_ids"]
        requirement_qids = self.catalog["requirement_quote_ids"]
        matched = [rid for rid in self.current if rid in rids]
        all_rids = _unique_values([*matched, *(rid for task in [*selected_issues, *selected_actions]
                                               for rid in task.requirement_refs)])
        direct = list(primary_rids) or matched
        contexts = [context for action in selected_actions for context in action.source_scope_contexts
                    if self.is_tender(context.source_ref)]
        quotes = _unique_values([*(requirement_qids[rid] for rid in all_rids),
                                 *(qids[task.source_requirement] for task in [*selected_issues, *selected_actions]),
                                 *(qids[context.text] for context in contexts)])
        direct_quotes = _unique_values(requirement_qids[rid] for rid in direct if rid in self.current)
        readable_quotes = [qid for qid in direct_quotes if self.quote_sizes[qid] <= 650]
        self.items.append({"key": key, "title": title, "contact": _CONTACTS[key],
                           "available": list(available), "next_steps": list(next_steps),
                           "destinations": list(destinations) or self.destinations(sections, cover=cover) or [fallback or "逐项清单中的对应事项"],
                           "issue_ids": [issue.issue_id for issue in selected_issues],
                           "action_ids": [action.action_id for action in selected_actions], "requirement_ids": all_rids,
                           "primary_quote_ids": (readable_quotes or direct_quotes)[:4],
                           "primary_source_refs": _unique_values(ref for rid in direct if rid in self.current
                                                                for ref in self.current[rid].source_refs)[:4],
                           "quote_ids": quotes,
                           "source_refs": _unique_values([*self.refs(set(all_rids)), *(ref for action in selected_actions
                                                                                   for ref in action.source_refs),
                                                          *(context.source_ref for context in contexts), *basis_refs]),
                           "evidence_source_refs": _unique_values(evidence_refs),
                           **({"retain_in_l1": True} if source_only and key == "quotation" else {})})
        if decisions_active():
            item = self.items[-1]
            record_decision("N6", "operator_summary_item", key, "selected", "eligible_source_and_steps",
                            requirement_ids=all_rids, source_refs=item["source_refs"], issue_ids=item["issue_ids"],
                            action_ids=item["action_ids"], next_step_count=len(next_steps),
                            action_wording_signals=quotation_signals("".join(next_steps)) if key == "quotation" else (),
                            quote_ids=item["quote_ids"], primary_quote_ids=item["primary_quote_ids"],
                            section_ids=sorted(sections), destination_count=len(item["destinations"]))


def _confirmed_answer(summary, key):
    """Read only the authenticated N5 answer facts, never names from proofs."""
    label = {"manager_name": "本项目拟派负责人", "employer": "本项目填报的用工主体",
             "signer_role": "本项目拟采用的签署方式", "agent_name": "本项目拟任授权代理人"}[key]
    matches = []
    for fact in summary.package.facts:
        if fact.label != label or not fact.fact_id.startswith(f"PROJECT-ANSWER-{key}-"):
            continue
        refs = [summary.sources[ref] for ref in fact.source_refs]
        if not any(ref.kind == "manual_input" and ref.provenance == "manual_input" and
                   ref.locator == "本项目写标前补录" and ref.source_id == "F-REVIEW-" + ref.sha256 for ref in refs):
            continue
        compact = " ".join(fact.value.split())
        if len(compact) <= 80 and not re.search(r"[A-Za-z]:[\\/]|https?://|\.local[\\/]", compact):
            matches.append((compact, fact.source_refs))
    if len(matches) == 1:
        return matches[0]
    return None, []


def _scoped_notes(summary, rids, relevant_keys):
    """Return structured current-project questions and their outstanding items."""
    questions = [summary.questions[key] for key in relevant_keys if key in summary.questions]
    known = {rid for question in questions for rid in question["requirement_ids"]}
    issue_ids = {ident for question in questions for ident in question["issue_ids"]}
    return known | rids, issue_ids


def _personnel_summary(summary):
    keys = ("manager_name", "employer", "payment_evidence")
    rids, support = _scoped_notes(summary, set(), keys)
    if not rids:
        return
    manager = summary.questions.get("manager_name", {})
    employer = summary.questions.get("employer", {})
    payment = summary.questions.get("payment_evidence", {})
    conditions = payment.get("conditions", {})
    has_alternatives = any(summary.questions.get(key, {}).get("conditions", {}).get("ambiguous_assignment_scope") for key in keys)
    name, name_refs = _confirmed_answer(summary, "manager_name") if not has_alternatives else (None, [])
    company, company_refs = _confirmed_answer(summary, "employer") if not has_alternatives else (None, [])
    available = []
    if name and manager:
        available.append(f"本次已填拟派负责人“{name}”。")
    if company and employer:
        available.append(f"本次已填用工主体“{company}”，人员关系待核。")
    proof_ids = set(payment.get("requirement_ids", ()))
    registrations = [e["source_ref"] for e in payment.get("evidence_refs", ()) if e["kind"] == "reviewed_registration"]
    current_payment = [ref for ref in summary.proof_candidates(proof_ids)
                       if summary.sources[ref].kind == "attachment" and ref == "F-PAYMENT-" + summary.sources[ref].sha256]
    if current_payment:
        available.append("已收到本次补充的社保原件，缴费字段及适用性待核。")
    elif registrations:
        available.append("已定位参保登记页，实际缴费凭证待核对或补齐。")
    steps = []
    if has_alternatives:
        steps.append("分别确认各岗位或标段的拟派人员及所需证明。")
    elif manager:
        steps.append("按本次拟派人员核对资格及证明。" if name else "先确定本次拟派负责人，再核对其个人证明及承诺。")
    if payment:
        window, count = conditions.get("window_days"), conditions.get("minimum_payments")
        terms = []
        if not conditions.get("source_conflict"):
            if window:
                terms.append(f"正式递交截止日前 {window} 日内")
            if count:
                terms.append(f"至少实缴 {count} 次")
        steps.append("核对本人、缴费单位和实缴日期，并补齐实缴原件" + ("（" + "，".join(terms) + "）" if terms else "") + "。")
        if "deadline" in summary.questions and summary.questions["deadline"]["value"] is None:
            steps.append("以正式公告或澄清确认递交截止时点，再核算缴费窗口。")
    elif employer:
        steps.append("核对并填报拟派人员的实际用工主体。")
    sections = summary.sections(_PROOF_SECTIONS["personnel"])
    # Specific issue links can identify a named person field in a shared form.
    sections.update(summary.issues[i].section_id for i in support if i in summary.issues)
    support |= summary.issue_ids(rids, sections & summary.sections(_PROOF_SECTIONS["personnel"]))
    summary.add("personnel", "确定拟派人员并核对社保" if payment else "确定本次拟派人员", rids,
                available=available, next_steps=steps, sections=sections, issue_ids=support,
                action_ids=summary.action_ids(rids), primary_rids=[*payment.get("requirement_ids", ()), *manager.get("requirement_ids", ())],
                evidence_refs=[*name_refs, *company_refs, *registrations, *current_payment])


def _signing_summary(summary):
    route = summary.questions.get("signer_role", {})
    allowed = route.get("conditions", {}).get("allowed_roles", [])
    route_rids = set(route.get("requirement_ids", ()))
    if not route_rids:
        return
    value, refs = _confirmed_answer(summary, "signer_role")
    role = next((item for item in allowed if value == _ROLE_VALUES[item]), None) or route.get("value")
    applicable = [role] if role else allowed
    agent, agent_refs = _confirmed_answer(summary, "agent_name") if role == "agent" else (None, [])
    proofs = {rid: _signing_proof_roles(summary.current[rid].text) for rid in route_rids}
    proof_roles = {branch for value in proofs.values() for branch in value}.intersection(applicable)
    agent_sections = summary.sections(_AGENT_FORM) if "agent" in proof_roles or agent else set()
    id_sections = summary.sections(_ID_FORM) if "legal_representative" in proof_roles else set()
    sections = agent_sections | id_sections
    for sid, section in summary.visible.items():
        section_rids = route_rids.intersection(section.requirement_refs)
        if not section_rids or sid in sections:
            continue
        native = section.native_format
        if (native and any(_SIGN_BLANK.search(text) and not (_NO_SIGN.search(text) or signing_exemption_clauses(text))
                           for text in _source_texts(native.elements))) or any(
                _SIGN_BLANK.search(summary.current[rid].text) and not (
                    _NO_SIGN.search(summary.current[rid].text) or signing_exemption_clauses(summary.current[rid].text))
                and summary.current[rid].response_mode == "fixed_text" for rid in section_rids):
            sections.add(sid)
    available = []
    if role:
        available.append(f"本次拟采用{_ROLE_VALUES[role]}。" if value == _ROLE_VALUES[role] else f"原文规定由{_ROLE_VALUES[role]}。")
    if agent:
        available.append(f"本次已填拟任代理人“{agent}”，授权仍待办理。")
    if sections and not available:
        available.append("现稿保留相关签章位置。")
    steps = []
    if not role:
        steps.append("在招标文件允许的范围内确认实际签署人。")
    proof_steps = {"legal_representative": "法定代表人（单位负责人）签署时附其身份证明",
                   "agent": "代理人签署时附法定代表人（单位负责人）签署的授权委托书"}
    if proof_roles:
        steps.append("，".join(proof_steps[branch] for branch in applicable if branch in proof_roles) + "。")
    steps.append("核对签署人、日期及适用的签章要求，仅对原文要求签章的位置办理。")
    full_rids, support = _scoped_notes(summary, route_rids, ("signer_role", "agent_name") if "agent" in applicable else ("signer_role",))
    support.update(issue.issue_id for issue in summary.issues.values()
                   if (issue.section_id in sections and re.search(r"签章字段|签署|签章|授权", issue.title))
                   or (set(issue.requirement_refs) <= full_rids and ("实际签署人" in issue.title or "身份证明或授权" in issue.title)))
    primary = [rid for rid in summary.current if rid in route_rids and (
        proofs[rid] or manual_signing_submission(summary.current[rid].text))]
    summary.add("signing", "确认签署人并办理签章", full_rids, available=available, next_steps=steps,
                sections=sections, issue_ids=support, action_ids=summary.action_ids(route_rids), primary_rids=primary,
                evidence_refs=[*refs, *agent_refs], cover=True)


def _signing_exemption_summary(summary):
    clauses = {rid: matches for rid, requirement in summary.current.items()
               if (matches := signing_exemption_clauses(requirement.text))}
    if not clauses:
        return
    rids = set(clauses)
    sections = {sid for sid, section in summary.visible.items() if rids.intersection(section.requirement_refs)}
    quotes = _unique_values(" ".join(clause.split()) for matches in clauses.values() for clause in matches)
    summary.add("signing", "按原文核对免签章范围", rids,
                next_steps=[*("原文“" + clause + "”。" for clause in quotes), "核对适用范围及填报内容的真实性。"],
                sections=sections, issue_ids=summary.issue_ids(rids), action_ids=summary.action_ids(rids),
                fallback="招标原文的免签章说明", source_only=True)


def _quote_bound_refs(summary, text, refs):
    hashes = {sha256(value.encode()).hexdigest() for value in {text, text.replace("\r\n", "\n")}}
    return [ref for ref in refs if summary.is_tender(ref) and hashes.intersection(_QUOTE_HASH.findall(summary.sources[ref].locator))]


def _source_identity(summary, ref):
    source = summary.sources[ref]
    return source.path, source.sha256


def _quote_grid(summary, table):
    """Accept a frozen grid as-is or with scoped company fills restored to blanks."""
    if not all(summary.is_tender(ref) for ref in table.source_refs):
        return None
    for redact_fills in (False, True):
        rows = [["" if redact_fills and cell.fact_refs else cell.text for cell in row] for row in table.rows]
        if table.header_from_columns:
            rows.insert(0, table.columns)
        text = "\n".join("\t".join(row) for row in rows)
        refs = _quote_bound_refs(summary, text, table.source_refs)
        if refs:
            return rows, text, refs
    return None


class _PriceFormEvidence(NamedTuple):
    section_id: str
    requirement_id: str
    title: str
    terms: list[str]
    grid_refs: list[str]
    origins: set[tuple[Path, str]]
    text: str


def _price_form_evidence(summary, price_tables, frozen):
    for sid, tables in price_tables.items():
        for table in tables:
            grid = _quote_grid(summary, table)
            if not grid:
                record_decision("N6", "quotation_original_grid", table.table_id, "rejected", "scoped_original_grid_unconfirmed",
                                section_id=sid, requirement_ids=table.requirement_refs, source_refs=table.source_refs)
                continue
            rows, grid_text, refs = grid
            title = _form_title(table.title)
            origins = {_source_identity(summary, ref) for ref in refs}
            for rid in table.requirement_refs:
                req = summary.current.get(rid)
                if not req or req.category != "fixed_table" or rid not in frozen:
                    continue
                heading, _, body = req.text.replace("\r\n", "\n").partition("\n")
                linked_origins = origins & {_source_identity(summary, ref) for ref in frozen[rid]}
                if _form_title(heading) != title or not linked_origins or f"\n{grid_text}\n" not in f"\n{body}\n":
                    continue
                header_count = table.repeat_header_rows + int(table.header_from_columns)
                terms = _price_form_terms(rows, header_count)
                record_decision("N6", "quotation_original_grid", table.table_id, "selected", "scoped_original_grid_bound_to_requirement",
                                section_id=sid, requirement_ids=[rid], source_refs=refs, price_basis_count=len(terms),
                                wording_signals=quotation_signals(grid_text) if decisions_active() else ())
                yield _PriceFormEvidence(sid, rid, title, terms, refs, linked_origins, body)
                break
            else:
                record_decision("N6", "quotation_original_grid", table.table_id, "rejected",
                                "fixed_table_requirement_scope_unconfirmed", section_id=sid,
                                requirement_ids=table.requirement_refs, source_refs=refs)


def _price_form_terms(rows, header_count):
    """Keep each tax basis with the units and casing printed in its own field."""
    fields = [cell for row in rows[:max(1, header_count)] for cell in row if _PRICE_AMOUNT.search(cell)]
    fields.extend("\n".join(row) for row in rows if len(row) == 2 and _PRICE_AMOUNT.search(row[0]))
    labels = []
    for field in fields:
        text = unicodedata.normalize("NFKC", field)
        taxes = list(_TAX_BASIS.finditer(text))
        # A unit on its own may be used when the original field has no tax label.
        parts = [("", text)] if not taxes else [
            ("不含税" if match[0].startswith("不") else "含税", text[match.end():next_start])
            for match, next_start in zip(taxes, [*(item.start() for item in taxes[1:]), len(text)])]
        for tax, part in parts:
            units = _unique_values(_MONEY_UNIT.findall(part))
            formats = "大小写" if "大写" in part and "小写" in part else next(
                (label for label in ("大写", "小写") if label in part), "")
            if tax or units:
                labels.append((tax, "、".join(units), formats))
    grouped = {}
    for tax, unit, formats in _unique_values(labels):
        grouped.setdefault((unit, formats), []).append(tax)
    return ["、".join(filter(None, taxes)) + (f"（{unit}{'，' if unit and formats else ''}{formats}）" if unit or formats else "")
            for (unit, formats), taxes in grouped.items()]


def _validity_term(clause):
    start = _VALIDITY_START.search(clause)
    if not start:
        return None
    name = start["event"] or start["time_event"]
    event = next((key for key, pattern in _VALIDITY_EVENTS.items() if pattern.fullmatch(name)), None)
    return (event, start) if event else None


def _quotation_validity(summary, frozen, forms):
    alignment, deadlines = {}, {}
    for rid, req in summary.current.items():
        if rid not in frozen or req.category not in {"commercial", "procedure"} or req.evaluation_category:
            continue
        for clause in re.split(r"[。；;！？\n]", req.text):
            wording = _form_title(clause.split("\t")[-1])
            same = next((match for pattern in _VALIDITY_EQUAL if (match := pattern.fullmatch(wording))), None)
            term = _validity_term(clause)
            origin = _VALIDITY_ORIGIN.search(clause[:term[1].start()]) if term else None
            for ref in frozen[rid]:
                identity = _source_identity(summary, ref)
                if same:
                    alignment.setdefault((identity, same["subject"]), rid)
                if origin:
                    items = deadlines.setdefault((identity, origin["subject"]), {})
                    items.setdefault((term[0], term[1][0].strip()), rid)
    for form in forms:
        notes = {}
        for clause in re.split(r"[。；;！？\n]", form.text):
            term = _validity_term(clause)
            if term and re.fullmatch(r"(?:注|备注|说明)?[:：]?(?:(?:投标|响应|应答)报价|报价)(?:有效期)?(?:为|[:：])?",
                                     _compact(clause[:term[1].start()])):
                notes.setdefault(term[0], clause.strip())
        related = [(subject, alignment_rid, event, term, deadline_rid)
                   for (identity, subject), alignment_rid in alignment.items() if identity in form.origins
                   for (event, term), deadline_rid in deadlines.get((identity, subject), {}).items()]
        if len(notes) != 1 or len({row[2] for row in related}) != 1:
            continue
        form_event, note = next(iter(notes.items()))
        subject, _, event, term, _ = related[0]
        if form_event == event:
            continue
        rids = _unique_values([*(rid for _, align_rid, _, _, deadline_rid in related for rid in (align_rid, deadline_rid)),
                               form.requirement_id])
        note_refs = [ref for block in summary.visible[form.section_id].blocks
                     if block.kind == "paragraph" and block.text.strip() == note
                     for ref in _quote_bound_refs(summary, block.text, block.source_refs)
                     if _source_identity(summary, ref) in form.origins]
        summary.add("quotation", f"核对报价与{subject}有效期起算点", rids,
                    next_steps=[f"报价与{subject}有效期应一致。原文“{term}”。", f"指定报价表“{note}”。",
                                "按有效澄清核对，保留原表。"], sections={form.section_id}, primary_rids=rids,
                    source_only=True, basis_refs=[*form.grid_refs, *note_refs])


def _quotation_summary(summary):
    price_tables = {sid: [block.table for block in section.blocks if block.kind == "table"
                         and _PRICE_FORM.fullmatch(_form_title(block.table.title))]
                    for sid, section in summary.visible.items()}
    price_tables = {sid: tables for sid, tables in price_tables.items() if tables}
    sections = set(price_tables)
    form_rids = {rid for tables in price_tables.values() for table in tables for rid in table.requirement_refs if rid in summary.current}
    quotes = {rid: _compact(req.text) for rid, req in summary.current.items()
              if req.category == "commercial" and req.response_mode in {"factual_response", "procedure", "table"}}
    frozen = {rid: refs for rid, req in summary.current.items()
              if (refs := _quote_bound_refs(summary, req.text, req.source_refs))}
    forms = list(_price_form_evidence(summary, price_tables, frozen))
    price_rids = {rid for rid, text in quotes.items() if any(
        _CAP.search(part) or (_PRICE_TERM.search(part) and not _NO_PROOF.search(part))
        for part in re.split(r"[。;；]", text))}
    tech_refs = {rid for rid, requirement in summary.current.items() if any(
        ctx.operator == "exclude_commercial_quotation" and all(summary.is_tender(ref) for ref in ctx.source_refs)
        for ctx in requirement.source_contexts)}
    tech_rules = {rid for rid, requirement in summary.current.items() if re.fullmatch(
        r"(?:[A-Z][.、])?(?:不带|不含)商务报价的技术部分(?:包括|包含)[:：]", _compact(requirement.text))}
    caps = {rid: found.groupdict() for rid, text in quotes.items()
            if rid in frozen and (found := _CAP.fullmatch(text.split("。")[0]))}
    caps.update((rid, found.groupdict()) for rid, req in summary.current.items()
                if rid in frozen and req.category in {"commercial", "qualification"}
                and (found := _SELECTED_CAP.search(_compact(req.text))))
    rids = price_rids | form_rids | tech_refs | tech_rules | caps.keys()
    trace = decisions_active()

    def trace_requirements(steps=()):
        if not trace:
            return
        step_signals = quotation_signals("".join(steps))
        for rid, requirement in summary.current.items():
            signals = quotation_signals(requirement.text)
            if rid not in rids and not signals:
                continue
            paths = [path for path, selected in (("price_clause", price_rids), ("original_form", form_rids),
                     ("no_price_in_technical_file", tech_refs | tech_rules), ("price_cap", caps)) if rid in selected]
            if paths:
                outcome, reason = "selected", "matched_quotation_scope"
            elif rid not in quotes:
                outcome, reason = "excluded", "category_or_response_mode_outside_quotation_rule"
            else:
                outcome, reason = "excluded", "no_supported_quotation_clause_match"
            record_decision("N6", "quotation_requirement_projection", rid, outcome, reason,
                            requirement_ids=[rid], source_refs=requirement.source_refs,
                            category=requirement.category, response_mode=requirement.response_mode,
                            mandatory=requirement.mandatory, quote_scope_authenticated=rid in frozen,
                            matched_rules=paths, source_wording_signals=signals,
                            step_wording_signals=[signal for signal in signals if signal in step_signals],
                            signals_without_step_wording=[signal for signal in signals if signal not in step_signals],
                            coverage_basis="wording_cues_only")

    if not rids:
        trace_requirements()
        return
    available = ["现稿保留本次报价原表。"] if forms else []
    cap_values = {(value["amount"], value["unit"], value["tax"]) for value in caps.values()}
    tax_sources = [rid for rid in quotes if rid in price_rids and rid in frozen and _TAX_RATE.search(summary.current[rid].text)]
    tax = "，注明税率" if tax_sources else ""
    fields = _unique_values(("分项价" if _PRICE_DETAIL.search(form.title) else "总价", "、".join(form.terms))
                            for form in forms if form.terms)
    steps = [f"{label}按原表填报{terms}。" for label, terms in fields]
    if steps and tax_sources:
        steps.append("按报价要求注明税率。")
    if not steps and (price_rids or form_rids):
        steps.append(f"核对并填写本次报价{tax}，按招标文件核对报价口径和单位。")
    if len(cap_values) == 1:
        amount, unit, tax_basis = next(iter(cap_values))
        steps.append(f"核对{tax_basis}报价，原文要求严格低于 {amount} {unit}。")
    elif len(cap_values) > 1:
        steps.append("原文有多处限价表述，核对各自适用范围后确定报价口径。")
    if tech_refs or tech_rules:
        steps.append("技术部分不要列入商务报价。")
    trace_requirements(steps)
    support = summary.issue_ids(price_rids | tech_refs | tech_rules) - {
        ident for tables in price_tables.values() for table in tables for row in table.rows for cell in row for ident in cell.issue_refs}
    for tables in price_tables.values():
        for table in tables:
            col_labels = table.columns if table.header_from_columns else [cell.text for cell in table.rows[0]]
            detail_form = _PRICE_DETAIL.search(_form_title(table.title))
            for row in table.rows:
                row_is_price = len(row) > 1 and bool(_PRICE_FIELD.search(row[0].text))
                for column, cell in enumerate(row):
                    label = _compact(col_labels[column])
                    if (_PRICE_FIELD.search(label) or row_is_price and label not in {"备注", "说明"}
                            or detail_form and label in {"内容", "项目", "分项", "项目名称"}):
                        support.update(cell.issue_refs)
    support = {ident for ident in support if "签章字段" not in summary.issues[ident].title}
    primary = _unique_values([*caps, *tax_sources, *(form.requirement_id for form in forms), *sorted(tech_rules),
                              *(rid for rid in summary.current if rid in form_rids)])
    title = "填报并复核本次报价" if price_rids or form_rids or caps else "核对技术文件中的报价隔离"
    summary.add("quotation", title, rids, available=available, next_steps=steps,
                sections=sections, issue_ids=support, action_ids=summary.action_ids(rids), primary_rids=primary,
                source_only=bool(fields or caps), basis_refs=[ref for form in forms for ref in form.grid_refs])
    _quotation_validity(summary, frozen, forms)


def _proof_summary(summary, key):
    sections = summary.sections(_PROOF_SECTIONS[key])
    form_rids = {rid for sid in sections for rid in summary.visible[sid].requirement_refs if rid in summary.current}
    subject = {"performance": _PERFORMANCE, "honors": _HONORS, "qualification": _BID_EVIDENCE}[key]

    def proof_clause(requirement):
        if requirement.response_mode not in {"attachment", "factual_response", "table"} and key != "honors":
            return False
        scoring = (key == "performance" and requirement.response_mode == "attachment" and requirement.category == "commercial"
                   or key == "honors" and requirement.category in {"technical", "commercial"})
        if requirement.category != "qualification" and requirement.requirement_id not in form_rids and not scoring:
            return False
        return any(subject.search(part) and not _NO_PROOF.search(part)
                   for part in re.split(r"[。;；]", _compact(requirement.text)))

    rids = {rid for rid, req in summary.current.items() if proof_clause(req)}
    if not rids:
        return
    if key == "performance":
        # A shared proof chapter can contain a separate award criterion.
        form_rids = {rid for rid in form_rids if rid in rids or not _HONORS.search(summary.current[rid].text)}
    all_rids = rids | form_rids
    support = summary.issue_ids(rids, sections if key != "honors" else ())
    if key == "performance":
        support = {ident for ident in support if rids.intersection(summary.issues[ident].requirement_refs)
                   or not any(_HONORS.search(summary.current[rid].text)
                              for rid in summary.issues[ident].requirement_refs if rid in summary.current)}
    active = {summary.issues[i].section_id for i in support}
    sections = sections & active or {sid for sid in active if sid in summary.visible}
    evidence = summary.proof_candidates(all_rids)
    available = []
    steps = []
    primary = []
    if key == "qualification":
        title = "核对企业资格及资质材料"
        if evidence:
            available.append("已定位部分企业证照或资质证明候选，本次适用性待核。")
        texts = {rid: _compact(req.text) for rid, req in summary.current.items() if rid in rids}
        certificates = {rid: text for rid, text in texts.items() if re.search(r"营业执照|法人证书|资质证书|许可证", text)
                        and not re.search(r"吊销|信用|评审项目", text)}
        if certificates:
            steps.append("逐项核对主体、证照类型、等级、有效期及原件扫描件，补齐招标所需证明。")
            primary.extend(certificates)
        audit = [rid for rid, text in texts.items() if re.search(r"须提供.{0,40}审计(?:报告|机关)|审计报告.{0,10}(?:扫描件|复印件)", text)]
        credit = [rid for rid, text in texts.items() if re.search(r"查询.{0,25}(?:信用中国|企业信用信息公示系统)", text)]
        if audit or credit:
            parts = (["按年度和格式要求补齐财务证明"] if audit else []) + (["依本标要求核对信誉查询及说明"] if credit else [])
            steps.append("，".join(parts) + "。")
            primary.extend([*audit, *credit])
        if not steps:
            steps.append("按原文核对本次资格材料的证明种类和条件，补齐未确认的原件或说明。")
    elif key == "honors":
        title = "核对获奖荣誉及评分证明"
        if evidence:
            available.append("已定位相关证书候选，计分适用性待核。")
        steps.append("按该项评分条件核对奖项或荣誉的授予机构、适用时间和证书原件，整理对应证明。")
    else:
        title = "选定本次申报业绩并核对证明"
        if evidence:
            available.append("已定位历史业绩证明候选，项目范围、日期及证明完整性待核。")
        eligibility = [rid for rid in summary.current if rid in rids and summary.current[rid].category == "qualification"]
        scoring = [rid for rid in summary.current if rid in rids and summary.current[rid].category != "qualification"
                   and re.search(r"(?:得|加)\d+(?:\.\d+)?分|最高(?:得|计)", _compact(summary.current[rid].text))]
        typed_minimum = {match.groups() for rid in eligibility if (match := re.search(
            r"(?P<start>\d{4}年\d{1,2}月\d{1,2}日)至(?:投标|响应)截止(?:日|时间)[,，].{0,12}?至少有(?P<count>\d+|[一二三四五六七八九十])项(?P<scope>[\u4e00-\u9fff]{2,24})业绩[。；]",
            _compact(summary.current[rid].text)))}
        if len(typed_minimum) == 1:
            start, count, scope = next(iter(typed_minimum))
            steps.append(f"先核对资格业绩（{start}至正式递交截止，至少 {count} 项{scope}业绩）。")
        else:
            steps.append("按本标原文确定申报项目，核对业务范围、时间及所需证明。")
        qualification_paths = [rid for rid in eligibility if any(
            re.search(r"合同主要页[^。]{0,75}(?:或者|或)中标通知书", clause) and not _NO_PROOF.search(clause)
            for clause in _compact(summary.current[rid].text).split("。"))]
        scoring_paths = [rid for rid in scoring if any(
            (re.search(r"合同主要页[^。]{0,75}(?:或者|或)(?:竣工\(交工\))?验收文件", clause)
             or re.search(r"证明(?:文件|材料)之一:\(1\)合同主要页[^。；;]{0,100}[；;]\(2\)(?:项目竣工\(交工\))?验收文件", clause))
            and not _NO_PROOF.search(clause) for clause in _compact(summary.current[rid].text).split("。"))]
        if qualification_paths and scoring_paths:
            steps.append("资格与评分分别核对。资格按合同主要页或中标通知书；评分按该条允许的合同主要页或验收文件。")
        elif qualification_paths:
            steps.append("按原文核对合同主要页或中标通知书及其相应日期。")
        elif scoring_paths:
            steps.append("按评分条款核对合同主要页或验收文件及其相应日期。")
        if any(block.kind == "table" and _PROOF_SECTIONS[key].fullmatch(_form_title(block.table.title))
               for sid in sections for block in summary.visible[sid].blocks):
            steps.append("把经核对的历史项目逐项填回业绩表。")
        primary.extend([*qualification_paths, *scoring_paths, *eligibility, *scoring])
    stable_primary = _unique_values(primary)
    summary.add(key, title, all_rids, available=available, next_steps=steps, sections=sections, issue_ids=support,
                action_ids=summary.action_ids(rids), primary_rids=stable_primary, evidence_refs=evidence,
                source_only=key == "honors")


def _frozen_deviation_sources(summary, requirement):
    """Return the tender artifacts that bind the complete rule as a scoped quote."""
    return {summary.sources[ref].sha256 for ref in _quote_bound_refs(summary, requirement.text, requirement.source_refs)}


def _deviation_instruction(sentences):
    """Require a conditional bid instruction. A form title or evaluation row is insufficient."""
    for index, clause in enumerate(sentences):
        clause = _compact(clause)
        rule = _DEVIATION_RULE.search(clause)
        if not rule or _DEVIATION_CONTRACT_STAGE.search(clause):
            continue
        action = rule["action"]
        form = _DEVIATION_TABLE.search(action)
        operation = _DEVIATION_OPERATION.search(action)
        omissions = [value for sentence in sentences[index + 1:] if _DEVIATION_OMISSION.search(value := _compact(sentence))]
        if (not form or not operation or re.search(r"不|免|禁止|避免", action[:operation.start()])
                or not (_DEVIATION_BID_STAGE.search(clause) or any(_DEVIATION_REVIEW_STAGE.search(value) for value in omissions))):
            continue
        between = action[min(form.end(), operation.end()):max(form.start(), operation.start())]
        if re.search(r"[,，、:：]|另行|详见|参考|表", between):
            continue
        submit = omissions or re.search(r"随(?:标|投标|响应)|(?:在|于)(?:投标|响应)(?:文件|时)|(?:提交|递交)", action)
        return index, form[0], bool(submit)
    return None


def _deviation_preview(step, sentences):
    """Keep complete source sentences within the executive dashboard's action column."""
    link = "详见原文。"
    budget = 95 - len(step)
    if sum(len(sentence) + 1 for sentence in sentences) <= budget:
        return [step, *sentences]
    shown = []
    budget -= len(link) + 1
    for sentence in sentences:
        if len(sentence) + 1 > budget:
            break
        shown.append(sentence)
        budget -= len(sentence) + 1
    return [step, *shown, link]


def _deviation_destinations(summary, forms, tender_hashes):
    labels = {}
    for section in summary.visible.values():
        for block in section.blocks:
            if block.kind != "table" or _form_title(block.table.title) not in forms:
                continue
            form = block.table
            if not form.source_refs or not all(summary.is_tender(ref) and summary.sources[ref].sha256 in tender_hashes
                                                for ref in form.source_refs):
                continue
            section_title = " ".join(section.title.split())
            labels[form.table_id] = (section_title if _form_title(section.title) == _form_title(form.title)
                                     else f"{section_title} · 表《{form.title}》")
    return list(labels.values()) if len(labels) == 1 else []


def _contract_deviation_summary(summary):
    clauses = [(rid, re.split(r"(?<=[。！？；;])", re.sub(r"\s+", "", requirement.text)), sources)
               for rid, requirement in summary.current.items()
               if requirement.category in {"commercial", "procedure", "fixed_table"}
               and requirement.response_mode in {"table", "procedure", "fixed_text"} and not requirement.evaluation_category
               and _DEVIATION_TABLE.search(_compact(requirement.text))
               and not _DEVIATION_SCORING.search(_compact(requirement.text))
               and (sources := _frozen_deviation_sources(summary, requirement))]
    matches = [(rid, sentences, sources, match) for rid, sentences, sources in clauses
               if (match := _deviation_instruction(sentences))]
    if not matches:
        return
    forms = {match[1] for _, _, _, match in matches}
    tender_hashes = {digest for _, _, sources, _ in matches for digest in sources}
    rids = [rid for rid, _, _, _ in matches]
    # A separate clarification may narrow the direction. Keep both citations until scope is confirmed.
    exceptions = [(rid, clause) for rid, sentences, _ in clauses for clause in sentences if _DEVIATION_EXCEPTION.search(clause)
                  and (any(form in clause for form in forms) or
                       rid in rids and re.search(r"该表|本表|前款", clause))]
    targets = _deviation_destinations(summary, forms, tender_hashes)
    if (exceptions or len({tuple(sentences) for _, sentences, _, _ in matches}) != 1
            or any(_DEVIATION_LOT.search(clause) for _, sentences, _, _ in matches for clause in sentences)):
        notes = ([note for _, note in exceptions] or
                 [sentences[match[0]] for _, sentences, _, match in matches])
        steps = _deviation_preview("先按本标段核对合同异议、适用文件和填报条件。",
                                   _unique_values(notes))
    else:
        _, sentences, _, (index, _, submit) = matches[0]
        later = sentences[index + 1:]
        omission = next((number for number, text in enumerate(later) if _DEVIATION_OMISSION.search(_compact(text))), len(later))
        # Retain the actual omission language, including negation and applicability, without deriving a consequence.
        steps = _deviation_preview("有合同异议时填表" + ("并随标提交。" if submit else "。"),
                                   [sentence for sentence in later[omission:] if sentence])
    primary = _unique_values([*(rid for rid, _ in exceptions), *rids])
    quote_ids = _unique_values(summary.catalog["requirement_quote_ids"][rid] for rid in primary)
    title = f"核对合同异议 · {targets[0]}" if targets and len(targets[0]) <= 26 else "核对合同异议及商务偏离表"
    summary.add("contract_deviation", title + "（" + "、".join(quote_ids[:3]) + "）", primary, next_steps=steps,
                primary_rids=primary, source_only=True, destinations=targets,
                fallback="按原文定位指定商务偏离表")


def _submission_summary(summary):
    deadline = summary.questions.get("deadline", {})
    formal_rids = {rid for rid in deadline.get("requirement_ids", ()) if summary.current[rid].category == "procedure"}
    rids = {rid for rid, requirement in summary.current.items() if requirement.response_mode == "procedure"
            and requirement.category == "procedure" and (rid in formal_rids or manual_signing_submission(requirement.text)
                or (_SUBMISSION.search(_compact(requirement.text)) and not _SUBMISSION_CONTEXT.search(_compact(requirement.text))
                    and not _NO_PROOF.search(_compact(requirement.text)) and "无法上传" not in _compact(requirement.text)
                    and re.search(r"平台|(?:投标|响应|递交|提交|截标)截止", _compact(requirement.text))))}
    if not rids:
        return
    available = []
    steps = []
    when = deadline.get("value")
    if when and when["source_ref"] in summary.refs(formal_rids):
        instant = datetime.fromisoformat(when["submitted_before"])
        available.append(f"原文正式截止为北京时间 {instant:%Y-%m-%d %H:%M}。" if not instant.second else
                         f"原文正式截止为北京时间 {instant:%Y-%m-%d %H:%M:%S}。")
    elif formal_rids:
        steps.append("先核对正式采购公告或最新澄清中的递交截止时点。")
    scope_texts = [_compact(summary.current[rid].text) for rid in rids]
    if any(re.search(r"通过[^。；]{0,30}电子平台(?:递交|提交)|递交至[^。；]{0,40}(?:采购|招标|交易)平台|平台上传的文件为准", text) for text in scope_texts):
        steps.append("按原文核对最终版的签章范围，在指定平台递交并核对上传记录。")
    else:
        steps.append("按本标规定的方式和地点，在正式截止前递交最终版并确认送达。")
    primary = [rid for rid in summary.current if rid in formal_rids] + [rid for rid in summary.current if rid in rids]
    summary.add("submission", "确认截止并递交最终文件", rids, available=available, next_steps=steps,
                issue_ids=summary.issue_ids(rids), action_ids=summary.action_ids(rids), primary_rids=primary,
                fallback="定稿后的投标文件及本标递交入口")


def build_operator_summary(package: DocumentPackage, catalog: dict) -> dict:
    """Project pending N5 business work into a short, reversible N6 view."""
    summary = _OperatorSummary(package, catalog)
    _personnel_summary(summary)
    _signing_summary(summary)
    _signing_exemption_summary(summary)
    _quotation_summary(summary)
    _contract_deviation_summary(summary)
    _proof_summary(summary, "qualification")
    _proof_summary(summary, "performance")
    _proof_summary(summary, "honors")
    _submission_summary(summary)
    assigned_issues = {ident for item in summary.items for ident in item["issue_ids"]}
    assigned_actions = {ident for item in summary.items for ident in item["action_ids"]}
    return {"schema_version": "operator-summary-v1", "items": summary.items,
            "other_issue_ids": [ident for ident in summary.issues if ident not in assigned_issues],
            "other_action_ids": [ident for ident in summary.actions if ident not in assigned_actions],
            "details_note": "完整要求、未纳入摘要的事项及证据，见后文逐项清单和原文附录。"}


LAYERED_SECTIONS = (
    ("risk", "高危漏项与废标复核"),
    ("personnel", "拟派人员与社保及劳动合同"),
    ("qualification", "公司资质业绩审计与信誉截图"),
    ("quotation", "报价限价与商务参数"),
    ("signing", "签字盖章授权与自拟承诺确认"),
    ("format", "表格与格式核对"),
)

_CONTRACT_REVIEW = re.compile(r"^(?:第[〇零一二三四五六七八九十百0-9]+[章节篇]\s*)?(?:合同(?:条款|范本|原文|附件|模板|履约|待约定)|履约阶段)")
_PERSONNEL = re.compile(r"拟派|项目(?:经理|负责人)|技术负责人|现场人员|社保|社会保险|退休返聘|劳动合同|用工|人员要求")
_QUALIFICATION = re.compile(r"资质|资格|证明|证书|业绩|审计|信誉|信用|营业执照|截图|原件读取|财务")
_QUOTATION = re.compile(r"报价|限价|单价|总价|税率|工期|质保期|商务参数")
_SIGNING = re.compile(r"签章|签字|签署|签名|盖章|授权|自拟承诺|承诺书|代表人")
_BID_EVIDENCE_ISSUE = re.compile(r"已附证明|(?:证明材料|原件|证书)(?:读取|待核|缺失|未)|证据待核|资质待核|资格待核|拟派人员|未获唯一匹配")
_WORK_INSTRUCTIONS = {
    "personnel": ("本项目人员安排及人事经办人", "逐岗核对人选、劳动关系和证明，补齐对应材料。"),
    "qualification": ("公司资质及证明材料经办人", "核对证明原件、有效期和适用条件，补齐缺件或截图。"),
    "quotation": ("负责本次报价的经办人", "按原表确认商务参数，填回相关报价字段。"),
    "signing": ("本次签署人及用章经办人", "核对授权、日期及签章适用范围，按原表办理。"),
    "format": ("标书经办人", "按编号回到对应章节及原件，核对原文要求和适用位置。"),
}


def contract_review(title: str) -> bool:
    """Recognize already scoped contract headings, without inferring duty from generic words."""
    return bool(_CONTRACT_REVIEW.match(title.strip()))


def contract_only_issue(issue, section) -> bool:
    return contract_review(section.title) and not _BID_EVIDENCE_ISSUE.search(issue.title)


def pending_bucket(issue, section, requirements) -> str:
    """Assign pending evidence to a work group using its field and actual section."""
    text = issue.title + " " + section.title
    if _SIGNING.search(issue.title):
        return "signing"
    if _PERSONNEL.search(text):
        return "personnel"
    if _QUOTATION.search(text):
        return "quotation"
    if _SIGNING.search(section.title):
        return "signing"
    if _QUALIFICATION.search(text) or any(requirements[rid].category == "qualification" for rid in issue.requirement_refs):
        return "qualification"
    return "format"


def pending_table_slots(rows):
    slots = {(slot["table_id"], slot["row"], slot["column"]): slot for row in rows for slot in row["slots"]}
    return list(slots.values())


def pending_table_scope(slots):
    rows = sorted({slot["row"] for slot in slots})
    bands = []
    for row in rows:
        if bands and row == bands[-1][-1] + 1:
            bands[-1].append(row)
        else:
            bands.append([row])
    row_labels = [str(band[0]) if len(band) == 1 else f"{band[0]}～{band[-1]}" for band in bands]
    fields = _unique_values(slot["field"].strip() for slot in slots if slot["field"].strip())
    if len(row_labels) > 5:
        row_labels = [f"{rows[0]}～{rows[-1]}（其中 {len(rows)} 行）"]
    if len(fields) > 6:
        fields = [*fields[:6], f"等 {len(fields)} 个字段"]
    return "第" + "、".join(row_labels) + "行" + ("，字段：" + "、".join(fields) if fields else "")


def pending_group_key(row):
    ids = {slot["table_id"] for slot in row["slots"]}
    if len(ids) == 1:
        return row["section_id"], next(iter(ids)), row["severity"], row["action"]
    target = ("issue", row["issue_id"]) if ids else ("paragraph", row["title"])
    return row["section_id"], target, row["severity"], row["reason"], row["action"]


def build_layered_summary(package, catalog, details, appendix_issues, actions, findings):
    """Keep evidence-backed actions and account for each issue outside their original groups."""
    source_summary = build_operator_summary(package, catalog)
    groups = {key: [] for key, _ in LAYERED_SECTIONS}
    issues = {row["issue_id"]: row["display_id"] for row in [*details, *appendix_issues]}
    action_labels = {row["action_id"]: row["display_id"] for row in actions}
    table_groups = {}
    for row in [*details, *appendix_issues]:
        if row["slots"] and not row["display_id"].startswith("C-"):
            table_groups.setdefault(pending_group_key(row), []).append(row)
    table_issues = {row["issue_id"] for rows in table_groups.values() for row in rows}
    seen = set()
    for item in source_summary["items"]:
        if item["key"] == "submission":
            record_decision("N6", "layered_operator_item", item["key"], "excluded", "submission_summary_omitted_from_layered_front",
                            requirement_ids=item["requirement_ids"], issue_ids=item["issue_ids"], action_ids=item["action_ids"])
            continue
        key = {"performance": "qualification", "honors": "qualification",
               "contract_deviation": "quotation"}.get(item["key"], item["key"])
        active = [ident for ident in item["issue_ids"] if not issues[ident].startswith("C-") and ident not in table_issues]
        active_actions = [ident for ident in item["action_ids"] if not action_labels[ident].startswith("C-")]
        if not (active or active_actions or item.get("retain_in_l1") or not (item["issue_ids"] or item["action_ids"])):
            record_decision("N6", "layered_operator_item", item["key"], "folded", "only_table_slots_or_contract_appendix_remain",
                            requirement_ids=item["requirement_ids"], issue_ids=item["issue_ids"], action_ids=item["action_ids"])
            continue
        seen.update(active)
        groups[key].append({**item, "display_ids": [issues[ident] for ident in active],
                            "issue_ids": active, "action_display_ids": [action_labels[ident] for ident in active_actions]})
        record_decision("N6", "layered_operator_item", item["key"], "selected", "eligible_for_business_front",
                        requirement_ids=item["requirement_ids"], issue_ids=active, action_ids=active_actions,
                        destination_group=key, issue_display_ids=[issues[ident] for ident in active],
                        action_display_ids=[action_labels[ident] for ident in active_actions])
    for rows in table_groups.values():
        first = rows[0]
        slots = pending_table_slots(rows)
        contact, _ = _WORK_INSTRUCTIONS[first["bucket"]]
        tables = _unique_values(slot["table_title"] for slot in slots)
        disposition = "待核" if first["severity"] == "warning" else "待填"
        groups[first["bucket"]].append({
            "title": f"本表共 {len(slots)} 处{disposition} · " + "、".join(tables),
            "display_ids": [row["display_id"] for row in rows], "issue_ids": [row["issue_id"] for row in rows],
            "destinations": [first["section_title"]], "contact": contact,
            "next_steps": [pending_table_scope(slots) + "。", first["action"]], "slots": slots,
        })
    seen.update(table_issues)
    additional = {}
    for row in [*details, *appendix_issues]:
        if row["issue_id"] in seen or row["display_id"].startswith("C-"):
            continue
        additional.setdefault(pending_group_key(row), []).append(row)
    for rows in additional.values():
        first = rows[0]
        key = first["bucket"]
        contact, instruction = _WORK_INSTRUCTIONS[key]
        groups[key].append({"title": first["title"], "display_ids": [row["display_id"] for row in rows],
                            "destinations": [first["section_title"]],
                            "issue_ids": [row["issue_id"] for row in rows], "contact": contact,
                            "next_steps": [first["action"] or instruction]})
    format_groups = {}
    for finding in findings:
        if finding["bucket"] == "risk":
            groups["risk"].append(finding)
        else:
            key = (finding["title"], finding["action"], finding.get("ocr_review", {}).get("source_id"))
            format_groups.setdefault(key, []).append(finding)
    for (title, action, _), matching in format_groups.items():
        destinations = list(dict.fromkeys(value for row in matching for value in (*row["locations"], *row["section_titles"])))
        groups["format"].append({"title": title, "contact": "标书经办人", "next_steps": [action],
                                 "display_ids": [row["display_id"] for row in matching],
                                 "destinations": destinations})
    return {"schema_version": "operator-summary-v2", "sections": [
        {"key": key, "title": title, "items": groups[key]} for key, title in LAYERED_SECTIONS
    ], "legacy_summary": source_summary}
