from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from io import BytesIO
from urllib.parse import unquote
from zipfile import ZipFile

import pytest
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from fastapi.testclient import TestClient
from PIL import Image
from psycopg.types.json import Jsonb
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from company_bid.platform import archive_assistant_export as exporter, archive_assistant_provider as provider
from company_bid.platform.archive_index import active_material_rows, archive_documents, package_hashes
from company_bid.platform.library_m3 import _COMPANY_TIMEZONE
from test_m2_platform import _login, platform, web  # noqa: F401


def _png(color):
    stream = BytesIO()
    Image.new("RGB", (160, 220), color).save(stream, format="PNG")
    return stream.getvalue()


def _two_page_pdf():
    output = BytesIO()
    doc = canvas.Canvas(output, invariant=True)
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    doc.setFont("STSong-Light", 15)
    doc.drawString(45, 780, "合同首页")
    doc.drawImage(ImageReader(BytesIO(_png("green"))), 45, 400, 160, 220)
    doc.showPage()
    doc.setFont("STSong-Light", 15)
    doc.drawString(45, 780, "项目其他说明")
    doc.save()
    return output.getvalue()


def _source(client, *, key, title, name, data, facts=None, status="active", category="performance_contract",
            valid_through=None, extension="png"):
    metadata = {"name": name, "group_key": key, "group_title": title, "category": category, "status": status,
                "structured_facts": facts or {}, "source_note": "合成原件测试"}
    if valid_through:
        metadata["valid_through"] = valid_through
    response = client.post("/company/materials", data={"metadata": json.dumps(metadata, ensure_ascii=False)},
                           files={"file": (f"{key}.{extension}", data, "application/octet-stream")})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def actors(web, monkeypatch):
    db, engine, path, _, app = web
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    admin, admin_client = _login(app, db, "superadmin")
    member, member_client = _login(app, db)
    return db, path, app, (admin, admin_client), (member, member_client)


def _template():
    document = Document()
    document.add_paragraph("保留前言")
    intro = document.add_table(rows=1, cols=1)
    intro.cell(0, 0).text = "独立原表"
    table = document.add_table(rows=3, cols=4)
    table.style = "Table Grid"
    table.autofit = False
    for column in table.columns:
        column.width = Cm(3.2)
    for col, text in enumerate(("序号", "项目名称", "合同金额（元）", "招标方专填栏")):
        table.cell(0, col).text = text
    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    original = table.rows[1].cells
    original[0].text, original[1].text = "9", "原有示例保留"
    for cell in table.rows[2].cells:
        cell.width = Cm(3.2)
        run = cell.paragraphs[0].add_run()
        run.font.name = "仿宋"
        run.font.size = Pt(11)
    document.add_paragraph("保留表后说明")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def _inspect(client, keys, content=None):
    return client.post("/company/assistant/export/inspect-template", data={"group_keys": json.dumps(keys)},
                       files={"file": ("参考表.docx", _template() if content is None else content, "application/octet-stream")})


def _export(client, keys, **options):
    return client.post("/company/assistant/export/docx", json={
        "title": "公司档案导出", "group_keys": keys, "mode": "default", "attachment_mode": "none",
        "include_gap_note": True, **options,
    })


def _read_docx(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert "公司档案导出.docx" in unquote(response.headers["content-disposition"])
    with ZipFile(BytesIO(response.content)) as package:
        assert package.testzip() is None
    return Document(BytesIO(response.content))


def test_natural_archive_search_current_versions_filters_gaps_and_permissions(actors):
    db, _, app, (administrator, admin), (_, member) = actors
    year = datetime.now(_COMPANY_TIMEZONE).year
    start = {"page_role": "合同首页", "signed_year": year, "client_name": "测试业主", "contract_amount_wan": 98.5}
    cover = _source(admin, key="pipeline-one", title="管道巡检服务", name="01 合同首页", data=_png("red"), facts=start)
    _source(admin, key="pipeline-one", title="管道巡检服务", name="02 发票", data=_png("blue"), facts={"page_role": "发票"})
    _source(admin, key="pipeline-one", title="管道巡检服务", name="03 待补签章", data=_png("white"),
            facts={"page_role": "待补合同签章页"})
    _source(admin, key="pipeline-two", title="管道巡检补充服务", name="首页", data=_png("gray"), facts=start)
    _source(admin, key="inactive", title="停用巡检项目", name="发票", data=_png("yellow"),
            facts={"page_role": "发票", "signed_year": year}, status="inactive")
    _source(admin, key="expired-qualification", title="旧资格证书", name="资格证书", data=_png("black"),
            facts={"page_role": "资质证书"}, category="qualification_certificate", valid_through="2000-01-01")
    _source(admin, key="audit", title="财务审计报告", name="审计报告", data=_png("purple"),
            facts={"page_role": "审计报告"}, category="financial_audit")

    query = {"query": "查找近五年有发票的巡检业绩", "limit": 10}
    malformed = {"content": b"{", "headers": {"Content-Type": "application/json"}}
    with TestClient(app) as anonymous:
        assert anonymous.post("/company/assistant/search", json=query).status_code == 401
        assert anonymous.post("/company/assistant/search", **malformed).status_code == 401
        assert anonymous.post("/company/assistant/export/docx", **malformed).status_code == 401
    assert member.post("/company/assistant/search", **malformed).status_code == 422
    response = member.post("/company/assistant/search", json=query)
    assert response.status_code == 200, response.text
    result = response.json()
    assert admin.post("/company/assistant/search", json=query).json() == result
    assert result["interpreted_plan"]["year_from"] == year - 4
    assert result["interpreted_plan"]["require_flags"] == ["has_invoice"]
    assert result["total_matched"] == 2
    assert result["confirmed_total"] == 1 and result["needs_verification_total"] == 1
    found, pending = result["matches"]
    assert pending["group_key"] == "pipeline-two" and pending["unverified_conditions"] == ["require_invoice"]
    assert found["group_key"] == "pipeline-one" and found["facts"]["owner"] == "测试业主"
    assert found["facts"]["amount"] == "98.5" and "sign_date" not in found["facts"]
    assert found["page_roles"]["has_invoice"] and not found["page_roles"]["has_contract_stamp"]
    assert "档案未标注合同双方签章页，请核对原件" in found["known_gaps"]
    link = next(row["file_url"] for row in found["materials"] if row["material_id"] == cover["material_id"])
    assert member.get(link).content == _png("red")
    expired = member.post("/company/assistant/search", json={"query": "旧资格证书资质"}).json()["matches"]
    assert any("有效期已届满" in note for item in expired for note in item["known_gaps"])
    audit, = member.post("/company/assistant/search", json={"query": "审计报告"}).json()["matches"]
    assert "档案未标注财务报表附注页，请核对原件" in audit["known_gaps"]

    checked_gap = "人工核验确认缺少合同双方签章页"
    with db._transaction() as connection:
        groups, evidence = archive_documents(active_material_rows(connection))
        hashes = package_hashes(groups, evidence)[found["group_id"]]
        connection.execute("""INSERT INTO company_archive_card_overrides
            (group_id, revision, source_sha256, card, reviewed_by) VALUES (%s,1,%s::sha256_hex[],%s,%s)""",
            (found["group_id"], hashes, Jsonb({"verification_status": "human_verified", "owner": "人工核对业主",
                                            "review_note": "逐页核对该套包全部原件", "known_gaps": [checked_gap]}), administrator["user_id"]))
    reviewed = member.post("/company/assistant/search", json=query).json()["matches"][0]
    assert reviewed["facts"]["owner"] == "人工核对业主"
    assert checked_gap in reviewed["known_gaps"]

    replaced = admin.post(f"/company/materials/{cover['material_id']}/versions",
                          data={"metadata": json.dumps({"name": "01 合同首页更正", "category": "performance_contract", "status": "active",
                                "group_key": "pipeline-one", "group_title": "管道巡检服务", "structured_facts": start,
                                "expected_version": cover["version"]})},
                          files={"file": ("corrected.png", _png("orange"), "image/png")})
    assert replaced.status_code == 201, replaced.text
    updated = member.post("/company/assistant/search", json=query).json()["matches"][0]
    assert updated["facts"]["owner"] == "测试业主"
    assert checked_gap not in updated["known_gaps"]
    assert "档案未标注合同双方签章页，请核对原件" in updated["known_gaps"]
    original = next(row for row in updated["materials"] if row["material_id"] == cover["material_id"])
    assert original["name"] == "01 合同首页更正" and original["file_url"].endswith("version=2")
    assert member.get(original["file_url"]).content == _png("orange")


def test_default_word_matches_known_facts_key_attachments_and_audit(actors, tmp_path):
    db, _, app, (_, admin), (actor, member) = actors
    _source(admin, key="proof", title="管道检测项目", name="01 合同首页", data=_png("red"),
            facts={"client_name": "测试业主", "page_role": "合同首页"})
    _source(admin, key="proof", title="管道检测项目", name="02 验收报告", data=_png("blue"),
            facts={"page_role": "验收报告"})
    _source(admin, key="proof", title="管道检测项目", name="03 其他页", data=_png("gray"))
    assert _export(TestClient(app), ["proof"]).status_code == 401
    assert _export(member, ["unknown"]).json()["error"]["code"] == "archive_group_unavailable"
    response = _export(member, ["proof"], attachment_mode="key_pages")
    doc = _read_docx(response)
    assert doc.sections[0].orientation == WD_ORIENT.LANDSCAPE
    assert len(doc.tables[0].columns) == 7
    assert doc.tables[0].rows[0]._tr.trPr.find(qn("w:tblHeader")) is not None
    assert doc.tables[0].cell(0, 0).paragraphs[0].runs[0].font.size.pt == 10.5
    first_heading = doc.paragraphs[0].runs[0]
    assert first_heading.font.name == "宋体" and first_heading.font.size.pt == 16
    assert [cell.text for cell in doc.tables[0].rows[1].cells][1:6] == ["管道检测项目", "测试业主", "【待补】", "【待补】", "【待补】"]
    assert len(doc.inline_shapes) == 2
    assert len(doc.element.xpath(".//w:pageBreakBefore[not(@w:val) or @w:val='1']")) == 2
    assert not doc.element.xpath(".//w:br[@w:type='page']")
    assert any("档案未标注合同双方签章页，请核对原件" in paragraph.text for paragraph in doc.paragraphs)
    assert any("档案未标注合同范围页，请核对原件" in paragraph.text for paragraph in doc.paragraphs)
    (tmp_path / "default-export.docx").write_bytes(response.content)

    all_doc = _read_docx(_export(member, ["proof"], attachment_mode="all_pages", include_gap_note=False))
    assert len(all_doc.inline_shapes) == 3 and all(p.text != "缺件核对提醒" for p in all_doc.paragraphs)
    with db._transaction() as connection:
        audits = connection.execute("SELECT actor_id FROM audit_events WHERE action = 'company.assistant.export_docx'").fetchall()
    assert [row["actor_id"] for row in audits] == [actor["user_id"], actor["user_id"]]


def test_reference_template_styles_blank_rows_clone_and_owner(actors, tmp_path):
    _, path, app, (_, admin), (_, member) = actors
    _source(admin, key="first", title="一号巡检项目", name="合同首页", data=_png("red"),
            facts={"page_role": "合同首页", "contract_amount_wan": "3.25"})
    _source(admin, key="second", title="二号巡检项目", name="合同首页", data=_png("blue"))
    keys = ["second", "first"]
    assert _inspect(TestClient(app), keys).status_code == 401
    inspected = _inspect(member, keys)
    assert inspected.status_code == 200, inspected.text
    info = inspected.json()
    assert info["filename"] == "参考表.docx" and len(info["tables"]) == 2
    assert info["tables"][1] == {"table_index": 1, "row_count": 3, "column_count": 4,
                                  "headers": ["序号", "项目名称", "合同金额（元）", "招标方专填栏"],
                                  "sample_rows": [["9", "原有示例保留", "", ""], ["", "", "", ""]]}
    fields = info["column_mappings"][1]["fields"]
    assert fields == ["seq", "title", "amount", "blank_pending"]
    options = {"mode": "template", "table_index": 1, "template_id": info["template_id"]}
    cross_user = _export(admin, keys, **options)
    assert cross_user.status_code == 404 and cross_user.json()["error"]["code"] == "archive_template_not_found"
    assert _export(member, keys, column_mappings=fields[:-1], **options).status_code == 422
    response = _export(member, keys, column_mappings=fields, attachment_mode="all_pages", **options)
    doc = _read_docx(response)
    assert doc.tables[0].cell(0, 0).text == "独立原表"
    table = doc.tables[1]
    assert table.style.name == "Table Grid" and table.columns[0].width.cm == pytest.approx(3.2, abs=0.01)
    assert [cell.text for cell in table.rows[1].cells][:2] == ["9", "原有示例保留"]
    assert [cell.text for cell in table.rows[2].cells] == ["1", "二号巡检项目", "【待补】", "【待补】"]
    assert [cell.text for cell in table.rows[3].cells] == ["2", "一号巡检项目", "32500.00", "【待补】"]
    for row in table.rows[2:]:
        assert row.cells[1].paragraphs[0].runs[0].font.name == "仿宋"
    assert [paragraph.text for paragraph in doc.paragraphs[:2]] == ["保留前言", "保留表后说明"]
    assert len(doc.inline_shapes) == 2 and not doc.element.xpath(".//w:br[@w:type='page']")
    (tmp_path / "reference-export.docx").write_bytes(response.content)
    stored = path / "store" / "assistant-export" / info["template_id"] / "template.docx"
    stored.write_bytes(b"invalid test template")
    changed = _export(member, keys, **options)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "archive_template_integrity_failed"


def test_archive_pdf_pages_are_selected_literally_and_integrity_is_enforced(actors):
    db, path, _, (_, admin), (_, member) = actors
    original = _source(admin, key="native-pdf", title="原生合同", name="原生合同", data=_two_page_pdf(), extension="pdf")
    key = _read_docx(_export(member, ["native-pdf"], attachment_mode="key_pages"))
    assert len(key.inline_shapes) == 1
    all_pages = _read_docx(_export(member, ["native-pdf"], attachment_mode="all_pages"))
    assert len(all_pages.inline_shapes) == 2
    with db._transaction() as connection:
        row = connection.execute("""SELECT a.path FROM company_material_versions v JOIN artifacts a USING (artifact_id)
            WHERE v.material_id = %s""", (original["material_id"],)).fetchone()
    (path / "store" / row["path"]).write_bytes(b"tampered fixture")
    broken = _export(member, ["native-pdf"], attachment_mode="all_pages")
    assert broken.status_code == 409 and broken.json()["error"]["code"] == "source_integrity_failed"


def test_archive_pdf_does_not_hold_pdfium_lock_while_word_consumes_pages(monkeypatch):
    render = exporter.render_png
    open_pdf = exporter.pdfium.PdfDocument
    calls = []

    def checked_render(page):
        assert exporter._PDF_LOCK.locked()
        calls.append("render")
        return render(page)

    class CheckedPdf(open_pdf):
        def __init__(self, content):
            assert exporter._PDF_LOCK.locked()
            calls.append("open")
            super().__init__(content)

        def close(self):
            assert exporter._PDF_LOCK.locked()
            calls.append("close")
            super().close()

    monkeypatch.setattr(exporter, "render_png", checked_render)
    monkeypatch.setattr(exporter.pdfium, "PdfDocument", CheckedPdf)
    pages = exporter._pdf_proof_pages(_two_page_pdf(), "performance_contract", "原生合同", "all_pages", False)
    with closing(pages):
        caption, png = next(pages)
        assert caption.endswith("（第 1 页）") and png.startswith(b"\x89PNG")
        assert exporter._PDF_LOCK.acquire(blocking=False)
        exporter._PDF_LOCK.release()
    assert calls == ["open", "render", "close"]


def test_money_and_date_conflicts_are_reported_and_withheld_from_word(actors):
    db, _, _, (administrator, admin), (_, member) = actors
    _source(admin, key="conflicted", title="巡检合同", name="合同首页", data=_png("red"),
            facts={"page_role": "合同首页", "contract_amount_wan": "3.25", "signed_year": 2021})
    _source(admin, key="conflicted", title="巡检合同", name="合同签章", data=_png("blue"),
            facts={"page_role": "合同签章页", "contract_amount_wan": "4", "signed_year": 2022})
    _source(admin, key="matching", title="校准合同", name="合同首页", data=_png("green"),
            facts={"page_role": "合同首页", "contract_amount_wan": "10.0", "signed_year": 2021})
    _source(admin, key="matching", title="校准合同", name="合同签章", data=_png("yellow"),
            facts={"page_role": "合同签章页", "contract_amount_wan": "10.00", "signed_year": 2021})
    with db._transaction() as connection:
        groups, evidence = archive_documents(active_material_rows(connection))
        gid = "library-group-performance_contract-conflicted"
        hashes = package_hashes(groups, evidence)[gid]
        connection.execute("""INSERT INTO company_archive_card_overrides
            (group_id, revision, source_sha256, card, reviewed_by) VALUES (%s,1,%s::sha256_hex[],%s,%s)""",
            (gid, hashes, Jsonb({"verification_status": "human_verified", "amount_wan": 3.25, "sign_date": "2021-06-01"}),
             administrator["user_id"]))
    matches = member.post("/company/assistant/search", json={"query": "业绩"}).json()["matches"]
    by_key = {item["group_key"]: item for item in matches}
    conflict = by_key["conflicted"]
    assert not {"amount", "sign_year", "sign_date"} & set(conflict["facts"])
    assert {"合同金额记录不一致，待核", "签订年份记录不一致，待核", "签订日期记录不一致，待核"}.issubset(conflict["known_gaps"])
    assert by_key["matching"]["facts"]["amount"] == "10"
    word = _read_docx(_export(member, ["conflicted", "matching"]))
    assert [cell.text for cell in word.tables[0].rows[1].cells][3:6] == ["【待补】"] * 3
    assert word.tables[0].rows[2].cells[5].text == "10"
    assert any("合同金额记录不一致，待核" in paragraph.text for paragraph in word.paragraphs)


def test_model_plans_are_bounded_while_word_export_remains_deterministic(actors, monkeypatch):
    _, _, _, (_, admin), (_, member) = actors
    _source(admin, key="known", title="现有巡检项目", name="合同首页", data=_png("red"), facts={"page_role": "合同首页"})
    calls = []

    def response(_library, operation, payload, _instructions, schema, *, max_tokens):
        calls.append((operation, max_tokens))
        if operation == "archive_search":
            assert payload["query"] == "口述巡检检索"
            return schema(categories=["performance_contract"], keywords=["巡检"], target_count=1)
        assert payload["selected_categories"] == ["performance_contract"]
        return schema.model_validate({"column_mappings": [{"table_index": 0, "fields": ["blank_pending"]},
                                      {"table_index": 1, "fields": ["seq", "title", "amount", "blank_pending"]}]})

    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    monkeypatch.setattr(provider, "json_call", response)
    results = member.post("/company/assistant/search", json={"query": "口述巡检检索"})
    assert results.status_code == 200 and [row["group_key"] for row in results.json()["matches"]] == ["known"]
    inspected = _inspect(member, ["known"])
    assert inspected.status_code == 200, inspected.text
    _read_docx(_export(member, ["known"], mode="template", template_id=inspected.json()["template_id"], table_index=1))
    assert calls == [("archive_search", 800), ("archive_template_columns", 2400)]
    broken = BytesIO(_template())
    with ZipFile(broken, "a") as archive:
        archive.writestr("word/vbaProject.bin", b"synthetic invalid macro fixture")
    blocked = _inspect(member, ["known"], broken.getvalue())
    assert blocked.status_code == 422 and blocked.json()["error"]["code"] == "upload_macro_enabled"
