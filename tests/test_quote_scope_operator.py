from hashlib import sha256

import pytest

from company_bid.models import DocumentPackage
from company_bid.operator_summary import build_operator_summary
from company_bid.rendering import _render_bid
from company_bid.review_document import render_layered_review, task_list_catalog


def _package(tmp_path, *, general="投标文件有效期自投标文件提交截止之日起45日历日。",
             note="注：报价自开标之日起 45 天内有效", separate_original=False,
             authenticated_grid=True, authenticated_form=True, aligned=True,
             total_header="含税总价（万元）", detail_header="含税报价（元）"):
    sources, requirements, sections, issues = [], [], [], []
    files = [tmp_path / "采购原件.txt", tmp_path / "其他项目.txt"]
    for file in files:
        file.write_text(file.stem, encoding="utf8")

    def source(identifier, quote, original, *, authenticated=True):
        locator = f"docx/body/{identifier}"
        if authenticated:
            locator += f"; quote_sha256={sha256(quote.encode()).hexdigest()}"
        sources.append(dict(source_id=identifier, title=original.stem, path=original, kind="tender",
                            provenance="synthetic", synthetic=True, locator=locator,
                            sha256=sha256(original.read_bytes()).hexdigest()))
        return [identifier]

    def requirement(rid, quote, original, *, category="commercial", mode="procedure", authenticated=True):
        refs = source(f"S-{rid}", quote, original, authenticated=authenticated)
        requirements.append(dict(requirement_id=rid, text=quote, category=category, response_mode=mode, source_refs=refs))

    rule = "报价有效期与投标有效期应保持一致。\n" if aligned else "报价遵循所附表格。\n"
    requirement("RULE", rule + general, files[int(separate_original)])
    requirement("PRICE", "本项目应注明税率。", files[0])
    sections.append(dict(section_id="RULES", title="商务办理", document_role="review", render_body=False,
                         requirement_refs=["RULE", "PRICE"]))
    for rid, title, header, annotation in (("TOTAL", "开标一览表", total_header, note),
                                            ("DETAIL", "分项报价明细表", detail_header, "")):
        grid = f"项目\t{header}\n服务\t"
        quote = f"{title}\n{grid}\n{annotation}".rstrip("\n")
        requirement(rid, quote, files[0], category="fixed_table", mode="table", authenticated=authenticated_form)
        refs = source(f"S-{rid}-GRID", grid, files[0], authenticated=authenticated_grid)
        issue = f"M-{len(issues) + 1:03d}"
        table = dict(table_id=f"T-{rid}", section_id=rid, title=title, columns=["项目", header],
                     rows=[[dict(text="服务"), dict(issue_refs=[issue])]], source_refs=refs, requirement_refs=[rid])
        issues.append(dict(issue_id=issue, title=f"{title}待填", section_id=rid, requirement_refs=[rid],
                           reason="待确定", action="按本次情况填写", source_requirement=quote))
        blocks = [dict(kind="table", table=table)]
        if annotation:
            blocks.append(dict(kind="paragraph", text=annotation, requirement_refs=[rid],
                               source_refs=source(f"S-{rid}-NOTE", annotation, files[0])))
        sections.append(dict(section_id=rid, title=title, requirement_refs=[rid], blocks=blocks))
    return DocumentPackage.model_validate(dict(schema_version="1.0", synthetic=True, title="跨标报价测试", preparation_note="测试",
        project=dict(project_id="TEST", name="测试项目", source_refs=["S-PRICE"]),
        company=dict(company_id="TEST", name="测试企业", source_refs=["S-PRICE"]), sources=sources,
        requirements=requirements, sections=sections, issues=issues))


def _quotations(package):
    return [item for item in build_operator_summary(package, task_list_catalog(package))["items"] if item["key"] == "quotation"]


def test_same_tax_basis_keeps_each_unit_and_conflicting_original_terms_reach_l1(tmp_path):
    package = _package(tmp_path)
    before = package.model_dump(mode="json")
    price, validity = _quotations(package)
    assert price["next_steps"] == ["总价按原表填报含税（万元）。", "分项价按原表填报含税（元）。", "按报价要求注明税率。"]
    assert {"S-TOTAL-GRID", "S-DETAIL-GRID", "S-PRICE"} <= set(price["source_refs"])
    assert set(validity["primary_source_refs"]) == {"S-RULE", "S-TOTAL"}
    assert "S-TOTAL-NOTE" in validity["source_refs"]
    assert not validity["issue_ids"]

    bid = _render_bid(package)
    checklist, _, _ = render_layered_review(package, bid, executive_front=True)
    cells = [cell.text for table in checklist.tables for row in table.rows for cell in row.cells]
    assert any("含税（万元）" in value and "含税（元）" in value for value in cells)
    assert any("自投标文件提交截止之日起45日历日" in value and "注：报价自开标之日起 45 天内有效" in value for value in cells)
    assert any(paragraph.text == "注：报价自开标之日起 45 天内有效" for paragraph in bid.paragraphs)
    assert package.model_dump(mode="json") == before


@pytest.mark.parametrize("options", [
    {"note": "报价有效期：自投标截止日期起45天"},
    {"separate_original": True},
    {"general": "质保期自投标截止之日起45日历日。"},
    {"note": "注：质保期自开标之日起45天"},
    {"aligned": False},
    {"authenticated_form": False},
    {"authenticated_grid": False},
])
def test_validity_review_requires_same_original_and_different_start_for_same_object(tmp_path, options):
    assert all("起算点" not in card["title"] for card in _quotations(_package(tmp_path, **options)))


@pytest.mark.parametrize("options", [{"authenticated_form": False}, {"authenticated_grid": False}])
def test_tax_scope_and_units_require_frozen_form_association(tmp_path, options):
    price, = _quotations(_package(tmp_path, **options))
    assert price["available"] == []
    assert "含税" not in "".join(price["next_steps"])
    assert "万元" not in "".join(price["next_steps"])


def test_two_total_amount_fields_keep_their_individual_currency_units(tmp_path):
    package = _package(tmp_path, total_header="含税总价（元）／不含税总价（万元）", detail_header="不含税报价（元）")
    price = _quotations(package)[0]
    assert price["next_steps"][:2] == ["总价按原表填报含税（元）、不含税（万元）。", "分项价按原表填报不含税（元）。"]
