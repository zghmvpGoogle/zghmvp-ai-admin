"""租户只读业务数据源管理服务层。

不注册为 AI 工具：业务数据源配置涉及外部数据库连接凭据与白名单边界，严禁开放给 AI 智能体创建、修改或探测连接。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, NoReturn
from uuid import UUID, uuid4

import polars as pl
import psycopg
from psycopg import errors as psycopg_errors
from sqlalchemy import func, or_, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import DATA_SOURCE_MANAGE
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.secret_box import (
    SECRET_LAST4_LEN,
    SecretBox,
    SecretBoxDecryptError,
    build_secret_aad,
    extract_secret_last4,
)
from app.core.settings import Settings
from app.db.tenant.data_sources import (
    DataSourceDbKind,
    DataSourceSslMode,
    DataSourceStatus,
    TenantDataSource,
)
from app.engine.analytics.readonly_pg import (
    DuckDBQueryTimeoutError,
    DuckDBSourceError,
    PgTableExtractSpec,
    extract_tables_from_readonly_pg,
)
from app.modules.data_sources.connector import (
    BusinessPgTarget,
    _format_safe_pg_error,
    assert_safe_target_static,
    inspect_allowlisted_tables_sync,
    open_verified_readonly_pg_connection,
    probe_readonly_connection_sync,
)
from app.modules.data_sources.schemas import (
    CreateDataSourceRequest,
    DataSourceColumnSchema,
    DataSourceConnectionTestResponse,
    DataSourceItem,
    DataSourceListResponse,
    DataSourceTableSchema,
    DataSourceTablesResponse,
    DataSourceVersionRequest,
    ListDataSourcesQuery,
    PreviewDataSourceConnectionRequest,
    UpdateDataSourceRequest,
)
from app.tenancy import parse_platform_database_url

if TYPE_CHECKING:
    from app.engine.sources import FetchPreviewExecutionResult

_DATA_SOURCE_NOT_FOUND_MESSAGE: Final[str] = "业务数据源不存在"
_VERSION_CONFLICT_MESSAGE: Final[str] = "业务数据源已被他人修改，请刷新后重试"
_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE: Final[str] = "服务账号禁止管理或探测业务数据源凭据"
_PASSWORD_REQUIRED_ON_TARGET_CHANGE_MESSAGE: Final[str] = (
    "修改连接主机、端口、数据库名、账号或降低 SSL 模式时，必须重新输入数据库密码"
)
_SSL_MODE_STRENGTH: Final[dict[str, int]] = {
    DataSourceSslMode.DISABLE.value: 0,
    DataSourceSslMode.PREFER.value: 1,
    DataSourceSslMode.REQUIRE.value: 2,
}


def _assert_password_reuse_allowed(
    *,
    existing: TenantDataSource,
    host: str,
    port: int,
    database_name: str,
    username: str,
    ssl_mode: str,
) -> None:
    """防凭据重定向外泄：留空复用原加密密码时，禁止改动连接目标或降低 SSL 强度。"""
    existing_ssl_rank = _SSL_MODE_STRENGTH.get(existing.ssl_mode, 0)
    next_ssl_rank = _SSL_MODE_STRENGTH.get(ssl_mode, 0)
    if (
        host != existing.host
        or int(port) != int(existing.port)
        or database_name != existing.database_name
        or username != existing.username
        or next_ssl_rank < existing_ssl_rank
    ):
        _raise_field_validation_error(
            loc=("body", "password"),
            code="password_required_on_target_change",
            message=_PASSWORD_REQUIRED_ON_TARGET_CHANGE_MESSAGE,
        )


def _raise_field_validation_error(
    *,
    loc: Sequence[str | int],
    code: str,
    message: str,
) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


async def _rollback_sessions(*sessions: AsyncSession) -> None:
    for sess in sessions:
        if sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve_platform_database_name(settings: Settings) -> str | None:
    parsed = parse_platform_database_url(settings.platform_database_url.get_secret_value())
    return parsed.database


def _build_data_source_aad(*, tenant_id: UUID, code: str) -> bytes:
    return build_secret_aad(scope="tenant", key=f"data_source:{code}", tenant_id=tenant_id)


def _encrypt_password(
    secret_box: SecretBox,
    *,
    tenant_id: UUID,
    code: str,
    plaintext_password: str,
) -> tuple[bytes, str | None]:
    aad = _build_data_source_aad(tenant_id=tenant_id, code=code)
    ciphertext = secret_box.encrypt(plaintext_password, aad=aad)
    last4 = extract_secret_last4(plaintext_password) if len(plaintext_password) >= SECRET_LAST4_LEN else None
    return ciphertext, last4


def _decrypt_password(
    secret_box: SecretBox,
    *,
    tenant_id: UUID,
    row: TenantDataSource,
) -> str:
    aad = _build_data_source_aad(tenant_id=tenant_id, code=row.code)
    try:
        return secret_box.decrypt(row.encrypted_password, aad=aad)
    except SecretBoxDecryptError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "业务数据源加密凭据校验失败，请重新配置密码") from None


def _mask_password(last4: str | None) -> str:
    return f"••••••••{last4}" if last4 else "••••••••"


def _serialize_data_source(row: TenantDataSource) -> DataSourceItem:
    return DataSourceItem(
        id=row.id,
        code=row.code,
        name=row.name,
        description=row.description,
        db_kind=DataSourceDbKind(row.db_kind),
        host=row.host,
        port=int(row.port),
        database_name=row.database_name,
        schema_name=row.schema_name,
        username=row.username,
        password_masked=_mask_password(row.password_last4),
        password_last4=row.password_last4,
        ssl_mode=DataSourceSslMode(row.ssl_mode),
        allowed_tables=list(row.allowed_tables or []),
        status=DataSourceStatus(row.status),
        last_tested_at=row.last_tested_at,
        last_test_ok=row.last_test_ok,
        last_test_message=row.last_test_message,
        version=int(row.version),
        created_by_employee_id=row.created_by_employee_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


# 不注册为 AI 工具：业务数据源列表包含内网连接元信息，不开放给 AI 智能体。
async def list_data_sources(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListDataSourcesQuery,
) -> DataSourceListResponse:
    """分页筛选查询本租户业务数据源列表（绝不返回明文或密文密码）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    effective_page_size = clamp_page_size(query.page_size)

    clauses = []
    if query.status is not None:
        clauses.append(TenantDataSource.status == query.status.value)
    if query.keyword is not None and query.keyword.strip():
        pattern = f"%{_escape_like(query.keyword.strip())}%"
        clauses.append(
            or_(
                TenantDataSource.code.ilike(pattern, escape="\\"),
                TenantDataSource.name.ilike(pattern, escape="\\"),
                TenantDataSource.host.ilike(pattern, escape="\\"),
                TenantDataSource.database_name.ilike(pattern, escape="\\"),
                TenantDataSource.description.ilike(pattern, escape="\\"),
            )
        )

    total = int((await tenant_session.execute(select(func.count(TenantDataSource.id)).where(*clauses))).scalar_one())
    if total == 0:
        return DataSourceListResponse(items=[], total=0, page=query.page, page_size=effective_page_size)

    offset = (query.page - 1) * effective_page_size
    rows = list(
        (
            await tenant_session.execute(
                select(TenantDataSource)
                .where(*clauses)
                .order_by(TenantDataSource.created_at.desc(), TenantDataSource.id.asc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    return DataSourceListResponse(
        items=[_serialize_data_source(row) for row in rows],
        total=total,
        page=query.page,
        page_size=effective_page_size,
    )


# 不注册为 AI 工具：业务数据源详情包含内网连接配置元信息，不开放给 AI 智能体。
async def get_data_source(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    data_source_id: UUID,
) -> DataSourceItem:
    """查询单个业务数据源详情（仅返回密码掩码）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    row = (
        await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == data_source_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)
    return _serialize_data_source(row)


# 不注册为 AI 工具：创建业务数据源涉及连接凭据加密与内网库边界，禁止开放给 AI 智能体。
async def create_data_source(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    secret_box: SecretBox,
    settings: Settings,
    payload: CreateDataSourceRequest,
    clock: UtcClock = utc_now,
) -> DataSourceItem:
    """新建本租户只读业务数据源（静态反内部库校验 + AES-256-GCM 绑定租户与编码加密存储）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DATA_SOURCE_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
        now = read_clock(clock)

        assert_safe_target_static(
            host=payload.host,
            database_name=payload.database_name,
            platform_database_name=_resolve_platform_database_name(settings),
        )

        existing = (
            await tenant_session.execute(select(TenantDataSource.id).where(TenantDataSource.code == payload.code))
        ).scalar_one_or_none()
        if existing is not None:
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_data_source_code",
                message="该数据源编码在本租户内已存在",
            )

        ciphertext, last4 = _encrypt_password(
            secret_box,
            tenant_id=fresh_ctx.tenant_id,
            code=payload.code,
            plaintext_password=payload.password,
        )
        ds_id = uuid4()
        new_row = TenantDataSource(
            id=ds_id,
            code=payload.code,
            name=payload.name,
            description=payload.description,
            db_kind=payload.db_kind.value,
            host=payload.host,
            port=payload.port,
            database_name=payload.database_name,
            schema_name=payload.schema_name,
            username=payload.username,
            encrypted_password=ciphertext,
            password_last4=last4,
            ssl_mode=payload.ssl_mode.value,
            allowed_tables=list(payload.allowed_tables),
            status=DataSourceStatus.ENABLED.value,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(new_row)
        await tenant_session.flush()
        await tenant_session.refresh(new_row)

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DATA_SOURCE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="data_source",
            target_id=ds_id,
            detail={
                "code": new_row.code,
                "name": new_row.name,
                "db_kind": new_row.db_kind,
                "host": new_row.host,
                "port": int(new_row.port),
                "database_name": new_row.database_name,
                "schema_name": new_row.schema_name,
                "ssl_mode": new_row.ssl_mode,
                "allowed_tables_count": len(new_row.allowed_tables),
            },
        )
        item = _serialize_data_source(new_row)
        await tenant_session.commit()
        await platform_session.rollback()
        return item
    except IntegrityError as exc:
        await _rollback_sessions(tenant_session, platform_session)
        if isinstance(exc.orig, psycopg_errors.UniqueViolation):
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_data_source_code",
                message="该数据源编码在本租户内已存在",
            )
        raise
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：编辑业务数据源涉及连接目标与凭据轮换，禁止开放给 AI 智能体。
async def update_data_source(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    secret_box: SecretBox,
    settings: Settings,
    data_source_id: UUID,
    payload: UpdateDataSourceRequest,
    clock: UtcClock = utc_now,
) -> DataSourceItem:
    """编辑业务数据源配置（乐观锁并发控制；留空密码保留原密文，非空密码重新加密）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DATA_SOURCE_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
        now = read_clock(clock)

        assert_safe_target_static(
            host=payload.host,
            database_name=payload.database_name,
            platform_database_name=_resolve_platform_database_name(settings),
        )

        row = (
            await tenant_session.execute(
                select(TenantDataSource)
                .where(TenantDataSource.id == data_source_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)

        if int(row.version) != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _VERSION_CONFLICT_MESSAGE,
                detail={"current_version": int(row.version)},
            )

        if payload.password is None:
            _assert_password_reuse_allowed(
                existing=row,
                host=payload.host,
                port=payload.port,
                database_name=payload.database_name,
                username=payload.username,
                ssl_mode=payload.ssl_mode.value,
            )

        row.name = payload.name
        row.description = payload.description
        row.host = payload.host
        row.port = payload.port
        row.database_name = payload.database_name
        row.schema_name = payload.schema_name
        row.username = payload.username
        row.ssl_mode = payload.ssl_mode.value
        row.allowed_tables = list(payload.allowed_tables)

        password_rotated = False
        if payload.password is not None:
            ciphertext, last4 = _encrypt_password(
                secret_box,
                tenant_id=fresh_ctx.tenant_id,
                code=row.code,
                plaintext_password=payload.password,
            )
            row.encrypted_password = ciphertext
            row.password_last4 = last4
            password_rotated = True

        row.version = int(row.version) + 1
        row.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(row)

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DATA_SOURCE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="data_source",
            target_id=row.id,
            detail={
                "code": row.code,
                "name": row.name,
                "host": row.host,
                "port": int(row.port),
                "database_name": row.database_name,
                "schema_name": row.schema_name,
                "ssl_mode": row.ssl_mode,
                "password_rotated": password_rotated,
                "allowed_tables_count": len(row.allowed_tables),
            },
        )
        item = _serialize_data_source(row)
        await tenant_session.commit()
        await platform_session.rollback()
        return item
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def _change_data_source_status(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    data_source_id: UUID,
    payload: DataSourceVersionRequest,
    target_status: DataSourceStatus,
    clock: UtcClock = utc_now,
) -> DataSourceItem:
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DATA_SOURCE_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
        now = read_clock(clock)

        row = (
            await tenant_session.execute(
                select(TenantDataSource)
                .where(TenantDataSource.id == data_source_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)

        if int(row.version) != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _VERSION_CONFLICT_MESSAGE,
                detail={"current_version": int(row.version)},
            )

        from_status = row.status
        if from_status == target_status.value:
            item = _serialize_data_source(row)
            await tenant_session.rollback()
            await platform_session.rollback()
            return item

        row.status = target_status.value
        row.version = int(row.version) + 1
        row.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(row)

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DATA_SOURCE_STATUS_CHANGED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="data_source",
            target_id=row.id,
            detail={
                "code": row.code,
                "from_status": from_status,
                "to_status": target_status.value,
            },
        )
        item = _serialize_data_source(row)
        await tenant_session.commit()
        await platform_session.rollback()
        return item
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：启停数据源属于基础设施边界变更，禁止开放给 AI 智能体。
async def enable_data_source(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    data_source_id: UUID,
    payload: DataSourceVersionRequest,
    clock: UtcClock = utc_now,
) -> DataSourceItem:
    """启用业务数据源。"""
    return await _change_data_source_status(
        ctx,
        tenant_session,
        platform_session,
        data_source_id=data_source_id,
        payload=payload,
        target_status=DataSourceStatus.ENABLED,
        clock=clock,
    )


# 不注册为 AI 工具：启停数据源属于基础设施边界变更，禁止开放给 AI 智能体。
async def disable_data_source(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    data_source_id: UUID,
    payload: DataSourceVersionRequest,
    clock: UtcClock = utc_now,
) -> DataSourceItem:
    """停用业务数据源。"""
    return await _change_data_source_status(
        ctx,
        tenant_session,
        platform_session,
        data_source_id=data_source_id,
        payload=payload,
        target_status=DataSourceStatus.DISABLED,
        clock=clock,
    )


# 不注册为 AI 工具：连接测试会解密外部数据库凭据并发起网络探测，禁止开放给 AI 智能体。
async def run_data_source_connection_test(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    secret_box: SecretBox,
    settings: Settings,
    data_source_id: UUID,
    clock: UtcClock = utc_now,
) -> DataSourceConnectionTestResponse:
    """测试已保存业务数据源的只读连通性，写回最近测试状态并记录租户审计（不含密码）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DATA_SOURCE_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)

        row = (
            await tenant_session.execute(
                select(TenantDataSource)
                .where(TenantDataSource.id == data_source_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)

        plaintext_password = _decrypt_password(secret_box, tenant_id=fresh_ctx.tenant_id, row=row)
        target = BusinessPgTarget(
            host=row.host,
            port=int(row.port),
            database_name=row.database_name,
            schema_name=row.schema_name,
            username=row.username,
            password=plaintext_password,
            ssl_mode=row.ssl_mode,
        )
        probe = await asyncio.to_thread(
            probe_readonly_connection_sync,
            target,
            platform_database_name=_resolve_platform_database_name(settings),
        )
        tested_at = read_clock(clock)
        row.last_tested_at = tested_at
        row.last_test_ok = probe.ok
        row.last_test_message = probe.message[:255]
        row.updated_at = tested_at
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DATA_SOURCE_CONNECTION_TESTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="data_source",
            target_id=row.id,
            detail={
                "code": row.code,
                "test_ok": probe.ok,
                "latency_ms": probe.latency_ms,
                "test_message": row.last_test_message,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return DataSourceConnectionTestResponse(
            ok=probe.ok,
            latency_ms=probe.latency_ms,
            server_version=probe.server_version,
            message=probe.message,
            tested_at=tested_at,
        )
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：预检未保存表单连接会触发外部网络探测，禁止开放给 AI 智能体。
async def preview_data_source_connection(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    secret_box: SecretBox,
    settings: Settings,
    payload: PreviewDataSourceConnectionRequest,
    clock: UtcClock = utc_now,
) -> DataSourceConnectionTestResponse:
    """在不持久化任何凭据的前提下测试表单中的只读数据库连接（执行完整反内部库与链路本地防护）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)

    effective_password = payload.password
    if effective_password is None:
        if payload.data_source_id is None:
            _raise_field_validation_error(
                loc=("body", "password"),
                code="password_required",
                message="请输入数据库密码后再测试连接",
            )
        existing_row = (
            await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == payload.data_source_id))
        ).scalar_one_or_none()
        if existing_row is None:
            raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)
        _assert_password_reuse_allowed(
            existing=existing_row,
            host=payload.host,
            port=payload.port,
            database_name=payload.database_name,
            username=payload.username,
            ssl_mode=payload.ssl_mode.value,
        )
        effective_password = _decrypt_password(secret_box, tenant_id=ctx.tenant_id, row=existing_row)

    target = BusinessPgTarget(
        host=payload.host,
        port=payload.port,
        database_name=payload.database_name,
        schema_name=payload.schema_name,
        username=payload.username,
        password=effective_password,
        ssl_mode=payload.ssl_mode.value,
    )
    probe = await asyncio.to_thread(
        probe_readonly_connection_sync,
        target,
        platform_database_name=_resolve_platform_database_name(settings),
    )
    return DataSourceConnectionTestResponse(
        ok=probe.ok,
        latency_ms=probe.latency_ms,
        server_version=probe.server_version,
        message=probe.message,
        tested_at=read_clock(clock),
    )


# 不注册为 AI 工具：表结构探测会解密数据源连接凭据并直连外部业务库，不直接暴露为 AI 工具。
async def inspect_data_source_tables_internal(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    data_source_id: UUID,
    secret_box: SecretBox,
    settings: Settings,
) -> DataSourceTablesResponse:
    """内部只读探测业务数据源白名单表/列结构（供考核方案 AI 提取任务复用，严禁读取行数据）。"""
    row = (
        await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == data_source_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _DATA_SOURCE_NOT_FOUND_MESSAGE)

    allowed_tables = list(row.allowed_tables or [])
    if not allowed_tables:
        return DataSourceTablesResponse(
            data_source_id=row.id,
            schema_name=row.schema_name,
            allowed_tables=[],
            tables=[],
        )

    plaintext_password = _decrypt_password(secret_box, tenant_id=tenant_id, row=row)
    target = BusinessPgTarget(
        host=row.host,
        port=int(row.port),
        database_name=row.database_name,
        schema_name=row.schema_name,
        username=row.username,
        password=plaintext_password,
        ssl_mode=row.ssl_mode,
    )
    inspected = await asyncio.to_thread(
        inspect_allowlisted_tables_sync,
        target,
        allowed_tables=allowed_tables,
        platform_database_name=_resolve_platform_database_name(settings),
    )
    return DataSourceTablesResponse(
        data_source_id=row.id,
        schema_name=row.schema_name,
        allowed_tables=allowed_tables,
        tables=[
            DataSourceTableSchema(
                table_name=tbl.table_name,
                exists_in_schema=tbl.exists_in_schema,
                columns=[
                    DataSourceColumnSchema(
                        column_name=col.column_name,
                        data_type=col.data_type,
                        udt_name=col.udt_name,
                        is_nullable=col.is_nullable,
                        ordinal_position=col.ordinal_position,
                    )
                    for col in tbl.columns
                ],
            )
            for tbl in inspected
        ],
    )


async def inspect_data_source_tables(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    secret_box: SecretBox,
    settings: Settings,
    data_source_id: UUID,
) -> DataSourceTablesResponse:
    """只读探测业务数据源的白名单表/列结构（严格受限于 schema_name 与 allowed_tables）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE)
    return await inspect_data_source_tables_internal(
        tenant_session,
        tenant_id=ctx.tenant_id,
        data_source_id=data_source_id,
        secret_box=secret_box,
        settings=settings,
    )


@dataclass(frozen=True, slots=True)
class _PreparedReadonlyFetchContext:
    target: BusinessPgTarget
    allowed_tables: list[str]
    platform_db_name: str | None


def _build_fetch_validation_detail(
    *,
    reason: str,
    message: str,
    include_field_errors: bool,
    field_name: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    detail: dict[str, Any] = {"reason": reason}
    if extra:
        detail.update(extra)
    if include_field_errors:
        detail["fields"] = [
            {
                "loc": ["body", field_name],
                "code": reason,
                "message": message,
            }
        ]
    return detail


async def _prepare_readonly_fetch_context(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    data_source_id: UUID,
    secret_box: SecretBox,
    settings: Settings | None = None,
    platform_database_url: str | None = None,
    include_field_errors: bool = False,
    not_found_message: str,
    disabled_message: str,
    no_tables_message: str,
) -> _PreparedReadonlyFetchContext:
    row = (
        await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == data_source_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            not_found_message,
            detail=_build_fetch_validation_detail(
                reason="data_source_not_found",
                message=not_found_message,
                include_field_errors=include_field_errors,
                field_name="data_source_id",
            ),
        )
    if row.status != DataSourceStatus.ENABLED.value:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            disabled_message,
            detail=_build_fetch_validation_detail(
                reason="data_source_disabled",
                message=disabled_message,
                include_field_errors=include_field_errors,
                field_name="data_source_id",
            ),
        )

    allowed_tables = list(row.allowed_tables or [])
    if not allowed_tables:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            no_tables_message,
            detail=_build_fetch_validation_detail(
                reason="data_source_no_allowed_tables",
                message=no_tables_message,
                include_field_errors=include_field_errors,
                field_name="data_source_id",
            ),
        )

    plaintext_password = _decrypt_password(secret_box, tenant_id=tenant_id, row=row)
    target = BusinessPgTarget(
        host=row.host,
        port=int(row.port),
        database_name=row.database_name,
        schema_name=row.schema_name,
        username=row.username,
        password=plaintext_password,
        ssl_mode=row.ssl_mode,
    )
    if settings is not None:
        platform_db_name = _resolve_platform_database_name(settings)
    elif platform_database_url is not None:
        parsed_url = make_url(platform_database_url)
        platform_db_name = (parsed_url.database or "").strip() or None
    else:
        platform_db_name = None

    return _PreparedReadonlyFetchContext(
        target=target,
        allowed_tables=allowed_tables,
        platform_db_name=platform_db_name,
    )


def _execute_readonly_fetch_sync[FetchResultT](
    fetch_ctx: _PreparedReadonlyFetchContext,
    *,
    timeout_seconds: float,
    include_field_errors: bool,
    runner: Callable[[psycopg.Connection[Any]], FetchResultT],
) -> FetchResultT:
    timeout_ms = max(500, int(timeout_seconds * 1000))
    try:
        with open_verified_readonly_pg_connection(
            fetch_ctx.target,
            platform_database_name=fetch_ctx.platform_db_name,
            statement_timeout_ms=timeout_ms,
        ) as (pg_conn, _server_version):
            return runner(pg_conn)
    except AppError:
        raise
    except DuckDBQueryTimeoutError as exc:
        msg = str(exc)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail=_build_fetch_validation_detail(
                reason="fetch_query_timeout",
                message=msg,
                include_field_errors=include_field_errors,
                field_name="fetch_sql",
                extra={"timeout_seconds": timeout_seconds},
            ),
        ) from None
    except DuckDBSourceError as exc:
        msg = str(exc)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail=_build_fetch_validation_detail(
                reason="fetch_query_failed",
                message=msg,
                include_field_errors=include_field_errors,
                field_name="fetch_sql",
            ),
        ) from None
    except psycopg_errors.QueryCanceled as exc:
        msg = f"取数查询在业务库执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail=_build_fetch_validation_detail(
                reason="fetch_query_timeout",
                message=msg,
                include_field_errors=include_field_errors,
                field_name="fetch_sql",
                extra={"timeout_seconds": timeout_seconds},
            ),
        ) from exc
    except (psycopg.Error, OSError) as exc:
        safe_msg = _format_safe_pg_error(exc, password=fetch_ctx.target.password)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            safe_msg,
            detail=_build_fetch_validation_detail(
                reason="fetch_query_failed",
                message=safe_msg,
                include_field_errors=include_field_errors,
                field_name="data_source_id",
            ),
        ) from None


# 不注册为 AI 工具：只读取数会解密外部业务数据源连接凭据并按方案 SQL 访问业务库数据，严禁直接开放给 AI 智能体。
async def execute_data_source_readonly_fetch_preview_internal(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    data_source_id: UUID,
    fetch_sql: str,
    effective_month: str,
    limit: int,
    timeout_seconds: float,
    secret_box: SecretBox,
    settings: Settings,
) -> FetchPreviewExecutionResult:
    """内部只读执行方案取数预览（解密目标数据源凭据、走反内部库/白名单表连接器并在沙箱 DuckDB 限时限行执行）。"""
    from app.engine.sources import execute_readonly_fetch_preview

    fetch_ctx = await _prepare_readonly_fetch_context(
        tenant_session,
        tenant_id=tenant_id,
        data_source_id=data_source_id,
        secret_box=secret_box,
        settings=settings,
        include_field_errors=True,
        not_found_message="关联业务数据源不存在",
        disabled_message="关联业务数据源已停用，请先启用后再执行取数预览",
        no_tables_message="所选业务数据源未配置白名单表，请先在业务数据源管理中配置允许访问的表",
    )
    return await asyncio.to_thread(
        _execute_readonly_fetch_sync,
        fetch_ctx,
        timeout_seconds=timeout_seconds,
        include_field_errors=True,
        runner=lambda pg_conn: execute_readonly_fetch_preview(
            fetch_sql=fetch_sql,
            effective_month=effective_month,
            limit=limit,
            timeout_seconds=timeout_seconds,
            pg_conn=pg_conn,
            schema_name=fetch_ctx.target.schema_name,
            allowed_tables=fetch_ctx.allowed_tables,
        ),
    )


# 不注册为 AI 工具：全量只读取数会解密外部业务库凭据并拉取全部员工绩效输入明细，仅供后台异步计算任务内部调用。
async def execute_data_source_readonly_fetch_full_internal(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    data_source_id: UUID,
    fetch_sql: str,
    effective_month: str,
    timeout_seconds: float = 120.0,
    secret_box: SecretBox,
    settings: Settings | None = None,
    platform_database_url: str | None = None,
) -> pl.DataFrame:
    """内部全量只读执行考核方案取数 SQL（走反内部库/白名单表连接器与沙箱 DuckDB，返回完整 Polars DataFrame）。"""
    from app.engine.sources import execute_readonly_fetch_full

    fetch_ctx = await _prepare_readonly_fetch_context(
        tenant_session,
        tenant_id=tenant_id,
        data_source_id=data_source_id,
        secret_box=secret_box,
        settings=settings,
        platform_database_url=platform_database_url,
        include_field_errors=False,
        not_found_message="取数配置关联的业务数据源不存在或已被移除",
        disabled_message="取数配置关联的业务数据源已停用，无法执行正式取数",
        no_tables_message="所选业务数据源未配置白名单表，无法执行正式取数",
    )
    return await asyncio.to_thread(
        _execute_readonly_fetch_sync,
        fetch_ctx,
        timeout_seconds=timeout_seconds,
        include_field_errors=False,
        runner=lambda pg_conn: execute_readonly_fetch_full(
            fetch_sql=fetch_sql,
            effective_month=effective_month,
            timeout_seconds=timeout_seconds,
            pg_conn=pg_conn,
            schema_name=fetch_ctx.target.schema_name,
            allowed_tables=fetch_ctx.allowed_tables,
        ),
    )


async def extract_analysis_columns(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    source_id: UUID,
    secret_box: SecretBox,
    settings: Settings,
    table: str,
    columns: list[str],
    timeout: int,
    max_rows: int,
    schema_only: bool = False,
) -> pl.DataFrame:
    """仅供分析服务加载已分类列和映射键，涉及原始数据，不注册为 AI 工具。"""
    ctx = await _prepare_readonly_fetch_context(
        session,
        tenant_id=tenant_id,
        data_source_id=source_id,
        secret_box=secret_box,
        settings=settings,
        include_field_errors=False,
        not_found_message="数据源不存在",
        disabled_message="数据源已停用",
        no_tables_message="未配置白名单表",
    )
    spec = PgTableExtractSpec(table_name=table, columns=columns)
    return await asyncio.to_thread(
        _execute_readonly_fetch_sync,
        ctx,
        timeout_seconds=timeout,
        include_field_errors=False,
        runner=lambda conn: extract_tables_from_readonly_pg(
            conn,
            schema_name=ctx.target.schema_name,
            allowed_tables=ctx.allowed_tables,
            table_specs=[spec],
            max_rows=max_rows,
            schema_only=schema_only,
        )[table],
    )
