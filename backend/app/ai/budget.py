"""租户内项目级与单用户月度 CNY 金额预算原子预留/结算/释放与主动站内通知预警（BL-032D / Q54）。

不注册为 AI 工具：金额预算硬顶、预留账本与超额预警属于网关风控底座，严禁开放给 AI 智能体调用。

核心不变量：
1. 原子预留防超支：高并发下通过单条条件 UPDATE 保证 `used_cost_cny + reserved_cost_cny + est <= cap`，
   用户预算与项目预算在同一租户事务内同时校验，任一超限即整事务回滚、零悬挂预留；
2. 无预算硬顶时仍持续累计月度 `used_cost_cny`，确保管理员月中开启或收紧预算后立即按真实已用金额生效；
3. 单向前进结算（`reserved -> settled / released`）且幂等；取消或失败释放预留时保留实际已消耗费用；
4. 达到预警阈值（默认 80%，可配置 50–99%）时，通过条件更新 `warned_at` + 统一 `notify()` 去重键保证
   同月同预算上限仅推送一次主动站内通知；管理员调高预算后自动重置当月 `warned_at` 以便新阈值再次预警。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Final, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.quota import SCENE_MAX_OUTPUT_TOKENS, STALE_RESERVATION_MINUTES, shanghai_month_start
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.db.tenant.ai import AiBudgetMonth, AiBudgetReservation, AiTenantBudgetSetting
from app.db.tenant.analysis import AnalysisProject, AnalysisProjectMember
from app.db.tenant.employees import Employee, EmployeeType
from app.notifications.notify import EmployeeRecipient, notify
from app.notifications.templates import TemplateCode

DEFAULT_BUDGET_WARN_PERCENT: Final[int] = 80
MIN_BUDGET_WARN_PERCENT: Final[int] = 50
MAX_BUDGET_WARN_PERCENT: Final[int] = 99
_ONE_MILLION: Final[Decimal] = Decimal("1000000")
_COST_QUANT: Final[Decimal] = Decimal("0.000001")
_MONEY_DISPLAY_QUANT: Final[Decimal] = Decimal("0.01")
_HUNDRED: Final[Decimal] = Decimal("100")

BudgetScopeType = Literal["project", "user"]


@dataclass(frozen=True, slots=True)
class TenantBudgetSettingSnapshot:
    """租户单用户月度 CNY 预算与预警阈值配置快照。"""

    user_monthly_budget_cny: Decimal | None
    budget_warn_percent: int
    version: int
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class BudgetReservationHandle:
    """单条金额预算预留句柄（无论是否设限均按请求分配唯一编号，供网关幂等结算、释放或接收超时后迟到结算）。"""

    reservation_id: UUID
    scope_type: BudgetScopeType
    scope_id: UUID
    month: date
    limit_cny: Decimal | None
    warn_percent: int
    project_name: str | None = None


def _fmt_cny_display(amount: Decimal) -> str:
    return str(max(Decimal("0"), amount).quantize(_MONEY_DISPLAY_QUANT, rounding=ROUND_HALF_UP))


def estimate_request_cost_cny(
    *,
    scene: AiScene,
    estimated_total_tokens: int,
    primary_input_price_per_million: Decimal,
    primary_output_price_per_million: Decimal,
    backup_input_price_per_million: Decimal | None = None,
    backup_output_price_per_million: Decimal | None = None,
) -> Decimal:
    """按场景输出上限与输入估算 Token 保守估算单次调用费用（取主备较高单价并向上取整，防切备或舍入绕过预算）。

    估算与结算口径边界（沿用 ADR 0010 令牌估算体系）：
    - 预留阶段以 `ceil(过滤字符数 / 2) + SCENE_MAX_OUTPUT_TOKENS[scene]` 与主备较高单价按 `ROUND_CEILING` 保守预留；
    - 响应返回后以供应商实际返回的 `input_tokens`/`output_tokens` 按精确单价（`ROUND_HALF_UP`）结算释放预留；
    - 若单次在途调用的真实 Token 超过预留估算，本次真实费用全额入账，
      且后续请求因 `used_cost_cny < cap` 不满足立即硬拦截。
    """
    max_out = min(max(0, int(estimated_total_tokens)), SCENE_MAX_OUTPUT_TOKENS[scene])
    est_in = max(0, int(estimated_total_tokens) - max_out)
    in_price = (
        max(primary_input_price_per_million, backup_input_price_per_million)
        if backup_input_price_per_million is not None
        else primary_input_price_per_million
    )
    out_price = (
        max(primary_output_price_per_million, backup_output_price_per_million)
        if backup_output_price_per_million is not None
        else primary_output_price_per_million
    )
    raw = (
        Decimal(est_in) * max(Decimal("0"), in_price) + Decimal(max_out) * max(Decimal("0"), out_price)
    ) / _ONE_MILLION
    return max(Decimal("0"), raw).quantize(_COST_QUANT, rounding=ROUND_CEILING)


async def get_tenant_budget_setting(tenant_session: AsyncSession) -> TenantBudgetSettingSnapshot:
    """读取租户单用户月度 CNY 预算配置；未配置时返回无上限与默认 80% 预警阈值。"""
    row = await tenant_session.get(AiTenantBudgetSetting, "default")
    if row is None:
        return TenantBudgetSettingSnapshot(
            user_monthly_budget_cny=None,
            budget_warn_percent=DEFAULT_BUDGET_WARN_PERCENT,
            version=0,
            updated_at=None,
        )
    return TenantBudgetSettingSnapshot(
        user_monthly_budget_cny=row.user_monthly_budget_cny,
        budget_warn_percent=int(row.budget_warn_percent),
        version=int(row.version),
        updated_at=row.updated_at,
    )


async def upsert_tenant_budget_setting(
    tenant_session: AsyncSession,
    *,
    user_monthly_budget_cny: Decimal | None,
    budget_warn_percent: int,
    expected_version: int,
    updated_by_employee_id: UUID | None,
    now: datetime,
) -> TenantBudgetSettingSnapshot:
    """并发安全更新租户单用户月度 CNY 预算配置（首写竞争仅一成一 409）；调高上限时重置当月预警锁。"""
    if user_monthly_budget_cny is not None and user_monthly_budget_cny <= Decimal("0"):
        raise AppError(ErrorCode.VALIDATION_FAILED, "单用户月度 AI 预算上限必须大于 0 元（留空表示不限）")
    if not (MIN_BUDGET_WARN_PERCENT <= budget_warn_percent <= MAX_BUDGET_WARN_PERCENT):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"预算预警阈值必须在 {MIN_BUDGET_WARN_PERCENT}%–{MAX_BUDGET_WARN_PERCENT}% 之间",
        )

    normalized_cap = (
        user_monthly_budget_cny.quantize(_MONEY_DISPLAY_QUANT, rounding=ROUND_HALF_UP)
        if user_monthly_budget_cny is not None
        else None
    )

    if expected_version == 0:
        inserted = (
            await tenant_session.execute(
                pg_insert(AiTenantBudgetSetting)
                .values(
                    singleton_key="default",
                    user_monthly_budget_cny=normalized_cap,
                    budget_warn_percent=budget_warn_percent,
                    version=1,
                    updated_by_employee_id=updated_by_employee_id,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["singleton_key"])
                .returning(AiTenantBudgetSetting.version, AiTenantBudgetSetting.updated_at)
            )
        ).one_or_none()
        if inserted is None:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "租户 AI 预算配置已被他人更新，请刷新后重试")
        return TenantBudgetSettingSnapshot(
            user_monthly_budget_cny=normalized_cap,
            budget_warn_percent=budget_warn_percent,
            version=int(inserted.version),
            updated_at=inserted.updated_at,
        )

    row = (
        await tenant_session.execute(
            select(AiTenantBudgetSetting).where(AiTenantBudgetSetting.singleton_key == "default").with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or int(row.version) != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "租户 AI 预算配置版本已变更，请刷新后重试")

    old_cap = row.user_monthly_budget_cny
    old_warn = int(row.budget_warn_percent)
    row.user_monthly_budget_cny = normalized_cap
    row.budget_warn_percent = budget_warn_percent
    row.version = int(row.version) + 1
    row.updated_by_employee_id = updated_by_employee_id
    row.updated_at = now
    await tenant_session.flush()
    await tenant_session.refresh(row)

    # 若上限调高或预警阈值调高，重置当月单用户 warned_at，使新阈值可达时可再次触发预警。
    should_reset_warn = (
        old_cap is not None and (normalized_cap is None or normalized_cap > old_cap)
    ) or budget_warn_percent > old_warn
    if should_reset_warn:
        month_start = shanghai_month_start(now)
        await tenant_session.execute(
            update(AiBudgetMonth)
            .where(
                AiBudgetMonth.scope_type == "user",
                AiBudgetMonth.month == month_start,
                AiBudgetMonth.warned_at.is_not(None),
            )
            .values(warned_at=None, updated_at=now)
        )

    return TenantBudgetSettingSnapshot(
        user_monthly_budget_cny=row.user_monthly_budget_cny,
        budget_warn_percent=int(row.budget_warn_percent),
        version=int(row.version),
        updated_at=row.updated_at,
    )


async def reset_project_budget_warning_if_raised(
    tenant_session: AsyncSession,
    *,
    project_id: UUID,
    old_cap: Decimal | None,
    new_cap: Decimal | None,
    now: datetime,
) -> None:
    """项目月度预算调高或取消上限时，重置当月项目预警标记。"""
    if old_cap is not None and (new_cap is None or new_cap > old_cap):
        month_start = shanghai_month_start(now)
        await tenant_session.execute(
            update(AiBudgetMonth)
            .where(
                AiBudgetMonth.scope_type == "project",
                AiBudgetMonth.scope_id == project_id,
                AiBudgetMonth.month == month_start,
                AiBudgetMonth.warned_at.is_not(None),
            )
            .values(warned_at=None, updated_at=now)
        )


async def _ensure_budget_month_row(
    tenant_session: AsyncSession,
    *,
    scope_type: BudgetScopeType,
    scope_id: UUID,
    month_start: date,
    now: datetime,
) -> None:
    await tenant_session.execute(
        pg_insert(AiBudgetMonth)
        .values(
            scope_type=scope_type,
            scope_id=scope_id,
            month=month_start,
            reserved_cost_cny=Decimal("0"),
            used_cost_cny=Decimal("0"),
            warned_at=None,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["scope_type", "scope_id", "month"])
    )


async def reserve_cny_budgets(
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
    employee_id: UUID,
    run_id: UUID,
    project_ids: Sequence[UUID] = (),
    estimated_cost_cny: Decimal,
    now: datetime | None = None,
) -> tuple[BudgetReservationHandle, ...]:
    """在同一租户事务内按固定锁序 `(scope_type, scope_id, month)` 为用户及全部关联项目统一建立带唯一 ID 的预留。

    - 已设正数上限的范围：执行原子条件 UPDATE（`used_cost_cny < cap` 且 `used + reserved + est <= cap`），
      任一超额即整事务回滚；
    - 未设上限的范围：跳过上限校验并以 `estimated_cost_cny = 0` 建立预留流水，确保结算阶段按唯一预留 ID 严格幂等入账、
      锁定调用起始自然月（无跨月错账）且不因重放双计。
    """
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    month_start = shanghai_month_start(effective_now)
    est = max(Decimal("0"), estimated_cost_cny).quantize(_COST_QUANT, rounding=ROUND_CEILING)

    setting = await get_tenant_budget_setting(tenant_session)
    warn_percent = setting.budget_warn_percent

    targets: list[tuple[BudgetScopeType, UUID, Decimal | None, str | None]] = []
    unique_project_ids = sorted(set(project_ids))
    if unique_project_ids:
        proj_rows = (
            await tenant_session.execute(
                select(AnalysisProject.id, AnalysisProject.name, AnalysisProject.monthly_budget_cny)
                .where(AnalysisProject.id.in_(unique_project_ids))
                .order_by(AnalysisProject.id.asc())
            )
        ).all()
        for pid, pname, pcap in proj_rows:
            cap_val = pcap if (pcap is not None and pcap > Decimal("0")) else None
            targets.append(("project", pid, cap_val, str(pname)))

    user_cap = (
        setting.user_monthly_budget_cny
        if (setting.user_monthly_budget_cny is not None and setting.user_monthly_budget_cny > Decimal("0"))
        else None
    )
    targets.append(("user", employee_id, user_cap, None))

    # 全模块统一固定锁序：(scope_type, scope_id) 升序（"project" < "user"），消除预留/结算/僵死回收间锁序反转。
    targets.sort(key=lambda item: (item[0], item[1]))

    handles: list[BudgetReservationHandle] = []
    for scope_type, scope_id, cap, proj_name in targets:
        await _ensure_budget_month_row(
            tenant_session,
            scope_type=scope_type,
            scope_id=scope_id,
            month_start=month_start,
            now=effective_now,
        )
        scope_est = est if cap is not None else Decimal("0")
        if cap is not None:
            # 严格守卫：已用金额必须严格小于预算上限（即使本次估算为 0 也禁止在已耗尽后继续发请求），
            # 且已用 + 预留 + 本次保守估算不得超过预算上限。
            cap_condition = (
                sa.and_(
                    AiBudgetMonth.used_cost_cny < cap,
                    (AiBudgetMonth.used_cost_cny + AiBudgetMonth.reserved_cost_cny) < cap,
                )
                if scope_est == Decimal("0")
                else sa.and_(
                    AiBudgetMonth.used_cost_cny < cap,
                    (AiBudgetMonth.used_cost_cny + AiBudgetMonth.reserved_cost_cny + scope_est) <= cap,
                )
            )
            updated = (
                await tenant_session.execute(
                    update(AiBudgetMonth)
                    .where(
                        AiBudgetMonth.scope_type == scope_type,
                        AiBudgetMonth.scope_id == scope_id,
                        AiBudgetMonth.month == month_start,
                        cap_condition,
                    )
                    .values(
                        reserved_cost_cny=AiBudgetMonth.reserved_cost_cny + scope_est,
                        updated_at=effective_now,
                    )
                    .returning(AiBudgetMonth.used_cost_cny, AiBudgetMonth.reserved_cost_cny)
                )
            ).one_or_none()

            if updated is None:
                cur_used = (
                    await tenant_session.scalar(
                        select(AiBudgetMonth.used_cost_cny).where(
                            AiBudgetMonth.scope_type == scope_type,
                            AiBudgetMonth.scope_id == scope_id,
                            AiBudgetMonth.month == month_start,
                        )
                    )
                ) or Decimal("0")
                if scope_type == "project":
                    proj_label = proj_name or "当前项目"
                    raise AppError(
                        ErrorCode.PLAN_LIMIT_EXCEEDED,
                        f"分析项目「{proj_label}」本月 AI 金额预算已达上限"
                        f"（¥{_fmt_cny_display(cap)}），已拦截本次模型调用",
                        detail={
                            "quota": "ai_project_monthly_budget_cny",
                            "project_id": str(scope_id),
                            "limit_cny": str(cap),
                            "used_cny": str(cur_used),
                        },
                    )
                raise AppError(
                    ErrorCode.PLAN_LIMIT_EXCEEDED,
                    f"您本月的个人 AI 金额预算已达上限（¥{_fmt_cny_display(cap)}），已拦截本次模型调用",
                    detail={
                        "quota": "ai_user_monthly_budget_cny",
                        "limit_cny": str(cap),
                        "used_cny": str(cur_used),
                    },
                )

        res_id = uuid4()
        tenant_session.add(
            AiBudgetReservation(
                id=res_id,
                scope_type=scope_type,
                scope_id=scope_id,
                month=month_start,
                account_id=account_id,
                employee_id=employee_id,
                run_id=run_id,
                estimated_cost_cny=scope_est,
                actual_cost_cny=None,
                status="reserved",
                created_at=effective_now,
                finished_at=None,
            )
        )
        handles.append(
            BudgetReservationHandle(
                reservation_id=res_id,
                scope_type=scope_type,
                scope_id=scope_id,
                month=month_start,
                limit_cny=cap,
                warn_percent=warn_percent,
                project_name=proj_name,
            )
        )

    await tenant_session.flush()
    return tuple(handles)


async def _resolve_project_budget_recipients(
    tenant_session: AsyncSession,
    *,
    project_id: UUID,
    fallback_recipient: EmployeeRecipient,
) -> list[EmployeeRecipient]:
    proj_owner_id = await tenant_session.scalar(
        select(AnalysisProject.owner_employee_id).where(AnalysisProject.id == project_id)
    )
    owner_member_ids = list(
        (
            await tenant_session.scalars(
                select(AnalysisProjectMember.grantee_id).where(
                    AnalysisProjectMember.project_id == project_id,
                    AnalysisProjectMember.grantee_type == "employee",
                    AnalysisProjectMember.role == "owner",
                )
            )
        ).all()
    )
    candidate_ids = list(dict.fromkeys([*([] if proj_owner_id is None else [proj_owner_id]), *owner_member_ids]))
    if not candidate_ids:
        return [fallback_recipient]
    emp_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.account_id).where(
                Employee.id.in_(candidate_ids),
                Employee.account_id.is_not(None),
                Employee.employee_type == EmployeeType.MEMBER,
            )
        )
    ).all()
    recipients = [
        EmployeeRecipient(employee_id=emp_id, account_id=acct_id) for emp_id, acct_id in emp_rows if acct_id is not None
    ]
    return recipients or [fallback_recipient]


async def _maybe_send_budget_warning(
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None,
    tenant_id: UUID,
    scope_type: BudgetScopeType,
    scope_id: UUID,
    month_start: date,
    new_used_cost: Decimal,
    limit_cny: Decimal,
    warn_percent: int,
    project_name: str | None,
    caller_recipient: EmployeeRecipient,
    now: datetime,
) -> bool:
    if limit_cny <= Decimal("0"):
        return False
    threshold = (limit_cny * Decimal(warn_percent) / _HUNDRED).quantize(_COST_QUANT, rounding=ROUND_HALF_UP)
    if new_used_cost < threshold:
        return False

    claimed = (
        await tenant_session.execute(
            update(AiBudgetMonth)
            .where(
                AiBudgetMonth.scope_type == scope_type,
                AiBudgetMonth.scope_id == scope_id,
                AiBudgetMonth.month == month_start,
                AiBudgetMonth.warned_at.is_(None),
            )
            .values(warned_at=now, updated_at=now)
            .returning(AiBudgetMonth.used_cost_cny)
        )
    ).scalar_one_or_none()
    if claimed is None:
        return False

    month_label = month_start.strftime("%Y-%m")
    cap_str = _fmt_cny_display(limit_cny)
    used_str = _fmt_cny_display(new_used_cost)
    dedupe_key = f"ai_budget_warn:{scope_type}:{scope_id}:{month_label}:{cap_str}:{warn_percent}"

    if scope_type == "user":
        await notify(
            tenant_session,
            recipients=[caller_recipient],
            template=TemplateCode.AI_USER_BUDGET_WARNING,
            variables={
                "month": month_label,
                "used_cny": used_str,
                "budget_cny": cap_str,
                "warn_percent": warn_percent,
            },
            dedupe_key=dedupe_key,
            tenant_id=tenant_id,
            platform_session=platform_session,
            now=now,
        )
    else:
        recipients = await _resolve_project_budget_recipients(
            tenant_session,
            project_id=scope_id,
            fallback_recipient=caller_recipient,
        )
        await notify(
            tenant_session,
            recipients=recipients,
            template=TemplateCode.AI_PROJECT_BUDGET_WARNING,
            variables={
                "project_name": (project_name or "分析项目")[:100],
                "month": month_label,
                "used_cny": used_str,
                "budget_cny": cap_str,
                "warn_percent": warn_percent,
            },
            dedupe_key=dedupe_key,
            tenant_id=tenant_id,
            platform_session=platform_session,
            now=now,
        )
    return True


async def finalize_cny_budgets(
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None,
    tenant_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    reservation_handles: Sequence[BudgetReservationHandle],
    actual_cost_cny: Decimal,
    settle: bool,
    now: datetime | None = None,
) -> None:
    """按唯一预留编号严格幂等转移状态并入账（支持超时回收后迟到结算），固定锁序防死锁，无跨月错账。

    状态机：
    - `reserved -> settled / released`：扣减 `reserved_cost_cny` 并累加 `used_cost_cny += actual_cost`；
    - `expired -> settled / released`（超时回收后迟到结算）：不再重复扣减 `reserved_cost_cny`，
      仅累加 `used_cost_cny += actual_cost`；
    - `settled / released`（终态重放）：条件 UPDATE 命中 0 行，严格幂等、绝不重复扣减或重复加钱。
    """
    if not reservation_handles:
        return
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    safe_cost = max(Decimal("0"), actual_cost_cny).quantize(_COST_QUANT, rounding=ROUND_HALF_UP)
    target_status = "settled" if settle else "released"
    caller_recipient = EmployeeRecipient(employee_id=employee_id, account_id=account_id)

    # 按统一锁序 (scope_type, scope_id, month, reservation_id) 处理，杜绝与预留/僵死回收间锁序反转。
    ordered_handles = sorted(
        reservation_handles,
        key=lambda h: (h.scope_type, h.scope_id, h.month, h.reservation_id),
    )

    # 预先读取当前生效的租户单用户与项目预算上限（若调用期间管理员调整或启停上限，预警以最新上限为准）。
    live_setting = await get_tenant_budget_setting(tenant_session)
    proj_ids = sorted({h.scope_id for h in ordered_handles if h.scope_type == "project"})
    live_projects: dict[UUID, tuple[str, Decimal | None]] = {}
    if proj_ids:
        p_rows = (
            await tenant_session.execute(
                select(AnalysisProject.id, AnalysisProject.name, AnalysisProject.monthly_budget_cny).where(
                    AnalysisProject.id.in_(proj_ids)
                )
            )
        ).all()
        live_projects = {pid: (str(pname), pcap) for pid, pname, pcap in p_rows}

    for handle in ordered_handles:
        # 1) 常规路径：reserved -> settled / released（释放本次预留并计入真实费用）
        res_row = (
            await tenant_session.execute(
                update(AiBudgetReservation)
                .where(
                    AiBudgetReservation.id == handle.reservation_id,
                    AiBudgetReservation.status == "reserved",
                )
                .values(
                    status=target_status,
                    actual_cost_cny=safe_cost,
                    finished_at=effective_now,
                )
                .returning(
                    AiBudgetReservation.scope_type,
                    AiBudgetReservation.scope_id,
                    AiBudgetReservation.month,
                    AiBudgetReservation.estimated_cost_cny,
                )
            )
        ).one_or_none()
        release_reserved_est: Decimal
        if res_row is not None:
            st_raw, sid, m_start, est = res_row
            release_reserved_est = est
        else:
            # 2) 迟到结算路径：若预留此前因超时被僵死巡检标为 expired（预留额已退回），
            #    则仅单次从 expired 推进到终态并补记真实费用，绝不二次扣减 reserved_cost_cny。
            late_row = (
                await tenant_session.execute(
                    update(AiBudgetReservation)
                    .where(
                        AiBudgetReservation.id == handle.reservation_id,
                        AiBudgetReservation.status == "expired",
                    )
                    .values(
                        status=target_status,
                        actual_cost_cny=safe_cost,
                        finished_at=effective_now,
                    )
                    .returning(
                        AiBudgetReservation.scope_type,
                        AiBudgetReservation.scope_id,
                        AiBudgetReservation.month,
                    )
                )
            ).one_or_none()
            if late_row is None:
                # 终态（settled / released）重放：直接跳过，严格幂等。
                continue
            st_raw, sid, m_start = late_row
            release_reserved_est = Decimal("0")

        st: BudgetScopeType = "project" if st_raw == "project" else "user"
        await _ensure_budget_month_row(
            tenant_session,
            scope_type=st,
            scope_id=sid,
            month_start=m_start,
            now=effective_now,
        )
        new_used = (
            await tenant_session.execute(
                update(AiBudgetMonth)
                .where(
                    AiBudgetMonth.scope_type == st,
                    AiBudgetMonth.scope_id == sid,
                    AiBudgetMonth.month == m_start,
                )
                .values(
                    reserved_cost_cny=func.greatest(
                        Decimal("0"), AiBudgetMonth.reserved_cost_cny - release_reserved_est
                    ),
                    used_cost_cny=AiBudgetMonth.used_cost_cny + safe_cost,
                    updated_at=effective_now,
                )
                .returning(AiBudgetMonth.used_cost_cny)
            )
        ).scalar_one_or_none()

        if new_used is None or safe_cost <= Decimal("0"):
            continue

        if st == "user":
            if live_setting.user_monthly_budget_cny is not None and live_setting.user_monthly_budget_cny > Decimal("0"):
                await _maybe_send_budget_warning(
                    tenant_session,
                    platform_session=platform_session,
                    tenant_id=tenant_id,
                    scope_type="user",
                    scope_id=sid,
                    month_start=m_start,
                    new_used_cost=new_used,
                    limit_cny=live_setting.user_monthly_budget_cny,
                    warn_percent=live_setting.budget_warn_percent,
                    project_name=None,
                    caller_recipient=caller_recipient,
                    now=effective_now,
                )
        else:
            pinfo = live_projects.get(sid)
            if pinfo is not None and pinfo[1] is not None and pinfo[1] > Decimal("0"):
                await _maybe_send_budget_warning(
                    tenant_session,
                    platform_session=platform_session,
                    tenant_id=tenant_id,
                    scope_type="project",
                    scope_id=sid,
                    month_start=m_start,
                    new_used_cost=new_used,
                    limit_cny=pinfo[1],
                    warn_percent=live_setting.budget_warn_percent,
                    project_name=pinfo[0],
                    caller_recipient=caller_recipient,
                    now=effective_now,
                )

    await tenant_session.flush()


async def release_stale_cny_budget_reservations(
    tenant_session: AsyncSession,
    *,
    now: datetime | None = None,
    stale_minutes: int = STALE_RESERVATION_MINUTES,
) -> int:
    """回收创建超过 stale_minutes 仍处于 reserved 的孤立月度 CNY 预算预留（标记为 expired，
    允许迟到真实费用后续补记）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    cutoff = effective_now - timedelta(minutes=stale_minutes)
    expired_rows = (
        await tenant_session.execute(
            update(AiBudgetReservation)
            .where(
                AiBudgetReservation.status == "reserved",
                AiBudgetReservation.created_at < cutoff,
            )
            .values(
                status="expired",
                actual_cost_cny=None,
                finished_at=effective_now,
            )
            .returning(
                AiBudgetReservation.scope_type,
                AiBudgetReservation.scope_id,
                AiBudgetReservation.month,
                AiBudgetReservation.estimated_cost_cny,
            )
        )
    ).all()

    refund_by_bucket: dict[tuple[str, UUID, date], Decimal] = {}
    for st, sid, m_start, est in expired_rows:
        if est > Decimal("0"):
            key = (st, sid, m_start)
            refund_by_bucket[key] = refund_by_bucket.get(key, Decimal("0")) + est

    # 与 reserve/finalize 保持同一锁序 (scope_type, scope_id, month) 升序，彻底杜绝死锁。
    for st, sid, m_start in sorted(refund_by_bucket.keys()):
        total_est = refund_by_bucket[(st, sid, m_start)]
        await tenant_session.execute(
            update(AiBudgetMonth)
            .where(
                AiBudgetMonth.scope_type == st,
                AiBudgetMonth.scope_id == sid,
                AiBudgetMonth.month == m_start,
            )
            .values(
                reserved_cost_cny=func.greatest(Decimal("0"), AiBudgetMonth.reserved_cost_cny - total_est),
                updated_at=effective_now,
            )
        )
    await tenant_session.flush()
    return len(expired_rows)


async def read_month_budget_usage_map(
    tenant_session: AsyncSession,
    *,
    scope_type: BudgetScopeType,
    scope_ids: Sequence[UUID],
    month_start: date,
) -> dict[UUID, Decimal]:
    """批量读取指定自然月内一组项目或用户的已用 CNY 费用（消除列表 N+1）。"""
    unique_ids = list(dict.fromkeys(scope_ids))
    if not unique_ids:
        return {}
    rows = (
        await tenant_session.execute(
            select(AiBudgetMonth.scope_id, AiBudgetMonth.used_cost_cny).where(
                AiBudgetMonth.scope_type == scope_type,
                AiBudgetMonth.scope_id.in_(unique_ids),
                AiBudgetMonth.month == month_start,
            )
        )
    ).all()
    return {sid: used for sid, used in rows}  # noqa: C416


__all__ = [
    "DEFAULT_BUDGET_WARN_PERCENT",
    "MAX_BUDGET_WARN_PERCENT",
    "MIN_BUDGET_WARN_PERCENT",
    "BudgetReservationHandle",
    "BudgetScopeType",
    "TenantBudgetSettingSnapshot",
    "estimate_request_cost_cny",
    "finalize_cny_budgets",
    "get_tenant_budget_setting",
    "read_month_budget_usage_map",
    "release_stale_cny_budget_reservations",
    "reserve_cny_budgets",
    "reset_project_budget_warning_if_raised",
    "upsert_tenant_budget_setting",
]
