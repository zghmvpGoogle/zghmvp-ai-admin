import { z } from 'zod'

import { ErrorCode, type ErrorResponse, type SessionTokenResponse, type SessionType } from '@/api/generated/model'
import type { OperationContract } from '@/api/generated/response-schemas'
import {
  isChunkLoadError,
  isSchemaChunkLoadError,
  notifyChunkReloadRequired,
  SchemaChunkLoadError,
} from '@/lib/chunk-error'
import { compareOpenApiPaths } from '@/lib/openapi-path'
import { recordLastFailedRequestId } from '@/lib/monitoring'
import { enterSystemMaintenance } from '@/lib/system-maintenance'

export const CSRF_HEADER_NAME = 'X-Requested-With'
export const CSRF_HEADER_VALUE = 'XMLHttpRequest'

const CSRF_PROTECTED_POST_PATHS = new Set<string>(['/api/v1/session/refresh', '/api/v1/session/logout'])
const PUBLIC_NO_AUTH_PATHS = new Set<string>(['/api/v1/session/login', '/api/v1/session/refresh'])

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

const errorCodeValues = Object.values(ErrorCode) as [ErrorCode, ...ErrorCode[]]

const errorResponseSchema = z.strictObject({
  code: z.enum(errorCodeValues),
  message: z.string().min(1),
  detail: z.record(z.string(), jsonValueSchema).nullable().optional(),
})

export class ApiError extends Error {
  readonly status: number
  readonly code: ErrorCode
  readonly detail: ErrorResponse['detail']
  readonly response: ErrorResponse

  constructor(status: number, response: ErrorResponse) {
    super(response.message)
    this.name = 'ApiError'
    this.status = status
    this.code = response.code
    this.detail = response.detail
    this.response = response
  }
}

export class ContractError extends Error {
  readonly status: number
  readonly rawBody: string

  constructor(status: number, rawBody: string, reason?: string) {
    super(
      reason
        ? `接口响应不符合契约（HTTP ${String(status)}）：${reason}`
        : `接口响应不符合契约（HTTP ${String(status)}）`,
    )
    this.name = 'ContractError'
    this.status = status
    this.rawBody = rawBody
  }
}

export class StaleSessionResponseError extends Error {
  readonly requestSessionVersion: number
  readonly currentSessionVersion: number
  readonly requestTenantId: string | null
  readonly currentTenantId: string | null

  constructor(
    requestSessionVersion: number,
    currentSessionVersion: number,
    options?: { requestTenantId?: string | null; currentTenantId?: string | null },
  ) {
    super(
      `会话已切换（发出版本 ${String(requestSessionVersion)}，当前版本 ${String(currentSessionVersion)}），已丢弃迟到响应`,
    )
    this.name = 'StaleSessionResponseError'
    this.requestSessionVersion = requestSessionVersion
    this.currentSessionVersion = currentSessionVersion
    this.requestTenantId = options?.requestTenantId ?? null
    this.currentTenantId = options?.currentTenantId ?? null
  }
}

export class UntrustedApiOriginError extends Error {
  readonly targetUrl: string
  readonly expectedOrigin: string

  constructor(targetUrl: string, expectedOrigin: string) {
    super(`禁止向非同源可信接口地址发送请求（目标：${targetUrl}，允许源：${expectedOrigin}）`)
    this.name = 'UntrustedApiOriginError'
    this.targetUrl = targetUrl
    this.expectedOrigin = expectedOrigin
  }
}

/** 强制公告门禁核对失败或超时：门禁未知时非白名单请求在本地拒绝、不发出，由工作区提示重试。 */
export class AnnouncementGateUnavailableError extends Error {
  constructor() {
    super('暂时无法确认是否有待确认的强制公告，请重试')
    this.name = 'AnnouncementGateUnavailableError'
  }
}

export function isAnnouncementGateUnavailableError(error: unknown): error is AnnouncementGateUnavailableError {
  return error instanceof AnnouncementGateUnavailableError
}

export function isStaleSessionResponseError(error: unknown): error is StaleSessionResponseError {
  return error instanceof StaleSessionResponseError
}

export function isGloballyHandledClientError(error: unknown): boolean {
  return (
    isStaleSessionResponseError(error) || isSchemaChunkLoadError(error) || isAnnouncementGateUnavailableError(error)
  )
}

export function resolveTrustedApiUrl(rawUrl: string, trustedOrigin: string = window.location.origin): URL {
  const trimmed = rawUrl.trim()
  const normalizedTrustedOrigin = new URL(trustedOrigin).origin

  // 显式拒绝空地址与协议相对 URL（//...），防止跨源泄露访问令牌与 Cookie
  if (!trimmed || trimmed.startsWith('//') || trimmed.startsWith('\\\\')) {
    throw new UntrustedApiOriginError(rawUrl, normalizedTrustedOrigin)
  }

  let resolved: URL
  try {
    resolved = new URL(trimmed, normalizedTrustedOrigin)
  } catch {
    throw new UntrustedApiOriginError(rawUrl, normalizedTrustedOrigin)
  }

  if (resolved.origin !== normalizedTrustedOrigin || resolved.username || resolved.password) {
    throw new UntrustedApiOriginError(rawUrl, normalizedTrustedOrigin)
  }

  return resolved
}

export interface ApiFetchInit extends RequestInit {
  /** 跳过自动注入 Authorization 头 */
  skipAuth?: boolean
  /** 跳过统一错误码副作用（仅供内部刷新/退出流程使用，防止递归） */
  skipErrorHandling?: boolean
  /** 仅跳过 AUTH_SESSION_STALE 自动恢复（供 STALE 有界恢复循环内部拉取 /me 使用，避免自等待死锁） */
  skipStaleErrorHandling?: boolean
  /** 跳过会话版本号追踪与会话级 AbortSignal 绑定（如登录、刷新等公开入口） */
  skipSessionVersionCheck?: boolean
}

export interface ServerWorkspaceSnapshot {
  sessionType: SessionType
  sessionVersion: number
  tenantId: string | null
}

export interface ApiClientRuntime {
  getAccessToken: () => string | null
  getSessionVersion: () => number
  getServerWorkspace?: () => ServerWorkspaceSnapshot | null
  getSessionAbortSignal: () => AbortSignal
  isRequestBlockedByHold?: (method: string, pathname: string) => boolean
  /** 强制公告门禁闸门：非白名单请求发出前确认门禁已放行，门禁态或核对失败时抛出本地错误（见 lib/announcement-gate）。 */
  guardAnnouncementGate?: (method: string, pathname: string, waitStartedAt?: number) => Promise<void> | undefined
  refreshAccessToken: (options?: { failedToken?: string | null; originEpoch?: number }) => Promise<SessionTokenResponse>
  onSessionRevoked: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onAuthRequired: (error?: ApiError, originEpoch?: number | null) => Promise<void> | void
  onSessionStale: (context: {
    error: ApiError
    failedToken: string | null
    requestSessionVersion: number | null
  }) => Promise<void> | void
  onPasswordChangeRequired: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onTenantSelectionRequired: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onTenantUnavailable?: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onTenantMaintenance?: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onSystemMaintenance?: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onPermissionDenied: (error: ApiError, originEpoch: number | null) => Promise<void> | void
  onAnnouncementAckRequired?: (error: ApiError, originEpoch: number | null) => Promise<void> | void
}

let defaultApiRuntime: ApiClientRuntime | null = null

export function setDefaultApiRuntime(runtime: ApiClientRuntime | null): void {
  defaultApiRuntime = runtime
}

export function getDefaultApiRuntime(): ApiClientRuntime | null {
  return defaultApiRuntime
}

export function matchOperationContract(
  contracts: readonly OperationContract[],
  method: string,
  pathname: string,
): OperationContract | undefined {
  const upperMethod = method.toUpperCase()
  const matched = contracts.filter((entry) => entry.method === upperMethod && entry.pattern.test(pathname))
  if (matched.length <= 1) {
    return matched[0]
  }
  return [...matched].sort((a, b) => compareOpenApiPaths(a.pathTemplate, b.pathTemplate))[0]
}

interface CombinedAbortSignal {
  signal: AbortSignal | undefined
  cleanup: () => void
}

function combineAbortSignals(
  callerSignal: AbortSignal | null | undefined,
  sessionSignal: AbortSignal | undefined,
): CombinedAbortSignal {
  if (!callerSignal && !sessionSignal) {
    return { signal: undefined, cleanup: () => {} }
  }
  if (!callerSignal) {
    return { signal: sessionSignal, cleanup: () => {} }
  }
  if (!sessionSignal) {
    return { signal: callerSignal, cleanup: () => {} }
  }

  const controller = new AbortController()
  const abortFromCaller = () => {
    controller.abort(callerSignal.reason)
  }
  const abortFromSession = () => {
    controller.abort(sessionSignal.reason)
  }

  if (callerSignal.aborted) {
    abortFromCaller()
    return { signal: controller.signal, cleanup: () => {} }
  }
  if (sessionSignal.aborted) {
    abortFromSession()
    return { signal: controller.signal, cleanup: () => {} }
  }

  callerSignal.addEventListener('abort', abortFromCaller, { once: true })
  sessionSignal.addEventListener('abort', abortFromSession, { once: true })

  return {
    signal: controller.signal,
    cleanup() {
      callerSignal.removeEventListener('abort', abortFromCaller)
      sessionSignal.removeEventListener('abort', abortFromSession)
    },
  }
}

export interface CreateApiFetchOptions {
  getRuntime?: () => ApiClientRuntime | null
  fetchImpl?: typeof fetch
  allowedOrigin?: string
}

export type ApiFetchFn = <T>(url: string, init?: ApiFetchInit) => Promise<T>

export type OperationContractsSource =
  readonly OperationContract[] | (() => readonly OperationContract[] | Promise<readonly OperationContract[]>)

let cachedDefaultOperationContracts: readonly OperationContract[] | null = null
let defaultOperationContractsPromise: Promise<readonly OperationContract[]> | null = null

/** 延迟加载 OpenAPI 响应契约注册表，避免将全量路径契约打入首屏入口分片；首次解析后同步命中内存缓存，避免引入额外微任务 */
export function loadDefaultOperationContracts(): readonly OperationContract[] | Promise<readonly OperationContract[]> {
  if (cachedDefaultOperationContracts !== null) {
    return cachedDefaultOperationContracts
  }
  defaultOperationContractsPromise ??= import('@/api/generated/response-schemas')
    .then((mod) => {
      cachedDefaultOperationContracts = mod.operationContracts
      return mod.operationContracts
    })
    .catch((error: unknown) => {
      defaultOperationContractsPromise = null
      throw error
    })
  return defaultOperationContractsPromise
}

/**
 * 等待强制公告门禁核对，期间调用方或会话的中止信号触发即拒绝。等待结束后调用方须重新同步判定门禁，
 * 并在判定放行的同一同步步骤内发出请求（见 lib/announcement-gate）。
 */
function waitForAnnouncementGate(
  pending: Promise<void>,
  signals: ReadonlyArray<AbortSignal | null | undefined>,
): Promise<void> {
  const active = signals.filter((signal): signal is AbortSignal => signal != null)
  const alreadyAborted = active.find((signal) => signal.aborted)
  if (alreadyAborted) {
    return Promise.reject(toAbortReason(alreadyAborted))
  }
  return new Promise<void>((resolve, reject) => {
    const onAbort = (event: Event) => {
      cleanup()
      reject(toAbortReason(event.target as AbortSignal))
    }
    const cleanup = () => {
      for (const signal of active) {
        signal.removeEventListener('abort', onAbort)
      }
    }
    for (const signal of active) {
      signal.addEventListener('abort', onAbort, { once: true })
    }
    pending.then(
      () => {
        cleanup()
        resolve()
      },
      (error: unknown) => {
        cleanup()
        reject(error instanceof Error ? error : new Error(String(error)))
      },
    )
  })
}

function toAbortReason(signal: AbortSignal): Error {
  return signal.reason instanceof Error ? signal.reason : new DOMException('请求已中止', 'AbortError')
}

export function createApiFetch(contracts: OperationContractsSource, options?: CreateApiFetchOptions): ApiFetchFn {
  const resolveRuntime = options?.getRuntime ?? (() => null)

  return async <T>(url: string, init?: ApiFetchInit): Promise<T> => {
    const trustedOrigin = options?.allowedOrigin ?? window.location.origin
    // 在附加任何认证头或发起 fetch 前强校验同源可信目标
    const requestUrl = resolveTrustedApiUrl(url, trustedOrigin)

    const fetchFn = options?.fetchImpl ?? globalThis.fetch
    const { skipAuth, skipErrorHandling, skipStaleErrorHandling, skipSessionVersionCheck, ...baseInit } = init ?? {}
    const method = (baseInit.method ?? 'GET').toUpperCase()
    const isPublicNoAuth = PUBLIC_NO_AUTH_PATHS.has(requestUrl.pathname)
    const shouldCheckSessionVersion = !skipSessionVersionCheck && !isPublicNoAuth
    const runtime = resolveRuntime()

    const executeAttempt = async (overrideToken: string | null, hasRetried: boolean): Promise<T> => {
      const requestSessionVersion = shouldCheckSessionVersion && runtime ? runtime.getSessionVersion() : null
      const requestWorkspace = shouldCheckSessionVersion && runtime ? (runtime.getServerWorkspace?.() ?? null) : null
      const isRequestStale = (): boolean => {
        if (!shouldCheckSessionVersion || !runtime) {
          return false
        }
        if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
          return true
        }
        if (requestWorkspace !== null) {
          const currentWorkspace = runtime.getServerWorkspace?.() ?? null
          if (
            currentWorkspace === null ||
            currentWorkspace.tenantId !== requestWorkspace.tenantId ||
            currentWorkspace.sessionVersion !== requestWorkspace.sessionVersion ||
            currentWorkspace.sessionType !== requestWorkspace.sessionType
          ) {
            return true
          }
        }
        return false
      }
      const createStaleError = (): StaleSessionResponseError => {
        const currentWorkspace = runtime?.getServerWorkspace?.() ?? null
        return new StaleSessionResponseError(requestSessionVersion ?? 0, runtime?.getSessionVersion() ?? 0, {
          requestTenantId: requestWorkspace?.tenantId ?? null,
          currentTenantId: currentWorkspace?.tenantId ?? null,
        })
      }
      if (!skipAuth && !isPublicNoAuth && runtime?.isRequestBlockedByHold?.(method, requestUrl.pathname)) {
        throw createStaleError()
      }
      // 会话中止信号在请求开始时绑定：等待门禁期间会话切换，请求随旧会话一起中止，绝不改用新会话发出
      const sessionAbortSignal = shouldCheckSessionVersion && runtime ? runtime.getSessionAbortSignal() : undefined
      const guardGate = !skipAuth && !isPublicNoAuth ? runtime?.guardAnnouncementGate : undefined
      let pendingAnnouncementGate = guardGate?.(method, requestUrl.pathname)
      let gateWaitStartedAt: number | undefined
      while (pendingAnnouncementGate !== undefined) {
        gateWaitStartedAt ??= Date.now()
        try {
          await waitForAnnouncementGate(pendingAnnouncementGate, [baseInit.signal, sessionAbortSignal])
        } catch (waitError) {
          if (isRequestStale()) {
            throw createStaleError()
          }
          throw waitError
        }
        if (isRequestStale()) {
          throw createStaleError()
        }
        // 等待期间可能又收到 SSE 事件：发出前重新判定，判定与发出之间不再有异步间隔
        pendingAnnouncementGate = guardGate?.(method, requestUrl.pathname, gateWaitStartedAt)
      }
      const headers = new Headers(baseInit.headers)

      if (method === 'POST' && CSRF_PROTECTED_POST_PATHS.has(requestUrl.pathname) && !headers.has(CSRF_HEADER_NAME)) {
        headers.set(CSRF_HEADER_NAME, CSRF_HEADER_VALUE)
      }

      let sentToken: string | null = null
      if (!skipAuth && !isPublicNoAuth) {
        if (overrideToken !== null) {
          headers.set('Authorization', `Bearer ${overrideToken}`)
          sentToken = overrideToken
        } else if (!headers.has('Authorization')) {
          const token = runtime?.getAccessToken() ?? null
          if (token !== null) {
            headers.set('Authorization', `Bearer ${token}`)
            sentToken = token
          }
        } else {
          const rawAuth = headers.get('Authorization')
          if (rawAuth?.toLowerCase().startsWith('bearer ')) {
            sentToken = rawAuth.slice(7).trim() || null
          }
        }
      }

      const { signal, cleanup } = combineAbortSignals(baseInit.signal, sessionAbortSignal)

      let response: Response
      let rawText = ''
      let binaryBlob: Blob | null = null
      let resolvedContracts: readonly OperationContract[] | null = null
      let pendingContractsPromise: Promise<readonly OperationContract[]> | null = null
      if (typeof contracts === 'function') {
        const loaded = contracts()
        if (loaded instanceof Promise) {
          pendingContractsPromise = loaded
          // 避免在 fetch 失败或非 2xx 分支提前返回时触发 unhandledRejection
          void pendingContractsPromise.catch(() => undefined)
        } else {
          resolvedContracts = loaded
        }
      } else {
        resolvedContracts = contracts
      }

      const resolveContractsOrThrow = async (status: number): Promise<readonly OperationContract[]> => {
        if (resolvedContracts !== null) {
          return resolvedContracts
        }
        try {
          resolvedContracts = await (pendingContractsPromise ??
            Promise.resolve(
              (contracts as () => readonly OperationContract[] | Promise<readonly OperationContract[]>)(),
            ))
        } catch (contractsError) {
          if (isRequestStale()) {
            throw createStaleError()
          }
          if (isChunkLoadError(contractsError)) {
            const mutationSucceeded = method !== 'GET' && method !== 'HEAD'
            notifyChunkReloadRequired({ mutationSucceeded })
            throw new SchemaChunkLoadError({
              status,
              method,
              operationId: `${method} ${requestUrl.pathname}`,
              mutationSucceeded,
              cause: contractsError,
            })
          }
          throw contractsError
        }
        if (isRequestStale()) {
          throw createStaleError()
        }
        return resolvedContracts
      }

      try {
        if (method === 'GET' && requestUrl.pathname === '/api/v1/session/me' && resolvedContracts !== null) {
          const preloadContract = matchOperationContract(resolvedContracts, method, requestUrl.pathname)
          const preloadExpected = preloadContract?.statuses[200]
          if (typeof preloadExpected === 'function') {
            try {
              const preloadResult = preloadExpected()
              if (preloadResult instanceof Promise) {
                void preloadResult.catch(() => undefined)
              }
            } catch {
              // 预加载失败在响应返回后由正式契约解析统一处理
            }
          }
        }
        response = await fetchFn(requestUrl, {
          ...baseInit,
          method,
          headers,
          credentials: baseInit.credentials ?? 'include',
          signal,
        })
        if (response.ok) {
          const activeContracts = resolvedContracts ?? (await resolveContractsOrThrow(response.status))
          const previewContract = matchOperationContract(activeContracts, method, requestUrl.pathname)
          if (previewContract?.statuses[response.status] === 'binary') {
            binaryBlob = await response.blob()
          } else {
            rawText = await response.text()
          }
        } else {
          rawText = await response.text()
        }
      } catch (error) {
        if (isRequestStale()) {
          throw createStaleError()
        }
        throw error
      } finally {
        cleanup()
      }

      // 响应返回时核对本页代次与服务端 (tenant_id, session_version, session_type)：期间若已切换会话或租户，直接丢弃迟到响应
      if (isRequestStale()) {
        throw createStaleError()
      }

      if (response.ok) {
        const activeContracts = resolvedContracts ?? (await resolveContractsOrThrow(response.status))
        const contract = matchOperationContract(activeContracts, method, requestUrl.pathname)
        if (!contract) {
          throw new ContractError(response.status, rawText, `未在契约中登记的接口：${method} ${requestUrl.pathname}`)
        }

        const expected = contract.statuses[response.status]
        if (!expected) {
          throw new ContractError(
            response.status,
            rawText,
            `接口 ${contract.operationId} 未声明成功状态码 ${String(response.status)}`,
          )
        }

        if (expected === 'no-content') {
          if (rawText.length > 0) {
            throw new ContractError(
              response.status,
              rawText,
              `接口 ${contract.operationId} 声明 204 无响应体但返回了内容`,
            )
          }
          return { data: undefined, status: response.status, headers: response.headers } as T
        }

        if (expected === 'binary') {
          return { data: binaryBlob ?? new Blob(), status: response.status, headers: response.headers } as T
        }
        if (expected === 'event-stream') {
          return { data: rawText, status: response.status, headers: response.headers } as T
        }

        let data: unknown
        try {
          data = JSON.parse(rawText)
        } catch {
          throw new ContractError(response.status, rawText, '响应体不是合法 JSON')
        }

        let schema: z.ZodType
        let didAwaitAsyncSchema = false
        try {
          const resolvedSchema = typeof expected === 'function' ? expected() : expected
          if (resolvedSchema instanceof Promise) {
            didAwaitAsyncSchema = true
            schema = await resolvedSchema
          } else {
            schema = resolvedSchema
          }
        } catch (schemaError) {
          if (didAwaitAsyncSchema && isRequestStale()) {
            throw createStaleError()
          }
          if (isChunkLoadError(schemaError)) {
            const mutationSucceeded = method !== 'GET' && method !== 'HEAD'
            notifyChunkReloadRequired({ mutationSucceeded })
            throw new SchemaChunkLoadError({
              status: response.status,
              method,
              operationId: contract.operationId,
              mutationSucceeded,
              cause: schemaError,
            })
          }
          throw schemaError
        }
        if (didAwaitAsyncSchema && isRequestStale()) {
          throw createStaleError()
        }
        const checked = schema.safeParse(data)
        if (!checked.success) {
          throw new ContractError(response.status, rawText, checked.error.message)
        }

        return { data: checked.data, status: response.status, headers: response.headers } as T
      }

      recordLastFailedRequestId(response.headers.get('X-Request-ID'))

      let parsed: unknown
      try {
        parsed = JSON.parse(rawText)
      } catch {
        throw new ContractError(response.status, rawText, '错误响应体不是合法 JSON')
      }

      const checkedError = errorResponseSchema.safeParse(parsed)
      if (!checkedError.success) {
        throw new ContractError(response.status, rawText, checkedError.error.message)
      }

      const apiError = new ApiError(response.status, checkedError.data as ErrorResponse)
      if (apiError.code === ErrorCode.SYSTEM_MAINTENANCE) {
        enterSystemMaintenance(apiError.message)
      }
      if (!runtime || skipErrorHandling) {
        throw apiError
      }

      switch (apiError.code) {
        case ErrorCode.AUTH_TOKEN_EXPIRED: {
          if (!hasRetried && !isPublicNoAuth) {
            let refreshed: SessionTokenResponse
            try {
              refreshed = await runtime.refreshAccessToken({
                failedToken: sentToken,
                originEpoch: requestSessionVersion ?? undefined,
              })
            } catch (refreshError) {
              if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
                throw new StaleSessionResponseError(requestSessionVersion, runtime.getSessionVersion())
              }
              // 仅 AUTH_REQUIRED / AUTH_SESSION_REVOKED 已在刷新失败分支清空会话；429/5xx/网络/契约错误原样抛出，绝不误踢回登录页
              throw refreshError
            }

            if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
              throw new StaleSessionResponseError(requestSessionVersion, runtime.getSessionVersion())
            }

            if (requestWorkspace !== null) {
              const refreshedTenantId = refreshed.tenant_id ?? null
              if (
                refreshed.session_type !== requestWorkspace.sessionType ||
                refreshed.session_version !== requestWorkspace.sessionVersion ||
                refreshedTenantId !== requestWorkspace.tenantId
              ) {
                throw new StaleSessionResponseError(requestSessionVersion ?? 0, runtime.getSessionVersion())
              }
            }

            return executeAttempt(refreshed.access_token, true)
          }

          await runtime.onAuthRequired(apiError, requestSessionVersion)
          throw apiError
        }
        case ErrorCode.AUTH_SESSION_REVOKED:
          await runtime.onSessionRevoked(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.AUTH_REQUIRED:
          await runtime.onAuthRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.AUTH_SESSION_STALE:
          if (!skipStaleErrorHandling) {
            await runtime.onSessionStale({
              error: apiError,
              failedToken: sentToken,
              requestSessionVersion,
            })
          }
          throw apiError
        case ErrorCode.PASSWORD_CHANGE_REQUIRED:
          await runtime.onPasswordChangeRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_SELECTION_REQUIRED:
          await runtime.onTenantSelectionRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_UNAVAILABLE:
          await runtime.onTenantUnavailable?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_MAINTENANCE:
          await runtime.onTenantMaintenance?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.SYSTEM_MAINTENANCE:
          await runtime.onSystemMaintenance?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.PERMISSION_DENIED:
          await runtime.onPermissionDenied(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
          await runtime.onAnnouncementAckRequired?.(apiError, requestSessionVersion)
          throw apiError
        default:
          // 业务类稳定错误码（VALIDATION_FAILED、RATE_LIMITED、LAST_PLATFORM_ADMIN、NOT_FOUND 等）原样透传
          throw apiError
      }
    }

    return executeAttempt(null, false)
  }
}

export const apiFetch = createApiFetch(loadDefaultOperationContracts, {
  getRuntime: () => defaultApiRuntime,
})

/**
 * 供 AI SDK v7 DefaultChatTransport 使用的流式请求函数：
 * - 复用同源校验、访问令牌注入、会话级 AbortSignal 中止、401 跨标签单次刷新重试与 403 ANNOUNCEMENT_ACK_REQUIRED 统一门禁拦截；
 * - 2xx 响应直接原样返回流式 Response（不预先缓冲响应体），非 2xx 按标准 ErrorResponse 解析并触发统一错误码副作用后抛出 ApiError。
 */
export function createApiStreamFetch(options?: CreateApiFetchOptions): typeof fetch {
  const resolveRuntime = options?.getRuntime ?? (() => null)

  return async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    const trustedOrigin = options?.allowedOrigin ?? window.location.origin
    const requestUrl = resolveTrustedApiUrl(rawUrl, trustedOrigin)

    const fetchFn = options?.fetchImpl ?? globalThis.fetch
    const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase()
    const isPublicNoAuth = PUBLIC_NO_AUTH_PATHS.has(requestUrl.pathname)
    const runtime = resolveRuntime()

    const executeAttempt = async (overrideToken: string | null, hasRetried: boolean): Promise<Response> => {
      const requestSessionVersion = !isPublicNoAuth && runtime ? runtime.getSessionVersion() : null
      const requestWorkspace = !isPublicNoAuth && runtime ? (runtime.getServerWorkspace?.() ?? null) : null

      const isRequestStale = (): boolean => {
        if (isPublicNoAuth || !runtime) {
          return false
        }
        if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
          return true
        }
        if (requestWorkspace !== null) {
          const currentWorkspace = runtime.getServerWorkspace?.() ?? null
          if (
            currentWorkspace === null ||
            currentWorkspace.tenantId !== requestWorkspace.tenantId ||
            currentWorkspace.sessionVersion !== requestWorkspace.sessionVersion ||
            currentWorkspace.sessionType !== requestWorkspace.sessionType
          ) {
            return true
          }
        }
        return false
      }

      const createStaleError = (): StaleSessionResponseError => {
        const currentWorkspace = runtime?.getServerWorkspace?.() ?? null
        return new StaleSessionResponseError(requestSessionVersion ?? 0, runtime?.getSessionVersion() ?? 0, {
          requestTenantId: requestWorkspace?.tenantId ?? null,
          currentTenantId: currentWorkspace?.tenantId ?? null,
        })
      }
      if (!isPublicNoAuth && runtime?.isRequestBlockedByHold?.(method, requestUrl.pathname)) {
        throw createStaleError()
      }
      // 会话中止信号在请求开始时绑定：等待门禁期间会话切换，请求随旧会话一起中止，绝不改用新会话令牌发出
      const sessionAbortSignal = !isPublicNoAuth && runtime ? runtime.getSessionAbortSignal() : undefined
      const guardGate = !isPublicNoAuth ? runtime?.guardAnnouncementGate : undefined
      let pendingAnnouncementGate = guardGate?.(method, requestUrl.pathname)
      let gateWaitStartedAt: number | undefined
      while (pendingAnnouncementGate !== undefined) {
        gateWaitStartedAt ??= Date.now()
        try {
          await waitForAnnouncementGate(pendingAnnouncementGate, [init?.signal, sessionAbortSignal])
        } catch (waitError) {
          if (isRequestStale()) {
            throw createStaleError()
          }
          throw waitError
        }
        if (isRequestStale()) {
          throw createStaleError()
        }
        // 等待期间可能又收到 SSE 事件：发出前重新判定，判定与发出之间不再有异步间隔
        pendingAnnouncementGate = guardGate?.(method, requestUrl.pathname, gateWaitStartedAt)
      }

      const headers = new Headers(input instanceof Request ? input.headers : undefined)
      if (init?.headers) {
        const extra = new Headers(init.headers)
        extra.forEach((value, key) => {
          headers.set(key, value)
        })
      }

      let sentToken: string | null = null
      if (!isPublicNoAuth) {
        if (overrideToken !== null) {
          headers.set('Authorization', `Bearer ${overrideToken}`)
          sentToken = overrideToken
        } else if (!headers.has('Authorization')) {
          const token = runtime?.getAccessToken() ?? null
          if (token !== null) {
            headers.set('Authorization', `Bearer ${token}`)
            sentToken = token
          }
        } else {
          const rawAuth = headers.get('Authorization')
          if (rawAuth?.toLowerCase().startsWith('bearer ')) {
            sentToken = rawAuth.slice(7).trim() || null
          }
        }
      }

      const { signal, cleanup } = combineAbortSignals(init?.signal, sessionAbortSignal)

      let response: Response
      try {
        response = await fetchFn(requestUrl, {
          ...init,
          method,
          headers,
          credentials: init?.credentials ?? 'include',
          signal,
        })
      } catch (error) {
        cleanup()
        if (isRequestStale()) {
          throw createStaleError()
        }
        throw error
      }

      if (isRequestStale()) {
        cleanup()
        void response.body?.cancel().catch(() => undefined)
        throw createStaleError()
      }

      if (response.ok) {
        // 保持会话中止信号在流式读取期间仍有效；当流被中止或读毕时释放监听
        if (signal) {
          signal.addEventListener('abort', cleanup, { once: true })
        }
        return response
      }

      let rawText: string
      try {
        rawText = await response.text()
      } finally {
        cleanup()
      }

      if (isRequestStale()) {
        throw createStaleError()
      }

      recordLastFailedRequestId(response.headers.get('X-Request-ID'))

      let parsed: unknown
      try {
        parsed = JSON.parse(rawText)
      } catch {
        throw new ContractError(response.status, rawText, '错误响应体不是合法 JSON')
      }

      const checkedError = errorResponseSchema.safeParse(parsed)
      if (!checkedError.success) {
        throw new ContractError(response.status, rawText, checkedError.error.message)
      }

      const apiError = new ApiError(response.status, checkedError.data as ErrorResponse)
      if (apiError.code === ErrorCode.SYSTEM_MAINTENANCE) {
        enterSystemMaintenance(apiError.message)
      }
      if (!runtime) {
        throw apiError
      }

      switch (apiError.code) {
        case ErrorCode.AUTH_TOKEN_EXPIRED: {
          if (!hasRetried && !isPublicNoAuth) {
            let refreshed: SessionTokenResponse
            try {
              refreshed = await runtime.refreshAccessToken({
                failedToken: sentToken,
                originEpoch: requestSessionVersion ?? undefined,
              })
            } catch (refreshError) {
              if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
                throw new StaleSessionResponseError(requestSessionVersion, runtime.getSessionVersion())
              }
              throw refreshError
            }

            if (requestSessionVersion !== null && runtime.getSessionVersion() !== requestSessionVersion) {
              throw new StaleSessionResponseError(requestSessionVersion, runtime.getSessionVersion())
            }

            if (requestWorkspace !== null) {
              const refreshedTenantId = refreshed.tenant_id ?? null
              if (
                refreshed.session_type !== requestWorkspace.sessionType ||
                refreshed.session_version !== requestWorkspace.sessionVersion ||
                refreshedTenantId !== requestWorkspace.tenantId
              ) {
                throw new StaleSessionResponseError(requestSessionVersion ?? 0, runtime.getSessionVersion())
              }
            }

            return executeAttempt(refreshed.access_token, true)
          }

          await runtime.onAuthRequired(apiError, requestSessionVersion)
          throw apiError
        }
        case ErrorCode.AUTH_SESSION_REVOKED:
          await runtime.onSessionRevoked(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.AUTH_REQUIRED:
          await runtime.onAuthRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.AUTH_SESSION_STALE:
          await runtime.onSessionStale({
            error: apiError,
            failedToken: sentToken,
            requestSessionVersion,
          })
          throw apiError
        case ErrorCode.PASSWORD_CHANGE_REQUIRED:
          await runtime.onPasswordChangeRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_SELECTION_REQUIRED:
          await runtime.onTenantSelectionRequired(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_UNAVAILABLE:
          await runtime.onTenantUnavailable?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.TENANT_MAINTENANCE:
          await runtime.onTenantMaintenance?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.SYSTEM_MAINTENANCE:
          await runtime.onSystemMaintenance?.(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.PERMISSION_DENIED:
          await runtime.onPermissionDenied(apiError, requestSessionVersion)
          throw apiError
        case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
          await runtime.onAnnouncementAckRequired?.(apiError, requestSessionVersion)
          throw apiError
        default:
          throw apiError
      }
    }

    return executeAttempt(null, false)
  }
}

export const apiStreamFetch = createApiStreamFetch({
  getRuntime: () => defaultApiRuntime,
})
