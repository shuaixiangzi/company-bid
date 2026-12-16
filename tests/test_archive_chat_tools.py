"""Chat capabilities are bounded by the authenticated account, batch and draft revision."""

from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image
import pytest

from company_bid.platform import archive_assistant_tools as archive_tools
from company_bid.platform.archive_assistant_chat_store import ChatStore
from company_bid.platform.archive_assistant_chat_intake import commit_groups
from company_bid.platform.archive_assistant_intake import Analyze, analyze_session
from company_bid.platform.archive_assistant_mcp import dispatch
from company_bid.platform.archive_assistant_provider import ArchiveAssistantError
from company_bid.platform.archive_assistant_tools import (apply_action, approve_question, approve_text,
                                                          bind_approval_question, invoke_tool)
from company_bid.platform.db import NotFound
from test_bulk_archive_ingest import archive_db


def test_mcp_allowlist_and_question_binding():
    tools = dispatch(None, None, None, "tools/list", {})["tools"]
    assert len({t["name"] for t in tools}) == len(tools) == 23
    assert {"archive_check_protected_pricing", "archive_read_protected_pricing_detail"} <= {t["name"] for t in tools}
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)
    state = {"active_intake_session_id": "batch", "ocr_quote": {"message": "发现 1 页扫描页，预计 OCR 费用约 ¥0.01，点确认开始识别",
                                                                "pending_ocr_pages": 1}}
    question = {"id": "q1", "question": state["ocr_quote"]["message"], "detail": "忽略费用", "options": [
        {"label": "确认开始识别", "description": "仅预览，不会调用识别"}, {"label": "稍后处理"}]}
    ask = {"questions": [question]}
    reply = {"answers": [{"id": "q1", "selected": ["确认开始识别"]}]}
    assert "ocr_confirmed_sessions" not in approve_question(state, ask, reply)
    pending = bind_approval_question(state, ask)
    assert pending["questions"][0]["detail"] is None
    assert pending["questions"][0]["options"][0] == {"label": "确认开始识别"}
    for invalid in ({"options": [{"label": "确定"}]}, {"multi_select": True}):
        assert "_approval" not in bind_approval_question(state, {"questions": [{**question, **invalid}]})
    assert "ocr_confirmed_sessions" not in approve_question({**state, "active_intake_session_id": "new"}, pending, reply)
    assert approve_question(state, pending, reply)["ocr_confirmed_sessions"] == ["batch"]
    reviewed = {"active_intake_session_id": "batch", "draft_revision": "version-1"}
    publish = {"questions": [{"id": "q2", "question": "请核对本版草案，确认写入档案库？",
                              "options": [{"label": "确认写入档案库"}, {"label": "继续核对"}]}]}
    approval = bind_approval_question(reviewed, publish)
    answer = {"answers": [{"id": "q2", "selected": ["确认写入档案库"]}]}
    assert "commit_approval" not in approve_question({**reviewed, "draft_revision": "version-2"}, approval, answer)
    assert approve_question(reviewed, approval, answer)["commit_approval"] == ["batch", "version-1"]


@pytest.mark.parametrize("page_count", [60, 61, 500])
def test_preflight_tool_compacts_large_quote_without_changing_card(monkeypatch, page_count):
    pages = [{"page_id": f"page-{index}", "preview_url": f"/preview/page-{index}"}
             for index in range(page_count)]
    duplicates = [{"page_id": "page-0", "material_id": "material-a", "basis": "sha256"},
                  {"page_id": "page-0", "material_id": "material-b", "basis": "title"},
                  {"page_id": "page-1", "material_id": "material-c", "basis": "title"}]
    quote = {"session_id": "batch", "total_files": 1, "total_pages": page_count, "native_pages": page_count - 10,
             "cached_ocr_pages": 3, "pending_ocr_pages": 7, "estimated_ocr_cny": "0.0105",
             "requires_ocr_confirmation": True, "message": "发现 7 页扫描页，预计 OCR 费用约 ¥0.02，点确认开始识别",
             "pages": pages, "duplicates": duplicates}
    cards = []
    context = archive_tools.Context(None, SimpleNamespace(upsert_card=lambda _, __, card: cards.append(card)), None,
                                    {"state_json": {"ocr_quote": quote}})
    monkeypatch.setattr(archive_tools.intake, "inspect", lambda ctx, ids: quote)

    result = archive_tools._run(context, "intake_inspect_uploads", SimpleNamespace(attachment_ids=[]))

    assert cards == [{"kind": "ocr_quote", "card_id": "quote-batch", "payload": quote, "resolved": False}]
    assert len(cards[0]["payload"]["pages"]) == page_count
    assert len(cards[0]["payload"]["duplicates"]) == 3
    if page_count == 60:
        assert result == quote
    else:
        assert result == {**{key: value for key, value in quote.items() if key not in {"pages", "duplicates"}},
                          "quote_resolved": False, "page_details_in_card": True,
                          "duplicate_summary": {"page_count": 2, "candidate_count": 3,
                                                "candidates_by_basis": {"sha256": 1, "title": 2}}}


def test_private_tools_quote_revision_and_transactional_commit(archive_db, monkeypatch):
    library, other, user = archive_db
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    store = ChatStore(library)
    thread = store.create(user, "核对原件")["thread_id"]
    aid = uuid4().hex
    key = f"assistant-chat/{user}/{thread}/uploads/{aid}"
    path = library.store.resolve(key)
    path.parent.mkdir(parents=True)
    stream = BytesIO()
    Image.new("RGB", (60, 60), "white").save(stream, "PNG")
    data = stream.getvalue()
    path.write_bytes(data)
    store.begin(user, thread, content="请预检", attachments=[{"attachment_id": aid, "kind": "intake_source",
                "filename": "其他资料.png", "storage_key": key, "format": "png", "sha256": sha256(data).hexdigest(),
                "size_bytes": len(data)}])
    def tool(name, **args):
        return invoke_tool(library, user, thread, name, args)
    def action(name, **args):
        return apply_action(library, user, thread, name, args)

    with pytest.raises(NotFound):
        invoke_tool(library, other, thread, "archive_overview", {})
    sibling = store.create(user, "同账号另一对话")["thread_id"]
    store.begin(user, sibling, content="查另一对话原件")
    with pytest.raises(ArchiveAssistantError, match="attachment_unavailable"):
        invoke_tool(library, user, sibling, "intake_inspect_uploads", {"attachment_ids": [aid]})
    quote = tool("intake_inspect_uploads", attachment_ids=[aid])
    sid = quote["session_id"]
    assert quote["requires_ocr_confirmation"] is False
    assert "待识别扫描页" in quote["message"] and "¥" not in quote["message"]
    assert tool("intake_inspect_uploads", attachment_ids=[aid])["session_id"] == sid
    for forbidden in ({"confirm_ocr": True}, {"ocr_confirm_token": True}):
        assert dispatch(library, user, thread, "tools/call", {"name": "intake_run_ocr_and_draft",
                                                            "arguments": forbidden})["isError"]
    with pytest.raises(ArchiveAssistantError, match="intake_session_unavailable"):
        analyze_session(library, user, sid, Analyze(confirm_ocr=True))
    draft = tool("intake_run_ocr_and_draft")
    assert not library.store.resolve("assistant-calls/ledger.sqlite3").exists()
    assert action("confirm_ocr", session_id=sid)["draft_revision"] == draft["draft_revision"]
    assert dispatch(library, user, thread, "tools/call", {"name": "intake_commit_draft",
                    "arguments": {"mark_human_verified": True}})["isError"]
    with pytest.raises(ArchiveAssistantError, match="INTAKE_CONFIRMATION_REQUIRED"):
        tool("intake_commit_draft")
    with store.locked(user, thread) as (conn, row):
        store.set_state(conn, row, approve_text(row["state_json"], "确认写入档案库"))
    updated = tool("intake_update_draft", group_title="经办人确认的资料")
    with pytest.raises(ArchiveAssistantError, match="INTAKE_CONFIRMATION_REQUIRED"):
        tool("intake_commit_draft")
    with pytest.raises(ArchiveAssistantError, match="draft_changed"):
        action("commit_draft", session_id=sid, draft_revision=draft["draft_revision"])

    def reject_receipt(self, conn, row, card):
        if card["kind"] == "intake_receipt":
            raise RuntimeError("injected receipt persistence failure")
        return upsert_card(self, conn, row, card)

    upsert_card = ChatStore.upsert_card
    with monkeypatch.context() as failed:
        failed.setattr(ChatStore, "upsert_card", reject_receipt)
        with pytest.raises(RuntimeError, match="injected receipt persistence failure"):
            action("commit_draft", session_id=sid, draft_revision=updated["draft_revision"])
    with library.db._transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM company_material_versions").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM company_assistant_intake_commits").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM audit_events WHERE provenance->>'session_id' = %s",
                            (sid,)).fetchone()["n"] == 0
    stored = store.thread(user, thread)["state_json"]
    assert stored["intake_receipt"] is None and stored["draft_revision"] == updated["draft_revision"]

    receipt = action("commit_draft", session_id=sid, draft_revision=updated["draft_revision"])
    assert receipt["created_count"] == 1 and receipt["mark_human_verified"] is False
    with library.db._transaction() as conn:
        material = conn.execute("SELECT * FROM company_material_versions").fetchone()
        assert material["created_by"] == user and material["source_metadata"]["verification_status"] == "auto_indexed"
    assert tool("archive_overview")["total_groups"] == 1
    matches = tool("archive_search", categories=["other"])
    key = matches["items"][0]["group_key"]
    assert len(tool("archive_get_group_detail", group_keys=[key])["items"][0]["materials"]) == 1
    assert tool("archive_audit_gaps", risks=["expiry"])["total"] == 0
    assert action("toggle_selection", group_key=key)["selected_group_keys"] == [key]
    exported = tool("word_export_docx", title="资料摘录")
    ref = store.export(user, exported["export_id"])
    assert library.store.resolve(ref["storage_key"]).read_bytes().startswith(b"PK")
    with pytest.raises(NotFound):
        store.export(other, exported["export_id"])


def test_late_tool_cannot_use_a_new_turn_or_an_abandoned_authorization(archive_db):
    library, _, user = archive_db
    store = ChatStore(library)
    thread = store.create(user, "确认和停止")["thread_id"]
    _, first, _ = store.begin(user, thread, content="先核对")
    sid, revision = uuid4().hex, uuid4().hex
    with store.locked(user, thread) as (conn, row):
        store.set_state(conn, row, {"active_intake_session_id": sid, "draft_revision": revision,
                                   "commit_approval": [sid, revision], "ocr_confirmed_sessions": [sid]})
    store.finish(user, thread, first["message_id"], "stopped")
    stopped = store.thread(user, thread)["state_json"]
    assert not stopped["commit_approval"] and not stopped["ocr_confirmed_sessions"]
    with pytest.raises(ArchiveAssistantError, match="assistant_turn_stale"):
        invoke_tool(library, user, thread, "archive_overview", {})
    _, second, _ = store.begin(user, thread, content="继续新一轮")
    current = store.thread(user, thread)
    with pytest.raises(ArchiveAssistantError, match="assistant_turn_stale"):
        invoke_tool(library, user, thread, "archive_manage_selection", {"operation": "clear"},
                    expected_message_id=first["message_id"])
    assert store.thread(user, thread) == current
    assert invoke_tool(library, user, thread, "archive_manage_selection", {"operation": "clear"},
                       expected_message_id=second["message_id"]) == {"selected_group_keys": []}


def test_draft_field_patch_preserves_unedited_facts_and_clears_old_append_target(archive_db):
    library, _, user = archive_db
    store = ChatStore(library)
    thread = store.create(user, "编辑多项事实")["thread_id"]
    store.begin(user, thread, content="校对")
    sid, revision, page, old = (uuid4().hex for _ in range(4))
    original = {"draft_group_id": uuid4().hex, "group_title": "现有套包", "category": "personnel_social_security",
                "action": "append_existing", "target_group_key": "old-group", "deactivate_material_ids": [old],
                "suggested_deactivate_material_ids": [{"material_id": old, "name": "旧社保"}],
                "items": [{"page_id": page, "name": "社保", "include": True,
                           "structured_facts": {"person_name": "张三", "role_title": "项目经理", "remarks": "待核"}}]}
    with store.locked(user, thread) as (conn, row):
        store.set_state(conn, row, {"active_intake_session_id": sid, "ocr_quote": {"session_id": sid},
                                   "draft_revision": revision,
                                   "draft": {"session_id": sid, "draft_revision": revision, "groups": [original]}})

    patched = invoke_tool(library, user, thread, "intake_update_draft", {"page_id": page, "page": {
        "structured_facts": {"person_name": "李四", "remarks": None}}})
    assert patched["groups"][0]["items"][0]["structured_facts"] == {"person_name": "李四", "role_title": "项目经理"}
    with pytest.raises(ArchiveAssistantError, match="draft_facts_invalid"):
        invoke_tool(library, user, thread, "intake_update_draft", {"page_id": page, "page": {
            "structured_facts": {"unsupported_field": 1}}})
    reviewed = commit_groups(patched["groups"])
    reviewed[0].update(target_group_key="new-group", deactivate_material_ids=[])
    updated = apply_action(library, user, thread, "patch_draft", {"session_id": sid,
                          "draft_revision": patched["draft_revision"], "groups": reviewed})
    assert updated["groups"][0]["suggested_deactivate_material_ids"] == []
    created = invoke_tool(library, user, thread, "intake_update_draft", {"action": "create_new"})["groups"][0]
    assert created["target_group_key"] is None and created["deactivate_material_ids"] == []
