"""Drive the official DeepSeek Harness SDK over stdio with an isolated MCP profile."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path


PROVIDER = "deepseek-official"
MODEL = "deepseek-flash"
OFFICIAL_DSH_VERSION = "0.2.2-rc.5"
DISABLED_ROWS = (
    "deepseek-llm-api-extensions",
    "session-log-deepseek",
    "plugin-package-inventory-deepseek",
    "tool-fs",
    "tool-working-directory",
    "subprocess",
    "pty",
    "terminal-bash",
    "terminal-pwsh",
    "persistent-bash",
    "persistent-pwsh",
    "mcp-resources",
)
_HARNESS_RETRIEVAL_ENV = (
    "COMPANY_BID_M2_DSN",
    "COMPANY_BID_M2_ROOT",
    "COMPANY_BID_EMBEDDING_PROVIDER",
    "COMPANY_BID_DASHSCOPE_KEY_FILE",
    "COMPANY_BID_DASHSCOPE_API_KEY",
    "COMPANY_BID_HARNESS_LIGHT_SEARCH",
    "COMPANY_BID_WPS_REMOTE_URL",
    "COMPANY_BID_WPS_REMOTE_TOKEN",
    "COMPANY_BID_WPS_REMOTE_TIMEOUT",
    "COMPANY_BID_WPS_REQUIRED",
    "DSH_WPS_AVAILABLE",
    "DSH_WPS_DEGRADED_REASON",
    "DSH_BID_SEMANTIC_AUDIT_CREDENTIAL_FILE",
)
SYSTEM_PROMPT = "你是负责当前委托任务的助手。只使用当前会话提供的任务和工具。"


def write_record(path, **record):
    with path.open("a", encoding="utf-8") as output:
        record = {"at": datetime.now(UTC).isoformat(), **record}
        output.write(json.dumps(record, ensure_ascii=False) + "\n")


def frozen_file(path, content):
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError(f"Frozen setup differs: {path.name}")
    else:
        with path.open("xb") as output:
            output.write(content)


def profile_setup(args, cwd):
    mcp_environment = {}
    if getattr(args, "platform_budget", None):
        # The platform child constructs this path from its own installed or
        # checked-out source roots. Do not inherit the operator's Node options.
        mcp_environment["PYTHONPATH"] = os.environ.get("PYTHONPATH", "")
        mcp_environment["PYTHONNOUSERSITE"] = "1"
    for name in ("COMPANY_BID_EMBEDDING_MODEL_DIR", "COMPANY_BID_EMBEDDING_DISABLED"):
        if name in os.environ:
            mcp_environment[name] = os.environ[name]
    if args.enable_mcp_ocr:
        mcp_environment["DSH_BID_OCR_CREDENTIAL_FILE"] = str(args.key_file)
    if args.enable_claim_review:
        mcp_environment["DSH_BID_REVIEW_CREDENTIAL_FILE"] = str(args.key_file)
    overlay = "".join(f"- id: {row}\n  disabled: true\n" for row in DISABLED_ROWS)
    overlay += """- id: llm-deepseek
  config:
    streamIdleTimeoutMs: 240000
    retryPolicy:
      mode: normal
      maxRetries: 2
      retryableCodes:
        - EMPTY_RESPONSE
        - RATE_LIMIT
        - SERVER
        - TIMEOUT
        - TRANSPORT
        - MALFORMED_RESPONSE
        - STREAM_CLOSED
      backoff:
        initialDelayMs: 1000
        maxDelayMs: 8000
        jitterRatio: 0.1
- insert:
    - id: comparison-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        transport: stdio
        serverName: {namespace}
        command: {command}
        args: {arguments}
        cwd: {cwd}
        env: !!js |-
          Object.assign({environment}, Object.fromEntries({dynamic_env}.filter(name => process.env[name] !== undefined).map(name => [name, process.env[name]])))
        startupTimeoutMs: 80000
        toolCallTimeoutMs: 1200000
        failOnStartupError: true
        reconnect:
          enabled: false
""".format(
        namespace=json.dumps(args.mcp_namespace),
        command=json.dumps(str(args.mcp_command)),
        arguments=json.dumps(args.mcp_arg),
        cwd=json.dumps(str(cwd)),
        environment=json.dumps(mcp_environment),
        dynamic_env=json.dumps(_HARNESS_RETRIEVAL_ENV),
    )
    return overlay.encode()


class HarnessSdk:
    def __init__(self, process, trace, replies, session_id, namespace, api_key):
        self.process = process
        self.trace = trace
        self.replies = replies
        self.session_id = session_id
        self.namespace = f"mcp__{namespace}__"
        self.api_key = api_key
        self.rpc_id = 0
        self.open_tools = {}
        self.turn_terminal = None

    def record(self, **record):
        write_record(self.trace, session_id=self.session_id, **record)

    def handle_event(self, payload):
        if payload["sessionId"] != self.session_id:
            raise RuntimeError("Unexpected SDK session")
        event = payload["event"]
        event_type = event["type"]
        data = event["data"]
        identity = {"event": event_type, "seq": event["seq"], "time_ms": event["time"]}
        for key in ("turn", "step"):
            if key in data:
                identity[key] = data[key]
        if event_type == "tool/call":
            call_id = data["callId"]
            tool = data["name"]
            allowed = tool.startswith(self.namespace)
            logged_tool = tool if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tool) else "<invalid-name>"
            self.open_tools[call_id] = (logged_tool, event["time"], allowed)
            self.record(**identity, tool=logged_tool, tool_call_id=call_id, in_namespace=allowed)
            # Let the official runtime return UNKNOWN_TOOL to the model. The
            # isolated tree and wire policy keep that tool unregistered.
        elif event_type == "tool/result":
            message = data["message"]
            call_id = message["toolCallId"]
            name, started, allowed = self.open_tools.pop(call_id, (None, event["time"], None))
            is_error = message.get("isError", False)
            self.record(
                **identity, tool=name, tool_call_id=call_id,
                elapsed_ms=event["time"] - started, is_error=is_error, in_namespace=allowed,
                error_code=data.get("error", {}).get("code"),
            )
            if allowed is False and not is_error:
                raise RuntimeError("Out-of-namespace tool unexpectedly succeeded")
        elif event_type == "assistant/message":
            message = data["message"]
            self.record(
                **identity, usage=data.get("usage"),
                interrupted=data.get("interrupted", False),
            )
            for block in message["content"]:
                if block["type"] == "text":
                    write_record(
                        self.replies, **identity,
                        text=block["text"].replace(self.api_key, "[REDACTED]"),
                    )
        elif event_type == "turn/end":
            self.turn_terminal = data["reason"]["kind"]
            self.record(
                **identity, finish_reason=self.turn_terminal,
                error_code=data["reason"].get("error", {}).get("code"),
            )
        elif event_type in (
            "step/start", "step/end", "turn/start", "assistant/attempt",
            "compaction/start", "compaction/end", "llm/retry", "llm/retry-started",
        ):
            self.record(**identity)
        elif event_type == "session-log-deepseek/delivery-accepted":
            raise RuntimeError("Unexpected session-log upload")

    def _send(self, frame):
        self.process.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.rpc_id += 1
        frame = {"jsonrpc": "2.0", "id": self.rpc_id, "method": method}
        if params is not None:
            frame["params"] = params
        self._send(frame)
        for line in self.process.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                self.record(event="invalid_sdk_frame")
                continue
            notification = reply.get("method")
            if notification and "id" in reply:
                self._send({"jsonrpc": "2.0", "id": reply["id"], "error": {
                    "code": -32601, "message": "Host capability is unavailable",
                }})
            elif notification == "session.event":
                self.handle_event(reply["params"])
            elif notification == "session.status":
                self.record(event=notification, status=reply["params"]["status"])
            elif reply.get("id") == self.rpc_id:
                if "error" in reply:
                    error = reply["error"]
                    message = str(error.get("message")).replace(self.api_key, "[REDACTED]")
                    self.record(event="rpc_error", method=method, code=error.get("code"), message=message)
                    raise RuntimeError(f"SDK {method} failed with RPC code {error.get('code')}")
                return reply["result"]
        raise RuntimeError(f"SDK closed during {method}")


def runtime_environment(args, run_dir, api_key):
    if os.name == "nt":
        names = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                 "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
    else:
        names = ("LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")
    env = {name: os.environ[name] for name in names if name in os.environ}
    isolated = {"home": run_dir / "home", "tmp": run_dir / "tmp"}
    for path in isolated.values():
        path.mkdir(exist_ok=True)
    if os.name == "nt":
        system32 = Path(env.get("SYSTEMROOT", "C:/Windows")) / "System32"
        path_entries = (str(args.node.parent), str(system32), str(system32 / "WindowsPowerShell/v1.0"))
    else:
        path_entries = tuple(dict.fromkeys((
            str(args.node.parent), str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin",
        )))
    env.update(
        PATH=os.pathsep.join(path_entries),
        HOME=str(isolated["home"]), USERPROFILE=str(isolated["home"]),
        TEMP=str(isolated["tmp"]), TMP=str(isolated["tmp"]), TMPDIR=str(isolated["tmp"]),
        APPDATA=str(isolated["home"]), LOCALAPPDATA=str(isolated["home"]),
        DSH_HOME=str(isolated["home"] / "dsh"),
        DSH_SYSTEM_PROMPT=SYSTEM_PROMPT,
        DSH_COMPARISON_HTTP_LEDGER=str(run_dir / "provider-calls.jsonl"),
        DSH_COMPARISON_MCP_NAMESPACE=args.mcp_namespace,
        DEEPSEEK_API_KEY=api_key,
    )
    for name in _HARNESS_RETRIEVAL_ENV:
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def verify_platform_settlement(args, run_dir, env):
    budget = json.loads(args.platform_budget.read_text(encoding="utf-8"))
    report = run_dir / "settlement.private.json"
    stderr = run_dir / "settlement-stderr.private.log"
    script = Path(__file__).with_name("settle-platform.mjs")
    settlement_env = {name: value for name, value in env.items()
                      if name not in ("DEEPSEEK_API_KEY", "BID_PLATFORM_BUDGET",
                                      "DSH_BID_SEMANTIC_AUDIT_CREDENTIAL_FILE",
                                      "COMPANY_BID_M2_DSN", "COMPANY_BID_DASHSCOPE_API_KEY",
                                      "COMPANY_BID_WPS_REMOTE_TOKEN")}
    timeout = min(10, budget["deadline"] / 1000 - time.time())
    if timeout <= 0:
        raise RuntimeError("Platform SDK deadline elapsed before settlement")
    with report.open("xb") as output, stderr.open("xb") as errors:
        try:
            check = subprocess.run([str(args.node), str(script), str(run_dir)], env=settlement_env,
                                   stdout=output, stderr=errors, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Platform SDK settlement timed out") from exc
    summary = json.loads(report.read_text(encoding="utf-8")) if check.returncode == 0 else {}
    if (not summary.get("reconciled") or summary.get("budget_stop_reason") or summary.get("over_reservation")
            or not summary.get("completed_turn") or not 1 <= summary["provider_calls"] <= budget["max_calls"]):
        raise RuntimeError("Platform SDK ledger or completed turn could not be authenticated")
    estimated = Decimal(str(summary["estimated_cost_usd"]))
    admission = Decimal(str(summary["maximum_admission_usd"]))
    limit = Decimal(budget["limit_nanos"]) / 1_000_000_000
    if (not estimated.is_finite() or not admission.is_finite() or not 0 <= estimated <= admission <= limit):
        raise RuntimeError("Platform SDK ledger exceeded the configured budget")


def run(args):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,70}", args.session_id):
        raise ValueError("Invalid SDK session ID")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,24}", args.mcp_namespace):
        raise ValueError("Invalid comparison MCP namespace")
    key_env = getattr(args, "key_env", None)
    api_key = (os.environ.get(key_env, "") if key_env else args.key_file.read_text(encoding="utf-8-sig")).strip()
    if re.fullmatch(r"[^\s]+", api_key) is None:
        raise ValueError("A configured credential must contain one token")
    run_dir = args.engine / "sessions" / args.session_id
    run_dir.mkdir(parents=True, exist_ok=True)
    cwd = run_dir / "workspace"
    cwd.mkdir(exist_ok=True)
    if any(cwd.iterdir()):
        raise ValueError("The Harness workspace must be empty")
    overlay = run_dir / "mcp-only.cordis.patch.yml"
    frozen_file(overlay, profile_setup(args, cwd))
    locked_settings = {
        "harness_version": OFFICIAL_DSH_VERSION, "provider": PROVIDER, "model": MODEL,
        "reasoning_effort": args.effort, "session_id": args.session_id,
        "wire_observer_sha256": hashlib.sha256(Path(__file__).with_name("verify-wire.mjs").read_bytes()).hexdigest(),
    }
    frozen_file(run_dir / "settings.json", json.dumps(locked_settings, sort_keys=True).encode())
    env = runtime_environment(args, run_dir, api_key)
    if args.prompt is None and not args.resume:
        raise ValueError("A first launch requires a prompt")
    trace = run_dir / "sdk-trace.jsonl"
    reply_path = run_dir / "assistant-text.jsonl"
    if trace.exists() != args.resume:
        raise ValueError("Existing trace requires explicit --resume; a fresh run requires a fresh session ID")
    log_path = run_dir / "runtime-stderr.log"
    launch = [
        str(args.node), "--import", Path(__file__).with_name("verify-wire.mjs").as_uri(),
        str(args.cli), "--profile", "sdk-minimal", "--patch", str(overlay),
    ]
    platform_budget = getattr(args, "platform_budget", None)
    if platform_budget:
        if args.resume or args.enable_claim_review or args.enable_mcp_ocr:
            raise ValueError("Platform runs use a fresh two-document session without external review or OCR")
        env["BID_PLATFORM_BUDGET"] = str(platform_budget)
        launch[3:3] = ["--import", Path(__file__).with_name("budget-v3.mjs").as_uri()]
    semantic_key_file: Path | None = None
    if platform_budget and api_key:
        semantic_key_file = run_dir / ".semantic-audit.key"
        semantic_key_file.write_text(api_key, encoding="utf-8")
        try:
            os.chmod(semantic_key_file, 0o600)
        except OSError:
            pass
        env["DSH_BID_SEMANTIC_AUDIT_CREDENTIAL_FILE"] = str(semantic_key_file)
    started = time.monotonic()
    # Prevent an automatically rerun prompt if the caller stops after the
    # durable receipt but before the corresponding turn terminal.
    prompt = args.prompt.read_bytes() if args.prompt else b""
    prompt_sha256 = hashlib.sha256(prompt).hexdigest() if prompt else None
    if prompt_sha256 and trace.exists():
        for line in trace.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record.get("event") == "prompt_intent" and record["prompt_sha256"] == prompt_sha256:
                raise ValueError("This prompt has already been sent or attempted on the same session")
    try:
        with subprocess.Popen(
            launch, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, encoding="utf-8", errors="replace", bufsize=1,
        ) as process:
            from threading import Thread

            def copy_runtime_stderr():
                with log_path.open("a", encoding="utf-8") as output:
                    for line in process.stderr:
                        output.write(line.replace(api_key, "[REDACTED]"))
                        output.flush()

            drain_stderr = Thread(target=copy_runtime_stderr, daemon=True)
            drain_stderr.start()
            sdk = HarnessSdk(process, trace, reply_path, args.session_id, args.mcp_namespace, api_key)
            try:
                sdk.record(
                    event="runtime_start", harness_version=OFFICIAL_DSH_VERSION, resumed=args.resume,
                    host_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                )
                initialized = sdk.request("initialize", {
                    "cwd": str(cwd), "provider": PROVIDER, "model": MODEL,
                    "reasoningEffort": args.effort,
                })
                sdk.record(event="runtime_initialized", **initialized)
                if args.resume:
                    sdk.request("session/resume", {"sessionId": args.session_id})
                    sdk.record(event="runtime_resumed")
                if prompt:
                    sdk.record(event="prompt_intent", prompt_sha256=prompt_sha256)
                    receipt = sdk.request("session/prompt", {
                        "sessionId": args.session_id,
                        "contentBlocks": [{"type": "text", "text": prompt.decode("utf-8-sig")}],
                    })
                    sdk.record(event="prompt_receipt", **receipt)
                    sdk.request("session/wait", {"sessionId": args.session_id})
                sdk.request("shutdown")
                returncode = process.wait(timeout=25)
                sdk.record(
                    event="runtime_finished", returncode=returncode, finish_reason=sdk.turn_terminal,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
            except (OSError, RuntimeError, ValueError) as exc:
                sdk.record(
                    event="runtime_error", error_type=type(exc).__name__,
                    error=str(exc).replace(api_key, "[REDACTED]"),
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=25)
                drain_stderr.join(timeout=10)
    finally:
        if semantic_key_file is not None:
            try:
                semantic_key_file.unlink(missing_ok=True)
            except OSError:
                pass
    if platform_budget:
        verify_platform_settlement(args, run_dir, env)
    print(f"SDK result: {sdk.turn_terminal or 'no_new_turn'}; evidence: {run_dir}", flush=True)
    return returncode or (1 if prompt and sdk.turn_terminal != "completed" else 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine", "node", "cli", "mcp-command"):
        parser.add_argument(f"--{name}", type=lambda value: Path(value).resolve(), required=True)
    credential = parser.add_mutually_exclusive_group(required=True)
    credential.add_argument("--key-file", type=lambda value: Path(value).resolve())
    credential.add_argument("--key-env")
    parser.add_argument("--platform-budget", type=lambda value: Path(value).resolve())
    parser.add_argument("--mcp-arg", action="append", default=[])
    parser.add_argument("--mcp-namespace", default="bid")
    parser.add_argument("--enable-mcp-ocr", action="store_true",
                        help="allow the fixed local MCP server to read the OCR credential file")
    parser.add_argument("--enable-claim-review", action="store_true",
                        help="allow the fixed local bid MCP server to invoke the independent prepublication reviewer")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--effort", choices=("off", "low", "high", "max"), default="high")
    parser.add_argument("--prompt", type=lambda value: Path(value).resolve())
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.key_env and (args.enable_claim_review or args.enable_mcp_ocr):
        parser.error("External MCP tools require their separately selected credential file")
    try:
        return run(args)
    except (OSError, RuntimeError, ValueError) as exc:
        message = type(exc).__name__ if args.platform_budget else f"{type(exc).__name__}: {exc}"
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
