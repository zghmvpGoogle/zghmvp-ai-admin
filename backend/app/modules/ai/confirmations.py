"""ADR 0008 一次性写入确认凭证状态机（暂停生成、逐卡决定、FOR UPDATE 批次收齐原子恢复与收尾，#121 / #123）。

模块内部文件：仅由 app.modules.ai.service 调用。
不注册为 AI 工具：确认凭证管理属于写入安全红线底座，严禁暴露给 AI 智能体。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults, ToolApproved, ToolDenied
from pydantic_ai.usage import RunUsage
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import AiRunDeps, ConsumedConfirmationInfo, serialize_run_usage
from app.ai.protocol import AiConfirmationCardField, AiConfirmationCardPayload
from app.ai.tools.registry import (
    RegisteredAiTool,
    TargetPrecheckResult,
    ToolRisk,
    canonicalize_tool_args,
    get_registered_tool,
)
from app.auth.authorization import TenantContext, has_permission_anywhere, refresh_tenant_grants
from app.auth.tenant_audit import TenantAuditAction, write_tenant_audit
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import (
    AiConfirmationDecision,
    AiConfirmationOutcome,
    AiConfirmationState,
    AiRunStatus,
    AiScene,
)
from app.db.tenant.ai import AiConfirmation, AiConversation, AiRun
from app.db.tenant.audit import TenantAuditActorType, TenantAuditOutcome
from app.modules.ai.schemas import SaveAiConfirmationDecisionRequest, SaveAiConfirmationDecisionResponse

type ToolLookupFn = Callable[[str], RegisteredAiTool | None]


def _confirmation_invalid(reason: str, message: str) -> AppError:
    return AppError(
        ErrorCode.AI_CONFIRMATION_INVALID,
        message,
        detail={"reason": reason},
    )


def _hash_raw_dict(raw: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(raw), ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _extract_tool_call_args_map(messages: Sequence[ModelMessage]) -> dict[str, dict[str, Any]]:
    """从服务端保存的模型历史中提取每个 tool_call_id 对应的原始参数字典。"""
    result: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if isinstance(msg, ModelResponse):
            for part in msg.parts:
                if isinstance(part, ToolCallPart):
                    try:
                        args_dict = part.args_as_dict()
                    except Exception:
                        args_dict = {}
                    result[part.tool_call_id] = dict(args_dict)
    return result


def build_card_payload_from_row(row: AiConfirmation) -> AiConfirmationCardPayload:
    """将数据库 AiConfirmation 行还原为标准 AiConfirmationCardPayload。"""
    raw = row.card_payload if isinstance(row.card_payload, Mapping) else {}
    raw_fields = raw.get("fields")
    fields: list[AiConfirmationCardField] = []
    if isinstance(raw_fields, list):
        fields.extend(
            AiConfirmationCardField(label=str(item["label"]), value=str(item["value"]))
            for item in raw_fields
            if isinstance(item, Mapping) and "label" in item and "value" in item
        )
    return AiConfirmationCardPayload(
        confirmation_id=row.id,
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        tool_title=str(raw.get("tool_title") or row.tool_name),
        description=str(raw.get("description") or "待确认写入操作"),
        fields=fields,
        target_display_name=str(raw.get("target_display_name") or row.target_id or ""),
        expires_at=row.expires_at,
        state=row.state,
        decision=row.decision,
        void_reason=row.void_reason,
        outcome=row.outcome,
    )


def _sync_card_payload_dict(row: AiConfirmation) -> None:
    """将行上最新 state / decision / void_reason / outcome 同步进 card_payload JSONB。"""
    if isinstance(row.card_payload, Mapping):
        updated = dict(row.card_payload)
        updated["state"] = row.state.value
        updated["decision"] = row.decision.value
        updated["void_reason"] = row.void_reason
        updated["outcome"] = row.outcome.value if row.outcome is not None else None
        row.card_payload = updated


async def create_confirmations_on_pause(
    tenant_session: AsyncSession,
    *,
    run_row: AiRun,
    deps: AiRunDeps,
    deferred: DeferredToolRequests,
    usage: RunUsage,
    elapsed_ms: int,
    ttl_seconds: int,
    now: datetime,
    tool_lookup: ToolLookupFn = get_registered_tool,
) -> list[AiConfirmationCardPayload]:
    """运行以 DeferredToolRequests 暂停时，在同一事务内生成整批一次性确认凭证（预检不通过直接作废下发）。"""
    assert deps.conversation_id is not None
    assert deps.employee_id is not None

    run_row.status = AiRunStatus.PAUSED
    run_row.usage_snapshot = serialize_run_usage(usage)
    run_row.elapsed_ms = max(0, int(elapsed_ms))
    run_row.finish_reason = "deferred_approval"

    expires_at = now + timedelta(seconds=max(1, int(ttl_seconds)))
    cards: list[AiConfirmationCardPayload] = []

    for tool_call in deferred.approvals:
        tc_id = tool_call.tool_call_id
        tool_name = tool_call.tool_name
        spec = tool_lookup(tool_name)
        try:
            raw_args = tool_call.args_as_dict()
        except Exception:
            raw_args = {}

        if (
            spec is None
            or spec.risk is not ToolRisk.CONFIRM_WRITE
            or spec.target_resolver is None
            or spec.card_builder is None
        ):
            args_hash = _hash_raw_dict(raw_args)
            conf = AiConfirmation(
                paused_run_id=run_row.id,
                conversation_id=deps.conversation_id,
                tool_call_id=tc_id,
                tool_name=tool_name,
                account_id=deps.account_id,
                employee_id=deps.employee_id,
                session_id=deps.session_id,
                session_version=deps.session_version,
                normalized_args={},
                args_hash=args_hash,
                decision=AiConfirmationDecision.REJECTED,
                decided_at=now,
                void_reason="state_invalid",
                state=AiConfirmationState.VOID,
                outcome=AiConfirmationOutcome.INVALID,
                expires_at=expires_at,
                created_at=now,
            )
            tenant_session.add(conf)
            await tenant_session.flush()
            card = AiConfirmationCardPayload(
                confirmation_id=conf.id,
                tool_call_id=tc_id,
                tool_name=tool_name,
                tool_title=tool_name,
                description="未登记的写入工具，凭证已自动作废",
                fields=[],
                target_display_name="",
                expires_at=expires_at,
                state=conf.state,
                decision=conf.decision,
                void_reason=conf.void_reason,
                outcome=conf.outcome,
            )
            conf.card_payload = card.model_dump(mode="json")
            cards.append(card)
            continue

        # 校验与规范化参数
        try:
            validated_params, normalized_dict, args_hash = canonicalize_tool_args(spec.params_model, raw_args)
        except (ValidationError, ValueError) as exc:
            args_hash = _hash_raw_dict(raw_args)
            conf = AiConfirmation(
                paused_run_id=run_row.id,
                conversation_id=deps.conversation_id,
                tool_call_id=tc_id,
                tool_name=spec.name,
                account_id=deps.account_id,
                employee_id=deps.employee_id,
                session_id=deps.session_id,
                session_version=deps.session_version,
                normalized_args={},
                args_hash=args_hash,
                decision=AiConfirmationDecision.REJECTED,
                decided_at=now,
                void_reason="state_invalid",
                state=AiConfirmationState.VOID,
                outcome=AiConfirmationOutcome.INVALID,
                expires_at=expires_at,
                created_at=now,
            )
            tenant_session.add(conf)
            await tenant_session.flush()
            card = AiConfirmationCardPayload(
                confirmation_id=conf.id,
                tool_call_id=tc_id,
                tool_name=spec.name,
                tool_title=spec.title,
                description=f"参数校验未通过：{exc}",
                fields=[],
                target_display_name="",
                expires_at=expires_at,
                state=conf.state,
                decision=conf.decision,
                void_reason=conf.void_reason,
                outcome=conf.outcome,
            )
            conf.card_payload = card.model_dump(mode="json")
            cards.append(card)
            continue

        # 目标对象预检（以当前用户身份核查存在性、对象编辑权、状态与版本）
        precheck: TargetPrecheckResult = await spec.target_resolver(deps, validated_params)
        card_desc = spec.card_builder(validated_params, precheck)

        if not precheck.ok:
            void_reason = precheck.void_reason or "state_invalid"
            outcome = (
                AiConfirmationOutcome.VERSION_CONFLICT
                if void_reason == "version_conflict"
                else AiConfirmationOutcome.INVALID
            )
            conf = AiConfirmation(
                paused_run_id=run_row.id,
                conversation_id=deps.conversation_id,
                tool_call_id=tc_id,
                tool_name=spec.name,
                account_id=deps.account_id,
                employee_id=deps.employee_id,
                session_id=deps.session_id,
                session_version=deps.session_version,
                normalized_args=normalized_dict,
                args_hash=args_hash,
                target_type=precheck.target_type,
                target_id=precheck.target_id,
                target_version=precheck.target_version,
                decision=AiConfirmationDecision.REJECTED,
                decided_at=now,
                void_reason=void_reason,
                state=AiConfirmationState.VOID,
                outcome=outcome,
                expires_at=expires_at,
                created_at=now,
            )
        else:
            conf = AiConfirmation(
                paused_run_id=run_row.id,
                conversation_id=deps.conversation_id,
                tool_call_id=tc_id,
                tool_name=spec.name,
                account_id=deps.account_id,
                employee_id=deps.employee_id,
                session_id=deps.session_id,
                session_version=deps.session_version,
                normalized_args=normalized_dict,
                args_hash=args_hash,
                target_type=precheck.target_type,
                target_id=precheck.target_id,
                target_version=precheck.target_version,
                decision=AiConfirmationDecision.PENDING,
                decided_at=None,
                void_reason=None,
                state=AiConfirmationState.OPEN,
                outcome=None,
                expires_at=expires_at,
                created_at=now,
            )

        tenant_session.add(conf)
        await tenant_session.flush()

        card_description = (
            precheck.detail_message if (not precheck.ok and precheck.detail_message) else card_desc.description
        )
        card = AiConfirmationCardPayload(
            confirmation_id=conf.id,
            tool_call_id=tc_id,
            tool_name=spec.name,
            tool_title=spec.title,
            description=card_description,
            fields=list(card_desc.fields),
            target_display_name=card_desc.target_display_name or precheck.target_display_name,
            expires_at=expires_at,
            state=conf.state,
            decision=conf.decision,
            void_reason=conf.void_reason,
            outcome=conf.outcome,
        )
        conf.card_payload = card.model_dump(mode="json")
        cards.append(card)

    await tenant_session.flush()
    return cards


async def _is_batch_complete(tenant_session: AsyncSession, paused_run_id: UUID) -> bool:
    pending_count = await tenant_session.scalar(
        select(func.count(AiConfirmation.id)).where(
            AiConfirmation.paused_run_id == paused_run_id,
            AiConfirmation.decision == AiConfirmationDecision.PENDING,
        )
    )
    return int(pending_count or 0) == 0


def _fail_consumed_confirmation(conf: AiConfirmation, reason: str) -> None:
    conf.outcome = AiConfirmationOutcome.FAILED
    if conf.void_reason is None:
        conf.void_reason = reason
    _sync_card_payload_dict(conf)


async def _terminate_paused_batch_in_tx(
    tenant_session: AsyncSession,
    *,
    run_row: AiRun | None,
    confirmations: Sequence[AiConfirmation],
    void_reason: str,
    run_status: AiRunStatus,
    finish_reason: str,
    now: datetime,
) -> None:
    """在同一写事务内将未消费确认凭证置为 VOID 并将父 PAUSED/RESUMING 运行收敛到终态。"""
    for conf in confirmations:
        if conf.state is AiConfirmationState.OPEN:
            if conf.decision is AiConfirmationDecision.PENDING:
                conf.decision = AiConfirmationDecision.REJECTED
                conf.decided_at = now
            conf.state = AiConfirmationState.VOID
            conf.void_reason = void_reason
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
        elif conf.state is AiConfirmationState.CONSUMED and conf.outcome is None:
            _fail_consumed_confirmation(conf, void_reason)
    if run_row is not None and run_row.status in (AiRunStatus.PAUSED, AiRunStatus.RESUMING):
        run_row.status = run_status
        run_row.finish_reason = finish_reason
        run_row.finished_at = now
        await tenant_session.execute(
            update(AiRun)
            .where(
                AiRun.parent_run_id == run_row.id,
                AiRun.status == AiRunStatus.RUNNING,
            )
            .values(
                status=run_status,
                finish_reason=finish_reason,
                finished_at=now,
            )
        )
    await tenant_session.flush()


async def converge_stale_paused_runs_in_tx(
    tenant_session: AsyncSession,
    *,
    conversation_id: UUID,
    current_session_id: UUID | None,
    current_session_version: int | None,
    now: datetime,
) -> bool:
    """原子收敛当前会话中因工作区切换、TTL 超期或续跑租约丢失而悬挂的 PAUSED / RESUMING 运行。

    返回 True 表示发生了状态收敛更新（调用方需提交事务）。
    """
    conv = (
        await tenant_session.execute(
            select(AiConversation).where(AiConversation.id == conversation_id).with_for_update()
        )
    ).scalar_one_or_none()
    if conv is None or conv.deleted_at is not None:
        return False

    active_runs = list(
        (
            await tenant_session.execute(
                select(AiRun)
                .where(
                    AiRun.conversation_id == conversation_id,
                    AiRun.status.in_((AiRunStatus.PAUSED, AiRunStatus.RESUMING)),
                )
                .order_by(AiRun.started_at.asc(), AiRun.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not active_runs:
        return False

    lease_active = (
        conv.active_run_id is not None
        and conv.active_run_lease_until is not None
        and conv.active_run_lease_until >= now
    )

    mutated = False
    for run_row in active_runs:
        confirmations = list(
            (
                await tenant_session.execute(
                    select(AiConfirmation)
                    .where(AiConfirmation.paused_run_id == run_row.id)
                    .order_by(AiConfirmation.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )

        if not confirmations:
            run_row.status = AiRunStatus.STOPPED
            run_row.finish_reason = "orphaned_empty_batch"
            run_row.finished_at = now
            mutated = True
            continue

        # 1) 会话或工作区版本失配：作废全部未消费卡片并终止父运行
        if (
            current_session_id is not None
            and current_session_version is not None
            and any(
                c.session_id != current_session_id or c.session_version != current_session_version
                for c in confirmations
            )
        ):
            await _terminate_paused_batch_in_tx(
                tenant_session,
                run_row=run_row,
                confirmations=confirmations,
                void_reason="session_changed",
                run_status=AiRunStatus.STOPPED,
                finish_reason="session_changed",
                now=now,
            )
            mutated = True
            continue

        # 2) 将已过 TTL 的 OPEN 凭证收敛为 VOID(expired)
        for conf in confirmations:
            if conf.state is AiConfirmationState.OPEN and conf.expires_at <= now:
                if conf.decision is AiConfirmationDecision.PENDING:
                    conf.decision = AiConfirmationDecision.REJECTED
                    conf.decided_at = now
                conf.state = AiConfirmationState.VOID
                conf.void_reason = "expired"
                conf.outcome = AiConfirmationOutcome.INVALID
                _sync_card_payload_dict(conf)
                mutated = True

        # 3) 若父运行处于 PAUSED 且全部凭证均已作废（无任何 OPEN 凭证），立即结束父运行以解除 batch_pending
        if run_row.status is AiRunStatus.PAUSED and all(c.state is AiConfirmationState.VOID for c in confirmations):
            run_row.status = AiRunStatus.STOPPED
            run_row.finish_reason = "confirmation_expired"
            run_row.finished_at = now
            mutated = True
            continue

        # 4) 若父运行处于 RESUMING 但会话租约已释放或已超期：
        #    - 若尚未消费任何一次性凭证且仍有有效 OPEN 凭证，安全退回 PAUSED 供同会话用户显式点击继续或放弃；
        #    - 若已消费过凭证（严禁重放写入）或全部凭证均已作废，直接收敛为 FAILED(resume_interrupted)。
        if run_row.status is AiRunStatus.RESUMING and not lease_active:
            any_consumed = any(c.state is AiConfirmationState.CONSUMED for c in confirmations)
            any_open = any(c.state is AiConfirmationState.OPEN for c in confirmations)
            if not any_consumed and any_open:
                run_row.status = AiRunStatus.PAUSED
                mutated = True
            else:
                await _terminate_paused_batch_in_tx(
                    tenant_session,
                    run_row=run_row,
                    confirmations=confirmations,
                    void_reason="resume_interrupted",
                    run_status=AiRunStatus.FAILED,
                    finish_reason="resume_interrupted",
                    now=now,
                )
                mutated = True

    if mutated:
        await tenant_session.flush()
    return mutated


async def save_confirmation_decision(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    session_id: UUID,
    session_version: int,
    confirmation_id: UUID,
    payload: SaveAiConfirmationDecisionRequest,
    now: datetime | None = None,
) -> SaveAiConfirmationDecisionResponse:
    """逐卡保存确认凭证决定（只记录决定，不消费、不执行；过期记 rejected+expired 返回 200 防批次卡死）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    # 先无锁读取目标凭证的归属与 paused_run_id，再严格按 AiRun -> AiConfirmation(id ASC) 顺序加锁，
    # 与 converge_stale_paused_runs_in_tx 保持一致锁序，消除并发确认与状态收敛之间的死锁环路。
    conf_meta = (
        await tenant_session.execute(
            select(AiConfirmation.account_id, AiConfirmation.paused_run_id)
            .join(AiConversation, AiConversation.id == AiConfirmation.conversation_id)
            .join(AiRun, AiRun.id == AiConfirmation.paused_run_id)
            .where(
                AiConfirmation.id == confirmation_id,
                AiConversation.scene == AiScene.ASSISTANT_CHAT,
                AiRun.scene == AiScene.ASSISTANT_CHAT,
                AiConversation.account_id == ctx.account_id,
                AiConversation.employee_id == ctx.employee_id,
                AiConversation.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if conf_meta is None or conf_meta.account_id != ctx.account_id:
        raise AppError(ErrorCode.NOT_FOUND, "确认凭证不存在")
    paused_run_id = conf_meta.paused_run_id

    run_row = (
        await tenant_session.execute(
            select(AiRun).where(AiRun.id == paused_run_id).with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    batch_confs = list(
        (
            await tenant_session.execute(
                select(AiConfirmation)
                .where(AiConfirmation.paused_run_id == paused_run_id)
                .order_by(AiConfirmation.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    conf = next((item for item in batch_confs if item.id == confirmation_id), None)
    if conf is None or conf.account_id != ctx.account_id:
        raise AppError(ErrorCode.NOT_FOUND, "确认凭证不存在")

    if conf.session_id != session_id or conf.session_version != session_version:
        await _terminate_paused_batch_in_tx(
            tenant_session,
            run_row=run_row,
            confirmations=batch_confs,
            void_reason="session_changed",
            run_status=AiRunStatus.STOPPED,
            finish_reason="session_changed",
            now=effective_now,
        )
        raise _confirmation_invalid("session_changed", "当前会话已变更，原确认凭证已失效，请重新发起")

    if payload.decision == "cancel_batch":
        if any(item.state is AiConfirmationState.CONSUMED for item in batch_confs):
            raise _confirmation_invalid("consumed", "该确认批次已进入执行阶段，无法取消")
        await _terminate_paused_batch_in_tx(
            tenant_session,
            run_row=run_row,
            confirmations=batch_confs,
            void_reason="user_cancelled_batch",
            run_status=AiRunStatus.STOPPED,
            finish_reason="user_cancelled_batch",
            now=effective_now,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.AI_CONFIRMATION_DECIDED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="ai_confirmation",
            target_id=conf.id,
            detail={
                "confirmation_id": str(conf.id),
                "tool_name": conf.tool_name,
                "decision": AiConfirmationDecision.REJECTED.value,
                "void_reason": "user_cancelled_batch",
            },
        )
        return SaveAiConfirmationDecisionResponse(
            confirmation_id=conf.id,
            decision=AiConfirmationDecision.REJECTED,
            void_reason="user_cancelled_batch",
            batch_complete=True,
        )

    if conf.state is AiConfirmationState.CONSUMED:
        raise _confirmation_invalid("consumed", "该确认凭证已被消费，不能重复提交决定")

    target_decision = (
        AiConfirmationDecision.APPROVED if payload.decision == "approve" else AiConfirmationDecision.REJECTED
    )

    if conf.decision is not AiConfirmationDecision.PENDING:
        if conf.decision is target_decision:
            batch_complete = await _is_batch_complete(tenant_session, conf.paused_run_id)
            return SaveAiConfirmationDecisionResponse(
                confirmation_id=conf.id,
                decision=conf.decision,
                void_reason=conf.void_reason,
                batch_complete=batch_complete,
            )
        raise _confirmation_invalid("decision_locked", "该确认凭证已记录相反决定，不能修改")

    # 决定仍为 pending：核对是否已过期
    if conf.expires_at <= effective_now:
        conf.decision = AiConfirmationDecision.REJECTED
        conf.decided_at = effective_now
        conf.state = AiConfirmationState.VOID
        conf.void_reason = "expired"
        conf.outcome = AiConfirmationOutcome.INVALID
        _sync_card_payload_dict(conf)
        for peer in batch_confs:
            if peer.id != conf.id and peer.state is AiConfirmationState.OPEN and peer.expires_at <= effective_now:
                if peer.decision is AiConfirmationDecision.PENDING:
                    peer.decision = AiConfirmationDecision.REJECTED
                    peer.decided_at = effective_now
                peer.state = AiConfirmationState.VOID
                peer.void_reason = "expired"
                peer.outcome = AiConfirmationOutcome.INVALID
                _sync_card_payload_dict(peer)
        if (
            run_row is not None
            and run_row.status is AiRunStatus.PAUSED
            and all(item.state is AiConfirmationState.VOID for item in batch_confs)
        ):
            run_row.status = AiRunStatus.STOPPED
            run_row.finish_reason = "confirmation_expired"
            run_row.finished_at = effective_now
        await tenant_session.flush()
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.AI_CONFIRMATION_DECIDED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="ai_confirmation",
            target_id=conf.id,
            detail={
                "confirmation_id": str(conf.id),
                "tool_name": conf.tool_name,
                "decision": conf.decision.value,
                "void_reason": conf.void_reason,
            },
        )
        batch_complete = await _is_batch_complete(tenant_session, conf.paused_run_id)
        return SaveAiConfirmationDecisionResponse(
            confirmation_id=conf.id,
            decision=conf.decision,
            void_reason=conf.void_reason,
            batch_complete=batch_complete,
        )

    # 未过期：只保存决定，保持 state=open，绝不消费、绝不执行
    conf.decision = target_decision
    conf.decided_at = effective_now
    _sync_card_payload_dict(conf)
    await tenant_session.flush()
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_CONFIRMATION_DECIDED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_confirmation",
        target_id=conf.id,
        detail={
            "confirmation_id": str(conf.id),
            "tool_name": conf.tool_name,
            "decision": conf.decision.value,
        },
    )
    batch_complete = await _is_batch_complete(tenant_session, conf.paused_run_id)
    return SaveAiConfirmationDecisionResponse(
        confirmation_id=conf.id,
        decision=conf.decision,
        void_reason=None,
        batch_complete=batch_complete,
    )


@dataclass(slots=True)
class PreparedResumeBatch:
    """收齐整批确认凭证并完成原子消费与实时权限复核后的续跑上下文。"""

    paused_run_id: UUID
    paused_usage_snapshot: Mapping[str, Any] | None
    elapsed_pre_pause_ms: int
    fresh_tenant_context: TenantContext
    deferred_tool_results: DeferredToolResults
    approved_confirmations: dict[str, ConsumedConfirmationInfo]
    confirmation_ids_by_tool_call: dict[str, UUID]
    pre_denied_cards: list[AiConfirmationCardPayload]


async def claim_paused_run_for_resume(
    tenant_session: AsyncSession,
    *,
    conversation_id: UUID,
    account_id: UUID,
    session_id: UUID,
    session_version: int,
    now: datetime,
) -> tuple[UUID, Mapping[str, Any] | None, int, list[UUID]]:
    """第一步（独立短事务提交）：FOR UPDATE 锁定 paused 运行行，校验批次收齐且会话未变更，原子置 resuming。"""
    run_row = (
        await tenant_session.execute(
            select(AiRun)
            .where(
                AiRun.conversation_id == conversation_id,
                AiRun.scene == AiScene.ASSISTANT_CHAT,
                AiRun.status.in_((AiRunStatus.PAUSED, AiRunStatus.RESUMING)),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if run_row is None or run_row.status is not AiRunStatus.PAUSED:
        if run_row is None:
            latest_run = (
                await tenant_session.execute(
                    select(AiRun)
                    .where(AiRun.conversation_id == conversation_id)
                    .order_by(AiRun.started_at.desc(), AiRun.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if (
                latest_run is not None
                and latest_run.status is AiRunStatus.STOPPED
                and latest_run.finish_reason == "session_changed"
            ):
                raise _confirmation_invalid(
                    "session_changed",
                    "会话已变更（如已切换租户），原确认凭证已全部失效，请重新发起",
                )
        raise _confirmation_invalid("already_resumed", "该批次确认已恢复或不存在待确认运行")

    confirmations = list(
        (
            await tenant_session.execute(
                select(AiConfirmation)
                .where(AiConfirmation.paused_run_id == run_row.id)
                .order_by(AiConfirmation.created_at.asc(), AiConfirmation.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not confirmations:
        raise _confirmation_invalid("already_resumed", "找不到关联的待确认凭证批次")

    # 若存在归属不符或会话已切换（如切换租户导致 session_version 变化），作废整批并结束暂停运行
    if any(c.account_id != account_id for c in confirmations):
        raise AppError(ErrorCode.NOT_FOUND, "AI 会话不存在")

    if any(c.session_id != session_id or c.session_version != session_version for c in confirmations):
        for c in confirmations:
            if c.state is AiConfirmationState.OPEN:
                c.state = AiConfirmationState.VOID
            c.void_reason = "session_changed"
            if c.outcome is None:
                c.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(c)
        run_row.status = AiRunStatus.STOPPED
        run_row.finish_reason = "session_changed"
        run_row.finished_at = now
        await tenant_session.flush()
        # 注意：调用方须在捕获本异常前提交该作废变更，或由外层事务管理；因此先标记后由上层决定是否 commit
        raise _confirmation_invalid("session_changed", "会话已变更（如已切换租户），原确认凭证已全部失效，请重新发起")

    # 仍有 pending 卡片 → 拒绝且零消费
    if any(c.decision is AiConfirmationDecision.PENDING for c in confirmations):
        raise _confirmation_invalid("batch_incomplete", "仍有待处理的确认卡片，请先逐一确认或取消")

    run_row.status = AiRunStatus.RESUMING
    await tenant_session.flush()
    return (
        run_row.id,
        dict(run_row.usage_snapshot) if isinstance(run_row.usage_snapshot, Mapping) else None,
        int(run_row.elapsed_ms),
        [c.id for c in confirmations],
    )


async def consume_and_verify_resume_batch(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    session_id: UUID,
    session_version: int,
    paused_run_id: UUID,
    paused_usage_snapshot: Mapping[str, Any] | None,
    elapsed_pre_pause_ms: int,
    confirmation_ids: Sequence[UUID],
    stored_history: Sequence[ModelMessage],
    deps_factory: Callable[[TenantContext], AiRunDeps],
    now: datetime,
    tool_lookup: ToolLookupFn = get_registered_tool,
) -> PreparedResumeBatch:
    """第二步：单条 UPDATE 原子消费已批准凭证，重算实时有效权限与套餐码、校验参数摘要与目标对象状态版本。"""
    # 实时重算当前用户最新有效权限与平台套餐权限码（绝不读缓存）
    fresh_ctx = await refresh_tenant_grants(
        ctx,
        tenant_session,
        platform_session=platform_session,
        now=now,
    )
    fresh_deps = deps_factory(fresh_ctx)
    history_args_by_call = _extract_tool_call_args_map(stored_history)

    deferred_results = DeferredToolResults()
    approved_map: dict[str, ConsumedConfirmationInfo] = {}
    conf_ids_by_tc: dict[str, UUID] = {}
    pre_denied_cards: list[AiConfirmationCardPayload] = []

    confirmations = list(
        (
            await tenant_session.execute(
                select(AiConfirmation)
                .where(AiConfirmation.id.in_(confirmation_ids))
                .order_by(AiConfirmation.created_at.asc(), AiConfirmation.id.asc())
            )
        )
        .scalars()
        .all()
    )

    for conf in confirmations:
        conf_ids_by_tc[conf.tool_call_id] = conf.id

        # 分支 1：用户拒绝或暂停预检/保存时已作废的卡片
        if conf.decision is AiConfirmationDecision.REJECTED:
            if conf.state is AiConfirmationState.OPEN:
                conf.state = AiConfirmationState.VOID
                conf.void_reason = conf.void_reason or "user_rejected"
            resolved_outcome = (
                conf.outcome
                if conf.outcome is not None
                else (
                    AiConfirmationOutcome.REJECTED
                    if conf.void_reason in {None, "user_rejected"}
                    else AiConfirmationOutcome.INVALID
                )
            )
            conf.outcome = resolved_outcome
            _sync_card_payload_dict(conf)
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.AI_WRITE_REJECTED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=ctx.account_id,
                actor_employee_id=ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="ai_confirmation",
                target_id=conf.id,
                detail={
                    "confirmation_id": str(conf.id),
                    "tool_name": conf.tool_name,
                    "outcome": resolved_outcome.value,
                    "void_reason": conf.void_reason or "user_rejected",
                },
            )
            reason_text = _deny_message_for_void_reason(conf.void_reason)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(message=reason_text)
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 分支 2：已批准 → 单条原子 UPDATE ... RETURNING 消费
        consumed_id = (
            await tenant_session.execute(
                update(AiConfirmation)
                .where(
                    AiConfirmation.id == conf.id,
                    AiConfirmation.state == AiConfirmationState.OPEN,
                    AiConfirmation.expires_at > now,
                )
                .values(
                    state=AiConfirmationState.CONSUMED,
                    consumed_at=now,
                )
                .returning(AiConfirmation.id)
            )
        ).scalar_one_or_none()

        if consumed_id is None:
            # 原子消费失败：已过期或已被消费
            await tenant_session.refresh(conf)
            if conf.state is AiConfirmationState.OPEN and conf.expires_at <= now:
                conf.state = AiConfirmationState.VOID
                conf.void_reason = "expired"
            elif conf.void_reason is None:
                conf.void_reason = "consumed"
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason(conf.void_reason)
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 刷新 ORM 实例以同步 state=consumed
        await tenant_session.refresh(conf)

        # 核对 1：会话绑定与会话版本
        if conf.session_id != session_id or conf.session_version != session_version:
            conf.void_reason = "session_changed"
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason("session_changed")
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 核对 2：工具存在性与参数摘要防篡改（比对规范化参数哈希与历史 ToolCallPart 参数哈希）
        spec = tool_lookup(conf.tool_name)
        if spec is None or spec.risk is not ToolRisk.CONFIRM_WRITE or spec.target_resolver is None:
            conf.void_reason = "state_invalid"
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason("state_invalid")
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        args_ok = False
        validated_params: Any = None
        normalized_dict: dict[str, Any] = {}
        try:
            if isinstance(conf.normalized_args, Mapping):
                validated_params, normalized_dict, recomputed_hash = canonicalize_tool_args(
                    spec.params_model, conf.normalized_args
                )
                orig_raw = history_args_by_call.get(conf.tool_call_id)
                orig_matches = True
                if orig_raw is not None:
                    _, _, orig_hash = canonicalize_tool_args(spec.params_model, orig_raw)
                    orig_matches = orig_hash == conf.args_hash
                args_ok = recomputed_hash == conf.args_hash and orig_matches
        except ValidationError, ValueError:
            args_ok = False

        if not args_ok:
            conf.void_reason = "args_mismatch"
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason("args_mismatch")
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 核对 3：消费前实时有效权限与套餐权限码（不读缓存）
        if not has_permission_anywhere(fresh_ctx, spec.permission):
            conf.void_reason = "permission_changed"
            conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason("permission_changed")
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 核对 4：目标对象存在性、对象编辑权、状态与版本（并发被他人修改时返回 OBJECT_VERSION_CONFLICT）
        recheck = await spec.target_resolver(fresh_deps, validated_params)
        if not recheck.ok:
            if recheck.void_reason == "version_conflict":
                conf.void_reason = "version_conflict"
                conf.outcome = AiConfirmationOutcome.VERSION_CONFLICT
            elif recheck.void_reason == "permission_denied":
                conf.void_reason = "permission_changed"
                conf.outcome = AiConfirmationOutcome.INVALID
            else:
                conf.void_reason = recheck.void_reason or "state_invalid"
                conf.outcome = AiConfirmationOutcome.INVALID
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason(conf.void_reason)
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        if conf.target_version is not None and recheck.target_version != conf.target_version:
            conf.void_reason = "version_conflict"
            conf.outcome = AiConfirmationOutcome.VERSION_CONFLICT
            _sync_card_payload_dict(conf)
            await _audit_write_rejected(tenant_session, ctx, conf)
            deferred_results.approvals[conf.tool_call_id] = ToolDenied(
                message=_deny_message_for_void_reason("version_conflict")
            )
            pre_denied_cards.append(build_card_payload_from_row(conf))
            continue

        # 全部校验通过：授予批准并把凭证编号与参数摘要写入该 tool_call 的运行元数据
        _sync_card_payload_dict(conf)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.AI_WRITE_CONFIRMED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="ai_confirmation",
            target_id=conf.id,
            detail={
                "confirmation_id": str(conf.id),
                "tool_name": conf.tool_name,
                "outcome": "confirmed_for_execution",
                "target_type": conf.target_type,
                "target_id": conf.target_id,
            },
        )
        deferred_results.approvals[conf.tool_call_id] = ToolApproved()
        deferred_results.metadata[conf.tool_call_id] = {
            "confirmation_id": str(conf.id),
            "args_hash": conf.args_hash,
        }
        approved_map[conf.tool_call_id] = ConsumedConfirmationInfo(
            confirmation_id=conf.id,
            tool_call_id=conf.tool_call_id,
            tool_name=conf.tool_name,
            args_hash=conf.args_hash,
            normalized_args=normalized_dict,
            target_type=conf.target_type,
            target_id=conf.target_id,
            target_version=conf.target_version,
        )

    await tenant_session.flush()
    return PreparedResumeBatch(
        paused_run_id=paused_run_id,
        paused_usage_snapshot=paused_usage_snapshot,
        elapsed_pre_pause_ms=elapsed_pre_pause_ms,
        fresh_tenant_context=fresh_ctx,
        deferred_tool_results=deferred_results,
        approved_confirmations=approved_map,
        confirmation_ids_by_tool_call=conf_ids_by_tc,
        pre_denied_cards=pre_denied_cards,
    )


async def fail_unstarted_confirmations_in_tx(tenant_session: AsyncSession, resume: PreparedResumeBatch) -> None:
    """仅收敛已消费且未进入工具执行的凭证，保留拒绝项和已持久化的结果。"""
    ids = [item.confirmation_id for item in resume.approved_confirmations.values()]
    if not ids:
        return
    rows = await tenant_session.scalars(
        select(AiConfirmation)
        .where(
            AiConfirmation.paused_run_id == resume.paused_run_id,
            AiConfirmation.id.in_(ids),
            AiConfirmation.state == AiConfirmationState.CONSUMED,
            AiConfirmation.outcome.is_(None),
        )
        .with_for_update()
    )
    for conf in rows:
        _fail_consumed_confirmation(conf, "resume_interrupted")


async def finalize_confirmation_outcomes(
    tenant_session: AsyncSession,
    *,
    confirmation_ids_by_tool_call: Mapping[str, UUID],
    outcomes_by_tool_call: Mapping[str, tuple[AiConfirmationOutcome, str | None]],
) -> list[AiConfirmationCardPayload]:
    """审批续跑结束后将真实执行结果写回 ai_confirmations.outcome，并返回最新卡片载荷供前端同步状态。"""
    if not outcomes_by_tool_call:
        return []
    updated_cards: list[AiConfirmationCardPayload] = []
    for tc_id, (outcome, note) in outcomes_by_tool_call.items():
        conf_id = confirmation_ids_by_tool_call.get(tc_id)
        if conf_id is None:
            continue
        conf = await tenant_session.get(AiConfirmation, conf_id)
        if conf is None:
            continue
        conf.outcome = outcome
        if outcome is AiConfirmationOutcome.VERSION_CONFLICT and conf.void_reason is None:
            conf.void_reason = "version_conflict"
        elif outcome is AiConfirmationOutcome.FAILED and conf.void_reason is None and note:
            conf.void_reason = "execution_failed"
        _sync_card_payload_dict(conf)
        updated_cards.append(build_card_payload_from_row(conf))
    await tenant_session.flush()
    return updated_cards


async def _audit_write_rejected(
    tenant_session: AsyncSession,
    ctx: TenantContext,
    conf: AiConfirmation,
) -> None:
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_WRITE_REJECTED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=conf.void_reason or "invalid",
        target_type="ai_confirmation",
        target_id=conf.id,
        detail={
            "confirmation_id": str(conf.id),
            "tool_name": conf.tool_name,
            "outcome": conf.outcome.value if conf.outcome is not None else "invalid",
            "void_reason": conf.void_reason or "invalid",
        },
    )


def _deny_message_for_void_reason(void_reason: str | None) -> str:
    mapping = {
        "user_rejected": "用户已取消该写入操作，未执行修改。",
        "expired": "确认凭证已过期（AI_CONFIRMATION_INVALID: expired），未执行修改，如需继续请重新提出。",
        "consumed": "确认凭证已被消费（AI_CONFIRMATION_INVALID: consumed），不可重复执行。",
        "session_changed": "用户会话已变更（AI_CONFIRMATION_INVALID: session_changed），凭证已失效，请重新发起。",
        "args_mismatch": "确认凭证参数摘要校验不符（AI_CONFIRMATION_INVALID: args_mismatch），已拒绝执行。",
        "permission_changed": "当前用户有效权限已变更（AI_CONFIRMATION_INVALID: permission_changed），无权执行该操作。",
        "version_conflict": "目标对象已被他人更新（OBJECT_VERSION_CONFLICT），未执行覆盖，请读取最新版本后重新提出。",
        "not_found": "目标对象不存在或无权访问（AI_CONFIRMATION_INVALID: not_found），未执行修改。",
        "state_invalid": "目标对象状态或内容不符合要求（AI_CONFIRMATION_INVALID: state_invalid），未执行修改。",
        "user_cancelled_batch": (
            "用户已主动放弃该待确认批次（AI_CONFIRMATION_INVALID: user_cancelled_batch），未执行修改。"
        ),
        "resume_interrupted": "前次审批续跑连接异常中断（AI_CONFIRMATION_INVALID: resume_interrupted），未重复执行。",
    }
    return mapping.get(void_reason or "", "该操作未通过确认校验（AI_CONFIRMATION_INVALID），未执行修改。")


__all__ = [
    "PreparedResumeBatch",
    "build_card_payload_from_row",
    "claim_paused_run_for_resume",
    "consume_and_verify_resume_batch",
    "converge_stale_paused_runs_in_tx",
    "create_confirmations_on_pause",
    "finalize_confirmation_outcomes",
    "save_confirmation_decision",
]
