import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import type { ReactNode } from 'react'

import {
  DelegationDirection,
  FieldPolicyLevel,
  SessionType,
  TenantDataScopeType,
  type CurrentSessionResponse,
  type EmployeeGrantRulesResponse,
  type UserGroupDetail,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { INCOMPLETE_DATETIME_ERROR } from '@/components/common/ProDateTimePicker'
import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'
import { EmployeeGrantRulesTab } from '@/features/grants/components/EmployeeGrantRulesTab'
import { MyDelegationsPage } from '@/features/grants/components/MyDelegationsPage'
import { GroupDetailModal } from '@/features/groups/components/GroupDetailModal'
import { EmployeeRoleAssignmentsSection } from '@/features/roles/components/EmployeeRoleAssignmentsSection'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { clearProDateSegment, fillProDateTimePicker, selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000300'
const EMP_ID = '00000000-0000-4000-8000-000000000201'
const COLLEAGUE_ID = '00000000-0000-4000-8000-000000000202'
const ROLE_ID = '00000000-0000-4000-8000-000000000401'
const GROUP_ID = '00000000-0000-4000-8000-000000000501'

const VALID_DEPT_TREE = {
  root: {
    department_id: DEPT_ROOT_ID,
    name: '总部',
    sort_order: 0,
    dingtalk_dept_id: null,
    employee_count: 2,
    version: 1,
    children: [],
  },
}

const VALID_ROLE_LIST = {
  items: [
    {
      role_id: ROLE_ID,
      code: 'analyst',
      name: '数据分析师',
      builtin: false,
      parent_role: null,
      data_scope_type: TenantDataScopeType.department,
      permission_count: 1,
      assignment_count: 0,
      deny_rule_count: 0,
      has_deprecated_permissions: false,
      updated_at: '2026-12-01T00:00:00Z',
    },
  ],
  total: 1,
  page: 1,
  page_size: 200,
}

const VALID_COLLEAGUE_LIST = {
  items: [
    {
      employee_id: COLLEAGUE_ID,
      employee_no: 'EMP002',
      display_name: '李四',
      username: 'lisi',
      email: 'lisi@alpha.example.com',
      phone: '138****8002',
      phone_level: FieldPolicyLevel.mask,
      primary_department: { department_id: DEPT_ROOT_ID, name: '总部' },
      part_time_departments: [],
      position: '分析师',
      roles: [],
      member_status: 'active',
      last_login_at: null,
      allowed_actions: [],
    },
  ],
  total: 1,
  page: 1,
  page_size: 200,
}

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function createTenantTestEnv() {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  const session: CurrentSessionResponse = {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'tenant_admin',
      display_name: '租户管理员',
      email: 'admin@alpha.example.com',
    },
    tenant: { tenant_id: '00000000-0000-4000-8000-000000000101', code: 'alpha', name: '华东示范单位' },
    employee: {
      employee_id: EMP_ID,
      employee_no: 'EMP001',
      display_name: '租户管理员',
      primary_department: { department_id: DEPT_ROOT_ID, name: '总部' },
    },
    menus: [],
    permissions: [
      'org:department:read',
      'role:role:read',
      'user:employee:read',
      'group:group:read',
      'group:group:update',
      'role:assignment:update',
      'grant:rule:read',
      'grant:rule:update',
      'announcement:draft:edit',
      'announcement:item:publish',
    ],
  }
  sessionStore.getState().setAccessToken('test-access-token', 3600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: session.session_version,
    tenantId: session.tenant?.tenant_id ?? null,
  })
  sessionStore.getState().setSession(session)
  sessionStore.getState().setInitialized(true)
  setDefaultApiRuntime(manager.apiRuntime)
  return { manager, queryClient }
}

function renderWithRouter(node: ReactNode, queryClient: ReturnType<typeof createAppQueryClient>) {
  const rootRoute = createRootRoute({ component: () => node })
  const router = createRouter({
    routeTree: rootRoute,
    history: createMemoryHistory({ initialEntries: ['/'] }),
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
}

describe('5 处可选 ProDateTimePicker 不完整分段拦截守卫（INV-6）', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'bypass' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    sessionStore.getState().reset()
  })

  afterAll(() => {
    server.close()
  })

  test('1. EmployeeRoleAssignmentsSection：部分删除到期时间分段后阻断提交，清空后恢复', async () => {
    const user = userEvent.setup()
    let postCount = 0
    server.use(
      http.get('/api/v1/tenant/org/departments', () => HttpResponse.json(VALID_DEPT_TREE)),
      http.get('/api/v1/tenant/roles', () => HttpResponse.json(VALID_ROLE_LIST)),
      http.post('/api/v1/tenant/roles/assignments', () => {
        postCount += 1
        return HttpResponse.json({}, { status: 201 })
      }),
    )

    const { manager, queryClient } = createTenantTestEnv()
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <EmployeeRoleAssignmentsSection
            employeeId={EMP_ID}
            assignments={[]}
            sessionManager={manager}
            fallbackDepartments={[{ department_id: DEPT_ROOT_ID, name: '总部' }]}
            fallbackRoles={[{ role_id: ROLE_ID, code: 'analyst', name: '数据分析师' }]}
          />
        </QueryClientProvider>,
      )

      await selectProOption(user, screen.getByLabelText('选择生效部门域'), '总部')
      await selectProOption(user, screen.getByLabelText('选择授予角色'), /数据分析师/)

      const picker = screen.getByRole('group', { name: '可选到期时间' })
      await fillProDateTimePicker(user, picker, '2030-06-15T18:30')
      await clearProDateSegment(user, picker, 'month')

      await user.click(screen.getByRole('button', { name: '添加分配' }))
      expect(await screen.findAllByText(INCOMPLETE_DATETIME_ERROR)).not.toHaveLength(0)
      expect(postCount).toBe(0)

      await user.click(within(picker).getByRole('button', { name: '清空日期时间' }))
      await waitFor(() => {
        expect(screen.queryByText(INCOMPLETE_DATETIME_ERROR)).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('2. GroupDetailModal：部分删除组授权到期时间分段后阻断提交，补全后清除错误', async () => {
    const user = userEvent.setup()
    let postCount = 0
    const detail: UserGroupDetail = {
      group_id: GROUP_ID,
      code: 'ops_group',
      name: '运维组',
      description: '示例组',
      version: 1,
      member_count: 0,
      hidden_member_count: 0,
      role_assignment_count: 0,
      members: [],
      role_assignments: [],
      updated_at: '2026-12-01T00:00:00Z',
    }
    server.use(
      http.get('/api/v1/tenant/groups/:groupId', () => HttpResponse.json(detail)),
      http.get('/api/v1/tenant/org/departments', () => HttpResponse.json(VALID_DEPT_TREE)),
      http.get('/api/v1/tenant/roles', () => HttpResponse.json(VALID_ROLE_LIST)),
      http.get('/api/v1/tenant/users/employees', () => HttpResponse.json(VALID_COLLEAGUE_LIST)),
      http.post('/api/v1/tenant/groups/:groupId/role-assignments', () => {
        postCount += 1
        return HttpResponse.json({}, { status: 201 })
      }),
    )

    const { manager, queryClient } = createTenantTestEnv()
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <GroupDetailModal groupId={GROUP_ID} sessionManager={manager} onClose={() => {}} onChanged={() => {}} />
        </QueryClientProvider>,
      )

      const dialog = await screen.findByRole('dialog')
      await screen.findByText('运维组')
      await selectProOption(user, within(dialog).getByLabelText('选择组授权角色'), /数据分析师/)
      await selectProOption(user, within(dialog).getByLabelText('选择组授权生效部门域'), '总部')

      const picker = within(dialog).getByRole('group', { name: '可选到期时间' })
      await fillProDateTimePicker(user, picker, '2030-06-15T18:30')
      await clearProDateSegment(user, picker, 'day')

      await user.click(within(dialog).getByRole('button', { name: '添加组授权' }))
      expect(await within(dialog).findAllByText(INCOMPLETE_DATETIME_ERROR)).not.toHaveLength(0)
      expect(postCount).toBe(0)

      await fillProDateTimePicker(user, picker, '2030-06-15T18:30')
      await waitFor(() => {
        expect(within(dialog).queryByText(INCOMPLETE_DATETIME_ERROR)).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('3. EmployeeGrantRulesTab：部分删除直接授权到期时间分段后阻断提交，清空后清除错误', async () => {
    const user = userEvent.setup()
    let postCount = 0
    const rulesResp: EmployeeGrantRulesResponse = {
      direct_grants: [],
      deny_rules: [],
    }
    server.use(
      http.get('/api/v1/tenant/employees/:empId/grant-rules', () => HttpResponse.json(rulesResp)),
      http.get('/api/v1/tenant/org/departments', () => HttpResponse.json(VALID_DEPT_TREE)),
      http.get('/api/v1/tenant/roles/permission-catalog', () =>
        HttpResponse.json([
          {
            module: 'users',
            module_title: '用户管理',
            permissions: [{ code: 'user:employee:read', title: '查看员工' }],
          },
        ]),
      ),
      http.get('/api/v1/tenant/roles/field-catalog', () => HttpResponse.json([])),
      http.post('/api/v1/tenant/grants/direct', () => {
        postCount += 1
        return HttpResponse.json({}, { status: 201 })
      }),
    )

    const { manager, queryClient } = createTenantTestEnv()
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <EmployeeGrantRulesTab employeeId={EMP_ID} sessionManager={manager} />
        </QueryClientProvider>,
      )

      await screen.findByText('该员工当前没有例外直接授权')
      await selectProOption(user, screen.getByLabelText('直接授权部门域'), '总部')
      await selectProOption(user, screen.getByLabelText('直接授权权限码'), /查看员工/)

      const picker = screen.getByRole('group', { name: '可选到期时间' })
      await fillProDateTimePicker(user, picker, '2030-06-15T18:30')
      await clearProDateSegment(user, picker, 'month')

      await user.click(screen.getByRole('button', { name: '添加直接授权' }))
      expect(await screen.findAllByText(INCOMPLETE_DATETIME_ERROR)).not.toHaveLength(0)
      expect(postCount).toBe(0)

      await user.click(within(picker).getByRole('button', { name: '清空日期时间' }))
      await waitFor(() => {
        expect(screen.queryByText(INCOMPLETE_DATETIME_ERROR)).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('4. AnnouncementEditorPage：部分删除定时发布时间分段后阻断保存草稿，清空后清除错误', async () => {
    const user = userEvent.setup()
    let draftPostCount = 0
    server.use(
      http.post('/api/v1/tenant/announcements', () => {
        draftPostCount += 1
        return HttpResponse.json({}, { status: 200 })
      }),
    )

    const { manager, queryClient } = createTenantTestEnv()
    try {
      renderWithRouter(<AnnouncementEditorPage workspace="tenant" mode="new" sessionManager={manager} />, queryClient)

      const titleInput = await screen.findByLabelText('公告标题')
      await user.type(titleInput, '系统维护通知')

      const scheduledPicker = screen.getByRole('group', { name: '定时发布时间' })
      await fillProDateTimePicker(user, scheduledPicker, '2030-06-15T18:30')
      await clearProDateSegment(user, scheduledPicker, 'month')

      await user.click(screen.getByRole('button', { name: '保存草稿' }))
      expect(await screen.findAllByText(INCOMPLETE_DATETIME_ERROR)).not.toHaveLength(0)
      expect(draftPostCount).toBe(0)

      await user.click(within(scheduledPicker).getByRole('button', { name: '清空日期时间' }))
      await waitFor(() => {
        expect(screen.queryByText(INCOMPLETE_DATETIME_ERROR)).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('5. MyDelegationsPage：部分删除可选开始时间分段后阻断提交，清空后清除错误', async () => {
    const user = userEvent.setup()
    let createPostCount = 0
    server.use(
      http.get('/api/v1/tenant/me/delegations', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }),
      ),
      http.get('/api/v1/tenant/me/delegations/delegatable', () =>
        HttpResponse.json([
          {
            module: 'users',
            module_title: '用户管理',
            permissions: [
              {
                code: 'user:employee:read',
                title: '查看员工',
                departments: [{ department_id: DEPT_ROOT_ID, name: '总部' }],
              },
            ],
          },
        ]),
      ),
      http.get('/api/v1/tenant/users/employees', () => HttpResponse.json(VALID_COLLEAGUE_LIST)),
      http.post('/api/v1/tenant/me/delegations', () => {
        createPostCount += 1
        return HttpResponse.json({}, { status: 201 })
      }),
    )

    const { manager, queryClient } = createTenantTestEnv()
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <MyDelegationsPage
            search={{ direction: DelegationDirection.outgoing, page: 1, page_size: 20 }}
            onSearchChange={() => {}}
            sessionManager={manager}
          />
        </QueryClientProvider>,
      )

      await user.click(await screen.findByRole('button', { name: '发起委托' }))
      const dialog = await screen.findByRole('dialog')

      await selectProOption(user, await within(dialog).findByLabelText('选择被委托人'), /李四/)
      await user.click(await within(dialog).findByText('查看员工'))
      await user.type(within(dialog).getByLabelText(/委托原因/), '出差期间代为处理')

      const startsPicker = within(dialog).getByRole('group', { name: '开始时间（选填，留空立即生效）' })
      await fillProDateTimePicker(user, startsPicker, '2030-06-15T18:30')
      await clearProDateSegment(user, startsPicker, 'month')

      await user.click(within(dialog).getByRole('button', { name: '确认发起委托' }))
      expect(await within(dialog).findByText(INCOMPLETE_DATETIME_ERROR)).toBeInTheDocument()
      expect(createPostCount).toBe(0)

      await user.click(within(startsPicker).getByRole('button', { name: '清空日期时间' }))
      await waitFor(() => {
        expect(within(dialog).queryByText(INCOMPLETE_DATETIME_ERROR)).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })
})
