"""Lease-bound execution of the two-document business draft workflow."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from hashlib import file_digest, sha256
from importlib import import_module
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import subprocess
import sys
import time
import unicodedata
from uuid import uuid4

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from ..deepseek_pricing import DEEPSEEK_PRICING_SOURCE, deepseek_cost_cny, legacy_usd_to_peak_cny
from ..material_deepseek_ocr import PAGE_PRICE_CNY
from ..provider import ProviderFailure
from ..storage import _sync_directory, digest
from .quotas import RunBudget, work_slot
from .semi_finished_inputs import freeze_inputs, proof_groups, verified_cards, write_binding, write_json_binding
from .semi_finished_process import run_process, wait_for_parent
from .store import DOCX_MEDIA_TYPE
from .tender_ocr import ocr_run_reserve


_RELEASE = re.compile(r"[0-9a-f]{64}\Z")
_DOCUMENTS = {"bid_docx": ("bid.docx", "投标文件.docx"), "issues_docx": ("issues.docx", "待办与风险清单.docx")}
_SCHEMA = "bid.semi-finished-release.v1"
_OFFICIAL_SDK = "0.2.2-rc.5"
_KEY_ENV = "COMPANY_BID_DEEPSEEK_API_KEY"
_SDK_MAX_SECONDS = 1500
_OFFLINE_MAX_SECONDS = 900
_SDK_TECH_L1_MAX_SECONDS = 1800
SDK_MAX_ESTIMATED_USD = Decimal("1.00")
SDK_TECH_L1_MAX_ESTIMATED_USD = Decimal("2.00")
_SDK_HARD_MAX_USD = Decimal("2.50")
SDK_MAX_TRANSIENT_FAILURES = 3
_SDK_SETTLE_RESERVE_SECONDS = 20.0
_SDK_BOUNDED_STOP_ERRORS = {
    "cost_limit": "SEMI_FINISHED_SDK_BUDGET_EXHAUSTED",
    "call_limit": "SEMI_FINISHED_SDK_CALL_LIMIT",
    "wall_clock": "SEMI_FINISHED_TIME_LIMIT",
    "in_flight_at_deadline": "SEMI_FINISHED_TIME_LIMIT",
    "transient_retry_limit": "SEMI_FINISHED_SDK_RETRY_EXHAUSTED",
    "publish_limit": "SEMI_FINISHED_SDK_PUBLISH_LIMIT",
    "publish_internal_error": "SEMI_FINISHED_SDK_INTERNAL_TOOL_ERROR",
    "input_context_limit": "SEMI_FINISHED_SDK_CONTEXT_LIMIT",
}
_WORK_ID_RE = re.compile(r"[0-9a-f]{24}\Z")
VALID_WRITE_SCOPES = ("business_only", "business_plus_tech_l1")


def _resolve_write_scope(config: dict | None) -> str:
    value = (config or {}).get("write_scope")
    return value if value in VALID_WRITE_SCOPES else "business_only"


def _sdk_effort() -> str:
    raw = os.environ.get("COMPANY_BID_SEMI_FINISHED_EFFORT", "low").strip().lower()
    return raw if raw in {"low", "medium"} else "low"


def _sdk_time_limit_seconds(write_scope: str) -> int:
    default = _SDK_TECH_L1_MAX_SECONDS if write_scope == "business_plus_tech_l1" else _SDK_MAX_SECONDS
    raw = os.environ.get("COMPANY_BID_SEMI_FINISHED_SDK_SECONDS", "").strip()
    if raw:
        try:
            val = int(raw)
            if 60 <= val <= 3600:
                return val
        except ValueError:
            pass
    return default


def _sdk_cost_ceiling_usd(write_scope: str) -> Decimal:
    default = SDK_TECH_L1_MAX_ESTIMATED_USD if write_scope == "business_plus_tech_l1" else SDK_MAX_ESTIMATED_USD
    raw = os.environ.get("COMPANY_BID_SEMI_FINISHED_MAX_USD", "").strip()
    if raw:
        try:
            val = Decimal(raw)
            if val.is_finite() and Decimal("0.05") <= val <= _SDK_HARD_MAX_USD:
                return val
        except Exception:
            pass
    return default


def _wps_required() -> bool:
    return os.environ.get("COMPANY_BID_WPS_REQUIRED", "0").strip().lower() in {"1", "true", "yes"}


def _probe_wps_availability(preview, store_root: Path, run_id: str, *, context_label: str) -> tuple[bool, str | None]:
    """Probe WPS COM/remote node; degrade cleanly when unavailable unless COMPANY_BID_WPS_REQUIRED=1."""
    from .semi_finished_progress import write_milestone

    try:
        preview.preflight_wps()
        return True, None
    except preview.PreviewError as exc:
        reason = getattr(exc, "refresh_error_reason", None) or "wps_unavailable"
        degradable = (
            not _wps_required()
            and hasattr(preview, "is_wps_degradable_reason")
            and preview.is_wps_degradable_reason(reason)
        )
        if degradable:
            write_milestone(
                store_root,
                run_id,
                stage=1,
                phase="freezing",
                detail=(
                    f"WPS 刷域节点暂不可用，已切换为降级交付模式"
                    f"（正常执行{context_label}并输出可编辑 Word，交标前请在本地 WPS 或交标工具一键刷新目录与页码）。"
                ),
                record_event=True,
            )
            return False, reason
        write_milestone(
            store_root,
            run_id,
            stage=1,
            phase="failed",
            detail=f"WPS 刷域前置检查未通过，已停止{context_label}。",
            refresh_error_reason=reason,
        )
        raise RefreshFailure("SEMI_FINISHED_REFRESH_PREFLIGHT_FAILED", reason) from exc


class _PublishLimitSettled(ProviderFailure):
    def __init__(self, summary: dict):
        super().__init__("SEMI_FINISHED_SDK_PUBLISH_LIMIT")
        self.summary = summary


class _TimeLimitDraftSettled(ProviderFailure):
    def __init__(self, summary: dict):
        super().__init__("SEMI_FINISHED_TIME_LIMIT")
        self.summary = summary


class RefreshFailure(ProviderFailure):
    def __init__(self, code: str, reason: str):
        super().__init__(code)
        self.reason = reason


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def harness_dir() -> Path:
    source = Path(__file__).resolve().parents[3] / "experiments" / "deepseek_harness"
    if (source / "server.py").is_file():
        return source
    spec = find_spec("deepseek_harness")
    for directory in spec.submodule_search_locations if spec else ():
        path = Path(directory)
        if (path / "server.py").is_file():
            return path
    raise ProviderFailure("SEMI_FINISHED_HARNESS_UNAVAILABLE")


def _harness_module(name):
    package = harness_dir()
    if find_spec("deepseek_harness") is None:
        sys.path.append(str(package.parent))
    return import_module("deepseek_harness." + name)


def package_index_class():
    return _harness_module("package_index").PackageIndex


def archive_summary(manifest, cards=None) -> dict:
    groups, images = proof_groups(manifest["sources"], manifest.get("attachments", []))
    overlays = verified_cards(cards, groups, images)
    cls = package_index_class()
    return cls({row["group_id"]: row for row in groups}, {row["evidence_id"]: row for row in images},
               verified_cards=overlays).summary()


def runner_fingerprint() -> str:
    root = harness_dir()
    source = Path(__file__).resolve().parent
    paths = [source / name for name in (
        "semi_finished_runner.py", "semi_finished_inputs.py", "semi_finished_process.py", "semi_finished_revise.py",
        "protected_pricing.py", "pdf_embedded.py", "tender_embedded_intake.py", "uploads.py",
        "tender_ocr.py", "tender_ocr_recovery.py", "tender_ocr_overrides.py", "tender_file_roles.py",
        "writing_habits.py", "letter_templates.py")]
    paths.extend(root / name for name in (
        "server.py", "draft.py", "clean_room.py", "preview.py", "wps_export.ps1", "guardrail.py", "knowledge.py",
        "freeze_blind.py", "package_index.py", "business-semi-finished.zh.md", "business-tech-l1-semi-finished.zh.md",
        "runner/run_sdk.py", "runner/verify-wire.mjs", "runner/budget-v3.mjs", "runner/settled-usage.mjs",
        "runner/settle-platform.mjs"))
    paths.extend(source.parent / name for name in ("rendering.py", "intake.py", "evidence.py", "tender_xlsx.py",
                                                   "material_deepseek_ocr.py", "material_ocr_quality.py", "embeddings.py",
                                                   "archive_personnel.py"))
    return digest([[path.name, _hash(path)] for path in paths])


def sdk_configuration() -> dict:
    """Freeze the selected installed SDK entry and Node, without credentials."""
    try:
        node = Path(os.environ["COMPANY_BID_SEMI_FINISHED_NODE"]).resolve(strict=True)
        cli = Path(os.environ["COMPANY_BID_SEMI_FINISHED_DSH_CLI"]).resolve(strict=True)
        package_path = cli.parents[1] / "package.json"
        package = _json(package_path)
        if (package["name"] != "@deepseek-ai/dsh" or package["version"] != _OFFICIAL_SDK
                or cli.parts[-2:] != ("lib", "bin.js") or not node.is_file()):
            raise ValueError
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR") if name in os.environ}
        version = subprocess.run([str(node), "--version"], cwd=node.parent, env=env, timeout=5, check=True,
                                 capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        runtime = re.fullmatch(rb"v(\d+)\.(\d+)\.\d+\s*", version.stdout)
        if not runtime or tuple(map(int, runtime.groups())) < (24, 9):
            raise ValueError
        return {"node": str(node), "node_sha256": _hash(node), "cli": str(cli), "cli_sha256": _hash(cli),
                "package_sha256": _hash(package_path), "version": _OFFICIAL_SDK,
                "provider": "deepseek-official", "model": "deepseek-flash", "effort": _sdk_effort()}
    except (OSError, ValueError, IndexError, KeyError, TypeError, subprocess.SubprocessError):
        raise ProviderFailure("SEMI_FINISHED_SDK_CONFIGURATION_INVALID") from None


def _environment(harness: Path) -> dict:
    from ..embeddings import EMBEDDING_ENV

    names = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "ProgramFiles",
             "ProgramFiles(x86)", "ProgramW6432", "PATH", "LANG", "LC_ALL", "TZ",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", *EMBEDDING_ENV,
             "COMPANY_BID_EMBEDDING_PROVIDER", "COMPANY_BID_DASHSCOPE_KEY_FILE",
             "COMPANY_BID_DASHSCOPE_API_KEY", "COMPANY_BID_HARNESS_LIGHT_SEARCH",
             "COMPANY_BID_WPS_REMOTE_URL", "COMPANY_BID_WPS_REMOTE_TOKEN",
             "COMPANY_BID_WPS_REMOTE_TIMEOUT", "COMPANY_BID_WPS_REQUIRED")
    env = {key: os.environ[key] for key in names if key in os.environ}
    if key_file := env.get("COMPANY_BID_DASHSCOPE_KEY_FILE"):
        env["COMPANY_BID_DASHSCOPE_KEY_FILE"] = str(Path(key_file).resolve())
    # There is no inherited model tool, proxy, OCR, custom Node preload or
    # Python module path. The child can import our checked-out or installed code.
    env.update(PYTHONPATH=os.pathsep.join((str(Path(__file__).resolve().parents[2]), str(harness.parent))),
               PYTHONUTF8="1", PYTHONNOUSERSITE="1")
    return env


def _credential() -> str:
    token = os.environ.get(_KEY_ENV)
    if not token and (name := os.environ.get("COMPANY_BID_SEMI_FINISHED_KEY_FILE")):
        try:
            with Path(name).open("rb") as secret:
                token = secret.read(4097).decode("utf-8-sig").strip()
        except (OSError, ValueError):
            token = None
    if not token or len(token) > 4096 or re.fullmatch(r"\S+", token) is None:
        raise ProviderFailure("SEMI_FINISHED_SDK_CREDENTIAL_UNAVAILABLE")
    return token


def _ocr_credential() -> str:
    try:
        return _credential()
    except ProviderFailure:
        raise ProviderFailure("MATERIAL_OCR_CREDENTIAL_MISSING") from None


def _acquire_purchase_intent(ctx, guard):
    """Never buy a second fresh SDK turn following a Worker recovery."""
    path = ctx.executor.store.root / "runs" / ctx.run_id
    guard()
    try:
        write_json_binding(path, "semi-finished-sdk-intent.private.json", {"attempt_id": ctx.attempt_id})
    except FileExistsError:
        raise ProviderFailure("SEMI_FINISHED_SDK_ALREADY_ATTEMPTED") from None


def _work_directory(ctx):
    # SDK session and release paths add their own long IDs. Keep the entire
    # child workspace within the controlled store without repeating its run,
    # attempt and lease identities as three nested directory names.
    identifier = digest([ctx.run_id, ctx.attempt_id])[:24]
    work = ctx.executor.store.root / "dsh" / identifier
    work.mkdir(mode=0o700, parents=True)
    return work


def _reserve_after_failure(session, work):
    """Keep unconfirmed purchases on the reservation upper bound after abort."""
    try:
        with (session / "reservations.jsonl").open(encoding="utf-8") as ledger:
            lines = ledger.readlines()
        reservations = [json.loads(line) for line in lines if line.endswith("\n")]
        evidence = {
            "ledger_status": "partial" if lines and not lines[-1].endswith("\n") else "readable",
            "recorded_reservation_count": len(reservations),
            "recorded_reservation_total_usd": sum(row["reserved_nanos"] for row in reservations) / 1_000_000_000,
        }
    except (OSError, ValueError, KeyError, TypeError):
        evidence = {"ledger_status": "unavailable"}
    try:
        write_json_binding(work, "settlement-conservative.private.json", {
            "status": "run_ceiling_retained", **evidence,
        })
    except OSError:
        # The original ledger and its durable per-call reservations remain.
        pass


def _verify_sdk_configuration(ctx):
    sdk = sdk_configuration()
    if ctx.execution_config.get("semi_finished_sdk") != sdk:
        raise ProviderFailure("SEMI_FINISHED_SDK_CONFIGURATION_CHANGED")
    return sdk


def _sdk_runner(ctx, work, manifest, output, harness, env, budget, guard, deadline, *,
                credential=None, ocr_reserved=Decimal(0), prompt_path: Path | None = None,
                write_scope: str | None = None, wps_available: bool = True,
                wps_degraded_reason: str | None = None):
    effective_scope = _resolve_write_scope(getattr(ctx, "execution_config", None)) if write_scope is None else (
        write_scope if write_scope in VALID_WRITE_SCOPES else "business_only"
    )
    cost_ceiling = min(_sdk_cost_ceiling_usd(effective_scope), budget.max_estimated_usd - ocr_reserved)
    if budget.max_model_calls < 1 or cost_ceiling <= 0:
        raise ProviderFailure("SEMI_FINISHED_SDK_BUDGET_EXHAUSTED")
    sdk = _verify_sdk_configuration(ctx)
    effort = sdk.get("effort") if isinstance(sdk, dict) and sdk.get("effort") in {"low", "medium"} else _sdk_effort()
    if credential is None:
        credential = _credential()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")
    # Stop the SDK meter before its hard process deadline so a graceful
    # wall_clock stop can settle the ledger and publish a saved draft.
    meter_remaining = max(0.0, remaining - _SDK_SETTLE_RESERVE_SECONDS)
    meter = write_json_binding(work, "meter-config.private.json", {
        "deadline": int((time.time() + meter_remaining) * 1000), "max_calls": budget.max_model_calls,
        "limit_nanos": int(cost_ceiling * 1_000_000_000), "max_transient_failures": SDK_MAX_TRANSIENT_FAILURES,
        "max_publish_attempts": 3,
        "output": str(output),
    })
    session_id = "platform-" + uuid4().hex
    sdk_output = work / "sdk"
    session = sdk_output / "sessions" / session_id
    selected_prompt = prompt_path if prompt_path is not None else (
        harness / ("business-tech-l1-semi-finished.zh.md" if effective_scope == "business_plus_tech_l1"
                   else "business-semi-finished.zh.md"))
    command = [sys.executable, "-B", "-m", __name__, "sdk", str(harness / "runner/run_sdk.py"),
               "--engine", str(sdk_output), "--node", sdk["node"], "--cli", sdk["cli"], "--key-env", _KEY_ENV,
               "--mcp-command", sys.executable, "--mcp-arg=-B", f"--mcp-arg={harness / 'server.py'}",
               "--mcp-arg=--manifest", f"--mcp-arg={manifest['path']}",
               "--mcp-arg=--output", f"--mcp-arg={output}", "--mcp-arg=--mode", "--mcp-arg=semi-finished",
               "--mcp-arg=--write-scope", f"--mcp-arg={effective_scope}",
               "--session-id", session_id, "--effort", effort, "--platform-budget", meter["path"],
               "--prompt", str(selected_prompt)]
    # The shared model slot prevents a separate platform model job from
    # bypassing configured concurrency while this bounded SDK turn runs.
    quota = getattr(ctx.executor.store, "quota", None)
    sdk_env = {**env, _KEY_ENV: credential, "DSH_BID_WRITE_SCOPE": effective_scope,
               "DSH_WPS_AVAILABLE": "1" if wps_available else "0"}
    if not wps_available and wps_degraded_reason:
        sdk_env["DSH_WPS_DEGRADED_REASON"] = wps_degraded_reason
    store_root = getattr(getattr(ctx.executor, "store", None), "root", None)
    if store_root is not None:
        sdk_env["COMPANY_BID_M2_ROOT"] = str(Path(store_root).resolve())
    db_dsn = getattr(getattr(quota, "db", None), "_dsn", None) or os.environ.get("COMPANY_BID_M2_DSN")
    if db_dsn:
        sdk_env["COMPANY_BID_M2_DSN"] = db_dsn
    if ds_key := os.environ.get("COMPANY_BID_DASHSCOPE_API_KEY"):
        sdk_env["COMPANY_BID_DASHSCOPE_API_KEY"] = ds_key
    with work_slot("model", ctx=ctx, check=guard):
        _acquire_purchase_intent(ctx, guard)
        if quota:
            quota.db.reserve_sdk_budget(ctx.executor.store.claim, cost_ceiling)
        try:
            returncode = run_process(command, cwd=work, env=sdk_env,
                                     stdout_path=work / "sdk-stdout.private.log", stderr_path=work / "sdk-stderr.private.log",
                                     guard=guard, deadline=deadline, gated=True)
        except Exception:
            _reserve_after_failure(session, work)
            raise
    settlement_file = work / "settlement.private.json"
    try:
        checked = run_process([sdk["node"], str(harness / "runner/settle-platform.mjs"), str(session)], cwd=work, env=env,
                              stdout_path=settlement_file, stderr_path=work / "settlement-stderr.private.log",
                              guard=guard, deadline=deadline)
    except Exception:
        _reserve_after_failure(session, work)
        raise
    if checked:
        _reserve_after_failure(session, work)
        raise ProviderFailure("SEMI_FINISHED_SDK_LEDGER_INVALID")
    try:
        summary = _json(settlement_file)
        cost = Decimal(str(summary["estimated_cost_usd"]))
        max_admission = Decimal(str(summary["maximum_admission_usd"]))
        unknown_calls = int(summary["unknown_usage_calls"])
        ambiguous_transient = int(summary.get("ambiguous_transient_calls", 0))
        transient_retries = int(summary.get("transient_retry_calls", ambiguous_transient))
        unbilled_transient = int(summary.get("unbilled_transient_calls", 0))
        in_flight = int(summary.get("in_flight_calls", 0))
        unreserved = int(summary.get("unreserved_calls", 0))
        unstarted = int(summary["unstarted_reservations"])
        provider_calls = int(summary["provider_calls"])
        stop_reason = summary.get("budget_stop_reason")
        turn_error = summary.get("turn_error_code")
        over_reservation = bool(summary["over_reservation"])
        ledger_mismatch = bool(summary.get("ledger_mismatch", False))
        bounds_ok = (not over_reservation and not ledger_mismatch
                     and unstarted == 0 and in_flight == 0 and unreserved == 0
                     and cost.is_finite() and max_admission.is_finite()
                     and 0 <= cost <= max_admission <= cost_ceiling
                     and provider_calls <= budget.max_model_calls)
        safe = (bounds_ok and summary["reconciled"] is True
                and unknown_calls == ambiguous_transient
                and 0 <= ambiguous_transient <= transient_retries <= SDK_MAX_TRANSIENT_FAILURES
                and not stop_reason)
        bounded_wall_clock = (stop_reason == "wall_clock" and bounds_ok
                              and summary["reconciled"] is True
                              and unknown_calls == 0 and ambiguous_transient == 0
                              and transient_retries == 0 and unbilled_transient == 0
                              and in_flight == 0 and unreserved == 0 and unstarted == 0
                              and not turn_error and provider_calls > 0)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        summary, bounds_ok, safe, stop_reason, turn_error, provider_calls = {}, False, False, None, None, 0
        bounded_wall_clock = False
    if bounded_wall_clock:
        if quota:
            quota.db.settle_sdk_budget(ctx.executor.store.claim, cost)
        raise _TimeLimitDraftSettled(summary)
    if not safe:
        bounded_error = _SDK_BOUNDED_STOP_ERRORS.get(stop_reason) if isinstance(stop_reason, str) else None
        if bounds_ok and bounded_error and summary["reconciled"] is True and unknown_calls == 0 and quota:
            quota.db.settle_sdk_budget(ctx.executor.store.claim, cost)
            if stop_reason == "publish_limit":
                raise _PublishLimitSettled(summary)
            raise ProviderFailure(bounded_error)
        _reserve_after_failure(session, work)
        if bounds_ok:
            if bounded_error:
                if stop_reason == "publish_limit" and summary["reconciled"] is True and unknown_calls == 0:
                    raise _PublishLimitSettled(summary)
                raise ProviderFailure(bounded_error)
            if not stop_reason and not summary.get("completed_turn") and turn_error:
                if turn_error == "MALFORMED_RESPONSE":
                    raise ProviderFailure("SEMI_FINISHED_SDK_MALFORMED_RESPONSE")
                if turn_error in ("RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT", "STREAM_CLOSED", "EMPTY_RESPONSE"):
                    raise ProviderFailure("SEMI_FINISHED_SDK_RETRY_EXHAUSTED")
                if turn_error in ("AUTH", "MISSING_CREDENTIAL", "INVALID_CREDENTIAL"):
                    raise ProviderFailure("SEMI_FINISHED_SDK_CREDENTIAL_UNAVAILABLE")
                if turn_error in ("QUOTA", "ACCOUNT_QUOTA"):
                    raise ProviderFailure("SEMI_FINISHED_SDK_PROVIDER_QUOTA")
                raise ProviderFailure("SEMI_FINISHED_SDK_TURN_FAILED")
        raise ProviderFailure("SEMI_FINISHED_SDK_LEDGER_INVALID")
    if returncode or not summary.get("completed_turn") or provider_calls < 1:
        _reserve_after_failure(session, work)
        raise ProviderFailure("SEMI_FINISHED_SDK_TURN_FAILED")
    if quota:
        quota.db.settle_sdk_budget(ctx.executor.store.claim, cost)
    return summary


def _cny_money_summary(money: dict, *, ocr_cny: Decimal = Decimal(0)) -> dict:
    """Project authoritative DeepSeek RMB cost & discount fields onto run summaries."""
    if "estimated_cost_cny" in money and money["estimated_cost_cny"] is not None:
        est_cny = Decimal(str(money["estimated_cost_cny"]))
        known_cny = Decimal(str(money.get("known_usage_cost_cny", est_cny)))
        peak_cny = Decimal(str(money.get("peak_list_cost_cny", known_cny)))
        off_saved = Decimal(str(money.get("off_peak_saved_cny", 0)))
        cache_saved = Decimal(str(money.get("cache_saved_cny", 0)))
        basis = str(money.get("pricing_basis") or "deepseek_official_cny_with_discounts")
    else:
        est_cny = legacy_usd_to_peak_cny(money.get("estimated_cost_usd", 0)) or Decimal(0)
        known_cny = legacy_usd_to_peak_cny(money.get("known_usage_cost_estimate_usd", 0)) or Decimal(0)
        peak_cny = known_cny
        off_saved = Decimal(0)
        cache_saved = Decimal(0)
        basis = "deepseek_official_cny_zero" if est_cny == 0 else "legacy_peak_conversion"
    return {
        "currency": "CNY",
        "pricing_source": str(money.get("pricing_source") or DEEPSEEK_PRICING_SOURCE),
        "pricing_basis": basis,
        "estimated_cost_cny": round(float(est_cny), 9),
        "known_usage_cost_cny": round(float(known_cny), 9),
        "peak_list_cost_cny": round(float(peak_cny), 9),
        "off_peak_saved_cny": round(float(off_saved), 9),
        "cache_saved_cny": round(float(cache_saved), 9),
        "peak_calls": int(money.get("peak_calls", 0)),
        "off_peak_calls": int(money.get("off_peak_calls", 0)),
        "cache_hit_tokens": int(money.get("cache_hit_tokens", 0)),
        "cache_miss_tokens": int(money.get("cache_miss_tokens", 0)),
        "output_tokens": int(money.get("output_tokens", 0)),
        "total_cost_cny": round(float(est_cny + ocr_cny), 9),
    }


_ROLES_ACCOUNTING_INVALID = "SEMI_FINISHED_TENDER_FILE_ROLES_ACCOUNTING_INVALID"
_ROLES_MONEY_TOLERANCE = Decimal("0.00000001")
_ROLES_USD_FIELDS = ("estimated_cost_usd", "known_usage_cost_estimate_usd", "unknown_reserved_usd")
_ROLES_CNY_FIELDS = ("estimated_cost_cny", "known_usage_cost_cny", "peak_list_cost_cny",
                     "off_peak_saved_cny", "cache_saved_cny")
_ROLES_COUNT_FIELDS = ("provider_calls", "known_usage_calls", "unknown_usage_calls",
                       "peak_calls", "off_peak_calls", "cache_hit_tokens", "cache_miss_tokens", "output_tokens")


def _strict_accounting_decimal(value, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID) from None
    if not parsed.is_finite() or parsed < 0:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    return parsed


def _strict_accounting_count(value, field: str) -> int:
    parsed = _strict_accounting_decimal(value, field)
    if parsed != parsed.to_integral_value():
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    return int(parsed)


def _tender_file_roles_accounting(roles_usage) -> dict | None:
    if roles_usage is None:
        return None
    if not isinstance(roles_usage, dict):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if not roles_usage:
        return None
    if "provider_calls" not in roles_usage:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    calls = _strict_accounting_count(roles_usage["provider_calls"], "provider_calls")
    if calls == 0:
        for field in _ROLES_USD_FIELDS + _ROLES_CNY_FIELDS + ("reserved_upper_usd",):
            if field in roles_usage and _strict_accounting_decimal(roles_usage[field], field) != 0:
                raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
        for field in _ROLES_COUNT_FIELDS[1:] + ("input_tokens", "total_tokens"):
            if field in roles_usage and _strict_accounting_count(roles_usage[field], field) != 0:
                raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
        return None
    for field in ("known_usage_calls", "unknown_usage_calls"):
        if field not in roles_usage:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    known = _strict_accounting_count(roles_usage["known_usage_calls"], "known_usage_calls")
    unknown = _strict_accounting_count(roles_usage["unknown_usage_calls"], "unknown_usage_calls")
    if known + unknown != calls:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    for field in _ROLES_USD_FIELDS + _ROLES_CNY_FIELDS:
        if field not in roles_usage:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    usd = {field: _strict_accounting_decimal(roles_usage[field], field) for field in _ROLES_USD_FIELDS}
    cny = {field: _strict_accounting_decimal(roles_usage[field], field) for field in _ROLES_CNY_FIELDS}
    if abs(usd["known_usage_cost_estimate_usd"] + usd["unknown_reserved_usd"] - usd["estimated_cost_usd"]) > _ROLES_MONEY_TOLERANCE:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if known == 0 and usd["known_usage_cost_estimate_usd"] != 0 or unknown == 0 and usd["unknown_reserved_usd"] != 0:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if abs(cny["estimated_cost_cny"] + cny["off_peak_saved_cny"] - cny["peak_list_cost_cny"]) > _ROLES_MONEY_TOLERANCE:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if cny["known_usage_cost_cny"] > cny["estimated_cost_cny"] + _ROLES_MONEY_TOLERANCE:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if unknown == 0 and abs(cny["estimated_cost_cny"] - cny["known_usage_cost_cny"]) > _ROLES_MONEY_TOLERANCE:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if known == 0 and cny["known_usage_cost_cny"] != 0:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    tier_counts = {}
    for field in ("peak_calls", "off_peak_calls"):
        if field in roles_usage:
            tier_counts[field] = _strict_accounting_count(roles_usage[field], field)
        elif known == 0:
            tier_counts[field] = 0
        else:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if tier_counts["peak_calls"] + tier_counts["off_peak_calls"] != known:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    tokens = {}
    for field in ("cache_hit_tokens", "cache_miss_tokens", "output_tokens"):
        if field in roles_usage:
            tokens[field] = _strict_accounting_count(roles_usage[field], field)
        elif known == 0:
            tokens[field] = 0
        else:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    reserved = usd["estimated_cost_usd"]
    if "reserved_upper_usd" in roles_usage:
        reserved = _strict_accounting_decimal(roles_usage["reserved_upper_usd"], "reserved_upper_usd")
        if reserved + _ROLES_MONEY_TOLERANCE < usd["estimated_cost_usd"]:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    basis = roles_usage.get("pricing_basis")
    if basis is not None and not isinstance(basis, str):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if not basis:
        basis = "deepseek_official_cny_with_discounts" if known else (
            "deepseek_official_cny_zero" if cny["estimated_cost_cny"] == 0 else "legacy_peak_conversion"
        )
    source = roles_usage.get("pricing_source")
    if source is not None and not isinstance(source, str):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    return {
        "provider_calls": calls,
        "known_usage_calls": known,
        "unknown_usage_calls": unknown,
        **usd,
        **cny,
        **tier_counts,
        **tokens,
        "reserved_upper_usd": reserved,
        "pricing_basis": basis,
        "pricing_source": source,
    }


def _deduct_tender_file_roles_budget(budget: RunBudget, accounting: dict | None) -> RunBudget:
    if accounting is None:
        return budget
    return RunBudget(
        max_model_calls=max(0, budget.max_model_calls - accounting["provider_calls"]),
        max_ocr_pages=budget.max_ocr_pages,
        max_estimated_usd=max(Decimal(0), budget.max_estimated_usd - accounting["estimated_cost_usd"]),
        max_execution_seconds=budget.max_execution_seconds,
    )


def _merge_tender_file_roles_money(money: dict, accounting: dict | None) -> dict:
    if accounting is None:
        return money
    merged = dict(money)

    def base_decimal(key: str) -> Decimal:
        if key not in money or money[key] is None:
            return Decimal(0)
        return _strict_accounting_decimal(money[key], key)

    def base_count(key: str) -> int:
        if key not in money or money[key] is None:
            return 0
        return _strict_accounting_count(money[key], key)

    sdk_calls = base_count("provider_calls")
    sdk_known = base_count("known_usage_calls")
    sdk_unknown = base_count("unknown_usage_calls")
    sdk_est_usd = base_decimal("estimated_cost_usd")
    sdk_known_usd = base_decimal("known_usage_cost_estimate_usd")
    sdk_unknown_usd = base_decimal("unknown_reserved_usd")
    if (abs(sdk_known_usd + sdk_unknown_usd - sdk_est_usd) > _ROLES_MONEY_TOLERANCE
            or sdk_known + sdk_unknown != sdk_calls):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if sdk_known == 0 and sdk_known_usd != 0 or sdk_unknown == 0 and sdk_unknown_usd != 0:
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    if "estimated_cost_cny" in money and money["estimated_cost_cny"] is not None:
        sdk_est_cny = _strict_accounting_decimal(money["estimated_cost_cny"], "estimated_cost_cny")
        sdk_known_cny = (base_decimal("known_usage_cost_cny") if "known_usage_cost_cny" in money
                         and money["known_usage_cost_cny"] is not None else sdk_est_cny)
        sdk_peak_cny = (base_decimal("peak_list_cost_cny") if "peak_list_cost_cny" in money
                        and money["peak_list_cost_cny"] is not None else sdk_known_cny)
        sdk_off_saved = (base_decimal("off_peak_saved_cny") if "off_peak_saved_cny" in money
                         and money["off_peak_saved_cny"] is not None else Decimal(0))
        sdk_cache_saved = (base_decimal("cache_saved_cny") if "cache_saved_cny" in money
                           and money["cache_saved_cny"] is not None else Decimal(0))
        sdk_basis = money.get("pricing_basis") or "deepseek_official_cny_with_discounts"
        if not isinstance(sdk_basis, str):
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    else:
        converted_est = legacy_usd_to_peak_cny(sdk_est_usd)
        converted_known = legacy_usd_to_peak_cny(sdk_known_usd)
        if converted_est is None or converted_known is None:
            raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
        sdk_est_cny = converted_est
        sdk_known_cny = converted_known
        sdk_peak_cny = converted_known
        sdk_off_saved = sdk_cache_saved = Decimal(0)
        sdk_basis = "deepseek_official_cny_zero" if sdk_est_cny == 0 else "legacy_peak_conversion"
    merged["provider_calls"] = sdk_calls + accounting["provider_calls"]
    merged["known_usage_calls"] = sdk_known + accounting["known_usage_calls"]
    merged["unknown_usage_calls"] = sdk_unknown + accounting["unknown_usage_calls"]
    merged["estimated_cost_usd"] = float(sdk_est_usd + accounting["estimated_cost_usd"])
    merged["known_usage_cost_estimate_usd"] = float(sdk_known_usd + accounting["known_usage_cost_estimate_usd"])
    merged["unknown_reserved_usd"] = float(sdk_unknown_usd + accounting["unknown_reserved_usd"])
    merged["estimated_cost_cny"] = float(sdk_est_cny + accounting["estimated_cost_cny"])
    merged["known_usage_cost_cny"] = float(sdk_known_cny + accounting["known_usage_cost_cny"])
    merged["peak_list_cost_cny"] = float(sdk_peak_cny + accounting["peak_list_cost_cny"])
    merged["off_peak_saved_cny"] = float(sdk_off_saved + accounting["off_peak_saved_cny"])
    merged["cache_saved_cny"] = float(sdk_cache_saved + accounting["cache_saved_cny"])
    for field in ("peak_calls", "off_peak_calls", "cache_hit_tokens", "cache_miss_tokens", "output_tokens"):
        merged[field] = base_count(field) + accounting[field]
    if sdk_basis in ("deepseek_official_cny_zero", "legacy_peak_conversion") and accounting["known_usage_calls"] > 0:
        merged["pricing_basis"] = "deepseek_official_cny_with_discounts"
    elif sdk_basis == "deepseek_official_cny_zero" and accounting["estimated_cost_cny"] > 0:
        merged["pricing_basis"] = accounting["pricing_basis"]
    else:
        merged["pricing_basis"] = sdk_basis
    source = money.get("pricing_source") or accounting.get("pricing_source") or DEEPSEEK_PRICING_SOURCE
    if not isinstance(source, str):
        raise ProviderFailure(_ROLES_ACCOUNTING_INVALID)
    merged["pricing_source"] = source
    merged["currency"] = "CNY"
    return merged


def _tender_file_roles_stats(accounting: dict | None) -> dict:
    if accounting is None:
        return {
            "tender_file_roles_reserved_upper_usd": "0",
            "tender_file_roles_provider_calls": 0,
            "tender_file_roles_known_usage_calls": 0,
            "tender_file_roles_unknown_usage_calls": 0,
            "tender_file_roles_estimated_cost_usd": 0.0,
            "tender_file_roles_known_usage_cost_estimate_usd": 0.0,
            "tender_file_roles_unknown_reserved_usd": 0.0,
        }
    return {
        "tender_file_roles_reserved_upper_usd": str(accounting["reserved_upper_usd"]),
        "tender_file_roles_provider_calls": accounting["provider_calls"],
        "tender_file_roles_known_usage_calls": accounting["known_usage_calls"],
        "tender_file_roles_unknown_usage_calls": accounting["unknown_usage_calls"],
        "tender_file_roles_estimated_cost_usd": float(accounting["estimated_cost_usd"]),
        "tender_file_roles_known_usage_cost_estimate_usd": float(accounting["known_usage_cost_estimate_usd"]),
        "tender_file_roles_unknown_reserved_usd": float(accounting["unknown_reserved_usd"]),
    }


def _release_guardrail_meta(output: Path, version: str) -> tuple[str, dict | None]:
    receipt = _json(output / "releases" / version / "receipt.json")
    if receipt.get("guardrail_mode") != "degraded_with_warnings":
        return "passed", None
    unresolved = receipt.get("unresolved_summary") or {}
    counts = unresolved.get("tier_counts") or {}
    high = int(counts.get("soft_high_risk", 0))
    status = "passed_with_high_risk_warnings" if high > 0 else "passed_with_warnings"
    return status, unresolved


def _official_release(output: Path, manifest_sha256: str, *, backend: str, refresh_offline=False,
                      host_published_version: str | None = None, allow_degraded: bool = False,
                      wps_available: bool = True, wps_degraded_reason: str | None = None,
                      allow_wps_degraded: bool = True):
    releases = output / "releases"
    if not releases.is_dir():
        raise ProviderFailure("SEMI_FINISHED_RELEASE_MISSING")
    directories = [path for path in releases.iterdir() if path.is_dir() and _RELEASE.fullmatch(path.name)]
    if not directories:
        raise ProviderFailure("SEMI_FINISHED_RELEASE_MISSING")
    if host_published_version is not None:
        if not _RELEASE.fullmatch(host_published_version):
            raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
        release = releases / host_published_version
        if not release.is_dir():
            raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    elif backend == "offline":
        if len(directories) != 1:
            raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
        release = directories[0]
    else:
        # The successful publication response is bound to the tool event.
        # Filesystem timestamps and unpublished SQLite revisions do not pick
        # the version handed to the platform.
        by_result = {}
        for folder in directories:
            receipt_text = (folder / "receipt.json").read_text(encoding="utf-8")
            response = {"content": [{"type": "text", "text": receipt_text}], "isError": False}
            by_result[sha256(json.dumps(response, ensure_ascii=False).encode()).hexdigest()] = folder
        events = (output / "tool-events.private.jsonl").read_text(encoding="utf-8").splitlines()
        last = next((row for line in reversed(events) if (row := json.loads(line)).get("ok") is True
                     and row.get("tool") == "draft_publish"), None)
        if last is None or last.get("result_sha256") not in by_result:
            raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
        release = by_result[last["result_sha256"]]
    receipt = _json(release / "receipt.json")
    binding = receipt["binding"]
    review_id = receipt.get("claim_review_id", "")
    names = {public_name for _, public_name in _DOCUMENTS.values()}
    if (receipt.get("version") != release.name or digest(binding) != release.name
            or set(receipt["files"]) != names or binding.get("schema") != _SCHEMA
            or binding.get("manifest_sha256") != manifest_sha256
            or not _RELEASE.fullmatch(review_id)):
        raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    review_file = output / "claim-receipts" / (review_id + ".json")
    review = _json(review_file)
    review_body = review.get("review", {})
    review_passed = review_body.get("passed") is True
    if not review_passed and allow_degraded and receipt.get("guardrail_mode") == "degraded_with_warnings":
        guardrail = _harness_module("guardrail")
        tiers = guardrail.summarize_tiers(review_body.get("findings", []))
        review_passed = bool(tiers["degradable"])
    if _hash(review_file) != review_id or review.get("binding") != binding or not review_passed:
        raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    docs = {role: (release / public_name).read_bytes() for role, (_, public_name) in _DOCUMENTS.items()}
    if any(sha256(docs[role]).hexdigest() != receipt["files"][name] for role, (_, name) in _DOCUMENTS.items()):
        raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    original = receipt["files"][_DOCUMENTS["bid_docx"][1]]
    delivery = {"status": "offline_original", "source_sha256": original, "delivered_sha256": original}
    if backend == "deepseek" or refresh_offline:
        if not wps_available and not _wps_required():
            if allow_wps_degraded:
                delivery = {
                    "status": "wps_offline_degraded",
                    "source_sha256": original,
                    "delivered_sha256": original,
                    "refresh_error_reason": wps_degraded_reason or "wps_unavailable",
                    "toc_refresh_pending": True,
                }
                return release.name, docs, delivery
            raise RefreshFailure("SEMI_FINISHED_REFRESH_INVALID", wps_degraded_reason or "wps_unavailable")
        preview = _harness_module("preview")
        try:
            refreshed, certificate = preview.certify_delivery(output, release.name)
            blob = refreshed.read_bytes()
            delivered = sha256(blob).hexdigest()
        except preview.PreviewError as exc:
            if (
                allow_wps_degraded
                and not _wps_required()
                and hasattr(preview, "is_wps_degradable_reason")
                and preview.is_wps_degradable_reason(exc.refresh_error_reason)
            ):
                delivery = {
                    "status": "wps_offline_degraded",
                    "source_sha256": original,
                    "delivered_sha256": original,
                    "refresh_error_reason": exc.refresh_error_reason,
                    "toc_refresh_pending": True,
                }
                return release.name, docs, delivery
            raise RefreshFailure("SEMI_FINISHED_REFRESH_INVALID", exc.refresh_error_reason) from exc
        except OSError as exc:
            raise RefreshFailure("SEMI_FINISHED_REFRESH_INVALID", "wps_receipt_invalid") from exc
        if certificate.get("source_sha256") != original or certificate.get("refreshed_sha256") != delivered:
            raise RefreshFailure("SEMI_FINISHED_REFRESH_INVALID", "wps_receipt_invalid")
        docs["bid_docx"] = blob
        delivery = {**certificate, "delivered_sha256": delivered}
    return release.name, docs, delivery


from .semi_finished_checklist import extract_priority_details, priority_counts


def locate_republishable_draft(store_root: Path, snapshot: dict) -> dict | None:
    """Return safe metadata for a parent semi-finished run's frozen draft.sqlite, if recoverable."""
    if snapshot.get("execution_config", {}).get("pipeline") != "semi_finished_agent":
        return None
    run_id = snapshot.get("run_id") or ""
    candidates = []
    nodes = snapshot.get("nodes") or []
    if nodes:
        for attempt in reversed(nodes[-1].get("attempts") or []):
            attempt_id = attempt.get("attempt_id")
            if attempt_id:
                candidates.append(digest([run_id, attempt_id])[:24])
    progress_file = store_root / "runs" / run_id / "semi-finished-progress.json"
    if progress_file.is_file():
        try:
            wid = _json(progress_file).get("work_id")
            if isinstance(wid, str) and _WORK_ID_RE.fullmatch(wid) and wid not in candidates:
                candidates.append(wid)
        except (OSError, ValueError, TypeError):
            pass
    for work_id in candidates:
        if not _WORK_ID_RE.fullmatch(work_id):
            continue
        work = store_root / "dsh" / work_id
        db_path = work / "draft" / "draft.sqlite"
        manifest_path = work / "manifest.private.local.json"
        if not (db_path.is_file() and manifest_path.is_file()):
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                counts = dict(conn.execute("SELECT role, COUNT(*) FROM chapters GROUP BY role").fetchall())
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        bid_count = int(counts.get("bid", 0))
        issues_count = int(counts.get("issues", 0))
        if bid_count < 1:
            continue
        last_title = None
        events_path = work / "draft" / "tool-events.private.jsonl"
        if events_path.is_file():
            try:
                for line in reversed(events_path.read_text(encoding="utf-8", errors="replace").splitlines()):
                    row = json.loads(line)
                    if row.get("tool") == "draft_publish":
                        t = (row.get("arguments") or {}).get("project_title")
                        if isinstance(t, str) and t.strip():
                            last_title = t.strip()
                            break
            except (OSError, ValueError, TypeError):
                pass
        return {
            "work_id": work_id,
            "bid_chapters": bid_count,
            "issues_chapters": issues_count,
            "project_title": last_title,
        }
    return None


def _copy_sqlite_readonly(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _try_host_publish(ctx, harness: Path, manifest_path: str, output: Path, title: str,
                      env: dict, work: Path, guard, deadline: float, *, allow_degraded: bool,
                      write_scope: str | None = None, credential: str | None = None) -> dict | None:
    effective_scope = _resolve_write_scope(ctx.execution_config) if write_scope is None else (
        write_scope if write_scope in VALID_WRITE_SCOPES else "business_only"
    )
    result_file = output / "host-publish-result.private.json"
    if result_file.exists():
        result_file.unlink()
    command = [
        sys.executable, "-B", "-m", __name__, "republish",
        str(harness), manifest_path, str(output), "1" if allow_degraded else "0",
    ]
    sub_env = {**env, "COMPANY_BID_OFFLINE_PROJECT_TITLE": title, "DSH_BID_WRITE_SCOPE": effective_scope}
    if credential:
        sub_env[_KEY_ENV] = credential
    with work_slot("render", ctx=ctx):
        code = run_process(
            command, cwd=work, env=sub_env,
            stdout_path=work / "republish-stdout.private.log",
            stderr_path=work / "republish-stderr.private.log",
            guard=guard, deadline=deadline, gated=True,
        )
    if code == 0 and result_file.is_file():
        return _json(result_file)
    return None


def _read_host_publish_failure(output: Path) -> tuple[str, str | None]:
    """Return (status, safe_structural_error) recorded by the isolated republish subprocess."""
    from .semi_finished_progress import safe_publish_failure_reason

    result_file = output / "host-publish-result.private.json"
    if not result_file.is_file():
        return "failed", None
    try:
        payload = _json(result_file)
    except (OSError, ValueError):
        return "failed", None
    status = str(payload.get("status") or "failed")
    if status == "hard_blocked":
        return "hard_blocked", "hard_blocked"
    if status == "soft_blocked":
        return "soft_blocked", "soft_blocked"
    if status == "render_error":
        return "render_error", safe_publish_failure_reason(payload.get("error")) or "渲染或排版校验异常"
    return "failed", None


def _draft_needs_host_publish(output: Path) -> str | None:
    """Detect if a completed SDK turn left chapters unpublished or edited after the last passing publish."""
    events_path = output / "tool-events.private.jsonl"
    db_path = output / "draft.sqlite"
    if not (events_path.is_file() and db_path.is_file()):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM chapters WHERE role = 'bid'").fetchone()
            bid_count = int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if bid_count < 1:
        return None
    last_publish_idx = -1
    last_mutation_idx = -1
    try:
        lines = events_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("ok") is not True:
            continue
        tool = ev.get("tool")
        if tool == "draft_publish":
            last_publish_idx = idx
        elif tool in {"draft_write", "draft_edit"}:
            last_mutation_idx = idx
    if last_publish_idx < 0:
        return "unpublished_draft"
    if last_mutation_idx > last_publish_idx:
        return "stale_after_edit"
    return None


def _draft_ready_for_timeout_publish(output: Path) -> bool:
    """Require saved main-document and checklist chapters for timeout recovery."""
    db_path = output / "draft.sqlite"
    if not db_path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            counts = dict(conn.execute("SELECT role, COUNT(*) FROM chapters GROUP BY role").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return int(counts.get("bid", 0)) > 0 and int(counts.get("issues", 0)) > 0


@contextmanager
def _phase_span(ctx, name: str, metadata: dict | None = None):
    """Emit a genuine child OTel span when running under a real Executor context."""
    observer = getattr(ctx, "_observer", None)
    if observer is None or not hasattr(observer, "span"):
        yield
        return
    base = ctx._metadata() if callable(getattr(ctx, "_metadata", None)) else {}
    with observer.span(name, {**base, **(metadata or {})}):
        yield


def _verified_strict_release_for_current_draft(output: Path, manifest_sha256: str | None) -> str | None:
    """Return the version hash if the current draft ALREADY passed strict draft_publish with no later edits."""
    if not manifest_sha256 or _draft_needs_host_publish(output) is not None:
        return None
    releases_dir = output / "releases"
    if not releases_dir.is_dir():
        return None
    candidates = sorted(
        (p for p in releases_dir.iterdir() if p.is_dir() and _RELEASE.fullmatch(p.name) and (p / "receipt.json").is_file()),
        key=lambda p: (p / "receipt.json").stat().st_mtime,
        reverse=True,
    )
    for rel_dir in candidates:
        version = rel_dir.name
        try:
            receipt = _json(rel_dir / "receipt.json")
            if receipt.get("version") != version:
                continue
            if receipt.get("guardrail_mode") == "degraded_with_warnings":
                continue
            binding = receipt.get("binding") or {}
            if binding.get("manifest_sha256") != manifest_sha256:
                continue
            review_id = receipt.get("claim_review_id")
            if not isinstance(review_id, str) or not _RELEASE.fullmatch(review_id):
                continue
            review_path = output / "claim-receipts" / f"{review_id}.json"
            if not review_path.is_file():
                continue
            recorded = _json(review_path)
            if recorded.get("binding") != binding or not (recorded.get("review") or {}).get("passed"):
                continue
            files = receipt.get("files") or {}
            files_ok = True
            for _, filename in _DOCUMENTS.values():
                fpath = rel_dir / filename
                if not fpath.is_file():
                    files_ok = False
                    break
                with fpath.open("rb") as fh:
                    if file_digest(fh, "sha256").hexdigest() != files.get(filename):
                        files_ok = False
                        break
            if not files_ok:
                continue
            return version
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _capture_timeout_diagnostics(ctx, work: Path, output: Path, manifest_sha256: str | None, *, adopted_version: str | None) -> None:
    """Record structured timeout diagnostics so post-mortems never lose stop context."""
    capture = getattr(ctx, "capture", None)
    if not callable(capture):
        return
    last_tool = None
    tool_count = 0
    ev_path = output / "tool-events.private.jsonl"
    if ev_path.is_file():
        try:
            lines = [ln for ln in ev_path.read_text("utf-8", errors="ignore").splitlines() if ln.strip()]
            tool_count = len(lines)
            if lines:
                last_ev = json.loads(lines[-1])
                last_tool = {
                    "tool": last_ev.get("tool"),
                    "ok": last_ev.get("ok"),
                    "seconds": last_ev.get("seconds"),
                    "publish_outcome": last_ev.get("publish_outcome"),
                }
        except (OSError, ValueError, TypeError):
            pass
    settlement = None
    sf = work / "settlement.private.json"
    if sf.is_file():
        try:
            sobj = _json(sf)
            settlement = {
                "budget_stop_reason": sobj.get("budget_stop_reason"),
                "in_flight_calls": sobj.get("in_flight_calls"),
                "provider_calls": sobj.get("provider_calls"),
                "reconciled": sobj.get("reconciled"),
            }
        except (OSError, ValueError, TypeError):
            pass
    try:
        capture("semi-finished-timeout-diagnostics", {
            "tool_calls_recorded": tool_count,
            "last_tool": last_tool,
            "needs_host_publish": _draft_needs_host_publish(output),
            "existing_strict_release": adopted_version or _verified_strict_release_for_current_draft(output, manifest_sha256),
            "adopted_existing_strict_release": adopted_version is not None,
            "settlement": settlement,
            "conservative_settlement_exists": (work / "settlement-conservative.private.json").is_file(),
        }, partial=True)
    except Exception:
        pass


def _conservative_timeout_money(work: Path, cost_ceiling: Decimal) -> dict:
    """Return exact settled money if readable and valid, else conservative reservation upper bound."""
    sf = work / "settlement.private.json"
    if sf.is_file():
        try:
            sobj = _json(sf)
            calls = int(sobj.get("provider_calls", 0))
            known = int(sobj.get("known_usage_calls", 0))
            unknown = int(sobj.get("unknown_usage_calls", 0))
            est = Decimal(str(sobj.get("estimated_cost_usd", 0)))
            k_usd = Decimal(str(sobj.get("known_usage_cost_estimate_usd", 0)))
            u_usd = Decimal(str(sobj.get("unknown_reserved_usd", 0)))
            if (calls > 0 and known + unknown == calls
                    and abs(k_usd + u_usd - est) <= _ROLES_MONEY_TOLERANCE
                    and (known > 0 or k_usd == 0) and (unknown > 0 or u_usd == 0)):
                return sobj
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            pass
    calls = 1
    est_usd = cost_ceiling
    cons_path = work / "settlement-conservative.private.json"
    if cons_path.is_file():
        try:
            cons = _json(cons_path)
            rec_calls = int(cons.get("recorded_reservation_count", 0))
            if rec_calls > 0:
                calls = rec_calls
            rec_total = Decimal(str(cons.get("recorded_reservation_total_usd", cost_ceiling)))
            if rec_total.is_finite() and rec_total > 0:
                est_usd = min(cost_ceiling, rec_total)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            pass
    return {
        "provider_calls": calls,
        "known_usage_calls": 0,
        "unknown_usage_calls": calls,
        "estimated_cost_usd": float(est_usd),
        "known_usage_cost_estimate_usd": 0.0,
        "unknown_reserved_usd": float(est_usd),
    }


def _try_strict_timeout_publish(
    ctx, harness: Path, manifest_path: str | None, output: Path, title: str,
    env: dict, work: Path, guard, deadline: float, *, wps_available: bool,
    write_scope: str | None = None, manifest_sha256: str | None = None,
) -> dict | None:
    """Publish at most once, strictly, after a verified wall_clock settlement (reusing an already-passed strict release)."""
    if not wps_available or not manifest_path or not _draft_ready_for_timeout_publish(output):
        return None
    if manifest_sha256:
        existing = _verified_strict_release_for_current_draft(output, manifest_sha256)
        if existing:
            return {"version": existing, "guardrail_mode": "strict", "reused_existing_release": True}
    published = _try_host_publish(
        ctx, harness, manifest_path, output, title, env, work, guard, deadline,
        allow_degraded=False, write_scope=write_scope,
    )
    if not published or not published.get("version"):
        return None
    if published.get("guardrail_mode") == "degraded_with_warnings":
        return None
    return published


def _last_publish_title(output: Path, fallback: str) -> str:
    events_path = output / "tool-events.private.jsonl"
    if events_path.is_file():
        try:
            for line in reversed(events_path.read_text(encoding="utf-8", errors="ignore").splitlines()):
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("tool") == "draft_publish":
                    title = (ev.get("arguments") or {}).get("project_title")
                    if isinstance(title, str) and title.strip():
                        return title.strip()
        except (OSError, ValueError, TypeError):
            pass
    return fallback


def _rescue_unpublished_draft(
    ctx, harness: Path, manifest_path: str | None, output: Path, title: str,
    env: dict, work: Path, store, work_id: str, guard, deadline: float,
    *, allow_degraded: bool, write_scope: str | None = None, credential: str | None = None,
) -> tuple[str | None, str | None]:
    """Run host-side publish if the model exited cleanly with unpublished chapters or post-publish edits."""
    reason = _draft_needs_host_publish(output)
    if reason is None or not manifest_path:
        return None, None
    from .semi_finished_progress import write_milestone

    write_milestone(
        store.root, ctx.run_id, stage=4, work_id=work_id, phase="publishing",
        detail=("检测到最后一次发稿后草稿仍有修订但未重新发布，正在自动同步发布最新草稿…"
                if reason == "stale_after_edit"
                else "检测到草稿章节已保存但尚未执行最终发稿，正在自动完成合规核查与出稿…"),
        record_event=True,
    )
    effective_title = _last_publish_title(output, title)
    rescued = _try_host_publish(
        ctx, harness, manifest_path, output, effective_title, env, work, guard, deadline,
        allow_degraded=allow_degraded, write_scope=write_scope, credential=credential,
    )
    if not rescued or not rescued.get("version"):
        fail_status, fail_reason = _read_host_publish_failure(output)
        write_milestone(
            store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
            detail=("自动补发失败：草稿仍存在结构性红线阻断项（如书签断链、无效原表块或未填模板键）。"
                    if fail_status == "hard_blocked"
                    else f"自动补发失败：{fail_reason or '渲染或排版校验异常'}。"),
            publish_failure_reason=fail_reason or fail_status,
            record_event=True,
        )
        if fail_status == "hard_blocked":
            raise ProviderFailure("SEMI_FINISHED_REPUBLISH_HARD_BLOCKED")
        raise ProviderFailure(
            "SEMI_FINISHED_RELEASE_MISSING" if reason == "unpublished_draft" else "SEMI_FINISHED_RELEASE_INVALID"
        )
    return rescued["version"], str(rescued.get("guardrail_mode") or "strict")


def _run_republish(ctx, data, republish_cfg: dict, backend: str, harness: Path, store, guard, deadline: float, started: float) -> dict:
    from .semi_finished_progress import write_milestone

    parent_run_id = str(republish_cfg.get("parent_run_id") or "")
    parent_work_id = str(republish_cfg.get("parent_work_id") or "")
    allow_degraded = bool(republish_cfg.get("allow_degraded", True))
    write_scope = _resolve_write_scope(ctx.execution_config)
    if not _WORK_ID_RE.fullmatch(parent_work_id):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    parent_work = store.root / "dsh" / parent_work_id
    parent_db = parent_work / "draft" / "draft.sqlite"
    parent_manifest = parent_work / "manifest.private.local.json"
    if not (parent_db.is_file() and parent_manifest.is_file()):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    wps_available, wps_degraded_reason = True, None
    if backend == "deepseek":
        preview = _harness_module("preview")
        wps_available, wps_degraded_reason = _probe_wps_availability(
            preview, store.root, ctx.run_id, context_label="重发"
        )
        guard()
    package_index_class()
    work = _work_directory(ctx)
    work_id = work.name
    output = work / "draft"
    output.mkdir(parents=True, exist_ok=True)
    env = _environment(harness)
    confirmation_snapshot = republish_cfg.get("confirmation_snapshot")
    confirmation_applied = None
    write_milestone(
        store.root, ctx.run_id, stage=4, work_id=work_id, phase="publishing",
        detail=("正在应用项目确认清单并执行零费用重新排版（不调用 AI/OCR）…"
                if confirmation_snapshot
                else "正在复用历史草稿执行零费用护栏核验与重新排版（不调用 AI/OCR）…"),
        record_event=True,
    )
    try:
        _copy_sqlite_readonly(parent_db, output / "draft.sqlite")
        manifest_bytes = parent_manifest.read_bytes()
        manifest_sha = sha256(manifest_bytes).hexdigest()
        child_manifest = work / "manifest.private.local.json"
        child_manifest.write_bytes(manifest_bytes)
        manifest_obj = json.loads(manifest_bytes.decode("utf-8-sig"))
        if isinstance(confirmation_snapshot, dict):
            from .project_confirmations import apply_confirmation_to_draft

            confirmation_applied = apply_confirmation_to_draft(
                output / "draft.sqlite", manifest_obj, confirmation_snapshot,
            )
        title = (str(republish_cfg.get("project_title") or "").strip()
                 or str((data.get("project") or {}).get("name") or "").strip()
                 or str((manifest_obj.get("project") or {}).get("name") or "").strip()
                 or "投标文件")
        published = _try_host_publish(
            ctx, harness, str(child_manifest), output, title, env, work, guard, deadline,
            allow_degraded=allow_degraded,
        )
        if not published or not published.get("version"):
            fail_status, fail_reason = _read_host_publish_failure(output)
            if fail_status == "hard_blocked":
                write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                detail="历史草稿仍存在结构性红线阻断项（如书签断链、无效原表块、未知证据编号或未填模板键），无法自动保底出稿。",
                                publish_failure_reason="hard_blocked")
                raise ProviderFailure("SEMI_FINISHED_REPUBLISH_HARD_BLOCKED")
            if fail_status == "render_error":
                write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                detail=f"历史草稿无红线阻断，但 Word 渲染失败：{fail_reason}。",
                                publish_failure_reason=fail_reason)
            else:
                write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                detail="基于历史草稿重发失败，请查看调试日志排查。",
                                publish_failure_reason="failed")
            raise ProviderFailure("SEMI_FINISHED_REPUBLISH_FAILED")
        write_milestone(
            store.root, ctx.run_id, stage=5, work_id=work_id, phase="publishing",
            detail=("护栏核验与 Word 渲染已完成，WPS 节点暂离线，直接导出可编辑 Word…"
                    if not wps_available
                    else "护栏核验与 Word 渲染已完成，正在刷新目录与页码…"),
            record_event=True,
        )
        version, docs, delivery = _official_release(
            output, manifest_sha, backend=backend,
            host_published_version=published["version"], allow_degraded=allow_degraded,
            wps_available=wps_available, wps_degraded_reason=wps_degraded_reason,
        )
        guardrail_status, guardrail_warnings = _release_guardrail_meta(output, version)
    except RefreshFailure as exc:
        write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="failed",
                        detail="WPS 刷域未通过，未发布 Word 文件。", refresh_error_reason=exc.reason)
        raise
    except ProviderFailure:
        raise
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_FAILED") from None
    guard()
    done_detail = ("已从历史草稿零费用重新出稿并校验通过。" if guardrail_status == "passed"
                   else "已从历史草稿零费用带警示保底出稿，请优先处理《待办与风险清单》顶部未消解项。")
    write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="completed", detail=done_detail)
    stats = {
        "backend": backend, "version": version, "guardrail_status": guardrail_status,
        "bid_delivery": delivery, "published_via": "zero_cost_republish",
        "write_scope": write_scope,
        "republished_from_run_id": parent_run_id,
        "ocr_calls": 0, "ocr_reserved_upper_usd": "0", "ocr_page_fee_estimate_cny": "0",
        "claim_review_calls": 0,
        "unread_supplement_count": len(manifest_obj.get("unread_supplements") or []),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "priority_counts": priority_counts(docs["issues_docx"]),
        "provider_calls": 0, "known_usage_calls": 0, "unknown_usage_calls": 0,
        "estimated_cost_usd": 0, "known_usage_cost_estimate_usd": 0, "unknown_reserved_usd": 0,
        **_cny_money_summary({"estimated_cost_cny": 0, "known_usage_cost_cny": 0, "pricing_basis": "deepseek_official_cny_zero"}),
    }
    if guardrail_warnings is not None:
        stats["guardrail_warnings"] = guardrail_warnings
    if confirmation_applied is not None:
        stats["confirmation_applied"] = {**confirmation_applied, "mode": "fast"}
    refs = {role: ctx.store_bytes(_DOCUMENTS[role][0], blob, DOCX_MEDIA_TYPE) for role, blob in docs.items()}
    return {"files": refs, "semi_finished_summary": stats}


def _run_revise(ctx, data, revise_cfg: dict, backend: str, harness: Path, store, budget, guard, deadline: float, started: float) -> dict:
    """Bounded surgical AI revision on an existing frozen ``draft.sqlite`` (zero tender OCR)."""
    if backend != "deepseek":
        return _run_republish(ctx, data, revise_cfg, backend, harness, store, guard, deadline, started)
    from .semi_finished_progress import write_milestone
    from .semi_finished_revise import prepare_ai_revision_workspace, rebuild_manifest_with_confirmation

    parent_run_id = str(revise_cfg.get("parent_run_id") or "")
    parent_work_id = str(revise_cfg.get("parent_work_id") or "")
    allow_degraded = bool(revise_cfg.get("allow_degraded", True))
    write_scope = _resolve_write_scope(ctx.execution_config)
    snapshot = revise_cfg.get("confirmation_snapshot")
    if not _WORK_ID_RE.fullmatch(parent_work_id) or not isinstance(snapshot, dict):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    parent_work = store.root / "dsh" / parent_work_id
    parent_db = parent_work / "draft" / "draft.sqlite"
    parent_manifest = parent_work / "manifest.private.local.json"
    if not (parent_db.is_file() and parent_manifest.is_file()):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    if budget.max_model_calls < 1 or budget.max_estimated_usd <= 0:
        raise ProviderFailure("SEMI_FINISHED_SDK_BUDGET_EXHAUSTED")
    _verify_sdk_configuration(ctx)
    credential = _credential()
    preview = _harness_module("preview")
    wps_available, wps_degraded_reason = _probe_wps_availability(
        preview, store.root, ctx.run_id, context_label="精准修订"
    )
    guard()
    package_index_class()
    work = _work_directory(ctx)
    work_id = work.name
    output = work / "draft"
    output.mkdir(parents=True, exist_ok=True)
    env = _environment(harness)
    host_published_version = None
    published_via = "ai_confirmation_revise"
    timeout_strict_publish = False
    try:
        _copy_sqlite_readonly(parent_db, output / "draft.sqlite")
        parent_manifest_obj = json.loads(parent_manifest.read_bytes().decode("utf-8-sig"))
        title = (str(revise_cfg.get("project_title") or "").strip()
                 or str((data.get("project") or {}).get("name") or "").strip()
                 or str((parent_manifest_obj.get("project") or {}).get("name") or "").strip()
                 or "投标文件")
        prompt_text, revise_meta = prepare_ai_revision_workspace(
            output / "draft.sqlite", parent_manifest_obj, snapshot, project_title=title,
        )
        prompt_binding = write_binding(work, "revision-prompt.private.md", prompt_text.encode("utf-8"))
        manifest, child_manifest_obj = rebuild_manifest_with_confirmation(work, parent_manifest_obj, snapshot)
        affected_cnt = len(revise_meta.get("affected_chapters") or [])
        write_milestone(
            store.root, ctx.run_id, stage=3, work_id=work_id, phase="sdk_running",
            detail=(
                f"正在复用历史草稿执行 AI 精准修订（复用已解析招标文件，重点核验变更人员原图与 {affected_cnt} 个受影响章节）…"
            ),
            record_event=True,
        )
        guard()
        sdk_deadline = min(deadline, time.monotonic() + budget.max_execution_seconds)

        def sdk_guard():
            guard(sdk_deadline)

        try:
            money = _sdk_runner(
                ctx, work, manifest, output, harness, env, budget, sdk_guard, sdk_deadline,
                credential=credential, ocr_reserved=Decimal(0), prompt_path=Path(prompt_binding["path"]),
                wps_available=wps_available, wps_degraded_reason=wps_degraded_reason,
            )
        except _PublishLimitSettled as exc:
            write_milestone(
                store.root, ctx.run_id, stage=4, work_id=work_id, phase="publishing",
                detail="精准修订自动发稿已达上限，正在检查是否可无红线带警示保底出稿…",
                record_event=True,
            )
            fallback = _try_host_publish(
                ctx, harness, manifest["path"], output, title, env, work, guard, deadline,
                allow_degraded=allow_degraded, credential=credential,
            )
            if not fallback or not fallback.get("version"):
                fail_status, fail_reason = _read_host_publish_failure(output)
                if fail_status == "hard_blocked":
                    write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                    detail="精准修订已达上限，仍存在红线阻断项未能自动消解。",
                                    publish_failure_reason="hard_blocked", record_event=True)
                elif fail_status == "render_error":
                    write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                    detail=f"精准修订草稿无红线阻断，但渲染失败：{fail_reason}。",
                                    publish_failure_reason=fail_reason, record_event=True)
                else:
                    write_milestone(store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                                    detail="精准修订发稿未成功，可查看日志或尝试基于现有草稿免费重发。",
                                    publish_failure_reason="failed", record_event=True)
                raise
            money = exc.summary
            host_published_version = fallback["version"]
            if fallback.get("guardrail_mode") == "degraded_with_warnings":
                published_via = "degraded_fallback"
        except _TimeLimitDraftSettled as exc:
            fallback = _try_strict_timeout_publish(
                ctx, harness, manifest["path"], output, title, env, work, guard, deadline,
                wps_available=wps_available, write_scope=write_scope, manifest_sha256=manifest.get("sha256"),
            )
            _capture_timeout_diagnostics(ctx, work, output, manifest.get("sha256"),
                                         adopted_version=(fallback or {}).get("version"))
            if not fallback or not fallback.get("version"):
                raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT") from None
            money = exc.summary
            host_published_version = fallback["version"]
            timeout_strict_publish = True
        except ProviderFailure as exc:
            if getattr(exc, "code", None) != "SEMI_FINISHED_TIME_LIMIT":
                raise
            existing = (_verified_strict_release_for_current_draft(output, manifest.get("sha256"))
                        if wps_available else None)
            _capture_timeout_diagnostics(ctx, work, output, manifest.get("sha256"), adopted_version=existing)
            if not existing:
                raise
            cost_ceiling = min(_sdk_cost_ceiling_usd(write_scope), budget.max_estimated_usd)
            money = _conservative_timeout_money(work, cost_ceiling)
            host_published_version = existing
            timeout_strict_publish = True

        if host_published_version is None:
            rescued_ver, rescued_mode = _rescue_unpublished_draft(
                ctx, harness, manifest["path"], output, title, env, work, store, work_id, guard, deadline,
                allow_degraded=allow_degraded, credential=credential,
            )
            if rescued_ver is not None:
                host_published_version = rescued_ver
                if rescued_mode == "degraded_with_warnings":
                    published_via = "degraded_fallback"

        write_milestone(
            store.root, ctx.run_id, stage=5, work_id=work_id, phase="publishing",
            detail=("AI 精准修订与发稿核验已完成，WPS 节点暂离线，直接导出可编辑 Word…"
                    if not wps_available
                    else "AI 精准修订与发稿核验已完成，正在刷新 Word 目录与页码…"),
            record_event=True,
        )
        release_options = {
            "backend": backend,
            "host_published_version": host_published_version,
            "allow_degraded": host_published_version is not None and allow_degraded and not timeout_strict_publish,
            "wps_available": wps_available,
            "wps_degraded_reason": wps_degraded_reason,
        }
        if timeout_strict_publish:
            release_options["allow_wps_degraded"] = False
        version, docs, delivery = _official_release(output, manifest["sha256"], **release_options)
        guardrail_status, guardrail_warnings = _release_guardrail_meta(output, version)
    except RefreshFailure as exc:
        write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="failed",
                        detail="WPS 刷域未通过，未发布 Word 文件。", refresh_error_reason=exc.reason)
        raise
    except ProviderFailure:
        raise
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        raise ProviderFailure("SEMI_FINISHED_INPUT_OR_RELEASE_INVALID") from None
    guard()
    done_detail = ("AI 精准修订已完成并通过发稿校验（已保留未变动章节与历史版本）。"
                   if guardrail_status == "passed"
                   else "AI 精准修订已带警示保底出稿，请优先核对《待办与风险清单》顶部提示。")
    write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="completed", detail=done_detail)
    stats = {
        "backend": backend, "version": version, "guardrail_status": guardrail_status,
        "bid_delivery": delivery, "published_via": published_via,
        "write_scope": write_scope,
        "republished_from_run_id": parent_run_id,
        "confirmation_applied": {**revise_meta, "mode": "ai_revise"},
        "ocr_calls": 0, "ocr_reserved_upper_usd": "0", "ocr_page_fee_estimate_cny": "0",
        "claim_review_calls": 0,
        "unread_supplement_count": len(child_manifest_obj.get("unread_supplements") or []),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "priority_counts": priority_counts(docs["issues_docx"]),
        **{key: money[key] for key in ("provider_calls", "known_usage_calls", "unknown_usage_calls",
                                       "estimated_cost_usd", "known_usage_cost_estimate_usd", "unknown_reserved_usd")},
        **_cny_money_summary(money),
    }
    if guardrail_warnings is not None:
        stats["guardrail_warnings"] = guardrail_warnings
    selected_habits: list[str] = []
    selected_letters: list[str] = []
    ev_log = output / "tool-events.private.jsonl"
    if ev_log.is_file():
        try:
            for line in ev_log.read_text("utf-8").splitlines():
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("tool") == "bid_writing_playbook" and ev.get("ok"):
                    for hid in (ev.get("arguments") or {}).get("habit_ids") or ["all"]:
                        if isinstance(hid, str) and hid not in selected_habits:
                            selected_habits.append(hid)
                elif ev.get("tool") == "bid_company_letter_templates" and ev.get("ok"):
                    for tid in (ev.get("arguments") or {}).get("template_ids") or ["all"]:
                        if isinstance(tid, str) and tid not in selected_letters:
                            selected_letters.append(tid)
        except Exception:
            pass
    if selected_habits:
        stats["selected_writing_habits"] = selected_habits
    if selected_letters:
        stats["selected_letter_templates"] = selected_letters
    clean_audit_path = output / "clean-room-audit.private.json"
    if clean_audit_path.is_file():
        try:
            ca = _json(clean_audit_path)
            stats["clean_room_summary"] = {
                "status": ca.get("status"),
                "candidate_count": int(ca.get("candidate_count") or 0),
                "applied_count": int(ca.get("applied_count") or 0),
                "counts_by_action": ca.get("counts_by_action") or {},
                "cost_cny": (ca.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    tpl_audit_path = output / "template-audit.private.json"
    if tpl_audit_path.is_file():
        try:
            ta = _json(tpl_audit_path)
            stats["template_audit_summary"] = {
                "status": ta.get("status"),
                "candidate_count": int(ta.get("candidate_count") or 0),
                "allowed_count": int(ta.get("allowed_count") or 0),
                "rejected_count": int(ta.get("rejected_count") or 0),
                "cost_cny": (ta.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    refs = {role: ctx.store_bytes(_DOCUMENTS[role][0], blob, DOCX_MEDIA_TYPE) for role, blob in docs.items()}
    return {"files": refs, "semi_finished_summary": stats}


def _run_continue(ctx, data, continue_cfg: dict, backend: str, harness: Path, store, budget, guard, deadline: float, started: float) -> dict:
    """Fresh-context bounded AI draft continuation on an existing frozen ``draft.sqlite`` (zero tender OCR)."""
    if backend != "deepseek":
        return _run_republish(ctx, data, continue_cfg, backend, harness, store, guard, deadline, started)
    from .semi_finished_progress import write_milestone
    from .semi_finished_revise import prepare_ai_continuation_workspace

    parent_run_id = str(continue_cfg.get("parent_run_id") or "")
    parent_work_id = str(continue_cfg.get("parent_work_id") or "")
    allow_degraded = bool(continue_cfg.get("allow_degraded", True))
    write_scope = _resolve_write_scope(ctx.execution_config)
    if not _WORK_ID_RE.fullmatch(parent_work_id):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    parent_work = store.root / "dsh" / parent_work_id
    parent_db = parent_work / "draft" / "draft.sqlite"
    parent_manifest = parent_work / "manifest.private.local.json"
    if not (parent_db.is_file() and parent_manifest.is_file()):
        raise ProviderFailure("SEMI_FINISHED_REPUBLISH_SOURCE_INVALID")
    if budget.max_model_calls < 1 or budget.max_estimated_usd <= 0:
        raise ProviderFailure("SEMI_FINISHED_SDK_BUDGET_EXHAUSTED")
    _verify_sdk_configuration(ctx)
    credential = _credential()
    preview = _harness_module("preview")
    wps_available, wps_degraded_reason = _probe_wps_availability(
        preview, store.root, ctx.run_id, context_label="断点续写"
    )
    guard()
    package_index_class()
    work = _work_directory(ctx)
    work_id = work.name
    output = work / "draft"
    output.mkdir(parents=True, exist_ok=True)
    env = _environment(harness)
    host_published_version = None
    published_via = "ai_draft_continue"
    timeout_strict_publish = False
    try:
        _copy_sqlite_readonly(parent_db, output / "draft.sqlite")
        manifest_bytes = parent_manifest.read_bytes()
        manifest_sha = sha256(manifest_bytes).hexdigest()
        child_manifest = work / "manifest.private.local.json"
        child_manifest.write_bytes(manifest_bytes)
        manifest_obj = json.loads(manifest_bytes.decode("utf-8-sig"))
        title = (str(continue_cfg.get("project_title") or "").strip()
                 or str((data.get("project") or {}).get("name") or "").strip()
                 or str((manifest_obj.get("project") or {}).get("name") or "").strip()
                 or "投标文件")
        prompt_text, cont_meta = prepare_ai_continuation_workspace(
            output / "draft.sqlite", manifest_obj, project_title=title, write_scope=write_scope,
        )
        prompt_binding = write_binding(work, "continuation-prompt.private.md", prompt_text.encode("utf-8"))
        write_milestone(
            store.root, ctx.run_id, stage=3, work_id=work_id, phase="sdk_running",
            detail=(
                f"正在从断点续写剩余章节（保留已有 {cont_meta['existing_bid_chapters']} 章主稿与 "
                f"{cont_meta['existing_issues_chapters']} 节清单，免重跑招标 OCR）…"
            ),
            record_event=True,
        )
        guard()
        sdk_deadline = min(deadline, time.monotonic() + budget.max_execution_seconds)

        def sdk_guard():
            guard(sdk_deadline)

        manifest_binding = {"path": str(child_manifest), "sha256": manifest_sha}
        try:
            money = _sdk_runner(
                ctx, work, manifest_binding, output, harness, env, budget, sdk_guard, sdk_deadline,
                credential=credential, ocr_reserved=Decimal(0), prompt_path=Path(prompt_binding["path"]),
                write_scope=write_scope, wps_available=wps_available, wps_degraded_reason=wps_degraded_reason,
            )
        except _PublishLimitSettled as exc:
            write_milestone(
                store.root, ctx.run_id, stage=4, work_id=work_id, phase="publishing",
                detail="断点续写自动发稿已达上限，正在检查是否可无红线带警示保底出稿…",
                record_event=True,
            )
            fallback = _try_host_publish(
                ctx, harness, str(child_manifest), output, title, env, work, guard, deadline,
                allow_degraded=allow_degraded, write_scope=write_scope,
            )
            if not fallback or not fallback.get("version"):
                fail_status, fail_reason = _read_host_publish_failure(output)
                write_milestone(
                    store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                    detail=("断点续写草稿仍存在结构性红线阻断项未能消解。"
                            if fail_status == "hard_blocked"
                            else f"断点续写自动保底出稿失败：{fail_reason or '请查看调试日志'}。"),
                    publish_failure_reason=fail_reason or fail_status, record_event=True,
                )
                raise
            money = exc.summary
            host_published_version = fallback["version"]
            if fallback.get("guardrail_mode") == "degraded_with_warnings":
                published_via = "degraded_fallback"
        except _TimeLimitDraftSettled as exc:
            fallback = _try_strict_timeout_publish(
                ctx, harness, str(child_manifest), output, title, env, work, guard, deadline,
                wps_available=wps_available, write_scope=write_scope, manifest_sha256=manifest_sha,
            )
            _capture_timeout_diagnostics(ctx, work, output, manifest_sha,
                                         adopted_version=(fallback or {}).get("version"))
            if not fallback or not fallback.get("version"):
                raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT") from None
            money = exc.summary
            host_published_version = fallback["version"]
            timeout_strict_publish = True
        except ProviderFailure as exc:
            if getattr(exc, "code", None) != "SEMI_FINISHED_TIME_LIMIT":
                raise
            existing = (_verified_strict_release_for_current_draft(output, manifest_sha)
                        if wps_available else None)
            _capture_timeout_diagnostics(ctx, work, output, manifest_sha, adopted_version=existing)
            if not existing:
                raise
            cost_ceiling = min(_sdk_cost_ceiling_usd(write_scope), budget.max_estimated_usd)
            money = _conservative_timeout_money(work, cost_ceiling)
            host_published_version = existing
            timeout_strict_publish = True

        if host_published_version is None:
            rescued_ver, rescued_mode = _rescue_unpublished_draft(
                ctx, harness, str(child_manifest), output, title, env, work, store, work_id, guard, deadline,
                allow_degraded=allow_degraded, write_scope=write_scope,
            )
            if rescued_ver is not None:
                host_published_version = rescued_ver
                if rescued_mode == "degraded_with_warnings":
                    published_via = "degraded_fallback"

        write_milestone(
            store.root, ctx.run_id, stage=5, work_id=work_id, phase="publishing",
            detail=("断点续写与发稿核验已完成，WPS 节点暂离线，直接导出可编辑 Word…"
                    if not wps_available
                    else "断点续写与发稿核验已完成，正在刷新 Word 目录与页码…"),
            record_event=True,
        )
        release_options = {
            "backend": backend,
            "host_published_version": host_published_version,
            "allow_degraded": host_published_version is not None and allow_degraded and not timeout_strict_publish,
            "wps_available": wps_available,
            "wps_degraded_reason": wps_degraded_reason,
        }
        if timeout_strict_publish:
            release_options["allow_wps_degraded"] = False
        version, docs, delivery = _official_release(output, manifest_sha, **release_options)
        guardrail_status, guardrail_warnings = _release_guardrail_meta(output, version)
    except RefreshFailure as exc:
        write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="failed",
                        detail="WPS 刷域未通过，未发布 Word 文件。", refresh_error_reason=exc.reason)
        raise
    except ProviderFailure:
        raise
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        raise ProviderFailure("SEMI_FINISHED_INPUT_OR_RELEASE_INVALID") from None
    guard()
    done_detail = ("断点续写已完成并交付两份可编辑 Word（已保留历史章节）。"
                   if guardrail_status == "passed"
                   else "断点续写已带警示保底出稿，请优先核对《待办与风险清单》顶部提示。")
    write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="completed", detail=done_detail)
    stats = {
        "backend": backend, "version": version, "guardrail_status": guardrail_status,
        "bid_delivery": delivery, "published_via": published_via,
        "write_scope": write_scope,
        "republished_from_run_id": parent_run_id,
        "ocr_calls": 0, "ocr_reserved_upper_usd": "0", "ocr_page_fee_estimate_cny": "0",
        "claim_review_calls": 0,
        "unread_supplement_count": len(manifest_obj.get("unread_supplements") or []),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "priority_counts": priority_counts(docs["issues_docx"]),
        **{key: money[key] for key in ("provider_calls", "known_usage_calls", "unknown_usage_calls",
                                       "estimated_cost_usd", "known_usage_cost_estimate_usd", "unknown_reserved_usd")},
        **_cny_money_summary(money),
    }
    if guardrail_warnings is not None:
        stats["guardrail_warnings"] = guardrail_warnings
    selected_habits: list[str] = []
    selected_letters: list[str] = []
    ev_log = output / "tool-events.private.jsonl"
    if ev_log.is_file():
        try:
            for line in ev_log.read_text("utf-8").splitlines():
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("tool") == "bid_writing_playbook" and ev.get("ok"):
                    for hid in (ev.get("arguments") or {}).get("habit_ids") or ["all"]:
                        if isinstance(hid, str) and hid not in selected_habits:
                            selected_habits.append(hid)
                elif ev.get("tool") == "bid_company_letter_templates" and ev.get("ok"):
                    for tid in (ev.get("arguments") or {}).get("template_ids") or ["all"]:
                        if isinstance(tid, str) and tid not in selected_letters:
                            selected_letters.append(tid)
        except Exception:
            pass
    if selected_habits:
        stats["selected_writing_habits"] = selected_habits
    if selected_letters:
        stats["selected_letter_templates"] = selected_letters
    clean_audit_path = output / "clean-room-audit.private.json"
    if clean_audit_path.is_file():
        try:
            ca = _json(clean_audit_path)
            stats["clean_room_summary"] = {
                "status": ca.get("status"),
                "candidate_count": int(ca.get("candidate_count") or 0),
                "applied_count": int(ca.get("applied_count") or 0),
                "counts_by_action": ca.get("counts_by_action") or {},
                "cost_cny": (ca.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    tpl_audit_path = output / "template-audit.private.json"
    if tpl_audit_path.is_file():
        try:
            ta = _json(tpl_audit_path)
            stats["template_audit_summary"] = {
                "status": ta.get("status"),
                "candidate_count": int(ta.get("candidate_count") or 0),
                "allowed_count": int(ta.get("allowed_count") or 0),
                "rejected_count": int(ta.get("rejected_count") or 0),
                "cost_cny": (ta.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    refs = {role: ctx.store_bytes(_DOCUMENTS[role][0], blob, DOCX_MEDIA_TYPE) for role, blob in docs.items()}
    return {"files": refs, "semi_finished_summary": stats}


def run_semi_finished(ctx, data) -> dict:
    started = time.monotonic()
    config = ctx.execution_config
    write_scope = _resolve_write_scope(config)
    backend = config.get("platform_model_backend", "offline")
    if backend not in {"offline", "deepseek"}:
        raise ProviderFailure("SEMI_FINISHED_BACKEND_INVALID")
    budget = RunBudget.from_dict(config["platform_budget"]) if "platform_budget" in config else RunBudget()
    store = ctx.executor.store
    lease = getattr(store, "guard", None)
    quota = getattr(store, "quota", None)
    execution_seconds = budget.max_execution_seconds
    if backend == "offline":
        execution_seconds = min(_OFFLINE_MAX_SECONDS, execution_seconds)
    elif quota is not None:
        execution_seconds = min(execution_seconds, quota.db.remaining_execution(quota.claim))
    deadline = started + execution_seconds

    def guard(until=deadline):
        if lease is not None:
            lease.check()
        if time.monotonic() >= until:
            raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")

    guard()
    harness = harness_dir()
    if continue_cfg := config.get("semi_finished_continue"):
        return _run_continue(ctx, data, continue_cfg, backend, harness, store, budget, guard, deadline, started)
    if revise_cfg := config.get("semi_finished_revise"):
        return _run_revise(ctx, data, revise_cfg, backend, harness, store, budget, guard, deadline, started)
    if republish_cfg := config.get("semi_finished_republish"):
        return _run_republish(ctx, data, republish_cfg, backend, harness, store, guard, deadline, started)
    from .semi_finished_progress import write_milestone

    credential = None
    wps_available, wps_degraded_reason = True, None
    if backend == "deepseek":
        if budget.max_model_calls < 1 or budget.max_estimated_usd <= 0:
            raise ProviderFailure("SEMI_FINISHED_SDK_BUDGET_EXHAUSTED")
        _verify_sdk_configuration(ctx)
        credential = _credential()
        preview = _harness_module("preview")
        with _phase_span(ctx, "semi_finished.wps_preflight"):
            wps_available, wps_degraded_reason = _probe_wps_availability(
                preview, store.root, ctx.run_id, context_label="制作"
            )
        guard()
    # Make the identical namespace available in an editable checkout as well
    # as in an installed wheel, without having to import draft.py in the Worker.
    package_index_class()
    work = _work_directory(ctx)
    output = work / "draft"
    env = _environment(harness)

    work_id = work.name
    def _on_ocr_progress(*, event, source_title, page, project_pages_total, project_ocr_total, ocr_done,
                         ocr_total, ocr_live, ocr_cached, docx_blocks_total=0, xlsx_sheets_total=0, **_source_progress):
        counts = {"tender_pages_total": project_pages_total, "project_ocr_total": project_ocr_total,
                  "tender_docx_blocks_total": docx_blocks_total, "tender_xlsx_sheets_total": xlsx_sheets_total,
                  "ocr_done": ocr_done, "ocr_total": ocr_total, "ocr_cache_hits": ocr_cached}
        if event == "project_open":
            inventory = []
            if project_pages_total:
                inventory.append(f"PDF 共 {project_pages_total} 页，其中 {project_ocr_total} 页需扫描识别")
            if docx_blocks_total:
                inventory.append(f"DOCX 共 {docx_blocks_total} 块")
            if xlsx_sheets_total:
                inventory.append(f"XLSX 共 {xlsx_sheets_total} 张工作表")
            write_milestone(store.root, ctx.run_id, stage=1, work_id=work_id, phase="freezing",
                            detail="已清点招标原件。" + "，".join(inventory) + "。",
                            counts=counts, record_event=True)
        elif event in {"ocr_page_start", "ocr_page_done", "ocr_page_unread", "ocr_page_failed"}:
            status = {"ocr_page_start": "正在识别", "ocr_page_done": "已识别", "ocr_page_failed": "读取失败",
                      "ocr_page_unread": "识别无可用转录，已列为待核"}[event]
            location = f"《{source_title}》" + (f"物理第 {page} 页" if page is not None else "")
            write_milestone(store.root, ctx.run_id, stage=1, work_id=work_id, phase="ocr",
                            detail=f"{location}{status}。项目扫描页 {ocr_done}/{ocr_total}，"
                                   f"已复用 {ocr_cached} 页，新识别 {ocr_live} 页。",
                            counts=counts, ocr_source_title=source_title, ocr_page=page,
                            record_event=event in {"ocr_page_failed", "ocr_page_unread"} or
                            (event == "ocr_page_done" and (ocr_done == 1 or ocr_done % 5 == 0)))

    write_milestone(
        store.root, ctx.run_id, stage=1, work_id=work_id, phase="freezing",
        detail="正在核对招标文件与公司资料…",
    )
    try:
        with _phase_span(ctx, "semi_finished.freeze_inputs", {"backend": backend}):
            manifest, title, ocr = freeze_inputs(ctx, data, work, guard, backend=backend, credential=_ocr_credential,
                                                 on_progress=_on_ocr_progress)
        ocr_reserved = ocr_run_reserve(ctx) if backend == "deepseek" else Decimal(0)

        roles_accounting = _tender_file_roles_accounting(ocr.get("tender_file_roles_usage"))
        budget = _deduct_tender_file_roles_budget(budget, roles_accounting)
        scan_total = ocr["ocr_read_pages"]
        coverage = (f"原生可读 {ocr['native_text_pages']} 页，其中 {ocr['pua_symbol_pages']} 页有符号待核，"
                    f"扫描页已识别 {scan_total} 页，空白 {ocr['blank_pages']} 页")
        if ocr["ocr_unread_pages"]:
            coverage += f"，附件扫描页待核 {ocr['ocr_unread_pages']} 页"
        if ocr["unread_native_pages"]:
            coverage += f"，未取得可用文字 {ocr['unread_native_pages']} 页"
        native_counts = {key: ocr.get(key, 0) for key in ("tender_docx_blocks_total", "tender_xlsx_sheets_total")}
        if "tender_main_docx_blocks_total" in ocr:
            native_counts["tender_main_docx_blocks_total"] = ocr["tender_main_docx_blocks_total"]
        parts = [f"招标 PDF 共 {ocr['project_pages_total']} 页。{coverage}"] if ocr["project_pages_total"] else []
        if native_counts["tender_docx_blocks_total"]:
            parts.append(f"DOCX 共 {native_counts['tender_docx_blocks_total']} 块")
        if native_counts["tender_xlsx_sheets_total"]:
            parts.append(f"官方 XLSX 共 {native_counts['tender_xlsx_sheets_total']} 张工作表")
        write_milestone(
            store.root, ctx.run_id, stage=1, work_id=work_id, phase="sdk_running",
            detail="。".join(parts + ["正在核对招标要求…"]),
            docx_default_source_id=ocr.get("docx_default_source_id"), xlsx_default_source_id=ocr.get("xlsx_default_source_id"),
            counts={**native_counts, "tender_pages_total": ocr["project_pages_total"],
                    "ocr_done": scan_total + ocr["ocr_unread_pages"],
                    "project_ocr_total": ocr["project_ocr_total"], "ocr_total": ocr["project_ocr_total"],
                    "ocr_cache_hits": ocr["ocr_cache_hits"] + ocr["simulated_ocr_cache_hits"]},
        )
        host_published_version = None
        published_via = "strict"
        timeout_strict_publish = False
        if backend == "deepseek":
            guard()
            sdk_deadline = min(deadline, time.monotonic() + _sdk_time_limit_seconds(write_scope))

            def sdk_guard():
                guard(sdk_deadline)

            try:
                with _phase_span(ctx, "semi_finished.sdk_runner", {"write_scope": write_scope}):
                    money = _sdk_runner(ctx, work, manifest, output, harness, env, budget, sdk_guard, sdk_deadline,
                                        credential=credential, ocr_reserved=ocr_reserved,
                                        wps_available=wps_available, wps_degraded_reason=wps_degraded_reason)
            except _PublishLimitSettled as exc:
                write_milestone(
                    store.root, ctx.run_id, stage=4, work_id=work_id, phase="publishing",
                    detail="发稿自动修订已达上限，正在检查是否可无红线带警示保底出稿…",
                    record_event=True,
                )
                fallback = _try_host_publish(
                    ctx, harness, manifest["path"], output, title, env, work, guard, deadline,
                    allow_degraded=True, credential=credential,
                )
                if not fallback or not fallback.get("version"):
                    fail_status, fail_reason = _read_host_publish_failure(output)
                    if fail_status == "hard_blocked":
                        write_milestone(
                            store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                            detail="发稿自动修订已达上限，仍存在红线阻断项未能自动消解。",
                            publish_failure_reason="hard_blocked",
                            record_event=True,
                        )
                    elif fail_status == "render_error":
                        write_milestone(
                            store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                            detail=f"草稿无红线阻断，但自动保底渲染失败：{fail_reason}。",
                            publish_failure_reason=fail_reason,
                            record_event=True,
                        )
                    else:
                        write_milestone(
                            store.root, ctx.run_id, stage=4, work_id=work_id, phase="failed",
                            detail="发稿自动修订已达上限，自动保底出稿未成功，请查看重发日志。",
                            publish_failure_reason="failed",
                            record_event=True,
                        )
                    raise
                money = exc.summary
                host_published_version = fallback["version"]
                published_via = "degraded_fallback" if fallback.get("guardrail_mode") == "degraded_with_warnings" else "strict"
            except _TimeLimitDraftSettled as exc:
                fallback = _try_strict_timeout_publish(
                    ctx, harness, manifest.get("path"), output, title, env, work, guard, deadline,
                    wps_available=wps_available, write_scope=write_scope, manifest_sha256=manifest.get("sha256"),
                )
                _capture_timeout_diagnostics(ctx, work, output, manifest.get("sha256"),
                                             adopted_version=(fallback or {}).get("version"))
                if not fallback or not fallback.get("version"):
                    raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT") from None
                money = exc.summary
                host_published_version = fallback["version"]
                timeout_strict_publish = True
            except ProviderFailure as exc:
                if getattr(exc, "code", None) != "SEMI_FINISHED_TIME_LIMIT":
                    raise
                existing = (_verified_strict_release_for_current_draft(output, manifest.get("sha256"))
                            if wps_available else None)
                _capture_timeout_diagnostics(ctx, work, output, manifest.get("sha256"), adopted_version=existing)
                if not existing:
                    raise
                cost_ceiling = min(_sdk_cost_ceiling_usd(write_scope), budget.max_estimated_usd - ocr_reserved)
                money = _conservative_timeout_money(work, cost_ceiling)
                host_published_version = existing
                timeout_strict_publish = True
            if host_published_version is None:
                rescued_ver, rescued_mode = _rescue_unpublished_draft(
                    ctx, harness, manifest.get("path"), output, title, env, work, store, work_id, guard, deadline,
                    allow_degraded=True, write_scope=write_scope, credential=credential,
                )
                if rescued_ver is not None:
                    host_published_version = rescued_ver
                    published_via = "degraded_fallback" if rescued_mode == "degraded_with_warnings" else "strict"
        else:
            write_milestone(
                store.root, ctx.run_id, stage=3, work_id=work_id, phase="offline_draft",
                detail="正在执行本地离线草拟与发稿自动检查…",
            )
            command = [sys.executable, "-B", "-m", __name__, "offline", str(harness), manifest["path"], str(output)]
            env["COMPANY_BID_OFFLINE_PROJECT_TITLE"] = title
            env["DSH_BID_WRITE_SCOPE"] = write_scope
            with work_slot("render", ctx=ctx):
                code = run_process(command, cwd=work, env=env, stdout_path=work / "offline-stdout.private.log",
                                   stderr_path=work / "offline-stderr.private.log", guard=guard, deadline=deadline, gated=True)
            if code:
                raise ProviderFailure("SEMI_FINISHED_OFFLINE_DRAFT_FAILED")
            money = {"provider_calls": 0, "known_usage_calls": 0, "unknown_usage_calls": 0, "estimated_cost_usd": 0,
                     "known_usage_cost_estimate_usd": 0, "unknown_reserved_usd": 0}
        write_milestone(
            store.root, ctx.run_id, stage=5, work_id=work_id, phase="publishing",
            detail=("内容编写已完成（无红线阻断项），正在带警示保底导出 Word 文件…"
                    if published_via == "degraded_fallback"
                    else "内容编写与发稿检查已完成，正在导出最终 Word 文件…"),
        )
        if backend == "offline" and ocr.get("main_tender_format") == "docx":
            version, docs, delivery = _official_release(output, manifest["sha256"], backend=backend, refresh_offline=True)
        else:
            release_options = {
                "backend": backend,
                "host_published_version": host_published_version,
                "allow_degraded": host_published_version is not None and not timeout_strict_publish,
                "wps_available": wps_available,
                "wps_degraded_reason": wps_degraded_reason,
            }
            if timeout_strict_publish:
                release_options["allow_wps_degraded"] = False
            with _phase_span(ctx, "semi_finished.official_release", {"published_via": published_via}):
                version, docs, delivery = _official_release(output, manifest["sha256"], **release_options)
        guardrail_status, guardrail_warnings = _release_guardrail_meta(output, version)
    except RefreshFailure as exc:
        write_milestone(store.root, ctx.run_id, stage=5, work_id=work_id, phase="failed",
                        detail="WPS 刷域未通过，未发布 Word 文件。", refresh_error_reason=exc.reason)
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise ProviderFailure("SEMI_FINISHED_INPUT_OR_RELEASE_INVALID") from None
    guard()
    write_milestone(
        store.root, ctx.run_id, stage=5, work_id=work_id, phase="completed",
        detail=("两份 Word 文件已带警示保底生成，请优先复核《待办与风险清单》顶部未消解项。"
                if guardrail_status != "passed" else "两份 Word 文件已生成并校验完成。"),
        counts=({"tender_docx_blocks_read": native_counts["tender_docx_blocks_total"],
                 "tender_xlsx_sheets_read": native_counts["tender_xlsx_sheets_total"]} if backend == "offline" else None),
    )
    ocr_fee_cny = PAGE_PRICE_CNY * ocr["ocr_calls"]
    merged_money = _merge_tender_file_roles_money(money, roles_accounting)
    stats = {"backend": backend, "version": version, "guardrail_status": guardrail_status, "bid_delivery": delivery,
             "published_via": published_via, "write_scope": write_scope,
             **ocr, "ocr_reserved_upper_usd": str(ocr_reserved),
             **_tender_file_roles_stats(roles_accounting),
             "ocr_page_fee_estimate_cny": str(ocr_fee_cny), "claim_review_calls": 0,
             "unread_supplement_count": len(_json(Path(manifest["path"]))["unread_supplements"]),
             "elapsed_seconds": round(time.monotonic() - started, 3),
             "priority_counts": priority_counts(docs["issues_docx"]),
             **{key: merged_money[key] for key in ("provider_calls", "known_usage_calls", "unknown_usage_calls",
                                                    "estimated_cost_usd", "known_usage_cost_estimate_usd", "unknown_reserved_usd")},
             **_cny_money_summary(merged_money, ocr_cny=ocr_fee_cny)}
    if guardrail_warnings is not None:
        stats["guardrail_warnings"] = guardrail_warnings
    selected_habits: list[str] = []
    selected_letters: list[str] = []
    ev_log = output / "tool-events.private.jsonl"
    if ev_log.is_file():
        try:
            for line in ev_log.read_text("utf-8").splitlines():
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("tool") == "bid_writing_playbook" and ev.get("ok"):
                    for hid in (ev.get("arguments") or {}).get("habit_ids") or ["all"]:
                        if isinstance(hid, str) and hid not in selected_habits:
                            selected_habits.append(hid)
                elif ev.get("tool") == "bid_company_letter_templates" and ev.get("ok"):
                    for tid in (ev.get("arguments") or {}).get("template_ids") or ["all"]:
                        if isinstance(tid, str) and tid not in selected_letters:
                            selected_letters.append(tid)
        except Exception:
            pass
    if selected_habits:
        stats["selected_writing_habits"] = selected_habits
    if selected_letters:
        stats["selected_letter_templates"] = selected_letters
    clean_audit_path = output / "clean-room-audit.private.json"
    if clean_audit_path.is_file():
        try:
            ca = _json(clean_audit_path)
            stats["clean_room_summary"] = {
                "status": ca.get("status"),
                "candidate_count": int(ca.get("candidate_count") or 0),
                "applied_count": int(ca.get("applied_count") or 0),
                "counts_by_action": ca.get("counts_by_action") or {},
                "cost_cny": (ca.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    tpl_audit_path = output / "template-audit.private.json"
    if tpl_audit_path.is_file():
        try:
            ta = _json(tpl_audit_path)
            stats["template_audit_summary"] = {
                "status": ta.get("status"),
                "candidate_count": int(ta.get("candidate_count") or 0),
                "allowed_count": int(ta.get("allowed_count") or 0),
                "rejected_count": int(ta.get("rejected_count") or 0),
                "cost_cny": (ta.get("meta") or {}).get("cost_cny"),
            }
        except Exception:
            pass
    refs = {role: ctx.store_bytes(_DOCUMENTS[role][0], blob, DOCX_MEDIA_TYPE) for role, blob in docs.items()}
    return {"files": refs, "semi_finished_summary": stats}


def _offline_draft(harness, manifest, output, title):
    # The subprocess has its own environment because the standalone MCP uses
    # environment-bound state and several Workers can draft concurrently.
    write_scope = os.environ.get("DSH_BID_WRITE_SCOPE", "business_only")
    sys.path.insert(0, harness)
    os.environ.update(DSH_BID_MANIFEST=manifest, DSH_BID_OUTPUT=output, DSH_BID_PUBLISH_MODE="semi_finished")
    import draft
    import guardrail
    import knowledge

    sources = knowledge._knowledge()
    company = sources.company["name"]
    company_missing = not company or company == "【待补公司名称】"
    cover_company = "____________" if company_missing else company
    if company_missing:
        company = "【待办-P2：核填投标人公司名称】"

    def write(role, key, order, blocks):
        draft.call("draft_write", {"doc": role, "key": key, "order": order, "blocks": blocks})

    def para(text):
        return {"type": "p", "text": text}

    def heading(text):
        return {"type": "heading", "text": text}

    write("bid", "cover", 1, [{"type": "title", "text": "投标文件"},
          {"type": "title", "text": title}, para("投标人：" + cover_company + "（盖单位章）"),
          para("法定代表人或委托代理人：________（签字）"), para("____年__月__日")])
    toc = [{**heading("目录"), "page_break_before": True}, {"type": "toc"}]
    review_items = []
    for scope, assessment in guardrail._evaluation_sources(sources).items():
        navigation = [["评审项目", "本稿对应位置与页码"]]
        positions = []
        for (source_id, unit), locations in assessment["sources"].items():
            original = (sources.docx_rows | sources.pdf_rows | sources.xlsx_rows)[source_id]
            label = {"pages": "页", "blocks": "块", "cells": "单元格"}[unit]
            positions.append(original["title"] + " · " + label + " " +
                             "、".join(str(n) for n in sorted(locations)))
        for name in assessment["items"].values():
            anchor = f"review_item_{len(review_items) + 1}"
            navigation.append([name, f"[[link:{anchor}|{name}]]（第 [[page:{anchor}]] 页）"])
            review_items.extend([{**heading(name), "level": 2, "anchor": anchor},
                                 para("评审原表：" + "；".join(positions) + "。【待办-P2：逐项核对本项证明和响应材料】")])
        label = "初步评审索引表" if scope == "初步评审" else scope + "评审索引表"
        toc.extend([heading(label), {"type": "table", "rows": navigation}])
    write("bid", "toc", 2, toc)
    write("bid", "business", 3, [{**heading("商务响应"), "page_break_before": True},
          para("本次使用平台离线草拟。请对照冻结的采购原件逐条核定资格、指定格式及签章位置。"),
          para("采购原件：" + sources.main_row["title"]),
          *[para(("项目补充文件：" if row.get("role") == "project_supplement" else "采购随附文件：") + row["title"])
            for key, row in sources.pdf_rows.items() if key != sources.main_row["source_id"]],
          para("项目名称：" + title),
          para("投标人：" + company), para("投标报价：【待办-P1：填写报价】　大小写金额及分项合计须一致。"),
          *review_items])
    facts = [row for row in sources.facts if row["fact_id"] in {
        "profile-company_name", "profile-legal_representative", "profile-registered_address",
        "profile-unified_social_credit_code", "profile-established_date",
    }]
    evidence = [{"type": "group", "group_id": row["group_id"], "caption": row["title"]}
                for row in sources.groups.values() if row["category"] == "business_license"]
    write("bid", "company", 4, [heading("公司基本情况"),
          *[para(row["label"] + "：" + row["value"]) for row in facts], *evidence])
    official = [heading("随附表式核对")]
    whole_forms = dict(guardrail.word_response_attachments(sources))
    for sid in whole_forms:
        official.extend([para(sources.docx_rows[sid]["title"]), {"type": "issued_form", "source_id": sid}])
    if sources.main_tender["format"] == "docx":
        for sid, block in guardrail.word_response_tables(sources):
            if sid not in whole_forms:
                official.append(para(f"{sources.docx_rows[sid]['title']} · 块 {block}"))
                official.append({"type": "source_table", "source_id": sid, "block": block})
    else:
        for sid, row in sources.docx_rows.items():
            if sid not in whole_forms and row.get("role") != "project_supplement":
                official.append(para(row["title"]))
                for block in sources.docx_blocks[sid]:
                    if block["type"] == "table" and block["rows"]:
                        official.append({"type": "table", **{k: block[k] for k in ("rows", "widths", "merges")}})
    xlsx_issue_notes = []
    for sid, sheets in sources.xlsx_sheets.items():
        for sheet in sheets:
            official.append(para(f"官方招标附件《{sources.xlsx_rows[sid]['title']}》 · {sheet['name']}"))
            for kind, value, coordinate, display in guardrail.xlsx_commercial_terms(sheet):
                if value[0] == "rate":
                    kind = "最高投标折扣率"
                    display = f"{display}（{value[1]}）"
                official.append(para(f"{kind}：{display}"))
                xlsx_issue_notes.append(f"官方招标附件《{sources.xlsx_rows[sid]['title']}》{coordinate}：{kind}为 {display}，核对原表口径。")
            uncached = [cell["coordinate"] for row in sheet["rows"] for cell in row["cells"]
                        if cell.get("formula_cache_status") == "missing"]
            if uncached:
                official.append(para(f"【待办-P1：核对 {len(uncached)} 个无缓存值的官方原表公式】"))
                xlsx_issue_notes.append(f"原表无缓存值公式（共 {len(uncached)} 处）：" + "、".join(uncached[:8]))
    if len(official) > 1:
        write("bid", "forms", 5, official)
    technical_blocks = [heading("技术方案")]
    if write_scope == "business_plus_tech_l1":
        technical_blocks.extend([
            {**heading("1. 项目理解与重难点编制提纲"), "level": 2, "anchor": "tech_l1_overview"},
            para("招标原件摘要：" + sources.main_row["title"]),
            *[para(("项目补充文件：" if row.get("role") == "project_supplement" else "采购随附文件：") + row["title"])
              for key, row in sources.pdf_rows.items() if key != sources.main_row["source_id"]],
            para("【待办-P1：技术负责人结合本标工况补写重难点分析与应对方案】"),
            {**heading("2. 技术条款点对点应答表（技术偏离表）"), "level": 2, "anchor": "tech_l1_spec_response"},
            {"type": "table", "rows": [
                ["序号", "招标技术条款/参数要求", "招标原文位置", "响应情况", "偏离说明与待补事项"],
                ["1", "【待办-P1：摘录并核对招标技术条款/参数要求】", "【待办-P1：填写招标原件对应条款位置与页码】",
                 "【待办-P1：技术负责人核定响应指标与偏离结论】", "【待办-P1：技术负责人核定响应指标与偏离结论】"],
            ]},
            {**heading("3. 实施组织、进度计划与质量 QHSE 方案提纲"), "level": 2, "anchor": "tech_l1_plan_qhse"},
            para("【待办-P1：技术负责人补写实施方案、质量控制与应急预案细则】"),
            para("【待办-P2：插入项目组织架构图与进度横道图】"),
            {**heading("4. 拟投入主要设备与检测仪器表"), "level": 2, "anchor": "tech_l1_equipment"},
            {"type": "table", "rows": [
                ["序号", "设备/仪器名称", "规格型号", "数量", "来源（自有/租赁）", "检定/证明核验"],
                ["1", "【待办-P2：按公司设备台账核填拟投入机具】", "", "", "", "【待办-P2：核附设备检定/购置证明】"],
            ]},
        ])
    else:
        technical_blocks.append(para("【待办-P1：技术正文待编】"))
    write("bid", "technical", 6, technical_blocks)
    if sources.authorizations:
        write("bid", "decisions", 7, [heading("本次经办决定"),
                                      *[para(row["statement"]) for row in sources.authorizations]])
    p1_items = ["核定大小写报价、税费、分项合计及本项目的拟派人员。", *xlsx_issue_notes]
    if write_scope == "business_plus_tech_l1":
        p1_items.append(
            "技术标 L1 接手事项：核定技术条款点对点应答表/偏离表结论，补写各技术子节实施细则，并核填拟投入设备表及进度图示。"
        )
    issues = [
        ("P0 否决条款及资格证明", ["逐项核对原件的实质性条款，按项目范围核验有效证照和资格证明。"]),
        ("P1 报价与项目决定", p1_items),
        ("P2 补件与签章", ["补齐签字、盖章、授权及公司档案以外的项目证明材料。"]),
        ("P3 条款及版式澄清", ["核对采购原件和随附表式的格式、提交时点及需要采购人澄清的商务条件。"]),
    ]
    if sources.unread_supplements:
        issues[2][1].append("本次补充资料中有无法原生读取的文件，须经办确认或转交可编辑 PDF、DOCX。")
    for sid, pages in sources.unread_ocr_pages.items():
        title = sources.pdf_rows[sid]["title"]
        label = f"《{title}》" if len(title) <= 160 else sid
        issues[2][1].extend(f"【待办-P2：核对{label}物理第 {number} 页的扫描原件】" for number in sorted(pages))
    if company_missing:
        issues[2][1].append("核实投标人公司全称，并填入封面和商务响应的投标人栏。")
    write("issues", "intro", 0, [para(guardrail.TODO_CLEAR_NOTICE)])
    for i, (label, rows) in enumerate(issues, 1):
        write("issues", "p" + str(i - 1), i, [heading(label),
              {"type": "table", "rows": [["序号", "经办事项"], *[[str(j), item] for j, item in enumerate(rows, 1)]]}])
    draft.call("draft_publish", {"project_title": title})


def _republish_draft(harness, manifest, output, allow_degraded_flag, title):
    sys.path.insert(0, harness)
    os.environ.update(DSH_BID_MANIFEST=manifest, DSH_BID_OUTPUT=output, DSH_BID_PUBLISH_MODE="semi_finished")
    import draft

    result_path = Path(output) / "host-publish-result.private.json"
    allow_degraded = allow_degraded_flag == "1"
    try:
        receipt = draft.publish_current(title, allow_degraded=allow_degraded)
    except draft.GuardrailRejected as exc:
        result_path.write_text(json.dumps({
            "status": "hard_blocked" if exc.hard_count > 0 else "soft_blocked",
            "review_id": exc.review_id,
            "tier_counts": exc.tier_counts,
        }, ensure_ascii=False), encoding="utf-8")
        sys.exit(2)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raw_message = str(exc).strip()
        safe_message = (raw_message if raw_message and len(raw_message) <= 160
                        and not any(tok in raw_message for tok in (":\\", ":/", "Traceback", "\n", "\r"))
                        else "渲染或排版校验异常")
        result_path.write_text(json.dumps({
            "status": "render_error",
            "error": safe_message,
        }, ensure_ascii=False), encoding="utf-8")
        sys.exit(3)
    result_path.write_text(json.dumps({
        "status": "published",
        "version": receipt["version"],
        "guardrail_mode": receipt.get("guardrail_mode", "strict"),
        "claim_review_id": receipt["claim_review_id"],
    }, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    if not wait_for_parent():
        sys.exit(1)
    mode, *arguments = sys.argv[1:]
    if mode == "offline":
        _offline_draft(*arguments, os.environ["COMPANY_BID_OFFLINE_PROJECT_TITLE"])
    elif mode == "republish":
        _republish_draft(*arguments, os.environ["COMPANY_BID_OFFLINE_PROJECT_TITLE"])
    elif mode == "sdk":
        sys.argv = arguments
        runpy.run_path(arguments[0], run_name="__main__")
    else:
        sys.exit(1)
