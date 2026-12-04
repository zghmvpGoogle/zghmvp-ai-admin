import type { QueryClient } from '@tanstack/react-query'

import { ErrorCode, SessionType, type CurrentSessionResponse, type RefreshSessionResponse } from '@/api/generated/model'
import {
  getGetCurrentSessionQueryKey,
  getGetCurrentSessionUrl,
  getLogoutUrl,
  getRefreshSessionUrl,
} from '@/api/generated/react-query/session/session'
import { operationContracts, type OperationContract } from '@/api/generated/response-schemas'
import {
  ApiError,
  createApiFetch,
  isStaleSessionResponseError,
  setDefaultApiRuntime,
  StaleSessionResponseError,
  type ApiClientRuntime,
  type ApiFetchFn,
} from '@/lib/api-client'
import { appQueryClient } from '@/lib/query-client'
import {
  createSessionCoordinator,
  type RefreshTokenOptions,
  type SessionBroadcastChannel,
  type SessionLockProvider,
} from '@/lib/session-coordinator'
import { createSessionStore, sessionStore, type SessionStore } from '@/stores/session-store'

export const SESSION_ROUTES = {
  login: '/login',
  changePassword: '/change-password',
  landing: '/',
  platformDefault: '/platform/admins',
} as const

const DEFAULT_REVOKED_MESSAGE = '当前会话已失效，请重新登录'

export interface SessionNotification {
  level: 'error' | 'warning' | 'info'
  code: ErrorCode
  message: string
}

export type SessionNavigator = (path: string) => void
export type SessionNotifier = (notification: SessionNotification) => void
export type SessionSyncedHandler = (session: CurrentSessionResponse | null) => void

export interface SwitchSessionOptions {
  accessToken: string
  expiresIn: number
  targetRoute?: string
  broadcast?: boolean
}

export interface ClearAndResetSessionOptions {
  revokedReasonMessage?: string | null
  redirectToLogin?: boolean
  broadcast?: boolean
}

export interface CreateSessionManagerOptions {
  store?: SessionStore
  queryClient?: QueryClient
  contracts?: readonly OperationContract[]
  fetchImpl?: typeof fetch
  lockProvider?: SessionLockProvider
  broadcastChannel?: SessionBroadcastChannel
  tabId?: string
  now?: () => number
  navigate?: SessionNavigator
  notify?: SessionNotifier
  onSessionSynced?: SessionSyncedHandler
}

export interface SessionManager {
  readonly tabId: string
  readonly store: SessionStore
  readonly queryClient: QueryClient
  readonly apiFetch: ApiFetchFn
  readonly apiRuntime: ApiClientRuntime
  initializeSession: () => Promise<CurrentSessionResponse | null>
  refreshAccessToken: (options?: RefreshTokenOptions) => Promise<RefreshSessionResponse>
  syncCurrentSession: () => Promise<CurrentSessionResponse>
  switchSession: (options: SwitchSessionOptions) => Promise<CurrentSessionResponse>
  clearAndResetSession: (options?: ClearAndResetSessionOptions) => Promise<void>
  logoutSession: () => Promise<void>
  setNavigator: (navigator: SessionNavigator | null) => void
  setNotifier: (notifier: SessionNotifier | null) => void
  setOnSessionSynced: (handler: SessionSyncedHandler | null) => void
  dispose: () => void
}

function resolveDefaultRouteForSession(session: CurrentSessionResponse): string {
  if (session.password_change_required) {
    return SESSION_ROUTES.changePassword
  }
  if (session.session_type === SessionType.platform) {
    return SESSION_ROUTES.platformDefault
  }
  return SESSION_ROUTES.landing
}

export function createSessionManager(options?: CreateSessionManagerOptions): SessionManager {
  const store = options?.store ?? createSessionStore()
  const queryClient = options?.queryClient ?? appQueryClient
  const contracts = options?.contracts ?? operationContracts
  const now = options?.now ?? Date.now

  let navigatorFn: SessionNavigator | null = options?.navigate ?? null
  let notifierFn: SessionNotifier | null = options?.notify ?? null
  let onSessionSyncedFn: SessionSyncedHandler | null = options?.onSessionSynced ?? null

  let sessionAbortController = new AbortController()
  let inFlightInit: Promise<CurrentSessionResponse | null> | null = null
  let inFlightStaleRecovery: Promise<void> | null = null

  function rotateAbortController(): void {
    sessionAbortController.abort()
    sessionAbortController = new AbortController()
  }

  function navigateTo(path: string): void {
    navigatorFn?.(path)
  }

  let runtimeRef: ApiClientRuntime | null = null
  const scopedApiFetch = createApiFetch(contracts, {
    getRuntime: () => runtimeRef,
    fetchImpl: options?.fetchImpl,
  })

  async function fetchCurrentSessionInternal(): Promise<{
    data: CurrentSessionResponse
    status: 200
    headers: Headers
  }> {
    return scopedApiFetch<{ data: CurrentSessionResponse; status: 200; headers: Headers }>(getGetCurrentSessionUrl(), {
      method: 'GET',
    })
  }

  async function syncCurrentSession(): Promise<CurrentSessionResponse> {
    const versionBeforeFetch = store.getState().sessionVersion
    const response = await fetchCurrentSessionInternal()
    if (store.getState().sessionVersion !== versionBeforeFetch) {
      throw new StaleSessionResponseError(versionBeforeFetch, store.getState().sessionVersion)
    }
    store.getState().setSession(response.data)
    queryClient.setQueryData(getGetCurrentSessionQueryKey(), response)
    return response.data
  }

  async function clearAndResetSession(clearOptions?: ClearAndResetSessionOptions): Promise<void> {
    const revokedReasonMessage = clearOptions?.revokedReasonMessage ?? null
    const shouldBroadcast = Boolean(clearOptions?.broadcast)
    const shouldRedirect = clearOptions?.redirectToLogin ?? true

    rotateAbortController()
    store.getState().clearSession({
      revokedReasonMessage,
      bumpVersion: true,
    })
    store.getState().setInitialized(true)

    await queryClient.cancelQueries()
    queryClient.clear()

    if (shouldBroadcast) {
      coordinator.broadcastSessionLoggedOut(revokedReasonMessage)
    }

    onSessionSyncedFn?.(null)

    if (shouldRedirect) {
      navigateTo(SESSION_ROUTES.login)
    }
  }

  async function switchSession(switchOptions: SwitchSessionOptions): Promise<CurrentSessionResponse> {
    const { accessToken, expiresIn, targetRoute, broadcast = true } = switchOptions

    // 1. 递增会话代次并取消所有进行中的旧会话请求
    rotateAbortController()
    const nextVersion = store.getState().bumpSessionVersion()

    // 2. 取消并清空 TanStack Query 缓存
    await queryClient.cancelQueries()
    queryClient.clear()

    // 3. 重置会话级状态并写入新访问令牌（仅内存）
    coordinator.clearFailureMarker()
    store.getState().setRevokedReasonMessage(null)
    store.getState().setSession(null)
    store.getState().setAccessToken(accessToken, expiresIn, now())

    // 4. 在新会话代次下拉取最新当前会话
    const response = await fetchCurrentSessionInternal()
    if (store.getState().sessionVersion !== nextVersion) {
      throw new StaleSessionResponseError(nextVersion, store.getState().sessionVersion)
    }

    store.getState().setSession(response.data)
    store.getState().setInitialized(true)
    queryClient.setQueryData(getGetCurrentSessionQueryKey(), response)

    // 5. 广播其他标签页执行同步切换
    if (broadcast) {
      coordinator.broadcastSessionSwitched({
        accessToken,
        expiresIn,
        targetRoute,
      })
    }

    onSessionSyncedFn?.(response.data)

    if (targetRoute !== undefined) {
      navigateTo(targetRoute)
    }

    return response.data
  }

  const coordinator = createSessionCoordinator({
    tabId: options?.tabId,
    now,
    lockProvider: options?.lockProvider,
    broadcastChannel: options?.broadcastChannel,
    getTokenSnapshot: () => {
      const state = store.getState()
      return {
        accessToken: state.accessToken,
        tokenExpiresAt: state.tokenExpiresAt,
      }
    },
    performRefreshRequest: async () => {
      const result = await scopedApiFetch<{ data: RefreshSessionResponse; status: 200; headers: Headers }>(
        getRefreshSessionUrl(),
        {
          method: 'POST',
          skipAuth: true,
          skipErrorHandling: true,
          skipSessionVersionCheck: true,
        },
      )
      return result.data
    },
    extractRefreshError: (error) => {
      if (error instanceof ApiError) {
        return { code: error.code, message: error.response.message }
      }
      return null
    },
    createBroadcastFailureError: (code, message) => new ApiError(401, { code, message, detail: null }),
    onTokenRefreshed: ({ accessToken, expiresIn, sentAt }) => {
      store.getState().setAccessToken(accessToken, expiresIn, sentAt)
    },
    onRefreshFailure: async (error, { silentOnAuthRequired }) => {
      if (error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_REVOKED) {
        await clearAndResetSession({
          revokedReasonMessage: error.response.message || DEFAULT_REVOKED_MESSAGE,
          redirectToLogin: true,
          broadcast: false,
        })
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.AUTH_REQUIRED) {
        const hadActiveSession = store.getState().accessToken !== null || store.getState().session !== null
        if (!silentOnAuthRequired || hadActiveSession) {
          await clearAndResetSession({
            revokedReasonMessage: null,
            redirectToLogin: true,
            broadcast: false,
          })
        } else {
          store.getState().setInitialized(true)
        }
      }
    },
    onRemoteSessionSwitched: async (message) => {
      try {
        const latestSession = await switchSession({
          accessToken: message.accessToken,
          expiresIn: message.expiresIn,
          targetRoute: message.targetRoute,
          broadcast: false,
        })
        if (message.targetRoute === undefined) {
          navigateTo(resolveDefaultRouteForSession(latestSession))
        }
      } catch (error) {
        if (isStaleSessionResponseError(error)) {
          return
        }
      }
    },
    onRemoteSessionLoggedOut: async (message) => {
      await clearAndResetSession({
        revokedReasonMessage: message.reasonMessage,
        redirectToLogin: true,
        broadcast: false,
      })
    },
    onRemoteRefreshFailed: async (message) => {
      if (message.code === ErrorCode.AUTH_SESSION_REVOKED) {
        await clearAndResetSession({
          revokedReasonMessage: message.message || DEFAULT_REVOKED_MESSAGE,
          redirectToLogin: true,
          broadcast: false,
        })
        return
      }
      if (message.code === ErrorCode.AUTH_REQUIRED) {
        const hadActiveSession = store.getState().accessToken !== null || store.getState().session !== null
        if (hadActiveSession) {
          await clearAndResetSession({
            revokedReasonMessage: null,
            redirectToLogin: true,
            broadcast: false,
          })
        } else {
          store.getState().setInitialized(true)
        }
      }
    },
    onRefreshingChange: (isRefreshing) => {
      store.getState().setRefreshing(isRefreshing)
    },
  })

  async function refreshAccessToken(refreshOptions?: RefreshTokenOptions): Promise<RefreshSessionResponse> {
    return coordinator.refresh(refreshOptions)
  }

  async function handleSessionStale(context: {
    error: ApiError
    failedToken: string | null
    requestSessionVersion: number | null
  }): Promise<void> {
    if (context.requestSessionVersion !== null && store.getState().sessionVersion !== context.requestSessionVersion) {
      return
    }
    if (inFlightStaleRecovery !== null) {
      await inFlightStaleRecovery
      return
    }

    const recovery = (async () => {
      const refreshed = await refreshAccessToken({ failedToken: context.failedToken })
      const latestSession = await switchSession({
        accessToken: refreshed.access_token,
        expiresIn: refreshed.expires_in,
        broadcast: true,
      })
      if (latestSession.password_change_required) {
        navigateTo(SESSION_ROUTES.changePassword)
      } else if (latestSession.session_type === SessionType.pending_tenant) {
        navigateTo(SESSION_ROUTES.landing)
      }
    })()

    inFlightStaleRecovery = recovery
    try {
      await recovery
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (
        error instanceof ApiError &&
        (error.code === ErrorCode.AUTH_SESSION_REVOKED || error.code === ErrorCode.AUTH_REQUIRED)
      ) {
        return
      }
      throw error
    } finally {
      if (inFlightStaleRecovery === recovery) {
        inFlightStaleRecovery = null
      }
    }
  }

  const apiRuntime: ApiClientRuntime = {
    getAccessToken: () => store.getState().accessToken,
    getSessionVersion: () => store.getState().sessionVersion,
    getSessionAbortSignal: () => sessionAbortController.signal,
    refreshAccessToken: (refreshOptions) => refreshAccessToken(refreshOptions),
    onSessionRevoked: async (error) => {
      await clearAndResetSession({
        revokedReasonMessage: error.response.message || DEFAULT_REVOKED_MESSAGE,
        redirectToLogin: true,
        broadcast: true,
      })
    },
    onAuthRequired: async () => {
      await clearAndResetSession({
        revokedReasonMessage: null,
        redirectToLogin: true,
        broadcast: false,
      })
    },
    onSessionStale: (context) => handleSessionStale(context),
    onPasswordChangeRequired: () => {
      navigateTo(SESSION_ROUTES.changePassword)
    },
    onTenantSelectionRequired: () => {
      navigateTo(SESSION_ROUTES.landing)
    },
    onPermissionDenied: async (error) => {
      notifierFn?.({
        level: 'error',
        code: ErrorCode.PERMISSION_DENIED,
        message: error.response.message,
      })
      if (store.getState().accessToken !== null) {
        try {
          const latestSession = await syncCurrentSession()
          onSessionSyncedFn?.(latestSession)
        } catch {
          // 若重拉会话时本身触发了会话失效或切换，已由对应错误分支处理，不覆盖原始 PERMISSION_DENIED 错误
        }
      }
    },
  }

  runtimeRef = apiRuntime

  async function initializeSession(): Promise<CurrentSessionResponse | null> {
    if (store.getState().initialized) {
      return store.getState().session
    }
    if (inFlightInit !== null) {
      return inFlightInit
    }

    const execution = (async (): Promise<CurrentSessionResponse | null> => {
      try {
        if (store.getState().accessToken === null) {
          await refreshAccessToken({ failedToken: null, silentOnAuthRequired: true })
        }

        if (store.getState().session !== null) {
          store.getState().setInitialized(true)
          return store.getState().session
        }

        const current = await syncCurrentSession()
        store.getState().setInitialized(true)
        return current
      } catch (error) {
        if (isStaleSessionResponseError(error)) {
          return store.getState().session
        }
        store.getState().setInitialized(true)
        return null
      }
    })()

    inFlightInit = execution
    try {
      return await execution
    } finally {
      if (inFlightInit === execution) {
        inFlightInit = null
      }
    }
  }

  async function logoutSession(): Promise<void> {
    let unexpectedError: Error | null = null
    if (store.getState().accessToken !== null) {
      try {
        await scopedApiFetch(getLogoutUrl(), {
          method: 'POST',
          skipErrorHandling: true,
          skipSessionVersionCheck: true,
        })
      } catch (error) {
        const isExpectedAuthState =
          error instanceof ApiError &&
          (error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.AUTH_TOKEN_EXPIRED)
        if (!isExpectedAuthState) {
          unexpectedError = error instanceof Error ? error : new Error(String(error))
        }
      }
    }

    await clearAndResetSession({
      revokedReasonMessage: null,
      redirectToLogin: true,
      broadcast: true,
    })

    if (unexpectedError !== null) {
      throw unexpectedError
    }
  }

  return {
    tabId: coordinator.tabId,
    store,
    queryClient,
    apiFetch: scopedApiFetch,
    apiRuntime,
    initializeSession,
    refreshAccessToken,
    syncCurrentSession,
    switchSession,
    clearAndResetSession,
    logoutSession,
    setNavigator(navigator) {
      navigatorFn = navigator
    },
    setNotifier(notifier) {
      notifierFn = notifier
    },
    setOnSessionSynced(handler) {
      onSessionSyncedFn = handler
    },
    dispose() {
      sessionAbortController.abort()
      coordinator.dispose()
    },
  }
}

export const sessionManager = createSessionManager({
  store: sessionStore,
  queryClient: appQueryClient,
})

setDefaultApiRuntime(sessionManager.apiRuntime)
