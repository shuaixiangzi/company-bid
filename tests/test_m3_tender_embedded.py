from urllib.parse import unquote
from uuid import uuid4

from test_m3_platform import _delivered, _pdf, _post, _project, _ready, _sql, _upload, m3_http, sources
from test_tender_embedded_pdf import _docx, _hash, _pdf_with_members

from company_bid.storage import LocalStore


def test_page_composition_authorizes_tender_and_verifies_source(m3_http):
    db, root, (admin, owner, other), _, _ = m3_http
    project = _project(owner)
    upload = _ready(_upload(owner, project, "混合.pdf", _pdf(mixed=True)), 201)
    supplement = _ready(_upload(owner, project, "补件.pdf", _pdf(), "supplement"), 201)
    form = _ready(_upload(owner, project, "表式.docx", _docx("采购附表")), 201)

    def route(item):
        return f"/projects/{project}/inputs/{item['input_id']}/page-composition"

    for user in (owner, admin):
        assert _ready(user.get(route(upload))) == {
            "total_pages": 2, "native_text_pages": 1,
            "image_only_pages_count": 1, "cached_ocr_pages_count": 0,
        }
    assert other.get(route(upload)).status_code == 404
    assert owner.get(route(supplement)).status_code == 404
    assert owner.get(route(form)).status_code == 422
    path = _sql(db, """SELECT a.path FROM project_inputs i JOIN artifacts a USING (artifact_id)
                       WHERE i.input_id=%s""", (upload["input_id"],))[0]["path"]
    LocalStore(root / "store").resolve(path).write_bytes(b"incomplete PDF")
    assert _ready(owner.get(route(upload)), 409)["error"]["code"] == "source_integrity_failed"


def test_m3_embedded_tender_roles_permissions_freezing_and_duplicate_sources(m3_http):
    db, root, (admin, member, stranger), worker, _ = m3_http
    project, other_project = _project(admin), _project(member)
    form_text = "投标人应提供防护设备巡检记录。"
    form = _docx(form_text)
    form_hash = _hash(form)
    second_text = "投标人须提供测量方法和计量器具清单。"
    second = _docx(second_text)
    second_hash = _hash(second)
    parent_bytes = _pdf_with_members(_pdf(), [("开标表.docx", form), ("别名.docx", form),
                                               ("附表.docx", second), ("说明.txt", b"plain metadata")])
    main = _ready(_upload(admin, project, "主件.pdf", parent_bytes), 201)
    annex_bytes = _pdf_with_members(_pdf(marker="附录范围"), [("共享附表.docx", form)])
    annex = _ready(_upload(admin, project, "附件.pdf", annex_bytes), 201)
    standalone = _ready(_upload(admin, project, "采购附表.docx", second), 201)
    supplement = _ready(_upload(admin, project, "补充资料.docx", second, "supplement"), 201)
    other = _ready(_upload(member, other_project, "其他项目.pdf", annex_bytes), 201)
    main_route = f"/projects/{project}/inputs/{main['input_id']}/embedded"
    annex_route = f"/projects/{project}/inputs/{annex['input_id']}/embedded"
    listed = _ready(admin.get(main_route))
    assert listed["parent_sha256"] == main["sha256"]
    listed_by_hash = {item["sha256"]: item for item in listed["items"]}
    item = listed_by_hash[form_hash]
    assert item["format"] == "docx" and item["selectable"]
    assert {item["filename"], *item["aliases"]} == {"开标表.docx", "别名.docx"}
    assert _ready(admin.get(f"/projects/{other_project}/inputs/{other['input_id']}/embedded")) == _ready(
        member.get(f"/projects/{other_project}/inputs/{other['input_id']}/embedded")
    )
    assert member.get(main_route).status_code == 404
    assert stranger.get(main_route).status_code == 404
    assert stranger.get(f"{main_route}/{form_hash}/download").status_code == 404
    assert member.get(f"/projects/{other_project}/inputs/{main['input_id']}/embedded").status_code == 404
    assert admin.get(f"/projects/{project}/inputs/{supplement['input_id']}/embedded").status_code == 404
    assert _ready(admin.get(f"/projects/{project}/inputs/{standalone['input_id']}/embedded"))["items"] == []
    assert admin.get(f"{annex_route}/{second_hash}/download").status_code == 404
    assert admin.get(f"{main_route}/bad-hash/download").status_code == 404
    assert admin.get(f"{main_route}/{_hash(b'plain metadata')}/download").status_code == 422
    downloaded = admin.get(f"{main_route}/{form_hash}/download")
    assert downloaded.status_code == 200 and downloaded.content == form
    assert downloaded.headers["X-Content-Type-Options"] == "nosniff"
    assert item["filename"] in unquote(downloaded.headers["Content-Disposition"])

    def from_pdf(parent, checksum):
        return {"parent_input_id": parent["input_id"], "sha256": checksum}

    route = f"/projects/{project}/runs"
    payload = {"tender_input_id": main["input_id"],
               "tender_attachment_input_ids": [annex["input_id"], standalone["input_id"]]}
    _post(admin, route, {**payload, "tender_embedded_files": [from_pdf(annex, second_hash)]}, status=404)
    _post(admin, route, {**payload, "tender_embedded_files": [from_pdf(other, form_hash)]}, status=404)
    _post(admin, route, {**payload, "tender_embedded_files": [from_pdf(supplement, second_hash)]}, status=404)
    _post(admin, route, {**payload, "tender_embedded_files": [from_pdf(main, _hash(b"plain metadata"))]}, status=422)
    rejection = _post(admin, route, {"tender_input_id": main["input_id"],
                                     "supplement_input_ids": [supplement["input_id"]],
                                     "tender_embedded_files": [from_pdf(main, second_hash)]}, status=409)
    assert rejection["error"]["code"] == "embedded_supplement_duplicate"
    control_key = uuid4().hex
    control = _post(admin, route, {"tender_input_id": main["input_id"]}, key=control_key)
    assert _post(admin, route, {"tender_input_id": main["input_id"], "tender_embedded_files": []},
                 key=control_key)["run_id"] == control["run_id"]
    _post(admin, f"{route}/{control['run_id']}/cancel", {"expected_revision": control["revision"]}, status=200)

    selections = [from_pdf(main, form_hash), from_pdf(annex, form_hash), from_pdf(main, second_hash)]
    key = uuid4().hex
    payload.update(tender_embedded_files=[selections[0], *selections], stop_after_node="N1")
    run = _post(admin, route, payload, key=key)
    run_id = run["run_id"]
    assert _post(admin, route, {**payload, "tender_embedded_files": selections}, key=key)["run_id"] == run_id
    _post(admin, route, {**payload, "tender_embedded_files": selections[1:]}, status=409, key=key)
    store = LocalStore(root / "store")
    control_state = store.read_json(db.state_ref(control["run_id"]))
    state = store.read_json(db.state_ref(run_id))
    control_init = store.read_json(control_state["initial_input_ref"])
    assert "tender_embedded_origins" not in control_init
    assert state["node_manifest"][0] != control_state["node_manifest"][0]
    assert state["node_manifest"][1:] == control_state["node_manifest"][1:]
    initial = store.read_json(state["initial_input_ref"])
    assert len(initial["tender_embedded_origins"]) == 3
    assert admin.delete(f"/projects/{project}/inputs/{annex['input_id']}").status_code == 409

    worker()
    run_route = f"{route}/{run_id}"
    paused, _ = _delivered(admin, run_route, status="paused_debug")
    paused_state = store.read_json(db.state_ref(run_id))
    frozen = store.read_json(paused_state["nodes"][0]["output_ref"])["data"]
    frozen_sources = {source["source_id"]: source for source in frozen["manifest"]["sources"]}
    embedded_id = "tender-embedded-" + form_hash
    standalone_id = "tender-" + standalone["input_id"]
    assert frozen["tender_embedded_origins"] == initial["tender_embedded_origins"]
    assert [(origin["parent_input_id"], origin["child_source_id"]) for origin in frozen["tender_embedded_origins"]] == [
        (main["input_id"], embedded_id), (annex["input_id"], embedded_id), (main["input_id"], standalone_id),
    ]
    assert frozen["manifest"]["source_roles"][embedded_id] == "tender"
    assert frozen_sources[embedded_id]["sha256"] == form_hash
    assert [source["source_id"] for source in frozen_sources.values() if source["sha256"] == second_hash] == [
        standalone_id,
    ]
    assert len([artifact for artifact in frozen["source_artifacts"] if artifact["sha256"] == form_hash]) == 1
    parsed = store.read_json(paused_state["nodes"][1]["output_ref"])["data"]["parsed"]
    assert [item["source_id"] for item in parsed["documents"]] == [
        "tender-" + main["input_id"], "tender-" + annex["input_id"], standalone_id, embedded_id,
    ]
    for doc_id, text in [(embedded_id, form_text), (standalone_id, second_text)]:
        document = next(item for item in parsed["documents"] if item["source_id"] == doc_id)
        assert document["role"] == "tender"
        assert text in str(document)
    child = _post(admin, run_route + "/rerun", {"expected_revision": paused["revision"], "from_node": "N1"})
    child_state = store.read_json(db.state_ref(child["run_id"]))
    assert child_state["nodes"][0]["output_ref"] == paused_state["nodes"][0]["output_ref"]
    assert store.read_json(child_state["initial_input_ref"]) == initial
    assert _sql(db, "SELECT call_id FROM provider_call_attempts WHERE run_id IN (%s,%s)",
                (run_id, child["run_id"])) == []
    _post(admin, f"{route}/{child['run_id']}/cancel", {"expected_revision": child["revision"]}, status=200)


def test_m3_embedded_freeze_refuses_modified_parent_and_resumes_same_run(m3_http):
    db, root, (admin, _, _), worker, _ = m3_http
    project = _project(admin)
    form, text = _docx("投标人应明确原件归档责任。"), "投标人应明确原件归档责任。"
    form_hash = _hash(form)
    parent_bytes = _pdf_with_members(_pdf(), [("form.docx", form)])
    parent = _ready(_upload(admin, project, "parent.pdf", parent_bytes), 201)
    route = f"/projects/{project}/runs"
    selection = [{"parent_input_id": parent["input_id"], "sha256": form_hash}]
    body = {"tender_input_id": parent["input_id"], "tender_embedded_files": selection, "stop_after_node": "N1"}
    run = _post(admin, route, body)
    run_id = run["run_id"]
    store = LocalStore(root / "store")
    initial = store.read_json(store.read_json(db.state_ref(run_id))["initial_input_ref"])
    parent_path = store.resolve(_sql(db, """SELECT a.path FROM project_inputs p JOIN artifacts a USING (artifact_id)
                                            WHERE p.project_id=%s AND p.input_id=%s""",
                                     (project, parent["input_id"]))[0]["path"])
    parent_path.write_bytes(parent_bytes[:-1] + b" ")
    inventory_route = f"/projects/{project}/inputs/{parent['input_id']}/embedded"
    assert _ready(admin.get(inventory_route), 409)["error"]["code"] == "source_integrity_failed"
    assert _ready(admin.get(f"{inventory_route}/{form_hash}/download"), 409)["error"]["code"] == "source_integrity_failed"
    assert _post(admin, route, body, status=409)["error"]["code"] == "source_integrity_failed"
    worker()
    run_route = f"{route}/{run_id}"
    failed, _ = _delivered(admin, run_route, status="failed")
    assert failed["current_node"] == "N0" and failed["error_code"] == "SOURCE_HASH_MISMATCH"
    failed_state = store.read_json(db.state_ref(run_id))
    assert failed_state["nodes"][0]["status"] == "failed"
    parent_path.write_bytes(parent_bytes)
    resumed = _post(admin, run_route + "/step",
                    {"expected_revision": failed["revision"], "stop_after_node": "N1"}, status=200)
    assert resumed["run_id"] == run_id
    worker()
    _delivered(admin, run_route, status="paused_debug")
    state = store.read_json(db.state_ref(run_id))
    assert [attempt["status"] for attempt in state["nodes"][0]["attempts"]] == ["failed", "succeeded"]
    frozen = store.read_json(state["nodes"][0]["output_ref"])["data"]
    assert frozen["tender_embedded_origins"] == initial["tender_embedded_origins"]
    child = next(source for source in frozen["manifest"]["sources"] if source["sha256"] == form_hash)
    parsed = store.read_json(state["nodes"][1]["output_ref"])["data"]["parsed"]
    assert text in str(next(doc for doc in parsed["documents"] if doc["source_id"] == child["source_id"]))
    assert _sql(db, "SELECT call_id FROM provider_call_attempts WHERE run_id=%s", (run_id,)) == []
