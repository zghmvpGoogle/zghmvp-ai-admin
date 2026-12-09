import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import {
  AssessmentRunBatchStatus,
  AssessmentSchemeStatus,
  ErrorCode,
  SessionType,
  TaskStatus,
  ValidationDimension,
  type AssessmentRunBatchDetail,
  type AssessmentRunBatchItem,
  type AssessmentRunSchemeOption,
  type CurrentSessionResponse,
  type LaunchAssessmentRunRequest,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, type SessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000202'
const EMP_OWNER_ID = '00000000-0000-4000-8000-000000000301'
const DS_SALES_ID = '00000000-0000-4000-8000-000000000901'
const SCHEME_ID = '00000000-0000-4000-8000-000000000951'
const SCHEME_NO_FORMULA_ID = '00000000-0000-4000-8000-000000000952'
const FORMULA_VER_ID = '00000000-0000-4000-8000-000000000961'
const BATCH_RUNNING_ID = '00000000-0000-4000-8000-000000000971'
const BATCH_FAILED_ID = '00000000-0000-4000-8000-000000000972'
const BATCH_NEW_ID = '00000000-0000-4000-8000-000000000973'

const activeManagers: SessionManager[] = []

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

interface ControllableSseStream {
  fetchImpl: typeof fetch
  pushEvent: (event: string, data: unknown) => void
  connectionCount: () => number
  close: () => void
}

function createControllableSseStream(): ControllableSseStream {
  const encoder = new TextEncoder()
  const controllers: ReadableStreamDefaultController<Uint8Array>[] = []

  const fetchImpl: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    if (!url.includes('/api/v1/events/stream')) {
      return fetch(input, init)
    }

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controllers.push(controller)
        init?.signal?.addEventListener('abort', () => {
          try {
            controller.close()
          } catch {
            // already closed
          }
        })
      },
    })

    return new Response(stream, {
      status: 200,
      headers: { 'content-type': 'text/event-stream; charset=utf-8' },
    })
  }

  return {
    fetchImpl,
    connectionCount() {
      return controllers.length
    },
    pushEvent(event: string, data: unknown) {
      const payload = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
      const chunk = encoder.encode(payload)
      for (const controller of controllers) {
        try {
          controller.enqueue(chunk)
        } catch {
          // already closed
        }
      }
    },
    close() {
      for (const controller of controllers) {
        try {
          controller.close()
        } catch {
          // already closed
        }
      }
    },
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  const menus = []
  if (permissions.includes('assessment:scheme:read')) {
    menus.push({ key: 'tenant.assessment.schemes', title: '考核方案', path: '/assessment/schemes' })
  }
  if (permissions.includes('assessment:run:execute')) {
    menus.push({ key: 'tenant.assessment.runs', title: '计算批次', path: '/assessment/runs' })
  }
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'admin_alpha',
      display_name: '张明',
      email: 'admin@alpha.example.com',
    },
    tenant: {
      tenant_id: TENANT_ID,
      code: 'alpha',
      name: '阿尔法集团',
    },
    employee: {
      employee_id: EMP_OWNER_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: {
        department_id: DEPT_SALES_ID,
        name: '销售中心',
      },
    },
    menus,
    permissions,
  }
}

function makeSchemeOptions(): AssessmentRunSchemeOption[] {
  return [
    {
      id: SCHEME_ID,
      code: 'sales_monthly',
      name: '销售部月度绩效考核方案',
      status: AssessmentSchemeStatus.active,
      fetch_configured: true,
      latest_published_effective_month: '2026-10',
      latest_published_version_no: 2,
    },
    {
      id: SCHEME_NO_FORMULA_ID,
      code: 'ops_monthly',
      name: '运营部月度考核方案',
      status: AssessmentSchemeStatus.active,
      fetch_configured: false,
      latest_published_effective_month: null,
      latest_published_version_no: null,
    },
  ]
}

function makeBatchItem(overrides: Partial<AssessmentRunBatchItem> = {}): AssessmentRunBatchItem {
  return {
    id: BATCH_RUNNING_ID,
    scheme_id: SCHEME_ID,
    scheme_code: 'sales_monthly',
    scheme_name: '销售部月度绩效考核方案',
    assessment_month: '2026-10',
    formula_version_id: FORMULA_VER_ID,
    formula_effective_month: '2026-10',
    formula_version_no: 2,
    status: AssessmentRunBatchStatus.fetching,
    is_current: false,
    input_row_count: null,
    input_snapshot_sha256: null,
    issue_count: 0,
    error_message: null,
    stage_timings_ms: { fetching: 120 },
    initiated_by_employee_id: EMP_OWNER_ID,
    initiator_name: '张明',
    task_business_op_id: '00000000-0000-4000-8000-00000000aa01',
    progress_current: 1,
    progress_total: 4,
    stage_label: '正在从只读数据源取数并固化输入快照',
    started_at: '2026-12-10T08:00:01Z',
    completed_at: null,
    created_at: '2026-12-10T08:00:00Z',
    updated_at: '2026-12-10T08:00:02Z',
    ...overrides,
  }
}

function makeFailedBatchDetail(): AssessmentRunBatchDetail {
  return {
    ...makeBatchItem({
      id: BATCH_FAILED_ID,
      assessment_month: '2026-09',
      status: AssessmentRunBatchStatus.failed,
      input_row_count: 42,
      input_snapshot_sha256: 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2',
      issue_count: 2,
      error_message: '输入数据校验未通过，共发现 2 项问题，已中止计算',
      stage_timings_ms: { fetching: 245, validating: 132, total: 377 },
      progress_current: 2,
      progress_total: 4,
      stage_label: '输入数据校验未通过',
      completed_at: '2026-12-10T07:30:05Z',
    }),
    fetch_config_snapshot: {
      data_source_id: DS_SALES_ID,
      data_source_code: 'sales_dw',
      data_source_name: '销售业务数仓',
      fetch_sql:
        'SELECT employee_no, sales_actual, sales_target FROM monthly_sales WHERE effective_month = $effective_month',
      fetch_sql_sha256: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
    },
    input_snapshot_storage_key: `tenants/${TENANT_ID}/assessments/inputs/sales_monthly/2026-09/${BATCH_FAILED_ID}.parquet`,
    validation_issues: [
      {
        dimension: ValidationDimension.employee_match,
        code: 'UNMATCHED_EMPLOYEE_NO',
        column: 'employee_no',
        message: '发现 2 个取数员工工号未匹配本单位活跃成员档案：E999、E888',
        affected_count: 2,
        sample_keys: ['E999', 'E888'],
      },
      {
        dimension: ValidationDimension.value_bounds,
        code: 'NEGATIVE_VALUE',
        column: 'sales_actual',
        message: '字段 sales_actual 存在 1 条负值记录',
        affected_count: 1,
        sample_keys: ['EMP002'],
      },
    ],
  }
}

function renderRunsRoute(permissions: string[], initialEntry = '/assessment/runs') {
  const sseStream = createControllableSseStream()
  const queryClient = createAppQueryClient()
  const sessionManager = createSessionManager({
    queryClient,
    store: sessionStore,
    broadcastChannel: createNoopChannel(),
    lockProvider: createInMemoryLockProvider(),
    sseFetchImpl: sseStream.fetchImpl,
  })
  activeManagers.push(sessionManager)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const session = makeTenantSession(permissions)
  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/announcements/pending', () => HttpResponse.json({ items: [], total: 0 })),
    http.get('*/api/v1/notifications/unread-count', () => HttpResponse.json({ unread_count: 0 })),
    http.get('*/api/v1/tasks/my', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
  )

  sessionManager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  sessionManager.store.getState().setSession(session)
  sessionManager.store.getState().setInitialized(true)
  sessionManager.sseClient.start()

  const router = createAppRouter({
    queryClient,
    sessionManager,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
  })
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { router, queryClient, sessionManager, sseStream }
}

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  while (activeManagers.length > 0) {
    activeManagers.pop()?.dispose()
  }
  server.resetHandlers()
  setDefaultApiRuntime(null)
  act(() => {
    sessionStore.getState().reset()
  })
  window.localStorage.clear()
})

afterAll(() => {
  server.close()
})

describe('月度考核计算批次页与发起计算/失败问题清单弹窗 (#213)', () => {
  it('渲染计算批次列表、侧栏菜单「计算批次」与实时进度条，并通过 SSE task.updated 刷新进度', async () => {
    let currentRunningBatch = makeBatchItem()
    const failedSummary = makeBatchItem({
      id: BATCH_FAILED_ID,
      assessment_month: '2026-09',
      status: AssessmentRunBatchStatus.failed,
      input_row_count: 42,
      input_snapshot_sha256: 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2',
      issue_count: 2,
      error_message: '输入数据校验未通过，共发现 2 项问题，已中止计算',
      stage_timings_ms: { fetching: 245, validating: 132, total: 377 },
      progress_current: 2,
      progress_total: 4,
      stage_label: '输入数据校验未通过',
    })

    server.use(
      http.get('*/api/v1/tenant/assessments/runs/scheme-options', () =>
        HttpResponse.json({ items: makeSchemeOptions() }),
      ),
      http.get('*/api/v1/tenant/assessments/runs', () =>
        HttpResponse.json({
          items: [currentRunningBatch, failedSummary],
          total: 2,
          page: 1,
          page_size: 20,
        }),
      ),
    )

    const { sseStream } = renderRunsRoute(['assessment:run:execute', 'assessment:scheme:read'])

    // 侧栏显示「计算批次」且高亮
    const nav = await screen.findByRole('navigation', { name: '租户工作区导航' })
    expect(within(nav).getByRole('link', { name: '计算批次' })).toHaveAttribute('aria-current', 'page')

    // 表格显示进行中批次的进度条与失败批次的「问题清单」入口
    expect(await screen.findByText('正在从只读数据源取数并固化输入快照')).toBeInTheDocument()
    const progressBar = screen.getByRole('progressbar', { name: '销售部月度绩效考核方案 2026-10 计算进度' })
    expect(progressBar).toHaveAttribute('aria-valuenow', '25')
    expect(screen.getByText('2 项问题')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '问题清单' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '查看详情' })).toBeInTheDocument()

    // 模拟 SSE task.updated 推送，更新批次状态至 succeeded
    await waitFor(() => {
      expect(sseStream.connectionCount()).toBeGreaterThan(0)
    })
    currentRunningBatch = makeBatchItem({
      status: AssessmentRunBatchStatus.succeeded,
      input_row_count: 58,
      input_snapshot_sha256: 'ff00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff',
      stage_timings_ms: { fetching: 210, validating: 90, calculating: 180, total: 480 },
      progress_current: 4,
      progress_total: 4,
      stage_label: '计算完成',
    })
    act(() => {
      sseStream.pushEvent('task.updated', {
        type: 'task.updated',
        tenant_id: TENANT_ID,
        session_version: 2,
        emitted_at: '2026-12-10T08:00:05Z',
        data: {
          task_id: currentRunningBatch.task_business_op_id,
          kind: 'assessments.run_monthly_calculation',
          status: TaskStatus.succeeded,
          state_version: 2,
          progress_percent: 100,
          subject_type: 'assessment_run_batch',
          subject_id: BATCH_RUNNING_ID,
        },
      })
    })

    const table = screen.getByRole('grid', { name: '月度考核计算批次列表' })
    await waitFor(() => {
      expect(within(table).getByText('58 行')).toBeInTheDocument()
    })
    expect(within(table).getByText('480 ms')).toBeInTheDocument()
    expect(within(table).getByText('已完成')).toBeInTheDocument()
  })

  it('居中发起计算弹窗展示 409 中文错误反馈（无已发布公式 / 并发冲突），并支持成功发起计算', async () => {
    const user = userEvent.setup()
    const launchedPayloads: LaunchAssessmentRunRequest[] = []
    let launchAttempt = 0
    const batches: AssessmentRunBatchItem[] = []

    server.use(
      http.get('*/api/v1/tenant/assessments/runs/scheme-options', () =>
        HttpResponse.json({ items: makeSchemeOptions() }),
      ),
      http.get('*/api/v1/tenant/assessments/runs', () =>
        HttpResponse.json({
          items: batches,
          total: batches.length,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('*/api/v1/tenant/assessments/runs', async ({ request }) => {
        const body = (await request.json()) as LaunchAssessmentRunRequest
        launchedPayloads.push(body)
        launchAttempt += 1
        if (launchAttempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.ASSESSMENT_STATE_CONFLICT,
              message: '该考核月份没有可用的已发布公式版本',
              detail: { reason: 'no_published_formula', assessment_month: body.assessment_month },
            },
            { status: 409 },
          )
        }
        if (launchAttempt === 2) {
          return HttpResponse.json(
            {
              code: ErrorCode.ASSESSMENT_STATE_CONFLICT,
              message: '同月已有进行中的计算批次',
              detail: { reason: 'run_already_in_progress', assessment_month: body.assessment_month },
            },
            { status: 409 },
          )
        }
        const createdDetail: AssessmentRunBatchDetail = {
          ...makeBatchItem({
            id: BATCH_NEW_ID,
            scheme_id: body.scheme_id,
            assessment_month: body.assessment_month,
            status: AssessmentRunBatchStatus.queued,
            progress_current: 0,
            progress_total: 4,
            stage_label: '已入队等待执行',
          }),
          fetch_config_snapshot: {
            data_source_id: DS_SALES_ID,
            data_source_code: 'sales_dw',
            data_source_name: '销售业务数仓',
            fetch_sql: 'SELECT employee_no FROM monthly_sales WHERE effective_month = $effective_month',
            fetch_sql_sha256: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
          },
          validation_issues: [],
        }
        batches.unshift(createdDetail)
        return HttpResponse.json(createdDetail, { status: 202 })
      }),
    )

    renderRunsRoute(['assessment:run:execute'])

    const launchBtn = await screen.findByRole('button', { name: '发起计算' })
    await user.click(launchBtn)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('发起月度考核计算')).toBeInTheDocument()
    expect(within(dialog).getByText('已配置')).toBeInTheDocument()

    // 第 1 次提交：返回 no_published_formula 409 冲突
    await user.click(within(dialog).getByRole('button', { name: '发起计算' }))
    expect(await within(dialog).findByText('该月份尚无可用已发布公式')).toBeInTheDocument()

    // 第 2 次提交：返回 run_already_in_progress 409 冲突
    await user.click(within(dialog).getByRole('button', { name: '发起计算' }))
    expect(await within(dialog).findByText('同月计算批次正在执行中')).toBeInTheDocument()

    // 第 3 次提交：成功发起 202
    await user.click(within(dialog).getByRole('button', { name: '发起计算' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(launchedPayloads).toHaveLength(3)
    expect(launchedPayloads[2]?.scheme_id).toBe(SCHEME_ID)
    expect(await screen.findByText(/已发起「销售部月度绩效考核方案」/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '查看批次详情' })).toBeInTheDocument()
  })

  it('通过通知深链 /assessment/runs?batch_id=... 自动打开居中详情弹窗并展示未匹配工号与结构化校验问题清单', async () => {
    const failedDetail = makeFailedBatchDetail()
    server.use(
      http.get('*/api/v1/tenant/assessments/runs/scheme-options', () =>
        HttpResponse.json({ items: makeSchemeOptions() }),
      ),
      http.get('*/api/v1/tenant/assessments/runs', () =>
        HttpResponse.json({
          items: [failedDetail],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get(`*/api/v1/tenant/assessments/runs/${BATCH_FAILED_ID}`, () => HttpResponse.json(failedDetail)),
    )

    renderRunsRoute(['assessment:run:execute'], `/assessment/runs?batch_id=${BATCH_FAILED_ID}`)

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('失败问题清单与批次详情')).toBeInTheDocument()
    expect(within(dialog).getByText('员工工号匹配')).toBeInTheDocument()
    expect(within(dialog).getByText('数值边界')).toBeInTheDocument()
    expect(within(dialog).getByText('E999')).toBeInTheDocument()
    expect(within(dialog).getByText('E888')).toBeInTheDocument()
    expect(within(dialog).getByText(/本次失败未覆盖或影响该月已有生效结果/)).toBeInTheDocument()
    expect(within(dialog).getByText('245 ms')).toBeInTheDocument()
    expect(within(dialog).getByText('377 ms')).toBeInTheDocument()
    expect(within(dialog).getByText(failedDetail.input_snapshot_sha256 ?? '')).toBeInTheDocument()
    expect(within(dialog).getByText(/SELECT employee_no, sales_actual/)).toBeInTheDocument()
  })

  it('缺少 assessment:run:execute 权限时由租户布局路由守卫拦截展示无权限访问', async () => {
    renderRunsRoute(['assessment:scheme:read'])

    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()
  })
})
