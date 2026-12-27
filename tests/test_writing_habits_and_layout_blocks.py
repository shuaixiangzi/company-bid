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
    WritingHabitSampleRequest,
    _frozen_habit_item,
    compile_visual_config,
    render_habit_sample_docx,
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
    expired_file = tmp_path / "expired-certificates.json"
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
        "expired_certificates": {"path": str(expired_file), "sha256": sha256(expired_file.read_bytes()).hexdigest()},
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
    assert summary["expired_certificates"][0]["title"] == "安全生产许可证"
    assert summary["expired_certificates"][0]["valid_through"] == "2026-10-16"
    assert "过期" in summary["expired_certificates_notice"]
    assert "安全生产许可证" in summary["expired_certificates_notice"]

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


def test_builtin_human_copy_has_zero_programmer_jargon():
    forbidden = ("evidence_card", "image_grid", "source_table", "writing_preflight", "header_rows", "repeat_header")
    for item in DEFAULT_WRITING_HABITS:
        assert isinstance(item.get("visual_config"), dict) and item["visual_config"].get("kind")
        for field in ("title", "trigger_hint", "when_to_skip"):
            text = str(item.get(field) or "")
            for bad in forbidden:
                assert bad not in text, f"{item['habit_id']}.{field} leaked jargon {bad!r}: {text}"
        extra_notes = str((item.get("visual_config") or {}).get("extra_notes") or "")
        for bad in forbidden:
            assert bad not in extra_notes, f"{item['habit_id']}.visual_config.extra_notes leaked jargon {bad!r}"


def test_compile_visual_config_generates_accurate_ai_specs():
    # 1. Custom 3-column proof_card compiles exact header_rows & repeat_header into AI guidance + JSON
    g1, b1, ex1 = compile_visual_config({
        "kind": "proof_card",
        "columns": [
            {"label": "姓名", "sample": "张明", "field_hint": "人员姓名"},
            {"label": "职务", "sample": "技术负责人", "field_hint": "本次拟任职务"},
            {"label": "职称", "sample": "高级工程师", "field_hint": "职称等级"},
        ],
        "repeat_header": True,
        "role_order": ["项目经理", "技术负责人"],
        "missing_placeholder": "【待办-P1：补齐社保】",
        "extra_notes": "严禁沿用旧岗位",
    })
    assert b1 == ["evidence_card"]
    parsed1 = json.loads(ex1)
    assert parsed1["type"] == "evidence_card"
    assert parsed1["header_rows"] == [["姓名", "职务", "职称"], ["张明", "技术负责人", "高级工程师"]]
    assert parsed1["repeat_header"] is True
    assert "项目经理 → 技术负责人" in g1 and "严禁沿用旧岗位" in g1

    # 2. Custom 2-col 4-cell image_grid
    g2, b2, ex2 = compile_visual_config({
        "kind": "image_grid",
        "columns": 2,
        "min_row_height_cm": 4.8,
        "cells": [
            {"label": "法人正面", "placeholder": "【待办-P0：粘法人正面】"},
            {"label": "法人反面", "placeholder": "【待办-P0：粘法人反面】"},
            {"label": "代理人正面", "placeholder": "【待办-P0：粘代理人正面】"},
            {"label": "代理人反面", "placeholder": "【待办-P0：粘代理人反面】"},
        ],
    })
    assert b2 == ["image_grid"]
    parsed2 = json.loads(ex2)
    assert parsed2["columns"] == 2
    assert parsed2["min_row_height_cm"] == 4.8
    assert len(parsed2["cells"]) == 4
    assert "法人正面" in g2 and "代理人反面" in g2

    # 3. ordered_sections
    g3, b3, ex3 = compile_visual_config({
        "kind": "ordered_sections",
        "lead_section": "信用承诺函",
        "one_heading_per_item": True,
        "items": [{"title": "信用中国", "note": "失信查询"}, {"title": "裁判文书网", "note": "无行贿"}],
    })
    assert b3 == ["group"] and ex3 == ""
    assert "信用承诺函" in g3 and "(1) 信用中国" in g3 and "(2) 裁判文书网" in g3


@pytest.mark.parametrize("habit", list(DEFAULT_WRITING_HABITS), ids=[h["habit_id"] for h in DEFAULT_WRITING_HABITS])
def test_render_habit_sample_docx_for_all_builtins(habit: dict):
    req = WritingHabitSampleRequest(
        title=habit["title"],
        chapter_scope=habit["chapter_scope"],
        trigger_hint=habit["trigger_hint"],
        when_to_skip=habit["when_to_skip"],
        guidance=habit["guidance"],
        visual_config=habit["visual_config"],
    )
    raw_bytes, filename = render_habit_sample_docx(req)
    assert filename.startswith("写标样例-") and filename.endswith(".docx")
    assert len(raw_bytes) > 4000

    doc = Document(BytesIO(raw_bytes))
    kind = habit["visual_config"]["kind"]
    if kind == "proof_card":
        assert len(doc.tables) == 1
        trs = doc.tables[0]._tbl.findall(qn("w:tr"))
        assert len(trs) == 3
        assert trs[0].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is not None
        assert trs[1].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is not None
        assert trs[2].find(f"./{qn('w:trPr')}/{qn('w:cantSplit')}") is None
        assert len(trs[2].findall(f".//{qn('w:drawing')}")) == 2
    elif kind == "image_grid":
        assert len(doc.tables) == 1
        assert len(doc.tables[0].columns) == 2
        all_text = "\n".join(c.text for r in doc.tables[0].rows for c in r.cells)
        assert "法定代表人身份证正面" in all_text and "法定代表人身份证反面" in all_text
    elif kind == "index_links":
        assert len(doc.tables) == 1
        xml_str = doc.element.xml
        assert "PAGEREF demo_lic" in xml_str
        assert "w:anchor=\"demo_lic\"" in xml_str
        bookmarks = doc.element.findall(f".//{qn('w:bookmarkStart')}")
        bm_map = {b.get(qn("w:name")): b.get(qn("w:id")) for b in bookmarks}
        assert bm_map.get("demo_lic") == "1"
        assert bm_map.get("demo_pm") == "2"


def test_render_habit_sample_docx_custom_rule():
    req = WritingHabitSampleRequest(
        title="报价清单汇总要求",
        chapter_scope="报价清单",
        trigger_hint="含分项报价表时适用",
        when_to_skip="招标提供固定报价模板时优先用招标模板",
        guidance="合计行加粗居中，金额保留两位小数。",
        visual_config={"kind": "custom_rule", "extra_notes": "合计行加粗居中，金额保留两位小数。"},
    )
    raw_bytes, filename = render_habit_sample_docx(req)
    assert filename.endswith(".docx")
    doc = Document(BytesIO(raw_bytes))
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "报价清单汇总要求" in full_text
    assert "合计行加粗居中" in full_text


def test_extract_docx_habit_digest_roundtrip_structures(tmp_path: Path):
    from company_bid.platform.archive_assistant_provider import ArchiveAssistantError
    from company_bid.platform.writing_habit_extractor import extract_docx_habit_digest

    by_id = {h["habit_id"]: h for h in DEFAULT_WRITING_HABITS}

    # 1. proof_card sample -> detects 3x2 table, repeat_header_rows=[0, 1], merged body cell with 2 images
    h_card = by_id["personnel_proof_card"]
    raw_card, _ = render_habit_sample_docx(
        WritingHabitSampleRequest(
            title=h_card["title"],
            visual_config=h_card["visual_config"],
        )
    )
    card_path = tmp_path / "card.docx"
    card_path.write_bytes(raw_card)
    d_card = extract_docx_habit_digest(card_path, filename="card.docx")
    assert d_card["stats"]["tables"] == 1
    assert d_card["stats"]["repeat_header_tables"] == 1
    assert d_card["stats"]["images"] == 2
    tbl_card = next(b for b in d_card["blocks"] if b["type"] == "table")
    assert tbl_card["repeat_header_rows"] == [0, 1]
    assert tbl_card["rows_count"] == 3 and tbl_card["cols_count"] == 2
    assert tbl_card["rows_preview"][2]["cells"][0]["col_span"] == 2
    assert tbl_card["rows_preview"][2]["cells"][0]["image_count"] == 2

    # 2. image_grid sample -> detects 2-col table, min row height >= 5cm, TODO highlight
    h_grid = by_id["id_card_pair_grid"]
    raw_grid, _ = render_habit_sample_docx(
        WritingHabitSampleRequest(
            title=h_grid["title"],
            visual_config=h_grid["visual_config"],
        )
    )
    grid_path = tmp_path / "grid.docx"
    grid_path.write_bytes(raw_grid)
    d_grid = extract_docx_habit_digest(grid_path, filename="grid.docx")
    tbl_grid = next(b for b in d_grid["blocks"] if b["type"] == "table")
    assert tbl_grid["cols_count"] == 2
    assert tbl_grid["max_row_height_cm"] >= 5.0
    assert tbl_grid["rows_preview"][0]["cells"][0].get("has_todo_highlight") is True

    # 3. index_links sample -> detects PAGEREF + internal hyperlinks
    h_idx = by_id["review_index_fine_links"]
    raw_idx, _ = render_habit_sample_docx(
        WritingHabitSampleRequest(
            title=h_idx["title"],
            visual_config=h_idx["visual_config"],
        )
    )
    idx_path = tmp_path / "idx.docx"
    idx_path.write_bytes(raw_idx)
    d_idx = extract_docx_habit_digest(idx_path, filename="idx.docx")
    assert d_idx["stats"]["has_pageref_fields"] is True
    assert d_idx["stats"]["has_internal_hyperlinks"] is True

    # 4. Completely empty docx -> clean 422 ArchiveAssistantError
    empty_path = tmp_path / "empty.docx"
    Document().save(empty_path)
    with pytest.raises(ArchiveAssistantError) as exc_info:
        extract_docx_habit_digest(empty_path, filename="empty.docx")
    assert exc_info.value.status == 422
    assert exc_info.value.code == "habit_extract_empty_docx"


def test_extract_writing_habit_from_docx_normalization_and_jargon_guard(tmp_path: Path, monkeypatch):
    from company_bid.platform import writing_habit_extractor as ext

    h_grid = next(h for h in DEFAULT_WRITING_HABITS if h["habit_id"] == "id_card_pair_grid")
    raw_grid, _ = render_habit_sample_docx(
        WritingHabitSampleRequest(title=h_grid["title"], visual_config=h_grid["visual_config"])
    )
    docx_path = tmp_path / "id_sample.docx"
    docx_path.write_bytes(raw_grid)

    # Simulate strict JSON returned by DeepSeek (including integer min_row_height_cm & leaked jargon)
    fake_llm_json = json.dumps({
        "title": "法人与代理人身份证四格并排框",
        "chapter_scope": "身份与授权",
        "bid_types": ["通用", "施工工程"],
        "trigger_hint": "使用 image_grid 粘贴法人与授权代表身份证正反面。",
        "when_to_skip": "若招标文件自带 writing_preflight.required_docx_response_tables 原表则优先用原表。",
        "visual_config": {
            "kind": "image_grid",
            "grid_columns": 2,
            "min_row_height_cm": 5,
            "cells": [
                {"label": "法定代表人身份证正面", "placeholder": "【待办-P0：粘贴正面】"},
                {"label": "法定代表人身份证反面", "placeholder": "【待办-P0：粘贴反面】"},
            ],
            "extra_notes": "若使用 evidence_card 不合适时改用本粘贴框。",
        },
        "extraction_summary": "识别到 2 列身份证粘贴表，行高约 5.2cm，已自动生成多列并排粘贴框配置。",
    }, ensure_ascii=False)

    parsed_strict = ext.ExtractedWritingHabitOutput.model_validate_json(fake_llm_json, strict=True)
    captured: dict = {}

    def _fake_json_call(library, operation, payload, instructions, schema, *, max_tokens=4000):
        captured["operation"] = operation
        captured["user_hint"] = payload.get("user_hint")
        captured["tables"] = payload["docx_structure"]["stats"]["tables"]
        assert schema is ext.ExtractedWritingHabitOutput
        return parsed_strict

    monkeypatch.setattr(ext, "json_call", _fake_json_call)

    res = ext.extract_writing_habit_from_docx(
        object(),
        docx_path,
        filename="id_sample.docx",
        user_hint="只看身份证并排粘贴框",
    )
    assert captured["operation"] == "writing_habit_extract"
    assert captured["user_hint"] == "只看身份证并排粘贴框"
    assert captured["tables"] == 1

    draft_data = res["draft"]
    # Jargon sanitized out of all human-facing fields
    for field in ("title", "trigger_hint", "when_to_skip"):
        assert "image_grid" not in draft_data[field]
        assert "writing_preflight" not in draft_data[field]
    assert "evidence_card" not in draft_data["visual_config"]["extra_notes"]

    # grid_columns mapped cleanly to canonical visual_config.columns
    assert draft_data["visual_config"]["kind"] == "image_grid"
    assert draft_data["visual_config"]["columns"] == 2
    assert draft_data["visual_config"]["min_row_height_cm"] == 5.0
    assert draft_data["block_types"] == ["image_grid"]
    assert json.loads(draft_data["example_json"])["type"] == "image_grid"

    # Draft payload validates directly against WritingHabitCreate
    validated = WritingHabitCreate(**draft_data)
    assert validated.title == "法人与代理人身份证四格并排框"


def test_extract_upload_path_bypass_16kb_request_body_limit():
    from company_bid.platform import api as platform_api
    from company_bid.platform.writing_habit_extractor import MAX_HABIT_SNIPPET_BYTES

    assert platform_api._UPLOAD_PATH.fullmatch("/company/writing-habits/extract-from-docx") is not None
    assert platform_api._UPLOAD_PATH.fullmatch("/company/personnel-groups/grp-1/social-security") is not None
    assert MAX_HABIT_SNIPPET_BYTES >= 200 * 1024 * 1024


def test_extract_normalizer_cleans_bid_types_and_missing_placeholder():
    from company_bid.platform.writing_habit_extractor import (
        ExtractedWritingHabitOutput,
        normalize_extracted_habit,
    )

    raw = ExtractedWritingHabitOutput.model_validate({
        "title": "人员资质跨页表头卡",
        "chapter_scope": "人员管理",
        "bid_types": ["人员管理"],
        "trigger_hint": "展示人员证照扫描件时使用跨页表头卡片。",
        "when_to_skip": "招标文件提供原表时以招标文件为准。",
        "visual_config": {
            "kind": "proof_card",
            "columns": [{"label": "姓名", "sample": "张三", "field_hint": "人员姓名"}],
            "repeat_header": True,
            "role_order": ["项目经理"],
            "missing_placeholder": "补齐该人员近三个月社保扫描件",
            "extra_notes": "职务与机构表保持一致。",
        },
        "extraction_summary": "识别到人员证照跨页表头卡。",
    })
    out = normalize_extracted_habit(raw, filename="人员2.docx", stats={"paragraphs": 2, "tables": 1, "images": 11})
    assert out["draft"]["bid_types"] == ["通用"]
    assert out["draft"]["visual_config"]["missing_placeholder"].startswith("【待办-P1：")

    # Also collapses redundant ["通用", "施工工程", "技术服务"] -> ["通用"]
    raw2 = raw.model_copy(update={"bid_types": ["施工工程", "技术服务", "通用"]})
    out2 = normalize_extracted_habit(raw2, filename="人员2.docx", stats={"paragraphs": 2, "tables": 1, "images": 11})
    assert out2["draft"]["bid_types"] == ["通用"]


def test_draft_write_schema_has_no_header_rows_type_collision_and_single_page_break(tmp_path: Path, monkeypatch):
    _, loaded = _build_fixture_manifest(tmp_path)
    monkeypatch.setattr(knowledge, "_knowledge", lambda: loaded)

    # 1. draft_write JSON schema must NOT force header_rows to type=array (collides with table integer header_rows!)
    write_tool = next(t for t in draft.tool_specs() if t["name"] == "draft_write")
    block_props = write_tool["inputSchema"]["properties"]["blocks"]["items"]["properties"]
    assert "header_rows" not in block_props or block_props["header_rows"].get("type") != "array"

    # Both table (integer header_rows) and evidence_card (2D array header_rows) validate cleanly
    draft._check_block({"type": "table", "rows": [["A", "B"], ["1", "2"]], "header_rows": 1})
    draft._check_block({"type": "evidence_card", "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]], "group_id": "grp-wang"})
    with pytest.raises(ValueError, match="非负整数"):
        draft._check_block({"type": "table", "rows": [["A", "B"], ["1", "2"]], "header_rows": [["A", "B"]]})

    # 2. Full _render with page_break_before=True on evidence_card must NOT emit a double blank-page break,
    #    and a heading following evidence_card cleanly starts on a new page!
    out_docx = tmp_path / "rendered.docx"
    draft._render(
        "bid",
        [
            ("ch_pers", [
                {"type": "heading", "level": 1, "text": "人员证明"},
                {"type": "evidence_card", "page_break_before": True, "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]], "group_id": "grp-wang"},
                {"type": "heading", "level": 2, "text": "技术负责人—朱桂伟"},
                {"type": "p", "text": "正文段落。"},
            ])
        ],
        out_docx,
        "测试项目",
    )
    doc = Document(str(out_docx))
    # Must NOT have an explicit <w:br w:type="page"/> paragraph right before the evidence_card table
    explicit_brs = doc.element.body.xpath(".//w:br[@w:type='page']")
    assert len(explicit_brs) == 0
    # Card header first cell carries pageBreakBefore (1 break only) AND following heading carries pageBreakBefore
    card_p = doc.tables[0].cell(0, 0).paragraphs[0]
    assert card_p.paragraph_format.page_break_before is True
    next_h = next(p for p in doc.paragraphs if "技术负责人" in p.text)
    assert next_h.paragraph_format.page_break_before is True


def test_expired_certificates_survives_observability_redaction():
    from company_bid.observability import redact_payload

    sample = {
        "platform_expired_certificates": [
            {"category": "qualification_certificate", "title": "安全生产许可证", "valid_through": "2026-10-16", "days_expired": 70}
        ],
        "expired_certificates": [
            {"category": "qualification_certificate", "title": "高新技术企业证书", "valid_through": "2026-11-09", "days_expired": 46}
        ],
    }
    redacted = redact_payload(sample)
    assert isinstance(redacted["platform_expired_certificates"], list)
    assert redacted["platform_expired_certificates"][0]["title"] == "安全生产许可证"
    assert isinstance(redacted["expired_certificates"], list)
    assert redacted["expired_certificates"][0]["title"] == "高新技术企业证书"


def test_compact_table_todo_anchor_highlighting_and_guardrail():
    # 1. Compact table-cell anchor 【待办-P1-#1】 highlights red+yellow and passes guardrail when #1 is explained below
    docs_ok = {
        "bid": [
            ("org", [
                {"type": "heading", "level": 1, "text": "项目管理机构"},
                {"type": "table", "header_rows": 1, "rows": [["岗位", "姓名", "备注"], ["项目经理", "王力志", "【待办-P1-#1】"]]},
                {"type": "p", "text": "【待办-P1：#1 请经办核实项目经理人选及近三个月社保。】"},
            ])
        ],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings: list[dict] = []
    counts = guardrail._check_todo_markers(docs_ok, findings)
    assert not findings
    assert counts["P1"] == 2

    # Word renderer applies yellow highlight + red bold to 【待办-P1-#1】
    doc = Document()
    draft._block(doc, docs_ok["bid"][0][1][1], draft.DocumentStyle())
    cell_runs = doc.tables[0].cell(1, 2).paragraphs[0].runs
    assert any("【待办-P1-#1】" in r.text and r.font.highlight_color is not None and r.bold for r in cell_runs)

    # 2. Orphan unexplained anchor #9 is caught cleanly by guardrail
    docs_orphan = {
        "bid": [
            ("org", [
                {"type": "table", "header_rows": 1, "rows": [["岗位", "备注"], ["项目经理", "【待办-P1-#9】"]]},
            ])
        ],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings_orphan: list[dict] = []
    guardrail._check_todo_markers(docs_orphan, findings_orphan)
    assert any(f["rule"] == "nonstandard_todo_marker" and "#9" in f["issue"] for f in findings_orphan)


def test_source_table_cell_edits_replaces_any_template_cell_with_zero_regexes(tmp_path: Path):
    # Pure empty-cell _fillable_slots + universal LLM-driven cell_edits([row, col, before, after])
    # works on ANY tender template text (***, blank units like "    台", checkboxes "□是 □否",
    # inline quotes preserving non-competitive safety fee) without any brittle keyword regexes!
    src = Document()
    t1 = src.add_table(rows=2, cols=1)
    t1.cell(0, 0).text = "类似项目：\n1、***项目，合同额***万元；\n2、***项目，合同额***万元；\n"
    t1.cell(1, 0).text = "近年受上级奖励和处罚情况：\n\n\n"
    t2 = src.add_table(rows=3, cols=2)
    t2.cell(0, 0).text = "项目名称"
    t2.cell(0, 1).text = "XX管道防腐修复工程（项目名称）"
    t2.cell(1, 0).text = "报价"
    t2.cell(1, 1).text = "小写              元（税率   %）；不含税：          元\n安全生产费：不含税10674.89元（不可竞争费）。"
    t2.cell(2, 0).text = "备    注"
    t2.cell(2, 1).text = ""
    t3 = src.add_table(rows=2, cols=4)
    t3.cell(0, 0).text = "拟投入设备"
    t3.cell(0, 1).text = "    台"
    t3.cell(0, 2).text = "是否接受"
    t3.cell(0, 3).text = "□是  □否"
    t3.cell(1, 0).text = "毕业学校"
    t3.cell(1, 1).merge(t3.cell(1, 3)).text = "年毕业于                  学校            专业"

    docx_path = tmp_path / "tender_forms.docx"
    src.save(docx_path)

    # 1. _fillable_slots is pure empty-cell detection (zero business regex guessing)
    g1 = knowledge._docx_table(src.tables[0])
    s1 = knowledge.Knowledge._docx_slots(g1, 0, len(g1["rows"]))
    assert s1 == []
    g2 = knowledge._docx_table(src.tables[1])
    s2 = knowledge.Knowledge._docx_slots(g2, 0, len(g2["rows"]))
    assert {(s["row"], s["column"]) for s in s2} == {(2, 1)}

    # 2. cell_edits surgically updates t1 (*** + trailing blank prompt) with multi-line output & TODO highlight
    original = Document(docx_path)
    native1 = {"body_index": 0, "fillable_slots": s1}
    blk1 = {
        "type": "source_table",
        "source_id": "tender-1",
        "block": 1,
        "cell_edits": [
            [0, 0, "1、***项目，合同额***万元；\n2、***项目，合同额***万元；", "1、海南管网项目，合同额38.99万元；\n2、云南阴保整改项目，合同额116.21万元。"],
            [1, 0, "近年受上级奖励和处罚情况：", "近年受上级奖励和处罚情况：\n【待办-P2-#1】"],
        ],
    }
    rendered1 = draft._prepared_docx_table(blk1, original, native1)
    out1 = Document()
    out1.element.body.sectPr.addprevious(rendered1)
    assert "海南管网项目" in out1.tables[0].cell(0, 0).text
    assert "云南阴保整改项目" in out1.tables[0].cell(0, 0).text
    assert "***" not in out1.tables[0].cell(0, 0).text
    assert "【待办-P2-#1】" in out1.tables[0].cell(1, 0).text

    # 3. cell_edits on t2 preserves untouched safety-fee sentence while editing blanks + fills empty remark cell!
    native2 = {"body_index": 1, "fillable_slots": s2}
    blk2 = {
        "type": "source_table",
        "source_id": "tender-1",
        "block": 2,
        "fills": [[2, 1, "【待办-P2-#2】"]],
        "cell_edits": [
            [0, 1, "（项目名称）", ""],
            [1, 1, "小写              元（税率   %）；不含税：          元", "小写【待办-P1-#1】元（税率9%）；不含税：【待办-P1-#1】元"],
        ],
    }
    rendered2 = draft._prepared_docx_table(blk2, original, native2)
    out2 = Document()
    out2.element.body.sectPr.addprevious(rendered2)
    assert out2.tables[0].cell(0, 1).text == "XX管道防腐修复工程"
    assert "安全生产费：不含税10674.89元（不可竞争费）。" in out2.tables[0].cell(1, 1).text
    assert "【待办-P1-#1】" in out2.tables[0].cell(1, 1).text
    assert out2.tables[0].cell(2, 1).text == "【待办-P2-#2】"

    # 4. Works on arbitrary unseen patterns ("    台", "□是  □否", merged cell "年毕业于...学校...专业")!
    g3 = knowledge._docx_table(src.tables[2])
    native3 = {"body_index": 2, "fillable_slots": knowledge.Knowledge._docx_slots(g3, 0, len(g3["rows"]))}
    blk3 = {
        "type": "source_table",
        "source_id": "tender-1",
        "block": 3,
        "cell_edits": [
            [0, 1, "    台", "6台"],
            [0, 3, "□是", "☑是"],
            [1, 1, "年毕业于                  学校            专业", "2015年毕业于中国石油大学油气储运专业"],
        ],
    }
    rendered3 = draft._prepared_docx_table(blk3, original, native3)
    out3 = Document()
    out3.element.body.sectPr.addprevious(rendered3)
    assert out3.tables[0].cell(0, 1).text == "6台"
    assert out3.tables[0].cell(0, 3).text == "☑是  □否"
    assert "中国石油大学" in out3.tables[0].cell(1, 1).text

    # 5. Safety rejections: missing before, ambiguous before, merge interior, and fill/edit overlap
    with pytest.raises(ValueError, match="未找到原文片段"):
        draft._prepared_docx_table(
            {"type": "source_table", "source_id": "tender-1", "block": 2, "cell_edits": [[0, 0, "不存在的文字", "改"]]},
            original, native2,
        )
    with pytest.raises(ValueError, match="合并格内部"):
        draft._prepared_docx_table(
            {"type": "source_table", "source_id": "tender-1", "block": 3, "cell_edits": [[1, 2, "学校", "大学"]]},
            original, native3,
        )
    with pytest.raises(ValueError, match="不可同时出现"):
        draft._check_block({
            "type": "source_table", "source_id": "tender-1", "block": 2,
            "fills": [[2, 1, "a"]], "cell_edits": [[2, 1, "x", "y"]],
        })

    # 6. Guardrail scans TODO markers inside cell_edits!
    docs_guard = {
        "bid": [("quote", [blk2, {"type": "p", "text": "【待办-P1：#1 填报含税/不含税报价；#2 备注栏核填。】"}])],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings: list[dict] = []
    guardrail._check_todo_markers(docs_guard, findings)
    assert any(f["rule"] == "nonstandard_todo_marker" for f in findings)

    docs_guard["bid"][0][1][1:] = [
        {"type": "p", "text": "【待办-P1：#1 填报含税/不含税报价】"},
        {"type": "p", "text": "【待办-P2：#2 备注栏核填】"},
    ]
    findings = []
    counts = guardrail._check_todo_markers(docs_guard, findings)
    assert not findings
    assert counts["P1"] >= 2 and counts["P2"] >= 1


def test_docx_paragraph_layout_cues_and_source_section_cloning(tmp_path: Path, monkeypatch):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement

    src = Document()
    # Block 1: pure page-break spacer paragraph
    p_brk = src.add_paragraph("")
    br = OxmlElement("w:br")
    br.set(qn("w:type"), "page")
    p_brk.add_run()._r.append(br)
    # Block 2: centered Heading 3
    h3 = src.add_heading("一、报价函", level=3)
    h3.alignment = WD_ALIGN_PARAGRAPH.CENTER
    # Block 3: ordinary body paragraph (1.5x line spacing, 2-char indent -> no extra layout cue keys!)
    p_body = src.add_paragraph("1．我方愿意以总报价人民币________元响应本项目（项目名称）。")
    p_body_ppr = p_body._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:line"), "360")
    sp.set(qn("w:lineRule"), "auto")
    p_body_ppr.append(sp)
    ind2 = OxmlElement("w:ind")
    ind2.set(qn("w:firstLineChars"), "200")
    p_body_ppr.append(ind2)
    # Block 4: empty spacer before signoff
    src.add_paragraph("")
    # Block 5: signoff line with firstLineChars=1400
    p_sig1 = src.add_paragraph("响应人（盖章）：")
    ind14 = OxmlElement("w:ind")
    ind14.set(qn("w:firstLineChars"), "1400")
    p_sig1._p.get_or_add_pPr().append(ind14)
    # Block 6: address line with firstLineChars=1400
    p_addr = src.add_paragraph("地址：")
    ind14b = OxmlElement("w:ind")
    ind14b.set(qn("w:firstLineChars"), "1400")
    p_addr._p.get_or_add_pPr().append(ind14b)
    # Block 7: date line with right alignment
    p_date = src.add_paragraph("日期：____年__月__日")
    p_date.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    # Block 8: table (must be rejected if included in source_section!)
    t_after = src.add_table(rows=1, cols=2)
    t_after.cell(0, 0).text = "栏位"
    t_after.cell(0, 1).text = ""

    docx_path = tmp_path / "tender_letter.docx"
    src.save(docx_path)
    raw_docx = docx_path.read_bytes()

    # 1. Verify objective OOXML layout cues in _docx_blocks
    blocks = knowledge.Knowledge._docx_blocks(raw_docx)
    assert blocks[0].get("page_break") is True
    assert blocks[1].get("align") == "center" and blocks[1].get("heading_level") == 3
    # Ordinary 2-char body paragraph emits NO clutter cues
    assert "page_break" not in blocks[2] and "align" not in blocks[2] and "indent_chars" not in blocks[2]
    assert blocks[4].get("indent_chars") == 14.0
    assert blocks[6].get("align") == "right"

    # Build minimal manifest including this tender DOCX
    manifest_file, loaded = _build_fixture_manifest(tmp_path)
    manifest_data = json.loads(manifest_file.read_text("utf-8"))
    manifest_data["docx"] = [{
        "source_id": "tender-docx", "title": "招标文件.docx", "path": str(docx_path),
        "sha256": sha256(raw_docx).hexdigest(), "role": "tender",
    }]
    manifest_file.write_text(json.dumps(manifest_data, ensure_ascii=False), encoding="utf-8")
    loaded2 = knowledge.Knowledge(str(manifest_file))
    monkeypatch.setattr(knowledge, "_knowledge", lambda: loaded2)

    # 2. docx_section_blocks accepts pure paragraph range and rejects table-containing range
    sec_info = loaded2.docx_section_blocks("tender-docx", 1, 7)
    assert len(sec_info["blocks"]) == 7
    assert draft._source_section_ends_with_signoff(sec_info) is True
    with pytest.raises(knowledge.EvidenceError, match="仅支持纯段落区间"):
        loaded2.docx_section_blocks("tender-docx", 3, 8)

    # 3. Render with source_section (2-tuple + 3-tuple edits, including TODO highlight) & verify pagination after signoff
    out_docx = tmp_path / "cloned_letter.docx"
    sec_block = {
        "type": "source_section",
        "source_id": "tender-docx",
        "start_block": 3,
        "end_block": 7,
        "edits": [
            ["________元响应本项目（项目名称）", "【待办-P1-#1】元响应本项目"],
            [5, "响应人（盖章）：", "响应人（盖章）：青岛雅合科技发展有限公司"],
            [6, "地址：", "地址：青岛市黄岛区"],
        ],
    }
    draft._render(
        "bid",
        [
            ("quote", [
                {"type": "heading", "level": 1, "text": "一、报价函"},
                sec_block,
                {"type": "p", "text": "【待办-P1-#1：核填最终报价总价。】"},
                {"type": "heading", "level": 2, "text": "（二）投标函附录"},
                {"type": "table", "rows": [["项目", "内容"], ["工期", "30天"]]},
            ])
        ],
        out_docx,
        "测试项目",
    )
    rendered = Document(out_docx)
    # Zero leaked page breaks or outline levels inside cloned paragraphs
    assert len(rendered.element.body.xpath(".//w:br[@w:type='page']")) == 0
    # Body paragraph kept line="360" & TODO highlight; signoff kept firstLineChars="1400" & right align!
    body_p = next(p for p in rendered.paragraphs if "我方愿意以总报价" in p.text)
    assert body_p._p.xpath("./w:pPr/w:spacing/@w:line") == ["360"]
    assert any("【待办-P1-#1】" in r.text and r.bold and r._r.xpath("./w:rPr/w:highlight[@w:val='yellow']") for r in body_p.runs)
    sig_p = next(p for p in rendered.paragraphs if "青岛雅合科技发展有限公司" in p.text)
    assert sig_p._p.xpath("./w:pPr/w:ind/@w:firstLineChars") == ["1400"]
    date_p = next(p for p in rendered.paragraphs if "____年__月__日" in p.text)
    assert date_p._p.xpath("./w:pPr/w:jc/@w:val") == ["right"]
    # Heading after signed source_section + trailing TODO note automatically breaks onto a new page!
    app_h = next(p for p in rendered.paragraphs if "投标函附录" in p.text)
    assert app_h.paragraph_format.page_break_before is True

    # 4. Guardrail catches invalid source_section edits as hard rule docx_source_section_invalid
    bad_docs = {
        "bid": [("quote", [{
            "type": "source_section", "source_id": "tender-docx", "start_block": 3, "end_block": 7,
            "edits": [["不存在的原文", "替换"]],
        }])],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    g_findings: list[dict] = []
    guardrail._check_docx_response_tables(loaded2, bad_docs, g_findings)
    assert any(f["rule"] == "docx_source_section_invalid" for f in g_findings)
    assert guardrail.rule_tier("docx_source_section_invalid") == "hard"


def test_signoff_cluster_right_indent_and_universal_business_pagination(tmp_path: Path, monkeypatch):
    _, loaded = _build_fixture_manifest(tmp_path)
    monkeypatch.setattr(knowledge, "_knowledge", lambda: loaded)

    out = tmp_path / "pagination_and_signoff.docx"
    chapters = [
        ("cover", [{"type": "title", "text": "响应文件"}]),
        ("toc", [{"type": "heading", "text": "目　录"}, {"type": "toc"}]),
        ("review_index", [
            {"type": "heading", "level": 1, "text": "评审索引表"},
            {"type": "heading", "level": 2, "text": "（一）初步评审索引表"},
            {"type": "table", "header_rows": 1, "rows": [["序号", "标准", "位置"], ["1", "执照", "第1页"]]},
            {"type": "heading", "level": 2, "text": "（二）详细评审索引表"},
            {"type": "table", "header_rows": 1, "rows": [["序号", "标准", "位置"], ["1", "业绩", "第2页"]]},
        ]),
        ("quote", [
            {"type": "heading", "level": 1, "text": "一、报价函"},
            {"type": "p", "text": "1. 我方承诺响应本次采购全部条款。"},
            {"type": "p", "text": "响应人（盖章）：青岛雅合科技发展有限公司"},
            {"type": "p", "text": "法定代表人或委托代理人（签字）：【待办-P1：签字】"},
            {"type": "p", "text": "地址：青岛市黄岛区"},
            {"type": "p", "text": "电话：0532-86672018"},
            {"type": "p", "text": "邮编：266555"},
            {"type": "p", "text": "日期：____年__月__日"},
            {"type": "heading", "level": 2, "text": "（二）投标函附录"},
            {"type": "table", "header_rows": 1, "rows": [["条款", "约定"], ["质保期", "12个月"]]},
        ]),
        ("org", [
            {"type": "heading", "level": 1, "text": "九、项目管理机构"},
            {"type": "heading", "level": 2, "text": "（一）项目管理机构组成表"},
            {"type": "table", "header_rows": 1, "rows": [["岗位", "姓名"], ["项目经理", "王力志"]]},
            {"type": "heading", "level": 2, "text": "（二）主要人员简历表"},
            {"type": "heading", "level": 3, "text": "1、项目经理—王力志"},
            {"type": "table", "header_rows": 0, "rows": [["姓名", "王力志"], ["职务", "项目经理"]]},
            {"type": "evidence_card", "header_rows": [["姓名", "职务"], ["王力志", "项目经理"]], "group_id": "grp-wang"},
            {"type": "p", "text": "【待办-P1：请核对王力志社保原件。】"},
            {"type": "heading", "level": 3, "text": "2、技术负责人—朱桂伟"},
            {"type": "table", "header_rows": 0, "rows": [["姓名", "朱桂伟"], ["职务", "技术负责人"]]},
        ]),
        ("others", [
            {"type": "heading", "level": 1, "text": "十六、其他材料"},
            {"type": "p", "text": "以下按采购文件要求提交相关承诺书："},
            {"type": "heading", "level": 2, "text": "1、廉洁承诺书"},
            {"type": "p", "text": "我方承诺严格遵守廉洁从业规定。"},
            {"type": "p", "text": "承诺人（盖章）：青岛雅合科技发展有限公司"},
            {"type": "p", "text": "日期：____年__月__日"},
            {"type": "heading", "level": 2, "text": "2、保密承诺书"},
            {"type": "p", "text": "我方承诺对采购人资料严格保密。"},
            {"type": "p", "text": "承诺人（盖章）：青岛雅合科技发展有限公司"},
            {"type": "p", "text": "日期：____年__月__日"},
        ]),
        ("tech", [
            {"type": "heading", "level": 1, "text": "十、技术方案"},
            {"type": "heading", "level": 2, "text": "1.1 工程概况"},
            {"type": "p", "text": "本工程位于湖南岳阳作业区长郴管道沿线。"},
            {"type": "heading", "level": 2, "text": "1.2 施工方法"},
            {"type": "p", "text": "采用人工与机械配合开挖验证方式实施。"},
            {"type": "p", "text": "显式缩进测试段", "indent_chars": 12},
        ]),
    ]
    draft._render("bid", chapters, out, "测试项目")
    doc = Document(out)
    by_text = {p.text: p for p in doc.paragraphs if p.text}

    # 1. Review index sub-tables separated cleanly (parent + first child stay together!)
    assert by_text["（一）初步评审索引表"].paragraph_format.page_break_before is None
    assert by_text["（二）详细评审索引表"].paragraph_format.page_break_before is True

    # 2. Signoff cluster right-shifted with top seal clearance and keep_with_next
    sig_first = by_text["响应人（盖章）：青岛雅合科技发展有限公司"]
    sig_mid = by_text["电话：0532-86672018"]
    sig_last = next(p for p in doc.paragraphs if p.text == "日期：____年__月__日")
    assert sig_first.paragraph_format.left_indent.cm == pytest.approx(7.2, abs=0.05)
    assert sig_first.paragraph_format.space_before.pt == pytest.approx(14.0, abs=0.5)
    assert sig_first.paragraph_format.keep_with_next is True
    assert sig_mid.paragraph_format.left_indent.cm == pytest.approx(7.2, abs=0.05)
    assert sig_mid.paragraph_format.keep_with_next is True
    assert sig_last.paragraph_format.keep_with_next is not True
    # Heading after signed letter breaks cleanly
    assert by_text["（二）投标函附录"].paragraph_format.page_break_before is True

    # 3. Org hierarchy: parent + first child stay together; sibling form sections & post-card personnel break cleanly!
    assert by_text["（一）项目管理机构组成表"].paragraph_format.page_break_before is None
    assert by_text["（二）主要人员简历表"].paragraph_format.page_break_before is True
    assert by_text["1、项目经理—王力志"].paragraph_format.page_break_before is None
    assert by_text["2、技术负责人—朱桂伟"].paragraph_format.page_break_before is True

    # 4. Commitment letters in same chapter separated cleanly
    assert by_text["1、廉洁承诺书"].paragraph_format.page_break_before is None
    assert by_text["2、保密承诺书"].paragraph_format.page_break_before is True

    # 5. Pure technical prose subsections flow uninterrupted without forced page breaks
    assert by_text["1.1 工程概况"].paragraph_format.page_break_before is None
    assert by_text["1.2 施工方法"].paragraph_format.page_break_before is None
    # Explicit indent_chars works cleanly
    assert by_text["显式缩进测试段"].paragraph_format.left_indent.pt == pytest.approx(144.0, abs=0.5)


def test_issued_form_without_caption_has_no_stray_blank_paragraph(monkeypatch):
    form = Document()
    tbl = form.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "投标报价"
    tbl.cell(0, 1).text = "100万元"
    buf = BytesIO()
    form.save(buf)
    monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda _sid: buf.getvalue())

    target = Document()
    anchor_p = draft._block(target, {"type": "issued_form", "source_id": "f1"}, None)
    assert len(target.paragraphs) == 0
    assert len(target.tables) == 1
    assert anchor_p.text == "投标报价"


def test_guardrail_todo_marker_accepts_anchored_body_and_rejects_bare_tags():
    docs = {
        "bid": [
            ("ch1", [
                {"type": "table", "header_rows": 1, "rows": [["项", "值"], ["报价", "【待办-P1-#1】"]]},
                {"type": "p", "text": "【待办-P1-#1：核填最终含税总价及税率。】"},
            ])
        ],
        "issues": [("intro", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings: list[dict] = []
    counts = guardrail._check_todo_markers(docs, findings)
    assert not findings
    assert counts["P1"] == 2

    # Word renderer highlights 【待办-P1-#1：...】 red bold + yellow
    doc = Document()
    draft._block(doc, docs["bid"][0][1][1], draft.DocumentStyle())
    assert any(
        "【待办-P1-#1：" in r.text and r.bold and r._r.xpath("./w:rPr/w:highlight[@w:val='yellow']")
        for r in doc.paragraphs[0].runs
    )

    # Bare 【待办-P1】 and empty 【待办-P1-#1：】 are still rejected
    assert guardrail.TODO_MARKER_RE.fullmatch("【待办-P1】") is None
    assert guardrail.TODO_MARKER_RE.fullmatch("【待办-P1-#1：】") is None
    assert guardrail.TODO_MARKER_RE.fullmatch("【待办-P1-#1：   】") is None

