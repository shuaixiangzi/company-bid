"""Authorized pre-writing commands and the result preview used by the UI."""

from __future__ import annotations

from fastapi import Depends, Request
from pydantic import Field, JsonValue, model_validator

from ..project_review import UPLOAD_ALIAS
from ..provider import ProviderFailure
from ..storage import ArtifactIntegrityError
from .api import (CommandKey, OpaqueID, RequestBody, Revision, _DELIVERY_NAMES, _artifact_view,
                  _command_fingerprint, _problem, _run_result, delivery_name)
from .db import Conflict
from .engine import PRE_WRITING
from .store import SnapshotStore


class PreWritingSubmission(RequestBody):
    expected_revision: Revision | None = None
    questions_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    skip: bool = Field(default=False, strict=True)
    answers: dict[str, JsonValue] = Field(default_factory=dict, max_length=35)
    payment_proof_input_id: OpaqueID | None = None

    @model_validator(mode="after")
    def selection(self):
        if self.skip and (self.answers or self.payment_proof_input_id) or not self.skip and not self.answers:
            raise ValueError("Choose skip or submit at least one answer.")
        return self


def _snapshot(db, engine, row):
    return SnapshotStore(engine.store.root, db)._load_snapshot(row["run_id"], row["state_ref"])


def _require_pre_writing(db, engine, row):
    if (row["status"] != "paused_debug" or row["pause_after"] != "N3" or row["cursor"] != 4 or
            _snapshot(db, engine, row)["execution_config"].get(PRE_WRITING) is not True):
        raise Conflict("Writing review is not available for this run.")


def register_pre_writing(app, db, engine, library, current_user, owned_project):
    @app.get("/projects/{project_id}/runs/{run_id}/pre-writing-questions")
    def questions(project_id: OpaqueID, run_id: OpaqueID, actor: dict = Depends(current_user)):
        parent = db.get_run(actor["user_id"], project_id, run_id)
        _require_pre_writing(db, engine, parent)
        return {**engine.pre_writing_questions(run_id), "revision": parent["revision"]}

    @app.post("/projects/{project_id}/runs/{run_id}/pre-writing-answers", status_code=201)
    def submit(request: Request, project_id: OpaqueID, run_id: OpaqueID, body: PreWritingSubmission,
               key: CommandKey, actor: dict = Depends(current_user)):
        owned_project(project_id, actor)
        actor_id = actor["user_id"]
        parent = db.get_run(actor_id, project_id, run_id)
        request_hash = _command_fingerprint("pre_writing_submit", body, run_id)
        replay = db.command_replay(actor_id, project_id, key, request_hash)
        if replay is not None:
            return _run_result(request, replay)
        _require_pre_writing(db, engine, parent)
        revision = parent["revision"]
        if body.expected_revision is not None and body.expected_revision != revision:
            raise Conflict("The pre-writing review has changed.")
        if body.questions_sha256 is not None and body.questions_sha256 != engine.pre_writing_questions(run_id)["questions_sha256"]:
            raise Conflict("The pre-writing review has changed.")
        if body.skip:
            staged = engine.stage_fork(run_id, "N4")
        else:
            answers = dict(body.answers)
            proof_path = None
            proof_sha256 = None
            if body.payment_proof_input_id:
                proof = library.get_input(actor_id, project_id, body.payment_proof_input_id, purpose="supplement")
                payment = answers.get("payment_evidence")
                if not isinstance(payment, dict) or payment.get("source_ref") != UPLOAD_ALIAS:
                    return _problem(422, "PROJECT_PAYMENT_UPLOAD_UNBOUND")
                if proof["format"] not in {"png", "jpg", "jpeg"}:
                    return _problem(422, "PROJECT_PAYMENT_IMAGE_INVALID")
                proof_path = proof["path"]
                proof_sha256 = proof["sha256"]
            try:
                staged = engine.stage_answered(run_id, reviewer=actor["username"], answers=answers,
                                              payment_proof=proof_path, payment_proof_sha256=proof_sha256)
            except ProviderFailure as exc:
                return _problem(422, exc.code)
        trace_id, span_id = getattr(request.state, "trace_ids", (None, None))
        return _run_result(request, db.create_run(actor_id, project_id, key, request_hash, state_ref=staged.state_ref,
            state=staged.state, expected_revision=revision, require_pre_writing=True,
            extra_input_ids=(body.payment_proof_input_id,) if body.payment_proof_input_id else (),
            trace_id=trace_id, span_id=span_id))


_L1_ITEM_FIELDS = frozenset({"title", "display_id", "display_ids", "action_display_ids", "contact", "next_steps",
                             "destinations", "action", "risk_type", "status", "section_titles", "locations", "reason"})


def _l1_sections(summary):
    return [{"key": group["key"], "title": group["title"], "items": [
        {key: value for key, value in item.items() if key in _L1_ITEM_FIELDS}
        for item in group["items"]]} for group in summary["sections"]]


def result_view(db, engine, actor_id, row) -> dict:
    """Expose the published L1 projection, and only owner-visible timing metadata."""
    snapshot = _snapshot(db, engine, row)
    pipeline = snapshot["execution_config"].get("pipeline")
    timeline = []
    for node in snapshot["nodes"]:
        attempts = node["attempts"]
        attempt = attempts[-1] if attempts else {}
        timeline.append({"node_key": node["key"], "status": node["status"],
                         "started_at": attempt.get("started_at"), "ended_at": attempt.get("ended_at"),
                         "duration_ms": attempt.get("duration_ms"), "attempt_count": len(attempts),
                         "error_code": attempt.get("error_code"), "reused": bool(node.get("reused_from_run_id"))})
    warnings = [item["error_code"] for item in timeline if item["error_code"]]
    result = {"node_timeline": timeline, "warnings": warnings,
              "duration_ms": sum(attempt.get("duration_ms") or 0 for node in snapshot["nodes"]
                                 for attempt in node["attempts"]),
              "pause_reason": ("pre_writing_review" if row["status"] == "paused_debug" and row["pause_after"] == "N3"
                               and snapshot["execution_config"].get(PRE_WRITING) is True else None)}
    if pipeline == "semi_finished_agent":
        from .semi_finished_progress import read_live_progress

        result["semi_finished_progress"] = read_live_progress(
            engine.store.root, row["run_id"], snapshot, status=row["status"]
        )
    if row["status"] != "succeeded" or pipeline not in {"automatic", "semi_finished_agent"}:
        return result
    node_output = engine.store.read_json(snapshot["nodes"][-1]["output_ref"])["data"]
    files = [{**_artifact_view(file), "filename": delivery_name(file["role"], pipeline),
              "download_url": f"/projects/{row['project_id']}/runs/{row['run_id']}/artifacts/{file['artifact_id']}"}
             for file in db.list_artifacts(actor_id, row["project_id"], row["run_id"]) if file["role"] in _DELIVERY_NAMES]
    if pipeline == "semi_finished_agent":
        summary = node_output["semi_finished_summary"]
        fields = ("guardrail_status", "priority_counts", "elapsed_seconds", "estimated_cost_usd", "version",
                  "provider_calls", "ocr_calls", "claim_review_calls", "known_usage_calls", "unknown_usage_calls",
                  "unread_supplement_count")
        projected = {**{k: summary[k] for k in fields if k in summary},
                     "model_calls": summary["provider_calls"], "files": files}
        issues_ref = (node_output.get("files") or {}).get("issues_docx")
        if issues_ref is not None:
            try:
                from .semi_finished_checklist import extract_priority_details

                details = extract_priority_details(engine.store.read_bytes(issues_ref))
                projected["priority_details"] = details
                projected["priority_counts"] = details["counts"]
            except Exception:
                pass
        result["semi_finished_summary"] = projected
        return result
    index = engine.store.read_json(node_output["review_document_index"]["ref"])
    if index.get("mode") != "layered":
        raise ArtifactIntegrityError("The published checklist is missing its layered index.")
    summary = index["operator_summary"]
    result.update(warnings=[*warnings, *node_output["warnings"]],
                  generation_mode=node_output["generation_mode"],
                  l1_summary={"schema_version": summary["schema_version"], "sections": _l1_sections(summary),
                              "high_risk_count": sum(item.get("bucket") == "risk" for item in index["findings"]),
                              "audit_scope_status": summary["audit_scope_status"],
                              "issue_ids": [item["display_id"] for item in index["issues"]], "files": files})
    return result
