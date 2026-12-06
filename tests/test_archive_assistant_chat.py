"""Durable archive chat over the actual secured API and isolated PostgreSQL."""

import asyncio
from hashlib import sha256
from io import BytesIO
import json
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID, uuid4
from zipfile import ZipFile

from docx import Document
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from company_bid.platform.api import create_app
from company_bid.platform.archive_assistant_chat_store import PREFIX
from company_bid.platform.archive_assistant_tools import approve_text, invoke_tool
from company_bid.platform.auth import SESSION_COOKIE, SessionSigner
from test_bulk_archive_ingest import archive_db


@pytest.fixture
def chat(archive_db, tmp_path, monkeypatch):
    library, admin_id, user_id = archive_db
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    secret = (uuid4().hex * 2).encode()
    app = create_app(library.db, SimpleNamespace(store=library.store), staging_root=tmp_path / "staging",
                     session_secret=secret, secure_cookies=False)
    signer = SessionSigner(secret)
    with TestClient(app) as member, TestClient(app) as admin, TestClient(app) as anonymous:
        member.cookies.set(SESSION_COOKIE, signer.issue(UUID(user_id)))
        admin.cookies.set(SESSION_COOKIE, signer.issue(UUID(admin_id)))
        yield library, app, member, admin, anonymous, user_id


def _png():
    with Image.new("RGB", (20, 20), "white") as image, BytesIO() as buffer:
        image.save(buffer, "PNG")
        return buffer.getvalue()


def _thread(client):
    resp = client.post(PREFIX + "/threads")
    assert resp.status_code == 201
    return PREFIX + "/threads/" + resp.json()["thread"]["thread_id"]


def _send(client, url, text, uploads=()):
    fields = [("content", (None, text))]
    fields.extend(("files", (name, content, media)) for name, content, media in uploads)
    return client.post(url + "/messages", files=fields)


def _wait(client, url, status):
    until = monotonic() + 20
    while monotonic() < until:
        response = client.get(url)
        assert response.status_code == 200, response.text
        snapshot = response.json()
        if snapshot["thread"]["status"] == status:
            return snapshot
        if snapshot["thread"]["status"] == "error" and status != "error":
            pytest.fail(str(snapshot))
        sleep(0.05)
    pytest.fail(f"Missing expected thread status {status}.")


def _events(client, url, last=None):
    headers = {} if last is None else {"Last-Event-ID": str(last)}
    response = client.get(url + "/events", params={"once": "true"}, headers=headers)
    assert response.status_code == 200
    items = []
    for data in response.text.strip().split("\n\n"):
        if data:
            cursor, event, body = data.split("\n")
            items.append((int(cursor[4:]), event[7:], json.loads(body[6:])))
    return items


class QuestionRuntime:
    def __init__(self):
        self.request_id = uuid4().hex
        self.pending = None
        self.accepted = []
        self.cancelled = []

    async def run_turn(self, user_id, thread_id, content, attachments, emit, *, state):
        self.pending = asyncio.get_running_loop().create_future()
        await emit("tool_start", {"tool_call_id": "search-1", "tool": "archive_search", "label": "查库"})
        await emit("tool_end", {"tool_call_id": "search-1", "tool": "archive_search", "label": "查库", "summary": "搜索完成"})
        await emit("question", {"request_id": self.request_id, "questions": [
            {"id": "sort", "question": "请选择排序", "options": [{"label": "按年份"}, {"label": "按金额"}], "multiSelect": False}]})
        result = await self.pending
        self.accepted.append(result)
        await emit("assistant_segment", {"text": "已按你的选择"})
        await emit("assistant_segment", {"text": "处理。"})

    async def answer(self, user_id, thread_id, request_id, result):
        assert request_id == self.request_id
        self.pending.set_result(result)

    async def cancel(self, user_id, thread_id):
        self.cancelled.append((user_id, thread_id))
        if self.pending is not None and not self.pending.done():
            self.pending.cancel()

    async def close(self):
        pass


def test_thread_history_attachment_isolation_and_question_stream(chat):
    _, app, member, admin, anonymous, user_id = chat
    runtime = QuestionRuntime()
    app.state.archive_assistant_chat._runtime = runtime
    url = _thread(member)
    assert anonymous.get(PREFIX + "/threads").status_code == 401
    assert admin.get(PREFIX + "/threads").json() == {"threads": []}
    for endpoint in (url, url + "/events"):
        assert admin.get(endpoint).status_code == 404
    data = _png()
    sent = _send(member, url, "帮我查找巡检档案", [("扫描证明.png", data, "image/png")])
    assert sent.status_code == 201, sent.text
    response = sent.json()
    assert response["stream_url"] == url + "/events"
    user = response["user_message"]
    attachment, = user["attachments"]
    assert attachment["kind"] == "intake_source" and "storage_key" not in attachment
    assert member.get(attachment["download_url"]).content == data
    assert admin.get(attachment["download_url"]).status_code == 404

    waiting = _wait(member, url, "waiting_question")
    assert waiting["thread"]["title"] == "帮我查找巡检档案"
    assert _send(member, url, "不应重发").status_code == 409
    pending = waiting["state"]["pending_question"]
    assert pending["questions"][0]["multi_select"] is False
    question = url + "/questions/" + pending["request_id"] + "/answer"
    assert admin.post(question, json={"cancelled": True}).status_code == 404
    assert member.post(question, json={"answers": [{"id": "sort", "selected": ["不在选项中"]}]}).status_code == 422
    answered = {"answers": [{"id": "sort", "selected": ["按年份"]}]}
    assert member.post(question, json=answered).status_code == 200
    result = _wait(member, url, "idle")
    assert member.post(question, json=answered).status_code == 409
    assert runtime.accepted == [answered]
    assert [item["seq"] for item in result["messages"]] == [1, 2]
    user, assistant = result["messages"]
    assert assistant["content"] == "已按你的选择处理。"
    assert assistant["cards"][0]["resolved"] and assistant["cards"][0]["payload"]["answers"] == answered["answers"]
    history = _events(member, url)
    assert [item[0] for item in history] == list(range(1, result["event_cursor"] + 1))
    assert history[0][1] == "turn_start" and history[-1][1] == "turn_end"
    assert {event for _, event, _ in history} >= {"tool_start", "tool_end", "question", "assistant_segment"}
    assert _events(member, url, waiting["event_cursor"]) == [item for item in history if item[0] > waiting["event_cursor"]]

    assert member.patch(url, json={"title": "归档核对记录"}).json()["thread"]["title"] == "归档核对记录"
    assert admin.delete(url).status_code == 404
    assert runtime.cancelled == []
    assert member.delete(url).status_code == 204
    assert runtime.cancelled == [(user_id, url.rsplit("/", 1)[1])]
    assert member.get(url).status_code == 404
    assert member.get(attachment["download_url"]).status_code == 404


def test_stop_recovery_preserves_history_and_ignores_old_turn_events(chat):
    library, app, member, _, _, user_id = chat
    runtime = QuestionRuntime()
    service = app.state.archive_assistant_chat
    service._runtime = runtime
    url = _thread(member)
    sent = _send(member, url, "请先等我确认")
    assert sent.status_code == 201, sent.text
    _wait(member, url, "waiting_question")
    response = member.post(url + "/cancel")
    assert response.status_code == 200 and response.json()["thread"]["status"] == "idle"
    snapshot = response.json()
    assert snapshot["messages"][-1]["turn_status"] == "stopped"
    assert snapshot["messages"][-1]["cards"][0]["payload"]["cancelled"]

    thread_id = url.rsplit("/", 1)[1]
    lease = service.store.acquire_turn(user_id, thread_id)
    try:
        _, placeholder, _ = service.store.begin(user_id, thread_id, content="模拟进程中断后的保留消息")
    finally:
        lease.close()
    recovered = member.get(url).json()
    assert recovered["messages"][-2]["content"] == "模拟进程中断后的保留消息"
    assert recovered["messages"][-1]["turn_status"] == "stopped"
    service.store.runtime_event(user_id, thread_id, placeholder["message_id"], "assistant_segment", {"text": "迟到文本"})
    assert member.get(url).json() == recovered
    assert not (library.store.root / "assistant-chat" / user_id / ("0" * 32)).exists()


def test_chat_exports_are_private_hash_checked_and_removed_with_thread(chat):
    library, app, member, admin, _, user_id = chat
    url = _thread(member)
    thread = url.rsplit("/", 1)[1]
    export_id = uuid4().hex
    path = library.store.root / "assistant-chat" / user_id / thread / "exports" / (export_id + ".docx")
    path.parent.mkdir(parents=True)
    body = b"controlled download bytes"
    path.write_bytes(body)
    store = app.state.archive_assistant_chat.store
    with store.locked(user_id, thread) as (conn, row):
        store.add_export(conn, row, export_id=export_id, filename="档案汇总.docx", mode="default", group_count=1,
                         storage_key=path.relative_to(library.store.root).as_posix(), sha256=sha256(body).hexdigest(),
                         size_bytes=len(body))
    download = PREFIX + "/exports/" + export_id + "/download"
    allowed = member.get(download)
    assert allowed.status_code == 200 and allowed.content == body and allowed.headers["X-Content-Type-Options"] == "nosniff"
    assert "filename*=UTF-8''" in allowed.headers["Content-Disposition"]
    assert admin.get(download).status_code == 404
    path.write_bytes(b"corrupt bytes")
    assert member.get(download).status_code == 409
    assert member.delete(url).status_code == 204
    assert not path.exists() and member.get(download).status_code == 404


def test_offline_chat_intake_confirm_review_commit_question_and_word(chat):
    library, _, member, admin, _, user_id = chat
    url = _thread(member)
    sent = _send(member, url, "请整理原件", [("合同首页.png", _png(), "image/png")])
    assert sent.status_code == 201, sent.text
    ready = _wait(member, url, "idle")
    quote, = [card["payload"] for item in ready["messages"] for card in item["cards"] if card["kind"] == "ocr_quote"]
    sid = quote["session_id"]
    preview = quote["pages"][0]["preview_url"]
    assert quote["pending_ocr_pages"] == 1
    assert ready["thread"]["pending_ocr"] is True
    listed = member.get(PREFIX + "/threads").json()["threads"]
    assert next(row for row in listed if row["thread_id"] == ready["thread"]["thread_id"])["pending_ocr"] is True
    assert member.get(preview).status_code == 200 and admin.get(preview).status_code == 404
    another = _thread(member)
    assert member.get(preview.replace(url, another, 1)).status_code == 404
    action = url + "/actions"
    blocked = member.post(action, json={"action": "prepare_draft", "payload": {"session_id": sid}})
    assert blocked.status_code == 409, blocked.text
    declined = member.get(url).json()
    assert declined["thread"]["status"] == "idle" and declined["thread"]["pending_ocr"] is True
    assert declined["messages"][-1]["turn_status"] == "error" and declined["messages"][-1]["content"] == ""
    assert any(event == "error" and data["code"] == "OCR_CONFIRMATION_REQUIRED" for _, event, data in _events(member, url))
    with library.db._transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM company_material_versions").fetchone()["n"] == 0

    confirmed = member.post(action, json={"action": "confirm_ocr", "payload": {"session_id": sid}})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["thread"]["pending_ocr"] is False
    draft, = [card["payload"] for item in confirmed.json()["messages"] for card in item["cards"] if card["kind"] == "intake_draft"]
    assert draft["ocr_summary"]["ocr_calls"] == 0
    group, = draft["groups"]
    fields = ("page_id", "include", "name", "page_role", "structured_facts", "valid_from", "valid_through")
    groups = [{**{name: group[name] for name in ("draft_group_id", "action", "target_group_key", "group_title", "category")},
               "items": [{key: item[key] for key in fields} for item in group["items"]]}]
    groups[0]["group_title"] = "归档核对项目"
    groups[0]["items"][0]["name"] = "人工核对的合同首页"
    committed = member.post(action, json={"action": "commit_draft", "payload": {
        "session_id": sid, "draft_revision": draft["draft_revision"], "groups": groups, "mark_human_verified": True,
    }})
    assert committed.status_code == 200, committed.text
    assert any(card["kind"] == "intake_receipt" for message in committed.json()["messages"] for card in message["cards"])
    with library.db._transaction() as connection:
        material = connection.execute("SELECT created_by, group_key, title, source_metadata FROM company_material_versions").fetchone()
        assert material["created_by"] == user_id and material["title"] == "人工核对的合同首页"
        assert material["source_metadata"]["verification_status"] == "human_verified"

    assert _send(member, url, "先问我，再查公司档案").status_code == 201
    waiting = _wait(member, url, "waiting_question")
    pending = waiting["state"]["pending_question"]
    answer = {"answers": [{"id": pending["questions"][0]["id"], "selected": ["业绩档案"]}]}
    assert member.post(f"{url}/questions/{pending['request_id']}/answer", json=answer).status_code == 200
    searched = _wait(member, url, "idle")
    search = next(card["payload"] for item in searched["messages"] for card in item["cards"] if card["kind"] == "search_results")
    assert search["items"][0]["group_key"] == material["group_key"]
    selected = member.post(action, json={"action": "toggle_selection", "payload": {"group_key": material["group_key"]}})
    assert selected.status_code == 200 and selected.json()["state"]["selected_group_keys"] == [material["group_key"]]
    assert _send(member, url, "按默认格式导出 Word").status_code == 201
    exported = _wait(member, url, "idle")
    word = next(card["payload"] for item in exported["messages"] for card in item["cards"] if card["kind"] == "word_download")
    file_url = word["download_url"]
    response = member.get(file_url)
    assert response.status_code == 200 and admin.get(file_url).status_code == 404
    with ZipFile(BytesIO(response.content)) as package:
        assert package.testzip() is None
    assert member.get(url).json() == exported
    assert member.delete(url).status_code == 204
    assert member.get(preview).status_code == 404 and member.get(file_url).status_code == 404
    assert not (library.store.root / "assistant-intake" / sid).exists()
    with library.db._transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM company_material_versions").fetchone()["n"] == 1


def test_only_explicit_user_message_authorizes_current_ocr_and_commit(chat):
    library, app, member, _, _, user_id = chat
    url = _thread(member)
    assert _send(member, url, "请核对扫描文件", [("合同首页.png", _png(), "image/png")]).status_code == 201
    ready = _wait(member, url, "idle")
    thread_id = ready["thread"]["thread_id"]
    sid = ready["state"]["active_intake_session_id"]
    assert sid
    service = app.state.archive_assistant_chat

    assert _send(member, url, "我之前说过确认开始识别吗").status_code == 201
    _wait(member, url, "idle")
    state = service.store.thread(user_id, thread_id)["state_json"]
    assert sid not in state.get("ocr_confirmed_sessions", []) and not state.get("draft_groups")
    assert _send(member, url, "确认开始识别").status_code == 201
    drafted = _wait(member, url, "idle")
    assert drafted["state"]["draft_groups"]
    assert all(card["resolved"] for message in drafted["messages"] for card in message["cards"] if card["kind"] == "ocr_quote")
    assert drafted["thread"]["pending_ocr"] is False

    assert _send(member, url, "我应当确认写入档案库吗").status_code == 201
    _wait(member, url, "idle")
    assert service.store.thread(user_id, thread_id)["state_json"].get("commit_approval") is None
    with library.db._transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM company_material_versions").fetchone()["n"] == 0
    assert _send(member, url, "确认写入档案库").status_code == 201
    finished = _wait(member, url, "idle")
    assert any(card["kind"] == "intake_receipt" for message in finished["messages"] for card in message["cards"])
    assert all(card["resolved"] for message in finished["messages"] for card in message["cards"] if card["kind"] == "intake_draft")
    with library.db._transaction() as connection:
        row = connection.execute("SELECT created_by, source_metadata FROM company_material_versions").fetchone()
        assert row["created_by"] == user_id and row["source_metadata"]["verification_status"] == "auto_indexed"


def test_ocr_deferral_and_exact_approval_with_new_attachment(chat):
    _, app, member, _, _, user_id = chat
    url = _thread(member)
    assert _send(member, url, "先预检", [("第一页.png", _png(), "image/png")]).status_code == 201
    first = _wait(member, url, "idle")
    thread = first["thread"]["thread_id"]
    sid = first["state"]["active_intake_session_id"]
    decline = member.post(url + "/actions", json={"action": "reject_ocr", "payload": {"session_id": sid}})
    assert decline.status_code == 200 and decline.json()["thread"]["pending_ocr"] is False
    assert next(card for message in decline.json()["messages"] for card in message["cards"] if card["kind"] == "ocr_quote")["resolved"]
    store = app.state.archive_assistant_chat.store
    aid = store.thread(user_id, thread)["state_json"]["staged_uploads"][0]
    lease = store.acquire_turn(user_id, thread)
    try:
        _, run, _ = store.begin(user_id, thread, content="确认开始识别", attachments=[aid], approve_text=approve_text)
        assert not store.thread(user_id, thread)["state_json"].get("ocr_confirmed_sessions")
        invoke_tool(store.library, user_id, thread, "intake_inspect_uploads", {"attachment_ids": [aid["attachment_id"]]})
        store.finish(user_id, thread, run["message_id"], "completed")
    finally:
        lease.close()
    assert member.get(url).json()["thread"]["pending_ocr"] is False
    assert _send(member, url, "确认开始识别").status_code == 201
    assert _wait(member, url, "idle")["state"]["draft_groups"]


def test_export_action_from_previous_reference_card_cannot_use_new_template(chat):
    _, _, member, _, _, _ = chat
    url = _thread(member)

    def add_template(caption):
        document = Document()
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text, table.cell(0, 1).text = "项目名称", caption
        output = BytesIO()
        document.save(output)
        assert _send(member, url, "请解析参考表", [(caption + ".docx", output.getvalue(),
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]).status_code == 201
        return _wait(member, url, "idle")["state"]["active_template"]["template_id"]

    first = add_template("业主")
    second = add_template("签订年份")
    assert first != second
    old = member.post(url + "/actions", json={"action": "export_word", "card_id": "mapping-" + first,
                                                "payload": {"mode": "template"}})
    valid = member.post(url + "/actions", json={"action": "export_word", "card_id": "mapping-" + second,
                                                  "payload": {"mode": "template"}})
    assert old.status_code == 409 and old.json()["error"]["code"] == "template_changed"
    assert valid.status_code == 409 and valid.json()["error"]["code"] == "selection_required"


def test_archive_search_hides_results_card_by_default_and_shows_only_on_request(chat, archive_db):
    library, app, member, _, _, user_id = chat
    _, admin_id, _ = archive_db
    from company_bid.platform.library_m3 import MaterialWrite
    from company_bid.platform.uploads import IncomingFile

    raw = _png()
    path = library.store.root / "seed-perf.png"
    path.write_bytes(raw)
    incoming = IncomingFile(temporary=path, filename="合同首页.png", sha256=sha256(raw).hexdigest(), size_bytes=len(raw))
    library.add_material(admin_id, incoming, MaterialWrite(
        name="阴保整改合同首页", category="performance_contract", status="active",
        group_key="perf-card-optin", group_title="西部管道阴保整改项目",
        structured_facts={"client_name": "国家管网", "signed_year": "2024", "contract_amount_wan": 80},
    ))

    url = _thread(member)
    thread_id = url.rsplit("/", 1)[-1]
    store = app.state.archive_assistant_chat.store

    # Default archive_search (show_card omitted -> False) must NOT push a search_results card.
    lease = store.acquire_turn(user_id, thread_id)
    try:
        _, run, _ = store.begin(user_id, thread_id, content="找阴保整改合同")
        res = invoke_tool(library, user_id, thread_id, "archive_search", {"keywords": ["阴保整改"]})
        store.finish(user_id, thread_id, run["message_id"], "completed")
    finally:
        lease.close()
    assert res["total"] == 1 and res["card_shown"] is False
    detail = member.get(url).json()
    assert not any(card["kind"] == "search_results" for m in detail["messages"] for card in m["cards"])

    # On-demand archive_show_results_card reuses last_search and pushes the card cleanly.
    lease = store.acquire_turn(user_id, thread_id)
    try:
        _, run, _ = store.begin(user_id, thread_id, content="把资料套表发给我")
        shown = invoke_tool(library, user_id, thread_id, "archive_show_results_card", {})
        store.finish(user_id, thread_id, run["message_id"], "completed")
    finally:
        lease.close()
    assert shown["card_shown"] is True and shown["total"] == 1
    detail = member.get(url).json()
    cards = [card for m in detail["messages"] for card in m["cards"] if card["kind"] == "search_results"]
    assert len(cards) == 1
    assert cards[0]["payload"]["items"][0]["group_key"] == "perf-card-optin"
    assert "show_card" not in cards[0]["payload"]["plan"]

    # Explicit archive_search(show_card=True) also pushes the card without leaking show_card into plan.
    lease = store.acquire_turn(user_id, thread_id)
    try:
        _, run, _ = store.begin(user_id, thread_id, content="找阴保整改合同并给我资料套表")
        explicit = invoke_tool(library, user_id, thread_id, "archive_search", {"keywords": ["阴保整改"], "show_card": True})
        store.finish(user_id, thread_id, run["message_id"], "completed")
    finally:
        lease.close()
    assert explicit["card_shown"] is True
    detail = member.get(url).json()
    cards = [card for m in detail["messages"] for card in m["cards"] if card["kind"] == "search_results"]
    assert len(cards) == 2 and "show_card" not in cards[-1]["payload"]["plan"]


def test_tool_step_summaries_expose_search_criteria_hybrid_mode_and_tristate():
    from company_bid.platform.archive_assistant_runtime import _call_summary, _result_summary

    call_hint = _call_summary("archive_search", json.dumps({
        "categories": ["performance_contract"],
        "keywords": ["管道外防腐", "排流整改"],
        "min_amount_wan": 50,
        "require_flags": ["has_invoice"],
    }, ensure_ascii=False))
    assert "业绩合同与验收" in call_hint
    assert "管道外防腐、排流整改" in call_hint
    assert "≥50万元" in call_hint
    assert "含发票" in call_hint

    done_summary = _result_summary("archive_search", {
        "plan": {
            "categories": ["performance_contract"],
            "keywords": ["管道外防腐"],
            "min_amount_wan": 50,
        },
        "total": 6,
        "confirmed_total": 2,
        "needs_verification_total": 4,
        "excluded_count": 5,
        "card_shown": False,
        "items": [{"match_source": "lexical+semantic"}, {"match_source": "lexical"}],
    }, call_hint)
    assert "命中 6 套" in done_summary
    assert "确认 2 / 待核 4 / 排除 5" in done_summary
    assert "语义+字面混合检索" in done_summary
    assert "已展示套表卡片" not in done_summary

    pers_summary = _result_summary("archive_search", {
        "plan": {"categories": ["personnel_social_security"], "dispatch_filter": "prefer_available"},
        "total": 3,
        "confirmed_total": 3,
        "needs_verification_total": 0,
        "excluded_count": 1,
        "items": [{"match_source": "semantic", "dispatch_warning": "当前在建：XX项目"}],
    })
    assert "含在建警示 1" in pers_summary
    assert "语义+字面混合检索" in pers_summary

    assert "业绩 12" in _result_summary("archive_overview", {
        "total_groups": 31, "categories": {"performance_contract": 12, "personnel_social_security": 8},
    })
    assert "2 套原件（共 5 页）" in _result_summary("archive_get_group_detail", {
        "items": [{"materials": [1, 2]}, {"materials": [3, 4, 5]}],
    })
    assert "已在底部展示 4 套" in _result_summary("archive_show_results_card", {"total": 4})
