"""Build Worker runs with the shared Executor and offline M2 node fixtures."""

from __future__ import annotations

from copy import deepcopy
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document

from ..observability import utc_now
from ..runtime import CheckpointInvalidError, Executor, NodeSpec
from ..storage import LocalStore, digest
from .db import Claim, Database
from .store import DOCX_MEDIA_TYPE, FencedStore, LeaseGuard, StagedRun, StagingStore


M2_CONFIG = {"mode": "m2_deterministic_fixture", "debug_capture": True}
M2_RESULT_LABELS = {
    "bid_docx": ("bid.docx", "M2 模拟投标文件"),
    "issues_docx": ("issues.docx", "M2 模拟待补清单"),
    "review_appendix_docx": ("review_appendix.docx", "M2 模拟办理与诊断附录"),
}


def _fixture_docx(title: str, fixture_hash: str) -> bytes:
    document = Document()
    document.add_heading(title, 0)
    document.add_paragraph("此文件用于运行底座验收。")
    document.add_paragraph("测试输入 SHA-256 " + fixture_hash)
    raw = BytesIO()
    document.save(raw)

    # ZIP member mtimes reflect wall time even when the document is identical.
    # Keep timestamps deterministic so checkpoint and replay tests compare bytes.
    stable = BytesIO()
    with ZipFile(raw) as saved, ZipFile(stable, "w") as result:
        for name in saved.namelist():
            result.writestr(ZipInfo(name), saved.read(name), compress_type=ZIP_DEFLATED)
    return stable.getvalue()


def _intake(ctx, initial: dict) -> dict:
    return {"fixture_hash": digest(initial), "steps": [ctx.node_key]}


def _advance(ctx, data: dict) -> dict:
    return {**data, "steps": [*data["steps"], ctx.node_key]}


def _checkpoint_units(ctx, data: dict) -> dict:
    units = []
    for index in range(1, 3):
        unit_input = {"fixture_hash": data["fixture_hash"], "index": index}
        units.append(ctx.run_unit(f"fixture-{index}", unit_input, unit_input.copy))
    return {**_advance(ctx, data), "units": units}


def _render(ctx, data: dict) -> dict:
    files = {
        role: ctx.store_bytes(filename, _fixture_docx(title, data["fixture_hash"]), DOCX_MEDIA_TYPE)
        for role, (filename, title) in M2_RESULT_LABELS.items()
    }
    return {**_advance(ctx, data), "files": files}


def simulation_nodes() -> list[NodeSpec]:
    handlers = [_intake, _advance, _checkpoint_units, _advance, _advance, _advance, _render]
    return [NodeSpec(f"N{index}", "m2.fixture.v1", handler) for index, handler in enumerate(handlers)]


class Engine:
    def __init__(self, db: Database, root: Path, *, nodes: list[NodeSpec] | None = None,
                 execution_config: dict | None = None):
        self.db = db
        self.store = LocalStore(root)
        self.nodes = tuple(simulation_nodes() if nodes is None else nodes)
        self.config = deepcopy(M2_CONFIG if execution_config is None else execution_config)

    def _executor(self, store: LocalStore) -> Executor:
        executor = Executor(store.root, self.nodes, self.config)
        executor.store = store
        return executor

    def stage_new(self, initial_input: dict) -> StagedRun:
        store = StagingStore(self.store.root, self.db)
        return store.publish(self._executor(store).create_run(initial_input))

    def stage_fork(self, parent_run_id: str, from_node: str) -> StagedRun:
        store = StagingStore(self.store.root, self.db, parent_run_id=parent_run_id)
        return store.publish(self._executor(store).fork(parent_run_id, from_node))

    def stage_repair(self, parent_run_id: str) -> StagedRun:
        store = StagingStore(self.store.root, self.db, parent_run_id=parent_run_id)
        return store.publish(self._executor(store).repair(parent_run_id))

    def for_claim(self, claim: Claim, guard: LeaseGuard) -> tuple[Executor, FencedStore]:
        store = FencedStore(self.store.root, self.db, claim, guard)
        return self._executor(store), store

    @staticmethod
    def execute_claim(executor: Executor, store: FencedStore) -> dict:
        claim = store.claim
        state = store.read_state(claim.run_id)
        cursor = state["cursor"]
        if cursor == len(state["nodes"]):
            status = "succeeded"
        elif cursor and claim.pause_after == state["nodes"][cursor - 1]["key"]:
            status = "paused_debug"
        else:
            return executor.execute(claim.run_id, claim.pause_after)

        # Recover a durable terminal checkpoint whose lease was lost before
        # the pause or result-manifest transaction had committed.
        executor._check_config(state)
        try:
            executor._validate(state)
        except CheckpointInvalidError as exc:
            state.update(status="failed", error_code=exc.code, checkpoint_invalid_at=exc.node_key)
            executor._save(state)
            raise
        for attempt in state["execution_attempts"]:
            if attempt["status"] == "running":
                attempt.update(status="interrupted", ended_at=utc_now(), error_code="PROCESS_INTERRUPTED",
                               trace_status="partial")
        state.update(status=status, error_code=None)
        executor._save(state)
        return state
