"""M4 same-origin SPA hosting, deep-link refresh, and security boundary tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from company_bid.platform.api import create_app
from company_bid.platform.web import resolve_web_dist


class _StubDB:
    def get_user(self, _user_id):
        return None


def _make_client(tmp_path: Path, dist_dir: Path | None) -> TestClient:
    root = tmp_path / "store"
    root.mkdir(parents=True, exist_ok=True)
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    engine = SimpleNamespace(store=SimpleNamespace(root=root))
    app = create_app(
        _StubDB(),  # type: ignore[arg-type]
        engine,
        staging_root=staging,
        session_secret=b"m4-test-session-secret-at-least-32-bytes-long",
        secure_cookies=False,
        web_dist=dist_dir,
    )
    return TestClient(app)


def test_m4_spa_deep_links_assets_and_traversal_defense(tmp_path: Path):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='app'>M4</div>", encoding="utf-8")
    (assets / "main.js").write_text("console.log('ok');", encoding="utf-8")
    (assets / "main.css").write_text("body{margin:0;}", encoding="utf-8")
    secret = tmp_path / "outside.txt"
    secret.write_text("SECRET_OUTSIDE_DIST", encoding="utf-8")

    client = _make_client(tmp_path, dist)

    # Root redirects into /app/projects
    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == "/app/projects"

    # Deep links return index.html so browser refreshes never lose SPA state
    for path in (
        "/app",
        "/app/login",
        "/app/projects",
        "/app/projects/0123456789abcdef0123456789abcdef/runs/fedcba9876543210fedcba9876543210",
        "/app/company",
        "/app/debug",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert "text/html" in resp.headers["content-type"]
        assert "M4" in resp.text
        assert resp.headers["x-content-type-options"] == "nosniff"

    # Built assets keep explicit safe MIME types under nosniff
    js_resp = client.get("/app/assets/main.js")
    assert js_resp.status_code == 200
    assert "text/javascript" in js_resp.headers["content-type"]
    css_resp = client.get("/app/assets/main.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]

    # Missing assets must return 404 (never HTML)
    assert client.get("/app/assets/missing.js").status_code == 404

    # Path traversal cannot escape dist root
    for probe in ("/app/assets/../outside.txt", "/app/..%2Foutside.txt", "/app/../outside.txt"):
        resp = client.get(probe)
        assert "SECRET_OUTSIDE_DIST" not in resp.text

    # REST endpoints remain protected and unshadowed
    assert client.get("/auth/me").status_code == 401
    assert client.get("/projects").status_code == 401
    assert client.get("/company/profile").status_code == 401


def test_m4_built_frontend_dist_is_discoverable():
    dist = resolve_web_dist()
    if dist is None:
        pytest.skip("frontend/dist has not been built yet")
    assert (dist / "index.html").is_file()
    assets = list((dist / "assets").glob("*.js"))
    assert assets, "Built Vite JS bundle missing from frontend/dist/assets"
