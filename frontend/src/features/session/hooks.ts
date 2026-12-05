import { useMutation, useQuery } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type { ListMyTenantsParams } from '@/api/generated/model'
import {
  getChangePasswordMutationKey,
  getChangePasswordUrl,
  getEnterPlatformMutationKey,
  getEnterPlatformUrl,
  getEnterTenantMutationKey,
  getEnterTenantUrl,
  getListMyTenantsQueryKey,
  getListMyTenantsUrl,
  getLoginMutationKey,
  getLoginUrl,
  type ChangePasswordMutationVariables,
  type changePasswordResponseSuccess,
  type enterPlatformResponseSuccess,
  type EnterTenantMutationVariables,
  type enterTenantResponseSuccess,
  type listMyTenantsResponseSuccess,
  type LoginMutationVariables,
  type loginResponseSuccess,
} from '@/api/generated/react-query/session/session'
import type { SessionManager } from '@/lib/session-manager'

export function useLoginMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: getLoginMutationKey(),
    mutationFn: ({ data }: LoginMutationVariables) =>
      manager.apiFetch<loginResponseSuccess>(getLoginUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useChangePasswordMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: getChangePasswordMutationKey(),
    mutationFn: ({ data }: ChangePasswordMutationVariables) =>
      manager.apiFetch<changePasswordResponseSuccess>(getChangePasswordUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useEnterPlatformMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: getEnterPlatformMutationKey(),
    mutationFn: () =>
      manager.apiFetch<enterPlatformResponseSuccess>(getEnterPlatformUrl(), {
        method: 'POST',
      }),
  })
}

export function useEnterTenantMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: getEnterTenantMutationKey(),
    mutationFn: ({ data }: EnterTenantMutationVariables) =>
      manager.apiFetch<enterTenantResponseSuccess>(getEnterTenantUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useListMyTenantsQuery(
  manager: SessionManager,
  params?: ListMyTenantsParams,
  options?: { enabled?: boolean },
) {
  const session = useStore(manager.store, (state) => state.session)
  const localVersion = useStore(manager.store, (state) => state.sessionVersion)

  return useQuery({
    queryKey: [...getListMyTenantsQueryKey(params), { accountId: session?.account.account_id ?? null, localVersion }],
    enabled: (options?.enabled ?? true) && session !== null && !session.password_change_required,
    queryFn: ({ signal }) =>
      manager.apiFetch<listMyTenantsResponseSuccess>(getListMyTenantsUrl(params), {
        method: 'GET',
        signal,
      }),
  })
}

export function useLogoutMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: ['sessionLogout'] as const,
    mutationFn: () => manager.logoutSession(),
  })
}
