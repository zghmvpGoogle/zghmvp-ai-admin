"""/me/tasks 与 /me/tasks/{task_id} 的 OpenAPI 契约声明可被 ErrorResponse 解析的 401/403/404 错误样例。"""

import pytest

from app.core.errors import ErrorResponse
from app.main import app as fastapi_app


def _responses(path: str) -> dict[str, dict[str, object]]:
    return fastapi_app.openapi()["paths"][path]["get"]["responses"]


def _example(path: str, status: str) -> dict[str, object]:
    content = _responses(path)[status]["content"]
    assert isinstance(content, dict)
    return content["application/json"]["example"]


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("/api/v1/me/tasks", "401", None),
        ("/api/v1/me/tasks", "403", "TENANT_UNAVAILABLE"),
        ("/api/v1/me/tasks/{task_id}", "401", None),
        ("/api/v1/me/tasks/{task_id}", "403", "TENANT_UNAVAILABLE"),
        ("/api/v1/me/tasks/{task_id}", "404", "NOT_FOUND"),
    ],
)
def test_my_tasks_error_examples_are_valid_error_responses(path: str, status: str, code: str | None) -> None:
    example = _example(path, status)
    assert ErrorResponse.model_validate(example).message
    if code is not None:
        assert example["code"] == code
