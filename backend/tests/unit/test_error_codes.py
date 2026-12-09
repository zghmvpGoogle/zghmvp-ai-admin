"""稳定错误码单元测试（INV-11）：校验 OBJECT_IN_USE 与 LAST_TENANT_ADMIN 映射、OpenAPI 枚举与方案表格一致性。"""

import json
from pathlib import Path

from app.core.errors import ERROR_CODE_STATUS, AppError, ErrorCode

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent


def test_object_in_use_and_last_tenant_admin_map_to_409_and_sync_with_openapi_and_docs() -> None:
    assert ErrorCode.OBJECT_IN_USE == "OBJECT_IN_USE"
    assert ErrorCode.LAST_TENANT_ADMIN == "LAST_TENANT_ADMIN"
    assert ErrorCode.APPROVAL_REQUIRED == "APPROVAL_REQUIRED"
    assert ErrorCode.EXPORT_NOT_READY == "EXPORT_NOT_READY"
    assert ErrorCode.EXPORT_STALE == "EXPORT_STALE"
    assert ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED == "EXPORT_ROW_LIMIT_EXCEEDED"
    assert ERROR_CODE_STATUS[ErrorCode.OBJECT_IN_USE] == 409
    assert ERROR_CODE_STATUS[ErrorCode.LAST_TENANT_ADMIN] == 409
    assert ERROR_CODE_STATUS[ErrorCode.APPROVAL_REQUIRED] == 403
    assert ERROR_CODE_STATUS[ErrorCode.EXPORT_NOT_READY] == 409
    assert ERROR_CODE_STATUS[ErrorCode.EXPORT_STALE] == 409
    assert ERROR_CODE_STATUS[ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED] == 422

    err_in_use = AppError(ErrorCode.OBJECT_IN_USE, "对象仍被引用，不能删除", detail={"references": {"employees": 2}})
    assert err_in_use.status_code == 409

    err_last_admin = AppError(
        ErrorCode.LAST_TENANT_ADMIN,
        "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
    )
    assert err_last_admin.status_code == 409

    err_approval = AppError(ErrorCode.APPROVAL_REQUIRED, "该操作属于高危操作，需经高危审批")
    assert err_approval.status_code == 403

    openapi_doc = json.loads((BACKEND_DIR / "openapi.json").read_text(encoding="utf-8"))
    error_code_enum = openapi_doc["components"]["schemas"]["ErrorCode"]["enum"]
    assert "OBJECT_IN_USE" in error_code_enum
    assert "LAST_TENANT_ADMIN" in error_code_enum
    assert "APPROVAL_REQUIRED" in error_code_enum
    assert "EXPORT_NOT_READY" in error_code_enum
    assert "EXPORT_STALE" in error_code_enum
    assert "EXPORT_ROW_LIMIT_EXCEEDED" in error_code_enum

    arch_doc = (REPO_ROOT / "docs" / "architecture" / "backend" / "03-Web-与接口层.md").read_text(encoding="utf-8")
    assert (
        "| `OBJECT_IN_USE` | 409 | 对象仍被引用，不能删除（`detail.references` 给出各类引用数量） | 提示引用情况 |"
        in arch_doc
    )
    assert (
        "| `LAST_TENANT_ADMIN` | 409 | 操作会导致本租户可用租户管理员变为 0 | 提示保持至少一名可用租户管理员 |"
        in arch_doc
    )
    assert (
        "| `APPROVAL_REQUIRED` | 403 | 该操作属于高危操作，需经审批（S3B 起引导发起审批） | 提示需走高危审批 |"
        in arch_doc
    )
