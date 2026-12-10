"""租户数据字典接口入参与出参模型。

v1 尚无业务表引用字典项，首个引用字典项的业务模块须同 PR 为删除字典项加上引用检查。
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.tenant.dictionaries import DictionaryItemColor, DictionaryStatus

DictionaryTypeSortField = Literal[
    "sort_order",
    "-sort_order",
    "code",
    "-code",
    "name",
    "-name",
    "updated_at",
    "-updated_at",
]


class DictionaryItemResponse(BaseModel):
    item_id: UUID = Field(description="字典项编号")
    value: str = Field(description="字典项值（创建后不可修改）")
    label: str = Field(description="字典项显示名称")
    color: DictionaryItemColor = Field(description="语义标签颜色")
    status: DictionaryStatus = Field(description="字典项状态：enabled 或 disabled")
    remark: str | None = Field(default=None, description="备注说明")
    builtin: bool = Field(description="是否为系统内置字典项（内置对象只读）")
    sort_order: int = Field(ge=0, description="排序号（升序展示）")
    version: int = Field(ge=1, description="字典项版本号（编辑防并发覆盖）")


class DictionaryTypeSummary(BaseModel):
    type_id: UUID = Field(description="字典类型编号")
    code: str = Field(description="字典类型编码（创建后不可修改）")
    name: str = Field(description="字典类型名称")
    description: str | None = Field(default=None, description="字典类型说明")
    status: DictionaryStatus = Field(description="字典类型状态：enabled 或 disabled")
    builtin: bool = Field(description="是否为系统内置字典类型（内置对象只读）")
    sort_order: int = Field(ge=0, description="排序号")
    item_count: int = Field(ge=0, description="该类型下的字典项数量")
    updated_at: datetime = Field(description="最近更新时间")
    version: int = Field(ge=1, description="字典类型版本号（编辑与项集合变更防并发覆盖）")


class DictionaryTypeListResponse(BaseModel):
    items: list[DictionaryTypeSummary] = Field(description="当前页字典类型列表")
    total: int = Field(ge=0, description="符合条件的字典类型总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class DictionaryTypeDetailResponse(DictionaryTypeSummary):
    items: list[DictionaryItemResponse] = Field(description="该类型下按排序号升序排列的全部字典项")


class CreateDictionaryTypeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=64,
        description="字典类型编码（小写字母开头，仅含小写字母、数字和下划线）",
    )
    name: str = Field(min_length=1, max_length=64, description="字典类型名称（1–64 个字符）")
    description: str | None = Field(default=None, max_length=200, description="字典类型说明（最多 200 个字符）")
    sort_order: int | None = Field(default=None, ge=0, description="排序号（选填，默认排在最后）")


class UpdateDictionaryTypeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="字典类型名称（1–64 个字符）")
    description: str | None = Field(default=None, max_length=200, description="字典类型说明（最多 200 个字符）")
    sort_order: int = Field(ge=0, description="排序号")
    version: int = Field(ge=1, description="当前字典类型版本号（防并发覆盖）")


class UpdateDictionaryTypeStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: DictionaryStatus = Field(description="目标状态：enabled 或 disabled")
    version: int = Field(ge=1, description="当前字典类型版本号（防并发覆盖）")


class CreateDictionaryItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=64, description="字典项值（字母或数字开头，创建后不可修改）")
    label: str = Field(min_length=1, max_length=64, description="字典项显示名称（1–64 个字符）")
    color: DictionaryItemColor = Field(default=DictionaryItemColor.DEFAULT, description="语义标签颜色")
    remark: str | None = Field(default=None, max_length=200, description="备注说明（最多 200 个字符）")
    status: DictionaryStatus = Field(default=DictionaryStatus.ENABLED, description="初始状态（默认 enabled）")
    type_version: int = Field(ge=1, description="所属字典类型当前版本号（防并发修改项集合）")


class UpdateDictionaryItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=64, description="字典项显示名称（1–64 个字符）")
    color: DictionaryItemColor = Field(description="语义标签颜色")
    remark: str | None = Field(default=None, max_length=200, description="备注说明（最多 200 个字符）")
    status: DictionaryStatus = Field(description="目标状态：enabled 或 disabled")
    version: int = Field(ge=1, description="当前字典项版本号（防并发覆盖）")


class ReorderDictionaryItemsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_ids: list[UUID] = Field(description="该类型全部字典项编号的新顺序（不多不少）")
    type_version: int = Field(ge=1, description="所属字典类型当前版本号（防并发排序冲突）")


__all__ = [
    "CreateDictionaryItemRequest",
    "CreateDictionaryTypeRequest",
    "DictionaryItemColor",
    "DictionaryItemResponse",
    "DictionaryStatus",
    "DictionaryTypeDetailResponse",
    "DictionaryTypeListResponse",
    "DictionaryTypeSortField",
    "DictionaryTypeSummary",
    "ReorderDictionaryItemsRequest",
    "UpdateDictionaryItemRequest",
    "UpdateDictionaryTypeRequest",
    "UpdateDictionaryTypeStatusRequest",
]
