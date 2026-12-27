"""Synthetic guard tests for bounded personnel synchronization."""

from __future__ import annotations

import json
import sqlite3

from company_bid.platform import project_confirmations as pc


def _create_db(tmp_path, blocks):
    db = tmp_path / "draft.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE chapters (role TEXT, key TEXT, position INTEGER, body TEXT, rev INTEGER, PRIMARY KEY (role, key))")
    body = {"blocks": blocks, "sources": []}
    conn.execute("INSERT INTO chapters VALUES ('bid', 'ch_staff', 1, ?, 1)", (json.dumps(body, ensure_ascii=False),))
    conn.commit()
    conn.close()
    return db


def _snapshot(role, key, gid, name, warnings=None):
    return {
        "revision": 2,
        "payload": {"personnel_assignments": [{"role": role, "group_key": key}], "selected_performance_keys": [], "bid_params": {}},
        "resolved": {"personnel": [{
            "role": role, "group_key": key, "group_id": gid, "title": f"{name} · 人员资质",
            "person_name": name, "employment_label": "在职", "dispatch_label": "可拟派",
        }], "performances": []},
        "warnings": warnings or [],
    }


def test_bound_staff_sync_preserves_history_and_is_idempotent(tmp_path):
    old_gid = "library-group-personnel_social_security-g101"
    new_gid = "library-group-personnel_social_security-g102"
    blocks = [
        {"type": "heading", "level": 2, "text": "历史已完成项目业绩"},
        {"type": "source_table", "block": 10, "fills": [[2, 1, "历史项目经理：张甲"]]},
        {"type": "heading", "level": 2, "text": "本次拟派项目负责人情况"},
        {"type": "table", "header_rows": 1, "rows": [
            ["序号", "拟任岗位", "姓名", "证书情况", "备注"],
            ["1", "项目负责人（项目经理）", "张甲", "旧资格证", "经办预选【待办-P1：经办确认】"],
        ]},
        {"type": "source_table", "block": 11, "fills": [[1, 1, "张甲"], [2, 1, "证号01234"]],
         "cell_edits": [[3, 1, "____", "张甲"]]},
        {"type": "source_section", "block": 12, "edits": [["____", "张甲"]]},
        {"type": "group", "group_id": old_gid, "caption": "8.1 张甲（拟派项目负责人）：旧资格证（库内 1 页）"},
        {"type": "evidence_card", "header_rows": [["项目负责人", "张甲"]], "group_id": old_gid},
        {"type": "evidence_card", "header_rows": [["项目负责人", "张甲"]], "group_id": old_gid, "evidence_ids": ["old-page-1"]},
        {"type": "image_grid", "cells": [
            {"label": "项目负责人", "evidence_ids": ["old-page-2"]},
            {"label": "项目负责人", "group_id": old_gid},
        ]},
        {"type": "heading", "level": 2, "text": "其他说明"},
        {"type": "source_table", "block": 13, "fills": [[5, 1, "张甲"]]},
        {"type": "p", "text": "项目名称：张甲历史工程，拟派项目负责人张甲。"},
        {"type": "p", "text": "法定代表人（签字）：张甲"},
    ]
    manifest = {
        "groups": [
            {"group_id": old_gid, "category": "personnel_social_security", "title": "张甲 · 人员资质", "evidence_ids": ["e1"]},
            {"group_id": new_gid, "category": "personnel_social_security", "title": "李乙 · 人员资质", "evidence_ids": ["e2"]},
        ],
        "evidence": [
            {"group_id": old_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "张甲", "certificate_name": "旧资格证"}},
            {"group_id": new_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "李乙", "certificate_name": "新资格证", "certificate_no": "NEW-7788"}},
        ],
    }
    db = _create_db(tmp_path, blocks)
    snap = _snapshot("项目负责人（项目经理）", "g102", new_gid, "李乙")
    first = pc.apply_confirmation_to_draft(db, manifest, snap)
    assert first["swapped_roles"] == 1
    assert first["warning_count"] >= 1

    conn = sqlite3.connect(str(db))
    body = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch_staff'").fetchone()[0])
    after = body["blocks"]
    assert after[1]["fills"][0][2] == "历史项目经理：张甲"
    row = after[3]["rows"][1]
    assert row[2] == "李乙" and "新资格证" in row[3] and "旧资格证" not in row[3]
    assert after[4]["fills"][0][2] == "李乙"
    assert after[4]["fills"][1][2] == "证号NEW-7788"
    assert after[4]["cell_edits"] == [[3, 1, "____", "李乙"]]
    assert after[5]["edits"] == [["____", "李乙"]]
    assert after[6]["group_id"] == new_gid and "李乙" in after[6]["caption"] and "张甲" not in after[6]["caption"]
    assert after[7]["header_rows"] == [["项目负责人", "李乙"]] and after[7]["group_id"] == new_gid
    assert "placeholder" in after[8] and after[8]["placeholder"].startswith("【待办-P1：核对")
    assert "group_id" not in after[8] and "evidence_ids" not in after[8]
    assert "placeholder" in after[9]["cells"][0] and "evidence_ids" not in after[9]["cells"][0]
    assert after[9]["cells"][1]["group_id"] == new_gid
    assert after[11]["fills"][0][2] == "张甲"  # ambiguous bare fill under unrelated heading
    assert after[12]["text"].startswith("项目名称：张甲历史工程")
    assert after[13]["text"] == "法定代表人（签字）：张甲"
    issues = json.loads(conn.execute("SELECT body FROM chapters WHERE role='issues' AND key='confirmed_summary'").fetchone()[0])
    issue_text = "\n".join(str(b.get("text") or b.get("rows") or "") for b in issues["blocks"])
    assert "不确定位置清单" in issue_text and "fills[0]" in issue_text and "ch_staff" in issue_text
    conn.close()

    second = pc.apply_confirmation_to_draft(db, manifest, {**snap, "revision": 3})
    assert second["swapped_roles"] == 0
    conn = sqlite3.connect(str(db))
    after2 = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch_staff'").fetchone()[0])["blocks"]
    assert after2[1]["fills"][0][2] == "历史项目经理：张甲"
    assert after2[3]["rows"][1][2] == "李乙"
    assert after2[4]["fills"][0][2] == "李乙" and after2[4]["fills"][1][2] == "证号NEW-7788"
    assert after2[4]["cell_edits"] == [[3, 1, "____", "李乙"]]
    assert after2[5]["edits"] == [["____", "李乙"]]
    assert after2[11]["fills"][0][2] == "张甲"
    assert after2[13]["text"] == "法定代表人（签字）：张甲"
    conn.close()


def test_unknown_cert_no_uses_pending_placeholder_not_id_number(tmp_path):
    old_gid = "library-group-personnel_social_security-g201"
    new_gid = "library-group-personnel_social_security-g202"
    blocks = [
        {"type": "heading", "level": 2, "text": "本次拟派项目负责人情况"},
        {"type": "table", "header_rows": 1, "rows": [
            ["序号", "拟任岗位", "姓名", "证书情况", "证书编号", "备注"],
            ["1", "项目负责人（项目经理）", "张甲", "旧证", "OLD123", ""],
        ]},
        {"type": "source_table", "block": 20, "fills": [[1, 1, "证号OLD123"]]},
    ]
    manifest = {
        "groups": [
            {"group_id": old_gid, "category": "personnel_social_security", "title": "张甲"},
            {"group_id": new_gid, "category": "personnel_social_security", "title": "李乙"},
        ],
        "evidence": [
            {"group_id": old_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "张甲", "certificate_name": "旧证"}},
            {"group_id": new_gid, "category": "personnel_social_security", "structured_facts": {
                "person_name": "李乙", "certificate_name": "新资格证", "id_number": "ID999", "number": "NUM888",
            }},
        ],
    }
    db = _create_db(tmp_path, blocks)
    res = pc.apply_confirmation_to_draft(db, manifest, _snapshot("项目负责人（项目经理）", "g202", new_gid, "李乙"))
    assert res["warning_count"] >= 1
    conn = sqlite3.connect(str(db))
    after = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch_staff'").fetchone()[0])["blocks"]
    row = after[1]["rows"][1]
    assert row[2] == "李乙" and "新资格证" in row[3]
    assert row[4] == "【待办-P1：核对李乙证书编号】"
    assert "OLD123" not in row[4] and "ID999" not in row[4] and "NUM888" not in row[4]
    assert after[2]["fills"][0][2] == "【待办-P1：核对李乙证书编号】"
    conn.close()


def test_live_contract_reminder_caption_and_nested_history_headings():
    assert pc._has_history_word("本次库内未见社保缴费证明、劳动合同") is False
    assert pc._has_history_word("缺合同提醒") is False
    assert pc._has_history_word("合同金额 300 万元") is True
    blocks = [
        {"type": "heading", "level": 1, "text": "历史业绩"},
        {"type": "heading", "level": 2, "text": "（一）已完项目"},
        {"type": "p", "text": "历史项目经理：张甲"},
        {"type": "heading", "level": 1, "text": "本次拟派人员"},
        {"type": "group", "group_id": "library-group-personnel_social_security-g301",
         "caption": "孙善飞（拟派安全负责人）：安全证（库内 3 页；本次库内未见社保缴费证明、劳动合同）"},
        {"type": "heading", "level": 2, "text": "（一）历史类似项目"},
        {"type": "heading", "level": 3, "text": "1. 已完项目明细"},
        {"type": "p", "text": "历史项目经理：张甲"},
        {"type": "heading", "level": 2, "text": "（二）本次拟派人员补充"},
        {"type": "p", "text": "拟派安全负责人孙善飞。"},
    ]
    live = list(pc._iter_live_blocks(blocks))
    assert [idx for idx, _blk, _heading in live] == [4, 9]


def test_cert_number_rewrite_only_within_proposed_role_scope():
    swaps = [{
        "role": "项目负责人（项目经理）",
        "old_group_id": "library-group-personnel_social_security-g401",
        "old_group_key": "g401",
        "old_name": "张甲",
        "new": {
            "person_name": "李乙",
            "group_id": "library-group-personnel_social_security-g402",
            "group_key": "g402",
            "_facts": {"certificate_no": "NEW-7788"},
        },
    }]
    unchanged, reasons, applied = pc._rewrite_text("资质证书编号：COMPANY123", "投标函", swaps, allow_orphan_cert=True)
    assert unchanged == "资质证书编号：COMPANY123"
    assert reasons and not applied
    scoped, _scoped_reasons, scoped_applied = pc._rewrite_text("证号OLD123", "本次拟派项目负责人情况", swaps, allow_orphan_cert=True)
    assert scoped == "证号NEW-7788"
    assert scoped_applied


def test_duplicate_person_name_ambiguity_does_not_wrong_swap_group_and_warns(tmp_path):
    old_gid = "library-group-personnel_social_security-g501"
    dup_gid = "library-group-personnel_social_security-g502"
    new_gid = "library-group-personnel_social_security-g503"
    blocks = [
        {"type": "heading", "level": 2, "text": "本次拟派项目负责人情况"},
        {"type": "table", "header_rows": 1, "rows": [
            ["序号", "拟任岗位", "姓名", "证书情况"],
            ["1", "项目负责人（项目经理）", "张伟", "旧资格证"],
        ]},
        {"type": "group", "group_id": old_gid, "caption": "张伟（拟派项目负责人）：旧资格证（库内 1 页）"},
    ]
    manifest = {
        "groups": [
            {"group_id": old_gid, "category": "personnel_social_security", "title": "张伟 · 人员资质", "evidence_ids": ["e1"]},
            {"group_id": dup_gid, "category": "personnel_social_security", "title": "张伟 · 人员资质", "evidence_ids": ["e2"]},
            {"group_id": new_gid, "category": "personnel_social_security", "title": "李四 · 人员资质", "evidence_ids": ["e3"]},
        ],
        "evidence": [
            {"group_id": old_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "张伟", "certificate_name": "旧资格证"}},
            {"group_id": dup_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "张伟", "certificate_name": "备用证"}},
            {"group_id": new_gid, "category": "personnel_social_security", "structured_facts": {"person_name": "李四", "certificate_name": "新资格证", "certificate_no": "NEW-8899"}},
        ],
    }
    db = _create_db(tmp_path, blocks)
    res = pc.apply_confirmation_to_draft(db, manifest, _snapshot("项目负责人（项目经理）", "g503", new_gid, "李四"))
    assert res["group_swaps"] == 0
    assert res["warning_count"] >= 1
    conn = sqlite3.connect(str(db))
    after = json.loads(conn.execute("SELECT body FROM chapters WHERE role='bid' AND key='ch_staff'").fetchone()[0])["blocks"]
    assert after[1]["rows"][1][2] == "李四" and "新资格证" in after[1]["rows"][1][3]
    assert after[2]["group_id"] == old_gid
    issues = json.loads(conn.execute("SELECT body FROM chapters WHERE role='issues' AND key='confirmed_summary'").fetchone()[0])
    issue_text = "\n".join(str(b.get("text") or b.get("rows") or "") for b in issues["blocks"])
    assert "同名" in issue_text
    conn.close()
