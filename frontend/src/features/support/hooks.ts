import { useStore } from 'zustand'

import type { ListSupportAccessGrantsParams } from '@/api/generated/model'
import { getGetDepartmentTreeQueryKey, useGetDepartmentTree } from '@/api/generated/react-query/org/org'
import { getListPermissionCatalogQueryKey, useListPermissionCatalog } from '@/api/generated/react-query/roles/roles'
import {
  getListMySupportAccessGrantsQueryKey,
  getListSupportAccessCandidatesQueryKey,
  getListSupportAccessGrantsQueryKey,
  useCreateSupportAccessGrant,
  useListMySupportAccessGrants,
  useListSupportAccessCandidates,
  useListSupportAccessGrants,
  useRevokeSupportAccessGrant,
} from '@/api/generated/react-query/support/support'
import { hasPermission } from '@/components/common/Can'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useSupportAccessGrantsListQuery(
  params: ListSupportAccessGrantsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListSupportAccessGrants(params, {
    query: {
      queryKey: withTenantQueryKey(getListSupportAccessGrantsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useSupportAccessCandidatesQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListSupportAccessCandidates({
    query: {
      queryKey: withTenantQueryKey(getListSupportAccessCandidatesQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useSupportPermissionCatalogQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListPermissionCatalog({
    query: {
      queryKey: withTenantQueryKey(getListPermissionCatalogQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useSupportDepartmentTreeQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadOrg = hasPermission(permissions, ORG_PERMISSIONS.read)
  return useGetDepartmentTree({
    query: {
      queryKey: withTenantQueryKey(getGetDepartmentTreeQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadOrg,
    },
  })
}

export function useMySupportAccessGrantsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const canEnterPlatform = Boolean(session?.can_enter_platform && !session.password_change_required)

  return useListMySupportAccessGrants({
    query: {
      queryKey: [
        ...getListMySupportAccessGrantsQueryKey(),
        { accountId: session?.account.account_id ?? null, localVersion },
      ],
      enabled: (options?.enabled ?? true) && canEnterPlatform,
    },
  })
}

export {
  getListMySupportAccessGrantsQueryKey,
  getListSupportAccessCandidatesQueryKey,
  getListSupportAccessGrantsQueryKey,
  useCreateSupportAccessGrant,
  useRevokeSupportAccessGrant,
}
