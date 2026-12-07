import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  EmployeeAllowedAction,
  ErrorCode,
  ExportJobStatus,
  ExportScope,
  FieldPolicyLevel,
  SessionType,
  TenantMembershipStatus,
  type CreateEmployeeRequest,
  type CurrentSessionResponse,
  type EmployeeDetail,
  type EmployeeListItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { openProSelectListbox, selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000300'
const DEPT_SALES1_ID = '00000000-0000-4000-8000-000000000302'
const DEPT_FIN_ID = '00000000-0000-4000-8000-000000000304'
const ROLE_MGR_ID = '00000000-0000-4000-8000-000000000502'

const EMP_R1_ID = '00000000-0000-4000-8000-000000000801'
const EMP_R2_ID = '00000000-0000-4000-8000-000000000802'
const EMP_R3_ID = '00000000-0000-4000-8000-000000000803'

const ROW_R1_BASE: EmployeeListItem = {
  employee_id: EMP_R1_ID,
  employee_no: 'R1',
  display_name: '员工甲',
  username: 'emp_r1',
  email: 'r1@alpha.example.com',
  phone: '13800000001',
  phone_level: FieldPolicyLevel.plain,
  primary_department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
  part_time_departments: [{ department_id: DEPT_FIN_ID, name: '财务部' }],
  position: '客户代表',
  roles: [{ role_id: ROLE_MGR_ID, name: '部门主管' }],
  member_status: TenantMembershipStatus.active,
  last_login_at: '2026-12-05T00:00:00Z',
  allowed_actions: [EmployeeAllowedAction.edit, EmployeeAllowedAction.transfer, EmployeeAllowedAction.update_status],
}

const MIXED_ROWS: EmployeeListItem[] = [
  ROW_R1_BASE,
  {
    employee_id: EMP_R2_ID,
    employee_no: 'R2',
    display_name: '员工乙',
    username: 'emp_r2',
    email: 'r2@alpha.example.com',
    phone: '138****0002',
    phone_level: FieldPolicyLevel.mask,
    primary_department: { department_id: DEPT_FIN_ID, name: '财务部' },
    part_time_departments: [],
    position: '会计',
    roles: [],
    member_status: TenantMembershipStatus.active,
    last_login_at: null,
    allowed_actions: [EmployeeAllowedAction.edit],
  },
  {
    employee_id: EMP_R3_ID,
    employee_no: 'R3',
    display_name: '员工丙',
    username: 'emp_r3',
    email: 'r3@alpha.example.com',
    phone: null,
    phone_level: FieldPolicyLevel.hide,
    primary_department: { department_id: DEPT_ROOT_ID, name: '总公司' },
    part_time_departments: [],
    position: null,
    roles: [],
    member_status: TenantMembershipStatus.disabled,
    last_login_at: null,
    allowed_actions: [],
  },
]

function makeDetail(item: EmployeeListItem): EmployeeDetail {
  return {
    ...item,
    role_assignments: [
      {
        assignment_id: '00000000-0000-4000-8000-000000000701',
        role: { role_id: ROLE_MGR_ID, name: '部门主管' },
        department: item.primary_department,
      },
    ],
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
      account_id: '00000000-0000-4000-8000-000000000011',
      username: 'zhangming',
      display_name: '张明',
      email: 'zhangming@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '华东示范单位' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000299',
      employee_no: 'EMP099',
      display_name: '张明',
      primary_department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
    },
    menus: [{ key: 'tenant.users.employees', title: '用户管理', path: '/system/users' }],
    permissions,
  }
}

describe('UsersPage 租户受限员工列表、详情、写操作与导出接入', () => {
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

  test('同页同时渲染 plain / mask（带已脱敏 Chip）/ hide（—）三种手机号级别；筛选与 URL 同步；行按钮按 allowed_actions 显隐；详情支持 NOT_FOUND 刷新', async () => {
    const user = userEvent.setup()
    const capturedQueries: string[] = []
    let detailShould404 = false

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
        HttpResponse.json(makeTenantSession(['user:employee:read']), { status: 200 }),
      ),
      http.get('*/api/v1/tenant/users/employees', ({ request }) => {
        capturedQueries.push(new URL(request.url).search)
        return HttpResponse.json({ items: MIXED_ROWS, total: 3, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.get('*/api/v1/tenant/users/filter-options', () =>
        HttpResponse.json(
          {
            departments: [
              {
                department_id: DEPT_ROOT_ID,
                name: '总公司',
                selectable: false,
                children: [
                  { department_id: DEPT_SALES1_ID, name: '销售一部', selectable: true, children: [] },
                  { department_id: DEPT_FIN_ID, name: '财务部', selectable: true, children: [] },
                ],
              },
            ],
            roles: [{ role_id: ROLE_MGR_ID, name: '部门主管' }],
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/users/employees/:employeeId', ({ params }) => {
        if (detailShould404) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: 'not found', detail: null }, { status: 404 })
        }
        const matched = MIXED_ROWS.find((item) => item.employee_id === params.employeeId) ?? ROW_R1_BASE
        return HttpResponse.json(makeDetail(matched), { status: 200 })
      }),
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
      history: createMemoryHistory({ initialEntries: ['/system/users'] }),
    })

    try {
      render(<RouterProvider router={router} />)

      const grid = await screen.findByRole('grid', { name: '员工列表' })

      // 无 create / export 权限时，工具栏不渲染新建与导出按钮
      expect(screen.queryByRole('button', { name: '新建员工' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '导出' })).not.toBeInTheDocument()

      // 同一页三种手机号可见级别同时出现
      const rowR1 = within(grid).getByRole('row', { name: 'R1' })
      const rowR2 = within(grid).getByRole('row', { name: 'R2' })
      const rowR3 = within(grid).getByRole('row', { name: 'R3' })

      expect(within(rowR1).getByText('13800000001')).toBeInTheDocument()
      expect(within(rowR1).queryByText('已脱敏')).not.toBeInTheDocument()

      expect(within(rowR2).getByText('138****0002')).toBeInTheDocument()
      expect(within(rowR2).getByText('已脱敏')).toBeInTheDocument()

      expect(rowR3.querySelector('[data-phone-level="hide"]')).toHaveTextContent('—')

      // 行按钮严格按每行 allowed_actions 显隐
      expect(within(rowR1).getByRole('button', { name: '编辑' })).toBeInTheDocument()
      expect(within(rowR1).getByRole('button', { name: '调岗' })).toBeInTheDocument()
      expect(within(rowR1).getByRole('button', { name: '停用' })).toBeInTheDocument()

      expect(within(rowR2).getByRole('button', { name: '编辑' })).toBeInTheDocument()
      expect(within(rowR2).queryByRole('button', { name: '调岗' })).not.toBeInTheDocument()

      expect(within(rowR3).queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
      expect(within(rowR3).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()

      // 部门筛选：selectable=false 的「总公司」禁用；选「销售一部」并关闭“含下级”后 URL 与请求参数同步
      const deptSelect = screen.getByLabelText('归属部门')
      const deptListbox = await openProSelectListbox(user, deptSelect)
      const rootOpt = within(deptListbox).getByRole('option', { name: '总公司' })
      expect(rootOpt).toHaveAttribute('aria-disabled', 'true')

      await user.click(within(deptListbox).getByRole('option', { name: /销售一部/ }))
      await user.click(screen.getByRole('switch', { name: '含下级' }))
      await user.click(screen.getByRole('button', { name: '查询' }))

      await waitFor(() => {
        expect(router.state.location.searchStr).toContain(`department_id=${DEPT_SALES1_ID}`)
        expect(router.state.location.searchStr).toContain('include_descendants=false')
      })
      expect(capturedQueries.at(-1)).toContain('include_descendants=false')

      // 详情抽屉展示生效部门域；NOT_FOUND 时提示并刷新
      const updatedGrid = await screen.findByRole('grid', { name: '员工列表' })
      await user.click(
        within(within(updatedGrid).getByRole('row', { name: 'R1' })).getByRole('button', { name: '详情' }),
      )
      expect(await screen.findByText('部门域：销售一部')).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '关闭' }))

      detailShould404 = true
      await user.click(
        within(within(updatedGrid).getByRole('row', { name: 'R2' })).getByRole('button', { name: '详情' }),
      )
      expect(await screen.findByText(/目标员工不存在或已不在您的可见数据范围内/)).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('新建员工一次性展示初始密码且关闭即销毁、无明文权禁用手机号编辑、调岗预览联动默认勾选、停用确认提示与导出接入', async () => {
    const user = userEvent.setup()
    let createdPayload: CreateEmployeeRequest | null = null
    let transferredRevokeFlag: boolean | null = null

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
            'user:employee:read',
            'user:employee:create',
            'user:employee:edit',
            'user:employee:update_status',
            'user:employee:export',
          ]),
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/users/employees', () =>
        HttpResponse.json({ items: MIXED_ROWS, total: 3, page: 1, page_size: 20 }, { status: 200 }),
      ),
      http.get('*/api/v1/tenant/users/filter-options', () =>
        HttpResponse.json(
          {
            departments: [
              { department_id: DEPT_SALES1_ID, name: '销售一部', selectable: true, children: [] },
              { department_id: DEPT_FIN_ID, name: '财务部', selectable: true, children: [] },
            ],
            roles: [{ role_id: ROLE_MGR_ID, name: '部门主管' }],
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/tenant/users/employees/:employeeId', ({ params }) => {
        const matched = MIXED_ROWS.find((item) => item.employee_id === params.employeeId) ?? ROW_R1_BASE
        return HttpResponse.json(makeDetail(matched), { status: 200 })
      }),
      http.post('*/api/v1/tenant/users/employees', async ({ request }) => {
        createdPayload = (await request.json()) as CreateEmployeeRequest
        return HttpResponse.json(
          {
            ...makeDetail(ROW_R1_BASE),
            employee_no: createdPayload.employee_no,
            display_name: createdPayload.display_name,
            username: 'new_emp_user',
            initial_password: 'OneTime#Pass99',
          },
          { status: 201 },
        )
      }),
      http.post('*/api/v1/tenant/users/employees/*/transfer/preview', () =>
        HttpResponse.json(
          {
            roles_to_revoke: [
              {
                assignment_id: '00000000-0000-4000-8000-000000000701',
                role: { role_id: ROLE_MGR_ID, name: '部门主管' },
                department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
              },
            ],
            revoke_by_default: false,
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/tenant/users/employees/*/transfer', async ({ request }) => {
        const body = (await request.json()) as { to_department_id: string; revoke_old_roles: boolean }
        transferredRevokeFlag = body.revoke_old_roles
        return HttpResponse.json(
          {
            ...makeDetail(ROW_R1_BASE),
            primary_department: { department_id: DEPT_FIN_ID, name: '财务部' },
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/tenant/users/exports', () =>
        HttpResponse.json(
          {
            export_id: '00000000-0000-4000-8000-000000000999',
            scope: ExportScope.all_filtered,
            status: ExportJobStatus.ready,
            row_count: 3,
            file_name: '员工列表.xlsx',
            created_at: '2026-12-05T00:00:00Z',
            finished_at: '2026-12-05T00:00:01Z',
          },
          { status: 201 },
        ),
      ),
      http.get(
        '*/api/v1/tenant/users/exports/*/file',
        () =>
          new HttpResponse(new Uint8Array([80, 75, 3, 4]), {
            status: 200,
            headers: {
              'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
              'Content-Disposition': "attachment; filename*=UTF-8''%E5%91%98%E5%B7%A5%E5%88%97%E8%A1%A8.xlsx",
            },
          }),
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
      history: createMemoryHistory({ initialEntries: ['/system/users'] }),
    })

    try {
      render(<RouterProvider router={router} />)
      const grid = await screen.findByRole('grid', { name: '员工列表' })

      // 1. 新建员工（新建账号模式）：一次性展示初始密码，关闭后密码彻底从 DOM 消失
      await user.click(screen.getByRole('button', { name: '新建员工' }))
      await user.type(await screen.findByLabelText(/新建登录用户名/), 'new_emp_user')
      await user.type(screen.getByLabelText(/账号邮箱/), 'new@alpha.example.com')
      await user.type(screen.getByLabelText(/^工号/), 'R9')
      await user.type(screen.getByLabelText(/^姓名/), '新同事')
      await selectProOption(user, screen.getByLabelText(/^主部门/), '销售一部')
      await user.click(screen.getByRole('button', { name: '创建员工' }))

      expect(await screen.findByTestId('employee-initial-password-value')).toHaveTextContent('OneTime#Pass99')
      await user.click(screen.getByRole('button', { name: '我已保存，关闭' }))
      expect(screen.queryByText('OneTime#Pass99')).not.toBeInTheDocument()

      // 2. 编辑 phone_level=mask 的员工 R2：手机号输入框禁用
      const rowR2 = within(grid).getByRole('row', { name: 'R2' })
      await user.click(within(rowR2).getByRole('button', { name: '编辑' }))
      const phoneInput = await screen.findByLabelText('手机号')
      expect(phoneInput).toBeDisabled()
      await user.click(screen.getByRole('button', { name: '取消' }))

      // 3. 调岗：选择目标主部门后调用 previewEmployeeTransfer，列出将被影响的角色并采用 revoke_by_default=false
      const rowR1 = within(grid).getByRole('row', { name: 'R1' })
      await user.click(within(rowR1).getByRole('button', { name: '调岗' }))
      await selectProOption(user, await screen.findByLabelText('调入目标主部门'), '财务部')
      expect(await screen.findByText('部门主管（销售一部）')).toBeInTheDocument()
      const revokeCheckbox = screen.getByRole('checkbox', { name: /回收原部门角色/ })
      expect(revokeCheckbox).not.toBeChecked()
      await user.click(screen.getByRole('button', { name: '确认调岗' }))
      await waitFor(() => {
        expect(transferredRevokeFlag).toBe(false)
      })

      // 4. 停用确认对话框明确声明仅影响本租户
      await user.click(within(rowR1).getByRole('button', { name: '停用' }))
      const disableDialog = await screen.findByRole('alertdialog')
      expect(
        within(disableDialog).getByText('此操作仅影响本租户，不影响其平台账号与其他单位身份。'),
      ).toBeInTheDocument()
      await user.click(within(disableDialog).getByRole('button', { name: '取消' }))

      // 5. 导出接入：点击工具栏“导出”完成同步导出下载闭环
      await user.click(screen.getByRole('button', { name: '导出' }))
      await user.click(await screen.findByRole('button', { name: '确认导出' }))
      expect(await screen.findByText('导出成功，已开始下载')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })
})
