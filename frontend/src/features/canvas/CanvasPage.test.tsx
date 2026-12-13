import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { useState } from 'react'
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest'
import { SessionType } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasPage } from './CanvasPage'

const server = setupServer(...handlers)
const draftUrl = '*/api/v1/tenant/analysis/draft'
const revision = '00000000-0000-4000-8000-000000000501'
const canvas = responseExamples.getAnalysisCanvas['200']
const unavailable = { draft: null, revision, conflict: false, unavailable: true }

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(() => {
  cleanup()
  server.resetHandlers()
  sessionManager.store.getState().reset()
})

function mount(initialCanvasId?: string) {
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
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read'],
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
  function CanvasRoute() {
    const [id, setId] = useState(initialCanvasId)
    return (
      <CanvasPage
        initialCanvasId={id}
        onCanvasChange={(next) => {
          onCanvasChange(next)
          setId(next)
        }}
      />
    )
  }
  render(
    <QueryClientProvider client={createAppQueryClient()}>
      <CanvasRoute />
    </QueryClientProvider>,
  )
  return { discard, write, onCanvasChange, user: userEvent.setup() }
}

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
  await user.click(screen.getByRole('button', { name: '丢弃个人草稿' }))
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
