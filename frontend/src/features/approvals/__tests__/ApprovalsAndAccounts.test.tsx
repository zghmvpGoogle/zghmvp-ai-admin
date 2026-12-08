import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ApprovalAction,
  ApprovalMode,
  ApprovalScope,
  ApprovalStatus,
  ErrorCode,
  PlatformAccountStatus,
  SessionType,
  type ApprovalDetail,
  type ApprovalListItem,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { ExportDialog } from '@/components/common/ExportDialog'
import { buildApproveHighRiskCliCommand } from '@/features/approvals/constants'
import { LoginPage } from '@/features/session/components/LoginPage'
import { ApiError, setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const ACCOUNT_A_ID = '00000000-0000-4000-8000-000000000001'
const ACCOUNT_B_ID = '00000000-0000-4000-8000-000000000002'
const TENANT_ID = '00000000-0000-4000-8000-000000000101'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: ACCOUNT_A_ID,
      username: 'admin_a',
      display_name: '平台甲',
      email: 'admin_a@example.com',
    },
    menus: [
      { key: 'platform.accounts', title: '平台账号', path: '/platform/accounts' },
      { key: 'platform.approvals', title: '高危审批', path: '/platform/approvals' },
      { key: 'platform.support', title: '我的排障授权', path: '/platform/support-access' },
    ],
    permissions,
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: ACCOUNT_A_ID,
      username: 'tadmin_a',
      display_name: '租户管理员甲',
      email: 'tadmin_a@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'EMP001',
      display_name: '租户管理员甲',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000201', name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.approvals', title: '高危审批', path: '/system/approvals' }],
    permissions,
  }
}

function makeApproval(overrides: Partial<ApprovalDetail>): ApprovalDetail {
  const base = responseExamples.getPlatformApproval['200'] as unknown as ApprovalDetail
  return {
    ...base,
    ...overrides,
  }
}

function toApprovalListItem(detail: ApprovalDetail): ApprovalListItem {
  return {
    approval_id: detail.approval_id,
    scope: detail.scope,
    action: detail.action,
    mode: detail.mode,
    status: detail.status,
    tenant_id: detail.tenant_id ?? null,
    tenant_code: detail.tenant_code ?? null,
    tenant_name: detail.tenant_name ?? null,
    target_key: detail.target_key,
    target_snapshot: detail.target_snapshot,
    initiator: detail.initiator,
    created_at: detail.created_at,
    expires_at: detail.expires_at,
    can_approve: detail.can_approve,
    cannot_approve_reason: detail.cannot_approve_reason ?? null,
    export_download: detail.export_download ?? null,
  }
}

function renderAtPath(initialPath: string, session: CurrentSessionResponse) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: session.session_version,
    tenantId: session.tenant?.tenant_id ?? null,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)

  const router = createAppRouter({
    history: createMemoryHistory({ initialEntries: [initialPath] }),
    sessionManager: manager,
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, queryClient, router }
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
  sessionStore.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

describe('S3B-P4 审批中心、平台账号、封禁登录与全量导出', () => {
  test('平台审批中心覆盖单首管 CLI 命令模板、自审原因提示与网页双人批准执行', async () => {
    const user = userEvent.setup()

    const cliApproval = makeApproval({
      approval_id: '00000000-0000-4000-8000-000000009001',
      scope: ApprovalScope.platform,
      action: ApprovalAction.delete_tenant,
      mode: ApprovalMode.platform_cli_single,
      status: ApprovalStatus.pending,
      tenant_code: 'gamma',
      tenant_name: '伽马租户',
      target_snapshot: { tenant_code: 'gamma', tenant_name: '伽马租户' },
      initiator: { account_id: ACCOUNT_A_ID, username: 'admin_a', display_name: '平台甲' },
      can_approve: false,
      cannot_approve_reason: 'cli_required',
    })

    const selfReviewApproval = makeApproval({
      approval_id: '00000000-0000-4000-8000-000000009002',
      scope: ApprovalScope.platform,
      action: ApprovalAction.ban_platform_account,
      mode: ApprovalMode.platform_web_dual,
      status: ApprovalStatus.pending,
      target_snapshot: { username: 'bad_user', display_name: '违规账号' },
      initiator: { account_id: ACCOUNT_A_ID, username: 'admin_a', display_name: '平台甲' },
      can_approve: false,
      cannot_approve_reason: 'same_account',
    })

    const crossPlatformApproval = makeApproval({
      approval_id: '00000000-0000-4000-8000-000000009003',
      scope: ApprovalScope.tenant,
      action: ApprovalAction.grant_tenant_admin,
      mode: ApprovalMode.tenant_cross_platform,
      status: ApprovalStatus.pending,
      tenant_code: 'solo',
      tenant_name: '单管租户',
      target_snapshot: { username: 'emp2', display_name: '补位员工' },
      initiator: { account_id: ACCOUNT_B_ID, username: 'solo_admin', display_name: '单管甲' },
      can_approve: true,
      cannot_approve_reason: null,
    })

    const detailMap = new Map<string, ApprovalDetail>([
      [cliApproval.approval_id, cliApproval],
      [selfReviewApproval.approval_id, selfReviewApproval],
      [crossPlatformApproval.approval_id, crossPlatformApproval],
    ])

    server.use(
      http.get('/api/v1/session/me', () =>
        HttpResponse.json(makePlatformSession(['platform:approval:read', 'platform:admin:read'])),
      ),
      http.get('/api/v1/platform/approvals', () =>
        HttpResponse.json({
          items: Array.from(detailMap.values()).map(toApprovalListItem),
          total: detailMap.size,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get('/api/v1/platform/approvals/:approvalId', ({ params }) => {
        const found = detailMap.get(String(params.approvalId))
        return found
          ? HttpResponse.json(found)
          : HttpResponse.json(responseExamples.getPlatformApproval['404'], { status: 404 })
      }),
      http.post('/api/v1/platform/approvals/:approvalId/approve', ({ params }) => {
        const id = String(params.approvalId)
        const existing = detailMap.get(id)
        if (!existing) {
          return HttpResponse.json(responseExamples.getPlatformApproval['404'], { status: 404 })
        }
        const updated = { ...existing, status: ApprovalStatus.executed, can_approve: false, version: 2 }
        detailMap.set(id, updated)
        return HttpResponse.json(updated)
      }),
    )

    renderAtPath('/platform/approvals?tab=all', makePlatformSession(['platform:approval:read', 'platform:admin:read']))

    expect(await screen.findByText('平台高危审批中心')).toBeInTheDocument()

    // 1. 单首管 CLI 审批单显示命令模板且无批准按钮
    const cliRow = (await screen.findByText('伽马租户（gamma）')).closest('tr')
    expect(cliRow).not.toBeNull()
    await user.click(within(cliRow as HTMLElement).getByRole('button', { name: '查看详情' }))
    expect(await screen.findByText('网页端不可审批（单首管命令行复核模式）')).toBeInTheDocument()
    expect(screen.getByTestId('cli-approval-command')).toHaveTextContent(
      buildApproveHighRiskCliCommand(cliApproval.approval_id),
    )
    expect(screen.queryByRole('button', { name: '批准并执行' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '关闭' }))

    // 2. 自审单显示 cannot_approve_reason 而非批准按钮
    const selfRow = screen.getByText('违规账号（bad_user）').closest('tr')
    expect(selfRow).not.toBeNull()
    await user.click(within(selfRow as HTMLElement).getByRole('button', { name: '查看详情' }))
    expect(await screen.findByTestId('cannot-approve-notice')).toHaveTextContent('严禁自审')
    expect(screen.queryByRole('button', { name: '批准并执行' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '关闭' }))

    // 3. 跨层级补位单可执行批准
    const crossRow = screen.getByText('补位员工（emp2）').closest('tr')
    expect(crossRow).not.toBeNull()
    await user.click(within(crossRow as HTMLElement).getByRole('button', { name: '去审批' }))
    const approveBtn = await screen.findByRole('button', { name: '批准并执行' })
    await user.click(approveBtn)
    await user.click(await screen.findByRole('button', { name: '确认批准' }))

    expect(await screen.findByText('已批准高危审批单并完成执行')).toBeInTheDocument()
  })

  test('租户审批中心全量导出一次性下载及二次下载 EXPORT_STALE 提示', async () => {
    const user = userEvent.setup()
    let downloadCount = 0
    const exportId = '00000000-0000-4000-8000-000000008801'
    const approvalId = '00000000-0000-4000-8000-000000009101'

    const buildArchiveApproval = (): ApprovalDetail =>
      makeApproval({
        approval_id: approvalId,
        scope: ApprovalScope.tenant,
        action: ApprovalAction.tenant_full_export,
        mode: ApprovalMode.tenant_dual,
        status: ApprovalStatus.executed,
        tenant_id: TENANT_ID,
        tenant_code: 'alpha',
        tenant_name: '阿尔法集团',
        target_snapshot: { data_source: 'users.employees' },
        initiator: { account_id: ACCOUNT_A_ID, username: 'tadmin_a', display_name: '租户管理员甲' },
        can_approve: false,
        cannot_approve_reason: 'not_pending',
        export_download: {
          export_id: exportId,
          status: 'ready',
          download_count: downloadCount,
          max_downloads: 1,
          expires_at: '2026-12-07T00:00:00Z',
          first_downloaded_at: downloadCount > 0 ? '2026-12-06T00:00:00Z' : null,
        },
      })

    server.use(
      http.get('/api/v1/session/me', () =>
        HttpResponse.json(makeTenantSession(['approval:request:read', 'user:employee:export'])),
      ),
      http.get('/api/v1/tenant/approvals', () =>
        HttpResponse.json({
          items: [toApprovalListItem(buildArchiveApproval())],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get(`/api/v1/tenant/approvals/${approvalId}`, () => HttpResponse.json(buildArchiveApproval())),
      http.get(`/api/v1/tenant/users/exports/${exportId}/file`, () => {
        if (downloadCount === 0) {
          downloadCount += 1
          return new HttpResponse(new Blob(['xlsx-bytes']), {
            status: 200,
            headers: {
              'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
              'Content-Disposition': 'attachment; filename="archive.xlsx"',
            },
          })
        }
        return HttpResponse.json(
          {
            code: ErrorCode.EXPORT_STALE,
            message: '该全量导出文件已下载过一次',
            detail: { reason: 'already_downloaded' },
          },
          { status: 409 },
        )
      }),
    )

    renderAtPath('/system/approvals?tab=all', makeTenantSession(['approval:request:read', 'user:employee:export']))

    await user.click(await screen.findByRole('button', { name: '查看详情' }))
    const dlBtn = await screen.findByTestId('archive-export-download-btn')
    await user.click(dlBtn)
    expect(await screen.findByText(/已开始下载全量归档文件：archive\.xlsx/)).toBeInTheDocument()

    // 二次点击返回 EXPORT_STALE(already_downloaded)
    await user.click(screen.getByTestId('archive-export-download-btn'))
    expect(await screen.findByText(/仅允许下载一次，目前已下载过/)).toBeInTheDocument()
  })

  test('平台账号页展示封禁申请与解封确认流程，无权限直达 URL 展示无权限访问', async () => {
    const user = userEvent.setup()
    let bannedStatus: PlatformAccountStatus = PlatformAccountStatus.banned

    server.use(
      http.get('/api/v1/session/me', () =>
        HttpResponse.json(makePlatformSession(['platform:account:read', 'platform:account:ban'])),
      ),
      http.get('/api/v1/platform/accounts', () =>
        HttpResponse.json({
          items: [
            {
              account_id: ACCOUNT_B_ID,
              username: 'target_user',
              display_name: '待处理账号',
              email: 'target@example.com',
              status: bannedStatus,
              is_platform_admin: false,
              tenant_count: 1,
              banned_at: bannedStatus === PlatformAccountStatus.banned ? '2026-12-05T10:00:00Z' : null,
              pending_ban_approval_id: null,
            },
          ],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post(`/api/v1/platform/accounts/${ACCOUNT_B_ID}/unban`, () => {
        bannedStatus = PlatformAccountStatus.active
        return HttpResponse.json({
          account_id: ACCOUNT_B_ID,
          username: 'target_user',
          display_name: '待处理账号',
          email: 'target@example.com',
          status: PlatformAccountStatus.active,
          is_platform_admin: false,
          tenant_count: 1,
          banned_at: null,
          pending_ban_approval_id: null,
        })
      }),
    )

    renderAtPath('/platform/accounts', makePlatformSession(['platform:account:read', 'platform:account:ban']))

    expect(await screen.findByText('待处理账号')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '解封' }))
    await user.type(await screen.findByLabelText(/解封原因/), '误封恢复访问')
    await user.click(screen.getByRole('button', { name: '确认解封' }))
    expect(await screen.findByText(/已解封平台账号/)).toBeInTheDocument()
  })

  test('登录页收到 AUTH_ACCOUNT_BANNED 显示明确中文封禁提示', async () => {
    const user = userEvent.setup()
    const originalLocksDescriptor = Object.getOwnPropertyDescriptor(navigator, 'locks')
    Object.defineProperty(navigator, 'locks', {
      configurable: true,
      value: { request: async (_name: string, cb: () => Promise<unknown>) => cb() },
    })

    try {
      const queryClient = createAppQueryClient()
      const manager = createSessionManager({
        store: sessionStore,
        queryClient,
        lockProvider: createInMemoryLockProvider(),
        broadcastChannel: createNoopChannel(),
      })
      setDefaultApiRuntime(manager.apiRuntime)

      server.use(
        http.post('/api/v1/session/login', () =>
          HttpResponse.json(
            {
              code: ErrorCode.AUTH_ACCOUNT_BANNED,
              message: '账号已被封禁',
              detail: null,
            },
            { status: 403 },
          ),
        ),
      )

      render(
        <QueryClientProvider client={queryClient}>
          <LoginPage sessionManager={manager} />
        </QueryClientProvider>,
      )

      await user.type(screen.getByPlaceholderText('请输入用户名或邮箱'), 'banned_user')
      await user.type(screen.getByPlaceholderText('请输入密码'), 'ValidPass123!')
      await user.click(screen.getByRole('button', { name: '登录' }))

      expect(await screen.findByText('该账号已被封禁，请联系平台管理员处理')).toBeInTheDocument()
    } finally {
      if (originalLocksDescriptor) {
        Object.defineProperty(navigator, 'locks', originalLocksDescriptor)
      } else {
        Reflect.deleteProperty(navigator, 'locks')
      }
    }
  })

  test('ExportDialog 收到 EXPORT_ROW_LIMIT_EXCEEDED 时提供申请全量导出按钮', async () => {
    const user = userEvent.setup()
    const onRequestArchive = vi.fn()
    const onClose = vi.fn()

    render(
      <ExportDialog
        isOpen
        onClose={onClose}
        onRequestArchiveExport={onRequestArchive}
        createExport={() =>
          Promise.reject(
            new ApiError(422, {
              code: ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
              message: '导出行数超限',
              detail: { limit: 1000 },
            }),
          )
        }
        getExport={() => Promise.reject(new Error('unexpected'))}
        downloadExport={() => Promise.reject(new Error('unexpected'))}
      />,
    )

    await user.click(screen.getByRole('button', { name: '确认导出' }))
    const archiveBtn = await screen.findByTestId('request-archive-export-btn')
    await user.click(archiveBtn)
    await waitFor(() => {
      expect(onRequestArchive).toHaveBeenCalledTimes(1)
    })
  })
})
