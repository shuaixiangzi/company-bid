import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from company_bid.platform import archive_assistant_runtime as runtime, archive_assistant_sdk as sdk
from company_bid.platform.archive_assistant_provider import ArchiveAssistantError
from company_bid.storage import LocalStore


USER, THREAD = "a" * 32, "b" * 32
SECRET = "fixture-key-not-valid-for-external-use"


def test_offline_question_can_suspend_answer_and_stop(monkeypatch, tmp_path):
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    calls = []

    async def invoke(user, thread, name, arguments):
        assert (user, thread) == (USER, THREAD)
        calls.append((name, arguments))
        return {}

    async def scenario():
        manager = runtime.ArchiveAssistantRuntime(SimpleNamespace(store=LocalStore(tmp_path)), offline_tool=invoke)
        events, question = [], asyncio.Event()

        async def emit(kind, data):
            events.append((kind, data))
            if kind == "question":
                question.set()

        try:
            task = asyncio.create_task(manager.run_turn(USER, THREAD, "先问我选择哪类档案", [], emit))
            await asyncio.wait_for(question.wait(), timeout=3)
            assert not task.done()
            request = events[-1][1]["request_id"]
            with pytest.raises(ArchiveAssistantError, match="assistant_answer_invalid"):
                await manager.answer(USER, THREAD, request, {"answers": [{"id": "choice", "selected": ["外部值"]}]})
            await manager.answer(USER, THREAD, request, {"answers": [{"id": "choice", "selected": ["业绩档案"]}]})
            await task
            assert [item[0] for item in calls] == ["archive_overview", "archive_search"]
            assert calls[-1][1]["categories"] == ["performance_contract"]
            question.clear()
            task = asyncio.create_task(manager.run_turn(USER, THREAD, "先问我", [], emit))
            await asyncio.wait_for(question.wait(), timeout=3)
            await manager.cancel(USER, THREAD)
            with pytest.raises(runtime.AssistantRuntimeStopped):
                await task
            assert events[-1][0] == "question_cancelled"
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_offline_uses_current_attachment_ids_and_auto_runs_ocr_draft(monkeypatch, tmp_path):
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    calls, events = [], []

    async def invoke(user, thread, name, arguments):
        calls.append((name, arguments))
        if name == "intake_inspect_uploads":
            return {
                "pending_ocr_pages": 1,
                "requires_ocr_confirmation": False,
                "message": "已完成预检查重：共 1 页，含 1 页待识别扫描页，可直接识别并生成草案。",
            }
        assert name == "intake_run_ocr_and_draft"
        return {"session_id": "s" * 32, "draft_revision": "r1", "groups": []}

    async def emit(kind, data):
        events.append((kind, data))

    async def scenario():
        manager = runtime.ArchiveAssistantRuntime(SimpleNamespace(store=LocalStore(tmp_path)), offline_tool=invoke)
        attachment = {"attachment_id": "c" * 32, "filename": "工程合同.pdf", "kind": "intake_source"}
        await manager.run_turn(USER, THREAD, "入库", [attachment], emit)
        assert calls == [
            ("intake_inspect_uploads", {"attachment_ids": [attachment["attachment_id"]]}),
            ("intake_run_ocr_and_draft", {}),
        ]
        assert [kind for kind, _ in events] == ["tool_start", "tool_end", "tool_start", "tool_end", "assistant_segment"]
        assert "核对" in events[-1][1]["text"]
        await manager.close()

    asyncio.run(scenario())


def test_sdk_process_reverse_question_redaction_idle_resume_and_stop(monkeypatch, tmp_path):
    script = r'''
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
sid = sys.argv[2]
def send(**frame):
    print(json.dumps({'jsonrpc':'2.0', **frame}), flush=True)
def event(kind, data):
    send(method='session.event', params={'sessionId':sid, 'event':{'type':kind, 'data':data}})
wait_id = None
answered = False
for line in sys.stdin:
    frame = json.loads(line)
    ident, method = frame.get('id'), frame.get('method')
    if method == 'initialize':
        assert frame['params']['capabilities']['userQuestions'] is True
        send(id=ident, result={'serverInfo':{'name':'deepseek-harness-sdk-runtime'}})
    elif method == 'session/resume':
        send(id=ident, result={})
    elif method == 'session/prompt':
        session = root / 'home/dsh/sessions/workspace' / sid / 'session.jsonl'
        session.parent.mkdir(parents=True, exist_ok=True)
        session.touch()
        send(id=ident, result={'messageId':'prompt'})
        event('turn/start', {'turn':1})
        event('tool/call', {'name':'ask_user_question', 'callId':'fixture-tool', 'arguments':'private'})
        send(id='reverse', method='user-question/ask', params={'requestId':'c'*32, 'sessionId':sid,
             'questions':[{'id':'q','question':'Choose','options':[{'label':'A'}]}]})
    elif ident == 'reverse':
        answered = True
        assert frame['result']['answers'][0]['selected'] == ['A']
        event('tool/result', {'message':{'toolCallId':'fixture-tool','isError':False}})
        event('assistant/message', {'message':{'content':[{'type':'text','text':'fixture-key-not-valid-for-external-use'}]}})
        event('turn/end', {'reason':{'kind':'completed'}})
        if wait_id:
            send(id=wait_id, result={})
    elif method == 'session/wait':
        wait_id = ident
        if answered:
            send(id=wait_id, result={})
    elif method == 'shutdown':
        send(id=ident, result={})
        break
'''

    def setup(_library, user, thread, directory):
        assert user == USER
        return [sys.executable, "-B", "-u", "-c", script, str(directory), thread], directory, dict(os.environ), [SECRET]

    monkeypatch.setattr(sdk, "_setup", setup)
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")

    async def scenario():
        manager = runtime.ArchiveAssistantRuntime(SimpleNamespace(store=LocalStore(tmp_path)), idle_seconds=.1, timeout_seconds=5)
        events, ready = [], asyncio.Event()

        async def emit(kind, data):
            events.append((kind, data))
            if kind == "question":
                ready.set()

        async def prompt():
            ready.clear()
            task = asyncio.create_task(manager.run_turn(USER, THREAD, "档案", [], emit))
            await asyncio.wait_for(ready.wait(), timeout=3)
            return task

        try:
            task = await prompt()
            await manager.answer(USER, THREAD, "c" * 32, {"answers": [{"id": "q", "selected": ["A"]}]})
            await task
            assert ("assistant_segment", {"text": "[已隐藏]", "append": True}) in events
            for _ in range(200):
                if not manager._sessions:
                    break
                await asyncio.sleep(.01)
            assert not manager._sessions
            task = await prompt()
            await manager.cancel(USER, THREAD)
            with pytest.raises(runtime.AssistantRuntimeStopped):
                await task
            trace = (tmp_path / "assistant-chat" / USER / THREAD / "protocol-trace.jsonl").read_text(encoding="utf-8")
            assert '"runtime_resumed"' in trace and '"graceful":true' in trace
            assert SECRET not in trace and '"arguments"' not in trace
            assert events[-1][0] == "question_cancelled"
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_overlay_exposes_only_named_environment_references(tmp_path):
    raw = sdk.overlay(USER, THREAD, tmp_path)
    assert 'name => process.env[name]' in raw
    assert 'user-questions' in raw and 'tool-ask-user' in raw and 'archive_assistant_mcp' in raw
    for plugin in (*sdk.DISABLED_PLUGINS,):
        assert f"- id: {plugin}\n  disabled: true" in raw
    assert SECRET not in raw and 'serverName: archive' in raw


def test_current_work_state_supersedes_old_history_without_private_fields():
    attachment = {"attachment_id": "file", "filename": "参考.docx", "kind": "reference_docx", "storage_key": SECRET}
    state = {"selected_group_keys": [], "active_intake_session_id": "batch", "ocr_confirmed_sessions": ["batch"],
             "draft_revision": "old-revision", "draft_groups": [{"group_title": "更新后的名称", "category": "other",
              "items": [{"page_id": "page-1", "name": "更正页", "structured_facts": {"private": SECRET}}]}],
             "active_template": {"template_id": "template", "table_index": 2, "fields": ["seq"], "storage_key": SECRET},
             "intake_receipt": {"created_count": 1, "private": SECRET}, "commit_approval": SECRET}
    context = runtime._attachment_context([attachment], state)
    data = json.loads(context[context.index("{"):])
    assert data["selected_group_keys"] == [] and data["ocr_confirmed"] is True and data["intake_committed"] is True
    assert data["draft_groups"][0]["pages"] == [{"page_id": "page-1", "name": "更正页", "include": True}]
    assert data["template"]["table_index"] == 2 and data["template"]["fields"] == ["seq"]
    assert SECRET not in context and "commit_approval" not in data


def test_sdk_usage_requires_a_matching_terminal_stream_receipt():
    usage = {"inputTokens": 30, "outputTokens": 5, "cacheReadTokens": 3, "totalTokens": 38}
    data = {"usage": usage, "stream": [{"chunk": {"type": "usage", "usage": usage}},
                                        {"chunk": {"type": "finish", "reason": {"kind": "tool-calls"}}}]}
    assert sdk.sdk_terminal_receipt(data) == {"usage": {"input_tokens": 30, "output_tokens": 5,
         "cache_read_input_tokens": 3, "cache_creation_input_tokens": 0, "total_tokens": 38}, "stop_reason": "tool_use"}
    assert sdk.sdk_terminal_receipt({**data, "interrupted": True}) is None
    assert sdk.sdk_terminal_receipt({**data, "stream": data["stream"][:1]}) is None
    assert sdk.sdk_terminal_receipt({**data, "usage": {**usage, "totalTokens": 37}}) is None
