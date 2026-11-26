"""Route source-reviewed personnel terms to frozen proof candidates for manual review."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import re
import unicodedata

from .storage import digest


PERSONNEL_PROOF_ROUTES_VERSION = "personnel-proof-routes.v1"

_CODE = r"(?<![A-Z0-9])(?P<family>CPL|CP) *(?P<level>[1-4])(?![A-Z0-9])"
_CODE_LABEL = re.compile(
    _CODE + r"(?:级|等级)?(?P<before>及以上|或以上|以上|及以下|以下)?(?:认证)?(?:证书|证件)"
    r"(?P<after>及以上|或以上|以上|及以下|以下)?"
)
_CODE_VALUE = re.compile(_CODE)
_CODE_REFERENCE = re.compile(r"(?<![A-Z0-9])(?:CPL|CP) *[0-9]+(?![A-Z0-9])")
_COMPARATIVE_PREFIX = re.compile(r"(?:不低于|不高于|至少|最低|最高|高于|超过|低于)$")
_NON_EXACT_DECLARATION = re.compile(r"以上|以下|不低于|不高于|至少|高于|超过|低于|最低|最高")
_CODE_CONTEXT = re.compile(r"阴极保护|AMPP|NACE")
_CERTIFICATE_ISSUER = re.compile(
    r"(?:AMPP\(原NACE\)|AMPP|NACE|中国阴极保护协会)(?:阴极保护(?:认证(?:体系)?)?)? *$"
)
_COPY_LABEL = r"(?:原件扫描件|扫描件|复印件|原件)"
_TITLE_RANK = {"初级": 1, "中级": 2, "副高级": 3, "高级": 3, "正高级": 4}
_TITLE_LEVEL = r"(?P<level>正高级|副高级|高级|中级|初级)"
_TITLE_LABEL = re.compile(_TITLE_LEVEL + r"(?P<minimum>及以上|或以上)?(?:专业技术)?"
                          r"(?:职称(?:资格)?(?:证书)?|工程师证书)(?P<after>及以上|或以上)?")
_TITLE_VALUE = re.compile(_TITLE_LEVEL + r"(?:专业技术)?(?:职称(?:资格)?(?:证书)?|工程师)?")
_CODE_NUMERALS = {value: str(index) for index, digits in enumerate(("", "一1", "二2", "三3", "四4"))
                  for value in digits}
_NAMED_CERTIFICATES = (
    "特种设备作业人员证", "特种作业操作证", "注册安全工程师职业资格证书", "注册安全工程师证书",
    "注册监理工程师证书", "注册造价工程师证书", "注册建造师注册证书", "注册建造师证书",
    "建造师注册证书", "建造师证书", "安全生产考核合格证书",
)
_NAMED_FAMILIES = {"注册安全工程师职业资格证书": "注册安全工程师证书",
                   "注册建造师注册证书": "建造师证书", "注册建造师证书": "建造师证书",
                   "建造师注册证书": "建造师证书"}
_NAMED_LABEL = re.compile(
    r"(?P<level>初级|中级|高级|特级|一级|二级|三级|A类|B类|C类)?"
    r"(?P<minimum>及以上|或以上)?(?P<family>" + "|".join(_NAMED_CERTIFICATES) + r")"
    r"(?:\((?P<suffix>A类|B类|C类|A证|B证|C证)\))?"
)
_CERTIFICATE = re.compile(r"证书|证件|特种(?:设备)?作业人员证|特种作业操作证|职称")
_NON_PROOF = re.compile(r"样本|示例|模板|证书申请|仅供参考|未(?:取得|提供|持有)|暂无|待补")
_NEGATIVE = re.compile(r"(?:无需|无须|不需|不必|不得|不要求|不接受|不认可|不提供|不予采用)(?!重复)")
_NO_SCORE_WITHOUT_PROOF = re.compile(r"(?:未|不)提供(?:的|者)?(?:将|均)?(?:不得|不计|不予计?)分|不得分")
_NO_REPEAT_ONLY = re.compile(r"(?:无需|无须|不必|不得)重复(?:提供|提交|附上?|粘贴)")
_POINTS = re.compile(r"(?:满分|最高(?:得分|得|计)?|得|加|计)(?:[0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十]+)分")
_ALTERNATIVE = re.compile(r"或者|或|任选其一")
_CONJUNCTION = re.compile(r"以及|并且|并同时|同时|和|与|及(?!以上)|且")
_ROSTER = re.compile(r"(?:人员|团队|项目组(?:全体)?成员)(?:信息|配置|安排|明细|汇总|一览|名册|名单|表)")
_ALL_MEMBERS = re.compile(r"(?:全部|全体|所有|每(?:位|名|一位|一名)|逐(?:一|人))(?:项目组)?(?:成员|人员|拟派人)")
_ROSTER_ATTACHMENT = re.compile(
    r"(?:后附|并附|随附|另附|附上?|提供|提交|上传|粘贴)[^。;，,]{0,25}?(?:证书|证件)"
)
_NAME = re.compile(r"(?:[\u3400-\u9fff]{2,5}(?:·[\u3400-\u9fff]{1,8})?|[A-Z][A-Z'-]+(?: [A-Z][A-Z'-]+){1,5})")
_NAMES_SPLIT = re.compile(r"[、，,；;\n]+")
_PERSON_PLACEHOLDERS = {"待核", "待补", "待定", "未知", "姓名", "待确认", "请填写", "另行确定",
                        "无", "项目人员", "所有人员", "全部人员", "项目组成员", "其他人员", "相关人员", "持证人", "某某"}
_PROJECT_FACT_LABELS = {
    "项目负责人": {"本项目拟派负责人", "本项目拟派项目负责人", "本次拟派项目负责人姓名", "本次拟派评分项目负责人"},
    "技术负责人": {"本项目拟派技术负责人", "本次拟派技术负责人姓名", "本次拟派评分技术负责人"},
    "现场工作人员": {"本项目拟派现场工作人员", "本次拟派现场工作人员姓名", "本次拟派评分现场工作人员"},
    "资格项目经理": {"本项目拟派资格项目经理", "本次拟派资格项目经理姓名"},
    "项目人员": {"本项目拟派项目组成员", "本项目拟派人员名单", "本次项目组全体成员", "本项目人员名册"},
}
_ASSIGNMENT_ROLES = {
    "项目负责人": "personnel_scoring_manager",
    "技术负责人": "personnel_scoring_technical_lead",
    "现场工作人员": "personnel_scoring_site_staff",
    "资格项目经理": "personnel_qualification_manager",
    "项目人员": "personnel_roster",
}
_SCORE_ROLE_ALIASES = {
    "项目经理": "项目负责人", "项目经理(负责人)": "项目负责人", "项目技术负责人": "技术负责人",
}
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CertificateOption:
    family: str
    level: str | None
    comparison: str
    label: str


def _compact(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).upper()
    # Preserve Latin token boundaries while joining the source's Chinese wraps.
    value = re.sub(r"(?<=[A-Z0-9])\s+(?=[A-Z0-9])", "\x00", value)
    return re.sub(r"\s+", "", value).replace("\x00", " ")


def _option_matches(text: str) -> list[tuple[int, int, CertificateOption]]:
    mentions = []
    for match in _CODE_LABEL.finditer(text):
        boundary = _COMPARATIVE_PREFIX.search(text[:match.start()])
        start = boundary.start() if boundary else match.start()
        operators = set(filter(None, (match["before"], match["after"], boundary[0] if boundary else None)))
        comparison = "exact"
        if operators:
            comparison = "at_least" if operators <= {"及以上", "或以上", "不低于", "至少", "最低"} else "requires_review"
        label = text[start:match.end()].replace(" ", "")
        mentions.append((start, match.end(), CertificateOption(match["family"], match["level"], comparison, label)))
    for match in _TITLE_LABEL.finditer(text):
        comparison = "at_least" if match["minimum"] or match["after"] else "exact"
        mentions.append((*match.span(), CertificateOption("职称", match["level"], comparison, match[0])))
    for match in _NAMED_LABEL.finditer(text):
        level = match["level"] or match["suffix"]
        # Numbered certificate families can use different ranking conventions.
        comparison = "requires_review" if match["minimum"] else "exact"
        family = _NAMED_FAMILIES.get(match["family"], match["family"])
        mentions.append((*match.span(), CertificateOption(family, level, comparison, match[0])))
    return sorted(mentions, key=lambda item: (item[0], item[1]))


def _option_relation(text: str, mentions: list) -> str:
    if not mentions:
        return "unresolved"
    if any(not any(start <= match.start() < stop for start, stop, _ in mentions)
           for match in _CODE_REFERENCE.finditer(text)):
        return "mixed_or_unresolved"
    if len(mentions) == 1:
        if re.match(r"(?:或|或者)(?:同等|相当|其他)", text[mentions[0][1]:]):
            return "mixed_or_unresolved"
        return "single"
    relations = set()
    for (_, stop, _), (start, _, _) in zip(mentions, mentions[1:]):
        between = text[stop:start]
        has_or, has_and = bool(_ALTERNATIVE.search(between)), bool(_CONJUNCTION.search(between))
        if has_or == has_and or _POINTS.search(between):
            return "mixed_or_unresolved"
        relations.add("or" if has_or else "and")
    return next(iter(relations)) if len(relations) == 1 else "mixed_or_unresolved"


def _person_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip()
    match = _NAME.fullmatch(value.upper())
    return value if match and value not in _PERSON_PLACEHOLDERS else ""


def _manual_source(source: dict) -> bool:
    return (source.get("kind") == "manual_input" and source.get("provenance") in {"manual_input", "user_authorized_fact"}
            and _SHA256.fullmatch(source.get("sha256", "")) is not None)


def _record_value(field: dict | None) -> str:
    return field["value"] if field and field.get("status") == "declared" else ""


def _declared_certificates(name: str, level: str) -> list[CertificateOption]:
    name, level = _compact(name), _compact(level)
    if (not name or _NON_PROOF.search(name) or _NON_PROOF.search(level)
            or _NON_EXACT_DECLARATION.search(name) or _NON_EXACT_DECLARATION.search(level)):
        return []
    # A code in the title must agree with a distinct declared level field.
    matcher = _CODE_VALUE if _CODE_CONTEXT.search(name) or _CODE_VALUE.fullmatch(name) else _CODE_LABEL
    code_names = {(m["family"], m["level"]) for m in matcher.finditer(name)}
    code_levels = {(m["family"], m["level"]) for m in _CODE_VALUE.finditer(level)}
    if not code_names and code_levels and "阴极保护" in name:
        code_names = code_levels
    if len(code_names) == 1:
        family, rank = next(iter(code_names))
        plain_rank = re.fullmatch(r"([1-4一二三四])级?", level)
        if not level or code_levels == code_names or plain_rank and _CODE_NUMERALS[plain_rank[1]] == rank:
            return [CertificateOption(family, rank, "exact", family + rank)]
        return []
    if code_names or code_levels:
        return []
    title_names = {match["level"] for match in _TITLE_LABEL.finditer(name)}
    title_value = _TITLE_VALUE.fullmatch(level or name)
    if title_value and (title_names or "职称" in name or _TITLE_VALUE.fullmatch(name)):
        if title_names and title_names != {title_value["level"]}:
            return []
        return [CertificateOption("职称", title_value["level"], "exact", title_value["level"] + "职称")]
    if not level and len(title_names) == 1:
        rank = next(iter(title_names))
        return [CertificateOption("职称", rank, "exact", rank + "职称")]
    if title_names:
        return []
    options = []
    for match in _NAMED_LABEL.finditer(name):
        embedded = match["level"] or match["suffix"]
        if not match["minimum"] and (not embedded or not level or embedded == level):
            family = _NAMED_FAMILIES.get(match["family"], match["family"])
            options.append(CertificateOption(family, embedded or level or None, "exact", match[0]))
    return options


def _matches(expected: CertificateOption, observed: CertificateOption) -> bool:
    if expected.family != observed.family or observed.comparison != "exact":
        return False
    if expected.comparison == "at_least" and observed.level is not None:
        if expected.family in {"CPL", "CP"}:
            return int(observed.level) >= int(expected.level)
        return _TITLE_RANK[observed.level] >= _TITLE_RANK[expected.level]
    return expected.comparison == "exact" and (expected.level is None or observed.level == expected.level)


def _role_people(subject: str, manifest: dict, sources: dict, project_people: dict) -> tuple[dict, str | None]:
    role_key = _ASSIGNMENT_ROLES.get(subject, subject)
    answered = {}
    for key in dict.fromkeys((role_key, subject)):
        named = project_people.get(key)
        if isinstance(named, dict):
            for name, refs in named.items():
                person = _person_name(name)
                if person and refs and all(_manual_source(sources.get(ref, {})) for ref in refs):
                    answered[person] = list(dict.fromkeys([*answered.get(person, []), *refs]))
    labels = _PROJECT_FACT_LABELS.get(subject, ())
    declared = {}
    declared_scopes = defaultdict(set)
    roles = manifest.get("source_roles", {})
    for fact in manifest.get("facts", []):
        refs = fact.get("source_refs", [])
        if fact["label"] in labels and refs and all(
                roles.get(ref) == "project_supplement" and _manual_source(sources.get(ref, {})) for ref in refs):
            for text in _NAMES_SPLIT.split(fact["value"]):
                if person := _person_name(text):
                    declared[person] = list(dict.fromkeys([*declared.get(person, []), *refs]))
                    declared_scopes[tuple(sorted(set(refs)))].add(person)
    single_role = subject in {"项目负责人", "资格项目经理"}
    if answered:
        if single_role and len(answered) > 1:
            return {}, "ambiguous_registration"
        if declared and set(declared) != set(answered):
            return answered, "latest_answer_differs"
        return answered, None
    if (single_role and len(declared) > 1 or
            len({frozenset(names) for names in declared_scopes.values()}) > 1):
        return {}, "ambiguous_registration"
    return declared, None


def _people_for(item: dict, manifest: dict, sources: dict, project_people: dict) -> tuple[dict, dict]:
    source_subject = _compact(item["subject"])
    subject = _SCORE_ROLE_ALIASES.get(source_subject, source_subject)
    scopes = _ASSIGNMENT_ROLES if item["kind"] == "qualification_note" else (subject,)
    people, conflicts = {}, {}
    for role in scopes:
        found, conflict = _role_people(role, manifest, sources, project_people)
        if conflict:
            conflicts[role] = conflict
        for name, refs in found.items():
            people[name] = list(dict.fromkeys([*people.get(name, []), *refs]))
    return people, conflicts


def _original_identity(group: dict, attachments: dict, sources: dict, selections: dict, roles: dict) -> str | None:
    origin = group.get("origin") or {}
    source_id = origin.get("source_id")
    sha256 = origin.get("source_sha256", "")
    source = sources.get(source_id, {})
    if (not group.get("source_bound") or not group.get("bundle_complete") or group.get("role_exclusions")
            or source.get("kind") not in {"company_material", "manual_input", "attachment"}
            or roles.get(source_id) == "tender"
            or not _SHA256.fullmatch(sha256) or source.get("sha256") != sha256):
        return None
    ids = group.get("attachment_ids", [])
    if not ids or len(ids) != len(set(ids)) or any(identity not in attachments for identity in ids):
        return None
    for index, identity in enumerate(ids, 1):
        attachment = attachments[identity]
        refs = attachment.get("source_refs", [])
        if (attachment.get("title") != group.get("title") or not attachment.get("path")
                or not _SHA256.fullmatch(attachment.get("sha256", "")) or not refs
                or attachment.get("page_count", 1) != len(ids) or attachment.get("page_index", 1) != index
                or any(sources.get(ref, {}).get("sha256") != sha256 or roles.get(ref) == "tender" for ref in refs)):
            return None
    payload = {key: origin.get(key) for key in ("source_sha256", "format", "pages", "package_parts")}
    if origin.get("format") == "whole_image":
        if (len(ids) != 1 or attachments[ids[0]]["sha256"] != sha256
                or attachments[ids[0]]["path"] != source.get("path")):
            return None
    else:
        selection = selections.get(origin.get("selection_id"))
        if not selection or any(selection.get(key) != origin.get(key) for key in (
                "source_id", "source_sha256", "format", "pages", "package_parts")):
            return None
        payload.update(crop=selection.get("crop_box_normalized"), rotation=selection.get("rotate_clockwise", 0))
    return "PERSON-PROOF-" + digest(payload)[:24]


def _declaration_candidates(group: dict, records: dict, sha256: str) -> list[tuple]:
    links = group.get("record_links", [])
    if len(links) != 1 or group.get("proof_kind") != "personnel_proof_package":
        return []
    link = links[0]
    record = records.get(link.get("record_id"), {})
    if (link.get("basis") != "exact_native_name_and_same_frozen_original_hash"
            or record.get("status") != "usable_provisional" or record.get("kind") != "personnel_declaration"):
        return []
    fields = record["fields"]
    name = _person_name(_record_value(fields.get("name")))
    if not name or _compact(name) != _compact(group["title"]):
        return []
    entries = []
    for declaration in fields.get("certificate_declarations", []):
        refs = [row for row in declaration.get("citations", []) if row.get("source_sha256") == sha256]
        if declaration.get("status") != "usable_provisional" or not refs:
            continue
        for option in _declared_certificates(_record_value(declaration.get("certificate_name")),
                                             _record_value(declaration.get("level"))):
            entries.append((name, option, record["record_id"], declaration["declaration_id"], refs))
    return entries


def _title_candidates(title: str) -> list[tuple]:
    """Read explicit holder labels before comparing them with assigned people."""
    title = _compact(title)
    if _NON_PROOF.search(title):
        return []
    entries = []
    for start, stop, option in _option_matches(title):
        if option.comparison != "exact":
            continue
        left = _CERTIFICATE_ISSUER.sub("", title[:start]).rstrip(" ")
        left = re.sub(r"(?:的|[-—_:：])$", "", left).rstrip(" ")
        right = title[stop:]
        suffix = re.fullmatch(rf"{_COPY_LABEL}?\((?P<name>[^()]+)\){_COPY_LABEL}?", right)
        prefix_name = _person_name(left)
        suffix_name = _person_name(suffix["name"]) if suffix else ""
        if prefix_name and (suffix_name or re.fullmatch(rf"{_COPY_LABEL}?", right)):
            entries.append((prefix_name, option, None, None, []))
        if suffix_name and (not left or prefix_name):
            entries.append((suffix_name, option, None, None, []))
    return entries


def _inventory(material_report: dict, manifest: dict, sources: dict, people: set[str]) -> list[dict]:
    attachments = {row["attachment_id"]: row for row in manifest.get("attachments", [])}
    selections = {row["selection_id"]: row for row in manifest.get("evidence_selections", [])}
    records = {row["record_id"]: row for row in manifest.get("material_records", [])}
    roles = manifest.get("source_roles", {})
    assigned = {_compact(name): name for name in sorted(people)}
    candidates = []
    for group in sorted(material_report.get("proof_groups", []), key=lambda row: row["group_id"]):
        original_key = _original_identity(group, attachments, sources, selections, roles)
        if original_key is None:
            continue
        origin = group["origin"]
        entries = _declaration_candidates(group, records, origin["source_sha256"])
        if not group.get("record_links"):
            entries.extend(_title_candidates(group["title"]))
        for name, certificate, record_id, declaration_id, citations in entries:
            name = assigned.get(_compact(name), name)
            candidates.append({
                "original_key": original_key, "group_id": group["group_id"],
                "attachment_ids": list(group["attachment_ids"]), "attachment_id": group["attachment_ids"][0],
                "evidence_ref": origin["source_id"], "origin": dict(origin), "person_name": name,
                "certificate_family": certificate.family, "certificate_level": certificate.level,
                "certificate_label": certificate.label, "record_id": record_id, "declaration_id": declaration_id,
                "declaration_refs": [dict(ref) for ref in citations],
                "basis": "historical_declaration_proof_package" if record_id else "maintained_certificate_title",
                "review_status": "pending_original_check",
            })
    # Aliases to one frozen selection should share the same assembly identity
    # everywhere. Conflicting holder labels on one original require review.
    by_original = defaultdict(list)
    for candidate in candidates:
        by_original[candidate["original_key"]].append(candidate)
    result = []
    for rows in by_original.values():
        if len({row["person_name"] for row in rows}) != 1 or rows[0]["person_name"] not in people:
            continue
        declarations = [row for row in rows if row["basis"] == "historical_declaration_proof_package"]
        caption_terms = {(row["certificate_family"], row["certificate_level"]) for row in rows}
        if declarations:
            rows = declarations
        elif len(caption_terms) != 1:
            continue
        alias = rows[0]
        seen = set()
        for row in rows:
            key = (row["certificate_family"], row["certificate_level"])
            if key in seen:
                continue
            seen.add(key)
            result.append({**row, "attachment_ids": alias["attachment_ids"], "attachment_id": alias["attachment_id"],
                           "canonical_group_id": alias["group_id"]})
    return result


def _route_kind(item: dict, requirement_ids: list[str], reqs: dict) -> str | None:
    text = _compact(item["text"])
    if item["kind"] == "staff_score" and item["subject"] and _CERTIFICATE.search(text):
        if any(reqs[key]["category"] in {"technical", "commercial"} and
               reqs[key]["response_mode"] != "procedure" for key in requirement_ids):
            return "staff_score"
    if (item["kind"] == "qualification_note" and _ROSTER_ATTACHMENT.search(_NO_REPEAT_ONLY.sub("", text))
            and (_ROSTER.search(_compact(item["section"])) or _ALL_MEMBERS.search(text))
            and any(reqs[key]["response_mode"] != "procedure" for key in requirement_ids)):
        return "personnel_roster"
    return None


def build_personnel_proof_routes(items: list[dict], requirements: list[dict], material_report: dict,
                                manifest: dict, *, project_people: dict[str, dict[str, list[str]]] | None = None) -> list[dict]:
    """Return evidence-seeking actions for N3's authenticated requirement projections.

    Optional project_people maps roles to names and frozen manual source IDs
    from validated current-project answers. Candidate IDs are proof leads.
    """
    reqs = {row["requirement_id"]: row for row in requirements}
    sources = {row["source_id"]: row for row in manifest.get("sources", [])}
    scoped_items = []
    for item in items:
        text = _compact(item["text"])
        requirement_ids = list(dict.fromkeys(key for key in item["requirement_ids"] if key in reqs))
        proof_instruction = _NO_SCORE_WITHOUT_PROOF.sub("", text)
        if (not item["source_refs"] or not requirement_ids or _NEGATIVE.search(proof_instruction)
                or _NON_PROOF.search(proof_instruction)):
            continue
        kind = _route_kind(item, requirement_ids, reqs)
        if kind is None:
            continue
        people, conflicts = _people_for(item, manifest, sources, project_people or {})
        scoped_items.append((item, text, requirement_ids, kind, people, conflicts))
    named = {name for _, _, _, _, people, _ in scoped_items for name in people}
    inventory = _inventory(material_report, manifest, sources, named) if named else []
    routes = []
    for item, text, requirement_ids, kind, people, conflicts in scoped_items:
        mentions = _option_matches(text) if kind == "staff_score" else []
        options = list(dict.fromkeys(option for _, _, option in mentions))
        relation = _option_relation(text, mentions) if kind == "staff_score" else "not_applicable"
        points = list(dict.fromkeys(_POINTS.findall(text))) if kind == "staff_score" else []
        candidates = []
        if people and (options or kind == "personnel_roster"):
            for candidate in inventory:
                name = candidate["person_name"]
                if name not in people:
                    continue
                observed = CertificateOption(candidate["certificate_family"], candidate["certificate_level"], "exact", "")
                matched = [option.label for option in options if _matches(option, observed)]
                if kind == "personnel_roster" or matched:
                    candidates.append({**candidate, "person_source_refs": list(people[name]),
                                       "matching_options": matched})
        labels = "、".join(option.label for option in options)
        if kind == "staff_score":
            separator = "或" if relation == "or" else "及" if relation == "and" else "、"
            labels = separator.join(option.label for option in options)
            title = f"{item['subject']}评分证书档次待核" + (f"（{labels}）" if labels else "")
            instruction = f"按本评分子项逐项核对{labels}及其适用条件。" if labels else "按本评分子项核清证书类别、等级及允许的证明路径。"
            if relation == "mixed_or_unresolved" or any(option.comparison == "requires_review" for option in options):
                instruction += "原文的证书组合、替代关系或等级顺序须逐项人工核对。"
            if points:
                instruction += "原文分值表述为" + "、".join(points) + "。"
            person_action = "请先确认本评分岗位的拟派人员。"
        else:
            title = "项目组全员名册及人员证书待核"
            instruction = "逐人填写项目组全体成员信息，并核对名册所涉人员证书。"
            if re.search(r"(?:无需|无须|不必)重复", text):
                instruction += "同份原件按该备注只附一次，保留各人员和相应条款的引用。"
            person_action = "请先确认本次项目组全体成员。"
        if people:
            missing = [name for name in people if not any(row["person_name"] == name for row in candidates)]
            person_action = ("已登记人员为" + "、".join(people) + "。") if kind == "personnel_roster" else ""
            if missing:
                person_action += "冻结资料中暂未定位到" + "、".join(missing) + "的适用证书候选，请逐人补查原件。"
            if candidates:
                person_action += "逐页复核候选原件中的持证人、证书类别、档次、有效状态及本条提交条件。"
            if kind == "personnel_roster":
                person_action += "请核对其余成员和名册的完整性。"
        for role, conflict in conflicts.items():
            if conflict == "latest_answer_differs":
                person_action += role + "的本次补录与冻结登记不同，请复核本次补录的人选和依据。"
            else:
                person_action += role + "的人选登记存在不一致，请按本次项目分别核对。"
        routes.append({
            "schema_version": PERSONNEL_PROOF_ROUTES_VERSION,
            "item_id": item["item_id"], "kind": kind, "subject": item["subject"], "section": item["section"],
            "requirement_ids": requirement_ids, "source_refs": list(item["source_refs"]),
            "source_text": item["text"],
            "condition": item.get("condition"), "condition_refs": list(item.get("condition_refs", [])),
            "title": title, "action": instruction + person_action,
            "status": "has_candidates" if candidates else "pending",
            "personnel_scope_conflicts": conflicts,
            "certificate_options": [asdict(option) for option in options],
            "certificate_operator": relation, "score_terms": points,
            "candidate_attachment_ids": list(dict.fromkeys(identity for row in candidates for identity in row["attachment_ids"])),
            "candidates": candidates, "qualification_result": "not_determined", "scoring_result": "not_determined",
        })
    return routes
