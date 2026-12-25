"""Publish WPS proofs atomically; read one actual page at a time."""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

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
)
_FIELD_PLACEHOLDER_MESSAGES = (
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
_FIELD_PLACEHOLDER_PATTERN = re.compile(
    "|".join(
        _PDF_TEXT_GAP.join(re.escape(char) for char in message if not char.isspace())
        for message in _FIELD_PLACEHOLDER_MESSAGES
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

    def __init__(self, message="WPS 刷新稿未通过发布认证", *, refresh_error_reason="wps_receipt_invalid"):
        super().__init__(message)
        self.refresh_error_reason = refresh_error_reason


class WpsUnavailable(PreviewError):
    """No registered WPS Writer COM implementation on this host."""

    def __init__(self):
        super().__init__("当前环境未安装支持 COM 的 WPS Writer", refresh_error_reason="wps_unavailable")


def _windows_elevated():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    security.GetTokenInformation.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        elevated, length = wintypes.DWORD(), wintypes.DWORD()
        if not security.GetTokenInformation(token, 20, ctypes.byref(elevated),  # TokenElevation
                                            ctypes.sizeof(elevated), ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(elevated.value)
    finally:
        kernel.CloseHandle(token)


def _wps_registry_scopes():
    import winreg

    def default_value(hive, path, view):
        try:
            with winreg.OpenKey(hive, "Software\\Classes\\" + path, access=winreg.KEY_READ | view) as key:
                return winreg.QueryValueEx(key, None)[0]
        except FileNotFoundError:
            return None

    hives = {"machine": winreg.HKEY_LOCAL_MACHINE, "user": winreg.HKEY_CURRENT_USER}
    scopes = set()
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        clsids = {value for hive in hives.values()
                  if isinstance(value := default_value(hive, r"KWPS.Application\CLSID", view), str)
                  and re.fullmatch(r"\{[0-9a-fA-F-]{36}\}", value)}
        for name, hive in hives.items():
            if any(default_value(hive, f"CLSID\\{clsid}\\LocalServer32", view) for clsid in clsids):
                scopes.add(name)
    return scopes


_REMOTE_ALLOWED_ERROR_REASONS = frozenset({
    "wps_com_elevated_hkcu_blocked",
    "com_class_not_registered",
    "wps_timeout",
    "toc_not_expanded",
    "field_errors_remaining",
    "wps_activation_failed",
    "wps_export_failed",
    "wps_receipt_invalid",
    "wps_unavailable",
    "wps_remote_unreachable",
    "wps_remote_unauthorized",
    "wps_remote_busy",
})

WPS_DEGRADABLE_REASONS = frozenset({
    "wps_unavailable",
    "com_class_not_registered",
    "wps_com_elevated_hkcu_blocked",
    "wps_remote_unreachable",
    "wps_remote_unauthorized",
    "wps_remote_busy",
    "wps_timeout",
    "wps_activation_failed",
    "wps_export_failed",
})


def is_wps_degradable_reason(reason: str | None) -> bool:
    """Return True when a WPS failure is an environment/connectivity issue rather than a Word field error."""
    return isinstance(reason, str) and reason in WPS_DEGRADABLE_REASONS


def _wps_strict_required() -> bool:
    return os.environ.get("COMPANY_BID_WPS_REQUIRED", "0").strip().lower() in {"1", "true", "yes"}


def _remote_wps_config() -> tuple[str, str, int] | None:
    environ = getattr(os, "environ", None)
    if not environ:
        return None
    raw_url = str(environ.get("COMPANY_BID_WPS_REMOTE_URL") or "").strip().rstrip("/")
    if not raw_url:
        return None
    parsed = urlsplit(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PreviewError("远端 WPS 刷域节点地址格式无效", refresh_error_reason="wps_remote_unreachable")
    token = str(environ.get("COMPANY_BID_WPS_REMOTE_TOKEN") or "").strip()
    timeout_raw = str(environ.get("COMPANY_BID_WPS_REMOTE_TIMEOUT") or "").strip()
    try:
        timeout = int(timeout_raw) if timeout_raw else 420
    except ValueError:
        timeout = 420
    timeout = max(30, min(timeout, 900))
    return raw_url, token, timeout


def _remote_opener():
    # Intranet WPS service must bypass any external HTTP_PROXY/HTTPS_PROXY.
    return build_opener(ProxyHandler({}))


def _remote_headers(token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"User-Agent": "company-bid-wps-client/1"}
    if token:
        headers["X-WPS-Token"] = token
    if extra:
        headers.update(extra)
    return headers


def _extract_remote_reason(body: bytes, default: str) -> str:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(payload, dict):
            reason = str(payload.get("refresh_error_reason") or "").strip()
            if reason in _REMOTE_ALLOWED_ERROR_REASONS:
                return reason
    except Exception:
        pass
    return default


def _remote_preflight(url: str, token: str, timeout: int) -> None:
    req = Request(f"{url}/health?probe=1", headers=_remote_headers(token), method="GET")
    opener = _remote_opener()
    try:
        with opener.open(req, timeout=min(35, timeout)) as resp:
            raw = resp.read(65536)
    except HTTPError as err:
        body = err.read(65536)
        if err.code in {401, 403}:
            raise PreviewError("远端 WPS 刷域节点鉴权失败", refresh_error_reason="wps_remote_unauthorized") from None
        default = "wps_remote_busy" if err.code in {429, 503} else "wps_activation_failed"
        raise PreviewError("远端 WPS 刷域节点未就绪", refresh_error_reason=_extract_remote_reason(body, default)) from None
    except (TimeoutError, socket.timeout):
        raise PreviewError("远端 WPS 刷域节点探测超时", refresh_error_reason="wps_timeout") from None
    except (URLError, OSError):
        raise PreviewError("无法连接远端 WPS 刷域节点", refresh_error_reason="wps_remote_unreachable") from None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PreviewError("远端 WPS 刷域节点响应异常", refresh_error_reason="wps_activation_failed") from None
    if not isinstance(payload, dict) or not payload.get("ok") or payload.get("engine") != "WPS":
        reason = str(payload.get("refresh_error_reason") or "wps_activation_failed") if isinstance(payload, dict) else "wps_activation_failed"
        if reason not in _REMOTE_ALLOWED_ERROR_REASONS:
            reason = "wps_activation_failed"
        raise PreviewError("远端 WPS 刷域节点未就绪", refresh_error_reason=reason)


def _remote_export(src: Path, work: Path, source_hash: str, root: Path, url: str, token: str, timeout: int) -> None:
    raw_docx = src.read_bytes()
    req = Request(
        f"{url}/refresh",
        data=raw_docx,
        headers=_remote_headers(
            token,
            {
                "Content-Type": "application/octet-stream",
                "X-Source-SHA256": source_hash,
            },
        ),
        method="POST",
    )
    opener = _remote_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            archive_bytes = resp.read()
    except HTTPError as err:
        body = err.read(65536)
        if err.code in {401, 403}:
            _fail(root, f"Remote WPS HTTP {err.code} unauthorized".encode("utf-8"), "wps_remote_unauthorized")
        default = "wps_remote_busy" if err.code in {429, 503} else "wps_export_failed"
        reason = _extract_remote_reason(body, default)
        _fail(root, f"Remote WPS HTTP {err.code} reason={reason}".encode("utf-8"), reason)
    except (TimeoutError, socket.timeout):
        _fail(root, b"Remote WPS export timeout", "wps_timeout")
    except (URLError, OSError) as err:
        _fail(root, f"Remote WPS unreachable: {type(err).__name__}".encode("utf-8"), "wps_remote_unreachable")

    required_members = ("engine.json", "refreshed.docx", "pages.pdf")
    try:
        with ZipFile(BytesIO(archive_bytes), "r") as zf:
            names = set(zf.namelist())
            if not set(required_members).issubset(names):
                _fail(root, b"Remote WPS bundle missing required artifacts", "wps_receipt_invalid")
            for member in required_members:
                (work / member).write_bytes(zf.read(member))
    except BadZipFile:
        _fail(root, b"Remote WPS response is not a valid zip bundle", "wps_receipt_invalid")


def _uac_enabled():
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
            access=winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "EnableLUA")
            return bool(int(val))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return True


def wps_registration_reason():
    """Check WPS registration without launching COM or opening a document."""
    if _remote_wps_config() is not None:
        return None
    if os.name != "nt":
        return "wps_unavailable"
    scopes = _wps_registry_scopes()
    if scopes == {"user"} and _uac_enabled() and _windows_elevated():
        return "wps_com_elevated_hkcu_blocked"
    if not scopes:
        return "com_class_not_registered"
    return None


def warn_if_wps_elevated(stream):
    """Warn a local launcher about the user-only registration without activating WPS."""
    try:
        reason = wps_registration_reason()
    except OSError:
        return
    if reason == "wps_com_elevated_hkcu_blocked":
        print("\n*** 本地试用启动警告 ***\n"
              "当前终端以管理员权限运行，WPS COM 仅为本用户注册。正式制作将无法刷域，"
              "store/dsh 权限也可能异常。请改用普通权限的 PowerShell 启动。\n", file=stream)


def _check_wps_registration():
    try:
        reason = wps_registration_reason()
    except OSError as error:
        raise PreviewError("无法检查 WPS COM 注册", refresh_error_reason="wps_activation_failed") from error
    if reason == "wps_unavailable":
        raise WpsUnavailable()
    if reason:
        raise PreviewError("当前权限下无法激活 WPS COM", refresh_error_reason=reason)


def _error_reason(detail, default):
    # Match identifiers only. Never put raw PowerShell diagnostics in UI or trace metadata.
    normalized = detail.replace(b"\0", b"").lower()
    if b"regdb_e_classnotreg" in normalized or b"80040154" in normalized:
        return "com_class_not_registered"
    return default


def _powershell(*args, timeout, cwd=None):
    env = {key: value for key, value in os.environ.items()
           if key == "DSH_WPS_STAGE" or not key.startswith(("COMPANY_BID_", "DEEPSEEK_", "DSH_", "PG"))}
    windows_root = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT")
    program_files = os.environ.get("ProgramFiles")
    if not windows_root or not program_files:
        raise OSError("Windows PowerShell environment is unavailable")
    shell_directory = Path(windows_root) / "System32" / "WindowsPowerShell" / "v1.0"
    env["PSModulePath"] = f"{shell_directory / 'Modules'};{Path(program_files) / 'WindowsPowerShell' / 'Modules'}"
    script = Path(__file__).with_name("wps_export.ps1").resolve()
    return subprocess.run(
        [str(shell_directory / "powershell.exe"), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), *args],
        cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def preflight_wps():
    """Probe Writer COM (locally on Windows or via the configured remote WPS node)."""
    remote = _remote_wps_config()
    if remote is not None:
        _remote_preflight(*remote)
        return
    _check_wps_registration()
    try:
        process = _powershell("-Probe", timeout=15)
    except subprocess.TimeoutExpired as error:
        raise PreviewError("WPS COM 激活超时", refresh_error_reason="wps_timeout") from error
    except OSError as error:
        raise PreviewError("无法启动 WPS COM 检查", refresh_error_reason="wps_activation_failed") from error
    if process.returncode:
        raise PreviewError("无法激活 WPS COM",
                           refresh_error_reason=_error_reason(process.stdout, "wps_activation_failed"))


def _field_result_texts(body):
    """Yield rendered result text inside complex and simple Word fields only."""
    field_char = qn("w:fldChar")
    simple_field = qn("w:fldSimple")
    text_node = qn("w:t")
    states = []
    for element in body.iter(field_char, simple_field, text_node):
        if element.tag == simple_field:
            text = "".join(node.text for node in element.iter(text_node) if node.text)
            if text:
                yield text
        elif element.tag == field_char:
            kind = element.get(qn("w:fldCharType"))
            if kind == "begin":
                states.append([False, []])
            elif states and kind == "separate":
                states[-1][0] = True
            elif states and kind == "end":
                in_result, chunks = states.pop()
                if in_result and chunks:
                    yield "".join(chunks)
        elif states and states[-1][0] and element.text:
            states[-1][1].append(element.text)


def _refresh_state(path):
    document = Document(path)
    body = document.element.body
    has_toc = any(re.match(r"\s*TOC(?:\s|$)", code, re.IGNORECASE) for code in _field_instructions(body))
    toc_styles = {style.style_id for style in document.styles
                  if re.fullmatch(r"(?:TOC|目录)\s*[1-9]", style.name, re.IGNORECASE)}
    entries = 0
    placeholder = any(
        _FIELD_PLACEHOLDER_PATTERN.search(unicodedata.normalize("NFKC", result))
        for result in _field_result_texts(body)
    )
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


def _fail(root, detail, reason):
    try:
        with (root / "wps-failures.private.log").open("ab") as log:
            log.write(detail + b"\n")
    except OSError:
        pass
    raise PreviewError("WPS 导出未完成", refresh_error_reason=reason)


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
    remote = _remote_wps_config()
    if remote is not None:
        _remote_export(work / "source.docx", work, source_hash, root, *remote)
    else:
        try:
            process = _powershell("-Folder", str(work), timeout=360, cwd=work)
        except subprocess.TimeoutExpired as error:
            _fail(root, b"WPS export timeout\n" + (error.stdout or b""), "wps_timeout")
        except OSError as error:
            _fail(root, str(error).encode("utf-8", errors="replace"), "wps_export_failed")
        if process.returncode:
            _fail(root, process.stdout, _error_reason(process.stdout, "wps_export_failed"))

    identity = json.loads((work / "engine.json").read_text(encoding="utf-8-sig"))
    with PdfReader(work / "pages.pdf") as reader:
        metadata = str(reader.metadata).lower()
        pdf_pages = len(reader.pages)
        com_pages = int(identity.get("pageCount") or 0)
        # WPS Writer's ComputeStatistics(wdStatisticPages) can omit odd/even section-break
        # padding pages that ExportAsFixedFormat emits into pages.pdf (e.g. 120 vs 122).
        # Keep strict provenance/hash checks while tolerating small section-break deltas
        # and treating the actual exported PDF page count as authoritative.
        pad_tol = max(6, int(com_pages * 0.12)) if com_pages > 0 else 0
        shrink_tol = max(2, int(com_pages * 0.05)) if com_pages > 0 else 0
        pages_ok = (
            pdf_pages >= 1
            and com_pages >= 1
            and (com_pages - shrink_tol) <= pdf_pages <= (com_pages + pad_tol)
        )
        if (
            identity["engine"] != "WPS"
            or "wps" not in identity["enginePath"].lower()
            or not any(name in metadata for name in ("wps", "kingsoft"))
            or not pages_ok
            or not identity["document_closed_without_saving"]
            or identity["source_sha256"] != source_hash
            or _hash(src) != source_hash
            or _hash(work / "source.docx") != source_hash
        ):
            raise ValueError(f"WPS 实页来源或页数无法认证（PDF={pdf_pages}页，COM={com_pages}页）")
        field_errors = _scan_field_errors(reader.pages)
    receipt = dict(
        identity,
        pageCount=pdf_pages,
        wps_com_page_count=com_pages,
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
    if not proof.is_dir():
        _check_wps_registration()
    try:
        directory = ensure(root, version, "bid")
        receipt = json.loads((directory / "receipt.json").read_bytes())
        refreshed = directory / "refreshed.docx"
        if receipt.get("refresh_order") != "toc-repaginate-fields-repaginate":
            raise PreviewError()
        if receipt.get("field_errors") != []:
            raise PreviewError("WPS 刷新稿仍有域错误", refresh_error_reason="field_errors_remaining")
        if not receipt.get("toc_entry_count"):
            raise PreviewError("WPS 刷新稿的目录未展开", refresh_error_reason="toc_not_expanded")
        if receipt.get("docx_field_placeholders") is not False:
            raise PreviewError("WPS 刷新稿仍有未更新的域", refresh_error_reason="field_errors_remaining")
    except (OSError, ValueError, TypeError, KeyError, BadZipFile) as error:
        raise PreviewError("WPS 刷新稿未通过发布认证") from error
    return refreshed, {
        "status": "refreshed",
        **{key: receipt[key] for key in ("source_sha256", "refreshed_sha256", "pdf_sha256", "toc_entry_count", "field_errors")},
    }


def tool_specs():
    return [{"name":"draft_preview","description":"查看已发布版本某一份 Word 的 WPS 实页。view=summary 取页数和域错误，text/image 按物理页抽查。若返回 wps_available=false（WPS 节点暂离线），说明已切换降级交付，请勿重复调用，直接输出交付摘要结束。",
             "inputSchema":{"type":"object","properties":{"version":{"type":"string"},
                 "doc":{"type":"string","enum":list(_active_names())},"view":{"type":"string","enum":["summary","text","image"]},
                 "page":{"type":"integer","minimum":1}},"required":["version","doc"],"additionalProperties":False}}]


def _degraded_preview_reply(reason: str | None) -> list[dict]:
    payload = {
        "wps_available": False,
        "degraded_mode": True,
        "reason": reason or "wps_unavailable",
        "notice": "当前环境 WPS 刷域预览节点暂离线，已跳过实页抽查并正常交付可编辑 Word。请勿重复调用 draft_preview，直接输出简短交付摘要结束。",
    }
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]


def call(name,args):
    if os.environ.get("DSH_WPS_AVAILABLE", "1").strip() == "0" and not _wps_strict_required():
        return _degraded_preview_reply(os.environ.get("DSH_WPS_DEGRADED_REASON"))
    try:
        directory=ensure(Path(os.environ["DSH_BID_OUTPUT"]),args["version"],args["doc"])
    except PreviewError as exc:
        if not _wps_strict_required() and is_wps_degradable_reason(exc.refresh_error_reason):
            return _degraded_preview_reply(exc.refresh_error_reason)
        raise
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
