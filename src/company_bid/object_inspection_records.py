"""Editable object records derived from an already written technical proposal."""
from dataclasses import dataclass
import re

from .models import HeadingBlock, TableBlock, TableCell, TableMerge, TableSpec, context_digest


_COLUMNS = (
    {"检查对象", "巡检对象", "检测对象", "设备对象", "设备名称", "检验对象"},
    {"检查方法", "检查方法要点", "巡检方法", "检测方法", "方法要点", "检验方法"},
    {"记录字段", "填写字段", "记录项目", "采集字段"},
    {"异常处置与交接", "异常处置", "异常处理", "异常处置及交接", "异常处理与交接"},
)
_OBJECT_LIST = re.compile(r"(?<![不未])(?:涵盖|包括|包含|涉及)[：:]?([^，,。；;：:]{3,120})(?=[，,。；;]|$)")
_FIELD = re.compile(r"[^\W\d_][\w（）()/／ -]{0,17}")
_VALUE_AND_UNIT = {
    "实测值及单位": ("实测值", "单位"),
    "测量值及单位": ("测量值", "单位"),
    "检测值及单位": ("检测值", "单位"),
}


@dataclass(frozen=True)
class InspectionRecords:
    main_record: str
    records: tuple[TableSpec, ...]
    evidence: tuple[dict, ...]
    flow: tuple[tuple[str, str], ...] = ()

    def flow_table(self):
        if not self.flow:
            return None
        stages, outputs = [], []
        widths = []
        for stage, output in self.flow:
            if stages:
                stages.append("→")
                outputs.append(TableCell())
                widths.append(len(self.flow) * 0.065)
            stages.append(stage)
            outputs.append(TableCell(text=output))
            widths.append(1)
        first = self.records[0]
        return TableSpec(table_id=f"{first.table_id}-FLOW", section_id=first.section_id,
                         title="现场记录流向", columns=stages, rows=[outputs], column_widths=widths,
                         source_refs=first.source_refs, requirement_refs=first.requirement_refs)


def _scope_includes(text, objects):
    distinct = set(objects)
    compact = re.sub(r"\s+", "", text)
    for scope in _OBJECT_LIST.findall(compact):
        items = scope.removesuffix("等").split("、")
        explicit = set(items)
        for item in items:
            parts = re.split(r"以及|和|及|与", item)
            if set(parts).issubset(distinct):
                explicit.update(parts)
        if distinct.issubset(explicit):
            return True
    return False


def _record_inputs(table):
    if (table.proposal_note is None or not table.header_from_columns or table.merges
            or len(table.columns) != len(_COLUMNS) or not 2 <= len(table.rows) <= 10):
        return ()
    labels = [label.strip() for label in table.columns]
    columns = [[i for i, label in enumerate(labels) if label in names] for names in _COLUMNS]
    if any(len(matches) != 1 for matches in columns):
        return ()
    inputs = []
    for row in table.rows:
        if any(cell.fact_refs or cell.issue_refs for cell in row):
            return ()
        subject, method, fields, handoff = (row[matches[0]].text.strip() for matches in columns)
        if (not _FIELD.fullmatch(subject) or not (4 <= len(method) <= 160 and 4 <= len(handoff) <= 125)
                or re.search(r"[【】\n]", method + handoff)):
            return ()
        values = [field.strip() for field in re.split(r"[、，,]", fields)]
        values = tuple(label for value in values for label in _VALUE_AND_UNIT.get(value, (value,)))
        if (not 3 <= len(values) <= 12 or len(set(values)) != len(values)
                or any(not _FIELD.fullmatch(value) or value.startswith("待") for value in values)):
            return ()
        inputs.append((subject, method, values, handoff))
    return tuple(inputs) if len({item[0] for item in inputs}) == len(inputs) else ()


def _record_table(table, row_number, item, source_refs):
    subject, method, fields, handoff = item
    rows = [["拟用检查要点", method, "", ""]]
    merges = [TableMerge(row=0, column=1, col_span=3)]
    for index in range(0, len(fields), 2):
        pair = fields[index:index + 2]
        rows.append([pair[0], "", pair[1] if len(pair) == 2 else "", ""])
        if len(pair) == 1:
            merges.append(TableMerge(row=len(rows) - 1, column=1, col_span=3))
    merges.append(TableMerge(row=len(rows), column=1, col_span=3))
    rows.append(["异常与交接", handoff, "", ""])
    return TableSpec(
        table_id=f"{table.table_id}-OBJECT-{row_number}", section_id=table.section_id,
        title=f"{subject}检查记录（拟用）", columns=["字段", "填写", "字段", "填写"],
        rows=[[TableCell(text=value) for value in row] for row in rows],
        source_refs=source_refs, requirement_refs=table.requirement_refs,
        column_widths=[1, 1.7, 1, 1.7], merges=merges, header_from_columns=False, repeat_header_rows=0,
    )


def _stage_flow(block, requirement_id, source_refs):
    if not isinstance(block, TableBlock):
        return ()
    table = block.table
    if (table.proposal_note is None or not table.header_from_columns or table.merges
            or table.requirement_refs != [requirement_id] or not set(source_refs).intersection(table.source_refs)
            or table.columns.count("阶段") != 1 or table.columns.count("输出记录") != 1
            or not 3 <= len(table.rows) <= 5):
        return ()
    stages, records = table.columns.index("阶段"), table.columns.index("输出记录")
    pairs = []
    for row in table.rows:
        stage, record = row[stages], row[records]
        if (any(cell.issue_refs or cell.fact_refs for cell in (stage, record))
                or not 2 <= len(stage.text) <= 9 or not 3 <= len(record.text) <= 36
                or re.search(r"[【】\n]", stage.text + record.text)):
            return ()
        pairs.append((stage.text, record.text))
    return tuple(pairs) if len({stage for stage, _ in pairs}) == len(pairs) else ()


def object_inspection_records(sections, requirements, main_forms):
    """Bind one object matrix to its named main form, task and authenticated tender quote."""
    if not main_forms:
        return {}
    requirement_text = {requirement.requirement_id: requirement.text for requirement in requirements}
    candidates = {}
    for section in sections:
        forms = {form["proposal_block_index"]: form for form in main_forms if form["section_id"] == section.section_id}
        if not forms or section.document_role != "response":
            continue
        branches = {}
        headings = []
        for index, block in enumerate(section.blocks):
            if isinstance(block, HeadingBlock):
                while headings and headings[-1][1].level >= block.level:
                    headings.pop()
                headings.append((index, block))
            branches[index] = tuple(headings)
        for index, block in enumerate(section.blocks):
            if not isinstance(block, TableBlock) or len(block.table.requirement_refs) != 1:
                continue
            table = block.table
            rid, = table.requirement_refs
            inputs = _record_inputs(table)
            if not inputs or not _scope_includes(requirement_text[rid], [item[0] for item in inputs]):
                continue
            branch = next((i for i, heading in branches[index] if rid in heading.requirement_refs), None)
            for form_index, form in forms.items():
                if form["requirement_id"] != rid:
                    continue
                form_branch = next((i for i, h in branches[form_index] if rid in h.requirement_refs), None)
                refs = [ref for ref in form["source_refs"] if ref in table.source_refs]
                if form_branch != branch or not refs:
                    continue
                records = tuple(_record_table(table, number, item, refs) for number, item in enumerate(inputs, 1))
                next_block = section.blocks[index + 1] if index + 1 < len(section.blocks) else None
                flow = _stage_flow(next_block, rid, refs)
                anchor = next_block.table.table_id if flow else table.table_id
                evidence = tuple({
                    "table_id": record.table_id,
                    "main_record_table_id": form["table_id"],
                    "requirement_id": rid,
                    "source_refs": refs,
                    "proposal_table_id": table.table_id,
                    "proposal_row": number,
                    "proposal_row_sha256": context_digest([c.model_dump() for c in table.rows[number - 1]]),
                    "fields": list(item[2]),
                    "record_values": "pending_site_input",
                    **({"flow_table_id": anchor} if flow else {}),
                } for number, (record, item) in enumerate(zip(records, inputs, strict=True), 1))
                candidates.setdefault((section.section_id, rid), []).append(
                    (anchor, InspectionRecords(form["title"].removesuffix("（拟用样表）"), records, evidence, flow)))
    return {anchor: group for matches in candidates.values() if len(matches) == 1 for anchor, group in matches}
