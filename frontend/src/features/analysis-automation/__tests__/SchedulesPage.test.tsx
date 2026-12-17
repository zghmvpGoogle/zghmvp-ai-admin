import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import {
  AnalysisProjectRole,
  AnalysisProjectStatus,
  AnalysisReportMode,
  AnalysisScheduleRunStatus,
  AnalysisScheduleStatus,
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  DatasetItemKind,
  ErrorCode,
  RenderedReportBlockStatus,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  ScheduleRunItemTriggerSource,
  SessionType,
  type AnalysisProjectItem,
  type CanvasItem,
  type DatasetItem,
  type ReportItem,
  type ScheduleItem,
  type ScheduleRunDraftResponse,
  type ScheduleRunItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { SchedulesPage } from '@/features/analysis-automation/SchedulesPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ACCOUNT_ID = '00000000-0000-4000-8000-000000000701'
const EMPLOYEE_ID = '00000000-0000-4000-8000-000000000801'
const PROJECT_ID = '00000000-0000-4000-8000-000000000201'
const CANVAS_ID = '00000000-0000-4000-8000-000000000301'
const DERIVED_DATASET_ID = '00000000-0000-4000-8000-000000000401'
const BASE_DATASET_ID = '00000000-0000-4000-8000-000000000402'
const REPORT_ID = '00000000-0000-4000-8000-000000000501'
const SCHEDULE_REPORT_ID = '00000000-0000-4000-8000-000000000601'
const SCHEDULE_CANVAS_ID = '00000000-0000-4000-8000-000000000602'
const RUN_PENDING_ID = '00000000-0000-4000-8000-000000000901'
const RUN_REVOKED_ID = '00000000-0000-4000-8000-000000000902'
const RUN_PUBLISHED_ID = '00000000-0000-4000-8000-000000000903'

const sampleProject: AnalysisProjectItem = {
  id: PROJECT_ID,
  name: '华东销售经营项目',
  description: '华东大区季度营收与回款分析',
  status: AnalysisProjectStatus.active,
  version: 1,
  my_role: AnalysisProjectRole.owner,
  can_edit: true,
  can_manage_members: true,
  members: [],
  created_at: '2026-12-01T01:00:00Z',
  updated_at: '2026-12-10T01:00:00Z',
}

const sampleCanvas: CanvasItem = {
  id: CANVAS_ID,
  name: '季度营收复盘画布',
  project_id: PROJECT_ID,
  version: 3,
  updated_at: '2026-12-12T06:00:00Z',
  is_recipe: false,
  parameters: [],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: { schema_version: 2, edges: [], nodes: [] },
}

const sampleDerivedDataset: DatasetItem = {
  id: DERIVED_DATASET_ID,
  version: 2,
  name: '月度业绩汇总派生集',
  kind: DatasetItemKind.derived,
  project_id: PROJECT_ID,
  columns: { region: 'dimension', revenue: 'measure' },
  group_by: ['region'],
  filterable: ['region'],
  person_related: false,
  can_edit: true,
}

const sampleBaseDataset: DatasetItem = {
  id: BASE_DATASET_ID,
  version: 1,
  name: '原始订单外部数据集',
  kind: DatasetItemKind.external,
  project_id: null,
  columns: { order_id: 'dimension' },
  group_by: [],
  filterable: [],
  person_related: false,
  can_edit: true,
}

const sampleReport: ReportItem = {
  id: REPORT_ID,
  project_id: PROJECT_ID,
  title: '周一例会经营复盘报告',
  description: '管理层例会定期汇总',
  mode: AnalysisReportMode.static,
  latest_published_version: 2,
  version: 4,
  owner_employee_id: EMPLOYEE_ID,
  can_edit: true,
  canvas_ids: [CANVAS_ID],
  blocks: [],
  created_at: '2026-12-01T08:00:00Z',
  updated_at: '2026-12-14T08:00:00Z',
}

function makeReportSchedule(overrides?: Partial<ScheduleItem>): ScheduleItem {
  return {
    id: SCHEDULE_REPORT_ID,
    project_id: PROJECT_ID,
    name: '每周一经营定期报告',
    description: '每周一 08:00 自动生成待人工复核报告草稿',
    target_kind: AnalysisScheduleTargetKind.auto_report,
    canvas_id: null,
    derived_dataset_id: null,
    report_id: REPORT_ID,
    trigger_kind: AnalysisScheduleTriggerKind.cron,
    cron_expr: '0 8 * * 1',
    timezone: 'Asia/Shanghai',
    status: AnalysisScheduleStatus.active,
    parameters: {},
    delivery_config: { publish_note: '周一管理层例会定期复盘' },
    owner_account_id: ACCOUNT_ID,
    owner_employee_id: EMPLOYEE_ID,
    next_run_at: '2026-12-21T00:00:00Z',
    last_run_at: '2026-12-15T01:00:00Z',
    last_run_status: AnalysisScheduleRunStatus.pending_review,
    version: 2,
    can_edit: true,
    created_at: '2026-12-01T08:00:00Z',
    updated_at: '2026-12-15T01:00:00Z',
    ...overrides,
  }
}

function makeCanvasSchedule(overrides?: Partial<ScheduleItem>): ScheduleItem {
  return {
    id: SCHEDULE_CANVAS_ID,
    project_id: null,
    name: '营收画布数据更新自动跑批',
    description: '上游批次更新时自动触发',
    target_kind: AnalysisScheduleTargetKind.canvas_run,
    canvas_id: CANVAS_ID,
    derived_dataset_id: null,
    report_id: null,
    trigger_kind: AnalysisScheduleTriggerKind.on_source_update,
    cron_expr: null,
    timezone: 'Asia/Shanghai',
    status: AnalysisScheduleStatus.paused,
    parameters: {},
    delivery_config: {},
    owner_account_id: ACCOUNT_ID,
    owner_employee_id: EMPLOYEE_ID,
    next_run_at: null,
    last_run_at: '2026-12-14T10:00:00Z',
    last_run_status: AnalysisScheduleRunStatus.succeeded,
    version: 1,
    can_edit: true,
    created_at: '2026-12-02T08:00:00Z',
    updated_at: '2026-12-14T10:00:00Z',
    ...overrides,
  }
}

const samplePendingRun: ScheduleRunItem = {
  id: RUN_PENDING_ID,
  schedule_id: SCHEDULE_REPORT_ID,
  idempotency_key: 'cron:2026-12-15T00:00Z',
  trigger_source: ScheduleRunItemTriggerSource.cron,
  status: AnalysisScheduleRunStatus.pending_review,
  attempt_count: 1,
  outbox_id: null,
  result_summary: { target_kind: 'auto_report', block_count: 2, pending_review: true },
  draft_report_snapshot: { title: '周一例会经营复盘报告', report_version: 4, frozen_blocks_count: 2 },
  reviewed_by_employee_id: null,
  reviewed_at: null,
  published_snapshot_version: null,
  delivered_at: null,
  error_code: null,
  error_message: null,
  started_at: '2026-12-15T01:00:00Z',
  finished_at: '2026-12-15T01:00:05Z',
  created_at: '2026-12-15T01:00:00Z',
  deduplicated: false,
}

const sampleRevokedRun: ScheduleRunItem = {
  id: RUN_REVOKED_ID,
  schedule_id: SCHEDULE_REPORT_ID,
  idempotency_key: 'manual:revoked-check',
  trigger_source: ScheduleRunItemTriggerSource.manual,
  status: AnalysisScheduleRunStatus.blocked_revoked,
  attempt_count: 1,
  outbox_id: null,
  result_summary: {},
  draft_report_snapshot: null,
  reviewed_by_employee_id: null,
  reviewed_at: null,
  published_snapshot_version: null,
  delivered_at: null,
  error_code: 'dataset_read_revoked',
  error_message: '负责人对底层数据源的只读授权已撤销，已自动阻断运行',
  started_at: '2026-12-14T08:00:00Z',
  finished_at: '2026-12-14T08:00:01Z',
  created_at: '2026-12-14T08:00:00Z',
  deduplicated: false,
}

const samplePublishedRun: ScheduleRunItem = {
  id: RUN_PUBLISHED_ID,
  schedule_id: SCHEDULE_REPORT_ID,
  idempotency_key: 'source_update:batch-20261208',
  trigger_source: ScheduleRunItemTriggerSource.source_update,
  status: AnalysisScheduleRunStatus.published,
  attempt_count: 2,
  outbox_id: null,
  result_summary: { published_snapshot_version: 2 },
  draft_report_snapshot: null,
  reviewed_by_employee_id: EMPLOYEE_ID,
  reviewed_at: '2026-12-08T02:00:00Z',
  published_snapshot_version: 2,
  delivered_at: '2026-12-08T02:00:00Z',
  error_code: null,
  error_message: null,
  started_at: '2026-12-08T01:00:00Z',
  finished_at: '2026-12-08T02:00:00Z',
  created_at: '2026-12-08T01:00:00Z',
  deduplicated: true,
}

const sampleDraftResponse: ScheduleRunDraftResponse = {
  schedule_id: SCHEDULE_REPORT_ID,
  run_id: RUN_PENDING_ID,
  status: AnalysisScheduleRunStatus.pending_review,
  draft_report_snapshot: {
    schema_version: 1,
    report_id: REPORT_ID,
    report_version: 4,
    title: '周一例会经营复盘报告',
    publish_note: '周一管理层例会定期复盘',
    generated_at: '2026-12-15T01:00:04Z',
    draft_sha256: 'abc1234567890fedcba0987654321abcdef',
    source_versions: [
      {
        dataset_id: DERIVED_DATASET_ID,
        dataset_name: '月度业绩汇总派生集',
        kind: 'derived',
        dataset_version: 2,
        input_version: 5,
      },
    ],
    frozen_blocks: [
      {
        block_id: 'blk_ai',
        block_type: ReportBlockBlockType.ai_conclusion,
        title: '核心经营洞察',
        status: RenderedReportBlockStatus.ok,
        content: '华东大区第四季度同比保持稳健增长。',
        conclusion_category: ReportBlockConclusionCategory.statistical_finding,
        evidence_note: '基于月度业绩汇总派生集 v2 计算',
      },
      {
        block_id: 'blk_tbl',
        block_type: ReportBlockBlockType.canvas_table,
        title: '区域营收明细汇总',
        status: RenderedReportBlockStatus.ok,
        canvas_id: CANVAS_ID,
        canvas_version: 3,
        columns: { region: 'dimension', revenue: 'measure' },
        rows: [
          { region: '华东', revenue: 1280000 },
          { region: '华南', revenue: 960000 },
        ],
        row_count: 2,
      },
    ],
  },
}

const server = setupServer(...handlers)

const TEST_SESSION = {
  session_type: SessionType.tenant,
  session_version: 1,
  password_change_required: false,
  can_enter_platform: false,
  account: {
    account_id: ACCOUNT_ID,
    username: 'analyst_zhang',
    display_name: '张敏',
    email: 'zhang@alpha.example.com',
  },
  tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
  employee: {
    employee_id: EMPLOYEE_ID,
    employee_no: 'EMP009',
    display_name: '张敏',
    primary_department: { department_id: '00000000-0000-4000-8000-000000000299', name: '数据分析部' },
  },
  menus: [
    { key: 'tenant.analysis.canvas', title: '分析画布', path: '/analysis/canvas' },
    { key: 'tenant.analysis.schedules', title: '自动化调度', path: '/analysis/schedules' },
  ],
  permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:canvas:execute', 'analysis:dataset:read'],
}

function setupTenantSession() {
  setDefaultApiRuntime(sessionManager.apiRuntime)
  sessionManager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: TENANT_ID,
  })
  sessionManager.store.getState().setSession(TEST_SESSION)
  sessionManager.store.getState().setInitialized(true)
}

function renderSchedulesPage() {
  setupTenantSession()
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <SchedulesPage sessionManager={sessionManager} />
    </QueryClientProvider>,
  )
}

function setupCommonAssetHandlers() {
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(TEST_SESSION)),
    http.get('*/api/v1/tenant/analysis/projects', () =>
      HttpResponse.json({ items: [sampleProject], can_create: true }),
    ),
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [sampleCanvas] })),
    http.get('*/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [sampleDerivedDataset, sampleBaseDataset], can_manage: true }),
    ),
    http.get('*/api/v1/tenant/analysis/reports', () => HttpResponse.json({ items: [sampleReport], can_create: true })),
  )
}

describe('SchedulesPage 自动化调度中心与自动定期报告人工复核门禁', () => {
  beforeAll(() => {
    server.listen()
  })

  afterEach(() => {
    server.resetHandlers()
    sessionManager.store.getState().reset()
    window.localStorage.clear()
  })

  afterAll(() => {
    server.close()
  })

  it('支持多条件筛选、新建调度（含临时 Excel 提示与 Cron 预设）、暂停/恢复与删除', async () => {
    const user = userEvent.setup()
    let schedules: ScheduleItem[] = [makeReportSchedule(), makeCanvasSchedule()]
    const recordedQueries: string[] = []
    let createdPayload: Record<string, unknown> | null = null
    let pauseVersion: string | null = null
    let resumeVersion: string | null = null
    let deleteVersion: string | null = null

    setupCommonAssetHandlers()
    server.use(
      http.get('*/api/v1/tenant/analysis/schedules', ({ request }) => {
        const url = new URL(request.url)
        recordedQueries.push(url.search)
        let result = schedules
        const targetKind = url.searchParams.get('target_kind')
        const status = url.searchParams.get('status')
        const standaloneOnly = url.searchParams.get('standalone_only')
        if (targetKind) {
          result = result.filter((item) => item.target_kind === targetKind)
        }
        if (status) {
          result = result.filter((item) => item.status === status)
        }
        if (standaloneOnly === 'true') {
          result = result.filter((item) => item.project_id === null)
        }
        return HttpResponse.json({ items: result, can_create: true })
      }),
      http.post('*/api/v1/tenant/analysis/schedules', async ({ request }) => {
        createdPayload = (await request.json()) as Record<string, unknown>
        const created: ScheduleItem = {
          id: '00000000-0000-4000-8000-000000000699',
          project_id: (createdPayload.project_id as string | null) ?? null,
          name: String(createdPayload.name),
          description: (createdPayload.description as string | null) ?? null,
          target_kind: createdPayload.target_kind as AnalysisScheduleTargetKind,
          canvas_id: (createdPayload.canvas_id as string | null) ?? null,
          derived_dataset_id: (createdPayload.derived_dataset_id as string | null) ?? null,
          report_id: (createdPayload.report_id as string | null) ?? null,
          trigger_kind: createdPayload.trigger_kind as AnalysisScheduleTriggerKind,
          cron_expr: (createdPayload.cron_expr as string | null) ?? null,
          timezone: typeof createdPayload.timezone === 'string' ? createdPayload.timezone : 'Asia/Shanghai',
          status: AnalysisScheduleStatus.active,
          parameters: {},
          delivery_config: {},
          owner_account_id: ACCOUNT_ID,
          owner_employee_id: EMPLOYEE_ID,
          next_run_at: '2026-12-16T01:00:00Z',
          last_run_at: null,
          last_run_status: null,
          version: 1,
          can_edit: true,
          created_at: '2026-12-15T09:00:00Z',
          updated_at: '2026-12-15T09:00:00Z',
        }
        schedules = [created, ...schedules]
        return HttpResponse.json(created)
      }),
      http.post(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/pause`, ({ request }) => {
        pauseVersion = new URL(request.url).searchParams.get('expected_version')
        schedules = schedules.map((item) =>
          item.id === SCHEDULE_REPORT_ID
            ? { ...item, status: AnalysisScheduleStatus.paused, version: item.version + 1 }
            : item,
        )
        return HttpResponse.json(schedules.find((item) => item.id === SCHEDULE_REPORT_ID))
      }),
      http.post(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_CANVAS_ID}/resume`, ({ request }) => {
        resumeVersion = new URL(request.url).searchParams.get('expected_version')
        schedules = schedules.map((item) =>
          item.id === SCHEDULE_CANVAS_ID
            ? { ...item, status: AnalysisScheduleStatus.active, version: item.version + 1 }
            : item,
        )
        return HttpResponse.json(schedules.find((item) => item.id === SCHEDULE_CANVAS_ID))
      }),
      http.delete(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_CANVAS_ID}`, ({ request }) => {
        deleteVersion = new URL(request.url).searchParams.get('expected_version')
        schedules = schedules.filter((item) => item.id !== SCHEDULE_CANVAS_ID)
        return HttpResponse.json({ id: SCHEDULE_CANVAS_ID, deleted: true })
      }),
    )

    renderSchedulesPage()

    expect(await screen.findByText('每周一经营定期报告')).toBeInTheDocument()
    expect(screen.getByText('营收画布数据更新自动跑批')).toBeInTheDocument()

    // 1) 筛选状态 = 已暂停
    await user.click(screen.getByRole('button', { name: /筛选调度状态/ }))
    await user.click(await screen.findByRole('option', { name: '已暂停' }))
    await user.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(recordedQueries.some((q) => q.includes('status=paused'))).toBe(true)
    })
    expect(screen.queryByText('每周一经营定期报告')).not.toBeInTheDocument()
    expect(screen.getByText('营收画布数据更新自动跑批')).toBeInTheDocument()

    // 重置筛选恢复全部
    await user.click(screen.getByRole('button', { name: '重置' }))
    expect(await screen.findByText('每周一经营定期报告')).toBeInTheDocument()

    // 2) 新建派生数据集刷新调度：校验临时 Excel 禁止提示、仅列出派生集与 Cron 预设
    await user.click(screen.getByRole('button', { name: '新建调度' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/含临时 Excel 节点的资产禁止配置后台调度/)).toBeInTheDocument()

    await user.type(within(dialog).getByLabelText(/调度名称/), '工作日派生集自动刷新')
    await user.click(within(dialog).getByRole('button', { name: /调度目标类型/ }))
    await user.click(await screen.findByRole('option', { name: /派生数据集刷新/ }))

    await user.click(within(dialog).getByRole('button', { name: /目标派生数据集/ }))
    expect(await screen.findByRole('option', { name: /月度业绩汇总派生集/ })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /原始订单外部数据集/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: /月度业绩汇总派生集/ }))

    await user.click(within(dialog).getByRole('button', { name: '工作日 09:00' }))
    await user.click(within(dialog).getByRole('button', { name: '创建调度' }))

    expect(await screen.findByText('已创建自动化调度「工作日派生集自动刷新」')).toBeInTheDocument()
    expect(createdPayload).toMatchObject({
      name: '工作日派生集自动刷新',
      target_kind: AnalysisScheduleTargetKind.derived_refresh,
      derived_dataset_id: DERIVED_DATASET_ID,
      trigger_kind: AnalysisScheduleTriggerKind.cron,
      cron_expr: '0 9 * * 1-5',
      timezone: 'Asia/Shanghai',
    })

    // 3) 暂停运行中调度
    const reportRow = screen.getByText('每周一经营定期报告').closest('tr')
    expect(reportRow).not.toBeNull()
    await user.click(within(reportRow as HTMLElement).getByRole('button', { name: '暂停' }))
    expect(await screen.findByText('已暂停调度「每周一经营定期报告」')).toBeInTheDocument()
    expect(pauseVersion).toBe('2')

    // 4) 恢复已暂停调度
    const canvasRow = screen.getByText('营收画布数据更新自动跑批').closest('tr')
    expect(canvasRow).not.toBeNull()
    await user.click(within(canvasRow as HTMLElement).getByRole('button', { name: '恢复' }))
    expect(await screen.findByText('已恢复调度「营收画布数据更新自动跑批」运行')).toBeInTheDocument()
    expect(resumeVersion).toBe('1')

    // 5) 删除调度（二次确认）
    const refreshedCanvasRow = screen.getByText('营收画布数据更新自动跑批').closest('tr')
    await user.click(within(refreshedCanvasRow as HTMLElement).getByRole('button', { name: '删除' }))
    const confirmDialog = await screen.findByRole('alertdialog')
    await user.click(within(confirmDialog).getByRole('button', { name: '确认删除' }))
    expect(await screen.findByText('已删除调度「营收画布数据更新自动跑批」及其历史运行台账')).toBeInTheDocument()
    expect(deleteVersion).toBe('2')
  })

  it('运行台账展示完整幂等/撤权阻断字段、支持手动触发，且人工复核弹窗支持批准正式发布与驳回', async () => {
    const user = userEvent.setup()
    let runs: ScheduleRunItem[] = [samplePendingRun, sampleRevokedRun, samplePublishedRun]
    let lastTriggerBody: Record<string, unknown> | null = null
    let lastReviewBody: Record<string, unknown> | null = null

    setupCommonAssetHandlers()
    server.use(
      http.get('*/api/v1/tenant/analysis/schedules', () =>
        HttpResponse.json({ items: [makeReportSchedule()], can_create: true }),
      ),
      http.get(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs`, () =>
        HttpResponse.json({ schedule_id: SCHEDULE_REPORT_ID, items: runs }),
      ),
      http.post(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/trigger`, async ({ request }) => {
        lastTriggerBody = (await request.json()) as Record<string, unknown>
        return HttpResponse.json({
          ...samplePendingRun,
          idempotency_key:
            typeof lastTriggerBody.idempotency_key === 'string' ? lastTriggerBody.idempotency_key : 'manual-auto',
          deduplicated: true,
        })
      }),
      http.get(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/draft`, () =>
        HttpResponse.json(sampleDraftResponse),
      ),
      http.post(
        `*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/review`,
        async ({ request }) => {
          lastReviewBody = (await request.json()) as Record<string, unknown>
          const updated: ScheduleRunItem = {
            ...samplePendingRun,
            status: AnalysisScheduleRunStatus.published,
            published_snapshot_version: 3,
            delivered_at: '2026-12-15T09:30:00Z',
          }
          runs = runs.map((r) => (r.id === RUN_PENDING_ID ? updated : r))
          return HttpResponse.json(updated)
        },
      ),
    )

    renderSchedulesPage()

    const reportRow = (await screen.findByText('每周一经营定期报告')).closest('tr')
    expect(reportRow).not.toBeNull()
    await user.click(within(reportRow as HTMLElement).getByRole('button', { name: '台账/复核' }))

    const runsDialog = await screen.findByRole('dialog')
    expect(await within(runsDialog).findByText('运行与幂等交付台账 · 每周一经营定期报告')).toBeInTheDocument()

    // 验证台账呈现触发来源、状态徽章、去重标记、尝试次数与撤权阻断原因
    expect(within(runsDialog).getByText('待人工复核')).toBeInTheDocument()
    expect(within(runsDialog).getByText('撤权阻断')).toBeInTheDocument()
    expect(within(runsDialog).getByText('已复核发布')).toBeInTheDocument()
    expect(within(runsDialog).getByText('幂等去重')).toBeInTheDocument()
    expect(within(runsDialog).getByText(/负责人对底层数据源的只读授权已撤销/)).toBeInTheDocument()

    // 手动触发带自定义幂等键 + 仅入队
    await user.type(within(runsDialog).getByLabelText(/幂等键/), 'manual-idemp-001')
    await user.click(within(runsDialog).getByRole('checkbox', { name: '仅入队异步投递' }))
    await user.click(within(runsDialog).getByRole('button', { name: '立即触发' }))
    expect(await within(runsDialog).findByText(/命中幂等去重/)).toBeInTheDocument()
    expect(lastTriggerBody).toMatchObject({
      trigger_source: 'manual',
      enqueue_only: true,
      idempotency_key: 'manual-idemp-001',
    })

    // 点击「审核草稿」打开人工复核弹窗
    await user.click(within(runsDialog).getByRole('button', { name: '审核草稿' }))
    const dialogs = await screen.findAllByRole('dialog')
    const reviewDialog = dialogs[dialogs.length - 1] as HTMLElement

    expect(await within(reviewDialog).findByText('自动定期报告人工复核门禁')).toBeInTheDocument()
    expect(await within(reviewDialog).findByText('核心经营洞察')).toBeInTheDocument()
    expect(within(reviewDialog).getByText('区域营收明细汇总')).toBeInTheDocument()
    expect(within(reviewDialog).getByText(/月度业绩汇总派生集 · v2/)).toBeInTheDocument()

    await user.type(within(reviewDialog).getByLabelText(/人工复核意见/), '口径核对无误，批准发布至管理层')
    await user.click(within(reviewDialog).getByRole('button', { name: '批准并正式发布' }))

    expect(await screen.findByText(/已批准并正式发布「每周一经营定期报告」自动定期报告（快照 v3）/)).toBeInTheDocument()
    expect(lastReviewBody).toEqual({
      action: 'approve',
      review_note: '口径核对无误，批准发布至管理层',
    })
  })

  it('人工复核门禁正确处理 403 实时权限不足与 409 报告版本变更冲突', async () => {
    const user = userEvent.setup()

    setupCommonAssetHandlers()
    server.use(
      http.get('*/api/v1/tenant/analysis/schedules', () =>
        HttpResponse.json({ items: [makeReportSchedule()], can_create: true }),
      ),
      http.get(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs`, () =>
        HttpResponse.json({ schedule_id: SCHEDULE_REPORT_ID, items: [samplePendingRun] }),
      ),
      http.get(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/draft`, () =>
        HttpResponse.json(
          { code: ErrorCode.PERMISSION_DENIED, message: '行级范围收窄', detail: null },
          { status: 403 },
        ),
      ),
    )

    renderSchedulesPage()

    const reportRow = (await screen.findByText('每周一经营定期报告')).closest('tr')
    await user.click(within(reportRow as HTMLElement).getByRole('button', { name: '台账/复核' }))
    const runsDialog = await screen.findByRole('dialog')
    await user.click(await within(runsDialog).findByRole('button', { name: '审核草稿' }))

    const dialogs = await screen.findAllByRole('dialog')
    const reviewDialog = dialogs[dialogs.length - 1] as HTMLElement
    expect(await within(reviewDialog).findByText('实时权限校验未通过（403）')).toBeInTheDocument()
    expect(within(reviewDialog).getByRole('button', { name: '批准并正式发布' })).toBeDisabled()
    expect(within(reviewDialog).getByRole('button', { name: '驳回' })).toBeDisabled()

    // 切换为草稿加载成功，但审批提交时遇到 409 版本变更
    server.use(
      http.get(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/draft`, () =>
        HttpResponse.json(sampleDraftResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/review`, () =>
        HttpResponse.json(
          { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: '报告版本变更', detail: null },
          { status: 409 },
        ),
      ),
    )

    await user.click(within(reviewDialog).getByRole('button', { name: '重新核验草稿' }))
    expect(await within(reviewDialog).findByText('核心经营洞察')).toBeInTheDocument()

    await user.click(within(reviewDialog).getByRole('button', { name: '批准并正式发布' }))
    expect(await within(reviewDialog).findByText(/版本变更冲突（409）/)).toBeInTheDocument()

    // 验证「驳回」路径也能正常提交 reject 动作与复核意见
    let rejectBody: Record<string, unknown> | null = null
    server.use(
      http.post(
        `*/api/v1/tenant/analysis/schedules/${SCHEDULE_REPORT_ID}/runs/${RUN_PENDING_ID}/review`,
        async ({ request }) => {
          rejectBody = (await request.json()) as Record<string, unknown>
          return HttpResponse.json({
            ...samplePendingRun,
            status: AnalysisScheduleRunStatus.failed,
            error_code: 'review_rejected',
            error_message: '指标口径待修正',
          })
        },
      ),
    )

    await user.type(within(reviewDialog).getByLabelText(/人工复核意见/), '指标口径待修正')
    await user.click(within(reviewDialog).getByRole('button', { name: '驳回' }))
    expect(await screen.findByText(/已驳回「每周一经营定期报告」本次待复核报告草稿/)).toBeInTheDocument()
    expect(rejectBody).toEqual({
      action: 'reject',
      review_note: '指标口径待修正',
    })
  })
})
