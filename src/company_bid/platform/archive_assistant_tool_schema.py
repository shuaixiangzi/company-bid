"""The complete allowlist of arguments visible to the archive agent."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..archive_personnel import DispatchStatus, EmploymentStatus
from .archive_assistant_export import ArchiveField, GroupKey, SearchPlan
from .archive_assistant_intake import Action, FactValue, MaterialCategory, OpaqueId, ShortText
from .archive_assistant_intake_sources import MAX_PAGES, MAX_UPLOAD_FILES
from .library_m3 import MaterialStatus, SourceNote


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Search(SearchPlan):
    """Archive candidate filters with the same defaults as the HTTP search plan."""
    show_card: bool = False


class ShowResultsCard(Args):
    group_keys: list[GroupKey] = Field(default_factory=list, max_length=50)


class Detail(Args):
    group_keys: list[GroupKey] = Field(min_length=1, max_length=12)


class ReadPageText(Args):
    entity_id: str | None = Field(None, min_length=1, max_length=200)
    group_key: GroupKey | None = None
    category: MaterialCategory | None = None
    page_no: int = Field(1, ge=1, le=5000)
    offset: int = Field(0, ge=0, le=500_000)
    limit: int = Field(2000, ge=100, le=6000)


class Aggregate(Args):
    group_by: Literal[
        "year", "owner", "category", "sub_type", "discipline_tag",
        "missing_flag", "dispatch_status", "employment_status",
    ]
    category: MaterialCategory | None = None
    status: MaterialStatus | None = "active"
    year_from: int | None = Field(None, ge=1950, le=2100)
    year_to: int | None = Field(None, ge=1950, le=2100)
    amount_min: float | None = Field(None, ge=0)
    amount_max: float | None = Field(None, ge=0)
    include_resigned: bool = False
    limit: int = Field(50, ge=1, le=200)


class Audit(Args):
    category: MaterialCategory | None = None
    risks: list[Literal["contract_stamp", "invoice", "acceptance", "social_security", "labor_contract", "expiry", "dispatch"]] = Field(default_factory=list)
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


class ExportZip(Args):
    title: Title | None = None


class PersonnelStatusItem(Args):
    group_key: GroupKey
    employment_status: EmploymentStatus | None = None
    dispatch_status: DispatchStatus | None = None
    current_project: str | None = Field(None, max_length=200)
    available_after: str | None = Field(None, max_length=40)


class ProposePersonnelStatus(Args):
    items: list[PersonnelStatusItem] = Field(min_length=1, max_length=20)
    source_note: SourceNote | None = None


class ProposeGroupAction(Args):
    group_key: GroupKey
    operation: Literal["activate", "deactivate", "rename"]
    group_title: ShortText | None = None
    category: MaterialCategory | None = None
    source_note: SourceNote | None = None


class ProposeMaterialEdit(Args):
    material_id: OpaqueId
    name: ShortText | None = None
    valid_from: str | None = Field(None, max_length=32)
    valid_through: str | None = Field(None, max_length=32)
    status: MaterialStatus | None = None
    structured_facts: dict[str, FactValue | None] | None = Field(None, max_length=32)
    source_note: SourceNote | None = None


class ProposeProfileUpdate(Args):
    fields: dict[str, ShortText] = Field(min_length=1, max_length=20)
    source_note: SourceNote


# Confirmation and verification flags are deliberately absent from every model tool.
TOOLS = {
    "archive_overview": (Args, "查看公司资料数量、分类和健康摘要，以及当前工作篮。"),
    "archive_get_company_profile": (Args, "读取公司基础档案（名称、信用代码、法人、地址、开户行、联系方式等）与缺失核心字段。"),
    "archive_search": (Search, "按主题、年份、金额、专业、项目经理、证明标记与人员状态检索在用套包。默认保留待核候选、优先可拟派。仅明确查询离职档案时设 include_resigned。show_card 默认为 false（只返回检索结果供文字回复，绝不向页面推送底部资料套表卡片）；仅当用户明确要求打开/展示资料套表、勾选卡片、挑选加入工作篮或批量勾选导出 Word 时，才设 show_card=true。"),
    "archive_show_results_card": (ShowResultsCard, "在页面底部展示可供勾选、排序和预览原件的资料套表卡片。仅当用户明确要求查看资料套表、勾选卡片、加入工作篮挑选或批量勾选导出 Word 时调用；group_keys 留空时展示最近一次检索结果，传入时仅展示指定套包。"),
    "archive_get_group_detail": (Detail, "按 group_keys 核对套包每页的原件、版本、有效期、字段与核验状态。"),
    "archive_read_page_text": (ReadPageText, "只读下钻查看指定套包/主档第 page_no 页的原生 PDF 正文或已认证 OCR 原文（支持 offset/limit 翻页），用于核实合同里程、管径、质保期、条款细节。"),
    "archive_aggregate": (Aggregate, "受控只读 SQL 聚合统计（0 误差），支持按 year/owner/category/sub_type/discipline_tag/missing_flag/dispatch_status/employment_status 统计份数、总金额与缺件数。"),
    "archive_audit_gaps": (Audit, "按紧急程度列出已到期、临近到期、在建释放超期/缺项及档案未标注指定凭证（含劳动合同）的套包。"),
    "archive_manage_selection": (Selection, "设置、追加、移出、重排或清空本对话导出工作篮。"),
    "archive_propose_personnel_status": (ProposePersonnelStatus, "生成人员在职/可派/在建项目/预计释放日期的变更确认卡（支持单人或最多 20 人批量）。仅生成待确认提案，绝不直接改库；用户点击卡片确认后才生效并通知全员。"),
    "archive_propose_group_action": (ProposeGroupAction, "生成套包启用（activate）、停用（deactivate）或重命名（rename）的变更确认卡。仅生成待确认提案，需用户点击卡片确认后才生效。"),
    "archive_propose_material_edit": (ProposeMaterialEdit, "生成单份资料名称、有效期、状态或结构化字段（增量合并，传 null 可清空单键）的变更确认卡。仅生成待确认提案，需用户点击卡片确认后才生效。"),
    "archive_propose_profile_update": (ProposeProfileUpdate, "生成公司基础档案字段修改确认卡（高敏感，须提供 source_note 说明依据）。仅生成待确认提案，用户确认后生效并推送全员通知。"),
    "intake_inspect_uploads": (Uploads, "拆页与查重预检。只接受本会话的暂存原件编号，默认本次上传。"),
    "intake_run_ocr_and_draft": (Args, "对已预检原件自动识别扫描页（已识别页自动复用缓存）并生成入库核对草案，无需单独等待 OCR 费用确认。"),
    "intake_update_draft": (DraftEdit, "按用户要求调整当前草案的一组或其中一页。group_index 从 0 开始。"),
    "intake_commit_draft": (Args, "按用户对当前草案版本的显式确认入库。不能自行签发确认或人工核验。"),
    "word_inspect_template": (Reference, "解析当前对话的参考 Word 原生表、样例及列映射。"),
    "word_update_template_mapping": (Mapping, "调整目标表（索引从 0 开始）、列映射、名称及附图。"),
    "word_export_docx": (Word, "按工作篮顺序生成公司默认格式或当前参考表格的 Word 下载件。"),
    "archive_export_zip": (ExportZip, "按工作篮顺序打包所选套包的全部原件与《00_资料清单与缺件说明.txt》为 ZIP 下载件。"),
}
