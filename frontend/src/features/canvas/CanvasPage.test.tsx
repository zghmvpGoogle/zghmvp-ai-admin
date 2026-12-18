import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { useState } from 'react'
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest'
import { ErrorCode, SessionType } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { clearScopedCanvasOwnership, runWorkspaceSwitchGuards } from '@/lib/workspace-switch-guard'
import { CanvasPage, resolveExpectedRunVersions } from './CanvasPage'
import * as excel from './ExcelPreflight'
import * as library from './Library'

const server = setupServer(
  ...handlers,
  http.get('*/api/v1/tenant/analysis/canvases/:canvasId/comments', ({ params }) =>
    HttpResponse.json({
      canvas_id: String(params.canvasId),
      items: [],
      counts_by_node: {},
      unresolved_counts_by_node: {},
      can_comment: true,
    }),
  ),
)
const draftUrl = '*/api/v1/tenant/analysis/draft'
const revision = '00000000-0000-4000-8000-000000000501'
const canvas = responseExamples.getAnalysisCanvas['200']
const unavailable = { draft: null, revision, conflict: false, unavailable: true }
const sampleDataset = {
  id: '00000000-0000-4000-8000-000000000301',
  name: '部门统计表',
  kind: 'external' as const,
  version: 1,
  can_edit: true,
  columns: { department_name: 'dimension', score: 'measure' } as const,
  filterable: ['department_name', 'score'],
  group_by: ['department_name'],
  person_related: false,
}

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(async () => {
  cleanup()
  await act(async () => {
    await new Promise((resolve) => window.setTimeout(resolve, 0))
  })
  vi.restoreAllMocks()
  server.resetHandlers()
  clearScopedCanvasOwnership(sessionManager)
  sessionManager.store.getState().reset()
})

function mount(
  initialCanvasId?: string,
  execute = false,
  {
    datasetRead = true,
    initialDatasetId,
    autoRun = false,
  }: { datasetRead?: boolean; initialDatasetId?: string; autoRun?: boolean } = {},
) {
  const tenant = { tenant_id: '00000000-0000-4000-8000-000000000101', name: '样本', code: 'alpha' }
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions: [
      'analysis:canvas:read',
      'analysis:canvas:manage',
      ...(datasetRead ? ['analysis:dataset:read'] : []),
      ...(execute ? ['analysis:canvas:execute'] : []),
    ],
  }
  state.setSession(session)
  const onCanvasChange = vi.fn()
  const discard = vi.fn()
  const write = vi.fn()
  server.use(
    // 失去单张画布的权限后，403 触发的会话校准仍应保留画布页权限。
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.delete(draftUrl, ({ request }) => {
      discard(Object.fromEntries(new URL(request.url).searchParams))
      return HttpResponse.json(responseExamples.discardAnalysisDraft['200'])
    }),
    http.put(draftUrl, async ({ request }) => {
      write(await request.json())
      return HttpResponse.json({ ...responseExamples.saveAnalysisDraft['200'], revision })
    }),
  )
  function CanvasRoute({ routeId, routeSeq }: { routeId?: string; routeSeq: number }) {
    const [id, setId] = useState(initialCanvasId)
    const [lastSeq, setLastSeq] = useState(0)
    if (routeSeq !== lastSeq) {
      setLastSeq(routeSeq)
      setId(routeId)
    }
    return (
      <CanvasPage
        initialCanvasId={id}
        initialDatasetId={initialDatasetId}
        autoRun={autoRun}
        onCanvasChange={(next) => {
          onCanvasChange(next)
          setId(next)
        }}
      />
    )
  }
  const client = createAppQueryClient()
  let routeSeq = 0
  const { rerender } = render(<CanvasRoute routeSeq={0} />, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  })
  return {
    client,
    discard,
    write,
    onCanvasChange,
    user: userEvent.setup(),
    route: (routeId?: string) => {
      routeSeq += 1
      rerender(<CanvasRoute routeId={routeId} routeSeq={routeSeq} />)
    },
  }
}

async function pendingExcelRun(candidate = false, { datasetRead = true } = {}) {
  const dataset = {
    id: crypto.randomUUID(),
    name: '区域模板',
    kind: 'external',
    version: 1,
    can_edit: true,
    columns: { region: 'dimension' },
    filterable: ['region'],
    group_by: ['region'],
    person_related: false,
  }
  const definition = {
    schema_version: 2,
    nodes: [
      { id: 'file', type: 'excel', config_version: 1, config: { columns: { region: 'dimension' } } },
      {
        id: 'filtered',
        type: 'filter',
        config_version: 1,
        config: { column: 'region', op: 'eq', parameter: 'region' },
      },
    ],
    edges: [{ id: 'edge', source: 'file', source_port: 'output', target: 'filtered', target_port: 'main', ordinal: 0 }],
  }
  const parameters = [{ name: 'region', kind: 'dimension' }]
  const datasetsRequested = vi.fn()
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => {
      datasetsRequested()
      if (!datasetRead) {
        return HttpResponse.json({ code: 'PERMISSION_DENIED', message: '无权读取目录', detail: null }, { status: 403 })
      }
      return HttpResponse.json({ items: [dataset], can_manage: true })
    }),
    http.get('*/api/v1/tenant/analysis/canvases/:id', () =>
      HttpResponse.json({ ...canvas, definition, parameters, is_recipe: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...responseExamples.getAnalysisDraft['200'],
        draft: candidate ? { definition, parameters, dataset_versions: {} } : null,
      }),
    ),
  )
  const prepared = { run_id: crypto.randomUUID(), excel_inputs: { file: '本轮文件' } }
  let resume!: () => void
  const pending = new Promise<typeof prepared>((resolve) => {
    resume = () => {
      resolve(prepared)
    }
  })
  const prepare = vi.fn(() => pending)
  vi.spyOn(excel, 'useExcelPreflight').mockReturnValue({
    prepare,
    configureNode: vi.fn().mockResolvedValue(null),
    bindManualTable: vi.fn(),
    clearNode: vi.fn(),
    clearAll: vi.fn(),
    cachedFiles: {},
    dialog: undefined,
  })
  const { run_id } = prepared
  const ports = definition.nodes.map(({ id }) => ({ node_id: id, port: 'output', evidence: null }))
  const frames = [
    ...ports.map(({ node_id, port }) => ({
      type: 'port',
      run_id,
      node: {
        node_id,
        port,
        columns: { region: 'String' },
        rows: [{ region: '华东' }],
        dimensions: ['region'],
        suppressed: false,
        small_groups: 0,
        min_group_size: 5,
        schema_only: false,
        protected_display: null,
      },
    })),
    {
      type: 'done',
      run_id,
      candidate,
      ports,
      status: {
        run_id,
        state: 'succeeded',
        nodes: ports.map(({ node_id }) => ({ node_id, state: 'succeeded', duration_ms: 1 })),
      },
    },
  ]
  const stream = vi.spyOn(sessionManager, 'apiStreamFetch').mockResolvedValue(
    new Response(frames.map((frame) => JSON.stringify(frame) + '\n').join(''), {
      headers: { 'Content-Type': 'application/x-ndjson' },
    }),
  )
  const { user, route } = mount(candidate ? undefined : canvas.id, true, { datasetRead })
  const run = await screen.findByRole('button', { name: candidate ? '预览节点' : '运行画布' })
  await waitFor(() => {
    expect(run).toBeEnabled()
  })
  await user.click(run)
  const input = await screen.findByRole('textbox', { name: 'region · 维度文本' })
  await user.type(input, '华北')
  await user.clear(input)
  await user.type(input, '华东')
  await user.click(screen.getByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(prepare).toHaveBeenCalledOnce()
  })
  expect(input).not.toBeInTheDocument()
  expect(run).toBeDisabled()
  expect(screen.getByRole('button', { name: '画布与配方' })).toBeDisabled()
  return {
    stream,
    route,
    prepare,
    prepared,
    datasetsRequested,
    finish: async () => {
      await act(async () => {
        resume()
        await pending
      })
      await waitFor(() => {
        expect(run).toBeEnabled()
      })
    },
  }
}

it.each([false, true])('Excel 预检期间参数弹窗已关闭，重新渲染保留本次提交的值（候选 %s）', async (candidate) => {
  const { stream, route, prepared, finish } = await pendingExcelRun(candidate)
  route(candidate ? undefined : canvas.id)
  await finish()
  expect(await within(screen.getByRole('region', { name: '节点结果' })).findByText('华东')).toBeVisible()
  expect(stream).toHaveBeenCalledOnce()
  const [path, request] = stream.mock.calls[0] ?? []
  expect(path).toBe(
    candidate ? '/api/v1/tenant/analysis/draft/preview' : `/api/v1/tenant/analysis/canvases/${canvas.id}/execute`,
  )
  if (typeof request?.body !== 'string') throw new Error('缺少运行请求体')
  expect(JSON.parse(request.body)).toMatchObject({
    ...prepared,
    ...(candidate
      ? { node_id: 'filtered', port: 'output', values: { region: '华东' } }
      : { parameters: { region: '华东' } }),
  })
})

it('Excel 预检期间同一参数收到新值，即使第二次预检被拒绝也不执行旧值', async () => {
  // 正常界面已卸载参数弹窗，直接重放其提交回调，模拟迟到的第二次提交。
  const dialog = vi.spyOn(library, 'RunDialog')
  const { prepare, stream, finish } = await pendingExcelRun()
  const submitted = dialog.mock.calls.at(-1)?.[0]
  if (!submitted) throw new Error('未打开参数弹窗')
  prepare.mockRejectedValueOnce(new Error('请先完成或取消当前文件选择'))
  act(() => {
    submitted.submit({ region: '华南' })
  })
  expect(await screen.findByText('请先完成或取消当前文件选择')).toBeVisible()
  await finish()
  expect(stream).not.toHaveBeenCalled()
})

it.each([false, true])('Excel 预检期间路由切走再返回也不提交旧参数和文件（候选 %s）', async (candidate) => {
  const { stream, route, finish } = await pendingExcelRun(candidate)
  route(crypto.randomUUID())
  route(candidate ? undefined : canvas.id)
  await finish()
  expect(stream).not.toHaveBeenCalled()
  expect(screen.getByText('画布或参数已更改，请重新发起运行。')).toBeVisible()
})

it.each([false, true])('无数据集目录读取权限时纯 Excel 画布仍可执行并展示结果（候选 %s）', async (candidate) => {
  const { stream, prepared, datasetsRequested, finish } = await pendingExcelRun(candidate, { datasetRead: false })
  await finish()
  expect(await within(screen.getByRole('region', { name: '节点结果' })).findByText('华东')).toBeVisible()
  expect(datasetsRequested).not.toHaveBeenCalled()
  expect(stream).toHaveBeenCalledOnce()
  const [path, request] = stream.mock.calls[0] ?? []
  expect(path).toBe(
    candidate ? '/api/v1/tenant/analysis/draft/preview' : `/api/v1/tenant/analysis/canvases/${canvas.id}/execute`,
  )
  if (typeof request?.body !== 'string') throw new Error('缺少运行请求体')
  expect(JSON.parse(request.body)).toMatchObject({
    ...prepared,
    ...(candidate
      ? { node_id: 'filtered', port: 'output', values: { region: '华东' }, dataset_versions: {} }
      : { parameters: { region: '华东' } }),
  })
  if (candidate) {
    expect(screen.getByRole('button', { name: '预览当前节点' })).toBeEnabled()
  }
})

const mixedDatabaseDefinition = {
  schema_version: 2,
  nodes: [
    { id: 'file', type: 'excel', config_version: 1, config: { columns: { region: 'dimension' } } },
    { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } },
    {
      id: 'filtered',
      type: 'filter',
      config_version: 1,
      config: { column: 'department_name', op: 'eq', value: '研发部' },
    },
  ],
  edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'filtered', target_port: 'main', ordinal: 0 }],
}

it.each([false, true])('无数据集目录读取权限且包含真实数据库依赖时仍阻断运行与预览（候选 %s）', async (candidate) => {
  const datasetsRequested = vi.fn()
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => {
      datasetsRequested()
      return HttpResponse.json({ code: 'PERMISSION_DENIED', message: '无权读取目录', detail: null }, { status: 403 })
    }),
    http.get('*/api/v1/tenant/analysis/canvases/:id', () =>
      HttpResponse.json({ ...canvas, definition: mixedDatabaseDefinition, parameters: [], can_edit: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...responseExamples.getAnalysisDraft['200'],
        draft: candidate
          ? {
              definition: mixedDatabaseDefinition,
              parameters: [],
              dataset_versions: { [sampleDataset.id]: sampleDataset.version },
            }
          : null,
      }),
    ),
  )
  const stream = vi.spyOn(sessionManager, 'apiStreamFetch')

  mount(candidate ? undefined : canvas.id, true, { datasetRead: false })
  if (candidate) {
    expect(await screen.findByText('已恢复个人草稿')).toBeVisible()
  } else {
    expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  }
  const previewButton = await screen.findByRole('button', { name: '预览节点' })
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '画布与配方' })).toBeEnabled()
  })
  expect(previewButton).toBeDisabled()
  expect(screen.getByRole('button', { name: '运行画布' })).toBeDisabled()
  expect(screen.queryByRole('button', { name: '预览当前节点' })).toBeNull()
  expect(datasetsRequested).not.toHaveBeenCalled()
  expect(stream).not.toHaveBeenCalled()
})

it('已获目录缓存后撤销数据集读权时，混合画布不得复用旧缓存并立即阻断运行与预览', async () => {
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get('*/api/v1/tenant/analysis/canvases/:id', () =>
      HttpResponse.json({ ...canvas, definition: mixedDatabaseDefinition, parameters: [], can_edit: true }),
    ),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )

  mount(canvas.id, true)
  const runButton = await screen.findByRole('button', { name: '运行画布' })
  const previewButton = await screen.findByRole('button', { name: '预览节点' })
  await waitFor(() => {
    expect(runButton).toBeEnabled()
    expect(previewButton).toBeEnabled()
  })

  const current = sessionManager.store.getState().session
  if (!current) throw new Error('缺少当前会话')
  act(() => {
    sessionManager.store.getState().setSession({
      ...current,
      permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:canvas:execute'],
    })
  })

  await waitFor(() => {
    expect(runButton).toBeDisabled()
    expect(previewButton).toBeDisabled()
  })
})

it('携带 initialDatasetId 进入已有未保存新建草稿的画布时，明确提示保留草稿并允许一键追加', async () => {
  const existing = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000601',
    name: '已有草稿表',
  }
  const incoming = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000602',
    name: '新选市场表',
  }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [existing, incoming], can_manage: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...unavailable,
        unavailable: false,
        draft: {
          definition: {
            schema_version: 2,
            nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: existing.id } }],
            edges: [],
          },
          dataset_versions: { [existing.id]: 1 },
          parameters: [],
        },
      }),
    ),
  )

  const { user } = mount(undefined, true, { initialDatasetId: incoming.id })
  expect(await screen.findByText(/已保留未保存的新建画布草稿，未自动替换为所选数据集「新选市场表」/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: '添加到当前画布' }))
  await waitFor(() => {
    expect(screen.queryByText(/未自动替换为所选数据集/)).toBeNull()
  })
  expect(screen.getAllByText('新选市场表').length).toBeGreaterThan(0)
})

it('主页 autoRun 打开存在未保存个人草稿的画布时，暂停自动运行并明确提示原因', async () => {
  const stream = vi.spyOn(sessionManager, 'apiStreamFetch')
  const draftDefinition = {
    schema_version: 2,
    nodes: [
      { id: 'excel', type: 'excel', config_version: 1, config: { columns: { brand: 'dimension', price: 'measure' } } },
    ],
    edges: [],
  }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get('*/api/v1/tenant/analysis/canvases/:id', () =>
      HttpResponse.json({ ...canvas, definition: mixedDatabaseDefinition, parameters: [], can_edit: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...unavailable,
        unavailable: false,
        conflict: false,
        draft: {
          version: canvas.version,
          definition: draftDefinition,
          dataset_versions: {},
          parameters: [],
        },
      }),
    ),
  )

  mount(canvas.id, true, { autoRun: true })
  expect(await screen.findByText(/检测到未保存的个人草稿，已暂停主页触发的自动运行/)).toBeVisible()
  expect(stream).not.toHaveBeenCalled()
})

it('主页 autoRun 打开存在版本冲突草稿的画布时，展示冲突横幅并禁止自动运行', async () => {
  const stream = vi.spyOn(sessionManager, 'apiStreamFetch')
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get('*/api/v1/tenant/analysis/canvases/:id', () =>
      HttpResponse.json({ ...canvas, version: 2, definition: mixedDatabaseDefinition, parameters: [], can_edit: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...unavailable,
        unavailable: false,
        conflict: true,
        draft: {
          version: 1,
          definition: mixedDatabaseDefinition,
          dataset_versions: { [sampleDataset.id]: sampleDataset.version },
          parameters: [],
        },
      }),
    ),
  )

  mount(canvas.id, true, { autoRun: true })
  expect(await screen.findByText(/正式画布或数据集已更新。已保留原草稿，不能覆盖新版本。/)).toBeVisible()
  expect(stream).not.toHaveBeenCalled()
})

it('选中涉人入口仍可拖入筛选，草稿保留落点和空配置，双击仅可补连非涉人入口', async () => {
  const id = '00000000-0000-4000-8000-000000000502'
  const dataset = {
    id,
    name: '销售明细',
    kind: 'external',
    person_related: false,
    filterable: [],
    can_edit: true,
    columns: { region: 'dimension', revenue: 'measure' },
    group_by: ['region'],
    version: 1,
  }
  const root = { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: id } }
  const person = { ...dataset, id: '00000000-0000-4000-8000-000000000503', name: '员工明细', person_related: true }
  const employee = { ...root, id: 'employee', config: { dataset_id: person.id } }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [dataset, person], can_manage: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...unavailable,
        unavailable: false,
        draft: {
          definition: { schema_version: 2, nodes: [root, employee], edges: [] },
          dataset_versions: { [id]: 1, [person.id]: 1 },
          parameters: [],
        },
      }),
    ),
  )
  const { user, write } = mount()
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  await graph.findByText('销售明细')
  const library = within(screen.getByRole('complementary', { name: '节点库' }))
  const data = new Map<string, string>()
  const dataTransfer = {
    setData: data.set.bind(data),
    getData: data.get.bind(data),
    types: ['application/x-canvas-node'],
  }
  expect(library.getByRole('button', { name: '员工明细' })).toHaveAttribute('aria-pressed', 'true')
  const filter = library.getByRole('button', { name: '筛选' })
  expect(filter).toBeEnabled()
  expect(filter.closest('[draggable]')).toHaveAttribute('draggable', 'true')
  fireEvent.dragStart(filter, { dataTransfer })
  expect(data.get('application/x-canvas-node')).toBe('filter')
  const flow = document.querySelector('.react-flow')
  if (!flow) throw new Error('画布未初始化')
  // React Flow 挂载后异步初始化视口，等待画布接受拖入再投放。
  await waitFor(() => {
    expect(fireEvent.dragOver(flow, { dataTransfer })).toBe(false)
  })
  const transform = flow.querySelector<HTMLElement>('.react-flow__viewport')?.style.transform
  const [x, y, zoom] = transform?.match(/-?[\d.]+/g)?.map(Number) ?? []
  if (x === undefined || y === undefined || !zoom) throw new Error('未找到画布视口变换')
  const drop = new MouseEvent('drop', { bubbles: true, clientX: x + 321 * zoom, clientY: y + 123 * zoom })
  Object.defineProperty(drop, 'dataTransfer', { value: dataTransfer })
  fireEvent(flow, drop)
  const status = await graph.findByText(/待连线/)
  expect(screen.queryByRole('dialog')).toBeNull()
  fireEvent.click(status)
  expect(screen.queryByRole('dialog')).toBeNull()
  fireEvent.doubleClick(status)
  const dialog = within(await screen.findByRole('dialog'))
  expect(dialog.getByText(/请先连接「输入」端口/)).toBeVisible()
  expect(dialog.getByRole('button', { name: '应用' })).toBeDisabled()
  await screen.findByText('个人草稿已保存')
  expect(write.mock.calls[0]?.[0]).toMatchObject({
    definition: {
      nodes: [root, employee, { id: 'step_3', type: 'filter', config_version: 1, config: {} }],
      edges: [],
      positions: { step_3: { x: 321, y: 123 } },
    },
  })
  await user.click(dialog.getByRole('button', { name: /上游节点/ }))
  const sales = await screen.findByRole('option', { name: /销售明细/ })
  expect(screen.queryByRole('option', { name: /员工明细/ })).toBeNull()
  await user.click(sales)
  expect(dialog.getByRole('button', { name: /筛选列/ })).toHaveTextContent('region')
  await user.click(dialog.getByRole('button', { name: '应用' }))
  await waitFor(() => {
    expect(screen.queryByRole('dialog')).toBeNull()
  })
  fireEvent.doubleClick(graph.getByText('region · condition'))
  const reopened = within(await screen.findByRole('dialog'))
  expect(reopened.getByRole('button', { name: /上游节点/ })).toHaveTextContent('销售明细')
  expect(reopened.getByText(/上游字段/)).toHaveTextContent('region、revenue')
  await waitFor(() => {
    expect(write).toHaveBeenCalledTimes(2)
  })
  expect(write.mock.calls[1]?.[0]).toMatchObject({
    definition: {
      edges: [{ source: 'root', target: 'step_3', target_port: 'main' }],
      nodes: [root, employee, { config: { column: 'region' } }],
    },
  })
})

it('刷新已保存画布只读取对应个人草稿，保留未完成修改和正式版本', async () => {
  const requested: (string | null)[] = []
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', () => HttpResponse.json({ ...canvas, can_edit: true })),
    http.get(draftUrl, ({ request }) => {
      requested.push(new URL(request.url).searchParams.get('canvas_id'))
      return HttpResponse.json({
        draft: {
          canvas_id: canvas.id,
          version: canvas.version,
          dataset_versions: {},
          definition: { schema_version: 2, nodes: [], edges: [], positions: {} },
        },
        revision,
        conflict: false,
        unavailable: false,
      })
    }),
  )
  const { user, discard, write } = mount(canvas.id)
  expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  expect(requested).toEqual([canvas.id])
  expect(await screen.findByText('从一个数据集开始分析')).toBeVisible()
  await user.click(screen.getByRole('button', { name: /画布状态/ }))
  await user.click(await screen.findByRole('button', { name: '丢弃个人草稿' }))
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(discard).toHaveBeenCalledWith({ revision, canvas_id: canvas.id })
  })
  expect(write).not.toHaveBeenCalled()
})

it.each([403, 404])('画布链接返回 %i 时清除编号，按新画布读取个人草稿', async (status) => {
  const requested: (string | null)[] = []
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', ({ params }) => {
      requested.push(String(params.id))
      const code = status === 403 ? 'PERMISSION_DENIED' : 'NOT_FOUND'
      return HttpResponse.json({ code, message: '画布不可用', detail: null }, { status })
    }),
    http.get(draftUrl, ({ request }) => {
      requested.push(new URL(request.url).searchParams.get('canvas_id'))
      return HttpResponse.json(responseExamples.getAnalysisDraft['200'])
    }),
  )
  const { onCanvasChange, discard, write } = mount(canvas.id)
  await waitFor(() => {
    expect(screen.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
  })
  expect(onCanvasChange).toHaveBeenCalledExactlyOnceWith(undefined)
  expect(requested).toEqual([canvas.id, null])
  expect(screen.getByText('从一个数据集开始分析')).toBeVisible()
  expect(screen.queryByRole('button', { name: '重新打开' })).toBeNull()
  expect(discard).not.toHaveBeenCalled()
  expect(write).not.toHaveBeenCalled()
})

it('暂时无法连接时保留编号，重新打开仍可恢复对应画布', async () => {
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', () => HttpResponse.error(), { once: true }),
    http.get(`*/api/v1/tenant/analysis/canvases/${canvas.id}`, () => HttpResponse.json(canvas)),
  )
  const { onCanvasChange, user } = mount(canvas.id)
  await user.click(await screen.findByRole('button', { name: '重新打开' }))
  expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  expect(onCanvasChange).not.toHaveBeenCalled()
})

it('新建草稿的数据集已删除，确认丢弃后可重新选择数据集', async () => {
  server.use(http.get(draftUrl, () => HttpResponse.json(unavailable)))
  const { user, discard, write } = mount()
  const restart = await screen.findByRole('button', { name: '丢弃草稿并重新开始' })
  expect(screen.getByText(/丢弃草稿后可重新创建画布/)).toBeVisible()
  expect(screen.getByRole('button', { name: /读取数据集/ })).toBeDisabled()
  await user.click(restart)
  expect(discard).not.toHaveBeenCalled()
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(screen.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
  })
  expect(discard).toHaveBeenCalledWith({ revision })
  expect(write).not.toHaveBeenCalled()
})

it.each([true, false])('草稿无法恢复时可按修订号丢弃，正式画布编辑权保持为 %s', async (canEdit) => {
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', () => HttpResponse.json({ ...canvas, can_edit: canEdit })),
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [canvas] })),
    http.get(draftUrl, ({ request }) =>
      HttpResponse.json(
        new URL(request.url).searchParams.has('canvas_id') ? unavailable : responseExamples.getAnalysisDraft['200'],
      ),
    ),
  )
  const { user, discard, write, onCanvasChange } = mount()
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '画布与配方' })).toBeEnabled()
  })
  await user.click(screen.getByRole('button', { name: '画布与配方' }))
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '打开' })).toBeEnabled()
  })
  fireEvent.click(screen.getByRole('button', { name: '打开' }))
  expect(await screen.findByText(/当前显示正式版本/)).toBeVisible()
  expect(onCanvasChange).toHaveBeenCalledWith(canvas.id)
  expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  expect(screen.queryByRole('button', { name: '保存画布' })).toBeNull()
  await user.click(screen.getByRole('button', { name: '丢弃个人草稿' }))
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(screen.queryByText(/当前显示正式版本/)).toBeNull()
    expect(screen.queryByRole('dialog')).toBeNull()
  })
  if (canEdit) expect(screen.getByRole('button', { name: '保存画布' })).toBeEnabled()
  else expect(screen.queryByRole('button', { name: '保存画布' })).toBeNull()
  expect(discard).toHaveBeenCalledWith({ revision, canvas_id: canvas.id })
  expect(write).not.toHaveBeenCalled()
})

it('未知节点损坏草稿保留页面工具栏，提供丢弃损坏草稿与打开其他画布自救入口', async () => {
  server.use(
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          dataset_versions: {},
          definition: {
            schema_version: 2,
            nodes: [{ id: 'bad', type: 'unknown_legacy_node', config_version: 1, config: {} }],
            edges: [],
          },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  const { user, discard } = mount()
  expect(await screen.findByText(/当前目录不支持的节点类型/)).toBeVisible()
  // 工具栏必须保持挂载，不得整页提前 return 卸载自救入口。
  expect(screen.getByRole('button', { name: '新建' })).toBeVisible()
  expect(screen.getByRole('button', { name: '画布与配方' })).toBeVisible()
  const discardBtn = screen.getAllByRole('button', { name: '丢弃损坏草稿' })[0]
  if (!discardBtn) throw new Error('缺少丢弃损坏草稿按钮')
  await user.click(discardBtn)
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(discard).toHaveBeenCalledWith({ revision })
  })
  expect(await screen.findByText('从一个数据集开始分析')).toBeVisible()
})

it('409 草稿冲突不显示必败的重试同步，draftError 允许确认放弃未同步修改并新建', async () => {
  const dataset = sampleDataset
  const { user } = mount()
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.put(draftUrl, () =>
      HttpResponse.json({ code: 'OBJECT_VERSION_CONFLICT', message: '版本冲突', detail: null }, { status: 409 }),
    ),
  )
  await waitFor(() => {
    expect(screen.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
  })
  await user.click(screen.getByRole('button', { name: /读取数据集/ }))
  await user.click(await screen.findByRole('option', { name: dataset.name }))
  expect(await screen.findByText(/画布、数据集或个人草稿已有更新/)).toBeVisible()
  // 409 冲突不得提供必败的「重试同步」按钮
  expect(screen.queryByRole('button', { name: '重试同步' })).toBeNull()
  expect(screen.getByRole('button', { name: '重新打开' })).toBeVisible()
  // 点击新建并确认放弃未同步修改，能够脱离 draftError 状态
  await user.click(screen.getByRole('button', { name: '新建' }))
  expect(await screen.findByText(/放弃未同步修改并新建/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: '放弃修改并继续' }))
  expect(await screen.findByText('从一个数据集开始分析')).toBeVisible()
})

it('外部 canvas_id 变化与当前画布同步，清空参数返回空白画布', async () => {
  const secondId = '00000000-0000-4000-8000-000000000602'
  server.use(
    http.get(`*/api/v1/tenant/analysis/canvases/${canvas.id}`, () =>
      HttpResponse.json({ ...canvas, name: '一号画布', can_edit: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${secondId}`, () =>
      HttpResponse.json({ ...canvas, id: secondId, name: '二号画布', can_edit: true }),
    ),
  )
  const { route } = mount(canvas.id)
  expect(await screen.findByRole('heading', { name: '一号画布' })).toBeVisible()
  route(secondId)
  expect(await screen.findByRole('heading', { name: '二号画布' })).toBeVisible()
  route(undefined)
  expect(await screen.findByText('从一个数据集开始分析')).toBeVisible()
})

it('画布库直接运行时保留已有草稿 revision 并提示恢复，保存与运行独立并展示禁用原因', async () => {
  const dataset = sampleDataset
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: dataset.id } }],
    edges: [],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true }
  const editedDefinition = {
    ...validDefinition,
    positions: { root: { x: 100, y: 80 } },
  }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [savedItem] })),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, ({ request }) => {
      const hasCanvas = new URL(request.url).searchParams.get('canvas_id') === savedItem.id
      return HttpResponse.json(
        hasCanvas
          ? {
              draft: {
                canvas_id: savedItem.id,
                version: savedItem.version,
                definition: editedDefinition,
                parameters: [],
                dataset_versions: { [dataset.id]: dataset.version },
              },
              revision,
              conflict: false,
              unavailable: false,
            }
          : responseExamples.getAnalysisDraft['200'],
      )
    }),
  )
  const stream = vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
    const rawBody = typeof init?.body === 'string' ? init.body : '{}'
    const body = JSON.parse(rawBody) as { run_id: string }
    const run_id = body.run_id
    const frames = [
      {
        type: 'port',
        run_id,
        node: {
          node_id: 'root',
          port: 'output',
          columns: { department_name: 'String' },
          rows: [{ department_name: '研发部' }],
          dimensions: ['department_name'],
          suppressed: false,
          small_groups: 0,
          min_group_size: 5,
          schema_only: false,
          protected_display: null,
        },
      },
      {
        type: 'done',
        run_id,
        candidate: false,
        ports: [{ node_id: 'root', port: 'output', evidence: null }],
        status: { run_id, state: 'succeeded', nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 5 }] },
      },
    ]
    return Promise.resolve(
      new Response(frames.map((f) => JSON.stringify(f) + '\n').join(''), {
        headers: { 'Content-Type': 'application/x-ndjson' },
      }),
    )
  })

  const { user } = mount(undefined, true)
  // 空白画布时，保存与运行独立且各自通过 aria-describedby 关联禁用原因
  const saveBtn = await screen.findByRole('button', { name: '保存画布' })
  const runBtn = screen.getByRole('button', { name: '运行画布' })
  expect(saveBtn).toBeDisabled()
  expect(runBtn).toBeDisabled()
  const saveDescId = saveBtn.getAttribute('aria-describedby') ?? ''
  const runDescId = runBtn.getAttribute('aria-describedby') ?? ''
  expect(saveDescId).toBeTruthy()
  expect(runDescId).toBeTruthy()
  expect(document.getElementById(saveDescId)).toHaveTextContent('请先添加数据来源')
  expect(document.getElementById(runDescId)).toHaveTextContent('请先保存画布后再运行正式版')

  // 从画布库直接点击「运行」
  await user.click(screen.getByRole('button', { name: '画布与配方' }))
  await user.click(await screen.findByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(stream).toHaveBeenCalledTimes(1)
  })
  expect(await screen.findByText(/检测到您有一份未恢复的个人草稿/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: '恢复个人草稿' }))
  expect(await screen.findByText('已恢复个人草稿')).toBeVisible()
})

it('删除分支弹窗列出受影响下游节点，支持仅删当前节点并保留下游为待连线', async () => {
  const dataset = sampleDataset
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          dataset_versions: { [dataset.id]: dataset.version },
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } },
              { id: 'mid', type: 'output', config_version: 1, config: {} },
              { id: 'leaf', type: 'output', config_version: 1, config: {} },
            ],
            edges: [
              { id: 'e1', source: 'root', source_port: 'output', target: 'mid', target_port: 'main', ordinal: 0 },
              { id: 'e2', source: 'mid', source_port: 'output', target: 'leaf', target_port: 'main', ordinal: 0 },
            ],
          },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  const { user } = mount()
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  await graph.findByText('输出 1')
  // 选中中间节点 mid（输出 1），直接按 Delete 触发删除分支确认弹窗
  const midBtn = graph.getByRole('button', { name: '输出 1' })
  fireEvent.click(midBtn)
  fireEvent.keyDown(midBtn, { key: 'Delete' })
  const dialog = within(await screen.findByRole('dialog'))
  expect(dialog.getByText(/将一并删除的下游节点/)).toBeVisible()
  expect(dialog.getByText('输出 2')).toBeVisible()
  await user.click(dialog.getByRole('button', { name: '仅删此节点' }))
  await waitFor(() => {
    expect(screen.queryByRole('dialog')).toBeNull()
  })
  // 下游节点保留并提示待连线
  expect(await graph.findByText(/待连线/)).toBeVisible()
})

it('租户切换前置守卫落盘 600ms 防抖草稿，且切换后拒绝携带旧租户 canvas_id 向新租户请求', async () => {
  const dataset = sampleDataset
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
  )
  const { user, write } = mount()
  await waitFor(() => {
    expect(screen.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
  })
  await user.click(screen.getByRole('button', { name: /读取数据集/ }))
  await user.click(await screen.findByRole('option', { name: dataset.name }))
  // 防抖尚未到期前触发工作区切换前置守卫，必须立即落盘草稿。
  expect(write).not.toHaveBeenCalled()
  const guardResult = await runWorkspaceSwitchGuards()
  expect(guardResult).toEqual({ ok: true })
  expect(write).toHaveBeenCalledTimes(1)
})

it('租户切换期间不闪现节点目录错误，且不携带旧租户 canvas_id 向新租户发请求', async () => {
  const crossTenantRequests: string[] = []
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', ({ params }) => {
      crossTenantRequests.push(String(params.id))
      return HttpResponse.json(canvas)
    }),
  )
  // 1. 先在租户 A 打开 canvas.id
  mount(canvas.id)
  expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  expect(crossTenantRequests).toEqual([canvas.id])
  cleanup()
  crossTenantRequests.length = 0

  // 2. 过渡期 session=null 时只显示加载态，不闪现「节点目录不可用」
  sessionManager.store.getState().setSession(null)
  const client = createAppQueryClient()
  const onCanvasChange = vi.fn()
  const { rerender } = render(
    <QueryClientProvider client={client}>
      <CanvasPage initialCanvasId={canvas.id} onCanvasChange={onCanvasChange} />
    </QueryClientProvider>,
  )
  expect(screen.getByText('正在加载节点库…')).toBeVisible()
  expect(screen.queryByText(/节点目录不可用/)).toBeNull()

  // 3. 切到租户 B，但 URL 仍残留旧租户的 canvas.id：必须立刻清空且不向新租户发请求
  const tenantB = { tenant_id: '00000000-0000-4000-8000-000000000202', name: '乙租户', code: 'beta' }
  sessionManager.store.getState().setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: tenantB,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read'],
  })
  rerender(
    <QueryClientProvider client={client}>
      <CanvasPage initialCanvasId={canvas.id} onCanvasChange={onCanvasChange} />
    </QueryClientProvider>,
  )
  await waitFor(() => {
    expect(onCanvasChange).toHaveBeenCalledWith(undefined)
  })
  expect(crossTenantRequests).toEqual([])
})

it('取消运行期间进入正在取消过渡态并阻止立即重跑，服务端取消与流收尾后才恢复', async () => {
  const dataset = sampleDataset
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: dataset.id } }],
    edges: [],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true }
  let releaseCancel!: () => void
  const cancelGate = new Promise<void>((resolve) => {
    releaseCancel = resolve
  })
  let releaseStream!: () => void
  const streamGate = new Promise<void>((resolve) => {
    releaseStream = resolve
  })
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.post('*/api/v1/tenant/analysis/runs/:runId/cancel', async () => {
      await cancelGate
      return HttpResponse.json({ cancelled: true })
    }),
  )
  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        init?.signal?.addEventListener('abort', () => {
          void streamGate.then(() => {
            controller.error(new DOMException('Aborted', 'AbortError'))
          })
        })
      },
    })
    return Promise.resolve(new Response(stream, { headers: { 'Content-Type': 'application/x-ndjson' } }))
  })

  const { user } = mount(savedItem.id, true)
  const runBtn = await screen.findByRole('button', { name: '运行画布' })
  await waitFor(() => {
    expect(runBtn).toBeEnabled()
  })
  await user.click(runBtn)
  const cancelBtn = await screen.findByRole('button', { name: '取消运行' })
  await user.click(cancelBtn)

  const cancellingBtn = await screen.findByRole('button', { name: /正在取消/ })
  expect(cancellingBtn).toBeDisabled()
  expect(screen.queryByRole('button', { name: '运行画布' })).toBeNull()

  releaseCancel()
  releaseStream()
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '运行画布' })).toBeEnabled()
  })
})

it('本次操作 ApiError 优先展示当前错误码，不被旧 issues 遮蔽', async () => {
  const dataset = sampleDataset
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [
      { id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: dataset.id } },
      {
        id: 'step_1',
        type: 'filter' as const,
        config_version: 1,
        config: { column: 'department_name', op: 'eq', value: 'A' },
      },
    ],
    edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'step_1', target_port: 'main', ordinal: 0 }],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.post(`*/api/v1/tenant/analysis/canvases/${savedItem.id}/schema`, () =>
      HttpResponse.json({
        nodes: [],
        issues: [{ node_id: 'step_1', code: 'old_warning', message: '历史校验提示不应遮蔽本次错误' }],
        sql_pending: [],
      }),
    ),
    http.post('*/api/v1/tenant/analysis/canvases', () =>
      HttpResponse.json(
        { code: ErrorCode.ANALYSIS_USER_BUSY, message: '已有运行中的分析任务', detail: null },
        { status: 409 },
      ),
    ),
  )

  const { user } = mount(savedItem.id, true)
  const saveBtn = await screen.findByRole('button', { name: '保存画布' })
  await waitFor(() => {
    expect(saveBtn).toBeEnabled()
  })
  await user.click(saveBtn)
  const dialog = within(await screen.findByRole('dialog'))
  await user.click(dialog.getByRole('button', { name: '保存' }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('当前并发运行名额已满，请等待其他运行结束后再试。')
  expect(dialog.queryByText(/历史校验提示不应遮蔽本次错误/)).toBeNull()
})

it('database_input 纳入来源侧栏、保存与运行阻断，只读 Python 保留复制并禁用其余编辑控件', async () => {
  const dataset = sampleDataset
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          dataset_versions: { [dataset.id]: dataset.version },
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } },
              { id: 'db_1', type: 'database_input', config_version: 1, config: {} },
              {
                id: 'py_1',
                type: 'python',
                config_version: 1,
                config: { code: 'def run(df, params):\n    return df', code_source: 'manual' },
              },
            ],
            edges: [
              { id: 'e1', source: 'root', source_port: 'output', target: 'py_1', target_port: 'main', ordinal: 0 },
            ],
          },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  const { user } = mount(undefined, true)
  // 侧栏显示数据库外表，保存按钮禁用并说明需先双击选表
  expect(await screen.findByText('数据库外表 · 待选表')).toBeVisible()
  const saveBtn = screen.getByRole('button', { name: '保存画布' })
  expect(saveBtn).toBeDisabled()
  const saveReason = document.getElementById(saveBtn.getAttribute('aria-describedby') ?? '')
  expect(saveReason).toHaveTextContent('请先双击数据库外表完成选表')

  // 无 analysis:python:author 权限时，Python 节点以只读打开：允许复制，禁用应用按钮
  const graph = within(screen.getByRole('region', { name: '分析计划' }))
  fireEvent.click(graph.getByRole('button', { name: 'Python 1' }))
  await user.click(await screen.findByRole('button', { name: '配置节点' }))
  const dialog = within(await screen.findByRole('dialog'))
  expect(dialog.getByRole('button', { name: '复制代码' })).toBeEnabled()
  expect(dialog.queryByRole('button', { name: '应用' })).toBeNull()
})

it('无独占下游节点按 Delete 直接删除且可 Ctrl+Z 撤销，输入框聚焦时屏蔽画布快捷键', async () => {
  const dataset = sampleDataset
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          dataset_versions: { [dataset.id]: dataset.version },
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } },
              { id: 'leaf', type: 'output', config_version: 1, config: {} },
            ],
            edges: [
              { id: 'e1', source: 'root', source_port: 'output', target: 'leaf', target_port: 'main', ordinal: 0 },
            ],
          },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  mount()
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  const leafBtn = await graph.findByRole('button', { name: '输出 1' })
  fireEvent.click(leafBtn)

  // 聚焦在搜索输入框时按 Delete 不应删除节点
  const searchInput = screen.getByRole('textbox', { name: '搜索节点' })
  searchInput.focus()
  fireEvent.keyDown(searchInput, { key: 'Delete' })
  expect(graph.getByRole('button', { name: '输出 1' })).toBeVisible()

  // 聚焦回节点后按 Delete 直接删除无下游叶子节点（不弹确认框）
  fireEvent.keyDown(leafBtn, { key: 'Delete' })
  await waitFor(() => {
    expect(graph.queryByRole('button', { name: '输出 1' })).toBeNull()
  })
  expect(screen.queryByRole('dialog')).toBeNull()

  // 按 Ctrl+Z 立即撤销恢复节点
  fireEvent.keyDown(window, { key: 'z', ctrlKey: true })
  expect(await graph.findByRole('button', { name: '输出 1' })).toBeVisible()
})

it('节点右键菜单支持配置与删除，点击空白或按 Escape 取消选中时保持画布可见', async () => {
  const dataset = sampleDataset
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          dataset_versions: { [dataset.id]: dataset.version },
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } },
              { id: 'leaf', type: 'output', config_version: 1, config: {} },
            ],
            edges: [
              { id: 'e1', source: 'root', source_port: 'output', target: 'leaf', target_port: 'main', ordinal: 0 },
            ],
          },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
  )
  const { user } = mount()
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  const leafBtn = await graph.findByRole('button', { name: '输出 1' })
  fireEvent.click(leafBtn)

  // 按 Escape 取消选中，画布节点仍在，不回退到空白引导页
  fireEvent.keyDown(leafBtn, { key: 'Escape' })
  expect(screen.queryByText('从一个数据集开始分析')).toBeNull()
  expect(graph.getByRole('button', { name: '输出 1' })).toBeVisible()

  // 右键点击节点呼出菜单并删除
  fireEvent.contextMenu(leafBtn)
  const menu = await screen.findByRole('menu', { name: '画布右键菜单' })
  await user.click(within(menu).getByRole('menuitem', { name: /删除节点/ }))
  await waitFor(() => {
    expect(graph.queryByRole('button', { name: '输出 1' })).toBeNull()
  })
})

it('支持从数据集页带 initialDatasetId 预置空白新建画布，并支持返回画布列表前刷盘草稿', async () => {
  const dataset = sampleDataset
  const onBackToHub = vi.fn()
  const savedDrafts: unknown[] = []
  const tenantObj = { tenant_id: '00000000-0000-4000-8000-000000000101', name: '样本', code: 'alpha' }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [dataset], can_manage: true })),
    http.get(draftUrl, () => HttpResponse.json({ draft: null, revision: null, conflict: false, unavailable: false })),
    http.put(draftUrl, async ({ request }) => {
      savedDrafts.push(await request.json())
      return HttpResponse.json({ ...responseExamples.saveAnalysisDraft['200'], revision })
    }),
  )
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenantObj.tenant_id,
  })
  state.setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: tenantObj,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read'],
  })
  state.setInitialized(true)
  const client = createAppQueryClient()
  const user = userEvent.setup()

  render(
    <QueryClientProvider client={client}>
      <CanvasPage initialDatasetId={dataset.id} onBackToHub={onBackToHub} onCanvasChange={vi.fn()} />
    </QueryClientProvider>,
  )

  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  expect(await graph.findByRole('button', { name: '读取数据集 1' })).toBeVisible()

  // 点击返回画布列表：先立即刷盘待写草稿，再触发返回回调
  await user.click(screen.getByRole('button', { name: '返回画布列表' }))
  await waitFor(() => {
    expect(savedDrafts.length).toBeGreaterThanOrEqual(1)
    expect(onBackToHub).toHaveBeenCalledTimes(1)
  })
})

it('版本冲突横幅提供「另存为新画布」逃生舱，保存新副本时不附带旧画布编号与版本', async () => {
  const newCanvasId = '00000000-0000-4000-8000-000000000998'
  const postedPayloads: Array<Record<string, unknown>> = []
  const canvasDatasetId = canvas.definition.nodes[0].config.dataset_id
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [{ ...sampleDataset, id: canvasDatasetId }], can_manage: true }),
    ),
    http.get(draftUrl, ({ request }) => {
      const cid = new URL(request.url).searchParams.get('canvas_id')
      if (cid === canvas.id) {
        return HttpResponse.json({
          draft: {
            canvas_id: canvas.id,
            version: canvas.version,
            definition: canvas.definition,
            parameters: [],
            dataset_versions: { [canvasDatasetId]: 1 },
          },
          revision,
          conflict: true,
          unavailable: false,
        })
      }
      return HttpResponse.json({ draft: null, revision: null, conflict: false, unavailable: false })
    }),
    http.post('*/api/v1/tenant/analysis/canvases', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>
      postedPayloads.push(body)
      return HttpResponse.json({ id: newCanvasId, version: 1 })
    }),
    http.get(`*/api/v1/tenant/analysis/canvases/${newCanvasId}`, () =>
      HttpResponse.json({ ...canvas, id: newCanvasId, name: '部门分析（副本）', version: 1 }),
    ),
  )

  const { user, onCanvasChange } = mount(canvas.id, true)
  const saveAsNewBtn = await screen.findByRole('button', { name: '另存为新画布' })
  await user.click(saveAsNewBtn)
  const dialog = within(await screen.findByRole('dialog'))
  expect(dialog.getByRole('textbox', { name: '画布名称' })).toHaveValue('部门分析（副本）')
  await user.click(dialog.getByRole('button', { name: '另存为新画布' }))

  await waitFor(() => {
    expect(postedPayloads).toHaveLength(1)
    expect(onCanvasChange).toHaveBeenCalledWith(newCanvasId)
  })
  expect(postedPayloads[0]?.id).toBeUndefined()
  expect(postedPayloads[0]?.version).toBeUndefined()
  expect(postedPayloads[0]?.name).toBe('部门分析（副本）')
})

it('下游 SQL 节点变更不会错误锁定上游非代码节点的预览', async () => {
  const canvasDatasetId = canvas.definition.nodes[0].config.dataset_id
  const sqlDraft = {
    schema_version: 2 as const,
    nodes: [
      { id: 'root', type: 'dataset' as const, config_version: 1 as const, config: { dataset_id: canvasDatasetId } },
      {
        id: 'step_sql',
        type: 'sql' as const,
        config_version: 1 as const,
        config: { sql: 'SELECT name FROM dataset', code_source: 'user' as const },
      },
    ],
    edges: [
      {
        id: 'e1',
        source: 'root',
        source_port: 'output' as const,
        target: 'step_sql',
        target_port: 'main' as const,
        ordinal: 0,
      },
    ],
  }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [{ ...sampleDataset, id: canvasDatasetId }], can_manage: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        draft: {
          canvas_id: canvas.id,
          version: canvas.version,
          definition: sqlDraft,
          parameters: [],
          dataset_versions: { [canvasDatasetId]: 1 },
        },
        revision,
        conflict: false,
        unavailable: false,
      }),
    ),
    http.post('*/api/v1/tenant/analysis/draft/validate', () =>
      HttpResponse.json({
        issues: [],
        sql_pending: [],
        nodes: [
          {
            node_id: 'root',
            port: 'output',
            columns: { name: 'string' },
            rows: [],
            schema_only: true,
            suppressed: false,
          },
          {
            node_id: 'step_sql',
            port: 'output',
            columns: { name: 'string' },
            rows: [],
            schema_only: true,
            suppressed: false,
          },
        ],
      }),
    ),
  )

  mount(canvas.id, true)
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  // 选中上游数据源节点：下游 SQL 变更不应锁定其预览按钮（jsdom 中使用 fireEvent.click 避免 d3-zoom mousedown 异常）
  const rootBtn = await graph.findByRole('button', { name: '读取数据集 1' })
  fireEvent.click(rootBtn)
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '预览当前节点' })).toBeEnabled()
  })

  // 选中下游 SQL 节点本身：预览仍受代码未保存确认约束而锁定
  const sqlBtn = graph.getByRole('button', { name: 'SQL 1' })
  fireEvent.click(sqlBtn)
  await waitFor(() => {
    expect(screen.queryByRole('button', { name: '预览当前节点' })).toBeNull()
    expect(screen.getByRole('button', { name: '运行画布' })).toBeDisabled()
  })
})

it('节点评论接入属性面板与顶部角标，支持打开评论并发表，被撤权 403 时清理缓存', async () => {
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: sampleDataset.id } }],
    edges: [],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true }
  let items = [
    {
      id: '00000000-0000-4000-8000-000000000711',
      canvas_id: savedItem.id,
      node_id: 'root',
      author_employee_id: '00000000-0000-4000-8000-000000000801',
      author_name: '林分析师',
      body: '请复核本节点筛选范围',
      resolved: false,
      resolved_at: null,
      resolved_by_employee_id: null,
      resolved_by_name: null,
      can_resolve: true,
      can_delete: true,
      created_at: '2026-12-15T06:00:00Z',
      updated_at: '2026-12-15T06:00:00Z',
    },
  ]

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}/comments`, () =>
      HttpResponse.json({
        canvas_id: savedItem.id,
        items,
        counts_by_node: { root: items.length },
        unresolved_counts_by_node: { root: items.filter((i) => !i.resolved).length },
        can_comment: true,
      }),
    ),
    http.post(`*/api/v1/tenant/analysis/canvases/${savedItem.id}/comments`, async ({ request }) => {
      const payload = (await request.json()) as { node_id: string; body: string }
      const baseItem = items[0]
      if (!baseItem) throw new Error('缺少基准评论')
      const created = {
        ...baseItem,
        id: '00000000-0000-4000-8000-000000000712',
        node_id: payload.node_id,
        body: payload.body,
      }
      items = [created, ...items]
      return HttpResponse.json(created)
    }),
  )
  const { user } = mount(savedItem.id, true)

  expect(await screen.findByRole('heading', { name: savedItem.name })).toBeVisible()
  const openCommentsBtn = await screen.findByRole('button', { name: '打开节点评论' })
  await waitFor(() => {
    expect(openCommentsBtn).toHaveTextContent('1')
  })
  await user.click(openCommentsBtn)
  expect(await screen.findByText('请复核本节点筛选范围')).toBeVisible()

  await user.type(screen.getByRole('textbox', { name: '发表节点评论' }), '已复核并确认口径')
  await user.click(screen.getByRole('button', { name: '发表评论' }))
  expect(await screen.findByText('已复核并确认口径')).toBeVisible()
})

it('配方重跑传递 expected_input_versions；上游批次更新触发 409 时立即清空旧结果并提示刷新', async () => {
  const fileDataset = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000399',
    name: '华东市场批次表',
    kind: 'file' as const,
    version: 1,
    input_version: 1,
  }
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: fileDataset.id } }],
    edges: [],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true, is_recipe: true }
  const executeBodies: Array<Record<string, unknown>> = []
  let callCount = 0

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [fileDataset], can_manage: true })),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )
  const { user } = mount(savedItem.id, true)
  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation(async (_url, init) => {
    const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
    executeBodies.push(parsed)
    callCount += 1
    if (callCount === 1) {
      const runId = String(parsed.run_id)
      const frames =
        [
          JSON.stringify({
            type: 'port',
            run_id: runId,
            node: {
              node_id: 'root',
              port: 'output',
              columns: { department_name: 'String', score: 'Float64' },
              dimensions: ['department_name'],
              rows: [{ department_name: '旧批次华东', score: 100 }],
              row_count: 1,
              truncated: false,
              suppressed: false,
              schema_only: false,
              protected_display: null,
              small_groups: 0,
              min_group_size: 5,
              evidence: null,
            },
          }),
          JSON.stringify({
            type: 'done',
            run_id: runId,
            status: {
              run_id: runId,
              state: 'succeeded',
              nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 10 }],
            },
            candidate: false,
            ports: [{ node_id: 'root', port: 'output', evidence: null }],
          }),
        ].join('\n') + '\n'
      return new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
    }
    throw new (await import('@/lib/api-client')).ApiError(409, {
      code: ErrorCode.OBJECT_VERSION_CONFLICT,
      message: '上游文件数据集已更新，请刷新后重跑。',
      detail: { conflict_kind: 'input_version_mismatch' },
    })
  })

  expect(await screen.findByRole('heading', { name: savedItem.name })).toBeVisible()
  const runBtn = await screen.findByRole('button', { name: '运行画布' })
  await waitFor(() => {
    expect(runBtn).toBeEnabled()
  })

  // 第一次运行成功并附带 expected_input_versions
  await user.click(runBtn)
  expect(await within(screen.getByRole('region', { name: '节点结果' })).findByText('旧批次华东')).toBeVisible()
  expect(executeBodies[0]).toMatchObject({
    expected_dataset_versions: { [fileDataset.id]: 1 },
    expected_input_versions: { [fileDataset.id]: 1 },
  })

  // 第二次运行遭遇 409 input_version 冲突：旧结果立即清空，展示明确冲突提示与刷新按钮
  await user.click(runBtn)
  expect(await screen.findByText('上游文件数据集已追加新数据批次，请刷新后使用最新数据重新运行。')).toBeVisible()
  expect(screen.getByRole('button', { name: '刷新并重新加载' })).toBeVisible()
  expect(within(screen.getByRole('region', { name: '节点结果' })).queryByText('旧批次华东')).toBeNull()
})

it('撤销运行或读权后立即清空已展示的本地结果并清理 TanStack Query 缓存', async () => {
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: sampleDataset.id } }],
    edges: [],
  }
  const savedItem = { ...canvas, definition: validDefinition, parameters: [], can_edit: true }

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )
  const { user, client } = mount(savedItem.id, true)
  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
    const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
    const runId = String(parsed.run_id)
    const frames =
      [
        JSON.stringify({
          type: 'port',
          run_id: runId,
          node: {
            node_id: 'root',
            port: 'output',
            columns: { department_name: 'String' },
            dimensions: ['department_name'],
            rows: [{ department_name: '机密市场行' }],
            row_count: 1,
            truncated: false,
            suppressed: false,
            schema_only: false,
            protected_display: null,
            small_groups: 0,
            min_group_size: 5,
            evidence: null,
          },
        }),
        JSON.stringify({
          type: 'done',
          run_id: runId,
          status: {
            run_id: runId,
            state: 'succeeded',
            nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 8 }],
          },
          candidate: false,
          ports: [{ node_id: 'root', port: 'output', evidence: null }],
        }),
      ].join('\n') + '\n'
    return Promise.resolve(new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
  })

  expect(await screen.findByRole('heading', { name: savedItem.name })).toBeVisible()
  const runBtn = await screen.findByRole('button', { name: '运行画布' })
  await waitFor(() => {
    expect(runBtn).toBeEnabled()
  })
  await user.click(runBtn)
  expect(await within(screen.getByRole('region', { name: '节点结果' })).findByText('机密市场行')).toBeVisible()

  // 撤销画布读权后：旧结果彻底消失，界面展示无权提示，TanStack Query 分析缓存被移除
  const currentSession = sessionManager.store.getState().session
  if (!currentSession) throw new Error('缺少当前会话')
  act(() => {
    sessionManager.store.getState().setSession({
      ...currentSession,
      permissions: [],
    })
  })
  expect(await screen.findByText('暂无画布访问权限')).toBeVisible()
  expect(screen.queryByText('机密市场行')).toBeNull()
  await waitFor(() => {
    expect(
      client
        .getQueryCache()
        .getAll()
        .some(
          (q) =>
            q.state.data !== undefined &&
            q.queryKey.some((part) => typeof part === 'string' && part.startsWith('/api/v1/tenant/analysis')),
        ),
    ).toBe(false)
  })
})

it('携带无权或不存在的 initialDatasetId 进入空白画布时给出明确提示而非静默空白', async () => {
  const missingId = '00000000-0000-4000-8000-000000000699'
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )
  mount(undefined, true, { initialDatasetId: missingId })
  expect(await screen.findByText('所选数据集不存在或当前账号暂无读取权限，未能自动载入画布。')).toBeVisible()
})

it('主页 autoRun 遇到未保存草稿时提供「预览当前草稿节点」并真正调用草稿预览接口', async () => {
  const draftDefinition = {
    schema_version: 2 as const,
    nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: sampleDataset.id } }],
    edges: [],
  }
  const officialDefinition = {
    schema_version: 2 as const,
    nodes: [
      { id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: sampleDataset.id } },
      { id: 'out', type: 'output' as const, config_version: 1, config: {} },
    ],
    edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'out', target_port: 'main', ordinal: 0 }],
  }
  const calledPaths: string[] = []
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDataset], can_manage: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${canvas.id}`, () =>
      HttpResponse.json({ ...canvas, definition: officialDefinition, parameters: [], can_edit: true }),
    ),
    http.get(draftUrl, () =>
      HttpResponse.json({
        ...unavailable,
        unavailable: false,
        conflict: false,
        draft: {
          canvas_id: canvas.id,
          version: canvas.version,
          definition: draftDefinition,
          dataset_versions: { [sampleDataset.id]: sampleDataset.version },
          parameters: [],
        },
      }),
    ),
  )
  const { user } = mount(canvas.id, true, { autoRun: true })
  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((url, init) => {
    calledPaths.push(typeof url === 'string' ? url : url instanceof URL ? url.toString() : url.url)
    const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
    const runId = String(parsed.run_id)
    const frames =
      [
        JSON.stringify({
          type: 'port',
          run_id: runId,
          node: {
            node_id: 'root',
            port: 'output',
            columns: { department_name: 'String' },
            dimensions: ['department_name'],
            rows: [{ department_name: '草稿预览行' }],
            row_count: 1,
            truncated: false,
            suppressed: false,
            schema_only: false,
            protected_display: null,
            small_groups: 0,
            min_group_size: 5,
            evidence: null,
          },
        }),
        JSON.stringify({
          type: 'done',
          run_id: runId,
          status: {
            run_id: runId,
            state: 'succeeded',
            nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 5 }],
          },
          candidate: true,
          ports: [{ node_id: 'root', port: 'output', evidence: null }],
        }),
      ].join('\n') + '\n'
    return Promise.resolve(new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
  })

  expect(await screen.findByText(/检测到未保存的个人草稿，已暂停主页触发的自动运行/)).toBeVisible()
  const previewDraftBtn = screen.getByRole('button', { name: '预览当前草稿节点' })
  await user.click(previewDraftBtn)
  await waitFor(() => {
    expect(calledPaths).toEqual(['/api/v1/tenant/analysis/draft/preview'])
  })
  expect(await within(screen.getByRole('region', { name: '节点结果' })).findByText('草稿预览行')).toBeVisible()
})

it('项目画布混合依赖全局策略与项目内策略数据集时按 project_id 拉取目录并提交完整期望版本', async () => {
  const projectId = '00000000-0000-4000-8000-000000000601'
  const globalDs = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000611',
    name: '全局市场基准表',
    kind: 'file' as const,
    version: 2,
    input_version: 3,
  }
  const projectOnlyDs = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000612',
    name: '项目专属采集表',
    kind: 'file' as const,
    version: 1,
    input_version: 2,
  }
  const validDefinition = {
    schema_version: 2 as const,
    nodes: [
      { id: 'n_global', type: 'dataset' as const, config_version: 1, config: { dataset_id: globalDs.id } },
      { id: 'n_proj', type: 'dataset' as const, config_version: 1, config: { dataset_id: projectOnlyDs.id } },
    ],
    edges: [],
  }
  const savedItem = {
    ...canvas,
    project_id: projectId,
    definition: validDefinition,
    parameters: [],
    can_edit: true,
  }
  const executeBodies: Array<Record<string, unknown>> = []
  const datasetQueries: Array<string | null> = []

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', ({ request }) => {
      const pid = new URL(request.url).searchParams.get('project_id')
      datasetQueries.push(pid)
      // 仅传入 project_id 时才返回项目内策略授权的数据集，模拟真实后端范围规则。
      const items = pid === projectId ? [globalDs, projectOnlyDs] : [globalDs]
      return HttpResponse.json({ items, can_manage: true })
    }),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )
  const { user } = mount(savedItem.id, true)
  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
    const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
    executeBodies.push(parsed)
    const runId = String(parsed.run_id)
    const frames =
      [
        JSON.stringify({
          type: 'done',
          run_id: runId,
          status: {
            run_id: runId,
            state: 'succeeded',
            nodes: [
              { node_id: 'n_global', state: 'succeeded', duration_ms: 5 },
              { node_id: 'n_proj', state: 'succeeded', duration_ms: 5 },
            ],
          },
          candidate: false,
          ports: [],
        }),
      ].join('\n') + '\n'
    return Promise.resolve(new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
  })

  expect(await screen.findByRole('heading', { name: savedItem.name })).toBeVisible()
  await waitFor(() => {
    expect(datasetQueries).toContain(projectId)
  })
  const runBtn = await screen.findByRole('button', { name: '运行画布' })
  await waitFor(() => {
    expect(runBtn).toBeEnabled()
  })
  await user.click(runBtn)

  await waitFor(() => {
    expect(executeBodies).toHaveLength(1)
  })
  expect(executeBodies[0]).toMatchObject({
    expected_dataset_versions: { [globalDs.id]: 2, [projectOnlyDs.id]: 1 },
    expected_input_versions: { [globalDs.id]: 3, [projectOnlyDs.id]: 2 },
  })
})

it('全图华东后按华南预览 B，A 导出与存派生不沿用 B 参数，分支比较拦错配，失败/取消/切画布均可靠失效', async () => {
  const ds = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000701',
    name: '大区销售表',
    columns: { region: 'dimension', score: 'measure' } as const,
    filterable: ['region', 'score'],
    group_by: ['region'],
  }
  const makeTwoBranchDef = () => ({
    schema_version: 2 as const,
    nodes: [
      { id: 'root', type: 'dataset' as const, label: '数据源', config_version: 1, config: { dataset_id: ds.id } },
      {
        id: 'branch_a',
        type: 'filter' as const,
        label: '分支A',
        config_version: 1,
        config: { column: 'region', op: 'eq' as const, parameter: 'region' },
      },
      {
        id: 'branch_b',
        type: 'filter' as const,
        label: '分支B',
        config_version: 1,
        config: { column: 'region', op: 'eq' as const, parameter: 'region' },
      },
    ],
    edges: [
      { id: 'e_a', source: 'root', source_port: 'output', target: 'branch_a', target_port: 'main', ordinal: 0 },
      { id: 'e_b', source: 'root', source_port: 'output', target: 'branch_b', target_port: 'main', ordinal: 0 },
    ],
  })
  const canvas1 = {
    ...canvas,
    id: '00000000-0000-4000-8000-000000000711',
    name: '参数双分支画布一',
    version: 3,
    is_recipe: true,
    parameters: [{ name: 'region', kind: 'dimension' as const }],
    definition: makeTwoBranchDef(),
    can_edit: true,
  }
  const canvas2 = {
    ...canvas,
    id: '00000000-0000-4000-8000-000000000712',
    name: '参数双分支画布二',
    version: 1,
    is_recipe: true,
    parameters: [{ name: 'region', kind: 'dimension' as const }],
    definition: makeTwoBranchDef(),
    can_edit: true,
  }

  const exportBodies: Array<{ canvasId: string; body: Record<string, unknown> }> = []
  const derivedBodies: Array<Record<string, unknown>> = []

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [ds], can_manage: true })),
    http.get(`*/api/v1/tenant/analysis/canvases/${canvas1.id}`, () => HttpResponse.json(canvas1)),
    http.get(`*/api/v1/tenant/analysis/canvases/${canvas2.id}`, () => HttpResponse.json(canvas2)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
    http.get('*/api/v1/tenant/analysis/exports', () => HttpResponse.json({ items: [] })),
    http.post('*/api/v1/tenant/analysis/canvases/:canvasId/exports', async ({ params, request }) => {
      const body = (await request.json()) as Record<string, unknown>
      exportBodies.push({ canvasId: String(params.canvasId), body })
      return HttpResponse.json(responseExamples.createAnalysisExport['200'])
    }),
    http.post('*/api/v1/tenant/analysis/derived-datasets', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>
      derivedBodies.push(body)
      return HttpResponse.json({
        ...responseExamples.createAnalysisDerivedDataset['200'],
        id: '00000000-0000-4000-8000-000000000729',
        snapshot_id: '00000000-0000-4000-8000-00000000072a',
        source_canvas_id: canvas1.id,
      })
    }),
  )

  let streamMode: 'succeed' | 'fail' | 'cancel' = 'succeed'
  let releaseCancel: (() => void) | null = null

  vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
    const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
    const runId = String(parsed.run_id)
    const targetNode = typeof parsed.node_id === 'string' ? parsed.node_id : undefined
    const paramsObj = (parsed.parameters ?? {}) as Record<string, string>
    const regionVal = paramsObj.region ?? ''

    if (streamMode === 'fail') {
      const frames =
        JSON.stringify({
          type: 'done',
          run_id: runId,
          status: {
            run_id: runId,
            state: 'failed',
            nodes: [{ node_id: targetNode ?? 'branch_b', state: 'failed', duration_ms: 5 }],
          },
          candidate: false,
          ports: [],
        }) + '\n'
      return Promise.resolve(new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
    }

    if (streamMode === 'cancel') {
      return new Promise<Response>((_resolve, reject) => {
        const signal = init?.signal
        const abortNow = () => {
          reject(new DOMException('Aborted', 'AbortError'))
        }
        if (signal?.aborted) {
          abortNow()
          return
        }
        signal?.addEventListener('abort', abortNow, { once: true })
        releaseCancel = abortNow
      })
    }

    const scoreBase = regionVal === '华东' ? 100 : 250
    const makePort = (nodeId: string, delta: number) => ({
      node_id: nodeId,
      port: 'output',
      columns: { region: 'String', score: 'Float64' },
      dimensions: ['region'],
      rows: [{ region: regionVal, score: scoreBase + delta }],
      row_count: 1,
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
    })
    const nodeIds = targetNode ? ['root', targetNode] : ['root', 'branch_a', 'branch_b']
    const portNodes = nodeIds.map((nid, idx) => makePort(nid, idx * 10))
    const frames =
      [
        ...portNodes.map((portNode) => ({
          type: 'port',
          run_id: runId,
          node: portNode,
        })),
        {
          type: 'done',
          run_id: runId,
          status: {
            run_id: runId,
            state: 'succeeded',
            nodes: nodeIds.map((nid) => ({ node_id: nid, state: 'succeeded', duration_ms: 5 })),
          },
          candidate: false,
          ports: nodeIds.map((nid) => ({ node_id: nid, port: 'output', evidence: null })),
        },
      ]
        .map((frame) => JSON.stringify(frame))
        .join('\n') + '\n'
    return Promise.resolve(new Response(frames, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
  })

  const { user, route } = mount(canvas1.id, true)
  expect(await screen.findByRole('heading', { name: canvas1.name })).toBeVisible()

  // 1. 全图运行：region = 华东
  const runAllBtn = await screen.findByRole('button', { name: '运行画布' })
  await waitFor(() => {
    expect(runAllBtn).toBeEnabled()
  })
  await user.click(runAllBtn)
  const runDialog1 = await screen.findByRole('dialog', { name: '填写运行参数' })
  await user.type(within(runDialog1).getByLabelText(/region/), '华东')
  await user.click(within(runDialog1).getByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(screen.queryByRole('dialog', { name: '填写运行参数' })).toBeNull()
  })

  // 2. 选中分支B并按 华南 预览
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  fireEvent.click(await graph.findByRole('button', { name: '分支B' }))
  const dock = screen.getByRole('region', { name: '节点结果' })
  await user.click(within(dock).getByRole('button', { name: '预览节点' }))
  const runDialog2 = await screen.findByRole('dialog', { name: '填写运行参数' })
  await user.type(within(runDialog2).getByLabelText(/region/), '华南')
  await user.click(within(runDialog2).getByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(within(dock).getByText('华南')).toBeVisible()
  })

  // 3. 切回分支A：导出与存派生必须携带 A 自己的 华东 参数，绝不能沿用 B 的 华南
  fireEvent.click(await graph.findByRole('button', { name: '分支A' }))
  await waitFor(() => {
    expect(within(dock).getByText('华东')).toBeVisible()
  })

  await user.click(within(dock).getByRole('button', { name: /导出节点「分支A」分析结果/ }))
  const exportBtnA = await screen.findByTestId('create-analysis-export-btn')
  await waitFor(() => {
    expect(exportBtnA).toBeEnabled()
  })
  await user.click(exportBtnA)
  await waitFor(() => {
    expect(exportBodies).toHaveLength(1)
  })
  expect(exportBodies[0]?.body.node_id).toBe('branch_a')
  expect(exportBodies[0]?.body.parameters).toEqual({ region: '华东' })
  await user.click(screen.getByRole('button', { name: '关闭' }))

  await user.click(within(dock).getByRole('button', { name: /将节点「分支A」结果保存为派生数据集/ }))
  const saveDerivedBtnA = await screen.findByTestId('confirm-save-derived-btn')
  await waitFor(() => {
    expect(saveDerivedBtnA).toBeEnabled()
  })
  await user.click(saveDerivedBtnA)
  await waitFor(() => {
    expect(derivedBodies).toHaveLength(1)
  })
  expect(derivedBodies[0]?.node_id).toBe('branch_a')
  expect(derivedBodies[0]?.parameters).toEqual({ region: '华东' })
  expect(await screen.findByTestId('save-derived-success')).toBeVisible()
  await user.click(screen.getByRole('button', { name: '完成' }))

  // 4. 分支对比：分支A（华东）vs 分支B（华南）参数不一致，必须拦截错配对比
  await user.click(within(dock).getByRole('button', { name: '并排对比分支结果' }))
  expect(await screen.findByTestId('branch-compare-param-mismatch')).toBeVisible()
  expect(screen.getByTestId('branch-compare-param-mismatch')).toHaveTextContent('华东')
  expect(screen.getByTestId('branch-compare-param-mismatch')).toHaveTextContent('华南')
  expect(screen.queryByTestId('branch-measure-diff')).toBeNull()
  await user.click(screen.getByRole('button', { name: '关闭' }))

  // 5. 分支B 按 西北 预览失败：B 旧快照失效且不得使用失败的 西北，A 仍保持 华东
  streamMode = 'fail'
  fireEvent.click(await graph.findByRole('button', { name: '分支B' }))
  await user.click(within(dock).getByRole('button', { name: '预览节点' }))
  const runDialog3 = await screen.findByRole('dialog', { name: '填写运行参数' })
  await user.type(within(runDialog3).getByLabelText(/region/), '西北')
  await user.click(within(runDialog3).getByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(screen.queryByRole('dialog', { name: '填写运行参数' })).toBeNull()
  })

  await user.click(within(dock).getByRole('button', { name: /导出节点「分支B」分析结果/ }))
  expect(await screen.findByTestId('missing-run-params-export-warning')).toBeVisible()
  expect(screen.getByTestId('create-analysis-export-btn')).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '关闭' }))

  await user.click(within(dock).getByRole('button', { name: /将节点「分支B」结果保存为派生数据集/ }))
  expect(await screen.findByTestId('missing-run-params-derived-warning')).toBeVisible()
  expect(screen.getByTestId('confirm-save-derived-btn')).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '取消' }))

  // 切回 A：仍保留自己的 华东 快照，不受 B 失败污染
  fireEvent.click(await graph.findByRole('button', { name: '分支A' }))
  await user.click(within(dock).getByRole('button', { name: /导出节点「分支A」分析结果/ }))
  await user.click(await screen.findByTestId('create-analysis-export-btn'))
  await waitFor(() => {
    expect(exportBodies).toHaveLength(2)
  })
  expect(exportBodies[1]?.body.parameters).toEqual({ region: '华东' })
  await user.click(screen.getByRole('button', { name: '关闭' }))

  // 6. 分支B 按 西南 预览取消：不得写入 西南 快照
  streamMode = 'cancel'
  fireEvent.click(await graph.findByRole('button', { name: '分支B' }))
  await user.click(within(dock).getByRole('button', { name: '预览节点' }))
  const runDialog4 = await screen.findByRole('dialog', { name: '填写运行参数' })
  await user.type(within(runDialog4).getByLabelText(/region/), '西南')
  await user.click(within(runDialog4).getByRole('button', { name: '运行' }))
  await waitFor(() => {
    expect(releaseCancel).not.toBeNull()
  })
  act(() => {
    releaseCancel?.()
  })
  await waitFor(() => {
    expect(within(dock).getByRole('button', { name: /导出节点「分支B」分析结果/ })).toBeEnabled()
  })
  await user.click(within(dock).getByRole('button', { name: /导出节点「分支B」分析结果/ }))
  expect(await screen.findByTestId('missing-run-params-export-warning')).toBeVisible()
  expect(screen.getByTestId('create-analysis-export-btn')).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '关闭' }))

  // 7. 切换画布到画布二（同名节点与同名参数）：严禁沿用画布一的 华东 快照
  route(canvas2.id)
  expect(await screen.findByRole('heading', { name: canvas2.name })).toBeVisible()
  const graph2 = within(await screen.findByRole('region', { name: '分析计划' }))
  fireEvent.click(await graph2.findByRole('button', { name: '分支A' }))
  await user.click(within(dock).getByRole('button', { name: /导出节点「分支A」分析结果/ }))
  expect(await screen.findByTestId('missing-run-params-export-warning')).toBeVisible()
  expect(screen.getByTestId('create-analysis-export-btn')).toBeDisabled()
})

it('纯数值上游选中状态下点击添加经办与部门匹配（org_match）不崩溃且友好提示需要文本列', async () => {
  const numericDataset = {
    ...sampleDataset,
    id: '00000000-0000-4000-8000-000000000977',
    name: '纯数值指标源表',
    kind: 'external' as const,
    columns: {
      amount: 'measure' as const,
      quantity: 'measure' as const,
    },
    group_by: [],
    filterable: ['amount', 'quantity'],
    person_related: false,
  }
  const numericCanvas = {
    ...canvas,
    id: '00000000-0000-4000-8000-000000000978',
    name: '纯数值上游测试画布',
    definition: {
      schema_version: 2 as const,
      nodes: [{ id: 'root', type: 'dataset' as const, config_version: 1, config: { dataset_id: numericDataset.id } }],
      edges: [],
    },
    parameters: [],
    can_edit: true,
  }

  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [numericDataset], can_manage: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${numericCanvas.id}`, () => HttpResponse.json(numericCanvas)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )

  const { user } = mount(numericCanvas.id, true)
  expect(await screen.findByRole('heading', { name: numericCanvas.name })).toBeVisible()

  // 选中纯数值数据源节点，再点击节点库中的「经办与部门匹配」
  const graph = within(await screen.findByRole('region', { name: '分析计划' }))
  fireEvent.click(await graph.findByRole('button', { name: '读取数据集 1' }))
  const orgMatchBtn = await screen.findByRole('button', { name: '经办与部门匹配' })
  await user.click(orgMatchBtn)

  // 不得抛 Zod parse 异常，应友好提示所需文本列，且新增节点保持未连线等待正确上游
  await waitFor(() => {
    const matches = screen.getAllByText(/需要上游至少包含 1 个文本匹配列/)
    expect(matches.length).toBeGreaterThanOrEqual(1)
  })
  const addedOrgNode = await graph.findByRole('button', { name: '经办与部门匹配 1' })
  fireEvent.doubleClick(addedOrgNode)
  const dialog = within(await screen.findByRole('dialog'))
  expect(dialog.getByText(/请先连接「输入」端口/)).toBeVisible()
  expect(dialog.getByRole('button', { name: '应用' })).toBeDisabled()
})

it('BL-049：画布依赖的数据集不在当前目录中时，运行按钮 fail-closed 且版本辅助函数整组省略 expected_*', async () => {
  const missingDsId = '00000000-0000-4000-8000-000000000988'
  const presentDs = { ...sampleDataset, version: 2, input_version: 3 }
  const missingDs = { ...sampleDataset, id: missingDsId, name: '缺失目录数据集', version: 4, input_version: 5 }
  const mixedDefinition = {
    schema_version: 2 as const,
    nodes: [
      { id: 'n_present', type: 'dataset' as const, config_version: 1, config: { dataset_id: presentDs.id } },
      { id: 'n_missing', type: 'dataset' as const, config_version: 1, config: { dataset_id: missingDsId } },
    ],
    edges: [],
  }

  // 1) 目录缺少任意依赖数据集时，整组省略 expected_dataset_versions 与 expected_input_versions（绝不发半截映射）
  expect(resolveExpectedRunVersions(mixedDefinition, [presentDs])).toEqual({})
  // 2) 目录完整时，返回全部期望版本
  expect(resolveExpectedRunVersions(mixedDefinition, [presentDs, missingDs])).toEqual({
    expected_dataset_versions: { [presentDs.id]: 2, [missingDsId]: 4 },
    expected_input_versions: { [presentDs.id]: 3, [missingDsId]: 5 },
  })

  // 3) 页面侧同样 fail-closed：目录缺项时禁用「运行画布」，禁止以不完整版本映射触发执行
  const savedItem = {
    ...canvas,
    id: '00000000-0000-4000-8000-000000000989',
    name: '目录缺项安全执行画布',
    definition: mixedDefinition,
    parameters: [],
    can_edit: true,
  }
  server.use(
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({
        items: [presentDs],
        can_manage: true,
      }),
    ),
    http.get(`*/api/v1/tenant/analysis/canvases/${savedItem.id}`, () => HttpResponse.json(savedItem)),
    http.get(draftUrl, () => HttpResponse.json({ ...responseExamples.getAnalysisDraft['200'], draft: null })),
  )
  mount(savedItem.id, true)
  expect(await screen.findByRole('heading', { name: savedItem.name })).toBeVisible()
  expect(screen.getByRole('button', { name: '运行画布' })).toBeDisabled()
})
