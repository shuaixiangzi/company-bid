"""Bind the shared business Executor to PostgreSQL-fenced platform runs."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document

from ..chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from ..material_deepseek_ocr import engine_fingerprint
from ..observability import utc_now
from ..ocr import DEEPSEEK_OCR_VERSION, renderer_version
from ..pipeline import build_executor
from ..project_review import review_form, submit_answers
from ..provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from ..runtime import CheckpointInvalidError, Executor, NodeSpec
from ..storage import ArtifactIntegrityError, LocalStore, digest
from .db import Claim, Database
from .offline import OFFLINE_TRANSPORT_VERSION, model_transport, ocr_transport, validate_recordings
from .store import DOCX_MEDIA_TYPE, FencedStore, LeaseGuard, StagedRun, StagingStore


M2_CONFIG = {"mode": "m2_deterministic_fixture", "debug_capture": True}
PLATFORM_BACKEND = "platform_model_backend"
PRE_WRITING = "platform_pre_writing"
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


def _official_ocr_options() -> dict:
    options = {"engine": "deepseek_ocr", "max_run_calls": 200, "max_run_usd": "100",
               "reserve_usd_per_page": "0.0015", "timeout_seconds": 90}
    return {**options, "expected_engine_fingerprint": engine_fingerprint(options)}


def _automatic_config(backend, *, pause_before_writing, recordings) -> dict:
    from .quotas import RunBudget

    provider = {"endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": DEEPSEEK_DIRECT_MODEL,
                "auth_env": "COMPANY_BID_DEEPSEEK_API_KEY", "max_attempts": 1, "max_run_calls": 200,
                "max_run_usd": 100.0, "thinking_mode": "enabled", "reasoning_effort": "low"}
    ocr = _official_ocr_options()
    return {"pipeline": "automatic", "run_purpose": DEFAULT_AUTOMATIC_CHAIN, "debug_capture": True,
            PLATFORM_BACKEND: backend, PRE_WRITING: pause_before_writing,
            "platform_budget": RunBudget.from_environment().as_dict(),
            "provider": {**provider, "mode": "chat_completions"},
            "ocr": {**ocr, "expected_renderer_version": renderer_version(),
                    **({"stop_on_new_call_failure": True}
                       if backend == "deepseek" and os.environ.get("COMPANY_BID_PLATFORM_STOP_ON_NEW_OCR_FAILURE") == "1"
                       else {})},
            "reading": {"ocr_version": DEEPSEEK_OCR_VERSION},
            "planning": {"semantic_material_recall": {"enabled": True, "read_selected_originals": True,
                                                        "max_queries": 24, "defer_excess_queries": True,
                                                        "provider": provider, "original_ocr": ocr}},
            **({"platform_offline_version": OFFLINE_TRANSPORT_VERSION, "platform_ocr_recordings": recordings}
               if backend == "offline" else {})}


class _PlatformClaimStore(FencedStore):
    def read_state(self, run_id: str) -> dict:
        current = super().read_state(self.claim.run_id)
        visited = {self.claim.run_id}
        while current["run_id"] != run_id:
            parent = current.get("parent_run_id")
            if parent is None or parent in visited:
                raise ArtifactIntegrityError("Executor checkpoint does not belong to the claimed run lineage.")
            current = self._load_snapshot(parent, self.db.state_ref(parent))
            visited.add(parent)
        return current

    def read_purchase_state(self, run_id: str) -> dict:
        """Read only an internally addressed OCR purchase reservation's run."""
        self.guard.check()
        return self._load_snapshot(run_id, self.db.state_ref(run_id))

    def replay_tender_ocr(self, ctx, *, image, preparation, purpose):
        from ..tender_ocr_replay import authenticate_platform_tender_ocr

        return authenticate_platform_tender_ocr(ctx, image=image, preparation=preparation, purpose=purpose)

    def resolve(self, relative: str) -> Path:
        if relative.startswith("ocr-purchases/"):
            if getattr(self, "ocr_transport", None) is not None:
                relative = f"runs/{self.claim.run_id}/offline-{relative}"
            else:
                project_id = getattr(self.claim, "project_id", None)
                if not isinstance(project_id, str) or not re.fullmatch(r"[0-9a-f]{32}", project_id):
                    raise ArtifactIntegrityError("Invalid project identifier.", reason="invalid_ref")
                tail = relative.removeprefix("ocr-purchases/")
                relative = f"ocr-purchases/{project_id}/{tail}"
        return super().resolve(relative)


class Engine:
    def __init__(self, db: Database, root: Path, *, nodes: list[NodeSpec] | None = None,
                 execution_config: dict | None = None, backend: str | None = None,
                 ocr_recordings: dict | None = None):
        self.db = db
        self.store = LocalStore(root)
        self.nodes = tuple(simulation_nodes() if nodes is None else nodes)
        self.config = deepcopy(M2_CONFIG if execution_config is None else execution_config)
        self.backend = backend or "offline"
        if self.backend not in {"offline", "deepseek"}:
            raise ValueError("Invalid platform generation backend.")
        self.ocr_recordings = deepcopy(validate_recordings(ocr_recordings if ocr_recordings is not None else {}))

    @classmethod
    def from_environment(cls, db: Database, root: Path) -> Engine:
        recordings = None
        if path := os.environ.get("COMPANY_BID_PLATFORM_OCR_RECORDINGS"):
            with Path(path).open("rb") as source:
                raw = source.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("Offline OCR recordings are too large.")
            recordings = json.loads(raw)
        return cls(db, root, backend=os.environ.get("COMPANY_BID_PLATFORM_BACKEND"), ocr_recordings=recordings)

    @staticmethod
    def ocr_options() -> dict:
        return {**_official_ocr_options(), "expected_renderer_version": renderer_version()}

    def bind_transports(self, store, config: dict | None = None) -> None:
        backend = self.backend if config is None else config[PLATFORM_BACKEND]
        if backend not in {"offline", "deepseek"}:
            raise ProviderFailure("PLATFORM_BACKEND_INVALID")
        if backend == "deepseek" and self.backend != "deepseek":
            raise ProviderFailure("PLATFORM_NETWORK_BACKEND_DISABLED")
        if backend == "offline":
            if config is not None and config.get("platform_offline_version") != OFFLINE_TRANSPORT_VERSION:
                raise ProviderFailure("PLATFORM_OFFLINE_VERSION_CHANGED")
            recordings = self.ocr_recordings if config is None else config["platform_ocr_recordings"]
            store.model_transport = model_transport
            store.ocr_transport = partial(ocr_transport, recordings)

    def _executor(self, store: LocalStore, config: dict, *, execute=False) -> Executor:
        if config.get("pipeline") != "automatic":
            executor = Executor(store.root, self.nodes, config)
        else:
            executor = build_executor(store.root, config)
            store.supports_budgeted_project_review = True
            if execute:
                self.bind_transports(store, config)
            from .quotas import work_slot

            render = executor.nodes[-1]

            def render_with_slot(ctx, value):
                with work_slot("render", ctx=ctx):
                    return render.handler(ctx, value)

            executor.nodes[-1] = replace(render, handler=render_with_slot)
            if config.get(PLATFORM_BACKEND) == "offline":
                draft = executor.nodes[4]

                def offline_draft(ctx, value):
                    result = draft.handler(ctx, value)
                    return {**result, "generation_mode": "offline_deterministic",
                            "external_model_verified": False}

                executor.nodes[4] = replace(draft, handler=offline_draft)
        executor.store = store
        return executor

    def stage_new(self, initial_input: dict, *, fixture=False, pause_before_writing=False) -> StagedRun:
        store = StagingStore(self.store.root, self.db)
        if fixture:
            config = self.config
        else:
            sources = {source['sha256'] for source in initial_input['manifest']['sources']}
            recordings = {sha: entries for sha, entries in self.ocr_recordings.items() if sha in sources}
            config = _automatic_config(self.backend, pause_before_writing=pause_before_writing, recordings=recordings)
        return store.publish(self._executor(store, config).create_run(initial_input))

    def _for_parent(self, parent_run_id):
        store = StagingStore(self.store.root, self.db, parent_run_id=parent_run_id)
        return self._executor(store, store.read_state(parent_run_id)["execution_config"]), store

    def stage_fork(self, parent_run_id: str, from_node: str, *, fresh_budget=False) -> StagedRun:
        executor, store = self._for_parent(parent_run_id)
        config = executor.execution_config
        if fresh_budget and config.get("pipeline") == "automatic":
            from .quotas import RunBudget

            config = {**config, "platform_budget": RunBudget.from_environment().as_dict()}
        return store.publish(executor.fork(parent_run_id, from_node, execution_config=config))

    def stage_repair(self, parent_run_id: str) -> StagedRun:
        executor, store = self._for_parent(parent_run_id)
        return store.publish(executor.repair(parent_run_id))

    def pre_writing_questions(self, run_id: str) -> dict:
        executor, _ = self._for_parent(run_id)
        return review_form(executor, run_id)

    def stage_answered(self, run_id: str, *, reviewer: str, answers: dict, payment_proof=None,
                       payment_proof_sha256=None) -> StagedRun:
        executor, store = self._for_parent(run_id)
        form = review_form(executor, run_id)
        form.update(reviewed_by=reviewer, answers=answers)
        child_id, _ = submit_answers(executor, run_id, form, payment_proof, payment_proof_sha256=payment_proof_sha256)
        return store.publish(child_id)

    def for_claim(self, claim: Claim, guard: LeaseGuard) -> tuple[Executor, FencedStore]:
        store = _PlatformClaimStore(self.store.root, self.db, claim, guard)
        return self._executor(store, store.read_state(claim.run_id)["execution_config"], execute=True), store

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
