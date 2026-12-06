"""The complete allowlist of arguments visible to the archive agent."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .archive_assistant_export import ArchiveField, GroupKey, SearchPlan
from .archive_assistant_intake import Action, FactValue, MaterialCategory, OpaqueId, ShortText
from .archive_assistant_intake_sources import MAX_PAGES, MAX_UPLOAD_FILES


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Search(SearchPlan):
    """Archive candidate filters with the same defaults as the HTTP search plan."""
    show_card: bool = False


class ShowResultsCard(Args):
    group_keys: list[GroupKey] = Field(default_factory=list, max_length=50)


class Detail(Args):
    group_keys: list[GroupKey] = Field(min_length=1, max_length=12)


class Audit(Args):
    category: MaterialCategory | None = None
    risks: list[Literal["contract_stamp", "invoice", "acceptance", "social_security", "expiry"]] = Field(default_factory=list)
    within_days: int = Field(90, ge=0, le=730)
    limit: int = Field(20, ge=1, le=50)


class Selection(Args):
    operation: Literal["set", "add", "remove", "reorder", "clear"]
    group_keys: list[GroupKey] = Field(default_factory=list, max_length=50)


class Uploads(Args):
    attachment_ids: list[OpaqueId] = Field(default_factory=list, max_length=MAX_UPLOAD_FILES)


class DraftPage(Args):
    name: ShortText | None = None
    page_role: str | None = Field(None, max_length=200)
    include: bool | None = None
    structured_facts: dict[str, FactValue] | None = Field(None, max_length=20)
    valid_from: str | None = None
    valid_through: str | None = None


class DraftEdit(Args):
    group_index: int = Field(0, ge=0, lt=MAX_PAGES)
    group_title: ShortText | None = None
    category: MaterialCategory | None = None
    action: Action | None = None
    target_group_key: GroupKey | None = None
    deactivate_material_ids: list[OpaqueId] | None = None
    page_id: OpaqueId | None = None
    page: DraftPage | None = None


class Reference(Args):
    attachment_id: OpaqueId | None = None


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180, pattern=r"^[^\x00-\x1f\x7f]+$")]
AttachmentMode = Literal["none", "key_pages", "all_pages"]


class Mapping(Args):
    table_index: int | None = Field(None, ge=0)
    fields: list[ArchiveField] | None = None
    title: Title | None = None
    attachment_mode: AttachmentMode | None = None
    include_gap_note: bool | None = None


class Word(Args):
    mode: Literal["default", "template"] = "default"
    title: Title | None = None
    attachment_mode: AttachmentMode | None = None
    include_gap_note: bool | None = None


# Confirmation and verification flags are deliberately absent from every model tool.
TOOLS = {
    "archive_overview": (Args, "查看公司资料数量、分类和健康摘要，以及当前工作篮。"),
    "archive_search": (Search, "按主题、年份、金额、证明标记与人员状态检索在用套包。默认保留待核候选、优先可拟派。仅明确查询离职档案时设 include_resigned。show_card 默认为 false（只返回检索结果供文字回复，绝不向页面推送底部资料套表卡片）；仅当用户明确要求打开/展示资料套表、勾选卡片、挑选加入工作篮或批量勾选导出 Word 时，才设 show_card=true。"),
    "archive_show_results_card": (ShowResultsCard, "在页面底部展示可供勾选、排序和预览原件的资料套表卡片。仅当用户明确要求查看资料套表、勾选卡片、加入工作篮挑选或批量勾选导出 Word 时调用；group_keys 留空时展示最近一次检索结果，传入时仅展示指定套包。"),
    "archive_get_group_detail": (Detail, "按 group_keys 核对套包每页的原件、版本、有效期、字段与核验状态。"),
    "archive_audit_gaps": (Audit, "按紧急程度列出已到期、临近到期及档案未标注指定凭证的套包。"),
    "archive_manage_selection": (Selection, "设置、追加、移出、重排或清空本对话导出工作篮。"),
    "intake_inspect_uploads": (Uploads, "免费拆页、查重与 OCR 报价。只接受本会话的暂存原件编号，默认本次上传。"),
    "intake_run_ocr_and_draft": (Args, "依据已预检原件生成核对草案。扫描页付费前必须获得宿主记录的用户确认。"),
    "intake_update_draft": (DraftEdit, "按用户要求调整当前草案的一组或其中一页。group_index 从 0 开始。"),
    "intake_commit_draft": (Args, "按用户对当前草案版本的显式确认入库。不能自行签发确认或人工核验。"),
    "word_inspect_template": (Reference, "解析当前对话的参考 Word 原生表、样例及列映射。"),
    "word_update_template_mapping": (Mapping, "调整目标表（索引从 0 开始）、列映射、名称及附图。"),
    "word_export_docx": (Word, "按工作篮顺序生成公司默认格式或当前参考表格的 Word 下载件。"),
}
