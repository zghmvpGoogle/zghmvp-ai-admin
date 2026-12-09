import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'
import { useStore } from 'zustand'

import type {
  DiffAssessmentFormulaVersionParams,
  GetAssessmentDashboardParams,
  ListAssessmentDashboardOptionsParams,
  ListAssessmentFormulaVersionsParams,
  ListAssessmentResultOptionsParams,
  ListAssessmentResultsParams,
  ListAssessmentRunsParams,
  ListAssessmentSchemesParams,
  ListDataSourcesParams,
  ListEmployeesParams,
} from '@/api/generated/model'
import { getListPendingAnnouncementsQueryKey } from '@/api/generated/react-query/announcements/announcements'
import {
  downloadAssessmentResultExport,
  getAssessmentResultExport,
  getDiffAssessmentFormulaVersionQueryKey,
  getGetAssessmentDashboardQueryKey,
  getGetAssessmentFormulaVersionQueryKey,
  getGetAssessmentResultDetailQueryKey,
  getGetAssessmentRunQueryKey,
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentDashboardOptionsQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentResultOptionsQueryKey,
  getListAssessmentResultsQueryKey,
  getListAssessmentRunSchemeOptionsQueryKey,
  getListAssessmentRunsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useConfirmAssessmentFormulaMetrics,
  useCreateAssessmentFormulaRevision,
  useCreateAssessmentFormulaVersion,
  useCreateAssessmentResultExport,
  useCreateAssessmentScheme,
  useDiffAssessmentFormulaVersion,
  useGetAssessmentDashboard,
  useGetAssessmentFormulaVersion,
  useGetAssessmentResultDetail,
  useGetAssessmentRun,
  useGetAssessmentScheme,
  useGetAssessmentSchemeFetchConfig,
  useLaunchAssessmentRun,
  useListAssessmentDashboardOptions,
  useListAssessmentFormulaVersions,
  useListAssessmentResultOptions,
  useListAssessmentResults,
  useListAssessmentRunSchemeOptions,
  useListAssessmentRuns,
  useListAssessmentSchemeCollaborators,
  useListAssessmentSchemes,
  usePreviewAssessmentSchemeFetch,
  useRequestAssessmentFormulaPublish,
  useTrialRunAssessmentFormula,
  useTriggerAssessmentFormulaExtraction,
  useUpdateAssessmentFormulaDraft,
  useUpdateAssessmentScheme,
  useUpdateAssessmentSchemeCollaborators,
  useUpdateAssessmentSchemeFetchConfig,
} from '@/api/generated/react-query/assessments/assessments'
import { getListDataSourcesQueryKey, useListDataSources } from '@/api/generated/react-query/data-sources/data-sources'
import { getListMyTasksQueryKey } from '@/api/generated/react-query/tasks/tasks'
import { getListEmployeesQueryKey, useListEmployees } from '@/api/generated/react-query/users/users'
import type { ExportDownloadPayload } from '@/components/common/ExportDialog'
import { FORMULA_EXTRACT_TASK_KIND, FORMULA_EXTRACTION_POLL_INTERVAL_MS } from '@/features/assessments/constants'
import { parseContentDispositionFileName } from '@/features/tasks/utils/task-helpers'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

export {
  getDiffAssessmentFormulaVersionQueryKey,
  getGetAssessmentDashboardQueryKey,
  getGetAssessmentFormulaVersionQueryKey,
  getGetAssessmentResultDetailQueryKey,
  getGetAssessmentRunQueryKey,
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentDashboardOptionsQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentResultOptionsQueryKey,
  getListAssessmentResultsQueryKey,
  getListAssessmentRunSchemeOptionsQueryKey,
  getListAssessmentRunsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useConfirmAssessmentFormulaMetrics,
  useCreateAssessmentFormulaRevision,
  useCreateAssessmentFormulaVersion,
  useCreateAssessmentResultExport,
  useCreateAssessmentScheme,
  useLaunchAssessmentRun,
  usePreviewAssessmentSchemeFetch,
  useRequestAssessmentFormulaPublish,
  useTrialRunAssessmentFormula,
  useTriggerAssessmentFormulaExtraction,
  useUpdateAssessmentFormulaDraft,
  useUpdateAssessmentScheme,
  useUpdateAssessmentSchemeCollaborators,
  useUpdateAssessmentSchemeFetchConfig,
}

export function useAssessmentSchemesListQuery(
  params: ListAssessmentSchemesParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentSchemes(params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentSchemesQueryKey(params), tenantId),
      enabled: tenantId !== null,
      placeholderData: (previousData) => previousData,
    },
  })
}

export function useAssessmentSchemeDetailQuery(
  schemeId: string,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetAssessmentScheme(schemeId, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentSchemeQueryKey(schemeId), tenantId),
      enabled: tenantId !== null && schemeId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentFormulaVersionsQuery(
  schemeId: string,
  params?: ListAssessmentFormulaVersionsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentFormulaVersions(schemeId, params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentFormulaVersionsQueryKey(schemeId, params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && schemeId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentFormulaVersionDetailQuery(
  schemeId: string,
  versionId: string,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean; refetchInterval?: number | false },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetAssessmentFormulaVersion(schemeId, versionId, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentFormulaVersionQueryKey(schemeId, versionId), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && schemeId.length > 0 && versionId.length > 0,
      refetchInterval: options?.refetchInterval ?? false,
      retry: false,
    },
  })
}

export function useAssessmentFormulaDiffQuery(
  schemeId: string,
  versionId: string,
  params?: DiffAssessmentFormulaVersionParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useDiffAssessmentFormulaVersion(schemeId, versionId, params, {
    query: {
      queryKey: withTenantQueryKey(getDiffAssessmentFormulaVersionQueryKey(schemeId, versionId, params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && schemeId.length > 0 && versionId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentFormulaExtractionSync(options: {
  schemeId: string
  versionId: string
  activeTaskId: string | null
  enabled: boolean
  sessionManager?: SessionManager
}): void {
  const { schemeId, versionId, activeTaskId, enabled, sessionManager = defaultSessionManager } = options
  const queryClient = useQueryClient()

  const invalidateFormulaQueries = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: getGetAssessmentFormulaVersionQueryKey(schemeId, versionId) })
    void queryClient.invalidateQueries({ queryKey: getDiffAssessmentFormulaVersionQueryKey(schemeId, versionId) })
    void queryClient.invalidateQueries({ queryKey: getListAssessmentFormulaVersionsQueryKey(schemeId) })
    void queryClient.invalidateQueries({ queryKey: getListMyTasksQueryKey() })
  }, [queryClient, schemeId, versionId])

  useSseEvent(
    'task.updated',
    (event) => {
      const isMatchingTask =
        (activeTaskId !== null && event.data.task_id === activeTaskId) ||
        (event.data.kind === FORMULA_EXTRACT_TASK_KIND && event.data.subject_id === versionId)
      if (isMatchingTask) {
        invalidateFormulaQueries()
      }
    },
    { enabled, client: sessionManager.sseClient },
  )

  useSseResync(
    () => {
      invalidateFormulaQueries()
    },
    { enabled, client: sessionManager.sseClient },
  )
}

export function resolveExtractionPollInterval(isExtracting: boolean): number | false {
  return isExtracting ? FORMULA_EXTRACTION_POLL_INTERVAL_MS : false
}

export function useAssessmentSchemeCollaboratorsQuery(
  schemeId: string,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentSchemeCollaborators(schemeId, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentSchemeCollaboratorsQueryKey(schemeId), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && schemeId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentSchemeFetchConfigQuery(
  schemeId: string,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetAssessmentSchemeFetchConfig(schemeId, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentSchemeFetchConfigQueryKey(schemeId), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && schemeId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentDataSourceOptionsQuery(
  params: ListDataSourcesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListDataSources(params, {
    query: {
      queryKey: withTenantQueryKey(getListDataSourcesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      retry: false,
    },
  })
}

export function useAssessmentEmployeeSearchQuery(
  params: ListEmployeesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListEmployees(params, {
    query: {
      queryKey: withTenantQueryKey(getListEmployeesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      retry: false,
    },
  })
}

export function useAssessmentRunsListQuery(
  params: ListAssessmentRunsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { refetchInterval?: number | false },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentRuns(params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentRunsQueryKey(params), tenantId),
      enabled: tenantId !== null,
      placeholderData: (previousData) => previousData,
      refetchInterval: options?.refetchInterval,
    },
  })
}

export function useAssessmentRunDetailQuery(
  batchId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean; refetchInterval?: number | false },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = batchId ?? ''
  return useGetAssessmentRun(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentRunQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && resolvedId.length > 0,
      retry: false,
      refetchInterval: options?.refetchInterval,
    },
  })
}

export function useAssessmentRunSchemeOptionsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentRunSchemeOptions({
    query: {
      queryKey: withTenantQueryKey(getListAssessmentRunSchemeOptionsQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      retry: false,
    },
  })
}

export function useAssessmentRunsSseSync(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean; activeBatchId?: string | null },
): void {
  const queryClient = useQueryClient()
  const enabled = options?.enabled ?? true
  const activeBatchId = options?.activeBatchId ?? null

  const invalidateRuns = () => {
    if (
      sessionManager.store.getState().announcementAckBlocked ||
      queryClient.isFetching({ queryKey: getListPendingAnnouncementsQueryKey() }) > 0
    ) {
      return
    }
    void queryClient.invalidateQueries({ queryKey: getListAssessmentRunsQueryKey() })
    if (activeBatchId) {
      void queryClient.invalidateQueries({ queryKey: getGetAssessmentRunQueryKey(activeBatchId) })
    }
  }

  useSseEvent(
    'task.updated',
    () => {
      invalidateRuns()
    },
    { enabled, client: sessionManager.sseClient },
  )

  useSseResync(
    () => {
      invalidateRuns()
    },
    { enabled, client: sessionManager.sseClient },
  )
}

export function useAssessmentResultsListQuery(
  params: ListAssessmentResultsParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentResults(params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentResultsQueryKey(params), tenantId),
      enabled: tenantId !== null,
      placeholderData: (previousData) => previousData,
    },
  })
}

export function useAssessmentResultOptionsQuery(
  params?: ListAssessmentResultOptionsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentResultOptions(params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentResultOptionsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      retry: false,
    },
  })
}

export function useAssessmentResultDetailQuery(
  resultId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = resultId ?? ''
  return useGetAssessmentResultDetail(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentResultDetailQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && resolvedId.length > 0,
      retry: false,
    },
  })
}

export function useAssessmentDashboardOptionsQuery(
  params?: ListAssessmentDashboardOptionsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAssessmentDashboardOptions(params, {
    query: {
      queryKey: withTenantQueryKey(getListAssessmentDashboardOptionsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      retry: false,
    },
  })
}

export function useAssessmentDashboardQuery(
  params?: GetAssessmentDashboardParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetAssessmentDashboard(params, {
    query: {
      queryKey: withTenantQueryKey(getGetAssessmentDashboardQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
      placeholderData: (previousData) => previousData,
      retry: false,
    },
  })
}

export function usePollAssessmentResultExportMutation() {
  return useMutation({
    mutationKey: ['pollAssessmentResultExport'] as const,
    mutationFn: async (exportId: string) => {
      const response = await getAssessmentResultExport(exportId)
      if (response.status !== 200) {
        throw new Error('查询考核结果导出任务状态失败')
      }
      return response.data
    },
  })
}

export function useDownloadAssessmentResultExportFileMutation() {
  return useMutation({
    mutationKey: ['downloadAssessmentResultExportFile'] as const,
    mutationFn: async (exportId: string): Promise<ExportDownloadPayload> => {
      const response = await downloadAssessmentResultExport(exportId)
      if (response.status !== 200) {
        throw new Error('下载考核结果导出文件失败')
      }
      const headerName = parseContentDispositionFileName(response.headers.get('content-disposition'))
      return {
        blob: response.data,
        fileName: headerName,
      }
    },
  })
}
