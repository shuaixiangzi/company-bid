"""Side-by-side A/B comparison tool for 192.168.1.91:9000 (old) vs :9001 (PP-StructureV3).

Usage:
    python scripts/intranet-ocr-v3/compare_ocr_ports.py <image_or_pdf_path> [--page 1]
"""

from __future__ import annotations

import argparse
from io import BytesIO
import json
from pathlib import Path
from time import perf_counter
import urllib.request
from uuid import uuid4

import pypdfium2 as pdfium


def _to_png_bytes(path: Path, page_no: int) -> tuple[bytes, str]:
    if path.suffix.lower() == ".pdf":
        with pdfium.PdfDocument(str(path)) as doc:
            idx = max(0, min(len(doc) - 1, page_no - 1))
            page = doc[idx]
            try:
                w, h = page.get_size()
                scale = max(0.25, min(2.2, 2200.0 / max(w, h, 1.0)))
                bitmap = page.render(scale=scale)
                try:
                    img = bitmap.to_pil()
                    try:
                        buf = BytesIO()
                        img.convert("RGB").save(buf, format="PNG")
                        return buf.getvalue(), f"{path.stem}_p{page_no}.png"
                    finally:
                        img.close()
                finally:
                    bitmap.close()
            finally:
                page.close()
    return path.read_bytes(), path.name


def _post_ocr(base_url: str, png_bytes: bytes, filename: str) -> tuple[float, dict]:
    boundary = f"----CompareOCR{uuid4().hex[:12]}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode("utf-8") + png_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/ocr",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    t0 = perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return round(perf_counter() - t0, 2), data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="Path to a PNG/JPG/PDF sample page")
    parser.add_argument("--page", type=int, default=1, help="1-based page number when input is PDF")
    parser.add_argument("--old-url", default="http://192.168.1.91:9000")
    parser.add_argument("--new-url", default="http://192.168.1.91:9001")
    args = parser.parse_args()

    src = Path(args.file)
    if not src.is_file():
        raise SystemExit(f"文件不存在: {src}")

    png_bytes, fname = _to_png_bytes(src, args.page)
    print(f"测试样本: {fname} ({len(png_bytes) / 1024:.1f} KB)\n")

    for label, url in (("旧版 9000 (纯 PP-OCRv5_server)", args.old_url), ("新版 9001 (PP-StructureV3)", args.new_url)):
        print("=" * 72)
        print(f"{label}  [{url}]")
        try:
            elapsed, res = _post_ocr(url, png_bytes, fname)
            pages = res.get("pages") or [{}]
            p0 = pages[0]
            txt = str(p0.get("text") or res.get("text") or "")
            items = p0.get("items") or []
            scores = [float(x["score"]) for x in items if isinstance(x, dict) and isinstance(x.get("score"), (int, float))]
            avg = f"{sum(scores) / len(scores):.4f}" if scores else "N/A"
            print(
                f"耗时: {elapsed}s | 行数: {len(items)} | 均分: {avg} | "
                f"表格数: {p0.get('table_count', 0)} | 印章: {p0.get('seal_texts', [])}"
            )
            print("-" * 72)
            print(txt[:1600])
            if len(txt) > 1600:
                print(f"\n... (共 {len(txt)} 字，已截断显示前 1600 字)")
        except Exception as exc:
            print(f"调用失败: {type(exc).__name__}: {exc}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
