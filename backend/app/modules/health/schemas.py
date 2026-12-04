"""健康检查的出参模型。"""

from typing import Literal

from pydantic import BaseModel, Field


class HealthRead(BaseModel):
    status: Literal["ok"] = Field(description="接口进程存活时为 ok")
