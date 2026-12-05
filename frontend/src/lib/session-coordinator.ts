import { ErrorCode, type ErrorResponseDetail, type RefreshSessionResponse } from '@/api/generated/model'
import { assertBrowserCapabilities, BrowserCapability, BrowserCapabilityError } from '@/lib/browser-capabilities'

export const SESSION_REFRESH_LOCK_NAME = 'zghmvp-session-refresh'
export const SESSION_BROADCAST_CHANNEL_NAME = 'zghmvp-session-sync'
const DEFAULT_PEER_HANDOVER_TIMEOUT_MS = 1500

export type SerializedRefreshFailure =
  | {
      kind: 'api_error'
      status: number
      code: ErrorCode
      message: string
      detail: ErrorResponseDetail | null
    }
  | {
      kind: 'contract_error'
      status: number
      rawBody: string
      message: string
    }
  | {
      kind: 'network_error'
      name: string
      message: string
    }

export type RefreshWaveOutcome =
  | {
      ok: true
      accessToken: string
      expiresIn: number
    }
  | {
      ok: false
      failure: SerializedRefreshFailure
    }

export interface RefreshResultMessage {
  type: 'refresh_result'
  senderId: string
  sentAt: number
  originEpoch: number
  previousToken: string | null
  outcome: RefreshWaveOutcome
}

export interface RefreshSyncRequestMessage {
  type: 'refresh_sync_request'
  senderId: string
  sentAt: number
  originEpoch: number
  failedToken: string | null
}

export interface SessionSwitchedMessage {
  type: 'session_switched'
  senderId: string
  sentAt: number
  sessionEpoch: number
  accessToken: string
  expiresIn: number
  targetRoute?: string
}

export interface SessionLoggedOutMessage {
  type: 'session_logged_out'
  senderId: string
  sentAt: number
  sessionEpoch: number
  reasonMessage: string | null
}

export type SessionBroadcastMessage =
  RefreshResultMessage | RefreshSyncRequestMessage | SessionSwitchedMessage | SessionLoggedOutMessage

export interface SessionLockHandle {
  readonly name: string
}

export interface SessionLockRequestOptions {
  ifAvailable?: boolean
}

export interface SessionLockProvider {
  request<T>(name: string, callback: (lock: SessionLockHandle | null) => Promise<T>): Promise<T>
  request<T>(
    name: string,
    options: SessionLockRequestOptions,
    callback: (lock: SessionLockHandle | null) => Promise<T>,
  ): Promise<T>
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

function isSerializedRefreshFailure(value: unknown): value is SerializedRefreshFailure {
  if (!isRecord(value) || typeof value.kind !== 'string') {
    return false
  }
  switch (value.kind) {
    case 'api_error':
      return (
        typeof value.status === 'number' &&
        typeof value.code === 'string' &&
        VALID_ERROR_CODES.has(value.code) &&
        typeof value.message === 'string' &&
        (value.detail === null || isRecord(value.detail))
      )
    case 'contract_error':
      return typeof value.status === 'number' && typeof value.rawBody === 'string' && typeof value.message === 'string'
    case 'network_error':
      return typeof value.name === 'string' && typeof value.message === 'string'
    default:
      return false
  }
}

function isRefreshWaveOutcome(value: unknown): value is RefreshWaveOutcome {
  if (!isRecord(value) || typeof value.ok !== 'boolean') {
    return false
  }
  if (value.ok) {
    return typeof value.accessToken === 'string' && typeof value.expiresIn === 'number'
  }
  return isSerializedRefreshFailure(value.failure)
}

export function isSessionBroadcastMessage(value: unknown): value is SessionBroadcastMessage {
  if (!isRecord(value)) return false
  if (typeof value.type !== 'string' || typeof value.senderId !== 'string' || typeof value.sentAt !== 'number') {
    return false
  }

  switch (value.type) {
    case 'refresh_result':
      return (
        typeof value.originEpoch === 'number' &&
        (value.previousToken === null || typeof value.previousToken === 'string') &&
        isRefreshWaveOutcome(value.outcome)
      )
    case 'refresh_sync_request':
      return (
        typeof value.originEpoch === 'number' && (value.failedToken === null || typeof value.failedToken === 'string')
      )
    case 'session_switched':
      return (
        typeof value.sessionEpoch === 'number' &&
        typeof value.accessToken === 'string' &&
        typeof value.expiresIn === 'number' &&
        (value.targetRoute === undefined || typeof value.targetRoute === 'string')
      )
    case 'session_logged_out':
      return (
        typeof value.sessionEpoch === 'number' &&
        (value.reasonMessage === null || typeof value.reasonMessage === 'string')
      )
    default:
      return false
  }
}

/**
 * 显式注入的内存互斥锁（仅供单测模拟多标签页共享锁，绝不作为生产降级使用）。
 */
export function createInMemoryLockProvider(): SessionLockProvider {
  const queues = new Map<string, Promise<void>>()
  const heldLocks = new Set<string>()

  async function requestImpl<T>(
    name: string,
    optionsOrCallback: SessionLockRequestOptions | ((lock: SessionLockHandle | null) => Promise<T>),
    maybeCallback?: (lock: SessionLockHandle | null) => Promise<T>,
  ): Promise<T> {
    const options: SessionLockRequestOptions = typeof optionsOrCallback === 'function' ? {} : optionsOrCallback
    const callback = typeof optionsOrCallback === 'function' ? optionsOrCallback : maybeCallback
    if (!callback) {
      throw new Error('缺少锁回调函数')
    }

    if (options.ifAvailable && (heldLocks.has(name) || queues.has(name))) {
      return callback(null)
    }

    const previous = queues.get(name) ?? Promise.resolve()
    let releaseCurrent!: () => void
    const current = new Promise<void>((resolve) => {
      releaseCurrent = resolve
    })
    const chained = previous.then(() => current)
    queues.set(name, chained)

    await previous
    heldLocks.add(name)
    try {
      return await callback({ name })
    } finally {
      heldLocks.delete(name)
      releaseCurrent()
      if (queues.get(name) === chained) {
        queues.delete(name)
      }
    }
  }

  return {
    request: requestImpl,
  }
}

export function createBrowserLockProvider(): SessionLockProvider {
  async function requestImpl<T>(
    name: string,
    optionsOrCallback: SessionLockRequestOptions | ((lock: SessionLockHandle | null) => Promise<T>),
    maybeCallback?: (lock: SessionLockHandle | null) => Promise<T>,
  ): Promise<T> {
    assertBrowserCapabilities()
    const options: SessionLockRequestOptions = typeof optionsOrCallback === 'function' ? {} : optionsOrCallback
    const callback = typeof optionsOrCallback === 'function' ? optionsOrCallback : maybeCallback
    if (!callback) {
      throw new Error('缺少锁回调函数')
    }

    return navigator.locks.request(name, options.ifAvailable ? { ifAvailable: true } : {}, (lock) =>
      callback(lock ? { name: lock.name } : null),
    )
  }

  return {
    request: requestImpl,
  }
}

export function createBrowserBroadcastChannel(
  channelName: string = SESSION_BROADCAST_CHANNEL_NAME,
): SessionBroadcastChannel {
  assertBrowserCapabilities()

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

function createStrictTabId(): string {
  if (typeof crypto === 'undefined' || typeof crypto.randomUUID !== 'function') {
    throw new BrowserCapabilityError([BrowserCapability.crypto])
  }
  return crypto.randomUUID()
}

export interface TokenSnapshot {
  accessToken: string | null
  tokenExpiresAt: number | null
}

export interface RefreshTokenOptions {
  failedToken?: string | null
  silentOnAuthRequired?: boolean
  originEpoch?: number
  skipFailureSideEffects?: boolean
}

export interface SessionCoordinatorOptions {
  tabId?: string
  now?: () => number
  lockProvider?: SessionLockProvider
  broadcastChannel?: SessionBroadcastChannel
  peerHandoverTimeoutMs?: number
  getSessionEpoch: () => number
  getTokenSnapshot: () => TokenSnapshot
  performRefreshRequest: () => Promise<RefreshSessionResponse>
  serializeRefreshError: (error: unknown) => SerializedRefreshFailure
  deserializeRefreshError: (failure: SerializedRefreshFailure) => Error
  createStaleEpochError: (originEpoch: number, currentEpoch: number) => Error
  onTokenRefreshed: (payload: {
    accessToken: string
    expiresIn: number
    sentAt: number
    fromBroadcast: boolean
    originEpoch: number
  }) => void
  onRefreshFailure: (
    error: unknown,
    context: { silentOnAuthRequired: boolean; originEpoch: number; skipFailureSideEffects: boolean },
  ) => Promise<void> | void
  onRemoteSessionSwitched: (message: SessionSwitchedMessage) => Promise<void> | void
  onRemoteSessionLoggedOut: (message: SessionLoggedOutMessage) => Promise<void> | void
  onRemoteRefreshFailure: (failure: SerializedRefreshFailure, originEpoch: number) => Promise<void> | void
  onRefreshingChange?: (isRefreshing: boolean) => void
}

export interface SessionCoordinator {
  readonly tabId: string
  ensureConnected: () => void
  refresh: (options?: RefreshTokenOptions) => Promise<RefreshSessionResponse>
  broadcastSessionSwitched: (payload: {
    sessionEpoch: number
    accessToken: string
    expiresIn: number
    targetRoute?: string
  }) => void
  broadcastSessionLoggedOut: (payload: { sessionEpoch: number; reasonMessage: string | null }) => void
  notifyEpochChanged: (newEpoch: number) => void
  dispose: () => void
}

function computeRemainingSeconds(expiresAt: number | null, nowMs: number): number {
  if (expiresAt === null) {
    return 1
  }
  return Math.max(1, Math.floor((expiresAt - nowMs) / 1000))
}

interface PendingWaveWaiter {
  readonly originEpoch: number
  capturedOutcome: RefreshWaveOutcome | null
  readonly promise: Promise<RefreshWaveOutcome>
  resolve: (outcome: RefreshWaveOutcome) => void
  reject: (error: Error) => void
  settled: boolean
}

interface CompletedWaveRecord {
  readonly originEpoch: number
  readonly failedToken: string | null
  readonly outcome: RefreshWaveOutcome
  readonly completedAt: number
}

export function createSessionCoordinator(options: SessionCoordinatorOptions): SessionCoordinator {
  const now = options.now ?? Date.now
  const peerHandoverTimeoutMs = options.peerHandoverTimeoutMs ?? DEFAULT_PEER_HANDOVER_TIMEOUT_MS
  const useBrowserDefaults = !options.lockProvider || !options.broadcastChannel

  let resolvedTabId: string | null = options.tabId ?? null
  let lockProvider: SessionLockProvider | null = options.lockProvider ?? null
  let broadcastChannel: SessionBroadcastChannel | null = options.broadcastChannel ?? null
  let unsubscribeBroadcast: (() => void) | null = null
  let disposed = false

  let inFlightRefresh: { epoch: number; promise: Promise<RefreshSessionResponse> } | null = null
  let localLockHolderEpoch: number | null = null
  let lastCompletedWave: CompletedWaveRecord | null = null
  const pendingWaveWaiters = new Set<PendingWaveWaiter>()

  function ensureTabId(): string {
    if (resolvedTabId === null) {
      resolvedTabId = createStrictTabId()
    }
    return resolvedTabId
  }

  function handleIncomingMessage(message: SessionBroadcastMessage): void {
    if (disposed || message.senderId === resolvedTabId) {
      return
    }

    const currentEpoch = options.getSessionEpoch()

    switch (message.type) {
      case 'refresh_sync_request': {
        if (
          lastCompletedWave !== null &&
          lastCompletedWave.originEpoch === message.originEpoch &&
          currentEpoch === message.originEpoch
        ) {
          broadcastChannel?.postMessage({
            type: 'refresh_result',
            senderId: ensureTabId(),
            sentAt: now(),
            originEpoch: lastCompletedWave.originEpoch,
            previousToken: lastCompletedWave.failedToken,
            outcome: lastCompletedWave.outcome,
          })
        }
        break
      }
      case 'refresh_result': {
        // 严格代次隔离：仅接受与当前会话代次一致的刷新结果，丢弃所有乱序旧代次消息
        if (message.originEpoch !== currentEpoch) {
          return
        }

        lastCompletedWave = {
          originEpoch: message.originEpoch,
          failedToken: message.previousToken,
          outcome: message.outcome,
          completedAt: message.sentAt,
        }

        let deliveredToActiveWaiter = false
        for (const waiter of pendingWaveWaiters) {
          if (waiter.originEpoch === message.originEpoch) {
            deliveredToActiveWaiter = true
            waiter.capturedOutcome = message.outcome
            if (!waiter.settled) {
              waiter.settled = true
              waiter.resolve(message.outcome)
            }
          }
        }

        if (message.outcome.ok) {
          options.onTokenRefreshed({
            accessToken: message.outcome.accessToken,
            expiresIn: message.outcome.expiresIn,
            sentAt: message.sentAt,
            fromBroadcast: true,
            originEpoch: message.originEpoch,
          })
        } else if (!deliveredToActiveWaiter) {
          void options.onRemoteRefreshFailure(message.outcome.failure, message.originEpoch)
        }
        break
      }
      case 'session_switched': {
        if (message.sessionEpoch <= currentEpoch) {
          return
        }
        lastCompletedWave = null
        void options.onRemoteSessionSwitched(message)
        break
      }
      case 'session_logged_out': {
        if (message.sessionEpoch <= currentEpoch) {
          return
        }
        lastCompletedWave = null
        void options.onRemoteSessionLoggedOut(message)
        break
      }
    }
  }

  function ensureConnected(): void {
    if (disposed) {
      throw new Error('会话协调器已释放')
    }
    if (useBrowserDefaults) {
      assertBrowserCapabilities()
    }
    ensureTabId()
    if (lockProvider === null) {
      lockProvider = createBrowserLockProvider()
    }
    if (broadcastChannel === null) {
      broadcastChannel = createBrowserBroadcastChannel()
    }
    if (unsubscribeBroadcast === null) {
      unsubscribeBroadcast = broadcastChannel.subscribe(handleIncomingMessage)
    }
  }

  // 若调用方显式注入了广播通道与锁（如单测或自定义环境），立即订阅广播以便随时接收对端消息
  if (options.broadcastChannel && options.lockProvider) {
    unsubscribeBroadcast = options.broadcastChannel.subscribe(handleIncomingMessage)
  }

  function createWaveWaiter(originEpoch: number): PendingWaveWaiter {
    let resolveFn!: (outcome: RefreshWaveOutcome) => void
    let rejectFn!: (error: Error) => void
    const promise = new Promise<RefreshWaveOutcome>((resolve, reject) => {
      resolveFn = resolve
      rejectFn = reject
    })
    // 防止在调用方尚未 await waiter.promise 前因代次切换触发 unhandledRejection
    promise.catch(() => {})

    const waiter: PendingWaveWaiter = {
      originEpoch,
      capturedOutcome: null,
      promise,
      resolve: resolveFn,
      reject: rejectFn,
      settled: false,
    }
    pendingWaveWaiters.add(waiter)
    return waiter
  }

  function waitForPeerOutcome(waiter: PendingWaveWaiter): Promise<RefreshWaveOutcome | null> {
    if (waiter.capturedOutcome !== null) {
      return Promise.resolve(waiter.capturedOutcome)
    }
    return new Promise<RefreshWaveOutcome | null>((resolve, reject) => {
      const timer = setTimeout(() => {
        resolve(null)
      }, peerHandoverTimeoutMs)

      waiter.promise.then(
        (outcome) => {
          clearTimeout(timer)
          resolve(outcome)
        },
        (error: unknown) => {
          clearTimeout(timer)
          reject(error instanceof Error ? error : new Error(String(error)))
        },
      )
    })
  }

  function findReusableToken(failedToken: string | null): RefreshSessionResponse | null {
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

    return null
  }

  async function applySharedOutcome(
    outcome: RefreshWaveOutcome,
    context: { originEpoch: number; silentOnAuthRequired: boolean; skipFailureSideEffects: boolean },
  ): Promise<RefreshSessionResponse> {
    const currentEpoch = options.getSessionEpoch()
    if (currentEpoch !== context.originEpoch) {
      throw options.createStaleEpochError(context.originEpoch, currentEpoch)
    }

    if (outcome.ok) {
      options.onTokenRefreshed({
        accessToken: outcome.accessToken,
        expiresIn: outcome.expiresIn,
        sentAt: now(),
        fromBroadcast: true,
        originEpoch: context.originEpoch,
      })
      return {
        access_token: outcome.accessToken,
        expires_in: outcome.expiresIn,
      }
    }

    const reconstructed = options.deserializeRefreshError(outcome.failure)
    await options.onRefreshFailure(reconstructed, {
      silentOnAuthRequired: context.silentOnAuthRequired,
      originEpoch: context.originEpoch,
      skipFailureSideEffects: context.skipFailureSideEffects,
    })
    throw reconstructed
  }

  async function executeUnderLock(params: {
    originEpoch: number
    failedToken: string | null
    silentOnAuthRequired: boolean
    skipFailureSideEffects: boolean
    wasContended: boolean
    waiter: PendingWaveWaiter
  }): Promise<RefreshSessionResponse> {
    const { originEpoch, failedToken, silentOnAuthRequired, skipFailureSideEffects, wasContended, waiter } = params

    const checkEpoch = () => {
      const currentEpoch = options.getSessionEpoch()
      if (currentEpoch !== originEpoch) {
        throw options.createStaleEpochError(originEpoch, currentEpoch)
      }
    }

    checkEpoch()

    // 1. 等待锁期间已收到同代刷新广播结果（无论成功或失败），直接共享
    if (waiter.capturedOutcome !== null) {
      return applySharedOutcome(waiter.capturedOutcome, {
        originEpoch,
        silentOnAuthRequired,
        skipFailureSideEffects,
      })
    }

    // 2. 内存已存在同代更新后的有效令牌（如先于本页完成刷新），直接复用
    const reusable = findReusableToken(failedToken)
    if (reusable !== null) {
      return reusable
    }

    // 3. 若本页曾与持锁方竞争锁，说明前任持锁方刚刚执行完本波刷新，主动请求同步并等待广播送达（不依赖事件循环顺序）
    if (wasContended) {
      broadcastChannel?.postMessage({
        type: 'refresh_sync_request',
        senderId: ensureTabId(),
        sentAt: now(),
        originEpoch,
        failedToken,
      })

      const handedOver = await waitForPeerOutcome(waiter)
      checkEpoch()
      if (handedOver !== null) {
        return applySharedOutcome(handedOver, {
          originEpoch,
          silentOnAuthRequired,
          skipFailureSideEffects,
        })
      }

      const reusableAfterWait = findReusableToken(failedToken)
      if (reusableAfterWait !== null) {
        return reusableAfterWait
      }
    }

    // 4. 实际向后端发起唯一一次刷新请求
    checkEpoch()
    try {
      const refreshed = await options.performRefreshRequest()
      checkEpoch()

      const refreshedAt = now()
      const outcome: RefreshWaveOutcome = {
        ok: true,
        accessToken: refreshed.access_token,
        expiresIn: refreshed.expires_in,
      }
      lastCompletedWave = {
        originEpoch,
        failedToken,
        outcome,
        completedAt: refreshedAt,
      }

      options.onTokenRefreshed({
        accessToken: refreshed.access_token,
        expiresIn: refreshed.expires_in,
        sentAt: refreshedAt,
        fromBroadcast: false,
        originEpoch,
      })
      broadcastChannel?.postMessage({
        type: 'refresh_result',
        senderId: ensureTabId(),
        sentAt: refreshedAt,
        originEpoch,
        previousToken: failedToken,
        outcome,
      })
      return refreshed
    } catch (error) {
      checkEpoch()

      const failedAt = now()
      const failure = options.serializeRefreshError(error)
      const outcome: RefreshWaveOutcome = {
        ok: false,
        failure,
      }
      lastCompletedWave = {
        originEpoch,
        failedToken,
        outcome,
        completedAt: failedAt,
      }

      broadcastChannel?.postMessage({
        type: 'refresh_result',
        senderId: ensureTabId(),
        sentAt: failedAt,
        originEpoch,
        previousToken: failedToken,
        outcome,
      })
      await options.onRefreshFailure(error, {
        silentOnAuthRequired,
        originEpoch,
        skipFailureSideEffects,
      })
      throw error
    }
  }

  async function refresh(refreshOptions?: RefreshTokenOptions): Promise<RefreshSessionResponse> {
    ensureConnected()

    const originEpoch = refreshOptions?.originEpoch ?? options.getSessionEpoch()
    const currentEpoch = options.getSessionEpoch()
    if (originEpoch !== currentEpoch) {
      throw options.createStaleEpochError(originEpoch, currentEpoch)
    }

    // 同标签页单飞严格绑定发起代次：新代次绝不复用旧代次的在途刷新 Promise
    if (inFlightRefresh !== null && inFlightRefresh.epoch === originEpoch) {
      return inFlightRefresh.promise
    }

    const failedToken = refreshOptions?.failedToken ?? null
    const silentOnAuthRequired = Boolean(refreshOptions?.silentOnAuthRequired)
    const skipFailureSideEffects = Boolean(refreshOptions?.skipFailureSideEffects)

    options.onRefreshingChange?.(true)

    const waiter = createWaveWaiter(originEpoch)
    const activeLockProvider = lockProvider
    if (activeLockProvider === null) {
      throw new Error('会话锁提供器未初始化')
    }

    const execution = (async (): Promise<RefreshSessionResponse> => {
      try {
        const contendedByOwnStaleEpoch = localLockHolderEpoch !== null && localLockHolderEpoch !== originEpoch
        const probe = await activeLockProvider.request<
          { acquired: true; result: RefreshSessionResponse } | { acquired: false }
        >(SESSION_REFRESH_LOCK_NAME, { ifAvailable: true }, async (lock) => {
          if (lock === null) {
            return { acquired: false }
          }
          localLockHolderEpoch = originEpoch
          try {
            const result = await executeUnderLock({
              originEpoch,
              failedToken,
              silentOnAuthRequired,
              skipFailureSideEffects,
              wasContended: false,
              waiter,
            })
            return { acquired: true, result }
          } finally {
            if (localLockHolderEpoch === originEpoch) {
              localLockHolderEpoch = null
            }
          }
        })

        if (probe.acquired) {
          return probe.result
        }

        // 探测锁时锁正被其他标签页持有（非本页旧代次占位），排队获取锁并在锁内接收或同步本波结果
        return await activeLockProvider.request(SESSION_REFRESH_LOCK_NAME, async () => {
          localLockHolderEpoch = originEpoch
          try {
            return await executeUnderLock({
              originEpoch,
              failedToken,
              silentOnAuthRequired,
              skipFailureSideEffects,
              wasContended: !contendedByOwnStaleEpoch,
              waiter,
            })
          } finally {
            if (localLockHolderEpoch === originEpoch) {
              localLockHolderEpoch = null
            }
          }
        })
      } finally {
        pendingWaveWaiters.delete(waiter)
      }
    })()

    const entry = { epoch: originEpoch, promise: execution }
    inFlightRefresh = entry
    try {
      return await execution
    } finally {
      if (inFlightRefresh === entry) {
        inFlightRefresh = null
        options.onRefreshingChange?.(false)
      }
    }
  }

  return {
    get tabId(): string {
      return ensureTabId()
    },
    ensureConnected,
    refresh,
    broadcastSessionSwitched(payload) {
      ensureConnected()
      lastCompletedWave = null
      broadcastChannel?.postMessage({
        type: 'session_switched',
        senderId: ensureTabId(),
        sentAt: now(),
        sessionEpoch: payload.sessionEpoch,
        accessToken: payload.accessToken,
        expiresIn: payload.expiresIn,
        targetRoute: payload.targetRoute,
      })
    },
    broadcastSessionLoggedOut(payload) {
      ensureConnected()
      lastCompletedWave = null
      broadcastChannel?.postMessage({
        type: 'session_logged_out',
        senderId: ensureTabId(),
        sentAt: now(),
        sessionEpoch: payload.sessionEpoch,
        reasonMessage: payload.reasonMessage,
      })
    },
    notifyEpochChanged(newEpoch) {
      if (lastCompletedWave !== null && lastCompletedWave.originEpoch !== newEpoch) {
        lastCompletedWave = null
      }
      if (inFlightRefresh !== null && inFlightRefresh.epoch !== newEpoch) {
        inFlightRefresh = null
        options.onRefreshingChange?.(false)
      }
      for (const waiter of pendingWaveWaiters) {
        if (waiter.originEpoch !== newEpoch && !waiter.settled) {
          waiter.settled = true
          waiter.reject(options.createStaleEpochError(waiter.originEpoch, newEpoch))
        }
      }
    },
    dispose() {
      disposed = true
      for (const waiter of pendingWaveWaiters) {
        if (!waiter.settled) {
          waiter.settled = true
          waiter.reject(options.createStaleEpochError(waiter.originEpoch, options.getSessionEpoch() + 1))
        }
      }
      pendingWaveWaiters.clear()
      unsubscribeBroadcast?.()
      unsubscribeBroadcast = null
      broadcastChannel?.close()
      broadcastChannel = null
    },
  }
}
