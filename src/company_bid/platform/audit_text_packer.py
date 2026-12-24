"""Unified zero-silent-truncation packing protocol and omission-finding guard for bid auditing.

Core invariants enforced across every LLM audit module:
1. Fit-first, zero micro-truncation: never apply arbitrary per-row/per-col/per-cell/per-paragraph
   caps when the complete object fits inside the window budget.
2. Structural boundaries only: when a genuinely oversized table, chapter, or OCR batch exceeds
   budget, trim at whole-row / whole-paragraph / whole-page boundaries rather than chopping mid-cell.
3. Zero silent truncation: every trimmed object MUST carry explicit metadata (`truncated=True`,
   `total_rows`/`shown_rows`/`omitted_rows` or `total_paragraphs`/`shown_paragraphs`) AND an inline
   sentinel telling the model what was omitted and forbidding completeness/omission claims on it.
4. Boundary transparency & double-lock guard: every truncation event emits a human-readable notice
   for `report["unverified_items"]`, and `filter_truncated_omission_findings` deterministically
   intercepts LLM "missing/incomplete list" false positives targeting any truncated table/chapter.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Sequence

_OMISSION_ASSERTION_RE = re.compile(
    r"未列全|漏列|仅列[有出]?|只列[有出]?|少列|未包含.*(?:人员|成员|业绩|分项|条目)|"
    r"未列出|遗漏.*(?:人员|成员|业绩|行|条)|表.*缺(?:少|漏)|汇总表.*(?:只有|仅有|缺少|漏掉)|"
    r"缺少\s*[（(]?\s*\d+\s*[)）]?"
)
_TABLE_REF_NUM_RE = re.compile(r"表\s*(\d+)")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _clean_cell_preserve(text: str, *, hard_cell_cap: int = 2400) -> tuple[str, bool]:
    """Normalize a cell while preserving complete multi-line content unless genuinely monstrous."""
    s = _norm(str(text or "")).strip()
    if not s:
        return "", False
    # Collapse redundant horizontal whitespace per line but keep line breaks meaningful inside pricing/cert cells
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    s = "\n".join(ln for ln in lines if ln)
    if len(s) <= hard_cell_cap:
        return s, False
    head = max(400, int(hard_cell_cap * 0.6))
    tail = max(200, hard_cell_cap - head - 40)
    omitted = len(s) - head - tail
    return f"{s[:head]}...[单格超长省略{omitted}字]...{s[-tail:]}", True


def head_tail_trim_explicit(
    text: str,
    limit: int,
    *,
    head_ratio: float = 0.42,
    unit_hint: str = "内容",
) -> tuple[str, bool, int]:
    """Preserve head + tail with an explicit omitted-character sentinel; return (out, truncated, omitted_chars)."""
    s = (text or "").strip()
    if limit <= 0:
        return "", bool(s), len(s)
    if len(s) <= limit:
        return s, False, 0
    if limit <= 120:
        omitted = max(0, len(s) - limit)
        return s[:limit], True, omitted
    est_omitted = max(1, len(s) - limit + 48)
    sep = f"\n...[中间{unit_hint}已折叠约{est_omitted}字，保留首尾，禁止据此断言中间内容缺失]...\n"
    avail = max(40, limit - len(sep))
    head = max(20, int(avail * head_ratio))
    tail = max(20, avail - head)
    omitted = max(0, len(s) - head - tail)
    sep = f"\n...[中间{unit_hint}已折叠约{omitted}字，保留首尾，禁止据此断言中间内容缺失]...\n"
    return s[:head].rstrip() + sep + s[-tail:].lstrip(), True, omitted


def pack_table_bounded(
    rows: Sequence[Sequence[Any]],
    *,
    location: str,
    table_index: int | None = None,
    chapter: str = "",
    max_chars: int = 12_000,
    prefer_head_tail: bool = True,
    header_rows: int = 2,
    hard_cell_cap: int = 2400,
    row_joiner: str = " | ",
    as_matrix: bool = False,
) -> dict[str, Any] | None:
    """Serialize a table with fit-first full retention and explicit whole-row truncation metadata.

    When `as_matrix=True`, returns `rows: list[list[str]]` (for structured JSON tables like pricing);
    when `as_matrix=False`, returns `rows: str` (newline-joined pipe table for text-oriented modules).
    """
    cleaned_rows: list[list[str]] = []
    any_cell_truncated = False
    max_cols = 0
    for raw_row in rows or ():
        cells: list[str] = []
        for raw_cell in raw_row or ():
            val, c_trunc = _clean_cell_preserve(str(raw_cell or ""), hard_cell_cap=hard_cell_cap)
            any_cell_truncated = any_cell_truncated or c_trunc
            cells.append(val)
        if any(cells):
            cleaned_rows.append(cells)
            if len(cells) > max_cols:
                max_cols = len(cells)

    if not cleaned_rows:
        return None

    total_rows = len(cleaned_rows)
    rendered_lines = [row_joiner.join(r) for r in cleaned_rows]
    full_chars = sum(len(ln) + 1 for ln in rendered_lines)

    # Fit-first: return 100% of rows and columns intact when within budget!
    if full_chars <= max_chars:
        result: dict[str, Any] = {
            "location": location,
            "table_index": table_index,
            "chapter": chapter,
            "total_rows": total_rows,
            "shown_rows": total_rows,
            "omitted_rows": 0,
            "total_cols": max_cols,
            "truncated": any_cell_truncated,
            "rows": cleaned_rows if as_matrix else "\n".join(rendered_lines),
        }
        if any_cell_truncated:
            result["truncation_notice"] = f"{location} 个别超长单元格已局部折叠，请以原件为准"
        return result

    # Truly over budget -> whole-row structural trimming with explicit inline sentinel!
    hdr_n = min(max(1, header_rows), total_rows)
    sentinel_reserve = 110
    budget = max(240, max_chars - sentinel_reserve)

    selected_indices: list[int] = []
    used = 0
    for i in range(hdr_n):
        selected_indices.append(i)
        used += len(rendered_lines[i]) + 1

    body_indices = list(range(hdr_n, total_rows))
    if prefer_head_tail and len(body_indices) >= 4:
        # Preserve top ~65% of remaining budget + bottom ~35% (keeps total/summary/last rows!)
        rem = max(0, budget - used)
        head_budget = int(rem * 0.65)
        tail_budget = max(0, rem - head_budget)

        head_pick: list[int] = []
        used_h = 0
        for idx in body_indices:
            cost = len(rendered_lines[idx]) + 1
            if used_h + cost > head_budget and head_pick:
                break
            if used + used_h + cost > budget and (head_pick or selected_indices):
                break
            head_pick.append(idx)
            used_h += cost

        last_head = head_pick[-1] if head_pick else (hdr_n - 1)
        tail_pick: list[int] = []
        used_t = 0
        for idx in range(total_rows - 1, last_head, -1):
            cost = len(rendered_lines[idx]) + 1
            if used_t + cost > tail_budget and tail_pick:
                break
            if used + used_h + used_t + cost > budget:
                break
            tail_pick.append(idx)
            used_t += cost
        tail_pick.reverse()

        selected_indices.extend(head_pick)
        omitted_start = (head_pick[-1] + 2) if head_pick else (hdr_n + 1)  # 1-based human row no
        omitted_end = tail_pick[0] if tail_pick else total_rows
        omitted_count = total_rows - (len(selected_indices) + len(tail_pick))
        sentinel = (
            f"...[原表共 {total_rows} 行，因单表预算仅展示 {len(selected_indices) + len(tail_pick)} 行，"
            f"已省略第 {omitted_start}~{omitted_end} 行（共 {omitted_count} 行），"
            f"严禁据此断言本表漏列条目/人员/业绩/分项]..."
        )
        if as_matrix:
            out_rows = [cleaned_rows[i] for i in selected_indices]
            if omitted_count > 0:
                out_rows.append([sentinel])
            out_rows.extend(cleaned_rows[i] for i in tail_pick)
        else:
            out_lines = [rendered_lines[i] for i in selected_indices]
            if omitted_count > 0:
                out_lines.append(sentinel)
            out_lines.extend(rendered_lines[i] for i in tail_pick)
        shown_rows = len(selected_indices) + len(tail_pick)
    else:
        for idx in body_indices:
            cost = len(rendered_lines[idx]) + 1
            if used + cost > budget and len(selected_indices) > hdr_n:
                break
            selected_indices.append(idx)
            used += cost
        shown_rows = len(selected_indices)
        omitted_count = total_rows - shown_rows
        omitted_start = shown_rows + 1
        sentinel = (
            f"...[原表共 {total_rows} 行，因单表预算仅展示前 {shown_rows} 行，"
            f"已省略第 {omitted_start}~{total_rows} 行（共 {omitted_count} 行），"
            f"严禁据此断言本表漏列条目/人员/业绩/分项]..."
        )
        if as_matrix:
            out_rows = [cleaned_rows[i] for i in selected_indices]
            if omitted_count > 0:
                out_rows.append([sentinel])
        else:
            out_lines = [rendered_lines[i] for i in selected_indices]
            if omitted_count > 0:
                out_lines.append(sentinel)

    notice = (
        f"{location} 共 {total_rows} 行，超长折叠省略 {omitted_count} 行（仅展示 {shown_rows} 行），"
        f"请人工核对省略行内容"
        if omitted_count > 0
        else (f"{location} 个别超长单元格已局部折叠，请以原件为准" if any_cell_truncated else "")
    )
    res: dict[str, Any] = {
        "location": location,
        "table_index": table_index,
        "chapter": chapter,
        "total_rows": total_rows,
        "shown_rows": shown_rows,
        "omitted_rows": omitted_count,
        "total_cols": max_cols,
        "truncated": bool(omitted_count > 0 or any_cell_truncated),
        "rows": out_rows if as_matrix else "\n".join(out_lines),
    }
    if notice:
        res["truncation_notice"] = notice
    return res


def pack_sections_bounded(
    chapter_seq: Sequence[str],
    by_chapter: dict[str, list[tuple[str, str]]],
    *,
    max_body_chars: int = 88_000,
    priority_fn: Callable[[str], float] | None = None,
    chapter_label_fn: Callable[[str], str] | None = None,
    section_id_by_chapter: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], int, bool, list[str], list[dict[str, Any]]]:
    """Pack chapter paragraphs with fit-first zero micro-truncation and explicit boundary metadata.

    Returns:
      (sections_digest, sent_body_chars, any_truncated, truncation_notices, truncated_targets)
    """
    sections_digest: list[dict[str, Any]] = []
    truncation_notices: list[str] = []
    truncated_targets: list[dict[str, Any]] = []
    if not chapter_seq:
        return sections_digest, 0, False, truncation_notices, truncated_targets
    sid_map = section_id_by_chapter or {}

    # Compute exact rendered size across all selected chapters first (fit-first!)
    rendered_by_ch: dict[str, list[str]] = {}
    size_by_ch: dict[str, int] = {}
    for ch in chapter_seq:
        lines = [f"[{loc}] {txt}" for loc, txt in by_chapter.get(ch) or ()]
        rendered_by_ch[ch] = lines
        size_by_ch[ch] = sum(len(ln) + 1 for ln in lines)

    total_rendered = sum(size_by_ch.values())
    if total_rendered <= max_body_chars:
        # 100% FIT-FIRST: ZERO truncation, ZERO paragraph slicing!
        sent_body_chars = 0
        for ch in chapter_seq:
            lines = rendered_by_ch[ch]
            joined = "\n".join(lines)
            sent_body_chars += len(joined)
            label = chapter_label_fn(ch) if chapter_label_fn else ch
            entry_sec: dict[str, Any] = {
                "chapter": label,
                "total_paragraphs": len(lines),
                "shown_paragraphs": len(lines),
                "truncated": False,
                "text": joined,
            }
            if ch in sid_map:
                entry_sec["section_id"] = sid_map[ch]
            sections_digest.append(entry_sec)
        return sections_digest, sent_body_chars, False, truncation_notices, truncated_targets

    # Truly over max_body_chars -> allocate budget across chapters (still never mid-paragraph chop unless > 2800 chars!)
    weights: dict[str, float] = {}
    for ch in chapter_seq:
        ch_len = max(1, size_by_ch[ch])
        mult = float(priority_fn(ch)) if priority_fn else 1.0
        weights[ch] = max(300.0, min(float(ch_len), 18_000.0) * mult)
    total_weight = sum(weights.values()) or 1.0

    sent_body_chars = 0
    any_truncated = False
    sampled_chapters: list[tuple[str, int, int]] = []
    omitted_chapters: list[str] = []
    for ch in chapter_seq:
        label = chapter_label_fn(ch) if chapter_label_fn else ch
        items = by_chapter.get(ch) or ()
        lines_full = rendered_by_ch[ch]
        ch_total = size_by_ch[ch]
        if sent_body_chars >= max_body_chars:
            any_truncated = True
            omitted_chapters.append(label)
            truncated_targets.append({"kind": "chapter", "label": label, "table_index": None})
            continue

        remaining_global = max_body_chars - sent_body_chars
        ch_budget = min(remaining_global, max(600, int(max_body_chars * (weights[ch] / total_weight))))

        if ch_total <= ch_budget:
            joined = "\n".join(lines_full)
            sent_body_chars += len(joined)
            entry_fit: dict[str, Any] = {
                "chapter": label,
                "total_paragraphs": len(lines_full),
                "shown_paragraphs": len(lines_full),
                "truncated": False,
                "text": joined,
            }
            if ch in sid_map:
                entry_fit["section_id"] = sid_map[ch]
            sections_digest.append(entry_fit)
            continue

        any_truncated = True
        head_cap = int(ch_budget * 0.55)
        mid_cap = int(ch_budget * 0.25)
        tail_cap = max(180, ch_budget - head_cap - mid_cap)

        def _cap_para(loc: str, txt: str, cap: int = 2400) -> str:
            if len(txt) <= cap:
                return f"[{loc}] {txt}"
            trimmed, _, _ = head_tail_trim_explicit(txt, cap, unit_hint="段落")
            return f"[{loc}] {trimmed}"

        head_lines: list[str] = []
        used_h = 0
        head_end = 0
        for idx_i, (loc, txt) in enumerate(items):
            entry = _cap_para(loc, txt, cap=max(600, min(2400, head_cap)))
            if used_h + len(entry) > head_cap and head_lines:
                break
            head_lines.append(entry)
            used_h += len(entry) + 1
            head_end = idx_i + 1

        tail_lines: list[str] = []
        used_t = 0
        tail_start = len(items)
        for idx_i in range(len(items) - 1, head_end - 1, -1):
            loc, txt = items[idx_i]
            entry = _cap_para(loc, txt, cap=max(400, min(1800, tail_cap)))
            if used_t + len(entry) > tail_cap and tail_lines:
                break
            tail_lines.append(entry)
            used_t += len(entry) + 1
            tail_start = idx_i
        tail_lines.reverse()

        mid_entries: list[tuple[int, str]] = []
        if tail_start > head_end + 1 and mid_cap > 120:
            mid_slice = [(head_end + off, loc, txt) for off, (loc, txt) in enumerate(items[head_end:tail_start])]
            sticky_imgs = [entry for entry in mid_slice if "张图片/图表" in entry[2]]
            step = max(1, len(mid_slice) // 8)
            sampled = mid_slice[::step]
            seen_mid_idx: set[int] = set()
            merged_mid: list[tuple[int, str, str]] = []
            for entry in sticky_imgs + sampled:
                if entry[0] not in seen_mid_idx:
                    seen_mid_idx.add(entry[0])
                    merged_mid.append(entry)
            merged_mid.sort(key=lambda entry: entry[0])
            used_m = 0
            for orig_i, loc, txt in merged_mid:
                entry_str = _cap_para(loc, txt, cap=max(400, min(1400, mid_cap)))
                if used_m + len(entry_str) > mid_cap and mid_entries:
                    break
                mid_entries.append((orig_i, entry_str))
                used_m += len(entry_str) + 1

        lines = list(head_lines)
        prev_idx = head_end - 1
        if mid_entries:
            first_mid_idx = mid_entries[0][0]
            gap_before = first_mid_idx - prev_idx - 1
            if gap_before > 0:
                lines.append(f"...（此处抽样省略 {gap_before} 段，非连续原文）...")
            for orig_i, entry_str in mid_entries:
                if prev_idx >= 0 and orig_i > prev_idx + 1 and orig_i != first_mid_idx:
                    lines.append(f"...（此处抽样省略 {orig_i - prev_idx - 1} 段，非连续原文）...")
                lines.append(entry_str)
                prev_idx = orig_i
        if tail_lines:
            gap_tail = tail_start - prev_idx - 1
            if gap_tail > 0:
                lines.append(f"...（此处抽样省略 {gap_tail} 段，非连续原文）...")
            else:
                lines.append("...（本节后段）...")
            lines.extend(tail_lines)

        shown_paras = len(head_lines) + len(mid_entries) + len(tail_lines)
        omitted_paras = max(0, len(items) - shown_paras)
        joined = "\n".join(lines)
        sent_body_chars += len(joined)
        entry_trunc: dict[str, Any] = {
            "chapter": label,
            "total_paragraphs": len(items),
            "shown_paragraphs": shown_paras,
            "omitted_paragraphs": omitted_paras,
            "truncated": True,
            "text": joined,
        }
        if ch in sid_map:
            entry_trunc["section_id"] = sid_map[ch]
        sections_digest.append(entry_trunc)
        if omitted_paras > 0:
            sampled_chapters.append((label, len(items), omitted_paras))
            truncated_targets.append({"kind": "chapter", "label": label, "table_index": None})

    # Structured source-side summary (zero downstream string re-parsing!)
    if len(sampled_chapters) <= 3:
        for lbl, tot_p, om_p in sampled_chapters:
            truncation_notices.append(
                f"章节「{lbl}」共 {tot_p} 段，超长抽样省略 {om_p} 段，请人工复核该章节细节"
            )
    else:
        preview = "、".join(lbl for lbl, _, _ in sampled_chapters[:4])
        truncation_notices.append(
            f"长章节抽样省略：共 {len(sampled_chapters)} 节（含 {preview} 等）因单窗容量限制抽样省略部分段落，请重点复核长章节细节"
        )
    if len(omitted_chapters) <= 3:
        for lbl in omitted_chapters:
            truncation_notices.append(f"章节「{lbl}」因全文超长未送入单窗核验，请人工复核该章节")
    else:
        preview = "、".join(omitted_chapters[:4])
        truncation_notices.append(
            f"超长章节未送入单窗：共 {len(omitted_chapters)} 节（含 {preview} 等）因全文超长未送入单窗核验，请人工复核"
        )

    return sections_digest, sent_body_chars, any_truncated, truncation_notices, truncated_targets


def pack_ocr_pages_bounded(
    pages: Sequence[dict[str, Any]],
    *,
    max_total_chars: int,
    max_per_page: int | None = None,
    include_positions: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pack OCR pages using fit-first full retention: never trim pages when total fits inside budget."""
    valid_pages: list[tuple[dict[str, Any], str]] = []
    for p in pages or ():
        txt = (p.get("redacted_text") or p.get("redacted_excerpt") or "").strip()
        if txt:
            valid_pages.append((p, txt))

    if not valid_pages:
        return [], []

    total_chars = sum(len(txt) + 80 for _, txt in valid_pages)
    fits_all = total_chars <= max_total_chars

    # If total exceeds budget, compute dynamic per-page ceiling that leaves short pages 100% intact!
    effective_per_page: int | None = None
    if not fits_all:
        # Water-filling: keep all short pages intact and trim only oversized pages
        lengths = sorted(len(txt) for _, txt in valid_pages)
        rem_budget = max(400, max_total_chars - len(valid_pages) * 80)
        n = len(lengths)
        cap = rem_budget // max(1, n)
        for i, ln in enumerate(lengths):
            left = n - i
            fair = rem_budget // max(1, left)
            if ln <= fair:
                rem_budget -= ln
            else:
                cap = max(200, fair)
                break
        effective_per_page = cap
        if max_per_page is not None:
            effective_per_page = min(max_per_page, effective_per_page)

    packed: list[dict[str, Any]] = []
    truncation_notices: list[str] = []
    used = 0
    dropped_count = 0

    for p, txt in valid_pages:
        if used >= max_total_chars:
            dropped_count += 1
            continue
        rem = max_total_chars - used
        if fits_all:
            take, was_trunc, omitted = txt, False, 0
        else:
            limit = min(rem, effective_per_page or rem)
            take, was_trunc, omitted = head_tail_trim_explicit(txt, limit, head_ratio=0.45, unit_hint="扫描页")
        if not take:
            dropped_count += 1
            continue
        loc = p.get("location") or (f"第 {p.get('page_no')} 页" if p.get("page_no") else "")
        item: dict[str, Any] = {
            "source_id": p.get("candidate_id") or loc,
            "page_no": p.get("page_no"),
            "location": loc,
            "chapter": p.get("chapter") or "",
            "bucket": p.get("bucket") or "other",
            "doc_kind": p.get("doc_kind") or "other",
            "text": take,
        }
        if was_trunc:
            item["truncated"] = True
            item["omitted_chars"] = omitted
        if include_positions:
            for key in ("paragraph_index", "docx_placement", "image_px", "page_coverage"):
                if p.get(key) is not None:
                    item[key] = p[key]
        packed.append(item)
        used += len(take) + 80

    if dropped_count > 0:
        truncation_notices.append(
            f"扫描证明原图较多，另有 {dropped_count} 页超出单窗容量未送入，请对照原件复核"
        )
    return packed, truncation_notices


def filter_truncated_omission_findings(
    findings: Sequence[dict[str, Any]],
    truncated_targets: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Double-lock guard: intercept LLM omission/incompleteness findings targeting truncated tables/chapters.

    Returns (kept_findings, guard_unverified_notes).
    """
    if not findings or not truncated_targets:
        return list(findings), []

    trunc_table_nums: set[int] = set()
    trunc_labels: list[str] = []
    for t in truncated_targets:
        idx = t.get("table_index")
        if idx is not None:
            try:
                trunc_table_nums.add(int(idx))
            except (TypeError, ValueError):
                pass
        lbl = _norm(str(t.get("label") or "")).strip()
        if lbl:
            trunc_labels.append(lbl)
            for m in _TABLE_REF_NUM_RE.finditer(lbl):
                trunc_table_nums.add(int(m.group(1)))

    kept: list[dict[str, Any]] = []
    notes: list[str] = []
    for f in findings:
        title = _norm(str(f.get("title") or ""))
        loc = _norm(str(f.get("location") or ""))
        detail = _norm(str(f.get("detail") or ""))
        combined = f"{title}\n{loc}\n{detail}"
        if _OMISSION_ASSERTION_RE.search(combined):
            hit_label = ""
            for m in _TABLE_REF_NUM_RE.finditer(f"{title} {loc} {detail}"):
                if int(m.group(1)) in trunc_table_nums:
                    hit_label = f"表{m.group(1)}"
                    break
            if not hit_label:
                for lbl in trunc_labels:
                    short_key = re.sub(r"^[\d.、\s]+", "", lbl)
                    if len(short_key) >= 4 and (short_key in loc or short_key in title):
                        hit_label = lbl
                        break
            if hit_label:
                note = f"「{hit_label}」因超长仅展示部分内容，已自动拦截可能由截断导致的漏列推测，请对照原件核对"
                if note not in notes:
                    notes.append(note)
                continue
        kept.append(f)
    return kept, notes


def split_chapters_into_bounded_chunks(
    chapter_seq: Sequence[str],
    by_chapter: dict[str, list[tuple[str, str]]],
    *,
    max_chunk_chars: int = 95_000,
    max_chunks: int = 3,
) -> list[list[str]]:
    """Split an oversized list of chapters along chapter boundaries into <= max_chunks balanced chunks."""
    if not chapter_seq:
        return []
    ch_sizes = [
        sum(len(txt) + len(loc) + 4 for loc, txt in (by_chapter.get(ch) or ()))
        for ch in chapter_seq
    ]
    total = sum(ch_sizes)
    if total <= max_chunk_chars or len(chapter_seq) <= 1 or max_chunks <= 1:
        return [list(chapter_seq)]

    target_chunks = min(max_chunks, max(2, (total + max_chunk_chars - 1) // max_chunk_chars))
    target_per_chunk = total / float(target_chunks)

    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_sz = 0
    for idx, (ch, sz) in enumerate(zip(chapter_seq, ch_sizes)):
        remaining_chapters = len(chapter_seq) - idx
        remaining_slots = target_chunks - len(chunks) - 1
        if cur and remaining_slots > 0 and (
            cur_sz + sz > max_chunk_chars or (cur_sz >= target_per_chunk * 0.85 and remaining_chapters > remaining_slots)
        ):
            chunks.append(cur)
            cur = [ch]
            cur_sz = sz
        else:
            cur.append(ch)
            cur_sz += sz
    if cur:
        chunks.append(cur)
    return chunks


_TENDER_PAGE_SPLIT_RE = re.compile(r"(?m)^\[招标第(\d+)页\][ \t]*\r?\n")
_TENDER_ATTACH_SPLIT_RE = re.compile(r"\n\n(?=\[招标附件[:：])")


def _format_page_ranges(pages: Sequence[int]) -> str:
    if not pages:
        return ""
    nums = sorted(set(int(p) for p in pages))
    ranges: list[str] = []
    start = prev = nums[0]
    for p in nums[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"第{start}页" if start == prev else f"第{start}~{prev}页")
            start = prev = p
    ranges.append(f"第{start}页" if start == prev else f"第{start}~{prev}页")
    if len(ranges) > 6:
        return "、".join(ranges[:6]) + f" 等共 {len(nums)} 页"
    return "、".join(ranges) + f"（共 {len(nums)} 页）"


def pack_tender_bundle_bounded(
    full_text: str,
    *,
    max_chars: int = 160_000,
    anchor_re: re.Pattern[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Pack a multi-file tender bundle with fit-first zero truncation & explicit page/attachment boundary metadata."""
    norm = _norm(full_text or "").strip()
    total_chars = len(norm)
    if total_chars <= max_chars:
        return norm, {
            "full_verbatim": True,
            "truncated": False,
            "total_chars": total_chars,
            "sent_chars": total_chars,
            "omitted_chars": 0,
            "omitted_pages": [],
            "truncation_notices": [],
        }

    notices: list[str] = []
    omitted_pages: list[int] = []

    # 1. Split off `[招标附件:...]` attachments so addenda/BOQ sheets are protected with explicit head+tail if huge
    attach_blocks: list[str] = []
    main_text = norm
    m_att = re.search(r"\n\n\[招标附件[:：]", norm)
    if m_att is not None:
        first_idx = m_att.start()
        main_text = norm[:first_idx]
        attach_tail = norm[first_idx + 2 :]
        attach_budget = min(56_000, int(max_chars * 0.35))
        if len(attach_tail) <= attach_budget:
            attach_blocks.append(attach_tail)
        else:
            raw_atts = _TENDER_ATTACH_SPLIT_RE.split(attach_tail)
            per_att_cap = max(1200, attach_budget // max(1, len(raw_atts)))
            used_att = 0
            for idx_a, att in enumerate(raw_atts, 1):
                rem_a = attach_budget - used_att
                if rem_a < 300:
                    notices.append(f"招标附件 {idx_a} 因总长超限未送入全文，请人工对照原件核对")
                    continue
                lim = min(rem_a, per_att_cap if len(raw_atts) > 1 else rem_a)
                trimmed, was_t, om = head_tail_trim_explicit(att, lim, head_ratio=0.55, unit_hint="招标附件")
                attach_blocks.append(trimmed)
                used_att += len(trimmed) + 2
                if was_t:
                    first_line = att.splitlines()[0][:60] if att.splitlines() else f"招标附件{idx_a}"
                    notices.append(f"{first_line} 超长折叠省略约 {om:,} 字（保留首尾），请人工复核省略内容")

    attach_used = sum(len(b) + 2 for b in attach_blocks)
    main_budget = max(24_000, max_chars - attach_used)

    if len(main_text) <= main_budget:
        joined = "\n\n".join([main_text, *attach_blocks])
        return joined, {
            "full_verbatim": False,
            "truncated": bool(notices) or len(joined) < total_chars,
            "total_chars": total_chars,
            "sent_chars": len(joined),
            "omitted_chars": max(0, total_chars - len(joined)),
            "omitted_pages": omitted_pages,
            "truncation_notices": notices,
        }

    # 2. If main tender has explicit `[招标第N页]` page boundaries, select WHOLE pages (never chop mid-page!)
    page_parts = _TENDER_PAGE_SPLIT_RE.split(main_text)
    if len(page_parts) > 3 and not page_parts[0].strip():
        pages: list[tuple[int, str]] = [
            (int(n), f"[招标第{n}页]\n{body.strip()}")
            for n, body in zip(page_parts[1::2], page_parts[2::2])
            if body.strip()
        ]
        if pages:
            front_budget = min(56_000, int(main_budget * 0.42))
            selected_pnos: set[int] = set()
            used_m = 0
            # Keep generous front overview (cover, notice, instructions, preliminary & scoring tables)
            for pno, block in pages:
                if used_m + len(block) + 2 > front_budget and selected_pnos:
                    break
                selected_pnos.add(pno)
                used_m += len(block) + 2

            # Score remaining pages by anchor hit density (keeps all qualification/scoring/disqual/contract/price pages!)
            remaining = [(pno, block) for pno, block in pages if pno not in selected_pnos]
            scored_rem: list[tuple[int, int, str]] = []
            for pno, block in remaining:
                hits = len(anchor_re.findall(block)) if anchor_re is not None else 0
                scored_rem.append((hits, pno, block))
            scored_rem.sort(key=lambda item: (-item[0], item[1]))
            sentinel_reserve = 260
            for _hits, pno, block in scored_rem:
                if used_m + len(block) + 2 <= main_budget - sentinel_reserve:
                    selected_pnos.add(pno)
                    used_m += len(block) + 2

            omitted_pages = [pno for pno, _ in pages if pno not in selected_pnos]
            ordered_blocks: list[str] = []
            gap_buf: list[int] = []
            for pno, block in pages:
                if pno in selected_pnos:
                    if gap_buf:
                        ordered_blocks.append(
                            f"...[招标主件因超长省略{_format_page_ranges(gap_buf)}，禁止据此断言省略页无要求]..."
                        )
                        gap_buf = []
                    ordered_blocks.append(block)
                else:
                    gap_buf.append(pno)
            if gap_buf:
                ordered_blocks.append(
                    f"...[招标主件因超长省略{_format_page_ranges(gap_buf)}，禁止据此断言省略页无要求]..."
                )
            if omitted_pages:
                notices.insert(
                    0,
                    f"招标主件共 {len(pages)} 页，超长省略{_format_page_ranges(omitted_pages)}，未覆盖章节请人工对照原件核对",
                )
            joined = "\n\n".join([*ordered_blocks, *attach_blocks])
            return joined, {
                "full_verbatim": False,
                "truncated": bool(omitted_pages or notices),
                "total_chars": total_chars,
                "sent_chars": len(joined),
                "omitted_chars": max(0, total_chars - len(joined)),
                "omitted_pages": omitted_pages,
                "truncation_notices": notices,
            }

    # 3. Non-paginated mega-tender (DOCX / plain text): front overview + anchor windows + explicit sentinel
    head_budget = min(56_000, int(main_budget * 0.42))
    parts_out: list[str] = [main_text[:head_budget]]
    used = len(parts_out[0])
    tail_lines = [ln.strip() for ln in main_text[head_budget:].splitlines() if ln.strip()]
    seen_sigs: set[str] = set()
    i = 0
    sentinel_reserve = 160
    while i < len(tail_lines) and used < main_budget - sentinel_reserve:
        ln = tail_lines[i]
        if anchor_re is not None and not anchor_re.search(ln):
            i += 1
            continue
        start = max(0, i - 1)
        end = min(len(tail_lines), i + 14)
        window = "\n".join(tail_lines[start:end])
        sig = re.sub(r"\s+", "", window)[:80]
        if sig in seen_sigs:
            i += 6
            continue
        seen_sigs.add(sig)
        snippet = window[: min(3200, main_budget - sentinel_reserve - used)]
        parts_out.append(snippet)
        used += len(snippet) + 2
        i += 10
    omitted_est = max(0, len(main_text) - used)
    if omitted_est > 200:
        parts_out.append(f"...[招标主件后段因超长抽样省略约 {omitted_est:,} 字，禁止据此断言省略部分无要求]...")
        notices.insert(0, f"招标主件正文超长，后段省略约 {omitted_est:,} 字，未覆盖章节请人工对照原件核对")

    joined = "\n\n".join([*parts_out, *attach_blocks])
    return joined, {
        "full_verbatim": False,
        "truncated": True,
        "total_chars": total_chars,
        "sent_chars": len(joined),
        "omitted_chars": max(0, total_chars - len(joined)),
        "omitted_pages": omitted_pages,
        "truncation_notices": notices,
    }


def compute_waterfill_char_cap(lengths: Sequence[int], total_budget: int, *, min_cap: int = 240) -> int | None:
    """Return None when all items fit inside total_budget; otherwise compute water-filling per-item cap.

    Guarantees all short items stay 100% untouched and only genuinely long items are trimmed.
    """
    if not lengths:
        return None
    if sum(lengths) <= total_budget:
        return None
    sorted_lens = sorted(lengths)
    rem = max(min_cap, total_budget)
    n = len(sorted_lens)
    cap = max(min_cap, rem // max(1, n))
    for idx, ln in enumerate(sorted_lens):
        left = n - idx
        fair = rem // max(1, left)
        if ln <= fair:
            rem -= ln
        else:
            cap = max(min_cap, fair)
            break
    return cap

