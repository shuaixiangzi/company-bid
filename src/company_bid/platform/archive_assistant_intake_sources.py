"""Stage and render bounded archive intake uploads without calling a provider."""

from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from stat import S_IFDIR, S_IFMT, S_IFREG
from tempfile import SpooledTemporaryFile
from uuid import uuid4
from zipfile import BadZipFile, ZipFile
import zlib
import re

import pypdfium2 as pdfium
from PIL import Image, ImageOps
from python_multipart.multipart import parse_options_header
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..material_deepseek_ocr import MAX_IMAGE_BYTES, MAX_IMAGE_DIMENSION
from ..provider import ProviderFailure
from .archive_assistant_provider import ArchiveAssistantError
from .tender_ocr import _PDF_LOCK, pdf_page_reading, render_png
from .uploads import CHUNK_BYTES, IncomingFile, LibraryProblem, _zip_structure, detect_type, safe_filename


MAX_PAGES = 500
MAX_UPLOAD_FILES = 60
MAX_ARCHIVE_BYTES = 120 * CHUNK_BYTES
MAX_PREVIEW_BYTES = 1024 * 1024 * 1024
FORMATS = frozenset({"pdf", "png", "jpeg"})
SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg"}


class IntakeMultipart(MultiPartParser):
    """Keep multipart spills under the private session staging directory."""

    def __init__(self, request, directory, max_file_bytes, *, text_field="instruction", max_text_bytes=2000):
        super().__init__(request.headers, self._bounded_stream(request), max_files=MAX_UPLOAD_FILES, max_fields=1,
                         max_part_size=max_text_bytes)
        self.directory = directory
        self.text_field = text_field
        self.max_file_bytes = max_file_bytes
        self.file_size = 0
        self.complete = False

    def on_part_begin(self):
        super().on_part_begin()
        self.file_size = 0

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self.file_size += end - start
            if self.file_size > self.max_file_bytes:
                raise LibraryProblem("upload_too_large")
        super().on_part_data(data, start, end)

    def on_header_field(self, data, start, end):
        if len(self._current_partial_header_name) + end - start > 4096:
            raise MultiPartException("Header too large")
        super().on_header_field(data, start, end)

    def on_header_value(self, data, start, end):
        if len(self._current_partial_header_value) + end - start > 4096:
            raise MultiPartException("Header too large")
        super().on_header_value(data, start, end)

    def on_header_end(self):
        names = {name for name, _ in self._current_part.item_headers}
        if len(names) >= 4 or self._current_partial_header_name.lower() in names:
            raise MultiPartException("Unexpected header")
        super().on_header_end()

    def on_headers_finished(self):
        part = self._current_part
        if re.search(rb'(?i)(?:^|;)\s*filename\s*=\s*"?(?:[a-z]:|[\\/])', part.content_disposition):
            raise LibraryProblem("upload_unsafe_filename")
        if any(key == b"content-transfer-encoding" for key, _ in part.item_headers):
            raise MultiPartException("Unexpected transfer encoding")
        super().on_headers_finished()
        if part.file is None:
            if part.field_name != self.text_field:
                raise MultiPartException("Unexpected field")
            return
        if part.field_name != "files":
            raise MultiPartException("Unexpected file field")
        spool = SpooledTemporaryFile(max_size=self.spool_max_size, dir=self.directory)
        part.file.file.close()
        self._files_to_close_on_error[-1] = spool
        part.file.file = spool

    def on_end(self):
        self.complete = True

    @staticmethod
    async def _bounded_stream(request):
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_ARCHIVE_BYTES + CHUNK_BYTES:
                raise LibraryProblem("upload_too_large")
            yield chunk


async def multipart(request, directory, max_file_bytes, *, text_field="instruction", max_text_bytes=2000):
    media, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary", b"")
    if (media != b"multipart/form-data" or not 1 <= len(boundary) <= 70
            or not all(32 < byte < 127 for byte in boundary)):
        raise ArchiveAssistantError(400, "intake_invalid_multipart", "请用 files 字段上传档案原件。")
    parser = IntakeMultipart(request, directory, max_file_bytes, text_field=text_field, max_text_bytes=max_text_bytes)
    try:
        return await parser.parse(), parser.complete
    except MultiPartException as exc:
        raise ArchiveAssistantError(400, "intake_invalid_multipart", "请核对原件和备注后重新上传。") from exc


def _store_original(stream, filename, directory, limit):
    filename = safe_filename(filename)
    target = directory / uuid4().hex
    checksum = sha256()
    size = 0
    with target.open("xb") as output:
        while block := stream.read(CHUNK_BYTES):
            size += len(block)
            if size > limit:
                raise LibraryProblem("upload_too_large")
            checksum.update(block)
            output.write(block)
    if not size:
        raise LibraryProblem("upload_empty")
    return IncomingFile(target, filename, checksum.hexdigest(), size)


def _members(incoming, directory, limit):
    _zip_structure(incoming.temporary)
    try:
        with ZipFile(incoming.temporary) as archive:
            seen = set()
            expanded = 0
            for entry in archive.infolist():
                raw = entry.orig_filename
                name = raw[:-1] if entry.is_dir() else raw
                parts = name.split("/")
                kind = S_IFMT(entry.external_attr >> 16)
                if (len(name) > 600 or len(parts) > 12 or any(not part for part in parts)
                        or kind not in (0, S_IFDIR if entry.is_dir() else S_IFREG)
                        or entry.flag_bits & 1 or name.casefold() in seen):
                    raise LibraryProblem("upload_archive_unsafe")
                try:
                    for part in parts:
                        safe_filename(part)
                except LibraryProblem as exc:
                    raise LibraryProblem("upload_archive_unsafe") from exc
                seen.add(name.casefold())
                if entry.is_dir():
                    continue
                suffix = Path(parts[-1]).suffix.lower()
                # Use the shared validator for explicit Office macro errors as well.
                if suffix not in SUFFIXES and suffix not in {".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".xlsb"}:
                    raise LibraryProblem("upload_unsupported_format")
                remaining = min(MAX_ARCHIVE_BYTES - expanded, limit)
                if entry.file_size > remaining:
                    raise LibraryProblem("upload_too_large")
                with archive.open(entry) as stream:
                    source = _store_original(stream, parts[-1], directory, remaining)
                if source.size_bytes != entry.file_size:
                    raise LibraryProblem("upload_archive_unsafe")
                expanded += source.size_bytes
                yield source, name
    except (BadZipFile, EOFError, OSError, RuntimeError, ValueError, NotImplementedError, zlib.error) as exc:
        if isinstance(exc, LibraryProblem):
            raise
        raise LibraryProblem("upload_archive_unsafe") from exc


def _image_png(path):
    with Image.open(path) as decoded, ImageOps.exif_transpose(decoded) as oriented:
        if max(oriented.size) > MAX_IMAGE_DIMENSION:
            oriented.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
        with oriented.convert("RGBA") as foreground, Image.new("RGB", foreground.size, "white") as image:
            with foreground.getchannel("A") as alpha:
                image.paste(foreground, mask=alpha)
            for _ in range(6):
                with BytesIO() as output:
                    image.save(output, "PNG")
                    content = output.getvalue()
                if len(content) <= MAX_IMAGE_BYTES:
                    return content
                image.thumbnail(tuple(max(1, int(length * 0.82)) for length in image.size))
    raise LibraryProblem("upload_too_large")


def _render(source, format, capacity):
    if capacity < 1:
        raise ArchiveAssistantError(413, "intake_page_limit", f"一次最多处理 {MAX_PAGES} 页，请拆批上传。")
    if format != "pdf":
        try:
            yield 1, 1, "", True, _image_png(source.temporary)
        except (OSError, ValueError) as exc:
            if isinstance(exc, LibraryProblem):
                raise
            raise LibraryProblem("upload_corrupted") from exc
        return
    try:
        with _PDF_LOCK, pdfium.PdfDocument(source.temporary) as document:
            total = len(document)
            if total > capacity:
                raise ArchiveAssistantError(413, "intake_page_limit", f"一次最多处理 {MAX_PAGES} 页，请拆批上传。")
            for index in range(total):
                with closing(document[index]) as page:
                    native, needs_ocr = pdf_page_reading(page)
                    yield index + 1, total, native[:12000], needs_ocr, render_png(page)
    except (pdfium.PdfiumError, ProviderFailure) as exc:
        raise LibraryProblem("upload_corrupted") from exc


def stage_sources(form, complete, directory, max_file_bytes):
    uploads = form.getlist("files")
    instruction = form.get("instruction", "")
    if (not complete or not uploads or not isinstance(instruction, str) or len(instruction) > 500
            or any(not isinstance(upload, UploadFile) for upload in uploads)):
        raise ArchiveAssistantError(422, "intake_invalid_upload", "请选择原件，并将备注限制在 500 字以内。")
    originals = directory / "originals"
    previews = directory / "pages"
    originals.mkdir()
    previews.mkdir()
    pages = []
    total_files = uploaded_bytes = examined_bytes = preview_bytes = 0
    for upload in uploads:
        container = _store_original(upload.file, upload.filename or "", originals,
                                    min(max_file_bytes, MAX_ARCHIVE_BYTES - uploaded_bytes))
        uploaded_bytes += container.size_bytes
        packed = Path(container.filename).suffix.lower() == ".zip"
        sources = (_members(container, originals, max_file_bytes) if packed
                   else ((container, container.filename),))
        for source, relative_path in sources:
            examined_bytes += source.size_bytes
            if examined_bytes > MAX_ARCHIVE_BYTES:
                raise LibraryProblem("upload_too_large")
            format = detect_type(source, FORMATS)
            total_files += 1
            with closing(_render(source, format, MAX_PAGES - len(pages))) as renderings:
                for physical_page, source_pages, native, needs_ocr, content in renderings:
                    preview_bytes += len(content)
                    if preview_bytes > MAX_PREVIEW_BYTES:
                        raise LibraryProblem("upload_too_large")
                    page_id = uuid4().hex
                    (previews / (page_id + ".png")).write_bytes(content)
                    pages.append({
                        "page_id": page_id, "physical_page": physical_page, "source_pages": source_pages,
                        "filename": source.filename, "relative_path": relative_path, "native": native,
                        "needs_ocr": needs_ocr, "image_sha256": sha256(content).hexdigest(), "image_size": len(content),
                        "source_file": source.temporary.name, "source_format": format,
                        "source_sha256": source.sha256, "source_size": source.size_bytes,
                        "container": {"filename": container.filename, "sha256": container.sha256} if packed else None,
                    })
    if not pages:
        raise ArchiveAssistantError(422, "intake_empty_archive", "没有可拆页的 PDF、PNG 或 JPEG 原件。")
    return instruction.strip(), total_files, pages
