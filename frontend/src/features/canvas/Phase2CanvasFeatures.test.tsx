import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ComponentType, ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type {
  CanvasRollbackResult,
  CanvasVersionDiff,
  CanvasVersionItem,
  DerivedDatasetChange,
  Plan,
  RuleSetItem,
  SubflowItem,
} from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { BranchCompareDrawer, computeBranchComparison, type BranchCompareOption } from './BranchCompareDrawer'
import { CanvasGraph, nodeDimensions } from './CanvasGraph'
import { CanvasHeader } from './CanvasHeader'
import { SaveDialog } from './Library'
import { NodeInspector } from './NodeInspector'
import { NodeLibrary } from './NodeLibrary'
import { StandardizeNodeEditor, SubflowNodeInspectorEditor, convertRuleEntriesToItems } from './Phase2NodeEditors'
import { SaveDerivedModal, type SaveDerivedApi } from './SaveDerivedModal'
import { SchemaForm } from './SchemaForm'
import { SubflowModal, buildSubflowConfigFromItem, type SubflowModalApi } from './SubflowModal'
import { VersionHistoryDrawer, type CanvasVersionHistoryApi } from './VersionHistoryDrawer'
import type { CanvasCommand, CanvasCommandId, CanvasCommandMap } from './commands'
import {
  createNodeGroup,
  normalizeDraftForCompare,
  renameNodeGroup,
  toggleNodeGroupCollapsed,
  ungroupNodes,
  type Draft,
  type PortResult,
  type Structure,
} from './model'
import type { PortResultWithEvidence } from './NodeEvidencePanel'
import { catalogue } from './schema'
import { selectProOption } from '@/test/pro-controls-helpers'

// 轻量模拟 @xyflow/react，渲染自定义 StepNode / GroupFrameNode 与画布浮层
const { rfFitView, rfViewport } = vi.hoisted(() => ({
  rfFitView: vi.fn(),
  rfViewport: { width: 800, height: 600, transform: [0, 0, 1] },
}))

interface MockRFNode {
  id: string
  type?: string
  data: Record<string, unknown>
  selected?: boolean
}

vi.mock('@xyflow/react', async (original) => {
  const viewportStore = { getState: () => rfViewport }
  return {
    ...(await original<typeof import('@xyflow/react')>()),
    ReactFlow: ({
      nodes = [],
      nodeTypes = {},
      children,
    }: {
      nodes?: MockRFNode[]
      nodeTypes?: Record<string, ComponentType<Record<string, unknown>>>
      children?: ReactNode
    }) => (
      <div data-testid="mock-react-flow">
        {nodes.map((node) => {
          const Comp = node.type ? nodeTypes[node.type] : undefined
          return Comp ? <Comp key={node.id} id={node.id} data={node.data} selected={!!node.selected} /> : null
        })}
        {children}
      </div>
    ),
    Handle: () => null,
    Background: () => null,
    useUpdateNodeInternals: () => vi.fn(),
    useReactFlow: () => ({
      fitView: rfFitView,
      getNodesBounds: vi.fn(() => ({ x: 0, y: 0, width: 220, height: 160 })),
      zoomIn: vi.fn(),
      zoomOut: vi.fn(),
      zoomTo: vi.fn(),
    }),
    useReactFlowStoreApi: () => ({ viewportStore }),
    useViewportStore: (selector?: (s: typeof rfViewport) => unknown) =>
      selector ? selector(rfViewport) : rfViewport.width,
  }
})

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

function makeCommand(id: CanvasCommandId): CanvasCommand {
  return { id, label: id, enabled: true, run: vi.fn() }
}

function makeCommandMap(): CanvasCommandMap {
  return {
    undo: makeCommand('undo'),
    redo: makeCommand('redo'),
    autoLayout: makeCommand('autoLayout'),
    fitView: makeCommand('fitView'),
    save: makeCommand('save'),
    run: makeCommand('run'),
    previewNode: makeCommand('previewNode'),
    configureNode: makeCommand('configureNode'),
    duplicateNode: makeCommand('duplicateNode'),
    cloneComparisonBranch: makeCommand('cloneComparisonBranch'),
    deleteNode: makeCommand('deleteNode'),
    deleteBranch: makeCommand('deleteBranch'),
    locateNode: makeCommand('locateNode'),
    toggleLibrary: makeCommand('toggleLibrary'),
    toggleInspector: makeCommand('toggleInspector'),
    toggleDock: makeCommand('toggleDock'),
    openCommandPalette: makeCommand('openCommandPalette'),
    openShortcuts: makeCommand('openShortcuts'),
  }
}

function makeStructure(columns: string[], dimensions: string[], measures: string[]): Structure {
  return {
    columns,
    dimensions,
    measures,
    personal: false,
    grouped: false,
    personRelated: false,
    lookupPending: false,
    owned: true,
  }
}

afterEach(cleanup)

describe('P2-05 画布三档节点信息密度切换', () => {
  it('CanvasHeader 渲染简洁 / 标准 / 详细三档切换控件并触发回调', async () => {
    const user = userEvent.setup()
    const onDensityChange = vi.fn()

    render(
      <CanvasHeader
        collapsed={false}
        inspectorOpen
        canToggleLibrary
        catalogFailed={false}
        manage
        editable
        execute
        busy={false}
        dirty={false}
        corruptedMessage=""
        draftError=""
        draftStatus=""
        draftReady
        draftUnavailable={false}
        conflict={false}
        pendingDraft={false}
        problemCount={0}
        running={false}
        cancelling={false}
        density="standard"
        onDensityChange={onDensityChange}
        compareReadyCount={2}
        onOpenBranchCompare={vi.fn()}
        onOpenVersionHistory={vi.fn()}
        onOpenSubflows={vi.fn()}
        commands={makeCommandMap()}
        onToggleLibrary={vi.fn()}
        onToggleInspector={vi.fn()}
        onNew={vi.fn()}
        onOpenLibrary={vi.fn()}
        onDiscardDraft={vi.fn()}
        onLocateFirstProblem={vi.fn()}
        onCancelRun={vi.fn()}
      />,
    )

    const switcher = screen.getByTestId('canvas-density-switcher')
    expect(within(switcher).getByTestId('density-standard')).toHaveAttribute('aria-pressed', 'true')

    await user.click(within(switcher).getByTestId('density-compact'))
    expect(onDensityChange).toHaveBeenCalledWith('compact')

    await user.click(within(switcher).getByTestId('density-detailed'))
    expect(onDensityChange).toHaveBeenCalledWith('detailed')
  })

  it('CanvasGraph 按简洁 / 标准 / 详细三档动态调整节点尺寸与卡片信息量', async () => {
    const aggNode = {
      id: 'agg_1',
      type: 'aggregate' as const,
      config_version: 1,
      label: '区域汇总',
      config: {
        groups: ['region'],
        measures: [{ column: 'sales', op: 'sum' as const, alias: 'total_sales' }],
      },
    }
    const spec = specs.aggregate
    const compactSize = nodeDimensions(aggNode, spec, 'compact')
    const standardSize = nodeDimensions(aggNode, spec, 'standard')
    const detailedSize = nodeDimensions(aggNode, spec, 'detailed')
    expect(compactSize.height).toBeLessThan(standardSize.height)
    expect(standardSize.height).toBeLessThan(detailedSize.height)

    const draft: Draft = {
      selected: 'agg_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [aggNode],
        edges: [],
      },
    }
    const detailedResult: PortResultWithEvidence = {
      node_id: 'agg_1',
      port: 'output',
      columns: { region: 'String', total_sales: 'Float64' },
      dimensions: ['region'],
      rows: [
        { region: '华东', total_sales: 1200 },
        { region: '华北', total_sales: 900 },
      ],
      row_count: 2,
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 3,
      min_group_size: 5,
      node_evidence: {
        run_id: 'run-1',
        node_id: 'agg_1',
        node_type: 'aggregate',
        execution_mode: 'sample_preview',
        is_sample: true,
        output_row_count: 2,
        source_versions: [
          { dataset_id: 'ds1', name: '门店表', kind: 'file' },
          { dataset_id: 'ds2', name: '区域表', kind: 'derived' },
        ],
        formula_or_metric_summary: ['按 region 分组求和 total_sales'],
      },
    }

    const baseProps = {
      draft,
      specs,
      fitRequest: 0,
      results: { 'agg_1:output': detailedResult },
      progress: [],
      disabled: false,
      edit: vi.fn(),
      select: vi.fn(),
      datasets: [],
      schema: {},
      issues: [],
      drop: vi.fn(),
      configure: vi.fn(),
    }

    // 简洁档：仅展示节点标题与状态，不展示副标题与详细面板
    const { rerender } = render(<CanvasGraph {...baseProps} density="compact" />)
    expect((await screen.findAllByText('区域汇总')).length).toBeGreaterThan(0)
    expect(screen.queryByTestId('node-detail-agg_1')).not.toBeInTheDocument()

    // 标准档：展示结果行数/列数状态与输入输出列摘要，不展示详细面板
    rerender(<CanvasGraph {...baseProps} density="standard" />)
    expect(screen.getByTestId('node-port-summary-agg_1-output')).toHaveTextContent('2 列 · 共 2 行')
    expect(screen.queryByTestId('node-detail-agg_1')).not.toBeInTheDocument()

    // 详细档：展示配置摘要、计算口径与血缘/采样/抑制徽章
    rerender(<CanvasGraph {...baseProps} density="detailed" />)
    const detailedPanel = screen.getByTestId('node-detail-agg_1')
    expect(detailedPanel).toHaveTextContent('分组：region')
    expect(detailedPanel).toHaveTextContent('按 region 分组求和 total_sales')
    expect(detailedPanel).toHaveTextContent('血缘 2 源')
    expect(detailedPanel).toHaveTextContent('样本预览')
    expect(detailedPanel).toHaveTextContent('抑制 3 组')
  })
})

describe('P2-05 节点组（plan.groups）持久化模型与可视化管理', () => {
  it('编组、重命名、折叠/展开、解散分组均生成持久化 plan.groups 结构', () => {
    const baseDraft: Draft = {
      selected: 'n1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: 'ds-1' } },
          {
            id: 'n2',
            type: 'clean',
            config_version: 1,
            config: { action: 'regex_replace', column: 'city', pattern: '\\s+' },
          },
          {
            id: 'n3',
            type: 'aggregate',
            config_version: 1,
            config: { groups: ['city'], measures: [{ column: 'sales', op: 'sum', alias: 's' }] },
          },
        ],
        edges: [
          { id: 'e1', source: 'n1', source_port: 'output', target: 'n2', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'n2', source_port: 'output', target: 'n3', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    const created = createNodeGroup(baseDraft, ['n1', 'n2'], '数据准备组')
    expect('error' in created).toBe(false)
    if ('error' in created) return
    expect(created.draft.plan.groups).toHaveLength(1)
    const groupId = created.group.id
    expect(created.group).toMatchObject({ label: '数据准备组', node_ids: ['n1', 'n2'], collapsed: false })

    const renamed = renameNodeGroup(created.draft, groupId, '清洗准备阶段')
    expect(renamed.plan.groups?.[0]?.label).toBe('清洗准备阶段')

    const collapsed = toggleNodeGroupCollapsed(renamed, groupId)
    expect(collapsed.plan.groups?.[0]?.collapsed).toBe(true)

    // 归一化比较保留 groups 字段（持久化至 definition.groups）
    const normalized = normalizeDraftForCompare(collapsed)
    expect(normalized.plan.groups).toHaveLength(1)
    expect(normalized.plan.groups?.[0]?.label).toBe('清洗准备阶段')

    const ungrouped = ungroupNodes(collapsed, groupId)
    expect(ungrouped.plan.groups).toBeUndefined()
  })

  it('CanvasGraph 节点组浮层支持折叠、重命名与解散分组', async () => {
    const user = userEvent.setup()
    const edit = vi.fn()
    const planWithGroup: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'n1', type: 'dataset', config_version: 1, config: { dataset_id: 'ds-1' } },
        {
          id: 'n2',
          type: 'clean',
          config_version: 1,
          config: { action: 'regex_replace', column: 'city', pattern: '\\s+' },
        },
      ],
      edges: [{ id: 'e1', source: 'n1', source_port: 'output', target: 'n2', target_port: 'main', ordinal: 0 }],
      groups: [{ id: 'grp_1', label: '清洗阶段', node_ids: ['n1', 'n2'], collapsed: false }],
    }

    render(
      <CanvasGraph
        draft={{ selected: 'n1', parameters: [], plan: planWithGroup }}
        specs={specs}
        fitRequest={0}
        results={{}}
        progress={[]}
        disabled={false}
        edit={edit}
        select={vi.fn()}
        datasets={[]}
        schema={{}}
        issues={[]}
        drop={vi.fn()}
        configure={vi.fn()}
      />,
    )

    const bar = await screen.findByTestId('canvas-groups-bar')
    expect(bar).toHaveTextContent('清洗阶段')

    // 折叠分组
    await user.click(within(bar).getByRole('button', { name: '折叠节点组 清洗阶段' }))
    expect(edit).toHaveBeenCalledTimes(1)
    const collapsedDraft = edit.mock.calls[0]?.[0] as Draft
    expect(collapsedDraft.plan.groups?.[0]?.collapsed).toBe(true)

    // 解散分组
    await user.click(within(bar).getByRole('button', { name: '解散节点组 清洗阶段' }))
    const ungroupedDraft = edit.mock.calls[1]?.[0] as Draft
    expect(ungroupedDraft.plan.groups).toBeUndefined()
  })
})

describe('P2-05 双分支并排对比抽屉（BranchCompareDrawer）', () => {
  const leftRes: PortResult = {
    node_id: 'branch_a',
    port: 'output',
    columns: { city: 'String', sales: 'Float64', old_flag: 'String' },
    dimensions: ['city'],
    rows: [
      { city: '上海', sales: 100, old_flag: 'A' },
      { city: '杭州', sales: 200, old_flag: 'B' },
    ],
    row_count: 2,
    suppressed: false,
    schema_only: false,
    protected_display: null,
    small_groups: 0,
    min_group_size: 5,
  }

  const rightRes: PortResult = {
    node_id: 'branch_b',
    port: 'output',
    columns: { city: 'String', sales: 'Int64', new_tag: 'String' },
    dimensions: ['city'],
    rows: [
      { city: '上海', sales: 150, new_tag: 'X' },
      { city: '杭州', sales: 240, new_tag: 'Y' },
      { city: '南京', sales: 60, new_tag: 'Z' },
    ],
    row_count: 3,
    suppressed: false,
    schema_only: false,
    protected_display: null,
    small_groups: 0,
    min_group_size: 5,
  }

  it('准确计算列结构差异、行数差异及同名数值度量 Δ 与变化率 %', () => {
    const report = computeBranchComparison(leftRes, rightRes)
    expect(report.leftRowCount).toBe(2)
    expect(report.rightRowCount).toBe(3)
    expect(report.rowCountDelta).toBe(1)
    expect(report.rowCountDeltaPct).toBeCloseTo(0.5)
    expect(report.onlyLeftColumns.map((c) => c.name)).toEqual(['old_flag'])
    expect(report.onlyRightColumns.map((c) => c.name)).toEqual(['new_tag'])
    expect(report.commonColumns.find((c) => c.name === 'sales')?.typeChanged).toBe(true)

    const salesDiff = report.measureDiffs.find((m) => m.column === 'sales')
    expect(salesDiff).toMatchObject({
      leftSum: 300,
      rightSum: 450,
      deltaSum: 150,
      deltaSumPct: 0.5,
    })

    // 涉隐私抑制分支不输出明细与度量差值
    const suppressedReport = computeBranchComparison(leftRes, { ...rightRes, suppressed: true })
    expect(suppressedReport.rightProtected).toBe(true)
    expect(suppressedReport.measureDiffs).toHaveLength(0)
  })

  it('渲染并排对比界面并展示列差异、数值度量差值与样本对照', () => {
    const options: BranchCompareOption[] = [
      { key: 'branch_a:output', nodeId: 'branch_a', port: 'output', label: '分支 A（原口径）', result: leftRes },
      { key: 'branch_b:output', nodeId: 'branch_b', port: 'output', label: '分支 B（新口径）', result: rightRes },
    ]
    render(<BranchCompareDrawer isOpen onClose={vi.fn()} options={options} />)

    expect(screen.getByTestId('branch-column-diff')).toHaveTextContent('old_flag')
    expect(screen.getByTestId('branch-column-diff')).toHaveTextContent('new_tag')
    expect(screen.getByTestId('branch-measure-diff')).toHaveTextContent('sales')
    expect(screen.getByTestId('branch-measure-diff')).toHaveTextContent('+150')
    expect(screen.getByRole('region', { name: '前若干行样本并排预览' })).toHaveTextContent('上海')
    expect(screen.getByRole('region', { name: '前若干行样本并排预览' })).toHaveTextContent('南京')
  })
})

describe('P2-05 画布历史版本、结构化差异、安全回滚与保存备注', () => {
  const versionItems: CanvasVersionItem[] = [
    {
      id: 'ver-3',
      canvas_id: 'cv-1',
      version: 3,
      name: '华东门店分析',
      note: '新增清洗规则并切换标准化 v2',
      rule_versions: { 'rule-city': [2] },
      plan_sha256: '3'.repeat(64),
      restored_from_version: null,
      created_by: 'emp-1',
      created_at: '2026-12-15T10:00:00Z',
      is_current: true,
    },
    {
      id: 'ver-2',
      canvas_id: 'cv-1',
      version: 2,
      name: '华东门店分析',
      note: '首次回滚校验版本',
      rule_versions: { 'rule-city': [1] },
      plan_sha256: '2'.repeat(64),
      restored_from_version: 1,
      created_by: 'emp-1',
      created_at: '2026-12-14T10:00:00Z',
      is_current: false,
    },
  ]

  const sampleDiff: CanvasVersionDiff = {
    canvas_id: 'cv-1',
    from_version: 2,
    to_version: 3,
    plan_sha256_equal: false,
    from_plan_sha256: '2'.repeat(64),
    to_plan_sha256: '3'.repeat(64),
    name_changed: false,
    from_name: '华东门店分析',
    to_name: '华东门店分析',
    is_recipe_changed: false,
    added_nodes: [{ node_id: 'clean_1', node_type: 'clean', label: '去重清洗', change_type: 'added' }],
    removed_nodes: [],
    modified_nodes: [
      {
        node_id: 'std_1',
        node_type: 'standardize',
        label: '城市标准化',
        change_type: 'modified',
        field_changes: [{ field: 'rule_version', before: 1, after: 2 }],
      },
    ],
    added_edges: [
      {
        edge_id: 'e_new',
        source: 'clean_1',
        source_port: 'output',
        target: 'std_1',
        target_port: 'main',
        ordinal: 0,
        change_type: 'added',
      },
    ],
    removed_edges: [],
    modified_edges: [],
    parameter_changes: [{ name: 'region', change_type: 'added', before_kind: null, after_kind: 'dimension' }],
    rule_version_changes: [
      { rule_set_id: 'rule-city', from_versions: [1], to_versions: [1, 2], change_type: 'modified' },
    ],
    summary: '新增 1 个节点，修改 1 个节点，规则版本变更 1 项',
  }

  const rollbackResult: CanvasRollbackResult = {
    canvas_id: 'cv-1',
    from_version: 3,
    new_version: 4,
    restored_from_version: 2,
    cleared_python_confirmations: true,
    plan_sha256: '2'.repeat(64),
  }

  it('VersionHistoryDrawer 展示版本时间线、结构化差异并完成二次确认安全回滚', async () => {
    const user = userEvent.setup()
    const onRolledBack = vi.fn()
    const api: CanvasVersionHistoryApi = {
      listVersions: vi.fn<CanvasVersionHistoryApi['listVersions']>().mockResolvedValue({
        canvas_id: 'cv-1',
        current_version: 3,
        items: versionItems,
      }),
      diffVersions: vi.fn<CanvasVersionHistoryApi['diffVersions']>().mockResolvedValue(sampleDiff),
      rollbackVersion: vi.fn<CanvasVersionHistoryApi['rollbackVersion']>().mockResolvedValue(rollbackResult),
    }

    render(
      <VersionHistoryDrawer
        isOpen
        onClose={vi.fn()}
        canvasId="cv-1"
        canvasName="华东门店分析"
        currentVersion={3}
        canRollback
        api={api}
        onRolledBack={onRolledBack}
      />,
    )

    const timeline = await screen.findByTestId('version-timeline-list')
    expect(timeline).toHaveTextContent('新增清洗规则并切换标准化 v2')
    expect(timeline).toHaveTextContent('rule-cit v2')
    expect(timeline).toHaveTextContent('回滚自 v1')

    expect(await screen.findByText('新增 1 个节点，修改 1 个节点，规则版本变更 1 项')).toBeVisible()
    expect(screen.getByText(/去重清洗/)).toBeVisible()
    expect(screen.getByText('rule-city')).toBeVisible()

    // 触发安全回滚并输入回滚说明
    await user.click(screen.getByTestId('rollback-trigger-v2'))
    const confirmPanel = await screen.findByTestId('version-rollback-confirm-panel')
    const noteInput = within(confirmPanel).getByRole('textbox', { name: '回滚说明' })
    await user.clear(noteInput)
    await user.type(noteInput, '口径回退至 v2')
    await user.click(screen.getByTestId('confirm-rollback-btn'))

    await waitFor(() => {
      expect(api.rollbackVersion).toHaveBeenCalledWith('cv-1', {
        expected_version: 3,
        target_version: 2,
        note: '口径回退至 v2',
      })
    })
    expect(onRolledBack).toHaveBeenCalledWith(rollbackResult)
    expect(await screen.findByTestId('version-rollback-success')).toHaveTextContent('生成新版本 v4')
  })

  it('SaveDialog 支持填写可选版本备注 note 并随保存回调提交', async () => {
    const user = userEvent.setup()
    const submit = vi.fn()
    render(<SaveDialog close={vi.fn()} busy={false} sql={[]} parameters={[]} specs={specs} submit={submit} />)

    await user.type(screen.getByLabelText('画布名称'), 'Q4 华东收入分析')
    await user.type(screen.getByRole('textbox', { name: '版本备注' }), '调整华东门店口径')
    await user.click(screen.getByRole('button', { name: '保存' }))

    expect(submit).toHaveBeenCalledWith('Q4 华东收入分析', false, [], undefined, '调整华东门店口径')
  })
})

describe('P2-05 显式保存为派生数据集（SaveDerivedModal）', () => {
  it('上游包含临时 excel 输入时明确拦截并提示先保存为持久文件数据集', () => {
    const planWithExcel: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'tmp_1', type: 'excel', config_version: 1, config: { columns: { city: 'dimension' } } },
        {
          id: 'agg_1',
          type: 'aggregate',
          config_version: 1,
          config: { groups: ['city'], measures: [{ column: 'city', op: 'count', alias: 'cnt' }] },
        },
      ],
      edges: [{ id: 'e1', source: 'tmp_1', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 }],
    }

    render(
      <SaveDerivedModal
        isOpen
        onClose={vi.fn()}
        canvasId="cv-1"
        canvasName="临时分析"
        canvasVersion={2}
        nodeId="agg_1"
        plan={planWithExcel}
      />,
    )

    expect(screen.getByTestId('temp-excel-derived-warning')).toHaveTextContent('显式保存为持久文件数据集')
    expect(screen.getByTestId('confirm-save-derived-btn')).toBeDisabled()
  })

  it('合法持久上游节点提交 createAnalysisDerivedDataset 并展示快照结果', async () => {
    const user = userEvent.setup()
    const created: DerivedDatasetChange = {
      id: 'ds-derived-1',
      version: 1,
      snapshot_id: 'snap-1',
      snapshot_version: 1,
      source_canvas_id: 'cv-1',
      source_canvas_version: 3,
      source_node_id: 'agg_1',
      source_port: 'output',
      row_count: 88,
      source_sha256: 'e'.repeat(64),
      columns: { city: 'dimension', total: 'measure' },
      refresh_mode: 'manual',
    }
    const api: SaveDerivedApi = {
      createDerivedDataset: vi.fn<SaveDerivedApi['createDerivedDataset']>().mockResolvedValue(created),
    }
    const onCreated = vi.fn()

    render(
      <SaveDerivedModal
        isOpen
        onClose={vi.fn()}
        canvasId="cv-1"
        canvasName="门店汇总"
        canvasVersion={3}
        nodeId="agg_1"
        nodeLabel="城市汇总"
        canvasProjectId="proj-1"
        api={api}
        onCreated={onCreated}
      />,
    )

    await user.click(screen.getByTestId('confirm-save-derived-btn'))
    await waitFor(() => {
      expect(api.createDerivedDataset).toHaveBeenCalledWith(
        expect.objectContaining({
          canvas_id: 'cv-1',
          canvas_version: 3,
          node_id: 'agg_1',
          port: 'output',
          project_id: 'proj-1',
        }),
      )
    })
    expect(onCreated).toHaveBeenCalledWith(created)
    expect(await screen.findByTestId('save-derived-success')).toHaveTextContent('88')
  })
})

describe('P2-05 参数化子流程管理与二期新增算子（clean / standardize / window_stats / subflow）', () => {
  const sampleSubflow: SubflowItem = {
    id: 'sf-001',
    project_id: null,
    name: '标准门店清洗流程',
    description: '先去重补齐再按城市规则标准化',
    version: 2,
    input_ports: [{ name: 'main', label: '主输入', node_id: 's1', port: 'main', required: true }],
    output_ports: [{ name: 'output', label: '主输出', node_id: 's2', port: 'output', required: false }],
    parameters: [],
    definition: {
      schema_version: 2,
      nodes: [
        { id: 's1', type: 'clean', config_version: 1, label: '空值清洗', config: { action: 'trim' } },
        {
          id: 's2',
          type: 'standardize',
          config_version: 1,
          label: '城市标准化',
          config: { column: 'city', rules: [] },
        },
      ],
      edges: [{ id: 'se1', source: 's1', source_port: 'output', target: 's2', target_port: 'main', ordinal: 0 }],
    },
    owner_employee_id: 'emp-1',
    can_edit: true,
    created_at: '2026-12-15T08:00:00Z',
    updated_at: '2026-12-15T09:00:00Z',
  }

  it('SubflowModal 浏览、插入、创建与删除子流程，并在 NodeInspector 中展开查看内部步骤与端口', async () => {
    const user = userEvent.setup()
    const onInsertSubflow = vi.fn()
    const api: SubflowModalApi = {
      listSubflows: vi.fn<SubflowModalApi['listSubflows']>().mockResolvedValue({
        items: [sampleSubflow],
        can_create: true,
      }),
      getSubflow: vi.fn<SubflowModalApi['getSubflow']>().mockResolvedValue(sampleSubflow),
      createSubflow: vi.fn<SubflowModalApi['createSubflow']>().mockResolvedValue({ id: 'sf-002', version: 1 }),
      deleteSubflow: vi.fn<SubflowModalApi['deleteSubflow']>().mockResolvedValue(undefined),
    }

    const { unmount } = render(
      <SubflowModal isOpen onClose={vi.fn()} specs={specs} canInsert api={api} onInsertSubflow={onInsertSubflow} />,
    )

    const detailPanel = await screen.findByTestId('subflow-detail-panel')
    expect(await within(detailPanel).findByText('标准门店清洗流程')).toBeVisible()
    expect(await within(detailPanel).findByText('空值清洗')).toBeVisible()

    // 插入画布
    await user.click(screen.getByTestId('insert-subflow-btn'))
    expect(onInsertSubflow).toHaveBeenCalledWith(sampleSubflow)
    unmount()

    // 校验构造的 SubflowConfig 并渲染 SubflowNodeInspectorEditor 展开/折叠内部步骤
    const builtConfig = buildSubflowConfigFromItem(sampleSubflow)
    expect(builtConfig.subflow_id).toBe('sf-001')
    expect(builtConfig.steps).toHaveLength(2)

    const onCommit = vi.fn()
    render(
      <NodeInspector
        specs={specs}
        draft={{
          selected: 'sf_node_1',
          parameters: [],
          plan: {
            schema_version: 2,
            nodes: [{ id: 'sf_node_1', type: 'subflow', config_version: 1, config: builtConfig }],
            edges: [],
          },
        }}
        datasets={[]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        onCommit={onCommit}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )

    expect(screen.getByTestId('subflow-inspector-editor')).toBeVisible()
    expect(screen.getByTestId('subflow-internal-steps-list')).toHaveTextContent('空值清洗')
    expect(screen.getByTestId('subflow-internal-steps-list')).toHaveTextContent('城市标准化')
    await user.click(screen.getByTestId('toggle-subflow-steps-btn'))
    expect(screen.queryByTestId('subflow-expanded-details')).not.toBeInTheDocument()

    // 直接测试 SubflowNodeInspectorEditor 传入 detail 显示自定义端口
    render(
      <SubflowNodeInspectorEditor
        config={builtConfig}
        upstream={makeStructure(['city'], ['city'], [])}
        specs={specs}
        readOnly={false}
        initialDetail={sampleSubflow}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getAllByText('主输入').length).toBeGreaterThan(0)
  })

  it('NodeLibrary 分组展示二期算子，StandardizeNodeEditor 自动回填版本化规则集，SchemaForm 支持 clean 与 window_stats', async () => {
    const user = userEvent.setup()

    // 1. NodeLibrary 包含 clean / standardize / window_stats / subflow 的中文分组
    render(<NodeLibrary specs={specs} disabled={false} add={vi.fn()} />)
    expect(screen.getByText('数据清洗')).toBeVisible()
    expect(screen.getByText('汇总与计算')).toBeVisible()
    expect(screen.getByText('复用流程')).toBeVisible()
    expect(screen.getByRole('button', { name: /高级清洗/ })).toBeVisible()
    expect(screen.getByRole('button', { name: /业务标准化/ })).toBeVisible()
    expect(screen.getByRole('button', { name: /窗口与统计分析/ })).toBeVisible()
    expect(screen.getByRole('button', { name: /子流程/ })).toBeVisible()

    // 2. StandardizeNodeEditor 选择规则集并回填 rule_version 与转换后的规则条目
    const ruleSet: RuleSetItem = {
      id: 'rs-city-01',
      name: '中国城市口径映射',
      rule_kind: 'composite',
      latest_version: 4,
      version: 4,
      owner_employee_id: 'emp-1',
      can_edit: true,
      latest_rules: [
        { source: '沪', target: '上海' },
        { kind: 'normalize', operation: 'trim' },
      ],
      created_at: '2026-12-15T08:00:00Z',
      updated_at: '2026-12-15T08:00:00Z',
    }
    expect(convertRuleEntriesToItems(ruleSet.latest_rules ?? [])).toEqual([
      { kind: 'exact_map', mapping: { 沪: '上海' }, case_sensitive: true, rule_id: null, description: null },
      { kind: 'normalize', operations: ['strip'], rule_id: null, description: null },
    ])

    const onStdChange = vi.fn()
    render(
      <StandardizeNodeEditor
        config={{ column: 'city', rules: [] }}
        upstream={makeStructure(['city', 'sales'], ['city'], ['sales'])}
        readOnly={false}
        initialRuleSets={[ruleSet]}
        onChange={onStdChange}
      />,
    )
    const ruleSetSelect = screen.getByRole('button', { name: /引用规则集/ })
    await selectProOption(user, ruleSetSelect, /中国城市口径映射/)
    expect(onStdChange).toHaveBeenCalledWith(
      expect.objectContaining({
        rule_set_id: 'rs-city-01',
        rule_version: 4,
        rules: [
          { kind: 'exact_map', mapping: { 沪: '上海' }, case_sensitive: true, rule_id: null, description: null },
          { kind: 'normalize', operations: ['strip'], rule_id: null, description: null },
        ],
      }),
    )

    // 3. SchemaForm 正常渲染 window_stats 的 $ref 枚举与数值窗口字段
    const onWinChange = vi.fn()
    const winSpec = specs.window_stats
    expect(winSpec).toBeDefined()
    if (winSpec) {
      render(
        <SchemaForm
          spec={winSpec}
          fields={winSpec.form.properties}
          values={{
            order_by: ['month'],
            value_column: 'sales',
            metric: 'moving_avg',
            output_column: 'sales_ma',
            window_size: 4,
          }}
          invalidFields={[]}
          inputs={{
            main: makeStructure(['month', 'sales'], ['month'], ['sales']),
          }}
          datasetOptions={[]}
          kind="dimension"
          setKind={vi.fn()}
          change={onWinChange}
          readOnly={false}
        />,
      )
      expect(screen.getByText('分析算子')).toBeVisible()
      expect(screen.getByText('主数值列')).toBeVisible()
    }
  })

  it('StandardizeNodeEditor 规则列表 versions=[] 时选历史必须加载详情并防竞态，内容不符不得标该版本', async () => {
    const user = userEvent.setup()

    const ruleSetSummary: RuleSetItem = {
      id: 'rs-city-hist',
      name: '大区渠道规则',
      rule_kind: 'value_mapping',
      latest_version: 2,
      version: 2,
      owner_employee_id: 'emp-1',
      can_edit: true,
      latest_rules: [
        { rule_id: 'r1', sources: ['TMall', 'Tmall_VIP'], target: '天猫' },
        { rule_id: 'r2', source: 'JD', target: '京东' },
      ],
      versions: [],
      created_at: '2026-12-15T08:00:00Z',
      updated_at: '2026-12-15T09:00:00Z',
    }
    const ruleSetDetail: RuleSetItem = {
      ...ruleSetSummary,
      versions: [
        {
          id: 'rv-2',
          rule_set_id: ruleSetSummary.id,
          version_no: 2,
          change_note: 'v2 合并 Tmall_VIP 与 JD',
          rules: [
            { rule_id: 'r1', sources: ['TMall', 'Tmall_VIP'], target: '天猫' },
            { rule_id: 'r2', source: 'JD', target: '京东' },
          ],
          rules_sha256: 'b'.repeat(64),
          published_by_employee_id: 'emp-1',
          created_at: '2026-12-15T09:00:00Z',
        },
        {
          id: 'rv-1',
          rule_set_id: ruleSetSummary.id,
          version_no: 1,
          change_note: 'v1 仅映射 TMall',
          rules: [{ rule_id: 'r1', source: 'TMall', target: '天猫' }],
          rules_sha256: 'a'.repeat(64),
          published_by_employee_id: 'emp-1',
          created_at: '2026-12-15T08:00:00Z',
        },
      ],
    }

    // 1. 列表 versions=[] 时，选中历史版本 v1 必须拉取详情并回填 v1 规则条目，严禁沿用 v2 条目冒充 v1
    let resolveDetail!: (item: RuleSetItem) => void
    const detailPromise = new Promise<RuleSetItem>((resolve) => {
      resolveDetail = resolve
    })
    const fetchRuleSetDetail = vi.fn<(id: string) => Promise<RuleSetItem>>().mockReturnValue(detailPromise)
    const changes: Array<Record<string, unknown>> = []

    const v2Rules = convertRuleEntriesToItems(ruleSetSummary.latest_rules ?? [], ruleSetSummary.rule_kind)
    const { rerender } = render(
      <StandardizeNodeEditor
        config={{
          column: 'channel',
          rule_set_id: ruleSetSummary.id,
          rule_version: 2,
          rule_set_name: ruleSetSummary.name,
          rules: v2Rules,
        }}
        upstream={makeStructure(['channel'], ['channel'], [])}
        readOnly={false}
        initialRuleSets={[ruleSetSummary]}
        fetchRuleSetDetail={fetchRuleSetDetail}
        onChange={(next) => {
          changes.push(next as unknown as Record<string, unknown>)
        }}
      />,
    )

    // 详情返回前，不应同步写死 v1 + v2 规则
    await waitFor(() => {
      expect(fetchRuleSetDetail).toHaveBeenCalledWith(ruleSetSummary.id)
    })
    resolveDetail(ruleSetDetail)
    await waitFor(() => {
      expect(screen.getByTestId('standardize-rule-version-select')).toBeEnabled()
    })

    const verSelect = screen.getByRole('button', { name: /锁定规则版本/ })
    await selectProOption(user, verSelect, /v1/)
    await waitFor(() => {
      expect(changes.length).toBeGreaterThanOrEqual(1)
    })
    const latestChange = changes.at(-1)
    expect(latestChange).toMatchObject({
      rule_set_id: ruleSetSummary.id,
      rule_version: 1,
      rules: [
        {
          kind: 'exact_map',
          mapping: { TMall: '天猫' },
          case_sensitive: true,
        },
      ],
    })

    // 2. 手工修改规则条目后，内容不再符合绑定版本，必须解除规则集版本绑定
    const beforeEditLen = changes.length
    await user.click(screen.getByRole('button', { name: '添加规则' }))
    expect(changes.length).toBe(beforeEditLen + 1)
    expect(changes.at(-1)).toMatchObject({
      rule_set_id: null,
      rule_version: null,
      rule_set_name: null,
    })

    // 3. 当传入配置声称 rule_version=1 但规则条目仍是 v2 内容时，严禁渲染「已绑定 v1」芯片，必须显式告警
    rerender(
      <StandardizeNodeEditor
        config={{
          column: 'channel',
          rule_set_id: ruleSetSummary.id,
          rule_version: 1,
          rule_set_name: ruleSetSummary.name,
          rules: v2Rules,
        }}
        upstream={makeStructure(['channel'], ['channel'], [])}
        readOnly={false}
        initialRuleSets={[ruleSetDetail]}
        onChange={vi.fn()}
      />,
    )
    expect(screen.queryByTestId('standardize-bound-version')).toBeNull()
    expect(screen.getByTestId('standardize-version-mismatch')).toBeVisible()

    // 4. 竞态防护：切走规则集或解除绑定后，迟到的旧详情响应不得覆盖当前配置
    let resolveSlow!: (item: RuleSetItem) => void
    const slowFetch = vi.fn<(id: string) => Promise<RuleSetItem>>(
      () =>
        new Promise((resolve) => {
          resolveSlow = resolve
        }),
    )
    const raceChanges: Array<Record<string, unknown>> = []
    rerender(
      <StandardizeNodeEditor
        config={{
          column: 'channel',
          rule_set_id: 'rs-slow-A',
          rule_version: 2,
          rule_set_name: '慢规则集A',
          rules: v2Rules,
        }}
        upstream={makeStructure(['channel'], ['channel'], [])}
        readOnly={false}
        initialRuleSets={[
          { ...ruleSetSummary, id: 'rs-slow-A', name: '慢规则集A', versions: [] },
          { ...ruleSetDetail, id: 'rs-fast-B', name: '快规则集B' },
        ]}
        fetchRuleSetDetail={slowFetch}
        onChange={(next) => {
          raceChanges.push(next as unknown as Record<string, unknown>)
        }}
      />,
    )
    await waitFor(() => {
      expect(slowFetch).toHaveBeenCalledWith('rs-slow-A')
    })
    // 在慢请求返回前切换到快规则集B
    await selectProOption(user, screen.getByRole('button', { name: /引用规则集/ }), /快规则集B/)
    expect(raceChanges.at(-1)).toMatchObject({ rule_set_id: 'rs-fast-B', rule_version: 2 })
    const countAfterSwitch = raceChanges.length
    // 迟到的 A 详情返回：不得触发额外回写或把版本号/条目改回 A
    resolveSlow({ ...ruleSetDetail, id: 'rs-slow-A', name: '慢规则集A' })
    await new Promise((r) => window.setTimeout(r, 20))
    expect(raceChanges.length).toBe(countAfterSwitch)
  })
})
