"""Decode a complete writing response with narrowly checked delimiter recovery."""
from __future__ import annotations

import json
import re


_JSON_SPACE = r"[ \t\r\n]*"
_EXTRA_STEPS_BRACE = re.compile(
    rf'\}}{_JSON_SPACE}\]{_JSON_SPACE}\}}{_JSON_SPACE}\]{_JSON_SPACE},{_JSON_SPACE}"coverage"{_JSON_SPACE}:'
)
_NEXT_SUBSECTION = re.compile(rf'\](,")\}}{_JSON_SPACE},{_JSON_SPACE}\{{{_JSON_SPACE}"\Z')
_NEXT_TOP_LEVEL = re.compile(rf'\](,")\}}{_JSON_SPACE}\]{_JSON_SPACE},{_JSON_SPACE}"\Z')
_MAX_REPAIRS = 12  # At most one boundary per allowed proposal subsection.


def decode_writing_candidate(raw_content: str) -> dict:
    """Read a candidate object, preserving ordinary JSON decoder behavior."""
    try:
        candidate = json.loads(raw_content)
    except json.JSONDecodeError as error:
        return _recover_subsection_boundaries(raw_content, error)
    if not isinstance(candidate, dict):
        raise json.JSONDecodeError("Expected a writing response object", raw_content, 0)
    return candidate


def _repair_at_error(text: str, error: json.JSONDecodeError) -> tuple[int, int, int, str] | None:
    position = error.pos
    if error.msg == "Expecting ',' delimiter" and _EXTRA_STEPS_BRACE.match(text, position):
        return position, position + 1, position, "coverage"
    if error.msg != "Expecting ':' delimiter":
        return None
    for pattern, following_key in ((_NEXT_SUBSECTION, "heading"), (_NEXT_TOP_LEVEL, "proposed_tables")):
        if not text.startswith(f'{following_key}"', position):
            continue
        if match := pattern.search(text, 0, position):
            start, end = match.span(1)
            return start, end, start - 1, following_key
    return None


def _recover_subsection_boundaries(text: str, original_error: json.JSONDecodeError) -> dict:
    error = original_error
    boundaries: list[tuple[int, str]] = []
    while len(boundaries) < _MAX_REPAIRS:
        repair = _repair_at_error(text, error)
        if repair is None:
            break
        start, end, probe_at, following_key = repair
        if boundaries and probe_at <= boundaries[-1][0]:
            break
        boundaries.append((probe_at, following_key))
        text = text[:start] + text[end:]
        try:
            candidate = json.loads(text)
        except json.JSONDecodeError as next_error:
            error = next_error
            continue
        if isinstance(candidate, dict) and _proves_steps_boundaries(text, boundaries, candidate):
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


def _proves_steps_boundaries(text: str, boundaries: list[tuple[int, str]], candidate: dict) -> bool:
    # Add a temporary last step exactly at each repaired boundary. Parsing this
    # second copy proves the edit's location without scanning or changing strings.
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
        steps = subsection.get("steps") if isinstance(subsection, dict) else None
        if not isinstance(steps, list) or not steps or not isinstance(steps[-1], str):
            continue
        marker = steps[-1]
        if marker not in markers:
            continue
        _, following_key = markers[marker]
        if marker in seen or len(steps) < 2 or not all(isinstance(step, str) for step in steps):
            return False
        if following_key == "heading":
            successor = subsections[index + 1] if index + 1 < len(subsections) else None
            if not isinstance(successor, dict) or not isinstance(successor.get("heading"), str):
                return False
        elif index != len(subsections) - 1 or not isinstance(annotated.get(following_key), list):
            return False
        seen.add(marker)
        steps.pop()
    return seen == markers.keys() and annotated == candidate
