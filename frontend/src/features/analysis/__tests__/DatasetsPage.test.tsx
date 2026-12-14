import { QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { onTestFinished } from 'vitest'

import { ErrorCode, type DatasetItem } from '@/api/generated/model'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse } from '@/test/announcement-gate-helpers'
import { DS_ID, makeDataSourceItem, makeSession, makeTablesResponse, TENANT_ID } from '@/test/data-source-fixtures'
import { selectProOption } from '@/test/pro-controls-helpers'

const sources = '/api/v1/tenant/data-sources'
const rows = Array.from({ length: 101 }, (_, i) =>
  makeDataSourceItem({
    id: `00000000-0000-4000-8000-${String(801 + i).padStart(12, '0')}`,
    name: `业务库${String(i + 1)}`,
    code: `db_${String(i + 1)}`,
  }),
)
const dataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000701',
  name: '销售',
  kind: 'external',
  version: 1,
  columns: { sales_actual: 'measure' },
  group_by: [],
  filterable: [],
  person_related: true,
  can_edit: true,
  management: {
    name: '销售',
    definition: {
      kind: 'external',
      external: {
        source_id: DS_ID,
        table: 'monthly_sales',
        employee_no_column: 'employee_no',
        columns: { sales_actual: 'measure' },
        person_related: true,
      },
    },
  },
}
const server = setupServer(
  http.get(PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse),
  http.get('/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
  http.get(`${sources}/:id`, ({ params }) => HttpResponse.json(rows.find((r) => r.id === params.id))),
  http.get(`${sources}/:id/tables`, ({ params }) =>
    HttpResponse.json({ ...makeTablesResponse(), data_source_id: params.id }),
  ),
)
beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})
afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})
afterAll(() => {
  server.close()
})

async function openEditor() {
  const user = userEvent.setup()
  const session = makeSession(['data_source:read', 'data_source:manage'])
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  const client = createAppQueryClient()
  render(
    <QueryClientProvider client={client}>
      <DatasetsPage />
    </QueryClientProvider>,
  )
  await user.click(await screen.findByRole('button', { name: '编辑' }))
  const dialog = within(await screen.findByRole('dialog'))
  return { user, dialog, session, client }
}

test('按有效页长查到第 101 个启用源，跨页回显，切换来源才清空表和字段', async () => {
  const requests: URLSearchParams[] = []
  server.use(
    http.get(sources, ({ request }) => {
      const params = new URL(request.url).searchParams
      requests.push(params)
      const page = Number(params.get('page'))
      const pageSize = 50
      return HttpResponse.json({
        items: rows.slice((page - 1) * pageSize, page * pageSize),
        total: rows.length,
        page,
        page_size: pageSize,
      })
    }),
  )
  const { user, dialog } = await openEditor()
  const source = dialog.getByRole('button', { name: /只读数据源/ })
  await waitFor(() => {
    expect(source).toHaveTextContent('业务库101')
  })
  expect(await dialog.findByText('可用字段')).toBeInTheDocument()
  const next = dialog.getByRole('button', { name: '下一页数据源' })
  expect(requests).toHaveLength(1)
  await user.click(next)
  await dialog.findByText('第 2 / 3 页')
  await user.click(next)
  await dialog.findByText('第 3 / 3 页')
  expect(next).toBeDisabled()
  expect(requests.map((p) => p.get('page'))).toEqual(['1', '2', '3'])
  expect(requests.every((p) => p.get('status') === 'enabled' && p.get('page_size') === '100')).toBe(true)
  await selectProOption(user, source, '业务库101')
  expect(dialog.getByText('可用字段')).toBeInTheDocument()
  await user.click(dialog.getByRole('button', { name: '上一页数据源' }))
  await dialog.findByText('第 2 / 3 页')
  await selectProOption(user, source, '业务库51')
  expect(source).toHaveTextContent('业务库51')
  expect(dialog.queryByText('可用字段')).not.toBeInTheDocument()
  expect(dialog.getByRole('button', { name: /白名单表/ })).toHaveAttribute('data-value', '')
  await user.click(next)
  await dialog.findByText('第 3 / 3 页')
  await selectProOption(user, source, '业务库101')
  expect(source).toHaveAttribute('data-value', DS_ID)
})

test('检索回到第一页，空态、失败重试和迟到结果不混用；租户变更丢弃旧草稿', async () => {
  let unblock!: () => void
  const blocked = new Promise<void>((resolve) => {
    unblock = resolve
  })
  let fail = true
  const seen: string[] = []
  server.use(
    http.get(sources, async ({ request }) => {
      const params = new URL(request.url).searchParams
      const key = params.get('keyword') ?? ''
      seen.push(`${key}/${String(params.get('page'))}`)
      if (key === '旧') await blocked
      if (key === '重试' && fail) {
        fail = false
        return HttpResponse.json({ code: ErrorCode.PERMISSION_DENIED, message: '拒绝', detail: null }, { status: 403 })
      }
      const items = key === '空' ? [] : key === '旧' ? [rows[1]] : [rows[0]]
      return HttpResponse.json({ items, total: key ? items.length : 2, page: Number(params.get('page')), page_size: 1 })
    }),
  )
  const { user, dialog, session, client } = await openEditor()
  const search = dialog.getByRole('searchbox', { name: '搜索数据源' })
  const lookup = async (key: string) => {
    await user.clear(search)
    await user.type(search, `${key}{Enter}`)
  }
  await user.click(await dialog.findByRole('button', { name: '下一页数据源' }))
  await dialog.findByText('第 2 / 2 页')
  await lookup('旧')
  await waitFor(() => {
    expect(seen).toContain('旧/1')
  })
  expect(dialog.getByRole('button', { name: /只读数据源/ })).toBeDisabled()
  await lookup('空')
  expect(await dialog.findByText('没有匹配的启用数据源')).toBeInTheDocument()
  unblock()
  await waitFor(() => {
    expect(client.isFetching()).toBe(0)
  })
  expect(dialog.getByText('没有匹配的启用数据源')).toBeInTheDocument()
  await lookup('重试')
  expect(await dialog.findByRole('alert')).toHaveTextContent('数据源列表加载失败')
  await user.click(dialog.getByRole('button', { name: '重试' }))
  await waitFor(() => {
    expect(dialog.queryByRole('alert')).not.toBeInTheDocument()
  })
  expect(seen.filter((item) => item === '重试/1')).toHaveLength(2)
  await selectProOption(user, dialog.getByRole('button', { name: /只读数据源/ }), '业务库1')
  act(() => {
    sessionManager.store.getState().setSession({
      ...session,
      tenant: { tenant_id: '00000000-0000-4000-8000-000000000102', code: 'beta', name: '乙集团' },
    })
  })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
})

test('末页缩减后回到新的最后一页，保留当前绑定和字段', async () => {
  const seen: number[] = []
  let total = rows.length
  server.use(
    http.get(sources, ({ request }) => {
      const page = Number(new URL(request.url).searchParams.get('page'))
      seen.push(page)
      if (page === 3) total = 100
      return HttpResponse.json({
        items: rows.slice((page - 1) * 50, Math.min(total, page * 50)),
        total,
        page,
        page_size: 50,
      })
    }),
  )
  const { user, dialog } = await openEditor()
  await dialog.findByText('第 1 / 3 页')
  await user.click(dialog.getByRole('button', { name: '下一页数据源' }))
  await dialog.findByText('第 2 / 3 页')
  await user.click(dialog.getByRole('button', { name: '下一页数据源' }))
  await dialog.findByText('第 2 / 2 页')
  expect(seen).toEqual([1, 2, 3, 2])
  expect(dialog.getByRole('button', { name: '下一页数据源' })).toBeDisabled()
  expect(dialog.queryByText('没有匹配的启用数据源')).not.toBeInTheDocument()
  expect(dialog.getByRole('button', { name: /只读数据源/ })).toHaveAttribute('data-value', DS_ID)
  expect(dialog.getByText('可用字段')).toBeInTheDocument()
})

test('已停用的绑定仅能回显，搜索结果不可重新选入它', async () => {
  let release!: () => void
  const pending = new Promise<void>((resolve) => {
    release = resolve
  })
  onTestFinished(release)
  server.use(
    http.get(sources, () => HttpResponse.json({ items: [rows[0]], total: 1, page: 1, page_size: 100 })),
    http.get(`${sources}/${DS_ID}`, async () => {
      await pending
      return HttpResponse.json(makeDataSourceItem({ status: 'disabled', name: '停用仓库' }))
    }),
  )
  const { user, dialog } = await openEditor()
  const source = dialog.getByRole('button', { name: /只读数据源/ })
  try {
    expect(await dialog.findByText('正在加载当前绑定的数据源…')).toHaveAttribute('role', 'status')
    expect(source).toHaveAttribute('data-value', DS_ID)
    expect(dialog.queryByText('没有匹配的启用数据源')).not.toBeInTheDocument()
  } finally {
    release()
  }
  await waitFor(() => {
    expect(source).toHaveTextContent('停用仓库')
  })
  expect(dialog.queryByText('正在加载当前绑定的数据源…')).not.toBeInTheDocument()
  await user.click(source)
  expect(await screen.findByRole('option', { name: /停用仓库/ })).toHaveAttribute('aria-disabled', 'true')
  await user.click(screen.getByRole('option', { name: '业务库1' }))
  expect(source).toHaveTextContent('业务库1')
  await user.click(source)
  expect(await screen.findByRole('option', { name: '业务库1' })).toBeInTheDocument()
  expect(screen.queryByRole('option', { name: /停用仓库/ })).not.toBeInTheDocument()
})

test('拼音组合期间提交保留当前页，上屏后只查询一次中文关键词', async () => {
  const seen: string[] = []
  server.use(
    http.get(sources, ({ request }) => {
      const params = new URL(request.url).searchParams
      const page = Number(params.get('page'))
      seen.push(`${params.get('keyword') ?? ''}/${String(page)}`)
      return HttpResponse.json({ items: [rows[page - 1]], total: 2, page, page_size: 1 })
    }),
  )
  const { user, dialog, client } = await openEditor()
  await user.click(await dialog.findByRole('button', { name: '下一页数据源' }))
  await dialog.findByText('第 2 / 2 页')
  const search = dialog.getByRole('searchbox', { name: '搜索数据源' })
  fireEvent.compositionStart(search)
  fireEvent.change(search, { target: { value: 'ye' } })
  fireEvent.submit(dialog.getByRole('search', { name: '检索数据源' }))
  await waitFor(() => {
    expect(client.isFetching()).toBe(0)
  })
  expect(seen).toEqual(['/1', '/2'])
  expect(dialog.getByText('第 2 / 2 页')).toBeInTheDocument()
  fireEvent.change(search, { target: { value: '业务' } })
  fireEvent.compositionEnd(search, { data: '业务' })
  await user.click(dialog.getByRole('button', { name: '查询' }))
  await dialog.findByText('第 1 / 2 页')
  expect(seen).toEqual(['/1', '/2', '业务/1'])
})

test('支持按隐私口径与关键词筛选数据集，并展示协作者数与「在画布中分析」直达入口', async () => {
  const deptDataset: DatasetItem = {
    id: '00000000-0000-4000-8000-000000000702',
    name: '部门目录',
    kind: 'departments',
    version: 1,
    columns: { name: 'dimension' },
    group_by: ['name'],
    filterable: ['name'],
    person_related: false,
    can_edit: true,
    management: {
      name: '部门目录',
      definition: { kind: 'departments' },
      grants: [
        {
          grantee_type: 'department',
          grantee_id: '00000000-0000-4000-8000-000000000801',
          access_level: 'read',
          display_name: '研发部',
        },
      ],
    },
  }
  server.use(
    http.get('/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [dataset, deptDataset], can_manage: true }),
    ),
  )
  const user = userEvent.setup()
  const onAnalyzeInCanvas = vi.fn()
  const session = makeSession(['analysis:dataset:read', 'analysis:canvas:manage'])
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  const client = createAppQueryClient()

  render(
    <QueryClientProvider client={client}>
      <DatasetsPage onAnalyzeInCanvas={onAnalyzeInCanvas} />
    </QueryClientProvider>,
  )

  const salesRow = await screen.findByRole('row', { name: /销售/ })
  const deptRowInitial = screen.getByRole('row', { name: /部门目录/ })
  expect(within(salesRow).getByText('涉人保护')).toBeVisible()
  expect(within(deptRowInitial).getByText('非涉人')).toBeVisible()

  // 按隐私口径切换至非涉人
  await user.click(screen.getByRole('tab', { name: '非涉人' }))
  expect(screen.queryByText('销售')).not.toBeInTheDocument()
  const deptRow = screen.getByRole('row', { name: /部门目录/ })
  expect(deptRow).toHaveTextContent('1')
  await user.click(within(deptRow).getByRole('button', { name: '在画布中分析' }))
  expect(onAnalyzeInCanvas).toHaveBeenCalledWith(deptDataset.id)

  // 切回全部并用关键词搜索
  await user.click(screen.getByRole('tab', { name: '全部' }))
  const search = screen.getByRole('textbox', { name: '搜索数据集' })
  await user.type(search, '销售')
  expect(screen.getByText('销售')).toBeVisible()
  expect(screen.queryByText('部门目录')).not.toBeInTheDocument()
})

test('支持带 source_id 预填外部表新建弹窗，以及查看可见引用画布并一键打开', async () => {
  const user = userEvent.setup()
  const onOpenCanvas = vi.fn()
  const onConsumeInitialSource = vi.fn()
  const canvasId = '00000000-0000-4000-8000-000000000991'
  server.use(
    http.get(sources, () =>
      HttpResponse.json({
        items: [rows[0]],
        total: 1,
        page: 1,
        page_size: 100,
      }),
    ),
    http.get('/api/v1/tenant/analysis/canvases', () =>
      HttpResponse.json({
        items: [
          {
            id: canvasId,
            name: '销售月度看板',
            version: 2,
            is_recipe: false,
            updated_at: '2026-12-14T08:00:00Z',
            can_edit: true,
            is_owner: true,
            parameters: [],
            confirmations: {},
            python_provenance: {},
            grants: [],
            definition: {
              schema_version: 2,
              nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }],
              edges: [],
            },
          },
        ],
      }),
    ),
  )

  const session = makeSession([
    'data_source:read',
    'data_source:manage',
    'analysis:canvas:read',
    'analysis:canvas:manage',
  ])
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  const client = createAppQueryClient()

  render(
    <QueryClientProvider client={client}>
      <DatasetsPage
        initialSourceId={rows[0]?.id}
        onConsumeInitialSource={onConsumeInitialSource}
        onOpenCanvas={onOpenCanvas}
      />
    </QueryClientProvider>,
  )

  // 自动弹出预填了外部数据源的新建数据集弹窗
  const createDialog = within(await screen.findByRole('dialog'))
  expect(createDialog.getByText('新建数据集')).toBeVisible()
  expect(createDialog.getByRole('button', { name: /只读数据源/ })).toHaveAttribute('data-value', rows[0]?.id)
  await user.click(createDialog.getByRole('button', { name: '取消' }))
  expect(onConsumeInitialSource).toHaveBeenCalledTimes(1)

  // 点击「引用画布」查看并跳转
  const salesRow = await screen.findByRole('row', { name: /销售/ })
  await user.click(within(salesRow).getByRole('button', { name: '引用画布' }))
  const refDialog = within(await screen.findByRole('dialog'))
  expect(await refDialog.findByText('销售月度看板')).toBeVisible()
  await user.click(refDialog.getByRole('button', { name: '打开画布' }))
  expect(onOpenCanvas).toHaveBeenCalledWith(canvasId)
})
