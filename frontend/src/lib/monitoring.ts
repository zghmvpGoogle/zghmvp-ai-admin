/**
 * 前端错误监控初始化与事件/面包屑脱敏（@sentry/react -> 同源 Nginx 隧道 /_monitoring/envelope）。
 *
 * 铁律（#129 / #130）：
 * - VITE_SENTRY_DSN 为空时不初始化（零外发）；
 * - 固定走同源隧道 /_monitoring/envelope，CSP connect-src 保持 'self'；
 * - sendDefaultPii: false、tracesSampleRate: 0.1、禁用 Replay；
 * - beforeSend / beforeBreadcrumb 彻底清除请求体、认证头、Cookie、URL 查询串/片段与所有 PII。
 */

import type { Breadcrumb, ErrorEvent } from '@sentry/react'

import { isSensitiveKey, redactMapping, redactText, redactUrl, redactValue } from '@/lib/redaction'

export const MONITORING_TUNNEL_PATH = '/_monitoring/envelope'

const SENSITIVE_HEADER_KEYS: ReadonlySet<string> = new Set([
  'authorization',
  'cookie',
  'set-cookie',
  'proxy-authorization',
  'x-api-key',
  'x-auth-token',
])

let lastFailedRequestId: string | null = null
let initialized = false
let pendingInitPromise: Promise<boolean> | null = null

export function recordLastFailedRequestId(requestId: string | null): void {
  const trimmed = requestId?.trim() ?? ''
  lastFailedRequestId = trimmed.length > 0 ? trimmed.slice(0, 128) : null
}

export function getLastFailedRequestId(): string | null {
  return lastFailedRequestId
}

export function scrubSentryBreadcrumb(breadcrumb: Breadcrumb): Breadcrumb {
  const next: Breadcrumb = { ...breadcrumb }
  if (typeof next.message === 'string') {
    next.message = redactText(next.message)
  }
  if (next.data && typeof next.data === 'object') {
    const cleaned: Record<string, unknown> = {}
    for (const [key, val] of Object.entries(next.data)) {
      const lower = key.toLowerCase()
      if (isSensitiveKey(key) || lower === 'body' || lower === 'data' || lower === 'cookies') {
        continue
      }
      if ((lower === 'url' || lower === 'to' || lower === 'from') && typeof val === 'string') {
        cleaned[key] = redactUrl(val)
      } else {
        cleaned[key] = redactValue(val)
      }
    }
    next.data = cleaned
  }
  return next
}

export function scrubSentryEvent(event: ErrorEvent): ErrorEvent {
  const next: ErrorEvent = { ...event }

  if (next.request && typeof next.request === 'object') {
    const req = { ...next.request }
    delete req.data
    delete req.cookies
    delete req.query_string
    if (typeof req.url === 'string') {
      req.url = redactUrl(req.url)
    }
    if (req.headers && typeof req.headers === 'object') {
      const headers: Record<string, string> = {}
      for (const [k, v] of Object.entries(req.headers)) {
        if (SENSITIVE_HEADER_KEYS.has(k.toLowerCase()) || isSensitiveKey(k)) {
          continue
        }
        headers[k] = typeof v === 'string' ? redactText(v) : String(v)
      }
      req.headers = headers
    }
    next.request = req
  }

  if (next.user && typeof next.user === 'object') {
    const user = { ...next.user }
    delete user.email
    delete user.ip_address
    delete user.username
    delete user.name
    next.user = user
  }

  if (typeof next.message === 'string') {
    next.message = redactText(next.message)
  }

  if (next.exception?.values) {
    next.exception = {
      ...next.exception,
      values: next.exception.values.map((item) => ({
        ...item,
        value: typeof item.value === 'string' ? redactText(item.value) : item.value,
      })),
    }
  }

  if (Array.isArray(next.breadcrumbs)) {
    next.breadcrumbs = next.breadcrumbs.map((crumb) => scrubSentryBreadcrumb(crumb))
  }

  if (next.extra && typeof next.extra === 'object') {
    next.extra = redactMapping(next.extra)
  }

  if (next.contexts && typeof next.contexts === 'object') {
    const nextContexts: Record<string, Record<string, unknown>> = {}
    for (const [ctxKey, ctxVal] of Object.entries(next.contexts)) {
      if (ctxVal && typeof ctxVal === 'object') {
        nextContexts[ctxKey] = redactMapping(ctxVal)
      }
    }
    next.contexts = nextContexts
  }

  const scrubbedTags: Record<string, string> = {}
  if (next.tags && typeof next.tags === 'object') {
    for (const [tagKey, tagVal] of Object.entries(next.tags)) {
      if (isSensitiveKey(tagKey)) {
        continue
      }
      if (typeof tagVal === 'string') {
        scrubbedTags[tagKey] = redactText(tagVal)
      } else if (tagVal !== null && tagVal !== undefined) {
        scrubbedTags[tagKey] = String(tagVal)
      }
    }
  }
  if (lastFailedRequestId && !scrubbedTags.request_id) {
    scrubbedTags.request_id = lastFailedRequestId
  }
  if (Object.keys(scrubbedTags).length > 0) {
    next.tags = scrubbedTags
  }

  return next
}

export interface FrontendMonitoringOptions {
  dsn?: string | null
  release?: string | null
  environment?: string | null
}

export function initFrontendMonitoring(options?: FrontendMonitoringOptions): Promise<boolean> {
  if (initialized) {
    return Promise.resolve(true)
  }
  if (pendingInitPromise !== null) {
    return pendingInitPromise
  }

  const envDsn = (import.meta.env.VITE_SENTRY_DSN as string | undefined) ?? ''
  const rawDsn = (options?.dsn ?? envDsn).trim()
  if (!rawDsn || rawDsn.includes('CHANGE_ME')) {
    return Promise.resolve(false)
  }

  const envRelease = (import.meta.env.VITE_APP_RELEASE as string | undefined) ?? ''
  const release = (options?.release ?? envRelease).trim() || undefined
  const environment = (options?.environment ?? import.meta.env.MODE).trim() || 'production'

  const task = import('@/lib/sentry-init')
    .then(({ init }) => {
      init({
        dsn: rawDsn,
        tunnel: MONITORING_TUNNEL_PATH,
        dataCollection: {
          userInfo: false,
          cookies: false,
          httpHeaders: false,
          httpBodies: [],
          urlQueryParams: false,
          stackFrameVariables: false,
        },
        tracesSampleRate: 0.1,
        release,
        environment,
        beforeSend(event) {
          return scrubSentryEvent(event)
        },
        beforeBreadcrumb(breadcrumb) {
          return scrubSentryBreadcrumb(breadcrumb)
        },
      })
      initialized = true
      return true
    })
    .finally(() => {
      pendingInitPromise = null
    })

  pendingInitPromise = task
  return task
}

export function _resetMonitoringForTest(): void {
  initialized = false
  pendingInitPromise = null
  lastFailedRequestId = null
}
