import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AchievementRateStepDirection,
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  ErrorCode,
  FileCategory,
  FileStatus,
  FormulaMetricDiffItemChangeType,
  InputColumnType,
  MultipartUploadCategory,
  MultipartUploadStatus,
  PiecewiseScoreStepMode,
  RoundingMode,
  SessionType,
  TaskStatus,
  type AssessmentFormulaVersionItem,
  type AssessmentSchemeItem,
  type CurrentSessionResponse,
  type DataSourceItem,
  type FormulaDefinition,
  type FormulaDiffResponse,
  type TaskItem,
  type UpdateFormulaDraftRequest,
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
const DS_SALES_ID = '00000000-0000-4000-8000-000000000901'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const VERSION_PREV_ID = '00000000-0000-4000-8000-000000000960'
const VERSION_CURR_ID = '00000000-0000-4000-8000-000000000961'
const VERSION_NEW_ID = '00000000-0000-4000-8000-000000000962'
const FILE_STAGED_ID = '00000000-0000-4000-8000-000000000971'
const UPLOAD_SESSION_ID = '00000000-0000-4000-8000-000000000972'
const EXTRACT_TASK_ID = '00000000-0000-4000-8000-000000000981'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

interface ControllableSseStream {
  fetchImpl: typeof fetch
  pushEvent: (event: string, data: unknown) => void
  close: () => void
}

function createControllableSseStream(): ControllableSseStream {
  const encoder = new TextEncoder()
  const controllers: ReadableStreamDefaultController<Uint8Array>[] = []

  const fetchImpl: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    if (!url.includes('/api/v1/events/stream')) {
      return fetch(input, init)
    }

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controllers.push(controller)
        init?.signal?.addEventListener('abort', () => {
          try {
            controller.close()
          } catch {
            // already closed
          }
        })
      },
    })

    return new Response(stream, {
      status: 200,
      headers: { 'content-type': 'text/event-stream; charset=utf-8' },
    })
  }

  return {
    fetchImpl,
    pushEvent(event: string, data: unknown) {
      const payload = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
      const chunk = encoder.encode(payload)
      for (const controller of controllers) {
        try {
          controller.enqueue(chunk)
        } catch {
          // already closed
        }
      }
    },
    close() {
      for (const controller of controllers) {
        try {
          controller.close()
        } catch {
          // already closed
        }
      }
    },
  }
}

function makeSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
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
    menus: [{ key: 'tenant.assessment.schemes', title: '考核方案', path: '/assessment/schemes' }],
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
      { column_name: 'employee_no', label: '员工工号', data_type: InputColumnType.string, required: true },
      { column_name: 'department_code', label: '部门编码', data_type: InputColumnType.string, required: true },
      { column_name: 'sales_actual', label: '实际销售额', data_type: InputColumnType.float, required: true },
      { column_name: 'sales_target', label: '目标销售额', data_type: InputColumnType.float, required: true },
      { column_name: 'collection_amount', label: '回款金额', data_type: InputColumnType.float, required: true },
      { column_name: 'invoice_amount', label: '开票金额', data_type: InputColumnType.float, required: true },
    ],
    validation: { key_column: 'employee_no', department_column: 'department_code' },
    metrics: [
      {
        code: 'sales_achievement',
        name: '销售业绩达成率',
        weight: 0.6,
        input_columns: ['sales_actual', 'sales_target'],
        steps: [
          {
            op: 'achievement_rate',
            actual_column: 'sales_actual',
            target_column: 'sales_target',
            direction: AchievementRateStepDirection.higher_is_better,
            zero_target_fallback: 0,
            zero_actual_lower_is_better_fallback: 0,
          },
          {
            op: 'piecewise_score',
            mode: PiecewiseScoreStepMode.linear,
            bands: [
              { min_value: 0, max_value: 0.8, include_min: true, include_max: false, score: 0, end_score: 60 },
              { min_value: 0.8, max_value: 1, include_min: true, include_max: false, score: 60, end_score: 100 },
              { min_value: 1, max_value: 1.2, include_min: true, include_max: true, score: 100, end_score: 120 },
            ],
            default_score: 0,
          },
          { op: 'cap_floor', min_score: 0, max_score: 120 },
        ],
        source_excerpt: '第一条：销售业绩达成率权重 60%，按实际销售额除以目标销售额线性计分，最高封顶 120 分。',
      },
      {
        code: 'collection_ratio',
        name: '回款占比得分',
        weight: 0.4,
        input_columns: ['collection_amount', 'invoice_amount'],
        steps: [
          {
            op: 'ratio',
            numerator_column: 'collection_amount',
            denominator_column: 'invoice_amount',
            zero_denominator_fallback: 0,
          },
          {
            op: 'piecewise_score',
            mode: PiecewiseScoreStepMode.step,
            bands: [
              { min_value: 0.95, max_value: null, include_min: true, include_max: false, score: 100, end_score: null },
              { min_value: null, max_value: 0.95, include_min: true, include_max: false, score: 70, end_score: null },
            ],
            default_score: 50,
          },
        ],
        source_excerpt: '第二条：回款占比权重 40%，回款金额除以开票金额达到 95% 得 100 分，低于 95% 得 70 分。',
      },
    ],
    total_score: { normalize_weights: false, rank_method: 'min', tie_breaker_columns: ['employee_no'] },
  }
}

function makeVersion(overrides?: Partial<AssessmentFormulaVersionItem>): AssessmentFormulaVersionItem {
  return {
    id: VERSION_CURR_ID,
    scheme_id: SCHEME_ID,
    effective_month: '2026-12',
    version_no: 1,
    status: AssessmentFormulaVersionStatus.pending_confirmation,
    source_file_id: FILE_STAGED_ID,
    data_source_id: DS_SALES_ID,
    formula_definition: makeFormulaDefinition(),
    definition_hash: 'a'.repeat(64),
    confirmed_metric_codes: ['sales_achievement'],
    metric_confirmations: [
      {
        metric_code: 'sales_achievement',
        metric_hash: 'b'.repeat(64),
        confirmed_by_employee_id: EMP_OWNER_ID,
        confirmed_at: '2026-12-10T09:00:00Z',
        is_valid: true,
      },
    ],
    all_metrics_confirmed: false,
    trial_passed: false,
    trial_passed_hash: null,
    trial_summary: null,
    extraction_error: null,
    published_at: null,
    published_approval_id: null,
    pending_approval_id: null,
    row_version: 2,
    created_by_employee_id: EMP_OWNER_ID,
    created_at: '2026-12-10T08:00:00Z',
    updated_at: '2026-12-10T09:00:00Z',
    ...overrides,
  }
}

function makeDiff(overrides?: Partial<FormulaDiffResponse>): FormulaDiffResponse {
  return {
    formula_version_id: VERSION_CURR_ID,
    effective_month: '2026-12',
    baseline_version_id: VERSION_PREV_ID,
    baseline_effective_month: '2026-11',
    baseline_version_no: 1,
    added_count: 1,
    removed_count: 1,
    modified_count: 1,
    unchanged_count: 0,
    items: [
      {
        metric_code: 'sales_achievement',
        metric_name: '销售业绩达成率',
        change_type: FormulaMetricDiffItemChangeType.modified,
        changed_fields: [{ field: 'weight', before: 0.5, after: 0.6 }],
      },
      {
        metric_code: 'collection_ratio',
        metric_name: '回款占比得分',
        change_type: FormulaMetricDiffItemChangeType.added,
        changed_fields: [],
      },
      {
        metric_code: 'legacy_visit_count',
        metric_name: '客户拜访频次',
        change_type: FormulaMetricDiffItemChangeType.removed,
        changed_fields: [],
      },
    ],
    ...overrides,
  }
}

function renderWorkbenchRoute(options: {
  permissions: string[]
  initialEntry: string
  sseStream?: ControllableSseStream
}) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
    ...(options.sseStream ? { sseFetchImpl: options.sseStream.fetchImpl } : {}),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeSession(options.permissions)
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
    http.get('*/api/v1/tenant/data-sources', () =>
      HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
    ),
  )

  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)
  if (options.sseStream) {
    manager.sseClient.start()
  }

  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: [options.initialEntry] }),
    sessionManager: manager,
  })

  const view = render(<RouterProvider router={router} />)
  return { view, queryClient, manager, router }
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

beforeEach(() => {
  server.use(http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })))
})

afterEach(() => {
  server.resetHandlers()
  sessionStore.getState().clearSession()
})

afterAll(() => {
  server.close()
})

describe('考核方案工作台（二）：上传文档、AI 提取、原文对照逐条确认与上月差异 (#210)', () => {
  test('方案详情页展示新建公式版本入口与右侧固定进入工作台操作，新建版本后自动进入公式工作台', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    const existingVer = makeVersion({ status: AssessmentFormulaVersionStatus.published, all_metrics_confirmed: true })
    const createdDraft = makeVersion({
      id: VERSION_NEW_ID,
      effective_month: '2026-12',
      version_no: 2,
      status: AssessmentFormulaVersionStatus.draft,
      source_file_id: null,
      formula_definition: null,
      definition_hash: null,
      confirmed_metric_codes: [],
      metric_confirmations: [],
      all_metrics_confirmed: false,
      row_version: 1,
    })

    let createPayload: Record<string, unknown> | null = null
    const versionsList = [existingVer]

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: versionsList, total: versionsList.length }),
      ),
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, async ({ request }) => {
        createPayload = (await request.json()) as Record<string, unknown>
        versionsList.unshift(createdDraft)
        return HttpResponse.json(createdDraft, { status: 201 })
      }),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_NEW_ID}`, () =>
        HttpResponse.json(createdDraft),
      ),
    )

    const { router } = renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit', 'assessment:data_source:read'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}`,
    })

    expect(await screen.findByText('进入工作台')).toBeInTheDocument()
    const createButton = screen.getByRole('button', { name: '新建公式版本' })
    await user.click(createButton)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('新建月度公式版本')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: '创建并进入工作台' }))

    await waitFor(() => {
      expect(createPayload).not.toBeNull()
      expect(router.state.location.pathname).toBe(`/assessment/schemes/${SCHEME_ID}/versions/${VERSION_NEW_ID}`)
    })
    expect(await screen.findByText('方案文档与 AI 公式提取')).toBeInTheDocument()
  })

  test('分片上传方案文档并触发 AI 提取，经 SSE 与任务中心实时展示进度并在完成后加载结构化指标', async () => {
    const user = userEvent.setup()
    const sseStream = createControllableSseStream()
    const scheme = makeScheme()
    let currentVersion = makeVersion({
      status: AssessmentFormulaVersionStatus.draft,
      source_file_id: null,
      formula_definition: null,
      definition_hash: null,
      confirmed_metric_codes: [],
      metric_confirmations: [],
      all_metrics_confirmed: false,
      row_version: 1,
    })

    let currentTask: TaskItem = {
      task_id: EXTRACT_TASK_ID,
      kind: 'assessments.extract_formula',
      kind_label: '考核方案 AI 提取',
      title: '考核方案 AI 提取：销售部月度绩效考核方案（2026-12 v1）',
      status: TaskStatus.running,
      progress: { done: 2, total: 3, percent: 67 },
      stage_label: '正在经 AI 网关脱敏并提取结构化考核公式',
      error_message: null,
      retryable: false,
      retry_operation: null,
      result_action: null,
      subject_type: 'assessment_formula_version',
      subject_id: VERSION_CURR_ID,
      initiator: null,
      run_no: 1,
      attempts: 1,
      state_version: 2,
      created_at: '2026-12-10T08:00:00Z',
      started_at: '2026-12-10T08:00:05Z',
      finished_at: null,
    }

    let extractPayload: Record<string, unknown> | null = null

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
      http.post('*/api/v1/tenant/files/multipart', () =>
        HttpResponse.json(
          {
            session_id: UPLOAD_SESSION_ID,
            category: MultipartUploadCategory.staged_upload,
            original_name: '2026-12销售考核方案.docx',
            extension: 'docx',
            total_size_bytes: 128,
            part_size_bytes: 5 * 1024 * 1024,
            total_parts: 1,
            status: MultipartUploadStatus.initiated,
            expires_at: '2026-12-11T08:00:00Z',
          },
          { status: 201 },
        ),
      ),
      http.put(`*/api/v1/tenant/files/multipart/${UPLOAD_SESSION_ID}/parts/1`, () =>
        HttpResponse.json({
          session_id: UPLOAD_SESSION_ID,
          part_number: 1,
          size_bytes: 128,
          sha256: 'c'.repeat(64),
          uploaded_at: '2026-12-10T08:00:01Z',
        }),
      ),
      http.post(`*/api/v1/tenant/files/multipart/${UPLOAD_SESSION_ID}/complete`, () =>
        HttpResponse.json({
          session_id: UPLOAD_SESSION_ID,
          file_id: FILE_STAGED_ID,
          category: FileCategory.staged_upload,
          status: FileStatus.staged,
          original_name: '2026-12销售考核方案.docx',
          extension: 'docx',
          mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
          size_bytes: 128,
          sha256: 'd'.repeat(64),
          created_at: '2026-12-10T08:00:02Z',
        }),
      ),
      http.post(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/extract`,
        async ({ request }) => {
          extractPayload = (await request.json()) as Record<string, unknown>
          currentVersion = {
            ...currentVersion,
            source_file_id: FILE_STAGED_ID,
            status: AssessmentFormulaVersionStatus.extracting,
            row_version: 2,
          }
          return HttpResponse.json(
            {
              formula_version_id: VERSION_CURR_ID,
              status: AssessmentFormulaVersionStatus.extracting,
              task_business_op_id: EXTRACT_TASK_ID,
              row_version: 2,
            },
            { status: 202 },
          )
        },
      ),
      http.get('*/api/v1/me/tasks', () =>
        HttpResponse.json({ items: [currentTask], total: 1, page: 1, page_size: 20 }),
      ),
    )

    const { manager } = renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
      sseStream,
    })

    expect(await screen.findByText('方案文档与 AI 公式提取')).toBeInTheDocument()

    // 选择文件并分片上传
    const fileInput = document.querySelector('input[type="file"]')
    expect(fileInput).not.toBeNull()
    const docFile = new File(['销售业绩达成率权重 60%'], '2026-12销售考核方案.docx', {
      type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    })
    fireEvent.change(fileInput as HTMLInputElement, { target: { files: [docFile] } })

    await user.click(screen.getByRole('button', { name: '开始上传' }))
    expect(await screen.findByTestId('multipart-complete-summary')).toBeInTheDocument()

    // 触发 AI 提取
    await user.click(screen.getByRole('button', { name: '触发 AI 提取' }))

    await waitFor(() => {
      expect(extractPayload).toEqual({ expected_row_version: 1, source_file_id: FILE_STAGED_ID })
    })

    // 实时展示提取阶段进度
    const progressCard = await screen.findByTestId('formula-extraction-progress')
    expect(await within(progressCard).findByText('正在经 AI 网关脱敏并提取结构化考核公式')).toBeInTheDocument()
    expect(within(progressCard).getByText('第 2 / 3 阶段')).toBeInTheDocument()

    // 推送 SSE ready + task.updated (succeeded) 后自动拉取结构化公式
    currentVersion = makeVersion({
      status: AssessmentFormulaVersionStatus.pending_confirmation,
      confirmed_metric_codes: [],
      metric_confirmations: [],
      all_metrics_confirmed: false,
      row_version: 3,
    })
    currentTask = {
      ...currentTask,
      status: TaskStatus.succeeded,
      progress: { done: 3, total: 3, percent: 100 },
      stage_label: '提取完成，等待人工逐条确认指标',
      finished_at: '2026-12-10T08:00:12Z',
    }

    act(() => {
      sseStream.pushEvent('ready', {
        tenant_id: TENANT_ID,
        session_version: 2,
        emitted_at: '2026-12-10T08:00:06Z',
        type: 'ready',
        data: {
          connection_id: 'conn-1',
          heartbeat_seconds: 15,
          access_token_expires_at: '2026-12-10T08:10:00Z',
          policy_version: 1,
          config_versions: { platform: 1, tenant: 1 },
        },
      })
      sseStream.pushEvent('task.updated', {
        tenant_id: TENANT_ID,
        session_version: 2,
        emitted_at: '2026-12-10T08:00:12Z',
        type: 'task.updated',
        data: {
          task_id: EXTRACT_TASK_ID,
          kind: 'assessments.extract_formula',
          status: TaskStatus.succeeded,
          state_version: 3,
          progress_percent: 100,
          subject_type: 'assessment_formula_version',
          subject_id: VERSION_CURR_ID,
        },
      })
    })

    expect(await screen.findByTestId('formula-metric-workbench')).toBeInTheDocument()
    expect(
      screen.getByText('第一条：销售业绩达成率权重 60%，按实际销售额除以目标销售额线性计分，最高封顶 120 分。'),
    ).toBeInTheDocument()

    manager.sseClient.stop()
    sseStream.close()
  })

  test('AI 提取失败时展示中文失败原因并支持直接重试提取', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    let version = makeVersion({
      status: AssessmentFormulaVersionStatus.draft,
      formula_definition: null,
      definition_hash: null,
      confirmed_metric_codes: [],
      metric_confirmations: [],
      all_metrics_confirmed: false,
      extraction_error: 'docx 文档包含不安全的 XML 实体声明，已拒绝解析',
      row_version: 2,
    })
    let retryCalled = false

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [version], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(version),
      ),
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/extract`, () => {
        retryCalled = true
        version = {
          ...version,
          status: AssessmentFormulaVersionStatus.extracting,
          extraction_error: null,
          row_version: 3,
        }
        return HttpResponse.json(
          {
            formula_version_id: VERSION_CURR_ID,
            status: AssessmentFormulaVersionStatus.extracting,
            task_business_op_id: EXTRACT_TASK_ID,
            row_version: 3,
          },
          { status: 202 },
        )
      }),
    )

    renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    const errorAlert = await screen.findByTestId('formula-extraction-error')
    expect(within(errorAlert).getByText('docx 文档包含不安全的 XML 实体声明，已拒绝解析')).toBeInTheDocument()

    await user.click(within(errorAlert).getByRole('button', { name: '重新提取' }))
    await waitFor(() => {
      expect(retryCalled).toBe(true)
    })
    expect(await screen.findByTestId('formula-extraction-progress')).toBeInTheDocument()
  })

  test('原文对照工作台支持编辑已确认指标并自动失效该指标确认，逐条全部确认后解锁试算发布门禁', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    let currentVersion = makeVersion()
    let savedDraftPayload: UpdateFormulaDraftRequest | null = null
    const confirmedRequests: string[][] = []

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
      http.patch(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
        async ({ request }) => {
          savedDraftPayload = (await request.json()) as UpdateFormulaDraftRequest
          // 服务端行为：修改 sales_achievement 自动失效其确认记录
          currentVersion = {
            ...currentVersion,
            formula_definition: savedDraftPayload.formula_definition,
            confirmed_metric_codes: [],
            metric_confirmations: [],
            all_metrics_confirmed: false,
            row_version: currentVersion.row_version + 1,
          }
          return HttpResponse.json(currentVersion)
        },
      ),
      http.post(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/confirm-metrics`,
        async ({ request }) => {
          const body = (await request.json()) as { expected_row_version: number; metric_codes: string[] }
          confirmedRequests.push(body.metric_codes)
          const nextConfirmed = Array.from(new Set([...currentVersion.confirmed_metric_codes, ...body.metric_codes]))
          const allCodes = currentVersion.formula_definition?.metrics.map((m) => m.code) ?? []
          const allDone = allCodes.every((c) => nextConfirmed.includes(c))
          currentVersion = {
            ...currentVersion,
            confirmed_metric_codes: nextConfirmed,
            metric_confirmations: nextConfirmed.map((code) => ({
              metric_code: code,
              metric_hash: 'e'.repeat(64),
              confirmed_by_employee_id: EMP_OWNER_ID,
              confirmed_at: '2026-12-10T10:00:00Z',
              is_valid: true,
            })),
            all_metrics_confirmed: allDone,
            row_version: currentVersion.row_version + 1,
          }
          return HttpResponse.json(currentVersion)
        },
      ),
    )

    renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    // 初始 1 / 2 已确认，试算发布门禁被禁用
    const summaryCard = await screen.findByTestId('formula-confirmation-summary')
    expect(within(summaryCard).getByText('已确认 1 / 2 项指标')).toBeInTheDocument()
    const gateBtn = screen.getByTestId('trial-publish-gate-button')
    expect(gateBtn).toBeDisabled()

    // 左侧原文摘录与右侧结构化定义联动展示
    expect(screen.getByTestId('source-excerpt-card-sales_achievement')).toBeInTheDocument()
    expect(screen.getByTestId('metric-readonly-detail')).toBeInTheDocument()
    expect(screen.getByText('[0.8, 1)')).toBeInTheDocument()

    // 编辑已确认指标 sales_achievement
    await user.click(screen.getByRole('button', { name: '编辑指标' }))
    const editor = await screen.findByTestId('metric-inline-editor')
    expect(within(editor).getByText('保存修改将自动失效本指标确认')).toBeInTheDocument()

    const nameInput = within(editor).getByLabelText('指标中文名称')
    await user.clear(nameInput)
    await user.type(nameInput, '销售业绩达成率（修订）')

    await user.click(within(editor).getByRole('button', { name: '保存指标修改' }))

    await waitFor(() => {
      expect(savedDraftPayload).not.toBeNull()
      expect(savedDraftPayload?.expected_row_version).toBe(2)
      expect(savedDraftPayload?.formula_definition.metrics[0]?.name).toBe('销售业绩达成率（修订）')
    })

    // 确认已失效，汇总回退为 0 / 2
    await waitFor(() => {
      expect(
        within(screen.getByTestId('formula-confirmation-summary')).getByText('已确认 0 / 2 项指标'),
      ).toBeInTheDocument()
    })
    expect(screen.getByTestId('formula-workbench-feedback')).toHaveTextContent('该指标的确认已自动失效并重置试算状态')

    // 逐条确认第 1 个指标
    await user.click(screen.getByRole('button', { name: '确认此指标' }))
    await waitFor(() => {
      expect(
        within(screen.getByTestId('formula-confirmation-summary')).getByText('已确认 1 / 2 项指标'),
      ).toBeInTheDocument()
    })
    expect(screen.getByTestId('trial-publish-gate-button')).toBeDisabled()

    // 切换到第 2 个指标并确认
    await user.click(screen.getByTestId('source-excerpt-card-collection_ratio'))
    await user.click(screen.getByRole('button', { name: '确认此指标' }))

    await waitFor(() => {
      expect(
        within(screen.getByTestId('formula-confirmation-summary')).getByText('已确认 2 / 2 项指标'),
      ).toBeInTheDocument()
      expect(screen.getByTestId('trial-publish-gate-button')).not.toBeDisabled()
    })
    expect(confirmedRequests).toEqual([['sales_achievement'], ['collection_ratio']])
  })

  test('展示与上月已发布版本差异：新增、修改、取消指标及字段级前后值高亮', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    const currentVersion = makeVersion()
    const prevVersion = makeVersion({
      id: VERSION_PREV_ID,
      effective_month: '2026-11',
      version_no: 1,
      status: AssessmentFormulaVersionStatus.published,
      all_metrics_confirmed: true,
    })

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion, prevVersion], total: 2 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
    )

    renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    // 左侧存在已取消指标提醒，右侧存在行内变更提示
    expect(await screen.findByTestId('removed-metrics-callout')).toHaveTextContent('客户拜访频次')
    expect(screen.getByTestId('metric-inline-diff-banner')).toHaveTextContent('50%')
    expect(screen.getByTestId('metric-inline-diff-banner')).toHaveTextContent('60%')

    // 切换到「与上月差异对比」页签
    await user.click(screen.getByRole('tab', { name: /与上月差异对比/ }))
    const diffPanel = await screen.findByTestId('formula-diff-panel')
    expect(within(diffPanel).getByText('基线：2026-11 v1')).toBeInTheDocument()
    expect(within(diffPanel).getByTestId('diff-item-sales_achievement')).toHaveTextContent('指标权重')
    expect(within(diffPanel).getByTestId('diff-item-collection_ratio')).toHaveTextContent('新增')
    expect(within(diffPanel).getByTestId('diff-item-legacy_visit_count')).toHaveTextContent('已取消')

    // 点击「前往逐条确认」跳回对应指标
    await user.click(within(diffPanel).getByTestId('diff-item-collection_ratio').querySelector('button') as HTMLElement)
    expect(await screen.findByTestId('formula-metric-workbench')).toBeInTheDocument()
    expect(screen.getByTestId('source-excerpt-card-collection_ratio')).toHaveAttribute('aria-current', 'true')
  })

  test('只读权限隐藏编辑确认操作；并发冲突 OBJECT_VERSION_CONFLICT 与状态冲突 ASSESSMENT_STATE_CONFLICT 给出准确中文提示', async () => {
    const user = userEvent.setup()

    // 1. 只读协作者场景
    const readonlyScheme = makeScheme({ can_edit: false })
    const readonlyVersion = makeVersion()
    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(readonlyScheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [readonlyVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(readonlyVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
    )

    const readonlyView = renderWorkbenchRoute({
      permissions: ['assessment:scheme:read'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    expect(await screen.findByTestId('formula-readonly-notice')).toHaveTextContent('仅具备该方案的只读协作权限')
    expect(screen.queryByRole('button', { name: '编辑指标' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '确认此指标' })).not.toBeInTheDocument()
    readonlyView.view.unmount()

    // 2. 并发冲突与状态冲突场景
    const editableScheme = makeScheme({ can_edit: true })
    const editableVersion = makeVersion({ row_version: 2 })
    let attempt = 0

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(editableScheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [editableVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(editableVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/confirm-metrics`, () => {
        attempt += 1
        if (attempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: 'raw conflict message should not be parsed',
              detail: { current_version: 5 },
            },
            { status: 409 },
          )
        }
        return HttpResponse.json(
          {
            code: ErrorCode.ASSESSMENT_STATE_CONFLICT,
            message: 'raw state message should not be parsed',
            detail: { status: 'published', reason: 'published_immutable' },
          },
          { status: 409 },
        )
      }),
    )

    renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    await user.click(await screen.findByTestId('source-excerpt-card-collection_ratio'))
    await user.click(screen.getByRole('button', { name: '确认此指标' }))

    expect(await screen.findByTestId('formula-workbench-feedback')).toHaveTextContent(
      '公式版本冲突：当前提交基于 r2，服务端已更新至 r5',
    )

    await user.click(screen.getByRole('button', { name: '确认此指标' }))
    await waitFor(() => {
      expect(screen.getByTestId('formula-workbench-feedback')).toHaveTextContent(
        '已发布的考核公式版本已永久锁定，不可修改；如需调整请基于该版本新建修订版本。',
      )
    })
  })

  test('指标编辑器支持修改分段规则与算子步骤，并拦截非法分段上下界校验', async () => {
    const user = userEvent.setup()
    const scheme = makeScheme()
    const currentVersion = makeVersion()
    const savedPayloads: UpdateFormulaDraftRequest[] = []

    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_ID, items: [currentVersion], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`, () =>
        HttpResponse.json(currentVersion),
      ),
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}/diff`, () =>
        HttpResponse.json(makeDiff()),
      ),
      http.patch(
        `*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
        async ({ request }) => {
          const body = (await request.json()) as UpdateFormulaDraftRequest
          savedPayloads.push(body)
          return HttpResponse.json({
            ...currentVersion,
            formula_definition: body.formula_definition,
            confirmed_metric_codes: [],
            metric_confirmations: [],
            all_metrics_confirmed: false,
            row_version: currentVersion.row_version + 1,
          })
        },
      ),
    )

    renderWorkbenchRoute({
      permissions: ['assessment:scheme:read', 'assessment:formula:edit'],
      initialEntry: `/assessment/schemes/${SCHEME_ID}/versions/${VERSION_CURR_ID}`,
    })

    await user.click(await screen.findByRole('button', { name: '编辑指标' }))
    const editor = await screen.findByTestId('metric-inline-editor')

    // 添加一段新的分段区间并添加一个算子步骤，保存时正确提交
    await user.click(within(editor).getByRole('button', { name: '添加分段' }))
    expect(within(editor).getByTestId('piecewise-band-1-3')).toBeInTheDocument()

    await user.click(within(editor).getByRole('button', { name: '添加算子步骤' }))
    expect(within(editor).getByTestId('metric-step-editor-3')).toBeInTheDocument()

    // 删除刚添加的分段和步骤并修改权重
    await user.click(within(editor).getByRole('button', { name: '删除第 4 步' }))
    expect(within(editor).queryByTestId('metric-step-editor-3')).not.toBeInTheDocument()

    // 将保底分设为大于封顶分，拦截保存并展示中文校验提示
    const minScoreInput = within(editor).getByLabelText('第 3 步保底分')
    await user.clear(minScoreInput)
    await user.type(minScoreInput, '150')
    await user.tab()
    await user.click(within(editor).getByRole('button', { name: '保存指标修改' }))
    expect(await within(editor).findByText('第 3 步封顶保底算子的保底分不能大于封顶分')).toBeInTheDocument()
    expect(savedPayloads).toHaveLength(0)

    // 修正保底分后保存成功
    await user.clear(minScoreInput)
    await user.type(minScoreInput, '10')
    await user.tab()
    await user.click(within(editor).getByRole('button', { name: '保存指标修改' }))

    await waitFor(() => {
      expect(savedPayloads).toHaveLength(1)
    })
    const capStep = savedPayloads[0]?.formula_definition.metrics[0]?.steps[2]
    expect(capStep?.op).toBe('cap_floor')
    if (capStep?.op === 'cap_floor') {
      expect(capStep.min_score).toBe(10)
    }
  })
})
