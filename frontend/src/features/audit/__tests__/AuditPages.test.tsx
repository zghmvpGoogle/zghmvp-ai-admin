import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AuditActorType,
  AuditOutcome,
  ErrorCode,
  SessionType,
  TenantAuditActorType,
  TenantAuditCategory,
  TenantAuditOutcome,
  type CurrentSessionResponse,
  type PlatformAuditLogItem,
  type TenantAuditEventItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { fillProDateTimePicker } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)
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

function makeTenantAuditorSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000030',
      username: 'sun_lin',
      display_name: '孙林',
      email: 'sun@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000230',
      employee_no: 'EMP030',
      display_name: '孙林',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '法务审计部' },
    },
    menus: [{ key: 'tenant.audit', title: '审计日志', path: '/system/audit' }],
    permissions,
    display: { watermark: { enabled: true, text: '孙林 sun_lin' } },
  }
}

function makePlatformAuditorSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 4,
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
    menus: [{ key: 'platform.audit', title: '平台审计日志', path: '/platform/audit' }],
    permissions,
    display: { watermark: { enabled: false, text: '平台管理员 platform_admin' } },
  }
}

function makeTenantAuditEvents(category: TenantAuditCategory): TenantAuditEventItem[] {
  if (category === TenantAuditCategory.data_access) {
    return [
      {
        id: '00000000-0000-4000-8000-000000004101',
        occurred_at: '2026-12-05T10:00:00Z',
        category: TenantAuditCategory.data_access,
        action: 'tenant.audit.export',
        action_label: '导出审计日志',
        actor_type: TenantAuditActorType.account,
        actor: {
          account_id: '00000000-0000-4000-8000-000000000030',
          employee_id: '00000000-0000-4000-8000-000000000230',
          username: 'sun_lin',
          display_name: '孙林',
          employee_no: 'EMP030',
        },
        actor_description: null,
        target_type: 'audit_export',
        target_id: 'exp-001',
        outcome: TenantAuditOutcome.allowed,
        denied_reason: null,
        request_id: 'req-audit-002',
        detail: [
          { key: 'exported_rows', label: '导出行数', value: '12' },
          { key: 'category', label: '审计类别', value: '操作日志' },
        ],
      },
    ]
  }
  return [
    {
      id: '00000000-0000-4000-8000-000000004001',
      occurred_at: '2026-12-05T09:30:00Z',
      category: TenantAuditCategory.operation,
      action: 'tenant.employee.create',
      action_label: '新增员工',
      actor_type: TenantAuditActorType.account,
      actor: {
        account_id: '00000000-0000-4000-8000-000000000010',
        employee_id: '00000000-0000-4000-8000-000000000201',
        username: 'li_ming',
        display_name: '李明',
        employee_no: 'EMP001',
      },
      actor_description: null,
      target_type: 'employee',
      target_id: 'emp-888',
      outcome: TenantAuditOutcome.allowed,
      denied_reason: null,
      request_id: 'req-audit-001',
      detail: [
        { key: 'email', label: '电子邮箱', value: 'li***@alpha.example.com' },
        { key: 'ip', label: '来源 IP', value: '10.0.0.8' },
        { key: 'department', label: '所属部门', value: '研发部' },
      ],
    },
  ]
}

function makePlatformAuditEvents(): PlatformAuditLogItem[] {
  return [
    {
      id: '00000000-0000-4000-8000-000000005001',
      occurred_at: '2026-12-05T08:45:00Z',
      action: 'platform.tenant.create',
      action_label: '开通租户',
      actor_type: AuditActorType.account,
      actor: {
        account_id: '00000000-0000-4000-8000-000000000001',
        username: 'platform_admin',
        display_name: '平台管理员',
      },
      actor_description: null,
      target_type: 'tenant',
      target_id: TENANT_ID,
      outcome: AuditOutcome.allowed,
      denied_reason: null,
      reason: null,
      request_id: 'req-plat-001',
      client_ip: '10.0.0.1',
      detail: [
        { key: 'admin_email', label: '管理员邮箱', value: 'ad***@platform.example.com' },
        { key: 'tenant_code', label: '租户编码', value: 'alpha' },
        { key: 'plan', label: '绑定套餐', value: 'basic' },
      ],
    },
  ]
}

function mountAuditApp(initialEntry: string) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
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

  return { manager }
}

describe('AuditPages 平台与租户审计日志页', () => {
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

  test('租户审计页支持三类 Tab 切换、366 天校验、中文详情抽屉、导出二次确认与超上限提示', async () => {
    const user = userEvent.setup()
    let requestedCategory: string | null = null
    let exportRequestCount = 0
    let failExportWithLimit = false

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
        HttpResponse.json(makeTenantAuditorSession(['audit:log:read', 'audit:log:export'])),
      ),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/tenant/audit-actions', () =>
        HttpResponse.json({
          items: [
            { action: 'tenant.employee.create', label: '新增员工', category: TenantAuditCategory.operation },
            { action: 'tenant.audit.export', label: '导出审计日志', category: TenantAuditCategory.data_access },
          ],
        }),
      ),
      http.get('*/api/v1/tenant/audit-events', ({ request }) => {
        const url = new URL(request.url)
        const cat = (url.searchParams.get('category') ?? TenantAuditCategory.operation) as TenantAuditCategory
        requestedCategory = cat
        const items = makeTenantAuditEvents(cat)
        return HttpResponse.json({
          items,
          total: items.length,
          page: 1,
          page_size: 20,
        })
      }),
      http.post('*/api/v1/tenant/audit-events/exports', () => {
        exportRequestCount += 1
        if (failExportWithLimit) {
          return HttpResponse.json(
            {
              code: ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
              message: '超过单次导出上限',
              detail: { row_count: 25000, limit: 10000 },
            },
            { status: 400 },
          )
        }
        return new HttpResponse(new Uint8Array([0x50, 0x4b, 0x03, 0x04]), {
          status: 200,
          headers: {
            'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'content-disposition': 'attachment; filename="tenant-audit.xlsx"',
          },
        })
      }),
    )

    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-audit-xlsx')
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

    try {
      const { manager } = mountAuditApp('/system/audit')

      // Default category: operation
      const table = await screen.findByRole('grid', { name: '租户审计日志列表' })
      expect(await within(table).findByText('新增员工')).toBeInTheDocument()
      expect(requestedCategory).toBe(TenantAuditCategory.operation)

      // Open detail drawer & inspect Chinese labels + masked email
      await user.click(within(table).getByRole('button', { name: '查看明细' }))
      const drawerDialog = await screen.findByRole('dialog')
      expect(within(drawerDialog).getByText('审计日志明细')).toBeInTheDocument()
      expect(within(drawerDialog).getByText(/li\*\*\*@alpha\.example\.com/)).toBeInTheDocument()
      expect(within(drawerDialog).getByText('req-audit-001')).toBeInTheDocument()
      expect(within(drawerDialog).getByText('来源 IP')).toBeInTheDocument()
      await user.click(within(drawerDialog).getByRole('button', { name: '关闭' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })

      // Switch to 数据访问审计 tab
      await user.click(screen.getByRole('tab', { name: '数据访问审计' }))
      await waitFor(() => {
        expect(requestedCategory).toBe(TenantAuditCategory.data_access)
      })
      const updatedTable = screen.getByRole('grid', { name: '租户审计日志列表' })
      expect(await within(updatedTable).findByText('导出审计日志')).toBeInTheDocument()

      // Validate > 366 days client-side rejection
      const fromPicker = screen.getByRole('group', { name: '开始日期' })
      const toPicker = screen.getByRole('group', { name: '结束日期' })
      await fillProDateTimePicker(user, fromPicker, '2024-01-01')
      await fillProDateTimePicker(user, toPicker, '2026-12-05')
      await user.click(screen.getByRole('button', { name: '查询' }))
      expect(await screen.findByText('查询时间跨度不能超过 366 天，请缩小时间范围')).toBeInTheDocument()

      // Export with confirmation dialog mentioning watermark & audit
      await user.click(screen.getByRole('button', { name: '导出' }))
      expect(await screen.findByText(/导出将记入审计并加水印/)).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '确认导出' }))
      await waitFor(() => {
        expect(exportRequestCount).toBe(1)
      })
      expect(await screen.findByText(/已导出/)).toBeInTheDocument()

      // Export row limit exceeded shows friendly error with counts
      failExportWithLimit = true
      await user.click(screen.getByRole('button', { name: '导出' }))
      await user.click(screen.getByRole('button', { name: '确认导出' }))
      expect(
        await screen.findByText(/当前筛选命中 25,000 条审计记录，超过单次导出上限（10,000 条）/),
      ).toBeInTheDocument()

      manager.dispose()
    } finally {
      createObjectUrlSpy.mockRestore()
      revokeObjectUrlSpy.mockRestore()
    }
  })

  test('无 audit:log:export 权限时隐藏租户审计导出按钮', async () => {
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
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantAuditorSession(['audit:log:read']))),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/tenant/audit-actions', () => HttpResponse.json({ items: [] })),
      http.get('*/api/v1/tenant/audit-events', () =>
        HttpResponse.json({
          items: makeTenantAuditEvents(TenantAuditCategory.operation),
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
    )

    const { manager } = mountAuditApp('/system/audit')
    expect(await screen.findByText('新增员工')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '导出' })).not.toBeInTheDocument()
    manager.dispose()
  })

  test('平台审计页支持查询、详情抽屉与 platform:audit:export 水印导出', async () => {
    const user = userEvent.setup()
    let platformExportCalled = false

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json({
          access_token: 'platform-access-token',
          expires_in: 900,
          session_type: SessionType.platform,
          session_version: 4,
          tenant_id: null,
          password_change_required: false,
        }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makePlatformAuditorSession(['platform:audit:read', 'platform:audit:export'])),
      ),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/platform/audit-actions', () =>
        HttpResponse.json({
          items: [{ action: 'platform.tenant.create', label: '开通租户' }],
        }),
      ),
      http.get('*/api/v1/platform/audit-logs', () =>
        HttpResponse.json({
          items: makePlatformAuditEvents(),
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('*/api/v1/platform/audit-logs/exports', () => {
        platformExportCalled = true
        return new HttpResponse(new Uint8Array([0x50, 0x4b, 0x03, 0x04]), {
          status: 200,
          headers: {
            'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'content-disposition': 'attachment; filename="platform-audit.xlsx"',
          },
        })
      }),
    )

    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-platform-audit-xlsx')
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

    try {
      const { manager } = mountAuditApp('/platform/audit')

      const platformTable = await screen.findByRole('grid', { name: '平台审计日志列表' })
      expect(await within(platformTable).findByText('开通租户')).toBeInTheDocument()
      await user.click(within(platformTable).getByRole('button', { name: '查看明细' }))
      expect(await screen.findByText(/ad\*\*\*@platform\.example\.com/)).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '关闭' }))

      await user.click(screen.getByRole('button', { name: '导出' }))
      expect(await screen.findByText(/导出将记入审计并加水印/)).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '确认导出' }))

      await waitFor(() => {
        expect(platformExportCalled).toBe(true)
      })

      manager.dispose()
    } finally {
      createObjectUrlSpy.mockRestore()
      revokeObjectUrlSpy.mockRestore()
    }
  })
})
