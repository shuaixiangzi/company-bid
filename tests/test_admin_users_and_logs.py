"""Tests for superadmin user management, login/logout audit recording, and admin log APIs."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from company_bid.platform.api import create_app
from company_bid.platform.auth import new_password_hash
from company_bid.platform.db import AdminUserConflict, Database, NotFound
from company_bid.platform.observe import PlatformObserver
from company_bid.storage import LocalStore


class _InMemoryAdminDb:
    """Self-contained stand-in matching Database's auth & superadmin contracts without needing PG."""

    def __init__(self) -> None:
        self.users: dict[str, dict] = {}
        self.events: list[dict] = []
        self._event_seq = 0

    def create_user(self, username: str, password_hash: str, role: str = "member", display_name: str = "") -> dict:
        uid = uuid4().hex
        now = datetime.now(timezone.utc)
        row = {
            "user_id": uid,
            "username": username,
            "display_name": display_name,
            "password_hash": password_hash,
            "role": role,
            "active": True,
            "created_at": now,
            "updated_at": now,
            "last_login_at": None,
            "last_login_ip": None,
            "password_changed_at": now,
        }
        self.users[uid] = row
        return dict(row)

    def find_user(self, username: str) -> dict | None:
        for u in self.users.values():
            if u["username"] == username:
                return dict(u)
        return None

    def get_user(self, user_id: str) -> dict | None:
        u = self.users.get(user_id)
        return dict(u) if u else None

    def _require_admin(self, actor_id: str) -> dict:
        u = self.users.get(actor_id)
        if not u or not u["active"] or u["role"] != "superadmin":
            raise NotFound("Resource unavailable.")
        return u

    def _append_event(self, action: str, *, actor_id: str | None = None, provenance: dict | None = None) -> None:
        self._event_seq += 1
        self.events.append(
            {
                "event_id": self._event_seq,
                "action": action,
                "actor_id": actor_id,
                "project_id": None,
                "run_id": None,
                "fencing_token": None,
                "provenance": provenance,
                "created_at": datetime.now(timezone.utc),
            }
        )

    def record_auth_event(self, action: str, *, actor_id: str | None = None, provenance: dict | None = None,
                          touch_login_ip: str | None = None) -> None:
        if touch_login_ip is not None and actor_id in self.users:
            self.users[actor_id]["last_login_at"] = datetime.now(timezone.utc)
            self.users[actor_id]["last_login_ip"] = touch_login_ip
        self._append_event(action, actor_id=actor_id, provenance=provenance)

    def list_users_admin(self, actor_id: str) -> dict:
        self._require_admin(actor_id)
        items = []
        for u in self.users.values():
            d = {k: v for k, v in u.items() if k != "password_hash"}
            d["project_count"] = 0
            d["run_count"] = 0
            d["last_activity_at"] = u["last_login_at"]
            items.append(d)
        return {
            "items": items,
            "summary": {
                "total": len(items),
                "active_count": sum(1 for r in items if r["active"]),
                "disabled_count": sum(1 for r in items if not r["active"]),
                "superadmin_count": sum(1 for r in items if r["role"] == "superadmin"),
                "member_count": sum(1 for r in items if r["role"] == "member"),
            },
        }

    def create_user_admin(self, actor_id: str, *, username: str, password_hash: str, role: str = "member",
                          display_name: str = "") -> dict:
        self._require_admin(actor_id)
        if self.find_user(username) is not None:
            raise AdminUserConflict("username_taken", f"用户名「{username}」已存在")
        row = self.create_user(username, password_hash, role=role, display_name=display_name)
        self._append_event(
            "admin.user.created",
            actor_id=actor_id,
            provenance={"target_user_id": row["user_id"], "target_username": username, "role": role},
        )
        return {**{k: v for k, v in row.items() if k != "password_hash"}, "project_count": 0, "run_count": 0, "last_activity_at": None}

    def update_user_admin(self, actor_id: str, target_user_id: str, *, display_name=None, role=None, active=None) -> dict:
        self._require_admin(actor_id)
        target = self.users.get(target_user_id)
        if not target:
            raise NotFound("目标用户不存在")
        next_display = target["display_name"] if display_name is None else display_name.strip()
        next_role = target["role"] if role is None else role
        next_active = target["active"] if active is None else bool(active)
        if target_user_id == actor_id and not next_active:
            raise AdminUserConflict("cannot_disable_self", "不能停用当前登录的管理员")
        was_admin = target["role"] == "superadmin" and target["active"]
        stays_admin = next_role == "superadmin" and next_active
        if was_admin and not stays_admin:
            others = sum(1 for uid, u in self.users.items() if uid != target_user_id and u["role"] == "superadmin" and u["active"])
            if others <= 0:
                raise AdminUserConflict("last_superadmin_required", "至少保留 1 位启用中的超级管理员")
        changes = {}
        if next_display != target["display_name"]:
            changes["display_name"] = {"from": target["display_name"], "to": next_display}
        if next_role != target["role"]:
            changes["role"] = {"from": target["role"], "to": next_role}
        if next_active != target["active"]:
            changes["active"] = {"from": target["active"], "to": next_active}
        target["display_name"] = next_display
        target["role"] = next_role
        target["active"] = next_active
        target["updated_at"] = datetime.now(timezone.utc)
        if changes:
            action = "admin.user.enabled" if (list(changes) == ["active"] and next_active) else (
                "admin.user.disabled" if (list(changes) == ["active"] and not next_active) else "admin.user.updated"
            )
            self._append_event(
                action,
                actor_id=actor_id,
                provenance={"target_user_id": target_user_id, "target_username": target["username"], "changes": changes},
            )
        return {**{k: v for k, v in target.items() if k != "password_hash"}, "project_count": 0, "run_count": 0, "last_activity_at": target["last_login_at"]}

    def reset_user_password_admin(self, actor_id: str, target_user_id: str, *, password_hash: str) -> dict:
        self._require_admin(actor_id)
        target = self.users.get(target_user_id)
        if not target:
            raise NotFound("目标用户不存在")
        now = datetime.now(timezone.utc)
        target["password_hash"] = password_hash
        target["password_changed_at"] = now
        target["updated_at"] = now
        self._append_event(
            "admin.user.password_reset",
            actor_id=actor_id,
            provenance={"target_user_id": target_user_id, "target_username": target["username"]},
        )
        return {k: v for k, v in target.items() if k != "password_hash"}

    def list_audit_events_admin(self, actor_id: str, *, category=None, action=None, filter_actor_id=None,
                                keyword=None, date_from=None, date_to=None, limit=50, offset=0) -> dict:
        self._require_admin(actor_id)
        cat_prefixes = {
            "auth": ("auth.",),
            "admin": ("admin.", "diagnostics."),
            "project": ("project.",),
            "run": ("run.",),
            "audit_check": ("final_bid_audit.",),
            "library": ("company.profile", "company.material", "company.personnel", "company.archive"),
            "assistant": ("company.assistant.",),
        }
        enriched = []
        for ev in reversed(self.events):
            u = self.users.get(ev["actor_id"]) if ev["actor_id"] else None
            row = {
                **ev,
                "actor_username": u["username"] if u else None,
                "actor_display_name": u["display_name"] if u else "",
                "actor_role": u["role"] if u else None,
                "project_name": None,
            }
            if category and category in cat_prefixes and not any(row["action"].startswith(p) for p in cat_prefixes[category]):
                continue
            if action and row["action"] != action:
                continue
            if filter_actor_id == "__system__" and row["actor_id"] is not None:
                continue
            if filter_actor_id and filter_actor_id != "__system__" and row["actor_id"] != filter_actor_id:
                continue
            if keyword and keyword.strip():
                kw = keyword.strip().lower()
                hay = f"{row['action']} {row['actor_username'] or ''} {row['provenance'] or ''}".lower()
                if kw not in hay:
                    continue
            enriched.append(row)
        today_logins = sum(1 for e in self.events if e["action"] == "auth.login_succeeded")
        today_fails = sum(1 for e in self.events if e["action"] in ("auth.login_failed", "auth.login_rate_limited"))
        return {
            "items": enriched[offset : offset + limit],
            "total": len(enriched),
            "limit": limit,
            "offset": offset,
            "stats": {
                "total_all": len(self.events),
                "today_total": len(self.events),
                "today_logins": today_logins,
                "today_login_failures": today_fails,
                "last_24h_total": len(self.events),
            },
            "actors": [
                {"user_id": u["user_id"], "username": u["username"], "display_name": u["display_name"],
                 "role": u["role"], "active": u["active"]}
                for u in self.users.values()
            ],
        }


def test_admin_user_crud_security_guards_and_audit_request_logs(tmp_path: Path):
    db = _InMemoryAdminDb()
    admin_row = db.create_user("admin", new_password_hash("AdminPass#2026!"), role="superadmin", display_name="主管理员")
    member_row = db.create_user("bidder01", new_password_hash("BidderPass#2026!"), role="member", display_name="张经办")

    store = LocalStore(tmp_path / "store")
    engine = SimpleNamespace(store=store, backend="offline")
    observer = PlatformObserver(tmp_path / "obs")
    app = create_app(
        db,
        engine,
        staging_root=tmp_path / "staging",
        session_secret=b"s" * 40,
        secure_cookies=False,
        observer=observer,
    )

    try:
        headers = {"Origin": "http://testserver"}
        anon_client = TestClient(app, base_url="http://testserver", headers=headers)
        assert anon_client.get("/admin/users").status_code == 401
        assert anon_client.get("/admin/logs/audit").status_code == 401

        # Member login works, but ALL /admin/* routes strictly return 404
        member_client = TestClient(app, base_url="http://testserver", headers=headers)
        r_mlogin = member_client.post("/auth/login", json={"username": "bidder01", "password": "BidderPass#2026!"})
        assert r_mlogin.status_code == 200
        assert member_client.get("/admin/users").status_code == 404
        assert member_client.post("/admin/users", json={"username": "hack01", "password": "HackPassword#12", "role": "member"}).status_code == 404
        assert member_client.get("/admin/logs/audit").status_code == 404
        assert member_client.get("/admin/logs/requests").status_code == 404

        # Failed login recorded in audit log
        r_bad = anon_client.post("/auth/login", json={"username": "bidder01", "password": "WrongPassword#99"})
        assert r_bad.status_code == 401

        # Superadmin login
        admin_client = TestClient(app, base_url="http://testserver", headers=headers)
        r_alogin = admin_client.post("/auth/login", json={"username": "admin", "password": "AdminPass#2026!"})
        assert r_alogin.status_code == 200
        assert r_alogin.json()["display_name"] == "主管理员"

        # List users — never leaks password_hash
        r_list = admin_client.get("/admin/users")
        assert r_list.status_code == 200
        body_list = r_list.json()
        assert body_list["summary"]["total"] == 2
        assert all("password_hash" not in item for item in body_list["items"])

        # Create validation: invalid username & short password & duplicate username
        assert admin_client.post("/admin/users", json={"username": "A", "password": "ValidPassword#12", "role": "member"}).status_code == 422
        assert admin_client.post("/admin/users", json={"username": "validuser", "password": "short", "role": "member"}).status_code == 422
        dup = admin_client.post("/admin/users", json={"username": "bidder01", "password": "ValidPassword#12", "role": "member"})
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "username_taken"

        # Create new member successfully
        r_new = admin_client.post(
            "/admin/users",
            json={"username": "wangwu", "display_name": "王五", "password": "WangWuPass#2026", "role": "member"},
        )
        assert r_new.status_code == 201
        new_uid = r_new.json()["user_id"]
        assert r_new.json()["username"] == "wangwu"
        assert "password_hash" not in r_new.json()

        # Self-disable & last-admin-demotion guards
        r_self_dis = admin_client.patch(f"/admin/users/{admin_row['user_id']}", json={"active": False})
        assert r_self_dis.status_code == 409
        assert r_self_dis.json()["error"]["code"] == "cannot_disable_self"

        r_last_demote = admin_client.patch(f"/admin/users/{admin_row['user_id']}", json={"role": "member"})
        assert r_last_demote.status_code == 409
        assert r_last_demote.json()["error"]["code"] == "last_superadmin_required"

        # Disable bidder01 -> active member session immediately fails /auth/me AND cannot log in again
        r_dis = admin_client.patch(f"/admin/users/{member_row['user_id']}", json={"active": False})
        assert r_dis.status_code == 200
        assert r_dis.json()["active"] is False
        assert member_client.get("/auth/me").status_code == 401
        assert member_client.post("/auth/login", json={"username": "bidder01", "password": "BidderPass#2026!"}).status_code == 401

        # Reset password for wangwu -> old password rejected, new password works, logout audited
        r_reset = admin_client.post(f"/admin/users/{new_uid}/reset-password", json={"new_password": "WangWuNewPass#99"})
        assert r_reset.status_code == 200
        w_client = TestClient(app, base_url="http://testserver", headers=headers)
        assert w_client.post("/auth/login", json={"username": "wangwu", "password": "WangWuPass#2026"}).status_code == 401
        assert w_client.post("/auth/login", json={"username": "wangwu", "password": "WangWuNewPass#99"}).status_code == 200
        assert w_client.post("/auth/logout").status_code == 204

        # Inspect audit logs: auth category & admin category
        r_auth_logs = admin_client.get("/admin/logs/audit?category=auth")
        assert r_auth_logs.status_code == 200
        auth_actions = [item["action"] for item in r_auth_logs.json()["items"]]
        assert "auth.login_succeeded" in auth_actions
        assert "auth.login_failed" in auth_actions
        assert "auth.logout" in auth_actions
        assert r_auth_logs.json()["stats"]["today_logins"] >= 3
        assert r_auth_logs.json()["stats"]["today_login_failures"] >= 3
        # Ensure zero passwords ever leaked into audit provenance
        assert "WangWuNewPass#99" not in r_auth_logs.text

        r_admin_logs = admin_client.get("/admin/logs/audit?category=admin")
        assert r_admin_logs.status_code == 200
        admin_actions = [item["action"] for item in r_admin_logs.json()["items"]]
        assert "admin.user.created" in admin_actions
        assert "admin.user.disabled" in admin_actions
        assert "admin.user.password_reset" in admin_actions
        assert "WangWuNewPass#99" not in r_admin_logs.text

        # Inspect HTTP request logs captured by PlatformObserver
        r_req_logs = admin_client.get("/admin/logs/requests?limit=50")
        assert r_req_logs.status_code == 200
        req_body = r_req_logs.json()
        assert req_body["observability"]["events"] == "captured"
        assert len(req_body["items"]) > 0
        routes = {item["route"] for item in req_body["items"]}
        assert "login" in routes
        assert "list_users" in routes
    finally:
        observer.close()


def test_migration_024_and_admin_db_methods_on_postgres():
    dsn = os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M2_TEST_DSN to an isolated M2 test database")
    db = Database(dsn)
    db.migrate()
    admin = db.create_user("pg_admin_" + uuid4().hex[:8], new_password_hash("PgAdminPass#2026"), role="superadmin")
    created = db.create_user_admin(
        admin["user_id"],
        username="pg_user_" + uuid4().hex[:8],
        password_hash=new_password_hash("PgMemberPass#2026"),
        role="member",
        display_name="PG测试员",
    )
    listed = db.list_users_admin(admin["user_id"])
    assert any(u["user_id"] == created["user_id"] for u in listed["items"])
    logs = db.list_audit_events_admin(admin["user_id"], category="admin", limit=20)
    assert any(ev["action"] == "admin.user.created" for ev in logs["items"])
