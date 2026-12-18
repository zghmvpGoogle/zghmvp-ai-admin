import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { useStore } from 'zustand'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { catalogue } from './schema'
import { createWorkspace, placeNode, runPorts, validateDraft, type Draft, type PortResult } from './model'
import { ResultDock, Workbench } from './ResultDock'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)
const context = { specs, datasets: [], schema: {} }
const draft: Draft = {
  plan: {
    schema_version: 2,
    nodes: [
      { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: 'test' } },
      { id: 'split', type: 'split', config_version: 1, config: { column: 'metric', parameter: 'minimum' } },
      { id: 'out', type: 'output', config_version: 1, config: {} },
      { id: 'side', type: 'output', config_version: 1, config: {} },
    ],
    edges: [
      { id: 'first', source: 'root', source_port: 'output', target: 'split', target_port: 'main', ordinal: 0 },
      { id: 'second', source: 'split', source_port: 'unmatched', target: 'out', target_port: 'main', ordinal: 0 },
      { id: 'third', source: 'root', source_port: 'output', target: 'side', target_port: 'main', ordinal: 0 },
    ],
  },
  selected: 'out',
  parameters: [{ name: 'minimum', kind: 'number' }],
}
function result(node_id: string, metric: string, port = 'output'): PortResult {
  return {
    node_id,
    port,
    columns: { metric: 'String' },
    dimensions: [],
    rows: [{ metric }, { metric: null }],
    row_count: 2600,
    truncated: true,
    suppressed: false,
    schema_only: false,
    protected_display: null,
    small_groups: 0,
    min_group_size: 5,
    evidence: '凭据不得显示',
  }
}
const ports = runPorts(draft.plan, context)
const outputs = [
  result('root', '源'),
  result('split', '符合', 'matched'),
  result('split', '不符合', 'unmatched'),
  result('out', '本节点'),
  result('side', '旁支'),
]
const status = {
  run_id: 'a',
  state: 'succeeded',
  nodes: draft.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded' as const, duration_ms: 22 })),
} as const
function workspace() {
  const store = createWorkspace()
  store.getState().edit(draft)
  store.getState().beginRun('a', ports, false)
  return store
}

describe('端口结果生命周期', () => {
  it('预览只接收目标和实际使用的上游端口，排除分流的另一出口及旁支', () => {
    const scope = runPorts(draft.plan, context, 'out', 'output')
    expect([...scope.keys()]).toEqual(['root:output', 'split:unmatched', 'out:output'])
    expect([...runPorts(draft.plan, context, 'split', 'matched').keys()]).toEqual(['root:output', 'split:matched'])
  })
  it('仅接受正在运行的编号和实际端口，终态合并同次增量，取消与切换后丢弃迟到事件', () => {
    const store = workspace()
    const { beginRun, mergePort, finishRun, stopRun, open } = store.getState()
    mergePort('old', result('out', '旧运行'))
    mergePort('a', result('out', '未知端口', 'bad'))
    mergePort('a', result('bad', '未知节点'))
    expect(store.getState().results).toEqual({})
    mergePort('a', result('out', '提前到达'))
    expect(store.getState().results['out:output']?.evidence).toBeNull()
    finishRun(status, [result('side', '终态')])
    mergePort('a', result('out', '迟到'))
    expect(store.getState().results['out:output']?.rows[0]?.metric).toBe('提前到达')
    expect(store.getState().results['side:output']?.rows[0]?.metric).toBe('终态')
    beginRun('b', ports, false)
    finishRun(status, outputs)
    expect(store.getState().results).toEqual({})
    mergePort('b', result('out', '新结果'))
    stopRun('b', 'cancelled')
    finishRun({ ...status, run_id: 'b' }, outputs)
    expect(store.getState().results).toEqual({})
    beginRun('c', ports, false)
    mergePort('c', result('out', '部分数据'))
    stopRun('c', 'failed')
    expect(store.getState().results).toEqual({})
    beginRun('d', ports, false)
    open()
    mergePort('d', result('out', '其他工作区'))
    expect(store.getState().results).toEqual({})
  })
  it('移动保留行与进度，修改参数只清除依赖它的分支，撤销不恢复已清除的行和凭据', () => {
    const store = workspace()
    const { finishRun, edit, undo, redo } = store.getState()
    finishRun(status, outputs)
    const before = store.getState()
    const moved = { ...draft, plan: { ...draft.plan, positions: { root: { x: 85, y: 42 } } } }
    edit(moved)
    expect(store.getState().results).toBe(before.results)
    expect(store.getState().run).toBe(before.run)
    edit({ ...moved, parameters: [{ name: 'minimum', kind: 'dimension' }] })
    for (const action of [undo, redo]) {
      expect(Object.keys(store.getState().results)).toEqual(['root:output', 'side:output'])
      expect(store.getState().results['side:output']?.evidence).toBeNull()
      expect(store.getState().stale).toEqual(new Set(['split', 'out']))
      expect(store.getState().run?.nodes.map((n) => n.node_id)).toEqual(['root', 'side'])
      expect(JSON.stringify(store.getState().past)).not.toContain('凭据不得显示')
      action()
    }
  })
  it('输入改接只清除该节点和下游，保留两个输出', () => {
    const store = workspace()
    store.getState().finishRun(status, outputs)
    store.getState().edit({
      ...draft,
      plan: {
        ...draft.plan,
        edges: draft.plan.edges.map((e) => (e.id === 'second' ? { ...e, source_port: 'matched' } : e)),
      },
    })
    expect(store.getState().stale).toEqual(new Set(['out']))
    expect(store.getState().results['split:matched']).toBeDefined()
    expect(store.getState().results['split:unmatched']).toBeDefined()
  })
  it('仅结构与保护态立即清除误带的行、计数和洞察，候选结果不保留凭据', () => {
    const store = workspace()
    store.getState().beginRun('a', new Map(ports).set('root:output', 'schema'), true)
    store
      .getState()
      .finishRun(status, [
        result('root', '涉人'),
        { ...result('out', '隐藏'), suppressed: true, insight: { text: '秘密', node_ids: ['out'] } },
        result('side', '正常'),
      ])
    const { results } = store.getState()
    for (const key of ['root:output', 'out:output'])
      expect(results[key]).toMatchObject({ rows: [], row_count: undefined, insight: null, evidence: null })
    expect(results['side:output']?.evidence).toBeNull()
  })
})

it('输入按实际连线定位上游分流端口，质量只统计样本，日志不包含行与凭据', async () => {
  const user = userEvent.setup()
  const store = workspace()
  store.getState().finishRun(status, outputs)
  function Panel() {
    const state = useStore(store)
    return (
      <ResultDock
        {...context}
        draft={state.current}
        results={state.results}
        inputEdge={state.inputEdge}
        inspectInput={state.inspectInput}
        select={state.select}
        preview={vi.fn()}
        progress={status.nodes}
        stale={state.stale}
        running={false}
        disabled={false}
      />
    )
  }
  render(<Panel />)
  expect(screen.getByText('本节点')).toBeVisible()
  await user.click(screen.getByRole('tab', { name: /输入 · / }))
  expect(screen.getByText('不符合')).toBeVisible()
  expect(screen.queryByText('符合')).toBeNull()
  expect(screen.getByText('共 2,600 行 · 样本 2 行')).toBeVisible()
  await user.click(screen.getByRole('tab', { name: '质量' }))
  expect(screen.getByText('空值 1 / 2')).toBeVisible()
  await user.click(screen.getByRole('tab', { name: '日志' }))
  expect(screen.getByText(/耗时 22 毫秒/)).toBeVisible()
  expect(document.body.textContent).not.toMatch(/不符合|凭据不得显示/)
  await user.click(screen.getByRole('tab', { name: /输出 · / }))
  expect(screen.getByText('本节点')).toBeVisible()
})

it('键盘调整、最大化与还原不卸载画布与右栏，且保持窄屏 DOM 顺序与全工作区最大化语义', async () => {
  const user = userEvent.setup()
  render(
    <Workbench dock={<p>查看结果</p>} side={<aside aria-label="测试右栏">右栏内容</aside>}>
      <div>相机</div>
    </Workbench>,
  )
  const workbench = screen.getByTestId('canvas-workbench')
  const stage = screen.getByTestId('canvas-workbench-stage')
  const sideCol = screen.getByTestId('canvas-workbench-side')
  const camera = screen.getByText('相机')
  const sideAside = screen.getByLabelText('测试右栏')
  const resultSection = screen.getByRole('region', { name: '节点结果' })
  const separator = () => screen.getByRole('separator', { name: '调整结果区高度' })

  // 结构与窄屏顺序约束：DOM 保持「画布区 → 右栏 → 节点结果」原堆叠顺序，宽屏通过 2 列 Grid 让右栏跨两行直达底部、结果区仅占第 1 列
  expect(Array.from(workbench.children)).toEqual([stage, sideCol, resultSection])
  expect(stage).toContainElement(camera)
  expect(sideCol).toContainElement(sideAside)
  expect(resultSection).toContainElement(separator())
  expect(workbench.className).toContain('@min-[640px]:grid-cols-[minmax(0,1fr)_auto]')
  expect(sideCol.className).toContain('@min-[640px]:row-span-2')
  expect(resultSection.className).toContain('@min-[640px]:col-start-1')

  for (const [key, value] of [
    ['ArrowUp', '45'],
    ['Home', '25'],
    ['ArrowDown', '25'],
    ['End', '70'],
    ['Enter', '40'],
  ] as const) {
    fireEvent.keyDown(separator(), { key })
    expect(separator()).toHaveAttribute('aria-valuenow', value)
  }

  // 最大化仍覆盖整个工作区：画布与右栏同时 inert，还原后实例均保持挂载且高度不变
  await user.click(screen.getByRole('button', { name: '最大化结果区' }))
  expect(camera.parentElement).toHaveAttribute('inert')
  expect(sideCol).toHaveAttribute('inert')
  expect(resultSection.className).toContain('inset-0')
  await user.click(screen.getByRole('button', { name: '还原结果区' }))
  expect(screen.getByText('相机')).toBe(camera)
  expect(screen.getByLabelText('测试右栏')).toBe(sideAside)
  expect(sideCol).not.toHaveAttribute('inert')
  expect(separator()).toHaveAttribute('aria-valuenow', '40')

  await user.click(screen.getByRole('button', { name: '折叠结果区' }))
  expect(screen.getByText('节点结果（已折叠）')).toBeVisible()
  await user.click(screen.getByRole('button', { name: '展开结果区' }))
  expect(screen.getByText('查看结果')).toBeVisible()
})

it('运行失败按 runPorts 隔离，不污染无关节点，且支持定位节点', async () => {
  const user = userEvent.setup()
  const locateNode = vi.fn()
  const scope = runPorts(draft.plan, context, 'out', 'output')
  const { rerender } = render(
    <ResultDock
      {...context}
      draft={{ ...draft, selected: 'side' }}
      results={{}}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      locateNode={locateNode}
      progress={[]}
      stale={new Set()}
      running={false}
      runPorts={scope}
      failure="failed"
      disabled={false}
    />,
  )
  // side 不在本次 runPorts 内，不应显示运行失败。
  expect(screen.queryByText(/运行失败/)).toBeNull()
  await user.click(screen.getByRole('button', { name: /定位/ }))
  expect(locateNode).toHaveBeenCalledWith('side')

  // 切换到本次运行涉及的 out 节点，显示运行失败。
  rerender(
    <ResultDock
      {...context}
      draft={{ ...draft, selected: 'out' }}
      results={{}}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      locateNode={locateNode}
      progress={[]}
      stale={new Set()}
      running={false}
      runPorts={scope}
      failure="failed"
      disabled={false}
    />,
  )
  expect(screen.getByText(/运行失败/)).toBeVisible()
})

it('未选中节点时展示本次产出结果卡片，点击「回到计算步骤」可自动选中并定位对应节点', async () => {
  const user = userEvent.setup()
  const select = vi.fn()
  const locateNode = vi.fn()
  render(
    <ResultDock
      {...context}
      draft={{ ...draft, selected: '' }}
      results={{ 'out:output': result('out', '本节点') }}
      inspectInput={vi.fn()}
      select={select}
      preview={vi.fn()}
      locateNode={locateNode}
      progress={status.nodes}
      stale={new Set()}
      running={false}
      disabled={false}
    />,
  )
  expect(screen.getByText('本次运行产出（点击可回到对应计算步骤）')).toBeVisible()
  const jumpButtons = screen.getAllByRole('button', { name: /回到计算步骤 · 定位输出 1/ })
  const firstJump = jumpButtons[0]
  if (!firstJump) throw new Error('未找到回到计算步骤按钮')
  await user.click(firstJump)
  expect(select).toHaveBeenCalledWith('out', 'output')
  expect(locateNode).toHaveBeenCalledWith('out')
})

it('选中节点并传入 onExport 时展示「导出结果」按钮并透传当前节点与端口', async () => {
  const user = userEvent.setup()
  const onExport = vi.fn()
  render(
    <ResultDock
      {...context}
      draft={draft}
      results={{ 'out:output': result('out', '导出验证行') }}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      onExport={onExport}
      progress={status.nodes}
      stale={new Set()}
      running={false}
      disabled={false}
    />,
  )
  const exportBtn = screen.getByRole('button', { name: /导出节点「输出 1」分析结果/ })
  await user.click(exportBtn)
  expect(onExport).toHaveBeenCalledWith('out', 'output')

  // ADR 0023：保持唯一 38px 单行头，左侧横滚轨道承载按钮、最右固定窗口控制区
  const toolbar = screen.getByTestId('result-dock-toolbar')
  const scrollTrack = screen.getByTestId('result-dock-toolbar-scroll')
  const windowActions = screen.getByTestId('result-dock-window-actions')
  expect(toolbar.className).toContain('h-[38px]')
  expect(toolbar.className).not.toContain('flex-wrap')
  expect(scrollTrack.className).toContain('overflow-x-auto')
  expect(scrollTrack).toContainElement(exportBtn)
  expect(scrollTrack).not.toContainElement(windowActions)
})

it('新建未配置完的分组汇总节点及其下游图表在结果区安全渲染，不崩溃、不启用可加指标、不放宽正式校验', () => {
  const aggregateSpec = specs.aggregate
  const chartSpec = specs.chart
  if (!aggregateSpec || !chartSpec) throw new Error('缺少 aggregate 或 chart 节点规格')

  // 通过真实 placeNode 创建未配置的分组汇总节点（config 为 {}）
  const withUnconfiguredAgg = placeNode({ ...draft, selected: 'root', port: 'output' }, aggregateSpec)
  const aggId = withUnconfiguredAgg.selected
  expect(validateDraft(withUnconfiguredAgg, specs)).toBeTruthy()

  const { rerender } = render(
    <ResultDock
      {...context}
      draft={withUnconfiguredAgg}
      results={{}}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      progress={[]}
      stale={new Set()}
      running={false}
      disabled
    />,
  )
  expect(screen.getByText('结构待确定，请检查节点配置和上游连线。')).toBeVisible()
  expect(screen.queryByRole('table')).not.toBeInTheDocument()

  // 下游图表直接连到未配置的分组汇总节点时（无论图表本身是否已填配置）均不得崩溃或启用可加指标
  const withChartAfterUnconfiguredAgg = placeNode(
    { ...withUnconfiguredAgg, selected: aggId, port: 'output' },
    chartSpec,
  )
  const chartId = withChartAfterUnconfiguredAgg.selected
  rerender(
    <ResultDock
      {...context}
      draft={withChartAfterUnconfiguredAgg}
      results={{}}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      progress={[]}
      stale={new Set()}
      running={false}
      disabled
    />,
  )
  expect(screen.getByText('结构待确定，请检查节点配置和上游连线。')).toBeVisible()
  expect(validateDraft(withChartAfterUnconfiguredAgg, specs)).toBeTruthy()

  const configuredChartAfterUnconfiguredAgg: Draft = {
    ...withChartAfterUnconfiguredAgg,
    plan: {
      ...withChartAfterUnconfiguredAgg.plan,
      nodes: withChartAfterUnconfiguredAgg.plan.nodes.map((node) =>
        node.id === chartId
          ? {
              ...node,
              type: 'chart' as const,
              config: {
                chart_type: 'bar' as const,
                axis: 'region',
                measures: ['sales_sum'],
                drill_hierarchy: ['region', 'store'],
              },
            }
          : node,
      ),
    },
  }
  rerender(
    <ResultDock
      {...context}
      draft={configuredChartAfterUnconfiguredAgg}
      results={{}}
      inspectInput={vi.fn()}
      select={vi.fn()}
      preview={vi.fn()}
      progress={[]}
      stale={new Set()}
      running={false}
      disabled
    />,
  )
  expect(screen.getByText('结构待确定，请检查节点配置和上游连线。')).toBeVisible()
  expect(validateDraft(configuredChartAfterUnconfiguredAgg, specs)).toBeTruthy()
})
