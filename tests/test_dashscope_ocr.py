"""Tests for Alibaba Cloud Bailian (DashScope) `qwen3.5-ocr` archive OCR adapter,
cache isolation, engine resolution, assistant routing, and downstream pricing redaction.
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from company_bid.platform import archive_assistant_ocr as assistant_ocr
from company_bid.platform import archive_batch_enricher as enricher
from company_bid.platform import dashscope_ocr
from company_bid.platform import protected_pricing
from company_bid.storage import LocalStore


def _make_png(path: Path) -> str:
    buf = BytesIO()
    Image.new("RGB", (320, 180), "white").save(buf, format="PNG")
    raw = buf.getvalue()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def test_resolve_ocr_engine_honors_dashscope_env_and_explicit_override(monkeypatch):
    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "dashscope")
    monkeypatch.setenv("COMPANY_BID_INTRANET_OCR_URL", "http://192.168.1.91:9000")
    assert enricher.resolve_ocr_engine("auto", backend="deepseek") == "dashscope"
    assert enricher.resolve_ocr_engine("intranet_paddle", backend="deepseek") == "intranet_paddle"
    assert enricher.resolve_ocr_engine("deepseek", backend="deepseek") == "deepseek"
    assert enricher.resolve_ocr_engine("auto", backend="offline") == "offline"
    assert enricher.resolve_ocr_engine("dashscope", backend="offline") == "dashscope"

    monkeypatch.delenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", raising=False)
    assert enricher.resolve_ocr_engine("auto", backend="deepseek") == "intranet_paddle"


def test_dashscope_ocr_cache_fence_strip_error_and_pricing_redaction(tmp_path: Path):
    fake_lib = SimpleNamespace(store=LocalStore(tmp_path / "store"), db=None)
    png_path = tmp_path / "contract_p2.png"
    img_sha = _make_png(png_path)

    # 1. Missing API key fails explicitly with zero calls
    res_nokey = dashscope_ocr.read_page_dashscope(fake_lib, png_path, img_sha, api_key="")
    assert res_nokey["ocr_status"] == "failed"
    assert res_nokey["ocr_error_code"] == "DASHSCOPE_OCR_KEY_MISSING"
    assert res_nokey["called"] == 0

    # 2. Live mock response with outer markdown fence + pricing table -> stripped cleanly & cached
    calls = {"n": 0}
    sample_md = (
        "```markdown\n"
        "买方：示例石化工程有限公司\n"
        "卖方：青岛雅合科技发展有限公司\n\n"
        "| 序号 | 物资名称 | 数量 | 含税单价（元） | 含税总价（元） |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        "| 1 | 电压开关型电涌保护器 | 4 | 4200 | 16800 |\n"
        "| 合计 | | | | 16800 |\n"
        "```"
    )

    def _ok_transport(endpoint, key, payload_bytes, timeout):
        calls["n"] += 1
        assert endpoint == dashscope_ocr.DASHSCOPE_OCR_ENDPOINT
        assert key == "sk-test-dashscope"
        body = json.loads(payload_bytes.decode("utf-8"))
        assert body["model"] == "qwen3.5-ocr"
        resp = {
            "model": "qwen3.5-ocr",
            "choices": [{"message": {"content": sample_md}}],
            "usage": {"prompt_tokens": 2000, "completion_tokens": 500, "total_tokens": 2500},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    r1 = dashscope_ocr.read_page_dashscope(
        fake_lib, png_path, img_sha, api_key="sk-test-dashscope", transport=_ok_transport
    )
    assert r1["ocr_status"] == "recognized"
    assert r1["called"] == 1
    assert calls["n"] == 1
    assert not r1["text"].startswith("```")
    assert "买方：示例石化工程有限公司" in r1["text"]
    assert r1["estimated_cny"] > 0

    # Downstream itemized pricing extractor & redactor seamlessly parses DashScope output
    red, items, cnt, _ = protected_pricing.redact_itemized_pricing_text(r1["text"])
    assert cnt == 1
    assert len(items) == 1
    assert items[0]["unit_price"] == 4200.0
    assert items[0]["line_total"] == 16800.0
    assert "4200" not in red
    assert "16800" in red  # grand total row preserved!

    # 3. Second call hits SHA-256 disk cache with 0 external requests
    def _must_not_call(*_a, **_kw):
        raise AssertionError("Should hit cache without transport call")

    r2 = dashscope_ocr.read_page_dashscope(
        fake_lib, png_path, img_sha, api_key="sk-test-dashscope", transport=_must_not_call
    )
    assert r2["ocr_status"] == "cached"
    assert r2["called"] == 0
    assert r2["text"] == r1["text"]


def test_archive_assistant_ocr_routes_to_dashscope_when_enabled(tmp_path: Path, monkeypatch):
    fake_lib = SimpleNamespace(store=LocalStore(tmp_path / "store"), db=None)
    png_path = tmp_path / "cert.png"
    img_sha = _make_png(png_path)

    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "dashscope")
    called = {"n": 0}

    def _fake_read(lib, p, sha):
        called["n"] += 1
        return {"text": "高级工程师职称证书 姓名：张工", "ocr_status": "recognized", "ocr_error_code": None, "called": 1}

    monkeypatch.setattr(dashscope_ocr, "read_page_dashscope", _fake_read)
    res = assistant_ocr.read_page(fake_lib, png_path, img_sha, "deepseek")
    assert called["n"] == 1
    assert res["ocr_status"] == "recognized"
    assert "张工" in res["text"]


def test_archive_assistant_ocr_routes_to_intranet_paddle_when_enabled(tmp_path: Path, monkeypatch):
    from company_bid.platform import intranet_paddle_ocr

    fake_lib = SimpleNamespace(store=LocalStore(tmp_path / "store"), db=None)
    png_path = tmp_path / "cert_lan.png"
    img_sha = _make_png(png_path)

    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "deepseek")
    monkeypatch.setenv("COMPANY_BID_ARCHIVE_OCR_ENGINE", "intranet_paddle")
    monkeypatch.setenv("COMPANY_BID_INTRANET_OCR_URL", "http://192.168.1.91:9000")

    monkeypatch.setattr(
        intranet_paddle_ocr,
        "check_intranet_ocr_health",
        lambda *_a, **_kw: {"configured": True, "ok": True, "engine": "pp_structure_v3"},
    )
    called = {"n": 0, "engine": None}

    def _fake_lan_read(lib, p, sha, *, server_engine=None, **_kw):
        called["n"] += 1
        called["engine"] = server_engine
        return {"text": "内网识别：注册安全工程师 李工", "ocr_status": "recognized", "ocr_error_code": None, "called": 1}

    monkeypatch.setattr(intranet_paddle_ocr, "read_page_intranet", _fake_lan_read)
    res = assistant_ocr.read_page(fake_lib, png_path, img_sha, "deepseek")
    assert called == {"n": 1, "engine": "pp_structure_v3"}
    assert res["ocr_status"] == "recognized"
    assert "李工" in res["text"]
