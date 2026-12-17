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
