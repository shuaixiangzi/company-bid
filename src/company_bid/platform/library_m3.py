"""Versioned single-company library and project-private source registry."""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from uuid import uuid4
from zipfile import ZipFile

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pypdf import PdfReader

from ..archive_fact_verifier import as_optional_bool
from ..archive_personnel import (DispatchStatus, EmploymentStatus, PERSONNEL_FIELDS,
                                 clean_personnel_field, personnel_fields)
from ..embeddings import get_embedding_backend
from ..intake import IntakeManifest
from ..reading import READER_VERSION
from ..storage import ArtifactIntegrityError, LocalStore, _sync_directory, digest
from .db import Conflict, Database, NotFound
from .notifications import dispatch_webhook_async, record_team_notification
from .pdf_embedded import embedded_files
from .tender_embedded_intake import ORIGINS_KEY, TenderEmbeddedOrigin, child_source_id
from .uploads import (CHUNK_BYTES, FILE_TYPES, MAIN_TENDER_FORMATS, OTHER_FORMATS, TENDER_FORMATS, IncomingFile, LibraryProblem,
                      detect_type, upload_limit)


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200,
                                             pattern=r"^[^\x00-\x1f\x7f]+$")]
GroupKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80,
                                          pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]
SourceNote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600,
                                              pattern=r"^[^\x00-\x1f\x7f]+$")]
MaterialCategory = Literal["business_license", "qualification_certificate", "personnel_social_security",
                           "performance_contract", "financial_audit", "technical_reference", "other"]
MaterialStatus = Literal["active", "inactive", "pending_review"]
PROFILE_LABELS = {
    "company_name": "公司名称",
    "unified_social_credit_code": "统一社会信用代码",
    "legal_representative": "法定代表人",
    "registered_address": "注册地址",
    "established_date": "成立日期",
    "registered_capital": "注册资本",
    "enterprise_scale": "企业规模",
    "taxpayer_status": "纳税人资格",
    "contact_name": "联系人",
    "contact_phone": "联系电话",
    "contact_email": "电子邮箱",
    "company_fax": "传真号码",
    "company_website": "公司网址",
    "bank_name": "开户银行",
    "bank_account": "银行账号",
    "bank_address": "开户银行地址",
    "bank_routing_number": "银行联行行号",
    "postal_code": "邮政编码",
}
CORE_PROFILE_KEYS = (
    "company_name", "unified_social_credit_code", "legal_representative",
    "registered_address", "contact_name", "contact_phone", "bank_name", "bank_account",
)
STRUCTURED_FACT_LABELS = {
    "contract_code": "合同编号",
    "client_name": "业主/采购单位",
    "client_contact_name": "发包人联系人",
    "client_contact_phone": "发包人联系电话",
    "contract_amount_wan": "合同金额（万元）",
    "signed_year": "签订年份",
    "service_start_date": "实际服务起始",
    "service_end_date": "实际服务结束",
    "project_manager_name": "项目经理姓名",
    "service_scope": "服务范围/专业",
    "project_overview": "工程概况说明",
    "has_contract_stamp": "含合同签章",
    "has_invoice": "含发票",
    "has_award_notice": "含中标通知书",
    "has_acceptance": "含验收报告",
    "person_name": "人员姓名",
    "gender": "性别",
    "birth_month": "出生年月",
    "phone": "联系电话",
    "work_start_year": "参加工作年份",
    "education": "学历",
    "graduation_year": "毕业年份",
    "graduation_school": "毕业学校",
    "graduation_major": "所学专业",
    "role_title": "岗位/专业角色",
    "title_level": "职称等级",
    "title_major": "职称专业",
    "title_cert_no": "职称证编号",
    "registered_cert_name": "执业资格名称",
    "registered_major": "注册/建造师专业",
    "registered_cert_no": "注册执业证编号",
    "safety_cert_no": "安管B/C证编号",
    "cp_level": "阴保/专项等级",
    "certificate_name": "证书名称",
    "certificate_level": "资质/职称等级",
    "certificate_no": "证书编号",
    "initial_issue_date": "首次发证日期",
    "issuing_authority": "发证机关",
    "scope_summary": "许可/资质范围",
    "social_security_period": "社保时段",
    "has_labor_contract": "含劳动合同",
    "has_social_security": "含社保证明",
    "employment_status": "在职状态",
    "dispatch_status": "当前可派状态",
    "current_project": "当前在建/占用项目",
    "available_after": "预计释放日期",
    "audit_year": "审计年度",
    "audit_firm": "会计师事务所",
    "equipment_or_topic": "设备/技术主题",
    "project_type": "适用工程类型",
    "page_role": "页面/文件角色",
    "source_bid_label": "原标书来源",
    "remarks": "补充说明",
}
_INPUTS = """
SELECT i.project_id, i.input_id, i.version, i.purpose, i.original_filename AS filename,
       i.file_format AS format, i.created_at, a.artifact_id, a.path, a.sha256, a.size_bytes, a.media_type
FROM project_inputs i JOIN artifacts a ON a.artifact_id = i.artifact_id
WHERE i.project_id = %s AND i.owner_user_id = %s
"""
_MATERIALS = """
SELECT v.material_id, v.version, v.title AS name, v.category, v.tags, v.availability AS status,
       v.valid_from, v.valid_through, v.original_filename AS filename, v.file_format AS format,
       v.group_key, v.group_title, v.structured_facts,
       v.selection, v.source_metadata, v.created_at, v.created_by, a.artifact_id, a.path, a.sha256,
       a.size_bytes, a.media_type,
       j.status AS ingest_status, j.ingest_id, j.result_artifact_id AS ingest_artifact_id,
       j.error_code AS ingest_error_code, j.trace_id AS ingest_trace_id
FROM company_material_versions v
JOIN artifacts a ON a.artifact_id = v.artifact_id
LEFT JOIN LATERAL (
    SELECT * FROM material_ingest_jobs j WHERE (j.material_id, j.material_version) = (v.material_id, v.version)
    ORDER BY j.created_at DESC, j.ingest_id DESC LIMIT 1
) j ON true
"""
_EXACT_CATEGORY_CAPTIONS = {"business_license": "营业执照"}
_MAX_LAZY_PDF_PAGES = 60
_COMPANY_TIMEZONE = timezone(timedelta(hours=8))
_STATUS_LABELS_ZH = {"active": "已启用", "inactive": "已停用", "pending_review": "待核对"}
_EMP_LABELS_ZH = {"active": "在职", "retired_rehire": "退休返聘", "resigned": "已离职", "unknown": "未维护"}
_DISP_LABELS_ZH = {"available": "可拟派", "assigned": "在建占用", "restricted": "暂不可派", "unknown": "未维护"}
_SENSITIVE_FACT_KEYS = frozenset({
    "certificate_no", "registered_major", "certificate_level", "initial_issue_date",
    "title_level", "title_major", "title_cert_no", "registered_cert_name", "registered_cert_no",
    "safety_cert_no", "cp_level", "education", "graduation_year", "graduation_school", "graduation_major",
    "employment_status", "dispatch_status", "current_project", "available_after",
    "contract_amount_wan", "project_manager_name", "service_start_date", "service_end_date",
    "client_contact_name", "client_contact_phone",
})


_BOOL_FACT_KEYS = frozenset({
    "has_contract_stamp", "has_invoice", "has_award_notice",
    "has_acceptance", "has_labor_contract", "has_social_security",
})


def _fmt_fact_val(key: str, value):
    if key == "employment_status":
        return _EMP_LABELS_ZH.get(str(value or "unknown"), str(value or "未维护"))
    if key == "dispatch_status":
        return _DISP_LABELS_ZH.get(str(value or "unknown"), str(value or "未维护"))
    if value is None or value == "":
        return "（空）"
    return value


def _clean_sub_items(raw_items: object) -> list[dict]:
    if not isinstance(raw_items, list) or len(raw_items) > 64:
        raise ValueError("Invalid sub_items list.")
    out: list[dict] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise ValueError("Invalid sub_items entry.")
        summary = str(entry.get("title_or_summary") or entry.get("summary") or entry.get("title") or "").strip()
        if not summary or len(summary) > 600 or re.search(r"[\x00-\x1f\x7f]", summary):
            raise ValueError("Invalid sub_item title_or_summary.")
        item: dict = {"title_or_summary": summary}
        if disc := str(entry.get("discipline_tag") or "").strip():
            if len(disc) > 64 or re.search(r"[\x00-\x1f\x7f]", disc):
                raise ValueError("Invalid sub_item discipline_tag.")
            item["discipline_tag"] = disc
        amt = entry.get("amount_wan")
        if amt is not None and amt != "":
            if isinstance(amt, bool) or not isinstance(amt, (int, float)):
                raise ValueError("Invalid sub_item amount_wan.")
            if isinstance(amt, float) and (amt != amt or amt in (float("inf"), float("-inf"))) or amt < 0:
                raise ValueError("Invalid sub_item amount_wan.")
            item["amount_wan"] = amt
        pages = entry.get("source_pages")
        if pages is not None:
            if not isinstance(pages, list) or any(type(p) is not int or p < 1 or p > 10000 for p in pages):
                raise ValueError("Invalid sub_item source_pages.")
            item["source_pages"] = list(dict.fromkeys(pages))[:32]
        if quote := str(entry.get("source_quote") or "").strip():
            item["source_quote"] = re.sub(r"[\x00-\x1f\x7f]", " ", quote)[:400]
        params = entry.get("key_params")
        if isinstance(params, dict) and len(params) <= 16:
            item["key_params"] = {str(k)[:40]: str(v)[:120] for k, v in params.items() if v is not None}
        out.append(item)
    return out


def _clean_structured_facts(raw: dict | None) -> dict[str, object]:
    if not raw:
        return {}
    if not isinstance(raw, dict) or len(raw) > 48:
        raise ValueError("Invalid structured_facts payload.")
    cleaned: dict[str, object] = {}
    for key, value in raw.items():
        if key == "sub_items":
            if value is not None:
                items = _clean_sub_items(value)
                if items:
                    cleaned["sub_items"] = items
            continue
        if key not in STRUCTURED_FACT_LABELS:
            raise ValueError(f"Unsupported structured fact key: {key}")
        if value is None:
            continue
        if key in PERSONNEL_FIELDS:
            if (text := clean_personnel_field(key, value)) is not None:
                cleaned[key] = text
        elif key in _BOOL_FACT_KEYS and (coerced := as_optional_bool(value)) is not None:
            cleaned[key] = coerced
        elif isinstance(value, bool):
            cleaned[key] = value
        elif isinstance(value, (int, float)):
            if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
                raise ValueError(f"Non-finite structured fact value for {key}")
            cleaned[key] = value
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            if len(text) > 200 or re.search(r"[\x00-\x1f\x7f]", text):
                raise ValueError(f"Invalid structured fact text for {key}")
            cleaned[key] = text
        elif isinstance(value, list):
            items = []
            for item in value:
                if not isinstance(item, str):
                    raise ValueError(f"Invalid list entry for {key}")
                text = item.strip()
                if not text:
                    continue
                if len(text) > 80 or re.search(r"[\x00-\x1f\x7f]", text):
                    raise ValueError(f"Invalid list text for {key}")
                items.append(text)
            if len(items) > 12:
                raise ValueError(f"Too many list items for {key}")
            if items:
                cleaned[key] = list(dict.fromkeys(items))
        else:
            raise ValueError(f"Unsupported structured fact value type for {key}")
    return cleaned


_AUTO_REVIEW_REMARK_PREFIXES = (
    "金额取自发票目录名候选",
    "【原件与台账存在差异待核】",
    "【内网OCR低可信/风险页待核",
    "【需核对】",
)


def strip_auto_review_remarks(value: object) -> str:
    """Strip system-generated OCR/ledger review warnings while preserving human notes."""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return ""
    kept: list[str] = []
    for part in raw.split("|"):
        seg = part.strip()
        if not seg:
            continue
        if any(seg.startswith(prefix) for prefix in _AUTO_REVIEW_REMARK_PREFIXES):
            continue
        kept.append(seg)
    return " | ".join(kept)


def _structured_facts_summary(facts: dict | None, group_title: str | None = None, tags: list[str] | None = None) -> str:
    parts = []
    if group_title:
        parts.append(f"套包：{group_title}")
    if isinstance(facts, dict):
        for key, label in STRUCTURED_FACT_LABELS.items():
            if key not in facts:
                continue
            val = facts[key]
            if key == "employment_status":
                text = _EMP_LABELS_ZH.get(str(val), str(val))
            elif key == "dispatch_status":
                text = _DISP_LABELS_ZH.get(str(val), str(val))
            elif isinstance(val, bool):
                text = "是" if val else "否"
            elif isinstance(val, list):
                text = "、".join(str(x) for x in val)
            else:
                text = str(val)
            parts.append(f"{label}：{text}")
    if tags:
        parts.append("标签：" + "、".join(tags[:8]))
    return " | ".join(parts)


def _sync_archive_embeddings(connection, library):
    from .archive_index import sync_current_archive_embeddings

    sync_current_archive_embeddings(connection, library=library)


def _sync_archive_targets(connection, library, targets, *, actor_id=None, reason: str = "material_changed"):
    """O(group_size) sync of archive_entities + outbox (+ scoped & hybrid multi-vectors unless async mode)."""
    from .archive_entities import async_index_enabled, sync_entity_from_materials
    from .archive_index import sync_scoped_archive_embeddings
    from .archive_retrieval import sync_hybrid_multi_vectors_best_effort

    deduped = list(dict.fromkeys(targets))
    if not deduped:
        return
    store = getattr(library, "store", None)
    synced_eids: list[str] = []
    for cat, gkey, mid in deduped:
        eid = sync_entity_from_materials(
            connection,
            category=cat,
            group_key=gkey,
            material_id=mid,
            actor_id=actor_id,
            store=store,
            reason=reason,
            enqueue_outbox=True,
        )
        if eid:
            synced_eids.append(eid)
    if not async_index_enabled():
        hv = sync_hybrid_multi_vectors_best_effort(connection, library, synced_eids)
        sync_scoped_archive_embeddings(
            connection, deduped, library=library, mark_outbox_done=bool(hv.get("dashscope_ok", True))
        )


class ProfileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int | None = Field(None, ge=0, le=2**63 - 1)
    fields: dict[str, ShortText] = Field(max_length=len(PROFILE_LABELS))
    sources: dict[str, SourceNote] = Field(default_factory=dict, max_length=len(PROFILE_LABELS))
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def supported_fields_have_sources(self):
        if (self.fields.keys() - PROFILE_LABELS.keys() or self.sources.keys() - self.fields.keys()
                or (self.fields.keys() - self.sources.keys() and not self.source_note)):
            raise ValueError("Profile values require explicit sources.")
        return self


class MaterialSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pages: list[Annotated[int, Field(strict=True, ge=1)]] = Field(default_factory=list, max_length=100)
    package_parts: list[ShortText] = Field(default_factory=list, max_length=100)
    crop_box_normalized: tuple[float, float, float, float] | None = None
    rotate_clockwise: Literal[0, 90, 180, 270] = 0

    @model_validator(mode="after")
    def bounds(self):
        if self.pages != sorted(set(self.pages)) or len(set(self.package_parts)) != len(self.package_parts):
            raise ValueError("Duplicate or unordered selections.")
        if self.crop_box_normalized:
            x0, y0, x1, y1 = self.crop_box_normalized
            if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
                raise ValueError("Invalid crop bounds.")
        return self


class MaterialWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_version: int | None = Field(None, ge=1, le=2**31 - 1)
    name: ShortText
    category: MaterialCategory
    tags: list[ShortText] = Field(default_factory=list, max_length=20)
    status: MaterialStatus = "pending_review"
    valid_from: date | None = None
    valid_through: date | None = None
    group_key: GroupKey | None = None
    group_title: ShortText | None = None
    structured_facts: dict[str, object] = Field(default_factory=dict)
    selection: MaterialSelection | None = None
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def date_order(self):
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError("Invalid validity period.")
        if self.group_title and not self.group_key:
            raise ValueError("group_title requires group_key.")
        self.structured_facts = _clean_structured_facts(self.structured_facts)
        return self


class MaterialPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_version: int | None = Field(None, ge=1, le=2**31 - 1)
    name: ShortText | None = None
    category: MaterialCategory | None = None
    tags: list[ShortText] | None = Field(None, max_length=20)
    status: MaterialStatus | None = None
    valid_from: date | None = None
    valid_through: date | None = None
    group_key: GroupKey | None = None
    group_title: ShortText | None = None
    structured_facts: dict[str, object] | None = None
    selection: MaterialSelection | None = None
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def meaningful(self):
        changes = self.model_fields_set - {"expected_version"}
        required = {"name", "category", "tags", "status", "structured_facts"}
        if not changes or any(getattr(self, key) is None for key in changes & required):
            raise ValueError("Invalid material changes.")
        if self.structured_facts is not None:
            self.structured_facts = _clean_structured_facts(self.structured_facts)
        return self


class BatchMaterialStatusItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    material_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    expected_version: int = Field(ge=1, le=2**31 - 1)


class BatchMaterialStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    items: list[BatchMaterialStatusItem] = Field(min_length=1, max_length=100)
    status: MaterialStatus
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def unique_materials(self):
        ids = [item.material_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate material_id in batch status update.")
        return self


class PersonnelGroupStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    employment_status: EmploymentStatus = "unknown"
    dispatch_status: DispatchStatus = "unknown"
    current_project: str | None = None
    available_after: str | None = None
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def clean_fields(self):
        self.employment_status = clean_personnel_field("employment_status", self.employment_status) or "unknown"
        self.dispatch_status = clean_personnel_field("dispatch_status", self.dispatch_status) or "unknown"
        self.current_project = clean_personnel_field("current_project", self.current_project)
        self.available_after = clean_personnel_field("available_after", self.available_after)
        return self


class MaterialGroupRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    group_title: ShortText
    category: MaterialCategory | None = None
    source_note: SourceNote | None = None


VerificationStatusLiteral = Literal["scanned_raw", "auto_indexed", "ai_extracted", "human_verified", "pending_review"]


class PackageCardUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: ShortText | None = None
    status: MaterialStatus | None = None
    verification_status: VerificationStatusLiteral | None = None
    review_note: SourceNote | None = None
    valid_from: date | None = None
    valid_through: date | None = None
    structured_facts: dict[str, object | None] | None = None
    tags: list[ShortText] | None = Field(None, max_length=20)
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def validate_card(self):
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError("Invalid validity period.")
        if self.structured_facts is not None:
            for key in self.structured_facts:
                if key not in STRUCTURED_FACT_LABELS:
                    raise ValueError(f"Unsupported structured fact key: {key}")
            non_null = {k: v for k, v in self.structured_facts.items() if v is not None and v != ""}
            cleaned = _clean_structured_facts(non_null)
            # Preserve explicit removals (None or "") so caller can clear a field
            self.structured_facts = {
                **{k: None for k, v in self.structured_facts.items() if v is None or v == ""},
                **cleaned,
            }
        if not (self.model_fields_set - {"source_note", "review_note"}):
            raise ValueError("At least one package field must be updated.")
        return self


class BatchVerifyEntitiesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    entity_ids: list[ShortText] = Field(min_length=1, max_length=200)
    verification_status: Literal["human_verified", "ai_extracted"] = "human_verified"
    review_note: SourceNote | None = None


@dataclass(frozen=True)
class FrozenLibrary:
    initial_input: dict
    profile_revision: int
    profile_artifact_id: str
    material_rows: tuple[dict, ...]
    input_rows: tuple[dict, ...]
    frozen_catalog_revision: int = 0
    snapshot_mode: str = "full"
    entity_count: int = 0

    def persist(self, connection, project_id: str, run_id: str) -> None:
        from .archive_entities import freeze_run_archive_revision

        connection.execute(
            """INSERT INTO run_company_snapshots (project_id, run_id, profile_revision, profile_artifact_id)
               VALUES (%s, %s, %s, %s)""",
            (project_id, run_id, self.profile_revision, self.profile_artifact_id),
        )
        freeze_run_archive_revision(
            connection,
            project_id=project_id,
            run_id=run_id,
            profile_revision=self.profile_revision,
            snapshot_mode=self.snapshot_mode,
            frozen_catalog_revision=self.frozen_catalog_revision,
            entity_count=self.entity_count,
        )
        if self.material_rows:
            connection.cursor().executemany(
                """INSERT INTO run_company_materials
                   (run_id, material_id, material_version, artifact_id, ingest_id, ingest_artifact_id)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                [
                    (run_id, row["material_id"], row["version"], row["artifact_id"],
                     row["ingest_id"] if row["ingest_artifact_id"] else None, row["ingest_artifact_id"])
                    for row in self.material_rows
                ],
            )
        for row in self.input_rows:
            _bind_input(connection, project_id, run_id, row)


def _bind_input(connection, project_id, run_id, row):
    connection.execute(
        """INSERT INTO run_project_inputs (project_id, run_id, input_id, input_version, artifact_id)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (project_id, run_id, row["input_id"], row["version"], row["artifact_id"]),
    )


def _register(connection, kind, reference, project_id=None):
    connection.execute(
        """INSERT INTO artifacts (artifact_id, project_id, kind, path, sha256, size_bytes, media_type)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (reference["artifact_id"], project_id, kind, reference["path"], reference["sha256"],
         reference["size_bytes"], reference["media_type"]),
    )
    return reference["artifact_id"]


def _source(artifact, source_id, title, kind, path, *, locator="原件", provenance="original"):
    return {"source_id": source_id, "title": title, "path": str(path), "sha256": artifact["sha256"],
            "kind": kind, "locator": locator, "provenance": provenance}


def _material_view(row, *, detail=False, personnel_status=None):
    excluded = {"path", "artifact_id", "ingest_artifact_id", "source_metadata", "created_by", "ingest_trace_id"}
    result = {key: value for key, value in row.items() if key not in excluded}
    result["structured_facts"] = dict(row.get("structured_facts") or {})
    if row["category"] == "personnel_social_security":
        status = personnel_status or personnel_fields([result["structured_facts"]])
        result["personnel_status"] = {key: value for key, value in status.items() if value is not None}
    if detail:
        provenance = row["source_metadata"]
        result["source_provenance"] = {key: provenance[key] for key in
                                      ("basis", "note", "catalog_id", "import_batch_id",
                                       "relative_path", "group_ids", "source_provenance")
                                      if key in provenance}
        result["ingest_trace_id"] = row["ingest_trace_id"]
    provenance = row.get("source_metadata") or {}
    explicit_ver = provenance.get("verification_status")
    if explicit_ver in {"human_verified", "ai_extracted", "auto_indexed", "scanned_raw", "pending_review"}:
        result["verification_status"] = explicit_ver
    elif provenance.get("basis") == "archive_assistant_intake":
        result["verification_status"] = "auto_indexed"
    else:
        result["verification_status"] = "pending_review"
    return result


class Library:
    def __init__(self, db: Database, root: Path):
        self.db = db
        self.store = LocalStore(root)
        self.temporary_root = self.store.resolve("library-upload-tmp")
        self.max_upload_bytes = upload_limit()

    def require_admin(self, actor_id):
        with self.db._transaction() as connection:
            self._admin(connection, actor_id)

    def require_project_owner(self, actor_id, project_id):
        project = self.db.get_project(actor_id, project_id)
        if project["owner_user_id"] != actor_id:
            raise NotFound()

    def _admin(self, connection, actor_id):
        actor = self.db._actor(connection, actor_id, lock=True)
        if actor["role"] != "superadmin":
            raise NotFound()
        return actor

    @staticmethod
    def _actor_username(actor: dict, actor_id: str) -> str:
        name = actor.get("username") if isinstance(actor, dict) else None
        return str(name) if name else str(actor_id)[:8]

    @staticmethod
    def _company(connection, *, write=False):
        return connection.execute("SELECT * FROM company_profile WHERE singleton "
                                  + ("FOR UPDATE" if write else "FOR SHARE")).fetchone()

    def _publish_original(self, incoming: IncomingFile, format: str, *, parent: str):
        identifier = uuid4().hex
        suffix, media_type = FILE_TYPES[format]
        sha = incoming.sha256.lower()
        path = self.store.resolve(f"library-objects/{parent}/{sha[:2]}/{sha[2:4]}/{identifier}{suffix}")
        path.parent.mkdir(parents=True, exist_ok=True)
        os.link(incoming.temporary, path)
        _sync_directory(path.parent)
        return {"artifact_id": identifier, "path": path.relative_to(self.store.root).as_posix(),
                "sha256": incoming.sha256, "size_bytes": incoming.size_bytes, "media_type": media_type}

    def _checked_path(self, reference):
        checksum = hashlib.sha256()
        try:
            path = self.store.resolve(reference["path"])
            with path.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != reference["size_bytes"]:
                    raise ValueError
                while chunk := stream.read(CHUNK_BYTES):
                    checksum.update(chunk)
            if checksum.hexdigest() != reference["sha256"]:
                raise ValueError
        except (ArtifactIntegrityError, OSError, ValueError) as exc:
            raise LibraryProblem("source_integrity_failed") from exc
        return path

    def profile(self, actor_id):
        with self.db._transaction() as connection:
            actor = self.db._actor(connection, actor_id)
            head = self._company(connection)
            profile, _ = self._profile_from_head(connection, head)
            if actor["role"] == "superadmin":
                return profile
            return {"revision": profile["revision"], "fields": {key: value for key, value in profile["fields"].items()
                                                                if key in {"company_name", "unified_social_credit_code"}}}

    def _profile_from_head(self, connection, head):
        ref = None
        if head["profile_artifact_id"]:
            ref = connection.execute("SELECT * FROM artifacts WHERE artifact_id = %s",
                                     (head["profile_artifact_id"],)).fetchone()
        if ref is None:
            return {"revision": head["revision"], "fields": {}, "sources": {}}, None
        try:
            value = self.store.read_json(ref)
            if value["revision"] != head["revision"]:
                raise ValueError
        except (ArtifactIntegrityError, ValueError, KeyError, TypeError) as exc:
            raise LibraryProblem("source_integrity_failed") from exc
        return value, ref

    def put_profile(self, actor_id, value: ProfileWrite, *, source_channel: str = "web"):
        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            head = self._company(connection, write=True)
            if value.expected_revision is not None and head["revision"] != value.expected_revision:
                raise Conflict("The company profile was changed.")
            prev_profile, _ = self._profile_from_head(connection, head)
            prev_fields = prev_profile.get("fields") or {}
            revision = head["revision"] + 1
            document = {"revision": revision, "fields": value.fields,
                        "sources": {key: value.sources.get(key, value.source_note) for key in value.fields}}
            ref = self.store.put_json(uuid4().hex, "company-profile", document)
            reference = _register(connection, "company_profile", ref)
            connection.execute("INSERT INTO company_profile_revisions (revision, artifact_id, updated_by) VALUES (%s,%s,%s)",
                               (revision, reference, actor_id))
            connection.execute("UPDATE company_profile SET revision = %s, profile_artifact_id = %s WHERE singleton",
                               (revision, reference))
            self.db._audit(connection, "company.profile_revised", actor_id=actor_id)
            diffs = [
                {"field": PROFILE_LABELS.get(k, k), "before": prev_fields.get(k), "after": value.fields.get(k)}
                for k in sorted(set(prev_fields) | set(value.fields))
                if prev_fields.get(k) != value.fields.get(k)
            ]
            if diffs:
                notice = record_team_notification(
                    connection,
                    event_type="company.profile_updated",
                    severity="high",
                    title=f"公司基础档案已修订至 v{revision}",
                    summary=f"变更 {len(diffs)} 项核心字段" + (f"（来源：{value.source_note}）" if value.source_note else ""),
                    changes=diffs,
                    target_kind="company_profile",
                    target_key=f"v{revision}",
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
        dispatch_webhook_async(notice)
        return document

    def list_writing_habits(self, actor_id, *, enabled_only: bool = False):
        from .writing_habits import LAYOUT_BLOCK_CAPABILITIES, PRECEDENCE_RULE_ZH, list_writing_habits

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            items = list_writing_habits(connection, enabled_only=enabled_only)
        return {
            "precedence_rule": PRECEDENCE_RULE_ZH,
            "layout_blocks": list(LAYOUT_BLOCK_CAPABILITIES),
            "items": items,
        }

    def create_writing_habit(self, actor_id, body):
        from .writing_habits import create_writing_habit

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            item = create_writing_habit(connection, actor_id, body)
            self.db._audit(connection, "company.writing_habit_created", actor_id=actor_id)
        return item

    def update_writing_habit(self, actor_id, habit_id: str, body):
        from .writing_habits import update_writing_habit

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            item = update_writing_habit(connection, actor_id, habit_id, body)
            self.db._audit(connection, "company.writing_habit_updated", actor_id=actor_id)
        return item

    def delete_writing_habit(self, actor_id, habit_id: str):
        from .writing_habits import delete_writing_habit

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            delete_writing_habit(connection, habit_id)
            self.db._audit(connection, "company.writing_habit_deleted", actor_id=actor_id)

    def reset_writing_habits(self, actor_id):
        from .writing_habits import LAYOUT_BLOCK_CAPABILITIES, PRECEDENCE_RULE_ZH, list_writing_habits, seed_builtin_writing_habits

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            seed_builtin_writing_habits(connection, overwrite_existing=True)
            self.db._audit(connection, "company.writing_habits_reset", actor_id=actor_id)
            items = list_writing_habits(connection)
        return {
            "precedence_rule": PRECEDENCE_RULE_ZH,
            "layout_blocks": list(LAYOUT_BLOCK_CAPABILITIES),
            "items": items,
        }

    def render_writing_habit_sample(self, actor_id, sample_body=None, *, habit_id: str | None = None) -> tuple[bytes, str]:
        from .writing_habits import WritingHabitSampleRequest, get_writing_habit, render_habit_sample_docx

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            if habit_id is not None:
                item = get_writing_habit(connection, habit_id)
                req = WritingHabitSampleRequest(
                    title=item["title"],
                    chapter_scope=item["chapter_scope"],
                    trigger_hint=item["trigger_hint"],
                    when_to_skip=item["when_to_skip"],
                    guidance=item["guidance"],
                    visual_config=item.get("visual_config") or {},
                )
            else:
                req = sample_body
        return render_habit_sample_docx(req)

    def extract_writing_habit_from_docx(self, actor_id, incoming, *, user_hint: str = "") -> dict[str, Any]:
        from .archive_assistant_provider import ArchiveAssistantError
        from .uploads import LibraryProblem, detect_type
        from .writing_habit_extractor import extract_writing_habit_from_docx

        self.require_admin(actor_id)
        try:
            detect_type(incoming, frozenset({"docx"}))
        except LibraryProblem as exc:
            if exc.code in {"upload_unsupported_format", "upload_legacy_office"}:
                raise ArchiveAssistantError(
                    422,
                    "habit_extract_docx_only",
                    "仅支持上传 .docx 格式的 Word 片段（若为旧版 .doc 请先在 Word / WPS 中另存为 .docx 后再上传）。",
                ) from exc
            raise
        result = extract_writing_habit_from_docx(
            self,
            incoming.temporary,
            filename=incoming.filename,
            user_hint=user_hint,
        )
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            self.db._audit(connection, "company.writing_habit_extracted_from_docx", actor_id=actor_id)
        return result

    def list_letter_templates(self, actor_id, *, enabled_only: bool = False):
        from .letter_templates import (
            LETTER_CATEGORIES,
            LETTER_PRECEDENCE_RULE_ZH,
            STANDARD_PLACEHOLDERS,
            list_letter_templates,
        )

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            items = list_letter_templates(connection, enabled_only=enabled_only)
        return {
            "precedence_rule": LETTER_PRECEDENCE_RULE_ZH,
            "categories": list(LETTER_CATEGORIES),
            "placeholders": list(STANDARD_PLACEHOLDERS),
            "items": items,
        }

    def create_letter_template(self, actor_id, body):
        from .letter_templates import create_letter_template

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            item = create_letter_template(connection, actor_id, body)
            self.db._audit(connection, "company.letter_template_created", actor_id=actor_id)
        return item

    def update_letter_template(self, actor_id, template_id: str, body):
        from .letter_templates import update_letter_template

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            item = update_letter_template(connection, actor_id, template_id, body)
            self.db._audit(connection, "company.letter_template_updated", actor_id=actor_id)
        return item

    def delete_letter_template(self, actor_id, template_id: str):
        from .letter_templates import delete_letter_template

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            delete_letter_template(connection, template_id)
            self.db._audit(connection, "company.letter_template_deleted", actor_id=actor_id)

    def reset_letter_templates(self, actor_id):
        from .letter_templates import (
            LETTER_CATEGORIES,
            LETTER_PRECEDENCE_RULE_ZH,
            STANDARD_PLACEHOLDERS,
            list_letter_templates,
            seed_builtin_letter_templates,
        )

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            seed_builtin_letter_templates(connection, overwrite_existing=True)
            self.db._audit(connection, "company.letter_templates_reset", actor_id=actor_id)
            items = list_letter_templates(connection)
        return {
            "precedence_rule": LETTER_PRECEDENCE_RULE_ZH,
            "categories": list(LETTER_CATEGORIES),
            "placeholders": list(STANDARD_PLACEHOLDERS),
            "items": items,
        }

    def render_letter_template_sample(
        self, actor_id, sample_body=None, *, template_id: str | None = None
    ) -> tuple[bytes, str]:
        from .letter_templates import (
            LetterTemplateSampleRequest,
            get_letter_template,
            render_letter_template_sample_docx,
        )

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            company = self._company(connection)
            company_name = str((company or {}).get("name") or "青岛雅合科技发展有限公司")
            if template_id is not None:
                item = get_letter_template(connection, template_id)
                req = LetterTemplateSampleRequest(
                    title=item["title"],
                    salutation=item["salutation"],
                    body_text=item["body_text"],
                    signoff_lines=item.get("signoff_lines") or [],
                    company_name=company_name,
                )
            else:
                req = sample_body
                if req and not req.company_name:
                    req = req.model_copy(update={"company_name": company_name})
        return render_letter_template_sample_docx(req)

    def extract_letter_template_from_docx(self, actor_id, incoming, *, user_hint: str = "") -> dict[str, Any]:
        from .archive_assistant_provider import ArchiveAssistantError
        from .letter_template_extractor import extract_letter_template_from_docx
        from .uploads import LibraryProblem, detect_type

        self.require_admin(actor_id)
        try:
            detect_type(incoming, frozenset({"docx"}))
        except LibraryProblem as exc:
            if exc.code in {"upload_unsupported_format", "upload_legacy_office"}:
                raise ArchiveAssistantError(
                    422,
                    "letter_extract_docx_only",
                    "仅支持上传 .docx 格式的 Word 片段（若为旧版 .doc 请先在 Word / WPS 中另存为 .docx 后再上传）。",
                ) from exc
            raise
        result = extract_letter_template_from_docx(
            self,
            incoming.temporary,
            filename=incoming.filename,
            user_hint=user_hint,
        )
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            self.db._audit(connection, "company.letter_template_extracted_from_docx", actor_id=actor_id)
        return result

    def extract_personnel_resume(
        self,
        actor_id,
        incoming,
        *,
        person_name_hint: str = "",
        user_hint: str = "",
    ) -> dict[str, Any]:
        from PIL import Image
        from .archive_assistant_provider import ArchiveAssistantError
        from .personnel_resume_extractor import extract_personnel_resume as _run_extract
        from .uploads import LibraryProblem, detect_type

        self.require_admin(actor_id)
        suffix = Path(incoming.filename).suffix.lower()
        file_kind: str | None = None
        if suffix == ".webp":
            try:
                with Image.open(incoming.temporary) as im:
                    im.verify()
                file_kind = "image"
            except Exception as exc:
                raise ArchiveAssistantError(
                    422,
                    "resume_image_invalid",
                    "无法读取该 WebP 图片，请确认文件未损坏后重试。",
                ) from exc
        else:
            try:
                detected = detect_type(incoming, frozenset({"docx", "pdf", "png", "jpeg"}))
                file_kind = "image" if detected in ("png", "jpeg") else detected
            except LibraryProblem as exc:
                if exc.code in {"upload_unsupported_format", "upload_legacy_office"}:
                    raise ArchiveAssistantError(
                        422,
                        "resume_unsupported_format",
                        "支持上传 .docx（旧标书简历表）、.pdf 或 .png/.jpg/.webp 证书扫描件（旧版 .doc 请先另存为 .docx）。",
                    ) from exc
                raise

        result = _run_extract(
            self,
            incoming.temporary,
            filename=incoming.filename,
            file_kind=file_kind,
            person_name_hint=person_name_hint,
            user_hint=user_hint,
        )
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            self.db._audit(connection, "company.personnel_resume_extracted", actor_id=actor_id)
        return result

    @staticmethod
    def _material(connection, material_id, version=None):
        row = connection.execute(_MATERIALS + """ WHERE v.material_id = %s AND (%s::integer IS NULL OR v.version = %s)
                                 ORDER BY v.version DESC LIMIT 1""", (material_id, version, version)).fetchone()
        if row is None:
            raise NotFound()
        return row

    def materials(self, actor_id, *, limit: int | None = None, offset: int = 0):
        from .archive_index import archive_personnel_statuses

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            sql = _MATERIALS + """
                WHERE v.version = (SELECT max(n.version) FROM company_material_versions n
                                   WHERE n.material_id = v.material_id)
                ORDER BY v.category, COALESCE(v.group_title, v.title), v.group_key NULLS LAST, v.title, v.material_id
            """
            params: tuple = ()
            if limit is not None:
                sql += " LIMIT %s OFFSET %s"
                params = (max(1, min(2000, int(limit))), max(0, int(offset)))
            rows = connection.execute(sql, params).fetchall()
            statuses = archive_personnel_statuses(connection, rows)
            return [_material_view(row, personnel_status=statuses.get(f"library-image-{row['material_id']}-{row['version']}"))
                    for row in rows]

    def materials_by_group(self, actor_id, *, group_keys=None, category=None, material_id=None, name=None):
        """Targeted O(group_size) lookup for assistant mutation proposals (avoids full-library scan)."""
        from .archive_index import archive_personnel_statuses

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            clauses = [
                "v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)"
            ]
            params: list[object] = []
            if group_keys is not None:
                keys = list(dict.fromkeys(k for k in group_keys if k))
                if not keys:
                    return []
                clauses.append("v.group_key = ANY(%s)")
                params.append(keys)
            if category:
                clauses.append("v.category = %s")
                params.append(category)
            if material_id:
                clauses.append("v.material_id = %s")
                params.append(material_id)
            if name is not None:
                clauses.append("v.group_key IS NULL AND v.title = %s")
                params.append(name)
            sql = _MATERIALS + " WHERE " + " AND ".join(clauses) + " ORDER BY v.material_id"
            rows = connection.execute(sql, tuple(params)).fetchall()
            statuses = archive_personnel_statuses(connection, rows)
            return [_material_view(row, personnel_status=statuses.get(f"library-image-{row['material_id']}-{row['version']}"))
                    for row in rows]

    def entities(self, actor_id, **filters):
        from .archive_entities import query_entities

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            return query_entities(connection, **filters)

    def entity_pages(self, actor_id, entity_id: str, *, page: int = 1, page_size: int = 50, include_text: bool = False):
        from .archive_entities import get_entity_pages

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            result = get_entity_pages(connection, entity_id, page=page, page_size=page_size, include_text=include_text)
        if result["entity"] is None:
            raise NotFound()
        return result

    def get_entity_document_page_preview(self, actor_id, entity_id: str, document_id: str, page_no: int, *, max_edge: int = 1200):
        from .archive_entities import render_pdf_page_preview

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            doc = connection.execute(
                """SELECT document_id, entity_id, original_filename, file_format, sha256, size_bytes, storage_path, page_count
                     FROM archive_documents
                    WHERE entity_id = %s AND document_id = %s""",
                (entity_id, document_id),
            ).fetchone()
        if doc is None:
            raise NotFound()
        ref = {"path": doc["storage_path"], "sha256": doc["sha256"], "size_bytes": doc["size_bytes"]}
        path = self._checked_path(ref)
        if doc["file_format"] == "pdf":
            if not (1 <= page_no <= int(doc["page_count"])):
                raise NotFound()
            preview_path, media_type = render_pdf_page_preview(
                self.store.root, path, doc["sha256"], page_no, max_edge=max_edge
            )
            ext = "webp" if media_type == "image/webp" else "jpg"
            return preview_path, media_type, f"{Path(doc['original_filename']).stem}_p{page_no}.{ext}"
        _, media_type = FILE_TYPES[doc["file_format"]]
        return path, media_type, doc["original_filename"]

    def get_material_file(self, actor_id, material_id, version=None):
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            row = self._material(connection, material_id, version)
        path = self._checked_path(row)
        return path, row["media_type"], row["filename"]

    def get_material_thumbnail(self, actor_id, material_id, version=None, *, max_edge: int = 240):
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            row = self._material(connection, material_id, version)
            fmt = str(row["format"] or "").lower()
            sha = str(row["sha256"] or "")
            media_type = row["media_type"]
            filename = row["filename"]
        if fmt not in {"png", "jpeg", "jpg"} or not re.fullmatch(r"[0-9a-f]{64}", sha):
            path = self._checked_path(row)
            return path, media_type, filename
        edge = max(64, min(480, int(max_edge)))
        thumb_dir = self.store.root / "thumbs" / sha[:2]
        thumb_path = thumb_dir / f"{sha}_{edge}.jpg"
        try:
            if thumb_path.is_file() and thumb_path.stat().st_size > 0:
                return thumb_path, "image/jpeg", f"{Path(filename).stem}_thumb.jpg"
        except OSError:
            pass
        path = self._checked_path(row)
        try:
            from contextlib import ExitStack
            from PIL import Image, ImageOps

            thumb_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = thumb_dir / f".tmp-{uuid4().hex}.jpg"
            try:
                with ExitStack() as stack:
                    opened = stack.enter_context(Image.open(path))
                    oriented = ImageOps.exif_transpose(opened)
                    if oriented is not opened:
                        stack.enter_context(oriented)
                    img = oriented
                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        rgba = stack.enter_context(img.convert("RGBA"))
                        alpha = stack.enter_context(rgba.getchannel("A"))
                        canvas = stack.enter_context(Image.new("RGB", rgba.size, (255, 255, 255)))
                        canvas.paste(rgba, mask=alpha)
                        img = canvas
                    elif img.mode not in ("RGB", "L"):
                        img = stack.enter_context(img.convert("RGB"))
                    img.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                    img.save(tmp_path, format="JPEG", quality=75)
                os.replace(tmp_path, thumb_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            return thumb_path, "image/jpeg", f"{Path(filename).stem}_thumb.jpg"
        except Exception:
            return path, media_type, filename

    def library_health(self, actor_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            head = self._company(connection)
            profile, _ = self._profile_from_head(connection, head)
            rows = connection.execute(_MATERIALS + """
                WHERE v.version = (SELECT max(n.version) FROM company_material_versions n
                                   WHERE n.material_id = v.material_id)
                ORDER BY v.category, COALESCE(v.group_title, v.title), v.title
            """).fetchall()

        today = datetime.now(_COMPANY_TIMEZONE).date()
        fields = profile.get("fields") or {}
        missing_core = [key for key in CORE_PROFILE_KEYS if not fields.get(key)]
        category_counts: dict[str, dict] = {}
        active_groups_by_cat: dict[str, set[str]] = {}
        all_groups: set[tuple[str, str]] = set()
        expired_active = []
        expiring_30d = []
        audit_years: set[int] = set()
        for row in rows:
            cat = row["category"]
            bucket = category_counts.setdefault(cat, {"active": 0, "pending_review": 0, "inactive": 0, "groups": 0})
            bucket[row["status"]] = bucket.get(row["status"], 0) + 1
            if row.get("group_key"):
                all_groups.add((cat, row["group_key"]))
                if row["status"] == "active":
                    active_groups_by_cat.setdefault(cat, set()).add(row["group_key"])
            if row["status"] == "active":
                valid_through = row.get("valid_through")
                if valid_through is not None:
                    delta = (valid_through - today).days
                    item_ref = {"material_id": row["material_id"], "name": row["name"], "category": cat,
                                "group_title": row.get("group_title"), "valid_through": valid_through.isoformat(),
                                "days_remaining": delta}
                    if delta < 0:
                        expired_active.append(item_ref)
                    elif delta <= 30:
                        expiring_30d.append(item_ref)
                if cat == "financial_audit":
                    facts = row.get("structured_facts") or {}
                    year_raw = facts.get("audit_year")
                    if isinstance(year_raw, int) and 2000 <= year_raw <= 2100:
                        audit_years.add(year_raw)
                    elif isinstance(year_raw, str) and re.fullmatch(r"20\d{2}", year_raw.strip()):
                        audit_years.add(int(year_raw.strip()))
                    else:
                        for m in re.findall(r"(20[12]\d)", " ".join([row["name"], *(row.get("tags") or [])])):
                            audit_years.add(int(m))
        for cat, bucket in category_counts.items():
            bucket["groups"] = len({g for c, g in all_groups if c == cat})

        expected_audit_years = [today.year - 3, today.year - 2, today.year - 1]
        missing_audit_years = [y for y in expected_audit_years if y not in audit_years]
        active_by_cat = lambda c: category_counts.get(c, {}).get("active", 0)
        active_group_count = lambda c: len(active_groups_by_cat.get(c, set()))
        readiness_checks = [
            {"key": "profile_core", "label": "公司基础档案",
             "status": "ok" if not missing_core else ("warn" if len(missing_core) <= 4 else "missing"),
             "summary": f"已填 {len(fields)}/{len(PROFILE_LABELS)} 项" + (f"（缺 {len(missing_core)} 项核心）" if missing_core else "（核心齐全）")},
            {"key": "business_license", "label": "营业执照",
             "status": "ok" if active_by_cat("business_license") >= 1 else "missing",
             "summary": f"已启用 {active_by_cat('business_license')} 份"},
            {"key": "qualification_certificate", "label": "资质与体系证书",
             "status": "ok" if active_by_cat("qualification_certificate") >= 1 else "missing",
             "summary": f"已启用 {active_by_cat('qualification_certificate')} 份"
                        + (f"（{active_group_count('qualification_certificate')} 个套包）" if active_group_count("qualification_certificate") else "")},
            {"key": "financial_audit", "label": "近3年财务审计",
             "status": "ok" if not missing_audit_years else ("warn" if len(missing_audit_years) < 3 else "missing"),
             "summary": f"已覆盖 {len(expected_audit_years) - len(missing_audit_years)}/3 年"
                        + (f"（缺 {'/'.join(str(y) for y in missing_audit_years)}）" if missing_audit_years else "（完整）")},
            {"key": "performance_contract", "label": "业绩合同与验收",
             "status": "ok" if active_by_cat("performance_contract") >= 1 else "warn",
             "summary": f"已启用 {active_by_cat('performance_contract')} 份"
                        + (f" / {active_group_count('performance_contract')} 个业绩包" if active_group_count("performance_contract") else "")},
            {"key": "personnel_social_security", "label": "人员与资质档案",
             "status": "ok" if active_by_cat("personnel_social_security") >= 1 else "warn",
             "summary": f"已启用 {active_by_cat('personnel_social_security')} 份"
                        + (f" / {active_group_count('personnel_social_security')} 位人员档" if active_group_count("personnel_social_security") else "")},
            {"key": "technical_reference", "label": "技术方案与设备素材",
             "status": "ok" if active_by_cat("technical_reference") >= 1 else "info",
             "summary": f"已启用 {active_by_cat('technical_reference')} 份"},
        ]
        return {
            "profile": {"revision": profile["revision"], "filled_count": len(fields),
                        "total_count": len(PROFILE_LABELS), "missing_core_keys": missing_core},
            "counts": {
                "total": len(rows),
                "active": sum(r["status"] == "active" for r in rows),
                "pending_review": sum(r["status"] == "pending_review" for r in rows),
                "inactive": sum(r["status"] == "inactive" for r in rows),
                "groups": len(all_groups),
                "expired_active": len(expired_active),
                "expiring_30d_active": len(expiring_30d),
            },
            "category_counts": category_counts,
            "expiring_items": sorted([*expired_active, *expiring_30d], key=lambda item: item["days_remaining"])[:20],
            "readiness_checks": readiness_checks,
        }

    def material(self, actor_id, material_id):
        from .archive_index import active_material_rows, archive_personnel_statuses

        with self.db._transaction() as connection:
            actor = self.db._actor(connection, actor_id)
            self._company(connection)
            rows = connection.execute(_MATERIALS + " WHERE v.material_id = %s ORDER BY v.version DESC",
                                      (material_id,)).fetchall()
            if not rows:
                raise NotFound()
            admin = actor["role"] == "superadmin"
            head = rows[0]
            status = None
            if head["category"] == "personnel_social_security" and head["status"] == "active":
                peers = (active_material_rows(connection, category=head["category"], group_key=head["group_key"])
                         if head["group_key"] else [head])
                status = archive_personnel_statuses(connection, peers).get(f"library-image-{material_id}-{head['version']}")
            current = _material_view(head, detail=admin, personnel_status=status)
            current["versions"] = [_material_view(row, detail=admin) for row in rows]
            if admin:
                current["ingest_history"] = connection.execute(
                    """SELECT ingest_id, material_version, reader_version, status, trace_id, reused_from_ingest_id,
                              started_at, finished_at, error_code
                       FROM material_ingest_jobs WHERE material_id = %s ORDER BY created_at DESC, ingest_id""",
                    (material_id,),
                ).fetchall()
                if rows[0]["ingest_artifact_id"]:
                    reference = connection.execute("SELECT * FROM artifacts WHERE artifact_id = %s",
                                                   (rows[0]["ingest_artifact_id"],)).fetchone()
                    current["candidate_fields"] = self.store.read_json(reference).get("candidate_fields", [])
            return current

    @staticmethod
    def _insert_material(connection, actor_id, material_id, version, artifact_id, values: MaterialWrite,
                         filename, format, source_metadata):
        selection = values.selection.model_dump(mode="json") if values.selection is not None else None
        connection.execute(
            """INSERT INTO company_material_versions
               (material_id, version, artifact_id, availability, valid_from, valid_through, created_by, title,
                category, tags, original_filename, file_format, group_key, group_title, structured_facts,
                selection, source_metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (material_id, version, artifact_id, values.status, values.valid_from, values.valid_through,
             actor_id, values.name, values.category, list(dict.fromkeys(values.tags)), filename, format,
             values.group_key, values.group_title, Jsonb(values.structured_facts),
             Jsonb(selection) if selection is not None else None, Jsonb(source_metadata)),
        )

    @staticmethod
    def _check_selection(path, format, selection):
        if selection is None:
            return
        if format == "pdf" and selection.pages and not selection.package_parts:
            with path.open("rb") as stream:
                if max(selection.pages) <= len(PdfReader(stream).pages):
                    return
        if format == "docx" and not selection.pages and selection.package_parts:
            with ZipFile(path) as archive:
                parts = set(archive.namelist())
                if all(part in parts and re.fullmatch(r"word/media/[^/]+\.(?:png|jpeg|jpg)", part, re.I)
                       for part in selection.package_parts):
                    return
        if format in {"png", "jpeg"} and selection.pages in ([], [1]) and not selection.package_parts:
            return
        raise LibraryProblem("material_selection_invalid")

    def add_material(self, actor_id, incoming, values, *, material_id=None, source_metadata=None, import_key=None,
                     source_channel: str = "web", allow_member_pending: bool = False):
        format = detect_type(incoming, OTHER_FORMATS)
        self._check_selection(incoming.temporary, format, values.selection)
        notice = None
        with self.db._transaction() as connection:
            if allow_member_pending:
                actor = self.db._actor(connection, actor_id, lock=True)
                if actor["role"] != "superadmin":
                    if material_id is not None:
                        raise NotFound()
                    values = values.model_copy(update={"status": "pending_review"})
            else:
                actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            if import_key:
                imported = connection.execute("SELECT * FROM company_snapshot_imports WHERE origin_key = %s",
                                              (import_key,)).fetchone()
                if imported:
                    if imported["source_sha256"] != incoming.sha256:
                        raise LibraryProblem("snapshot_import_invalid")
                    return _material_view(self._material(connection, imported["material_id"],
                                                         imported["material_version"]), detail=True), False
            previous = self._material(connection, material_id) if material_id else None
            material_id = material_id or uuid4().hex
            version = previous["version"] + 1 if previous else 1
            if values.expected_version is not None and (previous is None or previous["version"] != values.expected_version):
                raise Conflict("The material version changed.")
            ref = self._publish_original(incoming, format, parent="company")
            artifact_id = _register(connection, "public_material", ref)
            origin = source_metadata or {"basis": "authorized_upload", "note": values.source_note}
            self._insert_material(connection, actor_id, material_id, version, artifact_id, values,
                                  incoming.filename, format, origin)
            if import_key:
                connection.execute(
                    """INSERT INTO company_snapshot_imports (origin_key, source_sha256, material_id, material_version)
                       VALUES (%s,%s,%s,%s)""",
                    (import_key, incoming.sha256, material_id, version),
                )
            self.db._audit(connection, "company.material_version_added", actor_id=actor_id)
            targets = [(values.category, values.group_key, material_id)]
            if previous is not None and (previous["category"] != values.category or previous["group_key"] != values.group_key):
                targets.append((previous["category"], previous["group_key"], material_id))
            _sync_archive_targets(connection, self, targets, actor_id=actor_id, reason="material_added")
            if previous is not None:
                notice = record_team_notification(
                    connection,
                    event_type="company.material_version_replaced",
                    severity="warning",
                    title=f"已替换原件：{values.name}（v{version}）",
                    summary=f"所属套包：{values.group_title or '独立单件'}；旧版本 v{previous['version']} 已保留可追溯。",
                    changes=[
                        {"field": "版本", "before": f"v{previous['version']}", "after": f"v{version}"},
                        {"field": "原件文件", "before": previous["filename"], "after": incoming.filename},
                    ],
                    target_kind="material",
                    target_key=material_id,
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
            view = _material_view(self._material(connection, material_id, version), detail=True)
        dispatch_webhook_async(notice)
        return view, True

    def edit_material(self, actor_id, material_id, patch: MaterialPatch, *, source_channel: str = "web"):
        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            previous = self._material(connection, material_id)
            if patch.expected_version is not None and previous["version"] != patch.expected_version:
                raise Conflict("The material version changed.")
            values = {key: previous[key] for key in MaterialWrite.model_fields if key in previous}
            updates = patch.model_dump(exclude_unset=True, exclude={"expected_version"})
            if "group_key" in updates and updates["group_key"] is None and "group_title" not in updates:
                updates["group_title"] = None
            values.update(updates)
            values = MaterialWrite.model_validate(values)
            selection = values.selection.model_dump(mode="json") if values.selection else None
            if selection != previous["selection"]:
                self._check_selection(self._checked_path(previous), previous["format"], values.selection)
            version = previous["version"] + 1
            provenance = dict(previous["source_metadata"])
            if "source_note" in patch.model_fields_set:
                provenance["note"] = values.source_note
            self._insert_material(connection, actor_id, material_id, version, previous["artifact_id"], values,
                                  previous["filename"], previous["format"], provenance)
            if previous["ingest_status"] == "succeeded" and selection == previous["selection"]:
                connection.execute(
                    """INSERT INTO material_ingest_jobs
                       (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                        finished_at, reused_from_ingest_id, result_artifact_id)
                       SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                              clock_timestamp(), ingest_id, result_artifact_id
                       FROM material_ingest_jobs WHERE ingest_id = %s""",
                    (uuid4().hex, version, actor_id, previous["ingest_id"]),
                )
            if (values.category == "personnel_social_security" and values.group_key
                    and "structured_facts" in patch.model_fields_set):
                p_vals = {key: values.structured_facts.get(key) for key in PERSONNEL_FIELDS}
                peer_note = values.source_note if "source_note" in patch.model_fields_set else None
                self._sync_personnel_group_peers(
                    connection, actor_id, values.group_key, p_vals,
                    exclude_material_id=material_id, source_note=peer_note,
                )
            self.db._audit(connection, "company.material_version_changed", actor_id=actor_id)
            targets = [(values.category, values.group_key, material_id)]
            if previous["category"] != values.category or previous["group_key"] != values.group_key:
                targets.append((previous["category"], previous["group_key"], material_id))
            _sync_archive_targets(connection, self, targets, actor_id=actor_id, reason="material_edited")
            diffs = []
            sensitive = False
            if previous["status"] != values.status:
                diffs.append({"field": "启用状态", "before": _STATUS_LABELS_ZH.get(previous["status"], previous["status"]),
                              "after": _STATUS_LABELS_ZH.get(values.status, values.status)})
                if values.status == "inactive":
                    sensitive = True
            if previous["valid_through"] != values.valid_through:
                diffs.append({"field": "有效期至", "before": previous["valid_through"], "after": values.valid_through})
                sensitive = True
            if previous["valid_from"] != values.valid_from:
                diffs.append({"field": "有效期起", "before": previous["valid_from"], "after": values.valid_from})
            if previous["name"] != values.name:
                diffs.append({"field": "资料名称", "before": previous["name"], "after": values.name})
            if previous["group_title"] != values.group_title:
                diffs.append({"field": "所属套包", "before": previous["group_title"], "after": values.group_title})
            old_f = previous.get("structured_facts") or {}
            new_f = values.structured_facts or {}
            for fk in sorted(set(old_f) | set(new_f)):
                if old_f.get(fk) != new_f.get(fk):
                    diffs.append({"field": STRUCTURED_FACT_LABELS.get(fk, fk),
                                  "before": _fmt_fact_val(fk, old_f.get(fk)),
                                  "after": _fmt_fact_val(fk, new_f.get(fk))})
                    if fk in _SENSITIVE_FACT_KEYS:
                        sensitive = True
            if diffs and (sensitive or source_channel == "assistant"):
                sev = "high" if new_f.get("employment_status") == "resigned" and old_f.get("employment_status") != "resigned" else ("warning" if sensitive else "info")
                notice = record_team_notification(
                    connection,
                    event_type="company.material_updated",
                    severity=sev,
                    title=f"资料关键信息已修改：{values.name}（v{version}）",
                    summary=f"所属套包：{values.group_title or '独立单件'}；变更 {len(diffs)} 项。",
                    changes=diffs,
                    target_kind="material",
                    target_key=material_id,
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
            head = self._material(connection, material_id, version)
            status = None
            if head["category"] == "personnel_social_security" and head["status"] == "active":
                from .archive_index import active_material_rows, archive_personnel_statuses
                peers = [row for row in active_material_rows(connection) if row["category"] == "personnel_social_security"]
                status = archive_personnel_statuses(connection, peers).get(f"library-image-{material_id}-{version}")
            view = _material_view(head, detail=True, personnel_status=status)
        dispatch_webhook_async(notice)
        return view

    def _sync_personnel_group_peers(
        self, connection, actor_id, group_key: str, personnel_values: dict[str, str | None],
        *, exclude_material_id: str | None = None, source_note: str | None = None,
    ) -> tuple[int, int]:
        peers = connection.execute(
            _MATERIALS + """
            WHERE v.category = 'personnel_social_security' AND v.group_key = %s
              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
            """,
            (group_key,),
        ).fetchall()
        updated = 0
        for peer in peers:
            if exclude_material_id and peer["material_id"] == exclude_material_id:
                continue
            current_facts = dict(peer["structured_facts"] or {})
            next_facts = dict(current_facts)
            for key in PERSONNEL_FIELDS:
                val = personnel_values.get(key)
                if val is not None:
                    next_facts[key] = val
                else:
                    next_facts.pop(key, None)
            if next_facts == current_facts and source_note is None:
                continue
            values = {key: peer[key] for key in MaterialWrite.model_fields if key in peer}
            values["structured_facts"] = next_facts
            values = MaterialWrite.model_validate(values)
            version = peer["version"] + 1
            provenance = dict(peer["source_metadata"])
            if source_note is not None:
                provenance["note"] = source_note
            self._insert_material(connection, actor_id, peer["material_id"], version, peer["artifact_id"], values,
                                  peer["filename"], peer["format"], provenance)
            if peer["ingest_status"] == "succeeded":
                connection.execute(
                    """INSERT INTO material_ingest_jobs
                       (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                        finished_at, reused_from_ingest_id, result_artifact_id)
                       SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                              clock_timestamp(), ingest_id, result_artifact_id
                       FROM material_ingest_jobs WHERE ingest_id = %s""",
                    (uuid4().hex, version, actor_id, peer["ingest_id"]),
                )
            updated += 1
        return len(peers), updated

    def update_personnel_group_status(self, actor_id, group_key: str, request: PersonnelGroupStatusRequest,
                                      *, source_channel: str = "web"):
        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            sample = connection.execute(
                """SELECT v.group_title, v.title, v.structured_facts
                   FROM company_material_versions v
                   WHERE v.category = 'personnel_social_security' AND v.group_key = %s
                     AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                   ORDER BY (v.availability = 'active') DESC, v.material_id LIMIT 1""",
                (group_key,),
            ).fetchone()
            prev_facts = dict((sample or {}).get("structured_facts") or {})
            label = (sample or {}).get("group_title") or prev_facts.get("person_name") or group_key
            p_vals = {key: getattr(request, key) for key in PERSONNEL_FIELDS}
            total, updated = self._sync_personnel_group_peers(
                connection, actor_id, group_key, p_vals, source_note=request.source_note,
            )
            if total == 0:
                raise NotFound("Personnel group not found.")
            if updated > 0:
                self.db._audit(connection, "company.personnel_group_status_changed", actor_id=actor_id)
                _sync_archive_targets(
                    connection, self, [("personnel_social_security", group_key, None)],
                    actor_id=actor_id, reason="personnel_status_changed",
                )
                diffs = [
                    {"field": STRUCTURED_FACT_LABELS.get(k, k),
                     "before": _fmt_fact_val(k, prev_facts.get(k)),
                     "after": _fmt_fact_val(k, p_vals.get(k))}
                    for k in PERSONNEL_FIELDS
                    if _fmt_fact_val(k, prev_facts.get(k)) != _fmt_fact_val(k, p_vals.get(k))
                ]
                sev = "high" if p_vals.get("employment_status") == "resigned" else "warning"
                notice = record_team_notification(
                    connection,
                    event_type="company.personnel_status_changed",
                    severity=sev,
                    title=f"人员状态变更：{label}",
                    summary=f"已同步整套 {total} 件资料（{_fmt_fact_val('employment_status', p_vals.get('employment_status'))} · {_fmt_fact_val('dispatch_status', p_vals.get('dispatch_status'))}）。",
                    changes=diffs,
                    target_kind="personnel_group",
                    target_key=group_key,
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
            payload = {
                "group_key": group_key,
                "total_count": total,
                "updated_count": updated,
                "personnel_status": {key: val for key, val in p_vals.items() if val is not None},
            }
        dispatch_webhook_async(notice)
        return payload

    def rename_material_group(self, actor_id, group_key: str, request: MaterialGroupRenameRequest,
                              *, source_channel: str = "web"):
        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            sql = _MATERIALS + """
            WHERE v.group_key = %s
              AND (%s::text IS NULL OR v.category = %s)
              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
            """
            peers = connection.execute(sql, (group_key, request.category, request.category)).fetchall()
            if not peers:
                raise NotFound("Material group not found.")
            old_title = peers[0]["group_title"] or group_key
            updated = 0
            for peer in peers:
                if peer["group_title"] == request.group_title and request.source_note is None:
                    continue
                values = {key: peer[key] for key in MaterialWrite.model_fields if key in peer}
                values["group_title"] = request.group_title
                values = MaterialWrite.model_validate(values)
                version = peer["version"] + 1
                provenance = dict(peer["source_metadata"])
                if request.source_note is not None:
                    provenance["note"] = request.source_note
                self._insert_material(connection, actor_id, peer["material_id"], version, peer["artifact_id"], values,
                                      peer["filename"], peer["format"], provenance)
                if peer["ingest_status"] == "succeeded":
                    connection.execute(
                        """INSERT INTO material_ingest_jobs
                           (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                            finished_at, reused_from_ingest_id, result_artifact_id)
                           SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                                  clock_timestamp(), ingest_id, result_artifact_id
                           FROM material_ingest_jobs WHERE ingest_id = %s""",
                        (uuid4().hex, version, actor_id, peer["ingest_id"]),
                    )
                updated += 1
            if updated > 0:
                self.db._audit(connection, "company.material_group_renamed", actor_id=actor_id)
                rename_targets = sorted({(peer["category"], group_key, None) for peer in peers})
                _sync_archive_targets(
                    connection, self, rename_targets, actor_id=actor_id, reason="group_renamed",
                )
                notice = record_team_notification(
                    connection,
                    event_type="company.material_group_renamed",
                    severity="info",
                    title=f"套包已重命名：{request.group_title}",
                    summary=f"已同步更新整套 {len(peers)} 件资料。",
                    changes=[{"field": "套包名称", "before": old_title, "after": request.group_title}],
                    target_kind="material_group",
                    target_key=group_key,
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
            payload = {
                "group_key": group_key,
                "group_title": request.group_title,
                "total_count": len(peers),
                "updated_count": updated,
            }
        dispatch_webhook_async(notice)
        return payload

    def entity_facets(self, actor_id, *, hot_since_year: int = 2023):
        from .archive_entities import entity_facets as _facets

        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            self._company(connection)
            return _facets(connection, hot_since_year=hot_since_year)

    def update_entity_page_roles(self, actor_id, entity_id: str, document_id: str, page_roles: list[dict]):
        from .archive_entities import update_entity_pdf_page_roles

        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            result = update_entity_pdf_page_roles(
                connection,
                library=self,
                entity_id=entity_id,
                document_id=document_id,
                page_roles=page_roles,
                actor_id=actor_id,
            )
            self.db._audit(connection, "company.archive.page_roles_updated", actor_id=actor_id)
            return result

    def update_entity_card(
        self, actor_id, entity_id: str, request: PackageCardUpdateRequest, *, source_channel: str = "web"
    ):
        """Package-level metadata edit & human verification without drilling into individual pages."""
        from .archive_entities import _entity_row_view, bump_catalog_revision

        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            ent = connection.execute(
                """SELECT entity_id, category, group_key, title, status, verification_status
                     FROM archive_entities
                    WHERE entity_id = %s AND to_rev IS NULL""",
                (entity_id,),
            ).fetchone()
            if ent is None:
                raise NotFound("Archive entity not found.")

            cat = ent["category"]
            gkey = ent["group_key"]
            if gkey:
                peers = connection.execute(
                    _MATERIALS + """
                    WHERE v.category = %s AND v.group_key = %s
                      AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                    ORDER BY (v.availability = 'active') DESC, v.title ASC, v.material_id ASC
                    """,
                    (cat, gkey),
                ).fetchall()
            else:
                mid = entity_id.removeprefix("library-single-")
                peers = connection.execute(
                    _MATERIALS + """
                    WHERE v.material_id = %s
                      AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                    """,
                    (mid,),
                ).fetchall()
            if not peers:
                raise NotFound("No materials found for entity.")

            # Pick anchor material (prefer active contract scan for performance_contract, else first active)
            anchor = peers[0]
            if cat == "performance_contract":
                for p in peers:
                    role = str((p.get("structured_facts") or {}).get("page_role") or "")
                    if p["status"] == "active" and ("合同" in role or p["format"] == "pdf"):
                        anchor = p
                        break

            fact_patch = request.structured_facts or {}
            cleared_bool_keys = {k for k, v in fact_patch.items() if k in _BOOL_FACT_KEYS and v is False}
            personnel_patch = (
                {k: fact_patch[k] for k in PERSONNEL_FIELDS if k in fact_patch}
                if cat == "personnel_social_security"
                else {}
            )
            cleared_scalar_keys = {
                k for k, v in fact_patch.items()
                if v is None and k not in _BOOL_FACT_KEYS
            }

            updated_materials = 0
            for peer in peers:
                is_anchor = peer["material_id"] == anchor["material_id"]
                values = {key: peer[key] for key in MaterialWrite.model_fields if key in peer}
                next_facts = dict(peer.get("structured_facts") or {})
                changed_this = False

                if "title" in request.model_fields_set and request.title is not None:
                    if gkey:
                        if values.get("group_title") != request.title:
                            values["group_title"] = request.title
                            changed_this = True
                    elif is_anchor and values.get("name") != request.title:
                        values["name"] = request.title
                        changed_this = True

                if "status" in request.model_fields_set and request.status is not None:
                    if values.get("status") != request.status:
                        values["status"] = request.status
                        changed_this = True

                if is_anchor and "tags" in request.model_fields_set and request.tags is not None:
                    if list(values.get("tags") or []) != list(request.tags):
                        values["tags"] = list(request.tags)
                        changed_this = True

                if is_anchor and "valid_from" in request.model_fields_set:
                    if values.get("valid_from") != request.valid_from:
                        values["valid_from"] = request.valid_from
                        changed_this = True
                if is_anchor and "valid_through" in request.model_fields_set:
                    if values.get("valid_through") != request.valid_through:
                        values["valid_through"] = request.valid_through
                        changed_this = True

                if is_anchor and fact_patch:
                    for fk, fv in fact_patch.items():
                        if fv is None:
                            if fk in next_facts:
                                next_facts.pop(fk, None)
                                changed_this = True
                        elif next_facts.get(fk) != fv:
                            next_facts[fk] = fv
                            changed_this = True
                elif fact_patch:
                    # Keep cleared booleans, cleared package keys, and personnel status synchronized across peers
                    for fk in cleared_bool_keys:
                        if next_facts.get(fk) is True:
                            next_facts[fk] = False
                            changed_this = True
                    for fk in cleared_scalar_keys:
                        if fk in next_facts and fk != "page_role":
                            next_facts.pop(fk, None)
                            changed_this = True
                    for pk, pv in personnel_patch.items():
                        if pv is None:
                            if pk in next_facts:
                                next_facts.pop(pk, None)
                                changed_this = True
                        elif next_facts.get(pk) != pv:
                            next_facts[pk] = pv
                            changed_this = True

                provenance = dict(peer.get("source_metadata") or {})
                if "verification_status" in request.model_fields_set and request.verification_status is not None:
                    if provenance.get("verification_status") != request.verification_status:
                        provenance["verification_status"] = request.verification_status
                        changed_this = True
                    if request.verification_status == "human_verified":
                        # Clear stale system-generated review warnings across anchor & sibling peers
                        if (not is_anchor) or ("remarks" not in fact_patch):
                            prev_rem = next_facts.get("remarks")
                            if prev_rem is not None:
                                cleaned_rem = strip_auto_review_remarks(prev_rem)
                                if cleaned_rem != str(prev_rem).strip():
                                    if cleaned_rem:
                                        next_facts["remarks"] = cleaned_rem
                                    else:
                                        next_facts.pop("remarks", None)
                                    changed_this = True
                if request.review_note and (is_anchor or "verification_status" in request.model_fields_set):
                    if provenance.get("review_note") != request.review_note:
                        provenance["review_note"] = request.review_note
                        changed_this = True
                if request.source_note and is_anchor:
                    provenance["note"] = request.source_note
                    changed_this = True

                if not changed_this:
                    continue
                values["structured_facts"] = next_facts
                model = MaterialWrite.model_validate(values)
                new_ver = peer["version"] + 1
                self._insert_material(
                    connection, actor_id, peer["material_id"], new_ver, peer["artifact_id"],
                    model, peer["filename"], peer["format"], provenance,
                )
                if peer["ingest_status"] == "succeeded":
                    connection.execute(
                        """INSERT INTO material_ingest_jobs
                           (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                            finished_at, reused_from_ingest_id, result_artifact_id)
                           SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                                  clock_timestamp(), ingest_id, result_artifact_id
                           FROM material_ingest_jobs WHERE ingest_id = %s""",
                        (uuid4().hex, new_ver, actor_id, peer["ingest_id"]),
                    )
                updated_materials += 1

            # Keep company_archive_card_overrides aligned when verification_status is explicitly updated
            if "verification_status" in request.model_fields_set and request.verification_status is not None:
                active_peers = sorted(
                    (p for p in peers if (request.status or p["status"]) == "active"),
                    key=lambda r: (r["name"], r["material_id"]),
                )
                active_shas = [p["sha256"] for p in active_peers]
                if active_shas:
                    cur_ov = connection.execute(
                        """SELECT revision FROM company_archive_card_overrides
                            WHERE group_id = %s ORDER BY revision DESC LIMIT 1""",
                        (entity_id,),
                    ).fetchone()
                    next_ov_rev = int(cur_ov["revision"]) + 1 if cur_ov else 1
                    ov_payload: dict[str, object] = {
                        "verification_status": (
                            "human_verified" if request.verification_status == "human_verified" else "unverified"
                        ),
                    }
                    if request.review_note:
                        ov_payload["review_note"] = request.review_note
                    elif request.verification_status == "human_verified":
                        ov_payload["review_note"] = "超管在公司档案中心对照原件核验确认"
                    connection.execute(
                        """INSERT INTO company_archive_card_overrides
                           (group_id, revision, source_sha256, card, reviewed_by)
                           VALUES (%s, %s, %s::sha256_hex[], %s, %s)""",
                        (entity_id, next_ov_rev, active_shas, Jsonb(ov_payload), actor_id),
                    )

            if updated_materials > 0 or "verification_status" in request.model_fields_set:
                bump_catalog_revision(connection)
                _sync_archive_targets(
                    connection,
                    self,
                    [(cat, gkey, None if gkey else anchor["material_id"])],
                    actor_id=actor_id,
                    reason="entity_card_updated",
                )
                self.db._audit(connection, "company.archive.card_updated", actor_id=actor_id)
                if "verification_status" in request.model_fields_set or "status" in request.model_fields_set:
                    notice = record_team_notification(
                        connection,
                        event_type="company.archive_card_updated",
                        severity="info",
                        title=f"档案套包已维护：{request.title or ent['title']}",
                        summary=(
                            f"更新 {updated_materials} 件关联原件"
                            + (f"；核验状态：{request.verification_status}" if request.verification_status else "")
                        ),
                        changes=[],
                        target_kind="archive_entity",
                        target_key=entity_id,
                        actor_user_id=actor_id,
                        actor_username=self._actor_username(actor, actor_id),
                        source_channel=source_channel,
                    )

            refreshed = connection.execute(
                """SELECT entity_id, group_key, category, sub_type, title, status, verification_status,
                          summary_text, contract_code, client_name, sign_year, amount_wan, person_name,
                          employment_status, dispatch_status, discipline_tags, structured_facts,
                          evidence_flags_mask, missing_flags, page_count, valid_from, valid_through,
                          from_rev, to_rev, updated_at
                     FROM archive_entities
                    WHERE entity_id = %s AND to_rev IS NULL""",
                (entity_id,),
            ).fetchone()
            payload = {
                "entity": _entity_row_view(refreshed) if refreshed else None,
                "updated_materials": updated_materials,
            }
        dispatch_webhook_async(notice)
        return payload

    def batch_verify_entities(
        self,
        actor_id,
        request: BatchVerifyEntitiesRequest,
        *,
        source_channel: str = "web",
    ):
        """Batch-mark selected archive entities as human_verified (or ai_extracted) and clean stale warnings."""
        from .archive_entities import bump_catalog_revision

        notice = None
        unique_ids = list(dict.fromkeys(request.entity_ids))
        updated_entity_ids: list[str] = []
        skipped_entities: list[str] = []
        total_updated_materials = 0
        sync_targets: list[tuple[str, str | None, str | None]] = []
        affected_titles: list[str] = []

        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)

            for entity_id in unique_ids:
                ent = connection.execute(
                    """SELECT entity_id, category, group_key, title
                         FROM archive_entities
                        WHERE entity_id = %s AND to_rev IS NULL""",
                    (entity_id,),
                ).fetchone()
                if ent is None:
                    skipped_entities.append(entity_id)
                    continue

                cat = ent["category"]
                gkey = ent["group_key"]
                if gkey:
                    peers = connection.execute(
                        _MATERIALS + """
                        WHERE v.category = %s AND v.group_key = %s
                          AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                        ORDER BY (v.availability = 'active') DESC, v.title ASC, v.material_id ASC
                        """,
                        (cat, gkey),
                    ).fetchall()
                else:
                    mid = entity_id.removeprefix("library-single-")
                    peers = connection.execute(
                        _MATERIALS + """
                        WHERE v.material_id = %s
                          AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                        """,
                        (mid,),
                    ).fetchall()
                if not peers:
                    skipped_entities.append(entity_id)
                    continue

                anchor = peers[0]
                for peer in peers:
                    values = {key: peer[key] for key in MaterialWrite.model_fields if key in peer}
                    next_facts = dict(peer.get("structured_facts") or {})
                    provenance = dict(peer.get("source_metadata") or {})
                    changed_this = False

                    if provenance.get("verification_status") != request.verification_status:
                        provenance["verification_status"] = request.verification_status
                        changed_this = True
                    if request.review_note and provenance.get("review_note") != request.review_note:
                        provenance["review_note"] = request.review_note
                        changed_this = True
                    if request.verification_status == "human_verified" and next_facts.get("remarks") is not None:
                        cleaned_rem = strip_auto_review_remarks(next_facts.get("remarks"))
                        if cleaned_rem != str(next_facts.get("remarks")).strip():
                            if cleaned_rem:
                                next_facts["remarks"] = cleaned_rem
                            else:
                                next_facts.pop("remarks", None)
                            changed_this = True

                    if not changed_this:
                        continue
                    values["structured_facts"] = next_facts
                    model = MaterialWrite.model_validate(values)
                    new_ver = peer["version"] + 1
                    self._insert_material(
                        connection, actor_id, peer["material_id"], new_ver, peer["artifact_id"],
                        model, peer["filename"], peer["format"], provenance,
                    )
                    if peer["ingest_status"] == "succeeded":
                        connection.execute(
                            """INSERT INTO material_ingest_jobs
                               (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                                finished_at, reused_from_ingest_id, result_artifact_id)
                               SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                                      clock_timestamp(), ingest_id, result_artifact_id
                               FROM material_ingest_jobs WHERE ingest_id = %s""",
                            (uuid4().hex, new_ver, actor_id, peer["ingest_id"]),
                        )
                    total_updated_materials += 1

                active_peers = sorted(
                    (p for p in peers if p["status"] == "active"),
                    key=lambda r: (r["name"], r["material_id"]),
                )
                active_shas = [p["sha256"] for p in active_peers]
                if active_shas:
                    cur_ov = connection.execute(
                        """SELECT revision FROM company_archive_card_overrides
                            WHERE group_id = %s ORDER BY revision DESC LIMIT 1""",
                        (entity_id,),
                    ).fetchone()
                    next_ov_rev = int(cur_ov["revision"]) + 1 if cur_ov else 1
                    ov_payload: dict[str, object] = {
                        "verification_status": (
                            "human_verified" if request.verification_status == "human_verified" else "unverified"
                        ),
                        "review_note": (
                            request.review_note
                            or ("超管在公司档案中心批量核定锁定" if request.verification_status == "human_verified" else "取消人工核定锁定")
                        ),
                    }
                    connection.execute(
                        """INSERT INTO company_archive_card_overrides
                           (group_id, revision, source_sha256, card, reviewed_by)
                           VALUES (%s, %s, %s::sha256_hex[], %s, %s)""",
                        (entity_id, next_ov_rev, active_shas, Jsonb(ov_payload), actor_id),
                    )

                updated_entity_ids.append(entity_id)
                affected_titles.append(ent["title"])
                sync_targets.append((cat, gkey, None if gkey else anchor["material_id"]))

            if updated_entity_ids:
                bump_catalog_revision(connection)
                _sync_archive_targets(
                    connection,
                    self,
                    sync_targets,
                    actor_id=actor_id,
                    reason="entities_batch_verified",
                )
                self.db._audit(connection, "company.archive.entities_batch_verified", actor_id=actor_id)
                sample = "、".join(affected_titles[:3]) + (
                    f" 等 {len(affected_titles)} 份" if len(affected_titles) > 3 else ""
                )
                status_zh = "已核定锁定" if request.verification_status == "human_verified" else "AI 已识别"
                notice = record_team_notification(
                    connection,
                    event_type="company.archive_entities_batch_verified",
                    severity="info",
                    title=f"已批量更新 {len(updated_entity_ids)} 份档案状态为「{status_zh}」",
                    summary=f"涉及：{sample}",
                    changes=[],
                    target_kind="archive_entity",
                    target_key=updated_entity_ids[0],
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )

        dispatch_webhook_async(notice)
        return {
            "updated_entities": len(updated_entity_ids),
            "updated_materials": total_updated_materials,
            "skipped_entities": skipped_entities,
            "verification_status": request.verification_status,
            "entity_ids": updated_entity_ids,
        }

    def upload_personnel_social_security(
        self,
        actor_id,
        group_key: str,
        incoming: IncomingFile,
        *,
        social_security_period: str,
        deactivate_previous: bool = True,
        source_note: str | None = None,
        source_channel: str = "web",
    ):
        """One-step monthly social security update: upload new proof and optionally archive old SS pages."""
        from .archive_entities import bump_catalog_revision, parse_ss_daterange

        parsed_range = parse_ss_daterange(social_security_period)
        if parsed_range is None:
            raise LibraryProblem("upload_invalid_metadata")
        _, normalized_period = parsed_range
        fmt = detect_type(incoming, OTHER_FORMATS)
        notice = None

        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            peers = connection.execute(
                _MATERIALS + """
                WHERE v.category = 'personnel_social_security' AND v.group_key = %s
                  AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                ORDER BY (v.availability = 'active') DESC, v.material_id ASC
                """,
                (group_key,),
            ).fetchall()
            if not peers:
                raise NotFound("Personnel group not found.")

            sample = peers[0]
            group_title = sample["group_title"] or group_key
            base_facts = dict(sample.get("structured_facts") or {})
            person_name = str(base_facts.get("person_name") or group_title.split("·", 1)[0]).strip()
            p_status = personnel_fields([p.get("structured_facts") or {} for p in peers])

            new_facts: dict[str, object] = {
                "person_name": person_name,
                "page_role": "社保证明",
                "has_social_security": True,
                "social_security_period": normalized_period,
            }
            for k in PERSONNEL_FIELDS:
                if p_status.get(k) is not None:
                    new_facts[k] = p_status[k]

            mat_name = f"{person_name}-社保证明({normalized_period})"[:198]
            spec = MaterialWrite(
                name=mat_name,
                category="personnel_social_security",
                status="active",
                group_key=group_key,
                group_title=group_title,
                structured_facts=new_facts,
                source_note=source_note or f"月度社保更新（覆盖 {normalized_period}）",
            )
            ref = self._publish_original(incoming, fmt, parent="company")
            artifact_id = _register(connection, "public_material", ref)
            new_material_id = uuid4().hex
            origin = {
                "basis": "authorized_upload",
                "verification_status": "human_verified",
                "note": spec.source_note,
                "monthly_ss_update": normalized_period,
            }
            self._insert_material(
                connection, actor_id, new_material_id, 1, artifact_id, spec, incoming.filename, fmt, origin
            )

            deactivated_ids: list[str] = []
            if deactivate_previous:
                for peer in peers:
                    if peer["status"] != "active":
                        continue
                    sf = peer.get("structured_facts") or {}
                    role_str = str(sf.get("page_role") or "")
                    is_cert_or_labor = bool(sf.get("certificate_name") or sf.get("has_labor_contract") or "劳动合同" in role_str or "证" in role_str and "社保" not in role_str)
                    is_ss_page = ("社保" in role_str or "参保" in role_str or bool(sf.get("social_security_period"))) and not is_cert_or_labor
                    if not is_ss_page:
                        continue
                    self._append_status_version(
                        connection, actor_id, peer, "inactive",
                        source_note=f"已被新社保证明（{normalized_period}）替代停用",
                    )
                    deactivated_ids.append(peer["material_id"])

            bump_catalog_revision(connection)
            _sync_archive_targets(
                connection,
                self,
                [("personnel_social_security", group_key, None)],
                actor_id=actor_id,
                reason="monthly_social_security_updated",
            )
            self.db._audit(connection, "company.personnel_social_security_updated", actor_id=actor_id)
            notice = record_team_notification(
                connection,
                event_type="company.personnel_ss_updated",
                severity="info",
                title=f"已更新月度社保：{person_name}（{normalized_period}）",
                summary=(
                    f"已新增最新社保证明原件"
                    + (f"，并归档停用 {len(deactivated_ids)} 件旧社保页。" if deactivated_ids else "，历史社保页继续保留。")
                ),
                changes=[{"field": "社保覆盖时段", "before": "历史记录", "after": normalized_period}],
                target_kind="personnel_group",
                target_key=group_key,
                actor_user_id=actor_id,
                actor_username=self._actor_username(actor, actor_id),
                source_channel=source_channel,
            )
            new_view = _material_view(self._material(connection, new_material_id, 1), detail=True)
        dispatch_webhook_async(notice)
        return {
            "material": new_view,
            "normalized_period": normalized_period,
            "deactivated_count": len(deactivated_ids),
            "deactivated_material_ids": deactivated_ids,
        }

    def batch_update_status(self, actor_id, request: BatchMaterialStatusRequest, *, source_channel: str = "web"):
        notice = None
        with self.db._transaction() as connection:
            actor = self._admin(connection, actor_id)
            self._company(connection, write=True)
            updated = []
            changed = False
            affected_labels: list[str] = []
            batch_targets: list[tuple[str, str | None, str | None]] = []
            for item in request.items:
                previous = self._material(connection, item.material_id)
                if previous["version"] != item.expected_version:
                    raise Conflict("The material version changed.")
                if previous["status"] == request.status and request.source_note is None:
                    updated.append(_material_view(previous))
                    continue
                version = self._append_status_version(connection, actor_id, previous, request.status,
                                                      source_note=request.source_note)
                changed = True
                batch_targets.append((previous["category"], previous["group_key"], item.material_id))
                lbl = previous["group_title"] or previous["name"]
                if lbl not in affected_labels:
                    affected_labels.append(lbl)
                updated.append(_material_view(self._material(connection, item.material_id, version)))
            self.db._audit(connection, "company.material_batch_status_changed", actor_id=actor_id)
            if changed:
                _sync_archive_targets(connection, self, batch_targets, actor_id=actor_id, reason="batch_status_changed")
                st_label = _STATUS_LABELS_ZH.get(request.status, request.status)
                sample_names = "、".join(affected_labels[:3]) + (f" 等 {len(affected_labels)} 项" if len(affected_labels) > 3 else "")
                notice = record_team_notification(
                    connection,
                    event_type="company.material_status_changed",
                    severity="warning" if request.status == "inactive" else "info",
                    title=f"批量{st_label} {len(updated)} 份公共资料",
                    summary=f"涉及：{sample_names}",
                    changes=[{"field": "状态", "before": "原状态", "after": st_label}],
                    target_kind="company_archive",
                    target_key=request.status,
                    actor_user_id=actor_id,
                    actor_username=self._actor_username(actor, actor_id),
                    source_channel=source_channel,
                )
            payload = {"updated_count": len(updated), "materials": updated}
        dispatch_webhook_async(notice)
        return payload

    def _append_status_version(self, connection, actor_id, previous, status, *, source_note=None):
        values = {key: previous[key] for key in MaterialWrite.model_fields if key in previous}
        values["status"] = status
        values = MaterialWrite.model_validate(values)
        version = previous["version"] + 1
        provenance = dict(previous["source_metadata"])
        if source_note is not None:
            provenance["note"] = source_note
        self._insert_material(connection, actor_id, previous["material_id"], version, previous["artifact_id"], values,
                              previous["filename"], previous["format"], provenance)
        if previous["ingest_status"] == "succeeded":
            connection.execute(
                """INSERT INTO material_ingest_jobs
                   (ingest_id, material_id, material_version, requested_by, status, reader_version, trace_id,
                    finished_at, reused_from_ingest_id, result_artifact_id)
                   SELECT %s, material_id, %s, %s, status, reader_version, trace_id,
                          clock_timestamp(), ingest_id, result_artifact_id
                   FROM material_ingest_jobs WHERE ingest_id = %s""",
                (uuid4().hex, version, actor_id, previous["ingest_id"]),
            )
        return version

    def queue_ingest(self, actor_id, material_id, version=None):
        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            row = self._material(connection, material_id, version)
            if row["ingest_status"] in {"queued", "running", "succeeded"}:
                return {"ingest_id": row["ingest_id"], "material_id": material_id, "material_version": row["version"],
                        "status": row["ingest_status"]}
            job = connection.execute(
                """INSERT INTO material_ingest_jobs
                   (ingest_id, material_id, material_version, requested_by, reader_version, trace_id)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING ingest_id, material_id, material_version, status""",
                (uuid4().hex, material_id, row["version"], actor_id, READER_VERSION, uuid4().hex),
            ).fetchone()
            self.db._audit(connection, "company.material_ingest_queued", actor_id=actor_id)
            return job

    def process_ingest_once(self, worker_id, *, lease_seconds=30, ocr_options=None, bind_transports=None):
        from .library_ingest import process_ingest_once

        return process_ingest_once(self, worker_id, lease_seconds, ocr_options, bind_transports)

    def add_input(self, actor_id, project_id, incoming, purpose):
        if purpose not in {"tender", "supplement"}:
            raise LibraryProblem("upload_invalid_purpose")
        format = detect_type(incoming, TENDER_FORMATS if purpose == "tender" else OTHER_FORMATS)
        with self.db._transaction() as connection:
            project = self.db._project(connection, actor_id, project_id, write=True)
            ref = self._publish_original(incoming, format, parent=f"projects/{project_id}")
            artifact_id = _register(connection, "project_input", ref, project_id)
            input_id = uuid4().hex
            connection.execute(
                """INSERT INTO project_inputs
                   (project_id, input_id, version, purpose, artifact_id, owner_user_id, original_filename, file_format)
                   VALUES (%s,%s,1,%s,%s,%s,%s,%s)""",
                (project_id, input_id, purpose, artifact_id, project["owner_user_id"], incoming.filename, format),
            )
            self.db._audit(connection, "project.input_uploaded", actor_id=actor_id, project_id=project_id)
            return self._input_view(self._input(connection, project, input_id, purpose=purpose))

    @staticmethod
    def _input_view(row):
        return {key: value for key, value in row.items() if key not in {"artifact_id", "path"}}

    @staticmethod
    def _input(connection, project, input_id, *, purpose=None):
        reference = connection.execute(
            _INPUTS + " AND i.input_id = %s AND (%s::text IS NULL OR i.purpose = %s) ORDER BY i.version DESC LIMIT 1",
            (project["project_id"], project["owner_user_id"], input_id, purpose, purpose),
        ).fetchone()
        if reference is None:
            raise NotFound()
        return reference

    def get_input(self, actor_id, project_id, input_id, *, purpose=None):
        with self.db._transaction() as connection:
            project = self.db._project(connection, actor_id, project_id)
            row = self._input(connection, project, input_id, purpose=purpose)
            return {**row, "path": str(self._checked_path(row))}

    def inputs(self, actor_id, project_id):
        with self.db._transaction() as connection:
            project = self.db._project(connection, actor_id, project_id)
            return [self._input_view(row) for row in connection.execute(_INPUTS + " ORDER BY i.created_at, i.input_id",
                                                                       (project_id, project["owner_user_id"]))]

    def _embedded_files(self, parent, *, include_content=()):
        if parent["format"] != "pdf":
            self._checked_path(parent)
            return []
        try:
            path = self.store.resolve(parent["path"])
        except ArtifactIntegrityError:
            raise LibraryProblem("source_integrity_failed") from None
        return embedded_files(path, parent_sha256=parent["sha256"], expected_size=parent["size_bytes"],
                              max_bytes=self.max_upload_bytes, temporary_root=self.temporary_root,
                              include_content=include_content)

    def input_embedded(self, actor_id, project_id, input_id, *, download_sha256=None):
        with self.db._transaction() as connection:
            project = self.db._project(connection, actor_id, project_id)
            row = self._input(connection, project, input_id, purpose="tender")
            files = self._embedded_files(row, include_content=() if download_sha256 is None else {download_sha256})
        if download_sha256 is not None:
            match = next((file for file in files if file.sha256 == download_sha256), None)
            if match is None:
                raise NotFound()
            if match.error_code is not None:
                raise LibraryProblem(match.error_code)
            return match
        return {"parent_input_id": row["input_id"], "parent_input_version": row["version"],
                "parent_sha256": row["sha256"], "items": [file.view() for file in files]}

    def _embedded_origins(self, parents, supplements, selections):
        by_id = {row["input_id"]: row for row in parents}
        by_hash = {row["sha256"]: "tender-" + row["input_id"] for row in parents}
        supplement_hashes = {row["sha256"] for row in supplements}
        if any(item.parent_input_id not in by_id for item in selections):
            raise NotFound()
        inventories = {}
        origins = []
        for selection in selections:
            parent_id = selection.parent_input_id
            parent = by_id[parent_id]
            if parent_id not in inventories:
                if parent["format"] != "pdf":
                    raise NotFound()
                inventories[parent_id] = {file.sha256: file for file in self._embedded_files(parent)}
            match = inventories[parent_id].get(selection.sha256)
            if match is None:
                raise NotFound()
            if match.error_code is not None:
                raise LibraryProblem(match.error_code)
            if match.format not in MAIN_TENDER_FORMATS:
                raise LibraryProblem("embedded_tender_format_unsupported")
            if match.sha256 in supplement_hashes:
                raise LibraryProblem("embedded_supplement_duplicate")
            origin = TenderEmbeddedOrigin(
                parent_input_id=parent_id, parent_input_version=parent["version"],
                parent_source_id="tender-" + parent_id, parent_sha256=parent["sha256"],
                child_source_id=by_hash.get(match.sha256, child_source_id(match.sha256)),
                sha256=match.sha256, filename=match.filename, aliases=list(match.aliases),
                size_bytes=match.size_bytes, format=match.format,
            )
            origins.append(origin.model_dump(mode="json"))
        return origins

    def delete_input(self, actor_id, project_id, input_id):
        with self.db._transaction() as connection:
            project = self.db._project(connection, actor_id, project_id, write=True)
            self._input(connection, project, input_id)
            if connection.execute("SELECT 1 FROM run_project_inputs WHERE project_id=%s AND input_id=%s LIMIT 1",
                                  (project_id, input_id)).fetchone():
                raise LibraryProblem("project_input_in_use")
            artifact_ids = connection.execute(
                "DELETE FROM project_inputs WHERE project_id=%s AND input_id=%s RETURNING artifact_id",
                (project_id, input_id),
            ).fetchall()
            paths = [connection.execute("DELETE FROM artifacts WHERE artifact_id=%s RETURNING path",
                                        (row["artifact_id"],)).fetchone()["path"] for row in artifact_ids]
            self.db._audit(connection, "project.input_deleted", actor_id=actor_id, project_id=project_id)
        for path in paths:
            try:
                self.store.resolve(path).unlink(missing_ok=True)
            except (ArtifactIntegrityError, OSError):
                # An orphaned file has no API identity or download route.
                continue

    def freeze_for_run(self, connection, actor_id, project_id, tender_input_id, supplement_input_ids=(), *,
                       tender_attachment_input_ids=(), tender_embedded_files=(), with_archive_cards=False,
                       pipeline="automatic", light_snapshot: bool | None = None):
        from .archive_entities import cached_page_ocr_texts, current_catalog_revision, light_snapshot_threshold

        project = self.db._project(connection, actor_id, project_id, write=True)
        input_ids = (tender_input_id, *tender_attachment_input_ids, *supplement_input_ids)
        if len(set(input_ids)) != len(input_ids):
            raise Conflict("Repeated project input.")
        tender = self._input(connection, project, tender_input_id, purpose="tender")
        if tender["format"] not in MAIN_TENDER_FORMATS:
            raise LibraryProblem("tender_main_format_invalid")
        tender_attachments = [self._input(connection, project, key, purpose="tender")
                              for key in tender_attachment_input_ids]
        semi_finished = pipeline == "semi_finished_agent"
        if not semi_finished and any(row["format"] == "xlsx" for row in tender_attachments):
            raise LibraryProblem("tender_xlsx_requires_semi_finished")
        supplements = [self._input(connection, project, key, purpose="supplement") for key in supplement_input_ids]
        used_hashes = {row["sha256"] for row in (tender, *supplements)}
        for row in tender_attachments:
            if row["sha256"] in used_hashes:
                raise LibraryProblem("tender_attachment_duplicate")
            used_hashes.add(row["sha256"])
        origins = self._embedded_origins((tender, *tender_attachments), supplements, tender_embedded_files)
        head = self._company(connection)
        profile, reference = self._profile_from_head(connection, head)
        if reference is None:
            reference = self.store.put_json(uuid4().hex, "company-profile-unset", profile)
            _register(connection, "company_profile", reference)

        frozen_catalog_rev = current_catalog_revision(connection)
        entity_count = int(connection.execute(
            "SELECT count(*) AS n FROM archive_entities WHERE to_rev IS NULL AND status = 'active'"
        ).fetchone()["n"])
        use_light = bool(light_snapshot) if light_snapshot is not None else (entity_count > light_snapshot_threshold())
        frozen_writing_habits = []
        frozen_letter_templates = []
        if semi_finished:
            from .letter_templates import load_frozen_letter_templates
            from .writing_habits import load_frozen_writing_habits

            frozen_writing_habits = load_frozen_writing_habits(connection)
            frozen_letter_templates = load_frozen_letter_templates(connection)

        if use_light:
            today_date = datetime.now(_COMPANY_TIMEZONE).date()
            expired_creds = []
            if semi_finished:
                try:
                    exp_rows = connection.execute(
                        """SELECT v.category, COALESCE(v.group_title, v.title) AS title, v.valid_through
                             FROM company_material_versions v
                            WHERE v.availability = 'active'
                              AND v.category IN ('business_license', 'qualification_certificate', 'financial_audit')
                              AND v.valid_through IS NOT NULL AND v.valid_through < %s
                              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
                            ORDER BY v.category, v.valid_through DESC""",
                        (today_date,),
                    ).fetchall()
                    seen_exp: set[tuple[str, str]] = set()
                    for er in exp_rows:
                        ek = (er["category"], str(er["title"]))
                        if ek not in seen_exp:
                            seen_exp.add(ek)
                            expired_creds.append({
                                "category": er["category"],
                                "title": str(er["title"]),
                                "valid_through": er["valid_through"].isoformat(),
                                "days_expired": (today_date - er["valid_through"]).days,
                            })
                except Exception:
                    expired_creds = []
            manifest = self._manifest(project, profile, reference, tender, tender_attachments, supplements, [],
                                      readable_supplement_formats=TENDER_FORMATS if semi_finished else MAIN_TENDER_FORMATS,
                                      archive_facts=semi_finished)
            return FrozenLibrary(
                {"manifest": manifest, **({ORIGINS_KEY: origins} if origins else {}),
                 **({"platform_writing_habits": frozen_writing_habits} if frozen_writing_habits else {}),
                 **({"platform_letter_templates": frozen_letter_templates} if frozen_letter_templates else {}),
                 **({"platform_expired_certificates": expired_creds} if expired_creds else {}),
                 "platform_library_snapshot": {
                     "snapshot_mode": "light",
                     "profile_revision": head["revision"],
                     "frozen_catalog_revision": frozen_catalog_rev,
                     "entity_count": entity_count,
                     "material_versions": [],
                 }},
                head["revision"], reference["artifact_id"], (), (tender, *tender_attachments, *supplements),
                frozen_catalog_revision=frozen_catalog_rev,
                snapshot_mode="light",
                entity_count=entity_count,
            )

        materials = connection.execute(_MATERIALS + """
            WHERE v.availability = 'active' AND
              v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
        """).fetchall()
        sub_items_by_entity: dict[str, list[dict]] = {}
        roles_by_entity: dict[str, list[dict]] = {}
        lazy_pdf_pages_by_material: dict[str, list[dict[str, str | int]]] = {}
        lazy_pdf_ocr_rows: list[dict] = []
        if semi_finished:
            try:
                sub_rows = connection.execute(
                    """SELECT entity_id, discipline_tag, title_or_summary, amount_wan, source_pages
                         FROM contract_sub_items
                        WHERE to_rev IS NULL
                        ORDER BY entity_id, position"""
                ).fetchall()
                for sr in sub_rows:
                    sub_items_by_entity.setdefault(sr["entity_id"], []).append({
                        "discipline_tag": sr.get("discipline_tag"),
                        "title_or_summary": sr["title_or_summary"],
                        "amount_wan": float(sr["amount_wan"]) if sr.get("amount_wan") is not None else None,
                        "source_pages": [int(p) for p in (sr.get("source_pages") or ()) if isinstance(p, int)],
                    })
            except Exception:
                sub_items_by_entity = {}
            try:
                role_rows = connection.execute(
                    """SELECT contract_entity_id, person_entity_id, person_name,
                              role_category, role_name, binding_status, evidence_source, source_pages
                         FROM contract_personnel_roles
                        WHERE binding_status <> 'external_ignored'
                        ORDER BY contract_entity_id, role_id"""
                ).fetchall()
                for rr in role_rows:
                    roles_by_entity.setdefault(rr["contract_entity_id"], []).append({
                        "person_entity_id": rr.get("person_entity_id"),
                        "person_name": rr["person_name"],
                        "role_category": rr.get("role_category") or "project_manager",
                        "role_name": rr["role_name"],
                        "binding_status": rr.get("binding_status") or ("confirmed" if rr.get("person_entity_id") else "unlinked"),
                        "evidence_source": rr.get("evidence_source") or "document_attested",
                        "source_pages": [int(p) for p in (rr.get("source_pages") or ()) if isinstance(p, int)],
                    })
            except Exception:
                roles_by_entity = {}
            today_date = datetime.now(_COMPANY_TIMEZONE).date()
            lazy_pdf_mats = [
                m for m in materials
                if m["format"] == "pdf"
                and m["category"] != "technical_reference"
                and not (m.get("selection") or {})
                and (not m["valid_from"] or m["valid_from"] <= today_date)
                and (not m["valid_through"] or today_date <= m["valid_through"])
            ]
            if lazy_pdf_mats:
                pdf_mids = [m["material_id"] for m in lazy_pdf_mats]
                doc_page_counts: dict[str, int] = {}
                page_meta_by_mid: dict[str, dict[int, dict]] = {}
                try:
                    for dr in connection.execute(
                        "SELECT material_id, page_count FROM archive_documents WHERE material_id = ANY(%s)",
                        (pdf_mids,),
                    ).fetchall():
                        doc_page_counts[dr["material_id"]] = max(
                            doc_page_counts.get(dr["material_id"], 0),
                            int(dr.get("page_count") or 0),
                        )
                    for pr in connection.execute(
                        """SELECT material_id, page_no, page_role, native_text
                             FROM archive_pages
                            WHERE material_id = ANY(%s) AND page_no >= 1 AND page_no <= %s
                            ORDER BY material_id, page_no""",
                        (pdf_mids, _MAX_LAZY_PDF_PAGES),
                    ).fetchall():
                        page_meta_by_mid.setdefault(pr["material_id"], {})[int(pr["page_no"])] = pr
                except Exception:
                    doc_page_counts = {}
                    page_meta_by_mid = {}
                seen_ocr_keys: set[tuple[str, int]] = set()
                for m in lazy_pdf_mats:
                    mid = m["material_id"]
                    meta_map = page_meta_by_mid.get(mid, {})
                    page_count = max(doc_page_counts.get(mid, 0), max(meta_map, default=0))
                    if page_count <= 0:
                        try:
                            import pypdfium2 as _pdfium

                            pdf_path = self.store.resolve(m["path"])
                            if pdf_path.is_file():
                                with _pdfium.PdfDocument(str(pdf_path)) as _doc:
                                    page_count = len(_doc)
                        except Exception:
                            page_count = 0
                    capped = min(page_count, _MAX_LAZY_PDF_PAGES)
                    if capped <= 0:
                        continue
                    entries: list[dict[str, str | int]] = []
                    for pno in range(1, capped + 1):
                        prow = meta_map.get(pno)
                        role = str((prow or {}).get("page_role") or "").strip()
                        entry: dict[str, str | int] = {"page": pno}
                        if role:
                            entry["page_role"] = role[:80]
                        entries.append(entry)
                        ntext = str((prow or {}).get("native_text") or "").strip()
                        if ntext and (m["sha256"], pno) not in seen_ocr_keys:
                            seen_ocr_keys.add((m["sha256"], pno))
                            lazy_pdf_ocr_rows.append({
                                "source_sha256": m["sha256"],
                                "page": pno,
                                "locator": f"pdf/page[{pno}]",
                                "provider": "archive_page_native",
                                "text": ntext[:4000],
                            })
                    lazy_pdf_pages_by_material[mid] = entries
        manifest = self._manifest(project, profile, reference, tender, tender_attachments, supplements, materials,
                                  readable_supplement_formats=TENDER_FORMATS if semi_finished else MAIN_TENDER_FORMATS,
                                  archive_facts=semi_finished,
                                  sub_items_by_entity=sub_items_by_entity or None,
                                  roles_by_entity=roles_by_entity or None,
                                  lazy_pdf_pages_by_material=lazy_pdf_pages_by_material or None)
        archive_cards = {}
        vector_binding = None
        if with_archive_cards or semi_finished:
            from .archive_index import archive_documents, archive_overrides, frozen_archive_vectors, package_hashes

            perf_shas = [r["sha256"] for r in materials if r["category"] == "performance_contract" and r["format"] == "png"]
            ocr_by_sha = cached_page_ocr_texts(connection, perf_shas) if (semi_finished and perf_shas) else None
            # Groups containing selected PDF/DOCX files or lazy-expanded PDF archives get PDF pages
            # merged into their unified group during freeze_inputs, so exclude them from pre-render
            # PNG-only frozen vectors to keep strict SHA-256 binding integrity (indexed live via PackageIndex).
            selected_doc_pairs = {
                (r["category"], r["group_key"])
                for r in materials
                if r.get("group_key") and (
                    (r["format"] in {"pdf", "docx"} and (r.get("selection") or {}))
                    or (semi_finished and r["format"] == "pdf" and r["category"] != "technical_reference")
                )
            }
            selected_doc_gids = {f"library-group-{cat}-{gkey}" for cat, gkey in selected_doc_pairs}
            mat_pair_by_eid = {
                f"library-image-{r['material_id']}-{r['version']}": (r["category"], r.get("group_key"))
                for r in materials
            }
            groups, evidence = archive_documents(
                materials,
                embedding_library=self if semi_finished and get_embedding_backend() else None,
                ocr_by_sha=ocr_by_sha or None,
            )
            archive_cards = archive_overrides(connection, package_hashes(groups, evidence))
            png_only_groups = {
                gid: grp
                for gid, grp in groups.items()
                if gid not in selected_doc_gids
                and not any(mat_pair_by_eid.get(eid) in selected_doc_pairs for eid in grp["evidence_ids"])
            }
            if semi_finished and png_only_groups and (vectors := frozen_archive_vectors(connection, png_only_groups, evidence, archive_cards)):
                ref = self.store.put_json(uuid4().hex, "archive-embeddings.private", vectors)
                vector_binding = {"path": str(self.store.resolve(ref["path"])), "sha256": ref["sha256"]}
        expired_creds: list[dict] = []
        if semi_finished:
            today_exp = datetime.now(_COMPANY_TIMEZONE).date()
            seen_exp: set[tuple[str, str]] = set()
            for m in materials:
                if (m["category"] in {"business_license", "qualification_certificate", "financial_audit"}
                        and m.get("valid_through") and m["valid_through"] < today_exp):
                    title_exp = str(m.get("group_title") or m["name"])
                    ek = (m["category"], title_exp)
                    if ek not in seen_exp:
                        seen_exp.add(ek)
                        expired_creds.append({
                            "category": m["category"],
                            "title": title_exp,
                            "valid_through": m["valid_through"].isoformat(),
                            "days_expired": (today_exp - m["valid_through"]).days,
                        })
        return FrozenLibrary(
            {"manifest": manifest, **({ORIGINS_KEY: origins} if origins else {}),
             **({"platform_archive_cards": archive_cards} if archive_cards else {}),
             **({"platform_archive_embeddings": vector_binding} if vector_binding else {}),
             **({"platform_archive_pdf_ocr": lazy_pdf_ocr_rows} if lazy_pdf_ocr_rows else {}),
             **({"platform_writing_habits": frozen_writing_habits} if frozen_writing_habits else {}),
             **({"platform_letter_templates": frozen_letter_templates} if frozen_letter_templates else {}),
             **({"platform_expired_certificates": expired_creds} if expired_creds else {}),
             "platform_library_snapshot": {
                 "snapshot_mode": "full",
                 "profile_revision": head["revision"],
                 "frozen_catalog_revision": frozen_catalog_rev,
                 "entity_count": entity_count,
                 "material_versions": [{key: row[key] for key in ("material_id", "version", "sha256", "ingest_status",
                                                                  "ingest_error_code")} for row in materials],
             }},
            head["revision"], reference["artifact_id"], tuple(materials), (tender, *tender_attachments, *supplements),
            frozen_catalog_revision=frozen_catalog_rev,
            snapshot_mode="full",
            entity_count=entity_count,
        )

    def _manifest(self, project, profile, reference, tender, tender_attachments, supplements, materials, *,
                  readable_supplement_formats, archive_facts=False, sub_items_by_entity=None,
                  roles_by_entity=None, lazy_pdf_pages_by_material=None):
        profile_id = "company-profile-" + str(profile["revision"])
        tender_id = "tender-" + tender["input_id"]
        # Freeze the stored identities under the company lock. N0 hashes every
        # original against these identities outside the creation transaction.
        sources = []
        roles = {}
        for original in (tender, *tender_attachments):
            source_id = "tender-" + original["input_id"]
            sources.append(_source(original, source_id, original["filename"], "tender", self.store.resolve(original["path"])))
            roles[source_id] = "tender"
        sources.append(_source(reference, profile_id, "公司固定档案", "manual_input", self.store.resolve(reference["path"]),
                               provenance="manual_input"))
        roles[profile_id] = "provenance_only"
        for supplement in supplements:
            source_id = "project-supplement-" + supplement["input_id"]
            sources.append(_source(supplement, source_id, supplement["filename"], "manual_input",
                                   self.store.resolve(supplement["path"]), provenance="manual_input"))
            roles[source_id] = ("project_supplement" if supplement["format"] in readable_supplement_formats
                                else "provenance_only")
        selections, attachments = [], []
        current_date = datetime.now(_COMPANY_TIMEZONE).date()
        standalone_image_entries = []
        for material in materials:
            identity = f"{material['material_id']}-{material['version']}"
            source_id = "library-" + identity
            path = self.store.resolve(material["path"])
            origin = material["source_metadata"]
            provenance = ("derived_from_bid" if origin.get("source_role") == "derived_from_bid"
                          else "user_authorized_fact")
            is_reference = material["category"] == "technical_reference"
            in_period = ((not material["valid_from"] or material["valid_from"] <= current_date)
                         and (not material["valid_through"] or current_date <= material["valid_through"]))
            source = _source(material, source_id, material["name"], "company_material", path, provenance=provenance)
            facts_summary = _structured_facts_summary(
                material.get("structured_facts"), material.get("group_title"), material.get("tags")
            )
            source["library_category"] = material["category"]
            if facts_summary:
                source["library_summary"] = facts_summary
            if archive_facts and material["structured_facts"]:
                source["library_structured_facts"] = material["structured_facts"]
            if archive_facts:
                if material.get("group_key"):
                    lgid = f"library-group-{material['category']}-{material['group_key']}"
                    source["library_group_id"] = lgid
                else:
                    lgid = f"library-single-{material['material_id']}"
                if sub_items_by_entity and (sub_items := sub_items_by_entity.get(lgid)):
                    source["library_sub_items"] = sub_items[:20]
                if roles_by_entity and (p_roles := roles_by_entity.get(lgid)):
                    source["library_personnel_roles"] = p_roles[:20]
            sources.append(source)
            if not in_period or material["format"] not in {"pdf", "docx"}:
                roles[source_id] = "provenance_only"
            else:
                roles[source_id] = "reference_bid" if is_reference else "company_material"
            if is_reference or not in_period:
                continue
            selection = material["selection"] or {}
            # The frozen matcher recognizes exact proof captions. The
            # administrator's specific licence category supplies that caption
            # independently of the display name and machine transcription.
            proof_title = _EXACT_CATEGORY_CAPTIONS.get(
                material["category"], material.get("group_title") or material["name"]
            )
            if selection and material["format"] in {"pdf", "docx"}:
                reason = "超管在资料版本中选定的原件范围"
                if facts_summary:
                    reason = (reason + " · " + facts_summary)[:290]
                selections.append({"selection_id": "library-proof-" + identity, "source_id": source_id,
                                   "source_sha256": material["sha256"], "title": proof_title,
                                   "format": "pdf_pages" if material["format"] == "pdf" else "docx_images",
                                   "selection_reason": reason, **selection})
            elif archive_facts and material["format"] == "pdf" and not selection:
                lazy_pages = (lazy_pdf_pages_by_material or {}).get(material["material_id"])
                if lazy_pages is None and path.is_file():
                    try:
                        import pypdfium2 as _pdfium

                        with _pdfium.PdfDocument(str(path)) as _doc:
                            cnt = min(len(_doc), _MAX_LAZY_PDF_PAGES)
                        lazy_pages = [{"page": pno} for pno in range(1, cnt + 1)]
                    except Exception:
                        lazy_pages = []
                if lazy_pages:
                    source["library_lazy_pdf_pages"] = lazy_pages
                    source.setdefault("library_group_id", lgid)
            if material["format"] in {"png", "jpeg"} and not (selection.get("crop_box_normalized")
                                                             or selection.get("rotate_clockwise")):
                standalone_image_entries.append((material, identity, source_id, path, proof_title, facts_summary))

        # Group multi-image company materials that share (category, group_key)
        # into one ordered proof bundle so N3 keeps full packs together and
        # stays well within semantic catalog bounds.
        grouped_images: dict[tuple[str, str], list] = {}
        single_images = []
        for entry in standalone_image_entries:
            material = entry[0]
            if material.get("group_key"):
                grouped_images.setdefault((material["category"], material["group_key"]), []).append(entry)
            else:
                single_images.append(entry)
        grouped_origins = (
            {"bulk_archive_ingest", "archive_assistant_intake", "contract_drive_sync", "standalone_audit_harvest"}
            if archive_facts else {"bulk_archive_ingest"}
        )
        selected_doc_pairs = {
            (m["category"], m["group_key"])
            for m in materials
            if m.get("group_key") and m["category"] != "technical_reference"
            and ((not m["valid_from"] or m["valid_from"] <= current_date)
                 and (not m["valid_through"] or current_date <= m["valid_through"]))
            and (
                (m["format"] in {"pdf", "docx"} and (m["selection"] or {}))
                or (archive_facts and m["format"] == "pdf")
            )
        }
        source_by_id = {s["source_id"]: s for s in sources}
        for (cat, gkey), entries in sorted(grouped_images.items()):
            if (len(entries) == 1
                    and entries[0][0]["source_metadata"].get("basis") not in grouped_origins
                    and (cat, gkey) not in selected_doc_pairs):
                # Keep attachment/proof group_id aligned with archive_documents() and company_archive_embeddings,
                # which index non-bulk single-image rows under library-image-<material_id>-<version>.
                source_by_id[entries[0][2]].pop("library_group_id", None)
                single_images.append(entries[0])
                continue
            entries.sort(key=lambda item: (item[0]["name"], item[1]))
            bundle_id = f"library-group-{cat}-{gkey}"
            bundle_title = _EXACT_CATEGORY_CAPTIONS.get(
                cat, entries[0][0].get("group_title") or entries[0][0]["name"]
            )
            merged_facts: dict = {}
            merged_tags: list[str] = []
            for entry in entries:
                for fk, fv in (entry[0].get("structured_facts") or {}).items():
                    merged_facts.setdefault(fk, fv)
                for tag in entry[0].get("tags") or []:
                    if tag not in merged_tags:
                        merged_tags.append(tag)
            summary = _structured_facts_summary(merged_facts, entries[0][0].get("group_title"), merged_tags)
            total_pages = len(entries)
            for page_idx, (material, identity, source_id, path, _, item_summary) in enumerate(entries, 1):
                desc = f"固定资料库成套原件图像（第{page_idx}/{total_pages}页：{material['name']}）。"
                detail_text = item_summary if material["source_metadata"].get("basis") == "bulk_archive_ingest" else (
                    summary or item_summary
                )
                if detail_text:
                    desc = (desc + " " + detail_text)[:360]
                attachments.append({
                    "attachment_id": "library-image-" + identity, "section_id": "unassigned",
                    "title": bundle_title, "path": str(path), "sha256": material["sha256"],
                    "source_refs": [source_id], "requirement_refs": ["unassigned"],
                    "description": desc, "bundle_id": bundle_id,
                    "page_index": page_idx, "page_count": total_pages,
                })
        for material, identity, source_id, path, proof_title, facts_summary in single_images:
            desc = "固定资料库选用的原件图像。"
            if facts_summary:
                desc = (desc + " " + facts_summary)[:360]
            attachments.append({"attachment_id": "library-image-" + identity, "section_id": "unassigned",
                                "title": proof_title, "path": str(path), "sha256": material["sha256"],
                                "source_refs": [source_id], "requirement_refs": ["unassigned"],
                                "description": desc})
        facts = [{"fact_id": "profile-" + key, "label": PROFILE_LABELS[key], "value": value, "source_refs": [profile_id]}
                 for key, value in profile["fields"].items()]
        model = IntakeManifest.model_validate({
            "project": {"project_id": project["project_id"], "name": project["name"], "source_refs": [tender_id]},
            "company": {"company_id": "fixed-company", "name": profile["fields"].get("company_name", "【待补公司名称】"),
                        "source_refs": [profile_id]},
            "preparation_note": "项目原件和启用的公司资料取自平台冻结快照。机器转录和资料候选仍待人工核对。",
            "sources": sources, "source_roles": roles, "evidence_selections": selections,
            "facts": facts, "attachments": attachments,
        })
        return model.model_dump(mode="json")

    @staticmethod
    def inherit_run(connection, project_id, parent_id, run_id, extra_input_ids=()):
        connection.execute(
            """INSERT INTO run_company_snapshots (project_id, run_id, profile_revision, profile_artifact_id)
               SELECT project_id, %s, profile_revision, profile_artifact_id
               FROM run_company_snapshots WHERE project_id = %s AND run_id = %s""",
            (run_id, project_id, parent_id),
        )
        connection.execute(
            """INSERT INTO run_archive_revisions
               (run_id, project_id, frozen_catalog_revision, profile_revision, snapshot_mode, entity_count)
               SELECT %s, project_id, frozen_catalog_revision, profile_revision, snapshot_mode, entity_count
               FROM run_archive_revisions WHERE project_id = %s AND run_id = %s
               ON CONFLICT (run_id) DO NOTHING""",
            (run_id, project_id, parent_id),
        )
        connection.execute(
            """INSERT INTO run_company_materials
               (run_id, material_id, material_version, artifact_id, ingest_id, ingest_artifact_id)
               SELECT %s, material_id, material_version, artifact_id, ingest_id, ingest_artifact_id
               FROM run_company_materials WHERE run_id = %s""",
            (run_id, parent_id),
        )
        connection.execute(
            """INSERT INTO run_project_inputs (project_id, run_id, input_id, input_version, artifact_id)
               SELECT project_id, %s, input_id, input_version, artifact_id
               FROM run_project_inputs WHERE project_id = %s AND run_id = %s""",
            (run_id, project_id, parent_id),
        )
        if extra_input_ids:
            project = connection.execute("SELECT * FROM projects WHERE project_id = %s AND deleted_at IS NULL", (project_id,)).fetchone()
            for input_id in extra_input_ids:
                row = Library._input(connection, project, input_id, purpose="supplement")
                _bind_input(connection, project_id, run_id, row)


# Keep the CLI-facing import with the library service contract.
def import_company_snapshot(library, actor_id, manifest_path, source_root):
    from .library_import import import_company_snapshot

    return import_company_snapshot(library, actor_id, manifest_path, source_root)
