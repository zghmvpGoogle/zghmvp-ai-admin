"""健康检查与就绪探针的出参模型。"""

from typing import Literal

from pydantic import BaseModel, Field


class HealthRead(BaseModel):
    status: Literal["ok"] = Field(description="接口进程存活或就绪时为 ok")


class HealthUnavailableRead(BaseModel):
    status: Literal["unavailable"] = Field(description="服务暂未就绪（不泄露内部诊断细节）")
