"""角色范围、公告目标范围、恢复暂存隔离、多模态外发与脱敏的根因修复回归测试（审计项 M-01 ～ M-05）。"""

import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import (
    BinaryContent,
    ImageUrl,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCalls, FunctionModel
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

from app.ai.egress import filter_for_egress
from app.auth import PolicyChangePublisher, TenantContext, bump_policy_version, load_tenant_grants
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.grant_guard import ProposedGrant, ensure_within_operator
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_READ,
    ORG_DEPARTMENT_READ,
    ROLE_ROLE_READ,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.errors import AppError, ErrorCode
from app.core.redaction import redact_text
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMembership, TenantMembershipStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    Role,
    RoleDenyRule,
    RoleFieldPolicy,
    RolePermission,
    RoleScopeDepartment,
    TenantDataScopeType,
    TenantDenyRuleType,
)
from app.main import create_app
from app.modules.ops.restore import run_tenant_restore, run_tenant_restore_cleanup
from app.tenancy import (
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    migrate_tenant,
    open_tenant_provisioning_session,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
    tenant_restore_preserved_database_name,
    tenant_restore_staging_database_name,
    tenant_restore_staging_marker,
)
from app.tenancy.backup import (
    BackupToolError,
    drop_preserved_database_checked,
    dump_database,
    restore_dump_into_new_database,
)
from tests.ai_overrides import set_ai_override
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


async def _seed_platform_ai_routes(db_url: str, *, enc_key: str) -> None:
    from app.ai.providers import build_provider_key_aad

    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"p0_ai_adm_{uuid4().hex[:6]}",
                display_name="AI路由初始化管理员",
                email=f"p0_ai_{uuid4().hex[:6]}@example.com",
                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                password_change_required=False,
            )
            s.add(adm)
            await s.flush()
            s.add(PlatformAdmin(account_id=adm.id, status=PlatformAdminStatus.ENABLED))
            s.add(
                AiProvider(
                    provider_code=AiProviderCode.DEEPSEEK,
                    enabled=True,
                    api_key_ciphertext=box.encrypt(
                        "sk-test-p0-dummy-key-1234",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                    ),
                    key_last4="1234",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            model = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek Chat",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add(model)
            await s.flush()
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=model.id,
                        backup_model_id=None,
                        prompt_version="v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
    finally:
        await engine.dispose()


def test_m05_redaction_uuid_credentials_before_uuid_placeholder() -> None:
    """M-05 (SOL-03)：UUID 形态凭据与 sk-<UUID> 必须全部脱敏为 [凭据]，普通业务 request_id UUID 原样保留。"""
    sample = (
        "request_id=00000000-0000-4000-8000-013800138001 "
        "Authorization: Bearer 550e8400-e29b-41d4-a716-446655440000 "
        "api_key=aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee "
        "password: ffffffff-1111-4222-8333-444444444444 "
        "token_key=sk-11111111-2222-4333-8444-555555555555 "
        "dsn=postgresql+psycopg://svc:99999999-8888-4777-8666-555555555555@db.internal:5432/app"
    )
    redacted = redact_text(sample)
    assert "request_id=00000000-0000-4000-8000-013800138001" in redacted
    for secret_uuid in (
        "550e8400-e29b-41d4-a716-446655440000",
        "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "ffffffff-1111-4222-8333-444444444444",
        "11111111-2222-4333-8444-555555555555",
        "99999999-8888-4777-8666-555555555555",
    ):
        assert secret_uuid not in redacted


def test_m01_update_role_scope_widening_deny_stripping_and_self_field_ceiling(
    platform_admin_url: str,
) -> None:
    """M-01 (CARB-01)：分级管理员不得经 update_role 扩域至 all/其他部门、剥离角色级 deny 或越过本人字段上限。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        zl = sample.accounts["赵磊"]  # 赵磊原仅在 sales_2 持有 staff（phone=mask，无 export）
        sales_2 = tenant_a.departments["sales_2"]
        finance = tenant_a.departments["finance"]
        zl_emp_id = zl.employee_ids_by_tenant["A"]

        async def _prepare_roles() -> dict[str, UUID]:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                    t_sess.begin(),
                ):
                    # 授予赵磊在 sales_2 域上的角色编辑权（仅 sales_2，不含 export，手机号仅 mask）
                    graded_mgr = Role(
                        id=uuid4(),
                        code="sales2_role_editor",
                        name="销售二部角色管理员",
                        data_scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS.value,
                    )
                    t_sess.add(graded_mgr)
                    await t_sess.flush()
                    t_sess.add(RoleScopeDepartment(role_id=graded_mgr.id, department_id=sales_2))
                    for p_code in (ROLE_ROLE_READ, ROLE_ROLE_UPDATE, USER_EMPLOYEE_READ):
                        t_sess.add(RolePermission(role_id=graded_mgr.id, permission_code=p_code))
                    t_sess.add(
                        RoleFieldPolicy(
                            role_id=graded_mgr.id,
                            field_key=FIELD_EMPLOYEE_PHONE,
                            level=FieldPolicyLevel.MASK.value,
                        )
                    )
                    t_sess.add(
                        EmployeeRoleAssignment(
                            id=uuid4(),
                            employee_id=zl_emp_id,
                            role_id=graded_mgr.id,
                            department_id=sales_2,
                        )
                    )

                    # 待测角色 1：限定在 sales_2 的自定义角色（已分配给赵磊）
                    scoped_role = Role(
                        id=uuid4(),
                        code="sales2_scoped_custom",
                        name="销售二部专属角色",
                        data_scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS.value,
                    )
                    t_sess.add(scoped_role)
                    await t_sess.flush()
                    t_sess.add(RoleScopeDepartment(role_id=scoped_role.id, department_id=sales_2))
                    t_sess.add(RolePermission(role_id=scoped_role.id, permission_code=USER_EMPLOYEE_READ))
                    t_sess.add(
                        RoleFieldPolicy(
                            role_id=scoped_role.id,
                            field_key=FIELD_EMPLOYEE_PHONE,
                            level=FieldPolicyLevel.MASK.value,
                        )
                    )
                    t_sess.add(
                        RoleDenyRule(
                            role_id=scoped_role.id,
                            rule_type=TenantDenyRuleType.PERMISSION.value,
                            permission_code=USER_EMPLOYEE_EXPORT,
                        )
                    )
                    t_sess.add(
                        RoleDenyRule(
                            role_id=scoped_role.id,
                            rule_type=TenantDenyRuleType.FIELD.value,
                            field_key=FIELD_EMPLOYEE_PHONE,
                            denied_level=FieldPolicyLevel.PLAIN.value,
                        )
                    )
                    t_sess.add(
                        EmployeeRoleAssignment(
                            id=uuid4(),
                            employee_id=zl_emp_id,
                            role_id=scoped_role.id,
                            department_id=sales_2,
                        )
                    )

                    # 待测角色 2：未分配的 self 数据范围角色（初始 phone=mask）
                    self_role = Role(
                        id=uuid4(),
                        code="self_only_custom",
                        name="仅本人角色",
                        data_scope_type=TenantDataScopeType.SELF.value,
                    )
                    t_sess.add(self_role)
                    await t_sess.flush()
                    t_sess.add(RolePermission(role_id=self_role.id, permission_code=USER_EMPLOYEE_READ))
                    t_sess.add(
                        RoleFieldPolicy(
                            role_id=self_role.id,
                            field_key=FIELD_EMPLOYEE_PHONE,
                            level=FieldPolicyLevel.MASK.value,
                        )
                    )

                    # 待测角色 3：财务部角色（赵磊无权管理）
                    fin_role = Role(
                        id=uuid4(),
                        code="finance_scoped_custom",
                        name="财务部专属角色",
                        data_scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS.value,
                    )
                    t_sess.add(fin_role)
                    await t_sess.flush()
                    t_sess.add(RoleScopeDepartment(role_id=fin_role.id, department_id=finance))
                    t_sess.add(RolePermission(role_id=fin_role.id, permission_code=USER_EMPLOYEE_READ))

                    return {
                        "scoped_role": scoped_role.id,
                        "self_role": self_role.id,
                        "fin_role": fin_role.id,
                    }
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()

        role_ids = asyncio.run(_prepare_roles())

        # 单元级验证：ensure_within_operator 无锚点 covers_self 分支拦截 employee.phone=plain 提权
        async def _verify_unit_self_field_guard() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                ):
                    plan = (await p_sess.execute(select(Plan).where(Plan.id == sample.plan_id))).scalar_one()
                    plan_perms = frozenset(plan.permission_codes)
                    grants = await load_tenant_grants(
                        t_sess,
                        tenant_id=tenant_a.tenant_id,
                        employee_id=zl_emp_id,
                        plan_permissions=plan_perms,
                        fresh=True,
                    )
                    zl_ctx = TenantContext(
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=zl.account_id,
                        employee_id=zl_emp_id,
                        session_id=None,
                        session_version=1,
                        plan_permissions=plan_perms,
                        request_id="test-m01-unit",
                        grants=grants,
                    )
                    with pytest.raises(AppError) as exc_info:
                        await ensure_within_operator(
                            zl_ctx,
                            t_sess,
                            ProposedGrant(
                                permission_codes=frozenset({USER_EMPLOYEE_READ}),
                                field_levels={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
                                covers_self=True,
                            ),
                            commit_on_deny=False,
                        )
                    assert exc_info.value.code is ErrorCode.GRANT_EXCEEDS_OPERATOR
                    assert exc_info.value.detail == {"field_key": FIELD_EMPLOYEE_PHONE}
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()

        asyncio.run(_verify_unit_self_field_guard())

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                zl_tok = _login_tenant(
                    client,
                    username=zl.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) 扩大 data_scope 为 all（不新增权限码、不改字段等级）-> 403 GRANT_EXCEEDS_OPERATOR
                r_widen_all = client.put(
                    f"/api/v1/tenant/roles/{role_ids['scoped_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "尝试扩域为全租户",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "all", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "deny_permission_codes": [USER_EMPLOYEE_EXPORT],
                        "field_denies": [{"field_key": FIELD_EMPLOYEE_PHONE, "denied_level": "plain"}],
                        "version": 1,
                    },
                )
                assert r_widen_all.status_code == 403, r_widen_all.text
                assert r_widen_all.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR.value

                # 2) 扩大 custom_departments 加入无权限的 finance -> 403 GRANT_EXCEEDS_OPERATOR
                r_widen_fin = client.put(
                    f"/api/v1/tenant/roles/{role_ids['scoped_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "尝试并入财务部",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {
                            "type": "custom_departments",
                            "department_ids": [str(sales_2), str(finance)],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "deny_permission_codes": [USER_EMPLOYEE_EXPORT],
                        "field_denies": [{"field_key": FIELD_EMPLOYEE_PHONE, "denied_level": "plain"}],
                        "version": 1,
                    },
                )
                assert r_widen_fin.status_code == 403, r_widen_fin.text
                assert r_widen_fin.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR.value

                # 3) 剥离角色级 deny_permission_codes（操作人不持有 user:employee:export）-> 403 GRANT_EXCEEDS_OPERATOR
                r_strip_perm_deny = client.put(
                    f"/api/v1/tenant/roles/{role_ids['scoped_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "尝试剥离功能拒绝",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "custom_departments", "department_ids": [str(sales_2)]},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "deny_permission_codes": [],
                        "field_denies": [{"field_key": FIELD_EMPLOYEE_PHONE, "denied_level": "plain"}],
                        "version": 1,
                    },
                )
                assert r_strip_perm_deny.status_code == 403, r_strip_perm_deny.text
                assert r_strip_perm_deny.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR.value

                # 4) 剥离角色级 field_denies（操作人仅持 mask 不持 plain）-> 403 GRANT_EXCEEDS_OPERATOR
                r_strip_field_deny = client.put(
                    f"/api/v1/tenant/roles/{role_ids['scoped_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "尝试剥离字段拒绝",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "custom_departments", "department_ids": [str(sales_2)]},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "deny_permission_codes": [USER_EMPLOYEE_EXPORT],
                        "field_denies": [],
                        "version": 1,
                    },
                )
                assert r_strip_field_deny.status_code == 403, r_strip_field_deny.text
                assert r_strip_field_deny.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR.value

                # 5) self 范围角色把手机号从 mask 提权为 plain -> 403 GRANT_EXCEEDS_OPERATOR
                r_self_plain = client.put(
                    f"/api/v1/tenant/roles/{role_ids['self_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "仅本人明文提权尝试",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "self", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "plain"}],
                        "version": 1,
                    },
                )
                assert r_self_plain.status_code == 403, r_self_plain.text
                assert r_self_plain.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR.value

                # 6) 尝试修改外域财务部角色名称 -> 403 PERMISSION_DENIED
                r_edit_fin = client.put(
                    f"/api/v1/tenant/roles/{role_ids['fin_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "篡改财务部角色",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "custom_departments", "department_ids": [str(finance)]},
                        "field_policies": [],
                        "version": 1,
                    },
                )
                assert r_edit_fin.status_code == 403
                assert r_edit_fin.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 7) 在本人合法范围内仅更新角色名称（未扩域、未剥离 deny）-> 200 正常放行
                r_valid_rename = client.put(
                    f"/api/v1/tenant/roles/{role_ids['scoped_role']}",
                    headers=_auth(zl_tok),
                    json={
                        "name": "销售二部专属角色（改名）",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "custom_departments", "department_ids": [str(sales_2)]},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "deny_permission_codes": [USER_EMPLOYEE_EXPORT],
                        "field_denies": [{"field_key": FIELD_EMPLOYEE_PHONE, "denied_level": "plain"}],
                        "version": 1,
                    },
                )
                assert r_valid_rename.status_code == 200, r_valid_rename.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m02_announcement_target_options_and_ai_form_fill_scope_filtering(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-02 (CARB-02)：公告 target-options 与 AI form-fill 按 scope_filter/成员状态/显式 deny 裁剪，保留全租户投递。"""
    storage_root = (tmp_path / "m02_storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    enc_key = generate_encryption_key()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        asyncio.run(_seed_platform_ai_routes(p_url, enc_key=enc_key))
        tenant_a = sample.tenants["A"]
        zl = sample.accounts["赵磊"]  # 仅在 sales_2 有 staff（含 user:employee:read）
        wf = sample.accounts["王芳"]
        sales_2 = tenant_a.departments["sales_2"]
        finance = tenant_a.departments["finance"]
        zl_emp_id = zl.employee_ids_by_tenant["A"]
        wf_emp_id = wf.employee_ids_by_tenant["A"]
        r3_emp_id = tenant_a.records["R3"]  # 财务部员工

        async def _grant_zl_scoped_publisher(*, add_denies: bool = False, cache: object | None = None) -> None:
            from app.auth.policy_cache import GrantsCache

            typed_cache = cache if isinstance(cache, GrantsCache) else None
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=typed_cache) as pub,
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                    t_sess.begin(),
                ):
                    if not add_denies:
                        pub_role = Role(
                            id=uuid4(),
                            code="sales2_ann_pub",
                            name="销售二部公告员",
                            data_scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS.value,
                        )
                        t_sess.add(pub_role)
                        await t_sess.flush()
                        t_sess.add(RoleScopeDepartment(role_id=pub_role.id, department_id=sales_2))
                        for p_code in (
                            ANNOUNCEMENT_ITEM_READ,
                            ANNOUNCEMENT_DRAFT_EDIT,
                            ANNOUNCEMENT_ITEM_PUBLISH,
                            ORG_DEPARTMENT_READ,
                            AI_ASSISTANT_USE,
                        ):
                            t_sess.add(RolePermission(role_id=pub_role.id, permission_code=p_code))
                        t_sess.add(
                            EmployeeRoleAssignment(
                                id=uuid4(),
                                employee_id=zl_emp_id,
                                role_id=pub_role.id,
                                department_id=sales_2,
                            )
                        )
                    else:
                        for denied_code in (USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ):
                            t_sess.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=zl_emp_id,
                                    department_id=sales_2,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=denied_code,
                                )
                            )
                        await bump_policy_version(t_sess, tenant_id=tenant_a.tenant_id, publisher=pub)
                if not add_denies:
                    # 将 R2 对应成员关系停用，验证 target-options 过滤非 ACTIVE 成员
                    r2_emp_id = tenant_a.records["R2"]
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                    ):
                        r2_acc_id = (
                            await t_sess.execute(select(Employee.account_id).where(Employee.id == r2_emp_id))
                        ).scalar_one()
                    async with factory() as p_sess, p_sess.begin():
                        mem = (
                            await p_sess.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == r2_acc_id,
                                )
                            )
                        ).scalar_one()
                        mem.status = TenantMembershipStatus.DISABLED
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()

        asyncio.run(_grant_zl_scoped_publisher(add_denies=False))

        captured_egress_payloads: list[dict[str, object]] = []

        def _form_fill_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for msg in messages:
                if isinstance(msg, ModelRequest):
                    for part in msg.parts:
                        if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                            stripped = part.content.strip()
                            if stripped.startswith("{"):
                                captured_egress_payloads.append(json.loads(stripped))
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(content="")])
            out_tool = info.output_tools[0]
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=out_tool.name,
                        args=json.dumps(
                            {
                                "title": "销售二部例会",
                                "department_names": ["销售二部", "财务部", str(finance)],
                                "role_names": ["部门经理"],
                                "group_names": [],
                                "unresolved": [],
                            },
                            ensure_ascii=False,
                        ),
                        tool_call_id="tc_m02_ff",
                    )
                ]
            )

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, lambda _target, _timeout: (FunctionModel(_form_fill_fn), None))
        try:
            with TestClient(app, base_url="https://testserver") as client:
                zl_tok = _login_tenant(
                    client,
                    username=zl.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) target-options 按域裁剪：仅见销售二部且排除已停用成员 R2；无 role/group 读取权返回空列表
                r_emps = client.get("/api/v1/tenant/announcements/target-options?type=employee", headers=_auth(zl_tok))
                assert r_emps.status_code == 200
                emp_ids = {item["id"] for item in r_emps.json()["items"]}
                assert str(zl_emp_id) in emp_ids
                assert str(r3_emp_id) not in emp_ids
                assert str(wf_emp_id) not in emp_ids
                assert str(tenant_a.records["R2"]) not in emp_ids

                r_depts = client.get(
                    "/api/v1/tenant/announcements/target-options?type=department", headers=_auth(zl_tok)
                )
                assert r_depts.status_code == 200
                assert [item["id"] for item in r_depts.json()["items"]] == [str(sales_2)]

                r_roles = client.get("/api/v1/tenant/announcements/target-options?type=role", headers=_auth(zl_tok))
                assert r_roles.status_code == 200
                assert r_roles.json()["items"] == []

                r_groups = client.get("/api/v1/tenant/announcements/target-options?type=group", headers=_auth(zl_tok))
                assert r_groups.status_code == 200
                assert r_groups.json()["items"] == []

                # 2) AI form-fill 外发载荷仅含销售二部，不含财务部、不含角色与用户组；外域部门写入 unresolved
                r_ff = client.post(
                    "/api/v1/tenant/ai/form-fill",
                    headers=_auth(zl_tok),
                    json={"form_key": "announcements.edit", "input": "给销售二部和财务部发例会通知"},
                )
                assert r_ff.status_code == 200, r_ff.text
                assert len(captured_egress_payloads) == 1
                egress_opts = captured_egress_payloads[0]["available_options"]
                assert isinstance(egress_opts, dict)
                assert [d["id"] for d in egress_opts["departments"]] == [str(sales_2)]
                assert egress_opts["roles"] == []
                assert egress_opts["groups"] == []
                ff_targets = r_ff.json()["values"]["targets"]
                assert [d["department_id"] for d in ff_targets["departments"]] == [str(sales_2)]
                assert ff_targets["roles"] == []
                assert any("财务部" in item for item in r_ff.json()["unresolved"])

                # 3) 对称校验新建草稿目标：直绑财务部或员工被拒（422），但全租户投递 targets={"all": True} 保留
                r_bind_fin = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zl_tok),
                    json={
                        "title": "越域绑定部门",
                        "level": "normal",
                        "targets": {"departments": [{"department_id": str(finance), "include_descendants": True}]},
                    },
                )
                assert r_bind_fin.status_code == 422
                assert r_bind_fin.json()["detail"]["fields"][0]["code"] == "announcement_target_not_visible"

                r_bind_r3 = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zl_tok),
                    json={
                        "title": "越域绑定员工",
                        "level": "normal",
                        "targets": {"employees": [str(r3_emp_id)]},
                    },
                )
                assert r_bind_r3.status_code == 422
                assert r_bind_r3.json()["detail"]["fields"][0]["code"] == "announcement_target_not_visible"

                r_whole_tenant = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zl_tok),
                    json={"title": "合法全租户公告草稿", "level": "normal", "targets": {"all": True}},
                )
                assert r_whole_tenant.status_code == 200, r_whole_tenant.text

                # 4) 增加显式 deny(user:employee:read / org:department:read) 后，target-options 立即返回空列表
                asyncio.run(_grant_zl_scoped_publisher(add_denies=True, cache=app.state.policy_runtime.cache))
                zl_tok_after_deny = _login_tenant(
                    client,
                    username=zl.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                assert (
                    client.get(
                        "/api/v1/tenant/announcements/target-options?type=employee",
                        headers=_auth(zl_tok_after_deny),
                    ).json()["items"]
                    == []
                )
                assert (
                    client.get(
                        "/api/v1/tenant/announcements/target-options?type=department",
                        headers=_auth(zl_tok_after_deny),
                    ).json()["items"]
                    == []
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m03_restore_staging_namespace_isolation_protects_acme_restoring_tenant(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-03 (SOL-01)：恢复租户 acme 时暂存库与保留库完全脱离 tenant_* 命名域，绝不触碰合法租户 acme__restoring。"""
    dump_dir = (tmp_path / "m03_dumps").resolve()
    dump_dir.mkdir(parents=True, exist_ok=True)
    storage_root = (tmp_path / "m03_storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        bind_migration_database_url(p_url)
        sample = asyncio.run(build_golden_sample(p_url))
        created_extra_dbs: list[str] = []

        async def _provision_two_colliding_tenants() -> tuple[UUID, UUID, UUID]:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            acme_id = uuid4()
            neighbor_id = uuid4()
            try:
                for tid, code, name in (
                    (acme_id, "acme", "恢复目标租户 Acme"),
                    (neighbor_id, "acme__restoring", "撞名相邻租户 Acme Restoring"),
                ):
                    db_name = tenant_database_name(code)
                    created_extra_dbs.append(db_name)
                    async with factory() as p_sess, p_sess.begin():
                        p_sess.add(
                            Tenant(
                                id=tid,
                                code=code,
                                name=name,
                                database_name=db_name,
                                plan_id=sample.plan_id,
                                initiated_by_account_id=sample.tenants["A"].initial_admin_account_id,
                            )
                        )
                    await create_tenant_database(
                        p_url,
                        tenant_id=tid,
                        tenant_code=code,
                        database_name=db_name,
                        platform_url=p_url,
                    )
                    await migrate_tenant(
                        tid,
                        platform_engine=engine,
                        migration_database_url=p_url,
                        allow_provisioning=True,
                    )
                    async with factory() as p_sess, p_sess.begin():
                        t_row = await p_sess.get(Tenant, tid)
                        assert t_row is not None
                        t_row.lifecycle_status = TenantLifecycleStatus.READY

                # 在两个租户库分别写入可区分根部门数据
                acme_root_id = uuid4()
                async with factory() as p_sess:
                    async with (
                        open_tenant_provisioning_session(acme_id, platform_session=p_sess) as t_acme,
                        t_acme.begin(),
                    ):
                        t_acme.add(Department(id=acme_root_id, name="ACME_SNAP_BEFORE", sort_order=1))
                    async with (
                        open_tenant_provisioning_session(neighbor_id, platform_session=p_sess) as t_nb,
                        t_nb.begin(),
                    ):
                        t_nb.add(Department(id=uuid4(), name="NEIGHBOR_MUST_SURVIVE", sort_order=1))
                return acme_id, neighbor_id, acme_root_id
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()

        try:
            acme_id, neighbor_id, acme_root_id = asyncio.run(_provision_two_colliding_tenants())
            dump_path = dump_dir / "tenant_acme.dump"
            dump_database(
                p_url,
                database_name="tenant_acme",
                output_path=dump_path,
                tenant_id=acme_id,
                tenant_code="acme",
            )

            # 修改 acme 现网数据，随后执行 11 步恢复验证回滚至快照点且 acme__restoring 毫发无损
            async def _mutate_acme_after_backup() -> None:
                engine = create_platform_engine(p_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with (
                        factory() as p_sess,
                        open_tenant_provisioning_session(acme_id, platform_session=p_sess) as t_acme,
                        t_acme.begin(),
                    ):
                        t_acme.add(
                            Department(id=uuid4(), parent_id=acme_root_id, name="ACME_AFTER_BACKUP", sort_order=2)
                        )
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            asyncio.run(_mutate_acme_after_backup())

            res = asyncio.run(
                run_tenant_restore(
                    platform_database_url=p_url,
                    migration_database_url=p_url,
                    file_storage_root=storage_root,
                    tenant_code="acme",
                    dump_path=dump_path,
                )
            )
            assert res.preserved_database_name == tenant_restore_preserved_database_name(res.run_id)
            assert not res.preserved_database_name.startswith("tenant_")
            assert len(res.preserved_database_name.encode("utf-8")) <= 63
            assert not tenant_restore_staging_database_name(res.run_id).startswith("tenant_")
            created_extra_dbs.append(res.preserved_database_name)

            # 验证相邻租户 tenant_acme__restoring 数据与 COMMENT 完全未受任何触碰
            async def _verify_both_tenants_after_restore() -> None:
                engine = create_platform_engine(p_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as p_sess:
                        async with open_tenant_session(neighbor_id, platform_session=p_sess) as t_nb:
                            nb_names = set((await t_nb.execute(select(Department.name))).scalars().all())
                            assert nb_names == {"NEIGHBOR_MUST_SURVIVE"}
                        async with open_tenant_session(acme_id, platform_session=p_sess) as t_acme:
                            acme_names = set((await t_acme.execute(select(Department.name))).scalars().all())
                            assert acme_names == {"ACME_SNAP_BEFORE"}
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            asyncio.run(_verify_both_tenants_after_restore())

            # 验证身份标记不匹配时：recreate_if_exists 与 drop_preserved_database_checked 均 Fail-Fast 拒绝删库
            with pytest.raises(BackupToolError, match="库身份标记不匹配"):
                restore_dump_into_new_database(
                    p_url,
                    target_database_name="tenant_acme__restoring",
                    dump_path=dump_path,
                    identity_comment=tenant_restore_staging_marker(acme_id, res.run_id),
                    expected_existing_comment=tenant_restore_staging_marker(acme_id, res.run_id),
                    recreate_if_exists=True,
                )
            with pytest.raises(BackupToolError, match="库身份标记不匹配"):
                drop_preserved_database_checked(
                    p_url,
                    database_name=res.preserved_database_name,
                    expected_comment=tenant_identity_marker(neighbor_id),
                )

            cleanup_res = asyncio.run(
                run_tenant_restore_cleanup(
                    platform_database_url=p_url,
                    migration_database_url=p_url,
                    run_id=res.run_id,
                )
            )
            assert cleanup_res.dropped is True
            created_extra_dbs.remove(res.preserved_database_name)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    for db_n in created_extra_dbs:
                        conn.execute(
                            text(
                                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                "WHERE datname = :d AND pid <> pg_backend_pid()"
                            ),
                            {"d": db_n},
                        )
                        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_n}"'))
            finally:
                admin_eng.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_m04_multimodal_file_ui_part_and_non_string_egress_fail_closed(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-04 (SOL-02)：入站拒绝 FileUIPart/DataUIPart/providerMetadata（422，零上游调用），出站网关拒绝非字符串序列。"""
    # 1) 出站网关单元防线：序列中混入 BinaryContent 或 ImageUrl 必须 Fail-Closed 抛 ValueError
    with pytest.raises(ValueError, match="拒绝非纯文本用户消息部件"):
        filter_for_egress(
            AiScene.ASSISTANT_CHAT,
            [
                ModelRequest(
                    parts=[UserPromptPart(content=["合法文本", BinaryContent(data=b"secret", media_type="image/png")])]
                )
            ],
        )
    with pytest.raises(ValueError, match="拒绝非纯文本用户消息部件"):
        filter_for_egress(
            AiScene.ASSISTANT_CHAT,
            [ModelRequest(parts=[UserPromptPart(content=["合法文本", ImageUrl(url="https://evil.example/x.png")])])],
        )

    # 2) 入站对话接口防线：混带合法 TextUIPart + FileUIPart / DataUIPart / providerMetadata 均在进模型前返回 422
    storage_root = (tmp_path / "m04_storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    enc_key = generate_encryption_key()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        asyncio.run(_seed_platform_ai_routes(p_url, enc_key=enc_key))
        tenant_a = sample.tenants["A"]
        provider_invocations: list[list[ModelMessage]] = []

        def _chat_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            provider_invocations.append(list(messages))
            return ModelResponse(parts=[TextPart(content="纯文本正常回复")])

        async def _chat_stream(messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
            provider_invocations.append(list(messages))
            yield "纯文本正常回复"

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)
        set_ai_override(
            app,
            get_ai_inner_model_builder,
            lambda _target, _timeout: (
                FunctionModel(function=_chat_fn, stream_function=_chat_stream),
                None,
            ),
        )
        try:
            with TestClient(app, base_url="https://testserver") as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                conv_id = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()[
                    "conversation_id"
                ]

                # 含合法 TextUIPart + FileUIPart -> 422 且模型调用次数为 0
                r_file = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                    headers=_auth(adm_tok),
                    json={
                        "messages": [
                            {
                                "id": "msg_mm_1",
                                "role": "user",
                                "parts": [
                                    {"type": "text", "text": "请帮我读取这张图"},
                                    {
                                        "type": "file",
                                        "mediaType": "image/png",
                                        "url": "data:image/png;base64,iVBORw0KGgo=",
                                    },
                                ],
                            }
                        ]
                    },
                )
                assert r_file.status_code == 422, r_file.text
                assert r_file.json()["detail"]["fields"][0]["code"] == "unsupported_message_part"
                assert len(provider_invocations) == 0

                # 含 DataUIPart -> 422
                r_data = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                    headers=_auth(adm_tok),
                    json={
                        "messages": [
                            {
                                "id": "msg_data_1",
                                "role": "user",
                                "parts": [
                                    {"type": "text", "text": "正常问题"},
                                    {"type": "data-custom", "data": {"raw_secret": "13812345678"}},
                                ],
                            }
                        ]
                    },
                )
                assert r_data.status_code == 422
                assert len(provider_invocations) == 0

                # 含伪造 providerMetadata -> 422
                r_meta = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                    headers=_auth(adm_tok),
                    json={
                        "messages": [
                            {
                                "id": "msg_meta_1",
                                "role": "user",
                                "parts": [
                                    {
                                        "type": "text",
                                        "text": "正常问题",
                                        "providerMetadata": {"openai": {"structured_content": "bypass"}},
                                    }
                                ],
                            }
                        ]
                    },
                )
                assert r_meta.status_code == 422
                assert r_meta.json()["detail"]["fields"][0]["code"] == "unsupported_message_metadata"
                assert len(provider_invocations) == 0

                # 纯文本消息 -> 200 正常送达模型
                r_ok = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                    headers=_auth(adm_tok),
                    json={
                        "messages": [
                            {
                                "id": "msg_clean_1",
                                "role": "user",
                                "parts": [{"type": "text", "text": "纯文本提问 13800138001"}],
                            }
                        ]
                    },
                )
                assert r_ok.status_code == 200, r_ok.text
                assert len(provider_invocations) == 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
