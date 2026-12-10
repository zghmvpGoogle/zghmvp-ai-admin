import { useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useStore } from 'zustand'

import {
  AnnouncementSource,
  SessionType,
  type ListMyAnnouncementsParams,
  type ListMyNotificationsParams,
  type MarkNotificationsReadRequest,
  type UpdateNotificationPreferencesRequest,
} from '@/api/generated/model'
import {
  acknowledgeMyAnnouncement,
  dismissMyAnnouncementBanner,
  downloadMyAnnouncementAsset,
  getGetMyAnnouncementQueryKey,
  getListMyAnnouncementsQueryKey,
  getListPendingAnnouncementsQueryKey,
  listPendingAnnouncements,
  recordMyAnnouncementView,
  useGetMyAnnouncement,
  useListMyAnnouncements,
  useListPendingAnnouncements,
} from '@/api/generated/react-query/announcements/announcements'
import {
  acknowledgeMyNotification,
  dismissMyNotificationBanner,
  getGetMyNotificationPreferencesQueryKey,
  getGetMyNotificationSummaryQueryKey,
  getListMyNotificationsQueryKey,
  markMyNotificationsRead,
  updateMyNotificationPreferences,
  useGetMyNotificationPreferences,
  useGetMyNotificationSummary,
  useListMyNotifications,
} from '@/api/generated/react-query/notifications/notifications'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

function resolveScopeKey(sessionType: SessionType | undefined, tenantId: string | null): string {
  if (sessionType === SessionType.platform) {
    return 'platform'
  }
  return tenantId ?? 'none'
}

export function useNotificationSummaryQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const scopeKey = resolveScopeKey(sessionType, tenantId)
  const isWorkspaceReady =
    sessionType === SessionType.platform || (sessionType === SessionType.tenant && tenantId !== null)

  return useGetMyNotificationSummary({
    query: {
      queryKey: withTenantQueryKey(getGetMyNotificationSummaryQueryKey(), scopeKey),
      enabled: (options?.enabled ?? true) && isWorkspaceReady,
      retry: false,
    },
  })
}

export function useMyNotificationsQuery(
  params?: ListMyNotificationsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const scopeKey = resolveScopeKey(sessionType, tenantId)
  const isWorkspaceReady =
    sessionType === SessionType.platform || (sessionType === SessionType.tenant && tenantId !== null)

  return useListMyNotifications(params, {
    query: {
      queryKey: withTenantQueryKey(getListMyNotificationsQueryKey(params), scopeKey),
      enabled: (options?.enabled ?? true) && isWorkspaceReady,
      retry: false,
    },
  })
}

export function usePendingAnnouncementsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const isTenantReady = sessionType === SessionType.tenant && tenantId !== null && !isSupportSession

  return useListPendingAnnouncements({
    query: {
      queryKey: withTenantQueryKey(getListPendingAnnouncementsQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && isTenantReady,
      retry: false,
    },
  })
}

/**
 * 进入租户工作区前先经白名单接口取得待处理公告（#237），使首屏渲染时即可判定强制公告门禁，页面不必等待一次往返。
 * 已有缓存时不重复请求；请求失败时错误留在待处理公告查询里，与布局内的查询失败一样按未知门禁态处理。
 */
export async function prefetchAnnouncementGate(
  sessionManager: SessionManager,
  queryClient: QueryClient,
): Promise<void> {
  const session = sessionManager.store.getState().session
  const tenantId = session?.session_type === SessionType.tenant ? (session.tenant?.tenant_id ?? null) : null
  if (session == null || tenantId === null || session.support != null || session.password_change_required) {
    return
  }
  await queryClient
    .query({
      queryKey: withTenantQueryKey(getListPendingAnnouncementsQueryKey(), tenantId),
      queryFn: ({ signal }) => listPendingAnnouncements({ signal }),
      staleTime: 'static',
      retry: false,
    })
    .catch(() => undefined)
}

/** 强制公告门禁态：`checking` 表示尚未经白名单接口取得待处理公告。 */
export type AnnouncementGateState = 'open' | 'blocked' | 'checking'

/**
 * 当前会话的强制公告门禁态（#237）。
 *
 * 门禁约束的租户工作会话（非排障、无需改密）以待处理公告（白名单接口）为准：存在强制公告或已处于门禁态为 `blocked`，
 * 尚未取得为 `checking`，非白名单请求应等到 `open` 再发出，避免在得知门禁前发出注定被拒为 403 `ANNOUNCEMENT_ACK_REQUIRED`
 * 的请求。取得失败按放行处理，与请求客户端统一拦截 403 的兜底一致。其他会话只看门禁态。
 */
export function useAnnouncementGateState(
  sessionManager: SessionManager = defaultSessionManager,
): AnnouncementGateState {
  const announcementAckBlocked = useStore(sessionManager.store, (state) => state.announcementAckBlocked)
  const isGatedSession = useStore(sessionManager.store, (state) => {
    const session = state.session
    return (
      session?.session_type === SessionType.tenant &&
      session.tenant?.tenant_id != null &&
      session.support == null &&
      !session.password_change_required
    )
  })
  const pendingQuery = usePendingAnnouncementsQuery(sessionManager, { enabled: isGatedSession })
  if (announcementAckBlocked) {
    return 'blocked'
  }
  if (!isGatedSession) {
    return 'open'
  }
  if (pendingQuery.data?.status === 200 && pendingQuery.data.data.urgent_pending.some((item) => item.enforced)) {
    return 'blocked'
  }
  return pendingQuery.isFetched ? 'open' : 'checking'
}

/**
 * SSE 驱动的非白名单补拉，先经白名单接口核对强制公告门禁（#237）。
 *
 * 服务端在强制公告收件记录提交后立即开启门禁，但 `announcement.changed` 与其他事件（本人任务的 `task.updated`、
 * `notification.changed` 等）各自投递、到达顺序不定。其他事件先到时，会话存储仍是放行态，直接补拉会被拒为
 * 403 `ANNOUNCEMENT_ACK_REQUIRED`。因此先重新请求待处理公告（白名单接口，结果写回待处理公告查询缓存）：
 * 存在强制公告则转入门禁态并放弃补拉；核对失败、会话已切换或已处于门禁态也放弃补拉，
 * 由门禁解除或 SSE 重连后的补拉兜底。门禁只约束非排障的租户工作会话，其他会话直接补拉。
 */
export async function runAfterAnnouncementGateCheck(
  sessionManager: SessionManager,
  queryClient: QueryClient,
  refetchGated: () => void,
): Promise<void> {
  const state = sessionManager.store.getState()
  const session = state.session
  const tenantId = session?.session_type === SessionType.tenant ? (session.tenant?.tenant_id ?? null) : null
  if (session == null || tenantId === null || session.support != null || session.password_change_required) {
    refetchGated()
    return
  }
  if (state.announcementAckBlocked) {
    return
  }
  const originEpoch = state.sessionVersion
  // 必须是事件到达之后新发出的请求：复用事件之前已在途的待处理公告请求，可能拿到门禁生效前的结果
  let response: Awaited<ReturnType<typeof listPendingAnnouncements>>
  try {
    response = await listPendingAnnouncements()
  } catch {
    return
  }
  const after = sessionManager.store.getState()
  if (after.sessionVersion !== originEpoch || after.announcementAckBlocked || response.status !== 200) {
    return
  }
  queryClient.setQueryData(withTenantQueryKey(getListPendingAnnouncementsQueryKey(), tenantId), response)
  if (response.data.urgent_pending.some((item) => item.enforced)) {
    after.setAnnouncementAckBlocked(true)
    return
  }
  refetchGated()
}

export function useMyAnnouncementsQuery(
  params?: ListMyAnnouncementsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const isTenantReady = sessionType === SessionType.tenant && tenantId !== null && !isSupportSession

  return useListMyAnnouncements(params, {
    query: {
      queryKey: withTenantQueryKey(getListMyAnnouncementsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && isTenantReady,
      retry: false,
    },
  })
}

export function useMyAnnouncementDetailQuery(
  source: AnnouncementSource | null,
  versionId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const effectiveSource = source ?? AnnouncementSource.tenant
  const effectiveVersionId = versionId ?? ''
  const isReady = sessionType === SessionType.tenant && tenantId !== null && source !== null && Boolean(versionId)

  return useGetMyAnnouncement(effectiveSource, effectiveVersionId, {
    query: {
      queryKey: withTenantQueryKey(getGetMyAnnouncementQueryKey(effectiveSource, effectiveVersionId), tenantId),
      enabled: (options?.enabled ?? true) && isReady,
      retry: false,
    },
  })
}

export function useNotificationPreferencesQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const isSupportSession = useStore(sessionManager.store, (state) => state.session?.support != null)
  const isTenantReady = sessionType === SessionType.tenant && tenantId !== null && !isSupportSession

  return useGetMyNotificationPreferences({
    query: {
      queryKey: withTenantQueryKey(getGetMyNotificationPreferencesQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && isTenantReady,
      retry: false,
    },
  })
}

export function useMarkNotificationsReadMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['markMyNotificationsRead'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getGetMyNotificationSummaryQueryKey() })
      await queryClient.cancelQueries({ queryKey: getListMyNotificationsQueryKey() })
    },
    mutationFn: (payload: MarkNotificationsReadRequest) => markMyNotificationsRead(payload),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getGetMyNotificationSummaryQueryKey() }),
        queryClient.invalidateQueries({ queryKey: getListMyNotificationsQueryKey() }),
      ])
    },
  })
}

export function useAcknowledgeNotificationMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['acknowledgeMyNotification'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getGetMyNotificationSummaryQueryKey() })
      await queryClient.cancelQueries({ queryKey: getListMyNotificationsQueryKey() })
    },
    mutationFn: (notificationId: string) => acknowledgeMyNotification(notificationId),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getGetMyNotificationSummaryQueryKey() }),
        queryClient.invalidateQueries({ queryKey: getListMyNotificationsQueryKey() }),
      ])
    },
  })
}

export function useDismissNotificationBannerMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['dismissMyNotificationBanner'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getGetMyNotificationSummaryQueryKey() })
      await queryClient.cancelQueries({ queryKey: getListMyNotificationsQueryKey() })
    },
    mutationFn: (notificationId: string) => dismissMyNotificationBanner(notificationId),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getGetMyNotificationSummaryQueryKey() }),
        queryClient.invalidateQueries({ queryKey: getListMyNotificationsQueryKey() }),
      ])
    },
  })
}

export function useUpdateNotificationPreferencesMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['updateMyNotificationPreferences'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getGetMyNotificationPreferencesQueryKey() })
    },
    mutationFn: (payload: UpdateNotificationPreferencesRequest) => updateMyNotificationPreferences(payload),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: getGetMyNotificationPreferencesQueryKey() })
    },
  })
}

export function useRecordAnnouncementViewMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['recordMyAnnouncementView'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    },
    mutationFn: ({ source, versionId }: { source: AnnouncementSource; versionId: string }) =>
      recordMyAnnouncementView(source, versionId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: getListMyAnnouncementsQueryKey() })
    },
  })
}

export function useAcknowledgeAnnouncementMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['acknowledgeMyAnnouncement'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    },
    mutationFn: ({ source, versionId }: { source: AnnouncementSource; versionId: string }) =>
      acknowledgeMyAnnouncement(source, versionId),
    onSuccess: async () => {
      // 先仅失效白名单内 pending 查询；门禁解除后 ReminderHost 会自动补拉非白名单列表，避免多条强制公告依次确认时触发 403
      await queryClient.invalidateQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    },
  })
}

export function useDismissAnnouncementBannerMutation() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ['dismissMyAnnouncementBanner'] as const,
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey: getListPendingAnnouncementsQueryKey() })
    },
    mutationFn: ({ source, versionId }: { source: AnnouncementSource; versionId: string }) =>
      dismissMyAnnouncementBanner(source, versionId),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: getListPendingAnnouncementsQueryKey() }),
        queryClient.invalidateQueries({ queryKey: getListMyAnnouncementsQueryKey() }),
      ])
    },
  })
}

export async function fetchMyAnnouncementAssetBlob(
  source: AnnouncementSource,
  versionId: string,
  fileId: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await downloadMyAnnouncementAsset(source, versionId, fileId, { signal })
  if (response.status !== 200) {
    throw new Error('加载公告素材失败')
  }
  return response.data
}

export {
  getGetMyAnnouncementQueryKey,
  getGetMyNotificationPreferencesQueryKey,
  getGetMyNotificationSummaryQueryKey,
  getListMyAnnouncementsQueryKey,
  getListMyNotificationsQueryKey,
  getListPendingAnnouncementsQueryKey,
}
