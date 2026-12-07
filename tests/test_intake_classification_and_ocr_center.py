"""Offline unit tests for benign OCR <center> unwrapping and intake auto-grouping."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from company_bid.material_ocr_quality import MaterialOCRQualityFailure, assess_ocr_response
from company_bid.platform import archive_assistant_intake as intake
from company_bid.platform.archive_assistant_intake_commit import _prepare_values


def _ocr_payload(text: str) -> dict:
    return {
        "id": "ocr-test",
        "object": "ocr.result",
        "page_count": 1,
        "pages": [{"index": 0, "text": text, "finish_reason": "stop"}],
        "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
    }


def _block(text: str, box=(10, 10, 900, 100), kind="text") -> str:
    return f"<｜ref｜>{kind}<｜/ref｜><｜box｜>[{list(box)}]<｜/box｜> {text}\n"


def test_balanced_attribute_free_center_tag_unwrapped():
    raw = _block("<center>Chief Product and Operations Officer\nAMPP</center>", kind="image_caption")
    res = assess_ocr_response(_ocr_payload(raw), width=1384, height=1070, identity={"image_sha256": "a" * 64})
    assert "Chief Product and Operations Officer" in res["text"]
    assert "AMPP" in res["text"]
    assert "<center>" not in res["text"]


@pytest.mark.parametrize("bad", [
    "<center onclick='x'>hi</center>",
    "<center>unclosed",
    "unopened</center>",
    "<center><b>nested</b></center>",
    "<center><script>alert(1)</script></center>",
    "<div>hi</div>",
])
def test_unsafe_or_malformed_center_still_rejected(bad: str):
    raw = _block(bad, kind="image_caption")
    with pytest.raises(MaterialOCRQualityFailure):
        assess_ocr_response(_ocr_payload(raw), width=1384, height=1070, identity={"image_sha256": "a" * 64})


def test_real_cp2_ocr_response_replays_cleanly():
    raw_path = Path(
        r"F:\company-bid\.local\local-try\store\runs\744b082ef8fc4525bbbe2fc66e216ffb"
        r"\artifacts\98f03659ff9b47c7ade9957ed4f05f23-ocr-response.bin"
    )
    if not raw_path.is_file():
        pytest.skip("Recorded local CP2 OCR response not present.")
    payload = json.loads(raw_path.read_bytes().decode("utf-8"))
    res = assess_ocr_response(payload, width=1384, height=1070, identity={"image_sha256": "1" * 64})
    assert "Zhaodong Zhang" in res["text"]
    assert "NACE CP2" in res["text"]
    assert "March 19, 2029" in res["text"]
    assert "Cert No.208905" in res["text"]
    assert "<center>" not in res["text"]


def _page(pid: str, filename: str, *, source_file: str | None = None) -> dict:
    return {
        "page_id": pid,
        "filename": filename,
        "relative_path": filename,
        "source_file": source_file or filename,
        "physical_page": 1,
        "source_pages": 1,
    }


def test_draft_merges_bilingual_personnel_and_extracts_english_expiry_and_cert_no():
    pages = [
        _page("1" * 32, "01_张照东_工学学士学位证_McMaster.png"),
        _page("2" * 32, "02_张照东_AMPP_NACE_CP2_有效期2029-03-19.png"),
    ]
    reads = {
        "1" * 32: {
            "text": "McMaster University\nZhaodong Zhang\nthe Degree of\nBachelor of Engineering\nChemical Engineering",
            "ocr_status": "recognized",
            "ocr_error_code": None,
        },
        "2" * 32: {
            "text": "AMPP\nCertificate of Achievement\nZhaodong Zhang\nNACE CP2 - Cathodic Protection Certified Technician\nExpires\nMarch 19, 2029\nCert No.208905",
            "ocr_status": "recognized",
            "ocr_error_code": None,
        },
    }
    groups, _ = intake._draft("s" * 32, pages, reads, existing_rows=[])
    assert len(groups) == 1
    g = groups[0]
    assert g["category"] == "personnel_social_security"
    assert g["group_title"] == "张照东 · 人员资质"
    assert g["action"] == "create_new"
    assert len(g["items"]) == 2
    by_pid = {it["page_id"]: it for it in g["items"]}
    assert by_pid["1" * 32]["page_role"] == "学历学位"
    assert by_pid["2" * 32]["page_role"] == "职业证书"
    assert by_pid["2" * 32]["valid_through"] == "2029-03-19"
    assert by_pid["2" * 32]["structured_facts"]["certificate_no"] == "208905"


def test_draft_groups_mixed_zip_personnel_and_performance_and_appends_existing():
    pages = [
        _page("a" * 32, "01_黄振萌_毕业证书_青岛职业技术学院.png"),
        _page("b" * 32, "02_黄振萌_中级职称证书_阴极保护.png"),
        _page("c" * 32, "03_黄振萌_施工员证_电气_有效期2028-03-22.png"),
        _page("d" * 32, "04_黄振萌_CAP阴极保护二级_CPL2.png"),
        _page("e" * 32, "05_温州黄石瑞浦锂电_合同封面.png"),
        _page("f" * 32, "06_温州黄石瑞浦锂电_合同金额页.png"),
        _page("0" * 32, "08_温州黄石瑞浦锂电_双方签章页.png"),
        _page("9" * 32, "09_温州黄石瑞浦锂电_用户证明_红章.png"),
        _page("8" * 32, "01_孙善飞_毕业证书_淄博职业学院.png"),
        _page("7" * 32, "签章扫描.png"),
    ]
    reads = {p["page_id"]: {"text": "", "ocr_status": "recognized", "ocr_error_code": None} for p in pages}
    reads["7" * 32] = {"text": "", "ocr_status": "failed", "ocr_error_code": "MATERIAL_OCR_OUTPUT_INCOMPLETE"}
    existing = [
        {"material_id": "m" * 32, "category": "personnel_social_security", "group_key": "g020",
         "group_title": "孙善飞 · 人员资质", "name": "孙善飞", "structured_facts": {}},
    ]
    groups, _ = intake._draft("s" * 32, pages, reads, existing_rows=existing)
    by_title = {(g["category"], g["group_title"]): g for g in groups}

    hz = by_title[("personnel_social_security", "黄振萌 · 人员资质")]
    assert len(hz["items"]) == 4 and hz["action"] == "create_new"

    wz = by_title[("performance_contract", "温州黄石瑞浦锂电")]
    assert len(wz["items"]) == 4 and wz["action"] == "create_new"
    wz_roles = {it["page_role"] for it in wz["items"]}
    assert "合同首页" in wz_roles and "合同签章页" in wz_roles and "验收报告" in wz_roles

    ssf = by_title[("personnel_social_security", "孙善飞 · 人员资质")]
    assert ssf["action"] == "append_existing" and ssf["target_group_key"] == "g020"

    unk = by_title[("other", "签章扫描")]
    assert any("资料类别待核" in w for w in unk["warnings"])


def test_prepare_values_merges_same_title_create_new_groups():
    pages = {"1" * 32: {"page_id": "1" * 32}, "2" * 32: {"page_id": "2" * 32}}
    g1 = SimpleNamespace(action="create_new", category="personnel_social_security", group_title="张照东 · 人员资质",
                         target_group_key=None, deactivate_material_ids=[])
    g2 = SimpleNamespace(action="create_new", category="personnel_social_security", group_title=" 张照东 · 人员资质 ",
                         target_group_key=None, deactivate_material_ids=[])
    it1 = SimpleNamespace(page_id="1" * 32, name="学位证", page_role="学历学位", structured_facts={}, valid_from=None, valid_through=None)
    it2 = SimpleNamespace(page_id="2" * 32, name="CP2证", page_role="职业证书", structured_facts={}, valid_from=None, valid_through=None)

    shared: dict = {}
    k1, _ = _prepare_values(g1, [it1], {}, pages, shared)
    k2, _ = _prepare_values(g2, [it2], {}, pages, shared)
    assert k1 == k2 and k1.startswith("assist-")


def test_preflight_does_not_require_ocr_fee_confirmation(tmp_path: Path, monkeypatch):
    p = tmp_path / "pages" / ("1" * 32 + ".png")
    p.parent.mkdir(parents=True)
    p.write_bytes(b"fake")
    pages = [{
        "page_id": "1" * 32,
        "filename": "扫描件.png",
        "physical_page": 1,
        "relative_path": "扫描件.png",
        "needs_ocr": True,
        "image_sha256": "a" * 64,
        "image_size": 4,
    }]
    monkeypatch.setattr(intake, "_image_path", lambda _lib, _root, _page: p)
    monkeypatch.setattr(intake.ocr, "lookup", lambda *_args, **_kw: None)
    summary = intake._preflight(SimpleNamespace(), tmp_path, "s" * 32, "deepseek", 1, pages)
    assert summary["pending_ocr_pages"] == 1
    assert summary["requires_ocr_confirmation"] is False
    assert "¥" not in summary["message"]
    assert summary["estimated_ocr_cny"] == "0.0015"
    assert intake.Analyze().confirm_ocr is True
