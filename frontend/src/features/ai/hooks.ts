import { useStore } from 'zustand'

import type { GetPlatformAiUsageParams, GetTenantAiUsageParams, ListAiConversationsParams } from '@/api/generated/model'
import {
  getGetAiConversationQueryKey,
  getGetPlatformAiUsageQueryKey,
  getGetTenantAiSettingsQueryKey,
  getGetTenantAiUsageQueryKey,
  getListAiConversationsQueryKey,
  getListPlatformAiPromptVersionsQueryKey,
  getListPlatformAiProvidersQueryKey,
  getListPlatformAiSceneRoutesQueryKey,
  useCreateAiConversation,
  useCreatePlatformAiModel,
  useDeleteAiConversation,
  useDeleteTenantAiKey,
  useGetPlatformAiUsage,
  useGetTenantAiSettings,
  useGetTenantAiUsage,
  useListAiConversations,
  useListPlatformAiPromptVersions,
  useListPlatformAiProviders,
  useListPlatformAiSceneRoutes,
  useResetTenantAiSceneRoute,
  useRunAiFormFill,
  useRunAiListFilter,
  useRunAiRecordSummary,
  useRunAiWritingAssist,
  useSaveAiConfirmationDecision,
  useTestPlatformAiProvider,
  useTestTenantAiKey,
  useUpdatePlatformAiModel,
  useUpdatePlatformAiProvider,
  useUpdatePlatformAiSceneRoute,
  useUpdateTenantAiBudgetSettings,
  useUpdateTenantAiKey,
  useUpdateTenantAiModelTierGrants,
  useUpdateTenantAiSceneRoute,
} from '@/api/generated/react-query/ai/ai'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export {
  getGetAiConversationQueryKey,
  getGetPlatformAiUsageQueryKey,
  getGetTenantAiSettingsQueryKey,
  getGetTenantAiUsageQueryKey,
  getListAiConversationsQueryKey,
  getListPlatformAiPromptVersionsQueryKey,
  getListPlatformAiProvidersQueryKey,
  getListPlatformAiSceneRoutesQueryKey,
  useCreateAiConversation,
  useCreatePlatformAiModel,
  useDeleteAiConversation,
  useDeleteTenantAiKey,
  useResetTenantAiSceneRoute,
  useRunAiFormFill,
  useRunAiListFilter,
  useRunAiRecordSummary,
  useRunAiWritingAssist,
  useSaveAiConfirmationDecision,
  useTestPlatformAiProvider,
  useTestTenantAiKey,
  useUpdatePlatformAiModel,
  useUpdatePlatformAiProvider,
  useUpdatePlatformAiSceneRoute,
  useUpdateTenantAiBudgetSettings,
  useUpdateTenantAiKey,
  useUpdateTenantAiModelTierGrants,
  useUpdateTenantAiSceneRoute,
}

export function getTenantScopedAiSettingsQueryKey(tenantId: string | null) {
  return withTenantQueryKey(getGetTenantAiSettingsQueryKey(), tenantId)
}

export function getTenantScopedAiUsageQueryKey(tenantId: string | null, params?: GetTenantAiUsageParams) {
  return withTenantQueryKey(getGetTenantAiUsageQueryKey(params), tenantId)
}

export function getTenantScopedAiConversationsQueryKey(tenantId: string | null, params?: ListAiConversationsParams) {
  return withTenantQueryKey(getListAiConversationsQueryKey(params), tenantId)
}

export function usePlatformAiProvidersQuery(options?: { enabled?: boolean }) {
  return useListPlatformAiProviders({
    query: {
      enabled: options?.enabled ?? true,
    },
  })
}

export function usePlatformAiSceneRoutesQuery(options?: { enabled?: boolean }) {
  return useListPlatformAiSceneRoutes({
    query: {
      enabled: options?.enabled ?? true,
    },
  })
}

export function usePlatformAiPromptVersionsQuery(options?: { enabled?: boolean }) {
  return useListPlatformAiPromptVersions({
    query: {
      enabled: options?.enabled ?? true,
    },
  })
}

export function usePlatformAiUsageQuery(params?: GetPlatformAiUsageParams, options?: { enabled?: boolean }) {
  return useGetPlatformAiUsage(params, {
    query: {
      enabled: options?.enabled ?? true,
    },
  })
}

export function useTenantAiSettingsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetTenantAiSettings({
    query: {
      queryKey: getTenantScopedAiSettingsQueryKey(tenantId),
      enabled: tenantId !== null && (options?.enabled ?? true),
    },
  })
}

export function useTenantAiUsageQuery(
  params?: GetTenantAiUsageParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetTenantAiUsage(params, {
    query: {
      queryKey: getTenantScopedAiUsageQueryKey(tenantId, params),
      enabled: tenantId !== null && (options?.enabled ?? true),
    },
  })
}

export function useAiConversationsListQuery(
  params?: ListAiConversationsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListAiConversations(params, {
    query: {
      queryKey: getTenantScopedAiConversationsQueryKey(tenantId, params),
      enabled: tenantId !== null && (options?.enabled ?? true),
    },
  })
}
