import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  FieldPolicyLevel,
  ListAssessmentResultsSortBy,
  ListAssessmentResultsSortOrder,
  SessionType,
  type AssessmentResultDetail,
  type AssessmentResultItem,
  type AssessmentResultListResponse,
  type AssessmentResultOptionsResponse,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import { AssessmentResultDrillDownModal } from '@/features/assessments/components/AssessmentResultDrillDownModal'
import { AssessmentResultsPage } from '@/features/assessments/components/AssessmentResultsPage'
import { ASSESSMENT_PERMISSIONS } from '@/features/assessments/constants'
import type { AssessmentResultsSearchParams } from '@/features/assessments/utils/search-params'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const SCHEME_ID = '00000000-0000-4000-8000-00000000a101'
const DEPT_SALES1_ID = '00000000-0000-4000-8000-00000000d101'
const BATCH_ID = '00000000-0000-4000-8000-00000000b101'
const RESULT_ID = '00000000-0000-4000-8000-00000000e101'
const FORMULA_VER_ID = '00000000-0000-4000-8000-00000000f101'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function buildManager(permissions: string[]) {
  const queryClient = createAppQueryClient()
  const store = createSessionStore()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  const session: CurrentSessionResponse = {
    session_type: SessionType.tenant,
    session_version: 1,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'mgr_s1',
      display_name: '销售一部经理',
      email: 'mgr@alpha.example.com',
    },
    tenant: { tenant_id: '00000000-0000-4000-8000-000000000101', code: 'alpha', name: '华东示范单位' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'MGR001',
      display_name: '销售一部经理',
      primary_department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
    },
    menus: [{ key: 'tenant.assessments.results', title: '考核结果', path: '/assessment/results' }],
    permissions,
  }
  store.getState().setAccessToken('test-token', 3600)
  store.getState().setSession(session)
  store.getState().setInitialized(true)
  setDefaultApiRuntime(manager.apiRuntime)
  return { manager, queryClient }
}

const SAMPLE_OPTIONS: AssessmentResultOptionsResponse = {
  schemes: [{ id: SCHEME_ID, code: 'sales_monthly', name: '销售月度绩效方案' }],
  months: ['2026-11'],
  batches: [],
  departments: [{ department_id: DEPT_SALES1_ID, department_name: '销售一部' }],
}

const SAMPLE_RESULT_ITEM: AssessmentResultItem = {
  id: RESULT_ID,
  batch_id: BATCH_ID,
  is_current_batch: true,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售月度绩效方案',
  assessment_month: '2026-11',
  formula_version_id: FORMULA_VER_ID,
  formula_effective_month: '2026-11',
  formula_version_no: 1,
  employee_id: '00000000-0000-4000-8000-000000000202',
  employee_no: 'EMP-101',
  employee_name: '陈高分',
  employee_phone: '138****8101',
  employee_phone_level: FieldPolicyLevel.mask,
  department_id: DEPT_SALES1_ID,
  department_name: '销售一部',
  total_score: 76.5,
  rank: 3,
  department_rank: 2,
  metric_count: 1,
  metric_summaries: [
    {
      metric_code: 'sales_achievement',
      metric_name: '销售额达成',
      final_metric_score: 76.5,
      weight: 1.0,
      weighted_score: 76.5,
    },
  ],
  calculated_at: '2026-12-01T08:00:00Z',
}

const SAMPLE_DETAIL: AssessmentResultDetail = {
  id: RESULT_ID,
  batch_id: BATCH_ID,
  is_current_batch: true,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售月度绩效方案',
  assessment_month: '2026-11',
  employee_id: '00000000-0000-4000-8000-000000000202',
  employee_no: 'EMP-101',
  employee_name: '陈高分',
  employee_phone: '138****8101',
  employee_phone_level: FieldPolicyLevel.mask,
  department_id: DEPT_SALES1_ID,
  department_name: '销售一部',
  total_score: 76.5,
  rank: 3,
  department_rank: 2,
  calculated_at: '2026-12-01T08:00:00Z',
  batch_completed_at: '2026-12-01T08:00:00Z',
  formula_version: {
    formula_version_id: FORMULA_VER_ID,
    version_no: 1,
    effective_month: '2026-11',
    published_at: '2026-11-01T08:00:00Z',
    formula_sha256: 'a'.repeat(64),
    formula_name: '销售月度公式 v1',
    precision_scale: 2,
    normalize_weights: false,
    min_total_score: 0,
    max_total_score: 120,
  },
  input_snapshot: {
    input_snapshot_storage_key: 'tenants/alpha/snap.parquet',
    input_snapshot_sha256: 'b'.repeat(64),
    input_row_count: 10,
  },
  metrics: [
    {
      metric_code: 'sales_achievement',
      metric_name: '销售额达成',
      raw_values: { sales_actual: 76500, sales_target: 100000 },
      raw_inputs: [
        { column_name: 'sales_actual', label: '实际销售额', value: 76500 },
        { column_name: 'sales_target', label: '目标销售额', value: 100000 },
      ],
      achievement_rate: 0.765,
      unclamped_score: 76.5,
      final_metric_score: 76.5,
      weight: 1.0,
      weighted_score: 76.5,
      source_excerpt: '按实际销售额除以目标销售额计算达成率。',
      calculation_steps: [
        {
          step_no: 1,
          op: 'achievement_rate',
          op_label: '达成率计算',
          description: '正向指标达成率：实际销售额（76,500）÷ 目标销售额（100,000）= 0.765（76.5%）',
          input_value: null,
          output_value: 0.765,
        },
      ],
    },
  ],
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
})

afterAll(() => {
  server.close()
})

describe('考核结果页 <AiFilter> 与下钻弹窗 <AiSummary> 集成 (#218)', () => {
  it('结果页内置 <AiFilter> 不外发 keyword、回填草稿筛选栏而不自动查询，用户核对点击查询后应用条件', async () => {
    const user = userEvent.setup()
    let capturedRequest: Record<string, unknown> | null = null
    const appliedSearches: AssessmentResultsSearchParams[] = []

    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [SAMPLE_RESULT_ITEM],
          total: 1,
          page: 1,
          page_size: 20,
          active_batch: null,
        }),
      ),
      http.post('*/api/v1/tenant/ai/list-filter', async ({ request }) => {
        capturedRequest = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          filter: {
            scheme_id: SCHEME_ID,
            assessment_month: '2026-11',
            department_id: DEPT_SALES1_ID,
            max_score: 80,
            sort_by: ListAssessmentResultsSortBy.total_score,
            sort_order: ListAssessmentResultsSortOrder.asc,
          },
          explanation: '筛选销售一部 2026-11 总分 80 分以下结果并按总分升序',
          unresolved: ['财务部不在您的可见范围内，已忽略部门条件'],
        })
      }),
    )

    const { manager, queryClient } = buildManager([ASSESSMENT_PERMISSIONS.resultRead, AI_PERMISSIONS.assistantUse])

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultsPage
          search={{ page: 1, page_size: 20, keyword: '张三 E1001' }}
          sessionManager={manager}
          onSearchChange={(next) => {
            appliedSearches.push(next)
          }}
        />
      </QueryClientProvider>,
    )

    const trigger = await screen.findByTestId('ai-filter-trigger')
    await user.click(trigger)
    await user.type(await screen.findByTestId('ai-filter-input'), '销售一部 80 分以下的人')
    await user.click(screen.getByTestId('ai-filter-generate-btn'))

    const resultBox = await screen.findByTestId('ai-filter-result')
    expect(resultBox).toHaveTextContent('考核方案：销售月度绩效方案')
    expect(resultBox).toHaveTextContent('固化部门：销售一部')
    expect(resultBox).toHaveTextContent('最高分：80 分')
    expect(resultBox).toHaveTextContent('排序字段：综合总分')
    expect(resultBox).toHaveTextContent('排序方向：升序')
    expect(screen.getByTestId('ai-filter-unresolved')).toHaveTextContent('财务部不在您的可见范围内')

    expect(capturedRequest).toMatchObject({
      page_key: 'assessments.results',
      query: '销售一部 80 分以下的人',
    })
    const sentFilter = (capturedRequest as { current_filter?: Record<string, unknown> } | null)?.current_filter
    expect(sentFilter).toBeDefined()
    expect(sentFilter).not.toHaveProperty('keyword')

    // 点击「回填到筛选栏」仅回填草稿条件，绝不自动触发查询
    await user.click(screen.getByTestId('ai-filter-apply-btn'))
    await waitFor(() => {
      expect(screen.queryByTestId('ai-filter-dialog')).not.toBeInTheDocument()
    })
    expect(appliedSearches).toHaveLength(0)

    // 用户核对后点击「查询」才提交结构化筛选参数（含 AI 建议的排序）
    await user.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(appliedSearches).toHaveLength(1)
    })
    expect(appliedSearches[0]).toEqual({
      page: 1,
      page_size: 20,
      scheme_id: SCHEME_ID,
      assessment_month: '2026-11',
      department_id: DEPT_SALES1_ID,
      max_score: 80,
      sort_by: ListAssessmentResultsSortBy.total_score,
      sort_order: ListAssessmentResultsSortOrder.asc,
    })
  })

  it('缺少 ai:assistant:use 权限时结果页隐藏 <AiFilter> 按钮', async () => {
    server.use(
      http.get('*/api/v1/tenant/assessments/results/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('*/api/v1/tenant/assessments/results', () =>
        HttpResponse.json<AssessmentResultListResponse>({
          items: [SAMPLE_RESULT_ITEM],
          total: 1,
          page: 1,
          page_size: 20,
          active_batch: null,
        }),
      ),
    )

    const { manager, queryClient } = buildManager([ASSESSMENT_PERMISSIONS.resultRead])

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultsPage search={{ page: 1, page_size: 20 }} sessionManager={manager} onSearchChange={() => {}} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('陈高分')).toBeInTheDocument()
    expect(screen.queryByTestId('ai-filter-trigger')).not.toBeInTheDocument()
  })

  it('得分下钻弹窗内置 <AiSummary> 仅提交 record_id 并展示小样本保护提示', async () => {
    const user = userEvent.setup()
    let capturedSummaryBody: Record<string, unknown> | null = null

    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, () => HttpResponse.json(SAMPLE_DETAIL)),
      http.post('*/api/v1/tenant/ai/record-summary', async ({ request }) => {
        capturedSummaryBody = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          summary_markdown: '— 小样本保护',
          suppressed: true,
          record_count: 0,
        })
      }),
    )

    const { manager, queryClient } = buildManager([ASSESSMENT_PERMISSIONS.resultRead, AI_PERMISSIONS.assistantUse])

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal
          resultId={RESULT_ID}
          initialItem={SAMPLE_RESULT_ITEM}
          sessionManager={manager}
          onClose={() => {}}
        />
      </QueryClientProvider>,
    )

    const summaryBtn = await screen.findByTestId('ai-summary-trigger-assessments.result')
    await user.click(summaryBtn)

    const dialog = await screen.findByTestId('ai-summary-dialog-assessments.result')
    expect(dialog).toHaveTextContent('已按字段策略与外发清单处理')
    const content = await screen.findByTestId('ai-summary-content-assessments.result')
    expect(content).toHaveTextContent('已核对查看权限，未调用模型')
    expect(content).toHaveTextContent('小样本保护')
    expect(content).not.toHaveTextContent('员工 #1')
    expect(capturedSummaryBody).toEqual({
      page_key: 'assessments.result',
      target: { record_id: RESULT_ID },
    })
  })
})
