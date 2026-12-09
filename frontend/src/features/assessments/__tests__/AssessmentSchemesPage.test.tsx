import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  ErrorCode,
  FieldPolicyLevel,
  ObjectGrantAccessLevel,
  ObjectGrantGranteeType,
  SessionType,
  TenantMembershipStatus,
  type AssessmentCollaboratorItem,
  type AssessmentFormulaVersionItem,
  type AssessmentSchemeItem,
  type CurrentSessionResponse,
  type DataSourceItem,
  type DepartmentTreeNode,
  type EmployeeListItem,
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
const DEPT_EAST_ID = '00000000-0000-4000-8000-000000000203'
const EMP_OWNER_ID = '00000000-0000-4000-8000-000000000301'
const EMP_COLLAB_ID = '00000000-0000-4000-8000-000000000302'
const DS_SALES_ID = '00000000-0000-4000-8000-000000000901'
const DS_HR_ID = '00000000-0000-4000-8000-000000000902'
const SCHEME_SALES_ID = '00000000-0000-4000-8000-000000000951'
const SCHEME_READONLY_ID = '00000000-0000-4000-8000-000000000952'
const VERSION_1_ID = '00000000-0000-4000-8000-000000000961'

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
        children: [
          {
            department_id: DEPT_EAST_ID,
            name: '华东销售部',
            sort_order: 1,
            dingtalk_dept_id: null,
            employee_count: 3,
            version: 1,
            children: [],
          },
        ],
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
      description: '销售与回款宽表',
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
      created_at: '2026-12-09T08:00:00Z',
      updated_at: '2026-12-10T02:00:00Z',
    },
    {
      id: DS_HR_ID,
      code: 'hr_dw',
      name: '人力考勤数仓',
      description: '考勤与人效宽表',
      db_kind: DataSourceDbKind.postgresql,
      host: '10.0.10.22',
      port: 5432,
      database_name: 'hr_analytics',
      schema_name: 'public',
      username: 'hr_ro',
      password_masked: '••••••••3456',
      password_last4: '3456',
      ssl_mode: DataSourceSslMode.prefer,
      allowed_tables: ['monthly_attendance'],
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

function makeEmployees(): EmployeeListItem[] {
  return [
    {
      employee_id: EMP_OWNER_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      username: 'admin_alpha',
      email: 'admin@alpha.example.com',
      phone: null,
      phone_level: FieldPolicyLevel.hide,
      primary_department: { department_id: DEPT_SALES_ID, name: '销售中心' },
      part_time_departments: [],
      position: '考核负责人',
      roles: [],
      member_status: TenantMembershipStatus.active,
      last_login_at: '2026-12-09T00:00:00Z',
      allowed_actions: [],
    },
    {
      employee_id: EMP_COLLAB_ID,
      employee_no: 'EMP002',
      display_name: '李华',
      username: 'lihua',
      email: 'lihua@alpha.example.com',
      phone: null,
      phone_level: FieldPolicyLevel.hide,
      primary_department: { department_id: DEPT_EAST_ID, name: '华东销售部' },
      part_time_departments: [],
      position: '数据分析师',
      roles: [],
      member_status: TenantMembershipStatus.active,
      last_login_at: '2026-12-09T00:00:00Z',
      allowed_actions: [],
    },
  ]
}

function makeScheme(overrides?: Partial<AssessmentSchemeItem>): AssessmentSchemeItem {
  return {
    id: SCHEME_SALES_ID,
    code: 'sales_monthly',
    name: '销售部月度绩效考核方案',
    description: '覆盖华东与华南销售团队月度业绩与回款综合考核',
    department_id: DEPT_SALES_ID,
    owner_employee_id: EMP_OWNER_ID,
    default_data_source_id: DS_SALES_ID,
    status: AssessmentSchemeStatus.active,
    version: 2,
    can_edit: true,
    created_at: '2026-12-01T08:00:00Z',
    updated_at: '2026-12-10T09:30:00Z',
    ...overrides,
  }
}

function makeFormulaVersion(overrides?: Partial<AssessmentFormulaVersionItem>): AssessmentFormulaVersionItem {
  return {
    id: VERSION_1_ID,
    scheme_id: SCHEME_SALES_ID,
    effective_month: '2026-12',
    version_no: 1,
    status: AssessmentFormulaVersionStatus.published,
    source_file_id: null,
    data_source_id: DS_SALES_ID,
    formula_definition: null,
    definition_hash: 'a'.repeat(64),
    confirmed_metric_codes: ['sales_achievement', 'collection_rate'],
    metric_confirmations: [],
    all_metrics_confirmed: true,
    trial_passed: true,
    trial_passed_hash: 'a'.repeat(64),
    trial_summary: null,
    extraction_error: null,
    published_at: '2026-12-08T10:00:00Z',
    published_approval_id: null,
    pending_approval_id: null,
    row_version: 3,
    created_by_employee_id: EMP_OWNER_ID,
    created_at: '2026-12-05T08:00:00Z',
    updated_at: '2026-12-08T10:00:00Z',
    ...overrides,
  }
}

function makeCollaborator(overrides?: Partial<AssessmentCollaboratorItem>): AssessmentCollaboratorItem {
  return {
    id: '00000000-0000-4000-8000-000000000971',
    grantee_type: ObjectGrantGranteeType.employee,
    grantee_id: EMP_COLLAB_ID,
    grantee_name: '李华',
    include_descendants: false,
    access_level: ObjectGrantAccessLevel.edit,
    granted_by_employee_id: EMP_OWNER_ID,
    granted_at: '2026-12-09T09:00:00Z',
    ...overrides,
  }
}

function makeSession(permissions: string[]): CurrentSessionResponse {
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
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: EMP_OWNER_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: DEPT_SALES_ID, name: '销售中心' },
    },
    menus,
    permissions,
  }
}

function renderAssessmentRoute(permissions: string[], initialEntry = '/assessment/schemes') {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeSession(permissions)
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/tenant/org/departments', () => HttpResponse.json({ root: makeDepartmentTree() })),
    http.get('*/api/v1/tenant/data-sources', () =>
      HttpResponse.json({ items: makeDataSources(), total: 2, page: 1, page_size: 100 }),
    ),
    http.get('*/api/v1/tenant/users/employees', () =>
      HttpResponse.json({ items: makeEmployees(), total: 2, page: 1, page_size: 50 }),
    ),
  )

  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)

  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
    sessionManager: manager,
  })

  const view = render(<RouterProvider router={router} />)
  return { view, queryClient, manager, router }
}

describe('AssessmentSchemesPage 考核方案列表与详情工作台', () => {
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

  test('菜单“考核与分析 → 考核方案”与操作按钮按 assessment:scheme:read / manage 及 can_edit 精确控制', async () => {
    const readOnlyScheme = makeScheme({
      id: SCHEME_READONLY_ID,
      code: 'east_readonly',
      name: '华东只读协作者方案',
      department_id: DEPT_EAST_ID,
      can_edit: false,
    })

    server.use(
      http.get('/api/v1/tenant/assessments/schemes', () =>
        HttpResponse.json({
          items: [makeScheme(), readOnlyScheme],
          total: 2,
          page: 1,
          page_size: 20,
        }),
      ),
    )

    // 1) 仅有 assessment:scheme:read：可见菜单与列表，但不可见新建/编辑/归档按钮
    const firstRender = renderAssessmentRoute(['assessment:scheme:read', 'org:department:read'])
    expect(await screen.findByText('销售部月度绩效考核方案')).toBeInTheDocument()

    const nav = screen.getByRole('navigation', { name: '租户工作区导航' })
    expect(within(nav).getByRole('button', { name: '考核与分析' })).toHaveAttribute('aria-expanded', 'true')
    expect(within(nav).getByRole('link', { name: '考核方案' })).toHaveAttribute('aria-current', 'page')

    expect(screen.queryByRole('button', { name: '新建方案' })).not.toBeInTheDocument()
    const editableRowWithoutManage = screen.getByText('销售部月度绩效考核方案').closest('tr')
    expect(editableRowWithoutManage).not.toBeNull()
    expect(within(editableRowWithoutManage as HTMLElement).getByRole('button', { name: '详情' })).toBeInTheDocument()
    expect(
      within(editableRowWithoutManage as HTMLElement).queryByRole('button', { name: '编辑' }),
    ).not.toBeInTheDocument()

    firstRender.view.unmount()

    // 2) 同时具备 assessment:scheme:manage：可见新建；can_edit=true 行可见编辑与归档，can_edit=false 行仅可见详情
    renderAssessmentRoute([
      'assessment:scheme:read',
      'assessment:scheme:manage',
      'org:department:read',
      'assessment:data_source:read',
    ])
    expect(await screen.findByRole('button', { name: '新建方案' })).toBeInTheDocument()

    const managedRow = (await screen.findByText('销售部月度绩效考核方案')).closest('tr')
    expect(within(managedRow as HTMLElement).getByRole('button', { name: '详情' })).toBeInTheDocument()
    expect(within(managedRow as HTMLElement).getByRole('button', { name: '编辑' })).toBeInTheDocument()
    expect(within(managedRow as HTMLElement).getByRole('button', { name: '归档' })).toBeInTheDocument()

    const readonlyRow = screen.getByText('华东只读协作者方案').closest('tr')
    expect(within(readonlyRow as HTMLElement).getByRole('button', { name: '详情' })).toBeInTheDocument()
    expect(within(readonlyRow as HTMLElement).queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
    expect(within(readonlyRow as HTMLElement).queryByRole('button', { name: '归档' })).not.toBeInTheDocument()

    // 操作列固定右侧且按钮单行不换行
    const actionHeader = screen.getByRole('columnheader', { name: '操作' })
    expect(actionHeader.className).toContain('sticky')
    expect(actionHeader.className).toContain('right-0')
  })

  test('无 assessment:scheme:read 权限直达 /assessment/schemes 显示无权限访问', async () => {
    renderAssessmentRoute(['org:department:read'])
    expect(await screen.findByRole('region', { name: '无权限访问' })).toBeInTheDocument()
  })

  test('支持服务端关键字/状态筛选与服务端翻页', async () => {
    const user = userEvent.setup()
    const capturedQueries: string[] = []

    server.use(
      http.get('/api/v1/tenant/assessments/schemes', ({ request }) => {
        const url = new URL(request.url)
        capturedQueries.push(url.search)
        const page = Number(url.searchParams.get('page') ?? '1')
        const keyword = url.searchParams.get('keyword')
        if (keyword === 'sales') {
          return HttpResponse.json({
            items: [makeScheme({ name: '筛选命中销售方案' })],
            total: 1,
            page: 1,
            page_size: 20,
          })
        }
        return HttpResponse.json({
          items: [
            makeScheme({
              id: page === 2 ? SCHEME_READONLY_ID : SCHEME_SALES_ID,
              name: page === 2 ? '第 2 页考核方案' : '第 1 页考核方案',
            }),
          ],
          total: 25,
          page,
          page_size: 20,
        })
      }),
    )

    renderAssessmentRoute(['assessment:scheme:read', 'org:department:read'])
    expect(await screen.findByText('第 1 页考核方案')).toBeInTheDocument()

    // 翻至第 2 页
    await user.click(screen.getByRole('button', { name: '下一页' }))
    expect(await screen.findByText('第 2 页考核方案')).toBeInTheDocument()
    expect(capturedQueries.some((q) => q.includes('page=2'))).toBe(true)

    // 关键字筛选并重置回第 1 页
    const keywordInput = screen.getByLabelText('关键字')
    await user.type(keywordInput, 'sales')
    await user.click(screen.getByRole('button', { name: '查询' }))
    expect(await screen.findByText('筛选命中销售方案')).toBeInTheDocument()
    await waitFor(() => {
      expect(capturedQueries.some((q) => q.includes('keyword=sales') && q.includes('page=1'))).toBe(true)
    })
  })

  test('新建与编辑考核方案使用居中弹窗，支持编码/名称/说明/归属部门/默认数据源，并按版本号提示并发冲突与权限拒绝', async () => {
    const user = userEvent.setup()
    let schemes: AssessmentSchemeItem[] = [makeScheme({ version: 2 })]
    let capturedCreateBody: Record<string, unknown> | null = null
    let capturedPatchBody: Record<string, unknown> | null = null
    let patchAttempt = 0

    server.use(
      http.get('/api/v1/tenant/assessments/schemes', () =>
        HttpResponse.json({
          items: schemes,
          total: schemes.length,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('/api/v1/tenant/assessments/schemes', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>
        capturedCreateBody = body
        const created = makeScheme({
          id: '00000000-0000-4000-8000-000000000999',
          code: String(body.code),
          name: String(body.name),
          description: typeof body.description === 'string' ? body.description : null,
          department_id: String(body.department_id),
          default_data_source_id: typeof body.default_data_source_id === 'string' ? body.default_data_source_id : null,
          version: 1,
        })
        schemes = [created, ...schemes]
        return HttpResponse.json(created, { status: 201 })
      }),
      http.patch(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}`, async ({ request }) => {
        patchAttempt += 1
        capturedPatchBody = (await request.json()) as Record<string, unknown>
        if (patchAttempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: 'raw backend text ignored',
              detail: { current_version: 5 },
            },
            { status: 409 },
          )
        }
        return HttpResponse.json(
          {
            code: ErrorCode.PERMISSION_DENIED,
            message: 'raw backend text ignored',
            detail: null,
          },
          { status: 403 },
        )
      }),
    )

    renderAssessmentRoute([
      'assessment:scheme:read',
      'assessment:scheme:manage',
      'org:department:read',
      'assessment:data_source:read',
    ])

    expect(await screen.findByText('销售部月度绩效考核方案')).toBeInTheDocument()

    // 1) 新建方案居中弹窗
    await user.click(screen.getByRole('button', { name: '新建方案' }))
    const createDialog = await screen.findByRole('dialog')
    expect(createDialog.className).toContain('max-h-[min(85dvh,840px)]')

    await user.type(within(createDialog).getByLabelText(/方案编码/), 'hr_quarterly')
    await user.type(within(createDialog).getByLabelText(/方案名称/), '人力季度考核方案')
    await user.type(within(createDialog).getByLabelText(/方案说明/), '覆盖人效与考勤综合指标')

    await user.click(within(createDialog).getByRole('button', { name: '创建方案' }))
    expect(await screen.findByText('已新建考核方案「人力季度考核方案」')).toBeInTheDocument()
    expect(capturedCreateBody).toMatchObject({
      code: 'hr_quarterly',
      name: '人力季度考核方案',
      description: '覆盖人效与考勤综合指标',
      department_id: DEPT_SALES_ID,
    })

    // 2) 编辑方案：乐观锁冲突按版本号提示（v2 vs v5）
    const targetRow = (await screen.findByText('销售部月度绩效考核方案')).closest('tr')
    expect(targetRow).not.toBeNull()
    await user.click(within(targetRow as HTMLElement).getByRole('button', { name: '编辑' }))

    const editDialog = await screen.findByRole('dialog')
    expect(within(editDialog).getByLabelText(/方案编码/)).toBeDisabled()
    const nameInput = within(editDialog).getByLabelText(/方案名称/)
    await user.clear(nameInput)
    await user.type(nameInput, '销售部月度绩效考核方案（修订）')

    await user.click(within(editDialog).getByRole('button', { name: '保存修改' }))
    expect(await within(editDialog).findByText(/v2.*v5/)).toBeInTheDocument()
    expect(capturedPatchBody).toMatchObject({
      expected_version: 2,
      name: '销售部月度绩效考核方案（修订）',
    })

    // 3) PERMISSION_DENIED 按稳定错误码展示中文权限拒绝提示（不直接回显原始 message）
    await user.click(within(editDialog).getByRole('button', { name: '保存修改' }))
    expect(await within(editDialog).findByText(/权限不足或对象级授权拒绝/)).toBeInTheDocument()
    expect(within(editDialog).queryByText('raw backend text ignored')).not.toBeInTheDocument()
  })

  test('方案详情页展示基本信息与公式版本概览，并支持从详情页打开居中编辑弹窗', async () => {
    const user = userEvent.setup()
    const publishedVer = makeFormulaVersion({
      id: VERSION_1_ID,
      effective_month: '2026-11',
      version_no: 1,
      status: AssessmentFormulaVersionStatus.published,
      all_metrics_confirmed: true,
      trial_passed: true,
      confirmed_metric_codes: ['sales_achievement', 'collection_rate'],
    })
    const pendingVer = makeFormulaVersion({
      id: '00000000-0000-4000-8000-000000000962',
      effective_month: '2026-12',
      version_no: 2,
      status: AssessmentFormulaVersionStatus.pending_confirmation,
      all_metrics_confirmed: false,
      trial_passed: false,
      confirmed_metric_codes: ['sales_achievement'],
      published_at: null,
    })

    server.use(
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}`, () => HttpResponse.json(makeScheme())),
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}/versions`, () =>
        HttpResponse.json({
          scheme_id: SCHEME_SALES_ID,
          items: [pendingVer, publishedVer],
          total: 2,
        }),
      ),
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}/collaborators`, () =>
        HttpResponse.json({
          scheme_id: SCHEME_SALES_ID,
          collaborators_version: 1,
          grants: [],
        }),
      ),
    )

    renderAssessmentRoute(
      ['assessment:scheme:read', 'assessment:scheme:manage', 'org:department:read', 'assessment:data_source:read'],
      `/assessment/schemes/${SCHEME_SALES_ID}`,
    )

    expect(await screen.findByRole('heading', { name: '销售部月度绩效考核方案' })).toBeInTheDocument()
    expect(screen.getAllByText('sales_monthly').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('覆盖华东与华南销售团队月度业绩与回款综合考核')).toBeInTheDocument()
    expect(screen.getAllByText('销售中心').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('销售业务数仓')).toBeInTheDocument()

    // 公式版本概览展示
    expect(await screen.findByText('2026-11')).toBeInTheDocument()
    expect(screen.getByText('2026-12')).toBeInTheDocument()
    expect(screen.getByText('已发布')).toBeInTheDocument()
    expect(screen.getByText('待逐条确认')).toBeInTheDocument()
    expect(screen.getByText('已通过试算')).toBeInTheDocument()

    // 详情页支持居中编辑弹窗
    await user.click(screen.getByRole('button', { name: '编辑方案' }))
    const editDialog = await screen.findByRole('dialog')
    expect(within(editDialog).getByRole('heading', { name: '编辑考核方案' })).toBeInTheDocument()
  })

  test('详情页遭遇对象级授权拒绝（404）与权限拒绝（403）时展示准确中文提示', async () => {
    server.use(
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}`, () =>
        HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: '考核方案不存在', detail: null }, { status: 404 }),
      ),
    )

    const notFoundView = renderAssessmentRoute(['assessment:scheme:read'], `/assessment/schemes/${SCHEME_SALES_ID}`)
    expect(await screen.findByText('无法访问该考核方案')).toBeInTheDocument()
    expect(screen.getByText(/未被授予该方案的对象级访问权限/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '返回方案列表' })).toBeInTheDocument()
    notFoundView.view.unmount()

    server.use(
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_READONLY_ID}`, () =>
        HttpResponse.json(
          { code: ErrorCode.PERMISSION_DENIED, message: 'forbidden raw', detail: null },
          { status: 403 },
        ),
      ),
    )

    renderAssessmentRoute(['assessment:scheme:read'], `/assessment/schemes/${SCHEME_READONLY_ID}`)
    const deniedRegion = await screen.findByRole('region', { name: '无权访问该考核方案' })
    expect(within(deniedRegion).getByText(/缺少访问该考核方案所需的功能权限或部门域授权/)).toBeInTheDocument()
    expect(within(deniedRegion).queryByText('forbidden raw')).not.toBeInTheDocument()
  })

  test('协作者管理支持员工与部门（含下级部门）增删保存，携带版本号处理并发冲突，并在对象级授权拒绝与只读态正确提示', async () => {
    const user = userEvent.setup()
    let currentGrants: AssessmentCollaboratorItem[] = [makeCollaborator()]
    let currentVersion = 1
    let capturedPutPayload: Record<string, unknown> | null = null
    let shouldDenyPut = false

    server.use(
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}`, () => HttpResponse.json(makeScheme())),
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}/versions`, () =>
        HttpResponse.json({ scheme_id: SCHEME_SALES_ID, items: [], total: 0 }),
      ),
      http.get(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}/collaborators`, () =>
        HttpResponse.json({ scheme_id: SCHEME_SALES_ID, collaborators_version: currentVersion, grants: currentGrants }),
      ),
      http.put(`/api/v1/tenant/assessments/schemes/${SCHEME_SALES_ID}/collaborators`, async ({ request }) => {
        if (shouldDenyPut) {
          return HttpResponse.json(
            { code: ErrorCode.PERMISSION_DENIED, message: 'raw deny', detail: null },
            { status: 403 },
          )
        }
        const body = (await request.json()) as {
          expected_collaborators_version: number
          grants: Array<{
            grantee_type: ObjectGrantGranteeType
            grantee_id: string
            include_descendants: boolean
            access_level: ObjectGrantAccessLevel
          }>
        }
        capturedPutPayload = body
        if (body.expected_collaborators_version !== currentVersion) {
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: 'raw conflict',
              detail: { current_version: currentVersion },
            },
            { status: 409 },
          )
        }
        currentVersion += 1
        currentGrants = body.grants.map((g, idx) => ({
          id: `00000000-0000-4000-8000-00000000098${String(idx)}`,
          grantee_type: g.grantee_type,
          grantee_id: g.grantee_id,
          grantee_name: g.grantee_id === DEPT_SALES_ID ? '销售中心' : g.grantee_id === EMP_OWNER_ID ? '张明' : '李华',
          include_descendants: g.include_descendants,
          access_level: g.access_level,
          granted_by_employee_id: EMP_OWNER_ID,
          granted_at: '2026-12-10T10:00:00Z',
        }))
        return HttpResponse.json({
          scheme_id: SCHEME_SALES_ID,
          collaborators_version: currentVersion,
          grants: currentGrants,
        })
      }),
    )

    const managerView = renderAssessmentRoute(
      ['assessment:scheme:read', 'assessment:scheme:manage', 'org:department:read', 'user:employee:read'],
      `/assessment/schemes/${SCHEME_SALES_ID}?tab=collaborators`,
    )

    // 现有员工协作者展示，并支持再添加一名员工协作者（张明）
    const panel = await screen.findByRole('tabpanel')
    expect(await within(panel).findByText('李华')).toBeInTheDocument()

    const empItem = (await within(panel).findByText('EMP001')).closest('li')
    expect(empItem).not.toBeNull()
    await user.click(within(empItem as HTMLElement).getByRole('button', { name: '添加' }))

    // 切换到“按部门”并添加销售中心（默认勾选含下级部门）
    const typeSelect = within(panel).getByRole('button', { name: /协作者类型/ })
    await user.click(typeSelect)
    await user.click(await screen.findByRole('option', { name: '按部门' }))

    const deptCheckbox = within(panel).getByRole('checkbox', { name: '包含下级部门' })
    expect(deptCheckbox).toBeChecked()

    const deptListItem = (await within(panel).findByText('销售中心')).closest('li')
    expect(deptListItem).not.toBeNull()
    await user.click(within(deptListItem as HTMLElement).getByRole('button', { name: '添加' }))

    // 移除原员工协作者李华
    await user.click(within(panel).getByRole('button', { name: '移除协作者 李华' }))

    // 保存协作者
    await user.click(within(panel).getByRole('button', { name: '保存协作者' }))
    expect(await within(panel).findByText('协作者授权已保存')).toBeInTheDocument()
    expect(capturedPutPayload).toEqual({
      expected_collaborators_version: 1,
      grants: [
        {
          grantee_type: ObjectGrantGranteeType.employee,
          grantee_id: EMP_OWNER_ID,
          include_descendants: false,
          access_level: ObjectGrantAccessLevel.edit,
        },
        {
          grantee_type: ObjectGrantGranteeType.department,
          grantee_id: DEPT_SALES_ID,
          include_descendants: true,
          access_level: ObjectGrantAccessLevel.edit,
        },
      ],
    })

    // 他人在此期间保存了协作者（服务端版本前进到 v5）：基于 v2 的整表替换被拒，提示刷新且不覆盖他人修改
    currentVersion = 5
    await user.click(within(panel).getByRole('checkbox', { name: '销售中心 包含下级部门' }))
    await user.click(within(panel).getByRole('button', { name: '保存协作者' }))
    expect(
      await within(panel).findByText(
        '协作者清单冲突：当前提交基于 v2，服务端已更新至 v5。请刷新最新数据后再重新编辑保存。',
      ),
    ).toBeInTheDocument()
    expect(within(panel).queryByText('raw conflict')).not.toBeInTheDocument()

    // 刷新后基于最新版本重新编辑保存成功
    await user.click(within(panel).getByRole('button', { name: '刷新' }))
    const refreshedDept = await within(panel).findByRole('checkbox', { name: '销售中心 包含下级部门' })
    await user.click(refreshedDept)
    await user.click(within(panel).getByRole('button', { name: '保存协作者' }))
    expect(await within(panel).findByText('协作者授权已保存')).toBeInTheDocument()
    expect(capturedPutPayload).toMatchObject({ expected_collaborators_version: 5 })

    // 再次保存遭遇对象级授权拒绝（403 PERMISSION_DENIED）
    shouldDenyPut = true
    await user.click(within(panel).getByRole('checkbox', { name: '销售中心 包含下级部门' }))
    await user.click(within(panel).getByRole('button', { name: '保存协作者' }))
    expect(
      await within(panel).findByText(/对象级授权拒绝：仅考核方案负责人或具备目标部门域方案管理权限/),
    ).toBeInTheDocument()
    managerView.view.unmount()

    // 只读用户查看协作者清单，不展示增删与保存按钮
    renderAssessmentRoute(['assessment:scheme:read'], `/assessment/schemes/${SCHEME_SALES_ID}?tab=collaborators`)
    const readOnlyPanel = await screen.findByRole('tabpanel')
    expect(await within(readOnlyPanel).findByText('销售中心')).toBeInTheDocument()
    // 冲突刷新后保存的版本已取消“含下级部门”
    expect(within(readOnlyPanel).getByText('仅本部门')).toBeInTheDocument()
    expect(within(readOnlyPanel).queryByRole('button', { name: '保存协作者' })).not.toBeInTheDocument()
    expect(within(readOnlyPanel).queryByRole('button', { name: /移除协作者/ })).not.toBeInTheDocument()
  })
})
