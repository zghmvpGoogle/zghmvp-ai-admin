import { useMutation, useQuery } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type { ListMySessionsParams } from '@/api/generated/model'
import {
  getGetMyProfileQueryKey,
  getGetMyProfileUrl,
  getListMySessionsQueryKey,
  getListMySessionsUrl,
  getRevokeMyOtherSessionsMutationKey,
  getRevokeMyOtherSessionsUrl,
  getRevokeMySessionMutationKey,
  getRevokeMySessionUrl,
  getUpdateMyProfileMutationKey,
  getUpdateMyProfileUrl,
  type getMyProfileResponseSuccess,
  type listMySessionsResponseSuccess,
  type revokeMyOtherSessionsResponseSuccess,
  type RevokeMySessionMutationVariables,
  type revokeMySessionResponseSuccess,
  type UpdateMyProfileMutationVariables,
  type updateMyProfileResponseSuccess,
} from '@/api/generated/react-query/profile/profile'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export { getGetMyProfileQueryKey, getListMySessionsQueryKey }

export function useMyProfileQuery(sessionManager: SessionManager = defaultSessionManager) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)

  return useQuery({
    queryKey: [
      ...getGetMyProfileQueryKey(),
      {
        accountId: session?.account.account_id ?? null,
        tenantId: session?.tenant?.tenant_id ?? null,
        localVersion,
      },
    ],
    enabled: session !== null && !session.password_change_required,
    queryFn: ({ signal }) =>
      sessionManager.apiFetch<getMyProfileResponseSuccess>(getGetMyProfileUrl(), {
        method: 'GET',
        signal,
      }),
  })
}

export function useUpdateMyProfileMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdateMyProfileMutationKey(),
    mutationFn: ({ data }: UpdateMyProfileMutationVariables) =>
      sessionManager.apiFetch<updateMyProfileResponseSuccess>(getUpdateMyProfileUrl(), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useMySessionsQuery(
  params: ListMySessionsParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)

  return useQuery({
    queryKey: [
      ...getListMySessionsQueryKey(params),
      {
        accountId: session?.account.account_id ?? null,
        localVersion,
      },
    ],
    enabled: session !== null && !session.password_change_required,
    queryFn: ({ signal }) =>
      sessionManager.apiFetch<listMySessionsResponseSuccess>(getListMySessionsUrl(params), {
        method: 'GET',
        signal,
      }),
  })
}

export function useRevokeMySessionMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getRevokeMySessionMutationKey(),
    mutationFn: ({ sessionId }: RevokeMySessionMutationVariables) =>
      sessionManager.apiFetch<revokeMySessionResponseSuccess>(getRevokeMySessionUrl(sessionId), {
        method: 'POST',
      }),
  })
}

export function useRevokeMyOtherSessionsMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getRevokeMyOtherSessionsMutationKey(),
    mutationFn: () =>
      sessionManager.apiFetch<revokeMyOtherSessionsResponseSuccess>(getRevokeMyOtherSessionsUrl(), {
        method: 'POST',
      }),
  })
}
