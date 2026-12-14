import { useMutation } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type {
  ExportPlatformAuditLogsRequest,
  ExportTenantAuditEventsRequest,
  ListPlatformAuditLogsParams,
  ListTenantAuditEventsParams,
  TenantAuditCategory,
} from '@/api/generated/model'
import {
  exportPlatformAuditLogs,
  exportTenantAuditEvents,
  getListPlatformAuditActionsQueryKey,
  getListPlatformAuditLogsQueryKey,
  getListTenantAuditActionsQueryKey,
  getListTenantAuditEventsQueryKey,
  useListPlatformAuditActions,
  useListPlatformAuditLogs,
  useListTenantAuditActions,
  useListTenantAuditEvents,
} from '@/api/generated/react-query/audit/audit'
import { parseContentDispositionFileName, triggerBrowserBlobDownload } from '@/lib/download'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function usePlatformAuditLogsQuery(params: ListPlatformAuditLogsParams, options?: { enabled?: boolean }) {
  return useListPlatformAuditLogs(params, {
    query: {
      queryKey: withTenantQueryKey(getListPlatformAuditLogsQueryKey(params), 'platform'),
      enabled: options?.enabled ?? true,
    },
  })
}

export function usePlatformAuditActionsQuery(options?: { enabled?: boolean }) {
  return useListPlatformAuditActions({
    query: {
      queryKey: withTenantQueryKey(getListPlatformAuditActionsQueryKey(), 'platform'),
      enabled: options?.enabled ?? true,
      staleTime: 5 * 60 * 1000,
    },
  })
}

export function useExportPlatformAuditMutation(
  triggerDownload: (blob: Blob, fileName: string) => void = triggerBrowserBlobDownload,
) {
  return useMutation({
    mutationKey: ['exportPlatformAuditLogsDownload'] as const,
    mutationFn: async (payload: ExportPlatformAuditLogsRequest) => {
      const response = await exportPlatformAuditLogs(payload)
      if (response.status !== 200) {
        throw new Error('导出平台审计日志失败')
      }
      const fileName =
        parseContentDispositionFileName(response.headers.get('content-disposition')) || '平台审计日志.xlsx'
      triggerDownload(response.data, fileName)
      return fileName
    },
  })
}

export function useTenantAuditEventsQuery(
  params: ListTenantAuditEventsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListTenantAuditEvents(params, {
    query: {
      queryKey: withTenantQueryKey(getListTenantAuditEventsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useTenantAuditActionsQuery(
  category: TenantAuditCategory,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListTenantAuditActions(
    { category },
    {
      query: {
        queryKey: withTenantQueryKey(getListTenantAuditActionsQueryKey({ category }), tenantId),
        enabled: (options?.enabled ?? true) && tenantId !== null,
        staleTime: 5 * 60 * 1000,
      },
    },
  )
}

export function useExportTenantAuditMutation(
  triggerDownload: (blob: Blob, fileName: string) => void = triggerBrowserBlobDownload,
) {
  return useMutation({
    mutationKey: ['exportTenantAuditEventsDownload'] as const,
    mutationFn: async (payload: ExportTenantAuditEventsRequest) => {
      const response = await exportTenantAuditEvents(payload)
      if (response.status !== 200) {
        throw new Error('导出租户审计日志失败')
      }
      const fileName =
        parseContentDispositionFileName(response.headers.get('content-disposition')) || '租户审计日志.xlsx'
      triggerDownload(response.data, fileName)
      return fileName
    },
  })
}
