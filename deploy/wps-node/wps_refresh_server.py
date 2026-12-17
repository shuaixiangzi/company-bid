"""Standalone Windows HTTP service wrapping real WPS COM TOC/field refresh and PDF export.

Zero third-party dependencies (Python 3.10+ stdlib only). Run inside a normal,
non-elevated interactive Windows desktop session where WPS Writer (KWPS.Application)
is installed and registered.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_STORED, BadZipFile, ZipFile


LOGGER = logging.getLogger("company_bid.wps_node")
MAX_DOCX_BYTES = 1024 * 1024 * 1024
DEFAULT_PORT = 18766
DEFAULT_TIMEOUT = 360
DEFAULT_PROBE_TIMEOUT = 25
DEFAULT_MAX_QUEUE = 8
_STAGE_LINE_RE = re.compile(r"WPS_STAGE=([A-Za-z0-9_.-]+)")


def _list_wps_pids() -> set[int]:
    """Return active wps.exe PIDs on Windows without touching user documents."""
    if os.name != "nt":
        return set()
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq wps.exe", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    text = proc.stdout.decode("mbcs", errors="replace")
    pids: set[int] = set()
    for row in csv.reader(text.splitlines()):
        if len(row) >= 2 and row[0].strip().lower() == "wps.exe":
            try:
                pids.add(int(row[1].strip()))
            except ValueError:
                continue
    return pids


def _terminate_wps_pids(pids: set[int]) -> list[int]:
    """Force-terminate only newly spawned hung wps.exe PIDs (never touch pre-existing ones)."""
    if os.name != "nt" or not pids:
        return []
    killed: list[int] = []
    for pid in sorted(pids):
        try:
            proc = subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                killed.append(pid)
        except (OSError, subprocess.SubprocessError):
            continue
    return killed


def _extract_last_stage(raw_output: bytes | str | None) -> str:
    if not raw_output:
        return "unknown"
    if isinstance(raw_output, bytes):
        text = raw_output.decode("utf-8", errors="replace")
    else:
        text = str(raw_output)
    matches = _STAGE_LINE_RE.findall(text)
    return matches[-1] if matches else "unknown"


def _windows_elevated() -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    security.GetTokenInformation.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        elevated, length = wintypes.DWORD(), wintypes.DWORD()
        if not security.GetTokenInformation(
            token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(length)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(elevated.value)
    finally:
        kernel.CloseHandle(token)


def _wps_registry_scopes() -> set[str]:
    import winreg

    def default_value(hive, path, view):
        try:
            with winreg.OpenKey(hive, "Software\\Classes\\" + path, access=winreg.KEY_READ | view) as key:
                return winreg.QueryValueEx(key, None)[0]
        except FileNotFoundError:
            return None

    hives = {"machine": winreg.HKEY_LOCAL_MACHINE, "user": winreg.HKEY_CURRENT_USER}
    scopes: set[str] = set()
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        clsids = {
            value
            for hive in hives.values()
            if isinstance(value := default_value(hive, r"KWPS.Application\CLSID", view), str)
            and re.fullmatch(r"\{[0-9a-fA-F-]{36}\}", value)
        }
        for name, hive in hives.items():
            if any(default_value(hive, f"CLSID\\{clsid}\\LocalServer32", view) for clsid in clsids):
                scopes.add(name)
    return scopes


def _uac_enabled() -> bool:
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
            access=winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "EnableLUA")
            return bool(int(val))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return True


def wps_registration_reason() -> str | None:
    if os.name != "nt":
        return "wps_unavailable"
    try:
        scopes = _wps_registry_scopes()
        if scopes == {"user"} and _uac_enabled() and _windows_elevated():
            return "wps_com_elevated_hkcu_blocked"
        if not scopes:
            return "com_class_not_registered"
        return None
    except OSError:
        return "wps_activation_failed"


def resolve_export_script(explicit: Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    here = Path(__file__).resolve().parent
    candidates.append(here / "wps_export.ps1")
    if len(here.parents) > 1:
        candidates.append(here.parents[1] / "experiments" / "deepseek_harness" / "wps_export.ps1")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("wps_export.ps1 not found alongside wps_refresh_server.py or in experiments/deepseek_harness")


def _error_reason(detail: bytes, default: str) -> str:
    normalized = detail.replace(b"\0", b"").lower()
    if b"regdb_e_classnotreg" in normalized or b"80040154" in normalized:
        return "com_class_not_registered"
    if b"wps_instance_busy" in normalized:
        return "wps_remote_busy"
    return default


def _run_powershell(
    script: Path,
    *args: str,
    timeout: int,
    cwd: Path | None = None,
    stage_root: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key == "DSH_WPS_STAGE" or not key.startswith(("COMPANY_BID_", "DEEPSEEK_", "DSH_", "PG", "WPS_NODE_"))
    }
    if stage_root is not None:
        stage_str = str(stage_root)
        env["DSH_WPS_STAGE"] = stage_str
        env["TEMP"] = stage_str
        env["TMP"] = stage_str
    windows_root = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT")
    program_files = os.environ.get("ProgramFiles")
    if not windows_root or not program_files:
        raise OSError("Windows PowerShell environment is unavailable")
    shell_dir = Path(windows_root) / "System32" / "WindowsPowerShell" / "v1.0"
    env["PSModulePath"] = f"{shell_dir / 'Modules'};{Path(program_files) / 'WindowsPowerShell' / 'Modules'}"
    return subprocess.run(
        [
            str(shell_dir / "powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class WpsRefreshEngine:
    """Single-queue serialized runner around WPS Writer COM."""

    def __init__(
        self,
        *,
        script: Path,
        token: str,
        timeout_seconds: int = DEFAULT_TIMEOUT,
        max_queue: int = DEFAULT_MAX_QUEUE,
        work_root: Path | None = None,
    ) -> None:
        self.script = script
        self.token = token
        self.timeout_seconds = max(30, min(int(timeout_seconds), 900))
        self.max_queue = max(1, int(max_queue))
        self.work_root = work_root
        self._com_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._waiting = 0
        self._in_flight = False
        self._total_ok = 0
        self._total_fail = 0
        self._last_ok_at: str | None = None

    def check_token(self, provided: str | None) -> bool:
        if not self.token:
            return True
        if not provided:
            return False
        return hmac.compare_digest(provided.strip(), self.token)

    def stats(self) -> dict:
        with self._stats_lock:
            return {
                "in_flight": self._in_flight,
                "queued": self._waiting,
                "max_queue": self.max_queue,
                "total_ok": self._total_ok,
                "total_fail": self._total_fail,
                "last_ok_at": self._last_ok_at,
            }

    def probe(self) -> tuple[int, dict]:
        reg_reason = wps_registration_reason()
        if reg_reason is not None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "engine": "WPS",
                "refresh_error_reason": reg_reason,
                **self.stats(),
            }
        acquired = self._com_lock.acquire(timeout=20)
        if not acquired:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "engine": "WPS",
                "refresh_error_reason": "wps_remote_busy",
                **self.stats(),
            }
        before_pids = _list_wps_pids()
        try:
            proc = _run_powershell(self.script, "-Probe", timeout=DEFAULT_PROBE_TIMEOUT)
        except subprocess.TimeoutExpired:
            leaked = _list_wps_pids() - before_pids
            killed = _terminate_wps_pids(leaked)
            LOGGER.warning(
                "WPS probe timeout after %ss (cleaned_new_wps_pids=%s)",
                DEFAULT_PROBE_TIMEOUT,
                killed,
            )
            return HTTPStatus.GATEWAY_TIMEOUT, {
                "ok": False,
                "engine": "WPS",
                "refresh_error_reason": "wps_timeout",
                **self.stats(),
            }
        except OSError:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "engine": "WPS",
                "refresh_error_reason": "wps_activation_failed",
                **self.stats(),
            }
        finally:
            self._com_lock.release()
        if proc.returncode != 0:
            reason = _error_reason(proc.stdout, "wps_activation_failed")
            LOGGER.warning("WPS probe failed rc=%s reason=%s", proc.returncode, reason)
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "engine": "WPS",
                "refresh_error_reason": reason,
                **self.stats(),
            }
        return HTTPStatus.OK, {"ok": True, "engine": "WPS", "refresh_error_reason": None, **self.stats()}

    def refresh_docx(self, raw_docx: bytes, *, expected_sha256: str | None = None) -> tuple[int, bytes, str]:
        reg_reason = wps_registration_reason()
        if reg_reason is not None:
            return self._json_error(HTTPStatus.SERVICE_UNAVAILABLE, reg_reason)

        actual_sha = hashlib.sha256(raw_docx).hexdigest()
        if expected_sha256 and expected_sha256.strip().lower() != actual_sha:
            return self._json_error(HTTPStatus.BAD_REQUEST, "wps_receipt_invalid")

        # Validate DOCX zip envelope before touching WPS COM.
        try:
            with ZipFile(BytesIO(raw_docx), "r") as zf:
                if "word/document.xml" not in zf.namelist():
                    return self._json_error(HTTPStatus.BAD_REQUEST, "wps_export_failed")
        except BadZipFile:
            return self._json_error(HTTPStatus.BAD_REQUEST, "wps_export_failed")

        with self._stats_lock:
            if self._waiting >= self.max_queue:
                return self._json_error(HTTPStatus.SERVICE_UNAVAILABLE, "wps_remote_busy")
            self._waiting += 1

        started = time.monotonic()
        try:
            with self._com_lock:
                with self._stats_lock:
                    self._waiting -= 1
                    self._in_flight = True
                try:
                    return self._execute_refresh(raw_docx, actual_sha, started)
                finally:
                    with self._stats_lock:
                        self._in_flight = False
        except Exception:
            with self._stats_lock:
                self._total_fail += 1
            LOGGER.exception("Unexpected error during WPS refresh")
            return self._json_error(HTTPStatus.INTERNAL_SERVER_ERROR, "wps_export_failed")

    def _execute_refresh(self, raw_docx: bytes, actual_sha: str, started: float) -> tuple[int, bytes, str]:
        LOGGER.info(
            "WPS refresh start sha=%s bytes_in=%s timeout=%ss",
            actual_sha[:12],
            len(raw_docx),
            self.timeout_seconds,
        )
        base_dir = self.work_root
        if base_dir is not None:
            base_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="wps-node-", dir=base_dir, ignore_cleanup_errors=True) as tmp:
            work = Path(tmp)
            (work / "source.docx").write_bytes(raw_docx)
            stage_root = base_dir if base_dir is not None else work.parent
            before_pids = _list_wps_pids()
            try:
                proc = _run_powershell(
                    self.script,
                    "-Folder",
                    str(work),
                    timeout=self.timeout_seconds,
                    cwd=work,
                    stage_root=stage_root,
                )
            except subprocess.TimeoutExpired as exc:
                with self._stats_lock:
                    self._total_fail += 1
                last_stage = _extract_last_stage(exc.stdout)
                leaked = _list_wps_pids() - before_pids
                killed = _terminate_wps_pids(leaked)
                LOGGER.warning(
                    "WPS export timeout after %.1fs sha=%s last_stage=%s cleaned_new_wps_pids=%s",
                    time.monotonic() - started,
                    actual_sha[:12],
                    last_stage,
                    killed,
                )
                return self._json_error(HTTPStatus.GATEWAY_TIMEOUT, "wps_timeout")
            except OSError as exc:
                with self._stats_lock:
                    self._total_fail += 1
                LOGGER.warning("WPS export OSError: %s", exc)
                return self._json_error(HTTPStatus.SERVICE_UNAVAILABLE, "wps_export_failed")

            if proc.returncode != 0:
                leaked = _list_wps_pids() - before_pids
                killed = _terminate_wps_pids(leaked)
                reason = _error_reason(proc.stdout, "wps_export_failed")
                with self._stats_lock:
                    self._total_fail += 1
                encoding = "mbcs" if os.name == "nt" else "utf-8"
                detail_head = proc.stdout.decode(encoding, errors="replace").strip().splitlines()[:5]
                LOGGER.warning(
                    "WPS export failed rc=%s reason=%s sha=%s last_stage=%s cleaned_new_wps_pids=%s detail=%s",
                    proc.returncode,
                    reason,
                    actual_sha[:12],
                    _extract_last_stage(proc.stdout),
                    killed,
                    " | ".join(detail_head),
                )
                status = HTTPStatus.SERVICE_UNAVAILABLE if reason in {"wps_remote_busy", "com_class_not_registered"} else HTTPStatus.BAD_GATEWAY
                return self._json_error(status, reason)

            engine_path = work / "engine.json"
            refreshed_path = work / "refreshed.docx"
            pdf_path = work / "pages.pdf"
            if not (engine_path.is_file() and refreshed_path.is_file() and pdf_path.is_file()):
                with self._stats_lock:
                    self._total_fail += 1
                LOGGER.warning("WPS export missing output files sha=%s", actual_sha[:12])
                return self._json_error(HTTPStatus.BAD_GATEWAY, "wps_receipt_invalid")

            try:
                identity = json.loads(engine_path.read_text(encoding="utf-8-sig"))
                if identity.get("engine") != "WPS" or identity.get("source_sha256") != actual_sha:
                    raise ValueError("engine identity mismatch")
            except (OSError, ValueError, TypeError):
                with self._stats_lock:
                    self._total_fail += 1
                return self._json_error(HTTPStatus.BAD_GATEWAY, "wps_receipt_invalid")

            buf = BytesIO()
            with ZipFile(buf, "w", compression=ZIP_STORED) as zf:
                zf.write(engine_path, arcname="engine.json")
                zf.write(refreshed_path, arcname="refreshed.docx")
                zf.write(pdf_path, arcname="pages.pdf")
            payload = buf.getvalue()

        elapsed = time.monotonic() - started
        with self._stats_lock:
            self._total_ok += 1
            self._last_ok_at = datetime.now(timezone.utc).isoformat()
        LOGGER.info(
            "WPS refresh ok sha=%s pages=%s bytes_in=%s bytes_out=%s elapsed=%.2fs",
            actual_sha[:12],
            identity.get("pageCount"),
            len(raw_docx),
            len(payload),
            elapsed,
        )
        return HTTPStatus.OK, payload, "application/zip"

    @staticmethod
    def _json_error(status: HTTPStatus, reason: str) -> tuple[int, bytes, str]:
        body = json.dumps({"ok": False, "refresh_error_reason": reason}, ensure_ascii=False).encode("utf-8")
        return status, body, "application/json; charset=utf-8"


def make_handler(engine: WpsRefreshEngine):
    class WpsRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            LOGGER.debug("http %s - %s", self.client_address[0], format % args)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            provided = self.headers.get("X-WPS-Token")
            if not engine.check_token(provided):
                body = json.dumps(
                    {"ok": False, "refresh_error_reason": "wps_remote_unauthorized"},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(HTTPStatus.UNAUTHORIZED, body, "application/json; charset=utf-8")
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path != "/health":
                self._send(HTTPStatus.NOT_FOUND, b'{"ok":false,"error":"not_found"}', "application/json")
                return
            if not self._authorized():
                return
            query = parse_qs(parsed.query)
            probe_flag = (query.get("probe") or ["0"])[0] in {"1", "true", "yes"}
            if probe_flag:
                status, payload = engine.probe()
            else:
                reg = wps_registration_reason()
                status = HTTPStatus.OK if reg is None else HTTPStatus.SERVICE_UNAVAILABLE
                payload = {"ok": reg is None, "engine": "WPS", "refresh_error_reason": reg, **engine.stats()}
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path != "/refresh":
                self._send(HTTPStatus.NOT_FOUND, b'{"ok":false,"error":"not_found"}', "application/json")
                return
            if not self._authorized():
                return
            try:
                content_length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                content_length = 0
            if content_length <= 0 or content_length > MAX_DOCX_BYTES:
                status, body, ctype = engine._json_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "wps_export_failed")
                self._send(status, body, ctype)
                return
            raw_docx = self.rfile.read(content_length)
            expected_sha = self.headers.get("X-Source-SHA256")
            status, body, ctype = engine.refresh_docx(raw_docx, expected_sha256=expected_sha)
            self._send(status, body, ctype)

    return WpsRequestHandler


def _configure_logging(log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Company-Bid Windows WPS COM refresh HTTP service")
    parser.add_argument("--host", default=os.environ.get("WPS_NODE_BIND", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WPS_NODE_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--token", default=os.environ.get("WPS_NODE_TOKEN", ""))
    parser.add_argument("--allow-no-token", action="store_true", help="Allow unauthenticated requests (testing only).")
    parser.add_argument("--script", type=Path, default=None, help="Explicit path to wps_export.ps1")
    parser.add_argument("--work-root", type=Path, default=None, help="Short temporary work directory (e.g. C:\\WpsWork)")
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("WPS_NODE_TIMEOUT", str(DEFAULT_TIMEOUT))))
    parser.add_argument("--max-queue", type=int, default=int(os.environ.get("WPS_NODE_MAX_QUEUE", str(DEFAULT_MAX_QUEUE))))
    parser.add_argument("--log-file", type=Path, default=Path(__file__).resolve().parent / "logs" / "wps-node.log")
    args = parser.parse_args()

    _configure_logging(args.log_file)
    token = (args.token or "").strip()
    if not token and not args.allow_no_token:
        parser.error("WPS_NODE_TOKEN (or --token) is required. Pass --allow-no-token only for local isolated testing.")

    script = resolve_export_script(args.script)
    reg_reason = wps_registration_reason()
    if reg_reason == "wps_com_elevated_hkcu_blocked":
        LOGGER.error(
            "当前进程以管理员权限运行，但 WPS COM 仅为当前用户注册（HKCU）。"
            "请关闭管理员终端，在普通用户桌面会话下重新启动本服务！"
        )
    elif reg_reason is not None:
        LOGGER.warning("Startup WPS registration check returned: %s", reg_reason)

    engine = WpsRefreshEngine(
        script=script,
        token=token,
        timeout_seconds=args.timeout,
        max_queue=args.max_queue,
        work_root=args.work_root,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine))
    server.daemon_threads = True
    LOGGER.info(
        "WPS refresh node listening on http://%s:%s (script=%s, token=%s, reg=%s)",
        args.host,
        args.port,
        script,
        "enabled" if token else "disabled",
        reg_reason or "ok",
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down WPS refresh node...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
