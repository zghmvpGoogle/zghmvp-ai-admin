import type { QueryClient } from '@tanstack/react-query'

import {
  ErrorCode,
  SessionType,
  type CurrentSessionResponse,
  type ErrorResponseDetail,
  type SessionTokenResponse,
} from '@/api/generated/model'
import {
  getListPendingAnnouncementsQueryKey,
  getListPendingAnnouncementsUrl,
  type listPendingAnnouncementsResponseSuccess,
} from '@/api/generated/react-query/announcements/announcements'
import {
  getEnterPlatformUrl,
  getEnterSupportSessionUrl,
  getEnterTenantUrl,
  getGetCurrentSessionQueryKey,
  getGetCurrentSessionUrl,
  getLogoutUrl,
  getRefreshSessionUrl,
  type enterPlatformResponseSuccess,
  type enterSupportSessionResponseSuccess,
  type enterTenantResponseSuccess,
} from '@/api/generated/react-query/session/session'
import {
  ApiError,
  ContractError,
  createApiFetch,
  createApiStreamFetch,
  isStaleSessionResponseError,
  loadDefaultOperationContracts,
  setDefaultApiRuntime,
  StaleSessionResponseError,
  type ApiClientRuntime,
  type ApiFetchFn,
  type OperationContractsSource,
} from '@/lib/api-client'
import { createAnnouncementGate, type AnnouncementGate } from '@/lib/announcement-gate'
import { isChunkLoadError } from '@/lib/chunk-error'
import { appQueryClient, withTenantQueryKey } from '@/lib/query-client'
import {
  createSessionCoordinator,
  type RefreshedAccessToken,
  type RefreshTokenOptions,
  type SerializedRefreshFailure,
  type SessionBroadcastChannel,
  type SessionLockProvider,
} from '@/lib/session-coordinator'
import { createSseClient, setDefaultSseClient, type SseBackoffOptions, type SseClient } from '@/lib/sse'
import {
  createSessionStore,
  sessionStore,
  type SessionNotificationInput,
  type SessionStore,
  type SessionStoreState,
  type TokenSessionMeta,
} from '@/stores/session-store'

export const SESSION_ROUTES = {
  login: '/login',
  changePassword: '/change-password',
  landing: '/',
  selectTenant: '/select-tenant',
  maintenance: '/maintenance',
  platformDefault: '/platform/admins',
  tenantEmptyHome: '/workspace',
} as const

const TENANT_UNAVAILABLE_REASON_MESSAGES: Readonly<Record<string, string>> = {
  not_found: '目标租户不存在或暂不可用，请重新选择工作区',
  not_ready: '目标租户尚未开通完成，暂不可进入',
  disabled: '目标租户已停用，暂不可进入',
  expired: '目标租户已到期，暂不可进入',
  not_member: '您不是该租户的成员，请重新选择工作区',
  membership_disabled: '您在该租户的成员关系已停用，请重新选择工作区',
  profile_missing: '您在该租户中缺少员工资料，请联系租户管理员',
  support_access_ended: '排障授权已结束，请重新选择工作区',
}

export function resolveTenantUnavailableMessage(
  detail: ErrorResponseDetail | null | undefined,
  code: ErrorCode = ErrorCode.TENANT_UNAVAILABLE,
): string {
  const reason = detail !== null && detail !== undefined && typeof detail.reason === 'string' ? detail.reason : null
  const mappedMessage = reason !== null ? TENANT_UNAVAILABLE_REASON_MESSAGES[reason] : undefined
  if (mappedMessage !== undefined) {
    return mappedMessage
  }
  if (code === ErrorCode.TENANT_SELECTION_REQUIRED) {
    return '请先选择要进入的工作区'
  }
  return '当前工作区暂不可用，请重新选择工作区'
}

const DEFAULT_REVOKED_MESSAGE = '当前会话已失效，请重新登录'
const MAX_STALE_RECOVERY_ATTEMPTS = 2

export type SessionNotification = SessionNotificationInput
export type SessionNavigator = (path: string) => void
export type SessionNotifier = (notification: SessionNotification) => void
export type SessionSyncedHandler = (session: CurrentSessionResponse | null) => void
export type SessionSyncErrorHandler = (error: unknown) => void

export interface SwitchSessionOptions {
  accessToken: string
  expiresIn: number
  targetRoute?: string
  navigateToWorkspaceHome?: boolean
  broadcast?: boolean
  tokenMeta?: TokenSessionMeta
}

export interface ClearAndResetSessionOptions {
  revokedReasonMessage?: string | null
  redirectToLogin?: boolean
  broadcast?: boolean
}

export interface SelfCredentialHoldOptions {
  allowedPathname: string
  maxHoldMs?: number
}

export interface SelfCredentialHoldHandle {
  /** 标记自重置请求已完成并返回一次性凭据：此后连同原重置路径在内的全部鉴权请求均一律拦截 */
  markCredentialDisplayed: () => void
  /** 自重置请求失败时释放挂起：若挂起期间未收到服务端撤销则恢复 SSE，否则立即执行延后的撤销清理 */
  cancelIfNotRevoked: () => Promise<void>
  /** 一次性凭据弹窗关闭时终结会话：立即清空凭据、广播其他标签页并跳转登录页 */
  finalizeAndClearSession: (revokedReasonMessage?: string | null) => Promise<void>
}

export interface CreateSessionManagerOptions {
  store?: SessionStore
  queryClient?: QueryClient
  contracts?: OperationContractsSource
  fetchImpl?: typeof fetch
  sseFetchImpl?: typeof fetch
  sseBackoff?: SseBackoffOptions
  allowedOrigin?: string
  lockProvider?: SessionLockProvider
  broadcastChannel?: SessionBroadcastChannel
  peerHandoverTimeoutMs?: number
  tabId?: string
  now?: () => number
  getCurrentPathname?: () => string
  navigate?: SessionNavigator
  notify?: SessionNotifier
  onSessionSynced?: SessionSyncedHandler
  onSyncError?: SessionSyncErrorHandler
  /** 强制公告门禁单次核对的截止时间（毫秒），默认见 lib/announcement-gate。 */
  announcementGateCheckTimeoutMs?: number
}

export interface SessionManager {
  readonly tabId: string
  readonly store: SessionStore
  readonly queryClient: QueryClient
  readonly apiFetch: ApiFetchFn
  readonly apiStreamFetch: typeof fetch
  readonly apiRuntime: ApiClientRuntime
  readonly sseClient: SseClient
  readonly announcementGate: AnnouncementGate
  initializeSession: () => Promise<CurrentSessionResponse | null>
  refreshAccessToken: (options?: RefreshTokenOptions) => Promise<RefreshedAccessToken>
  syncCurrentSession: () => Promise<CurrentSessionResponse>
  switchSession: (options: SwitchSessionOptions) => Promise<CurrentSessionResponse>
  enterTenantWorkspace: (tenantId: string) => Promise<CurrentSessionResponse>
  enterSupportWorkspace: (grantId: string) => Promise<CurrentSessionResponse>
  enterPlatformWorkspace: () => Promise<CurrentSessionResponse>
  clearAndResetSession: (options?: ClearAndResetSessionOptions) => Promise<void>
  logoutSession: () => Promise<void>
  setNavigator: (navigator: SessionNavigator | null) => void
  setNotifier: (notifier: SessionNotifier | null) => void
  setOnSessionSynced: (handler: SessionSyncedHandler | null) => void
  setOnSyncError: (handler: SessionSyncErrorHandler | null) => void
  setGetCurrentPathname: (getter: (() => string) | null) => void
  pauseAutoRefresh: () => () => void
  isAutoRefreshPaused: () => boolean
  beginSelfCredentialHold: (options: SelfCredentialHoldOptions) => SelfCredentialHoldHandle
  subscribeAnnouncementAckRequired: (handler: (error: ApiError) => void) => () => void
  subscribeSessionReset: (handler: (reason: 'switch' | 'clear') => void) => () => void
  dispose: () => void
}

function getKnownServerWorkspace(state: SessionStoreState): TokenSessionMeta | null {
  if (state.session !== null) {
    return {
      sessionType: state.session.session_type,
      sessionVersion: state.session.session_version,
      tenantId: state.session.tenant?.tenant_id ?? null,
    }
  }
  if (state.tokenSessionType !== null && state.tokenSessionVersion !== null) {
    return {
      sessionType: state.tokenSessionType,
      sessionVersion: state.tokenSessionVersion,
      tenantId: state.tokenTenantId,
    }
  }
  return null
}

/** 受强制公告门禁约束的会话：租户工作会话，排障与需改密会话除外。 */
function isAnnouncementGatedSession(session: CurrentSessionResponse | null): boolean {
  return (
    session !== null &&
    session.session_type === SessionType.tenant &&
    session.tenant?.tenant_id != null &&
    session.support == null &&
    !session.password_change_required
  )
}

function isSseEligibleSession(session: CurrentSessionResponse | null): boolean {
  return (
    session !== null &&
    !session.password_change_required &&
    (session.session_type === SessionType.platform || session.session_type === SessionType.tenant)
  )
}

export function resolveDefaultRouteForSession(session: CurrentSessionResponse): string {
  if (session.password_change_required) {
    return SESSION_ROUTES.changePassword
  }
  if (session.session_type === SessionType.platform) {
    return session.menus[0]?.path ?? SESSION_ROUTES.platformDefault
  }
  if (session.session_type === SessionType.tenant) {
    return session.menus[0]?.path ?? SESSION_ROUTES.tenantEmptyHome
  }
  return SESSION_ROUTES.selectTenant
}

function serializeRefreshError(error: unknown): SerializedRefreshFailure {
  if (error instanceof ApiError) {
    return {
      kind: 'api_error',
      status: error.status,
      code: error.code,
      message: error.response.message,
      detail: error.response.detail ?? null,
    }
  }
  if (error instanceof ContractError) {
    return {
      kind: 'contract_error',
      status: error.status,
      rawBody: error.rawBody,
      message: error.message,
    }
  }
  if (error instanceof Error) {
    return {
      kind: 'network_error',
      name: error.name,
      message: error.message,
    }
  }
  return {
    kind: 'network_error',
    name: 'Error',
    message: String(error),
  }
}

function deserializeRefreshError(failure: SerializedRefreshFailure): Error {
  switch (failure.kind) {
    case 'api_error':
      return new ApiError(failure.status, {
        code: failure.code,
        message: failure.message,
        detail: failure.detail,
      })
    case 'contract_error':
      return new ContractError(failure.status, failure.rawBody, failure.message)
    case 'network_error': {
      const error = failure.name === 'TypeError' ? new TypeError(failure.message) : new Error(failure.message)
      error.name = failure.name
      return error
    }
  }
}

export function createSessionManager(options?: CreateSessionManagerOptions): SessionManager {
  const store = options?.store ?? createSessionStore()
  const queryClient = options?.queryClient ?? appQueryClient
  const contracts = options?.contracts ?? loadDefaultOperationContracts
  const now = options?.now ?? Date.now

  let navigatorFn: SessionNavigator | null = options?.navigate ?? null
  let notifierFn: SessionNotifier | null = options?.notify ?? null
  let onSessionSyncedFn: SessionSyncedHandler | null = options?.onSessionSynced ?? null
  let onSyncErrorFn: SessionSyncErrorHandler | null = options?.onSyncError ?? null
  let getPathnameFn: (() => string) | null = options?.getCurrentPathname ?? null

  let sessionAbortController = new AbortController()
  let inFlightInit: { epoch: number; promise: Promise<CurrentSessionResponse | null> } | null = null
  let inFlightStaleRecovery: { epoch: number; promise: Promise<void> } | null = null
  let inFlightRefreshSwitch: { localVersion: number; promise: Promise<CurrentSessionResponse> } | null = null
  let inFlightSseSessionSync: Promise<void> | null = null
  let lastRefreshSwitchLocalVersion: number | null = null
  let lastReadyLocalVersion: number | null = null
  let autoRefreshPauseCount = 0
  let activeSelfCredentialHold: {
    epoch: number
    allowedPathname: string
    credentialDisplayed: boolean
    deferredRevokeMessage: string | null
    hasDeferredRevoke: boolean
    timeoutId: ReturnType<typeof globalThis.setTimeout> | null
    releasePause: () => void
  } | null = null
  const announcementAckListeners = new Set<(error: ApiError) => void>()
  const sessionResetListeners = new Set<(reason: 'switch' | 'clear') => void>()

  function clearActiveSelfCredentialHold(): typeof activeSelfCredentialHold {
    const current = activeSelfCredentialHold
    if (current === null) {
      return null
    }
    activeSelfCredentialHold = null
    if (current.timeoutId !== null) {
      globalThis.clearTimeout(current.timeoutId)
    }
    current.releasePause()
    return current
  }

  function deferRevocationIfHoldingSelfCredential(reasonMessage: string | null, epoch?: number | null): boolean {
    if (activeSelfCredentialHold === null) {
      return false
    }
    const liveEpoch = store.getState().sessionVersion
    if (activeSelfCredentialHold.epoch !== liveEpoch) {
      clearActiveSelfCredentialHold()
      return false
    }
    if (epoch !== undefined && epoch !== null && epoch !== liveEpoch) {
      return false
    }
    activeSelfCredentialHold.hasDeferredRevoke = true
    if (reasonMessage !== null && reasonMessage.length > 0) {
      activeSelfCredentialHold.deferredRevokeMessage = reasonMessage
    }
    return true
  }

  function notifySessionReset(reason: 'switch' | 'clear'): void {
    for (const listener of [...sessionResetListeners]) {
      try {
        listener(reason)
      } catch {
        // 清理回调异常不得阻断会话切换与旧租户隔离
      }
    }
  }

  function rotateAbortController(): void {
    sessionAbortController.abort()
    sessionAbortController = new AbortController()
  }

  function navigateTo(path: string): void {
    navigatorFn?.(path)
  }

  function getCurrentPathname(): string {
    if (getPathnameFn !== null) {
      return getPathnameFn()
    }
    if (typeof window !== 'undefined') {
      return window.location.pathname
    }
    return '/'
  }

  function emitNotification(notification: SessionNotification): void {
    store.getState().pushNotification(notification)
    notifierFn?.(notification)
  }

  let runtimeRef: ApiClientRuntime | null = null
  const scopedApiFetch = createApiFetch(contracts, {
    getRuntime: () => runtimeRef,
    fetchImpl: options?.fetchImpl,
    allowedOrigin: options?.allowedOrigin,
  })
  const announcementGate = createAnnouncementGate({
    isGatedSession: () => isAnnouncementGatedSession(store.getState().session),
    isBlocked: () => store.getState().announcementAckBlocked,
    setBlocked: () => {
      store.getState().setAnnouncementAckBlocked(true)
    },
    getSessionVersion: () => store.getState().sessionVersion,
    checkPending: async (signal) => {
      const tenantId = store.getState().session?.tenant?.tenant_id ?? null
      const response = await scopedApiFetch<listPendingAnnouncementsResponseSuccess>(getListPendingAnnouncementsUrl(), {
        method: 'GET',
        signal,
      })
      return {
        hasEnforcedUrgent: response.data.urgent_pending.some((item) => item.enforced),
        commit: () => {
          queryClient.setQueryData(withTenantQueryKey(getListPendingAnnouncementsQueryKey(), tenantId), response)
        },
      }
    },
    subscribeSession: (listener) => store.subscribe(listener),
    checkTimeoutMs: options?.announcementGateCheckTimeoutMs,
  })
  const handleConnectivityLost = () => {
    // 断网期间错过的事件无从得知；React Query 联网恢复补拉晚于本处作废，必经重新核对
    announcementGate.invalidate()
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('offline', handleConnectivityLost)
  }

  const scopedApiStreamFetch = createApiStreamFetch({
    getRuntime: () => runtimeRef,
    fetchImpl: options?.fetchImpl,
    allowedOrigin: options?.allowedOrigin,
  })

  async function fetchCurrentSessionInternal(fetchOptions?: { skipStaleErrorHandling?: boolean }): Promise<{
    data: CurrentSessionResponse
    status: 200
    headers: Headers
  }> {
    return scopedApiFetch<{ data: CurrentSessionResponse; status: 200; headers: Headers }>(getGetCurrentSessionUrl(), {
      method: 'GET',
      skipStaleErrorHandling: fetchOptions?.skipStaleErrorHandling,
    })
  }

  async function syncCurrentSession(syncOptions?: {
    skipStaleErrorHandling?: boolean
  }): Promise<CurrentSessionResponse> {
    const versionBeforeFetch = store.getState().sessionVersion
    const response = await fetchCurrentSessionInternal(syncOptions)
    if (store.getState().sessionVersion !== versionBeforeFetch) {
      throw new StaleSessionResponseError(versionBeforeFetch, store.getState().sessionVersion)
    }
    store.getState().setSession(response.data)
    store.getState().setLastSyncError(null)
    queryClient.setQueryData(getGetCurrentSessionQueryKey(), response)
    return response.data
  }

  async function clearAndResetSessionInternal(
    clearOptions?: ClearAndResetSessionOptions & { fromRemote?: boolean },
  ): Promise<void> {
    clearActiveSelfCredentialHold()
    const revokedReasonMessage = clearOptions?.revokedReasonMessage ?? null
    const shouldBroadcast = Boolean(clearOptions?.broadcast)
    const shouldRedirect = clearOptions?.redirectToLogin ?? true
    const fromRemote = Boolean(clearOptions?.fromRemote)

    // 1. 同一同步步内：中止旧请求、关闭旧 SSE 流、触发 AI 等订阅者收尾、取消并清空旧工作区缓存后，才清空内存凭据并推进本页会话代次
    sseClient.stop()
    notifySessionReset('clear')
    lastReadyLocalVersion = null
    rotateAbortController()
    const cancelledOldQueries = queryClient.cancelQueries()
    queryClient.clear()
    const nextLocalVersion = store.getState().clearSession({
      revokedReasonMessage,
      bumpVersion: true,
      initialized: true,
    })
    coordinator.notifyLocalVersionChanged(nextLocalVersion)

    // 2. 非远端触发的本地清空/登出推进跨页因果时钟，并立即广播其他标签页同步隔离
    const nextSyncClock = fromRemote ? coordinator.getSyncClock() : coordinator.advanceSyncClock()
    if (shouldBroadcast) {
      coordinator.broadcastSessionLoggedOut({
        sessionEpoch: nextSyncClock,
        reasonMessage: revokedReasonMessage,
      })
    }

    // 3. 等待旧请求取消落定后核对本页代次（缓存已在第 1 步同步清空，防并发新会话被误覆写）
    await cancelledOldQueries
    if (store.getState().sessionVersion !== nextLocalVersion) {
      return
    }

    onSessionSyncedFn?.(null)

    if (shouldRedirect) {
      navigateTo(SESSION_ROUTES.login)
    }
  }

  async function clearAndResetSession(clearOptions?: ClearAndResetSessionOptions): Promise<void> {
    await clearAndResetSessionInternal(clearOptions)
  }

  async function switchSessionInternal(
    switchOptions: SwitchSessionOptions & {
      fromRemote?: boolean
      skipStaleErrorHandling?: boolean
      tokenMeta?: TokenSessionMeta
    },
  ): Promise<CurrentSessionResponse> {
    const {
      accessToken,
      expiresIn,
      targetRoute,
      navigateToWorkspaceHome = false,
      broadcast = true,
      fromRemote = false,
      skipStaleErrorHandling,
      tokenMeta,
    } = switchOptions

    // 1. 同一同步步内：中止旧请求、关闭旧 SSE 流、触发 AI 等订阅者收尾、取消并清空旧工作区缓存后，才暴露新代次与新令牌；订阅者观测到新令牌时旧租户缓存必已不存在
    sseClient.stop()
    notifySessionReset('switch')
    lastReadyLocalVersion = null
    rotateAbortController()
    const cancelledOldQueries = queryClient.cancelQueries()
    queryClient.clear()
    const nextLocalVersion = store.getState().beginSessionTransition({
      accessToken,
      expiresInSeconds: expiresIn,
      nowMs: now(),
      tokenMeta,
    })
    coordinator.notifyLocalVersionChanged(nextLocalVersion)

    // 2. 服务端切换已确认：非远端触发时推进跨页因果时钟，不等本页 /me 完成即刻广播其他标签页同步隔离
    const nextSyncClock = fromRemote ? coordinator.getSyncClock() : coordinator.advanceSyncClock()
    if (broadcast) {
      coordinator.broadcastSessionSwitched({
        sessionEpoch: nextSyncClock,
        accessToken,
        expiresIn,
        sessionType: tokenMeta?.sessionType,
        sessionVersion: tokenMeta?.sessionVersion,
        tenantId: tokenMeta?.tenantId,
        targetRoute,
      })
    }

    // 3. 等待旧请求取消落定后核对本页代次（缓存已在第 1 步同步清空）
    await cancelledOldQueries
    if (store.getState().sessionVersion !== nextLocalVersion) {
      throw new StaleSessionResponseError(nextLocalVersion, store.getState().sessionVersion)
    }

    // 4. 在新会话代次下拉取最新当前会话；失败时保持 initialized=false 并暴露错误以便重试
    try {
      const response = await fetchCurrentSessionInternal({ skipStaleErrorHandling })
      if (store.getState().sessionVersion !== nextLocalVersion) {
        throw new StaleSessionResponseError(nextLocalVersion, store.getState().sessionVersion)
      }

      store.getState().setSession(response.data)
      store.getState().setInitialized(true)
      store.getState().setLastSyncError(null)
      queryClient.setQueryData(getGetCurrentSessionQueryKey(), response)

      if (isSseEligibleSession(response.data)) {
        sseClient.start()
      }

      onSessionSyncedFn?.(response.data)

      if (targetRoute !== undefined) {
        navigateTo(targetRoute)
      } else if (navigateToWorkspaceHome) {
        navigateTo(resolveDefaultRouteForSession(response.data))
      }

      return response.data
    } catch (error) {
      if (isStaleSessionResponseError(error) || store.getState().sessionVersion !== nextLocalVersion) {
        throw isStaleSessionResponseError(error)
          ? error
          : new StaleSessionResponseError(nextLocalVersion, store.getState().sessionVersion)
      }
      store.getState().setInitialized(false)
      const isExpectedStaleRetry =
        Boolean(skipStaleErrorHandling) && error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_STALE
      if (!isExpectedStaleRetry) {
        store.getState().setLastSyncError(error instanceof Error ? error.message : String(error))
        onSyncErrorFn?.(error)
        onSessionSyncedFn?.(null)
      }
      throw error
    }
  }

  async function switchSession(switchOptions: SwitchSessionOptions): Promise<CurrentSessionResponse> {
    return switchSessionInternal(switchOptions)
  }

  async function enterTenantWorkspace(tenantId: string): Promise<CurrentSessionResponse> {
    coordinator.ensureConnected()
    const response = await scopedApiFetch<enterTenantResponseSuccess>(getEnterTenantUrl(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tenant_id: tenantId }),
    })
    return switchSessionInternal({
      accessToken: response.data.access_token,
      expiresIn: response.data.expires_in,
      tokenMeta: {
        sessionType: response.data.session_type,
        sessionVersion: response.data.session_version,
        tenantId: response.data.tenant_id ?? tenantId,
      },
      navigateToWorkspaceHome: true,
      broadcast: true,
    })
  }

  async function enterSupportWorkspace(grantId: string): Promise<CurrentSessionResponse> {
    coordinator.ensureConnected()
    const response = await scopedApiFetch<enterSupportSessionResponseSuccess>(getEnterSupportSessionUrl(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ grant_id: grantId }),
    })
    return switchSessionInternal({
      accessToken: response.data.access_token,
      expiresIn: response.data.expires_in,
      tokenMeta: {
        sessionType: response.data.session_type,
        sessionVersion: response.data.session_version,
        tenantId: response.data.tenant_id ?? null,
      },
      navigateToWorkspaceHome: true,
      broadcast: true,
    })
  }

  async function enterPlatformWorkspace(): Promise<CurrentSessionResponse> {
    coordinator.ensureConnected()
    const response = await scopedApiFetch<enterPlatformResponseSuccess>(getEnterPlatformUrl(), {
      method: 'POST',
    })
    return switchSessionInternal({
      accessToken: response.data.access_token,
      expiresIn: response.data.expires_in,
      tokenMeta: {
        sessionType: response.data.session_type,
        sessionVersion: response.data.session_version,
        tenantId: response.data.tenant_id ?? null,
      },
      navigateToWorkspaceHome: true,
      broadcast: true,
    })
  }

  const coordinator = createSessionCoordinator({
    tabId: options?.tabId,
    now,
    lockProvider: options?.lockProvider,
    broadcastChannel: options?.broadcastChannel,
    peerHandoverTimeoutMs: options?.peerHandoverTimeoutMs,
    getLocalSessionVersion: () => store.getState().sessionVersion,
    getTokenSnapshot: () => {
      const state = store.getState()
      return {
        accessToken: state.accessToken,
        tokenExpiresAt: state.tokenExpiresAt,
        sessionType: state.tokenSessionType ?? state.session?.session_type ?? null,
        sessionVersion: state.tokenSessionVersion ?? state.session?.session_version ?? null,
        tenantId: state.tokenSessionType !== null ? state.tokenTenantId : (state.session?.tenant?.tenant_id ?? null),
      }
    },
    performRefreshRequest: async () => {
      const result = await scopedApiFetch<{ data: SessionTokenResponse; status: 200; headers: Headers }>(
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
    serializeRefreshError,
    deserializeRefreshError,
    createStaleEpochError: (originEpoch, currentEpoch) => new StaleSessionResponseError(originEpoch, currentEpoch),
    onTokenRefreshed: ({
      accessToken,
      expiresIn,
      sessionType,
      sessionVersion,
      tenantId,
      sentAt,
      fromBroadcast,
      localVersion,
    }) => {
      const currentState = store.getState()
      if (localVersion !== null && currentState.sessionVersion !== localVersion) {
        return 'stale_ignored'
      }
      const tokenMeta: TokenSessionMeta = {
        sessionType,
        sessionVersion,
        tenantId,
      }
      const knownWorkspace = getKnownServerWorkspace(currentState)
      // 同会话单调版本防线：若本地已持有更高服务端 session_version，直接丢弃迟到的旧版本刷新结果，绝不回退覆盖
      if (knownWorkspace !== null && sessionVersion < knownWorkspace.sessionVersion) {
        return 'stale_ignored'
      }

      const workspaceOrVersionAdvanced =
        knownWorkspace !== null &&
        (sessionVersion > knownWorkspace.sessionVersion ||
          sessionType !== knownWorkspace.sessionType ||
          tenantId !== knownWorkspace.tenantId)

      if (workspaceOrVersionAdvanced) {
        // 服务端工作区或会话版本已推进（含刷新降级为 pending_tenant 或他页已切换租户）：
        // 立即同步触发统一切换（推进本地代次、中止在途旧请求、清空旧缓存），严禁在旧代次写入新工作区令牌或重试旧请求
        const switchPromise = switchSessionInternal({
          accessToken,
          expiresIn,
          tokenMeta,
          broadcast: !fromBroadcast,
          fromRemote: fromBroadcast,
          skipStaleErrorHandling: true,
        })
        const switchedLocalVersion = store.getState().sessionVersion
        lastRefreshSwitchLocalVersion = switchedLocalVersion
        const switchEntry = { localVersion: switchedLocalVersion, promise: switchPromise }
        inFlightRefreshSwitch = switchEntry
        void switchPromise
          .then((latestSession) => {
            if (store.getState().sessionVersion === switchedLocalVersion) {
              routeAfterStaleRecovery(latestSession)
            }
          })
          .catch((error: unknown) => {
            if (isStaleSessionResponseError(error) || isChunkLoadError(error)) {
              return
            }
            if (!(
              error instanceof ApiError &&
              (error.code === ErrorCode.AUTH_REQUIRED || error.code === ErrorCode.AUTH_SESSION_REVOKED)
            )) {
              emitNotification({
                level: 'error',
                code: error instanceof ApiError ? error.code : ErrorCode.INTERNAL_ERROR,
                message: '会话切换同步失败，请刷新或重试',
              })
            }
          })
          .finally(() => {
            if (inFlightRefreshSwitch === switchEntry) {
              inFlightRefreshSwitch = null
            }
          })
        return 'workspace_switched'
      }

      store.getState().setAccessToken(accessToken, expiresIn, sentAt, tokenMeta)
      return 'applied'
    },
    onRefreshFailure: async (error, { silentOnAuthRequired, localVersion, skipFailureSideEffects }) => {
      if (skipFailureSideEffects || store.getState().sessionVersion !== localVersion) {
        return
      }

      if (error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_REVOKED) {
        const hadActiveSession = store.getState().accessToken !== null || store.getState().session !== null
        if (silentOnAuthRequired && !hadActiveSession) {
          store.getState().clearSession({
            revokedReasonMessage: error.response.message || DEFAULT_REVOKED_MESSAGE,
            bumpVersion: false,
            initialized: true,
          })
          return
        }
        await clearAndResetSessionInternal({
          revokedReasonMessage: error.response.message || DEFAULT_REVOKED_MESSAGE,
          redirectToLogin: true,
          broadcast: false,
        })
        return
      }

      if (error instanceof ApiError && error.code === ErrorCode.AUTH_REQUIRED) {
        const hadActiveSession = store.getState().accessToken !== null || store.getState().session !== null
        if (!silentOnAuthRequired || hadActiveSession) {
          await clearAndResetSessionInternal({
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
      const known = getKnownServerWorkspace(store.getState())
      if (known !== null && message.sessionVersion !== undefined && message.sessionVersion < known.sessionVersion) {
        return
      }
      const remoteTokenMeta: TokenSessionMeta | undefined =
        message.sessionType !== undefined && message.sessionVersion !== undefined
          ? {
              sessionType: message.sessionType,
              sessionVersion: message.sessionVersion,
              tenantId: message.tenantId ?? null,
            }
          : undefined
      try {
        const latestSession = await switchSessionInternal({
          accessToken: message.accessToken,
          expiresIn: message.expiresIn,
          tokenMeta: remoteTokenMeta,
          targetRoute: message.targetRoute,
          broadcast: false,
          fromRemote: true,
        })
        if (message.targetRoute === undefined && coordinator.getSyncClock() === message.sessionEpoch) {
          navigateTo(resolveDefaultRouteForSession(latestSession))
        }
      } catch (error) {
        if (isStaleSessionResponseError(error) || isChunkLoadError(error)) {
          return
        }
        // 非鉴权终态故障（如网络错误/500）：switchSessionInternal 已置 initialized=false、记录 lastSyncError 并触发路由失效，此处补发可见提示
        if (!(
          error instanceof ApiError &&
          (error.code === ErrorCode.AUTH_REQUIRED || error.code === ErrorCode.AUTH_SESSION_REVOKED)
        )) {
          emitNotification({
            level: 'error',
            code: error instanceof ApiError ? error.code : ErrorCode.INTERNAL_ERROR,
            message: '会话切换同步失败，请刷新或重试',
          })
        }
      }
    },
    onRemoteSessionLoggedOut: async (message) => {
      if (deferRevocationIfHoldingSelfCredential(message.reasonMessage ?? null)) {
        return
      }
      await clearAndResetSessionInternal({
        revokedReasonMessage: message.reasonMessage,
        redirectToLogin: true,
        broadcast: false,
        fromRemote: true,
      })
    },
    onRemoteRefreshFailure: async (failure) => {
      if (failure.kind !== 'api_error') {
        return
      }
      const hadActiveSession = store.getState().accessToken !== null || store.getState().session !== null
      if (failure.code === ErrorCode.AUTH_SESSION_REVOKED) {
        if (hadActiveSession) {
          await clearAndResetSessionInternal({
            revokedReasonMessage: failure.message || DEFAULT_REVOKED_MESSAGE,
            redirectToLogin: true,
            broadcast: false,
            fromRemote: true,
          })
        } else {
          store.getState().clearSession({
            revokedReasonMessage: failure.message || DEFAULT_REVOKED_MESSAGE,
            bumpVersion: false,
            initialized: true,
          })
        }
        return
      }
      if (failure.code === ErrorCode.AUTH_REQUIRED) {
        if (hadActiveSession) {
          await clearAndResetSessionInternal({
            revokedReasonMessage: null,
            redirectToLogin: true,
            broadcast: false,
            fromRemote: true,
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

  async function refreshAccessToken(refreshOptions?: RefreshTokenOptions): Promise<RefreshedAccessToken> {
    return coordinator.refresh(refreshOptions)
  }

  function routeAfterStaleRecovery(latestSession: CurrentSessionResponse): void {
    if (latestSession.password_change_required) {
      navigateTo(SESSION_ROUTES.changePassword)
      return
    }
    if (latestSession.session_type === SessionType.pending_tenant) {
      navigateTo(SESSION_ROUTES.selectTenant)
      return
    }
    if (latestSession.session_type === SessionType.platform) {
      const currentPath = getCurrentPathname()
      if (!currentPath.startsWith('/platform')) {
        navigateTo(resolveDefaultRouteForSession(latestSession))
      }
      return
    }
    navigateTo(resolveDefaultRouteForSession(latestSession))
  }

  async function handleSessionStale(context: {
    error: ApiError
    failedToken: string | null
    requestSessionVersion: number | null
  }): Promise<void> {
    const startEpoch = store.getState().sessionVersion
    if (context.requestSessionVersion !== null && startEpoch !== context.requestSessionVersion) {
      return
    }
    if (inFlightStaleRecovery !== null && inFlightStaleRecovery.epoch === startEpoch) {
      await inFlightStaleRecovery.promise
      return
    }

    const recovery = (async () => {
      let currentFailedToken = context.failedToken
      let expectedEpoch = startEpoch

      for (let attempt = 0; attempt < MAX_STALE_RECOVERY_ATTEMPTS; attempt += 1) {
        const refreshed = await refreshAccessToken({
          failedToken: currentFailedToken,
          originEpoch: expectedEpoch,
        })
        const currentEpochAfterRefresh = store.getState().sessionVersion
        if (currentEpochAfterRefresh !== expectedEpoch) {
          if (inFlightRefreshSwitch !== null && inFlightRefreshSwitch.localVersion === currentEpochAfterRefresh) {
            try {
              await inFlightRefreshSwitch.promise
              return
            } catch (error) {
              if (
                error instanceof ApiError &&
                error.code === ErrorCode.AUTH_SESSION_STALE &&
                attempt + 1 < MAX_STALE_RECOVERY_ATTEMPTS
              ) {
                currentFailedToken = refreshed.access_token
                expectedEpoch = store.getState().sessionVersion
                continue
              }
              throw error
            }
          }
          return
        }

        try {
          const latestSession = await switchSessionInternal({
            accessToken: refreshed.access_token,
            expiresIn: refreshed.expires_in,
            tokenMeta: {
              sessionType: refreshed.session_type,
              sessionVersion: refreshed.session_version,
              tenantId: refreshed.tenant_id ?? null,
            },
            broadcast: true,
            skipStaleErrorHandling: true,
          })
          routeAfterStaleRecovery(latestSession)
          return
        } catch (error) {
          if (
            error instanceof ApiError &&
            error.code === ErrorCode.AUTH_SESSION_STALE &&
            attempt + 1 < MAX_STALE_RECOVERY_ATTEMPTS
          ) {
            currentFailedToken = refreshed.access_token
            expectedEpoch = store.getState().sessionVersion
            continue
          }
          throw error
        }
      }
    })()

    const entry = { epoch: startEpoch, promise: recovery }
    inFlightStaleRecovery = entry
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
      if (inFlightStaleRecovery === entry) {
        inFlightStaleRecovery = null
      }
    }
  }

  const apiRuntime: ApiClientRuntime = {
    getAccessToken: () => store.getState().accessToken,
    getSessionVersion: () => store.getState().sessionVersion,
    getServerWorkspace: () => getKnownServerWorkspace(store.getState()),
    getSessionAbortSignal: () => sessionAbortController.signal,
    isRequestBlockedByHold: (method, pathname) => {
      if (activeSelfCredentialHold === null) {
        return false
      }
      if (activeSelfCredentialHold.epoch !== store.getState().sessionVersion) {
        clearActiveSelfCredentialHold()
        return false
      }
      if (
        !activeSelfCredentialHold.credentialDisplayed &&
        method.toUpperCase() === 'POST' &&
        pathname === activeSelfCredentialHold.allowedPathname
      ) {
        return false
      }
      return true
    },
    guardAnnouncementGate: (method, pathname, waitStartedAt) =>
      announcementGate.guardRequest(method, pathname, waitStartedAt),
    refreshAccessToken: (refreshOptions) => refreshAccessToken(refreshOptions),
    onSessionRevoked: async (error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      if (deferRevocationIfHoldingSelfCredential(error.response.message || DEFAULT_REVOKED_MESSAGE, originEpoch)) {
        return
      }
      await clearAndResetSessionInternal({
        revokedReasonMessage: error.response.message || DEFAULT_REVOKED_MESSAGE,
        redirectToLogin: true,
        broadcast: true,
      })
    },
    onAuthRequired: async (_error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      if (deferRevocationIfHoldingSelfCredential(null, originEpoch)) {
        return
      }
      await clearAndResetSessionInternal({
        revokedReasonMessage: null,
        redirectToLogin: true,
        broadcast: false,
      })
    },
    onSessionStale: (context) => handleSessionStale(context),
    onPasswordChangeRequired: (_error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      navigateTo(SESSION_ROUTES.changePassword)
    },
    onTenantSelectionRequired: (error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      store
        .getState()
        .setWorkspaceUnavailableMessage(
          resolveTenantUnavailableMessage(error.detail, ErrorCode.TENANT_SELECTION_REQUIRED),
        )
      navigateTo(SESSION_ROUTES.selectTenant)
    },
    onTenantUnavailable: (error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      store
        .getState()
        .setWorkspaceUnavailableMessage(resolveTenantUnavailableMessage(error.detail, ErrorCode.TENANT_UNAVAILABLE))
      navigateTo(SESSION_ROUTES.selectTenant)
    },
    onTenantMaintenance: (_error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      navigateTo(SESSION_ROUTES.maintenance)
    },
    onPermissionDenied: async (error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      emitNotification({
        level: 'error',
        code: ErrorCode.PERMISSION_DENIED,
        message: error.response.message,
      })
      if (store.getState().accessToken !== null) {
        try {
          const latestSession = await syncCurrentSession()
          onSessionSyncedFn?.(latestSession)
        } catch (syncError) {
          if (isStaleSessionResponseError(syncError)) {
            return
          }
          const isHandledSessionTermination =
            syncError instanceof ApiError &&
            (syncError.code === ErrorCode.AUTH_REQUIRED || syncError.code === ErrorCode.AUTH_SESSION_REVOKED)
          if (!isHandledSessionTermination) {
            store.getState().setLastSyncError(syncError instanceof Error ? syncError.message : String(syncError))
            store.getState().setInitialized(false)
            onSyncErrorFn?.(syncError)
          }
        }
      }
    },
    onAnnouncementAckRequired: (error, originEpoch) => {
      if (originEpoch !== null && store.getState().sessionVersion !== originEpoch) {
        return
      }
      store.getState().triggerAnnouncementAckRequired()
      for (const listener of [...announcementAckListeners]) {
        listener(error)
      }
    },
  }

  runtimeRef = apiRuntime

  async function resyncCurrentSessionFromSse(): Promise<void> {
    if (inFlightSseSessionSync !== null) {
      await inFlightSseSessionSync
      return
    }
    if (store.getState().accessToken === null || autoRefreshPauseCount > 0) {
      return
    }
    const task = (async () => {
      try {
        const latestSession = await syncCurrentSession()
        onSessionSyncedFn?.(latestSession)
      } catch {
        // 瞬态失败或过时会话响应在 sse/api-client 层处理，不向事件分发器抛未捕获异常
      }
    })()
    inFlightSseSessionSync = task
    try {
      await task
    } finally {
      if (inFlightSseSessionSync === task) {
        inFlightSseSessionSync = null
      }
    }
  }

  const sseClient = createSseClient({
    fetchImpl: options?.sseFetchImpl ?? options?.fetchImpl,
    allowedOrigin: options?.allowedOrigin,
    ...options?.sseBackoff,
    getAccessToken: () => store.getState().accessToken,
    refreshAccessToken: (refreshOptions) => refreshAccessToken(refreshOptions),
    onBeforeEvent: () => {
      announcementGate.invalidate()
    },
    getSessionStamp: () => {
      const state = store.getState()
      const workspace = getKnownServerWorkspace(state)
      return {
        sessionType: workspace?.sessionType ?? null,
        sessionVersion: workspace?.sessionVersion ?? null,
        tenantId: workspace?.tenantId ?? null,
        localVersion: state.sessionVersion,
      }
    },
    onSessionClosed: async (event, originLocalVersion) => {
      if (store.getState().sessionVersion !== originLocalVersion) {
        return
      }
      if (event.data.reason === 'revoked') {
        await apiRuntime.onSessionRevoked(
          new ApiError(401, {
            code: ErrorCode.AUTH_SESSION_REVOKED,
            message: DEFAULT_REVOKED_MESSAGE,
            detail: null,
          }),
          originLocalVersion,
        )
        return
      }
      if (event.data.reason === 'stale') {
        await apiRuntime.onSessionStale({
          error: new ApiError(401, {
            code: ErrorCode.AUTH_SESSION_STALE,
            message: '会话状态已变更，正在同步最新工作区',
            detail: null,
          }),
          failedToken: store.getState().accessToken,
          requestSessionVersion: originLocalVersion,
        })
        return
      }
      const isSupportSession = store.getState().session?.support != null
      await apiRuntime.onTenantUnavailable?.(
        new ApiError(403, {
          code: ErrorCode.TENANT_UNAVAILABLE,
          message: isSupportSession ? '排障授权已结束，请重新选择工作区' : '当前工作区暂不可用，请重新选择工作区',
          detail: isSupportSession ? { reason: 'support_access_ended' } : null,
        }),
        originLocalVersion,
      )
    },
    onConnectError: async (error, originLocalVersion) => {
      if (store.getState().sessionVersion !== originLocalVersion) {
        return
      }
      switch (error.code) {
        case ErrorCode.AUTH_SESSION_REVOKED:
          await apiRuntime.onSessionRevoked(error, originLocalVersion)
          break
        case ErrorCode.AUTH_REQUIRED:
          await apiRuntime.onAuthRequired(error, originLocalVersion)
          break
        case ErrorCode.AUTH_SESSION_STALE:
          await apiRuntime.onSessionStale({
            error,
            failedToken: store.getState().accessToken,
            requestSessionVersion: originLocalVersion,
          })
          break
        case ErrorCode.PASSWORD_CHANGE_REQUIRED:
          await apiRuntime.onPasswordChangeRequired(error, originLocalVersion)
          break
        case ErrorCode.TENANT_SELECTION_REQUIRED:
          await apiRuntime.onTenantSelectionRequired(error, originLocalVersion)
          break
        case ErrorCode.TENANT_UNAVAILABLE:
          await apiRuntime.onTenantUnavailable?.(error, originLocalVersion)
          break
        case ErrorCode.TENANT_MAINTENANCE:
          await apiRuntime.onTenantMaintenance?.(error, originLocalVersion)
          break
        default:
          break
      }
    },
  })

  sseClient.subscribe('permissions.changed', () => {
    void resyncCurrentSessionFromSse()
  })
  sseClient.subscribe('config.changed', () => {
    void resyncCurrentSessionFromSse()
  })
  sseClient.subscribeResync(() => {
    const currentLocalVersion = store.getState().sessionVersion
    if (lastReadyLocalVersion === currentLocalVersion) {
      void resyncCurrentSessionFromSse()
    } else {
      lastReadyLocalVersion = currentLocalVersion
    }
  })

  async function initializeSession(): Promise<CurrentSessionResponse | null> {
    // 强校验浏览器必需能力：缺失时在发出任何 /session/refresh 之前立即抛错
    coordinator.ensureConnected()

    if (store.getState().initialized) {
      return store.getState().session
    }

    const startEpoch = store.getState().sessionVersion
    if (inFlightInit !== null && inFlightInit.epoch === startEpoch) {
      return inFlightInit.promise
    }

    const execution = (async (): Promise<CurrentSessionResponse | null> => {
      try {
        if (store.getState().accessToken === null) {
          await refreshAccessToken({
            failedToken: null,
            silentOnAuthRequired: true,
            originEpoch: startEpoch,
          })
        }

        if (store.getState().sessionVersion !== startEpoch) {
          return store.getState().session
        }

        if (store.getState().session !== null) {
          store.getState().setInitialized(true)
          store.getState().setLastSyncError(null)
          const existing = store.getState().session
          if (isSseEligibleSession(existing)) {
            sseClient.start()
          }
          return existing
        }

        const current = await syncCurrentSession()
        if (store.getState().sessionVersion !== startEpoch) {
          return store.getState().session
        }
        store.getState().setInitialized(true)
        store.getState().setLastSyncError(null)
        if (isSseEligibleSession(current)) {
          sseClient.start()
        }
        return current
      } catch (error) {
        if (isStaleSessionResponseError(error) || store.getState().sessionVersion !== startEpoch) {
          return store.getState().session
        }
        if (
          error instanceof ApiError &&
          (error.code === ErrorCode.AUTH_REQUIRED || error.code === ErrorCode.AUTH_SESSION_REVOKED)
        ) {
          store.getState().setInitialized(true)
          store.getState().setLastSyncError(null)
          return null
        }

        // 网络/5xx/429/契约错误绝不缓存为匿名态：保持 initialized=false 并 Fail-Fast 抛错以便重试
        store.getState().setInitialized(false)
        store.getState().setLastSyncError(error instanceof Error ? error.message : String(error))
        onSyncErrorFn?.(error)
        throw error
      }
    })()

    const entry = { epoch: startEpoch, promise: execution }
    inFlightInit = entry
    try {
      return await execution
    } finally {
      if (inFlightInit === entry) {
        inFlightInit = null
      }
    }
  }

  async function logoutSession(): Promise<void> {
    coordinator.ensureConnected()

    let logoutEpoch = store.getState().sessionVersion
    const assertLogoutEpoch = () => {
      const currentEpoch = store.getState().sessionVersion
      if (currentEpoch !== logoutEpoch) {
        throw new StaleSessionResponseError(logoutEpoch, currentEpoch)
      }
    }

    const completeLoggedOut = async (revokedReasonMessage: string | null) => {
      assertLogoutEpoch()
      await clearAndResetSessionInternal({
        revokedReasonMessage,
        redirectToLogin: true,
        broadcast: true,
      })
    }

    const refreshForLogout = async (
      failedToken: string | null,
    ): Promise<{ status: 'refreshed'; token: string } | { status: 'already_logged_out'; reason: string | null }> => {
      try {
        const refreshed = await coordinator.refresh({
          failedToken,
          originEpoch: logoutEpoch,
          skipFailureSideEffects: true,
        })
        const currentEpoch = store.getState().sessionVersion
        if (currentEpoch !== logoutEpoch) {
          // 本次刷新因服务端工作区/版本变化已同步完成切代与清旧缓存：退出流程可沿用该刷新触发的新代次继续 POST /logout
          if (lastRefreshSwitchLocalVersion === currentEpoch) {
            logoutEpoch = currentEpoch
          } else {
            throw new StaleSessionResponseError(logoutEpoch, currentEpoch)
          }
        }
        return { status: 'refreshed', token: refreshed.access_token }
      } catch (error) {
        if (isStaleSessionResponseError(error) || store.getState().sessionVersion !== logoutEpoch) {
          throw isStaleSessionResponseError(error)
            ? error
            : new StaleSessionResponseError(logoutEpoch, store.getState().sessionVersion)
        }
        if (error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_REVOKED) {
          return {
            status: 'already_logged_out',
            reason: error.response.message || DEFAULT_REVOKED_MESSAGE,
          }
        }
        if (error instanceof ApiError && error.code === ErrorCode.AUTH_REQUIRED) {
          return { status: 'already_logged_out', reason: null }
        }
        // 网络/5xx/429/契约错误严禁伪装成退出成功
        throw error
      }
    }

    let token = store.getState().accessToken
    let hasRefreshed = false

    if (token === null) {
      const preRefresh = await refreshForLogout(null)
      if (preRefresh.status === 'already_logged_out') {
        await completeLoggedOut(preRefresh.reason)
        return
      }
      token = preRefresh.token
      hasRefreshed = true
    }

    for (let attempt = 0; attempt < 2; attempt += 1) {
      assertLogoutEpoch()
      try {
        await scopedApiFetch(getLogoutUrl(), {
          method: 'POST',
          headers: { Authorization: `Bearer ${token}` },
          skipErrorHandling: true,
          skipSessionVersionCheck: false,
        })
        await completeLoggedOut(null)
        return
      } catch (error) {
        if (isStaleSessionResponseError(error) || store.getState().sessionVersion !== logoutEpoch) {
          throw isStaleSessionResponseError(error)
            ? error
            : new StaleSessionResponseError(logoutEpoch, store.getState().sessionVersion)
        }

        if (error instanceof ApiError) {
          if (error.code === ErrorCode.AUTH_SESSION_REVOKED) {
            await completeLoggedOut(error.response.message || DEFAULT_REVOKED_MESSAGE)
            return
          }

          if (error.code === ErrorCode.AUTH_REQUIRED && hasRefreshed) {
            await completeLoggedOut(null)
            return
          }

          const shouldRefreshAndRetry =
            !hasRefreshed &&
            (error.code === ErrorCode.AUTH_TOKEN_EXPIRED ||
              error.code === ErrorCode.AUTH_SESSION_STALE ||
              error.code === ErrorCode.AUTH_REQUIRED)

          if (shouldRefreshAndRetry) {
            const refreshedOutcome = await refreshForLogout(token)
            if (refreshedOutcome.status === 'already_logged_out') {
              await completeLoggedOut(refreshedOutcome.reason)
              return
            }
            token = refreshedOutcome.token
            hasRefreshed = true
            continue
          }
        }

        // 网络错误、5xx、429、契约错误或二次仍过期均严禁清空/广播/跳登录页，直接向调用方抛错
        throw error
      }
    }
  }

  return {
    get tabId(): string {
      return coordinator.tabId
    },
    store,
    queryClient,
    apiFetch: scopedApiFetch,
    announcementGate,
    apiStreamFetch: scopedApiStreamFetch,
    apiRuntime,
    sseClient,
    initializeSession,
    refreshAccessToken,
    syncCurrentSession,
    switchSession,
    enterTenantWorkspace,
    enterSupportWorkspace,
    enterPlatformWorkspace,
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
    setOnSyncError(handler) {
      onSyncErrorFn = handler
    },
    setGetCurrentPathname(getter) {
      getPathnameFn = getter
    },
    pauseAutoRefresh() {
      autoRefreshPauseCount += 1
      let released = false
      return () => {
        if (!released) {
          released = true
          autoRefreshPauseCount = Math.max(0, autoRefreshPauseCount - 1)
        }
      }
    },
    isAutoRefreshPaused() {
      return autoRefreshPauseCount > 0
    },
    beginSelfCredentialHold(holdOptions) {
      clearActiveSelfCredentialHold()
      const holdEpoch = store.getState().sessionVersion
      autoRefreshPauseCount += 1
      let pauseReleased = false
      const releasePause = () => {
        if (!pauseReleased) {
          pauseReleased = true
          autoRefreshPauseCount = Math.max(0, autoRefreshPauseCount - 1)
        }
      }
      sseClient.stop()
      const maxHoldMs = holdOptions.maxHoldMs ?? 15 * 60 * 1000
      const entry = {
        epoch: holdEpoch,
        allowedPathname: holdOptions.allowedPathname,
        credentialDisplayed: false,
        deferredRevokeMessage: null as string | null,
        hasDeferredRevoke: false,
        timeoutId: null as ReturnType<typeof globalThis.setTimeout> | null,
        releasePause,
      }
      entry.timeoutId = globalThis.setTimeout(() => {
        if (activeSelfCredentialHold === entry) {
          const message = entry.deferredRevokeMessage ?? '您的密码已重置，请使用临时密码重新登录并修改密码'
          void clearAndResetSessionInternal({
            revokedReasonMessage: message,
            redirectToLogin: true,
            broadcast: true,
          })
        }
      }, maxHoldMs)
      activeSelfCredentialHold = entry

      return {
        markCredentialDisplayed() {
          if (activeSelfCredentialHold === entry) {
            entry.credentialDisplayed = true
          }
        },
        async cancelIfNotRevoked() {
          if (activeSelfCredentialHold !== entry) {
            return
          }
          const released = clearActiveSelfCredentialHold()
          if (released?.hasDeferredRevoke) {
            await clearAndResetSessionInternal({
              revokedReasonMessage: released.deferredRevokeMessage ?? DEFAULT_REVOKED_MESSAGE,
              redirectToLogin: true,
              broadcast: true,
            })
            return
          }
          const currentSession = store.getState().session
          if (store.getState().accessToken !== null && isSseEligibleSession(currentSession)) {
            sseClient.start()
          }
        },
        async finalizeAndClearSession(revokedReasonMessage) {
          const released = activeSelfCredentialHold === entry ? clearActiveSelfCredentialHold() : null
          const finalMessage =
            revokedReasonMessage ??
            released?.deferredRevokeMessage ??
            '您的密码已重置，请使用临时密码重新登录并修改密码'
          await clearAndResetSessionInternal({
            revokedReasonMessage: finalMessage,
            redirectToLogin: true,
            broadcast: true,
          })
        },
      }
    },
    subscribeAnnouncementAckRequired(handler) {
      announcementAckListeners.add(handler)
      return () => {
        announcementAckListeners.delete(handler)
      }
    },
    subscribeSessionReset(handler) {
      sessionResetListeners.add(handler)
      return () => {
        sessionResetListeners.delete(handler)
      }
    },
    dispose() {
      clearActiveSelfCredentialHold()
      if (typeof window !== 'undefined') {
        window.removeEventListener('offline', handleConnectivityLost)
      }
      announcementGate.dispose()
      sseClient.stop()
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
setDefaultSseClient(sessionManager.sseClient)
