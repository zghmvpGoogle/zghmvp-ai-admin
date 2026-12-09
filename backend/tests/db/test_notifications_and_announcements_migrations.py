"""通知与公告数据库约束与写一次触发器真实 PostgreSQL 18 测试（A1 / #115）。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.platform.announcements import (
    PlatformAnnouncement,
    PlatformAnnouncementReceipt,
    PlatformAnnouncementVersion,
)
from app.db.platform.notifications import PlatformNotification
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.announcements import Announcement, AnnouncementReceipt, AnnouncementVersion
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.notifications import Notification
from app.tenancy import dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def test_a1_announcement_constraints_and_write_once_triggers_real_pg(platform_admin_url: str) -> None:
    """A1：写一次触发器拒绝修改首次查看/确认时间；确认仅紧急、横幅必有到期、同公告至多一个 active 约束生效。"""

    async def _run() -> None:
        with temporary_platform_database(platform_admin_url, use_template=False) as (_db_name, db_url):
            sample = await build_golden_sample(db_url)
            tenant_a = sample.tenants["A"]
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            now = datetime.now(UTC)
            try:
                # 1. 平台库约束与写一次触发器
                async with factory() as p_sess:
                    admin_acc_id = tenant_a.initial_admin_account_id
                    # 1a. 非 urgent 通知不得写入 acknowledged_at
                    async with p_sess.begin_nested():
                        p_sess.add(
                            PlatformNotification(
                                id=uuid4(),
                                recipient_account_id=admin_acc_id,
                                level="normal",
                                template_code="task.succeeded",
                                title="测试",
                                body="正文",
                                dedupe_key=f"bad-ack-{uuid4()}",
                                acknowledged_at=now,
                            )
                        )
                        with pytest.raises(IntegrityError):
                            await p_sess.flush()

                    # 1b. 创建合法平台公告 + 两个版本测试约束
                    p_ann = PlatformAnnouncement(
                        id=uuid4(),
                        owner_account_id=admin_acc_id,
                        title="平台公告约束测试",
                        level="urgent",
                        enforced=True,
                        min_read_seconds=5,
                        targets={"all_tenants": True},
                    )
                    p_sess.add(p_ann)
                    await p_sess.flush()

                    # 1c. 横幅无 expires_at 被 CHECK 拒绝
                    async with p_sess.begin_nested():
                        p_sess.add(
                            PlatformAnnouncementVersion(
                                id=uuid4(),
                                announcement_id=p_ann.id,
                                version_no=99,
                                title="非法横幅",
                                content={"type": "doc"},
                                level="banner",
                                enforced=False,
                                min_read_seconds=0,
                                targets={"all_tenants": True},
                                expires_at=None,
                                status="active",
                                published_by_account_id=admin_acc_id,
                            )
                        )
                        with pytest.raises(IntegrityError):
                            await p_sess.flush()

                    # 1d. 同一公告不允许两个 active 版本（部分唯一索引）
                    p_ver1 = PlatformAnnouncementVersion(
                        id=uuid4(),
                        announcement_id=p_ann.id,
                        version_no=1,
                        title="版本1",
                        content={"type": "doc"},
                        level="urgent",
                        enforced=True,
                        min_read_seconds=5,
                        targets={"all_tenants": True},
                        status="active",
                        published_by_account_id=admin_acc_id,
                    )
                    p_sess.add(p_ver1)
                    await p_sess.flush()

                    async with p_sess.begin_nested():
                        p_sess.add(
                            PlatformAnnouncementVersion(
                                id=uuid4(),
                                announcement_id=p_ann.id,
                                version_no=2,
                                title="版本2并发active",
                                content={"type": "doc"},
                                level="urgent",
                                enforced=True,
                                min_read_seconds=5,
                                targets={"all_tenants": True},
                                status="active",
                                published_by_account_id=admin_acc_id,
                            )
                        )
                        with pytest.raises(IntegrityError):
                            await p_sess.flush()

                    # 1e. 平台收件记录写一次触发器：NULL -> non-NULL 允许，修改非空值被拒
                    p_rec = PlatformAnnouncementReceipt(
                        version_id=p_ver1.id,
                        recipient_account_id=admin_acc_id,
                        enforced=True,
                    )
                    p_sess.add(p_rec)
                    await p_sess.flush()

                    p_rec.first_viewed_at = now
                    await p_sess.flush()

                    with pytest.raises(DBAPIError):
                        async with p_sess.begin_nested():
                            await p_sess.execute(
                                text(
                                    "UPDATE platform_announcement_receipts "
                                    "SET first_viewed_at = :new_ts "
                                    "WHERE version_id = :vid AND recipient_account_id = :aid"
                                ),
                                {
                                    "new_ts": now + timedelta(seconds=10),
                                    "vid": p_ver1.id,
                                    "aid": admin_acc_id,
                                },
                            )

                    p_rec.acknowledged_at = now + timedelta(seconds=6)
                    await p_sess.flush()

                    with pytest.raises(DBAPIError):
                        async with p_sess.begin_nested():
                            await p_sess.execute(
                                text(
                                    "UPDATE platform_announcement_receipts "
                                    "SET acknowledged_at = NULL "
                                    "WHERE version_id = :vid AND recipient_account_id = :aid"
                                ),
                                {"vid": p_ver1.id, "aid": admin_acc_id},
                            )

                    await p_sess.rollback()

                # 2. 租户库约束与写一次触发器
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess) as t_sess,
                ):
                    emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.MEMBER.value).limit(1)
                        )
                    ).scalar_one()
                    assert emp.account_id is not None

                    # 2a. 租户通知：非 urgent 不得写入 acknowledged_at
                    async with t_sess.begin_nested():
                        t_sess.add(
                            Notification(
                                id=uuid4(),
                                recipient_employee_id=emp.id,
                                recipient_account_id=emp.account_id,
                                level="important",
                                template_code="task.succeeded",
                                title="测试",
                                body="正文",
                                dedupe_key=f"bad-t-ack-{uuid4()}",
                                acknowledged_at=now,
                            )
                        )
                        with pytest.raises(IntegrityError):
                            await t_sess.flush()

                    # 2b. 租户公告强制模式非 urgent 被拒
                    async with t_sess.begin_nested():
                        t_sess.add(
                            Announcement(
                                id=uuid4(),
                                owner_employee_id=emp.id,
                                title="非法强制",
                                level="important",
                                enforced=True,
                            )
                        )
                        with pytest.raises(IntegrityError):
                            await t_sess.flush()

                    # 2c. 租户收件记录写一次触发器
                    ann = Announcement(
                        id=uuid4(),
                        owner_employee_id=emp.id,
                        title="租户写一次测试",
                        level="urgent",
                        enforced=True,
                        min_read_seconds=5,
                        targets={"all": True},
                    )
                    t_sess.add(ann)
                    await t_sess.flush()
                    ver = AnnouncementVersion(
                        id=uuid4(),
                        announcement_id=ann.id,
                        version_no=1,
                        title="租户写一次测试",
                        content={"type": "doc"},
                        level="urgent",
                        enforced=True,
                        min_read_seconds=5,
                        targets={"all": True},
                        status="active",
                        published_by_employee_id=emp.id,
                    )
                    t_sess.add(ver)
                    await t_sess.flush()
                    rec = AnnouncementReceipt(
                        version_id=ver.id,
                        recipient_employee_id=emp.id,
                        recipient_account_id=emp.account_id,
                        enforced=True,
                    )
                    t_sess.add(rec)
                    await t_sess.flush()

                    rec.first_viewed_at = now
                    rec.acknowledged_at = now + timedelta(seconds=5)
                    await t_sess.flush()

                    with pytest.raises(DBAPIError):
                        async with t_sess.begin_nested():
                            await t_sess.execute(
                                text(
                                    "UPDATE announcement_receipts SET first_viewed_at = :ts "
                                    "WHERE version_id = :vid AND recipient_employee_id = :eid"
                                ),
                                {"ts": now + timedelta(seconds=20), "vid": ver.id, "eid": emp.id},
                            )

                    with pytest.raises(DBAPIError):
                        async with t_sess.begin_nested():
                            await t_sess.execute(
                                text(
                                    "UPDATE announcement_receipts SET acknowledged_at = :ts "
                                    "WHERE version_id = :vid AND recipient_employee_id = :eid"
                                ),
                                {"ts": now + timedelta(seconds=25), "vid": ver.id, "eid": emp.id},
                            )
                    await t_sess.rollback()
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

    asyncio.run(_run())
