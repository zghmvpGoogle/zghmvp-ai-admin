import { useStore } from 'zustand'

import type { ListRolesParams } from '@/api/generated/model'
import { getGetDepartmentTreeQueryKey, useGetDepartmentTree } from '@/api/generated/react-query/org/org'
import {
  getGetRoleQueryKey,
  getListFieldCatalogQueryKey,
  getListPermissionCatalogQueryKey,
  getListRolesQueryKey,
  useCreateRole,
  useCreateRoleAssignment,
  useDeleteRole,
  useDeleteRoleAssignment,
  useGetRole,
  useListFieldCatalog,
  useListPermissionCatalog,
  useListRoles,
  useUpdateRole,
} from '@/api/generated/react-query/roles/roles'
import { hasPermission } from '@/components/common/Can'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { ROLE_PERMISSIONS } from '@/features/roles/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useRolesListQuery(
  params: ListRolesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListRoles(params, {
    query: {
      queryKey: withTenantQueryKey(getListRolesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useRoleDetailQuery(
  roleId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = roleId ?? ''
  return useGetRole(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetRoleQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && roleId !== null && tenantId !== null,
    },
  })
}

export function usePermissionCatalogQuery(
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

export function useFieldCatalogQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListFieldCatalog({
    query: {
      queryKey: withTenantQueryKey(getListFieldCatalogQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useRolesDepartmentTreeQuery(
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

export function useAssignableRolesQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadRoles = hasPermission(permissions, ROLE_PERMISSIONS.read)
  const params: ListRolesParams = { page: 1, page_size: 100 }

  return useListRoles(params, {
    query: {
      queryKey: withTenantQueryKey(getListRolesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadRoles,
    },
  })
}

export {
  getGetRoleQueryKey,
  getListRolesQueryKey,
  useCreateRole,
  useCreateRoleAssignment,
  useDeleteRole,
  useDeleteRoleAssignment,
  useUpdateRole,
}
