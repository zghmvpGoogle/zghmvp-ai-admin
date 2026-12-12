"""用户域 AI 只读工具与页面 AI 规格（employee_search / employee_get / users.employees / users.employee，#121 / #124）。

安全不变量：
- 仅注册只读工具与页面 AI 规格，严禁暴露任何员工写入/调岗/启停工具；
- 全部查询经 users.service 同一受限读函数执行（逐域数据范围 + 字段策略 + 委托封顶）；
- 工具出参白名单与 record_summary 白名单绝不含手机号、邮箱、用户名、身份证号。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text

from app.ai.agent import AiRunDeps
from app.ai.tools.registry import (
    ListFilterContextBundle,
    RecordSummaryContextBundle,
    ToolRisk,
    ai_list_filter,
    ai_record_summary,
    ai_tool,
)
from app.auth.permissions import USER_EMPLOYEE_READ
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.modules.org.schemas import FilterDepartmentNode
from app.modules.users import service as users_service
from app.modules.users.schemas import (
    EmployeeDetail,
    EmployeeListItem,
    EmployeeSortField,
    ListEmployeesQuery,
    TenantMembershipStatus,
)
from app.tenancy import open_tenant_session

# ---------------------------------------------------------------------------
# 助手只读工具出参严格白名单模型（绝不含 phone / email / username / id_card）
# ---------------------------------------------------------------------------


class AiEmployeeDepartment(BaseModel):
    """AI 工具出参部门摘要。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class AiEmployeeRole(BaseModel):
    """AI 工具出参角色摘要。"""

    model_config = ConfigDict(extra="forbid")

    role_id: UUID = Field(description="角色编号")
    name: str = Field(description="角色名称")


class AiEmployeeRecord(BaseModel):
    """AI 助手员工信息出参白名单模型（显式剔除手机号、邮箱、登录账号）。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID = Field(description="员工编号")
    employee_no: str = Field(description="工号")
    display_name: str = Field(description="姓名")
    primary_department: AiEmployeeDepartment = Field(description="主部门")
    position: str | None = Field(default=None, description="岗位")
    roles: list[AiEmployeeRole] = Field(default_factory=list, description="已分配角色列表")
    member_status: TenantMembershipStatus = Field(description="本租户成员状态：active 或 disabled")
    last_login_at: datetime | None = Field(default=None, description="最后登录时间")


class EmployeeSearchParams(BaseModel):
    """employee_search 工具入参（与 listEmployees 筛选条件同构，page_size <= 20）。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="搜索关键字（2–64 字，按工号、姓名、用户名或邮箱模糊搜索，不搜手机号）",
    )
    department_id: UUID | None = Field(default=None, description="按主部门编号筛选（自动与可读范围求交集）")
    include_descendants: bool = Field(default=True, description="按部门筛选时是否包含下级子部门")
    member_status: TenantMembershipStatus | None = Field(
        default=None,
        description="按成员状态筛选：active（正常）或 disabled（已停用）",
    )
    role_id: UUID | None = Field(default=None, description="按已分配角色编号筛选")
    page_size: int = Field(default=10, ge=1, le=20, description="返回记录数上限（1–20）")


class EmployeeSearchOutput(BaseModel):
    """employee_search 工具出参白名单模型。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AiEmployeeRecord] = Field(description="符合条件且在当前用户可读范围内的员工列表")
    total: int = Field(ge=0, description="符合条件的总员工数")


class EmployeeGetParams(BaseModel):
    """employee_get 工具入参。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID = Field(description="要查看详情的员工编号")


def _project_ai_employee_record(item: EmployeeListItem | EmployeeDetail) -> AiEmployeeRecord:
    return AiEmployeeRecord(
        employee_id=item.employee_id,
        employee_no=item.employee_no,
        display_name=item.display_name,
        primary_department=AiEmployeeDepartment(
            department_id=item.primary_department.department_id,
            name=item.primary_department.name,
        ),
        position=item.position,
        roles=[AiEmployeeRole(role_id=r.role_id, name=r.name) for r in item.roles],
        member_status=item.member_status,
        last_login_at=item.last_login_at,
    )


@ai_tool(
    name="employee_search",
    title="查询员工列表",
    description="按关键字、部门、角色或状态检索当前用户有权限查看的员工（自动遵循数据范围与字段脱敏，不含手机号与邮箱）。",
    params=EmployeeSearchParams,
    output=EmployeeSearchOutput,
    permission=USER_EMPLOYEE_READ,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def employee_search_tool(deps: AiRunDeps, params: EmployeeSearchParams) -> EmployeeSearchOutput:
    query = ListEmployeesQuery(
        page=1,
        page_size=params.page_size,
        keyword=params.keyword,
        department_id=params.department_id,
        include_descendants=params.include_descendants,
        member_status=params.member_status,
        role_id=params.role_id,
    )
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            res = await users_service.list_employees(
                deps.tenant_context,
                t_sess,
                p_sess,
                query,
                clock=deps.clock,
            )
    return EmployeeSearchOutput(
        items=[_project_ai_employee_record(item) for item in res.items],
        total=res.total,
    )


@ai_tool(
    name="employee_get",
    title="查看员工详情",
    description="按员工编号查看当前用户有权限查看的单名员工资料（不含手机号与邮箱；越域或不存在统一返回无权限或不存在）。",
    params=EmployeeGetParams,
    output=AiEmployeeRecord,
    permission=USER_EMPLOYEE_READ,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def employee_get_tool(deps: AiRunDeps, params: EmployeeGetParams) -> AiEmployeeRecord:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            detail = await users_service.get_employee(
                deps.tenant_context,
                t_sess,
                p_sess,
                params.employee_id,
                clock=deps.clock,
            )
    return _project_ai_employee_record(detail)


# ---------------------------------------------------------------------------
# <AiFilter> 规格：users.employees（场景 list_filter）
# ---------------------------------------------------------------------------


class EmployeeFilterProposal(BaseModel):
    """模型产出的员工列表筛选建议（须经服务端可见部门/角色与 ListEmployeesQuery 再校验）。"""

    keyword: str | None = Field(default=None, description="搜索关键字（2–64 字，仅用于姓名/工号/用户名/邮箱）")
    department_id: str | None = Field(
        default=None, description="选中的可见部门编号（UUID 字符串，必须来自可选部门清单）"
    )
    include_descendants: bool | None = Field(default=None, description="按部门筛选时是否包含下级子部门")
    member_status: TenantMembershipStatus | None = Field(default=None, description="成员状态：active 或 disabled")
    role_id: str | None = Field(default=None, description="选中的角色编号（UUID 字符串，必须来自可选角色清单）")
    sort: EmployeeSortField | None = Field(default=None, description="排序字段")
    explanation: str = Field(default="已根据您的意图生成筛选建议", description="面向用户的中文条件说明")
    unresolved: list[str] = Field(default_factory=list, description="未能匹配或超出当前系统筛选项的意图片段")


def _flatten_selectable_departments(nodes: Sequence[FilterDepartmentNode]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []

    def _walk(children: Sequence[FilterDepartmentNode]) -> None:
        for node in children:
            if node.selectable:
                items.append({"department_id": str(node.department_id), "name": node.name})
            if node.children:
                _walk(node.children)

    _walk(nodes)
    return items


@ai_list_filter(
    "users.employees",
    permission=USER_EMPLOYEE_READ,
    title="员工列表自然语言筛选",
    description="将中文筛选意图转换为员工列表结构化筛选条件，并校验部门可见范围与角色有效性。",
)
async def prepare_users_list_filter(
    deps: AiRunDeps,
    query_text: str,
    current_filter: Mapping[str, Any],
) -> ListFilterContextBundle:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
        t_sess.begin(),
    ):
        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        options = await users_service.list_employee_filter_options(deps.tenant_context, t_sess)

    visible_departments = _flatten_selectable_departments(options.departments)
    selectable_dept_ids = {item["department_id"] for item in visible_departments}
    visible_roles = [{"role_id": str(r.role_id), "name": r.name} for r in options.roles]
    valid_role_ids = {item["role_id"] for item in visible_roles}

    filter_schema = [
        {
            "field": "keyword",
            "label": "关键字",
            "type": "string",
            "description": "2-64 字符，匹配姓名/工号/用户名/邮箱",
        },
        {"field": "department_id", "label": "主部门", "type": "uuid", "description": "必须取自 visible_departments"},
        {"field": "include_descendants", "label": "含下级部门", "type": "boolean", "description": "默认 true"},
        {
            "field": "member_status",
            "label": "成员状态",
            "type": "enum",
            "enum_values": ["active", "disabled"],
            "description": "active=正常在职，disabled=已停用",
        },
        {"field": "role_id", "label": "角色", "type": "uuid", "description": "必须取自 roles"},
        {
            "field": "sort",
            "label": "排序",
            "type": "enum",
            "enum_values": [item.value for item in EmployeeSortField],
            "description": "按工号、姓名或创建时间升降序",
        },
    ]
    # ADR 0017 仅允许本次主动输入的文字，历史搜索词可能包含姓名或工号。
    safe_current = {
        k: v
        for k, v in current_filter.items()
        if k in {"department_id", "include_descendants", "member_status", "role_id", "sort"}
    }
    egress_payload: dict[str, Any] = {
        "page_key": "users.employees",
        "query": query_text,
        "filter_schema": filter_schema,
        "visible_departments": visible_departments,
        "roles": visible_roles,
        "current_filter": safe_current,
    }

    def _validate(raw_output: BaseModel) -> tuple[dict[str, Any], str, list[str]]:
        assert isinstance(raw_output, EmployeeFilterProposal)
        unresolved = [item.strip() for item in raw_output.unresolved if isinstance(item, str) and item.strip()]
        candidate: dict[str, Any] = {}

        if raw_output.keyword is not None:
            kw = raw_output.keyword.strip()
            if 2 <= len(kw) <= 64:
                candidate["keyword"] = kw
            elif kw:
                unresolved.append(f"关键字「{kw}」长度须在 2–64 个字符之间，已忽略")

        if raw_output.department_id is not None and raw_output.department_id.strip():
            dep_str = raw_output.department_id.strip()
            if dep_str in selectable_dept_ids:
                candidate["department_id"] = UUID(dep_str)
            else:
                unresolved.append("请求的部门不在当前可查看范围内或不存在，已忽略部门条件")

        if raw_output.include_descendants is not None:
            candidate["include_descendants"] = bool(raw_output.include_descendants)

        if raw_output.member_status is not None:
            candidate["member_status"] = raw_output.member_status

        if raw_output.role_id is not None and raw_output.role_id.strip():
            role_str = raw_output.role_id.strip()
            if role_str in valid_role_ids:
                candidate["role_id"] = UUID(role_str)
            else:
                unresolved.append("请求的角色不存在，已忽略角色条件")

        if raw_output.sort is not None:
            candidate["sort"] = raw_output.sort

        # 用 listEmployees 的正式查询模型再校验一遍，确保完全同构
        validated_query = ListEmployeesQuery.model_validate(candidate)
        final_filter: dict[str, Any] = {}
        for field_name in ("keyword", "department_id", "include_descendants", "member_status", "role_id", "sort"):
            if field_name in candidate:
                val = getattr(validated_query, field_name)
                if isinstance(val, UUID):
                    final_filter[field_name] = str(val)
                elif isinstance(val, (TenantMembershipStatus, EmployeeSortField)):
                    final_filter[field_name] = val.value
                else:
                    final_filter[field_name] = val

        explanation = raw_output.explanation.strip() or "已生成员工列表筛选建议，请核对后点击查询。"
        return final_filter, explanation, unresolved

    return ListFilterContextBundle(
        egress_payload=egress_payload,
        output_model=EmployeeFilterProposal,
        validate_proposal=_validate,
    )


# ---------------------------------------------------------------------------
# <AiSummary> 规格：users.employees & users.employee（场景 record_summary）
# ---------------------------------------------------------------------------


def _project_summary_record(item: EmployeeListItem | EmployeeDetail) -> dict[str, Any]:
    """严格按 ADR 0014 §7.2 record_summary 白名单投影：绝不含姓名、工号、账号、邮箱、手机号。"""
    return {
        "primary_department": item.primary_department.name,
        "position": item.position,
        "roles": [r.name for r in item.roles],
        "member_status": item.member_status.value,
        "last_login_at": item.last_login_at.isoformat() if item.last_login_at is not None else None,
    }


@ai_record_summary(
    "users.employees",
    permission=USER_EMPLOYEE_READ,
    title="员工列表受限摘要",
    description="按当前用户身份重取筛选后的可见员工列表，剔除姓名、工号、邮箱与手机号后生成统计摘要。",
)
async def prepare_users_list_summary(
    deps: AiRunDeps,
    list_query: Mapping[str, Any] | None,
    record_id: object,
) -> RecordSummaryContextBundle:
    if record_id is not None or list_query is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "users.employees 摘要必须提供 list_query 参数",
            detail={
                "fields": [{"loc": ["body", "target"], "code": "invalid_target", "message": "必须提供 list_query"}]
            },
        )
    raw_q = dict(list_query)
    raw_page_size = raw_q.get("page_size", 50)
    if isinstance(raw_page_size, int) and not isinstance(raw_page_size, bool):
        raw_q["page_size"] = min(max(1, raw_page_size), 100)
    try:
        query = ListEmployeesQuery.model_validate(raw_q)
    except ValidationError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"列表查询参数无效：{exc}") from None

    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            res = await users_service.list_employees(
                deps.tenant_context,
                t_sess,
                p_sess,
                query,
                clock=deps.clock,
            )

    dept_counter: Counter[str] = Counter()
    status_counter: Counter[str] = Counter()
    role_counter: Counter[str] = Counter()
    records: list[dict[str, Any]] = []
    for item in res.items:
        dept_counter[item.primary_department.name] += 1
        status_counter[item.member_status.value] += 1
        for r in item.roles:
            role_counter[r.name] += 1
        records.append(_project_summary_record(item))

    egress_payload: dict[str, Any] = {
        "page_key": "users.employees",
        "record_count": len(records),
        "records": records,
        "stats": {
            "total": res.total,
            "by_department": [{"department_name": k, "count": v} for k, v in sorted(dept_counter.items())],
            "by_status": [{"status": k, "count": v} for k, v in sorted(status_counter.items())],
            "by_role": [{"role_names": k, "count": v} for k, v in sorted(role_counter.items())],
        },
    }
    return RecordSummaryContextBundle(egress_payload=egress_payload, record_count=len(records))


@ai_record_summary(
    "users.employee",
    permission=USER_EMPLOYEE_READ,
    title="单条员工受限摘要",
    description="按当前用户身份重取单条可见员工详情，剔除姓名、工号、邮箱与手机号后生成岗位与角色摘要。",
)
async def prepare_single_user_summary(
    deps: AiRunDeps,
    list_query: Mapping[str, Any] | None,
    record_id: object,
) -> RecordSummaryContextBundle:
    if list_query is not None or not isinstance(record_id, UUID):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "users.employee 摘要必须提供有效的 record_id",
            detail={"fields": [{"loc": ["body", "target"], "code": "invalid_target", "message": "必须提供 record_id"}]},
        )
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        if p_sess.in_transaction():
            await p_sess.rollback()
        async with t_sess.begin():
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            detail = await users_service.get_employee(
                deps.tenant_context,
                t_sess,
                p_sess,
                record_id,
                clock=deps.clock,
            )

    egress_payload: dict[str, Any] = {
        "page_key": "users.employee",
        "record_count": 1,
        "records": [_project_summary_record(detail)],
        "stats": {
            "total": 1,
            "by_department": [{"department_name": detail.primary_department.name, "count": 1}],
            "by_status": [{"status": detail.member_status.value, "count": 1}],
            "by_role": [{"role_names": r.name, "count": 1} for r in detail.roles],
        },
    }
    return RecordSummaryContextBundle(egress_payload=egress_payload, record_count=1)
