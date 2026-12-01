"""Locate prescribed response fields already mounted in the main document."""

from __future__ import annotations

import re
from collections import defaultdict
from hashlib import sha256
from typing import NamedTuple

from docx.text.paragraph import Paragraph

from .response_outline import format_key
from .slots import whole_cell_slot


_QUOTE_HASH = re.compile(r"(?:^|;\s*)quote_sha256=([a-f0-9]{64})(?=;|$)")
_WHOLE_NATIVE_GRID = re.compile(
    r"(?P<location>pdf/page\[[1-9]\d*\]/table\[\d+\]|word/document\.xml/body/block\[\d+\]);"
    r" basis=table_rows_tsv_v1; chars\[0:(?P<end>\d+)\]; quote_sha256=[a-f0-9]{64};"
    r" cells=(?P<cells>r\d+c\d+(?:,r\d+c\d+)*)(?:; through=(?P=location); blocks=[A-Za-z0-9-]+)?"
)
_TOTAL_FORM = re.compile(r"(?:投标|响应|应答)?(?:总?报价|总价)(?:一览|汇总)?表")
# A bill-of-quantities summary is also a quote table: the scored amount is the
# row the tender marks for price evaluation.
_SUMMARY_FORM = re.compile(r"(?:工程)?(?:项目)?(?:清单|费用)?(?:汇总)表|报价汇总表")
# A printed form keeps its own label in the title ("表1 工程项目清单汇总表");
# the label is a document coordinate, not part of the form's name.
_TABLE_LABEL = re.compile(r"^表[\s0-9一二三四五六七八九十.．\-－—]*")
_AMOUNT_FIELD = re.compile(r"(?:金额|合价|价款|报价)(?:[：:]?[（(][^（）()]+[）)])?")
_PRICE_SCORED = re.compile(r"价格评分|评分依据|以此(?:进行)?价格|作为价格评分")
_DETAIL_FORM = re.compile(r"(?:分项(?:费用)?|设备|服务|货物)(?:投标|响应)?(?:报价|价格)(?:明细|汇总)?表")
_TOTAL_FIELD = re.compile(r"(?:(?:投标|响应)?总(?:报价|价)|(?:投标|响应)?报价)(?:[（(][^（）()]+[）)])?")
_DETAIL_FIELD = re.compile(r"(?:不含税|含税)?(?:分项报价|单价|报价|价格)(?:[（(][^（）()]+[）)])?")
_BIDDER_FIELD = re.compile(r"(?:投标人|响应人|应答人|供应商)(?:名称|全称)")
_DETAIL_ITEM = re.compile(r"(?:序号|项目|项目名称|内容|服务内容|货物名称|设备名称)")
_PERIOD_FIELD = re.compile(r"(?:项目|合同)?服务期(?:限)?")
_PERIOD_REVIEW = re.compile(
    r"(?:服务期(?:限)?)?(?:须|应当?)?(?:完全)?(?:响应|符合|满足)(?:本次|本项目)?"
    r"(?:招标|采购|询比采购|磋商)(?:文件)?(?:关于服务期(?:限)?的|的)?(?:有关)?(?:规定|要求)[。.]?")
_LETTER_REVIEW_NOTE = re.compile(
    r"(?:请)?(?:核查|核对|检查)(?:是否(?:明确)?(?:响应|填写|填报)(?:[,]并(?:能|可)?满足(?:采购文件)?要求)?|"
    r"(?:填写|填报)是否(?:准确|完整|一致))[。.]?")
_PENDING = re.compile(r"【待补[^】]*】")


class PrescribedField(NamedTuple):
    paragraph: Paragraph
    pending: bool


class FilledLetterTerm(NamedTuple):
    paragraph: Paragraph
    field: str
    days: str | None
    form_source_ref: str


def letter_term_index_field(label):
    from .source_format_rendering import _DURATION_LABEL, _VALIDITY_LABEL

    label = re.sub(r"\s+", "", label).replace("／", "/")
    if re.fullmatch(_VALIDITY_LABEL, label):
        return "response_validity"
    if re.fullmatch(rf"(?:{_DURATION_LABEL})(?:/(?:项目)?服务期(?:限)?)?", label):
        return "work_duration"
    return None


def quoted_tender_origins(text, refs, sources):
    digest = sha256(text.encode()).hexdigest()
    return {(source.path, source.sha256) for ref in refs if (source := sources[ref]).kind == "tender"
            and source.provenance in {"original", "synthetic"}
            and _QUOTE_HASH.findall(source.locator) == [digest]}


def quoted_native_grid_cells(text, refs, sources):
    """Return the cell inventory of one fully quoted and uniquely located native table."""
    matches = set()
    for ref in refs:
        source = sources[ref]
        claim = _WHOLE_NATIVE_GRID.fullmatch(source.locator)
        if claim and int(claim["end"]) == len(text) and quoted_tender_origins(text, [ref], sources):
            matches.add((source.path, source.sha256, claim["location"], claim["cells"]))
    if len(matches) != 1:
        return ()
    (_, _, _, cells), = matches
    return tuple((int(row), int(column)) for row, column in re.findall(r"r(\d+)c(\d+)", cells))


def _same_line_text(text):
    return re.sub(r"\s+", "", text).strip("：:")


def _original_grid_forms(spec, requirements, sources):
    if spec.proposal_note:
        return
    for restore_fills in (False, True):
        rows = [["" if restore_fills and cell.fact_refs else cell.text for cell in row] for row in spec.rows]
        if spec.header_from_columns:
            rows.insert(0, spec.columns)
        grid = "\n".join("\t".join(row) for row in rows).replace("\r\n", "\n")
        origins = quoted_tender_origins(grid, spec.source_refs, sources)
        if not origins:
            continue
        for rid in spec.requirement_refs:
            req = requirements[rid]
            if req.category != "fixed_table":
                continue
            heading, _, body = req.text.replace("\r\n", "\n").partition("\n")
            if format_key(heading) != format_key(spec.title) or f"\n{grid}\n" not in f"\n{body}\n":
                continue
            if matching := origins & quoted_tender_origins(req.text, req.source_refs, sources):
                yield rows, matching
                break
        return


def _form_title(title):
    """A form's name without its printed table label."""
    return _TABLE_LABEL.sub("", format_key(title))


def _form_fields(title, rows):
    labels = [[_same_line_text(cell) for cell in row] for row in rows]
    if _TOTAL_FORM.fullmatch(title):
        first = [row[0] for row in labels]
        if any(_BIDDER_FIELD.fullmatch(label) for label in first):
            total_rows = [row for row, label in enumerate(first) if _TOTAL_FIELD.fullmatch(label)]
            if len(total_rows) == 1 and len(labels[total_rows[0]]) == 2:
                yield "total", total_rows[0], 0
            for row, label in enumerate(first):
                if _PERIOD_FIELD.fullmatch(label) and len(labels[row]) == 2:
                    yield "period", row, 0
    if _SUMMARY_FORM.fullmatch(title) and len(labels) > 1:
        amount = [column for column, label in enumerate(labels[0]) if _AMOUNT_FIELD.fullmatch(label)]
        if len(amount) == 1:
            scored = [row for row, cells in enumerate(labels[1:], 1)
                      if any(_PRICE_SCORED.search(cell) for cell in cells)]
            aggregate = [row for row, cells in enumerate(labels[1:], 1)
                         if re.fullmatch(r"(?:一|合计|总计|小计)[、.．\s]*", cells[0])]
            chosen = scored if len(scored) == 1 else aggregate if len(aggregate) == 1 else []
            if len(chosen) == 1:
                # The amount cell of the priced row is the only place the
                # tender instructs to calculate the price score from.
                yield "total", chosen[0], amount[0]
                if scored and chosen == scored:
                    # The sheet itself names this row as the price-scoring base,
                    # so a price-scoring row in another document can point at it
                    # without sharing the sheet's source identity.
                    yield "price_base", chosen[0], amount[0]
    if _DETAIL_FORM.fullmatch(title) and len(rows) > 1 and any(_DETAIL_ITEM.fullmatch(label) for label in labels[0]):
        price_columns = [col for col, label in enumerate(labels[0]) if _DETAIL_FIELD.fullmatch(label)]
        if len(price_columns) == 1:
            yield "detail", 0, price_columns[0]


class PrescribedIndexTargets:
    def __init__(self, requirements, sources, tables, quote_values=None, letter_terms=()):
        self.requirements = {req.requirement_id: req for req in requirements}
        self.sources = sources
        self.letter_terms = letter_terms
        self.fields = defaultdict(dict)
        self.projected_periods = {}
        for _, table, spec in tables:
            title = _form_title(spec.title)
            if not (_TOTAL_FORM.fullmatch(title) or _DETAIL_FORM.fullmatch(title) or _SUMMARY_FORM.fullmatch(title)):
                continue
            for rows, origins in _original_grid_forms(spec, self.requirements, sources):
                for role, row, column in _form_fields(title, rows):
                    paragraph = table.cell(row, column).paragraphs[0]
                    # A still-empty slot keeps only its pending marker or the
                    # compact symbol; the cell is the right target all the same.
                    if _same_line_text(_PENDING.sub("", paragraph.text).replace("△", "")) == _same_line_text(
                            rows[row][column]):
                        value = table.cell(row, column + 1).text if role == "period" else ""
                        pending = role == "period" and whole_cell_slot(_PENDING.sub("", value))
                        self.fields[role][paragraph._p] = (PrescribedField(paragraph, pending), origins)
                        if role == "period" and not pending and whole_cell_slot(rows[row][column + 1]):
                            key = (row - int(spec.header_from_columns), column + 1)
                            proof = (quote_values or {}).get(spec.table_id, {}).get(key)
                            if (proof and proof["field"] == "service_period" and value == proof["text"]
                                    and proof["table_source_ref"] in spec.source_refs):
                                term = self.requirements[proof["requirement_id"]]
                                ref = self.sources[proof["source_ref"]]
                                if (term.mandatory and term.category == "commercial" and term.source_refs == [ref.source_id]
                                        and (ref.locator, ref.sha256) == (proof["source_locator"], proof["source_sha256"])
                                        and len(origins) == 1 and origins == quoted_tender_origins(
                                            term.text, term.source_refs, self.sources)):
                                    self.projected_periods[paragraph._p] = origins

    def issuer_filled_period(self, target, evaluation_rows):
        """Confirm one original evaluation row points to the authenticated filled period."""
        evidence = set(evaluation_rows)
        if len(evidence) != 1 or target.paragraph._p not in self.projected_periods:
            return False
        (requirement_id, criterion), = evidence
        requirement = self.requirements[requirement_id]
        origins = quoted_tender_origins(requirement.text, requirement.source_refs, self.sources)
        return (origins == self.projected_periods[target.paragraph._p]
                and _PERIOD_REVIEW.fullmatch(_same_line_text(criterion)) is not None)

    def owns_letter_term(self, field):
        return any(term.field == field for term in self.letter_terms)

    def price_scoring_base(self):
        """The one printed row a summary sheet designates for the price score."""
        candidates = [field for field, _ in self.fields["price_base"].values()]
        return candidates[0] if len(candidates) == 1 else None

    def locate_letter_term(self, field, evaluation_rows):
        """Match one saved letter slot to same-source, equivalent evaluation criteria."""
        from .source_format_rendering import _DURATION_VALUE, _VALIDITY_VALUE, _VALIDITY_VALUE_REVERSED, _form_key

        if not evaluation_rows or not self.letter_terms:
            return None
        origins, days = set(), set()
        patterns = (_DURATION_VALUE,) if field == "work_duration" else (_VALIDITY_VALUE, _VALIDITY_VALUE_REVERSED)
        for requirement_id, criterion in evaluation_rows:
            requirement = self.requirements[requirement_id]
            lines = [_form_key(line) for line in criterion.splitlines() if line.strip()]
            if not lines or any(not _LETTER_REVIEW_NOTE.fullmatch(line) for line in lines[1:]):
                return None
            rule = lines[0]
            matched = next((match for pattern in patterns if (match := pattern.fullmatch(rule))), None)
            identity = quoted_tender_origins(requirement.text, requirement.source_refs, self.sources)
            if matched is None or len(identity) != 1 or "".join(lines) not in _form_key(requirement.text):
                return None
            origins.update(identity)
            days.add(matched["days"])
        if len(origins) != 1 or len(days) != 1:
            return None
        targets = {term.paragraph._p: term.paragraph for term in self.letter_terms if term.field == field and term.days in days
                   and (self.sources[term.form_source_ref].path, self.sources[term.form_source_ref].sha256) in origins}
        return PrescribedField(next(iter(targets.values())), False) if len(targets) == 1 else None

    def locate(self, evaluation_rows, roles):
        origins = set()
        for requirement_id, _ in evaluation_rows:
            requirement = self.requirements[requirement_id]
            origins.update(quoted_tender_origins(requirement.text, requirement.source_refs, self.sources))
        targets = []
        for role in roles:
            candidates = [field for field, forms in self.fields[role].values() if forms & origins]
            if len(candidates) == 1:
                targets.append(candidates[0])
            elif role == "total":
                return []
        return targets
