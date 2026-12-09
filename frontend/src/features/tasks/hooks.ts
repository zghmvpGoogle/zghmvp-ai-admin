import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useStore } from 'zustand'

import {
  SessionType,
  type ListMyTasksParams,
  type ListPlatformTasksParams,
  type ListTenantTasksParams,
} from '@/api/generated/model'
import {
  getListMyTasksQueryKey,
  getListPlatformTasksQueryKey,
  getListTenantTasksQueryKey,
  useListMyTasks,
  useListPlatformTasks,
  useListTenantTasks,
} from '@/api/generated/react-query/tasks/tasks'
import { getListPendingAnnouncementsQueryKey } from '@/api/generated/react-query/announcements/announcements'
import {
  downloadAssessmentResultExport,
  retryAssessmentResultExport,
} from '@/api/generated/react-query/assessments/assessments'
import { retryTenantProvisioning } from '@/api/generated/react-query/tenants/tenants'
import { downloadEmployeeExport, retryEmployeeExport } from '@/api/generated/react-query/users/users'
import { hasPermission } from '@/components/common/Can'
import { TASK_PERMISSIONS } from '@/features/tasks/constants'
import { parseContentDispositionFileName, triggerBrowserBlobDownload } from '@/features/tasks/utils/task-helpers'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

function resolveWorkspaceScopeKey(sessionType: SessionType | undefined, tenantId: string | null): string {
  if (sessionType === SessionType.platform) {
    return 'platform'
  }
  return tenantId ?? 'none'
}

export function useMyTasksQuery(
  params?: ListMyTasksParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const scopeKey = resolveWorkspaceScopeKey(sessionType, tenantId)
  const isWorkspaceReady =
    sessionType === SessionType.platform || (sessionType === SessionType.tenant && tenantId !== null)

  return useListMyTasks(params, {
    query: {
      queryKey: withTenantQueryKey(getListMyTasksQueryKey(params), scopeKey),
      enabled: (options?.enabled ?? true) && isWorkspaceReady,
    },
  })
}

export function useTenantAllTasksQuery(
  params?: ListTenantTasksParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadAll = hasPermission(permissions, TASK_PERMISSIONS.tenantReadAll)

  return useListTenantTasks(params, {
    query: {
      queryKey: withTenantQueryKey(getListTenantTasksQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadAll,
    },
  })
}

export function usePlatformAllTasksQuery(
  params?: ListPlatformTasksParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const sessionType = useStore(sessionManager.store, (state) => state.session?.session_type)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadAll = hasPermission(permissions, TASK_PERMISSIONS.platformReadAll)

  return useListPlatformTasks(params, {
    query: {
      queryKey: withTenantQueryKey(getListPlatformTasksQueryKey(params), 'platform'),
      enabled: (options?.enabled ?? true) && sessionType === SessionType.platform && canReadAll,
    },
  })
}

export function useTaskCenterSseSync(sessionManager: SessionManager = defaultSessionManager, enabled = true): void {
  const queryClient = useQueryClient()

  const invalidateTasks = () => {
    if (
      sessionManager.store.getState().announcementAckBlocked ||
      queryClient.isFetching({ queryKey: getListPendingAnnouncementsQueryKey() }) > 0
    ) {
      return
    }
    void queryClient.invalidateQueries({ queryKey: getListMyTasksQueryKey() })
    void queryClient.invalidateQueries({ queryKey: getListTenantTasksQueryKey() })
    void queryClient.invalidateQueries({ queryKey: getListPlatformTasksQueryKey() })
  }

  useSseEvent(
    'task.updated',
    () => {
      invalidateTasks()
    },
    { enabled, client: sessionManager.sseClient },
  )

  useSseResync(
    () => {
      invalidateTasks()
    },
    { enabled, client: sessionManager.sseClient },
  )
}

export interface RetryTaskVariables {
  retryOperation: string
  subjectId: string
}

export function useRetryTaskMutation() {
  return useMutation({
    mutationKey: ['taskCenterRetry'] as const,
    mutationFn: async ({ retryOperation, subjectId }: RetryTaskVariables) => {
      if (retryOperation === 'retryEmployeeExport') {
        return retryEmployeeExport(subjectId)
      }
      if (retryOperation === 'retryAssessmentResultExport') {
        return retryAssessmentResultExport(subjectId)
      }
      if (retryOperation === 'retryTenantProvisioning') {
        return retryTenantProvisioning(subjectId)
      }
      throw new Error(`不支持的重试操作：${retryOperation}`)
    },
  })
}

export function useDownloadTaskExportMutation(
  triggerDownload: (blob: Blob, fileName: string) => void = triggerBrowserBlobDownload,
) {
  return useMutation({
    mutationKey: ['taskCenterDownloadExport'] as const,
    mutationFn: async ({
      exportId,
      kind,
      fallbackName,
    }: {
      exportId: string
      kind?: string
      fallbackName?: string
    }) => {
      const response =
        kind === 'assessments.export_results'
          ? await downloadAssessmentResultExport(exportId)
          : await downloadEmployeeExport(exportId)
      if (response.status !== 200) {
        throw new Error('下载导出产物失败')
      }
      const fileName =
        parseContentDispositionFileName(response.headers.get('content-disposition')) || fallbackName || '导出结果.xlsx'
      triggerDownload(response.data, fileName)
      return fileName
    },
  })
}
