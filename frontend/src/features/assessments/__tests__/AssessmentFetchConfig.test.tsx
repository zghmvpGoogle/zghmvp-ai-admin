import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AssessmentSchemeStatus,
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  ErrorCode,
  SessionType,
  type AssessmentSchemeFetchConfigResponse,
  type AssessmentSchemeItem,
  type CurrentSessionResponse,
  type DataSourceItem,
  type DepartmentTreeNode,
  type PreviewAssessmentFetchRequest,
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
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000201'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000202'
const EMP_OWNER_ID = '00000000-0000-4000-8000-000000000301'
const DS_SALES_ID = '00000000-0000-4000-8000-000000000901'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const FORMULA_VER_ID = '00000000-0000-4000-8000-000000000961'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeDepartmentTree(): DepartmentTreeNode {
  return {
    department_id: DEPT_ROOT_ID,
    name: '阿尔法集团',
    sort_order: 1,
    dingtalk_dept_id: null,
    employee_count: 10,
    version: 1,
    children: [
      {
        department_id: DEPT_SALES_ID,
        name: '销售中心',
        sort_order: 1,
        dingtalk_dept_id: null,
        employee_count: 5,
        version: 1,
        children: [],
      },
    ],
  }
}

function makeDataSources(): DataSourceItem[] {
  return [
    {
      id: DS_SALES_ID,
      code: 'sales_dw',
      name: '销售业务数仓',
      description: '销售业绩只读库',
      db_kind: DataSourceDbKind.postgresql,
      host: '10.0.10.21',
      port: 5432,
      database_name: 'sales_analytics',
      schema_name: 'public',
      username: 'sales_ro',
      password_masked: '••••••••9012',
      password_last4: '9012',
      ssl_mode: DataSourceSslMode.prefer,
      allowed_tables: ['monthly_sales', 'monthly_collections'],
      status: DataSourceStatus.enabled,
      last_tested_at: '2026-12-10T02:00:00Z',
      last_test_ok: true,
      last_test_message: 'ok',
      version: 1,
      created_by_employee_id: EMP_OWNER_ID,
      created_at: '2026-12-09T08:00:00Z',
      updated_at: '2026-12-10T02:00:00Z',
    },
  ]
}

function makeScheme(overrides: Partial<AssessmentSchemeItem> = {}): AssessmentSchemeItem {
  return {
    id: SCHEME_ID,
    code: 'sales_monthly',
    name: '销售部月度绩效考核方案',
    description: '覆盖销售额与回款率考核',
    department_id: DEPT_SALES_ID,
    owner_employee_id: EMP_OWNER_ID,
    default_data_source_id: DS_SALES_ID,
    status: AssessmentSchemeStatus.active,
    version: 1,
    can_edit: true,
    created_at: '2026-12-10T08:00:00Z',
    updated_at: '2026-12-11T08:00:00Z',
    ...overrides,
  }
}

function makeFetchConfig(
  overrides: Partial<AssessmentSchemeFetchConfigResponse> = {},
): AssessmentSchemeFetchConfigResponse {
  return {
    scheme_id: SCHEME_ID,
    configured: true,
    data_source_id: DS_SALES_ID,
    effective_data_source_id: DS_SALES_ID,
    data_source_code: 'sales_dw',
    data_source_name: '销售业务数仓',
    fetch_sql:
      'SELECT employee_no, sales_actual, collected_amount FROM monthly_sales WHERE effective_month = $effective_month',
    month_parameter_name: '$effective_month',
    scheme_version: 1,
    can_edit: true,
    updated_at: '2026-12-11T08:00:00Z',
    updated_by_employee_id: EMP_OWNER_ID,
    latest_published_formula_version_id: FORMULA_VER_ID,
    latest_published_effective_month: '2026-10',
    latest_published_version_no: 1,
    key_column: 'employee_no',
    required_columns: [
      { column_name: 'employee_no', label: '员工工号', data_type: 'string', is_key_column: true },
      { column_name: 'sales_actual', label: '实际销售额', data_type: 'float', is_key_column: false },
      { column_name: 'collected_amount', label: '回款金额', data_type: 'float', is_key_column: false },
    ],
    ...overrides,
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  const menus = []
  if (permissions.includes('assessment:scheme:read')) {
    menus.push({ key: 'tenant.assessment.schemes', title: '考核方案', path: '/assessment/schemes' })
  }
  if (permissions.includes('assessment:data_source:read')) {
    menus.push({ key: 'tenant.assessment.data_sources', title: '数据源管理', path: '/assessment/data-sources' })
  }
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
    tenant: {
      tenant_id: TENANT_ID,
      code: 'alpha',
      name: '阿尔法集团',
    },
    employee: {
      employee_id: EMP_OWNER_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: {
        department_id: DEPT_SALES_ID,
        name: '销售中心',
      },
    },
    menus,
    permissions,
  }
}

function renderFetchConfigRoute(
  permissions: string[],
  initialEntry = `/assessment/schemes/${SCHEME_ID}?tab=fetch-config`,
) {
  const queryClient = createAppQueryClient()
  const sessionManager = createSessionManager({
    queryClient,
    store: sessionStore,
    broadcastChannel: createNoopChannel(),
    lockProvider: createInMemoryLockProvider(),
  })
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const session = makeTenantSession(permissions)
  server.use(http.get('*/api/v1/session/me', () => HttpResponse.json(session)))

  sessionManager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  sessionManager.store.getState().setSession(session)
  sessionManager.store.getState().setInitialized(true)

  const router = createAppRouter({
    queryClient,
    sessionManager,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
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
  window.localStorage.clear()
})

afterAll(() => {
  server.close()
})

function registerBaseHandlers(options: {
  scheme?: AssessmentSchemeItem
  fetchConfig?: AssessmentSchemeFetchConfigResponse
}) {
  const scheme = options.scheme ?? makeScheme()
  const fetchConfig = options.fetchConfig ?? makeFetchConfig()
  server.use(
    http.get('*/api/v1/tenant/org/departments', () => HttpResponse.json({ root: makeDepartmentTree() })),
    http.get('*/api/v1/tenant/data-sources', () =>
      HttpResponse.json({ items: makeDataSources(), total: 1, page: 1, page_size: 100 }),
    ),
    http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}`, () => HttpResponse.json(scheme)),
    http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/versions`, () =>
      HttpResponse.json({ scheme_id: SCHEME_ID, items: [], total: 0 }),
    ),
    http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/fetch-config`, () => HttpResponse.json(fetchConfig)),
  )
}

describe('考核方案取数配置与居中取数预览弹窗 (#212)', () => {
  it('具备管理与编辑权限的负责人可编辑并保存取数配置，非法 SQL 展示字段级中文错误', async () => {
    const user = userEvent.setup()
    let currentConfig = makeFetchConfig({ configured: false, data_source_id: null, fetch_sql: null, updated_at: null })
    const savedBodies: unknown[] = []

    registerBaseHandlers({ fetchConfig: currentConfig })
    server.use(
      http.get(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/fetch-config`, () => HttpResponse.json(currentConfig)),
      http.put(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/fetch-config`, async ({ request }) => {
        const body = (await request.json()) as { expected_version: number; data_source_id: string; fetch_sql: string }
        savedBodies.push(body)
        if (body.fetch_sql.toUpperCase().includes('DELETE')) {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '聚合 SQL 必须以 SELECT 或 WITH 开头（仅允许只读查询）',
              detail: {
                fields: [
                  {
                    loc: ['body', 'fetch_sql'],
                    code: 'invalid_readonly_sql',
                    message: '聚合 SQL 必须以 SELECT 或 WITH 开头（仅允许只读查询）',
                  },
                ],
              },
            },
            { status: 422 },
          )
        }
        currentConfig = makeFetchConfig({
          configured: true,
          data_source_id: body.data_source_id,
          effective_data_source_id: body.data_source_id,
          fetch_sql: body.fetch_sql,
          scheme_version: body.expected_version + 1,
          updated_at: '2026-12-12T09:00:00Z',
        })
        return HttpResponse.json(currentConfig)
      }),
    )

    renderFetchConfigRoute([
      'assessment:scheme:read',
      'assessment:scheme:manage',
      'assessment:data_source:read',
      'org:department:read',
    ])

    await screen.findByRole('heading', { name: '方案取数配置' })
    expect(screen.getByText('待配置')).toBeInTheDocument()
    expect(screen.getByText('必填返回列核对')).toBeInTheDocument()
    expect(screen.getByText('collected_amount')).toBeInTheDocument()

    // 尝试保存非只读 SQL -> 字段级错误定位到 SQL 编辑区
    const sqlInput = screen.getByLabelText(/只读取数 SQL/)
    await user.type(sqlInput, 'DELETE FROM monthly_sales')
    await user.click(screen.getByRole('button', { name: '保存取数配置' }))

    expect(await screen.findByText(/仅允许只读查询/)).toBeInTheDocument()

    // 修改为合法只读 SQL 并保存
    await user.clear(sqlInput)
    await user.type(
      sqlInput,
      'SELECT employee_no, sales_actual, collected_amount FROM monthly_sales WHERE effective_month = $effective_month',
    )
    await user.click(screen.getByRole('button', { name: '保存取数配置' }))

    expect(await screen.findByText(/已保存考核方案「销售部月度绩效考核方案」取数配置/)).toBeInTheDocument()
    expect(savedBodies).toHaveLength(2)
    expect(savedBodies[1]).toMatchObject({
      expected_version: 1,
      data_source_id: DS_SALES_ID,
    })
  })

  it('居中预览弹窗支持按月份执行预览、展示列清单与截断结果，以及缺列与超时中文错误', async () => {
    const user = userEvent.setup()
    let previewMode: 'ok' | 'missing' | 'timeout' = 'ok'
    const receivedPayloads: PreviewAssessmentFetchRequest[] = []

    registerBaseHandlers({ fetchConfig: makeFetchConfig() })
    server.use(
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/fetch-preview`, async ({ request }) => {
        const body = (await request.json()) as PreviewAssessmentFetchRequest
        receivedPayloads.push(body)
        if (previewMode === 'missing') {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」',
              detail: {
                reason: 'missing_required_columns',
                key_column: 'employee_no',
                missing_key_column: false,
                missing_columns: ['collected_amount'],
                returned_columns: ['employee_no', 'sales_actual'],
                fields: [
                  {
                    loc: ['body', 'fetch_sql'],
                    code: 'missing_required_columns',
                    message: '取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」',
                  },
                ],
              },
            },
            { status: 422 },
          )
        }
        if (previewMode === 'timeout') {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '取数查询执行超时（超过 10 秒），请优化 SQL 或缩小数据范围',
              detail: {
                reason: 'fetch_query_timeout',
                timeout_seconds: 10,
                fields: [
                  {
                    loc: ['body', 'fetch_sql'],
                    code: 'fetch_query_timeout',
                    message: '取数查询执行超时（超过 10 秒），请优化 SQL 或缩小数据范围',
                  },
                ],
              },
            },
            { status: 422 },
          )
        }
        return HttpResponse.json({
          scheme_id: SCHEME_ID,
          data_source_id: DS_SALES_ID,
          effective_month: body.effective_month,
          columns: [
            { name: 'employee_no', data_type: 'String' },
            { name: 'sales_actual', data_type: 'Float64' },
            { name: 'collected_amount', data_type: 'Float64' },
          ],
          rows: [
            { employee_no: 'E101', sales_actual: 125000, collected_amount: 96000 },
            { employee_no: 'E102', sales_actual: 145000, collected_amount: 90000 },
          ],
          returned_row_count: 2,
          limit: body.limit ?? 50,
          truncated: true,
          elapsed_ms: 42,
          key_column: 'employee_no',
          checked_formula_version_id: FORMULA_VER_ID,
          checked_formula_effective_month: '2026-10',
          checked_formula_version_no: 1,
          required_columns: ['employee_no', 'sales_actual', 'collected_amount'],
        })
      }),
    )

    renderFetchConfigRoute([
      'assessment:scheme:read',
      'assessment:scheme:manage',
      'assessment:data_source:read',
      'org:department:read',
    ])

    await screen.findByRole('heading', { name: '方案取数配置' })
    await user.click(screen.getByRole('button', { name: '预览取数' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('取数预览')).toBeInTheDocument()

    // 1. 正常预览成功
    await user.click(within(dialog).getByRole('button', { name: '执行预览' }))
    expect(await within(dialog).findByText('必填列校验通过')).toBeInTheDocument()
    expect(within(dialog).getByText('E101')).toBeInTheDocument()
    expect(within(dialog).getByText('125,000')).toBeInTheDocument()
    expect(within(dialog).getByText(/结果已截断/)).toBeInTheDocument()
    expect(receivedPayloads[0]?.effective_month).toBe('2026-10')

    // 2. 缺列错误展示中文告警与缺失列清单
    previewMode = 'missing'
    await user.click(within(dialog).getByRole('button', { name: '执行预览' }))
    expect(await within(dialog).findByText('取数结果缺少已发布公式必填输入列')).toBeInTheDocument()
    expect(within(dialog).getByText('缺失列清单：')).toBeInTheDocument()
    expect(within(dialog).getByText('collected_amount')).toBeInTheDocument()

    // 3. 超时错误展示清晰中文提示
    previewMode = 'timeout'
    await user.click(within(dialog).getByRole('button', { name: '执行预览' }))
    expect(await within(dialog).findByText('取数查询执行超时')).toBeInTheDocument()
    expect(within(dialog).getByText(/超过 10 秒上限已自动中止/)).toBeInTheDocument()
  })

  it('只读成员进入取数配置页时隐藏保存按钮、锁定只读态，但仍可预览已保存配置且不提交草稿覆盖', async () => {
    const user = userEvent.setup()
    const receivedPayloads: PreviewAssessmentFetchRequest[] = []

    registerBaseHandlers({
      scheme: makeScheme({ can_edit: false }),
      fetchConfig: makeFetchConfig({ can_edit: false }),
    })
    server.use(
      http.post(`*/api/v1/tenant/assessments/schemes/${SCHEME_ID}/fetch-preview`, async ({ request }) => {
        const body = (await request.json()) as PreviewAssessmentFetchRequest
        receivedPayloads.push(body)
        return HttpResponse.json({
          scheme_id: SCHEME_ID,
          data_source_id: DS_SALES_ID,
          effective_month: body.effective_month,
          columns: [{ name: 'employee_no', data_type: 'String' }],
          rows: [{ employee_no: 'E101' }],
          returned_row_count: 1,
          limit: body.limit ?? 50,
          truncated: false,
          elapsed_ms: 15,
          key_column: 'employee_no',
          required_columns: ['employee_no'],
        })
      }),
    )

    renderFetchConfigRoute(['assessment:scheme:read', 'org:department:read'])

    await screen.findByRole('heading', { name: '方案取数配置' })
    expect(screen.getByText('当前为只读视图')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '保存取数配置' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /插入 \$effective_month/ })).not.toBeInTheDocument()

    const sqlInput = screen.getByLabelText<HTMLTextAreaElement>(/只读取数 SQL/)
    expect(sqlInput).toHaveAttribute('readonly')

    // 只读成员仍可点击「预览取数」执行已保存配置，且请求体不携带 fetch_sql/data_source_id 覆盖
    await user.click(screen.getByRole('button', { name: '预览取数' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '执行预览' }))

    await waitFor(() => {
      expect(receivedPayloads).toHaveLength(1)
    })
    expect(receivedPayloads[0]?.fetch_sql).toBeUndefined()
    expect(receivedPayloads[0]?.data_source_id).toBeUndefined()
    expect(await within(dialog).findByText('E101')).toBeInTheDocument()
  })
})
