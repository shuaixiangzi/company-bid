"""Normalize response headings and identify heading-only placeholders."""

import re

from .document_map import _bare_title


_ORDINAL = re.compile(r"^(?:第([一二三四五六七八九十百]+)[章节篇]|([一二三四五六七八九十百]+)[、.．\s]|[（(]([一二三四五六七八九十百]+)[）)])")
_PENDING_ONLY = re.compile(r"(?:【(?:待补|待核)[^】]*】\s*|(?:[（(])?(?:待补(?:充|填)?|待核(?:对|实)?|待填写|请填写|待完善|[_＿]{2,})(?:[）)])?[。；;]?\s*)+")
_COVER_CHAPTER = re.compile(r"(?:投标|响应)文件(?:封面)?|封面")


def format_key(title):
    title = re.sub(r"(?:\s*[.．·…]{2,}\s*|\t+)\d+\s*$", "", title)
    title = re.sub(r"^[一二三四五六七八九十百]+\s+", "", title.strip())
    return re.sub(r"\s+", "", _bare_title(title)).rstrip("：:")


def chapter_topic(title):
    key = re.sub(r"[（(][^（）()]+[）)]$", "", format_key(title))
    return "其他资料" if key == "其他材料" else key


def format_keys(title):
    ordinal = _ORDINAL.match(title.strip())
    keys = {format_key(title)}
    if ordinal:
        keys.add((ordinal.lastindex, ordinal[ordinal.lastindex], chapter_topic(title)))
    return keys


def heading_or_pending(text, title):
    return all(not line or line.isdigit() or bool(_PENDING_ONLY.fullmatch(line)) or
               bool(format_keys(line) & format_keys(title))
               for line in map(str.strip, text.splitlines()))


def cover_heading(title):
    return bool(_COVER_CHAPTER.fullmatch(format_key(title)))
