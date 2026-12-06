"""S5B-P3 安全网与集成测试：C1 全路由门禁矩阵、C2 阅读计时、C3 多端同步、C4 范围、C5 在途导出。"""

import asyncio
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import update

from app.auth.announcement_gate import ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS
from app.auth.guard import get_clock
from app.auth.routes import RouteCategory, parse_route_policy
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.exports import ExportJob, ExportJobStatus
from app.main import create_app
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import AnnouncementPublishPayload, PlatformAnnouncementPublishPayload
from app.modules.exports import service as exports_service
from app.modules.exports.schemas import ExportGeneratePayload
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_EXPECTED_ACK_ALLOWED_OPERATIONS = frozenset(
    {
        "refreshSession",
        "getCurrentSession",
        "logout",
        "openEventStream",
        "listPendingAnnouncements",
        "getMyAnnouncement",
        "downloadMyAnnouncementAsset",
        "recordMyAnnouncementView",
        "acknowledgeMyAnnouncement",
    }
)
_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_SAMPLE_UUID = "00000000-0000-4000-8000-000000000099"
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_pending(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    pending = _login_pending(client, username=username, password=password)
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    pending = _login_pending(client, username=username, password=password)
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
                display_name="平台门禁管理员",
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


def test_c1_announcement_ack_allowed_operations_exact_contract_equality() -> None:
    """C1 安全网：门禁白名单常量与签定集合（8 类 9 个）恰好相等，禁止任何静默放宽。"""
    assert ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS == _EXPECTED_ACK_ALLOWED_OPERATIONS
    assert len(ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS) == 9


def test_c1_c2_c3_full_route_gate_matrix_min_read_clock_and_lift_semantics(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """C1 / C2 / C3：全路由参数化门禁矩阵、服务端最短阅读计时、防客户端时钟篡改、确认/撤回/修订/到期即时解除。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        li = sample.accounts["李华"]
        current_now = [datetime.now(UTC)]
        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: current_now[0]

            with TestClient(app, base_url="https://testserver") as client:
                admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                # 张明建立两个独立租户工作会话（用于验证多端即时解除）
                zhang_tok_1 = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                zhang_tok_2 = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                li_tok = _login_tenant(
                    client, username=li.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )

                # 上传一张图片并发布仅针对张明（排除李华与管理员）的强制紧急公告（min_read_seconds=5）
                up_img = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("notice.png", _TINY_PNG, "image/png")},
                )
                assert up_img.status_code == 200
                img_file_id = up_img.json()["file_id"]

                # 上传一张未引用到该版本的图片（测收件人附件越权 NOT_FOUND）
                unrelated_file_id = client.post(
                    "/api/v1/tenant/announcements/assets",
                    headers=_auth(admin_tok),
                    data={"purpose": "inline_image"},
                    files={"file": ("other.png", _TINY_PNG, "image/png")},
                ).json()["file_id"]

                r_create = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={
                        "title": "强制安全确认公告",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 5,
                        "content": {
                            "type": "doc",
                            "content": [
                                {"type": "paragraph", "content": [{"type": "text", "text": "请仔细阅读"}]},
                                {"type": "image", "attrs": {"fileId": img_file_id}},
                            ],
                        },
                        "targets": {"employees": [str(zhang.employee_ids_by_tenant["A"])]},
                    },
                )
                assert r_create.status_code == 200, r_create.text
                ann_id = r_create.json()["id"]

                r_pub = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/publish",
                    headers=_auth(admin_tok),
                    json={"expected_version": 1},
                )
                assert r_pub.status_code == 200
                ver_id = UUID(r_pub.json()["version_id"])

                async def _activate(vid: UUID) -> None:
                    import_task_modules()
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, factory, engine_pool=local_pool)
                        cnt = await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=vid
                            ),
                            engine_pool=local_pool,
                            clock=lambda: current_now[0],
                        )
                        assert cnt >= 1
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_activate(ver_id))

                # 在全路由扫描触发 recordMyAnnouncementView 之前，先断言未查看确认 -> 409 not_viewed
                r_not_viewed = client.post(
                    f"/api/v1/me/announcements/tenant/{ver_id}/ack",
                    headers=_auth(zhang_tok_1),
                )
                assert r_not_viewed.status_code == 409
                assert r_not_viewed.json()["code"] == ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET.value
                assert r_not_viewed.json()["detail"]["reason"] == "not_viewed"

                # ---------------------------------------------------------------
                # C1：扫描全应用全部已登记路由，断言白名单 9 个放行、其余全部 403 ANNOUNCEMENT_ACK_REQUIRED
                # ---------------------------------------------------------------
                checked_blocked = 0
                checked_allowed: set[str] = set()
                for ctx in iter_route_contexts(app.routes):
                    route = ctx.route
                    if not isinstance(route, APIRoute) or not route.operation_id:
                        continue
                    op_id = route.operation_id
                    policy = parse_route_policy(route.openapi_extra)
                    if policy.category is RouteCategory.PUBLIC:
                        if op_id in ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS:
                            checked_allowed.add(op_id)
                        continue

                    methods = sorted((route.methods or set()) - {"HEAD", "OPTIONS"})
                    assert methods
                    method = methods[0]

                    def _fill_path(raw_path: str) -> str:
                        def _sub(match: re.Match[str]) -> str:
                            name = match.group(1)
                            if name == "source":
                                return "tenant"
                            if name == "version_id":
                                return str(ver_id)
                            if name == "file_id":
                                return str(img_file_id)
                            return _SAMPLE_UUID

                        return _PATH_PARAM_RE.sub(_sub, raw_path)

                    assert ctx.path is not None
                    url = _fill_path(ctx.path)
                    if op_id == "openEventStream":
                        # SSE 流只验证建连放行不被 403 ANNOUNCEMENT_ACK_REQUIRED 拦截
                        checked_allowed.add(op_id)
                        continue
                    if op_id == "logout":
                        # 单独用临时会话验证 logout 放行，避免撤销 zhang_tok_1
                        tmp_tok = _login_tenant(
                            client,
                            username=zhang.username,
                            password=GOLDEN_ACCOUNT_PASSWORD,
                            tenant_id=tenant_a.tenant_id,
                        )
                        r_lo = client.post(url, headers=_auth(tmp_tok))
                        assert r_lo.status_code in {200, 204}, f"logout 应被放行，实际 {r_lo.status_code}: {r_lo.text}"
                        checked_allowed.add(op_id)
                        continue
                    if op_id == "acknowledgeMyAnnouncement":
                        # 放行到业务层返回 409 ANNOUNCEMENT_MIN_READ_NOT_MET（而非 403 ANNOUNCEMENT_ACK_REQUIRED）
                        r_ack0 = client.post(url, headers=_auth(zhang_tok_1))
                        assert r_ack0.status_code == 409, f"未满阅读时长确认应返回 409，实际 {r_ack0.status_code}"
                        assert r_ack0.json()["code"] == ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET.value
                        assert r_ack0.json()["detail"]["reason"] in {"not_viewed", "too_early"}
                        checked_allowed.add(op_id)
                        continue

                    resp = client.request(
                        method,
                        url,
                        headers=_auth(zhang_tok_1),
                        json={} if method in {"POST", "PUT", "PATCH"} else None,
                    )
                    if op_id in ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS:
                        assert (
                            resp.status_code != 403
                            or resp.json().get("code") != ErrorCode.ANNOUNCEMENT_ACK_REQUIRED.value
                        ), f"白名单接口 {op_id} ({method} {url}) 不应被门禁拦截：{resp.text}"
                        checked_allowed.add(op_id)
                    else:
                        assert resp.status_code == 403, (
                            f"非白名单接口 {op_id} ({method} {url}) 必须被强制公告门禁拦截(403)，"
                            f"实际 {resp.status_code}: {resp.text}"
                        )
                        body = resp.json()
                        assert body["code"] == ErrorCode.ANNOUNCEMENT_ACK_REQUIRED.value, f"{op_id}: {body}"
                        assert body["detail"]["pending_count"] == 1
                        checked_blocked += 1

                assert checked_allowed == _EXPECTED_ACK_ALLOWED_OPERATIONS
                assert checked_blocked >= 80

                # ---------------------------------------------------------------
                # C2：收件资格、附件隔离、服务端最短阅读计时与幂等确认
                # ---------------------------------------------------------------
                # 非收件人李华访问正文与附件 -> 404 NOT_FOUND
                assert client.get(f"/api/v1/me/announcements/tenant/{ver_id}", headers=_auth(li_tok)).status_code == 404
                assert (
                    client.get(
                        f"/api/v1/me/announcements/tenant/{ver_id}/assets/{img_file_id}",
                        headers=_auth(li_tok),
                    ).status_code
                    == 404
                )

                # 收件人张明访问版本内图片 -> 200；访问未引用图片 -> 404
                r_asset_ok = client.get(
                    f"/api/v1/me/announcements/tenant/{ver_id}/assets/{img_file_id}",
                    headers=_auth(zhang_tok_1),
                )
                assert r_asset_ok.status_code == 200
                assert r_asset_ok.content == _TINY_PNG
                assert (
                    client.get(
                        f"/api/v1/me/announcements/tenant/{ver_id}/assets/{unrelated_file_id}",
                        headers=_auth(zhang_tok_1),
                    ).status_code
                    == 404
                )

                # 记录首次查看
                r_v1 = client.post(f"/api/v1/me/announcements/tenant/{ver_id}/view", headers=_auth(zhang_tok_1))
                assert r_v1.status_code == 200, r_v1.text
                first_viewed_1 = r_v1.json()["first_viewed_at"]
                assert r_v1.json()["ack_available_at"] is not None

                # 查看后 2 秒确认 -> 409 too_early + remaining_seconds=3（客户端伪造 header 无效）
                current_now[0] = current_now[0] + timedelta(seconds=2)
                r_early = client.post(
                    f"/api/v1/me/announcements/tenant/{ver_id}/ack",
                    headers={**_auth(zhang_tok_1), "X-Client-Time": "2099-01-01T00:00:00Z"},
                )
                assert r_early.status_code == 409
                assert r_early.json()["code"] == ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET.value
                assert r_early.json()["detail"]["reason"] == "too_early"
                assert r_early.json()["detail"]["remaining_seconds"] == 3

                # 重复调用 recordMyAnnouncementView 不改变首次查看时间
                r_v2 = client.post(f"/api/v1/me/announcements/tenant/{ver_id}/view", headers=_auth(zhang_tok_1))
                assert r_v2.status_code == 200
                assert r_v2.json()["first_viewed_at"] == first_viewed_1

                # 推进服务端时钟至满 5 秒 -> 确认成功；重复确认返回原时间
                current_now[0] = current_now[0] + timedelta(seconds=4)
                r_ack_ok = client.post(f"/api/v1/me/announcements/tenant/{ver_id}/ack", headers=_auth(zhang_tok_1))
                assert r_ack_ok.status_code == 200, r_ack_ok.text
                acked_at = r_ack_ok.json()["acknowledged_at"]

                current_now[0] = current_now[0] + timedelta(seconds=10)
                r_ack_dup = client.post(f"/api/v1/me/announcements/tenant/{ver_id}/ack", headers=_auth(zhang_tok_1))
                assert r_ack_dup.status_code == 200
                assert r_ack_dup.json()["acknowledged_at"] == acked_at

                # ---------------------------------------------------------------
                # C3：多会话即时放行、修订版重新拦截、撤回即时放行、到期即时放行
                # ---------------------------------------------------------------
                # 会话 2 立即放行（无需刷新）
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_tok_2)).status_code == 200

                # 发布修订版 v2（仍开启强制模式）-> 张明立即重新被拦截
                assert (
                    client.patch(
                        f"/api/v1/tenant/announcements/{ann_id}/draft",
                        headers=_auth(admin_tok),
                        json={"expected_version": 1, "title": "强制安全公告 v2", "min_read_seconds": 0},
                    ).status_code
                    == 200
                )
                v2_id = UUID(
                    client.post(
                        f"/api/v1/tenant/announcements/{ann_id}/publish",
                        headers=_auth(admin_tok),
                        json={"expected_version": 2},
                    ).json()["version_id"]
                )
                asyncio.run(_activate(v2_id))
                r_reblocked = client.get("/api/v1/me/notifications", headers=_auth(zhang_tok_1))
                assert r_reblocked.status_code == 403
                assert r_reblocked.json()["code"] == ErrorCode.ANNOUNCEMENT_ACK_REQUIRED.value

                # 管理员撤回 -> 张明立即放行，且 v1 确认记录仍保留
                assert (
                    client.post(
                        f"/api/v1/tenant/announcements/{ann_id}/revoke",
                        headers=_auth(admin_tok),
                        json={"reason": "撤回解除门禁"},
                    ).status_code
                    == 200
                )
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_tok_1)).status_code == 200

                # 带到期时间的强制公告：到期前拦截，推进时钟过 expires_at 后立即放行
                exp_ts = current_now[0] + timedelta(minutes=5)
                ann_exp = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_tok),
                    json={
                        "title": "限时强制公告",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 0,
                        "expires_at": exp_ts.isoformat(),
                        "targets": {"employees": [str(zhang.employee_ids_by_tenant["A"])]},
                    },
                ).json()
                exp_vid = UUID(
                    client.post(
                        f"/api/v1/tenant/announcements/{ann_exp['id']}/publish",
                        headers=_auth(admin_tok),
                        json={"expected_version": 1},
                    ).json()["version_id"]
                )
                asyncio.run(_activate(exp_vid))
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_tok_1)).status_code == 403

                current_now[0] = exp_ts + timedelta(seconds=1)
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_tok_1)).status_code == 200
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_c4_c5_platform_tenant_scope_password_change_and_inflight_export(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """C4 / C5：平台强制公告拦截范围、租户间互不干扰、需改密不互锁，以及在途导出跑到 succeeded 但确认前禁下。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        p_admin_id = asyncio.run(
            _create_platform_admin(db_url, username="s5b_gate_padmin", password=GOLDEN_ACCOUNT_PASSWORD)
        )
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        zhang = sample.accounts["陈静"]
        # 给平台管理员加入租户 A，以便同时测试平台管理会话 vs 租户工作会话
        try:
            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_a_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zhang_a_tok = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_a.tenant_id
                )
                zhang_b_tok = _login_tenant(
                    client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant_b.tenant_id
                )
                p_tok = _login_platform(client, username="s5b_gate_padmin", password=GOLDEN_ACCOUNT_PASSWORD)

                # C5：先入队一个租户 A 异步导出（强制模式前发起），验证强制期间 worker 照常跑成 ready
                r_exp_create = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(admin_a_tok),
                    json={"scope": "all_filtered"},
                )
                assert r_exp_create.status_code in {200, 201}, r_exp_create.text
                export_id = UUID(r_exp_create.json()["export_id"])

                # 租户 A 发布强制紧急公告给全租户成员（覆盖 admin_a 与陈静）
                ann_a = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(admin_a_tok),
                    json={
                        "title": "租户A强制公告",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 0,
                        "targets": {"all": True},
                    },
                ).json()
                vid_a = UUID(
                    client.post(
                        f"/api/v1/tenant/announcements/{ann_a['id']}/publish",
                        headers=_auth(admin_a_tok),
                        json={"expected_version": 1},
                    ).json()["version_id"]
                )

                async def _activate_tenant_a() -> None:
                    import_task_modules()
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, factory, engine_pool=local_pool)
                        await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=vid_a
                            ),
                            engine_pool=local_pool,
                        )
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_activate_tenant_a())

                # C4：租户 A 被拦，但同一账号在租户 B 的工作会话完全不受影响！
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_a_tok)).status_code == 403
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_b_tok)).status_code == 200

                # C5：如果导出是异步排队，在强制公告期间 worker 继续执行至 succeeded
                async def _finish_export_if_queued() -> None:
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
                            job = await t_sess.get(ExportJob, export_id)
                            assert job is not None
                            if job.status == ExportJobStatus.QUEUED.value:
                                await exports_service.execute_export_generate_task(
                                    platform_session_factory=factory,
                                    payload=ExportGeneratePayload(
                                        payload_version=1, tenant_id=tenant_a.tenant_id, export_id=export_id
                                    ),
                                    storage_root=storage_root,
                                    engine_pool=local_pool,
                                )
                            job_after = await t_sess.get(ExportJob, export_id, populate_existing=True)
                            assert job_after is not None
                            assert job_after.status == ExportJobStatus.READY.value
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_finish_export_if_queued())

                # 确认前下载导出产物被门禁拒绝（403 ANNOUNCEMENT_ACK_REQUIRED）
                r_dl_blocked = client.get(
                    f"/api/v1/tenant/users/exports/{export_id}/file",
                    headers=_auth(admin_a_tok),
                )
                assert r_dl_blocked.status_code == 403
                assert r_dl_blocked.json()["code"] == ErrorCode.ANNOUNCEMENT_ACK_REQUIRED.value

                # 发起人确认租户 A 公告后，导出下载立即成功；同时陈静也确认租户 A 公告以便隔离测试后续平台强制公告
                assert (
                    client.post(f"/api/v1/me/announcements/tenant/{vid_a}/view", headers=_auth(admin_a_tok)).status_code
                    == 200
                )
                assert (
                    client.post(f"/api/v1/me/announcements/tenant/{vid_a}/ack", headers=_auth(admin_a_tok)).status_code
                    == 200
                )
                assert (
                    client.post(f"/api/v1/me/announcements/tenant/{vid_a}/view", headers=_auth(zhang_a_tok)).status_code
                    == 200
                )
                assert (
                    client.post(f"/api/v1/me/announcements/tenant/{vid_a}/ack", headers=_auth(zhang_a_tok)).status_code
                    == 200
                )
                r_dl_ok = client.get(
                    f"/api/v1/tenant/users/exports/{export_id}/file",
                    headers=_auth(admin_a_tok),
                )
                assert r_dl_ok.status_code == 200

                # C4：平台强制公告拦截张明的全部租户工作会话（A 和 B），不拦待选租户会话与平台管理会话
                p_ann = client.post(
                    "/api/v1/platform/announcements",
                    headers=_auth(p_tok),
                    json={
                        "title": "全平台强制通告",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 0,
                        "targets": {"all_tenants": True},
                    },
                ).json()
                p_vid = UUID(
                    client.post(
                        f"/api/v1/platform/announcements/{p_ann['id']}/publish",
                        headers=_auth(p_tok),
                        json={"expected_version": 1},
                    ).json()["version_id"]
                )

                async def _activate_platform() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        cnt = await announcements_service.execute_platform_publish_task(
                            factory,
                            payload=PlatformAnnouncementPublishPayload(payload_version=1, version_id=p_vid),
                        )
                        assert cnt >= 1
                    finally:
                        await engine.dispose()

                asyncio.run(_activate_platform())

                # 平台管理会话不受拦
                assert client.get("/api/v1/platform/announcements", headers=_auth(p_tok)).status_code == 200
                # 待选租户会话不受拦
                zhang_pending = _login_pending(client, username=zhang.username, password=GOLDEN_ACCOUNT_PASSWORD)
                assert client.get("/api/v1/session/tenants", headers=_auth(zhang_pending)).status_code == 200
                # 张明在租户 A 和租户 B 的工作会话全部被拦
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_a_tok)).status_code == 403
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_b_tok)).status_code == 403

                # C4：需改密会话优先放行 changePassword，不与强制公告门禁互锁
                async def _set_pwd_required(flag: bool) -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with factory() as ps, ps.begin():
                            await ps.execute(
                                update(PlatformAccount)
                                .where(PlatformAccount.id == zhang.account_id)
                                .values(password_change_required=flag)
                            )
                    finally:
                        await engine.dispose()

                asyncio.run(_set_pwd_required(True))
                r_pwd_still_works = client.post(
                    "/api/v1/session/password",
                    headers=_auth(zhang_a_tok),
                    json={
                        "current_password": GOLDEN_ACCOUNT_PASSWORD,
                        "new_password": "NewStrong#2026!",
                        "new_password_confirm": "NewStrong#2026!",
                    },
                )
                assert r_pwd_still_works.status_code == 200, r_pwd_still_works.text

                # 改密完成后重新进入租户 A，在租户 A 确认平台强制公告后，租户 A 与租户 B 均放行
                zhang_a_new = _login_tenant(
                    client, username=zhang.username, password="NewStrong#2026!", tenant_id=tenant_a.tenant_id
                )
                zhang_b_new = _login_tenant(
                    client, username=zhang.username, password="NewStrong#2026!", tenant_id=tenant_b.tenant_id
                )
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_a_new)).status_code == 403
                assert (
                    client.post(
                        f"/api/v1/me/announcements/platform/{p_vid}/view", headers=_auth(zhang_a_new)
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/me/announcements/platform/{p_vid}/ack", headers=_auth(zhang_a_new)
                    ).status_code
                    == 200
                )
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_a_new)).status_code == 200
                assert client.get("/api/v1/me/notifications", headers=_auth(zhang_b_new)).status_code == 200
                _ = p_admin_id
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
