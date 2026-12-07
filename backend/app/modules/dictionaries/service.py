"""租户数据字典领域服务层：字典类型与字典项 CRUD、拖拽排序、内置只读保护与启用项只读查询。

v1 尚无业务表引用字典项，首个引用字典项的业务切片须同 PR 为删除字典项加上引用检查。
"""

import contextlib
import json
import re
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    DICTIONARY_ITEM_UPDATE,
    DICTIONARY_TYPE_CREATE,
    DICTIONARY_TYPE_DELETE,
    DICTIONARY_TYPE_UPDATE,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.tenant.dictionaries import (
    DictionaryItem,
    DictionaryItemColor,
    DictionaryStatus,
    DictionaryType,
)
from app.modules.dictionaries.schemas import (
    CreateDictionaryItemRequest,
    CreateDictionaryTypeRequest,
    DictionaryItemResponse,
    DictionaryTypeDetailResponse,
    DictionaryTypeListResponse,
    DictionaryTypeSortField,
    DictionaryTypeSummary,
    ReorderDictionaryItemsRequest,
    UpdateDictionaryItemRequest,
    UpdateDictionaryTypeRequest,
    UpdateDictionaryTypeStatusRequest,
)
from app.tenancy.builtin_dictionaries import (
    BUILTIN_DICTIONARIES,
    BuiltinDictionaryItemSpec,
    BuiltinDictionarySyncResult,
    BuiltinDictionaryTypeSpec,
    sync_builtin_dictionaries,
)

MAX_DICTIONARY_ITEMS_PER_TYPE: Final[int] = 500
_TYPE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_ITEM_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass(frozen=True, slots=True)
class EnabledDictionaryItem:
    """只读启用字典项条目，供业务表单与 S6 form_fill 枚举来源使用。"""

    item_id: UUID
    value: str
    label: str
    color: DictionaryItemColor
    sort_order: int


def _field_err(loc: list[str | int], code: str, message: str) -> dict[str, JsonValue]:
    return {"loc": list(loc), "code": code, "message": message}


def _raise_validation(message: str, fields: list[dict[str, JsonValue]]) -> None:
    raise AppError(ErrorCode.VALIDATION_FAILED, message, detail={"fields": list(fields)})


def _normalize_optional_text(raw: str | None, *, field_name: str, max_len: int = 200) -> str | None:
    if raw is None:
        return None
    if "\x00" in raw:
        _raise_validation(
            "输入内容不能包含非法空字符",
            [_field_err(["body", field_name], "invalid_characters", "输入内容不能包含非法空字符")],
        )
    stripped = raw.strip()
    if not stripped:
        return None
    if len(stripped) > max_len:
        _raise_validation(
            f"长度不能超过 {max_len} 个字符",
            [_field_err(["body", field_name], "max_length", f"长度不能超过 {max_len} 个字符")],
        )
    return stripped


def _normalize_required_name(raw: str, *, field_name: str, label: str, max_len: int = 64) -> str:
    if "\x00" in raw:
        _raise_validation(
            f"{label}不能包含非法空字符",
            [_field_err(["body", field_name], "invalid_characters", f"{label}不能包含非法空字符")],
        )
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > max_len:
        _raise_validation(
            f"{label}长度须在 1 到 {max_len} 个字符之间",
            [_field_err(["body", field_name], "invalid_length", f"{label}长度须在 1 到 {max_len} 个字符之间")],
        )
    return cleaned


def _to_item_response(item: DictionaryItem) -> DictionaryItemResponse:
    return DictionaryItemResponse(
        item_id=item.id,
        value=item.value,
        label=item.label,
        color=DictionaryItemColor(item.color),
        status=DictionaryStatus(item.status),
        remark=item.remark,
        builtin=bool(item.is_builtin),
        sort_order=int(item.sort_order),
        version=int(item.version),
    )


def _to_type_summary(dtype: DictionaryType, *, item_count: int) -> DictionaryTypeSummary:
    return DictionaryTypeSummary(
        type_id=dtype.id,
        code=dtype.code,
        name=dtype.name,
        description=dtype.description,
        status=DictionaryStatus(dtype.status),
        builtin=bool(dtype.is_builtin),
        sort_order=int(dtype.sort_order),
        item_count=item_count,
        updated_at=dtype.updated_at,
        version=int(dtype.version),
    )


async def _load_type_detail(tenant_session: AsyncSession, dtype: DictionaryType) -> DictionaryTypeDetailResponse:
    items = list(
        (
            await tenant_session.execute(
                select(DictionaryItem)
                .where(DictionaryItem.type_id == dtype.id)
                .order_by(DictionaryItem.sort_order.asc(), DictionaryItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return DictionaryTypeDetailResponse(
        type_id=dtype.id,
        code=dtype.code,
        name=dtype.name,
        description=dtype.description,
        status=DictionaryStatus(dtype.status),
        builtin=bool(dtype.is_builtin),
        sort_order=int(dtype.sort_order),
        item_count=len(items),
        updated_at=dtype.updated_at,
        version=int(dtype.version),
        items=[_to_item_response(item) for item in items],
    )


def _assert_not_builtin(is_builtin: bool, *, entity_label: str) -> None:
    if is_builtin:
        _raise_validation(
            f"内置{entity_label}不允许修改或删除",
            [_field_err(["path"], "builtin_readonly", f"内置{entity_label}不允许修改或删除")],
        )


def _assert_version_matches(current_version: int, expected_version: int, *, entity_label: str) -> None:
    if current_version != expected_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            f"{entity_label}已被他人修改，请刷新后重试",
            detail={"current_version": current_version},
        )


def _escape_like_pattern(keyword: str) -> str:
    return keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _rollback_write_sessions(tenant_session: AsyncSession, platform_session: AsyncSession) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


# 随 S6 作为 form_fill 场景字典枚举项来源（只读、非工具）。
async def get_enabled_items(
    tenant_session: AsyncSession,
    type_code: str,
) -> list[EnabledDictionaryItem]:
    """按排序返回指定启用字典类型下的全部启用字典项（类型不存在或已停用返回空列表）。"""
    clean_code = type_code.strip()
    if not clean_code:
        return []

    rows = (
        (
            await tenant_session.execute(
                select(DictionaryItem)
                .join(DictionaryType, DictionaryType.id == DictionaryItem.type_id)
                .where(
                    DictionaryType.code == clean_code,
                    DictionaryType.status == DictionaryStatus.ENABLED.value,
                    DictionaryItem.status == DictionaryStatus.ENABLED.value,
                )
                .order_by(DictionaryItem.sort_order.asc(), DictionaryItem.id.asc())
            )
        )
        .scalars()
        .all()
    )

    return [
        EnabledDictionaryItem(
            item_id=row.id,
            value=row.value,
            label=row.label,
            color=DictionaryItemColor(row.color),
            sort_order=int(row.sort_order),
        )
        for row in rows
    ]


# 签定为禁止 AI 调用：数据字典管理列表与维护接口不向 AI 智能体开放。
async def list_dictionary_types(
    tenant_session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    sort: DictionaryTypeSortField = "sort_order",
    keyword: str | None = None,
    status_filter: DictionaryStatus | None = None,
) -> DictionaryTypeListResponse:
    """分页筛选查询当前租户的字典类型列表及各自字典项计数。"""
    raw_max_page_size = get_config_value(PAGE_SIZE_MAX_KEY)
    if isinstance(raw_max_page_size, bool) or not isinstance(raw_max_page_size, int) or raw_max_page_size < 1:
        raise RuntimeError(f"配置项 {PAGE_SIZE_MAX_KEY} 必须为正整数")
    effective_page_size = min(page_size, raw_max_page_size)

    filters = []
    if status_filter is not None:
        filters.append(DictionaryType.status == status_filter.value)

    if keyword is not None:
        if "\x00" in keyword:
            _raise_validation(
                "搜索关键字不能包含非法空字符",
                [_field_err(["query", "keyword"], "invalid_characters", "搜索关键字不能包含非法空字符")],
            )
        clean_kw = keyword.strip()
        if len(clean_kw) > 64:
            _raise_validation(
                "搜索关键字长度不能超过 64 个字符",
                [_field_err(["query", "keyword"], "max_length", "搜索关键字长度不能超过 64 个字符")],
            )
        if clean_kw:
            escaped = _escape_like_pattern(clean_kw)
            pattern = f"%{escaped}%"
            filters.append(
                or_(
                    DictionaryType.code.ilike(pattern, escape="\\"),
                    DictionaryType.name.ilike(pattern, escape="\\"),
                )
            )

    total = int(
        (await tenant_session.execute(select(func.count()).select_from(DictionaryType).where(*filters))).scalar_one()
    )

    sort_map = {
        "sort_order": (DictionaryType.sort_order.asc(), DictionaryType.code.asc(), DictionaryType.id.asc()),
        "-sort_order": (DictionaryType.sort_order.desc(), DictionaryType.code.asc(), DictionaryType.id.asc()),
        "code": (DictionaryType.code.asc(), DictionaryType.id.asc()),
        "-code": (DictionaryType.code.desc(), DictionaryType.id.asc()),
        "name": (DictionaryType.name.asc(), DictionaryType.id.asc()),
        "-name": (DictionaryType.name.desc(), DictionaryType.id.asc()),
        "updated_at": (DictionaryType.updated_at.asc(), DictionaryType.id.asc()),
        "-updated_at": (DictionaryType.updated_at.desc(), DictionaryType.id.asc()),
    }
    order_clauses = sort_map[sort]
    offset = (page - 1) * effective_page_size

    count_subq = (
        select(
            DictionaryItem.type_id.label("type_id"),
            func.count(DictionaryItem.id).label("item_count"),
        )
        .group_by(DictionaryItem.type_id)
        .subquery()
    )

    rows = (
        await tenant_session.execute(
            select(DictionaryType, func.coalesce(count_subq.c.item_count, 0))
            .outerjoin(count_subq, count_subq.c.type_id == DictionaryType.id)
            .where(*filters)
            .order_by(*order_clauses)
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    return DictionaryTypeListResponse(
        items=[_to_type_summary(dtype, item_count=int(cnt)) for dtype, cnt in rows],
        total=total,
        page=page,
        page_size=effective_page_size,
    )


# 签定为禁止 AI 调用：数据字典详情与管理维护接口不向 AI 智能体开放。
async def get_dictionary_type(
    tenant_session: AsyncSession,
    *,
    type_id: UUID,
) -> DictionaryTypeDetailResponse:
    """获取单个字典类型详情及其全部字典项（按排序号升序）。"""
    dtype = (
        await tenant_session.execute(select(DictionaryType).where(DictionaryType.id == type_id))
    ).scalar_one_or_none()
    if dtype is None:
        raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")
    return await _load_type_detail(tenant_session, dtype)


# 签定为禁止 AI 调用：数据字典写入操作严禁向 AI 智能体开放。
async def create_dictionary_type(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    payload: CreateDictionaryTypeRequest,
    *,
    clock: UtcClock = utc_now,
) -> DictionaryTypeDetailResponse:
    """新建自定义字典类型，校验编码格式及编码/名称唯一性并写入租户操作审计。"""
    fields: list[dict[str, JsonValue]] = []
    if "\x00" in payload.code:
        fields.append(_field_err(["body", "code"], "invalid_characters", "字典类型编码不能包含非法空字符"))
    clean_code = payload.code.strip()
    if not _TYPE_CODE_RE.fullmatch(clean_code):
        fields.append(
            _field_err(
                ["body", "code"],
                "invalid_format",
                "字典类型编码须以小写字母开头，长度 2–64 位，仅允许小写字母、数字和下划线",
            )
        )
    if fields:
        _raise_validation("字典类型编码格式无效", fields)

    clean_name = _normalize_required_name(payload.name, field_name="name", label="字典类型名称")
    clean_desc = _normalize_optional_text(payload.description, field_name="description")

    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_TYPE_CREATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        conflict_rows = (
            await tenant_session.execute(
                select(DictionaryType.code, DictionaryType.name).where(
                    or_(DictionaryType.code == clean_code, DictionaryType.name == clean_name)
                )
            )
        ).all()
        conflict_fields: list[dict[str, JsonValue]] = []
        if any(r[0] == clean_code for r in conflict_rows):
            conflict_fields.append(_field_err(["body", "code"], "code_taken", f"字典类型编码「{clean_code}」已存在"))
        if any(r[1] == clean_name for r in conflict_rows):
            conflict_fields.append(_field_err(["body", "name"], "name_taken", f"字典类型名称「{clean_name}」已存在"))
        if conflict_fields:
            _raise_validation("字典类型编码或名称已存在", conflict_fields)

        if payload.sort_order is None:
            max_order = (
                await tenant_session.execute(select(func.coalesce(func.max(DictionaryType.sort_order), 0)))
            ).scalar_one()
            sort_order = int(max_order) + 1
        else:
            sort_order = payload.sort_order

        now = read_clock(clock)
        dtype = DictionaryType(
            code=clean_code,
            name=clean_name,
            description=clean_desc,
            status=DictionaryStatus.ENABLED.value,
            is_builtin=False,
            sort_order=sort_order,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            updated_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(dtype)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            await _rollback_write_sessions(tenant_session, platform_session)
            err_msg = str(exc.orig or exc).lower()
            if "code" in err_msg:
                _raise_validation(
                    "字典类型编码已存在",
                    [_field_err(["body", "code"], "code_taken", f"字典类型编码「{clean_code}」已存在")],
                )
            _raise_validation(
                "字典类型名称已存在",
                [_field_err(["body", "name"], "name_taken", f"字典类型名称「{clean_name}」已存在")],
            )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_TYPE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_type",
            target_id=dtype.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "code": dtype.code,
                "name": dtype.name,
                "sort_order": int(dtype.sort_order),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _load_type_detail(tenant_session, dtype)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典写入操作严禁向 AI 智能体开放。
async def update_dictionary_type(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    type_id: UUID,
    payload: UpdateDictionaryTypeRequest,
    clock: UtcClock = utc_now,
) -> DictionaryTypeDetailResponse:
    """更新字典类型名称、说明与排序号（内置只读，版本防并发覆盖，编码不可改）。"""
    clean_name = _normalize_required_name(payload.name, field_name="name", label="字典类型名称")
    clean_desc = _normalize_optional_text(payload.description, field_name="description")

    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_TYPE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")

        _assert_not_builtin(dtype.is_builtin, entity_label="字典类型")
        _assert_version_matches(int(dtype.version), payload.version, entity_label="字典类型")

        name_conflict = (
            await tenant_session.execute(
                select(DictionaryType.id).where(DictionaryType.name == clean_name, DictionaryType.id != dtype.id)
            )
        ).scalar_one_or_none()
        if name_conflict is not None:
            _raise_validation(
                "字典类型名称已存在",
                [_field_err(["body", "name"], "name_taken", f"字典类型名称「{clean_name}」已存在")],
            )

        old_name = dtype.name
        old_desc = dtype.description
        old_sort = int(dtype.sort_order)
        now = read_clock(clock)

        dtype.name = clean_name
        dtype.description = clean_desc
        dtype.sort_order = payload.sort_order
        dtype.version = int(dtype.version) + 1
        dtype.updated_by_employee_id = fresh_ctx.employee_id
        dtype.updated_at = now
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            await _rollback_write_sessions(tenant_session, platform_session)
            _raise_validation(
                "字典类型名称已存在",
                [_field_err(["body", "name"], "name_taken", f"字典类型名称「{clean_name}」已存在")],
            )
            raise exc

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_TYPE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_type",
            target_id=dtype.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "code": dtype.code,
                "name_from": old_name,
                "name_to": dtype.name,
                "description_from": old_desc,
                "description_to": dtype.description,
                "sort_order_from": old_sort,
                "sort_order_to": int(dtype.sort_order),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _load_type_detail(tenant_session, dtype)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典状态变更严禁向 AI 智能体开放。
async def update_dictionary_type_status(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    type_id: UUID,
    payload: UpdateDictionaryTypeStatusRequest,
    clock: UtcClock = utc_now,
) -> DictionaryTypeDetailResponse:
    """启用或停用自定义字典类型（内置只读，版本防并发覆盖）。"""
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_TYPE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")

        _assert_not_builtin(dtype.is_builtin, entity_label="字典类型")
        _assert_version_matches(int(dtype.version), payload.version, entity_label="字典类型")

        old_status = dtype.status
        now = read_clock(clock)
        dtype.status = payload.status.value
        dtype.version = int(dtype.version) + 1
        dtype.updated_by_employee_id = fresh_ctx.employee_id
        dtype.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_TYPE_STATUS_CHANGED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_type",
            target_id=dtype.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "code": dtype.code,
                "from_status": old_status,
                "to_status": dtype.status,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _load_type_detail(tenant_session, dtype)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典删除严禁向 AI 智能体开放。
async def delete_dictionary_type(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    type_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除自定义空字典类型；内置只读，存在任意字典项时返回 OBJECT_IN_USE。"""
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_TYPE_DELETE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")

        _assert_not_builtin(dtype.is_builtin, entity_label="字典类型")

        item_count = int(
            (
                await tenant_session.execute(
                    select(func.count()).select_from(DictionaryItem).where(DictionaryItem.type_id == dtype.id)
                )
            ).scalar_one()
        )
        if item_count > 0:
            raise AppError(
                ErrorCode.OBJECT_IN_USE,
                f"该字典类型下仍有 {item_count} 个字典项，请先清空后再删除",
                detail={"references": {"items": item_count}},
            )

        code_val = dtype.code
        name_val = dtype.name
        await tenant_session.execute(delete(DictionaryType).where(DictionaryType.id == dtype.id))
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_TYPE_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_type",
            target_id=type_id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "code": code_val,
                "name": name_val,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典项写入严禁向 AI 智能体开放。
async def create_dictionary_item(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    type_id: UUID,
    payload: CreateDictionaryItemRequest,
    clock: UtcClock = utc_now,
) -> DictionaryItemResponse:
    """向自定义字典类型新增字典项（校验 type_version、500 项上限及值/显示名称唯一，递增类型版本）。"""
    if "\x00" in payload.value:
        _raise_validation(
            "字典项值不能包含非法空字符",
            [_field_err(["body", "value"], "invalid_characters", "字典项值不能包含非法空字符")],
        )
    clean_value = payload.value.strip()
    if not _ITEM_VALUE_RE.fullmatch(clean_value):
        _raise_validation(
            "字典项值格式无效",
            [
                _field_err(
                    ["body", "value"],
                    "invalid_format",
                    "字典项值须以字母或数字开头，长度 1–64 位，仅允许字母、数字及 _ . -",
                )
            ],
        )
    clean_label = _normalize_required_name(payload.label, field_name="label", label="字典项显示名称")
    clean_remark = _normalize_optional_text(payload.remark, field_name="remark")

    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_ITEM_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")

        _assert_not_builtin(dtype.is_builtin, entity_label="字典类型")
        _assert_version_matches(int(dtype.version), payload.type_version, entity_label="字典类型")

        existing_items = list(
            (
                await tenant_session.execute(
                    select(DictionaryItem.value, DictionaryItem.label, DictionaryItem.sort_order).where(
                        DictionaryItem.type_id == dtype.id
                    )
                )
            ).all()
        )
        if len(existing_items) >= MAX_DICTIONARY_ITEMS_PER_TYPE:
            _raise_validation(
                f"单个字典类型最多只能包含 {MAX_DICTIONARY_ITEMS_PER_TYPE} 个字典项",
                [
                    _field_err(
                        ["body"],
                        "item_limit_exceeded",
                        f"单个字典类型最多只能包含 {MAX_DICTIONARY_ITEMS_PER_TYPE} 个字典项",
                    )
                ],
            )

        conflict_fields: list[dict[str, JsonValue]] = []
        if any(row[0] == clean_value for row in existing_items):
            conflict_fields.append(_field_err(["body", "value"], "value_taken", f"字典项值「{clean_value}」已存在"))
        if any(row[1] == clean_label for row in existing_items):
            conflict_fields.append(
                _field_err(["body", "label"], "label_taken", f"字典项显示名称「{clean_label}」已存在")
            )
        if conflict_fields:
            _raise_validation("字典项值或显示名称已存在", conflict_fields)

        next_sort = max((int(row[2]) for row in existing_items), default=0) + 1
        now = read_clock(clock)
        item = DictionaryItem(
            type_id=dtype.id,
            value=clean_value,
            label=clean_label,
            color=payload.color.value,
            status=payload.status.value,
            remark=clean_remark,
            is_builtin=False,
            sort_order=next_sort,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            updated_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(item)
        dtype.version = int(dtype.version) + 1
        dtype.updated_by_employee_id = fresh_ctx.employee_id
        dtype.updated_at = now

        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            await _rollback_write_sessions(tenant_session, platform_session)
            err_msg = str(exc.orig or exc).lower()
            if "value" in err_msg:
                _raise_validation(
                    "字典项值已存在",
                    [_field_err(["body", "value"], "value_taken", f"字典项值「{clean_value}」已存在")],
                )
            _raise_validation(
                "字典项显示名称已存在",
                [_field_err(["body", "label"], "label_taken", f"字典项显示名称「{clean_label}」已存在")],
            )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_ITEM_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_item",
            target_id=item.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "type_code": dtype.code,
                "value": item.value,
                "label": item.label,
                "color": item.color,
                "status": item.status,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return _to_item_response(item)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典项编辑严禁向 AI 智能体开放。
async def update_dictionary_item(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    item_id: UUID,
    payload: UpdateDictionaryItemRequest,
    clock: UtcClock = utc_now,
) -> DictionaryItemResponse:
    """更新自定义字典项的显示名称、颜色、备注与状态（值不可修改，内置只读，版本防并发覆盖）。"""
    clean_label = _normalize_required_name(payload.label, field_name="label", label="字典项显示名称")
    clean_remark = _normalize_optional_text(payload.remark, field_name="remark")

    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_ITEM_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        # 按固定锁序：先查所属类型 ID，再锁 DictionaryType (FOR KEY SHARE) -> DictionaryItem (FOR UPDATE)
        type_id = (
            await tenant_session.execute(select(DictionaryItem.type_id).where(DictionaryItem.id == item_id))
        ).scalar_one_or_none()
        if type_id is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典项不存在")

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        item = (
            await tenant_session.execute(
                select(DictionaryItem)
                .where(DictionaryItem.id == item_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None or item is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典项不存在")

        _assert_not_builtin(dtype.is_builtin or item.is_builtin, entity_label="字典项")
        _assert_version_matches(int(item.version), payload.version, entity_label="字典项")

        label_conflict = (
            await tenant_session.execute(
                select(DictionaryItem.id).where(
                    DictionaryItem.type_id == dtype.id,
                    DictionaryItem.label == clean_label,
                    DictionaryItem.id != item.id,
                )
            )
        ).scalar_one_or_none()
        if label_conflict is not None:
            _raise_validation(
                "字典项显示名称已存在",
                [_field_err(["body", "label"], "label_taken", f"字典项显示名称「{clean_label}」已存在")],
            )

        old_label = item.label
        old_color = item.color
        old_status = item.status
        now = read_clock(clock)

        item.label = clean_label
        item.color = payload.color.value
        item.remark = clean_remark
        item.status = payload.status.value
        item.version = int(item.version) + 1
        item.updated_by_employee_id = fresh_ctx.employee_id
        item.updated_at = now
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            await _rollback_write_sessions(tenant_session, platform_session)
            _raise_validation(
                "字典项显示名称已存在",
                [_field_err(["body", "label"], "label_taken", f"字典项显示名称「{clean_label}」已存在")],
            )
            raise exc

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_ITEM_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_item",
            target_id=item.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "type_code": dtype.code,
                "value": item.value,
                "label_from": old_label,
                "label_to": item.label,
                "color_from": old_color,
                "color_to": item.color,
                "status_from": old_status,
                "status_to": item.status,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return _to_item_response(item)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典项删除严禁向 AI 智能体开放。
# v1 尚无业务表引用字典项，直接物理删除；首个引用字典项的业务切片须同 PR 补齐引用检查。
async def delete_dictionary_item(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    item_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除自定义字典项并递增所属字典类型版本号（内置只读）。"""
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_ITEM_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        type_id = (
            await tenant_session.execute(select(DictionaryItem.type_id).where(DictionaryItem.id == item_id))
        ).scalar_one_or_none()
        if type_id is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典项不存在")

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        item = (
            await tenant_session.execute(
                select(DictionaryItem)
                .where(DictionaryItem.id == item_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None or item is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典项不存在")

        _assert_not_builtin(dtype.is_builtin or item.is_builtin, entity_label="字典项")

        value_val = item.value
        label_val = item.label
        now = read_clock(clock)
        await tenant_session.execute(delete(DictionaryItem).where(DictionaryItem.id == item.id))
        dtype.version = int(dtype.version) + 1
        dtype.updated_by_employee_id = fresh_ctx.employee_id
        dtype.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_ITEM_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_item",
            target_id=item_id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "type_code": dtype.code,
                "value": value_val,
                "label": label_val,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 签定为禁止 AI 调用：数据字典项拖拽排序严禁向 AI 智能体开放。
async def reorder_dictionary_items(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    type_id: UUID,
    payload: ReorderDictionaryItemsRequest,
    clock: UtcClock = utc_now,
) -> DictionaryTypeDetailResponse:
    """整体重排指定字典类型下全部字典项的顺序（校验 type_version 与精确集合匹配，递增类型版本）。"""
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=DICTIONARY_ITEM_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard.ctx

        dtype = (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.id == type_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if dtype is None:
            raise AppError(ErrorCode.NOT_FOUND, "指定的字典类型不存在")

        _assert_not_builtin(dtype.is_builtin, entity_label="字典类型")
        _assert_version_matches(int(dtype.version), payload.type_version, entity_label="字典类型")

        existing_items = list(
            (
                await tenant_session.execute(
                    select(DictionaryItem)
                    .where(DictionaryItem.type_id == dtype.id)
                    .order_by(DictionaryItem.sort_order.asc(), DictionaryItem.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        before_ids = [item.id for item in existing_items]
        requested_ids = list(payload.item_ids)
        if (
            len(requested_ids) != len(before_ids)
            or len(set(requested_ids)) != len(requested_ids)
            or set(requested_ids) != set(before_ids)
        ):
            _raise_validation(
                "排序字典项列表必须与该类型当前全部字典项完全一致",
                [
                    _field_err(
                        ["body", "item_ids"],
                        "item_set_mismatch",
                        "排序字典项列表必须与该类型当前全部字典项完全一致（不得遗漏、重复或包含其他类型项）",
                    )
                ],
            )

        item_by_id = {item.id: item for item in existing_items}
        now = read_clock(clock)
        for new_order, item_id in enumerate(requested_ids, start=1):
            row = item_by_id[item_id]
            row.sort_order = new_order
            row.updated_by_employee_id = fresh_ctx.employee_id
            row.updated_at = now

        dtype.version = int(dtype.version) + 1
        dtype.updated_by_employee_id = fresh_ctx.employee_id
        dtype.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DICTIONARY_ITEM_REORDERED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="dictionary_type",
            target_id=dtype.id,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            detail={
                "type_code": dtype.code,
                "before_ids": json.dumps([str(i) for i in before_ids], separators=(",", ":")),
                "after_ids": json.dumps([str(i) for i in requested_ids], separators=(",", ":")),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _load_type_detail(tenant_session, dtype)
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


__all__ = [
    "BUILTIN_DICTIONARIES",
    "MAX_DICTIONARY_ITEMS_PER_TYPE",
    "BuiltinDictionaryItemSpec",
    "BuiltinDictionarySyncResult",
    "BuiltinDictionaryTypeSpec",
    "EnabledDictionaryItem",
    "create_dictionary_item",
    "create_dictionary_type",
    "delete_dictionary_item",
    "delete_dictionary_type",
    "get_dictionary_type",
    "get_enabled_items",
    "list_dictionary_types",
    "reorder_dictionary_items",
    "sync_builtin_dictionaries",
    "update_dictionary_item",
    "update_dictionary_type",
    "update_dictionary_type_status",
]
