import { useStore } from 'zustand'

import type { ListServiceAccountsParams } from '@/api/generated/model'
import {
  getGetServiceAccountQueryKey,
  getListServiceAccountOptionsQueryKey,
  getListServiceAccountsQueryKey,
  useCreateServiceAccount,
  useCreateServiceAccountKey,
  useDisableServiceAccount,
  useEnableServiceAccount,
  useGetServiceAccount,
  useListServiceAccountOptions,
  useListServiceAccounts,
  useRevokeServiceAccountKey,
  useUpdateServiceAccount,
} from '@/api/generated/react-query/service-accounts/service-accounts'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export {
  getGetServiceAccountQueryKey,
  getListServiceAccountOptionsQueryKey,
  getListServiceAccountsQueryKey,
  useCreateServiceAccount,
  useDisableServiceAccount,
  useEnableServiceAccount,
  useRevokeServiceAccountKey,
  useUpdateServiceAccount,
}

export function useServiceAccountsListQuery(
  params: ListServiceAccountsParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListServiceAccounts(params, {
    query: {
      queryKey: withTenantQueryKey(getListServiceAccountsQueryKey(params), tenantId),
      enabled: tenantId !== null,
      placeholderData: (previousData) => previousData,
    },
  })
}

export function useServiceAccountOptionsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListServiceAccountOptions({
    query: {
      queryKey: withTenantQueryKey(getListServiceAccountOptionsQueryKey(), tenantId),
      enabled: tenantId !== null && (options?.enabled ?? true),
    },
  })
}

export function useServiceAccountDetailQuery(
  serviceAccountId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = serviceAccountId ?? ''
  return useGetServiceAccount(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetServiceAccountQueryKey(resolvedId), tenantId),
      enabled: tenantId !== null && serviceAccountId !== null && serviceAccountId !== '',
      retry: false,
    },
  })
}

/** 签发 API 密钥专用 Mutation：gcTime=0 且调用方须立即 reset()，确保一次性明文绝不滞留 MutationCache */
export function useCreateServiceAccountKeyZeroCache() {
  return useCreateServiceAccountKey({
    mutation: {
      gcTime: 0,
    },
  })
}
