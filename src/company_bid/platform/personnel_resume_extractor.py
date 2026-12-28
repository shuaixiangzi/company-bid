"""AI-assisted extraction of structured personnel resume & certificate facts.

Users can upload either:
- a Word (`.docx`) old resume / personnel table snippet (even a multi-person bid chapter),
- a PDF (`.pdf`) resume or scanned certificate (native text extracted at $0; scan pages OCR'd
  via the official SHA-256 cached `archive_assistant_ocr.read_page`), or
- a certificate / resume image (`.png`, `.jpg`, `.jpeg`, `.webp`).

The module extracts clean text, runs one bounded official DeepSeek structured JSON call,
validates every field against the platform `STRUCTURED_FACT_LABELS` whitelist, and returns
ready-to-merge facts for user review and save in `ArchivePackageCardModal.vue`.
"""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import tempfile
from typing import Any

from docx import Document
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field
from pypdf import PdfReader
import pypdfium2 as pdfium

from . import archive_assistant_ocr as assistant_ocr
from . import archive_assistant_provider as assistant_provider
from .archive_assistant_provider import ArchiveAssistantError, json_call
from .library_m3 import _clean_structured_facts

MAX_RESUME_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_PDF_RESUME_PAGES = 6
_MAX_TEXT_CHARS = 14000
_PLACEHOLDER_PATTERNS = (
    re.compile(r"【\s*待办"),
    re.compile(r"【\s*待补"),
    re.compile(r"_{2,}"),
    re.compile(r"^\s*(?:待补|待核|待填|未填|暂无|无|不适用|N/?A|null|none)\s*$", re.I),
    re.compile(r"^\s*年毕业于.*学校.*专业\s*$"),
)

_PERSONNEL_FACT_KEYS: tuple[str, ...] = (
    "person_name",
    "gender",
    "birth_month",
    "phone",
    "work_start_year",
    "education",
    "graduation_year",
    "graduation_school",
    "graduation_major",
    "role_title",
    "title_level",
    "title_major",
    "title_cert_no",
    "registered_cert_name",
    "registered_major",
    "registered_cert_no",
    "safety_cert_no",
    "cp_level",
    "certificate_name",
    "certificate_level",
    "certificate_no",
    "initial_issue_date",
    "social_security_period",
)

_EXTRACT_INSTRUCTIONS = """你是招投标人员档案整理专家。用户上传了一份历史标书的人员简历表片段，或某员工的毕业证/职称证/建造师注册证/安全生产考核合格证/阴保 CP 证书/身份证/社保证明扫描件。
请严格依据文档中真实出现的文字，提取该人员的结构化履历与证书字段，用于一键回填公司人员档案。

核心硬约束（必须严格遵守）：
1. **绝对禁止编造或脑补**：文档未明确写出的字段一律输出 null，绝不能凭常识猜填。
2. **过滤模板占位符**：文档里出现 `【待办-...】`、`____年毕业于____学校____专业`、`待补`、`略` 等空白占位文本时，对应字段必须输出 null。
3. **不从年龄反推具体月份**：若文档只写了“48岁”而未写出生年月，则 `birth_month` 输出 null。
4. **多人文档精准锁定**：如果输入提供了 `person_name_hint`（目标员工姓名），且文档包含多名人员（例如整章《主要人员简历表》），你必须**只提取目标员工本人**的字段，严禁混入其他人的院校、专业或证号；若文档完全不包含目标员工信息，请在 `extraction_summary` 中明确提醒“文档中未找到目标人员信息”，并将人员字段全部留空。
5. **字段规范**：
   - `gender`：规范为 `男` 或 `女`。
   - `birth_month`：规范为 `YYYY-MM`（如 `1978-05`），若仅给出年份可填 `YYYY`。
   - `work_start_year` / `graduation_year`：规范为 4 位年份（如 `2001`）。
   - `education`：优先规范为 `博士`、`硕士`、`本科`、`大专`、`中专及以下` 之一（如原文写“大学本科”归为 `本科`，“专科/大学专科”归为 `大专`，“硕士研究生”归为 `硕士`）。
   - `title_level`：职称等级（如 `高级工程师`、`工程师`、`助理工程师`）；`title_major`：职称专业（如 `机电工程`、`石油化工`）；`title_cert_no`：职称证号。
   - `registered_cert_name`：执业资格名称（如 `二级注册建造师`、`一级注册建造师`、`注册安全工程师`）；`registered_major`：注册执业专业（如 `机电工程`、`建筑工程`、`市政公用工程`）；`registered_cert_no`：注册证号。
   - `safety_cert_no`：安全生产考核合格证号（建安A/B/C证，如 `鲁建安B(2023)8019853`）。
   - `cp_level`：阴极保护等级（如 `CP4`、`CP3`、`CP2`、`CP1`、`NACE CP3`）。
   - `initial_issue_date`：首次发证/取得资格日期，规范为 `YYYY-MM-DD`（仅原件载明完整日期时填写）。
   - `social_security_period`：社保证明覆盖时段（如 `2026-01 至 2026-06`）。
   - `certificate_name` / `certificate_level` / `certificate_no`：如文档中包含除上述专项字段外的其他重要证书（或需要补充说明的证书），可填入此处；不必与上面重复强填。
6. `project_hints`：如果简历附带“主要工作经历 / 类似项目业绩”表，最多提取 8 条历史项目线索（含项目名称、起止时间、担任职务、工程概况、发包人及联系电话），仅作人工核对参考，不会直接改写合同库。
7. `extraction_summary`：用 1~2 句简洁大白话说明从文件中识别出了哪些信息（例如“已从简历表识别王力志的学历（本科）、毕业院校与专业、二级建造师机电工程专业及安全B证号，并发现 3 条历史业绩线索”）。
"""


class ExtractedResumeProjectHint(BaseModel):
    model_config = ConfigDict(extra="ignore")
    project_name: str = Field(default="", max_length=160)
    period: str = Field(default="", max_length=60)
    role_name: str = Field(default="", max_length=60)
    project_overview: str = Field(default="", max_length=200)
    client_contact: str = Field(default="", max_length=120)


class ExtractedPersonnelResumeOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    person_name: str | None = Field(default=None, max_length=80)
    gender: str | None = Field(default=None, max_length=16)
    birth_month: str | None = Field(default=None, max_length=32)
    phone: str | None = Field(default=None, max_length=40)
    work_start_year: str | None = Field(default=None, max_length=16)
    education: str | None = Field(default=None, max_length=32)
    graduation_year: str | None = Field(default=None, max_length=16)
    graduation_school: str | None = Field(default=None, max_length=120)
    graduation_major: str | None = Field(default=None, max_length=120)
    role_title: str | None = Field(default=None, max_length=80)
    title_level: str | None = Field(default=None, max_length=80)
    title_major: str | None = Field(default=None, max_length=120)
    title_cert_no: str | None = Field(default=None, max_length=120)
    registered_cert_name: str | None = Field(default=None, max_length=120)
    registered_major: str | None = Field(default=None, max_length=120)
    registered_cert_no: str | None = Field(default=None, max_length=120)
    safety_cert_no: str | None = Field(default=None, max_length=120)
    cp_level: str | None = Field(default=None, max_length=40)
    certificate_name: str | None = Field(default=None, max_length=120)
    certificate_level: str | None = Field(default=None, max_length=80)
    certificate_no: str | None = Field(default=None, max_length=120)
    initial_issue_date: str | None = Field(default=None, max_length=32)
    social_security_period: str | None = Field(default=None, max_length=80)
    project_hints: list[ExtractedResumeProjectHint] = Field(default_factory=list, max_length=8)
    extraction_summary: str = Field(default="已完成简历/证书字段解析，请核对后保存。", max_length=360)


def _is_placeholder_text(value: str) -> bool:
    s = value.strip()
    if not s:
        return True
    return any(pat.search(s) for pat in _PLACEHOLDER_PATTERNS)


def _dedup_row_cells(row) -> list[str]:
    """Extract cell text from a python-docx table row while deduplicating horizontal merges."""
    seen_tc: set[int] = set()
    out: list[str] = []
    for cell in row.cells:
        tc_id = id(cell._tc)
        if tc_id in seen_tc:
            continue
        seen_tc.add(tc_id)
        txt = re.sub(r"\s+", " ", cell.text or "").strip()
        if txt:
            out.append(txt)
    return out


def extract_docx_resume_text(
    docx_path: Path,
    *,
    filename: str = "resume.docx",
    person_name_hint: str = "",
) -> dict[str, Any]:
    """Read paragraphs and tables from a `.docx` file, focusing on `person_name_hint` if large."""
    doc = Document(str(docx_path))
    hint = str(person_name_hint or "").strip()

    para_lines: list[str] = []
    for p in doc.paragraphs:
        t = re.sub(r"[ \t\r]+", " ", p.text or "").strip()
        if t:
            para_lines.append(t)

    tables_formatted: list[tuple[bool, str]] = []
    for idx, tbl in enumerate(doc.tables, start=1):
        row_lines: list[str] = []
        for row in tbl.rows[:80]:
            cells = _dedup_row_cells(row)
            if cells:
                row_lines.append(" | ".join(cells))
        if not row_lines:
            continue
        block = f"【表格 {idx}】\n" + "\n".join(row_lines)
        matched = bool(hint and hint in block)
        tables_formatted.append((matched, block))

    # Build a bounded text excerpt. If a large bid chapter contains multiple people and
    # `person_name_hint` matches specific tables, put matching tables first so we never truncate them.
    chunks: list[str] = []
    total_chars = 0

    def _append_chunk(text: str) -> bool:
        nonlocal total_chars
        if not text:
            return True
        if total_chars + len(text) + 2 > _MAX_TEXT_CHARS:
            remaining = _MAX_TEXT_CHARS - total_chars - 2
            if remaining > 120:
                chunks.append(text[:remaining] + "…")
                total_chars = _MAX_TEXT_CHARS
            return False
        chunks.append(text)
        total_chars += len(text) + 2
        return True

    if hint and any(m for m, _ in tables_formatted):
        for matched, block in tables_formatted:
            if matched and not _append_chunk(block):
                break
        matched_paras = [ln for ln in para_lines if hint in ln]
        if matched_paras:
            _append_chunk("【包含目标人员的正文行】\n" + "\n".join(matched_paras[:40]))
        for matched, block in tables_formatted:
            if not matched and not _append_chunk(block):
                break
    else:
        for _, block in tables_formatted:
            if not _append_chunk(block):
                break
        if para_lines:
            _append_chunk("【正文段落】\n" + "\n".join(para_lines[:160]))

    combined_text = "\n\n".join(chunks).strip()
    return {
        "filename": filename,
        "file_type": "docx",
        "text": combined_text,
        "stats": {
            "paragraphs": len(para_lines),
            "tables": len(doc.tables),
            "ocr_pages": 0,
            "native_pages": 0,
            "text_chars": len(combined_text),
        },
    }


def _normalize_image_to_png_bytes(image_path: Path) -> bytes:
    with Image.open(image_path) as raw:
        im = ImageOps.exif_transpose(raw)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            alpha = rgba.getchannel("A")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=alpha)
            im = canvas
        elif im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        # Keep max dimension reasonable for fast & sharp OCR
        max_dim = max(im.size)
        if max_dim > 2600:
            im.thumbnail((2600, 2600), Image.Resampling.LANCZOS)
        buf = BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()


def _ocr_png_bytes(library, png_bytes: bytes, *, backend: str) -> dict[str, Any]:
    png_sha = sha256(png_bytes).hexdigest()
    tmp_dir = Path(library.temporary_root)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=tmp_dir, prefix="resume-ocr-", suffix=".png", delete=False) as fp:
        fp.write(png_bytes)
        tmp_png = Path(fp.name)
    try:
        return assistant_ocr.read_page(library, tmp_png, png_sha, backend)
    finally:
        tmp_png.unlink(missing_ok=True)


def extract_image_resume_text(
    library,
    image_path: Path,
    *,
    filename: str,
) -> dict[str, Any]:
    try:
        png_bytes = _normalize_image_to_png_bytes(image_path)
    except Exception as exc:
        raise ArchiveAssistantError(422, "resume_image_invalid", "无法读取图片文件，请确认图片未损坏后重新上传。") from exc
    backend = assistant_provider.backend()
    ocr_res = _ocr_png_bytes(library, png_bytes, backend=backend)
    text = str(ocr_res.get("text") or "").strip()
    if ocr_res.get("ocr_status") == "failed" or not text:
        code = ocr_res.get("ocr_error_code") or "OCR_FAILED"
        raise ArchiveAssistantError(
            502,
            "resume_ocr_failed",
            f"图片文字识别未成功（{code}），请确认图片清晰正向或改传 Word / PDF 文件。",
        )
    return {
        "filename": filename,
        "file_type": "image",
        "text": text[:_MAX_TEXT_CHARS],
        "stats": {
            "paragraphs": 0,
            "tables": 0,
            "ocr_pages": 1,
            "native_pages": 0,
            "ocr_status": ocr_res.get("ocr_status"),
            "text_chars": len(text),
        },
    }


def extract_pdf_resume_text(
    library,
    pdf_path: Path,
    *,
    filename: str,
) -> dict[str, Any]:
    try:
        reader = PdfReader(str(pdf_path))
    except Exception as exc:
        raise ArchiveAssistantError(422, "resume_pdf_invalid", "无法读取 PDF 文件，请确认未加密且未损坏。") from exc
    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ArchiveAssistantError(422, "resume_pdf_empty", "PDF 文件为空。")
    limit_pages = min(total_pages, MAX_PDF_RESUME_PAGES)
    backend = assistant_provider.backend()

    page_texts: list[str] = []
    native_pages = 0
    ocr_pages = 0
    scan_page_nos: list[int] = []

    for idx in range(limit_pages):
        raw_txt = ""
        try:
            raw_txt = (reader.pages[idx].extract_text() or "").strip()
        except Exception:
            raw_txt = ""
        if len(raw_txt) >= 30:
            native_pages += 1
            page_texts.append(f"【第 {idx + 1} 页】\n{raw_txt}")
        else:
            scan_page_nos.append(idx + 1)

    if scan_page_nos:
        with closing(pdfium.PdfDocument(str(pdf_path))) as pdoc:
            for pno in scan_page_nos:
                with closing(pdoc[pno - 1]) as pg:
                    w, h = pg.get_size()
                    scale = max(0.5, min(2.2, 2200.0 / max(w, h, 1.0)))
                    with closing(pg.render(scale=scale)) as bmp:
                        with bmp.to_pil() as im:
                            rgb = im.convert("RGB") if im.mode not in ("RGB", "L") else im
                            buf = BytesIO()
                            rgb.save(buf, format="PNG")
                            png_bytes = buf.getvalue()
                ocr_res = _ocr_png_bytes(library, png_bytes, backend=backend)
                txt = str(ocr_res.get("text") or "").strip()
                if txt:
                    ocr_pages += 1
                    page_texts.append(f"【第 {pno} 页（扫描识别）】\n{txt}")

    combined = "\n\n".join(page_texts).strip()
    return {
        "filename": filename,
        "file_type": "pdf",
        "text": combined[:_MAX_TEXT_CHARS],
        "stats": {
            "paragraphs": 0,
            "tables": 0,
            "total_pages": total_pages,
            "processed_pages": limit_pages,
            "native_pages": native_pages,
            "ocr_pages": ocr_pages,
            "text_chars": len(combined),
        },
    }


def _normalize_extracted_facts(extracted: ExtractedPersonnelResumeOutput) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    for key in _PERSONNEL_FACT_KEYS:
        val = getattr(extracted, key, None)
        if val is None:
            continue
        text = re.sub(r"\s+", " ", str(val)).strip()
        if not text or _is_placeholder_text(text):
            continue
        if key == "gender":
            if "男" in text:
                text = "男"
            elif "女" in text:
                text = "女"
            else:
                continue
        elif key in ("work_start_year", "graduation_year"):
            m = re.search(r"((?:19|20)\d{2})", text)
            if not m:
                continue
            text = m.group(1)
        elif key == "birth_month":
            m = re.search(r"((?:19|20)\d{2})\s*[-./年]\s*(\d{1,2})", text)
            if m:
                month = int(m.group(2))
                if 1 <= month <= 12:
                    text = f"{m.group(1)}-{month:02d}"
                else:
                    continue
            else:
                m_yr = re.fullmatch(r"((?:19|20)\d{2})年?", text)
                if m_yr:
                    text = m_yr.group(1)
                else:
                    continue
        elif key == "education":
            if "博士" in text:
                text = "博士"
            elif "硕士" in text or "研究生" in text:
                text = "硕士"
            elif "本科" in text or "学士" in text:
                text = "本科"
            elif "大专" in text or "专科" in text:
                text = "大专"
            elif any(tok in text for tok in ("中专", "高中", "技校", "职高", "中技")):
                text = "中专及以下"
        elif key == "initial_issue_date":
            m = re.search(r"((?:19|20)\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})", text)
            if m:
                text = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            else:
                continue
        raw[key] = text

    return _clean_structured_facts(raw)


def extract_personnel_resume(
    library,
    file_path: Path,
    *,
    filename: str,
    file_kind: str,
    person_name_hint: str = "",
    user_hint: str = "",
) -> dict[str, Any]:
    """Extract structured personnel resume & certificate facts from a `.docx`, `.pdf`, or image."""
    hint_name = str(person_name_hint or "").strip()[:80]
    hint_extra = str(user_hint or "").strip()[:400]

    if file_kind == "docx":
        digest = extract_docx_resume_text(file_path, filename=filename, person_name_hint=hint_name)
    elif file_kind == "pdf":
        digest = extract_pdf_resume_text(library, file_path, filename=filename)
    elif file_kind == "image":
        digest = extract_image_resume_text(library, file_path, filename=filename)
    else:
        raise ArchiveAssistantError(
            422,
            "resume_unsupported_format",
            "仅支持上传 .docx（旧标书简历表）、.pdf 或 .png/.jpg/.webp 证书扫描件。",
        )

    if not str(digest.get("text") or "").strip():
        raise ArchiveAssistantError(
            422,
            "resume_no_readable_text",
            "未能从上传文件中提取到可识别文字。若 Word 文件中仅粘贴了图片扫描件，请直接上传图片或 PDF 扫描件。",
        )

    payload: dict[str, Any] = {
        "source_filename": filename,
        "source_type": file_kind,
        "document_text": digest["text"],
    }
    if hint_name:
        payload["person_name_hint"] = hint_name
    if hint_extra:
        payload["user_hint"] = hint_extra

    extracted = json_call(
        library,
        "personnel_resume_extract",
        payload,
        _EXTRACT_INSTRUCTIONS,
        ExtractedPersonnelResumeOutput,
        max_tokens=2800,
    )

    facts = _normalize_extracted_facts(extracted)
    hints_out: list[dict[str, str]] = []
    for item in (extracted.project_hints or [])[:8]:
        pname = (item.project_name or "").strip()
        if not pname or _is_placeholder_text(pname):
            continue
        contact = (item.client_contact or "").strip()
        if _is_placeholder_text(contact):
            contact = ""
        overview = (item.project_overview or "").strip()
        if _is_placeholder_text(overview):
            overview = ""
        hints_out.append({
            "project_name": pname[:160],
            "period": (item.period or "").strip()[:60],
            "role_name": (item.role_name or "").strip()[:60],
            "project_overview": overview[:200],
            "client_contact": contact[:120],
        })

    return {
        "source_filename": filename,
        "file_type": file_kind,
        "extraction_summary": (extracted.extraction_summary or "").strip()[:360] or "已完成简历/证书字段解析，请核对后保存。",
        "document_stats": digest["stats"],
        "facts": facts,
        "field_count": len(facts),
        "project_hints": hints_out,
    }
