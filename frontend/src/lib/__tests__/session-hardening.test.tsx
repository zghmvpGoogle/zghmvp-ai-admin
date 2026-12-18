import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen } from '@testing-library/react'
import { z } from 'zod'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { operationContracts, type OperationContract } from '@/api/generated/response-schemas'
import { createAppRouter } from '@/app/router'
import { ApiError, ContractError, StaleSessionResponseError, UntrustedApiOriginError } from '@/lib/api-client'
import { BrowserCapability, BrowserCapabilityError } from '@/lib/browser-capabilities'
import { createAppQueryClient } from '@/lib/query-client'
import {
  createInMemoryLockProvider,
  type SessionBroadcastChannel,
  type SessionBroadcastMessage,
  type SessionLockHandle,
  type SessionLockProvider,
  type SessionLockRequestOptions,
} from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'
import { emptyPendingAnnouncementsResponse, PENDING_ANNOUNCEMENTS_PATH } from '@/test/announcement-gate-helpers'

const protectedResourceContract: OperationContract = {
  operationId: 'listHardeningResource',
  method: 'GET',
  pathTemplate: '/api/v1/platform/test-items',
  pattern: /^\/api\/v1\/platform\/test-items$/,
  statuses: {
    200: z.object({ items: z.array(z.string()) }),
  },
}

const testContracts: readonly OperationContract[] = [...operationContracts, protectedResourceContract]

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function tokenJsonResponse(
  accessToken: string,
  expiresIn = 900,
  overrides?: { session_type?: SessionType; session_version?: number; tenant_id?: string | null },
): Response {
  return jsonResponse(
    {
      access_token: accessToken,
      expires_in: expiresIn,
      session_type: overrides?.session_type ?? SessionType.platform,
      session_version: overrides?.session_version ?? 2,
      tenant_id: overrides?.tenant_id ?? null,
    },
    200,
  )
}

function makeSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    is_tenant_admin: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'admin',
      display_name: '平台管理员',
      email: 'admin@example.com',
    },
    menus: [{ key: 'platform_admins', title: '平台管理员', path: '/platform/admins' }],
    permissions: ['platform:admin:read', 'platform:admin:manage'],
    ...overrides,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/**
 * 可控异步广播总线：支持显式暂存广播消息并在锁交接后再投递，用于复现真实跨标签页调度乱序。
 */
class ControlledAsyncBroadcastBus {
  private readonly peers = new Map<symbol, (message: SessionBroadcastMessage) => void>()
  private readonly pendingDeliveries: Array<{ target: symbol; message: SessionBroadcastMessage }> = []
  readonly sentHistory: SessionBroadcastMessage[] = []
  holdMessages = false

  createChannel(): SessionBroadcastChannel {
    const id = Symbol('peer')
    const listeners = new Set<(message: SessionBroadcastMessage) => void>()

    this.peers.set(id, (message) => {
      for (const listener of listeners) {
        listener(message)
      }
    })

    return {
      postMessage: (message) => {
        this.sentHistory.push(message)
        for (const [peerId, deliver] of this.peers.entries()) {
          if (peerId === id) continue
          if (this.holdMessages) {
            this.pendingDeliveries.push({ target: peerId, message })
          } else {
            deliver(message)
          }
        }
      },
      subscribe: (listener) => {
        listeners.add(listener)
        return () => {
          listeners.delete(listener)
        }
      },
      close: () => {
        listeners.clear()
        this.peers.delete(id)
      },
    }
  }

  flush(): void {
    while (this.pendingDeliveries.length > 0) {
      const next = this.pendingDeliveries.shift()
      if (!next) break
      this.peers.get(next.target)?.(next.message)
    }
  }

  deliverDirectly(message: SessionBroadcastMessage): void {
    for (const deliver of this.peers.values()) {
      deliver(message)
    }
  }
}

function createObservableLockProvider(onAcquire?: (name: string, acquireCount: number) => void): SessionLockProvider {
  const base = createInMemoryLockProvider()
  let acquireCount = 0

  async function requestImpl<T>(
    name: string,
    optionsOrCallback: SessionLockRequestOptions | ((lock: SessionLockHandle | null) => Promise<T>),
    maybeCallback?: (lock: SessionLockHandle | null) => Promise<T>,
  ): Promise<T> {
    if (typeof optionsOrCallback === 'function') {
      return base.request(name, async (lock) => {
        if (lock !== null) {
          acquireCount += 1
          onAcquire?.(name, acquireCount)
        }
        return optionsOrCallback(lock)
      })
    }
    if (!maybeCallback) {
      throw new Error('缺少锁回调')
    }
    return base.request(name, optionsOrCallback, async (lock) => {
      if (lock !== null) {
        acquireCount += 1
        onAcquire?.(name, acquireCount)
      }
      return maybeCallback(lock)
    })
  }

  return { request: requestImpl }
}

describe('发现 #1：logoutSession 协调刷新与服务端撤销保障', () => {
  test('a) 退出首次返回 AUTH_TOKEN_EXPIRED → 单次刷新后重试退出 204，随后清空、广播并跳 /login', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    let refreshCalls = 0
    let logoutCalls = 0
    const seenLogoutTokens: Array<string | null> = []

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)
      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        seenLogoutTokens.push(headers.get('Authorization'))
        if (logoutCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
          )
        }
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(tokenJsonResponse('fresh-logout-token'))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('expired-token', 900)
    store.getState().setSession(makeSession())

    const manager = createSessionManager({
      tabId: 'logout-expired',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await manager.logoutSession()
      expect(refreshCalls).toBe(1)
      expect(logoutCalls).toBe(2)
      expect(seenLogoutTokens).toEqual(['Bearer expired-token', 'Bearer fresh-logout-token'])
      expect(store.getState().accessToken).toBeNull()
      expect(store.getState().session).toBeNull()
      expect(navigated).toEqual(['/login'])
      expect(bus.sentHistory.some((m) => m.type === 'session_logged_out')).toBe(true)
    } finally {
      manager.dispose()
    }
  })

  test('b) 退出返回 AUTH_SESSION_STALE → 刷新后重试退出 204', async () => {
    let refreshCalls = 0
    let logoutCalls = 0
    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        if (logoutCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_SESSION_STALE, message: '会话版本已变更', detail: null }, 401),
          )
        }
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(tokenJsonResponse('sv-synced-token'))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('stale-token', 900)

    const manager = createSessionManager({
      tabId: 'logout-stale',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await manager.logoutSession()
      expect(refreshCalls).toBe(1)
      expect(logoutCalls).toBe(2)
      expect(store.getState().accessToken).toBeNull()
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('c) 内存无令牌但有有效 Cookie → 先经单飞刷新取令牌再调退出 204', async () => {
    let refreshCalls = 0
    let logoutCalls = 0
    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(tokenJsonResponse('cookie-restored-token'))
      }
      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        expect(new Headers(init?.headers).get('Authorization')).toBe('Bearer cookie-restored-token')
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const manager = createSessionManager({
      tabId: 'logout-no-token',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await manager.logoutSession()
      expect(refreshCalls).toBe(1)
      expect(logoutCalls).toBe(1)
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('d) 并发 Cookie 轮换导致首次退出返回 AUTH_REQUIRED → 协调刷新后重试退出 204 完成服务端撤销', async () => {
    let refreshCalls = 0
    let logoutCalls = 0
    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        if (logoutCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '缺少或无效的刷新令牌', detail: null }, 401),
          )
        }
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(tokenJsonResponse('rotated-cookie-token'))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('old-token', 900)

    const manager = createSessionManager({
      tabId: 'logout-cookie-race',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await manager.logoutSession()
      expect(refreshCalls).toBe(1)
      expect(logoutCalls).toBe(2)
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('e) 退出前刷新返回 AUTH_SESSION_REVOKED → 视为已退出并清理跳转', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    let logoutCalls = 0
    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_SESSION_REVOKED, message: '会话已被强制撤销', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const manager = createSessionManager({
      tabId: 'logout-pre-revoked',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await manager.logoutSession()
      expect(logoutCalls).toBe(0)
      expect(store.getState().revokedReasonMessage).toBe('会话已被强制撤销')
      expect(navigated).toEqual(['/login'])
      expect(bus.sentHistory.some((m) => m.type === 'session_logged_out')).toBe(true)
    } finally {
      manager.dispose()
    }
  })

  test('f) 退出返回 500 或网络错误 → 抛错、不广播 session_logged_out、不跳 /login、不静默清空本地状态', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    let mode: '500' | 'network' = '500'
    const fetchMock: typeof fetch = () => {
      if (mode === '500') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '服务端内部错误', detail: null }, 500),
        )
      }
      return Promise.reject(new TypeError('Failed to fetch'))
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('still-active-token', 900)
    store.getState().setSession(makeSession())

    const manager = createSessionManager({
      tabId: 'logout-fail',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.logoutSession()).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.INTERNAL_ERROR,
      )
      expect(store.getState().accessToken).toBe('still-active-token')
      expect(store.getState().session).not.toBeNull()
      expect(navigated).toEqual([])
      expect(bus.sentHistory.filter((m) => m.type === 'session_logged_out')).toEqual([])

      mode = 'network'
      await expect(manager.logoutSession()).rejects.toBeInstanceOf(TypeError)
      expect(store.getState().accessToken).toBe('still-active-token')
      expect(navigated).toEqual([])
      expect(bus.sentHistory.filter((m) => m.type === 'session_logged_out')).toEqual([])
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #2：跨标签页异步投递乱序（先获锁再投递广播）与共享成功/失败结果', () => {
  test.each([
    { label: '成功刷新', outcome: 'success' as const },
    { label: '会话撤销（AUTH_SESSION_REVOKED）', outcome: 'revoked' as const },
    { label: '限流（429 RATE_LIMITED）', outcome: 'rate_limited' as const },
    { label: '响应契约不符', outcome: 'contract' as const },
    { label: '网络失败（TypeError）', outcome: 'network' as const },
  ])(
    '双标签页同时刷新（先获锁再投递广播）：$label 只发 1 次刷新、结果一致且后续可重试、Web Storage 零写入',
    async ({ outcome }) => {
      const bus = new ControlledAsyncBroadcastBus()
      bus.holdMessages = true

      const tabBAcquiredLock = deferred<undefined>()
      const sharedLock = createObservableLockProvider((_name, count) => {
        if (count === 2) {
          tabBAcquiredLock.resolve(undefined)
        }
      })

      let refreshCalls = 0
      const refreshGate = deferred<Response>()
      const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')

      const fetchMock: typeof fetch = async (input) => {
        const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
        if (url.pathname === '/api/v1/session/refresh') {
          refreshCalls += 1
          if (refreshCalls === 1) {
            return refreshGate.promise
          }
          return tokenJsonResponse('retried-independent-token')
        }
        throw new Error(`Unexpected: ${url.pathname}`)
      }

      const storeA = createSessionStore()
      const storeB = createSessionStore()
      const navA: string[] = []
      const navB: string[] = []
      if (outcome !== 'success') {
        storeA.getState().setAccessToken('expired-shared', 900)
        storeB.getState().setAccessToken('expired-shared', 900)
      }

      const tabA = createSessionManager({
        tabId: `async-a-${outcome}`,
        store: storeA,
        queryClient: createAppQueryClient(),
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: sharedLock,
        broadcastChannel: bus.createChannel(),
        navigate: (path) => navA.push(path),
        peerHandoverTimeoutMs: 2000,
      })

      const tabB = createSessionManager({
        tabId: `async-b-${outcome}`,
        store: storeB,
        queryClient: createAppQueryClient(),
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: sharedLock,
        broadcastChannel: bus.createChannel(),
        navigate: (path) => navB.push(path),
        peerHandoverTimeoutMs: 2000,
      })

      try {
        const failedToken = outcome === 'success' ? null : 'expired-shared'
        const pA = tabA.refreshAccessToken({ failedToken })
        const pB = tabB.refreshAccessToken({ failedToken })

        await vi.waitFor(() => {
          expect(refreshCalls).toBe(1)
        })

        if (outcome === 'success') {
          refreshGate.resolve(tokenJsonResponse('wave-shared-token'))
        } else if (outcome === 'revoked') {
          refreshGate.resolve(
            jsonResponse({ code: ErrorCode.AUTH_SESSION_REVOKED, message: '旧刷新令牌重放已撤销', detail: null }, 401),
          )
        } else if (outcome === 'rate_limited') {
          refreshGate.resolve(
            jsonResponse(
              { code: ErrorCode.RATE_LIMITED, message: '请求过于频繁', detail: { retry_after_seconds: 60 } },
              429,
            ),
          )
        } else if (outcome === 'contract') {
          refreshGate.resolve(jsonResponse({ unexpected: true }))
        } else {
          refreshGate.reject(new TypeError('Failed to fetch'))
        }

        // 刻意等到标签页 B 先拿到 Web Lock，此时广播消息仍被暂存未送达！
        await tabBAcquiredLock.promise
        expect(refreshCalls).toBe(1)

        // 现在才投递延迟广播消息
        bus.flush()

        if (outcome === 'success') {
          const [rA, rB] = await Promise.all([pA, pB])
          expect(rA.access_token).toBe('wave-shared-token')
          expect(rB.access_token).toBe('wave-shared-token')
          expect(storeA.getState().accessToken).toBe('wave-shared-token')
          expect(storeB.getState().accessToken).toBe('wave-shared-token')
        } else if (outcome === 'revoked') {
          await expect(pA).rejects.toSatisfy(
            (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_REVOKED,
          )
          await expect(pB).rejects.toSatisfy(
            (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_REVOKED,
          )
          expect(navA).toEqual(['/login'])
          expect(navB).toEqual(['/login'])
        } else if (outcome === 'rate_limited') {
          await expect(pA).rejects.toSatisfy(
            (err: unknown) => err instanceof ApiError && err.code === ErrorCode.RATE_LIMITED && err.status === 429,
          )
          await expect(pB).rejects.toSatisfy(
            (err: unknown) => err instanceof ApiError && err.code === ErrorCode.RATE_LIMITED && err.status === 429,
          )
        } else if (outcome === 'contract') {
          const original: unknown = await pA.catch((error: unknown) => error)
          const peer: unknown = await pB.catch((error: unknown) => error)
          expect(original).toBeInstanceOf(ContractError)
          expect(peer).toBeInstanceOf(ContractError)
          if (!(original instanceof ContractError)) throw new Error('刷新错误类型不符')
          expect(peer).toMatchObject({ status: 200, rawBody: original.rawBody, message: original.message })
          expect(original.rawBody).toContain('unexpected')
        } else {
          await expect(pA).rejects.toBeInstanceOf(TypeError)
          await expect(pB).rejects.toBeInstanceOf(TypeError)
        }

        // 同一波仅刷新一次。可重试错误不会踢回登录页，后续独立调用单独计数。
        expect(refreshCalls).toBe(1)
        if (outcome === 'rate_limited' || outcome === 'network' || outcome === 'contract') {
          expect(navA).toEqual([])
          expect(navB).toEqual([])
          bus.holdMessages = false
          const retried = await tabB.refreshAccessToken({ failedToken: 'expired-shared' })
          expect(retried.access_token).toBe('retried-independent-token')
          expect(refreshCalls).toBe(2)
        }
        expect(storageSetSpy).not.toHaveBeenCalled()
      } finally {
        storageSetSpy.mockRestore()
        tabA.dispose()
        tabB.dispose()
      }
    },
  )

  test('双标签页业务请求同时遇到 AUTH_TOKEN_EXPIRED 且先获锁再投递广播：仅发 1 次刷新，双方均成功重试业务请求', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    bus.holdMessages = true

    const tabBAcquiredLock = deferred<undefined>()
    const sharedLock = createObservableLockProvider((_name, count) => {
      if (count === 2) {
        tabBAcquiredLock.resolve(undefined)
      }
    })

    let refreshCalls = 0
    const refreshGate = deferred<Response>()
    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      if (url.pathname === '/api/v1/platform/test-items') {
        if (auth === 'Bearer expired-biz-token') {
          return jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401)
        }
        if (auth === 'Bearer renewed-biz-token') {
          return jsonResponse({ items: [url.searchParams.get('tab') ?? 'ok'] }, 200)
        }
      }
      throw new Error(`Unexpected: ${url.pathname} (${String(auth)})`)
    }

    const storeA = createSessionStore()
    const storeB = createSessionStore()
    storeA.getState().setAccessToken('expired-biz-token', 900)
    storeB.getState().setAccessToken('expired-biz-token', 900)

    const tabA = createSessionManager({
      tabId: 'biz-async-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })
    const tabB = createSessionManager({
      tabId: 'biz-async-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    try {
      const reqA = tabA.apiFetch<{ data: { items: string[] } }>('/api/v1/platform/test-items?tab=A')
      const reqB = tabB.apiFetch<{ data: { items: string[] } }>('/api/v1/platform/test-items?tab=B')

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })
      refreshGate.resolve(tokenJsonResponse('renewed-biz-token'))

      await tabBAcquiredLock.promise
      expect(refreshCalls).toBe(1)
      bus.flush()

      const [resA, resB] = await Promise.all([reqA, reqB])
      expect(refreshCalls).toBe(1)
      expect(resA.data.items).toEqual(['A'])
      expect(resB.data.items).toEqual(['B'])
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })
})

describe('发现 #3：全链路逻辑代次（sessionEpoch）隔离', () => {
  test('挂起旧刷新后切换新会话：旧刷新返回成功/撤销/网络失败均不污染新会话，新代次刷新不加入旧单飞', async () => {
    for (const outcome of ['success', 'revoked', 'network'] as const) {
      const oldRefreshGate = deferred<Response>()
      const bus = new ControlledAsyncBroadcastBus()
      let refreshCount = 0
      const newSession = makeSession({ session_version: 9 })

      const fetchMock: typeof fetch = async (input) => {
        const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
        if (url.pathname === '/api/v1/session/refresh') {
          refreshCount += 1
          if (refreshCount === 1) {
            return oldRefreshGate.promise
          }
          return tokenJsonResponse('epoch2-fresh-token', 900, { session_version: 9 })
        }
        if (url.pathname === '/api/v1/session/me') {
          return jsonResponse(newSession, 200)
        }
        throw new Error(`Unexpected: ${url.pathname}`)
      }

      const navigated: string[] = []
      const store = createSessionStore()
      const queryClient = createAppQueryClient()
      store.getState().setAccessToken('epoch0-token', 900)

      const manager = createSessionManager({
        tabId: `epoch-refresh-${outcome}`,
        store,
        queryClient,
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: createInMemoryLockProvider(),
        broadcastChannel: bus.createChannel(),
        navigate: (path) => navigated.push(path),
      })

      try {
        const oldRefreshPromise = manager.refreshAccessToken({ failedToken: 'epoch0-token' })
        await vi.waitFor(() => {
          expect(refreshCount).toBe(1)
        })

        // 切换到新会话（epoch 0 -> 1）
        await manager.switchSession({ accessToken: 'epoch1-new-token', expiresIn: 900 })
        queryClient.setQueryData(['new-epoch-data'], { fresh: true })

        // 新代次发起的刷新绝不能复用旧代次的单飞 Promise
        const newRefreshPromise = manager.refreshAccessToken({ failedToken: 'epoch1-new-token' })

        // 放行旧刷新
        if (outcome === 'success') {
          oldRefreshGate.resolve(tokenJsonResponse('stale-old-refresh-token'))
        } else if (outcome === 'revoked') {
          oldRefreshGate.resolve(
            jsonResponse({ code: ErrorCode.AUTH_SESSION_REVOKED, message: '旧会话已撤销', detail: null }, 401),
          )
        } else {
          oldRefreshGate.reject(new TypeError('old network fail'))
        }

        await expect(oldRefreshPromise).rejects.toBeInstanceOf(StaleSessionResponseError)
        const newRefreshed = await newRefreshPromise
        expect(newRefreshed.access_token).toBe('epoch2-fresh-token')
        expect(store.getState().accessToken).toBe('epoch2-fresh-token')
        expect(store.getState().session).toEqual(newSession)
        expect(queryClient.getQueryData(['new-epoch-data'])).toEqual({ fresh: true })
        expect(navigated).toEqual([])
        expect(bus.sentHistory.filter((m) => m.type === 'session_logged_out')).toEqual([])
      } finally {
        manager.dispose()
      }
    }
  })

  test('慢 logout 挂起期间切换到新会话：慢 logout 返回后绝不清空或踢出新会话', async () => {
    const slowLogoutGate = deferred<Response>()
    const bus = new ControlledAsyncBroadcastBus()
    const newSession = makeSession({ session_version: 5 })

    const fetchMock: typeof fetch = async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/logout') {
        return slowLogoutGate.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        return jsonResponse(newSession, 200)
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('old-logout-token', 900)

    const manager = createSessionManager({
      tabId: 'slow-logout-epoch',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      const slowLogoutPromise = manager.logoutSession()
      await Promise.resolve()

      await manager.switchSession({ accessToken: 'brand-new-session-token', expiresIn: 900 })
      slowLogoutGate.resolve(new Response(null, { status: 204 }))

      await expect(slowLogoutPromise).rejects.toBeInstanceOf(StaleSessionResponseError)
      expect(store.getState().accessToken).toBe('brand-new-session-token')
      expect(store.getState().session).toEqual(newSession)
      expect(navigated).toEqual([])
      expect(bus.sentHistory.filter((m) => m.type === 'session_logged_out')).toEqual([])
    } finally {
      manager.dispose()
    }
  })

  test('乱序延后投递的旧代次广播（refresh_result / session_logged_out / session_switched）全部被忽略', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const newSession = makeSession({ session_version: 10 })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(newSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const manager = createSessionManager({
      tabId: 'current-tab',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      // 连续推进到 epoch = 2
      await manager.switchSession({ accessToken: 'token-epoch-1', expiresIn: 900 })
      await manager.switchSession({ accessToken: 'token-epoch-2', expiresIn: 900 })
      expect(store.getState().sessionVersion).toBe(2)

      // 投递旧代次（epoch 1）的各类广播
      bus.deliverDirectly({
        type: 'refresh_result',
        senderId: 'other-tab',
        sentAt: Date.now(),
        originEpoch: 1,
        previousToken: null,
        outcome: {
          ok: true,
          accessToken: 'poison-old-token',
          expiresIn: 900,
          sessionType: SessionType.platform,
          sessionVersion: 1,
          tenantId: null,
        },
      })
      bus.deliverDirectly({
        type: 'refresh_result',
        senderId: 'other-tab',
        sentAt: Date.now(),
        originEpoch: 1,
        previousToken: null,
        outcome: {
          ok: false,
          failure: {
            kind: 'api_error',
            status: 401,
            code: ErrorCode.AUTH_SESSION_REVOKED,
            message: '旧代次撤销',
            detail: null,
          },
        },
      })
      bus.deliverDirectly({
        type: 'session_logged_out',
        senderId: 'other-tab',
        sentAt: Date.now(),
        sessionEpoch: 1,
        reasonMessage: '旧代次退出',
      })
      bus.deliverDirectly({
        type: 'session_switched',
        senderId: 'other-tab',
        sentAt: Date.now(),
        sessionEpoch: 1,
        accessToken: 'old-switch-token',
        expiresIn: 900,
      })

      await Promise.resolve()
      expect(store.getState().sessionVersion).toBe(2)
      expect(store.getState().accessToken).toBe('token-epoch-2')
      expect(store.getState().session).toEqual(newSession)
      expect(store.getState().revokedReasonMessage).toBeNull()
      expect(navigated).toEqual([])
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #4：switchSession 同步隔离、即刻广播与 /me 失败可见可重试', () => {
  test('cancelQueries 暂停期间发起请求绝不携带旧令牌以新代次发出', async () => {
    const cancelGate = deferred<undefined>()
    let seenAuthDuringCancel: string | null = null
    const newSession = makeSession({ session_version: 3 })

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url.pathname === '/api/v1/platform/test-items') {
        seenAuthDuringCancel = auth
        return Promise.resolve(jsonResponse({ items: ['ok'] }, 200))
      }
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(newSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    vi.spyOn(queryClient, 'cancelQueries').mockImplementation(() => cancelGate.promise)

    store.getState().setAccessToken('old-secret-token', 900)
    store.getState().setSession(makeSession({ session_version: 1 }))

    const manager = createSessionManager({
      tabId: 'atomic-switch',
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })

    try {
      const switching = manager.switchSession({ accessToken: 'new-isolated-token', expiresIn: 900 })
      // 此时 cancelQueries 仍挂起，但新代次与新令牌必须已经原子生效、旧 session 已清空
      expect(store.getState().accessToken).toBe('new-isolated-token')
      expect(store.getState().session).toBeNull()

      await manager.apiFetch('/api/v1/platform/test-items')
      expect(seenAuthDuringCancel).toBe('Bearer new-isolated-token')

      cancelGate.resolve(undefined)
      await switching
    } finally {
      manager.dispose()
    }
  })

  test('本页 /me 延迟或 500：对端仍即刻隔离旧缓存与旧会话，两页均保持 initialized=false 且网络恢复后重试成功', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    let failMe = true
    const newSession = makeSession({ session_version: 4 })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/me') {
        if (failMe) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '服务暂不可用', detail: null }, 500),
          )
        }
        return Promise.resolve(jsonResponse(newSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const storeA = createSessionStore()
    const storeB = createSessionStore()
    const qcB = createAppQueryClient()
    storeA.getState().setAccessToken('old-token', 900)
    storeA.getState().setSession(makeSession({ session_version: 1 }))
    storeB.getState().setAccessToken('old-token', 900)
    storeB.getState().setSession(makeSession({ session_version: 1 }))
    storeB.getState().setInitialized(true)
    qcB.setQueryData(['tabB-old-data'], { stale: true })

    const tabA = createSessionManager({
      tabId: 'switch-fail-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
    })

    const tabB = createSessionManager({
      tabId: 'switch-fail-b',
      store: storeB,
      queryClient: qcB,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
    })

    try {
      await expect(tabA.switchSession({ accessToken: 'new-token-sv4', expiresIn: 900 })).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.INTERNAL_ERROR,
      )

      await vi.waitFor(() => {
        expect(qcB.getQueryData(['tabB-old-data'])).toBeUndefined()
      })

      expect(storeA.getState().initialized).toBe(false)
      expect(storeA.getState().lastSyncError).not.toBeNull()
      expect(storeB.getState().accessToken).toBe('new-token-sv4')
      expect(storeB.getState().session).toBeNull()
      expect(storeB.getState().initialized).toBe(false)
      expect(storeB.getState().lastSyncError).not.toBeNull()

      // 网络恢复后两页均可重新初始化并拉取成功
      failMe = false
      const [recoveredA, recoveredB] = await Promise.all([tabA.initializeSession(), tabB.initializeSession()])
      expect(recoveredA).toEqual(newSession)
      expect(recoveredB).toEqual(newSession)
      expect(storeA.getState().initialized).toBe(true)
      expect(storeB.getState().initialized).toBe(true)
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('并发交错切换与登出：最终仅提交最新代次（登出胜出，迟到切换 /me 被丢弃）', async () => {
    const meGate = deferred<Response>()
    const fetchMock: typeof fetch = async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/me') {
        return meGate.promise
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const manager = createSessionManager({
      tabId: 'interleave-switch-logout',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      const switchPromise = manager.switchSession({ accessToken: 'interleaved-token', expiresIn: 900 })
      await Promise.resolve()

      // 切换拉取 /me 尚未完成时发生登出（推进至更高代次）
      await manager.clearAndResetSession({ revokedReasonMessage: null, redirectToLogin: true, broadcast: true })
      const epochAfterLogout = store.getState().sessionVersion

      // 迟到 /me 返回
      meGate.resolve(jsonResponse(makeSession(), 200))
      await expect(switchPromise).rejects.toBeInstanceOf(StaleSessionResponseError)

      expect(store.getState().sessionVersion).toBe(epochAfterLogout)
      expect(store.getState().accessToken).toBeNull()
      expect(store.getState().session).toBeNull()
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #5：根路由统一单飞初始化与瞬时故障 Fail-Fast', () => {
  test('冷开 / 与 /login：有 Cookie 时恢复会话并按守卫落点；无 Cookie 时正常匿名（/ 重定向 /login，/login 停留）；500/网络异常保持 initialized=false 且可重试', async () => {
    const platformSession = makeSession()
    let mode: 'authenticated' | 'anonymous' | '500' = 'authenticated'
    let refreshCalls = 0

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        if (mode === 'authenticated') {
          return Promise.resolve(tokenJsonResponse('root-restored-token'))
        }
        if (mode === 'anonymous') {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '请先登录', detail: null }, 401),
          )
        }
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '数据库故障', detail: null }, 500),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(platformSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    // 1) 有 Cookie 冷开 /（已是 platform 会话 → 恢复会话并重定向 /platform/admins）
    const managerAuth = createSessionManager({
      tabId: 'root-auth',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })
    const routerAuth = createAppRouter({
      queryClient: managerAuth.queryClient,
      sessionManager: managerAuth,
      history: createMemoryHistory({ initialEntries: ['/'] }),
    })

    try {
      render(<RouterProvider router={routerAuth} />)
      expect(await screen.findByText('数据分析后台')).toBeInTheDocument()
      expect(managerAuth.store.getState().initialized).toBe(true)
      expect(managerAuth.store.getState().session).toEqual(platformSession)
      expect(routerAuth.state.location.pathname).toBe('/platform/admins')
    } finally {
      managerAuth.dispose()
    }

    // 2) 无 Cookie 冷开 / 与 /login（/ 重定向 /login，/login 正常匿名停留）
    mode = 'anonymous'
    const managerAnon = createSessionManager({
      tabId: 'root-anon',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })
    const routerAnon = createAppRouter({
      queryClient: managerAnon.queryClient,
      sessionManager: managerAnon,
      history: createMemoryHistory({ initialEntries: ['/'] }),
    })

    try {
      await routerAnon.load()
      expect(managerAnon.store.getState().initialized).toBe(true)
      expect(managerAnon.store.getState().session).toBeNull()
      expect(routerAnon.state.location.pathname).toBe('/login')
    } finally {
      managerAnon.dispose()
    }

    const managerAnonLogin = createSessionManager({
      tabId: 'root-anon-login',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })
    const routerAnonLogin = createAppRouter({
      queryClient: managerAnonLogin.queryClient,
      sessionManager: managerAnonLogin,
      history: createMemoryHistory({ initialEntries: ['/login'] }),
    })

    try {
      await routerAnonLogin.load()
      expect(managerAnonLogin.store.getState().initialized).toBe(true)
      expect(managerAnonLogin.store.getState().session).toBeNull()
      expect(routerAnonLogin.state.location.pathname).toBe('/login')
    } finally {
      managerAnonLogin.dispose()
    }

    // 3) 首次 500 失败不缓存为匿名态，恢复后重试成功
    mode = '500'
    const managerRetry = createSessionManager({
      tabId: 'root-retry',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })

    try {
      await expect(managerRetry.initializeSession()).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.INTERNAL_ERROR,
      )
      expect(managerRetry.store.getState().initialized).toBe(false)

      mode = 'authenticated'
      const recovered = await managerRetry.initializeSession()
      expect(recovered).toEqual(platformSession)
      expect(managerRetry.store.getState().initialized).toBe(true)
    } finally {
      managerRetry.dispose()
    }

    // 4) 冷开 /platform：根路由与 _platform 守卫并发全程只发 1 次 refresh
    refreshCalls = 0
    mode = 'authenticated'
    const managerPlatform = createSessionManager({
      tabId: 'root-platform-single-flight',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })
    const routerPlatform = createAppRouter({
      queryClient: managerPlatform.queryClient,
      sessionManager: managerPlatform,
      history: createMemoryHistory({ initialEntries: ['/platform'] }),
    })

    try {
      await routerPlatform.load()
      expect(refreshCalls).toBe(1)
      expect(routerPlatform.state.location.pathname).toBe('/platform/admins')
    } finally {
      managerPlatform.dispose()
    }
  })
})

describe('发现 #6：缺失浏览器能力禁止静默降级（零刷新请求）', () => {
  test('缺失 navigator.locks / BroadcastChannel / crypto.randomUUID 时直接抛出 BrowserCapabilityError 且发出 0 次 refresh', async () => {
    let refreshCalls = 0
    const fetchMock: typeof fetch = () => {
      refreshCalls += 1
      return Promise.resolve(tokenJsonResponse('should-never-happen'))
    }

    const originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks')
    const originalBC = Object.getOwnPropertyDescriptor(globalThis, 'BroadcastChannel')
    const originalCrypto = Object.getOwnPropertyDescriptor(globalThis, 'crypto')

    const restoreGlobals = () => {
      if (originalLocks) {
        Object.defineProperty(navigator, 'locks', originalLocks)
      } else {
        Reflect.deleteProperty(navigator, 'locks')
      }
      if (originalBC) {
        Object.defineProperty(globalThis, 'BroadcastChannel', originalBC)
      } else {
        Reflect.deleteProperty(globalThis, 'BroadcastChannel')
      }
      if (originalCrypto) {
        Object.defineProperty(globalThis, 'crypto', originalCrypto)
      }
    }

    try {
      // 1) 缺 Web Locks
      Object.defineProperty(navigator, 'locks', { value: undefined, configurable: true })
      Object.defineProperty(globalThis, 'BroadcastChannel', { value: vi.fn(), configurable: true })
      Object.defineProperty(globalThis, 'crypto', { value: { randomUUID: () => 'uuid-1' }, configurable: true })

      const m1 = createSessionManager({
        store: createSessionStore(),
        queryClient: createAppQueryClient(),
        fetchImpl: fetchMock,
      })
      await expect(m1.initializeSession()).rejects.toSatisfy(
        (err: unknown) => err instanceof BrowserCapabilityError && err.missing.includes(BrowserCapability.webLocks),
      )
      await expect(m1.refreshAccessToken()).rejects.toBeInstanceOf(BrowserCapabilityError)
      m1.dispose()

      // 2) 缺 BroadcastChannel
      Object.defineProperty(navigator, 'locks', { value: { request: vi.fn() }, configurable: true })
      Object.defineProperty(globalThis, 'BroadcastChannel', { value: undefined, configurable: true })

      const m2 = createSessionManager({
        store: createSessionStore(),
        queryClient: createAppQueryClient(),
        fetchImpl: fetchMock,
      })
      await expect(m2.initializeSession()).rejects.toSatisfy(
        (err: unknown) =>
          err instanceof BrowserCapabilityError && err.missing.includes(BrowserCapability.broadcastChannel),
      )
      m2.dispose()

      // 3) 缺 crypto.randomUUID
      Object.defineProperty(globalThis, 'BroadcastChannel', { value: vi.fn(), configurable: true })
      Object.defineProperty(globalThis, 'crypto', { value: {}, configurable: true })

      const m3 = createSessionManager({
        store: createSessionStore(),
        queryClient: createAppQueryClient(),
        fetchImpl: fetchMock,
      })
      await expect(m3.refreshAccessToken()).rejects.toSatisfy(
        (err: unknown) => err instanceof BrowserCapabilityError && err.missing.includes(BrowserCapability.crypto),
      )
      m3.dispose()

      expect(refreshCalls).toBe(0)
    } finally {
      restoreGlobals()
    }
  })
})

describe('发现 #7：AUTH_TOKEN_EXPIRED 刷新遇到瞬时故障不得误踢回登录页', () => {
  test.each([
    { label: '429 RATE_LIMITED', kind: 'rate_limited' as const },
    { label: '500 INTERNAL_ERROR', kind: '500' as const },
    { label: '网络异常 TypeError', kind: 'network' as const },
    { label: '契约异常 ContractError', kind: 'contract' as const },
  ])('刷新遇到 $label：原样抛错，保持 store、Query 缓存与当前路由不变且不广播登出', async ({ kind }) => {
    const bus = new ControlledAsyncBroadcastBus()
    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/test-items') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        if (kind === 'rate_limited') {
          return Promise.resolve(
            jsonResponse(
              { code: ErrorCode.RATE_LIMITED, message: '刷新过于频繁', detail: { retry_after_seconds: 30 } },
              429,
            ),
          )
        }
        if (kind === '500') {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '服务暂不可用', detail: null }, 500),
          )
        }
        if (kind === 'network') {
          return Promise.reject(new TypeError('Failed to fetch'))
        }
        return Promise.resolve(new Response('not-json', { status: 200 }))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    const existingSession = makeSession()
    store.getState().setAccessToken('expired-token', 900)
    store.getState().setSession(existingSession)
    queryClient.setQueryData(['keep-me'], { intact: true })

    const manager = createSessionManager({
      tabId: `transient-${kind}`,
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      const call = manager.apiFetch('/api/v1/platform/test-items')
      if (kind === 'rate_limited') {
        await expect(call).rejects.toSatisfy(
          (err: unknown) => err instanceof ApiError && err.code === ErrorCode.RATE_LIMITED,
        )
      } else if (kind === '500') {
        await expect(call).rejects.toSatisfy(
          (err: unknown) => err instanceof ApiError && err.code === ErrorCode.INTERNAL_ERROR,
        )
      } else if (kind === 'network') {
        await expect(call).rejects.toBeInstanceOf(TypeError)
      } else {
        await expect(call).rejects.toBeInstanceOf(ContractError)
      }

      expect(store.getState().accessToken).toBe('expired-token')
      expect(store.getState().session).toEqual(existingSession)
      expect(queryClient.getQueryData(['keep-me'])).toEqual({ intact: true })
      expect(navigated).toEqual([])
      expect(bus.sentHistory.filter((m) => m.type === 'session_logged_out')).toEqual([])
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #8：AUTH_SESSION_STALE 嵌套触发防死锁并按最新会话落点', () => {
  test('业务请求 STALE → 刷新 → /me 再次 STALE → 二次刷新 → /me 返回最新 platform 会话，有限结算不死锁', async () => {
    let refreshCalls = 0
    let meCalls = 0
    const latestPlatformSession = makeSession({ session_type: SessionType.platform, session_version: 8 })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/test-items') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_SESSION_STALE, message: '会话版本已更新', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(tokenJsonResponse(`refreshed-sv-${String(refreshCalls)}`))
      }
      if (url.pathname === '/api/v1/session/me') {
        meCalls += 1
        if (meCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_SESSION_STALE, message: '期间再次发生切换', detail: null }, 401),
          )
        }
        return Promise.resolve(jsonResponse(latestPlatformSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('old-sv1', 900)

    const manager = createSessionManager({
      tabId: 'nested-stale',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
      getCurrentPathname: () => '/',
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_STALE,
      )
      expect(refreshCalls).toBe(2)
      expect(meCalls).toBe(2)
      expect(store.getState().accessToken).toBe('refreshed-sv-2')
      expect(store.getState().session).toEqual(latestPlatformSession)
      expect(navigated).toEqual(['/platform/admins'])

      // 确认后续 STALE 恢复仍可正常运行（inFlightStaleRecovery 已释放）
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_STALE,
      )
      expect(refreshCalls).toBe(3)
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #9：生产根装配可见 PERMISSION_DENIED 提示与 /me 失败可观察', () => {
  test('默认生产根装配下触发 PERMISSION_DENIED 渲染可见中文提示并重拉 /me；/me 网络失败时保留原错误且暴露同步失败', async () => {
    let meCalls = 0
    let failMeOnSync = false
    const initialSession = makeSession({ permissions: ['platform:admin:read', 'platform:admin:manage'] })
    const calibratedSession = makeSession({ permissions: ['platform:admin:read'] })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        return Promise.resolve(tokenJsonResponse('prod-wired-token'))
      }
      if (url.pathname === '/api/v1/session/me') {
        meCalls += 1
        if (meCalls === 1) {
          return Promise.resolve(jsonResponse(initialSession, 200))
        }
        if (failMeOnSync) {
          return Promise.reject(new TypeError('network down during me sync'))
        }
        return Promise.resolve(jsonResponse(calibratedSession, 200))
      }
      if (url.pathname === '/api/v1/platform/test-items') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.PERMISSION_DENIED, message: '您没有操作该功能的权限', detail: null }, 403),
        )
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    // 刻意不传入任何自定义 notify，直接验证生产默认装配的可见提示条！
    const manager = createSessionManager({
      tabId: 'prod-notifier',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })

    const router = createAppRouter({
      queryClient: manager.queryClient,
      sessionManager: manager,
      history: createMemoryHistory({ initialEntries: ['/platform'] }),
    })

    try {
      render(<RouterProvider router={router} />)
      expect(await screen.findByRole('navigation', { name: '平台管理导航' })).toBeInTheDocument()
      expect(meCalls).toBe(1)

      await act(async () => {
        await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
          (err: unknown) => err instanceof ApiError && err.code === ErrorCode.PERMISSION_DENIED,
        )
      })

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('您没有操作该功能的权限')
      expect(meCalls).toBe(2)
      expect(manager.store.getState().session?.permissions).toEqual(['platform:admin:read'])
      expect(manager.store.getState().lastSyncError).toBeNull()

      // 再次触发 PERMISSION_DENIED，但此时 /me 返回网络错误：原 PERMISSION_DENIED 保留且同步失败可观察
      failMeOnSync = true
      await act(async () => {
        await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
          (err: unknown) => err instanceof ApiError && err.code === ErrorCode.PERMISSION_DENIED,
        )
      })
      expect(manager.store.getState().lastSyncError).toContain('network down during me sync')
      expect(manager.store.getState().initialized).toBe(false)
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 #10：apiFetch 仅允许同源可信接口地址，拒绝跨源与协议相对 URL', () => {
  test('跨源绝对 URL 与协议相对 URL 直接抛 UntrustedApiOriginError 且 fetch 调用 0 次，同源地址正常放行', async () => {
    let fetchCalls = 0
    const fetchMock: typeof fetch = () => {
      fetchCalls += 1
      return Promise.resolve(jsonResponse(makeSession(), 200))
    }

    const store = createSessionStore()
    store.getState().setAccessToken('secret-bearer-token', 900)

    const manager = createSessionManager({
      tabId: 'origin-guard',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })

    try {
      await expect(manager.apiFetch('https://evil.example/api/v1/session/me')).rejects.toBeInstanceOf(
        UntrustedApiOriginError,
      )
      await expect(manager.apiFetch('//evil.example/api/v1/session/me')).rejects.toBeInstanceOf(UntrustedApiOriginError)
      await expect(manager.apiFetch(`//${window.location.host}/api/v1/session/me`)).rejects.toBeInstanceOf(
        UntrustedApiOriginError,
      )
      expect(fetchCalls).toBe(0)

      // 正常相对路径与同源绝对 URL 照常放行
      const r1 = await manager.apiFetch<{ status: number }>('/api/v1/session/me')
      expect(r1.status).toBe(200)
      const r2 = await manager.apiFetch<{ status: number }>(`${window.location.origin}/api/v1/session/me`)
      expect(r2.status).toBe(200)
      expect(fetchCalls).toBe(2)
    } finally {
      manager.dispose()
    }
  })
})

describe('发现 H1：不同本地代次的跨标签页同步与刷新交接', () => {
  test('a) 标签页 A 切换两次（代次 2）后再开标签页 B，B 冷启动并退出（204）→ A 清空令牌与缓存并跳 /login', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    const platformSession = makeSession({ session_type: SessionType.platform, session_version: 3 })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        return Promise.resolve(tokenJsonResponse('tab-b-boot-token', 900, { session_version: 3 }))
      }
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(platformSession, 200))
      }
      if (url.pathname === '/api/v1/session/logout') {
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navA: string[] = []
    const navB: string[] = []
    const storeA = createSessionStore()
    const qcA = createAppQueryClient()

    const tabA = createSessionManager({
      tabId: 'h1-logout-a',
      store: storeA,
      queryClient: qcA,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navA.push(path),
    })

    let tabB: ReturnType<typeof createSessionManager> | null = null
    try {
      await tabA.switchSession({ accessToken: 'a-token-1', expiresIn: 900 })
      await tabA.switchSession({ accessToken: 'a-token-2', expiresIn: 900 })
      expect(storeA.getState().sessionVersion).toBe(2)
      qcA.setQueryData(['tabA-cached-data'], { active: true })

      // A 处于本地代次 2 后，再创建全新标签页 B（本地代次 0）
      const storeB = createSessionStore()
      tabB = createSessionManager({
        tabId: 'h1-logout-b',
        store: storeB,
        queryClient: createAppQueryClient(),
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: sharedLock,
        broadcastChannel: bus.createChannel(),
        navigate: (path) => navB.push(path),
      })
      expect(storeB.getState().sessionVersion).toBe(0)

      await tabB.initializeSession()
      await tabB.logoutSession()

      await vi.waitFor(() => {
        expect(storeA.getState().accessToken).toBeNull()
      })
      expect(storeA.getState().session).toBeNull()
      expect(qcA.getQueryData(['tabA-cached-data'])).toBeUndefined()
      expect(navA).toEqual(['/login'])
      expect(navB).toEqual(['/login'])
      expect(storageSetSpy).not.toHaveBeenCalled()
    } finally {
      storageSetSpy.mockRestore()
      tabA.dispose()
      tabB?.dispose()
    }
  })

  test('b) 标签页 A 切换两次（代次 2）后再开标签页 B（代次 0），B 执行 switchSession → A 同步新令牌、/me 与目标路由', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    const initialSession = makeSession({ session_type: SessionType.pending_tenant, session_version: 2 })
    const enteredPlatformSession = makeSession({ session_type: SessionType.platform, session_version: 3 })

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url.pathname === '/api/v1/session/me') {
        if (auth === 'Bearer b-entered-platform-token') {
          return Promise.resolve(jsonResponse(enteredPlatformSession, 200))
        }
        return Promise.resolve(jsonResponse(initialSession, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const navA: string[] = []
    const navB: string[] = []
    const storeA = createSessionStore()
    const qcA = createAppQueryClient()

    const tabA = createSessionManager({
      tabId: 'h1-switch-a',
      store: storeA,
      queryClient: qcA,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navA.push(path),
    })

    let tabB: ReturnType<typeof createSessionManager> | null = null
    try {
      await tabA.switchSession({ accessToken: 'a-token-1', expiresIn: 900 })
      await tabA.switchSession({ accessToken: 'a-token-2', expiresIn: 900 })
      expect(storeA.getState().sessionVersion).toBe(2)
      qcA.setQueryData(['tabA-old-query'], { stale: true })

      const storeB = createSessionStore()
      tabB = createSessionManager({
        tabId: 'h1-switch-b',
        store: storeB,
        queryClient: createAppQueryClient(),
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: sharedLock,
        broadcastChannel: bus.createChannel(),
        navigate: (path) => navB.push(path),
      })
      expect(storeB.getState().sessionVersion).toBe(0)

      await tabB.switchSession({
        accessToken: 'b-entered-platform-token',
        expiresIn: 900,
        targetRoute: '/platform/admins',
      })

      await vi.waitFor(() => {
        expect(storeA.getState().session).toEqual(enteredPlatformSession)
      })
      expect(storeA.getState().accessToken).toBe('b-entered-platform-token')
      expect(qcA.getQueryData(['tabA-old-query'])).toBeUndefined()
      expect(navA).toEqual(['/platform/admins'])
      expect(navB).toEqual(['/platform/admins'])
      expect(storageSetSpy).not.toHaveBeenCalled()
    } finally {
      storageSetSpy.mockRestore()
      tabA.dispose()
      tabB?.dispose()
    }
  })

  test('c) A 切换一次（代次 1）后再开 B（代次 0），两页同时遇 AUTH_TOKEN_EXPIRED 且先获锁再投递广播 → 仅发 1 次刷新且无需等满超时', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    const peerHandoverTimeoutMs = 2000

    const tabBAcquiredLock = deferred<undefined>()
    let lockAcquires = 0
    const sharedLock = createObservableLockProvider(() => {
      lockAcquires += 1
      if (lockAcquires === 2) {
        tabBAcquiredLock.resolve(undefined)
      }
    })

    let refreshCalls = 0
    const refreshGate = deferred<Response>()
    const platformSession = makeSession({ session_type: SessionType.platform, session_version: 2 })

    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url.pathname === '/api/v1/session/me') {
        return jsonResponse(platformSession, 200)
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      if (url.pathname === '/api/v1/platform/test-items') {
        if (auth === 'Bearer shared-expired-v1') {
          return jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401)
        }
        if (auth === 'Bearer h1-renewed-v2') {
          return jsonResponse({ items: [url.searchParams.get('tab') ?? 'ok'] }, 200)
        }
      }
      throw new Error(`Unexpected: ${url.pathname} (${String(auth)})`)
    }

    const storeA = createSessionStore()
    const tabA = createSessionManager({
      tabId: 'h1-refresh-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      peerHandoverTimeoutMs,
    })

    let tabB: ReturnType<typeof createSessionManager> | null = null
    try {
      // A 先做一次会话切换（本地代次 = 1）
      await tabA.switchSession({ accessToken: 'shared-expired-v1', expiresIn: 900 })
      expect(storeA.getState().sessionVersion).toBe(1)

      // 刻意在创建 B 前就扣住广播（覆盖最坏情况：连初始时钟同步消息都尚未送达！）
      bus.holdMessages = true

      const storeB = createSessionStore()
      storeB.getState().setAccessToken('shared-expired-v1', 900)
      storeB.getState().setSession(platformSession)
      tabB = createSessionManager({
        tabId: 'h1-refresh-b',
        store: storeB,
        queryClient: createAppQueryClient(),
        contracts: testContracts,
        fetchImpl: fetchMock,
        lockProvider: sharedLock,
        broadcastChannel: bus.createChannel(),
        peerHandoverTimeoutMs,
      })
      expect(storeB.getState().sessionVersion).toBe(0)

      const startedAt = Date.now()
      const reqA = tabA.apiFetch<{ data: { items: string[] } }>('/api/v1/platform/test-items?tab=A')
      const reqB = tabB.apiFetch<{ data: { items: string[] } }>('/api/v1/platform/test-items?tab=B')

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })
      refreshGate.resolve(tokenJsonResponse('h1-renewed-v2'))

      // 刻意等到第二页已获得 Web Lock 之后再投递被扣住的广播
      await tabBAcquiredLock.promise
      expect(refreshCalls).toBe(1)
      bus.flush()

      const [resA, resB] = await Promise.all([reqA, reqB])
      const elapsedMs = Date.now() - startedAt

      expect(refreshCalls).toBe(1)
      expect(elapsedMs).toBeLessThan(peerHandoverTimeoutMs / 2)
      expect(resA.data.items).toEqual(['A'])
      expect(resB.data.items).toEqual(['B'])
      expect(storeA.getState().accessToken).toBe('h1-renewed-v2')
      expect(storeB.getState().accessToken).toBe('h1-renewed-v2')
      expect(storageSetSpy).not.toHaveBeenCalled()
    } finally {
      storageSetSpy.mockRestore()
      tabA.dispose()
      tabB?.dispose()
    }
  })
})

describe('B7：refreshSession 核对服务端工作区与版本变化，严禁拿新工作区令牌在旧代次重试旧请求', () => {
  const TENANT_A_ID = '00000000-0000-4000-8000-000000000101'
  const TENANT_B_ID = '00000000-0000-4000-8000-000000000202'

  function makeTenantSession(tenantId: string, code: string, name: string, version: number): CurrentSessionResponse {
    return makeSession({
      session_type: SessionType.tenant,
      session_version: version,
      tenant: { tenant_id: tenantId, code, name },
      employee: {
        employee_id: '00000000-0000-4000-8000-000000000901',
        employee_no: 'E001',
        display_name: '陈静',
        primary_department: {
          department_id: '00000000-0000-4000-8000-000000000801',
          name,
        },
      },
      menus: [],
      permissions: [],
    })
  }

  test('延迟 A→B 跨页切换广播时，旧 A 页请求遇 AUTH_TOKEN_EXPIRED 刷新返回 B/v+1：禁止拿 B 令牌重试旧 A 请求且清旧缓存', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const sessionA = makeTenantSession(TENANT_A_ID, 'alpha', '阿尔法租户', 2)
    const sessionB = makeTenantSession(TENANT_B_ID, 'beta', '贝塔租户', 3)

    const oldRequestAuthHeaders: (string | null)[] = []
    let refreshCalls = 0
    let meCallsWithBToken = 0

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(input instanceof Request ? input.headers : init?.headers)
      const authHeader = headers.get('Authorization')

      if (url.pathname === '/api/v1/platform/test-items') {
        oldRequestAuthHeaders.push(authHeader)
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(
          tokenJsonResponse('token-tenant-b-v3', 900, {
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_B_ID,
          }),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        if (authHeader === 'Bearer token-tenant-b-v3') {
          meCallsWithBToken += 1
          return Promise.resolve(jsonResponse(sessionB, 200))
        }
        return Promise.resolve(jsonResponse(sessionA, 200))
      }
      if (url.pathname === PENDING_ANNOUNCEMENTS_PATH) {
        return Promise.resolve(emptyPendingAnnouncementsResponse())
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const storeA = createSessionStore()
    const qcA = createAppQueryClient()
    storeA.getState().setAccessToken('token-tenant-a-v2', 900, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 2,
      tenantId: TENANT_A_ID,
    })
    storeA.getState().setSession(sessionA)
    storeA.getState().setInitialized(true)
    qcA.setQueryData(['tenant-a-list'], { items: ['alpha-only-secret'] })

    const tabA = createSessionManager({
      tabId: 'b7-tab-a',
      store: storeA,
      queryClient: qcA,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    const storeB = createSessionStore()
    const tabB = createSessionManager({
      tabId: 'b7-tab-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    try {
      // 暂存 Tab B 切到租户 B 的跨页广播，模拟网络/事件队列延迟
      bus.holdMessages = true
      await tabB.switchSession({ accessToken: 'token-tenant-b-v3', expiresIn: 900 })
      expect(storeB.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)

      // Tab A 仍处于租户 A，发出旧工作区请求并收到 AUTH_TOKEN_EXPIRED
      await expect(tabA.apiFetch('/api/v1/platform/test-items')).rejects.toBeInstanceOf(StaleSessionResponseError)

      // 关键断言：绝不用 B 的新令牌重试旧 A 请求！
      expect(refreshCalls).toBe(1)
      expect(oldRequestAuthHeaders).toEqual(['Bearer token-tenant-a-v2'])

      // Tab A 已同步切换到租户 B，且旧租户 A 缓存被彻底清空
      await vi.waitFor(() => {
        expect(storeA.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)
      })
      expect(storeA.getState().session?.session_version).toBe(3)
      expect(storeA.getState().accessToken).toBe('token-tenant-b-v3')
      expect(qcA.getQueryData(['tenant-a-list'])).toBeUndefined()
      expect(meCallsWithBToken).toBeGreaterThanOrEqual(2)

      // 延迟释放 Tab B 的广播，不得触发异常或状态倒退
      bus.flush()
      await Promise.resolve()
      expect(storeA.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('刷新从租户 A 降级为 pending_tenant 时，双标签均同步清缓存并跳 /，且全程只轮换一次刷新 Cookie', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const sessionA = makeTenantSession(TENANT_A_ID, 'alpha', '阿尔法租户', 2)
    const pendingSession = makeSession({
      session_type: SessionType.pending_tenant,
      session_version: 3,
      tenant: null,
      employee: null,
      menus: [],
      permissions: [],
    })

    let refreshCalls = 0
    const retriedOldHeaders: (string | null)[] = []
    const refreshGate = deferred<Response>()

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(input instanceof Request ? input.headers : init?.headers)
      const authHeader = headers.get('Authorization')

      if (url.pathname === '/api/v1/platform/test-items') {
        retriedOldHeaders.push(authHeader)
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        expect(authHeader).toBe('Bearer token-pending-v3')
        return Promise.resolve(jsonResponse(pendingSession, 200))
      }
      if (url.pathname === PENDING_ANNOUNCEMENTS_PATH) {
        return Promise.resolve(emptyPendingAnnouncementsResponse())
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const nav1: string[] = []
    const nav2: string[] = []
    const store1 = createSessionStore()
    const store2 = createSessionStore()
    const qc1 = createAppQueryClient()
    const qc2 = createAppQueryClient()

    for (const [st, qc] of [
      [store1, qc1],
      [store2, qc2],
    ] as const) {
      st.getState().setAccessToken('token-tenant-a-expired', 900, Date.now(), {
        sessionType: SessionType.tenant,
        sessionVersion: 2,
        tenantId: TENANT_A_ID,
      })
      st.getState().setSession(sessionA)
      st.getState().setInitialized(true)
      qc.setQueryData(['tenant-a-cache'], { secret: 'alpha' })
    }

    const tab1 = createSessionManager({
      tabId: 'b7-downgrade-1',
      store: store1,
      queryClient: qc1,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => nav1.push(path),
    })
    const tab2 = createSessionManager({
      tabId: 'b7-downgrade-2',
      store: store2,
      queryClient: qc2,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => nav2.push(path),
    })

    try {
      const req1 = tab1.apiFetch('/api/v1/platform/test-items?t=1')
      const req2 = tab2.apiFetch('/api/v1/platform/test-items?t=2')

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })
      refreshGate.resolve(
        tokenJsonResponse('token-pending-v3', 900, {
          session_type: SessionType.pending_tenant,
          session_version: 3,
          tenant_id: null,
        }),
      )

      await expect(req1).rejects.toBeInstanceOf(StaleSessionResponseError)
      await expect(req2).rejects.toBeInstanceOf(StaleSessionResponseError)

      // 只发过一次 /session/refresh（只轮换一次 Cookie），且两个标签页都未拿新令牌重试旧租户请求
      expect(refreshCalls).toBe(1)
      expect(retriedOldHeaders).toEqual(['Bearer token-tenant-a-expired', 'Bearer token-tenant-a-expired'])

      await vi.waitFor(() => {
        expect(store1.getState().session?.session_type).toBe(SessionType.pending_tenant)
        expect(store2.getState().session?.session_type).toBe(SessionType.pending_tenant)
      })
      expect(store1.getState().session?.session_version).toBe(3)
      expect(store2.getState().session?.session_version).toBe(3)
      expect(qc1.getQueryData(['tenant-a-cache'])).toBeUndefined()
      expect(qc2.getQueryData(['tenant-a-cache'])).toBeUndefined()
      expect(nav1).toContain('/select-tenant')
      expect(nav2).toContain('/select-tenant')
    } finally {
      tab1.dispose()
      tab2.dispose()
    }
  })

  test('R2-B7-1：延迟 A→B 广播下 logoutSession 触发单飞刷新且在途 /session/me 合流，返回 B/v+1 且 logout 报 500：旧 /me 不重试且绝不把 B 令牌留存在 A 状态/缓存中', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const sessionA = makeTenantSession(TENANT_A_ID, 'alpha', '阿尔法租户', 2)
    const sessionB = makeTenantSession(TENANT_B_ID, 'beta', '贝塔租户', 3)

    let refreshCalls = 0
    let logoutCalls = 0
    const refreshGate = deferred<Response>()
    const meCallAuthHeaders: (string | null)[] = []

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(input instanceof Request ? input.headers : init?.headers)
      const authHeader = headers.get('Authorization')

      if (url.pathname === '/api/v1/session/logout') {
        logoutCalls += 1
        if (logoutCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
          )
        }
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '登出服务端临时异常', detail: null }, 500),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        meCallAuthHeaders.push(authHeader)
        if (authHeader === 'Bearer token-a-v2') {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
          )
        }
        return Promise.resolve(jsonResponse(sessionB, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const storeA = createSessionStore()
    const qcA = createAppQueryClient()
    storeA.getState().setAccessToken('token-a-v2', 900, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 2,
      tenantId: TENANT_A_ID,
    })
    storeA.getState().setSession(sessionA)
    storeA.getState().setInitialized(true)
    qcA.setQueryData(['tenant-a-secret'], { tenant: 'alpha' })

    const tabA = createSessionManager({
      tabId: 'r2-b7-logout-tab-a',
      store: storeA,
      queryClient: qcA,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    const storeB = createSessionStore()
    const tabB = createSessionManager({
      tabId: 'r2-b7-logout-tab-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    let unsubscribePublishCheck: (() => void) | undefined
    try {
      // 1. 延迟 Tab B 切换到 B/v3 的跨页广播
      bus.holdMessages = true
      await tabB.switchSession({
        accessToken: 'token-b-v3',
        expiresIn: 900,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 3, tenantId: TENANT_B_ID },
      })

      // 2. 在 Tab A 同时发起 logoutSession 与旧 A 上下文下的 /session/me，二者合流到同一次单飞刷新
      const logoutPromise = tabA.logoutSession()
      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })
      const staleMePromise = tabA.apiFetch('/api/v1/session/me')
      await vi.waitFor(() => {
        expect(meCallAuthHeaders).toEqual(['Bearer token-b-v3', 'Bearer token-a-v2'])
      })

      // 3. 订阅 storeA：在 tokenTenantId 首次发布为 TENANT_B_ID 的同一同步回调内抓取旧租户缓存快照，随后放行单飞刷新返回 B/v3
      const observedAtPublish: unknown[] = []
      unsubscribePublishCheck = storeA.subscribe((state, prevState) => {
        if (state.tokenTenantId === TENANT_B_ID && prevState.tokenTenantId !== TENANT_B_ID) {
          observedAtPublish.push(qcA.getQueryData(['tenant-a-secret']))
        }
      })

      refreshGate.resolve(
        tokenJsonResponse('token-b-v3', 900, {
          session_type: SessionType.tenant,
          session_version: 3,
          tenant_id: TENANT_B_ID,
        }),
      )

      // 4. 旧 A 上下文发出的 /session/me 必须以 StaleSessionResponseError 拒绝，绝不拿 B 令牌在 A 代次透明重试
      await expect(staleMePromise).rejects.toBeInstanceOf(StaleSessionResponseError)
      // logout 重试收到 500 仍暴露 500 错误（不伪装成功）
      await expect(logoutPromise).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.status === 500,
      )
      expect(refreshCalls).toBe(1)
      expect(logoutCalls).toBe(2)

      // 5. 关键断言：发布新令牌那一刻旧缓存必须已同步清除，且终态停留在 B/v3
      await vi.waitFor(() => {
        expect(storeA.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)
      })
      expect(storeA.getState().session?.session_version).toBe(3)
      expect(storeA.getState().accessToken).toBe('token-b-v3')
      expect(observedAtPublish).toEqual([undefined])
      expect(qcA.getQueryData(['tenant-a-secret'])).toBeUndefined()
    } finally {
      unsubscribePublishCheck?.()
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('R2-B7-2：扣住较早的 A/v 刷新响应，期间接收 B/v+1 切换广播并由他页推进 syncClock，放行迟到 A/v 响应后绝不回退覆盖 B/v+1', async () => {
    const bus = new ControlledAsyncBroadcastBus()
    const sharedLock = createInMemoryLockProvider()
    const sessionA = makeTenantSession(TENANT_A_ID, 'alpha', '阿尔法租户', 2)
    const sessionB = makeTenantSession(TENANT_B_ID, 'beta', '贝塔租户', 3)

    const delayedRefreshGate = deferred<Response>()
    let refreshCalls = 0

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(input instanceof Request ? input.headers : init?.headers)
      const authHeader = headers.get('Authorization')

      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return delayedRefreshGate.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        if (authHeader === 'Bearer token-b-v3') {
          return Promise.resolve(jsonResponse(sessionB, 200))
        }
        return Promise.resolve(jsonResponse(sessionA, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const storeA = createSessionStore()
    storeA.getState().setAccessToken('token-a-v2-old', 900, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 2,
      tenantId: TENANT_A_ID,
    })
    storeA.getState().setSession(sessionA)
    storeA.getState().setInitialized(true)

    const tabA = createSessionManager({
      tabId: 'r2-b7-mono-tab-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    const storeB = createSessionStore()
    const tabB = createSessionManager({
      tabId: 'r2-b7-mono-tab-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    try {
      // 1. Tab A 发起较早的刷新（将迟到返回 A/v2）
      const delayedRefreshPromise = tabA.refreshAccessToken({ failedToken: 'token-a-v2-old' })
      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })

      // 2. 期间 Tab B 切换到 B/v3 并广播给 Tab A，推动 syncClock 与本地状态到 B/v3
      await tabB.switchSession({
        accessToken: 'token-b-v3',
        expiresIn: 900,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 3, tenantId: TENANT_B_ID },
      })
      await vi.waitFor(() => {
        expect(storeA.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)
      })
      expect(storeA.getState().session?.session_version).toBe(3)
      expect(storeA.getState().accessToken).toBe('token-b-v3')

      // 3. 放行迟到的 A/v2 刷新响应，同时直接注入一条携带高 originEpoch 的迟到 A/v2 refresh_result 广播
      delayedRefreshGate.resolve(
        tokenJsonResponse('token-a-v2-stale', 900, {
          session_type: SessionType.tenant,
          session_version: 2,
          tenant_id: TENANT_A_ID,
        }),
      )
      await expect(delayedRefreshPromise).rejects.toBeInstanceOf(StaleSessionResponseError)

      bus.deliverDirectly({
        type: 'refresh_result',
        senderId: 'other-tab-delayed',
        sentAt: Date.now(),
        originEpoch: 99,
        previousToken: 'token-a-v2-old',
        outcome: {
          ok: true,
          accessToken: 'token-a-v2-poison',
          expiresIn: 900,
          sessionType: SessionType.tenant,
          sessionVersion: 2,
          tenantId: TENANT_A_ID,
        },
      })

      await Promise.resolve()

      // 4. Tab A 必须稳固停留在 B/v3，绝不安装 A/v2 旧令牌或回退工作区
      expect(storeA.getState().session?.tenant?.tenant_id).toBe(TENANT_B_ID)
      expect(storeA.getState().session?.session_version).toBe(3)
      expect(storeA.getState().accessToken).toBe('token-b-v3')
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('R3-③：switchSession 与 clearAndResetSession 在向 Zustand 同步发布新令牌或 null 之前已清空旧工作区 Query 缓存', async () => {
    const sessionA = makeTenantSession(TENANT_A_ID, 'alpha', '阿尔法租户', 1)
    const sessionB = makeTenantSession(TENANT_B_ID, 'beta', '贝塔租户', 2)

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(sessionB, 200))
      }
      throw new Error(`Unexpected: ${url.pathname}`)
    }

    const store = createSessionStore()
    const qc = createAppQueryClient()
    store.getState().setAccessToken('token-a', 900, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 1,
      tenantId: TENANT_A_ID,
    })
    store.getState().setSession(sessionA)
    store.getState().setInitialized(true)
    qc.setQueryData(['tenant-a-secret'], 'A')

    const manager = createSessionManager({
      tabId: 'r3-sync-clear-tab',
      store,
      queryClient: qc,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new ControlledAsyncBroadcastBus().createChannel(),
    })

    const observedOnSwitch: unknown[] = []
    const unsubscribeSwitch = store.subscribe((state, prevState) => {
      if (state.accessToken !== prevState.accessToken) {
        observedOnSwitch.push(qc.getQueryData(['tenant-a-secret']))
      }
    })

    try {
      await manager.switchSession({
        accessToken: 'token-b',
        expiresIn: 900,
        tokenMeta: {
          sessionType: SessionType.tenant,
          sessionVersion: 2,
          tenantId: TENANT_B_ID,
        },
      })
      expect(observedOnSwitch).toEqual([undefined])
      unsubscribeSwitch()

      // 再预置 B 租户缓存，验证 clearAndResetSession 将 accessToken 置为 null 的同一同步回调内旧缓存亦已清空
      qc.setQueryData(['tenant-b-secret'], 'B')
      const observedOnClear: unknown[] = []
      const unsubscribeClear = store.subscribe((state, prevState) => {
        if (state.accessToken === null && prevState.accessToken !== null) {
          observedOnClear.push(qc.getQueryData(['tenant-b-secret']))
        }
      })

      await manager.clearAndResetSession({ redirectToLogin: false })
      expect(observedOnClear).toEqual([undefined])
      unsubscribeClear()
    } finally {
      unsubscribeSwitch()
      manager.dispose()
    }
  })
})
