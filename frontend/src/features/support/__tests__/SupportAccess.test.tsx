import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  SessionType,
  SupportAccessStatus,
  SupportMaxFieldLevel,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { isTenantPathAuthorized } from '@/features/session/components/TenantLayout'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, resolveTenantUnavailableMessage } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ADMIN_ID = '00000000-0000-4000-8000-000000000001'
const GRANT_ID = '00000000-0000-4000-8000-000000000901'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000201'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeTenantAdminSession(permissions: string[], withSupport = false): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 5,
    password_change_required: false,
    can_enter_platform: withSupport,
    account: {
      account_id: ADMIN_ID,
      username: withSupport ? 'platform_admin' : 'tenant_admin',
      display_name: withSupport ? '平台排障员' : '张明',
      email: 'admin@example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: withSupport
      ? null
      : {
          employee_id: '00000000-0000-4000-8000-000000000301',
          employee_no: 'EMP001',
          display_name: '张明',
          primary_department: { department_id: DEPT_ROOT_ID, name: '阿尔法集团' },
        },
    support: withSupport
      ? {
          grant_id: GRANT_ID,
          expires_at: new Date(Date.now() + 600_000).toISOString(),
          tenant_name: '阿尔法集团',
          grantor_display_name: '张明',
        }
      : null,
    menus: [
      { key: 'tenant.users.employees', title: '用户管理', path: '/system/users' },
      ...(withSupport ? [] : [{ key: 'tenant.support', title: '排障授权', path: '/system/support-access' }]),
    ],
    permissions,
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
  manager.setNavigator((path) => {
    void router.navigate({ href: path })
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, router }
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

describe('S3B-P4 平台排障限时授权与排障模式横幅', () => {
  test('租户排障授权页表单校验、GRANT_EXCEEDS_OPERATOR 呈现与撤销', async () => {
    const user = userEvent.setup()
    let status: SupportAccessStatus = SupportAccessStatus.active

    server.use(
      http.get('/api/v1/session/me', () =>
        HttpResponse.json(
          makeTenantAdminSession(['support:access:read', 'support:access:manage', 'org:department:read']),
        ),
      ),
      http.get('/api/v1/tenant/support-access', () =>
        HttpResponse.json({
          items: [
            {
              grant_id: GRANT_ID,
              platform_admin: { account_id: ADMIN_ID, username: 'admin', display_name: '平台管理员' },
              grantor: { employee_id: '00000000-0000-4000-8000-000000000301', display_name: '张明' },
              permission_codes: [{ code: 'user:employee:read', title: '查看员工' }],
              departments: [{ department_id: DEPT_ROOT_ID, name: '阿尔法集团' }],
              max_field_level: SupportMaxFieldLevel.mask,
              created_at: '2026-12-05T10:00:00Z',
              expires_at: '2026-12-07T10:00:00Z',
              status,
              reason: '排查数据权限异常',
              last_used_at: null,
            },
          ],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get('/api/v1/tenant/support-access/candidates', () =>
        HttpResponse.json(responseExamples.listSupportAccessCandidates['200']),
      ),
      http.get('/api/v1/tenant/roles/permission-catalog', () =>
        HttpResponse.json([
          {
            module: 'users',
            module_title: '员工管理',
            permissions: [
              { code: 'user:employee:read', title: '查看员工' },
              { code: 'user:employee:edit', title: '编辑员工' },
            ],
          },
          {
            module: 'roles',
            module_title: '角色管理',
            permissions: [{ code: 'role:role:read', title: '查看角色' }],
          },
        ]),
      ),
      http.get('/api/v1/tenant/org/departments', () =>
        HttpResponse.json({
          root: {
            department_id: DEPT_ROOT_ID,
            name: '阿尔法集团',
            sort_order: 0,
            dingtalk_dept_id: null,
            employee_count: 5,
            version: 1,
            children: [],
          },
        }),
      ),
      http.post('/api/v1/tenant/support-access', () =>
        HttpResponse.json(
          {
            code: ErrorCode.GRANT_EXCEEDS_OPERATOR,
            message: '超出您本人的授权范围',
            detail: { permission_code: 'user:employee:read', department_id: DEPT_ROOT_ID },
          },
          { status: 403 },
        ),
      ),
      http.post(`/api/v1/tenant/support-access/${GRANT_ID}/revoke`, () => {
        status = SupportAccessStatus.revoked
        return HttpResponse.json({
          ...(responseExamples.revokeSupportAccessGrant['200'] as Record<string, unknown>),
          status: SupportAccessStatus.revoked,
        })
      }),
    )

    renderAtPath(
      '/system/support-access',
      makeTenantAdminSession(['support:access:read', 'support:access:manage', 'org:department:read']),
    )

    expect(await screen.findByText('平台排障限时授权')).toBeInTheDocument()

    // 打开新建抽屉并验证仅显示非授权管理类 :read 权限码
    await user.click(screen.getByRole('button', { name: '发起排障授权' }))
    const drawer = await screen.findByRole('dialog')
    expect(await within(drawer).findByText('查看员工')).toBeInTheDocument()
    expect(within(drawer).queryByText('编辑员工')).not.toBeInTheDocument()
    expect(within(drawer).queryByText('查看角色')).not.toBeInTheDocument()

    // 直接提交触发前端必填校验
    await user.click(within(drawer).getByRole('button', { name: '确认授权' }))
    expect(await within(drawer).findByText('请选择被授权的平台管理员')).toBeInTheDocument()

    // 填完后提交，收到 GRANT_EXCEEDS_OPERATOR 显示权限中文名与部门名
    await selectProOption(user, within(drawer).getByLabelText('被授权平台管理员'), /平台管理员/)
    await user.click(within(drawer).getByText('查看员工'))
    await user.type(within(drawer).getByLabelText(/授权原因/), '协助排查问题')
    await user.click(within(drawer).getByRole('button', { name: '确认授权' }))
    expect((await within(drawer).findAllByText(/超出您本人的授权范围.*查看员工.*阿尔法集团/)).length).toBeGreaterThan(0)

    // 关闭抽屉并撤销已有授权
    await user.click(within(drawer).getByRole('button', { name: '取消' }))
    await user.click(screen.getByRole('button', { name: '撤销' }))
    await user.click(await screen.findByRole('button', { name: '确认撤销' }))
    expect(await screen.findByText(/已撤销平台管理员/)).toBeInTheDocument()
  })

  test('排障模式全局横幅展示倒计时与退出排障；support_access_ended 统一回选择页并提示', async () => {
    const user = userEvent.setup()
    const supportSession = makeTenantAdminSession(['user:employee:read'], true)

    let exitedToPlatform = false
    const platformToken = responseExamples.enterPlatform['200']
    const platformSession: CurrentSessionResponse = {
      ...supportSession,
      session_type: SessionType.platform,
      session_version: platformToken.session_version,
      tenant: null,
      employee: null,
      support: null,
      menus: [],
      permissions: ['platform:tenant:read'],
    }

    server.use(
      http.post('*/api/v1/session/platform', () => {
        exitedToPlatform = true
        return HttpResponse.json(platformToken)
      }),
      http.get('*/api/v1/session/me', () => HttpResponse.json(exitedToPlatform ? platformSession : supportSession)),
      http.get('/api/v1/session/my-tenants', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100 })),
      http.get('/api/v1/platform/support-access', () => HttpResponse.json({ items: [] })),
      http.get('/api/v1/tenant/users/employees', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }),
      ),
      http.get('/api/v1/tenant/users/filter-options', () => HttpResponse.json({ departments: [], roles: [] })),
    )

    const { manager } = renderAtPath('/system/users', supportSession)

    const banner = await screen.findByTestId('support-session-banner')
    expect(banner).toHaveTextContent('排障模式 · 只读')
    expect(banner).toHaveTextContent('目标租户：阿尔法集团')
    expect(banner).toHaveTextContent('授权人：张明')
    expect(screen.getByTestId('support-session-countdown')).toHaveTextContent(/剩余/)

    // 验证路由权限：排障会话直达 /me/delegations 或无权限 S3B 路由均被拦截
    expect(isTenantPathAuthorized('/me/delegations', ['user:employee:read'], { isSupportSession: true })).toBe(false)
    expect(isTenantPathAuthorized('/system/approvals', ['user:employee:read'], { isSupportSession: true })).toBe(false)
    expect(isTenantPathAuthorized('/system/groups', ['user:employee:read'], { isSupportSession: true })).toBe(false)

    // 验证 support_access_ended 映射文案与触发跳转
    expect(resolveTenantUnavailableMessage({ reason: 'support_access_ended' })).toBe('排障授权已结束，请重新选择工作区')

    // 点击退出排障后具备平台管理员资格的账号直接调用 enterPlatformWorkspace 真正退出排障并进入平台工作区
    await user.click(screen.getByTestId('exit-support-session-btn'))
    await waitFor(() => {
      expect(screen.queryByTestId('support-session-banner')).not.toBeInTheDocument()
      expect(screen.getAllByText('平台管理').length).toBeGreaterThan(0)
    })

    // 触发 TENANT_UNAVAILABLE(support_access_ended) 跳回选择工作区页并显示提示
    await manager.apiRuntime.onTenantUnavailable?.(
      {
        code: ErrorCode.TENANT_UNAVAILABLE,
        detail: { reason: 'support_access_ended' },
        response: {
          code: ErrorCode.TENANT_UNAVAILABLE,
          message: '排障授权已结束',
          detail: { reason: 'support_access_ended' },
        },
      } as never,
      null,
    )
    expect(await screen.findByRole('heading', { name: '选择工作区' })).toBeInTheDocument()
    expect(await screen.findByText('排障授权已结束，请重新选择工作区')).toBeInTheDocument()
  })
})
