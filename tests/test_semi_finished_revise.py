"""Offline unit tests for bounded surgical AI revision (``semi_finished_revise``)."""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from company_bid.platform import semi_finished_revise as sfr
from company_bid.platform import semi_finished_runner as runner
from company_bid.platform.api import RepublishRun
from company_bid.platform.engine import Engine
from company_bid.platform.quotas import RunBudget
from company_bid.storage import LocalStore, digest


def _ensure_harness_on_path() -> None:
    exp = Path(r"F:\company-bid\experiments")
    if str(exp) not in sys.path:
        sys.path.insert(0, str(exp))
    dsh = exp / "deepseek_harness"
    if str(dsh) not in sys.path:
        sys.path.insert(0, str(dsh))


def _make_minimal_manifest(tmp_path: Path, *, with_custom_decision: bool = False) -> dict:
    tender_sha = "a" * 64
    facts_path = tmp_path / "facts.private.json"
    facts_raw = b"[]"
    facts_path.write_bytes(facts_raw)
    ocr_path = tmp_path / "ocr.private.json"
    ocr_path.write_bytes(b"[]")
    manifest: dict = {
        "schema_version": 1,
        "main_tender": {"format": "pdf", "source_id": "tender-pdf-1"},
        "pdf": {"source_id": "tender-pdf-1", "title": "招标文件.pdf", "path": str(tmp_path / "t.pdf"), "sha256": tender_sha, "role": "tender"},
        "pdfs": [],
        "docx": [],
        "xlsx": [],
        "company": {"name": "青岛雅合科技发展有限公司"},
        "facts": {"path": str(facts_path), "sha256": sha256(facts_raw).hexdigest()},
        "ocr": {"path": str(ocr_path), "sha256": sha256(b"[]").hexdigest()},
        "unread_supplements": [],
        "groups": [
            {"group_id": "library-group-personnel_social_security-g016", "category": "personnel_social_security", "title": "付春辉·人员资质", "evidence_ids": ["ev-g016-1"]},
            {"group_id": "library-group-personnel_social_security-g019", "category": "personnel_social_security", "title": "卢少同·人员资质", "evidence_ids": ["ev-g019-1"]},
            {"group_id": "library-group-personnel_social_security-g020", "category": "personnel_social_security", "title": "孙善飞·人员资质", "evidence_ids": ["ev-g020-1", "ev-g020-2"]},
            {"group_id": "library-group-personnel_social_security-g021", "category": "personnel_social_security", "title": "王力志·人员资质", "evidence_ids": ["ev-g021-1"]},
            {"group_id": "library-group-personnel_social_security-g022", "category": "personnel_social_security", "title": "朱桂伟·人员资质", "evidence_ids": ["ev-g022-1"]},
            {"group_id": "library-group-performance_contract-g006", "category": "performance_contract", "title": "新增防腐巡检业绩", "evidence_ids": ["ev-g006-1"]},
        ],
        "evidence": [
            {
                "evidence_id": "ev-g016-1", "group_id": "library-group-personnel_social_security-g016",
                "category": "personnel_social_security", "title": "G016-001 付春辉 CP2",
                "structured_facts": {"person_name": "付春辉", "certificate_name": "AMPP NACE CP2"},
            },
            {
                "evidence_id": "ev-g019-1", "group_id": "library-group-personnel_social_security-g019",
                "category": "personnel_social_security", "title": "G019-001 卢少同 高工",
                "structured_facts": {"person_name": "卢少同", "certificate_name": "高级工程师"},
            },
            {
                "evidence_id": "ev-g020-1", "group_id": "library-group-personnel_social_security-g020",
                "category": "personnel_social_security", "title": "G020-001 孙善飞 腐蚀与防护",
                "structured_facts": {"person_name": "孙善飞", "certificate_name": "腐蚀与防护工程师"},
            },
            {
                "evidence_id": "ev-g020-2", "group_id": "library-group-personnel_social_security-g020",
                "category": "personnel_social_security", "title": "G020-002 孙善飞 安全C证",
                "structured_facts": {"person_name": "孙善飞", "certificate_name": "专职安全生产管理人员C证"},
            },
            {
                "evidence_id": "ev-g021-1", "group_id": "library-group-personnel_social_security-g021",
                "category": "personnel_social_security", "title": "G021-001 王力志 二建",
                "structured_facts": {"person_name": "王力志", "certificate_name": "二级建造师"},
            },
            {
                "evidence_id": "ev-g022-1", "group_id": "library-group-personnel_social_security-g022",
                "category": "personnel_social_security", "title": "G022-001 朱桂伟 CP3",
                "structured_facts": {"person_name": "朱桂伟", "certificate_name": "AMPP NACE CP3"},
            },
            {
                "evidence_id": "ev-g006-1", "group_id": "library-group-performance_contract-g006",
                "category": "performance_contract", "title": "G006-001 合同首页",
                "structured_facts": {"client_name": "某管网分公司", "signed_year": "2025", "contract_amount_wan": 320},
            },
        ],
    }
    if with_custom_decision:
        orig = {
            "tender_sha256": tender_sha,
            "decisions": [
                {"id": "custom_delivery_note", "statement": "经办人特别确认：响应文件按正本1份副本2份准备。"},
                {"id": "confirm_person_01", "statement": "旧确认：安全负责人拟选王力志（档案套包 library-group-personnel_social_security-g021）"},
            ],
        }
        orig_raw = json.dumps(orig, ensure_ascii=False).encode("utf-8")
        orig_path = tmp_path / "orig-decisions.private.json"
        orig_path.write_bytes(orig_raw)
        manifest["authorization_source"] = {
            "source_id": "project-decisions-old",
            "path": str(orig_path),
            "sha256": sha256(orig_raw).hexdigest(),
        }
    return manifest


def _make_sample_snapshot() -> dict:
    return {
        "revision": 3,
        "payload": {
            "personnel_assignments": [
                {"role": "项目负责人（项目经理）", "group_key": "g016"},
                {"role": "安全负责人（安全员）", "group_key": "g020", "note": "持安全C证"},
                {"role": "质量负责人", "group_key": "g022"},
            ],
            "selected_performance_keys": ["g006", "g099"],
            "bid_params": {"package_no": "01包"},
        },
        "resolved": {
            "personnel": [
                {
                    "role": "项目负责人（项目经理）", "group_key": "g016",
                    "group_id": "library-group-personnel_social_security-g016",
                    "title": "付春辉·人员资质", "person_name": "付春辉",
                    "employment_label": "在职", "dispatch_label": "可拟派", "active_count": 1,
                },
                {
                    "role": "安全负责人（安全员）", "group_key": "g020",
                    "group_id": "library-group-personnel_social_security-g020",
                    "title": "孙善飞·人员资质", "person_name": "孙善飞",
                    "employment_label": "在职", "dispatch_label": "可拟派", "active_count": 1,
                    "note": "持安全C证",
                },
                {
                    "role": "质量负责人", "group_key": "g022",
                    "group_id": "library-group-personnel_social_security-g022",
                    "title": "朱桂伟·人员资质", "person_name": "朱桂伟",
                    "employment_label": "在职", "dispatch_label": "可拟派", "active_count": 1,
                },
            ],
            "performances": [
                {
                    "group_key": "g006", "group_id": "library-group-performance_contract-g006",
                    "title": "新增防腐巡检业绩", "client_name": "某管网分公司",
                    "signed_year": "2025", "contract_amount_wan": 320, "active_count": 1,
                },
                {
                    "group_key": "g099", "group_id": "library-group-performance_contract-g099",
                    "title": "出稿后新传业绩", "active_count": 1,
                },
            ],
        },
        "warnings": [
            {
                "severity": "info",
                "code": "missing_social_security",
                "target_key": "g020",
                "target_label": "孙善飞",
                "message": "档案未标注社保缴费证明，请核对原件",
            },
        ],
    }


def _create_sample_draft(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE chapters (role TEXT, key TEXT, position INTEGER, body TEXT, rev INTEGER, PRIMARY KEY (role, key))")
    rows = [
        ("bid", "cover", 1, {"blocks": [{"type": "title", "text": "响应文件"}, {"type": "p", "text": "标段/包号：____"}]}),
        ("bid", "toc", 2, {"blocks": [{"type": "toc"}]}),
        ("bid", "ch3_price", 3, {"blocks": [{"type": "heading", "level": 1, "text": "三、报价一览表"}, {"type": "p", "text": "总报价待填。"}]}),
        ("bid", "ch7_qualification", 4, {
            "blocks": [
                {"type": "heading", "level": 1, "text": "七、资格审查材料"},
                {"type": "heading", "level": 2, "text": "7.5 人员要求材料"},
                {
                    "type": "table",
                    "rows": [
                        ["序号", "拟任岗位", "姓名", "证书情况", "备注"],
                        ["1", "项目负责人（项目经理）", "付春辉", "AMPP NACE CP2", ""],
                        ["2", "安全负责人（安全员）", "王力志", "二级建造师", ""],
                    ],
                },
                {"type": "group", "group_id": "library-group-personnel_social_security-g016", "caption": "7.5-1 项目负责人：付春辉"},
                {"type": "group", "group_id": "library-group-personnel_social_security-g021", "caption": "7.5-2 安全负责人：王力志"},
            ],
        }),
        ("bid", "confirmed_pack", 99, {"blocks": [{"type": "heading", "level": 1, "text": "已确认资料附录"}]}),
        ("issues", "issues_intro", 1, {"blocks": [{"type": "heading", "level": 1, "text": "编制说明"}]}),
        ("issues", "issues_p1", 2, {"blocks": [{"type": "heading", "level": 1, "text": "P1 核查"}, {"type": "p", "text": "核对安全负责人王力志社保。"}]}),
        ("issues", "confirmed_summary", 99, {
            "blocks": [{"type": "heading", "level": 1, "text": "已确认汇总"}],
            "confirmation_meta": {
                "revision": 2,
                "role_assignments": [
                    {"role": "项目负责人（项目经理）", "group_key": "g016", "group_id": "library-group-personnel_social_security-g016", "person_name": "付春辉"},
                    {"role": "安全负责人（安全员）", "group_key": "g021", "group_id": "library-group-personnel_social_security-g021", "person_name": "王力志"},
                    {"role": "资料员", "group_key": "g019", "group_id": "library-group-personnel_social_security-g019", "person_name": "卢少同"},
                ],
            },
        }),
    ]
    for role, key, pos, body in rows:
        conn.execute("INSERT INTO chapters VALUES (?, ?, ?, ?, 1)", (role, key, pos, json.dumps(body, ensure_ascii=False)))
    conn.commit()
    conn.close()


def test_republish_run_schema_validation():
    default_body = RepublishRun(expected_revision=1)
    assert default_body.revision_mode == "fast"
    assert default_body.apply_confirmation is False

    with pytest.raises(ValidationError):
        RepublishRun(expected_revision=1, apply_confirmation=False, revision_mode="ai_revise")

    ok = RepublishRun(expected_revision=1, apply_confirmation=True, revision_mode="ai_revise")
    assert ok.revision_mode == "ai_revise"
    assert ok.apply_confirmation is True

    with pytest.raises(ValidationError):
        RepublishRun(expected_revision=1, apply_confirmation=True, revision_mode="invalid")  # type: ignore[arg-type]


def test_decisions_from_snapshot_and_rebuild_manifest(tmp_path: Path):
    (tmp_path / "parent").mkdir(parents=True, exist_ok=True)
    parent_manifest = _make_minimal_manifest(tmp_path / "parent", with_custom_decision=True)
    work = tmp_path / "child"
    work.mkdir()

    snap = _make_sample_snapshot()
    binding, child = sfr.rebuild_manifest_with_confirmation(work, parent_manifest, snap)
    manifest_path = Path(binding["path"])
    assert manifest_path.is_file()
    assert sha256(manifest_path.read_bytes()).hexdigest() == binding["sha256"]

    auth_ref = child["authorizations"]
    auth_rows = json.loads(Path(auth_ref["path"]).read_text(encoding="utf-8"))
    auth_ids = [row["authorization_id"] for row in auth_rows]
    # Non-confirm custom decision preserved; old confirm_person_01 replaced.
    assert "custom_delivery_note" in auth_ids
    assert "confirm_person_01" in auth_ids
    assert "confirm_person_02" in auth_ids
    assert "confirm_person_03" in auth_ids
    assert "confirm_perf_01" in auth_ids
    assert "confirm_param_package_no" in auth_ids
    assert not any("王力志" in row["statement"] for row in auth_rows)
    assert any("孙善飞" in row["statement"] and "持安全C证" in row["statement"] for row in auth_rows)

    # Empty snapshot with no non-confirm decisions strips authorizations cleanly.
    work2 = tmp_path / "child_empty"
    work2.mkdir()
    (tmp_path / "plain").mkdir(parents=True, exist_ok=True)
    plain_parent = _make_minimal_manifest(tmp_path / "plain", with_custom_decision=False)
    _, child_empty = sfr.rebuild_manifest_with_confirmation(work2, plain_parent, {"payload": {}, "resolved": {}})
    assert "authorizations" not in child_empty
    assert "authorization_source" not in child_empty


def test_prepare_ai_revision_workspace_synthetic(tmp_path: Path):
    pdir = tmp_path / "parent"
    pdir.mkdir()
    manifest = _make_minimal_manifest(pdir)
    db_path = tmp_path / "draft.sqlite"
    _create_sample_draft(db_path)

    prompt, meta = sfr.prepare_ai_revision_workspace(
        db_path, manifest, _make_sample_snapshot(), project_title="管道防腐巡检响应文件",
    )

    # Synthetic appendices removed from working copy.
    conn = sqlite3.connect(str(db_path))
    keys = {(r[0], r[1]) for r in conn.execute("SELECT role, key FROM chapters").fetchall()}
    conn.close()
    assert ("bid", "confirmed_pack") not in keys
    assert ("issues", "confirmed_summary") not in keys
    assert ("bid", "ch7_qualification") in keys
    assert ("bid", "ch3_price") in keys

    assert meta["mode"] == "ai_revise"
    assert meta["revision"] == 3
    assert meta["swapped_roles"] == 1
    assert meta["added_roles"] == 1
    assert meta["removed_roles"] == 1
    assert meta["new_performances"] == 2
    assert meta["removed_synthetic_chapters"] == ["bid.confirmed_pack", "issues.confirmed_summary"]
    assert any("g099" in item for item in meta["unfrozen_groups"])
    assert "bid.ch7_qualification" in meta["affected_chapters"]
    assert "issues.issues_p1" in meta["affected_chapters"]
    assert "bid.ch3_price" not in meta["affected_chapters"]

    assert "王力志" in prompt and "孙善飞" in prompt
    assert "ev-g020-1" in prompt and "ev-g020-2" in prompt
    assert "ev-g022-1" in prompt
    assert "ev-g006-1" in prompt
    assert "卢少同" in prompt
    assert "g099" in prompt
    assert "01包" in prompt
    assert "draft_publish(project_title=\"管道防腐巡检响应文件\")" in prompt
    assert "`bid.ch3_price`" in prompt


def test_prepare_ai_revision_workspace_real_b81bd66f_readonly(tmp_path: Path, monkeypatch):
    parent_work = Path(r"F:\company-bid\.local\local-try\store\dsh\b81bd66fa19a41a8609d115b")
    parent_db = parent_work / "draft" / "draft.sqlite"
    parent_manifest_path = parent_work / "manifest.private.local.json"
    if not (parent_db.is_file() and parent_manifest_path.is_file()):
        pytest.skip("Local sample draft b81bd66fa19a41a8609d115b is not present.")

    orig_sha = sha256(parent_db.read_bytes()).hexdigest()
    work = tmp_path / "revise_work"
    work.mkdir()
    copy_db = work / "draft.sqlite"
    shutil.copy2(parent_db, copy_db)
    parent_manifest = json.loads(parent_manifest_path.read_bytes().decode("utf-8-sig"))

    # Match real v2 confirmation: 安全负责人 changed to 孙善飞 (g020).
    g020_evs = [
        ev["evidence_id"] for ev in (parent_manifest.get("evidence") or [])
        if ev.get("group_id") == "library-group-personnel_social_security-g020"
    ]
    assert len(g020_evs) >= 3

    snap = {
        "revision": 2,
        "payload": {
            "personnel_assignments": [
                {"role": "项目负责人（项目经理）", "group_key": "g016"},
                {"role": "技术负责人", "group_key": "g017"},
                {"role": "安全负责人（安全员）", "group_key": "g020"},
                {"role": "授权委托人", "group_key": "g023"},
            ],
            "selected_performance_keys": [],
            "bid_params": {},
        },
        "resolved": {
            "personnel": [
                {"role": "项目负责人（项目经理）", "group_key": "g016", "group_id": "library-group-personnel_social_security-g016", "title": "付春辉 · 人员资质", "person_name": "付春辉", "active_count": 3},
                {"role": "技术负责人", "group_key": "g017", "group_id": "library-group-personnel_social_security-g017", "title": "高桂飞 · 人员资质", "person_name": "高桂飞", "active_count": 3},
                {"role": "安全负责人（安全员）", "group_key": "g020", "group_id": "library-group-personnel_social_security-g020", "title": "孙善飞 · 人员资质", "person_name": "孙善飞", "active_count": 3},
                {"role": "授权委托人", "group_key": "g023", "group_id": "library-group-personnel_social_security-g023", "title": "朱桂伟 · 人员资质", "person_name": "朱桂伟", "active_count": 3},
            ],
            "performances": [],
        },
        "warnings": [],
    }
    prompt, meta = sfr.prepare_ai_revision_workspace(
        copy_db, parent_manifest, snap, project_title="2026年管道防腐专业巡检",
    )
    assert meta["swapped_roles"] == 1
    assert "bid.ch7_qualification" in meta["affected_chapters"]
    for eid in g020_evs:
        assert eid in prompt
    for untouched_key in (
        "bid.ch1_authorization", "bid.ch2_company", "bid.ch3_price",
        "bid.ch4_item_price", "bid.ch5_biz_deviation", "bid.ch6_tech_deviation",
        "bid.ch9_quality", "bid.ch10_after_sales", "bid.ch12_other",
    ):
        assert untouched_key not in meta["affected_chapters"]

    binding, _ = sfr.rebuild_manifest_with_confirmation(work, parent_manifest, snap)
    _ensure_harness_on_path()
    import knowledge

    monkeypatch.setenv("DSH_BID_MANIFEST", binding["path"])
    knowledge._loaded.cache_clear()
    try:
        facts_content = knowledge.call("bid_company_facts", {})
        facts_text = facts_content[0]["text"]
        assert "孙善飞" in facts_text
        assert "王力志" not in facts_text
    finally:
        knowledge._loaded.cache_clear()

    # Parent frozen sqlite must never be modified.
    assert sha256(parent_db.read_bytes()).hexdigest() == orig_sha


def test_stage_republish_budget_capping_from_zero_budget_parent(tmp_path: Path, monkeypatch):
    store = LocalStore(tmp_path)
    parent_run_id = "a" * 32
    attempt_id = "a1"
    work_id = digest([parent_run_id, attempt_id])[:24]
    work = tmp_path / "dsh" / work_id
    (work / "draft").mkdir(parents=True)
    (work / "manifest.private.local.json").write_text("{}", encoding="utf-8")
    _create_sample_draft(work / "draft" / "draft.sqlite")

    initial = {"project": {"name": "巡检项目"}}
    initial_ref = store.put_json(parent_run_id, "initial-input", initial)

    def _stage_with_backend(backend: str, revision_mode: str, snapshot: dict | None):
        zero_budget = RunBudget(max_model_calls=0, max_ocr_pages=0, max_estimated_usd=Decimal("0"), max_execution_seconds=3600)
        exec_cfg = {
            "pipeline": "semi_finished_agent",
            "platform_model_backend": backend,
            "platform_budget": zero_budget.as_dict(),
            "semi_finished_sdk": {"node": "node", "cli": "cli", "version": "0.2.2-rc.5"},
            "semi_finished_republish": {"parent_run_id": "0" * 32, "parent_work_id": "1" * 24},
        }
        parent_state = {
            "schema_version": "m1.local.v1",
            "run_id": parent_run_id,
            "status": "succeeded",
            "initial_input_ref": initial_ref,
            "initial_input_hash": digest(initial),
            "execution_config": exec_cfg,
            "config_hash": digest(exec_cfg),
            "nodes": [{"key": "SEMI_FINISHED", "attempts": [{"attempt_id": attempt_id}]}],
        }
        state_ref = store.put_json(parent_run_id, "executor-state", parent_state)
        fake_db = SimpleNamespace(
            state_ref=lambda rid: state_ref if rid == parent_run_id else None,
        )
        eng = Engine(fake_db, tmp_path, backend=backend)
        return eng.stage_republish(
            parent_run_id,
            allow_degraded=True,
            confirmation_snapshot=snapshot,
            revision_mode=revision_mode,
        )

    monkeypatch.delenv("COMPANY_BID_M3_MAX_MODEL_CALLS", raising=False)
    monkeypatch.delenv("COMPANY_BID_M3_MAX_ESTIMATED_USD", raising=False)
    monkeypatch.delenv("COMPANY_BID_M3_MAX_EXECUTION_SECONDS", raising=False)

    snap = _make_sample_snapshot()
    staged_ai = _stage_with_backend("deepseek", "ai_revise", snap)
    cfg = staged_ai.state["execution_config"]
    assert staged_ai.state["fork_reason"] == "semi_finished_revise"
    assert "semi_finished_republish" not in cfg
    assert "semi_finished_revise" in cfg
    b = RunBudget.from_dict(cfg["platform_budget"])
    assert b.max_ocr_pages == 0
    assert b.max_model_calls == sfr.REVISE_MAX_MODEL_CALLS == 32
    assert b.max_estimated_usd == Decimal(sfr.REVISE_MAX_ESTIMATED_USD) == Decimal("0.20")
    assert b.max_execution_seconds == sfr.REVISE_MAX_EXECUTION_SECONDS == 420

    # Lower operator env override is strictly respected (never exceeded).
    monkeypatch.setenv("COMPANY_BID_M3_MAX_MODEL_CALLS", "12")
    monkeypatch.setenv("COMPANY_BID_M3_MAX_ESTIMATED_USD", "0.08")
    monkeypatch.setenv("COMPANY_BID_M3_MAX_EXECUTION_SECONDS", "180")
    staged_capped = _stage_with_backend("deepseek", "ai_revise", snap)
    b2 = RunBudget.from_dict(staged_capped.state["execution_config"]["platform_budget"])
    assert b2.max_model_calls == 12
    assert b2.max_estimated_usd == Decimal("0.08")
    assert b2.max_execution_seconds == 180
    assert b2.max_ocr_pages == 0

    # Fast mode stays zero-budget semi_finished_republish.
    staged_fast = _stage_with_backend("deepseek", "fast", snap)
    assert staged_fast.state["fork_reason"] == "semi_finished_republish"
    assert "semi_finished_revise" not in staged_fast.state["execution_config"]
    bf = RunBudget.from_dict(staged_fast.state["execution_config"]["platform_budget"])
    assert bf.max_model_calls == 0 and bf.max_ocr_pages == 0 and bf.max_estimated_usd == Decimal("0")

    # Offline backend falls back to zero-budget semi_finished_republish even if ai_revise asked.
    staged_off = _stage_with_backend("offline", "ai_revise", snap)
    assert staged_off.state["fork_reason"] == "semi_finished_republish"
    assert "semi_finished_revise" not in staged_off.state["execution_config"]


@pytest.mark.parametrize("trigger_fallback", [False, True])
def test_run_revise_offline_mocked_sdk(tmp_path: Path, monkeypatch, trigger_fallback: bool):
    parent_work_id = "ab" * 12
    parent_work = tmp_path / "dsh" / parent_work_id
    (parent_work / "draft").mkdir(parents=True)
    parent_db = parent_work / "draft" / "draft.sqlite"
    _create_sample_draft(parent_db)
    parent_db_sha = sha256(parent_db.read_bytes()).hexdigest()
    parent_manifest = _make_minimal_manifest(parent_work, with_custom_decision=True)
    (parent_work / "manifest.private.local.json").write_text(
        json.dumps(parent_manifest, ensure_ascii=False), encoding="utf-8",
    )

    captured: dict = {}
    budget = RunBudget(max_model_calls=32, max_ocr_pages=0, max_estimated_usd=Decimal("0.20"), max_execution_seconds=420)
    revise_cfg = {
        "parent_run_id": "p" * 32,
        "parent_work_id": parent_work_id,
        "allow_degraded": True,
        "project_title": "管道防腐巡检响应文件",
        "confirmation_snapshot": _make_sample_snapshot(),
    }
    store = SimpleNamespace(root=tmp_path)
    stored_files: dict[str, bytes] = {}

    def _store_bytes(filename: str, blob: bytes, media_type: str):
        stored_files[filename] = blob
        return {"filename": filename, "sha256": sha256(blob).hexdigest(), "media_type": media_type}

    ctx = SimpleNamespace(
        run_id="c" * 32,
        attempt_id="att1",
        execution_config={
            "pipeline": "semi_finished_agent",
            "platform_model_backend": "deepseek",
            "platform_budget": budget.as_dict(),
            "semi_finished_revise": revise_cfg,
        },
        executor=SimpleNamespace(store=store),
        store_bytes=_store_bytes,
    )

    fake_preview = SimpleNamespace(preflight_wps=lambda: None, PreviewError=RuntimeError)
    monkeypatch.setattr(runner, "_harness_module", lambda name: fake_preview)
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda _ctx: {"node": "node", "cli": "cli"})
    monkeypatch.setattr(runner, "_credential", lambda: "fake-key")
    monkeypatch.setattr(runner, "package_index_class", lambda: None)

    fake_money = {
        "provider_calls": 6,
        "known_usage_calls": 6,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": "0.0312",
        "known_usage_cost_estimate_usd": "0.0312",
        "unknown_reserved_usd": "0",
    }

    def _fake_sdk_runner(_ctx, work, manifest, output, harness, env, b, guard, deadline, *, credential=None, ocr_reserved=Decimal(0), prompt_path=None, **_kw):
        captured["work"] = work
        captured["manifest"] = manifest
        captured["ocr_reserved"] = ocr_reserved
        captured["prompt_path"] = prompt_path
        captured["prompt_text"] = Path(prompt_path).read_text(encoding="utf-8")
        if trigger_fallback:
            raise runner._PublishLimitSettled(fake_money)
        return fake_money

    monkeypatch.setattr(runner, "_sdk_runner", _fake_sdk_runner)
    monkeypatch.setattr(
        runner,
        "_try_host_publish",
        lambda *_args, **_kw: {"version": "v-degraded-1", "guardrail_mode": "degraded_with_warnings"},
    )
    monkeypatch.setattr(
        runner,
        "_official_release",
        lambda _out, _msha, *, backend, host_published_version=None, allow_degraded=False, **_kw: (
            host_published_version or "v-strict-1",
            {"bid_docx": b"BID-DOCX", "issues_docx": b"ISSUES-DOCX"},
            {"refreshed": True},
        ),
    )
    monkeypatch.setattr(
        runner,
        "_release_guardrail_meta",
        lambda _out, _ver: ("degraded_with_warnings", [{"code": "W1"}]) if trigger_fallback else ("passed", None),
    )
    monkeypatch.setattr(runner, "priority_counts", lambda _blob: {"P0": 1, "P1": 2, "P2": 3, "P3": 0})

    out = runner.run_semi_finished(ctx, {"project": {"name": "管道防腐巡检响应文件"}})
    summary = out["semi_finished_summary"]

    assert captured["ocr_reserved"] == Decimal(0)
    assert captured["prompt_path"].name == "revision-prompt.private.md"
    assert captured["prompt_path"].is_file()
    assert "孙善飞" in captured["prompt_text"]
    assert Path(captured["manifest"]["path"]).parent == captured["work"]
    assert summary["ocr_calls"] == 0
    assert summary["provider_calls"] == 6
    assert summary["estimated_cost_usd"] == "0.0312"
    assert summary["confirmation_applied"]["mode"] == "ai_revise"
    assert summary["confirmation_applied"]["swapped_roles"] == 1
    assert summary["published_via"] == ("degraded_fallback" if trigger_fallback else "ai_confirmation_revise")
    if trigger_fallback:
        assert summary["guardrail_warnings"] == [{"code": "W1"}]
    else:
        assert "guardrail_warnings" not in summary
    assert sha256(parent_db.read_bytes()).hexdigest() == parent_db_sha


def test_prepare_ai_continuation_workspace_and_scope_aware_sdk_ceilings(tmp_path: Path):
    from company_bid.platform import semi_finished_runner as runner
    from company_bid.platform.semi_finished_revise import prepare_ai_continuation_workspace

    db_path = tmp_path / "draft.sqlite"
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE chapters(role TEXT,key TEXT,position INTEGER,body TEXT,rev INTEGER,PRIMARY KEY(role,key))")
    con.execute(
        "INSERT INTO chapters VALUES ('bid','cover',1,?,1)",
        (json.dumps({"blocks": [{"type": "title", "text": "投标文件"}]}, ensure_ascii=False),),
    )
    con.execute(
        "INSERT INTO chapters VALUES ('bid','business',2,?,1)",
        (json.dumps({"blocks": [{"type": "heading", "level": 1, "text": "一、商务响应"}]}, ensure_ascii=False),),
    )
    con.commit()
    con.close()

    prompt_text, meta = prepare_ai_continuation_workspace(
        db_path, {}, project_title="广西阴保项目", write_scope="business_plus_tech_l1"
    )
    assert meta["mode"] == "ai_continue"
    assert meta["existing_bid_chapters"] == 2
    assert meta["existing_issues_chapters"] == 0
    assert "bid_tender_map" in prompt_text
    assert "技术条款点对点应答表" in prompt_text
    assert "一、商务响应" in prompt_text

    assert runner._sdk_time_limit_seconds("business_only") == 1500
    assert runner._sdk_time_limit_seconds("business_plus_tech_l1") == 1800
    assert runner._sdk_cost_ceiling_usd("business_only") == Decimal("1.00")
    assert runner._sdk_cost_ceiling_usd("business_plus_tech_l1") == Decimal("2.00")


def test_stage_republish_allows_cancelled_parent_with_saved_draft(tmp_path: Path, monkeypatch):
    store = LocalStore(tmp_path)
    parent_run_id = "c" * 32
    attempt_id = "a1"
    work_id = digest([parent_run_id, attempt_id])[:24]
    work = tmp_path / "dsh" / work_id
    (work / "draft").mkdir(parents=True)
    (work / "manifest.private.local.json").write_text("{}", encoding="utf-8")
    _create_sample_draft(work / "draft" / "draft.sqlite")

    initial = {"project": {"name": "已取消项目"}}
    initial_ref = store.put_json(parent_run_id, "initial-input", initial)
    exec_cfg = {
        "pipeline": "semi_finished_agent",
        "platform_model_backend": "deepseek",
        "platform_budget": RunBudget().as_dict(),
        "semi_finished_sdk": {"node": "node", "cli": "cli", "version": "0.2.2-rc.5"},
    }
    parent_state = {
        "schema_version": "m1.local.v1",
        "run_id": parent_run_id,
        "status": "cancelled",
        "initial_input_ref": initial_ref,
        "initial_input_hash": digest(initial),
        "execution_config": exec_cfg,
        "config_hash": digest(exec_cfg),
        "nodes": [{"key": "SEMI_FINISHED", "attempts": [{"attempt_id": attempt_id}]}],
    }
    state_ref = store.put_json(parent_run_id, "executor-state", parent_state)
    fake_db = SimpleNamespace(state_ref=lambda rid: state_ref if rid == parent_run_id else None)
    eng = Engine(fake_db, tmp_path, backend="deepseek")

    staged_cont = eng.stage_republish(parent_run_id, allow_degraded=True, revision_mode="ai_continue")
    assert staged_cont.state["fork_reason"] == "semi_finished_continue"
    assert "semi_finished_continue" in staged_cont.state["execution_config"]

    staged_fast = eng.stage_republish(parent_run_id, allow_degraded=True, revision_mode="fast")
    assert staged_fast.state["fork_reason"] == "semi_finished_republish"
