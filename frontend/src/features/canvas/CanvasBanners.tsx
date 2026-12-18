import { Button } from '@heroui/react'
import type { CanvasItem, NodeStatus, Plan } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { nodeDisplayName, type Step } from './model'
import { listOocFallbackNodes } from './oocBoundary'
import type { Catalogue } from './schema'

interface CanvasEntryNotice {
  message: string
  actionLabel?: string
  onAction?: () => void
  onDismiss: () => void
}

interface CanvasBannersProps {
  executionWarning?: string
  entryNotice?: CanvasEntryNotice
  conflict: boolean
  draftError: string
  draftConflictError: boolean
  validationError: string
  draftReady: boolean
  draftUnavailable: boolean
  corruptedMessage: string
  pendingDraft?: { unavailable?: boolean }
  saved?: CanvasItem
  dirty: boolean
  busy: boolean
  error?: string
  errorAction?: { label: string; onAction: () => void }
  hasModal: boolean
  failed?: NodeStatus
  pending: Step[]
  author: boolean
  plan: Plan
  specs: Catalogue
  onRetrySync: () => void
  onReopen: () => void
  onBackToHub?: () => void
  onSaveAsNew?: () => void
  onDiscard: () => void
  onRestorePendingDraft: () => void
  onLocateNode: (nodeId: string) => void
  onInspectPendingPython: (node: Step) => void
}

export function CanvasBanners({
  executionWarning,
  entryNotice,
  conflict,
  draftError,
  draftConflictError,
  validationError,
  draftReady,
  draftUnavailable,
  corruptedMessage,
  pendingDraft,
  saved,
  dirty,
  busy,
  error,
  errorAction,
  hasModal,
  failed,
  pending,
  author,
  plan,
  specs,
  onRetrySync,
  onReopen,
  onBackToHub,
  onSaveAsNew,
  onDiscard,
  onRestorePendingDraft,
  onLocateNode,
  onInspectPendingPython,
}: CanvasBannersProps) {
  const showDraftUnavailable = draftUnavailable && draftReady && !corruptedMessage
  const oocFallbacks = listOocFallbackNodes(plan, specs)
  const hasAlerts = Boolean(
    executionWarning ||
    entryNotice ||
    conflict ||
    draftError ||
    validationError ||
    (pendingDraft && !corruptedMessage) ||
    showDraftUnavailable ||
    (error && !hasModal) ||
    pending.length > 0 ||
    oocFallbacks.length > 0,
  )

  if (!hasAlerts) return null

  return (
    <div
      role="region"
      aria-label="画布状态"
      className="grid max-h-28 shrink-0 gap-1 overflow-y-auto overscroll-contain border-b border-separator bg-surface-secondary/50 px-3 py-1.5 text-xs"
    >
      {executionWarning && (
        <p role="alert" className="rounded-sm bg-warning-soft px-2.5 py-1 text-warning-soft-foreground">
          {executionWarning}
        </p>
      )}
      {entryNotice && (
        <div
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-sm bg-accent-soft px-2.5 py-1 text-accent-soft-foreground"
        >
          <span>{entryNotice.message}</span>
          {entryNotice.actionLabel && entryNotice.onAction && (
            <Button
              size="sm"
              variant="outline"
              className="h-6 px-2 text-xs"
              isDisabled={busy}
              onPress={entryNotice.onAction}
            >
              {entryNotice.actionLabel}
            </Button>
          )}
          <Button size="sm" variant="ghost" className="h-6 px-2 text-xs" onPress={entryNotice.onDismiss}>
            知道了
          </Button>
        </div>
      )}
      {(conflict || draftError || validationError) && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-sm bg-warning-soft px-2.5 py-1 text-warning-soft-foreground"
        >
          <span>
            {conflict ? '正式画布或数据集已更新。已保留原草稿，不能覆盖新版本。' : draftError || validationError}
          </span>
          {draftError && !draftConflictError && (
            <Button size="sm" variant="outline" className="h-6 px-2 text-xs" onPress={onRetrySync}>
              重试同步
            </Button>
          )}
          <Button size="sm" variant="outline" className="h-6 px-2 text-xs" onPress={onReopen}>
            重新打开
          </Button>
          {draftError && !draftReady && onBackToHub && (
            <Button
              size="sm"
              variant="secondary"
              className="h-6 px-2 text-xs"
              data-testid="stale-canvas-back-to-hub-btn"
              onPress={onBackToHub}
            >
              返回画布中心
            </Button>
          )}
          {(conflict || draftConflictError) && onSaveAsNew && (
            <Button size="sm" variant="secondary" className="h-6 px-2 text-xs" isDisabled={busy} onPress={onSaveAsNew}>
              另存为新画布
            </Button>
          )}
          {draftConflictError && draftReady && (
            <Button size="sm" variant="outline" className="h-6 px-2 text-xs" onPress={onDiscard}>
              丢弃个人草稿
            </Button>
          )}
        </div>
      )}
      {pendingDraft && !corruptedMessage && (
        <div
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-sm bg-accent-soft px-2.5 py-1 text-accent-soft-foreground"
        >
          <span>
            {pendingDraft.unavailable
              ? '当前查看正式版本。检测到一份已失效的个人草稿，丢弃不会影响正式版本。'
              : '当前运行并查看正式版本。检测到您有一份未恢复的个人草稿（恢复后将暂停实时协同，待您主动选择是否共享给其他成员）。'}
          </span>
          {!pendingDraft.unavailable && (
            <Button
              size="sm"
              variant="outline"
              className="h-6 px-2 text-xs"
              isDisabled={busy}
              onPress={onRestorePendingDraft}
            >
              恢复个人草稿
            </Button>
          )}
          <Button size="sm" variant="ghost" className="h-6 px-2 text-xs" isDisabled={busy} onPress={onDiscard}>
            丢弃个人草稿
          </Button>
        </div>
      )}
      {showDraftUnavailable && (
        <div
          role="alert"
          data-testid="residual-draft-unavailable-banner"
          className="flex flex-wrap items-center gap-2 rounded-sm bg-warning-soft px-2.5 py-1 text-warning-soft-foreground"
        >
          <span>
            个人草稿依赖的数据集或权限已不可用（含降权前残留个人草稿）。
            {saved ? '当前显示正式版本。丢弃草稿不会修改正式版本。' : '丢弃草稿后可重新创建画布。'}
          </span>
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-xs"
            data-testid="discard-residual-draft-btn"
            isDisabled={busy}
            onPress={onDiscard}
          >
            {!saved ? '丢弃草稿并重新开始' : '丢弃个人草稿'}
          </Button>
        </div>
      )}
      {error && !hasModal && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-sm bg-danger-soft px-2.5 py-1 text-danger-soft-foreground"
        >
          <span>{error}</span>
          {errorAction && (
            <Button
              size="sm"
              variant="outline"
              className="h-6 px-2 text-xs"
              isDisabled={busy}
              onPress={errorAction.onAction}
            >
              {errorAction.label}
            </Button>
          )}
          {failed && (
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-2 text-xs"
              onPress={() => {
                onLocateNode(failed.node_id)
              }}
            >
              查看失败节点 · {nodeDisplayName(plan, failed.node_id, specs)}
            </Button>
          )}
        </div>
      )}
      {pending.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 rounded-sm bg-warning-soft px-2.5 py-1 text-warning-soft-foreground">
          <span>Python 代码待确认，画布暂不能运行。</span>
          {pending.map((n) => (
            <Button
              key={n.id}
              size="sm"
              variant="outline"
              className="h-6 px-2 text-xs"
              onPress={() => {
                onInspectPendingPython(n)
              }}
            >
              {author && saved?.can_edit && !dirty ? '核对并确认' : '查看代码'} · {nodeDisplayName(plan, n.id, specs)}
            </Button>
          ))}
        </div>
      )}
      {oocFallbacks.length > 0 && (
        <div
          role="status"
          data-testid="ooc-fallback-notice"
          className="flex flex-wrap items-center gap-1.5 rounded-sm border border-separator/70 bg-surface px-2.5 py-1 text-muted"
        >
          <span>内存模式提示：以下节点仅支持内存执行，大数据集运行时将自动回落内存模式</span>
          {oocFallbacks.slice(0, 3).map((item) => {
            const display =
              item.reason === 'regex'
                ? `${item.label}（Unicode/扩展正则）`
                : item.reason === 'join_mode'
                  ? `${item.label}（模糊/时间邻近关联）`
                  : item.label
            return (
              <Button
                key={item.id}
                size="sm"
                variant="outline"
                className="h-6 px-2 text-xs text-foreground"
                aria-label={`定位仅内存执行节点：${display}`}
                onPress={() => {
                  onLocateNode(item.id)
                }}
              >
                {display}
              </Button>
            )
          })}
          {oocFallbacks.length > 3 && (
            <span className="tabular-nums">等 {formatNumber(oocFallbacks.length)} 个节点</span>
          )}
        </div>
      )}
    </div>
  )
}
