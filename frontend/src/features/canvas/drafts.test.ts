import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DraftContent, Plan } from '@/api/generated/model'
import {
  discardAnalysisDraft,
  getAnalysisDraft,
  saveAnalysisDraft,
} from '@/api/generated/react-query/analysis/analysis'
import { sessionStore } from '@/stores/session-store'
import { contentOf, createDraftSession } from './drafts'
import { createWorkspace } from './model'

vi.mock('@/api/generated/react-query/analysis/analysis', () => ({
  getAnalysisDraft: vi.fn(),
  saveAnalysisDraft: vi.fn(),
  discardAnalysisDraft: vi.fn(),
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
  })
})
