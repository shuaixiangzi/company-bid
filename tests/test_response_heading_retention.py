from company_bid.rendering import _render_bid

from test_batch5_parity import _document_package, _section


def test_response_heading_blocks_keep_financial_conditions_and_recognize_contract_prose(tmp_path):
    finance = "财务要求：提供最近三个会计年度的审计报告，成立不足三年的按实际经营年度提供。"
    clause = "（1）乙方应在每次检验完成后移交记录，并在收到书面通知后配合甲方核对原始数据。"
    long_title = "（2）乙方应急调度体系、验收分工及多班组协同值守管理要求"
    index_title = "证据文件（第2页）"
    section = _section("S", "合成响应材料", [
        {"kind": "heading", "text": text, "level": 2}
        for text in (finance, clause, long_title, index_title)
    ])

    document = _render_bid(_document_package(tmp_path, [section]))
    styles = {paragraph.text: paragraph.style.name for paragraph in document.paragraphs}

    assert styles[finance] == "Heading 2"
    assert styles[clause] == "Normal"
    assert styles[long_title] == "Heading 2"
    assert styles[index_title] == "Heading 2"


def test_response_heading_strips_generated_toc_leader_and_preserves_quoted_line(tmp_path):
    quoted = "原有表式说明……26"
    section = _section("S", "合成原文与说明", [
        {"kind": "heading", "text": quoted, "level": 2, "requirement_refs": ["R"], "source_refs": ["tender"]},
        {"kind": "heading", "text": "实施资料索引…… 31", "level": 2, "requirement_refs": ["R"]},
        {"kind": "heading", "text": "业务材料份数\t3", "level": 2},
    ])
    package = _document_package(tmp_path, [section], requirements=[{
        "requirement_id": "R", "text": quoted + "\n按原表填写。", "category": "procedure",
        "response_mode": "fixed_text", "source_refs": ["tender"],
    }])

    document = _render_bid(package)
    headings = {paragraph.text for paragraph in document.paragraphs if paragraph.style.name == "Heading 2"}

    assert headings == {quoted, "实施资料索引", "业务材料份数\t3"}
