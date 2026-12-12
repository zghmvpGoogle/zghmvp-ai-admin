"""数据集仅描述获批字段，不接受 SQL 或连接参数。"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType

Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Name = Annotated[str, Field(min_length=1, max_length=80)]
Kind = Literal["results", "metrics", "employees", "departments", "external"]
Classification = Literal["dimension", "measure"]


class DatasetGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    access_level: ObjectGrantAccessLevel
    include_descendants: bool = False


class ExternalBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: UUID
    table: Identifier
    department_id_column: Identifier | None = None
    employee_no_column: Identifier | None = None
    person_related: bool = True
    columns: dict[Identifier, Classification] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if self.person_related != bool(self.employee_no_column):
            raise ValueError("涉人表必须绑定稳定工号，非涉人表不得绑定工号")
        if not (self.department_id_column or self.employee_no_column):
            raise ValueError("必须绑定部门编号列或工号列")
        if {self.department_id_column, self.employee_no_column}.intersection(self.columns):
            raise ValueError("映射键不能作为展示字段")
        if self.department_id_column and self.department_id_column == self.employee_no_column:
            raise ValueError("部门与工号不能使用同一列")
        return self


class DatasetDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    kind: Kind
    external: ExternalBinding | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.kind == "external") != (self.external is not None):
            raise ValueError("仅外部表必须提供映射和分类")
        return self


class DatasetSave(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    definition: DatasetDefinition
    grants: list[DatasetGrant] = Field(default_factory=list, max_length=200)
    id: UUID | None = None
    version: int | None = Field(default=None, ge=1)


class DatasetRename(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    version: int = Field(ge=1)


class DatasetItem(BaseModel):
    id: UUID
    version: int
    name: str
    kind: Kind
    columns: dict[str, Classification]
    can_edit: bool
    management: DatasetSave | None = None


class DatasetList(BaseModel):
    items: list[DatasetItem]
    can_manage: bool


class DatasetChange(BaseModel):
    id: UUID
