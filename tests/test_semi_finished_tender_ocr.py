"""Verify scan OCR freezing with synthetic pages and zero external calls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from docx import Document
from PIL import Image
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from company_bid import material_deepseek_ocr as official
from company_bid.platform import semi_finished_runner as runner, tender_ocr
from company_bid.platform import quotas
from company_bid.platform.db import Conflict
from company_bid.platform.quotas import RunBudget, RunBudgetExceeded
from company_bid.platform.semi_finished_inputs import freeze_inputs
from company_bid.provider import ProviderFailure
from company_bid.runtime import Executor, NodeSpec
from company_bid.storage import LocalStore, atomic_json, digest, json_bytes

from test_m2_platform import _command, _login, _project, _schema, _view, _worker, platform, web
from test_m3_platform import _upload
from test_semi_finished_runner import _manifest, _source


@pytest.fixture(autouse=True)
def _offline_tender_role_classification(monkeypatch):
    from company_bid.platform import tender_file_roles

    original = tender_file_roles.classify_tender_bundle_roles

    def offline(files, **kwargs):
        kwargs["backend"] = "offline"
        return original(files, **kwargs)

    monkeypatch.setattr(tender_file_roles, "classify_tender_bundle_roles", offline)


def _scan_pdf(path, *, native=True, scans=2):
    canvas = Canvas(str(path))
    if native:
        canvas.drawString(50, 650, "Native deadline 15 March 2028")
        canvas.showPage()
    for index in range(scans):
        image = ImageReader(Image.new("RGB", (240, 320), (70 + index, 190, 210)))
        canvas.drawImage(image, 50, 100, 480, 640)
        canvas.drawString(285, 30, str(index + 1 + native))
        canvas.showPage()
    canvas.save()


def _reply(text, purpose="rich_layout_recognition", finish_reason="stop"):
    output_tokens = 3 if text.strip() else 0
    return 200, {}, json_bytes({"id": "ocr-scan-fixture", "object": "ocr.result", "created": 0,
        "purpose": purpose, "page_count": 1, "pages": [{"index": 0, "text": text, "finish_reason": finish_reason}],
        "usage": {"input_tokens": 2, "output_tokens": output_tokens, "total_tokens": 2 + output_tokens}})


def _forbid_network(*args, **kwargs):
    pytest.fail("an offline scan requested the real HTTP transport")


def _freeze(root, source, transport=None, *, on_progress=None):
    def handler(ctx, data):
        work = root / ctx.run_id
        work.mkdir()
        manifest, _, stats = freeze_inputs(ctx, data, work, lambda: None, on_progress=on_progress)
        return {"manifest": manifest, "stats": stats}

    executor = Executor(root, [NodeSpec("SEMI_FINISHED", "synthetic-scan-ocr.v1", handler)],
                        {"platform_model_backend": "offline"})
    if transport is not None:
        executor.store.ocr_transport = transport
    return executor, executor.create_run({"manifest": source})


def _frozen(executor, result):
    assert result["status"] == "succeeded", result["error_code"]
    output = executor.store.read_json(result["nodes"][0]["output_ref"])["data"]
    manifest = json.loads(Path(output["manifest"]["path"]).read_bytes())
    raw = Path(manifest["tender_ocr"]["path"]).read_bytes()
    assert sha256(raw).hexdigest() == manifest["tender_ocr"]["sha256"]
    return json.loads(raw), output["stats"]


def test_project_ocr_counts_stay_cumulative_and_keep_failed_source_and_page(tmp_path, monkeypatch):
    main, attachment = tmp_path / "main.pdf", tmp_path / "attachment.pdf"
    _scan_pdf(main, scans=1)
    _scan_pdf(attachment, scans=2)
    manifest = _manifest(tmp_path, main, [_source(attachment, "tender-attachment")])
    events, transported = [], []

    def record(body, media, secret, timeout, *, identity, **kwargs):
        transported.append(identity["page"])
        if len(transported) == 2:
            return _reply("模型输出截断", finish_reason="length")
        return _reply("第一份原件的扫描正文")

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, record, on_progress=lambda **event: events.append(event))
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    assert transported == [2, 2]
    assert [(e["event"], e["source_title"], e["page"], e["ocr_done"]) for e in events] == [
        ("project_open", None, None, 0),
        ("pdf_open", "main.pdf", None, 0),
        ("ocr_page_start", "main.pdf", 2, 0),
        ("ocr_page_done", "main.pdf", 2, 1),
        ("pdf_done", "main.pdf", 2, 1),
        ("pdf_open", "attachment.pdf", None, 1),
        ("ocr_page_start", "attachment.pdf", 2, 1),
        ("ocr_page_failed", "attachment.pdf", 2, 1),
    ]
    assert all(e["project_pages_total"] == 5 and e["project_ocr_total"] == e["ocr_total"] == 3 for e in events)
    assert events[-1]["error_code"] == "MATERIAL_OCR_OUTPUT_INCOMPLETE"
    assert events[-1]["ocr_live"] == 1 and events[-1]["ocr_cached"] == 0
    attempt = result["nodes"][0]["attempts"][0]
    failure = next(item for item in attempt["captures"] if item["name"] == "semi-finished-tender-ocr-error")
    capture = executor.store.read_json(failure["ref"])
    assert capture["source_title"] == "attachment.pdf" and capture["page"] == 2


@pytest.mark.parametrize("text", [
    "正文可读内容" * 20 + "\uf052\uE303",
    "正文可读内容" * 20 + "\ufffd\uf052",
    "正文可读内容" * 20 + "\uf052" * 10,
    "正文可读内容" * 5 + " " * 1000 + "\uf052" * 6,
    "只有几个字\uf052",
    "\uf052" * 150,
])
def test_symbol_handling_rejects_garbled_or_insubstantial_text(text):
    normalized, count = tender_ocr._native_symbols(text)
    assert (normalized, count) == (text, 0)
    assert not tender_ocr._usable_native(normalized)


def test_empty_native_extraction_with_painted_text_is_not_counted_as_blank():
    def objects(*, filter=None):
        return iter(()) if filter else iter((SimpleNamespace(type=1),))

    page = SimpleNamespace(get_textpage=lambda: SimpleNamespace(get_text_bounded=lambda: "", close=lambda: None),
                           get_size=lambda: (600, 800), get_objects=objects)
    assert tender_ocr._classify_pdf_page(page) == ("", False, 0, False)
    page.get_objects = lambda **_: iter(())
    assert tender_ocr._classify_pdf_page(page) == ("", False, 0, True)


@pytest.fixture
def real_ocr_fixture():
    if not (path := os.environ.get("COMPANY_BID_REAL_TENDER_OCR_FIXTURE")):
        pytest.skip("未指定受控原件及已保存响应的离线验证清单")
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize("name,total,anchors,blanks", [
    ("inspection", 74, {8: "响应人须知前附表", 23: "45万元", 52: "现场或异地培训费用",
                         53: "不含税服务费用保持不变", 54: "履约保函应为由甲方认可",
                         57: "万分之五作为违约金", 59: "知识产权和工作条件", 63: "与履行本合同有关"}, {30}),
    ("nanchang", 94, {11: "最高投标限价", 45: "本费用为包干含税价格", 46: "分别承担各自因履行本合同",
                       47: "见索即付的履约保函", 50: "甲方应按合同规定按时向乙方支付",
                       51: "甲方单方终止合同自书面通知送达", 55: "适用法律和争议解决"}, set()),
    ("zhejiang", 74, {31: "报价部分评分标准"}, set()),
])
def test_real_native_tender_symbols_remain_searchable(real_ocr_fixture, name, total, anchors, blanks):
    from experiments.deepseek_harness.knowledge import Knowledge

    source = real_ocr_fixture[name]
    raw = Path(source["path"]).read_bytes()
    assert sha256(raw).hexdigest() == source["sha256"]
    with tender_ocr.pdf_pages(raw, lambda: None, render=False) as (count, pages):
        pages = list(pages)
    assert count == total
    assert {page.number for page in pages if page.blank} == blanks
    assert {page.number for page in pages if page.pua_symbol_count} == set(anchors)
    assert all(page.has_native_text and "□[符号待核原图]" in page.native_text for page in pages if page.number in anchors)
    assert all(not page.has_native_text and not page.native_text for page in pages if page.number in blanks)

    knowledge = Knowledge.__new__(Knowledge)
    # Search and view tests have no frozen OCR records; an independent scan
    # elsewhere in the document deliberately remains outside this replay.
    knowledge.pdf_row = {"source_id": "sample", "sha256": source["sha256"], "role": "project_supplement"}
    knowledge.pdf_rows = {"sample": knowledge.pdf_row}
    knowledge.tender_ocr = {"sample": {}}
    knowledge.pdf_symbol_counts = {"sample": {}}
    knowledge.pdf_texts = {"sample": knowledge._read_pdf("sample", raw)}
    knowledge.ocr = []
    knowledge._page_grids = lambda *_: []
    for number, query in anchors.items():
        hits = knowledge._tender_search(query, scope="pdf", limit=total)["items"]
        assert any(hit["page"] == number and hit["text_source"] == "native" for hit in hits)
        result = json.loads(knowledge._page_view(number)[0]["text"])
        assert result["pua_symbol_count"] == pages[number - 1].pua_symbol_count
        assert result["native"]["text"].count("□[符号待核原图]") == result["pua_symbol_count"]
        assert "核对原图" in result["symbol_notice"]


def test_saved_zhejiang_p10_response_replays_v4_without_replacing_prior_failure(real_ocr_fixture):
    from experiments.deepseek_harness.knowledge import _validate_ocr_tables

    fixture = real_ocr_fixture["zhejiang_p10"]
    source, response = (Path(fixture[k]).read_bytes() for k in ("path", "response"))
    assert sha256(source).hexdigest() == fixture["sha256"]
    assert sha256(response).hexdigest() == fixture["response_sha256"]
    with tender_ocr.pdf_pages(source, lambda: None, render={10}) as (_, pages):
        page = next(page for page in pages if page.number == 10)
    image_hash = sha256(page.png).hexdigest()
    assert image_hash == fixture["rendered_png_sha256"]
    args = {"width": int.from_bytes(page.png[16:20], "big"), "height": int.from_bytes(page.png[20:24], "big"),
            "image_sha256": image_hash, "identity": {"image_sha256": image_hash}, "call_id": fixture["call_id"]}
    payload = tender_ocr._json(response)
    with pytest.raises(tender_ocr.MaterialOCRQualityFailure, match="MATERIAL_OCR_TABLE_INVALID"):
        tender_ocr.parse_ocr_response(payload, config=tender_ocr.ocr_configuration(version=3), **args)
    result = tender_ocr.parse_ocr_response(payload, config=tender_ocr.ocr_configuration(version=4), **args)
    summary, breakdown = result["tables"]
    assert [(t["row_count"], t["column_count"]) for t in (summary, breakdown)] == [(5, 3), (3, 8)]
    assert all(t["caption"].startswith("工程名称：") for t in (summary, breakdown))
    assert {c["text"] for c in breakdown["cells"] if c["column"] == 4} >= {"工程量", "36", "200"}
    assert [sum(c["empty_cell"] for c in t["cells"]) for t in (summary, breakdown)] == [4, 8]
    assert all(word in result["text"] for word in ("工程名称", "综合单价", "合价"))
    _validate_ocr_tables(tender_ocr.OCRPageText(result["text"], result["tables"]).tables, 10)


def test_selected_scan_pages_concurrent_cache_and_cross_page_authentication(tmp_path, monkeypatch):
    pdf = tmp_path / "mixed.pdf"
    _scan_pdf(pdf)
    source = _manifest(tmp_path, pdf)
    calls = []

    def recorded(body, media, secret, timeout, *, identity, purpose, **kwargs):
        calls.append(identity["page"])
        return _reply(f"必须提交扫描页证明 {identity['page']}", purpose)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    cold = tender_ocr.probe_tender_pdf(_source(pdf, "tender-primary"), LocalStore(tmp_path))
    assert cold == {"total_pages": 3, "native_text_pages": 1, "image_only_pages_count": 2, "cached_ocr_pages_count": 0}
    jobs = [_freeze(tmp_path, source, recorded) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(executor.execute, run) for executor, run in jobs]
        outputs = [_frozen(executor, job.result(timeout=30)) for (executor, _), job in zip(jobs, [first, second])]
    assert calls == [2, 3]
    assert outputs[0][0] == outputs[1][0]
    assert [row["page"] for row in outputs[0][0]] == [2, 3]
    assert all(row["reading_source"] == "deepseek_official_ocr" for row in outputs[0][0])
    assert sum(stats["simulated_ocr_calls"] for _, stats in outputs) == 2
    assert sum(stats["simulated_ocr_cache_hits"] for _, stats in outputs) == 2
    assert all(stats["ocr_calls"] == stats["ocr_cache_hits"] == 0 for _, stats in outputs)

    folder = tmp_path / "tender-ocr-test-cache"
    receipts = sorted(folder.rglob("*.json"))
    first_receipt, second_receipt = [json.loads(path.read_bytes()) for path in receipts]
    # A different page from the same run also has a valid response artifact.
    # Rebinding its text and response together must still fail authentication.
    atomic_json(receipts[0], {**second_receipt, "key": first_receipt["key"]})
    executor, run = _freeze(tmp_path, source, recorded)
    assert executor.execute(run)["error_code"] == "SEMI_FINISHED_TENDER_OCR_CACHE_INTEGRITY"
    assert calls == [2, 3]


@pytest.mark.parametrize("failure,detail", [
    ("http", "MATERIAL_OCR_HTTP_ERROR"),
    ("truncated", "MATERIAL_OCR_OUTPUT_INCOMPLETE"),
    ("garbled", "SEMI_FINISHED_TENDER_OCR_TEXT_UNREADABLE"),
    ("empty", "SEMI_FINISHED_TENDER_OCR_TEXT_UNREADABLE"),
])
def test_first_failure_stops_next_page_and_never_purchases_again(tmp_path, monkeypatch, failure, detail):
    pdf = tmp_path / "scanned.pdf"
    _scan_pdf(pdf, native=False)
    source = _manifest(tmp_path, pdf)
    calls = []

    def record_failure(body, media, secret, timeout, *, identity, purpose, **kwargs):
        calls.append((identity["page"], purpose))
        if failure == "http":
            return 429, {}, b'{"error":{"code":"test-rate-limit"}}'
        return _reply({"truncated": "输出中断", "garbled": "\ufffd\ufffd漏", "empty": ""}[failure], purpose,
                      finish_reason="length" if failure == "truncated" else "stop")

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, source, record_failure)
    first = executor.execute(run)
    assert first["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    validation = next(item for item in first["nodes"][0]["attempts"][0]["captures"] if item["name"].startswith("validation-"))
    assert executor.store.read_json(validation["ref"])["error_code"] == detail
    assert list(tmp_path.rglob("*ocr-response-raw-*.bin"))
    assert not list((tmp_path / "tender-ocr-test-cache").rglob("*.json"))
    fresh, second = _freeze(tmp_path, source, record_failure)
    assert fresh.execute(second)["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    assert calls == [(1, tender_ocr.RICH_PURPOSE)] + ([(1, tender_ocr.TEXT_PURPOSE)] if failure == "empty" else [])


@pytest.mark.parametrize("alternate", ["扫描附件可读正文", "", "[无法识别]"])
def test_empty_scan_switches_once_and_publishes_with_exact_unread_page_checklist(tmp_path, monkeypatch, alternate):
    from experiments.deepseek_harness import guardrail, knowledge

    main, annex = tmp_path / "main.pdf", tmp_path / "站场分布表.pdf"
    _scan_pdf(main, scans=0)
    _scan_pdf(annex, native=False)
    initial = _manifest(tmp_path, main, [_source(annex, "annex-1")])
    calls = []

    def wire(*args, purpose, identity, **kwargs):
        calls.append((identity["page"], purpose))
        text = "后续扫描页通过" if identity["page"] == 2 else alternate if purpose == tender_ocr.TEXT_PURPOSE else " \n"
        return _reply(text, purpose)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    engine = Executor(tmp_path, [NodeSpec("SEMI_FINISHED", runner.runner_fingerprint(), runner.run_semi_finished)],
                      {"platform_model_backend": "offline"})
    engine.store.ocr_transport = wire
    state = engine.execute(engine.create_run({"manifest": initial}))
    assert state["status"] == "succeeded", state["error_code"]
    result = engine.store.read_json(state["nodes"][0]["output_ref"])["data"]
    stats = result["semi_finished_summary"]
    assert stats["ocr_calls"] == stats["provider_calls"] == 0 and stats["simulated_ocr_calls"] == 3
    assert set(result["files"]) == {"bid_docx", "issues_docx"}
    assert calls == [(1, tender_ocr.RICH_PURPOSE), (1, tender_ocr.TEXT_PURPOSE), (2, tender_ocr.RICH_PURPOSE)]
    captured = [engine.store.read_json(c["ref"]) for c in state["nodes"][0]["attempts"][0]["captures"]
                if c["name"].startswith("request-")]
    assert len({r["call_id"] for r in captured}) == 3
    assert len({r["purchase_key"] for r in captured}) == 3
    assert all(r["automatic_retry"] is r["local_fallback"] is False for r in captured)

    path = next(tmp_path.glob("dsh/*/manifest.private.local.json"))
    frozen = json.loads(path.read_bytes())
    loaded = knowledge.Knowledge(path)
    reading = json.loads(loaded._page_view(1, source_id="annex-1")[0]["text"])
    assert loaded._page(2, "annex-1") == "后续扫描页通过"
    if alternate.startswith("扫描"):
        assert reading["ocr_transcription"]["purpose"] == tender_ocr.TEXT_PURPOSE
        assert reading["ocr_transcription"]["text"] == alternate
        assert "unread_ocr_pages" not in frozen
        (cache,) = list((tmp_path / "tender-ocr-test-cache").rglob("p1-*.json"))
        cache.unlink()  # A lost cache promotion must still reuse the original text purchase.
    else:
        [unread] = frozen["unread_ocr_pages"]
        assert unread == {"source_id": "annex-1", "source_sha256": sha256(annex.read_bytes()).hexdigest(),
                          "page": 1, "reason": tender_ocr.TEXT_UNREADABLE,
                          "rendered_png_sha256": captured[1]["image_sha256"]}
        assert reading["text_source"] == "unread_ocr" and "核对原件" in reading["notice"]
        assert "ocr_transcription" not in reading and loaded._page(1, "annex-1") == ""
        monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
        assert loaded._page_view(1, view="image", source_id="annex-1")[1]["type"] == "image"
        issues = Document(BytesIO(engine.store.read_bytes(result["files"]["issues_docx"])))
        assert "核对《站场分布表.pdf》物理第 1 页的扫描原件" in "\n".join(
            c.text for t in issues.tables for r in t.rows for c in r.cells)
        todo = [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}]
        docs = {"bid": [("toc", [{"type": "toc"}])], "issues": [("todo", todo)]}
        for wrong in ["核对《站场分布表.pdf》物理第 11 页原件", "核对《其他附件.pdf》物理第 1 页原件"]:
            todo[:] = [todo[0], {"type": "p", "text": wrong}]
            findings = guardrail.verify_semi_finished(path, docs, tmp_path, "样本")["findings"]
            assert any(f["rule"] == "unread_ocr_page_missing_in_checklist" and f["pages"] == [1] for f in findings)
        todo[1]["text"] = "【待办-P2：核对《站场分布表.pdf》物理第 1 页扫描原件】"
        assert guardrail.verify_semi_finished(path, docs, tmp_path, "样本")["passed"]
        unread["rendered_png_sha256"] = "f" * 64
        bad = tmp_path / "bad-manifest.json"
        bad.write_bytes(json_bytes(frozen))
        with pytest.raises(knowledge.EvidenceError, match="渲染图不符"):
            knowledge.Knowledge(bad)

    resumed, child = _freeze(tmp_path, initial, wire)
    _, warm = _frozen(resumed, resumed.execute(child))
    assert warm["simulated_ocr_calls"] == 0 and len(calls) == 3
    assert warm["ocr_read_pages"] == stats["ocr_read_pages"]
    assert warm["ocr_unread_pages"] == stats["ocr_unread_pages"]


def test_success_rebuilt_from_immutable_call_capture_after_cache_promotion_loss(tmp_path, monkeypatch):
    pdf = tmp_path / "scanned.pdf"
    _scan_pdf(pdf, native=False, scans=1)
    source = _manifest(tmp_path, pdf)
    calls = []

    def recorded(*args, identity, **kwargs):
        calls.append(identity["page"])
        return _reply("请于截止前提交采购响应文件")

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, source, recorded)
    original, _ = _frozen(executor, executor.execute(run))
    cache = next((tmp_path / "tender-ocr-test-cache").rglob("*.json"))
    cache.unlink()
    resumed, second = _freeze(tmp_path, source, recorded)
    replayed, stats = _frozen(resumed, resumed.execute(second))
    assert replayed == original and stats["simulated_ocr_cache_hits"] == 1 and calls == [1]


def test_scan_table_shapes_from_each_authenticated_response_without_extra_parsing(tmp_path, monkeypatch):
    pdf = tmp_path / "forms.pdf"
    _scan_pdf(pdf, native=False)
    source = _manifest(tmp_path, pdf)
    headers = ["序号", "名称", "职务", "资质", "经验", "备注"]
    form = ("<table><tr>" + "".join(f"<th>{value}</th>" for value in headers) + "</tr>"
            + ("<tr>" + "<td></td>" * 6 + "</tr>") * 10 + "</table>")
    merged = ("<table><tr><th rowspan=\"2\">分组</th><th colspan=\"2\"></th></tr>"
              "<tr><td></td><td></td></tr><tr><td></td><td></td><td></td></tr></table>")
    calls, parses = [], []
    parse = official.parse_response

    def counted_parse(*args, **kwargs):
        parses.append(kwargs["identity"]["page"])
        return parse(*args, **kwargs)

    def recorded(*args, identity, **kwargs):
        calls.append(identity["page"])
        return _reply(form + "\n" + merged if identity["page"] == 1 else "本页无申请表")

    monkeypatch.setattr(official, "parse_response", counted_parse)
    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, cold = _freeze(tmp_path, source, recorded)
    original, stats = _frozen(executor, executor.execute(cold))
    assert stats["simulated_ocr_calls"] == 2 and calls == [1, 2]
    assert parses == [1, 1, 2, 2]
    assert original[0]["tables"] == [
        {"table": 1, "row_count": 11, "column_count": 6, "blank_rows": 10, "headers": headers},
        {"table": 2, "row_count": 3, "column_count": 3, "blank_rows": 1, "headers": ["分组", ""]},
    ]
    assert "tables" not in original[1]
    paths = sorted((tmp_path / "tender-ocr-test-cache").rglob("p*-*.json"))
    cached_bytes = [path.read_bytes() for path in paths]
    for page, raw in zip(original, cached_bytes, strict=True):
        receipt = json.loads(raw)
        assert "tables" not in receipt
        assert receipt["text_sha256"] == digest(page["text"])
        assert all(page[field] == value for field, value in receipt["key"].items())

    resumed, warm = _freeze(tmp_path, source, recorded)
    replay, stats = _frozen(resumed, resumed.execute(warm))
    assert stats["simulated_ocr_cache_hits"] == 2 and calls == [1, 2]
    assert parses == [1, 1, 2, 2, 1, 2]
    assert replay == original
    assert [path.read_bytes() for path in paths] == cached_bytes


def test_active_http_child_is_killed_on_guard_stop(monkeypatch):
    class IsolatedJob:
        def attach(self, process):
            assert process is child

        def resume(self, process):
            assert process is child

        def close(self):
            pass

    class ActiveChild:
        killed = False

        def communicate(self, request=None, *, timeout=None):
            if not self.killed:
                assert request is not None and timeout <= 0.20
                raise subprocess.TimeoutExpired("fixture", timeout)
            return b"", b""

        def kill(self):
            self.killed = True

    child = ActiveChild()
    monkeypatch.setattr(official.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr("company_bid.platform.semi_finished_process._WindowsJob", IsolatedJob)
    checks = iter(([True] if official.os.name == "nt" else []) + [True, True, False])

    def guard():
        if not next(checks):
            raise ProviderFailure("LEASE_STOPPED_FIXTURE")

    with pytest.raises(ProviderFailure, match="LEASE_STOPPED_FIXTURE"):
        official._transport(b"body", "test", "synthetic-secret", 3, guard=guard)
    assert child.killed


def test_transport_drains_a_real_bounded_local_child_without_network(monkeypatch):
    popen = subprocess.Popen
    child = ("import json, sys, time; json.load(sys.stdin); time.sleep(0.25); "
             "json.dump({'status': 200, 'headers': {}, 'body': 'b2s='}, sys.stdout)")
    monkeypatch.setattr(official.subprocess, "Popen", lambda _, **options: popen([sys.executable, "-c", child], **options))
    assert official._transport(b"body", "local-test", "synthetic-secret", 5, guard=lambda: None) == (200, {}, b"ok")


@pytest.mark.parametrize(("backend", "frozen_seconds", "remaining", "freeze_seconds", "expected_end"), [
    ("deepseek", 3600, None, 1200, 2100),
    ("deepseek", 3600, None, 3200, 3600),
    ("deepseek", 900, None, 800, 900),
    ("deepseek", 3600, 1000, 950, 1000),
    ("deepseek", 3600, 1000, 1000, None),
    ("offline", 3600, None, 800, 900),
])
def test_freeze_has_run_deadline_and_sdk_gets_a_separate_cap(tmp_path, monkeypatch, backend, frozen_seconds,
                                                        remaining, freeze_seconds, expected_end):
    started = 100
    now = started
    config = {"platform_model_backend": backend,
              "platform_budget": RunBudget(max_execution_seconds=frozen_seconds).as_dict()}
    store = SimpleNamespace(root=tmp_path)
    if remaining is not None:
        store.quota = SimpleNamespace(db=SimpleNamespace(remaining_execution=lambda _: remaining), claim=object())
    ctx = SimpleNamespace(run_id="a" * 32, execution_config=config, executor=SimpleNamespace(store=store))
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(runner, "harness_dir", lambda: tmp_path)
    monkeypatch.setattr(runner, "package_index_class", lambda: None)
    monkeypatch.setattr(runner, "_harness_module", lambda _: SimpleNamespace(preflight_wps=lambda: None))
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda _: None)
    monkeypatch.setattr(runner, "_credential", lambda: "synthetic-only")
    monkeypatch.setattr(runner, "_work_directory", lambda _: tmp_path)
    monkeypatch.setattr(runner, "ocr_run_reserve", lambda _: Decimal(0))

    def freeze(_ctx, _data, _work, guard, **_options):
        nonlocal now
        now += freeze_seconds
        guard()
        return {"path": "fixture.json"}, "fixture", {
            "ocr_calls": 0,
            "ocr_cache_hits": 0,
            "simulated_ocr_calls": 0,
            "simulated_ocr_cache_hits": 0,
            "ocr_read_pages": 0,
            "ocr_unread_pages": 0,
            "native_text_pages": 0,
            "pua_symbol_pages": 0,
            "blank_pages": 0,
            "unread_native_pages": 0,
            "project_pages_total": 0,
            "project_ocr_total": 0,
        }

    def stop_at_boundary(guard, deadline):
        nonlocal now
        assert expected_end is not None and deadline == started + expected_end
        guard()
        now = deadline
        with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TIME_LIMIT"):
            guard()
        raise ProviderFailure("LOCAL_DEADLINE_FIXTURE")

    def mock_sdk(_ctx, _work, _manifest, _output, _harness, _env, _budget, guard, deadline, **_options):
        assert backend == "deepseek"
        stop_at_boundary(guard, deadline)

    def mock_render(_command, *, guard, deadline, **_options):
        assert backend == "offline"
        stop_at_boundary(guard, deadline)

    monkeypatch.setattr(runner, "freeze_inputs", freeze)
    monkeypatch.setattr(runner, "_sdk_runner", mock_sdk)
    monkeypatch.setattr(runner, "run_process", mock_render)
    error = "SEMI_FINISHED_TIME_LIMIT" if expected_end is None else "LOCAL_DEADLINE_FIXTURE"
    with pytest.raises(ProviderFailure, match=error):
        runner.run_semi_finished(ctx, {})


def test_sdk_deadline_fences_the_model_slot_wait_before_reservation(tmp_path, monkeypatch):
    expired = False

    def sdk_guard():
        if expired:
            raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")

    @contextmanager
    def wait_in_slot(db, kind, *, quota, check):
        nonlocal expired
        assert db is quota.db and kind == "model"
        check()
        expired = True
        check()
        pytest.fail("expired SDK should never acquire a model slot")
        yield

    store = LocalStore(tmp_path)
    db = SimpleNamespace(reserve_sdk_budget=_forbid_network)
    store.quota = SimpleNamespace(db=db)
    ctx = SimpleNamespace(executor=SimpleNamespace(store=store))
    monkeypatch.setattr(runner, "_verify_sdk_configuration", lambda _: {"node": "fixture", "cli": "fixture"})
    monkeypatch.setattr(quotas, "_acquire", wait_in_slot)
    monkeypatch.setattr(runner, "run_process", _forbid_network)
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TIME_LIMIT"):
        runner._sdk_runner(ctx, tmp_path, {"path": "fixture.json"}, tmp_path / "draft", tmp_path,
                           {}, RunBudget(), sdk_guard, runner.time.monotonic() + 60, credential="synthetic-only")
    assert not list(tmp_path.rglob("*sdk-intent*"))


def test_platform_live_path_reserves_ocr_before_sdk_and_reuses_in_a_second_run(web, monkeypatch, tmp_path):
    db, engine, _, _, app = web
    engine.backend = "deepseek"
    _, owner = _login(app, db)
    project = _project(owner)
    mixed = tmp_path / "mixed.pdf"
    _scan_pdf(mixed, scans=1)
    upload = _upload(owner, project, "tender.pdf", mixed.read_bytes()).json()
    route = f"/projects/{project}/runs"
    body = {"pipeline": "semi_finished_agent", "backend": "deepseek", "tender_input_id": upload["input_id"]}
    calls, freezes = [], []
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "host-fixture-secret-no-network")
    monkeypatch.delenv("COMPANY_BID_M3_MAX_EXECUTION_SECONDS", raising=False)
    monkeypatch.delenv("COMPANY_BID_M3_MAX_ESTIMATED_USD", raising=False)
    monkeypatch.setattr(runner, "sdk_configuration", lambda: {"version": "instrumented-fixture"})
    monkeypatch.setattr(runner._harness_module("preview"), "preflight_wps", lambda: None)

    def wire(body, media, secret, timeout, *, guard):
        guard()
        assert b"name=\"file\"" in body and b"host-fixture-secret" not in body
        with _schema(db) as connection:
            rows = connection.execute("""SELECT estimated_upper_usd, simulated, transport_started_at
                FROM provider_call_attempts WHERE call_kind = 'ocr'""").fetchall()
        assert len(rows) == 1 and rows[0]["estimated_upper_usd"] == Decimal("0.0015")
        assert rows[0]["simulated"] is False and rows[0]["transport_started_at"] is not None
        calls.append(1)
        return _reply("扫描件明确要求提供营业执照")

    def freeze_boundary(ctx, work, binding, *args, ocr_reserved, credential,
                        wps_available=True, wps_degraded_reason=None):
        assert credential == "host-fixture-secret-no-network"
        assert wps_available is True and wps_degraded_reason is None
        assert ctx.execution_config["platform_budget"]["max_estimated_usd"] == "1.75"
        assert ctx.execution_config["platform_budget"]["max_execution_seconds"] == 3600
        assert ocr_reserved == (Decimal(0) if freezes else Decimal("0.0015"))
        freezes.append(json.loads(Path(binding["path"]).read_bytes()))
        claim = ctx.executor.store.claim
        if len(freezes) == 1:
            db.run_transport_ceiling = Decimal("1.001")
            with pytest.raises(RunBudgetExceeded):
                db.reserve_sdk_budget(claim, Decimal("1.00"))
            db.run_transport_ceiling = Decimal("1.10")
        db.reserve_sdk_budget(claim, Decimal("1.00"))
        with pytest.raises(Conflict):
            db.reserve_sdk_budget(claim, Decimal("0.01"))
        db.settle_sdk_budget(claim, Decimal(0))
        raise ProviderFailure("OFFLINE_FIXTURE_STOP_BEFORE_SDK")

    monkeypatch.setattr(official, "_transport", wire)
    monkeypatch.setattr(runner, "_sdk_runner", freeze_boundary)
    for index in range(2):
        created = _command(owner, route, body)
        assert created.status_code == 201, created.text
        assert _worker(db, engine).run_once()
        info = _view(owner, f"{route}/{created.json()['run_id']}")
        assert info["error_code"] == "OFFLINE_FIXTURE_STOP_BEFORE_SDK"
        assert len(calls) == 1 and len(freezes) == index + 1
    with _schema(db) as connection:
        attempts = connection.execute("SELECT * FROM provider_call_attempts WHERE call_kind='ocr'").fetchall()
    assert len(attempts) == 1 and attempts[0]["transport_status"] == "response_received"
    first_ocr, second_ocr = [manifest["tender_ocr"] for manifest in freezes]
    assert first_ocr["sha256"] == second_ocr["sha256"]
    row = freezes[-1]["pdf"]
    assert tender_ocr.probe_tender_pdf(row, engine.store)["cached_ocr_pages_count"] == 1


def test_platform_zero_page_budget_blocks_uncached_scan_before_dispatch(web, monkeypatch, tmp_path):
    db, engine, _, _, app = web
    engine.backend = "deepseek"
    monkeypatch.setenv("COMPANY_BID_DEEPSEEK_API_KEY", "host-fixture-secret-no-network")
    monkeypatch.setenv("COMPANY_BID_M3_MAX_OCR_PAGES", "0")
    monkeypatch.setattr(runner, "sdk_configuration", lambda: {"version": "instrumented-fixture"})
    monkeypatch.setattr(runner._harness_module("preview"), "preflight_wps", lambda: None)
    monkeypatch.setattr(official, "_transport", _forbid_network)
    monkeypatch.setattr(runner, "_sdk_runner", _forbid_network)
    _, owner = _login(app, db)
    project = _project(owner)
    pdf = tmp_path / "scan.pdf"
    _scan_pdf(pdf, native=False, scans=1)
    upload = _upload(owner, project, "tender.pdf", pdf.read_bytes()).json()
    route = f"/projects/{project}/runs"
    response = _command(owner, route, {"pipeline": "semi_finished_agent", "backend": "deepseek",
                                       "tender_input_id": upload["input_id"]})
    assert response.status_code == 201, response.text
    assert _worker(db, engine).run_once()
    assert _view(owner, f"{route}/{response.json()['run_id']}")["error_code"] == "SEMI_FINISHED_OCR_BUDGET_EXCEEDED"
    with _schema(db) as connection:
        assert connection.execute("SELECT count(*) AS n FROM provider_call_attempts").fetchone()["n"] == 0


def test_ocr_cap_lifted_and_isolated_unread_page_on_readable_main_tender_degrades(tmp_path, monkeypatch):
    from experiments.deepseek_harness import knowledge

    assert tender_ocr.MAX_PAID_PAGES >= 500
    pdf = tmp_path / "mixed-main.pdf"
    _scan_pdf(pdf, native=True, scans=1)  # page 1 native text, page 2 scan
    source = _manifest(tmp_path, pdf)

    def empty_scan(*args, purpose, identity, **kwargs):
        return _reply("", purpose)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, source, empty_scan)
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    data = executor.store.read_json(state["nodes"][0]["output_ref"])["data"]
    binding, summary = data["manifest"], data["stats"]
    assert summary["native_text_pages"] == 1
    assert summary["ocr_unread_pages"] == 1
    loaded = knowledge.Knowledge(binding["path"])
    view = json.loads(loaded._page_view(2)[0]["text"])
    assert view["text_source"] == "unread_ocr"
    monkeypatch.setenv("DSH_BID_MCP_IMAGES", "1")
    img_reply = loaded._page_view(2, view="image", rotate_cw=90)
    assert img_reply[1]["type"] == "image"
