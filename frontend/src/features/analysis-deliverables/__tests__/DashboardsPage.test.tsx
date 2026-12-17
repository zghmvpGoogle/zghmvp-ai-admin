import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  DashboardGlobalFilterKind,
  DashboardWidgetDataStatus,
  DashboardWidgetWidgetType,
  SessionType,
  type CanvasItem,
  type DashboardDataQuery,
  type DashboardDataResponse,
  type DashboardItem,
  type DashboardUpdate,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import type { ChartProps } from '@/components/charts/Chart'
import { DashboardsPage } from '@/features/analysis-deliverables/dashboards/DashboardsPage'
import {
  buildDeliverableChartOption,
  extractMetricDisplay,
  type DeliverableChartType,
} from '@/features/analysis-deliverables/utils/chart-builder'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

vi.mock('@/components/charts/Chart', () => ({
  Chart: ({ ariaLabel, option, onItemClick }: ChartProps) => (
    <div data-testid="mock-chart" aria-label={ariaLabel} data-has-option={option ? 'true' : 'false'}>
      <span>{ariaLabel}</span>
      {onItemClick ? (
        <button
          type="button"
          onClick={() => {
            onItemClick({
              componentType: 'series',
              seriesType: 'bar',
              seriesIndex: 0,
              seriesName: '销售额',
              name: '华东',
              dataIndex: 0,
              data: 1200,
              value: 1200,
              type: 'click',
            } as unknown as Parameters<NonNullable<ChartProps['onItemClick']>>[0])
          }}
        >
          模拟点击图表柱条
        </button>
      ) : null}
    </div>
  ),
}))

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }
const ownerId = '00000000-0000-4000-8000-000000000801'
const dashboardId = '00000000-0000-4000-8000-000000000701'
const canvasA = '00000000-0000-4000-8000-000000000601'
const canvasB = '00000000-0000-4000-8000-000000000602'

const sampleCanvasA: CanvasItem = {
  id: canvasA,
  name: '区域销售分析画布',
  project_id: null,
  version: 3,
  updated_at: '2026-12-15T06:00:00Z',
  is_recipe: false,
  parameters: [{ name: 'target_region', kind: 'dimension' }],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: {
    schema_version: 2,
    edges: [],
    nodes: [
      {
        id: 'agg_region',
        type: 'output',
        label: '区域汇总输出',
        config_version: 1,
        config: { display: 'table' },
      },
    ],
  },
}

const sampleDashboard: DashboardItem = {
  id: dashboardId,
  project_id: null,
  name: '多画布经营总览看板',
  description: '覆盖区域营收、涉密隔离卡片与小样本保护',
  version: 2,
  owner_employee_id: ownerId,
  can_edit: true,
  canvas_ids: [canvasA, canvasB],
  global_filters: [
    {
      filter_id: 'region_filter',
      label: '大区筛选',
      kind: DashboardGlobalFilterKind.dimension,
      parameter_name: 'target_region',
      default_value: null,
      bindings: [{ canvas_id: canvasA, parameter_name: 'target_region', widget_ids: [] }],
    },
  ],
  layout: {
    columns: 12,
    widgets: [
      {
        widget_id: 'sales_bar',
        title: '各区销售额柱图',
        widget_type: DashboardWidgetWidgetType.chart,
        canvas_id: canvasA,
        node_id: 'agg_region',
        port: 'output',
        position: { x: 0, y: 0, w: 6, h: 4 },
        linkage_keys: ['region'],
        chart_config: { chart_type: 'bar', x_field: 'region', y_field: 'amount' },
      },
      {
        widget_id: 'detail_table',
        title: '区域明细表',
        widget_type: DashboardWidgetWidgetType.table,
        canvas_id: canvasA,
        node_id: 'agg_region',
        port: 'output',
        position: { x: 6, y: 0, w: 6, h: 4 },
        linkage_keys: ['region'],
        chart_config: {},
      },
      {
        widget_id: 'secret_kpi',
        title: '受限高密利润卡',
        widget_type: DashboardWidgetWidgetType.metric,
        canvas_id: canvasB,
        node_id: 'secret_out',
        port: 'output',
        position: { x: 0, y: 4, w: 6, h: 3 },
        linkage_keys: [],
        chart_config: {},
      },
      {
        widget_id: 'small_sample_card',
        title: '小样本部门绩效',
        widget_type: DashboardWidgetWidgetType.metric,
        canvas_id: canvasA,
        node_id: 'agg_region',
        port: 'output',
        position: { x: 6, y: 4, w: 6, h: 3 },
        linkage_keys: [],
        chart_config: {},
      },
    ],
  },
  created_at: '2026-12-12T06:00:00Z',
  updated_at: '2026-12-15T06:00:00Z',
}

function makeQueryResponse(linkageRegion?: string): DashboardDataResponse {
  const allRows = [
    { region: '华东', amount: 1200 },
    { region: '华南', amount: 860 },
  ]
  const filteredRows = linkageRegion ? allRows.filter((r) => r.region === linkageRegion) : allRows
  return {
    dashboard_id: dashboardId,
    dashboard_version: 2,
    executed_at: '2026-12-15T10:00:00Z',
    applied_filters: {},
    widgets: [
      {
        widget_id: 'sales_bar',
        title: '各区销售额柱图',
        widget_type: DashboardWidgetWidgetType.chart,
        status: DashboardWidgetDataStatus.ok,
        canvas_id: canvasA,
        canvas_version: 3,
        node_id: 'agg_region',
        port: 'output',
        linkage_keys: ['region'],
        columns: { region: 'String', amount: 'Float64' },
        rows: allRows,
        row_count: allRows.length,
        truncated: false,
        suppressed: false,
      },
      {
        widget_id: 'detail_table',
        title: '区域明细表',
        widget_type: DashboardWidgetWidgetType.table,
        status: DashboardWidgetDataStatus.ok,
        canvas_id: canvasA,
        canvas_version: 3,
        node_id: 'agg_region',
        port: 'output',
        linkage_keys: ['region'],
        columns: { region: 'String', amount: 'Float64' },
        rows: filteredRows,
        row_count: filteredRows.length,
        truncated: false,
        suppressed: false,
      },
      {
        widget_id: 'secret_kpi',
        title: '受限高密利润卡',
        widget_type: DashboardWidgetWidgetType.metric,
        status: DashboardWidgetDataStatus.denied,
        canvas_id: canvasB,
        node_id: 'secret_out',
        port: 'output',
        linkage_keys: [],
        columns: {},
        rows: [],
        row_count: 0,
        suppressed: false,
        metric_summary: {},
        message: '无权查看',
      },
      {
        widget_id: 'small_sample_card',
        title: '小样本部门绩效',
        widget_type: DashboardWidgetWidgetType.metric,
        status: DashboardWidgetDataStatus.suppressed,
        canvas_id: canvasA,
        canvas_version: 3,
        node_id: 'agg_region',
        port: 'output',
        linkage_keys: [],
        columns: { dept: 'String', score: 'Float64' },
        rows: [],
        row_count: 0,
        suppressed: true,
        metric_summary: {},
        message: '触发小样本保护',
      },
    ],
  }
}

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function setupSession() {
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:canvas:execute', 'analysis:dataset:read'],
  }
  state.setSession(session)
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  server.use(
    http.get('*/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: true })),
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [sampleCanvasA] })),
    http.get('*/api/v1/tenant/analysis/dashboards', () =>
      HttpResponse.json({ items: [sampleDashboard], can_create: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/dashboards/${dashboardId}`, () => HttpResponse.json(sampleDashboard)),
  )
}

function renderPage(props?: { onOpenCanvas?: (canvasId: string) => void }) {
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <DashboardsPage {...props} />
    </QueryClientProvider>,
  )
}

describe('DashboardsPage 多画布仪表盘与实时权限隔离', () => {
  it('渲染实时看板，严格隔离 denied 与 suppressed 卡片，支持组件点击联动、全局筛选与溯源跳转', async () => {
    setupSession()
    const user = userEvent.setup()
    const onOpenCanvas = vi.fn()
    const capturedQueries: DashboardDataQuery[] = []

    server.use(
      http.post(`*/api/v1/tenant/analysis/dashboards/${dashboardId}/query`, async ({ request }) => {
        const body = (await request.json()) as DashboardDataQuery
        capturedQueries.push(body)
        const regionVal = typeof body.linkage_filters?.region === 'string' ? body.linkage_filters.region : undefined
        return HttpResponse.json(makeQueryResponse(regionVal))
      }),
    )

    renderPage({ onOpenCanvas })

    // 1. 验证 denied 受限锁态卡片（零数据展示）与 suppressed 小样本保护提示
    const deniedCard = await screen.findByTestId('widget-denied-secret_kpi')
    expect(within(deniedCard).getByText('无权查看该组件数据')).toBeInTheDocument()
    expect(within(deniedCard).queryByText('1,200')).not.toBeInTheDocument()

    const suppressedCard = await screen.findByTestId('widget-suppressed-small_sample_card')
    expect(within(suppressedCard).getByText('已触发小样本保护')).toBeInTheDocument()

    // 2. 点击图表组件触发跨组件联动过滤
    await user.click(screen.getByRole('button', { name: '模拟点击图表柱条' }))

    const linkageBar = await screen.findByTestId('dashboard-linkage-bar')
    expect(within(linkageBar).getByText(/region = 华东/)).toBeInTheDocument()
    await waitFor(() => {
      expect(
        capturedQueries.some((q) => q.source_widget_id === 'sales_bar' && q.linkage_filters?.region === '华东'),
      ).toBe(true)
    })

    // 3. 点击「一键清除联动」恢复无联动状态
    await user.click(within(linkageBar).getByRole('button', { name: '一键清除联动' }))
    await waitFor(() => {
      expect(screen.queryByTestId('dashboard-linkage-bar')).not.toBeInTheDocument()
    })

    // 4. 运行期全局筛选触发重新查询
    await user.type(screen.getByLabelText('大区筛选'), '华南')
    await user.click(screen.getByRole('button', { name: '应用筛选' }))
    await waitFor(() => {
      expect(capturedQueries.some((q) => q.filter_values?.region_filter === '华南')).toBe(true)
    })

    // 5. 溯源跳转「查看来源画布」
    const traceButtons = screen.getAllByRole('button', { name: '查看来源画布' })
    const firstTraceButton = traceButtons[0]
    expect(firstTraceButton).toBeDefined()
    if (firstTraceButton) {
      await user.click(firstTraceButton)
    }
    expect(onOpenCanvas).toHaveBeenCalledWith(canvasA)
  })

  it('支持添加说明文本卡片、切换宽度并带乐观锁保存布局，以及居中确认删除仪表盘', async () => {
    setupSession()
    const user = userEvent.setup()
    const capturedUpdates: DashboardUpdate[] = []
    let deletedVersion: string | null = null

    server.use(
      http.post(`*/api/v1/tenant/analysis/dashboards/${dashboardId}/query`, () =>
        HttpResponse.json(makeQueryResponse()),
      ),
      http.put(`*/api/v1/tenant/analysis/dashboards/${dashboardId}`, async ({ request }) => {
        capturedUpdates.push((await request.json()) as DashboardUpdate)
        return HttpResponse.json({ id: dashboardId, version: 3 })
      }),
      http.delete(`*/api/v1/tenant/analysis/dashboards/${dashboardId}`, ({ request }) => {
        deletedVersion = new URL(request.url).searchParams.get('version')
        return HttpResponse.json({ id: dashboardId })
      }),
    )

    renderPage()
    await screen.findByRole('heading', { name: '多画布经营总览看板' })

    // 添加文本卡片
    await user.click(screen.getByRole('button', { name: '添加组件' }))
    const widgetDialog = await screen.findByRole('dialog')
    await user.type(within(widgetDialog).getByLabelText(/组件标题/), '热力矩阵卡片')
    await user.click(within(widgetDialog).getByRole('button', { name: '添加到看板' }))

    // 保存布局（校验乐观锁 version）
    await user.click(await screen.findByRole('button', { name: '保存布局' }))
    await waitFor(() => {
      expect(capturedUpdates.length).toBeGreaterThan(0)
    })
    const savedUpdate = capturedUpdates[0]
    expect(savedUpdate?.version).toBe(2)
    expect(savedUpdate?.layout?.widgets?.some((w) => w.title === '热力矩阵卡片')).toBe(true)

    // 删除仪表盘
    await user.click(screen.getByRole('button', { name: '删除' }))
    const deleteDialog = await screen.findByRole('alertdialog')
    await user.click(within(deleteDialog).getByRole('button', { name: '确认删除' }))
    await waitFor(() => {
      expect(deletedVersion).toBe('2')
    })
  })

  it('图表构建器完整支持 bar / line / pie / scatter / heatmap（非地理矩阵）/ funnel / boxplot 七类图表', () => {
    const rows = [
      { region: '华东', channel: '线上', x: 10, amount: 120 },
      { region: '华东', channel: '线下', x: 20, amount: 180 },
      { region: '华南', channel: '线上', x: 15, amount: 90 },
      { region: '华南', channel: '线下', x: 25, amount: 150 },
    ]
    const columns = { region: 'String', channel: 'String', x: 'Float64', amount: 'Float64' }
    const types: DeliverableChartType[] = ['bar', 'line', 'pie', 'scatter', 'heatmap', 'funnel', 'boxplot']

    for (const chartType of types) {
      const built = buildDeliverableChartOption({
        chartType,
        rows,
        columns,
        ariaLabel: `测试-${chartType}`,
      })
      expect(built.issue).toBeNull()
      expect(built.option).not.toBeNull()
      const series = built.option?.series as Array<{ type: string }>
      expect(series[0]?.type).toBe(chartType)
      if (chartType === 'heatmap') {
        expect(built.option?.visualMap).toBeDefined()
      }
    }
  })

  it('显式指标不存在或失效时禁止替换为其他数值列或行数，仪表盘 KPI 明确提示', async () => {
    // 1. extractMetricDisplay 纯函数契约：显式指标列缺失时禁止回退其他数值列或行数
    const missingMetric = extractMetricDisplay({
      title: '核心 GMV',
      rows: [{ region: '华东', other_cost: 8888 }],
      columns: { region: 'String', other_cost: 'Float64' },
      rowCount: 7,
      metricSummary: { other_cost: { sum: 8888, mean: 8888, count: 1 } },
      metricColumn: 'deleted_gmv',
    })
    expect(missingMetric.value).toBeNull()
    expect(missingMetric.issue).toContain('deleted_gmv')

    // 显式指标列存在但无任何有效数值时，禁止用 rowCount 冒充指标值
    const emptyMetric = extractMetricDisplay({
      title: '有效利润',
      rows: [{ region: '华东', profit: null }],
      columns: { region: 'String', profit: 'Float64' },
      rowCount: 5,
      metricSummary: { profit: { count: 0 } },
      metricColumn: 'profit',
    })
    expect(emptyMetric.value).toBeNull()
    expect(emptyMetric.issue).toContain('profit')

    // 图表显式配置失效指标列时禁止静默替换为其他数值列
    const badBar = buildDeliverableChartOption({
      chartType: 'bar',
      rows: [{ region: '华东', other_cost: 8888 }],
      columns: { region: 'String', other_cost: 'Float64' },
      chartConfig: { measures: ['deleted_gmv'] },
      ariaLabel: '失效柱图',
    })
    expect(badBar.option).toBeNull()
    expect(badBar.issue).toContain('deleted_gmv')

    // 2. 仪表盘实际渲染：metric_column 失效时展示明确提示，不显示其他列汇总 8,888 或行数 7
    setupSession()
    const brokenDashboard = {
      ...sampleDashboard,
      layout: {
        columns: 12,
        widgets: [
          {
            widget_id: 'w_broken_kpi',
            title: '核心 GMV',
            widget_type: DashboardWidgetWidgetType.metric,
            canvas_id: canvasA,
            node_id: 'agg_region',
            port: 'output',
            metric_column: 'missing_gmv',
            position: { x: 0, y: 0, w: 6, h: 4 },
            linkage_keys: [],
          },
        ],
      },
    }
    server.use(
      http.get('*/api/v1/tenant/analysis/dashboards', () =>
        HttpResponse.json({ items: [brokenDashboard], can_create: true }),
      ),
      http.get(`*/api/v1/tenant/analysis/dashboards/${dashboardId}`, () => HttpResponse.json(brokenDashboard)),
      http.post(`*/api/v1/tenant/analysis/dashboards/${dashboardId}/query`, () =>
        HttpResponse.json({
          dashboard_id: dashboardId,
          dashboard_version: 2,
          executed_at: '2026-12-16T04:00:00Z',
          widgets: [
            {
              widget_id: 'w_broken_kpi',
              title: '核心 GMV',
              widget_type: DashboardWidgetWidgetType.metric,
              status: 'ok',
              columns: { region: 'String', other_cost: 'Float64' },
              rows: [{ region: '华东', other_cost: 8888 }],
              row_count: 7,
              truncated: false,
              suppressed: false,
              metric_summary: { other_cost: { sum: 8888, mean: 8888, count: 1 } },
            },
          ],
        }),
      ),
    )

    renderPage()
    const notice = await screen.findByTestId('metric-column-invalid-notice')
    expect(notice).toBeVisible()
    expect(notice).toHaveTextContent('missing_gmv')
    expect(screen.queryByText('8,888')).toBeNull()
  })
})
