"""租户只读业务数据源管理服务层。

不注册为 AI 工具：业务数据源配置涉及外部数据库连接凭据与白名单边界，严禁开放给 AI 智能体创建、修改或探测连接。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NoReturn
from uuid import UUID, uuid4

import polars as pl
import psycopg
from psycopg import errors as psycopg_errors
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import DATA_SOURCE_MANAGE
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.cancellation import await_completion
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
    TenantDataSourceConnector,
)
from app.engine.analytics.identifiers import IDENTIFIER_PATTERN
from app.engine.analytics.readonly_pg import (
    DEFAULT_STREAM_BATCH_ROWS,
    AdaptivePgTableResult,
    DuckDBSourceError,
    PgTableExtractSpec,
    StreamedPgTableResult,
    extract_table_adaptive_from_readonly_pg,
    extract_table_to_parquet_from_readonly_pg,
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
from app.modules.data_sources.extended_connectors import (
    ExtendedConnectorTarget,
    assert_safe_extended_host_static,
    extract_extended_table_sync,
    inspect_extended_tables_sync,
    probe_extended_connection_sync,
    validate_connector_config,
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

_DATA_SOURCE_NOT_FOUND_MESSAGE: Final[str] = "业务数据源不存在"
_VERSION_CONFLICT_MESSAGE: Final[str] = "业务数据源已被他人修改，请刷新后重试"
_SERVICE_ACCOUNT_FORBIDDEN_MESSAGE: Final[str] = "服务账号禁止管理或探测业务数据源凭据"
_PASSWORD_REQUIRED_ON_TARGET_CHANGE_MESSAGE: Final[str] = (
    "修改连接主机、端口、数据库名、账号、接口路径、认证模式或降低 SSL 模式时，必须重新输入数据库密码"
)
_SSL_MODE_STRENGTH: Final[dict[str, int]] = {
    DataSourceSslMode.DISABLE.value: 0,
    DataSourceSslMode.PREFER.value: 1,
    DataSourceSslMode.REQUIRE.value: 2,
}


def _normalize_connector_config(db_kind: DataSourceDbKind, raw_config: dict[str, Any] | None) -> dict[str, Any]:
    validated = validate_connector_config(db_kind, raw_config)
    if isinstance(validated, dict):
        return dict(validated)
    return validated.model_dump(mode="json")


def _assert_kind_allowed_tables(db_kind: DataSourceDbKind, tables: Sequence[str]) -> None:
    if db_kind in {DataSourceDbKind.POSTGRESQL, DataSourceDbKind.CLICKHOUSE_HTTP}:
        import re

        pattern = re.compile(IDENTIFIER_PATTERN)
        for name in tables:
            if pattern.fullmatch(name) is None:
                _raise_field_validation_error(
                    loc=("body", "allowed_tables"),
                    code="invalid_table_identifier",
                    message=f"白名单表名格式无效（须为合法 SQL 标识符）：{name}",
                )


def _assert_password_reuse_allowed(
    *,
    existing: TenantDataSource,
    host: str,
    port: int,
    database_name: str,
    username: str,
    ssl_mode: str,
    db_kind: str | None = None,
    existing_connector_config: dict[str, Any] | None = None,
    next_connector_config: dict[str, Any] | None = None,
) -> None:
    """防凭据重定向外泄：留空复用原加密密码时，禁止改动连接目标、接口路径、认证模式或降低 SSL 强度。"""
    existing_ssl_rank = _SSL_MODE_STRENGTH.get(existing.ssl_mode, 0)
    next_ssl_rank = _SSL_MODE_STRENGTH.get(ssl_mode, 0)
    kind_changed = db_kind is not None and db_kind != existing.db_kind
    endpoint_or_auth_changed = False
    if existing.db_kind != DataSourceDbKind.POSTGRESQL.value and next_connector_config is not None:
        old_cfg = existing_connector_config or {}
        if old_cfg.get("endpoint_path", "/") != next_connector_config.get("endpoint_path", "/") or old_cfg.get(
            "auth_header_mode"
        ) != next_connector_config.get("auth_header_mode"):
            endpoint_or_auth_changed = True
    if (
        kind_changed
        or endpoint_or_auth_changed
        or host != existing.host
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


async def _load_connector_config(tenant_session: AsyncSession, data_source_id: UUID) -> dict[str, Any]:
    cfg_row = (
        await tenant_session.execute(
            select(TenantDataSourceConnector).where(TenantDataSourceConnector.data_source_id == data_source_id)
        )
    ).scalar_one_or_none()
    return dict(cfg_row.connector_config) if cfg_row is not None and isinstance(cfg_row.connector_config, dict) else {}


async def _load_connector_configs(
    tenant_session: AsyncSession,
    data_source_ids: Sequence[UUID],
) -> dict[UUID, dict[str, Any]]:
    if not data_source_ids:
        return {}
    rows = (
        (
            await tenant_session.execute(
                select(TenantDataSourceConnector).where(TenantDataSourceConnector.data_source_id.in_(data_source_ids))
            )
        )
        .scalars()
        .all()
    )
    return {r.data_source_id: (dict(r.connector_config) if isinstance(r.connector_config, dict) else {}) for r in rows}


async def _upsert_connector_config(
    tenant_session: AsyncSession,
    *,
    data_source_id: UUID,
    connector_config: dict[str, Any],
    now: datetime,
) -> None:
    existing = (
        await tenant_session.execute(
            select(TenantDataSourceConnector).where(TenantDataSourceConnector.data_source_id == data_source_id)
        )
    ).scalar_one_or_none()
    if existing is None:
        tenant_session.add(
            TenantDataSourceConnector(
                data_source_id=data_source_id,
                connector_config=dict(connector_config),
                updated_at=now,
            )
        )
    else:
        existing.connector_config = dict(connector_config)
        existing.updated_at = now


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


def _serialize_data_source(
    row: TenantDataSource,
    *,
    connector_config: dict[str, Any] | None = None,
) -> DataSourceItem:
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
        connector_config=dict(connector_config or {}),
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
    connector_configs = await _load_connector_configs(tenant_session, [row.id for row in rows])
    return DataSourceListResponse(
        items=[_serialize_data_source(row, connector_config=connector_configs.get(row.id)) for row in rows],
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
    cfg = await _load_connector_config(tenant_session, row.id)
    return _serialize_data_source(row, connector_config=cfg)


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

        normalized_cfg = _normalize_connector_config(payload.db_kind, payload.connector_config)
        _assert_kind_allowed_tables(payload.db_kind, payload.allowed_tables)
        if payload.db_kind is DataSourceDbKind.POSTGRESQL:
            assert_safe_target_static(
                host=payload.host,
                database_name=payload.database_name,
                platform_database_name=_resolve_platform_database_name(settings),
            )
        else:
            assert_safe_extended_host_static(payload.host)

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
        if payload.db_kind is not DataSourceDbKind.POSTGRESQL:
            await _upsert_connector_config(
                tenant_session,
                data_source_id=ds_id,
                connector_config=normalized_cfg,
                now=now,
            )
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
        item = _serialize_data_source(new_row, connector_config=normalized_cfg)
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

        row_kind = DataSourceDbKind(row.db_kind)
        existing_cfg = await _load_connector_config(tenant_session, row.id)
        next_cfg = (
            _normalize_connector_config(row_kind, payload.connector_config)
            if payload.connector_config is not None
            else existing_cfg
        )
        _assert_kind_allowed_tables(row_kind, payload.allowed_tables)
        if row_kind is DataSourceDbKind.POSTGRESQL:
            assert_safe_target_static(
                host=payload.host,
                database_name=payload.database_name,
                platform_database_name=_resolve_platform_database_name(settings),
            )
        else:
            assert_safe_extended_host_static(payload.host)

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
                existing_connector_config=existing_cfg,
                next_connector_config=next_cfg,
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
        if row_kind is not DataSourceDbKind.POSTGRESQL and payload.connector_config is not None:
            await _upsert_connector_config(
                tenant_session,
                data_source_id=row.id,
                connector_config=next_cfg,
                now=now,
            )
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
        item = _serialize_data_source(row, connector_config=next_cfg)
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
        existing_cfg = await _load_connector_config(tenant_session, row.id)
        if from_status == target_status.value:
            item = _serialize_data_source(row, connector_config=existing_cfg)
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
        item = _serialize_data_source(row, connector_config=existing_cfg)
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
        row_kind = DataSourceDbKind(row.db_kind)
        if row_kind is DataSourceDbKind.POSTGRESQL:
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
        else:
            cfg = await _load_connector_config(tenant_session, row.id)
            ext_target = ExtendedConnectorTarget(
                db_kind=row_kind,
                host=row.host,
                port=int(row.port),
                database_name=row.database_name,
                schema_name=row.schema_name,
                username=row.username,
                password=plaintext_password,
                allowed_tables=tuple(row.allowed_tables or []),
                connector_config=cfg,
            )
            probe = await asyncio.to_thread(probe_extended_connection_sync, ext_target)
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

    normalized_cfg = _normalize_connector_config(payload.db_kind, payload.connector_config)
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
        existing_cfg = await _load_connector_config(tenant_session, existing_row.id)
        _assert_password_reuse_allowed(
            existing=existing_row,
            host=payload.host,
            port=payload.port,
            database_name=payload.database_name,
            username=payload.username,
            ssl_mode=payload.ssl_mode.value,
            db_kind=payload.db_kind.value,
            existing_connector_config=existing_cfg,
            next_connector_config=normalized_cfg,
        )
        effective_password = _decrypt_password(secret_box, tenant_id=ctx.tenant_id, row=existing_row)

    if payload.db_kind is DataSourceDbKind.POSTGRESQL:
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
    else:
        ext_target = ExtendedConnectorTarget(
            db_kind=payload.db_kind,
            host=payload.host,
            port=payload.port,
            database_name=payload.database_name,
            schema_name=payload.schema_name,
            username=payload.username,
            password=effective_password,
            allowed_tables=tuple(payload.allowed_tables or []),
            connector_config=normalized_cfg,
        )
        probe = await asyncio.to_thread(probe_extended_connection_sync, ext_target)
    return DataSourceConnectionTestResponse(
        ok=probe.ok,
        latency_ms=probe.latency_ms,
        server_version=probe.server_version,
        message=probe.message,
        tested_at=read_clock(clock),
    )


# 不注册为 AI 工具：表结构探测会解密数据源连接凭据并直连外部业务库，不直接暴露为 AI 工具。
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
    tenant_id = ctx.tenant_id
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
    row_kind = DataSourceDbKind(row.db_kind)
    if row_kind is DataSourceDbKind.POSTGRESQL:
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
    else:
        cfg = await _load_connector_config(tenant_session, row.id)
        ext_target = ExtendedConnectorTarget(
            db_kind=row_kind,
            host=row.host,
            port=int(row.port),
            database_name=row.database_name,
            schema_name=row.schema_name,
            username=row.username,
            password=plaintext_password,
            allowed_tables=tuple(allowed_tables),
            connector_config=cfg,
        )
        inspected = await asyncio.to_thread(
            inspect_extended_tables_sync,
            ext_target,
            allowed_tables=allowed_tables,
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


@dataclass(frozen=True, slots=True)
class _PreparedReadonlyFetchContext:
    db_kind: DataSourceDbKind
    target: BusinessPgTarget | None
    extended_target: ExtendedConnectorTarget | None
    allowed_tables: list[str]
    platform_db_name: str | None


async def _prepare_readonly_fetch_context(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    data_source_id: UUID,
    secret_box: SecretBox,
    settings: Settings,
) -> _PreparedReadonlyFetchContext:
    row = (
        await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == data_source_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "数据源不存在",
            detail={"reason": "data_source_not_found"},
        )
    if row.status != DataSourceStatus.ENABLED.value:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "数据源已停用",
            detail={"reason": "data_source_disabled"},
        )

    allowed_tables = list(row.allowed_tables or [])
    if not allowed_tables:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "未配置白名单表",
            detail={"reason": "data_source_no_allowed_tables"},
        )

    plaintext_password = _decrypt_password(secret_box, tenant_id=tenant_id, row=row)
    row_kind = DataSourceDbKind(row.db_kind)
    if row_kind is DataSourceDbKind.POSTGRESQL:
        target = BusinessPgTarget(
            host=row.host,
            port=int(row.port),
            database_name=row.database_name,
            schema_name=row.schema_name,
            username=row.username,
            password=plaintext_password,
            ssl_mode=row.ssl_mode,
        )
        return _PreparedReadonlyFetchContext(
            db_kind=row_kind,
            target=target,
            extended_target=None,
            allowed_tables=allowed_tables,
            platform_db_name=_resolve_platform_database_name(settings),
        )
    cfg = await _load_connector_config(tenant_session, row.id)
    ext_target = ExtendedConnectorTarget(
        db_kind=row_kind,
        host=row.host,
        port=int(row.port),
        database_name=row.database_name,
        schema_name=row.schema_name,
        username=row.username,
        password=plaintext_password,
        allowed_tables=tuple(allowed_tables),
        connector_config=cfg,
    )
    return _PreparedReadonlyFetchContext(
        db_kind=row_kind,
        target=None,
        extended_target=ext_target,
        allowed_tables=allowed_tables,
        platform_db_name=_resolve_platform_database_name(settings),
    )


def _execute_readonly_fetch_sync[FetchResultT](
    fetch_ctx: _PreparedReadonlyFetchContext,
    *,
    timeout_seconds: float,
    max_statement_timeout_ms: int = 60_000,
    runner: Callable[[psycopg.Connection[Any]], FetchResultT],
) -> FetchResultT:
    assert fetch_ctx.target is not None
    timeout_ms = max(500, int(timeout_seconds * 1000))
    try:
        with open_verified_readonly_pg_connection(
            fetch_ctx.target,
            platform_database_name=fetch_ctx.platform_db_name,
            statement_timeout_ms=timeout_ms,
            max_statement_timeout_ms=max_statement_timeout_ms,
        ) as (pg_conn, _server_version):
            return runner(pg_conn)
    except AppError:
        raise
    except DuckDBSourceError as exc:
        msg = str(exc)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={"reason": "fetch_query_failed"},
        ) from None
    except psycopg_errors.QueryCanceled as exc:
        msg = f"取数查询在业务库执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={"reason": "fetch_query_timeout", "timeout_seconds": timeout_seconds},
        ) from exc
    except (psycopg.Error, OSError) as exc:
        safe_msg = _format_safe_pg_error(exc, password=fetch_ctx.target.password)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            safe_msg,
            detail={"reason": "fetch_query_failed"},
        ) from None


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
    )
    if isinstance(ctx.extended_target, ExtendedConnectorTarget):
        ext_fetch = asyncio.to_thread(
            extract_extended_table_sync,
            ctx.extended_target,
            table_name=table,
            columns=columns,
            max_rows=max_rows,
            schema_only=schema_only,
        )
        return await await_completion(ext_fetch)
    pg_target = ctx.target
    assert pg_target is not None
    spec = PgTableExtractSpec(table_name=table, columns=columns)
    # 同步查询不随外层协程一起取消，连接关闭后再让 RunTracker 释放运行名额。
    fetch = asyncio.to_thread(
        _execute_readonly_fetch_sync,
        ctx,
        timeout_seconds=timeout,
        runner=lambda conn: extract_tables_from_readonly_pg(
            conn,
            schema_name=pg_target.schema_name,
            allowed_tables=ctx.allowed_tables,
            table_specs=[spec],
            max_rows=max_rows,
            schema_only=schema_only,
        )[table],
    )
    return await await_completion(fetch)


async def extract_analysis_columns_to_parquet(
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
    output_dir: Path,
    batch_rows: int = DEFAULT_STREAM_BATCH_ROWS,
    max_bytes: int | None = None,
    schema_only: bool = False,
    check_cancelled: Callable[[], None] | None = None,
) -> StreamedPgTableResult:
    """仅供分析外存引擎将外部只读数据源按服务端游标分批流式落盘 Parquet，不注册为 AI 工具。"""
    ctx = await _prepare_readonly_fetch_context(
        session,
        tenant_id=tenant_id,
        data_source_id=source_id,
        secret_box=secret_box,
        settings=settings,
    )
    if isinstance(ctx.extended_target, ExtendedConnectorTarget):
        ext_target = ctx.extended_target

        def _extract_ext_to_parquet() -> StreamedPgTableResult:
            frame = extract_extended_table_sync(
                ext_target,
                table_name=table,
                columns=columns,
                max_rows=max_rows,
                schema_only=schema_only,
            )
            part_path = output_dir.resolve(strict=True) / "part_000000.parquet"
            frame.write_parquet(part_path, compression="zstd")
            size_bytes = part_path.stat().st_size
            if max_bytes is not None and size_bytes > max_bytes:
                with contextlib.suppress(OSError):
                    part_path.unlink()
                raise AppError(ErrorCode.ANALYSIS_LIMIT, "数据源落盘超过外存临时空间上限")
            return StreamedPgTableResult(
                table_name=table,
                parquet_paths=(part_path,),
                schema=dict(frame.schema),
                row_count=frame.height,
                batch_count=1 if frame.height > 0 else 0,
                total_bytes=size_bytes,
            )

        return await await_completion(asyncio.to_thread(_extract_ext_to_parquet))

    pg_target = ctx.target
    assert pg_target is not None
    spec = PgTableExtractSpec(table_name=table, columns=columns)
    max_timeout_ms = max(60_000, min(int(timeout) * 1000, 600_000))
    fetch = asyncio.to_thread(
        _execute_readonly_fetch_sync,
        ctx,
        timeout_seconds=timeout,
        max_statement_timeout_ms=max_timeout_ms,
        runner=lambda conn: extract_table_to_parquet_from_readonly_pg(
            conn,
            schema_name=pg_target.schema_name,
            allowed_tables=ctx.allowed_tables,
            spec=spec,
            output_dir=output_dir,
            max_rows=max_rows,
            batch_rows=batch_rows,
            max_bytes=max_bytes,
            schema_only=schema_only,
            check_cancelled=check_cancelled,
        ),
    )
    return await await_completion(fetch)


async def extract_analysis_columns_adaptive(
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
    spill_threshold_rows: int,
    output_dir_factory: Callable[[], Path],
    batch_rows: int = DEFAULT_STREAM_BATCH_ROWS,
    max_bytes: int | None = None,
    check_cancelled: Callable[[], None] | None = None,
    run_sync: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
) -> AdaptivePgTableResult:
    """仅供分析外存引擎单趟自适应加载外部只读表：小表零落盘、超阈值分批流式落盘且支持实时取消。"""
    ctx = await _prepare_readonly_fetch_context(
        session,
        tenant_id=tenant_id,
        data_source_id=source_id,
        secret_box=secret_box,
        settings=settings,
    )

    def _run_extract() -> AdaptivePgTableResult:
        if isinstance(ctx.extended_target, ExtendedConnectorTarget):
            frame = extract_extended_table_sync(
                ctx.extended_target,
                table_name=table,
                columns=columns,
                max_rows=max_rows,
                schema_only=False,
            )
            if frame.height <= spill_threshold_rows:
                return AdaptivePgTableResult(
                    table_name=table,
                    schema=dict(frame.schema),
                    row_count=frame.height,
                    frame=frame,
                    streamed=None,
                )
            out_dir = output_dir_factory().resolve(strict=True)
            part_path = out_dir / "part_000000.parquet"
            frame.write_parquet(part_path, compression="zstd")
            size_bytes = part_path.stat().st_size
            if max_bytes is not None and size_bytes > max_bytes:
                with contextlib.suppress(OSError):
                    part_path.unlink()
                raise AppError(ErrorCode.ANALYSIS_LIMIT, "数据源落盘超过外存临时空间上限")
            return AdaptivePgTableResult(
                table_name=table,
                schema=dict(frame.schema),
                row_count=frame.height,
                frame=None,
                streamed=StreamedPgTableResult(
                    table_name=table,
                    parquet_paths=(part_path,),
                    schema=dict(frame.schema),
                    row_count=frame.height,
                    batch_count=1,
                    total_bytes=size_bytes,
                ),
            )

        pg_target = ctx.target
        assert pg_target is not None
        spec = PgTableExtractSpec(table_name=table, columns=columns)
        max_timeout_ms = max(60_000, min(int(timeout) * 1000, 600_000))
        try:
            return _execute_readonly_fetch_sync(
                ctx,
                timeout_seconds=timeout,
                max_statement_timeout_ms=max_timeout_ms,
                runner=lambda conn: extract_table_adaptive_from_readonly_pg(
                    conn,
                    schema_name=pg_target.schema_name,
                    allowed_tables=ctx.allowed_tables,
                    spec=spec,
                    spill_threshold_rows=spill_threshold_rows,
                    output_dir_factory=output_dir_factory,
                    max_rows=max_rows,
                    batch_rows=batch_rows,
                    max_bytes=max_bytes,
                    check_cancelled=check_cancelled,
                ),
            )
        except AppError as exc:
            if exc.code is ErrorCode.VALIDATION_FAILED and (
                "超过单表读取上限" in exc.message or "超过外存临时空间上限" in exc.message
            ):
                raise AppError(ErrorCode.ANALYSIS_LIMIT, exc.message, detail=exc.detail) from None
            raise

    if run_sync is not None:
        return await run_sync(_run_extract)
    return await await_completion(asyncio.to_thread(_run_extract))
