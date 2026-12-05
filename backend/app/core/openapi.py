"""接口契约样例：用模型实例生成，样例随类型检查和模型校验。"""

from collections.abc import Mapping, Sequence

from pydantic import BaseModel

from app.core.errors import ErrorResponse


def contract_examples(
    success: BaseModel | Sequence[BaseModel],
    *,
    status_code: int = 200,
    errors: Mapping[int, ErrorResponse] | None = None,
) -> dict[int | str, dict[str, object]]:
    success_example: object = (
        success.model_dump(mode="json")
        if isinstance(success, BaseModel)
        else [item.model_dump(mode="json") for item in success]
    )
    responses: dict[int | str, dict[str, object]] = {
        status_code: {"content": {"application/json": {"example": success_example}}},
    }
    for error_status, error in (errors or {}).items():
        responses[error_status] = {
            "model": ErrorResponse,
            "content": {"application/json": {"example": error.model_dump(mode="json")}},
        }
    return responses
