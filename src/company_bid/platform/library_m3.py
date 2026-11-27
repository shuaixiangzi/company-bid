"""Versioned single-company library and project-private source registry."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from uuid import uuid4
from zipfile import ZipFile

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pypdf import PdfReader

from ..intake import IntakeManifest
from ..reading import READER_VERSION
from ..storage import ArtifactIntegrityError, LocalStore, _sync_directory, digest
from .db import Conflict, Database, NotFound
from .uploads import (CHUNK_BYTES, FILE_TYPES, OTHER_FORMATS, TENDER_FORMATS, IncomingFile, LibraryProblem,
                      detect_type, upload_limit)


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200,
                                             pattern=r"^[^\x00-\x1f\x7f]+$")]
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
    "contact_name": "联系人",
    "contact_phone": "联系电话",
    "contact_email": "电子邮箱",
    "bank_name": "开户银行",
    "bank_account": "银行账号",
    "bank_address": "开户银行地址",
    "bank_routing_number": "银行联行行号",
    "postal_code": "邮政编码",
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
_COMPANY_TIMEZONE = timezone(timedelta(hours=8))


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
    selection: MaterialSelection | None = None
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def date_order(self):
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError("Invalid validity period.")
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
    selection: MaterialSelection | None = None
    source_note: SourceNote | None = None

    @model_validator(mode="after")
    def meaningful(self):
        changes = self.model_fields_set - {"expected_version"}
        required = {"name", "category", "tags", "status"}
        if not changes or any(getattr(self, key) is None for key in changes & required):
            raise ValueError("Invalid material changes.")
        return self


@dataclass(frozen=True)
class FrozenLibrary:
    initial_input: dict
    profile_revision: int
    profile_artifact_id: str
    material_rows: tuple[dict, ...]
    input_rows: tuple[dict, ...]

    def persist(self, connection, project_id: str, run_id: str) -> None:
        connection.execute(
            """INSERT INTO run_company_snapshots (project_id, run_id, profile_revision, profile_artifact_id)
               VALUES (%s, %s, %s, %s)""",
            (project_id, run_id, self.profile_revision, self.profile_artifact_id),
        )
        for row in self.material_rows:
            capture = row["ingest_artifact_id"]
            connection.execute(
                """INSERT INTO run_company_materials
                   (run_id, material_id, material_version, artifact_id, ingest_id, ingest_artifact_id)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (run_id, row["material_id"], row["version"], row["artifact_id"], row["ingest_id"] if capture else None,
                 capture),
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


def _material_view(row, *, detail=False):
    excluded = {"path", "artifact_id", "ingest_artifact_id", "source_metadata", "created_by", "ingest_trace_id"}
    result = {key: value for key, value in row.items() if key not in excluded}
    if detail:
        provenance = row["source_metadata"]
        result["source_provenance"] = {key: provenance[key] for key in
                                      ("basis", "note", "catalog_id", "relative_path", "group_ids")
                                      if key in provenance}
        result["ingest_trace_id"] = row["ingest_trace_id"]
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
        if self.db._actor(connection, actor_id, lock=True)["role"] != "superadmin":
            raise NotFound()

    @staticmethod
    def _company(connection, *, write=False):
        return connection.execute("SELECT * FROM company_profile WHERE singleton "
                                  + ("FOR UPDATE" if write else "FOR SHARE")).fetchone()

    def _publish_original(self, incoming: IncomingFile, format: str, *, parent: str):
        identifier = uuid4().hex
        suffix, media_type = FILE_TYPES[format]
        path = self.store.resolve(f"library-objects/{parent}/{identifier}{suffix}")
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

    def put_profile(self, actor_id, value: ProfileWrite):
        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            head = self._company(connection, write=True)
            if value.expected_revision is not None and head["revision"] != value.expected_revision:
                raise Conflict("The company profile was changed.")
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
            return document

    @staticmethod
    def _material(connection, material_id, version=None):
        row = connection.execute(_MATERIALS + """ WHERE v.material_id = %s AND (%s::integer IS NULL OR v.version = %s)
                                 ORDER BY v.version DESC LIMIT 1""", (material_id, version, version)).fetchone()
        if row is None:
            raise NotFound()
        return row

    def materials(self, actor_id):
        with self.db._transaction() as connection:
            self.db._actor(connection, actor_id)
            rows = connection.execute(_MATERIALS + """
                WHERE v.version = (SELECT max(n.version) FROM company_material_versions n
                                   WHERE n.material_id = v.material_id)
                ORDER BY v.category, v.title, v.material_id
            """).fetchall()
            return [_material_view(row) for row in rows]

    def material(self, actor_id, material_id):
        with self.db._transaction() as connection:
            actor = self.db._actor(connection, actor_id)
            rows = connection.execute(_MATERIALS + " WHERE v.material_id = %s ORDER BY v.version DESC",
                                      (material_id,)).fetchall()
            if not rows:
                raise NotFound()
            admin = actor["role"] == "superadmin"
            current = _material_view(rows[0], detail=admin)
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
                category, tags, original_filename, file_format, selection, source_metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (material_id, version, artifact_id, values.status, values.valid_from, values.valid_through,
             actor_id, values.name, values.category, list(dict.fromkeys(values.tags)), filename, format,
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

    def add_material(self, actor_id, incoming, values, *, material_id=None, source_metadata=None, import_key=None):
        format = detect_type(incoming, OTHER_FORMATS)
        self._check_selection(incoming.temporary, format, values.selection)
        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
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
            return _material_view(self._material(connection, material_id, version), detail=True), True

    def edit_material(self, actor_id, material_id, patch: MaterialPatch):
        with self.db._transaction() as connection:
            self._admin(connection, actor_id)
            self._company(connection, write=True)
            previous = self._material(connection, material_id)
            if patch.expected_version is not None and previous["version"] != patch.expected_version:
                raise Conflict("The material version changed.")
            values = {key: previous[key] for key in MaterialWrite.model_fields if key in previous}
            values.update(patch.model_dump(exclude_unset=True, exclude={"expected_version"}))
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
            self.db._audit(connection, "company.material_version_changed", actor_id=actor_id)
            return _material_view(self._material(connection, material_id, version), detail=True)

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

    def freeze_for_run(self, connection, actor_id, project_id, tender_input_id, supplement_input_ids=()):
        project = self.db._project(connection, actor_id, project_id, write=True)
        if len(set(supplement_input_ids)) != len(supplement_input_ids):
            raise Conflict("Repeated project supplement.")
        tender = self._input(connection, project, tender_input_id, purpose="tender")
        supplements = [self._input(connection, project, key, purpose="supplement") for key in supplement_input_ids]
        head = self._company(connection)
        profile, reference = self._profile_from_head(connection, head)
        if reference is None:
            reference = self.store.put_json(uuid4().hex, "company-profile-unset", profile)
            _register(connection, "company_profile", reference)
        materials = connection.execute(_MATERIALS + """
            WHERE v.availability = 'active' AND
              v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
        """).fetchall()
        manifest = self._manifest(project, profile, reference, tender, supplements, materials)
        return FrozenLibrary(
            {"manifest": manifest,
             "platform_library_snapshot": {"profile_revision": head["revision"],
                 "material_versions": [{key: row[key] for key in ("material_id", "version", "sha256", "ingest_status",
                                                                  "ingest_error_code")} for row in materials]}},
            head["revision"], reference["artifact_id"], tuple(materials), (tender, *supplements),
        )

    def _manifest(self, project, profile, reference, tender, supplements, materials):
        profile_id = "company-profile-" + str(profile["revision"])
        tender_id = "tender-" + tender["input_id"]
        # Freeze the stored identities under the company lock. N0 hashes every
        # original against these identities outside the creation transaction.
        sources = [_source(tender, tender_id, tender["filename"], "tender", self.store.resolve(tender["path"])),
                   _source(reference, profile_id, "公司固定档案", "manual_input", self.store.resolve(reference["path"]),
                           provenance="manual_input")]
        roles = {tender_id: "tender", profile_id: "provenance_only"}
        for supplement in supplements:
            source_id = "project-supplement-" + supplement["input_id"]
            sources.append(_source(supplement, source_id, supplement["filename"], "manual_input",
                                   self.store.resolve(supplement["path"]), provenance="manual_input"))
            roles[source_id] = ("project_supplement" if supplement["format"] in TENDER_FORMATS else "provenance_only")
        selections, attachments = [], []
        current_date = datetime.now(_COMPANY_TIMEZONE).date()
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
            sources.append(_source(material, source_id, material["name"], "company_material", path, provenance=provenance))
            if not in_period or material["format"] not in TENDER_FORMATS:
                roles[source_id] = "provenance_only"
            else:
                roles[source_id] = "reference_bid" if is_reference else "company_material"
            if is_reference or not in_period:
                continue
            selection = material["selection"] or {}
            # The frozen matcher recognizes exact proof captions. The
            # administrator's specific licence category supplies that caption
            # independently of the display name and machine transcription.
            proof_title = _EXACT_CATEGORY_CAPTIONS.get(material["category"], material["name"])
            if selection and material["format"] in TENDER_FORMATS:
                selections.append({"selection_id": "library-proof-" + identity, "source_id": source_id,
                                   "source_sha256": material["sha256"], "title": proof_title,
                                   "format": "pdf_pages" if material["format"] == "pdf" else "docx_images",
                                   "selection_reason": "超管在资料版本中选定的原件范围", **selection})
            if material["format"] in {"png", "jpeg"} and not (selection.get("crop_box_normalized")
                                                             or selection.get("rotate_clockwise")):
                attachments.append({"attachment_id": "library-image-" + identity, "section_id": "unassigned",
                                    "title": proof_title, "path": str(path), "sha256": material["sha256"],
                                    "source_refs": [source_id], "requirement_refs": ["unassigned"],
                                    "description": "固定资料库选用的原件图像。"})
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
            project = connection.execute("SELECT * FROM projects WHERE project_id = %s", (project_id,)).fetchone()
            for input_id in extra_input_ids:
                row = Library._input(connection, project, input_id, purpose="supplement")
                _bind_input(connection, project_id, run_id, row)


# Keep the CLI-facing import with the library service contract.
def import_company_snapshot(library, actor_id, manifest_path, source_root):
    from .library_import import import_company_snapshot

    return import_company_snapshot(library, actor_id, manifest_path, source_root)
