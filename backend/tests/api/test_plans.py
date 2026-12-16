"""功能套餐后端接口与并发集成测试（真实 PostgreSQL 18 + 真实登录 / 改密 / 进入平台管理流程）。"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.auth.permissions as auth_permissions
from app.auth.permissions import (
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_READ,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
    PLATFORM_AUDIT_EXPORT,
    PLATFORM_AUDIT_READ,
    PLATFORM_PLAN_CREATE,
    PLATFORM_PLAN_READ,
    PLATFORM_PLAN_UPDATE,
    PLATFORM_PLAN_UPDATE_STATUS,
    PLATFORM_SETTING_READ,
    PLATFORM_SETTING_UPDATE,
    PLATFORM_TASK_READ,
    PLATFORM_TENANT_ABANDON,
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_READ,
    PLATFORM_TENANT_RETRY_PROVISIONING,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
    PermissionDescriptor,
    PermissionScope,
)
from app.core.errors import AppError, ErrorCode
from app.core.request_id import REQUEST_ID_HEADER
from app.core.settings import Settings
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.plans import (
    DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
    DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
    DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
    DEFAULT_MAX_ANALYSIS_PROJECTS,
    DEFAULT_MAX_ANALYSIS_SCHEDULES,
    DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_USERS,
    DEFAULT_STORAGE_QUOTA_GB,
    Plan,
    PlanStatus,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant
from app.main import app as main_app
from app.main import create_app
from app.modules.plans.schemas import CreatePlanRequest, PlanQuotasInput, UpdatePlanRequest
from app.modules.plans.service import create_plan as service_create_plan
from app.modules.plans.service import get_enabled_plan
from app.modules.plans.service import list_plan_permission_options as service_list_plan_permission_options
from app.modules.plans.service import update_plan as service_update_plan
from app.modules.plans.service import update_plan_status as service_update_plan_status
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin


def _run_db[T](db_url: str, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _create_admin(db_url: str, prefix: str) -> CreatedPlatformAdmin:
    suffix = uuid4().hex[:8]
    return _run_db(
        db_url,
        lambda session: create_platform_admin(
            session,
            username=f"{prefix}_{suffix}",
            display_name="套餐测试管理员",
            email=f"{prefix}_{suffix}@example.com",
            os_user="test_ops",
        ),
    )


def _login_and_enter_platform(client: TestClient, db_url: str, prefix: str) -> tuple[CreatedPlatformAdmin, str]:
    created = _create_admin(db_url, prefix)
    init_pw = created.initial_password.get_secret_value()
    new_pw = f"PlanStrong#{uuid4().hex[:6]}!"

    login_resp = client.post("/api/v1/session/login", json={"login": created.username, "password": init_pw})
    assert login_resp.status_code == 200
    token_1 = login_resp.json()["access_token"]

    pw_resp = client.post(
        "/api/v1/session/password",
        json={"current_password": init_pw, "new_password": new_pw, "new_password_confirm": new_pw},
        headers={"Authorization": f"Bearer {token_1}"},
    )
    assert pw_resp.status_code == 200
    token_2 = pw_resp.json()["access_token"]

    enter_resp = client.post("/api/v1/session/platform", headers={"Authorization": f"Bearer {token_2}"})
    assert enter_resp.status_code == 200
    return created, enter_resp.json()["access_token"]


def _unique_plan_code(prefix: str = "plan") -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


def _auth_headers(token: str, request_id: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if request_id is not None:
        headers[REQUEST_ID_HEADER] = request_id
    return headers


@pytest.fixture
def https_client(test_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as test_client:
        yield test_client


def test_platform_session_exposes_plans_menu_and_all_eight_platform_permissions(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """平台管理会话下 getCurrentSession.menus 包含“功能套餐”，permissions 包含全部 8 个平台权限码。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_menu")
    resp = https_client.get("/api/v1/session/me", headers=_auth_headers(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["menus"] == [
        {"key": "platform.admins", "title": "平台管理员", "path": "/platform/admins"},
        {"key": "platform.accounts", "title": "平台账号", "path": "/platform/accounts"},
        {"key": "platform.plans", "title": "功能套餐", "path": "/platform/plans"},
        {"key": "platform.tenants", "title": "租户管理", "path": "/platform/tenants"},
        {"key": "platform.approvals", "title": "高危审批", "path": "/platform/approvals"},
        {"key": "platform.support", "title": "我的排障授权", "path": "/platform/support-access"},
        {"key": "platform.settings", "title": "系统参数", "path": "/platform/settings"},
        {"key": "platform.ai_providers", "title": "AI 供应商", "path": "/platform/ai-providers"},
        {"key": "platform.announcements", "title": "平台公告", "path": "/platform/announcements"},
        {"key": "platform.audit", "title": "审计日志", "path": "/platform/audit"},
        {"key": "platform.ops", "title": "运维监控", "path": "/platform/ops"},
    ]
    assert body["permissions"] == sorted(
        [
            "platform:account:ban",
            "platform:account:read",
            "platform:ai:edit",
            "platform:ai:read",
            "platform:announcement:edit",
            "platform:announcement:export",
            "platform:announcement:publish",
            "platform:announcement:publish_forced",
            "platform:announcement:publish_urgent",
            "platform:announcement:read",
            "platform:announcement:revoke",
            "platform:approval:read",
            "platform:ops:read",
            "platform:tenant:delete",
            PLATFORM_ADMIN_READ,
            PLATFORM_ADMIN_RESET_PASSWORD,
            PLATFORM_ADMIN_FORCE_LOGOUT,
            PLATFORM_ADMIN_UPDATE_STATUS,
            PLATFORM_AUDIT_READ,
            PLATFORM_AUDIT_EXPORT,
            PLATFORM_PLAN_READ,
            PLATFORM_PLAN_CREATE,
            PLATFORM_PLAN_UPDATE,
            PLATFORM_PLAN_UPDATE_STATUS,
            PLATFORM_SETTING_READ,
            PLATFORM_SETTING_UPDATE,
            PLATFORM_TASK_READ,
            PLATFORM_TENANT_READ,
            PLATFORM_TENANT_CREATE,
            PLATFORM_TENANT_RETRY_PROVISIONING,
            PLATFORM_TENANT_ABANDON,
            PLATFORM_TENANT_UPDATE_STATUS,
            PLATFORM_TENANT_UPDATE_PLAN,
            PLATFORM_TENANT_UPDATE_EXPIRY,
        ]
    )


def test_create_plan_defaults_custom_quotas_and_audit(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """新建套餐不传 quotas 得 5 项精确默认值；部分/全量自定义与上下界边界值均成功并写 plan.created 审计。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_create")

    # 1) 不传 quotas 和 permission_codes -> 5 项精确默认值
    code_default = _unique_plan_code("def")
    req_id = f"req-create-{uuid4().hex[:8]}"
    resp_default = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_default, "name": "  默认基础套餐  "},
        headers=_auth_headers(token, request_id=req_id),
    )
    assert resp_default.status_code == 201
    data = resp_default.json()
    assert data["code"] == code_default
    assert data["name"] == "默认基础套餐"
    assert data["status"] == "enabled"
    assert data["version"] == 1
    assert data["permission_count"] == 0
    assert data["permission_codes"] == []
    assert data["tenant_count"] == 0
    assert data["quotas"] == {
        "max_users": DEFAULT_MAX_USERS,
        "storage_quota_gb": DEFAULT_STORAGE_QUOTA_GB,
        "max_concurrent_tasks": DEFAULT_MAX_CONCURRENT_TASKS,
        "ai_monthly_token_quota": DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
        "ai_requests_per_user_per_minute": DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
        "max_analysis_projects": DEFAULT_MAX_ANALYSIS_PROJECTS,
        "max_analysis_concurrent_runs": DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
        "max_analysis_schedules": DEFAULT_MAX_ANALYSIS_SCHEDULES,
        "max_analysis_share_links": DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
        "analysis_history_retention_days": DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    }
    plan_id = UUID(data["plan_id"])

    # 验证 plan.created 审计记录与明细白名单内容
    async def _fetch_created_audit(session: AsyncSession) -> PlatformAuditLog | None:
        return (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.PLAN_CREATED.value,
                    PlatformAuditLog.target_id == str(plan_id),
                )
            )
        ).scalar_one_or_none()

    audit_row = _run_db(platform_db_url, _fetch_created_audit)
    assert audit_row is not None
    assert audit_row.actor_type is AuditActorType.ACCOUNT
    assert audit_row.actor_account_id == admin.account_id
    assert audit_row.target_type == "plan"
    assert audit_row.outcome is AuditOutcome.ALLOWED
    assert audit_row.request_id == req_id
    assert audit_row.detail == {
        "code": code_default,
        "name": "默认基础套餐",
        "status": "enabled",
        "version": 1,
        "permission_count": 0,
        "max_users": 200,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5_000_000,
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": DEFAULT_MAX_ANALYSIS_PROJECTS,
        "max_analysis_concurrent_runs": DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
        "max_analysis_schedules": DEFAULT_MAX_ANALYSIS_SCHEDULES,
        "max_analysis_share_links": DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
        "analysis_history_retention_days": DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    }

    # 2) 仅传部分 quotas 字段 -> 未传项自动填默认值
    code_partial = _unique_plan_code("part")
    resp_partial = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_partial, "name": "部分自定义套餐", "quotas": {"max_users": 500}},
        headers=_auth_headers(token),
    )
    assert resp_partial.status_code == 201
    assert resp_partial.json()["quotas"] == {
        "max_users": 500,
        "storage_quota_gb": 10,
        "max_concurrent_tasks": 5,
        "ai_monthly_token_quota": 5_000_000,
        "ai_requests_per_user_per_minute": 10,
        "max_analysis_projects": DEFAULT_MAX_ANALYSIS_PROJECTS,
        "max_analysis_concurrent_runs": DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
        "max_analysis_schedules": DEFAULT_MAX_ANALYSIS_SCHEDULES,
        "max_analysis_share_links": DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
        "analysis_history_retention_days": DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    }

    # 3) 下界与上界合法边界值
    resp_min = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": _unique_plan_code("min"),
            "name": "最小边界套餐",
            "quotas": {
                "max_users": 1,
                "storage_quota_gb": 1,
                "max_concurrent_tasks": 1,
                "ai_monthly_token_quota": 0,
                "ai_requests_per_user_per_minute": 1,
            },
        },
        headers=_auth_headers(token),
    )
    assert resp_min.status_code == 201

    resp_max = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": _unique_plan_code("max"),
            "name": "最大边界套餐",
            "quotas": {
                "max_users": 100_000,
                "storage_quota_gb": 10_240,
                "max_concurrent_tasks": 50,
                "ai_monthly_token_quota": 10_000_000_000,
                "ai_requests_per_user_per_minute": 600,
            },
        },
        headers=_auth_headers(token),
    )
    assert resp_max.status_code == 201


@pytest.mark.parametrize(
    ("quota_field", "invalid_value"),
    [
        ("max_users", 0),
        ("max_users", 100_001),
        ("max_users", True),
        ("storage_quota_gb", 0),
        ("storage_quota_gb", 10_241),
        ("max_concurrent_tasks", 0),
        ("max_concurrent_tasks", 51),
        ("ai_monthly_token_quota", -1),
        ("ai_monthly_token_quota", 10_000_000_001),
        ("ai_requests_per_user_per_minute", 0),
        ("ai_requests_per_user_per_minute", 601),
    ],
)
def test_create_plan_rejects_out_of_range_quotas_with_precise_loc(
    https_client: TestClient,
    platform_db_url: str,
    quota_field: str,
    invalid_value: object,
) -> None:
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_qbad")
    resp = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": _unique_plan_code("badq"),
            "name": "非法配额套餐",
            "quotas": {quota_field: invalid_value},
        },
        headers=_auth_headers(token),
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == ErrorCode.VALIDATION_FAILED
    locs = [field["loc"] for field in body["detail"]["fields"]]
    assert ["body", "quotas", quota_field] in locs


def test_create_plan_validates_code_name_duplicates_and_permission_codes(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法编码、空白名称、重复编码（含并发唯一键冲突）、未知与平台类权限码均返回 VALIDATION_FAILED 并精准定位 loc。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_val")

    # 1) 非法编码
    for bad_code in ("a", "1abc", "Basic", "bad-code", "a" * 33, "abc\n", " abc"):
        resp = https_client.post(
            "/api/v1/platform/plans",
            json={"code": bad_code, "name": "测试"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 422, f"expected 422 for code={bad_code!r}"
        body = resp.json()
        assert body["code"] == ErrorCode.VALIDATION_FAILED
        assert any(f["loc"] == ["body", "code"] for f in body["detail"]["fields"])

    # 2) 空白名称
    resp_blank_name = https_client.post(
        "/api/v1/platform/plans",
        json={"code": _unique_plan_code("bn"), "name": "   "},
        headers=_auth_headers(token),
    )
    assert resp_blank_name.status_code == 422
    assert resp_blank_name.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert any(f["loc"] == ["body", "name"] for f in resp_blank_name.json()["detail"]["fields"])

    # 3) 未知权限码与平台类权限码 -> loc 精准指向 ["body", "permission_codes", idx]
    resp_bad_perms = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": _unique_plan_code("bperm"),
            "name": "非法权限套餐",
            "permission_codes": ["tenant:unknown:read", PLATFORM_ADMIN_READ, PLATFORM_PLAN_READ],
        },
        headers=_auth_headers(token),
    )
    assert resp_bad_perms.status_code == 422
    body_bad_perms = resp_bad_perms.json()
    assert body_bad_perms["code"] == ErrorCode.VALIDATION_FAILED
    assert [(f["loc"], f["code"]) for f in body_bad_perms["detail"]["fields"]] == [
        (["body", "permission_codes", 0], "unknown_permission_code"),
        (["body", "permission_codes", 1], "non_tenant_permission_code"),
        (["body", "permission_codes", 2], "non_tenant_permission_code"),
    ]

    # 4) 注入租户类权限码后：合法租户权限码接受并按字典序落库；重复权限码精准报错
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            "tenant:user:read": PermissionDescriptor(
                code="tenant:user:read",
                scope=PermissionScope.TENANT,
                module="users",
                module_title="用户管理",
                name="查看用户",
                description="查看租户用户列表",
            ),
            "tenant:dataset:read": PermissionDescriptor(
                code="tenant:dataset:read",
                scope=PermissionScope.TENANT,
                module="datasets",
                module_title="数据集管理",
                name="查看数据集",
                description="查看租户数据集",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)

    resp_dup_perm = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": _unique_plan_code("dperm"),
            "name": "重复权限套餐",
            "permission_codes": ["tenant:user:read", "tenant:user:read"],
        },
        headers=_auth_headers(token),
    )
    assert resp_dup_perm.status_code == 422
    assert resp_dup_perm.json()["detail"]["fields"][0]["loc"] == ["body", "permission_codes", 1]
    assert resp_dup_perm.json()["detail"]["fields"][0]["code"] == "duplicate_permission_code"

    code_ok = _unique_plan_code("okperm")
    resp_ok_perm = https_client.post(
        "/api/v1/platform/plans",
        json={
            "code": code_ok,
            "name": "含租户权限套餐",
            "permission_codes": ["tenant:user:read", "tenant:dataset:read"],
        },
        headers=_auth_headers(token),
    )
    assert resp_ok_perm.status_code == 201
    assert resp_ok_perm.json()["permission_count"] == 2
    assert resp_ok_perm.json()["permission_codes"] == ["tenant:dataset:read", "tenant:user:read"]

    # 5) 重复编码（顺序调用）-> 422 VALIDATION_FAILED 且 loc == ["body", "code"]
    resp_dup_code = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_ok, "name": "重复编码套餐"},
        headers=_auth_headers(token),
    )
    assert resp_dup_code.status_code == 422
    assert resp_dup_code.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert resp_dup_code.json()["detail"]["fields"][0]["loc"] == ["body", "code"]
    assert resp_dup_code.json()["detail"]["fields"][0]["code"] == "duplicate_plan_code"

    # 6) 并发唯一约束冲突（UniqueViolation）-> 其中之一成功，另一个映射为 VALIDATION_FAILED 且 loc == ["body", "code"]
    race_code = _unique_plan_code("race")

    async def _run_concurrent_duplicate_create() -> tuple[int, list[AppError]]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        barrier = asyncio.Barrier(2)
        original_flush = AsyncSession.flush

        async def _synchronized_flush(self: AsyncSession, objects: Sequence[object] | None = None) -> None:
            if any(isinstance(obj, Plan) and obj.code == race_code for obj in self.new):
                await barrier.wait()
            await original_flush(self, objects)

        try:
            with monkeypatch.context() as mp:
                mp.setattr(AsyncSession, "flush", _synchronized_flush)

                async def _attempt(name: str) -> str | AppError:
                    async with factory() as session:
                        try:
                            detail = await service_create_plan(
                                session,
                                payload=CreatePlanRequest(code=race_code, name=name),
                                actor_account_id=admin.account_id,
                            )
                        except AppError as exc:
                            return exc
                        else:
                            return str(detail.plan_id)

                results = await asyncio.gather(_attempt("并发套餐A"), _attempt("并发套餐B"))
        finally:
            await engine.dispose()

        successes = [r for r in results if isinstance(r, str)]
        errors = [r for r in results if isinstance(r, AppError)]
        return len(successes), errors

    success_count, race_errors = asyncio.run(_run_concurrent_duplicate_create())
    assert success_count == 1
    assert len(race_errors) == 1
    assert race_errors[0].code is ErrorCode.VALIDATION_FAILED
    assert race_errors[0].detail is not None
    fields = race_errors[0].detail["fields"]
    assert isinstance(fields, list)
    assert fields[0] == {
        "loc": ["body", "code"],
        "code": "duplicate_plan_code",
        "message": "套餐编码已存在",
    }


def test_list_get_and_permission_options_with_real_tenant_count_and_pagination(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """列表按编码升序、status 筛选、分页与 page_size 截断、真实 tenant_count 聚合、permission-options 路由不被吞。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_list")

    # 1) /permission-options 不被 /{plan_id} 吞掉，默认返回已登记的 8 个租户模块分组（25 项租户权限码）
    resp_opts_default = https_client.get("/api/v1/platform/plans/permission-options", headers=_auth_headers(token))
    assert resp_opts_default.status_code == 200
    assert resp_opts_default.json() == [
        {
            "module": "access_reviews",
            "module_title": "权限复核",
            "permissions": [
                {"code": "auth:access_review:decide", "title": "确认保留或收回权限复核条目"},
                {"code": "auth:access_review:manage", "title": "发起或取消权限复核批次"},
                {"code": "auth:access_review:read", "title": "查看权限复核批次与明细"},
            ],
        },
        {
            "module": "ai",
            "module_title": "AI 助手",
            "permissions": [
                {"code": "ai:assistant:use", "title": "使用 AI 助手与页面 AI"},
                {"code": "ai:setting:edit", "title": "管理租户 AI 密钥与路由"},
                {"code": "ai:setting:read", "title": "查看租户 AI 配置"},
                {"code": "ai:usage:read", "title": "查看租户 AI 用量与额度"},
            ],
        },
        {
            "module": "analysis",
            "module_title": "数据分析",
            "permissions": [
                {"code": "analysis:canvas:execute", "title": "运行分析画布"},
                {"code": "analysis:canvas:manage", "title": "管理分析画布"},
                {"code": "analysis:canvas:read", "title": "查看分析画布"},
                {"code": "analysis:dataset:manage", "title": "管理数据集"},
                {"code": "analysis:dataset:read", "title": "查看数据集"},
                {"code": "analysis:python:author", "title": "分析开发"},
            ],
        },
        {
            "module": "announcements",
            "module_title": "公告管理",
            "permissions": [
                {"code": "announcement:draft:edit", "title": "编辑公告草稿"},
                {"code": "announcement:item:export", "title": "导出公告阅读名单"},
                {"code": "announcement:item:manage", "title": "全量管理公告"},
                {"code": "announcement:item:publish", "title": "发布公告"},
                {"code": "announcement:item:publish_forced", "title": "发布强制公告"},
                {"code": "announcement:item:publish_urgent", "title": "发布紧急公告"},
                {"code": "announcement:item:read", "title": "查看公告与统计"},
                {"code": "announcement:item:revoke", "title": "撤回公告"},
            ],
        },
        {
            "module": "approvals",
            "module_title": "高危审批",
            "permissions": [
                {"code": "approval:request:read", "title": "查看与处理高危审批"},
            ],
        },
        {
            "module": "audit",
            "module_title": "审计日志",
            "permissions": [
                {"code": "audit:log:export", "title": "导出租户审计日志"},
                {"code": "audit:log:read", "title": "查看租户审计日志"},
            ],
        },
        {
            "module": "data_sources",
            "module_title": "数据源管理",
            "permissions": [
                {"code": "data_source:manage", "title": "管理业务数据源与测试连接"},
                {"code": "data_source:read", "title": "查看业务数据源与白名单表结构"},
            ],
        },
        {
            "module": "dictionaries",
            "module_title": "数据字典",
            "permissions": [
                {"code": "dictionary:item:update", "title": "维护字典项"},
                {"code": "dictionary:type:create", "title": "新建字典类型"},
                {"code": "dictionary:type:delete", "title": "删除字典类型"},
                {"code": "dictionary:type:read", "title": "查看数据字典"},
                {"code": "dictionary:type:update", "title": "编辑 / 停用启用字典类型"},
            ],
        },
        {
            "module": "files",
            "module_title": "文件管理",
            "permissions": [
                {"code": "file:item:read", "title": "查看文件与存储用量"},
                {"code": "file:item:upload", "title": "分片上传文件"},
            ],
        },
        {
            "module": "grants",
            "module_title": "授权治理",
            "permissions": [
                {"code": "grant:delegation:read", "title": "查看全部委托"},
                {"code": "grant:delegation:revoke", "title": "撤销他人委托"},
                {"code": "grant:effective:read", "title": "查看有效权限与权限反查"},
                {"code": "grant:rule:read", "title": "查看直接授权、拒绝与临时授权"},
                {"code": "grant:rule:update", "title": "管理直接授权、拒绝与临时授权"},
                {"code": "grant:sod:read", "title": "查看职责分离规则"},
                {"code": "grant:sod:update", "title": "管理职责分离规则"},
                {"code": "grant:template:apply", "title": "套用模板与复制权限"},
                {"code": "grant:template:read", "title": "查看权限模板"},
                {"code": "grant:template:update", "title": "管理权限模板"},
            ],
        },
        {
            "module": "groups",
            "module_title": "用户组",
            "permissions": [
                {"code": "group:group:create", "title": "新增用户组"},
                {"code": "group:group:delete", "title": "删除用户组"},
                {"code": "group:group:read", "title": "查看用户组"},
                {"code": "group:group:update", "title": "编辑用户组与成员"},
            ],
        },
        {
            "module": "org",
            "module_title": "部门管理",
            "permissions": [
                {"code": "org:department:create", "title": "新增部门"},
                {"code": "org:department:delete", "title": "删除部门"},
                {"code": "org:department:read", "title": "查看部门"},
                {"code": "org:department:update", "title": "编辑与移动部门"},
            ],
        },
        {
            "module": "roles",
            "module_title": "角色权限",
            "permissions": [
                {"code": "role:assignment:update", "title": "分配 / 撤销角色"},
                {"code": "role:role:create", "title": "新增角色"},
                {"code": "role:role:delete", "title": "删除角色"},
                {"code": "role:role:read", "title": "查看角色"},
                {"code": "role:role:update", "title": "编辑角色"},
            ],
        },
        {
            "module": "service_accounts",
            "module_title": "服务账号",
            "permissions": [
                {"code": "system:service_account:create", "title": "创建服务账号"},
                {"code": "system:service_account:key_manage", "title": "签发与吊销服务账号 API 密钥"},
                {"code": "system:service_account:read", "title": "查看服务账号与密钥列表"},
                {"code": "system:service_account:update", "title": "编辑服务账号、角色授权与启用停用"},
            ],
        },
        {
            "module": "settings",
            "module_title": "系统参数",
            "permissions": [
                {"code": "setting:config:read", "title": "查看租户系统参数"},
                {"code": "setting:config:update", "title": "修改租户系统参数"},
            ],
        },
        {
            "module": "support",
            "module_title": "排障授权",
            "permissions": [
                {"code": "support:access:manage", "title": "管理排障授权"},
                {"code": "support:access:read", "title": "查看排障授权"},
            ],
        },
        {
            "module": "tasks",
            "module_title": "任务中心",
            "permissions": [
                {"code": "task:item:read", "title": "查看租户全部任务"},
            ],
        },
        {
            "module": "users",
            "module_title": "用户管理",
            "permissions": [
                {"code": "user:employee:create", "title": "新增员工"},
                {"code": "user:employee:edit", "title": "编辑与调岗员工"},
                {"code": "user:employee:export", "title": "导出员工"},
                {"code": "user:employee:read", "title": "查看员工"},
                {"code": "user:employee:update_status", "title": "停用 / 启用成员"},
            ],
        },
    ]

    # 注入自定义租户权限码后按模块分组且排序正确，不包含平台权限码
    platform_only_catalog = {
        code: desc
        for code, desc in auth_permissions.PERMISSION_CATALOG.items()
        if desc.scope is PermissionScope.PLATFORM
    }
    patched_catalog = MappingProxyType(
        {
            **platform_only_catalog,
            "tenant:org:write": PermissionDescriptor(
                code="tenant:org:write",
                scope=PermissionScope.TENANT,
                module="org",
                module_title="组织架构",
                name="编辑组织",
                description="编辑组织架构",
            ),
            "tenant:org:read": PermissionDescriptor(
                code="tenant:org:read",
                scope=PermissionScope.TENANT,
                module="org",
                module_title="组织架构",
                name="查看组织",
                description="查看组织架构",
            ),
            "tenant:audit:read": PermissionDescriptor(
                code="tenant:audit:read",
                scope=PermissionScope.TENANT,
                module="audit",
                module_title="审计日志",
                name="查看审计",
                description="查看租户审计日志",
            ),
        }
    )
    with monkeypatch.context() as mp:
        mp.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
        resp_opts = https_client.get("/api/v1/platform/plans/permission-options", headers=_auth_headers(token))
        assert resp_opts.status_code == 200
        assert resp_opts.json() == [
            {
                "module": "audit",
                "module_title": "审计日志",
                "permissions": [{"code": "tenant:audit:read", "title": "查看审计"}],
            },
            {
                "module": "org",
                "module_title": "组织架构",
                "permissions": [
                    {"code": "tenant:org:read", "title": "查看组织"},
                    {"code": "tenant:org:write", "title": "编辑组织"},
                ],
            },
        ]

    # 2) 创建三个套餐（前缀确保相对顺序，且故意乱序创建以验证按 code 升序）
    tag = uuid4().hex[:6]
    code_c = f"aa_{tag}_c"
    code_a = f"aa_{tag}_a"
    code_b = f"aa_{tag}_b"

    resp_c = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_c, "name": "套餐C"},
        headers=_auth_headers(token),
    )
    assert resp_c.status_code == 201
    plan_a = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_a, "name": "套餐A"},
        headers=_auth_headers(token),
    ).json()
    plan_b = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code_b, "name": "套餐B"},
        headers=_auth_headers(token),
    ).json()

    # 停用套餐 B
    resp_disable_b = https_client.put(
        f"/api/v1/platform/plans/{plan_b['plan_id']}/status",
        json={"status": "disabled"},
        headers=_auth_headers(token),
    )
    assert resp_disable_b.status_code == 200
    assert resp_disable_b.json()["status"] == "disabled"

    # 在平台库绑定 2 个真实 Tenant 到 plan_a，1 个到 plan_b，验证聚合计数 tenant_count
    async def _insert_tenants(session: AsyncSession) -> None:
        t1 = f"ta_{uuid4().hex[:8]}"
        t2 = f"tb_{uuid4().hex[:8]}"
        t3 = f"tc_{uuid4().hex[:8]}"
        session.add_all(
            [
                Tenant(
                    code=t1,
                    name="租户一",
                    plan_id=UUID(plan_a["plan_id"]),
                    database_name=f"tenant_{t1}",
                    initiated_by_account_id=admin.account_id,
                ),
                Tenant(
                    code=t2,
                    name="租户二",
                    plan_id=UUID(plan_a["plan_id"]),
                    database_name=f"tenant_{t2}",
                    initiated_by_account_id=admin.account_id,
                ),
                Tenant(
                    code=t3,
                    name="租户三",
                    plan_id=UUID(plan_b["plan_id"]),
                    database_name=f"tenant_{t3}",
                    initiated_by_account_id=admin.account_id,
                ),
            ]
        )
        await session.commit()

    _run_db(platform_db_url, _insert_tenants)

    # 3) page_size 超出上限 100 时按 100 截断，且结果按 code 升序
    resp_all = https_client.get(
        "/api/v1/platform/plans",
        params={"page": 1, "page_size": 250},
        headers=_auth_headers(token),
    )
    assert resp_all.status_code == 200
    body_all = resp_all.json()
    assert body_all["page"] == 1
    assert body_all["page_size"] == 100
    all_codes = [item["code"] for item in body_all["items"]]
    assert all_codes == sorted(all_codes)

    scoped_items = [item for item in body_all["items"] if item["code"] in {code_a, code_b, code_c}]
    assert [item["code"] for item in scoped_items] == [code_a, code_b, code_c]
    assert {item["code"]: item["tenant_count"] for item in scoped_items} == {
        code_a: 2,
        code_b: 1,
        code_c: 0,
    }

    # 4) status 筛选（enabled / disabled）
    resp_enabled = https_client.get(
        "/api/v1/platform/plans",
        params={"status": "enabled", "page_size": 100},
        headers=_auth_headers(token),
    )
    assert resp_enabled.status_code == 200
    enabled_codes = {item["code"] for item in resp_enabled.json()["items"]}
    assert {code_a, code_c}.issubset(enabled_codes)
    assert code_b not in enabled_codes

    resp_disabled = https_client.get(
        "/api/v1/platform/plans",
        params={"status": "disabled", "page_size": 100},
        headers=_auth_headers(token),
    )
    assert resp_disabled.status_code == 200
    disabled_codes = {item["code"] for item in resp_disabled.json()["items"]}
    assert code_b in disabled_codes
    assert code_a not in disabled_codes

    # 5) 分页与越界页码
    resp_page1 = https_client.get(
        "/api/v1/platform/plans",
        params={"page": 1, "page_size": 2},
        headers=_auth_headers(token),
    )
    assert resp_page1.status_code == 200
    assert len(resp_page1.json()["items"]) == 2
    assert resp_page1.json()["total"] >= 3

    resp_overflow = https_client.get(
        "/api/v1/platform/plans",
        params={"page": 9999, "page_size": 20},
        headers=_auth_headers(token),
    )
    assert resp_overflow.status_code == 200
    assert resp_overflow.json()["items"] == []
    assert resp_overflow.json()["total"] >= 3

    # 6) getPlan 正常返回详情与 tenant_count；不存在返回 404 NOT_FOUND
    resp_detail = https_client.get(f"/api/v1/platform/plans/{plan_a['plan_id']}", headers=_auth_headers(token))
    assert resp_detail.status_code == 200
    assert resp_detail.json()["tenant_count"] == 2
    assert resp_detail.json()["version"] == 1
    assert resp_detail.json()["permission_codes"] == []

    resp_404 = https_client.get(f"/api/v1/platform/plans/{uuid4()}", headers=_auth_headers(token))
    assert resp_404.status_code == 404
    assert resp_404.json()["code"] == ErrorCode.NOT_FOUND


def test_update_plan_optimistic_lock_concurrent_conflict_and_immutable_code(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """编辑套餐拒绝修改 code；乐观锁并发冲突时仅先到者成功（version+1），后到者得 409 且不覆盖不写审计。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_upd")
    code = _unique_plan_code("opt")

    created_plan = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code, "name": "初始名称"},
        headers=_auth_headers(token),
    ).json()
    plan_id = UUID(created_plan["plan_id"])

    # 1) 尝试修改 code -> 422 VALIDATION_FAILED 且 loc == ["body", "code"]
    resp_mutate_code = https_client.put(
        f"/api/v1/platform/plans/{plan_id}",
        json={
            "code": _unique_plan_code("hack"),
            "name": "改编码尝试",
            "permission_codes": [],
            "quotas": {},
            "version": 1,
        },
        headers=_auth_headers(token),
    )
    assert resp_mutate_code.status_code == 422
    assert resp_mutate_code.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert any(f["loc"] == ["body", "code"] for f in resp_mutate_code.json()["detail"]["fields"])

    # 2) 不存在的套餐 -> 404 NOT_FOUND
    resp_missing = https_client.put(
        f"/api/v1/platform/plans/{uuid4()}",
        json={"name": "不存在", "permission_codes": [], "quotas": {}, "version": 1},
        headers=_auth_headers(token),
    )
    assert resp_missing.status_code == 404
    assert resp_missing.json()["code"] == ErrorCode.NOT_FOUND

    # 3) 真实并发两个请求持同一 version=1 同时更新同一套餐（经真实 HTTP 并发执行）
    def _send_update(new_name: str, max_users: int) -> tuple[int, dict[str, object]]:
        resp = https_client.put(
            f"/api/v1/platform/plans/{plan_id}",
            json={
                "name": new_name,
                "permission_codes": [],
                "quotas": {"max_users": max_users},
                "version": 1,
            },
            headers=_auth_headers(token),
        )
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(_send_update, "并发更新A", 300)
        fut_b = pool.submit(_send_update, "并发更新B", 400)
        res_a = fut_a.result()
        res_b = fut_b.result()

    statuses = sorted([res_a[0], res_b[0]])
    assert statuses == [200, 409], f"expected [200, 409], got {res_a=}, {res_b=}"

    winner_body = res_a[1] if res_a[0] == 200 else res_b[1]
    loser_body = res_a[1] if res_a[0] == 409 else res_b[1]

    assert winner_body["version"] == 2
    assert loser_body["code"] == ErrorCode.OBJECT_VERSION_CONFLICT
    assert loser_body["detail"] == {"current_version": 2}

    # 数据库保留先到者结果，未被后到者覆盖
    persisted = https_client.get(f"/api/v1/platform/plans/{plan_id}", headers=_auth_headers(token)).json()
    assert persisted["version"] == 2
    assert persisted["name"] == winner_body["name"]
    assert persisted["quotas"] == winner_body["quotas"]

    # 4) 再用陈旧 version=1 顺序更新一次，仍返回 409 OBJECT_VERSION_CONFLICT 且不新增 plan.updated 审计
    resp_stale = https_client.put(
        f"/api/v1/platform/plans/{plan_id}",
        json={"name": "陈旧覆盖", "permission_codes": [], "quotas": {"max_users": 999}, "version": 1},
        headers=_auth_headers(token),
    )
    assert resp_stale.status_code == 409
    assert resp_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

    # 校验审计表：仅存在 1 条 plan.updated（from_version=1, to_version=2）
    async def _fetch_update_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.PLAN_UPDATED.value,
                        PlatformAuditLog.target_id == str(plan_id),
                    )
                )
            )
            .scalars()
            .all()
        )

    update_audits = _run_db(platform_db_url, _fetch_update_audits)
    assert len(update_audits) == 1
    assert update_audits[0].actor_account_id == admin.account_id
    assert update_audits[0].detail["from_version"] == 1
    assert update_audits[0].detail["to_version"] == 2
    assert update_audits[0].detail["name"] == winner_body["name"]

    # 5) 异步服务层直连并发冲突校验（双独立数据库事务同时竞争 version=2）
    async def _run_async_service_race() -> tuple[int, int]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:

            async def _attempt(name: str) -> str | ErrorCode:
                async with factory() as session:
                    try:
                        await service_update_plan(
                            session,
                            plan_id=plan_id,
                            payload=UpdatePlanRequest(
                                name=name,
                                permission_codes=[],
                                quotas=PlanQuotasInput(max_users=600),
                                version=2,
                            ),
                            actor_account_id=admin.account_id,
                        )
                    except AppError as exc:
                        return exc.code
                    else:
                        return "ok"

            outcomes = await asyncio.gather(_attempt("异步A"), _attempt("异步B"))
            return outcomes.count("ok"), outcomes.count(ErrorCode.OBJECT_VERSION_CONFLICT)
        finally:
            await engine.dispose()

    ok_cnt, conflict_cnt = asyncio.run(_run_async_service_race())
    assert (ok_cnt, conflict_cnt) == (1, 1)


def test_update_plan_status_idempotent_audit_and_get_enabled_plan(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """停用后 get_enabled_plan 拒绝、已绑定租户不受影响；重复设当前状态不变更也不写审计；再启用恢复可用。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_stat")
    code = _unique_plan_code("stat")

    created_plan = https_client.post(
        "/api/v1/platform/plans",
        json={"code": code, "name": "状态流转套餐"},
        headers=_auth_headers(token),
    ).json()
    plan_id = UUID(created_plan["plan_id"])

    # 绑定一个租户
    tenant_code = f"ts_{uuid4().hex[:8]}"

    async def _bind_tenant(session: AsyncSession) -> UUID:
        tenant = Tenant(
            code=tenant_code,
            name="已绑定租户",
            plan_id=plan_id,
            database_name=f"tenant_{tenant_code}",
            initiated_by_account_id=admin.account_id,
        )
        session.add(tenant)
        await session.commit()
        return tenant.id

    tenant_id = _run_db(platform_db_url, _bind_tenant)

    # 1) 启用态下 get_enabled_plan 正常返回套餐
    enabled_row = _run_db(platform_db_url, lambda s: get_enabled_plan(s, plan_id, for_share=True))
    assert enabled_row.id == plan_id
    assert enabled_row.status is PlanStatus.ENABLED

    # 2) 重复设为 enabled（已是当前状态）-> 200，不写 plan.status_changed 审计，updated_at 不变
    resp_noop_enable = https_client.put(
        f"/api/v1/platform/plans/{plan_id}/status",
        json={"status": "enabled"},
        headers=_auth_headers(token),
    )
    assert resp_noop_enable.status_code == 200
    assert resp_noop_enable.json()["status"] == "enabled"
    assert resp_noop_enable.json()["tenant_count"] == 1
    assert resp_noop_enable.json()["updated_at"] == created_plan["updated_at"]

    async def _fetch_status_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list(
            (
                await session.execute(
                    select(PlatformAuditLog)
                    .where(
                        PlatformAuditLog.action == AuditAction.PLAN_STATUS_CHANGED.value,
                        PlatformAuditLog.target_id == str(plan_id),
                    )
                    .order_by(PlatformAuditLog.occurred_at.asc())
                )
            )
            .scalars()
            .all()
        )

    assert _run_db(platform_db_url, _fetch_status_audits) == []

    # 3) 停用套餐 -> 200，写 1 条 plan.status_changed 审计，已绑定租户记录不受影响
    resp_disable = https_client.put(
        f"/api/v1/platform/plans/{plan_id}/status",
        json={"status": "disabled"},
        headers=_auth_headers(token),
    )
    assert resp_disable.status_code == 200
    assert resp_disable.json()["status"] == "disabled"
    assert resp_disable.json()["tenant_count"] == 1
    disabled_updated_at = resp_disable.json()["updated_at"]

    # 重复设为 disabled -> 不变更也不新增审计
    resp_noop_disable = https_client.put(
        f"/api/v1/platform/plans/{plan_id}/status",
        json={"status": "disabled"},
        headers=_auth_headers(token),
    )
    assert resp_noop_disable.status_code == 200
    assert resp_noop_disable.json()["status"] == "disabled"
    assert resp_noop_disable.json()["updated_at"] == disabled_updated_at

    audits_after_disable = _run_db(platform_db_url, _fetch_status_audits)
    assert len(audits_after_disable) == 1
    assert audits_after_disable[0].detail == {"code": code, "from_status": "enabled", "to_status": "disabled"}

    # 已绑定租户仍绑定该套餐、状态不受影响
    persisted_tenant = _run_db(platform_db_url, lambda s: s.get(Tenant, tenant_id))
    assert persisted_tenant is not None
    assert persisted_tenant.plan_id == plan_id

    # 停用后 get_enabled_plan 拒绝该套餐（VALIDATION_FAILED，loc=["body", "plan_id"]）
    with pytest.raises(AppError) as disabled_exc:
        _run_db(platform_db_url, lambda s: get_enabled_plan(s, plan_id))
    assert disabled_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert disabled_exc.value.detail == {
        "fields": [
            {
                "loc": ["body", "plan_id"],
                "code": "plan_disabled",
                "message": "所选功能套餐已停用",
            }
        ]
    }

    # 不存在的套餐 ID 调用 get_enabled_plan -> VALIDATION_FAILED
    with pytest.raises(AppError) as missing_exc:
        _run_db(platform_db_url, lambda s: get_enabled_plan(s, uuid4()))
    assert missing_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert missing_exc.value.detail == {
        "fields": [
            {
                "loc": ["body", "plan_id"],
                "code": "plan_not_found",
                "message": "所选功能套餐不存在",
            }
        ]
    }

    # 不存在的套餐调用 updatePlanStatus -> 404 NOT_FOUND
    resp_404 = https_client.put(
        f"/api/v1/platform/plans/{uuid4()}/status",
        json={"status": "disabled"},
        headers=_auth_headers(token),
    )
    assert resp_404.status_code == 404
    assert resp_404.json()["code"] == ErrorCode.NOT_FOUND

    # 4) 重新启用 -> 写第 2 条审计，get_enabled_plan 重新放行
    resp_reenable = https_client.put(
        f"/api/v1/platform/plans/{plan_id}/status",
        json={"status": "enabled"},
        headers=_auth_headers(token),
    )
    assert resp_reenable.status_code == 200
    assert resp_reenable.json()["status"] == "enabled"

    audits_final = _run_db(platform_db_url, _fetch_status_audits)
    assert len(audits_final) == 2
    assert audits_final[1].detail == {"code": code, "from_status": "disabled", "to_status": "enabled"}

    reenabled = _run_db(platform_db_url, lambda s: get_enabled_plan(s, plan_id))
    assert reenabled.status is PlanStatus.ENABLED


@pytest.mark.parametrize("for_share", [False, True])
def test_get_enabled_plan_refreshes_orm_identity_map_across_concurrent_status_changes(
    platform_db_url: str,
    for_share: bool,
) -> None:
    """回归 1：get_enabled_plan 在 for_share=False/True 两种模式下均必须刷新 ORM 缓存，实时感知其他事务停用与启用。"""
    admin = _create_admin(platform_db_url, f"plan_ref_{'s' if for_share else 'd'}")

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as setup_session:
                created = await service_create_plan(
                    setup_session,
                    payload=CreatePlanRequest(code=_unique_plan_code("refresh"), name="缓存刷新回归套餐"),
                    actor_account_id=admin.account_id,
                )
            plan_id = created.plan_id

            async with factory() as session_a:
                # 会话 A 先加载启用态套餐进入 ORM 身份映射
                loaded = await get_enabled_plan(session_a, plan_id, for_share=for_share)
                assert loaded.status is PlanStatus.ENABLED
                if for_share:
                    # 结束只读事务以释放 FOR SHARE 行锁；factory(expire_on_commit=False) 仍保留缓存实例
                    await session_a.commit()

                # 会话 B 停用并提交
                async with factory() as session_b:
                    disabled_item = await service_update_plan_status(
                        session_b,
                        plan_id=plan_id,
                        status=PlanStatus.DISABLED,
                        actor_account_id=admin.account_id,
                    )
                    assert disabled_item.status is PlanStatus.DISABLED

                # 会话 A 再次调用 get_enabled_plan 必须刷新最新状态并报 plan_disabled
                with pytest.raises(AppError) as exc_info:
                    await get_enabled_plan(session_a, plan_id, for_share=for_share)
                assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
                assert exc_info.value.detail == {
                    "fields": [
                        {
                            "loc": ["body", "plan_id"],
                            "code": "plan_disabled",
                            "message": "所选功能套餐已停用",
                        }
                    ]
                }
                if for_share:
                    await session_a.commit()

                # 会话 B 重新启用并提交
                async with factory() as session_b:
                    enabled_item = await service_update_plan_status(
                        session_b,
                        plan_id=plan_id,
                        status=PlanStatus.ENABLED,
                        actor_account_id=admin.account_id,
                    )
                    assert enabled_item.status is PlanStatus.ENABLED

                # 会话 A 再次调用 get_enabled_plan 必须恢复放行并返回启用态对象
                refreshed = await get_enabled_plan(session_a, plan_id, for_share=for_share)
                assert refreshed.id == plan_id
                assert refreshed.status is PlanStatus.ENABLED
        finally:
            await engine.dispose()

    asyncio.run(_scenario())


def test_list_plans_status_query_param_and_openapi_contract_disallow_null(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """回归 2 & 4：listPlans 的 status 不含 null、非法值（含 status=null）报 422；OpenAPI 样例与真实目录/状态一致。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_qnull")

    # 省略 status / enabled / disabled 均返回 200
    for params in ({}, {"status": "enabled"}, {"status": "disabled"}):
        resp = https_client.get("/api/v1/platform/plans", params=params, headers=_auth_headers(token))
        assert resp.status_code == 200

    # status=null 与非法枚举值返回 422 VALIDATION_FAILED 且 loc 指向 ["query", "status"]
    for invalid_status in ("null", "invalid"):
        resp_bad = https_client.get(
            "/api/v1/platform/plans",
            params={"status": invalid_status},
            headers=_auth_headers(token),
        )
        assert resp_bad.status_code == 422
        body = resp_bad.json()
        assert body["code"] == ErrorCode.VALIDATION_FAILED
        assert any(field["loc"] == ["query", "status"] for field in body["detail"]["fields"])

    # OpenAPI 契约核对：status 参数仅引用 PlanStatus（无 null / anyOf）且 required=False
    openapi = main_app.openapi()
    list_params = openapi["paths"]["/api/v1/platform/plans"]["get"]["parameters"]
    status_param = next(item for item in list_params if item["name"] == "status")
    assert status_param["required"] is False
    assert status_param["schema"] == {"$ref": "#/components/schemas/PlanStatus"}

    # OpenAPI 样例核对：listPlanPermissionOptions 与真实 TENANT 目录（70 项）一致，createPlan(201) tenant_count=0
    perm_opts_example = openapi["paths"]["/api/v1/platform/plans/permission-options"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["example"]
    assert perm_opts_example == [group.model_dump(mode="json") for group in service_list_plan_permission_options()]
    assert [group["module"] for group in perm_opts_example] == [
        "access_reviews",
        "ai",
        "analysis",
        "announcements",
        "approvals",
        "audit",
        "data_sources",
        "dictionaries",
        "files",
        "grants",
        "groups",
        "org",
        "roles",
        "service_accounts",
        "settings",
        "support",
        "tasks",
        "users",
    ]
    assert sum(len(group["permissions"]) for group in perm_opts_example) == 70

    create_example = openapi["paths"]["/api/v1/platform/plans"]["post"]["responses"]["201"]["content"][
        "application/json"
    ]["example"]
    assert create_example["tenant_count"] == 0


@pytest.mark.parametrize(
    ("quota_field", "bad_value"),
    [
        ("max_users", "200"),
        ("max_users", True),
        ("max_users", 10.5),
        ("max_users", 10.0),
        ("storage_quota_gb", "10"),
        ("storage_quota_gb", False),
        ("storage_quota_gb", 10.5),
        ("max_concurrent_tasks", "5"),
        ("max_concurrent_tasks", 5.0),
        ("ai_monthly_token_quota", "5000000"),
        ("ai_monthly_token_quota", 100.5),
        ("ai_requests_per_user_per_minute", "10"),
        ("ai_requests_per_user_per_minute", 10.0),
    ],
)
def test_create_and_update_plan_reject_non_strict_int_quotas(
    https_client: TestClient,
    platform_db_url: str,
    quota_field: str,
    bad_value: object,
) -> None:
    """回归 3：5 项配额严格整数校验，拒绝数字字符串、布尔值与小数（含 .0），精准定位字段 loc。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_strict")

    resp_create = https_client.post(
        "/api/v1/platform/plans",
        json={"code": _unique_plan_code("sq"), "name": "严格整数测试", "quotas": {quota_field: bad_value}},
        headers=_auth_headers(token),
    )
    assert resp_create.status_code == 422
    assert resp_create.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert any(f["loc"] == ["body", "quotas", quota_field] for f in resp_create.json()["detail"]["fields"])

    created = https_client.post(
        "/api/v1/platform/plans",
        json={"code": _unique_plan_code("squ"), "name": "严格整数编辑目标"},
        headers=_auth_headers(token),
    ).json()
    resp_update = https_client.put(
        f"/api/v1/platform/plans/{created['plan_id']}",
        json={
            "name": "严格整数编辑目标",
            "permission_codes": [],
            "quotas": {quota_field: bad_value},
            "version": 1,
        },
        headers=_auth_headers(token),
    )
    assert resp_update.status_code == 422
    assert resp_update.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert any(f["loc"] == ["body", "quotas", quota_field] for f in resp_update.json()["detail"]["fields"])


@pytest.mark.parametrize("bad_version", ["1", True, False, 1.5, 1.0])
def test_update_plan_rejects_non_strict_int_version(
    https_client: TestClient,
    platform_db_url: str,
    bad_version: object,
) -> None:
    """回归 3：updatePlan 的 version 严格整数校验，拒绝数字字符串、布尔值与小数。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "plan_sver")
    created = https_client.post(
        "/api/v1/platform/plans",
        json={"code": _unique_plan_code("sv"), "name": "版本号严格校验套餐"},
        headers=_auth_headers(token),
    ).json()

    resp = https_client.put(
        f"/api/v1/platform/plans/{created['plan_id']}",
        json={
            "name": "版本号严格校验套餐",
            "permission_codes": [],
            "quotas": {},
            "version": bad_version,
        },
        headers=_auth_headers(token),
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert any(f["loc"] == ["body", "version"] for f in resp.json()["detail"]["fields"])
