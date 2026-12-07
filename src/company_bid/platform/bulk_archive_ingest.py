"""Import company archive packages without any models or OCR."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import pypdfium2 as pdfium
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from typing import Annotated, Literal

from ..storage import _sync_directory, atomic_json
from ..archive_personnel import DispatchStatus, EmploymentStatus, clean_personnel_field
from .archive_index import (active_material_rows, archive_documents, archive_overrides, group_id, package_hashes,
                            package_index, sync_current_archive_embeddings)
from .db import Database
from .library_m3 import Library, MaterialWrite, _register
from .uploads import FILE_TYPES, OTHER_FORMATS, IncomingFile, LibraryProblem, detect_type, safe_filename


ARCHIVES = {
    "performances": "performance_contract",
    "personnel": "personnel_social_security",
    "qualifications": "qualification_certificate",
    "financial_audits": "financial_audit",
}
EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}
CARD_SCHEMA = "bid.package-cards.v1"
ROLE_NAMES = {
    "performance_contract": {
        "合同首页": ("合同首页", "合同封面", "正文首页"),
        "合同范围": ("服务范围", "承包范围", "工程内容", "合同范围", "工作内容", "合同标的"),
        "合同价款": ("合同金额", "合同价款", "合同总价", "合同含税总价", "含税总价"),
        "合同签章页": ("合同签章页", "合同签署页", "合同签字盖章页", "双方签章", "签署页", "以下为签署页", "以下无正文"),
        "发票": ("电子发票", "增值税专用发票", "增值税普通发票", "发票"),
        "验收报告": ("验收报告", "验收证明", "完工报告", "竣工验收", "交工验收", "用户证明"),
        "中标通知书": ("中标通知书", "成交通知书"),
    },
    "personnel_social_security": {
        "劳动合同": ("劳动合同",),
        "社保证明": ("社保", "社会保险", "参保证明", "参保明细", "缴费证明"),
        "学历学位": ("毕业证书", "毕业证", "学位证书", "学位证", "Bachelor of", "Master of", "Diploma"),
        "职业证书": (
            "资格证书", "职称证书", "中级职称", "高级职称", "初级职称", "注册证书", "职业证书", "培训证书",
            "建造师", "安全员", "安全生产考核", "资料员", "施工员", "预算员", "质量员",
            "AMPP", "NACE", "CP2", "CP3", "CPL2", "CPL3",
            "Certificate of Achievement", "Certificate of Qualification",
        ),
    },
    "qualification_certificate": {"资质证书": ("证书", "资质"), "营业执照": ("营业执照",)},
    "financial_audit": {
        "财务报表附注": ("财务报表附注", "会计报表附注", "报表附注", "附注"),
        "审计机构证照": ("营业执照", "执业证书"),
        "审计报告": ("审计报告",),
    },
}
NEGATIVE_ROLE = re.compile(
    r"缺失|待补|未见|示例|目录|(?:缺|无|未)(?:少|提交|提供)?"
    r"(?:合同签章页|合同签署页|签章|发票|中标通知书|社保|劳动合同|财务报表附注)"
)
ROLE_OUTSIDE_HEADING = {"合同范围", "合同价款"}
NATIVE_HEADING_PREFIX = re.compile(r"^(?:[（(]?\d+[.)、） -]+|附件[一二三四五六七八九十\d]+[ :.-]*)")
INVOICE_HEADING = re.compile(r"(?:电子)?(?:增值税)?(?:专用|普通)?发票(?:\((?:增值税)?(?:专用|普通)发票\))?")
PERFORMANCE_FLAGS = {"has_cover", "has_scope", "has_amount", "has_contract_stamp",
                     "has_invoice", "has_acceptance", "has_award_notice", "has_user_proof"}
REVIEW_FLAGS = PERFORMANCE_FLAGS | {"has_social_security", "has_recent_social_security", "has_labor_contract"}
MaterialHash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
CheckedText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300,
                                                pattern=r"^[^\x00-\x1f\x7f]+$")]
GroupId = Annotated[str, StringConstraints(pattern=r"^library-(group|image)-[a-z0-9_-]{1,160}$")]
VerifiedAbsentRole = Literal["cover", "scope", "amount", "contract_stamp", "invoice", "acceptance", "award_notice",
                             "user_proof", "social_security", "labor_contract"]


class BulkArchiveError(ValueError):
    pass


class ReviewedCard(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    source_sha256: list[MaterialHash] = Field(min_length=1)
    verification_status: Literal["human_verified", "unverified"]
    review_note: CheckedText | None = None
    owner: CheckedText | None = None
    sign_year: int | None = Field(None, ge=1900, le=2100)
    amount_wan: float | None = Field(None, ge=0)
    sign_date: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    scope_summary: CheckedText | None = None
    note: CheckedText | None = None
    pm_names: list[CheckedText] | None = None
    known_gaps: list[CheckedText] | None = None
    page_roles: dict[str, bool] | None = None
    verified_absent_roles: list[VerifiedAbsentRole] | None = None
    person_name: CheckedText | None = None
    certificates: list[CheckedText] | None = None
    highest_title: Literal["正高", "高级", "中级", "初级"] | None = None
    cp_level: Literal["CP1", "CP2", "CP3", "CP4", "CPL1", "CPL2", "CPL3", "CPL4"] | None = None
    has_labor_contract: bool | None = None
    has_recent_social_security: bool | None = None
    pm_performance_groups: list[GroupId] | None = None
    level: CheckedText | None = None
    valid_until: CheckedText | None = None
    employment_status: EmploymentStatus | None = None
    dispatch_status: DispatchStatus | None = None
    current_project: CheckedText | None = None
    available_after: str | None = None

    @model_validator(mode="after")
    def reviewer_fields(self):
        if self.verification_status == "human_verified" and not self.review_note:
            raise ValueError("A human review requires a note describing what was checked.")
        if self.page_roles is not None and self.page_roles.keys() - REVIEW_FLAGS:
            raise ValueError("Unsupported archive page role.")
        clean_personnel_field("current_project", self.current_project)
        clean_personnel_field("available_after", self.available_after)
        return self


class ReviewedCards(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["bid.package-cards.v1"]
    cards: dict[GroupId, ReviewedCard]


@dataclass(frozen=True)
class ArchivePage:
    page: IncomingFile
    format: str
    original: IncomingFile
    original_format: str
    relative_name: str
    position: int
    total: int
    category: str
    group_key: str
    group_title: str
    role: str
    native_text: str = ""

    @property
    def import_key(self):
        return _sha(f"{group_id(self.category, self.group_key)}\0{self.page.sha256}".encode())


def _sha(content):
    return hashlib.sha256(content).hexdigest()


def _text(value, size=200):
    return re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()[:size]


def _page_role(category, native, filename=None):
    headings = [line.strip() for line in unicodedata.normalize("NFKC", native).splitlines() if line.strip()]
    heading_limit = 12 if category == "personnel_social_security" else 6
    snippets = [NATIVE_HEADING_PREFIX.sub("", line) for line in headings[:heading_limit]
                if len(line) <= 110 and not NEGATIVE_ROLE.search(line)]
    label = unicodedata.normalize("NFKC", filename or "")
    label = label if not NEGATIVE_ROLE.search(label) else ""
    label_cf = label.casefold()
    roles = set()
    for role, names in ROLE_NAMES[category].items():
        names_cf = tuple(n.casefold() for n in names)
        if any(name in label_cf for name in names_cf):
            roles.add(role)
        elif role == "发票":
            if any(INVOICE_HEADING.fullmatch(line) for line in snippets):
                roles.add(role)
        elif any(line.casefold().startswith(names_cf) or (role in ROLE_OUTSIDE_HEADING or category == "personnel_social_security") and any(name in line.casefold() for name in names_cf)
                 for line in snippets):
            roles.add(role)
    if "验收报告" in roles:
        roles.discard("合同签章页")
    if "合同首页" in roles and any(line.startswith(("合同首页", "合同封面", "正文首页")) for line in snippets):
        roles.difference_update({"发票", "中标通知书"})
    return "、".join(role for role in ROLE_NAMES[category] if role in roles) or "页角色待核"


def _scan_files(source):
    for directory, category in ARCHIVES.items():
        branch = source / directory
        if not branch.is_dir():
            continue
        if branch.is_symlink() or not branch.resolve().is_relative_to(source):
            raise BulkArchiveError(f"Archive directory escapes the source root: {directory}")
        paths = sorted(branch.iterdir(), key=lambda p: (p.name.casefold(), p.name))
        for entry in paths:
            if entry.is_symlink():
                raise BulkArchiveError(f"Archive entries cannot be links: {entry.relative_to(source)}")
            if entry.is_dir():
                entries = sorted(entry.iterdir(), key=lambda p: (p.name.casefold(), p.name))
                label = entry.name
            elif category in {"qualification_certificate", "financial_audit"}:
                entries = [entry]
                label = entry.stem
            else:
                continue
            key = "bulk-" + _sha(f"{directory}\0{label}".encode())[:40]
            for candidate in entries:
                if candidate.is_symlink() or not candidate.resolve().is_relative_to(source):
                    raise BulkArchiveError(f"Archive entries cannot be links: {candidate.relative_to(source)}")
                if candidate.is_file() and candidate.suffix.lower() in EXTENSIONS:
                    yield candidate, category, key, _text(label)


def _stage_bytes(path, name, data, limit):
    if len(data) > limit:
        raise LibraryProblem("upload_too_large")
    digest = _sha(data)
    target = path / digest
    if not target.exists():
        with target.open("xb") as stream:
            stream.write(data)
    return IncomingFile(target, safe_filename(name), digest, len(data))


def _read_file(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise LibraryProblem("upload_too_large")
    return data


def _stage_file(path, source, stage, category, key, title, limit):
    data = _read_file(path, limit)
    original = _stage_bytes(stage, path.name, data, limit)
    format = detect_type(original, OTHER_FORMATS)
    relative_name = path.relative_to(source).as_posix()
    if format != "pdf":
        return [ArchivePage(original, format, original, format, relative_name, 1, 1, category, key, title,
                            _page_role(category, "", path.stem))]

    pages = []
    with pdfium.PdfDocument(data) as document:
        count = len(document)
        for index in range(count):
            with closing(document[index]) as page:
                with closing(page.get_textpage()) as text:
                    total_chars = text.count_chars()
                    native_full = text.get_text_range(0, min(total_chars, 8000)) if total_chars > 0 else ""
                    native = native_full[:1600]
                width, height = page.get_size()
                if not 0 < width <= 14_400 or not 0 < height <= 14_400:
                    raise BulkArchiveError("invalid_pdf_page_dimensions")
                scale = min(2.0, 2400 / max(width, height))
                with closing(page.render(scale=scale)) as raster:
                    with raster.to_pil() as image, BytesIO() as buffer:
                        image.save(buffer, "PNG")
                        filename = f"page-{index + 1:06d}.png"
                        incoming = _stage_bytes(stage, filename, buffer.getvalue(), limit)
            roles = _page_role(category, native, path.stem if count == 1 else None)
            pages.append(ArchivePage(incoming, "png", original, format, relative_name, index + 1,
                                     count, category, key, title, roles, native_full.strip()))
    return pages


def _archive_object(library, connection, incoming, format, known):
    if incoming.sha256 in known:
        return known[incoming.sha256]
    suffix, media_type = FILE_TYPES[format]
    artifact_id = _sha(f"bulk-archive-object-v1\0{incoming.sha256}".encode())[:32]
    sha = incoming.sha256.lower()
    sharded_rel = f"library-objects/{sha[:2]}/{sha[2:4]}/{sha}{suffix}"
    legacy_rel = f"library-objects/archive/{sha}{suffix}"
    current = connection.execute("SELECT * FROM artifacts WHERE artifact_id = %s", (artifact_id,)).fetchone()
    if current is not None:
        relative = current["path"] if current["path"] in {sharded_rel, legacy_rel} else sharded_rel
    elif library.store.resolve(legacy_rel).exists():
        relative = legacy_rel
    else:
        relative = sharded_rel
    reference = {"artifact_id": artifact_id, "path": relative, "sha256": incoming.sha256,
                 "size_bytes": incoming.size_bytes, "media_type": media_type}
    target = library.store.resolve(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    if current is None:
        if target.exists():
            library._checked_path(reference)
        else:
            with incoming.temporary.open("r+b") as stream:
                os.fsync(stream.fileno())
            os.link(incoming.temporary, target)
            _sync_directory(target.parent)
        _register(connection, "public_material", reference)
    elif (any(current[field] != reference[field] for field in reference) or current["kind"] != "public_material"):
        raise BulkArchiveError("An immutable archive object conflicts with its recorded identity.")
    else:
        library._checked_path(reference)
    known[incoming.sha256] = reference
    return reference


def _write_pages(library, connection, actor_id, pages):
    prior = {row["origin_key"]: row for row in connection.execute(
        """SELECT i.origin_key, i.source_sha256, a.path, a.sha256, a.size_bytes, v.source_metadata
             FROM company_snapshot_imports i JOIN company_material_versions v
               ON (i.material_id, i.material_version) = (v.material_id, v.version)
             JOIN artifacts a ON a.artifact_id = v.artifact_id WHERE i.origin_key = ANY(%s)""",
        ([page.import_key for page in pages],),
    )} if pages else {}
    known = {}
    validated = set()
    created = 0
    for page in pages:
        key = page.import_key
        if key in prior:
            previous = prior[key]
            if previous["source_sha256"] != page.page.sha256 or previous["sha256"] != page.page.sha256:
                raise BulkArchiveError("An imported archive page conflicts with its immutable identity.")
            for ref in (previous, previous["source_metadata"]["original"]):
                if ref["path"] not in validated:
                    library._checked_path(ref)
                    validated.add(ref["path"])
            continue
        original = _archive_object(library, connection, page.original, page.original_format, known)
        image = _archive_object(library, connection, page.page, page.format, known)
        title = _text(f"{Path(page.relative_name).name[:150]} · 第{page.position:06d}页")
        material = MaterialWrite(name=title, category=page.category, group_key=page.group_key,
                                 group_title=page.group_title, structured_facts={"page_role": page.role},
                                 status="active")
        provenance = {"basis": "bulk_archive_ingest", "verification_status": "auto_indexed",
                      "original": original, "source_relative_name": page.relative_name,
                      "source_page": page.position, "source_page_count": page.total,
                      "page_sha256": page.page.sha256,
                      "role_basis": "native_page_heading_or_filename", "page_role": page.role,
                      **({"native_text": page.native_text} if page.native_text else {})}
        material_id = uuid4().hex
        library._insert_material(connection, actor_id, material_id, 1, image["artifact_id"], material,
                                 page.page.filename, page.format, provenance)
        connection.execute("""INSERT INTO company_snapshot_imports
            (origin_key, source_sha256, material_id, material_version) VALUES (%s,%s,%s,1)""",
            (key, page.page.sha256, material_id))
        created += 1
    return created


def _update_overrides(connection, actor_id, model, bindings):
    if model is None:
        return 0
    changed = 0
    for gid, review in sorted(model.cards.items()):
        if review.verification_status == "unverified" and not review.review_note:
            continue  # Empty template entries have no effect on an existing review.
        if review.source_sha256 != bindings.get(gid):
            raise BulkArchiveError(f"Reviewed card {gid} does not match the current ordered page hashes.")
        payload = review.model_dump(exclude_none=True, exclude={"source_sha256"})
        current = connection.execute("""SELECT revision, source_sha256::text[] AS source_sha256, card
            FROM company_archive_card_overrides WHERE group_id = %s ORDER BY revision DESC LIMIT 1""",
            (gid,)).fetchone()
        if current and current["source_sha256"] == review.source_sha256 and current["card"] == payload:
            continue
        connection.execute("""INSERT INTO company_archive_card_overrides
            (group_id, revision, source_sha256, card, reviewed_by) VALUES (%s,%s,%s::sha256_hex[],%s,%s)""",
            (gid, current["revision"] + 1 if current else 1, review.source_sha256, Jsonb(payload), actor_id))
        changed += 1
    return changed


def _reports(report_directory, counts, index, bindings, failures):
    cards = index.cards
    missing = {
        "contract_stamp": [c["group_id"] for c in index.performances if not c["page_roles"]["has_contract_stamp"]],
        "invoice": [c["group_id"] for c in index.performances if not c["page_roles"]["has_invoice"]],
        "award_notice": [c["group_id"] for c in index.performances if not c["page_roles"]["has_award_notice"]],
        "social_security": [c["group_id"] for c in index.personnel if not c["has_recent_social_security"]],
        "audit_notes": [c["group_id"] for c in index.others if c["category"] == "financial_audit"
                        and any("附注" in gap for gap in c["known_gaps"])],
    }
    result = {"schema_version": CARD_SCHEMA, "counts": counts, "summary": index.summary(),
              "missing": missing, "failures": failures}
    atomic_json(report_directory / "archive-health.json", result)
    atomic_json(report_directory / "package-cards.json", {"schema_version": CARD_SCHEMA, "cards": cards})
    atomic_json(report_directory / "verified-cards.template.json", {
        "schema_version": CARD_SCHEMA, "cards": {
            gid: {"source_sha256": hashes, "verification_status": "unverified"}
            for gid, hashes in bindings.items() if gid.startswith("library-group-")
        },
    })
    lines = [
        "# 入库体检报告", "",
        f"公司档案共有 {len(cards)} 个可检索套包。本次扫描 {counts['scanned_groups']} 个，新增 {counts['created_pages']} 页，"
        f"复用 {counts['reused_pages']} 页，文件失败 {len(failures)} 件。", "",
        "页角色依据原生页标题或单页文件名自动标注。机器标注需要对照原件人工核验。", "",
    ]
    for group, label in (("contract_stamp", "合同签章页"), ("invoice", "发票"),
                         ("award_notice", "中标或成交通知书"), ("social_security", "社保证明"),
                         ("audit_notes", "财务报表附注")):
        lines.extend([f"## 未见{label}（{len(missing[group])}）", ""])
        lines.extend(f"- {cards[gid]['title'].replace(chr(10), ' ')} · `{gid}`" for gid in missing[group])
        lines.append("")
    if failures:
        lines.extend(["## 未入库文件", ""])
        lines.extend(f"- `{row['path'].replace(chr(96), '')}`（`{row['code']}`）" for row in failures)
    target = report_directory / "archive-health.md"
    with tempfile.NamedTemporaryFile(dir=report_directory, prefix="health-", delete=False) as temp:
        staged = Path(temp.name)
        temp.write(("\n".join(lines) + "\n").encode())
    try:
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return result


def bulk_archive_ingest(library, actor_id, source_directory, report_directory, *, verified_cards=None):
    """Store verified bytes and auto-index archive packages in the shared company library."""
    library.require_admin(actor_id)
    source = Path(source_directory).resolve(strict=True)
    report_directory = Path(report_directory).resolve()
    if not source.is_dir():
        raise BulkArchiveError("Archive source must be a directory.")
    overrides = ReviewedCards.model_validate_json(Path(verified_cards).read_bytes()) if verified_cards else None
    started = perf_counter()
    failures = []
    library.temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bulk-archive-", dir=library.temporary_root) as temporary:
        stage = Path(temporary)
        pages = {}
        input_count = 0
        duplicate_pages = 0
        for path, category, key, title in _scan_files(source):
            input_count += 1
            try:
                if not title:
                    raise BulkArchiveError("empty_package_title")
                prepared = _stage_file(path, source, stage, category, key, title, library.max_upload_bytes)
            except (OSError, ValueError, pdfium.PdfiumError) as exc:
                failures.append({"path": path.relative_to(source).as_posix(),
                                 "code": exc.code if isinstance(exc, LibraryProblem) else type(exc).__name__})
                continue
            for page in prepared:
                if page.import_key in pages:
                    duplicate_pages += 1
                else:
                    pages[page.import_key] = page
        scanned = {group_id(page.category, page.group_key) for page in pages.values()}
        with library.db._transaction() as connection:
            library._admin(connection, actor_id)
            library._company(connection, write=True)
            created = _write_pages(library, connection, actor_id, list(pages.values()))
            groups, evidence = archive_documents(active_material_rows(connection))
            bindings = package_hashes(groups, evidence)
            reviewed = _update_overrides(connection, actor_id, overrides, bindings)
            applied = archive_overrides(connection, bindings)
            if created or reviewed:
                from .archive_entities import async_index_enabled, sync_entity_from_materials
                from .archive_index import sync_scoped_archive_embeddings

                touched = sorted({(page.category, page.group_key, None) for page in pages.values()})
                for cat, gkey, mid in touched:
                    sync_entity_from_materials(
                        connection, category=cat, group_key=gkey, material_id=mid,
                        actor_id=actor_id, store=library.store, reason="bulk_archive_ingest", enqueue_outbox=True,
                    )
                if not async_index_enabled():
                    if reviewed:
                        sync_current_archive_embeddings(connection, library=library)
                    else:
                        sync_scoped_archive_embeddings(connection, touched, library=library, mark_outbox_done=True)
                library.db._audit(connection, "company.archive_batch_imported", actor_id=actor_id)
    index = package_index(groups, evidence, applied)
    counts = {"source_files": input_count, "scanned_groups": len(scanned), "unique_pages": len(pages),
              "duplicate_pages_in_source": duplicate_pages, "created_pages": created,
              "reused_pages": len(pages) - created, "reviewed_cards_changed": reviewed,
              "elapsed_seconds": round(perf_counter() - started, 3)}
    return _reports(report_directory, counts, index, bindings, failures)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--reports", required=True, type=Path)
    parser.add_argument("--actor-id", required=True, help="An active platform superadmin user ID.")
    parser.add_argument("--verified-cards", type=Path, help="Reviewed cards with current ordered page hashes.")
    args = parser.parse_args(argv)
    root = os.environ.get("COMPANY_BID_M2_ROOT")
    if not root:
        parser.error("Set COMPANY_BID_M2_ROOT and COMPANY_BID_M2_DSN.")
    try:
        library = Library(Database(os.environ.get("COMPANY_BID_M2_DSN")), Path(root))
        result = bulk_archive_ingest(library, args.actor_id, args.source, args.reports,
                                     verified_cards=args.verified_cards)
    except ValidationError:
        parser.error("The reviewed cards file does not match the archive review schema.")
    except (BulkArchiveError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"counts": result["counts"], "file_failures": len(result["failures"])}, ensure_ascii=False))
    return int(bool(result["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
