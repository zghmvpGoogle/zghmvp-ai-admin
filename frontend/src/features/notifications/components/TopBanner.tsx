import { Button, CloseButton } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { Megaphone } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import type { AnnouncementSource, MyAnnouncementItem, NotificationItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { ANNOUNCEMENT_SOURCE_LABELS, type NotificationsWorkspace } from '@/features/notifications/constants'
import { getAnnouncementReadHref, resolveNotificationLinkHref } from '@/features/notifications/link-targets'

export interface TopBannerProps {
  readonly workspace: NotificationsWorkspace
  readonly announcements: readonly MyAnnouncementItem[]
  readonly notifications: readonly NotificationItem[]
  readonly serverClockOffsetMs: number
  readonly onDismissAnnouncement: (source: AnnouncementSource, versionId: string) => void
  readonly onDismissNotification: (notificationId: string) => void
}

interface BannerEntry {
  readonly key: string
  readonly kind: 'announcement' | 'notification'
  readonly badge: string
  readonly title: string
  readonly summary: string | null
  readonly expiresAtMs: number | null
  readonly href: string | null
  readonly onDismiss: () => void
}

function parseMs(raw: string | null | undefined): number | null {
  if (!raw) {
    return null
  }
  const value = Date.parse(raw)
  return Number.isFinite(value) ? value : null
}

export function TopBanner({
  workspace,
  announcements,
  notifications,
  serverClockOffsetMs,
  onDismissAnnouncement,
  onDismissNotification,
}: TopBannerProps) {
  const router = useRouter()
  const [tickNowMs, setTickNowMs] = useState<number>(() => Date.now())

  const allEntries = useMemo<readonly BannerEntry[]>(() => {
    const list: BannerEntry[] = []
    for (const ann of announcements) {
      list.push({
        key: `banner-ann:${ann.source}:${ann.version_id}`,
        kind: 'announcement',
        badge: ANNOUNCEMENT_SOURCE_LABELS[ann.source],
        title: ann.title,
        summary: ann.summary ?? null,
        expiresAtMs: parseMs(ann.expires_at),
        href: getAnnouncementReadHref(ann.source, ann.version_id),
        onDismiss: () => {
          onDismissAnnouncement(ann.source, ann.version_id)
        },
      })
    }
    for (const notif of notifications) {
      list.push({
        key: `banner-notif:${notif.id}`,
        kind: 'notification',
        badge: '横幅提醒',
        title: notif.title,
        summary: notif.body,
        expiresAtMs: parseMs(notif.expires_at),
        href: resolveNotificationLinkHref(notif.link, workspace),
        onDismiss: () => {
          onDismissNotification(notif.id)
        },
      })
    }
    return list
  }, [announcements, notifications, onDismissAnnouncement, onDismissNotification, workspace])

  const calibratedNowMs = tickNowMs + serverClockOffsetMs

  const visibleEntries = useMemo(
    () => allEntries.filter((entry) => entry.expiresAtMs === null || entry.expiresAtMs > calibratedNowMs),
    [allEntries, calibratedNowMs],
  )

  // 自动按最近到期时间触发定时器，到期后立即隐藏横幅
  useEffect(() => {
    let soonestDelayMs: number | null = null
    for (const entry of visibleEntries) {
      if (entry.expiresAtMs !== null) {
        const delay = entry.expiresAtMs - (Date.now() + serverClockOffsetMs)
        if (delay <= 0) {
          soonestDelayMs = 10
          break
        }
        if (soonestDelayMs === null || delay < soonestDelayMs) {
          soonestDelayMs = delay
        }
      }
    }
    if (soonestDelayMs === null) {
      return
    }
    const clampedDelay = Math.min(Math.max(10, soonestDelayMs + 25), 2_147_483_647)
    const timer = globalThis.setTimeout(() => {
      setTickNowMs(Date.now())
    }, clampedDelay)
    return () => {
      globalThis.clearTimeout(timer)
    }
  }, [serverClockOffsetMs, visibleEntries])

  if (visibleEntries.length === 0) {
    return null
  }

  return (
    <div
      role="region"
      aria-label="顶部横幅提醒"
      data-testid="reminder-top-banner"
      className="flex flex-col border-b border-accent-border bg-accent-soft text-accent-soft-foreground"
    >
      {visibleEntries.map((entry) => (
        <div
          key={entry.key}
          data-testid={`top-banner-item-${entry.key}`}
          className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Megaphone className="size-3.5 shrink-0" aria-hidden="true" />
            <ProChip tone="accent">{entry.badge}</ProChip>
            <span className="truncate font-medium text-foreground">{entry.title}</span>
            {entry.summary ? <span className="hidden truncate text-muted md:inline">{entry.summary}</span> : null}
          </div>

          <div className="flex shrink-0 items-center gap-2">
            {entry.href ? (
              <Button
                size="sm"
                variant="ghost"
                className="h-6 px-2 text-xs text-link"
                onPress={() => {
                  const target = entry.href
                  if (target) {
                    void router.navigate({ href: target })
                  }
                }}
              >
                查看详情
              </Button>
            ) : null}
            <CloseButton aria-label={`收起横幅：${entry.title}`} onPress={entry.onDismiss} />
          </div>
        </div>
      ))}
    </div>
  )
}
