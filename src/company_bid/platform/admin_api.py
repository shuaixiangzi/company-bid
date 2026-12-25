"""Superadmin-only FastAPI routes for user account management and system/login/audit logs."""

from __future__ import annotations

from collections import deque
from datetime import date
import json
import logging
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Path as ApiPath, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr

from .auth import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, canonical_username, new_password_hash
from .db import AdminUserConflict, Database, NotFound

logger = logging.getLogger(__name__)


def _normalized_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid identifier")
    return UUID(value).hex


OpaqueID = Annotated[str, BeforeValidator(_normalized_id)]
UserRole = Literal["member", "superadmin"]


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateUserBody(_StrictBody):
    username: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=128)
    role: UserRole = "member"
    display_name: str = Field(default="", max_length=80)


class UpdateUserBody(_StrictBody):
    display_name: str | None = Field(default=None, max_length=80)
    role: UserRole | None = None
    active: bool | None = None


class ResetPasswordBody(_StrictBody):
    new_password: SecretStr = Field(min_length=1, max_length=128)


# Action -> (category, category_label, chinese_label, tone)
AUDIT_ACTION_META: dict[str, tuple[str, str, str, str]] = {
    "auth.login_succeeded": ("auth", "登录与认证", "账号登录成功", "success"),
    "auth.login_failed": ("auth", "登录与认证", "账号登录失败", "danger"),
    "auth.login_rate_limited": ("auth", "登录与认证", "登录触发频控拦截", "warning"),
    "auth.logout": ("auth", "登录与认证", "安全退出登录", "muted"),
    "admin.user.created": ("admin", "用户管理", "新建登录账号", "info"),
    "admin.user.updated": ("admin", "用户管理", "修改账号信息/角色", "info"),
    "admin.user.disabled": ("admin", "用户管理", "停用登录账号", "warning"),
    "admin.user.enabled": ("admin", "用户管理", "启用登录账号", "success"),
    "admin.user.password_reset": ("admin", "用户管理", "重置账号密码", "warning"),
    "diagnostics.viewed": ("admin", "系统调试", "查看运行诊断", "muted"),
    "diagnostics.listed": ("admin", "系统调试", "查看诊断产物列表", "muted"),
    "diagnostics.downloaded": ("admin", "系统调试", "下载诊断产物", "info"),
    "project.created": ("project", "项目管理", "新建标书项目", "info"),
    "project.updated": ("project", "项目管理", "重命名标书项目", "info"),
    "project.deleted": ("project", "项目管理", "删除标书项目", "warning"),
    "project.input_uploaded": ("project", "项目管理", "上传项目文件", "info"),
    "project.input_deleted": ("project", "项目管理", "移除项目文件", "warning"),
    "project.confirmation_updated": ("project", "项目管理", "保存写标前项目确认", "info"),
    "run.queued": ("run", "标书生成", "发起标书制作任务", "info"),
    "run.forked": ("run", "标书生成", "派生重跑/修订任务", "info"),
    "run.claimed": ("run", "标书生成", "工作进程认领任务", "muted"),
    "run.succeeded": ("run", "标书生成", "标书制作完成出稿", "success"),
    "run.failed": ("run", "标书生成", "标书制作异常停止", "danger"),
    "run.cancelled": ("run", "标书生成", "标书任务已取消", "warning"),
    "run.cancel_requested": ("run", "标书生成", "请求取消标书任务", "warning"),
    "run.resumed": ("run", "标书生成", "恢复执行标书任务", "info"),
    "run.paused_debug": ("run", "标书生成", "调试断点暂停", "muted"),
    "run.retry_wait": ("run", "标书生成", "任务等待自动重试", "warning"),
    "run.lease_expired": ("run", "标书生成", "任务租约超时回收", "warning"),
    "final_bid_audit.created": ("audit_check", "终稿体检", "上传终稿并执行体检", "info"),
    "final_bid_audit.ai_reviewed": ("audit_check", "终稿体检", "执行 AI 语义深度复核", "info"),
    "standalone_audit.created": ("audit_check", "独立审标", "发起独立成品标书审核", "info"),
    "standalone_audit.version_added": ("audit_check", "独立审标", "上传修订版标书复审", "info"),
    "standalone_audit.ai_reviewed": ("audit_check", "独立审标", "执行独立审标 AI 深度复核", "info"),
    "standalone_audit.exported": ("audit_check", "独立审标", "导出独立审标报告", "info"),
    "standalone_audit.archived": ("audit_check", "独立审标", "归档独立审标记录", "warning"),
    "company.profile_revised": ("library", "公司档案", "更新公司主体画像", "info"),
    "company.material_version_added": ("library", "公司档案", "上传/新增公司资料", "info"),
    "company.material_version_changed": ("library", "公司档案", "变更公司资料状态", "info"),
    "company.material_group_renamed": ("library", "公司档案", "重命名资料分组", "info"),
    "company.material_batch_status_changed": ("library", "公司档案", "批量调整资料状态", "info"),
    "company.personnel_group_status_changed": ("library", "公司档案", "更新人员在职/派驻状态", "info"),
    "company.personnel_social_security_updated": ("library", "公司档案", "更新月度社保核对", "info"),
    "company.archive_batch_imported": ("library", "公司档案", "批量导入公司档案", "info"),
    "company.archive.card_updated": ("library", "公司档案", "编辑档案结构化卡片", "info"),
    "company.archive.page_roles_updated": ("library", "公司档案", "调整 PDF 页角色标注", "info"),
    "company.archive.entities_batch_verified": ("library", "公司档案", "批量确认档案核验状态", "success"),
    "company.archive.sub_items_update": ("library", "公司档案", "更新合同分项清单", "info"),
    "company.archive.personnel_roles_update": ("library", "公司档案", "更新合同人员角色绑定", "info"),
    "company.archive.outbox_drain": ("library", "公司档案", "刷新档案检索索引队列", "muted"),
    "company.archive.integrity_audit": ("library", "公司档案", "执行档案磁盘完整性巡检", "muted"),
    "company.assistant.export_docx": ("assistant", "档案助手", "导出档案汇总 Word", "info"),
    "company.assistant.intake_commit": ("assistant", "档案助手", "确认入库档案材料", "success"),
    "company.assistant.chat_tool_called": ("assistant", "档案助手", "调用档案助手工具", "muted"),
}


def classify_audit_action(action: str) -> tuple[str, str, str, str]:
    if action in AUDIT_ACTION_META:
        return AUDIT_ACTION_META[action]
    if action.startswith("auth."):
        return ("auth", "登录与认证", action, "info")
    if action.startswith(("admin.", "diagnostics.")):
        return ("admin", "系统管理", action, "info")
    if action.startswith("project."):
        return ("project", "项目管理", action, "info")
    if action.startswith("run."):
        return ("run", "标书生成", action, "info")
    if action.startswith("final_bid_audit."):
        return ("audit_check", "终稿体检", action, "info")
    if action.startswith("company.assistant."):
        return ("assistant", "档案助手", action, "info")
    if action.startswith("company."):
        return ("library", "公司档案", action, "info")
    return ("other", "其他事件", action, "muted")


def _summarize_provenance(action: str, provenance: dict | None, project_name: str | None) -> str:
    parts: list[str] = []
    prov = provenance if isinstance(provenance, dict) else {}

    if action.startswith("auth."):
        uname = prov.get("username")
        ip = prov.get("ip")
        reason = prov.get("reason")
        if uname:
            parts.append(f"账号：{uname}")
        if reason == "account_disabled":
            parts.append("原因：账号已停用")
        elif reason == "invalid_credentials":
            parts.append("原因：用户名或密码错误")
        if ip:
            parts.append(f"来源 IP：{ip}")
        return " · ".join(parts)

    if action.startswith("admin.user."):
        target = prov.get("target_username")
        if target:
            parts.append(f"目标账号：{target}")
        role = prov.get("role")
        if role:
            parts.append(f"角色：{'超级管理员' if role == 'superadmin' else '经办人'}")
        changes = prov.get("changes")
        if isinstance(changes, dict):
            if "role" in changes:
                to_role = changes["role"].get("to")
                parts.append(f"角色改为：{'超级管理员' if to_role == 'superadmin' else '经办人'}")
            if "active" in changes:
                parts.append("状态改为：启用" if changes["active"].get("to") else "状态改为：停用")
            if "display_name" in changes:
                parts.append(f"姓名改为：{changes['display_name'].get('to') or '（空）'}")
        return " · ".join(parts)

    if action == "final_bid_audit.ai_reviewed":
        if project_name:
            parts.append(f"项目：{project_name}")
        if prov.get("version_no"):
            parts.append(f"终稿 v{prov['version_no']}")
        if prov.get("finding_count") is not None:
            parts.append(f"建议 {prov['finding_count']} 条（高风险 {prov.get('high_count', 0)}）")
        if prov.get("cost_cny"):
            parts.append(f"费用 ¥{prov['cost_cny']}")
        return " · ".join(parts)

    if project_name:
        parts.append(f"项目：{project_name}")
    for key, label in (("tool_name", "工具"), ("session_id", "会话"), ("ip", "IP")):
        val = prov.get(key)
        if val:
            parts.append(f"{label}：{str(val)[:48]}")
    return " · ".join(parts)


def _error_json(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"detail": message, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _read_recent_request_logs(
    events_path: Path | None,
    *,
    status_group: str = "all",
    route_filter: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """Bounded reverse-tail reader over PlatformObserver's metadata-only `events.jsonl`."""
    bounded_limit = max(1, min(int(limit), 300))
    if events_path is None or not events_path.is_file():
        return {
            "items": [],
            "total_scanned": 0,
            "summary": {"count": 0, "errors_5xx": 0, "errors_4xx": 0, "avg_elapsed_ms": 0},
        }

    # Read at most the last 768 KiB so huge log files stay fast (<10ms)
    max_tail_bytes = 768 * 1024
    try:
        size = events_path.stat().st_size
        with events_path.open("rb") as fh:
            if size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
                fh.readline()  # discard partial first line
            raw_lines = fh.read().splitlines()
    except OSError:
        return {
            "items": [],
            "total_scanned": 0,
            "summary": {"count": 0, "errors_5xx": 0, "errors_4xx": 0, "avg_elapsed_ms": 0},
        }

    route_q = (route_filter or "").strip().lower()
    matched: deque[dict[str, Any]] = deque(maxlen=bounded_limit)
    total_scanned = 0
    errors_5xx = 0
    errors_4xx = 0
    elapsed_sum = 0
    elapsed_cnt = 0

    for raw in reversed(raw_lines):
        if not raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        total_scanned += 1
        http_status = int(obj.get("http_status") or 0)
        elapsed_ms = int(obj.get("elapsed_ms") or 0)
        route = str(obj.get("route") or "")

        if http_status >= 500:
            errors_5xx += 1
        elif http_status >= 400:
            errors_4xx += 1
        elapsed_sum += elapsed_ms
        elapsed_cnt += 1

        if status_group == "2xx" and not (200 <= http_status < 300):
            continue
        if status_group == "4xx" and not (400 <= http_status < 500):
            continue
        if status_group == "5xx" and http_status < 500:
            continue
        if route_q and route_q not in route.lower():
            continue

        if len(matched) < bounded_limit:
            matched.append(
                {
                    "time": obj.get("time"),
                    "event": obj.get("event", "api.request"),
                    "request_id": obj.get("request_id"),
                    "trace_id": obj.get("trace_id"),
                    "span_id": obj.get("span_id"),
                    "route": route,
                    "http_status": http_status,
                    "elapsed_ms": elapsed_ms,
                    "project_id": obj.get("project_id"),
                    "run_id": obj.get("run_id"),
                    "artifact_role": obj.get("artifact_role"),
                }
            )

    return {
        "items": list(matched),
        "total_scanned": total_scanned,
        "summary": {
            "count": total_scanned,
            "errors_5xx": errors_5xx,
            "errors_4xx": errors_4xx,
            "avg_elapsed_ms": round(elapsed_sum / elapsed_cnt) if elapsed_cnt else 0,
        },
    }


def _serialize_user_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "display_name": row.get("display_name") or "",
        "role": row["role"],
        "active": bool(row["active"]),
        "created_at": row["created_at"].isoformat() if hasattr(row.get("created_at"), "isoformat") else row.get("created_at"),
        "updated_at": row["updated_at"].isoformat() if hasattr(row.get("updated_at"), "isoformat") else row.get("updated_at"),
        "last_login_at": row["last_login_at"].isoformat() if hasattr(row.get("last_login_at"), "isoformat") else row.get("last_login_at"),
        "last_login_ip": row.get("last_login_ip"),
        "password_changed_at": (
            row["password_changed_at"].isoformat()
            if hasattr(row.get("password_changed_at"), "isoformat")
            else row.get("password_changed_at")
        ),
        "project_count": int(row.get("project_count") or 0),
        "run_count": int(row.get("run_count") or 0),
        "last_activity_at": (
            row["last_activity_at"].isoformat()
            if hasattr(row.get("last_activity_at"), "isoformat")
            else row.get("last_activity_at")
        ),
    }


def install_admin_routes(app: FastAPI, db: Database, administrator, observer=None) -> None:
    router = APIRouter(prefix="/admin", tags=["admin"])

    @router.get("/users")
    def list_users(actor: dict = Depends(administrator)):
        res = db.list_users_admin(actor["user_id"])
        return {
            "items": [_serialize_user_row(r) for r in res["items"]],
            "summary": res["summary"],
        }

    @router.post("/users", status_code=201)
    def create_user(body: CreateUserBody, actor: dict = Depends(administrator)):
        try:
            username = canonical_username(body.username)
        except ValueError:
            return _error_json(
                422,
                "invalid_username",
                "用户名须为 2～64 位，支持中文、字母、数字及下划线/点/连字符（不能含空格）。",
            )
        try:
            pwd_hash = new_password_hash(body.password.get_secret_value())
        except ValueError:
            return _error_json(
                422,
                "invalid_password_length",
                f"密码长度必须为 {MIN_PASSWORD_LENGTH}～{MAX_PASSWORD_LENGTH} 位字符。",
            )
        try:
            row = db.create_user_admin(
                actor["user_id"],
                username=username,
                password_hash=pwd_hash,
                role=body.role,
                display_name=body.display_name,
            )
        except AdminUserConflict as exc:
            return _error_json(409, exc.code, str(exc))
        return _serialize_user_row(row)

    @router.patch("/users/{user_id}")
    def update_user(
        user_id: OpaqueID,
        body: UpdateUserBody,
        actor: dict = Depends(administrator),
    ):
        if body.display_name is None and body.role is None and body.active is None:
            return _error_json(422, "no_changes_provided", "请至少指定一项需要修改的字段。")
        try:
            row = db.update_user_admin(
                actor["user_id"],
                user_id,
                display_name=body.display_name,
                role=body.role,
                active=body.active,
            )
        except AdminUserConflict as exc:
            return _error_json(409, exc.code, str(exc))
        except NotFound:
            raise
        return _serialize_user_row(row)

    @router.post("/users/{user_id}/reset-password")
    def reset_password(
        user_id: OpaqueID,
        body: ResetPasswordBody,
        actor: dict = Depends(administrator),
    ):
        try:
            pwd_hash = new_password_hash(body.new_password.get_secret_value())
        except ValueError:
            return _error_json(
                422,
                "invalid_password_length",
                f"新密码长度必须为 {MIN_PASSWORD_LENGTH}～{MAX_PASSWORD_LENGTH} 位字符。",
            )
        row = db.reset_user_password_admin(actor["user_id"], user_id, password_hash=pwd_hash)
        return jsonable_encoder(
            {
                "user_id": row["user_id"],
                "username": row["username"],
                "password_changed_at": row.get("password_changed_at"),
                "updated_at": row.get("updated_at"),
            }
        )

    @router.get("/logs/audit")
    def list_audit_logs(
        category: Literal["all", "auth", "admin", "project", "run", "audit_check", "library", "assistant"] = Query(default="all"),
        action: str | None = Query(default=None, max_length=100),
        actor_id: str | None = Query(default=None, max_length=64),
        keyword: str | None = Query(default=None, max_length=100),
        date_from: str | None = Query(default=None, max_length=16),
        date_to: str | None = Query(default=None, max_length=16),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=100_000),
        actor: dict = Depends(administrator),
    ):
        for label_name, raw_d in (("date_from", date_from), ("date_to", date_to)):
            if raw_d:
                try:
                    date.fromisoformat(raw_d[:10])
                except ValueError:
                    return _error_json(422, "invalid_date_filter", f"{label_name} 日期格式须为 YYYY-MM-DD。")
        clean_actor_filter = None
        if actor_id:
            if actor_id == "__system__":
                clean_actor_filter = "__system__"
            else:
                try:
                    clean_actor_filter = UUID(actor_id).hex
                except ValueError:
                    return _error_json(422, "invalid_actor_filter", "操作人筛选 ID 格式不正确。")

        data = db.list_audit_events_admin(
            actor["user_id"],
            category=None if category == "all" else category,
            action=action,
            filter_actor_id=clean_actor_filter,
            keyword=keyword,
            date_from=date_from[:10] if date_from else None,
            date_to=date_to[:10] if date_to else None,
            limit=limit,
            offset=offset,
        )

        items = []
        for r in data["items"]:
            cat, cat_label, act_label, tone = classify_audit_action(str(r["action"]))
            prov = r.get("provenance") if isinstance(r.get("provenance"), dict) else None
            items.append(
                {
                    "event_id": int(r["event_id"]),
                    "action": r["action"],
                    "action_label": act_label,
                    "category": cat,
                    "category_label": cat_label,
                    "tone": tone,
                    "actor_id": r["actor_id"],
                    "actor_username": r.get("actor_username") or ("系统/后台" if not r["actor_id"] else ""),
                    "actor_display_name": r.get("actor_display_name") or "",
                    "actor_role": r.get("actor_role"),
                    "project_id": r.get("project_id"),
                    "project_name": r.get("project_name"),
                    "run_id": r.get("run_id"),
                    "detail_summary": _summarize_provenance(str(r["action"]), prov, r.get("project_name")),
                    "provenance": prov,
                    "created_at": r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else r.get("created_at"),
                }
            )

        return {
            "items": items,
            "total": int(data["total"]),
            "limit": int(data["limit"]),
            "offset": int(data["offset"]),
            "stats": data["stats"],
            "actors": [
                {
                    "user_id": u["user_id"],
                    "username": u["username"],
                    "display_name": u.get("display_name") or "",
                    "role": u["role"],
                    "active": bool(u["active"]),
                }
                for u in data["actors"]
            ],
        }

    @router.get("/logs/requests")
    def list_request_logs(
        status_group: Literal["all", "2xx", "4xx", "5xx"] = Query(default="all"),
        route: str = Query(default="", max_length=100),
        limit: int = Query(default=100, ge=1, le=300),
        actor: dict = Depends(administrator),
    ):
        # Touch superadmin guard cleanly in DB as well
        if hasattr(db, "get_user"):
            check = db.get_user(actor["user_id"])
            if not check or not check.get("active") or check.get("role") != "superadmin":
                raise NotFound("Resource unavailable.")
        events_path = None
        health = {"events": "disabled", "spans": "disabled", "otel_export": "disabled"}
        if observer is not None:
            health = observer.health()
            obs_dir = getattr(observer, "_directory", None)
            if obs_dir is not None:
                events_path = Path(obs_dir) / "events.jsonl"
        result = _read_recent_request_logs(
            events_path,
            status_group=status_group,
            route_filter=route,
            limit=limit,
        )
        return {
            **result,
            "observability": health,
        }

    app.include_router(router)
