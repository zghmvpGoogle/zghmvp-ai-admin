import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  PlanStatus,
  SessionType,
  type CreatePlanRequest,
  type CurrentSessionResponse,
  type PlanDetailResponse,
  type PlanListItem,
  type PlanPermissionOptionGroup,
  type UpdatePlanRequest,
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

const PLAN_BASIC: PlanListItem = {
  plan_id: '00000000-0000-4000-8000-000000000101',
  code: 'basic',
  name: '基础套餐',
  status: PlanStatus.enabled,
  permission_count: 2,
  quotas: {
    max_users: 200,
    storage_quota_gb: 10,
    max_concurrent_tasks: 5,
    ai_monthly_token_quota: 5000000,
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

const PLAN_ENTERPRISE: PlanListItem = {
  plan_id: '00000000-0000-4000-8000-000000000102',
  code: 'enterprise',
  name: '企业套餐',
  status: PlanStatus.disabled,
  permission_count: 8,
  quotas: {
    max_users: 2000,
    storage_quota_gb: 500,
    max_concurrent_tasks: 20,
    ai_monthly_token_quota: 50000000,
    ai_requests_per_user_per_minute: 60,
    max_analysis_projects: 200,
    max_analysis_concurrent_runs: 20,
    max_analysis_schedules: 100,
    max_analysis_share_links: 100,
    analysis_history_retention_days: 365,
  },
  tenant_count: 0,
  updated_at: '2026-12-05T01:15:30Z',
}

const SAMPLE_PERMISSION_GROUPS: PlanPermissionOptionGroup[] = [
  {
    module: 'system',
    module_title: '组织与用户',
    permissions: [
      { code: 'tenant:user:read', title: '查看员工' },
      { code: 'tenant:user:write', title: '维护员工' },
    ],
  },
  {
    module: 'audit',
    module_title: '审计日志',
    permissions: [{ code: 'tenant:audit:read', title: '查看审计日志' }],
  },
]

const ALL_PLAN_PERMISSIONS = [
  'platform:plan:read',
  'platform:plan:create',
  'platform:plan:update',
  'platform:plan:update_status',
]

function makePlatformSession(
  permissions: string[],
  sessionType: SessionType = SessionType.platform,
): CurrentSessionResponse {
  return {
    session_type: sessionType,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'admin',
      display_name: '平台管理员',
      email: 'admin@example.com',
    },
    menus:
      sessionType === SessionType.platform
        ? [
            { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
            { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
            { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
          ]
        : [],
    permissions: sessionType === SessionType.platform ? permissions : [],
  }
}

function mountPlansApp(
  initialUrl = '/platform/plans',
  permissions = ALL_PLAN_PERMISSIONS,
  sessionType: SessionType = SessionType.platform,
) {
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
    ),
    http.get('*/api/v1/session/me', () =>
      HttpResponse.json(makePlatformSession(permissions, sessionType), { status: 200 }),
    ),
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

  const view = render(<RouterProvider router={router} />)
  return { manager, router, unmount: view.unmount }
}

describe('PlansPage 功能套餐管理页', () => {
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

  test('精确渲染全部签定列、5 项配额与 zh-CN 格式化，高亮后端驱动的侧栏「功能套餐」菜单', async () => {
    server.use(
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json(
          {
            items: [PLAN_BASIC, PLAN_ENTERPRISE],
            total: 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    const { manager } = mountPlansApp()

    try {
      const nav = await screen.findByRole('navigation', { name: '平台管理导航' })
      expect(within(nav).getByRole('link', { name: '功能套餐' })).toHaveAttribute('aria-current', 'page')

      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      const headers = within(table).getAllByRole('columnheader')
      expect(headers.map((header) => header.textContent.trim())).toEqual([
        '编码',
        '名称',
        '状态',
        '功能权限数',
        '最大用户数',
        '存储配额',
        '并发任务数',
        'AI 月度 Token',
        'AI 频率上限',
        '分析配额（Q55）',
        '绑定租户数',
        '更新时间',
        '操作',
      ])

      const basicRow = within(table).getByRole('row', { name: 'basic' })
      expect(within(basicRow).getByText('basic')).toBeInTheDocument()
      expect(within(basicRow).getByText('基础套餐')).toBeInTheDocument()
      expect(within(basicRow).getByText('启用')).toBeInTheDocument()
      expect(within(basicRow).getByText('200')).toBeInTheDocument()
      expect(within(basicRow).getByText('10 GB')).toBeInTheDocument()
      expect(within(basicRow).getByText('5')).toBeInTheDocument()
      expect(within(basicRow).getByText('5,000,000')).toBeInTheDocument()
      expect(within(basicRow).getByText('10 次/分')).toBeInTheDocument()
      expect(within(basicRow).getByText('项目 50 · 并发 6 · 调度 20 · 外链 20 · 留存 90 天')).toBeInTheDocument()
      expect(within(basicRow).getByText('2026-12-04 20:00:00')).toBeInTheDocument()
      expect(within(basicRow).getByText(formatDateTime('2026-12-04T12:00:00Z'))).toBeInTheDocument()
      expect(within(basicRow).getByRole('button', { name: '编辑' })).toBeInTheDocument()
      expect(within(basicRow).getByRole('button', { name: '停用' })).toBeInTheDocument()

      const enterpriseRow = within(table).getByRole('row', { name: 'enterprise' })
      expect(within(enterpriseRow).getByText('企业套餐')).toBeInTheDocument()
      expect(within(enterpriseRow).getByText('停用')).toBeInTheDocument()
      expect(within(enterpriseRow).getByText('2,000')).toBeInTheDocument()
      expect(within(enterpriseRow).getByText('500 GB')).toBeInTheDocument()
      expect(within(enterpriseRow).getByText('50,000,000')).toBeInTheDocument()
      expect(within(enterpriseRow).getByText('60 次/分')).toBeInTheDocument()
      expect(
        within(enterpriseRow).getByText('项目 200 · 并发 20 · 调度 100 · 外链 100 · 留存 365 天'),
      ).toBeInTheDocument()
      expect(within(enterpriseRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('加载态、错误态（不泄露原始 message，支持重试）与空状态均渲染简体中文文案', async () => {
    const user = userEvent.setup()
    let requestIndex = 0
    let resolveLoading: (() => void) | null = null

    server.use(
      http.get('*/api/v1/platform/plans', async () => {
        requestIndex += 1
        if (requestIndex === 1) {
          await new Promise<void>((resolve) => {
            resolveLoading = resolve
          })
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: 'RAW_PLANS_ERROR_SHOULD_NOT_SHOW', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }, { status: 200 })
      }),
    )

    const { manager } = mountPlansApp()

    try {
      expect(await screen.findByText('正在加载功能套餐列表…')).toBeInTheDocument()
      await waitFor(() => {
        expect(resolveLoading).not.toBeNull()
      })

      act(() => {
        resolveLoading?.()
      })
      expect(await screen.findByText('服务暂时异常，请稍后点击重试')).toBeInTheDocument()
      expect(screen.queryByText('RAW_PLANS_ERROR_SHOULD_NOT_SHOW')).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '重试' }))
      expect(await screen.findByText('暂无功能套餐数据')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('URL 分页参数同步：读取 page/page_size，翻页更新 URL 并重新请求列表', async () => {
    const user = userEvent.setup()
    const capturedQueries: Array<{ page: string | null; pageSize: string | null }> = []

    server.use(
      http.get('*/api/v1/platform/plans', ({ request }) => {
        const url = new URL(request.url)
        const reqPage = Number(url.searchParams.get('page') ?? '1')
        const reqPageSize = Number(url.searchParams.get('page_size') ?? '20')
        capturedQueries.push({
          page: url.searchParams.get('page'),
          pageSize: url.searchParams.get('page_size'),
        })
        return HttpResponse.json(
          {
            items: [reqPage === 1 ? PLAN_BASIC : PLAN_ENTERPRISE],
            total: 25,
            page: reqPage,
            page_size: reqPageSize,
          },
          { status: 200 },
        )
      }),
    )

    const { manager, router } = mountPlansApp('/platform/plans?page=1&page_size=10')

    try {
      await screen.findByText('基础套餐')
      expect(capturedQueries[0]).toEqual({ page: '1', pageSize: '10' })
      expect(router.state.location.search).toEqual({ page: 1, page_size: 10 })

      await user.click(screen.getByRole('button', { name: '下一页' }))

      await screen.findByText('企业套餐')
      expect(router.state.location.search).toEqual({ page: 2, page_size: 10 })
      expect(capturedQueries.at(-1)).toEqual({ page: '2', pageSize: '10' })
    } finally {
      manager.dispose()
    }
  })

  test('新建抽屉：预填 OpenAPI 默认配额、权限为空显示「暂无可选的功能权限」、越界即时校验与后端 VALIDATION_FAILED 字段标注', async () => {
    const user = userEvent.setup()
    const createPayloads: CreatePlanRequest[] = []
    let createCalls = 0
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/plans', () => {
        listCalls += 1
        return HttpResponse.json(responseExamples.listPlans['200'], { status: 200 })
      }),
      http.get('*/api/v1/platform/plans/permission-options', () => HttpResponse.json([], { status: 200 })),
      http.post('*/api/v1/platform/plans', async ({ request }) => {
        createCalls += 1
        const body = (await request.json()) as CreatePlanRequest
        createPayloads.push(body)

        if (createCalls === 1) {
          return HttpResponse.json(responseExamples.createPlan['422'], { status: 422 })
        }

        if (createCalls === 2) {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '配额超出后端限制',
              detail: {
                fields: [
                  {
                    loc: ['body', 'quotas', 'max_users'],
                    code: 'quota_limit',
                    message: '最大用户数超出系统允许上限',
                  },
                ],
              },
            },
            { status: 422 },
          )
        }

        return HttpResponse.json(
          {
            ...responseExamples.createPlan['201'],
            code: body.code,
            name: body.name,
            quotas: {
              max_users: body.quotas?.max_users ?? 200,
              storage_quota_gb: body.quotas?.storage_quota_gb ?? 10,
              max_concurrent_tasks: body.quotas?.max_concurrent_tasks ?? 5,
              ai_monthly_token_quota: body.quotas?.ai_monthly_token_quota ?? 5000000,
              ai_requests_per_user_per_minute: body.quotas?.ai_requests_per_user_per_minute ?? 10,
              max_analysis_projects: body.quotas?.max_analysis_projects ?? 50,
              max_analysis_concurrent_runs: body.quotas?.max_analysis_concurrent_runs ?? 6,
              max_analysis_schedules: body.quotas?.max_analysis_schedules ?? 20,
              max_analysis_share_links: body.quotas?.max_analysis_share_links ?? 20,
              analysis_history_retention_days: body.quotas?.analysis_history_retention_days ?? 90,
            },
          },
          { status: 201 },
        )
      }),
    )

    const { manager } = mountPlansApp()

    try {
      await screen.findByRole('grid', { name: '功能套餐列表' })
      expect(listCalls).toBe(1)

      await user.click(screen.getByRole('button', { name: '新建套餐' }))
      const modal = await screen.findByRole('dialog')
      expect(within(modal).getByRole('heading', { name: '新建功能套餐' })).toBeInTheDocument()

      // 1. 预填 OpenAPI 默认配额：200 / 10 / 5 / 5000000 / 10
      const maxUsersInput = within(modal).getByLabelText(/最大用户数上限/)
      const storageInput = within(modal).getByLabelText(/存储空间配额/)
      const concurrentTasksInput = within(modal).getByLabelText(/最大并发任务数/)
      const aiTokenInput = within(modal).getByLabelText(/AI 月度 Token 配额/)
      const aiRateInput = within(modal).getByLabelText(/单用户每分钟 AI 请求上限/)

      expect(maxUsersInput).toHaveValue('200')
      expect(storageInput).toHaveValue('10')
      expect(concurrentTasksInput).toHaveValue('5')
      expect(aiTokenInput).toHaveValue('5000000')
      expect(aiRateInput).toHaveValue('10')
      expect(within(modal).queryByText('存储空间配额（GB）')).not.toBeInTheDocument()
      for (const [inputEl, expectedUnit] of [
        [maxUsersInput, '人'],
        [storageInput, 'GB'],
        [concurrentTasksInput, '个'],
        [aiTokenInput, 'Token'],
        [aiRateInput, '次/分'],
      ] as const) {
        const group = inputEl.closest('[data-slot="input-group"]')
        expect(group).not.toBeNull()
        expect(group?.querySelector('[data-slot="input-group-suffix"]')).toHaveTextContent(expectedUnit)
      }

      // 2. 权限码选项为空时展示约定空态文案
      expect(await within(modal).findByText('暂无可选的功能权限')).toBeInTheDocument()

      // 3. 前端即时范围校验：输入越界值立即提示，且阻止提交
      await user.clear(maxUsersInput)
      await user.type(maxUsersInput, '0')
      expect(await within(modal).findByText('最大用户数上限须为 1 至 100,000 之间的整数')).toBeInTheDocument()

      await user.clear(concurrentTasksInput)
      await user.type(concurrentTasksInput, '51')
      expect(await within(modal).findByText('最大并发任务数须为 1 至 50 之间的整数')).toBeInTheDocument()

      await user.click(within(modal).getByRole('button', { name: '确认创建' }))
      expect(createCalls).toBe(0)

      // 恢复合法配额，输入编码与名称，验证后端 VALIDATION_FAILED 按 detail.fields 精准标在 code 字段
      await user.clear(maxUsersInput)
      await user.type(maxUsersInput, '200')
      await user.clear(concurrentTasksInput)
      await user.type(concurrentTasksInput, '5')

      const codeInput = within(modal).getByLabelText(/套餐编码/)
      const nameInput = within(modal).getByLabelText(/套餐名称/)
      await user.type(codeInput, 'basic')
      await user.type(nameInput, '基础套餐')
      await user.click(within(modal).getByRole('button', { name: '确认创建' }))

      expect(await within(modal).findByText('套餐编码已存在')).toBeInTheDocument()
      expect(codeInput).toHaveAttribute('aria-invalid', 'true')

      // 修改编码再次提交，验证后端嵌套 quotas.max_users 校验错误精准标在对应配额字段下
      await user.clear(codeInput)
      await user.type(codeInput, 'pro_team')
      await user.click(within(modal).getByRole('button', { name: '确认创建' }))

      expect(await within(modal).findByText('最大用户数超出系统允许上限')).toBeInTheDocument()
      expect(maxUsersInput).toHaveAttribute('aria-invalid', 'true')

      // 第 3 次提交成功：关闭抽屉、提示成功、刷新列表
      await user.click(within(modal).getByRole('button', { name: '确认创建' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(await screen.findByText('已创建功能套餐「基础套餐（pro_team）」')).toBeInTheDocument()
      expect(createPayloads.at(-1)).toEqual({
        code: 'pro_team',
        name: '基础套餐',
        permission_codes: [],
        quotas: {
          max_users: 200,
          storage_quota_gb: 10,
          max_concurrent_tasks: 5,
          ai_monthly_token_quota: 5000000,
          ai_requests_per_user_per_minute: 10,
          max_analysis_projects: 50,
          max_analysis_concurrent_runs: 6,
          max_analysis_schedules: 20,
          max_analysis_share_links: 20,
          analysis_history_retention_days: 90,
        },
      })
      await waitFor(() => {
        expect(listCalls).toBe(2)
      })
    } finally {
      manager.dispose()
    }
  })

  test('新建抽屉：按 module_title 分组渲染可选权限码，支持模块全选与单项勾选并提交', async () => {
    const user = userEvent.setup()
    const submittedBodies: CreatePlanRequest[] = []

    server.use(
      http.get('*/api/v1/platform/plans', () => HttpResponse.json(responseExamples.listPlans['200'], { status: 200 })),
      http.get('*/api/v1/platform/plans/permission-options', () =>
        HttpResponse.json(SAMPLE_PERMISSION_GROUPS, { status: 200 }),
      ),
      http.post('*/api/v1/platform/plans', async ({ request }) => {
        const body = (await request.json()) as CreatePlanRequest
        submittedBodies.push(body)
        return HttpResponse.json(
          {
            ...responseExamples.createPlan['201'],
            code: body.code,
            name: body.name,
            permission_codes: body.permission_codes ?? [],
            permission_count: body.permission_codes?.length ?? 0,
          },
          { status: 201 },
        )
      }),
    )

    const { manager } = mountPlansApp()

    try {
      await screen.findByRole('grid', { name: '功能套餐列表' })
      await user.click(screen.getByRole('button', { name: '新建套餐' }))

      const modal = await screen.findByRole('dialog')
      expect(await within(modal).findByText('组织与用户')).toBeInTheDocument()
      expect(within(modal).getByText('审计日志')).toBeInTheDocument()
      expect(within(modal).queryByText('暂无可选的功能权限')).not.toBeInTheDocument()

      // 点击「组织与用户」模块级复选框全选该模块，再单独勾选「查看审计日志」
      await user.click(within(modal).getByRole('checkbox', { name: '组织与用户' }))
      await user.click(within(modal).getByRole('checkbox', { name: /查看审计日志/ }))
      expect(within(modal).getByText('已选 3 / 3 项')).toBeInTheDocument()

      // 取消勾选「维护员工」
      await user.click(within(modal).getByRole('checkbox', { name: /维护员工/ }))
      expect(within(modal).getByText('已选 2 / 3 项')).toBeInTheDocument()

      await user.type(within(modal).getByLabelText(/套餐编码/), 'team_std')
      await user.type(within(modal).getByLabelText(/套餐名称/), '团队标准版')
      await user.click(within(modal).getByRole('button', { name: '确认创建' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(submittedBodies).toHaveLength(1)
      expect([...(submittedBodies[0]?.permission_codes ?? [])].sort()).toEqual([
        'tenant:audit:read',
        'tenant:user:read',
      ])
    } finally {
      manager.dispose()
    }
  })

  test('编辑抽屉：编码不可修改，遇 OBJECT_VERSION_CONFLICT 按 code 提示并刷新为最新详情，同时支持 permission_codes 校验标注', async () => {
    const user = userEvent.setup()
    let getPlanCalls = 0
    let updateCalls = 0
    const submittedUpdates: UpdatePlanRequest[] = []

    const detailV1: PlanDetailResponse = {
      ...PLAN_BASIC,
      permission_codes: ['tenant:user:read'],
      permission_count: 1,
      version: 1,
    }
    const detailV2: PlanDetailResponse = {
      ...PLAN_BASIC,
      name: '基础套餐（他人已更新）',
      quotas: {
        ...PLAN_BASIC.quotas,
        max_users: 350,
      },
      permission_codes: ['tenant:user:read', 'tenant:audit:read'],
      permission_count: 2,
      version: 2,
    }

    server.use(
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/permission-options', () =>
        HttpResponse.json(SAMPLE_PERMISSION_GROUPS, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/:plan_id', () => {
        getPlanCalls += 1
        return HttpResponse.json(getPlanCalls === 1 ? detailV1 : detailV2, { status: 200 })
      }),
      http.put('*/api/v1/platform/plans/:plan_id', async ({ request }) => {
        updateCalls += 1
        const body = (await request.json()) as UpdatePlanRequest
        submittedUpdates.push(body)

        if (updateCalls === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: 'RAW_CONFLICT_MESSAGE_MUST_NOT_APPEAR',
              detail: { current_version: 2 },
            },
            { status: 409 },
          )
        }

        if (updateCalls === 2) {
          return HttpResponse.json(responseExamples.updatePlan['422'], { status: 422 })
        }

        return HttpResponse.json(
          {
            ...detailV2,
            name: body.name,
            quotas: {
              max_users: body.quotas.max_users ?? 350,
              storage_quota_gb: body.quotas.storage_quota_gb ?? 10,
              max_concurrent_tasks: body.quotas.max_concurrent_tasks ?? 5,
              ai_monthly_token_quota: body.quotas.ai_monthly_token_quota ?? 5000000,
              ai_requests_per_user_per_minute: body.quotas.ai_requests_per_user_per_minute ?? 10,
              max_analysis_projects: body.quotas.max_analysis_projects ?? 50,
              max_analysis_concurrent_runs: body.quotas.max_analysis_concurrent_runs ?? 6,
              max_analysis_schedules: body.quotas.max_analysis_schedules ?? 20,
              max_analysis_share_links: body.quotas.max_analysis_share_links ?? 20,
              analysis_history_retention_days: body.quotas.analysis_history_retention_days ?? 90,
            },
            permission_codes: body.permission_codes,
            permission_count: body.permission_codes.length,
            version: body.version + 1,
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountPlansApp()

    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      const basicRow = within(table).getByRole('row', { name: 'basic' })
      await user.click(within(basicRow).getByRole('button', { name: '编辑' }))

      const modal = await screen.findByRole('dialog')
      expect(await within(modal).findByText('版本号 v1')).toBeInTheDocument()

      // 编码在编辑态不可修改
      const codeInput = within(modal).getByLabelText(/套餐编码/)
      expect(codeInput).toBeDisabled()
      expect(codeInput).toHaveValue('basic')

      const nameInput = within(modal).getByLabelText(/套餐名称/)
      expect(nameInput).toHaveValue('基础套餐')

      await user.clear(nameInput)
      await user.type(nameInput, '基础套餐（本地编辑）')
      await user.click(within(modal).getByRole('button', { name: '保存修改' }))

      // 1. 409 OBJECT_VERSION_CONFLICT：显示规定中文提示（不显示后端原始 message）并刷新为最新 v2 详情
      expect(await within(modal).findByText('已被他人修改，请刷新后重试')).toBeInTheDocument()
      expect(within(modal).queryByText('RAW_CONFLICT_MESSAGE_MUST_NOT_APPEAR')).not.toBeInTheDocument()
      expect(await within(modal).findByText('版本号 v2')).toBeInTheDocument()
      expect(within(modal).getByLabelText(/套餐名称/)).toHaveValue('基础套餐（他人已更新）')
      expect(within(modal).getByLabelText(/最大用户数上限/)).toHaveValue('350')
      expect(getPlanCalls).toBe(2)
      expect(submittedUpdates[0]?.version).toBe(1)

      // 2. 第 2 次提交遇 422 permission_codes 校验失败：标在权限码区块下
      await user.click(within(modal).getByRole('button', { name: '保存修改' }))
      expect(
        await within(modal).findByText('套餐只能包含租户类权限码，不能包含平台权限码：platform:admin:read'),
      ).toBeInTheDocument()
      expect(submittedUpdates[1]?.version).toBe(2)

      // 3. 第 3 次提交成功（携带最新 version: 2）
      const refreshedNameInput = within(modal).getByLabelText(/套餐名称/)
      await user.clear(refreshedNameInput)
      await user.type(refreshedNameInput, '基础套餐（最终版）')
      await user.click(within(modal).getByRole('button', { name: '保存修改' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(await screen.findByText('已更新功能套餐「基础套餐（最终版）（basic）」')).toBeInTheDocument()
      expect(submittedUpdates[2]?.version).toBe(2)
      expect(submittedUpdates[2]?.name).toBe('基础套餐（最终版）')
    } finally {
      manager.dispose()
    }
  })

  test('停用 / 启用确认对话框：取消不发请求、确认后更新行状态；NOT_FOUND 按 code 提示并刷新列表', async () => {
    const user = userEvent.setup()
    let plans: PlanListItem[] = [PLAN_BASIC]
    let listCalls = 0
    const statusRequests: Array<{ planId: string; status: PlanStatus }> = []
    let shouldReturnNotFound = false

    server.use(
      http.get('*/api/v1/platform/plans', () => {
        listCalls += 1
        return HttpResponse.json({ items: plans, total: plans.length, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.put('*/api/v1/platform/plans/:plan_id/status', async ({ params, request }) => {
        const body = (await request.json()) as { status: PlanStatus }
        const planId = String(params.plan_id)
        statusRequests.push({ planId, status: body.status })

        if (shouldReturnNotFound) {
          plans = []
          return HttpResponse.json(
            {
              code: ErrorCode.NOT_FOUND,
              message: 'RAW_NOT_FOUND_MUST_NOT_APPEAR',
              detail: null,
            },
            { status: 404 },
          )
        }

        plans = plans.map((item) => (item.plan_id === planId ? { ...item, status: body.status } : item))
        const updated = plans.find((item) => item.plan_id === planId) ?? PLAN_BASIC
        return HttpResponse.json(updated, { status: 200 })
      }),
    )

    const { manager } = mountPlansApp()

    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      expect(listCalls).toBe(1)

      const basicRow = within(table).getByRole('row', { name: 'basic' })

      // 1. 停用：点击取消不发请求
      await user.click(within(basicRow).getByRole('button', { name: '停用' }))
      let dialog = await screen.findByRole('alertdialog')
      expect(within(dialog).getByRole('heading', { name: '确认停用功能套餐' })).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(statusRequests).toHaveLength(0)

      // 2. 停用：确认后更新行状态为「停用」，操作按钮变为「启用」
      await user.click(within(basicRow).getByRole('button', { name: '停用' }))
      dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认停用' }))

      expect(await screen.findByText('已停用功能套餐「基础套餐（basic）」')).toBeInTheDocument()
      expect(statusRequests[0]).toEqual({ planId: PLAN_BASIC.plan_id, status: PlanStatus.disabled })
      await waitFor(() => {
        const refreshedRow = within(table).getByRole('row', { name: 'basic' })
        expect(within(refreshedRow).getByText('停用')).toBeInTheDocument()
        expect(within(refreshedRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
      })

      // 3. 启用：确认后恢复为「启用」
      const disabledRow = within(table).getByRole('row', { name: 'basic' })
      await user.click(within(disabledRow).getByRole('button', { name: '启用' }))
      dialog = await screen.findByRole('alertdialog')
      expect(within(dialog).getByRole('heading', { name: '确认启用功能套餐' })).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '确认启用' }))

      expect(await screen.findByText('已启用功能套餐「基础套餐（basic）」')).toBeInTheDocument()
      expect(statusRequests[1]).toEqual({ planId: PLAN_BASIC.plan_id, status: PlanStatus.enabled })
      await waitFor(() => {
        const refreshedRow = within(table).getByRole('row', { name: 'basic' })
        expect(within(refreshedRow).getByText('启用')).toBeInTheDocument()
        expect(within(refreshedRow).getByRole('button', { name: '停用' })).toBeInTheDocument()
      })

      // 4. 错误码 NOT_FOUND：按 code 提示中文（不泄露原始 message）并自动刷新列表
      shouldReturnNotFound = true
      const callsBeforeError = listCalls
      const enabledRow = within(table).getByRole('row', { name: 'basic' })
      await user.click(within(enabledRow).getByRole('button', { name: '停用' }))
      dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认停用' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('该功能套餐不存在或已被变更，已自动刷新列表')
      expect(screen.queryByText('RAW_NOT_FOUND_MUST_NOT_APPEAR')).not.toBeInTheDocument()
      await waitFor(() => {
        expect(listCalls).toBeGreaterThan(callsBeforeError)
        expect(screen.getByText('暂无功能套餐数据')).toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('<Can permission> 权限控制：仅授予部分权限码时精确隐藏无权按钮；非平台会话被路由守卫拦截', async () => {
    server.use(
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
    )

    // 仅授予只读与编辑权限，无新建和启停权限
    const first = mountPlansApp('/platform/plans', ['platform:plan:read', 'platform:plan:update'])
    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      const row = within(table).getByRole('row', { name: 'basic' })

      expect(screen.queryByRole('button', { name: '新建套餐' })).not.toBeInTheDocument()
      expect(within(row).getByRole('button', { name: '编辑' })).toBeInTheDocument()
      expect(within(row).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
    } finally {
      first.unmount()
      first.manager.dispose()
    }

    // 仅授予只读权限：全部写操作按钮均不渲染
    act(() => {
      sessionStore.getState().reset()
    })
    const second = mountPlansApp('/platform/plans', ['platform:plan:read'])
    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      const row = within(table).getByRole('row', { name: 'basic' })

      expect(screen.queryByRole('button', { name: '新建套餐' })).not.toBeInTheDocument()
      expect(within(row).queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
      expect(within(row).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
      expect(within(row).getByText('—')).toBeInTheDocument()
    } finally {
      second.unmount()
      second.manager.dispose()
    }

    // 非 platform 会话访问 /platform/plans 被 _platform 守卫拦截且不请求列表
    act(() => {
      sessionStore.getState().reset()
    })
    let listCalledForNonPlatform = 0
    server.use(
      http.get('*/api/v1/platform/plans', () => {
        listCalledForNonPlatform += 1
        return HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
    )
    const third = mountPlansApp('/platform/plans', [], SessionType.pending_tenant)
    try {
      await waitFor(() => {
        expect(third.router.state.location.pathname).toBe('/')
      })
      expect(screen.queryByRole('grid', { name: '功能套餐列表' })).not.toBeInTheDocument()
      expect(listCalledForNonPlatform).toBe(0)
    } finally {
      third.unmount()
      third.manager.dispose()
    }
  })

  test('编辑弹窗：409 OBJECT_VERSION_CONFLICT 后重拉详情返回 500 时提示刷新失败且不误报已刷新', async () => {
    const user = userEvent.setup()
    let getPlanCalls = 0
    const detailV1: PlanDetailResponse = {
      ...PLAN_BASIC,
      permission_codes: ['tenant:user:read'],
      permission_count: 1,
      version: 1,
    }

    server.use(
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/permission-options', () =>
        HttpResponse.json(SAMPLE_PERMISSION_GROUPS, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/:plan_id', () => {
        getPlanCalls += 1
        if (getPlanCalls === 1) {
          return HttpResponse.json(detailV1, { status: 200 })
        }
        return HttpResponse.json(
          { code: ErrorCode.INTERNAL_ERROR, message: '服务端临时异常', detail: null },
          { status: 500 },
        )
      }),
      http.put('*/api/v1/platform/plans/:plan_id', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: '版本冲突',
            detail: { current_version: 2 },
          },
          { status: 409 },
        ),
      ),
    )

    const { manager } = mountPlansApp()
    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })
      const basicRow = within(table).getByRole('row', { name: 'basic' })
      await user.click(within(basicRow).getByRole('button', { name: '编辑' }))

      const modal = await screen.findByRole('dialog')
      expect(await within(modal).findByText('版本号 v1')).toBeInTheDocument()

      await user.click(within(modal).getByRole('button', { name: '保存修改' }))

      expect(await within(modal).findByText('刷新最新详情失败，请关闭弹窗后重试。')).toBeInTheDocument()
      expect(
        within(modal).queryByText('已自动重新拉取最新套餐详情并更新表单内容，请核对后重新保存。'),
      ).not.toBeInTheDocument()
      expect(getPlanCalls).toBe(2)
    } finally {
      manager.dispose()
    }
  })

  test('PlanFormModal：渲染「基础资源与 AI 配额」与「分析平台商业配额（Q55）」分区，新建与编辑均校验并提交 5 项 Q55 配额', async () => {
    const user = userEvent.setup()
    const createdPayloads: CreatePlanRequest[] = []
    const updatedPayloads: UpdatePlanRequest[] = []

    const editableDetail: PlanDetailResponse = {
      ...PLAN_BASIC,
      permission_codes: ['tenant:user:read'],
      permission_count: 1,
      version: 3,
    }

    server.use(
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json({ items: [PLAN_BASIC], total: 1, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/permission-options', () =>
        HttpResponse.json(SAMPLE_PERMISSION_GROUPS, { status: 200 }),
      ),
      http.get('*/api/v1/platform/plans/:plan_id', () => HttpResponse.json(editableDetail, { status: 200 })),
      http.post('*/api/v1/platform/plans', async ({ request }) => {
        const body = (await request.json()) as CreatePlanRequest
        createdPayloads.push(body)
        return HttpResponse.json(
          {
            ...responseExamples.createPlan['201'],
            code: body.code,
            name: body.name,
            quotas: {
              max_users: body.quotas?.max_users ?? 200,
              storage_quota_gb: body.quotas?.storage_quota_gb ?? 10,
              max_concurrent_tasks: body.quotas?.max_concurrent_tasks ?? 5,
              ai_monthly_token_quota: body.quotas?.ai_monthly_token_quota ?? 5000000,
              ai_requests_per_user_per_minute: body.quotas?.ai_requests_per_user_per_minute ?? 10,
              max_analysis_projects: body.quotas?.max_analysis_projects ?? 50,
              max_analysis_concurrent_runs: body.quotas?.max_analysis_concurrent_runs ?? 6,
              max_analysis_schedules: body.quotas?.max_analysis_schedules ?? 20,
              max_analysis_share_links: body.quotas?.max_analysis_share_links ?? 20,
              analysis_history_retention_days: body.quotas?.analysis_history_retention_days ?? 90,
            },
          },
          { status: 201 },
        )
      }),
      http.put('*/api/v1/platform/plans/:plan_id', async ({ request }) => {
        const body = (await request.json()) as UpdatePlanRequest
        updatedPayloads.push(body)
        return HttpResponse.json(
          {
            ...editableDetail,
            name: body.name,
            quotas: {
              max_users: body.quotas.max_users ?? 200,
              storage_quota_gb: body.quotas.storage_quota_gb ?? 10,
              max_concurrent_tasks: body.quotas.max_concurrent_tasks ?? 5,
              ai_monthly_token_quota: body.quotas.ai_monthly_token_quota ?? 5000000,
              ai_requests_per_user_per_minute: body.quotas.ai_requests_per_user_per_minute ?? 10,
              max_analysis_projects: body.quotas.max_analysis_projects ?? 50,
              max_analysis_concurrent_runs: body.quotas.max_analysis_concurrent_runs ?? 6,
              max_analysis_schedules: body.quotas.max_analysis_schedules ?? 20,
              max_analysis_share_links: body.quotas.max_analysis_share_links ?? 20,
              analysis_history_retention_days: body.quotas.analysis_history_retention_days ?? 90,
            },
            permission_codes: body.permission_codes,
            permission_count: body.permission_codes.length,
            version: body.version + 1,
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountPlansApp()

    try {
      const table = await screen.findByRole('grid', { name: '功能套餐列表' })

      // 1. 新建弹窗：验证两个视觉分区标题、5 项 Q55 默认值与内嵌单位、越界校验拦截以及修改后提交载荷
      await user.click(screen.getByRole('button', { name: '新建套餐' }))
      const createModal = await screen.findByRole('dialog')
      expect(within(createModal).getByRole('heading', { name: '基础资源与 AI 配额' })).toBeInTheDocument()
      expect(within(createModal).getByRole('heading', { name: '分析平台商业配额（Q55）' })).toBeInTheDocument()

      const analysisSection = within(createModal)
        .getByRole('heading', { name: '分析平台商业配额（Q55）' })
        .closest('section')
      expect(analysisSection).not.toBeNull()
      const q55Scope = within(analysisSection as HTMLElement)

      const projectsInput = q55Scope.getByLabelText(/最大活跃分析项目数/)
      const concurrentRunsInput = q55Scope.getByLabelText(/最大分析并发运行数/)
      const schedulesInput = q55Scope.getByLabelText(/最大启用后台调度数/)
      const shareLinksInput = q55Scope.getByLabelText(/最大有效外部分享链接数/)
      const retentionInput = q55Scope.getByLabelText(/分析历史版本留存天数/)

      expect(projectsInput).toHaveValue('50')
      expect(concurrentRunsInput).toHaveValue('6')
      expect(schedulesInput).toHaveValue('20')
      expect(shareLinksInput).toHaveValue('20')
      expect(retentionInput).toHaveValue('90')

      for (const [inputEl, expectedUnit] of [
        [projectsInput, '个'],
        [concurrentRunsInput, '个'],
        [schedulesInput, '个'],
        [shareLinksInput, '条'],
        [retentionInput, '天'],
      ] as const) {
        const group = inputEl.closest('[data-slot="input-group"]')
        expect(group).not.toBeNull()
        expect(group?.querySelector('[data-slot="input-group-suffix"]')).toHaveTextContent(expectedUnit)
      }

      await user.type(within(createModal).getByLabelText(/套餐编码/), 'analytics_pro')
      await user.type(within(createModal).getByLabelText(/套餐名称/), '分析专业版')

      // Q55 越界值立即拦截提交
      await user.clear(projectsInput)
      await user.type(projectsInput, '0')
      expect(await q55Scope.findByText('最大活跃分析项目数须为 1 至 10,000 之间的整数')).toBeInTheDocument()

      await user.clear(retentionInput)
      await user.type(retentionInput, '3')
      expect(await q55Scope.findByText('分析历史版本留存天数须为 7 至 3,650 之间的整数')).toBeInTheDocument()

      await user.click(within(createModal).getByRole('button', { name: '确认创建' }))
      expect(createdPayloads).toHaveLength(0)

      // 填入合法 Q55 值并提交
      await user.clear(projectsInput)
      await user.type(projectsInput, '120')
      await user.clear(concurrentRunsInput)
      await user.type(concurrentRunsInput, '12')
      await user.clear(schedulesInput)
      await user.type(schedulesInput, '40')
      await user.clear(shareLinksInput)
      await user.type(shareLinksInput, '35')
      await user.clear(retentionInput)
      await user.type(retentionInput, '180')

      await user.click(within(createModal).getByRole('button', { name: '确认创建' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(createdPayloads).toHaveLength(1)
      expect(createdPayloads[0]?.quotas).toMatchObject({
        max_analysis_projects: 120,
        max_analysis_concurrent_runs: 12,
        max_analysis_schedules: 40,
        max_analysis_share_links: 35,
        analysis_history_retention_days: 180,
      })

      // 2. 编辑弹窗：验证分区渲染、回显 5 项 Q55 配额、校验边界（含 0 值与超上限拦截）与 PUT 载荷
      const basicRow = within(table).getByRole('row', { name: 'basic' })
      await user.click(within(basicRow).getByRole('button', { name: '编辑' }))

      const editModal = await screen.findByRole('dialog')
      expect(await within(editModal).findByText('版本号 v3')).toBeInTheDocument()
      expect(within(editModal).getByRole('heading', { name: '基础资源与 AI 配额' })).toBeInTheDocument()
      expect(within(editModal).getByRole('heading', { name: '分析平台商业配额（Q55）' })).toBeInTheDocument()

      const editAnalysisSection = within(editModal)
        .getByRole('heading', { name: '分析平台商业配额（Q55）' })
        .closest('section')
      expect(editAnalysisSection).not.toBeNull()
      const editQ55 = within(editAnalysisSection as HTMLElement)

      const editProjects = editQ55.getByLabelText(/最大活跃分析项目数/)
      const editConcurrent = editQ55.getByLabelText(/最大分析并发运行数/)
      const editSchedules = editQ55.getByLabelText(/最大启用后台调度数/)
      const editShareLinks = editQ55.getByLabelText(/最大有效外部分享链接数/)
      const editRetention = editQ55.getByLabelText(/分析历史版本留存天数/)

      expect(editProjects).toHaveValue('50')
      expect(editConcurrent).toHaveValue('6')
      expect(editSchedules).toHaveValue('20')
      expect(editShareLinks).toHaveValue('20')
      expect(editRetention).toHaveValue('90')

      await user.clear(editConcurrent)
      await user.type(editConcurrent, '101')
      expect(await editQ55.findByText('最大分析并发运行数须为 1 至 100 之间的整数')).toBeInTheDocument()
      await user.click(within(editModal).getByRole('button', { name: '保存修改' }))
      expect(updatedPayloads).toHaveLength(0)

      await user.clear(editProjects)
      await user.type(editProjects, '80')
      await user.clear(editConcurrent)
      await user.type(editConcurrent, '8')
      await user.clear(editSchedules)
      await user.type(editSchedules, '0')
      await user.clear(editShareLinks)
      await user.type(editShareLinks, '0')
      await user.clear(editRetention)
      await user.type(editRetention, '365')

      await user.click(within(editModal).getByRole('button', { name: '保存修改' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(updatedPayloads).toHaveLength(1)
      expect(updatedPayloads[0]).toMatchObject({
        version: 3,
        quotas: {
          max_analysis_projects: 80,
          max_analysis_concurrent_runs: 8,
          max_analysis_schedules: 0,
          max_analysis_share_links: 0,
          analysis_history_retention_days: 365,
        },
      })
    } finally {
      manager.dispose()
    }
  })
})
