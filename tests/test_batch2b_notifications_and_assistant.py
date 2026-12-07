"""Offline unit tests for Batch 2B: team notifications, assistant mutation cards, ZIP export, and audit/search upgrades."""

from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
import threading
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from company_bid.platform import archive_assistant_tools as tools
from company_bid.platform import notifications
from company_bid.platform.archive_assistant_export import ArchivePackage, SearchPlan, _matched_packages
from company_bid.platform.archive_assistant_provider import ArchiveAssistantError
from company_bid.platform.archive_assistant_runtime import _LABELS, _call_summary, _result_summary
from company_bid.platform.archive_assistant_tool_schema import (
    TOOLS,
    Audit,
    ExportZip,
    ProposeGroupAction,
    ProposeMaterialEdit,
    ProposePersonnelStatus,
    ProposeProfileUpdate,
)
from company_bid.platform.db import Conflict, NotFound
from company_bid.storage import LocalStore


class _FakeStore:
    def __init__(self) -> None:
        self.cards: list[dict] = []
        self.exports: list[dict] = []

    def upsert_card(self, _conn, _row, card: dict) -> None:
        for idx, existing in enumerate(self.cards):
            if existing["card_id"] == card["card_id"]:
                self.cards[idx] = card
                return
        self.cards.append(card)

    def add_export(self, _conn, _row, **kwargs) -> None:
        self.exports.append(kwargs)


class _FakeLibrary:
    def __init__(self, root: Path, *, is_admin: bool = True, conflict_on: str | None = None) -> None:
        self.store = LocalStore(root)
        self.is_admin = is_admin
        self.conflict_on = conflict_on
        self.calls: list[tuple[str, tuple, dict]] = []
        self._profile = {
            "revision": 3,
            "fields": {
                "company_name": "测试防腐科技有限公司",
                "unified_social_credit_code": "91370200123456789X",
                "contact_phone": "0532-88880000",
            },
            "sources": {
                "company_name": "营业执照副本",
                "unified_social_credit_code": "营业执照副本",
                "contact_phone": "历史档案",
            },
        }
        self._materials = [
            {
                "material_id": "a" * 32,
                "version": 2,
                "name": "姜刚-高级职称证",
                "category": "personnel_social_security",
                "group_key": "person_jiang_gang",
                "group_title": "姜刚",
                "status": "active",
                "valid_from": date(2020, 1, 1),
                "valid_through": date(2029, 12, 31),
                "structured_facts": {
                    "person_name": "姜刚",
                    "employment_status": "active",
                    "dispatch_status": "assigned",
                    "current_project": "东黄复线",
                    "available_after": "2026-06-30",
                    "registered_major": "机电工程",
                },
            },
            {
                "material_id": "b" * 32,
                "version": 1,
                "name": "姜刚-毕业证",
                "category": "personnel_social_security",
                "group_key": "person_jiang_gang",
                "group_title": "姜刚",
                "status": "active",
                "valid_from": None,
                "valid_through": None,
                "structured_facts": {
                    "person_name": "姜刚",
                    "employment_status": "active",
                    "dispatch_status": "assigned",
                    "current_project": "东黄复线",
                    "available_after": "2026-06-30",
                },
            },
            {
                "material_id": "c" * 32,
                "version": 1,
                "name": "朱桂伟-CP3证书",
                "category": "personnel_social_security",
                "group_key": "person_zhu_guiwei",
                "group_title": "朱桂伟",
                "status": "inactive",
                "valid_from": date(2023, 5, 1),
                "valid_through": date(2028, 5, 1),
                "structured_facts": {
                    "person_name": "朱桂伟",
                    "employment_status": "active",
                    "dispatch_status": "available",
                },
            },
        ]

    def require_admin(self, _actor_id: str) -> None:
        if not self.is_admin:
            raise NotFound()

    def profile(self, _actor_id: str) -> dict:
        return self._profile

    def materials(self, _actor_id: str) -> list[dict]:
        return list(self._materials)

    def material(self, _actor_id: str, material_id: str) -> dict:
        for row in self._materials:
            if row["material_id"] == material_id:
                return dict(row)
        raise NotFound()

    def _checked_path(self, row: dict) -> Path:
        path = self.store.resolve(row["path"])
        data = path.read_bytes()
        assert len(data) == row["size_bytes"]
        assert sha256(data).hexdigest() == row["sha256"]
        return path

    def update_personnel_group_status(self, actor_id, group_key, req, *, source_channel="web"):
        if self.conflict_on == "personnel_status":
            raise Conflict("stale")
        self.calls.append(("update_personnel_group_status", (actor_id, group_key, req), {"source_channel": source_channel}))
        peers = [m for m in self._materials if m["group_key"] == group_key]
        return {"group_key": group_key, "total_count": len(peers), "updated_count": len(peers)}

    def rename_material_group(self, actor_id, group_key, req, *, source_channel="web"):
        self.calls.append(("rename_material_group", (actor_id, group_key, req), {"source_channel": source_channel}))
        return {"group_key": group_key, "group_title": req.group_title, "total_count": 2, "updated_count": 2}

    def batch_update_status(self, actor_id, req, *, source_channel="web"):
        self.calls.append(("batch_update_status", (actor_id, req), {"source_channel": source_channel}))
        return {"updated_count": len(req.items), "materials": []}

    def edit_material(self, actor_id, material_id, patch, *, source_channel="web"):
        if self.conflict_on == "material_edit":
            raise Conflict("stale")
        self.calls.append(("edit_material", (actor_id, material_id, patch), {"source_channel": source_channel}))
        return {"material_id": material_id, "version": (patch.expected_version or 1) + 1}

    def put_profile(self, actor_id, req, *, source_channel="web"):
        self.calls.append(("put_profile", (actor_id, req), {"source_channel": source_channel}))
        return {"revision": (req.expected_revision or 0) + 1, "fields": req.fields}


def _make_ctx(tmp_path: Path, *, is_admin: bool = True, conflict_on: str | None = None):
    library = _FakeLibrary(tmp_path, is_admin=is_admin, conflict_on=conflict_on)
    store = _FakeStore()
    row = {
        "owner_user_id": "1" * 32,
        "thread_id": "2" * 32,
        "state_json": {"selected_group_keys": []},
    }
    return tools.Context(library=library, store=store, conn=None, row=row), library, store


# --- Notifications ---

def test_sanitize_changes_and_webhook_hook():
    cleaned = notifications.sanitize_changes([
        {"field": "在职\n状态", "before": "在职", "after": "已离职\x00"},
        {"field": "相同字段", "before": "不变", "after": "不变"},
        {"field": "   ", "before": "a", "after": "b"},
        {"field": "长文本", "before": "x" * 100, "after": "y", "target": "姜刚\t档"},
    ])
    assert len(cleaned) == 2
    assert cleaned[0] == {"field": "在职 状态", "before": "在职", "after": "已离职"}
    assert cleaned[1]["before"].endswith("…") and len(cleaned[1]["before"]) == 80
    assert cleaned[1]["target"] == "姜刚 档"

    event = {
        "notification_id": "f" * 32,
        "severity": "high",
        "title": "公司基础档案已修改",
        "summary": "变更 1 项",
        "actor_username": "admin",
        "source_channel": "assistant",
        "changes": [{"field": "联系电话", "before": "0532-1", "after": "0532-2"}],
    }
    payload = notifications.format_webhook_payload(event)
    assert payload["event"] == "company_archive.notification"
    assert "[HIGH] 公司基础档案已修改" in payload["text"]
    assert "0532-1 → 0532-2" in payload["text"]

    received: list[dict] = []
    done = threading.Event()

    def _hook(data: dict) -> None:
        received.append(data)
        done.set()

    notifications.set_webhook_hook(_hook)
    try:
        notifications.dispatch_webhook_async(event)
        assert done.wait(timeout=2.0)
        assert received[0]["notification"]["notification_id"] == "f" * 32
    finally:
        notifications.set_webhook_hook(None)


def test_notification_routes_validation(monkeypatch):
    app = FastAPI()
    called: list[tuple] = []

    monkeypatch.setattr(
        notifications,
        "list_notifications",
        lambda _db, uid, limit=30, unread_only=False: (
            called.append(("list", uid, limit, unread_only))
            or {"unread_count": 2, "items": []}
        ),
    )
    monkeypatch.setattr(
        notifications,
        "mark_notifications_read",
        lambda _db, uid, notification_ids=None, mark_all=False: (
            called.append(("read", uid, notification_ids, mark_all))
            or {"unread_count": 0}
        ),
    )
    notifications.install_notification_routes(app, object(), lambda: {"user_id": "1" * 32, "role": "superadmin"})
    client = TestClient(app)

    r1 = client.get("/notifications?limit=15&unread_only=true")
    assert r1.status_code == 200 and r1.json() == {"unread_count": 2, "items": []}
    assert called[-1] == ("list", "1" * 32, 15, True)

    r2 = client.post("/notifications/read", json={"notification_ids": ["a" * 32]})
    assert r2.status_code == 200 and r2.json() == {"unread_count": 0}
    assert called[-1] == ("read", "1" * 32, ["a" * 32], False)

    assert client.post("/notifications/read", json={"notification_ids": ["not-hex"]}).status_code == 422
    assert client.post("/notifications/read", json={"all": True, "extra": 1}).status_code == 422


# --- Schemas & runtime metadata ---

def test_tool_schemas_forbid_confirmation_flags_and_have_runtime_labels():
    forbidden = {"confirm", "confirmed", "approved", "approve", "mark_human_verified", "skip_confirm"}
    for name, (model, _desc) in TOOLS.items():
        assert name in _LABELS, f"Missing runtime label for tool {name}"
        props = set(model.model_json_schema().get("properties", {}).keys())
        assert not (props & forbidden), f"Tool {name} exposes forbidden flag: {props & forbidden}"

    audit = Audit(risks=["labor_contract", "dispatch"])
    assert audit.risks == ["labor_contract", "dispatch"]

    plan = SearchPlan(registered_major="机电工程", project_manager_name="朱桂伟")
    assert plan.registered_major == "机电工程"
    assert plan.project_manager_name == "朱桂伟"

    with pytest.raises(ValidationError):
        ProposeProfileUpdate(fields={"contact_phone": "123"})  # missing required source_note

    for tname in (
        "archive_get_company_profile",
        "archive_propose_personnel_status",
        "archive_propose_group_action",
        "archive_propose_material_edit",
        "archive_propose_profile_update",
        "archive_export_zip",
    ):
        assert _call_summary(tname, {}) is not None
    assert "待确认变更卡" in _result_summary("archive_propose_profile_update", {"diffs": [{"field": "a"}]})
    assert "ZIP" in _result_summary("archive_export_zip", {"group_count": 2, "file_count": 5})


# --- Migration check ---

def test_migration_015_allows_zip_export_mode():
    sql = Path(r"F:\company-bid\src\company_bid\platform\migrations\015_team_notifications.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE team_notifications" in sql
    assert "CREATE TABLE team_notification_reads" in sql
    assert "archive_assistant_exports_mode_check" in sql
    assert "'zip'" in sql


# --- Assistant mutation confirmation workflow ---

def test_personnel_status_propose_confirm_and_prevent_double_apply(tmp_path):
    ctx, lib, store = _make_ctx(tmp_path)
    args = ProposePersonnelStatus.model_validate({
        "items": [
            {
                "group_key": "person_jiang_gang",
                "dispatch_status": "available",
                "current_project": "",
                "available_after": "",
            },
            {
                "group_key": "person_zhu_guiwei",
                "employment_status": "resigned",
            },
        ],
        "source_note": "东黄复线已完工，朱桂伟离职",
    })
    proposed = tools._run(ctx, "archive_propose_personnel_status", args)
    assert proposed["pending_confirmation"] is True
    assert proposed["severity"] == "high"  # resigned escalates severity
    assert len(lib.calls) == 0  # NEVER mutates DB on propose!
    assert store.cards[-1]["kind"] == "mutation_proposal"
    assert store.cards[-1]["resolved"] is False

    pid = proposed["proposal_id"]
    applied = tools._action(ctx, "confirm_mutation", {"proposal_id": pid}, card_id="mutation-" + pid)
    assert applied["status"] == "applied"
    assert applied["notified_team"] is True
    assert len(lib.calls) == 2
    assert all(kw["source_channel"] == "assistant" for _, _, kw in lib.calls)
    first_req = lib.calls[0][1][2]
    assert first_req.dispatch_status == "available"
    assert first_req.current_project is None
    assert first_req.available_after is None
    assert store.cards[-1]["resolved"] is True
    assert store.cards[-1]["payload"]["status"] == "applied"

    with pytest.raises(ArchiveAssistantError) as exc_info:
        tools._action(ctx, "confirm_mutation", {"proposal_id": pid}, card_id="mutation-" + pid)
    assert exc_info.value.status == 409
    assert exc_info.value.code == "mutation_already_resolved"


def test_cancel_mutation_non_admin_and_conflict(tmp_path):
    ctx, lib, store = _make_ctx(tmp_path)
    args = ProposeGroupAction(group_key="person_jiang_gang", operation="rename", group_title="姜刚（高级）")
    proposed = tools._run(ctx, "archive_propose_group_action", args)
    pid = proposed["proposal_id"]
    cancelled = tools._action(ctx, "cancel_mutation", {"proposal_id": pid}, card_id=None)
    assert cancelled["status"] == "cancelled"
    assert len(lib.calls) == 0
    assert store.cards[-1]["resolved"] is True

    # Non-admin blocked with 403
    ctx2, lib2, _ = _make_ctx(tmp_path, is_admin=False)
    p2 = tools._run(ctx2, "archive_propose_group_action", ProposeGroupAction(group_key="person_jiang_gang", operation="deactivate"))
    with pytest.raises(ArchiveAssistantError) as exc_admin:
        tools._action(ctx2, "confirm_mutation", {"proposal_id": p2["proposal_id"]}, card_id=None)
    assert exc_admin.value.status == 403
    assert len(lib2.calls) == 0

    # Optimistic lock conflict keeps proposal un-applied and surfaces 409
    ctx3, _, _ = _make_ctx(tmp_path, conflict_on="material_edit")
    p3 = tools._run(ctx3, "archive_propose_material_edit", ProposeMaterialEdit(material_id="a" * 32, name="姜刚-新职称证"))
    with pytest.raises(ArchiveAssistantError) as exc_conflict:
        tools._action(ctx3, "confirm_mutation", {"proposal_id": p3["proposal_id"]}, card_id=None)
    assert exc_conflict.value.status == 409
    assert exc_conflict.value.code == "archive_conflict"
    assert ctx3.state["pending_mutations"][p3["proposal_id"]]["status"] == "pending"


def test_group_action_material_edit_and_profile_update_confirm(tmp_path):
    ctx, lib, _ = _make_ctx(tmp_path)

    # Profile read
    prof = tools._run(ctx, "archive_get_company_profile", TOOLS["archive_get_company_profile"][0]())
    assert prof["revision"] == 3
    assert "bank_account" in prof["missing_core_keys"]

    # Activate inactive group
    p_act = tools._run(ctx, "archive_propose_group_action", ProposeGroupAction(group_key="person_zhu_guiwei", operation="activate"))
    assert p_act["severity"] == "info"
    tools._action(ctx, "confirm_mutation", {"proposal_id": p_act["proposal_id"]}, card_id=None)
    assert lib.calls[-1][0] == "batch_update_status"
    assert lib.calls[-1][2]["source_channel"] == "assistant"

    # Partial material edit (merge + clear key with None)
    p_edit = tools._run(ctx, "archive_propose_material_edit", ProposeMaterialEdit(
        material_id="a" * 32,
        valid_through="2030-06-30",
        structured_facts={"certificate_no": "鲁高2020-001", "current_project": None},
        source_note="复核原件",
    ))
    assert p_edit["severity"] == "warning"
    tools._action(ctx, "confirm_mutation", {"proposal_id": p_edit["proposal_id"]}, card_id=None)
    patch_sent = lib.calls[-1][1][2]
    assert patch_sent.expected_version == 2
    assert patch_sent.structured_facts["certificate_no"] == "鲁高2020-001"
    assert "current_project" not in patch_sent.structured_facts
    assert patch_sent.structured_facts["registered_major"] == "机电工程"  # preserved!

    # Profile update preserves untouched keys & sources
    p_prof = tools._run(ctx, "archive_propose_profile_update", ProposeProfileUpdate(
        fields={"contact_phone": "0532-99991111", "postal_code": "266000"},
        source_note="行政部通知",
    ))
    assert p_prof["severity"] == "high"
    tools._action(ctx, "confirm_mutation", {"proposal_id": p_prof["proposal_id"]}, card_id=None)
    prof_req = lib.calls[-1][1][1]
    assert prof_req.fields["company_name"] == "测试防腐科技有限公司"
    assert prof_req.fields["contact_phone"] == "0532-99991111"
    assert prof_req.sources["company_name"] == "营业执照副本"
    assert prof_req.sources["postal_code"] == "行政部通知"


# --- ZIP export ---

def test_export_zip_bundles_originals_and_inventory(tmp_path, monkeypatch):
    ctx, lib, store = _make_ctx(tmp_path)
    src_dir = tmp_path / "library-objects" / "demo"
    src_dir.mkdir(parents=True)
    f1 = src_dir / "one.pdf"
    f2 = src_dir / "two.pdf"
    f1.write_bytes(b"%PDF-1.4 file one")
    f2.write_bytes(b"%PDF-1.4 file two duplicate name")

    pkg = ArchivePackage(
        group_id="g1",
        group_key="perf_alpha",
        category="performance_contract",
        title="国家管网/阴保合同:2025",
        facts={},
        page_roles={"has_invoice": False},
        known_gaps=["未标注发票"],
        materials=[
            {
                "material_id": "d" * 32,
                "version": 1,
                "name": "合同首页",
                "filename": "合同.pdf",
                "path": "library-objects/demo/one.pdf",
                "size_bytes": f1.stat().st_size,
                "sha256": sha256(f1.read_bytes()).hexdigest(),
                "valid_through": None,
            },
            {
                "material_id": "e" * 32,
                "version": 2,
                "name": "合同签章页",
                "filename": "合同.pdf",
                "path": "library-objects/demo/two.pdf",
                "size_bytes": f2.stat().st_size,
                "sha256": sha256(f2.read_bytes()).hexdigest(),
                "valid_through": date(2028, 1, 1),
            },
        ],
    )
    monkeypatch.setattr(tools, "_catalog", lambda _lib, _uid: ({"perf_alpha": pkg}, None))
    ctx.state["selected_group_keys"] = ["perf_alpha"]

    card = tools._action(ctx, "export_zip", {"title": "酒泉投标原件"}, card_id=None)
    assert card["mode"] == "zip"
    assert card["group_count"] == 1
    assert card["file_count"] == 2
    assert card["filename"] == "酒泉投标原件.zip"
    assert store.exports[-1]["mode"] == "zip"

    zip_path = lib.store.resolve(store.exports[-1]["storage_key"])
    assert zip_path.is_file()
    with ZipFile(zip_path) as zf:
        names = zf.namelist()
        assert "00_资料清单与缺件说明.txt" in names
        assert any(n.endswith("/合同.pdf") for n in names)
        assert any(n.endswith("/合同_2.pdf") for n in names)
        manifest = zf.read("00_资料清单与缺件说明.txt").decode("utf-8-sig")
        assert "原件总数：2 件" in manifest
        assert "未标注发票" in manifest


# --- Audit labor_contract & dispatch + SearchPlan filters ---

def test_audit_flags_labor_contract_and_dispatch_overdue(tmp_path, monkeypatch):
    ctx, _, _ = _make_ctx(tmp_path)
    past = (date.today() - timedelta(days=10)).isoformat()
    pkgs = {
        "p_overdue": ArchivePackage(
            group_id="g1",
            group_key="p_overdue",
            category="personnel_social_security",
            title="姜刚",
            facts={},
            page_roles={"has_social_security": True, "has_labor_contract": False},
            known_gaps=[],
            materials=[{
                "name": "职称证",
                "valid_through": None,
                "structured_facts": {
                    "employment_status": "active",
                    "dispatch_status": "assigned",
                    "current_project": "老项目",
                    "available_after": past,
                },
            }],
        ),
        "p_incomplete": ArchivePackage(
            group_id="g2",
            group_key="p_incomplete",
            category="personnel_social_security",
            title="李四",
            facts={},
            page_roles={"has_labor_contract": True},
            known_gaps=[],
            materials=[{
                "name": "建造师证",
                "valid_through": None,
                "structured_facts": {
                    "employment_status": "active",
                    "dispatch_status": "assigned",
                },
            }],
        ),
        "p_resigned": ArchivePackage(
            group_id="g3",
            group_key="p_resigned",
            category="personnel_social_security",
            title="王离职",
            facts={},
            page_roles={"has_labor_contract": True},
            known_gaps=[],
            materials=[{
                "name": "旧证",
                "valid_through": None,
                "structured_facts": {
                    "employment_status": "resigned",
                    "dispatch_status": "assigned",
                },
            }],
        ),
    }
    monkeypatch.setattr(tools, "_catalog", lambda _lib, _uid: (pkgs, None))

    res = tools._audit(ctx, Audit(risks=["labor_contract", "dispatch"]))
    by_key = {item["group_key"]: item for item in res["items"]}
    assert "p_overdue" in by_key and by_key["p_overdue"]["priority"] == 1
    assert any("劳动合同" in s for s in by_key["p_overdue"]["issues"])
    assert any("已过预计释放日期" in s for s in by_key["p_overdue"]["issues"])
    assert "p_incomplete" in by_key and by_key["p_incomplete"]["priority"] == 2
    assert any("未填写当前项目与预计释放日期" in s for s in by_key["p_incomplete"]["issues"])
    assert "p_resigned" not in by_key


def test_matched_packages_filters_registered_major_and_project_manager():
    class _MiniIndex:
        performances = [1, 2]
        personnel = [1, 2]

        def search_performances(self, **_kw):
            return {
                "confirmed_total": 2,
                "needs_verification_total": 0,
                "excluded_count": 0,
                "items": [
                    {"group_id": "perf1", "match_tier": "confirmed", "relevance": 1.0, "unverified_conditions": []},
                    {"group_id": "perf2", "match_tier": "confirmed", "relevance": 0.9, "unverified_conditions": []},
                ],
            }

        def search_personnel(self, **_kw):
            return {
                "confirmed_total": 2,
                "needs_verification_total": 0,
                "excluded_count": 0,
                "items": [
                    {"group_id": "pers1", "match_tier": "confirmed", "relevance": 1.0, "unverified_conditions": []},
                    {"group_id": "pers2", "match_tier": "confirmed", "relevance": 0.9, "unverified_conditions": []},
                ],
            }

    pkgs = {
        "perf_1": ArchivePackage("perf1", "perf_1", "performance_contract", "酒泉阴保项目", {}, {}, [],
                                 [{"name": "合同", "structured_facts": {"project_manager_name": "朱桂伟"}}]),
        "perf_2": ArchivePackage("perf2", "perf_2", "performance_contract", "海南管网项目", {}, {}, [],
                                 [{"name": "合同", "structured_facts": {"project_manager_name": "付台辉"}}]),
        "pers_1": ArchivePackage("pers1", "pers_1", "personnel_social_security", "张胜国", {}, {}, [],
                                 [{"name": "二建证", "structured_facts": {"registered_major": "机电工程"}}]),
        "pers_2": ArchivePackage("pers2", "pers_2", "personnel_social_security", "卢少同", {}, {}, [],
                                 [{"name": "高工证", "structured_facts": {"registered_major": "化学工程"}}]),
    }

    pers_hits, pers_counts = _matched_packages(pkgs, _MiniIndex(), SearchPlan(registered_major="机电"))
    assert [p.group_key for p, _ in pers_hits] == ["pers_1"]
    assert pers_counts == {"confirmed_total": 1, "needs_verification_total": 0, "excluded_count": 1}

    perf_hits, perf_counts = _matched_packages(pkgs, _MiniIndex(), SearchPlan(project_manager_name="朱桂伟"))
    assert [p.group_key for p, _ in perf_hits] == ["perf_1"]
    assert perf_counts == {"confirmed_total": 1, "needs_verification_total": 0, "excluded_count": 1}


def test_actor_query_includes_username_and_internal_error_not_masked_as_422(tmp_path):
    from company_bid.platform.db import Database
    from company_bid.platform.library_m3 import Library

    captured_sql: list[str] = []

    class _FakeCursor:
        def fetchone(self):
            return {"user_id": "1" * 32, "username": "admin", "role": "superadmin"}

    class _FakeConn:
        def execute(self, sql, params=()):
            captured_sql.append(sql)
            return _FakeCursor()

    actor = Database._actor(_FakeConn(), "1" * 32, lock=True)
    assert "username" in captured_sql[0]
    assert actor["username"] == "admin"
    assert Library._actor_username({"user_id": "1" * 32, "role": "superadmin"}, "abcdef12" + "0" * 24) == "abcdef12"
    assert Library._actor_username({"username": "alice"}, "1" * 32) == "alice"

    ctx, lib, _ = _make_ctx(tmp_path)
    proposed = tools._run(ctx, "archive_propose_personnel_status", ProposePersonnelStatus.model_validate({
        "items": [{"group_key": "person_jiang_gang", "dispatch_status": "available"}],
    }))

    def _boom(*_args, **_kwargs):
        raise KeyError("unexpected_internal_key")

    lib.update_personnel_group_status = _boom
    with pytest.raises(ArchiveAssistantError) as exc_info:
        tools._action(ctx, "confirm_mutation", {"proposal_id": proposed["proposal_id"]}, card_id=None)
    assert exc_info.value.status == 500
    assert exc_info.value.code == "archive_mutation_failed"
