"""租户审计写入底座测试（INV-9）：白名单、严格标量类型校验、禁止敏感数据外泄与整表扫描断言。"""

import asyncio
import json
import math
import re
from collections.abc import ItemsView, Iterator, Mapping
from types import MappingProxyType
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.auth.tenant_audit as auth_tenant_audit
from app.auth.tenant_audit import (
    TENANT_AUDIT_DETAIL_WHITELIST,
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditCategory,
    TenantAuditDetailScalar,
    TenantAuditDetailValidationError,
    TenantAuditOutcome,
    _TenantAuditActionPolicy,
    write_tenant_audit,
)
from app.core.request_id import reset_request_id, set_request_id
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import temporary_platform_database, temporary_tenant_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_PHONE_PATTERN = re.compile(r"\b13[89]\d{8}\b")
_BEARER_OR_JWT_PATTERN = re.compile(r"\bBearer\s+\S+|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_ROOTED_PATH_PATTERN = re.compile(r"(?:^|[\s\"'])/(?:Users|tmp|var|etc|app|opt|srv|home)/")


class _DeceptiveTenantDetailMapping(Mapping[str, TenantAuditDetailScalar]):
    """__iter__ 仅暴露合法键，但 items() 夹带敏感键，验证单次遍历防绕过。"""

    def __init__(
        self,
        safe_items: dict[str, TenantAuditDetailScalar],
        hidden_items: dict[str, TenantAuditDetailScalar],
    ) -> None:
        self._safe = safe_items
        self._hidden = hidden_items

    def __getitem__(self, key: str) -> TenantAuditDetailScalar:
        return self._safe[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._safe)

    def __len__(self) -> int:
        return len(self._safe)

    def items(self) -> ItemsView[str, TenantAuditDetailScalar]:
        return ItemsView({**self._safe, **self._hidden})


def test_inv9_write_tenant_audit_strict_whitelist_scalar_types_actor_and_outcome_rules(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-9：验证未知键、bool 冒充 int、非标量、NaN/Inf、执行者不匹配、类别冲突与拒绝原因规则均 Fail-Fast。"""
    with temporary_tenant_database(platform_admin_url) as (_t_db, t_url):

        async def _scenario() -> None:
            engine = create_async_engine(t_url)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with factory() as session:
                    req_token = set_request_id("req-audit-inv9")
                    try:
                        ev = await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            category=TenantAuditCategory.AUTHORIZATION,
                            detail={
                                "added_count": 14,
                                "restored_count": 0,
                                "deprecated_count": 0,
                                "metadata_updated_count": 0,
                                "tenant_admin_created": True,
                                "tenant_admin_permission_added_count": 14,
                                "policy_version": 1,
                            },
                        )
                    finally:
                        reset_request_id(req_token)
                    assert ev.id is not None
                    assert ev.category == TenantAuditCategory.AUTHORIZATION.value
                    assert ev.request_id == "req-audit-inv9"
                    assert (
                        set(ev.detail.keys())
                        <= TENANT_AUDIT_DETAIL_WHITELIST[TenantAuditAction.PERMISSION_CATALOG_SYNCED]
                    )

                    # 验证 write_tenant_audit 不自行 commit：回滚后数据库零残留
                    await session.rollback()
                    persisted = list((await session.execute(select(TenantAuditEvent))).scalars().all())
                    assert persisted == []

                    # 1) 非枚举入参 -> TypeError
                    with pytest.raises(TypeError):
                        await write_tenant_audit(
                            session,
                            action=cast(Any, "auth.permission_catalog_synced"),
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                        )

                    # 2) category 与动作固定类别冲突 -> ValueError
                    with pytest.raises(ValueError, match="类别固定为"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            category=TenantAuditCategory.OPERATION,
                        )

                    # 3) 执行者类型不匹配或 SYSTEM 携带账号/员工 ID -> ValueError
                    with pytest.raises(ValueError, match="仅允许执行者类型"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            actor_account_id=uuid4(),
                            actor_employee_id=uuid4(),
                        )

                    with pytest.raises(ValueError, match="禁止填写"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            actor_account_id=uuid4(),
                        )

                    # 4) DENIED 缺少或空白 denied_reason，以及 ALLOWED 多传 denied_reason -> ValueError
                    with pytest.raises(ValueError, match="denied_reason"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.DENIED,
                            target_type="permission_catalog",
                            denied_reason="   ",
                        )

                    with pytest.raises(ValueError, match="不得填写 denied_reason"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            denied_reason="PERMITTED_BUT_REASON_GIVEN",
                        )

                    # 5) 未知字段键（如 phone / token / file_path）-> TenantAuditDetailValidationError
                    for forbidden_key, bad_val in (
                        ("phone", "13800138001"),
                        ("token", "Bearer secret.jwt.token"),
                        ("file_path", "/var/data/exports/users.xlsx"),
                    ):
                        with pytest.raises(TenantAuditDetailValidationError, match="白名单外明细字段"):
                            await write_tenant_audit(
                                session,
                                action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                                actor_type=TenantAuditActorType.SYSTEM,
                                outcome=TenantAuditOutcome.ALLOWED,
                                target_type="permission_catalog",
                                detail={forbidden_key: bad_val},
                            )

                    # 5b) 欺骗性 Mapping（__iter__ 与 items() 不一致）-> 单次遍历必须拦截夹带键
                    deceptive = _DeceptiveTenantDetailMapping(
                        {"added_count": 1},
                        {"phone": "13800138001"},
                    )
                    with pytest.raises(TenantAuditDetailValidationError, match="phone"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.SYSTEM,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="permission_catalog",
                            detail=deceptive,
                        )

                    # 6) 逐字段严格标量类型校验：bool 不得冒充 int，int 不得冒充 bool，字符串/列表/字典/NaN/Inf 均拒绝
                    invalid_details: list[dict[str, object]] = [
                        {"added_count": True},
                        {"added_count": False},
                        {"added_count": "13800138001"},
                        {"added_count": 1.5},
                        {"added_count": None},
                        {"added_count": [1]},
                        {"added_count": {"nested": 1}},
                        {"added_count": math.nan},
                        {"added_count": math.inf},
                        {"tenant_admin_created": 1},
                        {"tenant_admin_created": "true"},
                    ]
                    for bad_detail in invalid_details:
                        with pytest.raises(TenantAuditDetailValidationError):
                            await write_tenant_audit(
                                session,
                                action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                                actor_type=TenantAuditActorType.SYSTEM,
                                outcome=TenantAuditOutcome.ALLOWED,
                                target_type="permission_catalog",
                                detail=cast(Any, bad_detail),
                            )

                    # 7) 构造允许 ACCOUNT + float 的受控策略，验证 ACCOUNT 缺 actor_employee_id 与 float NaN/Inf 拦截
                    dept = Department(id=uuid4(), parent_id=None, name="根部门")
                    session.add(dept)
                    await session.flush()
                    emp = Employee(
                        id=uuid4(),
                        account_id=uuid4(),
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no="A01",
                        primary_department_id=dept.id,
                        display_name="审计测试员",
                    )
                    session.add(emp)
                    await session.flush()

                    patched_policies = MappingProxyType(
                        {
                            TenantAuditAction.PERMISSION_CATALOG_SYNCED: _TenantAuditActionPolicy(
                                category=TenantAuditCategory.AUTHORIZATION,
                                allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
                                detail_field_types=MappingProxyType({"elapsed_ms": float}),
                            )
                        }
                    )
                    with monkeypatch.context() as mp:
                        mp.setattr(auth_tenant_audit, "_TENANT_AUDIT_POLICIES", patched_policies)
                        with pytest.raises(ValueError, match="actor_employee_id"):
                            await write_tenant_audit(
                                session,
                                action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                                actor_type=TenantAuditActorType.ACCOUNT,
                                outcome=TenantAuditOutcome.ALLOWED,
                                target_type="role",
                                actor_account_id=emp.account_id,
                                actor_employee_id=None,
                            )
                        for non_finite in (math.nan, math.inf, -math.inf):
                            with pytest.raises(TenantAuditDetailValidationError, match="NaN 或无穷大"):
                                await write_tenant_audit(
                                    session,
                                    action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                                    actor_type=TenantAuditActorType.ACCOUNT,
                                    outcome=TenantAuditOutcome.ALLOWED,
                                    target_type="role",
                                    actor_account_id=emp.account_id,
                                    actor_employee_id=emp.id,
                                    detail={"elapsed_ms": non_finite},
                                )

                    # 8) 显式可空标量元组：允许声明的标量与 None，仍拒绝 bool 冒充 int
                    tuple_policies = MappingProxyType(
                        {
                            TenantAuditAction.PERMISSION_CATALOG_SYNCED: _TenantAuditActionPolicy(
                                category=TenantAuditCategory.OPERATION,
                                allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
                                detail_field_types=MappingProxyType(
                                    {
                                        "position_from": (str, type(None)),
                                        "position_to": (str, type(None)),
                                        "nullable_count": (int, type(None)),
                                    }
                                ),
                            )
                        }
                    )
                    with monkeypatch.context() as mp:
                        mp.setattr(auth_tenant_audit, "_TENANT_AUDIT_POLICIES", tuple_policies)
                        ev_tuple = await write_tenant_audit(
                            session,
                            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="employee",
                            actor_account_id=emp.account_id,
                            actor_employee_id=emp.id,
                            detail={"position_from": None, "position_to": "区域主管", "nullable_count": 0},
                        )
                        assert ev_tuple.detail == {
                            "position_from": None,
                            "position_to": "区域主管",
                            "nullable_count": 0,
                        }
                        for bad_tuple_detail in (
                            {"position_from": 123},
                            {"position_to": False},
                            {"nullable_count": True},
                            {"nullable_count": False},
                            {"nullable_count": "0"},
                        ):
                            with pytest.raises(TenantAuditDetailValidationError):
                                await write_tenant_audit(
                                    session,
                                    action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
                                    actor_type=TenantAuditActorType.ACCOUNT,
                                    outcome=TenantAuditOutcome.ALLOWED,
                                    target_type="employee",
                                    actor_account_id=emp.account_id,
                                    actor_employee_id=emp.id,
                                    detail=cast(Any, bad_tuple_detail),
                                )

                    # 9) 验证真实注册的 employee.updated 可空 position_from/position_to 及敏感字段拒绝
                    ev_emp_upd = await write_tenant_audit(
                        session,
                        action=TenantAuditAction.EMPLOYEE_UPDATED,
                        actor_type=TenantAuditActorType.ACCOUNT,
                        outcome=TenantAuditOutcome.ALLOWED,
                        target_type="employee",
                        target_id=emp.id,
                        actor_account_id=emp.account_id,
                        actor_employee_id=emp.id,
                        detail={
                            "employee_no_from": "A01",
                            "employee_no_to": "A02",
                            "display_name_from": "审计测试员",
                            "display_name_to": "审计测试员改",
                            "position_from": None,
                            "position_to": "高级主管",
                            "part_time_departments_changed": False,
                            "phone_changed": True,
                        },
                    )
                    assert ev_emp_upd.detail["position_from"] is None
                    assert ev_emp_upd.detail["position_to"] == "高级主管"
                    with pytest.raises(TenantAuditDetailValidationError, match="phone"):
                        await write_tenant_audit(
                            session,
                            action=TenantAuditAction.EMPLOYEE_UPDATED,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="employee",
                            target_id=emp.id,
                            actor_account_id=emp.account_id,
                            actor_employee_id=emp.id,
                            detail={"phone": "13800138001"},
                        )
                    await session.rollback()
            finally:
                await engine.dispose()

        asyncio.run(_scenario())


def test_inv9_golden_sample_tenant_audit_full_table_scan_has_no_sensitive_leaks(
    platform_admin_url: str,
) -> None:
    """INV-9：黄金样表开通与目录同步后，全表扫描双租户 tenant_audit_events 不含手机号、口令、令牌与根路径。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            pool = TenantEnginePool()
            sample = await build_golden_sample(p_url, engine_pool=pool)
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                total_events = 0
                for tenant in sample.tenants.values():
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        rows = list((await t_sess.execute(select(TenantAuditEvent))).scalars().all())
                        assert len(rows) >= 1
                        total_events += len(rows)
                        for row in rows:
                            action_enum = TenantAuditAction(row.action)
                            assert set(row.detail.keys()) <= TENANT_AUDIT_DETAIL_WHITELIST[action_enum]
                            serialized = json.dumps(
                                {
                                    "category": row.category,
                                    "actor_type": row.actor_type,
                                    "actor_account_id": str(row.actor_account_id) if row.actor_account_id else None,
                                    "actor_employee_id": str(row.actor_employee_id) if row.actor_employee_id else None,
                                    "action": row.action,
                                    "target_type": row.target_type,
                                    "target_id": row.target_id,
                                    "outcome": row.outcome,
                                    "denied_reason": row.denied_reason,
                                    "request_id": row.request_id,
                                    "detail": row.detail,
                                },
                                ensure_ascii=False,
                            )
                            assert not _PHONE_PATTERN.search(serialized), f"审计泄露手机号：{serialized}"
                            assert GOLDEN_ACCOUNT_PASSWORD not in serialized, f"审计泄露密码：{serialized}"
                            assert not _BEARER_OR_JWT_PATTERN.search(serialized), f"审计泄露令牌：{serialized}"
                            assert not _ROOTED_PATH_PATTERN.search(serialized), f"审计泄露文件路径：{serialized}"
                assert total_events >= 2
            finally:
                await cleanup_golden_sample(sample, engine_pool=pool)
                await engine.dispose()

        asyncio.run(_scenario())
