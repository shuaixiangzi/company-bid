"""Guard tests for complete-group mount detection in confirmation re-publish."""

from __future__ import annotations

import json
import sqlite3

from company_bid.platform import project_confirmations as pc


GID_CARD = "library-group-personnel_social_security-g301"
GID_GRID = "library-group-personnel_social_security-g302"


def _create_db(tmp_path, blocks):
    db = tmp_path / "draft.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE chapters (role TEXT, key TEXT, position INTEGER, body TEXT, rev INTEGER, PRIMARY KEY (role, key))")
    body = {"blocks": blocks, "sources": []}
    conn.execute("INSERT INTO chapters VALUES ('bid', 'ch_staff', 1, ?, 1)", (json.dumps(body, ensure_ascii=False),))
    conn.commit()
    conn.close()
    return db


def _person(gid, key, name, role):
    return {
        "role": role, "group_key": key, "group_id": gid, "title": f"{name} · 人员资质",
        "person_name": name, "employment_label": "在职", "dispatch_label": "可拟派",
    }


def _snapshot(people, revision):
    return {
        "revision": revision,
        "payload": {
            "personnel_assignments": [{"role": p["role"], "group_key": p["group_key"]} for p in people],
            "selected_performance_keys": [],
            "bid_params": {},
        },
        "resolved": {"personnel": people, "performances": []},
        "warnings": [],
    }


def _manifest(people):
    return {
        "groups": [
            {"group_id": p["group_id"], "category": "personnel_social_security", "title": f"{p['person_name']} · 人员资质", "evidence_ids": ["e"]}
            for p in people
        ],
        "evidence": [
            {
                "group_id": p["group_id"], "category": "personnel_social_security",
                "structured_facts": {"person_name": p["person_name"], "certificate_name": f"{p['person_name']}资格证"},
            }
            for p in people
        ],
    }


def _read_blocks(db, role="bid", key="ch_staff"):
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT body FROM chapters WHERE role=? AND key=?", (role, key)).fetchone()
    conn.close()
    return json.loads(row[0])["blocks"] if row else None


def test_complete_evidence_card_and_grid_group_suppress_pack_append_on_resend(tmp_path):
    people = [
        _person(GID_CARD, "g301", "李乙", "项目负责人（项目经理）"),
        _person(GID_GRID, "g302", "王丙", "技术负责人"),
    ]
    blocks = [
        {"type": "heading", "level": 2, "text": "本次拟派项目负责人情况"},
        {"type": "evidence_card", "header_rows": [["拟任岗位", "项目负责人（项目经理）"], ["姓名", "李乙"]], "group_id": GID_CARD},
        {"type": "image_grid", "cells": [{"label": "技术负责人", "group_id": GID_GRID}]},
    ]
    db = _create_db(tmp_path, blocks)

    first = pc.apply_confirmation_to_draft(db, _manifest(people), _snapshot(people, 2))
    assert first["mounted_groups"] == 0
    assert _read_blocks(db, "bid", "confirmed_pack") is None
    after_first = _read_blocks(db)
    assert after_first[1]["group_id"] == GID_CARD
    assert after_first[2]["cells"][0]["group_id"] == GID_GRID

    second = pc.apply_confirmation_to_draft(db, _manifest(people), _snapshot(people, 3))
    assert second["mounted_groups"] == 0
    assert _read_blocks(db, "bid", "confirmed_pack") is None
    after_second = _read_blocks(db)
    assert [b["type"] for b in after_second] == ["heading", "evidence_card", "image_grid"]
    assert after_second[1]["group_id"] == GID_CARD
    assert after_second[2]["cells"][0]["group_id"] == GID_GRID


def test_partial_or_page_only_mount_still_appends_group_without_deleting_manual_blocks(tmp_path):
    people = [_person(GID_CARD, "g301", "李乙", "项目负责人（项目经理）")]
    blocks = [
        {"type": "heading", "level": 2, "text": "本次拟派项目负责人情况"},
        {"type": "evidence_card", "group_id": GID_CARD, "evidence_ids": ["page-1"]},
        {"type": "evidence_card", "evidence_ids": ["page-2"]},
        {"type": "image_grid", "cells": [
            {"label": "项目负责人", "group_id": GID_CARD, "evidence_ids": ["page-1"]},
            {"label": "项目负责人", "evidence_id": "page-2"},
            {"label": "占位", "group_id": GID_CARD, "placeholder": "【待办-P1：核对】"},
        ]},
    ]
    db = _create_db(tmp_path, blocks)

    first = pc.apply_confirmation_to_draft(db, _manifest(people), _snapshot(people, 2))
    assert first["mounted_groups"] == 1
    pack = _read_blocks(db, "bid", "confirmed_pack")
    assert len([b for b in pack if b.get("type") == "group" and b.get("group_id") == GID_CARD]) == 1
    after_first = _read_blocks(db)
    assert after_first[1]["group_id"] == GID_CARD and after_first[1]["evidence_ids"] == ["page-1"]
    assert after_first[2]["evidence_ids"] == ["page-2"]
    assert after_first[3]["cells"][0]["group_id"] == GID_CARD
    assert after_first[3]["cells"][0]["evidence_ids"] == ["page-1"]
    assert after_first[3]["cells"][1]["evidence_id"] == "page-2"
    assert after_first[3]["cells"][2]["placeholder"] == "【待办-P1：核对】"

    second = pc.apply_confirmation_to_draft(db, _manifest(people), _snapshot(people, 3))
    assert second["mounted_groups"] == 1
    pack2 = _read_blocks(db, "bid", "confirmed_pack")
    assert len([b for b in pack2 if b.get("type") == "group" and b.get("group_id") == GID_CARD]) == 1
    assert _read_blocks(db) == after_first
