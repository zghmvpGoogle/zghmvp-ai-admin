import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  SessionType,
  TaskResultActionType,
  TaskStatus,
  type CurrentSessionResponse,
  type TaskItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)
const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const EXPORT_JOB_RUNNING_ID = '00000000-0000-4000-8000-000000000901'
const EXPORT_JOB_FAILED_RETRYABLE_ID = '00000000-0000-4000-8000-000000000902'
const EXPORT_JOB_FAILED_NON_RETRYABLE_ID = '00000000-0000-4000-8000-000000000903'
const EXPORT_JOB_DONE_ID = '00000000-0000-4000-8000-000000000904'
const PROVISION_TENANT_ID = '00000000-0000-4000-8000-000000000501'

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
    pushEvent(event: string, data: unknown) {
      const payload = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
      const chunk = encoder.encode(payload)
      for (const controller of controllers) {
        try {
          controller.enqueue(chunk)
        } catch {
          // stream already closed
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
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'li_ming',
      display_name: '李明',
      email: 'li@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '李明',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '研发部' },
    },
    menus: [{ key: 'tenant.users', title: '员工管理', path: '/system/users' }],
    permissions,
    display: { watermark: { enabled: false, text: '李明 li_ming' } },
  }
}

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 5,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'platform_admin',
      display_name: '平台管理员',
      email: 'admin@platform.example.com',
    },
    tenant: null,
    employee: null,
    menus: [{ key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' }],
    permissions,
    display: { watermark: { enabled: false, text: '平台管理员 platform_admin' } },
  }
}

function makeTenantTasks(): TaskItem[] {
  return [
    {
      task_id: '00000000-0000-4000-8000-000000001001',
      kind: 'exports.generate',
      kind_label: '数据导出',
      title: '导出员工名册（进行中）',
      status: TaskStatus.running,
      progress: { done: 600, total: 1000, percent: 60 },
      stage_label: '正在写入导出工作簿',
      error_message: null,
      retryable: false,
      retry_operation: null,
      result_action: null,
      subject_type: 'export_job',
      subject_id: EXPORT_JOB_RUNNING_ID,
      initiator: {
        account_id: '00000000-0000-4000-8000-000000000010',
        display_name: '李明',
      },
      run_no: 1,
      attempts: 1,
      state_version: 2,
      created_at: '2026-12-05T08:00:00Z',
      started_at: '2026-12-05T08:00:05Z',
      finished_at: null,
    },
    {
      task_id: '00000000-0000-4000-8000-000000001002',
      kind: 'exports.generate',
      kind_label: '数据导出',
      title: '导出员工名册（可重试失败）',
      status: TaskStatus.failed,
      progress: { done: 400, total: 1000, percent: 40 },
      stage_label: '导出失败',
      error_message: '数据库连接暂时中断，请稍后重试',
      retryable: true,
      retry_operation: 'retryEmployeeExport',
      result_action: null,
      subject_type: 'export_job',
      subject_id: EXPORT_JOB_FAILED_RETRYABLE_ID,
      initiator: {
        account_id: '00000000-0000-4000-8000-000000000010',
        display_name: '李明',
      },
      run_no: 1,
      attempts: 3,
      state_version: 4,
      created_at: '2026-12-05T07:40:00Z',
      started_at: '2026-12-05T07:40:02Z',
      finished_at: '2026-12-05T07:41:00Z',
    },
    {
      task_id: '00000000-0000-4000-8000-000000001003',
      kind: 'exports.generate',
      kind_label: '数据导出',
      title: '导出员工名册（权限变更不可重试）',
      status: TaskStatus.failed,
      progress: { done: 100, total: 1000, percent: 10 },
      stage_label: '权限不足',
      error_message: '当前账号已失去导出权限，无法重试该任务',
      retryable: false,
      retry_operation: null,
      result_action: null,
      subject_type: 'export_job',
      subject_id: EXPORT_JOB_FAILED_NON_RETRYABLE_ID,
      initiator: {
        account_id: '00000000-0000-4000-8000-000000000010',
        display_name: '李明',
      },
      run_no: 1,
      attempts: 1,
      state_version: 2,
      created_at: '2026-12-05T07:20:00Z',
      started_at: '2026-12-05T07:20:01Z',
      finished_at: '2026-12-05T07:21:00Z',
    },
    {
      task_id: '00000000-0000-4000-8000-000000001004',
      kind: 'exports.generate',
      kind_label: '数据导出',
      title: '导出员工名册（已完成）',
      status: TaskStatus.succeeded,
      progress: { done: 1000, total: 1000, percent: 100 },
      stage_label: '已完成',
      error_message: null,
      retryable: false,
      retry_operation: null,
      result_action: {
        type: TaskResultActionType.download_export,
        subject_id: EXPORT_JOB_DONE_ID,
      },
      subject_type: 'export_job',
      subject_id: EXPORT_JOB_DONE_ID,
      initiator: {
        account_id: '00000000-0000-4000-8000-000000000010',
        display_name: '李明',
      },
      run_no: 1,
      attempts: 1,
      state_version: 5,
      created_at: '2026-12-05T07:00:00Z',
      started_at: '2026-12-05T07:00:02Z',
      finished_at: '2026-12-05T07:02:00Z',
    },
  ]
}

function mountTasksApp(initialEntry: string, sseStream?: ControllableSseStream) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
    ...(sseStream ? { sseFetchImpl: sseStream.fetchImpl } : {}),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, router }
}

describe('TasksPage 与顶栏 TaskIndicator', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('租户任务中心展示进度条、失败展开原因、重试/禁重试分支、下载动作、全部任务 Tab、顶栏指示器与 SSE 实时刷新', async () => {
    const user = userEvent.setup()
    const sseStream = createControllableSseStream()
    let myTasks = makeTenantTasks()
    const allTasks: TaskItem[] = [
      ...myTasks,
      {
        task_id: '00000000-0000-4000-8000-000000001099',
        kind: 'exports.generate',
        kind_label: '数据导出',
        title: '其他同事的导出任务',
        status: TaskStatus.succeeded,
        progress: { done: 500, total: 500, percent: 100 },
        stage_label: '已完成',
        error_message: null,
        retryable: false,
        retry_operation: null,
        result_action: null,
        subject_type: 'export_job',
        subject_id: '00000000-0000-4000-8000-000000000999',
        initiator: {
          account_id: '00000000-0000-4000-8000-000000000099',
          display_name: '王芳',
        },
        run_no: 1,
        attempts: 1,
        state_version: 3,
        created_at: '2026-12-05T06:00:00Z',
        started_at: '2026-12-05T06:00:01Z',
        finished_at: '2026-12-05T06:01:00Z',
      },
    ]

    let retryCallCount = 0
    let downloadCallCount = 0

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'tenant-access-token',
          expires_in: 900,
          session_type: SessionType.tenant,
          session_version: 3,
          tenant_id: TENANT_ID,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantSession(['task:item:read']))),
      http.get('*/api/v1/me/tasks', () =>
        HttpResponse.json({
          items: myTasks,
          total: myTasks.length,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get('*/api/v1/tenant/tasks', () =>
        HttpResponse.json({
          items: allTasks,
          total: allTasks.length,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post(`*/api/v1/tenant/users/exports/${EXPORT_JOB_FAILED_RETRYABLE_ID}/retry`, () => {
        retryCallCount += 1
        myTasks = myTasks.map((item) =>
          item.subject_id === EXPORT_JOB_FAILED_RETRYABLE_ID
            ? {
                ...item,
                status: TaskStatus.queued,
                progress: { done: 0, total: 1000, percent: 0 },
                stage_label: '已重新排队',
                error_message: null,
                retryable: false,
                retry_operation: null,
                run_no: 2,
                state_version: 5,
              }
            : item,
        )
        return HttpResponse.json(
          {
            export_id: EXPORT_JOB_FAILED_RETRYABLE_ID,
            scope: 'all_filtered',
            status: 'queued',
            row_count: null,
            file_name: null,
            created_at: '2026-12-05T07:40:00Z',
            finished_at: null,
            expires_at: null,
            error_message: null,
          },
          { status: 202 },
        )
      }),
      http.get(`*/api/v1/tenant/users/exports/${EXPORT_JOB_DONE_ID}/file`, () => {
        downloadCallCount += 1
        return new HttpResponse(new Uint8Array([0x50, 0x4b, 0x03, 0x04]), {
          status: 200,
          headers: {
            'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'content-disposition': 'attachment; filename="employees.xlsx"',
          },
        })
      }),
    )

    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-download')
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

    try {
      const { manager } = mountTasksApp('/tasks', sseStream)

      await screen.findByText('导出员工名册（进行中）')

      // HeroUI ProgressBar carries accessible aria-valuetext
      const progressBar = screen.getByRole('progressbar', { name: '导出员工名册（进行中） 执行进度' })
      expect(progressBar).toHaveAttribute('aria-valuetext', '已完成 60%（600 / 1,000）')

      // Top-bar TaskIndicator shows active count = 1 and opens popover
      const indicatorBtn = screen.getByTestId('task-indicator-trigger')
      await user.click(indicatorBtn)
      expect(await screen.findByText('最近任务')).toBeInTheDocument()
      await user.keyboard('{Escape}')

      // Failed row shows Chinese reason by default and supports collapse/expand + Retry action
      const retryableRow = screen.getByText('导出员工名册（可重试失败）').closest('tr')
      expect(retryableRow).not.toBeNull()
      if (retryableRow) {
        expect(within(retryableRow).getByText('数据库连接暂时中断，请稍后重试')).toBeInTheDocument()
        await user.click(within(retryableRow).getByRole('button', { name: '收起失败原因' }))
        expect(within(retryableRow).queryByText('数据库连接暂时中断，请稍后重试')).not.toBeInTheDocument()
        await user.click(within(retryableRow).getByRole('button', { name: '展开失败原因' }))
        expect(within(retryableRow).getByText('数据库连接暂时中断，请稍后重试')).toBeInTheDocument()
        // Click Retry action
        await user.click(within(retryableRow).getByRole('button', { name: '重试' }))
      }
      await waitFor(() => {
        expect(retryCallCount).toBe(1)
      })
      expect(await screen.findByText(/已重新提交/)).toBeInTheDocument()

      // Non-retryable failed row hides Retry button and shows Chinese reason
      const nonRetryableRow = screen.getByText('导出员工名册（权限变更不可重试）').closest('tr')
      expect(nonRetryableRow).not.toBeNull()
      if (nonRetryableRow) {
        expect(within(nonRetryableRow).queryByRole('button', { name: '重试' })).not.toBeInTheDocument()
        expect(within(nonRetryableRow).getByText('当前账号已失去导出权限，无法重试该任务')).toBeInTheDocument()
      }

      // Completed export row downloads file
      const doneRow = screen.getByText('导出员工名册（已完成）').closest('tr')
      expect(doneRow).not.toBeNull()
      if (doneRow) {
        await user.click(within(doneRow).getByRole('button', { name: '下载结果' }))
      }
      await waitFor(() => {
        expect(downloadCallCount).toBe(1)
      })

      // Switch to 全部任务 tab (visible because task:item:read is granted)
      await user.click(screen.getByRole('tab', { name: '全部任务' }))
      expect(await screen.findByText('其他同事的导出任务')).toBeInTheDocument()

      // Switch back to 我的任务 and verify SSE task.updated refreshes list live
      await user.click(screen.getByRole('tab', { name: '我的任务' }))
      myTasks = myTasks.map((item) =>
        item.subject_id === EXPORT_JOB_RUNNING_ID
          ? {
              ...item,
              status: TaskStatus.succeeded,
              progress: { done: 1000, total: 1000, percent: 100 },
              stage_label: '已完成',
              state_version: 3,
              result_action: {
                type: TaskResultActionType.download_export,
                subject_id: EXPORT_JOB_RUNNING_ID,
              },
            }
          : item,
      )
      act(() => {
        sseStream.pushEvent('ready', {
          tenant_id: TENANT_ID,
          session_version: 3,
          emitted_at: '2026-12-05T08:02:00Z',
          type: 'ready',
          data: {
            connection_id: 'conn-tasks-01',
            heartbeat_seconds: 15,
            access_token_expires_at: '2026-12-05T08:17:00Z',
            policy_version: 1,
            config_versions: { platform: 1, tenant: 1 },
          },
        })
        sseStream.pushEvent('task.updated', {
          tenant_id: TENANT_ID,
          session_version: 3,
          emitted_at: '2026-12-05T08:02:01Z',
          type: 'task.updated',
          data: {
            task_id: '00000000-0000-4000-8000-000000001001',
            kind: 'exports.generate',
            status: TaskStatus.succeeded,
            state_version: 3,
            progress_percent: 100,
            subject_type: 'export_job',
            subject_id: EXPORT_JOB_RUNNING_ID,
          },
        })
      })

      await waitFor(() => {
        const updatedProgress = screen.getByRole('progressbar', { name: '导出员工名册（进行中） 执行进度' })
        expect(updatedProgress).toHaveAttribute('aria-valuetext', '已完成 100%（1,000 / 1,000）')
      })

      sseStream.close()
      manager.dispose()
    } finally {
      createObjectUrlSpy.mockRestore()
      revokeObjectUrlSpy.mockRestore()
    }
  })

  test('无 task:item:read 的普通员工访问 /tasks 仅展示「我的任务」，隐藏「全部任务」Tab', async () => {
    const sseStream = createControllableSseStream()
    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'tenant-access-token',
          expires_in: 900,
          session_type: SessionType.tenant,
          session_version: 3,
          tenant_id: TENANT_ID,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantSession([]))),
      http.get('*/api/v1/me/tasks', () =>
        HttpResponse.json({
          items: [makeTenantTasks()[3]],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
    )

    const { manager } = mountTasksApp('/tasks', sseStream)

    expect(await screen.findByText('导出员工名册（已完成）')).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '全部任务' })).not.toBeInTheDocument()
    sseStream.close()
    manager.dispose()
  })

  test('平台任务中心支持 retryTenantProvisioning 冲突提示与 open_tenant_progress 跳转', async () => {
    const user = userEvent.setup()
    const sseStream = createControllableSseStream()
    const platformTasks: TaskItem[] = [
      {
        task_id: '00000000-0000-4000-8000-000000002001',
        kind: 'tenants.provision',
        kind_label: '租户开通',
        title: '开通租户「星辰科技」',
        status: TaskStatus.failed,
        progress: { done: 3, total: 6, percent: 50 },
        stage_label: '初始化租户表结构失败',
        error_message: '数据库迁移超时，可重试继续开通',
        retryable: true,
        retry_operation: 'retryTenantProvisioning',
        result_action: {
          type: TaskResultActionType.open_tenant_progress,
          subject_id: PROVISION_TENANT_ID,
        },
        subject_type: 'tenant',
        subject_id: PROVISION_TENANT_ID,
        initiator: {
          account_id: '00000000-0000-4000-8000-000000000001',
          display_name: '平台管理员',
        },
        run_no: 1,
        attempts: 1,
        state_version: 3,
        created_at: '2026-12-05T09:00:00Z',
        started_at: '2026-12-05T09:00:02Z',
        finished_at: '2026-12-05T09:01:00Z',
      },
    ]

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'platform-access-token',
          expires_in: 900,
          session_type: SessionType.platform,
          session_version: 5,
          tenant_id: null,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makePlatformSession(['platform:task:read', 'platform:tenant:read'])),
      ),
      http.get('*/api/v1/me/tasks', () =>
        HttpResponse.json({
          items: platformTasks,
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post(`*/api/v1/platform/tenants/${PROVISION_TENANT_ID}/provisioning/retry`, () =>
        HttpResponse.json(
          {
            code: ErrorCode.TASK_NOT_RETRYABLE,
            message: '当前任务状态不可重试',
          },
          { status: 409 },
        ),
      ),
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json({
          items: [],
          total: 0,
          page: 1,
          page_size: 20,
        }),
      ),
    )

    const { manager, router } = mountTasksApp('/platform/tasks', sseStream)

    expect(await screen.findByText('开通租户「星辰科技」')).toBeInTheDocument()

    // Retry returns TASK_NOT_RETRYABLE -> displays clear Chinese error alert
    await user.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByText('该任务失败原因不可手动重试，请修正前置条件后重新发起')).toBeInTheDocument()

    // Click 查看进度 -> navigates to /platform/tenants?provisioning_tenant_id=...
    await user.click(screen.getByRole('button', { name: '查看进度' }))
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/platform/tenants')
    })

    sseStream.close()
    manager.dispose()
  })

  it('租户任务中心支持考核结果异步导出任务（assessments.export_results）下载与手动重试', async () => {
    const user = userEvent.setup()
    const sseStream = createControllableSseStream()
    const assessmentDoneId = '00000000-0000-4000-8000-000000000981'
    const assessmentFailedId = '00000000-0000-4000-8000-000000000982'
    let downloadCalled = false
    let retryCalled = false

    const assessmentTasks: TaskItem[] = [
      {
        task_id: '00000000-0000-4000-8000-000000000881',
        kind: 'assessments.export_results',
        kind_label: '考核结果导出',
        title: '导出考核结果',
        status: TaskStatus.succeeded,
        progress: { done: 2500, total: 2500, percent: 100 },
        stage_label: '导出已完成',
        error_message: null,
        retryable: false,
        retry_operation: null,
        result_action: {
          type: TaskResultActionType.download_export,
          subject_id: assessmentDoneId,
        },
        subject_type: 'export_job',
        subject_id: assessmentDoneId,
        initiator: {
          account_id: '00000000-0000-4000-8000-000000000010',
          display_name: '华东总监',
        },
        run_no: 1,
        attempts: 1,
        state_version: 3,
        created_at: '2026-12-11T10:00:00Z',
        started_at: '2026-12-11T10:00:01Z',
        finished_at: '2026-12-11T10:00:10Z',
      },
      {
        task_id: '00000000-0000-4000-8000-000000000882',
        kind: 'assessments.export_results',
        kind_label: '考核结果导出',
        title: '导出考核结果（失败重跑）',
        status: TaskStatus.failed,
        progress: { done: 0, total: 2500, percent: 0 },
        stage_label: '生成失败',
        error_message: '系统繁忙，请稍后重试',
        retryable: true,
        retry_operation: 'retryAssessmentResultExport',
        result_action: null,
        subject_type: 'export_job',
        subject_id: assessmentFailedId,
        initiator: {
          account_id: '00000000-0000-4000-8000-000000000010',
          display_name: '华东总监',
        },
        run_no: 1,
        attempts: 1,
        state_version: 2,
        created_at: '2026-12-11T09:50:00Z',
        started_at: '2026-12-11T09:50:01Z',
        finished_at: '2026-12-11T09:50:05Z',
      },
    ]

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'tenant-access-token',
          expires_in: 900,
          session_type: SessionType.tenant,
          session_version: 2,
          tenant_id: TENANT_ID,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makeTenantSession(['assessment:result:read', 'assessment:result:export'])),
      ),
      http.get('*/api/v1/me/tasks', () =>
        HttpResponse.json({
          items: assessmentTasks,
          total: 2,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get(`*/api/v1/tenant/assessments/results/exports/${assessmentDoneId}/file`, () => {
        downloadCalled = true
        return new HttpResponse(new Uint8Array([80, 75, 3, 4]), {
          status: 200,
          headers: {
            'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'Content-Disposition':
              'attachment; filename="assessment_results.xlsx"; filename*=UTF-8\'\'%E8%80%83%E6%A0%B8%E7%BB%93%E6%9E%9C_%E5%BC%82%E6%AD%A5.xlsx',
          },
        })
      }),
      http.post(`*/api/v1/tenant/assessments/results/exports/${assessmentFailedId}/retry`, () => {
        retryCalled = true
        return HttpResponse.json(
          {
            export_id: assessmentFailedId,
            scope: 'all_filtered',
            status: 'queued',
            row_count: 2500,
            file_name: null,
            created_at: '2026-12-11T09:50:00Z',
            finished_at: null,
            expires_at: null,
            error_message: null,
          },
          { status: 202 },
        )
      }),
    )

    const { manager } = mountTasksApp('/tasks', sseStream)

    expect(await screen.findByText('导出考核结果')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '下载结果' }))
    expect(await screen.findByText('已开始下载文件「考核结果_异步.xlsx」')).toBeInTheDocument()
    expect(downloadCalled).toBe(true)

    await user.click(screen.getByRole('button', { name: '重试' }))
    await waitFor(() => {
      expect(retryCalled).toBe(true)
    })
    expect(await screen.findByText('已重新提交任务「导出考核结果（失败重跑）」，进度将实时更新')).toBeInTheDocument()

    sseStream.close()
    manager.dispose()
  })
})
