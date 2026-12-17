import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import {
  AnalysisReportMode,
  ParameterKind,
  RenderedReportBlockStatus,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  SessionType,
  type CanvasItem,
  type DynamicReportRenderRequest,
  type ReportItem,
  type ReportPublishRequest,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { ReportsPage } from '@/features/analysis-deliverables/reports/ReportsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const tenantId = '00000000-0000-4000-8000-000000000101'
const accountId = '00000000-0000-4000-8000-000000000201'
const employeeId = '00000000-0000-4000-8000-000000000301'
const canvasDimId = '00000000-0000-4000-8000-000000000401'
const canvasNumId = '00000000-0000-4000-8000-000000000402'
const reportParamId = '00000000-0000-4000-8000-000000000501'
const reportConflictId = '00000000-0000-4000-8000-000000000502'

const dimRecipeCanvas: CanvasItem = {
  id: canvasDimId,
  name: '按区域筛选配方',
  project_id: null,
  version: 2,
  updated_at: '2026-12-17T02:00:00Z',
  is_recipe: true,
  parameters: [
    { name: 'region_key', kind: ParameterKind.dimension },
    { name: 'cutoff', kind: ParameterKind.dimension },
  ],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: {
    schema_version: 2,
    nodes: [
      {
        id: 'flt_region',
        type: 'filter',
        label: '区域筛选',
        config_version: 1,
        config: { column: 'region', op: 'eq', parameter: 'region_key' },
      },
    ],
    edges: [],
  },
}

const numRecipeCanvas: CanvasItem = {
  id: canvasNumId,
  name: '按金额门槛配方',
  project_id: null,
  version: 1,
  updated_at: '2026-12-17T02:00:00Z',
  is_recipe: true,
  parameters: [{ name: 'cutoff', kind: ParameterKind.number }],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: {
    schema_version: 2,
    nodes: [
      {
        id: 'flt_price',
        type: 'filter',
        label: '金额筛选',
        config_version: 1,
        config: { column: 'price', op: 'ge', parameter: 'cutoff' },
      },
    ],
    edges: [],
  },
}

const paramReport: ReportItem = {
  id: reportParamId,
  project_id: null,
  title: '参数化区域分析报告',
  description: null,
  mode: AnalysisReportMode.dynamic,
  latest_published_version: 0,
  version: 1,
  owner_employee_id: employeeId,
  can_edit: true,
  canvas_ids: [canvasDimId],
  blocks: [
    {
      block_id: 'tbl_1',
      block_type: ReportBlockBlockType.canvas_table,
      title: '区域明细表',
      canvas_id: canvasDimId,
      node_id: 'flt_region',
      port: 'output',
      parameters: {},
    },
    {
      block_id: 'ai_1',
      block_type: ReportBlockBlockType.ai_conclusion,
      title: '区域关键事实',
      content: '华东大区订单量共 320 单',
      conclusion_category: ReportBlockConclusionCategory.fact,
      canvas_id: canvasDimId,
      node_id: 'flt_region',
      port: 'output',
      parameters: {},
    },
  ],
  created_at: '2026-12-17T01:00:00Z',
  updated_at: '2026-12-17T01:00:00Z',
}

const conflictReport: ReportItem = {
  id: reportConflictId,
  project_id: null,
  title: '多画布同名异型参数报告',
  description: null,
  mode: AnalysisReportMode.static,
  latest_published_version: 0,
  version: 1,
  owner_employee_id: employeeId,
  can_edit: true,
  canvas_ids: [canvasDimId, canvasNumId],
  blocks: [
    {
      block_id: 'blk_dim',
      block_type: ReportBlockBlockType.canvas_table,
      title: '维度筛选块',
      canvas_id: canvasDimId,
      node_id: 'flt_region',
      port: 'output',
      parameters: { cutoff: '华东', region_key: '华东' },
    },
    {
      block_id: 'blk_num',
      block_type: ReportBlockBlockType.canvas_table,
      title: '数值门槛块',
      canvas_id: canvasNumId,
      node_id: 'flt_price',
      port: 'output',
      parameters: { cutoff: 200 },
    },
  ],
  created_at: '2026-12-17T01:00:00Z',
  updated_at: '2026-12-17T01:00:00Z',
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
    tenantId,
  })
  state.setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: { tenant_id: tenantId, code: 'alpha', name: '阿尔法集团' },
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:canvas:execute', 'analysis:dataset:read'],
  })
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
}

function renderReportsPage() {
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <ReportsPage />
    </QueryClientProvider>,
  )
}

describe('第 2 批 ReportsPage（BL-004 / BL-009B）', () => {
  it('透传参数化配方画布 parameter_values 到动态渲染与静态封版，并隔离展示 unverified 与手填绑定运行依据', async () => {
    setupSession()
    const user = userEvent.setup()
    const capturedRenderPayloads: DynamicReportRenderRequest[] = []
    const capturedPublishPayloads: ReportPublishRequest[] = []

    const staticParamReport: ReportItem = {
      ...paramReport,
      id: '00000000-0000-4000-8000-000000000599',
      title: '静态参数化报告',
      mode: AnalysisReportMode.static,
    }

    server.use(
      http.get('*/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: true })),
      http.get('*/api/v1/tenant/analysis/canvases', () =>
        HttpResponse.json({ items: [dimRecipeCanvas, numRecipeCanvas], can_create: true }),
      ),
      http.get('*/api/v1/tenant/analysis/reports', () =>
        HttpResponse.json({ items: [paramReport, staticParamReport], can_create: true }),
      ),
      http.get('*/api/v1/tenant/analysis/reports/*/snapshots', () =>
        HttpResponse.json({ report_id: staticParamReport.id, items: [] }),
      ),
      http.post(`*/api/v1/tenant/analysis/reports/${reportParamId}/render`, async ({ request }) => {
        capturedRenderPayloads.push((await request.json()) as DynamicReportRenderRequest)
        return HttpResponse.json({
          report_id: reportParamId,
          report_version: 1,
          title: paramReport.title,
          mode: AnalysisReportMode.dynamic,
          rendered_at: '2026-12-17T03:00:00Z',
          blocks: [
            {
              block_id: 'ai_1',
              block_type: ReportBlockBlockType.ai_conclusion,
              title: '区域关键事实',
              status: RenderedReportBlockStatus.ok,
              content: '华东大区订单量共 320 单',
              conclusion_category: ReportBlockConclusionCategory.fact,
              canvas_id: canvasDimId,
              canvas_version: 2,
              node_id: 'flt_region',
              port: 'output',
              result_sha256: 'a'.repeat(64),
              message: '以下结论正文为人工编辑文本，所附画布节点计算结果为同次运行参考依据，请独立核对。',
              metric_definition: {
                conclusion_evidence: {
                  authoring_mode: 'manual_with_bound_node',
                  verified_by_engine: false,
                  run_id: '11111111-1111-4111-8111-111111111111',
                  canvas_id: canvasDimId,
                  canvas_version: 2,
                  node_id: 'flt_region',
                  port: 'output',
                  parameter_values: { region_key: '华东', cutoff: '华东' },
                  result_sha256: 'a'.repeat(64),
                },
              },
            },
            {
              block_id: 'ai_unverified',
              block_type: ReportBlockBlockType.ai_conclusion,
              title: '定性假设',
              status: RenderedReportBlockStatus.unverified,
              content: '华东渠道动销走强可能与季节性促销有关',
              conclusion_category: ReportBlockConclusionCategory.hypothesis,
              message: '人工手填未绑定计算依据：该结论为人工定性判断，未关联任何画布节点计算结果',
            },
          ],
        })
      }),
      http.post(`*/api/v1/tenant/analysis/reports/${staticParamReport.id}/publish`, async ({ request }) => {
        const body = (await request.json()) as ReportPublishRequest
        capturedPublishPayloads.push(body)
        return HttpResponse.json({
          id: '00000000-0000-4000-8000-000000000801',
          report_id: staticParamReport.id,
          publish_version: 1,
          publish_note: body.publish_note ?? null,
          title: staticParamReport.title,
          snapshot_sha256: 'f'.repeat(64),
          published_by_account_id: accountId,
          published_by_employee_id: employeeId,
          published_at: '2026-12-17T03:10:00Z',
          frozen_blocks: [],
          evidence: { parameter_values: body.parameter_values ?? {} },
        })
      }),
    )

    renderReportsPage()
    await screen.findByRole('heading', { name: '参数化区域分析报告' })

    // 1. 应渲染报告运行参数表单，填值后真实透传给 render API
    const paramBar = await screen.findByTestId('report-runtime-parameters')
    await user.type(within(paramBar).getByLabelText(/region_key/), '华东')
    await user.type(within(paramBar).getByLabelText(/cutoff/), '华东')
    await user.click(screen.getByRole('button', { name: '实时刷新' }))

    await waitFor(() => {
      expect(capturedRenderPayloads.length).toBe(1)
    })
    expect(capturedRenderPayloads[0]?.parameter_values).toEqual({ region_key: '华东', cutoff: '华东' })

    // 2. 验证 unverified 隔离警示与已绑定手填依据运行号/端口/参数展示
    const unverifiedBanner = await screen.findByTestId('block-unverified-ai_unverified')
    expect(unverifiedBanner).toHaveTextContent('人工手填未绑定计算依据')
    expect(screen.getByText(/11111111/)).toBeInTheDocument()
    expect(screen.getByText(/flt_region:output/)).toBeInTheDocument()

    // 3. 切换至静态报告并封版，同样透传 parameter_values
    await user.click(screen.getByText('静态参数化报告'))
    const staticParamBar = await screen.findByTestId('report-runtime-parameters')
    await user.type(within(staticParamBar).getByLabelText(/region_key/), '华南')
    await user.type(within(staticParamBar).getByLabelText(/cutoff/), '华南')
    await user.click(screen.getByRole('button', { name: '封版发布' }))
    const publishDialog = await screen.findByRole('dialog')
    await user.click(within(publishDialog).getByRole('button', { name: '确认封版发布' }))

    await waitFor(() => {
      expect(capturedPublishPayloads.length).toBe(1)
    })
    expect(capturedPublishPayloads[0]?.parameter_values).toEqual({ region_key: '华南', cutoff: '华南' })
  })

  it('检测多画布同名参数不同类型冲突并提示按块级参数独立配置，阻止保存未绑定事实/数值 AI 结论', async () => {
    setupSession()
    const user = userEvent.setup()
    let putCalled = false

    server.use(
      http.get('*/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: true })),
      http.get('*/api/v1/tenant/analysis/canvases', () =>
        HttpResponse.json({ items: [dimRecipeCanvas, numRecipeCanvas], can_create: true }),
      ),
      http.get('*/api/v1/tenant/analysis/reports', () =>
        HttpResponse.json({ items: [conflictReport], can_create: true }),
      ),
      http.get('*/api/v1/tenant/analysis/reports/*/snapshots', () =>
        HttpResponse.json({ report_id: conflictReport.id, items: [] }),
      ),
      http.put(`*/api/v1/tenant/analysis/reports/${reportConflictId}`, () => {
        putCalled = true
        return HttpResponse.json({ id: reportConflictId, version: 2 })
      }),
    )

    renderReportsPage()
    await screen.findByRole('heading', { name: '多画布同名异型参数报告' })

    // 应展示同名参数 cutoff 的类型冲突警示
    const conflictAlert = await screen.findByTestId('report-parameter-conflict-alert')
    expect(conflictAlert).toHaveTextContent('cutoff')

    // 添加一个 AI 结论块并清空绑定画布（保留默认 fact），保存应被前端拦截不发 PUT
    await user.click(screen.getByRole('button', { name: 'AI 结论' }))
    const newBlock = await screen.findByTestId('editor-block-block_3')
    await user.type(within(newBlock).getByLabelText(/结论正文/), '华东销售额达到 500 万元')
    const clearBindingBtn = within(newBlock).getByRole('button', { name: '清除画布绑定' })
    await user.click(clearBindingBtn)
    await user.click(screen.getByRole('button', { name: '保存草稿' }))

    expect(await screen.findByText(/必须绑定有效画布与节点运行依据/)).toBeInTheDocument()
    expect(putCalled).toBe(false)
  })
})
