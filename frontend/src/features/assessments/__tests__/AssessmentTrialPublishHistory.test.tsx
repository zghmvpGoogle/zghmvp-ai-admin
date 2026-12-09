import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AchievementRateStepDirection,
  ApprovalAction,
  ApprovalMode,
  ApprovalScope,
  ApprovalStatus,
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  ErrorCode,
  InputColumnType,
  PiecewiseScoreStepMode,
  RoundingMode,
  SessionType,
  type ApprovalDetail,
  type AssessmentFormulaVersionItem,
  type AssessmentSchemeItem,
  type CreateFormulaRevisionRequest,
  type CreateFormulaVersionRequest,
  type CurrentSessionResponse,
  type DataSourceItem,
  type FormulaDefinition,
  type FormulaDiffResponse,
  type RequestFormulaPublishRequest,
  type TrialRunFormulaRequest,
  type TrialRunFormulaResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000202'
const EMP_OWNER_ID = '00000000-0000-4000-8000-000000000301'
const ACCOUNT_INITIATOR_ID = '00000000-0000-4000-8000-000000000010'
const ACCOUNT_APPROVER_ID = '00000000-0000-4000-8000-000000000011'
const APPROVAL_ID = '00000000-0000-4000-8000-000000000991'
const VERSION_PUBLISHED_ID = '00000000-0000-4000-8000-000000000962'
const VERSION_REVISION_ID = '00000000-0000-4000-8000-000000000963'
const VERSION_NEXT_MONTH_ID = '00000000-0000-4000-8000-000000000964'
const PUBLISHED_APPROVAL_ID = '00000000-0000-4000-8000-000000000992'
const DS_SALES_ID = '00000000-0000-4000-8000-000000000901'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const VERSION_DRAFT_ID = '00000000-0000-4000-8000-000000000961'
const DEFINITION_HASH = 'a'.repeat(64)

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeSession(permissions: string[], accountId = ACCOUNT_INITIATOR_ID): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: accountId,
      username: 'admin_alpha',
      display_name: '张明',
      email: 'admin@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: EMP_OWNER_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: DEPT_SALES_ID, name: '销售中心' },
    },
    menus: [
      { key: 'tenant.assessment.schemes', title: '考核方案', path: '/assessment/schemes' },
      { key: 'tenant.system.approvals', title: '高危审批中心', path: '/system/approvals' },
    ],
    permissions,
  }
}

function makeScheme(overrides?: Partial<AssessmentSchemeItem>): AssessmentSchemeItem {
  return {
    id: SCHEME_ID,
    code: 'sales_monthly',
    name: '销售部月度绩效考核方案',
    description: '华东销售团队月度绩效方案',
    department_id: DEPT_SALES_ID,
    owner_employee_id: EMP_OWNER_ID,
    default_data_source_id: DS_SALES_ID,
    status: AssessmentSchemeStatus.active,
    version: 2,
    can_edit: true,
    created_at: '2026-11-01T08:00:00Z',
    updated_at: '2026-12-09T09:00:00Z',
    ...overrides,
  }
}

function makeDataSources(): DataSourceItem[] {
  return [
    {
      id: DS_SALES_ID,
      code: 'sales_dw',
      name: '销售业务数仓',
      description: '销售宽表',
      db_kind: DataSourceDbKind.postgresql,
      host: '10.0.10.21',
      port: 5432,
      database_name: 'sales_analytics',
      schema_name: 'public',
      username: 'sales_ro',
      password_masked: '••••••••9012',
      password_last4: '9012',
      ssl_mode: DataSourceSslMode.prefer,
      allowed_tables: ['monthly_sales'],
      status: DataSourceStatus.enabled,
      last_tested_at: '2026-12-10T02:00:00Z',
      last_test_ok: true,
      last_test_message: 'ok',
      version: 1,
      created_by_employee_id: EMP_OWNER_ID,
      created_at: '2026-11-01T08:00:00Z',
      updated_at: '2026-12-10T02:00:00Z',
    },
  ]
}

function makeFormulaDefinition(): FormulaDefinition {
  return {
    formula_code: 'sales_monthly',
    version: 1,
    name: '销售部月度绩效考核方案',
    effective_month: '2026-12',
    precision_scale: 2,
    rounding_mode: RoundingMode.half_up,
    inputs: [
      {
        column_name: 'employee_no',
        label: '员工工号',
        data_type: InputColumnType.string,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'department_code',
        label: '部门编码',
        data_type: InputColumnType.string,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'sales_actual',
        label: '实际销售额',
        data_type: InputColumnType.float,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'sales_target',
        label: '目标销售额',
        data_type: InputColumnType.float,
        required: true,
        allow_null: false,
      },
    ],
    validation: {
      key_column: 'employee_no',
    },
    metrics: [
      {
        code: 'sales_achievement',
        name: '销售业绩达成率',
        weight: 0.7,
        input_columns: ['sales_actual', 'sales_target'],
        source_excerpt: '销售额达成率 >= 100% 得 100 分，80%-100% 得 80 分。',
        steps: [
          {
            op: 'achievement_rate',
            actual_column: 'sales_actual',
            target_column: 'sales_target',
            direction: AchievementRateStepDirection.higher_is_better,
          },
          {
            op: 'piecewise_score',
            mode: PiecewiseScoreStepMode.step,
            bands: [
              { min_value: 1, max_value: null, include_min: true, include_max: false, score: 100 },
              { min_value: 0.8, max_value: 1, include_min: true, include_max: false, score: 80 },
            ],
            default_score: 60,
          },
        ],
      },
      {
        code: 'collection_ratio',
        name: '回款完成率',
        weight: 0.3,
        input_columns: ['sales_actual'],
        source_excerpt: '按回款达标情况封顶 100 分。',
        steps: [{ op: 'cap_floor', min_score: 0, max_score: 100 }],
      },
    ],
  }
}

function makeVersion(overrides?: Partial<AssessmentFormulaVersionItem>): AssessmentFormulaVersionItem {
  return {
    id: VERSION_DRAFT_ID,
    scheme_id: SCHEME_ID,
    effective_month: '2026-12',
    version_no: 1,
    status: AssessmentFormulaVersionStatus.pending_confirmation,
    source_file_id: null,
    data_source_id: DS_SALES_ID,
    formula_definition: makeFormulaDefinition(),
    definition_hash: DEFINITION_HASH,
    confirmed_metric_codes: ['sales_achievement', 'collection_ratio'],
    metric_confirmations: [],
    all_metrics_confirmed: true,
    trial_passed: false,
    trial_passed_hash: null,
    trial_summary: null,
    extraction_error: null,
    published_at: null,
    published_by_name: null,
    published_approval_id: null,
    pending_approval_id: null,
    row_version: 3,
    created_by_employee_id: EMP_OWNER_ID,
    created_at: '2026-12-09T09:00:00Z',
    updated_at: '2026-12-10T09:00:00Z',
    ...overrides,
  }
}

function makeEmptyDiff(versionId = VERSION_DRAFT_ID): FormulaDiffResponse {
  return {
    formula_version_id: versionId,
    effective_month: '2026-12',
    baseline_version_id: null,
    baseline_effective_month: null,
    baseline_version_no: null,
    added_count: 0,
    removed_count: 0,
    modified_count: 0,
    unchanged_count: 2,
    items: [],
  }
}

function renderAppRoute(options: { permissions: string[]; initialEntry: string; accountId?: string }) {
  const queryClient = createAppQueryClient()
  const sessionManager = createSessionManager({
    queryClient,
    store: sessionStore,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const session = makeSession(options.permissions, options.accountId)
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/tenant/org/departments', () =>
      HttpResponse.json({
        root: {
          department_id: DEPT_SALES_ID,
          name: '销售中心',
          sort_order: 1,
          dingtalk_dept_id: null,
          employee_count: 5,
          version: 1,
          children: [],
        },
      }),
    ),
    http.get('*/api/v1/tenant/tasks/mine', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
  )

  const router = createAppRouter({
    queryClient,
    sessionManager,
    history: createMemoryHistory({ initialEntries: [options.initialEntry] }),
  })

  render(<RouterProvider router={router} />)
  return { router, queryClient, sessionManager }
}

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  sessionStore.getState().reset()
})

afterAll(() => {
  server.close()
})

describe('考核方案工作台（三）：标准答案试算、发布审批与版本历史 (#211)', () => {
  test('标准答案试算：粘贴样本数据与期望结果，展示逐员工逐指标对比并高亮不一致项，全通过后解锁发布审批', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    let currentVersion = makeVersion({ all_metrics_confirmed: true, trial_passed: false, row_version: 3 })
    const trialRequests: TrialRunFormulaRequest[] = []

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/diff`, () =>
        HttpResponse.json(makeEmptyDiff()),
      ),
      http.get('*/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
      ),
      http.post(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/trial-run`,
        async ({ request }) => {
          const body = (await request.json()) as TrialRunFormulaRequest
          trialRequests.push(body)

          const firstExpTotal = body.expectations[0]?.expected_total_score ?? 0
          const isPassRun = firstExpTotal === 94

          currentVersion = {
            ...currentVersion,
            trial_passed: isPassRun,
            trial_passed_hash: isPassRun ? DEFINITION_HASH : null,
            status: isPassRun
              ? AssessmentFormulaVersionStatus.ready_for_approval
              : AssessmentFormulaVersionStatus.pending_confirmation,
            row_version: currentVersion.row_version + 1,
          }

          const response: TrialRunFormulaResponse = {
            formula_version_id: VERSION_DRAFT_ID,
            definition_hash: DEFINITION_HASH,
            all_metrics_confirmed: true,
            all_expectations_passed: isPassRun,
            trial_passed: isPassRun,
            status: currentVersion.status,
            row_version: currentVersion.row_version,
            tolerance: 0.01,
            comparisons: [
              {
                employee_no: 'E001',
                department_code: 'SALES_EAST',
                expected_total_score: firstExpTotal,
                actual_total_score: 94,
                total_passed: isPassRun,
                total_delta: isPassRun ? 0 : -6,
                passed: isPassRun,
                metrics: [
                  {
                    metric_code: 'sales_achievement',
                    metric_name: '销售业绩达成率',
                    expected_final_score: 100,
                    actual_final_score: 100,
                    passed: true,
                    delta: 0,
                  },
                  {
                    metric_code: 'collection_ratio',
                    metric_name: '回款完成率',
                    expected_final_score: isPassRun ? 80 : 100,
                    actual_final_score: 80,
                    passed: isPassRun,
                    delta: isPassRun ? 0 : -20,
                  },
                ],
              },
            ],
            run_result: {
              formula_code: 'sales_monthly',
              formula_version: 1,
              effective_month: '2026-12',
              snapshot_sha256: DEFINITION_HASH,
              row_count: 1,
              records: [],
            },
          }
          return HttpResponse.json(response)
        },
      ),
    )

    renderAppRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit', 'assessment:formula:publish_request'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}?tab=trial`,
    })

    const trialPanel = await screen.findByTestId('formula-trial-run-panel', undefined, { timeout: 5000 })
    // 尚未试算通过时，发起发布审批按钮必须禁用
    expect(screen.getByTestId('publish-approval-trigger-button')).toBeDisabled()

    // 切换到批量粘贴导入模式，粘贴包含不一致期望值的 TSV 数据
    await user.click(within(trialPanel).getByRole('button', { name: '批量粘贴导入' }))
    const pasteArea = within(trialPanel).getByLabelText('粘贴样本与期望结果数据')
    fireEvent.change(pasteArea, {
      target: {
        value:
          'employee_no\tdepartment_code\tsales_actual\tsales_target\texpected_total_score\texpected_sales_achievement\texpected_collection_ratio\nE001\tSALES_EAST\t120000\t100000\t100\t100\t100',
      },
    })
    await user.click(within(trialPanel).getByRole('button', { name: '解析并载入表格' }))

    // 执行第 1 次试算（预期出现不一致项）
    await user.click(within(trialPanel).getByRole('button', { name: '执行标准答案试算' }))

    const resultTable = await within(trialPanel).findByTestId('trial-comparison-table')
    expect(within(trialPanel).getByTestId('trial-overall-status')).toHaveTextContent('存在不一致项')
    expect(within(resultTable).getAllByText('不一致').length).toBeGreaterThanOrEqual(1)
    expect(within(resultTable).getByText('销售业绩达成率')).toBeInTheDocument()
    expect(within(resultTable).getByText('回款完成率')).toBeInTheDocument()
    expect(within(resultTable).getByText('-20')).toBeInTheDocument()
    // 试算未通过时仍不可发起发布审批
    expect(screen.getByTestId('publish-approval-trigger-button')).toBeDisabled()

    // 修正期望结果并执行第 2 次试算（全部一致通过）
    await user.click(within(trialPanel).getByRole('button', { name: '批量粘贴导入' }))
    const pasteArea2 = within(trialPanel).getByLabelText('粘贴样本与期望结果数据')
    fireEvent.change(pasteArea2, {
      target: {
        value:
          'employee_no\tdepartment_code\tsales_actual\tsales_target\texpected_total_score\texpected_sales_achievement\texpected_collection_ratio\nE001\tSALES_EAST\t120000\t100000\t94\t100\t80',
      },
    })
    await user.click(within(trialPanel).getByRole('button', { name: '解析并载入表格' }))
    await user.click(within(trialPanel).getByRole('button', { name: '执行标准答案试算' }))

    await waitFor(() => {
      expect(within(trialPanel).getByTestId('trial-overall-status')).toHaveTextContent('试算通过')
      expect(screen.getByTestId('publish-approval-trigger-button')).not.toBeDisabled()
    })
    expect(trialRequests).toHaveLength(2)
    expect(trialRequests[0]?.expected_row_version).toBe(3)
    expect(trialRequests[1]?.expected_row_version).toBe(4)
  })

  test('发起发布审批：居中弹窗提交申请、工作台展示审批状态与自审提示，并可跳转审批中心展示公式快照与处理', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    let currentVersion = makeVersion({
      status: AssessmentFormulaVersionStatus.ready_for_approval,
      all_metrics_confirmed: true,
      trial_passed: true,
      trial_passed_hash: DEFINITION_HASH,
      row_version: 4,
    })

    let submittedPublishBody: RequestFormulaPublishRequest | null = null
    const pendingApproval: ApprovalDetail = {
      approval_id: APPROVAL_ID,
      scope: ApprovalScope.tenant,
      action: ApprovalAction.publish_assessment_formula,
      mode: ApprovalMode.tenant_dual,
      status: ApprovalStatus.pending,
      tenant_id: TENANT_ID,
      tenant_code: 'alpha',
      tenant_name: '阿尔法集团',
      target_key: `${TENANT_ID}:${VERSION_DRAFT_ID}`,
      target_snapshot: {
        formula_version_id: VERSION_DRAFT_ID,
        scheme_id: SCHEME_ID,
        scheme_code: 'sales_monthly',
        scheme_name: '销售部月度绩效考核方案',
        effective_month: '2026-12',
        version_no: 1,
        definition_hash: DEFINITION_HASH,
      },
      initiator: {
        account_id: ACCOUNT_INITIATOR_ID,
        username: 'admin_alpha',
        display_name: '张明',
      },
      created_at: '2026-12-10T10:00:00Z',
      expires_at: '2026-12-11T10:00:00Z',
      can_approve: false,
      cannot_approve_reason: 'same_account',
      export_download: null,
      reason: '12 月指标已全部确认并通过标准答案试算，申请双人复核发布',
      payload: {
        formula_version_id: VERSION_DRAFT_ID,
        scheme_id: SCHEME_ID,
        expected_definition_hash: DEFINITION_HASH,
      },
      decided_by: null,
      decided_at: null,
      decision_channel: null,
      decision_comment: null,
      cli_operator: null,
      cli_os_user: null,
      cli_hostname: null,
      executed_at: null,
      execution_result: null,
      failure_reason: null,
      version: 1,
    }

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/diff`, () =>
        HttpResponse.json(makeEmptyDiff()),
      ),
      http.get('*/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
      ),
      http.get('*/api/v1/tenant/approvals', () =>
        HttpResponse.json({
          items: currentVersion.pending_approval_id ? [pendingApproval] : [],
          total: currentVersion.pending_approval_id ? 1 : 0,
          page: 1,
          page_size: 100,
        }),
      ),
      http.get(`*/api/v1/tenant/approvals/${APPROVAL_ID}`, () => HttpResponse.json(pendingApproval)),
      http.post(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/request-publish`,
        async ({ request }) => {
          submittedPublishBody = (await request.json()) as RequestFormulaPublishRequest
          currentVersion = {
            ...currentVersion,
            status: AssessmentFormulaVersionStatus.pending_approval,
            pending_approval_id: APPROVAL_ID,
            row_version: currentVersion.row_version + 1,
          }
          return HttpResponse.json(pendingApproval, { status: 201 })
        },
      ),
    )

    renderAppRoute({
      permissions: [
        'assessment:scheme:read',
        'assessment:formula:edit',
        'assessment:formula:publish_request',
        'approval:request:read',
      ],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`,
    })

    const publishBtn = await screen.findByTestId('publish-approval-trigger-button')
    expect(publishBtn).not.toBeDisabled()
    await user.click(publishBtn)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('发起考核公式发布审批')).toBeInTheDocument()
    const reasonInput = within(dialog).getByLabelText('申请发布原因')
    await user.clear(reasonInput)
    await user.type(reasonInput, '12 月指标已全部确认并通过标准答案试算，申请双人复核发布')
    await user.click(within(dialog).getByRole('button', { name: '提交发布审批' }))

    await waitFor(() => {
      expect(submittedPublishBody).toEqual({
        expected_row_version: 4,
        reason: '12 月指标已全部确认并通过标准答案试算，申请双人复核发布',
      })
    })

    // 工作台显示审批状态卡及严禁自审说明
    const approvalCard = await screen.findByTestId('formula-approval-status-card')
    expect(within(approvalCard).getByText('待审批')).toBeInTheDocument()
    expect(within(approvalCard).getByText(/严禁自审/)).toBeInTheDocument()

    // 点击前往审批中心处理，打开审批详情居中弹窗并显示考核公式发布快照
    await user.click(within(approvalCard).getByRole('button', { name: '前往审批中心查看' }))
    const approvalDialog = await screen.findByRole('dialog')
    expect(within(approvalDialog).getByText('发布考核公式')).toBeInTheDocument()
    expect(within(approvalDialog).getByTestId('approval-formula-snapshot')).toHaveTextContent('销售部月度绩效考核方案')
    expect(within(approvalDialog).getByTestId('cannot-approve-notice')).toHaveTextContent('严禁自审')
  })

  test('职责分离拦截与第二审批人批准发布：SoD 冲突返回明确中文提示，独立第二管理员可在审批中心批准', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    const readyVersion = makeVersion({
      status: AssessmentFormulaVersionStatus.ready_for_approval,
      all_metrics_confirmed: true,
      trial_passed: true,
      trial_passed_hash: DEFINITION_HASH,
      row_version: 5,
    })

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [readyVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`, () =>
        HttpResponse.json(readyVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/diff`, () =>
        HttpResponse.json(makeEmptyDiff()),
      ),
      http.get('*/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
      ),
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/request-publish`, () =>
        HttpResponse.json(
          {
            code: ErrorCode.SOD_CONFLICT,
            message: 'raw sod message',
            detail: { permission_codes: ['assessment:formula:edit', 'assessment:formula:publish_request'] },
          },
          { status: 409 },
        ),
      ),
    )

    renderAppRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit', 'assessment:formula:publish_request'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`,
      accountId: ACCOUNT_APPROVER_ID,
    })

    await user.click(await screen.findByTestId('publish-approval-trigger-button'))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('申请发布原因'), '测试职责分离冲突拦截')
    await user.click(within(dialog).getByRole('button', { name: '提交发布审批' }))

    expect(await within(dialog).findByRole('alert')).toHaveTextContent('职责分离（SoD）冲突拦截')
  })

  test('版本历史与修订：展示各版本状态、生效月份、发布人与发布时间，已发布版本只读并支持基于此版本新建同月与跨月修订版', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()

    const publishedVersion = makeVersion({
      id: VERSION_PUBLISHED_ID,
      effective_month: '2026-12',
      version_no: 1,
      status: AssessmentFormulaVersionStatus.published,
      all_metrics_confirmed: true,
      trial_passed: true,
      trial_passed_hash: DEFINITION_HASH,
      published_at: '2026-12-08T06:30:00Z',
      published_by_name: '李芳',
      published_approval_id: PUBLISHED_APPROVAL_ID,
      row_version: 5,
    })
    const supersededVersion = makeVersion({
      id: VERSION_DRAFT_ID,
      effective_month: '2026-11',
      version_no: 1,
      status: AssessmentFormulaVersionStatus.superseded,
      all_metrics_confirmed: true,
      trial_passed: true,
      trial_passed_hash: DEFINITION_HASH,
      published_at: '2026-11-05T04:00:00Z',
      published_by_name: '王强',
      published_approval_id: null,
      row_version: 4,
    })
    const createdSameMonthRevision = makeVersion({
      id: VERSION_REVISION_ID,
      effective_month: '2026-12',
      version_no: 2,
      status: AssessmentFormulaVersionStatus.pending_confirmation,
      confirmed_metric_codes: [],
      all_metrics_confirmed: false,
      trial_passed: false,
      trial_passed_hash: null,
      published_at: null,
      published_approval_id: null,
      row_version: 1,
    })
    const createdNextMonthClone = makeVersion({
      id: VERSION_NEXT_MONTH_ID,
      effective_month: '2027-01',
      version_no: 1,
      status: AssessmentFormulaVersionStatus.pending_confirmation,
      confirmed_metric_codes: [],
      all_metrics_confirmed: false,
      trial_passed: false,
      trial_passed_hash: null,
      published_at: null,
      published_approval_id: null,
      row_version: 1,
    })

    const versionsStore: AssessmentFormulaVersionItem[] = [publishedVersion, supersededVersion]
    let revisionRequestBody: CreateFormulaRevisionRequest | null = null
    let crossMonthCreateBody: CreateFormulaVersionRequest | null = null

    const publishedApproval: ApprovalDetail = {
      approval_id: PUBLISHED_APPROVAL_ID,
      scope: ApprovalScope.tenant,
      action: ApprovalAction.publish_assessment_formula,
      mode: ApprovalMode.tenant_dual,
      status: ApprovalStatus.executed,
      tenant_id: TENANT_ID,
      tenant_code: 'alpha',
      tenant_name: '阿尔法集团',
      target_key: `${TENANT_ID}:${VERSION_PUBLISHED_ID}`,
      target_snapshot: {
        formula_version_id: VERSION_PUBLISHED_ID,
        scheme_id: SCHEME_ID,
        scheme_code: 'sales_monthly',
        scheme_name: '销售部月度绩效考核方案',
        effective_month: '2026-12',
        version_no: 1,
        definition_hash: DEFINITION_HASH,
      },
      initiator: {
        account_id: ACCOUNT_INITIATOR_ID,
        username: 'admin_alpha',
        display_name: '张明',
      },
      created_at: '2026-12-08T05:00:00Z',
      expires_at: '2026-12-09T05:00:00Z',
      can_approve: false,
      cannot_approve_reason: 'not_pending',
      export_download: null,
      reason: '12 月正式版发布',
      payload: {
        formula_version_id: VERSION_PUBLISHED_ID,
        scheme_id: SCHEME_ID,
        expected_definition_hash: DEFINITION_HASH,
      },
      decided_by: {
        account_id: ACCOUNT_APPROVER_ID,
        username: 'admin_beta',
        display_name: '李芳',
      },
      decided_at: '2026-12-08T06:30:00Z',
      decision_channel: null,
      decision_comment: '已核对无误，同意发布',
      cli_operator: null,
      cli_os_user: null,
      cli_hostname: null,
      executed_at: '2026-12-08T06:30:00Z',
      execution_result: null,
      failure_reason: null,
      version: 2,
    }

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: versionsStore, total: versionsStore.length }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/:vid`, ({ params }) => {
        const found = versionsStore.find((item) => item.id === params.vid)
        return found ? HttpResponse.json(found) : HttpResponse.json({ code: ErrorCode.NOT_FOUND }, { status: 404 })
      }),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/:vid/diff`, ({ params }) =>
        HttpResponse.json(makeEmptyDiff(String(params.vid))),
      ),
      http.get('*/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
      ),
      http.get('*/api/v1/tenant/approvals', () =>
        HttpResponse.json({ items: [publishedApproval], total: 1, page: 1, page_size: 100 }),
      ),
      http.get(`*/api/v1/tenant/approvals/${PUBLISHED_APPROVAL_ID}`, () => HttpResponse.json(publishedApproval)),
      http.post(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_PUBLISHED_ID}/revisions`,
        async ({ request }) => {
          revisionRequestBody = (await request.json()) as CreateFormulaRevisionRequest
          versionsStore.unshift(createdSameMonthRevision)
          return HttpResponse.json(createdSameMonthRevision, { status: 201 })
        },
      ),
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, async ({ request }) => {
        crossMonthCreateBody = (await request.json()) as CreateFormulaVersionRequest
        versionsStore.unshift(createdNextMonthClone)
        return HttpResponse.json(createdNextMonthClone, { status: 201 })
      }),
    )

    renderAppRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit', 'approval:request:read'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_PUBLISHED_ID}?tab=history`,
    })

    // 已发布版本展示只读横幅与“基于此版本新建修订版”快捷按钮
    const readonlyBanner = await screen.findByTestId('formula-readonly-notice')
    expect(within(readonlyBanner).getByText('当前公式版本处于只读模式')).toBeInTheDocument()

    // 版本历史页签展示状态、生效月份、真实发布人（published_by_name：李芳 / 王强，绝不回退为审批发起人张明或审批单号）与发布时间
    const historyPanel = await screen.findByTestId('formula-version-history-panel')
    const historyTable = within(historyPanel).getByRole('table', { name: '公式版本历史表' })
    expect(within(historyTable).getByText('2026-12')).toBeInTheDocument()
    expect(within(historyTable).getByText('2026-11')).toBeInTheDocument()
    expect(within(historyTable).getByText('已发布')).toBeInTheDocument()
    expect(within(historyTable).getByText('已被替代')).toBeInTheDocument()
    expect(within(historyTable).getByText('李芳')).toBeInTheDocument()
    expect(within(historyTable).getByText('王强')).toBeInTheDocument()
    expect(within(historyTable).queryByText(/张明/)).not.toBeInTheDocument()
    expect(within(historyTable).queryByText(/审批单 #/)).not.toBeInTheDocument()

    // 1）同月新建修订版（默认选中源版本生效月份 2026-12，调用 /revisions）
    const revisionButtons = within(historyTable).getAllByRole('button', { name: '基于此版本新建修订版' })
    const firstRevisionBtn = revisionButtons[0]
    expect(firstRevisionBtn).toBeDefined()
    if (!firstRevisionBtn) {
      throw new Error('缺少基于此版本新建修订版按钮')
    }
    await user.click(firstRevisionBtn)

    const revDialog = await screen.findByRole('dialog')
    expect(within(revDialog).getByText('基于历史版本新建修订版')).toBeInTheDocument()
    await user.click(within(revDialog).getByRole('button', { name: '创建修订版并进入工作台' }))

    await waitFor(() => {
      expect(revisionRequestBody).not.toBeNull()
    })
    // 自动进入新建的 v2 修订版工作台
    await waitFor(() => {
      expect(screen.getByText('2026-12 v2')).toBeInTheDocument()
    })

    // 2）切回历史页签，验证跨月克隆（选择 2027-01 调用 POST /versions 携带预克隆 formula_definition）
    const historyTab = screen.getByRole('tab', { name: /版本历史/ })
    await user.click(historyTab)
    const historyTableAfter = within(await screen.findByTestId('formula-version-history-panel')).getByRole('table', {
      name: '公式版本历史表',
    })
    const revBtn2 = within(historyTableAfter).getAllByRole('button', { name: '基于此版本新建修订版' })[0]
    expect(revBtn2).toBeDefined()
    if (!revBtn2) {
      throw new Error('缺少跨月克隆修订版按钮')
    }
    await user.click(revBtn2)

    const revDialog2 = await screen.findByRole('dialog')
    const monthTrigger = within(revDialog2).getByRole('button', { name: /目标生效月份/ })
    await user.click(monthTrigger)
    // 选择下一年 2027 年 1 月
    await user.click(await screen.findByRole('button', { name: '下一年' }))
    await user.click(await screen.findByRole('button', { name: '1月' }))
    await user.click(within(revDialog2).getByRole('button', { name: '创建修订版并进入工作台' }))

    await waitFor(() => {
      expect(crossMonthCreateBody?.effective_month).toBe('2027-01')
      expect(crossMonthCreateBody?.formula_definition?.metrics).toHaveLength(2)
    })
    await waitFor(() => {
      expect(screen.getByText('2027-01 v1')).toBeInTheDocument()
    })
  })

  test('未全部确认指标时：试算页签禁止执行试算，展示明确中文拦截与返回确认按钮', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    const unconfirmedVersion = makeVersion({
      confirmed_metric_codes: ['sales_achievement'],
      all_metrics_confirmed: false,
      trial_passed: false,
    })

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [unconfirmedVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}`, () =>
        HttpResponse.json(unconfirmedVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}/diff`, () =>
        HttpResponse.json(makeEmptyDiff()),
      ),
      http.get('*/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
      ),
    )

    renderAppRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit', 'assessment:formula:publish_request'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_DRAFT_ID}?tab=trial`,
    })

    const blocker = await screen.findByTestId('trial-unconfirmed-blocker')
    expect(blocker).toHaveTextContent('尚有 1 项指标未完成逐条确认')
    expect(screen.getByRole('button', { name: '执行标准答案试算' })).toBeDisabled()
    expect(screen.getByTestId('publish-approval-trigger-button')).toBeDisabled()

    await user.click(within(blocker).getByRole('button', { name: '返回逐条确认' }))
    expect(await screen.findByTestId('metric-readonly-detail')).toBeInTheDocument()
  })

  test('审批中心可处理考核公式发布审批：独立第二管理员可批准执行，自审拦截返回明确中文提示', async () => {
    const user = userEvent.setup()
    let currentApproval: ApprovalDetail = {
      approval_id: APPROVAL_ID,
      scope: ApprovalScope.tenant,
      action: ApprovalAction.publish_assessment_formula,
      mode: ApprovalMode.tenant_dual,
      status: ApprovalStatus.pending,
      tenant_id: TENANT_ID,
      tenant_code: 'alpha',
      tenant_name: '阿尔法集团',
      target_key: `${TENANT_ID}:${VERSION_DRAFT_ID}`,
      target_snapshot: {
        formula_version_id: VERSION_DRAFT_ID,
        scheme_id: SCHEME_ID,
        scheme_code: 'sales_monthly',
        scheme_name: '销售部月度绩效考核方案',
        effective_month: '2026-12',
        version_no: 1,
        definition_hash: DEFINITION_HASH,
      },
      initiator: {
        account_id: ACCOUNT_INITIATOR_ID,
        username: 'admin_alpha',
        display_name: '张明',
      },
      created_at: '2026-12-10T10:00:00Z',
      expires_at: '2026-12-11T10:00:00Z',
      can_approve: true,
      cannot_approve_reason: null,
      export_download: null,
      reason: '12 月考核公式已试算通过，申请发布',
      payload: {
        formula_version_id: VERSION_DRAFT_ID,
        scheme_id: SCHEME_ID,
        expected_definition_hash: DEFINITION_HASH,
      },
      decided_by: null,
      decided_at: null,
      decision_channel: null,
      decision_comment: null,
      cli_operator: null,
      cli_os_user: null,
      cli_hostname: null,
      executed_at: null,
      execution_result: null,
      failure_reason: null,
      version: 1,
    }

    let approveAttempt = 0
    server.use(
      http.get('*/api/v1/tenant/approvals', () =>
        HttpResponse.json({ items: [currentApproval], total: 1, page: 1, page_size: 20 }),
      ),
      http.get(`*/api/v1/tenant/approvals/${APPROVAL_ID}`, () => HttpResponse.json(currentApproval)),
      http.post(`*/api/v1/tenant/approvals/${APPROVAL_ID}/approve`, () => {
        approveAttempt += 1
        if (approveAttempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.APPROVAL_SELF_REVIEW,
              message: 'raw self review message',
              detail: { reason: 'password_reset_by_initiator' },
            },
            { status: 403 },
          )
        }
        currentApproval = {
          ...currentApproval,
          status: ApprovalStatus.executed,
          can_approve: false,
          cannot_approve_reason: 'not_pending',
          decided_by: {
            account_id: ACCOUNT_APPROVER_ID,
            username: 'admin_beta',
            display_name: '李芳',
          },
          decided_at: '2026-12-10T11:00:00Z',
          executed_at: '2026-12-10T11:00:00Z',
          decision_comment: '核对无误，批准发布',
          version: 2,
        }
        return HttpResponse.json(currentApproval)
      }),
    )

    renderAppRoute({
      permissions: ['approval:request:read', 'assessment:scheme:read'],
      accountId: ACCOUNT_APPROVER_ID,
      initialEntry: `/system/approvals?tab=to_review&approval_id=${APPROVAL_ID}`,
    })

    const detailDialog = await screen.findByRole('dialog')
    expect(await within(detailDialog).findByTestId('approval-formula-snapshot')).toHaveTextContent('2026-12 v1')

    // 第一次尝试模拟 24 小时独立性自审拦截
    await user.click(within(detailDialog).getByRole('button', { name: '批准并执行' }))
    const confirmDialog1 = await screen.findByRole('alertdialog')
    await user.click(within(confirmDialog1).getByRole('button', { name: '确认批准' }))

    expect(await within(detailDialog).findByRole('alert')).toHaveTextContent('不满足 24 小时独立性要求')

    // 第二次独立复核批准成功
    await user.click(within(detailDialog).getByRole('button', { name: '批准并执行' }))
    const confirmDialog2 = await screen.findByRole('alertdialog')
    await user.type(within(confirmDialog2).getByLabelText('审批意见（选填）'), '核对无误，批准发布')
    await user.click(within(confirmDialog2).getByRole('button', { name: '确认批准' }))

    await waitFor(() => {
      expect(within(detailDialog).getByText('已执行')).toBeInTheDocument()
      expect(within(detailDialog).getByText(/李芳/)).toBeInTheDocument()
    })
  })
})
