"""Intake acceptance against the actual platform API and isolated PostgreSQL."""

from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID, uuid4
from zipfile import ZipFile, ZipInfo
import json

from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
import pytest

from company_bid.platform.api import create_app
from company_bid.platform.archive_assistant_intake import PREFIX, _session_operation
from company_bid.platform.archive_assistant_intake_sources import MAX_PAGES
from company_bid.platform.auth import SESSION_COOKIE, SessionSigner
from company_bid.platform.library_m3 import MaterialPatch, MaterialWrite
from company_bid.platform.uploads import IncomingFile
from test_bulk_archive_ingest import archive_db, pdf


@pytest.fixture
def intake(archive_db, tmp_path, monkeypatch):
    library, admin, member = archive_db
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    secret = (uuid4().hex * 2).encode()
    app = create_app(library.db, SimpleNamespace(store=library.store), staging_root=tmp_path / "stage",
                     session_secret=secret, secure_cookies=False)
    signer = SessionSigner(secret)
    with TestClient(app) as member_client, TestClient(app) as admin_client, TestClient(app) as anonymous:
        for client, actor_id in ((member_client, member), (admin_client, admin)):
            client.cookies.set(SESSION_COOKIE, signer.issue(UUID(actor_id)))
        yield library, admin, member, member_client, admin_client, anonymous


def _png(color):
    with Image.new("RGB", (20, 20), color) as image, BytesIO() as output:
        image.save(output, "PNG")
        return output.getvalue()


def _zip(files):
    with BytesIO() as output:
        with ZipFile(output, "w") as archive:
            for name, content in files:
                archive.writestr(name, content)
        return output.getvalue()


def _upload(client, *files, status=201):
    response = client.post(PREFIX, files=[("files", (name, data, "application/octet-stream")) for name, data in files],
                           data={"instruction": "先核对原图及套包。"})
    assert response.status_code == status, response.text
    return response.json()


def _post(client, session, action, body, status=200):
    response = client.post(f"{PREFIX}/{session['session_id']}/{action}", json=body)
    assert response.status_code == status, response.text
    return response.json()


def _edits(draft):
    keys = ("page_id", "include", "name", "page_role", "structured_facts", "valid_from", "valid_through")
    return {"groups": [{**{key: group[key] for key in ("draft_group_id", "action", "target_group_key", "group_title", "category")},
                        "items": [{key: item[key] for key in keys} for item in group["items"]]}
                       for group in draft["groups"]]}


def test_intake_private_preflight_confirm_edit_member_and_deduplicate(intake, tmp_path):
    library, _, member, client, other, logged_out = intake
    image = _png("orange")
    document = pdf(tmp_path, "合同首页.pdf", [["合同首页", "项目名称：测试管道项目", "合同金额：12万元"]])
    zipped = _zip([("performances/测试管道项目/合同首页.pdf", document.read_bytes())])
    _upload(logged_out, ("合同副页.png", image), status=401)
    session = _upload(client, ("合同副页.png", image), ("档案.zip", zipped))
    assert (session["total_files"], session["total_pages"], session["native_pages"], session["pending_ocr_pages"]) == (2, 2, 1, 1)
    assert session["estimated_ocr_cny"] == "0.0015" and session["requires_ocr_confirmation"] is False
    assert "待识别扫描页" in session["message"] and "¥" not in session["message"]
    assert session["pages"][1]["relative_path"] == "performances/测试管道项目/合同首页.pdf"
    preview = session["pages"][0]["preview_url"]
    assert logged_out.get(preview).status_code == 401
    assert other.get(preview).status_code == 404
    assert client.get(preview).headers["X-Content-Type-Options"] == "nosniff"
    assert client.get(preview).content.startswith(b"\x89PNG")
    malformed = {"content": b"{", "headers": {"Content-Type": "application/json"}}
    assert logged_out.post(f"{PREFIX}/{session['session_id']}/analyze", **malformed).status_code == 401
    assert client.post(f"{PREFIX}/{session['session_id']}/analyze", **malformed).status_code == 422
    assert logged_out.post("/projects", **malformed).status_code == 422
    assert _post(other, session, "analyze", {"confirm_ocr": True}, 404)["detail"] == "intake_session_unavailable"
    with _session_operation(library, session["session_id"]):
        assert _post(client, session, "analyze", {"confirm_ocr": True}, 409)["detail"] == "intake_session_busy"
    draft = _post(client, session, "analyze", {})
    assert draft == _post(client, session, "analyze", {"confirm_ocr": True})
    assert draft["ocr_summary"]["ocr_calls"] == 0
    edited = _edits(draft)
    kept, excluded = edited["groups"]
    excluded["items"][0]["include"] = False
    kept["group_title"] = "人工核对项目"
    kept["items"][0].update(name="经办确认后的名称", page_role="合同范围", structured_facts={"service_scope": "人工录入内容"})
    assert _post(other, session, "commit", edited, 404)["detail"] == "intake_session_unavailable"
    result = _post(client, session, "commit", edited)
    assert (result["created_count"], result["reused_count"], result["deactivated_count"]) == (1, 0, 0)
    group_key = result["group_keys"][0]
    assert _post(client, session, "commit", edited, 409)["detail"] == "intake_already_committed"
    with library.db._transaction() as conn:
        row = conn.execute("SELECT * FROM company_material_versions").fetchone()
        assert row["created_by"] == member and row["title"] == "经办确认后的名称"
        assert row["structured_facts"] == {"service_scope": "人工录入内容", "page_role": "合同范围"}
        assert row["source_metadata"]["actor_id"] == member
        assert row["source_metadata"]["original"]["sha256"] == sha256(image).hexdigest()
        assert row["source_metadata"]["verification_status"] == "auto_indexed"
        created_page = {"page_id": session["pages"][0]["page_id"], "source_sha256": sha256(image).hexdigest(),
                        "physical_page": 1, "rendered_png_sha256": sha256(client.get(preview).content).hexdigest(),
                        "material_id": row["material_id"], "material_version": row["version"], "disposition": "created"}
        audit, = conn.execute("SELECT actor_id, provenance FROM audit_events WHERE action = 'company.assistant.intake_commit'").fetchall()
        assert audit == {"actor_id": member, "provenance": {"schema_version": "bid.assistant-intake-commit-audit.v1",
                         "session_id": session["session_id"], "pages": [created_page], "deactivated_material_ids": []}}
    duplicate = _upload(client, ("合同副页.png", image))
    assert duplicate["cached_ocr_pages"] == 1 and duplicate["pending_ocr_pages"] == 0
    replayed = _post(client, duplicate, "analyze", {"confirm_ocr": False})
    assert replayed["ocr_summary"]["ocr_cache_hits"] == 1 and replayed["ocr_summary"]["ocr_calls"] == 0
    assert replayed["groups"][0]["items"][0]["duplicate_skipped"] is True
    assert replayed["groups"][0]["items"][0]["include"] is False
    repeat = _edits(replayed)
    repeat["groups"][0].update(action="append_existing", target_group_key=group_key)
    repeat["groups"][0]["items"][0]["include"] = True
    assert _post(client, duplicate, "commit", repeat)["reused_count"] == 1
    with library.db._transaction() as conn:
        audits = conn.execute("SELECT actor_id, provenance FROM audit_events WHERE action = 'company.assistant.intake_commit'").fetchall()
        assert len(audits) == 2 and all(row["actor_id"] == member for row in audits)
        by_session = {row["provenance"]["session_id"]: row["provenance"] for row in audits}
        assert by_session[duplicate["session_id"]]["pages"] == [
            {**created_page, "page_id": duplicate["pages"][0]["page_id"], "disposition": "reused"}]


def test_selected_inactive_page_reactivates_existing_material_and_is_searchable(intake):
    library, admin, member, client, admin_client, _ = intake
    cover, scope, acceptance = _png("red"), _png("green"), _png("blue")
    directory = "performances/管道巡检项目/"
    sources = [(directory + "合同首页.png", cover), (directory + "合同范围.png", scope),
               (directory + "验收报告.png", acceptance)]
    initial = _upload(admin_client, ("原始套包.zip", _zip(sources)))
    original_draft = _post(admin_client, initial, "analyze", {"confirm_ocr": True})
    initial_receipt = _post(admin_client, initial, "commit", _edits(original_draft))
    group_key, = initial_receipt["group_keys"]
    with library.db._transaction() as connection:
        originals = {row["structured_facts"]["page_role"]: row for row in connection.execute(
            "SELECT material_id, artifact_id, source_metadata, structured_facts FROM company_material_versions")}
    kept = originals["合同范围"]
    excluded = originals["验收报告"]
    for row in (kept, excluded):
        library.edit_material(admin, row["material_id"], MaterialPatch(expected_version=1, status="inactive"))

    before = client.post("/company/assistant/search", json={"query": "管道巡检"})
    assert before.status_code == 200
    match, = before.json()["matches"]
    assert {row["material_id"] for row in match["materials"]} == {originals["合同首页"]["material_id"]}

    session = _upload(client, ("重新确认.zip", _zip(sources[1:])))
    draft = _post(client, session, "analyze", {})
    requested = _edits(draft)
    group, = requested["groups"]
    assert group["action"] == "append_existing" and group["target_group_key"] == group_key
    selected, skipped = group["items"]
    selected.update(name="经办重核的合同范围", structured_facts={"service_scope": "管道巡检与记录整理"})
    skipped["include"] = False
    receipt = _post(client, session, "commit", requested)
    assert (receipt["created_count"], receipt["reused_count"], receipt["deactivated_count"]) == (0, 1, 0)
    assert _post(client, session, "commit", requested, 409)["detail"] == "intake_already_committed"

    after = client.post("/company/assistant/search", json={"query": "管道巡检"})
    assert after.status_code == 200
    match, = after.json()["matches"]
    assert {row["material_id"] for row in match["materials"]} == {originals["合同首页"]["material_id"], kept["material_id"]}
    reused = next(row for row in match["materials"] if row["material_id"] == kept["material_id"])
    assert reused["name"] == "经办重核的合同范围" and reused["file_url"].endswith("version=3")
    restored_image = client.get(reused["file_url"])
    assert restored_image.status_code == 200

    with library.db._transaction() as connection:
        versions = connection.execute("""SELECT version, availability, artifact_id, created_by, source_metadata, structured_facts
            FROM company_material_versions WHERE material_id = %s ORDER BY version""", (kept["material_id"],)).fetchall()
        assert [(row["version"], row["availability"], row["created_by"]) for row in versions] == [
            (1, "active", admin), (2, "inactive", admin), (3, "active", member)]
        assert {row["artifact_id"] for row in versions} == {kept["artifact_id"]}
        restored = versions[-1]
        assert restored["structured_facts"] == {"page_role": "合同范围", "service_scope": "管道巡检与记录整理"}
        origin = restored["source_metadata"]
        assert origin["original"] == kept["source_metadata"]["original"]
        assert origin["actor_id"] == member and origin["intake_session_id"] == session["session_id"]
        assert origin["container"]["filename"] == "重新确认.zip"
        left_inactive = connection.execute("""SELECT version, availability FROM company_material_versions
            WHERE material_id = %s ORDER BY version DESC LIMIT 1""", (excluded["material_id"],)).fetchone()
        assert left_inactive == {"version": 2, "availability": "inactive"}
        audit, = connection.execute("""SELECT actor_id, provenance FROM audit_events
            WHERE action = 'company.assistant.intake_commit' AND provenance->>'session_id' = %s""", (session["session_id"],)).fetchall()
        assert audit["actor_id"] == member and audit["provenance"]["deactivated_material_ids"] == []
        assert audit["provenance"]["pages"] == [{"page_id": selected["page_id"], "source_sha256": sha256(scope).hexdigest(),
            "physical_page": 1, "rendered_png_sha256": sha256(restored_image.content).hexdigest(),
            "material_id": kept["material_id"], "material_version": 3, "disposition": "reactivated"}]


@pytest.mark.parametrize("bad_name", ["../逃逸.png", "/绝对.png", "C:/绝对.png", "目录/..%2f逃逸.png", "目录\\绕过.png"])
def test_intake_zip_slip_rejected(intake, bad_name):
    client = intake[3]
    zipped_name = bad_name.replace("\\", "/")
    archive = _zip([(zipped_name, _png("black"))])
    # zipfile normalizes backslashes on Windows. Put the raw path into both headers.
    archive = archive.replace(zipped_name.encode(), bad_name.encode())
    response = _upload(client, ("非法.zip", archive), status=422)
    assert response["detail"] == "upload_archive_unsafe"


def test_intake_refuses_link_and_encrypted_pdf(intake):
    client = intake[3]
    link = ZipInfo("目录/链接.png")
    link.create_system = 3
    link.external_attr = 0o120777 << 16
    assert _upload(client, ("链接.zip", _zip([(link, "../目标.png".encode())])), status=422)["detail"] == "upload_archive_unsafe"
    with BytesIO() as output:
        writer = PdfWriter()
        writer.add_blank_page(width=80, height=120)
        writer.encrypt("password")
        writer.write(output)
        assert _upload(client, ("加密.pdf", output.getvalue()), status=422)["detail"] == "upload_encrypted"


def test_intake_accepts_full_length_pdf_and_applies_limit_across_files(intake):
    client = intake[3]
    writer = PdfWriter()
    for _ in range(MAX_PAGES):
        writer.add_blank_page(width=80, height=120)
    with BytesIO() as output:
        writer.write(output)
        document = ("整本.pdf", output.getvalue())
    session = _upload(client, document)
    assert session["total_pages"] == 500
    assert [page["physical_page"] for page in session["pages"]] == list(range(1, 501))
    assert not session["requires_ocr_confirmation"]
    error = _upload(client, ("封面.png", _png("white")), document, status=413)
    assert error["detail"] == "intake_page_limit"


def test_intake_keeps_original_pdf_continuation_in_the_same_package(intake, tmp_path):
    client = intake[3]
    original = pdf(tmp_path, "合同.pdf", [["管道工程施工合同", "项目名称：测试管道项目", "甲方：测试甲方", "乙方：测试乙方",
                                        "合同总金额：16万元", "合同价款：170000元"], ["以下为签署页", "双方签字盖章"]])
    session = _upload(client, ("合同.pdf", original.read_bytes()))
    draft = _post(client, session, "analyze", {})
    group, = draft["groups"]
    assert group["group_title"] == "测试管道项目"
    assert [item["physical_page"] for item in group["items"]] == [1, 2]
    assert [item["page_role"] for item in group["items"]] == ["合同首页、合同价款", "合同签章页"]
    assert "contract_amount_wan" not in group["items"][0]["structured_facts"]


def test_intake_certificate_validity_is_only_the_actual_unambiguous_label(intake, tmp_path):
    client = intake[3]
    original = pdf(tmp_path, "安全生产许可证.pdf", [
        ["安全生产许可证", "签发日期：2025年01月02日", "证书有效期：2026年01月02日", "至2029年01月02日"],
        ["有效期至：2029年01月02日", "有效截止日期：2030年01月02日"],
    ])
    session = _upload(client, ("安全生产许可证.pdf", original.read_bytes()))
    group, = _post(client, session, "analyze", {})["groups"]
    assert [(item["valid_from"], item["valid_through"]) for item in group["items"]] == [
        ("2026-01-02", "2029-01-02"), (None, None),
    ]


def test_intake_ocr_hash_reuse_cost_gate_and_unsupported_candidate(intake, monkeypatch):
    from company_bid.platform import archive_assistant_intake as module

    library, _, _, client, _, _ = intake
    calls = []
    cache = {}
    plans = []
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    monkeypatch.setattr(module.ocr, "lookup", lambda _lib, path, digest, _mode: cache.get(digest))

    def read(_lib, path, digest, _mode):
        calls.append(digest)
        assert sha256(path.read_bytes()).hexdigest() == digest
        if len(calls) == 2:
            return {"text": "", "ocr_status": "failed", "ocr_error_code": "MATERIAL_OCR_OUTPUT_INCOMPLETE", "called": 1}
        cache[digest] = "合同首页\n项目名称：南区管道维护\n业主：甲方公司\n合同金额：15万元"
        return {"text": cache[digest], "ocr_status": "recognized", "ocr_error_code": None, "called": 1}

    def model(_lib, operation, payload, _instructions, schema, *, max_tokens):
        plans.append(operation)
        assert max_tokens == 8000
        items = [{"page_id": page["page_id"], "name": "合同首页", "page_role": "合同首页",
                  "valid_from": "2020-01-01", "valid_through": "2050-01-01", "structured_facts": {
            "contract_amount_wan": 1000, "person_name": "没有出现的人名", "client_name": "甲方公司"}}
                 for page in payload["pages"]]
        return schema.model_validate({"groups": [{"action": "create_new", "group_title": "南区管道维护",
                                                    "category": "performance_contract", "items": items}]})

    monkeypatch.setattr(module.ocr, "read_page", read)
    monkeypatch.setattr(module.provider, "json_call", model)
    orange = _png("orange")
    session = _upload(client, ("合同首页.png", orange), ("合同首页副份.png", orange), ("签章扫描.png", _png("white")))
    assert not calls and not plans
    analyzed = _post(client, session, "analyze", {})
    assert len(calls) == 2 and plans == ["archive_intake"]
    assert analyzed["ocr_summary"] == {"ocr_calls": 2, "ocr_cache_hits": 1, "ocr_failed_pages": 1,
                                       "estimated_ocr_cny": "0.0045"}
    by_status = {item["ocr_status"]: item for group in analyzed["groups"] for item in group["items"]}
    assert by_status["recognized"]["structured_facts"] == {"client_name": "甲方公司", "contract_amount_wan": 15}
    assert by_status["recognized"]["valid_from"] is None and by_status["recognized"]["valid_through"] is None
    assert by_status["failed"]["ocr_error_code"] == "MATERIAL_OCR_OUTPUT_INCOMPLETE"
    assert by_status["failed"]["structured_facts"] == {}
    assert by_status["failed"]["page_role"] == ""
    assert any("资料类别待核" in warning for group in analyzed["groups"] for warning in group["warnings"])
    assert analyzed == _post(client, session, "analyze", {"confirm_ocr": True})
    draft_path = library.store.root / "assistant-intake" / session["session_id"] / "draft.json"
    draft_path.rename(draft_path.with_suffix(".saved"))
    assert analyzed == _post(client, session, "analyze", {"confirm_ocr": True})
    reused = _upload(client, ("合同首页.png", orange))
    assert reused["pending_ocr_pages"] == 0 and reused["cached_ocr_pages"] == 1
    assert len(calls) == 2 and len(plans) == 1
    cached = _post(client, reused, "analyze", {})
    assert cached["ocr_summary"]["ocr_calls"] == 0 and len(calls) == 2 and len(plans) == 2


@pytest.mark.parametrize("kind", ["missing", "duplicate", "invented"])
def test_model_plan_page_disagreement_is_rejected_with_replay_evidence(intake, tmp_path, monkeypatch, kind):
    from company_bid.platform import archive_assistant_intake as module

    library, _, _, client, _, _ = intake
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    calls = []

    def model(_lib, operation, payload, _instructions, schema, *, max_tokens):
        calls.append(operation)
        first, second = (page["page_id"] for page in payload["pages"])
        ids = {"missing": (first,), "duplicate": (first, second, second), "invented": (first, uuid4().hex)}[kind]
        return schema.model_validate({"groups": [{"action": "create_new", "group_title": "合同资料",
            "category": "performance_contract", "items": [{"page_id": page_id, "name": "合同页"} for page_id in ids]}]})

    monkeypatch.setattr(module.provider, "json_call", model)
    original = pdf(tmp_path, "合同资料.pdf", [["管道工程施工合同"], ["以下为签署页"]])
    session = _upload(client, ("合同资料.pdf", original.read_bytes()))
    assert session["native_pages"] == 2
    failure = _post(client, session, "analyze", {}, 502)
    assert failure["detail"] == "intake_model_page_mismatch"
    assert failure == _post(client, session, "analyze", {}, 502)
    assert calls == ["archive_intake"]
    folder = library.store.root / "assistant-intake" / session["session_id"]
    rejected = json.loads((folder / "plan-rejected.json").read_bytes())
    key = {"missing": "missing_page_ids", "duplicate": "duplicate_page_ids", "invented": "unknown_page_ids"}[kind]
    assert rejected[key] and rejected["proposed_plan"]
    assert not (folder / "draft.json").exists() and not (folder / "proposed-plan.json").exists()


def test_intake_superadmin_can_choose_older_social_security_and_explicitly_verify(intake, tmp_path):
    library, admin, _, _, client, _ = intake
    old_content = _png("cyan")
    old_path = tmp_path / "old.png"
    old_path.write_bytes(old_content)
    old, _ = library.add_material(admin, IncomingFile(old_path, "旧社保证明.png", sha256(old_content).hexdigest(), len(old_content)),
                                  MaterialWrite(name="旧社保证明", status="active", category="personnel_social_security",
                                                group_key="li-si", group_title="李四", structured_facts={
                                                    "person_name": "李四", "page_role": "社保证明",
                                                    "social_security_period": "2026-04至2026-06"}))
    new = pdf(tmp_path, "李四.pdf", [["社会保险缴费证明", "姓名：李四", "缴费期间：2026-07至2026-09"]])
    session = _upload(client, ("李四-社保证明.pdf", new.read_bytes()))
    draft = _post(client, session, "analyze", {})
    group = draft["groups"][0]
    assert group["target_group_key"] == "li-si"
    assert group["suggested_deactivate_material_ids"] == [{"material_id": old["material_id"], "name": "旧社保证明"}]
    edited = _edits(draft)
    selected = edited["groups"][0]
    selected["deactivate_material_ids"] = [old["material_id"]]
    selected["items"][0]["structured_facts"]["person_name"] = "其他人"
    assert _post(client, session, "commit", edited, 409)["detail"] == "intake_deactivation_unavailable"
    selected["items"][0]["structured_facts"]["person_name"] = "李四"
    selected["items"][0]["structured_facts"]["social_security_period"] = "2026-07至09月（待核）"
    assert _post(client, session, "commit", edited, 409)["detail"] == "intake_deactivation_unavailable"
    selected["items"][0]["structured_facts"]["social_security_period"] = "2026-07至2026-09"
    library.edit_material(admin, old["material_id"], MaterialPatch(expected_version=1, name="重新核对后的旧社保证明"))
    assert _post(client, session, "commit", edited, 409)["detail"] == "intake_deactivation_unavailable"
    session = _upload(client, ("李四-社保证明.pdf", new.read_bytes()))
    edited = _edits(_post(client, session, "analyze", {}))
    edited["groups"][0]["deactivate_material_ids"] = [old["material_id"]]
    receipt = _post(client, session, "commit", {**edited, "mark_human_verified": True})
    assert receipt["deactivated_count"] == 1 and receipt["archive_summary"]["by_verification_status"] == {"human_verified": 1}
    with library.db._transaction() as conn:
        history = conn.execute("SELECT version, availability, created_by FROM company_material_versions "
                               "WHERE material_id = %s ORDER BY version", (old["material_id"],)).fetchall()
        assert [(row["version"], row["availability"], row["created_by"]) for row in history] == [
            (1, "active", admin), (2, "active", admin), (3, "inactive", admin)]
        audit, = conn.execute("SELECT actor_id, provenance FROM audit_events WHERE action = 'company.assistant.intake_commit'").fetchall()
        material = conn.execute("SELECT material_id, version FROM company_material_versions WHERE material_id != %s",
                                (old["material_id"],)).fetchone()
        assert audit["actor_id"] == admin
        assert audit["provenance"] == {"schema_version": "bid.assistant-intake-commit-audit.v1", "session_id": session["session_id"],
            "deactivated_material_ids": [old["material_id"]], "pages": [{"page_id": session["pages"][0]["page_id"],
                "source_sha256": sha256(new.read_bytes()).hexdigest(), "physical_page": 1,
                "rendered_png_sha256": sha256(client.get(session["pages"][0]["preview_url"]).content).hexdigest(),
                "material_id": material["material_id"], "material_version": material["version"], "disposition": "created"}]}
        assert conn.execute("SELECT provenance FROM audit_events WHERE action = 'company.material_version_added'").fetchone()["provenance"] is None


def test_intake_source_failure_keeps_database_atomic(intake):
    library, _, _, client, _, _ = intake
    session = _upload(client, ("合同首页.png", _png("blue")), ("合同金额.png", _png("green")))
    draft = _post(client, session, "analyze", {"confirm_ocr": True})
    edits = _edits(draft)
    last = session["pages"][-1]["page_id"]
    preview_path = library.store.root / "assistant-intake" / session["session_id"] / "pages" / (last + ".png")
    original = preview_path.read_bytes()
    preview_path.write_bytes(b"corruption")
    assert _post(client, session, "commit", edits, 409)["detail"] == "source_integrity_failed"
    with library.db._transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM company_material_versions").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM company_assistant_intake_commits").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM audit_events WHERE action = 'company.assistant.intake_commit'").fetchone()["n"] == 0
        conn.execute("""ALTER TABLE audit_events ADD CONSTRAINT fixture_reject_intake
                         CHECK (action <> 'company.assistant.intake_commit')""")
    preview_path.write_bytes(original)
    assert _post(client, session, "commit", edits, 500)["detail"] == "service_error"
    with library.db._transaction() as conn:
        for table in ("company_material_versions", "company_assistant_intake_commits", "audit_events"):
            assert conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0
        conn.execute("ALTER TABLE audit_events DROP CONSTRAINT fixture_reject_intake")
    assert _post(client, session, "commit", edits)["created_count"] == 2
