"""稳定错误码与全局校验错误处理器：前后端共用，前端只按 code 分支处理。"""

import logging
from enum import StrEnum

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import validation_error_definition, validation_error_response_definition
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, JsonValue
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.request_id import REQUEST_ID_HEADER, get_request_id, resolve_request_id

logger = logging.getLogger(__name__)

_SCHEMA_REF_PREFIX = "#/components/schemas/"
_HTTP_VALIDATION_ERROR_REF = f"{_SCHEMA_REF_PREFIX}HTTPValidationError"
_ERROR_RESPONSE_REF = f"{_SCHEMA_REF_PREFIX}ErrorResponse"


class ErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    AUTH_TOKEN_EXPIRED = "AUTH_TOKEN_EXPIRED"
    AUTH_SESSION_REVOKED = "AUTH_SESSION_REVOKED"
    AUTH_SESSION_STALE = "AUTH_SESSION_STALE"
    PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"
    TENANT_SELECTION_REQUIRED = "TENANT_SELECTION_REQUIRED"
    TENANT_UNAVAILABLE = "TENANT_UNAVAILABLE"
    TENANT_MAINTENANCE = "TENANT_MAINTENANCE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    PLAN_LIMIT_EXCEEDED = "PLAN_LIMIT_EXCEEDED"
    ANNOUNCEMENT_ACK_REQUIRED = "ANNOUNCEMENT_ACK_REQUIRED"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    AI_CONFIRMATION_INVALID = "AI_CONFIRMATION_INVALID"
    OBJECT_VERSION_CONFLICT = "OBJECT_VERSION_CONFLICT"
    LAST_PLATFORM_ADMIN = "LAST_PLATFORM_ADMIN"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorResponse(BaseModel):
    code: ErrorCode = Field(description="稳定的机器码，前端只按它分支处理")
    message: str = Field(description="中文提示，可直接展示给用户")
    detail: dict[str, JsonValue] | None = Field(default=None, description="附加信息，如 VALIDATION_FAILED 的 fields")


class AppError(Exception):
    """业务与鉴权层抛出的结构化错误，由全局处理器转换为统一 ErrorResponse。"""

    def __init__(
        self,
        *,
        status_code: int,
        code: ErrorCode,
        message: str,
        detail: dict[str, JsonValue] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail
        self.headers = headers


_HTTP_STATUS_ERROR_MAP: dict[int, tuple[ErrorCode, str]] = {
    401: (ErrorCode.AUTH_REQUIRED, "请先登录"),
    403: (ErrorCode.PERMISSION_DENIED, "无权执行此操作"),
    404: (ErrorCode.NOT_FOUND, "请求的资源不存在"),
    405: (ErrorCode.METHOD_NOT_ALLOWED, "请求方法不被允许"),
    422: (ErrorCode.VALIDATION_FAILED, "请求参数校验失败"),
    429: (ErrorCode.RATE_LIMITED, "请求过于频繁，请稍后重试"),
}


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


def register_error_handlers(app: FastAPI) -> None:
    """注册统一错误响应处理器（业务错误、参数校验、404/405、未处理异常），并统一 OpenAPI 422 契约。"""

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
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _HTTP_STATUS_ERROR_MAP.get(
            exc.status_code,
            (ErrorCode.INTERNAL_ERROR, "系统内部错误，请稍后重试"),
        )
        payload = ErrorResponse(code=code, message=message, detail=None)
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(mode="json"),
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        raw_req_id = getattr(request.state, "request_id", None) or get_request_id()
        request_id = (
            raw_req_id if isinstance(raw_req_id, str) else resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        )
        logger.error(
            "请求处理发生未预期异常",
            exc_info=exc,
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
            },
        )
        payload = ErrorResponse(
            code=ErrorCode.INTERNAL_ERROR,
            message="系统内部错误，请稍后重试",
            detail=None,
        )
        return JSONResponse(
            status_code=500,
            content=payload.model_dump(mode="json"),
            headers={REQUEST_ID_HEADER: request_id},
        )

    original_openapi = app.openapi

    def _unified_openapi() -> dict[str, object]:
        return _rewrite_validation_error_schema(original_openapi())

    app.openapi = _unified_openapi
