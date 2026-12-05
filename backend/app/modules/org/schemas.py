"""租户组织部门树接口入参与出参模型及跨模块引用统计模型。"""

from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

SORT_ORDER_MIN: Final[int] = 0
SORT_ORDER_MAX: Final[int] = 2_147_483_647
MAX_DEPARTMENT_TREE_DEPTH: Final[int] = 64


class DepartmentNode(BaseModel):
    """单个部门节点基础信息（新建、编辑、移动接口响应模型）。"""

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")
    sort_order: int = Field(description="同级排序号（越小越靠前）")
    dingtalk_dept_id: str | None = Field(description="钉钉部门 ID（预留外部唯一标识，未绑定时为 null）")
    employee_count: int = Field(ge=0, description="以该部门为主部门的正式成员员工数量")
    version: int = Field(ge=1, description="乐观锁版本号")


class DepartmentTreeNode(DepartmentNode):
    """递归部门树节点（同级按 sort_order、name、department_id 升序排列）。"""

    children: list[DepartmentTreeNode] = Field(
        default_factory=list,
        description="直接下级部门列表（按同级排序规则升序排列）",
    )


class DepartmentTreeResponse(BaseModel):
    """查询本租户完整部门树响应模型。"""

    root: DepartmentTreeNode = Field(description="租户根部门节点（包含完整递归下级部门树）")


class CreateDepartmentRequest(BaseModel):
    """新增子部门请求体。"""

    model_config = ConfigDict(extra="forbid")

    parent_id: UUID = Field(description="上级部门编号（须存在且调用方在该上级部门域具备新增权限）")
    name: str = Field(description="部门名称（去除首尾空白后 1–64 个字符，同一上级部门下唯一）")
    sort_order: StrictInt | None = Field(
        default=None,
        ge=SORT_ORDER_MIN,
        le=SORT_ORDER_MAX,
        description="同级排序号（不传时默认排在当前同级最后）",
    )
    dingtalk_dept_id: str | None = Field(
        default=None,
        description="钉钉部门 ID（预留外部唯一标识，选填）",
    )


class UpdateDepartmentRequest(BaseModel):
    """编辑部门名称、同级排序与钉钉部门 ID 请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="部门名称（去除首尾空白后 1–64 个字符，同一上级部门下唯一）")
    sort_order: StrictInt = Field(
        ge=SORT_ORDER_MIN,
        le=SORT_ORDER_MAX,
        description="同级排序号",
    )
    dingtalk_dept_id: str | None = Field(
        description="钉钉部门 ID（预留外部唯一标识，传 null 表示清空）",
    )
    version: StrictInt = Field(
        ge=1,
        description="当前部门版本号（乐观锁，不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )


class MoveDepartmentRequest(BaseModel):
    """移动部门至新上级部门请求体。"""

    model_config = ConfigDict(extra="forbid")

    new_parent_id: UUID = Field(
        description="新上级部门编号（不得为自身或下级部门，且调用方在目标部门域与新上级域均须具备编辑权限）"
    )
    version: StrictInt = Field(
        ge=1,
        description="当前部门版本号（乐观锁，不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )


class DepartmentReferences(BaseModel):
    """部门被引用计数明细（用于删除前校验及 OBJECT_IN_USE.detail.references）。"""

    child_departments: int = Field(ge=0, description="直接下级部门数量")
    primary_employees: int = Field(ge=0, description="以此部门为主部门的员工数量")
    part_time_employees: int = Field(ge=0, description="以此部门为兼职部门的员工数量")
    role_assignments: int = Field(ge=0, description="在此部门域上的角色分配数量")
    deny_rules: int = Field(ge=0, description="在此部门域上的成员拒绝规则数量")
    role_scope_departments: int = Field(ge=0, description="将此部门列入自定义数据范围的角色关联数量")

    @property
    def total(self) -> int:
        return (
            self.child_departments
            + self.primary_employees
            + self.part_time_employees
            + self.role_assignments
            + self.deny_rules
            + self.role_scope_departments
        )


class FilterDepartmentNode(BaseModel):
    """供用户管理筛选下拉使用的可选部门森林节点（自动补齐不可选祖先路径）。"""

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")
    selectable: bool = Field(description="当前主体是否可选择该部门进行筛选")
    children: list[FilterDepartmentNode] = Field(
        default_factory=list,
        description="下级部门节点列表（按同级排序规则升序排列）",
    )


DepartmentTreeNode.model_rebuild()
FilterDepartmentNode.model_rebuild()

__all__ = [
    "MAX_DEPARTMENT_TREE_DEPTH",
    "SORT_ORDER_MAX",
    "SORT_ORDER_MIN",
    "CreateDepartmentRequest",
    "DepartmentNode",
    "DepartmentReferences",
    "DepartmentTreeNode",
    "DepartmentTreeResponse",
    "FilterDepartmentNode",
    "MoveDepartmentRequest",
    "UpdateDepartmentRequest",
]
