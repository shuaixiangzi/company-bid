"""Application release version and build metadata."""

from __future__ import annotations

import json
import os
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

APP_VERSION = "2026.12.25.3"

_BUILD_META_CANDIDATES = (
    Path("/app/build-meta.json"),
    Path(__file__).resolve().parents[2] / "build-meta.json",
)


def _read_build_meta() -> dict[str, Any]:
    env_path = os.environ.get("COMPANY_BID_BUILD_META_FILE", "").strip()
    candidates = (Path(env_path),) + _BUILD_META_CANDIDATES if env_path else _BUILD_META_CANDIDATES
    for path in candidates:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def _detect_git_revision() -> str:
    repo_root = Path(__file__).resolve().parents[2]
    if not (repo_root / ".git").exists():
        return ""
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            timeout=2,
            text=True,
        ).strip()
    except Exception:
        return ""


@lru_cache(maxsize=1)
def get_version_info() -> dict[str, str]:
    """Return runtime application version metadata for /healthz and UI display."""
    meta = _read_build_meta()
    version = (
        os.environ.get("COMPANY_BID_APP_VERSION", "").strip()
        or str(meta.get("version") or "").strip()
        or APP_VERSION
    )
    revision = (
        os.environ.get("COMPANY_BID_APP_REVISION", "").strip()
        or str(meta.get("revision") or "").strip()
        or _detect_git_revision()
    )
    if len(revision) > 12 and all(c in "0123456789abcdefABCDEF" for c in revision):
        revision = revision[:7]
    built_at = (
        os.environ.get("COMPANY_BID_BUILD_TIME", "").strip()
        or str(meta.get("built_at") or "").strip()
    )
    display = version if version.startswith("v") else f"v{version}"
    return {
        "version": version,
        "display": display,
        "revision": revision,
        "built_at": built_at,
    }
