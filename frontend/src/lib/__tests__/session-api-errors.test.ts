import { z } from 'zod'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { operationContracts, type OperationContract } from '@/api/generated/response-schemas'
import { ApiError, CSRF_HEADER_NAME, CSRF_HEADER_VALUE } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionNotification } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const protectedResourceContract: OperationContract = {
  operationId: 'listPlatformTestItems',
  method: 'GET',
  pathTemplate: '/api/v1/platform/test-items',
  pattern: /^\/api\/v1\/platform\/test-items$/,
  statuses: {
    200: z.object({ items: z.array(z.string()) }),
  },
}

const testContracts: readonly OperationContract[] = [...operationContracts, protectedResourceContract]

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

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

describe('请求客户端与稳定错误码统一处理', () => {
  test('自动为 refresh 与 logout 注入 X-Requested-With 与 credentials=include，并按公开/受保护路径正确注入 Bearer', async () => {
    const recorded: Array<{ pathname: string; headers: Headers; credentials: RequestCredentials | undefined }> = []
    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)
      recorded.push({ pathname: url.pathname, headers, credentials: init?.credentials })

      if (url.pathname === '/api/v1/session/login') {
        return Promise.resolve(
          jsonResponse({
            access_token: 'login-token',
            expires_in: 900,
            session_type: SessionType.pending_tenant,
            session_version: 1,
            tenant_id: null,
            next_step: 'tenant_selection',
          }),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        return Promise.resolve(
          jsonResponse({
            access_token: 'refreshed-token',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: 1,
            tenant_id: null,
          }),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(makeSession()))
      }
      if (url.pathname === '/api/v1/session/logout') {
        return Promise.resolve(new Response(null, { status: 204 }))
      }
      return Promise.resolve(jsonResponse({ items: ['a'] }))
    }

    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })

    try {
      await manager.apiFetch('/api/v1/session/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ login: 'admin', password: 'Password!123' }),
      })
      await manager.initializeSession()
      await manager.apiFetch('/api/v1/platform/test-items', { method: 'GET' })
      await manager.logoutSession()

      const loginCall = recorded.find((r) => r.pathname === '/api/v1/session/login')
      expect(loginCall?.credentials).toBe('include')
      expect(loginCall?.headers.get('Authorization')).toBeNull()

      const refreshCall = recorded.find((r) => r.pathname === '/api/v1/session/refresh')
      expect(refreshCall?.credentials).toBe('include')
      expect(refreshCall?.headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
      expect(refreshCall?.headers.get('Authorization')).toBeNull()

      const adminsCall = recorded.find((r) => r.pathname === '/api/v1/platform/test-items')
      expect(adminsCall?.credentials).toBe('include')
      expect(adminsCall?.headers.get('Authorization')).toBe('Bearer refreshed-token')

      const logoutCall = recorded.find((r) => r.pathname === '/api/v1/session/logout')
      expect(logoutCall?.credentials).toBe('include')
      expect(logoutCall?.headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
      expect(logoutCall?.headers.get('Authorization')).toBe('Bearer refreshed-token')

      // 全流程访问令牌严禁写入 localStorage / sessionStorage
      expect(storageSetSpy).not.toHaveBeenCalled()
    } finally {
      storageSetSpy.mockRestore()
      manager.dispose()
    }
  })

  test('AUTH_TOKEN_EXPIRED：调用统一刷新取得新令牌并仅重试原请求一次成功', async () => {
    let adminsCalls = 0
    let refreshCalls = 0
    const seenAuthHeaders: Array<string | null> = []

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)

      if (url.pathname === '/api/v1/platform/test-items') {
        adminsCalls += 1
        seenAuthHeaders.push(headers.get('Authorization'))
        if (adminsCalls === 1) {
          return Promise.resolve(
            jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
          )
        }
        return Promise.resolve(jsonResponse({ items: ['admin-1'] }, 200))
      }

      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        expect(headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
        return Promise.resolve(
          jsonResponse(
            {
              access_token: 'new-token-2',
              expires_in: 900,
              session_type: SessionType.platform,
              session_version: 2,
              tenant_id: null,
            },
            200,
          ),
        )
      }

      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('expired-token-1', 900)
    store.getState().setSession(makeSession())

    const manager = createSessionManager({
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      const res = await manager.apiFetch<{ data: { items: string[] }; status: number }>('/api/v1/platform/test-items')
      expect(res.status).toBe(200)
      expect(res.data).toEqual({ items: ['admin-1'] })
      expect(adminsCalls).toBe(2)
      expect(refreshCalls).toBe(1)
      expect(seenAuthHeaders).toEqual(['Bearer expired-token-1', 'Bearer new-token-2'])
      expect(store.getState().accessToken).toBe('new-token-2')
      expect(navigated).toEqual([])
    } finally {
      manager.dispose()
    }
  })

  test('AUTH_TOKEN_EXPIRED：重试一次后仍返回过期时不再二次重试，清空状态并跳转 /login', async () => {
    let adminsCalls = 0
    let refreshCalls = 0

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/test-items') {
        adminsCalls += 1
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.AUTH_TOKEN_EXPIRED, message: '访问令牌已过期', detail: null }, 401),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(
          jsonResponse(
            {
              access_token: 'still-expired-token',
              expires_in: 900,
              session_type: SessionType.platform,
              session_version: 2,
              tenant_id: null,
            },
            200,
          ),
        )
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navigated: string[] = []
    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    store.getState().setAccessToken('expired-token-1', 900)
    store.getState().setSession(makeSession())
    queryClient.setQueryData(['platform-admins'], { items: ['cached'] })

    const manager = createSessionManager({
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.AUTH_TOKEN_EXPIRED,
      )
      expect(adminsCalls).toBe(2)
      expect(refreshCalls).toBe(1)
      expect(store.getState().accessToken).toBeNull()
      expect(store.getState().session).toBeNull()
      expect(store.getState().revokedReasonMessage).toBeNull()
      expect(queryClient.getQueryData(['platform-admins'])).toBeUndefined()
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('AUTH_SESSION_REVOKED：保存中文撤销原因、清空状态与缓存并跳转 /login', async () => {
    const fetchMock: typeof fetch = () =>
      Promise.resolve(
        jsonResponse(
          { code: ErrorCode.AUTH_SESSION_REVOKED, message: '管理员已强制下线，请重新登录', detail: null },
          401,
        ),
      )

    const navigated: string[] = []
    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    store.getState().setAccessToken('active-token', 900)
    store.getState().setSession(makeSession())
    queryClient.setQueryData(['platform-admins'], { items: ['cached'] })

    const manager = createSessionManager({
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_REVOKED,
      )
      expect(store.getState().accessToken).toBeNull()
      expect(store.getState().session).toBeNull()
      expect(store.getState().revokedReasonMessage).toBe('管理员已强制下线，请重新登录')
      expect(store.getState().consumeRevokedReasonMessage()).toBe('管理员已强制下线，请重新登录')
      expect(store.getState().revokedReasonMessage).toBeNull()
      expect(queryClient.getQueryData(['platform-admins'])).toBeUndefined()
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('AUTH_REQUIRED：清空会话与缓存并跳转 /login，不写入撤销原因', async () => {
    const fetchMock: typeof fetch = () =>
      Promise.resolve(jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '请先登录', detail: null }, 401))

    const navigated: string[] = []
    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    store.getState().setAccessToken('active-token', 900)
    store.getState().setSession(makeSession())
    queryClient.setQueryData(['platform-admins'], { items: ['cached'] })

    const manager = createSessionManager({
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.AUTH_REQUIRED,
      )
      expect(store.getState().accessToken).toBeNull()
      expect(store.getState().session).toBeNull()
      expect(store.getState().revokedReasonMessage).toBeNull()
      expect(queryClient.getQueryData(['platform-admins'])).toBeUndefined()
      expect(navigated).toEqual(['/login'])
    } finally {
      manager.dispose()
    }
  })

  test('AUTH_SESSION_STALE：经统一刷新函数获取新令牌、清空旧缓存、重拉当前会话并同步状态', async () => {
    let refreshCalls = 0
    let meCalls = 0

    const updatedSession = makeSession({
      session_type: SessionType.pending_tenant,
      session_version: 5,
      permissions: [],
      menus: [],
    })

    const fetchMock: typeof fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      const headers = new Headers(init?.headers)

      if (url.pathname === '/api/v1/platform/test-items') {
        return Promise.resolve(
          jsonResponse(
            { code: ErrorCode.AUTH_SESSION_STALE, message: '会话状态已变更，请刷新会话', detail: null },
            401,
          ),
        )
      }
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        return Promise.resolve(
          jsonResponse(
            {
              access_token: 'fresh-sv5-token',
              expires_in: 900,
              session_type: SessionType.pending_tenant,
              session_version: 5,
              tenant_id: null,
            },
            200,
          ),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        meCalls += 1
        expect(headers.get('Authorization')).toBe('Bearer fresh-sv5-token')
        return Promise.resolve(jsonResponse(updatedSession, 200))
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const navigated: string[] = []
    const syncedSessions: Array<CurrentSessionResponse | null> = []
    const store = createSessionStore()
    const queryClient = createAppQueryClient()
    store.getState().setAccessToken('stale-sv2-token', 900)
    store.getState().setSession(makeSession({ session_version: 2 }))
    queryClient.setQueryData(['stale-data'], { old: true })

    const manager = createSessionManager({
      store,
      queryClient,
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
      onSessionSynced: (session) => syncedSessions.push(session),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.AUTH_SESSION_STALE,
      )
      expect(refreshCalls).toBe(1)
      expect(meCalls).toBe(1)
      expect(store.getState().accessToken).toBe('fresh-sv5-token')
      expect(store.getState().session).toEqual(updatedSession)
      expect(queryClient.getQueryData(['stale-data'])).toBeUndefined()
      expect(syncedSessions.at(-1)).toEqual(updatedSession)
      expect(navigated).toEqual(['/select-tenant'])
    } finally {
      manager.dispose()
    }
  })

  test('PASSWORD_CHANGE_REQUIRED 跳转 /change-password；TENANT_SELECTION_REQUIRED 跳转 /select-tenant', async () => {
    let nextCode: ErrorCode = ErrorCode.PASSWORD_CHANGE_REQUIRED

    const fetchMock: typeof fetch = () =>
      Promise.resolve(jsonResponse({ code: nextCode, message: '需按提示跳转', detail: null }, 403))

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('active-token', 900)

    const manager = createSessionManager({
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED,
      )
      expect(navigated).toEqual(['/change-password'])

      nextCode = ErrorCode.TENANT_SELECTION_REQUIRED
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) => error instanceof ApiError && error.code === ErrorCode.TENANT_SELECTION_REQUIRED,
      )
      expect(navigated).toEqual(['/change-password', '/select-tenant'])
      // 这两类跳转不清空当前内存访问令牌
      expect(store.getState().accessToken).toBe('active-token')
    } finally {
      manager.dispose()
    }
  })

  test('PERMISSION_DENIED：触发全局提示、重新拉取 getCurrentSession 校准权限并透传 ApiError', async () => {
    let meCalls = 0
    const calibratedSession = makeSession({
      permissions: ['platform:admin:read'],
      menus: [],
    })

    const fetchMock: typeof fetch = (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/v1/platform/test-items') {
        return Promise.resolve(
          jsonResponse({ code: ErrorCode.PERMISSION_DENIED, message: '缺少所需权限', detail: null }, 403),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        meCalls += 1
        return Promise.resolve(jsonResponse(calibratedSession, 200))
      }
      throw new Error(`Unexpected path: ${url.pathname}`)
    }

    const notifications: SessionNotification[] = []
    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('active-token', 900)
    store.getState().setSession(makeSession({ permissions: ['platform:admin:read', 'platform:admin:manage'] }))

    const manager = createSessionManager({
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
      notify: (notice) => notifications.push(notice),
    })

    try {
      await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
        (error: unknown) =>
          error instanceof ApiError && error.code === ErrorCode.PERMISSION_DENIED && error.status === 403,
      )
      expect(meCalls).toBe(1)
      expect(notifications).toEqual([
        {
          level: 'error',
          code: ErrorCode.PERMISSION_DENIED,
          message: '缺少所需权限',
        },
      ])
      expect(store.getState().session?.permissions).toEqual(['platform:admin:read'])
      expect(navigated).toEqual([])
    } finally {
      manager.dispose()
    }
  })

  test('业务错误码（VALIDATION_FAILED / RATE_LIMITED / LAST_PLATFORM_ADMIN / NOT_FOUND / OBJECT_VERSION_CONFLICT）原样透传且不踢回登录页', async () => {
    const cases = [
      {
        status: 422,
        code: ErrorCode.VALIDATION_FAILED,
        message: '参数校验失败',
        detail: { fields: [{ loc: ['body', 'new_password'], code: 'too_short', message: '密码长度不足' }] },
      },
      {
        status: 429,
        code: ErrorCode.RATE_LIMITED,
        message: '登录失败次数过多，请稍后重试',
        detail: { retry_after_seconds: 900 },
      },
      {
        status: 409,
        code: ErrorCode.LAST_PLATFORM_ADMIN,
        message: '系统至少保留一名可用平台管理员',
        detail: null,
      },
      {
        status: 404,
        code: ErrorCode.NOT_FOUND,
        message: '请求的资源不存在',
        detail: null,
      },
      {
        status: 409,
        code: ErrorCode.OBJECT_VERSION_CONFLICT,
        message: '数据已被其他人更新，请刷新后重试',
        detail: { expected_version: 2, actual_version: 3 },
      },
    ] as const

    let activeCase: (typeof cases)[number] = cases[0]
    const fetchMock: typeof fetch = () =>
      Promise.resolve(
        jsonResponse(
          { code: activeCase.code, message: activeCase.message, detail: activeCase.detail },
          activeCase.status,
        ),
      )

    const navigated: string[] = []
    const store = createSessionStore()
    store.getState().setAccessToken('active-token', 900)
    store.getState().setSession(makeSession())

    const manager = createSessionManager({
      store,
      queryClient: createAppQueryClient(),
      contracts: testContracts,
      fetchImpl: fetchMock,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      navigate: (path) => navigated.push(path),
    })

    try {
      for (const item of cases) {
        activeCase = item
        await expect(manager.apiFetch('/api/v1/platform/test-items')).rejects.toSatisfy(
          (error: unknown) =>
            error instanceof ApiError &&
            error.status === item.status &&
            error.code === item.code &&
            error.message === item.message &&
            JSON.stringify(error.detail ?? null) === JSON.stringify(item.detail),
        )
      }

      expect(store.getState().accessToken).toBe('active-token')
      expect(store.getState().session).not.toBeNull()
      expect(navigated).toEqual([])
    } finally {
      manager.dispose()
    }
  })
})
