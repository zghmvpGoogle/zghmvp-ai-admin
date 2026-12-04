from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core.errors import ErrorCode, ErrorResponse, register_error_handlers
from app.main import app


class _ProbePayload(BaseModel):
    phone: str
    count: int


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_app_registers_request_validation_error_handler() -> None:
    assert RequestValidationError in app.exception_handlers


def test_request_validation_error_returns_unified_error_response() -> None:
    probe = FastAPI()
    register_error_handlers(probe)

    @probe.post("/probe")
    def create_probe(payload: _ProbePayload) -> _ProbePayload:
        return payload

    response = TestClient(probe).post("/probe", json={"count": "not-an-int"})
    assert response.status_code == 422

    parsed = ErrorResponse.model_validate(response.json())
    assert parsed.code == ErrorCode.VALIDATION_FAILED
    assert parsed.message == "请求参数校验失败"
    assert parsed.detail is not None
    fields = parsed.detail.get("fields")
    assert isinstance(fields, list)
    locs = [item["loc"] for item in fields if isinstance(item, dict)]
    assert ["body", "phone"] in locs
    assert ["body", "count"] in locs
