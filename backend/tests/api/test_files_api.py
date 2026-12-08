"""文件配额存储、内容校验、流式上传限额、并发配额原子预占、双模式交付与管理端接口测试（#101 A1–A6）。"""

import asyncio
import secrets
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

from app.auth.guard import TenantContextDep
from app.auth.permissions import FILE_ITEM_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantWriteSession
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant
from app.db.tenant.files import FileCategory, StoredFile, TenantStorageUsage
from app.main import create_app
from app.modules.files import service as files_service
from app.modules.files.service import UploadPurpose
from app.modules.files.storage import StorageNamespace, validate_storage_key
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


def _build_settings(
    db_url: str,
    storage_root: Path,
    *,
    delivery_mode: FileDeliveryMode = FileDeliveryMode.DIRECT,
) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=delivery_mode,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _attach_test_upload_probe(app: FastAPI, storage_root: Path) -> None:
    """挂载仅测试用的探针路由，通过真实 HTTP 流式请求验证 stage_upload 校验与流式限额。"""

    @app.post(
        "/api/v1/_test/upload-probe",
        openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_READ),
    )
    async def _probe_upload(
        request: Request,
        ctx: TenantContextDep,
        platform_session: PlatformSessionDep,
        tenant_session: TenantWriteSession,
        filename: str = "upload.bin",
        purpose: UploadPurpose = "general",
    ) -> dict[str, object]:
        assert ctx.account_id is not None
        stored, _final_path = await files_service.stage_upload(
            tenant_session,
            platform_session,
            tenant_id=ctx.tenant_id,
            owner_account_id=ctx.account_id,
            owner_employee_id=ctx.employee_id,
            purpose=purpose,
            filename=filename,
            declared_content_type=request.headers.get("content-type"),
            chunks=request.stream(),
            storage_root=storage_root,
        )
        await tenant_session.commit()
        return {"id": str(stored.id), "size_bytes": stored.size_bytes, "mime_type": stored.mime_type}


def test_a2_a3_a5_a6_upload_validation_size_limit_delivery_and_files_api(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """A2/A3/A5/A6：HTTP 上传白名单与嗅探、流式超限无 .tmp 残留、direct/x_accel 交付与文件管理接口。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        try:
            settings = _build_settings(db_url, storage_root, delivery_mode=FileDeliveryMode.DIRECT)
            app = create_app(settings=settings)
            _attach_test_upload_probe(app, storage_root)

            with TestClient(app, base_url="https://testserver") as client:
                admin_token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                # 无 file:item:read 权限的普通成员（李华）应被 403 拒绝
                member_token = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_denied = client.get("/api/v1/tenant/files/usage", headers=_auth(member_token))
                assert r_denied.status_code == 403
                assert r_denied.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # A2: 改名伪装为 png 的 SVG -> 422 VALIDATION_FAILED
                r_svg = client.post(
                    "/api/v1/_test/upload-probe?filename=evil.png",
                    headers={**_auth(admin_token), "Content-Type": "image/png"},
                    content=b"<svg><script>alert(1)</script></svg>",
                )
                assert r_svg.status_code == 422
                assert r_svg.json()["code"] == ErrorCode.VALIDATION_FAILED.value

                # A2: 不在允许扩展名集合的 .exe -> 422 VALIDATION_FAILED
                r_exe = client.post(
                    "/api/v1/_test/upload-probe?filename=run.exe",
                    headers={**_auth(admin_token), "Content-Type": "application/octet-stream"},
                    content=b"MZ\x90\x00\x03",
                )
                assert r_exe.status_code == 422
                assert r_exe.json()["code"] == ErrorCode.VALIDATION_FAILED.value

                # A2: 合法 PNG 上传成功
                png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
                r_ok = client.post(
                    "/api/v1/_test/upload-probe?filename=avatar.png",
                    headers={**_auth(admin_token), "Content-Type": "image/png"},
                    content=png_bytes,
                )
                assert r_ok.status_code == 200, r_ok.text
                uploaded_id = UUID(r_ok.json()["id"])
                assert r_ok.json()["size_bytes"] == len(png_bytes)
                assert r_ok.json()["mime_type"] == "image/png"

                # A3: 租户收紧 upload.max_inline_image_mb = 1 后，上传 > 1MB 图片被流式拦截且无 .tmp 残留
                r_get_cfg = client.get("/api/v1/tenant/settings", headers=_auth(admin_token))
                assert r_get_cfg.status_code == 200, r_get_cfg.text
                cfg_version = int(r_get_cfg.json()["config_version"])
                r_cfg = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(admin_token),
                    json={
                        "expected_version": cfg_version,
                        "changes": [
                            {"key": "upload.max_inline_image_mb", "action": "set", "value": 1},
                        ],
                    },
                )
                assert r_cfg.status_code == 200, r_cfg.text
                oversized_png = b"\x89PNG\r\n\x1a\n" + (b"\x01" * (1024 * 1024 + 128))
                r_too_big = client.post(
                    "/api/v1/_test/upload-probe?filename=big.png&purpose=inline_image",
                    headers={**_auth(admin_token), "Content-Type": "image/png"},
                    content=oversized_png,
                )
                assert r_too_big.status_code == 422
                assert r_too_big.json()["code"] == ErrorCode.VALIDATION_FAILED.value
                # 确保 .tmp 目录中无临时文件残留
                assert [p for p in storage_root.rglob("*") if p.is_file() and ".tmp" in p.parts] == []

                # A6: getTenantStorageUsage & listTenantFiles（不泄露 storage_key / sha256）
                r_usage = client.get("/api/v1/tenant/files/usage", headers=_auth(admin_token))
                assert r_usage.status_code == 200, r_usage.text
                usage_body = r_usage.json()
                assert usage_body["used_bytes"] == len(png_bytes)
                assert usage_body["file_count"] == 1
                assert usage_body["quota_bytes"] > 0

                r_list = client.get("/api/v1/tenant/files", headers=_auth(admin_token))
                assert r_list.status_code == 200, r_list.text
                list_body = r_list.json()
                assert list_body["total"] == 1
                item = list_body["items"][0]
                assert item["file_id"] == str(uploaded_id)
                assert item["original_name"] == "avatar.png"
                assert "storage_key" not in item
                assert "sha256" not in item

            # A5: 验证 direct 与 x_accel 交付响应头，且响应中绝不泄露绝对物理路径
            async def _verify_delivery_and_recalc() -> None:
                platform_engine = create_platform_engine(db_url)
                platform_factory = create_platform_session_factory(platform_engine)
                pool = TenantEnginePool()
                try:
                    async with (
                        platform_factory() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        stored = (await ts.execute(select(StoredFile).where(StoredFile.id == uploaded_id))).scalar_one()
                        validate_storage_key(StorageNamespace.tenant(tenant_a.tenant_id), stored.storage_key)

                        resp_direct = await files_service.deliver(
                            stored,
                            tenant_id=tenant_a.tenant_id,
                            storage_root=storage_root,
                            delivery_mode=FileDeliveryMode.DIRECT,
                        )
                        assert resp_direct.headers["X-Content-Type-Options"] == "nosniff"
                        assert resp_direct.headers["Cache-Control"] == "private, no-store"
                        assert "Content-Disposition" in resp_direct.headers
                        assert str(storage_root) not in str(resp_direct.headers)

                        resp_xaccel = await files_service.deliver(
                            stored,
                            tenant_id=tenant_a.tenant_id,
                            storage_root=storage_root,
                            delivery_mode=FileDeliveryMode.X_ACCEL,
                        )
                        assert resp_xaccel.headers["X-Accel-Redirect"] == f"/_protected_files/{stored.storage_key}"
                        assert resp_xaccel.headers["X-Content-Type-Options"] == "nosniff"
                        assert resp_xaccel.headers["Cache-Control"] == "private, no-store"
                        assert resp_xaccel.body == b""
                        assert str(storage_root) not in resp_xaccel.headers["X-Accel-Redirect"]

                        # 人为制造用量漂移，验证 recalculate_usage 纠偏
                        await ts.execute(
                            update(TenantStorageUsage)
                            .where(TenantStorageUsage.id == 1)
                            .values(used_bytes=999999, file_count=99)
                        )
                        await ts.flush()
                        recalc = await files_service.recalculate_usage(ts, tenant_id=tenant_a.tenant_id)
                        assert recalc.drifted is True
                        assert recalc.actual_used_bytes == len(png_bytes)
                        assert recalc.actual_file_count == 1
                        await ts.commit()
                finally:
                    await dispose_all_tenant_engines(engine_pool=pool)
                    await platform_engine.dispose()

            asyncio.run(_verify_delivery_and_recalc())
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_a4_concurrent_quota_reservation_allows_only_one(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """A4：两个独立数据库连接并发预占剩余配额，SELECT FOR UPDATE 串行化后仅一个成功、另一个报 PLAN_LIMIT_EXCEEDED。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        owner_account_id = tenant_a.initial_admin_account_id
        try:

            async def _run_concurrent_writes() -> None:
                platform_engine = create_platform_engine(db_url)
                platform_factory = create_platform_session_factory(platform_engine)
                pool = TenantEnginePool()
                try:
                    quota_bytes = 1 * 1024 * 1024 * 1024
                    async with platform_factory() as ps:
                        tenant_plan_id = (
                            await ps.execute(select(Tenant.plan_id).where(Tenant.id == tenant_a.tenant_id))
                        ).scalar_one()
                        await ps.execute(update(Plan).where(Plan.id == tenant_plan_id).values(storage_quota_gb=1))
                        await ps.commit()

                    async with (
                        platform_factory() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        await ts.execute(
                            update(TenantStorageUsage)
                            .where(TenantStorageUsage.id == 1)
                            .values(used_bytes=quota_bytes - 600, file_count=0)
                        )
                        await ts.commit()

                    payload_bytes = b"x" * 400  # 400 + 400 = 800 > 600，仅允许一个成功

                    async def _attempt(idx: int) -> str:
                        async with (
                            platform_factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            try:
                                await files_service.store_generated(
                                    ts,
                                    ps,
                                    tenant_id=tenant_a.tenant_id,
                                    category=FileCategory.EXPORT,
                                    owner_account_id=owner_account_id,
                                    owner_employee_id=None,
                                    filename=f"concurrent-{idx}.txt",
                                    mime_type="text/plain",
                                    data=payload_bytes,
                                    storage_root=storage_root,
                                )
                                await ts.commit()
                                return "ok"
                            except AppError as exc:
                                await ts.rollback()
                                return exc.code.value

                    results = await asyncio.gather(_attempt(1), _attempt(2))
                    assert sorted(results) == [ErrorCode.PLAN_LIMIT_EXCEEDED.value, "ok"]

                    async with (
                        platform_factory() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        usage = (
                            await ts.execute(select(TenantStorageUsage).where(TenantStorageUsage.id == 1))
                        ).scalar_one()
                        assert usage.used_bytes == quota_bytes - 600 + 400
                        assert usage.file_count == 1
                finally:
                    await dispose_all_tenant_engines(engine_pool=pool)
                    await platform_engine.dispose()

            asyncio.run(_run_concurrent_writes())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
