import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { ErrorCode, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const GROUP_ID = '00000000-0000-4000-8000-000000000501'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeSession(permissions: string[]): CurrentSessionResponse {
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
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000201', name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.groups', title: '用户组', path: '/system/groups' }],
    permissions,
  }
}

function renderGroupsPage(permissions: string[]) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeSession(permissions)
  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)

  const router = createAppRouter({
    history: createMemoryHistory({ initialEntries: ['/system/groups'] }),
    sessionManager: manager,
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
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

describe('S3B-P4 GroupsPage 用户组管理', () => {
  test('列表加载、详情抽屉查看成员与组授权、删除被模板引用时提示引用数量', async () => {
    const user = userEvent.setup()
    const perms = [
      'group:group:read',
      'group:group:create',
      'group:group:update',
      'group:group:delete',
      'role:assignment:update',
    ]

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(perms))),
      http.get('/api/v1/tenant/groups', () => HttpResponse.json(responseExamples.listUserGroups['200'])),
      http.get(`/api/v1/tenant/groups/${GROUP_ID}`, () => HttpResponse.json(responseExamples.getUserGroup['200'])),
      http.delete(`/api/v1/tenant/groups/${GROUP_ID}`, () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_IN_USE,
            message: '用户组被权限模板引用',
            detail: { template_count: 2 },
          },
          { status: 409 },
        ),
      ),
    )

    renderGroupsPage(perms)

    expect(await screen.findByText('华东销售运营组')).toBeInTheDocument()

    // 打开详情抽屉验证成员与组角色授权
    await user.click(screen.getByRole('button', { name: '成员与授权' }))
    expect(await screen.findByText('用户组详情与授权')).toBeInTheDocument()
    expect(await screen.findByText('部门经理')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '关闭' }))

    // 删除被模板引用的用户组
    await user.click(screen.getByRole('button', { name: '删除' }))
    await user.click(await screen.findByRole('button', { name: '确认删除' }))
    expect(await screen.findByText(/仍被 2 个权限模板引用/)).toBeInTheDocument()
  })

  test('无 group:group:read 权限直达 /system/groups 显示无权限访问', async () => {
    server.use(http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(['user:employee:read']))))
    renderGroupsPage(['user:employee:read'])
    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()
  })
})
