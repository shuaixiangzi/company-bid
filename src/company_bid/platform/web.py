"""Same-origin SPA static hosting for the M4 Vue workbench under /app."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse


_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".map": "application/json; charset=utf-8",
}


def resolve_web_dist(explicit: Path | None = None) -> Path | None:
    """Locate the built frontend dist directory without leaking outside it."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))
    elif env_path := os.environ.get("COMPANY_BID_M4_WEB_DIST"):
        candidates.append(Path(env_path))
    else:
        candidates.append(Path(__file__).resolve().parents[3] / "frontend" / "dist")
        candidates.append(Path(__file__).resolve().parent / "web_dist")
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir() and (resolved / "index.html").is_file():
            return resolved
    return None


def _safe_asset(root: Path, relative: str) -> Path | None:
    cleaned = relative.lstrip("/")
    if not cleaned or "\x00" in cleaned:
        return None
    try:
        target = (root / cleaned).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


def install_web_routes(app: FastAPI, *, web_dist: Path | None = None) -> bool:
    """Mount the single-page app under /app while preserving all REST routes."""
    dist_root = resolve_web_dist(web_dist)
    if dist_root is None:
        return False
    index_file = dist_root / "index.html"

    def _file_response(path: Path, *, immutable: bool = False) -> Response:
        media_type = _MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        cache_control = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache_control})

    @app.get("/", include_in_schema=False)
    def web_root_redirect():
        return RedirectResponse(url="/app/projects", status_code=302)

    @app.get("/app", include_in_schema=False)
    def web_app_root():
        return _file_response(index_file)

    @app.get("/app/{asset_path:path}", include_in_schema=False)
    def web_app_route(asset_path: str):
        # Missing asset files under /app/assets/ must 404 rather than return HTML.
        if asset_path.startswith("assets/"):
            target = _safe_asset(dist_root, asset_path)
            if target is None:
                return JSONResponse({"detail": "not_found"}, status_code=404)
            return _file_response(target, immutable=True)
        target = _safe_asset(dist_root, asset_path)
        if target is not None and target.suffix.lower() in _MIME_TYPES:
            return _file_response(target)
        return _file_response(index_file)

    return True
