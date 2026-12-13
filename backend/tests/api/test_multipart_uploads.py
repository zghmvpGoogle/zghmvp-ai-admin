"""V2-Pack 3 大文件分片续传与过期分片留存清理全链路集成测试（覆盖 INV-4 与 INV-5）。"""

import asyncio
import hashlib
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import get_clock
from app.auth.permissions import FILE_ITEM_READ, FILE_ITEM_UPLOAD
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.files import (
    FileCategory,
    FileStatus,
    MultipartUploadSession,
    MultipartUploadStatus,
    StoredFile,
    TenantStorageUsage,
)
from app.main import create_app
from app.modules.audit.retention import run_tenant_retention_sweep
from app.modules.files import service as files_service
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_settings(p_url: str, storage_root: Path, signing_key: str, enc_key: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        migration_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=storage_root,
    )


def _build_valid_pdf_payload(size_bytes: int) -> bytes:
    header = b"%PDF-1.7\n%multipart-upload-test\n"
    footer = b"\n%%EOF\n"
    body_len = size_bytes - len(header) - len(footer)
    assert body_len > 0
    return header + (b"A" * body_len) + footer


def test_multipart_init_resume_complete_spoof_abort_quota_and_service_account_guard(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖配额预占、分片上传与续传、幂等重传、合并校验、伪造魔数拒收、abort 释放与服务账号 403 守卫。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    now_box = [datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, storage_root, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )

                # 1) 拒绝禁用扩展名（svg/html/exe/js）与非法 MIME
                for bad_name in ("evil.svg", "page.html", "run.exe", "script.js"):
                    r_bad = client.post(
                        "/api/v1/tenant/files/multipart",
                        headers=_auth(tok_admin),
                        json={
                            "category": "staged_upload",
                            "original_name": bad_name,
                            "total_size_bytes": 65536,
                            "part_size_bytes": 65536,
                        },
                    )
                    assert r_bad.status_code == 422, r_bad.text
                    assert r_bad.json()["code"] == ErrorCode.VALIDATION_FAILED

                r_bad_mime = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "valid.pdf",
                        "declared_mime_type": "text/html",
                        "total_size_bytes": 65536,
                        "part_size_bytes": 65536,
                    },
                )
                assert r_bad_mime.status_code == 422, r_bad_mime.text

                # 2) 完整 2 分片断点续传闭环（part_size = 64 KB, total = 90 KB -> 2 片）
                usage_before = client.get("/api/v1/tenant/files/usage", headers=_auth(tok_admin)).json()
                pdf_bytes = _build_valid_pdf_payload(90_000)
                part_size = 65_536
                part1 = pdf_bytes[:part_size]
                part2 = pdf_bytes[part_size:]
                full_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

                r_init = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "business_attachment",
                        "original_name": "2026经营计划.pdf",
                        "declared_mime_type": "application/pdf",
                        "total_size_bytes": len(pdf_bytes),
                        "part_size_bytes": part_size,
                        "expected_sha256": full_sha256,
                    },
                )
                assert r_init.status_code == 201, r_init.text
                init_data = r_init.json()
                session_id = init_data["session_id"]
                assert init_data["total_parts"] == 2
                assert init_data["status"] == MultipartUploadStatus.INITIATED.value

                # 校验 init 时已原子预占 total_size_bytes（file_count 暂不变）
                usage_reserved = client.get("/api/v1/tenant/files/usage", headers=_auth(tok_admin)).json()
                assert usage_reserved["used_bytes"] == usage_before["used_bytes"] + len(pdf_bytes)
                assert usage_reserved["file_count"] == usage_before["file_count"]

                # 上传第 1 片
                r_p1 = client.put(
                    f"/api/v1/tenant/files/multipart/{session_id}/parts/1",
                    headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                    content=part1,
                )
                assert r_p1.status_code == 200, r_p1.text
                assert r_p1.json()["part_number"] == 1
                assert r_p1.json()["size_bytes"] == len(part1)
                assert r_p1.json()["sha256"] == hashlib.sha256(part1).hexdigest()

                # 错误字节长度被拒绝
                r_p2_bad_len = client.put(
                    f"/api/v1/tenant/files/multipart/{session_id}/parts/2",
                    headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                    content=b"too_short",
                )
                assert r_p2_bad_len.status_code == 422, r_p2_bad_len.text

                # 断点续传查询 GET：仅返回已上传的第 1 片
                r_status = client.get(
                    f"/api/v1/tenant/files/multipart/{session_id}",
                    headers=_auth(tok_admin),
                )
                assert r_status.status_code == 200, r_status.text
                assert [p["part_number"] for p in r_status.json()["uploaded_parts"]] == [1]

                # 缺片时调用 complete 被拒绝
                r_early_complete = client.post(
                    f"/api/v1/tenant/files/multipart/{session_id}/complete",
                    headers=_auth(tok_admin),
                )
                assert r_early_complete.status_code == 422, r_early_complete.text

                # 幂等重传第 1 片 + 上传第 2 片
                r_p1_again = client.put(
                    f"/api/v1/tenant/files/multipart/{session_id}/parts/1",
                    headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                    content=part1,
                )
                assert r_p1_again.status_code == 200
                r_p2 = client.put(
                    f"/api/v1/tenant/files/multipart/{session_id}/parts/2",
                    headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                    content=part2,
                )
                assert r_p2.status_code == 200, r_p2.text

                # 完成合并：校验 SHA-256、PDF 魔数、生成 StoredFile(staged)、删除临时目录、用量精确
                r_complete = client.post(
                    f"/api/v1/tenant/files/multipart/{session_id}/complete",
                    headers=_auth(tok_admin),
                )
                assert r_complete.status_code == 200, r_complete.text
                comp_data = r_complete.json()
                assert comp_data["category"] == FileCategory.BUSINESS_ATTACHMENT.value
                assert comp_data["status"] == FileStatus.STAGED.value
                assert comp_data["mime_type"] == "application/pdf"
                assert comp_data["size_bytes"] == len(pdf_bytes)
                assert comp_data["sha256"] == full_sha256

                # 临时分片目录已删除
                mp_dir = storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / session_id
                assert not mp_dir.exists()

                # 合并后用量字节不变，file_count + 1
                usage_after = client.get("/api/v1/tenant/files/usage", headers=_auth(tok_admin)).json()
                assert usage_after["used_bytes"] == usage_before["used_bytes"] + len(pdf_bytes)
                assert usage_after["file_count"] == usage_before["file_count"] + 1

                # 3) 伪造魔数测试：声称 .png 但内容为纯文本 -> complete 拒绝、标记 aborted、删除临时文件并释放预占配额
                fake_png = b"NOT_A_PNG_HEADER" * 5000  # 80_000 bytes
                r_spoof_init = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "spoof.png",
                        "total_size_bytes": len(fake_png),
                        "part_size_bytes": 65_536,
                    },
                )
                assert r_spoof_init.status_code == 201
                spoof_sid = r_spoof_init.json()["session_id"]
                assert (
                    client.put(
                        f"/api/v1/tenant/files/multipart/{spoof_sid}/parts/1",
                        headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                        content=fake_png[:65_536],
                    ).status_code
                    == 200
                )
                assert (
                    client.put(
                        f"/api/v1/tenant/files/multipart/{spoof_sid}/parts/2",
                        headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                        content=fake_png[65_536:],
                    ).status_code
                    == 200
                )
                r_spoof_complete = client.post(
                    f"/api/v1/tenant/files/multipart/{spoof_sid}/complete",
                    headers=_auth(tok_admin),
                )
                assert r_spoof_complete.status_code == 422, r_spoof_complete.text
                assert r_spoof_complete.json()["code"] == ErrorCode.VALIDATION_FAILED
                # 配额已释放，状态为 aborted，临时目录已清理
                usage_after_spoof = client.get("/api/v1/tenant/files/usage", headers=_auth(tok_admin)).json()
                assert usage_after_spoof["used_bytes"] == usage_after["used_bytes"]
                r_spoof_get = client.get(
                    f"/api/v1/tenant/files/multipart/{spoof_sid}",
                    headers=_auth(tok_admin),
                )
                assert r_spoof_get.json()["status"] == MultipartUploadStatus.ABORTED.value
                assert not (storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / spoof_sid).exists()

                # 4) 主动 abort 释放配额与删除分片目录
                r_abort_init = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "cancel_me.txt",
                        "total_size_bytes": 70_000,
                        "part_size_bytes": 65_536,
                    },
                )
                assert r_abort_init.status_code == 201
                abort_sid = r_abort_init.json()["session_id"]
                assert (
                    client.put(
                        f"/api/v1/tenant/files/multipart/{abort_sid}/parts/1",
                        headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                        content=b"T" * 65_536,
                    ).status_code
                    == 200
                )
                # 其他成员尝试访问此会话 -> 404 NOT_FOUND（严格仅本人可见）
                r_upload_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "file_uploader_role",
                        "name": "分片上传成员",
                        "data_scope": {"type": "department"},
                        "permission_codes": [FILE_ITEM_READ, FILE_ITEM_UPLOAD],
                    },
                )
                assert r_upload_role.status_code == 201
                upload_role_id = r_upload_role.json()["role_id"]
                emp_zhang = str(sample.accounts["张明"].employee_ids_by_tenant["A"])
                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin),
                        json={
                            "employee_id": emp_zhang,
                            "role_id": upload_role_id,
                            "department_id": str(tenant_a.departments["sales_1"]),
                        },
                    ).status_code
                    == 201
                )
                tok_zhang = _login_tenant(
                    client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/files/multipart/{abort_sid}",
                        headers=_auth(tok_zhang),
                    ).status_code
                    == 404
                )

                r_abort = client.post(
                    f"/api/v1/tenant/files/multipart/{abort_sid}/abort",
                    headers=_auth(tok_admin),
                )
                assert r_abort.status_code == 200, r_abort.text
                assert r_abort.json()["status"] == MultipartUploadStatus.ABORTED.value
                assert r_abort.json()["released_bytes"] == 70_000
                usage_after_abort = client.get("/api/v1/tenant/files/usage", headers=_auth(tok_admin)).json()
                assert usage_after_abort["used_bytes"] == usage_after["used_bytes"]
                assert not (storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / abort_sid).exists()

                # 5) 服务账号拥有 file:item:upload 时调用分片上传必须返回 403 PERMISSION_DENIED（绝不 500）
                r_sa = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sa_mp_guard",
                        "name": "分片上传守卫探测服务账号",
                        "primary_department_id": str(tenant_a.departments["sales_1"]),
                        "role_assignments": [
                            {"role_id": upload_role_id, "department_id": str(tenant_a.departments["sales_1"])}
                        ],
                    },
                )
                assert r_sa.status_code == 201, r_sa.text
                r_sa_key = client.post(
                    f"/api/v1/tenant/service-accounts/{r_sa.json()['id']}/keys",
                    headers=_auth(tok_admin),
                    json={"name": "探测密钥", "allowed_cidrs": [], "expires_at": None},
                )
                assert r_sa_key.status_code == 201
                raw_api_key = r_sa_key.json()["raw_key"]
                r_sa_init = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(raw_api_key),
                    json={
                        "category": "staged_upload",
                        "original_name": "sa_try.txt",
                        "total_size_bytes": 65_536,
                        "part_size_bytes": 65_536,
                    },
                )
                assert r_sa_init.status_code == 403, r_sa_init.text
                assert r_sa_init.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert "服务账号" in r_sa_init.json()["message"]

                # 6) 套餐配额超限时拒绝预占（403 PLAN_LIMIT_EXCEEDED）
                async def _bump_usage_near_quota() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with factory() as ps:
                            quota_gb = (
                                await ps.execute(
                                    select(Plan.storage_quota_gb)
                                    .join(Tenant, Tenant.plan_id == Plan.id)
                                    .where(Tenant.id == tenant_a.tenant_id)
                                )
                            ).scalar_one()
                            quota_bytes = int(quota_gb) * 1024 * 1024 * 1024
                            async with (
                                open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                                ts.begin(),
                            ):
                                await ts.execute(
                                    update(TenantStorageUsage)
                                    .where(TenantStorageUsage.id == 1)
                                    .values(used_bytes=quota_bytes - 10_000)
                                )
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_bump_usage_near_quota())
                r_quota_exceeded = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "too_big_for_quota.txt",
                        "total_size_bytes": 65_536,
                        "part_size_bytes": 65_536,
                    },
                )
                assert r_quota_exceeded.status_code == 403, r_quota_exceeded.text
                assert r_quota_exceeded.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_retention_sweep_expires_unfinished_multipart_and_cleans_orphan_dirs(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖 INV-5：retention.tenant_sweep 清理过期分片会话、释放预占配额、删除分片与孤立目录并保留活跃预占。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    t0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
    now_box = [t0]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, storage_root, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )

                # 会话 1：在 t0 发起（24h 后在 t0+25h 过期）
                r1 = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "will_expire.txt",
                        "total_size_bytes": 80_000,
                        "part_size_bytes": 65_536,
                    },
                )
                assert r1.status_code == 201
                sid_expired = r1.json()["session_id"]
                assert (
                    client.put(
                        f"/api/v1/tenant/files/multipart/{sid_expired}/parts/1",
                        headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                        content=b"E" * 65_536,
                    ).status_code
                    == 200
                )

                # 会话 2：在 t0 + 20h 发起（在 t0+25h 仍未过期 -> 必须保留其目录与预占配额！）
                now_box[0] = t0 + timedelta(hours=20)
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                r2 = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=_auth(tok_admin),
                    json={
                        "category": "staged_upload",
                        "original_name": "still_active.txt",
                        "total_size_bytes": 75_000,
                        "part_size_bytes": 65_536,
                    },
                )
                assert r2.status_code == 201
                sid_active = r2.json()["session_id"]
                assert (
                    client.put(
                        f"/api/v1/tenant/files/multipart/{sid_active}/parts/1",
                        headers={**_auth(tok_admin), "Content-Type": "application/octet-stream"},
                        content=b"A" * 65_536,
                    ).status_code
                    == 200
                )

                # 构造一个 30 小时前的孤立 _multipart/<uuid>/ 目录（无数据库记录）
                orphan_sid = str(uuid4())
                orphan_dir = storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / orphan_sid
                orphan_dir.mkdir(parents=True, exist_ok=True)
                orphan_part = orphan_dir / "1.part"
                orphan_part.write_bytes(b"orphan")
                old_ts = (t0 - timedelta(hours=5)).timestamp()
                os.utime(orphan_part, (old_ts, old_ts))
                os.utime(orphan_dir, (old_ts, old_ts))

            async def _sweep_and_check() -> None:
                engine = create_platform_engine(p_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    store = ConfigStore(
                        platform_engine=engine,
                        secret_box=SecretBox(settings.config_encryption_key.get_secret_value()),
                        engine_pool=pool,
                    )
                    await store.load_platform_snapshot()
                    sweep_now = t0 + timedelta(hours=25)
                    with bind_config_store(store):
                        res = await run_tenant_retention_sweep(
                            factory,
                            tenant_id=tenant_a.tenant_id,
                            storage_root=storage_root,
                            engine_pool=pool,
                            now=sweep_now,
                        )
                    assert res.expired_multipart_sessions_cleaned == 1
                    assert res.orphan_multipart_dirs_deleted == 1

                    # 过期会话目录与孤立目录均已删除，活跃会话目录仍完好
                    assert not (
                        storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / sid_expired
                    ).exists()
                    assert not orphan_dir.exists()
                    assert (storage_root / "tenants" / str(tenant_a.tenant_id) / "_multipart" / sid_active).exists()

                    async with (
                        factory() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        row_exp = await ts.get(MultipartUploadSession, UUID(sid_expired))
                        row_act = await ts.get(MultipartUploadSession, UUID(sid_active))
                        assert row_exp is not None
                        assert row_exp.status == MultipartUploadStatus.EXPIRED.value
                        assert row_act is not None
                        assert row_act.status == MultipartUploadStatus.INITIATED.value

                        # 用量精确等于活跃会话的 75_000 字节（过期 80_000 已释放且校准保留活跃预占）
                        usage = await ts.get(TenantStorageUsage, 1)
                        assert usage is not None
                        assert int(usage.used_bytes) == 75_000
                        assert int(usage.file_count) == 0

                        # 再次执行 recalculate_usage 无漂移
                        cal = await files_service.recalculate_usage(ts, tenant_id=tenant_a.tenant_id)
                        assert cal.drifted is False
                        assert cal.actual_used_bytes == 75_000

                        # 验证审计事件记录了清理数量
                        audit_row = (
                            (
                                await ts.execute(
                                    select(TenantAuditEvent)
                                    .where(TenantAuditEvent.action == TenantAuditAction.RETENTION_SWEPT.value)
                                    .order_by(TenantAuditEvent.occurred_at.desc())
                                )
                            )
                            .scalars()
                            .first()
                        )
                        assert audit_row is not None
                        assert audit_row.detail["expired_multipart_sessions_cleaned"] == 1
                        assert audit_row.detail["orphan_multipart_dirs_deleted"] == 1
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            asyncio.run(_sweep_and_check())
        finally:
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.parametrize("failure", ["cleanup", "commit_ack"])
def test_cleanup_error_after_commit_preserves_completed_file(
    platform_db_url: str, tmp_path: Path, failure: str
) -> None:
    """真实提交后丢失提交应答或清理失败，成品仍由已提交的文件记录持有。"""
    sample = asyncio.run(build_golden_sample(platform_db_url))
    tenant = sample.tenants["A"]
    settings = _make_settings(platform_db_url, tmp_path, secrets.token_hex(32), generate_encryption_key())
    payload = _build_valid_pdf_payload(65536)
    try:
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            headers = _auth(_login_tenant(client, username=tenant.initial_admin_username, tenant_id=tenant.tenant_id))
            root = "/api/v1/tenant/files"
            before = client.get(f"{root}/usage", headers=headers).json()
            init = client.post(
                f"{root}/multipart",
                headers=headers,
                json={
                    "category": "business_attachment",
                    "original_name": "清理测试.pdf",
                    "total_size_bytes": len(payload),
                    "part_size_bytes": len(payload),
                },
            )
            assert init.status_code == 201, init.text
            path = f"{root}/multipart/{init.json()['session_id']}"
            part = client.put(
                f"{path}/parts/1", headers={**headers, "Content-Type": "application/octet-stream"}, content=payload
            )
            assert part.status_code == 200, part.text
            commit = AsyncSession.commit

            async def lose_ack(session: AsyncSession) -> None:
                saving_file = any(isinstance(row, StoredFile) for row in session.identity_map.values())
                await commit(session)
                if saving_file:
                    raise RuntimeError("提交应答中断")

            fault = (
                patch.object(AsyncSession, "commit", new=lose_ack)
                if failure == "commit_ack"
                else patch.object(files_service, "remove_multipart_session_dir", side_effect=RuntimeError("清理中断"))
            )
            with fault:
                failed = client.post(f"{path}/complete", headers=headers)
            assert failed.status_code == 500
            assert failed.json()["code"] == ErrorCode.INTERNAL_ERROR
            saved = client.get(path, headers=headers).json()
            assert saved["status"] == MultipartUploadStatus.COMPLETED.value
            after = client.get(f"{root}/usage", headers=headers).json()
            assert after["file_count"] == before["file_count"] + 1
            assert after["used_bytes"] == before["used_bytes"] + len(payload)
            files = list((tmp_path / "tenants" / str(tenant.tenant_id)).rglob(saved["result_file_id"]))
            assert len(files) == 1
            assert files[0].read_bytes() == payload
    finally:
        asyncio.run(cleanup_golden_sample(sample))
