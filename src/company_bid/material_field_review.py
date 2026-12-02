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

FIELD_REVIEW_VERSION = "material-field-review-v4"
STATES = ("attached_pending", "absent_in_frozen_package", "operator_decision")
_STATE_LABELS = {"attached_pending": "已附待核", "absent_in_frozen_package": "本冻结包未附",
                 "operator_decision": "本标需经办决定"}
# A page role is a judgement about one frozen image, not a property of the file
# name.  The tender asks for a “contract cover page”; whether the attached page
# can serve as that page is exactly the point a reviewer must confirm.
ROLE_CONFIRMED = "confirmed"
ROLE_PENDING = "pending"
ROLE_REJECTED = "rejected"
_ROLE_STATUS = {"可作该页角色": ROLE_CONFIRMED, "可作该页": ROLE_CONFIRMED, "确认": ROLE_CONFIRMED,
                "待核": ROLE_PENDING, "不作该页角色": ROLE_REJECTED, "不作该页": ROLE_REJECTED,
                "排除": ROLE_REJECTED}
_ROLE_LABELS = {
    "cover": ("合同首页", "合同封面", "合同正文首页"),
    "scope": ("服务或承包范围页", "服务范围页", "承包范围页", "委托范围页", "范围页"),
    "main_content": ("合同主要内容相关页", "主要内容相关页", "合同主要内容页"),
    "signature": ("合同签署页", "签署页", "合同盖章页", "交易双方盖章页"),
}
_ROLE_KIND = {label: kind for kind, labels in _ROLE_LABELS.items() for label in labels}
ROLE_NAMES = {"cover": "合同首页", "scope": "服务或承包范围页", "main_content": "合同主要内容相关页",
              "signature": "合同签署页"}


class FieldReviewError(ValueError):
    """The controlled field review record is incomplete or inconsistent."""


def _field_kind(label: str) -> str | None:
    text = re.sub(r"\s+", "", label or "")
    if "出具单位" in text or "落款" in text or re.search(r"验收.*出具(?:的)?(?:日期|时间)", text):
        return "acceptance_issuer"
    if "验收" in text:
        if re.search(r"签署|签字|签订", text) and re.search(r"时间|日期|(?:签署|签字|签订)(?:之)?日", text):
            return "acceptance_signed_date"
        if "单位" in text and "人员" in text:
            return "acceptance_units_and_people"
        if "单位" in text:
            return "acceptance_unit"
        if "人员" in text or "参与人" in text:
            return "acceptance_people"
        if "内容" in text and "结论" in text:
            return "acceptance_content_and_conclusion"
        if "内容" in text:
            return "acceptance_content"
        if "结论" in text:
            return "acceptance_conclusion"
        if re.search(r"时间|日期|(?:事件|验收)日$", text):
            return "acceptance_event_date"
    if "业务范围" in text or "工作内容" in text:
        return "contract_scope"
    if "签订日期" in text or "合同日期" in text:
        return "contract_date"
    if "金额" in text or "开票" in text or "发票" in text:
        return "contract_amount_or_invoice"
    if "人员" in text or "项目经理" in text:
        return "historical_person"
    return None


def _reviewed_image(row, images):
    page, digest = row.get("页"), _image_hash(row)
    owners = [image for image in images.values()
              if type(page) is int and image["page"] == page and (not digest or image["sha256"] == digest)]
    if len(owners) != 1:
        raise FieldReviewError(f"reviewed page {page} does not identify one image")
    return owners[0]


def _image_hash(row):
    return str(row.get("图片sha256", row.get("sha256", ""))).strip().lower()


def _review_rows(container, key):
    rows = container.get(key, ())
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        raise FieldReviewError(f"{key} must contain review row objects")
    return rows


def _top_level_scopes(row, sections, *, field):
    if scope := row.get("来源段"):
        if not isinstance(scope, str) or scope not in sections:
            raise FieldReviewError(f"unknown review source scope: {scope}")
        return [sections[scope]]
    if field and _image_hash(row):
        scopes = [section for section in sections.values() if _image_hash(row) in section["images"]]
        if len(scopes) != 1:
            raise FieldReviewError("reviewed image needs an unambiguous source scope")
        return scopes
    # Legacy positional rows may list alternate run identities for the same
    # ordered images. A different page order changes the identity of the row.
    page_images = {frozenset((image["page"], image["sha256"]) for image in section["images"].values())
                   for section in sections.values()}
    if len(page_images) != 1:
        raise FieldReviewError("multigroup receipt needs a source scope for each top-level review row")
    return sections.values()


def _append_field(section, row):
    image = _reviewed_image(row, section["images"])
    label = str(row.get("字段", ""))
    if (kind := _field_kind(label)) is None:
        raise FieldReviewError(f"unknown field label: {label}")
    value = row.get("值")
    if not isinstance(value, str) or not value.strip():
        raise FieldReviewError("reviewed field value is empty")
    section["fields"].append({"kind": kind, "label": label, "page": image["page"],
                              "image_sha256": image["sha256"], "value": value.strip()})


def _append_state(section, row):
    state = str(row.get("状态", ""))
    if state not in _STATE_LABELS.values():
        raise FieldReviewError(f"unknown disposition: {state}")
    action = row.get("事项")
    if not isinstance(action, str) or not action.strip():
        raise FieldReviewError("reviewed disposition action is empty")
    section["states"].append({"state": next(key for key, label in _STATE_LABELS.items() if label == state),
                              "label": state, "action": action.strip()})


def validate(record: dict) -> dict:
    """Validate grouped review rows, including legacy single-group receipts.

    Each source may carry its own ``已目视确认`` and ``分别办理`` rows. A top-level
    row may name ``来源段`` and a field may also name ``图片sha256``. The image
    must be on the stated page of the selected section.
    """
    if not isinstance(record, dict):
        raise FieldReviewError("field review must be an object")
    raw_sections = record.get("来源")
    if not isinstance(raw_sections, dict) or not raw_sections:
        raise FieldReviewError("field review has no source scope")
    sections = {}
    for scope, item in raw_sections.items():
        if not isinstance(item, dict):
            raise FieldReviewError("each source scope must be an object")
        parent_run = str(item.get("父run", "")).strip()
        n5_sha = str(item.get("N5产物sha256", "")).strip().lower()
        if not parent_run or not re.fullmatch(r"[0-9a-f]{64}", n5_sha):
            raise FieldReviewError("each source scope needs its parent run and N5 hash")
        images = {}
        for image in _review_rows(item, "图片"):
            digest = str(image.get("sha256", "")).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise FieldReviewError("each reviewed image needs a SHA-256")
            page = image.get("页")
            if type(page) is not int or page < 1:
                raise FieldReviewError("each reviewed image needs a page number")
            refs = image.get("来源引用", ())
            if (not isinstance(refs, (list, tuple)) or not refs or
                    any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
                raise FieldReviewError("each reviewed image needs its source references")
            if digest in images:
                raise FieldReviewError("two images of one scope share a hash")
            images[digest] = {"page": page, "sha256": digest, "sources": list(refs),
                              "path": str(image.get("原图", ""))}
        if not images:
            raise FieldReviewError("field review has no image identity")
        pages = [image["page"] for image in images.values()]
        if len(pages) != len(set(pages)):
            raise FieldReviewError("two images of one scope share a page")
        section = {"scope": scope, "parent_run": parent_run, "n5_sha256": n5_sha,
                   "group_title": str(item.get("材料组", "")).strip(),
                   "images": images, "fields": [], "roles": [], "states": []}
        sections[scope] = section
        for item_role in _review_rows(item, "页面角色"):
            if item_role.get("来源段", scope) != scope:
                raise FieldReviewError("page role points outside its source scope")
            image = _reviewed_image(item_role, images)
            label = re.sub(r"\s+", "", str(item_role.get("角色", "")))
            kind = _ROLE_KIND.get(label)
            if kind is None:
                raise FieldReviewError(f"unknown page role: {item_role.get('角色')}")
            status = _ROLE_STATUS.get(re.sub(r"\s+", "", str(item_role.get("结论", ""))))
            if status is None:
                raise FieldReviewError(f"unknown page role conclusion: {item_role.get('结论')}")
            section["roles"].append({"kind": kind, "label": ROLE_NAMES[kind], "page": image["page"],
                                     "status": status, "image_sha256": image["sha256"],
                                     "note": str(item_role.get("说明", "")).strip()})
        for key, append in (("已目视确认", _append_field), ("分别办理", _append_state)):
            for row in _review_rows(item, key):
                if row.get("来源段", scope) != scope:
                    raise FieldReviewError("review row points outside its source scope")
                append(section, row)
    for key, append in (("已目视确认", _append_field), ("分别办理", _append_state)):
        for row in _review_rows(record, key):
            for section in _top_level_scopes(row, sections, field=key == "已目视确认"):
                append(section, row)
    return {"schema_version": FIELD_REVIEW_VERSION, "sections": list(sections.values()),
            "scope_note": str(record.get("校验范围", ""))}


def section_for_images(review: dict, image_hashes) -> dict | None:
    """Return the one scope whose images are exactly the supplied set."""
    wanted = {digest.lower() for digest in image_hashes}
    for section in review["sections"]:
        if set(section["images"]) == wanted:
            return section
    return None


def section_pages_bound(section: dict, pages, sources) -> bool:
    """Whether every reviewed image sits on the page its hash occupies in the group.

    The reviewer numbers the frozen pages.  Swapping two page numbers in one
    receipt would otherwise move a page role (for example “contract cover”) onto
    the other image, so the receipt is bound to the group's actual page order and
    not only to the set of image hashes.
    """
    by_page = {}
    for page in pages:
        for ref in page.get("source_refs", ()):
            if ref in sources and sources[ref].sha256 == page.get("image_sha256", sources[ref].sha256):
                by_page.setdefault((page.get("page_index"), sources[ref].sha256), set()).add(ref)
    if not by_page:
        return False
    for digest, image in section["images"].items():
        if not set(image["sources"]).issubset(by_page.get((image["page"], digest), set())):
            return False
    return True


def reviewed_date(values):
    """Read the unique valid calendar day from a set of original field readings."""
    days = set()
    for value in values:
        for match in re.finditer(r"(?<!\d)((?:19|20)\d{2})\s*[-年./]\s*(\d{1,2})\s*[-月./]\s*(\d{1,2})(?!\d)", value):
            try:
                days.add(date(int(match[1]), int(match[2]), int(match[3])).isoformat())
            except ValueError:
                continue
    return next(iter(days)) if len(days) == 1 else None


def facts(review: dict, image_hashes, *, section: dict | None = None) -> dict:
    """Facts from the scope whose images exactly match the supplied hashes.

    ``section`` is the exact scope the caller already verified for parent run,
    N5 checkpoint hash, source hash and page order.  Re-resolving the scope from
    the image set alone would return the first section showing those images, so
    an invalid copy ordered before the valid one could still supply its page
    role and fields.  When the verified section is supplied it is the only one
    consulted; the image set is used only to cross-check the identity.
    """
    if section is None:
        section = section_for_images(review, image_hashes)
    elif set(section["images"]) != {digest.lower() for digest in image_hashes}:
        return {}
    if section is None:
        return {}
    values = {field["kind"]: field["value"] for field in section["fields"]}
    decisions = {}
    for role in section.get("roles", ()):
        decisions.setdefault(role["page"], {}).setdefault("roles", {})[role["kind"]] = {
            "status": role["status"], "label": role["label"], "note": role["note"]}
    # A reviewer may confirm page roles without reading any field.  That
    # judgement is still the review's whole content and must reach the
    # evaluation instead of being dropped as “no facts”.
    if not values and not decisions and not section.get("states"):
        return {}
    result = {}
    if scope := values.get("contract_scope"):
        result["scope"] = scope
        result["labels"] = scope
    if signed := reviewed_date(field["value"] for field in section["fields"] if field["kind"] == "contract_date"):
        result["contract_date"] = signed
        result["year"] = int(signed[:4])
    if any(kind.startswith("acceptance_") for kind in values):
        details = []
        if "acceptance_units_and_people" in values or {"acceptance_unit", "acceptance_people"} <= values.keys():
            details.append("验收单位及人员")
        if "acceptance_content" in values or "acceptance_content_and_conclusion" in values:
            details.append("内容")
        if "acceptance_conclusion" in values or "acceptance_content_and_conclusion" in values:
            details.append("结论")
        if event := reviewed_date(field["value"] for field in section["fields"]
                                   if field["kind"] == "acceptance_event_date" or
                                   (field["kind"] == "acceptance_content_and_conclusion" and
                                    re.search(r"时间|日期", field["label"]))):
            result["acceptance_event_date"] = event
            details.append("时间")
        if re.search(r"单位|盖章|印章", values.get("acceptance_issuer", "")):
            details.append("出具单位")
        if issuer := reviewed_date(field["value"] for field in section["fields"]
                                    if field["kind"] == "acceptance_issuer"):
            result["acceptance_issuer_date"] = issuer
        result["acceptance"] = True
        result["acceptance_details"] = details
    # Only an explicit acceptance-signing date can satisfy the tender's
    # “acceptance signing time” basis; the issuer's letter date does not.
    if signed_date := reviewed_date(field["value"] for field in section["fields"]
                                     if field["kind"] == "acceptance_signed_date"):
        result["acceptance_date"] = True
        result["acceptance_date_value"] = signed_date
    if person := values.get("historical_person"):
        match = re.search(r"(?:载|为|姓名[:：]?|人员[:：]?)\s*([\u4e00-\u9fff]{2,4})", person)
        if match:
            result["historical_person"] = match[1]
    result["role_decisions"] = decisions
    result["field_values"] = values
    result["field_review"] = {"fields": section["fields"], "states": section["states"],
                              "roles": section.get("roles", ()), "scope_note": review.get("scope_note", "")}
    return result


def apply_page_roles(pages: list[dict], role_decisions: dict) -> list[dict]:
    """Apply reviewed page-role decisions to the group's page labels.

    A ``pending`` role is not a satisfied page: the attached image may still be
    usable, but the tender's named page is unconfirmed, so the role is removed
    and the page keeps the doubt for the operator-facing explanation. A
    ``rejected`` role is removed silently; a ``confirmed`` role is added.
    """
    if not role_decisions:
        return pages
    updated = []
    for page in pages:
        decided = (role_decisions.get(page.get("page_index")) or {}).get("roles") or {}
        roles = set(page.get("roles") or ())
        pending = dict(page.get("pending_roles") or {})
        for kind, decision in decided.items():
            if decision["status"] == ROLE_CONFIRMED:
                roles.add(kind)
                pending.pop(kind, None)
            elif decision["status"] == ROLE_PENDING:
                roles.discard(kind)
                pending[kind] = decision.get("note", "")
            else:
                roles.discard(kind)
                pending.pop(kind, None)
        updated.append({**page, "roles": sorted(roles), "pending_roles": pending})
    return updated


def role_note(pages: list[dict], kind: str) -> str:
    """The reviewer's note for a doubted page role, if any page carries one."""
    notes = [note for page in pages for role, note in (page.get("pending_roles") or {}).items() if role == kind]
    return notes[0] if notes else ""


def state_lines(review: dict) -> list[str]:
    """Operator-facing three-state lines for appendix and checklist."""
    return [f"{item['label']}：{item['action']}"
            for section in review["sections"] for item in section["states"]]
