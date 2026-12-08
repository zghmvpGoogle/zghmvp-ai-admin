import {
  AiConfirmationDecision,
  AiConfirmationOutcome,
  AiConfirmationState,
  ErrorCode,
  type AiConfirmationCardPayload,
  type SaveAiConfirmationDecisionResponse,
} from '@/api/generated/model'
import { formatAiErrorMessage } from '@/features/ai/constants'
import { ApiError } from '@/lib/api-client'
import { isSchemaChunkLoadError, resolveUnexpectedErrorMessage } from '@/lib/chunk-error'

/**
 * 确认凭证卡前端状态机（严格满足 ADR 0008 与 #125 红线）：
 * - pending：待确认（展示「确认执行」与「取消」按钮及倒计时）
 * - submitting：提交中（先调用 saveAiConfirmationDecision，未返回 200 前严禁调用 addToolApprovalResponse）
 * - approved_saved：已保存批准决定（等待同批次其余卡片完成或服务端恢复执行完毕）
 * - executed：已执行（服务端恢复执行成功，outcome=executed）
 * - cancelled：已取消（用户拒绝并已保存，或 outcome=rejected）
 * - expired：已过期（本地倒计时归零，点击「关闭」向服务端提交拒绝防批次卡死）
 * - invalid：已失效（服务端返回 void_reason / 下发即 void / 恢复后 version_conflict / 切租户 session_changed）
 */
export type ConfirmationCardUiStatus =
  'pending' | 'submitting' | 'approved_saved' | 'executed' | 'cancelled' | 'expired' | 'invalid'

export interface ManagedConfirmationCard {
  readonly payload: AiConfirmationCardPayload
  readonly uiStatus: ConfirmationCardUiStatus
  readonly voidReason: string | null
  readonly submitError: string | null
  readonly approvalResponded: boolean
}

export type ConfirmationCardsState = Readonly<Record<string, ManagedConfirmationCard>>

export function deriveUiStatusFromPayload(
  payload: AiConfirmationCardPayload,
  nowMs: number = Date.now(),
): { uiStatus: ConfirmationCardUiStatus; voidReason: string | null } {
  if (payload.outcome === AiConfirmationOutcome.executed) {
    return { uiStatus: 'executed', voidReason: null }
  }
  if (payload.outcome === AiConfirmationOutcome.version_conflict) {
    return { uiStatus: 'invalid', voidReason: payload.void_reason ?? 'version_conflict' }
  }
  if (payload.outcome === AiConfirmationOutcome.invalid || payload.outcome === AiConfirmationOutcome.failed) {
    return { uiStatus: 'invalid', voidReason: payload.void_reason ?? 'state_invalid' }
  }
  if (payload.outcome === AiConfirmationOutcome.rejected) {
    if (payload.void_reason && payload.void_reason !== 'user_rejected') {
      return { uiStatus: 'invalid', voidReason: payload.void_reason }
    }
    return { uiStatus: 'cancelled', voidReason: null }
  }
  if (payload.state === AiConfirmationState.void) {
    if (payload.void_reason && payload.void_reason !== 'user_rejected') {
      return { uiStatus: 'invalid', voidReason: payload.void_reason }
    }
    if (payload.decision === AiConfirmationDecision.rejected) {
      return { uiStatus: 'cancelled', voidReason: null }
    }
    return { uiStatus: 'invalid', voidReason: payload.void_reason ?? 'state_invalid' }
  }
  if (payload.decision === AiConfirmationDecision.approved) {
    return { uiStatus: 'approved_saved', voidReason: null }
  }
  if (payload.decision === AiConfirmationDecision.rejected) {
    return { uiStatus: 'cancelled', voidReason: null }
  }
  const expiresMs = Date.parse(payload.expires_at)
  if (!Number.isNaN(expiresMs) && expiresMs <= nowMs) {
    return { uiStatus: 'expired', voidReason: 'expired' }
  }
  return { uiStatus: 'pending', voidReason: null }
}

export type ConfirmationCardsAction =
  | { type: 'UPSERT_FROM_SERVER'; payload: AiConfirmationCardPayload; nowMs?: number }
  | { type: 'HYDRATE_ALL'; payloads: readonly AiConfirmationCardPayload[]; nowMs?: number }
  | { type: 'START_SUBMIT'; confirmationId: string }
  | {
      type: 'SAVE_SUCCEEDED'
      confirmationId: string
      decision: AiConfirmationDecision
      voidReason: string | null
    }
  | { type: 'SUBMIT_FAILED'; confirmationId: string; errorMessage: string }
  | { type: 'MARK_APPROVAL_RESPONDED'; confirmationId: string }
  | { type: 'MARK_LOCAL_EXPIRED'; confirmationId: string }
  | { type: 'MARK_INVALID'; confirmationId: string; voidReason: string }
  | { type: 'INVALIDATE_ALL_WITH_REASON'; voidReason: string }
  | { type: 'INVALIDATE_ALL_FOR_SESSION_CHANGE' }
  | { type: 'CLEAR_ALL' }

export function confirmationCardsReducer(
  state: ConfirmationCardsState,
  action: ConfirmationCardsAction,
): ConfirmationCardsState {
  switch (action.type) {
    case 'UPSERT_FROM_SERVER': {
      const existing = state[action.payload.confirmation_id]
      const derived = deriveUiStatusFromPayload(action.payload, action.nowMs)
      // 保留本地已响应标记，防止重复调用 addToolApprovalResponse
      const nextApprovalResponded =
        existing?.approvalResponded === true ||
        derived.uiStatus === 'executed' ||
        derived.uiStatus === 'cancelled' ||
        derived.uiStatus === 'approved_saved'
      return {
        ...state,
        [action.payload.confirmation_id]: {
          payload: action.payload,
          uiStatus: derived.uiStatus,
          voidReason: derived.voidReason,
          submitError: null,
          approvalResponded: nextApprovalResponded,
        },
      }
    }

    case 'HYDRATE_ALL': {
      const next: Record<string, ManagedConfirmationCard> = {}
      for (const payload of action.payloads) {
        const derived = deriveUiStatusFromPayload(payload, action.nowMs)
        next[payload.confirmation_id] = {
          payload,
          uiStatus: derived.uiStatus,
          voidReason: derived.voidReason,
          submitError: null,
          approvalResponded:
            derived.uiStatus === 'executed' ||
            derived.uiStatus === 'cancelled' ||
            derived.uiStatus === 'approved_saved',
        }
      }
      return next
    }

    case 'START_SUBMIT': {
      const target = state[action.confirmationId]
      if (!target) {
        return state
      }
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          uiStatus: 'submitting',
          submitError: null,
        },
      }
    }

    case 'SAVE_SUCCEEDED': {
      const target = state[action.confirmationId]
      if (!target) {
        return state
      }
      if (action.voidReason) {
        return {
          ...state,
          [action.confirmationId]: {
            ...target,
            payload: {
              ...target.payload,
              state: AiConfirmationState.void,
              decision: AiConfirmationDecision.rejected,
              void_reason: action.voidReason,
            },
            uiStatus: 'invalid',
            voidReason: action.voidReason,
            submitError: null,
          },
        }
      }
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          payload: {
            ...target.payload,
            decision: action.decision,
          },
          uiStatus: action.decision === AiConfirmationDecision.approved ? 'approved_saved' : 'cancelled',
          voidReason: null,
          submitError: null,
        },
      }
    }

    case 'SUBMIT_FAILED': {
      const target = state[action.confirmationId]
      if (!target) {
        return state
      }
      const expiresMs = Date.parse(target.payload.expires_at)
      const fallbackStatus: ConfirmationCardUiStatus =
        !Number.isNaN(expiresMs) && expiresMs <= Date.now() ? 'expired' : 'pending'
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          uiStatus: fallbackStatus,
          submitError: action.errorMessage,
        },
      }
    }

    case 'MARK_APPROVAL_RESPONDED': {
      const target = state[action.confirmationId]
      if (!target || target.approvalResponded) {
        return state
      }
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          approvalResponded: true,
        },
      }
    }

    case 'MARK_LOCAL_EXPIRED': {
      const target = state[action.confirmationId]
      if (!target || target.uiStatus !== 'pending') {
        return state
      }
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          uiStatus: 'expired',
          voidReason: 'expired',
        },
      }
    }

    case 'MARK_INVALID': {
      const target = state[action.confirmationId]
      if (!target) {
        return state
      }
      return {
        ...state,
        [action.confirmationId]: {
          ...target,
          payload: {
            ...target.payload,
            state: AiConfirmationState.void,
            void_reason: action.voidReason,
          },
          uiStatus: 'invalid',
          voidReason: action.voidReason,
          submitError: null,
        },
      }
    }

    case 'INVALIDATE_ALL_WITH_REASON': {
      const entries = Object.entries(state)
      if (entries.length === 0) {
        return state
      }
      const next: Record<string, ManagedConfirmationCard> = {}
      for (const [id, card] of entries) {
        if (card.uiStatus === 'executed') {
          next[id] = card
        } else {
          next[id] = {
            ...card,
            payload: {
              ...card.payload,
              state: AiConfirmationState.void,
              void_reason: action.voidReason,
            },
            uiStatus: 'invalid',
            voidReason: action.voidReason,
            submitError: null,
            approvalResponded: true,
          }
        }
      }
      return next
    }

    case 'INVALIDATE_ALL_FOR_SESSION_CHANGE': {
      const entries = Object.entries(state)
      if (entries.length === 0) {
        return state
      }
      const next: Record<string, ManagedConfirmationCard> = {}
      for (const [id, card] of entries) {
        if (card.uiStatus === 'executed' || card.uiStatus === 'cancelled') {
          next[id] = card
        } else {
          next[id] = {
            ...card,
            payload: {
              ...card.payload,
              state: AiConfirmationState.void,
              void_reason: 'session_changed',
            },
            uiStatus: 'invalid',
            voidReason: 'session_changed',
            submitError: null,
            approvalResponded: true,
          }
        }
      }
      return next
    }

    case 'CLEAR_ALL':
      return {}
  }
}

export function hasBlockingPendingConfirmations(cards: ConfirmationCardsState): boolean {
  return Object.values(cards).some(
    (card) => card.uiStatus === 'pending' || card.uiStatus === 'submitting' || card.uiStatus === 'expired',
  )
}

export function hasStalledDecidedBatch(cards: ConfirmationCardsState): boolean {
  const list = Object.values(cards)
  if (list.length === 0 || hasBlockingPendingConfirmations(cards)) {
    return false
  }
  return list.some(
    (card) =>
      card.payload.state === AiConfirmationState.open &&
      card.payload.outcome == null &&
      (card.uiStatus === 'approved_saved' || card.uiStatus === 'cancelled'),
  )
}

export interface SubmitConfirmationDecisionInput {
  readonly card: ManagedConfirmationCard
  readonly decision: 'approve' | 'reject'
  readonly saveDecision: (
    confirmationId: string,
    decision: 'approve' | 'reject',
  ) => Promise<SaveAiConfirmationDecisionResponse>
  readonly addToolApprovalResponse: (input: { id: string; approved: boolean; reason?: string }) => Promise<void> | void
  readonly dispatch: (action: ConfirmationCardsAction) => void
  readonly isStaleSession?: () => boolean
}

/**
 * 确认卡片「先保存决定、再回答审批」核心不变量执行函数（ADR 0008）：
 * 1. 先将卡片置为「提交中」，调用 saveAiConfirmationDecision；
 * 2. 仅当后端返回 HTTP 200 后，才调用 useChat.addToolApprovalResponse；
 * 3. 网络/5xx/强制公告门禁失败时回到「待确认」并提示重试，绝不提前回答审批；
 * 4. 后端返回 void_reason（如已过期）时将卡片置为「已失效（原因）」并以 approved=false 回答，防止同批次卡死。
 */
export async function executeConfirmationDecisionFlow({
  card,
  decision,
  saveDecision,
  addToolApprovalResponse,
  dispatch,
  isStaleSession,
}: SubmitConfirmationDecisionInput): Promise<void> {
  if (card.uiStatus !== 'pending' && card.uiStatus !== 'expired') {
    return
  }

  const confirmationId = card.payload.confirmation_id
  dispatch({ type: 'START_SUBMIT', confirmationId })

  try {
    const saved = await saveDecision(confirmationId, decision)
    if (isStaleSession?.()) {
      dispatch({ type: 'INVALIDATE_ALL_FOR_SESSION_CHANGE' })
      return
    }

    const voidReason = saved.void_reason ?? null
    dispatch({
      type: 'SAVE_SUCCEEDED',
      confirmationId,
      decision: saved.decision,
      voidReason,
    })

    if (!card.approvalResponded) {
      dispatch({ type: 'MARK_APPROVAL_RESPONDED', confirmationId })
      await addToolApprovalResponse({
        id: card.payload.tool_call_id,
        approved: voidReason === null && saved.decision === AiConfirmationDecision.approved,
        ...(voidReason !== null ? { reason: voidReason } : {}),
      })
    }
  } catch (error) {
    if (isStaleSession?.()) {
      dispatch({ type: 'INVALIDATE_ALL_FOR_SESSION_CHANGE' })
      return
    }

    if (error instanceof ApiError && error.code === ErrorCode.AI_CONFIRMATION_INVALID) {
      const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : 'state_invalid'
      dispatch({ type: 'MARK_INVALID', confirmationId, voidReason: reason })
      // 仅对需要打破批次等待的作废原因（非 session_changed / consumed / decision_locked）补答拒绝
      if (
        !card.approvalResponded &&
        reason !== 'session_changed' &&
        reason !== 'consumed' &&
        reason !== 'decision_locked'
      ) {
        dispatch({ type: 'MARK_APPROVAL_RESPONDED', confirmationId })
        await addToolApprovalResponse({
          id: card.payload.tool_call_id,
          approved: false,
          reason,
        })
      }
      return
    }

    if (isSchemaChunkLoadError(error) && error.mutationSucceeded) {
      return
    }

    const message =
      error instanceof ApiError
        ? formatAiErrorMessage(error, '保存决定失败，请重试')
        : resolveUnexpectedErrorMessage(error, '网络异常，保存决定失败，请重试')
    dispatch({
      type: 'SUBMIT_FAILED',
      confirmationId,
      errorMessage: message,
    })
  }
}
