import { useStore } from 'zustand'

import type {
  ListAssessmentFormulaVersionsParams,
  ListAssessmentSchemesParams,
  ListDataSourcesParams,
  ListEmployeesParams,
} from '@/api/generated/model'
import {
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useCreateAssessmentScheme,
  useGetAssessmentScheme,
  useGetAssessmentSchemeFetchConfig,
  useListAssessmentFormulaVersions,
  useListAssessmentSchemeCollaborators,
  useListAssessmentSchemes,
  usePreviewAssessmentSchemeFetch,
  useUpdateAssessmentScheme,
  useUpdateAssessmentSchemeCollaborators,
  useUpdateAssessmentSchemeFetchConfig,
} from '@/api/generated/react-query/assessments/assessments'
import { getListDataSourcesQueryKey, useListDataSources } from '@/api/generated/react-query/data-sources/data-sources'
import { getListEmployeesQueryKey, useListEmployees } from '@/api/generated/react-query/users/users'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export {
  getGetAssessmentSchemeFetchConfigQueryKey,
  getGetAssessmentSchemeQueryKey,
  getListAssessmentFormulaVersionsQueryKey,
  getListAssessmentSchemeCollaboratorsQueryKey,
  getListAssessmentSchemesQueryKey,
  useCreateAssessmentScheme,
  usePreviewAssessmentSchemeFetch,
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
