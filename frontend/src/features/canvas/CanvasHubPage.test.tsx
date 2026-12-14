import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { SessionType, type CanvasItem, type DatasetItem } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasHubPage, type CanvasHubPageProps } from './CanvasHubPage'

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }

const deptDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000201',
  name: '部门概况',
  kind: 'departments',
  version: 1,
  columns: { name: 'dimension' },
  group_by: ['name'],
  filterable: ['name'],
  person_related: false,
  can_edit: true,
}

const empDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000202',
  name: '员工花名册',
  kind: 'employees',
  version: 1,
  columns: { department_name: 'dimension', headcount: 'measure' },
  group_by: ['department_name'],
  filterable: [],
  person_related: true,
  can_edit: false,
}

const ownCanvas: CanvasItem = {
  id: '00000000-0000-4000-8000-000000000301',
  version: 2,
  name: '部门分布看板',
  is_recipe: false,
  parameters: [],
  is_owner: true,
  can_edit: true,
  grants: [],
  confirmations: {},
  python_provenance: {},
  updated_at: '2026-12-14T10:00:00Z',
  definition: {
    schema_version: 2,
    nodes: [
      { id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: deptDataset.id } },
      { id: 'n2', type: 'output', config_version: 1, config: {} },
    ],
    edges: [{ id: 'e1', source: 'n1', source_port: 'output', target: 'n2', target_port: 'main', ordinal: 0 }],
    positions: { n1: { x: 0, y: 0 }, n2: { x: 240, y: 0 } },
  },
}

const sharedRecipe: CanvasItem = {
  id: '00000000-0000-4000-8000-000000000302',
  version: 1,
  name: '人员结构配方',
  is_recipe: true,
  parameters: [{ name: 'dept', kind: 'dimension' }],
  is_owner: false,
  can_edit: false,
  grants: [],
  confirmations: {},
  python_provenance: {
    n2: {
      version: 1,
      author_account_id: '00000000-0000-4000-8000-000000000999',
      code_sha256: 'a'.repeat(64),
      origin: 'ai_draft',
      migrated: false,
    },
  },
  updated_at: '2026-12-13T08:30:00Z',
  definition: {
    schema_version: 2,
    nodes: [
      { id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: empDataset.id } },
      {
        id: 'n2',
        type: 'python',
        config_version: 1,
        config: { code: 'def compute(df):\n return df', code_source: 'ai_draft' },
      },
    ],
    edges: [{ id: 'e1', source: 'n1', source_port: 'output', target: 'n2', target_port: 'main', ordinal: 0 }],
    positions: { n1: { x: 0, y: 0 }, n2: { x: 240, y: 0 } },
  },
}

const draftRevision = '00000000-0000-4000-8000-000000000501'
const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function mountHub(
  options: {
    permissions?: string[]
    props?: CanvasHubPageProps
  } = {},
) {
  const permissions = options.permissions ?? [
    'analysis:canvas:read',
    'analysis:canvas:manage',
    'analysis:canvas:execute',
    'analysis:dataset:read',
    'data_source:read',
  ]
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  state.setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions,
  })
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const client = createAppQueryClient()
  const onOpenCanvas = options.props?.onOpenCanvas ?? vi.fn()
  const onNewCanvas = options.props?.onNewCanvas ?? vi.fn()
  const onGoToDatasets = options.props?.onGoToDatasets ?? vi.fn()
  const onGoToDataSources = options.props?.onGoToDataSources ?? vi.fn()

  render(
    <QueryClientProvider client={client}>
      <CanvasHubPage
        onOpenCanvas={onOpenCanvas}
        onNewCanvas={onNewCanvas}
        onGoToDatasets={onGoToDatasets}
        onGoToDataSources={onGoToDataSources}
      />
    </QueryClientProvider>,
  )

  return {
    user: userEvent.setup(),
    onOpenCanvas,
    onNewCanvas,
    onGoToDatasets,
    onGoToDataSources,
  }
}

describe('CanvasHubPage 工作流主页', () => {
  it('展示统计条、卡片/列表切换、筛选搜索、SVG 缩略图与打开/运行操作', async () => {
    server.use(
      http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [ownCanvas, sharedRecipe] })),
      http.get('*/api/v1/tenant/analysis/datasets', () =>
        HttpResponse.json({ items: [deptDataset, empDataset], can_manage: true }),
      ),
      http.get('*/api/v1/tenant/analysis/draft', () =>
        HttpResponse.json({ draft: null, revision: null, conflict: false, unavailable: false }),
      ),
    )

    const { user, onOpenCanvas, onNewCanvas } = mountHub()

    // 加载完成，显示卡片与 SVG 缩略图
    expect(await screen.findByText('部门分布看板')).toBeVisible()
    expect(screen.getByText('人员结构配方')).toBeVisible()
    expect(document.querySelectorAll('svg rect').length).toBeGreaterThanOrEqual(4)
    expect(await screen.findByText('含涉人保护')).toBeVisible()
    expect(screen.getByText('只读')).toBeVisible()

    // 切换作用域筛选：分析配方
    await user.click(screen.getByRole('tab', { name: '分析配方' }))
    expect(screen.queryByText('部门分布看板')).not.toBeInTheDocument()
    expect(screen.getByText('人员结构配方')).toBeVisible()

    // 切回全部并按关联数据集搜索
    await user.click(screen.getByRole('tab', { name: '全部' }))
    const searchBox = screen.getByRole('textbox', { name: '搜索画布或数据集' })
    await user.type(searchBox, '部门概况')
    expect(screen.getByText('部门分布看板')).toBeVisible()
    expect(screen.queryByText('人员结构配方')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '清空搜索' }))
    expect(screen.getByText('人员结构配方')).toBeVisible()

    // 点击卡片打开画布与点击运行按钮
    await user.click(screen.getByRole('button', { name: '打开画布：部门分布看板' }))
    expect(onOpenCanvas).toHaveBeenCalledWith(ownCanvas.id, false)

    // 切换到列表视图并点击运行
    await user.click(screen.getByRole('button', { name: '列表视图' }))
    const row = await screen.findByRole('row', { name: /部门分布看板/ })
    await user.click(within(row).getByRole('button', { name: '运行' }))
    expect(onOpenCanvas).toHaveBeenCalledWith(ownCanvas.id, true)

    // 新建画布按钮
    await user.click(screen.getByRole('button', { name: '新建画布' }))
    expect(onNewCanvas).toHaveBeenCalledTimes(1)
  })

  it('未保存新建画布草稿提示条支持继续编辑与丢弃草稿', async () => {
    const discardedRevisions: string[] = []
    let hasDraft = true
    server.use(
      http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [] })),
      http.get('*/api/v1/tenant/analysis/datasets', () =>
        HttpResponse.json({ items: [deptDataset], can_manage: true }),
      ),
      http.get('*/api/v1/tenant/analysis/draft', () =>
        HttpResponse.json(
          hasDraft
            ? {
                draft: {
                  dataset_versions: { [deptDataset.id]: 1 },
                  definition: {
                    schema_version: 2,
                    nodes: [{ id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: deptDataset.id } }],
                    edges: [],
                  },
                },
                revision: draftRevision,
                conflict: false,
                unavailable: false,
              }
            : { draft: null, revision: null, conflict: false, unavailable: false },
        ),
      ),
      http.delete('*/api/v1/tenant/analysis/draft', ({ request }) => {
        const rev = new URL(request.url).searchParams.get('revision') ?? ''
        discardedRevisions.push(rev)
        hasDraft = false
        return HttpResponse.json(responseExamples.discardAnalysisDraft['200'])
      }),
    )

    const { user, onNewCanvas, onGoToDatasets, onGoToDataSources } = mountHub()

    expect(await screen.findByText(/您有一份未保存的新建画布草稿（包含 1 个节点）/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: '继续编辑' }))
    expect(onNewCanvas).toHaveBeenCalledTimes(1)

    // 空态引导入口可用
    await user.click(screen.getByRole('button', { name: '管理数据集' }))
    expect(onGoToDatasets).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: '接入数据源' }))
    expect(onGoToDataSources).toHaveBeenCalledTimes(1)

    // 丢弃新建草稿
    await user.click(screen.getByRole('button', { name: '丢弃草稿' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '丢弃草稿' }))
    await waitFor(() => {
      expect(discardedRevisions).toEqual([draftRevision])
    })
    expect(await screen.findByText('已丢弃未保存的新建画布草稿')).toBeVisible()
  })

  it('列表视图支持复制画布、删除画布，且无 Python 权限时不暴露含 Python 画布的复制按钮', async () => {
    const savedBodies: unknown[] = []
    const deletedIds: string[] = []
    server.use(
      http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [ownCanvas, sharedRecipe] })),
      http.get('*/api/v1/tenant/analysis/datasets', () =>
        HttpResponse.json({ items: [deptDataset, empDataset], can_manage: true }),
      ),
      http.get('*/api/v1/tenant/analysis/draft', () =>
        HttpResponse.json({ draft: null, revision: null, conflict: false, unavailable: false }),
      ),
      http.post('*/api/v1/tenant/analysis/canvases', async ({ request }) => {
        savedBodies.push(await request.json())
        return HttpResponse.json({ id: '00000000-0000-4000-8000-000000000399', version: 1 })
      }),
      http.delete('*/api/v1/tenant/analysis/canvases/:id', ({ params }) => {
        deletedIds.push(String(params.id))
        return HttpResponse.json({ deleted: true })
      }),
    )

    const { user } = mountHub()
    await screen.findByText('部门分布看板')
    await user.click(screen.getByRole('button', { name: '列表视图' }))

    // 含 Python 的共享配方在无 analysis:python:author 权限时不可复制
    const recipeRow = await screen.findByRole('row', { name: /人员结构配方/ })
    expect(within(recipeRow).queryByRole('button', { name: '复制' })).not.toBeInTheDocument()

    // 复制非 Python 画布
    const ownRow = await screen.findByRole('row', { name: /部门分布看板/ })
    await user.click(within(ownRow).getByRole('button', { name: '复制' }))
    expect(await screen.findByText('已创建副本「部门分布看板（副本）」')).toBeVisible()
    expect(savedBodies).toHaveLength(1)
    expect((savedBodies[0] as { id?: string; name?: string }).id).toBeUndefined()
    expect((savedBodies[0] as { name?: string }).name).toBe('部门分布看板（副本）')

    // 删除自己拥有的画布
    await user.click(within(ownRow).getByRole('button', { name: '删除' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '确认删除' }))
    await waitFor(() => {
      expect(deletedIds).toEqual([ownCanvas.id])
    })
  })

  it('失效草稿（draft 为 null 且 unavailable=true）仍展示丢弃提示条并支持丢弃', async () => {
    const discardedRevisions: string[] = []
    server.use(
      http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [] })),
      http.get('*/api/v1/tenant/analysis/datasets', () =>
        HttpResponse.json({ items: [deptDataset], can_manage: true }),
      ),
      http.get('*/api/v1/tenant/analysis/draft', () =>
        HttpResponse.json({ draft: null, revision: draftRevision, conflict: false, unavailable: true }),
      ),
      http.delete('*/api/v1/tenant/analysis/draft', ({ request }) => {
        discardedRevisions.push(new URL(request.url).searchParams.get('revision') ?? '')
        return HttpResponse.json(responseExamples.discardAnalysisDraft['200'])
      }),
    )

    const { user } = mountHub()
    expect(await screen.findByText(/检测到一份已失效的新建画布个人草稿/)).toBeVisible()
    expect(screen.queryByRole('button', { name: '继续编辑' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '丢弃草稿' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '丢弃草稿' }))
    await waitFor(() => {
      expect(discardedRevisions).toEqual([draftRevision])
    })
  })
})
