import pytest

from experiments.deepseek_harness import guardrail, knowledge
from experiments.deepseek_harness.test_knowledge import (
    _binding, _scan_pdf, _scan_record, _write_manifest, corpus, result,
)


@pytest.mark.parametrize(("text", "blocked"), [
    ("本公司属该‘或’关系中的满足一项。", True),
    ("本企业属于满足资格要求的一项。", True),
    ("我司已满足本标资格要求。", True),
    ("本公司已满足该项目的资质要求。", True),
    ("我司已满足采购文件规定的资格条件。", True),
    ("上述资质证书满足本标要求。", True),
    ("项目经理张三满足本标要求。", True),
    ("是否待核？我司已满足本标资格要求。", True),
    ("是否满足由评审小组核定，我司已满足本标资格要求。", True),
    ("是否满足由评审小组核定。", False),
    ("证书主体、等级及有效期已列明，待核验是否满足本标资格要求。", False),
    ("本企业属于待核验是否满足资格要求的情形。", False),
    ("不满足采购文件的资格要求时，由经办处理。", False),
    ("质量应满足本项目要求。", False),
    ("我司工程质量应满足本项目要求。", False),
    ("项目经理张三应 满足本项目要求。", False),
    ("证书编号为 QX-2025，资质等级为二级，有效期截至 2027 年。", False),
])
def test_v6_blocks_affirmative_qualification_without_blocking_human_review(corpus, text, blocked):
    root, _ = corpus
    docs = {"bid": [("toc", [{"type": "toc"}]), ("qualifications", [{"type": "p", "text": text}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "P2 经办核对证书有效期。"}])]}

    receipt = guardrail.verify_semi_finished(root / "manifest.json", docs, root, "资格核验测试")

    assert receipt["version"] == "semi-finished-guardrail.v10"
    assert receipt["passed"] is not blocked
    assert bool([item for item in receipt["findings"] if item["rule"] == "overreach_qualification"]) is blocked


def test_bid_tender_page_reports_authenticated_ocr_shape_without_inventing_native_grid(corpus):
    root, manifest = corpus
    path = root / "scanned.pdf"
    scan_sha = _scan_pdf(path, native_first=False)
    source = {**_binding(path), "source_id": "T2", "title": "扫描表格", "role": "tender"}
    manifest["pdfs"] = [source]
    tables = [{"table": 1, "row_count": 11, "column_count": 6, "blank_rows": 10,
               "headers": ["序号", "姓名", "岗位", "证书", "有效期", "备注"]},
              {"table": 2, "row_count": 2, "column_count": 3, "blank_rows": 1, "headers": ["限定范围", ""]}]
    scan = {**_scan_record(source, 1, scan_sha), "tables": tables}
    _write_manifest(root / "manifest.json", manifest, [scan])

    page, _ = result("bid_tender_page", page=1, source_id="T2", limit=6)
    assert page["text_source"] == "deepseek_official_ocr"
    assert page["ocr_transcription"]["text"] == scan["text"][:6]
    assert page["ocr_tables"] == tables
    summaries, _ = result("bid_tender_page", page=1, source_id="T2", view="tables")
    assert summaries["tables"] == [{**table, "source": "deepseek_official_ocr"} for table in tables]
    native, _ = result("bid_tender_page", page=1, source_id="T1", view="tables")
    assert native["tables"][0]["row_count"] == 2
    assert "bbox" in native["tables"][0] and "source" not in native["tables"][0]
    with pytest.raises(knowledge.EvidenceError, match="可确认原生表"):
        knowledge.tender_table(1, 1, source_id="T2")


@pytest.mark.parametrize("update", [
    {"table": 2}, {"table": True}, {"row_count": 0}, {"row_count": 201}, {"column_count": 41},
    {"blank_rows": -1}, {"blank_rows": 12}, {"blank_rows": 11}, {"headers": []}, {"headers": [False]},
    {"headers": ["列"] * 7}, {"source": "native"},
])
def test_malformed_ocr_table_summary_is_rejected(update):
    source = {"source_id": "T1", "sha256": "a" * 64}
    shape = {"table": 1, "row_count": 11, "column_count": 6, "blank_rows": 10, "headers": ["表头"]}
    record = {**_scan_record(source, 3, "b" * 64), "tables": [{**shape, **update}]}

    with pytest.raises(knowledge.EvidenceError, match="第 3 页表格摘要格式无效"):
        knowledge.tender_ocr_by_source([record], {"T1": source})
    record.pop("tables")
    assert knowledge.tender_ocr_by_source([record], {"T1": source})["T1"][3] == record
