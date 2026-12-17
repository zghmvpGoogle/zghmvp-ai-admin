import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AnalysisReportMode,
  AnalysisScheduleTargetKind,
  AnalysisShareTargetKind,
  DashboardWidgetWidgetType,
  PublicShareReportBlockStatus,
  ReportBlockBlockType,
  SessionType,
  type AutonomousFindingItem,
  type CurrentSessionResponse,
  type DashboardWidget,
  type Plan,
  type ReportBlock,
} from '@/api/generated/model'
import {
  buildDrillLinkageFilters,
  buildEffectiveChartSelection,
  canEnableChartSelection,
  computeDrillView,
  extractAdditiveAggregateColumns,
  extractBrushedValuesFromEvent,
} from '@/components/charts/chart-interactions'
import { AuthenticatedImageFigure } from '@/features/analysis-deliverables/components/AuthenticatedImageFigure'
import { DeliverableChart } from '@/features/analysis-deliverables/components/DeliverableChart'
import {
  autoPackDashboardWidgets,
  moveWidgetToGrid,
  nudgeWidgetWithKeyboard,
  positionsOverlap,
  resizeWidgetToGrid,
} from '@/features/analysis-deliverables/dashboards/dashboard-layout'
import { DashboardAiProposeModal } from '@/features/analysis-deliverables/dashboards/DashboardAiProposeModal'
import { validateAndNormalizeReportBlocks } from '@/features/analysis-deliverables/reports/report-helpers'
import {
  clearPendingCanvasBranchHandoff,
  consumePendingCanvasBranchHandoff,
  stashPendingCanvasBranchHandoff,
} from '@/features/analysis-deliverables/utils/canvas-branch-handoff'
import { ScheduleFormModal } from '@/features/analysis-automation/ScheduleFormModal'
import { EpistemicFindingCard } from '@/features/canvas/AutonomousExploreDrawer'
import { BranchFromFindingModal } from '@/features/canvas/FindingActionsModals'
import { PublicShareViewerPage } from '@/features/public-share/PublicShareViewerPage'
import { TenantWorkspaceOverviewPage } from '@/features/workspace/TenantWorkspaceOverviewPage'
import { createSessionManager } from '@/lib/session-manager'

const server = setupServer()

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  clearPendingCanvasBranchHandoff()
})

afterAll(() => {
  server.close()
})

function renderWithQueryClient(ui: React.ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>)
}

function renderWithRouterAndQuery(ui: React.ReactElement, initialPath = '/workspace') {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  const rootRoute = createRootRoute()
  const targetRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: initialPath,
    component: () => ui,
  })
  const catchAllRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/$',
    component: () => <div data-testid="navigated-route" />,
  })
  const routeTree = rootRoute.addChildren([targetRoute, catchAllRoute])
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })
  return {
    router,
    ...render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    ),
  }
}

function makeTenantSession(
  permissions: string[],
  menus: Array<{ key: string; title: string; path: string }>,
): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'analyst',
      display_name: '测试分析师',
      email: 'analyst@example.com',
    },
    tenant: {
      tenant_id: '00000000-0000-4000-8000-000000000099',
      code: 'acme',
      name: '星海集团',
    },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000020',
      employee_no: 'E001',
      display_name: '林晓',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000030', name: '分析部' },
    },
    permissions,
    menus,
    support: null,
  }
}

describe('第 8 批交付核心回归：仪表盘拖拽与AI提案、图表下钻框选、受控图片与模板、洞察动作、工作台概览', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('BL-028: 12 列自由拖拽/缩放与键盘排版严格防重叠并保持合法边界', () => {
    const widgets: DashboardWidget[] = [
      {
        widget_id: 'w1',
        title: '销售趋势',
        widget_type: DashboardWidgetWidgetType.chart,
        position: { x: 0, y: 0, w: 6, h: 4 },
      },
      {
        widget_id: 'w2',
        title: '大区占比',
        widget_type: DashboardWidgetWidgetType.chart,
        position: { x: 6, y: 0, w: 6, h: 4 },
      },
    ]

    const moved = moveWidgetToGrid(widgets, 'w1', 6, 0)
    const p1 = moved.find((w) => w.widget_id === 'w1')?.position
    const p2 = moved.find((w) => w.widget_id === 'w2')?.position
    expect(p1).toEqual({ x: 6, y: 0, w: 6, h: 4 })
    expect(p1 && p2 ? positionsOverlap(p1, p2) : true).toBe(false)
    expect(p2?.y).toBeGreaterThanOrEqual(4)

    const resized = resizeWidgetToGrid(widgets, 'w1', 9, 5)
    const rp1 = resized.find((w) => w.widget_id === 'w1')?.position
    const rp2 = resized.find((w) => w.widget_id === 'w2')?.position
    expect(rp1).toEqual({ x: 0, y: 0, w: 9, h: 5 })
    expect(rp1 && rp2 ? positionsOverlap(rp1, rp2) : true).toBe(false)

    const nudged = nudgeWidgetWithKeyboard(widgets, 'w1', 'ArrowRight', true)
    expect(nudged?.widgets.find((w) => w.widget_id === 'w1')?.position?.w).toBe(7)
    expect(nudged?.announcement).toContain('7 列')

    const packed = autoPackDashboardWidgets(moved)
    expect(packed[0]?.position).toEqual({ x: 0, y: 0, w: 6, h: 4 })
    expect(packed[1]?.position).toEqual({ x: 6, y: 0, w: 6, h: 4 })
  })

  it('BL-028: AI 建议看板提案默认不自动保存，须人工预览确认后触发创建', async () => {
    const user = userEvent.setup()
    const onConfirmCreate = vi.fn()
    server.use(
      http.post('*/api/v1/tenant/analysis/dashboards/propose', () =>
        HttpResponse.json({
          auto_saved: false,
          suggested_name: '华东经营总览看板',
          suggested_description: '按大区与渠道汇总核心经营指标',
          rationale: '顶部放置 KPI 卡片，下方并排趋势图与结构对比图。',
          layout: {
            columns: 12,
            widgets: [
              {
                widget_id: 'w_kpi',
                title: '总销售额',
                widget_type: 'metric',
                canvas_id: '00000000-0000-4000-8000-000000000111',
                node_id: 'agg_1',
                port: 'output',
                position: { x: 0, y: 0, w: 4, h: 3 },
                linkage_keys: ['region'],
              },
            ],
          },
          global_filters: [],
          widget_reasons: { w_kpi: '展示核心总销售额' },
          model_name: 'mock-planner-v7',
          provider_code: 'openai_compat',
          cost_cny: '0.001200',
        }),
      ),
    )

    renderWithQueryClient(
      <DashboardAiProposeModal
        isOpen
        canvases={[
          {
            id: '00000000-0000-4000-8000-000000000111',
            name: '销售汇总画布',
            version: 2,
            is_recipe: false,
            parameters: [],
            can_edit: true,
            is_owner: true,
            definition: { schema_version: 2, nodes: [], edges: [] },
            python_provenance: {},
            confirmations: {},
            updated_at: '2026-12-18T00:00:00Z',
          },
        ]}
        projects={[]}
        canCreateDashboard
        canApplyToCurrentDraft={false}
        isApplying={false}
        onClose={vi.fn()}
        onConfirmCreate={onConfirmCreate}
      />,
    )

    await user.click(screen.getByText('销售汇总画布'))
    await user.click(screen.getByTestId('generate-ai-dashboard-proposal-btn'))

    await waitFor(() => {
      expect(screen.getByTestId('ai-dashboard-proposal-preview')).toBeInTheDocument()
    })
    expect(screen.getByText(/提案尚未自动保存/)).toBeInTheDocument()
    expect(onConfirmCreate).not.toHaveBeenCalled()

    await user.click(screen.getByTestId('confirm-create-ai-dashboard-btn'))
    expect(onConfirmCreate).toHaveBeenCalledTimes(1)
    const createdProposal = onConfirmCreate.mock.calls[0]?.[0] as { suggested_name?: string } | undefined
    expect(createdProposal?.suggested_name).toBe('华东经营总览看板')
  })

  it('BL-029: 禁止对非可加指标/截断预览隐式求和、禁止 toFixed 丢精度，并保留完整下钻父路径与受保护禁入', () => {
    // 1. 受保护 / 涉人 / 小样本 / 仅结构结果严禁启用选区与下钻
    expect(canEnableChartSelection({ suppressed: true })).toBe(false)
    expect(canEnableChartSelection({ protectedDisplay: true })).toBe(false)
    expect(canEnableChartSelection({ schemaOnly: true })).toBe(false)
    expect(canEnableChartSelection({ personal: true })).toBe(false)
    expect(canEnableChartSelection({})).toBe(true)

    const multiLevelRows = [
      { region: '华东', store: '朝阳店', avg_price: 12.123456789, sales_sum: 100.1234567 },
      { region: '华东', store: '中心店', avg_price: 18.876543211, sales_sum: 200.0000001 },
      { region: '华南', store: '朝阳店', avg_price: 99.5, sales_sum: 500 },
    ]
    const columns = { region: 'string', store: 'string', avg_price: 'float64', sales_sum: 'float64' }

    // 2. 受保护结果不可绕过 computeDrillView
    const blocked = computeDrillView({
      rows: multiLevelRows,
      columns,
      drillHierarchy: ['region', 'store'],
      drillPath: [],
      isProtected: true,
    })
    expect(blocked.enabled).toBe(false)
    expect(blocked.filteredRows).toEqual([])

    // 3. 含非可加均值 avg_price 时严禁隐式求和，必须保留原始行与原始精度
    const nonAdditive = computeDrillView({
      rows: multiLevelRows,
      columns,
      drillHierarchy: ['region', 'store'],
      drillPath: [],
      additiveColumns: new Set(['sales_sum']),
      measureFields: ['avg_price'],
    })
    expect(nonAdditive.aggregationMode).toBe('preserved_rows')
    expect(nonAdditive.filteredRows).toHaveLength(3)
    expect(nonAdditive.filteredRows[0]?.avg_price).toBe(12.123456789)
    expect(nonAdditive.rowDisplayLabels).toEqual(['华东 / 朝阳店', '华东 / 中心店', '华南 / 朝阳店'])
    expect(nonAdditive.drillNotice).toContain('非可加口径')

    // 4. 截断预览数据严禁聚合冒充全量统计
    const truncatedView = computeDrillView({
      rows: multiLevelRows,
      columns,
      drillHierarchy: ['region', 'store'],
      drillPath: [],
      truncated: true,
      totalRowCount: 5000,
      additiveColumns: new Set(['sales_sum']),
      measureFields: ['sales_sum'],
    })
    expect(truncatedView.aggregationMode).toBe('preserved_rows')
    expect(truncatedView.isPreviewTruncated).toBe(true)
    expect(truncatedView.drillNotice).toContain('截断预览')

    // 5. 仅在非截断且全部度量被证明为 sum/count 时才精确汇总且不截断精度
    const plan: Plan = {
      schema_version: 2,
      nodes: [
        {
          id: 'agg_1',
          type: 'aggregate',
          config_version: 1,
          config: {
            groups: ['region', 'store'],
            measures: [
              { op: 'sum', column: 'amount', alias: 'sales_sum' },
              { op: 'avg', column: 'price', alias: 'avg_price' },
            ],
          },
        },
        {
          id: 'chart_1',
          type: 'chart',
          config_version: 1,
          config: { chart_type: 'bar', axis: 'region', measures: ['sales_sum'], drill_hierarchy: ['region', 'store'] },
        },
      ],
      edges: [{ id: 'e1', source: 'agg_1', source_port: 'output', target: 'chart_1', target_port: 'main', ordinal: 0 }],
    }
    const additiveCols = extractAdditiveAggregateColumns(plan, 'chart_1')
    expect(additiveCols.has('sales_sum')).toBe(true)
    expect(additiveCols.has('avg_price')).toBe(false)

    const additiveSumView = computeDrillView({
      rows: multiLevelRows,
      columns,
      drillHierarchy: ['region', 'store'],
      drillPath: [],
      additiveColumns: additiveCols,
      measureFields: ['sales_sum'],
    })
    expect(additiveSumView.aggregationMode).toBe('proven_additive_sum')
    expect(additiveSumView.filteredRows).toHaveLength(2)
    expect(additiveSumView.filteredRows[0]?.sales_sum).toBe(100.1234567 + 200.0000001)

    // 6. 下钻后完整父路径保留（含仅下钻未框选 & 下钻+框选防华东/华南同名店混入）
    const drillOnly = buildEffectiveChartSelection([{ field: 'region', value: '华东' }], null)
    expect(drillOnly.predicates).toEqual([{ field: 'region', values: ['华东'] }])

    const drillPlusBrush = buildEffectiveChartSelection([{ field: 'region', value: '华东' }], {
      field: 'store',
      values: ['朝阳店', '中心店'],
    })
    expect(drillPlusBrush.predicates).toEqual([
      { field: 'region', values: ['华东'] },
      { field: 'store', values: ['朝阳店', '中心店'] },
    ])

    const linkage = buildDrillLinkageFilters(
      [{ field: 'region', value: '华东' }],
      { field: 'store', values: ['朝阳店'] },
      ['region', 'store'],
    )
    expect(linkage).toEqual({ region: '华东', store: '朝阳店' })

    const brushed = extractBrushedValuesFromEvent({ batch: [{ selected: [{ dataIndex: [0, 2] }] }] }, [
      '华东',
      '华北',
      '华南',
    ])
    expect(brushed).toEqual(['华东', '华南'])

    // 7. DeliverableChart UI 门禁：受保护结果不显示下钻/框选栏；非可加指标多层级渲染保留原始行提示
    const { rerender } = render(
      <DeliverableChart
        chartType="bar"
        rows={multiLevelRows}
        columns={columns}
        chartConfig={{ axis: 'region', measures: ['avg_price'], drill_hierarchy: ['region', 'store'] }}
        ariaLabel="受保护柱图"
        enableBrush
        isProtected
        onCreateBranchFromSelection={vi.fn()}
      />,
    )
    expect(screen.queryByTestId('chart-drill-breadcrumbs')).toBeNull()
    expect(screen.queryByTestId('chart-drill-notice')).toBeNull()

    rerender(
      <DeliverableChart
        chartType="bar"
        rows={multiLevelRows}
        columns={columns}
        chartConfig={{ axis: 'region', measures: ['avg_price'], drill_hierarchy: ['region', 'store'] }}
        ariaLabel="非可加多层级柱图"
        enableBrush
        isProtected={false}
        additiveColumns={new Set(['sales_sum'])}
        onCreateBranchFromSelection={vi.fn()}
      />,
    )
    expect(screen.getByTestId('chart-drill-breadcrumbs')).toBeInTheDocument()
    expect(screen.getByTestId('chart-drill-notice')).toHaveTextContent('非可加口径')
  })

  it('BL-029: 仪表盘到画布选区分叉走一次性内存交接，严格校验租户会话、画布/版本、节点端口与过期并禁止重放', () => {
    const baseEntry = {
      tenantId: 'tenant-a',
      actorKey: 'acc1:emp1:3',
      canvasId: 'canvas-1',
      expectedCanvasVersion: 5,
      sourceNodeId: 'chart_1',
      sourcePort: 'output',
      predicates: [
        { field: 'region', values: ['华东'] },
        { field: 'store', values: ['朝阳店'] },
      ],
    }

    // 正常一次性消费成功，二次消费必须返回 empty
    stashPendingCanvasBranchHandoff(baseEntry, 1_000)
    const ok = consumePendingCanvasBranchHandoff({
      tenantId: 'tenant-a',
      actorKey: 'acc1:emp1:3',
      canvasId: 'canvas-1',
      currentCanvasVersion: 5,
      availableNodeIds: new Set(['agg_1', 'chart_1']),
      allowedPortsByNode: new Map([['chart_1', new Set(['output'])]]),
      staleNodeIds: new Set(),
      hasUnsavedDraft: false,
      nowMs: 2_000,
    })
    expect(ok.ok).toBe(true)
    if (ok.ok) {
      expect(ok.handoff.predicates).toHaveLength(2)
    }
    const replay = consumePendingCanvasBranchHandoff({
      tenantId: 'tenant-a',
      actorKey: 'acc1:emp1:3',
      canvasId: 'canvas-1',
      currentCanvasVersion: 5,
      availableNodeIds: new Set(['chart_1']),
      nowMs: 2_500,
    })
    expect(replay).toEqual({ ok: false, reason: 'empty' })

    // 切换租户/会话拒绝并清空
    stashPendingCanvasBranchHandoff(baseEntry, 1_000)
    expect(
      consumePendingCanvasBranchHandoff({
        tenantId: 'tenant-b',
        actorKey: 'acc1:emp1:3',
        canvasId: 'canvas-1',
        currentCanvasVersion: 5,
        availableNodeIds: new Set(['chart_1']),
        nowMs: 2_000,
      }),
    ).toEqual({ ok: false, reason: 'session_mismatch' })

    // 画布版本不匹配拒绝
    stashPendingCanvasBranchHandoff(baseEntry, 1_000)
    expect(
      consumePendingCanvasBranchHandoff({
        tenantId: 'tenant-a',
        actorKey: 'acc1:emp1:3',
        canvasId: 'canvas-1',
        currentCanvasVersion: 6,
        availableNodeIds: new Set(['chart_1']),
        nowMs: 2_000,
      }),
    ).toEqual({ ok: false, reason: 'version_mismatch' })

    // 结果过期或节点端口不匹配拒绝
    stashPendingCanvasBranchHandoff(baseEntry, 1_000)
    expect(
      consumePendingCanvasBranchHandoff({
        tenantId: 'tenant-a',
        actorKey: 'acc1:emp1:3',
        canvasId: 'canvas-1',
        currentCanvasVersion: 5,
        availableNodeIds: new Set(['chart_1']),
        allowedPortsByNode: new Map([['chart_1', new Set(['matched'])]]),
        nowMs: 2_000,
      }),
    ).toEqual({ ok: false, reason: 'port_mismatch' })

    stashPendingCanvasBranchHandoff(baseEntry, 1_000)
    expect(
      consumePendingCanvasBranchHandoff({
        tenantId: 'tenant-a',
        actorKey: 'acc1:emp1:3',
        canvasId: 'canvas-1',
        currentCanvasVersion: 5,
        availableNodeIds: new Set(['chart_1']),
        staleNodeIds: new Set(['chart_1']),
        nowMs: 2_000,
      }),
    ).toEqual({ ok: false, reason: 'result_stale' })
  })

  it('BL-009A & BL-031: 报告受控图片块校验、鉴权 Blob 读取与公开外链有界内联图片及冻结品牌页眉', async () => {
    const validBlocks: ReportBlock[] = [
      {
        block_id: 'blk_text_img',
        block_type: ReportBlockBlockType.text,
        content:
          '<figure data-rich-text-image="true" data-file-id="00000000-0000-4000-8000-000000000555" data-alt="趋势图"></figure>',
      },
      {
        block_id: 'blk_img',
        block_type: ReportBlockBlockType.image,
        title: '关键配图',
        image_file_id: '00000000-0000-4000-8000-000000000556',
        image_alt: '配图说明',
      },
    ]
    const checked = validateAndNormalizeReportBlocks(validBlocks)
    expect(checked.ok).toBe(true)

    const missingImg = validateAndNormalizeReportBlocks([
      { block_id: 'blk_img_empty', block_type: ReportBlockBlockType.image, title: '缺图', image_file_id: null },
    ])
    expect(missingImg.ok).toBe(false)

    // 受控图片组件通过鉴权 fetcher 获取 Blob 并正确释放 ObjectURL
    const createObjUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-report-img')
    const revokeObjUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const fetchAsset = vi.fn().mockResolvedValue(new Blob(['png'], { type: 'image/png' }))
    const { unmount } = render(
      <AuthenticatedImageFigure
        fileId="00000000-0000-4000-8000-000000000556"
        alt="季度走势图"
        caption="图 1 · 季度走势"
        fetchAsset={fetchAsset}
      />,
    )
    await waitFor(() => {
      expect(screen.getByRole('img', { name: '季度走势图' })).toHaveAttribute('src', 'blob:mock-report-img')
    })
    unmount()
    expect(createObjUrl).toHaveBeenCalledTimes(1)
    expect(revokeObjUrl).toHaveBeenCalledWith('blob:mock-report-img')

    // 公开分享页直接消费主响应有界内联的已授权图片与冻结品牌页眉（零额外公开图片端点请求）
    server.use(
      http.get('*/api/v1/public/analysis-shares/acme/tok-123', () =>
        HttpResponse.json({
          share_link_id: '00000000-0000-4000-8000-000000000777',
          tenant_code: 'acme',
          target_kind: AnalysisShareTargetKind.report_snapshot,
          title: 'Q4 经营复盘报告',
          target_version: 1,
          allow_embed: false,
          expires_at: '2026-12-30T00:00:00Z',
          view_count: 1,
          max_views: 5,
          generated_at: '2026-12-18T00:00:00Z',
          inline_images: {
            '00000000-0000-4000-8000-000000000556': {
              content_type: 'image/png',
              data_base64:
                'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
              sha256: 'a'.repeat(64),
              size_bytes: 67,
            },
          },
          brand_style: {
            header_title: '星海集团经营分析部',
            header_subtitle: '内部机密受控报告',
            footer_text: '仅供授权人员审阅',
            theme_preset: 'executive',
            accent_color: '#1D4ED8',
            header_bg_color: '#F8FAFC',
          },
          report_blocks: [
            {
              block_id: 'img_1',
              block_type: ReportBlockBlockType.image,
              title: '核心配图',
              status: PublicShareReportBlockStatus.ok,
              image_file_id: '00000000-0000-4000-8000-000000000556',
              image_alt: '公开快照图',
              image_caption: '冻结快照配图',
            },
          ],
        }),
      ),
    )

    renderWithQueryClient(<PublicShareViewerPage tenantCode="acme" token="tok-123" />)
    await waitFor(() => {
      expect(screen.getByTestId('public-share-brand-banner')).toHaveTextContent('星海集团经营分析部')
    })
    expect(screen.getByTestId('public-share-brand-footer')).toHaveTextContent('仅供授权人员审阅')
    await waitFor(() => {
      expect(screen.getByRole('img', { name: '公开快照图' })).toHaveAttribute('src', 'blob:mock-report-img')
    })
  })

  it('BL-031: ScheduleFormModal 支持自动定期报告在「已有分析报告」与「可复用报告模板」间切换', async () => {
    const user = userEvent.setup()
    let postedBody: Record<string, unknown> | null = null
    server.use(
      http.get('*/api/v1/tenant/analysis/report-templates', () =>
        HttpResponse.json({
          items: [
            {
              id: '00000000-0000-4000-8000-000000000888',
              name: '周度经营复盘模板',
              mode: AnalysisReportMode.static,
              blocks: [],
              version: 1,
              owner_employee_id: '00000000-0000-4000-8000-000000000020',
              can_edit: true,
              created_at: '2026-12-18T00:00:00Z',
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
          can_create: true,
        }),
      ),
      http.post('*/api/v1/tenant/analysis/schedules', async ({ request }) => {
        postedBody = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          id: '00000000-0000-4000-8000-000000000999',
          name: String(postedBody.name),
          target_kind: AnalysisScheduleTargetKind.auto_report,
          report_id: null,
          report_template_id: '00000000-0000-4000-8000-000000000888',
          trigger_kind: 'cron',
          cron_expr: '0 9 * * 1',
          timezone: 'Asia/Shanghai',
          status: 'active',
          owner_account_id: '00000000-0000-4000-8000-000000000010',
          owner_employee_id: '00000000-0000-4000-8000-000000000020',
          version: 1,
          can_edit: true,
          created_at: '2026-12-18T00:00:00Z',
          updated_at: '2026-12-18T00:00:00Z',
        })
      }),
    )

    const onSaved = vi.fn()
    renderWithQueryClient(
      <ScheduleFormModal
        isOpen
        mode="create"
        target={null}
        projects={[]}
        canvases={[]}
        datasets={[]}
        reports={[]}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    )

    await user.type(screen.getByLabelText(/调度名称/), '每周模板自动报告')
    await user.click(screen.getByRole('button', { name: /调度目标类型/ }))
    await user.click(await screen.findByRole('option', { name: /自动定期报告/ }))
    await user.click(screen.getByRole('radio', { name: '可复用报告模板' }))
    await user.click(screen.getByRole('button', { name: /目标报告模板/ }))
    await user.click(await screen.findByRole('option', { name: /周度经营复盘模板/ }))
    await user.click(screen.getByRole('button', { name: '创建调度' }))

    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledTimes(1)
    })
    expect(postedBody).toMatchObject({
      target_kind: 'auto_report',
      report_id: null,
      report_template_id: '00000000-0000-4000-8000-000000000888',
    })
  })

  it('BL-009C: 洞察卡片展示分支探索与加入报告入口，且分支目标绝不拼接发现标题泄露敏感文案', async () => {
    const user = userEvent.setup()
    const finding: AutonomousFindingItem = {
      category: 'fact',
      title: '敏感客户大单异动 TOP1',
      detail: '华东渠道均值显著高于均值基线。',
      confidence: 'high',
      evidence_node_id: 'agg_1',
      execution_verified: true,
      calculation_evidence: {
        run_id: '00000000-0000-4000-8000-000000000321',
        node_id: 'agg_1',
        port: 'output',
        node_type: 'aggregate',
        canvas_version: 2,
        plan_digest: 'a'.repeat(64),
      },
    }
    const onContinueBranch = vi.fn()
    const onAppendToReport = vi.fn()

    render(
      <EpistemicFindingCard
        finding={finding}
        index={0}
        actionPrefix="proactive-finding"
        canContinueBranch
        onContinueBranch={onContinueBranch}
        canAppendToReport
        onAppendToReport={onAppendToReport}
      />,
    )

    await user.click(screen.getByTestId('proactive-finding-continue-branch-0'))
    expect(onContinueBranch).toHaveBeenCalledWith(finding, 0, 'agg_1', 'output')

    await user.click(screen.getByTestId('proactive-finding-append-report-0'))
    expect(onAppendToReport).toHaveBeenCalledWith(finding, 0, false)

    const onConfirmBranch = vi.fn()
    render(
      <BranchFromFindingModal
        isOpen
        target={{
          finding,
          findingIndex: 0,
          sourceTaskId: '00000000-0000-4000-8000-000000000444',
          anchorNodeId: 'agg_1',
          anchorPort: 'output',
        }}
        isPending={false}
        errorMessage={null}
        onClose={vi.fn()}
        onConfirm={onConfirmBranch}
      />,
    )

    const goalTextarea = screen.getByLabelText<HTMLTextAreaElement>(/分支探索目标/)
    expect(goalTextarea.value).not.toContain('敏感客户大单异动')
    await user.click(screen.getByTestId('confirm-branch-from-finding-btn'))
    expect(onConfirmBranch).toHaveBeenCalledWith(
      expect.objectContaining({
        branchFromNodeId: 'agg_1',
        branchFromPort: 'output',
        sourceTaskId: '00000000-0000-4000-8000-000000000444',
        sourceFindingIndex: 0,
      }),
    )
    const branchPayload = onConfirmBranch.mock.calls[0]?.[0] as { goal?: string } | undefined
    expect(branchPayload?.goal).not.toContain('敏感客户大单异动')
  })

  it('BL-032A: 租户工作台概览页按权限展示聚合模块，无分析权限时不发概览请求', async () => {
    server.use(
      http.get('*/api/v1/tenant/analysis/workspace/overview', () =>
        HttpResponse.json({
          generated_at: '2026-12-18T00:00:00Z',
          capabilities: {
            can_use_ai: true,
            can_read_canvas: true,
            can_create_canvas: true,
            can_read_datasets: true,
            can_create_dataset: true,
            can_read_reports: true,
            can_read_dashboards: true,
            can_read_tasks: true,
          },
          summary_counts: {
            canvas_count: 4,
            project_count: 2,
            dataset_count: 7,
            report_count: 3,
            active_task_count: 1,
          },
          recent_canvases: [
            {
              id: '00000000-0000-4000-8000-000000000101',
              name: '华东季度复盘画布',
              project_id: null,
              project_name: null,
              version: 3,
              is_recipe: true,
              can_edit: true,
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
          projects: [
            {
              id: '00000000-0000-4000-8000-000000000201',
              name: '市场增长专项',
              description: '季度投放复盘',
              archived: false,
              my_role: 'owner',
              canvas_count: 2,
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
          recent_data_updates: [
            {
              dataset_id: '00000000-0000-4000-8000-000000000301',
              name: '销售流水汇总',
              kind: 'file',
              version: 4,
              input_version: 2,
              project_id: null,
              project_name: null,
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
          active_tasks: [
            {
              id: '00000000-0000-4000-8000-000000000401',
              task_type: 'analysis_export',
              title: '导出 Q4 销售明细',
              status: 'running',
              progress_percent: 65,
              created_at: '2026-12-18T00:00:00Z',
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
          recent_reports: [
            {
              id: '00000000-0000-4000-8000-000000000501',
              title: 'Q4 经营复盘报告',
              mode: AnalysisReportMode.static,
              project_id: null,
              project_name: null,
              latest_published_version: 2,
              can_edit: true,
              updated_at: '2026-12-18T00:00:00Z',
            },
          ],
        }),
      ),
    )

    const authorizedManager = createSessionManager()
    authorizedManager.store.setState({
      session: makeTenantSession(
        ['analysis:canvas:read', 'analysis:dataset:read'],
        [{ key: 'tenant.analysis.canvas', title: '分析画布', path: '/analysis/canvas' }],
      ),
    })

    const { unmount } = renderWithRouterAndQuery(<TenantWorkspaceOverviewPage sessionManager={authorizedManager} />)
    await waitFor(() => {
      expect(screen.getByTestId('workspace-stat-canvases')).toHaveTextContent('4')
    })
    expect(screen.getByTestId('workspace-nl-ask-form')).toBeInTheDocument()
    expect(screen.getByTestId('workspace-recent-canvases')).toHaveTextContent('华东季度复盘画布')
    expect(screen.getByTestId('workspace-projects')).toHaveTextContent('市场增长专项')
    expect(screen.getByTestId('workspace-recent-data-updates')).toHaveTextContent('销售流水汇总')
    expect(screen.getByTestId('workspace-active-tasks')).toHaveTextContent('导出 Q4 销售明细')
    expect(screen.getByTestId('workspace-recent-reports')).toHaveTextContent('Q4 经营复盘报告')
    unmount()

    // 无 analysis:canvas:read 权限：绝不调用 overview API（若调用会触发 msw unhandled error）
    server.resetHandlers()
    const basicManager = createSessionManager()
    basicManager.store.setState({
      session: makeTenantSession(
        ['org:department:read'],
        [{ key: 'tenant.org.departments', title: '部门管理', path: '/system/departments' }],
      ),
    })
    renderWithRouterAndQuery(<TenantWorkspaceOverviewPage sessionManager={basicManager} />)
    await waitFor(() => {
      expect(screen.getByTestId('workspace-overview-basic')).toBeInTheDocument()
    })
    expect(screen.getByText('部门管理')).toBeInTheDocument()
  })
})
