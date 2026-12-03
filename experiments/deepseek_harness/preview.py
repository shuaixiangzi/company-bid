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
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from pypdf import PdfReader

from draft import NAMES, SEMI_FINISHED_NAMES, _active_names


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
        )
    except subprocess.TimeoutExpired as error:
        _fail(root, b"WPS export timeout\n" + (error.stdout or b""))
    except OSError as error:
        _fail(root, str(error).encode("utf-8", errors="replace"))
    if process.returncode:
        _fail(root, process.stdout)

    identity = json.loads((work / "engine.json").read_text(encoding="utf-8-sig"))
    reader = PdfReader(work / "pages.pdf")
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
    receipt = dict(identity, pdf_sha256=_hash(work / "pages.pdf"), refreshed_sha256=_hash(work / "refreshed.docx"))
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


def tool_specs():
    return [{"name":"draft_preview","description":"查看已发布版本某一份 Word 的 WPS 实页。view=summary 取页数，text/image 按物理页抽查。",
             "inputSchema":{"type":"object","properties":{"version":{"type":"string"},
                 "doc":{"type":"string","enum":list(_active_names())},"view":{"type":"string","enum":["summary","text","image"]},
                 "page":{"type":"integer","minimum":1}},"required":["version","doc"],"additionalProperties":False}}]


def call(name,args):
    directory=ensure(Path(os.environ["DSH_BID_OUTPUT"]),args["version"],args["doc"])
    receipt=json.loads((directory/"receipt.json").read_bytes())
    count=receipt["pageCount"]
    if args.get("view","summary")=="summary":
        return [{"type":"text","text":json.dumps({"pages":count,"pdf_sha256":receipt["pdf_sha256"]})}]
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
