import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState, type ReactElement } from 'react'
import { describe, expect, it, vi } from 'vitest'

import {
  ErrorCode,
  type CanvasVersionDiff,
  type CanvasVersionItem,
  type DatasetItem,
  type NodeDiffInspectResponse,
  type NodeResult,
  type Plan,
  type RuleMappingRecommendResponse,
  type RuleSetItem,
  type SubflowItem,
} from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { Chart } from '@/components/charts/Chart'
import { ApiError } from '@/lib/api-client'
import {
  RuleRecommendModal,
  type RecommendRuleMappingsApi,
} from '@/features/analysis-deliverables/rules/RuleRecommendModal'
import { computeBranchAttribution } from './branchAttribution'
import { BranchCompareDrawer, computeBranchComparison, type BranchCompareOption } from './BranchCompareDrawer'
import { cloneBranchAsComparison, createWorkspace, runPorts, type Draft, type PortResult } from './model'
import { NodeDiffPanel, type InspectNodeDiffFn, type PreparedExcelDiffInputs } from './NodeDiffPanel'
import { SubflowNodeInspectorEditor } from './Phase2NodeEditors'
import { ResultDock } from './ResultDock'
import { ResultPanel } from './ResultPanel'
import { catalogue } from './schema'
import { buildSubflowConfigFromItem, SubflowModal, type SubflowModalApi } from './SubflowModal'
import { VersionHistoryDrawer, type CanvasVersionHistoryApi } from './VersionHistoryDrawer'

vi.mock('@/components/charts/Chart', () => ({ Chart: vi.fn(() => <div data-testid="mock-echarts">已绘图</div>) }))
vi.mock('./extendedCharts', () => ({ registerExtendedCharts: vi.fn() }))

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const salesDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000001',
  name: '门店销售明细',
  kind: 'file',
  version: 2,
  input_version: 3,
  person_related: false,
  columns: { store: 'dimension', region: 'dimension', brand: 'dimension', price: 'measure', cost: 'measure' },
  group_by: ['store', 'region', 'brand'],
  filterable: ['store', 'region', 'brand', 'price', 'cost'],
  masked_columns: [],
  can_edit: true,
}

const inventoryDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000002',
  name: '库存补充表',
  kind: 'file',
  version: 1,
  input_version: 1,
  person_related: false,
  columns: { store: 'dimension', qty: 'measure', category: 'dimension' },
  group_by: ['store', 'category'],
  filterable: ['store', 'qty', 'category'],
  masked_columns: [],
  can_edit: true,
}

const personDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000003',
  name: '涉人员工台账',
  kind: 'file',
  version: 1,
  input_version: null,
  person_related: true,
  columns: { department_name: 'dimension', salary: 'measure' },
  group_by: ['department_name'],
  filterable: ['department_name', 'salary'],
  masked_columns: [],
  can_edit: true,
}

function renderWithQuery(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const utils = render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>)
  return {
    ...utils,
    rerenderWithQuery: (nextUi: ReactElement) => {
      utils.rerender(<QueryClientProvider client={client}>{nextUi}</QueryClientProvider>)
    },
  }
}

function makePortResult(
  nodeId: string,
  rows: Array<Record<string, string | number | null>>,
  cols?: Record<string, string>,
): PortResult {
  return {
    node_id: nodeId,
    port: 'output',
    columns: cols ?? { store: 'String', avg_price: 'Float64' },
    dimensions: ['store'],
    rows,
    row_count: rows.length,
    truncated: false,
    suppressed: false,
    schema_only: false,
    protected_display: null,
    small_groups: 0,
    min_group_size: 5,
    evidence: null,
  }
}

describe('Batch 4 / BL-013：节点逐行差异核查面板（分页令牌、代次取消、清旧数据、Excel 单次票据）', () => {
  it('翻页透传 snapshot_token 与新 run_id；409 冲突和 403 撤权均立即清空旧行且支持一键重载', async () => {
    const user = userEvent.setup()
    const tokenV1 = 'a'.repeat(64)
    const tokenV2 = 'b'.repeat(64)
    const inspectApi = vi
      .fn<InspectNodeDiffFn>()
      .mockResolvedValueOnce({
        run_id: '00000000-0000-4000-8000-100000000001',
        node_id: 'dedup_1',
        node_type: 'deduplicate',
        supported: true,
        protected_blocked: false,
        available_categories: ['removed'],
        active_category: 'removed',
        counts: { removed: 25, input_rows: 100, output_rows: 75 },
        columns: { order_id: 'String', price: 'Float64' },
        highlight_columns: ['order_id'],
        page: 1,
        page_size: 20,
        total: 25,
        snapshot_token: tokenV1,
        rows: [
          {
            row_index: 4,
            category: 'removed',
            reason: '重复键被去重移除',
            values: { order_id: 'ORD-DUP-1', price: 88 },
            changes: [],
          },
        ],
      })
      .mockRejectedValueOnce(
        new ApiError(409, {
          code: ErrorCode.OBJECT_VERSION_CONFLICT,
          message: '输入批次已变动',
          detail: { conflict_kind: 'node_diff_snapshot_changed' },
        }),
      )
      .mockResolvedValueOnce({
        run_id: '00000000-0000-4000-8000-100000000003',
        node_id: 'dedup_1',
        node_type: 'deduplicate',
        supported: true,
        protected_blocked: false,
        available_categories: ['removed'],
        active_category: 'removed',
        counts: { removed: 5, input_rows: 105, output_rows: 100 },
        columns: { order_id: 'String', price: 'Float64' },
        highlight_columns: ['order_id'],
        page: 1,
        page_size: 20,
        total: 5,
        snapshot_token: tokenV2,
        rows: [
          {
            row_index: 9,
            category: 'removed',
            reason: '新批次重复键移除',
            values: { order_id: 'ORD-NEW-9', price: 99 },
            changes: [],
          },
        ],
      })

    render(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000100',
          canvasVersion: 3,
          candidate: false,
          nodeId: 'dedup_1',
          nodeType: 'deduplicate',
          port: 'output',
          hasPriorPreview: true,
        }}
        inspectApi={inspectApi}
      />,
    )

    expect(await screen.findByText('ORD-DUP-1')).toBeVisible()
    expect(screen.getByTestId('node-diff-live-badge')).toHaveTextContent('本次实时重新核查')

    // 翻至第 2 页：必须回传第 1 页签发的 snapshot_token，并生成新的 run_id
    await user.click(screen.getByTestId('node-diff-next-page'))

    // 409 冲突后旧行 ORD-DUP-1 必须立即清空，绝不残留旧页数据
    expect(await screen.findByTestId('node-diff-snapshot-conflict')).toBeVisible()
    expect(screen.queryByText('ORD-DUP-1')).toBeNull()

    const call1 = inspectApi.mock.calls[0]?.[0]
    const call2 = inspectApi.mock.calls[1]?.[0]
    expect(call1?.version).toBe(3)
    expect(call2?.expected_snapshot_token).toBe(tokenV1)
    expect(call2?.run_id).toBeTruthy()
    expect(call2?.run_id).not.toBe(call1?.run_id)

    // 一键从第 1 页重新核查恢复最新数据
    await user.click(screen.getByTestId('node-diff-conflict-reload-btn'))
    expect(await screen.findByText('ORD-NEW-9')).toBeVisible()
    expect(inspectApi.mock.calls[2]?.[0].expected_snapshot_token).toBeUndefined()
  })

  it('临时 Excel 上游每页均通过 prepareExcelInputs 申请新 run_id 与单次票据，绝不复用旧票据', async () => {
    const user = userEvent.setup()
    let seq = 0
    const prepareExcelInputs = vi.fn((): Promise<PreparedExcelDiffInputs | null> => {
      seq += 1
      return Promise.resolve({
        run_id: `00000000-0000-4000-8000-20000000000${String(seq)}`,
        excel_inputs: { excel_root: `ticket-once-${String(seq)}` },
      })
    })
    const inspectApi = vi.fn<InspectNodeDiffFn>().mockImplementation((req) =>
      Promise.resolve({
        run_id: req.run_id ?? '00000000-0000-4000-8000-200000000099',
        node_id: 'flt_1',
        node_type: 'filter',
        supported: true,
        protected_blocked: false,
        available_categories: ['removed'],
        active_category: 'removed',
        counts: { removed: 30, input_rows: 50, output_rows: 20 },
        columns: { sku: 'String' },
        highlight_columns: ['sku'],
        page: req.page ?? 1,
        page_size: 20,
        total: 30,
        snapshot_token: 'c'.repeat(64),
        rows: [
          {
            row_index: req.page === 2 ? 21 : 1,
            category: 'removed',
            reason: '未满足筛选条件',
            values: { sku: req.page === 2 ? 'SKU-P2' : 'SKU-P1' },
            changes: [],
          },
        ],
      }),
    )

    render(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000101',
          canvasVersion: 2,
          candidate: false,
          nodeId: 'flt_1',
          nodeType: 'filter',
          port: 'output',
          hasExcelUpstream: true,
          prepareExcelInputs,
        }}
        inspectApi={inspectApi}
      />,
    )

    expect(await screen.findByText('SKU-P1')).toBeVisible()
    await user.click(screen.getByTestId('node-diff-next-page'))
    expect(await screen.findByText('SKU-P2')).toBeVisible()

    expect(prepareExcelInputs).toHaveBeenCalledTimes(2)
    expect(inspectApi.mock.calls[0]?.[0].run_id).toBe('00000000-0000-4000-8000-200000000001')
    expect(inspectApi.mock.calls[0]?.[0].excel_inputs).toEqual({ excel_root: 'ticket-once-1' })
    expect(inspectApi.mock.calls[1]?.[0].run_id).toBe('00000000-0000-4000-8000-200000000002')
    expect(inspectApi.mock.calls[1]?.[0].excel_inputs).toEqual({ excel_root: 'ticket-once-2' })
  })

  it('正式模式缺少 canvasVersion 时 Fail-Fast 绝不假默认 version=1；切类取消前序在途请求且 403 清空旧行', async () => {
    const user = userEvent.setup()
    const inspectFailFast = vi.fn<InspectNodeDiffFn>()
    const { unmount } = render(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000102',
          canvasVersion: null,
          candidate: false,
          nodeId: 'flt_1',
          nodeType: 'filter',
          port: 'output',
        }}
        inspectApi={inspectFailFast}
      />,
    )
    expect(await screen.findByTestId('node-diff-error')).toHaveTextContent('版本号缺失')
    expect(inspectFailFast).not.toHaveBeenCalled()
    unmount()

    // 验证切类中止前序请求与 403 撤权清旧行
    const slowCatHolder: { resolve?: (v: NodeDiffInspectResponse) => void } = {}
    const signals: AbortSignal[] = []
    const inspectApi = vi.fn<InspectNodeDiffFn>((req, opts) => {
      if (opts?.signal) signals.push(opts.signal)
      if (req.category === 'auto') {
        return Promise.resolve({
          run_id: req.run_id ?? '00000000-0000-4000-8000-300000000001',
          node_id: 'std_1',
          node_type: 'standardize',
          supported: true,
          protected_blocked: false,
          available_categories: ['modified', 'unmatched'],
          active_category: 'modified',
          counts: { modified: 2, unmatched: 1, input_rows: 10, output_rows: 10 },
          columns: { brand: 'String' },
          highlight_columns: ['brand'],
          page: 1,
          page_size: 20,
          total: 2,
          snapshot_token: 'd'.repeat(64),
          rows: [
            {
              row_index: 1,
              category: 'modified',
              reason: '规则映射替换',
              values: { brand: 'A牌' },
              changes: [{ column: 'brand', before: 'a牌', after: 'A牌' }],
            },
          ],
        })
      }
      if (req.category === 'unmatched') {
        return new Promise<NodeDiffInspectResponse>((resolve) => {
          slowCatHolder.resolve = resolve
        })
      }
      return Promise.reject(
        new ApiError(403, {
          code: ErrorCode.PERMISSION_DENIED,
          message: '权限已撤销',
          detail: {},
        }),
      )
    })

    render(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000102',
          canvasVersion: 4,
          candidate: false,
          nodeId: 'std_1',
          nodeType: 'standardize',
          port: 'output',
        }}
        inspectApi={inspectApi}
      />,
    )

    expect(await screen.findByText('A牌')).toBeVisible()
    // 点击 unmatched 发起慢请求，未返回前立即点 modified（触发 403）→ 慢请求信号被 abort，且迟到结果被丢弃，旧行清空
    await user.click(screen.getByTestId('node-diff-cat-unmatched'))
    await user.click(screen.getByTestId('node-diff-cat-modified'))

    expect(signals[1]?.aborted).toBe(true)
    expect(await screen.findByTestId('node-diff-error')).toHaveTextContent('缺少逐行差异核查')
    expect(screen.queryByText('A牌')).toBeNull()

    // 即使慢请求迟到 resolve，也绝不能覆盖当前错误态或回显旧行
    slowCatHolder.resolve?.({
      run_id: '00000000-0000-4000-8000-300000000099',
      node_id: 'std_1',
      node_type: 'standardize',
      supported: true,
      protected_blocked: false,
      available_categories: ['modified', 'unmatched'],
      active_category: 'unmatched',
      counts: { modified: 2, unmatched: 1 },
      columns: { brand: 'String' },
      highlight_columns: ['brand'],
      page: 1,
      page_size: 20,
      total: 1,
      snapshot_token: 'd'.repeat(64),
      rows: [
        {
          row_index: 5,
          category: 'unmatched',
          reason: '未匹配迟到项',
          values: { brand: 'STALE-LATE' },
          changes: [],
        },
      ],
    })
    await waitFor(() => {
      expect(screen.queryByText('STALE-LATE')).toBeNull()
    })
  })

  it('切换运行参数时立即重置旧行与旧快照令牌，从第 1 页重新发起核查', async () => {
    const inspectApi = vi.fn<InspectNodeDiffFn>().mockImplementation((req) => {
      const rawRegion = req.parameters?.region
      const regionVal = typeof rawRegion === 'string' ? rawRegion : ''
      return Promise.resolve({
        run_id: req.run_id ?? '00000000-0000-4000-8000-400000000001',
        node_id: 'flt_p',
        node_type: 'filter',
        supported: true,
        protected_blocked: false,
        available_categories: ['removed'],
        active_category: 'removed',
        counts: { removed: 1, input_rows: 10, output_rows: 9 },
        columns: { region: 'String' },
        highlight_columns: ['region'],
        page: 1,
        page_size: 20,
        total: 1,
        snapshot_token: regionVal === '华南' ? 'f'.repeat(64) : 'e'.repeat(64),
        rows: [
          {
            row_index: 2,
            category: 'removed',
            reason: `参数筛选移除(${regionVal})`,
            values: { region: `ROW-${regionVal}` },
            changes: [],
          },
        ],
      })
    })

    const { rerender } = render(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000105',
          canvasVersion: 2,
          candidate: false,
          nodeId: 'flt_p',
          nodeType: 'filter',
          port: 'output',
          parameters: { region: '华东' },
        }}
        inspectApi={inspectApi}
      />,
    )

    expect(await screen.findByText('ROW-华东')).toBeVisible()

    rerender(
      <NodeDiffPanel
        context={{
          canvasId: '00000000-0000-4000-8000-000000000105',
          canvasVersion: 2,
          candidate: false,
          nodeId: 'flt_p',
          nodeType: 'filter',
          port: 'output',
          parameters: { region: '华南' },
        }}
        inspectApi={inspectApi}
      />,
    )

    expect(await screen.findByText('ROW-华南')).toBeVisible()
    expect(screen.queryByText('ROW-华东')).toBeNull()
    expect(inspectApi.mock.calls[1]?.[0].expected_snapshot_token).toBeUndefined()
    expect(inspectApi.mock.calls[1]?.[0].parameters).toEqual({ region: '华南' })
  })
})

describe('Batch 4 / BL-014A：双分支口径差异自动归因（含 avg(sum)、并行分支与顺序反例）', () => {
  it('同源同列「先组均值再平均 vs 直接明细平均」正确归因且不含「辛普森效应」误称', () => {
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
        {
          id: 'agg_store',
          type: 'aggregate',
          config_version: 1,
          config: { groups: ['store'], measures: [{ op: 'avg', column: 'price', alias: 'store_avg' }] },
        },
        {
          id: 'agg_two_stage',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'store_avg', alias: 'avg_price' }] },
        },
        {
          id: 'agg_direct',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
        },
      ],
      edges: [
        { id: 'e1', source: 'src', source_port: 'output', target: 'agg_store', target_port: 'main', ordinal: 0 },
        {
          id: 'e2',
          source: 'agg_store',
          source_port: 'output',
          target: 'agg_two_stage',
          target_port: 'main',
          ordinal: 0,
        },
        { id: 'e3', source: 'src', source_port: 'output', target: 'agg_direct', target_port: 'main', ordinal: 0 },
      ],
    }

    const report = computeBranchComparison(
      makePortResult('agg_two_stage', [{ avg_price: 20 }], { avg_price: 'Float64' }),
      makePortResult('agg_direct', [{ avg_price: 22.5 }], { avg_price: 'Float64' }),
    )
    const attribution = computeBranchAttribution({
      plan,
      leftNodeId: 'agg_two_stage',
      rightNodeId: 'agg_direct',
      report,
      specs,
      datasets: [salesDataset],
    })

    expect(attribution.confirmedDiffs.some((d) => d.id === 'two-stage-avg-diff')).toBe(true)
    expect(attribution.unverifiedHypotheses.some((h) => h.id === 'hyp-group-weighting')).toBe(true)
    const allText = JSON.stringify(attribution)
    expect(allText).not.toContain('辛普森')
    expect(allText).toContain('price')

    // 验证 BranchCompareDrawer 将「已证实结构差异」与「待验证可能成因」明确分区展示
    const options: BranchCompareOption[] = [
      {
        key: 'agg_two_stage:output',
        nodeId: 'agg_two_stage',
        port: 'output',
        label: '两阶段均值',
        result: makePortResult('agg_two_stage', [{ avg_price: 20 }], { avg_price: 'Float64' }),
      },
      {
        key: 'agg_direct:output',
        nodeId: 'agg_direct',
        port: 'output',
        label: '直接明细均值',
        result: makePortResult('agg_direct', [{ avg_price: 22.5 }], { avg_price: 'Float64' }),
      },
    ]
    render(
      <BranchCompareDrawer
        isOpen
        onClose={vi.fn()}
        options={options}
        plan={plan}
        specs={specs}
        datasets={[salesDataset]}
      />,
    )
    expect(screen.getByTestId('branch-attribution-confirmed')).toHaveTextContent('先组均值再平均')
    expect(screen.getByTestId('branch-attribution-hypotheses')).toHaveTextContent('非已证实因果')
  })

  it('反例：avg(sum) 绝不误判为「先组均值再平均」，降级展示纯聚合配置差异', () => {
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
        {
          id: 'agg_sum',
          type: 'aggregate',
          config_version: 1,
          config: { groups: ['store'], measures: [{ op: 'sum', column: 'price', alias: 'store_total' }] },
        },
        {
          id: 'agg_avg_of_sum',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'store_total', alias: 'avg_price' }] },
        },
        {
          id: 'agg_direct',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
        },
      ],
      edges: [
        { id: 'e1', source: 'src', source_port: 'output', target: 'agg_sum', target_port: 'main', ordinal: 0 },
        {
          id: 'e2',
          source: 'agg_sum',
          source_port: 'output',
          target: 'agg_avg_of_sum',
          target_port: 'main',
          ordinal: 0,
        },
        { id: 'e3', source: 'src', source_port: 'output', target: 'agg_direct', target_port: 'main', ordinal: 0 },
      ],
    }

    const report = computeBranchComparison(
      makePortResult('agg_avg_of_sum', [{ avg_price: 500 }], { avg_price: 'Float64' }),
      makePortResult('agg_direct', [{ avg_price: 50 }], { avg_price: 'Float64' }),
    )
    const attribution = computeBranchAttribution({
      plan,
      leftNodeId: 'agg_avg_of_sum',
      rightNodeId: 'agg_direct',
      report,
      specs,
      datasets: [salesDataset],
    })

    expect(attribution.confirmedDiffs.some((d) => d.id === 'two-stage-avg-diff')).toBe(false)
    expect(attribution.confirmedDiffs.some((d) => d.id === 'agg-diff')).toBe(true)
    expect(JSON.stringify(attribution)).not.toContain('先组均值再平均')
  })

  it('反例：join 合并的不相关并行分支聚合绝不误判为「先组均值再平均」', () => {
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'src1', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
        { id: 'src2', type: 'dataset', config_version: 1, config: { dataset_id: inventoryDataset.id } },
        {
          id: 'agg_parallel',
          type: 'aggregate',
          config_version: 1,
          config: { groups: ['store'], measures: [{ op: 'avg', column: 'price', alias: 'store_avg' }] },
        },
        {
          id: 'join_1',
          type: 'join',
          config_version: 1,
          config: { left_key: 'store', right_key: 'store', how: 'inner' },
        },
        {
          id: 'agg_after_join',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'qty', alias: 'avg_val' }] },
        },
        {
          id: 'agg_direct',
          type: 'aggregate',
          config_version: 1,
          config: { groups: [], measures: [{ op: 'avg', column: 'price', alias: 'avg_val' }] },
        },
      ],
      edges: [
        { id: 'e1', source: 'src1', source_port: 'output', target: 'agg_parallel', target_port: 'main', ordinal: 0 },
        { id: 'e2', source: 'agg_parallel', source_port: 'output', target: 'join_1', target_port: 'left', ordinal: 0 },
        { id: 'e3', source: 'src2', source_port: 'output', target: 'join_1', target_port: 'right', ordinal: 0 },
        {
          id: 'e4',
          source: 'join_1',
          source_port: 'output',
          target: 'agg_after_join',
          target_port: 'main',
          ordinal: 0,
        },
        { id: 'e5', source: 'src1', source_port: 'output', target: 'agg_direct', target_port: 'main', ordinal: 0 },
      ],
    }

    const attribution = computeBranchAttribution({
      plan,
      leftNodeId: 'agg_after_join',
      rightNodeId: 'agg_direct',
      specs,
      datasets: [salesDataset, inventoryDataset],
    })

    expect(attribution.confirmedDiffs.some((d) => d.id === 'two-stage-avg-diff')).toBe(false)
    expect(attribution.confirmedDiffs.some((d) => d.id === 'agg-diff')).toBe(true)
  })

  it('基于真实有向可达性判定筛选/去重先后顺序，且空值填零表述为「均值向零移动」', () => {
    // 故意打乱 plan.nodes 数组顺序，验证不依赖数组下标
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        {
          id: 'dedup_a',
          type: 'deduplicate',
          config_version: 1,
          config: { keys: ['store'], order_by: 'price', descending: true },
        },
        { id: 'flt_a', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华东' } },
        { id: 'flt_b', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华东' } },
        {
          id: 'dedup_b',
          type: 'deduplicate',
          config_version: 1,
          config: { keys: ['store'], order_by: 'price', descending: true },
        },
        { id: 'miss_b', type: 'missing_values', config_version: 1, config: { column: 'price', action: 'zero' } },
        { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
      ],
      edges: [
        // A 支：src -> flt_a -> dedup_a（先筛选后去重）
        { id: 'e1', source: 'src', source_port: 'output', target: 'flt_a', target_port: 'main', ordinal: 0 },
        { id: 'e2', source: 'flt_a', source_port: 'output', target: 'dedup_a', target_port: 'main', ordinal: 0 },
        // B 支：src -> dedup_b -> flt_b -> miss_b（先去重后筛选 + 空值填零）
        { id: 'e3', source: 'src', source_port: 'output', target: 'dedup_b', target_port: 'main', ordinal: 0 },
        { id: 'e4', source: 'dedup_b', source_port: 'output', target: 'flt_b', target_port: 'main', ordinal: 0 },
        { id: 'e5', source: 'flt_b', source_port: 'output', target: 'miss_b', target_port: 'main', ordinal: 0 },
      ],
    }

    const report = computeBranchComparison(
      makePortResult('dedup_a', [{ store: 'S1', avg_price: -10 }]),
      makePortResult('miss_b', [{ store: 'S1', avg_price: -5 }]),
    )
    const attribution = computeBranchAttribution({
      plan,
      leftNodeId: 'dedup_a',
      rightNodeId: 'miss_b',
      report,
      specs,
      datasets: [salesDataset],
    })

    const orderDiff = attribution.confirmedDiffs.find((d) => d.id === 'filter-dedup-order-diff')
    expect(orderDiff).toBeDefined()
    expect(orderDiff?.leftSummary).toBe('先筛选、后去重')
    expect(orderDiff?.rightSummary).toBe('先去重、后筛选')

    const cleanHyp = attribution.unverifiedHypotheses.find((h) => h.id === 'hyp-cleaning-outliers')
    expect(cleanHyp?.explanation).toContain('均值向零移动')
    expect(cleanHyp?.explanation).not.toContain('空值填零会拉低均值')
  })
})

describe('Batch 4 / BL-014B：一键复制为对比分支（共享来源、边上限保护、多输入 ordinal 保持）', () => {
  const ctx = { specs, datasets: [salesDataset, inventoryDataset, personDataset], schema: {} }

  it('从共享数据源一键分叉复制对比分支，保留原分支不变，并为新末端附加「（对比）」标签', () => {
    const draft: Draft = {
      selected: 'agg_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          { id: 'flt_1', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华东' } },
          {
            id: 'agg_1',
            type: 'aggregate',
            config_version: 1,
            label: '品牌均价',
            config: { groups: ['brand'], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'flt_1', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'flt_1', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    const res = cloneBranchAsComparison(draft, 'agg_1', ctx)
    expect('error' in res).toBe(false)
    if ('error' in res) return

    // 共享唯一数据源 root，仅复制 2 个非源节点
    expect(res.draft.plan.nodes.filter((n) => n.type === 'dataset')).toHaveLength(1)
    expect(res.clonedIds).toHaveLength(2)
    expect(res.draft.selected).toBe(res.clonedTerminalId)
    const clonedTerminal = res.draft.plan.nodes.find((n) => n.id === res.clonedTerminalId)
    expect(clonedTerminal?.label).toBe('品牌均价（对比）')
    // 原分支节点与配置完好无损
    expect(res.draft.plan.nodes.find((n) => n.id === 'agg_1')?.label).toBe('品牌均价')
  })

  it('反例：乱序多输入 union 边复制后严格保持原 ordinal 端口顺序；超 128 条边上限时报错且不落半截节点', () => {
    const unionDraft: Draft = {
      selected: 'union_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          { id: 'flt_east', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华东' } },
          { id: 'flt_south', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华南' } },
          { id: 'union_1', type: 'union', config_version: 1, config: {} },
        ],
        // 故意倒序存放 union 输入边（ordinal 1 在 ordinal 0 之前）
        edges: [
          {
            id: 'e_u1',
            source: 'flt_south',
            source_port: 'output',
            target: 'union_1',
            target_port: 'main',
            ordinal: 1,
          },
          { id: 'e_u0', source: 'flt_east', source_port: 'output', target: 'union_1', target_port: 'main', ordinal: 0 },
          { id: 'e_r2', source: 'root', source_port: 'output', target: 'flt_south', target_port: 'main', ordinal: 0 },
          { id: 'e_r1', source: 'root', source_port: 'output', target: 'flt_east', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    const cloned = cloneBranchAsComparison(unionDraft, 'union_1', ctx)
    expect('error' in cloned).toBe(false)
    if ('error' in cloned) return

    const clonedUnionEdges = cloned.draft.plan.edges
      .filter((e) => e.target === cloned.clonedTerminalId)
      .sort((a, b) => a.ordinal - b.ordinal)
    expect(clonedUnionEdges).toHaveLength(2)
    const firstSrc = cloned.draft.plan.nodes.find((n) => n.id === clonedUnionEdges[0]?.source)
    const secondSrc = cloned.draft.plan.nodes.find((n) => n.id === clonedUnionEdges[1]?.source)
    // ordinal 0 仍对应华东，ordinal 1 仍对应华南
    expect(firstSrc?.type === 'filter' ? firstSrc.config.value : null).toBe('华东')
    expect(secondSrc?.type === 'filter' ? secondSrc.config.value : null).toBe('华南')

    // 边数超上限（现有 127 条边 + 需复制 2 条 = 129 > 128）：必须失败且不产生半截分支
    const fillerEdges = Array.from({ length: 125 }, (_, i) => ({
      id: `filler_${String(i)}`,
      source: 'root',
      source_port: 'output',
      target: 'flt_east',
      target_port: 'main',
      ordinal: i + 1,
    }))
    const fullEdgeDraft: Draft = {
      selected: 'flt_east',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          { id: 'flt_east', type: 'filter', config_version: 1, config: { column: 'region', op: 'eq', value: '华东' } },
          { id: 'flt_2', type: 'filter', config_version: 1, config: { column: 'brand', op: 'eq', value: 'A' } },
        ],
        edges: [
          {
            id: 'e_real_1',
            source: 'root',
            source_port: 'output',
            target: 'flt_east',
            target_port: 'main',
            ordinal: 0,
          },
          {
            id: 'e_real_2',
            source: 'flt_east',
            source_port: 'output',
            target: 'flt_2',
            target_port: 'main',
            ordinal: 0,
          },
          ...fillerEdges,
        ],
      },
    }
    const overLimit = cloneBranchAsComparison(fullEdgeDraft, 'flt_2', ctx)
    expect('error' in overLimit).toBe(true)
    if ('error' in overLimit) {
      expect(overLimit.error).toContain('128')
    }
  })
})

describe('Batch 4 / BL-015：历史版本数据集/文件批次快照展示与遗留未知显式标识', () => {
  it('区分遗留未记录版本（未知）与已记录版本的数据集/批次变化对比', async () => {
    const legacyV1: CanvasVersionItem = {
      id: 'ver-1',
      canvas_id: 'cv-1',
      version: 1,
      name: '销售分析',
      note: '旧版快照',
      plan_sha256: '1'.repeat(64),
      rule_versions: {},
      dataset_versions: null,
      file_input_versions: null,
      data_versions_recorded: false,
      restored_from_version: null,
      created_by: 'emp-1',
      created_at: '2026-12-01T10:00:00Z',
    }
    const recordedV2: CanvasVersionItem = {
      id: 'ver-2',
      canvas_id: 'cv-1',
      version: 2,
      name: '销售分析',
      note: '记录批次版本',
      plan_sha256: '2'.repeat(64),
      rule_versions: {},
      dataset_versions: { [salesDataset.id]: 2 },
      file_input_versions: { [salesDataset.id]: 3 },
      data_versions_recorded: true,
      restored_from_version: null,
      created_by: 'emp-1',
      created_at: '2026-12-10T10:00:00Z',
      is_current: true,
    }
    const diffResp: CanvasVersionDiff = {
      canvas_id: 'cv-1',
      from_version: 1,
      to_version: 2,
      plan_sha256_equal: true,
      from_plan_sha256: '1'.repeat(64),
      to_plan_sha256: '2'.repeat(64),
      name_changed: false,
      from_name: '销售分析',
      to_name: '销售分析',
      is_recipe_changed: false,
      added_nodes: [],
      removed_nodes: [],
      modified_nodes: [],
      added_edges: [],
      removed_edges: [],
      parameter_changes: [],
      rule_version_changes: [],
      data_versions_comparable: false,
      dataset_version_changes: [
        {
          dataset_id: salesDataset.id,
          dataset_name: '门店销售明细',
          change_type: 'unknown',
          from_dataset_version: null,
          to_dataset_version: 2,
          from_file_input_version: null,
          to_file_input_version: 3,
        },
      ],
      summary: '版本 1 未记录输入数据版本',
    }

    const api: CanvasVersionHistoryApi = {
      listVersions: vi.fn<CanvasVersionHistoryApi['listVersions']>().mockResolvedValue({
        canvas_id: 'cv-1',
        current_version: 2,
        live_dataset_versions: { [salesDataset.id]: 2 },
        live_file_input_versions: { [salesDataset.id]: 4 },
        dataset_names: { [salesDataset.id]: '门店销售明细' },
        items: [recordedV2, legacyV1],
      }),
      diffVersions: vi.fn<CanvasVersionHistoryApi['diffVersions']>().mockResolvedValue(diffResp),
      rollbackVersion: vi.fn<CanvasVersionHistoryApi['rollbackVersion']>(),
    }

    render(
      <VersionHistoryDrawer
        isOpen
        onClose={vi.fn()}
        canvasId="cv-1"
        canvasName="销售分析"
        currentVersion={2}
        canRollback={false}
        api={api}
      />,
    )

    expect(await screen.findByText(/历史未记录（未知）/)).toBeVisible()
    expect(screen.getByText(/门店销售明细/)).toBeVisible()
    expect(await screen.findByTestId('version-diff-data-unknown')).toHaveTextContent('输入数据版本不可比')
  })
})

describe('Batch 4 / BL-019：图表纯样式与兼容类型零后端重算切换 + 上游结果复用', () => {
  it('纯样式（title/show_legend/stacked/smooth）与兼容 chart_type 切换保留结果且不标过期，非法基数或改度量则标过期', () => {
    const store = createWorkspace()
    const baseDraft: Draft = {
      selected: 'chart_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          {
            id: 'agg_1',
            type: 'aggregate',
            config_version: 1,
            config: {
              groups: ['brand'],
              measures: [
                { op: 'avg', column: 'price', alias: 'avg_price' },
                { op: 'sum', column: 'cost', alias: 'sum_cost' },
              ],
            },
          },
          {
            id: 'chart_1',
            type: 'chart',
            config_version: 1,
            config: { chart_type: 'bar', axis: 'brand', measures: ['avg_price'] },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'agg_1', source_port: 'output', target: 'chart_1', target_port: 'main', ordinal: 0 },
        ],
      },
    }
    const ctx = { specs, datasets: [salesDataset], schema: {} }
    store.getState().edit(baseDraft)
    const ports = runPorts(baseDraft.plan, ctx)
    store.getState().beginRun('run-1', ports, false)
    const aggResult: PortResult = {
      ...makePortResult(
        'agg_1',
        [
          { brand: 'A', avg_price: 100, sum_cost: 60 },
          { brand: 'B', avg_price: 200, sum_cost: 120 },
        ],
        { brand: 'String', avg_price: 'Float64', sum_cost: 'Float64' },
      ),
      dimensions: ['brand'],
    }
    const chartResult = { ...aggResult, node_id: 'chart_1' }
    store.getState().finishRun(
      {
        run_id: 'run-1',
        state: 'succeeded',
        nodes: baseDraft.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded' as const, duration_ms: 10 })),
      },
      [aggResult, chartResult],
    )

    // 纯样式修改 + 兼容图表类型切换（bar -> line -> pie）：零失效，chart_1 结果原样保留
    store.getState().edit({
      ...baseDraft,
      plan: {
        ...baseDraft.plan,
        nodes: baseDraft.plan.nodes.map((n) =>
          n.id === 'chart_1' && n.type === 'chart'
            ? {
                ...n,
                config: {
                  ...n.config,
                  chart_type: 'line',
                  title: '各品牌均价趋势',
                  show_legend: false,
                  stacked: true,
                  smooth: true,
                },
              }
            : n,
        ),
      },
    })
    expect(store.getState().stale.has('chart_1')).toBe(false)
    expect(store.getState().results['chart_1:output']).toBeDefined()

    // 改为 2 个度量再切 pie（非法基数）必须标过期
    store.getState().edit({
      ...baseDraft,
      plan: {
        ...baseDraft.plan,
        nodes: baseDraft.plan.nodes.map((n) =>
          n.id === 'chart_1' && n.type === 'chart'
            ? {
                ...n,
                config: { chart_type: 'pie', axis: 'brand', measures: ['avg_price', 'sum_cost'] },
              }
            : n,
        ),
      },
    })
    expect(store.getState().stale.has('chart_1')).toBe(true)

    // 反例 1：双维热力图切普通图残留 secondary_axis → 必须标 stale 绝不保留旧结果
    const heatmapStore = createWorkspace()
    const heatmapDraft: Draft = {
      selected: 'chart_hm',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          {
            id: 'agg_hm',
            type: 'aggregate',
            config_version: 1,
            config: {
              groups: ['brand', 'region'],
              measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }],
            },
          },
          {
            id: 'chart_hm',
            type: 'chart',
            config_version: 1,
            config: { chart_type: 'heatmap', axis: 'brand', secondary_axis: 'region', measures: ['avg_price'] },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'agg_hm', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'agg_hm', source_port: 'output', target: 'chart_hm', target_port: 'main', ordinal: 0 },
        ],
      },
    }
    heatmapStore.getState().edit(heatmapDraft)
    heatmapStore.getState().beginRun('run-hm', runPorts(heatmapDraft.plan, ctx), false)
    const hmRes: PortResult = {
      node_id: 'agg_hm',
      port: 'output',
      columns: { brand: 'String', region: 'String', avg_price: 'Float64' },
      dimensions: ['brand', 'region'],
      rows: [{ brand: 'A', region: '华东', avg_price: 100 }],
      row_count: 1,
      truncated: false,
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
      evidence: null,
    }
    heatmapStore.getState().finishRun(
      {
        run_id: 'run-hm',
        state: 'succeeded',
        nodes: heatmapDraft.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded' as const, duration_ms: 5 })),
      },
      [hmRes, { ...hmRes, node_id: 'chart_hm' }],
    )
    heatmapStore.getState().edit({
      ...heatmapDraft,
      plan: {
        ...heatmapDraft.plan,
        nodes: heatmapDraft.plan.nodes.map((n) =>
          n.id === 'chart_hm' && n.type === 'chart'
            ? { ...n, config: { ...n.config, chart_type: 'bar' } } // 残留 secondary_axis: 'region'
            : n,
        ),
      },
    })
    expect(heatmapStore.getState().stale.has('chart_hm')).toBe(true)
    expect(heatmapStore.getState().results['chart_hm:output']).toBeUndefined()

    // 反例 2 & 3：无轴单指标卡切漏斗 / 无维度单度量切热力图 → 均必须标 stale
    for (const invalidTarget of ['funnel', 'heatmap'] as const) {
      const kpiStore = createWorkspace()
      const kpiDraft: Draft = {
        selected: 'chart_kpi',
        parameters: [],
        plan: {
          schema_version: 2,
          nodes: [
            { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
            {
              id: 'agg_kpi',
              type: 'aggregate',
              config_version: 1,
              config: { groups: [], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
            },
            {
              id: 'chart_kpi',
              type: 'chart',
              config_version: 1,
              config: { chart_type: 'kpi', axis: null, measures: ['avg_price'] },
            },
          ],
          edges: [
            { id: 'e1', source: 'root', source_port: 'output', target: 'agg_kpi', target_port: 'main', ordinal: 0 },
            {
              id: 'e2',
              source: 'agg_kpi',
              source_port: 'output',
              target: 'chart_kpi',
              target_port: 'main',
              ordinal: 0,
            },
          ],
        },
      }
      kpiStore.getState().edit(kpiDraft)
      kpiStore.getState().beginRun('run-kpi', runPorts(kpiDraft.plan, ctx), false)
      const kpiRes: PortResult = {
        node_id: 'agg_kpi',
        port: 'output',
        columns: { avg_price: 'Float64' },
        dimensions: [],
        rows: [{ avg_price: 150 }],
        row_count: 1,
        truncated: false,
        suppressed: false,
        schema_only: false,
        protected_display: null,
        small_groups: 0,
        min_group_size: 5,
        evidence: null,
      }
      kpiStore.getState().finishRun(
        {
          run_id: 'run-kpi',
          state: 'succeeded',
          nodes: kpiDraft.plan.nodes.map((n) => ({ node_id: n.id, state: 'succeeded' as const, duration_ms: 5 })),
        },
        [kpiRes, { ...kpiRes, node_id: 'chart_kpi' }],
      )
      kpiStore.getState().edit({
        ...kpiDraft,
        plan: {
          ...kpiDraft.plan,
          nodes: kpiDraft.plan.nodes.map((n) =>
            n.id === 'chart_kpi' && n.type === 'chart'
              ? { ...n, config: { ...n.config, chart_type: invalidTarget } }
              : n,
          ),
        },
      })
      expect(kpiStore.getState().stale.has('chart_kpi')).toBe(true)
      expect(kpiStore.getState().results['chart_kpi:output']).toBeUndefined()
    }
  })

  it('ResultPanel 将 title / show_legend / stacked / smooth 准确写入 ECharts 配置，ResultDock 零重算复用上游汇总结果', async () => {
    const user = userEvent.setup()
    vi.mocked(Chart).mockClear()
    const aggResult: NodeResult = {
      node_id: 'agg_1',
      port: 'output',
      columns: { brand: 'String', avg_price: 'Float64' },
      dimensions: ['brand'],
      rows: [
        { brand: 'A', avg_price: 100 },
        { brand: 'B', avg_price: 200 },
      ],
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
    }

    const { unmount } = render(
      <ResultPanel
        node={{
          id: 'chart_1',
          type: 'chart',
          config_version: 1,
          config: {
            chart_type: 'line',
            axis: 'brand',
            measures: ['avg_price'],
            title: '品牌均价曲线',
            show_legend: false,
            stacked: true,
            smooth: true,
          },
        }}
        result={aggResult}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(vi.mocked(Chart).mock.lastCall?.[0].option).toMatchObject({
      title: { text: '品牌均价曲线' },
      legend: { show: false },
      series: [{ type: 'line', stack: 'total', smooth: true }],
    })
    unmount()

    // ResultDock 在 chart_1 自身无缓存时直接复用上游 agg_1 的非过期结果，且快捷切图零后端预览调用
    const previewSpy = vi.fn()
    const onQuickChartChange = vi.fn()
    const dockDraft: Draft = {
      selected: 'chart_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
          {
            id: 'agg_1',
            type: 'aggregate',
            config_version: 1,
            config: { groups: ['brand'], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
          },
          {
            id: 'chart_1',
            type: 'chart',
            config_version: 1,
            config: { chart_type: 'bar', axis: 'brand', measures: ['avg_price'] },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'agg_1', source_port: 'output', target: 'chart_1', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    render(
      <ResultDock
        draft={dockDraft}
        specs={specs}
        datasets={[salesDataset]}
        schema={{}}
        results={{ 'agg_1:output': aggResult }}
        inspectInput={vi.fn()}
        select={vi.fn()}
        preview={previewSpy}
        onQuickChartChange={onQuickChartChange}
        progress={[]}
        stale={new Set()}
        running={false}
        disabled={false}
      />,
    )

    expect(screen.getByTestId('mock-echarts')).toBeVisible()
    await user.click(screen.getByTestId('quick-chart-type-line'))
    expect(onQuickChartChange).toHaveBeenCalledWith('chart_1', { chart_type: 'line', secondary_axis: null })
    expect(previewSpy).not.toHaveBeenCalled()
  })
})

describe('Batch 4 / BL-011：参数化子流程创建、必填参数校验与显式绑定上游参数', () => {
  const paramSubflow: SubflowItem = {
    id: 'sf-param-1',
    name: '高价品牌筛选子流程',
    description: '带数值阈值与地区参数的子流程',
    project_id: null,
    version: 1,
    input_ports: [{ name: 'main', label: '主输入', node_id: 'flt_p', port: 'main', required: true }],
    output_ports: [{ name: 'output', label: '主输出', node_id: 'flt_p', port: 'output', required: false }],
    parameters: [
      { name: 'min_price', kind: 'number', default_value: 100 },
      { name: 'target_region', kind: 'dimension', default_value: null },
    ],
    definition: {
      schema_version: 2,
      nodes: [
        {
          id: 'flt_p',
          type: 'filter',
          config_version: 1,
          label: '价格阈值',
          config: { column: 'price', op: 'gt', parameter: 'min_price' },
        },
      ],
      edges: [],
    },
    rule_versions: {},
    owner_employee_id: 'emp-1',
    created_at: '2026-12-10T10:00:00Z',
    updated_at: '2026-12-10T10:00:00Z',
    can_edit: true,
  }

  it('无默认值且未显式绑定上游参数时插入前拦截报错；填值后写入 parameter_values；创建时提交 parameters 定义', async () => {
    const user = userEvent.setup()
    const onInsertSubflow = vi.fn()
    const api: SubflowModalApi = {
      listSubflows: vi.fn<SubflowModalApi['listSubflows']>().mockResolvedValue({
        items: [paramSubflow],
        can_create: true,
      }),
      getSubflow: vi.fn<SubflowModalApi['getSubflow']>().mockResolvedValue(paramSubflow),
      createSubflow: vi.fn<SubflowModalApi['createSubflow']>().mockResolvedValue({ id: 'sf-new', version: 1 }),
      deleteSubflow: vi.fn<SubflowModalApi['deleteSubflow']>().mockResolvedValue(undefined),
    }

    const canvasPlan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: salesDataset.id } },
        {
          id: 'flt_1',
          type: 'filter',
          config_version: 1,
          config: { column: 'price', op: 'gt', parameter: 'min_price' },
        },
      ],
      edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'flt_1', target_port: 'main', ordinal: 0 }],
    }

    const { unmount } = render(
      <SubflowModal
        isOpen
        onClose={vi.fn()}
        plan={canvasPlan}
        planParameters={[
          { name: 'min_price', kind: 'number', default_value: 200 },
          { name: 'target_region', kind: 'dimension' },
        ]}
        specs={specs}
        canInsert
        api={api}
        onInsertSubflow={onInsertSubflow}
      />,
    )

    expect(await screen.findByTestId('subflow-insert-params-section')).toBeVisible()
    // min_price 自动带出默认值 100，target_region 无默认值且未勾选绑定上游 → 点击插入必须拦截报错，防止意外继承同名参数
    await user.click(screen.getByTestId('insert-subflow-btn'))
    expect(screen.getByTestId('subflow-error-alert')).toHaveTextContent('无默认值且未显式绑定上游参数')
    expect(onInsertSubflow).not.toHaveBeenCalled()

    // 显式填写 target_region 并覆写 min_price 后成功插入
    const minPriceInput = screen.getByTestId('subflow-insert-param-min_price')
    await user.clear(minPriceInput)
    await user.type(minPriceInput, '350')
    await user.type(screen.getByTestId('subflow-insert-param-target_region'), '华东')
    await user.click(screen.getByTestId('insert-subflow-btn'))

    expect(onInsertSubflow).toHaveBeenCalledWith(paramSubflow, {
      parameter_values: { min_price: 350, target_region: '华东' },
    })

    // 校验 buildSubflowConfigFromItem 与 SubflowNodeInspectorEditor 编辑 parameter_values
    const builtCfg = buildSubflowConfigFromItem(paramSubflow, {
      parameter_values: { min_price: 350, target_region: '华东' },
    })
    expect(builtCfg.parameter_values).toEqual({ min_price: 350, target_region: '华东' })
    unmount()

    // 验证创建子流程时自动带出步骤引用参数并提交非空 parameters
    const { unmount: unmountCreateModal } = render(
      <SubflowModal
        isOpen
        onClose={vi.fn()}
        plan={canvasPlan}
        planParameters={[{ name: 'min_price', kind: 'number', default_value: 200 }]}
        specs={specs}
        canInsert
        api={api}
        onInsertSubflow={vi.fn()}
      />,
    )
    await screen.findByTestId('subflow-detail-panel')
    await user.click(screen.getByRole('tab', { name: '从当前画布保存为子流程' }))
    await user.type(screen.getByLabelText('子流程名称'), '新建参数化子流程')
    expect(screen.getByTestId('subflow-param-name-0')).toHaveValue('min_price')
    expect(screen.getByTestId('subflow-param-default-0')).toHaveValue('200')
    await user.click(screen.getByTestId('submit-create-subflow-btn'))

    await waitFor(() => {
      expect(api.createSubflow).toHaveBeenCalledWith(
        expect.objectContaining({
          name: '新建参数化子流程',
          parameters: [{ name: 'min_price', kind: 'number', default_value: 200 }],
        }),
      )
    })
    unmountCreateModal()

    // SubflowNodeInspectorEditor 可直接修改参数取值（受控组件实时更新 parameter_values）
    const onCfgChange = vi.fn()
    function ControlledSubflowEditor() {
      const [cfg, setCfg] = useState(builtCfg)
      return (
        <SubflowNodeInspectorEditor
          config={cfg}
          upstream={{
            columns: ['price', 'region'],
            dimensions: ['region'],
            measures: ['price'],
            personal: false,
            grouped: false,
            personRelated: false,
            lookupPending: false,
            owned: true,
          }}
          specs={specs}
          readOnly={false}
          initialDetail={paramSubflow}
          onChange={(next) => {
            setCfg(next)
            onCfgChange(next)
          }}
        />
      )
    }
    render(<ControlledSubflowEditor />)
    const inspRegion = screen.getByTestId('subflow-inspector-param-target_region')
    await user.clear(inspRegion)
    await user.type(inspRegion, '华南')
    const lastCallArg = onCfgChange.mock.calls.at(-1)?.[0] as { parameter_values?: Record<string, unknown> } | undefined
    expect(lastCallArg?.parameter_values?.target_region).toBe('华南')
  })

  it('反例：含 default_value 的参数在用户显式勾选绑定画布上游参数后，绝不被 buildSubflowConfigFromItem 回填默认值覆盖上游', async () => {
    const user = userEvent.setup()
    const onInsertSubflow = vi.fn()
    const api: SubflowModalApi = {
      listSubflows: vi.fn<SubflowModalApi['listSubflows']>().mockResolvedValue({
        items: [paramSubflow],
        can_create: true,
      }),
      getSubflow: vi.fn<SubflowModalApi['getSubflow']>().mockResolvedValue(paramSubflow),
      createSubflow: vi.fn<SubflowModalApi['createSubflow']>(),
      deleteSubflow: vi.fn<SubflowModalApi['deleteSubflow']>(),
    }

    // 场景 A：全部参数（含 default_value=100 的 min_price 与无默认值的 target_region）均显式勾选绑定上游 → 透传 parameter_values: {}
    const { unmount } = render(
      <SubflowModal
        isOpen
        onClose={vi.fn()}
        planParameters={[
          { name: 'min_price', kind: 'number', default_value: 200 },
          { name: 'target_region', kind: 'dimension' },
        ]}
        specs={specs}
        canInsert
        api={api}
        onInsertSubflow={onInsertSubflow}
      />,
    )
    expect(await screen.findByTestId('subflow-insert-params-section')).toBeVisible()
    await user.click(screen.getByRole('checkbox', { name: /显式绑定当前画布同名参数 \$min_price/ }))
    await user.click(screen.getByRole('checkbox', { name: /显式绑定当前画布同名参数 \$target_region/ }))
    await user.click(screen.getByTestId('insert-subflow-btn'))

    expect(onInsertSubflow).toHaveBeenCalledWith(paramSubflow, { parameter_values: {} })
    const allBoundCfg = buildSubflowConfigFromItem(paramSubflow, { parameter_values: {} })
    expect(allBoundCfg.parameter_values).toEqual({})
    expect('min_price' in (allBoundCfg.parameter_values ?? {})).toBe(false)
    unmount()

    // 场景 B：部分绑定上游（min_price 绑定上游，target_region 填 '华东'）→ 绝不回填 min_price=100
    const mixedCfg = buildSubflowConfigFromItem(paramSubflow, { parameter_values: { target_region: '华东' } })
    expect(mixedCfg.parameter_values).toEqual({ target_region: '华东' })

    // 场景 C：未传 options.parameter_values 时，默认带出 default_value
    const defaultCfg = buildSubflowConfigFromItem(paramSubflow)
    expect(defaultCfg.parameter_values).toEqual({ min_price: 100 })
  })
})

describe('Batch 4 / BL-017：RuleRecommendModal 人工主动勾选与切换/关闭废弃在途响应', () => {
  const sampleResponse: RuleMappingRecommendResponse = {
    run_id: '00000000-0000-4000-8000-900000000001',
    dataset_id: salesDataset.id,
    column: 'brand',
    effective_model_access_level: 'sample',
    used_model_name: 'MockRuleModel',
    used_attempt: 'primary',
    sampled_distinct_count: 4,
    sample_limitation: '仅基于脱敏唯一值样本生成，须人工审阅勾选。',
    candidates: [
      {
        candidate_id: 'c1',
        sources: ['apple', 'APPLE'],
        target: 'Apple',
        confidence: 'high',
        case_sensitive: false,
        rationale: '大小写变体归一化',
        sample_count: 12,
      },
      {
        candidate_id: 'c2',
        sources: ['huawei'],
        target: 'Huawei',
        confidence: 'medium',
        case_sensitive: false,
        rationale: '常见拼写归一',
        sample_count: 8,
      },
    ],
  }

  it('返回的高/中置信候选默认全部未勾选，需人工主动勾选后才可载入编辑器（绝不自动保存）', async () => {
    const user = userEvent.setup()
    const recommendApi = vi.fn<RecommendRuleMappingsApi>().mockResolvedValue(sampleResponse)
    const onApplySelected = vi.fn()

    renderWithQuery(
      <RuleRecommendModal
        isOpen
        onClose={vi.fn()}
        datasetsOverride={[salesDataset, personDataset]}
        recommendApi={recommendApi}
        onApplySelected={onApplySelected}
      />,
    )

    await user.click(screen.getByTestId('rule-recommend-submit-btn'))
    expect(await screen.findByTestId('rule-recommend-results')).toBeVisible()

    // 严禁默认预勾高/中置信候选项，载入按钮初始必须禁用
    expect(screen.getByTestId('rule-recommend-load-create-btn')).toBeDisabled()
    expect(screen.getByText(/已人工勾选 0 \/ 共 2 条/)).toBeVisible()

    // 人工勾选 c1 后才可载入规则编辑器
    await user.click(screen.getByRole('checkbox', { name: '勾选映射至 Apple' }))
    expect(screen.getByTestId('rule-recommend-load-create-btn')).toBeEnabled()
    await user.click(screen.getByTestId('rule-recommend-load-create-btn'))

    expect(onApplySelected).toHaveBeenCalledTimes(1)
    expect(onApplySelected).toHaveBeenCalledWith(
      [
        expect.objectContaining({
          sources: ['apple', 'APPLE'],
          target: 'Apple',
          case_sensitive: false,
        }),
      ],
      'create',
    )
  })

  it('切换规则集或关闭弹窗时立即中止并废弃在途响应，防止旧候选写错目标规则', async () => {
    const user = userEvent.setup()
    const inFlightHolder: { resolve?: (resp: RuleMappingRecommendResponse) => void } = {}
    let capturedSignal: AbortSignal | undefined
    const recommendApi = vi.fn<RecommendRuleMappingsApi>((_req, opts) => {
      capturedSignal = opts?.signal
      return new Promise<RuleMappingRecommendResponse>((resolve) => {
        inFlightHolder.resolve = resolve
      })
    })

    const ruleA: RuleSetItem = {
      id: 'rule-a',
      name: '品牌规则 A',
      description: null,
      rule_kind: 'value_mapping',
      project_id: null,
      version: 1,
      latest_version: 1,
      versions: [],
      owner_employee_id: 'emp-1',
      created_at: '2026-12-01T00:00:00Z',
      updated_at: '2026-12-01T00:00:00Z',
      can_edit: true,
    }
    const ruleB: RuleSetItem = { ...ruleA, id: 'rule-b', name: '渠道规则 B' }

    const { rerenderWithQuery } = renderWithQuery(
      <RuleRecommendModal
        isOpen
        onClose={vi.fn()}
        activeRuleSet={ruleA}
        datasetsOverride={[salesDataset, inventoryDataset]}
        recommendApi={recommendApi}
        onApplySelected={vi.fn()}
      />,
    )

    await user.click(screen.getByTestId('rule-recommend-submit-btn'))
    expect(recommendApi).toHaveBeenCalledTimes(1)
    expect(capturedSignal?.aborted).toBe(false)

    // 响应返回前切换 activeRuleSet 到 ruleB → 在途请求必须立即 abort 且旧响应被废弃
    rerenderWithQuery(
      <RuleRecommendModal
        isOpen
        onClose={vi.fn()}
        activeRuleSet={ruleB}
        datasetsOverride={[salesDataset, inventoryDataset]}
        recommendApi={recommendApi}
        onApplySelected={vi.fn()}
      />,
    )
    expect(capturedSignal?.aborted).toBe(true)

    inFlightHolder.resolve?.(sampleResponse)
    await waitFor(() => {
      expect(screen.queryByTestId('rule-recommend-results')).toBeNull()
    })
  })
})
