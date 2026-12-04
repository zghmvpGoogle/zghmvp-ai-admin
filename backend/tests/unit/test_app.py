from app.main import app


def test_openapi_generates() -> None:
    schema = app.openapi()
    assert schema["info"]["title"] == "数据分析后台"
