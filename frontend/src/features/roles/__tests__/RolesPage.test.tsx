import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  FieldPolicyLevel,
  SessionType,
  TenantDataScopeType,
  type CreateRoleRequest,
  type CurrentSessionResponse,
  type RoleDetail,
  type RoleListItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { EmployeeRoleAssignmentsSection } from '@/features/roles/components/EmployeeRoleAssignmentsSection'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { openProSelectListbox, selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000300'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000302'
const ROLE_BUILTIN_ID = '00000000-0000-4000-8000-000000000501'
const ROLE_PARENT_ID = '00000000-0000-4000-8000-000000000502'
const ROLE_CHILD_ID = '00000000-0000-4000-8000-000000000503'

const SAMPLE_ROLES: RoleListItem[] = [
  {
    role_id: ROLE_BUILTIN_ID,
    code: 'tenant_admin',
    name: '租户管理员',
    builtin: true,
    parent_role: null,
    data_scope_type: TenantDataScopeType.all,
    permission_count: 14,
    assignment_count: 1,
    has_deprecated_permissions: false,
    updated_at: '2026-12-05T00:00:00Z',
  },
  {
    role_id: ROLE_PARENT_ID,
    code: 'dept_manager',
    name: '部门主管',
    builtin: false,
    parent_role: null,
    data_scope_type: TenantDataScopeType.department_and_below,
    permission_count: 4,
    assignment_count: 2,
    has_deprecated_permissions: true,
    updated_at: '2026-12-05T01:00:00Z',
  },
  {
    role_id: ROLE_CHILD_ID,
    code: 'sales_lead',
    name: '销售组长',
    builtin: false,
    parent_role: { role_id: ROLE_PARENT_ID, code: 'dept_manager', name: '部门主管' },
    data_scope_type: TenantDataScopeType.department,
    permission_count: 2,
    assignment_count: 0,
    has_deprecated_permissions: false,
    updated_at: '2026-12-05T02:00:00Z',
  },
]

function makeRoleDetail(item: RoleListItem): RoleDetail {
  return {
    ...item,
    description: `${item.name}说明`,
    permission_codes: ['user:employee:read'],
    data_scope: { type: item.data_scope_type },
    field_policies: [{ field_key: 'user.employee.phone', level: FieldPolicyLevel.mask }],
    version: 1,
  }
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

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'admin_alpha',
      display_name: '张管理员',
      email: 'admin@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '华东示范单位' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '张管理员',
      primary_department: { department_id: DEPT_ROOT_ID, name: '总公司' },
    },
    menus: [{ key: 'tenant.roles', title: '角色权限', path: '/system/roles' }],
    permissions,
  }
}

describe('RolesPage 与 EmployeeRoleAssignmentsSection', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    sessionStore.getState().reset()
  })

  afterAll(() => {
    server.close()
  })

  test('角色列表标红废弃权限行、内置角色只读无删除、上级角色排除自身与下级、指定部门数据范围切换及删除引用提示', async () => {
    const user = userEvent.setup()
    let submittedCreateBody: CreateRoleRequest | null = null

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(
          {
            access_token: 'tenant-tok',
            expires_in: 900,
            session_type: SessionType.tenant,
            session_version: 3,
            tenant_id: TENANT_ID,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(
          makeTenantSession([
            'role:role:read',
            'role:role:create',
            'role:role:update',
            'role:role:delete',
            'org:department:read',
          ]),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/roles', () =>
        HttpResponse.json({ items: SAMPLE_ROLES, total: 3, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/tenant/roles/permission-catalog', () =>
        HttpResponse.json(
          [
            {
              module: 'users',
              module_title: '用户管理',
              permissions: [{ code: 'user:employee:read', title: '查看员工' }],
            },
          ],
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/roles/field-catalog', () =>
        HttpResponse.json(
          [
            {
              field_key: 'user.employee.phone',
              title: '员工手机号',
              levels: [FieldPolicyLevel.plain, FieldPolicyLevel.mask, FieldPolicyLevel.hide],
            },
          ],
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/org/departments', () =>
        HttpResponse.json(
          {
            root: {
              department_id: DEPT_ROOT_ID,
              name: '总公司',
              sort_order: 0,
              dingtalk_dept_id: null,
              employee_count: 2,
              version: 1,
              children: [
                {
                  department_id: DEPT_SALES_ID,
                  name: '销售一部',
                  sort_order: 10,
                  dingtalk_dept_id: null,
                  employee_count: 3,
                  version: 1,
                  children: [],
                },
              ],
            },
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/roles/:roleId', ({ params }) => {
        const found = SAMPLE_ROLES.find((r) => r.role_id === params.roleId) ?? SAMPLE_ROLES[0]
        if (!found) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: 'not found', detail: null }, { status: 404 })
        }
        return HttpResponse.json(makeRoleDetail(found), { status: 200 })
      }),
      http.post('*/api/v1/tenant/roles', async ({ request }) => {
        const body = (await request.json()) as CreateRoleRequest
        submittedCreateBody = body
        const template = SAMPLE_ROLES[2] ?? SAMPLE_ROLES[0]
        if (!template) {
          throw new Error('缺少测试角色样例')
        }
        return HttpResponse.json(
          {
            ...makeRoleDetail(template),
            code: body.code,
            name: body.name,
            data_scope: body.data_scope,
          },
          { status: 201 },
        )
      }),
      http.delete('*/api/v1/tenant/roles/*', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_IN_USE,
            message: 'in use',
            detail: { references: { role_assignments: 2, child_roles: 1 } },
          },
          { status: 409 },
        ),
      ),
    )

    const manager = createSessionManager({
      store: sessionStore,
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(manager.apiRuntime)

    const router = createAppRouter({
      queryClient: manager.queryClient,
      sessionManager: manager,
      history: createMemoryHistory({ initialEntries: ['/system/roles'] }),
    })

    try {
      render(<RouterProvider router={router} />)

      const grid = await screen.findByRole('grid', { name: '角色列表' })

      // 1. 含已废弃权限码的角色整行标红并提示
      const deptMgrRow = within(grid).getByRole('row', { name: 'dept_manager' })
      expect(deptMgrRow).toHaveAttribute('data-row-tone', 'danger')
      expect(within(deptMgrRow).getByText('含已废弃权限码')).toBeInTheDocument()

      // 2. 内置租户管理员无删除按钮，打开后只读且无保存按钮
      const builtinRow = within(grid).getByRole('row', { name: 'tenant_admin' })
      expect(within(builtinRow).queryByRole('button', { name: '删除' })).not.toBeInTheDocument()
      await user.click(within(builtinRow).getByRole('button', { name: '查看' }))
      expect(await screen.findByText('系统内置角色只读')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '保存修改' })).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '关闭' }))

      // 3. 编辑「部门主管」时，上级角色下拉排除自身（dept_manager）与下级（sales_lead）
      await user.click(within(deptMgrRow).getByRole('button', { name: '编辑' }))
      const parentSelect = await screen.findByLabelText('上级继承角色')
      const parentListbox = await openProSelectListbox(user, parentSelect)
      const optionTexts = within(parentListbox)
        .getAllByRole('option')
        .map((o) => o.textContent)
      expect(optionTexts.some((t) => t.includes('dept_manager'))).toBe(false)
      expect(optionTexts.some((t) => t.includes('sales_lead'))).toBe(false)
      expect(optionTexts.some((t) => t.includes('tenant_admin'))).toBe(true)
      await user.keyboard('{Escape}')
      await user.click(screen.getByRole('button', { name: '取消' }))

      // 4. 新建角色：切到“指定部门”才出现部门树多选，切回“本部门”后隐藏且提交不携带 department_ids
      await user.click(screen.getByRole('button', { name: '新建角色' }))
      expect(screen.queryByRole('group', { name: '指定部门多选树' })).not.toBeInTheDocument()

      await user.click(await screen.findByRole('radio', { name: /指定部门/ }))
      const deptGroup = await screen.findByRole('group', { name: '指定部门多选树' })
      await user.click(within(deptGroup).getByRole('checkbox', { name: '销售一部' }))

      // 切走数据范围
      await user.click(screen.getByRole('radio', { name: /^本部门仅可访问/ }))
      expect(screen.queryByRole('group', { name: '指定部门多选树' })).not.toBeInTheDocument()

      await user.type(screen.getByLabelText(/角色编码/), 'auditor')
      await user.type(screen.getByLabelText(/角色名称/), '审计专员')
      await user.click(screen.getByRole('button', { name: '创建角色' }))

      await waitFor(() => {
        expect(submittedCreateBody).not.toBeNull()
      })
      const capturedCreate = submittedCreateBody as CreateRoleRequest | null
      expect(capturedCreate?.data_scope).toEqual({ type: 'department' })
      expect(capturedCreate?.data_scope.department_ids).toBeUndefined()

      // 5. 删除被引用角色显示引用计数
      await user.click(within(deptMgrRow).getByRole('button', { name: '删除' }))
      const delDialog = await screen.findByRole('alertdialog')
      await user.click(within(delDialog).getByRole('button', { name: '确认删除' }))
      expect(await within(delDialog).findByText('已分配成员记录')).toBeInTheDocument()
      expect(within(delDialog).getByText('继承该角色的下级角色')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('EmployeeRoleAssignmentsSection 覆盖新增、撤销与 APPROVAL_REQUIRED / LAST_TENANT_ADMIN / PERMISSION_DENIED 提示', async () => {
    const user = userEvent.setup()
    let createMode: 'approval' | 'denied' | 'ok' = 'approval'

    sessionStore.getState().reset()
    sessionStore.getState().setAccessToken('tenant-tok', 900)
    sessionStore.getState().setSession(makeTenantSession(['role:assignment:update']))

    const manager = createSessionManager({
      store: sessionStore,
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(manager.apiRuntime)

    server.use(
      http.get('*/api/v1/session/me', () =>
        HttpResponse.json(makeTenantSession(['role:assignment:update']), { status: 200 }),
      ),
      http.post('*/api/v1/tenant/roles/assignments', () => {
        if (createMode === 'approval') {
          return HttpResponse.json(
            { code: ErrorCode.APPROVAL_REQUIRED, message: 'approval', detail: null },
            { status: 403 },
          )
        }
        if (createMode === 'denied') {
          return HttpResponse.json(
            { code: ErrorCode.PERMISSION_DENIED, message: 'denied', detail: null },
            { status: 403 },
          )
        }
        return HttpResponse.json(
          {
            assignment_id: '00000000-0000-4000-8000-000000000702',
            employee_id: '00000000-0000-4000-8000-000000000201',
            role: { role_id: ROLE_PARENT_ID, code: 'dept_manager', name: '部门主管' },
            department: { department_id: DEPT_SALES_ID, name: '销售一部' },
            created_at: '2026-12-05T00:00:00Z',
          },
          { status: 201 },
        )
      }),
      http.delete('*/api/v1/tenant/roles/assignments/*', () =>
        HttpResponse.json({ code: ErrorCode.LAST_TENANT_ADMIN, message: 'last admin', detail: null }, { status: 409 }),
      ),
    )

    try {
      render(
        <QueryClientProvider client={manager.queryClient}>
          <EmployeeRoleAssignmentsSection
            employeeId="00000000-0000-4000-8000-000000000201"
            sessionManager={manager}
            assignments={[
              {
                assignment_id: '00000000-0000-4000-8000-000000000701',
                role: { role_id: ROLE_BUILTIN_ID, name: '租户管理员' },
                department: { department_id: DEPT_ROOT_ID, name: '总公司' },
              },
            ]}
            fallbackDepartments={[{ department_id: DEPT_SALES_ID, name: '销售一部', selectable: true }]}
            fallbackRoles={[
              { role_id: ROLE_BUILTIN_ID, code: 'tenant_admin', name: '租户管理员' },
              { role_id: ROLE_PARENT_ID, code: 'dept_manager', name: '部门主管' },
            ]}
          />
        </QueryClientProvider>,
      )

      expect(screen.getByText('部门域：总公司')).toBeInTheDocument()

      await selectProOption(user, screen.getByLabelText('选择生效部门域'), '销售一部')
      await selectProOption(user, screen.getByLabelText('选择授予角色'), /租户管理员/)
      await user.click(screen.getByRole('button', { name: '添加分配' }))
      expect(await screen.findByText('授予租户管理员需走高危审批')).toBeInTheDocument()

      createMode = 'denied'
      await user.click(screen.getByRole('button', { name: '添加分配' }))
      expect(await screen.findByText('无权限在该部门域分配或撤销此角色')).toBeInTheDocument()

      createMode = 'ok'
      await selectProOption(user, screen.getByLabelText('选择授予角色'), /部门主管/)
      await user.click(screen.getByRole('button', { name: '添加分配' }))
      expect(await screen.findByText(/已为员工授予「部门主管」/)).toBeInTheDocument()

      // 撤销最后一名租户管理员触发 LAST_TENANT_ADMIN 中文提示
      await user.click(screen.getByRole('button', { name: '撤销 租户管理员（总公司）' }))
      expect(await screen.findByText('不能移除或撤销本租户最后一名有效租户管理员')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })
})
