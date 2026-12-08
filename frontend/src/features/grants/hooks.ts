import { useStore } from 'zustand'

import type {
  ListDelegationsParams,
  ListMyDelegationsParams,
  ListPermissionHoldersParams,
  ListPermissionTemplatesParams,
  ListSodRulesParams,
  ListTemporaryGrantsParams,
} from '@/api/generated/model'
import {
  getGetEmployeeEffectivePermissionsQueryKey,
  getGetPermissionTemplateQueryKey,
  getListDelegatablePermissionsQueryKey,
  getListDelegationsQueryKey,
  getListEmployeeGrantRulesQueryKey,
  getListMyDelegationsQueryKey,
  getListPermissionHoldersQueryKey,
  getListPermissionTemplatesQueryKey,
  getListSodRulesQueryKey,
  getListTemporaryGrantsQueryKey,
  useApplyPermissionTemplate,
  useCopyEmployeePermissions,
  useCreateDenyRule,
  useCreateDirectGrant,
  useCreateMyDelegation,
  useCreatePermissionTemplate,
  useCreateSodRule,
  useDeleteDenyRule,
  useDeleteDirectGrant,
  useDeletePermissionTemplate,
  useDeleteSodRule,
  useGetEmployeeEffectivePermissions,
  useGetPermissionTemplate,
  useListDelegatablePermissions,
  useListDelegations,
  useListEmployeeGrantRules,
  useListMyDelegations,
  useListPermissionHolders,
  useListPermissionTemplates,
  useListSodRules,
  useListTemporaryGrants,
  useRevokeDelegation,
  useRevokeMyDelegation,
  useRevokeTemporaryGrant,
  useUpdatePermissionTemplate,
  useUpdateSodRule,
} from '@/api/generated/react-query/grants/grants'
import { getListUserGroupsQueryKey, useListUserGroups } from '@/api/generated/react-query/groups/groups'
import { getGetDepartmentTreeQueryKey, useGetDepartmentTree } from '@/api/generated/react-query/org/org'
import {
  getListFieldCatalogQueryKey,
  getListPermissionCatalogQueryKey,
  getListRolesQueryKey,
  useListFieldCatalog,
  useListPermissionCatalog,
  useListRoles,
} from '@/api/generated/react-query/roles/roles'
import { getListEmployeesQueryKey, useListEmployees } from '@/api/generated/react-query/users/users'
import { hasPermission } from '@/components/common/Can'
import { GROUP_PERMISSIONS } from '@/features/groups/constants'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { ROLE_PERMISSIONS } from '@/features/roles/constants'
import { USER_PERMISSIONS } from '@/features/users/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useEmployeeGrantRulesQuery(
  employeeId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = employeeId ?? ''
  return useListEmployeeGrantRules(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getListEmployeeGrantRulesQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && employeeId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function useEmployeeEffectivePermissionsQuery(
  employeeId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = employeeId ?? ''
  return useGetEmployeeEffectivePermissions(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetEmployeeEffectivePermissionsQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && employeeId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function useTemporaryGrantsQuery(
  params: ListTemporaryGrantsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListTemporaryGrants(params, {
    query: {
      queryKey: withTenantQueryKey(getListTemporaryGrantsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useDelegationsListQuery(
  params: ListDelegationsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListDelegations(params, {
    query: {
      queryKey: withTenantQueryKey(getListDelegationsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useMyDelegationsQuery(
  params: ListMyDelegationsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListMyDelegations(params, {
    query: {
      queryKey: withTenantQueryKey(getListMyDelegationsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useDelegatablePermissionsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListDelegatablePermissions({
    query: {
      queryKey: withTenantQueryKey(getListDelegatablePermissionsQueryKey(), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useSodRulesQuery(
  params: ListSodRulesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListSodRules(params, {
    query: {
      queryKey: withTenantQueryKey(getListSodRulesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function usePermissionTemplatesQuery(
  params: ListPermissionTemplatesParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListPermissionTemplates(params, {
    query: {
      queryKey: withTenantQueryKey(getListPermissionTemplatesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function usePermissionTemplateDetailQuery(
  templateId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = templateId ?? ''
  return useGetPermissionTemplate(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetPermissionTemplateQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && templateId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function usePermissionHoldersQuery(
  params: ListPermissionHoldersParams | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const safeParams: ListPermissionHoldersParams = params ?? { permission_code: '' }
  return useListPermissionHolders(safeParams, {
    query: {
      queryKey: withTenantQueryKey(getListPermissionHoldersQueryKey(safeParams), tenantId),
      enabled: (options?.enabled ?? true) && params !== null && Boolean(params.permission_code) && tenantId !== null,
    },
  })
}

export function useGrantsPermissionCatalogQuery(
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

export function useGrantsFieldCatalogQuery(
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

export function useGrantsDepartmentTreeQuery(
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

export function useGrantsEmployeesQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadUsers = hasPermission(permissions, USER_PERMISSIONS.read)
  const params = { page: 1, page_size: 200 }
  return useListEmployees(params, {
    query: {
      queryKey: withTenantQueryKey(getListEmployeesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadUsers,
    },
  })
}

export function useGrantsRolesQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadRoles = hasPermission(permissions, ROLE_PERMISSIONS.read)
  const params = { page: 1, page_size: 200 }
  return useListRoles(params, {
    query: {
      queryKey: withTenantQueryKey(getListRolesQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadRoles,
    },
  })
}

export function useGrantsUserGroupsQuery(
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canReadGroups = hasPermission(permissions, GROUP_PERMISSIONS.read)
  const params = { page: 1, page_size: 200 }
  return useListUserGroups(params, {
    query: {
      queryKey: withTenantQueryKey(getListUserGroupsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null && canReadGroups,
    },
  })
}

export {
  getGetEmployeeEffectivePermissionsQueryKey,
  getGetPermissionTemplateQueryKey,
  getListDelegationsQueryKey,
  getListEmployeeGrantRulesQueryKey,
  getListMyDelegationsQueryKey,
  getListPermissionHoldersQueryKey,
  getListPermissionTemplatesQueryKey,
  getListSodRulesQueryKey,
  getListTemporaryGrantsQueryKey,
  useApplyPermissionTemplate,
  useCopyEmployeePermissions,
  useCreateDenyRule,
  useCreateDirectGrant,
  useCreateMyDelegation,
  useCreatePermissionTemplate,
  useCreateSodRule,
  useDeleteDenyRule,
  useDeleteDirectGrant,
  useDeletePermissionTemplate,
  useDeleteSodRule,
  useRevokeDelegation,
  useRevokeMyDelegation,
  useRevokeTemporaryGrant,
  useUpdatePermissionTemplate,
  useUpdateSodRule,
}
