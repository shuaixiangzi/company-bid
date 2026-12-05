"""Publish WPS proofs atomically; read one actual page at a time."""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

import pypdfium2 as pdfium
from docx import Document
from docx.oxml.ns import qn
from pypdf import PageObject, PdfReader

if __package__:
    from .draft import NAMES, SEMI_FINISHED_NAMES, _active_names, _field_instructions
else:
    from draft import NAMES, SEMI_FINISHED_NAMES, _active_names, _field_instructions


_FIELD_ERROR_MESSAGES = (
    "错误!未定义",
    "错误!未找到引用源",
    "Error! Reference source not found",
    "Error! Bookmark not defined",
    "Error! Not a valid bookmark",
    "[[page:",
    "[[link:",
    "更新目录",
    "更新页码",
)
# PDF extraction can insert spacing or line breaks between glyphs of a field result.
_PDF_TEXT_GAP = r"[\s\u00ad\u200b\u2060\ufeff]*"
_FIELD_ERROR_PATTERN = re.compile(
    "|".join(
        _PDF_TEXT_GAP.join(re.escape(char) for char in message if not char.isspace())
        for message in _FIELD_ERROR_MESSAGES
    ),
    re.IGNORECASE,
)


def _scan_field_errors(pages: Iterable[PageObject]) -> list[dict[str, int | str]]:
    findings = []
    for number, page in enumerate(pages, start=1):
        text = unicodedata.normalize("NFKC", page.extract_text() or "")
        for match in _FIELD_ERROR_PATTERN.finditer(text):
            snippet = " ".join(text[match.start():match.end() + 32].split())
            findings.append({"page": number, "snippet": snippet})
    return findings


class PreviewError(RuntimeError):
    """Failed WPS export or certification."""


class WpsUnavailable(PreviewError):
    """No registered WPS Writer COM implementation on this host."""


def _wps_available():
    if os.name != "nt":
        return False
    import winreg

    for registry_view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"KWPS.Application\CLSID",
                                access=winreg.KEY_READ | registry_view) as key:
                if winreg.QueryValueEx(key, None)[0]:
                    return True
        except FileNotFoundError:
            continue
    return False


def _refresh_state(path):
    document = Document(path)
    body = document.element.body
    has_toc = any(re.match(r"\s*TOC(?:\s|$)", code, re.IGNORECASE) for code in _field_instructions(body))
    toc_styles = {style.style_id for style in document.styles
                  if re.fullmatch(r"(?:TOC|目录)\s*[1-9]", style.name, re.IGNORECASE)}
    entries = 0
    placeholder = False
    for paragraph in body.iter(qn("w:p")):
        text = "".join(paragraph.xpath(".//w:t/text()")).strip()
        if not text:
            continue
        placeholder |= bool(_FIELD_ERROR_PATTERN.search(unicodedata.normalize("NFKC", text)))
        styles = paragraph.xpath("./w:pPr/w:pStyle/@w:val")
        toc_hyperlinks = paragraph.xpath("./w:hyperlink[starts-with(@w:anchor, '_Toc')]")
        if has_toc and (toc_styles.intersection(styles) or toc_hyperlinks) and re.search(r"\d+\s*$", text):
            entries += 1
    return {"toc_entry_count": entries, "docx_field_placeholders": placeholder}


def _role_filename(published, role):
    files = published.get("files", {})
    for mapping in (SEMI_FINISHED_NAMES, NAMES):
        if role in mapping:
            candidate = mapping[role] + ".docx"
            if candidate in files:
                return candidate
    raise ValueError(f"发布回执中未包含文档角色：{role}")


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _fail(root, detail):
    with (root / "wps-failures.private.log").open("ab") as log:
        log.write(detail + b"\n")
    raise ValueError("WPS 导出未完成，已记录诊断，可稍后再次读取")


def _verify_receipt(directory, source_hash):
    receipt = json.loads((directory / "receipt.json").read_bytes())
    if (
        receipt["engine"] != "WPS"
        or receipt["source_sha256"] != source_hash
        or not receipt["document_closed_without_saving"]
        or receipt["pdf_sha256"] != _hash(directory / "pages.pdf")
        or receipt["refreshed_sha256"] != _hash(directory / "refreshed.docx")
    ):
        raise ValueError("WPS 实页回执与发布文件不一致")
    return receipt


def _export(src, work, source_hash, root):
    shutil.copyfile(src, work / "source.docx")
    env = dict(os.environ)
    env["PSModulePath"] = (
        os.environ["WINDIR"] + r"\System32\WindowsPowerShell\v1.0\Modules;"
        + os.environ["ProgramFiles"] + r"\WindowsPowerShell\Modules"
    )
    script = Path(__file__).with_name("wps_export.ps1").resolve()
    try:
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script), "-Folder", str(work)],
            cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=360,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        _fail(root, b"WPS export timeout\n" + (error.stdout or b""))
    except OSError as error:
        _fail(root, str(error).encode("utf-8", errors="replace"))
    if process.returncode:
        _fail(root, process.stdout)

    identity = json.loads((work / "engine.json").read_text(encoding="utf-8-sig"))
    with PdfReader(work / "pages.pdf") as reader:
        metadata = str(reader.metadata).lower()
        if (
            identity["engine"] != "WPS"
            or "wps" not in identity["enginePath"].lower()
            or not any(name in metadata for name in ("wps", "kingsoft"))
            or len(reader.pages) < 1
            or len(reader.pages) != identity["pageCount"]
            or not identity["document_closed_without_saving"]
            or identity["source_sha256"] != source_hash
            or _hash(src) != source_hash
            or _hash(work / "source.docx") != source_hash
        ):
            raise ValueError("WPS 实页来源或页数无法认证")
        field_errors = _scan_field_errors(reader.pages)
    receipt = dict(
        identity,
        pdf_sha256=_hash(work / "pages.pdf"),
        refreshed_sha256=_hash(work / "refreshed.docx"),
        field_errors=field_errors,
        **_refresh_state(work / "refreshed.docx"),
    )
    (work / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    (work / "source.docx").unlink()


def ensure(root, version, role):
    if not re.fullmatch(r"[a-f0-9]{64}", version) or role not in NAMES:
        raise ValueError("发布编号或文档角色无效")
    release = root.resolve() / "releases" / version
    published = json.loads((release / "receipt.json").read_bytes())
    source = release / _role_filename(published, role)
    source_hash = _hash(source)
    if published["version"] != version or published["files"][source.name] != source_hash:
        raise ValueError("发布原件哈希不一致")
    dest = release / "wps" / role
    dest.parent.mkdir(exist_ok=True)
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".pending-") as directory:
            work = Path(directory) / "proof"
            work.mkdir()
            _export(source, work, source_hash, root)
            try:
                work.rename(dest)
            except OSError:
                if not dest.is_dir():
                    raise
    _verify_receipt(dest, source_hash)
    return dest


def certify_delivery(root, version):
    """Return the verified editable WPS copy of bid Word and its delivery metadata."""
    proof = root.resolve() / "releases" / version / "wps" / "bid"
    if not proof.is_dir() and not _wps_available():
        raise WpsUnavailable("当前环境未安装支持 COM 的 WPS Writer")
    try:
        directory = ensure(root, version, "bid")
        receipt = json.loads((directory / "receipt.json").read_bytes())
        refreshed = directory / "refreshed.docx"
        if (receipt.get("refresh_order") != "toc-repaginate-fields-repaginate"
                or receipt.get("field_errors") != []
                or receipt.get("docx_field_placeholders") is not False
                or not receipt.get("toc_entry_count")):
            raise PreviewError("WPS 刷新稿的目录未展开或仍有域错误")
    except (OSError, ValueError, TypeError, KeyError, BadZipFile) as error:
        raise PreviewError("WPS 刷新稿未通过发布认证") from error
    return refreshed, {
        "status": "refreshed",
        **{key: receipt[key] for key in ("source_sha256", "refreshed_sha256", "pdf_sha256", "toc_entry_count", "field_errors")},
    }


def tool_specs():
    return [{"name":"draft_preview","description":"查看已发布版本某一份 Word 的 WPS 实页。view=summary 取页数和域错误，text/image 按物理页抽查。",
             "inputSchema":{"type":"object","properties":{"version":{"type":"string"},
                 "doc":{"type":"string","enum":list(_active_names())},"view":{"type":"string","enum":["summary","text","image"]},
                 "page":{"type":"integer","minimum":1}},"required":["version","doc"],"additionalProperties":False}}]


def call(name,args):
    directory=ensure(Path(os.environ["DSH_BID_OUTPUT"]),args["version"],args["doc"])
    receipt=json.loads((directory/"receipt.json").read_bytes())
    count=receipt["pageCount"]
    if args.get("view","summary")=="summary":
        field_errors = receipt.get("field_errors")
        if field_errors is None:
            # Reuse the verified PDF without rewriting a legacy receipt.
            with PdfReader(directory / "pages.pdf") as reader:
                field_errors = _scan_field_errors(reader.pages)
        summary = {
            "pages": count,
            "pdf_sha256": receipt["pdf_sha256"],
            "field_errors_count": len(field_errors),
            "field_errors": field_errors[:5],
            "toc_entry_count": receipt.get("toc_entry_count", 0),
        }
        return [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}]
    n=args.get("page",1)
    if not 1<=n<=count:
        raise ValueError("物理页超出范围")
    pdf=pdfium.PdfDocument(directory/"pages.pdf")
    try:
        page=pdf[n-1]
        if args["view"]=="text":
            return [{"type":"text","text":page.get_textpage().get_text_bounded()}]
        image=page.render(scale=1.4).to_pil()
        dest=BytesIO()
        image.convert("RGB").save(dest,format="JPEG",quality=82)
        return [{"type":"image","mimeType":"image/jpeg","data":base64.b64encode(dest.getvalue()).decode()}]
    finally:
        pdf.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("root",type=Path)
    parser.add_argument("version")
    args=parser.parse_args()
    release = args.root.resolve() / "releases" / args.version
    published = json.loads((release / "receipt.json").read_bytes())
    for role in NAMES:
        try:
            _role_filename(published, role)
        except ValueError:
            continue
        print(ensure(args.root.resolve(),args.version,role),flush=True)
