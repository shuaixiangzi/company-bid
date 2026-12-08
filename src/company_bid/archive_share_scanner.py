"""Read-only L0 contract file-share inventory & key-page locator tool.

Safe for direct read-only execution on messy company contract servers before P3 bulk intake:
- NEVER modifies, renames, moves, or creates files inside the scanned root (refuses `--out` inside `--source`).
- Zero external network, LLM, or OCR calls.
- Detects true file format via magic bytes (catches renamed .doc/.docx, disguised RTF, OLE2, ZIP/RAR/7z, TIFF, etc.).
- Classifies PDF pages into native_text / image_only / mixed / encrypted / corrupted, splits <=40 vs >40 page PDFs,
  and estimates key-page candidates (TOC references + structural priors + optional low-res red-seal heuristic).
- Reports folder clustering signals (1-PDF vs multi-PDF folders, directory depth, giant PDFs) and P3 recommendations.
- Generates `inventory-report.json`, `inventory-report.md`, and standalone `inventory-report.html`.

Usage:
    python -m company_bid.archive_share_scanner --source <readonly_dir> --out <report_dir> [--hot-years 4]
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import html
import json
import os
from pathlib import Path
import re
from statistics import mean, median
from time import perf_counter
import unicodedata
from zipfile import BadZipFile, ZipFile

import numpy as np
from PIL import Image, UnidentifiedImageError
import pypdfium2 as pdfium


JUNK_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store", "ehthumbs.db"})
CLUTTER_KEYWORDS = (
    "招标文件", "磋商文件", "询比文件", "比选文件", "报价草稿", "成本测算", "会议纪要",
    "联系单", "周报", "月报", "日报", "施工日志", "安全交底", "考勤", "现场照片", "废标", "作废",
)
ROLE_HINT_RULES = (
    ("contract_stamp", ("签章页", "签署页", "签字盖章", "双方盖章", "合同专用章", "以下无正文", "以下为签署页")),
    ("invoice", ("增值税专用发票", "增值税普通发票", "电子发票", "发票", "开票")),
    ("acceptance", ("竣工验收", "交工验收", "验收报告", "验收证明", "完工报告", "验收单", "用户证明", "履约评价")),
    ("award_notice", ("中标通知书", "成交通知书")),
    ("amount", ("合同总价", "合同金额", "合同价款", "含税总价", "暂定含税", "报价清单", "分项报价", "结算单", "结算审核")),
    ("scope", ("服务范围", "承包范围", "工作内容", "工程内容", "合同标的", "技术服务内容", "工程量清单")),
    ("toc", ("目录", "目 录")),
    ("cover", ("合同封面", "合同首页", "技术服务合同", "施工合同", "框架协议", "采购合同")),
)
ROLE_LABELS_ZH = {
    "cover": "封面/首页",
    "scope": "服务范围/标的",
    "amount": "金额/价款/清单",
    "contract_stamp": "签章页",
    "invoice": "发票",
    "acceptance": "验收/完工证明",
    "award_notice": "中标/成交通知书",
}
YEAR_RE = re.compile(r"(?<!\d)(20[0-3]\d)(?!\d)")
BOILERPLATE_RE = re.compile(
    r"违约责任|不可抗力|争议解决|保密义务|知识产权|通知与送达|廉洁协议|安全环保协议|通用合同条款|民法典"
)

# Reference unit pricing anchors (CNY, conservative planning estimates — NOT provider bills)
OCR_CNY_PER_PAGE = 0.0015
LLM_CNY_PER_CONTRACT_PEAK = 0.015
LLM_CNY_PER_CONTRACT_OFFPEAK = 0.0075
EMBED_CNY_PER_CONTRACT = 0.00032
HOT_FULL_OCR_PAGE_LIMIT = 40


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def _redact_rel(rel: str) -> str:
    parts = rel.split("/")
    out = []
    for i, part in enumerate(parts):
        tag = sha256(part.encode("utf-8", errors="replace")).hexdigest()[:8]
        if i == len(parts) - 1 and "." in part:
            ext = Path(part).suffix.lower()[:12]
            out.append(f"file_{tag}{ext}")
        else:
            out.append(f"dir_{tag}")
    return "/".join(out)


def _ensure_out_outside_source(source: Path, out: Path) -> None:
    src_res = source.resolve()
    out_res = out.resolve()
    try:
        out_res.relative_to(src_res)
    except ValueError:
        return
    raise ValueError(
        f"拒绝将报告输出目录放在待扫描源目录内部（确保源目录严格只读）：out={out_res} source={src_res}"
    )


def detect_magic(path: Path, size: int) -> tuple[str, str | None]:
    """Return `(true_format, anomaly_code)` using leading magic bytes."""
    ext = path.suffix.lower()
    if size == 0:
        return "empty", "zero_bytes"
    try:
        with path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return "unreadable", "io_error"

    if head.startswith(b"%PDF-"):
        return "pdf", None if ext == ".pdf" else f"ext_mismatch({ext})"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", None if ext == ".png" else f"ext_mismatch({ext})"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg", None if ext in {".jpg", ".jpeg"} else f"ext_mismatch({ext})"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff", None if ext in {".tif", ".tiff"} else f"ext_mismatch({ext})"
    if head.startswith(b"BM"):
        return "bmp", None if ext == ".bmp" else f"ext_mismatch({ext})"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", None if ext == ".webp" else f"ext_mismatch({ext})"
    if head.startswith(b"{\\rtf"):
        return "rtf", "rtf_disguised" if ext in {".doc", ".docx"} else None
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if ext in {".doc", ".wps"}:
            return "legacy_doc_ole2", None
        if ext in {".xls", ".et"}:
            return "legacy_xls_ole2", None
        if ext in {".docx", ".xlsx"}:
            return "ole2_or_encrypted_ooxml", f"legacy_or_encrypted({ext})"
        return "legacy_ole2_other", None
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar", None
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z", None
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        try:
            with ZipFile(path) as zf:
                names = set(zf.namelist()[:200])
            if any(n.startswith("word/") for n in names):
                return ("docx", None if ext in {".docx", ".docm"} else f"ext_mismatch({ext})")
            if any(n.startswith("xl/") for n in names):
                return ("xlsx", None if ext in {".xlsx", ".xlsm"} else f"ext_mismatch({ext})")
            if any(n.startswith("ppt/") for n in names):
                return ("pptx", None)
            return "zip", None
        except (BadZipFile, OSError, RuntimeError):
            return "corrupted_zip_ooxml", "corrupted_archive"
    return f"other({ext or 'no_ext'})", None


def sha256_file(path: Path) -> str | None:
    h = sha256()
    try:
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def red_seal_ratio(pil_img: Image.Image) -> float:
    """Fast low-res red-ink ratio heuristic (helps locate stamped signature/invoice/acceptance pages)."""
    rgb = pil_img.convert("RGB")
    arr = np.asarray(rgb, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (r >= 135) & ((r - g) >= 48) & ((r - b) >= 48) & (g <= 155) & (b <= 155)
    return float(mask.mean())


def inspect_pdf_and_locate_key_pages(
    path: Path, *, red_seal_scan: bool = False, red_seal_scale: float = 0.25
) -> dict:
    """Inspect PDF page count, native vs image-only pages, and locate candidate key pages."""
    try:
        with pdfium.PdfDocument(str(path)) as doc:
            total = len(doc)
            native_pages = 0
            image_only_pages = 0
            key_candidates: list[dict] = []
            red_pages: list[tuple[int, float]] = []
            toc_refs: set[int] = set()
            for i in range(total):
                pno = i + 1
                with closing(doc[i]) as page:
                    with closing(page.get_textpage()) as tp:
                        n_chars = tp.count_chars()
                        txt = _norm(tp.get_text_range(0, min(n_chars, 1800))) if n_chars > 0 else ""
                    non_ws = len(re.sub(r"\s+", "", txt))
                    is_native = non_ws >= 25
                    if is_native:
                        native_pages += 1
                    else:
                        image_only_pages += 1

                    matched_roles: list[str] = []
                    score = 0.0
                    if is_native:
                        head = txt[:500]
                        for role, kws in ROLE_HINT_RULES:
                            if any(kw in head for kw in kws) or (
                                role in {"amount", "scope", "contract_stamp"} and any(kw in txt for kw in kws)
                            ):
                                matched_roles.append(role)
                        if "toc" in matched_roles and pno <= 5:
                            for line in txt.splitlines():
                                if any(
                                    k in line
                                    for k in ("范围", "内容", "清单", "价款", "金额", "签章", "签署", "验收", "发票", "中标", "标的")
                                ):
                                    for m in re.findall(r"(?:[.·…\s])(\d{1,3})\s*$", line):
                                        pv = int(m)
                                        if 1 <= pv <= total:
                                            toc_refs.add(pv)
                        if matched_roles:
                            score += 2.0 * len(matched_roles)
                        if not (
                            set(matched_roles)
                            & {"cover", "scope", "amount", "contract_stamp", "invoice", "acceptance", "award_notice"}
                        ):
                            if len(BOILERPLATE_RE.findall(txt)) >= 2:
                                score -= 1.5
                    elif red_seal_scan:
                        with closing(page.render(scale=red_seal_scale)) as bmp:
                            with bmp.to_pil() as im:
                                ratio = red_seal_ratio(im)
                        if ratio >= 0.0018:
                            red_pages.append((pno, round(ratio, 5)))
                            matched_roles.append("red_seal_visual")
                            score += 2.5

                    if pno <= min(4, total):
                        matched_roles.append("head_prior")
                        score += 2.0
                    elif total >= 8 and pno >= total - 1:
                        matched_roles.append("tail_prior")
                        score += 1.8
                    if pno in toc_refs:
                        matched_roles.append("toc_referenced")
                        score += 2.0

                    if score >= 1.8 or matched_roles:
                        key_candidates.append(
                            {"page": pno, "roles": matched_roles, "score": round(score, 2), "native": is_native}
                        )

            seen_pages = {c["page"] for c in key_candidates}
            for pv in sorted(toc_refs):
                if pv not in seen_pages:
                    key_candidates.append({"page": pv, "roles": ["toc_referenced"], "score": 2.0, "native": False})
            key_candidates.sort(key=lambda c: c["page"])

            kind = (
                "native_pdf"
                if image_only_pages == 0 and total > 0
                else "scanned_pdf"
                if native_pages == 0 and total > 0
                else "mixed_pdf"
                if total > 0
                else "empty_pdf"
            )
            return {
                "status": "ok",
                "pdf_kind": kind,
                "pages": total,
                "native_pages": native_pages,
                "image_only_pages": image_only_pages,
                "key_pages": key_candidates,
                "red_seal_pages": red_pages,
            }
    except (pdfium.PdfiumError, OSError) as exc:
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg:
            return {
                "status": "encrypted", "pdf_kind": "encrypted_pdf",
                "pages": 0, "native_pages": 0, "image_only_pages": 0,
                "key_pages": [], "red_seal_pages": [],
            }
        return {
            "status": "corrupted", "pdf_kind": "corrupted_pdf",
            "pages": 0, "native_pages": 0, "image_only_pages": 0,
            "key_pages": [], "red_seal_pages": [],
        }


def infer_year(rel_path: str, mtime_ts: float) -> tuple[int, str]:
    years = [int(y) for y in YEAR_RE.findall(rel_path) if 2005 <= int(y) <= 2035]
    if years:
        return max(years), "path_or_filename"
    return datetime.fromtimestamp(mtime_ts).year, "file_mtime"


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return int(ordered[idx])


def _build_p3_recommendations(rep: dict) -> list[str]:
    tips: list[str] = []
    fmts = rep["formats"]
    c = rep["counts"]
    p = rep["pdf_pages"]
    anoms = rep["anomalies"]
    fs = rep["folder_structure"]

    legacy_office = fmts.get("legacy_doc_ole2", 0) + fmts.get("legacy_xls_ole2", 0) + fmts.get("rtf", 0)
    if legacy_office > 0:
        tips.append(f"存在 {legacy_office} 个老式 .doc/.xls/.wps/.rtf 文件，P3 需接入 LibreOffice/WPS 无头转 PDF 或只读文本抽取。")
    archives = fmts.get("zip", 0) + fmts.get("rar", 0) + fmts.get("7z", 0)
    if archives > 0:
        tips.append(f"存在 {archives} 个嵌套压缩包（zip/rar/7z），P3 需支持受控只读临时解压（带解压炸弹体积上限）。")
    if fmts.get("tiff", 0) > 0:
        tips.append(f"存在 {fmts['tiff']} 个 TIFF 文件，P3 需按多帧逐页展开。")
    if c["duplicate_ratio"] >= 0.10:
        tips.append(f"精确重复文件占比达 {c['duplicate_ratio']*100:.1f}%（浪费 {c['duplicate_mb']} MB），入库前 SHA-256 强制去重收益显著。")
    if c["clutter_non_contract_files"] > 0:
        tips.append(f"识别出 {c['clutter_non_contract_files']} 个疑似非合同过程文件（招标/周报/会议纪要/照片等），P3 默认打标隔离，不送 OCR。")
    if p["gt_40_page_pdfs"] > 0:
        tips.append(
            f"有 {p['gt_40_page_pdfs']} 本 PDF 超过 {HOT_FULL_OCR_PAGE_LIMIT} 页（最大 {p['max_pages_pdf']} 页），"
            "建议热档 ≤40 页全本 OCR、>40 页优先走目录/红章关键页定位并警惕“多合同合扫”。"
        )
    if fs["folders_with_ge_6_pdfs"] > 0:
        tips.append(
            f"有 {fs['folders_with_ge_6_pdfs']} 个目录包含 ≥6 个 PDF，需人工抽查是否为“年度大杂烩目录”，决定 L1 聚类按子文件而非目录归包。"
        )
    enc = anoms.get("encrypted_pdf", 0) + anoms.get("ole2_or_encrypted_ooxml", 0)
    if enc > 0:
        tips.append(f"发现 {enc} 个加密文件，P3 需归入红灯待办队列由经办人解密后补传。")
    corr = anoms.get("corrupted_pdf", 0) + anoms.get("corrupted_archive", 0) + anoms.get("corrupted_tiff", 0)
    if corr > 0:
        tips.append(f"发现 {corr} 个损坏文件，P3 必须跳过并登记清单，不得中断整批扫描。")
    if c["long_paths_ge_255"] > 0:
        tips.append(f"发现 {c['long_paths_ge_255']} 个 Windows 超长路径（≥255 字符），P3 迁移必须保留 \\\\?\\ 前缀读取。")
    if not tips:
        tips.append("样本目录整体较规范，可直接按“文件夹套包 + 热档全本 OCR + 关键页 LLM 抽取”进入 P3 试点。")
    return tips


def scan_share(
    source: Path,
    *,
    hot_years: int = 4,
    ref_year: int | None = None,
    red_seal_scan: bool = True,
    redact_paths: bool = False,
) -> dict:
    """Walk `source` strictly read-only and return structured L0 inventory statistics."""
    if not source.exists() or not source.is_dir():
        raise FileNotFoundError(f"扫描目录不存在或不是文件夹：{source}")
    t0 = perf_counter()
    now_year = ref_year or datetime.now().year
    hot_cutoff = now_year - max(1, int(hot_years)) + 1

    fmt_counts: Counter[str] = Counter()
    pdf_kind_counts: Counter[str] = Counter()
    anomaly_counts: Counter[str] = Counter()
    year_counts: Counter[int] = Counter()
    hot_cold_counts: Counter[str] = Counter()
    depth_counts: Counter[int] = Counter()
    clutter_files = 0
    junk_files = 0
    long_paths_255 = 0
    total_files = 0
    total_bytes = 0
    unique_bytes = 0
    duplicate_files = 0
    duplicate_bytes = 0
    seen_sha: dict[str, str] = {}
    dup_groups: Counter[str] = Counter()

    total_pdf_pages = 0
    total_pdf_native_pages = 0
    total_pdf_scan_pages = 0
    total_key_scan_pages = 0
    total_image_pages = 0
    hot_scan_pages_full = 0
    hot_scan_pages_key = 0
    hot_scan_pages_hybrid_40 = 0
    pdf_page_lengths: list[int] = []
    le_40_pdfs = 0
    gt_40_pdfs = 0
    giant_pdfs: list[dict] = []

    folders: dict[str, dict] = defaultdict(
        lambda: {
            "files": 0, "unique_files": 0, "clutter_files": 0, "bytes": 0,
            "pdf_count": 0, "formats": Counter(), "roles": set(),
            "years": [], "pages": 0, "scan_pages": 0,
        }
    )
    sample_anomalies: list[dict] = []

    root_resolved = source.resolve()
    walk_root = str(root_resolved)
    if os.name == "nt" and not walk_root.startswith("\\\\?\\"):
        walk_root_os = "\\\\?\\UNC\\" + walk_root[2:] if walk_root.startswith("\\\\") else "\\\\?\\" + walk_root
    else:
        walk_root_os = walk_root

    for dirpath, _dirnames, filenames in os.walk(walk_root_os):
        for fname in filenames:
            full_os = os.path.join(dirpath, fname)
            if full_os.startswith("\\\\?\\UNC\\"):
                display_full = "\\\\" + full_os[8:]
            elif full_os.startswith("\\\\?\\"):
                display_full = full_os[4:]
            else:
                display_full = full_os
            if len(display_full) >= 255:
                long_paths_255 += 1
            rel_raw = os.path.relpath(display_full, walk_root).replace("\\", "/")
            rel_show = _redact_rel(rel_raw) if redact_paths else rel_raw
            low = fname.lower()
            if low in JUNK_NAMES or fname.startswith("~$") or fname.startswith("._"):
                junk_files += 1
                continue

            total_files += 1
            depth = rel_raw.count("/")
            depth_counts[depth] += 1
            p = Path(full_os)
            try:
                st = p.stat()
                size = st.st_size
                mtime = st.st_mtime
            except OSError:
                anomaly_counts["stat_failed"] += 1
                continue
            total_bytes += size

            true_fmt, anomaly = detect_magic(p, size)
            fmt_counts[true_fmt] += 1
            if anomaly:
                anomaly_counts[anomaly] += 1
                if len(sample_anomalies) < 50:
                    sample_anomalies.append({"path": rel_show, "format": true_fmt, "anomaly": anomaly})

            digest = sha256_file(p) if size > 0 else None
            is_dup = False
            if digest is not None:
                if digest in seen_sha:
                    is_dup = True
                    duplicate_files += 1
                    duplicate_bytes += size
                    dup_groups[digest] += 1
                else:
                    seen_sha[digest] = rel_show
                    unique_bytes += size

            yr, _ = infer_year(rel_raw, mtime)
            year_counts[yr] += 1
            tier = "hot" if yr >= hot_cutoff else "cold"
            hot_cold_counts[tier] += 1

            is_clutter = any(kw in _norm(rel_raw) for kw in CLUTTER_KEYWORDS)
            if is_clutter:
                clutter_files += 1

            folder_key = rel_raw.rsplit("/", 1)[0] if "/" in rel_raw else "(root)"
            fmeta = folders[folder_key]
            fmeta["files"] += 1
            fmeta["bytes"] += size
            fmeta["formats"][true_fmt] += 1
            fmeta["years"].append(yr)
            if is_clutter:
                fmeta["clutter_files"] += 1
            if not is_dup:
                fmeta["unique_files"] += 1

            fn_norm = _norm(fname)
            for role, kws in ROLE_HINT_RULES:
                if any(kw in fn_norm for kw in kws):
                    fmeta["roles"].add(role)

            if is_dup or is_clutter:
                continue

            if true_fmt == "pdf":
                fmeta["pdf_count"] += 1
                info = inspect_pdf_and_locate_key_pages(p, red_seal_scan=red_seal_scan)
                pdf_kind_counts[info["pdf_kind"]] += 1
                if info["status"] != "ok":
                    anomaly_counts[info["status"] + "_pdf"] += 1
                    if len(sample_anomalies) < 50:
                        sample_anomalies.append({"path": rel_show, "format": "pdf", "anomaly": info["status"]})
                else:
                    pgs = info["pages"]
                    total_pdf_pages += pgs
                    total_pdf_native_pages += info["native_pages"]
                    total_pdf_scan_pages += info["image_only_pages"]
                    pdf_page_lengths.append(pgs)
                    if pgs <= HOT_FULL_OCR_PAGE_LIMIT:
                        le_40_pdfs += 1
                    else:
                        gt_40_pdfs += 1
                        if len(giant_pdfs) < 30:
                            giant_pdfs.append(
                                {
                                    "path": rel_show,
                                    "pages": pgs,
                                    "scan_pages": info["image_only_pages"],
                                    "size_mb": round(size / 1e6, 2),
                                    "red_seal_count": len(info["red_seal_pages"]),
                                }
                            )
                    key_scan = sum(1 for c in info["key_pages"] if not c["native"])
                    total_key_scan_pages += key_scan
                    if tier == "hot":
                        hot_scan_pages_full += info["image_only_pages"]
                        hot_scan_pages_key += key_scan
                        hot_scan_pages_hybrid_40 += (
                            info["image_only_pages"] if pgs <= HOT_FULL_OCR_PAGE_LIMIT else key_scan
                        )
                    fmeta["pages"] += pgs
                    fmeta["scan_pages"] += info["image_only_pages"]
                    for c in info["key_pages"]:
                        for r in c["roles"]:
                            if r in ROLE_LABELS_ZH:
                                fmeta["roles"].add(r)
            elif true_fmt in {"png", "jpeg", "bmp", "webp"}:
                total_image_pages += 1
                fmeta["pages"] += 1
                fmeta["scan_pages"] += 1
                if tier == "hot":
                    hot_scan_pages_full += 1
                    hot_scan_pages_key += 1
                    hot_scan_pages_hybrid_40 += 1
            elif true_fmt == "tiff":
                try:
                    with Image.open(p) as im:
                        n_frames = getattr(im, "n_frames", 1)
                except (UnidentifiedImageError, OSError):
                    n_frames = 0
                    anomaly_counts["corrupted_tiff"] += 1
                    if len(sample_anomalies) < 50:
                        sample_anomalies.append({"path": rel_show, "format": "tiff", "anomaly": "corrupted"})
                total_image_pages += n_frames
                fmeta["pages"] += n_frames
                fmeta["scan_pages"] += n_frames
                if tier == "hot":
                    hot_scan_pages_full += n_frames
                    hot_scan_pages_key += n_frames
                    hot_scan_pages_hybrid_40 += n_frames

    elapsed = perf_counter() - t0
    cand_packages = [v for v in folders.values() if v["unique_files"] > v["clutter_files"]]
    hot_packages = sum(1 for v in cand_packages if v["years"] and max(v["years"]) >= hot_cutoff)
    total_scan_full = total_pdf_scan_pages + total_image_pages
    total_scan_key = total_key_scan_pages + total_image_pages
    giant_pdfs.sort(key=lambda x: -x["pages"])

    top_dups = [
        {"sha256_prefix": h[:12], "copies": cnt + 1, "sample_path": seen_sha[h]}
        for h, cnt in dup_groups.most_common(15)
    ]

    rep = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source_redacted": bool(redact_paths),
        "elapsed_seconds": round(elapsed, 3),
        "files_per_second": round(total_files / max(elapsed, 1e-6), 1),
        "hot_cutoff_year": hot_cutoff,
        "counts": {
            "total_files": total_files,
            "junk_temp_skipped": junk_files,
            "unique_files": total_files - duplicate_files,
            "duplicate_files": duplicate_files,
            "duplicate_ratio": round(duplicate_files / max(total_files, 1), 4),
            "clutter_non_contract_files": clutter_files,
            "long_paths_ge_255": long_paths_255,
            "total_mb": round(total_bytes / 1e6, 2),
            "unique_mb": round(unique_bytes / 1e6, 2),
            "duplicate_mb": round(duplicate_bytes / 1e6, 2),
            "candidate_folder_packages": len(cand_packages),
            "hot_packages": hot_packages,
            "cold_packages": len(cand_packages) - hot_packages,
        },
        "folder_structure": {
            "total_leaf_folders": len(folders),
            "max_depth": max(depth_counts.keys(), default=0),
            "depth_distribution": {str(k): v for k, v in sorted(depth_counts.items())},
            "folders_with_0_pdfs": sum(1 for v in cand_packages if v["pdf_count"] == 0),
            "folders_with_1_pdf": sum(1 for v in cand_packages if v["pdf_count"] == 1),
            "folders_with_2_to_5_pdfs": sum(1 for v in cand_packages if 2 <= v["pdf_count"] <= 5),
            "folders_with_ge_6_pdfs": sum(1 for v in cand_packages if v["pdf_count"] >= 6),
        },
        "formats": dict(fmt_counts.most_common()),
        "pdf_kinds": dict(pdf_kind_counts.most_common()),
        "pdf_pages": {
            "total": total_pdf_pages,
            "native": total_pdf_native_pages,
            "image_only_scan": total_pdf_scan_pages,
            "key_scan_selected": total_key_scan_pages,
            "le_40_page_pdfs": le_40_pdfs,
            "gt_40_page_pdfs": gt_40_pdfs,
            "avg_pages_per_pdf": round(mean(pdf_page_lengths), 1) if pdf_page_lengths else 0,
            "median_pages_per_pdf": round(median(pdf_page_lengths), 1) if pdf_page_lengths else 0,
            "p95_pages_per_pdf": _p95(pdf_page_lengths),
            "max_pages_pdf": max(pdf_page_lengths) if pdf_page_lengths else 0,
        },
        "image_pages_unique_non_clutter": total_image_pages,
        "anomalies": dict(anomaly_counts.most_common()),
        "years": {str(k): v for k, v in sorted(year_counts.items())},
        "tiers": dict(hot_cold_counts),
        "cost_estimate_cny": {
            "hot_tier_full_ocr_pages": hot_scan_pages_full,
            "hot_tier_full_ocr_cny": round(hot_scan_pages_full * OCR_CNY_PER_PAGE, 2),
            "hot_tier_hybrid_40_ocr_pages": hot_scan_pages_hybrid_40,
            "hot_tier_hybrid_40_ocr_cny": round(hot_scan_pages_hybrid_40 * OCR_CNY_PER_PAGE, 2),
            "hot_tier_key_ocr_pages": hot_scan_pages_key,
            "hot_tier_key_ocr_cny": round(hot_scan_pages_key * OCR_CNY_PER_PAGE, 2),
            "all_full_ocr_pages": total_scan_full,
            "all_full_ocr_cny": round(total_scan_full * OCR_CNY_PER_PAGE, 2),
            "all_key_ocr_pages": total_scan_key,
            "all_key_ocr_cny": round(total_scan_key * OCR_CNY_PER_PAGE, 2),
            "all_llm_extract_peak_cny": round(len(cand_packages) * LLM_CNY_PER_CONTRACT_PEAK, 2),
            "all_llm_extract_offpeak_cny": round(len(cand_packages) * LLM_CNY_PER_CONTRACT_OFFPEAK, 2),
            "all_embed_v4_cny": round(len(cand_packages) * EMBED_CNY_PER_CONTRACT, 2),
            "est_ocr_hours_4_workers_full": round(total_scan_full * 1.5 / 4 / 3600, 2),
            "est_ocr_hours_4_workers_key": round(total_scan_key * 1.5 / 4 / 3600, 2),
            "est_ocr_hours_4_workers_hot_hybrid_40": round(hot_scan_pages_hybrid_40 * 1.5 / 4 / 3600, 2),
        },
        "folder_role_coverage": {
            role: sum(1 for v in cand_packages if role in v["roles"]) for role in ROLE_LABELS_ZH
        },
        "giant_pdfs_gt_40_pages": giant_pdfs[:20],
        "top_duplicate_clusters": top_dups,
        "sample_anomalies": sample_anomalies,
    }
    rep["p3_recommendations"] = _build_p3_recommendations(rep)
    return rep


def render_markdown(rep: dict, source: Path) -> str:
    c = rep["counts"]
    p = rep["pdf_pages"]
    fs = rep["folder_structure"]
    cost = rep["cost_estimate_cny"]
    src_label = "[已脱敏]" if rep.get("source_redacted") else str(source)
    pkg_denom = max(c["candidate_folder_packages"], 1)
    lines = [
        "# 历史合同共享盘 L0 只读摸底体检报告",
        "",
        f"- 生成时间：{rep['generated_at']}",
        f"- 扫描路径：`{src_label}`（严格只读，零修改，零外网调用）",
        f"- 耗时：**{rep['elapsed_seconds']} s**（{rep['files_per_second']} 文件/秒）",
        f"- 有效文件：**{c['total_files']}**（跳过系统/临时锁文件 {c['junk_temp_skipped']} 个）",
        f"- 去重结果：唯一 **{c['unique_files']}** 个（{c['unique_mb']} MB），精确重复 **{c['duplicate_files']}** 个（**{c['duplicate_ratio']*100:.1f}%**，{c['duplicate_mb']} MB）",
        f"- 疑似非合同杂项：**{c['clutter_non_contract_files']}** 个；超长路径（≥255 字符）：**{c['long_paths_ge_255']}** 个",
        f"- 候选文件夹套包：**{c['candidate_folder_packages']}** 个（近热档 ≥{rep['hot_cutoff_year']}：**{c['hot_packages']}** 个；冷档：**{c['cold_packages']}** 个）",
        "",
        "## P3 方案定型信号（自动诊断）",
        "",
        *[f"- {tip}" for tip in rep.get("p3_recommendations", [])],
        "",
        "## 目录结构与聚类信号",
        "",
        f"- 叶子目录总数：{fs['total_leaf_folders']}，最大嵌套深度：{fs['max_depth']}",
        f"- 候选套包内 PDF 数量分布：0 个（{fs['folders_with_0_pdfs']}）/ 1 个（{fs['folders_with_1_pdf']}）/ 2～5 个（{fs['folders_with_2_to_5_pdfs']}）/ ≥6 个（{fs['folders_with_ge_6_pdfs']}）",
        "",
        "## 文件真实格式分布（魔数探测）",
        "",
        "| 格式 | 数量 |",
        "| :--- | ---: |",
        *([f"| `{k}` | {v} |" for k, v in rep["formats"].items()] or ["| （无） | 0 |"]),
        "",
        "## PDF 构成与页数统计",
        "",
        f"- 分类：{rep['pdf_kinds']}",
        f"- 总页数：**{p['total']}**（原生文字页 {p['native']} / 纯扫描页 {p['image_only_scan']} / 关键扫描候选页 {p['key_scan_selected']}）",
        f"- 篇幅分布：≤{HOT_FULL_OCR_PAGE_LIMIT} 页 **{p['le_40_page_pdfs']}** 本 / >{HOT_FULL_OCR_PAGE_LIMIT} 页 **{p['gt_40_page_pdfs']}** 本",
        f"- 单本页数：均值 {p['avg_pages_per_pdf']} / 中位 {p['median_pages_per_pdf']} / P95 {p['p95_pages_per_pdf']} / 最大 {p['max_pages_pdf']}",
        f"- 独立散图页数（唯一且非杂项）：**{rep['image_pages_unique_non_clutter']}** 页",
        "",
        "## 候选套包关键角色初筛覆盖",
        "",
        "| 角色 | 命中套包数 | 占比 |",
        "| :--- | ---: | ---: |",
        *[
            f"| {ROLE_LABELS_ZH[role]} | {rep['folder_role_coverage'][role]} | {rep['folder_role_coverage'][role]*100/pkg_denom:.1f}% |"
            for role in ROLE_LABELS_ZH
        ],
        "",
        "## 异常与暗雷文件",
        "",
        *(["无异常。"] if not rep["anomalies"] else [f"- `{k}`：{v}" for k, v in rep["anomalies"].items()]),
        "",
        "## 费用与夜间耗时估算（参考，非账单）",
        "",
        "| 范围与策略 | 待 OCR 页数 | OCR 估算（元） | 4 并发预估耗时（小时） |",
        "| :--- | ---: | ---: | ---: |",
        f"| **热档（≥{rep['hot_cutoff_year']}）· 推荐（≤40页全本 / >40页关键页）** | {cost['hot_tier_hybrid_40_ocr_pages']} | {cost['hot_tier_hybrid_40_ocr_cny']} | {cost['est_ocr_hours_4_workers_hot_hybrid_40']} |",
        f"| 热档（≥{rep['hot_cutoff_year']}）· 关键页 | {cost['hot_tier_key_ocr_pages']} | {cost['hot_tier_key_ocr_cny']} | {round(cost['hot_tier_key_ocr_pages']*1.5/4/3600, 2)} |",
        f"| 热档（≥{rep['hot_cutoff_year']}）· 全本 | {cost['hot_tier_full_ocr_pages']} | {cost['hot_tier_full_ocr_cny']} | {round(cost['hot_tier_full_ocr_pages']*1.5/4/3600, 2)} |",
        f"| 全量 · 关键页 | {cost['all_key_ocr_pages']} | {cost['all_key_ocr_cny']} | {cost['est_ocr_hours_4_workers_key']} |",
        f"| 全量 · 全本 | {cost['all_full_ocr_pages']} | {cost['all_full_ocr_cny']} | {cost['est_ocr_hours_4_workers_full']} |",
        "",
        f"- 全量 `deepseek-flash`（无思考）结构化抽取：峰时约 **{cost['all_llm_extract_peak_cny']} 元** / 谷时约 **{cost['all_llm_extract_offpeak_cny']} 元**",
        f"- 全量 `text-embedding-v4@512` 向量化：约 **{cost['all_embed_v4_cny']} 元**",
    ]
    if rep["giant_pdfs_gt_40_pages"]:
        lines.extend([
            "",
            f"## 超长 PDF 抽样（>{HOT_FULL_OCR_PAGE_LIMIT} 页，前 {len(rep['giant_pdfs_gt_40_pages'])} 本）",
            "",
            "| 路径 | 总页数 | 扫描页 | 大小 (MB) | 红章页数 |",
            "| :--- | ---: | ---: | ---: | ---: |",
            *[
                f"| `{g['path']}` | {g['pages']} | {g['scan_pages']} | {g['size_mb']} | {g['red_seal_count']} |"
                for g in rep["giant_pdfs_gt_40_pages"]
            ],
        ])
    if rep["sample_anomalies"]:
        lines.extend([
            "",
            f"## 异常文件抽样（前 {len(rep['sample_anomalies'])} 条）",
            "",
            "| 路径 | 真实格式 | 异常类型 |",
            "| :--- | :--- | :--- |",
            *[
                f"| `{a['path']}` | `{a['format']}` | `{a['anomaly']}` |"
                for a in rep["sample_anomalies"]
            ],
        ])
    return "\n".join(lines) + "\n"


def render_html(rep: dict, source: Path) -> str:
    """Render a standalone, zero-CDN, XSS-safe Chinese HTML report."""
    esc = html.escape
    c = rep["counts"]
    p = rep["pdf_pages"]
    fs = rep["folder_structure"]
    cost = rep["cost_estimate_cny"]
    src_label = "[已脱敏]" if rep.get("source_redacted") else str(source)
    pkg_denom = max(c["candidate_folder_packages"], 1)

    fmt_rows = "".join(
        f"<tr><td><code>{esc(str(k))}</code></td><td class='num'>{int(v)}</td></tr>"
        for k, v in rep["formats"].items()
    ) or "<tr><td colspan='2' class='muted'>无文件</td></tr>"

    role_rows = "".join(
        f"<tr><td>{esc(ROLE_LABELS_ZH[role])}</td><td class='num'>{rep['folder_role_coverage'][role]}</td>"
        f"<td class='num'>{rep['folder_role_coverage'][role]*100/pkg_denom:.1f}%</td></tr>"
        for role in ROLE_LABELS_ZH
    )

    anom_rows = "".join(
        f"<tr><td><code>{esc(a['path'])}</code></td><td><code>{esc(a['format'])}</code></td>"
        f"<td><span class='badge warn'>{esc(a['anomaly'])}</span></td></tr>"
        for a in rep["sample_anomalies"]
    ) or "<tr><td colspan='3' class='muted'>未发现异常文件</td></tr>"

    giant_rows = "".join(
        f"<tr><td><code>{esc(g['path'])}</code></td><td class='num'>{g['pages']}</td>"
        f"<td class='num'>{g['scan_pages']}</td><td class='num'>{g['size_mb']}</td>"
        f"<td class='num'>{g['red_seal_count']}</td></tr>"
        for g in rep["giant_pdfs_gt_40_pages"]
    ) or f"<tr><td colspan='5' class='muted'>无超过 {HOT_FULL_OCR_PAGE_LIMIT} 页的 PDF</td></tr>"

    rec_items = "".join(f"<li>{esc(tip)}</li>" for tip in rep.get("p3_recommendations", []))
    year_rows = "".join(
        f"<tr><td>{esc(str(y))}</td><td class='num'>{int(cnt)}</td></tr>"
        for y, cnt in rep["years"].items()
    ) or "<tr><td colspan='2' class='muted'>无数据</td></tr>"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>历史合同共享盘 L0 只读摸底体检报告</title>
<style>
  :root {{ --bg:#f6f7f9; --card:#fff; --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --accent:#1d4ed8; --warn:#b45309; --warnbg:#fef3c7; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Microsoft YaHei",sans-serif; background:var(--bg); color:var(--ink); margin:0; padding:24px; line-height:1.55; }}
  .wrap {{ max-width:1100px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:22px; }}
  .meta {{ color:var(--muted); font-size:13px; margin-bottom:18px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:18px; }}
  .kpi {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); }}
  .kpi .val {{ font-size:24px; font-weight:700; color:var(--accent); margin-top:4px; }}
  .kpi .sub {{ font-size:12px; color:var(--muted); margin-top:2px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px 20px; margin-bottom:16px; }}
  .card h2 {{ margin:0 0 10px; font-size:16px; border-bottom:1px solid var(--line); padding-bottom:6px; }}
  .two {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ border-bottom:1px solid var(--line); padding:7px 8px; text-align:left; vertical-align:top; word-break:break-all; }}
  th {{ background:#f9fafb; font-weight:600; }}
  td.num, th.num {{ text-align:right; white-space:nowrap; }}
  code {{ background:#f3f4f6; padding:1px 5px; border-radius:4px; font-size:12px; }}
  .muted {{ color:var(--muted); }}
  .badge.warn {{ background:var(--warnbg); color:var(--warn); padding:2px 6px; border-radius:4px; font-size:12px; }}
  ul {{ margin:6px 0 0 18px; padding:0; }}
  li {{ margin-bottom:6px; font-size:14px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>历史合同共享盘 L0 只读摸底体检报告</h1>
  <div class="meta">
    生成时间：{esc(rep['generated_at'])} · 扫描路径：<code>{esc(src_label)}</code> · 严格只读 / 零修改 / 零外网 · 耗时 {rep['elapsed_seconds']} s（{rep['files_per_second']} 文件/秒）
  </div>
  <div class="grid">
    <div class="kpi"><div class="lbl">有效文件总数</div><div class="val">{c['total_files']}</div><div class="sub">唯一 {c['unique_files']} / {c['unique_mb']} MB</div></div>
    <div class="kpi"><div class="lbl">候选文件夹套包</div><div class="val">{c['candidate_folder_packages']}</div><div class="sub">热档 ≥{rep['hot_cutoff_year']}：{c['hot_packages']} / 冷档：{c['cold_packages']}</div></div>
    <div class="kpi"><div class="lbl">精确重复占比</div><div class="val">{c['duplicate_ratio']*100:.1f}%</div><div class="sub">{c['duplicate_files']} 个 / {c['duplicate_mb']} MB</div></div>
    <div class="kpi"><div class="lbl">PDF 总页数</div><div class="val">{p['total']}</div><div class="sub">原生 {p['native']} / 扫描 {p['image_only_scan']}</div></div>
    <div class="kpi"><div class="lbl">推荐热档 OCR 估算</div><div class="val">¥{cost['hot_tier_hybrid_40_ocr_cny']}</div><div class="sub">{cost['hot_tier_hybrid_40_ocr_pages']} 页 · 约 {cost['est_ocr_hours_4_workers_hot_hybrid_40']} h</div></div>
  </div>

  <div class="card">
    <h2>P3 方案定型信号（自动诊断）</h2>
    <ul>{rec_items}</ul>
  </div>

  <div class="two">
    <div class="card">
      <h2>真实格式分布（魔数探测）</h2>
      <table><thead><tr><th>格式</th><th class="num">数量</th></tr></thead><tbody>{fmt_rows}</tbody></table>
    </div>
    <div class="card">
      <h2>年份分布（路径优先，回退修改时间）</h2>
      <table><thead><tr><th>年份</th><th class="num">文件数</th></tr></thead><tbody>{year_rows}</tbody></table>
    </div>
  </div>

  <div class="two">
    <div class="card">
      <h2>目录聚类与 PDF 篇幅</h2>
      <table>
        <tbody>
          <tr><td>叶子目录 / 最大深度</td><td class="num">{fs['total_leaf_folders']} / {fs['max_depth']}</td></tr>
          <tr><td>套包内 0 / 1 / 2～5 / ≥6 个 PDF</td><td class="num">{fs['folders_with_0_pdfs']} / {fs['folders_with_1_pdf']} / {fs['folders_with_2_to_5_pdfs']} / {fs['folders_with_ge_6_pdfs']}</td></tr>
          <tr><td>疑似非合同杂项 / 临时锁文件</td><td class="num">{c['clutter_non_contract_files']} / {c['junk_temp_skipped']}</td></tr>
          <tr><td>超长路径（≥255 字符）</td><td class="num">{c['long_paths_ge_255']}</td></tr>
          <tr><td>≤{HOT_FULL_OCR_PAGE_LIMIT} 页 / &gt;{HOT_FULL_OCR_PAGE_LIMIT} 页 PDF</td><td class="num">{p['le_40_page_pdfs']} / {p['gt_40_page_pdfs']}</td></tr>
          <tr><td>单本页数 均值 / 中位 / P95 / 最大</td><td class="num">{p['avg_pages_per_pdf']} / {p['median_pages_per_pdf']} / {p['p95_pages_per_pdf']} / {p['max_pages_pdf']}</td></tr>
          <tr><td>独立散图页数</td><td class="num">{rep['image_pages_unique_non_clutter']}</td></tr>
        </tbody>
      </table>
    </div>
    <div class="card">
      <h2>关键角色初筛覆盖（共 {c['candidate_folder_packages']} 个套包）</h2>
      <table><thead><tr><th>角色</th><th class="num">命中</th><th class="num">占比</th></tr></thead><tbody>{role_rows}</tbody></table>
    </div>
  </div>

  <div class="card">
    <h2>费用与夜间耗时估算（参考，非账单）</h2>
    <table>
      <thead><tr><th>范围与策略</th><th class="num">待 OCR 页</th><th class="num">OCR 估算（元）</th><th class="num">4 并发耗时（小时）</th></tr></thead>
      <tbody>
        <tr><td><strong>热档（≥{rep['hot_cutoff_year']}）· 推荐（≤40页全本 / &gt;40页关键页）</strong></td><td class="num">{cost['hot_tier_hybrid_40_ocr_pages']}</td><td class="num">{cost['hot_tier_hybrid_40_ocr_cny']}</td><td class="num">{cost['est_ocr_hours_4_workers_hot_hybrid_40']}</td></tr>
        <tr><td>热档（≥{rep['hot_cutoff_year']}）· 关键页</td><td class="num">{cost['hot_tier_key_ocr_pages']}</td><td class="num">{cost['hot_tier_key_ocr_cny']}</td><td class="num">{round(cost['hot_tier_key_ocr_pages']*1.5/4/3600, 2)}</td></tr>
        <tr><td>热档（≥{rep['hot_cutoff_year']}）· 全本</td><td class="num">{cost['hot_tier_full_ocr_pages']}</td><td class="num">{cost['hot_tier_full_ocr_cny']}</td><td class="num">{round(cost['hot_tier_full_ocr_pages']*1.5/4/3600, 2)}</td></tr>
        <tr><td>全量 · 关键页</td><td class="num">{cost['all_key_ocr_pages']}</td><td class="num">{cost['all_key_ocr_cny']}</td><td class="num">{cost['est_ocr_hours_4_workers_key']}</td></tr>
        <tr><td>全量 · 全本</td><td class="num">{cost['all_full_ocr_pages']}</td><td class="num">{cost['all_full_ocr_cny']}</td><td class="num">{cost['est_ocr_hours_4_workers_full']}</td></tr>
      </tbody>
    </table>
    <p class="muted" style="font-size:12px;margin-top:8px">
      全量 <code>deepseek-flash</code>（无思考）结构化抽取：峰时约 ¥{cost['all_llm_extract_peak_cny']} / 谷时约 ¥{cost['all_llm_extract_offpeak_cny']}；全量 <code>text-embedding-v4@512</code> 向量化约 ¥{cost['all_embed_v4_cny']}。
    </p>
  </div>

  <div class="card">
    <h2>超长 PDF 抽样（&gt;{HOT_FULL_OCR_PAGE_LIMIT} 页）</h2>
    <table><thead><tr><th>路径</th><th class="num">总页数</th><th class="num">扫描页</th><th class="num">大小 (MB)</th><th class="num">红章页</th></tr></thead><tbody>{giant_rows}</tbody></table>
  </div>

  <div class="card">
    <h2>异常与暗雷文件抽样（最多 50 条）</h2>
    <table><thead><tr><th>路径</th><th>真实格式</th><th>异常</th></tr></thead><tbody>{anom_rows}</tbody></table>
  </div>
</div>
</body>
</html>
"""


def write_inventory_reports(
    source: Path,
    out: Path,
    *,
    hot_years: int = 4,
    ref_year: int | None = None,
    red_seal_scan: bool = True,
    redact_paths: bool = False,
) -> dict:
    """Scan `source` strictly read-only and emit JSON, Markdown, and HTML reports into `out`."""
    _ensure_out_outside_source(source, out)
    rep = scan_share(
        source,
        hot_years=hot_years,
        ref_year=ref_year,
        red_seal_scan=red_seal_scan,
        redact_paths=redact_paths,
    )
    out.mkdir(parents=True, exist_ok=True)
    (out / "inventory-report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "inventory-report.md").write_text(render_markdown(rep, source), encoding="utf-8")
    (out / "inventory-report.html").write_text(render_html(rep, source), encoding="utf-8")
    return rep


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only L0 contract share inventory scanner.")
    parser.add_argument("--source", required=True, type=Path, help="待扫描的历史合同文件夹（只读，绝不修改）。")
    parser.add_argument("--out", required=True, type=Path, help="报告输出目录（不能位于 --source 内部）。")
    parser.add_argument("--hot-years", type=int, default=4, help="近几年归入热档（默认 4 年）。")
    parser.add_argument("--no-red-seal", action="store_true", help="关闭扫描页低分辨率红章探测（提速）。")
    parser.add_argument("--redact-paths", action="store_true", help="对报告中的目录名和文件名做不可逆短哈希脱敏。")
    args = parser.parse_args(argv)
    rep = write_inventory_reports(
        args.source,
        args.out,
        hot_years=args.hot_years,
        red_seal_scan=not args.no_red_seal,
        redact_paths=bool(args.redact_paths),
    )
    c = rep["counts"]
    p = rep["pdf_pages"]
    cost = rep["cost_estimate_cny"]
    print(
        f"扫描完成（{rep['elapsed_seconds']} s）：文件 {c['total_files']}（唯一 {c['unique_files']}，重复 {c['duplicate_ratio']*100:.1f}%），"
        f"候选套包 {c['candidate_folder_packages']}，PDF {p['total']} 页（扫描 {p['image_only_scan']} 页），"
        f"推荐热档 OCR 估算 ¥{cost['hot_tier_hybrid_40_ocr_cny']}"
    )
    print(f"报告已生成：{args.out.resolve() / 'inventory-report.md'}")
    print(f"网页报告：{args.out.resolve() / 'inventory-report.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
