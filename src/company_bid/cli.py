"""One local entry point for automatic bids, prepared fixtures and library jobs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

from .pipeline import build_executor
from .provider import ProviderFailure
from .storage import LocalStore, atomic_json, digest


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def safe_summary(state):
    summary = {key: state.get(key) for key in ("run_id", "status", "parent_run_id", "fork_from_node", "cursor", "error_code", "artifact_scope", "observability", "call_budget") if key in state}
    if state.get("error_code"):
        summary["error_type"] = state.get("error_type")
    return summary


def parser():
    command = argparse.ArgumentParser(description="Local full-chain/document/library executor; PostgreSQL Worker follows in M2")
    command.add_argument("--root", type=Path, default=Path(".local/runtime"))
    command.add_argument("--config", type=Path, help="non-secret execution config JSON; secrets only in environment")
    command.add_argument("--credential-file", type=Path, help="optional local untracked key file; never serialized into run config")
    actions = command.add_subparsers(dest="command", required=True)
    create = actions.add_parser("create")
    create.add_argument("--input", type=Path, required=True)
    create.add_argument("--proposals", type=Path)
    create.add_argument("--recorded-candidates", type=Path, help="explicit offline JSON candidates bound to request hashes")
    create.add_argument("--stop-after", choices=[*[f"N{i}" for i in range(7)], "LIBRARY"])
    create.add_argument("--queue-only", action="store_true")
    create.add_argument("--review-before-writing", action="store_true",
                        help="pause after planning when this tender needs project decisions")
    actions.add_parser("project-questions").add_argument("run_id")
    answer = actions.add_parser("apply-project-answers")
    answer.add_argument("run_id")
    answer.add_argument("--input", type=Path, required=True, help="completed copy of the exported project questions")
    answer.add_argument("--payment-proof", type=Path, help="one project-specific original PNG or JPEG")
    answer.add_argument("--queue-only", action="store_true")
    for action in ("resume", "step"):
        item = actions.add_parser(action)
        item.add_argument("run_id")
        item.add_argument("--stop-after", choices=[*[f"N{i}" for i in range(7)], "LIBRARY"], required=action == "step")
    fork = actions.add_parser("rerun")
    fork.add_argument("run_id")
    fork.add_argument("--from-node", choices=[*[f"N{i}" for i in range(7)], "LIBRARY"], required=True)
    fork.add_argument("--input", type=Path)
    fork.add_argument("--proposals", type=Path)
    fork.add_argument("--recorded-candidates", type=Path)
    fork.add_argument("--reuse-ancestor-model-responses", action="store_true",
                      help="bind the standard fork to authenticated paid responses from the same-input lineage")
    fork.add_argument("--allow-deepseek-balance-reissue", metavar="ORIGINAL_CALL_ID",
                      help="after funding is restored, authorize one reissue of a verified official insufficient-balance refusal")
    release = actions.add_parser("release-package", help="record the facts a later N6-only reissue must re-verify")
    release.add_argument("run_id")
    release.add_argument("--output", type=Path, required=True)
    release.add_argument("--entry", choices=["cli", "platform"], default="cli",
                         help="which natural manifest to certify; both bind the same renderer")
    reissue = actions.add_parser("release-reissue", help="re-run only N6 from an admitted release package")
    reissue.add_argument("run_id")
    reissue.add_argument("--package", type=Path, required=True)
    reissue.add_argument("--field-review", type=Path,
                         help="controlled field-review receipt consumed by this render")
    reissue.add_argument("--queue-only", action="store_true")
    for action in ("inspect", "result", "diagnostic-result", "repair", "diagnose"):
        actions.add_parser(action).add_argument("run_id")
    decisions = actions.add_parser("decisions", help="verify decision evidence and find an exact business ID")
    decisions.add_argument("run_id")
    decisions.add_argument("--subject", help="exact requirement, block, section, issue, or bookmark ID")
    decisions.add_argument("--rule", help="exact decision rule to select")
    compare = actions.add_parser("diff")
    compare.add_argument("old_run")
    compare.add_argument("new_run")
    sample = actions.add_parser("sample")
    sample.add_argument("--directory", type=Path, default=Path(".local/synthetic"))
    return command


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "sample":
            from .sample import create_synthetic_sample
            sample = create_synthetic_sample(args.directory)
            atomic_json(args.directory / "prepared.json", sample.model_dump(mode="json"))
            print(json.dumps({"prepared": str(args.directory / "prepared.json"), "synthetic": True}))
            return 0
        config = read_json(args.config) if args.config else {"provider": {"mode": "prepared"}, "debug_capture": True}
        frozen_run_id = None
        if args.command in ("project-questions", "apply-project-answers", "resume", "step"):
            frozen_run_id = args.run_id
            frozen = LocalStore(args.root).read_state(args.run_id)["execution_config"]
            if args.config is None:
                config = frozen
            else:
                for key in ("review_before_writing", "project_answer_snapshot"):
                    if key in frozen:
                        config.setdefault(key, frozen[key])
            if args.command in ("project-questions", "apply-project-answers") and config != frozen:
                raise ProviderFailure("PROJECT_REVIEW_CONFIG_CHANGED")
        if args.command in ("inspect", "result", "diagnostic-result") and args.config is None:
            frozen_run_id = args.run_id
            config = LocalStore(args.root).read_state(args.run_id)["execution_config"]
        if args.command == "rerun":
            frozen = LocalStore(args.root).read_state(args.run_id)["execution_config"]
            if args.config is None:
                config = dict(frozen)
            from .local_model_response_reuse import BALANCE_REISSUE_KEY, CONFIG_KEY, balance_reissue_approval, frozen_policy
            config.pop(BALANCE_REISSUE_KEY, None)
            if args.reuse_ancestor_model_responses or args.allow_deepseek_balance_reissue:
                config[CONFIG_KEY] = frozen_policy()
            if config.get(CONFIG_KEY) and (args.input or args.from_node == "N0"):
                raise ProviderFailure("LOCAL_MODEL_REUSE_SAME_INPUT_REQUIRED")
            if args.allow_deepseek_balance_reissue:
                config[BALANCE_REISSUE_KEY] = balance_reissue_approval(
                    LocalStore(args.root), args.run_id, args.allow_deepseek_balance_reissue, args.from_node)
            if args.from_node in ("N4", "N5", "N6"):
                if ("project_answer_snapshot" in config and
                        config["project_answer_snapshot"] != frozen.get("project_answer_snapshot")):
                    raise ProviderFailure("PROJECT_REVIEW_STALE_DECISION")
                for key in ("review_before_writing", "project_answer_snapshot"):
                    if key in frozen:
                        config.setdefault(key, frozen[key])
            else:
                config.pop("project_answer_snapshot", None)
        if args.command == "create" and args.review_before_writing:
            config = {**config, "review_before_writing": True}
        if args.command == "diagnose":
            from .diagnostics import inspect_diagnostics
            report = inspect_diagnostics(args.root, args.run_id)
            target = args.root / "diagnostics" / f"{args.run_id}-{uuid.uuid4().hex}.json"
            atomic_json(target, report)
            print(json.dumps({"diagnostics": str(target.resolve()), "evidence_status": report["evidence_status"],
                              "gap_count": len(report["gaps"]), "actual_call_attempts": report["actual_call_attempts"],
                              "deepseek_ocr_actual_attempts": report["deepseek_ocr_actual_attempts"],
                              "deepseek_ocr_failed_attempts": report["deepseek_ocr_failed_attempts"],
                              "actual_local_ocr_attempts": report["actual_local_ocr_attempts"],
                              "local_ocr_completed_attempts": report["local_ocr_completed_attempts"],
                              "local_ocr_failed_attempts": report["local_ocr_failed_attempts"]}))
            return 0
        if args.command == "decisions":
            from .decision_inspection import inspect_decisions
            report = inspect_decisions(LocalStore(args.root), args.run_id, subject=args.subject, rule=args.rule)
            target = args.root / "diagnostics" / f"{args.run_id}-decisions-{uuid.uuid4().hex}.json"
            atomic_json(target, report)
            print(json.dumps({"report": str(target.resolve()), "matched": len(report["rows"])}))
            return 0
        if args.credential_file:
            auth_env = config.get("provider", {}).get("auth_env", "COMPANY_BID_API_KEY")
            ocr = config.get("ocr")
            if (isinstance(ocr, dict) and ocr.get("engine") == "deepseek_ocr" and
                    config.get("provider", {}).get("mode") == "prepared"):
                auth_env = ocr.get("auth_env", "COMPANY_BID_DEEPSEEK_API_KEY")
            if not auth_env.startswith("COMPANY_BID_"):
                raise ProviderFailure("LOCAL_CREDENTIAL_ENV_PREFIX_REQUIRED")
            secret = args.credential_file.read_text(encoding="utf-8").strip()
            if not secret or "\n" in secret or len(secret) > 512:
                raise ProviderFailure("LOCAL_CREDENTIAL_INVALID")
            os.environ[auth_env] = secret
        executor = build_executor(args.root, config, frozen_run_id=frozen_run_id)
        input_key = {"automatic": "manifest", "library": "library_input"}.get(config.get("pipeline"), "prepared")
        if args.command == "project-questions":
            from .project_review import export_review
            print(json.dumps(export_review(executor, args.run_id), ensure_ascii=False))
            return 0
        if args.command == "apply-project-answers":
            from .project_review import submit_answers
            child_id, config = submit_answers(executor, args.run_id, read_json(args.input), args.payment_proof)
            executor = build_executor(args.root, config)
            result = executor.inspect(child_id) if args.queue_only else executor.execute(child_id)
        elif args.command == "create":
            initial = {input_key: read_json(args.input),
                       "proposals": read_json(args.proposals) if args.proposals else {}}
            if args.recorded_candidates:
                initial["recorded_candidates"] = read_json(args.recorded_candidates)
            run_id = executor.create_run(initial)
            result = executor.inspect(run_id) if args.queue_only else executor.execute(run_id, stop_after=args.stop_after)
        elif args.command in ("resume", "step"):
            from .local_model_response_reuse import bind_local_model_response_reuse
            bind_local_model_response_reuse(executor, args.run_id)
            result = executor.resume(args.run_id, stop_after=args.stop_after)
        elif args.command == "rerun":
            initial = None
            if args.input or args.proposals or args.recorded_candidates:
                if args.from_node != ("LIBRARY" if input_key == "library_input" else "N0"):
                    raise ProviderFailure("CHANGED_PREPARED_INPUT_REQUIRES_N0")
                if not args.input:
                    raise ProviderFailure("PREPARED_INPUT_REQUIRED")
                initial = {input_key: read_json(args.input),
                           "proposals": read_json(args.proposals) if args.proposals else {}}
                if args.recorded_candidates:
                    initial["recorded_candidates"] = read_json(args.recorded_candidates)
            run_id = executor.fork(args.run_id, args.from_node, initial_input=initial)
            result = executor.inspect(run_id)
        elif args.command == "repair":
            run_id = executor.repair(args.run_id)
            result = executor.inspect(run_id)
        elif args.command == "release-package":
            from .release_reissue import build_package
            state = LocalStore(args.root).read_state(args.run_id)
            if args.entry == "platform":
                from .platform.engine import Engine
                manifest = Engine(None, args.root, backend="deepseek")._executor(
                    LocalStore(args.root), state["execution_config"])._manifest()
            else:
                manifest = build_executor(args.root, state["execution_config"])._manifest()
            package = build_package(LocalStore(args.root), args.run_id, manifest)
            atomic_json(args.output, package)
            print(json.dumps({"package": str(args.output.resolve()), "package_sha256": package["package_sha256"],
                              "parent_run": package["parent"]["run_id"], "parent_state_sha256":
                              package["parent"]["state_sha256"], "n6_version": package["render"]["current_version"],
                              "code": package["code"]}, ensure_ascii=False))
            return 0
        elif args.command == "release-reissue":
            from .release_reissue import (external_call_events, load_package, record_for_child, verify_package)
            store = LocalStore(args.root)
            parent = store.read_state(args.run_id)
            package = load_package(args.package)
            builder = build_executor(args.root, parent["execution_config"])
            verified = verify_package(store, package, builder._manifest())
            child_config = dict(parent["execution_config"])
            child_config.pop("release_reissue", None)
            receipt = None
            if args.field_review:
                from .material_field_review import validate as validate_field_review
                receipt = read_json(args.field_review)
                validate_field_review(receipt)  # fail before a child exists; the renderer consumes the raw record
                child_config["material_field_review"] = [*child_config.get("material_field_review", ()), receipt]
            record = record_for_child(verified, field_review_sha256=(digest(receipt) if receipt else None))
            child_config["release_reissue"] = record
            reissue_executor = build_executor(args.root, child_config)
            reissue_executor.apply_inherited_prefix(verified["inherited_prefix"])
            child_id = reissue_executor.fork(args.run_id, "N6", execution_config=child_config,
                                             prefix_manifest=parent["node_manifest"])
            child = store.read_state(child_id)
            child["fork_reason"] = "release_reissue"
            child["release_reissue"] = record
            store.write_state(child)
            if args.queue_only:
                result = reissue_executor.inspect(child_id)
            else:
                resumed = build_executor(args.root, child_config, frozen_run_id=child_id)
                result = resumed.execute(child_id)
            events = external_call_events(store.run_dir(child_id))
            print(json.dumps({"parent_run_id": args.run_id, "run_id": child_id,
                              "fork_from_node": "N6", "status": result.get("status"),
                              "n6_version": record["render_version"],
                              "package_sha256": record["package_sha256"],
                              "external_call_events": events}, ensure_ascii=False))
            return 1 if result.get("status") == "failed" else 0
        elif args.command == "diff":
            # Detailed diff is controlled content, not ordinary terminal logs.
            report = executor.diff(args.old_run, args.new_run)
            target = args.root / "comparisons" / f"{args.old_run}-{args.new_run}.json"
            atomic_json(target, report)
            print(json.dumps({"comparison": str(target.resolve())}))
            return 0
        elif args.command in ("result", "diagnostic-result"):
            state = executor.inspect(args.run_id)
            if state["status"] != "succeeded":
                raise ProviderFailure("RUN_NOT_PUBLISHED")
            output = executor.output(args.run_id)
            diagnostic = executor.artifact_scope(args.run_id) == "diagnostic"
            if args.command == "result" and diagnostic:
                raise ProviderFailure("DIAGNOSTIC_RESULT_NOT_PUBLISHED")
            if args.command == "diagnostic-result":
                if (not diagnostic or output.get("publication_status") != "diagnostic_only" or "files" in output or
                        not isinstance(output.get("diagnostic_files"), dict)):
                    raise ProviderFailure("RUN_NOT_DIAGNOSTIC_RESULT")
                print(json.dumps({"run_id": args.run_id, "publication_status": "diagnostic_only",
                    "diagnostic_files": {k: {**v, "path": str(args.root.resolve() / v["path"])}
                                         for k, v in output["diagnostic_files"].items()},
                    "generation_mode": output["generation_mode"]}, ensure_ascii=False))
                return 0
            if state["execution_config"].get("pipeline") == "library":
                print(json.dumps({"run_id": args.run_id, "snapshot_id": output["snapshot_id"], "library_status": output["status"],
                                  "counts": output["counts"], "snapshot_path": str(args.root.resolve() / output["snapshot_artifact"]["path"])}, ensure_ascii=False))
                return 0
            print(json.dumps({"run_id": args.run_id, "files": {k: {**v, "path": str(args.root.resolve() / v["path"])} for k, v in output["files"].items()}, "generation_mode": output["generation_mode"]}, ensure_ascii=False))
            return 0
        else:
            result = executor.inspect(args.run_id)
        summary = safe_summary(result)
        if (config.get("review_before_writing") and result.get("status") == "paused_debug"
                and result.get("cursor") == 4 and args.command in ("create", "resume", "step")):
            from .project_review import export_review
            summary.update(export_review(executor, result["run_id"]))
        print(json.dumps(summary, ensure_ascii=False))
        return 1 if result.get("status") == "failed" else 0
    except Exception as error:
        # Never echo source text, schema inputs, provider bodies or secrets.
        code = getattr(error, "error_code", getattr(error, "code", "COMMAND_FAILED"))
        print(json.dumps({"error_code": code, "error_type": type(error).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

