"""M3 acceptance through loopback HTTP and separately started Worker processes."""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest


def _sha(value):
    return hashlib.sha256(value).hexdigest()


_PRIVATE_NOTE = "m3_private_company_note_3d3f70"
_OFFLINE_KEY = "m3_unused_api_key_708a9d"


def _png():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (600, 200), "white")
    ImageDraw.Draw(image).rectangle((10, 10, 590, 190), outline="black", width=3)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _pdf(*, mixed=False, marker="", license_only=False, identity=(),
         technical="投标人应编制技术方案，说明现场安全管理方法。"):
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    output = BytesIO()
    doc = canvas.Canvas(output)
    doc.setFont("STSong-Light", 14)
    if license_only:
        lines = ("营业执照", "测试安检有限公司", "统一社会信用代码：91610000123456789X")
    else:
        lines = ("招标公告", *identity, "本次招标用于现场安全技术服务采购。" + marker, "资格要求", "投标人须提供营业执照。",
                 "投标人须提供项目负责人姓名。", "技术要求", technical)
    for index, line in enumerate(lines):
        doc.drawString(60, 770 - 28 * index, line)
    if mixed:
        doc.showPage()
        doc.drawImage(ImageReader(BytesIO(_png())), 80, 300, 420, 270)
    doc.save()
    return output.getvalue()


def _docx():
    from docx import Document
    from docx.shared import Inches

    doc = Document()
    for title, value in [
        ("招标公告", "本次招标用于现场安全技术服务采购。"),
        ("资格要求", "投标人须提供营业执照。"),
        ("资格要求", "投标人须提供项目负责人姓名。"),
        ("投标人须知", "投标人须由法定代表人或委托代理人签字。"),
        ("技术要求", "投标人应编制技术方案，说明现场安全管理方法。"),
    ]:
        doc.add_heading(title, level=1)
        doc.add_paragraph(value)
    doc.add_heading("响应文件格式", level=1)
    doc.add_heading("一、报价明细表", level=2)
    table = doc.add_table(rows=3, cols=3)
    table.cell(0, 0).merge(table.cell(0, 2)).text = "报价明细表"
    for cell, value in zip(table.rows[1].cells, ("服务项目", "单位", "报价（元）"), strict=True):
        cell.text = value
    for cell, value in zip(table.rows[2].cells, ("现场安全巡检", "项", ""), strict=True):
        cell.text = value
    doc.add_heading("示意说明", level=1)
    doc.add_picture(BytesIO(_png()), width=Inches(3))
    output = BytesIO()
    doc.save(output)
    return output.getvalue()


def _ready(response, status=200):
    assert response.status_code == status, response.text
    return response.json() if response.content else None


def _project(client):
    return _ready(client.post("/projects", json={"name": "现场安全技术服务项目"}), 201)["project_id"]


def _upload(client, project, filename, data, purpose="tender"):
    return client.post(f"/projects/{project}/inputs", files={"file": (filename, data, "application/octet-stream")},
                       data={"purpose": purpose})


def _post(client, path, payload, *, status=201, key=None):
    return _ready(client.post(path, json=payload, headers={"Idempotency-Key": key or uuid4().hex}), status)


def _run(client, project, filename, data, **options):
    source = _ready(_upload(client, project, filename, data), 201)
    created = _post(client, f"/projects/{project}/runs", {"tender_input_id": source["input_id"], **options})
    return source, created, f"/projects/{project}/runs/{created['run_id']}"


def _sql(db, query, parameters=()):
    with db.connect() as connection:
        connection.execute("SET LOCAL search_path TO company_bid_platform, pg_catalog")
        return connection.execute(query, parameters).fetchall()


@pytest.fixture(scope="module")
def sources():
    import pdfplumber
    from company_bid.ocr import RasterOptions, _Request, _prepare_image

    native = _pdf()
    mixed = _pdf(mixed=True)
    broken_scan = _pdf(mixed=True, marker="用于OCR错误验收")
    docx = _docx()
    locator = "pdf/page[2]/image[0]"
    with pdfplumber.open(BytesIO(mixed)) as doc:
        obj, = doc.pages[1].images
        box = [float(obj[key]) for key in ("x0", "top", "x1", "bottom")]
    image, _ = _prepare_image(_Request.model_validate({
        "source_id": "T-fixture", "sha256": _sha(mixed), "path": "scan.pdf",
        "page": 2, "locator": locator, "unit_id": "N1-" + _sha(b"T-fixture")[:16] + "-pdf-p00002",
        "ocr_version": "offline-fixture", "object_kind": "pdf_region", "bbox": box,
    }), mixed, RasterOptions())
    recordings = {
        _sha(mixed): {locator: {"text": "投标人须由法定代表人或委托代理人签字。", "image_sha256": _sha(image)}},
        _sha(broken_scan): {locator: {"error": True}},
        _sha(docx): {"word/document.xml/body/block[14]/image[0]": {"text": "现场安全管理示意说明。"}},
    }
    return native, mixed, broken_scan, docx, recordings


@pytest.fixture(scope="module")
def m3_http(tmp_path_factory, sources):
    import httpx
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.db import Database

    dsn = os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M2_TEST_DSN to an isolated PostgreSQL test database")
    assert Database(dsn).database_name.startswith("company_bid_m2_test")
    database = f"company_bid_m2_test_m3_{uuid4().hex}"
    name = sql.Identifier(database)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(name))

    root = tmp_path_factory.mktemp("m3-controlled").resolve()
    recorded = root / "offline-ocr.json"
    recorded.write_text(json.dumps(sources[-1], ensure_ascii=False), encoding="utf-8")
    isolated = make_conninfo(dsn, dbname=database)
    # Do not propagate existing live Provider or exporter configuration.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("COMPANY_BID_", "DEEPSEEK_", "OTEL_"))}
    env.update(COMPANY_BID_M2_DSN=isolated, COMPANY_BID_M2_ROOT=str(root / "store"),
               COMPANY_BID_M2_SESSION_SECRET=uuid4().hex + uuid4().hex,
               COMPANY_BID_PLATFORM_BACKEND="offline", COMPANY_BID_PLATFORM_OCR_RECORDINGS=str(recorded),
               COMPANY_BID_DEEPSEEK_API_KEY=_OFFLINE_KEY,
               COMPANY_BID_M3_MAX_UPLOAD_BYTES=str(256 * 1024), PYTHONUTF8="1")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    clients = []
    api = None
    try:
        db = Database(isolated)
        db.migrate()
        api = subprocess.Popen(
            [sys.executable, "-m", "company_bid.platform.admin", "serve", "--host", "127.0.0.1",
             "--port", str(port), "--plaintext-http"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", creationflags=flags,
        )
        base = f"http://127.0.0.1:{port}"
        for role in ("superadmin", "member", "member"):
            username, password = f"m3_{uuid4().hex}", uuid4().hex
            db.create_user(username, new_password_hash(password), role)
            client = httpx.Client(base_url=base, headers={"Origin": base}, trust_env=False, timeout=30)
            clients.append(client)
            for retry in range(100):
                try:
                    response = client.post("/auth/login", json={"username": username, "password": password})
                    _ready(response)
                    break
                except httpx.ConnectError:
                    if api.poll() is not None:
                        pytest.fail(api.communicate()[0])
                    time.sleep(0.1)
            else:
                pytest.fail("The loopback API did not start")

        def invoke(module, *arguments, **overrides):
            attempt = subprocess.run(
                [sys.executable, "-m", module, *arguments], env={**env, **overrides},
                capture_output=True, text=True, encoding="utf-8", timeout=180, creationflags=flags,
            )
            assert attempt.returncode == 0, attempt.stdout + attempt.stderr
            return attempt.stdout + attempt.stderr

        def worker(**overrides):
            return invoke("company_bid.platform.worker", "--once", **overrides)

        yield db, root, clients, worker, invoke
    finally:
        for client in clients:
            client.close()
        if api is not None:
            api.terminate()
            api.communicate(timeout=10)
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(name))


def _delivered(client, route, *, status="succeeded"):
    detail = _ready(client.get(route))
    assert detail["status"] == status, (detail["current_node"], detail["error_code"])
    if status != "succeeded":
        return detail, {}
    assert [item["node_key"] for item in detail["node_timeline"]] == [f"N{i}" for i in range(7)]
    assert detail["generation_mode"] == "offline_deterministic"
    summary = detail["l1_summary"]
    assert summary["sections"] and summary["high_risk_count"] >= 0
    docs = {}
    for item in summary["files"]:
        response = client.get(item["download_url"])
        assert response.status_code == 200
        assert _sha(response.content) == item["sha256"]
        with ZipFile(BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            xml = archive.read("word/document.xml").decode()
            assert "<w:p" in xml and "<w:t" in xml
        docs[item["filename"]] = xml
    assert set(docs) == {"投标文件.docx", "待补清单.docx", "办理与诊断附录.docx"}
    return detail, docs


def test_m3_library_snapshot_native_and_security(m3_http, sources):
    db, root, (admin, member, stranger), worker, _ = m3_http
    project, foreign_project = _project(member), _project(stranger)
    profile = {"expected_revision": 0, "fields": {"company_name": "测试安检有限公司"},
               "source_note": "已核查本地确定性执照样本 " + _PRIVATE_NOTE}
    assert member.put("/company/profile", json=profile).status_code == 404
    _ready(admin.put("/company/profile", json=profile))
    member_profile = member.get("/company/profile")
    assert _ready(member_profile)["fields"]["company_name"] == "测试安检有限公司"
    assert _PRIVATE_NOTE not in member_profile.text
    metadata = {"name": "测试营业执照", "category": "business_license", "status": "active",
                "selection": {"pages": [1]}}
    license_content = _pdf(license_only=True)
    files = {"file": ("license.pdf", license_content, "text/plain")}
    data = {"metadata": json.dumps(metadata, ensure_ascii=False)}
    assert member.post("/company/materials", files=files, data=data).status_code == 404
    material = _ready(admin.post("/company/materials", files=files, data=data), 201)
    material_route = "/company/materials/" + material["material_id"]
    _ready(admin.post(material_route + "/ingest", json={"version": material["version"]}), 202)
    worker()
    ingested = _ready(admin.get(material_route))
    assert ingested["ingest_status"] == "succeeded", ingested
    supplement = _ready(_upload(member, project, "private.png", _png(), "supplement"), 201)
    assert stranger.get(f"/projects/{project}/inputs").status_code == 404
    assert stranger.delete(f"/projects/{project}/inputs/{supplement['input_id']}").status_code == 404
    source, included, route = _run(member, project, "a.pdf", sources[0],
                                  supplement_input_ids=[supplement["input_id"]])
    _post(stranger, f"/projects/{foreign_project}/runs", {"tender_input_id": source["input_id"]}, status=404)
    assert member.delete(f"/projects/{project}/inputs/{source['input_id']}").status_code == 409
    _ready(admin.put("/company/profile", json={**profile, "expected_revision": 1,
                                                "fields": {"company_name": "更新后的测试公司"}}))
    _ready(admin.patch(material_route, json={"expected_version": material["version"], "status": "inactive"}))
    _, missing, missing_route = _run(member, project, "b.pdf", sources[0])
    worker()
    worker()
    included_view, included_docs = _delivered(member, route)
    missing_view, missing_docs = _delivered(member, missing_route)
    assert "测试安检有限公司" in included_docs["投标文件.docx"]
    assert "<w:drawing" in included_docs["投标文件.docx"] and "营业执照" in included_docs["投标文件.docx"]
    assert "更新后的测试公司" in missing_docs["投标文件.docx"]
    assert "<w:drawing" not in missing_docs["投标文件.docx"]
    assert len(missing_view["l1_summary"]["issue_ids"]) >= len(included_view["l1_summary"]["issue_ids"])
    body_m = set(re.findall(r"M-\d{3,}", missing_docs["投标文件.docx"]))
    assert body_m and body_m <= set(missing_view["l1_summary"]["issue_ids"])
    assert all(f"{number}" in missing_docs["待补清单.docx"] for number in body_m)
    assert _sql(db, "SELECT material_version, ingest_id FROM run_company_materials WHERE run_id = %s",
                (included["run_id"],)) == [{"material_version": material["version"], "ingest_id": ingested["ingest_history"][0]["ingest_id"]}]
    assert _sql(db, "SELECT material_id FROM run_company_materials WHERE run_id = %s", (missing["run_id"],)) == []
    assert _sql(db, "SELECT profile_revision FROM run_company_snapshots WHERE run_id = %s",
                (included["run_id"],)) == [{"profile_revision": 1}]
    files = _ready(member.get(route + "/artifacts"))
    assert stranger.get(route + "/artifacts/" + files[0]["artifact_id"]).status_code == 404
    assert not member.get("/company/materials").text.count(supplement["input_id"])
    attempts = _sql(db, """SELECT simulated, known_usage_cost_estimate_usd FROM provider_call_attempts
                          WHERE run_id IN (%s, %s) AND transport_started_at IS NOT NULL""",
                    (included["run_id"], missing["run_id"]))
    assert attempts and all(row == {"simulated": True, "known_usage_cost_estimate_usd": 0} for row in attempts)
    for path in (root / "store").rglob("*.jsonl"):
        ordinary = path.read_text(encoding="utf-8")
        assert _PRIVATE_NOTE not in ordinary and _OFFLINE_KEY not in ordinary
    assert all(secret not in json.dumps(view) for view in (included_view, missing_view)
               for secret in (_PRIVATE_NOTE, _OFFLINE_KEY))


def test_m3_run_freezes_only_selected_supplements(m3_http, sources):
    from company_bid.storage import LocalStore

    db, root, (_, member, _), _, _ = m3_http
    project = _project(member)
    tender = _ready(_upload(member, project, "tender.pdf", sources[0]), 201)["input_id"]
    first = _ready(_upload(member, project, "first.pdf", _pdf(marker="甲"), "supplement"), 201)["input_id"]
    second = _ready(_upload(member, project, "second.pdf", _pdf(marker="乙"), "supplement"), 201)["input_id"]
    route = f"/projects/{project}/runs"
    store = LocalStore(root / "store")

    for label, selection_fields, expected in (
        ("explicit empty", {"supplement_input_ids": []}, set()),
        ("omitted", {}, set()),
        ("one selected", {"supplement_input_ids": [first]}, {first}),
    ):
        created = _post(member, route, {"tender_input_id": tender, **selection_fields})
        run_id = created["run_id"]
        _post(member, f"{route}/{run_id}/cancel", {"expected_revision": created["revision"]}, status=200)
        bindings = _sql(db, "SELECT input_id FROM run_project_inputs WHERE run_id = %s", (run_id,))
        assert {row["input_id"] for row in bindings} == {tender, *expected}, label
        state = store.read_json(db.state_ref(run_id))
        initial_input = store.read_json(state["initial_input_ref"])
        roles = initial_input["manifest"]["source_roles"]
        supplement_roles = {source_id: role for source_id, role in roles.items()
                            if source_id.startswith("project-supplement-")}
        assert supplement_roles == {f"project-supplement-{key}": "project_supplement" for key in expected}, label

    assert {item["input_id"] for item in _ready(member.get(f"/projects/{project}/inputs"))} == {tender, first, second}


def test_m3_tender_attachments_freeze_in_order_and_resume(m3_http):
    from docx import Document

    from company_bid.storage import LocalStore

    db, root, (admin, _, _), worker, _ = m3_http
    project = _project(admin)
    main_identity = ("项目名称：现场巡检服务采购项目", "采购人：测试甲采购中心", "项目编号：MAIN-2026-314")
    annex_identity = ("项目名称：附件引用的既有项目", "采购人：测试乙采购中心", "项目编号：ANNEX-2025-999")
    docx_requirement = "投标人应在技术方案中明确检查设备校准周期。"
    pdf_requirement = "投标人应在技术方案中说明现场监测数据复查办法。"
    doc = Document()
    doc.add_heading("技术要求", level=1)
    doc.add_paragraph(docx_requirement)
    office = BytesIO()
    doc.save(office)
    main = _ready(_upload(admin, project, "main.pdf", _pdf(identity=main_identity)), 201)
    annex_docx = _ready(_upload(admin, project, "calibration.docx", office.getvalue()), 201)
    annex_pdf = _ready(_upload(admin, project, "monitoring.pdf", _pdf(identity=annex_identity, technical=pdf_requirement)), 201)
    supplement = _ready(_upload(admin, project, "bidder-proof.pdf", _pdf(license_only=True), "supplement"), 201)
    ignored = _ready(_upload(admin, project, "unselected.pdf", _pdf(marker="未采用旧版")), 201)
    selected = (main, annex_pdf, annex_docx, supplement)
    tender_ids = [f"tender-{row['input_id']}" for row in selected[:3]]
    supplement_id = f"project-supplement-{supplement['input_id']}"
    route = f"/projects/{project}/runs"
    payload = {"tender_input_id": main["input_id"],
               "tender_attachment_input_ids": [annex_pdf["input_id"], annex_docx["input_id"]],
               "supplement_input_ids": [supplement["input_id"]], "stop_after_node": "N1"}
    key = uuid4().hex
    created = _post(admin, route, payload, key=key)
    run_id = created["run_id"]
    assert _post(admin, route, payload, key=key)["run_id"] == run_id
    _post(admin, route, {**payload, "tender_attachment_input_ids": payload["tender_attachment_input_ids"][::-1]},
          status=409, key=key)
    run_route = f"{route}/{run_id}"

    store = LocalStore(root / "store")
    state = store.read_json(db.state_ref(run_id))
    initial_manifest = store.read_json(state["initial_input_ref"])["manifest"]
    assert initial_manifest["project"]["source_refs"] == [tender_ids[0]]
    roles = initial_manifest["source_roles"]
    document_sources = [source for source in initial_manifest["sources"]
                        if roles[source["source_id"]] in {"tender", "project_supplement"}]
    assert [(source["source_id"], source["sha256"], source["kind"], roles[source["source_id"]])
            for source in document_sources] == [
        *[(source_id, row["sha256"], "tender", "tender") for source_id, row in zip(tender_ids, selected[:3], strict=True)],
        (supplement_id, supplement["sha256"], "manual_input", "project_supplement"),
    ]

    def check_bindings(bound_run_id):
        bindings = _sql(db,
            """SELECT r.input_id, r.input_version, a.sha256 FROM run_project_inputs r
               JOIN artifacts a ON a.artifact_id = r.artifact_id WHERE r.run_id = %s""", (bound_run_id,))
        assert {(row["input_id"], row["input_version"], row["sha256"]) for row in bindings} == {
            (row["input_id"], row["version"], row["sha256"]) for row in selected}

    check_bindings(run_id)
    for row in (annex_pdf, annex_docx):
        _ready(admin.delete(f"/projects/{project}/inputs/{row['input_id']}"), 409)
    _ready(admin.delete(f"/projects/{project}/inputs/{ignored['input_id']}"), 204)

    worker()
    paused, _ = _delivered(admin, run_route, status="paused_debug")
    assert paused["current_node"] == "N2"
    paused_state = store.read_json(db.state_ref(run_id))
    documents = store.read_json(paused_state["nodes"][1]["output_ref"])["data"]["parsed"]["documents"]
    assert [(item["source_id"], item["role"]) for item in documents] == [
        *[(source_id, "tender") for source_id in tender_ids], (supplement_id, "project_supplement")]

    resumed = _post(admin, run_route + "/resume", {"expected_revision": paused["revision"]}, status=200)
    assert resumed["run_id"] == run_id
    worker()
    delivered, docs = _delivered(admin, run_route)
    assert "现场巡检服务采购项目" in docs["投标文件.docx"]
    state = store.read_json(db.state_ref(run_id))
    extraction = store.read_json(state["nodes"][2]["output_ref"])["data"]["extracted"]
    assert list(dict.fromkeys(row["source_id"] for row in extraction["coverage"]["units"])) == tender_ids
    requirement_sources = {req["text"]: {cite["source_id"] for cite in req["citations"]} for req in extraction["requirements"]}
    assert requirement_sources[pdf_requirement] == {tender_ids[1]}
    assert requirement_sources[docx_requirement] == {tender_ids[2]}
    assert state["nodes"][1]["output_ref"] == paused_state["nodes"][1]["output_ref"]

    child = _post(admin, run_route + "/rerun", {"expected_revision": delivered["revision"], "from_node": "N2"})
    check_bindings(child["run_id"])
    worker()
    _delivered(admin, f"{route}/{child['run_id']}")
    child_state = store.read_json(db.state_ref(child["run_id"]))
    assert child_state["nodes"][1]["output_ref"] == state["nodes"][1]["output_ref"]
    assert store.read_json(child_state["initial_input_ref"])["manifest"] == initial_manifest
    assert _sql(db, "SELECT call_id FROM provider_call_attempts WHERE run_id IN (%s,%s) AND NOT simulated",
                (run_id, child["run_id"])) == []


def test_m3_tender_attachment_rejects_bad_selections_and_keeps_old_command_hash(m3_http, sources):
    db, _, (admin, member, stranger), _, _ = m3_http
    project, other_project, foreign_project = _project(member), _project(member), _project(stranger)
    main = _ready(_upload(member, project, "main.pdf", sources[0]), 201)["input_id"]
    supplement = _ready(_upload(member, project, "bidder.docx", sources[3], "supplement"), 201)["input_id"]
    annex = _ready(_upload(member, project, "annex.docx", sources[3]), 201)["input_id"]
    main_copy = _ready(_upload(member, project, "main-copy.pdf", sources[0]), 201)["input_id"]
    other = _ready(_upload(member, other_project, "annex.pdf", sources[0]), 201)["input_id"]
    foreign = _ready(_upload(stranger, foreign_project, "annex.pdf", sources[0]), 201)["input_id"]
    route = f"/projects/{project}/runs"
    for options, status in (
        ({"tender_attachment_input_ids": [annex, annex]}, 422),
        ({"tender_attachment_input_ids": [main]}, 422),
        ({"tender_attachment_input_ids": [annex], "supplement_input_ids": [annex]}, 422),
        ({"tender_attachment_input_ids": [supplement]}, 404),
        ({"tender_attachment_input_ids": [other]}, 404),
        ({"tender_attachment_input_ids": [foreign]}, 404),
        ({"tender_attachment_input_ids": [main_copy]}, 409),
        ({"tender_attachment_input_ids": [annex], "supplement_input_ids": [supplement]}, 409),
    ):
        rejection = _post(member, route, {"tender_input_id": main, **options}, status=status)
        if status == 409:
            assert rejection["error"]["code"] == "tender_attachment_duplicate"
    _post(admin, route, {"tender_input_id": main, "tender_attachment_input_ids": [annex]}, status=404)
    _post(member, route, {"fixture_id": uuid4().hex, "tender_attachment_input_ids": [annex]}, status=422)
    assert _ready(member.get(route)) == []

    key = uuid4().hex
    old_payload = {"tender_input_id": main}
    legacy_body = {**old_payload, "fixture_id": None, "supplement_input_ids": [],
                   "pause_before_writing": False, "stop_after_node": None}
    legacy_hash = _sha(json.dumps({"action": "start", "run_id": None, "body": legacy_body},
                                  sort_keys=True, separators=(",", ":")).encode())
    run = _post(member, route, old_payload, key=key)
    assert _sql(db, "SELECT request_hash FROM command_keys WHERE result_run_id = %s", (run["run_id"],)) == [
        {"request_hash": legacy_hash}]
    assert _post(member, route, {**old_payload, "tender_attachment_input_ids": []}, key=key)["run_id"] == run["run_id"]
    _post(member, f"{route}/{run['run_id']}/cancel", {"expected_revision": run["revision"]}, status=200)


def test_m3_unread_critical_tender_attachment_stops_n1(m3_http, sources):
    db, _, (_, member, _), worker, _ = m3_http
    project = _project(member)
    annex = _ready(_upload(member, project, "unread-annex.pdf", sources[2]), 201)
    _, run, route = _run(member, project, "main.pdf", sources[0], tender_attachment_input_ids=[annex["input_id"]])
    worker()
    failed, _ = _delivered(member, route, status="failed")
    assert failed["current_node"] == "N1" and "OCR" in failed["error_code"], failed["error_code"]
    assert _ready(member.get(route + "/artifacts")) == []
    assert _sql(db, "SELECT simulated, transport_status, call_kind FROM provider_call_attempts WHERE run_id = %s",
                (run["run_id"],)) == [{"simulated": True, "transport_status": "transport_failed", "call_kind": "ocr"}]


def test_m3_actual_mixed_ocr_success_and_failure(m3_http, sources):
    db, _, (_, member, _), worker, _ = m3_http
    project = _project(member)
    _, good, good_route = _run(member, project, "scan.pdf", sources[1])
    _, bad, bad_route = _run(member, project, "failed-scan.pdf", sources[2])
    worker()
    worker()
    _delivered(member, good_route)
    failed, _ = _delivered(member, bad_route, status="failed")
    assert failed["current_node"] == "N1"
    assert "OCR" in failed["error_code"]
    assert _ready(member.get(bad_route + "/artifacts")) == []
    ledger = _sql(db, """SELECT run_id, simulated, transport_status FROM provider_call_attempts
                         WHERE run_id IN (%s, %s) AND call_kind = 'ocr'""", (good["run_id"], bad["run_id"]))
    assert len(ledger) == 2 and all(row["simulated"] for row in ledger)
    assert {row["run_id"]: row["transport_status"] for row in ledger} == {
        good["run_id"]: "response_received", bad["run_id"]: "transport_failed",
    }


def test_m3_admin_can_pause_automatic_run_after_reading(m3_http, sources):
    db, _, (admin, member, _), worker, _ = m3_http
    member_project = _project(member)
    tender = _ready(_upload(member, member_project, "native.pdf", sources[0]), 201)["input_id"]
    _post(member, f"/projects/{member_project}/runs",
          {"tender_input_id": tender, "stop_after_node": "N1"}, status=404)

    project = _project(admin)
    tender = _ready(_upload(admin, project, "native.pdf", sources[0]), 201)["input_id"]
    runs = f"/projects/{project}/runs"
    payload = {"tender_input_id": tender, "stop_after_node": "N1"}
    _post(admin, runs, {**payload, "pause_before_writing": True}, status=422)
    run = _post(admin, runs, payload)
    assert run["pause_after"] == "N1"
    worker()

    route = f"{runs}/{run['run_id']}"
    paused, _ = _delivered(admin, route, status="paused_debug")
    assert paused["current_node"] == "N2" and paused["pause_reason"] is None
    assert [row["status"] for row in paused["node_timeline"]] == ["succeeded", "succeeded"] + ["pending"] * 5
    assert _sql(db, "SELECT node_key FROM node_checkpoints WHERE run_id = %s ORDER BY node_index",
                (run["run_id"],)) == [{"node_key": "N0"}, {"node_key": "N1"}]
    assert _sql(db, "SELECT call_id FROM provider_call_attempts WHERE run_id = %s", (run["run_id"],)) == []
    assert _ready(admin.get(route + "/artifacts")) == []


def test_m3_execution_cutoff_recovers_completed_n4_without_provider_calls(m3_http, sources, monkeypatch):
    from company_bid.platform.engine import Engine
    from company_bid.platform.quotas import RunBudgetExceeded
    from company_bid.platform.worker import Worker
    from company_bid.storage import LocalStore

    db, root, (_, member, _), worker, _ = m3_http
    project = _project(member)
    _, run, route = _run(member, project, "native.pdf", sources[0])
    run_id = run["run_id"]
    store = LocalStore(root / "store")
    persist = db._persist
    rejected_commits = []

    def cutoff(connection, job, state_ref, state, status):
        if job["run_id"] == run_id and job["cursor"] == 4 and state["cursor"] == 5:
            assert state["nodes"][4]["status"] == "succeeded"
            rejected_commits.append(state["cursor"])
            raise RunBudgetExceeded("RUN_BUDGET_EXECUTION_SECONDS")
        return persist(connection, job, state_ref, state, status)

    with monkeypatch.context() as patch:
        patch.setattr(db, "_persist", cutoff)
        assert Worker(db, Engine(db, root / "store", backend="offline"), "n4-cutoff-test").run_once()
    assert rejected_commits == [5]
    failed, _ = _delivered(member, route, status="failed")
    assert failed["current_node"] == "N4" and failed["error_code"] == "RUN_BUDGET_EXECUTION_SECONDS"
    old_ref = db.state_ref(run_id)
    old_state = store.read_json(old_ref)
    old_units = old_state["nodes"][4]["units"]
    assert old_units and all(unit["status"] == "succeeded" for unit in old_units.values())
    old_calls = _sql(db, """SELECT p.call_id, p.call_kind, p.simulated, na.node_key
                          FROM provider_call_attempts p JOIN node_attempts na
                          ON (na.run_id, na.attempt_id) = (p.run_id, p.node_attempt_id)
                          WHERE p.run_id = %s ORDER BY p.call_id""", (run_id,))
    assert old_calls and all(row["simulated"] is True for row in old_calls)
    assert any(row["node_key"] == "N4" and row["call_kind"] == "model" for row in old_calls)
    assert _ready(member.get(route + "/artifacts")) == []

    payload = {"expected_revision": failed["revision"]}
    key = uuid4().hex
    resumed = _post(member, route + "/resume", payload, status=200, key=key)
    child_id = resumed["run_id"]
    assert child_id != run_id
    assert (resumed["status"], resumed["parent_run_id"], resumed["fork_from_node"]) == ("queued", run_id, "N4")
    assert resumed["platform_budget"] == {**failed["platform_budget"], "max_model_calls": 0, "max_ocr_pages": 0,
                                          "max_estimated_usd": "0"}

    worker()
    child, files = _delivered(member, f"/projects/{project}/runs/{child_id}")
    assert all(item["reused"] for item in child["nodes"][:4])
    assert len(files) == 3
    child_state = store.read_json(db.state_ref(child_id))
    assert child_state["fork_reason"] == "execution_budget_recovery"
    new_units = child_state["nodes"][4]["units"]
    assert set(new_units) == set(old_units)
    for unit_id, old_unit in old_units.items():
        new_unit = new_units[unit_id]
        assert new_unit["reused_from_run_id"] == run_id
        assert new_unit["reused_from_artifact_id"] == old_unit["output_ref"]["artifact_id"]
        assert new_unit["output_hash"] == old_unit["output_hash"]
        assert store.read_bytes(new_unit["output_ref"]) == store.read_bytes(old_unit["output_ref"])
    assert _sql(db, "SELECT call_id FROM provider_call_attempts WHERE run_id = %s", (child_id,)) == []
    assert _sql(db, "SELECT unit_id FROM node_attempts WHERE run_id = %s AND node_key = 'N4' AND unit_id IS NOT NULL",
                (child_id,)) == []
    assert db.state_ref(run_id) == old_ref
    assert _ready(member.get(route))["status"] == "failed"
    assert _ready(member.get(route + "/artifacts")) == []
    assert _post(member, route + "/resume", payload, status=200, key=key)["run_id"] == child_id


def test_m3_docx_pause_answer_and_skip(m3_http, sources):
    db, _, (_, member, stranger), worker, _ = m3_http
    project = _project(member)
    _, paused, route = _run(member, project, "merged.docx", sources[3], pause_before_writing=True)
    worker()
    parent, _ = _delivered(member, route, status="paused_debug")
    assert parent["pause_reason"] == "pre_writing_review" and parent["current_node"] == "N4"
    assert stranger.get(route + "/pre-writing-questions").status_code == 404
    questions = _ready(member.get(route + "/pre-writing-questions"))
    assert "signer_role" in {entry["key"] for entry in questions["questions"]}
    payload = {"expected_revision": questions["revision"], "questions_sha256": questions["questions_sha256"],
               "answers": {"signer_role": "legal_representative"}}
    key = uuid4().hex
    answered = _post(member, route + "/pre-writing-answers", payload, key=key)
    replayed = _post(member, route + "/pre-writing-answers", payload, key=key)
    assert replayed["run_id"] == answered["run_id"]
    skipped = _post(member, route + "/pre-writing-answers", {"skip": True})
    worker()
    worker()
    for child in (answered, skipped):
        assert child["parent_run_id"] == paused["run_id"] and child["fork_from_node"] == "N4"
        child_view, files = _delivered(member, f"/projects/{project}/runs/{child['run_id']}")
        assert all(node["reused"] for node in child_view["nodes"][:4])
        bid = files["投标文件.docx"]
        assert "<w:tbl" in bid and "<w:gridSpan" in bid and "报价明细表" in bid
        assert _sql(db, "SELECT run_id FROM run_company_snapshots WHERE run_id = %s", (child["run_id"],))
    assert _ready(member.get(route)) == parent


def test_m3_upload_rejections(m3_http, sources):
    from pypdf import PdfReader, PdfWriter

    _, _, (_, member, _), _, _ = m3_http
    project = _project(member)
    encrypted_buffer = BytesIO()
    writer = PdfWriter(clone_from=PdfReader(BytesIO(sources[0])))
    writer.encrypt("offline-fixture")
    writer.write(encrypted_buffer)
    archive_buffer = BytesIO()
    with ZipFile(archive_buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("fixture.txt", "仅是本地门禁样本")
    macro_buffer = BytesIO()
    with ZipFile(BytesIO(sources[3])) as original, ZipFile(macro_buffer, "w", ZIP_DEFLATED) as macro:
        for item in original.namelist():
            macro.writestr(item, original.read(item))
        macro.writestr("word/vbaProject.bin", b"offline marker only")
    unsafe_archive = BytesIO()
    with ZipFile(unsafe_archive, "w", ZIP_DEFLATED) as archive:
        archive.writestr("fixture.txt", b"x" * (2 * 1024 * 1024))
    cases = [
        ("encrypted.pdf", encrypted_buffer.getvalue(), 422, "upload_encrypted"),
        ("macro.docm", macro_buffer.getvalue(), 422, "upload_macro_enabled"),
        ("macro.xlsm", macro_buffer.getvalue(), 422, "upload_macro_enabled"),
        ("macro.docx", macro_buffer.getvalue(), 422, "upload_macro_enabled"),
        ("package.zip", archive_buffer.getvalue(), 422, "upload_archive"),
        ("oversized-internal.docx", unsafe_archive.getvalue(), 422, "upload_archive_unsafe"),
        ("old.doc", bytes.fromhex("D0CF11E0A1B11AE1") + b"old", 422, "upload_legacy_office"),
        ("fake.docx", sources[0], 422, "upload_extension_mismatch"),
        ("../escape.pdf", sources[0], 422, "upload_unsafe_filename"),
        ("too-large.pdf", b"x" * 280_000, 413, "upload_too_large"),
    ]
    for filename, data, status, code in cases:
        result = _ready(_upload(member, project, filename, data), status)
        assert result["error"]["code"] == code
        assert re.search(r"[\u4e00-\u9fff]", result["error"]["message"])

    def stream_over_limit():
        yield (b'--acceptance\r\nContent-Disposition: form-data; name="purpose"\r\n\r\ntender\r\n'
               b'--acceptance\r\nContent-Disposition: form-data; name="file"; filename="large.pdf"\r\n'
               b'Content-Type: application/pdf\r\n\r\n')
        for _ in range(9):
            yield b"x" * 32_768
        yield b"\r\n--acceptance--\r\n"

    result = _ready(member.post(f"/projects/{project}/inputs", content=stream_over_limit(),
                                headers={"Content-Type": "multipart/form-data; boundary=acceptance"}), 413)
    assert result["error"]["code"] == "upload_too_large"
    assert _ready(member.get(f"/projects/{project}/inputs")) == []


def test_m3_controlled_snapshot_import_cli(m3_http, sources):
    from company_bid.import_sources import import_directory

    _, root, (admin, member, _), _, invoke = m3_http
    source = root / "company-import"
    originals = root / "company-originals"
    originals.mkdir()
    source_bytes = sources[0]
    original = originals / "example.pdf"
    original.write_bytes(source_bytes)
    catalog = Path(import_directory(originals, source)["manifest_path"])
    manifest_bytes = catalog.read_bytes()
    actor_id = _ready(admin.get("/auth/me"))["user_id"]
    args = ("company_bid.platform.admin", "import-company-snapshot", str(catalog),
            "--source-root", str(source), "--actor-id", actor_id)
    assert json.loads(invoke(*args)) == {"imported": 1, "already_imported": 0, "skipped_tender_sources": 0}
    assert json.loads(invoke(*args)) == {"imported": 0, "already_imported": 1, "skipped_tender_sources": 0}
    assert original.read_bytes() == source_bytes and catalog.read_bytes() == manifest_bytes
    items = _ready(admin.get("/company/materials"))
    assert any(item["name"] == "example.pdf" and item["status"] == "pending_review" for item in items)
    assert any(item["name"] == "example.pdf" and "source_metadata" not in item
               for item in _ready(member.get("/company/materials")))
