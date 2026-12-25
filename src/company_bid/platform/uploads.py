"""Stream bounded multipart originals into the private platform store."""

from __future__ import annotations

import hashlib
import io
import os
import re
import struct
import tempfile
import zipfile
import zlib
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING
from urllib.parse import unquote

from lxml import etree
from PIL import Image
from pypdf import PdfReader

if TYPE_CHECKING:
    from starlette.requests import Request


CHUNK_BYTES = 1024 * 1024
DEFAULT_UPLOAD_BYTES = 500 * CHUNK_BYTES
FIELD_BYTES = 16 * 1024
ZIP_MAX_ENTRIES = 16384
ZIP_MAX_TOTAL = 4096 * CHUNK_BYTES
ZIP_MAX_ENTRY = 512 * CHUNK_BYTES
ZIP_XML_MAX = 2 * CHUNK_BYTES

FILE_TYPES = {
    "pdf": (".pdf", "application/pdf"),
    "docx": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "xlsx": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "png": (".png", "image/png"),
    "jpeg": (".jpg", "image/jpeg"),
}
MAIN_TENDER_FORMATS = frozenset({"pdf", "docx"})
TENDER_FORMATS = MAIN_TENDER_FORMATS | {"xlsx"}
OTHER_FORMATS = frozenset(FILE_TYPES)

_ERRORS = {
    "upload_invalid_multipart": (400, "请使用 multipart/form-data，并仅提交一个 file 文件。"),
    "upload_invalid_purpose": (422, "purpose 请选择 tender（招标原件）或 supplement（项目补充资料）。"),
    "upload_invalid_metadata": (422, "请检查资料字段、日期、选页或裁剪信息。"),
    "upload_empty": (422, "文件为空，请上传完整原件。"),
    "upload_too_large": (413, "文件超过体积上限，请另存为较小的 PDF 或拆分补充资料后上传。"),
    "upload_unsafe_filename": (422, "文件名须为单个文件名称。请移除路径、特殊字符及末尾空格后上传。"),
    "upload_encrypted": (422, "文件已加密。请在原应用中取消密码，另存为未加密的 PDF、DOCX 或 XLSX 后上传。"),
    "upload_macro_enabled": (422, "文件包含宏。请在 Office 另存为无宏的 DOCX、XLSX 或 PDF 后上传。"),
    "upload_archive": (422, "压缩包不能作为原件。请在本地解压后，分别上传支持的原件。"),
    "upload_legacy_office": (422, "旧版二进制 Office 文件须另存为 DOCX、XLSX 或 PDF 后上传。"),
    "upload_archive_unsafe": (422, "文件内部压缩结构异常。请从 Office 重新另存为 DOCX、XLSX 或 PDF 后上传。"),
    "upload_extension_mismatch": (422, "扩展名与文件实际格式不符。请用原应用按实际格式另存后上传。"),
    "upload_unsupported_format": (422, "招标原件支持 PDF、DOCX 和 XLSX。项目补充资料还可使用 PNG 或 JPEG。"),
    "upload_corrupted": (422, "文件结构损坏或无法读取。请在原应用打开并重新导出后上传。"),
    "project_input_in_use": (409, "该原件已被生成版本冻结，须保留以供回查。"),
    "tender_attachment_duplicate": (409, "所选招标附件与另一份已选文件内容相同，请取消重复文件的勾选。"),
    "tender_pdf_required": (422, "仅支持查看招标 PDF 的扫描页构成。"),
    "tender_main_format_invalid": (422, "XLSX 表格仅可作为招标附件，请先选定 PDF 或 DOCX 为招标主件。"),
    "tender_xlsx_requires_semi_finished": (422, "官方 XLSX 招标附件须在「投标文件初稿」模式中读取。"),
    "tender_ocr_probe_failed": (409, "未能核对扫描页及其读取缓存，请检查受控存储。"),
    "embedded_inventory_invalid": (422, "PDF 内嵌附件的目录或文件流不完整，无法可靠盘点。请向招标人核对原件。"),
    "embedded_inventory_limit": (413, "PDF 内嵌附件的数量或解包体积超过处理上限。请索取独立原件。"),
    "embedded_inventory_unsupported_encoding": (422, "PDF 内嵌附件的文件流编码无法可靠解包。请索取独立原件。"),
    "embedded_tender_format_unsupported": (422, "可直接选择 PDF、DOCX 内嵌附件。内嵌 XLSX 请下载后上传到招标原件区，再勾选为招标附件。"),
    "embedded_supplement_duplicate": (409, "内嵌招标附件与已选投标人补充资料字节相同，请核对来源用途。"),
    "source_integrity_failed": (409, "原件与登记的大小或 SHA-256 不一致。请核对受控存储。"),
    "material_selection_invalid": (422, "选页或裁剪范围不属于原件。请核对物理页码或 DOCX 嵌图。"),
    "snapshot_import_invalid": (422, "归档清单、来源或文件 SHA-256 校验失败。"),
    "sync_root_not_configured": (403, "服务端未配置允许同步的本地目录白名单（COMPANY_BID_SYNC_ALLOWED_ROOTS），请使用命令行同步工具或联系管理员配置。"),
    "sync_path_forbidden": (403, "所选路径不在允许同步的受控根目录内。"),
    "sync_path_not_found": (404, "所选目录或台账文件不存在。"),
    "builtin_habit_cannot_delete": (400, "内置写标习惯不可删除，可关闭开关停用或编辑微调。"),
}


class LibraryProblem(ValueError):
    def __init__(self, code: str):
        self.code = code
        self.status, self.message = _ERRORS[code]
        super().__init__(code)


@dataclass(frozen=True)
class IncomingFile:
    temporary: Path
    filename: str
    sha256: str
    size_bytes: int


def upload_limit() -> int:
    size = int(os.environ.get("COMPANY_BID_M3_MAX_UPLOAD_BYTES", DEFAULT_UPLOAD_BYTES))
    if not 1 <= size <= 2048 * CHUNK_BYTES:
        raise ValueError("Invalid M3 upload limit.")
    return size


def safe_filename(value: str) -> str:
    # The original name is display metadata. Also reject path delimiters
    # encoded for URLs before any server file is published.
    for name in {value, unquote(value)}:
        if (not 1 <= len(name) <= 240 or name in {".", ".."} or name[-1] in " ."
                or re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', name)
                or PureWindowsPath(name).is_reserved()):
            raise LibraryProblem("upload_unsafe_filename")
    return value


@asynccontextmanager
async def stream_upload(request: Request, temporary_root: Path, *,
                        fields: frozenset[str], max_bytes: int):
    from python_multipart import MultipartParser
    from python_multipart.exceptions import MultipartParseError
    from python_multipart.multipart import parse_options_header
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import ClientDisconnect

    media, parameters = parse_options_header(request.headers.get("content-type"))
    boundary = parameters.get(b"boundary", b"")
    if (media != b"multipart/form-data" or not 1 <= len(boundary) <= 70
            or not all(32 < byte < 127 for byte in boundary)):
        raise LibraryProblem("upload_invalid_multipart")
    body_limit = max_bytes + len(fields) * FIELD_BYTES + 16 * 1024
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isascii() or not declared.isdecimal() or len(declared) > 20:
            raise LibraryProblem("upload_invalid_multipart")
        if int(declared) > body_limit:
            raise LibraryProblem("upload_too_large")

    temporary_root.mkdir(parents=True, exist_ok=True)
    part_headers, header, header_value = {}, bytearray(), bytearray()
    values: dict[str, str] = {}
    field_value = bytearray()
    filename, part = None, None
    checksum = hashlib.sha256()
    size = total_body = 0
    complete = False

    with tempfile.NamedTemporaryFile(dir=temporary_root, prefix="upload-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            def begin_part():
                nonlocal part
                part = None
                part_headers.clear()
                field_value.clear()

            def append_header(target, data, start, end):
                if len(target) + end - start > 4096:
                    raise LibraryProblem("upload_invalid_multipart")
                target.extend(memoryview(data)[start:end])

            def finish_header():
                name = bytes(header).lower()
                if name in part_headers or len(part_headers) >= 4:
                    raise LibraryProblem("upload_invalid_multipart")
                part_headers[name] = bytes(header_value).strip()
                header.clear()
                header_value.clear()

            def finish_headers():
                nonlocal filename, part
                disposition = part_headers.get(b"content-disposition", b"")
                media, params = parse_options_header(disposition)
                if media != b"form-data" or b"name" not in params or b"content-transfer-encoding" in part_headers:
                    raise LibraryProblem("upload_invalid_multipart")
                part = params[b"name"].decode("ascii")
                raw_name = params.get(b"filename")
                if part == "file":
                    if filename is not None or raw_name is None:
                        raise LibraryProblem("upload_invalid_multipart")
                    # Some multipart parsers normalize legacy UNC names.
                    # Check the raw parameter too, before such normalization.
                    if re.search(rb'(?i)(?:^|;)\s*filename\s*=\s*"?(?:[a-z]:|[\\/])', disposition):
                        raise LibraryProblem("upload_unsafe_filename")
                    filename = safe_filename(raw_name.decode("utf-8"))
                elif part not in fields or part in values or raw_name is not None:
                    raise LibraryProblem("upload_invalid_multipart")

            def part_data(data, start, end):
                nonlocal size
                span = memoryview(data)[start:end]
                if part == "file":
                    size += len(span)
                    if size > max_bytes:
                        raise LibraryProblem("upload_too_large")
                    checksum.update(span)
                    stream.write(span)
                else:
                    if len(field_value) + len(span) > FIELD_BYTES:
                        raise LibraryProblem("upload_invalid_metadata")
                    field_value.extend(span)

            def finish_part():
                if part != "file":
                    values[part] = field_value.decode("utf-8")

            def finish():
                nonlocal complete
                complete = True

            parser = MultipartParser(boundary, {
                "on_part_begin": begin_part,
                "on_header_field": lambda *args: append_header(header, *args),
                "on_header_value": lambda *args: append_header(header_value, *args),
                "on_header_end": finish_header,
                "on_headers_finished": finish_headers,
                "on_part_data": part_data,
                "on_part_end": finish_part,
                "on_end": finish,
            })
            try:
                async for chunk in request.stream():
                    total_body += len(chunk)
                    if total_body > body_limit:
                        raise LibraryProblem("upload_too_large")
                    if chunk:
                        await run_in_threadpool(parser.write, chunk)
                parser.finalize()
            except (ClientDisconnect, MultipartParseError, UnicodeError) as exc:
                raise LibraryProblem("upload_invalid_multipart") from exc
            if not complete or filename is None:
                raise LibraryProblem("upload_invalid_multipart")
            if not size:
                raise LibraryProblem("upload_empty")
            await run_in_threadpool(stream.flush)
            await run_in_threadpool(os.fsync, stream.fileno())
            stream.close()
            yield IncomingFile(temporary, filename, checksum.hexdigest(), size), values
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


@contextmanager
def verified_copy(source: Path, filename: str, temporary_root: Path, *,
                  max_bytes: int, expected_sha256: str):
    temporary_root.mkdir(parents=True, exist_ok=True)
    temporary = None
    checksum = hashlib.sha256()
    size = 0
    try:
        with source.open("rb") as incoming, tempfile.NamedTemporaryFile(dir=temporary_root, prefix="import-",
                                                                          delete=False) as stream:
            temporary = Path(stream.name)
            while chunk := incoming.read(CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    raise LibraryProblem("upload_too_large")
                checksum.update(chunk)
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        if not size or checksum.hexdigest() != expected_sha256:
            raise LibraryProblem("snapshot_import_invalid")
        yield IncomingFile(temporary, safe_filename(filename), expected_sha256, size)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _xml(archive: zipfile.ZipFile, part: str):
    if archive.getinfo(part).file_size > ZIP_XML_MAX:
        raise LibraryProblem("upload_archive_unsafe")
    root = etree.fromstring(archive.read(part), parser=etree.XMLParser(resolve_entities=False, no_network=True))
    if root.getroottree().docinfo.doctype:
        raise LibraryProblem("upload_archive_unsafe")
    return root


def _office_stream(source):
    return io.BytesIO(source) if isinstance(source, bytes) else Path(source).open("rb")


def _zip_structure(source) -> None:
    # Inspect the non-ZIP64 directory trailer before allocating member objects.
    with _office_stream(source) as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 65_557))
        tail = stream.read()
    index = tail.rfind(b"PK\x05\x06")
    if index < 0 or len(tail) < index + 22:
        raise LibraryProblem("upload_corrupted")
    disk, directory_disk, local_count, count, directory_size, offset, comment = struct.unpack_from(
        "<HHHHIIH", tail, index + 4,
    )
    eocd = size - len(tail) + index
    if (disk or directory_disk or count != local_count or count > ZIP_MAX_ENTRIES
            or directory_size > 8 * CHUNK_BYTES or len(tail) - index != 22 + comment
            or offset + directory_size != eocd):
        raise LibraryProblem("upload_archive_unsafe")
    with _office_stream(source) as stream:
        stream.seek(offset)
        for _ in range(count):
            header = stream.read(46)
            if len(header) < 46 or not header.startswith(b"PK\x01\x02"):
                raise LibraryProblem("upload_archive_unsafe")
            lengths = struct.unpack_from("<HHH", header, 28)
            if stream.seek(sum(lengths), os.SEEK_CUR) > eocd:
                raise LibraryProblem("upload_archive_unsafe")
        if stream.tell() != eocd:
            raise LibraryProblem("upload_archive_unsafe")


@contextmanager
def _office_archive(source):
    """Open only an Office package whose directory, root and main part passed validation."""
    try:
        _zip_structure(source)
        with _office_stream(source) as package, zipfile.ZipFile(package) as archive:
            names = {}
            expanded = compressed = 0
            for member in archive.infolist():
                name = member.orig_filename
                normalized = name.casefold()
                components = name.rstrip("/").split("/")
                expanded += member.file_size
                compressed += member.compress_size
                if member.flag_bits & 0x41:
                    raise LibraryProblem("upload_encrypted")
                if (normalized in names or "\\" in name or "\x00" in name
                        or any(item in {"", ".", ".."} or ":" in item for item in components)
                        or member.external_attr >> 16 & 0o170000 == 0o120000
                        or member.file_size > ZIP_MAX_ENTRY or expanded > ZIP_MAX_TOTAL
                        or member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or (member.file_size > CHUNK_BYTES and member.file_size > max(1, member.compress_size) * 200)):
                    raise LibraryProblem("upload_archive_unsafe")
                if "vbaproject" in normalized or normalized.startswith("xl/macrosheets/"):
                    raise LibraryProblem("upload_macro_enabled")
                names[normalized] = name
            if expanded > 4 * CHUNK_BYTES and expanded > max(1, compressed) * 200:
                raise LibraryProblem("upload_archive_unsafe")
            if "[content_types].xml" not in names or "_rels/.rels" not in names:
                raise LibraryProblem("upload_archive")
            types = _xml(archive, "[Content_Types].xml")
            type_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
            if types.tag != f"{{{type_ns}}}Types":
                raise LibraryProblem("upload_corrupted")
            part_types = {}
            for item in types:
                content_type = item.get("ContentType", "").casefold()
                if "macroenabled" in content_type or "vbaproject" in content_type or "macrosheet" in content_type:
                    raise LibraryProblem("upload_macro_enabled")
                if item.tag == f"{{{type_ns}}}Override":
                    part_name = item.get("PartName")
                    if part_name in part_types:
                        raise LibraryProblem("upload_corrupted")
                    part_types[part_name] = content_type
            docx = "word/document.xml"
            xlsx = "xl/workbook.xml"
            kinds = [kind for kind, part, expected in (
                ("docx", docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"),
                ("xlsx", xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"),
            ) if part in names and part_types.get("/" + part) == expected]
            if len(kinds) != 1:
                raise LibraryProblem("upload_archive")
            kind = kinds[0]
            main = docx if kind == "docx" else xlsx
            relationships = _xml(archive, "_rels/.rels")
            rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
            if relationships.tag != f"{{{rel_ns}}}Relationships" or not any(
                    item.tag == f"{{{rel_ns}}}Relationship"
                    and item.get("Type", "").endswith("/officeDocument")
                    and item.get("Target") in {main, "/" + main}
                    and item.get("TargetMode", "Internal") == "Internal" for item in relationships):
                raise LibraryProblem("upload_corrupted")
            namespace, local = (("wordprocessingml", "document") if kind == "docx"
                                else ("spreadsheetml", "workbook"))
            with archive.open(main) as stream:
                elements = etree.iterparse(stream, events=("start", "end"), resolve_entities=False, no_network=True)
                _, element = next(elements)
                if (element.tag != f"{{http://schemas.openxmlformats.org/{namespace}/2006/main}}{local}"
                        or element.getroottree().docinfo.doctype):
                    raise LibraryProblem("upload_corrupted")
                for event, element in elements:
                    if event != "end":
                        continue
                    element.clear()
                    parent = element.getparent()
                    if parent is not None:
                        while element.getprevious() is not None:
                            del parent[0]
            yield kind, archive
    except (LookupError, OSError, RuntimeError, StopIteration, EOFError, zlib.error,
            etree.XMLSyntaxError, zipfile.BadZipFile) as exc:
        raise LibraryProblem("upload_corrupted") from exc


def _office_type(path: Path) -> str:
    with _office_archive(path) as (kind, archive):
        if kind == "xlsx":
            from ..tender_xlsx import _parse_archive

            _parse_archive(archive, materialize=False)
        return kind


def detect_type(incoming: IncomingFile, allowed: frozenset[str]) -> str:
    suffix = Path(incoming.filename).suffix.lower()
    with incoming.temporary.open("rb") as stream:
        magic = stream.read(16)
    if suffix in {".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".xlsb"}:
        raise LibraryProblem("upload_macro_enabled")
    if magic.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if suffix in {".doc", ".xls", ".ppt"}:
            raise LibraryProblem("upload_legacy_office")
        raise LibraryProblem("upload_encrypted")
    if magic.startswith((b"Rar!", b"7z\xbc\xaf\x27\x1c", b"\x1f\x8b")):
        raise LibraryProblem("upload_archive")
    if magic.startswith(b"PK"):
        kind = _office_type(incoming.temporary)
    elif magic.startswith(b"%PDF-"):
        kind = "pdf"
        try:
            with incoming.temporary.open("rb") as stream:
                reader = PdfReader(stream, strict=True)
                if reader.is_encrypted:
                    raise LibraryProblem("upload_encrypted")
                if not reader.pages:
                    raise LibraryProblem("upload_corrupted")
        except LibraryProblem:
            raise
        except Exception:
            # Accept real-world WPS/scanner PDFs with benign startxref warnings ONLY when both
            # pypdf(strict=False) and pypdfium2 confirm unencrypted, valid renderable pages.
            try:
                with incoming.temporary.open("rb") as stream:
                    reader = PdfReader(stream, strict=False)
                    if reader.is_encrypted:
                        raise LibraryProblem("upload_encrypted")
                    if not reader.pages:
                        raise LibraryProblem("upload_corrupted")
                import pypdfium2 as pdfium

                with pdfium.PdfDocument(str(incoming.temporary)) as doc:
                    if len(doc) <= 0:
                        raise LibraryProblem("upload_corrupted")
                    page0 = doc[0]
                    try:
                        w, h = page0.get_size()
                        if w <= 0 or h <= 0:
                            raise LibraryProblem("upload_corrupted")
                    finally:
                        page0.close()
            except LibraryProblem:
                raise
            except Exception as exc:
                raise LibraryProblem("upload_corrupted") from exc
    elif magic.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        kind = "png" if magic.startswith(b"\x89PNG") else "jpeg"
        try:
            with Image.open(incoming.temporary) as image:
                if (image.format != kind.upper() or image.width * image.height > 18_000_000
                        or getattr(image, "n_frames", 1) != 1):
                    raise LibraryProblem("upload_corrupted")
                image.verify()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise LibraryProblem("upload_corrupted") from exc
    else:
        raise LibraryProblem("upload_unsupported_format")
    if suffix not in ({".jpg", ".jpeg"} if kind == "jpeg" else {FILE_TYPES[kind][0]}):
        raise LibraryProblem("upload_extension_mismatch")
    if kind not in allowed:
        raise LibraryProblem("upload_unsupported_format")
    return kind
