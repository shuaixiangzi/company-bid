"""Drop-in upgraded FastAPI service for 192.168.1.91 (PP-StructureV3 offline).

Compatible with existing `company-bid` client (`GET /health` + `POST /ocr`):
- Runs PP-StructureV3 strictly offline via `/extra_models/PP-StructureV3.offline.yaml`
  (reusing `/models/PP-OCRv5_server_{det,rec}_infer` inside `company/paddleocr-api:3.5-gpu`).
- Restores wired & wireless tables into clean pipe-delimited Markdown rows so both DeepSeek
  extraction and deterministic amount/invoice verifiers align columns accurately.
- Auto-fixes sideways/upside-down scans (doc & textline orientation) and extracts official seal text.
- Preserves per-line OCR confidence scores (`items: [{text, score}]`) from `overall_ocr_res`.
- Uses synchronous FastAPI endpoint + `threading.Lock()` so GPU inference never blocks `/health`
  or corrupts Paddle CUDA context under concurrent requests.
"""

from __future__ import annotations

from html.parser import HTMLParser
import html
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

from fastapi import FastAPI, File, UploadFile
from paddleocr import PPStructureV3

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

ENGINE_TAG = "pp_structure_v3"
MODEL_SUMMARY = "PP-StructureV3(PP-OCRv5_server+Table+Seal+Ori)"
CONFIG_PATH = os.getenv("OCR_PIPELINE_CONFIG", "/extra_models/PP-StructureV3.offline.yaml")
OCR_DEVICE = os.getenv("OCR_DEVICE", "gpu:1")

app = FastAPI(title="Local PaddleOCR Service (PP-StructureV3 Offline)", version="0.2.0")
_INFER_LOCK = threading.Lock()


class _HtmlTableToMarkdown(HTMLParser):
    """Convert an HTML <table> block from PP-StructureV3 into compact pipe Markdown rows."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_cell = False
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] = []
        self._cur_colspan = 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th"):
            if self._cur_row is None:
                self._cur_row = []
            self._in_cell = True
            self._cur_cell = []
            self._cur_colspan = 1
            for k, v in attrs:
                if k.lower() == "colspan" and v and v.isdigit():
                    self._cur_colspan = max(1, min(12, int(v)))
        elif t == "br" and self._in_cell:
            self._cur_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            cell_txt = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
            cell_txt = cell_txt.replace("|", "｜")
            if self._cur_row is not None:
                self._cur_row.append(cell_txt)
                for _ in range(self._cur_colspan - 1):
                    self._cur_row.append("")
            self._cur_cell = []
        elif t == "tr" and self._cur_row is not None:
            if any(c.strip() for c in self._cur_row):
                self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell.append(data)

    def to_markdown(self) -> str:
        if not self.rows:
            return ""
        max_cols = max(len(r) for r in self.rows)
        lines: list[str] = []
        for idx, row in enumerate(self.rows):
            padded = row + [""] * (max_cols - len(row))
            lines.append("| " + " | ".join(padded) + " |")
            if idx == 0 and len(self.rows) > 1:
                lines.append("| " + " | ".join("---" for _ in range(max_cols)) + " |")
        return "\n".join(lines)


_HTML_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.I | re.S)
_HTML_IMG_DIV_RE = re.compile(r"<div\b[^>]*>\s*<img\b[^>]*>\s*</div>", re.I | re.S)
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"</?(?:div|span|p|body|html|center|b|strong|em|i|sup|sub)\b[^>]*>", re.I)


def _clean_structure_markdown(md_raw: str) -> str:
    if not md_raw:
        return ""

    def _replace_table(match: re.Match) -> str:
        parser = _HtmlTableToMarkdown()
        try:
            parser.feed(match.group(0))
            parser.close()
            md_tbl = parser.to_markdown()
            return ("\n" + md_tbl + "\n") if md_tbl else ""
        except Exception:
            plain = re.sub(r"<[^>]+>", " ", match.group(0))
            return re.sub(r"\s+", " ", plain).strip()

    text = _HTML_TABLE_RE.sub(_replace_table, md_raw)
    text = _HTML_IMG_DIV_RE.sub("", text)
    text = _HTML_IMG_RE.sub("", text)
    text = _MD_IMG_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_overall_items(res_dict: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    overall = res_dict.get("overall_ocr_res")
    src = overall if isinstance(overall, dict) else res_dict
    rec_texts = src.get("rec_texts") or []
    rec_scores = src.get("rec_scores") or []
    if hasattr(rec_texts, "tolist"):
        rec_texts = rec_texts.tolist()
    if hasattr(rec_scores, "tolist"):
        rec_scores = rec_scores.tolist()

    items: list[dict[str, Any]] = []
    lines: list[str] = []
    for i, raw_text in enumerate(rec_texts):
        txt = str(raw_text or "").strip()
        if not txt:
            continue
        score = None
        if i < len(rec_scores):
            try:
                score = round(float(rec_scores[i]), 4)
            except Exception:
                score = None
        items.append({"text": txt, "score": score})
        lines.append(txt)
    return items, lines


def _extract_seal_texts(res_dict: dict[str, Any]) -> list[str]:
    seals: list[str] = []
    seal_list = res_dict.get("seal_res_list") or []
    if not isinstance(seal_list, list):
        return seals
    for entry in seal_list:
        if not isinstance(entry, dict):
            continue
        texts = entry.get("rec_texts") or []
        if hasattr(texts, "tolist"):
            texts = texts.tolist()
        joined = "".join(str(t or "").strip() for t in texts if str(t or "").strip())
        if joined and joined not in seals:
            seals.append(joined)
    return seals


def create_pipeline() -> PPStructureV3:
    if not Path(CONFIG_PATH).is_file():
        raise FileNotFoundError(
            f"Missing offline pipeline config: {CONFIG_PATH}. "
            "Mount PP-StructureV3.offline.yaml and extra models before starting."
        )
    return PPStructureV3(paddlex_config=CONFIG_PATH, device=OCR_DEVICE)


pipeline = create_pipeline()


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "device": OCR_DEVICE,
        "engine": ENGINE_TAG,
        "model": MODEL_SUMMARY,
        "table_recognition": True,
        "seal_recognition": True,
        "doc_orientation": True,
    }


@app.post("/ocr")
def run_ocr(file: UploadFile = File(...)) -> dict[str, Any]:
    suffix = Path(file.filename or "").suffix or ".png"
    raw_bytes = file.file.read()

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(raw_bytes)
        tmp_path = tmp.name

    try:
        with _INFER_LOCK:
            results = list(pipeline.predict(tmp_path))

        pages: list[dict[str, Any]] = []
        all_texts: list[str] = []

        for page_idx, item in enumerate(results):
            raw_json = getattr(item, "json", None) or {}
            res = raw_json.get("res", raw_json) if isinstance(raw_json, dict) else {}

            items, plain_lines = _extract_overall_items(res)
            seals = _extract_seal_texts(res)

            md_text = ""
            md_obj = getattr(item, "markdown", None)
            if isinstance(md_obj, dict):
                md_text = _clean_structure_markdown(str(md_obj.get("markdown_texts") or ""))
            elif isinstance(md_obj, str):
                md_text = _clean_structure_markdown(md_obj)

            page_text = md_text if md_text else "\n".join(plain_lines)
            if seals:
                missing_seals = [s for s in seals if s not in page_text]
                if missing_seals:
                    seal_block = "\n".join(f"[印章] {s}" for s in missing_seals)
                    page_text = f"{page_text}\n{seal_block}".strip() if page_text else seal_block

            table_count = len(res.get("table_res_list") or []) if isinstance(res, dict) else 0
            pages.append({
                "page_index": res.get("page_index", page_idx) if isinstance(res, dict) else page_idx,
                "text": page_text,
                "items": items,
                "table_count": table_count,
                "seal_texts": seals,
            })

            if page_text:
                all_texts.append(page_text)

        return {
            "filename": file.filename,
            "engine": ENGINE_TAG,
            "text": "\n\n".join(all_texts),
            "pages": pages,
        }
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
