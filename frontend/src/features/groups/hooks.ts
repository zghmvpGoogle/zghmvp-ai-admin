import { useStore } from 'zustand'

import type { ListUserGroupsParams } from '@/api/generated/model'
import {
  getGetUserGroupQueryKey,
  getListUserGroupsQueryKey,
  useAddUserGroupMembers,
  useCreateGroupRoleAssignment,
  useCreateUserGroup,
  useDeleteGroupRoleAssignment,
  useDeleteUserGroup,
  useGetUserGroup,
  useListUserGroups,
  useRemoveUserGroupMember,
  useUpdateUserGroup,
} from '@/api/generated/react-query/groups/groups'
import { getGetDepartmentTreeQueryKey, useGetDepartmentTree } from '@/api/generated/react-query/org/org'
import { getListRolesQueryKey, useListRoles } from '@/api/generated/react-query/roles/roles'
import { getListEmployeesQueryKey, useListEmployees } from '@/api/generated/react-query/users/users'
import { hasPermission } from '@/components/common/Can'
import { ORG_PERMISSIONS } from '@/features/org/constants'
import { ROLE_PERMISSIONS } from '@/features/roles/constants'
import { USER_PERMISSIONS } from '@/features/users/constants'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export function useUserGroupsListQuery(
  params: ListUserGroupsParams,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  return useListUserGroups(params, {
    query: {
      queryKey: withTenantQueryKey(getListUserGroupsQueryKey(params), tenantId),
      enabled: (options?.enabled ?? true) && tenantId !== null,
    },
  })
}

export function useUserGroupDetailQuery(
  groupId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
  options?: { enabled?: boolean },
) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const resolvedId = groupId ?? ''
  return useGetUserGroup(resolvedId, {
    query: {
      queryKey: withTenantQueryKey(getGetUserGroupQueryKey(resolvedId), tenantId),
      enabled: (options?.enabled ?? true) && groupId !== null && tenantId !== null,
      retry: false,
    },
  })
}

export function useGroupSelectableEmployeesQuery(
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

export function useGroupAssignableRolesQuery(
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

export function useGroupDepartmentTreeQuery(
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

export {
  getGetUserGroupQueryKey,
  getListUserGroupsQueryKey,
  useAddUserGroupMembers,
  useCreateGroupRoleAssignment,
  useCreateUserGroup,
  useDeleteGroupRoleAssignment,
  useDeleteUserGroup,
  useRemoveUserGroupMember,
  useUpdateUserGroup,
}
