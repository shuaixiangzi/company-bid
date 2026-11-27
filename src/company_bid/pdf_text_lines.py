"""Read horizontal native PDF text on proven baselines across font metrics."""
from __future__ import annotations

from collections import defaultdict
import math

from pdfplumber.utils import extract_words


def horizontal_matrix(char):
    value = char.get("matrix")
    if (char.get("upright") is not True or not isinstance(value, (list, tuple)) or len(value) != 6
            or not all(isinstance(part, (float, int)) and math.isfinite(part) for part in value)):
        return None
    a, b, c, d, _, _ = value
    if a > 0 and d > 0 and abs(b) < .0001 and abs(c) < .0001:
        return value
    return None


def native_baseline_tops(chars, order_tops=None):
    """Override extraction tops only for mixed fonts on the same text matrix baseline."""
    tops = dict(order_tops or {})
    # Do not use glyph rectangles to bridge fonts. Their font-specific descents
    # can differ by most of an em even when the matrices share a baseline.
    measured = []
    for char in chars:
        matrix = horizontal_matrix(char)
        if matrix is not None:
            measured.append((matrix[5], char))
    measured.sort(key=lambda item: item[0])
    line_baseline, line = None, []
    for baseline, char in measured:
        if line_baseline is None or baseline - line_baseline > .15:
            _project_mixed_line(line, tops)
            line_baseline, line = baseline, []
        line.append(char)
    _project_mixed_line(line, tops)
    return tops


def _project_mixed_line(line, tops):
    fonts = defaultdict(list)
    for char in line:
        if char["text"].strip():
            fonts[char.get("fontname")].append(char)
    if len(fonts) < 2:
        return
    visible = [char for group in fonts.values() for char in group]
    original_tops = [tops.get(id(char), char["top"]) for char in visible]
    if max(original_tops) - min(original_tops) <= 3:
        return
    sizes = [char["size"] for char in visible]
    if min(sizes) < .8 * max(sizes):
        return
    # The established line stays on the measured top of its dominant font.
    # Prefer using a tall glyph's upper edge on tied font populations.
    anchor = max(fonts.values(), key=lambda group: (len(group), -min(char["top"] for char in group)))
    top = min(tops.get(id(char), char["top"]) for char in anchor)
    tops.update((id(char), top) for char in line)


def projected_chars(chars, tops):
    result = []
    for char in chars:
        if id(char) in tops:
            top = tops[id(char)]
            delta = top - char["top"]
            char = {**char, "top": top, "bottom": char["bottom"] + delta,
                    "doctop": char["doctop"] + delta, "_native_char": char}
        result.append(char)
    return result


def _inside(box, x, y):
    return box[0] <= x < box[2] and box[1] <= y < box[3]


def _outside(boxes, item):
    return not any(_inside(box, (item["x0"] + item["x1"]) / 2, (item["top"] + item["bottom"]) / 2)
                   for box in boxes)


_ROTATED_DIRECTIONS = {90: ("rtl", "ttb"), 180: ("btt", "rtl"), 270: ("ltr", "btt")}


def native_pdf_text_rotation(page):
    """Recognize a page whose native glyphs rotate together with /Rotate."""
    rotation = getattr(page, "rotation", 0)
    if rotation not in _ROTATED_DIRECTIONS:
        return 0
    visible = [char for char in page.chars if char["text"].strip()]
    for char in visible:
        matrix = char.get("matrix")
        if not isinstance(matrix, (list, tuple)) or len(matrix) != 6:
            return 0
        a, b, c, d, _, _ = matrix
        if rotation == 90:
            a, b, c, d = -b, a, -d, c
        elif rotation == 180:
            a, b, c, d = -a, -b, -c, -d
        else:
            a, b, c, d = b, -a, d, -c
        if not (a > 0 and d > 0 and abs(b) < .0001 and abs(c) < .0001):
            return 0
    return rotation if visible else 0


def native_pdf_line_position(box, rotation):
    left, top, right, bottom = box
    if rotation == 90:
        return -right, top
    if rotation == 180:
        return -bottom, -right
    if rotation == 270:
        return left, -bottom
    return top, left


def pdf_page_text_lines(page, table_boxes, claimed_table_chars=()):
    """Share projected line text and exact original glyph geometry between N1 and N3."""
    chars = [char for char in page.chars if id(char) not in claimed_table_chars] if claimed_table_chars else page.chars
    rotation = native_pdf_text_rotation(page)
    if rotation:
        line_dir, char_dir = _ROTATED_DIRECTIONS[rotation]
        words = extract_words(chars, return_chars=True, line_dir=line_dir, char_dir=char_dir,
                              line_dir_rotated=line_dir, char_dir_rotated=char_dir)
        tops = {}
    else:
        tops = native_baseline_tops([char for char in chars if _outside(table_boxes, char)])
        words = (extract_words(projected_chars(chars, tops), return_chars=True)
                 if tops or claimed_table_chars else page.extract_words(return_chars=True))
    for word in words:
        word["line_position"], word["word_position"] = native_pdf_line_position(
            [word[key] for key in ("x0", "top", "x1", "bottom")], rotation)
    groups = []
    for word in sorted(words, key=lambda item: (round(item["line_position"], 1), item["word_position"])):
        chars = [char.get("_native_char", char) for char in word["chars"]]
        geometry = {"x0": min(char["x0"] for char in chars), "x1": max(char["x1"] for char in chars),
                    "top": min(char["top"] for char in chars), "bottom": max(char["bottom"] for char in chars)}
        if not _outside(table_boxes, geometry):
            continue
        entry = {**word, "native_chars": chars, "geometry": geometry}
        if groups and abs(groups[-1][0]["line_position"] - word["line_position"]) <= 3:
            groups[-1].append(entry)
        else:
            groups.append([entry])
    for index, group in enumerate(groups):
        group.sort(key=lambda word: word["word_position"])
        text = " ".join(str(word["text"]) for word in group).strip()
        if text:
            boxes = [word["geometry"] for word in group]
            bbox = [min(box["x0"] for box in boxes), min(box["top"] for box in boxes),
                    max(box["x1"] for box in boxes), max(box["bottom"] for box in boxes)]
            chars = [char for word in group for char in word["native_chars"]]
            yield index, text, bbox, chars, tops
