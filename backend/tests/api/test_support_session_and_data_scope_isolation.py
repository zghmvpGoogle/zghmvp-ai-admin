"""排障会话公告只读、文件与任务数据范围、对象授权与排障授权刷新裁剪的越权回归测试。

模块级夹具在一份黄金样本上一次性准备公告、文件、任务与仅限 sales_2 的只读排障授权；
各用例只读该世界，互不修改状态。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import (
    SupportGrantSpec,
    TenantContext,
    TenantGrants,
    allowed_domains,
    field_level,
    has_permission_anywhere,
    refresh_tenant_grants,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.object_access import (
    ObjectGrantObjectType,
    check_object_access,
    list_granted_object_ids,
)
from app.auth.permission_engine import build_support_subject_grants
from app.auth.permissions import (
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_READ,
    FILE_ITEM_READ,
    ORG_DEPARTMENT_READ,
    TASK_ITEM_READ,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_loader import load_raw_grants
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.task_types import TaskStatus, TaskVisibility
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import TenantMembership
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileCategory, FileStatus, StoredFile
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    Role,
    RolePermission,
    TenantDataScopeType,
)
from app.main import create_app
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import AnnouncementPublishPayload
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenTenantSample,
    build_golden_sample,
    cleanup_golden_sample,
)

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)
_ALL_FILE_NAMES = frozenset({"sys-report.xlsx", "root-admin.pdf", "sales2-zl.pdf", "finance-r3.pdf", "sales1-r1.pdf"})
_ALL_TASK_TITLES = frozenset(
    {"系统无归属导出", "总部管理员导出", "销售二部赵磊导出", "财务部甲三导出", "销售一部甲一导出"}
)
# 底层排障上下文的套餐权限：比排障授权多出编辑类权限，用来证明刷新后仍被裁剪到授权清单
_SUPPORT_PLAN_PERMISSIONS = frozenset(
    {
        USER_EMPLOYEE_READ,
        USER_EMPLOYEE_EDIT,
        ANNOUNCEMENT_ITEM_READ,
        ANNOUNCEMENT_DRAFT_EDIT,
        FILE_ITEM_READ,
        TASK_ITEM_READ,
    }
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _enter_support_session(client: TestClient, *, username: str, password: str, grant_id: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_sup = client.post(
        "/api/v1/session/support",
        headers=_auth(pending),
        json={"grant_id": grant_id},
    )
    assert r_sup.status_code == 200, r_sup.text
    return str(r_sup.json()["access_token"])


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name="排障回归平台管理员",
                email=f"{username}@example.com",
                password_hash=hash_password(password),
                status=PlatformAccountStatus.ACTIVE,
                password_change_required=False,
            )
            sess.add(acc)
            await sess.flush()
            sess.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
            return acc.id
    finally:
        await engine.dispose()


@dataclass(frozen=True, slots=True)
class _ScopeWorld:
    db_url: str
    tenant_a: GoldenTenantSample
    client: TestClient
    sup_client: TestClient
    admin_tok: str
    zhao_tok: str
    r1_tok: str
    sup_tok: str
    plat_admin_id: UUID
    admin_emp_id: UUID
    r3_emp_id: UUID
    grant_id: UUID
    admin_draft_id: str
    admin_draft_img: str
    collab_draft_id: str
    sales2_ann_id: str
    sales2_v1_id: UUID
    zl_v1_img: str
    zl_v2_draft_img: str
    zl_staged_only_img: str
    fin_ann_id: str
    fin_v1_id: UUID


async def _seed_roles_files_and_tasks(
    db_url: str,
    tenant_a: GoldenTenantSample,
    *,
    zhao_account_id: UUID,
    zl_emp_id: UUID,
) -> tuple[str, str, UUID]:
    """准备三类角色与文件/任务样本，返回 (R1 用户名, R3 用户名, root 管理员员工 ID)。

    1) 赵磊（sales_2）：本部门文件/任务只读 + 公告草稿/发布权限
    2) R3（finance）：公告草稿/发布权限（构造跨部门草稿、协作者草稿与跨部门正式公告）
    3) R1（sales_1）：挂载在 root 上的 @self 文件/任务角色（不见系统文件也不见同事记录）
    """
    root_dept = tenant_a.departments["root"]
    sales_2_dept = tenant_a.departments["sales_2"]
    finance_dept = tenant_a.departments["finance"]
    r1_emp_id = tenant_a.records["R1"]
    r3_emp_id = tenant_a.records["R3"]
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    try:
        async with factory() as p_sess:
            r1_acc_uname = str(
                (
                    await p_sess.execute(
                        select(PlatformAccount.username)
                        .join(TenantMembership, TenantMembership.account_id == PlatformAccount.id)
                        .where(
                            TenantMembership.tenant_id == tenant_a.tenant_id,
                            PlatformAccount.display_name == "员工记录_R1",
                        )
                    )
                ).scalar_one()
            )
            r3_acc_row = (
                await p_sess.execute(
                    select(PlatformAccount.id, PlatformAccount.username)
                    .join(TenantMembership, TenantMembership.account_id == PlatformAccount.id)
                    .where(
                        TenantMembership.tenant_id == tenant_a.tenant_id,
                        PlatformAccount.display_name == "员工记录_R3",
                    )
                )
            ).one()
            r3_acc_id, r3_acc_uname = UUID(str(r3_acc_row[0])), str(r3_acc_row[1])

        async with (
            factory() as p_sess,
            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
            t_sess.begin(),
        ):
            admin_emp_id = (
                await t_sess.execute(
                    select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                )
            ).scalar_one()

            role_dept_ft = Role(
                id=uuid4(),
                code="pack1_dept_ft_ann",
                name="本部门文件任务与公告员",
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
            )
            role_fin_ann = Role(
                id=uuid4(),
                code="pack1_fin_ann",
                name="财务公告发布员",
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
            )
            role_self_ft = Role(
                id=uuid4(),
                code="pack1_self_ft",
                name="仅本人文件任务查看员",
                data_scope_type=TenantDataScopeType.SELF.value,
            )
            t_sess.add_all([role_dept_ft, role_fin_ann, role_self_ft])
            await t_sess.flush()

            for perm in (
                FILE_ITEM_READ,
                TASK_ITEM_READ,
                ORG_DEPARTMENT_READ,
                ANNOUNCEMENT_ITEM_READ,
                ANNOUNCEMENT_DRAFT_EDIT,
                ANNOUNCEMENT_ITEM_PUBLISH,
            ):
                t_sess.add(RolePermission(role_id=role_dept_ft.id, permission_code=perm))
            for perm in (
                ORG_DEPARTMENT_READ,
                ANNOUNCEMENT_ITEM_READ,
                ANNOUNCEMENT_DRAFT_EDIT,
                ANNOUNCEMENT_ITEM_PUBLISH,
            ):
                t_sess.add(RolePermission(role_id=role_fin_ann.id, permission_code=perm))
            for perm in (FILE_ITEM_READ, TASK_ITEM_READ):
                t_sess.add(RolePermission(role_id=role_self_ft.id, permission_code=perm))

            t_sess.add_all(
                [
                    EmployeeRoleAssignment(
                        id=uuid4(), employee_id=zl_emp_id, role_id=role_dept_ft.id, department_id=sales_2_dept
                    ),
                    EmployeeRoleAssignment(
                        id=uuid4(), employee_id=r3_emp_id, role_id=role_fin_ann.id, department_id=finance_dept
                    ),
                    EmployeeRoleAssignment(
                        id=uuid4(), employee_id=r1_emp_id, role_id=role_self_ft.id, department_id=root_dept
                    ),
                ]
            )

            # 文件样本：系统无归属、root 管理员、sales_2 赵磊、finance 甲三、sales_1 甲一
            for fname, owner_acc, owner_emp in (
                ("sys-report.xlsx", tenant_a.initial_admin_account_id, None),
                ("root-admin.pdf", tenant_a.initial_admin_account_id, admin_emp_id),
                ("sales2-zl.pdf", zhao_account_id, zl_emp_id),
                ("finance-r3.pdf", r3_acc_id, r3_emp_id),
                ("sales1-r1.pdf", tenant_a.initial_admin_account_id, r1_emp_id),
            ):
                fid = uuid4()
                t_sess.add(
                    StoredFile(
                        id=fid,
                        category=FileCategory.EXPORT.value,
                        status=FileStatus.STAGED.value,
                        owner_account_id=owner_acc,
                        owner_employee_id=owner_emp,
                        original_name=fname,
                        extension=fname.rsplit(".", 1)[1],
                        mime_type="application/octet-stream",
                        size_bytes=128,
                        sha256="a" * 64,
                        storage_key=f"tenants/{tenant_a.tenant_id}/export/2026/12/{fid}",
                    )
                )
        # 任务样本：系统无归属导出、root 管理员导出、sales_2 赵磊导出、finance 甲三导出、sales_1 甲一导出
        async with factory() as p_sess, p_sess.begin():
            for title, init_acc, init_emp in (
                ("系统无归属导出", None, None),
                ("总部管理员导出", tenant_a.initial_admin_account_id, admin_emp_id),
                ("销售二部赵磊导出", zhao_account_id, zl_emp_id),
                ("财务部甲三导出", r3_acc_id, r3_emp_id),
                ("销售一部甲一导出", tenant_a.initial_admin_account_id, r1_emp_id),
            ):
                p_sess.add(
                    TaskDispatch(
                        tenant_id=tenant_a.tenant_id,
                        business_op_id=uuid4(),
                        task_name="exports.generate_task",
                        kind="exports.generate",
                        title=title,
                        visibility=TaskVisibility.LISTED.value,
                        initiator_account_id=init_acc,
                        initiator_employee_id=init_emp,
                        status=TaskStatus.QUEUED.value,
                    )
                )
        return r1_acc_uname, r3_acc_uname, admin_emp_id
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


async def _activate_published_versions(db_url: str, tenant_id: UUID, version_ids: tuple[UUID, ...]) -> None:
    import_task_modules()
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    try:
        await relay_tenant_outbox(tenant_id, factory, engine_pool=local_pool)
        for vid in version_ids:
            await announcements_service.execute_tenant_publish_task(
                factory,
                payload=AnnouncementPublishPayload(payload_version=1, tenant_id=tenant_id, version_id=vid),
                engine_pool=local_pool,
            )
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def _upload_inline_image(client: TestClient, token: str, name: str) -> str:
    r_upload = client.post(
        "/api/v1/tenant/announcements/assets",
        headers=_auth(token),
        data={"purpose": "inline_image"},
        files={"file": (name, _TINY_PNG, "image/png")},
    )
    assert r_upload.status_code == 200, r_upload.text
    return str(r_upload.json()["file_id"])


def _create_and_publish(client: TestClient, token: str, body: dict[str, object]) -> tuple[str, UUID]:
    r_create = client.post("/api/v1/tenant/announcements", headers=_auth(token), json=body)
    assert r_create.status_code == 200, r_create.text
    ann_id = str(r_create.json()["id"])
    r_pub = client.post(
        f"/api/v1/tenant/announcements/{ann_id}/publish",
        headers=_auth(token),
        json={"expected_version": 1},
    )
    assert r_pub.status_code == 200, r_pub.text
    return ann_id, UUID(r_pub.json()["version_id"])


@pytest.fixture(scope="module")
def scope_world(platform_admin_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_ScopeWorld]:
    storage_root = tmp_path_factory.mktemp("support-scope-storage").resolve()
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhao = sample.accounts["赵磊"]  # 主部门 sales_2
        sales_2_dept = tenant_a.departments["sales_2"]
        finance_dept = tenant_a.departments["finance"]
        r3_emp_id = tenant_a.records["R3"]  # 主部门 finance
        plat_uname = f"pack1_sup_{secrets.token_hex(3)}"
        try:
            plat_admin_id = asyncio.run(
                _create_platform_admin(db_url, username=plat_uname, password=GOLDEN_ACCOUNT_PASSWORD)
            )
            r1_uname, r3_uname, admin_emp_id = asyncio.run(
                _seed_roles_files_and_tasks(
                    db_url,
                    tenant_a,
                    zhao_account_id=zhao.account_id,
                    zl_emp_id=zhao.employee_ids_by_tenant["A"],
                )
            )
            app = create_app(settings=_build_settings(db_url, storage_root))
            with (
                TestClient(app, base_url="https://testserver") as client,
                TestClient(app, base_url="https://testserver") as sup_client,
            ):
                admin_tok, zhao_tok, r1_tok, r3_tok = (
                    _login_tenant(
                        client, username=uname, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                    )
                    for uname in (tenant_a.initial_admin_username, zhao.username, r1_uname, r3_uname)
                )

                # 1) 授权人（root 初始管理员）自有未发布私密草稿 + 绑定图片素材
                admin_draft_img = _upload_inline_image(client, admin_tok, "admin-draft.png")
                r_admin_draft = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={
                        "title": "管理员私密未发草稿",
                        "summary": "绝不可在排障会话暴露",
                        "content": {
                            "type": "doc",
                            "content": [{"type": "image", "attrs": {"fileId": admin_draft_img, "alt": "草稿图"}}],
                        },
                    },
                )
                assert r_admin_draft.status_code == 200, r_admin_draft.text
                admin_draft_id = str(r_admin_draft.json()["id"])

                # 2) R3（财务部）未发布草稿，并显式将授权人加为只读协作者
                r_collab_draft = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(r3_tok),
                    json={"title": "财务协作者私密草稿", "summary": "授权人被加为协作者但排障不可见"},
                )
                assert r_collab_draft.status_code == 200, r_collab_draft.text
                collab_draft_id = str(r_collab_draft.json()["id"])
                r_put_collab = client.put(
                    f"/api/v1/tenant/announcements/{collab_draft_id}/collaborators",
                    headers=_auth(r3_tok),
                    json={
                        "grants": [
                            {"grantee_type": "employee", "grantee_id": str(admin_emp_id), "access_level": "read"}
                        ]
                    },
                )
                assert r_put_collab.status_code == 200, r_put_collab.text

                # 3) 赵磊（sales_2）发布正式公告 V1；4) R3（finance）发布跨部门正式公告
                zl_v1_img = _upload_inline_image(client, zhao_tok, "sales2-v1.png")
                sales2_ann_id, sales2_v1_id = _create_and_publish(
                    client,
                    zhao_tok,
                    {
                        "title": "销售二部正式公告-V1",
                        "summary": "已发布版本摘要",
                        "level": "normal",
                        "enforced": False,
                        "targets": {
                            "departments": [{"department_id": str(sales_2_dept), "include_descendants": False}]
                        },
                        "content": {
                            "type": "doc",
                            "content": [{"type": "image", "attrs": {"fileId": zl_v1_img, "alt": "v1图"}}],
                        },
                    },
                )
                fin_ann_id, fin_v1_id = _create_and_publish(
                    client,
                    r3_tok,
                    {
                        "title": "财务部正式公告",
                        "level": "normal",
                        "enforced": False,
                        "targets": {
                            "departments": [{"department_id": str(finance_dept), "include_descendants": False}]
                        },
                    },
                )
                asyncio.run(_activate_published_versions(db_url, tenant_a.tenant_id, (sales2_v1_id, fin_v1_id)))

                # 赵磊在已发布公告上保存未发布的 V2 修订草稿 + 新草稿图片 + 一张未绑定暂存图
                zl_v2_draft_img = _upload_inline_image(client, zhao_tok, "sales2-v2-draft.png")
                zl_staged_only_img = _upload_inline_image(client, zhao_tok, "sales2-staged.png")
                cur_ver = client.get(f"/api/v1/tenant/announcements/{sales2_ann_id}", headers=_auth(zhao_tok)).json()[
                    "version"
                ]
                r_rev_patch = client.patch(
                    f"/api/v1/tenant/announcements/{sales2_ann_id}/draft",
                    headers=_auth(zhao_tok),
                    json={
                        "expected_version": cur_ver,
                        "title": "销售二部未发修订草稿-V2",
                        "summary": "未发修订摘要",
                        "content": {
                            "type": "doc",
                            "content": [
                                {"type": "image", "attrs": {"fileId": zl_v1_img, "alt": "v1图"}},
                                {"type": "image", "attrs": {"fileId": zl_v2_draft_img, "alt": "v2未发图"}},
                            ],
                        },
                    },
                )
                assert r_rev_patch.status_code == 200, r_rev_patch.text

                # 仅限 sales_2 部门的只读排障授权，并进入排障会话
                r_grant = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(admin_tok),
                    json={
                        "platform_admin_account_id": str(plat_admin_id),
                        "permission_codes": [
                            USER_EMPLOYEE_READ,
                            ANNOUNCEMENT_ITEM_READ,
                            FILE_ITEM_READ,
                            TASK_ITEM_READ,
                        ],
                        "department_ids": [str(sales_2_dept)],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "reason": "排查销售二部公告、文件与任务异常",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                grant_id = str(r_grant.json()["grant_id"])
                sup_tok = _enter_support_session(
                    sup_client, username=plat_uname, password=GOLDEN_ACCOUNT_PASSWORD, grant_id=grant_id
                )

                yield _ScopeWorld(
                    db_url=db_url,
                    tenant_a=tenant_a,
                    client=client,
                    sup_client=sup_client,
                    admin_tok=admin_tok,
                    zhao_tok=zhao_tok,
                    r1_tok=r1_tok,
                    sup_tok=sup_tok,
                    plat_admin_id=plat_admin_id,
                    admin_emp_id=admin_emp_id,
                    r3_emp_id=r3_emp_id,
                    grant_id=UUID(grant_id),
                    admin_draft_id=admin_draft_id,
                    admin_draft_img=admin_draft_img,
                    collab_draft_id=collab_draft_id,
                    sales2_ann_id=sales2_ann_id,
                    sales2_v1_id=sales2_v1_id,
                    zl_v1_img=zl_v1_img,
                    zl_v2_draft_img=zl_v2_draft_img,
                    zl_staged_only_img=zl_staged_only_img,
                    fin_ann_id=fin_ann_id,
                    fin_v1_id=fin_v1_id,
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ── 排障会话公告：只读已发布快照，绝不泄漏草稿与未发修订 ──


def test_support_session_announcement_list_shows_only_in_scope_published_snapshot(scope_world: _ScopeWorld) -> None:
    """列表仅含授权部门的已发布公告，标题/摘要取自最新已发布版本 V1，不暴露未发修订草稿 V2。"""
    w = scope_world
    r_list = w.sup_client.get("/api/v1/tenant/announcements", headers=_auth(w.sup_tok))
    assert r_list.status_code == 200, r_list.text
    items = r_list.json()["items"]
    assert [it["id"] for it in items] == [w.sales2_ann_id]
    assert items[0]["title"] == "销售二部正式公告-V1"
    assert items[0]["summary"] == "已发布版本摘要"

    r_drafts = w.sup_client.get("/api/v1/tenant/announcements?status=draft", headers=_auth(w.sup_tok))
    assert r_drafts.status_code == 200
    assert r_drafts.json()["total"] == 0
    assert r_drafts.json()["items"] == []


def test_support_session_reads_published_announcement_detail_versions_stats_and_assets_readonly(
    scope_world: _ScopeWorld,
) -> None:
    w = scope_world
    r_detail = w.sup_client.get(f"/api/v1/tenant/announcements/{w.sales2_ann_id}", headers=_auth(w.sup_tok))
    assert r_detail.status_code == 200, r_detail.text
    detail = r_detail.json()
    assert detail["title"] == "销售二部正式公告-V1"
    assert detail["can_edit"] is False
    assert detail["can_manage_collaborators"] is False
    assert detail["collaborators"] == []

    base = f"/api/v1/tenant/announcements/{w.sales2_ann_id}"
    for path in (
        f"{base}/versions/{w.sales2_v1_id}",
        f"{base}/versions/{w.sales2_v1_id}/stats",
        f"{base}/versions/{w.sales2_v1_id}/recipients",
        f"{base}/assets/{w.zl_v1_img}",
    ):
        r_read = w.sup_client.get(path, headers=_auth(w.sup_tok))
        assert r_read.status_code == 200, f"{path}: {r_read.status_code} {r_read.text}"


def test_support_session_never_sees_drafts_unpublished_assets_or_out_of_scope_announcements(
    scope_world: _ScopeWorld,
) -> None:
    """授权人草稿/素材、协作者草稿、未发修订素材、暂存素材与跨部门正式公告一律 404。"""
    w = scope_world
    for denied_path in (
        f"/api/v1/tenant/announcements/{w.admin_draft_id}",
        f"/api/v1/tenant/announcements/{w.admin_draft_id}/assets/{w.admin_draft_img}",
        f"/api/v1/tenant/announcements/{w.collab_draft_id}",
        f"/api/v1/tenant/announcements/{w.sales2_ann_id}/assets/{w.zl_v2_draft_img}",
        f"/api/v1/tenant/announcements/assets/staged/{w.zl_staged_only_img}",
        f"/api/v1/tenant/announcements/{w.fin_ann_id}",
        f"/api/v1/tenant/announcements/{w.fin_ann_id}/versions/{w.fin_v1_id}/stats",
    ):
        r_deny = w.sup_client.get(denied_path, headers=_auth(w.sup_tok))
        assert r_deny.status_code == 404, f"{denied_path} 应被拒绝为 404，实际 {r_deny.status_code}: {r_deny.text}"


# ── 文件与任务列表：遵守调用方部门 / @self / 排障会话数据范围 ──


def test_root_admin_lists_all_files_and_tasks_including_unowned_system_records(scope_world: _ScopeWorld) -> None:
    w = scope_world
    r_files = w.client.get("/api/v1/tenant/files", headers=_auth(w.admin_tok))
    assert r_files.status_code == 200, r_files.text
    assert _ALL_FILE_NAMES.issubset({it["original_name"] for it in r_files.json()["items"]})

    r_tasks = w.client.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(w.admin_tok))
    assert r_tasks.status_code == 200, r_tasks.text
    assert {it["title"] for it in r_tasks.json()["items"]} == _ALL_TASK_TITLES


@pytest.mark.parametrize("caller", ["sales_2 部门成员", "sales_2 排障会话"])
def test_department_member_and_support_session_list_only_department_files_and_tasks(
    scope_world: _ScopeWorld,
    caller: str,
) -> None:
    """仅见 sales_2 记录；系统无归属与跨部门记录隔离，显式按域外员工过滤也返回空。"""
    w = scope_world
    cli, tok = (w.client, w.zhao_tok) if caller == "sales_2 部门成员" else (w.sup_client, w.sup_tok)

    r_files = cli.get("/api/v1/tenant/files", headers=_auth(tok))
    assert r_files.status_code == 200, r_files.text
    fnames = {it["original_name"] for it in r_files.json()["items"]}
    assert "sales2-zl.pdf" in fnames
    assert fnames.isdisjoint(_ALL_FILE_NAMES - {"sales2-zl.pdf"}), f"越权看到域外文件: {fnames}"

    r_files_cross = cli.get(f"/api/v1/tenant/files?owner_employee_id={w.r3_emp_id}", headers=_auth(tok))
    assert r_files_cross.status_code == 200
    assert r_files_cross.json()["total"] == 0

    r_tasks = cli.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(tok))
    assert r_tasks.status_code == 200, r_tasks.text
    assert [it["title"] for it in r_tasks.json()["items"]] == ["销售二部赵磊导出"]

    r_tasks_cross = cli.get(
        f"/api/v1/tenant/tasks?kind=exports.generate&initiator_employee_id={w.r3_emp_id}",
        headers=_auth(tok),
    )
    assert r_tasks_cross.status_code == 200
    assert r_tasks_cross.json()["total"] == 0


def test_self_scope_role_mounted_on_root_lists_only_own_files_and_tasks(scope_world: _ScopeWorld) -> None:
    """R1 的角色虽挂载在 root 上，但 data_scope_type=SELF：只见本人文件与任务。"""
    w = scope_world
    r_files = w.client.get("/api/v1/tenant/files", headers=_auth(w.r1_tok))
    assert r_files.status_code == 200, r_files.text
    assert [it["original_name"] for it in r_files.json()["items"]] == ["sales1-r1.pdf"]

    r_tasks = w.client.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(w.r1_tok))
    assert r_tasks.status_code == 200, r_tasks.text
    assert [it["title"] for it in r_tasks.json()["items"]] == ["销售一部甲一导出"]


# ── 底层判定：对象授权与排障授权刷新 ──


@dataclass(frozen=True, slots=True)
class _SupportProbe:
    p_sess: AsyncSession
    t_sess: AsyncSession
    ctx: TenantContext
    spec: SupportGrantSpec
    now: datetime


@asynccontextmanager
async def _support_probe(w: _ScopeWorld) -> AsyncGenerator[_SupportProbe]:
    """构造以授权人员工身份运行、仅限 sales_1 且只读的排障上下文（套餐权限多于授权清单）。"""
    sales_1_dept = w.tenant_a.departments["sales_1"]
    engine = create_platform_engine(w.db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    try:
        now = datetime.now(UTC)
        async with (
            factory() as p_sess,
            open_tenant_session(w.tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
        ):
            grant = await p_sess.get(SupportAccessGrant, w.grant_id)
            assert grant is not None
            loaded = await load_raw_grants(t_sess, employee_id=w.admin_emp_id, now=now, include_delegations=False)
            spec = SupportGrantSpec(
                grant_id=grant.id,
                grantor_employee_id=w.admin_emp_id,
                platform_admin_account_id=w.plat_admin_id,
                permission_codes=frozenset({USER_EMPLOYEE_READ, ANNOUNCEMENT_ITEM_READ}),
                department_ids=frozenset({sales_1_dept}),
                max_field_level=FieldPolicyLevel.MASK,
                expires_at=grant.expires_at,
            )
            raw = build_support_subject_grants(
                loaded.raw,
                support_grant_id=spec.grant_id,
                departments=loaded.departments,
                allowed_permission_codes=spec.permission_codes,
                scope_department_ids=spec.department_ids,
                max_field_level=spec.max_field_level,
                expires_at=spec.expires_at,
                plan_permissions=_SUPPORT_PLAN_PERMISSIONS,
            )
            ctx = TenantContext(
                tenant_id=w.tenant_a.tenant_id,
                tenant_code=w.tenant_a.code,
                tenant_name=w.tenant_a.name,
                account_id=w.plat_admin_id,
                employee_id=w.admin_emp_id,
                session_id=uuid4(),
                session_version=1,
                plan_permissions=_SUPPORT_PLAN_PERMISSIONS,
                request_id="req-support-probe",
                grants=TenantGrants(
                    raw=raw,
                    plan_permissions=_SUPPORT_PLAN_PERMISSIONS,
                    policy_version=loaded.policy_version,
                ),
                support_grant_id=spec.grant_id,
                support_spec=spec,
            )
            yield _SupportProbe(p_sess=p_sess, t_sess=t_sess, ctx=ctx, spec=spec, now=now)
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def test_object_access_never_grants_owner_or_collaborator_rights_to_support_session(scope_world: _ScopeWorld) -> None:
    """即使 owner_employee_id 等于排障上下文的员工 ID，或该员工是协作者，排障会话也不获得对象级权限。"""
    w = scope_world

    async def _check() -> None:
        async with _support_probe(w) as probe:
            owned = await check_object_access(
                probe.t_sess,
                ctx=probe.ctx,
                object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                object_id=UUID(w.admin_draft_id),
                owner_employee_id=w.admin_emp_id,
            )
            assert owned.can_read is False
            assert owned.can_edit is False
            assert owned.is_owner is False

            collaborated = await check_object_access(
                probe.t_sess,
                ctx=probe.ctx,
                object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                object_id=UUID(w.collab_draft_id),
                owner_employee_id=w.r3_emp_id,
            )
            assert collaborated.can_read is False
            granted = await list_granted_object_ids(
                probe.t_sess, ctx=probe.ctx, object_type=ObjectGrantObjectType.ANNOUNCEMENT
            )
            assert granted == set()

    asyncio.run(_check())


def test_refresh_tenant_grants_keeps_support_trimming_with_and_without_platform_session(
    scope_world: _ScopeWorld,
) -> None:
    w = scope_world
    sales_1_dept = w.tenant_a.departments["sales_1"]
    finance_dept = w.tenant_a.departments["finance"]

    async def _check() -> None:
        async with _support_probe(w) as probe:
            for refreshed in (
                await refresh_tenant_grants(probe.ctx, probe.t_sess, platform_session=probe.p_sess, now=probe.now),
                await refresh_tenant_grants(probe.ctx, probe.t_sess, platform_session=None, now=probe.now),
            ):
                assert refreshed.is_support_session is True
                assert has_permission_anywhere(refreshed, USER_EMPLOYEE_READ) is True
                assert has_permission_anywhere(refreshed, USER_EMPLOYEE_EDIT) is False
                assert has_permission_anywhere(refreshed, ANNOUNCEMENT_DRAFT_EDIT) is False
                assert allowed_domains(refreshed, USER_EMPLOYEE_READ) == frozenset({sales_1_dept})
                assert field_level(refreshed, FIELD_EMPLOYEE_PHONE, domain_id=sales_1_dept) is FieldPolicyLevel.MASK
                assert field_level(refreshed, FIELD_EMPLOYEE_PHONE, domain_id=finance_dept) is FieldPolicyLevel.HIDE

    asyncio.run(_check())


def test_refresh_tenant_grants_rejects_support_session_past_expiry(scope_world: _ScopeWorld) -> None:
    async def _check() -> None:
        async with _support_probe(scope_world) as probe:
            with pytest.raises(AppError) as exc_info:
                await refresh_tenant_grants(
                    probe.ctx,
                    probe.t_sess,
                    platform_session=probe.p_sess,
                    now=probe.spec.expires_at + timedelta(seconds=1),
                )
            assert exc_info.value.code is ErrorCode.TENANT_UNAVAILABLE
            assert exc_info.value.detail == {"reason": "support_access_ended"}

    asyncio.run(_check())
