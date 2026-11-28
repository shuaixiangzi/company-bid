from hashlib import sha256
from io import BytesIO

import pytest
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

from company_bid.platform.pdf_embedded import embedded_files
from company_bid.platform.uploads import LibraryProblem


def _docx(text):
    doc = Document()
    doc.add_heading("技术要求", level=1)
    doc.add_paragraph(text)
    output = BytesIO()
    doc.save(output)
    return output.getvalue()


def _save(writer):
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _hash(data):
    return sha256(data).hexdigest()


def _pdf_with_members(original, members):
    from pypdf import PdfReader

    writer = PdfWriter(clone_from=PdfReader(BytesIO(original)))
    for name, content in members:
        writer.add_attachment(name, content)
    return _save(writer)


def _inspect(tmp_path, content, *, max_bytes=512 * 1024, include_content=()):
    original = tmp_path / "original.pdf"
    original.write_bytes(content)
    return embedded_files(original, parent_sha256=_hash(content), expected_size=len(content), max_bytes=max_bytes,
                          temporary_root=tmp_path, include_content=include_content)


def test_nested_name_tree_filespec_variants_and_hash_deduplication(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(120, 150)
    first_contents = _docx("附件甲")
    second_contents = _docx("附件乙")
    first = writer.add_attachment("中文附件", first_contents)
    first.pdf_object[NameObject("/UF")] = TextStringObject("同名.docx")
    second = writer.add_attachment("同名.docx", second_contents)
    writer.add_attachment("重复.docx", first_contents)
    embedded = writer.root_object["/Names"]["/EmbeddedFiles"]
    original = embedded.pop(NameObject("/Names"))
    leaves = ArrayObject(DictionaryObject({NameObject("/Names"): ArrayObject(original[index:index + 2])})
                         for index in range(0, len(original), 2))
    embedded[NameObject("/Kids")] = ArrayObject([DictionaryObject({NameObject("/Kids"): leaves})])
    writer.root_object[NameObject("/AF")] = ArrayObject([second.pdf_object.indirect_reference])
    first_hash, second_hash = _hash(first_contents), _hash(second_contents)

    items = _inspect(tmp_path, _save(writer), include_content={first_hash})
    indexed = {item.sha256: item for item in items}
    assert list(indexed) == [first_hash, second_hash]
    assert indexed[first_hash].view() == {
        "sha256": first_hash, "filename": "同名.docx", "aliases": ["中文附件", "重复.docx"],
        "size_bytes": len(first_contents), "format": "docx", "selectable": True, "downloadable": True,
        "error_code": None,
    }
    assert indexed[second_hash].filename == "同名.docx"
    assert indexed[first_hash].content == first_contents
    assert indexed[second_hash].content is None


def test_flated_stream_is_bounded_and_parent_and_directory_must_authenticate(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(120, 150)
    data = _docx("压缩附件")
    member = writer.add_attachment("test.docx", data)
    old = member.pdf_object["/EF"]["/F"]
    filtered = old.flate_encode()
    member.pdf_object["/EF"][NameObject("/F")] = writer._add_object(filtered)
    content = _save(writer)
    assert _inspect(tmp_path, content, include_content={_hash(data)})[0].content == data
    with pytest.raises(LibraryProblem, match="embedded_inventory_limit"):
        _inspect(tmp_path, content, max_bytes=len(data) - 1)
    with pytest.raises(LibraryProblem, match="source_integrity_failed"):
        embedded_files(tmp_path / "original.pdf", parent_sha256="a" * 64, max_bytes=len(data),
                       temporary_root=tmp_path)
    names = writer.root_object["/Names"]["/EmbeddedFiles"]["/Names"]
    names.append(TextStringObject("无对应对象"))
    with pytest.raises(LibraryProblem, match="embedded_inventory_invalid"):
        _inspect(tmp_path, _save(writer))


def test_unsupported_and_unsafe_members_remain_visible_without_becoming_sources(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(120, 150)
    assert _inspect(tmp_path, _save(writer)) == []
    contents = _docx("不使用未校验文件名")
    writer.add_attachment("../unsafe.docx", contents)
    writer.add_attachment("metadata.txt", b"plain attachment")
    items = {row.sha256: row.view() for row in _inspect(tmp_path, _save(writer))}
    assert items[_hash(contents)]["error_code"] == "upload_unsafe_filename"
    assert not items[_hash(contents)]["selectable"] and not items[_hash(contents)]["downloadable"]
    assert items[_hash(contents)]["filename"].startswith("embedded-file-")
    assert items[_hash(b"plain attachment")]["error_code"] == "upload_unsupported_format"
