import { useMutation, useQuery } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { useStore } from 'zustand'

import { SessionType, type ListMyTenantsParams } from '@/api/generated/model'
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

/**
 * 在会话底座统一监听窗口重新聚焦与标签页恢复可见，立即同步当前会话（水印与权限状态）；
 * 原 S4 的 60 秒周期轮询已一步到位替换为 SSE（config.changed / permissions.changed / ready 补拉）。
 */
export function useSessionAutoRefresh(manager: SessionManager) {
  const session = useStore(manager.store, (state) => state.session)
  const isWorkspaceSession =
    session !== null &&
    !session.password_change_required &&
    (session.session_type === SessionType.platform || session.session_type === SessionType.tenant)
  const inFlightRef = useRef(false)

  useEffect(() => {
    if (!isWorkspaceSession || typeof window === 'undefined' || typeof document === 'undefined') {
      return
    }

    const triggerRefresh = () => {
      if (inFlightRef.current || document.visibilityState === 'hidden' || manager.isAutoRefreshPaused()) {
        return
      }
      if (manager.store.getState().accessToken === null) {
        return
      }
      inFlightRef.current = true
      void manager
        .syncCurrentSession()
        .catch(() => undefined)
        .finally(() => {
          inFlightRef.current = false
        })
    }

    const handleFocus = () => {
      triggerRefresh()
    }
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        triggerRefresh()
      }
    }

    window.addEventListener('focus', handleFocus)
    document.addEventListener('visibilitychange', handleVisibilityChange)

    return () => {
      window.removeEventListener('focus', handleFocus)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [isWorkspaceSession, manager])
}
