"""Offline unit tests for Batch 2C: per-project confirmation checklist, pre-run decisions, and $0 draft patch."""

from __future__ import annotations

from datetime import date, timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from company_bid.platform import project_confirmations as pc
from company_bid.platform.db import NotFound


def _sample_materials(today: date) -> list[dict]:
    return [
        {
            "material_id": "1" * 32,
            "version": 1,
            "name": "姜刚-高级职称证",
            "category": "personnel_social_security",
            "group_key": "g018",
            "group_title": "姜刚",
            "status": "active",
            "valid_through": today + timedelta(days=30),  # expiring within 60d
            "structured_facts": {
                "person_name": "姜刚",
                "employment_status": "active",
                "dispatch_status": "assigned",
                "current_project": "东黄复线",
                "available_after": (today - timedelta(days=5)).isoformat(),
                "certificate_name": "高级工程师",
                "registered_major": "机电工程",
            },
        },
        {
            "material_id": "2" * 32,
            "version": 1,
            "name": "王离职-旧证",
            "category": "personnel_social_security",
            "group_key": "g099",
            "group_title": "王离职",
            "status": "active",
            "valid_through": today - timedelta(days=2),  # expired
            "structured_facts": {
                "person_name": "王离职",
                "employment_status": "resigned",
                "dispatch_status": "available",
            },
        },
        {
            "material_id": "3" * 32,
            "version": 1,
            "name": "朱桂伟-CP3证",
            "category": "personnel_social_security",
            "group_key": "g022",
            "group_title": "朱桂伟",
            "status": "active",
            "valid_through": today + timedelta(days=400),
            "structured_facts": {
                "person_name": "朱桂伟",
                "employment_status": "active",
                "dispatch_status": "available",
                "certificate_name": "AMPP NACE CP3",
                "has_social_security": True,
                "has_labor_contract": True,
            },
        },
        {
            "material_id": "4" * 32,
            "version": 1,
            "name": "合同首页",
            "category": "performance_contract",
            "group_key": "g004",
            "group_title": "第三输油处2024年阴保项目",
            "status": "active",
            "valid_through": None,
            "structured_facts": {
                "client_name": "国家管网第三输油处",
                "signed_year": "2024",
                "contract_amount_wan": 285.5,
                "project_manager_name": "朱桂伟",
                "has_contract_stamp": True,
                "has_invoice": False,
                "has_acceptance": True,
            },
        },
        {
            "material_id": "5" * 32,
            "version": 1,
            "name": "旧合同",
            "category": "performance_contract",
            "group_key": "g005",
            "group_title": "已停用业绩",
            "status": "inactive",
            "valid_through": None,
            "structured_facts": {},
        },
    ]


def test_payload_normalization_and_validation():
    payload = pc.ProjectConfirmationPayload.model_validate({
        "personnel_assignments": [
            {"role": "项目负责人（项目经理）", "group_key": "g022", "note": "  主责  "},
            {"role": "项目负责人（项目经理）", "group_key": "g022", "note": "重复项"},
            {"role": "技术负责人", "group_key": "g018", "note": "   "},
        ],
        "selected_performance_keys": ["g004", "g004", "g005"],
        "bid_params": {"package_no": " 01包 ", "contact_email": "   "},
    })
    assert len(payload.personnel_assignments) == 2
    assert payload.personnel_assignments[0].note == "主责"
    assert payload.personnel_assignments[1].note is None
    assert payload.selected_performance_keys == ["g004", "g005"]
    assert payload.bid_params.package_no == "01包"
    assert payload.bid_params.contact_email is None
    assert payload.is_empty() is False

    assert pc.ProjectConfirmationPayload().is_empty() is True

    with pytest.raises(ValidationError):
        pc.ProjectConfirmationPayload.model_validate({"unknown_key": 1})


def test_evaluate_confirmation_deterministic_warnings():
    today = date(2026, 12, 7)
    materials = _sample_materials(today)
    payload = pc.ProjectConfirmationPayload.model_validate({
        "personnel_assignments": [
            {"role": "项目负责人（项目经理）", "group_key": "g018"},
            {"role": "安全负责人（安全员）", "group_key": "g018"},  # duplicate multi-role
            {"role": "技术负责人", "group_key": "g099"},  # resigned + expired
            {"role": "授权委托人", "group_key": "g022"},  # clean
            {"role": "资料员", "group_key": "g404"},  # missing
        ],
        "selected_performance_keys": ["g004", "g005"],
    })
    res = pc.evaluate_confirmation(payload, materials, today=today)
    codes = {(w["target_key"], w["code"], w["severity"]) for w in res["warnings"]}
    assert ("g018", "person_assigned", "warning") in codes
    assert ("g018", "cert_expiring", "warning") in codes
    assert ("g018", "missing_social_security", "info") in codes
    assert ("g018", "missing_labor_contract", "info") in codes
    assert ("g018", "person_multi_role", "info") in codes
    assert ("g099", "person_resigned", "high") in codes
    assert ("g099", "cert_expired", "high") in codes
    assert ("g404", "group_missing", "high") in codes
    assert ("g004", "missing_proofs", "info") in codes
    assert ("g005", "group_inactive", "high") in codes
    # Verify overdue text for Jiang Gang
    assigned_msg = next(w["message"] for w in res["warnings"] if w["code"] == "person_assigned")
    assert "已过预计释放日期" in assigned_msg
    # Clean person produces no warnings
    zhu_warnings = [w for w in res["warnings"] if w["target_key"] == "g022"]
    assert zhu_warnings == []


def test_confirmation_to_decisions_compatible_with_freeze_blind():
    harness_root = Path(r"F:\company-bid\experiments")
    if str(harness_root) not in sys.path:
        sys.path.insert(0, str(harness_root))
    from deepseek_harness import freeze_blind

    tender_sha = "a" * 64
    materials = _sample_materials(date(2026, 12, 7))
    assert pc.confirmation_to_decisions(pc.ProjectConfirmationPayload(), materials, tender_sha) is None

    payload = pc.ProjectConfirmationPayload.model_validate({
        "personnel_assignments": [{"role": "项目负责人（项目经理）", "group_key": "g022", "note": "拟派"}],
        "selected_performance_keys": ["g004", "g005"],  # g005 is inactive -> skipped
        "bid_params": {"package_no": "02包", "contact_phone": "0532-88889999"},
    })
    doc = pc.confirmation_to_decisions(
        payload,
        materials,
        tender_sha,
        existing_decisions=[{"id": "confirm_person_01", "statement": "已有决定"}],
    )
    assert doc is not None
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    source_id, approved = freeze_blind.project_decisions(raw, tender_sha)
    assert source_id.startswith("project-decisions-")
    ids = [item["authorization_id"] for item in approved]
    assert "confirm_person_01" in ids and "confirm_person_01_2" in ids
    assert "confirm_perf_01" in ids
    assert "confirm_param_package_no" in ids
    # No bare 【待办】 tag anywhere
    assert all("【待办】" not in item["statement"] for item in approved)


def test_apply_confirmation_to_draft_slots_mounting_and_idempotency(tmp_path: Path):
    db_path = tmp_path / "draft.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE chapters (role TEXT, key TEXT, position INTEGER, body TEXT, rev INTEGER, PRIMARY KEY (role, key))")
    ch1 = {
        "blocks": [
            {"type": "heading", "level": 1, "text": "一、投标函"},
            {"type": "p", "text": "标段/包号：________"},
            {"type": "p", "text": "联系电话：0532-已有电话不覆盖"},
            {
                "type": "table",
                "rows": [
                    ["委托代理人", "【待办-P1：核填授权代表姓名】", "电子邮箱", ""],
                    ["邮政编码", "____", "联系电话", "010-99998888"],
                ],
            },
            {"type": "group", "group_id": "library-group-performance_contract-g004", "caption": "已有业绩"},
        ],
        "sources": [],
    }
    issues = {"blocks": [{"type": "heading", "level": 1, "text": "P0"}], "sources": []}
    conn.execute("INSERT INTO chapters VALUES ('bid', 'ch1', 1, ?, 1)", (json.dumps(ch1, ensure_ascii=False),))
    conn.execute("INSERT INTO chapters VALUES ('issues', 'p0', 1, ?, 1)", (json.dumps(issues, ensure_ascii=False),))
    conn.commit()
    conn.close()

    manifest = {
        "groups": [
            {"group_id": "library-group-personnel_social_security-g022", "category": "personnel_social_security", "title": "朱桂伟"},
            {"group_id": "library-group-performance_contract-g004", "category": "performance_contract", "title": "已有业绩"},
            {"group_id": "library-group-performance_contract-g006", "category": "performance_contract", "title": "新增业绩"},
        ]
    }
    materials = [
        *_sample_materials(date(2026, 12, 7)),
        {
            "material_id": "6" * 32, "version": 1, "name": "新增合同", "category": "performance_contract",
            "group_key": "g006", "group_title": "新增业绩", "status": "active", "valid_through": None,
            "structured_facts": {"signed_year": "2025", "contract_amount_wan": 500},
        },
        {
            "material_id": "7" * 32, "version": 1, "name": "出稿后新传", "category": "performance_contract",
            "group_key": "g007", "group_title": "未冻结业绩", "status": "active", "valid_through": None,
            "structured_facts": {},
        },
    ]
    payload = pc.ProjectConfirmationPayload.model_validate({
        "personnel_assignments": [{"role": "授权委托人", "group_key": "g022"}],
        "selected_performance_keys": ["g004", "g006", "g007"],
        "bid_params": {"package_no": "01包", "contact_email": "bid@example.com", "postal_code": "266000", "contact_phone": "0532-1111"},
    })
    evaluated = pc.evaluate_confirmation(payload, materials, today=date(2026, 12, 7))
    snapshot = {"revision": 2, "payload": payload.model_dump(mode="json"), **evaluated}

    first = pc.apply_confirmation_to_draft(db_path, manifest, snapshot)
    assert first["slot_fills"] == 4  # package_no + authorized_rep (derived from 授权委托人) + email + postal_code
    assert first["mounted_groups"] == 2  # g022 + g006 (g004 already mounted, g007 unfrozen)
    assert len(first["skipped_unfrozen_groups"]) == 1 and "g007" in first["skipped_unfrozen_groups"][0]

    conn = sqlite3.connect(str(db_path))
    updated_ch1 = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch1'").fetchone()[0])
    assert updated_ch1["blocks"][1]["text"] == "标段/包号：01包"
    assert updated_ch1["blocks"][2]["text"] == "联系电话：0532-已有电话不覆盖"
    tbl = updated_ch1["blocks"][3]["rows"]
    assert tbl[0][1] == "朱桂伟"
    assert tbl[0][3] == "bid@example.com"
    assert tbl[1][1] == "266000"
    assert tbl[1][3] == "010-99998888"  # existing non-blank value preserved

    pack_blocks = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='confirmed_pack'").fetchone()[0])["blocks"]
    mounted_ids = [b["group_id"] for b in pack_blocks if b.get("type") == "group"]
    assert mounted_ids == [
        "library-group-personnel_social_security-g022",
        "library-group-performance_contract-g006",
    ]
    conn.close()

    # Second call is idempotent (no duplicate chapters, 0 re-fills)
    second = pc.apply_confirmation_to_draft(db_path, manifest, {**snapshot, "revision": 3})
    assert second["slot_fills"] == 0
    conn = sqlite3.connect(str(db_path))
    bid_keys = [r[0] for r in conn.execute("SELECT key FROM chapters WHERE role='bid' ORDER BY position").fetchall()]
    assert bid_keys == ["ch1", "confirmed_pack"]
    issue_keys = [r[0] for r in conn.execute("SELECT key FROM chapters WHERE role='issues' ORDER BY position").fetchall()]
    assert issue_keys == ["p0", "confirmed_summary"]
    conn.close()


def test_confirmation_routes_and_migration(monkeypatch):
    sql = Path(r"F:\company-bid\src\company_bid\platform\migrations\016_project_confirmations.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE project_confirmations" in sql

    app = FastAPI()
    actor_state = {"user_id": "1" * 32, "role": "superadmin", "owner": True}

    def _current_user():
        return {"user_id": actor_state["user_id"], "role": actor_state["role"]}

    def _owned_project(_pid, _actor):
        if not actor_state["owner"]:
            raise NotFound()

    monkeypatch.setattr(
        pc, "get_project_confirmation",
        lambda _db, _lib, _actor, pid: {
            "project_id": pid, "revision": 0, "updated_at": None, "can_edit": actor_state["owner"],
            "role_presets": list(pc.DEFAULT_ROLE_PRESETS),
            "payload": pc.ProjectConfirmationPayload().model_dump(mode="json"),
            "resolved": {"personnel": [], "performances": []}, "warnings": [],
        },
    )
    monkeypatch.setattr(
        pc, "put_project_confirmation",
        lambda _db, _lib, _actor, pid, body: {
            "project_id": pid, "revision": (body.expected_revision or 0) + 1, "updated_at": "2026-12-07T00:00:00+08:00",
            "can_edit": True, "role_presets": list(pc.DEFAULT_ROLE_PRESETS),
            "payload": {
                "personnel_assignments": [a.model_dump(mode="json") for a in body.personnel_assignments],
                "selected_performance_keys": body.selected_performance_keys,
                "bid_params": body.bid_params.model_dump(mode="json"),
            },
            "resolved": {"personnel": [], "performances": []}, "warnings": [],
        },
    )
    pc.install_project_confirmation_routes(app, object(), object(), _current_user, _owned_project)
    client = TestClient(app)

    pid = "a" * 32
    assert client.get(f"/projects/{pid}/confirmation").status_code == 200
    r_put = client.put(f"/projects/{pid}/confirmation", json={
        "expected_revision": 0,
        "personnel_assignments": [{"role": "项目负责人（项目经理）", "group_key": "g022"}],
        "selected_performance_keys": ["g004"],
        "bid_params": {"package_no": "01包"},
    })
    assert r_put.status_code == 200 and r_put.json()["revision"] == 1
    assert client.put(f"/projects/{pid}/confirmation", json={"extra_bad": True}).status_code == 422

    actor_state["owner"] = False
    assert client.get(f"/projects/{pid}/confirmation").status_code == 200
    with pytest.raises(NotFound):
        client.put(f"/projects/{pid}/confirmation", json={"bid_params": {"package_no": "02包"}})


def test_blind4_offline_republish_rejects_existing_internal_meta(tmp_path: Path, monkeypatch):
    """Historical Blind #4 replay stays read-only and is rejected for existing internal meta leakage."""
    repo_root = Path(__file__).resolve().parents[1]
    src_work = repo_root / ".local" / "local-try" / "store" / "dsh" / "cf8fa8838fc9d410167b46f7"
    src_db = src_work / "draft" / "draft.sqlite"
    src_manifest = src_work / "manifest.private.local.json"
    if not (src_db.is_file() and src_manifest.is_file()):
        pytest.skip("Local Blind #4 frozen draft not present in workspace.")

    out_dir = tmp_path / "draft"
    out_dir.mkdir()
    dst_db = out_dir / "draft.sqlite"
    sconn = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
    dconn = sqlite3.connect(str(dst_db))
    sconn.backup(dconn)
    dconn.close()
    sconn.close()

    manifest_obj = json.loads(src_manifest.read_text(encoding="utf-8-sig"))
    pers_group = next(g for g in manifest_obj["groups"] if g["category"] == "personnel_social_security")
    perf_group = next(g for g in manifest_obj["groups"] if g["category"] == "performance_contract")
    pers_key = pers_group["group_id"].removeprefix("library-group-personnel_social_security-")
    perf_key = perf_group["group_id"].removeprefix("library-group-performance_contract-")

    snapshot = {
        "revision": 1,
        "payload": {
            "personnel_assignments": [{"role": "项目负责人（项目经理）", "group_key": pers_key}],
            "selected_performance_keys": [perf_key],
            "bid_params": {"package_no": "01包", "postal_code": "266000"},
        },
        "resolved": {
            "personnel": [{
                "role": "项目负责人（项目经理）",
                "group_key": pers_key,
                "group_id": pers_group["group_id"],
                "title": pers_group["title"],
                "employment_label": "在职",
                "dispatch_label": "可拟派",
                "certificates": ["测试证书"],
                "registered_majors": [],
            }],
            "performances": [{
                "group_key": perf_key,
                "group_id": perf_group["group_id"],
                "title": perf_group["title"],
                "client_name": "测试业主",
                "signed_year": "2024",
                "contract_amount_wan": 100,
                "project_manager_name": None,
            }],
        },
        "warnings": [],
    }
    pc.apply_confirmation_to_draft(dst_db, manifest_obj, snapshot)

    harness_dir = str(repo_root / "experiments" / "deepseek_harness")
    if harness_dir not in sys.path:
        sys.path.insert(0, harness_dir)
    import draft
    import knowledge

    monkeypatch.setenv("DSH_BID_MANIFEST", str(src_manifest))
    monkeypatch.setenv("DSH_BID_OUTPUT", str(out_dir))
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    knowledge._loaded.cache_clear()
    try:
        with pytest.raises(draft.GuardrailRejected) as exc_info:
            draft.publish_current("内蒙古西部天然气测试重发", allow_degraded=False)
    finally:
        knowledge._loaded.cache_clear()
    review_id = exc_info.value.review_id
    receipt = json.loads((out_dir / "claim-receipts" / f"{review_id}.json").read_text(encoding="utf-8"))
    findings = receipt["review"]["findings"]
    assert any(f["rule"] == "bid_internal_meta_leakage" for f in findings)
    assert all(f["rule"] != "tender_source_unavailable" for f in findings)


def test_synthetic_strict_republish_with_postal_code_confirmation_passes(tmp_path: Path, monkeypatch):
    """A clean synthetic draft remains publishable under the strict guardrail."""
    from test_writing_habits_and_layout_blocks import _build_fixture_manifest

    repo_root = Path(__file__).resolve().parents[1]
    harness_dir = str(repo_root / "experiments" / "deepseek_harness")
    if harness_dir not in sys.path:
        sys.path.insert(0, harness_dir)
    import draft
    import guardrail
    import knowledge

    manifest_file, loaded = _build_fixture_manifest(tmp_path)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    out_dir = tmp_path / "synthetic"
    out_dir.mkdir()
    db_path = out_dir / "draft.sqlite"
    title = "合成测试项目投标文件"

    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest_file))
    monkeypatch.setenv("DSH_BID_OUTPUT", str(out_dir))
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    knowledge._loaded.cache_clear()
    try:
        draft.call("draft_write", {
            "doc": "bid",
            "key": "front",
            "order": 1,
            "blocks": [
                {"type": "title", "text": title},
                {"type": "toc"},
                {"type": "heading", "level": 1, "text": "商务响应"},
                {"type": "p", "text": "【待办-P0：提交前确认签章】"},
            ],
        })
        draft.call("draft_write", {
            "doc": "issues",
            "key": "p0",
            "order": 1,
            "blocks": [
                {"type": "heading", "level": 1, "text": "P0 待办与风险"},
                {
                    "type": "table",
                    "header_rows": 1,
                    "rows": [
                        ["级别", "事项", "处理方式"],
                        ["P0", "提交前确认签章", guardrail.TODO_CLEAR_NOTICE],
                    ],
                },
                {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
            ],
        })
        snapshot = {
            "revision": 1,
            "payload": {
                "personnel_assignments": [],
                "selected_performance_keys": [],
                "bid_params": {"postal_code": "266000"},
            },
            "resolved": {"personnel": [], "performances": []},
            "warnings": [],
        }
        pc.apply_confirmation_to_draft(db_path, manifest, snapshot)
        receipt = draft.publish_current(title, allow_degraded=False)
        assert receipt["version"]
        assert receipt.get("guardrail_mode", "strict") == "strict"
    finally:
        knowledge._loaded.cache_clear()


def test_in_place_role_swap_mutual_swap_and_consecutive_republish(tmp_path: Path):
    db_path = tmp_path / "draft.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE chapters (role TEXT, key TEXT, position INTEGER, body TEXT, rev INTEGER, PRIMARY KEY (role, key))")
    ch2 = {
        "blocks": [
            {"type": "source_table", "block": 10, "fills": [[1, 1, "王力志"], [2, 1, "【待办-P2：核填邮政编码】"]]},
            {"type": "p", "text": "过往业绩：合同金额 300 万元，业主某管网公司，项目经理王力志。"},
            {"type": "p", "text": "安全负责人拟派王力志（依据：library-group-personnel_social_security-g021，二级建造师证书）。"},
        ],
        "sources": [],
    }
    ch7 = {
        "blocks": [
            {
                "type": "table",
                "header_rows": 1,
                "rows": [
                    ["序号", "拟任岗位", "姓名", "证书情况（按档案转录）", "备注"],
                    ["1", "项目负责人（项目经理）", "付春辉", "CP2 证书", "经办预选【待办-P1：经办确认】"],
                    ["2", "安全负责人（安全员）", "王力志", "二级建造师注册证书", "经办预选【待办-P1：经办确认】"],
                ],
            },
            {"type": "group", "group_id": "library-group-personnel_social_security-g016", "caption": "7.5-1 付春辉（拟派项目负责人）：CP2 证书（库内 2 页）"},
            {"type": "group", "group_id": "library-group-personnel_social_security-g021", "caption": "7.5-2 王力志（拟派安全负责人）：二级建造师证书（库内 3 页）"},
        ],
        "sources": [],
    }
    stale_pack = {"blocks": [{"type": "heading", "level": 1, "text": "旧附录"}], "sources": []}
    issues = {
        "blocks": [
            {"type": "table", "rows": [["套包", "待核"], ["付春辉、王力志（g016、g021）", "补社保"]]},
        ],
        "sources": [],
    }
    conn.execute("INSERT INTO chapters VALUES ('bid', 'ch2', 1, ?, 1)", (json.dumps(ch2, ensure_ascii=False),))
    conn.execute("INSERT INTO chapters VALUES ('bid', 'ch7', 2, ?, 1)", (json.dumps(ch7, ensure_ascii=False),))
    conn.execute("INSERT INTO chapters VALUES ('bid', 'confirmed_pack', 3, ?, 1)", (json.dumps(stale_pack, ensure_ascii=False),))
    conn.execute("INSERT INTO chapters VALUES ('issues', 'p2', 1, ?, 1)", (json.dumps(issues, ensure_ascii=False),))
    conn.commit()
    conn.close()

    manifest = {
        "groups": [
            {"group_id": "library-group-personnel_social_security-g016", "category": "personnel_social_security", "title": "付春辉 · 人员资质", "evidence_ids": ["e1", "e2"]},
            {"group_id": "library-group-personnel_social_security-g021", "category": "personnel_social_security", "title": "王力志 · 人员资质", "evidence_ids": ["e3", "e4", "e5"]},
            {"group_id": "library-group-personnel_social_security-g020", "category": "personnel_social_security", "title": "孙善飞 · 人员资质", "evidence_ids": ["e6", "e7", "e8"]},
        ],
        "evidence": [
            {"group_id": "library-group-personnel_social_security-g016", "category": "personnel_social_security", "structured_facts": {"person_name": "付春辉", "certificate_name": "AMPP NACE CP2 证书"}},
            {"group_id": "library-group-personnel_social_security-g020", "category": "personnel_social_security", "structured_facts": {"person_name": "孙善飞", "certificate_name": "安全考核合格证书", "certificate_level": "C3 类"}},
            {"group_id": "library-group-personnel_social_security-g020", "category": "personnel_social_security", "structured_facts": {"person_name": "孙善飞", "certificate_name": "山东省中级职称证书"}},
        ],
    }

    snap_v2 = {
        "revision": 2,
        "payload": {
            "personnel_assignments": [
                {"role": "项目负责人（项目经理）", "group_key": "g016"},
                {"role": "安全负责人（安全员）", "group_key": "g020"},
            ],
            "selected_performance_keys": [],
            "bid_params": {},
        },
        "resolved": {
            "personnel": [
                {"role": "项目负责人（项目经理）", "group_key": "g016", "group_id": "library-group-personnel_social_security-g016", "title": "付春辉 · 人员资质", "person_name": "付春辉", "employment_label": "在职", "dispatch_label": "可拟派"},
                {"role": "安全负责人（安全员）", "group_key": "g020", "group_id": "library-group-personnel_social_security-g020", "title": "孙善飞 · 人员资质", "person_name": "孙善飞", "employment_label": "在职", "dispatch_label": "可拟派"},
            ],
            "performances": [],
        },
        "warnings": [],
    }
    res_v2 = pc.apply_confirmation_to_draft(db_path, manifest, snap_v2)
    assert res_v2["swapped_roles"] == 1
    assert res_v2["table_updates"] == 1
    assert res_v2["group_swaps"] == 1
    assert res_v2["mounted_groups"] == 0

    conn = sqlite3.connect(str(db_path))
    # Stale confirmed_pack auto-removed since all groups live cleanly inside ch7
    assert conn.execute("SELECT key FROM chapters WHERE role='bid' AND key='confirmed_pack'").fetchone() is None
    ch7_after = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch7'").fetchone()[0])["blocks"]
    assert ch7_after[0]["rows"][2][2] == "孙善飞"
    assert "安全考核合格证书" in ch7_after[0]["rows"][2][3]
    assert "二级建造师" not in ch7_after[0]["rows"][2][3]
    assert ch7_after[2]["group_id"] == "library-group-personnel_social_security-g020"
    assert ch7_after[2]["caption"].startswith("7.5-2 孙善飞（拟派安全负责人）：")
    ch2_after = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch2'").fetchone()[0])["blocks"]
    assert ch2_after[0]["fills"][0][2] == "王力志"  # bare fill without explicit role/group context preserved
    assert "王力志" in ch2_after[1]["text"]  # historical performance prose preserved!
    assert "孙善飞" in ch2_after[2]["text"] and "g020" in ch2_after[2]["text"]
    p2_after = json.loads(conn.execute("SELECT body FROM chapters WHERE role='issues' AND key='p2'").fetchone()[0])["blocks"]
    assert "孙善飞" in p2_after[0]["rows"][1][0] and "g020" in p2_after[0]["rows"][1][0]
    summary_body = json.loads(conn.execute("SELECT body FROM chapters WHERE role='issues' AND key='confirmed_summary'").fetchone()[0])
    assert any("请人工复核该段附带的证书/编号描述" in b.get("text", "") for b in summary_body["blocks"])
    conn.close()

    # Now mutual swap: 付春辉 <-> 孙善飞 (neither is unique_out, must swap by role cleanly without wiping prose!)
    snap_v3 = {
        "revision": 3,
        "payload": {
            "personnel_assignments": [
                {"role": "项目负责人（项目经理）", "group_key": "g020"},
                {"role": "安全负责人（安全员）", "group_key": "g016"},
            ],
            "selected_performance_keys": [],
            "bid_params": {"postal_code": "266000"},
        },
        "resolved": {
            "personnel": [
                {"role": "项目负责人（项目经理）", "group_key": "g020", "group_id": "library-group-personnel_social_security-g020", "title": "孙善飞 · 人员资质", "person_name": "孙善飞", "employment_label": "在职", "dispatch_label": "可拟派"},
                {"role": "安全负责人（安全员）", "group_key": "g016", "group_id": "library-group-personnel_social_security-g016", "title": "付春辉 · 人员资质", "person_name": "付春辉", "employment_label": "在职", "dispatch_label": "可拟派"},
            ],
            "performances": [],
        },
        "warnings": [],
    }
    res_v3 = pc.apply_confirmation_to_draft(db_path, manifest, snap_v3)
    assert res_v3["swapped_roles"] == 2
    assert res_v3["table_updates"] == 2
    assert res_v3["group_swaps"] == 2
    assert res_v3["slot_fills"] == 1  # source_table postal_code placeholder filled!

    conn = sqlite3.connect(str(db_path))
    ch7_v3 = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch7'").fetchone()[0])["blocks"]
    assert ch7_v3[0]["rows"][1][2] == "孙善飞"
    assert ch7_v3[0]["rows"][2][2] == "付春辉"
    assert ch7_v3[1]["group_id"] == "library-group-personnel_social_security-g020"
    assert ch7_v3[2]["group_id"] == "library-group-personnel_social_security-g016"
    ch2_v3 = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch2'").fetchone()[0])["blocks"]
    assert ch2_v3[0]["fills"][1][2] == "266000"
    conn.close()
