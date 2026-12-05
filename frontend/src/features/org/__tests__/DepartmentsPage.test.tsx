import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { ErrorCode, SessionType, type CurrentSessionResponse, type DepartmentTreeNode } from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000300'
const DEPT_EAST_ID = '00000000-0000-4000-8000-000000000301'
const DEPT_SALES1_ID = '00000000-0000-4000-8000-000000000302'
const DEPT_FIN_ID = '00000000-0000-4000-8000-000000000304'

const SAMPLE_TREE: DepartmentTreeNode = {
  department_id: DEPT_ROOT_ID,
  name: '总公司',
  sort_order: 0,
  dingtalk_dept_id: null,
  employee_count: 1,
  version: 1,
  children: [
    {
      department_id: DEPT_EAST_ID,
      name: '华东大区',
      sort_order: 10,
      dingtalk_dept_id: 'dt-east',
      employee_count: 2,
      version: 2,
      children: [
        {
          department_id: DEPT_SALES1_ID,
          name: '销售一部',
          sort_order: 10,
          dingtalk_dept_id: null,
          employee_count: 3,
          version: 1,
          children: [],
        },
      ],
    },
    {
      department_id: DEPT_FIN_ID,
      name: '财务部',
      sort_order: 20,
      dingtalk_dept_id: null,
      employee_count: 1,
      version: 1,
      children: [],
    },
  ],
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
    menus: [{ key: 'tenant.org.departments', title: '部门管理', path: '/system/departments' }],
    permissions,
  }
}

function createOrgApp(permissions: string[]) {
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
    http.get('*/api/v1/session/me', () => HttpResponse.json(makeTenantSession(permissions), { status: 200 })),
    http.get('*/api/v1/tenant/org/departments', () => HttpResponse.json({ root: SAMPLE_TREE }, { status: 200 })),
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
    history: createMemoryHistory({ initialEntries: ['/system/departments'] }),
  })

  return { manager, router }
}

describe('DepartmentsPage 租户部门树管理', () => {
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

  test('根部门不可移动与删除；移动子部门时自身与下级节点不可选；删除非空部门展示全部引用计数；版本冲突刷新树', async () => {
    const user = userEvent.setup()
    let movedParentId: string | null = null

    const { manager, router } = createOrgApp([
      'org:department:read',
      'org:department:create',
      'org:department:update',
      'org:department:delete',
    ])

    server.use(
      http.post('*/api/v1/tenant/org/departments/*/move', async ({ request }) => {
        const body = (await request.json()) as { new_parent_id: string; version: number }
        movedParentId = body.new_parent_id
        return HttpResponse.json(
          {
            department_id: DEPT_EAST_ID,
            name: '华东大区',
            sort_order: 10,
            dingtalk_dept_id: 'dt-east',
            employee_count: 2,
            version: 3,
          },
          { status: 200 },
        )
      }),
      http.delete('*/api/v1/tenant/org/departments/*', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_IN_USE,
            message: '部门仍被引用',
            detail: {
              references: {
                child_departments: 1,
                primary_employees: 2,
                part_time_employees: 1,
                role_assignments: 3,
                deny_rules: 1,
                role_scope_departments: 2,
              },
            },
          },
          { status: 409 },
        ),
      ),
      http.put('*/api/v1/tenant/org/departments/*', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: 'version conflict',
            detail: null,
          },
          { status: 409 },
        ),
      ),
    )

    try {
      render(<RouterProvider router={router} />)

      const tree = await screen.findByRole('tree', { name: '部门树' })
      expect(within(tree).getByText('总公司')).toBeInTheDocument()
      expect(within(tree).getByText('华东大区')).toBeInTheDocument()

      // 默认选中根部门：不渲染移动与删除按钮
      expect(screen.queryByRole('button', { name: '移动' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '删除' })).not.toBeInTheDocument()

      // 选中「华东大区」：可移动与删除
      await user.click(within(tree).getByRole('button', { name: /^华东大区/ }))
      await user.click(screen.getByRole('button', { name: '移动' }))

      const listbox = await screen.findByRole('listbox', { name: '选择新上级部门' })
      const eastOption = within(listbox).getByRole('option', { name: /华东大区/ })
      const salesOption = within(listbox).getByRole('option', { name: /销售一部/ })
      const finOption = within(listbox).getByRole('option', { name: /财务部/ })

      // 自身（华东大区）与下级（销售一部）均禁用不可选
      expect(eastOption).toBeDisabled()
      expect(salesOption).toBeDisabled()
      expect(finOption).not.toBeDisabled()

      await user.click(finOption)
      await user.click(screen.getByRole('button', { name: '确认移动' }))
      await waitFor(() => {
        expect(movedParentId).toBe(DEPT_FIN_ID)
      })

      // 删除非空部门：OBJECT_IN_USE 列出各项引用数量
      await user.click(screen.getByRole('button', { name: '删除' }))
      const deleteDialog = await screen.findByRole('alertdialog')
      await user.click(within(deleteDialog).getByRole('button', { name: '确认删除' }))

      expect(await within(deleteDialog).findByText('无法删除该部门')).toBeInTheDocument()
      expect(within(deleteDialog).getByText('直接下级部门')).toBeInTheDocument()
      expect(within(deleteDialog).getByText('主部门员工')).toBeInTheDocument()
      expect(within(deleteDialog).getByText('部门域角色分配')).toBeInTheDocument()
      expect(within(deleteDialog).getByText('角色指定数据范围引用')).toBeInTheDocument()
      await user.click(within(deleteDialog).getByRole('button', { name: '取消' }))

      // 编辑触发 OBJECT_VERSION_CONFLICT：关闭抽屉并提示已刷新最新部门树
      await user.click(screen.getByRole('button', { name: '编辑' }))
      await user.click(await screen.findByRole('button', { name: '保存修改' }))
      expect(await screen.findByText(/部门数据已被其他管理员修改/)).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })
})
