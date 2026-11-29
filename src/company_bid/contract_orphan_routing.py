"""Route readable, unowned contract excerpts from the verified source map."""

from collections import defaultdict
from dataclasses import dataclass
import re
from unicodedata import normalize

from .bounded_resolver import _CONTRACT_HEAD, canonical_format_title
from .contract_review_slots import _ARTICLE, _CLAUSE, _number
from .document_map import _ANNEX, _bare_title, _CHAPTER, _ZONE_HEADINGS
from .pdf_running_chrome import page_number


VERSION = "contract-orphan-routing-v2"
_CONTRACT_ROLES = {"contract_terms", "contract_annex"}
_DIRECTIVE_ROLES = {"notice_or_bidder_info", "qualification", "evaluation_scoring", "response_format_section"}
_PROTECTED_BID_USE = {"planned_response_format", "document_map_response_format", "existing_independent_response",
                      "named_annex_submission", "contract_submission_or_signing", "direct_bid_use_within_contract"}
_ANNEX_TITLE = re.compile(r"^(?:合同)?附件\s*([〇零一二三四五六七八九十百0-9]+)(?:\s*[:：、.]\s*|\s+)(.+)$")
_CLAUSE_BREAK = re.compile(r"[。；;!?！？]")
_BID_PHASE = re.compile(r"(?:投标|响应|应答|报价|申请)(?:文件|时|阶段|截止前|材料|资料)|随(?:标|投标|响应|报价)|递交前")
_LOCAL_BID_PHASE = re.compile(r"随(?:本次)?(?:标|投标|响应|应答|报价)(?:文件|材料)?"
                              r"|(?:投标|响应|应答|报价)(?:时|阶段|截止前)"
                              r"|(?:递交|提交)(?:本次)?(?:投标|响应|应答|报价)文件(?:时|前)"
                              r"|(?:投标人|响应人|报价人|供应商)(?:均)?(?:应当?|须|必须|需).{0,40}"
                              r"(?:本次|本项目|本标段)?(?:投标|响应|应答|报价)(?:文件|材料|资料)")
_PERFORMANCE_PHASE = re.compile(r"(?:中标|成交|签约|合同(?:签订|生效|履行|终止|解除))(?:后|之日起|期间|前)"
                                r"|(?:履约|履行|结算|验收|执行合同)期间")
_MANDATORY = re.compile(r"(?<!响)应当?|须|必须|需|请|包括|组成|包含|列入|一并|附送|附上|附具|随(?:标|投标|响应|报价)")
_DELIVER = re.compile(r"提交|递交|报送|附送|附上|附具|包括|组成|包含|作为|列入|装入|上传|签[字章名署]|盖章|填[写报列]")
_DEVIATION = re.compile(r"偏离|偏差|异议")
_CONTRACT_QUALIFIER = re.compile(r"历史|类似|已(?:签订|签署|履行|完成)|业绩|劳动|社保|租赁|证明|示例|复印件|扫描件|原件核验")
_BID_CONDITIONAL = re.compile(r"(?:如|若|有|存在).{0,12}(?:偏离|偏差|异议)|(?:合同|条款).{0,15}(?:偏离|偏差|异议)")
_SEGMENT_JOIN = re.compile(r"[，,、：:]$")
_CONTRACT_SIGN_PAGE = re.compile(r"[（(]?\s*(?:本页|以下|下页)无(?:合同)?正文.{0,42}签[署章]页[）)]?[。.]?$")
_CONTRACT_OBJECT = (r"(?:本(?:项目|次|标段|章|份)?|第[一二三四五六七八九十百0-9]+章)?"
                    r"(?:所附|所列|拟签订的|拟签的|拟签)?(?:合同(?:条款(?:及格式)?|文本|范本|草案|格式|协议书)?|协议书)"
                    r"(?!附件|偏离|偏差|异议|证明|复印件|扫描件)")
_WHOLE_CONTRACT = re.compile(
    r"(?:提交|递交|报送|附[送上具]?|包括|包含|装入|上传|随(?:标|投标|响应|报价)提交)"
    r"(?:经|已|由[^,，]{1,12})?(?:逐[页条]|完整)?(?:签[字章名署]|盖章)?(?:的)?(?:[一二两0-9]+份)?[《“\"]?"
    + _CONTRACT_OBJECT + r"(?:[》”\"]|(?=$|[、,，:：和及并等全原正应须必]))"
    + r"|" + _CONTRACT_OBJECT + r"[》”\"]?(?:应当|应|须|必须|需|请|均需|均须|一并|随标|随响应文件)"
    r"(?:由(?:投标人|响应人|供应商))?(?:逐[页条]|完整|随[标附]|签[字章名署]后|盖章后)*"
    r"(?:提交|递交|报送|附[送上具]|签[字章名署]|盖章|确认)"
)


def _readable(block, units):
    coverage = units[block["unit_id"]]["coverage"]
    return (block.get("origin") in {"native", "ocr"} and block["kind"] in {"paragraph", "table"}
            and coverage["status"] == "read" and not any(coverage.get(key) for key in
                ("error_code", "unmapped_glyphs", "unread_objects", "ignored_objects"))
            and not block.get("read_disposition") and not block.get("illustration_source_use"))


def _citation_ids(item):
    return {key for citation in item["citations"] for key in citation.get("block_ids") or [citation["block_id"]]}


def _position(block):
    return {key: block.get(key) for key in ("block_id", "source_id", "unit_id", "page", "locator", "kind", "origin")}


@dataclass(frozen=True)
class ContractSpan:
    zone_id: str
    chain_start: str
    parent_ids: tuple[str, ...]
    block_ids: tuple[str, ...]
    next_boundary: str | None
    role: str


def _spans(zone, chain_start, body):
    """Preserve a clause and its source ancestors, including across page edges."""
    scope = body[0]["block_id"]
    article = None
    article_number = None
    article_start = 0
    article_context = ()
    clause_numbers = set()
    entries = []
    for index, block in enumerate(body):
        if block["kind"] != "paragraph":
            continue
        text = normalize("NFKC", block["text"]).strip()
        key = block["block_id"]
        annex = zone["zone_role"] == "contract_annex" and _ANNEX_TITLE.fullmatch(text)
        heading = _ARTICLE.fullmatch(text)
        clause = _CLAUSE.fullmatch(text)
        if annex or index == 0:
            scope = key
            article = article_number = None
            clause_numbers.clear()
            entries.append((index, "annex" if annex else "contract_heading", (chain_start,)))
        elif _CONTRACT_SIGN_PAGE.fullmatch(text):
            article = article_number = None
            entries.append((index, "contract_signing", (chain_start, scope)))
        elif heading and (number := _number(heading[1])) and len(text) <= 80:
            article, article_number = key, number
            article_start = index
            clause_numbers.clear()
            entries.append((index, "article", (chain_start, scope)))
        elif clause:
            if int(clause[1]) == article_number and int(clause[2]) > max(clause_numbers, default=0):
                if not clause_numbers:
                    article_context = tuple(b["block_id"] for b in body[article_start + 1:index]
                                            if b["kind"] != "paragraph" or page_number(b["text"]) is None)
                clause_numbers.add(int(clause[2]))
                entries.append((index, "numbered_clause", (chain_start, scope, article, *article_context)))
            else:
                entries.append((index, "clause_parent_unconfirmed", (chain_start, scope)))
                article = article_number = None
    for (start, role, parents), (end, _, _) in zip(entries, [*entries[1:], (len(body), None, ())]):
        selected = body[start:end]
        if not selected:
            continue
        # A number-only paragraph has no proven text role. Keep its own source
        # record instead of treating it as clause content or certified page chrome.
        ids = tuple(b["block_id"] for b in selected if b["kind"] != "paragraph" or page_number(b["text"]) is None)
        boundary = body[end]["block_id"] if end < len(body) else None
        if ids:
            yield ContractSpan(zone["zone_id"], chain_start, tuple(dict.fromkeys(key for key in parents if key not in ids)),
                               ids, boundary, role)
        for block in selected:
            if block["block_id"] not in ids:
                yield ContractSpan(zone["zone_id"], chain_start, tuple(dict.fromkeys((chain_start, scope))),
                                   (block["block_id"],), boundary, "numeric_role_unconfirmed")


def _source_clauses(body):
    """Join same-unit source lines and retain all contributing locations."""
    prior = None
    for block in body:
        text = normalize("NFKC", block["text"]).strip()
        if block["kind"] == "table":
            for row in block.get("rows", ()):
                yield " ".join(row), (block["block_id"],)
        else:
            if (prior and prior["unit_id"] == block["unit_id"] and prior["ordinal"] + 1 == block["ordinal"]
                    and not _CLAUSE_BREAK.search(prior["text"].strip()[-1:]) and
                    (_SEGMENT_JOIN.search(prior["text"].strip()) or len(prior["text"].strip()) >= 16)):
                yield from ((line, (prior["block_id"], block["block_id"])) for line in
                            _CLAUSE_BREAK.split(normalize("NFKC", prior["text"]).strip() + text) if line)
            yield from ((line, (block["block_id"],)) for line in _CLAUSE_BREAK.split(text) if line)
        prior = block if block["kind"] == "paragraph" and text else None


def _directive(text):
    return _BID_PHASE.search(text) and _MANDATORY.search(text) and _DELIVER.search(text)


def _local_bid_directive(text):
    return (_directive(text) and _LOCAL_BID_PHASE.search(text)
            and not _PERFORMANCE_PHASE.search(text) and not _DEVIATION.search(text))


class ContractOrphanRouter:
    """Index positive and conflicting evidence without reclassifying N2 requirements."""

    def __init__(self, document_map, blocks, units, requirements, formats, safe_skips):
        self.blocks = blocks
        self.units = units
        self.spans = {}
        self.unproven = {}
        self.independent_audit_scope = set()
        self.guards = defaultdict(dict)
        if not document_map or not document_map.get("required_reading_complete"):
            return
        ordered = defaultdict(list)
        for block in sorted(blocks.values(), key=lambda b: b["ordinal"]):
            ordered[block["source_id"]].append(block)
        locations = {block["block_id"]: index for body in ordered.values() for index, block in enumerate(body)}

        def span(item):
            start = blocks[item["start_block_id"]]
            return [block for block in ordered[start["source_id"]][locations[start["block_id"]]:locations[item["end_block_id"]] + 1]
                    if block["block_id"] not in safe_skips]

        proven, directives = {}, defaultdict(list)
        for zone in document_map["document_zones"]:
            body = span(zone)
            if not body:
                continue
            first, last = body[0], body[-1]
            role, src = zone["zone_role"], first["source_id"]
            if role in _DIRECTIVE_ROLES | {"other", "technical_spec"}:
                directives[src].extend(b for b in body if _readable(b, units))
            previous = proven.pop(src, None)
            if role not in _CONTRACT_ROLES:
                continue
            if zone.get("is_high_risk_audit_scope"):
                self.independent_audit_scope.update(b["block_id"] for b in body)
            title = first["text"].strip()
            explicit = (role == "contract_terms" and _CONTRACT_HEAD.fullmatch(canonical_format_title(title)) or
                        role == "contract_annex" and _ZONE_HEADINGS[role].fullmatch(_bare_title(title)))
            linked = (role == "contract_annex" and previous is not None and _ANNEX.fullmatch(title) and
                      all(b["block_id"] in safe_skips for b in ordered[src][previous[1] + 1:locations[first["block_id"]]]))
            # Inclusion in an independent risk audit does not establish the
            # role of the chapter's individual contract clauses.
            if (zone.get("reading_incomplete") or first["kind"] != "paragraph" or
                    not _readable(first, units) or not (explicit or linked)):
                self.unproven.update((b["block_id"], (zone["zone_id"], first["block_id"])) for b in body)
                continue
            chain = previous[0] if linked else first["block_id"]
            proven[src] = chain, locations[last["block_id"]]
            self.spans.update((key, item) for item in _spans(zone, chain, body) for key in item.block_ids)

        def guard(keys, reason, evidence):
            for key in keys:
                if key in self.spans or key in self.unproven:
                    self.guards[key].setdefault(reason, set()).update(evidence)

        for row in document_map.get("structural_findings", ()):
            guard(row["block_ids"], "document_map_role_conflict", row["block_ids"])
        for row in document_map.get("format_sections", ()):
            members = span(row)
            guard((b["block_id"] for b in members), "document_map_response_format", [row["title_block_id"]])
        for row in formats:
            key = row["citation"]["block_id"]
            guard([key, *row["content_block_ids"]], "planned_response_format", [key])
        for row in requirements:
            cited = _citation_ids(row)
            if (row["response_mode"] in {"writing", "attachment", "table"} or row["category"] in {"technical", "qualification"}
                    or row.get("format_title") or any(key not in self.spans for key in cited)):
                guard(cited, "existing_independent_response", cited)

        by_chain = defaultdict(list)
        for key, item in self.spans.items():
            by_chain[item.chain_start].append(key)
        source_chains = defaultdict(list)
        for chain in by_chain:
            source_chains[blocks[chain]["source_id"]].append(chain)
        for chain, keys in by_chain.items():
            keys.sort(key=lambda key: blocks[key]["ordinal"])
            src = blocks[chain]["source_id"]
            # Short annex titles only acquire protected use from an explicit
            # filing directive in the same frozen document and source scope.
            annex_keys = defaultdict(list)
            for key in keys:
                item = self.spans[key]
                for title_key in (*item.parent_ids, item.block_ids[0]):
                    title = _ANNEX_TITLE.fullmatch(normalize("NFKC", blocks[title_key]["text"]).strip())
                    if title:
                        for name in (title[0], title[2], f"附件{title[1]}"):
                            annex_keys["".join(name.split())].append(key)
            for text, evidence in _source_clauses(directives[src]):
                if not _directive(text):
                    continue
                compact = "".join(text.split())
                names = [name for name in annex_keys if name in compact]
                if names:
                    reason = "named_annex_submission" if len(source_chains[src]) == 1 else "submission_target_scope_unconfirmed"
                    guard((key for name in names for key in annex_keys[name]), reason, evidence)
                if (_WHOLE_CONTRACT.search(compact) and not _CONTRACT_QUALIFIER.search(compact) and
                        not _BID_CONDITIONAL.search(compact) and not names):
                    reason = "contract_submission_or_signing" if len(source_chains[src]) == 1 else "submission_target_scope_unconfirmed"
                    guard(keys, reason, evidence)
            members = [blocks[key] for key in keys if _readable(blocks[key], units)]
            for block in members:
                text = block["text"].strip()
                if block["kind"] == "paragraph" and _CHAPTER.match(text) and any(
                        _ZONE_HEADINGS[role].fullmatch(_bare_title(text)) for role in _DIRECTIVE_ROLES | {"technical_spec"}):
                    key = block["block_id"]
                    guard(self.spans[key].block_ids, "printed_heading_conflicts_with_contract_role", [key])
            for text, evidence in _source_clauses(members):
                if len({self.spans[key] for key in evidence}) == 1 and _local_bid_directive(text):
                    guard((key for origin in evidence for key in self.spans[origin].block_ids),
                          "direct_bid_use_within_contract", evidence)

    def decision(self, key):
        item = self.spans.get(key)
        audit_scope = key in self.independent_audit_scope
        locations = lambda ids: [_position(self.blocks[k]) for k in sorted(ids, key=lambda k: self.blocks[k]["ordinal"])]
        if item is None:
            if found := self.unproven.get(key):
                zone_id, anchor = found
                evidence = self.guards[key]
                if _readable(self.blocks[key], self.units) and _local_bid_directive(self.blocks[key]["text"]):
                    evidence = {**evidence, "direct_bid_use_within_contract": {key}}
                protected = (_readable(self.blocks[key], self.units) and _PROTECTED_BID_USE.intersection(evidence))
                return {"rule": VERSION, "reason": ("protected_or_conflicting_response" if protected
                                                     else "contract_reading_or_scope_pending"), "zone_id": zone_id,
                        "source_role": "unconfirmed", "source_block_ids": [key], "parent_block_ids": [anchor],
                        "independent_audit_scope": audit_scope, "next_boundary_block_id": None, "next_boundary": None,
                        "locations": locations({anchor, key}),
                        "response_evidence": {kind: locations(ids) for kind, ids in sorted(evidence.items())}}
            return None
        # A proved submission or an ownership conflict in the clause must
        # preserve its context. Existing standalone requirements remain on
        # their original route; another excerpt cannot retire them.
        conflicts = defaultdict(set)
        for member in (*item.parent_ids, *item.block_ids):
            for reason, ids in self.guards[member].items():
                if reason != "existing_independent_response" or member == key:
                    conflicts[reason].update(ids)
        reason = "contract_review_only"
        if any(not _readable(self.blocks[member], self.units) for member in (*item.parent_ids, *item.block_ids)):
            reason = "contract_reading_or_scope_pending"
        elif item.role == "numeric_role_unconfirmed":
            reason = "contract_numeric_layout_pending"
        elif _PROTECTED_BID_USE.intersection(conflicts):
            reason = "protected_or_conflicting_response"
        elif conflicts:
            reason = "contract_response_scope_pending"
        elif item.role == "clause_parent_unconfirmed":
            reason = "contract_clause_parent_pending"
        elif item.role == "contract_heading" and len(item.block_ids) == 1:
            reason = "contract_scope_heading_only"
        return {"rule": VERSION, "reason": reason, "zone_id": item.zone_id, "source_role": item.role,
                "independent_audit_scope": audit_scope,
                "source_block_ids": list(item.block_ids), "parent_block_ids": list(item.parent_ids),
                "next_boundary_block_id": item.next_boundary,
                "next_boundary": _position(self.blocks[item.next_boundary]) if item.next_boundary is not None else None,
                "locations": locations(set(item.block_ids) | set(item.parent_ids)),
                "response_evidence": {kind: locations(ids) for kind, ids in sorted(conflicts.items())}}


def appendix_only(decision):
    return decision and decision["reason"] != "protected_or_conflicting_response"


def appendix_without_resolver(decision):
    # Selected audit material and unproved boundaries still take part in the
    # independent resolver's established question batches. Ownership is final.
    return (decision and not decision["independent_audit_scope"]
            and decision["reason"] in {"contract_review_only", "contract_numeric_layout_pending", "contract_scope_heading_only"})
