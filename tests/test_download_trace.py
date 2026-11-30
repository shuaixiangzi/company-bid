import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from company_bid.platform.api import create_app
from company_bid.platform.auth import SESSION_COOKIE, SessionSigner
from company_bid.platform.db import NotFound
from company_bid.platform.observe import PlatformObserver
from company_bid.storage import LocalStore


def test_authorized_download_records_the_served_artifact_in_both_streams(tmp_path):
    actor = uuid4()
    project, run = uuid4().hex, uuid4().hex
    secret = (uuid4().hex + uuid4().hex).encode()
    store = LocalStore(tmp_path / "store")
    ref = store.put_bytes(run, "test.docx", b"private tender canary")

    class DB:
        def get_user(self, uid):
            return {"user_id": uid, "active": True, "role": "superadmin"} if uid == actor.hex else None

        def get_artifact(self, uid, pid, rid, aid, *, diagnostic=False):
            if (uid, pid, rid, aid) != (actor.hex, project, run, ref["artifact_id"]):
                raise NotFound()
            return {**ref, "role": "capture" if diagnostic else "bid_docx"}

    directory = tmp_path / "api"
    app = create_app(DB(), SimpleNamespace(store=store), staging_root=tmp_path / "staging",
                     session_secret=secret, secure_cookies=False, observer=PlatformObserver(directory))
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, SessionSigner(secret).issue(actor))
        base = f"/projects/{project}/runs/{run}"
        assert client.get(base + "/artifacts/" + ref["artifact_id"]).content == b"private tender canary"
        assert client.get(base + "/diagnostics/artifacts/" + ref["artifact_id"]).status_code == 200
        assert client.get(base + "/artifacts/" + uuid4().hex).status_code == 404
    for file in ("events.jsonl", "spans.jsonl"):
        raw = (directory / file).read_text(encoding="utf-8")
        assert "private tender canary" not in raw
        rows = [json.loads(line) for line in raw.splitlines()]
        rows = [row.get("attributes", row) for row in rows]
        assert [r.get("artifact_role") for r in rows] == ["bid_docx", "diagnostic", None]
        assert all((r["project_id"], r["run_id"], r["artifact_id"]) == (project, run, ref["artifact_id"]) for r in rows[:2])
        assert "artifact_id" not in rows[2]
