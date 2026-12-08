import { Alert, Button, Spinner } from '@heroui/react'
import { Clock, ShieldAlert } from 'lucide-react'
import { useEffect, useState } from 'react'

import { ProChip } from '@/components/common/ProChip'
import type { ManagedConfirmationCard } from '@/features/ai/confirmation-state'
import { formatVoidReason, type AiChipTone } from '@/features/ai/constants'
import { formatRemainingDuration } from '@/lib/format'

export interface AiConfirmationCardProps {
  readonly card: ManagedConfirmationCard
  readonly onApprove: (card: ManagedConfirmationCard) => void
  readonly onReject: (card: ManagedConfirmationCard) => void
  readonly onLocalExpire: (confirmationId: string) => void
}

function getCardStatusBadge(card: ManagedConfirmationCard): { label: string; tone: AiChipTone } {
  switch (card.uiStatus) {
    case 'pending':
      return { label: '待确认', tone: 'warning' }
    case 'submitting':
      return { label: '提交中', tone: 'accent' }
    case 'approved_saved':
      return { label: '已确认，等待执行', tone: 'accent' }
    case 'executed':
      return { label: '已执行', tone: 'success' }
    case 'cancelled':
      return { label: '已取消', tone: 'default' }
    case 'expired':
      return { label: '已过期', tone: 'danger' }
    case 'invalid':
      return { label: `已失效（${formatVoidReason(card.voidReason)}）`, tone: 'danger' }
  }
}

/**
 * 8px 白底一次性确认凭证卡片（DESIGN.md §7 / ADR 0008）：
 * - Descriptions 双列键值网格呈现操作目标与参数摘要；
 * - 实时倒计时（到期自动切换「已过期」，点击「关闭」提交拒绝防同批次卡死）；
 * - 严格遵循「待确认 → 提交中 → 已执行 / 已取消 / 已失效」状态机。
 */
export function AiConfirmationCard({ card, onApprove, onReject, onLocalExpire }: AiConfirmationCardProps) {
  const { payload, uiStatus, submitError } = card
  const [nowMs, setNowMs] = useState<number>(() => Date.now())

  useEffect(() => {
    if (uiStatus !== 'pending') {
      return
    }
    const expiresMs = Date.parse(payload.expires_at)
    if (Number.isNaN(expiresMs)) {
      return
    }
    if (expiresMs <= Date.now()) {
      onLocalExpire(payload.confirmation_id)
      return
    }
    const timer = window.setInterval(() => {
      const current = Date.now()
      setNowMs(current)
      if (expiresMs <= current) {
        onLocalExpire(payload.confirmation_id)
      }
    }, 1000)
    return () => {
      window.clearInterval(timer)
    }
  }, [onLocalExpire, payload.confirmation_id, payload.expires_at, uiStatus])

  const statusBadge = getCardStatusBadge(card)
  const remainingText =
    uiStatus === 'pending' ? formatRemainingDuration(payload.expires_at, { nowMs, expiredText: '已过期' }) : null
  const fields = payload.fields ?? []

  return (
    <section
      aria-label={`确认操作：${payload.tool_title}`}
      data-testid="ai-confirmation-card"
      data-confirmation-id={payload.confirmation_id}
      data-tool-call-id={payload.tool_call_id}
      data-card-status={uiStatus}
      className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface p-3 shadow-surface"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <ShieldAlert className="size-4 shrink-0 text-accent" aria-hidden="true" />
          <h4 className="truncate text-xs font-semibold text-foreground">{payload.tool_title}</h4>
        </div>
        <ProChip tone={statusBadge.tone} className="shrink-0">
          {statusBadge.label}
        </ProChip>
      </div>

      <p className="text-xs leading-relaxed text-muted">{payload.description}</p>

      {fields.length > 0 ? (
        <dl className="grid grid-cols-1 gap-x-3 gap-y-2 rounded-md border border-separator bg-surface-secondary p-2.5 sm:grid-cols-2">
          {fields.map((field, index) => (
            <div key={`${field.label}-${String(index)}`} className="min-w-0">
              <dt className="text-xs text-muted">{field.label}</dt>
              <dd className="mt-0.5 text-xs font-medium break-words text-foreground">{field.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      {remainingText !== null ? (
        <div className="flex items-center gap-1 text-xs text-muted tabular-nums">
          <Clock className="size-3 shrink-0" aria-hidden="true" />
          <span>凭证有效期：{remainingText}</span>
        </div>
      ) : null}

      {submitError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title className="text-xs">{submitError}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      {uiStatus === 'pending' ? (
        <div className="flex items-center justify-end gap-2 border-t border-separator pt-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="ai-confirmation-reject-btn"
            onPress={() => {
              onReject(card)
            }}
          >
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            variant="primary"
            data-testid="ai-confirmation-approve-btn"
            onPress={() => {
              onApprove(card)
            }}
          >
            确认执行
          </Button>
        </div>
      ) : uiStatus === 'submitting' ? (
        <div className="flex items-center justify-end gap-2 border-t border-separator pt-2 text-xs text-muted">
          <Spinner size="sm" />
          <span>提交中…</span>
        </div>
      ) : uiStatus === 'expired' ? (
        <div className="flex items-center justify-between gap-2 border-t border-separator pt-2">
          <span className="text-xs text-danger">该凭证已过期，请关闭后让 AI 重新发起</span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="ai-confirmation-close-expired-btn"
            onPress={() => {
              onReject(card)
            }}
          >
            关闭
          </Button>
        </div>
      ) : null}
    </section>
  )
}
