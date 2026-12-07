"""Unit tests for company credential recall: archive summary catalog, category filtering, and guardrail."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from pathlib import Path

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from experiments.deepseek_harness import guardrail, knowledge


def _make_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = Canvas(buf, pagesize=(400, 400))
    y = 360
    for line in lines:
        c.drawString(20, y, line)
        y -= 20
    c.showPage()
    c.save()
    return buf.getvalue()


def _make_png(color=(30, 80, 150)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def large_archive_env(tmp_path, monkeypatch):
    """Build a manifest with 15 performances + 10 personnel BEFORE 6 qualification certs (mirroring pagination trap)."""
    def save(name: str, raw: bytes) -> dict:
        p = tmp_path / name
        p.write_bytes(raw)
        return {"path": str(p), "sha256": hashlib.sha256(raw).hexdigest()}

    png = save("img.png", _make_png())
    pdf = save("tender.pdf", _make_pdf(["Qualification requirement: ISO 9001, ISO 14001, ISO 45001, Design cert."]))
    facts = save("facts.json", json.dumps([], ensure_ascii=False).encode("utf-8"))
    ocr = save("ocr.json", json.dumps([], ensure_ascii=False).encode("utf-8"))

    groups = []
    evidence = []
    # Put performances & personnel FIRST in manifest order to reproduce the tail-pagination trap
    for i in range(1, 16):
        gid = f"G-perf-{i:02d}"
        eid = f"E-perf-{i:02d}"
        groups.append({"group_id": gid, "category": "performance_contract", "title": f"管道项目{i}", "evidence_ids": [eid]})
        evidence.append({**png, "evidence_id": eid, "source_id": eid, "group_id": gid, "title": f"管道项目{i}",
                         "description": f"合同首页 管道项目{i}", "category": "performance_contract", "page_index": 1, "mime_type": "image/png"})
    for i in range(1, 11):
        gid = f"G-pers-{i:02d}"
        eids = [f"E-pers-{i:02d}-1", f"E-pers-{i:02d}-2"]
        groups.append({"group_id": gid, "category": "personnel_social_security", "title": f"员工{i} · 人员资质", "evidence_ids": eids})
        for pno, eid in enumerate(eids, 1):
            evidence.append({**png, "evidence_id": eid, "source_id": eid, "group_id": gid, "title": f"员工{i} · 人员资质",
                             "description": f"套包：员工{i} · 人员资质 | 证书名称：职称证书", "category": "personnel_social_security",
                             "page_index": pno, "mime_type": "image/png"})

    # Core company credentials at the VERY END of manifest
    core_specs = [
        ("G-lic", "business_license", "营业执照", "营业执照副本"),
        ("G-q1", "qualification_certificate", "防腐蚀施工资质证书", "证书名称：防腐蚀施工资质证书 | 资质/职称等级：壹级"),
        ("G-q2", "qualification_certificate", "中国腐蚀控制资质证书", "证书名称：中国腐蚀控制资质证书 | 资质/职称等级：壹级"),
        ("G-q3", "qualification_certificate", "中国腐蚀控制设计资格证书", "证书名称：中国腐蚀控制设计资格证书 | 资质/职称等级：D1类"),
        ("G-q4", "qualification_certificate", "中国腐蚀控制安全证书", "证书名称：中国腐蚀控制安全证书"),
        ("G-iso9", "qualification_certificate", "ISO 9001 质量管理体系认证证书", "ISO 9001 质量管理体系认证证书"),
        ("G-iso14", "qualification_certificate", "ISO 14001 环境管理体系认证证书", "ISO 14001 环境管理体系认证证书"),
        ("G-iso45", "qualification_certificate", "ISO 45001 职业健康安全管理体系认证证书", "ISO 45001 职业健康安全管理体系认证证书"),
        ("G-aud24", "financial_audit", "2024 年度财务审计报告", "2024 年度财务审计报告"),
    ]
    for gid, cat, title, desc in core_specs:
        eid = f"E-{gid}"
        groups.append({"group_id": gid, "category": cat, "title": title, "evidence_ids": [eid]})
        evidence.append({**png, "evidence_id": eid, "source_id": eid, "group_id": gid, "title": title,
                         "description": desc, "category": cat, "page_index": 1, "mime_type": "image/png"})

    manifest = {"schema_version": 1, "pdf": {**pdf, "source_id": "T1", "title": "tender.pdf"},
                "docx": [], "groups": groups, "evidence": evidence, "facts": facts, "ocr": ocr}
    m_bind = save("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setenv("DSH_BID_MANIFEST", m_bind["path"])
    knowledge._loaded.cache_clear()
    return Path(m_bind["path"])


def _call(name: str, **args) -> dict:
    return json.loads(knowledge.call(name, args)[0]["text"])


def test_archive_summary_sources_list_and_company_search_expose_all_qualifications(large_archive_env):
    # 1. bid_company_archive_summary immediately returns ALL core credentials without pagination
    summary = _call("bid_company_archive_summary")
    assert summary["core_credentials_total"] == 9
    cred_ids = [c["group_id"] for c in summary["core_credentials"]]
    assert set(cred_ids) == {"G-lic", "G-q1", "G-q2", "G-q3", "G-q4", "G-iso9", "G-iso14", "G-iso45", "G-aud24"}
    assert "core_credentials" in summary["archive_scope_note"]

    # 2. bid_sources_list(scope="company") puts licenses/qualifications/audits on PAGE 1 (default limit=12)
    page1 = _call("bid_sources_list", scope="company")
    page1_ids = [item["group_id"] for item in page1["items"]]
    for gid in ("G-lic", "G-q1", "G-q2", "G-q3", "G-q4", "G-iso9", "G-iso14", "G-iso45", "G-aud24"):
        assert gid in page1_ids

    # 3. bid_sources_list supports category filter
    only_quals = _call("bid_sources_list", scope="company", category="qualification_certificate")
    assert only_quals["total"] == 7
    assert all(item["category"] == "qualification_certificate" for item in only_quals["items"])

    # 4. bid_company_search(query="资质") no longer gets buried behind 20 personnel pages
    hits = _call("bid_company_search", query="资质")
    top_cats = [item["category"] for item in hits["items"][:3]]
    assert all(cat == "qualification_certificate" for cat in top_cats)

    # 5. bid_company_search supports explicit category filter
    iso_hits = _call("bid_company_search", query="管理体系", category="qualification_certificate")
    assert {item["group_id"] for item in iso_hits["items"]} == {"G-iso9", "G-iso14", "G-iso45"}


def test_guardrail_rejects_false_missing_credential_claim_without_false_positives(large_archive_env):
    lk = knowledge._knowledge(large_archive_env)
    bad_docs = {
        "bid": [
            ("ch7", [
                {"type": "group", "group_id": "G-q1"},
                {"type": "p", "text": (
                    "本次库内已见防腐蚀施工资质证书（壹级）；上述中国腐蚀控制设计资格证书、"
                    "高新技术企业证书及质量/职业健康安全/环境管理体系认证证书本次库内未见。"
                )},
            ])
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings = []
    guardrail._check_missed_archive_credentials(bad_docs, lk, findings)
    assert len(findings) == 1
    assert findings[0]["rule"] == "archive_credential_falsely_reported_missing"
    assert guardrail.rule_tier("archive_credential_falsely_reported_missing") == "soft_high_risk"
    issue = findings[0]["issue"]
    assert "中国腐蚀控制设计资格证书" in issue
    assert "ISO 9001" in issue and "ISO 14001" in issue and "ISO 45001" in issue
    # Must NOT falsely match 中国腐蚀控制安全证书 (from distant "职业健康安全") or genuinely absent 高新技术企业证书
    assert "安全证书" not in issue
    assert "高新技术" not in issue

    # Once mounted and only genuinely absent cert (高新技术企业证书) is reported missing -> 0 findings!
    good_docs = {
        "bid": [
            ("ch7", [
                {"type": "group", "group_id": "G-q1"},
                {"type": "group", "group_id": "G-q2"},
                {"type": "group", "group_id": "G-q3"},
                {"type": "group", "group_id": "G-iso9"},
                {"type": "group", "group_id": "G-iso14"},
                {"type": "group", "group_id": "G-iso45"},
                {"type": "p", "text": "高新技术企业证书本次库内未见，请经办补齐扫描件。"},
                {"type": "p", "text": "2024年度财务审计报告附注及审计机构营业执照本次库内未见。"},
            ])
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    good_findings = []
    guardrail._check_missed_archive_credentials(good_docs, lk, good_findings)
    assert good_findings == []


def test_real_local_run_2ef5a75e_catches_missed_qualifications():
    root = Path(__file__).resolve().parents[2] / ".local" / "local-try" / "store" / "dsh" / "2ef5a75ea43fc67cf29c5244"
    manifest = root / "manifest.private.local.json"
    db = root / "draft" / "draft.sqlite"
    if not manifest.exists() or not db.exists():
        pytest.skip("local-try sample draft 2ef5a75e not present")
    lk = knowledge._knowledge(manifest)
    conn = sqlite3.connect(str(db))
    docs: dict[str, list] = {"bid": [], "issues": []}
    for role, key, body in conn.execute("SELECT role, key, body FROM chapters ORDER BY position"):
        parsed = json.loads(body)
        blocks = parsed.get("blocks", parsed) if isinstance(parsed, dict) else parsed
        docs.setdefault(role, []).append((key, blocks))
    conn.close()

    res = guardrail.verify_semi_finished(manifest, docs, root, "2ef5a75e")
    assert res["passed"] is False
    missed = [f for f in res["findings"] if f["rule"] == "archive_credential_falsely_reported_missing"]
    assert len(missed) == 1
    for expected in ("中国腐蚀控制设计资格证书", "ISO 9001", "ISO 14001", "ISO 45001"):
        assert expected in missed[0]["issue"]
