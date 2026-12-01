"""Controlled field review for selected proof images.

A reviewer may read specific fields from a frozen proof image (contract scope,
signing date, acceptance conclusion, seal date, historical person).  Those
readings are not company facts by themselves: they are attached-but-pending
evidence that must stay tied to the image hash and the original source.  A
record is accepted only when every source section carries its parent run and
N5 identity, every image has a hash and source references, and every reviewed
field belongs to exactly one image of that section.

The three operator states are deliberately separate:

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

FIELD_REVIEW_VERSION = "material-field-review-v2"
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
    """Validate the whole receipt and normalise each scoped section."""
    if not isinstance(record, dict):
        raise FieldReviewError("field review must be an object")
    sections = []
    for scope, item in (record.get("来源") or {}).items():
        if not isinstance(item, dict):
            raise FieldReviewError("each source scope must be an object")
        parent_run = str(item.get("父run", "")).strip()
        n5_sha = str(item.get("N5产物sha256", "")).strip().lower()
        if not parent_run or not re.fullmatch(r"[0-9a-f]{64}", n5_sha):
            raise FieldReviewError("each source scope needs its parent run and N5 hash")
        images = {}
        for image in item.get("图片", ()):
            digest = str(image.get("sha256", "")).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise FieldReviewError("each reviewed image needs a SHA-256")
            page = image.get("页")
            if not isinstance(page, int):
                raise FieldReviewError("each reviewed image needs a page number")
            refs = [str(ref) for ref in image.get("来源引用", ()) if str(ref).strip()]
            if not refs:
                raise FieldReviewError("each reviewed image needs its source references")
            images[digest] = {"page": page, "sha256": digest, "sources": refs,
                              "path": str(image.get("原图", ""))}
        if not images:
            raise FieldReviewError("field review has no image identity")
        pages = [image["page"] for image in images.values()]
        if len(pages) != len(set(pages)):
            raise FieldReviewError("two images of one scope share a page")
        fields = []
        for item_field in record.get("已目视确认", ()):
            kind = _field_kind(str(item_field.get("字段", "")))
            if kind is None:
                raise FieldReviewError(f"unknown field label: {item_field.get('字段')}")
            page = item_field.get("页")
            owners = [digest for digest, image in images.items() if image["page"] == page]
            if len(owners) != 1:
                raise FieldReviewError(f"field page {page} does not identify one image")
            value = str(item_field.get("值", "")).strip()
            if not value:
                raise FieldReviewError("reviewed field value is empty")
            fields.append({"kind": kind, "label": str(item_field["字段"]), "page": page,
                           "image_sha256": owners[0], "value": value})
        states = []
        for item_state in record.get("分别办理", ()):
            state = str(item_state.get("状态", ""))
            if state not in _STATE_LABELS.values():
                raise FieldReviewError(f"unknown disposition: {state}")
            states.append({"state": next(key for key, label in _STATE_LABELS.items() if label == state),
                           "label": state, "action": str(item_state.get("事项", "")).strip()})
        sections.append({"scope": str(scope), "parent_run": parent_run, "n5_sha256": n5_sha,
                         "images": images, "fields": fields, "states": states})
    if not sections:
        raise FieldReviewError("field review has no source scope")
    return {"schema_version": FIELD_REVIEW_VERSION, "sections": sections,
            "scope_note": str(record.get("校验范围", ""))}


def section_for_images(review: dict, image_hashes) -> dict | None:
    """Return the one scope whose images are exactly the supplied set."""
    wanted = {digest.lower() for digest in image_hashes}
    for section in review["sections"]:
        if set(section["images"]) == wanted:
            return section
    return None


def facts(review: dict, image_hashes) -> dict:
    """Facts from the scope whose images exactly match the supplied hashes."""
    section = section_for_images(review, image_hashes)
    if section is None:
        return {}
    values = {field["kind"]: field["value"] for field in section["fields"]}
    if not values:
        return {}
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
        if content:
            details.append("内容")
            if "验收" in content or "结论" in content:
                details.append("结论")
        # The seal and its date are readable, but the participant identity and
        # whether that date is the required acceptance signing date stay open.
        if issuer and ("单位" in issuer or "盖章" in issuer):
            details.append("出具单位")
        if match := re.search(r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", issuer):
            try:
                result["acceptance_date_value"] = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
            except ValueError:
                pass
        result["acceptance"] = True
        result["acceptance_details"] = list(dict.fromkeys(details))
    if person := values.get("historical_person"):
        match = re.search(r"(?:载|为|姓名[:：]?|人员[:：]?)\s*([\u4e00-\u9fff]{2,4})", person)
        if match:
            result["historical_person"] = match[1]
    result["field_values"] = values
    result["field_review"] = {"fields": section["fields"], "states": section["states"],
                              "scope_note": review.get("scope_note", "")}
    return result


def state_lines(review: dict) -> list[str]:
    """Operator-facing three-state lines for appendix and checklist."""
    return [f"{item['label']}：{item['action']}"
            for section in review["sections"] for item in section["states"]]
