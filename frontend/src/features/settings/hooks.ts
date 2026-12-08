import { useMutation, useQuery } from '@tanstack/react-query'
import { useStore } from 'zustand'

import {
  getGetPlatformSettingsQueryKey,
  getGetPlatformSettingsUrl,
  getGetTenantSettingsQueryKey,
  getGetTenantSettingsUrl,
  getUpdatePlatformSettingsMutationKey,
  getUpdatePlatformSettingsUrl,
  getUpdateTenantSettingsMutationKey,
  getUpdateTenantSettingsUrl,
  type getPlatformSettingsResponseSuccess,
  type getTenantSettingsResponseSuccess,
  type UpdatePlatformSettingsMutationVariables,
  type updatePlatformSettingsResponseSuccess,
  type UpdateTenantSettingsMutationVariables,
  type updateTenantSettingsResponseSuccess,
} from '@/api/generated/react-query/settings/settings'
import { hasPermission } from '@/components/common/Can'
import { SETTINGS_PERMISSIONS } from '@/features/settings/constants'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export { getGetPlatformSettingsQueryKey, getGetTenantSettingsQueryKey }

export function usePlatformSettingsQuery(sessionManager: SessionManager = defaultSessionManager) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const canRead = hasPermission(session?.permissions, SETTINGS_PERMISSIONS.platformRead)

  return useQuery({
    queryKey: [...getGetPlatformSettingsQueryKey(), { accountId: session?.account.account_id ?? null, localVersion }],
    enabled: session !== null && canRead,
    queryFn: ({ signal }) =>
      sessionManager.apiFetch<getPlatformSettingsResponseSuccess>(getGetPlatformSettingsUrl(), {
        method: 'GET',
        signal,
      }),
  })
}

export function useUpdatePlatformSettingsMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdatePlatformSettingsMutationKey(),
    gcTime: 0,
    mutationFn: ({ data }: UpdatePlatformSettingsMutationVariables) =>
      sessionManager.apiFetch<updatePlatformSettingsResponseSuccess>(getUpdatePlatformSettingsUrl(), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useTenantSettingsQuery(sessionManager: SessionManager = defaultSessionManager) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const canRead = hasPermission(session?.permissions, SETTINGS_PERMISSIONS.tenantRead)

  return useQuery({
    queryKey: [...getGetTenantSettingsQueryKey(), { tenantId: session?.tenant?.tenant_id ?? null, localVersion }],
    enabled: session !== null && canRead,
    queryFn: ({ signal }) =>
      sessionManager.apiFetch<getTenantSettingsResponseSuccess>(getGetTenantSettingsUrl(), {
        method: 'GET',
        signal,
      }),
  })
}

export function useUpdateTenantSettingsMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdateTenantSettingsMutationKey(),
    gcTime: 0,
    mutationFn: ({ data }: UpdateTenantSettingsMutationVariables) =>
      sessionManager.apiFetch<updateTenantSettingsResponseSuccess>(getUpdateTenantSettingsUrl(), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}
