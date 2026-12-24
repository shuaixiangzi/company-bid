"""Thread-safe in-memory real-time progress tracker for Standalone Final Bid Audit runs.

Allows the frontend upload workbench and revision modal to poll real server-side progress
(tender extraction, deterministic rules, live OCR page counter, and each parallel DeepSeek
auditor module) while a large 100-300+ page bid audit executes.

Security & hygiene:
- Strictly scoped by `(owner_user_id, progress_id)` so users can only inspect their own runs.
- Bounded memory with automatic 30-minute TTL eviction.
- Never stores secrets, raw bid text, or personal ID numbers.
"""

from __future__ import annotations

import copy
import errno
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..storage import LocalStore, atomic_json

logger = logging.getLogger(__name__)

_PROGRESS_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_PROGRESS_DIR_NAME = "standalone-audit-progress"
_TTL_SECONDS = 1800.0
_LOCK = threading.Lock()
_REGISTRY: dict[tuple[str, str], dict[str, Any]] = {}
_TRANSIENT_PERSIST_KEYS = frozenset({"_started_mono", "_updated_mono", "_finished_mono"})
_PROCESS_INSTANCE_ID = uuid4().hex


def _is_same_process(rec: dict[str, Any]) -> bool:
    if rec.get("_pid") != os.getpid():
        return False
    inst = rec.get("_instance_id")
    return inst is None or inst == _PROCESS_INSTANCE_ID


def is_valid_progress_id(raw: str | None) -> bool:
    return bool(raw and _PROGRESS_ID_RE.fullmatch(raw.strip()))


def _safe_owner(owner_user_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", owner_user_id)[:80] or "user"


def _progress_dir(store: LocalStore) -> Path:
    return store.resolve(_PROGRESS_DIR_NAME)


def _progress_path(store: LocalStore, owner_user_id: str, progress_id: str) -> Path:
    return _progress_dir(store) / f"{_safe_owner(owner_user_id)}__{progress_id}.json"


def _record_updated_epoch(rec: dict[str, Any]) -> float:
    raw = rec.get("_updated_epoch")
    if raw is None:
        raw = rec.get("_created_epoch")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _persist_record(store: LocalStore | None, rec: dict[str, Any]) -> None:
    if store is None:
        return
    owner = str(rec.get("_owner_user_id") or "")
    progress_id = str(rec.get("progress_id") or "")
    if not owner or not progress_id:
        return
    try:
        data = {k: v for k, v in rec.items() if k not in _TRANSIENT_PERSIST_KEYS}
        data["owner_pid"] = os.getpid()
        atomic_json(_progress_path(store, owner, progress_id), data)
    except Exception as exc:
        logger.warning("Failed to persist standalone audit progress %s: %s", progress_id, exc)


def _read_disk_record(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _pid_is_alive(pid: int) -> bool:
    """Return True when the process with ``pid`` appears to still be alive."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(0x1000, False, pid_int)
            if not handle:
                try:
                    last_error = int(kernel32.GetLastError())
                except Exception:
                    last_error = 0
                return last_error == 5  # ERROR_ACCESS_DENIED: process exists
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return getattr(exc, "errno", None) == errno.EPERM
    return True


def _progress_id_conflicts(
    owner_user_id: str,
    progress_id: str,
    store: LocalStore | None,
) -> bool:
    rec = _REGISTRY.get((owner_user_id, progress_id))
    if rec is not None and rec.get("status") == "running":
        return True
    if store is not None:
        try:
            disk_rec = _read_disk_record(_progress_path(store, owner_user_id, progress_id))
        except Exception:
            disk_rec = None
        if disk_rec is not None and disk_rec.get("status") == "running":
            return True
    return False


def _allocate_available_progress_id(
    owner_user_id: str,
    requested: str,
    store: LocalStore | None,
) -> str:
    base = requested[:55].rstrip("_-") or "aud"
    for _ in range(32):
        candidate = f"{base}_{uuid4().hex[:8]}"
        if not _progress_id_conflicts(owner_user_id, candidate, store):
            return candidate
    return f"aud_{uuid4().hex[:16]}"


def _scan_disk_progress(
    store: LocalStore,
    *,
    owner_user_id: str | None = None,
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    try:
        directory = _progress_dir(store)
    except Exception:
        return []
    if not directory.is_dir():
        return []
    now = time.time() if now_epoch is None else now_epoch
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        rec = _read_disk_record(path)
        if rec is None:
            continue
        if now - _record_updated_epoch(rec) > _TTL_SECONDS:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if owner_user_id is not None and rec.get("_owner_user_id") != owner_user_id:
            continue
        records.append(rec)
    return records


def _prune_expired(now: float) -> None:
    stale = [k for k, v in _REGISTRY.items() if now - float(v.get("_updated_mono", 0.0)) > _TTL_SECONDS]
    for k in stale:
        _REGISTRY.pop(k, None)


class StandaloneAuditProgress:
    """Live stage & counter reporter attached to a single standalone audit request."""

    def __init__(
        self,
        owner_user_id: str,
        progress_id: str | None,
        *,
        has_tender: bool = False,
        run_ocr: bool = True,
        run_pricing_llm: bool = False,
        ocr_engine_label: str = "OCR",
        mode: str = "create",
        title: str = "",
        bid_filename: str = "",
        case_id: str | None = None,
        store: LocalStore | None = None,
    ) -> None:
        self.owner_user_id = owner_user_id
        self.progress_id = progress_id.strip() if is_valid_progress_id(progress_id) else ""
        self._started_mono = time.monotonic()
        self._store = store
        self._key = (owner_user_id, self.progress_id) if self.progress_id else None
        if self._key is None:
            return

        steps = [
            {
                "key": "tender",
                "label": "读取招标文件与要求",
                "status": "pending" if has_tender else "skipped",
                "detail": "文件角色识别、提取限价、截止日与废标条款" if has_tender else "本次未上传招标对照",
            },
            {
                "key": "rules",
                "label": "解析标书与结构建图",
                "status": "pending",
                "detail": "提取章节、合并格表格与待补高亮",
            },
            {
                "key": "ocr",
                "label": "扫描证明图识别",
                "status": "pending" if run_ocr else "skipped",
                "detail": "筛选证明页并按需自动旋正识图" if run_ocr else "未开启扫描证明识图",
            },
            {
                "key": "llm",
                "label": "多专窗自主查证与统筹",
                "status": "pending",
                "detail": (
                    "证照 · 人员 · 业绩 · 匿名报价 · 正文 · 终审统筹"
                    if run_pricing_llm
                    else "证照 · 人员 · 业绩 · 正文 · 终审统筹"
                ),
            },
            {
                "key": "save",
                "label": "保存并生成审标报告",
                "status": "pending",
                "detail": "",
            },
        ]
        now = time.monotonic()
        now_epoch = time.time()
        with _LOCK:
            _prune_expired(now)
            if _progress_id_conflicts(owner_user_id, self.progress_id, self._store):
                self.progress_id = _allocate_available_progress_id(
                    owner_user_id, self.progress_id, self._store
                )
                self._key = (owner_user_id, self.progress_id)
            rec = {
                "progress_id": self.progress_id,
                "status": "running",
                "mode": "revision" if mode == "revision" else "create",
                "title": (title or "").strip()[:200],
                "bid_filename": (bid_filename or "").strip()[:240],
                "case_id": case_id,
                "audit_id": None,
                "version_no": None,
                "overall_status": None,
                "blocker_count": None,
                "warning_count": None,
                "info_count": None,
                "phase": "initializing",
                "percent": 3,
                "label": "已接收文件，准备开始审核…",
                "detail": "",
                "ocr_done": 0,
                "ocr_total": 0,
                "ocr_cached": 0,
                "ocr_estimated_cny": 0.0,
                "llm_modules": {
                    "tender_criteria": "pending" if has_tender else "skipped",
                    "qual_and_credit": "pending",
                    "personnel": "pending",
                    "performance": "pending",
                    "body_semantics": "pending",
                    **({"pricing_audit": "pending"} if run_pricing_llm else {}),
                },
                "llm_module_details": {},
                "steps": steps,
                "error": None,
                "_owner_user_id": owner_user_id,
                "owner_pid": os.getpid(),
                "_pid": os.getpid(),
                "_instance_id": _PROCESS_INSTANCE_ID,
                "_started_mono": self._started_mono,
                "_updated_mono": now,
                "_created_epoch": now_epoch,
                "_updated_epoch": now_epoch,
                "_finished_epoch": None,
                "_finished_mono": None,
            }
            _REGISTRY[self._key] = rec
            if self._store is not None:
                _persist_record(self._store, rec)

    def update_meta(self, *, title: str | None = None, case_id: str | None = None) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            if title is not None:
                rec["title"] = title.strip()[:200]
            if case_id is not None:
                rec["case_id"] = case_id

        self._mutate(_apply)

    def _mutate(self, fn) -> None:
        if self._key is None:
            return
        with _LOCK:
            rec = _REGISTRY.get(self._key)
            if rec is None:
                return
            fn(rec)
            rec["_updated_mono"] = time.monotonic()
            rec["_updated_epoch"] = time.time()
            if self._store is not None:
                _persist_record(self._store, rec)

    def set_queued(self, ahead: int) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["phase"] = "queued"
            rec["percent"] = max(int(rec.get("percent") or 0), 4)
            if ahead <= 0:
                rec["label"] = "正在分配审核资源…"
            else:
                rec["label"] = f"排队等待审核（前方还有 {ahead} 个任务）…"
            rec["detail"] = "服务当前并发已满，任务已安全排队，切页或刷新不会丢失"

        self._mutate(_apply)

    @staticmethod
    def _set_step(rec: dict[str, Any], key: str, status: str, detail: str | None = None) -> None:
        for st in rec["steps"]:
            if st["key"] == key:
                st["status"] = status
                if detail is not None:
                    st["detail"] = detail
                break

    def start_step(self, step_key: str, *, label: str, detail: str = "", percent: int | None = None) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["phase"] = step_key
            rec["label"] = label
            if detail:
                rec["detail"] = detail
            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))
            self._set_step(rec, step_key, "running", detail or None)

        self._mutate(_apply)

    def finish_step(
        self,
        step_key: str,
        *,
        detail: str = "",
        status: str = "done",
        percent: int | None = None,
    ) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            self._set_step(rec, step_key, status, detail or None)
            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))

        self._mutate(_apply)

    def update_ocr_prepare(self, label: str, detail: str = "", *, percent: int = 24) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["phase"] = "ocr"
            rec["label"] = label
            rec["detail"] = detail
            rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))
            self._set_step(rec, "ocr", "running", detail or label)

        self._mutate(_apply)

    def update_ocr_progress(
        self,
        *,
        done: int,
        total: int,
        cached: int,
        estimated_cny: float,
        engine_label: str,
    ) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["phase"] = "ocr"
            rec["ocr_done"] = int(done)
            rec["ocr_total"] = int(total)
            rec["ocr_cached"] = int(cached)
            rec["ocr_estimated_cny"] = round(float(estimated_cny), 6)
            ratio = (float(done) / float(total)) if total > 0 else 1.0
            pct = 26 + int(round(ratio * 46))  # 26% -> 72%
            rec["percent"] = max(int(rec["percent"]), min(72, pct))
            rec["label"] = f"正在识别扫描证明图（{done} / {total} 页）"
            cache_part = f"复用缓存 {cached} 页" if cached > 0 else "实时识图中"
            step_detail = f"已完成 {done} / {total} 页（{cache_part}）"
            rec["detail"] = step_detail
            self._set_step(rec, "ocr", "running", step_detail)

        self._mutate(_apply)

    def update_llm_module(self, module_key: str, status: str, detail: str = "") -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["llm_modules"][module_key] = status
            if detail:
                rec["llm_module_details"][module_key] = detail
            if module_key == "tender_criteria":
                if status == "running":
                    rec["phase"] = "tender"
                    rec["label"] = "正在提取招标要求与开标日期…"
                    rec["detail"] = detail or "正在通读招标主件与附件"
                    rec["percent"] = max(int(rec["percent"]), 10)
                    self._set_step(rec, "tender", "running", rec["detail"])
                elif status in {"done", "failed", "skipped"}:
                    rec["percent"] = max(int(rec["percent"]), 16)
                return

            if module_key == "final_coordinator":
                rec["phase"] = "llm"
                if status == "running":
                    rec["percent"] = max(int(rec["percent"]), 94)
                    rec["label"] = "正在跨专窗终审统筹…"
                    rec["detail"] = detail or "跨专窗去重、电子签章合并与红线准入复核"
                    self._set_step(rec, "llm", "running", rec["detail"])
                else:
                    rec["percent"] = max(int(rec["percent"]), 96)
                    rec["label"] = "多专窗查证与终审统筹已完成"
                    rec["detail"] = detail or "正在归档生成审标报告…"
                    self._set_step(rec, "llm", "done", rec["detail"])
                return

            # Parallel audit modules (4 core + anonymous pricing_audit;
            # when body_semantics splits into body_commercial + body_technical, track both chips live!)
            rec["phase"] = "llm"
            has_split_body = (
                "body_commercial" in rec["llm_modules"] or "body_technical" in rec["llm_modules"]
            )
            base_keys = ["qual_and_credit", "personnel", "performance"]
            if "pricing_audit" in rec["llm_modules"]:
                base_keys.append("pricing_audit")
            if has_split_body:
                base_keys.extend(["body_commercial", "body_technical"])
            else:
                base_keys.append("body_semantics")
            total_mods = len(base_keys)
            finished = sum(1 for k in base_keys if rec["llm_modules"].get(k) in {"done", "failed", "skipped"})
            running = [k for k in base_keys if rec["llm_modules"].get(k) == "running"]
            pct = 74 + int(round((finished / float(max(1, total_mods))) * 20))
            rec["percent"] = max(int(rec["percent"]), min(94, pct))
            name_map = {
                "qual_and_credit": "证照与信誉",
                "personnel": "人员与社保",
                "performance": "业绩与合同",
                "pricing_audit": "匿名报价与清单",
                "body_commercial": "商务与表证",
                "body_technical": "技术方案与评分",
                "body_semantics": "正文内容与条款",
                "final_coordinator": "终审统筹",
            }
            if running:
                run_labels = "、".join(name_map.get(k, k) for k in running)
                rec["label"] = f"多专窗自主查证中（{finished}/{total_mods} 已完成）"
                if detail and "查证" in detail:
                    rec["detail"] = f"{name_map.get(module_key, module_key)}：{detail}"
                else:
                    rec["detail"] = f"正在核验：{run_labels}"
            else:
                rec["label"] = f"各专窗核验已完成（{finished}/{total_mods}）"
                rec["detail"] = detail or "即将进入跨专窗终审统筹…"
            coord_running = rec["llm_modules"].get("final_coordinator") == "running"
            self._set_step(rec, "llm", "running" if (running or coord_running) else "done", rec["detail"])

        self._mutate(_apply)

    def complete(
        self,
        detail: str = "体检报告已生成",
        *,
        case_id: str | None = None,
        audit_id: str | None = None,
        version_no: int | None = None,
        overall_status: str | None = None,
        blocker_count: int | None = None,
        warning_count: int | None = None,
        info_count: int | None = None,
        title: str | None = None,
    ) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["status"] = "completed"
            rec["phase"] = "completed"
            rec["percent"] = 100
            rec["label"] = "成品标书审核已完成"
            rec["detail"] = detail
            if case_id is not None:
                rec["case_id"] = case_id
            if audit_id is not None:
                rec["audit_id"] = audit_id
            if version_no is not None:
                rec["version_no"] = int(version_no)
            if overall_status is not None:
                rec["overall_status"] = overall_status
            if blocker_count is not None:
                rec["blocker_count"] = int(blocker_count)
            if warning_count is not None:
                rec["warning_count"] = int(warning_count)
            if info_count is not None:
                rec["info_count"] = int(info_count)
            if title is not None:
                rec["title"] = title.strip()[:200]
            rec["_finished_mono"] = time.monotonic()
            rec["_finished_epoch"] = time.time()
            self._set_step(rec, "save", "done", detail)

        self._mutate(_apply)

    def fail(self, error_message: str) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["status"] = "failed"
            rec["phase"] = "failed"
            rec["error"] = error_message[:300]
            rec["label"] = "审核流程已中止"
            rec["detail"] = error_message[:200]
            rec["_finished_mono"] = time.monotonic()
            rec["_finished_epoch"] = time.time()

        self._mutate(_apply)


def _elapsed_ms(rec: dict[str, Any], now_mono: float, now_epoch: float | None = None) -> int:
    started_mono = rec.get("_started_mono")
    if _is_same_process(rec) and started_mono is not None:
        finished = rec.get("_finished_mono")
        ref = float(finished) if finished is not None else now_mono
        return int(max(0.0, (ref - float(started_mono)) * 1000))
    created_epoch = rec.get("_created_epoch")
    if created_epoch is not None:
        finished_epoch = rec.get("_finished_epoch")
        if finished_epoch is not None:
            ref_epoch = float(finished_epoch)
        else:
            ref_epoch = time.time() if now_epoch is None else float(now_epoch)
        return int(max(0.0, (ref_epoch - float(created_epoch)) * 1000))
    finished = rec.get("_finished_mono")
    ref = float(finished) if finished is not None else now_mono
    return int(max(0.0, (ref - float(rec.get("_started_mono", now_mono))) * 1000))


def _snapshot_record(
    rec: dict[str, Any],
    *,
    now_mono: float,
    now_epoch: float,
    include_found: bool = False,
) -> dict[str, Any]:
    snap = copy.deepcopy({
        k: v
        for k, v in rec.items()
        if not str(k).startswith("_") and k != "owner_pid"
    })
    if include_found:
        snap["found"] = True
    snap["elapsed_ms"] = _elapsed_ms(rec, now_mono, now_epoch)
    return snap


def _is_listable_record(
    rec: dict[str, Any],
    *,
    now_mono: float,
    now_epoch: float,
    include_finished_seconds: float,
) -> bool:
    status = rec.get("status")
    if status == "running":
        return True
    if status not in {"completed", "failed"}:
        return False
    finished_epoch = rec.get("_finished_epoch")
    if finished_epoch is not None:
        try:
            return (now_epoch - float(finished_epoch)) <= include_finished_seconds
        except (TypeError, ValueError):
            return False
    finished_mono = rec.get("_finished_mono")
    if finished_mono is not None:
        return (now_mono - float(finished_mono)) <= include_finished_seconds
    return False


def get_standalone_audit_progress(
    owner_user_id: str,
    progress_id: str,
    *,
    store: LocalStore | None = None,
) -> dict[str, Any] | None:
    if not is_valid_progress_id(progress_id):
        return None
    pid = progress_id.strip()
    now = time.monotonic()
    now_epoch = time.time()
    with _LOCK:
        _prune_expired(now)
        rec = _REGISTRY.get((owner_user_id, pid))
        if store is not None:
            disk_rec = None
            for candidate in _scan_disk_progress(store, owner_user_id=owner_user_id, now_epoch=now_epoch):
                if candidate.get("progress_id") == pid:
                    disk_rec = candidate
                    break
            if disk_rec is not None and (
                rec is None or _record_updated_epoch(disk_rec) > _record_updated_epoch(rec)
            ):
                rec = disk_rec
        if rec is None:
            return None
        return _snapshot_record(rec, now_mono=now, now_epoch=now_epoch)


def list_standalone_audit_progress(
    owner_user_id: str,
    *,
    include_finished_seconds: float = 600.0,
    store: LocalStore | None = None,
) -> list[dict[str, Any]]:
    """Return the owner's running tasks and recently finished ones (newest first)."""
    now = time.monotonic()
    now_epoch = time.time()
    items: list[tuple[bool, float, dict[str, Any]]] = []
    with _LOCK:
        _prune_expired(now)
        merged: dict[str, dict[str, Any]] = {}
        for (key_owner, key_pid), rec in _REGISTRY.items():
            if key_owner != owner_user_id:
                continue
            merged[key_pid] = rec
        if store is not None:
            for disk_rec in _scan_disk_progress(store, owner_user_id=owner_user_id, now_epoch=now_epoch):
                disk_pid = str(disk_rec.get("progress_id") or "")
                if not disk_pid:
                    continue
                existing = merged.get(disk_pid)
                if existing is None or _record_updated_epoch(disk_rec) > _record_updated_epoch(existing):
                    merged[disk_pid] = disk_rec
        for rec in merged.values():
            if not _is_listable_record(
                rec,
                now_mono=now,
                now_epoch=now_epoch,
                include_finished_seconds=include_finished_seconds,
            ):
                continue
            snap = _snapshot_record(rec, now_mono=now, now_epoch=now_epoch, include_found=True)
            try:
                created_epoch = float(rec.get("_created_epoch", 0.0))
            except (TypeError, ValueError):
                created_epoch = 0.0
            items.append((rec.get("status") == "running", created_epoch, snap))
    items.sort(key=lambda entry: (0 if entry[0] else 1, -entry[1]))
    return [entry[2] for entry in items]


def dismiss_standalone_audit_progress(
    owner_user_id: str,
    progress_id: str,
    *,
    store: LocalStore | None = None,
) -> bool:
    """Remove a finished/failed progress record owned by `owner_user_id`; running tasks are protected."""
    if not is_valid_progress_id(progress_id):
        return False
    pid = progress_id.strip()
    key = (owner_user_id, pid)
    now = time.monotonic()
    now_epoch = time.time()
    with _LOCK:
        _prune_expired(now)
        rec = _REGISTRY.get(key)
        disk_recs: list[dict[str, Any]] = []
        if store is not None:
            disk_recs = [
                candidate
                for candidate in _scan_disk_progress(store, owner_user_id=owner_user_id, now_epoch=now_epoch)
                if candidate.get("progress_id") == pid
            ]
        disk_rec = disk_recs[0] if disk_recs else None
        if rec is None and disk_rec is None:
            return False
        if (rec is not None and rec.get("status") == "running") or (
            disk_rec is not None and disk_rec.get("status") == "running"
        ):
            return False
        _REGISTRY.pop(key, None)
        if store is not None:
            try:
                _progress_path(store, owner_user_id, pid).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to remove standalone audit progress %s: %s", pid, exc)
        return True


def recover_interrupted_standalone_audit_progress(store: LocalStore | None) -> int:
    """Mark orphaned running progress files from a previous server process as failed."""
    if store is None:
        return 0
    try:
        directory = _progress_dir(store)
    except Exception:
        return 0
    if not directory.is_dir():
        return 0
    recovered = 0
    for path in sorted(directory.glob("*.json")):
        rec = _read_disk_record(path)
        if rec is None:
            continue
        if rec.get("status") != "running" or _is_same_process(rec):
            continue
        owner_pid: int | None = None
        if rec.get("owner_pid") is not None:
            try:
                owner_pid = int(rec["owner_pid"])
            except (TypeError, ValueError):
                owner_pid = None
        if (
            owner_pid is not None
            and owner_pid > 0
            and owner_pid != os.getpid()
            and _pid_is_alive(owner_pid)
        ):
            continue
        now = time.time()
        rec["status"] = "failed"
        rec["phase"] = "failed"
        rec["label"] = "审核流程因服务重启中断"
        rec["error"] = "服务重启导致本次审核中断，请重新提交审核（已识别图片会自动复用缓存）。"
        rec["detail"] = "请重新上传提交，未改动的扫描图会自动复用缓存"
        rec["_finished_epoch"] = now
        rec["_updated_epoch"] = now
        try:
            atomic_json(path, rec)
        except Exception as exc:
            logger.warning("Failed to recover interrupted standalone audit progress file %s: %s", path.name, exc)
            continue
        owner = str(rec.get("_owner_user_id") or "")
        pid = str(rec.get("progress_id") or "")
        if owner and pid:
            with _LOCK:
                mem = _REGISTRY.get((owner, pid))
                if mem is not None:
                    mem["status"] = "failed"
                    mem["phase"] = "failed"
                    mem["label"] = rec["label"]
                    mem["error"] = rec["error"]
                    mem["detail"] = rec["detail"]
                    mem["_finished_epoch"] = now
                    mem["_updated_epoch"] = now
                    mem["_finished_mono"] = time.monotonic()
                    mem["_updated_mono"] = time.monotonic()
        recovered += 1
    return recovered


# ---------------------------------------------------------------------------
# Tender Rapid Unpack Progress Tracker (`/tender-unpack/progress/{progress_id}`)
# ---------------------------------------------------------------------------

_UNPACK_REGISTRY: dict[tuple[str, str], dict[str, Any]] = {}


def _prune_unpack_expired(now: float) -> None:
    stale = [k for k, v in _UNPACK_REGISTRY.items() if now - float(v.get("_updated_mono", 0.0)) > _TTL_SECONDS]
    for k in stale:
        _UNPACK_REGISTRY.pop(k, None)


class TenderUnpackProgress:
    """Live server-side stage & OCR/LLM progress tracker for Tender Rapid Unpack runs."""

    def __init__(
        self,
        owner_user_id: str,
        progress_id: str | None,
        *,
        file_count: int = 1,
        run_ocr: bool = True,
    ) -> None:
        self.owner_user_id = owner_user_id
        self.progress_id = progress_id.strip() if is_valid_progress_id(progress_id) else ""
        self._started_mono = time.monotonic()
        self._key = (owner_user_id, self.progress_id) if self.progress_id else None
        if self._key is None:
            return

        steps = [
            {
                "key": "ingest",
                "label": "校验与归档招标文件包",
                "status": "running",
                "detail": f"共 {file_count} 份文件，正在校验格式完整性…",
            },
            {
                "key": "parse",
                "label": "提取全文与扫描页识图",
                "status": "pending",
                "detail": "含内网 GPU OCR 扫描页识别" if run_ocr else "仅解析原生文本与表格",
            },
            {
                "key": "llm",
                "label": "DeepSeek 拆解红线与评分",
                "status": "pending",
                "detail": "提炼 ★ 废标项、评分分工、业绩/人员硬门槛",
            },
            {
                "key": "save",
                "label": "生成分工表与审标条件包",
                "status": "pending",
                "detail": "",
            },
        ]
        now = time.monotonic()
        with _LOCK:
            _prune_unpack_expired(now)
            _UNPACK_REGISTRY[self._key] = {
                "progress_id": self.progress_id,
                "status": "running",
                "phase": "ingest",
                "percent": 6,
                "label": f"正在校验招标文件包（共 {file_count} 份）…",
                "detail": "读取并验证文件完整性",
                "steps": steps,
                "error": None,
                "_started_mono": self._started_mono,
                "_updated_mono": now,
            }

    def _mutate(self, fn) -> None:
        if self._key is None:
            return
        with _LOCK:
            rec = _UNPACK_REGISTRY.get(self._key)
            if rec is None:
                return
            fn(rec)
            rec["_updated_mono"] = time.monotonic()

    @staticmethod
    def _set_step(rec: dict[str, Any], key: str, status: str, detail: str | None = None) -> None:
        for st in rec["steps"]:
            if st["key"] == key:
                st["status"] = status
                if detail is not None:
                    st["detail"] = detail
                break

    def start_step(self, step_key: str, *, label: str, detail: str = "", percent: int | None = None) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["phase"] = step_key
            rec["label"] = label
            if detail:
                rec["detail"] = detail
            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))
            self._set_step(rec, step_key, "running", detail or None)

        self._mutate(_apply)

    def update_step(self, step_key: str, *, label: str = "", detail: str = "", percent: int | None = None) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            if label:
                rec["label"] = label
            if detail:
                rec["detail"] = detail
            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))
            self._set_step(rec, step_key, "running", detail or None)

        self._mutate(_apply)

    def finish_step(self, step_key: str, *, detail: str = "", status: str = "done", percent: int | None = None) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            self._set_step(rec, step_key, status, detail or None)
            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), min(99, int(percent)))

        self._mutate(_apply)

    def complete(self, detail: str = "速拆结果与分工表已就绪") -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["status"] = "completed"
            rec["phase"] = "completed"
            rec["percent"] = 100
            rec["label"] = "招标文件速拆已完成"
            rec["detail"] = detail
            self._set_step(rec, "save", "done", detail)

        self._mutate(_apply)

    def fail(self, error_message: str) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            rec["status"] = "failed"
            rec["phase"] = "failed"
            rec["error"] = error_message[:300]
            rec["label"] = "招标拆解已中止"
            rec["detail"] = error_message[:200]

        self._mutate(_apply)


def get_tender_unpack_progress(owner_user_id: str, progress_id: str) -> dict[str, Any] | None:
    if not is_valid_progress_id(progress_id):
        return None
    now = time.monotonic()
    with _LOCK:
        _prune_unpack_expired(now)
        rec = _UNPACK_REGISTRY.get((owner_user_id, progress_id.strip()))
        if rec is None:
            return None
        snap = copy.deepcopy({k: v for k, v in rec.items() if not k.startswith("_")})
        snap["elapsed_ms"] = int(max(0.0, (now - float(rec["_started_mono"])) * 1000))
        return snap
