import { describe, expect, it, vi } from 'vitest'
import type { DraftContent, Plan } from '@/api/generated/model'
import {
  discardAnalysisDraft,
  getAnalysisDraft,
  saveAnalysisDraft,
} from '@/api/generated/react-query/analysis/analysis'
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
const draft = contentOf({ plan, selected: 'root', parameters: [] }, 1)
function response(content: DraftContent | null, revision: string | null, conflict = false) {
  return { status: 200 as const, headers: new Headers(), data: { draft: content, revision, conflict } }
}

describe('工作副本', () => {
  it('串行提交两次改动，读取最新修订并清除指定版本', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    vi.mocked(getAnalysisDraft).mockResolvedValueOnce(response(null, null))
    vi.mocked(saveAnalysisDraft)
      .mockResolvedValueOnce(response(draft, 'first'))
      .mockResolvedValueOnce(response(draft, 'second'))
    await session.open()
    const next = { ...plan, positions: { root: { x: 1, y: 1 } } }
    const first = session.enqueue(draft, plan)
    const second = session.enqueue({ ...draft, definition: { ...draft.definition, positions: next.positions } }, next)
    expect(await session.flush()).toBe('second')
    await Promise.all([first, second])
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
  it('写入失败时阻止正式保存', async () => {
    const store = createWorkspace()
    const session = createDraftSession(store)
    vi.mocked(saveAnalysisDraft).mockRejectedValueOnce(new Error('连接失败'))
    await session.enqueue(draft, plan)
    await expect(session.flush()).rejects.toThrow('请先解决个人草稿同步问题')
    expect(store.getState().draftError).toBe('连接失败')
  })
})
