from types import SimpleNamespace

from company_bid.platform import delivery_tools as dt


class _FakePdfDoc:
    def __init__(self, count):
        self._count = count

    def __getitem__(self, idx):
        page = SimpleNamespace()
        page.render = lambda scale=0.65: page
        page.to_pil = lambda: page
        page.convert = lambda mode: page
        return page

    def close(self):
        pass


def _run_compare(monkeypatch, page_texts, visually_blank=False, paragraphs=None):
    monkeypatch.setattr(dt, "_load_docx_with_rescue", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        dt,
        "_extract_document_view",
        lambda doc: SimpleNamespace(
            chapter_order=[],
            tables=[],
            paragraphs=[SimpleNamespace(text=t) for t in (paragraphs or [])],
        ),
    )
    monkeypatch.setattr(
        dt,
        "_load_pdf_with_validation",
        lambda raw: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda t=t: t) for t in page_texts]
        ),
    )
    monkeypatch.setattr(dt.pdfium, "PdfDocument", lambda raw: _FakePdfDoc(len(page_texts)))
    monkeypatch.setattr(
        dt,
        "_analyze_rendered_page_pixels",
        lambda pil: {
            "has_red_seal": False,
            "has_riding_seal": False,
            "red_pixel_count": 0,
            "red_ratio_pct": 0.0,
            "ink_ratio_pct": 0.1,
            "is_visually_blank": visually_blank,
        },
    )
    return dt.compare_word_and_stamped_pdf("final.docx", b"docx", "stamped.pdf", b"pdf")


def test_pure_scan_and_insufficient_text_warn_and_state_uncompared(monkeypatch):
    res = _run_compare(monkeypatch, [""])
    assert res["overall_status"] == "warning"
    notice = next(f for f in res["findings"] if f["category"] == "pure_scan_notice")
    assert notice["severity"] == "warning"
    assert "未比对金额和正文" in notice["detail"]


def test_sparse_text_cover_not_blank(monkeypatch):
    res = _run_compare(monkeypatch, ["QA Cover"], visually_blank=True)
    assert res["blank_pages"] == []
    assert res["pages"][0]["is_blank"] is False
    assert res["overall_status"] == "warning"
    notice = next(f for f in res["findings"] if f["category"] == "pure_scan_notice")
    assert "未比对金额和正文" in notice["detail"]


def test_stamp_cue_ignores_references_and_keeps_real_candidates():
    assert dt._extract_stamp_cue("目录\n报价函 ........ 3\n") == ""
    assert dt._extract_stamp_cue("报价函 ...... 2") == ""
    assert dt._extract_stamp_cue("资格初审表\n见报价函\n") == ""
    assert dt._extract_stamp_cue("条款提示：报价函须由法定代表人（签字）并加盖单位公章。") == ""
    assert dt._extract_stamp_cue("报价函\n致：某某招标代理有限公司\n我方郑重承诺如下事项。") == "报价函"
    assert dt._extract_stamp_cue("投标人（盖单位章）：\n日期：") == "投标人（盖单位章）"
    assert dt._extract_stamp_cue("响应人：青岛雅合科技发展有限公司（盖单位章）") != ""
    assert dt._extract_stamp_cue("法定代表人（或其委托代理人）： （签字或盖章）") != ""
    assert dt._extract_stamp_cue("3.商务报价函\n响应人：青岛雅合科技发展有限公司（盖单位章）\n法定代表人（或其委托代理人）： （签字或盖章）\n致：某某招标代理有限公司") != ""
    assert dt._extract_stamp_cue("3.商务报价函\n致：某某招标代理有限公司\n我方郑重承诺如下事项。") == "商务报价函"
    assert dt._extract_stamp_cue("目录\n商务报价函 ........ 3\n") == ""
    assert dt._extract_stamp_cue("资格初审表\n见报价函\n") == ""
    assert dt._extract_stamp_cue("投标人：须按要求加盖（盖单位章）") == ""


def test_missing_seal_hint_does_not_claim_authenticity_and_skips_reference(monkeypatch):
    pages = [
        "资格初审表\n审查意见：见报价函\n审查人：张三",
        "报价函\n致：某某招标代理有限公司\n我方郑重承诺报价如下事项。",
    ]
    res = _run_compare(monkeypatch, pages)
    assert [m["page"] for m in res["missing_seal_pages"]] == [2]
    seal = next(f for f in res["findings"] if f["category"] == "missing_seal")
    assert "不能据此判断印章真伪" in seal["detail"]


def test_join_wrapped_cn_upper_folds_same_page_wraps():
    assert dt._join_wrapped_cn_upper("壹佰壹拾捌万元\n整") == "壹佰壹拾捌万元整"
    assert dt._join_wrapped_cn_upper("壹佰壹拾捌万元 整") == "壹佰壹拾捌万元整"
    assert dt._join_wrapped_cn_upper("壹拾柒万陆仟\n伍佰元整") == "壹拾柒万陆仟伍佰元整"


def test_same_page_wrapped_upper_amount_no_false_positive(monkeypatch):
    pages = [
        "报价金额核对页\n投标总价（大写）：壹佰壹拾捌万元\n整\n本页为报价金额核对页，文字层完整可读取。",
    ]
    res = _run_compare(monkeypatch, pages, paragraphs=["投标总价（大写）：壹佰壹拾捌万元整"])
    assert not [f for f in res["findings"] if f["category"] == "amount_diff"]
    assert res["overall_status"] == "pass"


def test_cross_page_upper_amounts_not_joined(monkeypatch):
    pages = [
        "本页为报价金额核对页，文字层完整可读取，内容充实。\n投标总价（大写）：壹佰壹拾捌万元",
        "整份投标文件另册装订，本页用于文字层完整可读取性检测。",
    ]
    res = _run_compare(monkeypatch, pages, paragraphs=["投标总价（大写）：壹佰壹拾捌万元整"])
    diffs = [f for f in res["findings"] if f["category"] == "amount_diff"]
    assert any("壹佰壹拾捌万元整" in f["title"] for f in diffs if f["severity"] == "blocker")
    assert res["overall_status"] == "fail"


def test_tampered_upper_amount_still_redline(monkeypatch):
    pages = [
        "报价金额核对页\n投标总价（大写）：壹佰捌拾捌万元整\n本页为报价金额核对页，文字层完整可读取。",
    ]
    res = _run_compare(monkeypatch, pages, paragraphs=["投标总价（大写）：壹佰壹拾捌万元整"])
    assert res["overall_status"] == "fail"
    diffs = [f for f in res["findings"] if f["category"] == "amount_diff"]
    assert diffs and all(f["severity"] == "blocker" for f in diffs)
    assert any("壹佰壹拾捌万元整" in f["title"] for f in diffs)
    assert any("壹佰捌拾捌万元整" in f["title"] for f in diffs)
