"""Controlled field review for selected proof images.

A reviewer may read specific fields from a frozen proof image (contract scope,
signing date, acceptance conclusion, seal date, historical person).  Those
readings are not company facts by themselves: they are attached-but-pending
evidence that must stay tied to the image hash and the original source.  This
module validates that record and turns it into evaluation facts and three
operator states:

* ``attached_pending`` — the image is in this bid, the field is readable, and
  the original still needs identity/date confirmation;
* ``absent_in_frozen_package`` — the required document (for example an invoice)
  is not part of this frozen package;
* ``operator_decision`` — a bid-specific choice that no historical image can
  make (for example the proposed project manager).

No project name, date or person is hardcoded here; every value comes from the
validated record and its image hash.
"""

from __future__ import annotations

import re
from datetime import date

FIELD_REVIEW_VERSION = "material-field-review-v1"
STATES = ("attached_pending", "absent_in_frozen_package", "operator_decision")
_STATE_LABELS = {"attached_pending": "已附待核", "absent_in_frozen_package": "本冻结包未附",
                 "operator_decision": "本标需经办决定"}
_FIELD_KINDS = ("contract_scope", "contract_date", "contract_amount_or_invoice", "acceptance_content",
                "acceptance_issuer", "historical_person")


class FieldReviewError(ValueError):
    """The controlled field review record is incomplete or inconsistent."""


def _field_kind(label: str) -> str | None:
    text = re.sub(r"\s+", "", label or "")
    if "业务范围" in text or "工作内容" in text:
        return "contract_scope"
    if "签订日期" in text or "合同日期" in text:
        return "contract_date"
    if "金额" in text or "开票" in text or "发票" in text:
        return "contract_amount_or_invoice"
    if "验收内容" in text or "验收结论" in text:
        return "acceptance_content"
    if "出具单位" in text or "落款" in text:
        return "acceptance_issuer"
    if "人员" in text or "项目经理" in text:
        return "historical_person"
    return None


def validate(record: dict) -> dict:
    """Validate one review receipt and normalise its fields and states."""
    if not isinstance(record, dict):
        raise FieldReviewError("field review must be an object")
    images = {}
    for item in record.get("来源", {}).values():
        for image in item.get("图片", ()):
            digest = str(image.get("sha256", "")).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise FieldReviewError("each reviewed image needs a SHA-256")
            images[digest] = {"page": image.get("页"), "sha256": digest,
                              "sources": list(image.get("来源引用", ()))}
    if not images:
        raise FieldReviewError("field review has no image identity")
    fields = []
    for item in record.get("已目视确认", ()):
        kind = _field_kind(str(item.get("字段", "")))
        if kind is None:
            raise FieldReviewError(f"unknown field label: {item.get('字段')}")
        page = item.get("页")
        if not any(image["page"] == page for image in images.values()):
            raise FieldReviewError(f"field page {page} is not a reviewed image")
        value = str(item.get("值", "")).strip()
        if not value:
            raise FieldReviewError("reviewed field value is empty")
        fields.append({"kind": kind, "label": str(item["字段"]), "page": page, "value": value})
    states = []
    for item in record.get("分别办理", ()):
        state = str(item.get("状态", ""))
        if state not in _STATE_LABELS.values():
            raise FieldReviewError(f"unknown disposition: {state}")
        states.append({"state": next(key for key, label in _STATE_LABELS.items() if label == state),
                       "label": state, "action": str(item.get("事项", "")).strip()})
    return {"schema_version": FIELD_REVIEW_VERSION, "images": images, "fields": fields, "states": states,
            "scope_note": str(record.get("校验范围", ""))}


def facts(review: dict, image_hashes) -> dict:
    """Facts usable by the condition evaluator, limited to matched images."""
    digests = [digest for digest in image_hashes if digest in review["images"]]
    if not digests:
        return {}
    pages = {review["images"][digest]["page"] for digest in digests}
    matched = [field for field in review["fields"] if field["page"] in pages]
    if not matched:
        return {}
    values = {field["kind"]: field["value"] for field in matched}
    result = {}
    if scope := values.get("contract_scope"):
        result["scope"] = scope
        result["labels"] = scope
    if signed := values.get("contract_date"):
        if match := re.search(r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", signed):
            try:
                result["contract_date"] = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
                result["year"] = int(match[1])
            except ValueError:
                pass
    if "acceptance_content" in values or "acceptance_issuer" in values:
        details = []
        content = values.get("acceptance_content", "")
        issuer = values.get("acceptance_issuer", "")
        details.append("内容")
        if "验收" in content or "结论" in content:
            details.append("结论")
        if "单位" in issuer or "盖章" in issuer:
            details.append("验收单位及人员")
        acceptance_date = None
        if match := re.search(r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", issuer):
            try:
                acceptance_date = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
            except ValueError:
                acceptance_date = None
        if acceptance_date:
            details.append("时间")
            result["acceptance_date"] = True
            result["acceptance_date_value"] = acceptance_date
        result["acceptance"] = True
        result["acceptance_details"] = list(dict.fromkeys(details))
    if person := values.get("historical_person"):
        match = re.search(r"(?:载|为|姓名[:：]?|人员[:：]?)\s*([\u4e00-\u9fff]{2,4})", person)
        if match is None:
            match = re.search(r"[\u4e00-\u9fff]{2,4}", re.sub(r"项目经理|项目负责人|负责人", "", person))
        if match:
            result["historical_person"] = match[1] if match.lastindex else match[0]
    result["field_values"] = values
    result["field_review"] = {"fields": matched, "states": review["states"],
                              "scope_note": review.get("scope_note", "")}
    return result


def state_lines(review: dict) -> list[str]:
    """Operator-facing three-state lines for appendix and checklist."""
    lines = []
    for item in review["states"]:
        lines.append(f"{item['label']}：{item['action']}")
    return lines
