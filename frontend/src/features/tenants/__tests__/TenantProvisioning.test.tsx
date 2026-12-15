import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  PlanStatus,
  ProvisioningStepKey,
  ProvisioningStepStatus,
  SessionType,
  TaskStatus,
  TenantDisplayStatus,
  type CurrentSessionResponse,
  type PlanListItem,
  type SseEvent,
  type TenantAdminCandidateItem,
  type TenantListItem,
  type TenantProvisioningResponse,
  type TenantProvisioningStepItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { PROVISIONING_FALLBACK_POLL_MS } from '@/features/tenants/constants'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { fillProDateTimePicker } from '@/test/pro-controls-helpers'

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

const ALL_TENANT_PERMISSIONS = [
  'platform:tenant:read',
  'platform:tenant:create',
  'platform:tenant:retry_provisioning',
  'platform:tenant:abandon',
  'platform:tenant:update_status',
  'platform:tenant:update_plan',
  'platform:tenant:update_expiry',
  'platform:plan:read',
]

const PLAN_BASIC: PlanListItem = {
  plan_id: '00000000-0000-4000-8000-000000000101',
  code: 'basic',
  name: '基础套餐',
  status: PlanStatus.enabled,
  permission_count: 10,
  quotas: {
    max_users: 200,
    storage_quota_gb: 10,
    max_concurrent_tasks: 5,
    ai_monthly_token_quota: 5_000_000,
    ai_requests_per_user_per_minute: 10,
    max_analysis_projects: 50,
    max_analysis_concurrent_runs: 6,
    max_analysis_schedules: 20,
    max_analysis_share_links: 20,
    analysis_history_retention_days: 90,
  },
  tenant_count: 2,
  updated_at: '2026-12-04T12:00:00Z',
}

const TENANT_PROVISIONING: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000202',
  code: 'beta',
  name: '贝塔研发中心',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.provisioning,
  schema_revision: null,
  provisioning: { completed_steps: 2, total_steps: 6 },
  expires_at: null,
  created_at: '2026-12-04T09:00:00Z',
}

const TENANT_FAILED: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000206',
  code: 'zeta',
  name: '泽塔实验租户',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.failed,
  schema_revision: null,
  provisioning: { completed_steps: 2, total_steps: 6 },
  expires_at: null,
  created_at: '2026-12-04T05:00:00Z',
}

const CANDIDATE_ZHANG: TenantAdminCandidateItem = {
  account_id: '00000000-0000-4000-8000-000000000301',
  username: 'alpha_admin',
  display_name: '张明',
  email: 'alpha_admin@example.com',
}

const CANDIDATE_LI: TenantAdminCandidateItem = {
  account_id: '00000000-0000-4000-8000-000000000302',
  username: 'li_manager',
  display_name: '李华',
  email: 'li_manager@example.com',
}

function makeSteps(
  overrides?: Partial<Record<number, Partial<TenantProvisioningStepItem>>>,
): TenantProvisioningStepItem[] {
  const base: Array<{ step: number; key: ProvisioningStepKey; title: string }> = [
    { step: 1, key: ProvisioningStepKey.create_database, title: '创建租户数据库' },
    { step: 2, key: ProvisioningStepKey.migrate_database, title: '执行租户库迁移' },
    { step: 3, key: ProvisioningStepKey.initialize_tenant, title: '初始化租户数据' },
    { step: 4, key: ProvisioningStepKey.initial_admin_account, title: '准备初始租户管理员账号' },
    { step: 5, key: ProvisioningStepKey.membership, title: '建立租户成员关系与员工资料' },
    { step: 6, key: ProvisioningStepKey.mark_ready, title: '标记租户已就绪' },
  ]

  return base.map((item) => ({
    step: item.step,
    key: item.key,
    title: item.title,
    status: ProvisioningStepStatus.pending,
    attempts: 0,
    started_at: null,
    finished_at: null,
    error_message: null,
    ...overrides?.[item.step],
  }))
}

function makeProvisioningResponse(
  status: TenantDisplayStatus,
  overrides?: Partial<Record<number, Partial<TenantProvisioningStepItem>>>,
  taskId = '00000000-0000-4000-8000-000000000401',
): TenantProvisioningResponse {
  return {
    task_id: taskId,
    status,
    steps: makeSteps(overrides),
  }
}

function containsSecretInObjectGraph(root: unknown, secret: string, visited = new Set<object>()): boolean {
  if (typeof root === 'string') {
    return root.includes(secret)
  }
  if (root === null || typeof root !== 'object') {
    return false
  }
  if (visited.has(root)) {
    return false
  }
  visited.add(root)

  if (Array.isArray(root)) {
    return root.some((item) => containsSecretInObjectGraph(item, secret, visited))
  }

  for (const key of Object.keys(root)) {
    // 跳过浏览器全局/DOM 父节点环引用，仅检查 React Fiber 状态、属性与节点文本
    if (key === 'return' || key === 'ownerDocument' || key === 'parentNode' || key === 'parentElement') {
      continue
    }
    const value = (root as Record<string, unknown>)[key]
    if (typeof value === 'string') {
      if (value.includes(secret)) {
        return true
      }
      continue
    }
    if (value !== null && typeof value === 'object') {
      if (key === 'stateNode') {
        const nodeText = (value as { textContent?: unknown }).textContent
        if (typeof nodeText === 'string' && nodeText.includes(secret)) {
          return true
        }
        continue
      }
      if (containsSecretInObjectGraph(value, secret, visited)) {
        return true
      }
    }
  }

  return false
}

function containsSecretInReactFibers(container: Element, secret: string): boolean {
  const fiberKey = Object.keys(container).find(
    (key) => key.startsWith('__reactContainer$') || key.startsWith('__reactFiber$'),
  )
  if (!fiberKey) {
    return false
  }
  const rootFiber = (container as unknown as Record<string, unknown>)[fiberKey]
  const visitedFibers = new Set<object>()
  const visitedValues = new Set<object>()
  const stack: unknown[] = [rootFiber]

  while (stack.length > 0) {
    const fiber = stack.pop()
    if (fiber === null || typeof fiber !== 'object' || visitedFibers.has(fiber)) {
      continue
    }
    visitedFibers.add(fiber)

    const record = fiber as Record<string, unknown>
    for (const field of ['memoizedProps', 'pendingProps', 'memoizedState']) {
      if (containsSecretInObjectGraph(record[field], secret, visitedValues)) {
        return true
      }
    }
    if (record.stateNode && typeof record.stateNode === 'object') {
      const text = (record.stateNode as { textContent?: unknown }).textContent
      if (typeof text === 'string' && text.includes(secret)) {
        return true
      }
    }

    for (const edge of ['child', 'sibling', 'alternate']) {
      if (record[edge]) {
        stack.push(record[edge])
      }
    }
  }

  return false
}

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'admin',
      display_name: '平台管理员',
      email: 'admin@example.com',
    },
    menus: [
      { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
      { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
      { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
    ],
    permissions,
  }
}

function createControllableSseStream() {
  const encoder = new TextEncoder()
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null

  const sseFetchImpl: typeof fetch = () => {
    const stream = new ReadableStream<Uint8Array>({
      start(ctrl) {
        controller = ctrl
      },
      cancel() {
        controller = null
      },
    })
    return Promise.resolve(
      new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      }),
    )
  }

  return {
    sseFetchImpl,
    pushEvent(event: SseEvent) {
      if (controller !== null) {
        controller.enqueue(encoder.encode(`event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`))
      }
    },
    close() {
      if (controller !== null) {
        controller.close()
        controller = null
      }
    },
  }
}

function mountTenantsApp(permissions = ALL_TENANT_PERMISSIONS) {
  const sseStream = createControllableSseStream()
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
    sseFetchImpl: sseStream.sseFetchImpl,
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient: manager.queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: ['/platform/tenants'] }),
  })

  const rendered = render(<RouterProvider router={router} />)
  return { manager, router, container: rendered.container, sseStream }
}

describe('TenantsPage 开通向导、一次性密码、6 步进度轮询与续跑/放弃', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    vi.useRealTimers()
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

  test('开通向导（选择已有账号模式）：全量分页加载启用套餐、远程搜索防抖与取消过时请求、202 后直接打开 6 步进度并刷新列表', async () => {
    const user = userEvent.setup()

    const page1Plans: PlanListItem[] = Array.from({ length: 100 }, (_, index) => ({
      ...PLAN_BASIC,
      plan_id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`,
      code: `enabled_plan_${String(index + 1)}`,
      name: `启用套餐 ${String(index + 1)}`,
    }))
    const plan101: PlanListItem = {
      ...PLAN_BASIC,
      plan_id: '00000000-0000-4000-8000-000000000101',
      code: 'enterprise_101',
      name: '第 101 号企业套餐',
    }

    const createdTenant: TenantListItem = {
      tenant_id: '00000000-0000-4000-8000-000000000901',
      code: 'gamma_ops',
      name: '伽马运营部',
      plan: { plan_id: plan101.plan_id, code: plan101.code, name: plan101.name },
      status: TenantDisplayStatus.provisioning,
      schema_revision: null,
      provisioning: { completed_steps: 0, total_steps: 6 },
      expires_at: null,
      created_at: '2026-12-04T12:10:00Z',
    }

    let listCalls = 0
    const capturedPlanPages: number[] = []
    const capturedCandidateKeywords: string[] = []
    let abortedFirstSearch = false
    let resolveFirstSearch: (() => void) | null = null
    let capturedCreateBody: Record<string, unknown> | null = null

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls === 1 ? [TENANT_FAILED] : [createdTenant, TENANT_FAILED],
            total: listCalls === 1 ? 1 : 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/plans', ({ request }) => {
        const url = new URL(request.url)
        const reqPage = Number(url.searchParams.get('page') ?? '1')
        capturedPlanPages.push(reqPage)
        return HttpResponse.json(
          {
            items: reqPage === 1 ? page1Plans : [plan101],
            total: 101,
            page: reqPage,
            page_size: 100,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/admin-candidates', async ({ request }) => {
        const url = new URL(request.url)
        const keyword = url.searchParams.get('keyword') ?? ''
        capturedCandidateKeywords.push(keyword)

        if (keyword === 'al') {
          await new Promise<void>((resolve) => {
            resolveFirstSearch = resolve
            request.signal.addEventListener('abort', () => {
              abortedFirstSearch = true
              resolve()
            })
          })
          return HttpResponse.json({ items: [CANDIDATE_LI], total: 1, page: 1, page_size: 20 }, { status: 200 })
        }

        return HttpResponse.json({ items: [CANDIDATE_ZHANG], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.post('*/api/v1/platform/tenants', async ({ request }) => {
        capturedCreateBody = (await request.json()) as Record<string, unknown>
        return HttpResponse.json(
          {
            tenant: createdTenant,
            provisioning: makeProvisioningResponse(TenantDisplayStatus.provisioning),
            initial_admin_password: null,
          },
          { status: 202 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () =>
        HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.ready, {
            1: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            2: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            3: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            4: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            5: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            6: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
          }),
          { status: 200 },
        ),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      await screen.findByRole('grid', { name: '租户列表' })

      await user.click(screen.getByRole('button', { name: '开通租户' }))
      const modal = await screen.findByRole('dialog')
      expect(within(modal).getByRole('heading', { name: '开通租户' })).toBeInTheDocument()

      // 确认全量分页加载启用套餐（拉取 2 页，不截断）
      await waitFor(() => {
        expect(capturedPlanPages).toEqual([1, 2])
      })

      await user.type(within(modal).getByLabelText(/租户编码/), 'gamma_ops')
      await user.type(within(modal).getByLabelText(/租户名称/), '伽马运营部')

      // 选择第 101 个启用套餐
      await user.click(within(modal).getByRole('button', { name: /绑定套餐/ }))
      await user.click(await screen.findByRole('option', { name: /第 101 号企业套餐/ }))

      // 远程搜索候选账号：1 个字符不触发请求
      const searchInput = within(modal).getByLabelText('搜索已有平台账号')
      await user.type(searchInput, 'a')
      expect(within(modal).getByText(/请至少输入 2 个字符/)).toBeInTheDocument()
      expect(capturedCandidateKeywords).toEqual([])

      // 输入 "al" 触发第 1 次在途请求
      await user.type(searchInput, 'l')
      await waitFor(() => {
        expect(capturedCandidateKeywords).toEqual(['al'])
      })

      // 在第 1 次请求尚未完成时继续输入 "alpha"，应取消过时请求且仅展示最新结果（张明而非李华）
      await user.type(searchInput, 'pha')
      await waitFor(() => {
        expect(capturedCandidateKeywords).toEqual(['al', 'alpha'])
        expect(abortedFirstSearch).toBe(true)
      })
      act(() => {
        resolveFirstSearch?.()
      })

      const zhangOption = await within(modal).findByRole('option', { name: /张明/ })
      expect(within(modal).queryByRole('option', { name: /李华/ })).not.toBeInTheDocument()
      await user.click(zhangOption)
      expect(within(modal).getByTestId('selected-admin-candidate')).toHaveTextContent('张明')

      // 留空到期时间提交 → expires_at 传 null
      await user.click(within(modal).getByRole('button', { name: '提交开通' }))

      // 已有账号模式无一次性密码弹窗，直接打开 6 步进度抽屉并刷新列表
      await waitFor(() => {
        expect(screen.getByRole('heading', { name: '租户开通进度' })).toBeInTheDocument()
      })
      expect(screen.queryByText('初始管理员密码已生成')).not.toBeInTheDocument()
      expect(capturedCreateBody).toEqual({
        code: 'gamma_ops',
        name: '伽马运营部',
        plan_id: plan101.plan_id,
        expires_at: null,
        initial_admin: {
          mode: 'existing',
          account_id: CANDIDATE_ZHANG.account_id,
        },
      })
      await waitFor(() => {
        expect(listCalls).toBeGreaterThanOrEqual(2)
      })
    } finally {
      manager.dispose()
    }
  })

  test('开通向导（新建账号模式）：422 VALIDATION_FAILED 精准标在含 initial_admin.* 的对应字段下；202 一次性密码展示、复制、防误触及关闭后彻底销毁（DOM 与 QueryClient 缓存均无残留）', async () => {
    const user = userEvent.setup()
    const ONE_TIME_SECRET = 'OneTime#Secret2026!XYZ'
    const writeTextMock = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: writeTextMock },
      configurable: true,
    })

    const createdTenant: TenantListItem = {
      tenant_id: '00000000-0000-4000-8000-000000000902',
      code: 'delta_new',
      name: '德尔塔新建部',
      plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
      status: TenantDisplayStatus.provisioning,
      schema_revision: null,
      provisioning: { completed_steps: 0, total_steps: 6 },
      expires_at: '2030-05-01T10:00:00+08:00',
      created_at: '2026-12-04T12:20:00Z',
    }

    let createCalls = 0
    let listCalls = 0
    let provisioningCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls === 1 ? [] : [createdTenant],
            total: listCalls === 1 ? 0 : 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/platform/tenants', () => {
        createCalls += 1
        if (createCalls === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '参数校验失败',
              detail: {
                fields: [
                  { loc: ['body', 'code'], code: 'duplicate_tenant_code', message: '租户编码已被占用' },
                  {
                    loc: ['body', 'initial_admin', 'username'],
                    code: 'duplicate_username',
                    message: '管理员用户名已存在',
                  },
                  { loc: ['body', 'initial_admin', 'email'], code: 'duplicate_email', message: '管理员邮箱已被注册' },
                ],
              },
            },
            { status: 422 },
          )
        }
        return HttpResponse.json(
          {
            tenant: createdTenant,
            provisioning: makeProvisioningResponse(TenantDisplayStatus.provisioning),
            initial_admin_password: ONE_TIME_SECRET,
          },
          { status: 202 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        return HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.ready, {
            1: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            2: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            3: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            4: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            5: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            6: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
          }),
          { status: 200 },
        )
      }),
    )

    const { manager, container } = mountTenantsApp()

    try {
      await screen.findByRole('grid', { name: '租户列表' })

      await user.click(screen.getByRole('button', { name: '开通租户' }))
      const modal = await screen.findByRole('dialog')

      await user.type(within(modal).getByLabelText(/租户编码/), 'delta_new')
      await user.type(within(modal).getByLabelText(/租户名称/), '德尔塔新建部')

      await user.click(await within(modal).findByRole('button', { name: /绑定套餐/ }))
      await user.click(await screen.findByRole('option', { name: /基础套餐/ }))

      // 切换至“新建账号”模式
      await user.click(within(modal).getByRole('radio', { name: '新建账号' }))
      await user.type(within(modal).getByLabelText(/^用户名/), 'delta_admin')
      await user.type(within(modal).getByLabelText(/^姓名/), '王五')
      await user.type(within(modal).getByLabelText(/^邮箱/), 'delta_admin@example.com')

      // 首次提交命中 422 VALIDATION_FAILED → 精准标在对应字段下
      await user.click(within(modal).getByRole('button', { name: '提交开通' }))
      expect(await within(modal).findByText('租户编码已被占用')).toBeInTheDocument()
      expect(within(modal).getByText('管理员用户名已存在')).toBeInTheDocument()
      expect(within(modal).getByText('管理员邮箱已被注册')).toBeInTheDocument()

      // 再次提交成功 → 弹出一次性密码对话框
      await user.click(within(modal).getByRole('button', { name: '提交开通' }))

      const pwdDialog = await screen.findByRole('dialog')
      expect(within(pwdDialog).getByText('初始管理员密码已生成')).toBeInTheDocument()
      expect(within(pwdDialog).getByText(/关闭后无法再次查看/)).toBeInTheDocument()
      expect(within(pwdDialog).getByTestId('initial-admin-password-value')).toHaveTextContent(ONE_TIME_SECRET)

      // 按 Escape 不得误关弹窗（isKeyboardDismissDisabled）
      await user.keyboard('{Escape}')
      expect(screen.getByTestId('initial-admin-password-value')).toBeInTheDocument()

      // 一键复制密码
      await user.click(within(pwdDialog).getByRole('button', { name: '复制密码' }))
      expect(writeTextMock).toHaveBeenCalledWith(ONE_TIME_SECRET)
      expect(await within(pwdDialog).findByRole('button', { name: '已复制' })).toBeInTheDocument()

      // 关闭一次性密码对话框（紧接关闭提交，在无额外父组件重渲染前立刻校验 current & alternate Fiber）
      await user.click(within(pwdDialog).getByRole('button', { name: '我已保存，关闭' }))
      expect(document.body.textContent).not.toContain(ONE_TIME_SECRET)
      expect(containsSecretInReactFibers(container, ONE_TIME_SECRET)).toBe(false)

      await waitFor(() => {
        expect(screen.getByRole('heading', { name: '租户开通进度' })).toBeInTheDocument()
        expect(provisioningCalls).toBeGreaterThanOrEqual(1)
      })

      // B1 硬性安全断言：DOM、React current/alternate Fiber、QueryCache 与 MutationCache 均彻底不存在该密码字符串
      expect(document.body.textContent).not.toContain(ONE_TIME_SECRET)
      expect(containsSecretInReactFibers(container, ONE_TIME_SECRET)).toBe(false)
      const queryCacheDump = JSON.stringify(
        manager.queryClient
          .getQueryCache()
          .getAll()
          .map((query) => query.state.data),
      )
      const mutationCacheDump = JSON.stringify(
        manager.queryClient
          .getMutationCache()
          .getAll()
          .map((mutation) => mutation.state.data),
      )
      expect(queryCacheDump).not.toContain(ONE_TIME_SECRET)
      expect(mutationCacheDump).not.toContain(ONE_TIME_SECRET)
    } finally {
      manager.dispose()
    }
  })

  test('6 步进度抽屉 SSE 实时同步与进行中 5 秒低频兜底轮询：收到 task.updated 立即刷新，变为 ready 后刷新列表并停止轮询', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    let provisioningCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: [
              listCalls === 1
                ? TENANT_PROVISIONING
                : {
                    ...TENANT_PROVISIONING,
                    status: TenantDisplayStatus.ready,
                    schema_revision: '9c3a7e12d4b0',
                    provisioning: { completed_steps: 6, total_steps: 6 },
                  },
            ],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        if (provisioningCalls === 1) {
          return HttpResponse.json(
            makeProvisioningResponse(TenantDisplayStatus.provisioning, {
              1: {
                status: ProvisioningStepStatus.succeeded,
                attempts: 1,
                started_at: '2026-12-04T09:00:00.000Z',
                finished_at: '2026-12-04T09:00:02.500Z',
              },
              2: {
                status: ProvisioningStepStatus.running,
                attempts: 1,
                started_at: '2026-12-04T09:00:03.000Z',
                finished_at: null,
              },
            }),
            { status: 200 },
          )
        }
        if (provisioningCalls === 2) {
          return HttpResponse.json(
            makeProvisioningResponse(TenantDisplayStatus.provisioning, {
              1: {
                status: ProvisioningStepStatus.succeeded,
                attempts: 1,
                started_at: '2026-12-04T09:00:00.000Z',
                finished_at: '2026-12-04T09:00:02.500Z',
              },
              2: {
                status: ProvisioningStepStatus.succeeded,
                attempts: 1,
                started_at: '2026-12-04T09:00:03.000Z',
                finished_at: '2026-12-04T09:00:05.000Z',
              },
              3: {
                status: ProvisioningStepStatus.running,
                attempts: 1,
                started_at: '2026-12-04T09:00:05.000Z',
                finished_at: null,
              },
            }),
            { status: 200 },
          )
        }
        return HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.ready, {
            1: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:00Z',
              finished_at: '2026-12-04T09:00:02Z',
            },
            2: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:02Z',
              finished_at: '2026-12-04T09:00:04Z',
            },
            3: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:04Z',
              finished_at: '2026-12-04T09:00:05Z',
            },
            4: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:05Z',
              finished_at: '2026-12-04T09:00:06Z',
            },
            5: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:06Z',
              finished_at: '2026-12-04T09:00:07Z',
            },
            6: {
              status: ProvisioningStepStatus.succeeded,
              attempts: 1,
              started_at: '2026-12-04T09:00:07Z',
              finished_at: '2026-12-04T09:00:08Z',
            },
          }),
          { status: 200 },
        )
      }),
    )

    const { manager, sseStream } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      const table = screen.getByRole('grid', { name: '租户列表' })
      expect(listCalls).toBe(1)

      const betaRow = within(table).getByRole('row', { name: 'beta' })
      fireEvent.click(within(betaRow).getByRole('button', { name: '查看进度' }))

      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      const modal = screen.getByRole('dialog')
      expect(provisioningCalls).toBe(1)
      expect(within(modal).getByText('实时同步进度中')).toBeInTheDocument()
      expect(within(modal).getByText('创建租户数据库')).toBeInTheDocument()
      expect(within(modal).getByText('耗时：2.5 秒')).toBeInTheDocument()

      // 兜底轮询间隔内不额外请求
      await act(async () => {
        await vi.advanceTimersByTimeAsync(PROVISIONING_FALLBACK_POLL_MS - 100)
      })
      expect(provisioningCalls).toBe(1)

      // 进行中满一个兜底间隔 → 第 2 次读取（即使漏掉 SSE 事件也能推进）
      await act(async () => {
        await vi.advanceTimersByTimeAsync(100)
      })
      expect(provisioningCalls).toBe(2)
      expect(within(modal).getByText('初始化租户数据')).toBeInTheDocument()

      // 收到完成事件 → 触发第 3 次刷新，状态跳变为 ready
      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:00:08Z',
          data: {
            task_id: '00000000-0000-4000-8000-000000000401',
            kind: 'tenants.provision',
            status: TaskStatus.succeeded,
            state_version: 3,
            progress_percent: 100,
            subject_type: 'tenant',
            subject_id: TENANT_PROVISIONING.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(3)
      expect(within(modal).getByText('已完成 6 / 6 步')).toBeInTheDocument()
      expect(within(modal).queryByText('实时同步进度中')).not.toBeInTheDocument()

      // 状态跳变后同步刷新租户列表行
      expect(listCalls).toBeGreaterThanOrEqual(2)

      // 终态后停止兜底轮询：继续推进多个间隔也无额外请求
      await act(async () => {
        await vi.advanceTimersByTimeAsync(PROVISIONING_FALLBACK_POLL_MS * 3)
      })
      expect(provisioningCalls).toBe(3)
    } finally {
      manager.dispose()
    }
  })

  test('6 步进度抽屉 SSE 失败与关闭解绑（假定时器）：收到失败事件展示中文原因与续跑/放弃；关闭抽屉后不再响应事件', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    let provisioningCalls = 0
    let mode: 'fail_on_second' | 'always_provisioning' = 'fail_on_second'

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json({ items: [TENANT_PROVISIONING], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        if (mode === 'fail_on_second' && provisioningCalls >= 2) {
          return HttpResponse.json(
            makeProvisioningResponse(TenantDisplayStatus.failed, {
              1: {
                status: ProvisioningStepStatus.failed,
                attempts: 2,
                started_at: '2026-12-04T09:00:00Z',
                finished_at: '2026-12-04T09:00:01Z',
                error_message: '目标租户数据库已存在且缺少归属标记',
              },
            }),
            { status: 200 },
          )
        }
        return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 200 })
      }),
    )

    const { manager, sseStream } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      const table = screen.getByRole('grid', { name: '租户列表' })
      fireEvent.click(
        within(within(table).getByRole('row', { name: 'beta' })).getByRole('button', { name: '查看进度' }),
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(1)

      // 推送失败 SSE 事件 → 跳变为 failed，展示中文失败原因与续跑/放弃开通按钮
      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:00:02Z',
          data: {
            task_id: '00000000-0000-4000-8000-000000000401',
            kind: 'tenants.provision',
            status: TaskStatus.failed,
            state_version: 2,
            progress_percent: 16,
            subject_type: 'tenant',
            subject_id: TENANT_PROVISIONING.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(2)

      const modal = screen.getByRole('dialog')
      expect(within(modal).getByText(/目标租户数据库已存在且缺少归属标记/)).toBeInTheDocument()
      expect(within(modal).getByRole('button', { name: '续跑' })).toBeInTheDocument()
      expect(within(modal).getByRole('button', { name: '放弃开通' })).toBeInTheDocument()

      // 关闭抽屉，切换为持续 provisioning 模式并重新打开，随后在中途关闭抽屉 → 不再响应后续事件
      fireEvent.click(within(modal).getByRole('button', { name: '关闭' }))
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      mode = 'always_provisioning'
      provisioningCalls = 0

      fireEvent.click(
        within(within(table).getByRole('row', { name: 'beta' })).getByRole('button', { name: '查看进度' }),
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(1)

      // 在 provisioning 期间关闭抽屉
      fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '关闭' }))
      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:00:05Z',
          data: {
            task_id: '00000000-0000-4000-8000-000000000401',
            kind: 'tenants.provision',
            status: TaskStatus.running,
            state_version: 5,
            progress_percent: 50,
            subject_type: 'tenant',
            subject_id: TENANT_PROVISIONING.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(provisioningCalls).toBe(1)
    } finally {
      manager.dispose()
    }
  })

  test('首次读取在途且尚无缓存时收到终态 SSE 事件：事件之后必须重新读取，不得复用在途的旧响应', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    let provisioningCalls = 0
    let releaseFirstRead: (() => void) | null = null
    const firstReadGate = new Promise<void>((resolve) => {
      releaseFirstRead = resolve
    })

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json({ items: [TENANT_PROVISIONING], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', async () => {
        provisioningCalls += 1
        if (provisioningCalls === 1) {
          // 首次读取在服务端读到“执行中”快照，但响应在终态事件之后才到达浏览器
          await firstReadGate
          return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 200 })
        }
        return HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.failed, {
            1: {
              status: ProvisioningStepStatus.failed,
              attempts: 1,
              started_at: '2026-12-04T09:00:00Z',
              finished_at: '2026-12-04T09:00:01Z',
              error_message: '建立租户成员关系失败',
            },
          }),
          { status: 200 },
        )
      }),
    )

    const { manager, sseStream } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      const table = screen.getByRole('grid', { name: '租户列表' })
      fireEvent.click(
        within(within(table).getByRole('row', { name: 'beta' })).getByRole('button', { name: '查看进度' }),
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(1)

      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:00:02Z',
          data: {
            task_id: '00000000-0000-4000-8000-000000000401',
            kind: 'tenants.provision',
            status: TaskStatus.failed,
            state_version: 7,
            progress_percent: 66,
            subject_type: 'tenant',
            subject_id: TENANT_PROVISIONING.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(50)
      })

      await act(async () => {
        releaseFirstRead?.()
        await vi.advanceTimersByTimeAsync(50)
      })

      expect(provisioningCalls).toBe(2)
      const modal = screen.getByRole('dialog')
      expect(within(modal).getByText(/建立租户成员关系失败/)).toBeInTheDocument()
      expect(within(modal).getByRole('button', { name: '放弃开通' })).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('续跑与放弃开通：行操作与进度抽屉均可用，放弃确认明确写明删库不可恢复，权限不足时抽屉内同步隐藏对应按钮', async () => {
    const user = userEvent.setup()
    let retryCalls = 0
    let abandonCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: abandonCalls > 0 ? [] : [TENANT_FAILED],
            total: abandonCalls > 0 ? 0 : 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () =>
        HttpResponse.json(
          makeProvisioningResponse(
            retryCalls > 0 ? TenantDisplayStatus.ready : TenantDisplayStatus.failed,
            retryCalls > 0
              ? {
                  1: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  2: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  3: { status: ProvisioningStepStatus.succeeded, attempts: 2 },
                  4: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  5: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  6: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                }
              : {
                  1: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  2: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
                  3: {
                    status: ProvisioningStepStatus.failed,
                    attempts: 1,
                    error_message: '初始化租户元数据失败',
                  },
                },
          ),
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/retry', () => {
        retryCalls += 1
        return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 202 })
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/abandon', () => {
        abandonCalls += 1
        return new HttpResponse(null, { status: 204 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const zetaRow = within(table).getByRole('row', { name: 'zeta' })

      // 1. 打开进度抽屉，点击“放弃开通” → 检查二次确认必含文案，点取消不发请求
      await user.click(within(zetaRow).getByRole('button', { name: '查看进度' }))
      const modal = await screen.findByRole('dialog')
      expect(await within(modal).findByText(/初始化租户元数据失败/)).toBeInTheDocument()

      await user.click(within(modal).getByRole('button', { name: '放弃开通' }))
      const confirmDialog = await screen.findByRole('alertdialog')
      expect(within(confirmDialog).getByText(/将删除该租户的数据库并清除登记，不可恢复/)).toBeInTheDocument()
      await user.click(within(confirmDialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(abandonCalls).toBe(0)

      // 2. 在进度抽屉中点击“续跑” → 202 并刷新列表
      await user.click(within(modal).getByRole('button', { name: '续跑' }))
      await waitFor(() => {
        expect(retryCalls).toBe(1)
        expect(listCalls).toBeGreaterThanOrEqual(2)
      })

      // 3. 关闭抽屉后从行操作触发“放弃开通”确认 → 204 并刷新列表
      await user.click(within(modal).getByRole('button', { name: '关闭' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })

      const refreshedZetaRow = within(table).getByRole('row', { name: 'zeta' })
      await user.click(within(refreshedZetaRow).getByRole('button', { name: '放弃开通' }))
      const abandonDialog = await screen.findByRole('alertdialog')
      expect(within(abandonDialog).getByText(/将删除该租户的数据库并清除登记，不可恢复/)).toBeInTheDocument()
      await user.click(within(abandonDialog).getByRole('button', { name: '确认放弃开通' }))

      await waitFor(() => {
        expect(abandonCalls).toBe(1)
        expect(screen.getByText('暂无租户数据')).toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('错误码 TENANT_STATE_CONFLICT（409）与 NOT_FOUND（404）：严格按 code 分支，409 刷新进度与列表，404 关闭抽屉并刷新列表', async () => {
    const user = userEvent.setup()
    let listCalls = 0
    let provisioningCalls = 0
    let retryAttempt = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: retryAttempt >= 2 ? [] : [TENANT_FAILED],
            total: retryAttempt >= 2 ? 0 : 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        return HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.failed, {
            1: {
              status: ProvisioningStepStatus.failed,
              attempts: 1,
              error_message: '建库失败',
            },
          }),
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/retry', () => {
        retryAttempt += 1
        if (retryAttempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.TENANT_STATE_CONFLICT,
              message: 'RAW_RETRY_CONFLICT_MUST_NOT_APPEAR',
              detail: { status: TenantDisplayStatus.provisioning },
            },
            { status: 409 },
          )
        }
        return HttpResponse.json(
          {
            code: ErrorCode.NOT_FOUND,
            message: 'RAW_RETRY_NOT_FOUND_MUST_NOT_APPEAR',
            detail: null,
          },
          { status: 404 },
        )
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      await user.click(
        within(within(table).getByRole('row', { name: 'zeta' })).getByRole('button', { name: '查看进度' }),
      )
      const modal = await screen.findByRole('dialog')
      await within(modal).findByText(/建库失败/)
      expect(provisioningCalls).toBe(1)

      // 1. 409 TENANT_STATE_CONFLICT → 提示中文冲突、保持进度抽屉打开、同时刷新进度与列表
      await user.click(within(modal).getByRole('button', { name: '续跑' }))
      expect(await within(modal).findByText('租户当前状态不允许该操作')).toBeInTheDocument()
      expect(screen.queryByText('RAW_RETRY_CONFLICT_MUST_NOT_APPEAR')).not.toBeInTheDocument()
      await waitFor(() => {
        expect(provisioningCalls).toBe(2)
        expect(listCalls).toBe(2)
      })

      // 2. 404 NOT_FOUND → 关闭进度抽屉、展示中文提示并刷新列表
      await user.click(within(modal).getByRole('button', { name: '续跑' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(await screen.findByRole('alert')).toHaveTextContent('该租户不存在或已被清理，已自动刷新列表')
      expect(screen.queryByText('RAW_RETRY_NOT_FOUND_MUST_NOT_APPEAR')).not.toBeInTheDocument()
      await waitFor(() => {
        expect(listCalls).toBe(3)
      })
    } finally {
      manager.dispose()
    }
  })

  test('进度抽屉内 <Can> 权限控制：缺少 retry_provisioning 或 abandon 权限时隐藏对应按钮', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json({ items: [TENANT_FAILED], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () =>
        HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.failed, {
            1: { status: ProvisioningStepStatus.failed, attempts: 1, error_message: '建库失败' },
          }),
          { status: 200 },
        ),
      ),
    )

    // 仅授予 read 与 retry_provisioning，不授予 abandon 与 create
    const { manager } = mountTenantsApp(['platform:tenant:read', 'platform:tenant:retry_provisioning'])

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      expect(screen.queryByRole('button', { name: '开通租户' })).not.toBeInTheDocument()

      const zetaRow = within(table).getByRole('row', { name: 'zeta' })
      expect(within(zetaRow).getByRole('button', { name: '续跑' })).toBeInTheDocument()
      expect(within(zetaRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()

      await user.click(within(zetaRow).getByRole('button', { name: '查看进度' }))
      const modal = await screen.findByRole('dialog')
      await within(modal).findByText(/建库失败/)
      expect(within(modal).getByRole('button', { name: '续跑' })).toBeInTheDocument()
      expect(within(modal).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('行操作“续跑”成功后自动打开进度抽屉并经 SSE 同步，遇 NOT_FOUND 时关闭抽屉且停止响应后续事件', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    let retryCalls = 0
    let provisioningCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls <= 2 ? [TENANT_FAILED] : [],
            total: listCalls <= 2 ? 1 : 0,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/retry', () => {
        retryCalls += 1
        return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 202 })
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        if (provisioningCalls === 1) {
          return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 200 })
        }
        return HttpResponse.json(
          { code: ErrorCode.NOT_FOUND, message: 'RAW_POLL_NOT_FOUND_MUST_NOT_APPEAR', detail: null },
          { status: 404 },
        )
      }),
    )

    const { manager, sseStream } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      const table = screen.getByRole('grid', { name: '租户列表' })
      fireEvent.click(within(within(table).getByRole('row', { name: 'zeta' })).getByRole('button', { name: '续跑' }))

      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      expect(retryCalls).toBe(1)
      expect(screen.getByRole('heading', { name: '租户开通进度' })).toBeInTheDocument()
      expect(provisioningCalls).toBe(1)

      // 兜底轮询间隔内不额外请求，后续刷新由 SSE 事件驱动
      await act(async () => {
        await vi.advanceTimersByTimeAsync(PROVISIONING_FALLBACK_POLL_MS - 100)
      })
      expect(provisioningCalls).toBe(1)

      // SSE 推送事件触发刷新命中 404 NOT_FOUND → 关闭进度抽屉、展示中文提示并解绑
      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:05:00Z',
          data: {
            task_id: '00000000-0000-4000-8000-000000000401',
            kind: 'tenants.provision',
            status: TaskStatus.running,
            state_version: 2,
            progress_percent: 33,
            subject_type: 'tenant',
            subject_id: TENANT_FAILED.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(2)
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      expect(screen.getByRole('alert')).toHaveTextContent('该租户不存在或已被清理，已自动刷新列表')
      expect(screen.queryByText('RAW_POLL_NOT_FOUND_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(provisioningCalls).toBe(2)
    } finally {
      manager.dispose()
    }
  })

  test('放弃开通命中 TENANT_STATE_CONFLICT（409）：提示冲突并保持进度抽屉打开，同时刷新进度与列表', async () => {
    const user = userEvent.setup()
    let provisioningCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json({ items: [TENANT_FAILED], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        return HttpResponse.json(
          makeProvisioningResponse(TenantDisplayStatus.failed, {
            1: { status: ProvisioningStepStatus.failed, attempts: 1, error_message: '建库失败' },
          }),
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/abandon', () =>
        HttpResponse.json(
          {
            code: ErrorCode.TENANT_STATE_CONFLICT,
            message: 'RAW_ABANDON_CONFLICT_MUST_NOT_APPEAR',
            detail: { status: TenantDisplayStatus.provisioning },
          },
          { status: 409 },
        ),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      await user.click(
        within(within(table).getByRole('row', { name: 'zeta' })).getByRole('button', { name: '查看进度' }),
      )
      const modal = await screen.findByRole('dialog')
      await within(modal).findByText(/建库失败/)
      expect(provisioningCalls).toBe(1)

      await user.click(within(modal).getByRole('button', { name: '放弃开通' }))
      const confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认放弃开通' }))

      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(await within(modal).findByText('租户当前状态不允许该操作')).toBeInTheDocument()
      expect(screen.queryByText('RAW_ABANDON_CONFLICT_MUST_NOT_APPEAR')).not.toBeInTheDocument()
      await waitFor(() => {
        expect(provisioningCalls).toBe(2)
        expect(listCalls).toBe(2)
      })
    } finally {
      manager.dispose()
    }
  })

  test('B2 回归：failed 抽屉手动刷新挂起期间点击续跑返回新批次 202，放行旧批次 failed 响应不得覆盖新批次，收到 SSE 完成事件后变为 ready 并刷新列表', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    const OLD_ATTEMPT_ID = '00000000-0000-4000-8000-000000000411'
    const NEW_ATTEMPT_ID = '00000000-0000-4000-8000-000000000412'

    let provisioningCalls = 0
    let listCalls = 0
    let retried = false
    let releaseStaleGet: (() => void) | null = null
    let staleGetAborted = false

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: [
              provisioningCalls >= 3
                ? {
                    ...TENANT_FAILED,
                    status: TenantDisplayStatus.ready,
                    schema_revision: '9c3a7e12d4b0',
                    provisioning: { completed_steps: 6, total_steps: 6 },
                  }
                : retried
                  ? { ...TENANT_FAILED, status: TenantDisplayStatus.provisioning }
                  : TENANT_FAILED,
            ],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', async ({ request }) => {
        provisioningCalls += 1
        if (provisioningCalls === 1) {
          return HttpResponse.json(
            makeProvisioningResponse(
              TenantDisplayStatus.failed,
              { 1: { status: ProvisioningStepStatus.failed, attempts: 1, error_message: '旧批次失败原因' } },
              OLD_ATTEMPT_ID,
            ),
            { status: 200 },
          )
        }
        if (provisioningCalls === 2) {
          await new Promise<void>((resolve) => {
            releaseStaleGet = resolve
            request.signal.addEventListener('abort', () => {
              staleGetAborted = true
            })
          })
          return HttpResponse.json(
            makeProvisioningResponse(
              TenantDisplayStatus.failed,
              { 1: { status: ProvisioningStepStatus.failed, attempts: 1, error_message: '迟到的旧批次失败响应' } },
              OLD_ATTEMPT_ID,
            ),
            { status: 200 },
          )
        }
        return HttpResponse.json(
          makeProvisioningResponse(
            TenantDisplayStatus.ready,
            {
              1: { status: ProvisioningStepStatus.succeeded, attempts: 2 },
              2: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
              3: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
              4: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
              5: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
              6: { status: ProvisioningStepStatus.succeeded, attempts: 1 },
            },
            NEW_ATTEMPT_ID,
          ),
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/provisioning/retry', () => {
        retried = true
        return HttpResponse.json(
          makeProvisioningResponse(
            TenantDisplayStatus.provisioning,
            { 1: { status: ProvisioningStepStatus.pending, attempts: 1 } },
            NEW_ATTEMPT_ID,
          ),
          { status: 202 },
        )
      }),
    )

    const { manager, sseStream } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      const table = screen.getByRole('grid', { name: '租户列表' })
      fireEvent.click(
        within(within(table).getByRole('row', { name: 'zeta' })).getByRole('button', { name: '查看进度' }),
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      const modal = screen.getByRole('dialog')
      expect(provisioningCalls).toBe(1)
      expect(within(modal).getByText(OLD_ATTEMPT_ID)).toBeInTheDocument()

      // 手动刷新挂起旧批次 GET #2
      fireEvent.click(within(modal).getByRole('button', { name: '刷新进度' }))
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20)
      })
      expect(provisioningCalls).toBe(2)
      expect(releaseStaleGet).not.toBeNull()

      // 在旧 GET #2 在途时点击“续跑” → 取消旧 GET 并返回新批次 202
      fireEvent.click(within(modal).getByRole('button', { name: '续跑' }))
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(staleGetAborted).toBe(true)
      expect(within(modal).getByText(NEW_ATTEMPT_ID)).toBeInTheDocument()
      expect(within(modal).getByText('实时同步进度中')).toBeInTheDocument()

      // 放行旧批次 failed 响应 → 不得覆盖新批次
      act(() => {
        releaseStaleGet?.()
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(within(modal).getByText(NEW_ATTEMPT_ID)).toBeInTheDocument()
      expect(within(modal).queryByText(/迟到的旧批次失败响应/)).not.toBeInTheDocument()
      expect(within(modal).getByText('实时同步进度中')).toBeInTheDocument()

      const listCallsBeforeReady = listCalls

      // 收到 SSE 完成事件 → 发起 GET #3 并变为 ready
      await act(async () => {
        sseStream.pushEvent({
          type: 'task.updated',
          tenant_id: null,
          session_version: 2,
          emitted_at: '2026-12-04T09:10:00Z',
          data: {
            task_id: NEW_ATTEMPT_ID,
            kind: 'tenants.provision',
            status: TaskStatus.succeeded,
            state_version: 3,
            progress_percent: 100,
            subject_type: 'tenant',
            subject_id: TENANT_FAILED.tenant_id,
          },
        })
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(3)
      expect(within(modal).getByText('已完成 6 / 6 步')).toBeInTheDocument()
      expect(within(modal).queryByText('实时同步进度中')).not.toBeInTheDocument()
      expect(listCalls).toBeGreaterThan(listCallsBeforeReady)
      expect(
        within(within(table).getByRole('row', { name: 'zeta', hidden: true })).getByText('已就绪'),
      ).toBeInTheDocument()

      // 终态后继续推进 10 秒 → 无任何额外请求
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(provisioningCalls).toBe(3)
    } finally {
      manager.dispose()
    }
  })

  test('B3 回归：提交瞬间时钟跨过到期截止点时字段报错并中止 POST，绝不静默传 null；有效未来时间保留 +08:00 ISO-8601', async () => {
    const user = userEvent.setup()
    const deadlineMs = Date.parse('2030-06-15T18:30:00+08:00')
    let currentNowMs = deadlineMs - 1
    vi.spyOn(Date, 'now').mockImplementation(() => currentNowMs)

    const capturedBodies: Array<Record<string, unknown>> = []

    const createdTenant: TenantListItem = {
      tenant_id: '00000000-0000-4000-8000-000000000903',
      code: 'omega_b3',
      name: '欧米茄测试部',
      plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
      status: TenantDisplayStatus.provisioning,
      schema_revision: null,
      provisioning: { completed_steps: 0, total_steps: 6 },
      expires_at: '2030-06-15T18:30:00+08:00',
      created_at: '2026-12-04T12:30:00Z',
    }

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 100 }, { status: 200 }),
      ),
      http.post('*/api/v1/platform/tenants', async ({ request }) => {
        capturedBodies.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json(
          {
            tenant: createdTenant,
            provisioning: makeProvisioningResponse(TenantDisplayStatus.provisioning),
            initial_admin_password: null,
          },
          { status: 202 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () =>
        HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.ready), { status: 200 }),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      await screen.findByRole('grid', { name: '租户列表' })
      await user.click(screen.getByRole('button', { name: '开通租户' }))
      const modal = await screen.findByRole('dialog')

      await user.type(within(modal).getByLabelText(/租户编码/), 'omega_b3')
      await user.type(within(modal).getByLabelText(/租户名称/), '欧米茄测试部')
      await user.click(await within(modal).findByRole('button', { name: /绑定套餐/ }))
      await user.click(await screen.findByRole('option', { name: /基础套餐/ }))

      await user.click(within(modal).getByRole('radio', { name: '新建账号' }))
      await user.type(within(modal).getByLabelText(/^用户名/), 'omega_admin')
      await user.type(within(modal).getByLabelText(/^姓名/), '赵六')
      await user.type(within(modal).getByLabelText(/^邮箱/), 'omega_admin@example.com')

      // 在截止点前 1ms 填入到期时间，此时合法无报错
      const expiryPicker = within(modal).getByRole('group', { name: /到期时间/ })
      await fillProDateTimePicker(user, expiryPicker, '2030-06-15T18:30')
      expect(within(modal).queryByText('到期时间必须晚于当前时间')).not.toBeInTheDocument()

      // 提交瞬间推进时钟跨过截止点 → 必须报错并拦截 POST，绝不静默降级为 null
      currentNowMs = deadlineMs
      await user.click(within(modal).getByRole('button', { name: '提交开通' }))
      expect(await within(modal).findByText('到期时间必须晚于当前时间')).toBeInTheDocument()
      expect(capturedBodies).toHaveLength(0)

      // 调整为晚于当前时间的未来时刻 → 正常提交带 +08:00 时区的 ISO-8601 字符串
      await fillProDateTimePicker(user, expiryPicker, '2030-06-15T18:35')
      await user.click(within(modal).getByRole('button', { name: '提交开通' }))
      await waitFor(() => {
        expect(capturedBodies).toHaveLength(1)
      })
      expect(capturedBodies[0]?.expires_at).toBe('2030-06-15T18:35:00+08:00')
    } finally {
      manager.dispose()
    }
  })

  test('B4 回归：首轮进度为 provisioning，后端在下一轮轮询前变为 ready 后关闭抽屉 → 立即停止进度请求并刷新列表为“已就绪”且移除“放弃开通”', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })

    let provisioningCalls = 0
    let listCalls = 0
    let backendReady = false

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: [
              backendReady
                ? {
                    ...TENANT_PROVISIONING,
                    status: TenantDisplayStatus.ready,
                    schema_revision: '9c3a7e12d4b0',
                    provisioning: { completed_steps: 6, total_steps: 6 },
                  }
                : TENANT_PROVISIONING,
            ],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/tenants/:tenant_id/provisioning', () => {
        provisioningCalls += 1
        return HttpResponse.json(makeProvisioningResponse(TenantDisplayStatus.provisioning), { status: 200 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      const table = screen.getByRole('grid', { name: '租户列表' })
      expect(listCalls).toBe(1)
      expect(
        within(within(table).getByRole('row', { name: 'beta' })).getByRole('button', { name: '放弃开通' }),
      ).toBeInTheDocument()

      // 打开进度抽屉，首轮进度 GET 返回 provisioning
      fireEvent.click(
        within(within(table).getByRole('row', { name: 'beta' })).getByRole('button', { name: '查看进度' }),
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      expect(provisioningCalls).toBe(1)

      // 在下一轮 2 秒轮询前，后端状态已变为 ready，此时用户直接关闭抽屉
      backendReady = true
      fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '关闭' }))

      await act(async () => {
        await vi.advanceTimersByTimeAsync(100)
      })
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      expect(listCalls).toBe(2)

      const updatedBetaRow = within(table).getByRole('row', { name: 'beta' })
      expect(within(updatedBetaRow).getByText('已就绪')).toBeInTheDocument()
      expect(within(updatedBetaRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()

      // 继续推进 10 秒 → 不再发出任何进度 GET
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(provisioningCalls).toBe(1)
    } finally {
      manager.dispose()
    }
  })
})
