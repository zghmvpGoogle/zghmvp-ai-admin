import { createMemoryHistory, isRedirect, RouterProvider } from '@tanstack/react-router'
import { act, render, screen } from '@testing-library/react'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { createAppRouter } from '@/app/router'
import { Can, hasPermission } from '@/components/common/Can'
import { BrowserCapability, checkBrowserCapabilities } from '@/lib/browser-capabilities'
import { guardPlatformRoute } from '@/lib/platform-route-guard'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore, sessionStore } from '@/stores/session-store'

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
    permissions: ['platform:admin:read', 'platform:admin:manage'],
    ...overrides,
  }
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

function createManagerForGuard(sessionResult: CurrentSessionResponse | null) {
  const fetchMock: typeof fetch = (input) => {
    const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
    if (url.pathname === '/api/v1/session/refresh') {
      if (sessionResult === null) {
        return Promise.resolve(jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '请先登录', detail: null }, 401))
      }
      return Promise.resolve(
        jsonResponse(
          {
            access_token: 'guard-token',
            expires_in: 900,
            session_type: sessionResult.session_type,
            session_version: sessionResult.session_version,
            tenant_id: null,
          },
          200,
        ),
      )
    }
    if (url.pathname === '/api/v1/session/me') {
      if (sessionResult === null) {
        return Promise.resolve(jsonResponse({ code: ErrorCode.AUTH_REQUIRED, message: '请先登录', detail: null }, 401))
      }
      return Promise.resolve(jsonResponse(sessionResult, 200))
    }
    if (url.pathname === '/api/v1/session/tenants') {
      return Promise.resolve(jsonResponse({ items: [], total: 0, page: 1, page_size: 100 }, 200))
    }
    throw new Error(`Unexpected path: ${url.pathname}`)
  }

  return createSessionManager({
    store: createSessionStore(),
    queryClient: createAppQueryClient(),
    fetchImpl: fetchMock,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
}

describe('_platform 路由守卫骨架', () => {
  test('未登录时重定向到 /login', async () => {
    const manager = createManagerForGuard(null)
    try {
      let thrown: unknown
      try {
        await guardPlatformRoute(manager)
      } catch (error) {
        thrown = error
      }
      expect(isRedirect(thrown)).toBe(true)
      if (isRedirect(thrown)) {
        expect(thrown.options.href).toBe('/login')
        expect(thrown.options.replace).toBe(true)
      }
    } finally {
      manager.dispose()
    }
  })

  test('需首次强制改密时重定向到 /change-password', async () => {
    const manager = createManagerForGuard(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: true,
      }),
    )
    try {
      let thrown: unknown
      try {
        await guardPlatformRoute(manager)
      } catch (error) {
        thrown = error
      }
      expect(isRedirect(thrown)).toBe(true)
      if (isRedirect(thrown)) {
        expect(thrown.options.href).toBe('/change-password')
      }
    } finally {
      manager.dispose()
    }
  })

  test('会话类型为 pending_tenant 且无需改密时重定向到 /', async () => {
    const manager = createManagerForGuard(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: false,
      }),
    )
    try {
      let thrown: unknown
      try {
        await guardPlatformRoute(manager)
      } catch (error) {
        thrown = error
      }
      expect(isRedirect(thrown)).toBe(true)
      if (isRedirect(thrown)) {
        expect(thrown.options.href).toBe('/')
      }
    } finally {
      manager.dispose()
    }
  })

  test('会话类型为 platform 且无需改密时放行并在真实路由树中渲染平台路由', async () => {
    const platformSession = makeSession({
      session_type: SessionType.platform,
      password_change_required: false,
    })
    const manager = createManagerForGuard(platformSession)
    try {
      const result = await guardPlatformRoute(manager)
      expect(result.session).toEqual(platformSession)

      const history = createMemoryHistory({ initialEntries: ['/platform'] })
      const router = createAppRouter({
        queryClient: manager.queryClient,
        sessionManager: manager,
        history,
      })

      render(<RouterProvider router={router} />)
      expect(await screen.findByRole('navigation', { name: '平台管理导航' })).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/platform/admins')
    } finally {
      manager.dispose()
    }
  })

  test('真实路由树访问 /platform 时若为 pending_tenant 会被 _platform beforeLoad 重定向到 /', async () => {
    const manager = createManagerForGuard(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: false,
        can_enter_platform: false,
      }),
    )
    try {
      const history = createMemoryHistory({ initialEntries: ['/platform'] })
      const router = createAppRouter({
        queryClient: manager.queryClient,
        sessionManager: manager,
        history,
      })

      render(<RouterProvider router={router} />)
      expect(await screen.findByText('选择工作区')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/select-tenant')
    } finally {
      manager.dispose()
    }
  })
})

describe('<Can permission> 权限控制组件', () => {
  afterEach(() => {
    act(() => {
      sessionStore.getState().reset()
    })
  })

  test('按当前会话 permissions 列表判定渲染，并支持 fallback 与响应式权限校准', () => {
    expect(hasPermission(undefined, 'platform:admin:manage')).toBe(false)
    expect(hasPermission(['platform:admin:read'], '')).toBe(false)
    expect(hasPermission(['platform:admin:read'], 'platform:admin:read')).toBe(true)

    sessionStore.getState().setSession(makeSession({ permissions: ['platform:admin:read'] }))

    render(
      <div>
        <Can permission="platform:admin:read">
          <button type="button">查看管理员</button>
        </Can>
        <Can permission="platform:admin:manage" fallback={<span>无操作权限</span>}>
          <button type="button">重置密码</button>
        </Can>
      </div>,
    )

    expect(screen.getByRole('button', { name: '查看管理员' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '重置密码' })).not.toBeInTheDocument()
    expect(screen.getByText('无操作权限')).toBeInTheDocument()

    act(() => {
      sessionStore.getState().setSession(makeSession({ permissions: ['platform:admin:read', 'platform:admin:manage'] }))
    })

    expect(screen.getByRole('button', { name: '重置密码' })).toBeInTheDocument()
    expect(screen.queryByText('无操作权限')).not.toBeInTheDocument()
  })
})

describe('checkBrowserCapabilities 浏览器能力检测', () => {
  test('所有必需 API 均可用时返回 supported=true 且 missing 为空', () => {
    const result = checkBrowserCapabilities({
      navigator: { locks: { request: vi.fn() } },
      BroadcastChannel: vi.fn(),
      fetch: vi.fn(),
      AbortController,
      crypto: { randomUUID: vi.fn() },
    })
    expect(result).toEqual({ supported: true, missing: [] })
  })

  test('缺少 navigator.locks 或 BroadcastChannel 时返回 supported=false 及对应缺失列表', () => {
    const noLocks = checkBrowserCapabilities({
      navigator: {},
      BroadcastChannel: vi.fn(),
      fetch: vi.fn(),
      AbortController,
      crypto: { randomUUID: vi.fn() },
    })
    expect(noLocks).toEqual({ supported: false, missing: [BrowserCapability.webLocks] })

    const noChannel = checkBrowserCapabilities({
      navigator: { locks: { request: vi.fn() } },
      BroadcastChannel: undefined,
      fetch: vi.fn(),
      AbortController,
      crypto: { randomUUID: vi.fn() },
    })
    expect(noChannel).toEqual({ supported: false, missing: [BrowserCapability.broadcastChannel] })

    const noRandomUuid = checkBrowserCapabilities({
      navigator: { locks: { request: vi.fn() } },
      BroadcastChannel: vi.fn(),
      fetch: vi.fn(),
      AbortController,
      crypto: {},
    })
    expect(noRandomUuid).toEqual({ supported: false, missing: [BrowserCapability.crypto] })

    const none = checkBrowserCapabilities({})
    expect(none.supported).toBe(false)
    expect(none.missing).toEqual([
      BrowserCapability.webLocks,
      BrowserCapability.broadcastChannel,
      BrowserCapability.fetch,
      BrowserCapability.abortController,
      BrowserCapability.crypto,
    ])
  })
})
