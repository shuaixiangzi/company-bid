"""Bind the shared business Executor to PostgreSQL-fenced platform runs."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import re
from threading import Lock
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document

from ..chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from ..material_deepseek_ocr import engine_fingerprint
from ..observability import utc_now
from ..ocr import DEEPSEEK_OCR_VERSION, renderer_version
from ..pipeline import DEFAULT_STRUCTURED_OUTPUT_TOKENS, _version, build_executor
from ..project_review import review_form, submit_answers
from ..provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ProviderFailure
from ..runtime import CheckpointInvalidError, ConfigurationChangedError, Executor, NodeSpec
from ..storage import ArtifactIntegrityError, LocalStore, digest
from .db import Claim, Conflict, Database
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


def _bounded_concurrency(env_name: str, default: int, *, maximum: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid concurrency setting for {env_name}.") from exc
    if not 1 <= value <= maximum:
        raise ValueError(f"Concurrency setting {env_name} must be between 1 and {maximum}.")
    return value


def _automatic_config(backend, *, pause_before_writing, recordings) -> dict:
    from .quotas import RunBudget

    provider = {"endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": DEEPSEEK_DIRECT_MODEL,
                "auth_env": "COMPANY_BID_DEEPSEEK_API_KEY", "max_attempts": 1, "max_run_calls": 200,
                "max_run_usd": 100.0, "max_input_chars": 80000,
                "max_output_tokens": 16000, "timeout_seconds": 180,
                "thinking_mode": "enabled", "reasoning_effort": "low"}
    ocr = _official_ocr_options()
    window_concurrency = _bounded_concurrency("COMPANY_BID_PLATFORM_WINDOW_CONCURRENCY", 6, maximum=8)
    writing_concurrency = _bounded_concurrency("COMPANY_BID_PLATFORM_WRITING_CONCURRENCY", 6, maximum=8)
    audit_concurrency = _bounded_concurrency("COMPANY_BID_PLATFORM_AUDIT_CONCURRENCY", 4, maximum=5)
    recall_concurrency = _bounded_concurrency("COMPANY_BID_PLATFORM_RECALL_CONCURRENCY", 6, maximum=8)
    # Keep the structured and material recall requests independent of the writing allowance.
    return {"pipeline": "automatic", "run_purpose": DEFAULT_AUTOMATIC_CHAIN, "debug_capture": True,
            PLATFORM_BACKEND: backend, PRE_WRITING: pause_before_writing,
            "platform_budget": RunBudget.from_environment().as_dict(),
            "provider": {**provider, "mode": "chat_completions"},
            "structured_provider": {**provider, "mode": "chat_completions",
                                    "max_output_tokens": DEFAULT_STRUCTURED_OUTPUT_TOKENS, "timeout_seconds": 150},
            "ocr": {**ocr, "expected_renderer_version": renderer_version(),
                    **({"stop_on_new_call_failure": True}
                       if backend == "deepseek" and os.environ.get("COMPANY_BID_PLATFORM_STOP_ON_NEW_OCR_FAILURE") == "1"
                       else {})},
            "reading": {"ocr_version": DEEPSEEK_OCR_VERSION},
            "extraction": {"window_concurrency": window_concurrency},
            "writing": {"unit_concurrency": writing_concurrency},
            "planning": {"audit_concurrency": audit_concurrency,
                         "semantic_material_recall": {"enabled": True, "read_selected_originals": True,
                                                      "max_queries": 24, "query_concurrency": recall_concurrency,
                                                      "defer_excess_queries": True,
                                                      "provider": {**provider, "max_output_tokens": 8000, "timeout_seconds": 150},
                                                      "original_ocr": ocr}},
            **({"platform_offline_version": OFFLINE_TRANSPORT_VERSION, "platform_ocr_recordings": recordings}
               if backend == "offline" else {})}


class _PlatformClaimStore(FencedStore):
    def __init__(self, root, db, claim, guard):
        super().__init__(root, db, claim, guard)
        self._model_response_lock = Lock()
        self._model_response_index = None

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

    def replay_form_mapping(self, ctx, gateway, unit_id, payload, validate):
        from .form_mapping_replay import replay_form_mapping

        self.guard.check()
        calls = self.db.form_mapping_calls(self.claim, unit_id)
        return replay_form_mapping(ctx, gateway, unit_id, payload, validate, calls)

    def replay_model_response(self, ctx, config, unit_id, task_type, prompt_version, payload, validate):
        from .model_response_reuse import ModelResponseIndex, REPLAY_NODES, is_real_generation

        if ctx.node_key not in REPLAY_NODES or not is_real_generation(ctx.execution_config):
            return None
        self.guard.check()
        with self._model_response_lock:
            if self._model_response_index is None:
                self._model_response_index = ModelResponseIndex(self, ctx.execution_config)
            index = self._model_response_index
        return index.revalidate(ctx, config, unit_id, task_type, prompt_version, payload, validate)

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
                 ocr_recordings: dict | None = None,
                 compatible_manifests: dict | list[dict] | None = None,
                 release_package: dict | None = None,
                 field_review_receipt: dict | None = None):
        self.db = db
        self.store = LocalStore(root)
        self.nodes = tuple(simulation_nodes() if nodes is None else nodes)
        self.config = deepcopy(M2_CONFIG if execution_config is None else execution_config)
        self.backend = backend or "offline"
        if self.backend not in {"offline", "deepseek"}:
            raise ValueError("Invalid platform generation backend.")
        self.release_package = deepcopy(release_package)
        self.field_review_receipt = deepcopy(field_review_receipt)
        self.ocr_recordings = deepcopy(validate_recordings(ocr_recordings if ocr_recordings is not None else {}))
        pairs = [compatible_manifests] if isinstance(compatible_manifests, dict) else compatible_manifests
        if pairs is None:
            pairs = []
        if not isinstance(pairs, list) or len(pairs) > 8:
            raise ValueError("Invalid equivalent checkpoint manifests.")
        for pair in pairs:
            if (not isinstance(pair, dict) or pair.keys() != {"previous", "current"}
                    or any(not isinstance(manifest, list) or not manifest
                           or any(not isinstance(node, dict) or node.keys() != {"key", "version", "config_keys"}
                                  or not isinstance(node["version"], str)
                                  or re.fullmatch(r"[0-9a-f]{64}", node["version"]) is None
                                  for node in manifest) for manifest in pair.values())
                    or [{k: v for k, v in node.items() if k != "version"} for node in pair["previous"]]
                    != [{k: v for k, v in node.items() if k != "version"} for node in pair["current"]]):
                raise ValueError("Invalid equivalent checkpoint manifests.")
        self.compatible_manifests = deepcopy(pairs)

    @classmethod
    def from_environment(cls, db: Database, root: Path) -> Engine:
        recordings = None
        if path := os.environ.get("COMPANY_BID_PLATFORM_OCR_RECORDINGS"):
            with Path(path).open("rb") as source:
                raw = source.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("Offline OCR recordings are too large.")
            recordings = json.loads(raw)
        compatible = None
        if path := os.environ.get("COMPANY_BID_PLATFORM_CHECKPOINT_COMPATIBILITY"):
            with Path(path).open("rb") as source:
                raw = source.read(16385)
            if len(raw) > 16384:
                raise ValueError("Checkpoint compatibility configuration is too large.")
            compatible = json.loads(raw)
            if compatible is None:
                raise ValueError("Checkpoint compatibility configuration is empty.")
        release = None
        if path := os.environ.get("COMPANY_BID_PLATFORM_RELEASE_PACKAGE"):
            from ..release_reissue import load_package
            release = load_package(Path(path))
        receipt = None
        if path := os.environ.get("COMPANY_BID_PLATFORM_FIELD_REVIEW"):
            from ..material_field_review import validate
            raw = Path(path).read_bytes()
            if len(raw) > 1024 * 1024:
                raise ValueError("Field review receipt is too large.")
            receipt = json.loads(raw)
            validate(receipt)  # fail before a run is admitted; the raw record is what the renderer consumes
        return cls(db, root, backend=os.environ.get("COMPANY_BID_PLATFORM_BACKEND"),
                   ocr_recordings=recordings, compatible_manifests=compatible,
                   release_package=release, field_review_receipt=receipt)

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

    def _executor(self, store: LocalStore, config: dict, *, execute=False, frozen_manifest=None) -> Executor:
        if config.get("pipeline") == "semi_finished_agent":
            from .semi_finished_runner import run_semi_finished, runner_fingerprint

            if config[PLATFORM_BACKEND] == "deepseek" and self.backend != "deepseek":
                raise Conflict("The official SDK backend is disabled on this host.")
            executor = Executor(store.root, [NodeSpec("SEMI_FINISHED", runner_fingerprint(), run_semi_finished)], config)
        elif config.get("pipeline") != "automatic":
            executor = Executor(store.root, self.nodes, config)
        else:
            executor = build_executor(store.root, config)
            store.supports_budgeted_project_review = True
            from .tender_embedded_intake import add_embedded_intake

            add_embedded_intake(executor, _version)
            if execute:
                self.bind_transports(store, config)
            if config.get(PLATFORM_BACKEND) == "deepseek":
                draft = executor.nodes[4]
                executor.nodes[4] = replace(draft, version=digest([
                    draft.version, _version("platform/model_response_reuse.py", "platform/writing_reuse_scope.py"),
                ]))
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
            current_manifest = executor._manifest() if frozen_manifest is not None and self.compatible_manifests else None
            if current_manifest is not None and any(
                frozen_manifest == pair["previous"] and current_manifest == pair["current"]
                for pair in self.compatible_manifests
            ):
                # Only an explicitly audited code-only change may retain the
                # original producer identities. Inputs and checkpoints still
                # pass the Executor's normal hash and manifest checks.
                executor.nodes = [replace(spec, version=prior["version"])
                                  for spec, prior in zip(executor.nodes, frozen_manifest, strict=True)]
        executor.store = store
        return executor

    def stage_new(self, initial_input: dict, *, fixture=False, pause_before_writing=False,
                  model_response_origin=None, tender_embedded_max_bytes=None, pipeline="automatic", backend=None,
                  tender_ocr_recovery=None, tender_ocr_page_overrides=None, tender_ocr_parent_run_id=None,
                  allow_protected_pricing_detail: bool = False, write_scope: str = "business_only") -> StagedRun:
        if write_scope not in {"business_only", "business_plus_tech_l1"}:
            raise Conflict("不支持的编写范围。")
        if pipeline != "semi_finished_agent" and write_scope != "business_only":
            raise Conflict("编写范围选择仅供半成品写标使用。")
        store = StagingStore(self.store.root, self.db)
        if tender_ocr_recovery is not None and (fixture or pipeline != "semi_finished_agent" or (backend or self.backend) != "deepseek"):
            raise Conflict("OCR recovery requires a formal semi-finished run.")
        if (tender_ocr_page_overrides is not None or tender_ocr_parent_run_id is not None) and (
                fixture or pipeline != "semi_finished_agent" or (backend or self.backend) != "deepseek"):
            raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
        if pipeline == "semi_finished_agent":
            from .quotas import RunBudget
            from .semi_finished_runner import _sdk_cost_ceiling_usd
            from .tender_ocr import MAX_PAID_PAGES, OCR_CAP, ocr_configuration

            selected = backend or self.backend
            limit = RunBudget.from_environment()
            sdk_cap = _sdk_cost_ceiling_usd(write_scope)
            budget = RunBudget(max_model_calls=limit.max_model_calls if selected == "deepseek" else 0,
                               max_ocr_pages=min(limit.max_ocr_pages, MAX_PAID_PAGES) if selected == "deepseek" else 0,
                               max_estimated_usd=min(limit.max_estimated_usd, sdk_cap + OCR_CAP)
                               if selected == "deepseek" else Decimal(0),
                               max_execution_seconds=limit.max_execution_seconds if selected == "deepseek"
                               else min(900, limit.max_execution_seconds))
            config = {"pipeline": pipeline, PLATFORM_BACKEND: selected, "platform_budget": budget.as_dict()}
            if allow_protected_pricing_detail:
                config["allow_protected_pricing_detail"] = True
            if write_scope != "business_only":
                config["write_scope"] = write_scope
            if selected == "deepseek":
                if self.backend != "deepseek":
                    raise Conflict("The official SDK backend is disabled on this host.")
                from .semi_finished_runner import sdk_configuration

                try:
                    config["semi_finished_sdk"] = sdk_configuration()
                    config["semi_finished_ocr"] = ocr_configuration()
                except ProviderFailure as exc:
                    raise Conflict("The official SDK is unavailable on this host.") from exc
                origin_runs = set()
                if tender_ocr_recovery is not None:
                    from .tender_ocr_recovery import CONFIG_KEY, freeze_origin, recovery_run_ids

                    recovery = freeze_origin(tender_ocr_recovery, initial_input)
                    config[CONFIG_KEY] = recovery
                    origin_runs.update(recovery_run_ids(recovery))
                if tender_ocr_page_overrides is not None:
                    from .tender_ocr_overrides import CONFIG_KEY as OVERRIDES_KEY, freeze_overrides

                    overrides = freeze_overrides(tender_ocr_page_overrides, initial_input)
                    config[OVERRIDES_KEY] = overrides
                    origin_runs.update(entry["origin_run_id"] for entry in overrides)
                if tender_ocr_parent_run_id is not None and (
                        not isinstance(tender_ocr_parent_run_id, str) or tender_ocr_parent_run_id not in origin_runs):
                    raise ProviderFailure("SEMI_FINISHED_TENDER_OCR_OVERRIDE_INVALID")
        elif fixture:
            config = self.config
        else:
            from .tender_embedded_intake import CONFIG_KEY, ORIGINS_KEY

            sources = {source['sha256'] for source in initial_input['manifest']['sources']}
            origins = initial_input.get(ORIGINS_KEY, [])
            sources.update(origin["sha256"] for origin in origins)
            recordings = {sha: entries for sha, entries in self.ocr_recordings.items() if sha in sources}
            config = _automatic_config(self.backend, pause_before_writing=pause_before_writing, recordings=recordings)
            if origins:
                if tender_embedded_max_bytes is None:
                    raise ProviderFailure("TENDER_EMBEDDED_LIMIT_INVALID")
                config[CONFIG_KEY] = tender_embedded_max_bytes
        if model_response_origin is not None:
            from .model_response_reuse import CONFIG_KEY, ORIGIN_SNAPSHOT_KEY, POLICY_KEY, VERSION, check_selected_source
            check_selected_source(store, model_response_origin, config, initial_input)
            config[CONFIG_KEY] = model_response_origin["run_id"]
            config[ORIGIN_SNAPSHOT_KEY] = model_response_origin["state_ref"]["sha256"]
            config[POLICY_KEY] = VERSION
        run_id = self._executor(store, config).create_run(initial_input)
        if tender_ocr_parent_run_id is not None:
            # A new first-node execution, with no completed prefix or costs copied
            # into the child. Queue admission checks the project and parent revision.
            child = store.read_state(run_id)
            child.update(parent_run_id=tender_ocr_parent_run_id, fork_from_node="SEMI_FINISHED",
                         fork_reason="tender_ocr_policy_recovery" if tender_ocr_recovery is not None else "tender_ocr_page_override")
            store.write_state(child)
        return store.publish(run_id)

    def _for_parent(self, parent_run_id):
        store = StagingStore(self.store.root, self.db, parent_run_id=parent_run_id)
        state = store.read_state(parent_run_id)
        return self._executor(store, state["execution_config"], frozen_manifest=state["node_manifest"]), store

    def stage_fork(self, parent_run_id: str, from_node: str, *, fresh_budget=False) -> StagedRun:
        executor, store = self._for_parent(parent_run_id)
        config = executor.execution_config
        if config.get("pipeline") == "semi_finished_agent":
            raise Conflict("N0–N6 reruns are unavailable for this pipeline.")
        if from_node == "N6" and config.get("pipeline") == "automatic":
            from .quotas import RunBudget

            parent = store.read_state(parent_run_id)
            budget = replace(RunBudget.from_dict(config["platform_budget"]),
                             max_model_calls=0, max_ocr_pages=0, max_estimated_usd=Decimal("0"))
            if self.release_package is not None:
                return self._admit_release_reissue(store, parent, config, budget)
            executor = self._render_reissue_executor(store, config, parent["node_manifest"])
            child_id = executor.fork(parent_run_id, from_node, execution_config={**config, "platform_budget": budget.as_dict()})
            child = store.read_state(child_id)
            child["fork_reason"] = "render_reissue"
            store.write_state(child)
            return store.publish(child_id)
        if fresh_budget and config.get("pipeline") == "automatic":
            from .quotas import RunBudget

            config = {**config, "platform_budget": RunBudget.from_environment().as_dict()}
        return store.publish(executor.fork(parent_run_id, from_node, execution_config=config))

    def _admit_release_reissue(self, store, parent, config, budget) -> StagedRun:
        """Admit an N6-only child through the authenticated release package."""
        from ..release_reissue import record_for_child, verify_package
        from ..material_field_review import validate as validate_field_review

        natural = self._executor(store, config)._manifest()
        verified = verify_package(store, self.release_package, natural)
        if verified["parent_run"] != parent["run_id"]:
            raise ConfigurationChangedError("The release package names a different parent run.")
        child_config = {**config, "platform_budget": budget.as_dict()}
        child_config.pop("release_reissue", None)
        receipt = None
        if self.field_review_receipt is not None:
            validate_field_review(self.field_review_receipt)
            receipt = self.field_review_receipt
            child_config["material_field_review"] = [*child_config.get("material_field_review", ()), receipt]
        record = record_for_child(verified, field_review_sha256=(digest(receipt) if receipt else None))
        child_config["release_reissue"] = record
        executor = self._executor(store, child_config)
        executor.apply_inherited_prefix(verified["inherited_prefix"])
        child_id = executor.fork(parent["run_id"], "N6", execution_config=child_config,
                                 prefix_manifest=parent["node_manifest"])
        child = store.read_state(child_id)
        child["fork_reason"] = "release_reissue"
        child["release_reissue"] = record
        store.write_state(child)
        return store.publish(child_id)

    def _release_reissue_executor(self, store, config, execute=False):
        from ..release_reissue import inherited_prefix_from_state

        executor = self._executor(store, config, execute=execute)
        prefix = inherited_prefix_from_state({"fork_reason": "release_reissue",
                                              "release_reissue": config.get("release_reissue")})
        if not prefix:
            raise ConfigurationChangedError("The release reissue child has no inherited prefix.")
        executor.apply_inherited_prefix(prefix)
        return executor

    def _render_reissue_executor(self, store, config, frozen_manifest, *, execute=False):
        executor = self._executor(store, config, execute=execute)
        current = executor._manifest()
        frozen_prefix, current_prefix = frozen_manifest[:-1], current[:-1]
        if frozen_prefix != current_prefix and not any(
            frozen_prefix == pair["previous"][:-1] and current_prefix == pair["current"][:-1]
            for pair in self.compatible_manifests
        ):
            raise ConfigurationChangedError("The render reissue cannot reuse the preparation checkpoint versions.")
        # Preserve reused producer identities and stamp the new render with the current renderer.
        executor.nodes[:-1] = [replace(spec, version=prior["version"])
                               for spec, prior in zip(executor.nodes[:-1], frozen_prefix, strict=True)]
        return executor

    def stage_execution_recovery(self, parent_run_id: str) -> StagedRun:
        """Finish after a time cutoff using the exact completed writing units."""
        from .quotas import RunBudget

        executor, store = self._for_parent(parent_run_id)
        parent = store.read_state(parent_run_id)
        cursor = parent["cursor"]
        config = executor.execution_config
        if config.get("pipeline") != "automatic" or not 4 <= cursor <= 6:
            raise Conflict("The time limit stopped this run before deterministic completion was available.")
        record = parent["nodes"][cursor]
        complete = {key: unit for key, unit in record["units"].items() if unit["status"] == "succeeded"}
        executor._check_config(parent)
        executor._validate(parent)
        if record["key"] == "N4":
            planned = executor._checkpoint_data(parent["nodes"][3])["prepared"]["sections"]
            required = {section["section_id"] for section in planned}
            required.update(task["unit_id"] for section in planned for task in section.get("writing_tasks", []))
            if not required <= complete.keys():
                raise Conflict("The run has unfinished writing units and cannot continue without new provider requests.")
        budget = replace(RunBudget.from_dict(config["platform_budget"]),
                         max_model_calls=0, max_ocr_pages=0, max_estimated_usd=Decimal("0"))
        child_id = executor.fork(parent_run_id, record["key"], execution_config={**config, "platform_budget": budget.as_dict()})
        child = store.read_state(child_id)
        child["fork_reason"] = "execution_budget_recovery"
        for unit_id, original in complete.items():
            unit = deepcopy(original)
            unit["reused_from_run_id"] = parent_run_id
            unit["reused_from_artifact_id"] = original["output_ref"]["artifact_id"]
            for kind, role in (("input_ref", "unit-input.json"), ("output_ref", "unit-checkpoint.json")):
                source = original[kind]
                unit[kind] = store.put_bytes(child_id, role, store.read_bytes(source), source["media_type"])
            child["nodes"][cursor]["units"][unit_id] = unit
        store.write_state(child)
        return store.publish(child_id)

    def stage_repair(self, parent_run_id: str) -> StagedRun:
        executor, store = self._for_parent(parent_run_id)
        return store.publish(executor.repair(parent_run_id))

    def stage_republish(
        self,
        parent_run_id: str,
        *,
        allow_degraded: bool = True,
        confirmation_snapshot: dict | None = None,
        revision_mode: str = "fast",
    ) -> StagedRun:
        """Stage a child run from a saved semi-finished draft (zero-cost sync, bounded AI revision, or AI continuation)."""
        from .quotas import RunBudget
        from .semi_finished_revise import (
            CONTINUE_MAX_ESTIMATED_USD,
            CONTINUE_MAX_EXECUTION_SECONDS,
            CONTINUE_MAX_MODEL_CALLS,
            REVISE_MAX_ESTIMATED_USD,
            REVISE_MAX_EXECUTION_SECONDS,
            REVISE_MAX_MODEL_CALLS,
        )
        from .semi_finished_runner import locate_republishable_draft, sdk_configuration

        if revision_mode not in {"fast", "ai_revise", "ai_continue"}:
            raise Conflict("不支持的修订模式。")
        store = StagingStore(self.store.root, self.db, parent_run_id=parent_run_id)
        parent = store.read_state(parent_run_id)
        config = dict(parent.get("execution_config") or {})
        if config.get("pipeline") != "semi_finished_agent":
            raise Conflict("仅半成品写标任务支持基于草稿重发或修订。")
        if parent.get("status") not in {"failed", "cancelled", "succeeded"}:
            raise Conflict("请等待当前任务结束后再基于草稿重发或修订。")
        draft_info = locate_republishable_draft(self.store.root, parent)
        if draft_info is None:
            raise Conflict("未找到可恢复的历史草稿（draft.sqlite），无法重发。")
        initial_ref = parent.get("initial_input_ref")
        if not initial_ref:
            raise Conflict("历史任务缺少初始输入绑定，无法重发。")
        initial = store.read_json(initial_ref)
        if digest(initial) != parent.get("initial_input_hash"):
            raise Conflict("历史任务初始输入校验不一致，无法重发。")

        config.pop("semi_finished_republish", None)
        config.pop("semi_finished_revise", None)
        config.pop("semi_finished_continue", None)
        parent_backend = config.get("platform_model_backend", "offline")
        use_ai_revise = (
            revision_mode == "ai_revise"
            and confirmation_snapshot is not None
            and parent_backend == "deepseek"
        )
        use_ai_continue = (
            revision_mode == "ai_continue"
            and parent_backend == "deepseek"
        )
        common_payload = {
            "parent_run_id": parent_run_id,
            "parent_work_id": draft_info["work_id"],
            "allow_degraded": bool(allow_degraded),
            **({"project_title": draft_info["project_title"]} if draft_info.get("project_title") else {}),
            **({"confirmation_snapshot": confirmation_snapshot} if confirmation_snapshot is not None else {}),
        }
        def _child_sdk_config():
            try:
                return sdk_configuration()
            except ProviderFailure:
                if config.get("semi_finished_sdk"):
                    return config["semi_finished_sdk"]
                raise

        if use_ai_revise:
            env_budget = RunBudget.from_environment()
            revise_budget = replace(
                env_budget,
                max_model_calls=min(env_budget.max_model_calls, REVISE_MAX_MODEL_CALLS),
                max_ocr_pages=0,
                max_estimated_usd=min(env_budget.max_estimated_usd, Decimal(REVISE_MAX_ESTIMATED_USD)),
                max_execution_seconds=min(env_budget.max_execution_seconds, REVISE_MAX_EXECUTION_SECONDS),
            )
            child_config = {
                **config,
                "platform_budget": revise_budget.as_dict(),
                "semi_finished_sdk": _child_sdk_config(),
                "semi_finished_revise": common_payload,
            }
            fork_reason = "semi_finished_revise"
        elif use_ai_continue:
            env_budget = RunBudget.from_environment()
            cont_budget = replace(
                env_budget,
                max_model_calls=min(env_budget.max_model_calls, CONTINUE_MAX_MODEL_CALLS),
                max_ocr_pages=0,
                max_estimated_usd=min(env_budget.max_estimated_usd, Decimal(CONTINUE_MAX_ESTIMATED_USD)),
                max_execution_seconds=min(env_budget.max_execution_seconds, CONTINUE_MAX_EXECUTION_SECONDS),
            )
            child_config = {
                **config,
                "platform_budget": cont_budget.as_dict(),
                "semi_finished_sdk": _child_sdk_config(),
                "semi_finished_continue": common_payload,
            }
            fork_reason = "semi_finished_continue"
        else:
            base_budget = RunBudget.from_dict(config["platform_budget"]) if "platform_budget" in config else RunBudget()
            zero_budget = replace(base_budget, max_model_calls=0, max_ocr_pages=0, max_estimated_usd=Decimal("0"))
            child_config = {
                **config,
                "platform_budget": zero_budget.as_dict(),
                "semi_finished_republish": common_payload,
            }
            fork_reason = "semi_finished_republish"
        run_id = self._executor(store, child_config).create_run(initial)
        child = store.read_state(run_id)
        child.update(parent_run_id=parent_run_id, fork_from_node="SEMI_FINISHED",
                     fork_reason=fork_reason)
        store.write_state(child)
        return store.publish(run_id)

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
        state = store.read_state(claim.run_id)
        if state.get("fork_reason") == "release_reissue":
            record = state.get("release_reissue") or {}
            if record.get("parent_run") != state.get("parent_run_id"):
                raise ConfigurationChangedError("The claimed child's release record names another parent.")
            return self._release_reissue_executor(store, state["execution_config"], execute=True), store
        if state.get("fork_reason") == "render_reissue":
            return self._render_reissue_executor(store, state["execution_config"], state["node_manifest"], execute=True), store
        return self._executor(store, state["execution_config"], execute=True, frozen_manifest=state["node_manifest"]), store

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
