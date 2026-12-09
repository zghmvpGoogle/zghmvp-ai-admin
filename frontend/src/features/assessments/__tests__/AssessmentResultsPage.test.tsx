import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  ErrorCode,
  ExportJobStatus,
  ExportScope,
  FieldPolicyLevel,
  SessionType,
  type AssessmentResultBatchOption,
  type AssessmentResultBatchSummary,
  type AssessmentResultDetail,
  type AssessmentResultItem,
  type AssessmentResultListResponse,
  type AssessmentResultOptionsResponse,
  type CurrentSessionResponse,
  type ExportJobResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { AssessmentResultsPage } from '@/features/assessments/components/AssessmentResultsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_S1_ID = '00000000-0000-4000-8000-000000000201'
const DEPT_S2_ID = '00000000-0000-4000-8000-000000000202'
const DEPT_FIN_ID = '00000000-0000-4000-8000-000000000203'
const EMP_MGR_ID = '00000000-0000-4000-8000-000000000301'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const FORMULA_VER_ID = '00000000-0000-4000-8000-000000000961'
const BATCH_CURRENT_ID = '00000000-0000-4000-8000-000000000971'
const BATCH_HISTORICAL_ID = '00000000-0000-4000-8000-000000000972'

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
      username: 'mgr_east',
      display_name: '华东总监',
      email: 'east@alpha.example.com',
    },
    tenant: {
      tenant_id: TENANT_ID,
      code: 'alpha',
      name: '阿尔法集团',
    },
    employee: {
      employee_id: EMP_MGR_ID,
      employee_no: 'MGR01',
      display_name: '华东总监',
      primary_department: {
        department_id: DEPT_S1_ID,
        name: '销售一部',
      },
    },
    menus,
    permissions,
  }
}

const CURRENT_BATCH_SUMMARY: AssessmentResultBatchSummary = {
  id: BATCH_CURRENT_ID,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售部月度绩效考核方案',
  assessment_month: '2026-12',
  formula_version_id: FORMULA_VER_ID,
  formula_effective_month: '2026-12',
  formula_version_no: 2,
  is_current: true,
  completed_at: '2026-12-20T08:30:00Z',
  created_at: '2026-12-20T08:29:00Z',
}

const HISTORICAL_BATCH_SUMMARY: AssessmentResultBatchSummary = {
  id: BATCH_HISTORICAL_ID,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售部月度绩效考核方案',
  assessment_month: '2026-12',
  formula_version_id: FORMULA_VER_ID,
  formula_effective_month: '2026-12',
  formula_version_no: 1,
  is_current: false,
  completed_at: '2026-12-18T06:00:00Z',
  created_at: '2026-12-18T05:59:00Z',
}

const BATCH_OPTIONS: AssessmentResultBatchOption[] = [
  {
    ...CURRENT_BATCH_SUMMARY,
    visible_row_count: 3,
  },
  {
    ...HISTORICAL_BATCH_SUMMARY,
    visible_row_count: 3,
  },
]

const FIRST_RESULT_ITEM: AssessmentResultItem = {
  id: '00000000-0000-4000-8000-000000001001',
  batch_id: BATCH_CURRENT_ID,
  is_current_batch: true,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售部月度绩效考核方案',
  assessment_month: '2026-12',
  formula_version_id: FORMULA_VER_ID,
  formula_effective_month: '2026-12',
  formula_version_no: 2,
  employee_id: '00000000-0000-4000-8000-000000002001',
  employee_no: 'E101',
  employee_name: '王旧名',
  employee_phone: '13800130101',
  employee_phone_level: FieldPolicyLevel.plain,
  department_id: DEPT_S1_ID,
  department_name: '销售一部',
  total_score: 110.0,
  rank: 1,
  department_rank: 1,
  metric_count: 3,
  recent_trend: [
    { assessment_month: '2026-09', total_score: 96.5 },
    { assessment_month: '2026-10', total_score: 101.0 },
    { assessment_month: '2026-11', total_score: 105.5 },
    { assessment_month: '2026-12', total_score: 110.0 },
  ],
  metric_summaries: [
    {
      metric_code: 'sales_achievement',
      metric_name: '销售业绩达成',
      final_metric_score: 120.0,
      weight: 0.5,
      weighted_score: 60.0,
    },
    {
      metric_code: 'collection_ratio',
      metric_name: '回款占比得分',
      final_metric_score: 100.0,
      weight: 0.3,
      weighted_score: 30.0,
    },
    {
      metric_code: 'defect_control',
      metric_name: '客诉缺陷控制',
      final_metric_score: 100.0,
      weight: 0.2,
      weighted_score: 20.0,
    },
  ],
  calculated_at: '2026-12-20T08:30:00Z',
}

const SAMPLE_CURRENT_ITEMS: AssessmentResultItem[] = [
  FIRST_RESULT_ITEM,
  {
    id: '00000000-0000-4000-8000-000000001002',
    batch_id: BATCH_CURRENT_ID,
    is_current_batch: true,
    scheme_id: SCHEME_ID,
    scheme_code: 'sales_monthly',
    scheme_name: '销售部月度绩效考核方案',
    assessment_month: '2026-12',
    formula_version_id: FORMULA_VER_ID,
    formula_effective_month: '2026-12',
    formula_version_no: 2,
    employee_id: '00000000-0000-4000-8000-000000002002',
    employee_no: 'E201',
    employee_name: '赵华南',
    employee_phone: '138****0201',
    employee_phone_level: FieldPolicyLevel.mask,
    department_id: DEPT_S2_ID,
    department_name: '销售二部',
    total_score: 96.5,
    rank: 2,
    department_rank: 1,
    metric_count: 2,
    metric_summaries: [
      {
        metric_code: 'sales_achievement',
        metric_name: '销售业绩达成',
        final_metric_score: 105.0,
        weight: 0.5,
        weighted_score: 52.5,
      },
    ],
    calculated_at: '2026-12-20T08:30:00Z',
  },
  {
    id: '00000000-0000-4000-8000-000000001003',
    batch_id: BATCH_CURRENT_ID,
    is_current_batch: true,
    scheme_id: SCHEME_ID,
    scheme_code: 'sales_monthly',
    scheme_name: '销售部月度绩效考核方案',
    assessment_month: '2026-12',
    formula_version_id: FORMULA_VER_ID,
    formula_effective_month: '2026-12',
    formula_version_no: 2,
    employee_id: '00000000-0000-4000-8000-000000002003',
    employee_no: 'E301',
    employee_name: '周财务',
    employee_phone: null,
    employee_phone_level: FieldPolicyLevel.hide,
    department_id: DEPT_FIN_ID,
    department_name: '财务部',
    total_score: 79.5,
    rank: 3,
    department_rank: 1,
    metric_count: 1,
    metric_summaries: [],
    calculated_at: '2026-12-20T08:30:00Z',
  },
]

const SAMPLE_HISTORICAL_ITEMS: AssessmentResultItem[] = [
  {
    ...FIRST_RESULT_ITEM,
    id: '00000000-0000-4000-8000-000000001099',
    batch_id: BATCH_HISTORICAL_ID,
    is_current_batch: false,
    formula_version_no: 1,
    total_score: 104.25,
    rank: 1,
    calculated_at: '2026-12-18T06:00:00Z',
  },
]

const SAMPLE_OPTIONS: AssessmentResultOptionsResponse = {
  schemes: [{ id: SCHEME_ID, code: 'sales_monthly', name: '销售部月度绩效考核方案' }],
  months: ['2026-12'],
  batches: BATCH_OPTIONS,
  departments: [
    { department_id: DEPT_S1_ID, department_name: '销售一部' },
    { department_id: DEPT_S2_ID, department_name: '销售二部' },
    { department_id: DEPT_FIN_ID, department_name: '财务部' },
  ],
}

function createReadySessionManager(permissions: string[]): {
  manager: SessionManager
  queryClient: ReturnType<typeof createAppQueryClient>
} {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    broadcastChannel: createNoopChannel(),
    lockProvider: createInMemoryLockProvider(),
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

function renderResultsRoute(permissions: string[], initialPath = '/assessment/results') {
  const { manager, queryClient } = createReadySessionManager(permissions)
  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { router, manager, queryClient }
}

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  while (activeManagers.length > 0) {
    activeManagers.pop()?.dispose()
  }
  server.resetHandlers()
  setDefaultApiRuntime(null)
  act(() => {
    sessionStore.getState().reset()
  })
  window.localStorage.clear()
})

afterAll(() => {
  server.close()
})

describe('AssessmentResultsPage 考核结果查询页', () => {
  it('展示当前生效批次结果、同页多域字段策略（明文/脱敏/隐藏）与右侧固定操作列及得分下钻弹窗', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: SAMPLE_CURRENT_ITEMS,
          total: SAMPLE_CURRENT_ITEMS.length,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
      http.get(`*/api/v1/tenant/assessments/results/${FIRST_RESULT_ITEM.id}`, () =>
        HttpResponse.json<AssessmentResultDetail>({
          id: FIRST_RESULT_ITEM.id,
          batch_id: BATCH_CURRENT_ID,
          is_current_batch: true,
          scheme_id: SCHEME_ID,
          scheme_code: 'sales_monthly',
          scheme_name: '销售部月度绩效考核方案',
          assessment_month: '2026-12',
          employee_id: FIRST_RESULT_ITEM.employee_id,
          employee_no: 'E101',
          employee_name: '王旧名',
          employee_phone: '13800130101',
          employee_phone_level: FieldPolicyLevel.plain,
          department_id: DEPT_S1_ID,
          department_name: '销售一部',
          total_score: 110.0,
          rank: 1,
          department_rank: 1,
          calculated_at: '2026-12-20T08:30:00Z',
          batch_completed_at: '2026-12-20T08:30:00Z',
          formula_version: {
            formula_version_id: FORMULA_VER_ID,
            version_no: 2,
            effective_month: '2026-12',
            published_at: '2026-12-01T08:00:00Z',
            formula_sha256: 'a'.repeat(64),
            formula_name: '销售部月度绩效考核公式',
            precision_scale: 2,
            normalize_weights: false,
            min_total_score: 0.0,
            max_total_score: 120.0,
          },
          input_snapshot: {
            input_snapshot_storage_key: `tenants/${TENANT_ID}/business_attachment/2026/12/snap-001`,
            input_snapshot_sha256: 'b'.repeat(64),
            input_row_count: 3,
          },
          metrics: [
            {
              metric_code: 'sales_achievement',
              metric_name: '销售业绩达成',
              raw_values: { sales_actual: 125000, sales_target: 100000 },
              raw_inputs: [
                { column_name: 'sales_actual', label: '实际销售额', value: 125000 },
                { column_name: 'sales_target', label: '目标销售额', value: 100000 },
              ],
              achievement_rate: 1.25,
              unclamped_score: 120.0,
              final_metric_score: 120.0,
              weight: 0.5,
              weighted_score: 60.0,
              source_excerpt: '按实际销售额与目标销售额比值线性插值计分。',
              calculation_steps: [
                {
                  step_no: 1,
                  op: 'achievement_rate',
                  op_label: '达成率计算',
                  description: '正向指标达成率：实际销售额（125,000）÷ 目标销售额（100,000）= 1.25（125%）',
                  input_value: null,
                  output_value: 1.25,
                },
              ],
            },
          ],
        }),
      ),
    )

    renderResultsRoute(['assessment:result:read'])

    await screen.findByText('王旧名')
    const table = screen.getByRole('grid', { name: '月度考核结果列表' })
    expect(within(table).getByText('王旧名')).toBeInTheDocument()
    expect(within(table).getByText('E101')).toBeInTheDocument()
    expect(within(table).getByText('销售一部')).toBeInTheDocument()
    expect(within(table).getByText('110.00')).toBeInTheDocument()

    // ADR 0003 同页多域字段策略：明文 + 脱敏 + 隐藏并存，前端绝不统一篡改
    expect(within(table).getByText('13800130101')).toBeInTheDocument()
    expect(within(table).getByText('138****0201')).toBeInTheDocument()
    expect(within(table).getByText('脱敏')).toBeInTheDocument()
    expect(within(table).getByText('已隐藏')).toBeInTheDocument()

    // 右侧固定操作列与单行横排校验
    const actionHeader = within(table).getByRole('columnheader', { name: '操作' })
    expect(actionHeader.className).toContain('sticky')
    expect(actionHeader.className).toContain('right-0')

    const detailButtons = within(table).getAllByRole('button', { name: '得分下钻' })
    const firstDetailBtn = detailButtons[0]
    expect(firstDetailBtn).toBeDefined()
    const firstActionContainer = firstDetailBtn?.parentElement
    expect(firstActionContainer?.className).toContain('flex-nowrap')
    expect(firstActionContainer?.className).toContain('whitespace-nowrap')

    // 点击「得分下钻」打开居中弹窗展示逐指标计算步骤与追溯信息
    if (firstDetailBtn) {
      await user.click(firstDetailBtn)
    }
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('得分下钻明细')).toBeInTheDocument()
    expect(await within(dialog).findByText('销售业绩达成')).toBeInTheDocument()
    expect(
      within(dialog).getByText('正向指标达成率：实际销售额（125,000）÷ 目标销售额（100,000）= 1.25（125%）'),
    ).toBeInTheDocument()
    expect(within(dialog).getByText('3 行')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '关闭' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
  })

  it('支持切换历史批次、展示历史提示横幅并一键切回当前生效批次', async () => {
    const user = userEvent.setup()
    const capturedBatchIds: Array<string | null> = []

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', ({ request }) => {
        const url = new URL(request.url)
        const batchId = url.searchParams.get('batch_id')
        capturedBatchIds.push(batchId)
        if (batchId === BATCH_HISTORICAL_ID) {
          return HttpResponse.json<AssessmentResultListResponse>({
            items: SAMPLE_HISTORICAL_ITEMS,
            total: 1,
            page: 1,
            page_size: 20,
            active_batch: HISTORICAL_BATCH_SUMMARY,
          })
        }
        return HttpResponse.json<AssessmentResultListResponse>({
          items: SAMPLE_CURRENT_ITEMS,
          total: SAMPLE_CURRENT_ITEMS.length,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        })
      }),
    )

    renderResultsRoute(['assessment:result:read'], `/assessment/results?batch_id=${BATCH_HISTORICAL_ID}`)

    expect(await screen.findByText('正在查看历史计算批次')).toBeInTheDocument()
    expect(await screen.findByText('104.25')).toBeInTheDocument()
    expect(capturedBatchIds).toContain(BATCH_HISTORICAL_ID)

    // 点击「切回当前生效批次」移除 batch_id 并恢复当前生效批次结果
    await user.click(screen.getByRole('button', { name: '切回当前生效批次' }))
    await waitFor(() => {
      expect(screen.queryByText('正在查看历史计算批次')).not.toBeInTheDocument()
      expect(screen.getByText('110.00')).toBeInTheDocument()
    })
  })

  it('支持关键字筛选、分数区间校验、服务端排序与服务端分页', async () => {
    const user = userEvent.setup()
    const requests: URLSearchParams[] = []

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', ({ request }) => {
        const url = new URL(request.url)
        requests.push(url.searchParams)
        return HttpResponse.json<AssessmentResultListResponse>({
          items: SAMPLE_CURRENT_ITEMS,
          total: 45,
          page: Number(url.searchParams.get('page') ?? '1'),
          page_size: Number(url.searchParams.get('page_size') ?? '20'),
          active_batch: CURRENT_BATCH_SUMMARY,
        })
      }),
    )

    renderResultsRoute(['assessment:result:read'])

    await screen.findByText('王旧名')

    // 1) 输入关键字查询
    const kwInput = screen.getByLabelText('按员工姓名或工号搜索')
    await user.type(kwInput, 'E101')
    await user.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(requests.some((p) => p.get('keyword') === 'E101')).toBe(true)
    })

    // 2) 展开更多筛选项，输入非法分数区间（最低分 > 最高分）在客户端直接提示且不触发非法请求
    await user.click(screen.getByRole('button', { name: '展开' }))
    const minInput = screen.getByLabelText('最低分')
    const maxInput = screen.getByLabelText('最高分')
    await user.clear(minInput)
    await user.type(minInput, '100')
    await user.clear(maxInput)
    await user.type(maxInput, '60')
    await user.click(screen.getByRole('button', { name: '查询' }))

    expect(await screen.findByText('最低分不能大于最高分')).toBeInTheDocument()
    expect(requests.some((p) => p.get('min_score') === '100' && p.get('max_score') === '60')).toBe(false)

    // 修正分数区间后提交查询
    await user.clear(minInput)
    await user.type(minInput, '80')
    await user.clear(maxInput)
    await user.type(maxInput, '120')
    await user.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(requests.some((p) => p.get('min_score') === '80' && p.get('max_score') === '120')).toBe(true)
    })

    // 3) 点击「综合总分」列头触发服务端排序
    const scoreSortBtn = screen.getByRole('button', { name: /综合总分/ })
    await user.click(scoreSortBtn)
    await waitFor(() => {
      expect(requests.some((p) => p.get('sort_by') === 'total_score')).toBe(true)
    })

    // 4) 点击第 2 页触发服务端分页
    const page2Btn = screen.getByRole('button', { name: '2' })
    await user.click(page2Btn)
    await waitFor(() => {
      expect(requests.some((p) => p.get('page') === '2')).toBe(true)
    })
  })

  it('无数据时展示清晰空态文案，筛选空态支持一键清空筛选条件', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () =>
        HttpResponse.json<AssessmentResultOptionsResponse>({
          schemes: [],
          months: [],
          batches: [],
          departments: [],
        }),
      ),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [],
          total: 0,
          page: 1,
          page_size: 20,
          active_batch: null,
        }),
      ),
    )

    renderResultsRoute(['assessment:result:read'], '/assessment/results?keyword=不存在')

    expect(await screen.findByText('当前筛选条件下暂无匹配的考核结果')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '清空筛选条件' }))
    expect(await screen.findByText('暂无可查看的考核结果')).toBeInTheDocument()
  })

  it('缺少 assessment:result:read 权限时由租户布局路由守卫拦截展示无权限访问', async () => {
    renderResultsRoute(['assessment:scheme:read'])

    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()
  })

  it('结果页内置展示 <AiFilter>、导出按钮、近 6 月趋势列与得分下钻弹窗，且 403 返回结果页专属中文提示', async () => {
    const user = userEvent.setup()
    const { manager, queryClient } = createReadySessionManager([
      'assessment:result:read',
      'assessment:result:export',
      'ai:assistant:use',
    ])

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [FIRST_RESULT_ITEM],
          total: 1,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
      http.get(`*/api/v1/tenant/assessments/results/${FIRST_RESULT_ITEM.id}`, () =>
        HttpResponse.json({
          id: FIRST_RESULT_ITEM.id,
          batch_id: FIRST_RESULT_ITEM.batch_id,
          is_current_batch: true,
          scheme_id: FIRST_RESULT_ITEM.scheme_id,
          scheme_code: FIRST_RESULT_ITEM.scheme_code,
          scheme_name: FIRST_RESULT_ITEM.scheme_name,
          assessment_month: FIRST_RESULT_ITEM.assessment_month,
          employee_id: FIRST_RESULT_ITEM.employee_id,
          employee_no: FIRST_RESULT_ITEM.employee_no,
          employee_name: FIRST_RESULT_ITEM.employee_name,
          employee_phone: FIRST_RESULT_ITEM.employee_phone,
          employee_phone_level: FIRST_RESULT_ITEM.employee_phone_level,
          department_id: FIRST_RESULT_ITEM.department_id,
          department_name: FIRST_RESULT_ITEM.department_name,
          total_score: FIRST_RESULT_ITEM.total_score,
          rank: FIRST_RESULT_ITEM.rank,
          department_rank: FIRST_RESULT_ITEM.department_rank,
          calculated_at: FIRST_RESULT_ITEM.calculated_at,
          batch_completed_at: FIRST_RESULT_ITEM.calculated_at,
          formula_version: {
            formula_version_id: FIRST_RESULT_ITEM.formula_version_id,
            version_no: 1,
            effective_month: '2026-11',
            published_at: '2026-11-01T00:00:00Z',
            formula_sha256: 'a'.repeat(64),
            formula_name: '销售月度公式 v1',
            precision_scale: 2,
            normalize_weights: false,
            min_total_score: 0,
            max_total_score: 120,
          },
          input_snapshot: {
            input_snapshot_storage_key: 'snap.parquet',
            input_snapshot_sha256: 'b'.repeat(64),
            input_row_count: 1,
          },
          metrics: [],
        }),
      ),
    )

    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultsPage search={{ page: 1, page_size: 20 }} sessionManager={manager} onSearchChange={() => {}} />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('ai-filter-trigger')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '导出结果' })).toBeInTheDocument()
    expect(await screen.findByTestId(`result-trend-sparkline-${FIRST_RESULT_ITEM.id}`)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '得分下钻' }))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    unmount()

    // 验证结果接口返回 403 时展示结果页专属权限提示（绝不误报月度计算批次）
    server.use(
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json({ code: 'PERMISSION_DENIED', message: 'forbidden', detail: null }, { status: 403 }),
      ),
    )
    const { manager: deniedMgr, queryClient: deniedQc } = createReadySessionManager(['assessment:result:read'])
    render(
      <QueryClientProvider client={deniedQc}>
        <AssessmentResultsPage
          search={{ page: 1, page_size: 20 }}
          sessionManager={deniedMgr}
          onSearchChange={() => {}}
        />
      </QueryClientProvider>,
    )
    expect(await screen.findByText(/无权查看考核结果/)).toBeInTheDocument()
    expect(screen.queryByText(/无权查看月度计算批次/)).not.toBeInTheDocument()
  })

  it('结果表默认渲染「近 6 月趋势」列：>=2 期渲染纯 SVG Sparkline，<2 期降级为空破折号', async () => {
    const singlePointItem: AssessmentResultItem = {
      ...FIRST_RESULT_ITEM,
      id: '00000000-0000-4000-8000-000000001099',
      employee_id: '00000000-0000-4000-8000-000000002099',
      employee_no: 'E199',
      employee_name: '陈新员',
      rank: 2,
      recent_trend: [{ assessment_month: '2026-12', total_score: 88.0 }],
    }

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [FIRST_RESULT_ITEM, singlePointItem],
          total: 2,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
    )

    renderResultsRoute(['assessment:result:read'])

    await screen.findByText('王旧名')
    expect(screen.getByText('近 6 月趋势')).toBeInTheDocument()

    const sparkline = screen.getByTestId(`result-trend-sparkline-${FIRST_RESULT_ITEM.id}`)
    expect(sparkline.tagName.toLowerCase()).toBe('svg')
    expect(sparkline).toHaveAttribute('role', 'img')
    expect(sparkline.getAttribute('aria-label')).toContain('王旧名')
    expect(sparkline.getAttribute('aria-label')).toContain('2026-09')
    expect(sparkline.getAttribute('aria-label')).toContain('2026-12')

    const emptyTrend = screen.getByTestId(`result-trend-empty-${singlePointItem.id}`)
    expect(emptyTrend).toHaveTextContent('—')
    expect(emptyTrend.getAttribute('aria-label')).toContain('陈新员')
  })

  it('无 assessment:result:export 权限时隐藏导出按钮，有权限时展示并支持选择范围同步导出下载', async () => {
    const user = userEvent.setup()
    const capturedBodies: unknown[] = []
    const triggerDownload = vi.fn()
    const exportId = '00000000-0000-4000-8000-000000000975'

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [FIRST_RESULT_ITEM],
          total: 1,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
      http.post('*/api/v1/tenant/assessments/results/exports', async ({ request }) => {
        capturedBodies.push(await request.json())
        return HttpResponse.json<ExportJobResponse>(
          {
            export_id: exportId,
            scope: ExportScope.current_page,
            status: ExportJobStatus.ready,
            row_count: 1,
            file_name: '考核结果_20261211_180005.xlsx',
            created_at: '2026-12-11T10:00:00Z',
            finished_at: '2026-12-11T10:00:02Z',
            expires_at: '2026-12-18T10:00:02Z',
            error_message: null,
          },
          { status: 201 },
        )
      }),
      http.get(`*/api/v1/tenant/assessments/results/exports/${exportId}/file`, () => {
        return new HttpResponse(new Uint8Array([80, 75, 3, 4]), {
          status: 200,
          headers: {
            'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'Content-Disposition':
              'attachment; filename="assessment_results.xlsx"; filename*=UTF-8\'\'%E8%80%83%E6%A0%B8%E7%BB%93%E6%9E%9C_202612.xlsx',
          },
        })
      }),
    )

    // 1) 仅 assessment:result:read：不渲染导出结果按钮
    const readOnly = createReadySessionManager(['assessment:result:read'])
    const { unmount } = render(
      <QueryClientProvider client={readOnly.queryClient}>
        <AssessmentResultsPage
          search={{ page: 1, page_size: 20 }}
          sessionManager={readOnly.manager}
          onSearchChange={() => {}}
        />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('王旧名')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '导出结果' })).not.toBeInTheDocument()
    unmount()

    // 2) 具备 assessment:result:export：打开弹窗、切换“当前页”并透传当前筛选条件同步下载
    const canExport = createReadySessionManager(['assessment:result:read', 'assessment:result:export'])
    render(
      <QueryClientProvider client={canExport.queryClient}>
        <AssessmentResultsPage
          search={{
            scheme_id: SCHEME_ID,
            assessment_month: '2026-12',
            department_id: DEPT_S1_ID,
            keyword: '甲一',
            min_score: 80,
            max_score: 100,
            page: 1,
            page_size: 20,
          }}
          sessionManager={canExport.manager}
          onSearchChange={() => {}}
          triggerDownload={triggerDownload}
        />
      </QueryClientProvider>,
    )

    const exportBtn = await screen.findByRole('button', { name: '导出结果' })
    await user.click(exportBtn)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: '导出考核结果' })).toBeInTheDocument()

    // 选择“当前页”范围
    await user.click(within(dialog).getByRole('radio', { name: /当前页/ }))
    await user.click(within(dialog).getByRole('button', { name: '确认导出' }))

    expect(await within(dialog).findByText('导出成功，已开始下载')).toBeInTheDocument()
    expect(triggerDownload).toHaveBeenCalledTimes(1)
    expect(triggerDownload.mock.calls[0]?.[0]).toBeInstanceOf(Blob)
    expect(triggerDownload.mock.calls[0]?.[1]).toBe('考核结果_202612.xlsx')

    expect(capturedBodies).toEqual([
      {
        scope: ExportScope.current_page,
        query: {
          scheme_id: SCHEME_ID,
          assessment_month: '2026-12',
          department_id: DEPT_S1_ID,
          keyword: '甲一',
          min_score: 80,
          max_score: 100,
          page: 1,
          page_size: 20,
        },
      },
    ])
  })

  it('超同步上限返回 202 异步排队时展示等待进度提示与任务中心跳转按钮', async () => {
    const user = userEvent.setup()
    const onOpenTaskCenter = vi.fn()
    const asyncExportId = '00000000-0000-4000-8000-000000000976'

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [FIRST_RESULT_ITEM],
          total: 2500,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
      http.post('*/api/v1/tenant/assessments/results/exports', () =>
        HttpResponse.json<ExportJobResponse>(
          {
            export_id: asyncExportId,
            scope: ExportScope.all_filtered,
            status: ExportJobStatus.queued,
            row_count: 2500,
            file_name: null,
            created_at: '2026-12-11T10:00:00Z',
            finished_at: null,
            expires_at: null,
            error_message: null,
          },
          { status: 202 },
        ),
      ),
    )

    const { manager, queryClient } = createReadySessionManager(['assessment:result:read', 'assessment:result:export'])
    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultsPage
          search={{ page: 1, page_size: 20 }}
          sessionManager={manager}
          onSearchChange={() => {}}
          onOpenTaskCenter={onOpenTaskCenter}
        />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByRole('button', { name: '导出结果' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '确认导出' }))

    expect(await within(dialog).findByText('正在后台生成导出文件，进度将实时推送…')).toBeInTheDocument()
    expect(within(dialog).getByText('预计导出 2,500 条记录')).toBeInTheDocument()
    expect(within(dialog).getByText('异步导出任务已进入任务中心，可前往查看进度并下载。')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '前往任务中心' }))
    expect(onOpenTaskCenter).toHaveBeenCalledTimes(1)
  })

  it('导出遇到 EXPORT_STALE、PERMISSION_DENIED、EXPORT_ROW_LIMIT_EXCEEDED 按稳定错误码展示中文提示', async () => {
    const user = userEvent.setup()
    const staleExportId = '00000000-0000-4000-8000-000000000977'

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [FIRST_RESULT_ITEM],
          total: 1,
          page: 1,
          page_size: 20,
          active_batch: CURRENT_BATCH_SUMMARY,
        }),
      ),
      http.post('*/api/v1/tenant/assessments/results/exports', () =>
        HttpResponse.json(
          {
            code: ErrorCode.PERMISSION_DENIED,
            message: 'raw backend text ignored',
            detail: null,
          },
          { status: 403 },
        ),
      ),
    )

    const { manager, queryClient } = createReadySessionManager(['assessment:result:read', 'assessment:result:export'])
    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultsPage search={{ page: 1, page_size: 20 }} sessionManager={manager} onSearchChange={() => {}} />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByRole('button', { name: '导出结果' }))
    const dialog = await screen.findByRole('dialog')

    // 1) PERMISSION_DENIED
    await user.click(within(dialog).getByRole('button', { name: '确认导出' }))
    expect(await within(dialog).findByText('无导出权限')).toBeInTheDocument()

    // 2) EXPORT_ROW_LIMIT_EXCEEDED
    server.use(
      http.post('*/api/v1/tenant/assessments/results/exports', () =>
        HttpResponse.json(
          {
            code: ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
            message: 'raw backend text ignored',
            detail: { row_count: 120000, limit: 100000 },
          },
          { status: 422 },
        ),
      ),
    )
    await user.click(within(dialog).getByRole('button', { name: '重新生成导出' }))
    expect(
      await within(dialog).findByText('导出数据行数超过单次上限（100,000 条），请缩小筛选条件'),
    ).toBeInTheDocument()

    // 3) EXPORT_STALE on download
    server.use(
      http.post('*/api/v1/tenant/assessments/results/exports', () =>
        HttpResponse.json<ExportJobResponse>(
          {
            export_id: staleExportId,
            scope: ExportScope.all_filtered,
            status: ExportJobStatus.ready,
            row_count: 1,
            file_name: '考核结果_stale.xlsx',
            created_at: '2026-12-11T10:00:00Z',
            finished_at: '2026-12-11T10:00:01Z',
            expires_at: '2026-12-18T10:00:01Z',
            error_message: null,
          },
          { status: 201 },
        ),
      ),
      http.get(`*/api/v1/tenant/assessments/results/exports/${staleExportId}/file`, () =>
        HttpResponse.json(
          {
            code: ErrorCode.EXPORT_STALE,
            message: 'raw backend stale message ignored',
            detail: { reason: 'authorization_changed' },
          },
          { status: 409 },
        ),
      ),
    )
    await user.click(within(dialog).getByRole('button', { name: '重新生成导出' }))
    expect(await within(dialog).findByText('权限已变化，请重新生成')).toBeInTheDocument()
  })
})
