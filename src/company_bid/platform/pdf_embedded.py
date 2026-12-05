"""Inventory of original file streams belonging to an uploaded tender PDF."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NullObject, StreamObject, TextStringObject

from .uploads import CHUNK_BYTES, FILE_TYPES, MAIN_TENDER_FORMATS, OTHER_FORMATS, IncomingFile, LibraryProblem
from .uploads import detect_type, safe_filename


MAX_FILE_SPECS = 128
MAX_NAME_TREE_NODES = 512
_FILE_KEYS = ("/UF", "/F", "/DOS", "/Mac", "/Unix")


@dataclass(frozen=True)
class EmbeddedFile:
    sha256: str
    filename: str
    aliases: tuple[str, ...]
    size_bytes: int
    format: str
    error_code: str | None
    content: bytes | None

    def view(self) -> dict:
        return {"sha256": self.sha256, "filename": self.filename, "aliases": list(self.aliases),
                "size_bytes": self.size_bytes, "format": self.format,
                "selectable": self.error_code is None and self.format in MAIN_TENDER_FORMATS, "downloadable": self.error_code is None,
                "error_code": self.error_code}


def _optional(container, key):
    value = container.get(key)
    if value is not None:
        value = value.get_object()
    return None if isinstance(value, NullObject) else value


def _dictionary(value):
    if not isinstance(value, DictionaryObject):
        raise LibraryProblem("embedded_inventory_invalid")
    return value


def _array(value):
    if not isinstance(value, ArrayObject):
        raise LibraryProblem("embedded_inventory_invalid")
    return value


def _identity(obj):
    reference = getattr(obj, "indirect_reference", None)
    return (reference.idnum, reference.generation) if reference is not None else id(obj)


def _name(value):
    if not isinstance(value, TextStringObject):
        raise LibraryProblem("embedded_inventory_invalid")
    if len(value) > 1024:
        raise LibraryProblem("embedded_inventory_limit")
    return str(value)


def _name_tree(root):
    pending, visited = [root], set()
    while pending:
        node = _dictionary(pending.pop().get_object())
        key = _identity(node)
        if key in visited:
            raise LibraryProblem("embedded_inventory_invalid")
        if len(visited) >= MAX_NAME_TREE_NODES:
            raise LibraryProblem("embedded_inventory_limit")
        visited.add(key)
        names, children = _optional(node, "/Names"), _optional(node, "/Kids")
        if names is None and children is None:
            raise LibraryProblem("embedded_inventory_invalid")
        if names is not None:
            names = _array(names)
            if len(names) % 2:
                raise LibraryProblem("embedded_inventory_invalid")
            for index in range(0, len(names), 2):
                yield _name(names[index].get_object()), names[index + 1].get_object(), True
        if children is not None:
            children = _array(children)
            if len(pending) + len(visited) + len(children) > MAX_NAME_TREE_NODES:
                raise LibraryProblem("embedded_inventory_limit")
            pending.extend(reversed(children))


def _associated(owner):
    files = _optional(owner, "/AF")
    if files is not None:
        for file in _array(files):
            yield None, file.get_object(), False


def _file_specs(reader):
    catalog = reader.root_object
    names = _optional(catalog, "/Names")
    if names is not None:
        tree = _optional(_dictionary(names), "/EmbeddedFiles")
        if tree is not None:
            yield from _name_tree(tree)
    yield from _associated(catalog)
    for page in reader.pages:
        yield from _associated(page)
        annotations = _optional(page, "/Annots")
        if annotations is not None:
            for item in _array(annotations):
                annotation = _dictionary(item.get_object())
                if annotation.get("/Subtype") == "/FileAttachment":
                    yield None, _optional(annotation, "/FS"), True


def _streams(spec, alias, required):
    file_names = {key: _name(value) for key in _FILE_KEYS if (value := _optional(spec, key)) is not None}
    embedded = _optional(spec, "/EF")
    if embedded is None:
        # An associated file may be a URL or an external reference. The
        # catalog's EmbeddedFiles name tree and FileAttachment entries must
        # provide a stream instead.
        if required:
            raise LibraryProblem("embedded_inventory_invalid")
        return
    by_stream = {}
    for key in _FILE_KEYS:
        stream = _optional(_dictionary(embedded), key)
        if stream is None:
            continue
        if not isinstance(stream, StreamObject):
            raise LibraryProblem("embedded_inventory_invalid")
        by_stream.setdefault(_identity(stream), (stream, []))[1].extend([file_names[key]] if key in file_names else [])
    if not by_stream:
        raise LibraryProblem("embedded_inventory_invalid")
    for stream, names in by_stream.values():
        if len(by_stream) == 1:
            names = [*file_names.values(), alias]
        yield stream, tuple(name for name in dict.fromkeys(names) if name)


def _decoded(stream, max_bytes):
    if max_bytes <= 0:
        raise LibraryProblem("embedded_inventory_limit")
    if stream.get("/Type") not in {None, "/EmbeddedFile"}:
        raise LibraryProblem("embedded_inventory_invalid")
    parameters = _optional(stream, "/Params")
    size = None if parameters is None else _optional(_dictionary(parameters), "/Size")
    if size is not None and (not isinstance(size, int) or size < 0):
        raise LibraryProblem("embedded_inventory_invalid")
    if size is not None and size > max_bytes:
        raise LibraryProblem("embedded_inventory_limit")
    filters = _optional(stream, "/Filter")
    if isinstance(filters, ArrayObject):
        filters = tuple(filters)
    elif isinstance(filters, NameObject):
        filters = (filters,)
    if filters in (None, ()):
        data = stream.get_data()
    elif filters in (("/FlateDecode",), ("/Fl",)):
        options = _optional(stream, "/DecodeParms")
        if isinstance(options, ArrayObject) and len(options) == 1:
            options = options[0].get_object()
        if options is not None and not isinstance(options, NullObject):
            if _dictionary(options).get("/Predictor", 1) != 1:
                raise LibraryProblem("embedded_inventory_unsupported_encoding")
        # pypdf exposes decoded data, with its own global limit and recovery.
        # Apply our frozen bound and require a complete, exact zlib stream.
        decoder = zlib.decompressobj()
        data = decoder.decompress(stream._data, max_bytes + 1)
        if len(data) > max_bytes or decoder.unconsumed_tail:
            raise LibraryProblem("embedded_inventory_limit")
        if not decoder.eof or decoder.unused_data:
            raise LibraryProblem("embedded_inventory_invalid")
    else:
        raise LibraryProblem("embedded_inventory_unsupported_encoding")
    if len(data) > max_bytes:
        raise LibraryProblem("embedded_inventory_limit")
    if size is not None and size != len(data):
        raise LibraryProblem("embedded_inventory_invalid")
    return data


def _inventory(reader, max_bytes):
    streams, originals = {}, {}
    remaining = min(max_bytes * 2, 150 * CHUNK_BYTES)
    for index, (alias, spec, required) in enumerate(_file_specs(reader)):
        if index >= MAX_FILE_SPECS:
            raise LibraryProblem("embedded_inventory_limit")
        if isinstance(spec, TextStringObject) and not required:
            continue
        for stream, names in _streams(_dictionary(spec), alias, required):
            key = _identity(stream)
            checksum = streams.get(key)
            if checksum is None:
                data = _decoded(stream, min(remaining, max_bytes))
                remaining -= len(data)
                checksum = hashlib.sha256(data).hexdigest()
                streams[key] = checksum
                originals.setdefault(checksum, (data, {}))
            originals[checksum][1].update(dict.fromkeys(names))
    return originals


def _classify(data, checksum, names, temporary_root):
    usable_names = []
    for name in names:
        try:
            usable_names.append(safe_filename(name))
        except LibraryProblem:
            continue
    fallback = next(iter(usable_names), "embedded-file-" + checksum[:12])
    if not data or not usable_names:
        return fallback, "unknown", "upload_empty" if not data else "upload_unsafe_filename"
    temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temporary_root, prefix="embedded-") as directory:
        path = Path(directory) / "member"
        path.write_bytes(data)
        attempted = set()
        error = "upload_unsupported_format"
        for name in usable_names:
            suffix = Path(name).suffix.casefold()
            if suffix in attempted:
                continue
            attempted.add(suffix)
            try:
                kind = detect_type(IncomingFile(path, name, checksum, len(data)), OTHER_FORMATS)
                return name, kind, None
            except LibraryProblem as exc:
                if error in {"upload_unsupported_format", "upload_extension_mismatch"}:
                    error = exc.code
        return fallback, "unknown", error


def embedded_files(path, *, parent_sha256, max_bytes, temporary_root, include_content=(), expected_size=None):
    try:
        temporary_root.mkdir(parents=True, exist_ok=True)
        with Path(path).open("rb") as stream, tempfile.TemporaryFile(dir=temporary_root) as authenticated:
            size = os.fstat(stream.fileno()).st_size
            if expected_size is not None and size != expected_size:
                raise LibraryProblem("source_integrity_failed")
            if size > 150 * CHUNK_BYTES:
                raise LibraryProblem("embedded_inventory_limit")
            checksum = hashlib.sha256()
            copied = 0
            while chunk := stream.read(CHUNK_BYTES):
                copied += len(chunk)
                if copied > size:
                    raise LibraryProblem("source_integrity_failed")
                checksum.update(chunk)
                authenticated.write(chunk)
            if copied != size or checksum.hexdigest() != parent_sha256:
                raise LibraryProblem("source_integrity_failed")
            # Decode only from the exact bytes used to compute the parent hash.
            authenticated.seek(0)
            reader = PdfReader(authenticated, strict=True)
            if reader.is_encrypted:
                raise LibraryProblem("upload_encrypted")
            originals = _inventory(reader, max_bytes)
    except LibraryProblem:
        raise
    except OSError:
        raise LibraryProblem("source_integrity_failed") from None
    except Exception:
        # Parser details can include original PDF strings.
        raise LibraryProblem("embedded_inventory_invalid") from None
    items = []
    for sha256, (data, names) in originals.items():
        filename, kind, error = _classify(data, sha256, names, temporary_root)
        aliases = tuple(dict.fromkeys(re.sub(r"[\x00-\x1f\x7f]", "\ufffd", name)
                                      for name in names if name != filename))
        items.append(EmbeddedFile(sha256, filename, aliases, len(data), kind, error,
                                  data if sha256 in include_content and error is None else None))
    return items
