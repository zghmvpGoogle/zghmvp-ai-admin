import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  LoginNextStep,
  SessionType,
  type CurrentSessionResponse,
  type MyProfileResponse,
  type MySessionListResponse,
  type UpdateMyProfileRequest,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { parseUserAgentSummary } from '@/features/profile/utils/user-agent'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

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

function makeTenantProfileFixture(): MyProfileResponse {
  return {
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'zhang_ming',
      display_name: '张明',
      email: 'zm@alpha.example.com',
      last_login_at: '2026-12-05T08:00:00Z',
      password_changed_at: '2026-12-01T08:00:00Z',
      created_at: '2026-11-01T08:00:00Z',
      is_platform_admin: false,
    },
    workspace: {
      session_type: SessionType.tenant,
      tenant: { code: 'alpha', name: '开发租户 Alpha' },
    },
    employee: {
      employee_no: 'EMP101',
      display_name: '张明',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000301', name: '销售一部' },
      part_time_departments: [{ department_id: '00000000-0000-4000-8000-000000000302', name: '销售二部' }],
      position: '高级经理',
      phone: '13800138000',
      role_assignments: [
        {
          role_id: '00000000-0000-4000-8000-000000000501',
          role_name: '部门主管',
          department_id: '00000000-0000-4000-8000-000000000301',
          department_name: '销售一部',
        },
      ],
    },
  }
}

function makeSessionsFixture(): MySessionListResponse {
  return {
    items: [
      {
        session_id: '00000000-0000-4000-8000-000000000901',
        session_type: SessionType.tenant,
        tenant_name: '开发租户 Alpha',
        user_agent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0.0.0 Safari/537.36',
        client_ip: '127.0.0.1',
        created_at: '2026-12-05T08:00:00Z',
        last_refreshed_at: '2026-12-05T08:15:00Z',
        idle_expires_at: '2026-12-05T16:15:00Z',
        is_current: true,
      },
      {
        session_id: '00000000-0000-4000-8000-000000000902',
        session_type: SessionType.platform,
        tenant_name: null,
        user_agent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edg/131.0.0.0',
        client_ip: '10.0.0.8',
        created_at: '2026-12-05T07:00:00Z',
        last_refreshed_at: '2026-12-05T07:30:00Z',
        idle_expires_at: '2026-12-05T15:30:00Z',
        is_current: false,
      },
    ],
    total: 2,
    page: 1,
    page_size: 20,
  }
}

function mountProfileApp(initialPath: string) {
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
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, router }
}

describe('ProfilePage 个人中心与设备管理', () => {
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

  test('User-Agent 摘要解析覆盖常见浏览器与系统', () => {
    expect(parseUserAgentSummary('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0 Safari/537.36')).toBe(
      'Chrome · macOS',
    )
    expect(parseUserAgentSummary('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edg/131.0')).toBe('Edge · Windows')
    expect(parseUserAgentSummary('')).toBe('未知设备')
  })

  test('租户工作区展示只读员工资料与本人明文手机号、改邮箱校验当前密码、修改密码提示与下线其他会话', async () => {
    const user = userEvent.setup()
    let profile = makeTenantProfileFixture()
    let sessions = makeSessionsFixture()
    let revokedSessionId: string | null = null
    let revokeOthersCalled = 0
    let sessionVersion = 3

    const makeSession = (): CurrentSessionResponse => ({
      session_type: SessionType.tenant,
      session_version: sessionVersion,
      password_change_required: false,
      can_enter_platform: false,
      account: {
        account_id: profile.account.account_id,
        username: profile.account.username,
        display_name: profile.account.display_name,
        email: profile.account.email,
      },
      tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
      employee: {
        employee_id: '00000000-0000-4000-8000-000000000201',
        employee_no: 'EMP101',
        display_name: '张明',
        primary_department: { department_id: '00000000-0000-4000-8000-000000000301', name: '销售一部' },
      },
      menus: [{ key: 'tenant.settings', title: '系统参数', path: '/system/settings' }],
      permissions: ['setting:config:read'],
      display: { watermark: { enabled: false, text: '张明 zhang_ming' } },
    })

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tok-tenant',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: sessionVersion,
            tenant_id: TENANT_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(makeSession(), { status: 200 })),
      http.get('*/api/v1/profile/me', () => HttpResponse.json(profile, { status: 200 })),
      http.put('*/api/v1/profile/me', async ({ request }) => {
        const body = (await request.json()) as UpdateMyProfileRequest
        if (body.email === 'taken@alpha.example.com') {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '该邮箱不可用',
              detail: {
                fields: [{ loc: ['body', 'email'], code: 'email_unavailable', message: '该邮箱不可用' }],
              },
            },
            { status: 422 },
          )
        }
        profile = {
          ...profile,
          account: { ...profile.account, display_name: body.display_name, email: body.email },
        }
        return HttpResponse.json(profile, { status: 200 })
      }),
      http.get('*/api/v1/profile/sessions', () => HttpResponse.json(sessions, { status: 200 })),
      http.post('*/api/v1/profile/sessions/:sessionId/revoke', ({ params }) => {
        revokedSessionId = String(params.sessionId)
        sessions = {
          ...sessions,
          items: sessions.items.filter((item) => item.session_id !== revokedSessionId),
          total: 1,
        }
        return new HttpResponse(null, { status: 204 })
      }),
      http.post('*/api/v1/profile/sessions/revoke-others', () => {
        revokeOthersCalled += 1
        sessions = {
          ...sessions,
          items: sessions.items.filter((item) => item.is_current),
          total: 1,
        }
        return HttpResponse.json({ revoked_count: 1 }, { status: 200 })
      }),
      http.post('*/api/v1/session/password', () => {
        sessionVersion += 1
        return HttpResponse.json(
          {
            access_token: 'tok-tenant-v4',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: sessionVersion,
            tenant_id: TENANT_ID,
            next_step: LoginNextStep.tenant_selection,
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountProfileApp('/profile')
    try {
      // 员工资料卡片展示本人明文手机号与只读提示
      const empCard = await screen.findByTestId('profile-employee-card')
      expect(within(empCard).getByText('13800138000')).toBeInTheDocument()
      expect(within(empCard).getByText(/由租户管理员维护/)).toBeInTheDocument()
      expect(within(empCard).getByText('部门主管 · 销售一部')).toBeInTheDocument()

      // 会话列表：当前行标出“当前设备”且无“下线”按钮，非当前行有“下线”
      const sessionGrid = screen.getByRole('grid', { name: '登录设备列表' })
      expect(within(sessionGrid).getByText('Chrome · macOS')).toBeInTheDocument()
      expect(within(sessionGrid).getByText('当前设备')).toBeInTheDocument()
      expect(within(sessionGrid).getByText('Edge · Windows')).toBeInTheDocument()
      const revokeLinks = within(sessionGrid).getAllByRole('button', { name: '下线' })
      expect(revokeLinks).toHaveLength(1)
      const firstRevokeButton = revokeLinks[0]
      if (!firstRevokeButton) {
        throw new Error('缺少可点击的下线按钮')
      }

      // 下线指定设备
      await user.click(firstRevokeButton)
      await waitFor(() => {
        expect(revokedSessionId).toBe('00000000-0000-4000-8000-000000000902')
        expect(screen.getByTestId('profile-feedback')).toHaveTextContent('已下线该登录设备')
      })

      // 编辑资料：修改邮箱时才出现当前密码框，邮箱冲突错误落到邮箱字段
      await user.click(screen.getByRole('button', { name: '编辑资料' }))
      const drawer = await screen.findByRole('dialog')
      expect(within(drawer).queryByPlaceholderText('请输入当前密码')).not.toBeInTheDocument()
      const emailInput = within(drawer).getByPlaceholderText('请输入登录邮箱')
      await user.clear(emailInput)
      await user.type(emailInput, 'taken@alpha.example.com')
      const pwdInput = await within(drawer).findByPlaceholderText('请输入当前密码')
      await user.type(pwdInput, 'OldPass!2026')
      await user.click(within(drawer).getByRole('button', { name: '保存修改' }))
      await waitFor(() => {
        expect(within(drawer).getByText('该邮箱不可用')).toBeInTheDocument()
      })

      // 改为可用邮箱并保存成功
      await user.clear(emailInput)
      await user.type(emailInput, 'zm.new@alpha.example.com')
      await user.click(within(drawer).getByRole('button', { name: '保存修改' }))
      await waitFor(() => {
        expect(screen.getByTestId('profile-account-card')).toHaveTextContent('zm.new@alpha.example.com')
      })

      // 打开修改密码弹窗并修改成功 -> 展示“已退出其他设备上的登录”且不掉线
      await user.click(screen.getByRole('button', { name: '修改密码' }))
      const pwdModal = await screen.findByRole('dialog')
      await user.type(within(pwdModal).getByPlaceholderText('请输入当前密码'), 'OldPass!2026')
      await user.type(within(pwdModal).getByPlaceholderText('请输入新密码'), 'NewPass!2026#A')
      await user.type(within(pwdModal).getByPlaceholderText('请再次输入新密码'), 'NewPass!2026#A')
      await user.click(within(pwdModal).getByRole('button', { name: '确认修改密码' }))

      await waitFor(() => {
        expect(screen.getByTestId('profile-feedback')).toHaveTextContent('已退出其他设备上的登录')
      })
      expect(revokeOthersCalled).toBe(0)
    } finally {
      manager.dispose()
    }
  })

  test('平台工作区个人中心不展示员工资料卡片，支持从顶栏头像菜单进入个人中心与下线其他全部设备', async () => {
    const user = userEvent.setup()
    let revokeOthersCalled = 0
    const platformProfile: MyProfileResponse = {
      account: {
        account_id: '00000000-0000-4000-8000-000000000001',
        username: 'admin',
        display_name: '平台管理员',
        email: 'admin@example.com',
        last_login_at: '2026-12-05T08:00:00Z',
        password_changed_at: '2026-12-01T08:00:00Z',
        created_at: '2026-11-01T08:00:00Z',
        is_platform_admin: true,
      },
      workspace: { session_type: SessionType.platform, tenant: null },
      employee: null,
    }
    let sessions = makeSessionsFixture()

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          {
            session_type: SessionType.platform,
            session_version: 2,
            password_change_required: false,
            can_enter_platform: true,
            account: {
              account_id: '00000000-0000-4000-8000-000000000001',
              username: 'admin',
              display_name: '平台管理员',
              email: 'admin@example.com',
            },
            menus: [{ key: 'platform.admins', title: '平台管理员', path: '/platform/admins' }],
            permissions: ['platform:admin:read'],
            display: { watermark: { enabled: false, text: '平台管理员 admin' } },
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/platform/admins', () =>
        HttpResponse.json(responseExamples.listPlatformAdmins['200'], { status: 200 }),
      ),
      http.get('*/api/v1/profile/me', () => HttpResponse.json(platformProfile, { status: 200 })),
      http.get('*/api/v1/profile/sessions', () => HttpResponse.json(sessions, { status: 200 })),
      http.post('*/api/v1/profile/sessions/revoke-others', () => {
        revokeOthersCalled += 1
        sessions = { ...sessions, items: sessions.items.filter((s) => s.is_current), total: 1 }
        return HttpResponse.json({ revoked_count: 1 }, { status: 200 })
      }),
    )

    const { manager, router } = mountProfileApp('/platform/admins')
    try {
      const accountTrigger = await screen.findByTestId('platform-current-account')
      await user.click(accountTrigger)
      const menuItem = await screen.findByRole('menuitem', { name: '个人中心' })
      await user.click(menuItem)

      await waitFor(() => {
        expect(router.state.location.pathname).toBe('/platform/profile')
      })
      await screen.findByTestId('profile-account-card')
      expect(screen.queryByTestId('profile-employee-card')).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '下线其他全部设备' }))
      const confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认下线全部' }))

      await waitFor(() => {
        expect(revokeOthersCalled).toBe(1)
        expect(screen.getByTestId('profile-feedback')).toHaveTextContent('已下线其他 1 台登录设备')
      })
    } finally {
      manager.dispose()
    }
  })

  test('排障会话下个人中心隐藏编辑资料按钮并展示排障只读标识且不展示员工资料卡片', async () => {
    const supportProfile: MyProfileResponse = {
      account: {
        account_id: '00000000-0000-4000-8000-000000000001',
        username: 'ops_admin',
        display_name: '运维排障员',
        email: 'ops@example.com',
        last_login_at: '2026-12-05T08:00:00Z',
        password_changed_at: '2026-12-01T08:00:00Z',
        created_at: '2026-11-01T08:00:00Z',
        is_platform_admin: true,
      },
      workspace: {
        session_type: SessionType.tenant,
        tenant: { code: 'alpha', name: '开发租户 Alpha' },
      },
      employee: null,
    }

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tok-support',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 2,
            tenant_id: TENANT_ID,
            support_grant_id: '00000000-0000-4000-8000-000000000777',
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json<CurrentSessionResponse>(
          {
            session_type: SessionType.tenant,
            session_version: 2,
            password_change_required: false,
            can_enter_platform: true,
            account: {
              account_id: supportProfile.account.account_id,
              username: supportProfile.account.username,
              display_name: supportProfile.account.display_name,
              email: supportProfile.account.email,
            },
            tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
            employee: null,
            support: {
              grant_id: '00000000-0000-4000-8000-000000000777',
              tenant_name: '开发租户 Alpha',
              expires_at: '2026-12-08T12:00:00Z',
              grantor_display_name: '张明',
            },
            menus: [{ key: 'tenant.users.employees', title: '用户管理', path: '/system/users' }],
            permissions: ['user:employee:read'],
            display: { watermark: { enabled: true, text: '运维排障员 ops_admin' } },
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/profile/me', () => HttpResponse.json(supportProfile, { status: 200 })),
      http.get('*/api/v1/profile/sessions', () => HttpResponse.json(makeSessionsFixture(), { status: 200 })),
    )

    const { manager } = mountProfileApp('/profile')
    try {
      const accountCard = await screen.findByTestId('profile-account-card')
      expect(within(accountCard).getByText('排障只读')).toBeInTheDocument()
      expect(within(accountCard).queryByRole('button', { name: '编辑资料' })).not.toBeInTheDocument()
      expect(screen.queryByTestId('profile-employee-card')).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })
})
