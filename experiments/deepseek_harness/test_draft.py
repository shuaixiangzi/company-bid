import json
import sys
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

sys.path.insert(0,str(Path(__file__).resolve().parent))
import draft


def write(doc,key,blocks,order=1,**extra):
    result=draft.call("draft_write",dict(doc=doc,key=key,order=order,blocks=blocks,**extra))
    return json.loads(result[0]["text"])

@pytest.fixture
def isolated_review(tmp_path, monkeypatch):
    manifest = tmp_path / "sources.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    monkeypatch.setenv("DSH_BID_OUTPUT", str(tmp_path))
    monkeypatch.setattr(draft, "_review_release", lambda *args: {"passed": True, "findings": []})
    return manifest

def test_recover_editable_package_without_overwriting_or_dangling_refs(tmp_path,isolated_review):
    text=[{"type":"p","text":"每项参考 [[page:source_a]]"}]
    assert write("bid","index",text)["revision"]==1
    assert write("bid","index",text)["revision"]==1
    with pytest.raises(ValueError,match="expected_revision"):
        write("bid","index",[{"type":"p","text":"其他"}])
    for role in ("issues","appendix"):
        write(role,"part",[{"type":"p","text":"原件待核"}])
    with pytest.raises(ValueError,match="缺书签"):
        draft.call("draft_publish",{"project_title":"测试项目"})
    write("bid","source_a",[{"type":"heading","text":"来源"},
          {"type":"table","rows":[["项目","数量"],["待核",""]]}],2)
    first=json.loads(draft.call("draft_publish",{"project_title":"测试项目"})[0]["text"])
    assert len(first["files"])==3
    saved=Document(tmp_path/"releases"/first["version"]/"投标文件.docx")
    assert len(saved.tables)==1 and saved.tables[0].cell(1,0).text=="待核"
    assert any("PAGEREF source_a" in value for value in saved.element.xpath("//w:instrText/text()"))
    assert "source_a" in [b.get(qn("w:name")) for b in saved.element.xpath("//w:bookmarkStart")]
    write("bid","index",[{"type":"p","text":"已修订"}],expected_revision=1)
    second=json.loads(draft.call("draft_publish",{"project_title":"测试项目"})[0]["text"])
    assert second["version"]!=first["version"]
    assert (tmp_path/"releases"/first["version"]/"receipt.json").is_file()


def test_review_rejection_replay_and_evidence_binding(tmp_path, isolated_review, monkeypatch):
    for role in draft.NAMES:
        write(role, "body", [{"type":"p", "text":"已有证明材料"}])
    publish = lambda: json.loads(draft.call("draft_publish", {"project_title":"项目"})[0]["text"])
    accepted = publish()
    denied = {"passed": False, "findings": [{"doc":"bid", "key":"body", "location":"p1",
                                             "issue":"签署页缺失", "action":"保留待核"}]}
    with monkeypatch.context() as context:
        context.setattr(draft, "_review_release", lambda *args: denied)
        # An existing Word receipt cannot override a blocked current verdict.
        with pytest.raises(ValueError, match="签署页缺失"):
            publish()
        blocked_id = next(p.stem for p in (tmp_path/"claim-receipts").glob("*.json")
                          if not json.loads(p.read_bytes())["review"]["passed"])
        detail = draft.call("draft_review_findings", {"review_id": blocked_id})
        assert json.loads(detail[0]["text"])["findings"] == denied["findings"]
        assert len(list((tmp_path/"releases").glob("*/receipt.json"))) == 1
    isolated_review.write_text('{"version": 2}', encoding="utf-8")
    second = publish()
    assert accepted["version"] != second["version"]
    assert accepted["claim_review_id"] != second["claim_review_id"]


def test_changed_draft_during_review_cannot_publish(tmp_path, isolated_review, monkeypatch):
    for role in draft.NAMES:
        write(role, "body", [{"type":"p", "text":"待核"}])
    def concurrent_edit(*args):
        write("issues", "body", [{"type":"p", "text":"补充原件"}], expected_revision=1)
        return {"passed": True, "findings": []}
    monkeypatch.setattr(draft, "_review_release", concurrent_edit)
    with pytest.raises(ValueError, match="草稿或来源已改变"):
        draft.call("draft_publish", {"project_title":"项目"})
    assert not list((tmp_path/"releases").glob("*/receipt.json"))


def test_targeted_edits_are_atomic_and_reject_stale_revisions(isolated_review):
    write("bid", "summary", [{"type":"p","text":"采购时限待核"},
                             {"type":"table","rows":[["岗位","状态"],["经理","待核"]]}])
    args = {"doc":"bid", "key":"summary", "expected_revision":1}
    paragraph = {"block":1,"before":"采购时限","after":"供货时限"}
    cell = {"block":2,"row":2,"column":2,"before":"待核","after":"待公司任命"}
    with pytest.raises(ValueError, match="唯一匹配"):
        draft.call("draft_edit", {**args, "edits":[paragraph, {**cell, "before":"未出现"}]})
    result = draft.call("draft_edit", {**args, "edits":[paragraph, cell]})
    assert json.loads(result[0]["text"])["revision"] == 2
    with pytest.raises(ValueError, match="版本已变化"):
        draft.call("draft_edit", {**args, "edits":[paragraph]})
