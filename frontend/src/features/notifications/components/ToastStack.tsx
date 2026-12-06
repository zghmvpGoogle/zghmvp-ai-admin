import { Button, CloseButton } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { Bell, ExternalLink } from 'lucide-react'
import { useEffect } from 'react'

import type { NotificationItem } from '@/api/generated/model'
import { TOAST_AUTO_DISMISS_MS, type NotificationsWorkspace } from '@/features/notifications/constants'
import { resolveNotificationLinkHref } from '@/features/notifications/link-targets'

export interface ToastStackItem {
  readonly notification: NotificationItem
  readonly expiresAtMs: number
}

export interface ToastStackProps {
  readonly workspace: NotificationsWorkspace
  readonly items: readonly ToastStackItem[]
  readonly onDismiss: (notificationId: string) => void
  readonly onOpenNotification: (notification: NotificationItem) => void
}

export function ToastStack({ workspace, items, onDismiss, onOpenNotification }: ToastStackProps) {
  const router = useRouter()

  useEffect(() => {
    if (items.length === 0) {
      return
    }
    const now = Date.now()
    let soonestDelay = TOAST_AUTO_DISMISS_MS
    const expiredIds: string[] = []
    for (const item of items) {
      const remaining = item.expiresAtMs - now
      if (remaining <= 0) {
        expiredIds.push(item.notification.id)
      } else if (remaining < soonestDelay) {
        soonestDelay = remaining
      }
    }
    if (expiredIds.length > 0) {
      const timer = globalThis.setTimeout(() => {
        for (const id of expiredIds) {
          onDismiss(id)
        }
      }, 0)
      return () => {
        globalThis.clearTimeout(timer)
      }
    }
    const timer = globalThis.setTimeout(() => {
      const currentNow = Date.now()
      for (const item of items) {
        if (item.expiresAtMs <= currentNow + 50) {
          onDismiss(item.notification.id)
        }
      }
    }, soonestDelay)
    return () => {
      globalThis.clearTimeout(timer)
    }
  }, [items, onDismiss])

  if (items.length === 0) {
    return null
  }

  return (
    <div
      role="region"
      aria-label="站内通知卡片"
      aria-live="polite"
      data-testid="notification-toast-stack"
      className="pointer-events-none fixed top-16 right-4 z-40 flex w-[360px] max-w-[calc(100vw-24px)] flex-col gap-2"
    >
      {items.map(({ notification }) => {
        const href = resolveNotificationLinkHref(notification.link, workspace)
        return (
          <div
            key={notification.id}
            data-testid={`notification-toast-${notification.id}`}
            className="pointer-events-auto flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3.5 shadow-overlay"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <span
                  aria-hidden="true"
                  className="flex size-6 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
                >
                  <Bell className="size-3.5" />
                </span>
                <p className="truncate text-sm font-semibold text-foreground">{notification.title}</p>
              </div>
              <CloseButton
                aria-label="关闭通知"
                onPress={() => {
                  onDismiss(notification.id)
                }}
              />
            </div>

            <p className="line-clamp-3 text-xs leading-5 text-muted">{notification.body}</p>

            {href ? (
              <div className="flex justify-end">
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2 text-xs text-link"
                  onPress={() => {
                    onOpenNotification(notification)
                    onDismiss(notification.id)
                    void router.navigate({ href })
                  }}
                >
                  <ExternalLink className="size-3" aria-hidden="true" />
                  立即查看
                </Button>
              </div>
            ) : null}
          </div>
        )
      })}
    </div>
  )
}
