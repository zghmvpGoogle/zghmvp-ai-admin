import { Button, Modal } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { BellRing, ExternalLink } from 'lucide-react'
import { useMemo } from 'react'

import type { AnnouncementSource, MyAnnouncementItem, NotificationItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { ANNOUNCEMENT_SOURCE_LABELS, type NotificationsWorkspace } from '@/features/notifications/constants'
import { getAnnouncementReadHref, resolveNotificationLinkHref } from '@/features/notifications/link-targets'
import { formatDateTime } from '@/lib/format'

export interface ImportantDialogProps {
  readonly workspace: NotificationsWorkspace
  readonly announcements: readonly MyAnnouncementItem[]
  readonly notifications: readonly NotificationItem[]
  readonly isSuppressed: boolean
  readonly onCloseAnnouncement: (source: AnnouncementSource, versionId: string) => void
  readonly onCloseNotification: (notificationId: string) => void
}

type ImportantItem =
  | { readonly kind: 'announcement'; readonly key: string; readonly item: MyAnnouncementItem }
  | { readonly kind: 'notification'; readonly key: string; readonly item: NotificationItem }

export function ImportantDialog({
  workspace,
  announcements,
  notifications,
  isSuppressed,
  onCloseAnnouncement,
  onCloseNotification,
}: ImportantDialogProps) {
  const router = useRouter()

  const queue = useMemo<readonly ImportantItem[]>(() => {
    const items: ImportantItem[] = []
    for (const ann of announcements) {
      items.push({ kind: 'announcement', key: `ann:${ann.source}:${ann.version_id}`, item: ann })
    }
    for (const notif of notifications) {
      items.push({ kind: 'notification', key: `notif:${notif.id}`, item: notif })
    }
    return items
  }, [announcements, notifications])

  const active = isSuppressed ? null : (queue[0] ?? null)
  if (active === null) {
    return null
  }

  const handleDismiss = () => {
    if (active.kind === 'announcement') {
      onCloseAnnouncement(active.item.source, active.item.version_id)
    } else {
      onCloseNotification(active.item.id)
    }
  }

  const targetHref =
    active.kind === 'announcement'
      ? getAnnouncementReadHref(active.item.source, active.item.version_id)
      : resolveNotificationLinkHref(active.item.link, workspace)

  return (
    <Modal.Backdrop
      isOpen
      isDismissable
      onOpenChange={(open) => {
        if (!open) {
          handleDismiss()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog
          data-testid="important-reminder-dialog"
          className="w-full max-w-[600px] rounded-lg border border-separator bg-overlay shadow-overlay"
        >
          <Modal.CloseTrigger />
          <Modal.Header className="flex flex-col gap-1.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="flex size-7 shrink-0 items-center justify-center rounded-md bg-warning-soft text-warning-soft-foreground"
                >
                  <BellRing className="size-4" />
                </span>
                <ProChip tone="warning">{active.kind === 'announcement' ? '重要公告' : '重要通知'}</ProChip>
                {active.kind === 'announcement' ? (
                  <ProChip tone="accent">{ANNOUNCEMENT_SOURCE_LABELS[active.item.source]}</ProChip>
                ) : null}
              </div>
              {queue.length > 1 ? (
                <span className="text-xs text-muted tabular-nums">剩余 {queue.length} 条</span>
              ) : null}
            </div>
            <Modal.Heading className="text-base font-semibold text-foreground">{active.item.title}</Modal.Heading>
            <p className="text-xs text-muted tabular-nums">
              {active.kind === 'announcement'
                ? `发布时间：${formatDateTime(active.item.activated_at)}`
                : `通知时间：${formatDateTime(active.item.created_at)}`}
            </p>
          </Modal.Header>

          <Modal.Body className="py-3">
            <p className="text-sm leading-relaxed whitespace-pre-wrap text-foreground">
              {active.kind === 'announcement'
                ? (active.item.summary ?? '收到一条重要公告，请点击下方按钮阅读正文详情。')
                : active.item.body}
            </p>
          </Modal.Body>

          <Modal.Footer className="flex items-center justify-end gap-2">
            {targetHref ? (
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  handleDismiss()
                  void router.navigate({ href: targetHref })
                }}
              >
                <ExternalLink className="size-3.5" aria-hidden="true" />
                查看详情
              </Button>
            ) : null}
            <Button size="sm" variant="primary" onPress={handleDismiss}>
              我知道了
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
