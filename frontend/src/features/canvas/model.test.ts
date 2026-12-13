import { describe, expect, it } from 'vitest'
import type { CanvasItem, DatasetItem, NodeResult, PythonNode } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { catalogue, specFor } from './schema'
import { applyReviewed, captureBase, difference, isCurrent } from './proposal'
import {
  address,
  ancestors,
  canConnect,
  connect,
  createWorkspace,
  disconnect,
  draftIssues,
  draftOf,
  fingerprint,
  issueMessage,
  locate,
  missingInputs,
  placeNode,
  needsConfirmation,
  savedPythonPending,
  protection,
  removeBranch,
  structure,
  updateNode,
  validateDraft,
  type Draft,
  type Step,
} from './model'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)
const dataset: DatasetItem = {
  id: '42d8d8c6-f8ae-4130-91f9-0e41799841d4',
  name: '指标',
  person_related: false,
  kind: 'external',
  group_by: ['department_name'],
  columns: { department_name: 'dimension', score: 'measure' },
  version: 1,
  filterable: [],
  can_edit: true,
}
const person = { ...dataset, person_related: true }
const ctx = { specs, datasets: [dataset], schema: {} }
const link = (source: string, target: string, sourceHandle = 'output') => ({
  source,
  target,
  sourceHandle,
  targetHandle: 'main',
})
function add(draft: Draft, node: Step, port = 'output') {
  return updateNode(
    draft,
    node,
    'parameter' in node.config && node.config.parameter ? { name: node.config.parameter, kind: 'number' } : undefined,
    link(draft.selected, node.id, port),
  )
}
const root = updateNode(draftOf(), {
  id: 'root',
  type: 'dataset',
  config_version: 1,
  config: { dataset_id: dataset.id },
})
const split = add(root, {
  id: 'split',
  type: 'split',
  config_version: 1,
  config: { column: 'score', parameter: 'minimum' },
})
const aggregate = add(
  split,
  {
    id: 'total',
    type: 'aggregate',
    config_version: 1,
    config: {
      groups: ['department_name'],
      measures: [
        { op: 'sum', column: 'score', alias: 'total' },
        { op: 'count', alias: 'people' },
      ],
    },
  },
  'matched',
)
const python: PythonNode = {
  id: 'script',
  type: 'python',
  config_version: 1,
  config: {
    code_source: 'ai_draft',
    code: 'def compute(df): return {"avg":df["score"].mean()}',
    groups: ['department_name'],
  },
}
const fork = add({ ...aggregate, selected: 'split' }, python, 'unmatched')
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
  python_provenance: {},
  grants: [],
}
const out = { id: 'out', type: 'output', config_version: 1, config: {} } as const

describe('端口图画布', () => {
  it('旧画布的涉人 Python 归约报错说明可用函数和修改方法', () => {
    expect(issueMessage({ code: 'person_reduction_forbidden', field: 'code' })).toBe(
      '涉人 Python 汇总仅支持 mean 和 sum，请移除 median、std 或 var 后重新校验',
    )
  })

  it('提案随第二入口升版或失权失效，不能压入历史', async () => {
    const store = createWorkspace()
    const second = { ...dataset, id: '00000000-0000-4000-b000-000000000002', version: 7 }
    const current = updateNode(root, {
      type: 'dataset',
      config_version: 1,
      id: 'dim',
      config: { dataset_id: second.id },
    })
    store.setState({ draftReady: true, current })
    const editor = { store, specs, datasets: [dataset, second], blocked: false, flush: () => Promise.resolve(null) }
    const base = await captureBase(editor, dataset)
    expect(base.draft.dataset_versions).toEqual({ [dataset.id]: dataset.version, [second.id]: 7 })
    expect(isCurrent(editor, base)).toBe(true)
    for (const datasets of [[dataset], [dataset, { ...second, version: 8 }]]) {
      expect(
        applyReviewed({ ...editor, datasets }, base, {
          state: 'accepted',
          proposal_id: 'p',
          operation_count: 1,
          candidate: current.plan,
        }),
      ).toBe(false)
    }
    expect(store.getState().past).toHaveLength(0)
  })
  it('切换所选节点和端口后仍可应用提案，撤销恢复应用前的选择', async () => {
    const store = createWorkspace()
    store.setState({ draftReady: true, current: split })
    const editor = { store, specs, datasets: [dataset], blocked: false, flush: () => Promise.resolve(null) }
    const base = await captureBase(editor, dataset)
    store.getState().select('root', 'output')
    const before = store.getState().current
    expect(
      applyReviewed(editor, base, {
        state: 'accepted',
        proposal_id: 'proposal',
        operation_count: 2,
        candidate: aggregate.plan,
      }),
    ).toBe(true)
    store.getState().undo()
    expect(store.getState().current).toBe(before)
  })
  it('提案差异不改图，整批只压栈一次，撤销恢复空白且重复事件不生效', async () => {
    const store = createWorkspace()
    store.setState({ draftReady: true })
    const editor = { store, specs, datasets: [dataset], blocked: false, flush: () => Promise.resolve(null) }
    const base = await captureBase(editor, dataset)
    expect(base.initial_version).toBe(dataset.version)
    expect(base.draft.dataset_versions).toEqual({})
    const empty = store.getState().current
    const review = {
      state: 'accepted',
      proposal_id: 'proposal',
      operation_count: 5,
      candidate: aggregate.plan,
    } as const
    const diff = difference(empty.plan, aggregate.plan)
    expect(diff.nodes.size).toBe(3)
    expect(diff.edges.size).toBe(2)
    expect(store.getState().past).toHaveLength(0)
    expect(applyReviewed(editor, base, review)).toBe(true)
    expect(store.getState().past).toEqual([empty])
    expect(applyReviewed(editor, base, review)).toBe(false)
    store.getState().undo()
    expect(store.getState().current).toBe(empty)
    expect(store.getState().proposalId).toBeUndefined()
    expect(applyReviewed(editor, base, review)).toBe(false)
    store.getState().edit(root)
    const fromRoot = await captureBase(editor, dataset)
    store.getState().edit(split)
    expect(applyReviewed(editor, fromRoot, review)).toBe(false)
    expect(store.getState().current).toBe(split)
  })
  it('拖入不继承所选分支，连线前后分别定位缺口和待配置节点，点击则从指定分支添加', () => {
    const spec = specFor(specs, 'filter')
    const from = { ...split, port: 'unmatched' }
    const placed = placeNode(from, spec, { x: 2.3, y: -3.6 })
    expect(placed.plan.edges).toEqual(split.plan.edges)
    expect(locate(placed.plan, placed.selected)).toEqual({ x: 2, y: -4 })
    expect(validateDraft(placed, specs)).toBe('筛选（step_3）请连接「输入」端口')
    const linked = placeNode(from, spec)
    expect(linked.plan.edges.at(-1)).toMatchObject({ source: 'split', source_port: 'unmatched', target: 'step_3' })
    expect(validateDraft(linked, specs)).toBe('筛选（step_3）请双击节点完成配置')
    expect(linked.parameters).toEqual(split.parameters)
  })
  it('静态推导跳过待配置上游时保留真实连线，仍阻断正式保存并保留其他诊断', () => {
    const pending = placeNode({ ...root, port: 'output' }, specFor(specs, 'filter'))
    const output = add(pending, out)
    const partial = add(
      { ...output, selected: pending.selected },
      { id: 'union', type: 'union', config_version: 1, config: {} },
    )
    const plan = connect(partial.plan, link('root', 'union'))
    const required = { node_id: 'out', port: 'main', code: 'required_input' }
    const union = { node_id: 'union', port: 'main', code: 'union_inputs' }
    const other = { node_id: 'union', code: 'union_schema' }
    expect(draftIssues(plan, specs, [required, union, other])).toEqual([
      { node_id: pending.selected, code: 'pending_config' },
      { node_id: 'out', code: 'pending_upstream' },
      { node_id: 'union', code: 'pending_upstream' },
      other,
    ])
    expect(validateDraft({ ...partial, plan }, specs)).toContain('筛选（step_2）请双击节点完成配置')
    expect(draftIssues(partial.plan, specs, [union]).filter((i) => i.node_id === 'union')).toEqual([union])
  })
  it('追加合并至少两条边，关联须连完左右表再配置，空白入口也不能正式保存', () => {
    expect(validateDraft(placeNode(draftOf(), specFor(specs, 'dataset')), specs)).toContain('请双击节点完成配置')
    const from = { ...root, port: 'output' }
    expect(validateDraft(placeNode(from, specFor(specs, 'union')), specs)).toContain('至少需要两个输入')
    expect(validateDraft(placeNode(from, specFor(specs, 'join')), specs)).toContain('请连接「右表」端口')
  })
  it('按声明连接，拒绝错误方向、缺失端口、占用、环与涉人分流', () => {
    expect(validateDraft(fork, specs)).toBeUndefined()
    expect(ancestors(fork.plan, 'script').map((n) => n.id)).toEqual(['root', 'split', 'script'])
    expect(locate(fork.plan, 'script')).not.toEqual(locate(fork.plan, 'total'))
    expect(canConnect(fork.plan, link('script', 'split'), ctx, 'edge_1')).toBe(false)
    expect(canConnect(fork.plan, link('root', 'script'), ctx)).toBe(false)
    expect(canConnect(fork.plan, link('split', 'script', 'main'), ctx, 'edge_3')).toBe(false)
    expect(canConnect(fork.plan, link('split', 'root', 'matched'), ctx)).toBe(false)
    expect(canConnect(fork.plan, link('root', 'split'), { ...ctx, datasets: [person] }, 'edge_1')).toBe(false)
    expect(canConnect(fork.plan, link('root', 'script'), ctx, 'edge_3')).toBe(true)
    const moved = connect(fork.plan, link('root', 'script'), 'edge_3')
    expect(moved.edges).toHaveLength(3)
    expect(ancestors(moved, 'script')).toHaveLength(2)
    const removed = removeBranch({ ...fork, plan: moved, selected: 'split' })
    expect(removed.plan.nodes.map((n) => n.id)).toEqual(['root', 'script'])
    expect(removed.parameters).toEqual([])
    expect(removed.selected).toBe('root')
  })
  it('改接透传节点也不能让涉人明细进入下游排序，或让受保护汇总再次汇总', () => {
    const grouped = add(root, {
      id: 'agg',
      type: 'aggregate',
      config_version: 1,
      config: { groups: person.group_by, measures: [{ op: 'distinct_person', alias: 'people' }] },
    })
    const displayed = add(grouped, out)
    const sorted = add(displayed, { id: 'sort', type: 'sort', config_version: 1, config: { column: 'people' } })
    const secure = { ...ctx, datasets: [person] }
    expect(canConnect(sorted.plan, link('root', 'out'), secure, 'edge_2')).toBe(false)
    expect(canConnect(displayed.plan, link('root', 'out'), secure, 'edge_2')).toBe(true)
    const target = add(grouped, {
      id: 'second',
      type: 'aggregate',
      config_version: 1,
      config: { measures: [{ op: 'count', alias: 'total' }] },
    })
    expect(canConnect(target.plan, link('agg', 'second'), secure, 'edge_2')).toBe(false)
  })
  it('重接同一节点的不同输出会使下游失效，断开和重接各可一步撤销', () => {
    const store = createWorkspace()
    const { edit, undo, redo, open } = store.getState()
    open(item)
    const moved = connect(fork.plan, link('split', 'script', 'matched'), 'edge_3')
    expect(fingerprint(moved, 'script')).not.toEqual(fingerprint(fork.plan, 'script'))
    expect(fingerprint(moved, 'total')).toEqual(fingerprint(fork.plan, 'total'))
    edit({ ...fork, plan: moved })
    const detached = disconnect(moved, 'edge_3')
    edit({ ...fork, plan: detached })
    expect(missingInputs(detached, specs)).toEqual([{ node_id: 'script', port: 'main', code: 'required_input' }])
    undo()
    expect(store.getState().current.plan).toBe(moved)
    undo()
    expect(store.getState().current.plan).toBe(item.definition)
    redo()
    expect(store.getState().current.plan).toBe(moved)
    edit(root)
    expect(store.getState().future).toHaveLength(0)
    open()
    expect(store.getState().past).toHaveLength(0)
    expect(store.getState().current.plan.nodes).toHaveLength(0)
  })
  it('多输入按端口独立编号，删除后重排，保留拥有其他上游的下游', () => {
    const first = add(split, out, 'matched')
    const second = link('root', 'out')
    const target = specFor(specs, 'output')
    const multi = { ...specs, output: { ...target, inputs: target.inputs.map((p) => ({ ...p, multiple: true })) } }
    expect(canConnect(first.plan, second, { ...ctx, specs: multi })).toBe(true)
    const plan = connect(first.plan, second)
    expect(plan.edges.map((e) => e.ordinal)).toEqual([0, 0, 1])
    const removed = removeBranch({ ...first, plan, selected: 'split' })
    expect(removed.plan.edges.map((e) => e.ordinal)).toEqual([0])
    expect(removed.plan.nodes.map((n) => n.id)).toEqual(['root', 'out'])
  })
  it('依端口区分来源，查维列只能作部门标签，禁止直接展示和反接', () => {
    const dim = {
      ...dataset,
      id: '42d8d8c6-f8ae-4130-91f9-0e41799841d5',
      columns: { key: 'dimension', level: 'dimension', score: 'measure' } as const,
      group_by: ['key', 'level'],
    }
    const second = updateNode(root, { type: 'dataset', config_version: 1, id: 'dim', config: { dataset_id: dim.id } })
    const multi = updateNode(second, {
      id: 'pair',
      type: 'lookup',
      config_version: 1,
      config: { left_key: 'department_name', right_key: 'key' },
    })
    const pair = { ...ctx, datasets: [person, dim] }
    const left = { ...link('root', 'pair'), targetHandle: 'left' }
    const right = { ...link('dim', 'pair'), targetHandle: 'right' }
    expect(canConnect(multi.plan, left, pair)).toBe(true)
    expect(canConnect(multi.plan, { ...left, targetHandle: 'right' }, pair)).toBe(false)
    expect(canConnect(multi.plan, right, pair)).toBe(true)
    const plan = connect(connect(multi.plan, right), left)
    expect(missingInputs(plan, specs)[0]?.code).toBe('lookup_needs_protection')
    expect(structure(plan, 'pair', pair.datasets, {}, specs)).toMatchObject({
      personal: true,
      dimensions: ['department_name', 'level', 'right_score'],
      measures: ['score'],
    })
    expect(canConnect(updateNode({ ...multi, plan }, out).plan, link('pair', 'out'), pair)).toBe(false)
    const union = add(second, { id: 'union', type: 'union', config_version: 1, config: {} })
    expect(validateDraft(union, specs)).toContain('至少需要两个输入')
    expect(canConnect(union.plan, link('root', 'union'), pair)).toBe(false)
    expect(canConnect(union.plan, link('root', 'union'), { ...ctx, datasets: [dataset, dim] })).toBe(true)
  })
  it('共享参数仅在最后一次引用移除时删除', () => {
    const other = add(
      { ...split, selected: 'root' },
      { id: 'second', type: 'filter', config_version: 1, config: { column: 'score', parameter: 'minimum' } },
    )
    expect(removeBranch(other).parameters).toEqual(split.parameters)
    expect(removeBranch(split).parameters).toEqual([])
  })
  it('按端口复用列结构，保留涉人来源，代码列由服务端推导', () => {
    expect(structure(fork.plan, 'total', [dataset], {}, specs).measures).toEqual(['total', 'people'])
    expect(structure(fork.plan, 'script', [dataset], {}, specs).columns).toEqual([])
    const result: NodeResult = {
      node_id: 'script',
      port: 'output',
      rows: [],
      columns: { department_name: 'String', avg: 'Float64' },
      dimensions: ['department_name'],
      schema_only: false,
      suppressed: true,
      protected_display: '—',
      small_groups: 2,
      min_group_size: 8,
    }
    expect(
      structure(fork.plan, 'script', [dataset], { [address('script', 'output')]: result }, specs).measures,
    ).toEqual(['avg'])
    expect(protection(result)).toBe('2 个分组人数不足 8，已隐藏')
    expect(
      structure(fork.plan, 'split', [dataset], { [address('split', 'unmatched')]: result }, specs, 'matched').measures,
    ).toEqual(['score'])
    const afterGroup = add(aggregate, python)
    expect(structure(afterGroup.plan, python.id, [dataset], {}, specs).grouped).toBe(false)
    const transformed = add(add(root, python), out)
    expect(structure(transformed.plan, 'out', [dataset], {}, specs).grouped).toBe(false)
    expect(structure(transformed.plan, 'out', [person], {}, specs)).toMatchObject({
      grouped: true,
      personRelated: true,
      personal: false,
    })
    expect(structure(add(root, out).plan, 'out', [person], {}, specs).personal).toBe(true)
  })
  it('未确认草稿和改过代码的草稿不可执行', () => {
    expect(needsConfirmation(python, item)).toBe(true)
    const edited = removeBranch({ ...fork, selected: python.id })
    expect(edited.plan.nodes.some((n) => needsConfirmation(n, item))).toBe(false)
    expect(savedPythonPending(item)).toBe(true)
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
    const handwritten = { ...python, id: 'second', config: { ...python.config, code_source: 'user' as const } }
    expect(needsConfirmation(handwritten, confirmed)).toBe(false)
    expect(needsConfirmation(handwritten)).toBe(false)
    expect(needsConfirmation(python, confirmed)).toBe(false)
    expect(savedPythonPending(confirmed)).toBe(false)
    expect(
      needsConfirmation({ ...python, config: { ...python.config, code: python.config.code + ' ' } }, confirmed),
    ).toBe(true)
  })
  it('拒绝无效字段与重复别名', () => {
    expect(
      validateDraft(
        add(aggregate, {
          type: 'select_rename',
          id: 'names',
          config_version: 1,
          config: { columns: { total: 'same', people: 'same' } },
        }),
      ),
    ).toContain('互不重复')
    expect(
      validateDraft(
        add(aggregate, {
          type: 'post_calc',
          id: 'divide',
          config_version: 1,
          config: { alias: '非法', numerator: 'total', denominator: 'people' },
        }),
      ),
    ).toContain('字段名')
  })
})
