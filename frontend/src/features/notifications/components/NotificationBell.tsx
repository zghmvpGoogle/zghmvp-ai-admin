import { Badge, Button, Popover } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowRight, Bell, CheckCheck } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import type { NotificationItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { NOTIFICATION_LEVEL_META, type NotificationsWorkspace } from '@/features/notifications/constants'
import {
  useMarkNotificationsReadMutation,
  useMyAnnouncementsQuery,
  useMyNotificationsQuery,
  useNotificationSummaryQuery,
  usePendingAnnouncementsQuery,
} from '@/features/notifications/hooks'
import { getMessagesCenterHref, resolveNotificationLinkHref } from '@/features/notifications/link-targets'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface NotificationBellProps {
  readonly workspace: NotificationsWorkspace
  readonly sessionManager?: SessionManager
}

export function NotificationBell({ workspace, sessionManager = defaultSessionManager }: NotificationBellProps) {
  const router = useRouter()
  const [isOpen, setIsOpen] = useState(false)
  const announcementAckBlocked = useStore(sessionManager.store, (state) => state.announcementAckBlocked)
  const isTenant = workspace === 'tenant'

  const pendingQuery = usePendingAnnouncementsQuery(sessionManager, { enabled: isTenant })
  const hasEnforcedUrgent =
    isTenant && pendingQuery.data?.status === 200 && pendingQuery.data.data.urgent_pending.some((item) => item.enforced)
  const isGateBlocked = isTenant && (announcementAckBlocked || hasEnforcedUrgent || !pendingQuery.isFetched)

  const summaryQuery = useNotificationSummaryQuery(sessionManager, { enabled: !isGateBlocked })
  const unviewedAnnouncementsQuery = useMyAnnouncementsQuery(
    { unviewed_only: true, page: 1, page_size: 1 },
    sessionManager,
    { enabled: isTenant && !isGateBlocked },
  )
  const previewNotificationsQuery = useMyNotificationsQuery(
    { status: 'unread', page: 1, page_size: 5 },
    sessionManager,
    { enabled: isOpen && !isGateBlocked },
  )

  const markReadMutation = useMarkNotificationsReadMutation()

  const notificationUnread = summaryQuery.data?.status === 200 ? summaryQuery.data.data.unread_count : 0
  const unviewedAnnouncements = isTenant
    ? isGateBlocked
      ? pendingQuery.data?.status === 200
        ? pendingQuery.data.data.urgent_pending.length
        : 0
      : unviewedAnnouncementsQuery.data?.status === 200
        ? unviewedAnnouncementsQuery.data.data.total
        : 0
    : 0
  const totalUnread = notificationUnread + unviewedAnnouncements

  const recentUnread: readonly NotificationItem[] =
    previewNotificationsQuery.data?.status === 200 ? previewNotificationsQuery.data.data.items : []

  const messagesHref = getMessagesCenterHref(workspace)
  const triggerAriaLabel = totalUnread > 0 ? `消息通知，当前有 ${formatNumber(totalUnread)} 条未读` : '消息通知'

  const handleOpenNotification = (item: NotificationItem) => {
    setIsOpen(false)
    if (item.read_at === null || item.read_at === undefined) {
      markReadMutation.mutate({ ids: [item.id], all: false })
    }
    const targetHref = resolveNotificationLinkHref(item.link, workspace)
    void router.navigate({ href: targetHref ?? messagesHref })
  }

  return (
    <Popover isOpen={isOpen} onOpenChange={setIsOpen}>
      <Badge.Anchor>
        <Button
          size="sm"
          variant="ghost"
          aria-label={triggerAriaLabel}
          data-testid="notification-bell-trigger"
          className="min-w-8 gap-1.5 px-1.5 sm:px-2.5"
        >
          <Bell className="size-4" aria-hidden="true" />
          <span className="hidden lg:inline">消息</span>
        </Button>
        {totalUnread > 0 ? (
          <Badge
            color="danger"
            size="sm"
            data-testid="notification-bell-badge"
            className="min-w-4 rounded-sm px-1 text-[11px] font-semibold tabular-nums"
          >
            {totalUnread > 99 ? '99+' : totalUnread}
          </Badge>
        ) : null}
      </Badge.Anchor>

      <Popover.Content placement="bottom end" className="w-[380px] max-w-[calc(100vw-24px)] p-0">
        <Popover.Dialog className="flex flex-col p-0">
          <div className="flex items-center justify-between gap-2 border-b border-separator px-3.5 py-2.5">
            <div className="flex items-center gap-2">
              <Popover.Heading className="text-sm font-semibold text-foreground">消息通知</Popover.Heading>
              {totalUnread > 0 ? (
                <ProChip tone="danger" className="tabular-nums">
                  {formatNumber(totalUnread)} 未读
                </ProChip>
              ) : null}
            </div>
            <div className="flex items-center gap-2">
              {notificationUnread > 0 && !isGateBlocked ? (
                <button
                  type="button"
                  disabled={markReadMutation.isPending}
                  onClick={() => {
                    markReadMutation.mutate({ all: true })
                  }}
                  className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-xs text-muted hover:bg-surface-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:opacity-50"
                >
                  <CheckCheck className="size-3" aria-hidden="true" />
                  <span>全部已读</span>
                </button>
              ) : null}
              <button
                type="button"
                data-testid="notification-bell-open-center"
                onClick={() => {
                  setIsOpen(false)
                  void router.navigate({ href: messagesHref })
                }}
                className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-xs font-medium text-link hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
              >
                <span>消息中心</span>
                <ArrowRight className="size-3" aria-hidden="true" />
              </button>
            </div>
          </div>

          {isTenant && unviewedAnnouncements > 0 ? (
            <button
              type="button"
              onClick={() => {
                setIsOpen(false)
                void router.navigate({ href: getMessagesCenterHref(workspace, 'announcements') })
              }}
              className="flex items-center justify-between border-b border-separator bg-accent-soft px-3.5 py-2 text-left text-xs text-accent-soft-foreground transition-colors hover:bg-accent-soft-hover focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent motion-reduce:transition-none"
            >
              <span className="font-medium tabular-nums">您有 {formatNumber(unviewedAnnouncements)} 条未查看公告</span>
              <span className="inline-flex items-center gap-1 text-link">
                前往查看
                <ArrowRight className="size-3" aria-hidden="true" />
              </span>
            </button>
          ) : null}

          <div className="flex max-h-80 flex-col divide-y divide-separator overflow-y-auto overscroll-contain">
            {recentUnread.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-1 px-4 py-8 text-center">
                <p className="text-xs font-medium text-foreground">暂无未读站内通知</p>
                <p className="text-xs text-muted">系统通知与审批进度将实时推送到此处</p>
              </div>
            ) : (
              recentUnread.map((item) => {
                const levelMeta = NOTIFICATION_LEVEL_META[item.level]
                return (
                  <button
                    key={item.id}
                    type="button"
                    data-testid={`notification-bell-item-${item.id}`}
                    onClick={() => {
                      handleOpenNotification(item)
                    }}
                    className="flex flex-col gap-1 px-3.5 py-2.5 text-left transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent motion-reduce:transition-none"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="line-clamp-1 text-xs font-medium text-foreground">{item.title}</span>
                      <ProChip tone={levelMeta.chipTone}>{levelMeta.shortLabel}</ProChip>
                    </div>
                    <p className="line-clamp-2 text-xs text-muted">{item.body}</p>
                    <span className="text-[11px] text-muted tabular-nums">{formatDateTimeMinute(item.created_at)}</span>
                  </button>
                )
              })
            )}
          </div>
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}
