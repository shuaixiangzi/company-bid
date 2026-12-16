"""Tests for smart corporate contract drive sync (triage, dedup, Excel ledger, lazy PDF)
and large-archive maintenance APIs (facets, package card edit/verify, PDF page role tagging,
monthly social security update, and whitelisted HTTP drive sync).
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from company_bid.platform.archive_entities import entity_id_for
from company_bid.platform.contract_drive_sync import (
    apply_contract_drive_sync,
    discover_contract_folders,
    load_contract_ledger,
    preview_contract_drive_sync,
    triage_contract_folder,
)
from company_bid.platform.library_m3 import Library
from scripts.generate_sim_archive_drive import (
    _create_showcase_23_103,
    _make_fast_text_pdf,
    write_simple_xlsx,
)
from test_archive_assistant_export import _png, _source, actors  # noqa: F401
from test_m2_platform import platform, web  # noqa: F401


def _build_mini_drive(root: Path) -> tuple[Path, Path]:
    scan = root / "2012年开始合同扫描件"
    y2023 = scan / "2023年合同扫描件"
    y2024 = scan / "2024年合同扫描件"
    y2021 = scan / "2021年合同扫描件"
    tank = scan / "储罐合同"
    clutter_top = root / "备货单"
    change_dir = scan / "变更申请单"
    for d in (y2023, y2024, y2021, tank, clutter_top, change_dir):
        d.mkdir(parents=True, exist_ok=True)
    write_simple_xlsx(clutter_top / "备货单总表.xlsx", "备货单", [["序号", "物料"], [1, "桩"]])
    (change_dir / "变更单.pdf").write_bytes(_make_fast_text_pdf([["Change"]]))

    # 1) Full 23-103 replica (hot, 2023)
    sc = _create_showcase_23_103(y2023)

    # 2) HT-24-01 (hot, 2024, missing invoice initially)
    c24 = y2024 / "HT-24-01" / "合同"
    c24.mkdir(parents=True, exist_ok=True)
    (c24 / "HT-24-01_合同扫描件.pdf").write_bytes(_make_fast_text_pdf([
        ["Contract HT-24-01 Cover"],
        ["Contract HT-24-01 Scope"],
        ["Contract HT-24-01 Signature"],
    ]))
    # Duplicate page jpg next to PDF
    tiny = BytesIO()
    Image.new("RGB", (30, 40), "white").save(tiny, format="JPEG")
    (c24 / "HT-24-01合同扫描件_页面_001.jpg").write_bytes(tiny.getvalue())

    # 3) Special topic HT-24-CG01 (hot, 2024)
    cg = tank / "HT-24-CG01"
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "HT-24-CG01_合同扫描件.pdf").write_bytes(_make_fast_text_pdf([["Tank Contract CG01"]]))
    (cg / "HT-24-CG01_验收报告.pdf").write_bytes(_make_fast_text_pdf([["Acceptance CG01"]]))

    # 4) Cold legacy contract 2021 (no ledger row -> folder-only)
    c21 = y2021 / "HT-21-05"
    c21.mkdir(parents=True, exist_ok=True)
    (c21 / "HT-21-05_合同扫描件.pdf").write_bytes(_make_fast_text_pdf([["Legacy 2021 Contract"]]))
    inv21 = c21 / "HT-21-05发票¥285000"
    inv21.mkdir(parents=True, exist_ok=True)
    (inv21 / "发票.pdf").write_bytes(_make_fast_text_pdf([["Invoice 2021"]]))

    # Ledger with 3 matched + 1 ledger-only
    ledger = root / "合同统计" / "合同台账.xlsx"
    write_simple_xlsx(
        ledger,
        "合同统计",
        [
            ["序号", "合同编号", "简码", "项目名称", "甲方/业主", "合同金额(元)", "签订日期", "项目经理", "专业范围"],
            [1, sc["contract_code"], sc["short_code"], sc["title"], sc["client"], sc["amount_yuan"], sc["sign_date"], sc["pm"], sc["scope"]],
            [2, "HT-24-01", "", "西北管网2024阴保改造项目", "国家管网集团西北分公司", 1850000, "2024-05-12", "陈海涛", "阴极保护整改"],
            [3, "HT-24-CG01", "", "原油储罐罐底阳极床工程", "中国石化管道储运有限公司", 960000, "2024-08-20", "周建明", "储罐场站阴保"],
            [4, "HT-26-99", "", "尚未归档的新合同", "国家管网集团", 500000, "2026-12-01", "林志远", "管道检测"],
        ],
    )
    return root, ledger


def test_drive_discovery_triage_dedup_and_ledger_unit(tmp_path):
    drive_root, ledger_path = _build_mini_drive(tmp_path / "sim-drive")
    lookup, records, meta = load_contract_ledger(ledger_path)
    assert len(records) == 4
    assert meta["amount_unit"] == "yuan"
    assert lookup["23-103"].contract_code == "HT-2303C0103"
    assert lookup["HT-24-CG01"].amount_wan == pytest.approx(96.0)

    discovered = discover_contract_folders(drive_root)
    names = sorted(p.name for p, _ in discovered)
    assert names == ["23-103", "HT-21-05", "HT-24-01", "HT-24-CG01"]

    preview = preview_contract_drive_sync(
        drive_root, ledger_path=ledger_path, hot_since_year=2023, report_dir=tmp_path / "reports"
    )
    c = preview["counts"]
    assert c["discovered_contracts"] == 4
    assert c["hot_contracts"] == 3
    assert c["cold_contracts"] == 1
    assert c["matched_with_ledger"] == 3
    assert c["folder_only_no_ledger"] == 1
    assert c["ledger_only_no_folder"] == 1
    # 23-103: 10 dup page exports + HT-24-01: 1 dup page export = 11
    assert c["skipped_duplicate_page_exports"] == 11
    # 23-103: 4 twin jpg + 1 竣工报告_00.png = 5
    assert c["skipped_twin_images"] == 5
    # 23-103: 4 备货单 + 二次报价单 + 竣工文件1 + 竣工文件2 + 财务结算 + 回签单 = 9
    assert c["skipped_clutter_files"] == 9
    assert (tmp_path / "reports" / "sync-preview.json").is_file()
    assert (tmp_path / "reports" / "sync-preview.md").is_file()

    # Verify HT-21-05 got invoice folder amount hint 28.5 wan when not in ledger
    triaged_21 = next(t for t in preview["_triaged"] if t.contract_code == "HT-21-05")
    assert triaged_21.amount_wan == pytest.approx(28.5)
    assert triaged_21.amount_source == "invoice_folder_hint"
    assert triaged_21.tier == "cold"


def test_maintenance_models_merge_flags_security_and_routes_unit(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from pydantic import ValidationError
    from company_bid.platform.archive_entities import (
        FLAG_CONTRACT_STAMP,
        _extract_contract_code,
        _merge_entity_rows,
    )
    from company_bid.platform.library_api import (
        PdfPageRolesUpdateRequest,
        _resolve_within_allowed_roots,
        install_library_routes,
    )
    from company_bid.platform.library_m3 import PackageCardUpdateRequest
    from company_bid.platform.uploads import LibraryProblem

    # 1. Bare HT contract code extraction
    assert _extract_contract_code({}, "HT-24-01 西北管网阴保项目") == "HT-24-01"
    assert _extract_contract_code({}, "HT-24-CG03 储罐底板改造") == "HT-24-CG03"
    assert _extract_contract_code({"contract_code": "HT-2303C0103"}, "无编号标题") == "HT-2303C0103"

    # 2. _merge_entity_rows incorporates extra_page_roles from lazy PDF tags
    sample_row = {
        "material_id": "a" * 32,
        "version": 1,
        "name": "合同扫描件.pdf",
        "filename": "合同扫描件.pdf",
        "format": "pdf",
        "sha256": "1" * 64,
        "status": "active",
        "group_key": "ht-24-01",
        "group_title": "HT-24-01 示范项目",
        "tags": [],
        "valid_from": None,
        "valid_through": None,
        "structured_facts": {
            "contract_code": "HT-24-01",
            "client_name": "国家管网集团",
            "signed_year": "2024",
            "contract_amount_wan": 120.0,
            "page_role": "合同扫描件",
        },
        "source_metadata": {"basis": "contract_drive_sync", "verification_status": "auto_indexed"},
    }
    merged_without = _merge_entity_rows("performance_contract", "ht-24-01", [sample_row])
    assert "contract_stamp" in merged_without["missing_flags"]
    assert not (merged_without["evidence_flags_mask"] & FLAG_CONTRACT_STAMP)

    merged_with = _merge_entity_rows(
        "performance_contract", "ht-24-01", [sample_row], extra_page_roles=["合同首页", "合同签章页"]
    )
    assert "contract_stamp" not in merged_with["missing_flags"]
    assert merged_with["evidence_flags_mask"] & FLAG_CONTRACT_STAMP

    # 3. PackageCardUpdateRequest validation
    card = PackageCardUpdateRequest(
        title="HT-24-01 已核定标题",
        verification_status="human_verified",
        review_note="已核对原件",
        structured_facts={"contract_code": "HT-24-01", "contract_amount_wan": 188.5, "client_name": ""},
    )
    assert card.structured_facts == {"contract_code": "HT-24-01", "contract_amount_wan": 188.5, "client_name": None}

    with pytest.raises(ValidationError):
        PackageCardUpdateRequest(review_note="仅备注无任何字段修改")
    with pytest.raises(ValidationError):
        PackageCardUpdateRequest(structured_facts={"unsupported_key": "x"})
    with pytest.raises(ValidationError):
        PdfPageRolesUpdateRequest(document_id="doc-1", pages=[])

    # 4. Whitelisted sync root security checks
    allowed = tmp_path / "allowed"
    sub = allowed / "2024年合同扫描件"
    outside = tmp_path / "outside"
    sub.mkdir(parents=True)
    outside.mkdir(parents=True)
    ledger_file = allowed / "台账.xlsx"
    ledger_file.write_bytes(b"placeholder")

    monkeypatch.delenv("COMPANY_BID_SYNC_ALLOWED_ROOTS", raising=False)
    with pytest.raises(LibraryProblem) as exc_unconf:
        _resolve_within_allowed_roots(str(sub), expect_dir=True)
    assert exc_unconf.value.code == "sync_root_not_configured"

    monkeypatch.setenv("COMPANY_BID_SYNC_ALLOWED_ROOTS", str(allowed))
    assert _resolve_within_allowed_roots(str(sub), expect_dir=True) == sub.resolve()
    assert _resolve_within_allowed_roots(str(ledger_file), expect_dir=False) == ledger_file.resolve()

    with pytest.raises(LibraryProblem) as exc_out:
        _resolve_within_allowed_roots(str(outside), expect_dir=True)
    assert exc_out.value.code == "sync_path_forbidden"

    with pytest.raises(LibraryProblem) as exc_rel:
        _resolve_within_allowed_roots("relative/path", expect_dir=True)
    assert exc_rel.value.code == "sync_path_forbidden"

    # 5. FastAPI route registration & OpenAPI generation check
    app = FastAPI()
    install_library_routes(app, SimpleNamespace(), lambda: {"user_id": "0" * 32, "role": "superadmin"})
    paths = set(app.openapi()["paths"].keys())
    expected_paths = {
        "/company/entities",
        "/company/entities/facets",
        "/company/entities/{entity_id}/card",
        "/company/entities/{entity_id}/pages/roles",
        "/company/personnel-groups/{group_key}/social-security",
        "/company/archive/drive-sync/roots",
        "/company/archive/drive-sync/preview",
        "/company/archive/drive-sync/apply",
    }
    assert expected_paths <= paths


def test_drive_sync_incremental_maintenance_apis_end_to_end(actors, tmp_path, monkeypatch):
    db, store_root, _, (admin_user, admin), (member_user, member) = actors
    library = Library(db, store_root / "store")
    drive_root, ledger_path = _build_mini_drive(tmp_path / "sim-drive")

    # 1. Verify HTTP drive-sync rejects when COMPANY_BID_SYNC_ALLOWED_ROOTS is unset
    monkeypatch.delenv("COMPANY_BID_SYNC_ALLOWED_ROOTS", raising=False)
    roots_unconfigured = admin.get("/company/archive/drive-sync/roots")
    assert roots_unconfigured.status_code == 200
    assert roots_unconfigured.json()["configured"] is False
    denied = admin.post("/company/archive/drive-sync/preview", json={"source_path": str(drive_root)})
    assert denied.status_code == 403

    # 2. Configure allowed root -> test HTTP roots, path-escape block, member block, preview & apply
    monkeypatch.setenv("COMPANY_BID_SYNC_ALLOWED_ROOTS", str(drive_root))
    assert member.get("/company/archive/drive-sync/roots").status_code == 404
    roots_ok = admin.get("/company/archive/drive-sync/roots").json()
    assert roots_ok["configured"] is True
    assert str(ledger_path.resolve()) in roots_ok["roots"][0]["ledgers"]

    escape_resp = admin.post("/company/archive/drive-sync/preview", json={"source_path": str(tmp_path)})
    assert escape_resp.status_code == 403

    prev_resp = admin.post("/company/archive/drive-sync/preview", json={
        "source_path": str(drive_root),
        "ledger_path": str(ledger_path),
        "hot_since_year": 2023,
    })
    assert prev_resp.status_code == 200, prev_resp.text
    assert prev_resp.json()["counts"]["new_files_to_import"] == 12

    apply_resp = admin.post("/company/archive/drive-sync/apply", json={
        "source_path": str(drive_root),
        "ledger_path": str(ledger_path),
        "hot_since_year": 2023,
    })
    assert apply_resp.status_code == 200, apply_resp.text
    adata = apply_resp.json()
    assert adata["apply_counts"]["created_files"] == 12
    assert adata["apply_counts"]["touched_contracts"] == 4

    # 3. Verify facets & server-side entity filtering
    facets = admin.get("/company/entities/facets?hot_since_year=2023").json()
    assert facets["totals"]["active"] == 4
    assert facets["performance_tiers"]["hot"] == 3
    assert facets["performance_tiers"]["cold"] == 1
    assert facets["by_verification_status"].get("auto_indexed", 0) == 3
    assert facets["by_verification_status"].get("scanned_raw", 0) == 1

    cold_list = member.get("/company/entities?category=performance_contract&verification_status=scanned_raw").json()
    assert [i["contract_code"] for i in cold_list["items"]] == ["HT-21-05"]

    # 4. Lazy PDF key-page role tagging on HT-24-01 (3-page PDF, originally missing contract_stamp)
    ht24_eid = entity_id_for("performance_contract", "ht-24-01")
    pages_before = admin.get(f"/company/entities/{ht24_eid}/pages").json()
    assert len(pages_before["items"]) == 3
    doc_id = pages_before["items"][0]["document_id"]

    tag_resp = admin.patch(f"/company/entities/{ht24_eid}/pages/roles", json={
        "document_id": doc_id,
        "pages": [
            {"page_no": 1, "page_role": "合同首页"},
            {"page_no": 3, "page_role": "合同签章页"},
        ],
    })
    assert tag_resp.status_code == 200, tag_resp.text
    tagged = tag_resp.json()
    assert "contract_stamp" not in tagged["entity"]["missing_flags"]
    assert tagged["key_pages"] == [1, 3]
    p3 = next(p for p in tagged["pages"] if p["page_no"] == 3)
    assert p3["page_role"] == "合同签章页"

    # 5. Package-level card edit & human verification on HT-24-01
    card_resp = admin.patch(f"/company/entities/{ht24_eid}/card", json={
        "title": "HT-24-01 西北管网2024阴保改造项目（已核定）",
        "verification_status": "human_verified",
        "review_note": "已对照合同扫描件核验金额与签章页",
        "structured_facts": {
            "contract_amount_wan": 186.5,
            "has_contract_stamp": True,
        },
    })
    assert card_resp.status_code == 200, card_resp.text
    ent_after = card_resp.json()["entity"]
    assert ent_after["verification_status"] == "human_verified"
    assert ent_after["amount_wan"] == pytest.approx(186.5)
    assert ent_after["title"] == "HT-24-01 西北管网2024阴保改造项目（已核定）"

    # Verify page 3 manual role tag was NOT wiped by subsequent card edit!
    pages_after_edit = admin.get(f"/company/entities/{ht24_eid}/pages").json()
    assert next(p for p in pages_after_edit["items"] if p["page_no"] == 3)["page_role"] == "合同签章页"

    # 6. Incremental sync: drop a late invoice into HT-24-01 -> appends invoice, reuses old 12, preserves human_verified!
    late_inv_dir = drive_root / "2012年开始合同扫描件" / "2024年合同扫描件" / "HT-24-01" / "发票"
    late_inv_dir.mkdir(parents=True, exist_ok=True)
    (late_inv_dir / "HT-24-01_补开发票.pdf").write_bytes(_make_fast_text_pdf([["Late VAT Invoice HT-24-01"]]))

    resync = apply_contract_drive_sync(
        library, admin_user["user_id"], drive_root, ledger_path=ledger_path, hot_since_year=2023
    )
    assert resync["apply_counts"]["created_files"] == 1
    assert resync["apply_counts"]["reused_files"] == 12
    assert resync["apply_counts"]["preserved_verified_contracts"] == 1

    # HT-24-01 keeps its human-verified title & amount AND now has invoice flag!
    ht24_now = admin.get("/company/entities?keyword=HT-24-01").json()["items"][0]
    assert ht24_now["title"] == "HT-24-01 西北管网2024阴保改造项目（已核定）"
    assert ht24_now["amount_wan"] == pytest.approx(186.5)
    assert "invoice" not in ht24_now["missing_flags"]

    # 7. One-step monthly social security update (uploads new SS, archives old SS, keeps cert active!)
    cert_mat = _source(
        admin,
        key="person-zhao",
        title="赵文博 · 人员资质",
        name="赵文博-CP3证.png",
        data=_png("blue"),
        category="personnel_social_security",
        facts={
            "person_name": "赵文博",
            "certificate_name": "AMPP NACE CP3",
            "certificate_level": "CP3",
            "page_role": "执业/专业证书",
            "employment_status": "active",
            "dispatch_status": "available",
        },
    )
    old_ss = _source(
        admin,
        key="person-zhao",
        title="赵文博 · 人员资质",
        name="赵文博-社保证明(2026-01至2026-06).png",
        data=_png("yellow"),
        category="personnel_social_security",
        facts={
            "person_name": "赵文博",
            "page_role": "社保证明",
            "has_social_security": True,
            "social_security_period": "2026-01至2026-06",
            "employment_status": "active",
            "dispatch_status": "available",
        },
    )
    ss_resp = admin.post(
        "/company/personnel-groups/person-zhao/social-security",
        data={"metadata": json.dumps({
            "social_security_period": "2026-07至2026-12",
            "deactivate_previous": True,
            "source_note": "12月社保更新",
        })},
        files={"file": ("赵文博_社保_2026下半年.png", _png("green"), "image/png")},
    )
    assert ss_resp.status_code == 201, ss_resp.text
    ss_body = ss_resp.json()
    assert ss_body["normalized_period"] == "2026-07至2026-12"
    assert ss_body["deactivated_count"] == 1
    assert ss_body["deactivated_material_ids"] == [old_ss["material_id"]]

    # Verify old SS became inactive while certificate stayed active
    old_ss_detail = admin.get(f"/company/materials/{old_ss['material_id']}").json()
    cert_detail = admin.get(f"/company/materials/{cert_mat['material_id']}").json()
    assert old_ss_detail["status"] == "inactive"
    assert cert_detail["status"] == "active"
