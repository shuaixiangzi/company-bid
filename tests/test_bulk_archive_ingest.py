from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections import Counter
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from psycopg import sql
from psycopg.conninfo import make_conninfo
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.platform.archive_index import (
    active_material_rows,
    archive_documents,
    archive_overrides,
    company_archive_summary,
    package_hashes,
    package_index,
)
from company_bid.platform.bulk_archive_ingest import BulkArchiveError, _page_role, bulk_archive_ingest
from company_bid.platform.db import Database, NotFound
from company_bid.platform.library_api import install_library_routes
from company_bid.platform.library_m3 import BatchMaterialStatusRequest, Library
from company_bid.platform.semi_finished_inputs import proof_groups, verified_cards
from company_bid.platform.uploads import verified_copy
from company_bid.storage import atomic_json


@pytest.fixture
def archive_db(tmp_path):
    dsn = os.environ.get("COMPANY_BID_M3_TEST_DSN") or os.environ.get("COMPANY_BID_M2_TEST_DSN")
    if not dsn:
        pytest.skip("Set COMPANY_BID_M2_TEST_DSN to an isolated PostgreSQL test cluster.")
    assert Database(dsn).database_name.startswith(("company_bid_m2_test", "company_bid_m3_test"))
    database = f"company_bid_m2_test_archive_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        db = Database(make_conninfo(dsn, dbname=database))
        db.migrate()
        admin = db.create_user("archive-admin", "not-used-for-login", role="superadmin")["user_id"]
        member = db.create_user("archive-member", "not-used-for-login")["user_id"]
        yield Library(db, tmp_path / "store"), admin, member
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


def png(root, name, color):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 20), tuple(color.to_bytes(3, "big"))).save(path)
    return path


def pdf(root, name, pages):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    writer = Canvas(str(path), pagesize=(210, 297), invariant=True)
    for lines in pages:
        writer.setFont("STSong-Light", 12)
        for index, line in enumerate(lines):
            writer.drawString(15, 265 - index * 20, line)
        writer.showPage()
    writer.save()
    return path


def read_snapshot(library):
    with library.db._transaction() as connection:
        rows = active_material_rows(connection)
        groups, evidence = archive_documents(rows)
        overrides = archive_overrides(connection, package_hashes(groups, evidence))
    return rows, groups, evidence, overrides


@pytest.mark.parametrize(("category", "text", "filename", "role"), [
    ("performance_contract", "合同首页\n付款后应开具发票\n采购人：示例", None, "合同首页"),
    ("performance_contract", "交付条款\n发票应在收货后开具", None, "页角色待核"),
    ("performance_contract", "验收报告\n合同签章页\n甲方签章", None, "验收报告"),
    ("performance_contract", "", "04-合同签章页", "合同签章页"),
    ("performance_contract", "", "待补合同签章页", "页角色待核"),
    ("personnel_social_security", "", "02-社会保险缴费证明", "社保证明"),
    ("financial_audit", "财务报表附注\n编制说明", None, "财务报表附注"),
])
def test_auto_index_page_roles_are_conservative(category, text, filename, role):
    assert _page_role(category, text, filename) == role


def test_library_bulk_import_provenance_overrides_and_shared_snapshot(archive_db, tmp_path):
    library, admin, member = archive_db
    source, report = tmp_path / "source", tmp_path / "report"
    origin = pdf(source, "performances/项目甲/项目材料.pdf", [
        ["合同首页", "服务范围：示范业务", "付款后应开具发票"],
        ["合同签章页", "甲方：示例甲", "乙方：示例乙"],
        ["验收报告", "甲方签章"],
    ])
    acceptance = png(source, "performances/项目乙/验收报告.png", 11)
    png(source, "performances/项目丙/验收报告.png", 11)
    (acceptance.parent / "重复验收报告.png").write_bytes(acceptance.read_bytes())
    png(source, "personnel/合成人员/劳动合同.png", 12)
    png(source, "financial_audits/机构/财务报表附注.png", 13)
    png(source, "qualifications/示范证书.png", 14)
    (acceptance.parent / "损坏.png").write_bytes(b"corrupted")
    with pytest.raises(NotFound):
        bulk_archive_ingest(library, member, source, report)
    initial = bulk_archive_ingest(library, admin, source, report)
    assert initial["counts"]["created_pages"] == 8
    assert initial["counts"]["duplicate_pages_in_source"] == 1
    assert initial["failures"] == [{"path": "performances/项目乙/损坏.png", "code": "upload_unsupported_format"}]
    assert initial["summary"]["performances"] == {
        "total": 3, "with_contract_stamp": 1, "with_invoice": 0, "with_acceptance": 3, "with_award_notice": 0,
    }
    rows, groups, evidence, _ = read_snapshot(library)
    identities = {group["title"]: gid for gid, group in groups.items()}
    ids = groups[identities["项目甲"]]["evidence_ids"]
    assert [evidence[eid]["page_role"] for eid in ids] == ["合同首页、合同范围", "合同签章页", "验收报告"]
    source_digest = hashlib.sha256(origin.read_bytes()).hexdigest()
    parent_refs = [row["source_metadata"]["original"] for row in rows if row["group_title"] == "项目甲"]
    assert len(parent_refs) == 3 and {row["sha256"] for row in parent_refs} == {source_digest}
    assert library._checked_path(parent_refs[0]).read_bytes() == origin.read_bytes()
    assert len({row["artifact_id"] for row in rows if row["group_title"] in {"项目乙", "项目丙"}}) == 1
    assert (report / "archive-health.md").is_file()
    template = json.loads((report / "verified-cards.template.json").read_bytes())
    gid = identities["项目甲"]
    template["cards"][gid].update(verification_status="human_verified", review_note="已审核合同及验收原件。",
                                  owner="已核示例甲")
    reviewed = tmp_path / "reviewed-cards.json"
    atomic_json(reviewed, template)
    result = bulk_archive_ingest(library, admin, source, report, verified_cards=reviewed)
    assert result["counts"]["created_pages"] == 0 and result["counts"]["reused_pages"] == 8
    assert result["counts"]["reviewed_cards_changed"] == 1
    assert result["summary"]["by_verification_status"] == {"auto_indexed": 5, "human_verified": 1}
    assert bulk_archive_ingest(library, admin, source, report, verified_cards=reviewed)["counts"]["reviewed_cards_changed"] == 0

    project = library.db.create_project(member, "合成项目")
    with verified_copy(origin, "采购.pdf", library.temporary_root, max_bytes=library.max_upload_bytes,
                       expected_sha256=source_digest) as incoming:
        tender = library.add_input(member, project["project_id"], incoming, "tender")
    with library.db._transaction() as connection:
        frozen = library.freeze_for_run(connection, member, project["project_id"], tender["input_id"],
                                        with_archive_cards=True)
    assert frozen.initial_input["platform_archive_cards"][gid]["owner"] == "已核示例甲"
    manifest = frozen.initial_input["manifest"]
    assert len([a for a in manifest["attachments"] if a.get("bundle_id") == identities["项目乙"]]) == 1
    written_page_roles = ["合同首页", "合同签章页", "验收报告"]
    for attachment, role in zip((a for a in manifest["attachments"] if a.get("bundle_id") == gid),
                                written_page_roles, strict=True):
        assert role in attachment["description"]
        assert sum(other in attachment["description"] for other in written_page_roles) == 1
    runner_groups, runner_images = proof_groups(manifest["sources"], manifest["attachments"])
    runner_cards = verified_cards(frozen.initial_input["platform_archive_cards"], runner_groups, runner_images)
    assert runner_cards[gid]["owner"] == "已核示例甲"
    assert [image["sha256"] for image in runner_images if image["group_id"] == gid] == runner_cards[gid]["source_sha256"]
    template["cards"][gid]["source_sha256"].reverse()
    atomic_json(reviewed, template)
    with pytest.raises(BulkArchiveError, match="ordered page hashes"):
        bulk_archive_ingest(library, admin, source, report, verified_cards=reviewed)

    create_extra = png(source, "performances/项目甲/附页.png", 15)
    assert create_extra.exists()
    bulk_archive_ingest(library, admin, source, report)
    current = company_archive_summary(library, member)
    assert current["by_verification_status"] == {"auto_indexed": 6}
    assert frozen.initial_input["platform_archive_cards"][gid]["verification_status"] == "human_verified"
    api = FastAPI()

    def member_auth():
        return {"user_id": member}

    install_library_routes(api, library, member_auth)
    with TestClient(api) as client:
        response = client.get("/company/archive-summary")
        assert response.status_code == 200 and response.json() == current
        private_markers = [str(origin), origin.name, source_digest, gid, "已核示例甲",
                           *[row["sha256"] for row in rows]]
        disclosure = any(marker in response.text for marker in private_markers)
        assert not disclosure
        active_rows, _, _, _ = read_snapshot(library)
        library.batch_update_status(admin, BatchMaterialStatusRequest.model_validate({
            "status": "inactive",
            "items": [{"material_id": row["material_id"], "expected_version": row["version"]} for row in active_rows],
        }))
        empty_response = client.get("/company/archive-summary")
        assert empty_response.status_code == 200 and empty_response.json()["total_groups"] == 0
        assert not any(marker in empty_response.text for marker in private_markers)

    denied = FastAPI()

    def anonymous():
        raise HTTPException(401)

    install_library_routes(denied, library, anonymous)
    with TestClient(denied) as client:
        anonymous_response = client.get("/company/archive-summary")
        assert anonymous_response.status_code == 401
    evidence_report = os.environ.get("COMPANY_BID_ARCHIVE_MEMBER_EVIDENCE")
    if evidence_report:
        atomic_json(Path(evidence_report), {
            "source": "synthetic archive in isolated PostgreSQL",
            "request": "GET /company/archive-summary",
            "active_archive_member": {"status": response.status_code, "response": response.json()},
            "empty_archive_member": {"status": empty_response.status_code, "response": empty_response.json()},
            "anonymous_status": anonymous_response.status_code,
            "original_file_paths_names_hashes_and_review_values_omitted": not disclosure,
        })


def test_bulk_archive_1200_performances_50_personnel_real_postgres(archive_db, tmp_path):
    library, admin, _ = archive_db
    source, report = tmp_path / "source", tmp_path / "report"
    image_count = 0
    expected = Counter()
    for number in range(1, 1201):
        folder = f"performances/合成项目 PERF{number:04d} 管道检测"
        roles = ["合同首页", "合同签章页" if number % 3 else "验收报告"]
        expected["stamp"] += number % 3 != 0
        expected["acceptance"] += number % 3 == 0
        if number % 4 == 0:
            roles.append("增值税专用发票")
            expected["invoice"] += 1
        if number % 7 == 0:
            roles.append("中标通知书")
            expected["award"] += 1
        for position, role in enumerate(roles, 1):
            image_count += 1
            png(source, f"{folder}/{position:02d}-{role}.png", image_count)
    for number in range(1, 51):
        folder = f"personnel/合成人员 PERSON{number:02d}"
        roles = ["劳动合同", "社会保险缴费证明" if number % 5 else "职业证书"]
        expected["social_security"] += number % 5 != 0
        for position, role in enumerate(roles, 1):
            image_count += 1
            png(source, f"{folder}/{position:02d}-{role}.png", image_count)

    timed = []
    results = []
    for _ in range(2):
        started = perf_counter()
        results.append(bulk_archive_ingest(library, admin, source, report))
        timed.append(perf_counter() - started)
    first, second = results
    assert first["counts"]["created_pages"] == image_count and not first["failures"]
    assert second["counts"]["reused_pages"] == image_count and second["counts"]["created_pages"] == 0
    assert second["summary"] == first["summary"]
    assert first["summary"]["performances"] == {
        "total": 1200, "with_contract_stamp": expected["stamp"], "with_invoice": expected["invoice"],
        "with_acceptance": expected["acceptance"], "with_award_notice": expected["award"],
    }
    assert first["summary"]["personnel"] == {
        "total": 50, "with_recent_social_security": expected["social_security"], "with_labor_contract": 50,
    }
    assert len(first["missing"]["contract_stamp"]) == 1200 - expected["stamp"]
    assert len(first["missing"]["invoice"]) == 1200 - expected["invoice"]
    assert len(first["missing"]["social_security"]) == 50 - expected["social_security"]
    rows, groups, evidence, overrides = read_snapshot(library)
    assert len(rows) == image_count and len(groups) == 1250
    built_started = perf_counter()
    index = package_index(groups, evidence, overrides)
    index_ms = (perf_counter() - built_started) * 1000
    samples = []
    correct = 0
    for number in range(1, 121, 2):
        expected_code = f"PERF{number:04d}"
        started = perf_counter()
        query = index.search_performances(query=expected_code, limit=1)
        samples.append((perf_counter() - started) * 1000)
        correct += expected_code in query["items"][0]["title"]
    for number in range(1, 51):
        expected_code = f"PERSON{number:02d}"
        started = perf_counter()
        query = index.search_personnel(query=expected_code, limit=1)
        samples.append((perf_counter() - started) * 1000)
        correct += expected_code in query["items"][0]["person_name"]
    assert correct == len(samples)
    assert index.search_performances(query="PERF0003", require_contract_stamp=True)["needs_verification_total"] == 1
    assert index.search_personnel(query="PERSON05", require_social_security=True)["needs_verification_total"] == 1
    assert index.search_performances(query="PERF0003", require_contract_stamp=True, filter_mode="strict")["total"] == 0
    assert index.search_personnel(query="PERSON05", require_social_security=True, filter_mode="strict")["total"] == 0
    p95 = quantiles(samples, n=100, method="inclusive")[94]
    benchmark = {
        "storage": "isolated PostgreSQL",
        "performance_packages": 1200,
        "personnel_packages": 50,
        "created_pages": first["counts"]["created_pages"],
        "reused_on_second_import": second["counts"]["reused_pages"],
        "created_on_second_import": second["counts"]["created_pages"],
        "first_import_seconds": timed[0], "second_import_seconds": timed[1], "index_build_ms": index_ms,
        "queries": len(samples), "top1_correct": correct,
        "query_ms": {"min": min(samples), "p50": median(samples), "p95": p95, "max": max(samples)},
        "expected_role_totals": dict(expected), "matched_role_totals": first["summary"],
    }
    output = os.environ.get("COMPANY_BID_ARCHIVE_BENCHMARK_REPORT")
    if output:
        target = Path(output)
        archived_reports = target.parent / "archive-bulk-benchmark-reports"
        archived_reports.mkdir(parents=True, exist_ok=True)
        for filename in ("archive-health.json", "archive-health.md", "package-cards.json", "verified-cards.template.json"):
            shutil.copyfile(report / filename, archived_reports / filename)
        atomic_json(target, benchmark)
    print(json.dumps(benchmark, ensure_ascii=False))
    assert max(samples) < 50
