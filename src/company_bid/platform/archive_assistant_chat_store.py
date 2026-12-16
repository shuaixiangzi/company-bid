"""Private conversation history, state, and durable browser events."""

from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

from psycopg.types.json import Jsonb

from .archive_assistant_provider import ArchiveAssistantError
from .db import NotFound


PREFIX = "/company/assistant/chat"
BUSY = frozenset({"running", "waiting_question"})
_STATE_FIELDS = ("selected_group_keys", "active_intake_session_id", "last_search", "active_template",
                 "draft_groups", "pending_question", "allow_protected_pricing_detail")
_PRIVATE_KEYS = frozenset({"path", "storage_key", "owner_user_id", "ocr_confirm_token", "approval_token"})


def _public_value(value):
    if isinstance(value, dict):
        return {key: _public_value(item) for key, item in value.items()
                if key not in _PRIVATE_KEYS and not key.startswith("_")}
    if isinstance(value, list):
        return [_public_value(item) for item in value]
    return value


def public_state(state):
    result = {name: _public_value(state.get(name)) for name in _STATE_FIELDS}
    result["selected_group_keys"] = result["selected_group_keys"] or []
    result["draft_groups"] = result["draft_groups"] or []
    result["allow_protected_pricing_detail"] = bool(result.get("allow_protected_pricing_detail") is True)
    if result["pending_question"] is not None:
        result["pending_question"] = _question_view(result["pending_question"])
    return result


def public_attachment(thread_id, item):
    attachment_id = item["attachment_id"]
    return {**{key: item[key] for key in ("attachment_id", "filename", "kind", "format", "size_bytes")},
            "download_url": f"{PREFIX}/threads/{thread_id}/attachments/{attachment_id}/download"}


def thread_summary(row):
    state = row["state_json"]
    quote = state.get("ocr_quote") or {}
    return {**{key: row[key] for key in ("thread_id", "title", "status", "created_at", "updated_at")},
            "selected_count": len(state.get("selected_group_keys") or []),
            "allow_protected_pricing_detail": bool(state.get("allow_protected_pricing_detail") is True),
            "pending_ocr": bool(quote.get("requires_ocr_confirmation") and quote.get("pending_ocr_pages")
                                and quote.get("session_id") == state.get("active_intake_session_id")
                                and not state.get("draft") and not state.get("ocr_declined"))}


def message_view(row):
    return {**{key: row[key] for key in ("message_id", "seq", "role", "content", "turn_status", "created_at")},
            "attachments": [public_attachment(row["thread_id"], item) for item in row["attachments_json"]],
            "tool_steps": row["tool_steps_json"], "cards": row["cards_json"]}


def _lock_key(thread_id):
    return int.from_bytes(sha256(f"archive-assistant-chat:{thread_id}".encode()).digest()[:8], "big", signed=True)


def _question_view(pending):
    return {key: pending[key] for key in ("request_id", "questions")}


def busy():
    return ArchiveAssistantError(409, "assistant_thread_busy", "当前对话仍在处理，请先等本轮结束。")


class ChatStore:
    def __init__(self, library):
        self.library = library
        self.db = library.db

    @staticmethod
    def _read(connection, user_id, thread_id, *, lock=False):
        query = "SELECT * FROM archive_assistant_threads WHERE owner_user_id = %s AND thread_id = %s"
        row = connection.execute(query + (" FOR UPDATE" if lock else ""), (user_id, thread_id)).fetchone()
        if row is None:
            raise NotFound()
        return row

    @contextmanager
    def locked(self, user_id, thread_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            yield connection, self._read(connection, user_id, thread_id, lock=True)

    def thread(self, user_id, thread_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            return self._read(connection, user_id, thread_id)

    def owns_intake_session(self, user_id, thread_id, session_id) -> bool:
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            row = connection.execute(
                """SELECT (jsonb_typeof(state_json->'owned_intake_sessions') = 'array'
                           AND (state_json->'owned_intake_sessions') @> %s) AS owned
                   FROM archive_assistant_threads
                   WHERE owner_user_id = %s AND thread_id = %s""",
                (Jsonb([session_id]), user_id, thread_id),
            ).fetchone()
            if row is None:
                raise NotFound()
            return bool(row["owned"])

    def acquire_turn(self, user_id, thread_id):
        self.thread(user_id, thread_id)
        connection = self.db.connect()
        connection.autocommit = True
        try:
            locked = connection.execute("SELECT pg_try_advisory_lock(%s) AS ok", (_lock_key(thread_id),)).fetchone()["ok"]
            if not locked:
                raise busy()
            return connection
        except BaseException:
            connection.close()
            raise

    def create(self, user_id, title):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            row = connection.execute("""INSERT INTO archive_assistant_threads (thread_id, owner_user_id, title)
                VALUES (%s,%s,%s) RETURNING *""", (uuid4().hex, user_id, title)).fetchone()
            return thread_summary(row)

    def list(self, user_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            rows = connection.execute("""SELECT thread_id, title, status, created_at, updated_at,
                jsonb_build_object(
                    'selected_group_keys', state_json->'selected_group_keys',
                    'active_intake_session_id', state_json->'active_intake_session_id',
                    'ocr_quote', CASE WHEN jsonb_typeof(state_json->'ocr_quote') = 'object'
                                      THEN jsonb_build_object(
                                          'requires_ocr_confirmation', state_json->'ocr_quote'->'requires_ocr_confirmation',
                                          'pending_ocr_pages', state_json->'ocr_quote'->'pending_ocr_pages',
                                          'session_id', state_json->'ocr_quote'->'session_id'
                                      ) ELSE NULL END,
                    'draft', CASE WHEN state_json->'draft' IS NOT NULL
                                       AND state_json->'draft' NOT IN ('null'::jsonb, '{}'::jsonb, '[]'::jsonb, '""'::jsonb, 'false'::jsonb, '0'::jsonb)
                                  THEN 'true'::jsonb ELSE 'false'::jsonb END,
                    'ocr_declined', state_json->'ocr_declined',
                    'allow_protected_pricing_detail', state_json->'allow_protected_pricing_detail'
                ) AS state_json
                FROM archive_assistant_threads WHERE owner_user_id = %s
                ORDER BY updated_at DESC, thread_id""", (user_id,)).fetchall()
        for index, row in enumerate(rows):
            if row["status"] in BUSY:
                rows[index] = self.recover(user_id, row["thread_id"])
        return [thread_summary(row) for row in rows]

    def rename(self, user_id, thread_id, title):
        with self.locked(user_id, thread_id) as (connection, _row):
            return thread_summary(connection.execute("""UPDATE archive_assistant_threads SET title = %s,
                updated_at = clock_timestamp() WHERE thread_id = %s RETURNING *""", (title, thread_id)).fetchone())

    def set_pricing_access(self, user_id, thread_id, allowed: bool):
        with self.locked(user_id, thread_id) as (connection, row):
            state = dict(row["state_json"] or {})
            state["allow_protected_pricing_detail"] = bool(allowed)
            connection.execute(
                """UPDATE archive_assistant_threads SET state_json = %s, updated_at = clock_timestamp()
                   WHERE thread_id = %s""",
                (Jsonb(state), thread_id),
            )
            self.db._audit(
                connection,
                "company.archive.pricing_access.enabled" if allowed else "company.archive.pricing_access.disabled",
                actor_id=user_id,
            )
            row["state_json"] = state
            return public_state(state)

    def delete(self, user_id, thread_id):
        with self.locked(user_id, thread_id) as (connection, row):
            connection.execute("DELETE FROM archive_assistant_threads WHERE thread_id = %s", (thread_id,))
            return row["state_json"]

    def _message(self, connection, row, role, content="", attachments=(), *, status="completed"):
        thread_id = row["thread_id"]
        return connection.execute("""INSERT INTO archive_assistant_messages
            (message_id, thread_id, seq, role, content, attachments_json, turn_status)
            SELECT %s,%s,coalesce(max(seq),0)+1,%s,%s,%s,%s FROM archive_assistant_messages WHERE thread_id = %s RETURNING *""",
            (uuid4().hex, thread_id, role, content, Jsonb(list(attachments)), status, thread_id)).fetchone()

    def event(self, connection, row, kind, fields, *, message_id=None):
        message_id = message_id or row["active_message_id"]
        if message_id is None:
            return
        thread_id = row["thread_id"]
        cursor = connection.execute("""UPDATE archive_assistant_threads SET event_cursor = event_cursor + 1,
            updated_at = clock_timestamp() WHERE thread_id = %s RETURNING event_cursor""", (thread_id,)).fetchone()["event_cursor"]
        event = {"id": cursor, "event": kind, "data": {"thread_id": thread_id, "message_id": message_id, **fields}}
        connection.execute("""UPDATE archive_assistant_messages SET events_json = events_json || %s, last_event_id = %s
            WHERE thread_id = %s AND message_id = %s""", (Jsonb([event]), cursor, thread_id, message_id))

    def set_state(self, connection, row, state):
        connection.execute("""UPDATE archive_assistant_threads SET state_json = %s, updated_at = clock_timestamp()
            WHERE thread_id = %s""", (Jsonb(state), row["thread_id"]))
        row["state_json"] = state
        self.event(connection, row, "state_sync", {"state": public_state(state)})

    def upsert_card(self, connection, row, card):
        card = _public_value(card)
        thread_id = row["thread_id"]
        target = connection.execute("""SELECT message_id, cards_json FROM archive_assistant_messages
            WHERE thread_id = %s AND cards_json @> %s ORDER BY seq DESC LIMIT 1""",
            (thread_id, Jsonb([{"card_id": card["card_id"]}]))).fetchone()
        if target is None and row["active_message_id"]:
            target = connection.execute("""SELECT message_id, cards_json FROM archive_assistant_messages
                WHERE thread_id = %s AND message_id = %s""", (thread_id, row["active_message_id"])).fetchone()
        if target is None:
            target = self._message(connection, row, "assistant")
        if card in target["cards_json"]:
            return
        cards = [existing for existing in target["cards_json"] if existing["card_id"] != card["card_id"]]
        cards.insert(next((index for index, item in enumerate(target["cards_json"])
                           if item["card_id"] == card["card_id"]), len(cards)), card)
        connection.execute("UPDATE archive_assistant_messages SET cards_json = %s WHERE message_id = %s",
                           (Jsonb(cards), target["message_id"]))
        kind = "question" if card["kind"] == "question" and not card["resolved"] else "card_upsert"
        self.event(connection, row, kind, {"card": card}, message_id=target["message_id"])

    def add_export(self, connection, row, *, export_id, filename, mode, group_count, storage_key, sha256, size_bytes):
        return connection.execute("""INSERT INTO archive_assistant_exports
            (export_id, thread_id, owner_user_id, filename, mode, group_count, storage_key, sha256, size_bytes)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""", (export_id, row["thread_id"], row["owner_user_id"],
            filename, mode, group_count, storage_key, sha256, size_bytes)).fetchone()

    def export(self, user_id, export_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            result = connection.execute("SELECT * FROM archive_assistant_exports WHERE export_id = %s AND owner_user_id = %s",
                                        (export_id, user_id)).fetchone()
            if result is None:
                raise NotFound()
            return result

    def begin(self, user_id, thread_id, *, content=None, attachments=(), approve_text=None):
        # Callers hold the session advisory lock before creating a durable active message.
        with self.locked(user_id, thread_id) as (connection, row):
            if row["status"] in BUSY:
                self._finish(connection, row, "stopped")
            user = None
            state = row["state_json"]
            if content is not None:
                if approve_text is not None and not attachments:
                    state = approve_text(state, content)
                state = {**state, "staged_uploads": [*state.get("staged_uploads", []), *attachments],
                         "latest_attachment_ids": [item["attachment_id"] for item in attachments]}
                user = self._message(connection, row, "user", content, attachments)
                if user["seq"] == 1 and row["title"] == "新对话":
                    title = " ".join(content.split()) or attachments[0]["filename"]
                    connection.execute("UPDATE archive_assistant_threads SET title = %s WHERE thread_id = %s",
                                       (title[:28], thread_id))
            assistant = self._message(connection, row, "assistant", status="running")
            row["active_message_id"] = assistant["message_id"]
            connection.execute("""UPDATE archive_assistant_threads SET status = 'running', active_message_id = %s,
                state_json = %s, updated_at = clock_timestamp() WHERE thread_id = %s""",
                (assistant["message_id"], Jsonb(state), thread_id))
            self.event(connection, row, "turn_start", {"status": "running", "turn_status": "running"})
            return (message_view(user) if user else None), message_view(assistant), public_state(state)

    def _pending_resolution(self, connection, row, outcome, *, cancelled_event=False):
        pending = row["state_json"].get("pending_question")
        if pending is None:
            return
        if cancelled_event:
            self.event(connection, row, "question_cancelled", {"request_id": pending["request_id"]})
        self.upsert_card(connection, row, {"card_id": pending["request_id"], "kind": "question",
                                          "payload": {**_question_view(pending), **outcome}, "resolved": True})
        self.set_state(connection, row, {**row["state_json"], "pending_question": None})

    def _finish(self, connection, row, status, *, content=None, error=None, recoverable=False):
        message_id = row["active_message_id"]
        if message_id is None:
            return
        self._pending_resolution(connection, row, {"cancelled": True}, cancelled_event=True)
        state = row["state_json"]
        if state.get("commit_approval") or state.get("ocr_confirmed_sessions"):
            self.set_state(connection, row, {**state, "commit_approval": None, "ocr_confirmed_sessions": []})
        connection.execute("""UPDATE archive_assistant_messages SET turn_status = %s,
            content = coalesce(%s, content) WHERE message_id = %s""", (status, content, message_id))
        if content is not None:
            self.event(connection, row, "assistant_segment", {"content": content})
        if error:
            self.event(connection, row, "error", error)
        thread_status = "error" if status == "error" and not recoverable else "idle"
        self.event(connection, row, "turn_end", {"status": thread_status, "turn_status": status})
        connection.execute("""UPDATE archive_assistant_threads SET status = %s, active_message_id = NULL,
            updated_at = clock_timestamp() WHERE thread_id = %s""", (thread_status, row["thread_id"]))
        row.update(status=thread_status, active_message_id=None)

    def finish(self, user_id, thread_id, message_id, status, **changes):
        with self.locked(user_id, thread_id) as (connection, row):
            if row["active_message_id"] == message_id:
                self._finish(connection, row, status, **changes)

    def recover(self, user_id, thread_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            row = self._read(connection, user_id, thread_id)
            if row["status"] not in BUSY or not connection.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS ok", (_lock_key(thread_id),)).fetchone()["ok"]:
                return row
            row = self._read(connection, user_id, thread_id, lock=True)
            if row["status"] in BUSY:
                self._finish(connection, row, "stopped")
            return self._read(connection, user_id, thread_id)

    def detail(self, user_id, thread_id):
        self.recover(user_id, thread_id)
        with self.db._transaction() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = self._read(connection, user_id, thread_id)
            messages = connection.execute("""SELECT message_id, thread_id, seq, role, content,
                attachments_json, tool_steps_json, cards_json, turn_status, created_at
                FROM archive_assistant_messages WHERE thread_id = %s ORDER BY seq""",
                                          (thread_id,)).fetchall()
            return self._detail_view(row, messages)

    @staticmethod
    def _detail_view(row, messages):
        return {"thread": thread_summary(row), "messages": [message_view(message) for message in messages],
                "state": public_state(row["state_json"]), "event_cursor": row["event_cursor"]}

    def events_after(self, user_id, thread_id, cursor):
        with self.db._transaction() as connection:
            self.db._actor(connection, user_id)
            head = connection.execute(
                "SELECT event_cursor FROM archive_assistant_threads WHERE owner_user_id = %s AND thread_id = %s",
                (user_id, thread_id),
            ).fetchone()
            if head is None:
                raise NotFound()
            if head["event_cursor"] <= cursor:
                return []
            messages = connection.execute("""SELECT events_json FROM archive_assistant_messages
                WHERE thread_id = %s AND last_event_id > %s""", (thread_id, cursor))
            return sorted((event for message in messages for event in message["events_json"] if event["id"] > cursor),
                          key=lambda event: event["id"])

    def runtime_event(self, user_id, thread_id, message_id, kind, payload, bind_question=None):
        with self.locked(user_id, thread_id) as (connection, row):
            if row["active_message_id"] != message_id:
                return
            if kind == "assistant_segment":
                content = str(payload.get("text", ""))
                if payload.get("append", True):
                    current = connection.execute("SELECT content FROM archive_assistant_messages WHERE message_id = %s",
                                                 (message_id,)).fetchone()["content"]
                    content = current + content
                if len(content) > 131_072:
                    raise ArchiveAssistantError(502, "assistant_output_limit", "本轮输出超过处理上限。")
                connection.execute("UPDATE archive_assistant_messages SET content = %s WHERE message_id = %s",
                                   (content, message_id))
                self.event(connection, row, kind, {"content": content})
            elif kind in {"tool_start", "tool_end"}:
                self._tool_step(connection, row, kind, payload)
            elif kind == "question":
                pending = row["state_json"].get("pending_question")
                if pending and pending["request_id"] != payload["request_id"]:
                    raise ArchiveAssistantError(502, "assistant_question_conflict", "本轮出现重复的待答问题。")
                questions = [{"id": item["id"], "header": item.get("header") or "", "question": item["question"],
                              "detail": item.get("detail"), "options": item.get("options") or [],
                              "multi_select": item.get("multiSelect", item.get("multi_select", False)),
                              "allow_custom": item.get("allowCustom", item.get("allow_custom", True))}
                             for item in payload["questions"]]
                pending = {"request_id": payload["request_id"], "questions": questions}
                if bind_question is not None:
                    pending = bind_question(row["state_json"], pending)
                self._question_status(connection, row, "waiting_question")
                self.set_state(connection, row, {**row["state_json"], "pending_question": pending})
                self.upsert_card(connection, row, {"card_id": pending["request_id"], "kind": "question",
                                                  "payload": _question_view(pending), "resolved": False})
            elif kind == "question_cancelled":
                pending = row["state_json"].get("pending_question")
                if pending and pending["request_id"] == payload["request_id"]:
                    self._pending_resolution(connection, row, {"cancelled": True}, cancelled_event=True)
                    self._question_status(connection, row, "running")

    def _tool_step(self, connection, row, kind, payload):
        message_id = row["active_message_id"]
        tool = str(payload["tool"])
        call_id = str(payload.get("tool_call_id") or payload.get("call_id") or tool)
        step = {"tool_call_id": call_id, "tool": tool, "label": str(payload.get("label") or tool),
                "status": payload.get("status") or ("running" if kind == "tool_start" else "completed"),
                "elapsed_ms": payload.get("elapsed_ms"), "summary": payload.get("summary")}
        steps = connection.execute("SELECT tool_steps_json FROM archive_assistant_messages WHERE message_id = %s",
                                   (message_id,)).fetchone()["tool_steps_json"]
        index = next((index for index, item in enumerate(steps) if item["tool_call_id"] == call_id), len(steps))
        steps[index:index + 1] = [step]
        connection.execute("UPDATE archive_assistant_messages SET tool_steps_json = %s WHERE message_id = %s",
                           (Jsonb(steps), message_id))
        self.event(connection, row, kind, {"tool_step": step})

    @staticmethod
    def _question_status(connection, row, status):
        connection.execute("UPDATE archive_assistant_threads SET status = %s WHERE thread_id = %s",
                           (status, row["thread_id"]))
        connection.execute("UPDATE archive_assistant_messages SET turn_status = %s WHERE message_id = %s",
                           (status, row["active_message_id"]))

    def answer(self, user_id, thread_id, request_id, outcome, approve_question=None):
        with self.locked(user_id, thread_id) as (connection, row):
            pending = row["state_json"].get("pending_question")
            if row["status"] != "waiting_question" or not pending or pending["request_id"] != request_id:
                raise ArchiveAssistantError(409, "assistant_question_stale", "该问题已经处理或失效。")
            if not outcome.get("cancelled"):
                answers = {answer["id"]: answer for answer in outcome["answers"]}
                questions = {question["id"]: question for question in pending["questions"]}
                if len(answers) != len(outcome["answers"]) or answers.keys() != questions.keys():
                    raise ArchiveAssistantError(422, "assistant_question_answer_invalid", "请回答卡片中的全部问题。")
                for key, answer in answers.items():
                    question = questions[key]
                    selected = answer["selected"]
                    labels = {option["label"] for option in question["options"]}
                    if (len(set(selected)) != len(selected) or not set(selected).issubset(labels)
                            or (not question["multi_select"] and len(selected) > 1)
                            or (answer.get("custom") and not question["allow_custom"])
                            or not (selected or answer.get("custom"))):
                        raise ArchiveAssistantError(422, "assistant_question_answer_invalid", "请选择有效选项，或填写允许的补充答案。")
                if approve_question is not None:
                    self.set_state(connection, row, approve_question(row["state_json"], pending, outcome))
            self._pending_resolution(connection, row, outcome, cancelled_event=bool(outcome.get("cancelled")))
            self._question_status(connection, row, "running")
