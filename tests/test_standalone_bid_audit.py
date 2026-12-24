"""Tests for the Standalone Final Bid Audit Center (zero-library intranet OCR proof & performance audit)."""

from __future__ import annotations

from datetime import date
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from docx.shared import Inches
from PIL import Image, ImageDraw
import pytest

from company_bid.platform.bid_proof_auditor import (
    audit_bid_proofs,
    extract_tender_audit_criteria,
)
from company_bid.platform.final_bid_audit import _extract_document_view
from company_bid.platform.store import LocalStore


def _make_png(tag: str, color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (480, 320), color=color)
    draw = ImageDraw.Draw(im)
    draw.rectangle((20, 20, 460, 300), outline=(40, 40, 40), width=4)
    draw.text((40, 40), tag, fill=(20, 20, 20))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _build_tender_docx() -> bytes:
    doc = Document()
    doc.add_heading("某石化园区机电安装改造工程招标文件", level=1)
    doc.add_paragraph("项目名称：某石化园区机电安装改造工程")
    doc.add_paragraph("招标编号：SH-JD-2026-088")
    doc.add_paragraph("公告发布日期：2026年12月01日")
    doc.add_paragraph("投标截止（开标）时间：2026年12月30日 09:30")
    doc.add_paragraph("最高投标限价：1200万元")
    doc.add_heading("资格审查与业绩要求", level=2)
    doc.add_paragraph("★投标人须具备有效营业执照及安全生产许可证，否则否决投标。")
    doc.add_paragraph(
        "类似业绩要求：自2023年1月1日至今，至少提供2项单项合同金额不低于500万元的石油化工或机电安装类似工程业绩，"
        "每项须提供合同关键页、中标通知书、竣工验收证明及增值税发票扫描件。"
    )
    doc.add_paragraph("信誉要求：提供信用中国、中国执行信息公开网查询截图（公告发布后查询有效）。")
    doc.add_paragraph("人员要求：拟任项目经理须具备一级建造师及安全考核合格证，并提供近6个月社保证明。")
    doc.add_heading("评分细则", level=2)
    doc.add_paragraph("技术方案评分标准：施工重难点分析满分15分，HSE安全保障满分10分。")
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_bid_docx_with_proof_images() -> tuple[bytes, dict[bytes, str]]:
    """Create a realistic DOCX with embedded scan PNGs and return (docx_bytes, image_bytes -> ocr_text)."""
    ocr_by_tag: dict[str, str] = {
        "qual_expired": (
            "安全生产许可证\n单位名称：测试工程有限公司\n"
            "有效期至：2025年10月01日\n发证机关：省住建厅"
        ),
        "credit_stale": (
            "信用中国 法人和非法人组织公共信用信息报告\n查询时间：2026-08-05\n"
            "未列入失信被执行人及重大税收违法失信主体"
        ),
        "staff_cert": (
            "中华人民共和国一级建造师注册证书\n姓名：张三\n身份证号：370102198505121234\n"
            "注册专业：机电工程\n有效期至：2028年06月30日"
        ),
        "staff_ss": (
            "社会保险参保证明\n姓名：张三 联系电话：13800138000\n"
            "缴费明细：2026-06、2026-07、2026-08、2026-09、2026-10、2026-11 正常参保"
        ),
        "perf1_contract": (
            "建设工程施工合同\n项目名称：东方石化罐区机电安装工程\n"
            "发包人：东方石化有限公司\n合同总金额：人民币680万元\n"
            "银行账号：6222021234567890123\n签订日期：2024年06月18日"
        ),
        "perf1_award": "中标通知书\n项目名称：东方石化罐区机电安装工程\n中标金额：680万元\n日期：2024年06月02日",
        "perf1_accept": "竣工验收证明\n项目名称：东方石化罐区机电安装工程\n验收结论：验收合格\n竣工日期：2025年03月20日",
        "perf1_invoice": "增值税专用发票\n价税合计：¥6800000.00\n不含税金额：6238532.11 税额：561467.89\n开票日期：2025年04月10日",
        "perf2_contract": (
            "施工合同协议书\n项目名称：某办公楼装饰装修工程\n"
            "甲方：某园区管委会\n合同金额：280万元\n签订日期：2021年05月10日"
        ),
    }

    png_by_tag: dict[str, bytes] = {}
    ocr_by_prefix: dict[bytes, str] = {}
    palette = [
        (240, 245, 250), (245, 240, 235), (235, 248, 240), (250, 242, 245),
        (242, 244, 236), (238, 240, 252), (248, 246, 234), (236, 248, 248), (246, 236, 236),
    ]
    for (tag, txt), color in zip(ocr_by_tag.items(), palette):
        blob = _make_png(tag, color)
        png_by_tag[tag] = blob
        ocr_by_prefix[blob[:64]] = txt

    doc = Document()
    doc.add_heading("第一章 投标函", level=1)
    doc.add_paragraph("项目名称：某石化园区机电安装改造工程，招标编号：SH-JD-2026-088。")

    doc.add_heading("第二章 资格证明文件", level=1)
    doc.add_paragraph("安全生产许可证扫描件：")
    doc.add_picture(BytesIO(png_by_tag["qual_expired"]), width=Inches(4))

    doc.add_heading("第三章 信誉查询截图", level=1)
    doc.add_paragraph("信用中国查询截图：")
    doc.add_picture(BytesIO(png_by_tag["credit_stale"]), width=Inches(4))

    doc.add_heading("第四章 项目管理机构及人员社保", level=1)
    t_staff = doc.add_table(rows=3, cols=3)
    t_staff.rows[0].cells[0].text = "拟任职务"
    t_staff.rows[0].cells[1].text = "姓名"
    t_staff.rows[0].cells[2].text = "执业资格"
    t_staff.rows[1].cells[0].text = "项目经理"
    t_staff.rows[1].cells[1].text = "张三"
    t_staff.rows[1].cells[2].text = "一级建造师"
    t_staff.rows[2].cells[0].text = "技术负责人"
    t_staff.rows[2].cells[1].text = "李四"
    t_staff.rows[2].cells[2].text = "高级工程师"
    doc.add_picture(BytesIO(png_by_tag["staff_cert"]), width=Inches(4))
    doc.add_picture(BytesIO(png_by_tag["staff_ss"]), width=Inches(4))

    doc.add_heading("第五章 类似业绩证明", level=1)
    t_perf = doc.add_table(rows=3, cols=4)
    t_perf.rows[0].cells[0].text = "项目名称"
    t_perf.rows[0].cells[1].text = "发包人"
    t_perf.rows[0].cells[2].text = "合同金额（万元）"
    t_perf.rows[0].cells[3].text = "签订日期"
    t_perf.rows[1].cells[0].text = "东方石化罐区机电安装工程"
    t_perf.rows[1].cells[1].text = "东方石化有限公司"
    t_perf.rows[1].cells[2].text = "680"
    t_perf.rows[1].cells[3].text = "2024-06-18"
    t_perf.rows[2].cells[0].text = "某办公楼装饰装修工程"
    t_perf.rows[2].cells[1].text = "某园区管委会"
    t_perf.rows[2].cells[2].text = "280"
    t_perf.rows[2].cells[3].text = "2021-05-10"

    for tag in ("perf1_contract", "perf1_award", "perf1_accept", "perf1_invoice", "perf2_contract"):
        doc.add_paragraph(f"附件图：{tag}")
        doc.add_picture(BytesIO(png_by_tag[tag]), width=Inches(4))

    buf = BytesIO()
    doc.save(buf)
    # Map normalized RGB PNG bytes to OCR text via exact pixel color signature
    color_map = {color: txt for color, txt in zip(palette, ocr_by_tag.values())}
    return buf.getvalue(), color_map


def test_extract_tender_audit_criteria_and_zero_library_proof_audit(tmp_path: Path):
    store = LocalStore(tmp_path / "store")
    tender_bytes = _build_tender_docx()
    criteria = extract_tender_audit_criteria(tender_bytes, "某石化园区机电安装改造工程招标文件.docx", store=store)

    assert criteria["tender_code"] == "SH-JD-2026-088"
    assert criteria["ceiling_wan"] == pytest.approx(1200.0)
    assert criteria["bid_deadline"] == "2026-12-30"
    assert criteria["announcement_date"] == "2026-12-01"
    perf_req = criteria["performance_requirements"]
    assert perf_req["since_date"] == "2023-01-01"
    assert perf_req["min_amount_wan"] == pytest.approx(500.0)
    assert perf_req["min_count"] == 2
    assert set(perf_req["required_proofs"]) >= {"contract", "award_notice", "acceptance", "invoice"}
    assert "机电安装" in perf_req["scope_keywords"]
    assert "信用中国" in criteria["credit_requirements"]["required_sites"]
    assert criteria["personnel_requirements"]["social_security_months"] == 6

    bid_bytes, color_map = _build_bid_docx_with_proof_images()
    doc = Document(BytesIO(bid_bytes))
    view = _extract_document_view(doc)

    calls = {"count": 0}

    def _mock_ocr_transport(endpoint: str, png_bytes: bytes, label: str, timeout: float):
        calls["count"] += 1
        with Image.open(BytesIO(png_bytes)) as im:
            pixel = im.convert("RGB").getpixel((5, 5))
        text = color_map[pixel]
        payload = {
            "engine": "intranet_paddle",
            "pages": [{"text": text, "items": [{"text": ln, "score": 0.96} for ln in text.splitlines() if ln.strip()]}],
        }
        return 200, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    result = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
        ocr_transport=_mock_ocr_transport,
    )

    assert result["ocr"]["status"] == "completed"
    assert result["ocr"]["recognized_count"] == 9
    assert calls["count"] == 9

    # Performance suitability checks
    perf_items = {item["title"]: item for item in result["performance"]["items"]}
    p1 = perf_items["东方石化罐区机电安装工程"]
    assert p1["verdict"] == "preliminary_pass"
    assert p1["date_status"] == "pass"
    assert p1["amount_status"] == "pass"
    assert p1["proof_bundle_status"] == "pass"
    assert set(p1["proof_types"]) >= {"contract", "award_notice", "acceptance", "invoice"}
    # Non-pricing proof details (e.g. bank account) stay intact; only current bid pricing is redacted
    joined_excerpts = " ".join(p1["redacted_excerpts"])
    assert "6222021234567890123" in joined_excerpts

    p2 = perf_items["某办公楼装饰装修工程"]
    assert p2["verdict"] == "likely_unqualified"
    assert p2["date_status"] == "fail"
    assert p2["amount_status"] == "fail"
    assert "invoice" in p2["missing_proofs"]

    # Expired qualification license caught without any company archive!
    quals = result["qualifications"]
    assert len(quals) == 1
    assert quals[0]["doc_label"] == "安全生产许可证"
    assert quals[0]["status"] == "expired"

    # Stale credit screenshot caught (2026-08-05 < 2026-12-01 announcement)
    credits = result["credit_screenshots"]
    assert len(credits) == 1
    assert credits[0]["status"] == "stale"

    # Personnel consistency caught: 张三 ok (6 months SS + valid cert), 李四 missing proofs
    staff_by_name = {p["name"]: p for p in result["personnel"]}
    assert staff_by_name["张三"]["status"] == "pass"
    assert len(staff_by_name["张三"]["ss_months"]) == 6
    assert staff_by_name["李四"]["status"] == "warning"

    # Blockers rolled into findings
    blocker_titles = [f["title"] for f in result["findings"] if f["severity"] == "blocker"]
    assert any("安全生产许可证" in t for t in blocker_titles)
    assert any("信誉截图" in t for t in blocker_titles)
    assert any("某办公楼装饰装修工程" in t for t in blocker_titles)
    assert any("业绩数量可能不足" in t for t in blocker_titles)

    # Second run hits 100% SHA-256 disk cache (zero transport calls!)
    calls["count"] = 0
    result_cached = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
        ocr_transport=_mock_ocr_transport,
    )
    assert calls["count"] == 0
    assert result_cached["ocr"]["cached_count"] == 9
    assert result_cached["performance"]["counts"] == result["performance"]["counts"]


def test_proof_audit_gracefully_degrades_when_intranet_ocr_unconfigured(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("COMPANY_BID_INTRANET_OCR_URL", raising=False)
    bid_bytes, _ = _build_bid_docx_with_proof_images()
    doc = Document(BytesIO(bid_bytes))
    view = _extract_document_view(doc)
    res = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=extract_tender_audit_criteria(_build_tender_docx(), "tender.docx", run_ocr=False),
        store=LocalStore(tmp_path / "store"),
        run_ocr=True,
    )
    assert res["ocr"]["status"] == "unconfigured"
    # Even without OCR, claimed table performances are still evaluated against tender criteria!
    assert res["performance"]["counts"]["total"] == 2
    assert res["performance"]["counts"]["likely_unqualified"] == 1


def test_standalone_audit_http_routes_and_5dim_ai_review_and_isolation(tmp_path: Path, monkeypatch):
    """Exercise FastAPI /standalone-audits/* routes, owner isolation, revision upload, and 5-dim AI review."""
    from datetime import datetime, timezone
    from fastapi.testclient import TestClient
    from company_bid.platform import standalone_bid_audit as sba
    from company_bid.platform.api import create_app
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.db import NotFound
    from company_bid.platform.observe import PlatformObserver
    from tests.test_admin_users_and_logs import _InMemoryAdminDb

    class _StandaloneAuditMockDb(_InMemoryAdminDb):
        def __init__(self):
            super().__init__()
            self.cases: dict[str, dict] = {}
            self.audits: dict[str, dict] = {}

        def _actor(self, conn, actor_id, *, lock=False):
            u = self.users.get(actor_id)
            if not u or not u["active"]:
                raise NotFound("actor missing")
            return u

    db = _StandaloneAuditMockDb()
    owner = db.create_user("时华月", new_password_hash("123456"), role="member", display_name="时华月")
    other = db.create_user("岳笑笑", new_password_hash("123456"), role="member", display_name="岳笑笑")
    admin = db.create_user("admin", new_password_hash("123456"), role="superadmin", display_name="管理员")
    store = LocalStore(tmp_path / "store")

    # Monkeypatch DB persistence helpers in standalone_bid_audit to back onto db.cases / db.audits for PG-free HTTP test
    orig_create = sba.create_standalone_audit_case_and_run

    def _fake_create_case(db_, store_, actor_id, **kwargs):
        # Run real core extraction & proof audit without Postgres!
        from company_bid.platform.bid_proof_auditor import extract_tender_bundle_criteria

        tender_criteria = {}
        tender_key = None
        eff_tenders = list(kwargs.get("tender_files") or [])
        if not eff_tenders and kwargs.get("tender_bytes") and kwargs.get("tender_filename"):
            eff_tenders = [(kwargs["tender_filename"], kwargs["tender_bytes"])]
        if eff_tenders:
            tender_criteria = extract_tender_bundle_criteria(eff_tenders, store=store_, run_ocr=False)
            tender_key = "standalone-audits/mock/tender.docx"
            sba._store_immutable_bytes(store_, tender_key, eff_tenders[0][1])
            tender_criteria["tender_files"] = [
                {
                    "file_id": f"tf{i}",
                    "filename": name,
                    "role": "main" if i == 0 else "attachment",
                    "format": Path(name).suffix.lower().lstrip(".") or "docx",
                    "storage_key": tender_key,
                    "size_bytes": len(blob),
                }
                for i, (name, blob) in enumerate(eff_tenders)
            ]
        safe_name, fmt, report, proof_audit, wps_res, ceil_wan, dl = sba._execute_bid_audit_core(
            db=db_,
            store=store_,
            bid_filename=kwargs["bid_filename"],
            bid_bytes=kwargs["bid_bytes"],
            case_title=kwargs.get("title") or tender_criteria.get("project_name") or "测试审标",
            company_name_hint=kwargs.get("company_name_hint") or "",
            tender_criteria=tender_criteria,
            ceiling_wan=kwargs.get("ceiling_wan"),
            bid_deadline=kwargs.get("bid_deadline"),
            run_wps=False,
            run_proof_ocr=False,
            max_ocr_images=10,
        )
        cid = "c" * 32
        aid = "a" * 32
        src_key = f"standalone-audits/{cid}/v1-{aid}/source.{fmt}"
        sba._store_immutable_bytes(store_, src_key, kwargs["bid_bytes"])
        tender_criteria["_per_file_texts"] = [["招标文件.docx", "main", "仅内部保存的招标原文"]]
        tender_criteria["_full_text"] = "仅内部保存的完整招标原文"
        now = datetime.now(timezone.utc)
        case_row = {
            "case_id": cid,
            "owner_user_id": actor_id,
            "owner_username": db_.users[actor_id]["username"],
            "title": kwargs.get("title") or tender_criteria.get("project_name") or safe_name,
            "tender_filename": kwargs.get("tender_filename"),
            "tender_storage_key": tender_key,
            "tender_criteria_json": tender_criteria,
            "company_name_hint": kwargs.get("company_name_hint") or "",
            "ceiling_wan": ceil_wan,
            "bid_deadline_date": dl,
            "archived": False,
            "created_at": now,
            "updated_at": now,
            "version_count": 1,
        }
        audit_row = {
            "audit_id": aid,
            "case_id": cid,
            "owner_user_id": actor_id,
            "version_no": 1,
            "uploaded_by": actor_id,
            "original_filename": safe_name,
            "source_storage_key": src_key,
            "source_sha256": "0" * 64,
            "source_size_bytes": len(kwargs["bid_bytes"]),
            "refreshed_docx_key": None,
            "refreshed_docx_bytes": None,
            "refreshed_pdf_key": None,
            "refreshed_pdf_bytes": None,
            "wps_status": wps_res.get("status", "skipped"),
            "wps_error_reason": None,
            "page_count": None,
            "toc_entry_count": None,
            "overall_status": report["overall_status"],
            "blocker_count": report["counts"]["blocker"],
            "warning_count": report["counts"]["warning"],
            "info_count": report["counts"]["info"],
            "ceiling_wan": ceil_wan,
            "bid_deadline_date": dl,
            "notes": kwargs.get("notes") or "",
            "report_json": report,
            "proof_audit_json": proof_audit,
            "ai_review_json": None,
            "created_at": now,
        }
        db_.cases[cid] = case_row
        db_.audits[aid] = audit_row
        return {
            "case": {**sba._serialize_case_summary(case_row, audit_row),
                     "tender_criteria": sba._public_tender_criteria(tender_criteria)},
            "versions": [sba._serialize_audit_version(audit_row, include_detail=False)],
            "active_audit": sba._serialize_audit_version(audit_row, include_detail=True),
        }

    def _fake_list_cases(db_, actor_id):
        u = db_.users[actor_id]
        items = []
        for c in db_.cases.values():
            if c["archived"]:
                continue
            if u["role"] != "superadmin" and c["owner_user_id"] != actor_id:
                continue
            latest = next((a for a in db_.audits.values() if a["case_id"] == c["case_id"]), None)
            items.append(sba._serialize_case_summary(c, latest))
        return items

    def _fake_get_case(db_, actor_id, case_id, *, audit_id=None):
        u = db_.users[actor_id]
        c = db_.cases.get(case_id)
        if not c or c["archived"] or (u["role"] != "superadmin" and c["owner_user_id"] != actor_id):
            raise NotFound("not found")
        a = next((x for x in db_.audits.values() if x["case_id"] == case_id), None)
        return {
            "case": {**sba._serialize_case_summary(c, a),
                     "tender_criteria": sba._public_tender_criteria(c["tender_criteria_json"])},
            "versions": [sba._serialize_audit_version(a, include_detail=False)] if a else [],
            "active_audit": sba._serialize_audit_version(a, include_detail=True) if a else None,
        }

    from company_bid.platform import standalone_bid_audit_api as sba_api

    monkeypatch.setattr(sba_api, "create_standalone_audit_case_and_run", _fake_create_case)
    monkeypatch.setattr(sba_api, "list_standalone_audit_cases", _fake_list_cases)
    monkeypatch.setattr(sba_api, "get_standalone_audit_case", _fake_get_case)
    monkeypatch.setattr(sba, "_llm_backend", lambda: "deepseek")

    app = create_app(
        db,
        SimpleNamespace(store=store, backend="offline"),
        staging_root=tmp_path / "staging",
        session_secret=b"s" * 40,
        secure_cookies=False,
        observer=PlatformObserver(tmp_path / "obs"),
    )
    headers = {"Origin": "http://testserver"}

    owner_client = TestClient(app, base_url="http://testserver", headers=headers)
    assert owner_client.post("/auth/login", json={"username": "时华月", "password": "123456"}).status_code == 200

    caps = owner_client.get("/standalone-audits/capabilities")
    assert caps.status_code == 200
    assert "intranet_ocr_ok" in caps.json() and "wps_configured" in caps.json()

    bid_bytes, _ = _build_bid_docx_with_proof_images()
    tender_bytes = _build_tender_docx()
    res_create = owner_client.post(
        "/standalone-audits/cases",
        files={
            "bid_file": ("成品标书v1.docx", bid_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "tender_file": ("招标文件.docx", tender_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        },
        data={"run_wps": "false", "run_proof_ocr": "false"},
    )
    assert res_create.status_code == 201, res_create.text
    payload = res_create.json()
    case_id = payload["case"]["case_id"]
    assert payload["case"]["has_tender"] is True
    assert payload["active_audit"]["perf_total"] == 2
    assert payload["active_audit"]["perf_unqualified"] == 1
    checks = payload["active_audit"]["report"]["checks"]
    assert len(checks) == 12
    # 未执行正文复核时也应出现在检查清单中，提醒经办人核对。
    assert next(c for c in checks if c["check_id"] == "ai_body_semantics")["status"] == "warning"
    assert "_per_file_texts" not in payload["case"]["tender_criteria"]
    assert "_full_text" not in payload["case"]["tender_criteria"]
    stored_criteria = db.cases[case_id]["tender_criteria_json"]
    assert stored_criteria["_per_file_texts"] == [["招标文件.docx", "main", "仅内部保存的招标原文"]]
    assert stored_criteria["_full_text"] == "仅内部保存的完整招标原文"
    fetched = owner_client.get(f"/standalone-audits/cases/{case_id}").json()
    assert "_per_file_texts" not in fetched["case"]["tender_criteria"]
    assert "_full_text" not in fetched["case"]["tender_criteria"]

    # Cross-owner isolation: 岳笑笑 cannot view 时华月's standalone audit
    other_client = TestClient(app, base_url="http://testserver", headers=headers)
    assert other_client.post("/auth/login", json={"username": "岳笑笑", "password": "123456"}).status_code == 200
    assert other_client.get("/standalone-audits/cases").json()["items"] == []
    assert other_client.get(f"/standalone-audits/cases/{case_id}").status_code == 404

    # Superadmin can read all standalone audits
    admin_client = TestClient(app, base_url="http://testserver", headers=headers)
    assert admin_client.post("/auth/login", json={"username": "admin", "password": "123456"}).status_code == 200
    assert len(admin_client.get("/standalone-audits/cases").json()["items"]) == 1
    assert admin_client.get(f"/standalone-audits/cases/{case_id}").status_code == 200


def test_standalone_create_filters_private_tender_criteria_but_persists_full_copy(tmp_path: Path, monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from company_bid.platform import standalone_bid_audit as sba

    store = LocalStore(tmp_path / "store")
    captured: dict[str, object] = {}
    now = datetime.now(timezone.utc)

    class _FakeResult:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._row

    class _FakeConn:
        def execute(self, sql, params=()):
            if "INSERT INTO standalone_audit_cases" in sql:
                row = {
                    "case_id": params[0],
                    "owner_user_id": params[1],
                    "title": params[2],
                    "tender_filename": params[3],
                    "tender_storage_key": params[4],
                    "tender_sha256": params[5],
                    "tender_size_bytes": params[6],
                    "tender_criteria_json": json.loads(params[7]),
                    "company_name_hint": params[8],
                    "ceiling_wan": params[9],
                    "bid_deadline_date": params[10],
                    "archived": False,
                    "created_at": now,
                    "updated_at": now,
                    "version_count": 1,
                }
                captured["case_row"] = row
                captured["case_params"] = params
                return _FakeResult(row)
            if "INSERT INTO standalone_bid_audits" in sql:
                row = {
                    "audit_id": params[0],
                    "case_id": params[1],
                    "owner_user_id": params[2],
                    "version_no": 1,
                    "uploaded_by": params[3],
                    "original_filename": params[4],
                    "source_storage_key": params[5],
                    "source_sha256": params[6],
                    "source_size_bytes": params[7],
                    "refreshed_docx_key": params[8],
                    "refreshed_docx_sha256": params[9],
                    "refreshed_docx_bytes": params[10],
                    "refreshed_pdf_key": params[11],
                    "refreshed_pdf_sha256": params[12],
                    "refreshed_pdf_bytes": params[13],
                    "wps_status": params[14],
                    "wps_error_reason": params[15],
                    "page_count": params[16],
                    "toc_entry_count": params[17],
                    "overall_status": params[18],
                    "blocker_count": params[19],
                    "warning_count": params[20],
                    "info_count": params[21],
                    "ceiling_wan": params[22],
                    "bid_deadline_date": params[23],
                    "notes": params[24],
                    "report_json": json.loads(params[25]),
                    "proof_audit_json": json.loads(params[26]),
                    "ai_review_json": None,
                    "created_at": now,
                }
                captured["audit_row"] = row
                return _FakeResult(row)
            if "SELECT username FROM users" in sql:
                return _FakeResult({"username": "tester"})
            if "SELECT * FROM standalone_audit_cases" in sql:
                return _FakeResult(captured.get("case_row"))
            if "SELECT * FROM standalone_bid_audits" in sql:
                return _FakeResult([captured.get("audit_row")])
            raise AssertionError(f"unexpected SQL: {sql}")

    conn = _FakeConn()

    class _FakeDb:
        def _transaction(self):
            @contextmanager
            def cm():
                yield conn
            return cm()

        def _actor(self, conn_, actor_id, lock=False):
            return {"user_id": actor_id, "username": "tester", "role": "member", "active": True}

        def _audit(self, conn_, *args, **kwargs):
            pass

    def _fake_core(**kwargs):
        report = {
            "overall_status": "pass",
            "counts": {"blocker": 0, "warning": 0, "info": 0},
            "checks": [],
            "findings": [],
        }
        return ("bid.docx", "docx", report, {}, {"status": "skipped"}, None, None)

    monkeypatch.setattr(sba, "_execute_bid_audit_core", _fake_core)
    criteria = {
        "project_name": "测试项目",
        "ceiling_wan": 100.0,
        "_per_file_texts": [["招标文件.docx", "main", "仅内部保存的招标原文" * 20]],
        "_full_text": "仅内部保存的完整招标原文" * 20,
        "tender_files": [],
    }
    result = sba.create_standalone_audit_case_and_run(
        _FakeDb(), store, "u1",
        bid_filename="bid.docx",
        bid_bytes=b"fake-bid-docx",
        precomputed_tender_criteria=criteria,
        run_wps=False,
        run_proof_ocr=False,
    )

    public_criteria = result["case"]["tender_criteria"]
    assert public_criteria["project_name"] == "测试项目"
    assert "_per_file_texts" not in public_criteria
    assert "_full_text" not in public_criteria
    assert not any(str(k).startswith("_") for k in public_criteria)
    # Persistence keeps the complete internal copy for later revision audits.
    persisted = captured["case_row"]["tender_criteria_json"]
    assert persisted["_per_file_texts"] == criteria["_per_file_texts"]
    assert persisted["_full_text"] == criteria["_full_text"]
    persisted_from_params = json.loads(captured["case_params"][7])
    assert persisted_from_params["_per_file_texts"] == criteria["_per_file_texts"]
    assert "_per_file_texts" in criteria  # helper must not mutate the source dict

    fetched = sba.get_standalone_audit_case(_FakeDb(), "u1", result["case"]["case_id"])
    assert "_per_file_texts" not in fetched["case"]["tender_criteria"]
    assert "_full_text" not in fetched["case"]["tender_criteria"]
    assert fetched["case"]["tender_criteria"]["project_name"] == "测试项目"


def test_dashscope_opt_in_ocr_and_no_silent_fallback(tmp_path: Path, monkeypatch):
    """Explicit COMPANY_BID_ARCHIVE_OCR_ENGINE=dashscope routes to Bailian with isolated cache; default never silently falls back."""
    import base64
    from company_bid.platform import bid_proof_auditor as bpa

    store = LocalStore(tmp_path / "store")
    tender_criteria = extract_tender_audit_criteria(_build_tender_docx(), "tender.docx", store=store, run_ocr=False)
    bid_bytes, color_map = _build_bid_docx_with_proof_images()
    doc = Document(BytesIO(bid_bytes))
    view = _extract_document_view(doc)

    # 1. With intranet_paddle (default) and no intranet URL, even when DashScope key IS configured,
    #    NEVER silently fall back to DashScope!
    monkeypatch.setenv("COMPANY_BID_DASHSCOPE_API_KEY", "sk-test-fake-key")
    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "intranet_paddle")
    monkeypatch.delenv("COMPANY_BID_INTRANET_OCR_URL", raising=False)
    ds_calls = {"count": 0}

    def _mock_ds_transport(endpoint: str, api_key: str, payload_bytes: bytes, timeout: float):
        ds_calls["count"] += 1
        body = json.loads(payload_bytes.decode("utf-8"))
        data_url = body["messages"][0]["content"][0]["image_url"]["url"]
        img_raw = base64.b64decode(data_url.split(",", 1)[1])
        with Image.open(BytesIO(img_raw)) as im:
            pixel = im.convert("RGB").getpixel((5, 5))
        # Match nearest palette color (JPEG compression may shift RGB by 1-2)
        best_color = min(color_map.keys(), key=lambda c: sum(abs(c[i] - pixel[i]) for i in range(3)))
        text = color_map[best_color]
        resp = {
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 200},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    monkeypatch.setattr(bpa, "_dashscope_default_transport", _mock_ds_transport)

    res_no_fallback = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=tender_criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
    )
    assert ds_calls["count"] == 0
    assert res_no_fallback["ocr"]["engine"] == "intranet_paddle"
    assert res_no_fallback["ocr"]["status"] == "unconfigured"

    # 2. Explicitly opt in to DashScope OCR -> recognizes all 9 images, estimates CNY, isolates cache
    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "dashscope")
    res_ds = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=tender_criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
    )
    assert ds_calls["count"] == 9
    assert res_ds["ocr"]["engine"] == "dashscope"
    assert res_ds["ocr"]["status"] == "completed"
    assert res_ds["ocr"]["recognized_count"] == 9
    assert res_ds["ocr"]["estimated_cny"] > 0
    assert res_ds["qualifications"][0]["status"] == "expired"
    assert res_ds["credit_screenshots"][0]["status"] == "stale"
    assert res_ds["performance"]["counts"]["preliminary_pass"] == 1
    assert res_ds["performance"]["counts"]["likely_unqualified"] == 1

    # Isolated cache directory exists under standalone-audit-ocr/dashscope
    assert any((tmp_path / "store" / "standalone-audit-ocr" / "dashscope").rglob("*.json"))

    # Second call hits 100% DashScope disk cache (zero external calls, ¥0)
    ds_calls["count"] = 0
    res_ds_cached = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=tender_criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
    )
    assert ds_calls["count"] == 0
    assert res_ds_cached["ocr"]["cached_count"] == 9
    assert res_ds_cached["ocr"]["estimated_cny"] == 0.0


def test_multi_file_tender_bundle_and_addendum_override(tmp_path: Path):
    """Multi-file tender package (main DOCX + addendum DOCX + attachment TXT) merges requirements and applies addendum updates."""
    from company_bid.platform.bid_proof_auditor import extract_tender_bundle_criteria

    main_bytes = _build_tender_docx()

    add_doc = Document()
    add_doc.add_paragraph("关于《某石化园区机电安装改造工程》第1号补遗答疑通知")
    add_doc.add_paragraph("一、最高投标限价调整为：1150万元。")
    add_doc.add_paragraph("二、投标截止（开标）时间延期至：2027年01月08日 09:30。")
    add_doc.add_paragraph("三、★实质性补充条款：须附本项目安全承诺书，否则否决投标。")
    add_buf = BytesIO()
    add_doc.save(add_buf)

    extra_txt = "评分细则补充：绿色施工与环保措施满分8分。".encode("utf-8")

    criteria = extract_tender_bundle_criteria(
        [
            ("某石化园区机电安装改造工程招标文件.docx", main_bytes),
            ("第1号补遗答疑.docx", add_buf.getvalue()),
            ("附件_评分补充说明.txt", extra_txt),
        ],
        store=LocalStore(tmp_path / "store"),
        run_ocr=False,
    )

    assert criteria["file_count"] == 3
    assert len(criteria["source_files"]) == 3
    assert criteria["source_files"][0]["role"] == "main"
    assert criteria["source_files"][1]["role"] == "attachment"
    # Addendum cleanly overrides ceiling & deadline
    assert criteria["ceiling_wan"] == pytest.approx(1150.0)
    assert criteria["bid_deadline"] == "2027-01-08"
    # Requirements from main + addendum + txt attachment are merged
    assert criteria["performance_requirements"]["min_amount_wan"] == pytest.approx(500.0)
    assert any("安全承诺书" in ln for ln in criteria["disqualification_excerpts"])
    assert any("绿色施工" in ln for ln in criteria["scoring_excerpts"])


def test_bucket_classification_and_date_range_expiry_fixes():
    """Verify real-world Chinese bid chapters route to exact buckets and date ranges extract right-hand expiry."""
    from company_bid.platform.bid_proof_auditor import _classify_bucket, _extract_expiry_from_text

    assert _classify_bucket("5.1证明材料", "营业执照") == "qualification"
    assert _classify_bucket("7.7资料员资质证书-谢超", "") == "personnel"
    assert _classify_bucket("6.2项目经理本单位劳动合同", "") == "personnel"
    assert _classify_bucket("6.3项目经理近年完成的同类项目", "") == "performance"
    assert _classify_bucket("8.2近年完成的同类项目情况表", "") == "performance"
    assert _classify_bucket("12.信誉要求", "信用中国") == "credit"

    is_lt, dt_id = _extract_expiry_from_text("有效期限 2022.12.12-2042.12.12")
    assert is_lt is False and dt_id == date(2042, 12, 12)

    is_lt2, dt_sp = _extract_expiry_from_text("有效期：2023年08月11日 至 2026年10月16日")
    assert is_lt2 is False and dt_sp == date(2026, 10, 16)

    is_lt3, dt_lt = _extract_expiry_from_text("营业期限：2010年05月01日至长期")
    assert is_lt3 is True and dt_lt is None


def test_deepseek_official_ocr_cache_and_cost(tmp_path: Path):
    """DeepSeek Official OCR parses `/v1/tools/ocr`, charges ¥0.0015/page, and hits isolated disk cache."""
    from company_bid.platform.bid_proof_auditor import ocr_image_bytes_deepseek

    store = LocalStore(tmp_path / "store")
    img = _make_png("safety_license", (60, 140, 210))
    calls = {"n": 0}

    def _mock_transport(endpoint: str, api_key: str, body: bytes, content_type: str, timeout: float):
        calls["n"] += 1
        assert endpoint.endswith("/v1/tools/ocr")
        assert "multipart/form-data" in content_type
        assert b"rich_layout_recognition" in body
        resp = {
            "id": "ocr-test-001",
            "object": "ocr.result",
            "created": 1760000000,
            "purpose": "rich_layout_recognition",
            "page_count": 1,
            "pages": [{"index": 0, "text": "安全生产许可证\n有效期：2023年08月11日 至 2026年10月16日", "finish_reason": "stop"}],
            "usage": {"input_tokens": 500, "output_tokens": 80, "total_tokens": 580},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    r1 = ocr_image_bytes_deepseek(img, store=store, transport=_mock_transport, label="p19.png")
    assert calls["n"] == 1
    assert r1["status"] == "ok"
    assert r1["cached"] is False
    assert r1["estimated_cny"] == pytest.approx(0.0015)
    assert "2026年10月16日" in r1["text"]
    assert any((tmp_path / "store" / "standalone-audit-ocr" / "deepseek").rglob("*.json"))

    # Second call hits disk cache (zero HTTP requests, ¥0)
    r2 = ocr_image_bytes_deepseek(img, store=store, transport=_mock_transport, label="p19.png")
    assert calls["n"] == 1
    assert r2["status"] == "ok"
    assert r2["cached"] is True
    assert r2["estimated_cny"] == 0.0


def test_standalone_parallel_llm_auditors_with_deterministic_verdicts(tmp_path: Path):
    """All 4 scoped DeepSeek LLM auditors run cleanly, preserve deterministic date/amount gates, and report RMB cost."""
    from company_bid.platform.standalone_llm_auditor import (
        enhance_proof_audit_with_llm,
        extract_tender_criteria_llm,
    )

    store = LocalStore(tmp_path / "store")
    usage = {
        "prompt_tokens": 1200,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 1200,
        "completion_tokens": 350,
    }

    def _wrap_llm(obj: dict) -> bytes:
        return json.dumps(
            {
                "id": "chatcmpl-test",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)}}],
                "usage": usage,
            },
            ensure_ascii=False,
        ).encode("utf-8")

    def _mock_http_caller(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        user_msg = body["messages"][-1]["content"]
        if "tender_bundle_text" in user_msg:
            return _wrap_llm({
                "project_name": "酒泉分公司2026年管道阴极保护测试项目",
                "tender_code": "JQ-2026-003",
                "ceiling_wan": 12.0,
                "bid_deadline": "2026-06-28",
                "announcement_date": "2026-06-15",
                "perf_has_requirement": True,
                "perf_since_date": "2023-01-01",
                "perf_since_expr": "2023年1月1日以来",
                "perf_min_amount_wan": 10.0,
                "perf_min_count": 1,
                "perf_required_proofs": ["contract", "invoice"],
                "perf_scope_summary": "长输管道阴极保护检测与防腐层检测服务",
                "perf_scope_keywords": ["阴极保护", "防腐层检测"],
                "credit_required_sites": ["信用中国", "国家企业信用信息公示系统"],
                "personnel_required_roles": ["项目经理", "安全员"],
                "personnel_social_security_months": 3,
                "qualification_keywords": ["营业执照", "安全生产许可证"],
            })
        if "tender_qualification_requirements" in user_msg:
            return _wrap_llm({
                "qualifications": [
                    {
                        "doc_label": "安全生产许可证",
                        "valid_from": "2023-08-11",
                        "valid_through": "2026-10-16",
                        "is_long_term": False,
                        "location": "第 19 页（5.1证明材料）",
                        "quote": "有效期：2023年08月11日 至 2026年10月16日",
                    }
                ],
                "credit_screenshots": [
                    {
                        "site": "国家企业信用信息公示系统",
                        "query_date": "2026-06-22",
                        "has_abnormal_record": False,
                        "location": "第 298 页（12.信誉要求）",
                        "quote": "查询日期 2026-06-22 无经营异常名录",
                    },
                    {
                        "site": "信用中国",
                        "query_date": "2026-06-22",
                        "has_abnormal_record": False,
                        "location": "第 299 页（12.信誉要求）",
                        "quote": "信用中国查询时间 2026-06-22 无失信记录",
                    },
                ],
                "missing_required_qualifications": [],
                "extra_risks": [],
            })
        if "personnel_ocr_pages" in user_msg:
            return _wrap_llm({
                "personnel": [
                    {
                        "role": "项目经理",
                        "name": "郑亮",
                        "location": "第 26 页",
                        "matched_certs": [
                            {
                                "cert_name": "二级建造师",
                                "valid_through": "2028-05-01",
                                "is_long_term": False,
                                "location": "第 27 页",
                                "quote": "有效期至2028年05月01日",
                            }
                        ],
                        "social_security_months": ["2026-03", "2026-04", "2026-05"],
                        "social_security_locations": ["第 55 页"],
                        "has_labor_contract": True,
                        "labor_contract_employee_name": "邹广",
                        "labor_contract_location": "第 59 页",
                        "id_card_expiry": "2042-12-12",
                        "id_card_location": "第 26 页",
                        "anomalies": [],
                    }
                ],
                "global_anomalies": [],
            })
        return _wrap_llm({
            "items": [
                {
                    "title": "长春分公司站内阴极保护及防腐层检测",
                    "client": "国家管网长春分公司",
                    "owner_role": "project_manager",
                    "source_mode": "table_and_ocr",
                    "claimed_amount_wan": 56.8,
                    "ocr_amount_wan": 56.8,
                    "claimed_date": "2024-06-15",
                    "ocr_date": "2024-06-15",
                    "proof_types": ["contract", "invoice"],
                    "scope_relevance": "high",
                    "relevance_reason": "同属长输油气管道阴极保护与防腐层检测服务",
                    "amount_discrepancy_note": "第30页合同大写伍拾陆万陆仟捌佰元（56.68万）与小写568,000.00元存在1200元差异",
                    "locations": ["第 29 页", "第 30 页"],
                    "evidence_quote": "合同金额：人民币568,000.00元",
                }
            ],
            "count_assessment_note": "已提供1项高相关类似业绩。",
        })

    # 1) Module 1: Tender criteria extraction
    base_criteria = {"source_files": [{"filename": "招标文件.pdf", "role": "main"}], "performance_requirements": {}}
    criteria = extract_tender_criteria_llm(
        "酒泉分公司2026年管道阴极保护测试项目 招标编号 JQ-2026-003 响应文件递交截止时间：2026年6月28日",
        base_criteria,
        store=store,
        http_caller=_mock_http_caller,
    )
    assert criteria["bid_deadline"] == "2026-06-28"
    assert criteria["announcement_date"] == "2026-06-15"
    assert criteria["ceiling_wan"] == pytest.approx(12.0)
    assert criteria["llm_extraction"]["status"] == "completed"
    assert criteria["llm_extraction"]["cost_cny"] > 0

    # 2) Modules 2, 3, 4 in parallel
    ocr_pages = [
        {"page_no": 19, "location": "第 19 页", "chapter": "5.1证明材料", "bucket": "qualification", "doc_kind": "qualification", "redacted_text": "安全生产许可证 2023.08.11-2026.10.16"},
        {"page_no": 298, "location": "第 298 页", "chapter": "12.信誉要求", "bucket": "credit", "doc_kind": "credit", "redacted_text": "国家企业信用信息公示系统 2026-06-22"},
        {"page_no": 59, "location": "第 59 页", "chapter": "6.2劳动合同", "bucket": "personnel", "doc_kind": "labor_contract", "redacted_text": "劳动合同 乙方 邹广"},
        {"page_no": 29, "location": "第 29 页", "chapter": "6.3项目经理业绩", "bucket": "performance", "doc_kind": "contract", "redacted_text": "长春分公司站内阴极保护合同 568,000元"},
    ]
    base_proof = {
        "schema_version": "standalone_proof_audit.v1",
        "reference_date": "2026-06-28",
        "ocr": {"status": "completed", "engine": "deepseek", "recognized_count": 4},
        "performance": {"counts": {"total": 0, "preliminary_pass": 0, "needs_review": 0, "likely_unqualified": 0}, "items": []},
        "qualifications": [],
        "credit_screenshots": [],
        "personnel": [],
        "findings": [],
    }
    enhanced = enhance_proof_audit_with_llm(
        base_proof,
        ocr_pages,
        None,
        criteria,
        date(2026, 6, 28),
        date(2026, 6, 15),
        store=store,
        http_caller=_mock_http_caller,
    )
    assert enhanced["llm_audit"]["status"] == "completed"
    assert enhanced["llm_audit"]["modules_ok"] == 3
    assert enhanced["llm_audit"]["total_cost_cny"] > 0

    # Safety license (2026-10-16) is VALID relative to bid_deadline (2026-06-28)!
    assert enhanced["qualifications"][0]["status"] == "pass"
    # Credit screenshots cover both required sites and are fresh!
    assert len(enhanced["credit_screenshots"]) == 2
    assert all(c["status"] == "pass" for c in enhanced["credit_screenshots"])
    # Labor contract name mismatch (`郑亮` vs `邹广`) deterministically caught as blocker!
    assert any("郑亮" in f["title"] and "邹广" in f["title"] and f["severity"] == "blocker" for f in enhanced["findings"])
    # Performance uppercase/lowercase discrepancy surfaced cleanly as warning (not false unqualified)!
    assert enhanced["performance"]["counts"]["total"] == 1
    assert enhanced["performance"]["items"][0]["verdict"] == "needs_review"
    assert any("56.68万" in f["detail"] for f in enhanced["findings"])


def test_standalone_audit_progress_tracker_and_owner_isolation():
    """Live progress tracker reports granular OCR & LLM milestones and enforces strict owner isolation."""
    from company_bid.platform.standalone_audit_progress import (
        StandaloneAuditProgress,
        get_standalone_audit_progress,
    )

    pid = "aud_testprogress123456"
    prog = StandaloneAuditProgress("user_a", pid, has_tender=True, run_ocr=True, ocr_engine_label="DeepSeek 官方 OCR")
    prog.start_step("tender", label="正在读取招标文件…", percent=8)
    prog.finish_step("tender", detail="3 份文件", percent=16)
    prog.update_ocr_progress(done=98, total=196, cached=10, estimated_cny=0.132, engine_label="DeepSeek 官方 OCR")

    snap = get_standalone_audit_progress("user_a", pid)
    assert snap is not None
    assert snap["ocr_done"] == 98 and snap["ocr_total"] == 196
    assert 40 <= snap["percent"] <= 60
    assert "98 / 196" in snap["label"]

    # Another user must NOT see user_a's live progress
    assert get_standalone_audit_progress("user_b", pid) is None

    prog.update_llm_module("qual_and_credit", "running")
    prog.update_llm_module("personnel", "done", "已核 7 人")
    prog.update_llm_module("performance", "done", "已归组 10 项")
    prog.update_llm_module("body_semantics", "done", "检出 0 项串标")
    snap2 = get_standalone_audit_progress("user_a", pid)
    assert snap2 is not None
    assert snap2["llm_modules"]["personnel"] == "done"
    assert snap2["llm_modules"]["body_semantics"] == "done"
    assert snap2["percent"] >= 88

    prog.complete("0 红线 2 预警")
    snap3 = get_standalone_audit_progress("user_a", pid)
    assert snap3 is not None and snap3["percent"] == 100 and snap3["status"] == "completed"


def test_clean_ocr_markup_strips_deepseek_grounding_and_html_tables():
    """DeepSeek OCR full-width `<｜ref｜>`/`<｜box｜>` tags and HTML tables convert to clean plain text."""
    from company_bid.platform.bid_proof_auditor import clean_ocr_markup

    raw = (
        "<｜ref｜>table<｜/ref｜><｜box｜>[[123,81,872,140]]<｜/box｜> "
        "<table><tr><td>姓名</td><td>职务</td></tr><tr><td>谢超</td><td>资料员</td></tr></table>\n"
        "<｜ref｜>title<｜/ref｜><｜box｜>[[310,221,701,256]]<｜/box｜> 山东省中级职称证书\n"
        "<|ref|>text<|/ref|><|box|>[[10,20,30,40]]<|/box|> 有效期至：2028年05月01日"
    )
    cleaned = clean_ocr_markup(raw)
    assert "<｜ref｜>" not in cleaned
    assert "<｜box｜>" not in cleaned
    assert "<|ref|>" not in cleaned
    assert "<table>" not in cleaned
    assert "<td>" not in cleaned
    assert "姓名 | 职务" in cleaned
    assert "谢超 | 资料员" in cleaned
    assert "山东省中级职称证书" in cleaned
    assert "有效期至：2028年05月01日" in cleaned


def test_deepseek_ocr_embedded_image_crop_rescue_and_cache(tmp_path: Path):
    """When rich_layout_recognition skips an embedded certificate as `<｜ref｜>image<｜/ref｜>`, auto-crop + text_recognition rescues it."""
    from company_bid.platform.bid_proof_auditor import ocr_image_bytes_deepseek

    store = LocalStore(tmp_path / "store")
    img = _make_png("cert_page", (230, 230, 230))
    seen_purposes: list[str] = []

    def _mock_transport(endpoint: str, api_key: str, body: bytes, content_type: str, timeout: float):
        if b"rich_layout_recognition" in body:
            seen_purposes.append("rich_layout_recognition")
            txt = (
                "<｜ref｜>header<｜/ref｜><｜box｜>[[116,83,363,101]]<｜/box｜> 中国腐蚀控制设计资格证书\n"
                "<｜ref｜>image<｜/ref｜><｜box｜>[[108,131,883,785]]<｜/box｜>\n"
            )
        else:
            seen_purposes.append("text_recognition")
            txt = "中国腐蚀控制技术协会 腐蚀控制资格证书 等级：壹级 有效期至2028年12月31日"
        return 200, json.dumps(
            {"id": "ocr-1", "object": "ocr.result", "page_count": 1, "pages": [{"index": 0, "text": txt, "finish_reason": "stop"}]},
            ensure_ascii=False,
        ).encode("utf-8")

    r1 = ocr_image_bytes_deepseek(img, store=store, transport=_mock_transport, label="p20.png")
    assert seen_purposes == ["rich_layout_recognition", "text_recognition"]
    assert "中国腐蚀控制设计资格证书" in r1["text"]
    assert "等级：壹级" in r1["text"]
    assert r1["estimated_cny"] == pytest.approx(0.003)

    # Second call hits BOTH layout cache and cropped text_recognition cache -> 0 HTTP calls, ¥0
    seen_purposes.clear()
    r2 = ocr_image_bytes_deepseek(img, store=store, transport=_mock_transport, label="p20.png")
    assert seen_purposes == []
    assert r2["cached"] is True
    assert r2["estimated_cny"] == 0.0
    assert "等级：壹级" in r2["text"]


def test_personnel_calibration_handwriting_any_in_window_id_gating_and_body_semantics(tmp_path: Path):
    """Verify handwriting OCR softening, any_in_window SS mode, ID-card gating, dedup, signature date fallback, and Module 5 body semantics."""
    from company_bid.platform.standalone_bid_audit import _infer_bid_signature_reference_date
    from company_bid.platform.standalone_llm_auditor import (
        audit_body_semantics_llm,
        audit_personnel_llm,
    )

    store = LocalStore(tmp_path / "store")
    usage = {
        "prompt_tokens": 900,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 900,
        "completion_tokens": 260,
    }

    def _wrap(obj: dict) -> bytes:
        return json.dumps(
            {
                "id": "chatcmpl-cal",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)}}],
                "usage": usage,
            },
            ensure_ascii=False,
        ).encode("utf-8")

    def _mock_pers_caller(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        return _wrap({
            "personnel": [
                {
                    "role": "项目经理",
                    "name": "郑亮",
                    "location": "第 59 页",
                    "matched_certs": [],
                    "social_security_months": ["2026-05"],
                    "social_security_locations": ["第 62 页"],
                    "has_labor_contract": True,
                    "labor_contract_employee_name": "郑南/郑岗",
                    "labor_contract_location": "第 59 页",
                    "anomalies": [
                        {
                            "severity": "blocker",
                            "title": "劳动合同乙方姓名与拟任项目经理不一致",
                            "location": "第 59 页",
                            "detail": "第59页手写签名为郑南",
                            "snippet": "",
                            "suggestion": "目视核对",
                        },
                        {
                            "severity": "warning",
                            "title": "未见郑亮身份证扫描件",
                            "location": "第 59 页",
                            "detail": "未见身份证",
                            "snippet": "",
                            "suggestion": "",
                        },
                    ],
                }
            ],
            "global_anomalies": [
                {
                    "severity": "blocker",
                    "title": "多份拟任人员劳动合同乙方姓名不一致",
                    "location": "第 59 页",
                    "detail": "汇总重复",
                    "snippet": "",
                    "suggestion": "",
                }
            ],
        })

    criteria = {
        "personnel_requirements": {
            "social_security_months": 6,
            "social_security_mode": "any_in_window",
            "requires_id_card": False,
            "excerpts": ["提供投标截止日前近6个月内任意一个月本单位缴纳社保的证明材料"],
        }
    }
    pers_items, pers_findings, _ = audit_personnel_llm(
        None,
        [{"page_no": 59, "location": "第 59 页", "chapter": "6.2劳动合同", "bucket": "personnel", "doc_kind": "labor_contract", "redacted_text": "劳动合同 郑南"}],
        criteria,
        date(2026, 6, 26),
        store=store,
        http_caller=_mock_pers_caller,
    )
    # 1) any_in_window: 2026-05 is inside 6 months of 2026-06-26 -> NO social security shortage warning!
    assert not any("社保证明" in f["title"] for f in pers_findings)
    # 2) requires_id_card=False -> ID card warning filtered out!
    assert not any("身份证" in f["title"] for f in pers_findings)
    # 3) Cursive OCR variant (`郑亮` vs `郑南`) softened to single warning (not blocker, not duplicated 3x!)
    assert len(pers_findings) == 1
    assert pers_findings[0]["severity"] == "warning"

    # 4) Signature date inference + Module 5 body semantics with zero pricing leak
    doc = Document()
    doc.add_heading("一、投标函", level=1)
    doc.add_paragraph("致：国家管网甘肃分公司。本工程为酒泉分公司2026年管道阴极保护项目。")
    doc.add_paragraph("投标总报价：人民币（大写）壹拾万捌仟玖佰肆拾伍元整（￥108,945.00元）。")
    doc.add_paragraph("响应人（盖章）：青岛雅合科技发展有限公司")
    doc.add_paragraph("日期：2026年06月26日")
    doc.add_heading("二、技术服务方案", level=1)
    doc.add_paragraph("本项目位于黑龙江省大庆市，负责长输天然气管道检测维护服务，配备完善组织机构与应急预案。")
    view = _extract_document_view(doc)
    assert _infer_bid_signature_reference_date(view) == date(2026, 6, 26)

    def _mock_body_caller(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        sent_str = json.dumps(body, ensure_ascii=False)
        # Mandatory zero-leak check: current bid price MUST NOT appear in outbound payload!
        assert "108,945" not in sent_str and "108945" not in sent_str and "壹拾万捌仟" not in sent_str
        return _wrap({
            "findings": [
                {
                    "dimension": "cross_project_contamination",
                    "severity": "blocker",
                    "title": "技术方案出现旧项目地点（黑龙江省大庆市）",
                    "location": "二、技术服务方案 · P7",
                    "snippet": "本项目位于黑龙江省大庆市",
                    "detail": "本项目为甘肃酒泉项目，正文疑似遗留旧标书地点信息。",
                    "suggestion": "修改为甘肃酒泉实际项目地点。",
                }
            ],
            "checked_summary": "检出 1 处跨项目地点串标。",
        })

    body_findings, body_meta = audit_body_semantics_llm(
        view,
        "docx",
        {"project_name": "酒泉分公司2026年管道阴保项目", "reference_digest": "项目地点：甘肃酒泉"},
        project_name="酒泉分公司2026年管道阴保项目",
        company_name="青岛雅合科技发展有限公司",
        pricing_meta={"canonical_total_yuan": "108945.00", "canonical_total_wan": 10.8945},
        store=store,
        http_caller=_mock_body_caller,
    )
    assert body_meta["status"] == "completed"
    assert len(body_findings) == 1
    assert body_findings[0]["check_id"] == "ai_body_semantics"
    assert body_findings[0]["severity"] == "blocker"
    assert body_findings[0]["title"].startswith("【跨项目串标】")


def test_ocr_repetition_loop_sanitizer_and_head_tail_preservation_and_native_pdf_xobject(tmp_path: Path):
    """Regression test for: (1) OCR runaway repetition loops, (2) head+tail SS footnote preservation, (3) native HD PDF /XObject extraction."""
    from company_bid.platform.bid_proof_auditor import (
        _sanitize_ocr_repetitions,
        clean_ocr_markup,
        extract_bid_proof_candidates,
    )
    from company_bid.platform.standalone_llm_auditor import _head_tail_trim, audit_personnel_llm

    # 1. Single-line & alternating repetition loop collapse (e.g. DeepSeek OCR looping `互动交流` / `$\surd$`)
    loop_raw = (
        "国家企业信用信息公示系统\n"
        + ("互动交流\n" * 120)
        + "查询时间：2026-06-25\n"
        + ("首页\n联系我们\n" * 30)
        + ("$\\surd$ " * 40)
    )
    cleaned, had_loop = _sanitize_ocr_repetitions(loop_raw)
    assert had_loop is True
    assert cleaned.count("互动交流") == 1
    assert cleaned.count("联系我们") == 1
    assert "查询时间：2026-06-25" in cleaned
    assert len(cleaned) < 200
    # clean_ocr_markup automatically invokes repetition sanitization too
    assert clean_ocr_markup("<｜ref｜>text<｜/ref｜>" + ("信用中国\n" * 60)).count("信用中国") == 1

    # Real multi-row social security table (distinct months) MUST NOT be collapsed!
    ss_rows = "\n".join(f"2025{m:02d} | 6210000246296 | 企业养老 | 4600 | 736 | 安宁区" for m in range(1, 13))
    ss_full = (
        "甘肃省社会保险个人参保证明\n参保人姓名：吴宗祥\n"
        + ss_rows
        + "\n202601 | 6210000246296 | 企业养老 | 4610 | 737.6 | 安宁区"
        + "\n202605 | 6210000246296 | 企业养老 | 4610 | 737.6 | 安宁区"
        + "\n说明:1.表中“单位编号”对应的单位名称为:6210000246296:青岛雅合科技发展有限公司甘肃分公司（参保）\n"
        + "打印时间2026-06-03 11:50:40"
    )
    ss_clean, ss_loop = _sanitize_ocr_repetitions(ss_full)
    assert ss_loop is False
    assert "202605" in ss_clean and "青岛雅合科技发展有限公司甘肃分公司" in ss_clean

    # 2. _head_tail_trim preserves BOTH top name/header AND bottom recent months + branch footnote!
    trimmed = _head_tail_trim(ss_full, 420)
    assert "吴宗祥" in trimmed
    assert "202605" in trimmed
    assert "青岛雅合科技发展有限公司甘肃分公司" in trimmed
    assert "中间行已折叠" in trimmed

    # And audit_personnel_llm passes full SS text + bidder_company_name + softens handwritten 2016/2026 date blockers
    store = LocalStore(tmp_path / "store")
    captured_payload: dict = {}

    def _mock_pers(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        captured_payload["body"] = json.dumps(body, ensure_ascii=False)
        return json.dumps(
            {
                "id": "chat-p93",
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({
                            "personnel": [{
                                "role": "安全员",
                                "name": "吴宗祥",
                                "location": "第 93 页",
                                "matched_certs": [],
                                "social_security_months": ["2026-01", "2026-05"],
                                "social_security_locations": ["第 93 页"],
                                "has_labor_contract": True,
                                "anomalies": [{
                                    "severity": "blocker",
                                    "title": "劳动合同签署日期疑为手写2016（正文生效期2026）",
                                    "location": "第 91 页",
                                    "detail": "合同正文生效日2026年，手写签署日期识别为2016年",
                                    "snippet": "",
                                    "suggestion": "请目视复核原图",
                                }],
                            }],
                            "global_anomalies": [],
                        }, ensure_ascii=False),
                    },
                }],
                "usage": {"prompt_tokens": 800, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 800, "completion_tokens": 200},
            },
            ensure_ascii=False,
        ).encode("utf-8")

    _, p_findings, _ = audit_personnel_llm(
        None,
        [{"page_no": 93, "location": "第 93 页", "chapter": "7.5安全员", "bucket": "personnel", "doc_kind": "social_security", "redacted_text": ss_full}],
        {"personnel_requirements": {"social_security_months": 6, "social_security_mode": "any_in_window"}},
        date(2026, 6, 26),
        bidder_company_name="青岛雅合科技发展有限公司",
        store=store,
        http_caller=_mock_pers,
    )
    assert "青岛雅合科技发展有限公司甘肃分公司" in captured_payload["body"]
    assert "202605" in captured_payload["body"]
    assert "bidder_company_name" in captured_payload["body"]
    # Handwritten 2016 vs 2026 date anomaly deterministically softened to warning
    assert len(p_findings) == 1
    assert p_findings[0]["severity"] == "warning"

    # 3. Native PDF /XObject extraction preserves full 1920x1080 resolution on multi-screenshot PDF pages
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas as rl_canvas

    shot1 = Image.new("RGB", (1920, 1080), (245, 245, 245))
    shot1.putpixel((10, 10), (10, 20, 30))
    shot2 = Image.new("RGB", (1920, 1080), (235, 240, 248))
    shot2.putpixel((20, 20), (40, 50, 60))
    b1, b2 = BytesIO(), BytesIO()
    shot1.save(b1, format="JPEG", quality=90)
    shot2.save(b2, format="JPEG", quality=90)
    b1.seek(0)
    b2.seek(0)

    pdf_buf = BytesIO()
    c = rl_canvas.Canvas(pdf_buf, pagesize=A4)
    c.drawImage(ImageReader(b1), 36, 430, width=520, height=292)
    c.drawImage(ImageReader(b2), 36, 100, width=520, height=292)
    c.showPage()
    c.save()

    cands, stats = extract_bid_proof_candidates(pdf_buf.getvalue(), "pdf")
    assert len(cands) == 2
    assert stats.get("native_xobject_images") == 2
    assert all((cand.width, cand.height) == (1920, 1080) for cand in cands)
    assert len({cand.order_index for cand in cands}) == 2
    assert cands[0].candidate_id == "pdf_p001_i1"
    assert cands[1].candidate_id == "pdf_p001_i2"


def test_deepseek_multimodal_vision_engine_caching_red_seal_and_pricing_chapter_guard(tmp_path: Path):
    """Verify deepseek-flash native multimodal vision uses thinking=disabled + detail=high, caches by SHA-256, parses red seals, and skips current-bid pricing chapters."""
    from company_bid.platform.bid_proof_auditor import (
        extract_bid_proof_candidates,
        ocr_image_bytes_deepseek_vision,
    )

    store = LocalStore(tmp_path / "store")
    img = _make_png("vision_p302", (240, 244, 250))
    seen_calls: list[dict] = []

    def _mock_vision_transport(endpoint: str, api_key: str, payload: bytes, timeout: float):
        body = json.loads(payload.decode("utf-8"))
        seen_calls.append(body)
        assert body["model"] == "deepseek-flash"
        assert body["thinking"] == {"type": "disabled"}
        blocks = body["messages"][0]["content"]
        assert blocks[0]["image_url"]["detail"] == "high"
        assert blocks[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        return 200, json.dumps(
            {
                "id": "chat-vis-1",
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": (
                            "甘肃省社会保险个人参保证明\n"
                            "参保人姓名：吴宗祥\n"
                            "| 202605 | 621000246296 | 企业养老 | 安宁区 |\n"
                            "说明:621000246296:青岛雅合科技发展有限公司甘肃分公司（参保）\n"
                            "有无红色公章或手写签名：有红色公章（兰州市安宁区社会保险事业服务中心业务专用章），无手写签名。"
                        ),
                    },
                }],
                "usage": {
                    "prompt_tokens": 1070,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 1070,
                    "completion_tokens": 180,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

    r1 = ocr_image_bytes_deepseek_vision(img, store=store, transport=_mock_vision_transport, label="p93.png")
    assert r1["status"] == "ok"
    assert r1["cached"] is False
    assert r1["has_red_seal"] is True
    assert r1["estimated_cny"] > 0
    assert "青岛雅合科技发展有限公司甘肃分公司" in r1["text"]
    assert len(seen_calls) == 1

    # Second call hits SHA-256 disk cache -> 0 HTTP requests, ¥0
    r2 = ocr_image_bytes_deepseek_vision(img, store=store, transport=_mock_vision_transport, label="p93.png")
    assert r2["cached"] is True
    assert r2["estimated_cny"] == 0.0
    assert r2["has_red_seal"] is True
    assert len(seen_calls) == 1

    # Pricing chapter images in DOCX are strictly excluded from proof extraction so bid prices never leave local machine
    doc = Document()
    doc.add_heading("二、分项报价明细表", level=1)
    p_price = doc.add_paragraph()
    p_price.add_run().add_picture(BytesIO(_make_png("pricing_shot", (220, 220, 220))))
    doc.add_heading("三、企业资格证明材料", level=1)
    p_qual = doc.add_paragraph()
    p_qual.add_run().add_picture(BytesIO(_make_png("license_shot", (210, 230, 210))))
    buf = BytesIO()
    doc.save(buf)

    cands, _ = extract_bid_proof_candidates(buf.getvalue(), "docx")
    assert len(cands) == 1
    assert "资格证明" in cands[0].chapter


def test_audit_vision_engine_decoupled_from_archive_intranet_ocr(monkeypatch):
    """Archive/legacy OCR can stay on intranet_paddle while Standalone Bid Audit keeps DeepSeek multimodal vision."""
    from company_bid.platform.dashscope_ocr import (
        configured_archive_ocr_engine,
        configured_audit_vision_engine,
    )

    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "intranet_paddle")
    monkeypatch.setenv("COMPANY_BID_AUDIT_VISION_ENGINE", "deepseek")
    assert configured_archive_ocr_engine() == "intranet_paddle"
    assert configured_audit_vision_engine() == "deepseek"

    # When COMPANY_BID_AUDIT_VISION_ENGINE is unset, falls back cleanly to archive engine
    monkeypatch.delenv("COMPANY_BID_AUDIT_VISION_ENGINE", raising=False)
    assert configured_audit_vision_engine() == "intranet_paddle"


@pytest.fixture
def scoped_calls(tmp_path, monkeypatch):
    """Exercise the actual module contracts and payloads without network or a spend ledger."""
    from company_bid.platform import standalone_llm_auditor as llm

    replies, payloads = {}, {}

    def capture(*, operation, payload, schema, **kwargs):
        payloads[operation] = payload
        return schema.model_validate(replies.get(operation, {})), {
            "model": "fixture", "status": "completed", "duration_ms": 0, "cost_cny": 0.0,
        }

    monkeypatch.setattr(llm, "_call_scoped_deepseek", capture)
    return llm, replies, payloads, {"store": LocalStore(tmp_path / "calls"), "http_caller": lambda *args: pytest.fail()}


@pytest.mark.parametrize("mode, expected", [("any", "any"), ("all", "all"), ("unspecified", "any")])
def test_extraction_proof_mode_and_explicit_technical_scope(scoped_calls, mode, expected):
    llm, replies, _, options = scoped_calls
    clause = "可提供合同主要页或中标通知书。"
    replies["tender_criteria"] = {
        "perf_proof_match_mode": mode,
        "perf_required_proofs": ["contract", "award_notice"],
        "perf_excerpts": [clause],
        "tech_has_product_param_requirements": False,
    }
    base = {"technical_spec_requirements": {"has_product_param_requirements": True, "key_params": ["泛泛提及设备"]}}
    got = llm.extract_tender_criteria_llm(clause, base, **options)
    assert got["performance_requirements"]["proof_match_mode"] == expected
    assert got["technical_spec_requirements"] == {"has_product_param_requirements": False, "key_params": []}
    assert base["technical_spec_requirements"]["has_product_param_requirements"] is True
    replies["tender_criteria"].update(tech_has_product_param_requirements=True, tech_key_params=["防护等级 IP65"])
    got = llm.extract_tender_criteria_llm("防护等级 IP65", {}, **options)
    assert got["technical_spec_requirements"] == {"has_product_param_requirements": True, "key_params": ["防护等级 IP65"]}


@pytest.mark.parametrize("mode, proofs, status, missing", [
    ("any", ["contract"], "pass", []),
    ("any", ["award_notice"], "pass", []),
    ("any", ["invoice"], "warning", ["contract", "award_notice"]),
    ("all", ["contract"], "warning", ["award_notice"]),
    ("all", ["contract", "award_notice"], "pass", []),
])
def test_llm_performance_alternatives_and_vat_dont_cancel_real_gates(scoped_calls, mode, proofs, status, missing):
    llm, replies, _, options = scoped_calls
    req = {"required_proofs": ["contract", "award_notice"], "proof_match_mode": mode}
    replies["performance"] = {"items": [
        {"title": "甲", "proof_types": proofs},
        {"title": "乙", "proof_types": req["required_proofs"], "claimed_amount_wan": 15, "ocr_amount_wan": 15.9},
        {"title": "丙", "proof_types": req["required_proofs"], "claimed_amount_wan": 15, "ocr_amount_wan": 23},
    ]}
    args = (None, [{"bucket": "performance", "redacted_text": "合同"}],
            {"performance_requirements": req}, date(2026, 4, 1))
    items, counts, findings, _ = llm.audit_performance_llm(*args, **options)
    assert items[0]["proof_bundle_status"] == status and items[0]["missing_proofs"] == missing
    assert items[0]["verdict"] == ("needs_review" if missing else "preliminary_pass")
    assert items[1]["table_match_status"] == "warning" and not items[1]["fail_reasons"]
    assert any(f["severity"] == "warning" and "6%" in f["detail"] for f in findings)
    assert items[2]["table_match_status"] == "fail" and counts["likely_unqualified"] == 1
    req["min_amount_wan"] = 16
    items, _, findings, _ = llm.audit_performance_llm(*args, **options)
    assert items[1]["amount_status"] == "fail"
    assert {f["severity"] for f in findings if "乙" in f["title"]} == {"warning", "blocker"}


def test_qualifications_audit_report_substance_and_credit_alias(scoped_calls):
    llm, replies, _, options = scoped_calls
    audit = dict(doc_category="financial_audit", audit_year=2025, has_three_statements=True,
                 has_cpa_seal_or_sign=True, is_insolvent=False, net_assets_summary="年末权益为正")
    replies["qual_and_credit"] = {
        "qualifications": [
            {"doc_label": "营业执照"}, {"doc_label": "开户许可证"}, {"doc_label": "基本存款账户信息"},
            {"doc_label": "长期许可", "doc_category": "license_no_expiry"},
            {"doc_label": "营业执照", "doc_category": "license_no_expiry", "valid_through": "2025-11-01"},
            {"doc_label": "审计 A", **audit},
            {"doc_label": "审计 B", **audit, "is_insolvent": True, "net_assets_summary": "权益为负"},
            {"doc_label": "审计 C", **audit, "has_three_statements": False},
            {"doc_label": "审计 D", **audit, "has_cpa_seal_or_sign": False},
        ],
        "credit_screenshots": [{"site": "中国裁判文书网", "query_date": "2026-03-30"}],
    }
    items, shots, findings, _ = llm.audit_qual_and_credit_llm(
        [{"bucket": "qualification", "redacted_text": "证明"}],
        {"credit_requirements": {"required_sites": ["裁判文书网", "wenshu.court.gov.cn"]}},
        date(2026, 4, 1), None, **options,
    )
    assert all(q["status"] == "pass" and "无固定有效期" in q["note"] for q in items[:4])
    assert items[4]["status"] == "expired"
    assert items[5]["status"] == "pass" and all(k in items[5]["note"] for k in ("2025", "年末权益为正", "三表齐全"))
    assert items[6]["is_insolvent"] and any("资不抵债" in f["title"] and f["severity"] == "blocker" for f in findings)
    assert [q["status"] for q in items[7:]] == ["warning", "warning"]
    assert shots[0]["status"] == "pass" and len(findings) == 4


def test_stable_pseudonyms_on_body_and_markdown_scans(scoped_calls):
    llm, replies, payloads, options = scoped_calls
    account, phone, id_card = "6212345678901234567", "13800001234", "11010119900101001X"
    scan = f"| 账号 | {account} | {phone} | {id_card} |"
    doc = Document()
    doc.add_paragraph("本项目投标文件的基本信息表。" * 15)
    doc.add_paragraph(f"投标总价：123456.78元，联系电话 {phone}，身份证 {id_card}")
    row = doc.add_table(rows=1, cols=3).rows[0]
    row.cells[0].text = "账号"
    row.cells[1].merge(row.cells[2]).text = account
    page_map = {"total_pages": 4, "sections": [{"heading": "基本信息", "pdf_page": 3}]}
    replies["body_semantics"] = {"findings": [
        {"dimension": "form_and_fact_consistency", "title": "索引页码", "location": "初审表", "detail": "页码错位"},
        {"dimension": "technical_param_compliance", "severity": "blocker",
         "title": "无图推断", "location": "技术方案", "detail": "应忽略"},
    ]}
    findings, meta = llm.audit_body_semantics_llm(
        _extract_document_view(doc), "docx", {}, pdf_page_map=page_map,
        company_proof_pages=[{"bucket": "qualification", "redacted_text": scan, "raw_text": account}],
        pricing_meta={"totals_found": [{"yuan": 123456.78}]}, **options,
    )
    body = payloads["body_semantics"]
    wire = json.dumps(body, ensure_ascii=False)
    # Current bid pricing must remain strictly redacted, while non-pricing entity/ID fields pass through intact.
    assert "123456.78" not in wire
    assert "[已脱敏-报价金额]" in wire
    for kept in (account, phone, id_card):
        assert kept in str(body["final_bid_body"]) and kept in str(body["company_proof_pages"])
    assert body["pdf_page_map"] == page_map and meta["physical_sections_sent"] == 1
    assert len(findings) == 1 and findings[0]["title"].startswith("【填报与表证核验】")


@pytest.mark.parametrize("field", ["final_bid_body", "company_proof_pages", "pdf_page_map", "technical_spec_ocr_pages"])
def test_standalone_leak_gate_covers_all_bid_derived_fields(field):
    from company_bid.platform.final_bid_ai_review import FinalBidAiReviewError, verify_no_bid_pricing_leaked

    with pytest.raises(FinalBidAiReviewError):
        verify_no_bid_pricing_leaked({field: [{"text": "残留 546722.35"}]}, {"totals_found": [{"yuan": 546722.35}]})
    with pytest.raises(FinalBidAiReviewError):
        verify_no_bid_pricing_leaked({field: [{"text": "残留 546722.35"}]}, {"canonical_total_yuan": 546722.35})


def test_unread_scan_and_table_only_cert_cannot_be_overwritten(scoped_calls):
    llm, replies, payloads, options = scoped_calls
    months = [f"{y}-{m:02d}" for y in (2024, 2025) for m in range(1, 13)]
    replies["personnel"] = {"personnel": [{
        "role": "经理", "name": "周某", "matched_certs": [
            {"cert_name": "职称证", "source_id": "unread", "location": "图2", "valid_through": "2020-01-01"},
            {"cert_name": "注册证", "location": "人员汇总表"},
            {"cert_name": "培训证", "source_id": "read", "location": "图1"},
        ], "social_security_months": months,
    }]}
    pages = [{"candidate_id": "read", "bucket": "personnel", "redacted_text": "培训证", "location": "图1"}]
    failed = [{"bucket": "personnel", "candidate_id": "unread", "location": "图2"}]
    old = {"check_id": "proof_personnel_consistency", "title": "被替换的推断", "severity": "blocker"}
    base = {"findings": [old, *llm._ocr_failure_findings(failed)]}
    result = llm.enhance_proof_audit_with_llm(
        base, pages, None, {}, date(2026, 1, 1), None, ocr_failed_items=failed, **options,
    )
    assert payloads["personnel"]["failed_ocr_locations"] == ["图2"]
    assert result["personnel"][0]["ss_months"] == months
    assert result["personnel"][0]["matched_cert_count"] == 1 and result["personnel"][0]["status"] == "warning"
    assert old not in result["findings"] and all(f["severity"] == "warning" for f in result["findings"])
    assert [f["location"] for f in result["findings"] if f.get("source") == "ocr_failure"] == ["图2"]
    assert len(base["findings"]) == 2
    json.dumps(result)


@pytest.mark.parametrize("enabled", [False, True])
def test_technical_image_routing_and_ocr_severity_cap(scoped_calls, monkeypatch, enabled):
    from company_bid.platform import bid_proof_auditor as proof
    from company_bid.platform.standalone_bid_audit import _merge_proof_checks_into_report

    llm, replies, payloads, options = scoped_calls
    doc = Document()
    doc.add_heading("四、技术方案", 1)
    doc.add_paragraph("本项目按技术文件规定提供配套设备。" * 10)
    doc.add_heading("4.1 设备参数与检测报告", 2)
    doc.add_picture(BytesIO(_make_png("test report", (80, 90, 120))))
    doc.add_heading("4.2 原理示意图", 2)
    doc.add_picture(BytesIO(_make_png("diagram", (110, 80, 40))))
    view = _extract_document_view(doc)
    criteria = {"technical_spec_requirements": {"has_product_param_requirements": enabled, "key_params": ["IP65"]}}
    recognized = []

    def read_scan(blob, **kwargs):
        recognized.append(blob)
        return {"status": "ok", "image_sha256": "a" * 64, "text": "检测报告 仪器防护等级 IP54"}

    monkeypatch.setattr(proof, "ocr_image_bytes_intranet", read_scan)
    result = proof.audit_bid_proofs(
        b"", "docx", view=view, doc=doc, tender_criteria=criteria, include_ocr_pages=True,
        ocr_transport=lambda *args: pytest.fail(),
    )
    assert result["ocr"]["skipped_technical_diagrams"] == (1 if enabled else 2)
    assert len(recognized) == int(enabled)
    pages = result.pop("_ocr_pages")
    replies["body_semantics"] = {"findings": [{
        "dimension": "technical_param_compliance", "severity": "blocker", "location": "图1",
        "title": "等级偏低", "detail": "报告读数与指标不同",
    }]}
    merged = llm.enhance_proof_audit_with_llm(
        result, pages, view, criteria, date(2026, 4, 1), None, source_format="docx",
        redactor=result.pop("_redactor"), ocr_failed_items=result.pop("_ocr_failed_items"), **options,
    )
    assert set(payloads) == {"body_semantics"}
    body = payloads["body_semantics"]
    assert body["tender_criteria"] == criteria
    if enabled:
        assert "IP54" in body["technical_spec_ocr_pages"][0]["text"]
        finding, = merged["findings"]
        assert finding["severity"] == "warning" and finding["title"].startswith("【技术参数核验】")
        check = _merge_proof_checks_into_report({}, merged)["checks"][-1]
        assert "技术参数" in check["label"] and check["status"] == "warning"
    else:
        assert body["technical_spec_ocr_pages"] == [] and merged["findings"] == []


def test_adjacent_native_text_is_independent_redacted_evidence(scoped_calls):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from company_bid.platform.bid_proof_auditor import extract_bid_proof_candidates

    llm, _, payloads, options = scoped_calls
    doc = Document()
    doc.add_heading("三、资格材料", 1)
    shape = doc.add_picture(BytesIO(_make_png("scan", (44, 66, 88))))
    shape._inline.tag = qn("wp:anchor")
    shape._inline.set("behindDoc", "0")
    shape._inline.append(OxmlElement("wp:wrapNone"))
    doc.add_paragraph("经营状况声明")
    doc.add_paragraph("我方郑重承诺。联系电话 13800001111")
    doc.add_heading("四、报价表", 1)
    doc.add_paragraph("未标注单位的行内数字 999987.65")
    candidates, _ = extract_bid_proof_candidates(b"", "docx", doc=doc)
    candidate, = candidates
    assert candidate.paragraph_index == 2 and candidate.docx_placement == "in_front_of_text"
    scans = [{"bucket": "qualification", "paragraph_index": candidate.paragraph_index,
              "docx_placement": candidate.docx_placement, "redacted_text": "经营状况声明 我方郑重承诺。"}]
    _, meta = llm.audit_body_semantics_llm(_extract_document_view(doc), "docx", {}, company_proof_pages=scans, **options)
    paired, = payloads["body_semantics"]["company_proof_pages"]
    assert paired["docx_placement"] == "in_front_of_text"
    assert "经营状况声明" in paired["text"] and "[段落3] 经营状况声明" in paired["native_after"]
    assert "13800001111" in paired["native_after"]
    assert "999987" not in paired["native_after"] and meta["scans_with_adjacent_text"] == 1
    assert "native_after" not in scans[0]

    # A PDF's own text layer is not a second, independent occurrence of the scanned letter.
    pages = [{"page_no": 5, "text": "扫描件"}]
    pdf = SimpleNamespace(paragraphs=[
        SimpleNamespace(page=i, chapter="附件", text=f"原生页{i}") for i in (4, 5, 6)
    ])
    llm._attach_adjacent_text(pages, pdf, "pdf", llm.SensitivePseudonymizer())
    assert "原生页4" in pages[0]["native_before"] and "原生页6" in pages[0]["native_after"]
    assert "原生页5" not in str(pages)


@pytest.mark.parametrize("source_format", ["docx", "pdf"])
def test_core_passes_delivery_or_uploaded_pdf_without_serializing_redactor(scoped_calls, monkeypatch, source_format):
    from company_bid.platform import standalone_bid_audit as core
    from reportlab.pdfgen import canvas

    llm, _, payloads, options = scoped_calls
    word = Document()
    word.add_heading("一、声明", 1)
    word.add_paragraph("本公司郑重承诺遵守全部要求。" * 20)
    docbuf, pdfbuf = BytesIO(), BytesIO()
    word.save(docbuf)
    pdf = canvas.Canvas(pdfbuf)
    pdf.drawString(40, 600, "Submission prepared for review. " * 9)
    pdf.showPage()
    pdf.save()
    delivery = pdfbuf.getvalue()
    uploaded = delivery if source_format == "pdf" else docbuf.getvalue()
    calls = []

    def page_map(raw, view, *, blank_pages):
        calls.append(raw)
        return {"total_pages": 1, "blank_pages": blank_pages, "sections": [{"heading": "声明", "pdf_page": 1}]}

    monkeypatch.setattr(core, "_run_wps_refresh", lambda raw: {
        "status": "refreshed", "page_count": 1, "blank_pages": [], "refreshed_pdf_bytes": delivery,
    })
    monkeypatch.setattr(core, "extract_pdf_section_page_map", page_map)
    _, _, report, proof, *_ = core._execute_bid_audit_core(
        db=None, store=options["store"], bid_filename="submission." + source_format, bid_bytes=uploaded,
        case_title="采购项目", company_name_hint="样例公司", tender_criteria={}, ceiling_wan=None, bid_deadline=None,
        run_wps=True, run_proof_ocr=False, max_ocr_images=5, llm_http_caller=options["http_caller"],
    )
    assert calls == [delivery]
    assert payloads["body_semantics"]["pdf_page_map"]["sections"][0]["pdf_page"] == 1
    assert not set(proof).intersection({"_redactor", "_ocr_pages", "_ocr_failed_items"})
    json.dumps([report, proof])


def test_tender_page_quotes_are_local_redacted_and_only_verifiable_sources_count(scoped_calls):
    llm, replies, payloads, options = scoped_calls
    doc = Document()
    doc.add_paragraph("报价自开标日起有效。请按需补充。甲方负责。" * 12)
    main = "[招标第2页]\n报价自开标日起有效，请按需补充。\n账号 | 12345678901234567890 |\n[招标第9页]\n报价自截止日起有效。"
    criteria = {"_per_file_texts": [["主件", "main", main], ["附件", "attachment", "无关内部记录"]]}
    sample = {"dimension": "form_and_fact_consistency", "severity": "blocker", "location": "声明",
              "detail": "请确认原表", "title": "建议核实", "suggestion": "替用户选择"}
    q1 = {"source_id": "招标第2页", "quote": "报价自开标日 起有效"}
    q2 = {"source_id": "招标第9页", "quote": "报价自截止日起有效"}
    replies["body_semantics"] = {"checked_summary": "有多项阻断", "findings": [
        {**sample, "basis": "tender_conflict", "tender_citations": [q1, q2]},
        {**sample, "basis": "template_note", "tender_citations": [q1]},
        {**sample, "basis": "unresolved_choice", "tender_citations": [q2]},
        {**sample, "basis": "bid", "tender_citations": [{**q1, "source_id": "招标第9页"}]},
        {**sample, "basis": "signature_pending", "tender_citations": [q2]},
        {**sample, "basis": "layout"}, {**sample, "basis": "bid"},
    ]}
    fs, meta = llm.audit_body_semantics_llm(_extract_document_view(doc), "docx", criteria, **options)
    sources = payloads["body_semantics"]["tender_reference"]["main_sources"]
    assert list(sources) == ["招标第2页", "招标第9页"]
    assert "12345678901234567890" in str(sources) and "无关内部记录" not in str(sources)
    assert [x["severity"] for x in fs] == ["info", "info", "warning", "warning", "info", "warning", "blocker"]
    assert fs[0]["tender_citations"] == [q1, q2] and not fs[0]["tender_reference_unverified"]
    assert "替用户选择" not in fs[2]["suggestion"]
    assert fs[3]["tender_reference_unverified"] and fs[3]["tender_citations"] == []
    assert meta["unverified_citation_findings"] == 1 and not meta["checked_summary"]


def test_bounded_reference_keeps_matching_form_and_never_manufactures_docx_pages(scoped_calls):
    llm, _, _, _ = scoped_calls
    form = "报价自服务启动之日起有效，按实际情况选择。"
    doc = "背景" * 900 + form
    sources, partial = llm._main_tender_sources(
        {"_per_file_texts": [("附件一", "main", doc)]}, llm.SensitivePseudonymizer(), 150, comparison_text=form,
    )
    assert partial and list(sources) == ["主件文本块2"] and form[:10] in next(iter(sources.values()))
    assert llm._main_tender_sources({}, llm.SensitivePseudonymizer(), 100) == ({}, False)


def test_merged_cell_context_and_unread_identity_do_not_hide_real_anomalies(scoped_calls):
    llm, replies, payloads, options = scoped_calls
    doc = Document()
    doc.add_heading("项目管理机构", 1)
    table = doc.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "项目负责人"
    table.cell(1, 0).merge(table.cell(2, 0)).text = "周某"
    table.cell(1, 1).text = table.cell(2, 1).text = "同一文字"
    view = _extract_document_view(doc)
    sample = {"title": "待核", "detail": "原件待核", "severity": "blocker"}
    replies["personnel"] = {"personnel": [{"role": "项目负责人", "name": "周某", "anomalies": [
        {**sample, "basis": "unread_scan", "unread_source_id": "unread"},
        {**sample, "basis": "unread_scan", "unread_source_id": "invented"},
        {**sample, "basis": "merged_cell"}, {**sample, "basis": "ocr_only"},
        {**sample, "basis": "evidence", "unread_source_id": "unread"},
    ]}]}
    failed = [{"bucket": "personnel", "candidate_id": "unread", "location": "图甲"},
              {"bucket": "performance", "candidate_id": "other", "location": "图乙"}]
    result = llm.enhance_proof_audit_with_llm(
        {}, [{"bucket": "personnel", "redacted_text": "资格证"}], view, {}, date(2027, 2, 1), None,
        ocr_failed_items=failed, **options,
    )
    payload = payloads["personnel"]
    assert payload["claimed_personnel_tables"][0]["merged_ranges"] == [[2, 1, 3, 1]]
    assert payload["unread_sources"] == {"unread": "图甲"}
    assert sum(f.get("source") == "ocr_failure" for f in result["findings"]) == 2
    assert [f["severity"] for f in result["findings"] if f.get("basis")] == ["warning", "info", "info", "blocker"]
    assert "图甲" in str(result["personnel"][0]["notes"])


def test_scope_alternatives_are_separate_from_proof_bundles_and_uncertain_readings(scoped_calls):
    llm, replies, _, options = scoped_calls
    sample = {"scope_evidence_gap": "未见第二项", "proof_types": ["contract"], "scope_relevance": "medium"}
    replies["performance"] = {"items": [
        {**sample, "title": "甲", "scope_support": "alternative_supported"},
        {**sample, "title": "乙", "scope_support": "required_part_unclear"},
        {**sample, "title": "丙", "scope_relevance": "low"},
        {**sample, "title": "丁"},
        {"title": "戊", "claimed_amount_wan": 40, "ocr_amount_wan": 11, "proof_types": ["contract"],
         "amount_evidence": "ocr_conflict", "amount_discrepancy_note": "大小写转录冲突"},
        {"title": "己", "claimed_amount_wan": 40, "ocr_amount_wan": 41.2, "proof_types": ["contract"],
         "amount_evidence": "basis_difference"},
    ]}
    req = {"required_proofs": ["contract", "acceptance"], "proof_match_mode": "any"}
    args = (None, [{"bucket": "performance", "redacted_text": "协议"}], {"performance_requirements": req}, date(2026, 1, 1))
    items, _, fs, _ = llm.audit_performance_llm(*args, **options)
    assert items[0]["verdict"] == "preliminary_pass" and not items[0]["scope_evidence_gap"]
    assert all(x["proof_bundle_status"] == "pass" for x in items)
    assert items[3]["scope_review"] and items[3]["verdict"] == "needs_review"
    assert items[4]["effective_amount_wan"] is None and items[4]["table_match_status"] == "unknown"
    assert [(f["title"][-1], f["severity"]) for f in fs] == [
        ("乙", "warning"), ("丙", "warning"), ("戊", "info"), ("己", "warning"),
    ]
    req["min_amount_wan"] = 20
    _, _, fs, _ = llm.audit_performance_llm(*args, **options)
    assert any(f["severity"] == "warning" and "戊" in f["title"] for f in fs)


def test_pricing_terms_must_come_from_main_and_agree_with_ceiling(scoped_calls):
    llm, replies, _, options = scoped_calls
    text = "总报价必须低于不含税10万元。\n报价另列增值税额。"
    replies["tender_criteria"] = {"ceiling_wan": 10, "ceiling_basis": "excl", "ceiling_comparison": "lt",
                                  "ceiling_quote": "必须低于不含税10万元", "separate_tax_amount_quote": "报价另列增值税额"}
    base = {"_per_file_texts": [("主件", "main", text), ("备忘", "attachment", "须报含税20万元")]}
    terms = llm.extract_tender_criteria_llm(text, base, **options)["price_terms"]
    assert terms["comparison"] == "lt" and terms["basis"] == "excl" and terms["separate_tax_amount_quote"]
    replies["tender_criteria"].update(ceiling_wan=20, separate_tax_amount_quote="须报含税20万元")
    assert not llm.extract_tender_criteria_llm(text, base, **options)["price_terms"]


def test_pricing_terms_accept_multi_amount_sentence_and_reject_wrong_quote_or_attachment(scoped_calls):
    llm, replies, _, options = scoped_calls
    main = "项目估算50万元，最高投标限价不含税10万元。\n报价另列增值税额。"
    replies["tender_criteria"] = {
        "ceiling_wan": 10,
        "ceiling_basis": "excl",
        "ceiling_comparison": "lt",
        "ceiling_quote": "项目估算50万元，最高投标限价不含税10万元",
        "separate_tax_amount_quote": "报价另列增值税额",
    }
    base = {"_per_file_texts": [("主件", "main", main), ("附件", "attachment", "须报含税20万元")]}
    terms = llm.extract_tender_criteria_llm(main, base, **options)["price_terms"]
    assert terms["ceiling_yuan"] == 100000.0
    assert terms["comparison"] == "lt" and terms["basis"] == "excl"
    assert terms["quote"] == "项目估算50万元，最高投标限价不含税10万元"

    # Uppercase RMB amount in the same multi-amount quote is also accepted.
    main_up = "项目估算50万元，最高投标限价人民币壹拾万元整。\n报价另列增值税额。"
    replies["tender_criteria"]["ceiling_quote"] = "项目估算50万元，最高投标限价人民币壹拾万元整"
    up_terms = llm.extract_tender_criteria_llm(
        main_up, {"_per_file_texts": [("主件", "main", main_up)]}, **options
    )["price_terms"]
    assert up_terms["ceiling_yuan"] == 100000.0
    assert up_terms["comparison"] == "lt" and up_terms["basis"] == "excl"

    # Quote present in main but citing only the 50万 estimate (not the 10万 ceiling) is rejected.
    replies["tender_criteria"]["ceiling_quote"] = "项目估算50万元"
    no_ceiling = llm.extract_tender_criteria_llm(main, base, **options)["price_terms"]
    assert "ceiling_yuan" not in no_ceiling

    # Quote from an attachment file is rejected even when the amount matches.
    replies["tender_criteria"].update(ceiling_wan=20, ceiling_quote="须报含税20万元")
    attachment_only = llm.extract_tender_criteria_llm(main, base, **options)["price_terms"]
    assert "ceiling_yuan" not in attachment_only


def test_truncated_body_is_incomplete_and_cost_is_recorded_without_retry(tmp_path):
    from company_bid.platform import standalone_llm_auditor as llm
    from company_bid.platform.standalone_bid_audit import _merge_proof_checks_into_report

    calls = []
    doc = Document()
    doc.add_paragraph("服务方案与保障承诺" * 30)

    def truncated(*args):
        calls.append(1)
        return json.dumps({
            "choices": [{"finish_reason": "length", "message": {"content": ""}}],
            "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 0,
                      "prompt_cache_miss_tokens": 1200, "completion_tokens": 400},
        }).encode()

    result = llm.enhance_proof_audit_with_llm(
        {}, [], _extract_document_view(doc), {}, date(2027, 1, 1), None,
        store=LocalStore(tmp_path / "calls"), http_caller=truncated,
    )
    meta = result["llm_audit"]["modules"]["body_semantics"]
    assert len(calls) == 1 and meta["error_code"] == "output_limit" and meta["cost_cny"] > 0
    assert meta["call_id"] and meta["usage"]["completion_tokens"] == 400
    report = _merge_proof_checks_into_report({}, result)
    assert report["overall_status"] == "warning"
    assert report["checks"][-1]["status"] == "warning"
    assert report["findings"][0]["source"] == "module_failure"


# ---------------------------------------------------------------------------
# Async standalone audit execution & active progress recovery (Task A)
# ---------------------------------------------------------------------------

from contextlib import contextmanager as _contextmanager
from datetime import datetime as _datetime, timezone as _timezone
import time as _time


class _FlowResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        if isinstance(self._row, list):
            return self._row[0] if self._row else None
        return self._row

    def fetchall(self):
        if isinstance(self._row, list):
            return list(self._row)
        return [] if self._row is None else [self._row]


class _FlowConn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split())
        now = _datetime.now(_timezone.utc)
        if "INSERT INTO standalone_audit_cases" in s:
            row = {
                "case_id": params[0],
                "owner_user_id": params[1],
                "title": params[2],
                "tender_filename": params[3],
                "tender_storage_key": params[4],
                "tender_sha256": params[5],
                "tender_size_bytes": params[6],
                "tender_criteria_json": json.loads(params[7]),
                "company_name_hint": params[8],
                "ceiling_wan": params[9],
                "bid_deadline_date": params[10],
                "archived": False,
                "created_at": now,
                "updated_at": now,
                "version_count": 1,
            }
            self.db.cases[row["case_id"]] = row
            return _FlowResult(row)
        if "INSERT INTO standalone_bid_audits" in s:
            if "VALUES ( %s, %s, %s, 1, %s," in s:
                row = {
                    "audit_id": params[0],
                    "case_id": params[1],
                    "owner_user_id": params[2],
                    "version_no": 1,
                    "uploaded_by": params[3],
                    "original_filename": params[4],
                    "source_storage_key": params[5],
                    "source_sha256": params[6],
                    "source_size_bytes": params[7],
                    "refreshed_docx_key": params[8],
                    "refreshed_docx_sha256": params[9],
                    "refreshed_docx_bytes": params[10],
                    "refreshed_pdf_key": params[11],
                    "refreshed_pdf_sha256": params[12],
                    "refreshed_pdf_bytes": params[13],
                    "wps_status": params[14],
                    "wps_error_reason": params[15],
                    "page_count": params[16],
                    "toc_entry_count": params[17],
                    "overall_status": params[18],
                    "blocker_count": params[19],
                    "warning_count": params[20],
                    "info_count": params[21],
                    "ceiling_wan": params[22],
                    "bid_deadline_date": params[23],
                    "notes": params[24],
                    "report_json": json.loads(params[25]),
                    "proof_audit_json": json.loads(params[26]),
                    "ai_review_json": None,
                    "created_at": now,
                }
            else:
                row = {
                    "audit_id": params[0],
                    "case_id": params[1],
                    "owner_user_id": params[2],
                    "version_no": params[3],
                    "uploaded_by": params[4],
                    "original_filename": params[5],
                    "source_storage_key": params[6],
                    "source_sha256": params[7],
                    "source_size_bytes": params[8],
                    "refreshed_docx_key": params[9],
                    "refreshed_docx_sha256": params[10],
                    "refreshed_docx_bytes": params[11],
                    "refreshed_pdf_key": params[12],
                    "refreshed_pdf_sha256": params[13],
                    "refreshed_pdf_bytes": params[14],
                    "wps_status": params[15],
                    "wps_error_reason": params[16],
                    "page_count": params[17],
                    "toc_entry_count": params[18],
                    "overall_status": params[19],
                    "blocker_count": params[20],
                    "warning_count": params[21],
                    "info_count": params[22],
                    "ceiling_wan": params[23],
                    "bid_deadline_date": params[24],
                    "notes": params[25],
                    "report_json": json.loads(params[26]),
                    "proof_audit_json": json.loads(params[27]),
                    "ai_review_json": None,
                    "created_at": now,
                }
            self.db.audits.setdefault(row["case_id"], []).append(row)
            return _FlowResult(row)
        if "COALESCE(MAX(version_no), 0)" in s:
            existing = self.db.audits.get(params[0]) or []
            nxt = max((int(a["version_no"]) for a in existing), default=0) + 1
            return _FlowResult({"next_ver": nxt})
        if "SELECT * FROM standalone_audit_cases" in s:
            row = self.db.cases.get(params[0])
            if row is None or row.get("archived"):
                return _FlowResult(None)
            return _FlowResult(row)
        if "SELECT username FROM users" in s:
            u = self.db.users.get(params[0])
            return _FlowResult({"username": u["username"]} if u else None)
        if "SELECT * FROM standalone_bid_audits" in s:
            rows = sorted(
                self.db.audits.get(params[0]) or [],
                key=lambda r: int(r["version_no"]),
                reverse=True,
            )
            if s.endswith("LIMIT 1"):
                rows = rows[:1]
            return _FlowResult(rows)
        if "UPDATE standalone_audit_cases" in s:
            row = self.db.cases.get(params[-1])
            if row is not None:
                if "SET tender_filename" in s:
                    row.update({
                        "tender_filename": params[0],
                        "tender_storage_key": params[1],
                        "tender_sha256": params[2],
                        "tender_size_bytes": params[3],
                        "tender_criteria_json": json.loads(params[4]),
                        "company_name_hint": params[5],
                        "ceiling_wan": params[6],
                        "bid_deadline_date": params[7],
                        "updated_at": now,
                    })
                else:
                    row.update({
                        "company_name_hint": params[0],
                        "ceiling_wan": params[1],
                        "bid_deadline_date": params[2],
                        "updated_at": now,
                    })
            return _FlowResult(row)
        raise AssertionError(f"unexpected SQL: {s}")


class _FlowAuditDb:
    def __new__(cls):
        from tests.test_admin_users_and_logs import _InMemoryAdminDb

        class _Db(_InMemoryAdminDb):
            def __init__(self):
                super().__init__()
                self.cases: dict[str, dict] = {}
                self.audits: dict[str, list[dict]] = {}

            def _actor(self, conn, actor_id, *, lock=False):
                from company_bid.platform.db import NotFound

                u = self.users.get(actor_id)
                if not u or not u["active"]:
                    raise NotFound("actor missing")
                return u

            def _transaction(self):
                db_self = self

                @_contextmanager
                def cm():
                    yield _FlowConn(db_self)

                return cm()

            def _audit(self, conn, action, *, actor_id=None, project_id=None, run_id=None, token=None, provenance=None):
                pass

        return _Db()


def _fake_flow_core(**kwargs):
    report = {
        "overall_status": "warning",
        "counts": {"blocker": 1, "warning": 2, "info": 3},
        "checks": [{"check_id": "demo"}],
        "findings": [{"severity": "blocker", "title": "演示结论"}],
    }
    return ("bid.docx", "docx", report, {}, {"status": "skipped"}, None, None)


def test_standalone_audit_progress_metadata_list_dismiss_and_freeze():
    from company_bid.platform.standalone_audit_progress import (
        StandaloneAuditProgress,
        dismiss_standalone_audit_progress,
        get_standalone_audit_progress,
        list_standalone_audit_progress,
    )

    owner = "user_progress_meta_owner"
    other = "user_progress_meta_other"
    pid = "aud_meta_progress_0001"
    prog = StandaloneAuditProgress(
        owner,
        pid,
        has_tender=False,
        run_ocr=False,
        ocr_engine_label="测试 OCR",
        mode="revision",
        title="  初始标题  ",
        bid_filename="  标书v1.docx  ",
        case_id="case_pre",
    )
    snap = get_standalone_audit_progress(owner, pid)
    assert snap is not None
    assert snap["mode"] == "revision"
    assert snap["title"] == "初始标题"
    assert snap["bid_filename"] == "标书v1.docx"
    assert snap["case_id"] == "case_pre"
    assert snap["audit_id"] is None and snap["version_no"] is None
    assert snap["overall_status"] is None
    assert snap["blocker_count"] is None and snap["warning_count"] is None and snap["info_count"] is None
    assert not any(k.startswith("_") for k in snap)

    prog.update_meta(title="正式项目名称", case_id="case_final")
    snap = get_standalone_audit_progress(owner, pid)
    assert snap["title"] == "正式项目名称" and snap["case_id"] == "case_final"

    # Owner isolation for active listing
    assert list_standalone_audit_progress(other) == []
    items_running = list_standalone_audit_progress(owner)
    assert [i["progress_id"] for i in items_running] == [pid]
    assert items_running[0]["found"] is True

    # Running tasks cannot be dismissed (not even by another user)
    assert dismiss_standalone_audit_progress(owner, pid) is False
    assert dismiss_standalone_audit_progress(other, pid) is False
    assert get_standalone_audit_progress(owner, pid) is not None

    prog.complete(
        "完成",
        case_id="case_done",
        audit_id="audit_done",
        version_no=2,
        overall_status="warning",
        blocker_count=1,
        warning_count=2,
        info_count=3,
        title="最终标题",
    )
    done = get_standalone_audit_progress(owner, pid)
    assert done["status"] == "completed"
    assert done["case_id"] == "case_done" and done["audit_id"] == "audit_done"
    assert done["version_no"] == 2 and done["overall_status"] == "warning"
    assert (done["blocker_count"], done["warning_count"], done["info_count"]) == (1, 2, 3)
    assert done["title"] == "最终标题"
    assert done["elapsed_ms"] >= 0
    _time.sleep(0.03)
    done_later = get_standalone_audit_progress(owner, pid)
    assert done_later["elapsed_ms"] == done["elapsed_ms"]

    items_done = list_standalone_audit_progress(owner)
    assert [i["progress_id"] for i in items_done] == [pid]
    assert items_done[0]["elapsed_ms"] == done["elapsed_ms"]
    assert items_done[0]["found"] is True
    assert not any(k.startswith("_") for k in items_done[0])
    # Expired filter contract: with non-positive window finished items are excluded
    assert list_standalone_audit_progress(owner, include_finished_seconds=-1.0) == []

    # Only owner can dismiss; invalid ids rejected
    assert dismiss_standalone_audit_progress(other, pid) is False
    assert dismiss_standalone_audit_progress(owner, "bad id") is False
    assert dismiss_standalone_audit_progress(owner, pid) is True
    assert get_standalone_audit_progress(owner, pid) is None
    assert list_standalone_audit_progress(owner) == []


def test_standalone_audit_progress_fail_freezes_elapsed_and_orders_running_first():
    from company_bid.platform.standalone_audit_progress import (
        StandaloneAuditProgress,
        get_standalone_audit_progress,
        list_standalone_audit_progress,
    )

    owner = "user_progress_order_owner"
    first_finished = "aud_order_first_0001"
    second_running = "aud_order_second_002"
    third_finished = "aud_order_third_0003"

    p1 = StandaloneAuditProgress(owner, first_finished, mode="create", title="先完成")
    p1.complete("ok", case_id="c1", audit_id="a1", version_no=1, overall_status="pass",
                blocker_count=0, warning_count=0, info_count=0)
    p_fail = StandaloneAuditProgress(owner, third_finished, mode="create", title="后失败")
    p_fail.fail("模拟失败")
    _time.sleep(0.01)
    p_run = StandaloneAuditProgress(owner, second_running, mode="create", title="运行中")

    failed = get_standalone_audit_progress(owner, third_finished)
    assert failed["status"] == "failed" and failed["error"] == "模拟失败"
    assert failed["elapsed_ms"] >= 0
    _time.sleep(0.03)
    assert get_standalone_audit_progress(owner, third_finished)["elapsed_ms"] == failed["elapsed_ms"]

    ids = [i["progress_id"] for i in list_standalone_audit_progress(owner)]
    assert ids[0] == second_running  # running first
    assert set(ids[1:]) == {first_finished, third_finished}
    # Same finished group sorted by creation epoch desc (third created after first)
    assert ids[1] == third_finished and ids[2] == first_finished

    p_run.complete("done", case_id="c2", audit_id="a2", version_no=1, overall_status="pass",
                   blocker_count=0, warning_count=0, info_count=0)


def test_standalone_audit_progress_marks_failed_when_save_transaction_fails(tmp_path, monkeypatch):
    from company_bid.platform import standalone_bid_audit as sba
    from company_bid.platform.standalone_audit_progress import get_standalone_audit_progress

    owner = "user_progress_save_fail_owner"
    pid = "aud_save_fail_000001"

    class _BrokenDb:
        def _transaction(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(sba, "_execute_bid_audit_core", _fake_flow_core)
    store = LocalStore(tmp_path / "store")
    with pytest.raises(RuntimeError, match="db down"):
        sba.create_standalone_audit_case_and_run(
            _BrokenDb(),
            store,
            owner,
            bid_filename="bid.docx",
            bid_bytes=b"fake-bytes",
            run_wps=False,
            run_proof_ocr=False,
            progress_id=pid,
        )
    snap = get_standalone_audit_progress(owner, pid)
    assert snap is not None
    assert snap["status"] == "failed"
    assert "db down" in snap["error"]


def test_standalone_audit_async_create_routes_progress_and_validation(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from company_bid.platform import standalone_bid_audit as sba
    from company_bid.platform.api import create_app
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.observe import PlatformObserver

    db = _FlowAuditDb()
    owner = db.create_user("异步审核员", new_password_hash("123456"), role="member", display_name="异步审核员")
    other = db.create_user("旁观同事", new_password_hash("123456"), role="member", display_name="旁观同事")
    store = LocalStore(tmp_path / "store")
    monkeypatch.setattr(sba, "_execute_bid_audit_core", _fake_flow_core)

    app = create_app(
        db,
        SimpleNamespace(store=store, backend="offline"),
        staging_root=tmp_path / "staging",
        session_secret=b"s" * 40,
        secure_cookies=False,
        observer=PlatformObserver(tmp_path / "obs"),
    )
    headers = {"Origin": "http://testserver"}
    client = TestClient(app, base_url="http://testserver", headers=headers)
    assert client.post("/auth/login", json={"username": "异步审核员", "password": "123456"}).status_code == 200

    # Invalid bid_file must still fail synchronously with 422 under async_mode=true
    bad = client.post(
        "/standalone-audits/cases",
        files={"bid_file": ("bad.exe", b"x", "application/octet-stream")},
        data={"async_mode": "true"},
    )
    assert bad.status_code == 422
    assert client.get("/standalone-audits/progress/active").json() == {"items": []}

    bid_bytes, _ = _build_bid_docx_with_proof_images()
    resp = client.post(
        "/standalone-audits/cases",
        files={
            "bid_file": (
                "成品标书异步.docx",
                bid_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
        },
        data={
            "run_wps": "false",
            "run_proof_ocr": "false",
            "async_mode": "true",
            "title": "异步测试项目",
        },
    )
    assert resp.status_code == 202, resp.text
    accepted = resp.json()
    assert accepted["accepted"] is True
    assert accepted["status"] == "running" and accepted["mode"] == "create"
    assert accepted["title"] == "异步测试项目"
    assert accepted["bid_filename"] == "成品标书异步.docx"
    assert accepted["case_id"] is None
    pid = accepted["progress_id"]
    assert pid.startswith("aud_")

    # Static /progress/active route must not be swallowed by /progress/{progress_id}
    active = client.get("/standalone-audits/progress/active")
    assert active.status_code == 200
    active_items = active.json()["items"]
    assert any(
        i["progress_id"] == pid and i["mode"] == "create" and i["title"] == "异步测试项目"
        for i in active_items
    )

    final = None
    deadline = _time.time() + 10.0
    while _time.time() < deadline:
        cur_items = client.get("/standalone-audits/progress/active").json()["items"]
        cur = next((i for i in cur_items if i["progress_id"] == pid), None)
        assert cur is not None, "running progress disappeared before completion"
        assert cur["status"] != "failed", cur
        if cur["status"] == "completed":
            final = cur
            break
        _time.sleep(0.02)
    assert final is not None
    assert final["case_id"] and final["audit_id"]
    assert final["version_no"] == 1
    assert final["overall_status"] == "warning"
    assert (final["blocker_count"], final["warning_count"], final["info_count"]) == (1, 2, 3)
    assert final["percent"] == 100

    case_id = final["case_id"]
    fetched = client.get(f"/standalone-audits/cases/{case_id}")
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert body["case"]["case_id"] == case_id
    assert body["active_audit"]["audit_id"] == final["audit_id"]
    assert body["active_audit"]["version_no"] == 1
    assert body["active_audit"]["overall_status"] == "warning"
    assert body["active_audit"]["report"]["findings"][0]["title"] == "演示结论"

    # Other users cannot see or dismiss owner's progress
    other_client = TestClient(app, base_url="http://testserver", headers=headers)
    assert other_client.post("/auth/login", json={"username": "旁观同事", "password": "123456"}).status_code == 200
    assert other_client.get("/standalone-audits/progress/active").json() == {"items": []}
    assert other_client.get(f"/standalone-audits/progress/{pid}").json()["found"] is False
    assert other_client.delete(f"/standalone-audits/progress/{pid}").json()["dismissed"] is False

    # Owner dismisses finished progress item; single lookup then reports not found
    dismissed = client.delete(f"/standalone-audits/progress/{pid}")
    assert dismissed.status_code == 200
    assert dismissed.json() == {"ok": True, "progress_id": pid, "dismissed": True}
    assert client.get(f"/standalone-audits/progress/{pid}").json() == {"found": False, "progress_id": pid}
    assert all(
        i["progress_id"] != pid for i in client.get("/standalone-audits/progress/active").json()["items"]
    )


def test_standalone_audit_async_revision_routes_and_permission(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from company_bid.platform import standalone_bid_audit as sba
    from company_bid.platform.api import create_app
    from company_bid.platform.auth import new_password_hash
    from company_bid.platform.observe import PlatformObserver

    db = _FlowAuditDb()
    owner = db.create_user("修订审核员", new_password_hash("123456"), role="member", display_name="修订审核员")
    other = db.create_user("非创建人", new_password_hash("123456"), role="member", display_name="非创建人")
    store = LocalStore(tmp_path / "store")
    monkeypatch.setattr(sba, "_execute_bid_audit_core", _fake_flow_core)

    app = create_app(
        db,
        SimpleNamespace(store=store, backend="offline"),
        staging_root=tmp_path / "staging",
        session_secret=b"s" * 40,
        secure_cookies=False,
        observer=PlatformObserver(tmp_path / "obs"),
    )
    headers = {"Origin": "http://testserver"}
    client = TestClient(app, base_url="http://testserver", headers=headers)
    assert client.post("/auth/login", json={"username": "修订审核员", "password": "123456"}).status_code == 200

    bid_bytes, _ = _build_bid_docx_with_proof_images()
    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    # Default async_mode omitted/false keeps synchronous 201 behaviour
    sync = client.post(
        "/standalone-audits/cases",
        files={"bid_file": ("成品标书v1.docx", bid_bytes, docx_mime)},
        data={"run_wps": "false", "run_proof_ocr": "false", "title": "修订项目"},
    )
    assert sync.status_code == 201, sync.text
    case_id = sync.json()["case"]["case_id"]

    # Non-creator with async_mode=true gets synchronous 404, no background task registered
    other_client = TestClient(app, base_url="http://testserver", headers=headers)
    assert other_client.post("/auth/login", json={"username": "非创建人", "password": "123456"}).status_code == 200
    forbidden = other_client.post(
        f"/standalone-audits/cases/{case_id}/versions",
        files={"bid_file": ("越权修订.docx", bid_bytes, docx_mime)},
        data={"run_wps": "false", "run_proof_ocr": "false", "async_mode": "true"},
    )
    assert forbidden.status_code == 404
    assert other_client.get("/standalone-audits/progress/active").json() == {"items": []}

    # Absent case also returns 404 synchronously under async_mode=true
    missing = client.post(
        "/standalone-audits/cases/does_not_exist/versions",
        files={"bid_file": ("修订.docx", bid_bytes, docx_mime)},
        data={"run_wps": "false", "run_proof_ocr": "false", "async_mode": "true"},
    )
    assert missing.status_code == 404
    assert client.get("/standalone-audits/progress/active").json() == {"items": []}

    # Owner uploads revision in async mode
    resp = client.post(
        f"/standalone-audits/cases/{case_id}/versions",
        files={"bid_file": ("成品标书v2.docx", bid_bytes, docx_mime)},
        data={"run_wps": "false", "run_proof_ocr": "false", "async_mode": "true"},
    )
    assert resp.status_code == 202, resp.text
    accepted = resp.json()
    assert accepted["accepted"] is True
    assert accepted["mode"] == "revision"
    assert accepted["case_id"] == case_id
    assert accepted["title"] == "修订项目"
    assert accepted["bid_filename"] == "成品标书v2.docx"
    pid = accepted["progress_id"]

    final = None
    deadline = _time.time() + 10.0
    while _time.time() < deadline:
        cur_items = client.get("/standalone-audits/progress/active").json()["items"]
        cur = next((i for i in cur_items if i["progress_id"] == pid), None)
        assert cur is not None
        assert cur["status"] != "failed", cur
        if cur["status"] == "completed":
            final = cur
            break
        _time.sleep(0.02)
    assert final is not None
    assert final["mode"] == "revision"
    assert final["case_id"] == case_id
    assert final["audit_id"]
    assert final["version_no"] == 2
    assert final["overall_status"] == "warning"
    assert (final["blocker_count"], final["warning_count"], final["info_count"]) == (1, 2, 3)

    fetched = client.get(f"/standalone-audits/cases/{case_id}")
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert [v["version_no"] for v in body["versions"]] == [2, 1]
    assert body["active_audit"]["version_no"] == 2
    assert body["active_audit"]["audit_id"] == final["audit_id"]


def test_humanize_user_finding_text_translates_debug_tokens_and_preserves_facts():
    from company_bid.platform.standalone_llm_auditor import humanize_user_finding_text

    raw = (
        "按pdf_page_map.sections核对实页：见PDF第101页，执行标准SY/T 0087.1，证书编号D137011006；"
        "docx_placement=in_front_of_text，page_image_layers.pdf_page=88，coverage0.995，"
        "text_ops_before175/after0，见图img_180（段落138）。；其他；；说明"
    )
    out = humanize_user_finding_text(raw)
    for bad in (
        "pdf_page_map", "docx_placement", "in_front_of_text", "page_image_layers",
        "coverage", "text_ops_before", "img_180", "段落138", "。；", "；；",
    ):
        assert bad not in out
    assert "按导出PDF实际页码" in out
    assert "PDF第101页" in out and "PDF第88页" in out
    assert "SY/T 0087.1" in out and "D137011006" in out
    assert "图片浮于文字上方" in out
    assert "几乎覆盖整页" in out
    assert "图片下方存在底层文字" in out
    assert "第180张附图" in out
    assert humanize_user_finding_text("docx_placement=behind_text") == "图片衬于文字下方"
    assert humanize_user_finding_text("docx_placement=floating") == "图片为浮动排版"
    assert humanize_user_finding_text("docx_placement=inline") == "嵌入式图片"


def test_pack_final_bid_digest_uses_duan_label_for_docx_and_prompts_forbid_internal_fields(tmp_path, monkeypatch):
    from company_bid.platform import standalone_llm_auditor as llm
    from company_bid.platform.final_bid_audit import DocParagraph, DocumentView

    view = DocumentView(
        paragraphs=[DocParagraph(1, "第一章 投标函", "", "致：招标人", False, "", page=None)],
        tables=[],
        extras=[],
        images=[],
        chapter_order=["第一章 投标函"],
        chapter_stats={"第一章 投标函": {"paragraphs": 1, "tables": 0, "chars": 5, "images": 0, "todos": 0}},
        total_chars=5,
    )
    digest = llm._pack_final_bid_digest(view, source_format="docx")
    assert "[段1] 致:招标人" in digest["sections"][0]["text"]
    assert "[P1]" not in digest["sections"][0]["text"]

    captured: dict[str, str] = {}

    def capture_call(**kwargs):
        captured[kwargs["operation"]] = kwargs["instructions"]
        return kwargs["schema"].model_validate({}), {"model": "fixture", "status": "completed", "cost_cny": 0.0}

    monkeypatch.setattr(llm, "_call_scoped_deepseek", capture_call)
    opts = {"store": LocalStore(tmp_path / "calls"), "http_caller": lambda *args: b""}
    body_doc = Document()
    body_doc.add_paragraph("本公司承诺按招标要求履约。" * 15)
    body_view = _extract_document_view(body_doc)
    llm.audit_qual_and_credit_llm(
        [{"bucket": "qualification", "redacted_text": "营业执照"}], {}, date(2026, 1, 1), None, **opts
    )
    llm.audit_personnel_llm(
        body_view, [{"bucket": "personnel", "redacted_text": "证书"}], {}, date(2026, 1, 1), **opts
    )
    llm.audit_performance_llm(
        body_view, [{"bucket": "performance", "redacted_text": "合同"}], {}, date(2026, 1, 1), **opts
    )
    llm.audit_body_semantics_llm(body_view, "docx", {}, **opts)
    assert set(captured) == {"qual_and_credit", "personnel", "performance", "body_semantics"}
    for ins in captured.values():
        assert "面向投标经办人的表达规范" in ins
        for forbidden in ("pdf_page_map", "page_image_layers", "docx_placement", "in_front_of_text", "img_001", "1823×2572"):
            assert forbidden in ins
    assert "DOCX 摘录里的 [段数字] 仅为内部段落顺序线索" in captured["body_semantics"]
    assert "matched_certs[].source_id" in captured["personnel"]
    assert "不要写入给用户看的 detail、location、snippet、suggestion" in captured["personnel"]


def test_simulated_body_and_performance_outputs_are_humanized_without_touching_citations(scoped_calls):
    llm, replies, _, options = scoped_calls
    doc = Document()
    doc.add_paragraph("本公司承诺按招标要求履约。" * 15)
    main = "[招标第2页]\n报价自开标日起有效。"
    criteria = {"_per_file_texts": [["主件", "main", main]]}
    replies["body_semantics"] = {
        "checked_summary": "按pdf_page_map核查，见img_180。",
        "findings": [{
            "dimension": "form_and_fact_consistency",
            "severity": "warning",
            "basis": "bid",
            "title": "页索引与原件（img_180）不符",
            "location": "资格证明（段落138）图img_180",
            "snippet": "见pdf_page_map.sections",
            "detail": (
                "按pdf_page_map.sections，page_image_layers.pdf_page=88，docx_placement=in_front_of_text，"
                "coverage0.995，text_ops_before175/after0，见图img_180。；"
            ),
            "suggestion": "请按pdf_page_map核对",
            "tender_citations": [{"source_id": "招标第2页", "quote": "报价自开标日起有效"}],
        }],
    }
    findings, meta = llm.audit_body_semantics_llm(_extract_document_view(doc), "docx", criteria, **options)
    assert len(findings) == 1
    finding = findings[0]
    assert finding["tender_citations"] == [{"source_id": "招标第2页", "quote": "报价自开标日起有效"}]
    assert "\n招标依据：招标第2页「报价自开标日起有效」" in finding["detail"]
    visible = " ".join(str(finding[k]) for k in ("title", "location", "detail", "snippet", "suggestion"))
    visible += " " + meta["checked_summary"]
    for bad in (
        "pdf_page_map", "page_image_layers", "docx_placement", "in_front_of_text",
        "coverage0.995", "text_ops_before", "img_180", "段落138", "。；", "；；",
    ):
        assert bad not in visible
    assert "导出PDF实际页码" in finding["detail"] and "PDF第88页" in finding["detail"]
    assert "图片浮于文字上方" in finding["detail"]
    assert "几乎覆盖整页" in finding["detail"]
    assert "图片下方存在底层文字" in finding["detail"]
    assert "第180张附图" in finding["detail"] and "第180张附图" in meta["checked_summary"]

    replies["performance"] = {"items": [{
        "title": "业绩甲",
        "client": "业主甲",
        "owner_role": "company",
        "source_mode": "table_and_ocr",
        "claimed_amount_wan": 40,
        "ocr_amount_wan": 45,
        "proof_types": ["contract"],
        "scope_relevance": "medium",
        "scope_support": "related_only",
        "scope_evidence_gap": "业绩内容有误。",
        "amount_evidence": "basis_difference",
        "amount_discrepancy_note": "按pdf_page_map第3页，见图img_180，金额有误。",
        "relevance_reason": "与招标要求相关",
    }]}
    args = (
        None,
        [{"bucket": "performance", "redacted_text": "合同"}],
        {"performance_requirements": {}},
        date(2026, 1, 1),
    )
    items, _, perf_findings, _ = llm.audit_performance_llm(*args, **options)
    item = items[0]
    assert item["verdict"] == "needs_review"
    perf_visible = " ".join(item["warn_reasons"] + item["locations"] + [item["scope_evidence_gap"]])
    perf_visible += " " + " ".join(
        str(f.get("title", "")) + " " + str(f.get("detail", "")) for f in perf_findings
    )
    for bad in ("pdf_page_map", "page_image_layers", "docx_placement", "img_180", "段落138", "。；", "；；"):
        assert bad not in perf_visible
    assert "第180张附图" in perf_visible and "导出PDF实际页码" in perf_visible


def test_personnel_llm_proof_locations_collects_and_dedups_scan_pages(tmp_path: Path):
    from company_bid.platform.standalone_llm_auditor import audit_personnel_llm

    store = LocalStore(tmp_path / "store")
    usage = {
        "prompt_tokens": 800,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 800,
        "completion_tokens": 220,
    }

    def _mock_pers_caller(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        return json.dumps(
            {
                "id": "chatcmpl-proof-loc",
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({
                            "personnel": [{
                                "role": "项目经理",
                                "name": "张三",
                                "location": "第 59 页",
                                "matched_certs": [
                                    {"cert_name": "一级建造师", "location": "图112", "valid_through": "2028-06-30"},
                                    {"cert_name": "安全考核证", "location": "第112张附图"},
                                    {"cert_name": "职称证", "location": "图112"},
                                    {"cert_name": "无定位证", "location": "   "},
                                ],
                                "social_security_months": ["2026-05"],
                                "social_security_locations": ["第158页", "第 59 页"],
                                "has_labor_contract": True,
                                "labor_contract_employee_name": "张三",
                                "labor_contract_location": "第160页",
                                "id_card_expiry": "2030-01-01",
                                "id_card_location": "第112张附图",
                                "anomalies": [],
                            }],
                            "global_anomalies": [],
                        }, ensure_ascii=False),
                    },
                }],
                "usage": usage,
            },
            ensure_ascii=False,
        ).encode("utf-8")

    criteria = {
        "personnel_requirements": {
            "social_security_months": 6,
            "social_security_mode": "any_in_window",
            "requires_id_card": True,
        }
    }
    items, _findings, meta = audit_personnel_llm(
        None,
        [{
            "page_no": 59,
            "location": "第 59 页",
            "chapter": "6.2 劳动合同",
            "bucket": "personnel",
            "doc_kind": "labor_contract",
            "redacted_text": "劳动合同 张三",
        }],
        criteria,
        date(2026, 6, 26),
        store=store,
        http_caller=_mock_pers_caller,
    )
    assert meta["status"] == "completed"
    assert len(items) == 1
    person = items[0]
    assert person["location"] == "第 59 页"
    assert person["proof_locations"] == ["图112", "第112张附图", "第158页", "第 59 页", "第160页"]


def test_deterministic_proof_audit_proof_locations_match_ocr_scans(tmp_path: Path):
    store = LocalStore(tmp_path / "store")
    criteria = extract_tender_audit_criteria(
        _build_tender_docx(), "某石化园区机电安装改造工程招标文件.docx", store=store
    )
    bid_bytes, color_map = _build_bid_docx_with_proof_images()
    doc = Document(BytesIO(bid_bytes))
    view = _extract_document_view(doc)

    def _mock_ocr_transport(endpoint: str, png_bytes: bytes, label: str, timeout: float):
        with Image.open(BytesIO(png_bytes)) as im:
            pixel = im.convert("RGB").getpixel((5, 5))
        text = color_map[pixel]
        payload = {
            "engine": "intranet_paddle",
            "pages": [{"text": text, "items": [{"text": ln, "score": 0.96} for ln in text.splitlines() if ln.strip()]}],
        }
        return 200, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    result = audit_bid_proofs(
        bid_bytes,
        "docx",
        view=view,
        doc=doc,
        tender_criteria=criteria,
        bid_deadline=date(2026, 12, 30),
        store=store,
        run_ocr=True,
        ocr_transport=_mock_ocr_transport,
        include_ocr_pages=True,
    )
    staff = next(p for p in result["personnel"] if p["name"] == "张三")
    assert staff["location"].startswith("第四章 项目管理机构及人员社保")
    cert_locs = [
        r["location"]
        for r in result["_ocr_pages"]
        if r["doc_kind"] == "personnel_cert" and "张三" in r["redacted_text"]
    ]
    ss_locs = [
        r["location"]
        for r in result["_ocr_pages"]
        if r["doc_kind"] == "social_security" and "张三" in r["redacted_text"]
    ]
    assert cert_locs and ss_locs
    expected = list(dict.fromkeys([*cert_locs, *ss_locs]))
    assert staff["proof_locations"] == expected
    assert len(staff["proof_locations"]) >= 2


def test_estimate_harvestable_counts_pure_and_ocr_dependent():
    from company_bid.platform.standalone_bid_audit import _estimate_harvestable_counts

    proof = {
        "ocr": {"status": "completed"},
        "qualifications": [
            {"doc_label": "营业执照", "status": "pass"},
            {"doc_label": "安全生产许可证", "status": "unknown"},
            {"doc_label": "资质证书", "status": "fail"},
            {"doc_label": "   ", "status": "pass"},
        ],
        "performance": {
            "items": [
                {"title": "业绩一", "verdict": "preliminary_pass"},
                {"title": "业绩二", "verdict": "needs_review"},
                {"title": "  ", "verdict": "preliminary_pass"},
            ]
        },
        "personnel": [
            {"name": "张三", "status": "pass"},
            {"name": "李四", "status": "unknown"},
            {"name": "王五", "status": "warning"},
            {"name": "赵六", "status": "fail"},
            {"name": "", "status": "pass"},
        ],
    }
    # qualifications: 3 total (pass, unknown, fail) -> 2 recommended with OCR completed
    # performance: 2 total (preliminary_pass, needs_review) -> 1 recommended
    # personnel: 4 total (pass, unknown, warning, fail) -> pass/unknown/warning = 3 recommended
    assert _estimate_harvestable_counts(proof) == (9, 6)

    proof_no_ocr = dict(proof, ocr={"status": "skipped"})
    # unknown qualification/personnel are no longer recommended without OCR completion
    assert _estimate_harvestable_counts(proof_no_ocr) == (9, 4)
    assert _estimate_harvestable_counts(None) == (0, 0)
    assert _estimate_harvestable_counts({}) == (0, 0)
    assert _estimate_harvestable_counts("not-a-dict") == (0, 0)


def test_list_standalone_audit_cases_harvest_status_without_file_io():
    from contextlib import contextmanager as _cm
    from datetime import datetime as _dt, timezone as _tz
    from company_bid.platform.standalone_bid_audit import list_standalone_audit_cases

    now = _dt.now(_tz.utc)

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    def _proof():
        return {
            "ocr": {"status": "completed"},
            "qualifications": [
                {"doc_label": "营业执照", "status": "pass"},
                {"doc_label": "资质证书", "status": "fail"},
            ],
            "performance": {"items": [{"title": "示范业绩", "verdict": "preliminary_pass"}]},
            "personnel": [{"name": "张三", "status": "pass"}],
        }

    def _case_row(case_id, n):
        return {
            "case_id": case_id,
            "owner_user_id": "u_harvest_owner",
            "owner_username": "harvest_owner",
            "title": f"沉淀测试案件{n}",
            "tender_filename": None,
            "tender_storage_key": None,
            "tender_size_bytes": 0,
            "tender_criteria_json": {},
            "company_name_hint": "",
            "ceiling_wan": None,
            "bid_deadline_date": None,
            "created_at": now,
            "updated_at": now,
            "version_count": 1,
        }

    def _audit_row(audit_id, case_id, source_sha, proof):
        return {
            "audit_id": audit_id,
            "case_id": case_id,
            "version_no": 1,
            "uploaded_by": "u_harvest_owner",
            "original_filename": "bid.docx",
            "source_storage_key": f"audits/{audit_id}.docx",
            "source_sha256": source_sha,
            "source_size_bytes": 100,
            "refreshed_docx_key": None,
            "refreshed_docx_bytes": None,
            "refreshed_pdf_key": None,
            "refreshed_pdf_bytes": None,
            "wps_status": "skipped",
            "wps_error_reason": None,
            "page_count": None,
            "toc_entry_count": None,
            "overall_status": "pass",
            "blocker_count": 0,
            "warning_count": 0,
            "info_count": 0,
            "ceiling_wan": None,
            "bid_deadline_date": None,
            "notes": "",
            "report_json": {},
            "proof_audit_json": proof,
            "ai_review_json": None,
            "created_at": now,
        }

    cases = [
        _case_row("case_none", 1),
        _case_row("case_partial", 2),
        _case_row("case_full", 3),
        _case_row("case_resubmit", 4),
        _case_row("case_empty", 5),
    ]
    audits = {
        "case_none": _audit_row("aud_none", "case_none", "sha_none", _proof()),
        "case_partial": _audit_row("aud_partial", "case_partial", "sha_partial", _proof()),
        "case_full": _audit_row("aud_full", "case_full", "sha_full", _proof()),
        "case_resubmit": _audit_row("aud_resubmit_new", "case_resubmit", "sha_shared", _proof()),
        "case_empty": _audit_row("aud_empty", "case_empty", "sha_empty", {}),
    }
    aggregate_rows = [
        {"harvested_audit_id": "aud_partial", "harvested_source_sha": "sha_partial", "cnt": 1},
        {"harvested_audit_id": "aud_full", "harvested_source_sha": "sha_full", "cnt": 3},
        {"harvested_audit_id": "aud_resubmit_old", "harvested_source_sha": "sha_shared", "cnt": 4},
    ]

    class _Conn:
        def execute(self, sql, params=()):
            s = " ".join(str(sql).split())
            if "FROM company_material_versions" in s:
                return _Result(aggregate_rows)
            if "FROM standalone_audit_cases c" in s:
                return _Result(cases)
            if "FROM standalone_bid_audits" in s:
                return _Result([audits[params[0]]] if params[0] in audits else [])
            raise AssertionError(f"unexpected SQL: {s}")

    class _FakeDB:
        def _actor(self, conn, actor_id, lock=False):
            return {"user_id": actor_id, "username": "harvest_owner", "role": "member", "active": True}

        def _transaction(self):
            @_cm
            def _cm_ctx():
                yield _Conn()

            return _cm_ctx()

    rows = list_standalone_audit_cases(_FakeDB(), "u_harvest_owner")
    by_case = {r["case_id"]: r for r in rows}
    assert set(by_case) == {"case_none", "case_partial", "case_full", "case_resubmit", "case_empty"}

    assert by_case["case_none"]["harvest_status"] == "none"
    assert by_case["case_none"]["harvested_material_count"] == 0
    assert by_case["case_none"]["harvestable_total_count"] == 4
    assert by_case["case_none"]["harvestable_recommended_count"] == 3
    assert by_case["case_none"]["harvested_via_same_source"] is False

    assert by_case["case_partial"]["harvest_status"] == "partial"
    assert by_case["case_partial"]["harvested_material_count"] == 1
    assert by_case["case_partial"]["harvested_via_same_source"] is False

    assert by_case["case_full"]["harvest_status"] == "full"
    assert by_case["case_full"]["harvested_material_count"] == 3
    assert by_case["case_full"]["harvested_via_same_source"] is False

    assert by_case["case_resubmit"]["harvest_status"] == "full"
    assert by_case["case_resubmit"]["harvested_material_count"] == 4
    assert by_case["case_resubmit"]["harvested_via_same_source"] is True

    assert by_case["case_empty"]["harvest_status"] == "empty"
    assert by_case["case_empty"]["harvested_material_count"] == 0
    assert by_case["case_empty"]["harvestable_total_count"] == 0
    assert by_case["case_empty"]["harvested_via_same_source"] is False


def test_scoped_deepseek_automatic_retry_up_to_two_and_no_retry_on_fatal(tmp_path: Path, monkeypatch):
    from urllib.error import HTTPError
    from company_bid.platform import standalone_llm_auditor as llm

    class _SimpleOut(llm.BaseModel):
        ok: bool

    usage = {
        "prompt_tokens": 500,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 500,
        "completion_tokens": 80,
    }
    good_resp = json.dumps(
        {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
            "usage": usage,
        }
    ).encode("utf-8")
    bad_json_resp = json.dumps(
        {
            "choices": [{"finish_reason": "stop", "message": {"content": "{not-json"}}],
            "usage": usage,
        }
    ).encode("utf-8")

    # 1. Transient network error -> malformed JSON -> success on 3rd attempt (2 automatic retries)
    store1 = LocalStore(tmp_path / "retry_ok")
    attempts_1: list[int] = []

    def _flaky_then_ok(*_args):
        attempts_1.append(1)
        if len(attempts_1) == 1:
            raise OSError("transient reset")
        if len(attempts_1) == 2:
            return bad_json_resp
        return good_resp

    parsed, meta = llm._call_scoped_deepseek(
        store=store1,
        db=None,
        operation="body_semantics",
        payload={"hello": "world"},
        instructions="return ok",
        schema=_SimpleOut,
        http_caller=_flaky_then_ok,
    )
    assert parsed.ok is True
    assert len(attempts_1) == 3
    assert meta["attempts"] == 3
    assert meta["automatic_retries"] == 2
    assert meta["max_automatic_retries"] == 2
    assert meta["cost_cny"] > 0

    # 2. Persistent 503 fails after 3 attempts (initial + 2 retries)
    store2 = LocalStore(tmp_path / "retry_503")
    attempts_2: list[int] = []

    def _always_503(endpoint, *_args):
        attempts_2.append(1)
        raise HTTPError(endpoint, 503, "Service Unavailable", {}, BytesIO(b"busy"))

    with pytest.raises(llm.ScopedAuditLLMError) as exc_503:
        llm._call_scoped_deepseek(
            store=store2,
            db=None,
            operation="body_semantics",
            payload={"hello": "world"},
            instructions="return ok",
            schema=_SimpleOut,
            http_caller=_always_503,
        )
    assert len(attempts_2) == 3
    assert exc_503.value.code == "transport_failed"
    assert exc_503.value.call_meta["attempts"] == 3
    assert exc_503.value.call_meta["automatic_retries"] == 2

    # 3. Fatal 401 auth error must NOT retry
    store3 = LocalStore(tmp_path / "no_retry_401")
    attempts_3: list[int] = []

    def _always_401(endpoint, *_args):
        attempts_3.append(1)
        raise HTTPError(endpoint, 401, "Unauthorized", {}, BytesIO(b"bad key"))

    with pytest.raises(llm.ScopedAuditLLMError) as exc_401:
        llm._call_scoped_deepseek(
            store=store3,
            db=None,
            operation="body_semantics",
            payload={"hello": "world"},
            instructions="return ok",
            schema=_SimpleOut,
            http_caller=_always_401,
        )
    assert len(attempts_3) == 1
    assert exc_401.value.call_meta["attempts"] == 1
    assert exc_401.value.call_meta["automatic_retries"] == 0

    # 4. Budget exceeded blocks before any HTTP call and must NOT retry
    store4 = LocalStore(tmp_path / "no_retry_budget")
    monkeypatch.setenv("COMPANY_BID_ASSISTANT_MAX_USD", "0.000001")
    attempts_4: list[int] = []
    with pytest.raises(llm.ScopedAuditLLMError) as exc_budget:
        llm._call_scoped_deepseek(
            store=store4,
            db=None,
            operation="body_semantics",
            payload={"hello": "world"},
            instructions="return ok",
            schema=_SimpleOut,
            http_caller=lambda *_a: (attempts_4.append(1), good_resp)[1],
        )
    assert exc_budget.value.code == "assistant_budget_exceeded"
    assert attempts_4 == []
