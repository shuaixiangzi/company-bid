"""Decode a complete writing response with narrowly checked delimiter recovery."""
from __future__ import annotations

import json
import re
from typing import NamedTuple


_JSON_SPACE = r"[ \t\r\n]*"
_ARRAY_AND_SUBSECTION_END = re.compile(rf'{_JSON_SPACE}\]{_JSON_SPACE}\}}')
_SUBSECTION_SUCCESSOR = re.compile(
    rf'{_JSON_SPACE}(?:'
    rf',{_JSON_SPACE}\{{{_JSON_SPACE}(?P<next_subsection>")'
    rf'|\]{_JSON_SPACE}(?:,{_JSON_SPACE}(?P<next_member>")|\}}{_JSON_SPACE}\Z))'
)
_MEMBER_COLON = re.compile(rf'{_JSON_SPACE}:')
_DECODER = json.JSONDecoder()
_SUBSECTION_TEXT_ARRAYS = ("paragraphs", "steps")
_MAX_REPAIRS = 12  # At most one boundary per allowed proposal subsection.


class _Repair(NamedTuple):
    start: int
    end: int
    replacement: str
    probe_at: int
    next_subsection: bool


def decode_writing_candidate(raw_content: str) -> dict:
    """Read a candidate object, preserving ordinary JSON decoder behavior."""
    try:
        candidate = json.loads(raw_content)
    except json.JSONDecodeError as error:
        return _recover_subsection_boundaries(raw_content, error)
    if not isinstance(candidate, dict):
        raise json.JSONDecodeError("Expected a writing response object", raw_content, 0)
    return candidate


def _subsection_successor(text: str, position: int) -> tuple[bool, int | None] | None:
    """Recognize a sibling object, a top-level member or the complete document end."""
    match = _SUBSECTION_SUCCESSOR.match(text, position)
    if match is None:
        return None
    if match.lastgroup is None:
        return False, None
    quote_at = match.start(match.lastgroup)
    try:
        _, key_end = _DECODER.raw_decode(text, quote_at)
    except json.JSONDecodeError:
        return None
    if not _MEMBER_COLON.match(text, key_end):
        return None
    return match.lastgroup == "next_subsection", quote_at


def _repair_at_error(text: str, error: json.JSONDecodeError) -> _Repair | None:
    position = error.pos
    if error.msg == "Expecting ',' delimiter" and text.startswith("}", position):
        # If the next tokens already close both the array and its subsection,
        # the initial brace is redundant. Otherwise test that brace as the
        # real subsection close, with the square bracket missing before it.
        end = _ARRAY_AND_SUBSECTION_END.match(text, position + 1)
        if end and (successor := _subsection_successor(text, end.end())) is not None:
            return _Repair(position, position + 1, "", position, successor[0])
        if (successor := _subsection_successor(text, position + 1)) is not None:
            return _Repair(position, position, "]", position, successor[0])
    if error.msg in {"Expecting ':' delimiter", "Invalid control character at"}:
        # The stray quote starts a member name that runs into the next key,
        # or into formatting whitespace between the two members.
        bracket = text.rfind('],"}', 0, position)
        if bracket != -1 and (successor := _subsection_successor(text, bracket + 4)) is not None:
            next_subsection, quote_at = successor
            if quote_at is not None:
                reached_key = error.msg == "Expecting ':' delimiter" and quote_at + 1 == position
                met_whitespace = (error.msg == "Invalid control character at"
                                  and bracket + 4 <= position < quote_at and text[position] in "\t\r\n")
                if reached_key or met_whitespace:
                    return _Repair(bracket + 1, bracket + 3, "", bracket, next_subsection)
    return None


def _recover_subsection_boundaries(text: str, original_error: json.JSONDecodeError) -> dict:
    error = original_error
    boundaries: list[tuple[int, bool]] = []
    while len(boundaries) < _MAX_REPAIRS:
        repair = _repair_at_error(text, error)
        if repair is None or (boundaries and repair.probe_at <= boundaries[-1][0]):
            break
        boundaries.append((repair.probe_at, repair.next_subsection))
        text = text[:repair.start] + repair.replacement + text[repair.end:]
        try:
            candidate = json.loads(text)
        except json.JSONDecodeError as next_error:
            error = next_error
            continue
        if isinstance(candidate, dict) and _proves_text_array_boundaries(text, boundaries, candidate):
            return candidate
        break
    raise original_error from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous object in damaged writing response")
    return result


def _reject_non_json_constant(_value: str) -> None:
    raise ValueError("Non-JSON constant in damaged writing response")


def _proves_text_array_boundaries(text: str, boundaries: list[tuple[int, bool]], candidate: dict) -> bool:
    # Add a temporary last string at each repaired boundary. Parsing this second copy
    # proves the path and checks that all original JSON values are unchanged.
    markers = {f"\0writing-boundary-probe-{index}": boundary for index, boundary in enumerate(boundaries)}
    for marker, (position, _) in reversed(markers.items()):
        text = text[:position] + "," + json.dumps(marker) + text[position:]
    try:
        annotated = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_non_json_constant)
    except ValueError:
        return False
    subsections = annotated.get("subsections") if isinstance(annotated, dict) else None
    if not isinstance(subsections, list):
        return False
    seen = set()
    for index, subsection in enumerate(subsections):
        if not isinstance(subsection, dict):
            continue
        for field in _SUBSECTION_TEXT_ARRAYS:
            values = subsection.get(field)
            if not isinstance(values, list) or not values or not isinstance(values[-1], str):
                continue
            marker = values[-1]
            if marker not in markers:
                continue
            _, next_subsection = markers[marker]
            if marker in seen or len(values) < 2 or not all(isinstance(value, str) for value in values):
                return False
            has_successor = index + 1 < len(subsections)
            if next_subsection != has_successor or (has_successor and not isinstance(subsections[index + 1], dict)):
                return False
            seen.add(marker)
            values.pop()
    return seen == markers.keys() and annotated == candidate
