import pytest
from docx import Document

from company_bid.bidder_form_slots import bidder_authorization_form, bidder_form
from company_bid.planning import plan_bid
from company_bid.rendering import _render_bid
from company_bid.source_format_rendering import PrescribedSigningLine, render_signing_line, source_form_fills
from test_batch3_polish import _package
from test_batch4_polish import _form, _form_lines
from test_planning import Context, extract, fixture, no_call, response


@pytest.mark.parametrize("representatives", [(), ("合成代表",), ("合成代表", "另一代表")])
def test_prescribed_authorization_fills_printed_identity_and_retains_pending_fields(tmp_path, representatives):
    manifest, parsed = fixture(tmp_path)
    manifest["facts"].extend(
        {"fact_id": f"F-AUTH-{index}", "label": label, "value": value, "source_refs": ["company"]}
        for index, (label, value) in enumerate([
            *(("法定代表人", name) for name in representatives), ("代理人姓名", "不可推定的代理人"),
        ])
    )
    declaration = "本人 （姓名）系 （投标人名称）的法定代表人，现委托 （姓名）作为代理人。"
    term = "本授权书有效期自签署之日起至________。"
    signing = ["投标人： （盖单位章）", "法定代表人： （签字或盖章）", "委托代理人： （签字）", "委托日期： 年 月 日"]
    power = _form_lines(parsed, "PA", ["1 法人代表授权书", "法定代表人授权委托书", declaration, term, *signing])
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=[_form(power)]))
    plan = plan_bid(Context(), extracted, parsed, manifest, no_call, {"organize_response": True})
    section = next(item for item in plan["sections"] if item["title"] == "1 法人代表授权书")
    assert declaration in [block["text"] for block in section["fixed_content"]]
    assert any(item["section_id"] == section["section_id"] and "待填写" in item["title"] for item in plan["issues"])

    package = _package(plan)
    paragraphs = [p.text for p in _render_bid(package).paragraphs]
    name = "合成代表" if len(representatives) == 1 else "【待补】"
    assert f"本人 {name}系 虚构测试公司的法定代表人，现委托 （姓名）作为代理人。" in paragraphs
    assert term in paragraphs
    assert all(line in paragraphs for line in signing)
    assert not any("不可推定的代理人" in paragraph for paragraph in paragraphs)

    power = next(item for item in package.sections if item.section_id == section["section_id"])
    seal_index = next(index for index, block in enumerate(power.blocks) if block.kind == "paragraph" and block.text == signing[0])
    canonical = power.model_copy(update={"title": "二、授权委托书"})
    assert source_form_fills(package, canonical)[seal_index][0][2].strip() == "虚构测试公司"
    assert seal_index not in source_form_fills(package, power)

    for tab, expected in [(300, "虚构测试公司"), (100, "")]:
        line = PrescribedSigningLine(595, 30, 20, "宋体", 12, False, ("投标人：", "（盖单位章）"), (tab,), True)
        document = Document()
        assert render_signing_line(document, line, original=signing[0], package=package, section_title=power.title)
        row, = document.paragraphs
        assert row.text == f"投标人：{expected}\t（盖单位章）"
        assert len(row.paragraph_format.tab_stops) == 1
        assert any(run.underline for run in row.runs) is bool(expected)


@pytest.mark.parametrize("title", ["二、制造商授权委托书", "二、采购人授权书", "1 授权书"])
def test_other_or_unspecified_company_authorization_is_not_a_bidder_form(title):
    assert not bidder_authorization_form(title)
    assert not bidder_form(title)
