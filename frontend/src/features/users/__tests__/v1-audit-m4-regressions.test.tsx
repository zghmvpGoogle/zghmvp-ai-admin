import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { useRef, useState } from 'react'

import {
  AnnouncementSource,
  AnnouncementVersionStatus,
  ErrorCode,
  FieldPolicyLevel,
  FileCategory,
  MyTenantStatus,
  NotificationLevel,
  SessionType,
  TenantMembershipStatus,
  type CurrentSessionResponse,
  type EmployeeCreatedResponse,
  type MyAnnouncementItem,
  type MyTenantItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect } from '@/components/common/ProSelect'
import { AiFill } from '@/features/ai/components/AiFill'
import { AiWritingAssist } from '@/features/ai/components/AiWritingAssist'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import * as announcementModule from '@/features/announcements/constants'
import { toAuditApiDateRange } from '@/features/audit/utils/date-range'
import { toListTenantFilesApiParams } from '@/features/files/utils/search-params'
import { ReminderHost } from '@/features/notifications/components/ReminderHost'
import { WorkspaceSwitcher } from '@/features/session/components/WorkspaceSwitcher'
import { SupportSessionBanner } from '@/features/support/components/SupportSessionBanner'
import { TASK_KIND_OPTIONS } from '@/features/tasks/constants'
import {
  EmployeeInitialPasswordModal,
  type OneTimeEmployeePasswordInfo,
} from '@/features/users/components/EmployeeActionModals'
import { EmployeeFormDrawer } from '@/features/users/components/EmployeeFormDrawer'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { parseShanghaiDateTimeLocalToIso, toShanghaiDateTimeLocalValue } from '@/lib/format'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeSupportTenantSession(canEnterPlatform: boolean): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 5,
    password_change_required: false,
    can_enter_platform: canEnterPlatform,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'dual_admin',
      display_name: '双身份排障员',
      email: 'dual@example.com',
    },
    tenant: {
      tenant_id: '00000000-0000-4000-8000-000000000101',
      code: 'acme',
      name: '华东制造',
    },
    support: {
      grant_id: '00000000-0000-4000-8000-000000000901',
      expires_at: '2026-12-31T10:00:00Z',
      tenant_name: '华东制造',
      grantor_display_name: '租户管理员',
    },
    menus: [],
    permissions: [AI_PERMISSIONS.assistantUse, 'announcement:draft:edit', 'org:employee:create'],
  }
}

describe('v1 交叉审计里程碑 4 前端回归测试 (M-18 / M-19 / M-20 / M-27 / M-30 / M-31 / M-37)', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'bypass' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
  })

  afterAll(() => {
    server.close()
  })

  test('M-18: 公告排期与到期时间统一采用 Asia/Shanghai (+08:00) 往返转换，且移除宿主本地时区旧函数', () => {
    expect('formatIsoToDateTimeLocal' in announcementModule).toBe(false)
    expect('parseDateTimeLocalToIso' in announcementModule).toBe(false)

    const utcIso = '2026-12-08T01:30:00.000Z'
    const shanghaiInput = toShanghaiDateTimeLocalValue(utcIso)
    expect(shanghaiInput).toBe('2026-12-08T09:30:00')
    expect(parseShanghaiDateTimeLocalToIso('2026-12-08T09:30')).toBe('2026-12-08T01:30:00.000Z')
    expect(parseShanghaiDateTimeLocalToIso(shanghaiInput)).toBe(utcIso)
  })

  test('M-19: 排障会话点击“退出排障”调用 enterPlatformWorkspace 真正退出排障；排障态下工作区切换器允许同租户双身份用户切入正式租户会话', async () => {
    const user = userEvent.setup()
    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const sessionManager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(sessionManager.apiRuntime)

    const supportSession = makeSupportTenantSession(true)
    act(() => {
      store.getState().setAccessToken('test-access-token', 900)
      store.getState().setSession(supportSession)
      store.getState().setInitialized(true)
    })

    const myTenantItem: MyTenantItem = {
      tenant_id: '00000000-0000-4000-8000-000000000101',
      code: 'acme',
      name: '华东制造',
      status: MyTenantStatus.ready,
      can_enter: true,
    }
    server.use(
      http.get('*/api/v1/session/tenants', () =>
        HttpResponse.json({
          items: [myTenantItem],
          total: 1,
          page: 1,
          page_size: 100,
        }),
      ),
      http.get('*/api/v1/platform/support-access', () =>
        HttpResponse.json({
          items: [],
        }),
      ),
    )

    const enterPlatformSpy = vi.spyOn(sessionManager, 'enterPlatformWorkspace').mockResolvedValue(supportSession)
    const enterTenantSpy = vi.spyOn(sessionManager, 'enterTenantWorkspace').mockResolvedValue(supportSession)

    const rootRoute = createRootRoute({
      component: () => (
        <div>
          <SupportSessionBanner sessionManager={sessionManager} />
          <WorkspaceSwitcher sessionManager={sessionManager} />
        </div>
      ),
    })
    const indexRoute = createRoute({
      getParentRoute: () => rootRoute,
      path: '/',
      component: () => null,
    })
    const router = createRouter({
      routeTree: rootRoute.addChildren([indexRoute]),
      history: createMemoryHistory({ initialEntries: ['/'] }),
    })

    const view = render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )

    await user.click(await screen.findByTestId('exit-support-session-btn'))
    await waitFor(() => {
      expect(enterPlatformSpy).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByTestId('workspace-switcher-trigger'))
    const dialog = await screen.findByRole('dialog', { name: '切换工作区列表' })
    const normalTenantBtn = await within(dialog).findByRole('button', { name: /acme/i })
    await user.click(normalTenantBtn)
    await waitFor(() => {
      expect(enterTenantSpy).toHaveBeenCalledWith(myTenantItem.tenant_id)
    })

    view.unmount()
    sessionManager.dispose()
  })

  test('M-20: 新建员工返回的一次性初始密码不写入 MutationCache，仅经命令式 DOM textContent 展示并在关闭时清零', async () => {
    const user = userEvent.setup()
    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const sessionManager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(sessionManager.apiRuntime)

    const tenantSession: CurrentSessionResponse = {
      ...makeSupportTenantSession(false),
      support: null,
    }
    act(() => {
      store.getState().setAccessToken('test-access-token', 900)
      store.getState().setSession(tenantSession)
      store.getState().setInitialized(true)
    })

    const oneTimeSecret = 'EmpInit#Secret2026!'
    const deptId = '00000000-0000-4000-8000-000000000301'
    const createdPayload: EmployeeCreatedResponse = {
      employee_id: '00000000-0000-4000-8000-000000000299',
      employee_no: 'EMP299',
      display_name: '李四',
      username: 'lisi',
      email: 'lisi@example.com',
      phone: null,
      phone_level: FieldPolicyLevel.plain,
      primary_department: {
        department_id: deptId,
        name: '研发部',
      },
      part_time_departments: [],
      position: null,
      roles: [],
      member_status: TenantMembershipStatus.active,
      last_login_at: null,
      allowed_actions: [],
      role_assignments: [],
      version: 1,
      initial_password: oneTimeSecret,
    }

    server.use(
      http.get('*/api/v1/tenant/org/departments', () =>
        HttpResponse.json({
          root: {
            department_id: deptId,
            name: '研发部',
            sort_order: 1,
            dingtalk_dept_id: null,
            employee_count: 0,
            version: 1,
            children: [],
          },
        }),
      ),
      http.post('*/api/v1/tenant/users/employees', () => HttpResponse.json(createdPayload, { status: 201 })),
    )

    let capturedSecretRefValue: string | null = null
    let strippedSummaryKeys: string[] = []

    function Harness() {
      const [drawerOpen, setDrawerOpen] = useState(true)
      const [info, setInfo] = useState<OneTimeEmployeePasswordInfo | null>(null)
      const passwordRef = useRef<string | null>(null)

      return (
        <div>
          <EmployeeFormDrawer
            target={drawerOpen ? { mode: 'create' } : null}
            fallbackDepartments={[{ department_id: deptId, name: '研发部', selectable: true, depth: 0 }]}
            sessionManager={sessionManager}
            onClose={() => {
              setDrawerOpen(false)
            }}
            onCreated={(summary, oneTimePassword) => {
              strippedSummaryKeys = Object.keys(summary)
              setDrawerOpen(false)
              passwordRef.current = oneTimePassword
              capturedSecretRefValue = passwordRef.current
              if (oneTimePassword) {
                setInfo({
                  username: summary.username,
                  displayName: summary.display_name,
                  employeeNo: summary.employee_no,
                })
              }
            }}
            onUpdated={() => {}}
            onConflictRefresh={() => {}}
          />
          <EmployeeInitialPasswordModal
            info={info}
            readPassword={() => passwordRef.current}
            onClose={() => {
              passwordRef.current = null
              capturedSecretRefValue = passwordRef.current
              setInfo(null)
            }}
          />
        </div>
      )
    }

    const view = render(
      <QueryClientProvider client={queryClient}>
        <Harness />
      </QueryClientProvider>,
    )

    await user.type(await screen.findByPlaceholderText('3–32 位字母/数字/下划线'), 'lisi')
    await user.type(screen.getByPlaceholderText('user@example.com'), 'lisi@example.com')
    await user.type(screen.getByPlaceholderText('如 EMP001'), 'EMP299')
    await user.type(screen.getByPlaceholderText('请输入员工姓名'), '李四')
    await user.click(screen.getByRole('button', { name: /主部门/ }))
    await user.click(await screen.findByRole('option', { name: '研发部' }))
    await user.click(screen.getByRole('button', { name: '创建员工' }))

    const codeEl = await screen.findByTestId('employee-initial-password-value')
    expect(codeEl.textContent).toBe(oneTimeSecret)
    expect(capturedSecretRefValue).toBe(oneTimeSecret)
    expect(strippedSummaryKeys).not.toContain('initial_password')

    const serializedMutations = JSON.stringify(
      queryClient
        .getMutationCache()
        .getAll()
        .map((entry) => entry.state.data ?? null),
    )
    expect(serializedMutations).not.toContain(oneTimeSecret)

    await user.click(screen.getByRole('button', { name: '我已保存，关闭' }))
    await waitFor(() => {
      expect(capturedSecretRefValue).toBeNull()
      expect(screen.queryByTestId('employee-initial-password-value')).toBeNull()
    })

    view.unmount()
    sessionManager.dispose()
  })

  test('M-27: ReminderHost 在待处理必读公告查询报错时不会误解除 announcementAckBlocked 门禁', async () => {
    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const sessionManager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      sseFetchImpl: () => new Promise<Response>(() => {}),
    })
    setDefaultApiRuntime(sessionManager.apiRuntime)

    const tenantSession: CurrentSessionResponse = {
      ...makeSupportTenantSession(false),
      support: null,
    }
    act(() => {
      store.getState().setAccessToken('test-access-token', 900)
      store.getState().setSession(tenantSession)
      store.getState().setInitialized(true)
      store.getState().setAnnouncementAckBlocked(true)
    })

    let shouldFail = false
    const enforcedUrgentItem: MyAnnouncementItem = {
      source: AnnouncementSource.tenant,
      announcement_id: '00000000-0000-4000-8000-000000000811',
      version_id: '00000000-0000-4000-8000-000000000812',
      version_no: 1,
      status: AnnouncementVersionStatus.active,
      title: '强制安全必读公告',
      summary: '摘要',
      level: NotificationLevel.urgent,
      enforced: true,
      min_read_seconds: 5,
      pinned: false,
      activated_at: '2026-12-07T08:00:00Z',
      expires_at: null,
      first_viewed_at: null,
      acknowledged_at: null,
      dismissed_at: null,
      ack_available_at: '2026-12-07T08:00:05Z',
    }

    server.use(
      http.get('*/api/v1/me/notifications/summary', () =>
        HttpResponse.json({
          unread_count: 0,
          urgent_pending: [],
          important_unread: [],
          active_banners: [],
        }),
      ),
      http.get('*/api/v1/me/announcements/pending', () => {
        if (shouldFail) {
          return HttpResponse.json(
            {
              code: ErrorCode.INTERNAL_ERROR,
              message: '临时查询异常',
              request_id: 'req-m27-500',
            },
            { status: 500 },
          )
        }
        return HttpResponse.json({
          server_now: '2026-12-07T08:01:00Z',
          urgent_pending: [enforcedUrgentItem],
          important_unread: [],
          active_banners: [],
        })
      }),
    )

    const rootRoute = createRootRoute({
      component: () => <ReminderHost workspace="tenant" sessionManager={sessionManager} />,
    })
    const indexRoute = createRoute({
      getParentRoute: () => rootRoute,
      path: '/',
      component: () => null,
    })
    const router = createRouter({
      routeTree: rootRoute.addChildren([indexRoute]),
      history: createMemoryHistory({ initialEntries: ['/'] }),
    })

    const view = render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.getByText('强制安全必读公告')).toBeInTheDocument()
    })
    expect(store.getState().announcementAckBlocked).toBe(true)

    shouldFail = true
    await act(async () => {
      queryClient.removeQueries()
      await queryClient.refetchQueries()
    })

    expect(store.getState().announcementAckBlocked).toBe(true)

    view.unmount()
    sessionManager.dispose()
  })

  test('M-30 & M-31 & M-37: 任务筛选含公告发布类型、ProSelect/ProRadioGroup 正常渲染、AI TextArea 保留 IME 防误触、起止日期覆盖当日全微秒', async () => {
    const user = userEvent.setup()

    expect(TASK_KIND_OPTIONS.tenant.map((opt) => opt.value)).toContain('announcements.publish')
    expect(TASK_KIND_OPTIONS.platform.map((opt) => opt.value)).toContain('announcements.platform_publish')

    expect(toAuditApiDateRange('2026-12-07', '2026-12-07')).toEqual({
      occurred_from: '2026-12-07T00:00:00+08:00',
      occurred_to: '2026-12-07T23:59:59.999999+08:00',
    })
    expect(
      toListTenantFilesApiParams({
        page: 1,
        page_size: 20,
        category: FileCategory.announcement_asset,
        created_from: '2026-12-07',
        created_to: '2026-12-07',
      }),
    ).toMatchObject({
      created_from: '2026-12-07T00:00:00+08:00',
      created_to: '2026-12-07T23:59:59.999999+08:00',
    })

    const queryClient = createAppQueryClient()
    const store = createSessionStore()
    const sessionManager = createSessionManager({
      store,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(sessionManager.apiRuntime)

    const tenantSession: CurrentSessionResponse = {
      ...makeSupportTenantSession(false),
      support: null,
    }
    act(() => {
      store.getState().setAccessToken('test-access-token', 900)
      store.getState().setSession(tenantSession)
      store.getState().setInitialized(true)
    })

    let fillPostCalls = 0
    server.use(
      http.post('*/api/v1/tenant/ai/form-fill', () => {
        fillPostCalls += 1
        return HttpResponse.json({
          values: { title: '生成标题' },
          unresolved: [],
        })
      }),
    )

    const view = render(
      <QueryClientProvider client={queryClient}>
        <div>
          <ProSelect
            aria-label="测试选择器"
            value="csv"
            options={[
              { value: 'csv', label: 'CSV' },
              { value: 'xlsx', label: 'Excel' },
            ]}
            onChange={() => {}}
          />
          <ProRadioGroup
            aria-label="测试单选组"
            value="csv"
            options={[
              { value: 'csv', label: 'CSV' },
              { value: 'xlsx', label: 'Excel' },
            ]}
            onChange={() => {}}
          />
          <AiFill formKey="announcement.draft" currentValues={{}} sessionManager={sessionManager} onFill={() => {}} />
          <AiWritingAssist
            formKey="announcement.draft"
            current={{ title: '初稿', summary: '' }}
            sessionManager={sessionManager}
            onReplaceContent={() => {}}
            onInsertContent={() => {}}
          />
        </div>
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('ai-fill-trigger'))
    const fillTextarea = await screen.findByTestId('ai-fill-input')
    expect(fillTextarea.tagName.toLowerCase()).toBe('textarea')
    expect(fillTextarea.className).not.toContain('rounded-lg')

    fireEvent.change(fillTextarea, { target: { value: '生成一条重要公告' } })
    fireEvent.compositionStart(fillTextarea)
    fireEvent.keyDown(fillTextarea, { key: 'Enter', code: 'Enter', metaKey: true })
    expect(fillPostCalls).toBe(0)

    fireEvent.compositionEnd(fillTextarea)
    fireEvent.keyDown(fillTextarea, { key: 'Enter', code: 'Enter' })
    expect(fillPostCalls).toBe(0)

    fireEvent.keyDown(fillTextarea, { key: 'Enter', code: 'Enter', metaKey: true })
    await waitFor(() => {
      expect(fillPostCalls).toBe(1)
    })

    view.unmount()
    sessionManager.dispose()
  })
})
