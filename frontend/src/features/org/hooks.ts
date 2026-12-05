import { useStore } from 'zustand'

import {
  getGetDepartmentTreeQueryKey,
  useCreateDepartment,
  useDeleteDepartment,
  useGetDepartmentTree,
  useMoveDepartment,
  useUpdateDepartment,
} from '@/api/generated/react-query/org/org'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useDepartmentTreeQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useGetDepartmentTree({
    query: {
      queryKey: withTenantQueryKey(getGetDepartmentTreeQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export {
  getGetDepartmentTreeQueryKey,
  useCreateDepartment,
  useDeleteDepartment,
  useMoveDepartment,
  useUpdateDepartment,
}
