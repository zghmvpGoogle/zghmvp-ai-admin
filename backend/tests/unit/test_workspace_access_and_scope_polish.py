"""工作区准入统一、审批全租户短路、公告收件成员过滤与租户到期锁后时钟校验单测。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ClauseElement

from app.auth.authorization import TenantContext, TenantGrants
from app.auth.guard import AuthenticatedSession
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DepartmentClosure,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
)
from app.auth.permissions import APPROVAL_REQUEST_READ
from app.auth.workspace_access import resolve_tenant_member_employee_id
from app.core.errors import AppError, ErrorCode
from app.db.platform.auth_sessions import SessionType
from app.db.platform.tenants import TenantLifecycleStatus, TenantMembershipStatus
from app.modules.announcements import recipient_service
from app.modules.approvals import service as approvals_service
from app.modules.grants import service as grants_service
from app.modules.tenants import service as tenants_service
from app.modules.tenants.schemas import UpdateTenantExpiryRequest
from app.tenancy.status import TenantUnavailableReason


class _ScalarResult:
    def __init__(self, values: list[object]) -> None:
        self._values = values

    def scalar_one_or_none(self) -> object:
        return self._values[0] if self._values else None

    def one_or_none(self) -> object:
        return self._values[0] if self._values else None

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> list[object]:
        return list(self._values)


class _RecordingSession:
    def __init__(self, responses: list[list[object]]) -> None:
        self._responses = list(responses)
        self.executed: list[ClauseElement] = []
        self.rolled_back = False

    async def execute(self, stmt: ClauseElement) -> _ScalarResult:
        self.executed.append(stmt)
        values = self._responses.pop(0) if self._responses else []
        return _ScalarResult(values)

    async def rollback(self) -> None:
        self.rolled_back = True


def _compile_pg(expr: ClauseElement) -> str:
    return str(expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _make_auth_session(
    *, tenant_id: UUID | None, session_type: SessionType = SessionType.TENANT
) -> AuthenticatedSession:
    return AuthenticatedSession(
        session_id=uuid4(),
        account_id=uuid4(),
        session_type=session_type,
        tenant_id=tenant_id,
        session_version=1,
        username="tester",
        display_name="测试员",
        email="tester@example.com",
        password_change_required=False,
        support_grant_id=None,
    )


def _make_tenant_context(
    *,
    all_departments: list[UUID],
    role_department: UUID,
    data_scope_type: DataScopeType,
) -> TenantContext:
    emp_id = uuid4()
    role_id = uuid4()
    plan_perms = frozenset({APPROVAL_REQUEST_READ})
    closure = DepartmentClosure.from_pairs(all_departments, [(d, d) for d in all_departments])
    raw = evaluate_effective_grants(
        AuthorizationInput(
            employee_id=emp_id,
            departments=closure,
            roles=(
                RoleDefinition(
                    role_id=role_id,
                    code="approval_reader",
                    permission_codes=plan_perms,
                    data_scope_type=data_scope_type,
                ),
            ),
            assignments=(RoleAssignment(employee_id=emp_id, role_id=role_id, department_id=role_department),),
            deny_rules=(),
            plan_permissions=plan_perms,
        )
    )
    return TenantContext(
        tenant_id=uuid4(),
        tenant_code="acme",
        tenant_name="示例租户",
        account_id=uuid4(),
        employee_id=emp_id,
        session_id=uuid4(),
        session_version=1,
        plan_permissions=plan_perms,
        request_id="req-test",
        grants=TenantGrants(raw=raw, plan_permissions=plan_perms, policy_version=1),
    )


def test_resolve_my_delegation_actor_matches_unified_workspace_access_errors() -> None:
    async def _run() -> None:
        tenant_id = uuid4()
        now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
        auth_session = _make_auth_session(tenant_id=tenant_id)
        tenant = SimpleNamespace(
            id=tenant_id,
            code="acme",
            name="示例租户",
            plan_id=uuid4(),
            lifecycle_status=TenantLifecycleStatus.READY,
            schema_revision="head",
            expires_at=None,
        )
        plan = SimpleNamespace(id=tenant.plan_id, permission_codes=["user:employee:read"])

        # 停用成员关系：必须返回 TENANT_UNAVAILABLE + membership_disabled（与租户工作区端点一致）
        disabled_membership = SimpleNamespace(status=TenantMembershipStatus.DISABLED)
        disabled_session = _RecordingSession([[(tenant, plan, disabled_membership)]])
        with pytest.raises(AppError) as exc_disabled:
            await grants_service._resolve_my_delegation_actor(
                auth_session,
                cast(AsyncSession, disabled_session),
                now=now,
            )
        assert exc_disabled.value.code is ErrorCode.TENANT_UNAVAILABLE
        assert exc_disabled.value.detail == {"reason": TenantUnavailableReason.MEMBERSHIP_DISABLED.value}

        # 非成员关系：必须返回 TENANT_UNAVAILABLE + not_member
        not_member_session = _RecordingSession([[(tenant, plan, None)]])
        with pytest.raises(AppError) as exc_not_member:
            await grants_service._resolve_my_delegation_actor(
                auth_session,
                cast(AsyncSession, not_member_session),
                now=now,
            )
        assert exc_not_member.value.code is ErrorCode.TENANT_UNAVAILABLE
        assert exc_not_member.value.detail == {"reason": TenantUnavailableReason.NOT_MEMBER.value}

        # 缺少员工资料：resolve_tenant_member_employee_id 必须返回 TENANT_UNAVAILABLE + profile_missing
        missing_profile_session = _RecordingSession([[]])
        with pytest.raises(AppError) as exc_profile:
            await resolve_tenant_member_employee_id(
                cast(AsyncSession, missing_profile_session),
                account_id=auth_session.account_id,
            )
        assert exc_profile.value.code is ErrorCode.TENANT_UNAVAILABLE
        assert exc_profile.value.detail == {"reason": TenantUnavailableReason.PROFILE_MISSING.value}

    asyncio.run(_run())


def test_visible_tenant_approvals_short_circuits_full_tenant_scope() -> None:
    async def _run() -> None:
        dept_a, dept_b = uuid4(), uuid4()
        full_ctx = _make_tenant_context(
            all_departments=[dept_a, dept_b],
            role_department=dept_a,
            data_scope_type=DataScopeType.ALL,
        )
        tenant_session = _RecordingSession([[dept_a, dept_b]])
        platform_session = _RecordingSession([])

        clause = await approvals_service._visible_tenant_approvals(
            full_ctx,
            cast(AsyncSession, tenant_session),
            cast(AsyncSession, platform_session),
        )

        # 全租户可见短路：只查租户部门列表，不执行跨库 platform_session 去重发起人与租户库 Employee 查询
        assert len(platform_session.executed) == 0
        assert len(tenant_session.executed) == 1
        sql_text = _compile_pg(clause)
        assert "high_risk_approvals.tenant_id" in sql_text
        assert "initiator_employee_id" not in sql_text

        # 非全租户范围：保留跨库按发起人主部门过滤
        partial_ctx = _make_tenant_context(
            all_departments=[dept_a, dept_b],
            role_department=dept_a,
            data_scope_type=DataScopeType.DEPARTMENT,
        )
        initiator_emp_id = uuid4()
        partial_tenant_session = _RecordingSession([[dept_a, dept_b], [initiator_emp_id]])
        partial_platform_session = _RecordingSession([[initiator_emp_id]])

        partial_clause = await approvals_service._visible_tenant_approvals(
            partial_ctx,
            cast(AsyncSession, partial_tenant_session),
            cast(AsyncSession, partial_platform_session),
        )
        assert len(partial_platform_session.executed) == 1
        assert len(partial_tenant_session.executed) == 2
        assert "initiator_employee_id" in _compile_pg(partial_clause)

    asyncio.run(_run())


def test_announcement_recipient_load_actor_filters_member_employee_type() -> None:
    async def _run() -> None:
        account_id = uuid4()
        emp_id = uuid4()
        session = _RecordingSession([[emp_id]])

        resolved = await recipient_service._load_actor_employee_id(cast(AsyncSession, session), account_id)
        assert resolved == emp_id
        assert len(session.executed) == 1
        stmt = session.executed[0]
        compiled = _compile_pg(stmt)
        assert "employees.employee_type = 'member'" in compiled

        empty_session = _RecordingSession([[]])
        with pytest.raises(AppError) as exc_info:
            await recipient_service._load_actor_employee_id(cast(AsyncSession, empty_session), account_id)
        assert exc_info.value.code is ErrorCode.TENANT_UNAVAILABLE
        assert exc_info.value.detail == {"reason": TenantUnavailableReason.PROFILE_MISSING.value}

    asyncio.run(_run())


def test_update_tenant_expiry_validates_against_post_lock_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
        t_after_lock = t0 + timedelta(minutes=5)
        requested_expiry = t0 + timedelta(minutes=2)
        tenant_id = uuid4()
        auth_session = _make_auth_session(tenant_id=None, session_type=SessionType.PLATFORM)
        tenant = SimpleNamespace(id=tenant_id, code="acme", plan_id=uuid4(), expires_at=None)
        session = _RecordingSession([])

        monkeypatch.setattr(
            tenants_service,
            "lock_and_verify_platform_actor",
            AsyncMock(return_value=(t0, {})),
        )
        monkeypatch.setattr(
            tenants_service,
            "_lock_tenant_for_update_or_none",
            AsyncMock(return_value=tenant),
        )

        with pytest.raises(AppError) as exc_info:
            await tenants_service.update_tenant_expiry(
                cast(AsyncSession, session),
                auth_session,
                tenant_id=tenant_id,
                payload=UpdateTenantExpiryRequest(expires_at=requested_expiry),
                clock=lambda: t_after_lock,
            )

        assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
        assert session.rolled_back is True

    asyncio.run(_run())
