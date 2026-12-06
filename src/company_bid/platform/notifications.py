"""In-app team-wide notifications for sensitive shared company archive changes.

Stores only structural change metadata (actor username, object title, truncated
field before/after labels, channel, timestamp). Never persists original files,
prompts, host paths, or credentials. Includes an optional pluggable Webhook hook
configured via ``COMPANY_BID_NOTIFY_WEBHOOK_URL`` (disabled by default).
"""

from __future__ import annotations

import json
import os
import threading
from typing import Annotated, Any, Callable, Literal
from unicodedata import category
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints


Severity = Literal["info", "warning", "high"]
SourceChannel = Literal["web", "assistant", "system"]
OpaqueId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]

_WEBHOOK_ENV = "COMPANY_BID_NOTIFY_WEBHOOK_URL"
_WEBHOOK_TIMEOUT_SECONDS = 3.0
_MAX_CHANGES = 20
_webhook_hook: Callable[[dict[str, Any]], None] | None = None


def _clean_text(value: Any, limit: int = 120) -> str:
    if value is None:
        return "（空）"
    if isinstance(value, bool):
        return "是" if value else "否"
    text = "".join(" " if category(ch).startswith("C") else ch for ch in str(value)).strip()
    if not text:
        return "（空）"
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def sanitize_changes(changes: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Keep only short, control-char-free field diff triples."""
    out: list[dict[str, str]] = []
    for item in (changes or [])[:_MAX_CHANGES]:
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get("field"), 48)
        if label == "（空）":
            continue
        before = _clean_text(item.get("before"), 80)
        after = _clean_text(item.get("after"), 80)
        if before == after:
            continue
        entry = {"field": label, "before": before, "after": after}
        if item.get("target"):
            entry["target"] = _clean_text(item["target"], 64)
        out.append(entry)
    return out


def set_webhook_hook(hook: Callable[[dict[str, Any]], None] | None) -> None:
    """Optional extension point for external bots (WeCom / DingTalk / Feishu)."""
    global _webhook_hook
    _webhook_hook = hook


def _valid_webhook_url(raw: str | None) -> str | None:
    if not raw:
        return None
    url = raw.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        return None
    return url


def format_webhook_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Generic JSON envelope compatible with internal gateways or bot adapters."""
    lines = [f"[{event['severity'].upper()}] {event['title']}", f"操作人：{event['actor_username']}（{event['source_channel']}）"]
    if event.get("summary"):
        lines.append(event["summary"])
    for diff in (event.get("changes") or [])[:8]:
        prefix = f"{diff['target']} · " if diff.get("target") else ""
        lines.append(f"- {prefix}{diff['field']}：{diff['before']} → {diff['after']}")
    return {
        "event": "company_archive.notification",
        "notification": event,
        "text": "\n".join(lines),
    }


def dispatch_webhook_async(event: dict[str, Any] | None) -> None:
    """Best-effort non-blocking external webhook notification after DB commit."""
    if not event:
        return
    hook = _webhook_hook
    url = _valid_webhook_url(os.environ.get(_WEBHOOK_ENV))
    if hook is None and url is None:
        return

    def _send():
        try:
            payload = format_webhook_payload(event)
            if hook is not None:
                hook(payload)
                return
            assert url is not None
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = Request(url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
            with urlopen(req, timeout=_WEBHOOK_TIMEOUT_SECONDS):
                pass
        except Exception:
            # Never propagate webhook delivery errors into business writes.
            return

    threading.Thread(target=_send, name="team-notify-webhook", daemon=True).start()


def record_team_notification(
    connection,
    *,
    event_type: str,
    severity: Severity,
    title: str,
    summary: str,
    actor_user_id: str,
    actor_username: str,
    changes: list[dict[str, Any]] | None = None,
    target_kind: str = "company_archive",
    target_key: str | None = None,
    source_channel: SourceChannel = "web",
) -> dict[str, Any]:
    """Insert a team notification inside the caller's active transaction."""
    nid = uuid4().hex
    clean_channel: SourceChannel = source_channel if source_channel in {"web", "assistant", "system"} else "web"
    clean_severity: Severity = severity if severity in {"info", "warning", "high"} else "info"
    clean_title = _clean_text(title, 120)
    clean_summary = _clean_text(summary, 280)
    clean_changes = sanitize_changes(changes)
    clean_actor = _clean_text(actor_username, 64)
    clean_key = _clean_text(target_key, 120) if target_key else None
    row = connection.execute(
        """INSERT INTO team_notifications
           (notification_id, event_type, severity, title, summary, changes_json,
            target_kind, target_key, actor_user_id, actor_username, source_channel)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING notification_id, event_type, severity, title, summary, changes_json,
                     target_kind, target_key, actor_username, source_channel, created_at""",
        (
            nid,
            _clean_text(event_type, 80),
            clean_severity,
            clean_title,
            clean_summary,
            Jsonb(clean_changes),
            _clean_text(target_kind, 48),
            clean_key,
            actor_user_id,
            clean_actor,
            clean_channel,
        ),
    ).fetchone()
    # Mark actor's own change as already read for the actor (other team members remain unread).
    connection.execute(
        """INSERT INTO team_notification_reads (user_id, notification_id)
           VALUES (%s, %s) ON CONFLICT DO NOTHING""",
        (actor_user_id, nid),
    )
    created = row["created_at"]
    return {
        "notification_id": row["notification_id"],
        "event_type": row["event_type"],
        "severity": row["severity"],
        "title": row["title"],
        "summary": row["summary"],
        "changes": list(row["changes_json"] or []),
        "target_kind": row["target_kind"],
        "target_key": row["target_key"],
        "actor_username": row["actor_username"],
        "source_channel": row["source_channel"],
        "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created),
    }


def list_notifications(db, user_id: str, *, limit: int = 30, unread_only: bool = False) -> dict[str, Any]:
    capped = max(1, min(100, int(limit)))
    with db._transaction() as connection:
        db._actor(connection, user_id)
        unread_row = connection.execute(
            """SELECT count(*)::int AS cnt
               FROM team_notifications n
               LEFT JOIN team_notification_reads r
                 ON r.notification_id = n.notification_id AND r.user_id = %s
               WHERE r.notification_id IS NULL""",
            (user_id,),
        ).fetchone()
        where_extra = "WHERE r.notification_id IS NULL" if unread_only else ""
        rows = connection.execute(
            f"""SELECT n.notification_id, n.event_type, n.severity, n.title, n.summary,
                       n.changes_json, n.target_kind, n.target_key, n.actor_username,
                       n.source_channel, n.created_at, (r.notification_id IS NOT NULL) AS is_read
                FROM team_notifications n
                LEFT JOIN team_notification_reads r
                  ON r.notification_id = n.notification_id AND r.user_id = %s
                {where_extra}
                ORDER BY n.created_at DESC, n.notification_id DESC
                LIMIT %s""",
            (user_id, capped),
        ).fetchall()
    items = []
    for row in rows:
        created = row["created_at"]
        items.append({
            "notification_id": row["notification_id"],
            "event_type": row["event_type"],
            "severity": row["severity"],
            "title": row["title"],
            "summary": row["summary"],
            "changes": list(row["changes_json"] or []),
            "target_kind": row["target_kind"],
            "target_key": row["target_key"],
            "actor_username": row["actor_username"],
            "source_channel": row["source_channel"],
            "is_read": bool(row["is_read"]),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created),
        })
    return {
        "unread_count": int(unread_row["cnt"] if unread_row else 0),
        "items": items,
    }


def mark_notifications_read(db, user_id: str, *, notification_ids: list[str] | None = None, mark_all: bool = False) -> dict[str, int]:
    with db._transaction() as connection:
        db._actor(connection, user_id)
        if mark_all:
            connection.execute(
                """INSERT INTO team_notification_reads (user_id, notification_id)
                   SELECT %s, n.notification_id FROM team_notifications n
                   ON CONFLICT DO NOTHING""",
                (user_id,),
            )
        elif notification_ids:
            connection.execute(
                """INSERT INTO team_notification_reads (user_id, notification_id)
                   SELECT %s, n.notification_id FROM team_notifications n
                   WHERE n.notification_id = ANY(%s)
                   ON CONFLICT DO NOTHING""",
                (user_id, list(dict.fromkeys(notification_ids))),
            )
        unread_row = connection.execute(
            """SELECT count(*)::int AS cnt
               FROM team_notifications n
               LEFT JOIN team_notification_reads r
                 ON r.notification_id = n.notification_id AND r.user_id = %s
               WHERE r.notification_id IS NULL""",
            (user_id,),
        ).fetchone()
    return {"unread_count": int(unread_row["cnt"] if unread_row else 0)}


class MarkReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notification_ids: list[OpaqueId] = Field(default_factory=list, max_length=100)
    all: bool = False


def install_notification_routes(app: FastAPI, db, current_user) -> None:
    router = APIRouter()

    @router.get("/notifications")
    def get_notifications(
        limit: int = Query(default=30, ge=1, le=100),
        unread_only: bool = Query(default=False),
        actor: dict = Depends(current_user),
    ):
        return list_notifications(db, actor["user_id"], limit=limit, unread_only=unread_only)

    @router.post("/notifications/read")
    def read_notifications(body: MarkReadRequest, actor: dict = Depends(current_user)):
        return mark_notifications_read(
            db, actor["user_id"], notification_ids=body.notification_ids, mark_all=body.all,
        )

    app.include_router(router)
