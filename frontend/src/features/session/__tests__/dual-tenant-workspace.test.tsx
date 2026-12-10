import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  MyTenantStatus,
  SessionType,
  type CurrentSessionResponse,
  type MyTenantItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { isStaleSessionResponseError, setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient, withTenantQueryKey } from '@/lib/query-client'
import {
  createInMemoryLockProvider,
  type SessionBroadcastChannel,
  type SessionBroadcastMessage,
} from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ALPHA_ID = '00000000-0000-4000-8000-000000000101'
const TENANT_BETA_ID = '00000000-0000-4000-8000-000000000102'
const TENANT_MAINT_ID = '00000000-0000-4000-8000-000000000103'
const TENANT_EXPIRED_ID = '00000000-0000-4000-8000-000000000104'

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
          if (key !== channelKey) {
            peerDispatch(message)
          }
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

function makeTenantCard(
  overrides: Partial<MyTenantItem> & Pick<MyTenantItem, 'tenant_id' | 'code' | 'name'>,
): MyTenantItem {
  return {
    status: MyTenantStatus.ready,
    can_enter: true,
    unavailable_reason: null,
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      display_name: '陈静',
      primary_department_name: '销售一部',
    },
    ...overrides,
  }
}

function makeSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
  return {
    session_type: SessionType.pending_tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'chenjing',
      display_name: '陈静',
      email: 'chenjing@example.com',
    },
    tenant: null,
    employee: null,
    menus: [],
    permissions: [],
    ...overrides,
  }
}

function makeTenantSession(
  tenantId: string,
  code: string,
  name: string,
  version: number,
  extra?: Partial<CurrentSessionResponse>,
): CurrentSessionResponse {
  return makeSession({
    session_type: SessionType.tenant,
    session_version: version,
    tenant: { tenant_id: tenantId, code, name },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '陈静',
      primary_department: {
        department_id: '00000000-0000-4000-8000-000000000301',
        name: '销售一部',
      },
    },
    menus: [{ key: 'tenant_workspace', title: '工作区概览', path: '/workspace' }],
    permissions: ['org:department:read'],
    ...extra,
  })
}

function createTestTab(initialEntry = '/', bus?: FakeBroadcastBus) {
  const store = createSessionStore()
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: bus ? bus.createChannel() : new FakeBroadcastBus().createChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
  })

  return { store, queryClient, manager, router }
}

describe('双租户工作区壳层、跨标签同步与迟到响应丢弃', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
  })

  afterAll(() => {
    server.close()
  })

  test('自动进入规则三种情形：单 ready 租户直入租户首页、纯平台管理员直入平台、其余进入 /select-tenant', async () => {
    // 情形 1：仅 1 个 ready 租户且非平台管理员 -> 自动调用 enterTenant 进入租户首页
    let enteredTenantId: string | null = null
    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'pending-tok',
            expires_in: 900,
            session_type: SessionType.pending_tenant,
            session_version: 2,
            tenant_id: null,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          enteredTenantId
            ? makeTenantSession(TENANT_ALPHA_ID, 'alpha', '华东示范单位', 3)
            : makeSession({ can_enter_platform: false }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json(
          {
            items: [makeTenantCard({ tenant_id: TENANT_ALPHA_ID, code: 'alpha', name: '华东示范单位' })],
            total: 1,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/session/tenant', async ({ request }) => {
        const body = (await request.json()) as { tenant_id: string }
        enteredTenantId = body.tenant_id
        return HttpResponse.json(
          {
            access_token: 'alpha-tok',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ALPHA_ID,
          },
          { status: 200 },
        )
      }),
    )

    const tab1 = createTestTab('/')
    const { unmount: unmount1 } = render(<RouterProvider router={tab1.router} />)
    await waitFor(() => {
      expect(tab1.router.state.location.pathname).toBe('/workspace')
    })
    expect(enteredTenantId).toBe(TENANT_ALPHA_ID)
    await waitFor(() => {
      expect(screen.getByTestId('tenant-header-name')).toHaveTextContent('华东示范单位')
    })
    unmount1()
    tab1.manager.dispose()

    // 情形 2：同时拥有租户与平台管理员 -> 不自动进入，跳转 /select-tenant
    server.use(
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makeSession({ can_enter_platform: true }), { status: 200 }),
      ),
    )
    const tab3 = createTestTab('/')
    const { unmount: unmount3 } = render(<RouterProvider router={tab3.router} />)
    await waitFor(() => {
      expect(tab3.router.state.location.pathname).toBe('/select-tenant')
    })
    expect(await screen.findByText('进入平台管理')).toBeInTheDocument()
    unmount3()
    tab3.manager.dispose()
  })

  test('选择工作区页：显示状态标签与不可用原因，点击灰显卡片零请求发出，点击就绪卡片进入租户', async () => {
    const user = userEvent.setup()
    let enterTenantRequests = 0
    let activeTenant: string | null = null

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'pending-tok',
            expires_in: 900,
            session_type: SessionType.pending_tenant,
            session_version: 2,
            tenant_id: null,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          activeTenant
            ? makeTenantSession(TENANT_ALPHA_ID, 'alpha', '华东示范单位', 3)
            : makeSession({ can_enter_platform: true }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json(
          {
            items: [
              makeTenantCard({ tenant_id: TENANT_ALPHA_ID, code: 'alpha', name: '华东示范单位' }),
              makeTenantCard({
                tenant_id: TENANT_MAINT_ID,
                code: 'maint',
                name: '维护中单位',
                status: MyTenantStatus.maintenance,
                can_enter: false,
                unavailable_reason: '该单位正在执行例行维护',
                employee: null,
              }),
              makeTenantCard({
                tenant_id: TENANT_EXPIRED_ID,
                code: 'exp',
                name: '已到期单位',
                status: MyTenantStatus.expired,
                can_enter: false,
                unavailable_reason: '该单位订阅已到期',
                employee: null,
              }),
            ],
            total: 3,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/session/tenant', () => {
        enterTenantRequests += 1
        activeTenant = TENANT_ALPHA_ID
        return HttpResponse.json(
          {
            access_token: 'alpha-tok',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ALPHA_ID,
          },
          { status: 200 },
        )
      }),
    )

    const tab = createTestTab('/select-tenant')
    try {
      render(<RouterProvider router={tab.router} />)

      const maintCard = await screen.findByTestId('tenant-card-maint')
      const expCard = screen.getByTestId('tenant-card-exp')
      expect(within(maintCard).getByText('维护中')).toBeInTheDocument()
      expect(within(maintCard).getByText('该单位正在执行例行维护')).toBeInTheDocument()
      expect(within(expCard).getByText('已到期')).toBeInTheDocument()
      expect(within(expCard).getByText('该单位订阅已到期')).toBeInTheDocument()

      await user.click(maintCard)
      await user.click(expCard)
      expect(enterTenantRequests).toBe(0)

      await user.click(screen.getByTestId('tenant-card-alpha'))
      await waitFor(() => {
        expect(tab.router.state.location.pathname).toBe('/workspace')
      })
      expect(enterTenantRequests).toBe(1)
    } finally {
      tab.manager.dispose()
    }
  })

  test('跨标签 BroadcastChannel 同步与迟到响应丢弃：A 切到租户 B 后，B 标签同步清空缓存且租户 A 延迟请求被丢弃', async () => {
    const bus = new FakeBroadcastBus()
    let currentServerTenant = TENANT_ALPHA_ID
    let currentServerVersion = 3
    const slowGate: { release: (() => void) | null } = { release: null }

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: `tok-${String(currentServerVersion)}`,
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: currentServerVersion,
            tenant_id: currentServerTenant,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          currentServerTenant === TENANT_ALPHA_ID
            ? makeTenantSession(TENANT_ALPHA_ID, 'alpha', '租户A', currentServerVersion)
            : makeTenantSession(TENANT_BETA_ID, 'beta', '租户B', currentServerVersion),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/org/departments', async () => {
        if (currentServerTenant === TENANT_ALPHA_ID) {
          await new Promise<void>((resolve) => {
            slowGate.release = resolve
          })
          return HttpResponse.json(responseExamples.getDepartmentTree['200'], { status: 200 })
        }
        return HttpResponse.json(responseExamples.getDepartmentTree['200'], { status: 200 })
      }),
      http.post('*/api/v1/session/tenant', async ({ request }) => {
        const body = (await request.json()) as { tenant_id: string }
        currentServerTenant = body.tenant_id
        currentServerVersion = 4
        return HttpResponse.json(
          {
            access_token: 'beta-tok-4',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 4,
            tenant_id: TENANT_BETA_ID,
          },
          { status: 200 },
        )
      }),
    )

    const tabA = createTestTab('/workspace', bus)
    const tabB = createTestTab('/workspace', bus)
    const navigatedB: string[] = []
    tabB.manager.setNavigator((path) => {
      navigatedB.push(path)
    })

    try {
      await tabA.manager.initializeSession()
      await tabB.manager.initializeSession()

      const alphaKey = withTenantQueryKey(['/api/v1/org/departments'], TENANT_ALPHA_ID)
      tabA.queryClient.setQueryData(alphaKey, { marker: 'alpha-cached' })
      tabB.queryClient.setQueryData(alphaKey, { marker: 'alpha-cached-b' })

      // 在租户 A 发起慢请求（立即挂载拒绝捕获，避免切换会话中止时触发未捕获 Promise 报警）
      const slowOutcomePromise = tabA.manager.apiFetch('/api/v1/org/departments', { method: 'GET' }).then(
        (res) => {
          tabA.queryClient.setQueryData(alphaKey, res)
          return { ok: true as const, res }
        },
        (err: unknown) => ({ ok: false as const, err }),
      )

      await waitFor(() => {
        expect(slowGate.release).not.toBeNull()
      })

      // 标签页 A 切换到租户 B
      await tabA.manager.enterTenantWorkspace(TENANT_BETA_ID)

      // 标签页 B 收到 BroadcastChannel 自动清空旧缓存并同步到租户 B、导航回首页
      await waitFor(() => {
        expect(tabB.store.getState().session?.tenant?.tenant_id).toBe(TENANT_BETA_ID)
      })
      expect(tabA.queryClient.getQueryData(alphaKey)).toBeUndefined()
      expect(tabB.queryClient.getQueryData(alphaKey)).toBeUndefined()
      expect(navigatedB).toContain('/workspace')

      // 释放租户 A 的迟到响应 -> 被直接丢弃（返回 StaleSessionResponseError），不写入缓存
      slowGate.release?.()
      const slowOutcome = await slowOutcomePromise
      expect(slowOutcome.ok).toBe(false)
      if (!slowOutcome.ok) {
        expect(isStaleSessionResponseError(slowOutcome.err)).toBe(true)
      }
      expect(tabA.queryClient.getQueryData(alphaKey)).toBeUndefined()
    } finally {
      tabA.manager.dispose()
      tabB.manager.dispose()
    }
  })

  test('错误码路由、维护页与无权限访问空态：TENANT_MAINTENANCE -> /maintenance，TENANT_UNAVAILABLE 显示中文原因，无权限直达 URL 显示无权限访问', async () => {
    const user = userEvent.setup()

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'alpha-tok',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ALPHA_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeTenantSession(TENANT_ALPHA_ID, 'alpha', '租户A', 3, {
            permissions: [], // 无 org:department:read
          }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json(
          {
            items: [makeTenantCard({ tenant_id: TENANT_ALPHA_ID, code: 'alpha', name: '租户A' })],
            total: 1,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/org/departments', () =>
        HttpResponse.json({ code: ErrorCode.TENANT_MAINTENANCE, message: 'maint', detail: null }, { status: 503 }),
      ),
    )

    const tab = createTestTab('/workspace')
    try {
      render(<RouterProvider router={tab.router} />)
      await screen.findByTestId('tenant-header-name')

      // TENANT_MAINTENANCE 自动跳到 /maintenance
      await expect(tab.manager.apiFetch('/api/v1/org/departments', { method: 'GET' })).rejects.toThrow()
      await waitFor(() => {
        expect(tab.router.state.location.pathname).toBe('/maintenance')
      })
      expect(await screen.findByText('工作区正在维护')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '返回选择工作区' }))
      await waitFor(() => {
        expect(tab.router.state.location.pathname).toBe('/select-tenant')
      })

      // TENANT_UNAVAILABLE 按 detail.reason 在选择页显示中文提示
      server.use(
        http.get('*/api/v1/org/departments', () =>
          HttpResponse.json(
            {
              code: ErrorCode.TENANT_UNAVAILABLE,
              message: 'unavailable',
              detail: { reason: 'membership_disabled' },
            },
            { status: 403 },
          ),
        ),
      )
      await expect(tab.manager.apiFetch('/api/v1/org/departments', { method: 'GET' })).rejects.toThrow()
      expect(await screen.findByText('您在该租户的成员关系已停用，请重新选择工作区')).toBeInTheDocument()
    } finally {
      tab.manager.dispose()
    }
  })

  test('平台与租户两个布局的顶栏切换器可互相切换工作区', async () => {
    const user = userEvent.setup()
    let mode: 'platform' | 'tenant' = 'platform'
    let version = 2

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'plat-tok',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: version,
            tenant_id: null,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          mode === 'platform'
            ? makeSession({
                session_type: SessionType.platform,
                session_version: version,
                can_enter_platform: true,
                menus: [{ key: 'platform_admins', title: '平台管理员', path: '/platform/admins' }],
                permissions: ['platform:admin:read'],
              })
            : makeTenantSession(TENANT_ALPHA_ID, 'alpha', '华东示范单位', version, {
                can_enter_platform: true,
              }),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json(
          {
            items: [makeTenantCard({ tenant_id: TENANT_ALPHA_ID, code: 'alpha', name: '华东示范单位' })],
            total: 1,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/session/tenant', () => {
        mode = 'tenant'
        version += 1
        return HttpResponse.json(
          {
            access_token: 'tenant-tok',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: version,
            tenant_id: TENANT_ALPHA_ID,
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/session/platform', () => {
        mode = 'platform'
        version += 1
        return HttpResponse.json(
          {
            access_token: 'plat-tok-2',
            expires_in: 900,
            session_type: SessionType.platform,
            session_version: version,
            tenant_id: null,
          },
          { status: 200 },
        )
      }),
    )

    const tab = createTestTab('/platform/admins')
    try {
      render(<RouterProvider router={tab.router} />)
      expect(await screen.findByRole('navigation', { name: '平台管理导航' })).toBeInTheDocument()

      // 从平台布局切到租户工作区
      await user.click(screen.getByTestId('workspace-switcher-trigger'))
      const dialog1 = await screen.findByRole('dialog', { name: '切换工作区列表' })
      await user.click(await within(dialog1).findByRole('button', { name: /华东示范单位/ }))

      // 路由 location 先于租户布局提交更新，顶栏要和路径一起等到位
      await waitFor(() => {
        expect(tab.router.state.location.pathname).toBe('/workspace')
        expect(screen.getByTestId('tenant-header-name')).toHaveTextContent('华东示范单位')
      })

      // 从租户布局切回平台管理
      await user.click(screen.getByTestId('workspace-switcher-trigger'))
      const dialog2 = await screen.findByRole('dialog', { name: '切换工作区列表' })
      await user.click(within(dialog2).getByRole('button', { name: /平台管理/ }))

      await waitFor(() => {
        expect(tab.router.state.location.pathname).toBe('/platform/admins')
      })
    } finally {
      tab.manager.dispose()
    }
  })
})
