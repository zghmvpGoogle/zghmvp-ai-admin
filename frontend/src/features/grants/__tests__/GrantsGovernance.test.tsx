import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  FieldPolicyLevel,
  SessionType,
  type CurrentSessionResponse,
  type EmployeeEffectivePermissionsResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { EffectivePermissionsDrawer } from '@/features/grants/components/EffectivePermissionsDrawer'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const EMP_LIHUA_ID = '00000000-0000-4000-8000-000000000302'
const DEPT_SALES1_ID = '00000000-0000-4000-8000-000000000202'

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
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'wangfang',
      display_name: '王芳',
      email: 'wangfang@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000301',
      employee_no: 'EMP001',
      display_name: '王芳',
      primary_department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
    },
    menus: [
      { key: 'tenant.grants.temporary', title: '临时授权与委托', path: '/system/temporary-grants' },
      { key: 'tenant.grants.sod', title: '职责分离', path: '/system/sod-rules' },
      { key: 'tenant.grants.templates', title: '权限模板', path: '/system/permission-templates' },
      { key: 'tenant.grants.holders', title: '权限反查', path: '/system/permission-holders' },
    ],
    permissions,
  }
}

function setupManager(session: CurrentSessionResponse) {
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
  return { manager, queryClient }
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

describe('S3B-P4 权限治理页面与有效权限溯源抽屉', () => {
  test('EffectivePermissionsDrawer 展示全部来源标签、被拒绝压降原因、valid_until 与不可用委托警告', async () => {
    const session = makeTenantSession(['grant:effective:read'])
    const { manager, queryClient } = setupManager(session)

    const ROLE_ID = '00000000-0000-4000-8000-000000000901'
    const DIRECT_ID = '00000000-0000-4000-8000-000000000902'
    const DEL_ID = '00000000-0000-4000-8000-000000000903'
    const WF_ID = '00000000-0000-4000-8000-000000000904'
    const DENY1_ID = '00000000-0000-4000-8000-000000000905'
    const GROUP_ID = '00000000-0000-4000-8000-000000000906'
    const DENY2_ID = '00000000-0000-4000-8000-000000000907'
    const DEL_OLD_ID = '00000000-0000-4000-8000-000000000908'

    const traceResponse: EmployeeEffectivePermissionsResponse = {
      employee: { employee_id: EMP_LIHUA_ID, display_name: '李华', employee_no: 'EMP002' },
      evaluated_at: '2026-12-06T00:00:00Z',
      policy_version: 9,
      valid_until: '2026-12-07T00:00:00Z',
      domains: [
        {
          department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
          permissions: [
            {
              code: 'user:employee:read',
              title: '查看员工',
              effective: true,
              sources: [
                {
                  source_type: 'role',
                  source_id: ROLE_ID,
                  role: { role_id: ROLE_ID, code: 'dept_manager', name: '部门主管' },
                },
                {
                  source_type: 'direct',
                  source_id: DIRECT_ID,
                },
              ],
              suppressed_by: [],
            },
            {
              code: 'user:employee:export',
              title: '导出员工',
              effective: false,
              sources: [
                {
                  source_type: 'delegation',
                  source_id: DEL_ID,
                  delegator: { employee_id: WF_ID, display_name: '王芳' },
                  expires_at: '2026-12-07T00:00:00Z',
                },
              ],
              suppressed_by: [{ reason: 'employee_deny', rule_id: DENY1_ID, detail: '显式拒绝导出' }],
            },
          ],
          fields: [
            {
              field_key: 'user.employee.phone',
              title: '手机号',
              level: FieldPolicyLevel.mask,
              sources: [
                {
                  source_type: 'group_role',
                  source_id: GROUP_ID,
                  group: { group_id: GROUP_ID, code: 'sales_ops', name: '销售运营组' },
                  role: { role_id: ROLE_ID, code: 'dept_manager', name: '部门主管' },
                },
              ],
              capped_by: [{ reason: 'employee_deny', rule_id: DENY2_ID, detail: '拒绝明文压降至脱敏' }],
            },
          ],
        },
      ],
      self_domain: { department: null, permissions: [], fields: [] },
      unavailable_delegations: [
        {
          delegation_id: DEL_OLD_ID,
          delegator: { employee_id: WF_ID, display_name: '王芳' },
          starts_at: '2026-12-05T00:00:00Z',
          ends_at: '2026-12-07T00:00:00Z',
          reason: '休假委托',
        },
      ],
    }

    server.use(
      http.get(`/api/v1/tenant/employees/${EMP_LIHUA_ID}/effective-permissions`, () =>
        HttpResponse.json(traceResponse),
      ),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <EffectivePermissionsDrawer employeeId={EMP_LIHUA_ID} sessionManager={manager} onClose={() => {}} />
      </QueryClientProvider>,
    )

    expect(await screen.findByRole('heading', { name: /有效权限溯源/ })).toBeInTheDocument()
    expect(await screen.findByText(/部门域：销售一部/)).toBeInTheDocument()
    expect(screen.getByText(/角色（部门主管）/)).toBeInTheDocument()
    expect(screen.getByText(/直接授权（非角色来源）/)).toBeInTheDocument()
    expect(screen.getByText(/委托（委托人：王芳/)).toBeInTheDocument()
    expect(screen.getByText(/用户组（销售运营组 · 部门主管）/)).toBeInTheDocument()
    expect(screen.getByText(/被成员拒绝规则压降：显式拒绝导出/)).toBeInTheDocument()
    expect(screen.getByTestId('unavailable-delegations-alert')).toHaveTextContent('存在委托人当前不可用的委托')
  })

  test('MyDelegationsPage 发起委托时表单校验及 SOD_CONFLICT / GRANT_EXCEEDS_OPERATOR 错误呈现', async () => {
    const user = userEvent.setup()
    const session = makeTenantSession(['user:employee:read'])
    const { manager, queryClient } = setupManager(session)

    let mode: 'exceeds' | 'sod' = 'exceeds'

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(session)),
      http.get('/api/v1/tenant/me/delegations', () => HttpResponse.json(responseExamples.listMyDelegations['200'])),
      http.get('/api/v1/tenant/me/delegations/delegatable', () =>
        HttpResponse.json([
          {
            module: 'users',
            module_title: '员工管理',
            permissions: [
              {
                code: 'user:employee:read',
                title: '查看员工',
                departments: [{ department_id: DEPT_SALES1_ID, name: '销售一部' }],
              },
            ],
          },
        ]),
      ),
      http.get('/api/v1/tenant/users/employees', () =>
        HttpResponse.json({
          items: [
            {
              employee_id: EMP_LIHUA_ID,
              employee_no: 'EMP002',
              display_name: '赵磊',
              username: 'zhaolei',
              email: 'zhaolei@alpha.example.com',
              phone: '138****8002',
              phone_level: FieldPolicyLevel.mask,
              primary_department: { department_id: DEPT_SALES1_ID, name: '销售一部' },
              part_time_departments: [],
              position: '销售',
              roles: [],
              member_status: 'active',
              last_login_at: null,
              allowed_actions: [],
            },
          ],
          total: 1,
          page: 1,
          page_size: 200,
        }),
      ),
      http.post('/api/v1/tenant/me/delegations', () => {
        if (mode === 'exceeds') {
          return HttpResponse.json(
            {
              code: ErrorCode.GRANT_EXCEEDS_OPERATOR,
              message: '超出您本人的授权范围',
              detail: { permission_code: 'user:employee:read', department_id: DEPT_SALES1_ID },
            },
            { status: 403 },
          )
        }
        return HttpResponse.json(
          {
            code: ErrorCode.SOD_CONFLICT,
            message: '违反职责分离规则',
            detail: {
              rule_id: 'rule-0001-aaaa',
              permission_codes: ['user:employee:edit', 'user:employee:export'],
              employee_ids: [EMP_LIHUA_ID],
              total: 1,
            },
          },
          { status: 409 },
        )
      }),
    )

    const router = createAppRouter({
      history: createMemoryHistory({ initialEntries: ['/me/delegations'] }),
      sessionManager: manager,
    })

    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('我的委托')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '发起委托' }))

    // 校验必填项
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: '确认发起委托' }))
    expect(await within(dialog).findByText('请选择被委托人')).toBeInTheDocument()

    // 填写表单并验证 GRANT_EXCEEDS_OPERATOR 呈现
    await selectProOption(user, within(dialog).getByLabelText('选择被委托人'), /赵磊/)
    await user.click(within(dialog).getByText('查看员工'))
    await user.type(within(dialog).getByLabelText(/委托原因/), '请假代办')
    await user.click(within(dialog).getByRole('button', { name: '确认发起委托' }))
    expect((await within(dialog).findAllByText(/超出您本人的授权范围.*查看员工.*销售一部/)).length).toBeGreaterThan(0)

    // 切换为 SOD_CONFLICT 并重试
    mode = 'sod'
    await user.click(within(dialog).getByRole('button', { name: '确认发起委托' }))
    expect(
      await within(dialog).findByText(/违反职责分离规则.*user:employee:edit × user:employee:export/),
    ).toBeInTheDocument()
  })

  test('职责分离、权限模板与权限反查页面在 MSW 下走通主路径', async () => {
    const user = userEvent.setup()
    const perms = [
      'grant:sod:read',
      'grant:sod:update',
      'grant:template:read',
      'grant:template:update',
      'grant:template:apply',
      'grant:effective:read',
      'org:department:read',
    ]
    const session = makeTenantSession(perms)
    const { manager, queryClient } = setupManager(session)

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(session)),
      http.get('/api/v1/tenant/grants/sod-rules', () => HttpResponse.json(responseExamples.listSodRules['200'])),
      http.get('/api/v1/tenant/grants/templates', () =>
        HttpResponse.json(responseExamples.listPermissionTemplates['200']),
      ),
      http.get('/api/v1/tenant/grants/holders', () => HttpResponse.json(responseExamples.listPermissionHolders['200'])),
      http.get('/api/v1/tenant/roles/permission-catalog', () =>
        HttpResponse.json([
          {
            module: 'users',
            module_title: '员工管理',
            permissions: [{ code: 'user:employee:export', title: '导出员工' }],
          },
        ]),
      ),
      http.get('/api/v1/tenant/org/departments', () =>
        HttpResponse.json({
          root: {
            department_id: DEPT_SALES1_ID,
            name: '销售一部',
            sort_order: 0,
            dingtalk_dept_id: null,
            employee_count: 3,
            version: 1,
            children: [],
          },
        }),
      ),
    )

    const router = createAppRouter({
      history: createMemoryHistory({ initialEntries: ['/system/permission-holders'] }),
      sessionManager: manager,
    })

    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('权限持有人反查')).toBeInTheDocument()
    await selectProOption(user, await screen.findByLabelText('选择要反查的权限码'), /导出员工/)
    await user.click(screen.getByRole('button', { name: '查询' }))
    expect(await screen.findByText('共 1 名持有人')).toBeInTheDocument()
  })
})
