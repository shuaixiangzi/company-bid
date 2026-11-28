"""Normalize response headings and identify heading-only placeholders."""

import re

from .document_map import _bare_title


_ORDINAL = re.compile(r"^(?:第([一二三四五六七八九十百]+)[章节篇]|([一二三四五六七八九十百]+)[、.．\s]|[（(]([一二三四五六七八九十百]+)[）)])")
_PENDING_ONLY = re.compile(r"(?:【(?:待补|待核)[^】]*】\s*|(?:[（(])?(?:待补(?:充|填)?|待核(?:对|实)?|待填写|请填写|待完善|[_＿]{2,})(?:[）)])?[。；;]?\s*)+")
_COVER_CHAPTER = re.compile(r"(?:投标|响应)文件(?:封面)?|封面")
_TABLE_HEADER_HEADING = re.compile(r"序号|条款号|评审因素|评审项目|评分因素|评分标准|评审标准")
_BOQ_CHILD = re.compile(r"(?:表[一二三四五六七八九十百\d]+(?:[^。；]{0,30})?|"
                        r"(?:第)?标段[一二三四五六七八九十百\d]+(?:[：:、.．]?[^。；]{0,30})?|"
                        r"(?:第)?[一二三四五六七八九十百\d]+标段[^。；]{0,30}|[^。；]{0,20}报价表)")
REVIEW_ONLY_HEADINGS = frozenset({
    "补充响应与待核事项", "技术补充响应与待核事项", "合同条款响应待核事项", "履约待核事项", "待核事项",
})
_EVALUATION = re.compile(r"(?P<preliminary>初步评审|初审|形式评审|资格评审|响应性评审)|"
                         r"(?P<commercial>商务(?:部分)?(?:详细)?(?:评审|评分))|"
                         r"(?P<technical>技术(?:部分)?(?:详细)?(?:评审|评分))")


def evaluation_category(text):
    match = _EVALUATION.search(text)
    return match.lastgroup if match else None


def chapter_number(title):
    match = _ORDINAL.match(title.strip())
    if match:
        return match[match.lastindex]
    numeric = re.match(r"^\s*(\d+)(?:[、.．]|\s+)\s*(?!\d)", title)
    return numeric[1] if numeric else None


def technical_appendix_number(title):
    match = re.match(r"^附表([一二三四五六七八九十百零〇\d]+)", format_key(title))
    return match[1] if match else None


_LETTER_ECHO = re.compile(r"(?:[（(](?:招标人|采购人)(?:名称)?[）)]|【待补】)[：:]"
                          r"(?:\d+[.．、])?我方已(?:仔细|认真)?(?:研究|阅读|审阅)")


def display_response_heading(title):
    title = re.sub(r"(?:\s*[.．·…]{2,}\s*|\t+)\d+\s*$", "", title)
    title = re.sub(r"[（(](?:原件)?第\s*\d+\s*页(?:[，,]\s*第\s*\d+\s*项)?[）)]\s*$", "", title)
    key = re.sub(r"\s+", "", _bare_title(title))
    if len(key) > 24 and re.match(r"财务(?:要求|条件)[：:]", key):
        return "财务状况证明材料"
    return title


def format_key(title):
    title = re.sub(r"(?:\s*[.．·…]{2,}\s*|\t+)\d+\s*$", "", title)
    title = re.sub(r"[（(](?:原件)?第\s*\d+\s*页(?:[，,]\s*第\s*\d+\s*项)?[）)]\s*$", "", title)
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


def table_header_heading(title):
    return bool(_TABLE_HEADER_HEADING.fullmatch(format_key(title)))


def bill_of_quantities_child(title):
    return bool(_BOQ_CHILD.fullmatch(format_key(title)))


def bidder_letter_echo(text):
    return bool(_LETTER_ECHO.match(re.sub(r"\s+", "", text)))
