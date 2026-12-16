"""Offline tests for standalone audit progress persistence, bounded async queue,
disk staging cleanup, and local WPS COM mutex serialization.
"""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import threading
import time

from docx import Document
from pypdf import PdfWriter
import pytest

from company_bid.platform import final_bid_audit as fba
from company_bid.platform import standalone_audit_progress as sap
from company_bid.platform import standalone_bid_audit as sba
from company_bid.platform.final_bid_audit import FinalBidValidationError
from company_bid.platform.standalone_audit_progress import (
    StandaloneAuditProgress,
    dismiss_standalone_audit_progress,
    get_standalone_audit_progress,
    list_standalone_audit_progress,
    recover_interrupted_standalone_audit_progress,
)
from company_bid.storage import LocalStore


class _FakeDb:
    def __init__(self, user_id: str):
        self.users = {
            user_id: {
                "user_id": user_id,
                "username": user_id,
                "role": "member",
                "active": True,
                "display_name": user_id,
            }
        }

    def _actor(self, conn, actor_id, *, lock=False):
        from company_bid.platform.db import NotFound

        user = self.users.get(actor_id)
        if not user or not user.get("active"):
            raise NotFound("actor missing")
        return user

    def _transaction(self):
        @contextmanager
        def cm():
            yield object()

        return cm()

    def _audit(self, *args, **kwargs):
        pass


@pytest.fixture(autouse=True)
def _reset_audit_scheduler(monkeypatch):
    sba._reset_audit_scheduler_for_tests()
    monkeypatch.delenv("COMPANY_BID_STANDALONE_AUDIT_MAX_CONCURRENT", raising=False)
    monkeypatch.delenv("COMPANY_BID_STANDALONE_AUDIT_MAX_PER_USER", raising=False)
    yield
    sba._reset_audit_scheduler_for_tests()


def _wait_progress(owner: str, progress_id: str, store: LocalStore, predicate, timeout: float = 5.0):
    deadline = time.time() + timeout
    snap = None
    while time.time() < deadline:
        snap = get_standalone_audit_progress(owner, progress_id, store=store)
        if snap is not None and predicate(snap):
            return snap
        time.sleep(0.01)
    return snap


def test_progress_persisted_across_restart_recovery_and_dismiss(tmp_path):
    store = LocalStore(tmp_path / "store")
    owner = "user_progress_store_01"
    other = "user_progress_store_02"
    pid_running = "aud_persist_run_0001"
    pid_done = "aud_persist_done_001"
    pid_mem = "aud_persist_mem_0002"

    p_run = StandaloneAuditProgress(
        owner, pid_running, title="持久化运行中", bid_filename="bid-run.docx", store=store
    )
    p_run.start_step("rules", label="正在解析标书…", percent=17)
    p_done = StandaloneAuditProgress(owner, pid_done, title="持久化完成", store=store)
    time.sleep(0.02)
    p_done.complete(
        "共检出 1 处红线",
        case_id="case_done",
        audit_id="audit_done",
        version_no=1,
        overall_status="warning",
        blocker_count=1,
        warning_count=2,
        info_count=3,
    )

    progress_dir = store.resolve("standalone-audit-progress")
    run_file = progress_dir / f"{owner}__{pid_running}.json"
    done_file = progress_dir / f"{owner}__{pid_done}.json"
    assert run_file.is_file()
    assert done_file.is_file()
    disk_run = json.loads(run_file.read_text(encoding="utf-8"))
    assert disk_run["_pid"] == os.getpid()
    assert disk_run["_owner_user_id"] == owner
    assert disk_run["_finished_epoch"] is None
    disk_done = json.loads(done_file.read_text(encoding="utf-8"))
    assert isinstance(disk_done["_finished_epoch"], float)

    # Simulate server restart: memory registry is empty, records must load from disk.
    with sap._LOCK:
        sap._REGISTRY.clear()

    snap = get_standalone_audit_progress(owner, pid_running, store=store)
    assert snap is not None
    assert snap["status"] == "running"
    assert snap["title"] == "持久化运行中"
    assert snap["phase"] == "rules"
    assert snap["label"] == "正在解析标书…"
    assert snap["percent"] == 17
    assert snap["elapsed_ms"] >= 0
    assert not any(k.startswith("_") for k in snap)

    done = get_standalone_audit_progress(owner, pid_done, store=store)
    assert done is not None
    assert done["status"] == "completed"
    assert done["case_id"] == "case_done" and done["audit_id"] == "audit_done"
    assert done["percent"] == 100
    frozen_elapsed = done["elapsed_ms"]
    time.sleep(0.03)
    assert get_standalone_audit_progress(owner, pid_done, store=store)["elapsed_ms"] == frozen_elapsed

    items = list_standalone_audit_progress(owner, store=store)
    assert [i["progress_id"] for i in items] == [pid_running, pid_done]
    assert items[0]["found"] is True
    assert items[1]["elapsed_ms"] == frozen_elapsed
    assert list_standalone_audit_progress(other, store=store) == []

    # Running disk record cannot be dismissed even though memory registry was cleared.
    assert dismiss_standalone_audit_progress(owner, pid_running, store=store) is False
    assert run_file.is_file()

    # Also create a running record that remains in memory; rewrite both orphaned _pid values.
    p_mem = StandaloneAuditProgress(owner, pid_mem, title="内存中中断", store=store)
    mem_file = progress_dir / f"{owner}__{pid_mem}.json"
    assert mem_file.is_file()
    other_pid = os.getpid() + 100000
    for path in (run_file, mem_file):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_pid"] = other_pid
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    assert recover_interrupted_standalone_audit_progress(None) == 0
    assert recover_interrupted_standalone_audit_progress(store) == 2

    recovered_run = get_standalone_audit_progress(owner, pid_running, store=store)
    assert recovered_run is not None
    assert recovered_run["status"] == "failed"
    assert recovered_run["phase"] == "failed"
    assert recovered_run["label"] == "审核流程因服务重启中断"
    assert "服务重启导致本次审核中断" in recovered_run["error"]
    assert "自动复用缓存" in recovered_run["detail"]
    recovered_now = recovered_run["elapsed_ms"]
    time.sleep(0.03)
    assert get_standalone_audit_progress(owner, pid_running, store=store)["elapsed_ms"] == recovered_now

    # Memory registry entry for the orphaned run is updated as well.
    recovered_mem = get_standalone_audit_progress(owner, pid_mem)
    assert recovered_mem is not None
    assert recovered_mem["status"] == "failed"
    assert recovered_mem["label"] == "审核流程因服务重启中断"

    # Completed record unaffected by recovery.
    done_after = get_standalone_audit_progress(owner, pid_done, store=store)
    assert done_after is not None and done_after["status"] == "completed"
    assert done_after["case_id"] == "case_done"

    # Dismiss removes both memory and disk records; disk-only completed record can also be dismissed.
    assert dismiss_standalone_audit_progress(owner, pid_mem, store=store) is True
    assert get_standalone_audit_progress(owner, pid_mem) is None
    assert not mem_file.exists()
    assert dismiss_standalone_audit_progress(other, pid_done, store=store) is False
    assert dismiss_standalone_audit_progress(owner, pid_done, store=store) is True
    assert get_standalone_audit_progress(owner, pid_done, store=store) is None
    assert not done_file.exists()


def test_bounded_concurrency_queue_and_staging_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_CONCURRENT", "1")
    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_PER_USER", "5")
    store = LocalStore(tmp_path / "store")
    actor = "user_queue_owner_01"
    db = _FakeDb(actor)

    entered_first = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0
    seen_bids: list[bytes] = []
    seen_tenders: list[object] = []

    def _serial_run(db_, store_, actor_id, **kwargs):
        nonlocal active, max_active
        progress = kwargs["progress"]
        with state_lock:
            idx = len(seen_bids)
            seen_bids.append(kwargs["bid_bytes"])
            seen_tenders.append(kwargs.get("tender_files"))
            active += 1
            max_active = max(max_active, active)
        try:
            if idx == 0:
                entered_first.set()
                assert release_first.wait(5.0)
            progress.complete(
                "串行完成",
                case_id="case_queue",
                audit_id="audit_queue",
                version_no=1,
                overall_status="pass",
                blocker_count=0,
                warning_count=0,
                info_count=0,
            )
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(sba, "create_standalone_audit_case_and_run", _serial_run)
    staging_root = store.resolve("standalone-audit-staging")
    try:
        r1 = sba.start_standalone_audit_case_async(
            db,
            store,
            actor,
            bid_filename="队列标书1.docx",
            bid_bytes=b"BID-ONE",
            tender_files=[("招标正文.pdf", b"TENDER-ONE")],
            run_wps=False,
            run_proof_ocr=False,
            title="队列任务1",
            progress_id="aud_queue_case_0001",
        )
        assert r1["accepted"] is True
        assert entered_first.wait(5.0)

        r2 = sba.start_standalone_audit_case_async(
            db,
            store,
            actor,
            bid_filename="队列标书2.docx",
            bid_bytes=b"BID-TWO",
            run_wps=False,
            run_proof_ocr=False,
            title="队列任务2",
            progress_id="aud_queue_case_0002",
        )
        snap2 = get_standalone_audit_progress(actor, r2["progress_id"], store=store)
        assert snap2 is not None
        assert snap2["phase"] == "queued"
        assert snap2["status"] == "running"
        assert "前方还有 1 个任务" in snap2["label"]
        assert snap2["detail"] == "服务当前并发已满，任务已安全排队，切页或刷新不会丢失"
        assert snap2["percent"] >= 4
        assert (staging_root / r2["progress_id"]).is_dir()

        release_first.set()
        s1 = _wait_progress(actor, r1["progress_id"], store, lambda s: s["status"] == "completed")
        s2 = _wait_progress(actor, r2["progress_id"], store, lambda s: s["status"] == "completed")
        assert s1 is not None and s1["status"] == "completed"
        assert s2 is not None and s2["status"] == "completed"
        assert max_active == 1
        assert seen_bids == [b"BID-ONE", b"BID-TWO"]
        assert seen_tenders[0] == [("招标正文.pdf", b"TENDER-ONE")]
        for pid in (r1["progress_id"], r2["progress_id"]):
            assert not (staging_root / pid).exists()
        assert not staging_root.exists() or not any(staging_root.iterdir())
    finally:
        release_first.set()

    # Failure path must also clean up its staging directory and release scheduler counters.
    def _failing_run(db_, store_, actor_id, **kwargs):
        progress = kwargs["progress"]
        assert (store_.resolve("standalone-audit-staging") / progress.progress_id).is_dir()
        raise RuntimeError("模拟审核失败")

    monkeypatch.setattr(sba, "create_standalone_audit_case_and_run", _failing_run)
    r3 = sba.start_standalone_audit_case_async(
        db,
        store,
        actor,
        bid_filename="失败标书.docx",
        bid_bytes=b"BAD-BID",
        run_wps=False,
        run_proof_ocr=False,
        title="失败任务",
        progress_id="aud_queue_fail_0003",
    )
    snap3 = _wait_progress(actor, r3["progress_id"], store, lambda s: s["status"] == "failed")
    assert snap3 is not None and snap3["status"] == "failed"
    assert "模拟审核失败" in snap3["error"]
    assert not (staging_root / r3["progress_id"]).exists()
    assert not staging_root.exists() or not any(staging_root.iterdir())
    assert sba._ACTIVE_TASKS_TOTAL == 0
    assert sba._RUNNING_TASKS_TOTAL == 0
    assert sba._ACTIVE_BY_USER.get(actor, 0) == 0


def test_cleanup_stale_standalone_audit_staging(tmp_path):
    store = LocalStore(tmp_path / "store")
    root = store.resolve("standalone-audit-staging")
    stale = root / "stale_job"
    stale.mkdir(parents=True)
    (stale / "bid.docx").write_bytes(b"stale")
    fresh = root / "fresh_job"
    fresh.mkdir()
    (fresh / "bid.docx").write_bytes(b"fresh")
    old_time = time.time() - 7200 - 120
    os.utime(stale, (old_time, old_time))

    assert sba.cleanup_stale_standalone_audit_staging(None) == 0
    assert sba.cleanup_stale_standalone_audit_staging(store, max_age_seconds=7200.0) == 1
    assert not stale.exists()
    assert fresh.exists()


def test_per_user_concurrency_limit_rejects_without_progress_or_staging(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_CONCURRENT", "1")
    monkeypatch.setenv("COMPANY_BID_STANDALONE_AUDIT_MAX_PER_USER", "2")
    store = LocalStore(tmp_path / "store")
    actor = "user_limit_owner_01"
    db = _FakeDb(actor)

    entered = threading.Event()
    gate = threading.Event()

    def _blocking_run(db_, store_, actor_id, **kwargs):
        entered.set()
        assert gate.wait(5.0)
        kwargs["progress"].complete(
            "完成",
            case_id="case_limit",
            audit_id="audit_limit",
            version_no=1,
            overall_status="pass",
            blocker_count=0,
            warning_count=0,
            info_count=0,
        )

    monkeypatch.setattr(sba, "create_standalone_audit_case_and_run", _blocking_run)
    staging_root = store.resolve("standalone-audit-staging")
    third_pid = "aud_limit_task_0003"
    try:
        r1 = sba.start_standalone_audit_case_async(
            db,
            store,
            actor,
            bid_filename="限流1.docx",
            bid_bytes=b"LIMIT-1",
            run_wps=False,
            run_proof_ocr=False,
            progress_id="aud_limit_task_0001",
        )
        assert entered.wait(5.0)
        r2 = sba.start_standalone_audit_case_async(
            db,
            store,
            actor,
            bid_filename="限流2.docx",
            bid_bytes=b"LIMIT-2",
            run_wps=False,
            run_proof_ocr=False,
            progress_id="aud_limit_task_0002",
        )

        with pytest.raises(FinalBidValidationError) as excinfo:
            sba.start_standalone_audit_case_async(
                db,
                store,
                actor,
                bid_filename="限流3.docx",
                bid_bytes=b"LIMIT-3",
                run_wps=False,
                run_proof_ocr=False,
                title="超限任务",
                progress_id=third_pid,
            )
        assert "多个审标任务" in str(excinfo.value)
        assert get_standalone_audit_progress(actor, third_pid, store=store) is None
        assert not (staging_root / third_pid).exists()
        ids = [item["progress_id"] for item in list_standalone_audit_progress(actor, store=store)]
        assert third_pid not in ids
        assert set(ids) == {r1["progress_id"], r2["progress_id"]}
    finally:
        gate.set()

    s1 = _wait_progress(actor, r1["progress_id"], store, lambda s: s["status"] == "completed")
    s2 = _wait_progress(actor, r2["progress_id"], store, lambda s: s["status"] == "completed")
    assert s1 is not None and s1["status"] == "completed"
    assert s2 is not None and s2["status"] == "completed"
    assert not (staging_root / third_pid).exists()
    assert not staging_root.exists() or not any(staging_root.iterdir())
    assert sba._ACTIVE_TASKS_TOTAL == 0
    assert sba._RUNNING_TASKS_TOTAL == 0
    assert sba._ACTIVE_BY_USER.get(actor, 0) == 0


def _minimal_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _simple_docx_bytes() -> bytes:
    doc = Document()
    doc.add_paragraph("WPS 互斥锁测试")
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_run_wps_refresh_serializes_local_com_calls(monkeypatch):
    harness_root = Path(__file__).resolve().parents[1] / "experiments"
    if str(harness_root) not in sys.path:
        sys.path.insert(0, str(harness_root))
    from deepseek_harness import preview

    monkeypatch.delenv("COMPANY_BID_WPS_REMOTE_URL", raising=False)
    monkeypatch.setattr(preview, "wps_registration_reason", lambda: None)

    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def _fake_export(src, export_dir, source_hash, work):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.06)
            (export_dir / "refreshed.docx").write_bytes(Path(src).read_bytes())
            (export_dir / "pages.pdf").write_bytes(_minimal_pdf_bytes())
            (export_dir / "receipt.json").write_text(
                json.dumps(
                    {
                        "pageCount": 1,
                        "toc_entry_count": 0,
                        "field_errors": [],
                        "docx_field_placeholders": False,
                    }
                ),
                encoding="utf-8",
            )
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(preview, "_export", _fake_export)
    raw_docx = _simple_docx_bytes()
    results: list[dict] = []
    errors: list[BaseException] = []

    def _call():
        try:
            results.append(fba._run_wps_refresh(raw_docx))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert not errors
    assert len(results) == 2
    assert all(r.get("status") == "refreshed" for r in results), results
    assert max_active == 1


def test_recover_interrupted_progress_same_pid_after_container_restart(tmp_path):
    store = LocalStore(tmp_path / "store")
    owner = "user_same_pid_restart_01"
    pid = "aud_same_pid_restart_01"
    prog = StandaloneAuditProgress(owner, pid, title="容器重启恢复", store=store)
    prog.start_step("rules", label="正在解析标书…", percent=17)

    progress_file = store.resolve("standalone-audit-progress") / f"{owner}__{pid}.json"
    disk = json.loads(progress_file.read_text(encoding="utf-8"))
    assert disk["_pid"] == os.getpid()
    assert disk["_instance_id"] == sap._PROCESS_INSTANCE_ID
    disk["_instance_id"] = "old-container-boot-id"
    progress_file.write_text(json.dumps(disk, ensure_ascii=False), encoding="utf-8")

    with sap._LOCK:
        sap._REGISTRY.clear()

    assert recover_interrupted_standalone_audit_progress(store) == 1

    recovered = get_standalone_audit_progress(owner, pid, store=store)
    assert recovered is not None
    assert recovered["status"] == "failed"
    assert recovered["phase"] == "failed"
    assert recovered["label"] == "审核流程因服务重启中断"
    frozen = recovered["elapsed_ms"]
    time.sleep(0.03)
    later = get_standalone_audit_progress(owner, pid, store=store)
    assert later is not None
    assert later["elapsed_ms"] == frozen


def test_bid_path_with_in_memory_tender_files_handoff(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    actor = "user_handoff_owner_01"
    db = _FakeDb(actor)
    staging_dir = store.resolve("standalone-audit-staging/api_handoff_test")
    staging_dir.mkdir(parents=True, exist_ok=True)
    bid_path = staging_dir / "bid.docx"
    bid_path.write_bytes(b"BID-FROM-STAGING-PATH")

    captured: dict[str, object] = {}

    def _fake_run(db_, store_, actor_id, **kwargs):
        captured["bid_bytes"] = kwargs["bid_bytes"]
        captured["tender_files"] = kwargs.get("tender_files")
        captured["precomputed_tender_criteria"] = kwargs.get("precomputed_tender_criteria")
        kwargs["progress"].complete(
            "带入速拆完成",
            case_id="case_handoff",
            audit_id="audit_handoff",
            version_no=1,
            overall_status="pass",
            blocker_count=0,
            warning_count=0,
            info_count=0,
        )

    monkeypatch.setattr(sba, "create_standalone_audit_case_and_run", _fake_run)
    result = sba.start_standalone_audit_case_async(
        db,
        store,
        actor,
        bid_filename="成品标书.docx",
        bid_bytes=None,
        bid_path=bid_path,
        tender_files=[("速拆招标.pdf", b"%PDF-handoff")],
        staging_dir=staging_dir,
        precomputed_tender_criteria={"tender_code": "UNPACK-HANDOFF"},
        run_wps=False,
        run_proof_ocr=False,
        title="带入速拆审标",
        progress_id="aud_handoff_case_0001",
    )
    snap = _wait_progress(
        actor,
        result["progress_id"],
        store,
        lambda s: s["status"] == "completed",
    )
    assert snap is not None and snap["status"] == "completed"
    assert captured["bid_bytes"] == b"BID-FROM-STAGING-PATH"
    assert captured["tender_files"] == [("速拆招标.pdf", b"%PDF-handoff")]
    assert captured["precomputed_tender_criteria"] == {"tender_code": "UNPACK-HANDOFF"}
    assert not staging_dir.exists()
