import json
import sys
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SRC = str(_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from company_bid.platform import standalone_bid_audit as sba


def _audit_row(audit_id, version, report, *, source_key="standalone-audits/c/v/source.docx", deadline=date(2026, 1, 2)):
    return {
        "audit_id": audit_id,
        "case_id": "c1",
        "version_no": version,
        "uploaded_by": "u1",
        "original_filename": "bid.docx",
        "source_storage_key": source_key,
        "source_sha256": "abc",
        "source_size_bytes": 3,
        "wps_status": "skipped",
        "overall_status": "pass",
        "blocker_count": 0,
        "warning_count": 0,
        "info_count": 1,
        "ceiling_wan": None,
        "bid_deadline_date": deadline,
        "created_at": datetime(2026, 1, 1, 12, 0),
        "report_json": report,
        "proof_audit_json": {},
        "ai_review_json": None,
    }


def _case_row():
    return {
        "case_id": "c1",
        "owner_user_id": "u1",
        "title": "项目",
        "tender_filename": "v2.pdf",
        "tender_storage_key": "tender/v2.pdf",
        "tender_sha256": "sha2",
        "tender_size_bytes": 20,
        "tender_criteria_json": {
            "tender_code": "V2",
            "bid_deadline": "2026-03-03",
            "ceiling_wan": 200,
            "tender_files": [{"file_id": "f2", "filename": "v2.pdf", "role": "main", "storage_key": "tender/v2.pdf"}],
        },
        "company_name_hint": "V2公司",
        "ceiling_wan": 200,
        "bid_deadline_date": date(2026, 3, 3),
    }


def test_v1_snapshot_hidden_and_public_criteria_redacted():
    criteria = {
        "tender_code": "V1",
        "reference_digest": "公开摘录",
        "_per_file_texts": ["全文不得外泄"],
        "tender_files": [{
            "file_id": "f1",
            "filename": "v1.pdf",
            "role": "main",
            "storage_key": "tender/v1.pdf",
            "size_bytes": 12,
            "pages": 2,
        }],
    }
    snap = sba._build_version_tender_snapshot(
        tender_criteria=criteria,
        tender_filename="v1.pdf",
        tender_storage_key="tender/v1.pdf",
        tender_sha256="sha1",
        tender_size_bytes=12,
        company_name_hint="V1公司",
    )
    report = {"overall_status": "pass", "findings": [{"id": "x"}], sba._VERSION_TENDER_SNAPSHOT_KEY: snap}
    row = _audit_row("a1", 1, report)
    serialized = sba._serialize_audit_version(row, include_detail=True)
    text = json.dumps(serialized, ensure_ascii=False)
    assert "tender/v1.pdf" not in text
    assert sba._VERSION_TENDER_SNAPSHOT_KEY not in serialized["report"]
    assert "全文不得外泄" not in text
    assert serialized["report"]["findings"] == [{"id": "x"}]
    assert serialized["report"]["overall_status"] == "pass"

    public = sba._public_tender_criteria(criteria)
    assert "storage_key" not in public["tender_files"][0]
    assert "_per_file_texts" not in public
    assert public["reference_digest"] == "公开摘录"


def test_frozen_tender_versions_do_not_cross_and_legacy_fails_closed():
    v1_criteria = {
        "tender_code": "V1",
        "bid_deadline": "2026-01-02",
        "ceiling_wan": 100,
        "tender_files": [{"file_id": "f1", "filename": "v1.pdf", "role": "main", "storage_key": "tender/v1.pdf", "size_bytes": 10}],
    }
    v1_snap = sba._build_version_tender_snapshot(
        tender_criteria=v1_criteria,
        tender_filename="v1.pdf",
        tender_storage_key="tender/v1.pdf",
        tender_sha256="sha1",
        tender_size_bytes=10,
        company_name_hint="V1公司",
    )
    v2_snap = sba._build_version_tender_snapshot(
        tender_criteria={},
        tender_filename=None,
        tender_storage_key=None,
        tender_sha256=None,
        tender_size_bytes=None,
        company_name_hint="V2公司",
    )
    row1 = _audit_row("a1", 1, {"report": 1, sba._VERSION_TENDER_SNAPSHOT_KEY: v1_snap})
    row1["ceiling_wan"] = 100
    row2 = _audit_row("a2", 2, {"report": 2, sba._VERSION_TENDER_SNAPSHOT_KEY: v2_snap}, deadline=date(2026, 2, 2))
    row_old = _audit_row("old", 1, {"report": 3})
    case_row = _case_row()

    ctx1 = sba._resolve_frozen_tender(row1, case_row, is_latest=False)
    assert ctx1["has_tender"] is True
    assert ctx1["tender_storage_key"] == "tender/v1.pdf"
    assert ctx1["tender_criteria"]["tender_code"] == "V1"

    summary = {"tender_filename": "v2.pdf", "has_tender": True, "tender_files": [{"filename": "v2.pdf"}],
               "tender_file_count": 1, "company_name_hint": "V2公司", "tender_criteria": {"storage_key": "x"}}
    sba._apply_frozen_tender_context(summary, ctx1, row1)
    assert summary["tender_filename"] == "v1.pdf"
    assert summary["tender_files"][0]["filename"] == "v1.pdf"
    assert "storage_key" not in summary["tender_files"][0]
    assert "storage_key" not in summary["tender_criteria"]["tender_files"][0]
    assert summary["ceiling_wan"] == 100
    assert summary["bid_deadline_date"] == "2026-01-02"

    ctx2 = sba._resolve_frozen_tender(row2, case_row, is_latest=True)
    assert ctx2["has_tender"] is False
    assert ctx2["tender_storage_key"] is None
    sba._apply_frozen_tender_context(summary, ctx2, row2)
    assert summary["has_tender"] is False
    assert summary["tender_filename"] is None
    assert summary["tender_files"] == []
    assert summary["tender_criteria"] == {}

    ctx_old = sba._resolve_frozen_tender(row_old, case_row, is_latest=False)
    assert ctx_old["has_tender"] is False
    assert ctx_old["tender_storage_key"] is None
    assert ctx_old["tender_criteria"] == {}


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, case_row, audits, newer_by_version):
        self._case = case_row
        self._audits = {r["audit_id"]: r for r in audits}
        self._newer = newer_by_version

    def execute(self, sql, params=()):
        if "FROM standalone_audit_cases" in sql:
            return _FakeResult(self._case)
        if "WHERE case_id = %s AND audit_id = %s" in sql:
            case_id, audit_id = params
            row = self._audits.get(audit_id)
            return _FakeResult(row if row and row["case_id"] == case_id else None)
        if "version_no > %s" in sql:
            return _FakeResult({"has_newer": True} if self._newer.get(params[1]) else None)
        raise AssertionError(sql)


class _FakeTx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *exc):
        return False


class _FakeDB:
    def __init__(self, conn):
        self._conn = conn

    def _transaction(self):
        return _FakeTx(self._conn)

    def _actor(self, conn, actor_id, lock=False):
        return {"user_id": "u1", "role": "superadmin", "username": "u"}


class _FakePath:
    def __init__(self, data):
        self._data = data

    def is_file(self):
        return True

    def read_bytes(self):
        return self._data


class _FakeStore:
    def __init__(self, files):
        self._files = files

    def resolve(self, key):
        if key not in self._files:
            raise AssertionError(f"unexpected key {key}")
        return _FakePath(self._files[key])


def test_download_tender_uses_audit_version_not_latest_case_tender():
    v1_snap = sba._build_version_tender_snapshot(
        tender_criteria={
            "tender_files": [
                {"file_id": "f1", "filename": "v1.pdf", "role": "main", "storage_key": "tender/v1.pdf"},
                {"file_id": "att1", "filename": "v1.xlsx", "role": "attachment", "storage_key": "tender/v1.xlsx"},
            ]
        },
        tender_filename="v1.pdf",
        tender_storage_key="tender/v1.pdf",
        tender_sha256="sha1",
        tender_size_bytes=3,
        company_name_hint="V1公司",
    )
    row1 = _audit_row("a1", 1, {sba._VERSION_TENDER_SNAPSHOT_KEY: v1_snap})
    row2 = _audit_row("a2", 2, {sba._VERSION_TENDER_SNAPSHOT_KEY: sba._build_version_tender_snapshot(
        tender_criteria={
            "tender_files": [{"file_id": "f2", "filename": "v2.pdf", "role": "main", "storage_key": "tender/v2.pdf"}]
        },
        tender_filename="v2.pdf",
        tender_storage_key="tender/v2.pdf",
        tender_sha256="sha2",
        tender_size_bytes=3,
        company_name_hint="V2公司",
    )})
    conn = _FakeConn(_case_row(), [row1, row2], {1: True, 2: False})
    db = _FakeDB(conn)
    store = _FakeStore({"tender/v1.pdf": b"one", "tender/v1.xlsx": b"att", "tender/v2.pdf": b"two"})

    data, media, fname = sba.load_standalone_audit_file(db, store, "u1", "c1", "a1", "tender")
    assert data == b"one"
    assert fname == "v1.pdf"
    assert media.endswith("pdf")
    att, _, att_name = sba.load_standalone_audit_file(db, store, "u1", "c1", "a1", "tender_file", file_id="att1")
    assert att == b"att"
    assert att_name == "v1.xlsx"
    v2, _, v2_name = sba.load_standalone_audit_file(db, store, "u1", "c1", "a2", "tender")
    assert v2 == b"two"
    assert v2_name == "v2.pdf"

    try:
        sba.load_standalone_audit_file(db, store, "u1", "c1", "missing", "tender")
    except Exception as exc:
        assert "审核版本" in str(exc)
    else:
        raise AssertionError("missing audit_id must fail")
