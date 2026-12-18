import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnalysisReportMode,
  ErrorCode,
  RenderedReportBlockStatus,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  SessionType,
  type CanvasItem,
  type DynamicReportRenderResponse,
  type ReportItem,
  type ReportPublishRequest,
  type ReportSnapshotDetail,
  type ReportSnapshotList,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import type { ChartProps } from '@/components/charts/Chart'
import { ReportsPage } from '@/features/analysis-deliverables/reports/ReportsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import * as downloadLib from '@/lib/download'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

vi.mock('@/components/charts/Chart', () => ({
  Chart: ({ ariaLabel }: ChartProps) => <div data-testid="mock-report-chart">{ariaLabel}</div>,
}))

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }
const ownerId = '00000000-0000-4000-8000-000000000801'
const accountId = '00000000-0000-4000-8000-000000000701'
const canvasId = '00000000-0000-4000-8000-000000000601'
const dynamicReportId = '00000000-0000-4000-8000-000000000901'
const staticReportId = '00000000-0000-4000-8000-000000000902'

const sampleCanvas: CanvasItem = {
  id: canvasId,
  name: '季度营收复盘画布',
  project_id: null,
  version: 4,
  updated_at: '2026-12-15T06:00:00Z',
  is_recipe: false,
  parameters: [],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: {
    schema_version: 2,
    edges: [],
    nodes: [{ id: 'agg_q4', type: 'output', label: 'Q4 汇总', config_version: 1, config: { display: 'table' } }],
  },
}

const dynamicReport: ReportItem = {
  id: dynamicReportId,
  project_id: null,
  title: 'Q4 动态经营跟踪报告',
  description: '实时同步最新画布数据',
  mode: AnalysisReportMode.dynamic,
  latest_published_version: 0,
  version: 2,
  owner_employee_id: ownerId,
  can_edit: true,
  canvas_ids: [canvasId],
  blocks: [
    {
      block_id: 'intro_text',
      block_type: ReportBlockBlockType.text,
      title: '背景概述',
      content: '<h2>执行摘要</h2><p>本报告自动聚合华东与华南渠道最新业绩。</p>',
      port: 'output',
    },
    {
      block_id: 'q4_chart',
      block_type: ReportBlockBlockType.canvas_chart,
      title: '区域营收柱图',
      canvas_id: canvasId,
      node_id: 'agg_q4',
      port: 'output',
      chart_config: { chart_type: 'bar' },
    },
    {
      block_id: 'ai_finding',
      block_type: ReportBlockBlockType.ai_conclusion,
      title: '核心统计发现',
      content: '华东区同比增长显著高于全盘均值。',
      conclusion_category: ReportBlockConclusionCategory.statistical_finding,
      evidence_note: '口径基于季度营收复盘画布 v4 汇总节点',
      canvas_id: canvasId,
      node_id: 'agg_q4',
      port: 'output',
    },
  ],
  created_at: '2026-12-12T06:00:00Z',
  updated_at: '2026-12-15T06:00:00Z',
}

const staticReport: ReportItem = {
  id: staticReportId,
  project_id: null,
  title: 'Q4 静态定版归档报告',
  description: '用于管理层评审封版归档',
  mode: AnalysisReportMode.static,
  latest_published_version: 2,
  version: 3,
  owner_employee_id: ownerId,
  can_edit: true,
  canvas_ids: [canvasId],
  blocks: dynamicReport.blocks,
  created_at: '2026-12-10T06:00:00Z',
  updated_at: '2026-12-15T06:00:00Z',
}

const dynamicRenderResp: DynamicReportRenderResponse = {
  report_id: dynamicReportId,
  report_version: 2,
  title: dynamicReport.title,
  mode: AnalysisReportMode.dynamic,
  rendered_at: '2026-12-15T11:30:00Z',
  blocks: [
    {
      block_id: 'intro_text',
      block_type: ReportBlockBlockType.text,
      title: '背景概述',
      status: RenderedReportBlockStatus.ok,
      content: '<h2>执行摘要</h2><p>本报告自动聚合华东与华南渠道最新业绩。</p>',
    },
    {
      block_id: 'q4_chart',
      block_type: ReportBlockBlockType.canvas_chart,
      title: '区域营收柱图',
      status: RenderedReportBlockStatus.ok,
      canvas_id: canvasId,
      canvas_version: 4,
      node_id: 'agg_q4',
      port: 'output',
      columns: { region: 'String', revenue: 'Float64' },
      rows: [{ region: '华东', revenue: 3600 }],
      row_count: 1,
      suppressed: false,
      result_sha256: 'd'.repeat(64),
      chart_config: { chart_type: 'bar' },
      source_versions: [{ dataset_id: 'ds-1', name: '渠道流水表', version: 5 }],
    },
    {
      block_id: 'ai_finding',
      block_type: ReportBlockBlockType.ai_conclusion,
      title: '核心统计发现',
      status: RenderedReportBlockStatus.ok,
      content: '华东区同比增长显著高于全盘均值。',
      conclusion_category: ReportBlockConclusionCategory.statistical_finding,
      evidence_note: '口径基于季度营收复盘画布 v4 汇总节点',
    },
  ],
}

const snapshotListResp: ReportSnapshotList = {
  report_id: staticReportId,
  items: [
    {
      id: '00000000-0000-4000-8000-000000000912',
      report_id: staticReportId,
      publish_version: 2,
      publish_note: '管理层复审最终版',
      title: staticReport.title,
      snapshot_sha256: '2'.repeat(64),
      published_by_account_id: accountId,
      published_by_employee_id: ownerId,
      published_at: '2026-12-15T10:00:00Z',
    },
    {
      id: '00000000-0000-4000-8000-000000000911',
      report_id: staticReportId,
      publish_version: 1,
      publish_note: '初版封版',
      title: staticReport.title,
      snapshot_sha256: '1'.repeat(64),
      published_by_account_id: accountId,
      published_by_employee_id: ownerId,
      published_at: '2026-12-13T10:00:00Z',
    },
  ],
}

function makeSnapshotDetail(version: number, note: string, sha: string): ReportSnapshotDetail {
  return {
    id: `00000000-0000-4000-8000-00000000091${String(version)}`,
    report_id: staticReportId,
    publish_version: version,
    publish_note: note,
    title: staticReport.title,
    snapshot_sha256: sha,
    published_by_account_id: accountId,
    published_by_employee_id: ownerId,
    published_at: '2026-12-15T10:00:00Z',
    frozen_blocks: dynamicRenderResp.blocks,
    evidence: {
      canvases: {
        [canvasId]: { canvas_id: canvasId, name: '季度营收复盘画布', version: version + 2 },
      },
      sources: [{ dataset_id: 'ds-1', dataset_name: '渠道流水表', dataset_version: version + 3, input_version: 2 }],
      rule_versions: {
        business_rule_sets: {
          'rule-1': { rule_set_id: 'rule-1', name: '区域名称映射', version_no: 2 },
        },
      },
    },
  }
}

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  vi.restoreAllMocks()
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
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [sampleCanvas] })),
    http.get('*/api/v1/tenant/analysis/reports', () =>
      HttpResponse.json({ items: [dynamicReport, staticReport], can_create: true }),
    ),
    http.get(`*/api/v1/tenant/analysis/reports/${dynamicReportId}`, () => HttpResponse.json(dynamicReport)),
    http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}`, () => HttpResponse.json(staticReport)),
    http.get(`*/api/v1/tenant/analysis/reports/${dynamicReportId}/snapshots`, () =>
      HttpResponse.json({ report_id: dynamicReportId, items: [] }),
    ),
    http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}/snapshots`, () => HttpResponse.json(snapshotListResp)),
    http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}/snapshots/2`, () =>
      HttpResponse.json(makeSnapshotDetail(2, '管理层复审最终版', '2'.repeat(64))),
    ),
    http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}/snapshots/1`, () =>
      HttpResponse.json(makeSnapshotDetail(1, '初版封版', '1'.repeat(64))),
    ),
    http.post(`*/api/v1/tenant/analysis/reports/${dynamicReportId}/render`, () => HttpResponse.json(dynamicRenderResp)),
  )
}

function renderPage(props?: { onOpenCanvas?: (canvasId: string) => void }) {
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <ReportsPage {...props} />
    </QueryClientProvider>,
  )
}

describe('ReportsPage 动态与静态协作分析报告工作室', () => {
  it('动态模式支持富文本工具栏编排、实时刷新、AI 结论分类徽章与溯源画布跳转', async () => {
    setupSession()
    const user = userEvent.setup()
    const onOpenCanvas = vi.fn()
    renderPage({ onOpenCanvas })

    // 编排器中加载 Tiptap 富文本格式工具栏
    expect(await screen.findByRole('heading', { name: 'Q4 动态经营跟踪报告' })).toBeInTheDocument()
    expect(screen.getByRole('toolbar', { name: '富文本格式工具栏' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '加粗' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '引用' })).toBeInTheDocument()

    // 触发动态模式「实时刷新」
    await user.click(screen.getByRole('button', { name: '实时刷新' }))

    // 自动切换至动态实时预览并渲染全部块
    expect(await screen.findByTestId('rich-view-intro_text')).toBeInTheDocument()
    expect(screen.getByText('本报告自动聚合华东与华南渠道最新业绩。')).toBeInTheDocument()
    expect(screen.getByTestId('mock-report-chart')).toBeInTheDocument()
    expect(screen.getByText('统计发现')).toBeInTheDocument()
    expect(screen.getByText('口径基于季度营收复盘画布 v4 汇总节点')).toBeInTheDocument()

    // 溯源跳转画布
    await user.click(screen.getByRole('button', { name: '溯源画布' }))
    expect(onOpenCanvas).toHaveBeenCalledWith(canvasId)
  })

  it('静态模式支持封版发布、历史版本切换、源数据变更不漂移凭证展示与 HTML/Markdown/JSON 后端导出下载', async () => {
    setupSession()
    const user = userEvent.setup()
    const downloadSpy = vi.spyOn(downloadLib, 'triggerBrowserBlobDownload').mockImplementation(() => undefined)
    const capturedPublishes: ReportPublishRequest[] = []
    const exportedFormats: string[] = []

    server.use(
      http.post(`*/api/v1/tenant/analysis/reports/${staticReportId}/publish`, async ({ request }) => {
        const body = (await request.json()) as ReportPublishRequest
        capturedPublishes.push(body)
        return HttpResponse.json(makeSnapshotDetail(3, body.publish_note ?? 'v3 封版', '3'.repeat(64)))
      }),
      http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}/snapshots/:ver/export`, ({ request, params }) => {
        const format = new URL(request.url).searchParams.get('export_format') ?? 'html'
        exportedFormats.push(`${String(params.ver)}:${format}`)
        return new HttpResponse(`exported-${format}-payload`, {
          status: 200,
          headers: {
            'Content-Type': 'application/octet-stream',
            'Content-Disposition': `attachment; filename="report-v${String(params.ver)}.${format}"`,
          },
        })
      }),
    )

    renderPage()

    // 选中静态报告
    await user.click(await screen.findByRole('option', { name: /Q4 静态定版归档报告/ }))
    expect(await screen.findByRole('heading', { name: 'Q4 静态定版归档报告' })).toBeInTheDocument()

    // 1. 封版发布
    await user.click(screen.getByRole('button', { name: '封版发布' }))
    const publishDialog = await screen.findByRole('dialog')
    await user.type(within(publishDialog).getByLabelText(/发布说明/), '董事会归档定稿')
    await user.click(within(publishDialog).getByRole('button', { name: '确认封版发布' }))

    await waitFor(() => {
      expect(capturedPublishes.length).toBeGreaterThan(0)
    })
    const publishedReq = capturedPublishes[0]
    expect(publishedReq?.version).toBe(3)
    expect(publishedReq?.publish_note).toBe('董事会归档定稿')

    // 2. 查看不可变快照凭证与「源数据变更不漂移」徽章
    const verifyCard = await screen.findByTestId('snapshot-verification-card')
    expect(within(verifyCard).getByText('源数据变更不漂移')).toBeInTheDocument()
    expect(within(verifyCard).getByText('2'.repeat(64))).toBeInTheDocument()
    expect(within(verifyCard).getByText(/区域名称映射 v2/)).toBeInTheDocument()

    // 3. 切换历史快照版本 v1
    await user.click(screen.getByRole('button', { name: 'v1' }))
    expect(await screen.findByText('初版封版')).toBeInTheDocument()
    expect(screen.getByText('1'.repeat(64))).toBeInTheDocument()

    // 4. 依次触发后端认证流式导出 PDF / Word / PPT / HTML / Markdown / JSON（全部 6 种正式格式）
    await user.click(screen.getByRole('button', { name: '导出 PDF' }))
    await user.click(screen.getByRole('button', { name: '导出 Word' }))
    await user.click(screen.getByRole('button', { name: '导出 PPT' }))
    await user.click(screen.getByRole('button', { name: '导出 HTML' }))
    await user.click(screen.getByRole('button', { name: '导出 Markdown' }))
    await user.click(screen.getByRole('button', { name: '导出 JSON' }))

    await waitFor(() => {
      expect(exportedFormats).toEqual(['1:pdf', '1:docx', '1:pptx', '1:html', '1:md', '1:json'])
    })
    expect(downloadSpy).toHaveBeenCalledTimes(6)
    expect(downloadSpy).toHaveBeenNthCalledWith(1, expect.any(Blob), 'report-v1.pdf')
    expect(downloadSpy).toHaveBeenNthCalledWith(2, expect.any(Blob), 'report-v1.docx')
    expect(downloadSpy).toHaveBeenNthCalledWith(3, expect.any(Blob), 'report-v1.pptx')
    expect(downloadSpy).toHaveBeenNthCalledWith(4, expect.any(Blob), 'report-v1.html')
    expect(downloadSpy).toHaveBeenNthCalledWith(5, expect.any(Blob), 'report-v1.md')
    expect(downloadSpy).toHaveBeenNthCalledWith(6, expect.any(Blob), 'report-v1.json')
  })

  it('静态快照实时权限复核被撤销（403）时展示受限锁态且不展示旧内容', async () => {
    setupSession()
    const user = userEvent.setup()

    server.use(
      http.get(`*/api/v1/tenant/analysis/reports/${staticReportId}/snapshots/2`, () =>
        HttpResponse.json({ code: ErrorCode.PERMISSION_DENIED, message: 'revoked' }, { status: 403 }),
      ),
    )

    renderPage()
    await user.click(await screen.findByRole('option', { name: /Q4 静态定版归档报告/ }))
    await user.click(screen.getByRole('tab', { name: /静态快照与导出/ }))

    const deniedBanner = await screen.findByTestId('snapshot-access-denied')
    expect(within(deniedBanner).getByText('实时权限复核未通过，无法查看该静态快照')).toBeInTheDocument()
    expect(screen.queryByTestId('snapshot-verification-card')).not.toBeInTheDocument()
  })

  it('支持新建报告、添加 AI 结论块与保存草稿，以及在动态预览中安全隔离 denied / suppressed 内容块', async () => {
    setupSession()
    const user = userEvent.setup()
    const capturedCreates: Array<Record<string, unknown>> = []
    const capturedUpdates: Array<Record<string, unknown>> = []

    server.use(
      http.post('*/api/v1/tenant/analysis/reports', async ({ request }) => {
        capturedCreates.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({ id: dynamicReportId, version: 1 })
      }),
      http.put(`*/api/v1/tenant/analysis/reports/${dynamicReportId}`, async ({ request }) => {
        capturedUpdates.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({ id: dynamicReportId, version: 3 })
      }),
      http.post(`*/api/v1/tenant/analysis/reports/${dynamicReportId}/render`, () =>
        HttpResponse.json({
          ...dynamicRenderResp,
          blocks: [
            {
              block_id: 'secret_block',
              block_type: ReportBlockBlockType.canvas_table,
              title: '受限明细块',
              status: RenderedReportBlockStatus.denied,
              rows: [],
              columns: {},
              row_count: 0,
              suppressed: false,
            },
            {
              block_id: 'small_block',
              block_type: ReportBlockBlockType.canvas_metric,
              title: '小样本指标块',
              status: RenderedReportBlockStatus.suppressed,
              rows: [],
              columns: {},
              row_count: 0,
              suppressed: true,
            },
          ],
        }),
      ),
    )

    renderPage()
    await screen.findByRole('heading', { name: 'Q4 动态经营跟踪报告' })

    // 1. 新建报告
    await user.click(screen.getByRole('button', { name: '新建报告' }))
    const createDialog = await screen.findByRole('dialog')
    await user.type(within(createDialog).getByLabelText(/报告标题/), '年度战略复盘报告')
    await user.click(within(createDialog).getByRole('button', { name: '创建报告' }))
    await waitFor(() => {
      expect(capturedCreates[0]?.title).toBe('年度战略复盘报告')
    })

    // 2. 添加 AI 结论块并填写结论与口径说明，保存报告定义
    await user.click(screen.getByRole('button', { name: 'AI 结论' }))
    const newBlock = await screen.findByTestId('editor-block-block_4')
    await user.type(within(newBlock).getByLabelText(/结论正文/), '建议 Q1 扩大华东线上渠道预算')
    await user.type(within(newBlock).getByLabelText(/口径与依据说明/), '依据近 12 个月复购数据')
    await user.click(screen.getByRole('button', { name: '保存草稿' }))

    await waitFor(() => {
      expect(capturedUpdates.length).toBeGreaterThan(0)
    })
    expect(capturedUpdates[0]?.version).toBe(2)

    // 3. 动态预览中 denied 与 suppressed 内容块零数据隔离展示
    await user.click(screen.getByRole('button', { name: '实时刷新' }))
    expect(await screen.findByTestId('block-denied-secret_block')).toBeInTheDocument()
    expect(screen.getByTestId('block-suppressed-small_block')).toBeInTheDocument()
  })

  it('报告指标块显式指标列失效时禁止替换为其他数值列或行数并展示明确提示', async () => {
    setupSession()
    const user = userEvent.setup()
    server.use(
      http.post(`*/api/v1/tenant/analysis/reports/${dynamicReportId}/render`, () =>
        HttpResponse.json({
          ...dynamicRenderResp,
          blocks: [
            {
              block_id: 'broken_metric_block',
              block_type: ReportBlockBlockType.canvas_metric,
              title: '季度净利润',
              status: RenderedReportBlockStatus.ok,
              canvas_id: canvasId,
              canvas_version: 4,
              node_id: 'agg_q4',
              port: 'output',
              columns: { region: 'String', backup_sales: 'Float64' },
              rows: [{ region: '华东', backup_sales: 7777 }],
              row_count: 4,
              suppressed: false,
              metric_definition: {
                metric_column: 'missing_profit',
                metric_summary: { backup_sales: { sum: 7777, mean: 7777, count: 1 } },
              },
            },
          ],
        }),
      ),
    )

    renderPage()
    await screen.findByRole('heading', { name: 'Q4 动态经营跟踪报告' })
    await user.click(screen.getByRole('button', { name: '实时刷新' }))

    const notice = await screen.findByTestId('metric-column-invalid-notice')
    expect(notice).toBeVisible()
    expect(notice).toHaveTextContent('missing_profit')
    expect(screen.queryByText('7,777')).toBeNull()
  })
})
