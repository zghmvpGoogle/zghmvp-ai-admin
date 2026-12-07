import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makePlatformSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'admin',
      display_name: '平台总管',
      email: 'admin@example.com',
    },
    menus: [
      { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
      { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
      { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
    ],
    permissions: [
      'platform:admin:read',
      'platform:admin:reset_password',
      'platform:admin:force_logout',
      'platform:admin:update_status',
    ],
    ...overrides,
  }
}

function createTestPlatformApp(initialEntries: string[] = ['/platform/admins']) {
  const manager = createSessionManager({
    store: sessionStore,
    queryClient: createAppQueryClient(),
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient: manager.queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries }),
  })

  return { manager, router }
}

describe('PlatformLayout 平台管理工作区布局与路由守卫', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  beforeEach(() => {
    document.documentElement.setAttribute('data-theme', 'brand-light')
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    document.documentElement.setAttribute('data-theme', 'brand-light')
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('动态渲染 getCurrentSession.menus 多菜单、高亮当前路由、展示当前账号并支持主题切换与退出登录', async () => {
    const user = userEvent.setup()
    const session = makePlatformSession()
    let logoutCalled = 0

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(session, { status: 200 })),
      http.post('*/api/v1/session/logout', () => {
        logoutCalled += 1
        return new HttpResponse(null, { status: 204 })
      }),
    )

    const { manager, router } = createTestPlatformApp(['/platform'])
    const logoutSpy = vi.spyOn(manager, 'logoutSession')

    try {
      render(<RouterProvider router={router} />)

      const nav = await screen.findByRole('navigation', { name: '平台管理导航' })
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 严格按 getCurrentSession.menus 动态渲染全部 3 个菜单项，且“账号与租户”父组默认展开、当前路由高亮
      expect(within(nav).getByRole('button', { name: '账号与租户' })).toHaveAttribute('aria-expanded', 'true')
      const links = within(nav).getAllByRole('link')
      expect(links.map((el) => el.textContent)).toEqual(['平台管理员', '功能套餐', '租户管理'])
      expect(within(nav).getByRole('link', { name: '平台管理员' })).toHaveAttribute('aria-current', 'page')
      expect(within(nav).getByRole('link', { name: '功能套餐' })).not.toHaveAttribute('aria-current')

      // 顶栏显示当前登录账号（姓名 + 用户名）
      const accountBox = screen.getByTestId('platform-current-account')
      expect(within(accountBox).getByText('平台总管')).toBeInTheDocument()
      expect(within(accountBox).getByText('admin')).toBeInTheDocument()

      // 亮暗主题切换更新 html[data-theme]
      expect(document.documentElement.getAttribute('data-theme')).toBe('brand-light')
      await user.click(screen.getByRole('button', { name: '切换至暗色模式' }))
      expect(document.documentElement.getAttribute('data-theme')).toBe('brand-dark')
      await user.click(screen.getByRole('button', { name: '切换至亮色模式' }))
      expect(document.documentElement.getAttribute('data-theme')).toBe('brand-light')

      // 点击退出登录调用 sessionManager.logoutSession()
      await user.click(screen.getByRole('button', { name: '退出登录' }))
      await waitFor(() => {
        expect(logoutSpy).toHaveBeenCalledTimes(1)
        expect(logoutCalled).toBe(1)
      })
    } finally {
      manager.dispose()
    }
  })

  test('非 platform 会话（pending_tenant）访问 /platform/admins 被 _platform 守卫带走，不渲染平台页面', async () => {
    const pendingSession = makePlatformSession({
      session_type: SessionType.pending_tenant,
      menus: [],
      permissions: [],
    })
    let listCalled = 0

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(pendingSession, { status: 200 })),
      http.get('*/api/v1/platform/admins', () => {
        listCalled += 1
        return HttpResponse.json(responseExamples.listPlatformAdmins['200'], { status: 200 })
      }),
    )

    const { manager, router } = createTestPlatformApp(['/platform/admins'])

    try {
      render(<RouterProvider router={router} />)

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/')
      })
      expect(screen.queryByRole('navigation', { name: '平台管理导航' })).not.toBeInTheDocument()
      expect(screen.queryByRole('grid', { name: '平台管理员列表' })).not.toBeInTheDocument()
      expect(listCalled).toBe(0)
    } finally {
      manager.dispose()
    }
  })

  test('未登录访问 /platform/admins 被 _platform 守卫重定向到 /login，不请求平台管理员列表', async () => {
    let listCalled = 0

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({ code: ErrorCode.AUTH_REQUIRED, message: '请先登录', detail: null }, { status: 401 }),
      ),
      http.get('*/api/v1/platform/admins', () => {
        listCalled += 1
        return HttpResponse.json(responseExamples.listPlatformAdmins['200'], { status: 200 })
      }),
    )

    const { manager, router } = createTestPlatformApp(['/platform/admins'])

    try {
      render(<RouterProvider router={router} />)

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/login')
      })
      expect(screen.queryByRole('navigation', { name: '平台管理导航' })).not.toBeInTheDocument()
      expect(listCalled).toBe(0)
    } finally {
      manager.dispose()
    }
  })
})
