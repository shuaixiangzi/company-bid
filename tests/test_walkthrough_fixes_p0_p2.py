"""Unit tests for P0/P1/P2 fixes uncovered during full live browser walkthrough."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from psycopg.pq import TransactionStatus
import pytest

from company_bid.platform import archive_assistant_intake as intake
from company_bid.platform import archive_assistant_runtime as assistant_runtime
from company_bid.platform import archive_assistant_sdk as assistant_sdk
from company_bid.platform import archive_assistant_tools as assistant_tools
from company_bid.platform import archive_assistant_word as assistant_word
from company_bid.platform.db import Database
from company_bid.storage import LocalStore


class _FakeConn:
    def __init__(self):
        self.closed = False
        self.broken = False
        self.commits = 0
        self.rollbacks = 0
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def test_p0_database_pool_reuses_rolls_back_and_closes():
    db = Database("dbname=company_bid_unit_test")
    created = []

    def fake_connect():
        c = _FakeConn()
        created.append(c)
        return c

    db.connect = fake_connect  # type: ignore[method-assign]
    db.enable_pool(max_size=2, idle_seconds=60.0)

    with db._transaction() as conn1:
        assert conn1 is created[0]
    assert conn1.commits == 1
    assert not conn1.closed

    # Second transaction reuses the exact same pooled connection (no new fork!)
    with db._transaction() as conn2:
        assert conn2 is conn1
    assert len(created) == 1
    assert conn1.commits == 2

    # Exception rolls back cleanly and keeps healthy connection reusable
    with pytest.raises(RuntimeError):
        with db._transaction() as conn3:
            assert conn3 is conn1
            raise RuntimeError("boom")
    assert conn1.rollbacks == 1
    assert not conn1.closed

    # Broken connection is discarded on checkin
    with db._transaction() as conn4:
        conn4.broken = True
    assert conn4.closed

    # Fresh connection created after broken discard, then drained on db.close()
    with db._transaction() as conn5:
        assert conn5 is created[1]
    assert not conn5.closed
    db.close()
    assert conn5.closed


def test_p0_assistant_runtime_converged_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("COMPANY_BID_ASSISTANT_IDLE_SECONDS", raising=False)
    monkeypatch.delenv("COMPANY_BID_ASSISTANT_MAX_PROCESSES", raising=False)
    mgr = assistant_runtime.ArchiveAssistantRuntime(SimpleNamespace(store=LocalStore(tmp_path)))
    assert mgr.max_processes == 2
    assert mgr.idle == 120


def test_p1_system_prompt_prevents_draft_edit_loop():
    prompt = assistant_sdk.SYSTEM_PROMPT
    assert "生成入库草案后立即停止工具调用" in prompt
    assert "严禁在生成草案后反复调用 intake_update_draft" in prompt
    assert "严禁用 ask_user_question 代替草案卡" in prompt


def test_p1_exact_active_duplicate_auto_unchecked_and_skips_ocr(tmp_path: Path):
    dup_sha = sha256(b"active-license-bytes").hexdigest()
    fresh_sha = sha256(b"new-cert-bytes").hexdigest()
    pages = [
        {
            "page_id": "a" * 32,
            "source_file": "10_营业执照_故意重复测试查重.png",
            "filename": "10_营业执照_故意重复测试查重.png",
            "relative_path": "10_营业执照_故意重复测试查重.png",
            "physical_page": 1,
            "source_pages": 1,
            "needs_ocr": True,
            "source_sha256": dup_sha,
            "image_sha256": dup_sha,
            "image_size": 100,
        },
        {
            "page_id": "b" * 32,
            "source_file": "01_黄振萌_毕业证书.png",
            "filename": "01_黄振萌_毕业证书.png",
            "relative_path": "01_黄振萌_毕业证书.png",
            "physical_page": 1,
            "source_pages": 1,
            "needs_ocr": True,
            "source_sha256": fresh_sha,
            "image_sha256": fresh_sha,
            "image_size": 100,
        },
    ]
    reads = {
        "a" * 32: {"text": "", "ocr_status": "cached", "ocr_error_code": None, "called": 0, "duplicate_skipped": True},
        "b" * 32: {"text": "黄振萌 毕业证书", "ocr_status": "recognized", "ocr_error_code": None, "called": 1},
    }
    existing_rows = [
        {
            "material_id": "m" * 32,
            "sha256": dup_sha,
            "category": "business_license",
            "group_key": "g001",
            "group_title": "营业执照",
            "name": "G001-001 营业执照",
            "status": "active",
            "structured_facts": {},
        }
    ]
    groups, _ = intake._draft("s" * 32, pages, reads, existing_rows)
    by_page = {item["page_id"]: (group, item) for group in groups for item in group["items"]}

    dup_group, dup_item = by_page["a" * 32]
    assert dup_item["include"] is False
    assert dup_item.get("duplicate_skipped") is True
    assert dup_group["category"] == "business_license"
    assert any("命中库内已启用同图" in w for w in dup_group["warnings"])

    fresh_group, fresh_item = by_page["b" * 32]
    assert fresh_item["include"] is True
    assert fresh_group["category"] == "personnel_social_security"


def test_p2_word_suggest_field_keeps_contact_phone_and_page_pending():
    assert assistant_word.suggest_field("发包人及联系电话") == "blank_pending"
    assert assistant_word.suggest_field("佐证资料在响应文件中的页码") == "blank_pending"
    assert assistant_word.suggest_field("是否为不可替换人员") == "blank_pending"
    assert assistant_word.suggest_field("联系人及手机") == "blank_pending"
    # True owner / project / amount columns still map accurately
    assert assistant_word.suggest_field("发包人名称") == "owner"
    assert assistant_word.suggest_field("类似业绩项目名称") == "title"
    assert assistant_word.suggest_field("合同金额") == "amount"


def test_p2_zip_export_uses_human_readable_filenames_for_hashed_sources(tmp_path: Path):
    store = LocalStore(tmp_path)
    src = tmp_path / "6e40c42b43bc43eebf023d21c0f68381-source.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    class _FakeLib:
        def __init__(self):
            self.store = store

        def _checked_path(self, row):
            return src

    pkg = SimpleNamespace(
        group_key="g020",
        category="personnel_social_security",
        title="孙善飞 · 人员资质",
        known_gaps=[],
        materials=[
            {
                "material_id": "1" * 32,
                "filename": "6e40c42b43bc43eebf023d21c0f68381-source.png",
                "name": "G020-001 孙善飞 · 人员资质",
                "page_role": "专业技术资格证书",
                "structured_facts": {"page_role": "专业技术资格证书"},
                "version": 1,
                "valid_through": None,
            },
            {
                "material_id": "2" * 32,
                "filename": "01_孙善飞_毕业证书_淄博职业学院.png",
                "name": "01_孙善飞_毕业证书_淄博职业学院",
                "page_role": "学历学位",
                "structured_facts": {"page_role": "学历学位"},
                "version": 1,
                "valid_through": None,
            },
        ],
    )
    saved_exports = []
    saved_cards = []
    ctx = SimpleNamespace(
        user="u" * 32,
        thread="t" * 32,
        row={"thread_id": "t" * 32},
        library=_FakeLib(),
        state={"selected_group_keys": ["g020"]},
        keys=lambda: ["g020"],
        conn=None,
        store=SimpleNamespace(add_export=lambda _conn, _row, **kw: saved_exports.append(kw)),
        card=lambda kind, payload, *rest: (saved_cards.append((kind, payload, rest)), payload)[1],
    )

    orig_catalog = assistant_tools._catalog
    orig_selection = assistant_tools._selection
    try:
        assistant_tools._catalog = lambda _lib, _u: ([pkg], {})
        assistant_tools._selection = lambda pkgs, _keys: pkgs
        out = assistant_tools._export_zip(ctx, "测试导出")
    finally:
        assistant_tools._catalog = orig_catalog
        assistant_tools._selection = orig_selection

    assert out["file_count"] == 2
    zip_path = store.resolve(saved_exports[0]["storage_key"])
    with ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert "00_资料清单与缺件说明.txt" in names
    assert any("01_G020-001 孙善飞 · 人员资质_专业技术资格证书.png" in n for n in names)
    assert any("01_孙善飞_毕业证书_淄博职业学院.png" in n for n in names)
    assert not any("6e40c42b43bc43eebf023d21c0f68381-source.png" in n for n in names)


def test_p2_propose_group_action_supports_standalone_material():
    mid = "a1" * 16
    rows = [
        {
            "material_id": mid,
            "version": 1,
            "group_key": None,
            "group_title": None,
            "category": "qualification_certificate",
            "name": "02_安全生产许可证_已过期_2026-10-16",
            "status": "active",
        }
    ]
    saved = []
    ctx = SimpleNamespace(
        user="u" * 32,
        thread="t" * 32,
        library=SimpleNamespace(materials=lambda _u: rows),
        state={},
        card=lambda kind, payload, *rest: (saved.append((kind, payload, rest)), payload)[1],
    )
    args = SimpleNamespace(
        group_key=f"single:{mid}",
        operation="deactivate",
        category=None,
        group_title=None,
        source_note="已到期停用",
    )
    res = assistant_tools._propose_group_action(ctx, args)
    assert res["status"] == "pending"
    assert res["kind"] == "group_action"
    assert res["target_count"] == 1
    assert "02_安全生产许可证_已过期_2026-10-16" in res["title"]
