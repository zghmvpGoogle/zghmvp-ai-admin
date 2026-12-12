import { describe, expect, it } from 'vitest'
import type { CanvasItem, DatasetItem, NodeResult } from '@/api/generated/model'
import {
  canConnect,
  createWorkspace,
  draftOf,
  locate,
  needsConfirmation,
  pathTo,
  protection,
  reconnect,
  removeBranch,
  structure,
  updateNode,
  validateDraft,
  type Step,
} from './model'

const dataset: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '指标',
  person_related: true,
  kind: 'external',
  group_by: ['department_name'],
  columns: { department_name: 'dimension', score: 'measure' },
  version: 1,
  filterable: [],
  can_edit: true,
}
const root = updateNode(draftOf(), { id: 'root', type: 'dataset', dataset_id: dataset.id })
const filtered = updateNode(
  root,
  { id: 'threshold', type: 'filter', column: 'score', parameter: 'minimum' },
  { name: 'minimum', kind: 'number' },
)
const aggregate = updateNode(filtered, {
  id: 'total',
  type: 'aggregate',
  groups: ['department_name'],
  measures: [
    { op: 'sum', column: 'score', alias: 'total' },
    { op: 'distinct_person', alias: 'people' },
  ],
})
const python: Step = {
  id: 'script',
  type: 'python',
  code_source: 'ai_draft',
  code: 'def compute(df): return {"avg":df["score"].mean()}',
  groups: ['department_name'],
}
const fork = updateNode({ ...aggregate, selected: 'threshold' }, python)
const item: CanvasItem = {
  id: dataset.id,
  name: '汇总',
  definition: fork.plan,
  parameters: fork.parameters,
  is_recipe: true,
  can_edit: true,
  is_owner: true,
  updated_at: '2026-12-12T00:00:00Z',
  version: 1,
  confirmations: {},
  grants: [],
}

describe('单根分析画布', () => {
  it('任意节点分支、改接和删除保持树形约束，坐标不重叠', () => {
    expect(validateDraft(fork)).toBeUndefined()
    expect(pathTo(fork.plan, 'script').map((n) => n.id)).toEqual(['root', 'threshold', 'script'])
    expect(locate(fork.plan, 'script')).not.toEqual(locate(fork.plan, 'total'))
    expect(canConnect(fork.plan, 'script', 'threshold')).toBe(false)
    expect(canConnect(fork.plan, 'threshold', 'script')).toBe(false)
    expect(canConnect(fork.plan, 'script', 'root')).toBe(false)
    const moved = reconnect(fork.plan, 'root', 'script')
    expect(moved.edges).toHaveLength(3)
    expect(pathTo(moved, 'script')).toHaveLength(2)
    const removed = removeBranch({ ...fork, plan: moved, selected: 'threshold' })
    expect(removed.plan.nodes.map((n) => n.id)).toEqual(['root', 'script'])
    expect(removed.parameters).toEqual([])
    expect(removed.selected).toBe('root')
  })
  it('历史只记录定义，撤销和切换画布清除结果，新编辑清空重做', () => {
    const store = createWorkspace()
    const { edit, undo, redo, open } = store.getState()
    edit(root)
    edit(filtered)
    edit(aggregate)
    undo()
    expect(store.getState().current).toBe(filtered)
    redo()
    expect(store.getState().current).toBe(aggregate)
    undo()
    edit(fork)
    expect(store.getState().future).toHaveLength(0)
    open(item)
    expect(store.getState().past).toHaveLength(0)
    open()
    expect(store.getState().current.plan.nodes).toHaveLength(0)
  })
  it('共享参数的最后一个引用移除时才清理声明', () => {
    const other = updateNode(
      { ...filtered, selected: 'root' },
      { id: 'second', type: 'filter', column: 'score', parameter: 'minimum' },
      { name: 'minimum', kind: 'number' },
    )
    expect(removeBranch(other).parameters).toEqual(filtered.parameters)
    expect(removeBranch(filtered).parameters).toEqual([])
  })
  it('按祖先链判断涉人状态，代码列必须以服务端推导为准', () => {
    expect(structure(fork.plan, 'threshold', dataset, {}).personal).toBe(true)
    expect(structure(fork.plan, 'total', dataset, {}).measures).toEqual(['total', 'people'])
    expect(structure(fork.plan, 'script', dataset, {}).columns).toEqual([])
    const result: NodeResult = {
      node_id: 'script',
      rows: [],
      columns: { department_name: 'String', avg: 'Float64' },
      dimensions: ['department_name'],
      schema_only: false,
      suppressed: true,
      protected_display: '—',
      small_groups: 2,
      min_group_size: 8,
    }
    expect(structure(fork.plan, 'script', dataset, { script: result }).measures).toEqual(['avg'])
    expect(protection(result)).toBe('2 个分组人数不足 8，已隐藏')
  })
  it('输出只继承自身分支的汇总状态，非涉人 Python 逐行变换仍是明细', () => {
    const source = { ...dataset, person_related: false }
    const output = { id: 'out', type: 'output' } as const
    const raw = updateNode({ ...fork, selected: 'root' }, output)
    const transformed = updateNode(fork, output)
    const grouped = updateNode(aggregate, output)
    expect(structure(raw.plan, 'out', source, {}).grouped).toBe(false)
    expect(structure(transformed.plan, 'out', source, {}).grouped).toBe(false)
    expect(structure(grouped.plan, 'out', source, {}).grouped).toBe(true)
    expect(structure(transformed.plan, 'out', dataset, {}).grouped).toBe(true)
  })
  it('未确认草稿和改过代码的草稿不可执行', () => {
    expect(needsConfirmation(python, item)).toBe(true)
    const confirmed = {
      ...item,
      confirmations: {
        script: {
          version: 1,
          confirmed_at: item.updated_at,
          confirmed_by: item.id,
          confirmed_code_sha256: 'a'.repeat(64),
        },
      },
    }
    expect(needsConfirmation(python, confirmed)).toBe(false)
    expect(needsConfirmation({ ...python, code: python.code + ' ' }, confirmed)).toBe(true)
  })
  it('拒绝无效字段与重复别名', () => {
    const invalid = updateNode(aggregate, {
      type: 'select_rename',
      id: 'names',
      columns: { total: 'same', people: 'same' },
    })
    expect(validateDraft(invalid)).toContain('互不重复')
    expect(
      validateDraft(
        updateNode(aggregate, {
          type: 'post_calc',
          id: 'divide',
          alias: '非法',
          numerator: 'total',
          denominator: 'people',
        }),
      ),
    ).toContain('字段名')
  })
})
