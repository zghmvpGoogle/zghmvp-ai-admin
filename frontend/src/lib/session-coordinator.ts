import { ErrorCode, type RefreshSessionResponse } from '@/api/generated/model'

export const SESSION_REFRESH_LOCK_NAME = 'zghmvp-session-refresh'
export const SESSION_BROADCAST_CHANNEL_NAME = 'zghmvp-session-sync'

export interface TokenRefreshedMessage {
  type: 'token_refreshed'
  senderId: string
  sentAt: number
  accessToken: string
  expiresIn: number
  previousToken: string | null
}

export interface SessionSwitchedMessage {
  type: 'session_switched'
  senderId: string
  sentAt: number
  accessToken: string
  expiresIn: number
  targetRoute?: string
}

export interface SessionLoggedOutMessage {
  type: 'session_logged_out'
  senderId: string
  sentAt: number
  reasonMessage: string | null
}

export interface RefreshFailedMessage {
  type: 'refresh_failed'
  senderId: string
  sentAt: number
  code: ErrorCode
  message: string
}

export type SessionBroadcastMessage =
  TokenRefreshedMessage | SessionSwitchedMessage | SessionLoggedOutMessage | RefreshFailedMessage

export interface SessionLockProvider {
  request<T>(name: string, callback: () => Promise<T>): Promise<T>
}

export interface SessionBroadcastChannel {
  postMessage(message: SessionBroadcastMessage): void
  subscribe(listener: (message: SessionBroadcastMessage) => void): () => void
  close(): void
}

const VALID_ERROR_CODES = new Set<string>(Object.values(ErrorCode))

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

export function isSessionBroadcastMessage(value: unknown): value is SessionBroadcastMessage {
  if (!isRecord(value)) return false
  if (typeof value.type !== 'string' || typeof value.senderId !== 'string' || typeof value.sentAt !== 'number') {
    return false
  }

  switch (value.type) {
    case 'token_refreshed':
      return (
        typeof value.accessToken === 'string' &&
        typeof value.expiresIn === 'number' &&
        (value.previousToken === null || typeof value.previousToken === 'string')
      )
    case 'session_switched':
      return (
        typeof value.accessToken === 'string' &&
        typeof value.expiresIn === 'number' &&
        (value.targetRoute === undefined || typeof value.targetRoute === 'string')
      )
    case 'session_logged_out':
      return value.reasonMessage === null || typeof value.reasonMessage === 'string'
    case 'refresh_failed':
      return typeof value.code === 'string' && VALID_ERROR_CODES.has(value.code) && typeof value.message === 'string'
    default:
      return false
  }
}

export function createInMemoryLockProvider(): SessionLockProvider {
  const queues = new Map<string, Promise<void>>()

  return {
    async request<T>(name: string, callback: () => Promise<T>): Promise<T> {
      const previous = queues.get(name) ?? Promise.resolve()
      let releaseCurrent!: () => void
      const current = new Promise<void>((resolve) => {
        releaseCurrent = resolve
      })
      const chained = previous.then(() => current)
      queues.set(name, chained)

      await previous
      try {
        return await callback()
      } finally {
        releaseCurrent()
        if (queues.get(name) === chained) {
          queues.delete(name)
        }
      }
    },
  }
}

export function createBrowserLockProvider(): SessionLockProvider {
  const fallback = createInMemoryLockProvider()

  return {
    request<T>(name: string, callback: () => Promise<T>): Promise<T> {
      const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
      if (locks && typeof locks.request === 'function') {
        return locks.request(name, () => callback())
      }
      return fallback.request(name, callback)
    },
  }
}

export function createBrowserBroadcastChannel(
  channelName: string = SESSION_BROADCAST_CHANNEL_NAME,
): SessionBroadcastChannel {
  if (typeof BroadcastChannel !== 'function') {
    return {
      postMessage() {},
      subscribe() {
        return () => {}
      },
      close() {},
    }
  }

  const channel = new BroadcastChannel(channelName)
  const listeners = new Set<(message: SessionBroadcastMessage) => void>()

  const handleMessage = (event: MessageEvent<unknown>) => {
    if (!isSessionBroadcastMessage(event.data)) {
      return
    }
    for (const listener of listeners) {
      listener(event.data)
    }
  }

  channel.addEventListener('message', handleMessage)

  return {
    postMessage(message) {
      channel.postMessage(message)
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    close() {
      channel.removeEventListener('message', handleMessage)
      listeners.clear()
      channel.close()
    },
  }
}

function generateTabId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `tab-${String(Date.now())}-${String(Math.random()).slice(2)}`
}

export interface TokenSnapshot {
  accessToken: string | null
  tokenExpiresAt: number | null
}

export interface RefreshTokenOptions {
  failedToken?: string | null
  silentOnAuthRequired?: boolean
}

export interface RefreshErrorInfo {
  code: ErrorCode
  message: string
}

export interface SessionCoordinatorOptions {
  tabId?: string
  now?: () => number
  lockProvider?: SessionLockProvider
  broadcastChannel?: SessionBroadcastChannel
  getTokenSnapshot: () => TokenSnapshot
  performRefreshRequest: () => Promise<RefreshSessionResponse>
  extractRefreshError: (error: unknown) => RefreshErrorInfo | null
  createBroadcastFailureError: (code: ErrorCode, message: string) => Error
  onTokenRefreshed: (payload: {
    accessToken: string
    expiresIn: number
    sentAt: number
    fromBroadcast: boolean
  }) => void
  onRefreshFailure: (error: unknown, context: { silentOnAuthRequired: boolean }) => Promise<void> | void
  onRemoteSessionSwitched: (message: SessionSwitchedMessage) => Promise<void> | void
  onRemoteSessionLoggedOut: (message: SessionLoggedOutMessage) => Promise<void> | void
  onRemoteRefreshFailed: (message: RefreshFailedMessage) => Promise<void> | void
  onRefreshingChange?: (isRefreshing: boolean) => void
}

export interface SessionCoordinator {
  readonly tabId: string
  refresh: (options?: RefreshTokenOptions) => Promise<RefreshSessionResponse>
  broadcastSessionSwitched: (payload: { accessToken: string; expiresIn: number; targetRoute?: string }) => void
  broadcastSessionLoggedOut: (reasonMessage: string | null) => void
  clearFailureMarker: () => void
  dispose: () => void
}

function computeRemainingSeconds(expiresAt: number | null, nowMs: number): number {
  if (expiresAt === null) {
    return 1
  }
  return Math.max(1, Math.floor((expiresAt - nowMs) / 1000))
}

export function createSessionCoordinator(options: SessionCoordinatorOptions): SessionCoordinator {
  const tabId = options.tabId ?? generateTabId()
  const now = options.now ?? Date.now
  const lockProvider = options.lockProvider ?? createBrowserLockProvider()
  const broadcastChannel = options.broadcastChannel ?? createBrowserBroadcastChannel()

  let inFlightRefresh: Promise<RefreshSessionResponse> | null = null
  let latestBroadcastRefresh: TokenRefreshedMessage | null = null
  let latestBroadcastFailure: { code: ErrorCode; message: string; sentAt: number } | null = null

  const unsubscribe = broadcastChannel.subscribe((message) => {
    if (message.senderId === tabId) {
      return
    }

    switch (message.type) {
      case 'token_refreshed':
        latestBroadcastRefresh = message
        latestBroadcastFailure = null
        options.onTokenRefreshed({
          accessToken: message.accessToken,
          expiresIn: message.expiresIn,
          sentAt: message.sentAt,
          fromBroadcast: true,
        })
        break
      case 'session_switched':
        latestBroadcastFailure = null
        latestBroadcastRefresh = {
          type: 'token_refreshed',
          senderId: message.senderId,
          sentAt: message.sentAt,
          accessToken: message.accessToken,
          expiresIn: message.expiresIn,
          previousToken: null,
        }
        void options.onRemoteSessionSwitched(message)
        break
      case 'session_logged_out':
        latestBroadcastRefresh = null
        latestBroadcastFailure = {
          code: message.reasonMessage ? ErrorCode.AUTH_SESSION_REVOKED : ErrorCode.AUTH_REQUIRED,
          message: message.reasonMessage ?? '请先登录',
          sentAt: message.sentAt,
        }
        void options.onRemoteSessionLoggedOut(message)
        break
      case 'refresh_failed':
        latestBroadcastRefresh = null
        latestBroadcastFailure = {
          code: message.code,
          message: message.message,
          sentAt: message.sentAt,
        }
        void options.onRemoteRefreshFailed(message)
        break
    }
  })

  function findReusableToken(failedToken: string | null, requestStartedAt: number): RefreshSessionResponse | null {
    const currentNow = now()
    const snapshot = options.getTokenSnapshot()
    const currentToken = snapshot.accessToken
    const snapshotNotExpired = snapshot.tokenExpiresAt === null || snapshot.tokenExpiresAt > currentNow

    if (currentToken !== null && snapshotNotExpired) {
      if (failedToken !== null && currentToken !== failedToken) {
        return {
          access_token: currentToken,
          expires_in: computeRemainingSeconds(snapshot.tokenExpiresAt, currentNow),
        }
      }

      if (failedToken === null) {
        return {
          access_token: currentToken,
          expires_in: computeRemainingSeconds(snapshot.tokenExpiresAt, currentNow),
        }
      }
    }

    if (
      latestBroadcastRefresh !== null &&
      latestBroadcastRefresh.sentAt >= requestStartedAt &&
      latestBroadcastRefresh.accessToken !== failedToken
    ) {
      const expiresAt = latestBroadcastRefresh.sentAt + latestBroadcastRefresh.expiresIn * 1000
      if (expiresAt > currentNow) {
        return {
          access_token: latestBroadcastRefresh.accessToken,
          expires_in: computeRemainingSeconds(expiresAt, currentNow),
        }
      }
    }

    return null
  }

  async function refresh(refreshOptions?: RefreshTokenOptions): Promise<RefreshSessionResponse> {
    if (inFlightRefresh !== null) {
      return inFlightRefresh
    }

    const failedToken = refreshOptions?.failedToken ?? null
    const silentOnAuthRequired = Boolean(refreshOptions?.silentOnAuthRequired)
    const requestStartedAt = now()

    options.onRefreshingChange?.(true)

    const execution = (async (): Promise<RefreshSessionResponse> => {
      return lockProvider.request(SESSION_REFRESH_LOCK_NAME, async () => {
        // 先检查其他标签页是否刚刚刷新成功并广播了更新后的访问令牌
        const reusable = findReusableToken(failedToken, requestStartedAt)
        if (reusable !== null) {
          return reusable
        }

        // 若等待锁期间其他标签页已明确刷新失败或退出，直接复用失败结论，避免重复打后端
        if (
          latestBroadcastFailure !== null &&
          latestBroadcastFailure.sentAt >= requestStartedAt &&
          (latestBroadcastRefresh === null || latestBroadcastFailure.sentAt >= latestBroadcastRefresh.sentAt)
        ) {
          const failureError = options.createBroadcastFailureError(
            latestBroadcastFailure.code,
            latestBroadcastFailure.message,
          )
          await options.onRefreshFailure(failureError, { silentOnAuthRequired })
          throw failureError
        }

        try {
          const refreshed = await options.performRefreshRequest()
          const refreshedAt = now()
          latestBroadcastFailure = null
          options.onTokenRefreshed({
            accessToken: refreshed.access_token,
            expiresIn: refreshed.expires_in,
            sentAt: refreshedAt,
            fromBroadcast: false,
          })
          broadcastChannel.postMessage({
            type: 'token_refreshed',
            senderId: tabId,
            sentAt: refreshedAt,
            accessToken: refreshed.access_token,
            expiresIn: refreshed.expires_in,
            previousToken: failedToken,
          })
          // 让出一次微任务，确保同事件循环内等待锁的其他标签页在获得锁前先收到新令牌广播
          await Promise.resolve()
          return refreshed
        } catch (error) {
          const refreshError = options.extractRefreshError(error)
          if (
            refreshError !== null &&
            (refreshError.code === ErrorCode.AUTH_SESSION_REVOKED || refreshError.code === ErrorCode.AUTH_REQUIRED)
          ) {
            const failedAt = now()
            latestBroadcastRefresh = null
            latestBroadcastFailure = {
              code: refreshError.code,
              message: refreshError.message,
              sentAt: failedAt,
            }
            broadcastChannel.postMessage({
              type: 'refresh_failed',
              senderId: tabId,
              sentAt: failedAt,
              code: refreshError.code,
              message: refreshError.message,
            })
            await Promise.resolve()
          }
          await options.onRefreshFailure(error, { silentOnAuthRequired })
          throw error
        }
      })
    })()

    inFlightRefresh = execution
    try {
      return await execution
    } finally {
      if (inFlightRefresh === execution) {
        inFlightRefresh = null
      }
      options.onRefreshingChange?.(false)
    }
  }

  return {
    tabId,
    refresh,
    broadcastSessionSwitched(payload) {
      latestBroadcastFailure = null
      const sentAt = now()
      broadcastChannel.postMessage({
        type: 'session_switched',
        senderId: tabId,
        sentAt,
        accessToken: payload.accessToken,
        expiresIn: payload.expiresIn,
        targetRoute: payload.targetRoute,
      })
    },
    broadcastSessionLoggedOut(reasonMessage) {
      latestBroadcastRefresh = null
      const sentAt = now()
      broadcastChannel.postMessage({
        type: 'session_logged_out',
        senderId: tabId,
        sentAt,
        reasonMessage,
      })
    },
    clearFailureMarker() {
      latestBroadcastFailure = null
    },
    dispose() {
      unsubscribe()
      broadcastChannel.close()
    },
  }
}
