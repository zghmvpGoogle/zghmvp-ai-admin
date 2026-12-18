import { StrictMode } from 'react'
import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ErrorCode, type CanvasItem, type DraftContent, type Plan } from '@/api/generated/model'
import {
  deriveAnalysisSchema,
  discardAnalysisDraft,
  getAnalysisCanvas,
  getAnalysisDraft,
  saveAnalysisDraft,
  validateAnalysisDraft,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import { sessionStore } from '@/stores/session-store'
import { contentOf, createDraftSession, draftContentKey, useDraftSession } from './drafts'
import { createWorkspace } from './model'

vi.mock('@/api/generated/react-query/analysis/analysis', () => ({
  getAnalysisCanvas: vi.fn(),
  getAnalysisDraft: vi.fn(),
  saveAnalysisDraft: vi.fn(),
  discardAnalysisDraft: vi.fn(),
  deriveAnalysisSchema: vi.fn(),
  validateAnalysisDraft: vi.fn(),
}))

const plan: Plan = {
  nodes: [
    { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: '00000000-0000-4000-b000-000000000001' } },
  ],
  schema_version: 2,
  edges: [],
}
const first = '00000000-0000-4000-b000-000000000001'
const draft = contentOf({ plan, selected: 'root', parameters: [] }, { [first]: 1 })
function response(content: DraftContent | null, revision: string | null, conflict = false) {
  return {
    status: 200 as const,
    headers: new Headers(),
    data: { draft: content, revision, conflict, unavailable: false },
  }
}

describe('工作副本', () => {
  it('只提交全部已选入口的版本，切换选中节点不会丢失第二个来源', () => {
    const second = '00000000-0000-4000-b000-000000000002'
    const two: Plan = {
      ...plan,
      nodes: [...plan.nodes, { id: 'other', type: 'dataset', config_version: 1, config: { dataset_id: second } }],
    }
    const current = { plan: two, selected: 'root', parameters: [] }
    const versions = { [first]: 1, [second]: 7 }
    expect(contentOf(current, { ...versions, unused: 2 }).dataset_versions).toEqual(versions)
    expect(contentOf({ ...current, selected: 'other' }, versions).dataset_versions).toEqual(versions)
    expect(() => contentOf(current, { [first]: 1 })).toThrow('不可用')
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.clearAllMocks()
  })
  it('防抖只写最后一次修改，丢弃时取消尚未发送的写入', async () => {
    vi.useFakeTimers()
    const session = createDraftSession(createWorkspace())
    vi.mocked(saveAnalysisDraft).mockResolvedValueOnce(response(draft, 'last'))
    session.schedule(draft, plan)
    await vi.advanceTimersByTimeAsync(400)
    const next = { ...plan, positions: { root: { x: 1, y: 1 } } }
    session.schedule({ ...draft, definition: { ...draft.definition, positions: next.positions } }, next)
    await vi.advanceTimersByTimeAsync(599)
    expect(saveAnalysisDraft).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(saveAnalysisDraft).toHaveBeenCalledTimes(1)
    expect(saveAnalysisDraft).toHaveBeenCalledWith({
      ...draft,
      definition: { ...draft.definition, positions: next.positions },
      revision: null,
    })
    session.schedule(draft, plan)
    await session.discard()
    await vi.advanceTimersByTimeAsync(600)
    expect(saveAnalysisDraft).toHaveBeenCalledTimes(1)
    expect(discardAnalysisDraft).toHaveBeenCalledWith({ canvas_id: undefined, revision: 'last' })
  })
  it('正式保存前立即发送待写修改，按顺序读取最新修订并清除指定版本', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(null, null))
    vi.mocked(saveAnalysisDraft)
      .mockResolvedValueOnce(response(draft, 'first'))
      .mockResolvedValueOnce(response(draft, 'second'))
    await session.open()
    const next = { ...plan, positions: { root: { x: 1, y: 1 } } }
    session.schedule(draft, plan)
    const first = session.flush()
    session.schedule({ ...draft, definition: { ...draft.definition, positions: next.positions } }, next)
    expect(await session.flush()).toBe('second')
    await first
    expect(vi.mocked(saveAnalysisDraft).mock.calls.map(([p]) => p.revision)).toEqual([null, 'first'])
    await session.discard()
    expect(discardAnalysisDraft).toHaveBeenCalledWith({ canvas_id: undefined, revision: 'second' })
    expect(store.getState().current.plan.nodes).toEqual([])
  })
  it('保留未完成节点并显式报告基准冲突，不恢复结果和运行参数', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    const unfinished = {
      ...draft,
      definition: {
        ...draft.definition,
        nodes: [...draft.definition.nodes, { id: 'sql', type: 'sql', config_version: 1, config: { sql: '' } }],
      },
    }
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(unfinished, 'v1', true))
    await session.open()
    expect(store.getState()).toMatchObject({
      current: { plan: unfinished.definition, selected: 'sql' },
      conflict: true,
      results: {},
      schema: {},
    })
  })
  it('防抖期间切换租户，离开页面时不得向新租户提交旧草稿', async () => {
    const session = createDraftSession(createWorkspace())
    session.schedule(draft, plan)
    sessionStore.getState().bumpSessionVersion()
    session.sendPending()
    await expect(session.flush()).rejects.toThrow('请先解决个人草稿同步问题')
    expect(saveAnalysisDraft).not.toHaveBeenCalled()
  })
  it('写入失败时阻止正式保存', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    vi.mocked(saveAnalysisDraft).mockRejectedValueOnce(new Error('连接失败'))
    session.schedule(draft, plan)
    await expect(session.flush()).rejects.toThrow('请先解决个人草稿同步问题')
    expect(store.getState().draftError).toBe('连接失败')
    expect(store.getState().draftStatus).toBe('')
  })

  it('去重键覆盖完整 DraftContent，写入失败不误报已保存，409 标记冲突态', async () => {
    vi.useFakeTimers()
    const keyBase = draftContentKey(draft)
    expect(draftContentKey({ ...draft, version: 2 })).not.toBe(keyBase)
    expect(draftContentKey({ ...draft, parameters: [{ name: 'p', kind: 'number' }] })).not.toBe(keyBase)
    expect(draftContentKey({ ...draft, dataset_versions: { [first]: 2 } })).not.toBe(keyBase)
    expect(draftContentKey(null, 'canvas-1')).not.toBe(draftContentKey(null, 'canvas-2'))

    const store = createWorkspace()
    store.setState({ current: { plan, parameters: [], selected: 'root' } })
    const session = createDraftSession(store)
    vi.mocked(saveAnalysisDraft).mockRejectedValueOnce(
      new ApiError(409, { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: '版本冲突' }),
    )
    session.schedule(draft, plan)
    await vi.advanceTimersByTimeAsync(600)
    expect(store.getState().draftConflictError).toBe(true)
    expect(store.getState().draftStatus).toBe('')
    expect(store.getState().draftError).toContain('重新打开或丢弃')
  })

  it('preserveOfficial 保留正式版运行态与已有草稿修订号，恢复草稿和后续编辑不产生 409', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    const savedCanvas: CanvasItem = {
      id: 'canvas-1',
      name: '正式画布',
      definition: plan,
      parameters: [],
      is_recipe: false,
      can_edit: true,
      is_owner: true,
      updated_at: '2026-12-12T00:00:00Z',
      version: 1,
      confirmations: {},
      python_provenance: {},
      share_count: 0,
    }
    const editedPlan: Plan = { ...plan, positions: { root: { x: 40, y: 20 } } }
    const existingDraft: DraftContent = contentOf(
      { plan: editedPlan, parameters: [], selected: '' },
      { [first]: 1 },
      savedCanvas,
    )
    vi.mocked(getAnalysisCanvas).mockResolvedValueOnce({
      status: 200,
      headers: new Headers(),
      data: savedCanvas,
    })
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(existingDraft, 'rev-existing'))
    vi.mocked(saveAnalysisDraft).mockResolvedValueOnce(response(existingDraft, 'rev-next'))

    await session.load(savedCanvas.id, false, true, undefined, { preserveOfficial: true })
    expect(store.getState().current.plan).toEqual(plan)
    expect(store.getState().pendingDraft?.revision).toBe('rev-existing')
    expect(store.getState().draftStatus).toContain('检测到未恢复的个人草稿')

    // 若用户直接编辑正式版，写入草稿必须携带已获取的 rev-existing，不会以 null 触发 409。
    session.schedule(
      contentOf(
        { plan: { ...plan, positions: { root: { x: 80, y: 30 } } }, parameters: [], selected: '' },
        { [first]: 1 },
        savedCanvas,
      ),
      plan,
    )
    expect(await session.flush()).toBe('rev-next')
    expect(vi.mocked(saveAnalysisDraft).mock.calls[0]?.[0].revision).toBe('rev-existing')

    // 若选择恢复草稿，则切换到 pendingDraft 内容。
    vi.mocked(getAnalysisCanvas).mockResolvedValueOnce({
      status: 200,
      headers: new Headers(),
      data: savedCanvas,
    })
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(existingDraft, 'rev-2'))
    await session.load(savedCanvas.id, false, true, undefined, { preserveOfficial: true })
    session.restorePendingDraft()
    expect(store.getState().current.plan).toEqual(editedPlan)
    expect(store.getState().pendingDraft).toBeUndefined()
    expect(store.getState().draftStatus).toBe('已恢复个人草稿')
  })

  it('损坏草稿进入 draftCorrupted 且保留 revision 以便丢弃，快速连续切换时旧响应不覆盖新画布', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    const cyclicDraft: DraftContent = {
      definition: {
        schema_version: 2,
        nodes: [
          { id: 'a', type: 'output', config_version: 1, config: {} },
          { id: 'b', type: 'output', config_version: 1, config: {} },
        ],
        edges: [
          { id: 'e1', source: 'a', target: 'b', source_port: 'output', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'b', target: 'a', source_port: 'output', target_port: 'main', ordinal: 0 },
        ],
      },
      dataset_versions: {},
    }
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(cyclicDraft, 'rev-bad'))
    await session.open()
    expect(store.getState().draftCorrupted).toContain('循环连线')
    await session.discard()
    expect(discardAnalysisDraft).toHaveBeenCalledWith({ canvas_id: undefined, revision: 'rev-bad' })
    expect(store.getState().draftCorrupted).toBe('')

    // 快速连续切换 canvasA -> canvasB，A 迟到响应不得覆盖 B。
    let resolveA!: (value: { status: 200; headers: Headers; data: CanvasItem }) => void
    const pendingA = new Promise<{ status: 200; headers: Headers; data: CanvasItem }>((r) => {
      resolveA = r
    })
    const makeItem = (id: string, name: string): CanvasItem => ({
      id,
      name,
      definition: plan,
      parameters: [],
      is_recipe: false,
      can_edit: true,
      is_owner: true,
      updated_at: '2026-12-12T00:00:00Z',
      version: 1,
      confirmations: {},
      python_provenance: {},
      share_count: 0,
    })
    vi.mocked(getAnalysisCanvas)
      .mockReturnValueOnce(pendingA)
      .mockResolvedValueOnce({ status: 200, headers: new Headers(), data: makeItem('canvas-b', '画布B') })
    vi.mocked(getAnalysisDraft).mockResolvedValue(response(null, null))

    const loadA = session.load('canvas-a').catch(() => undefined)
    const loadB = session.load('canvas-b')
    await loadB
    resolveA({ status: 200, headers: new Headers(), data: makeItem('canvas-a', '画布A') })
    await loadA
    expect(store.getState().saved?.id).toBe('canvas-b')
  })

  it('useDraftSession 仅在数据集版本真实变化时清理结果并触发 onVersionsChanged', async () => {
    const store = createWorkspace()
    vi.mocked(getAnalysisDraft).mockResolvedValue(response(null, null))
    vi.mocked(validateAnalysisDraft).mockResolvedValue({
      status: 200,
      headers: new Headers(),
      data: { nodes: [], issues: [], sql_pending: [] },
    })
    vi.mocked(deriveAnalysisSchema).mockResolvedValue({
      status: 200,
      headers: new Headers(),
      data: { nodes: [] },
    })
    const onVersionsChanged = vi.fn()
    const sampleResult = {
      node_id: 'root',
      port: 'output',
      columns: { a: 'String' },
      dimensions: ['a'],
      rows: [{ a: '1' }],
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
    }
    const initialProps: { versions: Record<string, number> | undefined } = { versions: { [first]: 1 } }
    const { rerender } = renderHook(
      ({ versions }) =>
        useDraftSession(store, true, true, versions, false, true, vi.fn(), undefined, { onVersionsChanged }),
      { initialProps },
    )
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(store.getState().draftReady).toBe(true)
    store.setState({ results: { 'root:output': sampleResult } })

    // 相同版本对象重新引用（模拟 refetch 无版本变化）不得清理结果
    rerender({ versions: { [first]: 1 } })
    expect(onVersionsChanged).not.toHaveBeenCalled()
    expect(store.getState().results['root:output']).toBeDefined()

    // 版本号真实升级后触发 onVersionsChanged 并清理旧结果
    rerender({ versions: { [first]: 2 } })
    expect(onVersionsChanged).toHaveBeenCalledTimes(1)
    expect(store.getState().results).toEqual({})

    // 撤销读权后 versions 变为 undefined，必须触发 onVersionsChanged 并清空旧结果
    store.setState({ results: { 'root:output': sampleResult } })
    rerender({ versions: undefined })
    expect(onVersionsChanged).toHaveBeenCalledTimes(2)
    expect(store.getState().results).toEqual({})

    // 切入无数据库依赖（空版本对象）再回到已授权版本，不误报版本更新
    rerender({ versions: {} })
    rerender({ versions: { [first]: 2 } })
    expect(onVersionsChanged).toHaveBeenCalledTimes(2)
  })

  it('useDraftSession 在 React StrictMode 双重挂载下正常完成初始化且不卡死在 draftReady=false', async () => {
    const store = createWorkspace()
    vi.mocked(getAnalysisDraft).mockImplementation(async (_params, options) => {
      await Promise.resolve()
      options?.signal?.throwIfAborted()
      return response(null, null)
    })
    renderHook(() => useDraftSession(store, true, true, { [first]: 1 }, false, true, vi.fn(), undefined), {
      wrapper: StrictMode,
    })
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(store.getState().draftReady).toBe(true)
    expect(store.getState().draftError).toBe('')
  })

  it('已保存画布恢复旧个人草稿或点击恢复待恢复个人草稿时进入私有隔离态，无个人草稿时保持自动协同', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    const savedCanvas: CanvasItem = {
      id: '00000000-0000-4000-b000-000000000099',
      name: '共享分析画布',
      version: 2,
      is_recipe: false,
      definition: plan,
      parameters: [],
      python_provenance: {},
      confirmations: {},
      is_owner: true,
      can_edit: true,
      can_run: true,
      can_export: true,
      updated_at: '2026-01-01T00:00:00Z',
    }
    const dirtyPersonalDraft: DraftContent = {
      canvas_id: savedCanvas.id,
      version: savedCanvas.version,
      definition: {
        schema_version: 2,
        nodes: [
          {
            id: 'root',
            type: 'dataset',
            config_version: 1,
            label: '我的私有草稿修改',
            config: { dataset_id: first },
          },
        ],
        edges: [],
      },
      parameters: [],
      dataset_versions: { [first]: 1 },
    }

    // 1. 打开有未共享个人草稿的已保存画布 -> 自动进入 privateDraftIsolated=true，防止未经确认自动广播给协作者
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(dirtyPersonalDraft, 'rev-private-1'))
    await session.open(savedCanvas)
    expect(store.getState().privateDraftIsolated).toBe(true)
    expect(store.getState().current.plan.nodes[0]?.label).toBe('我的私有草稿修改')

    // 2. 保留正式版打开（preserveOfficial）-> 无私有草稿激活时保持自动协同（privateDraftIsolated=false）
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(dirtyPersonalDraft, 'rev-private-2'))
    await session.open(savedCanvas, false, true, undefined, { preserveOfficial: true })
    expect(store.getState().privateDraftIsolated).toBe(false)
    expect(store.getState().pendingDraft?.draft).toEqual(dirtyPersonalDraft)

    // 3. 用户点击恢复待恢复个人草稿 -> 立即切入 privateDraftIsolated=true（暂停实时协同待用户明确选择共享）
    session.restorePendingDraft()
    expect(store.getState().privateDraftIsolated).toBe(true)
    expect(store.getState().current.plan.nodes[0]?.label).toBe('我的私有草稿修改')

    // 4. 打开无个人草稿的已保存画布 -> privateDraftIsolated=false，直接自动加入实时协同
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(null, null))
    await session.open(savedCanvas)
    expect(store.getState().privateDraftIsolated).toBe(false)
  })
})
