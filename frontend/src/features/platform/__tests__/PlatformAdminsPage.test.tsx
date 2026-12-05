import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  PlatformAdminStatus,
  SessionType,
  type CurrentSessionResponse,
  type PlatformAdminListItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { formatDateTime } from '@/lib/format'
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

const ADMIN_ALPHA: PlatformAdminListItem = {
  account_id: '00000000-0000-4000-8000-000000000001',
  username: 'admin',
  display_name: '平台管理员',
  email: 'admin@example.com',
  status: PlatformAdminStatus.enabled,
  last_login_at: '2026-12-04T08:30:00Z',
}

const ADMIN_BETA: PlatformAdminListItem = {
  account_id: '00000000-0000-4000-8000-000000000002',
  username: 'ops_admin',
  display_name: '运维管理员',
  email: 'ops@example.com',
  status: PlatformAdminStatus.disabled,
  last_login_at: null,
}

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: ADMIN_ALPHA.account_id,
      username: ADMIN_ALPHA.username,
      display_name: ADMIN_ALPHA.display_name,
      email: ADMIN_ALPHA.email,
    },
    menus: [{ key: 'platform_admins', title: '平台管理员', path: '/platform/admins' }],
    permissions,
  }
}

const ALL_ADMIN_PERMISSIONS = [
  'platform:admin:read',
  'platform:admin:reset_password',
  'platform:admin:force_logout',
  'platform:admin:update_status',
]

function mountPlatformAdminsApp(initialUrl = '/platform/admins', permissions = ALL_ADMIN_PERMISSIONS) {
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(makePlatformSession(permissions), { status: 200 })),
  )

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
    history: createMemoryHistory({ initialEntries: [initialUrl] }),
  })

  render(<RouterProvider router={router} />)
  return { manager, router }
}

describe('PlatformAdminsPage 平台管理员管理页', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    vi.restoreAllMocks()
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('精确渲染签定 6 列、zh-CN 日期时间格式、空值文案与语义状态标签，不渲染未签定搜索筛选控件', async () => {
    server.use(
      http.get('*/api/v1/platform/admins', () =>
        HttpResponse.json(
          {
            items: [ADMIN_ALPHA, ADMIN_BETA],
            total: 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    const { manager } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      const headers = within(table).getAllByRole('columnheader')
      expect(headers.map((header) => header.textContent.trim())).toEqual([
        '账号',
        '姓名',
        '邮箱',
        '状态',
        '最后登录时间',
        '操作',
      ])

      // 不包含未签定的搜索输入框
      expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()
      expect(screen.queryByRole('textbox')).not.toBeInTheDocument()

      const alphaRow = within(table).getByRole('row', { name: 'admin' })
      expect(within(alphaRow).getByText('admin')).toBeInTheDocument()
      expect(within(alphaRow).getByText('平台管理员')).toBeInTheDocument()
      expect(within(alphaRow).getByText('admin@example.com')).toBeInTheDocument()
      expect(within(alphaRow).getByText('启用')).toBeInTheDocument()
      expect(within(alphaRow).getByText('2026-12-04 16:30:00')).toBeInTheDocument()
      expect(within(alphaRow).getByText(formatDateTime('2026-12-04T08:30:00Z'))).toBeInTheDocument()
      expect(within(alphaRow).getByRole('button', { name: '重置密码' })).toBeInTheDocument()
      expect(within(alphaRow).getByRole('button', { name: '强制下线' })).toBeInTheDocument()
      expect(within(alphaRow).getByRole('button', { name: '禁用' })).toBeInTheDocument()

      const betaRow = within(table).getByRole('row', { name: 'ops_admin' })
      expect(within(betaRow).getByText('ops_admin')).toBeInTheDocument()
      expect(within(betaRow).getByText('运维管理员')).toBeInTheDocument()
      expect(within(betaRow).getByText('ops@example.com')).toBeInTheDocument()
      expect(within(betaRow).getByText('禁用')).toBeInTheDocument()
      expect(within(betaRow).getByText('从未登录')).toBeInTheDocument()
      expect(within(betaRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('加载态、空状态与错误态均显示中文文案，错误态点击重试可恢复列表', async () => {
    const user = userEvent.setup()
    let requestIndex = 0
    let resolveLoading: (() => void) | null = null

    server.use(
      http.get('*/api/v1/platform/admins', async () => {
        requestIndex += 1
        if (requestIndex === 1) {
          await new Promise<void>((resolve) => {
            resolveLoading = resolve
          })
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: 'raw backend error should be ignored', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }, { status: 200 })
      }),
    )

    const { manager } = mountPlatformAdminsApp()

    try {
      // 1. 加载态
      expect(await screen.findByText('正在加载平台管理员列表…')).toBeInTheDocument()
      await waitFor(() => {
        expect(resolveLoading).not.toBeNull()
      })

      // 2. 错误态（不直接透传后端原始 message，提供中文提示与重试按钮）
      act(() => {
        resolveLoading?.()
      })
      expect(await screen.findByText('服务暂时异常，请稍后点击重试')).toBeInTheDocument()
      expect(screen.queryByText('raw backend error should be ignored')).not.toBeInTheDocument()

      // 3. 点击重试后进入空状态
      await user.click(screen.getByRole('button', { name: '重试' }))
      expect(await screen.findByText('暂无平台管理员数据')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('URL 分页参数与请求同步：初始读取 page/page_size，翻页后同步更新 URL 并重新请求', async () => {
    const user = userEvent.setup()
    const capturedQueries: Array<{ page: string | null; pageSize: string | null }> = []

    server.use(
      http.get('*/api/v1/platform/admins', ({ request }) => {
        const url = new URL(request.url)
        const reqPage = Number(url.searchParams.get('page') ?? '1')
        const reqPageSize = Number(url.searchParams.get('page_size') ?? '20')
        capturedQueries.push({
          page: url.searchParams.get('page'),
          pageSize: url.searchParams.get('page_size'),
        })
        return HttpResponse.json(
          {
            items: [reqPage === 1 ? ADMIN_ALPHA : ADMIN_BETA],
            total: 25,
            page: reqPage,
            page_size: reqPageSize,
          },
          { status: 200 },
        )
      }),
    )

    const { manager, router } = mountPlatformAdminsApp('/platform/admins?page=1&page_size=10')

    try {
      await screen.findByText('admin@example.com')
      expect(capturedQueries[0]).toEqual({ page: '1', pageSize: '10' })
      expect(router.state.location.search).toEqual({ page: 1, page_size: 10 })

      await user.click(screen.getByRole('button', { name: '下一页' }))

      await screen.findByText('ops@example.com')
      expect(router.state.location.search).toEqual({ page: 2, page_size: 10 })
      expect(capturedQueries.at(-1)).toEqual({ page: '2', pageSize: '10' })
    } finally {
      manager.dispose()
    }
  })

  test('<Can permission> 权限控制：缺少对应权限码时不渲染对应操作按钮', async () => {
    server.use(
      http.get('*/api/v1/platform/admins', () =>
        HttpResponse.json(
          {
            items: [ADMIN_ALPHA],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    // 仅授予查看与强制下线权限，不含重置密码与启禁用权限
    const { manager } = mountPlatformAdminsApp('/platform/admins', [
      'platform:admin:read',
      'platform:admin:force_logout',
    ])

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      const row = within(table).getByRole('row', { name: 'admin' })

      expect(within(row).getByRole('button', { name: '强制下线' })).toBeInTheDocument()
      expect(within(row).queryByRole('button', { name: '重置密码' })).not.toBeInTheDocument()
      expect(within(row).queryByRole('button', { name: '禁用' })).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('重置其他管理员密码：取消不发请求；确认后一次性展示临时密码、支持复制、刷新列表且关闭后停留在管理页', async () => {
    const user = userEvent.setup()
    const writeTextMock = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: writeTextMock },
      configurable: true,
    })

    let resetCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        return HttpResponse.json(
          { items: [ADMIN_ALPHA, ADMIN_BETA], total: 2, page: 1, page_size: 20 },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/admins/:account_id/reset-password', () => {
        resetCalls += 1
        return HttpResponse.json(responseExamples.resetPlatformAdminPassword['200'], { status: 200 })
      }),
    )

    const { manager, router } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      expect(listCalls).toBe(1)

      const betaRow = within(table).getByRole('row', { name: 'ops_admin' })

      // 点击重置密码 → 弹出确认对话框 → 点击取消不发请求
      await user.click(within(betaRow).getByRole('button', { name: '重置密码' }))
      const confirmDialog = await screen.findByRole('alertdialog')
      expect(within(confirmDialog).getByText('确认重置密码')).toBeInTheDocument()
      await user.click(within(confirmDialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(resetCalls).toBe(0)

      // 再次点击重置密码 → 确认执行（目标为其他管理员 ops_admin）
      await user.click(within(betaRow).getByRole('button', { name: '重置密码' }))
      const secondConfirm = await screen.findByRole('alertdialog')
      await user.click(within(secondConfirm).getByRole('button', { name: '确认重置' }))

      // 一次性临时密码弹窗出现并刷新列表
      const tempDialog = await screen.findByRole('dialog')
      expect(within(tempDialog).getByText('临时密码已生成')).toBeInTheDocument()
      expect(within(tempDialog).getByText('临时密码仅显示这一次，关闭后无法再次查看')).toBeInTheDocument()
      expect(within(tempDialog).getByTestId('temporary-password-value')).toHaveTextContent('Temp#Sample92Km!')
      expect(resetCalls).toBe(1)
      await waitFor(() => {
        expect(listCalls).toBe(2)
      })

      // 点击复制密码
      await user.click(within(tempDialog).getByRole('button', { name: '复制密码' }))
      expect(writeTextMock).toHaveBeenCalledWith('Temp#Sample92Km!')
      expect(await within(tempDialog).findByRole('button', { name: '已复制' })).toBeInTheDocument()

      // 关闭弹窗后，临时密码从 DOM 彻底消失且仍停留在 /platform/admins 不退出登录
      await user.click(within(tempDialog).getByRole('button', { name: '我已保存，关闭' }))
      await waitFor(() => {
        expect(screen.queryByTestId('temporary-password-value')).not.toBeInTheDocument()
        expect(screen.queryByText('Temp#Sample92Km!')).not.toBeInTheDocument()
      })
      expect(router.state.location.pathname).toBe('/platform/admins')
      expect(sessionStore.getState().session?.account.account_id).toBe(ADMIN_ALPHA.account_id)
    } finally {
      manager.dispose()
    }
  })

  test('重置本人密码（Q5 自操作）：POST 期间与弹窗展示期间发生 visibilitychange 与 offline→online 均不触发列表刷新，关闭后清状态跳 /login', async () => {
    const user = userEvent.setup()
    const writeTextMock = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: writeTextMock },
      configurable: true,
    })

    const originalVisibilityDescriptor = Object.getOwnPropertyDescriptor(document, 'visibilityState')
    const setVisibilityState = (state: DocumentVisibilityState) => {
      Object.defineProperty(document, 'visibilityState', {
        value: state,
        configurable: true,
      })
      document.dispatchEvent(new Event('visibilitychange'))
    }
    const triggerFocusAndReconnect = () => {
      act(() => {
        setVisibilityState('hidden')
        setVisibilityState('visible')
        window.dispatchEvent(new Event('offline'))
        window.dispatchEvent(new Event('online'))
      })
    }

    let listCalls = 0
    let sessionRevoked = false
    let resolveResetPost: (() => void) | null = null
    let resetPostStarted = false

    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        if (sessionRevoked) {
          return HttpResponse.json(
            { code: ErrorCode.AUTH_SESSION_REVOKED, message: '当前会话已失效，请重新登录', detail: null },
            { status: 401 },
          )
        }
        return HttpResponse.json({ items: [ADMIN_ALPHA], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.post('*/api/v1/platform/admins/:account_id/reset-password', async () => {
        resetPostStarted = true
        sessionRevoked = true
        await new Promise<void>((resolve) => {
          resolveResetPost = resolve
        })
        return HttpResponse.json(responseExamples.resetPlatformAdminPassword['200'], { status: 200 })
      }),
    )

    const { manager, router } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      expect(listCalls).toBe(1)

      const selfRow = within(table).getByRole('row', { name: 'admin' })
      await user.click(within(selfRow).getByRole('button', { name: '重置密码' }))
      const confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认重置' }))

      await waitFor(() => {
        expect(resetPostStarted).toBe(true)
      })

      // 自重置 POST 在途期间触发真实 visibilitychange（hidden→visible）与 offline→online：不会触发任何列表 GET
      triggerFocusAndReconnect()
      await act(async () => {
        await Promise.resolve()
      })
      expect(listCalls).toBe(1)
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 完成自重置 POST，展示一次性临时密码弹窗
      act(() => {
        resolveResetPost?.()
      })
      const tempDialog = await screen.findByRole('dialog')
      expect(within(tempDialog).getByTestId('temporary-password-value')).toHaveTextContent('Temp#Sample92Km!')
      expect(listCalls).toBe(1)
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 弹窗展示期间再次触发真实 visibilitychange 与 offline→online：临时密码持续可见、不发请求、不跳 /login
      triggerFocusAndReconnect()
      await act(async () => {
        await Promise.resolve()
      })
      expect(within(tempDialog).getByTestId('temporary-password-value')).toHaveTextContent('Temp#Sample92Km!')
      expect(listCalls).toBe(1)
      expect(router.state.location.pathname).toBe('/platform/admins')

      await user.click(within(tempDialog).getByRole('button', { name: '复制密码' }))
      expect(writeTextMock).toHaveBeenCalledWith('Temp#Sample92Km!')

      // 用户主动点击“我已保存，关闭”后：临时密码清空、会话清理并跳转 /login 且不发额外列表请求
      await user.click(within(tempDialog).getByRole('button', { name: '我已保存，关闭' }))
      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/login')
      })
      expect(screen.queryByTestId('temporary-password-value')).not.toBeInTheDocument()
      expect(screen.queryByText('Temp#Sample92Km!')).not.toBeInTheDocument()
      expect(sessionStore.getState().session).toBeNull()
      expect(sessionStore.getState().accessToken).toBeNull()
      expect(await screen.findByText('您的密码已重置，请使用临时密码重新登录并修改密码')).toBeInTheDocument()
      expect(listCalls).toBe(1)
    } finally {
      if (originalVisibilityDescriptor) {
        Object.defineProperty(document, 'visibilityState', originalVisibilityDescriptor)
      } else {
        Reflect.deleteProperty(document, 'visibilityState')
      }
      manager.dispose()
    }
  })

  test('重置本人密码前存在在途列表 GET：POST 前主动 cancel/abort 在途请求，迟到 401 不会提前销毁临时密码弹窗；若 POST 失败则恢复刷新能力', async () => {
    const user = userEvent.setup()
    const timeline: string[] = []
    let listCalls = 0
    let resolveInFlightGet: (() => void) | null = null
    let inFlightGetStarted = false
    let inFlightAborted = false
    let shouldFailResetPost = true

    server.use(
      http.get('*/api/v1/platform/admins', async ({ request }) => {
        listCalls += 1
        if (listCalls === 1) {
          return HttpResponse.json({ items: [ADMIN_ALPHA], total: 1, page: 1, page_size: 20 }, { status: 200 })
        }
        if (listCalls === 2) {
          inFlightGetStarted = true
          request.signal.addEventListener('abort', () => {
            inFlightAborted = true
            timeline.push('in_flight_aborted')
          })
          await new Promise<void>((resolve) => {
            resolveInFlightGet = resolve
            request.signal.addEventListener('abort', () => {
              resolve()
            })
          })
          // 即使底层返回迟到 401，也已因 signal 中止而不会触发跳 /login
          return HttpResponse.json(
            { code: ErrorCode.AUTH_SESSION_REVOKED, message: '当前会话已失效，请重新登录', detail: null },
            { status: 401 },
          )
        }
        return HttpResponse.json({ items: [ADMIN_ALPHA], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.post('*/api/v1/platform/admins/:account_id/reset-password', () => {
        timeline.push('reset_post_started')
        if (shouldFailResetPost) {
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: 'server error', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json(responseExamples.resetPlatformAdminPassword['200'], { status: 200 })
      }),
    )

    const { manager, router } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      expect(listCalls).toBe(1)

      // 先测试 POST 失败分支：恢复自重置保护态，页面仍可正常刷新
      const selfRow = within(table).getByRole('row', { name: 'admin' })
      await user.click(within(selfRow).getByRole('button', { name: '重置密码' }))
      let confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认重置' }))
      expect(await screen.findByRole('alert')).toHaveTextContent('操作未能完成，请稍后重试')
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 点击刷新制造一个挂起的在途列表 GET（listCalls === 2）
      shouldFailResetPost = false
      timeline.length = 0
      await user.click(screen.getByRole('button', { name: '刷新' }))
      await waitFor(() => {
        expect(inFlightGetStarted).toBe(true)
      })
      expect(listCalls).toBe(2)

      // 在该 GET 仍处于在途状态时触发本人重置密码
      await user.click(within(selfRow).getByRole('button', { name: '重置密码' }))
      confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认重置' }))

      // 断言：在途列表 GET 先被 cancel/abort，随后才发出 POST，且弹窗持续展示临时密码不被踢回 /login
      const tempDialog = await screen.findByRole('dialog')
      expect(inFlightAborted).toBe(true)
      expect(timeline).toEqual(['in_flight_aborted', 'reset_post_started'])
      expect(within(tempDialog).getByTestId('temporary-password-value')).toHaveTextContent('Temp#Sample92Km!')
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 即使外部再手动触发迟到 resolve，弹窗仍然保持打开
      act(() => {
        resolveInFlightGet?.()
      })
      expect(within(tempDialog).getByTestId('temporary-password-value')).toHaveTextContent('Temp#Sample92Km!')
      expect(router.state.location.pathname).toBe('/platform/admins')

      // 用户主动点击“我已保存，关闭”才清空临时密码并跳转 /login
      await user.click(within(tempDialog).getByRole('button', { name: '我已保存，关闭' }))
      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/login')
      })
      expect(screen.queryByTestId('temporary-password-value')).not.toBeInTheDocument()
      expect(sessionStore.getState().session).toBeNull()
      expect(listCalls).toBe(2)
    } finally {
      manager.dispose()
    }
  })

  test('多管理员场景下对自己执行强制下线与禁用：干净清理本地会话并跳转 /login，不触发多余列表请求', async () => {
    const user = userEvent.setup()
    const enabledBeta: PlatformAdminListItem = { ...ADMIN_BETA, status: PlatformAdminStatus.enabled }

    // 1. 强制下线本人
    let listCalls = 0
    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        return HttpResponse.json(
          { items: [ADMIN_ALPHA, enabledBeta], total: 2, page: 1, page_size: 20 },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/admins/:account_id/force-logout', () => new HttpResponse(null, { status: 204 })),
    )

    const first = mountPlatformAdminsApp()
    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      const selfRow = within(table).getByRole('row', { name: 'admin' })
      await user.click(within(selfRow).getByRole('button', { name: '强制下线' }))
      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认强制下线' }))

      await waitFor(() => {
        expect(first.router.state.location.pathname).toBe('/login')
      })
      expect(sessionStore.getState().session).toBeNull()
      expect(listCalls).toBe(1)
    } finally {
      first.manager.dispose()
    }

    // 2. 禁用本人
    act(() => {
      sessionStore.getState().reset()
    })
    listCalls = 0
    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        return HttpResponse.json(
          { items: [ADMIN_ALPHA, enabledBeta], total: 2, page: 1, page_size: 20 },
          { status: 200 },
        )
      }),
      http.put('*/api/v1/platform/admins/:account_id/status', () =>
        HttpResponse.json({ ...ADMIN_ALPHA, status: PlatformAdminStatus.disabled }, { status: 200 }),
      ),
    )

    const second = mountPlatformAdminsApp()
    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      const selfRow = within(table).getByRole('row', { name: 'admin' })
      await user.click(within(selfRow).getByRole('button', { name: '禁用' }))
      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认禁用' }))

      await waitFor(() => {
        expect(second.router.state.location.pathname).toBe('/login')
      })
      expect(sessionStore.getState().session).toBeNull()
      expect(listCalls).toBe(1)
    } finally {
      second.manager.dispose()
    }
  })

  test('强制下线与启用/禁用其他管理员：均有确认对话框、取消不发请求、成功后提示并刷新列表', async () => {
    const user = userEvent.setup()
    let admins: PlatformAdminListItem[] = [ADMIN_ALPHA, ADMIN_BETA]
    let forceLogoutCalls = 0
    const statusUpdates: Array<{ accountId: string; status: string }> = []

    server.use(
      http.get('*/api/v1/platform/admins', () =>
        HttpResponse.json({ items: admins, total: admins.length, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.post('*/api/v1/platform/admins/:account_id/force-logout', () => {
        forceLogoutCalls += 1
        return new HttpResponse(null, { status: 204 })
      }),
      http.put('*/api/v1/platform/admins/:account_id/status', async ({ params, request }) => {
        const body = (await request.json()) as { status: PlatformAdminStatus }
        const accountId = String(params.account_id)
        statusUpdates.push({ accountId, status: body.status })
        admins = admins.map((item) => (item.account_id === accountId ? { ...item, status: body.status } : item))
        const updated = admins.find((item) => item.account_id === accountId) ?? ADMIN_ALPHA
        return HttpResponse.json(updated, { status: 200 })
      }),
    )

    const { manager } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      const betaRow = within(table).getByRole('row', { name: 'ops_admin' })

      // 强制下线：取消不发请求
      await user.click(within(betaRow).getByRole('button', { name: '强制下线' }))
      let dialog = await screen.findByRole('alertdialog')
      expect(within(dialog).getByRole('heading', { name: '确认强制下线' })).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(forceLogoutCalls).toBe(0)

      // 强制下线：确认成功
      await user.click(within(betaRow).getByRole('button', { name: '强制下线' }))
      dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认强制下线' }))
      expect(await screen.findByText('已强制管理员 运维管理员（ops_admin） 下线')).toBeInTheDocument()
      expect(forceLogoutCalls).toBe(1)

      // 启用被禁用的 ops_admin：取消不发请求 → 确认后刷新状态为启用
      await user.click(within(betaRow).getByRole('button', { name: '启用' }))
      dialog = await screen.findByRole('alertdialog')
      expect(within(dialog).getByText('确认启用平台管理员')).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(statusUpdates).toHaveLength(0)

      await user.click(within(betaRow).getByRole('button', { name: '启用' }))
      dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认启用' }))
      expect(await screen.findByText('已启用平台管理员 运维管理员（ops_admin）')).toBeInTheDocument()
      expect(statusUpdates).toEqual([{ accountId: ADMIN_BETA.account_id, status: PlatformAdminStatus.enabled }])
      await waitFor(() => {
        const refreshedBetaRow = within(table).getByRole('row', { name: 'ops_admin' })
        expect(within(refreshedBetaRow).getByRole('button', { name: '禁用' })).toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('错误码 LAST_PLATFORM_ADMIN：严格按 code 显示中文拒绝提示（不解析 message）且保持列表状态不变', async () => {
    const user = userEvent.setup()
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        return HttpResponse.json({ items: [ADMIN_ALPHA], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.put('*/api/v1/platform/admins/:account_id/status', () =>
        HttpResponse.json(
          {
            code: ErrorCode.LAST_PLATFORM_ADMIN,
            message: 'RAW_SERVER_MESSAGE_MUST_NOT_APPEAR',
            detail: null,
          },
          { status: 409 },
        ),
      ),
    )

    const { manager } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      expect(listCalls).toBe(1)

      const alphaRow = within(table).getByRole('row', { name: 'admin' })
      await user.click(within(alphaRow).getByRole('button', { name: '禁用' }))

      const dialog = await screen.findByRole('alertdialog')
      expect(within(dialog).getByText('确认禁用平台管理员')).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '确认禁用' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('系统至少需要保留 1 名可用平台管理员，无法执行该操作')
      expect(screen.queryByText('RAW_SERVER_MESSAGE_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      // 列表状态保持不变且不触发额外列表刷新
      expect(within(alphaRow).getByText('启用')).toBeInTheDocument()
      expect(within(alphaRow).getByRole('button', { name: '禁用' })).toBeInTheDocument()
      expect(listCalls).toBe(1)
    } finally {
      manager.dispose()
    }
  })

  test('错误码 NOT_FOUND：严格按 code 显示中文提示（不解析 message）并自动重新拉取列表', async () => {
    const user = userEvent.setup()
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/admins', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls === 1 ? [ADMIN_ALPHA, ADMIN_BETA] : [ADMIN_ALPHA],
            total: listCalls === 1 ? 2 : 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/admins/:account_id/force-logout', () =>
        HttpResponse.json(
          {
            code: ErrorCode.NOT_FOUND,
            message: 'RAW_NOT_FOUND_MESSAGE_MUST_NOT_APPEAR',
            detail: null,
          },
          { status: 404 },
        ),
      ),
    )

    const { manager } = mountPlatformAdminsApp()

    try {
      const table = await screen.findByRole('grid', { name: '平台管理员列表' })
      expect(listCalls).toBe(1)

      const betaRow = within(table).getByRole('row', { name: 'ops_admin' })
      await user.click(within(betaRow).getByRole('button', { name: '强制下线' }))

      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认强制下线' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('该平台管理员不存在或已被变更，已自动刷新列表')
      expect(screen.queryByText('RAW_NOT_FOUND_MESSAGE_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      // 自动重新拉取列表并移除已不存在的条目
      await waitFor(() => {
        expect(listCalls).toBe(2)
        expect(screen.queryByText('ops_admin')).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })
})
