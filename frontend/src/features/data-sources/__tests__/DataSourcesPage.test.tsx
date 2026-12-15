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
  type DataSourceItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

import { DS_ID, TENANT_ID, makeSession, makeDataSourceItem, makeTablesResponse } from '@/test/data-source-fixtures'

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
    const passwordError = '修改连接主机、端口、数据库名、账号或降低 SSL 模式时，必须重新输入数据库密码'
    expect(await within(dialog).findByText(passwordError)).toBeInTheDocument()
    expect(previewCalled).toBe(false)

    await user.click(within(dialog).getByRole('button', { name: '保存修改' }))
    expect(patchCalled).toBe(false)
    expect(within(dialog).getByText(passwordError)).toBeInTheDocument()
    await user.clear(hostInput)
    await user.type(hostInput, makeDataSourceItem().host)
    await user.click(within(dialog).getByRole('button', { name: '测试连接' }))
    expect(await within(dialog).findByText('只读连接测试通过')).toBeInTheDocument()
    expect(previewCalled).toBe(true)
    expect(within(dialog).queryByText(passwordError)).not.toBeInTheDocument()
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
    expect(dialog.getAllByText(/输入参数或目标连接校验失败/)).toHaveLength(1)
    await user.type(schema, 'b')
    expect(dialog.queryByText('预检账号不匹配')).not.toBeInTheDocument()
    expect(dialog.getByText('保存名称重复')).toBeInTheDocument()
    expect(dialog.getByText(/输入参数或目标连接校验失败/)).toBeInTheDocument()

    server.use(
      http.post('/api/v1/tenant/data-sources/preview-connection', () =>
        HttpResponse.json({ code: ErrorCode.PERMISSION_DENIED, message: '拒绝', detail: null }, { status: 403 }),
      ),
    )
    await user.click(preview)
    expect(await dialog.findByText(/操作被拒绝/)).toBeInTheDocument()
    expect(dialog.getByText(/输入参数或目标连接校验失败/)).toBeInTheDocument()
    await user.type(schema, 'c')
    expect(dialog.queryByText(/操作被拒绝/)).not.toBeInTheDocument()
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

  test('列表展示 4 种数据源类型徽章，且新建扩展只读连接器自动切换默认端口、呈现安全提示并携带 connector_config', async () => {
    const user = userEvent.setup()
    let previewPayload: Record<string, unknown> | null = null
    let createPayload: Record<string, unknown> | null = null

    const allKindItems: DataSourceItem[] = [
      makeDataSourceItem({
        id: '00000000-0000-4000-8000-000000000901',
        code: 'pg_dw',
        name: '核心 PG 数仓',
        db_kind: DataSourceDbKind.postgresql,
      }),
      makeDataSourceItem({
        id: '00000000-0000-4000-8000-000000000902',
        code: 'market_api',
        name: '外部行情 JSON API',
        db_kind: DataSourceDbKind.http_json,
        host: 'api.market.example.com',
        port: 443,
        ssl_mode: DataSourceSslMode.require,
        allowed_tables: ['v1/quotes.json'],
        connector_config: {
          endpoint_path: '/v1',
          records_path: 'data.items',
          auth_header_mode: 'bearer',
          query_timeout_seconds: 8,
          max_bytes: 5 * 1024 * 1024,
        },
      }),
      makeDataSourceItem({
        id: '00000000-0000-4000-8000-000000000903',
        code: 'ch_ro',
        name: '点击流 ClickHouse 只读库',
        db_kind: DataSourceDbKind.clickhouse_http,
        host: 'ch.example.com',
        port: 8443,
        ssl_mode: DataSourceSslMode.require,
        allowed_tables: ['events_daily'],
        connector_config: {
          endpoint_path: '/',
          auth_header_mode: 'basic',
          query_timeout_seconds: 10,
          max_bytes: 10 * 1024 * 1024,
        },
      }),
      makeDataSourceItem({
        id: '00000000-0000-4000-8000-000000000904',
        code: 'remote_parquet',
        name: '远程归档 Parquet 文件源',
        db_kind: DataSourceDbKind.remote_file_https,
        host: 'files.example.com',
        port: 443,
        ssl_mode: DataSourceSslMode.require,
        allowed_tables: ['2026/sales.parquet'],
        connector_config: {
          endpoint_path: '/exports',
          file_format: 'parquet',
          auth_header_mode: 'none',
          query_timeout_seconds: 12,
          max_bytes: 10 * 1024 * 1024,
        },
      }),
    ]

    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: allKindItems, total: allKindItems.length, page: 1, page_size: 20 }),
      ),
      http.post('/api/v1/tenant/data-sources/preview-connection', async ({ request }) => {
        previewPayload = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          ok: true,
          latency_ms: 21,
          server_version: 'HTTPS JSON',
          message: '只读连接测试通过',
          tested_at: '2026-12-15T08:00:00Z',
        })
      }),
      http.post('/api/v1/tenant/data-sources', async ({ request }) => {
        createPayload = (await request.json()) as Record<string, unknown>
        return HttpResponse.json(
          makeDataSourceItem({
            id: '00000000-0000-4000-8000-000000000988',
            code: String(createPayload.code),
            name: String(createPayload.name),
            db_kind: createPayload.db_kind as DataSourceDbKind,
            host: String(createPayload.host),
            port: Number(createPayload.port),
            connector_config: (createPayload.connector_config as Record<string, unknown> | undefined) ?? {},
          }),
          { status: 201 },
        )
      }),
    )

    renderDataSourcesPage(['data_source:read', 'data_source:manage'])

    // 验证 4 种数据源类型徽章在列表中均正确渲染
    expect(await screen.findByText('核心 PG 数仓')).toBeInTheDocument()
    expect(screen.getByText('PostgreSQL')).toBeInTheDocument()
    expect(screen.getByText('HTTPS JSON')).toBeInTheDocument()
    expect(screen.getByText('ClickHouse HTTP')).toBeInTheDocument()
    expect(screen.getByText('远程 HTTPS 文件')).toBeInTheDocument()

    // 打开新建弹窗，先验证 ClickHouse HTTP 自动切换端口为 8443，再切换至 HTTP JSON 自动切为 443
    await user.click(screen.getByRole('button', { name: '新建数据源' }))
    const dialog = await screen.findByRole('dialog')

    await user.click(within(dialog).getByRole('button', { name: /数据源连接器类型/ }))
    await user.click(await screen.findByRole('option', { name: 'ClickHouse 只读 HTTP' }))
    expect(within(dialog).getByLabelText(/^端口/)).toHaveValue('8443')

    await user.click(within(dialog).getByRole('button', { name: /数据源连接器类型/ }))
    await user.click(await screen.findByRole('option', { name: '远程 HTTPS CSV/Parquet 文件' }))
    expect(within(dialog).getByLabelText(/^端口/)).toHaveValue('443')
    expect(within(dialog).getByRole('button', { name: /远程文件格式/ })).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: /数据源连接器类型/ }))
    await user.click(await screen.findByRole('option', { name: '只读 HTTPS JSON API' }))
    expect(within(dialog).getByLabelText(/^端口/)).toHaveValue('443')
    expect(within(dialog).getByText(/扩展只读连接器安全底线/)).toBeInTheDocument()
    expect(within(dialog).getByText(/强制 HTTPS 传输并禁用 3xx 重定向/)).toBeInTheDocument()

    await user.type(within(dialog).getByLabelText(/数据源编码/), 'orders_api')
    await user.type(within(dialog).getByLabelText(/数据源名称/), '订单公开只读 API')
    await user.type(within(dialog).getByLabelText(/HTTPS 主机域名/), 'api.orders.example.com')
    await user.type(within(dialog).getByLabelText(/业务数据库名/), 'orders_domain')

    const endpointInput = within(dialog).getByLabelText(/接口 \/ 目录路径/)
    await user.clear(endpointInput)
    await user.type(endpointInput, '/v2')
    await user.type(within(dialog).getByLabelText(/JSON 记录数组路径/), 'data.items')

    await user.click(within(dialog).getByRole('button', { name: /认证头模式/ }))
    await user.click(await screen.findByRole('option', { name: /Bearer 令牌/ }))

    await user.type(within(dialog).getByLabelText(/只读账号/), 'api_reader')
    await user.type(within(dialog).getByLabelText(/只读加密凭据/), 'BearerToken#2026')
    await user.type(within(dialog).getByLabelText(/允许访问的白名单资源路径/), 'orders/daily.json')

    await user.click(within(dialog).getByRole('button', { name: '测试连接' }))
    expect(await within(dialog).findByText('只读连接测试通过')).toBeInTheDocument()
    expect(previewPayload).toMatchObject({
      db_kind: DataSourceDbKind.http_json,
      host: 'api.orders.example.com',
      port: 443,
      allowed_tables: ['orders/daily.json'],
      connector_config: {
        endpoint_path: '/v2',
        records_path: 'data.items',
        auth_header_mode: 'bearer',
        query_timeout_seconds: 10,
        max_bytes: 10 * 1024 * 1024,
      },
    })

    await user.click(within(dialog).getByRole('button', { name: '创建数据源' }))
    expect(await screen.findByText('已新建业务数据源「订单公开只读 API」')).toBeInTheDocument()
    expect(createPayload).toMatchObject({
      code: 'orders_api',
      db_kind: DataSourceDbKind.http_json,
      connector_config: {
        endpoint_path: '/v2',
        records_path: 'data.items',
        auth_header_mode: 'bearer',
        query_timeout_seconds: 10,
        max_bytes: 10 * 1024 * 1024,
      },
    })
  })

  test('编辑非 PG 扩展数据源修改接口路径且留空凭据时拦截提交，重填凭据后携带 connector_config 提交', async () => {
    const user = userEvent.setup()
    let patchPayload: Record<string, unknown> | null = null

    const remoteFileItem = makeDataSourceItem({
      id: DS_ID,
      code: 'remote_csv',
      name: '远程对账 CSV 源',
      db_kind: DataSourceDbKind.remote_file_https,
      host: 'files.example.com',
      port: 443,
      ssl_mode: DataSourceSslMode.require,
      allowed_tables: ['daily.csv'],
      connector_config: {
        endpoint_path: '/v1/exports',
        file_format: 'csv',
        auth_header_mode: 'bearer',
        query_timeout_seconds: 10,
        max_bytes: 10 * 1024 * 1024,
      },
    })

    server.use(
      http.get('/api/v1/tenant/data-sources', () =>
        HttpResponse.json({ items: [remoteFileItem], total: 1, page: 1, page_size: 20 }),
      ),
      http.patch(`/api/v1/tenant/data-sources/${DS_ID}`, async ({ request }) => {
        patchPayload = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({ ...remoteFileItem, version: 2 })
      }),
    )

    renderDataSourcesPage(['data_source:read', 'data_source:manage'])
    const row = (await screen.findByText('远程对账 CSV 源')).closest('tr')
    await user.click(within(row as HTMLElement).getByRole('button', { name: '编辑' }))

    const dialog = await screen.findByRole('dialog')
    const endpointInput = within(dialog).getByLabelText(/接口 \/ 目录路径/)
    await user.clear(endpointInput)
    await user.type(endpointInput, '/v2/exports')

    await user.click(within(dialog).getByRole('button', { name: '保存修改' }))
    expect(await within(dialog).findByText(/必须重新输入加密凭据以防重定向外泄/)).toBeInTheDocument()
    expect(patchPayload).toBeNull()

    await user.type(within(dialog).getByLabelText(/只读加密凭据/), 'RotatedToken#8888')
    await user.click(within(dialog).getByRole('button', { name: '保存修改' }))
    expect(await screen.findByText('已保存业务数据源「远程对账 CSV 源」配置')).toBeInTheDocument()
    expect(patchPayload).toMatchObject({
      expected_version: 1,
      connector_config: {
        endpoint_path: '/v2/exports',
        file_format: 'csv',
        auth_header_mode: 'bearer',
        query_timeout_seconds: 10,
        max_bytes: 10 * 1024 * 1024,
      },
    })
  })
})
