import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  ServiceAccountKeyStatus,
  ServiceAccountStatus,
  SessionType,
  type CurrentSessionResponse,
  type ServiceAccountDetail,
  type ServiceAccountListItem,
  type ServiceAccountOptionsResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { INCOMPLETE_DATETIME_ERROR } from '@/components/common/ProDateTimePicker'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000201'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000202'
const ROLE_ANALYST_ID = '00000000-0000-4000-8000-000000000401'
const SA_ID = '00000000-0000-4000-8000-000000000601'
const SA_EMP_ID = '00000000-0000-4000-8000-000000000602'
const KEY_ID = '00000000-0000-4000-8000-000000000701'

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
      primary_department: { department_id: DEPT_ROOT_ID, name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.service_accounts', title: '服务账号', path: '/system/service-accounts' }],
    permissions,
  }
}

const SAMPLE_OPTIONS: ServiceAccountOptionsResponse = {
  departments: [
    {
      department_id: DEPT_ROOT_ID,
      name: '阿尔法集团',
      selectable: true,
      children: [
        {
          department_id: DEPT_SALES_ID,
          name: '华东大区',
          selectable: true,
          children: [],
        },
      ],
    },
  ],
  roles: [
    {
      role_id: ROLE_ANALYST_ID,
      code: 'bi_reader',
      name: '报表只读角色',
      data_scope_type: 'department_and_below',
    },
  ],
}

function makeServiceAccountItem(overrides?: Partial<ServiceAccountListItem>): ServiceAccountListItem {
  return {
    id: SA_ID,
    employee_id: SA_EMP_ID,
    code: 'bi_sync',
    name: 'BI 数据同步服务',
    description: '每小时同步脱敏报表',
    primary_department_id: DEPT_SALES_ID,
    primary_department_name: '华东大区',
    status: ServiceAccountStatus.enabled,
    version: 1,
    role_count: 1,
    active_key_count: 1,
    last_used_at: '2026-12-08T01:00:00Z',
    role_assignments: [
      {
        assignment_id: '00000000-0000-4000-8000-000000000801',
        role_id: ROLE_ANALYST_ID,
        role_code: 'bi_reader',
        role_name: '报表只读角色',
        department_id: DEPT_SALES_ID,
        department_name: '华东大区',
      },
    ],
    created_at: '2026-12-01T08:00:00Z',
    updated_at: '2026-12-02T09:30:00Z',
    ...overrides,
  }
}

function makeServiceAccountDetail(overrides?: Partial<ServiceAccountDetail>): ServiceAccountDetail {
  return {
    ...makeServiceAccountItem(),
    keys: [
      {
        id: KEY_ID,
        name: '生产调度密钥',
        key_prefix: 'zghk_alpha.AbCd',
        allowed_cidrs: ['10.0.0.0/24'],
        expires_at: '2027-01-01T00:00:00Z',
        status: ServiceAccountKeyStatus.active,
        expired: false,
        last_used_at: '2026-12-08T01:00:00Z',
        last_used_ip: '10.0.0.18',
        revoked_at: null,
        created_at: '2026-12-01T08:05:00Z',
      },
    ],
    ...overrides,
  }
}

function renderServiceAccountsPage(permissions: string[]) {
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
    queryClient,
    history: createMemoryHistory({ initialEntries: ['/system/service-accounts'] }),
    sessionManager: manager,
  })

  const view = render(<RouterProvider router={router} />)

  return { view, queryClient, manager }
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

describe('V2-Pack 2 ServiceAccountsPage 服务账号与 API 密钥管理', () => {
  const FULL_PERMS = [
    'system:service_account:read',
    'system:service_account:create',
    'system:service_account:update',
    'system:service_account:key_manage',
  ]

  test('新建服务账号、签发一次性 API 密钥（零残留验证、禁止 Esc 关闭）、确认关闭后明文彻底清空', async () => {
    const user = userEvent.setup()
    const issuedRawKey = 'zghk_alpha.OneTimeSecretTokenValueForVitest012345678'
    let createdPayload: Record<string, unknown> | null = null
    let issueKeyPayload: Record<string, unknown> | null = null

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(FULL_PERMS))),
      http.get('/api/v1/tenant/service-accounts/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('/api/v1/tenant/service-accounts', () =>
        HttpResponse.json({
          items: [makeServiceAccountItem()],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('/api/v1/tenant/service-accounts', async ({ request }) => {
        createdPayload = (await request.json()) as Record<string, unknown>
        return HttpResponse.json(
          makeServiceAccountDetail({
            code: String(createdPayload.code),
            name: String(createdPayload.name),
            active_key_count: 0,
            keys: [],
          }),
          { status: 201 },
        )
      }),
      http.get(`/api/v1/tenant/service-accounts/${SA_ID}`, () => HttpResponse.json(makeServiceAccountDetail())),
      http.post(`/api/v1/tenant/service-accounts/${SA_ID}/keys`, async ({ request }) => {
        issueKeyPayload = (await request.json()) as Record<string, unknown>
        return HttpResponse.json(
          {
            key: {
              id: '00000000-0000-4000-8000-000000000799',
              name: String(issueKeyPayload.name),
              key_prefix: 'zghk_alpha.OneT',
              allowed_cidrs: issueKeyPayload.allowed_cidrs ?? [],
              expires_at: issueKeyPayload.expires_at ?? null,
              status: ServiceAccountKeyStatus.active,
              expired: false,
              last_used_at: null,
              last_used_ip: null,
              revoked_at: null,
              created_at: '2026-12-08T10:00:00Z',
            },
            raw_key: issuedRawKey,
          },
          { status: 201 },
        )
      }),
    )

    const { queryClient, manager, view } = renderServiceAccountsPage(FULL_PERMS)

    expect(await screen.findByText('BI 数据同步服务')).toBeInTheDocument()
    expect(screen.getByText('bi_sync')).toBeInTheDocument()

    // 1. 新建服务账号（含动态添加角色授权）
    await user.click(screen.getByRole('button', { name: '新建服务账号' }))
    await user.type(await screen.findByLabelText(/服务账号编码/), 'erp_bridge')
    await user.type(screen.getByLabelText(/服务账号名称/), 'ERP 桥接服务')
    await user.type(screen.getByLabelText(/用途说明/), '对接财务系统拉取数据')
    await user.click(screen.getByRole('button', { name: '添加角色授权' }))
    await user.click(screen.getByRole('button', { name: '创建服务账号' }))

    await waitFor(() => {
      expect(createdPayload).not.toBeNull()
    })
    expect(createdPayload).toMatchObject({
      code: 'erp_bridge',
      name: 'ERP 桥接服务',
      primary_department_id: DEPT_ROOT_ID,
      role_assignments: [{ role_id: ROLE_ANALYST_ID, department_id: DEPT_ROOT_ID }],
    })

    // 2. 打开密钥管理弹窗并签发新密钥
    await user.click(screen.getByRole('button', { name: '密钥管理' }))
    expect(await screen.findByText('API 密钥管理 · BI 数据同步服务')).toBeInTheDocument()
    expect(screen.getByText('生产调度密钥')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '签发新密钥' }))
    await user.type(await screen.findByLabelText(/密钥名称/), '夜班同步任务')
    await user.type(screen.getByLabelText(/来源 IP 白名单/), '10.1.0.0/16, 192.168.1.9/32')
    await user.click(screen.getByRole('button', { name: '确认签发密钥' }))

    // 3. 验证一次性密钥弹窗展示明文，且 MutationCache 中零残留
    const keyCodeEl = await screen.findByTestId('service-account-one-time-raw-key')
    expect(keyCodeEl.textContent).toBe(issuedRawKey)
    expect(issueKeyPayload).toMatchObject({
      name: '夜班同步任务',
      allowed_cidrs: ['10.1.0.0/16', '192.168.1.9/32'],
      expires_at: null,
    })

    const serializedMutationCache = JSON.stringify(
      queryClient
        .getMutationCache()
        .getAll()
        .map((entry) => entry.state.data ?? null),
    )
    expect(serializedMutationCache).not.toContain(issuedRawKey)

    // 按 Escape 不得关闭一次性密钥弹窗
    await user.keyboard('{Escape}')
    expect(screen.getByTestId('service-account-one-time-raw-key')).toHaveTextContent(issuedRawKey)

    // 点击“我已妥善保存密钥，关闭窗口”后明文从 DOM 同步清空
    await user.click(screen.getByRole('button', { name: '我已妥善保存密钥，关闭窗口' }))
    await waitFor(() => {
      expect(screen.queryByTestId('service-account-one-time-raw-key')).not.toBeInTheDocument()
    })
    expect(document.body.textContent).not.toContain(issuedRawKey)

    view.unmount()
    manager.dispose()
  })

  test('签发密钥时 ProDateTimePicker 未填写完整日期时间会阻止提交并展示中文提示', async () => {
    const user = userEvent.setup()
    let issueCalled = false

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(FULL_PERMS))),
      http.get('/api/v1/tenant/service-accounts/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('/api/v1/tenant/service-accounts', () =>
        HttpResponse.json({
          items: [makeServiceAccountItem()],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get(`/api/v1/tenant/service-accounts/${SA_ID}`, () => HttpResponse.json(makeServiceAccountDetail())),
      http.post(`/api/v1/tenant/service-accounts/${SA_ID}/keys`, () => {
        issueCalled = true
        return HttpResponse.json({}, { status: 201 })
      }),
    )

    const { manager, view } = renderServiceAccountsPage(FULL_PERMS)

    expect(await screen.findByText('BI 数据同步服务')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '密钥管理' }))
    await user.click(await screen.findByRole('button', { name: '签发新密钥' }))
    await user.type(await screen.findByLabelText(/密钥名称/), '不完整时间测试')

    // 仅向年份分段输入 2027，其余月/日/时/分保持未填，触发 onIncompleteChange(true)
    const yearSegment = screen.getByRole('spinbutton', { name: /年/ })
    await user.click(yearSegment)
    await user.keyboard('2027')

    await user.click(screen.getByRole('button', { name: '确认签发密钥' }))
    expect(await screen.findByText(INCOMPLETE_DATETIME_ERROR)).toBeInTheDocument()
    expect(issueCalled).toBe(false)

    view.unmount()
    manager.dispose()
  })

  test('吊销密钥与停用服务账号（含乐观锁版本冲突提示）均采用居中确认弹窗', async () => {
    const user = userEvent.setup()
    let revokedKeyId: string | null = null

    server.use(
      http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(FULL_PERMS))),
      http.get('/api/v1/tenant/service-accounts/options', () => HttpResponse.json(SAMPLE_OPTIONS)),
      http.get('/api/v1/tenant/service-accounts', () =>
        HttpResponse.json({
          items: [makeServiceAccountItem()],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get(`/api/v1/tenant/service-accounts/${SA_ID}`, () => HttpResponse.json(makeServiceAccountDetail())),
      http.post(`/api/v1/tenant/service-accounts/${SA_ID}/keys/${KEY_ID}/revoke`, () => {
        revokedKeyId = KEY_ID
        return HttpResponse.json({
          ...makeServiceAccountDetail().keys[0],
          status: ServiceAccountKeyStatus.revoked,
          revoked_at: '2026-12-08T12:00:00Z',
        })
      }),
      http.post(`/api/v1/tenant/service-accounts/${SA_ID}/disable`, () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: '服务账号已被他人修改',
          },
          { status: 409 },
        ),
      ),
    )

    const { manager, view } = renderServiceAccountsPage(FULL_PERMS)

    expect(await screen.findByText('BI 数据同步服务')).toBeInTheDocument()

    // 吊销密钥居中 AlertDialog
    await user.click(screen.getByRole('button', { name: '密钥管理' }))
    await user.click(await screen.findByRole('button', { name: '吊销密钥' }))
    expect(await screen.findByText('确认吊销此 API 密钥？')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认吊销' }))
    await waitFor(() => {
      expect(revokedKeyId).toBe(KEY_ID)
    })
    await user.click(screen.getByRole('button', { name: '关闭' }))

    // 停用服务账号触发 409 版本冲突提示
    const grid = screen.getByRole('grid', { name: '服务账号列表' })
    const row = within(grid).getByRole('row', { name: /bi_sync/ })
    await user.click(within(row).getByRole('button', { name: '停用' }))
    expect(await screen.findByText('确认停用服务账号？')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认停用' }))
    expect(await screen.findByText('服务账号已被他人修改，页面已自动刷新最新数据')).toBeInTheDocument()

    view.unmount()
    manager.dispose()
  })

  test('无 system:service_account:read 权限直达 /system/service-accounts 显示无权限访问', async () => {
    const readlessPerms = ['user:employee:read']
    server.use(http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(readlessPerms))))

    const { manager, view } = renderServiceAccountsPage(readlessPerms)

    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()

    view.unmount()
    manager.dispose()
  })
})
