import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  DataSourceDbKind,
  DataSourceSslMode,
  DataSourceStatus,
  ErrorCode,
  SessionType,
  type CurrentSessionResponse,
  type DataSourceItem,
  type DataSourceTablesResponse,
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
const DS_ID = '00000000-0000-4000-8000-000000000901'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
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
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: DEPT_ROOT_ID, name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.analysis.data_sources', title: '数据源', path: '/analysis/data-sources' }],
    permissions,
  }
}

function makeDataSourceItem(overrides?: Partial<DataSourceItem>): DataSourceItem {
  return {
    id: DS_ID,
    code: 'sales_dw',
    name: '销售业务数仓（只读）',
    description: '用于分析订单与回款数据',
    db_kind: DataSourceDbKind.postgresql,
    host: '10.0.10.21',
    port: 5432,
    database_name: 'sales_analytics',
    schema_name: 'public',
    username: 'analytics_ro',
    password_masked: '••••••••9012',
    password_last4: '9012',
    ssl_mode: DataSourceSslMode.prefer,
    allowed_tables: ['monthly_sales', 'monthly_collections'],
    status: DataSourceStatus.enabled,
    last_tested_at: '2026-12-10T02:00:00Z',
    last_test_ok: true,
    last_test_message: '只读连接测试成功（PostgreSQL 18.6）',
    version: 1,
    created_by_employee_id: '00000000-0000-4000-8000-000000000301',
    created_at: '2026-12-09T08:00:00Z',
    updated_at: '2026-12-10T02:00:00Z',
    ...overrides,
  }
}

function makeTablesResponse(): DataSourceTablesResponse {
  return {
    data_source_id: DS_ID,
    schema_name: 'public',
    allowed_tables: ['monthly_sales'],
    tables: [
      {
        table_name: 'monthly_sales',
        exists_in_schema: true,
        columns: [
          {
            column_name: 'employee_no',
            data_type: 'character varying',
            udt_name: 'varchar',
            is_nullable: false,
            ordinal_position: 1,
          },
          {
            column_name: 'sales_actual',
            data_type: 'double precision',
            udt_name: 'float8',
            is_nullable: false,
            ordinal_position: 2,
          },
        ],
      },
    ],
  }
}

function renderDataSourcesPage(permissions: string[]) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeSession(permissions)
  server.use(http.get('*/api/v1/session/me', () => HttpResponse.json(session)))
  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)

  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ['/analysis/data-sources'] }),
    sessionManager: manager,
  })

  const view = render(<RouterProvider router={router} />)
  return { view, queryClient, manager }
}

describe('DataSourcesPage 租户业务数据源管理页', () => {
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

  test('支持列表展示、新建数据源（含预检测试与密码零缓存清空）、连接测试弹窗、白名单表结构探测与停用启用', async () => {
    const user = userEvent.setup()
    let items: DataSourceItem[] = [makeDataSourceItem()]

    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({
          items,
          total: items.length,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('/api/v1/tenant/data-sources/preview-connection', () =>
        HttpResponse.json({
          ok: true,
          latency_ms: 14,
          server_version: '18.6',
          message: '只读连接测试成功（PostgreSQL 18.6）',
          tested_at: '2026-12-10T03:00:00Z',
        }),
      ),
      http.post('/api/v1/tenant/data-sources', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>
        const created = makeDataSourceItem({
          id: '00000000-0000-4000-8000-000000000999',
          code: String(body.code),
          name: String(body.name),
          host: String(body.host),
          database_name: String(body.database_name),
          allowed_tables: Array.isArray(body.allowed_tables) ? (body.allowed_tables as string[]) : [],
        })
        items = [created, ...items]
        return HttpResponse.json(created, { status: 201 })
      }),
      http.post(`/api/v1/tenant/data-sources/${DS_ID}/test-connection`, () =>
        HttpResponse.json({
          ok: true,
          latency_ms: 18,
          server_version: '18.6',
          message: '只读连接测试成功（PostgreSQL 18.6）',
          tested_at: '2026-12-10T03:05:00Z',
        }),
      ),
      http.get(`/api/v1/tenant/data-sources/${DS_ID}/tables`, () => HttpResponse.json(makeTablesResponse())),
      http.post(`/api/v1/tenant/data-sources/${DS_ID}/disable`, () => {
        items = items.map((item) =>
          item.id === DS_ID ? { ...item, status: DataSourceStatus.disabled, version: item.version + 1 } : item,
        )
        return HttpResponse.json(items.find((item) => item.id === DS_ID))
      }),
    )

    const { queryClient } = renderDataSourcesPage(['data_source:read', 'data_source:manage'])

    expect(await screen.findByText('销售业务数仓（只读）')).toBeInTheDocument()
    expect(screen.getByText('••••••••9012')).toBeInTheDocument()

    // 1) 新建弹窗：预检连接 + 创建提交，并验证 MutationCache 中不滞留密码
    await user.click(screen.getByRole('button', { name: '新建数据源' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText(/数据源编码/), 'hr_metrics')
    await user.type(within(dialog).getByLabelText(/数据源名称/), '人力指标只读库')
    await user.type(within(dialog).getByLabelText(/PostgreSQL 主机地址/), '10.0.10.22')
    await user.type(within(dialog).getByLabelText(/业务数据库名/), 'hr_analytics')
    await user.type(within(dialog).getByLabelText(/只读账号/), 'hr_ro')
    await user.type(within(dialog).getByLabelText(/只读密码/), 'SuperSecret#9999')
    await user.type(within(dialog).getByLabelText(/允许访问的白名单表/), 'monthly_headcount')

    await user.click(within(dialog).getByRole('button', { name: '测试连接' }))
    expect(await within(dialog).findByText('只读连接测试通过')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '创建数据源' }))
    expect(await screen.findByText('已新建业务数据源「人力指标只读库」')).toBeInTheDocument()

    // 含密码 Mutation 已 reset 且 gcTime=0，不残留明文密码变量
    const cachedMutations = queryClient.getMutationCache().getAll()
    for (const mut of cachedMutations) {
      expect(JSON.stringify(mut.state.variables ?? '')).not.toContain('SuperSecret#9999')
    }

    // 2) 查看白名单表结构弹窗
    const tableRow = screen.getByText('销售业务数仓（只读）').closest('tr')
    expect(tableRow).not.toBeNull()
    await user.click(within(tableRow as HTMLElement).getByRole('button', { name: '表结构' }))
    const schemaDialog = await screen.findByRole('dialog')
    expect(await within(schemaDialog).findByText('monthly_sales')).toBeInTheDocument()
    expect(within(schemaDialog).getByText('sales_actual')).toBeInTheDocument()
    await user.click(within(schemaDialog).getByRole('button', { name: '关闭' }))

    // 3) 行内测试连接 -> 居中结果反馈弹窗
    const refreshedRow = (await screen.findByText('销售业务数仓（只读）')).closest('tr')
    await user.click(within(refreshedRow as HTMLElement).getByRole('button', { name: '测试连接' }))
    const testDialog = await screen.findByRole('dialog')
    expect(await within(testDialog).findByText('只读连接测试成功')).toBeInTheDocument()
    await user.click(within(testDialog).getByRole('button', { name: '知道了' }))

    // 4) 停用数据源
    const rowForDisable = (await screen.findByText('销售业务数仓（只读）')).closest('tr')
    await user.click(within(rowForDisable as HTMLElement).getByRole('button', { name: '停用' }))
    const confirmDialog = await screen.findByRole('alertdialog')
    await user.click(within(confirmDialog).getByRole('button', { name: '确认停用' }))
    expect(await screen.findByText('已停用业务数据源「销售业务数仓（只读）」')).toBeInTheDocument()
  })

  test('拦截系统内部库时按稳定错误码 PERMISSION_DENIED 展示安全拒绝提示', async () => {
    const user = userEvent.setup()
    server.use(
      http.get('/api/v1/tenant/data-sources', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.post('/api/v1/tenant/data-sources', () =>
        HttpResponse.json(
          { code: ErrorCode.PERMISSION_DENIED, message: '禁止将系统内部平台库或租户库配置为业务数据源', detail: null },
          { status: 403 },
        ),
      ),
    )

    renderDataSourcesPage(['data_source:read', 'data_source:manage'])
    await user.click(await screen.findByRole('button', { name: '新建数据源' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText(/数据源编码/), 'bad_ds')
    await user.type(within(dialog).getByLabelText(/数据源名称/), '非法内部库')
    await user.type(within(dialog).getByLabelText(/PostgreSQL 主机地址/), '127.0.0.1')
    await user.type(within(dialog).getByLabelText(/业务数据库名/), 'tenant_other')
    await user.type(within(dialog).getByLabelText(/只读账号/), 'ro')
    await user.type(within(dialog).getByLabelText(/只读密码/), 'Pass123456')

    await user.click(within(dialog).getByRole('button', { name: '创建数据源' }))
    await waitFor(() => {
      expect(within(dialog).getByText(/禁止连接系统内部平台库/)).toBeInTheDocument()
    })
  })

  test('无 data_source:read 权限直达 /analysis/data-sources 显示无权限访问', async () => {
    renderDataSourcesPage(['org:department:read'])
    expect(await screen.findByRole('region', { name: '无权限访问' })).toBeInTheDocument()
  })

  test('编辑态改动连接主机但留空密码时，前端立即拦截测试连接与保存并提示重填密码', async () => {
    const user = userEvent.setup()
    let patchCalled = false
    let previewCalled = false
    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: [makeDataSourceItem()], total: 1, page: 1, page_size: 20 }),
      ),
      http.patch('/api/v1/tenant/data-sources/:id', () => {
        patchCalled = true
        return HttpResponse.json(makeDataSourceItem())
      }),
      http.post('/api/v1/tenant/data-sources/preview-connection', () => {
        previewCalled = true
        return HttpResponse.json({
          ok: true,
          latency_ms: 5,
          server_version: '18.6',
          message: 'ok',
          tested_at: '2026-12-10T02:00:00Z',
        })
      }),
    )

    renderDataSourcesPage(['data_source:read', 'data_source:manage'])
    const row = (await screen.findByText('销售业务数仓（只读）')).closest('tr')
    await user.click(within(row as HTMLElement).getByRole('button', { name: '编辑' }))

    const dialog = await screen.findByRole('dialog')
    const hostInput = within(dialog).getByLabelText(/PostgreSQL 主机地址/)
    await user.clear(hostInput)
    await user.type(hostInput, '10.0.10.99')

    await user.click(within(dialog).getByRole('button', { name: '测试连接' }))
    expect(
      await within(dialog).findByText('修改连接主机、端口、数据库名、账号或降低 SSL 模式时，必须重新输入数据库密码'),
    ).toBeInTheDocument()
    expect(previewCalled).toBe(false)

    await user.click(within(dialog).getByRole('button', { name: '保存修改' }))
    expect(patchCalled).toBe(false)
  })

  test('修改连接参数清除预检错误，保留保存失败的提示和未改字段错误', async () => {
    const user = userEvent.setup()
    const invalid = (field: string, message: string) =>
      HttpResponse.json(
        {
          code: ErrorCode.VALIDATION_FAILED,
          message: '校验未通过',
          detail: { fields: [{ loc: ['body', field], message }] },
        },
        { status: 422 },
      )
    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: [makeDataSourceItem()], total: 1, page: 1, page_size: 20 }),
      ),
      http.post('/api/v1/tenant/data-sources/preview-connection', () => invalid('username', '预检账号不匹配')),
      http.patch('/api/v1/tenant/data-sources/:id', () => invalid('name', '保存名称重复')),
    )
    renderDataSourcesPage(['data_source:read', 'data_source:manage'])
    const row = (await screen.findByText('销售业务数仓（只读）')).closest('tr')
    await user.click(within(row as HTMLElement).getByRole('button', { name: '编辑' }))
    const dialog = within(await screen.findByRole('dialog'))
    const preview = dialog.getByRole('button', { name: '测试连接' })
    const schema = dialog.getByLabelText(/默认 Schema/)
    await user.click(preview)
    expect(await dialog.findByText('预检账号不匹配')).toBeInTheDocument()
    expect(dialog.getByText(/输入参数或目标连接校验失败/)).toBeInTheDocument()
    await user.type(schema, 'a')
    expect(dialog.queryByText('预检账号不匹配')).not.toBeInTheDocument()
    expect(dialog.queryByText(/输入参数或目标连接校验失败/)).not.toBeInTheDocument()
    await user.click(dialog.getByRole('button', { name: '保存修改' }))
    expect(await dialog.findByText('保存名称重复')).toBeInTheDocument()
    await user.click(preview)
    expect(await dialog.findByText('预检账号不匹配')).toBeInTheDocument()
    await user.type(schema, 'b')
    expect(dialog.queryByText('预检账号不匹配')).not.toBeInTheDocument()
    expect(dialog.getByText('保存名称重复')).toBeInTheDocument()
    expect(dialog.getByText(/输入参数或目标连接校验失败/)).toBeInTheDocument()
  })

  test.each([true, false, null])('连接参数已变更时丢弃上次预检结果（null 代表请求失败），响应为 %s', async (ok) => {
    let pendingResolve!: () => void
    const pending = new Promise<void>((resolve) => {
      pendingResolve = resolve
    })
    let startedResolve!: () => void
    const started = new Promise<void>((resolve) => {
      startedResolve = resolve
    })
    const user = userEvent.setup()
    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: [makeDataSourceItem()], total: 1, page: 1, page_size: 20 }),
      ),
      http.post('/api/v1/tenant/data-sources/preview-connection', async () => {
        startedResolve()
        await pending
        if (ok === null)
          return HttpResponse.json(
            { code: ErrorCode.PERMISSION_DENIED, message: '拒绝', detail: null },
            { status: 403 },
          )
        return HttpResponse.json({
          ok,
          latency_ms: 5,
          server_version: '18.6',
          message: '已过期的结果',
          tested_at: '2026-12-10T02:00:00Z',
        })
      }),
    )
    renderDataSourcesPage(['data_source:read', 'data_source:manage'])
    const row = (await screen.findByText('销售业务数仓（只读）')).closest('tr')
    await user.click(within(row as HTMLElement).getByRole('button', { name: '编辑' }))
    const dialog = within(await screen.findByRole('dialog'))
    await user.click(dialog.getByRole('button', { name: '测试连接' }))
    await started
    await user.type(dialog.getByLabelText(/PostgreSQL 主机地址/), '2')
    pendingResolve()
    await waitFor(() => {
      expect(dialog.getByRole('button', { name: '保存修改' })).toBeEnabled()
    })
    expect(dialog.queryByText(/禁止连接系统内部平台库/)).not.toBeInTheDocument()
    expect(dialog.queryByText(/已过期的结果/)).not.toBeInTheDocument()
  })
})
