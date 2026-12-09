import { useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'
import { useStore } from 'zustand'

import type {
  DiffAssessmentFormulaVersionParams,
  ListAssessmentFormulaVersionsParams,
  ListAssessmentSchemesParams,
  ListDataSourcesParams,
  ListEmployeesParams,
} from '@/api/generated/model'
import {
  getDiffAssessmentFormulaVersionQueryKey,
  getGetAssessmentFormulaVersionQueryKey,
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useConfirmAssessmentFormulaMetrics,
  useCreateAssessmentFormulaVersion,
  useCreateAssessmentScheme,
  useDiffAssessmentFormulaVersion,
  useGetAssessmentFormulaVersion,
  useGetAssessmentScheme,
  useGetAssessmentSchemeFetchConfig,
  useListAssessmentFormulaVersions,
  useListAssessmentSchemeCollaborators,
  useListAssessmentSchemes,
  usePreviewAssessmentSchemeFetch,
  useTriggerAssessmentFormulaExtraction,
  useUpdateAssessmentFormulaDraft,
  useUpdateAssessmentScheme,
  useUpdateAssessmentSchemeCollaborators,
  useUpdateAssessmentSchemeFetchConfig,
} from '@/api/generated/react-query/assessments/assessments'
import { getListDataSourcesQueryKey, useListDataSources } from '@/api/generated/react-query/data-sources/data-sources'
import { getListMyTasksQueryKey } from '@/api/generated/react-query/tasks/tasks'
import { getListEmployeesQueryKey, useListEmployees } from '@/api/generated/react-query/users/users'
import { FORMULA_EXTRACT_TASK_KIND, FORMULA_EXTRACTION_POLL_INTERVAL_MS } from '@/features/assessments/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { useSseEvent, useSseResync } from '@/lib/sse'

export {
  getDiffAssessmentFormulaVersionQueryKey,
  getGetAssessmentFormulaVersionQueryKey,
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useConfirmAssessmentFormulaMetrics,
  useCreateAssessmentFormulaVersion,
  useCreateAssessmentScheme,
  usePreviewAssessmentSchemeFetch,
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
