"""Project upload roles and admission for editable tender originals."""

from experiments.deepseek_harness.test_docx_xlsx_tender import _SHEET, _workbook
from test_m2_platform import _command, _login, _project, _view, platform, web
from test_m3_platform import _upload
from test_semi_finished_runner import _docx


def test_official_spreadsheet_is_attachment_only_and_private_sheet_stays_separate(web):
    db, engine, _, _, app = web
    _, owner = _login(app, db)
    project = _project(owner)
    route = f"/projects/{project}"
    sheet = _upload(owner, project, "官方清单.xlsx", _workbook())
    assert sheet.status_code == 201
    sheet_id = sheet.json()["input_id"]
    only_sheet = _view(owner, route)
    assert only_sheet["has_tender_input"] and not only_sheet["has_main_tender_input"]
    assert only_sheet["main_tender_format"] is None
    body = {"pipeline": "semi_finished_agent", "backend": "offline", "tender_input_id": sheet_id}
    refused = _command(owner, route + "/runs", body)
    assert refused.status_code == 422
    assert refused.json()["error"]["message"] == "XLSX 表格仅可作为招标附件，请先选定 PDF 或 DOCX 为招标主件。"
    assert _view(owner, route + "/runs") == []

    main = _upload(owner, project, "主件.docx", _docx()).json()
    private = _upload(owner, project, "项目内部表.xlsx", _workbook(sheet=_SHEET.replace("90万元", "内部记录")),
                      purpose="supplement").json()
    assert _view(owner, route)["main_tender_format"] == "docx"
    legacy = _command(owner, route + "/runs", {"tender_input_id": main["input_id"],
                                               "tender_attachment_input_ids": [sheet_id]})
    assert legacy.status_code == 422
    assert legacy.json()["error"]["code"] == "tender_xlsx_requires_semi_finished"
    response = _command(owner, route + "/runs", {
        **body, "tender_input_id": main["input_id"], "tender_attachment_input_ids": [sheet_id],
        "supplement_input_ids": [private["input_id"]],
    })
    assert response.status_code == 201, response.text
    state = engine.store.read_json(db.state_ref(response.json()["run_id"]))
    manifest = engine.store.read_json(state["initial_input_ref"])["manifest"]
    assert manifest["project"]["source_refs"] == ["tender-" + main["input_id"]]
    assert manifest["source_roles"]["tender-" + sheet_id] == "tender"
    assert manifest["source_roles"]["project-supplement-" + private["input_id"]] == "project_supplement"
