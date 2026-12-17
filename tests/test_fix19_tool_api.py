from __future__ import annotations

import asyncio
from contextlib import contextmanager
from io import BytesIO
import json
import re
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import FastAPI, UploadFile

from company_bid.platform import delivery_tools, delivery_tools_api


def test_wps_record_exposes_warning_status_from_summary():
    row = {
        "record_id": "rec-wps",
        "owner_user_id": "u1",
        "tool_type": "wps_deliver",
        "title": "标书.docx",
        "status": "completed",
        "summary_json": {"status": "refreshed", "field_errors_count": 2},
        "outputs_json": [{"output_id": "docx", "label": "已刷域 Word", "filename": "标书_已刷域.docx"}],
        "created_at": "2026-01-01T00:00:00",
    }
    out = delivery_tools._serialize_delivery_record(row)
    assert out["status"] == "warning"
    assert out["summary"]["field_errors_count"] == 2
    assert out["outputs"][0]["output_id"] == "docx"
    row["summary_json"] = {"status": "refreshed", "field_errors_count": 0}
    assert delivery_tools._serialize_delivery_record(row)["status"] == "completed"
    row["status"] = "failed"
    row["summary_json"] = {"status": "unavailable", "field_errors_count": 1}
    assert delivery_tools._serialize_delivery_record(row)["status"] == "failed"


def test_compress_path_returns_effective_clamped_values(tmp_path):
    src = tmp_path / "bid.docx"
    with ZipFile(src, "w", ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>",
        )
    shown = delivery_tools.get_ephemeral_download("u-clamp", "0" * 32)
    assert shown is None
    res = delivery_tools.compress_bid_file_path(
        "u-clamp", "bid.docx", src, max_edge=99999, jpeg_quality=1
    )
    assert res["max_edge"] == 3200
    assert res["jpeg_quality"] == 55
    assert delivery_tools.get_ephemeral_download("u-clamp", res["download_id"]) is not None


def _route_endpoint(app, path, method):
    for route in app.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError(f"route not found: {method} {path}")


def test_compress_history_and_tokens_use_effective_values(monkeypatch):
    captured = {}

    def fake_compress(owner, name, src_path, *, max_edge=1800, jpeg_quality=82):
        assert src_path.is_file()
        return {
            "format": "docx",
            "output_filename": "bid_slim.docx",
            "original_bytes": 10,
            "compressed_bytes": 8,
            "saved_bytes": 2,
            "saved_pct": 20.0,
            "images_seen": 0,
            "images_compressed": 0,
            "download_id": "a" * 32,
            "max_edge": 3200,
            "jpeg_quality": 55,
        }

    def fake_save(db, store, actor_id, **kwargs):
        captured.update(kwargs)
        return {"record_id": "rec-cmp", "outputs": [{"output_id": "compressed"}]}

    monkeypatch.setattr(delivery_tools_api, "compress_bid_file_path", fake_compress)
    monkeypatch.setattr(delivery_tools_api, "save_delivery_tool_record", fake_save)
    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app, db=object(), library=SimpleNamespace(store=None), current_user=lambda: {"user_id": "u1"}
    )
    endpoint = _route_endpoint(app, "/delivery-tools/compress", "POST")
    upload = UploadFile(filename="bid.docx", file=BytesIO(b"docx"))
    res = asyncio.run(endpoint(bid_file=upload, max_edge=99999, jpeg_quality=1, actor={"user_id": "u1"}))
    assert res["record_id"] == "rec-cmp"
    assert captured["summary"]["max_edge"] == 3200
    assert captured["summary"]["jpeg_quality"] == 55
    assert captured["ephemeral_download_tokens"] == ["a" * 32]


class _FakeResult:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith("INSERT INTO delivery_tool_records"):
            record_id, owner_id, tool_type, title, status, summary_json, result_json, outputs_json = params
            row = {
                "record_id": record_id,
                "owner_user_id": owner_id,
                "tool_type": tool_type,
                "title": title,
                "status": status,
                "summary_json": json.loads(summary_json),
                "result_json": json.loads(result_json),
                "outputs_json": json.loads(outputs_json),
                "created_at": "2026-01-01T00:00:00",
            }
            self.db.records[record_id] = row
            return _FakeResult(dict(row))
        if "FOR UPDATE" in normalized:
            row = self.db.records.get(params[0])
            if row is None or row.get("archived"):
                return _FakeResult(None)
            return _FakeResult({
                "record_id": row["record_id"],
                "owner_user_id": row["owner_user_id"],
                "outputs_json": row["outputs_json"],
            })
        if normalized.startswith("UPDATE delivery_tool_records SET archived = true"):
            self.db.records[params[0]]["archived"] = True
            return _FakeResult(None)
        raise AssertionError(sql)


class _FakeDB:
    def __init__(self):
        self.records = {}

    @contextmanager
    def _transaction(self):
        yield _FakeConn(self)

    def _actor(self, conn, actor_id, lock=False):
        return {"user_id": actor_id, "username": actor_id, "role": "user"}

    def _audit(self, *args, **kwargs):
        return None


def test_delete_record_invalidates_only_its_owner_downloads_and_keeps_ttl():
    db = _FakeDB()
    tok1 = delivery_tools._put_ephemeral_download("u1", "a.docx", "application/octet-stream", b"a")
    tok2 = delivery_tools._put_ephemeral_download("u1", "b.docx", "application/octet-stream", b"b")
    tok_other = delivery_tools._put_ephemeral_download("u2", "c.docx", "application/octet-stream", b"c")
    rec1 = delivery_tools.save_delivery_tool_record(
        db, None, "u1", tool_type="compress", title="a", ephemeral_download_tokens=[tok1]
    )["record_id"]
    rec2 = delivery_tools.save_delivery_tool_record(
        db, None, "u1", tool_type="compress", title="b", ephemeral_download_tokens=[tok2]
    )["record_id"]
    assert rec1 != rec2
    assert delivery_tools.get_ephemeral_download_resource("u1", tok1) is not None
    assert delivery_tools.get_ephemeral_download_resource("u2", tok_other) is not None

    delivery_tools.archive_delivery_tool_record(db, None, "u1", rec1)
    assert delivery_tools.get_ephemeral_download_resource("u1", tok1) is None
    assert delivery_tools.get_ephemeral_download_resource("u1", tok2) is not None
    assert delivery_tools.get_ephemeral_download_resource("u2", tok2) is None
    assert delivery_tools.get_ephemeral_download_resource("u2", tok_other) is not None

    with delivery_tools._DL_LOCK:
        delivery_tools._DL_STORE[tok2]["ts"] -= delivery_tools._DL_TTL + 1
    assert delivery_tools.get_ephemeral_download_resource("u1", tok2) is None


def test_delete_without_db_is_safe_noop():
    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app, db=None, library=SimpleNamespace(store=None), current_user=lambda: {"user_id": "u1"}
    )
    endpoint = _route_endpoint(app, "/delivery-tools/records/{record_id}", "DELETE")
    resp = endpoint(record_id="rec1", actor={"user_id": "u1"})
    assert resp.status_code == 200


def _run_wps_deliver_route(monkeypatch, pdf_text, actor_id):
    captured = {}

    def fake_save(db, store, actor, **kwargs):
        captured.update(kwargs)
        return {"record_id": "rec-wps", "outputs": []}

    monkeypatch.setattr(delivery_tools, "_load_docx_with_rescue", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        delivery_tools,
        "_run_wps_refresh",
        lambda raw: {
            "status": "refreshed",
            "refreshed_docx_bytes": b"docx-out",
            "refreshed_pdf_bytes": b"pdf-out",
            "page_count": 2,
            "toc_entry_count": 3,
        },
    )
    monkeypatch.setattr(
        delivery_tools,
        "PdfReader",
        lambda raw: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda: pdf_text)]
        ),
    )
    monkeypatch.setattr(delivery_tools, "_FIELD_ERR_RE", re.compile(r"域错误"))
    monkeypatch.setattr(delivery_tools_api, "save_delivery_tool_record", fake_save)
    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app, db=object(), library=SimpleNamespace(store=None), current_user=lambda: {"user_id": actor_id}
    )
    endpoint = _route_endpoint(app, "/delivery-tools/wps-deliver", "POST")
    upload = UploadFile(filename="标书定稿.docx", file=BytesIO(b"docx"))
    res = asyncio.run(endpoint(docx_file=upload, actor={"user_id": actor_id}))
    return res, captured


def test_wps_normal_outputs_use_directory_updated_names_and_labels(monkeypatch):
    res, captured = _run_wps_deliver_route(monkeypatch, "目录更新正常", "u-wps-ok")
    assert res["field_errors"] == []
    specs = {(oid): (lbl, name) for oid, lbl, name, _mt, _payload in captured["output_specs"]}
    assert specs["docx"] == ("目录更新版 Word", "标书定稿_目录更新版.docx")
    assert specs["pdf"] == ("目录更新版 PDF", "标书定稿_目录更新版.pdf")
    assert "交付版" not in json.dumps(specs, ensure_ascii=False)


def test_wps_field_errors_outputs_use_fix_needed_names_and_labels(monkeypatch):
    res, captured = _run_wps_deliver_route(monkeypatch, "目录域错误未更新", "u-wps-err")
    assert len(res["field_errors"]) == 1
    specs = {(oid): (lbl, name) for oid, lbl, name, _mt, _payload in captured["output_specs"]}
    assert specs["docx"] == ("待修正 Word", "标书定稿_待修正.docx")
    assert specs["pdf"] == ("待修正 PDF", "标书定稿_待修正.pdf")
    assert "交付版" not in json.dumps(specs, ensure_ascii=False)


def test_compress_zero_percent_summary_shows_no_reduction_note(monkeypatch):
    captured = {}

    def fake_compress(owner, name, src_path, *, max_edge=1800, jpeg_quality=82):
        return {
            "format": "docx",
            "output_filename": "bid_slim.docx",
            "original_bytes": 100,
            "compressed_bytes": 100,
            "saved_bytes": fake_compress.saved_bytes,
            "saved_pct": fake_compress.saved_pct,
            "images_seen": 0,
            "images_compressed": 0,
            "download_id": "b" * 32,
            "max_edge": max_edge,
            "jpeg_quality": jpeg_quality,
        }

    def fake_save(db, store, actor_id, **kwargs):
        captured.update(kwargs)
        return {"record_id": "rec-cmp", "outputs": []}

    monkeypatch.setattr(delivery_tools_api, "compress_bid_file_path", fake_compress)
    monkeypatch.setattr(delivery_tools_api, "save_delivery_tool_record", fake_save)
    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app, db=object(), library=SimpleNamespace(store=None), current_user=lambda: {"user_id": "u-cmp"}
    )
    endpoint = _route_endpoint(app, "/delivery-tools/compress", "POST")
    for saved_bytes, saved_pct in ((0, 0.0), (0, 12.0), (10, 0.0)):
        fake_compress.saved_bytes = saved_bytes
        fake_compress.saved_pct = saved_pct
        upload = UploadFile(filename="bid.docx", file=BytesIO(b"docx"))
        asyncio.run(endpoint(bid_file=upload, max_edge=1800, jpeg_quality=82, actor={"user_id": "u-cmp"}))
        summary = captured["summary"]
        assert summary["saved_label"] == "体积未降（暂无可压缩空间）"
        assert "-0%" not in json.dumps(summary, ensure_ascii=False)


def _install_active_test_app(monkeypatch, owner_id, pdf_text, *, refresh_error=None):
    captured: dict = {"during": {}}

    def fake_save(db, store, actor, **kwargs):
        return {"record_id": "rec-active-wps", "outputs": []}

    monkeypatch.setattr(delivery_tools, "_load_docx_with_rescue", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        delivery_tools,
        "PdfReader",
        lambda raw: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda: pdf_text)]
        ),
    )
    monkeypatch.setattr(delivery_tools, "_FIELD_ERR_RE", re.compile(r"域错误"))
    monkeypatch.setattr(delivery_tools_api, "save_delivery_tool_record", fake_save)

    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app, db=object(), library=SimpleNamespace(store=None), current_user=lambda: {"user_id": owner_id}
    )
    active_endpoint = _route_endpoint(app, "/delivery-tools/active", "GET")

    def fake_refresh(raw):
        captured["during"]["owner"] = active_endpoint(actor={"user_id": owner_id})
        captured["during"]["other"] = active_endpoint(actor={"user_id": "u-other"})
        if refresh_error is not None:
            raise refresh_error
        return {
            "status": "refreshed",
            "refreshed_docx_bytes": b"docx-out",
            "refreshed_pdf_bytes": b"pdf-out",
            "page_count": 2,
            "toc_entry_count": 3,
        }

    monkeypatch.setattr(delivery_tools, "_run_wps_refresh", fake_refresh)
    endpoint = _route_endpoint(app, "/delivery-tools/wps-deliver", "POST")
    return endpoint, active_endpoint, captured


def test_active_task_visible_while_running_and_isolated_by_user(monkeypatch):
    delivery_tools.clear_delivery_tool_tasks()
    owner_id = "u-active-owner"
    endpoint, active_endpoint, captured = _install_active_test_app(monkeypatch, owner_id, "目录更新正常")
    upload = UploadFile(filename="标书定稿.docx", file=BytesIO(b"docx"))
    res = asyncio.run(endpoint(docx_file=upload, actor={"user_id": owner_id}))
    assert res["status"] == "refreshed"

    during_owner = captured["during"]["owner"]["items"]
    assert len(during_owner) == 1
    assert during_owner[0]["status"] == "running"
    assert during_owner[0]["tool_type"] == "wps_deliver"
    assert during_owner[0]["title"] == "标书定稿.docx"
    assert captured["during"]["other"]["items"] == []

    after_owner = active_endpoint(actor={"user_id": owner_id})["items"]
    assert len(after_owner) == 1
    assert after_owner[0]["status"] == "completed"
    assert after_owner[0]["record_id"] == "rec-active-wps"
    assert after_owner[0]["error"] is None
    assert active_endpoint(actor={"user_id": "u-other"})["items"] == []
    delivery_tools.clear_delivery_tool_tasks()


def test_active_task_finishes_with_warning_when_field_errors_exist(monkeypatch):
    delivery_tools.clear_delivery_tool_tasks()
    owner_id = "u-active-warn"
    endpoint, active_endpoint, _captured = _install_active_test_app(monkeypatch, owner_id, "目录域错误未更新")
    upload = UploadFile(filename="标书定稿.docx", file=BytesIO(b"docx"))
    res = asyncio.run(endpoint(docx_file=upload, actor={"user_id": owner_id}))
    assert len(res["field_errors"]) == 1

    items = active_endpoint(actor={"user_id": owner_id})["items"]
    assert len(items) == 1
    assert items[0]["status"] == "warning"
    assert items[0]["record_id"] == "rec-active-wps"
    delivery_tools.clear_delivery_tool_tasks()


def test_active_task_marks_failed_when_execution_raises(monkeypatch):
    delivery_tools.clear_delivery_tool_tasks()
    owner_id = "u-active-fail"
    endpoint, active_endpoint, _captured = _install_active_test_app(
        monkeypatch, owner_id, "目录更新正常", refresh_error=RuntimeError("wps node exploded")
    )
    upload = UploadFile(filename="标书定稿.docx", file=BytesIO(b"docx"))
    res = asyncio.run(endpoint(docx_file=upload, actor={"user_id": owner_id}))
    assert getattr(res, "status_code", None) == 500

    items = active_endpoint(actor={"user_id": owner_id})["items"]
    assert len(items) == 1
    assert items[0]["status"] == "failed"
    assert items[0]["status"] != "running"
    assert "wps node exploded" in (items[0]["error"] or "")
    delivery_tools.clear_delivery_tool_tasks()


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _minimal_docx(*, pages, body_xml, footer_xml=None, header_xml=None):
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        zf.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
        )
        if pages is not None:
            zf.writestr(
                "docProps/app.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                f"<Pages>{pages}</Pages></Properties>",
            )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{_W_NS}"><w:body>{body_xml}</w:body></w:document>',
        )
        if header_xml is not None:
            zf.writestr("word/header1.xml", f'<w:hdr xmlns:w="{_W_NS}">{header_xml}</w:hdr>')
        if footer_xml is not None:
            zf.writestr(
                "word/footer1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<w:ftr xmlns:w="{_W_NS}">{footer_xml}</w:ftr>',
            )
    return buf.getvalue()


def _toc_para(style, title, page):
    return (
        f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
        f"<w:r><w:t>{title}</w:t></w:r><w:r><w:tab/></w:r>"
        f"<w:r><w:t>{page}</w:t></w:r></w:p>"
    )


def _complex_field_para(prefix, instruction, result, suffix):
    return (
        f"<w:p><w:r><w:t>{prefix}</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> {instruction} </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f"<w:r><w:t>{result}</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f"<w:r><w:t>{suffix}</w:t></w:r></w:p>"
    )


def _numpages_footer(result):
    return _complex_field_para("第", "NUMPAGES", result, "页")


def _wps_change_report_doc_pair():
    original_body = (
        _toc_para("TOC1", "第一章 概述", "1")
        + _toc_para("TOC2", "1.1 背景", "2")
        + _toc_para("TOC1", "第二章 删除章节", "3")
        + _toc_para("TOC1", "第三章 方案", "4")
        + _complex_field_para("详见第", "PAGEREF _Toc123 \\h", "3", "页内容保持不变")
        + '<w:p><w:fldSimple w:instr=\' LINK "http://example.invalid/notice" \'>'
        "<w:r><w:t>示例链接</w:t></w:r></w:fldSimple></w:p>"
        + "<w:p><w:r><w:t>固定正文段落</w:t></w:r></w:p>"
    )
    refreshed_body = (
        _toc_para("TOC1", "第一章 概述", "2")
        + _toc_para("TOC2", "1.1 背景", "2")
        + _toc_para("TOC1", "第三章 方案", "4")
        + _toc_para("TOC1", "第四章 新增章节", "5")
        + _complex_field_para("详见第", "PAGEREF _Toc123 \\h", "4", "页内容保持不变")
        + '<w:p><w:fldSimple w:instr=\' LINK "http://example.invalid/notice" \'>'
        "<w:r><w:t>示例链接</w:t></w:r></w:fldSimple></w:p>"
        + "<w:p><w:r><w:t>固定正文段落</w:t></w:r></w:p>"
    )
    original = _minimal_docx(pages=3, body_xml=original_body, footer_xml=_numpages_footer("3"))
    refreshed = _minimal_docx(pages=4, body_xml=refreshed_body, footer_xml=_numpages_footer("4"))
    return original, refreshed


def test_wps_change_report_toc_fields_and_risky_summary():
    original, refreshed = _wps_change_report_doc_pair()
    report = delivery_tools.compute_wps_refresh_change_report(
        original,
        refreshed,
        refreshed_pdf_bytes=2048,
    )
    assert report["schema_version"] == 1
    assert report["parse_warning"] is None
    assert report["original_docx_bytes"] == len(original)
    assert report["refreshed_docx_bytes"] == len(refreshed)
    assert report["refreshed_pdf_bytes"] == 2048
    assert report["original_page_count"] == 3
    assert report["refreshed_page_count"] == 4
    assert report["page_delta"] == 1

    toc = report["toc"]
    assert toc["has_toc"] is True
    assert toc["original_count"] == 4
    assert toc["refreshed_count"] == 4
    assert toc["page_changed_count"] == 1
    assert toc["added_count"] == 1
    assert toc["removed_count"] == 1
    assert toc["unchanged_count"] == 2
    assert toc["truncated"] is False
    assert [item["status"] for item in toc["items"]] == [
        "page_changed",
        "unchanged",
        "removed",
        "unchanged",
        "added",
    ]
    changed_item = toc["items"][0]
    assert changed_item["title"] == "第一章 概述"
    assert changed_item["old_page"] == "1"
    assert changed_item["new_page"] == "2"
    assert changed_item["level"] == 1
    assert toc["items"][1]["title"] == "1.1 背景"
    assert toc["items"][1]["level"] == 2
    removed_item = toc["items"][2]
    assert removed_item["title"] == "第二章 删除章节"
    assert removed_item["old_page"] == "3"
    assert removed_item["new_page"] is None
    added_item = toc["items"][4]
    assert added_item["title"] == "第四章 新增章节"
    assert added_item["old_page"] is None
    assert added_item["new_page"] == "5"

    fields = report["fields"]
    assert fields["total_count"] == 3
    assert fields["changed_count"] == 2
    assert fields["changed_samples_truncated"] is False
    by_type = {item["field_type"]: item for item in fields["by_type"]}
    assert by_type["NUMPAGES"]["total"] == 1
    assert by_type["NUMPAGES"]["changed"] == 1
    assert by_type["PAGEREF"]["total"] == 1
    assert by_type["PAGEREF"]["changed"] == 1
    assert by_type["LINK"]["total"] == 1
    assert by_type["LINK"]["changed"] == 0
    samples_by_type = {item["field_type"]: item for item in fields["changed_samples"]}
    assert samples_by_type["NUMPAGES"]["location"] == "页脚"
    assert samples_by_type["NUMPAGES"]["label"] == "总页数"
    assert samples_by_type["NUMPAGES"]["before"] == "3"
    assert samples_by_type["NUMPAGES"]["after"] == "4"
    assert samples_by_type["PAGEREF"]["location"] == "正文"
    assert samples_by_type["PAGEREF"]["label"] == "页码引用"
    assert samples_by_type["PAGEREF"]["before"] == "3"
    assert samples_by_type["PAGEREF"]["after"] == "4"
    assert fields["skipped_risky_types"] == [
        {"field_type": "LINK", "label": "外部链接", "count": 1}
    ]

    body = report["body_text"]
    assert body["unchanged"] is True
    assert body["original_paragraph_count"] == 3
    assert body["refreshed_paragraph_count"] == 3
    assert body["changed_paragraph_count"] == 0
    assert body["changed_samples"] == []
    assert any("无逐域成功回执" in step for step in report["operations"])


def test_wps_change_report_body_text_difference_and_samples():
    original = _minimal_docx(
        pages=2,
        body_xml=(
            "<w:p><w:r><w:t>第一段</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>原始第二段</w:t></w:r></w:p>"
        ),
    )
    refreshed = _minimal_docx(
        pages=2,
        body_xml=(
            "<w:p><w:r><w:t>第一段</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>修改后第二段</w:t></w:r></w:p>"
        ),
    )
    report = delivery_tools.compute_wps_refresh_change_report(original, refreshed)
    assert report["parse_warning"] is None
    assert report["toc"]["has_toc"] is False
    body = report["body_text"]
    assert body["unchanged"] is False
    assert body["original_paragraph_count"] == 2
    assert body["refreshed_paragraph_count"] == 2
    assert body["changed_paragraph_count"] == 1
    assert body["changed_samples"] == [
        {"index": 2, "before": "原始第二段", "after": "修改后第二段"}
    ]


def test_wps_change_report_without_toc_is_graceful():
    doc = _minimal_docx(
        pages=None,
        body_xml="<w:p><w:r><w:t>普通正文</w:t></w:r></w:p>",
    )
    report = delivery_tools.compute_wps_refresh_change_report(
        doc,
        doc,
        refreshed_pages=5,
    )
    assert report["parse_warning"] is None
    assert report["original_page_count"] is None
    assert report["refreshed_page_count"] == 5
    assert report["page_delta"] is None
    assert report["toc"]["has_toc"] is False
    assert report["toc"]["original_count"] == 0
    assert report["toc"]["refreshed_count"] == 0
    assert report["toc"]["items"] == []
    assert report["body_text"]["unchanged"] is True


class _WpsReadConn(_FakeConn):
    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith(
            "SELECT r.*, u.username AS owner_username FROM delivery_tool_records r"
        ):
            row = self.db.records.get(params[0])
            if row is None or row.get("archived"):
                return _FakeResult(None)
            return _FakeResult(dict(row))
        return super().execute(sql, params)


class _WpsReadDB(_FakeDB):
    @contextmanager
    def _transaction(self):
        yield _WpsReadConn(self)


def test_wps_deliver_api_returns_and_persists_change_report(monkeypatch):
    original, refreshed = _wps_change_report_doc_pair()
    fake_pdf = b"%PDF-fake-output"
    monkeypatch.setattr(
        delivery_tools,
        "_run_wps_refresh",
        lambda raw: {
            "status": "refreshed",
            "refreshed_docx_bytes": refreshed,
            "refreshed_pdf_bytes": fake_pdf,
            "page_count": 4,
            "toc_entry_count": 4,
        },
    )
    monkeypatch.setattr(
        delivery_tools,
        "PdfReader",
        lambda raw: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda: "目录更新正常")]
        ),
    )
    monkeypatch.setattr(delivery_tools, "_FIELD_ERR_RE", re.compile(r"域错误"))
    db = _WpsReadDB()
    app = FastAPI()
    delivery_tools_api.install_delivery_tools_routes(
        app,
        db=db,
        library=SimpleNamespace(store=None),
        current_user=lambda: {"user_id": "u-wps-report"},
    )
    post_endpoint = _route_endpoint(app, "/delivery-tools/wps-deliver", "POST")
    upload = UploadFile(filename="标书定稿.docx", file=BytesIO(original))
    res = asyncio.run(post_endpoint(docx_file=upload, actor={"user_id": "u-wps-report"}))
    assert res["status"] == "refreshed"
    assert res["original_docx_bytes"] == len(original)
    assert res["change_report"]["page_delta"] == 1
    assert res["change_report"]["toc"]["page_changed_count"] == 1
    assert res["record_id"]

    get_endpoint = _route_endpoint(app, "/delivery-tools/records/{record_id}", "GET")
    record = get_endpoint(record_id=res["record_id"], actor={"user_id": "u-wps-report"})
    assert record["result"]["change_report"] == res["change_report"]
    assert record["result"]["original_docx_bytes"] == len(original)
    assert record["result"]["refreshed_docx_bytes"] == len(refreshed)
    assert record["result"]["refreshed_pdf_bytes"] == len(fake_pdf)
    assert record["summary"]["original_docx_bytes"] == len(original)
    assert record["summary"]["original_page_count"] == 3
    assert record["summary"]["toc_changed_count"] == 1
    assert record["summary"]["toc_added_count"] == 1
    assert record["summary"]["toc_removed_count"] == 1
    assert record["summary"]["field_changed_count"] == 2
    assert record["summary"]["body_text_unchanged"] is True
    assert "change_report" not in record["summary"]
    assert "docx_download_id" not in record["result"]


def test_wps_parse_warning_summary_body_text_unchanged_is_null(monkeypatch):
    res, captured = _run_wps_deliver_route(monkeypatch, "目录更新正常", "u-wps-degraded")
    assert res["change_report"]["parse_warning"]
    assert res["change_report"]["body_text"]["unchanged"] is False
    assert captured["summary"]["body_text_unchanged"] is None


def test_wps_toc_nested_fields_across_paragraphs_and_replaced_title():
    def doc(page, title, bookmark):
        return _minimal_docx(pages=0, body_xml=(
            '<w:p><w:r><w:fldChar w:fldCharType="begin"/><w:instrText>TO</w:instrText>'
            '<w:instrText>C </w:instrText><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:fldSimple w:instr="HYPERLINK local"><w:r><w:t>说明</w:t><w:tab/></w:r>'
            f'<w:fldSimple w:instr="PAGEREF {bookmark}"><w:r><w:t>{page}</w:t></w:r></w:fldSimple>'
            '</w:fldSimple></w:p>'
            f'<w:p><w:r><w:t>{title}……IV</w:t><w:fldChar w:fldCharType="end"/>'
            '<w:t>域后正文</w:t></w:r></w:p>'
        ))

    report = delivery_tools.compute_wps_refresh_change_report(
        doc("2", "旧附件", "_Toc1"), doc("3", "资格证明", "_Toc2"),
    )
    assert report["parse_warning"] is None and report["original_page_count"] is None
    assert [(i["title"], i["status"], i["old_page"], i["new_page"]) for i in report["toc"]["items"]] == [
        ("说明", "page_changed", "2", "3"), ("旧附件", "removed", "IV", None), ("资格证明", "added", None, "IV"),
    ]
    assert report["body_text"]["original_paragraph_count"] == 1
    assert report["body_text"]["unchanged"]
    assert report["fields"]["total_count"] == 3
    assert [s["field_type"] for s in report["fields"]["changed_samples"]] == ["HYPERLINK"]


def test_wps_toc_content_control_duplicate_titles_header_and_table_text():
    def doc(page, display):
        return _minimal_docx(
            pages=6,
            header_xml=_complex_field_para("", "SECTIONPAGES", page, ""),
            body_xml=(
                '<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/>'
                '</w:docPartObj></w:sdtPr><w:sdtContent><w:p><w:r><w:t>目 录</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>同名标题 1</w:t></w:r></w:p>'
                f'<w:p><w:r><w:t>同名标题 {page}</w:t></w:r></w:p></w:sdtContent></w:sdt>'
                '<w:tbl><w:tr><w:tc><w:p><w:fldSimple w:instr="HYPERLINK local">'
                f'<w:r><w:t>{display}</w:t></w:r></w:fldSimple></w:p></w:tc></w:tr></w:tbl>'
            ),
        )

    report = delivery_tools.compute_wps_refresh_change_report(doc(2, "原文"), doc(3, "变动"))
    assert [item["status"] for item in report["toc"]["items"]] == ["unchanged", "page_changed"]
    assert [s["location"] for s in report["fields"]["changed_samples"]] == ["正文", "页眉"]
    assert report["body_text"]["changed_samples"] == [{"index": 1, "before": "原文", "after": "变动"}]


def test_wps_report_limits_keep_totals_late_changes_and_ignore_media(monkeypatch):
    def doc(value):
        body = "".join(_toc_para("目录 2", f"第{i}项", i) for i in range(1, 302))
        body += _toc_para("toc 3", "末项", value)
        body += _complex_field_para("", "REF reference", value, "") * 81
        body += f"<w:p><w:r><w:t>{value}</w:t></w:r></w:p>" * 21
        buf = BytesIO(_minimal_docx(pages=4, body_xml=body))
        with ZipFile(buf, "a") as zf:
            zf.writestr("word/media/dummy.bin", b"image")
        return buf.getvalue()

    before, after = doc("3"), doc("4")
    opened = []
    raw_open = ZipFile.open

    def track(self, name, *args, **kwargs):
        opened.append(name)
        return raw_open(self, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", track)
    report = delivery_tools.compute_wps_refresh_change_report(before, after)
    assert set(opened) == {"docProps/app.xml", "word/document.xml"}
    toc = report["toc"]
    assert toc["truncated"] and len(toc["items"]) == 300 and toc["unchanged_count"] == 301
    assert toc["items"][-1]["status"] == "page_changed" and toc["items"][-1]["level"] == 3
    fields = report["fields"]
    assert fields["changed_count"] == 81 and len(fields["changed_samples"]) == 80
    assert fields["changed_samples_truncated"]
    assert report["body_text"]["changed_paragraph_count"] == 21
    assert len(report["body_text"]["changed_samples"]) == 20


def test_wps_long_changes_keep_differing_text_and_risks_from_both_versions():
    protected = ["ASK", "FILLIN", "LINK", "EMBED", "INCLUDEPICTURE", "INCLUDETEXT"]

    def doc(value, risks):
        long_text = "示例" * 160 + value + "尾部" * 80
        return _minimal_docx(
            pages=4,
            body_xml=(
                _complex_field_para("总价", "REF amount", long_text, "元")
                + f"<w:p><w:r><w:t>{long_text}</w:t></w:r></w:p>"
                + "".join(f'<w:p><w:fldSimple w:instr="{kind}"/></w:p>' for kind in risks)
            ),
        )

    report = delivery_tools.compute_wps_refresh_change_report(
        doc("甲", protected[:4]), doc("乙", protected[2:]), field_errors=[{"page": 2, "snippet": "域错"}],
    )
    assert [r["field_type"] for r in report["fields"]["skipped_risky_types"]] == protected
    assert all(r["count"] == 1 for r in report["fields"]["skipped_risky_types"])
    assert any("1 处典型域错" in step for step in report["operations"])
    for section, limit in (("fields", 120), ("body_text", 160)):
        sample = report[section]["changed_samples"][0]
        assert "甲" in sample["before"] and "乙" in sample["after"]
        assert max(len(sample["before"]), len(sample["after"])) <= limit
