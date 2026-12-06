import { useStore } from 'zustand'

import type { ListTenantFilesParams } from '@/api/generated/model'
import {
  getGetTenantStorageUsageQueryKey,
  getListTenantFilesQueryKey,
  useGetTenantStorageUsage,
  useListTenantFiles,
} from '@/api/generated/react-query/files/files'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useTenantStorageUsageQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetTenantStorageUsage({
    query: {
      queryKey: withTenantQueryKey(getGetTenantStorageUsageQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useTenantFilesListQuery(
  params: ListTenantFilesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListTenantFiles(params, {
    query: {
      queryKey: withTenantQueryKey(getListTenantFilesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}
