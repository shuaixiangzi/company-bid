"""Offline tests for Company Writing Habits Playbook, expired_credentials notice,
and generic layout blocks (evidence_card, image_grid) across draft, guardrail, and knowledge.
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as rl_canvas

from company_bid.platform.writing_habits import (
    DEFAULT_WRITING_HABITS,
    PRECEDENCE_RULE_ZH,
    WritingHabitCreate,
    WritingHabitPatch,
    _frozen_habit_item,
)

HARNESS_DIR = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

import draft  # noqa: E402
import guardrail  # noqa: E402
import knowledge  # noqa: E402

try:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
except Exception:  # pragma: no cover
    pass


def _make_png(path: Path, color: tuple[int, int, int] = (220, 235, 250)) -> tuple[Path, str]:
    buf = BytesIO()
    Image.new("RGB", (400, 260), color).save(buf, format="PNG")
    raw = buf.getvalue()
    path.write_bytes(raw)
    return path, sha256(raw).hexdigest()


def _make_pdf(path: Path, pages: list[str]) -> tuple[Path, str]:
    buf = BytesIO()
    c = rl_canvas.Canvas(buf)
    for txt in pages:
        c.setFont("STSong-Light", 12)
        c.drawString(50, 750, txt)
        c.showPage()
    c.save()
    raw = buf.getvalue()
    path.write_bytes(raw)
    return path, sha256(raw).hexdigest()


def _build_fixture_manifest(tmp_path: Path) -> tuple[Path, knowledge.Knowledge]:
    tender_pdf, tender_sha = _make_pdf(tmp_path / "tender.pdf", ["第一章 招标公告\n响应文件格式自拟"])
    p1, sha1 = _make_png(tmp_path / "cert1.png", (210, 230, 250))
    p2, sha2 = _make_png(tmp_path / "cert2.png", (245, 230, 210))
    lic_p, lic_sha = _make_png(tmp_path / "lic.png", (230, 245, 220))

    facts_file = tmp_path / "facts.json"
    facts_file.write_text("[]", encoding="utf-8")
    ocr_file = tmp_path / "ocr.json"
    ocr_file.write_text("[]", encoding="utf-8")
    habits_file = tmp_path / "writing-habits.json"
    habits_payload = [_frozen_habit_item(h) for h in DEFAULT_WRITING_HABITS]
    habits_file.write_text(json.dumps(habits_payload, ensure_ascii=False), encoding="utf-8")
    expired_file = tmp_path / "expired-credentials.json"
    expired_payload = [
        {"category": "qualification_certificate", "title": "安全生产许可证", "valid_through": "2026-10-16", "days_expired": 70}
    ]
    expired_file.write_text(json.dumps(expired_payload, ensure_ascii=False), encoding="utf-8")

    manifest_file = tmp_path / "manifest.json"
    manifest = {
        "schema_version": 1,
        "main_tender": {"format": "pdf", "source_id": "tender-1"},
        "pdf": {"source_id": "tender-1", "title": "tender.pdf", "path": str(tender_pdf), "sha256": tender_sha, "role": "tender"},
        "pdfs": [],
        "docx": [],
        "xlsx": [],
        "groups": [
            {"group_id": "grp-wang", "category": "personnel_social_security", "title": "王力志（项目经理）", "evidence_ids": ["ev-w1", "ev-w2"]},
            {"group_id": "grp-lic", "category": "business_license", "title": "营业执照", "evidence_ids": ["ev-lic"]},
        ],
        "evidence": [
            {"evidence_id": "ev-w1", "source_id": "src-w1", "group_id": "grp-wang", "title": "二级建造师证书",
             "category": "personnel_social_security", "path": str(p1), "sha256": sha1, "source_sha256": sha1,
             "locator": "file", "mime_type": "image/png", "page_index": 1},
            {"evidence_id": "ev-w2", "source_id": "src-w2", "group_id": "grp-wang", "title": "安考B证",
             "category": "personnel_social_security", "path": str(p2), "sha256": sha2, "source_sha256": sha2,
             "locator": "file", "mime_type": "image/png", "page_index": 2},
            {"evidence_id": "ev-lic", "source_id": "src-lic", "group_id": "grp-lic", "title": "营业执照",
             "category": "business_license", "path": str(lic_p), "sha256": lic_sha, "source_sha256": lic_sha,
             "locator": "file", "mime_type": "image/png", "page_index": 1},
        ],
        "facts": {"path": str(facts_file), "sha256": sha256(facts_file.read_bytes()).hexdigest()},
        "ocr": {"path": str(ocr_file), "sha256": sha256(ocr_file.read_bytes()).hexdigest()},
        "writing_habits": {"path": str(habits_file), "sha256": sha256(habits_file.read_bytes()).hexdigest()},
        "expired_credentials": {"path": str(expired_file), "sha256": sha256(expired_file.read_bytes()).hexdigest()},
    }
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    loaded = knowledge.Knowledge(str(manifest_file))
    return manifest_file, loaded


def test_default_writing_habits_integrity_and_validation():
    assert len(DEFAULT_WRITING_HABITS) == 8
    seen_ids = set()
    for item in DEFAULT_WRITING_HABITS:
        assert item["habit_id"] not in seen_ids
        seen_ids.add(item["habit_id"])
        assert item["trigger_hint"].strip()
        assert item["when_to_skip"].strip(), f"{item['habit_id']} must specify tender-first skip rule"
        assert item["guidance"].strip()
        if item["example_json"]:
            parsed = json.loads(item["example_json"])
            assert parsed["type"] in {"evidence_card", "image_grid"}

    created = WritingHabitCreate(
        title="自定义测试习惯",
        chapter_scope="企业业绩",
        bid_types=["施工工程", "技术服务"],
        trigger_hint="适用自定义施工工程业绩展示",
        when_to_skip="招标有原表时跳过",
        guidance="按项目序号逐项附原件。",
        block_types=["evidence_card", "unknown_block"],
        example_json='{"type":"evidence_card"}',
    )
    assert created.block_types == ["evidence_card"]
    with pytest.raises(ValueError):
        WritingHabitCreate(
            habit_id="Bad_ID!",
            title="非法编号",
            trigger_hint="测试非法ID",
            guidance="测试非法ID内容",
        )
    with pytest.raises(ValueError):
        WritingHabitPatch(example_json="{not json")


def test_capability_index_expired_credentials_and_selective_playbook_pull(tmp_path: Path):
    _, loaded = _build_fixture_manifest(tmp_path)

    summary = loaded._archive_summary()
    assert summary["expired_credentials"][0]["title"] == "安全生产许可证"
    assert summary["expired_credentials"][0]["valid_through"] == "2026-10-16"
    assert "过期" in summary["expired_credentials_notice"]

    idx = summary["writing_playbook_index"]
    assert idx["precedence_rule"] == PRECEDENCE_RULE_ZH
    assert {b["type"] for b in idx["layout_blocks"]} == {"evidence_card", "image_grid"}
    assert len(idx["habits"]) == 8
    # Turn-1 index is compact (no full guidance text dumped upfront!)
    assert all("guidance" not in h and "example_json" not in h for h in idx["habits"])

    # Selective on-demand pull returns full guidance & when_to_skip only for requested IDs
    pulled = loaded._writing_playbook(habit_ids=["personnel_proof_card", "id_card_pair_grid", "nonexistent_habit"])
    assert pulled["precedence_rule"] == PRECEDENCE_RULE_ZH
    assert [h["habit_id"] for h in pulled["habits"]] == ["personnel_proof_card", "id_card_pair_grid"]
    assert all(h["guidance"] and h["when_to_skip"] for h in pulled["habits"])
    assert pulled["unknown_habit_ids"] == ["nonexistent_habit"]

    # Calling with no args returns all 8
    pulled_all = loaded._writing_playbook()
    assert len(pulled_all["habits"]) == 8


def test_evidence_card_and_image_grid_render_and_xml_properties(tmp_path: Path, monkeypatch):
    _, loaded = _build_fixture_manifest(tmp_path)
    monkeypatch.setattr(knowledge, "_knowledge", lambda: loaded)

    card_block = {
        "type": "evidence_card",
        "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]],
        "repeat_header": True,
        "group_id": "grp-wang",
    }
    draft._check_block(card_block)

    grid_block = {
        "type": "image_grid",
        "columns": 2,
        "min_row_height_cm": 5.2,
        "cells": [
            {"label": "法定代表人身份证正面", "evidence_id": "ev-lic"},
            {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】"},
        ],
    }
    draft._check_block(grid_block)

    doc = Document()
    draft._block(doc, card_block, draft.DocumentStyle())
    draft._block(doc, grid_block, draft.DocumentStyle())

    assert len(doc.tables) == 2
    # 1. Inspect evidence_card table: 3 rows (2 repeating headers + 1 split-allowed merged image body)
    t_card = doc.tables[0]
    assert len(t_card.rows) == 3
    trs = t_card._tbl.findall(qn("w:tr"))
    assert trs[0].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is not None
    assert trs[1].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is not None
    assert trs[2].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is None
    # Body row MUST NOT have cantSplit so multi-page scans break smoothly under repeating header
    assert trs[2].find(f"./{qn('w:trPr')}/{qn('w:cantSplit')}") is None
    assert len(trs[2].findall(f".//{qn('w:drawing')}")) == 2

    # 2. Inspect image_grid table: 1 row x 2 cols, left has 1 image, right has red-yellow TODO placeholder
    t_grid = doc.tables[1]
    assert len(t_grid.rows) == 1 and len(t_grid.columns) == 2
    assert len(t_grid.cell(0, 0)._tc.findall(f".//{qn('w:drawing')}")) == 1
    assert "粘贴法定代表人身份证反面" in t_grid.cell(0, 1).text

    # Validation rejects passing both group_id and evidence_ids on evidence_card
    with pytest.raises(ValueError, match="不可同时传"):
        draft._check_block({
            "type": "evidence_card",
            "header_rows": [["姓名", "职务"]],
            "group_id": "grp-wang",
            "evidence_ids": ["ev-w1"],
        })


def test_guardrail_checks_unknown_evidence_and_mounted_credentials_in_new_blocks(tmp_path: Path):
    _, loaded = _build_fixture_manifest(tmp_path)

    # 1. Unknown group_id inside evidence_card is caught by guardrail
    bad_docs = {
        "bid": [
            ("ch_pers", [
                {"type": "heading", "text": "人员证明", "level": 1},
                {"type": "evidence_card", "header_rows": [["姓名", "职务"], ["张三", "项目经理"]], "group_id": "grp-missing"},
            ])
        ],
        "issues": [("todo", [{"type": "p", "text": "P0 补齐签章。"}])],
    }
    findings: list[dict] = []
    guardrail._check_evidence_and_gaps(bad_docs, loaded, findings)
    assert any(f["rule"] == "unknown_evidence" and "grp-missing" in f["issue"] for f in findings)

    # 2. Mounting business_license inside image_grid counts as mounted in _check_missed_archive_credentials
    ok_docs = {
        "bid": [
            ("ch_qual", [
                {"type": "heading", "text": "营业执照", "level": 1},
                {"type": "image_grid", "columns": 1, "cells": [{"label": "营业执照", "group_id": "grp-lic"}]},
            ])
        ],
        "issues": [("todo", [{"type": "p", "text": "营业执照已挂载。"}])],
    }
    findings2: list[dict] = []
    guardrail._check_missed_archive_credentials(ok_docs, loaded, findings2)
    assert not findings2
