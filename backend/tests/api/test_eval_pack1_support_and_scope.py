"""评估报告第一批修复（E-01 / E-02 / E-05 / E-07）排障会话与部门数据范围越权回归测试。"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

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
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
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
    build_golden_sample,
    cleanup_golden_sample,
)

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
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


def _enter_support_session(
    client: TestClient,
    *,
    username: str,
    password: str,
    grant_id: str,
) -> str:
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


async def _create_platform_admin(
    db_url: str,
    *,
    username: str,
    password: str,
    display_name: str = "排障回归平台管理员",
) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name=display_name,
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


def test_e01_e02_e05_support_scope_and_department_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归验收 E-01（排障公告只读与防草稿泄漏）、E-02（文件与任务数据范围）与 E-05（排障刷新裁剪）。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhao = sample.accounts["赵磊"]  # 主部门 sales_2
        root_dept = tenant_a.departments["root"]
        sales_1_dept = tenant_a.departments["sales_1"]
        sales_2_dept = tenant_a.departments["sales_2"]
        finance_dept = tenant_a.departments["finance"]
        r1_emp_id = tenant_a.records["R1"]  # 主部门 sales_1
        r3_emp_id = tenant_a.records["R3"]  # 主部门 finance
        zl_emp_id = zhao.employee_ids_by_tenant["A"]
        plat_uname = f"pack1_sup_{secrets.token_hex(3)}"
        plat_admin_id = asyncio.run(
            _create_platform_admin(db_url, username=plat_uname, password=GOLDEN_ACCOUNT_PASSWORD)
        )

        # 准备角色与测试数据：
        # 1) 赵磊（sales_2）：本部门文件/任务只读 + 公告草稿/发布权限
        # 2) R3（finance）：公告草稿/发布权限（构造跨部门草稿、协作者草稿与跨部门正式公告）
        # 3) R1（sales_1）：挂载在 root 上的 @self 文件/任务角色（不见系统文件也不见同事记录）
        async def _seed_roles_files_and_tasks() -> tuple[str, str, UUID]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            local_pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    r1_acc_uname = str(
                        (
                            await p_sess.execute(
                                select(PlatformAccount.username)
                                .join(
                                    TenantMembership,
                                    TenantMembership.account_id == PlatformAccount.id,
                                )
                                .where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    PlatformAccount.display_name == "员工记录_R1",
                                )
                            )
                        ).scalar_one()
                    )
                    r3_acc_Row = (
                        await p_sess.execute(
                            select(PlatformAccount.id, PlatformAccount.username)
                            .join(
                                TenantMembership,
                                TenantMembership.account_id == PlatformAccount.id,
                            )
                            .where(
                                TenantMembership.tenant_id == tenant_a.tenant_id,
                                PlatformAccount.display_name == "员工记录_R3",
                            )
                        )
                    ).one()
                    r3_acc_id, r3_acc_uname = UUID(str(r3_acc_Row[0])), str(r3_acc_Row[1])

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
                    t_sess.begin(),
                ):
                    admin_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()
                    admin_emp_id = admin_emp.id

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
                                id=uuid4(),
                                employee_id=zl_emp_id,
                                role_id=role_dept_ft.id,
                                department_id=sales_2_dept,
                            ),
                            EmployeeRoleAssignment(
                                id=uuid4(),
                                employee_id=r3_emp_id,
                                role_id=role_fin_ann.id,
                                department_id=finance_dept,
                            ),
                            EmployeeRoleAssignment(
                                id=uuid4(),
                                employee_id=r1_emp_id,
                                role_id=role_self_ft.id,
                                department_id=root_dept,
                            ),
                        ]
                    )

                    # E-02 文件样本：系统无归属、root 管理员、sales_2 赵磊、finance 甲三、sales_1 甲一
                    for fname, owner_acc, owner_emp in (
                        ("sys-report.xlsx", tenant_a.initial_admin_account_id, None),
                        ("root-admin.pdf", tenant_a.initial_admin_account_id, admin_emp_id),
                        ("sales2-zl.pdf", zhao.account_id, zl_emp_id),
                        ("finance-r3.pdf", r3_acc_id, r3_emp_id),
                        ("sales1-r1.pdf", tenant_a.initial_admin_account_id, r1_emp_id),
                    ):
                        fid = uuid4()
                        ext = fname.rsplit(".", 1)[1]
                        t_sess.add(
                            StoredFile(
                                id=fid,
                                category=FileCategory.EXPORT.value,
                                status=FileStatus.STAGED.value,
                                owner_account_id=owner_acc,
                                owner_employee_id=owner_emp,
                                original_name=fname,
                                extension=ext,
                                mime_type="application/octet-stream",
                                size_bytes=128,
                                sha256="a" * 64,
                                storage_key=f"tenants/{tenant_a.tenant_id}/export/2026/12/{fid}",
                            )
                        )
                # E-02 任务样本：系统无归属导出、root 管理员导出、sales_2 赵磊导出、finance 甲三导出、sales_1 甲一导出
                async with factory() as p_sess, p_sess.begin():
                    for title, init_acc, init_emp in (
                        ("系统无归属导出", None, None),
                        ("总部管理员导出", tenant_a.initial_admin_account_id, admin_emp_id),
                        ("销售二部赵磊导出", zhao.account_id, zl_emp_id),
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

        r1_uname, r3_uname, admin_emp_id = asyncio.run(_seed_roles_files_and_tasks())

        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with (
                TestClient(app, base_url="https://testserver") as client,
                TestClient(app, base_url="https://testserver") as sup_client,
            ):
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zhao_tok = _login_tenant(
                    client,
                    username=zhao.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r1_tok = _login_tenant(
                    client,
                    username=r1_uname,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r3_tok = _login_tenant(
                    client,
                    username=r3_uname,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # ── 准备 E-01 公告样本 ──
                # 1) 授权人（root 初始管理员）自有未发布私密草稿 + 绑定图片素材
                admin_draft_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("admin-draft.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]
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
                admin_draft_id = r_admin_draft.json()["id"]

                # 2) R3（财务部）未发布草稿，并显式将授权人（admin_emp_id）加为只读协作者
                r_collab_draft = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(r3_tok),
                    json={"title": "财务协作者私密草稿", "summary": "授权人被加为协作者但排障不可见"},
                )
                assert r_collab_draft.status_code == 200, r_collab_draft.text
                collab_draft_id = r_collab_draft.json()["id"]
                r_put_collab = client.put(
                    f"/api/v1/tenant/announcements/{collab_draft_id}/collaborators",
                    headers=_auth(r3_tok),
                    json={
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "access_level": "read",
                            }
                        ]
                    },
                )
                assert r_put_collab.status_code == 200, r_put_collab.text

                # 3) 赵磊（sales_2）发布正式公告 v1，随后在其上保存未发布的 v2 修订草稿与暂存图
                zl_v1_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(zhao_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("sales2-v1.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]
                r_sales2_create = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zhao_tok),
                    json={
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
                assert r_sales2_create.status_code == 200, r_sales2_create.text
                sales2_ann_id = r_sales2_create.json()["id"]
                r_sales2_pub = client.post(
                    f"/api/v1/tenant/announcements/{sales2_ann_id}/publish",
                    headers=_auth(zhao_tok),
                    json={"expected_version": 1},
                )
                assert r_sales2_pub.status_code == 200, r_sales2_pub.text
                sales2_v1_id = UUID(r_sales2_pub.json()["version_id"])

                # 4) R3（finance）发布跨部门正式公告
                r_fin_create = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(r3_tok),
                    json={
                        "title": "财务部正式公告",
                        "level": "normal",
                        "enforced": False,
                        "targets": {
                            "departments": [{"department_id": str(finance_dept), "include_descendants": False}]
                        },
                    },
                )
                assert r_fin_create.status_code == 200, r_fin_create.text
                fin_ann_id = r_fin_create.json()["id"]
                r_fin_pub = client.post(
                    f"/api/v1/tenant/announcements/{fin_ann_id}/publish",
                    headers=_auth(r3_tok),
                    json={"expected_version": 1},
                )
                assert r_fin_pub.status_code == 200, r_fin_pub.text
                fin_v1_id = UUID(r_fin_pub.json()["version_id"])

                async def _activate_published_versions() -> None:
                    import_task_modules()
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, factory, engine_pool=local_pool)
                        for vid in (sales2_v1_id, fin_v1_id):
                            await announcements_service.execute_tenant_publish_task(
                                factory,
                                payload=AnnouncementPublishPayload(
                                    payload_version=1,
                                    tenant_id=tenant_a.tenant_id,
                                    version_id=vid,
                                ),
                                engine_pool=local_pool,
                            )
                    finally:
                        await local_pool.dispose_all()
                        await dispose_all_tenant_engines()
                        await engine.dispose()

                asyncio.run(_activate_published_versions())

                # 赵磊在已发布的 sales2_ann_id 上保存未发布的 v2 修订草稿 + 新草稿图片 + 一张未绑定暂存图
                zl_v2_draft_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(zhao_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("sales2-v2-draft.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]
                zl_staged_only_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(zhao_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("sales2-staged.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]
                cur_ver = client.get(
                    f"/api/v1/tenant/announcements/{sales2_ann_id}",
                    headers=_auth(zhao_tok),
                ).json()["version"]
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

                # ── 创建仅限 sales_2 部门的只读排障授权并进入排障会话 ──
                expires_at = datetime.now(UTC) + timedelta(hours=1)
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
                        "expires_at": expires_at.isoformat(),
                        "reason": "排查销售二部公告、文件与任务异常",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                grant_id = str(r_grant.json()["grant_id"])
                sup_tok = _enter_support_session(
                    sup_client,
                    username=plat_uname,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    grant_id=grant_id,
                )

                # =========================================================================
                # 1. 验收 E-01：排障会话公告范围只读与防草稿/防修订未发稿泄漏
                # =========================================================================
                # 正向：列表仅含 sales_2 已发布公告，且标题/摘要来自最新已发布版本 V1（不暴露未发修订草稿 V2）
                r_sup_anns = sup_client.get("/api/v1/tenant/announcements", headers=_auth(sup_tok))
                assert r_sup_anns.status_code == 200, r_sup_anns.text
                sup_ann_items = r_sup_anns.json()["items"]
                assert [it["id"] for it in sup_ann_items] == [sales2_ann_id]
                assert sup_ann_items[0]["title"] == "销售二部正式公告-V1"
                assert sup_ann_items[0]["summary"] == "已发布版本摘要"

                # 正向：详情、版本详情、统计、接收人清单与已发布版本素材下载全部 200 且只读
                r_sup_det = sup_client.get(f"/api/v1/tenant/announcements/{sales2_ann_id}", headers=_auth(sup_tok))
                assert r_sup_det.status_code == 200, r_sup_det.text
                sup_det = r_sup_det.json()
                assert sup_det["title"] == "销售二部正式公告-V1"
                assert sup_det["can_edit"] is False
                assert sup_det["can_manage_collaborators"] is False
                assert sup_det["collaborators"] == []

                assert (
                    sup_client.get(
                        f"/api/v1/tenant/announcements/{sales2_ann_id}/versions/{sales2_v1_id}",
                        headers=_auth(sup_tok),
                    ).status_code
                    == 200
                )
                assert (
                    sup_client.get(
                        f"/api/v1/tenant/announcements/{sales2_ann_id}/versions/{sales2_v1_id}/stats",
                        headers=_auth(sup_tok),
                    ).status_code
                    == 200
                )
                assert (
                    sup_client.get(
                        f"/api/v1/tenant/announcements/{sales2_ann_id}/versions/{sales2_v1_id}/recipients",
                        headers=_auth(sup_tok),
                    ).status_code
                    == 200
                )
                assert (
                    sup_client.get(
                        f"/api/v1/tenant/announcements/{sales2_ann_id}/assets/{zl_v1_img}",
                        headers=_auth(sup_tok),
                    ).status_code
                    == 200
                )

                # 拒绝边界：草稿筛选恒空；授权人草稿/素材、协作者草稿、未发修订素材、暂存素材、跨部门正式公告全部 404
                r_sup_drafts = sup_client.get("/api/v1/tenant/announcements?status=draft", headers=_auth(sup_tok))
                assert r_sup_drafts.status_code == 200
                assert r_sup_drafts.json()["total"] == 0
                assert r_sup_drafts.json()["items"] == []

                for denied_path in (
                    f"/api/v1/tenant/announcements/{admin_draft_id}",
                    f"/api/v1/tenant/announcements/{admin_draft_id}/assets/{admin_draft_img}",
                    f"/api/v1/tenant/announcements/{collab_draft_id}",
                    f"/api/v1/tenant/announcements/{sales2_ann_id}/assets/{zl_v2_draft_img}",
                    f"/api/v1/tenant/announcements/assets/staged/{zl_staged_only_img}",
                    f"/api/v1/tenant/announcements/{fin_ann_id}",
                    f"/api/v1/tenant/announcements/{fin_ann_id}/versions/{fin_v1_id}/stats",
                ):
                    r_deny = sup_client.get(denied_path, headers=_auth(sup_tok))
                    assert r_deny.status_code == 404, (
                        f"{denied_path} 应被拒绝为 404，实际 {r_deny.status_code}: {r_deny.text}"
                    )

                # =========================================================================
                # 2. 验收 E-02：文件与任务列表遵守调用方部门 / @self / 排障会话数据范围
                # =========================================================================
                # (a) 正向（root 全量权限管理员）：可见包含系统无归属在内的全部文件与任务
                r_admin_files = client.get("/api/v1/tenant/files", headers=_auth(admin_tok))
                assert r_admin_files.status_code == 200, r_admin_files.text
                admin_fnames = {it["original_name"] for it in r_admin_files.json()["items"]}
                assert {
                    "sys-report.xlsx",
                    "root-admin.pdf",
                    "sales2-zl.pdf",
                    "finance-r3.pdf",
                    "sales1-r1.pdf",
                }.issubset(admin_fnames)

                r_admin_tasks = client.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(admin_tok))
                assert r_admin_tasks.status_code == 200, r_admin_tasks.text
                admin_task_titles = {it["title"] for it in r_admin_tasks.json()["items"]}
                assert admin_task_titles == {
                    "系统无归属导出",
                    "总部管理员导出",
                    "销售二部赵磊导出",
                    "财务部甲三导出",
                    "销售一部甲一导出",
                }

                # (b) 子部门成员（sales_2）与排障会话（sales_2）：仅见 sales_2 记录，系统无归属与跨部门记录全部隔离
                for label, tok, cli in (
                    ("sales_2 部门成员", zhao_tok, client),
                    ("sales_2 排障会话", sup_tok, sup_client),
                ):
                    r_f = cli.get("/api/v1/tenant/files", headers=_auth(tok))
                    assert r_f.status_code == 200, f"{label}: {r_f.text}"
                    fnames = {it["original_name"] for it in r_f.json()["items"]}
                    assert "sales2-zl.pdf" in fnames, label
                    assert fnames.isdisjoint(
                        {"sys-report.xlsx", "root-admin.pdf", "finance-r3.pdf", "sales1-r1.pdf"}
                    ), f"{label} 越权看到域外文件: {fnames}"

                    # 显式按域外员工过滤也必须返回空列表
                    r_f_cross = cli.get(f"/api/v1/tenant/files?owner_employee_id={r3_emp_id}", headers=_auth(tok))
                    assert r_f_cross.status_code == 200
                    assert r_f_cross.json()["total"] == 0

                    r_t = cli.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(tok))
                    assert r_t.status_code == 200, f"{label}: {r_t.text}"
                    assert [it["title"] for it in r_t.json()["items"]] == ["销售二部赵磊导出"], label

                    r_t_cross = cli.get(
                        f"/api/v1/tenant/tasks?kind=exports.generate&initiator_employee_id={r3_emp_id}",
                        headers=_auth(tok),
                    )
                    assert r_t_cross.status_code == 200
                    assert r_t_cross.json()["total"] == 0

                # (c) @self 仅本人范围（R1 虽挂载在 root 上，但 data_scope_type=SELF）：仅见本人文件与任务
                r_self_files = client.get("/api/v1/tenant/files", headers=_auth(r1_tok))
                assert r_self_files.status_code == 200, r_self_files.text
                assert [it["original_name"] for it in r_self_files.json()["items"]] == ["sales1-r1.pdf"]

                r_self_tasks = client.get("/api/v1/tenant/tasks?kind=exports.generate", headers=_auth(r1_tok))
                assert r_self_tasks.status_code == 200, r_self_tasks.text
                assert [it["title"] for it in r_self_tasks.json()["items"]] == ["销售一部甲一导出"]

                # =========================================================================
                # 3. 验收 E-01（底层 object_access）与 E-05（refresh_tenant_grants 排障裁剪）
                # =========================================================================
                async def _verify_object_access_and_refresh_support_grants() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        now = datetime.now(UTC)
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id,
                                platform_session=p_sess,
                                engine_pool=local_pool,
                            ) as t_sess,
                        ):
                            s_grant = await p_sess.get(SupportAccessGrant, UUID(grant_id))
                            assert s_grant is not None
                            loaded = await load_raw_grants(
                                t_sess,
                                employee_id=admin_emp_id,
                                now=now,
                                include_delegations=False,
                            )
                            plan_perms = frozenset(
                                {
                                    USER_EMPLOYEE_READ,
                                    USER_EMPLOYEE_EDIT,
                                    ANNOUNCEMENT_ITEM_READ,
                                    ANNOUNCEMENT_DRAFT_EDIT,
                                    FILE_ITEM_READ,
                                    TASK_ITEM_READ,
                                }
                            )
                            spec = SupportGrantSpec(
                                grant_id=s_grant.id,
                                grantor_employee_id=admin_emp_id,
                                platform_admin_account_id=plat_admin_id,
                                permission_codes=frozenset({USER_EMPLOYEE_READ, ANNOUNCEMENT_ITEM_READ}),
                                department_ids=frozenset({sales_1_dept}),
                                max_field_level=FieldPolicyLevel.MASK,
                                expires_at=s_grant.expires_at,
                            )
                            sup_raw = build_support_subject_grants(
                                loaded.raw,
                                support_grant_id=spec.grant_id,
                                departments=loaded.departments,
                                allowed_permission_codes=spec.permission_codes,
                                scope_department_ids=spec.department_ids,
                                max_field_level=spec.max_field_level,
                                expires_at=spec.expires_at,
                                plan_permissions=plan_perms,
                            )
                            sup_ctx = TenantContext(
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=plat_admin_id,
                                employee_id=admin_emp_id,
                                session_id=uuid4(),
                                session_version=1,
                                plan_permissions=plan_perms,
                                request_id="req-pack1",
                                grants=TenantGrants(
                                    raw=sup_raw,
                                    plan_permissions=plan_perms,
                                    policy_version=loaded.policy_version,
                                ),
                                support_grant_id=spec.grant_id,
                                support_spec=spec,
                            )

                            # E-01 底层断言：即使 owner_employee_id == sup_ctx.employee_id 或有协作者授权，排障恒不放行
                            obj_res = await check_object_access(
                                t_sess,
                                ctx=sup_ctx,
                                object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                                object_id=UUID(admin_draft_id),
                                owner_employee_id=admin_emp_id,
                            )
                            assert obj_res.can_read is False
                            assert obj_res.can_edit is False
                            assert obj_res.is_owner is False

                            collab_res = await check_object_access(
                                t_sess,
                                ctx=sup_ctx,
                                object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                                object_id=UUID(collab_draft_id),
                                owner_employee_id=r3_emp_id,
                            )
                            assert collab_res.can_read is False
                            assert (
                                await list_granted_object_ids(
                                    t_sess,
                                    ctx=sup_ctx,
                                    object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                                )
                                == set()
                            )

                            # E-05 核心断言：传入与不传 platform_session 调用 refresh_tenant_grants 均严格保持排障裁剪
                            for refreshed in (
                                await refresh_tenant_grants(sup_ctx, t_sess, platform_session=p_sess, now=now),
                                await refresh_tenant_grants(sup_ctx, t_sess, platform_session=None, now=now),
                            ):
                                assert refreshed.is_support_session is True
                                assert has_permission_anywhere(refreshed, USER_EMPLOYEE_READ) is True
                                assert has_permission_anywhere(refreshed, USER_EMPLOYEE_EDIT) is False
                                assert has_permission_anywhere(refreshed, ANNOUNCEMENT_DRAFT_EDIT) is False
                                assert allowed_domains(refreshed, USER_EMPLOYEE_READ) == frozenset({sales_1_dept})
                                assert (
                                    field_level(
                                        refreshed,
                                        FIELD_EMPLOYEE_PHONE,
                                        domain_id=sales_1_dept,
                                    )
                                    is FieldPolicyLevel.MASK
                                )
                                assert (
                                    field_level(
                                        refreshed,
                                        FIELD_EMPLOYEE_PHONE,
                                        domain_id=finance_dept,
                                    )
                                    is FieldPolicyLevel.HIDE
                                )

                            # E-05 到期边界：超过 expires_at 后 refresh_tenant_grants 立即抛 support_access_ended
                            with pytest.raises(AppError) as exc_info:
                                await refresh_tenant_grants(
                                    sup_ctx,
                                    t_sess,
                                    platform_session=p_sess,
                                    now=spec.expires_at + timedelta(seconds=1),
                                )
                            assert exc_info.value.code is ErrorCode.TENANT_UNAVAILABLE
                            assert exc_info.value.detail == {"reason": "support_access_ended"}
                    finally:
                        await local_pool.dispose_all()
                        await dispose_all_tenant_engines()
                        await engine.dispose()

                asyncio.run(_verify_object_access_and_refresh_support_grants())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_e07_profile_support_readonly_and_disabled_membership(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归验收 E-07：排障会话个人中心只读且 employee=None，停用租户成员拒绝 GET/PUT /api/v1/profile/me。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]  # 租户 A 成员，同时赋予平台管理员身份模拟双重身份排障员

        # 将张明升级为平台管理员，并给张明在租户 A 的 Employee 设置手机号金丝雀
        phone_canary = "13988887777"

        async def _promote_zhang_to_platform_admin_and_set_phone() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            local_pool = TenantEnginePool()
            try:
                async with factory() as p_sess, p_sess.begin():
                    p_sess.add(PlatformAdmin(account_id=zhang.account_id, status=PlatformAdminStatus.ENABLED))
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
                    t_sess.begin(),
                ):
                    emp = await t_sess.get(Employee, zhang.employee_ids_by_tenant["A"])
                    assert emp is not None
                    emp.phone = phone_canary
            finally:
                await local_pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()

        asyncio.run(_promote_zhang_to_platform_admin_and_set_phone())

        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with (
                TestClient(app, base_url="https://testserver") as admin_client,
                TestClient(app, base_url="https://testserver") as zhang_tenant_client,
                TestClient(app, base_url="https://testserver") as zhang_support_client,
            ):
                admin_tok = _login_tenant(
                    admin_client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zhang_tok = _login_tenant(
                    zhang_tenant_client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1. 正向：正常活跃租户成员 GET 返回员工资料与手机号，PUT 可更新显示名
                r_ok_get = zhang_tenant_client.get("/api/v1/profile/me", headers=_auth(zhang_tok))
                assert r_ok_get.status_code == 200, r_ok_get.text
                assert r_ok_get.json()["employee"]["phone"] == phone_canary

                r_ok_put = zhang_tenant_client.put(
                    "/api/v1/profile/me",
                    headers={**_auth(zhang_tok), CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                    json={"display_name": "张明已改名", "email": f"{zhang.username}@example.com"},
                )
                assert r_ok_put.status_code == 200, r_ok_put.text
                assert r_ok_put.json()["account"]["display_name"] == "张明已改名"

                # 2. 停用张明在租户 A 的成员资格（不主动撤销会话令牌，直接检验 profile/me 端点自身守卫）
                async def _disable_zhang_membership() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with factory() as p_sess, p_sess.begin():
                            await p_sess.execute(
                                update(TenantMembership)
                                .where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == zhang.account_id,
                                )
                                .values(status=TenantMembershipStatus.DISABLED)
                            )
                    finally:
                        await engine.dispose()

                asyncio.run(_disable_zhang_membership())

                r_dis_get = zhang_tenant_client.get("/api/v1/profile/me", headers=_auth(zhang_tok))
                assert r_dis_get.status_code == 403, r_dis_get.text
                assert r_dis_get.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value
                assert r_dis_get.json()["detail"]["reason"] == "membership_disabled"

                r_dis_put = zhang_tenant_client.put(
                    "/api/v1/profile/me",
                    headers={**_auth(zhang_tok), CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                    json={"display_name": "停用后非法写入", "email": f"{zhang.username}@example.com"},
                )
                assert r_dis_put.status_code == 403, r_dis_put.text
                assert r_dis_put.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value
                assert r_dis_put.json()["detail"]["reason"] == "membership_disabled"

                # 3. 排障会话边界：同一账号（张明，租户 A 成员已停用但仍是平台管理员）持排障授权进入租户 A
                r_grant = admin_client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(admin_tok),
                    json={
                        "platform_admin_account_id": str(zhang.account_id),
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [str(tenant_a.departments["sales_1"])],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "reason": "双重身份排障个人中心只读边界测试",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                sup_tok = _enter_support_session(
                    zhang_support_client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    grant_id=str(r_grant.json()["grant_id"]),
                )

                # 排障会话 GET /api/v1/profile/me -> 200，返回平台管理员本人账号信息且 employee 恒为 None
                r_sup_get = zhang_support_client.get("/api/v1/profile/me", headers=_auth(sup_tok))
                assert r_sup_get.status_code == 200, r_sup_get.text
                sup_prof = r_sup_get.json()
                assert sup_prof["account"]["username"] == zhang.username
                assert sup_prof["workspace"]["session_type"] == "tenant"
                assert sup_prof["employee"] is None

                # 排障会话 PUT /api/v1/profile/me -> 403 PERMISSION_DENIED（严禁排障会话写操作）
                r_sup_put = zhang_support_client.put(
                    "/api/v1/profile/me",
                    headers={**_auth(sup_tok), CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                    json={"display_name": "排障越权改名", "email": f"{zhang.username}@example.com"},
                )
                assert r_sup_put.status_code == 403, r_sup_put.text
                assert r_sup_put.json()["code"] == ErrorCode.PERMISSION_DENIED.value
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
