import { describe, expect, it } from 'vitest'
import type { CanvasItem, DatasetItem, NodeResult, PythonNode } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { catalogue, specFor } from './schema'
import { applyReviewed, captureBase, difference, isCurrent } from './proposal'
import {
  address,
  affectedByRemoveBranch,
  alignNodes,
  ancestors,
  canConnect,
  canConnectReason,
  codeLineage,
  connect,
  createWorkspace,
  disconnect,
  distributeNodes,
  draftIssues,
  draftOf,
  duplicateNodes,
  fingerprint,
  formatAnalysisActionError,
  insertNodeOnEdge,
  inspectPlanIntegrity,
  isDatabaseInput,
  isDraftDirty,
  isDraftEqual,
  isSource,
  issueMessage,
  locate,
  missingInputs,
  needsConfirmation,
  nodeDisplayName,
  placeNode,
  protection,
  removeBranch,
  removeNodeOnly,
  removeNodes,
  runPorts,
  savedPythonPending,
  structure,
  updateNode,
  validateDraft,
  type Draft,
  type Step,
} from './model'
import { databaseInput, iconFor, normalizeCategory } from './schema'
import { ApiError, StaleSessionResponseError } from '@/lib/api-client'
import { ErrorCode } from '@/api/generated/model'
import { Box } from 'lucide-react'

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
  share_count: 0,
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
    expect(validateDraft(placed, specs)).toBe('筛选 1：请连接「输入」端口')
    const linked = placeNode(from, spec)
    expect(linked.plan.edges.at(-1)).toMatchObject({ source: 'split', source_port: 'unmatched', target: 'step_3' })
    expect(validateDraft(linked, specs)).toBe('筛选 1：请双击节点完成配置')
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
    expect(validateDraft({ ...partial, plan }, specs)).toContain('筛选 1：请双击节点完成配置')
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
          config: { alias: '非法;列', numerator: 'total', denominator: 'people' },
        }),
      ),
    ).toContain('字段名')
  })
  it('canonical dirty 比较忽略键序和空 positions，并纳入参数变化', () => {
    const reorderedPlan = {
      edges: [...fork.plan.edges],
      nodes: fork.plan.nodes.map((n) => ({
        config: { ...n.config },
        config_version: n.config_version,
        type: n.type,
        id: n.id,
      })),
      schema_version: 2 as const,
      positions: {},
    } as Draft['plan']
    const savedWithoutPositions: CanvasItem = {
      ...item,
      definition: { ...fork.plan, positions: undefined },
      parameters: [
        { name: 'minimum', kind: 'number' },
        { name: 'alpha', kind: 'dimension' },
      ],
    }
    expect(
      isDraftDirty(
        {
          plan: reorderedPlan,
          parameters: [
            { name: 'alpha', kind: 'dimension' },
            { name: 'minimum', kind: 'number' },
          ],
        },
        savedWithoutPositions,
      ),
    ).toBe(false)
    expect(
      isDraftDirty(
        {
          plan: reorderedPlan,
          parameters: [{ name: 'minimum', kind: 'dimension' }],
        },
        savedWithoutPositions,
      ),
    ).toBe(true)
    expect(
      isDraftEqual(
        { plan: { ...root.plan, positions: undefined }, parameters: [] },
        { plan: { ...root.plan, positions: {} }, parameters: [] },
      ),
    ).toBe(true)
  })
  it('inspectPlanIntegrity 检测未知节点、环路、悬空连线和重复节点', () => {
    expect(inspectPlanIntegrity(null, specs)[0]?.kind).toBe('invalid_structure')
    expect(
      inspectPlanIntegrity(
        {
          schema_version: 2,
          nodes: [{ id: 'x', type: 'mystery_node', config_version: 1, config: {} }],
          edges: [],
        },
        specs,
      )[0]?.kind,
    ).toBe('unknown_node')
    expect(
      inspectPlanIntegrity(
        {
          schema_version: 2,
          nodes: [root.plan.nodes[0], root.plan.nodes[0]],
          edges: [],
        },
        specs,
      )[0]?.kind,
    ).toBe('duplicate_node')
    expect(
      inspectPlanIntegrity(
        {
          schema_version: 2,
          nodes: [...root.plan.nodes],
          edges: [
            { id: 'e1', source: 'root', target: 'ghost', source_port: 'output', target_port: 'main', ordinal: 0 },
          ],
        },
        specs,
      )[0]?.kind,
    ).toBe('dangling_edge')
    expect(
      inspectPlanIntegrity(
        {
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
        specs,
      )[0]?.kind,
    ).toBe('cycle')
  })
  it('codeLineage 纳入 parameters 声明并忽略旁支与坐标变化', () => {
    const base = codeLineage(fork.plan, [{ name: 'minimum', kind: 'number' }], 'script')
    const paramChanged = codeLineage(fork.plan, [{ name: 'minimum', kind: 'dimension' }], 'script')
    const moved = codeLineage(
      { ...fork.plan, positions: { script: { x: 999, y: 123 } } },
      [{ name: 'minimum', kind: 'number' }],
      'script',
    )
    expect(paramChanged).not.toBe(base)
    expect(moved).toBe(base)
  })
  it('affectedByRemoveBranch 列出受影响下游，removeNodeOnly 仅删当前节点并保留下游为待连线', () => {
    const affected = affectedByRemoveBranch(fork.plan, 'split')
    expect(affected.map((n) => n.id)).toEqual(['split', 'total', 'script'])
    const only = removeNodeOnly({ ...fork, selected: 'split' })
    expect(only.plan.nodes.map((n) => n.id)).toEqual(['root', 'total', 'script'])
    expect(only.plan.edges).toEqual([])
    expect(missingInputs(only.plan, specs).map((i) => i.node_id)).toEqual(['total', 'script'])
  })
  it('formatAnalysisActionError 优先显示本次 ApiError，不被旧问题遮蔽，且不拦截全局处理错误', () => {
    const busyError = new ApiError(429, { code: ErrorCode.ANALYSIS_USER_BUSY, message: 'busy' })
    expect(formatAnalysisActionError(busyError, fork.plan, specs)).toContain('并发运行名额已满')
    const issueError = new ApiError(422, {
      code: ErrorCode.VALIDATION_FAILED,
      message: 'failed',
      detail: { issues: [{ code: 'required_input', node_id: 'split', port: 'main' }] },
    })
    expect(formatAnalysisActionError(issueError, fork.plan, specs)).toBe('条件分流 1：请连接「输入」端口')
    expect(formatAnalysisActionError(new StaleSessionResponseError(1, 2), fork.plan, specs)).toBeUndefined()
  })
  it('运行失败或取消只清理本次运行涉及的端口，不污染无关节点结果', () => {
    const store = createWorkspace()
    store.getState().edit(fork)
    const allPorts = runPorts(fork.plan, ctx)
    const sample = (node_id: string, port = 'output'): NodeResult => ({
      node_id,
      port,
      columns: { score: 'Float64' },
      dimensions: [],
      rows: [{ score: 1 }],
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
    })
    store.getState().beginRun('r1', allPorts, false)
    store.getState().finishRun(
      {
        run_id: 'r1',
        state: 'succeeded',
        nodes: fork.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded', duration_ms: 1 })),
      },
      [sample('root'), sample('split', 'matched'), sample('split', 'unmatched'), sample('total'), sample('script')],
    )
    // 第二次仅预览 total 分支并失败，script 的结果必须保持不变。
    const branchPorts = runPorts(fork.plan, ctx, 'total', 'output')
    store.getState().beginRun('r2', branchPorts, true)
    store.getState().stopRun('r2', 'failed')
    expect(store.getState().results['total:output']).toBeUndefined()
    expect(store.getState().results['script:output']?.rows).toEqual([{ score: 1 }])
    expect(store.getState().results['split:unmatched']?.rows).toEqual([{ score: 1 }])
  })
  it('端口运行参数快照仅在成功时绑定，失败/取消/编辑/清空/切画布均可靠失效且互不污染', () => {
    const store = createWorkspace()
    store.getState().edit(fork)
    const allPorts = runPorts(fork.plan, ctx)
    const sample = (node_id: string, port = 'output'): NodeResult => ({
      node_id,
      port,
      columns: { score: 'Float64' },
      dimensions: [],
      rows: [{ score: 1 }],
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
    })

    // 1. 全图以 华东 运行成功：全部端口各自绑定 华东 快照
    store.getState().beginRun('r1', allPorts, false, {
      canvasId: 'c-1',
      canvasVersion: 2,
      parameters: { region: '华东' },
    })
    // 运行中 mergePort 不应提前提交成功快照
    store.getState().mergePort('r1', sample('total'))
    expect(store.getState().portRuns['total:output']).toBeUndefined()

    store.getState().finishRun(
      {
        run_id: 'r1',
        state: 'succeeded',
        nodes: fork.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded', duration_ms: 1 })),
      },
      [sample('root'), sample('split', 'matched'), sample('split', 'unmatched'), sample('total'), sample('script')],
    )
    expect(store.getState().portRuns['total:output']?.parameters).toEqual({ region: '华东' })
    expect(store.getState().portRuns['script:output']?.parameters).toEqual({ region: '华东' })

    // 2. 仅预览 total 分支（华南）并成功：total 绑定 华南，script 仍绑定 华东
    const totalPorts = runPorts(fork.plan, ctx, 'total', 'output')
    store.getState().beginRun('r2', totalPorts, false, {
      canvasId: 'c-1',
      canvasVersion: 2,
      parameters: { region: '华南' },
    })
    store.getState().finishRun(
      {
        run_id: 'r2',
        state: 'succeeded',
        nodes: [{ node_id: 'total', state: 'succeeded', duration_ms: 1 }],
      },
      [sample('root'), sample('split', 'matched'), sample('total')],
    )
    expect(store.getState().portRuns['total:output']?.parameters).toEqual({ region: '华南' })
    expect(store.getState().portRuns['script:output']?.parameters).toEqual({ region: '华东' })

    // 3. 预览 total 分支（西北）失败与取消：total 快照清空，绝不写入 西北，script 仍保留 华东
    store.getState().beginRun('r3', totalPorts, false, {
      canvasId: 'c-1',
      canvasVersion: 2,
      parameters: { region: '西北' },
    })
    store.getState().stopRun('r3', 'failed')
    expect(store.getState().portRuns['total:output']).toBeUndefined()
    expect(store.getState().portRuns['script:output']?.parameters).toEqual({ region: '华东' })

    store.getState().beginRun('r4', totalPorts, false, {
      canvasId: 'c-1',
      canvasVersion: 2,
      parameters: { region: '西南' },
    })
    store.getState().stopRun('r4', 'cancelled')
    expect(store.getState().portRuns['total:output']).toBeUndefined()
    expect(store.getState().portRuns['script:output']?.parameters).toEqual({ region: '华东' })

    // 4. 切换画布 open() 彻底清空所有端口快照
    store.getState().open(undefined)
    expect(store.getState().portRuns).toEqual({})
  })
  it('database_input 纳入 source 和校验流程，未知图标回退到安全默认图标', () => {
    const dbDraft = placeNode(draftOf(), specFor(specs, databaseInput))
    const dbNode = dbDraft.plan.nodes[0]
    expect(dbNode && isDatabaseInput(dbNode)).toBe(true)
    expect(dbNode && isSource(dbNode)).toBe(true)
    expect(missingInputs(dbDraft.plan, specs)[0]?.code).toBe('pending_database_input')
    expect(validateDraft(dbDraft, specs)).toContain('数据库外表')
    expect(nodeDisplayName(dbDraft.plan, 'root', specs)).toBe('数据库外表 1')
    expect(iconFor('totally_unknown_icon')).toBe(Box)
    expect(normalizeCategory('整理数据')).toBe('变换')
    expect(normalizeCategory('展示')).toBe('输出与展示')
  })

  it('自定义节点别名优先显示、不影响血缘，并支持非法连线原因、中点插节点、安全复制粘贴、对齐分布与合并撤销', () => {
    const deptDs: DatasetItem = {
      id: '00000000-0000-4000-8000-000000000901',
      name: '部门表',
      kind: 'departments',
      version: 1,
      columns: { name: 'dimension', score: 'measure' },
      group_by: ['name'],
      filterable: ['name', 'score'],
      person_related: false,
      can_edit: true,
    }
    const personDs: DatasetItem = {
      id: '00000000-0000-4000-8000-000000000902',
      name: '员工表',
      kind: 'employees',
      version: 1,
      columns: { department_name: 'dimension' },
      group_by: ['department_name'],
      filterable: [],
      person_related: true,
      can_edit: true,
    }
    const ctx = { specs, datasets: [deptDs, personDs], schema: {} }

    const baseDraft: Draft = {
      selected: 'out',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, label: '华东入口', config: { dataset_id: deptDs.id } },
          { id: 'out', type: 'output', config_version: 1, config: { display: 'table' } },
        ],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'out', target_port: 'main', ordinal: 0 }],
        positions: { root: { x: 0, y: 0 }, out: { x: 400, y: 100 } },
      },
    }
    expect(nodeDisplayName(baseDraft.plan, 'root', specs)).toBe('华东入口')
    expect(nodeDisplayName(baseDraft.plan, 'out', specs)).toBe('输出 1')

    // 修改别名不影响 codeLineage
    const renamedPlan = {
      ...baseDraft.plan,
      nodes: baseDraft.plan.nodes.map((n) => (n.id === 'root' ? { ...n, label: '华南入口' } : n)),
    }
    expect(codeLineage(baseDraft.plan, [], 'out')).toBe(codeLineage(renamedPlan, [], 'out'))

    // 非法连线给出明确中文原因（涉人入口禁止筛选）
    const personPlan: Draft['plan'] = {
      schema_version: 2,
      nodes: [
        { id: 'p_root', type: 'dataset', config_version: 1, config: { dataset_id: personDs.id } },
        { id: 'flt', type: 'filter', config_version: 1, config: { column: 'department_name', op: 'eq' } },
      ],
      edges: [],
    }
    expect(
      canConnectReason(
        personPlan,
        { source: 'p_root', sourceHandle: 'output', target: 'flt', targetHandle: 'main' },
        ctx,
      ),
    ).toContain('涉人数据禁止筛选')

    // 连线中点插入节点
    const inserted = insertNodeOnEdge(baseDraft, 'e1', specFor(specs, 'sort'), ctx)
    expect('error' in inserted).toBe(false)
    if (!('error' in inserted)) {
      expect(inserted.draft.plan.nodes).toHaveLength(3)
      expect(inserted.draft.plan.edges).toHaveLength(2)
      expect(locate(inserted.draft.plan, inserted.nodeId)).toEqual({ x: 200, y: 50 })
    }

    // 复制涉人入口受全图最多 1 个涉人入口限制
    const personDraft: Draft = { selected: 'p_root', parameters: [], plan: personPlan }
    const badDup = duplicateNodes(personDraft, ['p_root'], ctx)
    expect('error' in badDup).toBe(true)

    // 复制非涉人子图保留内部连线并偏移坐标
    const okDup = duplicateNodes(baseDraft, ['root', 'out'], ctx)
    expect('error' in okDup).toBe(false)
    if (!('error' in okDup)) {
      expect(okDup.pastedIds).toHaveLength(2)
      expect(okDup.draft.plan.nodes).toHaveLength(4)
      expect(okDup.draft.plan.edges).toHaveLength(2)
    }

    // 对齐、分布与批量删除
    const threeNodes: Draft = {
      selected: 'n1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'n1', type: 'output', config_version: 1, config: {} },
          { id: 'n2', type: 'output', config_version: 1, config: {} },
          { id: 'n3', type: 'output', config_version: 1, config: {} },
        ],
        edges: [],
        positions: { n1: { x: 0, y: 10 }, n2: { x: 50, y: 80 }, n3: { x: 300, y: 20 } },
      },
    }
    const aligned = alignNodes(threeNodes, ['n1', 'n2', 'n3'], 'top')
    expect(locate(aligned.plan, 'n2').y).toBe(10)
    const distributed = distributeNodes(aligned, ['n1', 'n2', 'n3'], 'horizontal')
    expect(locate(distributed.plan, 'n2').x).toBe(150)
    const pruned = removeNodes(distributed, ['n2', 'n3'])
    expect(pruned.plan.nodes).toHaveLength(1)

    // 合并撤销栈（mergeHistory）
    const ws = createWorkspace()
    ws.getState().edit(baseDraft)
    expect(ws.getState().past).toHaveLength(1)
    ws.getState().edit({ ...baseDraft, plan: renamedPlan }, undefined, { mergeHistory: true })
    expect(ws.getState().past).toHaveLength(1)
  })
})
