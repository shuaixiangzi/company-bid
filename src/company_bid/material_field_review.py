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

FIELD_REVIEW_VERSION = "material-field-review-v3"
STATES = ("attached_pending", "absent_in_frozen_package", "operator_decision")
_STATE_LABELS = {"attached_pending": "已附待核", "absent_in_frozen_package": "本冻结包未附",
                 "operator_decision": "本标需经办决定"}
_FIELD_KINDS = ("contract_scope", "contract_date", "contract_amount_or_invoice", "acceptance_content",
                "acceptance_issuer", "acceptance_signed_date", "historical_person")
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
    if "业务范围" in text or "工作内容" in text:
        return "contract_scope"
    # The acceptance signing date is the date the tender's period condition can
    # use as its basis.  It is not the seal date of the issuer's letter and not
    # the contract signing date, so it stays its own field.
    if "验收" in text and ("签署" in text or "签字" in text or "签订" in text):
        return "acceptance_signed_date"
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
        roles = []
        for item_role in item.get("页面角色", ()):
            page = item_role.get("页")
            owners = [digest for digest, image in images.items() if image["page"] == page]
            if len(owners) != 1:
                raise FieldReviewError(f"page role {page} does not identify one image")
            label = re.sub(r"\s+", "", str(item_role.get("角色", "")))
            kind = _ROLE_KIND.get(label)
            if kind is None:
                raise FieldReviewError(f"unknown page role: {item_role.get('角色')}")
            status = _ROLE_STATUS.get(re.sub(r"\s+", "", str(item_role.get("结论", ""))))
            if status is None:
                raise FieldReviewError(f"unknown page role conclusion: {item_role.get('结论')}")
            roles.append({"kind": kind, "label": ROLE_NAMES[kind], "page": page,
                          "status": status, "image_sha256": owners[0],
                          "note": str(item_role.get("说明", "")).strip()})
        states = []
        for item_state in record.get("分别办理", ()):
            state = str(item_state.get("状态", ""))
            if state not in _STATE_LABELS.values():
                raise FieldReviewError(f"unknown disposition: {state}")
            states.append({"state": next(key for key, label in _STATE_LABELS.items() if label == state),
                           "label": state, "action": str(item_state.get("事项", "")).strip()})
        sections.append({"scope": str(scope), "parent_run": parent_run, "n5_sha256": n5_sha,
                         "group_title": str(item.get("材料组", "")).strip(),
                         "images": images, "fields": fields, "roles": roles, "states": states})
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


def section_pages_bound(section: dict, pages, sources) -> bool:
    """Whether every reviewed image sits on the page its hash occupies in the group.

    The reviewer numbers the frozen pages.  Swapping two page numbers in one
    receipt would otherwise move a page role (for example “contract cover”) onto
    the other image, so the receipt is bound to the group's actual page order and
    not only to the set of image hashes.
    """
    by_page = {}
    for page in pages:
        hashes = {sources[ref].sha256 for ref in page.get("source_refs", ()) if ref in sources}
        if hashes:
            by_page.setdefault(page.get("page_index"), set()).update(hashes)
    if not by_page:
        return False
    for digest, image in section["images"].items():
        if digest not in by_page.get(image["page"], set()):
            return False
    return True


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
    if signed := values.get("contract_date"):
        if match := re.search(r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", signed):
            try:
                result["contract_date"] = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
                result["year"] = int(match[1])
            except ValueError:
                pass
    if "acceptance_content" in values or "acceptance_issuer" in values or "acceptance_signed_date" in values:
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
                result["acceptance_issuer_date"] = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
            except ValueError:
                pass
        result["acceptance"] = True
        result["acceptance_details"] = list(dict.fromkeys(details))
    # Only an explicit acceptance-signing date can satisfy the tender's
    # “acceptance signing time” basis; the issuer's letter date does not.
    if signed_date := values.get("acceptance_signed_date"):
        if match := re.search(r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", signed_date):
            try:
                result["acceptance_date"] = True
                result["acceptance_date_value"] = date(int(match[1]), int(match[2]), int(match[3])).isoformat()
            except ValueError:
                pass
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
