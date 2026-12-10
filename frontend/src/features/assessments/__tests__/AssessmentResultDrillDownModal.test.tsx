import { QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  ErrorCode,
  FieldPolicyLevel,
  SessionType,
  type AssessmentResultDetail,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { AssessmentResultDrillDownModal } from '@/features/assessments/components/AssessmentResultDrillDownModal'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const RESULT_ID = '00000000-0000-4000-8000-000000001001'
const BATCH_ID = '00000000-0000-4000-8000-000000000971'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const FORMULA_VER_ID = '00000000-0000-4000-8000-000000000961'
const EMP_ID = '00000000-0000-4000-8000-000000002001'
const DEPT_ID = '00000000-0000-4000-8000-000000000201'
const FORMULA_SHA = 'a'.repeat(64)
const SNAPSHOT_SHA = 'b'.repeat(64)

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

function makeTenantSession(): CurrentSessionResponse {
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
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'MGR01',
      display_name: '华东总监',
      primary_department: {
        department_id: DEPT_ID,
        name: '销售一部',
      },
    },
    menus: [{ key: 'tenant.assessment.results', title: '考核结果', path: '/assessment/results' }],
    permissions: ['assessment:result:read', 'ai:assistant:use'],
  }
}

function createReadySessionManager(): {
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

  const session = makeTenantSession()
  manager.store.getState().setAccessToken('test-access-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)
  return { manager, queryClient }
}

const SAMPLE_DETAIL: AssessmentResultDetail = {
  id: RESULT_ID,
  batch_id: BATCH_ID,
  is_current_batch: true,
  scheme_id: SCHEME_ID,
  scheme_code: 'sales_monthly',
  scheme_name: '销售部月度绩效考核方案',
  assessment_month: '2026-11',
  employee_id: EMP_ID,
  employee_no: 'E101',
  employee_name: '王旧名',
  employee_phone: '138****0101',
  employee_phone_level: FieldPolicyLevel.mask,
  department_id: DEPT_ID,
  department_name: '销售一部',
  total_score: 107.5,
  rank: 1,
  department_rank: 1,
  calculated_at: '2026-11-30T10:00:00Z',
  batch_completed_at: '2026-11-30T10:00:05Z',
  formula_version: {
    formula_version_id: FORMULA_VER_ID,
    version_no: 2,
    effective_month: '2026-11',
    published_at: '2026-11-01T08:00:00Z',
    formula_sha256: FORMULA_SHA,
    formula_name: '2026 年 11 月销售月度考核方案',
    precision_scale: 2,
    normalize_weights: false,
    min_total_score: 0.0,
    max_total_score: 110.0,
  },
  input_snapshot: {
    input_snapshot_storage_key: `tenants/${TENANT_ID}/business_attachment/2026/11/snap-001`,
    input_snapshot_sha256: SNAPSHOT_SHA,
    input_row_count: 36,
  },
  metrics: [
    {
      metric_code: 'sales_achievement',
      metric_name: '销售业绩达成',
      raw_values: {
        sales_actual: 124000,
        sales_target: 100000,
        bonus_points: 10,
      },
      raw_inputs: [
        { column_name: 'sales_actual', label: '实际销售额', value: 124000 },
        { column_name: 'sales_target', label: '目标销售额', value: 100000 },
        { column_name: 'bonus_points', label: '奖惩加减分', value: 10 },
      ],
      achievement_rate: 1.24,
      unclamped_score: 122.0,
      final_metric_score: 115.0,
      weight: 0.5,
      weighted_score: 57.5,
      source_excerpt: '11 月起销售业绩权重调整为 50%，叠加奖惩分后保底 0 分、封顶 115 分。',
      calculation_steps: [
        {
          step_no: 1,
          op: 'achievement_rate',
          op_label: '达成率计算',
          description: '正向指标达成率：实际销售额（124,000）÷ 目标销售额（100,000）= 1.24（124%）',
          input_value: null,
          output_value: 1.24,
        },
        {
          step_no: 2,
          op: 'piecewise_score',
          op_label: '分段线性插值',
          description: '命中分段区间 [1, 1.3]（线性插值 100–115 分），输入值 1.24 插值计算得 112 分',
          input_value: 1.24,
          output_value: 112.0,
        },
        {
          step_no: 3,
          op: 'adjustment',
          op_label: '加减分调整',
          description: '在当前得分 112 基础上叠加「奖惩加减分」（+10），调整后得 122 分',
          input_value: 112.0,
          output_value: 122.0,
        },
        {
          step_no: 4,
          op: 'cap_floor',
          op_label: '封顶保底裁剪',
          description: '应用封顶保底规则（保底 0 分、封顶 115 分）：当前得分 122 超过上限，封顶裁剪为 115 分',
          input_value: 122.0,
          output_value: 115.0,
        },
      ],
    },
    {
      metric_code: 'collection_ratio',
      metric_name: '回款占比得分',
      raw_values: {
        collected_amount: 96000,
        billed_amount: 100000,
      },
      raw_inputs: [
        { column_name: 'collected_amount', label: '回款金额', value: 96000 },
        { column_name: 'billed_amount', label: '开票金额', value: 100000 },
      ],
      achievement_rate: 0.96,
      unclamped_score: 100.0,
      final_metric_score: 100.0,
      weight: 0.5,
      weighted_score: 50.0,
      source_excerpt: '按回款金额占开票金额比例分三档计分，权重 50%。',
      calculation_steps: [
        {
          step_no: 1,
          op: 'ratio',
          op_label: '占比计算',
          description: '计算占比：回款金额（96,000）÷ 开票金额（100,000）= 0.96（96%）',
          input_value: null,
          output_value: 0.96,
        },
        {
          step_no: 2,
          op: 'piecewise_score',
          op_label: '分段阶梯打分',
          description: '命中分段区间 ≥ 0.95（阶梯固定得分），输入值 0.96 得 100 分',
          input_value: 0.96,
          output_value: 100.0,
        },
      ],
    },
  ],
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
})

afterAll(() => {
  server.close()
})

describe('AssessmentResultDrillDownModal 得分下钻居中弹窗', () => {
  it('加载中展示骨架屏，加载完成后展示完整逐指标明细、中文步骤、公式与快照追溯及内置 <AiSummary> 按钮', async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    let resolveFetch: (() => void) | null = null

    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, async () => {
        await new Promise<void>((resolve) => {
          resolveFetch = resolve
        })
        return HttpResponse.json<AssessmentResultDetail>(SAMPLE_DETAIL)
      }),
    )

    const { manager, queryClient } = createReadySessionManager()

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal resultId={RESULT_ID} sessionManager={manager} onClose={onClose} />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    expect(dialog.className).toContain('max-w-[880px]')
    expect(dialog.className).toContain('max-h-[min(85dvh,840px)]')
    expect(within(dialog).getByLabelText('正在加载得分下钻明细')).toBeInTheDocument()

    // 放行接口响应（请求先经强制公告门禁核对，等其到达接口后再放行）
    await waitFor(() => {
      expect(resolveFetch).not.toBeNull()
    })
    act(() => {
      resolveFetch?.()
    })

    // 员工与总分概览 + 脱敏手机号
    expect(await within(dialog).findByText('107.50')).toBeInTheDocument()
    expect(within(dialog).getByText('王旧名（E101）· 2026-11')).toBeInTheDocument()
    expect(within(dialog).getByText('销售一部')).toBeInTheDocument()
    expect(within(dialog).getByText('138****0101')).toBeInTheDocument()
    expect(within(dialog).getByText('脱敏')).toBeInTheDocument()

    // 内置 <AiSummary> 触发按钮
    expect(within(dialog).getByTestId('ai-summary-trigger-assessments.result')).toBeInTheDocument()

    // 逐指标明细：原始值、达成率、未封顶得分、最终得分、权重、加权分、封顶提示、中文计算步骤、原文出处
    expect(within(dialog).getByText('销售业绩达成')).toBeInTheDocument()
    expect(within(dialog).getByText('实际销售额')).toBeInTheDocument()
    expect(within(dialog).getByText('124,000')).toBeInTheDocument()
    expect(within(dialog).getByText('122.00')).toBeInTheDocument()
    expect(within(dialog).getByText('115.00')).toBeInTheDocument()
    expect(within(dialog).getByText('57.50')).toBeInTheDocument()
    expect(within(dialog).getByText('已封顶/保底裁剪')).toBeInTheDocument()
    expect(
      within(dialog).getByText('正向指标达成率：实际销售额（124,000）÷ 目标销售额（100,000）= 1.24（124%）'),
    ).toBeInTheDocument()
    expect(
      within(dialog).getByText('应用封顶保底规则（保底 0 分、封顶 115 分）：当前得分 122 超过上限，封顶裁剪为 115 分'),
    ).toBeInTheDocument()
    expect(within(dialog).getByText(/11 月起销售业绩权重调整为 50%/)).toBeInTheDocument()

    // 追溯面板：公式版本 + 输入快照行数与 SHA-256 复制按钮
    expect(within(dialog).getByText('36 行')).toBeInTheDocument()
    const copyFormulaBtn = within(dialog).getByRole('button', { name: '复制公式 SHA-256' })
    expect(copyFormulaBtn).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: '复制输入快照 SHA-256' })).toBeInTheDocument()

    // 支持全部收起 / 全部展开计算步骤
    const toggleAllBtn = within(dialog).getByRole('button', { name: '全部收起步骤' })
    await user.click(toggleAllBtn)
    expect(within(dialog).getByRole('button', { name: '全部展开步骤' })).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: '全部展开步骤' }))
    expect(within(dialog).getByRole('button', { name: '全部收起步骤' })).toBeInTheDocument()

    // 内部滚动容器具备 overscroll-contain
    const scrollBody = dialog.querySelector('.overscroll-contain')
    expect(scrollBody).not.toBeNull()

    // 关闭弹窗回调
    await user.click(within(dialog).getByRole('button', { name: '关闭' }))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('字段策略为 plain 时直接展示明文手机号且不展示脱敏标签', async () => {
    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, () =>
        HttpResponse.json<AssessmentResultDetail>({
          ...SAMPLE_DETAIL,
          employee_phone: '13800130101',
          employee_phone_level: FieldPolicyLevel.plain,
        }),
      ),
    )

    const { manager, queryClient } = createReadySessionManager()

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal resultId={RESULT_ID} sessionManager={manager} onClose={() => {}} />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('13800130101')).toBeInTheDocument()
    expect(within(dialog).queryByText('脱敏')).not.toBeInTheDocument()
    expect(within(dialog).queryByText('已隐藏')).not.toBeInTheDocument()
  })

  it('字段策略为 hide 时展示「已隐藏」且绝不渲染手机号明文或脱敏串', async () => {
    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, () =>
        HttpResponse.json<AssessmentResultDetail>({
          ...SAMPLE_DETAIL,
          employee_phone: null,
          employee_phone_level: FieldPolicyLevel.hide,
        }),
      ),
    )

    const { manager, queryClient } = createReadySessionManager()

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal resultId={RESULT_ID} sessionManager={manager} onClose={() => {}} />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('已隐藏')).toBeInTheDocument()
    expect(within(dialog).queryByText('138****0101')).not.toBeInTheDocument()
    expect(within(dialog).queryByText('脱敏')).not.toBeInTheDocument()
  })

  it('目标结果超出数据范围或不存在返回 404 时展示清晰中文无权/不存在提示，且不提供无意义重试按钮', async () => {
    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, () =>
        HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: '考核结果不存在', detail: null }, { status: 404 }),
      ),
    )

    const { manager, queryClient } = createReadySessionManager()

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal resultId={RESULT_ID} sessionManager={manager} onClose={() => {}} />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    await waitFor(() => {
      expect(within(dialog).getByRole('alert')).toBeInTheDocument()
    })
    expect(within(dialog).getByText('无法访问该考核结果')).toBeInTheDocument()
    expect(within(dialog).getByText(/不在当前账号的数据范围/)).toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: '重新加载' })).not.toBeInTheDocument()
  })

  it('瞬时服务异常支持点击「重新加载」恢复展示下钻明细', async () => {
    const user = userEvent.setup()
    let attempt = 0

    server.use(
      http.get(`*/api/v1/tenant/assessments/results/${RESULT_ID}`, () => {
        attempt += 1
        if (attempt === 1) {
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: '服务暂不可用', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json<AssessmentResultDetail>(SAMPLE_DETAIL)
      }),
    )

    const { manager, queryClient } = createReadySessionManager()

    render(
      <QueryClientProvider client={queryClient}>
        <AssessmentResultDrillDownModal resultId={RESULT_ID} sessionManager={manager} onClose={() => {}} />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('加载得分下钻明细失败')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: '重新加载' }))
    expect(await within(dialog).findByText('107.50')).toBeInTheDocument()
  })
})
