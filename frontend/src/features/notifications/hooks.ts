import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useSyncExternalStore } from 'react'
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
import type { AnnouncementGateStatus } from '@/lib/announcement-gate'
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

/** 订阅强制公告门禁闸门状态（见 lib/announcement-gate）。 */
export function useAnnouncementGateStatus(
  sessionManager: SessionManager = defaultSessionManager,
): AnnouncementGateStatus {
  const gate = sessionManager.announcementGate
  return useSyncExternalStore(gate.subscribe, gate.getStatus, gate.getStatus)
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
