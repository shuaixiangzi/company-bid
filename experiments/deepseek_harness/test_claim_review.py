import hashlib
import json

import pytest

from experiments.deepseek_harness import claim_review as review
from experiments.deepseek_harness.test_knowledge import corpus


def bind(path, content):
    raw = json.dumps(content, ensure_ascii=False).encode()
    path.write_bytes(raw)
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def draft(content="留待经办核对"):
    return {
        "bid": [("cover", [{"type": "title", "text": "响应文件"},
                           {"type": "p", "text": content}])],
        "issues": [("materials", [{"type": "group", "group_id": "G001", "caption": "资料索引"}])],
        "appendix": [("guide", [{"type": "p", "text": "办理说明"}])],
    }


def decision(claim, *, kind=None, verdict="verified", citations=(), deadline="none"):
    return {
        "id": claim["id"], "kind": kind or claim["kind"], "verdict": verdict,
        "issue": "核验结果", "action": "", "deadline_resolution": deadline,
        "conditions": [{"name": "适用条件", "status": "supported", "citations": list(citations)}],
    }


def citation(ref, quote, **additional):
    return {"ref": ref, "quote": quote, **additional}


def claim(kind, quote, *, refs=(), images=(), groups=(), facts=()):
    return {
        "kind": kind, "draft_quote": quote, "tender_refs": list(refs), "evidence_ids": list(images),
        "group_ids": list(groups), "fact_refs": list(facts),
    }


def install_fake(monkeypatch, tmp, screen, verify):
    credential = tmp / "credential"
    credential.write_text("credential_for_offline_testing_only", "ascii")
    monkeypatch.setenv("DSH_BID_REVIEW_CREDENTIAL_FILE", str(credential))
    calls = []

    def post(raw, key):
        assert key not in raw.decode()
        request = json.loads(raw)
        assert request["model"] == "deepseek-flash"
        content = request["messages"][1]["content"]
        data = json.loads(content[0]["text"])
        calls.append(data)
        if "units" in data:
            result = {"units": [{"id": item["id"], "claims": screen(item)} for item in data["units"]]}
        else:
            result = {"claims": [verify(item, data, content) for item in data["claims"]]}
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": 50, "prompt_cache_hit_tokens": 20,
                      "prompt_cache_miss_tokens": 30, "completion_tokens": 10},
        }).encode(), "recorded-request"
    monkeypatch.setattr(review, "_post", post)
    return calls


def test_source_table_caption_header_and_issued_form_are_reviewed(corpus, monkeypatch):
    tmp, manifest = corpus
    documents = draft()
    documents["bid"][0][1].extend([
        {"type": "table", "rows": [["规则", "自评"], ["最高3分", "确定计得3分"]]},
        {"type": "source_table", "page": 1, "table": 1, "fills": [[1, 1, "正式任命甲某"]]},
        {"type": "issued_form", "source_id": "D1", "caption": "我方承诺按时到货"},
    ])
    title = "本公司满足资格"

    def screen(item):
        value = item["text"]
        if item["location"] == "project_title":
            return [claim("qualification", title)]
        if isinstance(value, list) and "确定计得3分" in value:
            return [claim("score", "确定计得3分")]
        if isinstance(value, list) and "正式任命甲某" in value:
            assert item["edited_columns"] == [2]
            return [claim("appointment", "正式任命甲某")]
        if value == "我方承诺按时到货":
            return [claim("delivery", value)]
        return []

    calls = install_fake(monkeypatch, tmp, screen, lambda item, data, content: decision(
        item, citations=[citation("P1", "Contract Conditions")]))
    result = review.review_release(tmp / "manifest.json", documents, tmp / "output", title)
    assert not result["passed"]
    assert len(result["findings"]) == 6
    assert result["coverage"]["screened"] == result["coverage"]["units"]
    assert result["costs"]["new_requests"] == 2
    assert result["costs"]["new_known_estimated_usd_peak_upper"] == "0.00004224"
    units = calls[0]["units"]
    assert any(item.get("tender_ref") == "D1:B1" for item in units)
    assert any(item.get("attached") == "G001" for item in units)


def test_rules_and_real_qualification_can_pass_and_only_changed_unit_is_repurchased(corpus, monkeypatch):
    tmp, manifest = corpus
    facts = [{"status": "verified_company_original", "fact_id": "LICENSE", "source_refs": ["S1"],
              "label": "营业执照标识", "value": "Example Engineering Ltd", "evidence_id": "E001",
              "source_sha256": manifest["evidence"][0]["sha256"]},
             {"status": "verified_company_profile", "fact_id": "UNRELATED", "source_refs": ["S9"],
              "label": "账户信息", "value": "ignored confidential value"}]
    manifest["facts"] = bind(tmp / "real-facts.json", facts)
    path = tmp / "frozen.json"
    bind(path, manifest)
    documents = draft("Example Engineering Ltd")

    def screen(item):
        if item["text"] == "Example Engineering Ltd":
            return [claim("qualification", item["text"], refs=["P1"], groups=["G001"], facts=["F:LICENSE"])]
        if item["text"] == "最高3分，得分待核":
            return [claim("rule", "最高3分", refs=["P1"])]
        return []

    def verify(item, data, content):
        assert "F:UNRELATED" not in data["sources"]
        if item["kind"] == "qualification":
            assert item["allowed_image_refs"] == ["I:E001"]
            assert content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            return decision(item, citations=[
                citation("P1", "Contract Conditions"),
                citation("F:LICENSE", "Example Engineering Ltd"),
                citation("I:E001", "Example Engineering Ltd", region="top"),
            ])
        return decision(item, citations=[citation("P1", "Contract Conditions")])

    calls = install_fake(monkeypatch, tmp, screen, verify)
    result = review.review_release(path, documents, tmp / "output", "示例工程")
    assert result["passed"]
    assert result["evidence"][0]["citations"][2]["sha256"] == manifest["evidence"][0]["sha256"]
    assert len(calls) == 2
    documents["appendix"][0][1][0]["text"] = "最高3分，得分待核"
    result = review.review_release(path, documents, tmp / "output", "示例工程")
    assert result["passed"]
    assert len(calls) == 4
    assert len(calls[2]["units"]) == 1
    assert result["costs"]["reused_item_decisions"] > 1
    assert {item["kind"] for item in result["evidence"]} == {"rule", "qualification"}
    result = review.review_release(path, documents, tmp / "output", "示例工程")
    assert result["passed"] and result["costs"]["new_requests"] == 0


@pytest.mark.parametrize("failure", ["missing", "bad_response", "invalid_citation", "conflicting_deadline"])
def test_unusable_review_cannot_publish(corpus, monkeypatch, failure):
    tmp, _ = corpus
    documents = draft("实际截止为2026年12月31日")
    if failure == "missing":
        monkeypatch.delenv("DSH_BID_REVIEW_CREDENTIAL_FILE", raising=False)
        monkeypatch.delenv("DSH_BID_OCR_CREDENTIAL_FILE", raising=False)
        monkeypatch.setattr(review, "_post", lambda *args: pytest.fail("Missing auth must not call"))
    else:
        install_fake(monkeypatch, tmp,
                     lambda item: [claim("deadline", item["text"], refs=["P1"])] if item["text"].startswith("实际截止") else [],
                     lambda item, data, content: decision(
                         item, citations=[citation("P1", "invented quote" if failure == "invalid_citation" else "Contract Conditions")],
                         deadline="conflict" if failure == "conflicting_deadline" else "unique"))
    if failure == "bad_response":
        monkeypatch.setattr(review, "_post", lambda *args: (b"invalid response", "recorded-error"))
    result = review.review_release(tmp / "manifest.json", documents, tmp / "output", "示例工程")
    assert not result["passed"]
    assert result["findings"]
    if failure in {"invalid_citation", "conflicting_deadline"}:
        assert result["findings"][0]["location"] == "block:2"


def test_sparse_screen_recovers_prior_partial_without_repurchase(corpus, monkeypatch):
    tmp, _ = corpus
    output = tmp / "output"
    secret = tmp / "credential"
    secret.write_text("long_recorded_only_credential", "ascii")
    monkeypatch.setenv("DSH_BID_REVIEW_CREDENTIAL_FILE", str(secret))
    called = []

    def post(body, key):
        content = json.loads(body)["messages"][1]["content"][0]["text"]
        payload = json.loads(content)
        called.append(payload)
        if "id_aliases" not in payload:
            first = payload["units"][0]["id"]
            assert len(payload["units"]) > 1
            result = {"units": [{"id": first, "claims": []}, {"id": "unknown-id", "claims": []}]}
        else:
            assert len(payload["units"]) < len(called[0]["units"])
            result = {"units": [], "no_claim_ids": list(payload["id_aliases"])}
        return json.dumps({"choices": [{"finish_reason": "stop",
                                       "message": {"content": json.dumps(result)}}]}).encode(), "offline"

    monkeypatch.setattr(review, "_post", post)
    result = review.review_release(tmp / "manifest.json", draft(), output, "示例工程")
    assert result["passed"]
    assert len(called) == 2
    assert result["coverage"]["units"] == result["coverage"]["screened"]
    first_call = result["costs"]["requests"][0]["id"]
    first_receipt = output / "claim-review" / "calls" / first_call / "receipt.json"
    old = json.loads(first_receipt.read_bytes())
    old.update(status="failed", error="ReviewError")
    first_receipt.write_text(json.dumps(old), "utf-8")
    for memo in (output / "claim-review" / "items" / "screen").glob("*.json"):
        memo.unlink()
    result = review.review_release(tmp / "manifest.json", draft(), output, "示例工程")
    assert result["passed"]
    assert len(called) == 2
    assert result["costs"]["reused_requests"] == 2


def test_still_missing_after_bounded_retry_is_located(corpus, monkeypatch):
    tmp, _ = corpus
    secret = tmp / "credential"
    secret.write_text("long_recorded_only_credential", "ascii")
    monkeypatch.setenv("DSH_BID_REVIEW_CREDENTIAL_FILE", str(secret))
    calls = []
    content = json.dumps({"units": []})
    raw = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode()

    def post(body, key):
        calls.append(body)
        return raw, "offline"

    monkeypatch.setattr(review, "_post", post)
    result = review.review_release(tmp / "manifest.json", draft(), tmp / "output", "示例工程")
    assert not result["passed"]
    assert len(calls) == 2
    assert result["coverage"]["screened"] == 0
    assert any(item["doc"] == "issues" and item["location"] == "block:1:caption" for item in result["findings"])


def test_score_needs_distinct_contracts_and_rule_base():
    unit = {"doc": "bid", "key": "scoring", "location": "block:1:row:2",
            "section_heading": "业绩自评", "text": ["企业业绩", "预计4分"]}
    actual = {"id": "U1.1", "kind": "score", "unit": unit, "draft_quote": "预计4分"}
    source = "先满足资格基础的一项业绩。每多一项得2分，最高6分。"
    originals = {"P1": {"text": source, "page": 1, "sha256": "pdf"}}
    images = {f"I:E{i}": {"group_id": f"G{i}", "sha256": f"original-{i}"} for i in range(1, 4)}
    citations = [citation("P1", source), *[
        citation(f"I:E{i}", f"合同编号 A-{i}", region="first page") for i in range(1, 4)]]
    result = decision(actual, citations=citations)
    result["score_proof"] = {"method": "per_contract", "stated": "4", "base_count": 1,
                             "per_item": "2", "cap": "6", "groups": [
                                 {"id": f"G{i}", "contract_identity": f"A-{i}"} for i in range(1, 4)]}
    blocked, accepted = review._verify({"claims": [result]}, {actual["id"]: actual}, originals, images)
    assert not blocked and accepted[0]["score_proof"]["calculated"] == "4"
    result["score_proof"]["base_count"] = 0
    blocked, accepted = review._verify({"claims": [result]}, {actual["id"]: actual}, originals, images)
    assert blocked and not accepted
    result["score_proof"]["base_count"] = 1
    images["I:E3"]["sha256"] = images["I:E2"]["sha256"]
    blocked, accepted = review._verify({"claims": [result]}, {actual["id"]: actual}, originals, images)
    assert blocked and not accepted


def test_deadline_commitment_can_be_supported_by_bound_explicit_authorization():
    unit = {"doc": "bid", "key": "term", "location": "block:1",
            "section_heading": "交货时间", "text": "承诺在收到通知后10日内完成"}
    actual = {"id": "U1.1", "kind": "delivery", "unit": unit, "draft_quote": unit["text"]}
    original = "交货期最长为收到通知后10日"
    approved = "经办明确确认按收到通知后10日承诺"
    records = {"P1": {"text": "交货期最长为收到通知后\n10日", "_native_variant": original, "page": 1, "sha256": "pdf"},
               "A:A1": {"text": approved, "sha256": "authorization"}}
    result = decision(actual, citations=[citation("P1", original), citation("A:A1", approved)])
    findings, evidence = review._verify({"claims": [result]}, {actual["id"]: actual}, records, {})
    assert not findings and evidence[0]["citations"][1]["ref"] == "A:A1"


def test_truncated_completion_uses_short_triage_and_cannot_approve_unclassified_claim(corpus, monkeypatch):
    tmp, _ = corpus
    secret = tmp / "credential"
    secret.write_text("long_recorded_only_credential", "ascii")
    monkeypatch.setenv("DSH_BID_REVIEW_CREDENTIAL_FILE", str(secret))
    calls = []

    def post(body, key):
        request = json.loads(body)
        payload = json.loads(request["messages"][1]["content"][0]["text"])
        calls.append(payload)
        finish = "stop"
        if "claims" in payload:
            item, = payload["claims"]
            assert item["unclassified"]
            result = {"claims": [decision(item, kind="deadline", deadline="unique",
                                          citations=[citation("P1", "Contract Conditions")])]}
        elif request["thinking"]["type"] == "disabled":
            assert request["max_tokens"] == 2000
            result = {"units": [{"id": item["id"], "verdict": "review" if item["text"] == "指定完工时点" else "clear"}
                                for item in payload["units"]]}
        elif "id_aliases" in payload:
            finish, result = "length", {}
        else:
            first = payload["units"][0]
            result = {"units": [{"id": first["id"], "claims": []}]}
        return json.dumps({"choices": [{"finish_reason": finish, "message": {"content": json.dumps(result)}}]}).encode(), "offline"

    monkeypatch.setattr(review, "_post", post)
    result = review.review_release(tmp / "manifest.json", draft("指定完工时点"), tmp / "output", "示例工程")
    assert not result["passed"]
    assert result["findings"][0]["location"] == "block:2"
    assert len(calls) == 4
    assert result["coverage"]["screened"] == result["coverage"]["units"]
    assert [row["status"] for row in result["costs"]["requests"]] == ["partial", "failed", "validated", "validated"]


def test_mismatched_rule_quote_rechecks_only_rule_and_can_clear_pure_restatement(corpus, monkeypatch):
    tmp, _ = corpus
    docs = draft("只转述最高3分，实际分数待核")
    docs["appendix"][0][1][0]["text"] = "实际截止时间2026年11月2日"

    def screen(item):
        text = item["text"]
        if text.startswith("只转述"):
            return [claim("rule", "只转述最高3分", refs=["P1"])]
        if text.startswith("实际截止"):
            return [claim("deadline", text, refs=["P1"])]
        return []

    def verify(item, data, content):
        if "id_aliases" in data:
            assert len(data["claims"]) == 1 and item["kind"] == "rule"
            return decision(item, verdict="not_claim")
        if item["kind"] == "rule":
            return decision(item, citations=[citation("P1", "mismatched quote")])
        return decision(item, deadline="unique", citations=[citation("P1", "Contract Conditions")])

    calls = install_fake(monkeypatch, tmp, screen, verify)
    report = review.review_release(tmp / "manifest.json", docs, tmp / "output", "示例工程")
    assert report["passed"] and len(calls) == 3
    assert {entry["verdict"] for entry in report["evidence"]} == {"verified", "not_claim"}
    report = review.review_release(tmp / "manifest.json", docs, tmp / "output", "示例工程")
    assert report["passed"] and len(calls) == 3


@pytest.mark.parametrize("mode", ["match", "different", "similar", "unverified", "unbound_profile",
                                  "issuer_field", "ambiguous_image", "missing_procurement"])
def test_saved_certificate_holder_needs_exact_unique_trusted_proof(corpus, monkeypatch, mode):
    tmp, manifest = corpus
    approved = "北城工程技术有限公司"
    quote = {
        "different": "南城设备供应有限公司",
        "similar": "北城工程技术有限公司分公司",
    }.get(mode, approved)
    fixed = {"status": "verified_company_profile", "fact_id": "profile-company_name", "source_refs": ["S-PROFILE"],
             "label": "公司名称", "value": approved, "profile_sha256": "a" * 64}
    if mode == "unverified":
        fixed["status"] = "pending_review"
    if mode == "unbound_profile":
        fixed.pop("profile_sha256")
    manifest["evidence"][0]["category"] = "qualification_certificate"
    manifest["facts"] = bind(tmp / "company-facts.json", [fixed])
    m = tmp / "frozen.json"
    bind(m, manifest)
    documents = draft("具备对应等级证书")
    documents["appendix"][0][1][0]["text"] = "登记档案对照说明"

    def screen(item):
        if item["text"] == "具备对应等级证书":
            return [claim("qualification", item["text"], refs=["P1"], images=["E001"])]
        if item["text"] == "登记档案对照说明":
            selected = [] if mode == "unverified" else [review.FIXED_COMPANY_NAME]
            return [claim("rule", item["text"], refs=["P1"], facts=selected)]
        return []

    def verify(item, data, content):
        if item["kind"] == "rule":
            return decision(item, verdict="not_claim")
        assert review.FIXED_COMPANY_NAME not in item["allowed_text_refs"]
        assert (review.FIXED_COMPANY_NAME in data["sources"]) == (mode != "unverified")
        region = "发证单位名称" if mode == "issuer_field" else "证书上部单位名称行"
        owner = [citation(review.FIXED_COMPANY_NAME, approved), citation("I:E001", quote, region=region)]
        if mode == "ambiguous_image":
            owner.append(citation("I:E001", "可能是同名公司", region=region))
        row = decision(item, citations=[citation("P1", "Contract Conditions" if mode != "missing_procurement"
                                                 else "imaginary requirement")])
        row["conditions"].append({"name": "证书主体与响应人名称一致", "status": "supported", "citations": owner})
        return row

    calls = install_fake(monkeypatch, tmp, screen, verify)
    output = tmp / "output"
    root = output / "claim-review"
    root.mkdir(parents=True)
    old_receipt = root / "previous.json"
    old_receipt.write_text("previous decision retained", "utf-8")
    result = review.review_release(m, documents, output, "示例工程")
    assert result["passed"] == (mode == "match")
    assert old_receipt.read_text("utf-8") == "previous decision retained"
    assert len(calls) == 2
    if mode == "match":
        proof = [citation["offline_holder_check"] for row in result["evidence"] if row["kind"] == "qualification"
                 for citation in row["citations"] if citation["ref"] == review.FIXED_COMPANY_NAME]
        assert len(proof) == 1
        wire_id = result["costs"]["requests"][1]["id"]
        assert proof[0]["call_id"] == wire_id and proof[0]["image_ref"] == "I:E001"
        assert proof[0]["image_sha256"] == manifest["evidence"][0]["sha256"]

    cached = review.review_release(m, documents, output, "示例工程")
    assert cached["passed"] == result["passed"] and cached["evidence"] == result["evidence"]
    assert len(calls) == 2 and cached["costs"]["new_requests"] == 0
