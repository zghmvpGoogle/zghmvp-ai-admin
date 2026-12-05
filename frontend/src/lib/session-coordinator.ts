import { ErrorCode, SessionType, type ErrorResponseDetail, type SessionTokenResponse } from '@/api/generated/model'
import { assertBrowserCapabilities, BrowserCapability, BrowserCapabilityError } from '@/lib/browser-capabilities'

export type RefreshedAccessToken = SessionTokenResponse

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
      sessionType: SessionType
      sessionVersion: number
      tenantId: string | null
    }
  | {
      ok: false
      failure: SerializedRefreshFailure
    }

export interface RefreshResultMessage {
  type: 'refresh_result'
  senderId: string
  senderSeq?: number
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
  senderSeq?: number
  sentAt: number
  sessionEpoch: number
  accessToken: string
  expiresIn: number
  sessionType?: SessionType
  sessionVersion?: number
  tenantId?: string | null
  targetRoute?: string
}

export interface SessionLoggedOutMessage {
  type: 'session_logged_out'
  senderId: string
  senderSeq?: number
  sentAt: number
  sessionEpoch: number
  reasonMessage: string | null
}

export interface ClockSyncRequestMessage {
  type: 'clock_sync_request'
  senderId: string
  sentAt: number
}

export interface ClockSyncReplyMessage {
  type: 'clock_sync_reply'
  senderId: string
  sentAt: number
  sessionEpoch: number
}

export type SessionBroadcastMessage =
  | RefreshResultMessage
  | RefreshSyncRequestMessage
  | SessionSwitchedMessage
  | SessionLoggedOutMessage
  | ClockSyncRequestMessage
  | ClockSyncReplyMessage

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
const VALID_SESSION_TYPES = new Set<string>(Object.values(SessionType))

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
    return (
      typeof value.accessToken === 'string' &&
      typeof value.expiresIn === 'number' &&
      typeof value.sessionType === 'string' &&
      VALID_SESSION_TYPES.has(value.sessionType) &&
      typeof value.sessionVersion === 'number' &&
      Number.isInteger(value.sessionVersion) &&
      value.sessionVersion >= 1 &&
      (value.tenantId === null || typeof value.tenantId === 'string')
    )
  }
  return isSerializedRefreshFailure(value.failure)
}

function isOptionalSeq(value: unknown): boolean {
  return value === undefined || (typeof value === 'number' && Number.isInteger(value) && value >= 1)
}

export function isSessionBroadcastMessage(value: unknown): value is SessionBroadcastMessage {
  if (!isRecord(value)) return false
  if (typeof value.type !== 'string' || typeof value.senderId !== 'string' || typeof value.sentAt !== 'number') {
    return false
  }

  switch (value.type) {
    case 'refresh_result':
      return (
        isOptionalSeq(value.senderSeq) &&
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
        isOptionalSeq(value.senderSeq) &&
        typeof value.sessionEpoch === 'number' &&
        typeof value.accessToken === 'string' &&
        typeof value.expiresIn === 'number' &&
        (value.sessionType === undefined ||
          (typeof value.sessionType === 'string' && VALID_SESSION_TYPES.has(value.sessionType))) &&
        (value.sessionVersion === undefined ||
          (typeof value.sessionVersion === 'number' &&
            Number.isInteger(value.sessionVersion) &&
            value.sessionVersion >= 1)) &&
        (value.tenantId === undefined || value.tenantId === null || typeof value.tenantId === 'string') &&
        (value.targetRoute === undefined || typeof value.targetRoute === 'string')
      )
    case 'session_logged_out':
      return (
        isOptionalSeq(value.senderSeq) &&
        typeof value.sessionEpoch === 'number' &&
        (value.reasonMessage === null || typeof value.reasonMessage === 'string')
      )
    case 'clock_sync_request':
      return true
    case 'clock_sync_reply':
      return typeof value.sessionEpoch === 'number'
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
  sessionType: SessionType | null
  sessionVersion: number | null
  tenantId: string | null
}

export interface RefreshTokenOptions {
  failedToken?: string | null
  silentOnAuthRequired?: boolean
  originEpoch?: number
  skipFailureSideEffects?: boolean
}

export type TokenRefreshApplyResult = 'applied' | 'workspace_switched' | 'stale_ignored'

export interface SessionCoordinatorOptions {
  tabId?: string
  now?: () => number
  lockProvider?: SessionLockProvider
  broadcastChannel?: SessionBroadcastChannel
  peerHandoverTimeoutMs?: number
  /** 本标签页的本地单调会话代次（专用于本页在途请求/刷新隔离，不跨页直接比较） */
  getLocalSessionVersion: () => number
  getTokenSnapshot: () => TokenSnapshot
  performRefreshRequest: () => Promise<SessionTokenResponse>
  serializeRefreshError: (error: unknown) => SerializedRefreshFailure
  deserializeRefreshError: (failure: SerializedRefreshFailure) => Error
  createStaleEpochError: (originVersion: number, currentVersion: number) => Error
  onTokenRefreshed: (payload: {
    accessToken: string
    expiresIn: number
    sessionType: SessionType
    sessionVersion: number
    tenantId: string | null
    sentAt: number
    fromBroadcast: boolean
    localVersion: number | null
  }) => TokenRefreshApplyResult
  onRefreshFailure: (
    error: unknown,
    context: { silentOnAuthRequired: boolean; localVersion: number; skipFailureSideEffects: boolean },
  ) => Promise<void> | void
  onRemoteSessionSwitched: (message: SessionSwitchedMessage) => Promise<void> | void
  onRemoteSessionLoggedOut: (message: SessionLoggedOutMessage) => Promise<void> | void
  onRemoteRefreshFailure: (failure: SerializedRefreshFailure) => Promise<void> | void
  onRefreshingChange?: (isRefreshing: boolean) => void
}

export interface SessionCoordinator {
  readonly tabId: string
  ensureConnected: () => void
  getSyncClock: () => number
  advanceSyncClock: () => number
  refresh: (options?: RefreshTokenOptions) => Promise<RefreshedAccessToken>
  broadcastSessionSwitched: (payload: {
    sessionEpoch: number
    accessToken: string
    expiresIn: number
    sessionType?: SessionType
    sessionVersion?: number
    tenantId?: string | null
    targetRoute?: string
  }) => void
  broadcastSessionLoggedOut: (payload: { sessionEpoch: number; reasonMessage: string | null }) => void
  notifyLocalVersionChanged: (newLocalVersion: number) => void
  dispose: () => void
}

function computeRemainingSeconds(expiresAt: number | null, nowMs: number): number {
  if (expiresAt === null) {
    return 1
  }
  return Math.max(1, Math.floor((expiresAt - nowMs) / 1000))
}

interface PendingWaveWaiter {
  readonly localVersion: number
  readonly failedToken: string | null
  capturedOutcome: RefreshWaveOutcome | null
  readonly promise: Promise<RefreshWaveOutcome>
  resolve: (outcome: RefreshWaveOutcome) => void
  reject: (error: Error) => void
  settled: boolean
}

interface CompletedWaveRecord {
  readonly failedToken: string | null
  readonly outcome: RefreshWaveOutcome
  readonly completedAt: number
}

function isWaveCompatibleForSyncRequest(
  wave: CompletedWaveRecord,
  requesterFailedToken: string | null,
  currentNow: number,
): boolean {
  const tokenMatchesWave =
    requesterFailedToken === null || wave.failedToken === null || wave.failedToken === requesterFailedToken
  if (!tokenMatchesWave) {
    return false
  }

  if (wave.outcome.ok) {
    const notExpired = wave.completedAt + wave.outcome.expiresIn * 1000 > currentNow
    const fresherThanFailed = requesterFailedToken === null || wave.outcome.accessToken !== requesterFailedToken
    return notExpired && fresherThanFailed
  }

  return true
}

function isRefreshResultCompatibleForWaiter(
  message: RefreshResultMessage,
  waiter: PendingWaveWaiter,
  currentSyncClock: number,
  currentNow: number,
): boolean {
  const waveMatches =
    waiter.failedToken === null ||
    message.previousToken === null ||
    message.previousToken === waiter.failedToken ||
    message.originEpoch >= currentSyncClock
  if (!waveMatches) {
    return false
  }

  if (message.outcome.ok) {
    const notExpired = message.sentAt + message.outcome.expiresIn * 1000 > currentNow
    const fresherThanFailed = waiter.failedToken === null || message.outcome.accessToken !== waiter.failedToken
    return notExpired && fresherThanFailed
  }

  return true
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

  // 跨标签页共享的 Lamport 因果时钟（与本页本地 sessionVersion 解耦，连接时向存量标签页同步）
  let syncClock = 0
  let outgoingSeq = 0
  const lastSeenSeqBySender = new Map<string, number>()

  let inFlightRefresh: { localVersion: number; promise: Promise<RefreshedAccessToken> } | null = null
  let localLockHolderVersion: number | null = null
  let lastCompletedWave: CompletedWaveRecord | null = null
  const pendingWaveWaiters = new Set<PendingWaveWaiter>()

  function ensureTabId(): string {
    if (resolvedTabId === null) {
      resolvedTabId = createStrictTabId()
    }
    return resolvedTabId
  }

  function nextSenderSeq(): number {
    outgoingSeq += 1
    return outgoingSeq
  }

  function checkAndRecordSenderSeq(senderId: string, senderSeq: number | undefined): boolean {
    if (senderSeq === undefined) {
      return true
    }
    const previous = lastSeenSeqBySender.get(senderId) ?? 0
    if (senderSeq <= previous) {
      return false
    }
    lastSeenSeqBySender.set(senderId, senderSeq)
    return true
  }

  function requestClockSyncFromPeers(): void {
    broadcastChannel?.postMessage({
      type: 'clock_sync_request',
      senderId: ensureTabId(),
      sentAt: now(),
    })
  }

  function handleIncomingMessage(message: SessionBroadcastMessage): void {
    if (disposed || message.senderId === resolvedTabId) {
      return
    }

    switch (message.type) {
      case 'clock_sync_request': {
        if (syncClock > 0) {
          broadcastChannel?.postMessage({
            type: 'clock_sync_reply',
            senderId: ensureTabId(),
            sentAt: now(),
            sessionEpoch: syncClock,
          })
        }
        break
      }
      case 'clock_sync_reply': {
        if (message.sessionEpoch > syncClock) {
          syncClock = message.sessionEpoch
        }
        break
      }
      case 'refresh_sync_request': {
        // 跨页刷新交接不要求两页本地代次相等：按同波次令牌新鲜度匹配即刻回传内存结果
        if (
          lastCompletedWave !== null &&
          isWaveCompatibleForSyncRequest(lastCompletedWave, message.failedToken, now())
        ) {
          broadcastChannel?.postMessage({
            type: 'refresh_result',
            senderId: ensureTabId(),
            senderSeq: nextSenderSeq(),
            sentAt: now(),
            originEpoch: syncClock,
            previousToken: lastCompletedWave.failedToken,
            outcome: lastCompletedWave.outcome,
          })
        }
        break
      }
      case 'refresh_result': {
        if (!checkAndRecordSenderSeq(message.senderId, message.senderSeq)) {
          return
        }

        const currentNow = now()
        const currentLocalVersion = options.getLocalSessionVersion()

        // 优先投递给正在同波次竞争锁的本地等待者（不要求两页本地代次相等）
        const matchedWaiters: PendingWaveWaiter[] = []
        for (const waiter of pendingWaveWaiters) {
          if (
            waiter.localVersion === currentLocalVersion &&
            isRefreshResultCompatibleForWaiter(message, waiter, syncClock, currentNow)
          ) {
            matchedWaiters.push(waiter)
          }
        }

        if (matchedWaiters.length > 0) {
          if (message.outcome.ok) {
            const applyResult = options.onTokenRefreshed({
              accessToken: message.outcome.accessToken,
              expiresIn: message.outcome.expiresIn,
              sessionType: message.outcome.sessionType,
              sessionVersion: message.outcome.sessionVersion,
              tenantId: message.outcome.tenantId,
              sentAt: message.sentAt,
              fromBroadcast: true,
              localVersion: currentLocalVersion,
            })
            if (applyResult === 'stale_ignored') {
              return
            }
          }
          for (const waiter of matchedWaiters) {
            waiter.capturedOutcome = message.outcome
            if (!waiter.settled) {
              waiter.settled = true
              waiter.resolve(message.outcome)
            }
          }
          if (message.originEpoch > syncClock) {
            syncClock = message.originEpoch
          }
          lastCompletedWave = {
            failedToken: message.previousToken,
            outcome: message.outcome,
            completedAt: message.sentAt,
          }
          return
        }

        // 空闲标签页收到非主动等待的刷新广播：严格过滤早于当前跨页因果时钟的乱序旧消息
        if (message.originEpoch < syncClock) {
          return
        }

        if (message.outcome.ok) {
          if (message.sentAt + message.outcome.expiresIn * 1000 > currentNow) {
            const applyResult = options.onTokenRefreshed({
              accessToken: message.outcome.accessToken,
              expiresIn: message.outcome.expiresIn,
              sessionType: message.outcome.sessionType,
              sessionVersion: message.outcome.sessionVersion,
              tenantId: message.outcome.tenantId,
              sentAt: message.sentAt,
              fromBroadcast: true,
              localVersion: null,
            })
            if (applyResult === 'stale_ignored') {
              return
            }
          }
          if (message.originEpoch > syncClock) {
            syncClock = message.originEpoch
          }
          lastCompletedWave = {
            failedToken: message.previousToken,
            outcome: message.outcome,
            completedAt: message.sentAt,
          }
        } else {
          if (message.originEpoch > syncClock) {
            syncClock = message.originEpoch
          }
          lastCompletedWave = {
            failedToken: message.previousToken,
            outcome: message.outcome,
            completedAt: message.sentAt,
          }
          void options.onRemoteRefreshFailure(message.outcome.failure)
        }
        break
      }
      case 'session_switched': {
        if (!checkAndRecordSenderSeq(message.senderId, message.senderSeq)) {
          return
        }
        if (message.sessionEpoch <= syncClock) {
          return
        }
        syncClock = message.sessionEpoch
        lastCompletedWave = null
        void options.onRemoteSessionSwitched(message)
        break
      }
      case 'session_logged_out': {
        if (!checkAndRecordSenderSeq(message.senderId, message.senderSeq)) {
          return
        }
        if (message.sessionEpoch <= syncClock) {
          return
        }
        syncClock = message.sessionEpoch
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
      requestClockSyncFromPeers()
    }
  }

  // 若调用方显式注入了广播通道与锁（如单测或自定义环境），立即订阅广播并向对端同步跨页因果时钟
  if (options.broadcastChannel && options.lockProvider) {
    unsubscribeBroadcast = options.broadcastChannel.subscribe(handleIncomingMessage)
    if (resolvedTabId !== null) {
      requestClockSyncFromPeers()
    }
  }

  function createWaveWaiter(localVersion: number, failedToken: string | null): PendingWaveWaiter {
    let resolveFn!: (outcome: RefreshWaveOutcome) => void
    let rejectFn!: (error: Error) => void
    const promise = new Promise<RefreshWaveOutcome>((resolve, reject) => {
      resolveFn = resolve
      rejectFn = reject
    })
    promise.catch(() => {})

    const waiter: PendingWaveWaiter = {
      localVersion,
      failedToken,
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

  function findReusableToken(failedToken: string | null): RefreshedAccessToken | null {
    const currentNow = now()
    const snapshot = options.getTokenSnapshot()
    const currentToken = snapshot.accessToken
    const snapshotNotExpired = snapshot.tokenExpiresAt === null || snapshot.tokenExpiresAt > currentNow

    if (
      currentToken !== null &&
      snapshotNotExpired &&
      snapshot.sessionType !== null &&
      snapshot.sessionVersion !== null
    ) {
      if (failedToken !== null && currentToken !== failedToken) {
        return {
          access_token: currentToken,
          expires_in: computeRemainingSeconds(snapshot.tokenExpiresAt, currentNow),
          session_type: snapshot.sessionType,
          session_version: snapshot.sessionVersion,
          tenant_id: snapshot.tenantId,
        }
      }

      if (failedToken === null) {
        return {
          access_token: currentToken,
          expires_in: computeRemainingSeconds(snapshot.tokenExpiresAt, currentNow),
          session_type: snapshot.sessionType,
          session_version: snapshot.sessionVersion,
          tenant_id: snapshot.tenantId,
        }
      }
    }

    return null
  }

  async function applySharedOutcome(
    outcome: RefreshWaveOutcome,
    context: {
      localVersion: number
      silentOnAuthRequired: boolean
      skipFailureSideEffects: boolean
    },
  ): Promise<RefreshedAccessToken> {
    const currentLocalVersion = options.getLocalSessionVersion()
    if (currentLocalVersion !== context.localVersion) {
      throw options.createStaleEpochError(context.localVersion, currentLocalVersion)
    }

    if (outcome.ok) {
      const applyResult = options.onTokenRefreshed({
        accessToken: outcome.accessToken,
        expiresIn: outcome.expiresIn,
        sessionType: outcome.sessionType,
        sessionVersion: outcome.sessionVersion,
        tenantId: outcome.tenantId,
        sentAt: now(),
        fromBroadcast: true,
        localVersion: context.localVersion,
      })
      if (applyResult === 'stale_ignored') {
        throw options.createStaleEpochError(context.localVersion, options.getLocalSessionVersion())
      }
      return {
        access_token: outcome.accessToken,
        expires_in: outcome.expiresIn,
        session_type: outcome.sessionType,
        session_version: outcome.sessionVersion,
        tenant_id: outcome.tenantId,
      }
    }

    const reconstructed = options.deserializeRefreshError(outcome.failure)
    await options.onRefreshFailure(reconstructed, {
      silentOnAuthRequired: context.silentOnAuthRequired,
      localVersion: context.localVersion,
      skipFailureSideEffects: context.skipFailureSideEffects,
    })
    throw reconstructed
  }

  async function executeUnderLock(params: {
    localVersion: number
    failedToken: string | null
    silentOnAuthRequired: boolean
    skipFailureSideEffects: boolean
    wasContended: boolean
    waiter: PendingWaveWaiter
  }): Promise<RefreshedAccessToken> {
    const { localVersion, failedToken, silentOnAuthRequired, skipFailureSideEffects, wasContended, waiter } = params

    const checkLocalVersion = () => {
      const currentLocalVersion = options.getLocalSessionVersion()
      if (currentLocalVersion !== localVersion) {
        throw options.createStaleEpochError(localVersion, currentLocalVersion)
      }
    }

    checkLocalVersion()

    // 1. 等待锁期间已收到同波次刷新广播结果（无论成功或失败），直接共享
    if (waiter.capturedOutcome !== null) {
      return applySharedOutcome(waiter.capturedOutcome, {
        localVersion,
        silentOnAuthRequired,
        skipFailureSideEffects,
      })
    }

    // 2. 内存已存在更新后的有效令牌（如先于本页完成刷新），直接复用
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
        originEpoch: syncClock,
        failedToken,
      })

      const handedOver = await waitForPeerOutcome(waiter)
      checkLocalVersion()
      if (handedOver !== null) {
        return applySharedOutcome(handedOver, {
          localVersion,
          silentOnAuthRequired,
          skipFailureSideEffects,
        })
      }

      const reusableAfterWait = findReusableToken(failedToken)
      if (reusableAfterWait !== null) {
        return reusableAfterWait
      }
    }

    // 4. 实际向后端发起唯一一次刷新请求（发起前采样因果时钟，防止迟到响应被后续他页时钟加盖新戳）
    checkLocalVersion()
    const requestSyncClock = syncClock
    try {
      const refreshed = await options.performRefreshRequest()
      checkLocalVersion()

      const refreshedAt = now()
      const normalizedTenantId = refreshed.tenant_id ?? null
      const outcome: RefreshWaveOutcome = {
        ok: true,
        accessToken: refreshed.access_token,
        expiresIn: refreshed.expires_in,
        sessionType: refreshed.session_type,
        sessionVersion: refreshed.session_version,
        tenantId: normalizedTenantId,
      }

      const applyResult = options.onTokenRefreshed({
        accessToken: refreshed.access_token,
        expiresIn: refreshed.expires_in,
        sessionType: refreshed.session_type,
        sessionVersion: refreshed.session_version,
        tenantId: normalizedTenantId,
        sentAt: refreshedAt,
        fromBroadcast: false,
        localVersion,
      })
      if (applyResult === 'stale_ignored') {
        throw options.createStaleEpochError(localVersion, options.getLocalSessionVersion())
      }
      lastCompletedWave = {
        failedToken,
        outcome,
        completedAt: refreshedAt,
      }
      broadcastChannel?.postMessage({
        type: 'refresh_result',
        senderId: ensureTabId(),
        senderSeq: nextSenderSeq(),
        sentAt: refreshedAt,
        originEpoch: applyResult === 'workspace_switched' ? syncClock : requestSyncClock,
        previousToken: failedToken,
        outcome,
      })
      return {
        ...refreshed,
        tenant_id: normalizedTenantId,
      }
    } catch (error) {
      checkLocalVersion()

      const failedAt = now()
      const failure = options.serializeRefreshError(error)
      const outcome: RefreshWaveOutcome = {
        ok: false,
        failure,
      }
      lastCompletedWave = {
        failedToken,
        outcome,
        completedAt: failedAt,
      }

      broadcastChannel?.postMessage({
        type: 'refresh_result',
        senderId: ensureTabId(),
        senderSeq: nextSenderSeq(),
        sentAt: failedAt,
        originEpoch: syncClock,
        previousToken: failedToken,
        outcome,
      })
      await options.onRefreshFailure(error, {
        silentOnAuthRequired,
        localVersion,
        skipFailureSideEffects,
      })
      throw error
    }
  }

  async function refresh(refreshOptions?: RefreshTokenOptions): Promise<RefreshedAccessToken> {
    ensureConnected()

    const localVersion = refreshOptions?.originEpoch ?? options.getLocalSessionVersion()
    const currentLocalVersion = options.getLocalSessionVersion()
    if (localVersion !== currentLocalVersion) {
      throw options.createStaleEpochError(localVersion, currentLocalVersion)
    }

    // 同标签页单飞严格绑定发起时的本地代次：新代次绝不复用旧代次的在途刷新 Promise
    if (inFlightRefresh !== null && inFlightRefresh.localVersion === localVersion) {
      return inFlightRefresh.promise
    }

    const failedToken = refreshOptions?.failedToken ?? null
    const silentOnAuthRequired = Boolean(refreshOptions?.silentOnAuthRequired)
    const skipFailureSideEffects = Boolean(refreshOptions?.skipFailureSideEffects)

    options.onRefreshingChange?.(true)

    const waiter = createWaveWaiter(localVersion, failedToken)
    const activeLockProvider = lockProvider
    if (activeLockProvider === null) {
      throw new Error('会话锁提供器未初始化')
    }

    const execution = (async (): Promise<RefreshedAccessToken> => {
      try {
        const contendedByOwnStaleVersion = localLockHolderVersion !== null && localLockHolderVersion !== localVersion
        const probe = await activeLockProvider.request<
          { acquired: true; result: RefreshedAccessToken } | { acquired: false }
        >(SESSION_REFRESH_LOCK_NAME, { ifAvailable: true }, async (lock) => {
          if (lock === null) {
            return { acquired: false }
          }
          localLockHolderVersion = localVersion
          try {
            const result = await executeUnderLock({
              localVersion,
              failedToken,
              silentOnAuthRequired,
              skipFailureSideEffects,
              wasContended: false,
              waiter,
            })
            return { acquired: true, result }
          } finally {
            if (localLockHolderVersion === localVersion) {
              localLockHolderVersion = null
            }
          }
        })

        if (probe.acquired) {
          return probe.result
        }

        // 探测锁时锁正被其他标签页持有（非本页旧代次占位），排队获取锁并在锁内接收或同步本波结果
        return await activeLockProvider.request(SESSION_REFRESH_LOCK_NAME, async () => {
          localLockHolderVersion = localVersion
          try {
            return await executeUnderLock({
              localVersion,
              failedToken,
              silentOnAuthRequired,
              skipFailureSideEffects,
              wasContended: !contendedByOwnStaleVersion,
              waiter,
            })
          } finally {
            if (localLockHolderVersion === localVersion) {
              localLockHolderVersion = null
            }
          }
        })
      } finally {
        pendingWaveWaiters.delete(waiter)
      }
    })()

    const entry = { localVersion, promise: execution }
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
    getSyncClock() {
      return syncClock
    },
    advanceSyncClock() {
      syncClock += 1
      return syncClock
    },
    refresh,
    broadcastSessionSwitched(payload) {
      ensureConnected()
      lastCompletedWave = null
      broadcastChannel?.postMessage({
        type: 'session_switched',
        senderId: ensureTabId(),
        senderSeq: nextSenderSeq(),
        sentAt: now(),
        sessionEpoch: payload.sessionEpoch,
        accessToken: payload.accessToken,
        expiresIn: payload.expiresIn,
        sessionType: payload.sessionType,
        sessionVersion: payload.sessionVersion,
        tenantId: payload.tenantId,
        targetRoute: payload.targetRoute,
      })
    },
    broadcastSessionLoggedOut(payload) {
      ensureConnected()
      lastCompletedWave = null
      broadcastChannel?.postMessage({
        type: 'session_logged_out',
        senderId: ensureTabId(),
        senderSeq: nextSenderSeq(),
        sentAt: now(),
        sessionEpoch: payload.sessionEpoch,
        reasonMessage: payload.reasonMessage,
      })
    },
    notifyLocalVersionChanged(newLocalVersion) {
      lastCompletedWave = null
      if (inFlightRefresh !== null && inFlightRefresh.localVersion !== newLocalVersion) {
        inFlightRefresh = null
        options.onRefreshingChange?.(false)
      }
      for (const waiter of pendingWaveWaiters) {
        if (waiter.localVersion !== newLocalVersion && !waiter.settled) {
          waiter.settled = true
          waiter.reject(options.createStaleEpochError(waiter.localVersion, newLocalVersion))
        }
      }
    },
    dispose() {
      disposed = true
      for (const waiter of pendingWaveWaiters) {
        if (!waiter.settled) {
          waiter.settled = true
          waiter.reject(options.createStaleEpochError(waiter.localVersion, options.getLocalSessionVersion() + 1))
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
