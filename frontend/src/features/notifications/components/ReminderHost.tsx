import { useQueryClient } from '@tanstack/react-query'
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnnouncementChangeType,
  NotificationChangeReason,
  NotificationLevel,
  SessionType,
  type AnnouncementSource,
  type MyAnnouncementItem,
  type NotificationItem,
} from '@/api/generated/model'
import { listMyNotifications } from '@/api/generated/react-query/notifications/notifications'
import { getListMyTasksQueryKey } from '@/api/generated/react-query/tasks/tasks'
import { ImportantDialog } from '@/features/notifications/components/ImportantDialog'
import { ToastStack, type ToastStackItem } from '@/features/notifications/components/ToastStack'
import { TopBanner } from '@/features/notifications/components/TopBanner'
import { UrgentOverlayLoadingFallback } from '@/features/notifications/components/UrgentOverlayLoadingFallback'
import { TOAST_AUTO_DISMISS_MS, type NotificationsWorkspace } from '@/features/notifications/constants'
import {
  getGetMyNotificationSummaryQueryKey,
  getListMyAnnouncementsQueryKey,
  getListMyNotificationsQueryKey,
  getListPendingAnnouncementsQueryKey,
  useDismissAnnouncementBannerMutation,
  useDismissNotificationBannerMutation,
  useMarkNotificationsReadMutation,
  useNotificationSummaryQuery,
  usePendingAnnouncementsQuery,
  useRecordAnnouncementViewMutation,
} from '@/features/notifications/hooks'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

export interface ReminderHostProps {
  readonly workspace: NotificationsWorkspace
  readonly sessionManager?: SessionManager
}

function annKey(source: AnnouncementSource, versionId: string): string {
  return `${source}:${versionId}`
}

const EMPTY_STRING_SET: ReadonlySet<string> = new Set()

const LazyUrgentOverlay = lazy(() =>
  import('@/features/notifications/components/UrgentOverlay').then((mod) => ({
    default: mod.UrgentOverlay,
  })),
)

export function ReminderHost({ workspace, sessionManager = defaultSessionManager }: ReminderHostProps) {
  const queryClient = useQueryClient()
  const isTenant = workspace === 'tenant'
  const announcementAckBlocked = useStore(sessionManager.store, (state) => state.announcementAckBlocked)
  const announcementAckTriggerCount = useStore(sessionManager.store, (state) => state.announcementAckTriggerCount)

  const [removedUrgentAnnState, setRemovedUrgentAnnState] = useState<{
    readonly trigger: number
    readonly keys: ReadonlySet<string>
  }>(() => ({ trigger: 0, keys: EMPTY_STRING_SET }))
  const [removedUrgentNotifIds, setRemovedUrgentNotifIds] = useState<ReadonlySet<string>>(() => new Set())
  const [dismissedImportantKeys, setDismissedImportantKeys] = useState<ReadonlySet<string>>(() => new Set())
  const [dismissedBannerKeys, setDismissedBannerKeys] = useState<ReadonlySet<string>>(() => new Set())
  const [toastItems, setToastItems] = useState<readonly ToastStackItem[]>([])

  const seenToastNotificationIdsRef = useRef<Set<string>>(new Set())

  const removedUrgentAnnKeys =
    removedUrgentAnnState.trigger === announcementAckTriggerCount ? removedUrgentAnnState.keys : EMPTY_STRING_SET

  const addRemovedUrgentAnnKey = useCallback(
    (key: string) => {
      setRemovedUrgentAnnState((prev) => {
        const base = prev.trigger === announcementAckTriggerCount ? prev.keys : EMPTY_STRING_SET
        const next = new Set(base)
        next.add(key)
        return { trigger: announcementAckTriggerCount, keys: next }
      })
    },
    [announcementAckTriggerCount],
  )

  const deleteRemovedUrgentAnnKey = useCallback(
    (key: string) => {
      setRemovedUrgentAnnState((prev) => {
        if (prev.trigger !== announcementAckTriggerCount || !prev.keys.has(key)) {
          return prev
        }
        const next = new Set(prev.keys)
        next.delete(key)
        return { trigger: announcementAckTriggerCount, keys: next }
      })
    },
    [announcementAckTriggerCount],
  )

  const pendingAnnouncementsQuery = usePendingAnnouncementsQuery(sessionManager, { enabled: isTenant })
  const pendingData = pendingAnnouncementsQuery.data?.status === 200 ? pendingAnnouncementsQuery.data.data : null

  const visibleUrgentAnnouncements = useMemo<readonly MyAnnouncementItem[]>(() => {
    if (!pendingData) {
      return []
    }
    return pendingData.urgent_pending.filter((item) => !removedUrgentAnnKeys.has(annKey(item.source, item.version_id)))
  }, [pendingData, removedUrgentAnnKeys])

  const hasEnforcedUrgent = useMemo(
    () => visibleUrgentAnnouncements.some((item) => item.enforced),
    [visibleUrgentAnnouncements],
  )

  // 同步服务端强制门禁状态到会话存储，并在门禁从“拦截”解除为“放行”时补拉非白名单消息与公告列表
  const wasBlockedRef = useRef<boolean>(false)
  useEffect(() => {
    if (!isTenant) {
      if (sessionManager.store.getState().announcementAckBlocked) {
        sessionManager.store.getState().setAnnouncementAckBlocked(false)
      }
      wasBlockedRef.current = false
      return
    }
    if (pendingAnnouncementsQuery.isSuccess && pendingAnnouncementsQuery.data.status === 200) {
      const prevBlocked = wasBlockedRef.current
      wasBlockedRef.current = hasEnforcedUrgent
      if (sessionManager.store.getState().announcementAckBlocked !== hasEnforcedUrgent) {
        sessionManager.store.getState().setAnnouncementAckBlocked(hasEnforcedUrgent)
      }
      if (prevBlocked && !hasEnforcedUrgent) {
        void queryClient.invalidateQueries({ queryKey: getListMyAnnouncementsQueryKey() })
        void queryClient.invalidateQueries({ queryKey: getGetMyNotificationSummaryQueryKey() })
        void queryClient.invalidateQueries({ queryKey: getListMyNotificationsQueryKey() })
        void queryClient.invalidateQueries({ queryKey: getListMyTasksQueryKey() })
      }
    }
  }, [
    hasEnforcedUrgent,
    isTenant,
    pendingAnnouncementsQuery.data?.status,
    pendingAnnouncementsQuery.isSuccess,
    queryClient,
    sessionManager,
  ])

  const pendingServerNow = pendingData?.server_now ?? null
  const serverClockOffsetMs = useMemo(() => {
    if (!pendingServerNow || pendingAnnouncementsQuery.dataUpdatedAt <= 0) {
      return 0
    }
    const parsed = Date.parse(pendingServerNow)
    return Number.isFinite(parsed) ? parsed - pendingAnnouncementsQuery.dataUpdatedAt : 0
  }, [pendingAnnouncementsQuery.dataUpdatedAt, pendingServerNow])

  // 租户工作区等待 pendingAnnouncements 成功确认无强制公告后再拉取通知摘要，避免首屏或拉取失败时误发非白名单请求
  const isSummaryAllowed =
    !isTenant ||
    (pendingAnnouncementsQuery.isSuccess &&
      pendingAnnouncementsQuery.data.status === 200 &&
      !hasEnforcedUrgent &&
      !announcementAckBlocked)

  const summaryQuery = useNotificationSummaryQuery(sessionManager, { enabled: isSummaryAllowed })
  const summaryData = summaryQuery.data?.status === 200 ? summaryQuery.data.data : null

  const markReadMutation = useMarkNotificationsReadMutation()
  const dismissNotifBannerMutation = useDismissNotificationBannerMutation()
  const recordAnnViewMutation = useRecordAnnouncementViewMutation()
  const dismissAnnBannerMutation = useDismissAnnouncementBannerMutation()

  const invalidateNotifications = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: getGetMyNotificationSummaryQueryKey() })
    void queryClient.invalidateQueries({ queryKey: getListMyNotificationsQueryKey() })
  }, [queryClient])

  const syncTenantAnnouncementsAndGate = useCallback(
    async (alsoSyncNotifications = false) => {
      // 切换工作区期间路由异步加载未卸载旧布局时，按实时会话态与版本守卫，严禁旧回调或失败重拉误清强制门禁
      const originState = sessionManager.store.getState()
      const liveSession = originState.session
      const originEpoch = originState.sessionVersion
      const originTenantId = liveSession?.tenant?.tenant_id ?? null
      if (
        !isTenant ||
        liveSession?.session_type !== SessionType.tenant ||
        originTenantId === null ||
        liveSession.support != null
      ) {
        return
      }
      const result = await pendingAnnouncementsQuery.refetch()
      const afterState = sessionManager.store.getState()
      if (
        afterState.sessionVersion !== originEpoch ||
        afterState.session?.session_type !== SessionType.tenant ||
        afterState.session.tenant?.tenant_id !== originTenantId ||
        afterState.session.support != null ||
        result.data?.status !== 200
      ) {
        return
      }
      const stillEnforced = result.data.data.urgent_pending.some((item) => item.enforced)
      sessionManager.store.getState().setAnnouncementAckBlocked(stillEnforced)
      if (!stillEnforced) {
        void queryClient.invalidateQueries({ queryKey: getListMyAnnouncementsQueryKey() })
        void queryClient.invalidateQueries({ queryKey: getListMyTasksQueryKey() })
        if (alsoSyncNotifications) {
          invalidateNotifications()
        }
      }
    },
    [invalidateNotifications, isTenant, pendingAnnouncementsQuery, queryClient, sessionManager],
  )

  // 当请求客户端捕获到 ANNOUNCEMENT_ACK_REQUIRED 时，立即重拉待处理公告并重新挂载紧急遮罩
  useEffect(() => {
    if (!isTenant) {
      return
    }
    return sessionManager.subscribeAnnouncementAckRequired(() => {
      void queryClient.invalidateQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    })
  }, [isTenant, queryClient, sessionManager])

  const enqueueNormalToasts = useCallback(async (preferredNotificationId?: string | null) => {
    try {
      const response = await listMyNotifications({
        status: 'unread',
        level: NotificationLevel.normal,
        page: 1,
        page_size: 5,
      })
      if (response.status !== 200) {
        return
      }
      const candidates = preferredNotificationId
        ? response.data.items.filter((item) => item.id === preferredNotificationId)
        : response.data.items.slice(0, 1)
      const listToShow = candidates.length > 0 ? candidates : response.data.items.slice(0, 1)

      const now = Date.now()
      const freshItems: ToastStackItem[] = []
      for (const notif of listToShow) {
        if (!seenToastNotificationIdsRef.current.has(notif.id)) {
          seenToastNotificationIdsRef.current.add(notif.id)
          freshItems.push({
            notification: notif,
            expiresAtMs: now + TOAST_AUTO_DISMISS_MS,
          })
        }
      }
      if (freshItems.length > 0) {
        setToastItems((prev) => [...freshItems, ...prev].slice(0, 4))
      }
    } catch {
      // 瞬态失败（如强制公告拦截期或会话切换）静默忽略，消息中心仍可补拉
    }
  }, [])

  // 订阅 SSE: notification.changed
  useSseEvent(
    'notification.changed',
    (event) => {
      if (event.data.reason === NotificationChangeReason.acknowledged && event.data.notification_id) {
        const ackId = event.data.notification_id
        setRemovedUrgentNotifIds((prev) => {
          const next = new Set(prev)
          next.add(ackId)
          return next
        })
      }
      if (
        isTenant &&
        (sessionManager.store.getState().announcementAckBlocked ||
          queryClient.isFetching({ queryKey: getListPendingAnnouncementsQueryKey() }) > 0)
      ) {
        // 强制公告门禁期间（或待处理公告重校验在途）暂不拉取非白名单通知接口，待校验放行或解除后自动补拉
        return
      }
      invalidateNotifications()
      if (event.data.reason === NotificationChangeReason.created && event.data.level === NotificationLevel.normal) {
        void enqueueNormalToasts(event.data.notification_id)
      }
    },
    { client: sessionManager.sseClient },
  )

  // 订阅 SSE: announcement.changed
  useSseEvent(
    'announcement.changed',
    (event) => {
      if (!isTenant) {
        return
      }
      const key = annKey(event.data.source, event.data.version_id)
      if (
        event.data.change === AnnouncementChangeType.revoked ||
        event.data.change === AnnouncementChangeType.superseded
      ) {
        addRemovedUrgentAnnKey(key)
      } else {
        deleteRemovedUrgentAnnKey(key)
        setDismissedImportantKeys((prev) => {
          if (!prev.has(key)) {
            return prev
          }
          const next = new Set(prev)
          next.delete(key)
          return next
        })
      }
      void syncTenantAnnouncementsAndGate(event.data.change === AnnouncementChangeType.revoked)
    },
    { enabled: isTenant, client: sessionManager.sseClient },
  )

  // 订阅 SSE: announcement.acknowledged（多标签页与多设备即时解除紧急遮罩）
  useSseEvent(
    'announcement.acknowledged',
    (event) => {
      if (!isTenant) {
        return
      }
      const key = annKey(event.data.source, event.data.version_id)
      addRemovedUrgentAnnKey(key)
      void syncTenantAnnouncementsAndGate(true)
    },
    { enabled: isTenant, client: sessionManager.sseClient },
  )

  // 订阅 SSE ready 重连补拉
  useSseResync(
    () => {
      const liveSession = sessionManager.store.getState().session
      if (isTenant) {
        if (
          liveSession?.session_type === SessionType.tenant &&
          liveSession.tenant?.tenant_id != null &&
          liveSession.support == null
        ) {
          void syncTenantAnnouncementsAndGate(true)
        }
      } else if (liveSession?.session_type === SessionType.platform) {
        invalidateNotifications()
      }
    },
    { client: sessionManager.sseClient },
  )

  const visibleUrgentNotifications = useMemo<readonly NotificationItem[]>(() => {
    if (!summaryData) {
      return []
    }
    return summaryData.urgent_pending.filter((item) => !removedUrgentNotifIds.has(item.id))
  }, [removedUrgentNotifIds, summaryData])

  const visibleImportantAnnouncements = useMemo<readonly MyAnnouncementItem[]>(() => {
    if (!pendingData) {
      return []
    }
    return pendingData.important_unread.filter(
      (item) => !dismissedImportantKeys.has(annKey(item.source, item.version_id)),
    )
  }, [dismissedImportantKeys, pendingData])

  const visibleImportantNotifications = useMemo<readonly NotificationItem[]>(() => {
    if (!summaryData) {
      return []
    }
    return summaryData.important_unread.filter((item) => !dismissedImportantKeys.has(`notif:${item.id}`))
  }, [dismissedImportantKeys, summaryData])

  const visibleBannerAnnouncements = useMemo<readonly MyAnnouncementItem[]>(() => {
    if (!pendingData) {
      return []
    }
    return pendingData.active_banners.filter((item) => !dismissedBannerKeys.has(annKey(item.source, item.version_id)))
  }, [dismissedBannerKeys, pendingData])

  const visibleBannerNotifications = useMemo<readonly NotificationItem[]>(() => {
    if (!summaryData) {
      return []
    }
    return summaryData.active_banners.filter((item) => !dismissedBannerKeys.has(`notif:${item.id}`))
  }, [dismissedBannerKeys, summaryData])

  const hasUrgentOverlay = visibleUrgentAnnouncements.length > 0 || visibleUrgentNotifications.length > 0

  const handleAnnouncementAcknowledged = useCallback(
    (source: AnnouncementSource, versionId: string) => {
      addRemovedUrgentAnnKey(annKey(source, versionId))
      void syncTenantAnnouncementsAndGate(true)
    },
    [addRemovedUrgentAnnKey, syncTenantAnnouncementsAndGate],
  )

  const handleAnnouncementStateGone = useCallback(
    (source: AnnouncementSource, versionId: string) => {
      addRemovedUrgentAnnKey(annKey(source, versionId))
      void syncTenantAnnouncementsAndGate(true)
    },
    [addRemovedUrgentAnnKey, syncTenantAnnouncementsAndGate],
  )

  const handleNotificationAcknowledged = useCallback(
    (notificationId: string) => {
      setRemovedUrgentNotifIds((prev) => {
        const next = new Set(prev)
        next.add(notificationId)
        return next
      })
      invalidateNotifications()
    },
    [invalidateNotifications],
  )

  const handleCloseImportantAnnouncement = useCallback(
    (source: AnnouncementSource, versionId: string) => {
      const key = annKey(source, versionId)
      setDismissedImportantKeys((prev) => {
        const next = new Set(prev)
        next.add(key)
        return next
      })
      recordAnnViewMutation.mutate({ source, versionId })
    },
    [recordAnnViewMutation],
  )

  const handleCloseImportantNotification = useCallback(
    (notificationId: string) => {
      setDismissedImportantKeys((prev) => {
        const next = new Set(prev)
        next.add(`notif:${notificationId}`)
        return next
      })
      markReadMutation.mutate({ ids: [notificationId], all: false })
    },
    [markReadMutation],
  )

  const handleDismissBannerAnnouncement = useCallback(
    (source: AnnouncementSource, versionId: string) => {
      const key = annKey(source, versionId)
      setDismissedBannerKeys((prev) => {
        const next = new Set(prev)
        next.add(key)
        return next
      })
      dismissAnnBannerMutation.mutate({ source, versionId })
    },
    [dismissAnnBannerMutation],
  )

  const handleDismissBannerNotification = useCallback(
    (notificationId: string) => {
      setDismissedBannerKeys((prev) => {
        const next = new Set(prev)
        next.add(`notif:${notificationId}`)
        return next
      })
      dismissNotifBannerMutation.mutate(notificationId)
    },
    [dismissNotifBannerMutation],
  )

  const handleDismissToast = useCallback((notificationId: string) => {
    setToastItems((prev) => prev.filter((item) => item.notification.id !== notificationId))
  }, [])

  const handleOpenToastNotification = useCallback(
    (notification: NotificationItem) => {
      if (notification.read_at === null || notification.read_at === undefined) {
        markReadMutation.mutate({ ids: [notification.id], all: false })
      }
    },
    [markReadMutation],
  )

  return (
    <>
      <TopBanner
        workspace={workspace}
        announcements={visibleBannerAnnouncements}
        notifications={visibleBannerNotifications}
        serverClockOffsetMs={serverClockOffsetMs}
        onDismissAnnouncement={handleDismissBannerAnnouncement}
        onDismissNotification={handleDismissBannerNotification}
      />

      {hasUrgentOverlay ? (
        <Suspense fallback={<UrgentOverlayLoadingFallback />}>
          <LazyUrgentOverlay
            workspace={workspace}
            announcements={visibleUrgentAnnouncements}
            notifications={visibleUrgentNotifications}
            serverNow={pendingServerNow}
            sessionManager={sessionManager}
            overlayGeneration={announcementAckTriggerCount}
            onAnnouncementAcknowledged={handleAnnouncementAcknowledged}
            onAnnouncementStateGone={handleAnnouncementStateGone}
            onNotificationAcknowledged={handleNotificationAcknowledged}
          />
        </Suspense>
      ) : null}

      <ImportantDialog
        workspace={workspace}
        announcements={visibleImportantAnnouncements}
        notifications={visibleImportantNotifications}
        isSuppressed={hasUrgentOverlay}
        onCloseAnnouncement={handleCloseImportantAnnouncement}
        onCloseNotification={handleCloseImportantNotification}
      />

      <ToastStack
        workspace={workspace}
        items={toastItems}
        onDismiss={handleDismissToast}
        onOpenNotification={handleOpenToastNotification}
      />
    </>
  )
}
