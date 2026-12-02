"""One executor for automatic N0-N6 and the retained prepared M1 fixture mode."""
from __future__ import annotations

import hashlib
import importlib.metadata
import platform
from functools import partial
from pathlib import Path

from .business_writing import (BUSINESS_FIRST, CONDITION_PREFIX, DEFERRED, business_writing_review,
                               deferred_technical_issues, paid_writing_units, writing_scope)
from .chain_purpose import (DEFAULT_AUTOMATIC_CHAIN, DIAGNOSTIC_PURPOSES, DIAGNOSTIC_REPLAY,
                            LEGACY_DIAGNOSTIC_REPLAY, historical_extraction_keys)
from .decision_trace import decisions_active, observed_handler, record_decision
from .models import (AttachmentBlock, DocumentPackage, HeadingBlock, IssueBlock, ListBlock,
                     ParagraphBlock, PreparedBid, ProposalContent, Section, TableBlock, TableSpec,
                     file_sha256)
from .provider import (DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, ChatConfig, ChatProposalProvider,
                       PreparedProposalProvider, ProviderFailure)
from .rendering import render_package
from .runtime import Executor, NodeSpec, diagnostic_artifact
from .storage import LocalStore, digest
from .writing_generation import (WritingProposal, WritingProposalProvider, tender_context_pool,
                                 tender_technical_context)


class PipelineFailure(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


DEFAULT_STRUCTURED_OUTPUT_TOKENS = 32_000
DEFAULT_WRITING_OUTPUT_TOKENS = 16_000


def _is_direct_chat(options):
    return (isinstance(options, dict) and options.get("mode") == "chat_completions"
            and options.get("endpoint") == DEEPSEEK_DIRECT_ENDPOINT and options.get("model") == DEEPSEEK_DIRECT_MODEL)


def _default_output_caps(config: dict) -> dict:
    if (config.get("pipeline") != "automatic" or config.get("run_purpose") != DEFAULT_AUTOMATIC_CHAIN
            or config.get("diagnostic_replay")):
        return config
    writer = config.get("provider", {})
    structured = config.get("structured_provider", writer)
    if _is_direct_chat(writer) and "max_output_tokens" not in writer:
        config = {**config, "provider": {**writer, "max_output_tokens": DEFAULT_WRITING_OUTPUT_TOKENS}}
    if _is_direct_chat(structured) and ("structured_provider" not in config or "max_output_tokens" not in structured):
        # Freeze the structured limit independently of the writing request size.
        config = {**config, "structured_provider": {**structured, "max_output_tokens": DEFAULT_STRUCTURED_OUTPUT_TOKENS}}
    return config


def _version(*names: str, legacy_sources: bool = False) -> str:
    # Node-owned helpers are explicit transitive inputs. Extending an N3 helper
    # must invalidate N3 without relabeling unchanged N0/N1/N2 implementations.
    dependencies = {"runtime.py": ("unit_concurrency.py",),
                    "source_format_contracts.py": ("slots.py",),
                    "native_layout.py": ("reading.py",),
                    "reading.py": ("pdf_table_geometry.py", "pdf_text_lines.py"),
                    "ocr.py": ("tender_deepseek_ocr.py", "reading_source_review.py"),
                    "tender_deepseek_ocr.py": ("material_deepseek_ocr.py", "material_ocr_quality.py", "material_ocr_budget.py", "tender_ocr_replay.py"),
                    "tender_ocr_replay.py": ("material_ocr_replay.py", "frozen_artifacts.py"),
                    "reading_source_review.py": ("reading_review_origin.py",),
                    "reading_review_origin.py": ("tender_ocr_replay.py", "material_ocr_quality.py"),
                    "chain.py": ("chain_purpose.py",),
                    "extraction.py": ("chain_purpose.py", "extraction_illustrations.py", "contract_clause_index.py",
                                      "contract_clause_resolution.py", "contract_clause_packing.py", "source_item_review.py",
                                      "pdf_running_chrome.py"),
                    "table_continuations.py": ("pdf_running_chrome.py",),
                    "source_item_review.py": ("qualification_source_items.py", "staff_scoring_source_items.py"),
                    "source_format.py": ("source_format_scope.py",),
                    "source_format_rendering.py": ("bidder_form_slots.py", "pdf_table_geometry.py", "pdf_text_lines.py"),
                    "rendering.py": ("response_outline.py", "proposal_diagrams.py", "review_proof_navigation.py", "review_index_targets.py",
                                     "prescribed_self_check.py", "object_inspection_records.py", "prescribed_pdf_cover.py",
                                     "commitment_notice_rendering.py", "commitment_planning.py"),
                    "prescribed_pdf_cover.py": ("pdf_running_chrome.py", "pdf_text_lines.py", "source_format_rendering.py"),
                    "operator_summary.py": ("quotation_forms.py",),
                    "response_organization.py": ("response_outline.py",),
                    "source_response_audit.py": ("extraction.py", "table_continuations.py"),
                    "planning.py": ("format_navigation.py", "self_authored_form_scope.py", "plan_component_controls.py", "project_constraint_runtime.py", "format_continuation_sources.py", "contract_pending_plan.py", "contract_review_slots.py", "writing_plan.py", "response_organization.py", "bidder_form_slots.py", "project_identity.py", "commitment_planning.py", "reviewed_source_actions.py", "material_recall.py", "personnel_source_handoff.py", "personnel_proof_routes.py"),
                    "project_review.py": ("personnel_source_handoff.py", "personnel_proof_routes.py"),
                    "personnel_source_handoff.py": ("source_item_review.py", "personnel_role_scope.py"),
                    "material_recall.py": ("semantic_materials.py", "material_source_selection.py", "semantic_replay.py", "evidence.py", "material_reviewed_pages.py"),
                    "material_matching.py": ("material_content_matching.py", "material_content_index.py", "material_ocr_index.py", "material_deepseek_ocr.py", "material_ocr_quality.py", "material_ocr_replay.py", "material_ocr_budget.py"),
                    "material_ocr_replay.py": ("diagnostic_replay.py",),
                    "material_ocr_index.py": ("material_ocr_regions.py", "material_ocr_disposition.py", "material_ocr_failure.py", "material_source_review.py"),
                    "semantic_replay.py": ("diagnostic_replay.py",),
                    "diagnostics.py": ("material_ocr_diagnostics.py",),
                    "pipeline.py": ("project_constraint_runtime.py",),
                    "project_constraint_runtime.py": ("project_constraints.py", "contract_pending_plan.py", "reviewed_source_actions.py"),
                    "contract_pending_plan.py": ("contract_review_slots.py", "extraction.py"),
                    "project_constraints.py": ("table_continuations.py",),
                    "structured.py": ("material_heading_sources.py", "format_continuation_sources.py", "contract_blank_sources.py",
                                      "contract_pending_repair.py", "adjacent_owner_sources.py", "citation_gap_sources.py"),
                    "contract_pending_repair.py": ("contract_review_slots.py",)}
    if legacy_sources:
        dependencies["extraction.py"] += ("legacy_chain.py", "extraction_replay_scope.py", "price_scoring_sources.py",
            "scoring_row_sources.py", "response_cover_sources.py", "response_review_table_sources.py",
            "response_letter_sources.py", "response_cell_reflow_sources.py", "response_authority_tail.py",
            "contract_annex_sources.py", "contract_interested_parties_sources.py", "contract_acceptance_sources.py",
            "contract_optional_fields.py", "contract_heading_only_annex.py", "contract_attachment_citation_split.py",
            "contract_annex_intro.py", "native_reviewed_label_wrap.py", "contract_annex_list.py",
            "contract_operative_line.py", "contract_performance_record.py", "contract_annex_predecessor.py",
            "contract_annex_numbered_items.py")
        dependencies["contract_annex_list.py"] = ("native_numbered_clause_spans.py",)
        dependencies["contract_operative_line.py"] = ("contract_operative_line_scope.py",)
        dependencies["extraction_replay_scope.py"] = ("extraction_failed_scoring_replay.py", "extraction_numbered_clause_replay.py",
            "extraction_optional_fields_replay.py", "extraction_window_lineage.py")
    expanded = list(dict.fromkeys(names))
    for name in expanded:
        for dependency in dependencies.get(name, ()):
            if dependency not in expanded:
                expanded.append(dependency)
    digest = hashlib.sha256()
    for name in expanded:
        digest.update(name.encode() + b"\0")
        digest.update((Path(__file__).parent / name).read_text(encoding="utf-8").encode("utf-8"))
    digest.update(platform.python_version().encode())
    for dependency in ("pydantic", "python-docx", "Pillow", "opentelemetry-sdk"):
        digest.update((dependency + "=" + importlib.metadata.version(dependency)).encode())
    return digest.hexdigest()


def validate_sources(prepared: PreparedBid) -> None:
    for source in [*prepared.sources, *prepared.attachments]:
        if not source.path.is_file():
            raise PipelineFailure("SOURCE_FILE_MISSING")
        if file_sha256(source.path) != source.sha256:
            raise PipelineFailure("SOURCE_HASH_MISMATCH")


def _proposal_blocks(proposal, plan, unit_id, requirement_refs, source_refs):
    refs = {"requirement_refs": requirement_refs, "source_refs": source_refs}
    blocks = [ParagraphBlock(text=paragraph, content_role="proposal", **refs) for paragraph in proposal.paragraphs]
    if proposal.steps:
        blocks.append(ListBlock(items=proposal.steps, **refs))
    for subsection in proposal.subsections:
        blocks.append(HeadingBlock(text=subsection.heading, level=min(plan.level + 2, 3), **refs))
        blocks.extend(ParagraphBlock(text=paragraph, content_role="proposal", **refs) for paragraph in subsection.paragraphs)
        if subsection.steps:
            blocks.append(ListBlock(items=subsection.steps, **refs))
    for index, proposed in enumerate(proposal.proposed_tables):
        table_id = "PLAN-TBL-" + digest([plan.section_id, unit_id, index])[:24]
        table = TableSpec(table_id=table_id, section_id=plan.section_id, title=proposed.title,
                          columns=proposed.columns, rows=[[{"text": cell} for cell in row] for row in proposed.rows],
                          proposal_note=proposed.note, repeat_header_rows=1, **refs)
        blocks.append(TableBlock(table=table, **refs))
    return blocks


def build_executor(root: Path, config: dict, *, frozen_run_id: str | None = None) -> Executor:
    root = Path(root).resolve()
    frozen = False
    frozen_state = None
    if frozen_run_id is not None:
        frozen_state = LocalStore(root).read_state(frozen_run_id)
        frozen = config == frozen_state["execution_config"] and digest(config) == frozen_state["config_hash"]
    purpose = config.get("run_purpose")
    if config.get("pipeline") == "automatic" and purpose is None and not frozen:
        config = {**config, "run_purpose": DEFAULT_AUTOMATIC_CHAIN}
        purpose = DEFAULT_AUTOMATIC_CHAIN
    if not frozen:
        config = _default_output_caps(config)
    writing_scope(config)
    structured = config.get("structured_provider", config.get("provider", {}))
    legacy_keys = historical_extraction_keys(config)
    legacy_sources = purpose == LEGACY_DIAGNOSTIC_REPLAY or (
        frozen and purpose == DIAGNOSTIC_REPLAY and bool(legacy_keys))
    if legacy_keys and not legacy_sources:
        raise PipelineFailure("LEGACY_EXTRACTION_PURPOSE_REQUIRED")
    if legacy_sources:
        from .legacy_chain import validate_legacy_extraction

        validate_legacy_extraction(config, PipelineFailure)

    def prepare_new_config(options):
        purpose = options.get("run_purpose")
        if options.get("pipeline") == "automatic" and purpose is None:
            options = {**options, "run_purpose": DEFAULT_AUTOMATIC_CHAIN}
            purpose = DEFAULT_AUTOMATIC_CHAIN
        explicitly_legacy = purpose == LEGACY_DIAGNOSTIC_REPLAY
        if historical_extraction_keys(options) and not explicitly_legacy:
            raise PipelineFailure("LEGACY_EXTRACTION_PURPOSE_REQUIRED")
        if legacy_sources != explicitly_legacy:
            raise PipelineFailure("RUN_PURPOSE_CHANGED_REBUILD_EXECUTOR")
        if explicitly_legacy:
            validate_legacy_extraction(options, PipelineFailure)
        writing_scope(options)
        return _default_output_caps(options)

    extraction = config.get("extraction")
    from .contract_clause_packing import POLICY_KEY, WHOLE_CLAUSES

    if (not frozen and config.get("pipeline") == "automatic" and isinstance(structured, dict)
            and structured.get("mode") == "chat_completions" and not config.get("diagnostic_replay")
            and (extraction is None or isinstance(extraction, dict) and POLICY_KEY not in extraction)):
        extraction = {**(extraction or {}), POLICY_KEY: WHOLE_CLAUSES}
        config = {**config, "extraction": extraction}
    reading = config.get("reading")
    if isinstance(reading, dict) and reading.get("pdf_region_reviews"):
        ocr = config.get("ocr")
        if (config.get("pipeline") != "automatic" or purpose not in DIAGNOSTIC_PURPOSES
                or (ocr is not None and not (isinstance(ocr, dict) and ocr.get("engine") == "deepseek_ocr"
                    and isinstance(ocr.get("recorded_targets"), list) and "live_targets" not in ocr))):
            raise PipelineFailure("READING_SOURCE_REVIEW_OFFLINE_REQUIRED")
    if isinstance(reading, dict) and reading.get("diagnostic_pdf_range") is not None and (
            config.get("pipeline") != "automatic" or purpose not in DIAGNOSTIC_PURPOSES):
        raise PipelineFailure("DIAGNOSTIC_ORIGINAL_PDF_SCOPE_INVALID")
    if ("review_before_writing" in config and type(config["review_before_writing"]) is not bool
            or (config.get("review_before_writing") or "project_answer_snapshot" in config)
            and config.get("pipeline") != "automatic"):
        raise PipelineFailure("PROJECT_REVIEW_REQUIRES_AUTOMATIC_PIPELINE")
    from .material_ocr_budget import validate_pipeline_ocr_budget
    budget_config = config
    tender_ocr = config.get("ocr")
    if (purpose in DIAGNOSTIC_PURPOSES and isinstance(tender_ocr, dict)
            and tender_ocr.get("engine") == "deepseek_ocr" and isinstance(tender_ocr.get("recorded_targets"), list)):
        from .ocr import official_tender_options

        # N1 rejects every unbound image in recorded-only mode. Keep its
        # original configuration for authentication, including its historic cap.
        official_tender_options(tender_ocr)
        budget_config = {**config, "ocr": None}
    validate_pipeline_ocr_budget(budget_config)
    version = partial(_version, legacy_sources=legacy_sources)
    if config.get("pipeline") == "library":
        from .library_pipeline import build_library_executor
        return build_library_executor(root, config, version)

    def freeze(ctx, value):
        prepared = PreparedBid.model_validate(value["prepared"])
        validate_sources(prepared)
        data = prepared.model_dump(mode="json")
        refs = []
        copied = {}
        for group in ("sources", "attachments"):
            for item in data[group]:
                path = Path(item["path"])
                ref = copied.get(item["sha256"])
                if ref is None:
                    ref = ctx.store_bytes("source" + path.suffix.lower(), path.read_bytes())
                    if ref["sha256"] != item["sha256"]:
                        raise PipelineFailure("SOURCE_CHANGED_DURING_FREEZE")
                    copied[item["sha256"]] = ref
                    refs.append(ref)
                # Pin real copied bytes rather than mutable outside input paths.
                item["path"] = str(root / ref["path"])
        return {"prepared": data, "proposals": value.get("proposals", {}),
                "source_artifacts": refs, "input_kind": "manual_prepared",
                "unimplemented_automatic_nodes": ["N1", "N2", "N3"]}

    def draft(ctx, value):
        from .project_review import project_review_input
        frozen_prepared = value["prepared"]
        value = project_review_input(ctx, value)
        prepared = PreparedBid.model_validate(value["prepared"])
        from .project_constraint_runtime import (load_project_constraints, validate_project_constraint_context,
                                                project_constraint_trace_bindings)
        # N3 constraint provenance is immutable. Per-unit inputs below come
        # from the effective plan and must still equal the certified originals.
        project_constraints = load_project_constraints(ctx, PreparedBid.model_validate(frozen_prepared).model_dump(mode="json"))
        business_first = writing_scope(ctx.execution_config) == BUSINESS_FIRST
        paid_units = paid_writing_units(ctx) if business_first else frozenset()
        deferred = deferred_technical_issues(prepared, project_constraints, paid_unit_ids=paid_units) if business_first else {}
        provider_options = ctx.execution_config.get("provider", {"mode": "prepared"})
        writing_cfg = ctx.execution_config.get("writing", {})
        if not isinstance(writing_cfg, dict):
            writing_cfg = {}
        if provider_options["mode"] == "prepared":
            provider = PreparedProposalProvider(value["proposals"])
        elif provider_options["mode"] == "chat_completions":
            options = {k: v for k, v in provider_options.items() if k != "mode"}
            provider_class = (WritingProposalProvider if ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN
                              else ChatProposalProvider)
            if provider_class is WritingProposalProvider:
                retry_key = "max_json_syntax_retries"
                if retry_key in writing_cfg:
                    retry_limit = writing_cfg[retry_key]
                    if retry_key in options and options[retry_key] != retry_limit:
                        raise PipelineFailure("WRITING_RETRY_POLICY_CONFLICT")
                    options[retry_key] = retry_limit
                elif getattr(ctx.executor.store, "model_transport", None) is None:
                    options.setdefault(retry_key, 1)
            provider = provider_class(ChatConfig(**options))
        elif provider_options["mode"] == "diagnostic_writing_mixed":
            from .writing_replay import DiagnosticWritingProvider
            provider = DiagnosticWritingProvider(provider_options, ctx.execution_config.get("writing_replay"))
        elif provider_options["mode"] == "diagnostic_writing_candidate_import":
            from .writing_candidate_import import DiagnosticWritingCandidateImport
            provider = DiagnosticWritingCandidateImport(provider_options, ctx.execution_config.get("writing_candidate_import"))
        elif provider_options["mode"] == "diagnostic_writing_commitment_partition":
            from .commitment_drafting import CommitmentPartitionProvider
            provider = CommitmentPartitionProvider(provider_options, ctx.execution_config.get("writing_candidate_import"),
                                                   ctx.execution_config.get("commitment_drafting"))
        else:
            raise PipelineFailure("PROVIDER_MODE_INVALID")
        facts = {item.fact_id: item for item in prepared.facts}
        tables = {item.table_id: item for item in prepared.tables}
        excerpts = {item.reference_id: item for item in prepared.reference_excerpts}
        writing_partition = provider_options["mode"] == "diagnostic_writing_commitment_partition"
        writing_import = writing_partition or provider_options["mode"] == "diagnostic_writing_candidate_import"
        writing_diagnostic = writing_import or provider_options["mode"] == "diagnostic_writing_mixed"
        if writing_diagnostic:
            if writing_partition:
                from .commitment_drafting import build_partition_unit_input
                def build_writing_unit_input(prepared, plan, task, options, constraints, proposals):
                    return build_partition_unit_input(prepared, plan, task, options, constraints, proposals,
                                                      ctx.execution_config["commitment_drafting"])
            elif writing_import:
                from .writing_candidate_import import build_import_unit_input as build_writing_unit_input
            else:
                from .writing_replay import build_writing_unit_input
            base_inputs = {task.unit_id: build_writing_unit_input(prepared, plan, task, provider_options,
                           project_constraints, value["proposals"])
                           for plan in prepared.sections for task in plan.writing_tasks}
            provider.preflight(ctx, PreparedBid.model_validate(frozen_prepared).model_dump(mode="json"), base_inputs)
        writing_concurrency = writing_cfg.get("unit_concurrency", 1)
        from .unit_concurrency import MAX_WINDOW_CONCURRENCY
        if type(writing_concurrency) is not int or not 1 <= writing_concurrency <= MAX_WINDOW_CONCURRENCY:
            raise PipelineFailure("WRITING_CONCURRENCY_INVALID")
        if writing_diagnostic:
            writing_concurrency = 1

        requirement_data = [item.model_dump(mode="json") for item in prepared.requirements]
        pool = []
        if not writing_diagnostic and ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN:
            n1 = next((node for node in ctx._state["nodes"] if node["key"] == "N1"), None)
            if n1 is not None:
                pool = tender_context_pool(ctx.executor._checkpoint_data(n1),
                                           {item.source_id: item for item in prepared.sources}, requirement_data)

        prepared_sections = []
        all_task_jobs = []
        prepared_hash = hashlib.sha256(prepared.model_dump_json().encode()).hexdigest()
        for plan in prepared.sections:
            plan_data = plan.model_dump(mode="json")
            requirements = [item for item in requirement_data if item["requirement_id"] in plan.requirement_refs]
            prepared_sections.append((plan, plan_data, requirements))
            for task in plan.writing_tasks:
                task_requirements = [item for item in requirements if item["requirement_id"] in task.requirement_refs]
                references = [excerpts[ref].model_dump(mode="json") for ref in task.reference_refs]
                source_contexts = [context for requirement in task_requirements
                                   for context in requirement.get("source_contexts", [])]
                context_proof_hashes = list(dict.fromkeys(item["proof_sha256"] for item in source_contexts))
                context = {"section_id": task.unit_id, "title": task.title,
                           "writing_task": task.model_dump(mode="json"), "reference_excerpts": references,
                           "source_contexts": source_contexts}
                if pool and (background := tender_technical_context(pool, task)):
                    context["tender_technical_context"] = background
                if project_constraints is not None:
                    import copy
                    context["project_constraints"] = copy.deepcopy(project_constraints["plan"]["tasks"][task.unit_id])
                    validate_project_constraint_context(task.model_dump(mode="json"), context, project_constraints)
                project_source_refs = list(dict.fromkeys(item["source_id"] for item in context.get("project_constraints", [])))
                source_ids = {ref["source_id"] for ref in references}
                source_ids.update(project_source_refs)
                source_ids.update(item["source_id"] for item in context.get("tender_technical_context", []))
                source_ids.update(ref for requirement in task_requirements for ref in requirement["source_refs"])
                source_ids.update(ref for item in source_contexts for ref in item["source_refs"])
                source_ids.update(ref for table_id in task.table_refs for ref in tables[table_id].source_refs)
                task_input = {"context": context, "requirements": task_requirements,
                              "sources": [{"source_id": item.source_id, "sha256": item.sha256} for item in prepared.sources if item.source_id in source_ids],
                              "tables": [tables[ref].model_dump(mode="json") for ref in task.table_refs],
                              "source_context_proof_hashes": context_proof_hashes,
                              "provider": provider_options, "proposal": value["proposals"].get(task.unit_id)}
                if project_constraints is not None:
                    task_input["project_constraint_artifact_refs"] = project_constraints["artifact_refs"]
                    task_input["project_constraint_plan_sha256"] = project_constraints["plan_sha256"]
                if writing_diagnostic:
                    if writing_partition:
                        task_input = base_inputs[task.unit_id]
                    task_input = provider.unit_input(task.unit_id, task_input)
                deferral = deferred.get(task.unit_id)
                if deferral is not None:
                    task_input["deferred_issue"] = deferral.issue.model_dump(mode="json")
                    if deferral.condition_block is not None:
                        task_input["condition_block"] = deferral.condition_block.model_dump(mode="json")
                correction_scope = task_input.get("writing_correction", {}).get("source_scope")
                commitment_base = task_input if "commitment_drafting" in task_input else None

                def run_writing_task(node_ctx, task=task, task_input=task_input, context=context,
                                     task_requirements=task_requirements, plan=plan, references=references,
                                     source_contexts=source_contexts, context_proof_hashes=context_proof_hashes,
                                     project_source_refs=project_source_refs, correction_scope=correction_scope,
                                     commitment_base=commitment_base, deferral=deferral):
                    def write_task():
                        project_constraint_checks = validate_project_constraint_context(
                            task.model_dump(mode="json"), context, project_constraints
                        )
                        record_decision("N4", "writing.dispatch", task.unit_id,
                            "deferred" if deferral is not None else "writer_selected",
                            "business_scope_technical_deferral" if deferral is not None else "planned_writing_task",
                            section_id=plan.section_id, requirement_ids=task.requirement_refs,
                            issue_id=deferral.issue.issue_id if deferral is not None else None,
                            condition_retained=deferral is not None and deferral.condition_block is not None)
                        proposal = None if deferral is not None else provider.generate(node_ctx, context, task_requirements)
                        source_refs = list(dict.fromkeys([*(item["source_id"] for item in references),
                            *(ref for requirement in task_requirements for ref in requirement["source_refs"]),
                            *(ref for item in source_contexts for ref in item["source_refs"]), *project_source_refs,
                            *(item["source_id"] for item in context.get("tender_technical_context", []))]))
                        correction_refs = [item["source_id"] for item in correction_scope["sources"]] if correction_scope else []
                        source_refs = list(dict.fromkeys([*source_refs, *correction_refs]))
                        if commitment_base is not None:
                            from .commitment_drafting import commitment_content_source_refs
                            source_refs = list(dict.fromkeys([*source_refs, *commitment_content_source_refs(commitment_base)]))
                        blocks = [HeadingBlock(text=task.title, level=plan.level + 1,
                                               requirement_refs=task.requirement_refs, source_refs=source_refs)]
                        if proposal is not None:
                            blocks.extend(_proposal_blocks(proposal, plan, task.unit_id, task.requirement_refs, source_refs))
                        for table_id in task.table_refs:
                            blocks.append(TableBlock(table=tables[table_id], requirement_refs=task.requirement_refs,
                                                     source_refs=correction_refs))
                        if deferral is not None:
                            if deferral.condition_block is not None:
                                blocks.append(deferral.condition_block)
                            blocks.append(IssueBlock(issue_id=deferral.issue.issue_id,
                                                     requirement_refs=deferral.issue.requirement_refs))
                        result = {"blocks": [block.model_dump(mode="json") for block in blocks],
                                "review": {"unit_id": task.unit_id, "section_id": plan.section_id,
                                           "document_role": plan.document_role,
                                           "title": task.title, "operation": task.operation,
                                           "requirement_refs": task.requirement_refs, "reference_refs": task.reference_refs,
                                           "must_cover": task.must_cover, "completion_criteria": task.completion_criteria,
                                           "coverage": [item.model_dump(mode="json") for item in proposal.coverage] if proposal else [],
                                           "source_context_refs": task.source_context_refs,
                                           "source_context_proof_hashes": context_proof_hashes,
                                           "project_constraint_bindings": project_constraint_checks,
                                           "project_constraint_source_refs": project_source_refs,
                                           "context_review_status": "not_checked" if source_contexts else "not_applicable",
                                           "semantic_status": "requires_source_review"}}
                        if deferral is not None:
                            result["review"].update(coverage_status=DEFERRED, issue_id=deferral.issue.issue_id)
                        if isinstance(proposal, WritingProposal):
                            result["review"].update(coverage_status=proposal.coverage_status, raw_coverage=proposal.raw_coverage)
                            if proposal.removed_blank_indices:
                                result["review"]["removed_blank_indices"] = proposal.removed_blank_indices
                        if background := context.get("tender_technical_context"):
                            result["review"]["tender_technical_context_sha256"] = digest(background)
                            result["review"]["tender_technical_source_refs"] = list(dict.fromkeys(item["source_id"] for item in background))
                        if correction_scope is not None:
                            result["review"].update(correction_context_requirement_refs=[item["requirement_id"]
                                for item in correction_scope["requirements"]],
                                correction_source_scope_sha256=digest(correction_scope), correction_source_refs=correction_refs)
                        if commitment_base is not None:
                            from .commitment_drafting import commitment_review
                            result["review"]["commitment_drafting"] = commitment_review(commitment_base)
                        return result

                    return node_ctx.run_unit(task.unit_id, task_input, write_task)

                all_task_jobs.append((task.unit_id, run_writing_task))

        # Each response unit commits before section assembly. A later unit
        # failure does not discard or recall successfully written text.
        if writing_concurrency >= 2 and len(all_task_jobs) >= 2 and callable(getattr(ctx, "run_parallel_units", None)):
            completed_list = ctx.run_parallel_units(all_task_jobs, writing_concurrency)
        else:
            completed_list = [job(ctx) for _, job in all_task_jobs]
        completed_tasks = {uid: output for (uid, _), output in zip(all_task_jobs, completed_list, strict=True)}

        sections = []
        writing_review = []
        for plan, plan_data, requirements in prepared_sections:
            task_outputs = [completed_tasks[task.unit_id] for task in plan.writing_tasks]
            writing_review.extend(task_output["review"] for task_output in task_outputs)
            unit_input = {"plan": plan_data, "requirements": requirements,
                          "prepared_hash": prepared_hash,
                          "provider": provider_options, "proposals": value["proposals"].get(plan.section_id),
                          "writing_output_hashes": [digest(output) for output in task_outputs]}
            deferral = deferred.get(plan.section_id)
            if deferral is not None:
                unit_input["deferred_issue"] = deferral.issue.model_dump(mode="json")
                if deferral.condition_block is not None:
                    unit_input["condition_block"] = deferral.condition_block.model_dump(mode="json")

            def write_section(plan=plan, plan_data=plan_data, requirements=requirements, task_outputs=task_outputs,
                              deferral=deferral):
                blocks = []
                for prescribed in plan.fixed_content:
                    if prescribed.kind == "paragraph":
                        blocks.append(ParagraphBlock(text=prescribed.text, content_role="neutral",
                                                     fact_refs=prescribed.fact_refs,
                                                     source_refs=prescribed.source_refs, requirement_refs=plan.requirement_refs))
                    else:
                        blocks.append(TableBlock(table=tables[prescribed.table_ref], requirement_refs=plan.requirement_refs))
                for fact_id in plan.fact_refs:
                    fact = facts[fact_id]
                    blocks.append(ParagraphBlock(text=f"{fact.label}：{fact.value}", content_role="fact",
                                                 fact_refs=[fact_id], source_refs=fact.source_refs,
                                                 requirement_refs=plan.requirement_refs))
                for task_output in task_outputs:
                    blocks.extend(task_output["blocks"])
                if deferral is not None:
                    if deferral.condition_block is not None:
                        blocks.append(deferral.condition_block)
                    blocks.append(IssueBlock(issue_id=deferral.issue.issue_id, requirement_refs=deferral.issue.requirement_refs))
                elif plan.kind == "technical" and not plan.writing_tasks and not plan.fixed_content and plan.render_body:
                    proposal = provider.generate(ctx, plan_data, requirements)
                    proposal = ProposalContent.model_validate(proposal.model_dump(include=set(ProposalContent.model_fields)))
                    proposal_sources = list(dict.fromkeys(ref for item in requirements for ref in item["source_refs"]))
                    blocks.extend(_proposal_blocks(proposal, plan, plan.section_id, plan.requirement_refs,
                                                   proposal_sources if proposal.proposed_tables else []))
                assigned_tables = {ref for task in plan.writing_tasks for ref in task.table_refs}
                assigned_tables.update(item.table_ref for item in plan.fixed_content if item.kind == "table_ref")
                for table_id in plan.table_refs:
                    if table_id in assigned_tables:
                        continue
                    blocks.append(TableBlock(table=tables[table_id], requirement_refs=plan.requirement_refs))
                for attachment_id in plan.attachment_refs:
                    blocks.append(AttachmentBlock(attachment_id=attachment_id, requirement_refs=plan.requirement_refs))
                for issue in prepared.issues:
                    if issue.section_id == plan.section_id:
                        blocks.append(IssueBlock(issue_id=issue.issue_id, requirement_refs=issue.requirement_refs))
                if not blocks and plan.render_body and plan.native_format is None:
                    raise PipelineFailure("EMPTY_SECTION")
                if decisions_active():
                    record_decision("N4", "section.assembly", plan.section_id, "assembled",
                        "frozen_plan_and_unit_outputs", title=plan.title, document_role=plan.document_role,
                        render_body=plan.render_body, requirement_ids=plan.requirement_refs,
                        facts=plan.fact_refs, tables=plan.table_refs, attachments=plan.attachment_refs,
                        block_kinds=[block["kind"] if isinstance(block, dict) else block.kind for block in blocks],
                        writing_units=[task.unit_id for task in plan.writing_tasks],
                        deferred_issue=deferral.issue.issue_id if deferral else None)
                return Section(section_id=plan.section_id, title=plan.title, requirement_refs=plan.requirement_refs,
                               document_role=plan.document_role,
                               native_format=plan.native_format,
                               level=plan.level, start_on_new_page=plan.start_on_new_page,
                               render_body=plan.render_body, blocks=blocks).model_dump(mode="json")

            sections.append(ctx.run_unit(plan.section_id, unit_input, write_section))
        package = DocumentPackage(**prepared.model_dump(exclude={"sections", "tables", "input_kind", "issues"}),
                                  title=f"{prepared.project.name} 投标文件", sections=sections,
                                  issues=[*prepared.issues, *(item.issue for item in deferred.values())])
        published_tables = dict(tables)
        for section in package.sections:
            for block in section.blocks:
                if isinstance(block, TableBlock) and block.table.proposal_note is not None:
                    if block.table.table_id in published_tables:
                        raise PipelineFailure("TABLE_ASSEMBLY_INCOMPLETE")
                    published_tables[block.table.table_id] = block.table
        diagnostics = dict(value.get("chain_diagnostics", {}))
        if business_first:
            diagnostics["business_writing"] = business_writing_review(prepared, deferred, paid_units, project_constraints)
        if writing_diagnostic:
            diagnostics["commitment_partition" if writing_partition else
                        "writing_candidate_import" if writing_import else "writing_replay"] = provider.summary()
            diagnostics["publication_status"] = "diagnostic_only"
        model_used = provider_options["mode"] == "chat_completions"
        if business_first:
            model_used = model_used and (
                any(uid not in deferred for uid, _ in all_task_jobs)
                or any(plan.kind == "technical" and not plan.writing_tasks and not plan.fixed_content and plan.render_body
                       and plan.section_id not in deferred for plan, _, _ in prepared_sections)
            )
        return {"package": package.model_dump(mode="json"), "source_artifacts": value["source_artifacts"],
                "input_kind": prepared.input_kind,
                "chain_diagnostics": diagnostics,
                "writing_review": writing_review, "expected_table_ids": list(published_tables),
                "expected_section_document_roles": {item.section_id: item.document_role for item in prepared.sections},
                "expected_project_constraint_bindings": project_constraint_trace_bindings(project_constraints),
                "expected_table_links": {table_id: {"section_id": table.section_id,
                    "requirement_refs": list(table.requirement_refs)} for table_id, table in published_tables.items()},
                "generation_mode": provider_options["mode"], "external_model_verified": model_used}

    def check(ctx, value):
        package = DocumentPackage.model_validate(value["package"])
        # Layout is an N3 source-derived contract. Re-sealing a modified N4
        # layout must not make it authoritative over the frozen plan.
        plan_node = "N3" if any(node["key"] == "N3" for node in ctx._state["nodes"]) else "N0"
        plan_record = next(node for node in ctx._state["nodes"] if node["key"] == plan_node)
        from .project_review import SNAPSHOT_KEY, project_review_input
        expected_input = project_review_input(ctx, ctx.executor._checkpoint_data(plan_record))
        frozen_plan = expected_input["prepared"]
        from .project_constraint_runtime import load_project_constraints, project_constraint_trace_bindings
        project_constraints = load_project_constraints(ctx)
        business_review = None
        expected_issues = frozen_plan["issues"]
        if writing_scope(ctx.execution_config) == BUSINESS_FIRST:
            prepared = PreparedBid.model_validate(frozen_plan)
            paid_units = paid_writing_units(ctx)
            deferred = deferred_technical_issues(prepared, project_constraints, paid_unit_ids=paid_units)
            business_review = business_writing_review(prepared, deferred, paid_units, project_constraints)
            expected_issues = [*expected_issues, *(item.issue.model_dump(mode="json") for item in deferred.values())]
            actual = value.get("chain_diagnostics", {}).get("business_writing")
            reviews = value.get("writing_review", [])
            planned_tasks = {task.unit_id for section in prepared.sections for task in section.writing_tasks}
            expected_deferred_tasks = {uid: item.issue.issue_id for uid, item in deferred.items() if uid in planned_tasks}
            actual_deferred_tasks = {row["unit_id"]: row.get("issue_id") for row in reviews
                                     if row.get("coverage_status") == DEFERRED and row["coverage"] == []}
            expected_conditions = [(item.issue.section_id, item.condition_block) for item in deferred.values()
                                   if item.condition_block is not None]
            actual_conditions = [(section.section_id, block) for section in package.sections for block in section.blocks
                                 if isinstance(block, ParagraphBlock) and block.text.startswith(CONDITION_PREFIX)]
            layout_fields = {"section_id", "title", "requirement_refs", "document_role", "level", "start_on_new_page", "render_body"}
            planned_layout = [{key: section[key] for key in layout_fields} for section in frozen_plan["sections"]]
            actual_layout = [section.model_dump(mode="json", include=layout_fields) for section in package.sections]
            if (actual != business_review or expected_issues != [issue.model_dump(mode="json") for issue in package.issues]
                    or actual_layout != planned_layout or actual_conditions != expected_conditions
                    or actual_deferred_tasks != expected_deferred_tasks
                    or sum(row.get("coverage_status") == DEFERRED for row in reviews) != len(expected_deferred_tasks)):
                raise PipelineFailure("BUSINESS_WRITING_ASSEMBLY_MISMATCH")
        expected_tables = {item["table_id"]: item for item in frozen_plan["tables"]}
        planned_table_blocks = [block for section in package.sections for block in section.blocks if isinstance(block, TableBlock)]
        generated_tables = {block.table.table_id: block.table.model_dump(mode="json") for block in planned_table_blocks
                            if block.table.proposal_note is not None}
        if generated_tables:
            n4 = next(node for node in ctx._state["nodes"] if node["key"] == "N4")
            checkpoint_tables = {}
            for section in package.sections:
                unit = n4["units"].get(section.section_id)
                if not unit or unit["status"] != "succeeded":
                    raise PipelineFailure("PROPOSED_TABLE_CHECKPOINT_MISSING")
                for block in ctx.executor._checkpoint_data(unit)["blocks"]:
                    if block["kind"] == "table" and block["table"].get("proposal_note") is not None:
                        checkpoint_tables[block["table"]["table_id"]] = block["table"]
            if checkpoint_tables != generated_tables or set(generated_tables) & set(expected_tables):
                raise PipelineFailure("PROPOSED_TABLE_CHECKPOINT_CHANGED")
        if SNAPSHOT_KEY in ctx.execution_config:
            encoded = package.model_dump(mode="json")
            if (any(encoded[key] != frozen_plan[key] for key in
                    ("project", "sources", "requirements", "facts", "attachments", "review_actions"))
                    or encoded["issues"] != expected_issues
                    or value["source_artifacts"] != expected_input["source_artifacts"]):
                raise PipelineFailure("PROJECT_REVIEW_ASSEMBLY_MISMATCH")
            if any(block.table.model_dump(mode="json") != expected_tables.get(block.table.table_id)
                   for block in planned_table_blocks if block.table.proposal_note is None):
                raise PipelineFailure("PROJECT_REVIEW_TABLE_MISMATCH")
            by_section = {section.section_id: section for section in package.sections}
            reviewed_facts = {fact["fact_id"]: fact for fact in frozen_plan["facts"]
                              if fact["fact_id"].startswith("PROJECT-ANSWER-")}
            for plan in frozen_plan["sections"]:
                blocks = by_section[plan["section_id"]].blocks
                for index, item in enumerate(plan["fixed_content"]):
                    if item["kind"] == "paragraph" and set(item["fact_refs"]) & reviewed_facts.keys():
                        block = blocks[index]
                        if (not isinstance(block, ParagraphBlock) or block.text != item["text"]
                                or block.fact_refs != item["fact_refs"] or block.source_refs != item["source_refs"]):
                            raise PipelineFailure("PROJECT_REVIEW_FIXED_PARAGRAPH_CHANGED")
                for fact_ref in plan["fact_refs"]:
                    if fact_ref in reviewed_facts:
                        fact = reviewed_facts[fact_ref]
                        if sum(isinstance(b, ParagraphBlock) and b.fact_refs == [fact_ref]
                               and b.source_refs == fact["source_refs"] and b.text == f'{fact["label"]}：{fact["value"]}'
                               for b in blocks) != 1:
                            raise PipelineFailure("PROJECT_REVIEW_DECISION_PARAGRAPH_CHANGED")
        expected_native = {section["section_id"]: section["native_format"]
                           for section in frozen_plan["sections"] if section.get("native_format") is not None}
        actual_native = {section.section_id: section.native_format.model_dump(mode="json")
                         for section in package.sections if section.native_format is not None}
        if actual_native != expected_native:
            raise PipelineFailure("NATIVE_FORMAT_PLAN_MISMATCH")
        from .writing_replay import validate_correction_links
        correction_links = validate_correction_links(ctx, value, package)
        from .writing_candidate_import import validate_candidate_import_links
        correction_links.extend(validate_candidate_import_links(ctx, value, package))
        from .commitment_drafting import validate_commitment_partition_links
        commitment_links = validate_commitment_partition_links(ctx, value, package)
        if commitment_links is not None:
            correction_links.extend(commitment_links["historical_correction_links"])
        section_roles = {item.section_id: item.document_role for item in package.sections}
        expected_roles = value.get("expected_section_document_roles")
        if ((expected_roles is not None and expected_roles != section_roles) or
                expected_roles is None and "review" in section_roles.values()):
            raise PipelineFailure("SECTION_DOCUMENT_ROLE_MISMATCH")
        expected_project_constraints = project_constraint_trace_bindings(project_constraints)
        if expected_project_constraints is not None:
            reviews = value.get("writing_review", [])
            actual_project_constraints = {item["unit_id"]: item.get("project_constraint_bindings") for item in reviews}
            if (len(actual_project_constraints) != len(reviews) or
                    value.get("expected_project_constraint_bindings") != expected_project_constraints or
                    actual_project_constraints != expected_project_constraints):
                raise PipelineFailure("PROJECT_CONSTRAINT_REVIEW_BINDING_MISSING_OR_CHANGED")
        # Revalidate source bytes immediately before rendering. Source refs are not
        # semantic proof: the scoped human source review is recorded separately.
        for source in [*package.sources, *package.attachments]:
            if not source.path.is_file() or file_sha256(source.path) != source.sha256:
                raise PipelineFailure("SOURCE_HASH_MISMATCH")
        table_ids = [block.table.table_id for section in package.sections for block in section.blocks if isinstance(block, TableBlock)]
        if (len(set(table_ids)) != len(table_ids) or set(table_ids) != set(value.get("expected_table_ids", table_ids))
                or set(table_ids) != set(expected_tables) | set(generated_tables)):
            raise PipelineFailure("TABLE_ASSEMBLY_INCOMPLETE")
        # Preserve every N3 table-to-requirement edge, including one requirement
        # answered by two distinct forms. Aggregate table/RID counts miss losing
        # just one edge. This checks assembly, not substantive compliance.
        expected_links = value.get("expected_table_links")
        if expected_links is None and value.get("input_kind") == "automatic":
            raise PipelineFailure("TABLE_REQUIREMENT_LINKS_MISSING")
        table_links = []
        if expected_links is not None:
            if not isinstance(expected_links, dict) or set(expected_links) != set(table_ids):
                raise PipelineFailure("TABLE_REQUIREMENT_LINK_MISMATCH")
            for section in package.sections:
                for block in section.blocks:
                    if not isinstance(block, TableBlock):
                        continue
                    table = block.table
                    actual = {"section_id": table.section_id, "requirement_refs": list(table.requirement_refs)}
                    if (expected_links[table.table_id] != actual or table.section_id != section.section_id or
                            set(table.requirement_refs) - set(section.requirement_refs)):
                        raise PipelineFailure("TABLE_REQUIREMENT_LINK_MISMATCH")
                    table_links.append({"table_id": table.table_id, **actual,
                                        "document_role": section.document_role,
                                        "assembly_status": "checked", "satisfaction_status": "not_determined"})
        checks = {"schema": "passed", "source_hashes": "passed",
                  "semantic_fact_support": "requires_source_review",
                  "writing_correction_contexts": correction_links,
                  "model_fact_invention": "requires_source_review",
                  "requirement_count": len(package.requirements), "section_count": len(package.sections),
                  "response_section_count": sum(item.document_role == "response" for item in package.sections),
                  "review_section_count": sum(item.document_role == "review" for item in package.sections),
                  "attachment_count": len(package.attachments), "issue_count": len(package.issues),
                  "response_attachment_count": sum(section_roles[item.section_id] == "response" for item in package.attachments),
                  "review_attachment_count": sum(section_roles[item.section_id] == "review" for item in package.attachments),
                  "response_issue_count": sum(section_roles[item.section_id] == "response" for item in package.issues),
                  "review_issue_count": sum(section_roles[item.section_id] == "review" for item in package.issues),
                  "table_count": len(table_ids), "writing_units": value.get("writing_review", []),
                  "response_table_count": sum(isinstance(block, TableBlock) for section in package.sections
                      if section.document_role == "response" for block in section.blocks),
                  "review_table_count": sum(isinstance(block, TableBlock) for section in package.sections
                      if section.document_role == "review" for block in section.blocks),
                  "table_requirement_links": table_links,
                  "table_requirement_links_status": "checked" if expected_links is not None else "not_recorded",
                  "review_actions": [item.model_dump(mode="json") for item in package.review_actions],
                  "pending_review_count": len(package.review_actions),
                  "source_context_review": [], "pending_context_review_count": 0,
                  "project_constraint_bindings": expected_project_constraints,
                  "project_constraint_compliance": "requires_source_review" if project_constraints is not None else "not_recorded",
                  "requirement_coverage": []}
        if commitment_links is not None:
            checks["commitment_partition"] = commitment_links
        deferred_issue_ids = set()
        pending_condition_ids = set()
        if business_review is not None:
            checks["business_writing"] = business_review
            deferred_issue_ids = set(business_review["deferred_units"].values())
            pending_condition_ids = set(business_review["business_conditions_pending"].values())
        actions_by_requirement = {ref: action for action in package.review_actions for ref in action.requirement_refs}
        nonbody_requirements = {item.requirement_id for item in package.requirements if item.response_mode == "procedure"}
        if value.get("input_kind") == "automatic" and set(actions_by_requirement) != nonbody_requirements:
            raise PipelineFailure("NON_BODY_REVIEW_ACTION_MISSING")
        by_requirement = {item.requirement_id: item for item in package.requirements}
        reviews = value.get("writing_review", [])
        for review in reviews:
            refs = review["requirement_refs"]
            if (set(refs) - set(by_requirement) or review.get("section_id") not in section_roles or
                    review.get("document_role", "response") != section_roles[review["section_id"]]):
                raise PipelineFailure("SOURCE_CONTEXT_WRITING_REVIEW_MISMATCH")
            expected_contexts = [context for requirement in package.requirements if requirement.requirement_id in refs
                                 for context in requirement.source_contexts]
            if (review.get("source_context_refs", []) != [item.context_id for item in expected_contexts] or
                    review.get("source_context_proof_hashes", []) != list(dict.fromkeys(
                        item.proof_sha256 for item in expected_contexts)) or
                    expected_contexts and review.get("context_review_status") != "not_checked"):
                raise PipelineFailure("SOURCE_CONTEXT_WRITING_REVIEW_MISMATCH")
        for requirement in package.requirements:
            response_sections = [section.section_id for section in package.sections
                if section.document_role == "response" and section.render_body and
                requirement.requirement_id in section.requirement_refs]
            review_sections = [section.section_id for section in package.sections
                if section.document_role == "review" and section.render_body and
                requirement.requirement_id in section.requirement_refs]
            issues = [i.issue_id for i in package.issues if requirement.requirement_id in i.requirement_refs]
            response_issues = [i.issue_id for i in package.issues
                if i.section_id in response_sections and requirement.requirement_id in i.requirement_refs]
            coverage = {"requirement_id": requirement.requirement_id,
                        "status": "pending_manual" if issues else "no_body_required" if requirement.response_mode == "procedure" else "drafted_for_review",
                        "issue_ids": issues, "response_issue_ids": response_issues,
                        "response_section_ids": response_sections, "review_section_ids": review_sections,
                        "satisfaction_status": "not_determined"}
            if deferred_issue_ids.intersection(response_issues):
                coverage.update(technical_writing_status=DEFERRED)
            if pending_condition_ids.intersection(response_issues):
                coverage.update(business_condition_status="pending_review")
            if requirement.response_mode == "procedure":
                action = actions_by_requirement.get(requirement.requirement_id)
                coverage.update(body_status="not_required", review_status=action.status if action else "not_recorded",
                                review_action_ids=[action.action_id] if action else [], satisfaction_status="not_determined")
                if action:
                    coverage.update(source_scope_status=action.source_scope_status,
                                    source_scope_refs=[item.source_ref for item in action.source_scope_contexts])
            if requirement.source_contexts:
                if requirement.response_mode == "writing" and not any(
                        requirement.requirement_id in review["requirement_refs"] and
                        section_roles.get(review.get("section_id")) == "response" for review in reviews):
                    raise PipelineFailure("SOURCE_CONTEXT_WRITING_REVIEW_MISSING")
                coverage.update(body_status="drafted_for_review" if requirement.response_mode == "writing" else
                    "pending_manual" if issues else "assembled_for_review", applicability_status="not_checked" if any(
                    context.operator == "service_applicability" for context in requirement.source_contexts) else "not_applicable",
                    satisfaction_status="not_determined", source_context_refs=[context.context_id for context in requirement.source_contexts])
                for context in requirement.source_contexts:
                    checks["source_context_review"].append({"requirement_id": requirement.requirement_id,
                        "context_id": context.context_id, "operator": context.operator, "proof_sha256": context.proof_sha256,
                        "provenance_status": "checked", "review_status": "not_checked",
                        "assembly_placement_status": "checked_for_known_components" if context.operator == "exclude_commercial_quotation" else "not_applicable",
                        "semantic_compliance": "requires_source_review", "satisfaction_status": "not_determined"})
            if review_sections and requirement.response_mode != "procedure":
                # The quoted rule and its review table are not a drafted answer.
                # The response-side issue is independently required by the model.
                coverage.update(status="pending_manual", body_status="pending_manual",
                                review_status="not_checked", review_content_status="retained_for_review")
            checks["requirement_coverage"].append(coverage)
            if decisions_active():
                record_decision("N5", "requirement.coverage", requirement.requirement_id, coverage["status"],
                    "review_content_requires_response_review" if review_sections and requirement.response_mode != "procedure"
                    else "linked_issues" if issues else "procedure_disposition" if requirement.response_mode == "procedure"
                    else "assembled_sections_checked", response_mode=requirement.response_mode,
                    source_refs=requirement.source_refs, **{k: v for k, v in coverage.items() if k not in {"status", "requirement_id"}})
        checks["pending_context_review_count"] = len(checks["source_context_review"])
        strict_audit = ctx.execution_config.get("source_response_audit", False)
        decision_audit = ctx.execution_config.get("decision_source_audit", False)
        if strict_audit or decision_audit:
            if value.get("input_kind") != "automatic":
                raise PipelineFailure("SOURCE_AUDIT_AUTOMATIC_INPUT_REQUIRED")
            from .source_response_audit import build_source_response_audit
            n1 = next(node for node in ctx._state["nodes"] if node["key"] == "N1")
            frozen_reading = ctx.executor._checkpoint_data(n1)
            for key, enabled in (("source_response_audit", strict_audit), ("decision_source_audit", decision_audit)):
                if not enabled:
                    continue
                observe = key == "decision_source_audit"
                audit = build_source_response_audit(frozen_reading["parsed"], frozen_reading["manifest"],
                    package.model_dump(mode="json"), observe_bindings=observe, readable_source_review=(
                        ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN or
                        bool(ctx.execution_config.get("extraction", {}).get("readable_source_review"))))
                capture = ctx.capture(key.replace("_", "-"), audit)
                checks[key] = {field: audit[field] for field in ("version", "status", "semantic_completeness",
                    "source_unit_count", "quotation_counts", "requirement_count", "without_destination_count",
                    "audit_sha256", "reading_unit_count", "reading_counts", "reading_denominator_status")}
                checks[key].update(capture_status=capture["status"], capture_ref=capture.get("ref"))
                if observe:
                    checks[key].update({field: audit[field] for field in
                        ("binding_count", "verified_binding_count", "rejected_binding_count", "quotation_basis")})
                    for issue in audit["binding_errors"]:
                        record_decision("N5", "source.binding", issue["requirement_id"], "unverified",
                            issue["error_code"], source_ref=issue["source_ref"], locator=issue["locator"],
                            role=issue["role"], tested_text_sha256=issue["tested_text_sha256"])
        ctx.capture("validation", checks)
        return {**value, "validation": checks}

    def render(ctx, value):
        package_data = dict(value["package"])
        if "document_style" in ctx.execution_config:
            package_data["style"] = ctx.execution_config["document_style"]
        package = DocumentPackage.model_validate(package_data)
        diagnostic = ctx.artifact_scope == "diagnostic" or diagnostic_artifact(value)
        default_review_mode = "layered" if ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN else "full_trace"
        review_mode = ctx.execution_config.get("review_document_mode", default_review_mode)
        material_field_review = ctx.execution_config.get("material_field_review", ())
        review_inputs = {}
        if review_mode == "task_list":
            from .review_document import material_review_report
            review_inputs = {
                "material_review_report": material_review_report(ctx),
                "glyph_maps": ctx.execution_config.get("reading", {}).get("glyph_maps"),
            }
        elif review_mode == "layered":
            from .review_document import layered_review_inputs
            review_inputs = {**layered_review_inputs(ctx), "glyph_maps": ctx.execution_config.get("reading", {}).get("glyph_maps")}
        with ctx._observer.span("document.render", ctx._metadata(operation=review_mode)):
            rendered = render_package(package, ctx.artifact_dir / "documents", diagnostic=diagnostic,
                                      review_document_mode=review_mode,
                                      material_field_review=material_field_review,
                                      field_review_identity=review_inputs.get("field_review_identity"),
                                      **{key: value for key, value in review_inputs.items()
                                         if key != "field_review_identity"})
        business_review = value["validation"].get("business_writing")
        if business_review is not None:
            rendered["warnings"].append("本次交付为商务阶段稿。整标递交前须核对技术必交件和全部采购要求。")
        review_index = rendered.pop("review_document_index", None)
        review_capture = review_index_ref = None
        if review_index is not None:
            import json
            # This is the generated checklist's business index, not a prompt or
            # trace dump. Keep the short-ID mapping even when debug capture is off.
            review_index_ref = ctx.store_bytes("review-document-index.json",
                json.dumps(review_index, ensure_ascii=False, sort_keys=True).encode("utf-8"), "application/json")
            review_capture = ctx.capture("review-document-index", {"index_ref": review_index_ref,
                                                                   "mode": review_mode})
        files = {}
        file_keys = ("bid_docx", "issues_docx", "review_appendix_docx") if review_mode == "layered" else ("bid_docx", "issues_docx")
        for key in file_keys:
            path = Path(rendered[key]["path"])
            files[key] = ctx.store_bytes(("diagnostic-" if diagnostic else "") + key + ".docx", path.read_bytes(),
                                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            ref = files[key]
            record_decision("N6", "document.stored", key, "stored", "rendered_bytes_persisted",
                            artifact_id=ref["artifact_id"], sha256=ref["sha256"], size_bytes=ref["size_bytes"],
                            role=key, scope=ctx.artifact_scope)
        return {**({"diagnostic_files": files, "publication_status": "diagnostic_only", "artifact_scope": "diagnostic"}
                    if diagnostic else {"files": files}), "validation": value["validation"],
                "generation_mode": value["generation_mode"], "external_model_verified": value["external_model_verified"],
                "input_kind": value.get("input_kind", "manual_prepared"), "synthetic": package.synthetic,
                "chain_diagnostics": value.get("chain_diagnostics", {}),
                "warnings": rendered["warnings"], "issue_ids": rendered["issue_ids"],
                "review_document_mode": review_mode,
                "review_document_index": ({"capture_status": review_capture["status"], "ref": review_index_ref}
                                          if review_capture is not None else None),
                "review_action_ids": [item.action_id for item in package.review_actions],
                "source_artifacts": value["source_artifacts"]}

    # Actual source hashes prevent continuing a partially completed run after code
    # changes. A repair/fork is explicit and keeps the original record untouched.
    shared = ("pipeline.py", "models.py", "source_format_contracts.py", "preparation_rules.py", "runtime.py", "storage.py", "observability.py")
    writing_replay_keys = (("writing_replay", "run_purpose", "debug_capture")
                           if config.get("provider", {}).get("mode") == "diagnostic_writing_mixed" else ())
    if config.get("provider", {}).get("mode") == "diagnostic_writing_candidate_import":
        writing_replay_keys = ("writing_candidate_import", "run_purpose", "debug_capture")
    if config.get("provider", {}).get("mode") == "diagnostic_writing_commitment_partition":
        writing_replay_keys = ("writing_candidate_import", "commitment_drafting", "run_purpose", "debug_capture")
    commitment_versions = (("commitment_drafting.py", "commitment_prompt.py", "commitment_planning.py")
        if config.get("provider", {}).get("mode") == "diagnostic_writing_commitment_partition" else ())
    review_versions = ("project_review.py", "project_questions.py", "project_answers.py")
    nodes = [NodeSpec("N0", version(*shared), freeze, config_keys=()),
             NodeSpec("N4", version(*shared, *review_versions, "provider.py", "writing_prompt.py", "writing_generation.py",
                                    "writing_response_json.py", "writing_response_capture.py", "writing_replay.py",
                                    "writing_candidate_import.py", "diagnostic_replay.py", "diagnostics.py", "business_writing.py", *commitment_versions),
                      draft, config_keys=("provider", "project_answer_snapshot", "writing") + writing_replay_keys),
             NodeSpec("N5", version(*shared, *review_versions, "provider.py", "writing_replay.py", "writing_candidate_import.py", "diagnostic_replay.py", "diagnostics.py", "source_response_audit.py", "business_writing.py", *commitment_versions), check,
                      config_keys=((("provider",) + writing_replay_keys) if writing_replay_keys else ()) + ("source_response_audit", "decision_source_audit", "project_answer_snapshot", "writing")),
             NodeSpec("N6", version(*shared, "rendering.py", "source_format_rendering.py", "project_answers.py", "project_questions.py", "review_document.py",
                                     "business_writing.py", "operator_summary.py", "performance_conditions.py", "material_field_review.py",
                                     "signing_review.py", "review_source_context.py", "material_source_review.py",
                                     "material_recall.py"), render,
                      config_keys=("document_style", "review_document_mode", "material_field_review",
                                   "reading", "run_purpose"))]
    if config.get("pipeline", "prepared") == "automatic":
        from .chain import intake_nodes
        nodes = intake_nodes(root, version, config, legacy_sources=legacy_sources) + nodes[1:]
    elif config.get("pipeline", "prepared") != "prepared":
        raise PipelineFailure("PIPELINE_MODE_INVALID")
    # Older reading checkpoints and their original OCR evidence stay valid.
    # The business nodes record actions only when their handlers really execute.
    recorder_version = version("decision_trace.py")
    nodes = [NodeSpec(node.key, digest([node.version, recorder_version]), observed_handler(node.handler), node.config_keys)
             if node.key in {"N2", "N3", "N4", "N5", "N6"} else node for node in nodes]
    if config.get("review_before_writing"):
        from .project_review import ProjectReviewExecutor
        executor = ProjectReviewExecutor(root, nodes, execution_config=config, prepare_new_config=prepare_new_config)
    else:
        executor = Executor(root, nodes, execution_config=config, prepare_new_config=prepare_new_config)
    if frozen_state is not None:
        # A release-reissue child records the historical producer identities of
        # the checkpoints it reuses; rebuilding them here keeps resume, step and
        # publication checks identical to the admission decision.
        from .release_reissue import inherited_prefix_from_state
        if prefix := inherited_prefix_from_state(frozen_state):
            executor.apply_inherited_prefix(prefix)
    return executor
