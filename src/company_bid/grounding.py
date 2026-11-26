"""Locate a derived label within one selected paragraph or native table cell."""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class GroundedSpan:
    raw_start: int
    raw_end: int
    match_basis: str


def _compact(text):
    characters, offsets = [], []
    for match in re.finditer(r"\s+|\S", text):
        start, end = match.span()
        if match[0].isspace():
            # Joining two numbers separated in the source can change an amount,
            # a range boundary or a numbered sequence.
            if start and end < len(text) and text[start - 1].isdecimal() and text[end].isdecimal():
                characters.append(" ")
                offsets.append(start)
            continue
        characters.append(match[0])
        offsets.append(start)
    return "".join(characters), offsets


def match_grounded_span_normalized(raw_text: str, selection: str) -> list[GroundedSpan]:
    """Return all exact or whitespace-only matches with original coordinates.

    Call for one paragraph or one source cell at a time. No Unicode text or
    punctuation normalization takes place. Exact matches retain precedence at
    the same interval, even when other occurrences require normalization.
    """
    if not selection.strip():
        return []
    matches = {match.span(1): "exact" for match in re.finditer(f"(?=({re.escape(selection)}))", raw_text)}
    compact_text, offsets = _compact(raw_text)
    compact_selection, _ = _compact(selection)
    for match in re.finditer(f"(?=({re.escape(compact_selection)}))", compact_text):
        start, end = match.span(1)
        interval = offsets[start], offsets[end - 1] + 1
        matches.setdefault(interval, "normalized_whitespace_wrap")
    return [GroundedSpan(left, right, basis) for (left, right), basis in sorted(matches.items())]
