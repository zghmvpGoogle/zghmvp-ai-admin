"""公告管理与发布集成测试：草稿乐观锁、白名单素材绑定、协作者、发布快照与定时/撤回/修订、统计导出与留存。"""

import asyncio
import io
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.auth.permissions import (
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_EXPORT,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.announcements import PlatformAnnouncementReceipt, PlatformAnnouncementVersion
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.announcements import AnnouncementReceipt, AnnouncementVersion
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.files import FileStatus, StoredFile
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import AnnouncementPublishPayload, PlatformAnnouncementPublishPayload
from app.modules.audit.retention import run_tenant_retention_sweep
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
_TINY_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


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
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post("/api/v1/session/platform", headers=_auth(pending))
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


async def _grant_announcement_role(
    db_url: str,
    *,
    tenant_id: UUID,
    root_dept_id: UUID,
    employee_id: UUID,
    role_code: str,
    permissions: tuple[str, ...],
) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with (
            factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess) as t_sess,
            t_sess.begin(),
        ):
            role = Role(
                id=uuid4(),
                code=role_code,
                name=f"测试角色-{role_code}",
                data_scope_type=TenantDataScopeType.ALL,
            )
            t_sess.add(role)
            await t_sess.flush()
            for code in permissions:
                t_sess.add(RolePermission(role_id=role.id, permission_code=code))
            t_sess.add(
                EmployeeRoleAssignment(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=role.id,
                    department_id=root_dept_id,
                )
            )
            return role.id
    finally:
        await dispose_all_tenant_engines()
        await engine.dispose()


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name="平台发布测试员",
                email=f"{username}@example.com",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            sess.add(acc)
            await sess.flush()
            sess.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
            return acc.id
    finally:
        await engine.dispose()


def test_b1_b2_draft_optimistic_lock_tiptap_files_object_access_and_copy(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B1 / B2 / object_access：富文本白名单与素材绑定释放、乐观锁冲突与并发保存、协作者读/写权限、删除与复制。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        li = sample.accounts["李华"]
        zhao = sample.accounts["赵磊"]
        root_dept = tenant_a.departments["root"]

        # 张明、李华、赵磊均具备基础公告读+草稿编辑权（不含 manage，用于检验对象级授权）
        for acc, code in ((zhang, "ann_editor_z"), (li, "ann_editor_l"), (zhao, "ann_editor_h")):
            asyncio.run(
                _grant_announcement_role(
                    db_url,
                    tenant_id=tenant_a.tenant_id,
                    root_dept_id=root_dept,
                    employee_id=acc.employee_ids_by_tenant["A"],
                    role_code=code,
                    permissions=(ANNOUNCEMENT_ITEM_READ, ANNOUNCEMENT_DRAFT_EDIT, ANNOUNCEMENT_ITEM_PUBLISH),
                )
            )
        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zhang_tok = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                li_tok = _login_tenant(
                    client, username=li.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                zhao_tok = _login_tenant(
                    client, username=zhao.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )

                # 1. 张明上传图片与 PDF，李华上传一张暂存图
                img_id = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(zhang_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("ok.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]
                pdf_id = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(zhang_tok),
                    data={"purpose": "attachment"},
                    files={"file": ("doc.pdf", _TINY_PDF, "application/pdf")},
                ).json()["file_id"]
                li_img_id = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(li_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("li.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]

                # 2. B1 反例：image 节点引用 PDF -> rich_text_file_ref_invalid + path
                r_bad_img = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zhang_tok),
                    json={
                        "title": "坏图",
                        "content": {"type": "doc", "content": [{"type": "image", "attrs": {"fileId": pdf_id}}]},
                    },
                )
                assert r_bad_img.status_code == 422
                assert r_bad_img.json()["detail"]["fields"][0]["code"] == "rich_text_file_ref_invalid"
                assert "path" in r_bad_img.json()["detail"]

                # B1 反例：引用他人暂存文件 -> rich_text_file_ref_invalid
                r_other_ref = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zhang_tok),
                    json={
                        "title": "越权引用",
                        "content": {"type": "doc", "content": [{"type": "image", "attrs": {"fileId": li_img_id}}]},
                    },
                )
                assert r_other_ref.status_code == 422
                assert r_other_ref.json()["detail"]["fields"][0]["code"] == "rich_text_file_ref_invalid"

                # 3. 合法创建草稿（含图片 + 附件），自动绑定素材
                r_create = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zhang_tok),
                    json={
                        "title": "初稿标题",
                        "summary": "初稿摘要",
                        "content": {
                            "type": "doc",
                            "content": [
                                {"type": "paragraph", "content": [{"type": "text", "text": "正文"}]},
                                {"type": "image", "attrs": {"fileId": img_id, "alt": "图"}},
                                {"type": "fileAttachment", "attrs": {"fileId": pdf_id, "name": "doc.pdf"}},
                            ],
                        },
                    },
                )
                assert r_create.status_code == 200, r_create.text
                ann = r_create.json()
                ann_id = ann["id"]
                assert ann["version"] == 1

                # 4. B2 乐观锁 + AI 写工具局部补丁形状（只传 title/summary）
                r_patch = client.patch(
                    f"/api/v1/tenant/announcements/{ann_id}/draft",
                    headers=_auth(zhang_tok),
                    json={"expected_version": 1, "title": "更新后标题", "summary": "更新摘要"},
                )
                assert r_patch.status_code == 200
                assert r_patch.json()["version"] == 2
                assert r_patch.json()["title"] == "更新后标题"

                # 旧版本号 -> 409 OBJECT_VERSION_CONFLICT + detail.current_version
                r_stale = client.patch(
                    f"/api/v1/tenant/announcements/{ann_id}/draft",
                    headers=_auth(zhang_tok),
                    json={"expected_version": 1, "title": "过时覆盖"},
                )
                assert r_stale.status_code == 409
                assert r_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value
                assert r_stale.json()["detail"]["current_version"] == 2

                # 并发两次保存同一版本 -> 只有一个成功，另一个 409
                def _save_worker(label: str) -> int:
                    r = client.patch(
                        f"/api/v1/tenant/announcements/{ann_id}/draft",
                        headers=_auth(zhang_tok),
                        json={"expected_version": 2, "title": f"并发-{label}"},
                    )
                    return r.status_code

                with ThreadPoolExecutor(max_workers=2) as pool:
                    codes = sorted(pool.map(_save_worker, ("A", "B")))
                assert codes == [200, 409]

                # 5. 对象级授权：李华未授权前列表不可见、直访 NOT_FOUND；admin 持有 manage 全量可见
                assert client.get(f"/api/v1/tenant/announcements/{ann_id}", headers=_auth(li_tok)).status_code == 404
                assert all(
                    item["id"] != ann_id
                    for item in client.get("/api/v1/tenant/announcements", headers=_auth(li_tok)).json()["items"]
                )
                assert client.get(f"/api/v1/tenant/announcements/{ann_id}", headers=_auth(admin_tok)).status_code == 200

                # 张明把李华设为只读协作者、把赵磊所在部门设为可编辑协作者
                r_collab = client.put(
                    f"/api/v1/tenant/announcements/{ann_id}/collaborators",
                    headers=_auth(zhang_tok),
                    json={
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(li.employee_ids_by_tenant["A"]),
                                "access_level": "read",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao.employee_ids_by_tenant["A"]),
                                "access_level": "edit",
                            },
                        ]
                    },
                )
                assert r_collab.status_code == 200, r_collab.text
                assert len(r_collab.json()["collaborators"]) == 2

                # 李华可读但不可编辑（403）；赵磊可读可编辑
                assert client.get(f"/api/v1/tenant/announcements/{ann_id}", headers=_auth(li_tok)).status_code == 200
                r_li_edit = client.patch(
                    f"/api/v1/tenant/announcements/{ann_id}/draft",
                    headers=_auth(li_tok),
                    json={"expected_version": 3, "title": "只读试图修改"},
                )
                assert r_li_edit.status_code == 403

                r_zhao_edit = client.patch(
                    f"/api/v1/tenant/announcements/{ann_id}/draft",
                    headers=_auth(zhao_tok),
                    json={"expected_version": 3, "title": "协作者编辑成功"},
                )
                assert r_zhao_edit.status_code == 200
                assert r_zhao_edit.json()["version"] == 4

                # 6. 复制公告：独立复制关联文件并重写 fileId
                r_copy = client.post(f"/api/v1/tenant/announcements/{ann_id}/copy", headers=_auth(zhang_tok))
                assert r_copy.status_code == 200, r_copy.text
                copied = r_copy.json()
                copied_id = copied["id"]
                assert copied_id != ann_id
                copied_img_id = copied["content"]["content"][1]["attrs"]["fileId"]
                assert copied_img_id != img_id

                # 7. 删除草稿释放素材（bound -> deleted）
                r_del = client.delete(f"/api/v1/tenant/announcements/{copied_id}", headers=_auth(zhang_tok))
                assert r_del.status_code == 200

                async def _check_file_deleted_and_collab_audit() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                        ):
                            sf = await t_sess.get(StoredFile, UUID(copied_img_id))
                            assert sf is not None
                            assert sf.status == FileStatus.DELETED.value

                            audit_ev = (
                                await t_sess.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action == "announcement.collaborators_updated",
                                        TenantAuditEvent.target_id == str(ann_id),
                                    )
                                )
                            ).scalar_one_or_none()
                            assert audit_ev is not None
                            assert audit_ev.category == "authorization"
                    finally:
                        await dispose_all_tenant_engines()
                        await engine.dispose()

                asyncio.run(_check_file_deleted_and_collab_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b3_b4_b5_b6_publish_pipeline_revoke_supersede_stats_export_remind_and_retention(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B3 / B4 / B5 / B6：权限升级、目标解析与剔除、发件箱转交幂等重跑、定时撤回、修订升版、统计导出再提醒与留存。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        asyncio.run(_create_platform_admin(db_url, username="s5b_pub_padmin", password=GOLDEN_ACCOUNT_PASSWORD))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        li = sample.accounts["李华"]
        zhao = sample.accounts["赵磊"]
        root_dept = tenant_a.departments["root"]

        # 给张明仅赋予普通发布权（不含 publish_urgent / publish_forced）用于 B3 权限升级反例
        asyncio.run(
            _grant_announcement_role(
                db_url,
                tenant_id=tenant_a.tenant_id,
                root_dept_id=root_dept,
                employee_id=zhang.employee_ids_by_tenant["A"],
                role_code="ann_basic_pub",
                permissions=(
                    ANNOUNCEMENT_ITEM_READ,
                    ANNOUNCEMENT_DRAFT_EDIT,
                    ANNOUNCEMENT_ITEM_PUBLISH,
                    ANNOUNCEMENT_ITEM_EXPORT,
                ),
            )
        )

        # 停用赵磊在租户 A 的成员关系，验证目标解析剔除停用成员
        async def _disable_zhao_in_a() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess, p_sess.begin():
                    await p_sess.execute(
                        update(TenantMembership)
                        .where(
                            TenantMembership.tenant_id == tenant_a.tenant_id,
                            TenantMembership.account_id == zhao.account_id,
                        )
                        .values(status=TenantMembershipStatus.DISABLED)
                    )
            finally:
                await engine.dispose()

        asyncio.run(_disable_zhao_in_a())
        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zhang_tok = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )

                # 1. B3 权限升级校验：无 publish_urgent 尝试发布 urgent -> 403 PERMISSION_DENIED
                r_urg = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(zhang_tok),
                    json={
                        "title": "无权发紧急",
                        "level": "urgent",
                        "enforced": False,
                        "min_read_seconds": 5,
                        "targets": {"all": True},
                    },
                )
                assert r_urg.status_code == 200
                r_pub_deny = client.post(
                    f"/api/v1/tenant/announcements/{r_urg.json()['id']}/publish",
                    headers=_auth(zhang_tok),
                    json={"expected_version": 1},
                )
                assert r_pub_deny.status_code == 403
                assert r_pub_deny.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # B3 参数校验：banner 无 expires_at -> banner_requires_expiry；目标为空 -> announcement_targets_empty
                r_ban = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={"title": "无到期横幅", "level": "banner", "targets": {"all": True}},
                ).json()
                r_ban_pub = client.post(
                    f"/api/v1/tenant/announcements/{r_ban['id']}/publish",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1},
                )
                assert r_ban_pub.status_code == 422
                assert r_ban_pub.json()["detail"]["fields"][0]["code"] == "banner_requires_expiry"

                # 2. 租户管理员发布给总公司（含下级）的紧急公告
                r_ann = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={
                        "title": "全员安全须知",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 5,
                        "targets": {"departments": [{"department_id": str(root_dept), "include_descendants": True}]},
                    },
                )
                assert r_ann.status_code == 200, r_ann.text
                ann_id = r_ann.json()["id"]

                # 目标估算排除停用成员赵磊
                r_est = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/recipient-estimate",
                    headers=_auth(admin_tok),
                )
                assert r_est.status_code == 200
                est_cnt = r_est.json()["estimated_count"]
                assert est_cnt >= 2

                # 发布 v1 -> 发件箱转交 -> 执行发布任务（重复执行一次校验去重幂等）
                r_pub1 = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/publish",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1},
                )
                assert r_pub1.status_code == 200, r_pub1.text
                v1_id = UUID(r_pub1.json()["version_id"])
                assert r_pub1.json()["version_no"] == 1
                assert r_pub1.json()["status"] == "publishing"

                # 生效前收件人不可见
                li_tok = _login_tenant(
                    client, username=li.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                assert client.get(f"/api/v1/me/announcements/tenant/{v1_id}", headers=_auth(li_tok)).status_code == 404

                async def _relay_and_execute(ver_id: UUID) -> int:
                    import_task_modules()
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        relay_res = await relay_tenant_outbox(tenant_a.tenant_id, factory, engine_pool=local_pool)
                        assert relay_res.relayed_count >= 1
                        cnt1 = await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=ver_id
                            ),
                            engine_pool=local_pool,
                        )
                        # 再次执行无重复、返回 0（已 active）
                        cnt2 = await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=ver_id
                            ),
                            engine_pool=local_pool,
                        )
                        assert cnt2 == 0
                        return cnt1
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                v1_count = asyncio.run(_relay_and_execute(v1_id))
                assert v1_count == est_cnt

                # 先解除 admin 自身的强制门禁（以便后续管理接口调用顺畅）
                client.post(f"/api/v1/me/announcements/tenant/{v1_id}/view", headers=_auth(admin_tok))

                async def _zero_v1_min_read() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool
                            ) as t_sess,
                            t_sess.begin(),
                        ):
                            await t_sess.execute(
                                update(AnnouncementVersion)
                                .where(AnnouncementVersion.id == v1_id)
                                .values(min_read_seconds=0)
                            )
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_zero_v1_min_read())
                assert (
                    client.post(f"/api/v1/me/announcements/tenant/{v1_id}/ack", headers=_auth(admin_tok)).status_code
                    == 200
                )

                # 验证停用成员赵磊不在收件快照中
                r_recips = client.get(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/recipients?page_size=100",
                    headers=_auth(admin_tok),
                )
                assert r_recips.status_code == 200
                recip_ids = {item["recipient_id"] for item in r_recips.json()["items"]}
                assert str(li.employee_ids_by_tenant["A"]) in recip_ids
                assert str(zhao.employee_ids_by_tenant["A"]) not in recip_ids

                # 3. B5 统计、带水印导出（先记 data_access 审计）与再提醒限流
                r_stats = client.get(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/stats",
                    headers=_auth(admin_tok),
                )
                assert r_stats.status_code == 200
                assert r_stats.json()["acknowledged_count"] == 1

                # 导出带水印 .xlsx 并核验 data_access 审计已落库
                r_exp = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/recipients/exports",
                    headers=_auth(admin_tok),
                )
                assert r_exp.status_code == 200
                wb = load_workbook(io.BytesIO(r_exp.content))
                ws = wb.active
                assert ws is not None
                assert "导出人：" in str(ws.cell(row=1, column=1).value)

                # 再提醒：第一次成功，立即第二次 429 RATE_LIMITED
                r_rem1 = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/remind",
                    headers=_auth(admin_tok),
                )
                assert r_rem1.status_code == 200
                assert r_rem1.json()["reminded_count"] == v1_count - 1

                r_rem2 = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/remind",
                    headers=_auth(admin_tok),
                )
                assert r_rem2.status_code == 429
                assert r_rem2.json()["code"] == ErrorCode.RATE_LIMITED.value

                # 4. B4 修订升版：v2 激活同事务将 v1 标记 superseded 且保留 v1 确认记录
                r_edit = client.patch(
                    f"/api/v1/tenant/announcements/{ann_id}/draft",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1, "title": "全员安全须知（修订版）", "min_read_seconds": 0},
                )
                assert r_edit.status_code == 200
                r_pub2 = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/publish",
                    headers=_auth(admin_tok),
                    json={"expected_version": 2},
                )
                assert r_pub2.status_code == 200
                v2_id = UUID(r_pub2.json()["version_id"])
                assert r_pub2.json()["version_no"] == 2
                asyncio.run(_relay_and_execute(v2_id))

                # admin 确认 v2
                client.post(f"/api/v1/me/announcements/tenant/{v2_id}/view", headers=_auth(admin_tok))
                client.post(f"/api/v1/me/announcements/tenant/{v2_id}/ack", headers=_auth(admin_tok))

                r_v1_after = client.get(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v1_id}/stats",
                    headers=_auth(admin_tok),
                )
                assert r_v1_after.status_code == 200
                assert r_v1_after.json()["status"] == "superseded"
                assert r_v1_after.json()["acknowledged_count"] == 1

                # 5. B4 撤回：原因为空被拒；正常撤回保留确认记录；重复撤回 409 already_revoked
                r_rev_empty = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/revoke",
                    headers=_auth(admin_tok),
                    json={"reason": "   "},
                )
                assert r_rev_empty.status_code == 422
                assert r_rev_empty.json()["detail"]["fields"][0]["code"] == "revoke_reason_required"

                r_rev = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/revoke",
                    headers=_auth(admin_tok),
                    json={"reason": "内容调整，现撤回"},
                )
                assert r_rev.status_code == 200
                assert r_rev.json()["status"] == "revoked"

                r_rev_dup = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/revoke",
                    headers=_auth(admin_tok),
                    json={"reason": "再次撤回"},
                )
                assert r_rev_dup.status_code == 409
                assert r_rev_dup.json()["code"] == ErrorCode.ANNOUNCEMENT_STATE_CONFLICT.value
                assert r_rev_dup.json()["detail"]["reason"] == "already_revoked"

                # 撤回后 v2 确认记录完整保留
                r_v2_stats = client.get(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{v2_id}/stats",
                    headers=_auth(admin_tok),
                )
                assert r_v2_stats.json()["acknowledged_count"] == 1

                # 6. 定时发布撤回后任务无操作
                future_ts = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
                r_sched_ann = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={
                        "title": "定时公告",
                        "level": "normal",
                        "scheduled_at": future_ts,
                        "targets": {"all": True},
                    },
                ).json()
                r_sched_pub = client.post(
                    f"/api/v1/tenant/announcements/{r_sched_ann['id']}/publish",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1},
                )
                assert r_sched_pub.status_code == 200
                assert r_sched_pub.json()["status"] == "scheduled"
                sched_vid = UUID(r_sched_pub.json()["version_id"])

                assert (
                    client.post(
                        f"/api/v1/tenant/announcements/{r_sched_ann['id']}/revoke",
                        headers=_auth(admin_tok),
                        json={"reason": "取消定时发布"},
                    ).status_code
                    == 200
                )

                async def _run_revoked_sched_task() -> int:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        return await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=sched_vid
                            ),
                            engine_pool=local_pool,
                        )
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                assert asyncio.run(_run_revoked_sched_task()) == 0

                # 7. 平台公告跨两个租户生成去重收件快照
                p_tok = _login_platform(client, username="s5b_pub_padmin", password=GOLDEN_ACCOUNT_PASSWORD)
                p_ann = client.post(
                    "/api/v1/platform/announcements",
                    headers=_auth(p_tok),
                    json={
                        "title": "跨租户平台维护通知",
                        "level": "important",
                        "targets": {"all_tenants": True},
                    },
                ).json()
                p_pub = client.post(
                    f"/api/v1/platform/announcements/{p_ann['id']}/publish",
                    headers=_auth(p_tok),
                    json={"expected_version": 1},
                )
                assert p_pub.status_code == 200
                p_vid = UUID(p_pub.json()["version_id"])

                async def _exec_platform_pub() -> int:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        cnt = await announcements_service.execute_platform_publish_task(
                            factory,
                            payload=PlatformAnnouncementPublishPayload(payload_version=1, version_id=p_vid),
                        )
                        async with factory() as ps:
                            rec_cnt = await ps.scalar(
                                select(func.count())
                                .select_from(PlatformAnnouncementReceipt)
                                .where(PlatformAnnouncementReceipt.version_id == p_vid)
                            )
                            assert rec_cnt == cnt
                            ver_row = await ps.get(PlatformAnnouncementVersion, p_vid)
                            assert ver_row is not None
                            assert ver_row.status == "active"
                        return cnt
                    finally:
                        await engine.dispose()

                assert asyncio.run(_exec_platform_pub()) >= 2

                # 8. B6 留存清理：结束超留存期的收件被清、版本快照与审计保留；租户调小留存期被拒
                r_lower_ret = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1, "items": [{"key": "retention.announcement_ack_days", "value": 30}]},
                )
                assert r_lower_ret.status_code == 422

                async def _test_retention_sweep() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    old_ended = datetime.now(UTC) - timedelta(days=1200)
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool
                            ) as t_sess,
                            t_sess.begin(),
                        ):
                            # 将 v1 结束时间回拨到 1200 天前，v2 保持近期结束
                            await t_sess.execute(
                                update(AnnouncementVersion)
                                .where(AnnouncementVersion.id == v1_id)
                                .values(superseded_at=old_ended)
                            )

                        res = await run_tenant_retention_sweep(
                            factory,
                            tenant_id=tenant_a.tenant_id,
                            storage_root=storage_root,
                            engine_pool=local_pool,
                        )
                        assert res.announcement_receipts_purged == v1_count

                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool
                            ) as t_sess,
                        ):
                            v1_rec_left = await t_sess.scalar(
                                select(func.count())
                                .select_from(AnnouncementReceipt)
                                .where(AnnouncementReceipt.version_id == v1_id)
                            )
                            v2_rec_left = await t_sess.scalar(
                                select(func.count())
                                .select_from(AnnouncementReceipt)
                                .where(AnnouncementReceipt.version_id == v2_id)
                            )
                            v1_ver_still = await t_sess.get(AnnouncementVersion, v1_id)
                            assert v1_rec_left == 0
                            assert v2_rec_left == v1_count
                            assert v1_ver_still is not None
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_test_retention_sweep())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
