"""Find personnel scoring requirements in the native N1 table inventory."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
import unicodedata


_LABELS = {"评价项目", "评分项目", "评审项目", "评价因素", "评分因素", "评审因素", "评分项", "评分项名称",
           "评审项", "评审内容", "项目", "岗位", "岗位名称", "人员", "人员类别", "人员岗位", "人员职务"}
_CRITERIA = {"评价内容", "评分内容", "评分标准", "评分细则", "评审标准", "评审内容", "评审细则", "得分标准",
             "评审办法", "评分办法", "技术要求", "评审要求", "人员要求", "证明材料", "证明要求", "备注", "说明"}
_SCORE = re.compile(r"(?:分值|评分|得分|最高得分|最高分|标准分|满分|权重分)(?:\(分\))?$")
_NUMBER = r"(?:[0-9０-９]+(?:[.．][0-9０-９]+)?|[零〇一二两三四五六七八九十百]+)"
_SCORE_VALUE = re.compile(rf"{_NUMBER}分?$")
_POINTS = re.compile(rf"(?:得|加|计|获|扣|积|评)(?:分[：:]?)?(?:{_NUMBER}|[\[(]?{_NUMBER}[-~,至]{_NUMBER}[)\]]?)分")
_MAXIMUM = re.compile(rf"(?:满分|最高(?:得分|计|得)?|上限(?:为)?)[：:]?\s*{_NUMBER}\s*分")
_TOTAL = re.compile(r"(?:合计|小计|总计|总分|评分汇总)$")
_STAFF_GROUP = re.compile(r"(?:(?:拟派|拟投入|拟任|现场|主要|管理|专业|关键|服务|本项目|项目|施工|技术)*"
                          r"(?:人员(?:配备|配置|投入|安排|组成|情况|及分工)?|团队(?:配置|组成|情况|人员)?|管理班子)"
                          r"|项目(?:组织|管理)(?:机构|人员)|组织机构及人员(?:配备|配置)|人员及组织机构)(?:评分|评价)?$")
_ROLE = re.compile(r"项目经理\(负责人\)|项目(?:总)?负责人|项目经理|(?:项目)?技术负责人|技术总监|总工程师|"
                   r"(?:现场|施工|作业|合同|质量|安全|服务|设计|监理|专业)负责人|"
                   r"(?:现场|施工|作业|技术|专业|服务|操作|实操|管理|关键|安全|测量|检验|调试|运维)(?:工作|管理|作业)?人员|"
                   r"(?:专职)?(?:安全|质量|测量|资料|材料|施工|预算|造价|试验|检测|监理|劳务|机械|设备|质检)员|"
                   r"(?:电|焊|架子|操作|钳|安装)工")
_COORDINATED_ROLE = re.compile(r"(?:以及|及|和|与|或|、)(?:" + _ROLE.pattern + ")")
_PREFIX = re.compile(r"(?:(?:须|需|应|必须|至少|每|拟)*(?:派|任|投入|配备|提供|担任|安排|设置|有|具有))")
_ENTRY = re.compile(r"(?:(?<=\n)|(?<=[。；;！？])|^)[ \t]*(?P<number>[①②③④⑤⑥⑦⑧⑨⑩]|"
                    r"[(（][0-9０-９一二三四五六七八九十]+[)）]|[0-9０-９]+[.．、](?![0-9０-９]))?")
_SHARED = r"(?:(?:本项(?:目|评分项)?|前述|上述|以上|下列|所有|各(?:类|岗位)?)(?:相关|参评|拟派|项目|岗位|评分)*人员|各岗位|共同(?:要求|提供)|通用要求)"
_NOTE = re.compile(r"(?:(?<=\n)|(?<=[。；;！？])|^)[ \t]*(?:[（(][ \t]*)?"
                   rf"(?:注(?:意|释)?[：:]|备注[：:]|说明[：:]|{_SHARED})")
_NEGATIVE_SCOPE = re.compile(r"除.{1,45}外|不(?:含|包括|适用)|另有要求")
_TYPE_HEAD = re.compile(r"(?:有|具有|持有|具备|取得|提供|提交|符合|满足|拥有|通过|获得|至少)")
_NOTE_ACTION = re.compile(r"(?:须|应|需|必须)?(?:提交|提供|附|出具|加盖|注明|核验|上传|证明|具备|具有|持有|均|按)")
_FOOTER = re.compile(r"[-–—]?([0-9]{1,4})[-–—]?$")
_TERMINAL = "。；;！？!?）)"


def _compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _label(text):
    text = _compact(text)
    return re.sub(rf"\({_NUMBER}分\)$", "", text).rstrip("：:")


@dataclass(frozen=True)
class _Block:
    value: dict
    page: int | None
    readable: bool

    @property
    def text(self):
        return self.value.get("text", "")

    @property
    def kind(self):
        return self.value.get("kind")


@dataclass(frozen=True)
class _Fragment:
    block: _Block
    text: str
    row: int | None = None
    col: int | None = None
    start: int = 0

    def slice(self, start, end):
        return _Fragment(self.block, self.text[start:end], self.row, self.col, self.start + start)

    def ref(self):
        ref = {"block_id": self.block.value["block_id"], "page": self.block.page,
               "start_char": self.start, "end_char": self.start + len(self.text)}
        if self.row is not None:
            ref.update(row=self.row, col=self.col)
        return ref


def _section(parts, start=0, end=None):
    """Slice a joined view while keeping exact original cell or paragraph offsets."""
    fragments, offset = [], 0
    for part in parts:
        edge = offset + len(part.text)
        left, right = max(start, offset), edge if end is None else min(end, edge)
        if left < right:
            value = part.text[left - offset:right - offset]
            if value.strip():
                fragments.append(part.slice(left - offset + len(value) - len(value.lstrip()),
                                            left - offset + len(value.rstrip())))
        offset = edge + 1
    return fragments


def _joined(parts):
    return "\n".join(part.text for part in parts)


@dataclass
class _Role:
    subject: str
    parts: list[_Fragment]
    score: _Fragment | None = None


@dataclass
class _Note:
    parts: list[_Fragment]
    preceding_role_count: int
    row_subject: str | None = None
    problem: str | None = None
    unknown_role_scope: bool = False


@dataclass
class _Group:
    roles: list[_Role] = field(default_factory=list)
    notes: list[_Note] = field(default_factory=list)
    navigation: list[dict] = field(default_factory=list)
    pending: list[_Fragment] = field(default_factory=list)
    pending_subject: str | None = None
    pending_score: _Fragment | None = None
    family_label: str | None = None

    def note(self, parts, subject=None, problem=None, *, unknown_role_scope=False):
        self.notes.append(_Note(parts, len(self.roles), subject, problem, unknown_role_scope))


@dataclass(frozen=True)
class _Columns:
    label: int
    criteria: tuple[int, ...]
    points: int


@dataclass
class _Table:
    block: _Block
    rows: list[list[str]]
    columns: _Columns
    header: int
    navigation: dict | None = None

    def cell(self, row, col):
        return _Fragment(self.block, self.rows[row][col], row, col)

    def body(self, row):
        return [self.cell(row, col) for col in self.columns.criteria if self.rows[row][col].strip()]


def _blocks(document):
    for unit in document.get("units", []):
        coverage = unit.get("coverage", {})
        ignored = {entry.get("locator") for entry in coverage.get("ignored_objects", [])
                   if isinstance(entry, dict) and entry.get("locator")}
        for block in unit.get("blocks", []):
            readable = (block.get("origin") == "native" and coverage.get("status", "read") == "read"
                        and block.get("locator") not in ignored and not block.get("read_disposition")
                        and not block.get("illustration_source_use"))
            yield _Block(block, unit.get("page"), readable)


def _box(block):
    box = block.value.get("bbox")
    if (isinstance(box, list) and len(box) == 4 and all(type(n) in (float, int) for n in box)
            and box[0] < box[2] and box[1] < box[3]):
        return box
    return None


def _footer_marks(blocks):
    # A printed page number is furniture only when its neighbor has the next number.
    candidates = {}
    for i, block in enumerate(blocks):
        if i + 1 < len(blocks) and blocks[i + 1].page == block.page:
            continue
        if block.readable and block.kind == "paragraph" and type(block.page) is int:
            token = _FOOTER.fullmatch(_compact(block.text))
            if token and _box(block):
                candidates[block.page] = (int(token[1]), block)
    return {page: block for page, (number, block) in candidates.items() if any(
        candidates.get(page + step, (None,))[0] == number + step for step in (-1, 1))}


def _header(rows):
    for row_no, row in enumerate(rows[:3]):
        values = [_compact(cell).strip("：:") for cell in row]
        labels = [col for col, cell in enumerate(values) if cell in _LABELS]
        scores = [col for col, cell in enumerate(values) if _SCORE.fullmatch(cell)]
        if len(scores) != 1 or not labels:
            continue
        label = labels[0]
        criteria = tuple(col for col, cell in enumerate(values) if col != label and cell in _CRITERIA)
        if criteria:
            return row_no, _Columns(label, criteria, scores[0])
    return None


def _grid_edges(block, count):
    box, widths = _box(block), block.value.get("column_widths", [])
    if box is None or len(widths) != count or any(type(width) not in (int, float) or width <= 0 for width in widths):
        return None
    edges = [box[0]]
    for width in widths:
        edges.append(edges[-1] + width)
    return edges if abs(edges[-1] - box[2]) <= 1 else None


def _continued(previous, block, count, footers):
    left = previous.block
    if type(left.page) is not int or block.page != left.page + 1 or len(previous.rows[0]) != count:
        return False
    if any(_TOTAL.fullmatch(_label(row[previous.columns.label])) for row in previous.rows[previous.header + 1:]):
        return False
    a, b, footer = _grid_edges(left, count), _grid_edges(block, count), footers.get(left.page)
    if a is None or b is None or footer is None or any(abs(x - y) > 1.5 for x, y in zip(a, b, strict=True)):
        return False
    baseline = _box(footer)[1]
    return 0 <= baseline - _box(left)[3] <= 60 and _box(block)[1] <= .18 * baseline


def _table(block, previous, footers):
    rows = block.value.get("rows", [])
    if (not block.readable or block.kind != "table" or not rows or not isinstance(rows[0], list) or not rows[0]
            or any(not isinstance(row, list) or len(row) != len(rows[0]) or any(not isinstance(cell, str) for cell in row)
                   for row in rows)):
        return None
    header = _header(rows)
    continued = previous and _continued(previous, block, len(rows[0]), footers)
    if continued and (header is None or header[1] == previous.columns):
        nav = {"reason": "核对分页处的评分表表头和列位置", "pages": [previous.block.page, block.page],
               "outcome": "原表与次页网格同列，续页沿用评分列，分别按人员行和相邻行定位"}
        return _Table(block, rows, previous.columns, header[0] if header else -1, nav)
    if header:
        return _Table(block, rows, header[1], header[0])
    return None


def _role_start(text):
    content = _compact(text)
    match = _ROLE.search(content[:95])
    if match and (match.start() == 0 or _PREFIX.match(content[:match.start()])):
        if (not re.search(r"[。；;！？!?]", content[:match.start()]) and
                not _COORDINATED_ROLE.match(content[match.end():])):
            return match[0]
    return None


def _note_boundaries(text):
    for entry in _NOTE.finditer(text):
        yield entry.start(), "note", None


def _role_boundaries(text):
    for entry in _ENTRY.finditer(text):
        at = entry.start()
        if at and text[at - 1] == "\n" and not entry["number"] and not text[:at].rstrip().endswith(tuple(_TERMINAL)):
            continue
        subject = _role_start(text[entry.end():entry.end() + 110])
        if subject:
            yield at, "role", subject
        elif entry["number"]:
            yield at, "unknown", None


def _split_staff(group, parts, subject=None, score=None):
    text = _joined(parts)
    boundaries = {at: (kind, name) for at, kind, name in _role_boundaries(text)} if subject is None else {}
    boundaries.update({at: (kind, name) for at, kind, name in _note_boundaries(text)})
    boundaries.setdefault(0, ("role" if subject else "unknown", subject))
    starts = sorted(boundaries)
    for at, end in zip(starts, [*starts[1:], len(text)], strict=True):
        kind, name = boundaries[at]
        selection = _section(parts, at, end)
        if not selection:
            continue
        if kind == "role":
            group.roles.append(_Role(name, selection, score))
        elif kind == "note":
            group.note(selection, subject)
        else:
            entry = _ENTRY.match(text, at)
            uncertain_role = bool((entry and entry["number"]) or _POINTS.search(_compact(_joined(selection))))
            group.note(selection, problem="人员评分内容中的岗位或共同条件无法确定",
                       unknown_role_scope=uncertain_role)


def _clauses(text):
    start, depth = 0, 0
    for offset, char in enumerate(text):
        if char in "（(【《":
            depth += 1
        elif char in "）)】》":
            depth = max(0, depth - 1)
        elif depth == 0 and char in "。；;！？!?":
            yield start, offset + 1
            start = offset + 1
    if start < len(text):
        yield start, len(text)


def _bands(parts):
    text = _joined(parts)
    starts = [0]
    scored = False
    for start, end in _clauses(text):
        compact = _compact(text[start:end])
        if _POINTS.search(compact):
            if scored and _TYPE_HEAD.match(compact):
                starts.append(start)
            scored = True
    for start, end in zip(starts, [*starts[1:], len(text)], strict=True):
        yield _section(parts, start, end)


def _note_prefix(note):
    text = _compact(_joined(note.parts))
    return re.sub(r"^\(?(?:注(?:意|释)?|备注|说明)[：:]?", "", text).lstrip("(")


def _note_scope(note, roles, unknown_before, unknown_after):
    text = _compact(_joined(note.parts))
    prefix = _note_prefix(note)
    target = _NOTE_ACTION.split(prefix, maxsplit=1)[0]
    names = {match[0] for match in _ROLE.finditer(target)}
    if prefix.startswith(("前述", "上述", "以上")):
        scope, uncertain = roles[:note.preceding_role_count], unknown_before
    elif prefix.startswith("下列"):
        scope, uncertain = roles[note.preceding_role_count:], unknown_after
    else:
        scope, uncertain = roles, unknown_before or unknown_after
    if _NEGATIVE_SCOPE.search(text) or names - set(scope):
        return [], "备注含例外或无法对应的岗位，适用范围待核"
    if names:
        return [role for role in scope if role in names], None
    if re.match(_SHARED, prefix):
        if uncertain:
            return [], "共同备注涉及未识别的评分子项，适用岗位待核"
        if scope:
            return list(dict.fromkeys(scope)), None
    if note.row_subject and note.row_subject in roles:
        return [note.row_subject], None
    return [], "共同备注的适用岗位缺少明确原文范围"


def _item(document, group, kind, subject, parts, *, subjects=None, subject_refs=None, unresolved=None):
    refs = [part.ref() for part in parts]
    source_id = document["source_id"]
    key = json.dumps([source_id, kind, subject, refs], ensure_ascii=False, sort_keys=True)
    item = {"item_id": "STAFF-" + sha256(key.encode()).hexdigest()[:20], "source_id": source_id,
            "subject": subject, "kind": kind, "text": _joined(parts), "refs": refs}
    if subjects is not None:
        item["subjects"] = subjects
    if subject_refs:
        item["subject_refs"] = subject_refs
    if group.navigation:
        item["navigation"] = list(group.navigation)
    if unresolved:
        item["unresolved"] = unresolved
    return item


def _role_refs(role):
    chars, offsets = [], []
    for at, char in enumerate(_joined(role.parts)):
        for folded in unicodedata.normalize("NFKC", char):
            if not folded.isspace():
                chars.append(folded)
                offsets.append(at)
    start = "".join(chars).find(role.subject)
    if start == -1:
        return []
    stop = start + len(role.subject) - 1
    return [part.ref() for part in _section(role.parts, offsets[start], offsets[stop] + 1)]


def _note_role_refs(note, subjects, roles, role_refs):
    """Use the nearest role declaration on the side the note actually addresses."""
    order = list(range(note.preceding_role_count - 1, -1, -1))
    order.extend(range(note.preceding_role_count, len(roles)))
    if _note_prefix(note).startswith("下列"):
        order = list(range(note.preceding_role_count, len(roles)))
    refs = {}
    for index in order:
        role = roles[index]
        if role in subjects and role_refs[index]:
            refs.setdefault(role, role_refs[index])
    return {subject: refs[subject] for subject in subjects if subject in refs}


def _group_items(document, group):
    roles = [role.subject for role in group.roles]
    role_refs = [_role_refs(role) for role in group.roles]
    for role, subject_refs in zip(group.roles, role_refs, strict=True):
        for band in _bands(role.parts):
            terms = _compact(_joined(band))
            unresolved = None if role.score or _POINTS.search(terms) or _MAXIMUM.search(terms) else "分值依据待核"
            if role.score:
                band.append(role.score)
            yield _item(document, group, "staff_score", role.subject, band, subject_refs=subject_refs,
                        unresolved=unresolved)
    unknown_positions = [index for index, note in enumerate(group.notes) if note.unknown_role_scope]
    for index, note in enumerate(group.notes):
        unknown_before = bool(unknown_positions and unknown_positions[0] < index)
        unknown_after = bool(unknown_positions and unknown_positions[-1] > index)
        subjects, unresolved = _note_scope(note, roles, unknown_before, unknown_after)
        subject = subjects[0] if len(subjects) == 1 else "共同"
        subjects = list(dict.fromkeys(subjects))
        scope_refs = _note_role_refs(note, subjects, roles, role_refs)
        if len(scope_refs) != len(subjects):
            unresolved = "缺少共同备注所涉岗位的原文标识，适用范围待核"
        item = _item(document, group, "staff_score_note", subject, note.parts, subjects=subjects,
                     subject_refs=[ref for refs in scope_refs.values() for ref in refs], unresolved=note.problem or unresolved)
        if scope_refs:
            item["subject_refs_by_role"] = scope_refs
        yield item


def _finish_pending(group):
    if group.pending:
        _split_staff(group, group.pending, group.pending_subject, group.pending_score)
        group.pending = []
        group.pending_subject = None
        group.pending_score = None


def _row_continuation(table, row_no, group, body):
    previous = _joined(group.pending).rstrip()
    first = group.pending[0]
    if not previous:
        return False
    if not previous.endswith(tuple(_TERMINAL)) or _NOTE.match(_joined(body)):
        return True
    return first.block is table.block and any(
        merge.get("row") == first.row and merge.get("column") == table.columns.label
        and row_no < first.row + merge.get("row_span", 1) for merge in table.block.value.get("merges", [])
    )


def _table_rows(table, group, groups):
    for row_no in range(table.header + 1, len(table.rows)):
        row, cols = table.rows[row_no], table.columns
        label, score = _label(row[cols.label]), _compact(row[cols.points])
        body = table.body(row_no)
        if group and body and not label and not score and group.pending and _row_continuation(table, row_no, group, body):
            group.pending.extend(body)
            continue
        is_note = label in {"备注", "注", "说明", "材料说明", "共同要求"} or (not label and _NOTE.match(_joined(body)))
        if group is None and body and not score and is_note and _compact(_joined(body)).startswith("下列"):
            group = _Group()
            groups.append(group)
        if group and body and not score and is_note:
            _finish_pending(group)
            note = [table.cell(row_no, cols.label), *body] if label else body
            group.note(_section(note))
            continue
        if _TOTAL.fullmatch(label):
            if group:
                _finish_pending(group)
            break
        role = _ROLE.fullmatch(label)
        if body and _SCORE_VALUE.fullmatch(score) and (role or _STAFF_GROUP.fullmatch(label)):
            if group:
                _finish_pending(group)
            if group is None or (not role and group.family_label != label and group.roles):
                group = _Group(family_label=None if role else label)
                groups.append(group)
            if table.navigation and table.navigation not in group.navigation:
                group.navigation.append(table.navigation)
            if role:
                group.pending = [table.cell(row_no, cols.label), *body]
                group.pending_subject = role[0]
                group.pending_score = _section([table.cell(row_no, cols.points)])[0]
            else:
                group.pending = body
                group.family_label = label
            continue
        if group:
            _finish_pending(group)
        group = None
    return group


def _orphan_rows(document, block, previous):
    """Retain a plausible continuation when its table ancestry cannot be proved."""
    if (previous is None or not block.readable or block.kind != "table" or type(previous.block.page) is not int
            or block.page != previous.block.page + 1):
        return []
    rows = block.value.get("rows", [])
    cols = previous.columns
    if (not rows or any(not isinstance(row, list) or len(row) != len(previous.rows[0]) or
                        any(not isinstance(cell, str) for cell in row) for row in rows)
            or any(_TOTAL.fullmatch(_label(row[cols.label])) for row in previous.rows[previous.header + 1:])):
        return []
    candidate = _Table(block, rows, cols, -1)
    group = _Group(navigation=[{"reason": "核对疑似人员续表的前一页", "pages": [previous.block.page, block.page],
                                "outcome": "现有表头或页边证据不足，评分列归属待核"}])
    items = []
    for row_no, row in enumerate(rows):
        label = _label(row[cols.label])
        staff = _STAFF_GROUP.fullmatch(label) or _ROLE.fullmatch(label)
        if staff and candidate.body(row_no) and _SCORE_VALUE.fullmatch(_compact(row[cols.points])):
            parts = [candidate.cell(row_no, col) for col in range(len(row))]
            items.append(_item(document, group, "staff_score_note", "共同", _section(parts),
                               unresolved="疑似人员评分续表缺少可验证的表头或跨页列位置"))
    return items


def staff_scoring_items(parsed: dict) -> list[dict]:
    """Produce source spans for native staff configuration scores and their notes.

    Pages are physical N1 page numbers. Cell indices and source offsets are zero based;
    end offsets are exclusive. Each fragment can be checked without the PDF's window plan.
    """
    results = []
    for document in parsed.get("documents", []):
        if document.get("role") != "tender":
            continue
        blocks = list(_blocks(document))
        footers = _footer_marks(blocks)
        previous, group, groups = None, None, []
        for block in blocks:
            if footers.get(block.page) is block:
                continue
            table = _table(block, previous, footers)
            if table:
                if group and not table.navigation:
                    _finish_pending(group)
                    group = None
                if group and table.navigation:
                    group.navigation.append(table.navigation)
                group = _table_rows(table, group, groups)
            else:
                results.extend(_orphan_rows(document, block, previous))
                if group:
                    _finish_pending(group)
                    if (previous and block.page == previous.block.page and block.readable and block.kind == "paragraph"
                            and _NOTE.match(block.text)):
                        group.note(_section([_Fragment(block, block.text)]))
                    group = None
            previous = table
        if group:
            _finish_pending(group)
        results.extend(item for group in groups for item in _group_items(document, group))
    return results
