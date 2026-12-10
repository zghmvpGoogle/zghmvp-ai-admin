import { useEffect, useLayoutEffect, useRef } from 'react'
import { z } from 'zod'

import {
  AnnouncementChangeType,
  AnnouncementSource,
  ErrorCode,
  NotificationChangeReason,
  NotificationLevel,
  SessionType,
  TaskStatus,
  type ErrorResponse,
  type SessionTokenResponse,
  type SseAnnouncementAcknowledgedEvent,
  type SseAnnouncementChangedEvent,
  type SseConfigChangedEvent,
  type SseEvent,
  type SseNotificationChangedEvent,
  type SsePermissionsChangedEvent,
  type SseReadyEvent,
  type SseReauthRequiredEvent,
  type SseResyncRequiredEvent,
  type SseSessionClosedEvent,
  type SseTaskUpdatedEvent,
} from '@/api/generated/model'
import {
  ApiError,
  CSRF_HEADER_NAME,
  CSRF_HEADER_VALUE,
  isStaleSessionResponseError,
  resolveTrustedApiUrl,
} from '@/lib/api-client'

export const SSE_STREAM_ENDPOINT = '/api/v1/events/stream'

export type SseEventType = SseEvent['type']

export type SseEventByType<T extends SseEventType> = Extract<SseEvent, { type: T }>

export type SseConnectionState = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'closed'

export interface SseSessionStamp {
  readonly sessionType: SessionType | null
  readonly sessionVersion: number | null
  readonly tenantId: string | null
  readonly localVersion: number
}

export interface SseBackoffOptions {
  baseBackoffMs?: number
  maxBackoffMs?: number
  jitterRatio?: number
  random?: () => number
}

export interface CreateSseClientOptions extends SseBackoffOptions {
  url?: string
  allowedOrigin?: string
  getAccessToken: () => string | null
  refreshAccessToken: (options?: { failedToken?: string | null; originEpoch?: number }) => Promise<SessionTokenResponse>
  getSessionStamp: () => SseSessionStamp
  fetchImpl?: typeof fetch
  onSessionClosed?: (event: SseSessionClosedEvent, originLocalVersion: number) => Promise<void> | void
  onConnectError?: (error: ApiError, originLocalVersion: number) => Promise<void> | void
  onStateChange?: (state: SseConnectionState) => void
  /** 每个事件分发给订阅者之前同步调用（强制公告门禁据此先作废放行结论，订阅者随后发出的请求必经重新核对）。 */
  onBeforeEvent?: (event: SseEvent) => void
  setTimeoutImpl?: (callback: () => void, ms: number) => ReturnType<typeof globalThis.setTimeout>
  clearTimeoutImpl?: (id: ReturnType<typeof globalThis.setTimeout>) => void
}

export interface SseClient {
  start: () => void
  stop: () => void
  reconnect: () => void
  getState: () => SseConnectionState
  subscribe: <T extends SseEventType>(type: T, handler: (event: SseEventByType<T>) => void) => () => void
  subscribeResync: (handler: (event: SseReadyEvent) => void) => () => void
}

export const DEFAULT_SSE_BASE_BACKOFF_MS = 1_000
export const DEFAULT_SSE_MAX_BACKOFF_MS = 30_000
export const DEFAULT_SSE_JITTER_RATIO = 0.2

const errorCodeValues = Object.values(ErrorCode) as [ErrorCode, ...ErrorCode[]]
const taskStatusValues = Object.values(TaskStatus) as [TaskStatus, ...TaskStatus[]]
const notificationChangeReasonValues = Object.values(NotificationChangeReason) as [
  NotificationChangeReason,
  ...NotificationChangeReason[],
]
const notificationLevelValues = Object.values(NotificationLevel) as [NotificationLevel, ...NotificationLevel[]]
const announcementSourceValues = Object.values(AnnouncementSource) as [AnnouncementSource, ...AnnouncementSource[]]
const announcementChangeTypeValues = Object.values(AnnouncementChangeType) as [
  AnnouncementChangeType,
  ...AnnouncementChangeType[],
]

const jsonValueSchema: z.ZodType = z.lazy(() =>
  z.union([
    z.string(),
    z.number(),
    z.boolean(),
    z.null(),
    z.array(jsonValueSchema),
    z.record(z.string(), jsonValueSchema),
  ]),
)

const errorResponseSchema = z.strictObject({
  code: z.enum(errorCodeValues),
  message: z.string().min(1),
  detail: z.record(z.string(), jsonValueSchema).nullable().optional(),
})

const envelopeBaseFields = {
  tenant_id: z.string().nullable().optional(),
  session_version: z.number().int().min(1),
  emitted_at: z.string().min(1),
}

const sseReadyEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('ready'),
  data: z.object({
    connection_id: z.string().min(1),
    heartbeat_seconds: z.number().int().min(1),
    access_token_expires_at: z.string().min(1),
    policy_version: z.number().int().min(1).nullable().optional(),
    config_versions: z.object({
      platform: z.number().int().min(1),
      tenant: z.number().int().min(1).nullable().optional(),
    }),
  }),
})

const sseTaskUpdatedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('task.updated'),
  data: z.object({
    task_id: z.string().min(1),
    kind: z.string().min(1),
    status: z.enum(taskStatusValues),
    state_version: z.number().int().min(1),
    progress_percent: z.number().int().min(0).max(100).nullable().optional(),
    subject_type: z.string().nullable().optional(),
    subject_id: z.string().nullable().optional(),
  }),
})

const ssePermissionsChangedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('permissions.changed'),
  data: z.object({
    policy_version: z.number().int().min(1),
  }),
})

const sseConfigChangedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('config.changed'),
  data: z.object({
    scope: z.enum(['platform', 'tenant']),
    version: z.number().int().min(1),
  }),
})

const sseReauthRequiredEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('reauth_required'),
  data: z.object({
    reason: z.literal('token_expired'),
  }),
})

const sseSessionClosedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('session_closed'),
  data: z.object({
    reason: z.enum(['revoked', 'stale', 'tenant_unavailable']),
  }),
})

const sseResyncRequiredEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('resync_required'),
  data: z.object({
    reason: z.literal('overflow'),
  }),
})

const sseNotificationChangedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('notification.changed'),
  data: z.object({
    reason: z.enum(notificationChangeReasonValues),
    notification_id: z.string().min(1).nullable().optional(),
    level: z.enum(notificationLevelValues).nullable().optional(),
  }),
})

const sseAnnouncementChangedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('announcement.changed'),
  data: z.object({
    source: z.enum(announcementSourceValues),
    version_id: z.string().min(1),
    change: z.enum(announcementChangeTypeValues),
  }),
})

const sseAnnouncementAcknowledgedEventSchema = z.object({
  ...envelopeBaseFields,
  type: z.literal('announcement.acknowledged'),
  data: z.object({
    source: z.enum(announcementSourceValues),
    version_id: z.string().min(1),
    acknowledged_at: z.string().min(1),
  }),
})

const sseEventSchema = z.discriminatedUnion('type', [
  sseReadyEventSchema,
  sseTaskUpdatedEventSchema,
  ssePermissionsChangedEventSchema,
  sseConfigChangedEventSchema,
  sseReauthRequiredEventSchema,
  sseSessionClosedEventSchema,
  sseResyncRequiredEventSchema,
  sseNotificationChangedEventSchema,
  sseAnnouncementChangedEventSchema,
  sseAnnouncementAcknowledgedEventSchema,
])

const TERMINAL_CONNECT_ERROR_CODES = new Set<ErrorCode>([
  ErrorCode.AUTH_SESSION_REVOKED,
  ErrorCode.AUTH_REQUIRED,
  ErrorCode.AUTH_SESSION_STALE,
  ErrorCode.PASSWORD_CHANGE_REQUIRED,
  ErrorCode.TENANT_SELECTION_REQUIRED,
  ErrorCode.TENANT_UNAVAILABLE,
  ErrorCode.TENANT_MAINTENANCE,
  ErrorCode.SYSTEM_MAINTENANCE,
])

export interface ParsedSseFrame {
  readonly event: string | null
  readonly data: string
}

export interface SseFrameParser {
  feed: (chunk: Uint8Array | string) => ParsedSseFrame[]
  flush: () => ParsedSseFrame[]
}

/**
 * 增量 SSE 帧解析器：支持任意字节/字符分块边界、\r\n / \n / \r 换行、多行 data: 拼接与注释行忽略。
 */
export function createSseFrameParser(): SseFrameParser {
  const decoder = new TextDecoder('utf-8')
  let pendingLine = ''
  let swallowLeadingLf = false
  let currentEvent: string | null = null
  let dataLines: string[] = []

  const dispatchIfReady = (frames: ParsedSseFrame[]): void => {
    if (dataLines.length > 0) {
      frames.push({
        event: currentEvent,
        data: dataLines.join('\n'),
      })
    }
    currentEvent = null
    dataLines = []
  }

  const processLine = (line: string, frames: ParsedSseFrame[]): void => {
    if (line.length === 0) {
      dispatchIfReady(frames)
      return
    }
    // 注释行（例如 `: ping` 心跳）直接忽略
    if (line.startsWith(':')) {
      return
    }

    const colonIndex = line.indexOf(':')
    let field: string
    let value: string
    if (colonIndex === -1) {
      field = line
      value = ''
    } else {
      field = line.slice(0, colonIndex)
      value = line.slice(colonIndex + 1)
      if (value.startsWith(' ')) {
        value = value.slice(1)
      }
    }

    if (field === 'event') {
      currentEvent = value
    } else if (field === 'data') {
      dataLines.push(value)
    }
  }

  const pushText = (text: string): ParsedSseFrame[] => {
    const frames: ParsedSseFrame[] = []
    if (text.length === 0) {
      return frames
    }

    let startIndex = 0
    if (swallowLeadingLf) {
      swallowLeadingLf = false
      if (text.startsWith('\n')) {
        startIndex = 1
      }
    }

    for (let index = startIndex; index < text.length; index += 1) {
      const ch = text[index] ?? ''
      if (ch === '\r') {
        processLine(pendingLine, frames)
        pendingLine = ''
        if (index + 1 < text.length) {
          if (text[index + 1] === '\n') {
            index += 1
          }
        } else {
          // 当前块以 \r 结尾，若下一块以 \n 开头则合并为单个 CRLF
          swallowLeadingLf = true
        }
      } else if (ch === '\n') {
        processLine(pendingLine, frames)
        pendingLine = ''
      } else {
        pendingLine += ch
      }
    }

    return frames
  }

  return {
    feed(chunk) {
      const text = typeof chunk === 'string' ? chunk : decoder.decode(chunk, { stream: true })
      return pushText(text)
    },
    flush() {
      const tail = decoder.decode()
      return pushText(tail)
    },
  }
}

export function parseSseEventFrame(frame: ParsedSseFrame): SseEvent | null {
  if (!frame.data.trim()) {
    return null
  }
  let parsedJson: unknown
  try {
    parsedJson = JSON.parse(frame.data)
  } catch {
    return null
  }
  const checked = sseEventSchema.safeParse(parsedJson)
  if (!checked.success) {
    return null
  }
  const event: SseEvent = checked.data
  if (frame.event !== null && frame.event.length > 0 && frame.event !== event.type) {
    return null
  }
  return event
}

export function computeSseBackoffMs(attempt: number, options?: SseBackoffOptions): number {
  const base = Math.max(1, options?.baseBackoffMs ?? DEFAULT_SSE_BASE_BACKOFF_MS)
  const max = Math.max(base, options?.maxBackoffMs ?? DEFAULT_SSE_MAX_BACKOFF_MS)
  const jitter = Math.min(1, Math.max(0, options?.jitterRatio ?? DEFAULT_SSE_JITTER_RATIO))
  const random = options?.random ?? Math.random

  const clampedAttempt = Math.max(0, Math.min(attempt, 20))
  const exponential = Math.min(max, base * 2 ** clampedAttempt)
  const factor = 1 + (random() * 2 - 1) * jitter
  return Math.max(1, Math.round(exponential * factor))
}

function isWorkspaceSessionType(sessionType: SessionType | null): boolean {
  return sessionType === SessionType.platform || sessionType === SessionType.tenant
}

function isEventMatchingCurrentStamp(
  event: SseEvent,
  currentStamp: SseSessionStamp,
  originLocalVersion: number,
): boolean {
  if (currentStamp.localVersion !== originLocalVersion) {
    return false
  }
  if (!isWorkspaceSessionType(currentStamp.sessionType)) {
    return false
  }
  if (currentStamp.sessionVersion === null || event.session_version !== currentStamp.sessionVersion) {
    return false
  }
  const eventTenantId = event.tenant_id ?? null
  const currentTenantId = currentStamp.tenantId ?? null
  return eventTenantId === currentTenantId
}

function parseErrorResponse(status: number, rawText: string): ApiError | null {
  let parsed: unknown
  try {
    parsed = JSON.parse(rawText)
  } catch {
    return null
  }
  const checked = errorResponseSchema.safeParse(parsed)
  if (!checked.success) {
    return null
  }
  return new ApiError(status, checked.data as ErrorResponse)
}

function extractRetryAfterMs(error: ApiError): number {
  const raw = error.detail?.retry_after_seconds
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
    return Math.round(raw * 1000)
  }
  return 0
}

type ListenerMap = {
  ready: Set<(event: SseReadyEvent) => void>
  'task.updated': Set<(event: SseTaskUpdatedEvent) => void>
  'permissions.changed': Set<(event: SsePermissionsChangedEvent) => void>
  'config.changed': Set<(event: SseConfigChangedEvent) => void>
  reauth_required: Set<(event: SseReauthRequiredEvent) => void>
  session_closed: Set<(event: SseSessionClosedEvent) => void>
  resync_required: Set<(event: SseResyncRequiredEvent) => void>
  'notification.changed': Set<(event: SseNotificationChangedEvent) => void>
  'announcement.changed': Set<(event: SseAnnouncementChangedEvent) => void>
  'announcement.acknowledged': Set<(event: SseAnnouncementAcknowledgedEvent) => void>
}

export function createSseClient(options: CreateSseClientOptions): SseClient {
  const streamUrl = options.url ?? SSE_STREAM_ENDPOINT
  const fetchFn = options.fetchImpl ?? ((...args: Parameters<typeof fetch>) => globalThis.fetch(...args))
  const setTimer = options.setTimeoutImpl ?? ((cb: () => void, ms: number) => globalThis.setTimeout(cb, ms))
  const clearTimer =
    options.clearTimeoutImpl ??
    ((id: ReturnType<typeof globalThis.setTimeout>) => {
      globalThis.clearTimeout(id)
    })

  const listeners: ListenerMap = {
    ready: new Set(),
    'task.updated': new Set(),
    'permissions.changed': new Set(),
    'config.changed': new Set(),
    reauth_required: new Set(),
    session_closed: new Set(),
    resync_required: new Set(),
    'notification.changed': new Set(),
    'announcement.changed': new Set(),
    'announcement.acknowledged': new Set(),
  }
  const resyncListeners = new Set<(event: SseReadyEvent) => void>()

  let state: SseConnectionState = 'idle'
  let running = false
  let activeRunId = 0
  let backoffAttempt = 0
  let activeStamp: SseSessionStamp | null = null
  let activeAbortController: AbortController | null = null
  let activeReader: ReadableStreamDefaultReader<Uint8Array> | null = null
  let reconnectTimer: ReturnType<typeof globalThis.setTimeout> | null = null

  const setState = (next: SseConnectionState): void => {
    if (state !== next) {
      state = next
      options.onStateChange?.(next)
    }
  }

  const clearPendingTimer = (): void => {
    if (reconnectTimer !== null) {
      clearTimer(reconnectTimer)
      reconnectTimer = null
    }
  }

  const abortActiveConnection = (): void => {
    const reader = activeReader
    activeReader = null
    if (reader !== null) {
      void reader.cancel().catch(() => undefined)
    }
    const controller = activeAbortController
    activeAbortController = null
    if (controller !== null && !controller.signal.aborted) {
      controller.abort()
    }
  }

  const isRunCurrent = (runId: number): boolean => running && activeRunId === runId

  const emitEvent = (event: SseEvent): void => {
    options.onBeforeEvent?.(event)
    switch (event.type) {
      case 'ready':
        for (const handler of [...listeners.ready]) {
          handler(event)
        }
        for (const handler of [...resyncListeners]) {
          handler(event)
        }
        break
      case 'task.updated':
        for (const handler of [...listeners['task.updated']]) {
          handler(event)
        }
        break
      case 'permissions.changed':
        for (const handler of [...listeners['permissions.changed']]) {
          handler(event)
        }
        break
      case 'config.changed':
        for (const handler of [...listeners['config.changed']]) {
          handler(event)
        }
        break
      case 'reauth_required':
        for (const handler of [...listeners.reauth_required]) {
          handler(event)
        }
        break
      case 'session_closed':
        for (const handler of [...listeners.session_closed]) {
          handler(event)
        }
        break
      case 'resync_required':
        for (const handler of [...listeners.resync_required]) {
          handler(event)
        }
        break
      case 'notification.changed':
        for (const handler of [...listeners['notification.changed']]) {
          handler(event)
        }
        break
      case 'announcement.changed':
        for (const handler of [...listeners['announcement.changed']]) {
          handler(event)
        }
        break
      case 'announcement.acknowledged':
        for (const handler of [...listeners['announcement.acknowledged']]) {
          handler(event)
        }
        break
    }
  }

  const scheduleReconnect = (runId: number, minDelayMs = 0): void => {
    if (!isRunCurrent(runId)) {
      return
    }
    clearPendingTimer()
    const computed = computeSseBackoffMs(backoffAttempt, options)
    backoffAttempt += 1
    const delayMs = Math.max(computed, minDelayMs)
    setState('reconnecting')
    reconnectTimer = setTimer(() => {
      reconnectTimer = null
      if (!isRunCurrent(runId)) {
        return
      }
      void connectOnce(runId)
    }, delayMs)
  }

  const refreshAndReconnect = async (
    runId: number,
    sentToken: string | null,
    originStamp: SseSessionStamp,
  ): Promise<void> => {
    if (!isRunCurrent(runId)) {
      return
    }
    setState('reconnecting')
    try {
      await options.refreshAccessToken({
        failedToken: sentToken,
        originEpoch: originStamp.localVersion,
      })
    } catch (error) {
      if (!isRunCurrent(runId) || isStaleSessionResponseError(error)) {
        return
      }
      if (
        error instanceof ApiError &&
        (error.code === ErrorCode.AUTH_SESSION_REVOKED || error.code === ErrorCode.AUTH_REQUIRED)
      ) {
        stop()
        return
      }
      scheduleReconnect(runId)
      return
    }

    if (!isRunCurrent(runId)) {
      return
    }
    const latestStamp = options.getSessionStamp()
    if (latestStamp.localVersion !== originStamp.localVersion || !isWorkspaceSessionType(latestStamp.sessionType)) {
      return
    }
    backoffAttempt = 0
    void connectOnce(runId)
  }

  const connectOnce = async (runId: number): Promise<void> => {
    if (!isRunCurrent(runId)) {
      return
    }

    const originStamp = options.getSessionStamp()
    const token = options.getAccessToken()
    if (!isWorkspaceSessionType(originStamp.sessionType) || token === null) {
      running = false
      activeStamp = null
      setState('idle')
      return
    }

    const trustedOrigin =
      options.allowedOrigin ?? (typeof window !== 'undefined' ? window.location.origin : 'http://localhost')
    const requestUrl = resolveTrustedApiUrl(streamUrl, trustedOrigin)

    abortActiveConnection()
    const controller = new AbortController()
    activeAbortController = controller
    setState(backoffAttempt > 0 ? 'reconnecting' : 'connecting')

    const headers = new Headers({
      Authorization: `Bearer ${token}`,
      Accept: 'text/event-stream',
      [CSRF_HEADER_NAME]: CSRF_HEADER_VALUE,
    })

    let response: Response
    try {
      response = await fetchFn(requestUrl, {
        method: 'GET',
        headers,
        cache: 'no-store',
        credentials: 'include',
        signal: controller.signal,
      })
    } catch {
      if (!isRunCurrent(runId) || controller.signal.aborted) {
        return
      }
      scheduleReconnect(runId)
      return
    }

    if (!isRunCurrent(runId)) {
      void response.body?.cancel().catch(() => undefined)
      return
    }

    if (!response.ok) {
      let rawText: string
      try {
        rawText = await response.text()
      } catch {
        rawText = ''
      }
      if (!isRunCurrent(runId)) {
        return
      }
      const apiError = parseErrorResponse(response.status, rawText)
      if (apiError !== null) {
        if (apiError.code === ErrorCode.AUTH_TOKEN_EXPIRED) {
          await refreshAndReconnect(runId, token, originStamp)
          return
        }
        if (TERMINAL_CONNECT_ERROR_CODES.has(apiError.code)) {
          stop()
          await options.onConnectError?.(apiError, originStamp.localVersion)
          return
        }
        if (apiError.code === ErrorCode.RATE_LIMITED) {
          scheduleReconnect(runId, extractRetryAfterMs(apiError))
          return
        }
      }
      scheduleReconnect(runId)
      return
    }

    if (response.body === null) {
      scheduleReconnect(runId)
      return
    }

    const reader = response.body.getReader()
    activeReader = reader
    const parser = createSseFrameParser()
    let terminalEvent: 'reauth_required' | 'session_closed' | 'resync_required' | null = null
    let closedEvent: SseSessionClosedEvent | null = null

    try {
      while (isRunCurrent(runId)) {
        const result = await reader.read()
        if (!isRunCurrent(runId)) {
          return
        }
        const frames = result.done ? parser.flush() : parser.feed(result.value)

        for (const frame of frames) {
          if (!isRunCurrent(runId)) {
            return
          }
          const event = parseSseEventFrame(frame)
          if (event === null) {
            continue
          }
          const currentStamp = options.getSessionStamp()
          if (!isEventMatchingCurrentStamp(event, currentStamp, originStamp.localVersion)) {
            continue
          }

          if (event.type === 'ready') {
            backoffAttempt = 0
            setState('open')
            emitEvent(event)
            continue
          }

          if (event.type === 'reauth_required') {
            terminalEvent = 'reauth_required'
            emitEvent(event)
            break
          }

          if (event.type === 'session_closed') {
            terminalEvent = 'session_closed'
            closedEvent = event
            emitEvent(event)
            break
          }

          if (event.type === 'resync_required') {
            terminalEvent = 'resync_required'
            emitEvent(event)
            break
          }

          emitEvent(event)
        }

        if (terminalEvent !== null || result.done) {
          break
        }
      }
    } catch {
      if (!isRunCurrent(runId) || controller.signal.aborted) {
        return
      }
      scheduleReconnect(runId)
      return
    } finally {
      if (activeReader === reader) {
        activeReader = null
      }
      void reader.cancel().catch(() => undefined)
      if (activeAbortController === controller) {
        activeAbortController = null
      }
    }

    if (!isRunCurrent(runId)) {
      return
    }

    if (terminalEvent === 'reauth_required') {
      await refreshAndReconnect(runId, token, originStamp)
      return
    }

    if (terminalEvent === 'session_closed' && closedEvent !== null) {
      stop()
      await options.onSessionClosed?.(closedEvent, originStamp.localVersion)
      return
    }

    if (terminalEvent === 'resync_required') {
      backoffAttempt = 0
      void connectOnce(runId)
      return
    }

    // 无终止事件 EOF：按指数退避重连
    scheduleReconnect(runId)
  }

  const start = (): void => {
    const stamp = options.getSessionStamp()
    const token = options.getAccessToken()
    if (!isWorkspaceSessionType(stamp.sessionType) || token === null) {
      return
    }
    if (
      running &&
      activeStamp !== null &&
      activeStamp.localVersion === stamp.localVersion &&
      activeStamp.sessionVersion === stamp.sessionVersion &&
      activeStamp.tenantId === stamp.tenantId &&
      activeStamp.sessionType === stamp.sessionType
    ) {
      return
    }

    clearPendingTimer()
    abortActiveConnection()
    activeRunId += 1
    running = true
    backoffAttempt = 0
    activeStamp = stamp
    const runId = activeRunId
    void connectOnce(runId)
  }

  const stop = (): void => {
    running = false
    activeRunId += 1
    activeStamp = null
    backoffAttempt = 0
    clearPendingTimer()
    abortActiveConnection()
    setState('closed')
  }

  const reconnect = (): void => {
    stop()
    start()
  }

  return {
    start,
    stop,
    reconnect,
    getState: () => state,
    subscribe<T extends SseEventType>(type: T, handler: (event: SseEventByType<T>) => void): () => void {
      const bucket = listeners[type] as Set<(event: SseEventByType<T>) => void>
      bucket.add(handler)
      return () => {
        bucket.delete(handler)
      }
    },
    subscribeResync(handler: (event: SseReadyEvent) => void): () => void {
      resyncListeners.add(handler)
      return () => {
        resyncListeners.delete(handler)
      }
    },
  }
}

let defaultSseClient: SseClient | null = null

export function setDefaultSseClient(client: SseClient | null): void {
  defaultSseClient = client
}

export function getDefaultSseClient(): SseClient | null {
  return defaultSseClient
}

export interface UseSseSubscriptionOptions {
  enabled?: boolean
  client?: SseClient | null
}

const useIsomorphicLayoutEffect = typeof window !== 'undefined' ? useLayoutEffect : useEffect

/**
 * 订阅指定类型的实时 SSE 事件；自动跟随默认或显式注入的 SseClient 生命周期。
 *
 * 使用 layout effect 在 DOM 提交后、浏览器绘制前同步完成订阅，避免抽屉/弹窗刚打开时
 * 初次快照请求与首帧绘制间隙内漏接快速推进的 task.updated 事件。
 */
export function useSseEvent<T extends SseEventType>(
  type: T,
  handler: (event: SseEventByType<T>) => void,
  options?: UseSseSubscriptionOptions,
): void {
  const enabled = options?.enabled ?? true
  const client = options?.client !== undefined ? options.client : defaultSseClient
  const handlerRef = useRef(handler)

  useIsomorphicLayoutEffect(() => {
    handlerRef.current = handler
  }, [handler])

  useIsomorphicLayoutEffect(() => {
    if (!enabled || client === null) {
      return
    }
    return client.subscribe(type, (event) => {
      handlerRef.current(event)
    })
  }, [client, enabled, type])
}

/**
 * 订阅 SSE 建连/重连后的 ready 补拉信号；每次收到 ready 事件即触发回调失效重取。
 */
export function useSseResync(handler: (event: SseReadyEvent) => void, options?: UseSseSubscriptionOptions): void {
  const enabled = options?.enabled ?? true
  const client = options?.client !== undefined ? options.client : defaultSseClient
  const handlerRef = useRef(handler)

  useIsomorphicLayoutEffect(() => {
    handlerRef.current = handler
  }, [handler])

  useIsomorphicLayoutEffect(() => {
    if (!enabled || client === null) {
      return
    }
    return client.subscribeResync((event) => {
      handlerRef.current(event)
    })
  }, [client, enabled])
}
