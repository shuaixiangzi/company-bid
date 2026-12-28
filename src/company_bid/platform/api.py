"""FastAPI entry points for the M2 PostgreSQL service."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, StringConstraints, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..observability import redact_payload
from ..runtime import CheckpointInvalidError, ConfigurationChangedError, RuntimeContractError
from ..models import Sha256
from ..version import get_version_info
from .auth import SESSION_COOKIE, SESSION_DURATION, LoginGate, PasswordVerifier, SessionSigner, canonical_username
from .db import Conflict, Database, NotFound, ProjectDeleteConflict
from .observe import PlatformObserver, span_identity
from .store import StagedRun


def _normalized_id(value) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid identifier")
    return UUID(value).hex


OpaqueID = Annotated[str, BeforeValidator(_normalized_id)]
NodeKey = Literal["N0", "N1", "N2", "N3", "N4", "N5", "N6"]
Revision = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
CommandKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=8, max_length=128, pattern=r"^[a-zA-Z0-9._-]+$")
]
_MAX_REQUEST_SIZE = 16 * 1024
_MAX_FIXTURE_SIZE = 1024 * 1024
_UPLOAD_PATH = re.compile(
    r"/(?:projects/[^/]+/(?:inputs|final-audits)|company/(?:materials(?:/[^/]+/versions)?|writing-habits/extract-from-docx|letter-templates/extract-from-docx|personnel-resume/extract|personnel-groups/[^/]+/social-security)|standalone-audits/cases(?:/[^/]+/versions)?|tender-unpack|delivery-tools/(?:dual-compare|wps-deliver|compress))$"
)
_DELIVERY_NAMES = {
    "bid_docx": "投标文件.docx",
    "issues_docx": "待补清单.docx",
    "review_appendix_docx": "办理与诊断附录.docx",
}
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def delivery_name(role, pipeline):
    if pipeline == "semi_finished_agent" and role == "issues_docx":
        return "待办与风险清单.docx"
    return _DELIVERY_NAMES.get(role)


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(RequestBody):
    username: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=128)


class NewProject(RequestBody):
    name: ProjectName


class EditProject(NewProject):
    expected_revision: Revision


class TenderEmbeddedSelection(RequestBody):
    parent_input_id: OpaqueID
    sha256: Sha256


class ProjectDecision(RequestBody):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    statement: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class ProjectDecisions(RequestBody):
    tender_sha256: Sha256
    decisions: list[ProjectDecision] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def distinct_ids(self):
        if len({row.id for row in self.decisions}) != len(self.decisions):
            raise ValueError("项目决定编号重复")
        return self


class StartRun(RequestBody):
    pipeline: Literal["automatic", "semi_finished_agent"] = "automatic"
    write_scope: Literal["business_only", "business_plus_tech_l1"] = "business_only"
    backend: Literal["offline", "deepseek"] | None = None
    project_decisions: ProjectDecisions | None = None
    apply_project_confirmation: bool = True
    allow_protected_pricing_detail: bool = False
    fixture_id: OpaqueID | None = None
    tender_input_id: OpaqueID | None = None
    tender_attachment_input_ids: list[OpaqueID] = Field(
        default_factory=list, max_length=32,
        description="Freeze these additional tender originals in the supplied order after the primary tender.",
    )
    tender_embedded_files: list[TenderEmbeddedSelection] = Field(
        default_factory=list, max_length=32,
        description="Select original member bytes by parent tender input and SHA-256 in the supplied order.",
    )
    supplement_input_ids: list[OpaqueID] = Field(
        default_factory=list, max_length=32,
        description="Freeze exactly these project supplements. An empty or omitted list selects none.",
    )
    reuse_model_responses_from_run_id: OpaqueID | None = Field(
        default=None, description="Use authenticated model responses from this same-project run and its ancestors.",
    )
    source_unpack_id: OpaqueID | None = Field(
        default=None, description="Optional completed tender unpack record to supply a reference-only structural blueprint.",
    )
    pause_before_writing: bool = False
    stop_after_node: NodeKey | None = None

    @model_validator(mode="after")
    def validate_run_mode(self):
        if bool(self.fixture_id) == bool(self.tender_input_id):
            raise ValueError("需要且仅允许一种招标输入")
        if self.pipeline == "semi_finished_agent" and (
            self.fixture_id or self.pause_before_writing or self.stop_after_node or self.reuse_model_responses_from_run_id
        ):
            raise ValueError("商务半成品需要上传招标原件并完整运行")
        if self.pipeline == "automatic" and (self.backend is not None or self.project_decisions is not None):
            raise ValueError("此后端选择与项目决定仅供商务半成品使用")
        if self.pipeline == "automatic" and self.write_scope != "business_only":
            raise ValueError("编写范围选择仅供半成品写标使用")
        if self.fixture_id and (self.pause_before_writing or self.tender_attachment_input_ids or self.tender_embedded_files
                                or self.supplement_input_ids or self.reuse_model_responses_from_run_id):
            raise ValueError("模拟任务不支持招标附件、项目补充资料或写标前核对")
        if self.pause_before_writing and self.stop_after_node is not None:
            raise ValueError("写标前核对与指定节点暂停只能选择一项")
        input_ids = [self.tender_input_id, *self.tender_attachment_input_ids, *self.supplement_input_ids]
        if len(input_ids) != len(set(input_ids)):
            raise ValueError("招标主件、招标附件和项目补充资料不得重复选择")
        seen = {}
        for item in self.tender_embedded_files:
            seen.setdefault((item.parent_input_id, item.sha256), item)
        self.tender_embedded_files = list(seen.values())
        return self


class RunCommand(RequestBody):
    expected_revision: Revision


class StepRun(RunCommand):
    stop_after_node: NodeKey


class Rerun(RunCommand):
    from_node: NodeKey


class RepublishRun(RunCommand):
    allow_degraded: bool = True
    apply_confirmation: bool = False
    revision_mode: Literal["fast", "ai_revise", "ai_continue"] = "fast"

    @model_validator(mode="after")
    def validate_revision_mode(self):
        if self.revision_mode == "ai_revise" and not self.apply_confirmation:
            raise ValueError("AI 精准修订需要启用 apply_confirmation。")
        if self.revision_mode == "ai_continue" and self.apply_confirmation:
            raise ValueError("断点 AI 续写不支持同时应用确认清单，请续写完成后再修订或使用 AI 精准修订。")
        return self


_ERRORS = {
    400: "invalid_request",
    401: "authentication_required",
    403: "origin_rejected",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "request_too_large",
    422: "invalid_request",
    429: "login_rate_limited",
    500: "service_error",
}


def _problem(status: int, detail: str | None = None) -> JSONResponse:
    headers = {"Retry-After": "60"} if status == 429 else None
    return JSONResponse({"detail": detail or _ERRORS[status]}, status_code=status, headers=headers)


def _public_fields(row: dict, *fields: str) -> dict:
    return {key: row[key] for key in fields if key in row}


def _project_view(row: dict) -> dict:
    return _public_fields(
        row, "project_id", "owner_user_id", "name", "status", "revision", "created_at", "updated_at",
        "latest_run_id", "latest_run_status", "latest_run_pipeline", "latest_published_run_id", "has_published_release",
        "has_active_run", "last_active_at", "has_tender_input", "has_main_tender_input", "main_tender_format",
    )


def _run_view(row: dict) -> dict:
    view = _public_fields(
        row, "project_id", "run_id", "job_id", "parent_run_id", "fork_from_node", "status", "revision",
        "cursor", "pause_after", "cancel_requested_at", "error_code", "created_at", "updated_at",
        "wait_reason", "execution_seconds", "platform_budget", "pipeline", "backend", "write_scope",
    )
    keys = [node["key"] for node in row["node_manifest"]]
    cursor = row["cursor"]
    fork_node = row["fork_from_node"]
    reused_count = keys.index(fork_node) if fork_node in keys else 0
    view["current_node"] = keys[cursor] if cursor < len(keys) else None
    view["nodes"] = [
        {
            "node_key": key,
            "status": "succeeded" if index < cursor else row["status"] if index == cursor else "pending",
            "reused": index < reused_count,
        }
        for index, key in enumerate(keys)
    ]
    return view


def _artifact_view(row: dict) -> dict:
    return _public_fields(row, "artifact_id", "role", "media_type", "sha256", "size_bytes")


def _with_write_scope(engine, row: dict) -> dict:
    if row.get("pipeline") != "semi_finished_agent" or row.get("write_scope"):
        return row
    scope = "business_only"
    state_ref = row.get("state_ref")
    if engine is not None and isinstance(state_ref, dict) and state_ref.get("path"):
        try:
            snap = engine.store.read_json(state_ref)
            raw_scope = (snap.get("execution_config") or {}).get("write_scope")
            if isinstance(raw_scope, str) and raw_scope in {"business_only", "business_plus_tech_l1"}:
                scope = raw_scope
        except Exception:
            pass
    return {**row, "write_scope": scope}


def _run_result(request: Request, row: dict) -> dict:
    request.state.run = row
    app_state = getattr(getattr(request, "app", None), "state", None)
    engine = getattr(app_state, "engine", None)
    return _run_view(_with_write_scope(engine, row))


def _command_fingerprint(action: str, body: RequestBody, run_id: str | None = None) -> str:
    payload = body.model_dump(mode="json")
    if isinstance(body, StartRun):
        # Preserve existing command identities when optional inputs are omitted.
        if body.pipeline == "automatic":
            payload.pop("pipeline")
        if body.write_scope == "business_only":
            payload.pop("write_scope")
        if body.backend is None:
            payload.pop("backend")
        if body.project_decisions is None:
            payload.pop("project_decisions")
        if not body.tender_attachment_input_ids:
            payload.pop("tender_attachment_input_ids")
        if not body.tender_embedded_files:
            payload.pop("tender_embedded_files")
        if body.reuse_model_responses_from_run_id is None:
            payload.pop("reuse_model_responses_from_run_id")
        if body.source_unpack_id is None:
            payload.pop("source_unpack_id")
    fingerprint = json.dumps(
        {"action": action, "run_id": run_id, "body": payload},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(fingerprint).hexdigest()


def _read_fixture(staging_root: Path, owner: str, fixture_id: str) -> dict:
    source = staging_root / owner / f"{fixture_id}.json"
    try:
        if source.resolve(strict=True) != source or not source.is_file():
            raise NotFound()
        with source.open("rb") as handle:
            raw = handle.read(_MAX_FIXTURE_SIZE + 1)
    except (OSError, RuntimeError):
        raise NotFound() from None
    if len(raw) > _MAX_FIXTURE_SIZE:
        raise HTTPException(422)
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError()
        json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(422) from None
    return {"fixture_id": fixture_id, "fixture_sha256": hashlib.sha256(raw).hexdigest(), "fixture": redact_payload(payload)}


def _origin_allowed(request: Request) -> bool:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    fetch_site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    known_origin = f"{request.url.scheme}://{request.url.netloc}"
    return fetch_site != "cross-site" and (origin is None or origin == known_origin)


class _BoundedRequestBody:
    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        if scope["method"] == "POST" and _UPLOAD_PATH.fullmatch(scope["path"]) and any(
            key == b"content-type" and value.lower().startswith(b"multipart/form-data;")
            for key, value in scope.get("headers", ())
        ):
            # These routes run the streaming upload parser and byte limiter.
            await self._app(scope, receive, send)
            return
        size = 0
        limit = _MAX_REQUEST_SIZE
        if scope["method"] == "POST":
            if (scope["path"] in {"/company/assistant/intake/sessions", "/company/assistant/export/inspect-template"}
                    or re.fullmatch(r"/company/assistant/chat/threads/[^/]+/messages", scope["path"])):
                limit = 512 * 1024 * 1024
            elif re.fullmatch(r"/company/assistant/(?:intake/sessions/[^/]+/commit|chat/threads/[^/]+/actions)", scope["path"]):
                limit = 2 * 1024 * 1024
            elif scope["path"].startswith(("/company/writing-habits", "/company/letter-templates")):
                limit = 256 * 1024
        elif scope["method"] == "PATCH" and scope["path"].startswith(("/company/writing-habits", "/company/letter-templates")):
            limit = 256 * 1024

        async def bounded_receive():
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > limit:
                raise HTTPException(413)
            return message

        await self._app(scope, bounded_receive, send)


def create_app(
    db: Database,
    engine,
    *,
    staging_root: Path,
    session_secret: bytes | str,
    secure_cookies: bool = True,
    observer: PlatformObserver | None = None,
    web_dist: Path | None = None,
) -> FastAPI:
    from .archive_assistant_chat import install_chat_routes
    from .library_api import install_library_routes
    from .notifications import install_notification_routes
    from .library_m3 import Library
    from .run_api_m3 import register_pre_writing, result_view
    from .web import install_web_routes

    library = Library(db, engine.store.root)
    staging_root = Path(staging_root).resolve()
    signer = SessionSigner(session_secret.encode("utf-8") if isinstance(session_secret, str) else session_secret)
    cookie_name = f"__Host-{SESSION_COOKIE}" if secure_cookies else SESSION_COOKIE
    verifier = PasswordVerifier()
    login_gate = LoginGate()

    def active_session_user(request: Request) -> dict | None:
        user_id = signer.identify(request.cookies.get(cookie_name))
        user = db.get_user(user_id.hex) if user_id is not None else None
        return user if user is not None and user["active"] else None

    @asynccontextmanager
    async def lifespan(_app):
        if hasattr(db, "enable_pool"):
            db.enable_pool(max_size=16, idle_seconds=120.0)
        try:
            yield
        finally:
            try:
                await _app.state.archive_assistant_chat.close()
            finally:
                try:
                    if observer is not None:
                        await run_in_threadpool(observer.close)
                finally:
                    if hasattr(db, "close"):
                        await run_in_threadpool(db.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.engine = engine
    app.add_middleware(_BoundedRequestBody)

    @app.middleware("http")
    async def observe_request(request: Request, call_next):
        request_id = uuid4()
        request.state.run = {}
        started = monotonic()

        async def handle() -> Response:
            try:
                if request.url.path.startswith("/company/assistant/"):
                    actor = await run_in_threadpool(active_session_user, request)
                    if actor is None:
                        return _problem(401)
                    request.state.assistant_actor = actor
                if not _origin_allowed(request):
                    return _problem(403)
                return await call_next(request)
            except Exception:
                return _problem(500)

        if observer is None or request.url.path.startswith("/app/assets/"):
            response = await handle()
        else:
            with observer.api_span(request_id) as span:
                request.state.trace_ids = span_identity(span)
                response = await handle()
                route = request.scope.get("route")
                await run_in_threadpool(
                    observer.record_request,
                    span=span,
                    request_id=request_id,
                    route=getattr(route, "name", "unmatched"),
                    status=response.status_code,
                    elapsed_ms=int((monotonic() - started) * 1000),
                    run=request.state.run,
                )
        response.headers["X-Request-ID"] = str(request_id)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(NotFound)
    async def missing(_request: Request, _error: NotFound):
        return _problem(404)

    from .model_response_reuse import ModelResponseSourceConflict

    @app.exception_handler(ModelResponseSourceConflict)
    async def model_response_source_conflict(_request: Request, _error: ModelResponseSourceConflict):
        return _problem(409, "model_response_source_unavailable")

    from .tender_ocr_discovery import RecoveryRequired, discover_recovery

    @app.exception_handler(RecoveryRequired)
    async def recovery_required(_request: Request, error: RecoveryRequired):
        return _problem(409, error.code)

    @app.exception_handler(Conflict)
    async def conflict(_request: Request, _error: Conflict):
        return _problem(409)

    @app.exception_handler(CheckpointInvalidError)
    async def invalid_checkpoint(_request: Request, _error: CheckpointInvalidError):
        return _problem(409, "checkpoint_invalid")

    @app.exception_handler(ConfigurationChangedError)
    async def invalid_fork(_request: Request, _error: ConfigurationChangedError):
        return _problem(409, "fork_prefix_unavailable")

    @app.exception_handler(RequestValidationError)
    async def rejected_input(_request: Request, error: RequestValidationError):
        invalid_path = any(entry["loc"][:1] == ("path",) for entry in error.errors())
        return _problem(404 if invalid_path else 422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, error: StarletteHTTPException):
        if error.status_code == 401 and error.detail == "invalid_credentials":
            return _problem(401, "invalid_credentials")
        return _problem(error.status_code if error.status_code in _ERRORS else 500)

    def current_user(request: Request) -> dict:
        actor = getattr(request.state, "assistant_actor", None)
        if actor is None:
            actor = active_session_user(request)
        if actor is None:
            raise HTTPException(401)
        return actor

    def administrator(actor: dict = Depends(current_user)) -> dict:
        if actor["role"] != "superadmin":
            raise NotFound()
        return actor

    def owned_project(project_id: str, actor: dict) -> dict:
        row = db.get_project(actor["user_id"], project_id)
        if row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        return row

    def _record_auth_event(action: str, *, actor_id: str | None = None, provenance: dict | None = None,
                           touch_login_ip: str | None = None) -> None:
        if not hasattr(db, "record_auth_event"):
            return
        try:
            db.record_auth_event(action, actor_id=actor_id, provenance=provenance, touch_login_ip=touch_login_ip)
        except Exception:
            pass

    @app.post("/auth/login")
    def login(request: Request, body: Login, response: Response):
        peer = request.client.host if request.client is not None else ""
        user_agent = (request.headers.get("user-agent") or "")[:160]
        with login_gate.attempt(peer) as permitted:
            if not permitted:
                _record_auth_event(
                    "auth.login_rate_limited",
                    provenance={"username": body.username[:64], "ip": peer[:64], "user_agent": user_agent},
                )
                raise HTTPException(429)
            try:
                username = canonical_username(body.username)
            except ValueError:
                username = None
            user = db.find_user(username) if username is not None else None
            password_hash = user["password_hash"] if user is not None and user["active"] else None
            raw_password = body.password.get_secret_value()
            if not verifier.verify(raw_password, password_hash):
                reason = "account_disabled" if (user is not None and not user["active"]) else "invalid_credentials"
                _record_auth_event(
                    "auth.login_failed",
                    actor_id=user["user_id"] if user is not None else None,
                    provenance={
                        "username": username or body.username[:64],
                        "ip": peer[:64],
                        "reason": reason,
                        "user_agent": user_agent,
                    },
                )
                raise HTTPException(401, "invalid_credentials")
            if verifier.needs_rehash(password_hash) and hasattr(db, "upgrade_user_password_hash"):
                try:
                    db.upgrade_user_password_hash(user["user_id"], verifier.upgrade_hash(raw_password))
                except Exception:
                    pass
        _record_auth_event(
            "auth.login_succeeded",
            actor_id=user["user_id"],
            provenance={
                "username": user["username"],
                "role": user["role"],
                "ip": peer[:64],
                "user_agent": user_agent,
            },
            touch_login_ip=peer,
        )
        response.set_cookie(
            cookie_name, signer.issue(UUID(str(user["user_id"]))), max_age=SESSION_DURATION, path="/",
            secure=secure_cookies, httponly=True, samesite="strict",
        )
        return _public_fields(user, "user_id", "username", "role", "display_name")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", **get_version_info()}

    @app.get("/auth/me")
    def me(actor: dict = Depends(current_user)):
        return _public_fields(actor, "user_id", "username", "role", "display_name")

    @app.post("/auth/logout", status_code=204)
    def logout(request: Request):
        actor = active_session_user(request)
        if actor is not None:
            peer = request.client.host if request.client is not None else ""
            _record_auth_event(
                "auth.logout",
                actor_id=actor["user_id"],
                provenance={"username": actor["username"], "ip": peer[:64]},
            )
        response = Response(status_code=204)
        response.delete_cookie(cookie_name, path="/", secure=secure_cookies, httponly=True, samesite="strict")
        return response

    @app.post("/projects", status_code=201)
    def new_project(body: NewProject, actor: dict = Depends(current_user)):
        return _project_view(db.create_project(actor["user_id"], body.name))

    @app.get("/projects")
    def projects(actor: dict = Depends(current_user)):
        return [_project_view(row) for row in db.list_projects(actor["user_id"])]

    @app.get("/projects/{project_id}")
    def project(project_id: OpaqueID, actor: dict = Depends(current_user)):
        return _project_view(db.get_project(actor["user_id"], project_id))

    @app.patch("/projects/{project_id}")
    def edit_project(project_id: OpaqueID, body: EditProject, actor: dict = Depends(current_user)):
        return _project_view(
            db.update_project(actor["user_id"], project_id, name=body.name, expected_revision=body.expected_revision)
        )

    @app.delete("/projects/{project_id}", status_code=204)
    def delete_project(
        project_id: OpaqueID, expected_revision: Annotated[int, Query(ge=0, le=2**63 - 1)],
        actor: dict = Depends(current_user),
    ):
        try:
            db.delete_project(actor["user_id"], project_id, expected_revision=expected_revision)
        except ProjectDeleteConflict as error:
            message = str(error)
            return JSONResponse({"detail": message, "error": {"code": error.code, "message": message}}, status_code=409)
        return Response(status_code=204)

    @app.get("/projects/{project_id}/runs")
    def runs(project_id: OpaqueID, actor: dict = Depends(current_user)):
        return [_run_view(_with_write_scope(engine, row)) for row in db.list_runs(actor["user_id"], project_id)]

    @app.post("/projects/{project_id}/runs", status_code=201)
    def start(request: Request, project_id: OpaqueID, body: StartRun, key: CommandKey, actor: dict = Depends(current_user)):
        owned_project(project_id, actor)
        if body.stop_after_node is not None and actor["role"] != "superadmin":
            raise NotFound()
        request_hash = _command_fingerprint("start", body)
        previous = db.command_replay(actor["user_id"], project_id, key, request_hash)
        if previous is not None:
            return _run_result(request, previous)
        trace_id, span_id = getattr(request.state, "trace_ids", (None, None))
        if body.tender_input_id:
            saved_confirmation = None
            saved_materials: list[dict] = []
            if body.pipeline == "semi_finished_agent" and body.apply_project_confirmation:
                from .project_confirmations import ProjectConfirmationPayload, load_confirmation_record

                with db._transaction() as check_conn:
                    db._actor(check_conn, actor["user_id"])
                    conf_row = load_confirmation_record(check_conn, project_id)
                if conf_row is not None:
                    parsed_conf = ProjectConfirmationPayload.model_validate(conf_row.get("payload_json") or {})
                    if not parsed_conf.is_empty():
                        saved_confirmation = parsed_conf
                        saved_materials = library.materials(actor["user_id"])

            def stage_factory(connection):
                frozen = library.freeze_for_run(connection, actor["user_id"], project_id,
                                                body.tender_input_id, body.supplement_input_ids,
                                                tender_attachment_input_ids=body.tender_attachment_input_ids,
                                                tender_embedded_files=body.tender_embedded_files,
                                                pipeline=body.pipeline)
                origin = (db._run(connection, project_id, body.reuse_model_responses_from_run_id)
                          if body.reuse_model_responses_from_run_id else None)
                initial = frozen.initial_input
                tender_sha = frozen.input_rows[0]["sha256"]
                existing_decisions = None
                if body.project_decisions is not None:
                    if body.project_decisions.tender_sha256 != tender_sha:
                        raise Conflict("Project decisions are bound to another tender.")
                    existing_decisions = [row.model_dump() for row in body.project_decisions.decisions]
                decisions_doc = None
                if saved_confirmation is not None:
                    from .project_confirmations import confirmation_to_decisions

                    decisions_doc = confirmation_to_decisions(
                        saved_confirmation, saved_materials, tender_sha, existing_decisions=existing_decisions,
                    )
                elif body.project_decisions is not None:
                    decisions_doc = body.project_decisions.model_dump()
                if decisions_doc is not None:
                    reference = engine.store.put_json(uuid4().hex, "project-decisions", decisions_doc)
                    initial = {**initial, "platform_project_decisions": {
                        "sha256": reference["sha256"], "path": str(engine.store.resolve(reference["path"]))}}
                if body.pipeline == "semi_finished_agent":
                    try:
                        from .tender_unpack import load_matching_unpack_blueprint

                        all_tender_shas = [
                            row["sha256"] for row in frozen.input_rows
                            if row.get("purpose") == "tender" and row.get("sha256")
                        ] or [tender_sha]
                        blueprint = load_matching_unpack_blueprint(
                            db, actor["user_id"], all_tender_shas, unpack_id=body.source_unpack_id, connection=connection,
                        )
                    except Exception:
                        blueprint = None
                    if blueprint is not None:
                        bp_ref = engine.store.put_json(uuid4().hex, "tender-unpack-blueprint", blueprint)
                        initial = {**initial, "platform_tender_unpack": {
                            "sha256": bp_ref["sha256"], "path": str(engine.store.resolve(bp_ref["path"]))}}
                recovery = None
                if body.pipeline == "semi_finished_agent" and (body.backend or engine.backend) == "deepseek":
                    recovery = discover_recovery(engine.store, db, connection, project_id, initial)
                staged = engine.stage_new(initial, pause_before_writing=body.pause_before_writing,
                                          model_response_origin=origin,
                                          tender_embedded_max_bytes=library.max_upload_bytes if body.tender_embedded_files else None,
                                          pipeline=body.pipeline, backend=body.backend, tender_ocr_recovery=recovery,
                                          allow_protected_pricing_detail=body.allow_protected_pricing_detail,
                                          write_scope=body.write_scope)
                return staged, lambda connection, run_id: frozen.persist(connection, project_id, run_id)

            return _run_result(request, db.create_run(
                actor["user_id"], project_id, key, request_hash, stage_factory=stage_factory,
                pause_after="N3" if body.pause_before_writing else body.stop_after_node,
                trace_id=trace_id, span_id=span_id,
            ))
        initial_input = _read_fixture(staging_root, actor["user_id"], body.fixture_id)
        staged = engine.stage_new(initial_input, fixture=True)
        return _run_result(request, db.create_run(
            actor["user_id"], project_id, key, request_hash, state_ref=staged.state_ref,
            state=staged.state, pause_after=body.stop_after_node, trace_id=trace_id, span_id=span_id,
        ))

    @app.get("/projects/{project_id}/runs/{run_id}")
    def run(request: Request, project_id: OpaqueID, run_id: OpaqueID, actor: dict = Depends(current_user)):
        row = db.get_run(actor["user_id"], project_id, run_id)
        result = _run_result(request, row)
        result.update(result_view(db, engine, actor["user_id"], row))
        return result

    @app.post("/projects/{project_id}/runs/{run_id}/cancel")
    def cancel(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: RunCommand, key: CommandKey,
        actor: dict = Depends(current_user),
    ):
        request_hash = _command_fingerprint("cancel", body, run_id)
        return _run_result(request, db.cancel(
            actor["user_id"], project_id, run_id, key, request_hash, expected_revision=body.expected_revision,
        ))

    @app.post("/projects/{project_id}/runs/{run_id}/resume")
    def resume(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: RunCommand, key: CommandKey,
        actor: dict = Depends(current_user),
    ):
        parent = db.get_run(actor["user_id"], project_id, run_id)
        if (parent["status"] == "failed" and parent["error_code"] == "RUN_BUDGET_EXECUTION_SECONDS"
                and parent["cursor"] >= 4):
            return fork_command(
                request, project_id, run_id, body, key, actor, "resume", lambda: engine.stage_execution_recovery(run_id)
            )
        request_hash = _command_fingerprint("resume", body, run_id)
        return _run_result(request, db.resume(
            actor["user_id"], project_id, run_id, key, request_hash, expected_revision=body.expected_revision,
        ))

    @app.post("/projects/{project_id}/runs/{run_id}/step")
    def step(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: StepRun, key: CommandKey,
        actor: dict = Depends(administrator),
    ):
        request_hash = _command_fingerprint("step", body, run_id)
        return _run_result(request, db.resume(
            actor["user_id"], project_id, run_id, key, request_hash,
            expected_revision=body.expected_revision, pause_after=body.stop_after_node,
        ))

    def fork_command(
        request: Request, project_id: str, run_id: str, body: RunCommand, key: str, actor: dict,
        action: str, stage: Callable[[], StagedRun],
    ) -> dict:
        owned_project(project_id, actor)
        parent = db.get_run(actor["user_id"], project_id, run_id)
        request_hash = _command_fingerprint(action, body, run_id)
        previous = db.command_replay(actor["user_id"], project_id, key, request_hash)
        if previous is not None:
            return _run_result(request, previous)
        if parent["revision"] != body.expected_revision:
            raise Conflict()
        staged = stage()
        trace_id, span_id = getattr(request.state, "trace_ids", (None, None))
        return _run_result(request, db.create_run(
            actor["user_id"], project_id, key, request_hash, state_ref=staged.state_ref,
            state=staged.state, expected_revision=body.expected_revision, trace_id=trace_id, span_id=span_id,
        ))

    @app.post("/projects/{project_id}/runs/{run_id}/rerun", status_code=201)
    def rerun(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: Rerun, key: CommandKey,
        actor: dict = Depends(current_user),
    ):
        return fork_command(
            request, project_id, run_id, body, key, actor, "rerun", lambda: engine.stage_fork(run_id, body.from_node)
        )

    @app.post("/projects/{project_id}/runs/{run_id}/repair", status_code=201)
    def repair(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: RunCommand, key: CommandKey,
        actor: dict = Depends(current_user),
    ):
        try:
            return fork_command(
                request, project_id, run_id, body, key, actor, "repair", lambda: engine.stage_repair(run_id)
            )
        except RuntimeContractError:
            return _problem(409, "repair_unavailable")

    @app.post("/projects/{project_id}/runs/{run_id}/republish", status_code=201)
    def republish(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, body: RepublishRun, key: CommandKey,
        actor: dict = Depends(current_user),
    ):
        def _stage():
            snapshot = None
            if body.apply_confirmation:
                from .project_confirmations import ProjectConfirmationPayload, get_project_confirmation

                view = get_project_confirmation(db, library, actor, project_id)
                parsed = ProjectConfirmationPayload.model_validate(view["payload"])
                if parsed.is_empty():
                    raise Conflict("项目确认清单为空，请先选择至少 1 项人员、业绩或投标参数。")
                snapshot = {
                    "revision": view["revision"],
                    "payload": view["payload"],
                    "resolved": view["resolved"],
                    "warnings": view["warnings"],
                }
            return engine.stage_republish(
                run_id,
                allow_degraded=body.allow_degraded,
                confirmation_snapshot=snapshot,
                revision_mode=body.revision_mode,
            )

        return fork_command(request, project_id, run_id, body, key, actor, "republish", _stage)

    @app.get("/projects/{project_id}/runs/{run_id}/artifacts")
    def artifacts(project_id: OpaqueID, run_id: OpaqueID, actor: dict = Depends(current_user)):
        rows = db.list_artifacts(actor["user_id"], project_id, run_id)
        return [_artifact_view(row) for row in rows if row["role"] in _DELIVERY_NAMES]

    @app.get("/projects/{project_id}/runs/{run_id}/artifacts/{artifact_id}")
    def download(request: Request, project_id: OpaqueID, run_id: OpaqueID, artifact_id: OpaqueID,
                 actor: dict = Depends(current_user)):
        row = db.get_artifact(actor["user_id"], project_id, run_id, artifact_id)
        name = delivery_name(row["role"], row.get("pipeline", "automatic"))
        if name is None:
            raise NotFound()
        request.state.run = {"project_id": project_id, "run_id": run_id, "artifact_id": row["artifact_id"],
                             "artifact_role": row["role"]}
        filename = quote(name, safe="")
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}
        if hasattr(engine.store, "verify_path"):
            return FileResponse(engine.store.verify_path(row), media_type=_DOCX, headers=headers)
        return Response(engine.store.read_bytes(row), media_type=_DOCX, headers=headers)

    @app.get("/projects/{project_id}/runs/{run_id}/diagnostics")
    def diagnostics(project_id: OpaqueID, run_id: OpaqueID, actor: dict = Depends(administrator)):
        from ..deepseek_pricing import (
            DEEPSEEK_DEFAULT_MODEL,
            DEEPSEEK_PRICING_SOURCE,
            DEEPSEEK_PROVIDER_NAME,
            OCR_PAGE_PRICE_CNY,
            OFF_PEAK_MULTIPLIER,
            legacy_usd_to_peak_cny,
            pricing_tier_at,
            recalculate_run_cny,
        )

        report = db.get_diagnostics(actor["user_id"], project_id, run_id)
        ocr_calls = 0
        ocr_cny = Decimal(0)
        attempt_known_cny = Decimal(0)
        attempt_peak_cny = Decimal(0)
        attempt_upper_cny = Decimal(0)
        attempt_peak_calls = 0
        attempt_off_peak_calls = 0
        for row in report.get("provider_call_attempts") or ():
            if row.get("call_kind") == "ocr":
                ocr_calls += 1
                row["currency"] = "CNY"
                row["pricing_tier"] = "flat_ocr"
                row["estimated_upper_cny"] = str(OCR_PAGE_PRICE_CNY)
                if row.get("transport_status") == "response_received":
                    row["known_usage_cost_cny"] = str(OCR_PAGE_PRICE_CNY)
                    ocr_cny += OCR_PAGE_PRICE_CNY
                else:
                    row["known_usage_cost_cny"] = None
                attempt_upper_cny += OCR_PAGE_PRICE_CNY
            else:
                tier = pricing_tier_at(row.get("reserved_at"))
                mult = OFF_PEAK_MULTIPLIER if tier == "off_peak" else Decimal("1")
                peak_known = legacy_usd_to_peak_cny(row.get("known_usage_cost_estimate_usd"))
                actual_known = (peak_known * mult) if peak_known is not None else None
                upper_cny = legacy_usd_to_peak_cny(row.get("estimated_upper_usd")) or Decimal(0)
                row["currency"] = "CNY"
                row["pricing_tier"] = tier
                row["known_usage_cost_cny"] = str(actual_known) if actual_known is not None else None
                row["estimated_upper_cny"] = str(upper_cny)
                attempt_upper_cny += upper_cny
                if actual_known is not None and peak_known is not None:
                    attempt_known_cny += actual_known
                    attempt_peak_cny += peak_known
                    if tier == "off_peak":
                        attempt_off_peak_calls += 1
                    else:
                        attempt_peak_calls += 1

        sdk_recalc = recalculate_run_cny(engine.store.root, run_id)
        if sdk_recalc is not None:
            model_cny = Decimal(sdk_recalc["known_usage_cost_cny"])
            peak_cny = Decimal(sdk_recalc["peak_list_cost_cny"])
            report["billing_cny"] = {
                "currency": "CNY",
                "provider": DEEPSEEK_PROVIDER_NAME,
                "model": DEEPSEEK_DEFAULT_MODEL,
                "pricing_source": sdk_recalc["pricing_source"],
                "pricing_basis": sdk_recalc["pricing_basis"],
                "known_usage_cost_cny": sdk_recalc["known_usage_cost_cny"],
                "peak_list_cost_cny": sdk_recalc["peak_list_cost_cny"],
                "off_peak_saved_cny": sdk_recalc["off_peak_saved_cny"],
                "cache_saved_cny": sdk_recalc["cache_saved_cny"],
                "estimated_upper_cny": str(max(peak_cny, attempt_upper_cny)),
                "peak_calls": sdk_recalc["peak_calls"],
                "off_peak_calls": sdk_recalc["off_peak_calls"],
                "cache_hit_tokens": sdk_recalc["cache_hit_tokens"],
                "cache_miss_tokens": sdk_recalc["cache_miss_tokens"],
                "output_tokens": sdk_recalc["output_tokens"],
                "ocr_calls": ocr_calls,
                "ocr_estimated_cny": str(ocr_cny),
                "total_cost_cny": str(model_cny + ocr_cny),
            }
        else:
            report["billing_cny"] = {
                "currency": "CNY",
                "provider": DEEPSEEK_PROVIDER_NAME,
                "model": DEEPSEEK_DEFAULT_MODEL,
                "pricing_source": DEEPSEEK_PRICING_SOURCE,
                "pricing_basis": "deepseek_official_cny_with_discounts" if (attempt_peak_calls + attempt_off_peak_calls) else "deepseek_official_cny_zero",
                "known_usage_cost_cny": str(attempt_known_cny),
                "peak_list_cost_cny": str(attempt_peak_cny),
                "off_peak_saved_cny": str(attempt_peak_cny - attempt_known_cny),
                "cache_saved_cny": "0",
                "estimated_upper_cny": str(attempt_upper_cny),
                "peak_calls": attempt_peak_calls,
                "off_peak_calls": attempt_off_peak_calls,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
                "output_tokens": 0,
                "ocr_calls": ocr_calls,
                "ocr_estimated_cny": str(ocr_cny),
                "total_cost_cny": str(attempt_known_cny + ocr_cny),
            }
        report["observability"] = observer.health() if observer is not None else {"events": "disabled", "spans": "disabled"}
        report["artifacts"] = [
            _artifact_view(row) for row in db.list_artifacts(actor["user_id"], project_id, run_id, diagnostic=True)
        ]
        return jsonable_encoder(report)

    @app.get("/projects/{project_id}/runs/{run_id}/diagnostics/artifacts/{artifact_id}")
    def download_diagnostic(
        request: Request, project_id: OpaqueID, run_id: OpaqueID, artifact_id: OpaqueID,
        actor: dict = Depends(administrator),
    ):
        row = db.get_artifact(actor["user_id"], project_id, run_id, artifact_id, diagnostic=True)
        request.state.run = {"project_id": project_id, "run_id": run_id, "artifact_id": row["artifact_id"],
                             "artifact_role": "diagnostic"}
        headers = {"Content-Disposition": 'attachment; filename="diagnostic"'}
        if hasattr(engine.store, "verify_path"):
            return FileResponse(engine.store.verify_path(row), media_type="application/octet-stream", headers=headers)
        return Response(engine.store.read_bytes(row), media_type="application/octet-stream", headers=headers)

    from .admin_api import install_admin_routes
    from .delivery_tools_api import install_delivery_tools_routes
    from .final_bid_audit_api import install_final_bid_audit_routes
    from .project_confirmations import install_project_confirmation_routes
    from .standalone_bid_audit_api import install_standalone_bid_audit_routes
    from .tender_unpack_api import install_tender_unpack_routes

    install_admin_routes(app, db, administrator, observer=observer)
    install_library_routes(app, library, current_user)
    install_chat_routes(app, library, current_user)
    install_notification_routes(app, db, current_user)
    install_project_confirmation_routes(app, db, library, current_user, owned_project)
    install_final_bid_audit_routes(app, db, library, current_user)
    install_standalone_bid_audit_routes(app, db, library, current_user)
    install_tender_unpack_routes(app, db, library, current_user)
    install_delivery_tools_routes(app, db, library, current_user)
    register_pre_writing(app, db, engine, library, current_user, owned_project)
    install_web_routes(app, web_dist=web_dist)
    return app
