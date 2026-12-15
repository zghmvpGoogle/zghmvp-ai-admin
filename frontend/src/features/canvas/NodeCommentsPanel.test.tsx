import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { SessionType, type Plan } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import type { AnalysisNodeCommentItem, AnalysisNodeCommentList } from '@/api/generated/model'
import { NodeCommentsPanel, type NodeCommentsPanelProps } from './NodeCommentsPanel'
import { catalogue } from './schema'

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }
const canvasId = '00000000-0000-4000-8000-000000000301'
const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const plan: Plan = {
  schema_version: 2,
  nodes: [
    { id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: 'ds-1' }, label: '华东市场原表' },
    { id: 'n2', type: 'output', config_version: 1, config: {}, label: '价格汇总输出' },
    { id: 'n3', type: 'output', config_version: 1, config: {}, label: '草稿临时节点' },
  ],
  edges: [{ id: 'e1', source: 'n1', source_port: 'output', target: 'n2', target_port: 'main', ordinal: 0 }],
}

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

function setupSession() {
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
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage'],
  }
  state.setSession(session)
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  server.use(http.get('*/api/v1/session/me', () => HttpResponse.json(session)))
}

function makeComment(overrides: Partial<AnalysisNodeCommentItem> = {}): AnalysisNodeCommentItem {
  return {
    id: '00000000-0000-4000-8000-000000000701',
    canvas_id: canvasId,
    node_id: 'n1',
    author_employee_id: '00000000-0000-4000-8000-000000000801',
    author_name: '林分析师',
    body: '请确认 12 月批次价格单位是否已统一为元/吨。',
    resolved: false,
    resolved_at: null,
    resolved_by_employee_id: null,
    resolved_by_name: null,
    can_resolve: true,
    can_delete: true,
    created_at: '2026-12-15T06:00:00Z',
    updated_at: '2026-12-15T06:00:00Z',
    ...overrides,
  }
}

function buildCommentList(items: AnalysisNodeCommentItem[], canComment = true): AnalysisNodeCommentList {
  const counts_by_node: Record<string, number> = {}
  const unresolved_counts_by_node: Record<string, number> = {}
  for (const item of items) {
    counts_by_node[item.node_id] = (counts_by_node[item.node_id] ?? 0) + 1
    if (!item.resolved) {
      unresolved_counts_by_node[item.node_id] = (unresolved_counts_by_node[item.node_id] ?? 0) + 1
    }
  }
  return {
    canvas_id: canvasId,
    items,
    counts_by_node,
    unresolved_counts_by_node,
    can_comment: canComment,
  }
}

function mountPanel(overrides: Partial<NodeCommentsPanelProps> = {}) {
  setupSession()
  const client = createAppQueryClient()
  const onLocateNode = overrides.onLocateNode ?? vi.fn()
  const onRevoked = overrides.onRevoked ?? vi.fn()
  const onCountsChange = overrides.onCountsChange ?? vi.fn()
  const props: NodeCommentsPanelProps = {
    canvasId,
    tenant: tenant.tenant_id,
    plan,
    specs,
    selectedNodeId: 'n1',
    savedNodeIds: new Set(['n1', 'n2']),
    onLocateNode,
    onRevoked,
    onCountsChange,
    ...overrides,
  }
  const view = render(
    <QueryClientProvider client={client}>
      <NodeCommentsPanel {...props} />
    </QueryClientProvider>,
  )
  return { user: userEvent.setup(), onLocateNode, onRevoked, onCountsChange, ...view }
}

describe('NodeCommentsPanel 节点协作评论面板', () => {
  it('未保存画布展示提示文案且不请求接口', () => {
    const requested = vi.fn()
    server.use(
      http.get('*/api/v1/tenant/analysis/canvases/:id/comments', () => {
        requested()
        return HttpResponse.json(buildCommentList([]))
      }),
    )
    mountPanel({ canvasId: undefined })
    expect(screen.getByText('保存画布后即可开启节点协作评论')).toBeVisible()
    expect(requested).not.toHaveBeenCalled()
  })

  it('支持查看、切换范围、发表、标记已解决、重新打开、删除评论与定位节点', async () => {
    let items: AnalysisNodeCommentItem[] = [
      makeComment({
        id: '00000000-0000-4000-8000-000000000711',
        node_id: 'n1',
        body: '源表字段口径待核对',
        resolved: false,
      }),
      makeComment({
        id: '00000000-0000-4000-8000-000000000712',
        node_id: 'n2',
        author_name: '陈审核',
        body: '汇总输出已核验通过',
        resolved: true,
        resolved_at: '2026-12-15T06:30:00Z',
        resolved_by_name: '陈审核',
      }),
    ]

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments`, () =>
        HttpResponse.json(buildCommentList(items)),
      ),
      http.post(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments`, async ({ request }) => {
        const body = (await request.json()) as { node_id: string; body: string }
        const created = makeComment({
          id: '00000000-0000-4000-8000-000000000713',
          node_id: body.node_id,
          body: body.body,
        })
        items = [created, ...items]
        return HttpResponse.json(created)
      }),
      http.patch(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments/:commentId`, async ({ params, request }) => {
        const body = (await request.json()) as { resolved: boolean }
        const id = String(params.commentId)
        items = items.map((c) =>
          c.id === id
            ? {
                ...c,
                resolved: body.resolved,
                resolved_at: body.resolved ? '2026-12-15T07:00:00Z' : null,
                resolved_by_name: body.resolved ? '林分析师' : null,
              }
            : c,
        )
        const updated = items.find((c) => c.id === id)
        if (!updated) throw new Error('评论不存在')
        return HttpResponse.json(updated)
      }),
      http.delete(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments/:commentId`, ({ params }) => {
        const id = String(params.commentId)
        const target = items.find((c) => c.id === id)
        if (!target) throw new Error('评论不存在')
        items = items.filter((c) => c.id !== id)
        return HttpResponse.json({ id, canvas_id: canvasId, node_id: target.node_id })
      }),
    )

    const { user, onLocateNode, onCountsChange } = mountPanel({ selectedNodeId: 'n1' })

    // 默认按当前节点 n1 筛选
    expect(await screen.findByText('源表字段口径待核对')).toBeVisible()
    expect(screen.queryByText('汇总输出已核验通过')).toBeNull()
    await waitFor(() => {
      expect(onCountsChange).toHaveBeenLastCalledWith(expect.objectContaining({ total: 2, unresolved: 1 }))
    })

    // 切到「全部」可看到 n2 评论，并点击跳转定位节点
    await user.click(screen.getByRole('button', { name: /全部/ }))
    expect(await screen.findByText('汇总输出已核验通过')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '节点：价格汇总输出' }))
    expect(onLocateNode).toHaveBeenCalledWith('n2')

    // 取消勾选「显示已解决评论」后仅剩未解决评论
    await user.click(screen.getByRole('checkbox', { name: '显示已解决评论' }))
    expect(screen.queryByText('汇总输出已核验通过')).toBeNull()
    expect(screen.getByText('源表字段口径待核对')).toBeVisible()
    await user.click(screen.getByRole('checkbox', { name: '显示已解决评论' }))

    // 切回当前节点并发表一条新评论
    await user.click(screen.getByRole('button', { name: /当前节点/ }))
    const input = screen.getByRole('textbox', { name: '发表节点评论' })
    await user.type(input, '已核对最新批次价格表')
    await user.click(screen.getByRole('button', { name: '发表评论' }))
    expect(await screen.findByText('已核对最新批次价格表')).toBeVisible()
    expect(input).toHaveValue('')

    // 将 c1 标记为已解决
    const list = screen.getByRole('list', { name: '评论列表' })
    const c1Card = within(list).getByText('源表字段口径待核对').closest('li')
    if (!c1Card) throw new Error('未找到评论卡片 c1')
    await user.click(within(c1Card).getByRole('button', { name: '标记已解决' }))
    await waitFor(() => {
      expect(within(c1Card).getByRole('button', { name: '重新打开' })).toBeVisible()
    })

    // 两步确认删除 c3
    const c3Card = within(list).getByText('已核对最新批次价格表').closest('li')
    if (!c3Card) throw new Error('未找到评论卡片 c3')
    await user.click(within(c3Card).getByRole('button', { name: '删除' }))
    await user.click(within(c3Card).getByRole('button', { name: '确认删除' }))
    await waitFor(() => {
      expect(screen.queryByText('已核对最新批次价格表')).toBeNull()
    })
  })

  it('草稿未保存新增节点与已归档项目均正确阻断发表评论', async () => {
    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments`, () =>
        HttpResponse.json(buildCommentList([makeComment()], false)),
      ),
    )

    // 未保存节点 n3
    const { unmount } = mountPanel({ selectedNodeId: 'n3' })
    expect(await screen.findByText(/为当前草稿新增步骤，正式保存画布后即可发表评论/)).toBeVisible()
    expect(screen.queryByRole('textbox', { name: '发表节点评论' })).toBeNull()
    unmount()

    // 已归档项目（can_comment = false）
    mountPanel({ selectedNodeId: 'n1' })
    expect(await screen.findByText('当前项目已归档，仅支持查看历史评论。')).toBeVisible()
    expect(screen.queryByRole('textbox', { name: '发表节点评论' })).toBeNull()
  })

  it('画布权限被撤销返回 404 时立即触发 onRevoked 清理回调，普通 403 仅就地提示不清缓存', async () => {
    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments`, () =>
        HttpResponse.json(
          { code: 'PERMISSION_DENIED', message: '已归档项目不可变更评论状态', detail: null },
          { status: 403 },
        ),
      ),
    )

    const deniedView = mountPanel({ selectedNodeId: 'n1' })
    expect(await screen.findByRole('alert')).toHaveTextContent('已归档项目不可变更评论状态')
    expect(deniedView.onRevoked).not.toHaveBeenCalled()
    deniedView.unmount()

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${canvasId}/comments`, () =>
        HttpResponse.json({ code: 'NOT_FOUND', message: '画布不可用', detail: null }, { status: 404 }),
      ),
    )

    const { onRevoked } = mountPanel({ selectedNodeId: 'n1' })
    expect(await screen.findByRole('alert')).toHaveTextContent('画布不可用')
    await waitFor(() => {
      expect(onRevoked).toHaveBeenCalledTimes(1)
    })
  })
})
