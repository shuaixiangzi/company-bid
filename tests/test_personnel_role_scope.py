import pytest

from company_bid.personnel_role_scope import qualification_role_review


def _item(text, *, subject="", subjects=None, kind="qualification"):
    row = {"kind": kind, "subject": subject, "text": text}
    if subjects is not None:
        row["subjects"] = subjects
    return row


@pytest.mark.parametrize(("text", "roles"), [
    ("自2024年4月1日起至响应截止日拟派项目经理以项目经理（负责人）身份承担过相关业绩。", ["项目经理"]),
    ("拟派安全总监（HSE负责人、专职安全生产管理人员）须持有安全考核合格证书。", ["安全总监"]),
    ("投标人拟派项目经理项目实施期间不得在其他项目任职。（提供承诺函）", ["项目经理"]),
    ("供应商须配备一名技术负责人，", []),
    ("供应商须配备一名技术负责人须具备专业职称。", ["技术负责人"]),
    ("安全负责人须为本单位在职人员。", ["安全负责人"]),
    ("拟派项目经理、技术负责人分别提供本单位劳动合同，日期按正式要求核对。", ["项目经理", "技术负责人"]),
    ("拟派项目经理和安全总监（HSE负责人）均为本单位员工，"
     "劳动合同主要页或截止日前三个月社会保险证明。", ["项目经理", "安全总监"]),
])
def test_unlabelled_explicit_roles_are_review_only(text, roles):
    result = qualification_role_review(_item(text))
    if not roles:
        assert result is None
        return
    assert result.keys() == {"title", "reason", "roles"}
    assert result["roles"] == roles
    assert "缺少岗位标注" in result["reason"]
    assert "待核" in result["title"]


def test_single_recognition_does_not_remove_a_co_subject_or_choose_alternative_evidence():
    text = ("拟派项目经理、安全总监（HSE负责人、专职安全生产管理人员）均为投标人自有员\n"
            "工，投标人应在响应文件中提供有关人员的劳动合同主要页或截止日前连续三个月的社会保险证明。")
    item = _item(text, subject="项目经理", subjects=["项目经理"])
    result = qualification_role_review(item)
    assert result["roles"] == ["项目经理", "安全总监"]
    assert "现有核对记录标明项目经理" in result["reason"]
    assert "劳动合同" not in result["reason"] and "社会保险" not in result["reason"]
    assert "共同适用" in result["title"]
    assert qualification_role_review({**item, "subjects": ["项目经理", "安全总监"]}) is None


@pytest.mark.parametrize("text", [
    "项目经理（或项目负责人）须提供一份执业证书。",
    "拟派项目经理（负责人）须具有安全考核合格证书。",
])
def test_parenthesized_alias_does_not_open_a_second_position(text):
    assert qualification_role_review(_item(text, subject="项目经理")) is None
    assert qualification_role_review(_item(text))["roles"] == ["项目经理"]


@pytest.mark.parametrize(("text", "known"), [
    ("拟派安全总监（HSE负责人、专职安全生产管理人员）须具有有效证书。", "HSE负责人"),
    ("拟派安全总监（HSE负责人、专职安全生产管理人员）须具有有效证书。", "专职安全管理人员"),
    ("拟派项目经理（或项目负责人）须具有有效证书。", "项目负责人"),
    ("拟派项目技术负责人须持有职称证书。", "技术负责人"),
    ("拟派项目经理须持有职业资格证书。", "项目负责人（项目经理）"),
])
def test_explicit_aliases_and_established_title_variants_do_not_trigger_review(text, known):
    assert qualification_role_review(_item(text, subject=known)) is None


def test_clear_role_replacement_and_incomplete_multiple_roles_are_flagged():
    solo = qualification_role_review(_item("拟派项目经理须具有有效证书。", subject="技术负责人"))
    assert solo["roles"] == ["项目经理"]
    assert "现有核对记录标明技术负责人" in solo["reason"]
    group = qualification_role_review(_item(
        "项目经理、安全总监、技术负责人均须提供在职劳动合同。",
        subjects=["项目经理", "安全总监"],
    ))
    assert group["roles"] == ["项目经理", "安全总监", "技术负责人"]
    assert "现有核对记录标明项目经理、安全总监" in group["reason"]


@pytest.mark.parametrize("text", [
    "投标人须具备独立法人资格并持有企业资质证书。",
    "自2021年1月1日以来承担过相应项目经理工作经历。",
    "原项目经理汪某曾获得专业资格证书。",
    "曾任项目经理的人员提供业绩证明。现项目另行安排。",
    "证明材料须体现项目经理姓名及其在合同中的签名。",
    "投标人应提供其合同中所载项目经理赵某的工作经历。",
    "项目经理赵某姓名须在此前项目业绩证明中出现。",
    "项目经理姓名应照录原证书。",
    "项目经理部须提供本企业资质证书。",
    "项目经理为例，投标人应核验材料中的姓名。",
    "项目经理须阅读合同。投标人另提供企业资质证书。",
    "项目经理须阅读附录，企业须出示营业资格。",
    "项目经理须参照《工作经历证明范例》。",
    "项目经理或安全总监之一须持有相应证书。",
    "项目经理、技术负责人之一须提供承诺书。",
    "项目经理、技术负责人应从中任选一人持有相应证书。",
    "项目经理、或安全总监可提交相应证书。",
])
def test_company_history_references_and_alternative_roles_are_excluded(text):
    assert qualification_role_review(_item(text)) is None


def test_qualification_consumer_does_not_use_other_purposes_or_parent_text_as_the_clause():
    text = "拟派项目经理须持有考核合格证书。"
    assert qualification_role_review(_item(text, kind="staff_score")) is None
    assert qualification_role_review(_item(text, kind="qualification_note")) is None
    assert qualification_role_review({**_item("提供本单位劳动合同。"), "condition": text}) is None
