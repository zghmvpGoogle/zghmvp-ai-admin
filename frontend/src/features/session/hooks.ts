import { useMutation } from '@tanstack/react-query'

import {
  getChangePasswordMutationKey,
  getChangePasswordUrl,
  getEnterPlatformMutationKey,
  getEnterPlatformUrl,
  getLoginMutationKey,
  getLoginUrl,
  type ChangePasswordMutationVariables,
  type changePasswordResponseSuccess,
  type enterPlatformResponseSuccess,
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

export function useLogoutMutation(manager: SessionManager) {
  return useMutation({
    mutationKey: ['sessionLogout'] as const,
    mutationFn: () => manager.logoutSession(),
  })
}
