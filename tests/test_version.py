"""Tests for application version metadata and /healthz exposure."""

from __future__ import annotations

import json
from pathlib import Path

from company_bid import APP_VERSION, __version__, get_version_info


def test_version_defaults_and_build_meta(monkeypatch, tmp_path: Path) -> None:
    meta_file = tmp_path / "build-meta.json"
    meta_file.write_text(
        json.dumps(
            {
                "version": "2026.12.25",
                "revision": "afecf23f7fe78a83d437a6c0b51cd2ac343018a1",
                "built_at": "2026-12-25 08:30 +08:00",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("COMPANY_BID_BUILD_META_FILE", str(meta_file))
    monkeypatch.delenv("COMPANY_BID_APP_VERSION", raising=False)
    monkeypatch.delenv("COMPANY_BID_APP_REVISION", raising=False)
    monkeypatch.delenv("COMPANY_BID_BUILD_TIME", raising=False)
    get_version_info.cache_clear()

    try:
        info = get_version_info()
        assert __version__ == APP_VERSION
        assert info["version"] == "2026.12.25"
        assert info["display"] == "v2026.12.25"
        assert info["revision"] == "afecf23"
        assert info["built_at"] == "2026-12-25 08:30 +08:00"
    finally:
        get_version_info.cache_clear()


def test_version_env_overrides_build_meta(monkeypatch, tmp_path: Path) -> None:
    meta_file = tmp_path / "build-meta.json"
    meta_file.write_text(json.dumps({"version": "2026.12.20", "revision": "1111111"}), encoding="utf-8")
    monkeypatch.setenv("COMPANY_BID_BUILD_META_FILE", str(meta_file))
    monkeypatch.setenv("COMPANY_BID_APP_VERSION", "2026.12.26")
    monkeypatch.setenv("COMPANY_BID_APP_REVISION", "deadbeef12345678")
    monkeypatch.setenv("COMPANY_BID_BUILD_TIME", "2026-12-26 09:00 +08:00")
    get_version_info.cache_clear()

    try:
        info = get_version_info()
        assert info == {
            "version": "2026.12.26",
            "display": "v2026.12.26",
            "revision": "deadbee",
            "built_at": "2026-12-26 09:00 +08:00",
        }
    finally:
        get_version_info.cache_clear()
