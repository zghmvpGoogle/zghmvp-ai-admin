import { z } from 'zod'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { operationContracts, type OperationContract } from '@/api/generated/response-schemas'
import { ApiError, CSRF_HEADER_NAME, CSRF_HEADER_VALUE, StaleSessionResponseError } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import {
  createInMemoryLockProvider,
  type SessionBroadcastChannel,
  type SessionBroadcastMessage,
} from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const protectedResourceContract: OperationContract = {
  operationId: 'getSlowReport',
  method: 'GET',
  pathTemplate: '/api/v1/platform/reports',
  pattern: /^\/api\/v1\/platform\/reports$/,
  statuses: {
    200: z.object({ source: z.string() }),
  },
}

const testContracts: readonly OperationContract[] = [...operationContracts, protectedResourceContract]

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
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
    permissions: ['platform:admin:read'],
    ...overrides,
  }
}

class FakeBroadcastBus {
  private readonly listeners = new Map<symbol, (message: SessionBroadcastMessage) => void>()

  createChannel(): SessionBroadcastChannel {
    const channelKey = Symbol('channel')
    const localListeners = new Set<(message: SessionBroadcastMessage) => void>()

    const dispatch = (message: SessionBroadcastMessage) => {
      for (const listener of localListeners) {
        listener(message)
      }
    }
    this.listeners.set(channelKey, dispatch)

    return {
      postMessage: (message) => {
        for (const [key, peerDispatch] of this.listeners.entries()) {
          if (key === channelKey) continue
          peerDispatch(message)
        }
      },
      subscribe: (listener) => {
        localListeners.add(listener)
        return () => {
          localListeners.delete(listener)
        }
      },
      close: () => {
        localListeners.clear()
        this.listeners.delete(channelKey)
      },
    }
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

describe('跨标签页单次刷新、迟到响应丢弃与会话切换同步', () => {
  test('两个独立标签页同时遇到 AUTH_TOKEN_EXPIRED：只发出 1 次刷新请求，双方拿到同一新令牌并成功重试', async () => {
    const sharedLock = createInMemoryLockProvider()
    const bus = new FakeBroadcastBus()
    let refreshCalls = 0
    const refreshGate = deferred<Response>()

    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)

      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        expect(headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
        expect(init?.credentials).toBe('include')
        return refreshGate.promise
      }

      if (url.pathname === '/api/v1/platform/reports') {
        const auth = headers.get('Authorization')
        if (auth === 'Bearer expired-token-v1') {
          return jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401)
        }
        if (auth === 'Bearer shared-fresh-token-v2') {
          return jsonResponse({ source: url.searchParams.get('tab') ?? 'unknown' }, 200)
        }
        return jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '未知令牌', detail: null }, 401)
      }

      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const storeA = createSessionStore()
    const storeB = createSessionStore()
    storeA.getState().setAccessToken('expired-token-v1', 900)
    storeB.getState().setAccessToken('expired-token-v1', 900)

    const tabA = createSessionManager({
      tabId: 'tab-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    const tabB = createSessionManager({
      tabId: 'tab-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    try {
      const reqA = tabA.apiFetch<{ data: { source: string }; status: number }>('/api/v1/platform/reports?tab=A')
      const reqB = tabB.apiFetch<{ data: { source: string }; status: number }>('/api/v1/platform/reports?tab=B')

      // 让两边请求先返回 401 AUTH_TOKEN_EXPIRED 并进入跨标签页锁队列
      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })

      refreshGate.resolve(
        jsonResponse(
          {
            access_token: 'shared-fresh-token-v2',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: 2,
            tenant_id: null,
          },
          200,
        ),
      )

      const [resA, resB] = await Promise.all([reqA, reqB])

      expect(refreshCalls).toBe(1)
      expect(resA.data).toEqual({ source: 'A' })
      expect(resB.data).toEqual({ source: 'B' })
      expect(storeA.getState().accessToken).toBe('shared-fresh-token-v2')
      expect(storeB.getState().accessToken).toBe('shared-fresh-token-v2')
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('同一标签页内多个并发请求同时遇到 AUTH_TOKEN_EXPIRED：共享单次刷新并全部重试成功', async () => {
    let refreshCalls = 0
    const refreshGate = deferred<Response>()

    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)

      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }

      if (url.pathname === '/api/v1/platform/reports') {
        if (headers.get('Authorization') === 'Bearer expired-single-tab') {
          return jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401)
        }
        return jsonResponse({ source: url.searchParams.get('id') ?? 'unknown' }, 200)
      }

      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const store = createSessionStore()
    store.getState().setAccessToken('expired-single-tab', 900)

    const manager = createSessionManager({
      tabId: 'single-tab',
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new FakeBroadcastBus().createChannel(),
    })

    try {
      const p1 = manager.apiFetch<{ data: { source: string } }>('/api/v1/platform/reports?id=1')
      const p2 = manager.apiFetch<{ data: { source: string } }>('/api/v1/platform/reports?id=2')
      const p3 = manager.apiFetch<{ data: { source: string } }>('/api/v1/platform/reports?id=3')

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })

      refreshGate.resolve(
        jsonResponse(
          {
            access_token: 'renewed-single-tab',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: 2,
            tenant_id: null,
          },
          200,
        ),
      )

      const [r1, r2, r3] = await Promise.all([p1, p2, p3])
      expect(refreshCalls).toBe(1)
      expect([r1.data.source, r2.data.source, r3.data.source]).toEqual(['1', '2', '3'])
      expect(store.getState().accessToken).toBe('renewed-single-tab')
    } finally {
      manager.dispose()
    }
  })

  test('两个标签页同时冷启动 initializeSession：跨标签页只发出 1 次刷新请求', async () => {
    const sharedLock = createInMemoryLockProvider()
    const bus = new FakeBroadcastBus()
    let refreshCalls = 0
    let meCalls = 0
    const refreshGate = deferred<Response>()

    const fetchMock: typeof fetch = async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        meCalls += 1
        return jsonResponse(makeSession(), 200)
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const tabA = createSessionManager({
      tabId: 'boot-a',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    const tabB = createSessionManager({
      tabId: 'boot-b',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
    })

    try {
      const bootA = tabA.initializeSession()
      const bootB = tabB.initializeSession()

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })

      refreshGate.resolve(
        jsonResponse(
          {
            access_token: 'boot-shared-token',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: 1,
            tenant_id: null,
          },
          200,
        ),
      )

      const [sessionA, sessionB] = await Promise.all([bootA, bootB])
      expect(refreshCalls).toBe(1)
      expect(meCalls).toBe(2)
      expect(tabA.store.getState().accessToken).toBe('boot-shared-token')
      expect(tabB.store.getState().accessToken).toBe('boot-shared-token')
      expect(sessionA?.session_type).toBe(SessionType.platform)
      expect(sessionB?.session_type).toBe(SessionType.platform)
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('刷新返回 AUTH_SESSION_REVOKED 时广播失效，等待锁的另一标签页直接回登录页且不重复请求刷新', async () => {
    const sharedLock = createInMemoryLockProvider()
    const bus = new FakeBroadcastBus()
    let refreshCalls = 0
    const refreshGate = deferred<Response>()

    const fetchMock: typeof fetch = async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return refreshGate.promise
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navA: string[] = []
    const navB: string[] = []
    const storeA = createSessionStore()
    const storeB = createSessionStore()
    storeA.getState().setAccessToken('old-token', 900)
    storeB.getState().setAccessToken('old-token', 900)

    const tabA = createSessionManager({
      tabId: 'revoked-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navA.push(path),
    })

    const tabB = createSessionManager({
      tabId: 'revoked-b',
      store: storeB,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: sharedLock,
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navB.push(path),
    })

    try {
      const pA = tabA.refreshAccessToken({ failedToken: 'old-token' })
      const pB = tabB.refreshAccessToken({ failedToken: 'old-token' })

      await vi.waitFor(() => {
        expect(refreshCalls).toBe(1)
      })

      refreshGate.resolve(
        jsonResponse(
          { code: ErrorCode.AUTH_SESSION_REVOKED, message: '检测到刷新令牌重放，会话已撤销', detail: null },
          401,
        ),
      )

      await expect(pA).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_REVOKED,
      )
      await expect(pB).rejects.toSatisfy(
        (err: unknown) => err instanceof ApiError && err.code === ErrorCode.AUTH_SESSION_REVOKED,
      )

      expect(refreshCalls).toBe(1)
      expect(storeA.getState().accessToken).toBeNull()
      expect(storeB.getState().accessToken).toBeNull()
      expect(storeA.getState().revokedReasonMessage).toBe('检测到刷新令牌重放，会话已撤销')
      expect(storeB.getState().revokedReasonMessage).toBe('检测到刷新令牌重放，会话已撤销')
      expect(navA).toContain('/login')
      expect(navB).toContain('/login')
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('会话切换前发出的慢请求在切换后才返回：AbortSignal 被触发、迟到响应被丢弃且不写入 TanStack Query 缓存', async () => {
    const slowReport = deferred<Response>()
    let capturedSignal: AbortSignal | null | undefined

    const newSession = makeSession({ session_type: SessionType.platform, session_version: 3 })

    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/reports') {
        capturedSignal = init?.signal
        // 刻意忽略 AbortSignal，模拟极端网络场景下响应仍在切换后落地
        return slowReport.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        return jsonResponse(newSession, 200)
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    store.getState().setAccessToken('old-session-token', 900)
    store.getState().setSession(makeSession({ session_type: SessionType.pending_tenant, session_version: 1 }))

    const manager = createSessionManager({
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new FakeBroadcastBus().createChannel(),
    })

    try {
      let queryRejection: unknown = null
      let directRejection: unknown = null

      const slowQueryPromise = queryClient
        .query({
          queryKey: ['slow-report'],
          queryFn: () => manager.apiFetch<{ data: { source: string }; status: number }>('/api/v1/platform/reports'),
        })
        .catch((error: unknown) => {
          queryRejection = error
        })

      const directLatePromise = manager
        .apiFetch<{ data: { source: string }; status: number }>('/api/v1/platform/reports')
        .catch((error: unknown) => {
          directRejection = error
        })

      await vi.waitFor(() => {
        expect(capturedSignal).toBeDefined()
      })
      expect(capturedSignal?.aborted).toBe(false)

      // 发生会话切换（如进入平台管理）
      const switched = await manager.switchSession({
        accessToken: 'new-platform-token',
        expiresIn: 900,
        targetRoute: '/platform/admins',
      })
      expect(switched).toEqual(newSession)
      expect(capturedSignal?.aborted).toBe(true)

      // 旧请求在切换后迟到返回 200
      slowReport.resolve(jsonResponse({ source: 'stale-old-session-payload' }, 200))

      await Promise.all([slowQueryPromise, directLatePromise])
      expect(queryRejection).not.toBeNull()
      expect(directRejection).toBeInstanceOf(StaleSessionResponseError)
      // 断言旧会话数据绝未写入缓存，且新会话未被覆盖
      expect(queryClient.getQueryData(['slow-report'])).toBeUndefined()
      expect(store.getState().accessToken).toBe('new-platform-token')
      expect(store.getState().session).toEqual(newSession)
    } finally {
      manager.dispose()
    }
  })

  test('旧会话迟到返回 401 AUTH_SESSION_REVOKED 时直接丢弃，绝不误踢新会话回登录页', async () => {
    const slowReport = deferred<Response>()
    const newSession = makeSession({ session_version: 4 })

    const fetchMock: typeof fetch = async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/reports') {
        return slowReport.promise
      }
      if (url.pathname === '/api/v1/session/me') {
        return jsonResponse(newSession, 200)
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('old-token', 900)

    const manager = createSessionManager({
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new FakeBroadcastBus().createChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      const oldRequest = manager.apiFetch('/api/v1/platform/reports')
      await Promise.resolve()

      await manager.switchSession({ accessToken: 'new-token', expiresIn: 900 })
      slowReport.resolve(
        jsonResponse({ code: ErrorCode.AUTH_SESSION_REVOKED, message: '旧会话已被撤销', detail: null }, 401),
      )

      await expect(oldRequest).rejects.toBeInstanceOf(StaleSessionResponseError)
      expect(store.getState().accessToken).toBe('new-token')
      expect(store.getState().session).toEqual(newSession)
      expect(store.getState().revokedReasonMessage).toBeNull()
      expect(navigated).toEqual([])
    } finally {
      manager.dispose()
    }
  })

  test('退出在一个标签页发生：另一标签页收到广播后取消进行中请求、清空缓存、清空令牌并跳转 /login', async () => {
    const bus = new FakeBroadcastBus()
    const slowTabBRequest = deferred<Response>()
    let tabBSignal: AbortSignal | null | undefined

    const fetchMock: typeof fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/logout') {
        const headers = new Headers(init?.headers)
        expect(headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
        expect(init?.credentials).toBe('include')
        return new Response(null, { status: 204 })
      }
      if (url.pathname === '/api/v1/platform/reports') {
        tabBSignal = init?.signal
        return slowTabBRequest.promise
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navA: string[] = []
    const navB: string[] = []
    const storeA = createSessionStore()
    const storeB = createSessionStore()
    const queryClientA = createAppQueryClient()
    const queryClientB = createAppQueryClient()

    storeA.getState().setAccessToken('shared-token', 900)
    storeA.getState().setSession(makeSession())
    storeB.getState().setAccessToken('shared-token', 900)
    storeB.getState().setSession(makeSession())
    queryClientA.setQueryData(['tabA-cache'], { ok: true })
    queryClientB.setQueryData(['tabB-cache'], { ok: true })

    const tabA = createSessionManager({
      tabId: 'logout-a',
      store: storeA,
      queryClient: queryClientA,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navA.push(path),
    })

    const tabB = createSessionManager({
      tabId: 'logout-b',
      store: storeB,
      queryClient: queryClientB,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navB.push(path),
    })

    try {
      const pendingInTabB = tabB.apiFetch('/api/v1/platform/reports')
      await Promise.resolve()
      expect(tabBSignal?.aborted).toBe(false)

      await tabA.logoutSession()
      // 等待标签页 B 异步清缓存完成
      await Promise.resolve()
      await Promise.resolve()

      expect(tabBSignal?.aborted).toBe(true)
      expect(storeA.getState().accessToken).toBeNull()
      expect(storeB.getState().accessToken).toBeNull()
      expect(storeB.getState().session).toBeNull()
      expect(queryClientA.getQueryData(['tabA-cache'])).toBeUndefined()
      expect(queryClientB.getQueryData(['tabB-cache'])).toBeUndefined()
      expect(navA).toEqual(['/login'])
      expect(navB).toEqual(['/login'])

      slowTabBRequest.resolve(jsonResponse({ source: 'after-logout' }, 200))
      await expect(pendingInTabB).rejects.toBeInstanceOf(StaleSessionResponseError)
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('进入平台管理在一个标签页发生：另一标签页收到广播后取消请求、清空缓存并同步更新会话与路由', async () => {
    const bus = new FakeBroadcastBus()
    const platformSession = makeSession({
      session_type: SessionType.platform,
      session_version: 3,
      permissions: ['platform:admin:read', 'platform:admin:manage'],
    })

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/session/me') {
        const headers = new Headers(init?.headers)
        expect(headers.get('Authorization')).toBe('Bearer platform-token-sv3')
        return Promise.resolve(jsonResponse(platformSession, 200))
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navA: string[] = []
    const navB: string[] = []
    const storeA = createSessionStore()
    const storeB = createSessionStore()
    const queryClientB = createAppQueryClient()

    const pendingSession = makeSession({
      session_type: SessionType.pending_tenant,
      session_version: 2,
      permissions: [],
      menus: [],
    })
    storeA.getState().setAccessToken('pending-token-sv2', 900)
    storeA.getState().setSession(pendingSession)
    storeB.getState().setAccessToken('pending-token-sv2', 900)
    storeB.getState().setSession(pendingSession)
    queryClientB.setQueryData(['old-pending-cache'], { stale: true })

    const tabA = createSessionManager({
      tabId: 'switch-a',
      store: storeA,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navA.push(path),
    })

    const tabB = createSessionManager({
      tabId: 'switch-b',
      store: storeB,
      queryClient: queryClientB,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      navigate: (path) => navB.push(path),
    })

    try {
      await tabA.switchSession({
        accessToken: 'platform-token-sv3',
        expiresIn: 900,
        targetRoute: '/platform/admins',
      })

      // 等待标签页 B 的异步 getCurrentSession 同步完成
      await vi.waitFor(() => {
        expect(storeB.getState().session).toEqual(platformSession)
      })

      expect(storeB.getState().accessToken).toBe('platform-token-sv3')
      expect(queryClientB.getQueryData(['old-pending-cache'])).toBeUndefined()
      expect(navA).toEqual(['/platform/admins'])
      expect(navB).toEqual(['/platform/admins'])
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })
})
