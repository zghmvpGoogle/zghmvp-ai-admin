import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import type {
  AutonomousBudgetSummaryResponse,
  AutonomousFindingItem,
  AutonomousTaskItem,
  CanvasItem,
  DatasetItem,
  NodeResult,
  Plan,
  ProactiveInsightsResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import {
  GetAnalysisCanvas200Response,
  ListAnalysisNodeTypes200Response,
} from '@/api/generated/zod/analysis/analysis.zod'
import { createAppQueryClient } from '@/lib/query-client'
import { selectProOption } from '@/test/pro-controls-helpers'
import { AutonomousExploreDrawer, EpistemicFindingCard } from './AutonomousExploreDrawer'
import { buildAutonomousNodeProgress, extractWorkingPlan, type AutonomousLivePreviewState } from './autonomousStream'
import { CanvasHeader } from './CanvasHeader'
import type { CanvasCommand, CanvasCommandId, CanvasCommandMap } from './commands'
import {
  canConnectReason,
  nodeDisplayName,
  structure,
  validateDraft,
  type Draft,
  type PortResult,
  type Structure,
} from './model'
import { NodeInspector } from './NodeInspector'
import { NodeLibrary } from './NodeLibrary'
import {
  AnomalyDetectNodeEditor,
  AssociationRulesNodeEditor,
  MlClusterNodeEditor,
  MlSupervisedNodeEditor,
  TsForecastNodeEditor,
} from './Phase3NodeEditors'
import { ResultDock } from './ResultDock'
import { ResultPanel } from './ResultPanel'
import { buildExecuteCanvasBody } from './run'
import { allowed, catalogue, createNode, PHASE3_ML_NODE_TYPES, specFor } from './schema'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  server.resetHandlers()
})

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

function makeStructure(
  columns: string[],
  dimensions: string[],
  measures: string[],
  overrides: Partial<Structure> = {},
): Structure {
  return {
    columns,
    dimensions,
    measures,
    personal: false,
    grouped: false,
    personRelated: false,
    lookupPending: false,
    owned: true,
    ...overrides,
  }
}

const sampleDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000301',
  name: '非涉人销售表',
  kind: 'external',
  version: 1,
  can_edit: true,
  columns: {
    period: 'dimension',
    region: 'dimension',
    order_id: 'dimension',
    sku: 'dimension',
    sales: 'measure',
    cost: 'measure',
    profit: 'measure',
  },
  filterable: ['period', 'region', 'sales'],
  group_by: ['period', 'region', 'order_id', 'sku'],
  person_related: false,
}

const personDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000302',
  name: '员工涉人明细表',
  kind: 'employees',
  version: 1,
  can_edit: false,
  columns: { department_name: 'dimension', salary: 'measure' },
  filterable: ['department_name'],
  group_by: ['department_name'],
  person_related: true,
}

const savedCanvas: CanvasItem = {
  ...GetAnalysisCanvas200Response.parse(responseExamples.getAnalysisCanvas['200']),
  id: '00000000-0000-4000-8000-000000000901',
  name: '华东销售高级分析画布',
  version: 3,
  can_edit: true,
}

const ALL_FIVE_EPISTEMIC_FINDINGS: AutonomousFindingItem[] = [
  {
    category: 'fact',
    title: '源表共包含 1,280 条非涉人门店记录',
    detail: '基线画布接入 1 个非涉人外部只读数据集，时间跨度覆盖 2026-01 至 2026-12。',
    evidence_node_id: 'root',
    confidence: 'high',
  },
  {
    category: 'statistical_finding',
    title: '华东区 2026-11 销量触发 MAD Z-Score 异常',
    detail: '在阈值 3.0 下检测到 4 个异常高点，异常占比 2.8%。',
    evidence_node_id: 'anomaly_1',
    confidence: 'high',
    execution_verified: true,
  },
  {
    category: 'hypothesis',
    title: '大促促销补贴可能放大华东区短期波峰',
    detail: '异常时间点与季度促销窗口重合，建议补充渠道促销字段进一步验证。',
    evidence_node_id: 'anomaly_1',
    confidence: 'medium',
  },
  {
    category: 'recommendation',
    title: '按门店等级分组复核异常门店库存周转',
    detail: '建议在个人草稿中新增分组对比分支，区分常态增长与短期促销脉冲。',
    evidence_node_id: 'agg_1',
    confidence: 'medium',
  },
  {
    category: 'limitation',
    title: '时间序列外推未纳入突发政策与天气冲击',
    detail: '历史样本仅 12 期，长步长预测区间误差显著放大，仅供辅助研判。',
    evidence_node_id: 'forecast_1',
    confidence: 'low',
  },
]

describe('P3-06 三期 5 个受控高级分析算子注册、校验与专属配置表单', () => {
  it('NodeLibrary 在「高级分析」分组注册 5 个三期算子并展示正确中文名称', () => {
    const add = vi.fn()
    render(<NodeLibrary specs={specs} disabled={false} add={add} />)

    expect(screen.getByRole('button', { name: /高级分析/ })).toBeVisible()
    expect(screen.getByRole('button', { name: 'K-Means 聚类分群' })).toBeVisible()
    expect(screen.getByRole('button', { name: '受控分类/回归模型' })).toBeVisible()
    expect(screen.getByRole('button', { name: '异常检测' })).toBeVisible()
    expect(screen.getByRole('button', { name: '时间序列预测' })).toBeVisible()
    expect(screen.getByRole('button', { name: '关联规则挖掘' })).toBeVisible()
  })

  it('5 个三期算子默认配置合法、自动拒绝涉人输入，并正确推导输出结构与跨字段校验', () => {
    const upstream = makeStructure(
      ['period', 'region', 'order_id', 'sku', 'sales', 'cost', 'profit'],
      ['period', 'region', 'order_id', 'sku'],
      ['sales', 'cost', 'profit'],
    )
    const personRaw = makeStructure(['department_name', 'salary'], ['department_name'], ['salary'], {
      personal: true,
      personRelated: true,
    })
    const personGrouped = makeStructure(['department_name', 'total_salary'], ['department_name'], ['total_salary'], {
      personal: false,
      grouped: true,
      personRelated: true,
    })

    for (const nodeType of PHASE3_ML_NODE_TYPES) {
      const spec = specFor(specs, nodeType)
      expect(allowed(spec, upstream)).toBe(true)
      // 自动拒绝涉人明细及已保护涉人汇总
      expect(allowed(spec, personRaw)).toBe(false)
      expect(allowed(spec, personGrouped)).toBe(false)

      const created = createNode(spec, `step_${nodeType}`, sampleDataset, { main: upstream })
      expect(created.type).toBe(nodeType)

      const plan: Plan = {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } }, created],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: created.id, target_port: 'main', ordinal: 0 },
        ],
      }
      expect(validateDraft({ plan, parameters: [], selected: created.id }, specs)).toBeUndefined()
      expect(nodeDisplayName(plan, created.id)).toContain('1')
    }

    // 验证涉人数据集连线被明确阻断
    const personPlan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: personDataset.id } },
        {
          id: 'step_ml',
          type: 'ml_cluster',
          config_version: 1,
          config: { feature_columns: ['salary'], k: 3 },
        },
      ],
      edges: [],
    }
    expect(
      canConnectReason(
        personPlan,
        { source: 'root', sourceHandle: 'output', target: 'step_ml', targetHandle: 'main' },
        { specs, datasets: [personDataset], schema: {} },
      ),
    ).toContain('拒绝涉人')

    // 验证输出列推导（ts_forecast 与 association_rules 输出分组结构）
    const forecastNode = createNode(specFor(specs, 'ts_forecast'), 'fc_1', sampleDataset, { main: upstream })
    const forecastPlan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } },
        forecastNode,
      ],
      edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'fc_1', target_port: 'main', ordinal: 0 }],
    }
    const forecastStruct = structure(forecastPlan, 'fc_1', [sampleDataset], {}, specs)
    expect(forecastStruct.grouped).toBe(true)
    expect(forecastStruct.columns).toEqual(
      expect.arrayContaining(['period', 'sales', 'record_kind', 'forecast_lower', 'forecast_upper']),
    )

    const assocNode = createNode(specFor(specs, 'association_rules'), 'ar_1', sampleDataset, { main: upstream })
    const assocPlan: Plan = {
      schema_version: 2,
      nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } }, assocNode],
      edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'ar_1', target_port: 'main', ordinal: 0 }],
    }
    const assocStruct = structure(assocPlan, 'ar_1', [sampleDataset], {}, specs)
    expect(assocStruct.grouped).toBe(true)
    expect(assocStruct.columns).toEqual(['antecedent', 'consequent', 'support', 'confidence', 'lift', 'pair_count'])

    // 验证目标列与特征列重叠被拦截（防止数据泄漏）
    const leakyPlan: Plan = {
      schema_version: 2,
      nodes: [
        { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } },
        {
          id: 'sup_1',
          type: 'ml_supervised',
          config_version: 1,
          config: {
            task_kind: 'regression',
            target_column: 'sales',
            feature_columns: ['sales', 'cost'],
          },
        },
      ],
      edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'sup_1', target_port: 'main', ordinal: 0 }],
    }
    expect(validateDraft({ plan: leakyPlan, parameters: [], selected: 'sup_1' }, specs)).toContain('数据泄漏')
  })

  it('NodeInspector 挂载 5 个三期算子受控配置表单并支持交互编辑', async () => {
    const user = userEvent.setup()
    const upstream = makeStructure(
      ['period', 'region', 'order_id', 'sku', 'sales', 'cost', 'profit'],
      ['period', 'region', 'order_id', 'sku'],
      ['sales', 'cost', 'profit'],
    )

    // 1. 通过 NodeInspector 挂载 ml_cluster 编辑器
    const onCommit = vi.fn()
    const draft: Draft = {
      selected: 'cluster_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } },
          {
            id: 'cluster_1',
            type: 'ml_cluster',
            config_version: 1,
            config: {
              feature_columns: ['sales'],
              k: 3,
              standardize: true,
              max_iter: 50,
              seed: 42,
              output_column: 'cluster_id',
            },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'cluster_1', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    const { unmount } = render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[sampleDataset]}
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

    expect(screen.getByTestId('ml-cluster-editor')).toBeVisible()
    expect(screen.getByTestId('phase3-ml-guardrail-notice')).toHaveTextContent('自动拒绝涉人明细键')
    await user.click(within(screen.getByTestId('ml-cluster-features-picker')).getByRole('checkbox', { name: 'cost' }))
    await waitFor(() => {
      expect(onCommit).toHaveBeenCalled()
    })
    const updatedDraft = onCommit.mock.calls.at(-1)?.[0] as Draft
    const updatedCluster = updatedDraft.plan.nodes.find((n) => n.id === 'cluster_1')
    expect(updatedCluster?.type === 'ml_cluster' ? updatedCluster.config.feature_columns : []).toEqual([
      'sales',
      'cost',
    ])
    unmount()

    // 2. ml_supervised 编辑器：切换任务类型
    const onSupChange = vi.fn()
    const supView = render(
      <MlSupervisedNodeEditor
        config={{
          task_kind: 'regression',
          target_column: 'sales',
          feature_columns: ['cost'],
          regularization: 0.0001,
          test_ratio: 0.2,
          seed: 42,
          prediction_column: 'predicted_value',
        }}
        upstream={upstream}
        readOnly={false}
        onChange={onSupChange}
      />,
    )
    expect(screen.getByTestId('ml-supervised-editor')).toBeVisible()
    await selectProOption(user, screen.getByTestId('ml-supervised-task-kind-select'), 'L2 逻辑回归二分类')
    expect(onSupChange).toHaveBeenCalledWith(expect.objectContaining({ task_kind: 'binary_classification' }))
    supView.unmount()

    // 3. anomaly_detect 编辑器：切换算法
    const onAnomChange = vi.fn()
    const anomView = render(
      <AnomalyDetectNodeEditor
        config={{
          value_column: 'sales',
          group_by: [],
          method: 'mad_z',
          threshold: 3,
          output_score_column: 'anomaly_score',
          output_flag_column: 'is_anomaly',
        }}
        upstream={upstream}
        readOnly={false}
        onChange={onAnomChange}
      />,
    )
    expect(screen.getByTestId('anomaly-detect-editor')).toBeVisible()
    await selectProOption(user, screen.getByTestId('anomaly-method-select'), '四分位距（IQR）')
    expect(onAnomChange).toHaveBeenCalledWith(expect.objectContaining({ method: 'iqr' }))
    anomView.unmount()

    // 4. ts_forecast 编辑器：切换预测方法，条件展示移动平均窗口
    const onFcChange = vi.fn()
    const fcView = render(
      <TsForecastNodeEditor
        config={{
          time_column: 'period',
          value_column: 'sales',
          group_by: [],
          method: 'holt_linear',
          horizon: 3,
          window: 3,
          alpha: 0.4,
          beta: 0.2,
          confidence_level: 0.95,
        }}
        upstream={upstream}
        readOnly={false}
        onChange={onFcChange}
      />,
    )
    expect(screen.getByTestId('ts-forecast-editor')).toBeVisible()
    expect(screen.queryByTestId('ts-forecast-window-input')).toBeNull()
    await selectProOption(user, screen.getByTestId('ts-forecast-method-select'), '移动平均外推')
    expect(onFcChange).toHaveBeenCalledWith(expect.objectContaining({ method: 'moving_avg' }))
    fcView.rerender(
      <TsForecastNodeEditor
        config={{
          time_column: 'period',
          value_column: 'sales',
          group_by: [],
          method: 'moving_avg',
          horizon: 3,
          window: 4,
          alpha: 0.4,
          beta: 0.2,
          confidence_level: 0.95,
        }}
        upstream={upstream}
        readOnly={false}
        onChange={onFcChange}
      />,
    )
    expect(screen.getByTestId('ts-forecast-window-input')).toBeVisible()
    fcView.unmount()

    // 5. association_rules 与 ml_cluster 独立渲染核对
    const onAssocChange = vi.fn()
    const assocView = render(
      <AssociationRulesNodeEditor
        config={{
          transaction_column: 'order_id',
          item_column: 'sku',
          min_support: 0.05,
          min_confidence: 0.3,
          min_lift: 1,
          max_rules: 50,
        }}
        upstream={upstream}
        readOnly={false}
        onChange={onAssocChange}
      />,
    )
    expect(screen.getByTestId('association-rules-editor')).toBeVisible()
    expect(screen.getByTestId('phase3-ml-guardrail-notice')).toHaveTextContent('非因果局限提示')
    assocView.unmount()

    const clusterView = render(
      <MlClusterNodeEditor
        config={{ feature_columns: ['sales'], k: 4, standardize: false, output_column: 'cluster_id' }}
        upstream={upstream}
        readOnly={false}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByText('centroid_distance')).toBeVisible()
    clusterView.unmount()
  })

  it('ResultPanel 与 ResultDock 渲染模型评估卡片、limitation_notice 局限提示与增量缓存命中徽章', () => {
    const mlResult: NodeResult = {
      node_id: 'sup_1',
      port: 'output',
      columns: { sales: 'Float64', predicted_value: 'Float64', residual: 'Float64' },
      dimensions: [],
      rows: [{ sales: 120, predicted_value: 118.5, residual: 1.5 }],
      row_count: 1,
      suppressed: false,
      schema_only: false,
      protected_display: null,
      small_groups: 0,
      min_group_size: 5,
      cache_hit: true,
      evaluation: {
        operator: 'ml_supervised',
        task_kind: 'regression',
        r2: 0.8742,
        rmse: 12.345,
        mae: 9.12,
        train_size: 800,
        test_size: 200,
        feature_importance: { cost: 0.72, profit: 0.28 },
        limitation_notice: '模型局限提示：受控回归模型仅反映统计相关性，不代表因果关系，外推预测需人工复核。',
      },
    }

    const { rerender } = render(
      <ResultPanel
        node={{
          id: 'sup_1',
          type: 'ml_supervised',
          config_version: 1,
          config: { task_kind: 'regression', feature_columns: ['cost'], target_column: 'sales' },
        }}
        result={mlResult}
        personal={false}
        grouped={false}
        disabled={false}
        run={vi.fn()}
      />,
    )

    // 增量缓存命中徽章
    expect(screen.getByTestId('node-cache-hit-badge')).toHaveTextContent('增量缓存命中')

    // 模型评估与局限卡片
    const evalCard = screen.getByTestId('node-evaluation-card')
    expect(evalCard).toHaveTextContent('模型评估与方法局限')
    expect(evalCard).toHaveTextContent('受控回归模型')
    expect(screen.getByTestId('eval-metric-r2')).toHaveTextContent('0.8742')
    expect(screen.getByTestId('eval-metric-rmse')).toHaveTextContent('12.345')
    expect(screen.getByTestId('evaluation-limitation-notice')).toHaveTextContent('不代表因果关系')

    // 切换为其他指标（silhouette_score / accuracy / anomaly_count / rule_count）核对格式化
    rerender(
      <ResultPanel
        node={{
          id: 'cl_1',
          type: 'ml_cluster',
          config_version: 1,
          config: { feature_columns: ['sales'], k: 3 },
        }}
        result={{
          ...mlResult,
          node_id: 'cl_1',
          cache_hit: false,
          evaluation: {
            operator: 'ml_cluster',
            k: 3,
            silhouette_score: 0.642,
            accuracy: 0.915,
            anomaly_count: 7,
            rule_count: 14,
            limitation_notice: '预测与方法局限：K-Means++ 仅反映特征空间相似性。',
          },
        }}
        personal={false}
        grouped={false}
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.queryByTestId('node-cache-hit-badge')).toBeNull()
    expect(screen.getByTestId('eval-metric-silhouette_score')).toHaveTextContent('0.642')
    expect(screen.getByTestId('eval-metric-accuracy')).toHaveTextContent('91.5%')
    expect(screen.getByTestId('eval-metric-anomaly_count')).toHaveTextContent('7')
    expect(screen.getByTestId('eval-metric-rule_count')).toHaveTextContent('14')

    // ResultDock 中同样展示增量缓存命中徽章
    cleanup()
    const dockDraft: Draft = {
      selected: 'sup_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          {
            id: 'sup_1',
            type: 'ml_supervised',
            config_version: 1,
            config: { task_kind: 'regression', feature_columns: ['cost'], target_column: 'sales' },
          },
        ],
        edges: [],
      },
    }
    const dockResults: Record<string, PortResult> = { 'sup_1:output': mlResult }
    render(
      <ResultDock
        draft={dockDraft}
        specs={specs}
        datasets={[sampleDataset]}
        schema={{}}
        results={dockResults}
        inspectInput={vi.fn()}
        select={vi.fn()}
        preview={vi.fn()}
        progress={[]}
        stale={new Set()}
        running={false}
        disabled={false}
      />,
    )
    expect(screen.getByTestId('node-cache-hit-badge')).toHaveTextContent('增量缓存命中')
    expect(screen.getByTestId('node-evaluation-card')).toBeVisible()
  })
})

describe('P3-06 增量节点缓存开关、条目查看与手动清理', () => {
  it('buildExecuteCanvasBody 默认开启 use_cache=true 并支持关闭为 false', () => {
    expect(buildExecuteCanvasBody({ version: 2 }).use_cache).toBe(true)
    expect(buildExecuteCanvasBody({ version: 2 }, false).use_cache).toBe(false)
    expect(buildExecuteCanvasBody({ version: 2, use_cache: false }, true).use_cache).toBe(false)
  })

  it('CanvasHeader 节点缓存弹层列出缓存条目、切换 use_cache 开关并执行清除画布缓存', async () => {
    const user = userEvent.setup()
    const onUseCacheChange = vi.fn()
    const onCachePurged = vi.fn()
    let purged = false

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/cache`, () =>
        HttpResponse.json({
          canvas_id: savedCanvas.id,
          total: purged ? 0 : 1,
          items: purged
            ? []
            : [
                {
                  id: '00000000-0000-4000-8000-000000000701',
                  canvas_id: savedCanvas.id,
                  node_id: 'agg_1',
                  port: 'output',
                  cache_key_sha256: 'a'.repeat(64),
                  owner_employee_id: '00000000-0000-4000-8000-000000000702',
                  scope_signature_sha256: 'b'.repeat(64),
                  upstream_dataset_ids: [sampleDataset.id],
                  plan_sha256: 'c'.repeat(64),
                  stored_file_id: '00000000-0000-4000-8000-000000000703',
                  row_count: 128,
                  column_schema: { region: 'String', sales: 'Float64' },
                  suppressed: false,
                  result_sha256: 'd'.repeat(64),
                  metadata_json: {},
                  hit_count: 6,
                  expires_at: '2026-12-20T12:00:00Z',
                  created_at: '2026-12-15T12:00:00Z',
                  last_hit_at: '2026-12-15T18:00:00Z',
                },
              ],
        }),
      ),
      http.delete(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/cache`, () => {
        purged = true
        return HttpResponse.json({
          canvas_id: savedCanvas.id,
          purged_count: 1,
          released_file_count: 1,
        })
      }),
    )

    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <CanvasHeader
          saved={savedCanvas}
          tenant="tenant-alpha"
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
          useCache
          onUseCacheChange={onUseCacheChange}
          nodeNames={new Map([['agg_1', '区域汇总']])}
          onCachePurged={onCachePurged}
          onOpenAutonomousExplore={vi.fn()}
          commands={makeCommandMap()}
          onToggleLibrary={vi.fn()}
          onToggleInspector={vi.fn()}
          onNew={vi.fn()}
          onOpenLibrary={vi.fn()}
          onDiscardDraft={vi.fn()}
          onLocateFirstProblem={vi.fn()}
          onCancelRun={vi.fn()}
        />
      </QueryClientProvider>,
    )

    // 打开节点缓存弹层
    await user.click(screen.getByTestId('canvas-cache-trigger'))
    const popover = await screen.findByTestId('canvas-cache-popover')
    expect(await within(popover).findByTestId('canvas-cache-list')).toHaveTextContent('区域汇总')
    expect(within(popover).getByTestId('canvas-cache-list')).toHaveTextContent('命中 6 次')
    expect(within(popover).getByTestId('canvas-cache-total')).toHaveTextContent('1 条')

    // 切换增量缓存开关（关闭以强制全量重算）
    const cacheSwitch = within(popover).getByRole('switch', { name: '启用增量节点缓存' })
    expect(cacheSwitch).toBeChecked()
    await user.click(cacheSwitch)
    expect(onUseCacheChange).toHaveBeenCalledWith(false)

    // 清除画布缓存
    await user.click(within(popover).getByTestId('purge-canvas-cache-btn'))
    await waitFor(() => {
      expect(onCachePurged).toHaveBeenCalledWith(1, 1)
    })
    expect(await within(popover).findByTestId('canvas-cache-status')).toHaveTextContent('已清除 1 条缓存')
    await waitFor(() => {
      expect(within(popover).getByTestId('canvas-cache-total')).toHaveTextContent('0 条')
    })
  })
})

describe('P3-06 有界自主 AI 探索工作台与可关闭主动洞察', () => {
  const baseBudget: AutonomousBudgetSummaryResponse = {
    max_steps_limit: 8,
    token_budget_limit: 30_000,
    proactive_insights_disabled: false,
    canvas_id: savedCanvas.id,
    project_id: null,
    total_tasks: 1,
    running_tasks: 1,
    paused_tasks: 0,
    completed_tasks: 0,
    stopped_tasks: 0,
    budget_exhausted_tasks: 0,
    failed_tasks: 0,
    total_used_steps: 1,
    total_used_tokens: 500,
    total_actual_tokens: 500,
    total_legacy_estimated_tokens: 0,
    total_actual_cost_cny: '0.002080',
    total_estimated_cost_micro_usd: 0,
    personal_used_steps: 1,
    personal_used_tokens: 500,
    personal_actual_tokens: 500,
    personal_legacy_estimated_tokens: 0,
    personal_actual_cost_cny: '0.002080',
    personal_estimated_cost_micro_usd: 0,
    personal_running_tasks: 1,
    personal_completed_tasks: 0,
    actual_metered_tasks: 1,
    legacy_estimated_tasks: 0,
    tokens_is_estimated: false,
  }

  const AUTO_TASK_ID = '00000000-0000-4000-8000-000000000801'
  const AUTO_OWNER_ID = '00000000-0000-4000-8000-000000000802'
  const AUTO_STEP_ID = '00000000-0000-4000-8000-000000000803'
  const PROACTIVE_TASK_ID = '00000000-0000-4000-8000-000000000804'

  function makeTask(overrides: Partial<AutonomousTaskItem> = {}): AutonomousTaskItem {
    return {
      id: AUTO_TASK_ID,
      canvas_id: savedCanvas.id,
      project_id: null,
      goal: '排查华东区域异常并预测未来三期趋势',
      mode: 'autonomous',
      status: 'running',
      max_steps: 6,
      used_steps: 0,
      remaining_steps: 6,
      token_budget: 24_000,
      used_tokens: 0,
      remaining_tokens: 24_000,
      actual_cost_cny: '0.000000',
      estimated_cost_micro_usd: 0,
      tokens_is_estimated: false,
      model_access_level_ceiling: 'summary',
      working_plan_json: { schema_version: 2, nodes: [{ id: 'root', type: 'dataset' }], edges: [] },
      base_canvas_version: 3,
      findings: [],
      applied_to_draft: false,
      owner_employee_id: AUTO_OWNER_ID,
      version: 1,
      steps: [],
      created_at: '2026-12-15T10:00:00Z',
      updated_at: '2026-12-15T10:00:00Z',
      finished_at: null,
      ...overrides,
    }
  }

  it('完整支持自主探索启动、步进、五类认识论分级徽章、暂停、恢复、撤销、终止与应用到个人草稿', async () => {
    const user = userEvent.setup()
    let currentTask: AutonomousTaskItem | null = null
    const stepRequests: unknown[] = []
    const onAppliedDraft = vi.fn()

    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({
          items: currentTask ? [currentTask] : [],
          total: currentTask ? 1 : 0,
        }),
      ),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks', async ({ request }) => {
        const body = (await request.json()) as { goal: string }
        currentTask = makeTask({ goal: body.goal, version: 1 })
        return HttpResponse.json(currentTask)
      }),
      http.get('*/api/v1/tenant/analysis/autonomous/tasks/:taskId', () => HttpResponse.json(currentTask ?? makeTask())),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/step', async ({ request }) => {
        stepRequests.push(await request.json())
        currentTask = makeTask({
          goal: currentTask?.goal ?? '默认目标',
          status: 'running',
          used_steps: 1,
          remaining_steps: 5,
          used_tokens: 500,
          remaining_tokens: 23_500,
          actual_cost_cny: '0.002080',
          estimated_cost_micro_usd: 0,
          tokens_is_estimated: false,
          version: 2,
          steps: [
            {
              id: AUTO_STEP_ID,
              task_id: AUTO_TASK_ID,
              step_no: 1,
              action_kind: 'add_anomaly_check',
              status: 'completed',
              summary: '在隔离工作副本中追加 MAD Z-Score 异常检测节点并产出 5 类认识论发现。',
              plan_before_json: {},
              plan_after_json: {},
              evidence_json: {},
              tokens_used: 500,
              input_tokens: 320,
              output_tokens: 180,
              actual_cost_cny: '0.002080',
              tokens_is_estimated: false,
              decision_source: 'model',
              model_id: '00000000-0000-4000-8000-000000000701',
              model_name: 'deepseek-chat',
              decision_rationale: '核准模型判定先监测 revenue 离群分位以定位华东异常。',
              ai_run_id: '00000000-0000-4000-8000-000000000702',
              created_at: '2026-12-15T10:05:00Z',
            },
          ],
          findings: ALL_FIVE_EPISTEMIC_FINDINGS,
        })
        return HttpResponse.json(currentTask)
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/pause', () => {
        currentTask = { ...(currentTask ?? makeTask()), status: 'paused', version: 3 }
        return HttpResponse.json(currentTask)
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/resume', () => {
        currentTask = { ...(currentTask ?? makeTask()), status: 'running', version: 4 }
        return HttpResponse.json(currentTask)
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/undo', () => {
        const base = currentTask ?? makeTask()
        currentTask = {
          ...base,
          // 撤销不退还已消耗步数、真实 Token 与费用
          used_steps: 1,
          used_tokens: 500,
          actual_cost_cny: '0.002080',
          version: 5,
          steps: (base.steps ?? []).map((s) => ({ ...s, status: 'undone' })),
        }
        return HttpResponse.json(currentTask)
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/apply-draft', () => {
        const base = currentTask ?? makeTask()
        currentTask = { ...base, applied_to_draft: true, version: 6 }
        return HttpResponse.json({
          task_id: currentTask.id,
          canvas_id: savedCanvas.id,
          draft_revision: '00000000-0000-4000-8000-000000000999',
          applied_to_draft: true,
          working_plan_json: currentTask.working_plan_json,
          task: currentTask,
        })
      }),
      http.post('*/api/v1/tenant/analysis/autonomous/tasks/:taskId/stop', () => {
        currentTask = { ...(currentTask ?? makeTask()), status: 'stopped', version: 7 }
        return HttpResponse.json(currentTask)
      }),
    )

    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          onAppliedDraft={onAppliedDraft}
        />
      </QueryClientProvider>,
    )

    // 验证隔离工作副本提示与预算条
    expect(screen.getByTestId('autonomous-isolation-notice')).toHaveTextContent(
      '仅在隔离工作副本中探索，绝不直接改动正式画布',
    )
    expect(screen.getByTestId('autonomous-budget-panel')).toBeVisible()

    // 1. 启动探索任务
    await user.type(screen.getByTestId('autonomous-goal-input'), '排查华东区域异常并预测未来三期趋势')
    await user.click(screen.getByTestId('start-autonomous-task-btn'))
    expect(await screen.findByTestId('autonomous-active-task')).toBeVisible()
    expect(screen.getByTestId('undo-budget-notice')).toHaveTextContent('不会退还已消耗的步数与 Token 预算')

    // 2. 核验默认选项展示「核准模型自主决策」而非「确定性默认」，再选择探索动作并推进一步
    expect(screen.getByTestId('autonomous-action-select')).toHaveTextContent('核准模型自主决策')
    expect(screen.getByTestId('autonomous-action-select')).not.toHaveTextContent('确定性默认')
    await selectProOption(user, screen.getByTestId('autonomous-action-select'), '追加异常检测节点（add_anomaly_check）')
    await user.click(screen.getByTestId('step-autonomous-task-btn'))

    await waitFor(() => {
      expect(screen.getByTestId('autonomous-step-item-1')).toBeVisible()
    })
    expect(stepRequests[0]).toMatchObject({ action_kind: 'add_anomaly_check' })
    expect(screen.getByTestId('autonomous-step-model-1')).toHaveTextContent('deepseek-chat')
    expect(screen.getByTestId('autonomous-step-rationale-1')).toHaveTextContent(
      '核准模型判定先监测 revenue 离群分位以定位华东异常。',
    )
    expect(screen.getByTestId('budget-steps-progress')).toHaveTextContent('1 / 6 步')
    expect(screen.getByTestId('budget-tokens-progress')).toHaveTextContent('500 / 24,000 Token')
    expect(screen.getByTestId('budget-tokens-actual-badge')).toHaveTextContent('网关真实计量')
    expect(screen.getByTestId('budget-actual-cost-value')).toHaveTextContent('¥0.00208')
    expect(screen.getByTestId('budget-cost-card')).toHaveTextContent('实际核算成本（CNY）')
    expect(screen.getByTestId('autonomous-actual-tokens-badge')).toHaveTextContent('网关真实计量')
    expect(screen.getByTestId('autonomous-unexecuted-badge')).toHaveTextContent('节点尚未执行')
    expect(screen.getByTestId('autonomous-step-unexecuted-1')).toHaveTextContent('仅配置未执行')
    expect(screen.getByTestId('autonomous-step-tokens-1')).toHaveTextContent(
      '实际消耗 500 Token（输入 320 / 输出 180 · ¥0.00208）',
    )

    // 验证五类认识论分级徽章完整渲染，且未执行验证的发现显式标注「未执行验证」
    const findingsSection = screen.getByTestId('autonomous-findings-list')
    expect(within(findingsSection).getByTestId('epistemic-badge-fact')).toHaveTextContent('客观事实')
    expect(within(findingsSection).getByTestId('finding-unexecuted-badge-0')).toHaveTextContent('未执行验证')
    expect(within(findingsSection).getByTestId('epistemic-badge-statistical_finding')).toHaveTextContent('统计发现')
    expect(within(findingsSection).queryByTestId('finding-unexecuted-badge-1')).not.toBeInTheDocument()
    expect(within(findingsSection).getByTestId('epistemic-badge-hypothesis')).toHaveTextContent('待验假设')
    expect(within(findingsSection).getByTestId('epistemic-badge-recommendation')).toHaveTextContent('行动建议')
    expect(within(findingsSection).getByTestId('epistemic-badge-limitation')).toHaveTextContent('方法局限')

    // 3. 暂停与恢复
    await user.click(screen.getByTestId('pause-autonomous-task-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已暂停')
    })

    await user.click(screen.getByTestId('resume-autonomous-task-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('探索中')
    })

    // 4. 确定性单步撤销（验证不退还预算）
    await user.click(screen.getByTestId('undo-autonomous-step-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-step-item-1')).toHaveTextContent('已撤销')
    })
    expect(screen.getByTestId('budget-steps-progress')).toHaveTextContent('1 / 6 步')
    expect(screen.getByTestId('budget-tokens-progress')).toHaveTextContent('500 / 24,000 Token')
    expect(screen.getByTestId('budget-actual-cost-value')).toHaveTextContent('¥0.00208')

    // 5. 应用到个人草稿
    await user.click(screen.getByTestId('apply-autonomous-draft-btn'))
    await waitFor(() => {
      expect(onAppliedDraft).toHaveBeenCalledTimes(1)
    })
    expect(await screen.findByTestId('autonomous-applied-draft-badge')).toHaveTextContent('已应用到个人草稿')

    // 6. 终止任务
    await user.click(screen.getByTestId('stop-autonomous-task-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已终止')
    })
  })

  it('主动洞察在 disabled=true 时展示受控关闭空态并禁用生成按钮，启用时支持一键生成并展示认识论分级卡片', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () => HttpResponse.json({ items: [], total: 0 })),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () =>
        HttpResponse.json({ ...baseBudget, proactive_insights_disabled: true }),
      ),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: true,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
    )

    const disabledClient = createAppQueryClient()
    const disabledView = render(
      <QueryClientProvider client={disabledClient}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          initialTab="proactive"
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('proactive-insights-disabled')).toHaveTextContent('当前租户已关闭主动洞察功能')
    expect(screen.getByTestId('generate-proactive-insights-btn')).toBeDisabled()
    disabledView.unmount()

    // 切换为租户已启用主动洞察
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () =>
        HttpResponse.json({ ...baseBudget, proactive_insights_disabled: false }),
      ),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: ALL_FIVE_EPISTEMIC_FINDINGS,
          task_id: PROACTIVE_TASK_ID,
        } satisfies ProactiveInsightsResponse),
      ),
    )

    const enabledClient = createAppQueryClient()
    render(
      <QueryClientProvider client={enabledClient}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          initialTab="proactive"
        />
      </QueryClientProvider>,
    )

    const generateBtn = await screen.findByTestId('generate-proactive-insights-btn')
    expect(generateBtn).toBeEnabled()
    await user.click(generateBtn)

    const findingsList = await screen.findByTestId('proactive-findings-list')
    await waitFor(() => {
      expect(within(findingsList).getByTestId('epistemic-badge-fact')).toHaveTextContent('客观事实')
      expect(within(findingsList).getByTestId('epistemic-badge-limitation')).toHaveTextContent('方法局限')
    })
  })

  it('写入个人草稿遇 409 过期画布阻断提示，遇已有草稿需二次确认并携带 expected_draft_revision 覆盖', async () => {
    const user = userEvent.setup()
    const onAppliedDraft = vi.fn()
    const existingTask: AutonomousTaskItem = {
      id: AUTO_TASK_ID,
      canvas_id: savedCanvas.id,
      project_id: null,
      goal: '按 brand 求 revenue 总和',
      mode: 'autonomous',
      status: 'running',
      max_steps: 5,
      used_steps: 1,
      remaining_steps: 4,
      token_budget: 20_000,
      used_tokens: 900,
      remaining_tokens: 19_100,
      estimated_cost_micro_usd: 2700,
      model_access_level_ceiling: 'summary',
      working_plan_json: savedCanvas.definition as unknown as Record<string, unknown>,
      base_canvas_version: 3,
      findings: ALL_FIVE_EPISTEMIC_FINDINGS,
      applied_to_draft: false,
      owner_employee_id: '00000000-0000-4000-8000-000000000801',
      version: 2,
      steps: [],
      created_at: '2026-12-16T01:00:00Z',
      updated_at: '2026-12-16T01:01:00Z',
      finished_at: null,
    }
    const existingRev = '00000000-0000-4000-8000-000000000777'
    const receivedBodies: Array<Record<string, unknown>> = []

    // 1. 已有草稿需要二次确认 -> 点击「确认覆盖个人草稿」后携带 expected_draft_revision 成功
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [existingTask], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(existingTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/apply-draft`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>
        receivedBodies.push(body)
        if (!body.expected_draft_revision) {
          return HttpResponse.json(
            {
              code: 'OBJECT_VERSION_CONFLICT',
              message: '检测到已有个人草稿',
              detail: {
                reason: 'existing_draft_confirmation_required',
                current_draft_revision: existingRev,
                current_canvas_version: 3,
              },
            },
            { status: 409 },
          )
        }
        return HttpResponse.json({
          task_id: AUTO_TASK_ID,
          canvas_id: savedCanvas.id,
          draft_revision: '00000000-0000-4000-8000-000000000888',
          applied_to_draft: true,
          working_plan_json: savedCanvas.definition,
          task: { ...existingTask, applied_to_draft: true, version: 3 },
        })
      }),
    )

    const client1 = createAppQueryClient()
    const view1 = render(
      <QueryClientProvider client={client1}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          onAppliedDraft={onAppliedDraft}
        />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByTestId('apply-autonomous-draft-btn'))
    expect(await screen.findByTestId('confirm-overwrite-draft-banner')).toHaveTextContent('已存在未保存的个人草稿')
    expect(onAppliedDraft).not.toHaveBeenCalled()

    await user.click(screen.getByTestId('confirm-overwrite-draft-btn'))
    await waitFor(() => {
      expect(onAppliedDraft).toHaveBeenCalledTimes(1)
    })
    expect(receivedBodies).toHaveLength(2)
    expect(receivedBodies[1]).toEqual(
      expect.objectContaining({
        expected_canvas_version: 3,
        expected_draft_revision: existingRev,
      }),
    )
    view1.unmount()

    // 2. 正式画布已升级 -> 409 autonomous_canvas_version_stale 明确阻止并展示过期警告
    server.use(
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/apply-draft`, () =>
        HttpResponse.json(
          {
            code: 'OBJECT_VERSION_CONFLICT',
            message: '正式画布已更新',
            detail: {
              reason: 'autonomous_canvas_version_stale',
              base_canvas_version: 3,
              current_canvas_version: 4,
            },
          },
          { status: 409 },
        ),
      ),
    )

    const client2 = createAppQueryClient()
    render(
      <QueryClientProvider client={client2}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByTestId('apply-autonomous-draft-btn'))
    expect(await screen.findByText(/正式画布已升级新版本.*已阻止过期工作副本覆盖个人草稿/)).toBeVisible()
  })

  it('步骤字段需澄清或未配置主备路由时，展示清晰中文提示并附可选维度与度量', async () => {
    const user = userEvent.setup()
    const existingTask: AutonomousTaskItem = {
      id: AUTO_TASK_ID,
      canvas_id: savedCanvas.id,
      project_id: null,
      goal: '测试字段澄清提示',
      mode: 'autonomous',
      status: 'running',
      max_steps: 5,
      used_steps: 0,
      remaining_steps: 5,
      token_budget: 20_000,
      used_tokens: 0,
      remaining_tokens: 20_000,
      estimated_cost_micro_usd: 0,
      model_access_level_ceiling: 'summary',
      working_plan_json: savedCanvas.definition as unknown as Record<string, unknown>,
      base_canvas_version: 3,
      findings: [],
      applied_to_draft: false,
      owner_employee_id: '00000000-0000-4000-8000-000000000801',
      version: 1,
      steps: [],
      created_at: '2026-12-16T01:00:00Z',
      updated_at: '2026-12-16T01:00:00Z',
      finished_at: null,
    }

    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [existingTask], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(existingTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/step`, () =>
        HttpResponse.json(
          {
            code: 'VALIDATION_FAILED',
            message: '请明确指定列名',
            detail: {
              reason: 'autonomous_field_clarification_required',
              available_dimensions: ['brand', 'month'],
              available_measures: ['revenue', 'ad_spend'],
            },
          },
          { status: 422 },
        ),
      ),
    )

    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByTestId('step-autonomous-task-btn'))
    const alert = await screen.findByTestId('autonomous-error-alert')
    expect(alert).toHaveTextContent('可选维度：brand、month')
    expect(alert).toHaveTextContent('可选度量：revenue、ad_spend')
    expect(alert).toHaveTextContent('不会自动代选首个字段')
  })

  it('未执行验证的发现卡片绝不冒充统计发现，显式降级为待执行核验并标注未执行验证', () => {
    render(
      <EpistemicFindingCard
        index={0}
        finding={{
          category: 'statistical_finding',
          title: '未执行的预测节点配置',
          detail: '仅追加工作副本节点，尚未运行计算。',
          evidence_node_id: 'auto_fcst_s1',
          confidence: 'medium',
          execution_verified: false,
        }}
      />,
    )

    expect(screen.getByTestId('epistemic-badge-statistical_finding')).toHaveTextContent('待执行核验（非统计发现）')
    expect(screen.getByTestId('finding-unexecuted-badge-0')).toHaveTextContent('未执行验证')
  })

  it('平台月度额度耗尽（PLAN_LIMIT_EXCEEDED）展示明确中文提示，且历史估算任务继续标注估算徽章', async () => {
    const user = userEvent.setup()
    const legacyTask = makeTask({
      goal: '历史估算任务回放',
      used_steps: 1,
      remaining_steps: 5,
      used_tokens: 450,
      remaining_tokens: 23_550,
      actual_cost_cny: null,
      estimated_cost_micro_usd: 1_350,
      tokens_is_estimated: true,
      steps: [
        {
          id: AUTO_STEP_ID,
          task_id: AUTO_TASK_ID,
          step_no: 1,
          action_kind: 'profile_schema',
          status: 'completed',
          summary: '历史估算步骤',
          plan_before_json: {},
          plan_after_json: {},
          evidence_json: {},
          tokens_used: 450,
          input_tokens: 0,
          output_tokens: 0,
          actual_cost_cny: null,
          tokens_is_estimated: true,
          nodes_executed: false,
          created_at: '2026-12-15T09:00:00Z',
        },
      ],
    })
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () => HttpResponse.json({ items: [legacyTask], total: 1 })),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(legacyTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () =>
        HttpResponse.json({
          ...baseBudget,
          total_used_tokens: 450,
          total_actual_tokens: 0,
          total_legacy_estimated_tokens: 450,
          total_actual_cost_cny: '0.000000',
          total_estimated_cost_micro_usd: 1_350,
          personal_used_tokens: 450,
          personal_actual_tokens: 0,
          personal_legacy_estimated_tokens: 450,
          personal_actual_cost_cny: '0.000000',
          personal_estimated_cost_micro_usd: 1_350,
          actual_metered_tasks: 0,
          legacy_estimated_tasks: 1,
          tokens_is_estimated: true,
        }),
      ),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/step`, () =>
        HttpResponse.json(
          {
            code: 'PLAN_LIMIT_EXCEEDED',
            message: '本月平台 AI Token 额度不足',
          },
          { status: 403 },
        ),
      ),
    )

    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('budget-tokens-estimated-badge')).toHaveTextContent('估算值（非实际消费）')
    expect(screen.getByTestId('autonomous-estimated-tokens-badge')).toHaveTextContent('历史估算任务')
    expect(screen.getByTestId('budget-estimated-cost-value')).toHaveTextContent('$0.00135')

    await user.click(screen.getByTestId('step-autonomous-task-btn'))
    expect(await screen.findByTestId('autonomous-error-alert')).toHaveTextContent('平台本月 AI 额度已耗尽')
  })

  it('Q2-03：隔离执行验证通过的步骤与统计发现清晰展示已执行验证徽章、实测指标摘要与口径范围，与未执行假设严格区分', async () => {
    const executedTask = makeTask({
      goal: '按 region 与 period 定位价格下降区域并下钻',
      used_steps: 2,
      remaining_steps: 4,
      used_tokens: 840,
      remaining_tokens: 23_160,
      actual_cost_cny: '0.003120',
      nodes_executed: true,
      steps: [
        {
          id: AUTO_STEP_ID,
          task_id: AUTO_TASK_ID,
          step_no: 1,
          action_kind: 'add_summary',
          status: 'completed',
          summary: '已在工作副本配置汇总节点 auto_agg_s1（已隔离执行验证，按「region、period」分组）',
          plan_before_json: {},
          plan_after_json: {},
          evidence_json: { nodes_executed: true, execution_status: 'executed' },
          tokens_used: 420,
          input_tokens: 300,
          output_tokens: 120,
          actual_cost_cny: '0.001560',
          tokens_is_estimated: false,
          nodes_executed: true,
          execution_status: 'executed',
          execution_run_id: '00000000-0000-4000-8000-000000000999',
          execution_summary: '共 2 组实测结果：华东 / 2026-02：price_avg=15；华南 / 2026-02：price_avg=24.2',
          decision_source: 'model',
          model_name: 'deepseek-chat',
          decision_rationale: '先按区域和期次计算均价定位波动来源。',
          created_at: '2026-12-16T09:10:00Z',
        },
        {
          id: '00000000-0000-4000-8000-000000000503',
          task_id: AUTO_TASK_ID,
          step_no: 2,
          action_kind: 'add_filter',
          status: 'completed',
          summary: '已在工作副本配置筛选节点 auto_flt_s2（region eq 华东）',
          plan_before_json: {},
          plan_after_json: {},
          evidence_json: { nodes_executed: false, execution_status: 'skipped_temp_excel_no_runtime_input' },
          tokens_used: 420,
          input_tokens: 300,
          output_tokens: 120,
          actual_cost_cny: '0.001560',
          tokens_is_estimated: false,
          nodes_executed: false,
          execution_status: 'skipped_temp_excel_no_runtime_input',
          decision_source: 'model',
          model_name: 'deepseek-chat',
          decision_rationale: '中间汇总显示华东均价下滑 40%，下钻华东。',
          created_at: '2026-12-16T09:11:00Z',
        },
      ],
      findings: [
        {
          category: 'statistical_finding',
          title: '节点 auto_agg_s1 隔离执行实测结果',
          detail: '经隔离分析引擎实测：华东 2026-02 price_avg=15，华南 2026-02 price_avg=24.2。',
          evidence_node_id: 'auto_agg_s1',
          confidence: 'high',
          execution_verified: true,
          scope_summary: '节点 auto_agg_s1（aggregate） · 隔离进程实测 · 输入 12 行 -> 输出 6 行',
        },
        {
          category: 'hypothesis',
          title: '华东降价可能受渠道促销影响',
          detail: '待补充促销档期字段验证。',
          evidence_node_id: 'auto_flt_s2',
          confidence: 'low',
          execution_verified: false,
        },
      ],
    })
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [executedTask], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(executedTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
    )

    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('autonomous-executed-badge')).toHaveTextContent('已隔离执行验证')
    expect(screen.getByTestId('autonomous-step-executed-1')).toHaveTextContent('已执行验证')
    expect(screen.getByTestId('autonomous-step-exec-summary-1')).toHaveTextContent('华东 / 2026-02：price_avg=15')
    expect(screen.getByTestId('autonomous-step-unexecuted-2')).toHaveTextContent('临时表未执行')

    const findingsSection = screen.getByTestId('autonomous-findings-list')
    expect(within(findingsSection).getByTestId('epistemic-badge-statistical_finding')).toHaveTextContent('统计发现')
    expect(within(findingsSection).getByTestId('finding-verified-badge-0')).toHaveTextContent('已执行验证')
    expect(within(findingsSection).getByTestId('finding-scope-summary-0')).toHaveTextContent(
      '口径与范围：节点 auto_agg_s1（aggregate）',
    )
    expect(within(findingsSection).getByTestId('epistemic-badge-hypothesis')).toHaveTextContent('待验假设')
    expect(within(findingsSection).getByTestId('finding-unexecuted-badge-1')).toHaveTextContent('未执行验证')
  })

  it('Q2-04：停靠工作台流式多步推进实时同步画布预览节点与执行进度，且暂停时立即中止旧流并隔离迟到旧帧', async () => {
    const user = userEvent.setup()
    const baseRunningTask = makeTask({
      id: AUTO_TASK_ID,
      status: 'running',
      used_steps: 0,
      remaining_steps: 3,
      max_steps: 3,
      version: 1,
      steps: [],
      working_plan_json: {
        schema_version: 2,
        nodes: [
          {
            id: 'src',
            type: 'dataset',
            config_version: 1,
            config: { dataset_id: '00000000-0000-4000-8000-000000000901' },
          },
        ],
        edges: [],
      },
    })
    const step1Obj = {
      id: '00000000-0000-4000-8000-000000000681',
      task_id: AUTO_TASK_ID,
      step_no: 1,
      action_kind: 'add_summary',
      status: 'completed' as const,
      summary: '第 1 步：隔离执行分组汇总完成',
      plan_before_json: baseRunningTask.working_plan_json,
      plan_after_json: {
        schema_version: 2,
        nodes: [
          ...(baseRunningTask.working_plan_json as { nodes: unknown[] }).nodes,
          { id: 'auto_agg_1', type: 'aggregate', config_version: 1, config: { group_by: ['region'], metrics: [] } },
        ],
        edges: [{ id: 'e1', source: 'src', source_port: 'output', target: 'auto_agg_1', target_port: 'main' }],
      },
      evidence_json: { added_node_id: 'auto_agg_1', nodes_executed: true, execution_status: 'executed' },
      tokens_used: 320,
      input_tokens: 220,
      output_tokens: 100,
      actual_cost_cny: '0.001240',
      tokens_is_estimated: false,
      nodes_executed: true,
      execution_status: 'executed' as const,
      decision_source: 'model' as const,
      model_name: 'deepseek-chat',
      decision_rationale: '按区域核算价格均值。',
      created_at: '2026-12-16T09:10:00Z',
    }
    const taskAfterStep1 = makeTask({
      ...baseRunningTask,
      used_steps: 1,
      remaining_steps: 2,
      used_tokens: 320,
      remaining_tokens: 19_680,
      nodes_executed: true,
      version: 2,
      working_plan_json: step1Obj.plan_after_json,
      steps: [step1Obj],
    })
    const taskPausedV3 = makeTask({
      ...taskAfterStep1,
      status: 'paused',
      version: 3,
    })

    let currentServerTask: AutonomousTaskItem = baseRunningTask
    let pauseCalls = 0
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [currentServerTask], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(currentServerTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/pause`, () => {
        pauseCalls += 1
        currentServerTask = taskPausedV3
        return HttpResponse.json(taskPausedV3)
      }),
    )

    const encoder = new TextEncoder()
    const streamRef: { ctrl: ReadableStreamDefaultController<Uint8Array> | null } = { ctrl: null }
    let capturedSignal: AbortSignal | undefined
    const mockStreamFetcher = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      capturedSignal = init?.signal ?? undefined
      const stream = new ReadableStream<Uint8Array>({
        start(ctrl) {
          streamRef.ctrl = ctrl
          ctrl.enqueue(encoder.encode(`${JSON.stringify({ type: 'task_snapshot', task: baseRunningTask })}\n`))
          ctrl.enqueue(
            encoder.encode(
              `${JSON.stringify({
                type: 'step_started',
                task_id: AUTO_TASK_ID,
                step_no: 1,
                used_steps: 0,
                max_steps: 3,
                status: 'running',
              })}\n`,
            ),
          )
          ctrl.enqueue(
            encoder.encode(`${JSON.stringify({ type: 'step_completed', task: taskAfterStep1, step: step1Obj })}\n`),
          )
          ctrl.enqueue(
            encoder.encode(
              `${JSON.stringify({
                type: 'step_started',
                task_id: AUTO_TASK_ID,
                step_no: 2,
                used_steps: 1,
                max_steps: 3,
                status: 'running',
              })}\n`,
            ),
          )
        },
      })
      return Promise.resolve(
        new Response(stream, {
          status: 200,
          headers: { 'Content-Type': 'application/x-ndjson' },
        }),
      )
    })

    const previewStates: Array<AutonomousLivePreviewState | null> = []
    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          streamFetcher={mockStreamFetcher}
          onPreviewStateChange={(st) => {
            previewStates.push(st)
          }}
        />
      </QueryClientProvider>,
    )

    // 停靠侧栏模式无全屏模态遮罩
    const sideWorkbench = await screen.findByTestId('autonomous-side-workbench')
    expect(sideWorkbench).toHaveAttribute('role', 'dialog')
    expect(sideWorkbench).toHaveAttribute('aria-modal', 'false')

    // 点击「流式连续探索」，进入流式推进并实时收到第 1 步节点演进与第 2 步运行中提示
    await user.click(await screen.findByTestId('stream-autonomous-task-btn'))
    expect(await screen.findByTestId('autonomous-streaming-step-banner')).toHaveTextContent('正在实时流式推进第 2 步')
    expect(screen.getByTestId('autonomous-step-item-1')).toBeInTheDocument()

    // 核验派生画布节点与进度映射
    const liveWhileStreaming = previewStates.at(-1)
    expect(liveWhileStreaming?.streaming).toBe(true)
    expect(liveWhileStreaming?.activeStepNo).toBe(2)
    expect(extractWorkingPlan(liveWhileStreaming?.task)?.nodes.map((n) => n.id)).toEqual(['src', 'auto_agg_1'])
    const streamingProgress = buildAutonomousNodeProgress(liveWhileStreaming?.task, {
      streaming: true,
      activeStepNo: 2,
    })
    expect(streamingProgress).toContainEqual({ node_id: 'auto_agg_1', state: 'running', duration_ms: 0 })

    // 流式进行中「暂停」与「终止」始终保持启用可即时点击
    const pauseBtn = screen.getByTestId('pause-autonomous-task-btn')
    expect(pauseBtn).not.toBeDisabled()
    expect(screen.getByTestId('stop-autonomous-task-btn')).not.toBeDisabled()

    // 点击暂停：必须立刻中止流（signal.aborted=true）并调用服务端 /pause
    await user.click(pauseBtn)
    await waitFor(() => {
      expect(pauseCalls).toBe(1)
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已暂停')
    })
    expect(capturedSignal?.aborted).toBe(true)

    // 故意向旧流注入迟到的低版本 running 帧：必须被流代次与版本单调守卫丢弃，绝不覆写已暂停状态
    try {
      streamRef.ctrl?.enqueue(
        encoder.encode(
          `${JSON.stringify({
            type: 'step_completed',
            task: taskAfterStep1,
            step: step1Obj,
          })}\n`,
        ),
      )
      streamRef.ctrl?.close()
    } catch {
      // stream already cancelled
    }

    await waitFor(() => {
      expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已暂停')
    })
    const latestPreview = previewStates.at(-1)
    expect(latestPreview?.streaming).toBe(false)
    expect(latestPreview?.task.status).toBe('paused')
    expect(latestPreview?.task.version).toBe(3)
    const pausedProgress = buildAutonomousNodeProgress(latestPreview?.task, { streaming: false, activeStepNo: null })
    expect(pausedProgress).toContainEqual({ node_id: 'auto_agg_1', state: 'succeeded', duration_ms: 0 })
  })

  it('Q2-04：流式推进中途切换任务时立即中止旧任务流，彻底隔离旧帧防跨任务污染', async () => {
    const user = userEvent.setup()
    const TASK_B_ID = '00000000-0000-4000-8000-000000000799'
    const taskA = makeTask({
      id: AUTO_TASK_ID,
      goal: '任务A华东价格排查',
      status: 'running',
      version: 1,
      used_steps: 0,
      remaining_steps: 3,
      steps: [],
    })
    const taskB = makeTask({
      id: TASK_B_ID,
      goal: '任务B华南渠道排查',
      status: 'paused',
      version: 2,
      used_steps: 1,
      remaining_steps: 2,
      steps: [],
    })
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [taskA, taskB], total: 2 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(taskA)),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${TASK_B_ID}`, () => HttpResponse.json(taskB)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
    )

    const encoder = new TextEncoder()
    let capturedSignalA: AbortSignal | undefined
    const streamRefA: { ctrl: ReadableStreamDefaultController<Uint8Array> | null } = { ctrl: null }
    const mockStreamFetcher = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      capturedSignalA = init?.signal ?? undefined
      const stream = new ReadableStream<Uint8Array>({
        start(ctrl) {
          streamRefA.ctrl = ctrl
          ctrl.enqueue(encoder.encode(`${JSON.stringify({ type: 'task_snapshot', task: taskA })}\n`))
          ctrl.enqueue(
            encoder.encode(
              `${JSON.stringify({
                type: 'step_started',
                task_id: AUTO_TASK_ID,
                step_no: 1,
                used_steps: 0,
                max_steps: 3,
                status: 'running',
              })}\n`,
            ),
          )
        },
      })
      return Promise.resolve(new Response(stream, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } }))
    })

    const previewStates: Array<AutonomousLivePreviewState | null> = []
    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
          streamFetcher={mockStreamFetcher}
          onPreviewStateChange={(st) => {
            previewStates.push(st)
          }}
        />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByTestId('stream-autonomous-task-btn'))
    expect(await screen.findByTestId('autonomous-streaming-step-banner')).toBeInTheDocument()

    // 流进行中切换至任务 B -> 必须立刻中止任务 A 的流且丢弃任务 A 的迟到帧
    await user.click(screen.getByRole('button', { name: /任务B华南渠道排查/ }))
    expect(capturedSignalA?.aborted).toBe(true)

    try {
      streamRefA.ctrl?.enqueue(
        encoder.encode(
          `${JSON.stringify({
            type: 'done',
            stop_reason: 'completed',
            task: makeTask({ ...taskA, status: 'completed', version: 2 }),
          })}\n`,
        ),
      )
      streamRefA.ctrl?.close()
    } catch {
      // ignore
    }

    await waitFor(() => {
      expect(previewStates.at(-1)?.task.id).toBe(TASK_B_ID)
      expect(previewStates.at(-1)?.streaming).toBe(false)
    })
    expect(screen.getByTestId('autonomous-task-status-chip')).toHaveTextContent('已暂停')
  })

  it('Q2-08：自主探索步骤卡片清晰展示四档实际生效档位、数据范围与采样局限提示', async () => {
    const taskWithTiers = makeTask({
      status: 'running',
      used_steps: 2,
      remaining_steps: 2,
      model_access_level_ceiling: 'detail',
      steps: [
        {
          id: '00000000-0000-4000-8000-000000000801',
          task_id: AUTO_TASK_ID,
          step_no: 1,
          action_kind: 'add_summary',
          status: 'completed',
          summary: '默认优先采用受控汇总档位完成品牌均价对比。',
          plan_before_json: { schema_version: 2, nodes: [], edges: [] },
          plan_after_json: { schema_version: 2, nodes: [], edges: [] },
          evidence_json: {},
          tokens_used: 180,
          input_tokens: 120,
          output_tokens: 60,
          actual_cost_cny: '0.000800',
          tokens_is_estimated: false,
          nodes_executed: true,
          execution_status: 'executed',
          decision_source: 'model',
          model_name: 'deepseek-chat',
          effective_model_access_level: 'summary',
          data_scope_kind: 'full',
          sample_limitation: null,
          created_at: '2026-12-16T10:00:00Z',
        },
        {
          id: '00000000-0000-4000-8000-000000000802',
          task_id: AUTO_TASK_ID,
          step_no: 2,
          action_kind: 'synthesize_findings',
          status: 'completed',
          summary: '按需降档至脱敏样本档诊断脏值记录。',
          plan_before_json: { schema_version: 2, nodes: [], edges: [] },
          plan_after_json: { schema_version: 2, nodes: [], edges: [] },
          evidence_json: {},
          tokens_used: 260,
          input_tokens: 180,
          output_tokens: 80,
          actual_cost_cny: '0.001100',
          tokens_is_estimated: false,
          nodes_executed: true,
          execution_status: 'executed',
          decision_source: 'model',
          model_name: 'deepseek-chat',
          effective_model_access_level: 'sample',
          data_scope_kind: 'sample',
          sample_limitation:
            '本步请求「明细」诊断，但当前有效模型访问上限为「样本」，已按安全边界降档至「样本」档仅发送有界脱敏样本切片（未发送明细级切片）。',
          created_at: '2026-12-16T10:01:00Z',
        },
      ],
    })
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [taskWithTiers], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(taskWithTiers)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
    )

    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('autonomous-step-model-tier-1')).toHaveTextContent(
      '受控汇总（summary） · 全量汇总',
    )
    expect(screen.queryByTestId('autonomous-step-sample-limitation-1')).toBeNull()
    expect(screen.getByTestId('autonomous-step-model-tier-2')).toHaveTextContent('脱敏样本（sample） · 有界样本')
    expect(screen.getByTestId('autonomous-step-sample-limitation-2')).toHaveTextContent(
      '降档至「样本」档仅发送有界脱敏样本切片',
    )
  })

  it('Q2-09：主备切备档位不足与中途撤权时清晰提示并阻断（零泄露隐藏列名）', async () => {
    const runningTask = makeTask({ status: 'running', used_steps: 1, remaining_steps: 3 })
    const pausedTask = makeTask({ status: 'paused', used_steps: 1, remaining_steps: 3 })
    let currentTask = runningTask
    let stepCalls = 0
    server.use(
      http.get('*/api/v1/tenant/analysis/autonomous/tasks', () =>
        HttpResponse.json({ items: [currentTask], total: 1 }),
      ),
      http.get(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}`, () => HttpResponse.json(currentTask)),
      http.get('*/api/v1/tenant/analysis/autonomous/budget', () => HttpResponse.json(baseBudget)),
      http.get(`*/api/v1/tenant/analysis/canvases/${savedCanvas.id}/proactive-insights`, () =>
        HttpResponse.json({
          disabled: false,
          canvas_id: savedCanvas.id,
          findings: [],
          task_id: null,
        } satisfies ProactiveInsightsResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/step`, () => {
        stepCalls += 1
        if (stepCalls === 1) {
          return HttpResponse.json(
            {
              code: 'PERMISSION_DENIED',
              message: '备选模型档位不足',
              detail: { reason: 'fallback_model_tier_insufficient' },
            },
            { status: 403 },
          )
        }
        return HttpResponse.json(
          {
            code: 'PERMISSION_DENIED',
            message: '历史步骤曾用模型已被撤权',
            detail: { reason: 'model_access_denied', denied_reason: 'used_model_revoked' },
          },
          { status: 403 },
        )
      }),
      http.post(`*/api/v1/tenant/analysis/autonomous/tasks/${AUTO_TASK_ID}/resume`, () =>
        HttpResponse.json(
          {
            code: 'PERMISSION_DENIED',
            message: '工作副本依赖字段已隐藏',
            detail: { reason: 'working_plan_field_revoked' },
          },
          { status: 403 },
        ),
      ),
    )

    const user = userEvent.setup()
    const client = createAppQueryClient()
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )

    const stepBtn = await screen.findByTestId('step-autonomous-task-btn')
    await user.click(stepBtn)
    expect(await screen.findByText(/备选模型未获得所需数据访问档位授权/)).toBeInTheDocument()

    await user.click(stepBtn)
    expect(await screen.findByText(/任务历史步骤使用的模型授权已被收回、降权或停用/)).toBeInTheDocument()

    currentTask = pausedTask
    await client.invalidateQueries()
    rerender(
      <QueryClientProvider client={client}>
        <AutonomousExploreDrawer
          isOpen
          presentation="side"
          onClose={vi.fn()}
          canvasId={savedCanvas.id}
          canvasName={savedCanvas.name}
          tenant="tenant-alpha"
          canExecute
          canApplyDraft
        />
      </QueryClientProvider>,
    )
    const resumeBtn = await screen.findByTestId('resume-autonomous-task-btn')
    await user.click(resumeBtn)
    expect(await screen.findByText(/工作副本依赖的部分字段权限已被收回或隐藏/)).toBeInTheDocument()
  })
})
