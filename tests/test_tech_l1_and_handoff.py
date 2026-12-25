"""Offline tests for Tech L1 contract/guardrail extension, offline draft and handoff routes.

All tests are deterministic and local-only: no external model/OCR calls, no network,
no PostgreSQL dependency, and no mutation of immutable source artifacts.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatch
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from docx import Document
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest


_REPO_ROOT = Path(__file__).resolve().parents[1]
_HARNESS_DIR = _REPO_ROOT / "experiments" / "deepseek_harness"
_TECH_L1_DOC_NAME = "business-tech-l1-semi-finished.zh.md"
_TENDER_TECH_TEXT = "第一章 采购需求\n技术规范：★ 设备技术参数要求逐项响应，不得负偏离。"
_TODO_REPLY = "【待办-P1：技术负责人核定响应指标与偏离结论】"
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PDF_MIME = "application/pdf"
_TECH_L1_RULES = frozenset(
    {
        "tech_l1_empty_placeholder",
        "tech_l1_missing_spec_response_table",
        "tech_l1_unverified_full_compliance",
    }
)


# ---------------------------------------------------------------------------
# Minimal offline knowledge / harness helpers
# ---------------------------------------------------------------------------


class _FakeKnowledge:
    """Small in-memory stand-in for the harness knowledge object.

    Reads only our test manifest JSON so guardrail and offline draft code can run
    without touching the real document-parsing pipeline.
    """

    def __init__(self, data: dict):
        self.company = data.get("company") or {"name": "测试投标人有限公司"}
        self.facts: list[dict] = []
        self.groups: dict[str, dict] = {}
        self.evidence: dict[str, dict] = {}
        self.package_index = SimpleNamespace(cards={}, others=[])
        self.docx_rows: dict[str, dict] = {}
        self.docx_blocks: dict[str, list] = {}
        self.xlsx_rows: dict[str, dict] = {}
        self.xlsx_sheets: dict[str, list] = {}
        self.authorizations = list(data.get("authorizations") or [])
        self.unread_supplements = list(data.get("unread_supplements") or [])
        self.unread_ocr_pages = dict(data.get("unread_ocr_pages") or {})
        self.tender_ocr: dict[str, dict] = {}
        sources = [item for item in (data.get("sources") or []) if isinstance(item, dict)]
        self._sources = sources
        self.pdf_rows = {
            str(source["source_id"]): {
                "source_id": str(source["source_id"]),
                "title": str(source.get("title") or "测试招标文件.pdf"),
                "role": str(source.get("role") or "tender"),
                "format": "pdf",
            }
            for source in sources
            if source.get("format", "pdf") == "pdf" or source.get("pages")
        }
        primary = next((source for source in sources if source.get("main")), sources[0] if sources else {})
        self.main_row = {
            "source_id": str(primary.get("source_id") or "tender_main_001"),
            "title": str(primary.get("title") or "测试招标文件.pdf"),
            "role": str(primary.get("role") or "tender"),
            "format": str(primary.get("format") or "pdf"),
        }
        self.main_tender = {"format": self.main_row["format"]}
        self.pdf_row = self.pdf_rows.get(self.main_row["source_id"], self.main_row)

    @classmethod
    def from_manifest(cls, manifest_path: Path) -> "_FakeKnowledge":
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
        return cls(data)

    def tender_pages(self):
        for source in self._sources:
            source_id = str(source.get("source_id") or "tender_main_001")
            for page in source.get("pages") or []:
                if not isinstance(page, dict):
                    continue
                yield source_id, int(page.get("page") or 1), str(page.get("text") or "")

    def tender_table(self, page, table, **locator):
        raise KeyError("fake knowledge has no tender table")

    def docx_table_block(self, source_id, block):
        raise KeyError("fake knowledge has no docx table block")

    def tender_docx_bytes(self, source_id):
        raise KeyError("fake knowledge has no docx bytes")

    def evidence_image(self, evidence_id):
        raise OSError("fake knowledge has no evidence image")


def _load_harness_module(monkeypatch, name: str):
    path = _HARNESS_DIR / f"{name}.py"
    assert path.is_file(), f"missing harness module: {path}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def harness(monkeypatch):
    """Load real harness guardrail/draft modules against a fake knowledge module."""
    monkeypatch.syspath_prepend(str(_HARNESS_DIR))
    guardrail = _load_harness_module(monkeypatch, "guardrail")
    draft = _load_harness_module(monkeypatch, "draft")
    knowledge = ModuleType("knowledge")
    knowledge.__file__ = str(_HARNESS_DIR / "knowledge.py")

    def _knowledge(manifest_path=None):
        selected = manifest_path or os.environ.get("DSH_BID_MANIFEST")
        assert selected, "manifest path is required"
        return _FakeKnowledge.from_manifest(Path(selected))

    knowledge._knowledge = _knowledge
    monkeypatch.setitem(sys.modules, "knowledge", knowledge)
    return SimpleNamespace(
        guardrail=guardrail,
        draft=draft,
        knowledge=knowledge,
        harness_dir=_HARNESS_DIR,
    )


def _write_manifest(
    path: Path,
    *,
    tender_text: str = _TENDER_TECH_TEXT,
    authorizations: list[str] | None = None,
    project_name: str = "测试招标项目",
) -> Path:
    payload = {
        "schema": "bid.semi-finished-manifest.test.v1",
        "project": {"name": project_name},
        "company": {"name": "测试投标人有限公司"},
        "sources": [
            {
                "source_id": "tender_main_001",
                "role": "tender",
                "title": "测试招标文件.pdf",
                "format": "pdf",
                "main": True,
                "sha256": hashlib.sha256(tender_text.encode("utf-8")).hexdigest(),
                "pages": [{"page": 1, "text": tender_text}],
            }
        ],
        "attachments": [],
        "authorizations": [
            {"authorization_id": f"auth_{index}", "statement": statement}
            for index, statement in enumerate(authorizations or [], 1)
        ],
        "unread_supplements": [],
        "unread_ocr_pages": {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _make_docs(guardrail, chapters: list[tuple[str, list[dict]]]) -> dict:
    return {
        "bid": [
            ("toc", [{"type": "heading", "text": "目录", "level": 1}, {"type": "toc"}]),
            *chapters,
        ],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }


def _empty_tech_chapter() -> tuple[str, list[dict]]:
    return (
        "tech",
        [
            {"type": "heading", "text": "技术方案", "level": 1},
            {"type": "p", "text": "【待办-P1：技术正文待编】"},
        ],
    )


def _plain_tech_chapter() -> tuple[str, list[dict]]:
    return (
        "tech",
        [
            {"type": "heading", "text": "技术方案", "level": 1},
            {"type": "heading", "text": "1. 项目理解与重难点分析", "level": 2},
            {"type": "p", "text": "技术重难点与应对措施待技术负责人核定后补写。"},
        ],
    )


def _tech_response_chapter(*, compliance_cell: str, deviation_cell: str) -> tuple[str, list[dict]]:
    return (
        "tech",
        [
            {"type": "heading", "text": "技术方案", "level": 1},
            {"type": "heading", "text": "1. 技术条款点对点应答表（技术偏离表）", "level": 2},
            {
                "type": "table",
                "rows": [
                    ["序号", "招标技术条款/参数要求", "响应情况", "偏离说明"],
                    ["1", "★ 设备技术参数要求", compliance_cell, deviation_cell],
                ],
            },
        ],
    )


def _unverified_docs(guardrail) -> dict:
    return _make_docs(
        guardrail,
        [_tech_response_chapter(compliance_cell="完全满足", deviation_cell="无偏离")],
    )


def _rules(result: dict) -> set[str]:
    return {str(item.get("rule") or "") for item in result.get("findings", [])}


def _findings(result: dict, rule: str) -> list[dict]:
    return [item for item in result.get("findings", []) if item.get("rule") == rule]


def _read_docx_text(path: Path) -> str:
    document = Document(str(path))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. Tech L1 contract text, packaging and runner fingerprint
# ---------------------------------------------------------------------------


def test_tech_l1_contract_document_contains_required_guardrails():
    doc_path = _HARNESS_DIR / _TECH_L1_DOC_NAME
    assert doc_path.is_file(), f"missing Tech L1 harness contract: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")

    assert re.search(r"[2二]\s*[～~\-—至到]\s*[3三]\s*级", text), (
        "contract must require 2-3 level scoring-aligned skeleton"
    )
    assert "评分" in text and ("对齐" in text or "骨架" in text)
    assert "技术条款点对点应答表" in text
    assert "无偏离" in text and "设备" in text
    assert any(word in text for word in ("虚构", "编造", "杜撰"))
    assert any(word in text for word in ("严禁", "禁止", "不得"))
    assert "黑字" in text
    assert any(word in text for word in ("直交", "直接", "边界"))


def _package_data_patterns(data: dict, package: str) -> list[str]:
    patterns: list[str] = []
    setuptools = data.get("tool", {}).get("setuptools", {})
    package_data = setuptools.get("package-data") if isinstance(setuptools, dict) else None
    if isinstance(package_data, dict):
        for key, value in package_data.items():
            if not isinstance(value, list):
                continue
            normalized = str(key).replace("/", ".").strip(".")
            if normalized in {package, f"experiments.{package}"} or normalized.endswith(f".{package}"):
                patterns.extend(str(item) for item in value)
    return patterns


def _pattern_matches_file(pattern: str, filename: str) -> bool:
    normalized = pattern.replace("\\", "/")
    candidates = (
        filename,
        f"deepseek_harness/{filename}",
        f"experiments/deepseek_harness/{filename}",
    )
    return any(fnmatch(candidate, normalized) for candidate in candidates)


def test_pyproject_package_data_ships_tech_l1_contract():
    pyproject = _REPO_ROOT / "pyproject.toml"
    assert pyproject.is_file(), f"missing pyproject.toml at {pyproject}"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    patterns = _package_data_patterns(data, "deepseek_harness")
    assert patterns, "pyproject.toml must declare package-data for deepseek_harness"
    assert any(_pattern_matches_file(pattern, _TECH_L1_DOC_NAME) for pattern in patterns), (
        f"deepseek_harness package-data {patterns!r} must include {_TECH_L1_DOC_NAME}"
    )


def test_runner_fingerprint_is_stable_sha256_hex():
    from company_bid.platform.semi_finished_runner import runner_fingerprint

    first = runner_fingerprint()
    second = runner_fingerprint()
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert first == second


# ---------------------------------------------------------------------------
# 2. Zero-cost Tech L1 guardrail rules
# ---------------------------------------------------------------------------


def test_tech_l1_rules_skipped_for_default_business_only_scope(harness, monkeypatch, tmp_path):
    monkeypatch.delenv("DSH_BID_WRITE_SCOPE", raising=False)
    manifest = _write_manifest(tmp_path / "manifest.json")
    docs = _make_docs(harness.guardrail, [_empty_tech_chapter()])

    result = harness.guardrail.verify_semi_finished(
        manifest, docs, tmp_path / "review", "测试招标项目"
    )

    assert result["write_scope"] == "business_only"
    assert _rules(result).isdisjoint(_TECH_L1_RULES)
    assert "tender_source_unavailable" not in _rules(result)
    assert result["passed"] is True
    assert result["findings"] == []


def test_tech_l1_empty_placeholder_is_soft_warning_in_tech_scope(harness, tmp_path):
    manifest = _write_manifest(tmp_path / "manifest.json")
    docs = _make_docs(harness.guardrail, [_empty_tech_chapter()])

    result = harness.guardrail.verify_semi_finished(
        manifest,
        docs,
        tmp_path / "review",
        "测试招标项目",
        write_scope="business_plus_tech_l1",
    )

    assert result["write_scope"] == "business_plus_tech_l1"
    findings = _findings(result, "tech_l1_empty_placeholder")
    assert findings, result["findings"]
    assert harness.guardrail.rule_tier("tech_l1_empty_placeholder") == "soft_warning"
    assert all(harness.guardrail.rule_tier(item["rule"]) == "soft_warning" for item in findings)
    assert result["tier_counts"]["soft_warning"] >= 1
    assert result["passed"] is False


def test_business_deviation_table_is_not_mistaken_for_tech_response_table(harness, tmp_path):
    manifest = _write_manifest(tmp_path / "manifest.json")
    business = (
        "business",
        [
            {"type": "heading", "text": "商务偏离表", "level": 1},
            {
                "type": "table",
                "rows": [
                    ["序号", "商务条款", "招标要求", "响应情况"],
                    ["1", "付款方式", "按合同约定", "【待办-P1：商务负责人核定付款响应与偏离结论】"],
                ],
            },
        ],
    )
    docs = _make_docs(harness.guardrail, [business, _plain_tech_chapter()])

    loaded = _FakeKnowledge.from_manifest(manifest)
    assert harness.guardrail._tech_response_tables(docs, loaded) == []

    result = harness.guardrail.verify_semi_finished(
        manifest,
        docs,
        tmp_path / "review",
        "测试招标项目",
        write_scope="business_plus_tech_l1",
    )

    rules = _rules(result)
    assert rules == {"tech_l1_missing_spec_response_table"}, result["findings"]
    findings = _findings(result, "tech_l1_missing_spec_response_table")
    assert harness.guardrail.rule_tier(findings[0]["rule"]) == "soft_high_risk"
    assert result["tier_counts"]["soft_high_risk"] >= 1
    assert result["passed"] is False


def test_tech_l1_unverified_full_compliance_is_soft_high_risk(harness, tmp_path):
    manifest = _write_manifest(tmp_path / "manifest.json")
    docs = _unverified_docs(harness.guardrail)

    result = harness.guardrail.verify_semi_finished(
        manifest,
        docs,
        tmp_path / "review",
        "测试招标项目",
        write_scope="business_plus_tech_l1",
    )

    rules = _rules(result)
    assert rules == {"tech_l1_unverified_full_compliance"}, result["findings"]
    findings = _findings(result, "tech_l1_unverified_full_compliance")
    assert {item["matched"] for item in findings} == {"无偏离", "完全满足"}
    assert harness.guardrail.rule_tier("tech_l1_unverified_full_compliance") == "soft_high_risk"
    assert all(harness.guardrail.rule_tier(item["rule"]) == "soft_high_risk" for item in findings)
    assert result["tier_counts"]["soft_high_risk"] >= 1
    assert result["passed"] is False


def test_tech_l1_todo_reply_passes_and_explicit_authorization_exempts(harness, tmp_path):
    manifest = _write_manifest(tmp_path / "manifest.json")
    todo_docs = _make_docs(
        harness.guardrail,
        [_tech_response_chapter(compliance_cell=_TODO_REPLY, deviation_cell=_TODO_REPLY)],
    )
    todo_result = harness.guardrail.verify_semi_finished(
        manifest,
        todo_docs,
        tmp_path / "review",
        "测试招标项目",
        write_scope="business_plus_tech_l1",
    )
    assert todo_result["write_scope"] == "business_plus_tech_l1"
    assert todo_result["passed"] is True
    assert todo_result["findings"] == []

    auth_manifest = _write_manifest(
        tmp_path / "manifest-authorized.json",
        authorizations=["本项目技术偏离结论已获授权确认：无偏离。"],
    )
    unverified_docs = _unverified_docs(harness.guardrail)
    auth_result = harness.guardrail.verify_semi_finished(
        auth_manifest,
        unverified_docs,
        tmp_path / "review-auth",
        "测试招标项目",
        write_scope="business_plus_tech_l1",
    )
    assert _findings(auth_result, "tech_l1_unverified_full_compliance") == []
    assert auth_result["passed"] is True
    assert auth_result["findings"] == []


# ---------------------------------------------------------------------------
# 3. Offline Tech L1 Word draft and binding hash compatibility
# ---------------------------------------------------------------------------


def test_offline_draft_business_plus_tech_l1_outputs_docx_and_passes_guardrail(
    harness, monkeypatch, tmp_path
):
    manifest = _write_manifest(tmp_path / "manifest.json")
    output = tmp_path / "offline-output"
    monkeypatch.setenv("DSH_BID_WRITE_SCOPE", "business_plus_tech_l1")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    monkeypatch.setenv("DSH_BID_OUTPUT", str(output))
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")

    from company_bid.platform import semi_finished_runner

    semi_finished_runner._offline_draft(
        str(harness.harness_dir),
        str(manifest),
        str(output),
        "测试招标项目",
    )

    published_root = harness.draft._folder()
    bid_files = list(published_root.rglob("投标文件.docx"))
    assert len(bid_files) == 1, f"expected one published 投标文件.docx, got {bid_files}"
    bid_path = bid_files[0]
    issues_path = bid_path.with_name("待办与风险清单.docx")
    assert issues_path.is_file(), "待办与风险清单.docx must be published next to 投标文件.docx"

    bid_text = _read_docx_text(bid_path)
    issues_text = _read_docx_text(issues_path)
    assert "技术条款点对点应答表" in bid_text
    assert "拟投入主要设备与检测仪器表" in bid_text
    assert "技术标 L1 接手事项" in issues_text

    release_dir = bid_path.parent
    receipt = json.loads((release_dir / "receipt.json").read_text(encoding="utf-8"))
    assert receipt.get("guardrail_mode") is None, "strict guardrail publish must not degrade"
    claim_receipt = published_root / "claim-receipts" / f"{receipt['claim_review_id']}.json"
    assert claim_receipt.is_file()
    record = json.loads(claim_receipt.read_text(encoding="utf-8"))
    assert record["review"]["passed"] is True
    assert record["review"]["findings"] == []
    assert record["review"]["write_scope"] == "business_plus_tech_l1"
    assert record["binding"]["write_scope"] == "business_plus_tech_l1"


def test_release_binding_only_records_non_default_write_scope(harness, monkeypatch, tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    docs = {
        "bid": [("cover", [{"type": "title", "text": "投标文件"}])],
        "issues": [("intro", [{"type": "p", "text": "待办事项"}])],
    }
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")

    monkeypatch.delenv("DSH_BID_WRITE_SCOPE", raising=False)
    default_binding = harness.draft._release_binding("测试招标项目", docs, manifest)
    assert default_binding["schema"] == "bid.semi-finished-release.v1"
    assert "write_scope" not in default_binding

    monkeypatch.setenv("DSH_BID_WRITE_SCOPE", "business_only")
    business_binding = harness.draft._release_binding("测试招标项目", docs, manifest)
    assert "write_scope" not in business_binding
    assert business_binding == default_binding

    monkeypatch.setenv("DSH_BID_WRITE_SCOPE", "business_plus_tech_l1")
    tech_binding = harness.draft._release_binding("测试招标项目", docs, manifest)
    assert tech_binding["write_scope"] == "business_plus_tech_l1"
    assert tech_binding["content_sha256"] == default_binding["content_sha256"]
    assert tech_binding["manifest_sha256"] == default_binding["manifest_sha256"]

    monkeypatch.setenv("DSH_BID_WRITE_SCOPE", "unknown_scope")
    fallback_binding = harness.draft._release_binding("测试招标项目", docs, manifest)
    assert "write_scope" not in fallback_binding
    assert fallback_binding == default_binding


# ---------------------------------------------------------------------------
# 4. Platform pipeline / write-scope split validation
# ---------------------------------------------------------------------------


def test_start_run_enforces_write_scope_pipeline_split():
    from pydantic import ValidationError

    from company_bid.platform.api import StartRun

    with pytest.raises(ValidationError):
        StartRun(
            pipeline="automatic",
            write_scope="business_plus_tech_l1",
            tender_input_id="a" * 32,
        )

    accepted = StartRun(
        pipeline="semi_finished_agent",
        write_scope="business_plus_tech_l1",
        tender_input_id="a" * 32,
    )
    assert accepted.pipeline == "semi_finished_agent"
    assert accepted.write_scope == "business_plus_tech_l1"
    assert accepted.tender_input_id == "a" * 32

    default = StartRun(tender_input_id="a" * 32)
    assert default.pipeline == "automatic"
    assert default.write_scope == "business_only"

    with pytest.raises(ValidationError):
        StartRun(
            pipeline="semi_finished_agent",
            write_scope="not_a_scope",
            tender_input_id="a" * 32,
        )


def test_start_command_fingerprint_ignores_default_write_scope():
    from company_bid.platform.api import StartRun, _command_fingerprint

    default = StartRun(pipeline="semi_finished_agent", tender_input_id="a" * 32)
    explicit_business = StartRun(
        pipeline="semi_finished_agent",
        tender_input_id="a" * 32,
        write_scope="business_only",
    )
    tech_l1 = StartRun(
        pipeline="semi_finished_agent",
        tender_input_id="a" * 32,
        write_scope="business_plus_tech_l1",
    )

    assert _command_fingerprint("start", default) == _command_fingerprint("start", explicit_business)
    assert _command_fingerprint("start", default) != _command_fingerprint("start", tech_l1)

    legacy_payload = default.model_dump(mode="json")
    legacy_payload.pop("write_scope")
    for key in (
        "backend",
        "project_decisions",
        "tender_attachment_input_ids",
        "tender_embedded_files",
        "reuse_model_responses_from_run_id",
        "source_unpack_id",
    ):
        legacy_payload.pop(key, None)
    expected = hashlib.sha256(
        json.dumps(
            {"action": "start", "run_id": None, "body": legacy_payload},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert _command_fingerprint("start", default) == expected

    automatic = StartRun(pipeline="automatic", tender_input_id="a" * 32)
    automatic_explicit = StartRun(
        pipeline="automatic",
        tender_input_id="a" * 32,
        write_scope="business_only",
    )
    assert _command_fingerprint("start", automatic) == _command_fingerprint("start", automatic_explicit)


def test_engine_stage_new_rejects_tech_l1_scope_outside_semi_finished(tmp_path):
    from company_bid.platform.db import Conflict
    from company_bid.platform.engine import Engine

    engine = Engine(object(), tmp_path / "engine")
    with pytest.raises(Conflict):
        engine.stage_new(
            {},
            fixture=True,
            pipeline="automatic",
            write_scope="business_plus_tech_l1",
        )
    with pytest.raises(Conflict):
        engine.stage_new(
            {},
            fixture=True,
            pipeline="semi_finished_agent",
            write_scope="unsupported_scope",
        )
    with pytest.raises(Conflict):
        engine.stage_new({}, fixture=True, pipeline="automatic", write_scope="unsupported_scope")


# ---------------------------------------------------------------------------
# 5. Cross-module handoff routes, isolation and staging
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, db):
        self._db = db

    def execute(self, sql, params=None):
        return self._db._execute(sql, params)


class _FakeDB:
    """Minimal auth-aware fake DB covering module_handoff and delivery_tools queries."""

    def __init__(self):
        self.projects: dict[str, dict] = {}
        self.runs: dict[str, dict] = {}
        self.artifacts: list[dict] = []
        self.inputs: list[dict] = []
        self.run_inputs: list[dict] = []
        self.delivery_records: dict[str, dict] = {}

    @contextmanager
    def _transaction(self):
        yield _FakeConn(self)

    def _actor(self, conn, actor_id, lock=False):
        return {
            "user_id": actor_id,
            "username": "owner" if actor_id == "u_owner" else actor_id,
            "role": "member",
        }

    def _audit(self, conn, event, **kwargs):
        return None

    def add_project(self, project_id: str, owner_user_id: str, name: str):
        self.projects[project_id] = {
            "project_id": project_id,
            "owner_user_id": owner_user_id,
            "name": name,
        }

    def add_run(self, project_id: str, run_id: str, status: str):
        project = self.projects[project_id]
        self.runs[run_id] = {
            "project_id": project_id,
            "run_id": run_id,
            "owner_user_id": project["owner_user_id"],
            "status": status,
        }

    def add_artifact(
        self,
        artifact_id: str,
        project_id: str,
        run_id: str | None,
        role: str,
        path: str,
        sha256: str,
        size_bytes: int,
        media_type: str,
    ):
        self.artifacts.append(
            {
                "artifact_id": artifact_id,
                "project_id": project_id,
                "run_id": run_id,
                "role": role,
                "path": path,
                "sha256": sha256,
                "size_bytes": size_bytes,
                "media_type": media_type,
            }
        )

    def add_input(
        self,
        project_id: str,
        input_id: str,
        purpose: str,
        original_filename: str,
        file_format: str,
        artifact_id: str,
        created_at: str,
    ):
        self.inputs.append(
            {
                "project_id": project_id,
                "input_id": input_id,
                "version": 1,
                "purpose": purpose,
                "original_filename": original_filename,
                "file_format": file_format,
                "created_at": created_at,
            }
        )

    def add_run_input(self, project_id: str, run_id: str, input_id: str, artifact_id: str):
        self.run_inputs.append(
            {
                "project_id": project_id,
                "run_id": run_id,
                "input_id": input_id,
                "input_version": 1,
                "artifact_id": artifact_id,
            }
        )

    def get_project(self, actor_id: str, project_id: str):
        row = self.projects.get(project_id)
        if row is None or row.get("owner_user_id") != actor_id:
            from company_bid.platform.db import NotFound

            raise NotFound()
        return dict(row)

    def get_run(self, actor_id: str, project_id: str, run_id: str):
        self.get_project(actor_id, project_id)
        row = self.runs.get(run_id)
        if row is None or row.get("project_id") != project_id or row.get("owner_user_id") != actor_id:
            from company_bid.platform.db import NotFound

            raise NotFound()
        return dict(row)

    def list_artifacts(self, actor_id: str, project_id: str, run_id: str):
        self.get_run(actor_id, project_id, run_id)
        return [
            dict(row)
            for row in self.artifacts
            if row.get("project_id") == project_id and row.get("run_id") == run_id
        ]

    def _tender_rows(self, params, *, only_tender: bool):
        project_id, run_id = params[0], params[1]
        rows = []
        for relation in self.run_inputs:
            if relation["project_id"] != project_id or relation["run_id"] != run_id:
                continue
            item = next(
                (
                    candidate
                    for candidate in self.inputs
                    if candidate["project_id"] == project_id
                    and candidate["input_id"] == relation["input_id"]
                    and candidate["version"] == relation["input_version"]
                ),
                None,
            )
            if item is None:
                continue
            if only_tender and item["purpose"] != "tender":
                continue
            artifact = next(
                (
                    candidate
                    for candidate in self.artifacts
                    if candidate["artifact_id"] == relation["artifact_id"]
                ),
                None,
            )
            if artifact is None:
                continue
            rows.append(
                {
                    "input_id": item["input_id"],
                    "original_filename": item["original_filename"],
                    "file_format": item["file_format"],
                    "path": artifact["path"],
                    "sha256": artifact["sha256"],
                    "size_bytes": artifact["size_bytes"],
                    "_created_at": item["created_at"],
                }
            )
        rows.sort(key=lambda row: (row["_created_at"], row["input_id"]))
        return [{key: value for key, value in row.items() if key != "_created_at"} for row in rows]

    def _pick_record_id(self, params):
        for value in params or ():
            if isinstance(value, str) and value in self.delivery_records:
                return value
        return params[0] if params else None

    def _execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        upper = text.upper()
        if "RUN_PROJECT_INPUTS" in upper:
            only_tender = "PURPOSE = 'TENDER'" in upper
            return _FakeCursor(self._tender_rows(params, only_tender=only_tender))
        if upper.startswith("INSERT INTO DELIVERY_TOOL_RECORDS"):
            rid, uid, ttype, title, status, sum_j, res_j, out_j = params
            row = {
                "record_id": rid,
                "owner_user_id": uid,
                "owner_username": "owner" if uid == "u_owner" else uid,
                "tool_type": ttype,
                "title": title,
                "status": status,
                "summary_json": json.loads(sum_j),
                "result_json": json.loads(res_j),
                "outputs_json": json.loads(out_j),
                "archived": False,
                "created_at": datetime.now(timezone.utc),
            }
            self.delivery_records[rid] = row
            return _FakeCursor([row])
        if upper.startswith("UPDATE DELIVERY_TOOL_RECORDS SET ARCHIVED = TRUE"):
            rid = self._pick_record_id(params)
            if rid in self.delivery_records:
                self.delivery_records[rid]["archived"] = True
            return _FakeCursor([])
        if "WHERE NOT R.ARCHIVED" in upper:
            rows = [row for row in self.delivery_records.values() if not row["archived"]]
            if "OWNER_USER_ID = %S" in upper:
                uid = params[0]
                rows = [row for row in rows if row["owner_user_id"] == uid]
            return _FakeCursor(rows)
        if "WHERE R.RECORD_ID = %S" in upper or "WHERE RECORD_ID = %S" in upper:
            rid = self._pick_record_id(params)
            row = self.delivery_records.get(rid)
            return _FakeCursor([row] if row and not row["archived"] else [])
        return _FakeCursor([])


def _write_store_file(store, key: str, data: bytes) -> Path:
    path = store.resolve(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _test_current_user(request: Request) -> dict:
    who = request.headers.get("x-test-user", "owner")
    user_id = "u_other" if who == "other" else "u_owner"
    return {"user_id": user_id, "username": who, "role": "member"}


@pytest.fixture
def world(tmp_path):
    from company_bid.platform.delivery_tools import (
        get_delivery_tool_output_file,
        save_delivery_tool_record,
    )
    from company_bid.platform.delivery_tools_api import install_delivery_tools_routes
    from company_bid.platform.standalone_bid_audit_api import install_standalone_bid_audit_routes
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    db = _FakeDB()
    project_id = "proj_owner_001"
    run_id = "run_ok_001"
    running_run_id = "run_running_001"
    project_name = "测试招标项目"
    db.add_project(project_id, "u_owner", project_name)
    db.add_run(project_id, run_id, "succeeded")
    db.add_run(project_id, running_run_id, "running")

    bid_bytes = b"PK\x03\x04" + "正式投标文件内容".encode("utf-8") * 12
    bid_key = "artifacts/run_ok/bid.docx"
    bid_path = _write_store_file(store, bid_key, bid_bytes)
    bid_sha = hashlib.sha256(bid_bytes).hexdigest()
    db.add_artifact(
        "art_bid_ok",
        project_id,
        run_id,
        "bid_docx",
        bid_key,
        bid_sha,
        len(bid_bytes),
        _DOCX_MIME,
    )
    db.add_artifact(
        "art_bid_running",
        project_id,
        running_run_id,
        "bid_docx",
        bid_key,
        bid_sha,
        len(bid_bytes),
        _DOCX_MIME,
    )

    tender_items = [
        ("input_tender_1", "tender", "招标主件.pdf", "pdf", b"%PDF-1.7 main tender body"),
        ("input_tender_2", "tender", "工程量清单.xlsx", "xlsx", b"PK\x03\x04xlsx-body"),
        ("input_supplement_1", "supplement", "补充资料.docx", "docx", b"PK\x03\x04supplement-body"),
    ]
    tender_files: dict[str, tuple[str, bytes]] = {}
    for index, (input_id, purpose, filename, fmt, data) in enumerate(tender_items, 1):
        key = f"inputs/{input_id}/source.{fmt}"
        _write_store_file(store, key, data)
        sha = hashlib.sha256(data).hexdigest()
        artifact_id = f"art_{input_id}"
        db.add_artifact(
            artifact_id,
            project_id,
            None,
            "input",
            key,
            sha,
            len(data),
            _PDF_MIME if fmt == "pdf" else _DOCX_MIME,
        )
        db.add_input(
            project_id,
            input_id,
            purpose,
            filename,
            fmt,
            artifact_id,
            created_at=f"2026-01-01T00:00:0{index}",
        )
        db.add_run_input(project_id, run_id, input_id, artifact_id)
        tender_files[input_id] = (filename, data)

    delivery_bytes = b"PK\x03\x04" + "交标工具成品".encode("utf-8") * 9
    saved = save_delivery_tool_record(
        db,
        store,
        "u_owner",
        tool_type="compress",
        title="交标工具成品",
        status="completed",
        summary={"format": "docx"},
        result={},
        output_specs=[
            ("compressed", "瘦身版文件", "交付成品.docx", _DOCX_MIME, delivery_bytes)
        ],
    )
    record_id = saved["record_id"]
    output_id = "compressed"
    output_path, _, output_name = get_delivery_tool_output_file(
        db, store, "u_owner", record_id, output_id
    )
    assert output_name == "交付成品.docx"

    library = SimpleNamespace(store=store)
    app = FastAPI()
    install_standalone_bid_audit_routes(app, db, library, _test_current_user)
    install_delivery_tools_routes(app, db, library, _test_current_user)
    client = TestClient(app)
    return SimpleNamespace(
        tmp_path=tmp_path,
        store=store,
        db=db,
        app=app,
        client=client,
        project_id=project_id,
        project_name=project_name,
        run_id=run_id,
        running_run_id=running_run_id,
        bid_key=bid_key,
        bid_path=bid_path,
        bid_bytes=bid_bytes,
        bid_sha=bid_sha,
        tender_files=tender_files,
        record_id=record_id,
        output_id=output_id,
        delivery_bytes=delivery_bytes,
        delivery_output_path=Path(output_path),
        delivery_output_name=output_name,
    )


def _assert_no_local_paths(payload, *needles: str):
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str):
                    assert key.lower() not in {
                        "path",
                        "file_path",
                        "bid_path",
                        "source_path",
                        "storage_path",
                        "local_path",
                    }, f"response leaked path key: {key}"
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            for needle in needles:
                assert needle not in node, f"response leaked local path {needle!r}: {node!r}"

    walk(payload)


def _owner_headers() -> dict:
    return {"X-Test-User": "owner"}


def _other_headers() -> dict:
    return {"X-Test-User": "other"}


def test_audit_handoff_preview_project_source_is_sanitized_and_isolated(world):
    params = {"from_project_id": world.project_id, "from_run_id": world.run_id}
    resp = world.client.get("/standalone-audits/handoff-preview", params=params, headers=_owner_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_kind"] == "project_run"
    assert body["source_label"] == "AI 写标交付件"
    assert body["project_id"] == world.project_id
    assert body["run_id"] == world.run_id
    assert body["title"] == world.project_name
    assert body["bid_file"] == {
        "filename": f"{world.project_name}_投标文件.docx",
        "size_bytes": len(world.bid_bytes),
    }
    tender_names = [item["filename"] for item in body["tender_files"]]
    assert tender_names == ["招标主件.pdf", "工程量清单.xlsx"]
    assert "补充资料.docx" not in tender_names
    assert all(set(item) == {"filename", "size_bytes"} for item in body["tender_files"])
    _assert_no_local_paths(body, str(world.tmp_path), str(world.store.root))

    other = world.client.get("/standalone-audits/handoff-preview", params=params, headers=_other_headers())
    assert other.status_code == 404, other.text
    assert other.json()["error"]["code"] == "handoff_source_not_found"

    running = world.client.get(
        "/standalone-audits/handoff-preview",
        params={"from_project_id": world.project_id, "from_run_id": world.running_run_id},
        headers=_owner_headers(),
    )
    assert running.status_code == 422, running.text
    assert running.json()["error"]["code"] == "handoff_source_not_ready"


def test_audit_handoff_preview_delivery_source_and_parameter_validation(world):
    params = {
        "from_delivery_record_id": world.record_id,
        "from_delivery_output_id": world.output_id,
    }
    resp = world.client.get("/standalone-audits/handoff-preview", params=params, headers=_owner_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_kind"] == "delivery_tool"
    assert body["source_label"] == "交标工具产出"
    assert body["record_id"] == world.record_id
    assert body["output_id"] == world.output_id
    assert body["from_delivery_record_id"] == world.record_id
    assert body["from_delivery_output_id"] == world.output_id
    assert body["bid_file"]["filename"] == world.delivery_output_name
    assert body["bid_file"]["size_bytes"] == len(world.delivery_bytes)
    assert body["tender_files"] == []
    _assert_no_local_paths(body, str(world.tmp_path), str(world.store.root))

    other = world.client.get("/standalone-audits/handoff-preview", params=params, headers=_other_headers())
    assert other.status_code == 404, other.text
    assert other.json()["error"]["code"] == "handoff_source_not_found"

    project_params = {"from_project_id": world.project_id, "from_run_id": world.run_id}
    invalid_queries = [
        {},
        {"from_project_id": world.project_id},
        {"from_run_id": world.run_id},
        {"from_delivery_record_id": world.record_id},
        {"from_delivery_output_id": world.output_id},
        {**project_params, **params},
    ]
    for query in invalid_queries:
        bad = world.client.get("/standalone-audits/handoff-preview", params=query, headers=_owner_headers())
        assert bad.status_code == 422, (query, bad.text)
        assert bad.json()["error"]["code"] == "handoff_source_not_ready"


@pytest.mark.parametrize("async_mode", ["false", "true"])
def test_standalone_cases_handoff_project_source_sync_and_async(world, monkeypatch, async_mode):
    from company_bid.platform import standalone_bid_audit_api as audit_api

    captured: dict = {}
    unexpected: list[str] = []

    def fake_async_start(db_arg, store_arg, user_id, **kwargs):
        captured.update(kwargs)
        captured["user_id"] = user_id
        captured["db_arg"] = db_arg
        captured["store_arg"] = store_arg
        return {"accepted": True, "progress_id": "aud_handoff_123456", "status": "running"}

    def fake_sync_start(db_arg, store_arg, user_id, **kwargs):
        captured.update(kwargs)
        captured["user_id"] = user_id
        captured["db_arg"] = db_arg
        captured["store_arg"] = store_arg
        return {"case_id": "case_sync_1", "audit_id": "audit_sync_1", "status": "running"}

    def fail_async_start(*args, **kwargs):
        unexpected.append("async")
        raise AssertionError("unexpected async starter")

    def fail_sync_start(*args, **kwargs):
        unexpected.append("sync")
        raise AssertionError("unexpected sync starter")

    if async_mode == "true":
        monkeypatch.setattr(audit_api, "start_standalone_audit_case_async", fake_async_start)
        monkeypatch.setattr(audit_api, "create_standalone_audit_case_and_run", fail_sync_start)
    else:
        monkeypatch.setattr(audit_api, "create_standalone_audit_case_and_run", fake_sync_start)
        monkeypatch.setattr(audit_api, "start_standalone_audit_case_async", fail_async_start)

    data = {
        "from_project_id": world.project_id,
        "from_run_id": world.run_id,
        "async_mode": async_mode,
    }
    resp = world.client.post("/standalone-audits/cases", data=data, headers=_owner_headers())
    assert resp.status_code == (202 if async_mode == "true" else 201), resp.text
    assert unexpected == []
    assert captured["user_id"] == "u_owner"
    assert captured["bid_filename"] == f"{world.project_name}_投标文件.docx"
    assert captured["title"] == world.project_name
    assert world.bid_path.is_file()
    assert hashlib.sha256(world.bid_path.read_bytes()).hexdigest() == world.bid_sha

    if async_mode == "true":
        assert resp.json() == {
            "accepted": True,
            "progress_id": "aud_handoff_123456",
            "status": "running",
        }
        assert captured["bid_bytes"] is None
        staged_bid = Path(captured["bid_path"])
        staging_dir = Path(captured["staging_dir"])
        assert staged_bid.is_file() and staged_bid.read_bytes() == world.bid_bytes
        assert staged_bid != world.bid_path
        assert staging_dir.is_dir()
        assert staging_dir.resolve().is_relative_to(
            (world.store.root / "standalone-audit-staging").resolve()
        )
        assert staged_bid.parent.resolve() == staging_dir.resolve()
        tender_paths = captured["tender_paths"]
        assert isinstance(tender_paths, list) and len(tender_paths) == 2
        assert [name for name, _ in tender_paths] == ["招标主件.pdf", "工程量清单.xlsx"]
        assert "补充资料.docx" not in [name for name, _ in tender_paths]
        for (name, path), input_id in zip(tender_paths, ("input_tender_1", "input_tender_2")):
            assert isinstance(name, str) and name
            assert Path(path).is_file()
            assert Path(path).resolve().parent == staging_dir.resolve()
            assert Path(path).read_bytes() == world.tender_files[input_id][1]
        assert captured["tender_files"] is None
        assert captured["db_arg"] is world.db
        assert captured["store_arg"] is world.store
    else:
        assert resp.json() == {
            "case_id": "case_sync_1",
            "audit_id": "audit_sync_1",
            "status": "running",
        }
        assert captured["bid_bytes"] == world.bid_bytes
        assert "bid_path" not in captured or captured["bid_path"] is None
        tender_files = captured["tender_files"]
        assert [(name, payload) for name, payload in tender_files] == [
            ("招标主件.pdf", world.tender_files["input_tender_1"][1]),
            ("工程量清单.xlsx", world.tender_files["input_tender_2"][1]),
        ]
        assert "补充资料.docx" not in [name for name, _ in tender_files]
        assert captured["db_arg"] is world.db
        assert captured["store_arg"] is world.store


@pytest.mark.parametrize("async_mode", ["false", "true"])
def test_standalone_cases_handoff_delivery_output_sync_and_async(world, monkeypatch, async_mode):
    from company_bid.platform import standalone_bid_audit_api as audit_api

    captured: dict = {}

    def fake_async_start(db_arg, store_arg, user_id, **kwargs):
        captured.update(kwargs)
        captured["user_id"] = user_id
        return {"accepted": True, "progress_id": "aud_delivery_123456", "status": "running"}

    def fake_sync_start(db_arg, store_arg, user_id, **kwargs):
        captured.update(kwargs)
        captured["user_id"] = user_id
        return {"case_id": "case_delivery_1", "audit_id": "audit_delivery_1", "status": "running"}

    if async_mode == "true":
        monkeypatch.setattr(audit_api, "start_standalone_audit_case_async", fake_async_start)
        monkeypatch.setattr(
            audit_api,
            "create_standalone_audit_case_and_run",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected sync starter")),
        )
    else:
        monkeypatch.setattr(audit_api, "create_standalone_audit_case_and_run", fake_sync_start)
        monkeypatch.setattr(
            audit_api,
            "start_standalone_audit_case_async",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected async starter")),
        )

    data = {
        "from_delivery_record_id": world.record_id,
        "from_delivery_output_id": world.output_id,
        "title": "交标产物审核",
        "async_mode": async_mode,
    }
    resp = world.client.post("/standalone-audits/cases", data=data, headers=_owner_headers())
    assert resp.status_code == (202 if async_mode == "true" else 201), resp.text
    assert captured["user_id"] == "u_owner"
    assert captured["bid_filename"] == world.delivery_output_name
    assert captured["title"] == "交标产物审核"
    assert captured["tender_files"] is None
    assert world.delivery_output_path.is_file()
    assert world.delivery_output_path.read_bytes() == world.delivery_bytes

    if async_mode == "true":
        assert captured["bid_bytes"] is None
        staged_bid = Path(captured["bid_path"])
        staging_dir = Path(captured["staging_dir"])
        assert staged_bid.is_file() and staged_bid.read_bytes() == world.delivery_bytes
        assert staged_bid != world.delivery_output_path
        assert staging_dir.is_dir()
        assert staged_bid.parent.resolve() == staging_dir.resolve()
        assert captured["tender_paths"] is None
    else:
        assert captured["bid_bytes"] == world.delivery_bytes
        assert "bid_path" not in captured or captured["bid_path"] is None


def test_standalone_cases_reject_missing_or_partial_sources_and_cross_user(world, monkeypatch):
    from company_bid.platform import standalone_bid_audit_api as audit_api

    called: list[str] = []

    def should_not_start(*args, **kwargs):
        called.append("starter")
        raise AssertionError("starter must not be called without valid sources")

    monkeypatch.setattr(audit_api, "start_standalone_audit_case_async", should_not_start)
    monkeypatch.setattr(audit_api, "create_standalone_audit_case_and_run", should_not_start)

    missing = world.client.post(
        "/standalone-audits/cases",
        data={"title": "缺少标书与来源"},
        headers=_owner_headers(),
    )
    assert missing.status_code == 422, missing.text
    assert missing.json()["error"]["code"] == "standalone_audit_missing_bid_file"

    invalid_forms = [
        {"from_project_id": world.project_id},
        {"from_run_id": world.run_id},
        {"from_delivery_record_id": world.record_id},
        {"from_delivery_output_id": world.output_id},
        {
            "from_project_id": world.project_id,
            "from_run_id": world.run_id,
            "from_delivery_record_id": world.record_id,
            "from_delivery_output_id": world.output_id,
        },
    ]
    for form in invalid_forms:
        resp = world.client.post("/standalone-audits/cases", data=form, headers=_owner_headers())
        assert resp.status_code == 422, (form, resp.text)
        assert resp.json()["error"]["code"] == "handoff_source_not_ready"

    cross_user = world.client.post(
        "/standalone-audits/cases",
        data={"from_project_id": world.project_id, "from_run_id": world.run_id},
        headers=_other_headers(),
    )
    assert cross_user.status_code == 404, cross_user.text
    assert cross_user.json()["error"]["code"] == "handoff_source_not_found"

    cross_user_async = world.client.post(
        "/standalone-audits/cases",
        data={
            "from_project_id": world.project_id,
            "from_run_id": world.run_id,
            "async_mode": "true",
        },
        headers=_other_headers(),
    )
    assert cross_user_async.status_code == 404, cross_user_async.text
    staging_root = world.store.root / "standalone-audit-staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []
    assert called == []


def test_delivery_handoff_preview_owner_isolation_and_validation(world):
    params = {"from_project_id": world.project_id, "from_run_id": world.run_id}
    resp = world.client.get("/delivery-tools/handoff-preview", params=params, headers=_owner_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_kind"] == "project_run"
    assert body["source_label"] == "AI 写标交付件"
    assert body["project_id"] == world.project_id
    assert body["project_name"] == world.project_name
    assert body["run_id"] == world.run_id
    assert body["bid_file"] == {
        "filename": f"{world.project_name}_投标文件.docx",
        "size_bytes": len(world.bid_bytes),
    }
    _assert_no_local_paths(body, str(world.tmp_path), str(world.store.root))

    other = world.client.get("/delivery-tools/handoff-preview", params=params, headers=_other_headers())
    assert other.status_code == 404, other.text
    assert other.json()["error"]["code"] == "handoff_source_not_found"

    for query in (
        {},
        {"from_project_id": world.project_id},
        {"from_run_id": world.run_id},
    ):
        bad = world.client.get("/delivery-tools/handoff-preview", params=query, headers=_owner_headers())
        assert bad.status_code == 422, (query, bad.text)
        assert bad.json()["error"]["code"] == "handoff_source_not_ready"

    running = world.client.get(
        "/delivery-tools/handoff-preview",
        params={"from_project_id": world.project_id, "from_run_id": world.running_run_id},
        headers=_owner_headers(),
    )
    assert running.status_code == 422, running.text
    assert running.json()["error"]["code"] == "handoff_source_not_ready"


def test_delivery_wps_deliver_uses_handoff_copy_and_validates_sources(world, monkeypatch):
    from company_bid.platform import delivery_tools_api

    calls: list[dict] = []

    def fake_deliver(user_id, name, data):
        calls.append({"user_id": user_id, "name": name, "data": data})
        return {
            "status": "refreshed",
            "page_count": 2,
            "toc_entry_count": 1,
            "error_reason": None,
            "original_docx_bytes": len(data),
            "refreshed_docx_bytes": len(data),
            "refreshed_pdf_bytes": 2048,
            "field_errors": [],
            "change_report": None,
        }

    monkeypatch.setattr(delivery_tools_api, "deliver_docx_with_wps", fake_deliver)
    params = {"from_project_id": world.project_id, "from_run_id": world.run_id}

    resp = world.client.post("/delivery-tools/wps-deliver", data=params, headers=_owner_headers())
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "refreshed"
    assert len(calls) == 1
    assert calls[0]["user_id"] == "u_owner"
    assert calls[0]["name"] == f"{world.project_name}_投标文件.docx"
    assert calls[0]["data"] == world.bid_bytes
    assert world.bid_path.is_file()
    assert hashlib.sha256(world.bid_path.read_bytes()).hexdigest() == world.bid_sha

    other = world.client.post("/delivery-tools/wps-deliver", data=params, headers=_other_headers())
    assert other.status_code == 404, other.text
    assert other.json()["error"]["code"] == "handoff_source_not_found"
    assert len(calls) == 1

    missing = world.client.post(
        "/delivery-tools/wps-deliver",
        data={"from_project_id": "", "from_run_id": ""},
        headers=_owner_headers(),
    )
    assert missing.status_code == 422, missing.text
    assert missing.json()["error"]["code"] == "wps_deliver_missing_docx_file"
    partial = world.client.post(
        "/delivery-tools/wps-deliver",
        data={"from_project_id": world.project_id},
        headers=_owner_headers(),
    )
    assert partial.status_code == 422, partial.text
    assert partial.json()["error"]["code"] == "handoff_source_not_ready"
    assert len(calls) == 1


def test_delivery_compress_uses_temp_copy_and_keeps_immutable_bid_intact(world, monkeypatch):
    from company_bid.platform import delivery_tools_api

    calls: list[dict] = []

    def fake_compress(user_id, name, src_path, max_edge=1800, jpeg_quality=82):
        source = Path(src_path)
        data = source.read_bytes()
        calls.append(
            {
                "user_id": user_id,
                "name": name,
                "src_path": source,
                "data": data,
                "max_edge": max_edge,
                "jpeg_quality": jpeg_quality,
            }
        )
        return {
            "format": "docx",
            "output_filename": "瘦身版.docx",
            "original_bytes": len(data),
            "compressed_bytes": len(data) - 4,
            "saved_bytes": 4,
            "saved_pct": 5.0,
            "images_seen": 0,
            "images_compressed": 0,
            "max_edge": max_edge,
            "jpeg_quality": jpeg_quality,
        }

    monkeypatch.setattr(delivery_tools_api, "compress_bid_file_path", fake_compress)
    params = {
        "from_project_id": world.project_id,
        "from_run_id": world.run_id,
        "max_edge": "1400",
        "jpeg_quality": "80",
    }

    resp = world.client.post("/delivery-tools/compress", data=params, headers=_owner_headers())
    assert resp.status_code == 200, resp.text
    assert resp.json()["format"] == "docx"
    assert len(calls) == 1
    call = calls[0]
    assert call["user_id"] == "u_owner"
    assert call["name"] == f"{world.project_name}_投标文件.docx"
    assert call["data"] == world.bid_bytes
    assert call["max_edge"] == 1400
    assert call["jpeg_quality"] == 80
    assert call["src_path"] != world.bid_path
    assert not call["src_path"].exists(), "temporary handoff copy must be cleaned up"

    # The immutable source bid artifact must still exist with unchanged bytes/hash.
    assert world.bid_path.is_file()
    final_bytes = world.bid_path.read_bytes()
    assert final_bytes == world.bid_bytes
    assert hashlib.sha256(final_bytes).hexdigest() == world.bid_sha

    other = world.client.post("/delivery-tools/compress", data=params, headers=_other_headers())
    assert other.status_code == 404, other.text
    assert other.json()["error"]["code"] == "handoff_source_not_found"
    assert len(calls) == 1

    missing = world.client.post(
        "/delivery-tools/compress",
        data={"max_edge": "1400"},
        headers=_owner_headers(),
    )
    assert missing.status_code == 422, missing.text
    assert missing.json()["error"]["code"] == "compress_missing_bid_file"
    partial = world.client.post(
        "/delivery-tools/compress",
        data={"from_run_id": world.run_id},
        headers=_owner_headers(),
    )
    assert partial.status_code == 422, partial.text
    assert partial.json()["error"]["code"] == "handoff_source_not_ready"
    assert len(calls) == 1
    assert world.bid_path.is_file()
    assert hashlib.sha256(world.bid_path.read_bytes()).hexdigest() == world.bid_sha


def test_with_write_scope_resolves_semi_finished_list_rows(tmp_path):
    from types import SimpleNamespace
    from company_bid.platform.api import _run_view, _with_write_scope
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    ref_tech = store.put_json("a" * 32, "state", {"execution_config": {"write_scope": "business_plus_tech_l1"}})
    ref_biz = store.put_json("b" * 32, "state", {"execution_config": {}})
    engine = SimpleNamespace(store=store)

    base = {
        "project_id": "p1",
        "run_id": "r1",
        "job_id": "j1",
        "parent_run_id": None,
        "fork_from_node": None,
        "status": "succeeded",
        "revision": 1,
        "cursor": 1,
        "pause_after": None,
        "cancel_requested_at": None,
        "error_code": None,
        "created_at": "2026-12-21T00:00:00Z",
        "updated_at": "2026-12-21T00:00:00Z",
        "wait_reason": None,
        "execution_seconds": 1.0,
        "platform_budget": None,
        "pipeline": "semi_finished_agent",
        "backend": "offline",
        "node_manifest": [{"key": "SEMI_FINISHED"}],
    }

    tech_view = _run_view(_with_write_scope(engine, {**base, "state_ref": ref_tech}))
    assert tech_view["write_scope"] == "business_plus_tech_l1"

    biz_view = _run_view(_with_write_scope(engine, {**base, "state_ref": ref_biz}))
    assert biz_view["write_scope"] == "business_only"

    auto_view = _run_view(_with_write_scope(engine, {**base, "pipeline": "automatic", "state_ref": ref_tech}))
    assert "write_scope" not in auto_view


def test_single_manual_grouped_image_aligns_proof_group_id_with_archive_embeddings(tmp_path):
    from company_bid.platform.archive_index import archive_documents, package_hashes
    from company_bid.platform.library_m3 import Library
    from company_bid.platform.semi_finished_inputs import proof_groups
    from company_bid.storage import LocalStore

    store = LocalStore(tmp_path / "store")
    tender_ref = store.put_bytes("c" * 32, "tender.docx", b"PK\x03\x04dummy-tender")
    profile_ref = store.put_json("d" * 32, "profile", {"fields": {"company_name": "测试公司"}})
    img_ref = store.put_bytes("e" * 32, "single.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    material = {
        "material_id": "m-manual-01",
        "version": 1,
        "name": "单页手动上传业绩",
        "category": "performance_contract",
        "format": "png",
        "path": img_ref["path"],
        "sha256": img_ref["sha256"],
        "size_bytes": img_ref["size_bytes"],
        "group_key": "manual-perf-01",
        "group_title": "手动上传单页业绩",
        "tags": ["阴保"],
        "structured_facts": {"client_name": "仿真业主"},
        "selection": {},
        "valid_from": None,
        "valid_through": None,
        "source_metadata": {"basis": "manual_upload"},
    }
    lib = Library(object(), store.root)
    manifest = lib._manifest(
        {"project_id": "p1", "name": "测试项目"},
        {"revision": 1, "fields": {"company_name": "测试公司"}},
        profile_ref,
        {"input_id": "t1", "filename": "tender.docx", "format": "docx",
         "path": tender_ref["path"], "sha256": tender_ref["sha256"], "size_bytes": tender_ref["size_bytes"]},
        [],
        [],
        [material],
        readable_supplement_formats={"pdf", "docx"},
        archive_facts=True,
    )
    groups_idx, ev_idx = archive_documents([material])
    idx_hashes = package_hashes(groups_idx, ev_idx)
    proof_group_rows, proof_images = proof_groups(manifest["sources"], manifest["attachments"])
    src_hashes = {img["evidence_id"]: img["sha256"] for img in proof_images}
    bindings = {g["group_id"]: [src_hashes[eid] for eid in g["evidence_ids"]] for g in proof_group_rows}
    assert idx_hashes == bindings
    assert list(bindings.keys()) == ["library-image-m-manual-01-1"]

