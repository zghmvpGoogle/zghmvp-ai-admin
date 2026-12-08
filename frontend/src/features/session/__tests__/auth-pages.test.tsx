import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { ErrorCode, LoginNextStep, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { errorHandlers, handlers, namedResponseExamples, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { LoginPage } from '@/features/session/components/LoginPage'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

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

function makeSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
  const base = responseExamples.getCurrentSession['200']
  return {
    session_type: base.session_type,
    session_version: base.session_version,
    password_change_required: base.password_change_required,
    can_enter_platform: base.can_enter_platform,
    account: { ...base.account },
    menus: [...base.menus],
    permissions: [...base.permissions],
    ...overrides,
  }
}

function createIsolatedTestApp(initialPath: string, options?: { seedRevokedReason?: string | null }) {
  const store = createSessionStore()
  if (options?.seedRevokedReason !== undefined && options.seedRevokedReason !== null) {
    store.getState().setRevokedReasonMessage(options.seedRevokedReason)
  }
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  const history = createMemoryHistory({ initialEntries: [initialPath] })
  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history,
  })

  return { store, queryClient, manager, router }
}

function stubAnonymousBoot() {
  server.use(errorHandlers.refreshSession['401'].auth_required)
}

function stubAuthenticatedBoot(session: CurrentSessionResponse) {
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(session, { status: 200 })),
  )
}

const originalLocksDescriptor = Object.getOwnPropertyDescriptor(navigator, 'locks')
const originalBroadcastChannelDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'BroadcastChannel')
const originalCryptoDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'crypto')

function installModernBrowserCapabilities() {
  Object.defineProperty(navigator, 'locks', {
    value: {
      request: async (_name: string, callback: (lock: { name: string }) => Promise<unknown>) =>
        callback({ name: _name }),
    },
    configurable: true,
  })
  Object.defineProperty(globalThis, 'BroadcastChannel', {
    value: class MockBroadcastChannel {
      postMessage() {}
      addEventListener() {}
      removeEventListener() {}
      close() {}
    },
    configurable: true,
  })
  if (typeof globalThis.crypto.randomUUID !== 'function') {
    Object.defineProperty(globalThis, 'crypto', {
      value: { randomUUID: () => '00000000-0000-4000-8000-000000000099' },
      configurable: true,
    })
  }
}

function restoreBrowserCapabilities() {
  if (originalLocksDescriptor) {
    Object.defineProperty(navigator, 'locks', originalLocksDescriptor)
  } else {
    Reflect.deleteProperty(navigator, 'locks')
  }
  if (originalBroadcastChannelDescriptor) {
    Object.defineProperty(globalThis, 'BroadcastChannel', originalBroadcastChannelDescriptor)
  } else {
    Reflect.deleteProperty(globalThis, 'BroadcastChannel')
  }
  if (originalCryptoDescriptor) {
    Object.defineProperty(globalThis, 'crypto', originalCryptoDescriptor)
  } else {
    Reflect.deleteProperty(globalThis, 'crypto')
  }
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

beforeEach(() => {
  installModernBrowserCapabilities()
})

afterEach(() => {
  server.resetHandlers()
  restoreBrowserCapabilities()
})

afterAll(() => {
  server.close()
})

describe('根路由中文错误兜底（__root.tsx errorComponent）', () => {
  test('缺失浏览器能力（Web Locks / BroadcastChannel / crypto.randomUUID）时展示简体中文提示与缺失清单', async () => {
    const originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks')
    const originalBC = Object.getOwnPropertyDescriptor(globalThis, 'BroadcastChannel')
    const originalCrypto = Object.getOwnPropertyDescriptor(globalThis, 'crypto')

    Object.defineProperty(navigator, 'locks', { value: undefined, configurable: true })
    Object.defineProperty(globalThis, 'BroadcastChannel', { value: undefined, configurable: true })
    Object.defineProperty(globalThis, 'crypto', { value: {}, configurable: true })

    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
    })
    const router = createAppRouter({
      queryClient: manager.queryClient,
      sessionManager: manager,
      history: createMemoryHistory({ initialEntries: ['/login'] }),
    })

    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('当前浏览器不支持，请切换受支持的现代浏览器')).toBeInTheDocument()
      expect(screen.getByText(/Web Locks/)).toBeInTheDocument()
      expect(screen.getByText(/BroadcastChannel/)).toBeInTheDocument()
      expect(screen.getByText(/Web Crypto API/)).toBeInTheDocument()
      expect(screen.queryByText(/Something went wrong/i)).not.toBeInTheDocument()
    } finally {
      manager.dispose()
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
      } else {
        Reflect.deleteProperty(globalThis, 'crypto')
      }
    }
  })

  test('冷启动初始化遇到 500 故障展示中文错误页，点击“重试”调用 router.invalidate() 恢复进入登录页', async () => {
    const user = userEvent.setup()
    let refreshAttempt = 0
    server.use(
      http.post('*/api/v1/session/refresh', () => {
        refreshAttempt += 1
        if (refreshAttempt === 1) {
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: '服务端内部错误', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json(namedResponseExamples.refreshSession['401'].auth_required, { status: 401 })
      }),
    )

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('页面初始化失败')).toBeInTheDocument()
      expect(screen.getByText(/服务暂时不可用/)).toBeInTheDocument()
      expect(screen.queryByText(/Something went wrong/i)).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '重试' }))

      expect(await screen.findByText('账号登录')).toBeInTheDocument()
      expect(refreshAttempt).toBe(2)
    } finally {
      manager.dispose()
    }
  })
})

describe('登录页 /login', () => {
  test('字段严格与签定表一致（仅账号与密码），无额外字段且登录成功按 next_step=password_change 进入改密页', async () => {
    const user = userEvent.setup()
    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    stubAnonymousBoot()

    server.use(
      http.post('*/api/v1/session/login', async ({ request }) => {
        const body = (await request.json()) as { login: string; password: string }
        expect(body).toEqual({ login: 'admin', password: 'InitPassword#2026' })
        return HttpResponse.json(
          {
            ...responseExamples.login['200'],
            next_step: LoginNextStep.password_change,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeSession({
            session_type: SessionType.pending_tenant,
            password_change_required: true,
          }),
          { status: 200 },
        ),
      ),
    )

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('账号登录')).toBeInTheDocument()

      const inputs = document.querySelectorAll('input')
      expect(inputs).toHaveLength(2)
      expect(inputs[0]?.getAttribute('name')).toBe('login')
      expect(inputs[1]?.getAttribute('name')).toBe('password')

      await user.type(screen.getByLabelText('账号'), '  admin  ')
      await user.type(screen.getByLabelText('密码'), 'InitPassword#2026')
      await user.click(screen.getByRole('button', { name: '登录' }))

      expect(await screen.findByText('首次登录修改密码')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/change-password')
      expect(storageSetSpy).not.toHaveBeenCalled()
    } finally {
      storageSetSpy.mockRestore()
      manager.dispose()
    }
  })

  test('登录成功 next_step=tenant_selection 进入落地页 /', async () => {
    const user = userEvent.setup()
    stubAnonymousBoot()

    server.use(
      http.post('*/api/v1/session/login', () =>
        HttpResponse.json(
          {
            ...responseExamples.login['200'],
            next_step: LoginNextStep.tenant_selection,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeSession({
            session_type: SessionType.pending_tenant,
            password_change_required: false,
            can_enter_platform: false,
          }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 }, { status: 200 }),
      ),
    )

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      await user.type(await screen.findByLabelText('账号'), 'user@example.com')
      await user.type(screen.getByLabelText('密码'), 'StrongPass#2026')
      await user.click(screen.getByRole('button', { name: '登录' }))

      expect(await screen.findByText('当前账号没有可进入的工作区')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/select-tenant')
    } finally {
      manager.dispose()
    }
  })

  test('AUTH_INVALID_CREDENTIALS 严格按错误码展示“账号或密码错误”', async () => {
    const user = userEvent.setup()
    stubAnonymousBoot()
    server.use(
      http.post('*/api/v1/session/login', () =>
        HttpResponse.json(
          {
            ...responseExamples.login['401'],
            message: '自定义后端文案不应用于分支判断',
          },
          { status: 401 },
        ),
      ),
    )

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      await user.type(await screen.findByLabelText('账号'), 'admin')
      await user.type(screen.getByLabelText('密码'), 'WrongPass#123')
      await user.click(screen.getByRole('button', { name: '登录' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('账号或密码错误')
    } finally {
      manager.dispose()
    }
  })

  test('RATE_LIMITED 严格读取 detail.retry_after_seconds 展示剩余等待时间', async () => {
    const user = userEvent.setup()
    stubAnonymousBoot()
    server.use(errorHandlers.login['429'])

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      await user.type(await screen.findByLabelText('账号'), 'admin')
      await user.type(screen.getByLabelText('密码'), 'WrongPass#123')
      await user.click(screen.getByRole('button', { name: '登录' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('15 分钟（900 秒）')

      server.use(
        http.post('*/api/v1/session/login', () =>
          HttpResponse.json(
            {
              code: ErrorCode.RATE_LIMITED,
              message: 'rate limited',
              detail: { retry_after_seconds: 45 },
            },
            { status: 429 },
          ),
        ),
      )

      await user.click(screen.getByRole('button', { name: '登录' }))
      await waitFor(() => {
        expect(screen.getByRole('alert')).toHaveTextContent('45 秒后再试')
      })
    } finally {
      manager.dispose()
    }
  })

  test('VALIDATION_FAILED 按 detail.fields 将错误标注在对应输入框下', async () => {
    const user = userEvent.setup()
    stubAnonymousBoot()
    server.use(errorHandlers.login['422'])

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)

      await user.type(await screen.findByLabelText('账号'), 'bad-input')
      await user.type(screen.getByLabelText('密码'), 'SomePass#123')
      await user.click(screen.getByRole('button', { name: '登录' }))

      expect(await screen.findByText('请输入用户名或邮箱')).toBeInTheDocument()
      expect(screen.getByLabelText('账号')).toHaveAttribute('aria-invalid', 'true')
    } finally {
      manager.dispose()
    }
  })

  test('空提交触发 Orval Zod 简体中文校验，不发出登录请求', async () => {
    const user = userEvent.setup()
    let loginCalls = 0
    stubAnonymousBoot()
    server.use(
      http.post('*/api/v1/session/login', () => {
        loginCalls += 1
        return HttpResponse.json(responseExamples.login['200'], { status: 200 })
      }),
    )

    const { manager, router } = createIsolatedTestApp('/login')
    try {
      render(<RouterProvider router={router} />)
      await user.click(await screen.findByRole('button', { name: '登录' }))

      expect(await screen.findByText('请输入账号（用户名或邮箱）')).toBeInTheDocument()
      expect(screen.getByText('请输入密码')).toBeInTheDocument()
      expect(loginCalls).toBe(0)
    } finally {
      manager.dispose()
    }
  })

  test('展示并消费会话被撤销原因提示条', async () => {
    stubAnonymousBoot()
    const { store, manager, router } = createIsolatedTestApp('/login', {
      seedRevokedReason: '检测到异常刷新请求，当前会话已撤销，请重新登录',
    })

    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('检测到异常刷新请求，当前会话已撤销，请重新登录')).toBeInTheDocument()
      await waitFor(() => {
        expect(store.getState().revokedReasonMessage).toBeNull()
      })
    } finally {
      manager.dispose()
    }
  })

  test('浏览器不支持必需能力时，登录页展示中文提示并禁用提交', async () => {
    const originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks')
    Object.defineProperty(navigator, 'locks', { value: undefined, configurable: true })

    let loginRequests = 0
    server.use(
      http.post('*/api/v1/session/login', () => {
        loginRequests += 1
        return HttpResponse.json(responseExamples.login['200'], { status: 200 })
      }),
    )

    const manager: SessionManager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })

    try {
      const { QueryClientProvider } = await import('@tanstack/react-query')
      render(
        <QueryClientProvider client={manager.queryClient}>
          <LoginPage sessionManager={manager} />
        </QueryClientProvider>,
      )

      expect(screen.getByText('当前浏览器不支持，请切换受支持的现代浏览器')).toBeInTheDocument()
      expect(screen.getByText(/Web Locks/)).toBeInTheDocument()
      expect(screen.getByLabelText('账号')).toBeDisabled()
      expect(screen.getByLabelText('密码')).toBeDisabled()
      expect(screen.getByRole('button', { name: '登录' })).toBeDisabled()
      expect(loginRequests).toBe(0)
    } finally {
      manager.dispose()
      if (originalLocks) {
        Object.defineProperty(navigator, 'locks', originalLocks)
      } else {
        Reflect.deleteProperty(navigator, 'locks')
      }
    }
  })

  test.each([
    {
      label: '需首次强制改密 → /change-password',
      session: makeSession({ session_type: SessionType.pending_tenant, password_change_required: true }),
      expectedPath: '/change-password',
    },
    {
      label: '已是 platform 会话 → /platform/admins',
      session: makeSession({ session_type: SessionType.platform, password_change_required: false }),
      expectedPath: '/platform/admins',
    },
    {
      label: 'pending_tenant 且无需改密 → /',
      session: makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: false,
        can_enter_platform: false,
      }),
      expectedPath: '/',
    },
  ])('已有有效会话访问 /login 自动跳走：$label', async ({ session, expectedPath }) => {
    stubAuthenticatedBoot(session)
    const { manager, router } = createIsolatedTestApp('/login')
    try {
      await router.load()
      expect(router.state.location.pathname).toBe(expectedPath)
    } finally {
      manager.dispose()
    }
  })
})

describe('首次强制改密页 /change-password', () => {
  test('字段严格与签定表一致，三类校验错误精准标注在对应输入框下', async () => {
    const user = userEvent.setup()
    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: true,
      }),
    )

    const { manager, router } = createIsolatedTestApp('/change-password')
    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('首次登录修改密码')).toBeInTheDocument()
      expect(screen.getByText(/10–128 位/)).toBeInTheDocument()

      const inputs = document.querySelectorAll('input')
      expect(inputs).toHaveLength(3)
      expect(inputs[0]?.getAttribute('name')).toBe('current_password')
      expect(inputs[1]?.getAttribute('name')).toBe('new_password')
      expect(inputs[2]?.getAttribute('name')).toBe('new_password_confirm')

      // 1) current_password 校验错误（使用契约样例 422）
      server.use(errorHandlers.changePassword['422'])
      await user.type(screen.getByLabelText('当前密码'), 'WrongCurrent#1')
      await user.type(screen.getByLabelText('新密码'), 'ValidNewPass#2026')
      await user.type(screen.getByLabelText('确认新密码'), 'ValidNewPass#2026')
      await user.click(screen.getByRole('button', { name: '确认修改密码' }))

      expect(await screen.findByText('当前密码错误')).toBeInTheDocument()
      expect(screen.getByLabelText('当前密码')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByLabelText('新密码')).not.toHaveAttribute('aria-invalid', 'true')

      // 2) new_password 与 new_password_confirm 同时报错，精准标注在各自输入框下
      server.use(
        http.post('*/api/v1/session/password', () =>
          HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '密码校验失败',
              detail: {
                fields: [
                  {
                    loc: ['body', 'new_password'],
                    code: 'password_contains_username',
                    message: '新密码不能包含用户名',
                  },
                  {
                    loc: ['body', 'new_password_confirm'],
                    code: 'password_confirm_mismatch',
                    message: '两次输入的新密码不一致',
                  },
                ],
              },
            },
            { status: 422 },
          ),
        ),
      )

      await user.click(screen.getByRole('button', { name: '确认修改密码' }))

      expect(await screen.findByText('新密码不能包含用户名')).toBeInTheDocument()
      expect(screen.getByText('两次输入的新密码不一致')).toBeInTheDocument()
      expect(screen.getByLabelText('新密码')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByLabelText('确认新密码')).toHaveAttribute('aria-invalid', 'true')
    } finally {
      manager.dispose()
    }
  })

  test('改密成功后调用会话切换并进入 /（无需重新登录），且 can_enter_platform=true 自动进入平台管理工作区', async () => {
    const user = userEvent.setup()
    let phase: 'before_change' | 'after_change' | 'entered_platform' = 'before_change'

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () => {
        if (phase === 'before_change') {
          return HttpResponse.json(
            makeSession({
              session_type: SessionType.pending_tenant,
              session_version: 1,
              password_change_required: true,
              can_enter_platform: true,
            }),
            { status: 200 },
          )
        }
        if (phase === 'after_change') {
          return HttpResponse.json(
            makeSession({
              session_type: SessionType.pending_tenant,
              session_version: 2,
              password_change_required: false,
              can_enter_platform: true,
            }),
            { status: 200 },
          )
        }
        return HttpResponse.json(
          makeSession({
            session_type: SessionType.platform,
            session_version: 3,
            password_change_required: false,
            can_enter_platform: true,
          }),
          { status: 200 },
        )
      }),
      http.post('*/api/v1/session/password', () => {
        phase = 'after_change'
        return HttpResponse.json(responseExamples.changePassword['200'], { status: 200 })
      }),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/session/platform', () => {
        phase = 'entered_platform'
        return HttpResponse.json(responseExamples.enterPlatform['200'], { status: 200 })
      }),
    )

    const { store, manager, router } = createIsolatedTestApp('/change-password')
    try {
      render(<RouterProvider router={router} />)

      await user.type(await screen.findByLabelText('当前密码'), 'InitPassword#2026')
      await user.type(screen.getByLabelText('新密码'), 'BrandNewPass#2026')
      await user.type(screen.getByLabelText('确认新密码'), 'BrandNewPass#2026')
      await user.click(screen.getByRole('button', { name: '确认修改密码' }))

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/platform/admins')
      })
      expect(store.getState().session?.session_type).toBe(SessionType.platform)
      expect(store.getState().session?.password_change_required).toBe(false)
    } finally {
      manager.dispose()
    }
  })

  test('点击“退出登录”调用退出接口并跳回 /login', async () => {
    const user = userEvent.setup()
    let logoutCalled = 0
    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: true,
      }),
    )
    server.use(
      http.post('*/api/v1/session/logout', () => {
        logoutCalled += 1
        return new HttpResponse(null, { status: 204 })
      }),
    )

    const { manager, router } = createIsolatedTestApp('/change-password')
    try {
      render(<RouterProvider router={router} />)
      await user.click(await screen.findByRole('button', { name: '退出登录' }))

      expect(await screen.findByText('账号登录')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/login')
      expect(logoutCalled).toBe(1)
    } finally {
      manager.dispose()
    }
  })

  test('需改密用户直接访问 / 或 /platform 均被带回 /change-password；无需改密用户访问 /change-password 被带回 /', async () => {
    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: true,
      }),
    )

    const appLanding = createIsolatedTestApp('/')
    try {
      await appLanding.router.load()
      expect(appLanding.router.state.location.pathname).toBe('/change-password')
    } finally {
      appLanding.manager.dispose()
    }

    const appPlatform = createIsolatedTestApp('/platform')
    try {
      await appPlatform.router.load()
      expect(appPlatform.router.state.location.pathname).toBe('/change-password')
    } finally {
      appPlatform.manager.dispose()
    }

    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: false,
        can_enter_platform: false,
      }),
    )

    const appNotRequired = createIsolatedTestApp('/change-password')
    try {
      await appNotRequired.router.load()
      expect(appNotRequired.router.state.location.pathname).toBe('/')
    } finally {
      appNotRequired.manager.dispose()
    }
  })
})

describe('工作区落地页 /（Q6 签定结论）', () => {
  test('can_enter_platform=true 自动调用一次 enterPlatform 并进入 /platform/admins', async () => {
    let enterPlatformCalls = 0
    let entered = false

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeSession({
            session_type: entered ? SessionType.platform : SessionType.pending_tenant,
            session_version: entered ? 3 : 2,
            password_change_required: false,
            can_enter_platform: true,
          }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/session/platform', () => {
        enterPlatformCalls += 1
        entered = true
        return HttpResponse.json(responseExamples.enterPlatform['200'], { status: 200 })
      }),
    )

    const { store, manager, router } = createIsolatedTestApp('/')
    try {
      render(<RouterProvider router={router} />)

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/platform/admins')
      })
      expect(enterPlatformCalls).toBe(1)
      expect(store.getState().session?.session_type).toBe(SessionType.platform)
    } finally {
      manager.dispose()
    }
  })

  test('can_enter_platform=true 但 enterPlatform 失败时展示中文错误与重试/退出按钮，重试后成功进入', async () => {
    const user = userEvent.setup()
    let attempt = 0
    let entered = false

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeSession({
            session_type: entered ? SessionType.platform : SessionType.pending_tenant,
            session_version: entered ? 3 : 2,
            password_change_required: false,
            can_enter_platform: true,
          }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/session/platform', () => {
        attempt += 1
        if (attempt === 1) {
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: '服务端异常', detail: null },
            { status: 500 },
          )
        }
        entered = true
        return HttpResponse.json(responseExamples.enterPlatform['200'], { status: 200 })
      }),
    )

    const { manager, router } = createIsolatedTestApp('/')
    try {
      render(<RouterProvider router={router} />)

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('进入平台管理工作区失败，请重试')
      expect(screen.getByRole('button', { name: '退出登录' })).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '重试' }))

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/platform/admins')
      })
      expect(attempt).toBe(2)
    } finally {
      manager.dispose()
    }
  })

  test('can_enter_platform=false 展示“当前账号没有可进入的工作区”及退出按钮，点击退出触发 logoutSession', async () => {
    const user = userEvent.setup()
    let enterPlatformCalls = 0
    let logoutCalls = 0

    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.pending_tenant,
        password_change_required: false,
        can_enter_platform: false,
      }),
    )
    server.use(
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/session/platform', () => {
        enterPlatformCalls += 1
        return HttpResponse.json(responseExamples.enterPlatform['200'], { status: 200 })
      }),
      http.post('*/api/v1/session/logout', () => {
        logoutCalls += 1
        return new HttpResponse(null, { status: 204 })
      }),
    )

    const { store, manager, router } = createIsolatedTestApp('/')
    try {
      render(<RouterProvider router={router} />)

      expect(await screen.findByText('当前账号没有可进入的工作区')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/select-tenant')
      expect(enterPlatformCalls).toBe(0)

      const main = screen.getByRole('main')
      await user.click(within(main).getByRole('button', { name: '退出登录' }))

      expect(await screen.findByText('账号登录')).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/login')
      expect(logoutCalls).toBe(1)
      expect(store.getState().session).toBeNull()
    } finally {
      manager.dispose()
    }
  })

  test('未登录访问 /change-password 重定向 /login；未登录访问 / 重定向 /login；已是 platform 会话访问 / 重定向 /platform/admins', async () => {
    stubAnonymousBoot()

    const anonChange = createIsolatedTestApp('/change-password')
    try {
      await anonChange.router.load()
      expect(anonChange.router.state.location.pathname).toBe('/login')
    } finally {
      anonChange.manager.dispose()
    }

    const anonLanding = createIsolatedTestApp('/')
    try {
      await anonLanding.router.load()
      expect(anonLanding.router.state.location.pathname).toBe('/login')
    } finally {
      anonLanding.manager.dispose()
    }

    stubAuthenticatedBoot(
      makeSession({
        session_type: SessionType.platform,
        password_change_required: false,
      }),
    )

    const platformLanding = createIsolatedTestApp('/')
    try {
      await platformLanding.router.load()
      expect(platformLanding.router.state.location.pathname).toBe('/platform/admins')
    } finally {
      platformLanding.manager.dispose()
    }
  })
})
