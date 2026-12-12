"""稳定错误码与全局错误处理器：前后端共用，HTTP 状态由错误码表唯一推导。"""

import copy
import logging
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import validation_error_definition, validation_error_response_definition
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute, iter_route_contexts
from pydantic import BaseModel, Field, JsonValue
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.request_id import REQUEST_ID_HEADER, get_request_id, resolve_request_id

logger = logging.getLogger(__name__)

_SCHEMA_REF_PREFIX = "#/components/schemas/"
_HTTP_VALIDATION_ERROR_REF = f"{_SCHEMA_REF_PREFIX}HTTPValidationError"
_ERROR_RESPONSE_REF = f"{_SCHEMA_REF_PREFIX}ErrorResponse"
_REQUEST_ID_HEADER_LOWER = b"x-request-id"


class ErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    AUTH_TOKEN_EXPIRED = "AUTH_TOKEN_EXPIRED"
    AUTH_SESSION_REVOKED = "AUTH_SESSION_REVOKED"
    AUTH_SESSION_STALE = "AUTH_SESSION_STALE"
    AUTH_ACCOUNT_BANNED = "AUTH_ACCOUNT_BANNED"
    PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"
    TENANT_SELECTION_REQUIRED = "TENANT_SELECTION_REQUIRED"
    TENANT_UNAVAILABLE = "TENANT_UNAVAILABLE"
    TENANT_MAINTENANCE = "TENANT_MAINTENANCE"
    SYSTEM_MAINTENANCE = "SYSTEM_MAINTENANCE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    GRANT_EXCEEDS_OPERATOR = "GRANT_EXCEEDS_OPERATOR"
    PLAN_LIMIT_EXCEEDED = "PLAN_LIMIT_EXCEEDED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_SELF_REVIEW = "APPROVAL_SELF_REVIEW"
    ANNOUNCEMENT_ACK_REQUIRED = "ANNOUNCEMENT_ACK_REQUIRED"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    AI_CONFIRMATION_INVALID = "AI_CONFIRMATION_INVALID"
    AI_CONVERSATION_BUSY = "AI_CONVERSATION_BUSY"
    AI_UNAVAILABLE = "AI_UNAVAILABLE"
    OBJECT_VERSION_CONFLICT = "OBJECT_VERSION_CONFLICT"
    LAST_PLATFORM_ADMIN = "LAST_PLATFORM_ADMIN"
    OBJECT_IN_USE = "OBJECT_IN_USE"
    LAST_TENANT_ADMIN = "LAST_TENANT_ADMIN"
    SOD_CONFLICT = "SOD_CONFLICT"
    APPROVAL_STATE_CONFLICT = "APPROVAL_STATE_CONFLICT"
    APPROVAL_NO_SECOND_APPROVER = "APPROVAL_NO_SECOND_APPROVER"
    TENANT_STATE_CONFLICT = "TENANT_STATE_CONFLICT"
    EXPORT_NOT_READY = "EXPORT_NOT_READY"
    EXPORT_STALE = "EXPORT_STALE"
    TASK_NOT_RETRYABLE = "TASK_NOT_RETRYABLE"
    ANNOUNCEMENT_STATE_CONFLICT = "ANNOUNCEMENT_STATE_CONFLICT"
    ANNOUNCEMENT_MIN_READ_NOT_MET = "ANNOUNCEMENT_MIN_READ_NOT_MET"
    SERVICE_ACCOUNT_STATE_CONFLICT = "SERVICE_ACCOUNT_STATE_CONFLICT"
    ACCESS_REVIEW_STATE_CONFLICT = "ACCESS_REVIEW_STATE_CONFLICT"
    MULTIPART_UPLOAD_STATE_CONFLICT = "MULTIPART_UPLOAD_STATE_CONFLICT"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    ANALYSIS_TIMEOUT = "ANALYSIS_TIMEOUT"
    ANALYSIS_CANCELLED = "ANALYSIS_CANCELLED"
    ANALYSIS_ISOLATION = "ANALYSIS_ISOLATION"
    ANALYSIS_LIMIT = "ANALYSIS_LIMIT"
    ANALYSIS_USER_BUSY = "ANALYSIS_USER_BUSY"
    ANALYSIS_TENANT_BUSY = "ANALYSIS_TENANT_BUSY"
    EXPORT_ROW_LIMIT_EXCEEDED = "EXPORT_ROW_LIMIT_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# 稳定错误码到 HTTP 状态的唯一映射来源（与架构方案“稳定错误码”表逐行一致）
ERROR_CODE_STATUS: Final[Mapping[ErrorCode, int]] = MappingProxyType(
    {
        ErrorCode.AUTH_REQUIRED: 401,
        ErrorCode.AUTH_INVALID_CREDENTIALS: 401,
        ErrorCode.AUTH_TOKEN_EXPIRED: 401,
        ErrorCode.AUTH_SESSION_REVOKED: 401,
        ErrorCode.AUTH_SESSION_STALE: 401,
        ErrorCode.AUTH_ACCOUNT_BANNED: 403,
        ErrorCode.PASSWORD_CHANGE_REQUIRED: 403,
        ErrorCode.TENANT_SELECTION_REQUIRED: 403,
        ErrorCode.TENANT_UNAVAILABLE: 403,
        ErrorCode.TENANT_MAINTENANCE: 503,
        ErrorCode.SYSTEM_MAINTENANCE: 503,
        ErrorCode.PERMISSION_DENIED: 403,
        ErrorCode.GRANT_EXCEEDS_OPERATOR: 403,
        ErrorCode.PLAN_LIMIT_EXCEEDED: 403,
        ErrorCode.APPROVAL_REQUIRED: 403,
        ErrorCode.APPROVAL_SELF_REVIEW: 403,
        ErrorCode.ANNOUNCEMENT_ACK_REQUIRED: 403,
        ErrorCode.NOT_FOUND: 404,
        ErrorCode.METHOD_NOT_ALLOWED: 405,
        ErrorCode.AI_CONFIRMATION_INVALID: 409,
        ErrorCode.AI_CONVERSATION_BUSY: 409,
        ErrorCode.AI_UNAVAILABLE: 503,
        ErrorCode.OBJECT_VERSION_CONFLICT: 409,
        ErrorCode.LAST_PLATFORM_ADMIN: 409,
        ErrorCode.OBJECT_IN_USE: 409,
        ErrorCode.LAST_TENANT_ADMIN: 409,
        ErrorCode.SOD_CONFLICT: 409,
        ErrorCode.APPROVAL_STATE_CONFLICT: 409,
        ErrorCode.APPROVAL_NO_SECOND_APPROVER: 409,
        ErrorCode.TENANT_STATE_CONFLICT: 409,
        ErrorCode.EXPORT_NOT_READY: 409,
        ErrorCode.EXPORT_STALE: 409,
        ErrorCode.TASK_NOT_RETRYABLE: 409,
        ErrorCode.ANNOUNCEMENT_STATE_CONFLICT: 409,
        ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET: 409,
        ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT: 409,
        ErrorCode.ACCESS_REVIEW_STATE_CONFLICT: 409,
        ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT: 409,
        ErrorCode.VALIDATION_FAILED: 422,
        ErrorCode.ANALYSIS_TIMEOUT: 422,
        ErrorCode.ANALYSIS_CANCELLED: 409,
        ErrorCode.ANALYSIS_ISOLATION: 503,
        ErrorCode.ANALYSIS_LIMIT: 422,
        ErrorCode.ANALYSIS_USER_BUSY: 429,
        ErrorCode.ANALYSIS_TENANT_BUSY: 429,
        ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED: 422,
        ErrorCode.RATE_LIMITED: 429,
        ErrorCode.INTERNAL_ERROR: 500,
    }
)


class ErrorResponse(BaseModel):
    code: ErrorCode = Field(description="稳定的机器码，前端只按它分支处理")
    message: str = Field(description="中文提示，可直接展示给用户")
    detail: dict[str, JsonValue] | None = Field(default=None, description="附加信息，如 VALIDATION_FAILED 的 fields")


class AppError(Exception):
    """业务与鉴权层抛出的结构化错误，HTTP 状态由 ERROR_CODE_STATUS 唯一推导。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        detail: Mapping[str, JsonValue] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if code is ErrorCode.RATE_LIMITED:
            retry_after = detail.get("retry_after_seconds") if detail is not None else None
            if not isinstance(retry_after, int) or isinstance(retry_after, bool) or retry_after <= 0:
                raise ValueError("RATE_LIMITED 错误必须提供正整数 detail.retry_after_seconds")
        super().__init__(message)
        self.code = code
        self.status_code = ERROR_CODE_STATUS[code]
        self.message = message
        self.detail: dict[str, JsonValue] | None = dict(detail) if detail is not None else None
        self.headers: dict[str, str] | None = dict(headers) if headers is not None else None


# 仅显式映射框架自身路由/鉴权产生的 HTTPException；其余未映射状态统一按未处理异常返回 500
_FRAMEWORK_HTTP_STATUS_MAP: Final[Mapping[int, tuple[ErrorCode, str]]] = MappingProxyType(
    {
        401: (ErrorCode.AUTH_REQUIRED, "请先登录"),
        404: (ErrorCode.NOT_FOUND, "请求的资源不存在"),
        405: (ErrorCode.METHOD_NOT_ALLOWED, "请求方法不被允许"),
    }
)


def _extract_request_id_from_scope(scope: Scope) -> str:
    state = scope.get("state")
    if isinstance(state, dict) and isinstance(state.get("request_id"), str):
        return state["request_id"]
    ctx_id = get_request_id()
    if ctx_id is not None:
        return ctx_id
    for key, value in scope.get("headers", ()):
        if key.lower() == _REQUEST_ID_HEADER_LOWER:
            return resolve_request_id(value.decode("latin-1"))
    return resolve_request_id(None)


def _build_unexpected_error_response(
    *,
    request_id: str,
    method: str | None,
    path: str | None,
    exception_type: str,
    http_status: int | None = None,
) -> JSONResponse:
    """仅记录安全诊断摘要与请求编号，返回统一 500 响应，绝不输出异常正文或堆栈。"""
    extra: dict[str, object] = {
        "request_id": request_id,
        "method": method,
        "path": path,
        "exception_type": exception_type,
    }
    if http_status is not None:
        extra["http_status"] = http_status
    logger.error("请求处理发生未预期异常", extra=extra)
    payload = ErrorResponse(
        code=ErrorCode.INTERNAL_ERROR,
        message="系统内部错误，请稍后重试",
        detail=None,
    )
    return JSONResponse(
        status_code=ERROR_CODE_STATUS[ErrorCode.INTERNAL_ERROR],
        content=payload.model_dump(mode="json"),
        headers={REQUEST_ID_HEADER: request_id},
    )


class _UnhandledExceptionMiddleware:
    """捕获未处理异常并返回统一 500 响应，不再向 Starlette/Uvicorn 二次重抛泄漏原文。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def _send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as exc:
            request_id = _extract_request_id_from_scope(scope)
            response = _build_unexpected_error_response(
                request_id=request_id,
                method=scope.get("method"),
                path=scope.get("path"),
                exception_type=type(exc).__qualname__,
            )
            if not response_started:
                await response(scope, receive, send)


def is_fastapi_http_validation_error_schema(schema: object) -> bool:
    return isinstance(schema, dict) and schema == validation_error_response_definition


def is_fastapi_validation_error_schema(schema: object) -> bool:
    return isinstance(schema, dict) and schema == validation_error_definition


def _collect_schema_refs(node: object, refs: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_SCHEMA_REF_PREFIX):
            refs.add(ref.removeprefix(_SCHEMA_REF_PREFIX))
        for value in node.values():
            _collect_schema_refs(value, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_schema_refs(item, refs)


def _referenced_schemas_excluding(document: dict[str, object], excluded_schema_name: str) -> set[str]:
    refs: set[str] = set()
    for key, value in document.items():
        if key == "components" and isinstance(value, dict):
            for comp_key, comp_val in value.items():
                if comp_key == "schemas" and isinstance(comp_val, dict):
                    for schema_name, schema_def in comp_val.items():
                        if schema_name != excluded_schema_name:
                            _collect_schema_refs(schema_def, refs)
                else:
                    _collect_schema_refs(comp_val, refs)
        else:
            _collect_schema_refs(value, refs)
    return refs


def _rewrite_validation_error_schema(schema: dict[str, object]) -> dict[str, object]:
    """将 FastAPI 自动生成的 422 HTTPValidationError 统一替换为 ErrorResponse，仅清理无引用的框架默认组件。"""
    components = schema.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else None
    has_fastapi_http_val_err = isinstance(schemas, dict) and is_fastapi_http_validation_error_schema(
        schemas.get("HTTPValidationError")
    )

    replaced_any = False
    paths = schema.get("paths")
    if isinstance(paths, dict) and has_fastapi_http_val_err:
        for path_item in paths.values():
            if not isinstance(path_item, dict):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.get("responses")
                if not isinstance(responses, dict):
                    continue
                resp_422 = responses.get("422")
                if not isinstance(resp_422, dict):
                    continue
                content = resp_422.get("content")
                json_media = content.get("application/json") if isinstance(content, dict) else None
                media_schema = json_media.get("schema") if isinstance(json_media, dict) else None
                if isinstance(media_schema, dict) and media_schema.get("$ref") == _HTTP_VALIDATION_ERROR_REF:
                    responses["422"] = {
                        "description": "请求参数校验失败",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": _ERROR_RESPONSE_REF},
                            }
                        },
                    }
                    replaced_any = True

    if isinstance(schemas, dict):
        if replaced_any and "ErrorResponse" not in schemas:
            error_schema = ErrorResponse.model_json_schema(ref_template="#/components/schemas/{model}")
            defs = error_schema.pop("$defs", None)
            if isinstance(defs, dict):
                for def_name, def_schema in defs.items():
                    schemas.setdefault(def_name, def_schema)
            schemas["ErrorResponse"] = error_schema

        if (
            "HTTPValidationError" in schemas
            and is_fastapi_http_validation_error_schema(schemas["HTTPValidationError"])
            and "HTTPValidationError" not in _referenced_schemas_excluding(schema, "HTTPValidationError")
        ):
            schemas.pop("HTTPValidationError")

        if (
            "ValidationError" in schemas
            and is_fastapi_validation_error_schema(schemas["ValidationError"])
            and "ValidationError" not in _referenced_schemas_excluding(schema, "ValidationError")
        ):
            schemas.pop("ValidationError")

    return schema


def _preserve_response_example_nulls(app: FastAPI, schema: dict[str, object]) -> dict[str, object]:
    """恢复被 FastAPI get_openapi(exclude_none=True) 递归裁掉的响应样例 null 字段，确保样例严格满足契约。"""
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return schema

    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute) or not route.responses:
            continue
        route_path = ctx.path_format or ctx.path or route.path
        path_item = paths.get(route_path)
        if not isinstance(path_item, dict):
            continue
        methods = ctx.methods or route.methods or set()
        for method in methods:
            operation = path_item.get(method.lower())
            if not isinstance(operation, dict):
                continue
            out_responses = operation.get("responses")
            if not isinstance(out_responses, dict):
                continue
            for status_key, resp_def in route.responses.items():
                if not isinstance(resp_def, dict):
                    continue
                src_content = resp_def.get("content")
                if not isinstance(src_content, dict):
                    continue
                out_resp = out_responses.get(str(status_key))
                if not isinstance(out_resp, dict):
                    continue
                out_content = out_resp.get("content")
                if not isinstance(out_content, dict):
                    continue
                for media_type, src_media in src_content.items():
                    if not isinstance(src_media, dict):
                        continue
                    out_media = out_content.get(media_type)
                    if not isinstance(out_media, dict):
                        continue
                    if "example" in src_media:
                        out_media["example"] = copy.deepcopy(src_media["example"])
                    if "examples" in src_media:
                        out_media["examples"] = copy.deepcopy(src_media["examples"])
    return schema


def register_error_handlers(app: FastAPI) -> None:
    """注册统一错误响应处理器（业务错误、参数校验、401/404/405、未处理异常），并统一 OpenAPI 422 契约。"""
    app.add_middleware(_UnhandledExceptionMiddleware)

    @app.exception_handler(AppError)
    async def _handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        payload = ErrorResponse(code=exc.code, message=exc.message, detail=exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(mode="json"),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        fields: list[JsonValue] = [
            {
                "loc": [part if isinstance(part, int) else str(part) for part in err.get("loc", ())],
                "code": str(err.get("type", "validation_error")),
                "message": str(err.get("msg", "参数校验失败")),
            }
            for err in exc.errors()
        ]
        payload = ErrorResponse(
            code=ErrorCode.VALIDATION_FAILED,
            message="请求参数校验失败",
            detail={"fields": fields},
        )
        return JSONResponse(
            status_code=ERROR_CODE_STATUS[ErrorCode.VALIDATION_FAILED],
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        mapped = _FRAMEWORK_HTTP_STATUS_MAP.get(exc.status_code)
        if mapped is not None:
            code, message = mapped
            payload = ErrorResponse(code=code, message=message, detail=None)
            return JSONResponse(
                status_code=ERROR_CODE_STATUS[code],
                content=payload.model_dump(mode="json"),
                headers=dict(exc.headers) if exc.headers else None,
            )
        request_id = _extract_request_id_from_scope(request.scope)
        return _build_unexpected_error_response(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            exception_type=type(exc).__qualname__,
            http_status=exc.status_code,
        )

    original_openapi = app.openapi

    def _unified_openapi() -> dict[str, object]:
        return _preserve_response_example_nulls(app, _rewrite_validation_error_schema(original_openapi()))

    app.openapi = _unified_openapi
