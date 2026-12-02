from collections import Counter
from hashlib import sha256

from docx.oxml.ns import qn
from PIL import Image
import pytest
from docx import Document

from company_bid import rendering
from company_bid.material_recall import annotate_material_issues
from company_bid.models import DocumentPackage, file_sha256
from company_bid.rendering import _render_bid, render_package
from company_bid.review_document import _material_page_slot_annotations
from test_batch5_parity import _document_package, _section, _table
from test_planning import fixture


def _proof(tmp_path, name, title, **metadata):
    path = tmp_path / f"{name}.png"
    Image.new("RGB", (120, 80), "green").save(path)
    identity = {"path": str(path), "sha256": file_sha256(path)}
    source = {"source_id": "S-" + name, "title": title, "kind": "company_material", "locator": "原件",
              "provenance": "derived_from_bid", "library_category": "qualification_certificate",
              "library_summary": "页面/文件角色：证书原件扫描", **identity, **metadata}
    attachment = {"attachment_id": name, "section_id": "PROOFS", "title": title, **identity,
                  "description": name, "requirement_refs": ["R"], "source_refs": [source["source_id"]]}
    return source, attachment


def _package(tmp_path, materials, *, requirements=None, index=None, issues=()):
    manifest, _ = fixture(tmp_path)
    sources = [*manifest["sources"], *(source for source, _ in materials)]
    attachments = [attachment for _, attachment in materials if attachment is not None]
    proofs = _section("PROOFS", "所附材料", [{"kind": "attachment", "attachment_id": item["attachment_id"]}
                                             for item in attachments])
    options = {"sources": sources, "attachments": attachments, "issues": list(issues), "synthetic": False}
    if requirements is not None:
        options["requirements"] = requirements
        proofs["requirement_refs"] = [item["requirement_id"] for item in requirements]
    return _document_package(tmp_path, ([index] if index else []) + [proofs], **options)


def _page_targets(document, cell):
    anchors = {node.get(qn("w:name")): node for node in document.element.xpath(".//w:bookmarkStart")}
    starts = [node.get(qn("w:id")) for node in anchors.values()]
    assert len(starts) == len(set(starts))
    assert Counter(starts) == Counter(document.element.xpath(".//w:bookmarkEnd/@w:id"))
    names = [text.split()[1] for text in cell._tc.xpath(".//w:instrText[contains(., 'PAGEREF')]/text()")]
    results = []
    for name in names:
        start = anchors[name]
        assert name.startswith("bid_proof_")
        assert start.get(qn("w:id")) in start.getparent().xpath("./w:bookmarkEnd/@w:id")
        (picture,) = start.getparent().xpath("./w:r/w:drawing//wp:docPr")
        results.append(picture.get("descr"))
    return results


def test_synthesized_source_row_references_only_original_pages_named_in_its_rule(tmp_path):
    requirement = {"requirement_id": "R", "category": "commercial", "evaluation_category": "commercial",
                   "source_refs": ["tender"], "text":
                   "序号\t评审项目\t评审标准\n1\t企业管理\n能力\t具有质量管理体系认证证书的得1分，"
                   "环境管理体\n系认证证书的得1分，提供高新技术企业证书的得1分。\n"
                   "2\t安全条件\t提供安全生产许可证。\n3\t部门要求\t分包单位提供安全生产许可证。\n"
                   "4\t无需项\t不要求提供安全生产许可证。\n5\t豁免项\t安全生产许可证可免于提供。\n"
                   "6\t未取得项\t未取得安全生产许可证不得计分。\n\n合计\t5\t无\n"
                   "提供营业执照。"}
    exact = [_proof(tmp_path, "SYSTEM", "ISO 9001 质量管理体系认证证书"),
             _proof(tmp_path, "ENV", "ISO 14001 环境管理体系认证证书"),
             _proof(tmp_path, "PERMIT", "安全生产许可证"),
             _proof(tmp_path, "LICENSE", "营业执照", provenance="user_authorized_fact")]
    document = _render_bid(_package(tmp_path, exact, requirements=[requirement]))
    (table,) = document.tables
    rows = {row.cells[1].text: row.cells[2:] for row in table.rows[1:]}
    assert _page_targets(document, rows["企业管理能力"][1]) == ["SYSTEM", "ENV"]
    assert _page_targets(document, rows["安全条件"][1]) == ["PERMIT"]
    for factor in ("部门要求", "无需项", "豁免项", "未取得项"):
        status, page = rows[factor]
        assert page.text == "待定位" and "待核" in status.text
        assert not _page_targets(document, page)
    status = rows["企业管理能力"][0].text
    assert "其余要求待核" in status and "高新技术" not in status and "得分" not in status


def test_native_index_uses_the_image_paragraph_and_preserves_populated_cells(tmp_path, monkeypatch):
    row_values = [["营业执照", "须提供营业执照", "", ""],
                  ["营业执照", "须提供营业执照", "人工说明", "17"],
                  ["营业执照", "无需提供", "", ""]]
    header = ["评审项目", "评审标准", "应答情况", "页码"]
    index_spec = _table("INDEX", "T-INDEX", "初步评审应答表", header, row_values, column_widths=[6, 5, 4, 1])
    index = _section("INDEX", "初步评审应答表", [index_spec])
    license = _proof(tmp_path, "LICENSE", "营业执照", provenance="user_authorized_fact")
    original_base = rendering._base_document

    def base_with_bookmark(*args):
        document = original_base(*args)
        rendering._index_bookmark(document.add_paragraph("已存在的书签"), 1, "original_bookmark")
        return document

    monkeypatch.setattr(rendering, "_base_document", base_with_bookmark)
    document = _render_bid(_package(tmp_path, [license], index=index))
    (table,) = document.tables
    assert _page_targets(document, table.cell(1, 3)) == ["LICENSE"]
    assert table.cell(2, 2).text == "人工说明" and table.cell(2, 3).text == "17"
    assert not _page_targets(document, table.cell(2, 3))
    assert not _page_targets(document, table.cell(3, 3)) and table.cell(3, 3).text == ""
    assert document.element.xpath(".//w:bookmarkStart[@w:id='1']/@w:name") == ["original_bookmark"]
    assert list(table._tbl.xpath("./w:tblGrid/w:gridCol/@w:w")) == [str(column.width.twips) for column in table.columns]


def test_conflicting_title_role_holder_unrelated_image_and_unbound_proofs_stay_pending(tmp_path):
    source, title_conflict = _proof(tmp_path, "TITLE", "安全生产许可证")
    source["title"] = "营业执照"
    unrelated, mounted = _proof(tmp_path, "UNRELATED", "安全生产许可证")
    wrong_page, _ = _proof(tmp_path, "WRONG-PAGE", "安全生产许可证")
    unrelated.update(title="其他证明", library_summary="页面/文件角色：证明页")
    mounted["source_refs"] = [unrelated["source_id"], wrong_page["source_id"]]
    mismatches = [(source, title_conflict), (wrong_page, None), (unrelated, mounted),
                  _proof(tmp_path, "ROLE", "安全生产许可证", library_summary="页面/文件角色：申请说明"),
                  _proof(tmp_path, "HOLDER", "安全生产许可证", library_summary=
                         "页面/文件角色：原件扫描 | 持证单位：虚构测试公司 | 持证单位:另一家公司"),
                  _proof(tmp_path, "ENTITY", "另一家公司营业执照")]
    unbound, unbound_attachment = _proof(tmp_path, "UNBOUND", "安全生产许可证")
    unbound_attachment["requirement_refs"] = ["OTHER"]
    requirements = [{"requirement_id": "R", "category": "commercial", "evaluation_category": "commercial",
                     "text": "安全生产许可证：持有有效安全生产许可证方可参评。", "source_refs": ["tender"]},
                    {"requirement_id": "OTHER", "text": "保留其它材料。", "category": "procedure",
                     "source_refs": ["tender"]}]
    document = _render_bid(_package(tmp_path, [*mismatches, (unbound, unbound_attachment)], requirements=requirements))
    (table,) = document.tables
    assert table.cell(1, 3).text == "待定位" and not _page_targets(document, table.cell(1, 3))
    assert "待核" in table.cell(1, 2).text


@pytest.mark.parametrize("case", ["matched", "direct", "different_grade", "different_origin", "tampered_quote", "two_scans",
                                  "other_holder", "other_discipline", "unbound", "negated_clause"])
def test_qualification_index_bridges_same_tender_clause_to_mounted_scan(tmp_path, case):
    text = "资质要求：投标人应具备机电检修二级及以上资质。（提供证书扫描件）"
    clause = "3.4 资质要求：投标人须具有机电检修贰级以上资质（提交原件扫描件）。"
    if case == "different_grade":
        clause = clause.replace("贰级", "壹级")
    elif case == "other_discipline":
        clause = clause.replace("机电检修", "设备检测")
    elif case == "negated_clause":
        clause = clause.replace("须具有", "不要求具有")
    criteria = {"requirement_id": "R", "category": "commercial", "evaluation_category": "preliminary",
                "text": text, "source_refs": ["tender"]}
    evidence = {"requirement_id": "QUAL", "category": "qualification", "response_mode": "attachment",
                "mandatory": True, "text": clause, "source_refs": ["tender"]}
    other = {"requirement_id": "OTHER", "category": "procedure", "text": "其它手续按原件办理。", "source_refs": ["tender"]}
    pages = [_proof(tmp_path, "CERT", "机电检修资质证书"), _proof(tmp_path, "REG", "营业执照")]
    if case == "two_scans":
        pages.append(_proof(tmp_path, "SECOND", "机电检修资质证书"))
    for source, attachment in pages:
        attachment["requirement_refs"] = [{"unbound": "OTHER", "direct": "R"}.get(case, "QUAL")]
        if case == "other_holder":
            source["library_summary"] += " | 持证单位：另一个持证主体"
    package = _package(tmp_path, pages, requirements=[criteria, evidence, other]).model_dump(mode="json")
    original = next(s for s in package["sources"] if s["source_id"] == "tender")
    for index, value in enumerate((text, clause)):
        path = "other.docx" if index and case == "different_origin" else "purchase.docx"
        digest = sha256(value.encode()).hexdigest() if not (index and case == "tampered_quote") else "0" * 64
        ref = f"origin-{index}"
        package["sources"].append({**original, "source_id": ref, "provenance": "original", "synthetic": False,
                                   "path": str(tmp_path / path), "locator": f"block[{index}]; quote_sha256={digest}"})
        package["requirements"][index]["source_refs"] = [ref]
    document = _render_bid(DocumentPackage.model_validate(package))
    (table,) = document.tables
    assert _page_targets(document, table.cell(1, 3)) == (["CERT"] if case in {"matched", "direct"} else [])
    assert "待核" in table.cell(1, 2).text


def test_group_index_links_to_each_mounted_audit_and_performance_page(tmp_path):
    requirement = {"requirement_id": "R", "category": "qualification", "evaluation_category": "preliminary",
                   "source_refs": ["tender"], "text":
                   "序号\t评审项目\t评审标准\n1\t业绩要求\t按采购文件核实类似项目业绩。\n"
                   "2\t财务要求\t提交经审计的财务报告及资产负债表。\n"
                   "3\t个人业绩\t核验项目经理业绩。"}
    audit = _proof(tmp_path, "AUDIT", "2025 年度财务审计报告", library_category="financial_audit",
                   library_summary="审计年度：2025 | 页面/文件角色：审计意见签署末页")
    audit[0]["title"] = "2025 年度审计 · 审计意见签署末页"
    cover = _proof(tmp_path, "COVER", "既有检测项目", library_category="performance_contract",
                   library_summary="页面/文件角色：合同封面兼首页")
    accept = _proof(tmp_path, "ACCEPT", "既有检测项目", library_category="performance_contract",
                    library_summary="页面/文件角色：项目验收证明")
    for i, (_, attachment) in enumerate((cover, accept), 1):
        attachment.update(bundle_id="group", page_index=i, page_count=2)
    fake = _proof(tmp_path, "SYN", "另一项检测合同", library_category="performance_contract", synthetic=True)
    fake[1].update(synthetic=True)
    document = _render_bid(_package(tmp_path, [audit, cover, accept, fake], requirements=[requirement]))
    review, performance, finance = document.tables
    for index, heading in enumerate(("业绩证明页索引", "财务审计证明页索引"), 1):
        row = review.rows[index]
        assert "适用条件待核" in row.cells[2].text
        ref, = row.cells[3]._tc.xpath(".//w:instrText[contains(., 'PAGEREF')]/text()")
        name = ref.split()[1]
        target, = document.element.xpath(f".//w:bookmarkStart[@w:name='{name}']")
        assert "".join(target.getparent().xpath("./w:r/w:t/text()")) == heading
    assert review.cell(3, 3).text == "待定位"
    assert len(performance.rows) == len(finance.rows) == 2
    assert "1/2 合同封面兼首页" in performance.cell(1, 1).text
    assert "2/2 项目验收证明" in performance.cell(1, 1).text
    assert _page_targets(document, performance.cell(1, 1)) == ["COVER", "ACCEPT"]
    assert "审计意见签署页" in finance.cell(1, 1).text
    assert _page_targets(document, finance.cell(1, 1)) == ["AUDIT"]


@pytest.mark.parametrize(("factor", "criterion", "kind", "index_heading"), [
    ("业绩要求", "附类似项目的合同首页和签章页。", "performance_contract", "业绩证明页索引"),
    ("财务要求", "提交经审计的财务报告。", "financial_audit", "财务审计证明页索引"),
])
@pytest.mark.parametrize("case", ["resolved", "other_issue_in_slot", "other_open_reference", "independent_issue_block",
                                  "wrong_proof", "fixed_value", "duplicate_table_id", "catalog_annotation",
                                  "catalog_unrecorded_reason", "catalog_changed_frozen_annotations",
                                  "catalog_substantive_finding", "catalog_duplicate_receipt", "catalog_old_receipt",
                                  "catalog_missing_matching_scope", "catalog_no_receipt"])
def test_published_mounted_group_resolves_only_its_own_page_issue(tmp_path, factor, criterion, kind, index_heading, case):
    title = "既有采购核对清单"
    headers = ["评审因素", "评审标准", "对应页码", "应答情况"]
    page_issues = ["M-001", "M-002"] if case == "other_issue_in_slot" else ["M-001"]
    response_issues = ["M-001"] if case == "other_open_reference" else []
    row = [factor, criterion, {"text": "17" if case == "fixed_value" else "", "issue_refs": page_issues},
           {"issue_refs": response_issues}]
    index = _section("INDEX", "初步评审资料", [
        _table("INDEX", "T-INDEX", title, headers, [headers, row], header_from_columns=False),
        {"kind": "issue", "issue_id": "M-001", "requirement_refs": ["R"]},
    ])
    if case == "independent_issue_block":
        index["blocks"][1]["source_refs"] = ["tender"]
    if case == "duplicate_table_id":
        index["blocks"].append(_table("INDEX", "T-INDEX", title, headers,
            [headers, [factor, "无需提供。", {"issue_refs": ["M-001"]}, ""]], header_from_columns=False))
    issue = {"issue_id": "M-001", "section_id": "INDEX", "requirement_refs": ["R"],
             "title": f"{title}原表第2行第3列待填写", "reason": "原表空白格无唯一、允许使用的明确事实值。",
             "action": "补充本项目明确输入；保持原表标签、单位和行列结构。", "source_requirement": criterion,
             "severity": "missing"}
    issues = [issue]
    if case == "other_issue_in_slot":
        issues.append({**issue, "issue_id": "M-002", "title": "证明文件适用条件待核", "severity": "warning"})
    annotations = {}
    if case.startswith("catalog_"):
        findings = [{"reason": "所列材料的有效期限仍待核对。"}] if case == "catalog_substantive_finding" else []
        matching = {"proof_groups": [], "semantic_recall": {"queries": [{"requirement_id": "R",
            "status": "no_candidate_in_frozen_catalog", "candidates": [], "condition_findings": findings}]}}
        changes = annotate_material_issues(issues, matching)
        if case in {"catalog_unrecorded_reason", "catalog_changed_frozen_annotations"}:
            issue["reason"] += "\n须另核原件证明来源。"
        if case == "catalog_changed_frozen_annotations":
            changes[0]["after"] = dict(issue)
        if case == "catalog_duplicate_receipt":
            changes.append(changes[0])
        if case == "catalog_old_receipt":
            changes[0].pop("requirement_contexts")
        if case == "catalog_missing_matching_scope":
            matching["original_content_index"] = {"groups": []}
        if case == "catalog_no_receipt":
            changes = []
        annotations = _material_page_slot_annotations({"material_matching": matching, "material_recall_issue_changes": changes})
    proof_category = "qualification_certificate" if case == "wrong_proof" else kind
    proof = _proof(tmp_path, "SOURCE", "合同或审计原件", library_category=proof_category)
    package = _package(tmp_path, [proof], index=index, issues=issues).model_dump(mode="json")
    for source in package["sources"]:
        if not (path := tmp_path / source["path"]).is_file():
            path.write_text("合成测试来源", encoding="utf-8")
            source["sha256"] = file_sha256(path)
    outputs = render_package(DocumentPackage.model_validate(package), tmp_path / "output", review_document_mode="layered",
                             material_page_slot_annotations=annotations)
    assert all(role in outputs for role in ("bid_docx", "issues_docx", "review_appendix_docx"))
    document = Document(outputs["bid_docx"]["path"])
    table = document.tables[0]
    fields = table.cell(1, 2)._tc.xpath(".//w:instrText/text()")
    expected_issue_ids = {"resolved": [], "catalog_annotation": [], "other_issue_in_slot": ["M-002"]}.get(case, ["M-001"])
    assert outputs["issue_ids"] == expected_issue_ids
    if case in {"wrong_proof", "fixed_value"}:
        assert not fields and "M-001" in table.cell(1, 2).text
        if case == "fixed_value":
            assert table.cell(1, 2).text.startswith("17")
    else:
        (field,) = fields
        name = field.split()[1]
        (target,) = document.element.xpath(f".//w:bookmarkStart[@w:name='{name}']")
        assert "".join(target.getparent().xpath("./w:r/w:t/text()")) == index_heading
        assert "适用条件待核" in table.cell(1, 3).text
        page_keeps_issue = case in {"independent_issue_block", "duplicate_table_id", "catalog_unrecorded_reason",
                                    "catalog_changed_frozen_annotations", "catalog_substantive_finding", "catalog_duplicate_receipt",
                                    "catalog_old_receipt", "catalog_missing_matching_scope", "catalog_no_receipt"}
        assert ("M-001" in table.cell(1, 2).text) == page_keeps_issue
        if case == "other_open_reference":
            assert "M-001" in table.cell(1, 3).text
        if case == "other_issue_in_slot":
            assert "M-002" in table.cell(1, 2).text
        if case == "duplicate_table_id":
            other_page = document.tables[1].cell(1, 2)
            assert "M-001" in other_page.text and not other_page._tc.xpath(".//w:instrText")


def _audit_index_package(tmp_path, pages):
    requirement = {"requirement_id": "R", "category": "qualification", "evaluation_category": "preliminary",
                   "source_refs": ["tender"], "text": "序号\t评审项目\t评审标准\n1\t财务要求\t提交经审计的财务报告。"}
    return _package(tmp_path, pages, requirements=[requirement])


def _audit_proof(tmp_path, identifier, page_title, registered_role):
    source, attachment = _proof(tmp_path, identifier, "年度财务审计报告", library_category="financial_audit",
                                library_summary=f"审计年度：2024 | 页面/文件角色：{registered_role}")
    source["title"] = f"2024 年度审计 · {page_title}"
    return source, attachment


def test_financial_index_uses_emitted_image_order_and_page_titles(tmp_path):
    pages = [_audit_proof(tmp_path, "PROFIT", "利润表续页", "利润表"),
             _audit_proof(tmp_path, "SIGN", "审计意见签署续页", "审计意见签署末页"),
             _audit_proof(tmp_path, "FIRST", "审计意见首页", "审计意见首页"),
             _audit_proof(tmp_path, "BALANCE", "资产负债表（续）", "资产负债表")]
    for i, (_, attachment) in enumerate(pages, 1):
        attachment.update(bundle_id="audit", page_index=i, page_count=len(pages))
    document = _render_bid(_audit_index_package(tmp_path, pages))
    finance = document.tables[-1]
    pages_cell = finance.cell(1, 1)
    body_images = document.element.xpath(".//wp:docPr/@descr")
    assert _page_targets(document, pages_cell) == body_images == ["FIRST", "SIGN", "BALANCE", "PROFIT"]
    assert pages_cell.text.splitlines() == [f"{label}　" for label in (
        "审计报告首页", "审计意见签署续页", "资产负债表续页", "利润表续页")]


def test_financial_index_leaves_unproved_or_conflicting_page_titles_pending(tmp_path):
    unrelated, _ = _audit_proof(tmp_path, "OTHER", "现金流量表（续）", "现金流量表续页")
    unlabelled_source, unlabelled_attachment = _audit_proof(tmp_path, "GENERIC", "财务材料", "现金流量表续页")
    unlabelled_attachment["source_refs"].append(unrelated["source_id"])
    first, shared_attachment = _audit_proof(tmp_path, "AMBIGUOUS", "资产负债表", "资产负债表")
    conflicting = {**first, "source_id": "other-title", "title": "现金流量表续页"}
    shared_attachment["source_refs"].append(conflicting["source_id"])
    document = _render_bid(_audit_index_package(tmp_path, [
        (unrelated, None), (unlabelled_source, unlabelled_attachment), (first, shared_attachment), (conflicting, None)]))
    finance = document.tables[-1]
    assert [row.cells[1].text.strip() for row in finance.rows[1:]] == ["页别待核", "页别待核"]
    assert [_page_targets(document, row.cells[1]) for row in finance.rows[1:]] == [["GENERIC"], ["AMBIGUOUS"]]


def _financial_rule_package(tmp_path, invalid=None):
    pages = [_audit_proof(tmp_path, "FILING", "审计报告首页", "审计意见首页"),
             _audit_proof(tmp_path, "STATEMENT", "资产负债表", "资产负债表"),
             _audit_proof(tmp_path, "CONTINUED", "资产负债表续页", "资产负债表")]
    for position, (_, attachment) in enumerate(pages, 1):
        attachment.update(bundle_id="report", page_index=position, page_count=len(pages))
    package = _audit_index_package(tmp_path, pages).model_dump(mode="json")
    source = package["sources"][0]
    source.update(title="采购公告.pdf", path=str(tmp_path / "notice.pdf"), provenance="original", synthetic=False)
    rule = ("3.2 财务资格要求：\n须提交2039年度审计报告，2039年度未出方可提交2038年度审计报告，"
            "包括资产负债表、利润表和现金流量表。成立不足一年的，应提供银行资信证明。资不抵债的响应将被拒绝。")
    scope = (f"pdf/page[7]/line[3]; basis=consecutive_blocks_lf_v1; chars[0:{len(rule)}]; "
             f"quote_sha256={sha256(rule.encode()).hexdigest()}; through=pdf/page[7]/line[4]; "
             f"blocks=b-{'a' * 24},b-{'b' * 24}")
    quote = {**source, "source_id": "scope", "locator": scope}
    requirement = {"requirement_id": "FIN", "category": "qualification", "text": rule,
                   "source_refs": ["scope"], "response_mode": "attachment"}
    if invalid == "mismatched_quote":
        requirement["text"] = rule.replace("2038", "2037")
    if invalid == "ocr_location":
        quote["locator"] = scope.replace("/line[3]", "/ocr/block[3]")
    if invalid == "separate_tender":
        quote["path"] = str(tmp_path / "other.pdf")
    package["sources"].append(quote)
    package["requirements"].append(requirement)
    package["sections"][0]["requirement_refs"].append("FIN")
    if invalid == "multiple_scopes":
        competing = rule.replace("2038", "2037")
        competing_scope = scope.replace("page[7]", "page[9]").replace(sha256(rule.encode()).hexdigest(),
                                                                      sha256(competing.encode()).hexdigest())
        package["sources"].append({**quote, "source_id": "other-scope", "locator": competing_scope})
        package["requirements"].append({**requirement, "requirement_id": "OTHER-FIN", "text": competing,
                                       "source_refs": ["other-scope"]})
        package["sections"][0]["requirement_refs"].append("OTHER-FIN")
    if invalid != "unbound":
        for attachment in package["attachments"]:
            attachment["requirement_refs"].append("FIN")
    return DocumentPackage.model_validate(package), rule


def test_financial_index_keeps_exact_project_clause_and_original_page(tmp_path):
    package, rule = _financial_rule_package(tmp_path)
    document = _render_bid(package)
    paragraphs = [p.text for p in document.paragraphs]
    assert "完整财务要求｜采购公告.pdf 第7页，原文行4（采购原件物理页）" in paragraphs
    assert "".join(rule.splitlines()) in paragraphs
    pages = document.tables[-1].cell(1, 1)
    assert len(pages.paragraphs) == 2
    assert "资产负债表续页" in pages.paragraphs[1].text
    assert _page_targets(document, pages) == ["FILING", "STATEMENT", "CONTINUED"]


@pytest.mark.parametrize("invalid", ["mismatched_quote", "ocr_location", "separate_tender", "multiple_scopes", "unbound"])
def test_financial_index_falls_back_when_applicability_cannot_be_authenticated(tmp_path, invalid):
    package, _ = _financial_rule_package(tmp_path, invalid)
    document = _render_bid(package)
    paragraphs = [p.text for p in document.paragraphs]
    assert "按招标要求核适用年度、审计意见、签署、财务报表及报告完整性。" in paragraphs
    assert not any("完整财务要求" in text or "2039" in text for text in paragraphs)
    assert _page_targets(document, document.tables[-1].cell(1, 1)) == ["FILING", "STATEMENT", "CONTINUED"]
