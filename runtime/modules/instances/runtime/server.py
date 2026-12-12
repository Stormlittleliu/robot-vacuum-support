# -*- coding: utf-8 -*-
"""FastAPI instance product API (v1) for one artifact + instance config.

Every route is registered under both ``/api/...`` and ``/api/v1/...``.  Startup
never builds a model or scenario: a missing model credential keeps the product
UI reachable and reports a degraded readiness instead of a false "ready".
"""
from __future__ import annotations

import inspect
import json
import logging
import mimetypes
import os
import queue
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel, ConfigDict, Field

from modules.business.protocol import VisualTurn

try:
    from .security import (
        ACCESS_TOKEN_ENV,
        ADMIN_TOKEN_ENV,
        access_auth_mode,
        access_token_from_request,
        admin_auth_mode,
        allowed_origins_from_env,
        authenticate_access,
        authenticate_admin,
        bearer_token,
        client_ip,
        configured_token,
        constant_time_equals,
        loopback_binding,
        origin_allowed,
        static_hosting_enabled,
    )
    from .store import (
        SessionBindingError,
        SessionEnded,
        SessionNotFound,
        SessionStore,
        valid_session_id,
    )
    from .worker import (
        MAX_WORKERS,
        ApprovalGone,
        SessionBusy,
        SessionCancelled,
        SessionCapacity,
        SessionManager,
    )
    from .audit import AuditLog
    from .auth_guard import AuthFailureLimiter
    from .auth_store import AuthStore, AuthSubject
    from .http_obs import RequestLogMiddleware, get_request_id
    from . import image_dialog
    from .metrics import PROMETHEUS_CONTENT_TYPE, MetricsRegistry
    from .handoff import (
        DEFAULT_OPERATOR,
        HandoffConflict,
        HandoffCorrupt,
        HandoffNotFound,
        HumanHandoffStore,
        admin_ticket_view,
        queued_for_admin,
        ticket_view,
    )
except ImportError:  # artifact runtime is flat (server/store/worker on sys.path)
    from security import (  # type: ignore
        ACCESS_TOKEN_ENV,
        ADMIN_TOKEN_ENV,
        access_auth_mode,
        access_token_from_request,
        admin_auth_mode,
        allowed_origins_from_env,
        authenticate_access,
        authenticate_admin,
        bearer_token,
        client_ip,
        configured_token,
        constant_time_equals,
        loopback_binding,
        origin_allowed,
        static_hosting_enabled,
    )
    from store import (  # type: ignore
        SessionBindingError,
        SessionEnded,
        SessionNotFound,
        SessionStore,
        valid_session_id,
    )
    from worker import (  # type: ignore
        MAX_WORKERS,
        ApprovalGone,
        SessionBusy,
        SessionCancelled,
        SessionCapacity,
        SessionManager,
    )
    from audit import AuditLog  # type: ignore
    from auth_guard import AuthFailureLimiter  # type: ignore
    from auth_store import AuthStore, AuthSubject  # type: ignore
    from http_obs import RequestLogMiddleware, get_request_id  # type: ignore
    import image_dialog  # type: ignore
    from metrics import PROMETHEUS_CONTENT_TYPE, MetricsRegistry  # type: ignore
    from handoff import (  # type: ignore
        DEFAULT_OPERATOR,
        HandoffConflict,
        HandoffCorrupt,
        HandoffNotFound,
        HumanHandoffStore,
        admin_ticket_view,
        queued_for_admin,
        ticket_view,
    )

# 业务包：平台只通过 modules.business 契约认识业务，不 import 具体业务模块。
# 默认加载仓库自带的 robot_vacuum 示例包；RVS_BUSINESS_PACK=<id> 切包，
# =none 表示纯 agent 模式（generic），此时 support 相关字段全部降级为 null。
def _load_business_pack():
    try:
        from modules.business.registry import resolve_pack
    except ImportError:  # pragma: no cover - very old artifact without the contract
        return None
    try:
        return resolve_pack(default="robot_vacuum")
    except Exception:  # noqa: BLE001 - 业务包坏了也不能让平台起不来
        import logging

        logging.getLogger("rvs.business").exception("业务包加载失败，降级为 generic 模式")
        return None


_BUSINESS_PACK = _load_business_pack()
_PACK_IMPL = _BUSINESS_PACK.pack if _BUSINESS_PACK is not None else None


def _apply_pack_asset_defaults() -> None:
    """让随包分发的语料/索引成为默认资产目录（部署挂载仍是最高优先级）。

    共享资产卷（``RVS_KNOWLEDGE_DIR`` 等）照旧可用；只有当 pack 真的自带目录
    且运维没有显式配置环境变量时，才把它设为默认，避免覆盖部署选择。
    """
    if _BUSINESS_PACK is None:
        return
    for kind, env_name in (
        ("knowledge", "RVS_KNOWLEDGE_DIR"),
        ("rag_index", "RVS_RAG_INDEX_DIR"),
    ):
        path = _BUSINESS_PACK.asset_dir(kind)
        if path is not None and not str(os.getenv(env_name, "") or "").strip():
            os.environ[env_name] = str(path)


_apply_pack_asset_defaults()
support_execution = getattr(_PACK_IMPL, "execution", None)
support_load_state = getattr(_PACK_IMPL, "load_state", None)
support_public_view = getattr(_PACK_IMPL, "public_view", None)
support_handoff_summary = getattr(_PACK_IMPL, "handoff_summary", None)

#: typed 售后状态是业务包的可选能力；缺任何一个钩子就走 generic 路径。
SUPPORT_ENABLED = bool(
    _BUSINESS_PACK is not None
    and getattr(_BUSINESS_PACK, "manifest") is not None
    and _BUSINESS_PACK.manifest.capability("typed_support_state")
    and support_execution is not None
    and support_load_state is not None
    and support_public_view is not None
    and support_handoff_summary is not None
)
_SUPPORT_INTERPRETER = support_execution.default_interpreter() if SUPPORT_ENABLED else None


def _business_pack_info() -> dict[str, Any]:
    """业务包身份（公开安全：不含路径、凭据；含数据来源声明）。"""
    if _BUSINESS_PACK is None:
        return {"pack_id": None, "mode": "generic", "version": None}
    manifest = _BUSINESS_PACK.manifest
    return {
        "pack_id": manifest.pack_id,
        "display_name": manifest.display_name,
        "version": manifest.version,
        "mode": "pack",
        "data_provenance": dict(manifest.data_provenance),
        "ui": dict(manifest.ui),
        "capabilities": dict(manifest.capabilities),
    }

def _visual_dialog_declared() -> bool:
    """Whether the loaded pack opts into the typed visual-dialog surface.

    The manifest capability is the switch: a pack that also happens to expose
    similarly named methods must not change behaviour without declaring it.
    An absent loaded pack/manifest is the historical "generic" mode, where the
    optional hooks are the only signal available.
    """
    loaded = _BUSINESS_PACK
    if loaded is None:
        return True
    manifest = getattr(loaded, "manifest", None)
    if manifest is None:
        return True
    capability = getattr(manifest, "capability", None)
    if callable(capability):
        try:
            return bool(capability("visual_dialog"))
        except Exception:  # noqa: BLE001 - malformed pack metadata
            return False
    capabilities = getattr(manifest, "capabilities", None)
    return bool(
        isinstance(capabilities, dict)
        and capabilities.get("visual_dialog")
    )


class _LazyProcedureLookup:
    """Procedure lookup that opens the knowledge store on first real use.

    Typed/legacy guided turns may not need a procedure at all (for example an
    upload request or a model-confirmation branch).  Holding the opener here
    keeps that decision with the pack while still caching the handle for later
    media/source resolution in the same turn.
    """

    def __init__(self, opener: Any) -> None:
        self._opener = opener
        self.store: Any = None

    def __call__(self, model_key: str, procedure_key: str) -> Any:
        if self.store is None:
            self.store = self._opener()
        lookup = image_dialog.procedure_lookup(self.store)
        return lookup(model_key, procedure_key)


try:
    from core.observability.turn_usage import TurnUsage
except ImportError:  # pragma: no cover - very old artifact
    TurnUsage = None  # type: ignore

try:
    from core.observability import latency
except ImportError:  # pragma: no cover - very old artifact
    latency = None  # type: ignore


def _failure_code(exc: BaseException) -> str:
    try:
        from core.llm.errors import failure_code

        return failure_code(exc)
    except Exception:  # noqa: BLE001 - very old artifact
        return "run_error"


def _failure_message(exc: BaseException) -> str:
    try:
        from core.llm.errors import safe_error_message

        return safe_error_message(exc)
    except Exception:  # noqa: BLE001 - very old artifact
        return "本轮执行失败，请重试。"


def _failure_retryable(exc: BaseException) -> bool:
    try:
        from core.llm.errors import failure_retryable

        return failure_retryable(exc)
    except Exception:  # noqa: BLE001
        return True


def _failure_requires_configuration(exc: BaseException) -> bool:
    try:
        from core.llm.errors import failure_requires_configuration

        return failure_requires_configuration(exc)
    except Exception:  # noqa: BLE001
        return False


def _failure_recoverable(exc: BaseException) -> bool:
    try:
        from core.llm.errors import failure_recoverable

        return failure_recoverable(exc)
    except Exception:  # noqa: BLE001
        return False

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


class CreateSession(BaseModel):
    workflow: str | None = None


class MessageRequest(BaseModel):
    # Text-only clients keep sending just ``prompt``.  An image-only turn is
    # possible when a valid session-scoped attachment id is supplied.
    prompt: str = Field(default="")
    attachment_ids: list[str] | None = None


class ResumeRequest(BaseModel):
    thread_id: str
    decision: bool = True


class HandoffRequestBody(BaseModel):
    request_id: str | None = None


class AdminReplyBody(BaseModel):
    message: str = Field(min_length=1)
    request_id: str = Field(min_length=1)


class AdminCloseBody(BaseModel):
    note: str = ""
    request_id: str | None = None


class AdminUserCreate(BaseModel):
    """M4.3: create one hashed credential (the token is returned only once)."""

    role: str = "user"
    subject_id: str | None = None
    expires_at: str | None = None
    note: str = ""


class ApiModel(BaseModel):
    """Response-model base that keeps forward-compatible extra fields."""

    model_config = ConfigDict(extra="allow")


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    detail: ErrorDetail


class HealthInfo(ApiModel):
    status: str
    ready: bool
    required_assets: dict[str, bool] = Field(default_factory=dict)
    needs_configuration: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class InstanceInfo(ApiModel):
    instance_id: str
    scenario: str
    version: int
    name: str
    workflows: list[str] = Field(default_factory=list)
    default_workflow: str | None = None
    api_version: str = "v1"
    status: str = "degraded"
    readiness: HealthInfo | None = None


class SessionSummary(ApiModel):
    session_id: str
    status: str | None = None
    workflow: str | None = None
    updated_at: float | int | str | None = None


class SessionListResponse(ApiModel):
    sessions: list[SessionSummary] = Field(default_factory=list)


class SessionDetail(SessionSummary):
    transcript: list[dict[str, Any]] = Field(default_factory=list)
    workspace: str | None = None
    handoff: dict[str, Any] | None = None
    support: dict[str, Any] | None = None


class CreatedSession(SessionSummary):
    workspace: str | None = None


class HandoffStatus(ApiModel):
    enabled: bool | None = True
    status: str
    ticket: dict[str, Any] | None = None
    can_request: bool | None = None


class HandoffRequestResult(ApiModel):
    ok: bool
    ticket: dict[str, Any] | None = None
    created: bool | None = None
    duplicate: bool | None = None


class AdminListResult(ApiModel):
    rows: list[dict[str, Any]] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    filter: str = "all"
    admin: dict[str, Any] = Field(default_factory=dict)


class AdminDetailResult(ApiModel):
    ticket: dict[str, Any] | None = None
    session: dict[str, Any] = Field(default_factory=dict)
    transcript: list[dict[str, Any]] = Field(default_factory=list)
    handoff: dict[str, Any] | None = None
    queued_messages: list[dict[str, Any]] = Field(default_factory=list)
    admin: dict[str, Any] = Field(default_factory=dict)


class AdminActionResult(ApiModel):
    ok: bool
    ticket: dict[str, Any] | None = None
    changed: bool | None = None
    duplicate: bool | None = None


class SimpleOk(ApiModel):
    ok: bool
    status: str | None = None
    session_id: str | None = None


class FileListResult(ApiModel):
    files: list[dict[str, Any]] = Field(default_factory=list)
    workspace: str | None = None


class UploadResult(ApiModel):
    path: str
    workspace: str


def _error(status_code: int, code: str, message: str) -> None:
    raise HTTPException(status_code=status_code, detail={"code": code, "message": message})


_LOG = logging.getLogger("rvs.instance")

API_ERROR_RESPONSES = {
    400: {"model": ErrorResponse, "description": "请求不合法"},
    401: {"model": ErrorResponse, "description": "缺少或无效的 Bearer token"},
    403: {"model": ErrorResponse, "description": "Origin/认证/权限拒绝"},
    404: {"model": ErrorResponse, "description": "资源不存在"},
    409: {"model": ErrorResponse, "description": "状态冲突或重复请求"},
    413: {"model": ErrorResponse, "description": "文件过大"},
    415: {"model": ErrorResponse, "description": "需要 application/json"},
    422: {"model": ErrorResponse, "description": "参数校验失败"},
    500: {"model": ErrorResponse, "description": "服务内部错误"},
    503: {"model": ErrorResponse, "description": "能力未配置或不可用"},
}


def _loopback_binding(host: str | None) -> bool:
    return loopback_binding(host)


def _admin_enabled(config) -> bool:
    """Admin surface exists on loopback, or on any bind when a token is set.

    The check deliberately uses the configured bind host.  ``Host`` and
    ``X-Forwarded-*`` never turn a remote bind into loopback mode.
    """
    return bool(configured_token(ADMIN_TOKEN_ENV)) or _loopback_binding(
        getattr(config, "host", None)
    )


def _same_origin(request: Request) -> bool:
    return origin_allowed(request, allowed_origins_from_env())


def _json_write(request: Request) -> bool:
    content_type = str(request.headers.get("content-type") or "")
    return content_type.split(";", 1)[0].strip().lower() == "application/json"


def _require_write(request: Request) -> None:
    if not _same_origin(request):
        _error(403, "origin_rejected", "写入请求 Origin 不在允许列表")
    if not _json_write(request):
        _error(415, "json_required", "写入请求必须使用 application/json")


def _authenticate_admin(request: Request, store=None) -> AuthSubject | None:
    """C6: the only admin-credential path.

    Store-backed hashed subjects come first (revocation/expiry/rotation are
    honoured); a deployment whose credential file could not be loaded keeps
    working through the legacy shared env token.
    """
    if store is not None:
        return authenticate_admin(request, store)
    expected = configured_token(ADMIN_TOKEN_ENV)
    token = bearer_token(request.headers.get("authorization"))
    if expected and token and constant_time_equals(token, expected):
        return AuthSubject("legacy-admin", "admin", "legacy_env")
    return None


def _authenticate_access(request: Request, store=None) -> AuthSubject | None:
    """C6: the only visitor-credential path (any unrevoked, unexpired subject)."""
    if store is not None:
        return authenticate_access(request, store)
    expected = configured_token(ACCESS_TOKEN_ENV)
    token = access_token_from_request(request)
    if expected and token and constant_time_equals(token, expected):
        return AuthSubject("legacy-access", "user", "legacy_env")
    return None


def _auth_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"detail": {"code": code, "message": message}},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _map_handoff_exception(exc: Exception) -> None:
    if isinstance(exc, HandoffNotFound):
        _error(404, "handoff_not_found", str(exc))
    if isinstance(exc, HandoffConflict):
        _error(409, "handoff_conflict", str(exc))
    if isinstance(exc, HandoffCorrupt):
        _error(500, "handoff_corrupt", str(exc))
    if isinstance(exc, SessionNotFound):
        _error(404, "session_not_found", str(exc))
    if isinstance(exc, SessionEnded):
        _error(409, "session_ended", str(exc))
    _error(500, "handoff_error", str(exc))


def _map_exception(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        # Routes sometimes call ``_map_exception`` inside a broad ``except``;
        # preserve an already typed 4xx/503 instead of rewriting it as 500.
        raise exc
    if isinstance(exc, image_dialog.ImageDialogError):
        _error(exc.status_code, exc.code, str(exc))
    if isinstance(exc, SessionNotFound):
        _error(404, "session_not_found", str(exc))
    if isinstance(exc, SessionBindingError):
        _error(409, "binding_conflict", str(exc))
    if isinstance(exc, SessionEnded):
        _error(409, "session_ended", str(exc))
    if isinstance(exc, SessionBusy):
        _error(409, "session_busy", str(exc))
    if isinstance(exc, SessionCapacity):
        _error(409, "session_capacity", str(exc))
    if isinstance(exc, ApprovalGone):
        _error(410, "approval_gone", str(exc))
    if isinstance(exc, ValueError):
        _error(422, "invalid_request", str(exc))
    _error(500, "internal_error", str(exc))


def reserve_session(manager, store, session_id: str, *, resume: bool = False):
    """Atomically reserve the existing worker busy lock for one SSE run.

    Kept as a module function so the duplicate-request contract can be tested
    without starting a model or an HTTP server.
    """
    try:
        store.require_active(session_id)
        if resume:
            session = manager.peek(session_id)
            if session is None or not session.pending_thread_id:
                raise ApprovalGone("原审批运行已不在当前会话进程，请重新发送消息")
        else:
            session = manager.get(session_id)
    except Exception as exc:  # noqa: BLE001
        _map_exception(exc)
        raise
    if not session.busy.acquire(blocking=False):
        _error(409, "session_busy", "该会话正在执行，请等待本次完成或先停止")
    return session


def _identity(config) -> dict:
    return {
        "instance_id": config.instance_id,
        "artifact_id": config.artifact_id,
        "scenario": config.scenario,
        "version": config.version,
        "name": config.name,
    }


def _ui_root(config) -> Path:
    product = Path(config.product_ui_root)
    if (product / "index.html").is_file():
        return product
    fallback = Path(config.runtime_root) / "web"
    return fallback


def _health(config) -> dict:
    required = {
        "manifest": (Path(config.artifact_root) / "manifest.json").is_file(),
        "runtime": Path(config.runtime_root).is_dir(),
        "spec": (Path(config.artifact_root) / config.scenario / "active.json").is_file(),
        "frontend": (_ui_root(config) / "index.html").is_file(),
    }
    try:
        Path(getattr(config, "sessions_root", Path(config.storage_root))).mkdir(
            parents=True, exist_ok=True
        )
        required["storage"] = True
    except OSError:
        required["storage"] = False
    credentials = (
        config.credential_names() if hasattr(config, "credential_names") else []
    )
    bindings = getattr(config, "asset_bindings", {}) or {}
    model_binding = bindings.get("models") if isinstance(bindings, dict) else None
    required_kinds = (
        list(config.required_assets())
        if hasattr(config, "required_assets")
        else []
    )
    # Only an instance that actually needs the shared model directory is asked
    # for it; constant/minimal tools must not be blocked by a missing model dir.
    if model_binding or "models" in required_kinds:
        required["model_assets"] = Path(config.model_root).is_dir()
    missing_bindings = (
        list(config.missing_bindings())
        if hasattr(config, "missing_bindings")
        else []
    )
    for key in missing_bindings:
        required[f"asset_{key}"] = False
    missing_required = (
        list(config.missing_required_assets())
        if hasattr(config, "missing_required_assets")
        else []
    )
    for key in missing_required:
        required[f"asset_{key}"] = False
        if key not in missing_bindings:
            missing_bindings.append(key)
    missing = [name for name, present in required.items() if not present]
    needs_configuration = list(missing_bindings)
    if not credentials:
        needs_configuration.append("model_credentials")
        missing.append("model_credentials")
    ready = not missing
    # Missing credentials or unbound assets are configuration problems the
    # deployer can fix; a missing manifest/runtime/frontend is a real
    # degradation. Keep the status consistent with needs_configuration so a
    # probe can tell the two apart.
    status = "ok" if ready else (
        "needs_configuration" if needs_configuration else "degraded"
    )
    model_root = Path(config.model_root)
    # Public health is an intentionally safe summary: no filesystem paths, no
    # credential names/values and no raw config issues (they can carry paths).
    return {
        "status": status,
        "ready": ready,
        "identity": _identity(config),
        "required_assets": {name: bool(value) for name, value in required.items()},
        "needs_configuration": sorted(set(needs_configuration)),
        "model": {
            "configured": bool(credentials),
            "root_present": model_root.is_dir(),
        },
        "missing": sorted(set(missing)),
        "deployment": {
            "single_tenant": True,
            "admin_auth": admin_auth_mode(),
            "user_auth": access_auth_mode(),
            "static_ui": static_hosting_enabled(),
            # 业务包身份与数据来源：接入方据此判断这是演示数据还是真实数据。
            "business_pack": (
                _BUSINESS_PACK.manifest.pack_id if _BUSINESS_PACK is not None else None
            ),
            "business_pack_version": (
                _BUSINESS_PACK.manifest.version if _BUSINESS_PACK is not None else None
            ),
            "data_provenance": (
                _BUSINESS_PACK.manifest.data_provenance.get("kind")
                if _BUSINESS_PACK is not None
                else None
            ),
        },
    }


def _liveness(config) -> dict:
    return {
        "status": "alive",
        "ready": False,
        "instance_id": config.instance_id,
        "pid": os.getpid(),
    }


def _readiness(config) -> dict:
    return _health(config)


def create_app(config) -> FastAPI:
    mimetypes.init()
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    store = SessionStore(config)
    manager = SessionManager(config, store)

    # M3 telemetry: process-local metrics + append-only audit under the /data
    # volume (C3: backups pick it up automatically). Both are best-effort: a
    # telemetry failure must never break a request.
    metrics = MetricsRegistry()
    # Real InstanceConfig exposes data_root; test configs only expose storage_root.
    audit_root = getattr(config, "data_root", None)
    if audit_root is None:
        storage_root = getattr(config, "storage_root", None)
        audit_root = (Path(storage_root) / "data") if storage_root is not None else Path(".")
    audit = AuditLog(audit_root)
    try:
        metrics.set_build_info(
            instance_id=str(getattr(config, "instance_id", "") or ""),
            artifact_id=str(getattr(config, "artifact_id", "") or ""),
            version=str(getattr(config, "version", "") or ""),
            git_sha=str(os.getenv("RVS_GIT_SHA", "") or "unknown"),
        )
    except Exception:  # noqa: BLE001 - telemetry must not block startup
        pass

    def _audit_safe(**event: Any) -> None:
        try:
            audit.emit(**event)
        except Exception:  # noqa: BLE001 - best effort
            pass
        # Frozen metric C5: keep the audit stream observable even though the
        # authoritative record is the JSONL file (labels are short enums, never
        # ids, so cardinality stays bounded).
        try:
            metrics.inc(
                "rvs_audit_events_total",
                event=str(event.get("action") or "unknown"),
                outcome=str(event.get("result") or "ok"),
            )
        except Exception:  # noqa: BLE001 - telemetry must not block the request
            pass

    @asynccontextmanager
    async def lifespan(_app):
        _audit_safe(
            actor_type="system",
            actor_id="instance",
            action="instance_start",
            object_type="instance",
            object_id=str(getattr(config, "instance_id", "") or ""),
            extra={"artifact_id": str(getattr(config, "artifact_id", "") or "")},
        )
        yield
        manager.close_all()

    app = FastAPI(
        title=f"{config.name} · 单租户产品接口",
        description=(
            "同一套接口同时注册在 /api 与 /api/v1 下，保留既有兼容路径。"
            "公开 health/identity 只返回安全摘要；会话与人工管理接口按部署环境"
            "要求 Bearer token。适用于单租户部署，不提供多用户隔离。"
        ),
        version="1.0",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        openapi_tags=[
            {"name": "健康与身份", "description": "公开的安全摘要与存活/就绪检查"},
            {"name": "会话", "description": "会话创建、消息 SSE、停止/重开/结束"},
            {"name": "用户转人工", "description": "用户侧申请人工与轮询人工回复"},
            {"name": "人工后台", "description": "单租户人工坐席管理接口（需管理 token）"},
            {"name": "文件", "description": "会话工作区文件上传、列表与下载"},
        ],
        lifespan=lifespan,
    )
    app.state.instance_config = config
    app.state.store = store
    app.state.manager = manager
    handoff = HumanHandoffStore(store)
    app.state.handoff = handoff
    app.state.metrics = metrics
    app.state.audit = audit
    app.state.business_pack = _BUSINESS_PACK
    # Attachments and business knowledge are logically separate handles even
    # when a legacy deployment points both at the same database.  Each handle
    # is created lazily from its own DSN (RVS_ATTACHMENT_DSN /
    # RVS_KNOWLEDGE_DSN), so startup never touches either database.
    app.state.knowledge = None
    app.state.attachments = None
    # M4.2: application-level ban for repeated credential failures.  Disabled
    # when no token is configured (local/test mode), tunable through
    # RVS_AUTH_FAIL_LIMIT/WINDOW/BAN, state owned by this app instance only.
    if configured_token(ADMIN_TOKEN_ENV) or configured_token(ACCESS_TOKEN_ENV):
        auth_limiter = AuthFailureLimiter.from_env()
    else:
        auth_limiter = AuthFailureLimiter.disabled()
    app.state.auth_limiter = auth_limiter

    # M4.3: per-user credentials live beside the audit log under the /data
    # volume, so the daily backup already carries them.  Legacy
    # RVS_ADMIN_TOKEN/RVS_ACCESS_TOKEN bootstrap legacy-admin/legacy-access on
    # first start, which keeps an existing deployment working with no migration.
    try:
        auth_store = AuthStore(audit_root)
    except Exception:  # noqa: BLE001 - never block startup on the credential file
        _LOG.exception("auth store unavailable; falling back to the env tokens")
        auth_store = None
    app.state.auth_store = auth_store
    #: Visitor auth is required when a shared visitor token is configured or the
    #: credential file already holds a real subject (``rvsctl user add``).  A
    #: bare local deployment stays open, exactly as it was before 4.3 — the
    #: legacy-admin bootstrap alone must not close the visitor API.
    access_required = bool(configured_token(ACCESS_TOKEN_ENV))
    if not access_required and auth_store is not None:
        try:
            access_required = any(
                not (item.is_admin and item.source == "legacy_env")
                for item in auth_store.list()
            )
        except Exception:  # noqa: BLE001 - never block startup on the file
            access_required = False

    _SESSION_PATH = re.compile(r"^/api(?:/v1)?/sessions/([^/]+)")

    def _route_label(path: str) -> str:
        """Keep metric label cardinality bounded (session ids are unbounded)."""
        return re.sub(r"/sessions/[^/]+", "/sessions/{session_id}", path)

    def _record_turn(result: str, usage: Any, duration_ms: float | None = None) -> None:
        """M3.2: one call per finished turn; token/request counts from usage."""
        try:
            metrics.inc("rvs_turns_total", result=result)
            if duration_ms is not None:
                metrics.observe(
                    "rvs_turn_duration_seconds",
                    max(0.0, duration_ms / 1000.0),
                    result=result,
                )
            if not isinstance(usage, dict):
                return
            by_layer = usage.get("by_layer")
            if not isinstance(by_layer, dict):
                return
            for layer, row in by_layer.items():
                if not isinstance(row, dict):
                    continue
                for kind, key in (("input", "input_tokens"), ("output", "output_tokens")):
                    value = row.get(key)
                    if isinstance(value, (int, float)):
                        metrics.inc(
                            "rvs_model_tokens_total",
                            int(value),
                            layer=str(layer),
                            kind=kind,
                        )
                requests = row.get("requests")
                if isinstance(requests, (int, float)):
                    models = row.get("models") or ["unknown"]
                    model = str(models[0]) if models else "unknown"
                    metrics.inc(
                        "rvs_model_requests_total",
                        int(requests),
                        layer=str(layer),
                        model=model,
                    )
        except Exception:  # noqa: BLE001 - telemetry must not affect turns
            pass

    def _request_id_of(request: Request) -> str | None:
        return getattr(request.state, "rvs_request_id", None) or request.headers.get(
            "X-Request-Id"
        )

    def _set_subject(request: Request, kind: str, ident: str) -> None:
        request.state.rvs_subject_kind = kind
        request.state.rvs_subject_id = ident

    def _owner_filter(request: Request) -> str | None:
        """Owner a request may see; ``None`` means "no ownership filter".

        Admin, system and anonymous/local-mode callers keep the historical
        shared view.  A real user only sees their own sessions, plus legacy
        unowned ones when that user is the configured ``RVS_LEGACY_OWNER``.
        """
        kind = getattr(request.state, "rvs_subject_kind", None)
        if kind in {None, "admin", "anonymous", "system"}:
            return None
        return getattr(request.state, "rvs_subject_id", None) or None

    def _client_ip_of(request: Request) -> str | None:
        """Real client address for audit/rate limiting.

        ``X-Real-IP``/``X-Forwarded-For`` are only believed when the deployment
        declares that it sits behind our own proxy (``RVS_TRUST_PROXY_HEADERS``);
        otherwise a caller could rotate the header to dodge a per-IP ban.
        """
        return client_ip(request)

    def _auth_failure_limited(request: Request) -> JSONResponse | None:
        """M4.2: consult the ban *before* comparing credentials.

        A correct token presented during a ban must still get ``429`` — that is
        the whole point of a ban, and it keeps the failure count out of the
        credential comparison.  Only this rejection is audited and counted
        (``rvs_rate_limited_total{zone="auth_fail"}``); the plain ``401`` rows
        stay what they were.
        """
        ip_key = _client_ip_of(request) or "unknown"
        if auth_limiter.check("ip", ip_key):
            return None
        retry_after = auth_limiter.retry_after("ip", ip_key)
        try:
            metrics.inc("rvs_rate_limited_total", zone="auth_fail")
        except Exception:  # noqa: BLE001 - telemetry must not affect the response
            pass
        _audit_safe(
            actor_type="anonymous",
            actor_id="anonymous",
            action="rate_limited",
            object_type="auth_guard",
            object_id=request.url.path,
            result="denied",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"retry_after": retry_after},
        )
        return JSONResponse(
            status_code=429,
            content={
                "detail": {
                    "code": "too_many_auth_failures",
                    "message": "认证失败次数过多，请稍后再试",
                }
            },
            headers={"Retry-After": str(retry_after), "WWW-Authenticate": "Bearer"},
        )

    allowed_origins = allowed_origins_from_env()
    if allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-RVS-Request-Id",
                "X-RVS-Turn-Id",
            ],
            expose_headers=["X-RVS-Request-Id", "X-RVS-Cold", "X-RVS-Handoff"],
            max_age=600,
        )

    def _is_admin_api(path: str) -> bool:
        return path in {"/api/admin", "/api/v1/admin"} or path.startswith(
            ("/api/admin/", "/api/v1/admin/")
        )

    @app.middleware("http")
    async def security_guard(request: Request, call_next):
        path = request.url.path
        method = request.method.upper()
        if method == "OPTIONS":
            return await call_next(request)

        session_match = _SESSION_PATH.match(path)
        if session_match:
            request.state.rvs_session_id = session_match.group(1)

        is_admin_api = _is_admin_api(path)
        is_admin_page = path in {"/admin", "/admin.html"}
        is_public_api = path in {
            "/api/health",
            "/api/health/live",
            "/api/health/ready",
            "/api/instance",
            "/api/openapi.json",
            "/api/docs",
            "/api/docs/oauth2-redirect",
            "/api/redoc",
            "/api/v1/health",
            "/api/v1/health/live",
            "/api/v1/health/ready",
            "/api/v1/instance",
        }
        is_api = path.startswith("/api/")
        client_ip = _client_ip_of(request)
        request_id = _request_id_of(request)

        if is_admin_page:
            if not _admin_enabled(config):
                return _auth_error(
                    403,
                    "admin_local_only",
                    "管理后台仅在本机 loopback 绑定时可用；远程部署请配置 RVS_ADMIN_TOKEN",
                )
            return await call_next(request)

        if is_admin_api:
            if not _admin_enabled(config):
                return _auth_error(
                    403,
                    "admin_local_only",
                    "管理后台仅在本机 loopback 绑定时可用；远程部署请配置 RVS_ADMIN_TOKEN",
                )
            limited = _auth_failure_limited(request)
            if limited is not None:
                return limited
            subject = (
                _authenticate_admin(request, auth_store)
                if configured_token(ADMIN_TOKEN_ENV)
                else None
            )
            if configured_token(ADMIN_TOKEN_ENV) and subject is None:
                auth_limiter.note_failure("ip", _client_ip_of(request) or "unknown")
                _audit_safe(
                    actor_type="anonymous",
                    actor_id="anonymous",
                    action="admin_auth",
                    object_type="admin",
                    object_id=path,
                    result="denied",
                    request_id=request_id,
                    client_ip=client_ip,
                )
                return _auth_error(
                    401,
                    "admin_unauthorized",
                    "需要有效的人工后台 Bearer token",
                )
            if subject is not None:
                auth_limiter.note_success("ip", _client_ip_of(request) or "unknown")
                _set_subject(request, "admin", subject.subject_id)
                _audit_safe(
                    actor_type="admin",
                    actor_id=subject.subject_id,
                    action="admin_auth",
                    object_type="admin",
                    object_id=path,
                    result="ok",
                    request_id=request_id,
                    client_ip=client_ip,
                )
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                if not _same_origin(request):
                    return _auth_error(403, "origin_rejected", "管理写入 Origin 不在允许列表")
                if not _json_write(request):
                    return _auth_error(415, "json_required", "管理写入必须使用 application/json")
            return await call_next(request)

        if is_api and not is_public_api:
            limited = _auth_failure_limited(request)
            if limited is not None:
                return limited
            if access_required:
                subject = _authenticate_access(request, auth_store)
                if subject is None:
                    auth_limiter.note_failure("ip", _client_ip_of(request) or "unknown")
                    _audit_safe(
                        actor_type="anonymous",
                        actor_id="anonymous",
                        action="access_auth",
                        object_type="session_api",
                        object_id=path,
                        result="denied",
                        request_id=request_id,
                        client_ip=client_ip,
                    )
                    return _auth_error(
                        401,
                        "access_unauthorized",
                        "需要有效的访问 Bearer token（或同名 Cookie）",
                    )
                auth_limiter.note_success("ip", _client_ip_of(request) or "unknown")
                _set_subject(
                    request,
                    "admin" if subject.is_admin else "user",
                    subject.subject_id,
                )
            else:
                _set_subject(request, "anonymous", "open")
            if method in {"POST", "PUT", "PATCH", "DELETE"} and not _same_origin(request):
                return _auth_error(403, "origin_rejected", "写入请求 Origin 不在允许列表")

        # M4.3: session ownership is enforced once, for every session-scoped
        # route (the id is part of the path), right after authentication.  A
        # guessed id must look like "not found" rather than "forbidden", so a
        # user can never probe which sessions exist.
        session_id = getattr(request.state, "rvs_session_id", None)
        owner = _owner_filter(request)
        if session_id and owner is not None:
            try:
                metadata = store.get(session_id)
            except Exception:  # noqa: BLE001 - missing/binding both mean "not yours"
                metadata = None
            if metadata is None or not store.visible_to(metadata, owner):
                return JSONResponse(
                    status_code=404,
                    content={
                        "detail": {
                            "code": "session_not_found",
                            "message": "会话不存在",
                        }
                    },
                )
        return await call_next(request)

    def dual(
        path: str,
        methods: list[str],
        *,
        tags: list[str] | None = None,
        summary: str | None = None,
        response_model: type[BaseModel] | None = None,
        responses: dict[int | str, dict[str, Any]] | None = None,
        status_code: int = 200,
    ):
        def decorate(func):
            for prefix in ("/api", "/api/v1"):
                version = "v1" if prefix == "/api/v1" else "v0"
                for method in methods:
                    route_kwargs: dict[str, Any] = {
                        "methods": [method],
                        "tags": tags,
                        "summary": summary,
                        "status_code": status_code,
                        "responses": responses or API_ERROR_RESPONSES,
                        "operation_id": f"{func.__name__}_{version}_{method.lower()}",
                    }
                    if response_model is not None:
                        route_kwargs["response_model"] = response_model
                    app.api_route(prefix + path, **route_kwargs)(func)
            return func

        return decorate

    # ------------------------------------------------------------ identity
    @dual(
        "/instance",
        ["GET"],
        tags=["健康与身份"],
        summary="公开实例身份与就绪摘要",
        response_model=InstanceInfo,
        responses={200: {"model": InstanceInfo}},
    )
    def instance_info():
        health = _health(config)
        return {
            **_identity(config),
            "instance_id": config.instance_id,
            "artifact_id": config.artifact_id,
            "scenario": config.scenario,
            "version": config.version,
            "workflows": list(config.workflows),
            "default_workflow": config.default_workflow,
            "api_version": "v1",
            # 业务包：换 pack 后 UI 的标题/欢迎语/示例问题从这里读，平台不写死业务文案。
            "business_pack": _business_pack_info(),
            # Frontend is served by the same origin (nginx) in a separated
            # deployment; never advertise an internal bind address here.
            "frontend_url": "/",
            "status": health["status"],
            "auth": {
                "single_tenant": True,
                "admin": admin_auth_mode(),
                "user": access_auth_mode(),
            },
            "readiness": health,
        }

    @dual(
        "/health",
        ["GET"],
        tags=["健康与身份"],
        summary="健康/就绪摘要（公开，安全字段）",
        response_model=HealthInfo,
        responses={200: {"model": HealthInfo}},
    )
    def health():
        return _health(config)

    @dual(
        "/health/live",
        ["GET"],
        tags=["健康与身份"],
        summary="Liveness：进程存活",
        response_model=HealthInfo,
        responses={200: {"model": HealthInfo}},
    )
    def health_live():
        return _liveness(config)

    @dual(
        "/health/ready",
        ["GET"],
        tags=["健康与身份"],
        summary="Readiness：模型/资产/前端是否就绪",
        response_model=HealthInfo,
        responses={
            200: {"model": HealthInfo, "description": "已就绪"},
            503: {"model": HealthInfo, "description": "降级或缺少配置，可启动但不可完整问答"},
        },
    )
    def health_ready():
        payload = _readiness(config)
        return JSONResponse(
            status_code=200 if payload.get("ready") else 503,
            content=payload,
        )

    # ------------------------------------------------------------ sessions
    @dual(
        "/sessions",
        ["GET"],
        tags=["会话"],
        summary="列出会话（管理员看全部；用户只看自己的会话）",
        response_model=SessionListResponse,
    )
    def list_sessions(request: Request):
        return {"sessions": store.list(owner_user=_owner_filter(request))}

    @dual(
        "/sessions",
        ["POST"],
        tags=["会话"],
        summary="创建会话",
        response_model=CreatedSession,
    )
    def create_session(request: Request, body: CreateSession | None = None):
        workflow = (body.workflow if body else None) or config.default_workflow
        workflows = list(config.workflows)
        if workflow and workflows and workflow not in workflows:
            _error(422, "unknown_workflow", f"未知工作流：{workflow}")
        metadata = store.create(workflow=workflow, owner_user=_owner_filter(request))
        try:
            metrics.inc("rvs_sessions_total")
        except Exception:  # noqa: BLE001
            pass
        return {**metadata, "workspace": str(store.workspace_path(metadata["session_id"]))}

    @dual(
        "/sessions/{session_id}",
        ["GET"],
        tags=["会话"],
        summary="读取会话、转录与售后摘要",
        response_model=SessionDetail,
    )
    def get_session(session_id: str):
        try:
            metadata = store.get(session_id)
            transcript = store.transcript(session_id)
        except Exception as exc:  # noqa: BLE001 - mapped to HTTP semantics
            _map_exception(exc)
        payload = {
            **metadata,
            "session_id": session_id,
            "transcript": transcript,
            "workspace": str(store.workspace_path(session_id)),
            "handoff": handoff.public_status(session_id),
        }
        if SUPPORT_ENABLED:
            state = support_load_state(store.load_support_state(session_id))
            payload["support"] = support_public_view(state)
        return payload

    @dual(
        "/sessions/{session_id}/support",
        ["GET"],
        tags=["会话"],
        summary="读取会话售后状态（只读投影）",
    )
    def get_support(session_id: str):
        try:
            store.get(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        if not SUPPORT_ENABLED:
            return {"enabled": False, "support": None}
        state = support_load_state(store.load_support_state(session_id))
        return {"enabled": True, "support": support_public_view(state)}

    @dual(
        "/sessions/{session_id}/handoff-summary",
        ["GET", "POST"],
        tags=["用户转人工"],
        summary="只读转人工摘要（GET/POST 等价，不生成外部工单）",
    )
    def handoff_summary(session_id: str):
        """Read-only local handoff brief.  It is never sent externally.

        GET and POST return the same projection.  Ended/resolved sessions stay
        viewable; the route only reads state and transcript and never mutates
        either.
        """
        try:
            store.get(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        if not SUPPORT_ENABLED:
            _error(503, "support_unavailable", "当前产品未配置售后状态模块")
        state = support_load_state(store.load_support_state(session_id))
        messages = store.transcript(session_id)
        return support_handoff_summary(state, session_id, messages)

    # ------------------------------------------------ human handoff (user side)
    def _handoff_sse(ticket: dict, message: dict):
        def events():
            yield "data: " + json.dumps(
                {
                    "type": "handoff",
                    "ticket": ticket_view(ticket),
                    "message": message,
                },
                ensure_ascii=False,
                default=str,
            ) + "\n\n"
            yield "data: " + json.dumps({"type": "done"}, ensure_ascii=False) + "\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-RVS-Handoff": "1"},
        )

    @dual(
        "/sessions/{session_id}/handoff",
        ["GET"],
        tags=["用户转人工"],
        summary="读取当前人工工单状态",
        response_model=HandoffStatus,
    )
    def get_handoff(session_id: str):
        try:
            store.get(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        try:
            return handoff.public_status(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)

    @dual(
        "/sessions/{session_id}/handoff/request",
        ["POST"],
        tags=["用户转人工"],
        summary="申请人工（幂等；机器人忙时 409）",
        response_model=HandoffRequestResult,
    )
    def request_handoff(
        session_id: str,
        request: Request,
        body: HandoffRequestBody | None = None,
    ):
        """Idempotently put this session in the human queue.

        The request is serialised with the chat entry point by the same
        per-session gate; an in-flight agent run returns 409 instead of being
        silently raced.  A closed ticket may be followed by a fresh request.
        """
        _require_write(request)
        try:
            store.require_active(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        try:
            with handoff.gate(session_id):
                session = manager.peek(session_id)
                busy = bool(
                    session is not None
                    and (
                        session.closing
                        or session.running
                        or session.pending_thread_id
                        or session.busy.locked()
                    )
                )
                if busy:
                    _error(409, "session_busy", "机器人正在处理当前消息，请稍后再申请人工")
                result = handoff.request(
                    session_id,
                    request_id=(body.request_id if body else None),
                )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        return {
            "ok": True,
            "ticket": ticket_view(result["ticket"]),
            "created": result["created"],
            "duplicate": result["duplicate"],
        }

    @dual(
        "/sessions/{session_id}/handoff/messages",
        ["GET"],
        tags=["用户转人工"],
        summary="轮询人工客服回复（after 游标）",
    )
    def handoff_messages(session_id: str, after: int = 0):
        try:
            store.get(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        try:
            payload = handoff.human_messages(session_id, after)
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        return payload

    # ------------------------------------------------ local single-agent admin
    def _admin_ticket_for(session_id: str) -> dict:
        try:
            ticket = handoff.current(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        if ticket is None:
            _error(404, "handoff_not_found", "该会话没有人工工单")
        return ticket

    def _handoff_snapshot(session_id: str, transcript: list[dict]) -> dict | None:
        if not SUPPORT_ENABLED:
            return None
        state = support_load_state(store.load_support_state(session_id))
        return support_handoff_summary(state, session_id, transcript)

    def _admin_row(metadata: dict) -> dict | None:
        session_id = str(metadata.get("session_id") or "")
        try:
            ticket = handoff.current(session_id)
        except HandoffCorrupt:
            return {
                "session_id": session_id,
                "session_status": metadata.get("status"),
                "workflow": metadata.get("workflow"),
                "ticket": None,
                "ticket_status": "corrupt",
                "updated_at": metadata.get("updated_at"),
                "last_user_excerpt": "",
                "handoff_excerpt": "人工工单文件损坏，需人工检查",
                "queued_count": 0,
            }
        if ticket is None:
            return None
        transcript = store.transcript(session_id)
        users = [item for item in transcript if str(item.get("role")) == "user"]
        last_user = users[-1] if users else {}
        snapshot = _handoff_snapshot(session_id, transcript)
        queued = queued_for_admin(ticket)
        return {
            "session_id": session_id,
            "session_status": metadata.get("status"),
            "workflow": metadata.get("workflow"),
            "ticket": admin_ticket_view(ticket),
            "ticket_id": ticket.get("ticket_id"),
            "ticket_status": ticket.get("status"),
            "updated_at": ticket.get("updated_at") or metadata.get("updated_at"),
            "last_user_excerpt": str(last_user.get("content") or "")[:300],
            "last_user_at": last_user.get("at"),
            "handoff_excerpt": (snapshot or {}).get("summary", "")[:700],
            "queued_count": sum(1 for item in queued if not item.get("handled")),
        }

    @dual(
        "/admin/handoff",
        ["GET"],
        tags=["人工后台"],
        summary="人工工单列表（需 RVS_ADMIN_TOKEN，未配置时仅 loopback）",
        response_model=AdminListResult,
    )
    def admin_list_handoff(status: str = "all"):
        if status not in {"all", "waiting", "active", "closed"}:
            _error(422, "invalid_status", "status 只能是 all/waiting/active/closed")
        rows = []
        for metadata in store.list():
            row = _admin_row(metadata)
            if row is None:
                continue
            if status != "all" and row.get("ticket_status") != status:
                continue
            rows.append(row)
        rows.sort(key=lambda item: float(item.get("updated_at") or 0), reverse=True)
        counts = {"waiting": 0, "active": 0, "closed": 0}
        for metadata in store.list():
            try:
                ticket = handoff.current(str(metadata.get("session_id") or ""))
            except HandoffCorrupt:
                continue
            if ticket and ticket.get("status") in counts:
                counts[ticket["status"]] += 1
        return {
            "rows": rows[:200],
            "counts": counts,
            "filter": status,
            "admin": {
                "mode": "local_single_agent",
                "operator": DEFAULT_OPERATOR,
                "auth": admin_auth_mode(),
                "single_tenant": True,
            },
        }

    @dual(
        "/admin/handoff/{session_id}",
        ["GET"],
        tags=["人工后台"],
        summary="人工工单详情与会话转录",
        response_model=AdminDetailResult,
    )
    def admin_get_handoff(session_id: str):
        try:
            metadata = store.get(session_id)
            transcript = store.transcript(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        ticket = _admin_ticket_for(session_id)
        return {
            "ticket": admin_ticket_view(ticket),
            "session": {**metadata, "session_id": session_id},
            "transcript": transcript,
            "handoff": _handoff_snapshot(session_id, transcript),
            "queued_messages": queued_for_admin(ticket),
            "admin": {
                "mode": "local_single_agent",
                "operator": DEFAULT_OPERATOR,
                "auth": admin_auth_mode(),
                "single_tenant": True,
            },
        }

    @dual(
        "/admin/handoff/{session_id}/accept",
        ["POST"],
        tags=["人工后台"],
        summary="接手工单",
        response_model=AdminActionResult,
    )
    def admin_accept_handoff(session_id: str, request: Request):
        try:
            store.get(session_id)
            result = handoff.accept(session_id)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        _audit_safe(
            actor_type="admin",
            actor_id=getattr(request.state, "rvs_subject_id", None) or "shared-admin",
            action="admin_write",
            object_type="handoff",
            object_id=session_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "accept", "changed": bool(result.get("changed"))},
        )
        return {
            "ok": True,
            "ticket": admin_ticket_view(result["ticket"]),
            "changed": result["changed"],
        }

    @dual(
        "/admin/handoff/{session_id}/reply",
        ["POST"],
        tags=["人工后台"],
        summary="人工回复（request_id 幂等）",
        response_model=AdminActionResult,
    )
    def admin_reply_handoff(session_id: str, body: AdminReplyBody, request: Request):
        try:
            store.get(session_id)
            result = handoff.reply(
                session_id,
                body.message,
                request_id=body.request_id,
            )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        _audit_safe(
            actor_type="admin",
            actor_id=getattr(request.state, "rvs_subject_id", None) or "shared-admin",
            action="admin_write",
            object_type="handoff",
            object_id=session_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "reply", "duplicate": bool(result.get("duplicate"))},
        )
        return {
            "ok": True,
            "ticket": admin_ticket_view(result["ticket"]),
            "message": result["message"],
            "duplicate": result["duplicate"],
        }

    @dual(
        "/admin/handoff/{session_id}/close",
        ["POST"],
        tags=["人工后台"],
        summary="结案并恢复机器人（request_id 幂等）",
        response_model=AdminActionResult,
    )
    def admin_close_handoff(session_id: str, request: Request, body: AdminCloseBody | None = None):
        try:
            store.get(session_id)
            result = handoff.close(
                session_id,
                note=(body.note if body else ""),
                request_id=(body.request_id if body else None),
            )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)
        _audit_safe(
            actor_type="admin",
            actor_id=getattr(request.state, "rvs_subject_id", None) or "shared-admin",
            action="admin_write",
            object_type="handoff",
            object_id=session_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "close", "duplicate": bool(result.get("duplicate"))},
        )
        return {
            "ok": True,
            "ticket": admin_ticket_view(result["ticket"]),
            "changed": result["changed"],
            "duplicate": result["duplicate"],
        }

    # ------------------------------------------------ admin: user credentials
    def _user_view(subject: AuthSubject) -> dict[str, Any]:
        """Public user projection: never carries the token or its digest."""
        return {
            "subject_id": subject.subject_id,
            "role": subject.role,
            "source": subject.source,
            "created_at": subject.created_at,
            "expires_at": subject.expires_at,
            "revoked_at": subject.revoked_at,
            "is_admin": subject.is_admin,
        }

    def _require_auth_store() -> "AuthStore":
        if auth_store is None:
            _error(503, "auth_store_unavailable", "用户凭据文件不可用")
        return auth_store

    def _admin_actor_id(request: Request) -> str:
        return getattr(request.state, "rvs_subject_id", None) or "shared-admin"

    @dual(
        "/admin/users",
        ["GET"],
        tags=["人工后台"],
        summary="用户列表（需管理员 token，不含 token/哈希）",
    )
    def admin_list_users():
        users = _require_auth_store().list()
        rows = [_user_view(item) for item in users]
        rows.sort(key=lambda item: str(item["subject_id"]))
        return {"users": rows}

    @dual(
        "/admin/users",
        ["POST"],
        tags=["人工后台"],
        summary="新建用户（一次性返回明文 token）",
    )
    def admin_create_user(body: AdminUserCreate, request: Request):
        credentials = _require_auth_store()
        role = str(body.role or "user").strip().lower()
        if role not in {"user", "admin"}:
            _error(422, "invalid_role", "role 只能是 user/admin")
        try:
            subject, token = credentials.add(
                subject_id=(body.subject_id or None),
                role=role,
                expires_at=(body.expires_at or None),
                note=(body.note or ""),
            )
        except ValueError as exc:
            _error(422, "invalid_subject", str(exc))
        _audit_safe(
            actor_type="admin",
            actor_id=_admin_actor_id(request),
            action="admin_write",
            object_type="user",
            object_id=subject.subject_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "user_create", "role": subject.role},
        )
        return {"user": _user_view(subject), "token": token}

    @dual(
        "/admin/users/{subject_id}/revoke",
        ["POST"],
        tags=["人工后台"],
        summary="吊销用户（立即生效；不会删除历史会话）",
    )
    def admin_revoke_user(subject_id: str, request: Request):
        credentials = _require_auth_store()
        target = credentials.get(subject_id)
        if target is None:
            _error(404, "user_not_found", "用户不存在")
        if target.is_admin and target.revoked_at is None:
            remaining = [
                item
                for item in credentials.list()
                if item.is_admin
                and item.revoked_at is None
                and item.subject_id != target.subject_id
                and (item.expires_at is None or item.expires_at > time.time())
            ]
            if not remaining:
                _error(409, "last_admin", "至少保留一名可用的管理员")
        try:
            subject = credentials.revoke(subject_id)
        except (KeyError, ValueError) as exc:
            _error(404, "user_not_found", str(exc))
        _audit_safe(
            actor_type="admin",
            actor_id=_admin_actor_id(request),
            action="admin_write",
            object_type="user",
            object_id=subject.subject_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "user_revoke"},
        )
        return {"user": _user_view(subject)}

    @dual(
        "/admin/users/{subject_id}/rotate",
        ["POST"],
        tags=["人工后台"],
        summary="轮换用户 token（旧 token 立即失效，一次性返回新 token）",
    )
    def admin_rotate_user(subject_id: str, request: Request):
        credentials = _require_auth_store()
        target = credentials.get(subject_id)
        if target is None:
            _error(404, "user_not_found", "用户不存在")
        if target.revoked_at is not None:
            _error(409, "user_revoked", "用户已吊销，请先新建用户")
        if target.expires_at is not None and target.expires_at <= time.time():
            _error(409, "user_expired", "用户已过期，请先新建用户")
        try:
            token = credentials.rotate(subject_id)
        except (KeyError, ValueError) as exc:
            _error(404, "user_not_found", str(exc))
        subject = credentials.get(subject_id)
        _audit_safe(
            actor_type="admin",
            actor_id=_admin_actor_id(request),
            action="admin_write",
            object_type="user",
            object_id=subject_id,
            result="ok",
            request_id=_request_id_of(request),
            client_ip=_client_ip_of(request),
            extra={"change": "user_rotate"},
        )
        return {"user": _user_view(subject or target), "token": token}

    @dual(
        "/sessions/{session_id}",
        ["DELETE"],
        tags=["会话"],
        summary="结束会话（保留历史与工单）",
        response_model=SimpleOk,
    )
    def end_session(session_id: str):
        try:
            manager.end(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return {"ok": True, "status": "ended", "session_id": session_id}

    @dual(
        "/sessions/{session_id}/stop",
        ["POST"],
        tags=["会话"],
        summary="停止当前运行",
        response_model=SimpleOk,
    )
    def stop_session(session_id: str):
        try:
            manager.stop(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return {"ok": True, "status": "active", "session_id": session_id}

    @dual(
        "/sessions/{session_id}/reopen",
        ["POST"],
        tags=["会话"],
        summary="重新打开已结束会话",
        response_model=SimpleOk,
    )
    def reopen_session(session_id: str):
        try:
            manager.reopen(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return {"ok": True, "status": "active", "session_id": session_id}

    # ------------------------------------------------------------ messages
    def _reserve(session_id: str, *, resume: bool = False):
        return reserve_session(manager, store, session_id, resume=resume)

    def _sse(session_id: str, body: dict, action: str, reservation, latency_ctx: dict | None = None, request_span=None, request: Request | None = None):
        # A bounded polling queue plus an explicit cancellation flag. When the
        # SSE client disconnects, events() stops consuming and sets the flag;
        # the worker's reply wait loop polls it and terminates the child
        # process so one abandoned turn cannot occupy a MAX_WORKERS slot.
        updates: queue.Queue = queue.Queue()
        cancel_event = threading.Event()
        ctx = dict(latency_ctx or {})

        def _manager_call(method, session_id, request_body, event_sink, reservation):
            """Call run/resume with cancel_event when the manager supports it.

            Tests and older artifacts may use a manager without the new kwarg;
            detect support once so those callers keep their original signature.
            """
            try:
                params = inspect.signature(method).parameters
                supports = "cancel_event" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in params.values()
                )
            except (TypeError, ValueError):  # pragma: no cover - builtins
                supports = False
            if supports:
                return method(
                    session_id, request_body, event_sink=event_sink,
                    reservation=reservation, cancel_event=cancel_event,
                )
            return method(
                session_id, request_body, event_sink=event_sink,
                reservation=reservation,
            )

        def execute():
            handed_to_manager = False
            prepared = None
            support_payload = None
            retrieval = None
            usage_payload = None
            turn_started = time.perf_counter()
            ctx_cm = latency.bind_context(**ctx) if latency is not None else None
            if ctx_cm is not None:
                ctx_cm.__enter__()
            try:
                # Snapshot before any image/text route can persist the current
                # user turn.  The ordinary worker receives the prior history
                # plus the current prompt exactly once, matching the support
                # path (which also snapshots before appending its user row).
                worker_history = store.history(session_id)
                # Run turns are offered to a configured visual pack even when
                # they carry no attachment (text procedure/photo follow-ups).
                # The pack declines unaffiliated text without touching the
                # transcript, so the ordinary worker path still runs.  Only the
                # explicit image path (or a configured pack) enters here.
                if action == "run" and (
                    body.get("attachment_ids") or _image_guide_configured()
                ):
                    if _run_image_turn(session_id, body, updates):
                        _record_turn(
                            "completed",
                            None,
                            (time.perf_counter() - turn_started) * 1000.0,
                        )
                        return
                if SUPPORT_ENABLED:
                    if latency is not None:
                        with latency.span("server.turn_prepare", action=action):
                            if action == "resume":
                                prepared = support_execution.prepare_resume(
                                    store,
                                    session_id,
                                    body,
                                    latency_module=latency,
                                )
                            else:
                                prepared = support_execution.prepare_run(
                                    store,
                                    session_id,
                                    body,
                                    interpreter=_SUPPORT_INTERPRETER,
                                    latency_module=latency,
                                )
                    else:
                        if action == "resume":
                            prepared = support_execution.prepare_resume(
                                store, session_id, body
                            )
                        else:
                            prepared = support_execution.prepare_run(
                                store,
                                session_id,
                                body,
                                interpreter=_SUPPORT_INTERPRETER,
                            )
                    request_body = prepared.request_body
                    if prepared.direct_payload is not None:
                        updates.put(
                            {"type": "workspace", "path": str(store.workspace_path(session_id))}
                        )
                        updates.put({"type": "answer", **prepared.direct_payload})
                        return
                else:
                    request_body = {**body, "history": worker_history}

                def on_event(event):
                    if event.get("type") == "answer_delta":
                        updates.put({"type": "answer_delta", "delta": event.get("delta", "")})

                handed_to_manager = True
                if action == "resume":
                    if latency is not None:
                        with latency.span("server.worker_run", action=action) as run_span:
                            request_body["_rvs_latency"] = {
                                **ctx,
                                "worker_parent_span_id": getattr(run_span, "span_id", None),
                            }
                            result = _manager_call(
                                manager.resume, session_id, request_body, on_event, reservation,
                            )
                    else:
                        result = _manager_call(
                            manager.resume, session_id, request_body, on_event, reservation,
                        )
                else:
                    if latency is not None:
                        with latency.span("server.worker_run", action=action) as run_span:
                            request_body["_rvs_latency"] = {
                                **ctx,
                                "worker_parent_span_id": getattr(run_span, "span_id", None),
                            }
                            result = _manager_call(
                                manager.run, session_id, request_body, on_event, reservation,
                            )
                    else:
                        result = _manager_call(
                            manager.run, session_id, request_body, on_event, reservation,
                        )

                if SUPPORT_ENABLED:
                    finished = support_execution.finish_run(
                        store,
                        session_id,
                        prepared,
                        result,
                        latency_module=latency,
                    )
                    answer = finished["answer"]
                    interrupted = result.get("status") == "interrupted"
                    retrieval = finished["retrieval"]
                    support_payload = finished["support"]
                    usage_payload = finished["usage"]
                    observable = finished["observable"]
                else:
                    answer = str(result.get("answer") or "")
                    interrupted = result.get("status") == "interrupted"
                    store.append_message(
                        session_id,
                        "assistant",
                        answer,
                        interrupted=interrupted,
                        thread_id=result.get("thread_id"),
                        author={"kind": "assistant", "display_name": "机器人助手"},
                    )
                    store.update(
                        session_id,
                        thread_id=result.get("thread_id"),
                        last_status=result.get("status"),
                    )
                    usage_payload = result.get("usage")
                    observable = {
                        "trace_id": result.get("trace_id"),
                        "node_events": result.get("node_events") or [],
                        "trace": result.get("trace") or [],
                        "context": result.get("context") or {},
                    }

                updates.put({"type": "workspace", "path": str(store.workspace_path(session_id))})
                if latency is not None:
                    latency.point(
                        "server.answer_enqueue",
                        answer_chars=len(answer),
                        interrupted=interrupted,
                    )
                if interrupted:
                    updates.put(
                        {
                            "type": "interrupt",
                            "answer": answer,
                            "thread_id": result.get("thread_id"),
                            "interrupt": result.get("interrupt"),
                            "usage": usage_payload,
                            "support": support_payload,
                            "retrieval": retrieval,
                            **observable,
                        }
                    )
                else:
                    updates.put(
                        {
                            "type": "answer",
                            "answer": answer,
                            "thread_id": result.get("thread_id"),
                            "usage": usage_payload,
                            "support": support_payload,
                            "retrieval": retrieval,
                            **observable,
                        }
                    )
                _record_turn(
                    "interrupted" if interrupted else "completed",
                    usage_payload,
                    (time.perf_counter() - turn_started) * 1000.0,
                )
            except SessionCancelled:
                # The SSE client went away. The worker was terminated and its
                # busy slot released; close out any pending support state so a
                # later turn does not see a dangling run. Nobody is listening on
                # the stream, so no error event is emitted.
                if SUPPORT_ENABLED and prepared is not None:
                    try:
                        support_execution.fail_run(
                            store,
                            session_id,
                            prepared,
                            SessionCancelled("客户端已断开，本次执行已取消"),
                            error_message="客户端已断开，本次执行已取消",
                        )
                    except Exception:  # noqa: BLE001 - best effort on disconnect
                        pass
                _record_turn(
                    "cancelled",
                    None,
                    (time.perf_counter() - turn_started) * 1000.0,
                )
            except image_dialog.ImageDialogError as exc:
                # The stream has already started, so report the typed, safe
                # failure as an error event instead of a fake answer.
                try:
                    store.append_message(session_id, "error", str(exc))
                except Exception:
                    pass
                try:
                    store.update(session_id, last_status="error")
                except Exception:
                    pass
                updates.put(
                    {
                        "type": "error",
                        "error": str(exc),
                        "code": exc.code,
                        "retryable": exc.status_code >= 500,
                        "requires_configuration": exc.status_code == 503,
                        "recoverable": False,
                        "support": None,
                        "retrieval": None,
                    }
                )
                _record_turn(
                    "error",
                    None,
                    (time.perf_counter() - turn_started) * 1000.0,
                )
            except Exception as exc:  # noqa: BLE001 - delivered through SSE
                # Keep the user/approval evidence and add an explicit error row.
                # Provider/model text is reduced to a safe, typed message; never
                # echo request headers or credential fragments into SSE/logs.
                error_message = (
                    str(exc)
                    if isinstance(exc, ApprovalGone)
                    else _failure_message(exc)
                )
                error_code = (
                    "approval_gone"
                    if isinstance(exc, ApprovalGone)
                    else _failure_code(exc)
                )
                if SUPPORT_ENABLED:
                    failed = support_execution.fail_run(
                        store,
                        session_id,
                        prepared,
                        exc,
                        error_message=error_message,
                    )
                    retrieval = failed.get("retrieval", retrieval)
                    support_payload = failed.get("support", support_payload)
                else:
                    try:
                        store.append_message(session_id, "error", error_message)
                    except Exception:
                        pass
                    try:
                        store.update(session_id, last_status="error")
                    except Exception:
                        pass
                updates.put(
                    {
                        "type": "error",
                        "error": error_message,
                        "code": error_code,
                        "retryable": _failure_retryable(exc),
                        "requires_configuration": _failure_requires_configuration(exc),
                        "recoverable": _failure_recoverable(exc),
                        "support": support_payload,
                        "retrieval": retrieval,
                    }
                )
                _record_turn(
                    "error",
                    None,
                    (time.perf_counter() - turn_started) * 1000.0,
                )
            finally:
                if not handed_to_manager:
                    # No manager call took ownership of the reservation.
                    reservation.busy.release()
                if ctx_cm is not None:
                    ctx_cm.__exit__(None, None, None)
                updates.put({"type": "done"})

        threading.Thread(target=execute, daemon=True).start()

        def _client_gone() -> bool:
            """Check client disconnect from this threadpool generator thread."""
            if request is None:
                return False
            try:
                import anyio
                from anyio.from_thread import run as from_thread_run

                # is_disconnected() is async; bridge it from the sync generator
                # that Starlette runs in an anyio worker thread.
                return bool(from_thread_run(request.is_disconnected))
            except Exception:  # noqa: BLE001 - no live loop (e.g. TestClient)
                return False

        def _next_event():
            """Pull an event, polling so a disconnect can cancel the run."""
            while True:
                try:
                    # Bounded wait: never block forever if the producer dies.
                    return updates.get(timeout=0.5), False
                except queue.Empty:
                    if _client_gone():
                        cancel_event.set()
                        return None, True
                    # Producer may still be working; keep polling.
                    continue

        def events():
            cancelled = False
            if latency is not None:
                first = True
                try:
                    while True:
                        event, cancelled = _next_event()
                        if cancelled:
                            break
                        if first:
                            first = False
                            latency.point(
                                "server.sse_first_byte",
                                context=ctx,
                                event_type=event.get("type"),
                            )
                        yield "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
                        if event["type"] == "done":
                            latency.point("server.sse_done", context=ctx)
                            break
                finally:
                    cancel_event.set()
                    if request_span is not None:
                        request_span.end(status="cancelled" if cancelled else "ok")
            else:
                try:
                    while True:
                        event, cancelled = _next_event()
                        if cancelled:
                            break
                        yield "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
                        if event["type"] == "done":
                            break
                finally:
                    # Generator close on disconnect also reaches here and
                    # signals the worker even if _client_gone could not run.
                    cancel_event.set()

        headers = {}
        if latency is not None and ctx.get("request_id"):
            headers["X-RVS-Request-Id"] = str(ctx["request_id"])
            headers["X-RVS-Cold"] = "1" if ctx.get("cold") else "0"
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    def _handoff_or_reserve(
        session_id: str,
        prompt: str,
        attachment_ids: list[str] | None = None,
    ):
        """Atomically choose human queue vs. agent run for one user message.

        The gate is shared with ``request_handoff``.  It is held only while the
        routing decision and reservation happen, never for the whole LLM run.
        An image never enters the text-only human queue: while a human ticket is
        waiting/active it is rejected under this same gate, before the queue,
        any transcript row or a worker reservation.
        """
        try:
            with handoff.gate(session_id):
                ticket = handoff.current(session_id)
                if ticket and ticket.get("status") in {"waiting", "active"}:
                    if attachment_ids:
                        _error(
                            409,
                            "handoff_image_conflict",
                            "当前会话正在人工处理中，暂不支持发送图片",
                        )
                    routed = handoff.queue_user_message(session_id, prompt)
                    if routed is not None:
                        return "handoff", routed
                return "run", _reserve(session_id)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)

    # ------------------------------------------------------------ image guide
    def _attachment_dsn_configured() -> bool:
        """Whether the deployment explicitly opted into the attachment store."""
        return bool(
            str(os.getenv(image_dialog.ATTACHMENT_DSN_ENV, "") or "").strip()
        )

    def _open_attachment_store() -> Any:
        try:
            return image_dialog.open_attachment_store()
        except image_dialog.ImageDialogError as exc:
            # No explicit attachment DSN means the deployment is still on the
            # legacy knowledge dependency; keep its established HTTP code.
            if (
                exc.code == "attachment_store_not_configured"
                and not _attachment_dsn_configured()
            ):
                return image_dialog.open_knowledge_store()
            raise

    def _attachment_store():
        """Lazily hold the independent session-attachment handle.

        An explicit ``RVS_ATTACHMENT_DSN`` is authoritative and must never
        silently fall back to the legacy knowledge handle: if the configured
        attachment database is unavailable the request fails closed.  Without
        that opt-in, an already-injected handle (tests/legacy deployments) is
        reused so existing monkeypatched stores keep working.
        """
        explicit = _attachment_dsn_configured()
        held = getattr(app.state, "attachments", None)
        if held is None:
            held = getattr(app.state, "attachment_store", None)
        if explicit:
            if held is not None:
                return held
            held = _open_attachment_store()
            app.state.attachments = held
            return held
        if held is not None:
            return held
        legacy = getattr(app.state, "knowledge", None)
        if legacy is not None:
            return legacy
        held = _open_attachment_store()
        app.state.attachments = held
        return held

    def _knowledge_store():
        """Lazily create the process-wide procedure/media-store handle."""
        explicit = str(os.getenv(image_dialog.KNOWLEDGE_DSN_ENV, "") or "").strip()
        held = getattr(app.state, "knowledge", None)
        if explicit:
            if held is not None and getattr(app.state, "_knowledge_explicit", None):
                return held
            held = image_dialog.open_knowledge_store()
            app.state.knowledge = held
            app.state._knowledge_explicit = True
            return held
        if held is not None:
            return held
        held = image_dialog.open_knowledge_store()
        app.state.knowledge = held
        return held

    def _image_hook():
        return image_dialog.guide_hook(_PACK_IMPL)

    def _typed_visual_hook():
        return image_dialog.typed_scene_hook(_PACK_IMPL)

    def _typed_visual_enabled() -> bool:
        """Manifest-gated typed visual routing (legacy packs stay unchanged)."""
        if _typed_visual_hook() is None:
            return False
        return _visual_dialog_declared()

    def _visual_surface_configured() -> bool:
        """Whether any visual surface can serve an attachment.

        A business guide (legacy or typed) is optional.  The independent
        generic image platform capability is usable on its own as soon as the
        deployment explicitly names ``RVS_ATTACHMENT_DSN``; the vision opt-in
        is still checked separately by :func:`_require_image_guide`.
        """
        return (
            _image_hook() is not None
            or _typed_visual_enabled()
            or _attachment_dsn_configured()
        )

    def _image_guide_configured() -> bool:
        """Whether a *text* turn should be offered to the business visual guide.

        An attachment always takes the explicit image path (and is validated
        before reservation).  Text is intercepted only when a business visual
        guide (legacy or typed) and the vision opt-in are configured; the
        independent generic attachment capability does not claim text turns.
        """
        return (
            _image_hook() is not None or _typed_visual_enabled()
        ) and image_dialog.vision_enabled()

    def _require_image_guide(*, vision: bool) -> Any:
        """Fail closed when the pack/vision/store capability is not configured."""
        if not _visual_surface_configured():
            _error(503, "image_guide_unavailable", "当前业务包不支持图片引导")
        if vision and not image_dialog.vision_enabled():
            _error(
                503,
                "vision_not_configured",
                "视觉能力未配置（需要 AH_VISION_ENABLED=1）",
            )
        return _attachment_store()

    def _reject_image_during_handoff(
        session_id: str, attachment_ids: list[str]
    ) -> None:
        """Return 409 before validation/queueing while a human ticket is open."""
        if not attachment_ids:
            return
        try:
            with handoff.gate(session_id):
                ticket = handoff.current(session_id)
                if ticket and ticket.get("status") in {"waiting", "active"}:
                    _error(
                        409,
                        "handoff_image_conflict",
                        "当前会话正在人工处理中，暂不支持发送图片",
                    )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _map_handoff_exception(exc)

    def _validate_turn_attachments(session_id: str, attachment_ids: list[str]) -> Any:
        """Check feature, ownership and existence *before* reserving a worker.

        Capability/database failures are converted here to the stable,
        user-safe ``ImageDialogError``/HTTP response.  An unavailable DSN must
        never surface as an internal 500 or an internal traceback.
        """
        try:
            knowledge = _require_image_guide(vision=True)
            image_dialog.load_attachment_records(
                knowledge, session_id, attachment_ids
            )
        except HTTPException:
            raise
        except image_dialog.ImageDialogError as exc:
            _map_exception(exc)
        except Exception:  # noqa: BLE001 - never leak an internal driver trace
            _error(503, "knowledge_unavailable", "知识库暂时不可用")
        return knowledge

    def _media_payload(record: dict[str, Any]) -> Response:
        return Response(
            content=record["data"],
            media_type=record["mime_type"],
            headers={
                "Cache-Control": "private, no-store",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "inline",
            },
        )

    def _persist_image_answer(
        session_id: str,
        knowledge: Any,
        result: dict[str, Any],
        updates: queue.Queue,
    ) -> None:
        # A generic reply usually has no business media/source at all.  Do not
        # open the procedure/media store merely to persist it; resolve media
        # only when the validated pack result actually names one.
        images: list[dict[str, Any]] = []
        if result.get("media_id") not in (None, ""):
            media_store = knowledge
            if media_store is None:
                try:
                    media_store = _knowledge_store()
                except Exception:  # noqa: BLE001 - answer still stands without media
                    media_store = None
            if media_store is not None:
                images = image_dialog.assistant_media_descriptors(
                    media_store, result
                )
        source_url = result.get("source_url")
        source_page = result.get("source_page")
        # Only the evidence fields validated by ``run_visual_turn`` cross the
        # SSE/transcript boundary.  Never forward a bridge path or arbitrary
        # result key.
        evidence: dict[str, Any] = {}
        citations = result.get("citations")
        if isinstance(citations, list) and citations:
            evidence["citations"] = citations
        source_sha256 = result.get("source_sha256")
        if isinstance(source_sha256, str) and source_sha256:
            evidence["source_sha256"] = source_sha256
        store.append_message(
            session_id,
            "assistant",
            result["answer"],
            images=images,
            action=result["action"],
            source_url=source_url,
            source_page=source_page,
            author={"kind": "assistant", "display_name": "机器人助手"},
            **evidence,
        )
        store.update(session_id, last_status="completed")
        updates.put(
            {"type": "workspace", "path": str(store.workspace_path(session_id))}
        )
        updates.put(
            {
                "type": "answer",
                "answer": result["answer"],
                "images": images,
                "action": result["action"],
                "source_url": source_url,
                "source_page": source_page,
                "thread_id": None,
                "usage": None,
                "support": None,
                "retrieval": None,
                **evidence,
            }
        )

    def _persist_scene_fallback_user(session_id: str, prompt: str) -> None:
        """Persist the current user row before an ordinary (non-pack) worker.

        The support execution path already appends its own user row in
        ``prepare_run``; only the plain worker path needs this.  The caller
        snapshots history before this write, so the current prompt is not fed
        twice (once as history, once as ``prompt``).  Legacy packs without a
        ``classify_scene`` hook keep the historical no-mutation fallback.
        """
        if SUPPORT_ENABLED:
            return
        store.append_message(
            session_id,
            "user",
            prompt,
            author={"kind": "user", "display_name": "用户"},
        )

    def _run_image_turn(
        session_id: str, body: dict[str, Any], updates: queue.Queue
    ) -> bool:
        """Run the pack for one run turn; return False only for unaffiliated text.

        Typed packs select their visual route exactly once, before any
        procedure/knowledge access.  The generic attachment branch only needs
        the independent attachment handle; a guided branch gets a lazy lookup
        that opens the knowledge store on the first real query.  Legacy packs
        without the typed hooks keep the historical ``classify_scene`` /
        ``guide_image_turn`` sequence.  A turn with an attachment always ends
        explicitly: either an answer or a typed error.
        """
        ids = [str(item) for item in (body.get("attachment_ids") or [])]
        prompt = str(body.get("prompt") or "").strip()
        # Scene routing needs assistant actions (a pending retake request);
        # the ordinary model history remains action-free.
        history = store.scene_history(session_id)

        typed = _typed_visual_enabled()
        typed_turn = None
        typed_route = None
        if typed:
            typed_turn = VisualTurn(
                prompt=prompt,
                history=history,
                has_image=bool(ids),
            )
            typed_route = image_dialog.select_typed_scene(
                pack=_PACK_IMPL,
                turn=typed_turn,
            )

        records: list[dict[str, Any]] = []
        if ids:
            attachments_store = _attachment_store()
            records = image_dialog.load_attachment_records(
                attachments_store, session_id, ids
            )
        elif not typed:
            try:
                _knowledge_store()
            except image_dialog.ImageDialogError:
                # A legacy text pack without a usable knowledge store must not
                # break the ordinary text path.  Typed text routing happens
                # before this check and keeps the store lazy.
                return False

        attachments = [
            image_dialog.session_image_descriptor(
                session_id, record["id"], record["mime_type"]
            )
            for record in records
        ]
        if records:
            # Persist the user attachment exactly once, before the vision call,
            # so an explicit provider failure does not erase the user's
            # evidence.  Text-only rows are written only after the pack accepts
            # the turn, which keeps unaffiliated text untouched.
            store.append_message(
                session_id,
                "user",
                prompt,
                allow_empty=True,
                attachments=attachments,
                author={"kind": "user", "display_name": "用户"},
            )

        lookup_holder: _LazyProcedureLookup | None = None
        result: dict[str, Any] | None = None
        branch_configured = True

        if typed:
            branch_configured = typed_route is not None
            if typed_route is None:
                result = None
            elif typed_route.kind == "generic":
                if records:
                    # Ordinary image: separate generic multimodal adapter, no
                    # business observer/schema and no specialist rule.  The
                    # attachment handle is the only store needed here.
                    result = image_dialog.run_generic_image_turn(
                        records=records,
                        prompt=prompt,
                    )
                else:
                    _persist_scene_fallback_user(session_id, prompt)
                    return False
            elif typed_route.kind == "request_image":
                result = image_dialog.generic_attachment_request_payload()
            else:
                lookup_holder = _LazyProcedureLookup(_knowledge_store)

                def _typed_call() -> dict[str, Any] | None:
                    return image_dialog.run_typed_visual_turn(
                        pack=_PACK_IMPL,
                        turn=typed_turn,
                        route=typed_route,
                        records=records,
                        lookup=lookup_holder,
                    )

                if latency is not None:
                    with latency.span("server.image_guide", action="run"):
                        result = _typed_call()
                else:
                    result = _typed_call()
        else:
            route = image_dialog.select_scene(
                pack=_PACK_IMPL,
                prompt=prompt,
                history=history,
                has_image=bool(records),
            )
            branch_configured = route is not None
            if route is not None and route["scene"] == "generic":
                if records:
                    result = image_dialog.run_generic_image_turn(
                        records=records,
                        prompt=prompt,
                    )
                elif route.get("needs_attachment"):
                    result = image_dialog.generic_attachment_request_payload()
                else:
                    _persist_scene_fallback_user(session_id, prompt)
                    return False
            elif route is None and _image_hook() is None:
                # No business visual guide at all: the independent generic
                # image platform capability owns attached turns.  Text keeps
                # the ordinary worker path and opens no procedure store.
                if not records:
                    return False
                result = image_dialog.run_generic_image_turn(
                    records=records,
                    prompt=prompt,
                )
            else:
                lookup_holder = _LazyProcedureLookup(_knowledge_store)

                def _legacy_call() -> dict[str, Any] | None:
                    return image_dialog.run_visual_turn(
                        pack=_PACK_IMPL,
                        records=records,
                        prompt=prompt,
                        history=history,
                        lookup=lookup_holder,
                    )

                if latency is not None:
                    with latency.span("server.image_guide", action="run"):
                        result = _legacy_call()
                else:
                    result = _legacy_call()

        if result is None:
            if records:
                raise image_dialog.ImageDialogError(
                    422,
                    "image_guide_unaffiliated",
                    "这张图片没有匹配的图片引导流程",
                )
            if branch_configured:
                _persist_scene_fallback_user(session_id, prompt)
            return False
        if not records:
            store.append_message(
                session_id,
                "user",
                prompt,
                author={"kind": "user", "display_name": "用户"},
            )
        knowledge = lookup_holder.store if lookup_holder is not None else None
        _persist_image_answer(session_id, knowledge, result, updates)
        return True

    @dual(
        "/sessions/{session_id}/messages",
        ["POST"],
        tags=["会话"],
        summary="发送消息，返回 SSE 事件流（保持兼容）",
        responses={
            200: {
                "description": "text/event-stream：answer_delta / answer / handoff / interrupt / error / done",
                "content": {"text/event-stream": {}},
            },
            **API_ERROR_RESPONSES,
        },
    )
    def post_message(session_id: str, body: MessageRequest, request: Request):
        prompt = str(body.prompt or "").strip()
        attachment_ids = [str(item) for item in (body.attachment_ids or [])]
        if len(attachment_ids) > 1:
            _error(422, "too_many_attachments", "一次只能附带一张图片")
        if not prompt and not attachment_ids:
            _error(422, "empty_message", "请输入消息或附带一张图片")
        # A human ticket wins before any attachment validation: the reply is
        # rejected under the same handoff gate, with no queue row, transcript
        # row or worker reservation.  Text handoff keeps its existing path.
        if attachment_ids:
            _reject_image_during_handoff(session_id, attachment_ids)
            # Ownership/existence are checked here, before a worker reservation
            # or any transcript row is created.  A guessed id from another
            # session of the same user is a plain 404.
            _validate_turn_attachments(session_id, attachment_ids)
        request_payload: dict[str, Any] = {"prompt": prompt}
        if attachment_ids:
            request_payload["attachment_ids"] = attachment_ids
        if latency is None:
            kind, value = _handoff_or_reserve(session_id, prompt, attachment_ids)
            if kind == "handoff":
                return _handoff_sse(value["ticket"], value["message"])
            return _sse(session_id, request_payload, "run", value, request=request)
        request_id = request.headers.get("X-RVS-Request-Id") or latency.new_id("req")
        turn_id = request.headers.get("X-RVS-Turn-Id") or latency.new_id("turn")
        cold = manager.peek(session_id) is None
        ctx = {
            "request_id": request_id,
            "turn_id": turn_id,
            "cold": cold,
            "process_role": "server",
        }
        with latency.bind_context(**ctx):
            latency.point("server.receive", path="/messages", cold=cold)
            with latency.span("server.reserve", cold=cold):
                kind, value = _handoff_or_reserve(
                    session_id, prompt, attachment_ids
                )
            if kind == "handoff":
                return _handoff_sse(value["ticket"], value["message"])
            request_span = latency.open_span("server.request", cold=cold)
            return _sse(
                session_id,
                request_payload,
                "run",
                value,
                latency_ctx=ctx,
                request_span=request_span,
                request=request,
            )

    @dual(
        "/sessions/{session_id}/resume",
        ["POST"],
        tags=["会话"],
        summary="恢复审批中断，返回 SSE 事件流",
        responses={
            200: {
                "description": "text/event-stream：answer / interrupt / error / done",
                "content": {"text/event-stream": {}},
            },
            **API_ERROR_RESPONSES,
        },
    )
    def resume_message(session_id: str, body: ResumeRequest, request: Request):
        reservation = _reserve(session_id, resume=True)
        return _sse(
            session_id,
            {"thread_id": body.thread_id, "decision": body.decision},
            "resume",
            reservation,
            request=request,
        )

    # ------------------------------------------------------------ files
    @dual(
        "/sessions/{session_id}/files",
        ["GET"],
        tags=["文件"],
        summary="列出会话工作区文件",
        response_model=FileListResult,
    )
    def list_files(session_id: str):
        try:
            files = store.workspace_files(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return {"files": files, "workspace": str(store.workspace_path(session_id))}

    @dual(
        "/sessions/{session_id}/files",
        ["POST"],
        tags=["文件"],
        summary="上传文件（multipart，最大 10 MB）",
        response_model=UploadResult,
    )
    def upload_file(session_id: str, file: UploadFile = File(...)):
        try:
            store.get(session_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        filename = file.filename or ""
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
        ):
            _error(422, "invalid_filename", "无效文件名")
        root = store.workspace_path(session_id).resolve()
        target = (root / "uploads" / filename).resolve()
        if not target.is_relative_to(root):
            _error(422, "path_escape", "文件路径超出工作区")
        data = file.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            _error(413, "file_too_large", "单个文件不能超过 10 MB")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as output:
                output.write(data)
        except FileExistsError:
            _error(409, "file_exists", "同名文件已存在，请重命名后上传")
        return {"path": "uploads/" + filename, "workspace": str(root)}

    @dual("/sessions/{session_id}/file", ["GET"])
    def download_file(session_id: str, path: str):
        try:
            target = store.resolve_workspace_file(session_id, path)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, FileNotFoundError):
                _error(404, "file_not_found", str(exc))
            _map_exception(exc)
        return FileResponse(target, filename=target.name)

    # ------------------------------------------------------------ images
    @dual(
        "/sessions/{session_id}/images",
        ["POST"],
        tags=["图片"],
        summary="上传会话图片（multipart field file，最大 5 MiB）",
        status_code=201,
        responses={
            201: {"description": "已归一化的媒体描述"},
            **API_ERROR_RESPONSES,
        },
    )
    def upload_session_image(session_id: str, file: UploadFile = File(...)):
        try:
            store.get(session_id)
            attachments_store = _require_image_guide(vision=True)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        data = file.file.read(image_dialog.MAX_IMAGE_BYTES + 1)
        if len(data) > image_dialog.MAX_IMAGE_BYTES:
            _error(413, "image_too_large", "图片不能超过 5 MiB")
        try:
            normalised, mime_type = image_dialog.normalize_image(data)
            image_id = image_dialog.new_image_id()
            image_dialog.put_session_image(
                attachments_store, session_id, image_id, mime_type, normalised
            )
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        descriptor = image_dialog.session_image_descriptor(
            session_id, image_id, mime_type
        )
        return JSONResponse(
            status_code=201,
            content=descriptor,
            headers={"Cache-Control": "private, no-store"},
        )

    @dual(
        "/sessions/{session_id}/images/{image_id}",
        ["GET"],
        tags=["图片"],
        summary="读取会话图片（私有缓存）",
    )
    def get_session_image(session_id: str, image_id: str):
        try:
            store.get(session_id)
            attachments_store = _attachment_store()
            record = image_dialog.load_attachment_records(
                attachments_store, session_id, [image_id]
            )[0]
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return _media_payload(record)

    @dual(
        "/knowledge/media/{media_id}",
        ["GET"],
        tags=["图片"],
        summary="读取知识库媒体（需要普通访问凭据）",
    )
    def get_knowledge_media(media_id: str):
        try:
            knowledge = _knowledge_store()
            record = image_dialog.load_media_record(knowledge, media_id)
        except Exception as exc:  # noqa: BLE001
            _map_exception(exc)
        return _media_payload(record)

    # ------------------------------------------------------------ telemetry
    # M3: internal-only endpoint (nginx 127.0.0.1:8083 proxies here; the public
    # server returns 404 for /internal/metrics and /api/metrics).
    @app.get("/internal/metrics", include_in_schema=False)
    def internal_metrics():
        try:
            metrics.set_gauge("rvs_workers_active", manager.live_count())
            metrics.set_gauge("rvs_workers_capacity", MAX_WORKERS)
            sessions = store.list()
            metrics.set_gauge(
                "rvs_sessions_active",
                sum(1 for item in sessions if str(item.get("status")) == "active"),
            )
            ticket_counts: dict[str, int] = {}
            for item in sessions:
                session_id = str(item.get("session_id") or "")
                if not session_id:
                    continue
                try:
                    ticket = handoff.current(session_id)
                except Exception:  # noqa: BLE001
                    continue
                if ticket:
                    status = str(ticket.get("status") or "unknown")
                    ticket_counts[status] = ticket_counts.get(status, 0) + 1
            for status, count in ticket_counts.items():
                metrics.set_gauge("rvs_handoff_tickets", count, status=status)
        except Exception:  # noqa: BLE001 - metrics must not fail the scrape
            pass
        return PlainTextResponse(metrics.render(), media_type=PROMETHEUS_CONTENT_TYPE)

    # M3: request log/id + HTTP metrics middleware. Added last so it is the
    # outermost layer: it sees the final status of security_guard responses and
    # covers the whole SSE stream.
    _in_flight = {"value": 0}
    _sse_active = {"value": 0}

    def _on_start(scope: dict) -> None:
        _in_flight["value"] += 1
        metrics.set_gauge("rvs_http_in_flight_requests", _in_flight["value"])
        if scope.get("method", "").upper() == "POST" and str(
            scope.get("path", "")
        ).endswith("/messages"):
            _sse_active["value"] += 1
            metrics.set_gauge("rvs_sse_streams_active", _sse_active["value"])

    def _on_record(record: dict) -> None:
        _in_flight["value"] = max(0, _in_flight["value"] - 1)
        metrics.set_gauge("rvs_http_in_flight_requests", _in_flight["value"])
        if str(record.get("path", "")).endswith("/messages") and record.get(
            "method"
        ) == "POST":
            _sse_active["value"] = max(0, _sse_active["value"] - 1)
            metrics.set_gauge("rvs_sse_streams_active", _sse_active["value"])
        try:
            metrics.inc(
                "rvs_http_requests_total",
                method=str(record.get("method") or ""),
                route=_route_label(str(record.get("path") or "")),
                status=str(record.get("status")),
            )
            metrics.observe(
                "rvs_http_request_duration_seconds",
                float(record.get("duration_ms") or 0.0) / 1000.0,
                method=str(record.get("method") or ""),
                route=_route_label(str(record.get("path") or "")),
            )
        except Exception:  # noqa: BLE001 - metrics must not affect requests
            pass

    def _record_enricher(scope: dict) -> dict:
        state = scope.get("state") or {}
        return {
            "subject_kind": state.get("rvs_subject_kind"),
            "subject_id": state.get("rvs_subject_id"),
            "session_id": state.get("rvs_session_id"),
        }

    app.add_middleware(
        RequestLogMiddleware,
        on_start=_on_start,
        on_record=_on_record,
        record_enricher=_record_enricher,
        trust_proxy_headers=str(os.getenv("RVS_TRUST_PROXY_HEADERS", "") or "").lower()
        in {"1", "true", "yes", "on"},
    )

    # ------------------------------------------------------------ product UI
    # A separated docker deployment sets RVS_SERVE_STATIC=false and nginx
    # serves product_ui.  The default keeps the historical same-process UI.
    if static_hosting_enabled():

        @app.get("/admin")
        @app.get("/admin.html", include_in_schema=False)
        def admin_page():
            root = _ui_root(config)
            target = root / "admin.html"
            if not target.is_file():
                _error(404, "admin_missing", "后台页面缺失")
            return FileResponse(target, headers={"Cache-Control": "no-store"})

        @app.get("/", include_in_schema=False)
        def index():
            root = _ui_root(config)
            target = root / "index.html"
            if not target.is_file():
                _error(503, "frontend_missing", "实例前端缺失")
            return FileResponse(target, headers={"Cache-Control": "no-store"})

        @app.get("/{path:path}", include_in_schema=False)
        def static_file(path: str):
            root = _ui_root(config).resolve()
            target = (root / path).resolve()
            # Only /admin and /admin.html may serve the admin page; a path
            # variant must not bypass the admin guard.
            if target.name.lower() == "admin.html":
                _error(404, "not_found", "页面不存在")
            if target.is_file() and target.is_relative_to(root):
                return FileResponse(target, headers={"Cache-Control": "no-store"})
            return index()

    return app


def main() -> None:
    import argparse

    from modules.instances.runtime.bootstrap import (
        configure_environment,
        load_instance_config,
        resolve_instance_config,
    )

    parser = argparse.ArgumentParser(description="Agent Harness instance runtime")
    parser.add_argument("--instance-config")
    parser.add_argument("--instance-root")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    config = load_instance_config(
        resolve_instance_config(
            instance_config=args.instance_config, instance_root=args.instance_root
        )
    )
    if args.host:
        config.host = args.host
    if args.port is not None:
        config.port = args.port
    configure_environment(config)
    import uvicorn

    # The session store, manager and handoff file locks are process-local.
    # Keep exactly one worker so two processes cannot diverge on session state.
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        workers=1,
        timeout_graceful_shutdown=10,
        access_log=False,
    )


if __name__ == "__main__":
    main()
