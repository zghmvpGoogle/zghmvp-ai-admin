import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AssessmentDashboardScoreBucketKey,
  SessionType,
  type AssessmentDashboardOptionsResponse,
  type AssessmentDashboardResponse,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const mockChartInstances: Array<{
  setOption: ReturnType<typeof vi.fn>
  setTheme: ReturnType<typeof vi.fn>
  resize: ReturnType<typeof vi.fn>
  dispose: ReturnType<typeof vi.fn>
  on: ReturnType<typeof vi.fn>
  off: ReturnType<typeof vi.fn>
  isDisposed: ReturnType<typeof vi.fn>
}> = []

const mockInitChart = vi.fn(() => {
  const inst = {
    setOption: vi.fn(),
    setTheme: vi.fn(),
    resize: vi.fn(),
    dispose: vi.fn(),
    on: vi.fn(),
    off: vi.fn(),
    isDisposed: vi.fn(() => false),
  }
  mockChartInstances.push(inst)
  return inst
})

vi.mock('@/components/charts/echarts-runtime', () => ({
  initChart: (...args: unknown[]) => mockInitChart(...(args as [])),
}))

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_S1_ID = '00000000-0000-4000-8000-000000000201'
const DEPT_S2_ID = '00000000-0000-4000-8000-000000000202'
const EMP_MGR_ID = '00000000-0000-4000-8000-000000000301'
const SCHEME_A_ID = '00000000-0000-4000-8000-000000000951'
const SCHEME_B_ID = '00000000-0000-4000-8000-000000000952'
const FORMULA_VER_ID = '00000000-0000-4000-8000-000000000961'
const BATCH_ID = '00000000-0000-4000-8000-000000000971'

const activeManagers: SessionManager[] = []

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  const menus = []
  if (permissions.includes('assessment:dashboard:read')) {
    menus.push({ key: 'tenant.assessment.dashboard', title: '考核看板', path: '/assessment/dashboard' })
  }
  if (permissions.includes('assessment:result:read')) {
    menus.push({ key: 'tenant.assessment.results', title: '考核结果', path: '/assessment/results' })
  }
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'dash_mgr',
      display_name: '看板经理',
      email: 'dash@alpha.example.com',
    },
    tenant: {
      tenant_id: TENANT_ID,
      code: 'alpha',
      name: '阿尔法集团',
    },
    employee: {
      employee_id: EMP_MGR_ID,
      employee_no: 'MGR02',
      display_name: '看板经理',
      primary_department: {
        department_id: DEPT_S1_ID,
        name: '销售一部',
      },
    },
    menus,
    permissions,
  }
}

const SAMPLE_OPTIONS: AssessmentDashboardOptionsResponse = {
  schemes: [
    { id: SCHEME_A_ID, code: 'sales_monthly', name: '销售部月度绩效考核方案' },
    { id: SCHEME_B_ID, code: 'ops_monthly', name: '运营部月度绩效考核方案' },
  ],
  months: ['2026-12', '2026-11'],
  default_scheme_id: SCHEME_A_ID,
  default_month: '2026-12',
}

const SAMPLE_DASHBOARD: AssessmentDashboardResponse = {
  has_data: true,
  scheme_id: SCHEME_A_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售部月度绩效考核方案',
  assessment_month: '2026-12',
  batch: {
    id: BATCH_ID,
    scheme_id: SCHEME_A_ID,
    scheme_code: 'sales_monthly',
    scheme_name: '销售部月度绩效考核方案',
    assessment_month: '2026-12',
    formula_version_id: FORMULA_VER_ID,
    formula_effective_month: '2026-12',
    formula_version_no: 2,
    is_current: true,
    completed_at: '2026-12-20T09:15:00Z',
    created_at: '2026-12-20T09:10:00Z',
  },
  kpi: {
    participant_count: 24,
    avg_score: 86.45,
    median_score: 87.2,
    max_score: 109.0,
    min_score: 58.5,
    previous_month: '2026-11',
    previous_participant_count: 22,
    participant_count_delta: 2,
    previous_avg_score: 83.1,
    avg_score_delta: 3.35,
    previous_median_score: 84.0,
    median_score_delta: 3.2,
    previous_max_score: 104.0,
    max_score_delta: 5.0,
    previous_min_score: 56.0,
    min_score_delta: 2.5,
  },
  score_distribution: [
    {
      key: AssessmentDashboardScoreBucketKey.lt_10,
      label: '10 分以下',
      min_score: null,
      max_score: 10.0,
      count: 0,
      ratio: 0,
    },
    {
      key: AssessmentDashboardScoreBucketKey['10_19'],
      label: '10–19 分',
      min_score: 10.0,
      max_score: 20.0,
      count: 0,
      ratio: 0,
    },
    {
      key: AssessmentDashboardScoreBucketKey['20_29'],
      label: '20–29 分',
      min_score: 20.0,
      max_score: 30.0,
      count: 0,
      ratio: 0,
    },
    {
      key: AssessmentDashboardScoreBucketKey['30_39'],
      label: '30–39 分',
      min_score: 30.0,
      max_score: 40.0,
      count: 0,
      ratio: 0,
    },
    {
      key: AssessmentDashboardScoreBucketKey['40_49'],
      label: '40–49 分',
      min_score: 40.0,
      max_score: 50.0,
      count: 0,
      ratio: 0,
    },
    {
      key: AssessmentDashboardScoreBucketKey['50_59'],
      label: '50–59 分',
      min_score: 50.0,
      max_score: 60.0,
      count: 1,
      ratio: 0.0417,
    },
    {
      key: AssessmentDashboardScoreBucketKey['60_69'],
      label: '60–69 分',
      min_score: 60.0,
      max_score: 70.0,
      count: 2,
      ratio: 0.0833,
    },
    {
      key: AssessmentDashboardScoreBucketKey['70_79'],
      label: '70–79 分',
      min_score: 70.0,
      max_score: 80.0,
      count: 4,
      ratio: 0.1667,
    },
    {
      key: AssessmentDashboardScoreBucketKey['80_89'],
      label: '80–89 分',
      min_score: 80.0,
      max_score: 90.0,
      count: 9,
      ratio: 0.375,
    },
    {
      key: AssessmentDashboardScoreBucketKey['90_100'],
      label: '90–100 分',
      min_score: 90.0,
      max_score: 100.0,
      count: 6,
      ratio: 0.25,
    },
    {
      key: AssessmentDashboardScoreBucketKey.gt_100,
      label: '100 分以上',
      min_score: 100.0,
      max_score: null,
      count: 2,
      ratio: 0.0833,
    },
  ],
  department_averages: [
    {
      department_id: DEPT_S1_ID,
      department_name: '销售一部',
      participant_count: 14,
      avg_score: 90.15,
      max_score: 109.0,
      min_score: 72.0,
    },
    {
      department_id: DEPT_S2_ID,
      department_name: '销售二部',
      participant_count: 10,
      avg_score: 81.27,
      max_score: 96.0,
      min_score: 58.5,
    },
  ],
  monthly_trend: [
    { assessment_month: '2026-10', avg_score: 80.5, median_score: 81.0, participant_count: 20 },
    { assessment_month: '2026-11', avg_score: 83.1, median_score: 84.0, participant_count: 22 },
    { assessment_month: '2026-12', avg_score: 86.45, median_score: 87.2, participant_count: 24 },
  ],
}

const EMPTY_DASHBOARD: AssessmentDashboardResponse = {
  has_data: false,
  scheme_id: SCHEME_A_ID,
  scheme_code: null,
  scheme_name: null,
  assessment_month: '2026-01',
  batch: null,
  kpi: { participant_count: 0 },
  score_distribution: [],
  department_averages: [],
  monthly_trend: [],
}

function createReadySessionManager(permissions: string[]): {
  manager: SessionManager
  queryClient: ReturnType<typeof createAppQueryClient>
} {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    queryClient,
    store: sessionStore,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  activeManagers.push(manager)
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeTenantSession(permissions)
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/announcements/pending', () => HttpResponse.json({ items: [], total: 0 })),
    http.get('*/api/v1/notifications/unread-count', () => HttpResponse.json({ unread_count: 0 })),
    http.get('*/api/v1/tasks/my', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
  )

  manager.store.getState().setAccessToken('test-access-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)
  return { manager, queryClient }
}

function renderDashboardRoute(permissions: string[], initialPath = '/assessment/dashboard') {
  const { manager, queryClient } = createReadySessionManager(permissions)
  const history = createMemoryHistory({ initialEntries: [initialPath] })
  const router = createAppRouter({ sessionManager: manager, queryClient, history })
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { ...rendered, manager, queryClient, router }
}

beforeAll(() => {
  server.listen()
})

beforeEach(() => {
  vi.clearAllMocks()
  mockChartInstances.length = 0
})

afterEach(() => {
  server.resetHandlers()
  setDefaultApiRuntime(null)
  for (const mgr of activeManagers.splice(0, activeManagers.length)) {
    mgr.dispose()
  }
  act(() => {
    sessionStore.getState().reset()
  })
  window.localStorage.clear()
})

afterAll(() => {
  server.close()
})

describe('AssessmentDashboardPage 考核看板页', () => {
  it('展示 5 张 KPI 指标卡（含上月环比）、3 张 ECharts 图表，并支持切换方案刷新数据', async () => {
    const user = userEvent.setup()
    const dashboardRequests: URLSearchParams[] = []

    server.use(
      http.get('*/api/v1/tenant/assessments/dashboard/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/dashboard', ({ request }) => {
        const url = new URL(request.url)
        dashboardRequests.push(url.searchParams)
        return HttpResponse.json(SAMPLE_DASHBOARD)
      }),
    )

    renderDashboardRoute(['assessment:dashboard:read'])

    expect(await screen.findByRole('heading', { name: '考核看板' })).toBeInTheDocument()

    // 1) 校验 5 张 KPI 指标卡数值、单位与环比
    const kpiCount = screen.getByTestId('kpi-participant-count')
    expect(await within(kpiCount).findByText('参评人数')).toBeInTheDocument()
    expect(within(kpiCount).getByText('24')).toBeInTheDocument()
    expect(within(kpiCount).getByText('+2 人')).toBeInTheDocument()

    const kpiAvg = screen.getByTestId('kpi-avg-score')
    expect(within(kpiAvg).getByText('平均分')).toBeInTheDocument()
    expect(within(kpiAvg).getByText('86.45')).toBeInTheDocument()
    expect(within(kpiAvg).getByText('+3.35 分')).toBeInTheDocument()

    const kpiMedian = screen.getByTestId('kpi-median-score')
    expect(within(kpiMedian).getByText('中位数')).toBeInTheDocument()
    expect(within(kpiMedian).getByText('87.20')).toBeInTheDocument()

    const kpiMax = screen.getByTestId('kpi-max-score')
    expect(within(kpiMax).getByText('最高分')).toBeInTheDocument()
    expect(within(kpiMax).getByText('109.00')).toBeInTheDocument()

    const kpiMin = screen.getByTestId('kpi-min-score')
    expect(within(kpiMin).getByText('最低分')).toBeInTheDocument()
    expect(within(kpiMin).getByText('58.50')).toBeInTheDocument()

    // 2) 校验 3 张图表容器渲染并异步初始化 3 个 ECharts 实例
    expect(screen.getByTestId('chart-score-distribution')).toBeInTheDocument()
    expect(screen.getByTestId('chart-department-comparison')).toBeInTheDocument()
    expect(screen.getByTestId('chart-monthly-trend')).toBeInTheDocument()

    await waitFor(() => {
      expect(mockInitChart).toHaveBeenCalledTimes(3)
    })
    for (const inst of mockChartInstances) {
      expect(inst.setOption).toHaveBeenCalled()
    }

    // 3) 切换方案触发重新请求携带新 scheme_id
    const schemeTrigger = screen.getByRole('button', { name: /选择考核方案/ })
    await user.click(schemeTrigger)
    const optionB = await screen.findByRole('option', { name: /运营部月度绩效考核方案/ })
    await user.click(optionB)

    await waitFor(() => {
      expect(dashboardRequests.some((p) => p.get('scheme_id') === SCHEME_B_ID)).toBe(true)
    })
  })

  it('加载态渲染 5 个指标卡骨架与 3 个图表骨架，不提前初始化 ECharts', async () => {
    let resolveDashboard!: () => void
    const pendingPromise = new Promise<void>((resolve) => {
      resolveDashboard = resolve
    })

    server.use(
      http.get('*/api/v1/tenant/assessments/dashboard/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/dashboard', async () => {
        await pendingPromise
        return HttpResponse.json(SAMPLE_DASHBOARD)
      }),
    )

    renderDashboardRoute(['assessment:dashboard:read'])

    expect(await screen.findByLabelText('正在加载参评人数')).toBeInTheDocument()
    expect(screen.getByLabelText('正在加载平均分')).toBeInTheDocument()
    expect(screen.getAllByRole('status', { name: '正在加载图表数据' })).toHaveLength(3)
    expect(mockInitChart).not.toHaveBeenCalled()

    resolveDashboard()
    await waitFor(() => {
      expect(mockInitChart).toHaveBeenCalledTimes(3)
    })
  })

  it('无数据时展示清晰空态，并支持一键切回最新有效月份', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/tenant/assessments/dashboard/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/dashboard', ({ request }) => {
        const month = new URL(request.url).searchParams.get('assessment_month')
        if (month === '2026-01') {
          return HttpResponse.json(EMPTY_DASHBOARD)
        }
        return HttpResponse.json(SAMPLE_DASHBOARD)
      }),
    )

    renderDashboardRoute(
      ['assessment:dashboard:read'],
      `/assessment/dashboard?scheme_id=${SCHEME_A_ID}&assessment_month=2026-01`,
    )

    const emptyCard = await screen.findByTestId('assessment-dashboard-empty')
    expect(within(emptyCard).getByText('2026-01 暂无考核看板数据')).toBeInTheDocument()
    expect(mockInitChart).not.toHaveBeenCalled()

    const jumpBtn = within(emptyCard).getByRole('button', { name: /查看最新一期（2026-12）/ })
    await user.click(jumpBtn)

    expect(await screen.findByTestId('kpi-participant-count')).toBeInTheDocument()
    expect(within(screen.getByTestId('kpi-participant-count')).getByText('24')).toBeInTheDocument()
  })

  it('接口错误时展示中文错误提示并支持点击重新加载恢复', async () => {
    const user = userEvent.setup()
    let shouldFail = true

    server.use(
      http.get('*/api/v1/tenant/assessments/dashboard/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/dashboard', () => {
        if (shouldFail) {
          return HttpResponse.json(
            { code: 'INTERNAL_ERROR', message: '看板聚合查询失败', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json(SAMPLE_DASHBOARD)
      }),
    )

    renderDashboardRoute(['assessment:dashboard:read'])

    expect(await screen.findByText('考核看板加载失败')).toBeInTheDocument()
    shouldFail = false

    await user.click(screen.getByRole('button', { name: '重新加载' }))

    expect(await screen.findByTestId('kpi-participant-count')).toBeInTheDocument()
    expect(within(screen.getByTestId('kpi-participant-count')).getByText('24')).toBeInTheDocument()
  })

  it('缺少 assessment:dashboard:read 权限（即使持有 assessment:result:read）时由租户布局路由守卫拦截', async () => {
    renderDashboardRoute(['assessment:result:read'])

    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()
  })

  it('看板接口返回 403 时展示看板专属权限提示（绝不误报月度计算批次）', async () => {
    server.use(
      http.get('*/api/v1/tenant/assessments/dashboard/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/dashboard', () =>
        HttpResponse.json({ code: 'PERMISSION_DENIED', message: 'forbidden', detail: null }, { status: 403 }),
      ),
    )

    renderDashboardRoute(['assessment:dashboard:read'])

    expect(await screen.findByText(/无权查看考核看板/)).toBeInTheDocument()
    expect(screen.queryByText(/无权查看月度计算批次/)).not.toBeInTheDocument()
  })
})
