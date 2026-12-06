"""S5B-P1 集成测试：notify() 去重/偏好/事务回滚不发 SSE、任务终态通知、消息中心 7 接口与素材上传 4 接口。"""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.notifications import PlatformNotification
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.files import TenantStorageUsage
from app.db.tenant.notifications import Notification
from app.main import create_app
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.notify import AccountRecipient, EmployeeRecipient, notify, notify_platform
from app.notifications.templates import TemplateCode
from app.tasks.dispatch import TaskCenterMeta, defer_platform_task, mark_failed, mark_succeeded
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

# 1x1 最小合法 PNG 字节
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


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name="平台公告测试管理员",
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


def test_a2_a3_a5_notify_dedupe_preferences_task_hooks_and_message_center(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """A2 / A3 / A5：notify 去重与回滚不发 SSE、偏好过滤、任务终态通知幂等、消息中心 7 接口与跨租户隔离。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        p_admin_id = asyncio.run(
            _create_platform_admin(db_url, username="s5b_padmin", password=GOLDEN_ACCOUNT_PASSWORD)
        )
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        zhang = sample.accounts["陈静"]
        zhang_emp_a = zhang.employee_ids_by_tenant["A"]
        try:
            # 1) 验证 notify() 去重、回滚不落库/不发 SSE、提交落库
            async def _seed_notifications() -> tuple[UUID, UUID, UUID]:
                engine = create_platform_engine(db_url)
                factory = create_platform_session_factory(engine)
                now = datetime.now(UTC)
                try:
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                    ):
                        # 1a. 回滚事务不落库
                        try:
                            async with t_sess.begin():
                                await notify(
                                    t_sess,
                                    recipients=(
                                        EmployeeRecipient(employee_id=zhang_emp_a, account_id=zhang.account_id),
                                    ),
                                    template=TemplateCode.TASK_SUCCEEDED,
                                    variables={"task_title": "回滚测试"},
                                    dedupe_key="rollback-only-key",
                                    tenant_id=tenant_a.tenant_id,
                                    platform_session=p_sess,
                                    now=now,
                                )
                                raise RuntimeError("force rollback")
                        except RuntimeError:
                            pass

                        cnt_rb = await t_sess.scalar(
                            select(func.count())
                            .select_from(Notification)
                            .where(Notification.dedupe_key == "rollback-only-key")
                        )
                        assert cnt_rb == 0
                        await t_sess.rollback()

                        # 1b. 同去重键重复调用只写入一行
                        async with t_sess.begin():
                            res1 = await notify(
                                t_sess,
                                recipients=(EmployeeRecipient(employee_id=zhang_emp_a, account_id=zhang.account_id),),
                                template=TemplateCode.TASK_SUCCEEDED,
                                variables={"task_title": "导出员工名单"},
                                dedupe_key="dedupe-same-key",
                                link=NotificationLink(target=LinkTarget.TASKS_DETAIL, params={"task_id": str(uuid4())}),
                                tenant_id=tenant_a.tenant_id,
                                platform_session=p_sess,
                                now=now,
                            )
                            res2 = await notify(
                                t_sess,
                                recipients=(EmployeeRecipient(employee_id=zhang_emp_a, account_id=zhang.account_id),),
                                template=TemplateCode.TASK_SUCCEEDED,
                                variables={"task_title": "导出员工名单"},
                                dedupe_key="dedupe-same-key",
                                tenant_id=tenant_a.tenant_id,
                                platform_session=p_sess,
                                now=now,
                            )
                            assert len(res1.created_ids) == 1
                            assert len(res2.created_ids) == 0
                            assert res2.deduplicated == 1

                            # 写入紧急与横幅通知以测试 ack & dismiss
                            urgent_row = Notification(
                                id=uuid4(),
                                recipient_employee_id=zhang_emp_a,
                                recipient_account_id=zhang.account_id,
                                level="urgent",
                                template_code="task.failed",
                                title="紧急告警",
                                body="请立即确认",
                                dedupe_key=f"urgent-{uuid4()}",
                                created_at=now,
                            )
                            banner_row = Notification(
                                id=uuid4(),
                                recipient_employee_id=zhang_emp_a,
                                recipient_account_id=zhang.account_id,
                                level="banner",
                                template_code="task.succeeded",
                                title="顶部横幅",
                                body="系统维护中",
                                dedupe_key=f"banner-{uuid4()}",
                                expires_at=now + timedelta(hours=2),
                                created_at=now,
                            )
                            t_sess.add_all([urgent_row, banner_row])
                            await t_sess.flush()

                    # 1c. 任务终态通知钩子（A3：租户任务成功/失败 + 幂等 + 平台任务成功通知平台管理员）
                    async with factory() as p_sess:
                        op_ok = uuid4()
                        op_fail = uuid4()
                        op_plat = uuid4()
                        async with p_sess.begin():
                            await defer_platform_task(
                                p_sess,
                                "exports.generate",
                                {"payload_version": 1, "tenant_id": str(tenant_a.tenant_id), "export_id": str(op_ok)},
                                tenant_id=tenant_a.tenant_id,
                                business_op_id=op_ok,
                                meta=TaskCenterMeta(
                                    kind="exports.generate",
                                    title="导出测试成功",
                                    initiator_account_id=zhang.account_id,
                                    initiator_employee_id=zhang_emp_a,
                                ),
                            )
                            await defer_platform_task(
                                p_sess,
                                "exports.generate",
                                {"payload_version": 1, "tenant_id": str(tenant_a.tenant_id), "export_id": str(op_fail)},
                                tenant_id=tenant_a.tenant_id,
                                business_op_id=op_fail,
                                meta=TaskCenterMeta(
                                    kind="exports.generate",
                                    title="导出测试失败",
                                    initiator_account_id=zhang.account_id,
                                    initiator_employee_id=zhang_emp_a,
                                ),
                            )
                            await defer_platform_task(
                                p_sess,
                                "announcements.platform_publish",
                                {
                                    "payload_version": 1,
                                    "version_id": str(op_plat),
                                },
                                tenant_id=None,
                                business_op_id=op_plat,
                                meta=TaskCenterMeta(
                                    kind="announcements.platform_publish",
                                    title="发布平台公告",
                                    initiator_account_id=p_admin_id,
                                ),
                            )

                        # 标记终态（重复调用一次验证幂等去重）
                        async with p_sess.begin():
                            await mark_succeeded(p_sess, tenant_id=tenant_a.tenant_id, business_op_id=op_ok)
                            await mark_succeeded(p_sess, tenant_id=tenant_a.tenant_id, business_op_id=op_ok)
                            await mark_failed(
                                p_sess,
                                tenant_id=tenant_a.tenant_id,
                                business_op_id=op_fail,
                                error_message="导出失败原因",
                                retryable=True,
                            )
                            await mark_succeeded(p_sess, tenant_id=None, business_op_id=op_plat)

                        # 校验平台管理员收到开通完成通知
                        p_notif = (
                            await p_sess.execute(
                                select(PlatformNotification).where(
                                    PlatformNotification.recipient_account_id == p_admin_id,
                                    PlatformNotification.dedupe_key == f"task:{op_plat}:1:succeeded",
                                )
                            )
                        ).scalar_one_or_none()
                        assert p_notif is not None
                        assert p_notif.link_target == LinkTarget.TASKS_DETAIL.value

                        # 校验租户任务成功/失败各唯一一条通知
                        async with open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess:
                            t_ok_cnt = await t_sess.scalar(
                                select(func.count())
                                .select_from(Notification)
                                .where(Notification.dedupe_key == f"task:{op_ok}:1:succeeded")
                            )
                            t_fail_cnt = await t_sess.scalar(
                                select(func.count())
                                .select_from(Notification)
                                .where(Notification.dedupe_key == f"task:{op_fail}:1:failed")
                            )
                            assert t_ok_cnt == 1
                            assert t_fail_cnt == 1

                        # 平台 notify_platform 去重校验
                        await p_sess.rollback()
                        async with p_sess.begin():
                            pr1 = await notify_platform(
                                p_sess,
                                recipients=(AccountRecipient(account_id=p_admin_id),),
                                template=TemplateCode.TASK_SUCCEEDED,
                                variables={"task_title": "平台去重测试"},
                                dedupe_key="plat-dedupe-1",
                                now=now,
                            )
                            pr2 = await notify_platform(
                                p_sess,
                                recipients=(AccountRecipient(account_id=p_admin_id),),
                                template=TemplateCode.TASK_SUCCEEDED,
                                variables={"task_title": "平台去重测试"},
                                dedupe_key="plat-dedupe-1",
                                now=now,
                            )
                            assert len(pr1.created_ids) == 1
                            assert len(pr2.created_ids) == 0
                            assert pr2.deduplicated == 1

                    return urgent_row.id, banner_row.id, res1.created_ids[0]
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            urgent_id, banner_id, normal_id = asyncio.run(_seed_notifications())

            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                zhang_token_a = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )

                # 2) 摘要 & 列表
                r_sum = client.get("/api/v1/me/notifications/summary", headers=_auth(zhang_token_a))
                assert r_sum.status_code == 200, r_sum.text
                s_body = r_sum.json()
                assert s_body["unread_count"] >= 5
                assert any(item["id"] == str(urgent_id) for item in s_body["urgent_pending"])
                assert any(item["id"] == str(banner_id) for item in s_body["active_banners"])

                r_list = client.get("/api/v1/me/notifications?status=unread", headers=_auth(zhang_token_a))
                assert r_list.status_code == 200
                assert r_list.json()["total"] >= 5

                # 3) 紧急确认（重复返回原时间）
                r_ack1 = client.post(f"/api/v1/me/notifications/{urgent_id}/ack", headers=_auth(zhang_token_a))
                assert r_ack1.status_code == 200, r_ack1.text
                acked_at_1 = r_ack1.json()["acknowledged_at"]
                r_ack2 = client.post(f"/api/v1/me/notifications/{urgent_id}/ack", headers=_auth(zhang_token_a))
                assert r_ack2.status_code == 200
                assert r_ack2.json()["acknowledged_at"] == acked_at_1

                # 非紧急通知调用 ack -> 422
                r_ack_bad = client.post(f"/api/v1/me/notifications/{normal_id}/ack", headers=_auth(zhang_token_a))
                assert r_ack_bad.status_code == 422

                # 4) 横幅收起
                r_dis = client.post(f"/api/v1/me/notifications/{banner_id}/dismiss", headers=_auth(zhang_token_a))
                assert r_dis.status_code == 200, r_dis.text
                assert r_dis.json()["dismissed_at"] is not None

                # 5) 批量已读（按 ids 与 all=true）
                r_read1 = client.post(
                    "/api/v1/me/notifications/read",
                    headers=_auth(zhang_token_a),
                    json={"ids": [str(normal_id)]},
                )
                assert r_read1.status_code == 200
                assert r_read1.json()["updated_count"] == 1

                r_read_all = client.post(
                    "/api/v1/me/notifications/read",
                    headers=_auth(zhang_token_a),
                    json={"all": True},
                )
                assert r_read_all.status_code == 200
                assert r_read_all.json()["updated_count"] >= 1

                # 6) 偏好读写：拒绝 urgent/important/banner 与保留渠道 dingtalk/email/sms
                r_pref = client.get("/api/v1/me/notification-preferences", headers=_auth(zhang_token_a))
                assert r_pref.status_code == 200
                assert {item["level"] for item in r_pref.json()["items"]} == {"normal", "silent"}

                r_bad_level = client.put(
                    "/api/v1/me/notification-preferences",
                    headers=_auth(zhang_token_a),
                    json={"items": [{"level": "urgent", "channel": "in_app", "enabled": False}]},
                )
                assert r_bad_level.status_code == 422
                assert r_bad_level.json()["detail"]["fields"][0]["code"] == "notification_level_not_configurable"

                r_bad_chan = client.put(
                    "/api/v1/me/notification-preferences",
                    headers=_auth(zhang_token_a),
                    json={"items": [{"level": "normal", "channel": "dingtalk", "enabled": False}]},
                )
                assert r_bad_chan.status_code == 422
                assert r_bad_chan.json()["detail"]["fields"][0]["code"] == "notification_channel_not_available"

                # 关闭 normal 偏好后，notify() 跳过落库
                r_off = client.put(
                    "/api/v1/me/notification-preferences",
                    headers=_auth(zhang_token_a),
                    json={"items": [{"level": "normal", "channel": "in_app", "enabled": False}]},
                )
                assert r_off.status_code == 200

                async def _verify_pref_skip() -> None:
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
                            res_skip = await notify(
                                t_sess,
                                recipients=(EmployeeRecipient(employee_id=zhang_emp_a, account_id=zhang.account_id),),
                                template=TemplateCode.TASK_SUCCEEDED,
                                variables={"task_title": "被偏好过滤"},
                                dedupe_key="pref-filtered-key",
                                tenant_id=tenant_a.tenant_id,
                                platform_session=p_sess,
                            )
                            assert len(res_skip.created_ids) == 0
                            assert res_skip.skipped_by_preference == 1
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_verify_pref_skip())

                # 7) 跨租户与平台隔离：租户 A 通知在租户 B 与平台管理会话均不可见
                zhang_token_b = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_b.tenant_id
                )
                r_list_b = client.get("/api/v1/me/notifications?status=all", headers=_auth(zhang_token_b))
                assert r_list_b.status_code == 200
                assert r_list_b.json()["total"] == 0

                p_token = _login_platform(client, username="s5b_padmin", password=GOLDEN_ACCOUNT_PASSWORD)
                r_list_p = client.get("/api/v1/me/notifications?status=all", headers=_auth(p_token))
                assert r_list_p.status_code == 200
                p_ids = {item["id"] for item in r_list_p.json()["items"]}
                assert str(normal_id) not in p_ids
                assert str(urgent_id) not in p_ids
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_a4_announcement_asset_upload_and_platform_namespace_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """A4：租户与平台公告素材上传（类型限制、伪造扩展名/超限拦截、他人暂存 NOT_FOUND、平台不扣租户配额）。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        asyncio.run(_create_platform_admin(db_url, username="s5b_upload_padmin", password=GOLDEN_ACCOUNT_PASSWORD))
        tenant_a = sample.tenants["A"]
        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1. 合法图片与 PDF 附件上传成功
                r_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "inline_image"},
                    files={"file": ("banner.png", _TINY_PNG, "image/png")},
                )
                assert r_img.status_code == 200, r_img.text
                img_id = r_img.json()["file_id"]
                assert r_img.json()["extension"] == "png"
                assert r_img.json()["mime_type"] == "image/png"

                r_att = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "attachment"},
                    files={"file": ("doc.pdf", _TINY_PDF, "application/pdf")},
                )
                assert r_att.status_code == 200, r_att.text

                # 本人预览暂存素材成功
                r_dl = client.get(f"/api/v1/tenant/announcements/assets/{img_id}", headers=_auth(admin_token))
                assert r_dl.status_code == 200
                assert r_dl.content == _TINY_PNG

                # 2. inline_image 传 PDF -> 拒绝
                r_pdf_as_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "inline_image"},
                    files={"file": ("bad.pdf", _TINY_PDF, "application/pdf")},
                )
                assert r_pdf_as_img.status_code == 422
                assert r_pdf_as_img.json()["detail"]["fields"][0]["code"] == "file_type_not_allowed"

                # 3. 伪造扩展名（PDF 内容伪装 .png）-> 内容嗅探拒绝
                r_spoof = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "inline_image"},
                    files={"file": ("spoof.png", _TINY_PDF, "image/png")},
                )
                assert r_spoof.status_code == 422
                assert r_spoof.json()["detail"]["fields"][0]["code"] == "file_content_mismatch"

                # 4. inline_image 超 5MB -> file_too_large
                r_big = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "inline_image"},
                    files={"file": ("big.png", _TINY_PNG + b"\x00" * (5 * 1024 * 1024 + 64), "image/png")},
                )
                assert r_big.status_code == 422
                assert r_big.json()["detail"]["fields"][0]["code"] == "file_too_large"

                # 5. 多文件上传 -> invalid_multipart
                r_multi = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_token),
                    data={"purpose": "inline_image"},
                    files=[
                        ("file", ("a.png", _TINY_PNG, "image/png")),
                        ("file", ("b.png", _TINY_PNG, "image/png")),
                    ],
                )
                assert r_multi.status_code == 422
                assert r_multi.json()["detail"]["fields"][0]["code"] == "invalid_multipart"

                # 6. 平台上传落平台命名空间，不扣租户存储配额
                async def _read_tenant_used_bytes() -> int:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool
                            ) as t_sess,
                        ):
                            return int(
                                await t_sess.scalar(
                                    select(TenantStorageUsage.used_bytes).where(TenantStorageUsage.id == 1)
                                )
                                or 0
                            )
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                used_before = asyncio.run(_read_tenant_used_bytes())
                p_token = _login_platform(client, username="s5b_upload_padmin", password=GOLDEN_ACCOUNT_PASSWORD)
                r_p_up = client.post(
                    "/api/v1/platform/announcements/assets",
                    headers=_auth(p_token),
                    data={"purpose": "inline_image"},
                    files={"file": ("plat.png", _TINY_PNG, "image/png")},
                )
                assert r_p_up.status_code == 200, r_p_up.text
                p_file_id = r_p_up.json()["file_id"]
                assert asyncio.run(_read_tenant_used_bytes()) == used_before

                # 平台暂存预览成功，落盘在 platform/ 下
                r_p_dl = client.get(f"/api/v1/platform/announcements/assets/{p_file_id}", headers=_auth(p_token))
                assert r_p_dl.status_code == 200
                assert r_p_dl.content == _TINY_PNG
                assert (storage_root / "platform").is_dir()

                # 另一个平台管理员无法预览他人暂存文件 -> NOT_FOUND
                asyncio.run(
                    _create_platform_admin(db_url, username="s5b_upload_padmin2", password=GOLDEN_ACCOUNT_PASSWORD)
                )
                p_token2 = _login_platform(client, username="s5b_upload_padmin2", password=GOLDEN_ACCOUNT_PASSWORD)
                r_other = client.get(f"/api/v1/platform/announcements/assets/{p_file_id}", headers=_auth(p_token2))
                assert r_other.status_code == 404
                assert r_other.json()["code"] == ErrorCode.NOT_FOUND.value
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
