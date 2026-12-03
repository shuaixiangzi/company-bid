"""Lease-bound execution of the two-document business draft workflow."""

from __future__ import annotations

from collections import Counter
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
import sys
import time
import unicodedata
from uuid import uuid4

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from ..provider import ProviderFailure
from ..storage import _sync_directory, digest
from .quotas import RunBudget, work_slot
from .semi_finished_inputs import freeze_inputs, proof_groups, verified_cards, write_json_binding
from .semi_finished_process import run_process, wait_for_parent
from .store import DOCX_MEDIA_TYPE


_RELEASE = re.compile(r"[0-9a-f]{64}\Z")
_DOCUMENTS = {"bid_docx": ("bid.docx", "投标文件.docx"), "issues_docx": ("issues.docx", "待办与风险清单.docx")}
_SCHEMA = "bid.semi-finished-release.v1"
_OFFICIAL_SDK = "0.2.2-rc.5"
_KEY_ENV = "COMPANY_BID_DEEPSEEK_API_KEY"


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


def package_index_class():
    package = harness_dir()
    if find_spec("deepseek_harness") is None:
        sys.path.append(str(package.parent))
    return import_module("deepseek_harness.package_index").PackageIndex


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
        "semi_finished_runner.py", "semi_finished_inputs.py", "semi_finished_process.py",
        "pdf_embedded.py", "tender_embedded_intake.py")]
    paths.extend(root / name for name in (
        "server.py", "draft.py", "preview.py", "wps_export.ps1", "guardrail.py", "knowledge.py",
        "freeze_blind.py", "package_index.py", "business-semi-finished.zh.md", "runner/run_sdk.py",
        "runner/verify-wire.mjs", "runner/budget-v3.mjs", "runner/settled-usage.mjs", "runner/settle-platform.mjs"))
    paths.extend(source.parent / name for name in ("rendering.py", "intake.py", "evidence.py"))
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
        return {"node": str(node), "node_sha256": _hash(node), "cli": str(cli), "cli_sha256": _hash(cli),
                "package_sha256": _hash(package_path), "version": _OFFICIAL_SDK,
                "provider": "deepseek-official", "model": "deepseek-flash", "effort": "low"}
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        raise ProviderFailure("SEMI_FINISHED_SDK_CONFIGURATION_INVALID") from None


def _environment(harness: Path) -> dict:
    names = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "ProgramFiles",
             "ProgramFiles(x86)", "ProgramW6432", "PATH", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in names if key in os.environ}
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
            reservations = [json.loads(line) for line in ledger if line.endswith("\n")]
        write_json_binding(work, "settlement-conservative.private.json", {
            "status": "partial_no_terminal_usage",
            "unknown_reserved_calls": len(reservations),
            "unknown_reserved_usd": sum(row["reserved_nanos"] for row in reservations) / 1_000_000_000,
        })
    except (OSError, ValueError, KeyError, TypeError):
        # The original ledger and its durable per-call reservations remain.
        pass


def _sdk_runner(ctx, work, manifest, output, harness, env, budget, guard, deadline):
    if budget.max_model_calls < 1 or budget.max_estimated_usd <= 0:
        raise ProviderFailure("SEMI_FINISHED_SDK_BUDGET_EXHAUSTED")
    sdk = sdk_configuration()
    if ctx.execution_config.get("semi_finished_sdk", sdk) != sdk:
        raise ProviderFailure("SEMI_FINISHED_SDK_CONFIGURATION_CHANGED")
    credential = _credential()
    cost_ceiling = min(Decimal("0.20"), budget.max_estimated_usd)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")
    meter = write_json_binding(work, "meter-config.private.json", {
        "deadline": int((time.time() + remaining) * 1000), "max_calls": budget.max_model_calls,
        "limit_nanos": int(cost_ceiling * 1_000_000_000), "output": str(output),
    })
    session_id = "platform-" + uuid4().hex
    sdk_output = work / "sdk"
    session = sdk_output / "sessions" / session_id
    command = [sys.executable, "-B", "-m", __name__, "sdk", str(harness / "runner/run_sdk.py"),
               "--engine", str(sdk_output), "--node", sdk["node"], "--cli", sdk["cli"], "--key-env", _KEY_ENV,
               "--mcp-command", sys.executable, "--mcp-arg=-B", f"--mcp-arg={harness / 'server.py'}",
               "--mcp-arg=--manifest", f"--mcp-arg={manifest['path']}",
               "--mcp-arg=--output", f"--mcp-arg={output}", "--mcp-arg=--mode", "--mcp-arg=semi-finished",
               "--session-id", session_id, "--effort", "low", "--platform-budget", meter["path"],
               "--prompt", str(harness / "business-semi-finished.zh.md")]
    # The shared model slot prevents a separate platform model job from
    # bypassing configured concurrency while this bounded SDK turn runs.
    quota = getattr(ctx.executor.store, "quota", None)
    with work_slot("model", ctx=ctx):
        _acquire_purchase_intent(ctx, guard)
        if quota:
            quota.db.reserve_sdk_budget(ctx.executor.store.claim, cost_ceiling)
        try:
            returncode = run_process(command, cwd=work, env={**env, _KEY_ENV: credential},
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
    summary = _json(settlement_file)
    if (not summary.get("reconciled") or summary.get("over_reservation")
            or Decimal(str(summary["estimated_cost_usd"])) > cost_ceiling
            or summary["provider_calls"] > budget.max_model_calls):
        raise ProviderFailure("SEMI_FINISHED_SDK_LEDGER_INVALID")
    if returncode or not summary.get("completed_turn") or summary["provider_calls"] < 1:
        raise ProviderFailure("SEMI_FINISHED_SDK_TURN_FAILED")
    if quota:
        quota.db.settle_sdk_budget(ctx.executor.store.claim, Decimal(str(summary["estimated_cost_usd"])))
    return summary


def _official_release(output: Path, manifest_sha256: str, *, backend: str):
    releases = output / "releases"
    directories = [path for path in releases.iterdir() if path.is_dir() and _RELEASE.fullmatch(path.name)]
    if not directories:
        raise ProviderFailure("SEMI_FINISHED_RELEASE_MISSING")
    if backend == "offline":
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
    if (_hash(review_file) != review_id or review.get("binding") != binding
            or review.get("review", {}).get("passed") is not True):
        raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    docs = {role: (release / public_name).read_bytes() for role, (_, public_name) in _DOCUMENTS.items()}
    if any(sha256(docs[role]).hexdigest() != receipt["files"][name] for role, (_, name) in _DOCUMENTS.items()):
        raise ProviderFailure("SEMI_FINISHED_RELEASE_INVALID")
    return release.name, docs


_PRIORITY = re.compile(r"(?<![A-Za-z0-9])P([0-3])(?![A-Za-z0-9])", re.I)


def priority_counts(content: bytes) -> dict:
    """Count actionable rows or list paragraphs from the published checklist."""
    word = Document(BytesIO(content))
    counts = Counter({f"P{i}": 0 for i in range(4)})
    current = None
    for element in word.element.body:
        if element.tag == qn("w:p"):
            paragraph = Paragraph(element, word._body)
            text = unicodedata.normalize("NFKC", paragraph.text).strip()
            match = _PRIORITY.search(text)
            if paragraph.style.name.startswith("Heading"):
                if match is not None and len(text) < 80:
                    current = "P" + match[1]
                elif paragraph.style.name in {"Heading 1", "Heading 2"}:
                    current = None
                continue
            if current and re.match(r"^(?:P[0-3][-－]?\d+|[0-9]+[.)、]|[•·-])\s*", text):
                counts[current] += 1
        elif element.tag == qn("w:tbl") and current:
            table = Table(element, word._body)
            counts[current] += sum(any(cell.text.strip() for cell in row.cells) for row in list(table.rows)[1:])
    return dict(counts)


def run_semi_finished(ctx, data) -> dict:
    started = time.monotonic()
    config = ctx.execution_config
    backend = config.get("platform_model_backend", "offline")
    if backend not in {"offline", "deepseek"}:
        raise ProviderFailure("SEMI_FINISHED_BACKEND_INVALID")
    budget = RunBudget.from_dict(config["platform_budget"]) if "platform_budget" in config else RunBudget()
    deadline = started + min(900, budget.max_execution_seconds)
    lease = getattr(ctx.executor.store, "guard", None)

    def guard():
        if lease is not None:
            lease.check()
        if time.monotonic() >= deadline:
            raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")

    guard()
    harness = harness_dir()
    # Make the identical namespace available in an editable checkout as well
    # as in an installed wheel, without having to import draft.py in the Worker.
    package_index_class()
    work = _work_directory(ctx)
    output = work / "draft"
    env = _environment(harness)
    try:
        manifest, title = freeze_inputs(ctx, data, work, guard)
        if backend == "deepseek":
            money = _sdk_runner(ctx, work, manifest, output, harness, env, budget, guard, deadline)
        else:
            command = [sys.executable, "-B", "-m", __name__, "offline", str(harness), manifest["path"], str(output)]
            env["COMPANY_BID_OFFLINE_PROJECT_TITLE"] = title
            with work_slot("render", ctx=ctx):
                code = run_process(command, cwd=work, env=env, stdout_path=work / "offline-stdout.private.log",
                                   stderr_path=work / "offline-stderr.private.log", guard=guard, deadline=deadline, gated=True)
            if code:
                raise ProviderFailure("SEMI_FINISHED_OFFLINE_DRAFT_FAILED")
            money = {"provider_calls": 0, "known_usage_calls": 0, "unknown_usage_calls": 0, "estimated_cost_usd": 0,
                     "known_usage_cost_estimate_usd": 0, "unknown_reserved_usd": 0}
        version, docs = _official_release(output, manifest["sha256"], backend=backend)
    except (OSError, ValueError, KeyError, TypeError):
        raise ProviderFailure("SEMI_FINISHED_INPUT_OR_RELEASE_INVALID") from None
    guard()
    stats = {"backend": backend, "version": version, "guardrail_status": "passed",
             "ocr_calls": 0, "claim_review_calls": 0,
             "unread_supplement_count": len(_json(Path(manifest["path"]))["unread_supplements"]),
             "elapsed_seconds": round(time.monotonic() - started, 3),
             "priority_counts": priority_counts(docs["issues_docx"]),
             **{key: money[key] for key in ("provider_calls", "known_usage_calls", "unknown_usage_calls",
                                             "estimated_cost_usd", "known_usage_cost_estimate_usd", "unknown_reserved_usd")}}
    refs = {role: ctx.store_bytes(_DOCUMENTS[role][0], blob, DOCX_MEDIA_TYPE) for role, blob in docs.items()}
    return {"files": refs, "semi_finished_summary": stats}


def _offline_draft(harness, manifest, output, title):
    # The subprocess has its own environment because the standalone MCP uses
    # environment-bound state and several Workers can draft concurrently.
    sys.path.insert(0, harness)
    os.environ.update(DSH_BID_MANIFEST=manifest, DSH_BID_OUTPUT=output, DSH_BID_PUBLISH_MODE="semi_finished")
    import draft
    import knowledge

    sources = knowledge._knowledge()
    company = sources.company["name"]

    def write(role, key, order, blocks):
        draft.call("draft_write", {"doc": role, "key": key, "order": order, "blocks": blocks})

    def para(text):
        return {"type": "p", "text": text}

    def heading(text):
        return {"type": "heading", "text": text}

    write("bid", "cover", 1, [{"type": "title", "text": "投标文件"},
          {"type": "title", "text": title}, para("投标人：" + company + "（盖单位章）"),
          para("法定代表人或委托代理人：________（签字）"), para("____年__月__日")])
    write("bid", "toc", 2, [{**heading("目录"), "page_break_before": True}, {"type": "toc"}])
    write("bid", "business", 3, [{**heading("商务响应"), "page_break_before": True},
          para("本次使用平台离线草拟。请对照冻结的采购原件逐条核定资格、指定格式及签章位置。"),
          para("采购原件：" + sources.pdf_row["title"]),
          *[para(("项目补充文件：" if row.get("role") == "project_supplement" else "采购随附文件：") + row["title"])
            for key, row in sources.pdf_rows.items() if key != sources.pdf_row["source_id"]],
          para("项目名称：" + title),
          para("投标人：" + company), para("投标报价：【待填】　大小写金额及分项合计须一致。")])
    facts = [row for row in sources.facts if row["fact_id"] in {
        "profile-company_name", "profile-legal_representative", "profile-registered_address",
        "profile-unified_social_credit_code", "profile-established_date",
    }]
    evidence = [{"type": "group", "group_id": row["group_id"], "caption": row["title"]}
                for row in sources.groups.values() if row["category"] == "business_license"]
    write("bid", "company", 4, [heading("公司基本情况"),
          *[para(row["label"] + "：" + row["value"]) for row in facts], *evidence])
    official = [heading("随附表式核对")]
    for sid, row in sources.docx_rows.items():
        if row.get("role") != "project_supplement":
            official.append(para(row["title"]))
            for block in sources.docx_blocks[sid]:
                if block["type"] == "table" and block["rows"]:
                    official.append({"type": "table", **{k: block[k] for k in ("rows", "widths", "merges")}})
    if len(official) > 1:
        write("bid", "forms", 5, official)
    write("bid", "technical", 6, [heading("技术方案"), para("【待补】技术正文由项目经办另行完成。")])
    if sources.authorizations:
        write("bid", "decisions", 7, [heading("本次经办决定"),
                                      *[para(row["statement"]) for row in sources.authorizations]])
    issues = [
        ("P0 否决条款及资格证明", ["逐项核对原件的实质性条款，按项目范围核验有效证照和资格证明。"]),
        ("P1 报价与项目决定", ["核定大小写报价、税费、分项合计及本项目的拟派人员。"]),
        ("P2 补件与签章", ["补齐签字、盖章、授权及公司档案以外的项目证明材料。"]),
        ("P3 条款及版式澄清", ["核对采购原件和随附表式的格式、提交时点及需要采购人澄清的商务条件。"]),
    ]
    if sources.unread_supplements:
        issues[2][1].append("本次补充资料中有无法原生读取的文件，须经办确认或转交可编辑 PDF、DOCX。")
    for i, (label, rows) in enumerate(issues, 1):
        write("issues", "p" + str(i - 1), i, [heading(label),
              {"type": "table", "rows": [["序号", "经办事项"], *[[str(j), item] for j, item in enumerate(rows, 1)]]}])
    draft.call("draft_publish", {"project_title": title})


if __name__ == "__main__":
    if not wait_for_parent():
        sys.exit(1)
    mode, *arguments = sys.argv[1:]
    if mode == "offline":
        _offline_draft(*arguments, os.environ["COMPANY_BID_OFFLINE_PROJECT_TITLE"])
    elif mode == "sdk":
        sys.argv = arguments
        runpy.run_path(arguments[0], run_name="__main__")
    else:
        sys.exit(1)
