import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ErrorCode,
  PlanStatus,
  SessionType,
  TenantDisplayStatus,
  type CurrentSessionResponse,
  type PlanListItem,
  type TenantListItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { formatDateTime } from '@/lib/format'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { clearProDateSegment, fillProDateTimePicker } from '@/test/pro-controls-helpers'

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

const PLAN_BASIC: PlanListItem = {
  plan_id: '00000000-0000-4000-8000-000000000101',
  code: 'basic',
  name: '基础套餐',
  status: PlanStatus.enabled,
  permission_count: 10,
  quotas: {
    max_users: 200,
    storage_quota_gb: 10,
    max_concurrent_tasks: 5,
    ai_monthly_token_quota: 5_000_000,
    ai_requests_per_user_per_minute: 10,
    max_analysis_projects: 50,
    max_analysis_concurrent_runs: 6,
    max_analysis_schedules: 20,
    max_analysis_share_links: 20,
    analysis_history_retention_days: 90,
  },
  tenant_count: 2,
  updated_at: '2026-12-04T12:00:00Z',
}

const PLAN_PRO: PlanListItem = {
  plan_id: '00000000-0000-4000-8000-000000000102',
  code: 'pro',
  name: '专业套餐',
  status: PlanStatus.enabled,
  permission_count: 24,
  quotas: {
    max_users: 1000,
    storage_quota_gb: 100,
    max_concurrent_tasks: 20,
    ai_monthly_token_quota: 20_000_000,
    ai_requests_per_user_per_minute: 30,
    max_analysis_projects: 200,
    max_analysis_concurrent_runs: 20,
    max_analysis_schedules: 100,
    max_analysis_share_links: 100,
    analysis_history_retention_days: 365,
  },
  tenant_count: 1,
  updated_at: '2026-12-04T12:00:00Z',
}

const PLAN_LEGACY_DISABLED = {
  plan_id: '00000000-0000-4000-8000-000000000199',
  code: 'legacy',
  name: '历史停用套餐',
}

const TENANT_READY: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000201',
  code: 'alpha',
  name: '阿尔法事业部',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.ready,
  schema_revision: '9c3a7e12d4b0',
  provisioning: { completed_steps: 6, total_steps: 6 },
  expires_at: '2027-12-04T12:00:00Z',
  created_at: '2026-12-04T08:00:00Z',
}

const TENANT_PROVISIONING: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000202',
  code: 'beta',
  name: '贝塔研发中心',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.provisioning,
  schema_revision: null,
  provisioning: { completed_steps: 2, total_steps: 6 },
  expires_at: null,
  created_at: '2026-12-04T09:00:00Z',
}

const TENANT_MAINTENANCE: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000203',
  code: 'gamma',
  name: '伽马数据分析组',
  plan: { plan_id: PLAN_PRO.plan_id, code: PLAN_PRO.code, name: PLAN_PRO.name },
  status: TenantDisplayStatus.maintenance,
  schema_revision: '8b2f109a3c11',
  provisioning: { completed_steps: 6, total_steps: 6 },
  expires_at: '2028-01-01T00:00:00Z',
  created_at: '2026-12-04T07:00:00Z',
}

const TENANT_DISABLED: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000204',
  code: 'delta',
  name: '德尔塔零售部',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.disabled,
  schema_revision: '9c3a7e12d4b0',
  provisioning: { completed_steps: 6, total_steps: 6 },
  expires_at: null,
  created_at: '2026-12-04T06:00:00Z',
}

const TENANT_EXPIRED: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000205',
  code: 'epsilon',
  name: '艾普西隆项目组',
  plan: { plan_id: PLAN_BASIC.plan_id, code: PLAN_BASIC.code, name: PLAN_BASIC.name },
  status: TenantDisplayStatus.expired,
  schema_revision: '9c3a7e12d4b0',
  provisioning: { completed_steps: 6, total_steps: 6 },
  expires_at: '2026-11-01T00:00:00Z',
  created_at: '2026-10-01T00:00:00Z',
}

const TENANT_FAILED: TenantListItem = {
  tenant_id: '00000000-0000-4000-8000-000000000206',
  code: 'zeta',
  name: '泽塔实验租户',
  plan: PLAN_LEGACY_DISABLED,
  status: TenantDisplayStatus.failed,
  schema_revision: null,
  provisioning: { completed_steps: 3, total_steps: 6 },
  expires_at: null,
  created_at: '2026-12-04T05:00:00Z',
}

const ALL_SIX_STATUS_TENANTS: TenantListItem[] = [
  TENANT_PROVISIONING,
  TENANT_READY,
  TENANT_MAINTENANCE,
  TENANT_DISABLED,
  TENANT_EXPIRED,
  TENANT_FAILED,
]

const ALL_TENANT_PERMISSIONS = [
  'platform:tenant:read',
  'platform:tenant:create',
  'platform:tenant:retry_provisioning',
  'platform:tenant:abandon',
  'platform:tenant:update_status',
  'platform:tenant:update_plan',
  'platform:tenant:update_expiry',
  'platform:plan:read',
]

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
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
    menus: [
      { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
      { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
      { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
    ],
    permissions,
  }
}

function mountTenantsApp(initialUrl = '/platform/tenants', permissions = ALL_TENANT_PERMISSIONS) {
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(makePlatformSession(permissions), { status: 200 })),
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
    history: createMemoryHistory({ initialEntries: [initialUrl] }),
  })

  render(<RouterProvider router={router} />)
  return { manager, router }
}

const AWARE_ISO_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/

describe('TenantsPage 租户管理列表与生命周期操作', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    setDefaultApiRuntime(null)
    vi.restoreAllMocks()
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('完整渲染签定 9 列、6 种展示状态标签与行操作显隐矩阵，侧栏来自后端菜单，且不存在删除租户入口', async () => {
    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: ALL_SIX_STATUS_TENANTS,
            total: ALL_SIX_STATUS_TENANTS.length,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })

      // 侧栏动态展示后端返回的“租户管理”菜单并处于激活态
      const nav = screen.getByRole('navigation', { name: '平台管理导航' })
      const tenantsLink = within(nav).getByRole('link', { name: '租户管理' })
      expect(tenantsLink).toHaveAttribute('aria-current', 'page')

      // 严禁提供删除租户入口与未签定的搜索/AI 控件
      expect(screen.queryByRole('button', { name: /删除/ })).not.toBeInTheDocument()
      expect(screen.queryByText(/删除租户/)).not.toBeInTheDocument()
      expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()

      // 严格核对 9 列表头
      const headers = within(table).getAllByRole('columnheader')
      expect(headers.map((header) => header.textContent.trim())).toEqual([
        '租户编码',
        '名称',
        '绑定套餐',
        '状态',
        '当前库迁移版本',
        '开通进度',
        '到期时间',
        '创建时间',
        '操作',
      ])

      // 1. 开通中 provisioning：有查看进度/放弃开通/改套餐/改到期，无续跑/停用/启用；空版本显示 —；空到期显示 不到期
      const provisioningRow = within(table).getByRole('row', { name: 'beta' })
      expect(within(provisioningRow).getByText('贝塔研发中心')).toBeInTheDocument()
      expect(within(provisioningRow).getByText('开通中')).toBeInTheDocument()
      expect(within(provisioningRow).getByText('—')).toBeInTheDocument()
      expect(within(provisioningRow).getByText('第 2 步 / 共 6 步')).toBeInTheDocument()
      expect(within(provisioningRow).getByText('不到期')).toBeInTheDocument()
      expect(within(provisioningRow).getByText(formatDateTime(TENANT_PROVISIONING.created_at))).toBeInTheDocument()
      expect(within(provisioningRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(provisioningRow).getByRole('button', { name: '放弃开通' })).toBeInTheDocument()
      expect(within(provisioningRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(provisioningRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(provisioningRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()
      expect(within(provisioningRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
      expect(within(provisioningRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()

      // 2. 已就绪 ready：有查看进度/改套餐/改到期/停用，无续跑/放弃开通/启用
      const readyRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(readyRow).getByText('阿尔法事业部')).toBeInTheDocument()
      expect(within(readyRow).getByText('基础套餐')).toBeInTheDocument()
      expect(within(readyRow).getByText('已就绪')).toBeInTheDocument()
      expect(within(readyRow).getByText('9c3a7e12d4b0')).toBeInTheDocument()
      expect(within(readyRow).getByText('第 6 步 / 共 6 步')).toBeInTheDocument()
      expect(within(readyRow).getByText(formatDateTime(TENANT_READY.expires_at))).toBeInTheDocument()
      expect(within(readyRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
      expect(within(readyRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(readyRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()
      expect(within(readyRow).getByRole('button', { name: '停用' })).toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()

      // 3. 维护中 maintenance：有查看进度/改套餐/改到期/停用，无续跑/放弃开通/启用
      const maintenanceRow = within(table).getByRole('row', { name: 'gamma' })
      expect(within(maintenanceRow).getByText('维护中')).toBeInTheDocument()
      expect(within(maintenanceRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(maintenanceRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(maintenanceRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
      expect(within(maintenanceRow).getByRole('button', { name: '停用' })).toBeInTheDocument()
      expect(within(maintenanceRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()
      expect(within(maintenanceRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(maintenanceRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()

      // 4. 已停用 disabled：有查看进度/改套餐/改到期/启用，无续跑/放弃开通/停用
      const disabledRow = within(table).getByRole('row', { name: 'delta' })
      expect(within(disabledRow).getByText('已停用')).toBeInTheDocument()
      expect(within(disabledRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(disabledRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(disabledRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
      expect(within(disabledRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
      expect(within(disabledRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
      expect(within(disabledRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(disabledRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()

      // 5. 已到期 expired：有查看进度/改套餐/改到期/停用，无续跑/放弃开通/启用
      const expiredRow = within(table).getByRole('row', { name: 'epsilon' })
      expect(within(expiredRow).getByText('已到期')).toBeInTheDocument()
      expect(within(expiredRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(expiredRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(expiredRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
      expect(within(expiredRow).getByRole('button', { name: '停用' })).toBeInTheDocument()
      expect(within(expiredRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()
      expect(within(expiredRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(expiredRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()

      // 6. 开通失败 failed：有查看进度/续跑/放弃开通/改套餐/改到期，无停用/启用
      const failedRow = within(table).getByRole('row', { name: 'zeta' })
      expect(within(failedRow).getByText('开通失败')).toBeInTheDocument()
      expect(within(failedRow).getByText('第 3 步 / 共 6 步')).toBeInTheDocument()
      expect(within(failedRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(failedRow).getByRole('button', { name: '续跑' })).toBeInTheDocument()
      expect(within(failedRow).getByRole('button', { name: '放弃开通' })).toBeInTheDocument()
      expect(within(failedRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(failedRow).getByRole('button', { name: '改到期' })).toBeInTheDocument()
      expect(within(failedRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
      expect(within(failedRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('加载态、错误态重试与空状态均显示简体中文，且不透传后端原始 message', async () => {
    const user = userEvent.setup()
    let requestIndex = 0
    let resolveLoading: (() => void) | null = null

    server.use(
      http.get('*/api/v1/platform/tenants', async () => {
        requestIndex += 1
        if (requestIndex === 1) {
          await new Promise<void>((resolve) => {
            resolveLoading = resolve
          })
          return HttpResponse.json(
            { code: ErrorCode.INTERNAL_ERROR, message: 'RAW_LIST_ERROR_MUST_NOT_APPEAR', detail: null },
            { status: 500 },
          )
        }
        return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 }, { status: 200 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      expect(await screen.findByText('正在加载租户列表…')).toBeInTheDocument()

      await waitFor(() => {
        expect(resolveLoading).not.toBeNull()
      })
      act(() => {
        resolveLoading?.()
      })
      expect(await screen.findByText('服务暂时异常，请稍后点击重试')).toBeInTheDocument()
      expect(screen.queryByText('RAW_LIST_ERROR_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '重试' }))
      expect(await screen.findByText('暂无租户数据')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('服务端 URL 分页同步：读取 URL page/page_size，翻页同步更新 URL 并重新请求', async () => {
    const user = userEvent.setup()
    const capturedQueries: Array<{ page: string | null; pageSize: string | null }> = []

    server.use(
      http.get('*/api/v1/platform/tenants', ({ request }) => {
        const url = new URL(request.url)
        const reqPage = Number(url.searchParams.get('page') ?? '1')
        const reqPageSize = Number(url.searchParams.get('page_size') ?? '20')
        capturedQueries.push({
          page: url.searchParams.get('page'),
          pageSize: url.searchParams.get('page_size'),
        })
        return HttpResponse.json(
          {
            items: [reqPage === 1 ? TENANT_READY : TENANT_DISABLED],
            total: 25,
            page: reqPage,
            page_size: reqPageSize,
          },
          { status: 200 },
        )
      }),
    )

    const { manager, router } = mountTenantsApp('/platform/tenants?page=1&page_size=10')

    try {
      await screen.findByText('阿尔法事业部')
      expect(capturedQueries[0]).toEqual({ page: '1', pageSize: '10' })
      expect(router.state.location.search).toEqual({ page: 1, page_size: 10 })

      await user.click(screen.getByRole('button', { name: '下一页' }))

      await screen.findByText('德尔塔零售部')
      expect(router.state.location.search).toEqual({ page: 2, page_size: 10 })
      expect(capturedQueries.at(-1)).toEqual({ page: '2', pageSize: '10' })
    } finally {
      manager.dispose()
    }
  })

  test('<Can permission> 权限码显隐控制：缺少写权限码时隐藏对应操作按钮', async () => {
    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY, TENANT_DISABLED],
            total: 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    // 仅授予 read 与 update_plan，不授予 update_status 与 update_expiry
    const { manager } = mountTenantsApp('/platform/tenants', ['platform:tenant:read', 'platform:tenant:update_plan'])

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const readyRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(readyRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '改到期' })).not.toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()

      const disabledRow = within(table).getByRole('row', { name: 'delta' })
      expect(within(disabledRow).getByRole('button', { name: '改套餐' })).toBeInTheDocument()
      expect(within(disabledRow).queryByRole('button', { name: '启用' })).not.toBeInTheDocument()
      expect(within(disabledRow).queryByRole('button', { name: '改到期' })).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('停用与启用租户：二次确认写明业务阻断后果，取消不发请求，确认后即时更新行数据', async () => {
    const user = userEvent.setup()
    let disableCalls = 0
    let enableCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY, TENANT_DISABLED],
            total: 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.post('*/api/v1/platform/tenants/:tenant_id/disable', () => {
        disableCalls += 1
        return HttpResponse.json(responseExamples.disableTenant['200'], { status: 200 })
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/enable', ({ params }) => {
        enableCalls += 1
        return HttpResponse.json(
          {
            ...TENANT_DISABLED,
            tenant_id: String(params.tenant_id),
            status: TenantDisplayStatus.ready,
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })

      // 1. 停用：点击停用 → 校验必含后果说明 → 取消不发请求
      const readyRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(readyRow).getByRole('button', { name: '停用' }))

      let confirmDialog = await screen.findByRole('alertdialog')
      expect(within(confirmDialog).getByText('确认停用租户')).toBeInTheDocument()
      expect(within(confirmDialog).getByText(/停用后该租户不再接收任何业务请求和租户任务/)).toBeInTheDocument()
      await user.click(within(confirmDialog).getByRole('button', { name: '取消' }))
      await waitFor(() => {
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      })
      expect(disableCalls).toBe(0)

      // 2. 停用确认 → 行状态更新为“已停用”，按钮切换为“启用”
      await user.click(within(readyRow).getByRole('button', { name: '停用' }))
      confirmDialog = await screen.findByRole('alertdialog')
      await user.click(within(confirmDialog).getByRole('button', { name: '确认停用' }))

      await waitFor(() => {
        expect(disableCalls).toBe(1)
        const updatedAlphaRow = within(table).getByRole('row', { name: 'alpha' })
        expect(within(updatedAlphaRow).getByText('已停用')).toBeInTheDocument()
        expect(within(updatedAlphaRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
        expect(within(updatedAlphaRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()
      })

      // 3. 启用已停用租户 delta → 行状态更新为“已就绪”，按钮切换为“停用”
      const deltaRow = within(table).getByRole('row', { name: 'delta' })
      await user.click(within(deltaRow).getByRole('button', { name: '启用' }))
      confirmDialog = await screen.findByRole('alertdialog')
      expect(within(confirmDialog).getByText('确认启用租户')).toBeInTheDocument()
      await user.click(within(confirmDialog).getByRole('button', { name: '确认启用' }))

      await waitFor(() => {
        expect(enableCalls).toBe(1)
        const updatedDeltaRow = within(table).getByRole('row', { name: 'delta' })
        expect(within(updatedDeltaRow).getByText('已就绪')).toBeInTheDocument()
        expect(within(updatedDeltaRow).getByRole('button', { name: '停用' })).toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('改套餐：只请求 status=enabled 套餐，提交成功后即时更新行数据；422 VALIDATION_FAILED 精准标在套餐字段下', async () => {
    const user = userEvent.setup()
    const capturedPlanStatuses: Array<string | null> = []
    let planUpdateCalls = 0
    let submittedPlanId: string | null = null

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/platform/plans', ({ request }) => {
        const url = new URL(request.url)
        capturedPlanStatuses.push(url.searchParams.get('status'))
        return HttpResponse.json(
          {
            items: [PLAN_BASIC, PLAN_PRO],
            total: 2,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        )
      }),
      http.put('*/api/v1/platform/tenants/:tenant_id/plan', async ({ request }) => {
        planUpdateCalls += 1
        const body = (await request.json()) as { plan_id: string }
        submittedPlanId = body.plan_id
        if (planUpdateCalls === 1) {
          return HttpResponse.json(responseExamples.updateTenantPlan['422'], { status: 422 })
        }
        return HttpResponse.json(responseExamples.updateTenantPlan['200'], { status: 200 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '改套餐' }))

      const dialog = await screen.findByRole('dialog')
      expect(within(dialog).getByRole('heading', { name: '修改绑定套餐' })).toBeInTheDocument()

      // 确认仅查询启用状态套餐
      await waitFor(() => {
        expect(capturedPlanStatuses).toContain('enabled')
      })

      // 选择专业套餐
      const selectTrigger = await within(dialog).findByRole('button', { name: /目标功能套餐/ })
      await user.click(selectTrigger)
      const proOption = await screen.findByRole('option', { name: /专业套餐/ })
      await user.click(proOption)

      // 首次提交命中后端 422 VALIDATION_FAILED → 精准标注在字段下且弹窗保持打开
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      expect(await within(dialog).findByText('所选功能套餐已停用')).toBeInTheDocument()
      expect(submittedPlanId).toBe(PLAN_PRO.plan_id)

      // 再次提交成功 → 弹窗关闭且行套餐更新为“专业套餐”
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      const updatedAlphaRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(updatedAlphaRow).getByText('专业套餐')).toBeInTheDocument()
      expect(within(updatedAlphaRow).getByText('pro')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('改到期：过去时间触发前端即时校验，未来时间提交带时区 ISO-8601 字符串，支持清空为不到期，422 标在字段下', async () => {
    const user = userEvent.setup()
    const capturedPayloads: Array<{ expires_at: string | null }> = []
    let expiryCallCount = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.put('*/api/v1/platform/tenants/:tenant_id/expiry', async ({ request }) => {
        expiryCallCount += 1
        const body = (await request.json()) as { expires_at: string | null }
        capturedPayloads.push(body)

        if (expiryCallCount === 1) {
          return HttpResponse.json(responseExamples.updateTenantExpiry['422'], { status: 422 })
        }

        return HttpResponse.json(
          {
            ...TENANT_READY,
            expires_at: body.expires_at,
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '改到期' }))

      let dialog = await screen.findByRole('dialog')
      expect(within(dialog).getByRole('heading', { name: '修改到期时间' })).toBeInTheDocument()

      // 1. 输入过去时间 → 前端即时校验拦截，不发请求
      const datePicker = within(dialog).getByRole('group', { name: '到期时间（北京时间 UTC+8）' })
      await fillProDateTimePicker(user, datePicker, '2020-01-01T08:00')
      expect(await within(dialog).findByText('到期时间必须晚于当前时间')).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      expect(expiryCallCount).toBe(0)

      // 2. 输入未来时间 → 首次提交命中后端 422 VALIDATION_FAILED → 错误精准标在字段下
      await fillProDateTimePicker(user, datePicker, '2030-06-15T18:30')
      await waitFor(() => {
        expect(within(dialog).queryByText('到期时间必须晚于当前时间')).not.toBeInTheDocument()
      })
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      expect(await within(dialog).findByText('到期时间必须晚于当前时间')).toBeInTheDocument()
      expect(capturedPayloads[0]?.expires_at).toMatch(AWARE_ISO_RE)
      expect(capturedPayloads[0]?.expires_at).toBe('2030-06-15T18:30:00+08:00')

      // 3. 再次提交成功 → 弹窗关闭且列表显示更新后的到期时间
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(within(table).getByText('2030-06-15 18:30:00')).toBeInTheDocument()

      // 4. 再次打开并点击“清空为不到期” → 提交 { expires_at: null }，列表显示“不到期”
      // 弹窗关闭时写操作的 pending 状态可能还没通知到页面，此时行操作仍禁用、点击无效（#234），
      // 先等“改到期”恢复可用再点
      const reopenExpiryButton = await waitFor(() => {
        const refreshedRow = within(table).getByRole('row', { name: 'alpha' })
        const button = within(refreshedRow).getByRole('button', { name: '改到期' })
        expect(button).toBeEnabled()
        return button
      })
      await user.click(reopenExpiryButton)
      // 打开弹窗引起的页面重渲染不得重挂表格单元格，否则跨越重渲染的按压会丢失（#234）
      expect(reopenExpiryButton).toBeInTheDocument()
      dialog = await screen.findByRole('dialog')
      await user.click(within(dialog).getByRole('button', { name: '清空为不到期' }))
      await user.click(within(dialog).getByRole('button', { name: '保存' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(capturedPayloads.at(-1)).toEqual({ expires_at: null })
      const finalRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(finalRow).getByText('不到期')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('错误码 TENANT_STATE_CONFLICT（409）：严格按 code 提示“租户当前状态不允许该操作”并刷新列表', async () => {
    const user = userEvent.setup()
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: [listCalls === 1 ? TENANT_READY : { ...TENANT_READY, status: TenantDisplayStatus.provisioning }],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/disable', () =>
        HttpResponse.json(
          {
            code: ErrorCode.TENANT_STATE_CONFLICT,
            message: 'RAW_CONFLICT_MESSAGE_MUST_NOT_APPEAR',
            detail: { status: TenantDisplayStatus.provisioning },
          },
          { status: 409 },
        ),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      expect(listCalls).toBe(1)

      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '停用' }))
      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认停用' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('租户当前状态不允许该操作')
      expect(screen.queryByText('RAW_CONFLICT_MESSAGE_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      await waitFor(() => {
        expect(listCalls).toBe(2)
        const updatedRow = within(table).getByRole('row', { name: 'alpha' })
        expect(within(updatedRow).getByText('开通中')).toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('错误码 NOT_FOUND（404）：严格按 code 显示中文提示并自动刷新列表', async () => {
    const user = userEvent.setup()
    let listCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls === 1 ? [TENANT_READY, TENANT_DISABLED] : [TENANT_DISABLED],
            total: listCalls === 1 ? 2 : 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/disable', () =>
        HttpResponse.json(
          {
            code: ErrorCode.NOT_FOUND,
            message: 'RAW_NOT_FOUND_MESSAGE_MUST_NOT_APPEAR',
            detail: null,
          },
          { status: 404 },
        ),
      ),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      expect(listCalls).toBe(1)

      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '停用' }))
      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认停用' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('该租户不存在或已被清理，已自动刷新列表')
      expect(screen.queryByText('RAW_NOT_FOUND_MESSAGE_MUST_NOT_APPEAR')).not.toBeInTheDocument()

      await waitFor(() => {
        expect(listCalls).toBe(2)
        expect(within(table).queryByRole('row', { name: 'alpha' })).not.toBeInTheDocument()
      })
    } finally {
      manager.dispose()
    }
  })

  test('仅持查看权限时只渲染只读的“查看进度”，不渲染“开通租户”及任何写操作按钮', async () => {
    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY, TENANT_FAILED],
            total: 2,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
    )

    const { manager } = mountTenantsApp('/platform/tenants', ['platform:tenant:read'])

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      expect(screen.queryByRole('button', { name: '开通租户' })).not.toBeInTheDocument()

      const readyRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(readyRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '改套餐' })).not.toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '改到期' })).not.toBeInTheDocument()
      expect(within(readyRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()

      const failedRow = within(table).getByRole('row', { name: 'zeta' })
      expect(within(failedRow).getByRole('button', { name: '查看进度' })).toBeInTheDocument()
      expect(within(failedRow).queryByRole('button', { name: '续跑' })).not.toBeInTheDocument()
      expect(within(failedRow).queryByRole('button', { name: '放弃开通' })).not.toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('改套餐时原套餐已停用须重新选择启用套餐，且改套餐/改到期遇 NOT_FOUND 时关闭弹窗并刷新列表', async () => {
    const user = userEvent.setup()
    let listCalls = 0
    let planPutCalls = 0

    server.use(
      http.get('*/api/v1/platform/tenants', () => {
        listCalls += 1
        return HttpResponse.json(
          {
            items: listCalls === 1 ? [TENANT_FAILED] : [],
            total: listCalls === 1 ? 1 : 0,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        )
      }),
      http.get('*/api/v1/platform/plans', () =>
        HttpResponse.json(
          {
            items: [PLAN_BASIC, PLAN_PRO],
            total: 2,
            page: 1,
            page_size: 100,
          },
          { status: 200 },
        ),
      ),
      http.put('*/api/v1/platform/tenants/:tenant_id/plan', () => {
        planPutCalls += 1
        return HttpResponse.json(responseExamples.updateTenantPlan['404'], { status: 404 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const zetaRow = within(table).getByRole('row', { name: 'zeta' })
      await user.click(within(zetaRow).getByRole('button', { name: '改套餐' }))

      const dialog = await screen.findByRole('dialog')
      expect(await within(dialog).findByText(/当前绑定套餐已停用/)).toBeInTheDocument()

      // 未选择启用套餐直接点保存 → 前端拦截并提示，不发请求
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      expect(await within(dialog).findByText('请先选择一个启用中的功能套餐')).toBeInTheDocument()
      expect(planPutCalls).toBe(0)

      // 选择基础套餐后提交命中 404 NOT_FOUND → 关闭弹窗、展示中文提示并自动刷新列表
      const selectTrigger = within(dialog).getByRole('button', { name: /目标功能套餐/ })
      await user.click(selectTrigger)
      await user.click(await screen.findByRole('option', { name: /基础套餐/ }))
      await user.click(within(dialog).getByRole('button', { name: '保存' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(await screen.findByRole('alert')).toHaveTextContent('该租户不存在或已被清理，已自动刷新列表')
      await waitFor(() => {
        expect(listCalls).toBe(2)
      })
    } finally {
      manager.dispose()
    }
  })

  test('B1 回归：未填完整的 datetime-local 输入（badInput=true 且 value 为空）拦截提交不发写请求，明确清空后可正常提交 null', async () => {
    const user = userEvent.setup()
    const capturedPayloads: Array<{ expires_at: string | null }> = []

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [TENANT_READY],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.put('*/api/v1/platform/tenants/:tenant_id/expiry', async ({ request }) => {
        const body = (await request.json()) as { expires_at: string | null }
        capturedPayloads.push(body)
        return HttpResponse.json({ ...TENANT_READY, expires_at: body.expires_at }, { status: 200 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '改到期' }))

      const dialog = await screen.findByRole('dialog')
      const datePicker = within(dialog).getByRole('group', { name: '到期时间（北京时间 UTC+8）' })

      // 真实通过键盘部分删除 ProDateTimePicker 的月份分段：进入不完整输入态（data-incomplete="true"）
      await clearProDateSegment(user, datePicker, 'month')

      // 断言立即标出字段错误，且点击保存绝不发出写请求
      expect(await within(dialog).findByText('请输入完整的日期时间，或点击「清空为不到期」')).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: '保存' }))
      expect(capturedPayloads).toHaveLength(0)
      expect(screen.getByRole('dialog')).toBeInTheDocument()

      // 点击“清空为不到期”重置输入（badInput=false 且为空）后，允许正常提交 { expires_at: null }
      const clearButton = within(dialog).getByRole('button', { name: '清空为不到期' })
      expect(clearButton).not.toBeDisabled()
      await user.click(clearButton)
      await user.click(within(dialog).getByRole('button', { name: '保存' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(capturedPayloads).toEqual([{ expires_at: null }])
      expect(within(table).getByText('不到期')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('B2 回归：启用套餐超过 1 页（101 个分 2 页）时循环拉全全部页，第 101 项可选且不误判当前套餐已停用', async () => {
    const user = userEvent.setup()
    const totalPlans = 101
    const allPlans: PlanListItem[] = Array.from({ length: totalPlans }, (_, index) => {
      const seq = index + 1
      const idSuffix = String(seq).padStart(12, '0')
      return {
        ...PLAN_BASIC,
        plan_id: `00000000-0000-4000-8000-${idSuffix}`,
        code: `plan_${String(seq)}`,
        name: `启用套餐 ${String(seq)}`,
      }
    })
    const plan101 = allPlans[100]
    const plan1 = allPlans[0]
    if (!plan101 || !plan1) {
      throw new Error('测试套餐夹具初始化失败')
    }
    const tenantOnPlan101: TenantListItem = {
      ...TENANT_READY,
      plan: {
        plan_id: plan101.plan_id,
        code: plan101.code,
        name: plan101.name,
      },
    }

    const capturedPlanRequests: Array<{ page: string | null; status: string | null }> = []
    let submittedPlanId: string | null = null

    server.use(
      http.get('*/api/v1/platform/tenants', () =>
        HttpResponse.json(
          {
            items: [tenantOnPlan101],
            total: 1,
            page: 1,
            page_size: 20,
          },
          { status: 200 },
        ),
      ),
      http.get('*/api/v1/platform/plans', ({ request }) => {
        const url = new URL(request.url)
        const reqPage = Number(url.searchParams.get('page') ?? '1')
        const reqPageSize = Number(url.searchParams.get('page_size') ?? '100')
        capturedPlanRequests.push({
          page: url.searchParams.get('page'),
          status: url.searchParams.get('status'),
        })
        const start = (reqPage - 1) * reqPageSize
        return HttpResponse.json(
          {
            items: allPlans.slice(start, start + reqPageSize),
            total: totalPlans,
            page: reqPage,
            page_size: reqPageSize,
          },
          { status: 200 },
        )
      }),
      http.put('*/api/v1/platform/tenants/:tenant_id/plan', async ({ request }) => {
        const body = (await request.json()) as { plan_id: string }
        submittedPlanId = body.plan_id
        const matched = allPlans.find((item) => item.plan_id === body.plan_id) ?? plan101
        return HttpResponse.json(
          {
            ...tenantOnPlan101,
            plan: { plan_id: matched.plan_id, code: matched.code, name: matched.name },
          },
          { status: 200 },
        )
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '改套餐' }))

      const dialog = await screen.findByRole('dialog')

      // 等待全部 2 页启用套餐拉取完成，且均携带 status=enabled
      const selectTrigger = await within(dialog).findByRole('button', { name: /目标功能套餐/ })
      expect(capturedPlanRequests).toEqual([
        { page: '1', status: 'enabled' },
        { page: '2', status: 'enabled' },
      ])

      // 绑定第 101 项（在第 2 页）的租户不得误提示“当前绑定套餐已停用”，且默认选中第 101 项
      expect(within(dialog).queryByText(/当前绑定套餐已停用/)).not.toBeInTheDocument()
      expect(selectTrigger).toHaveTextContent('启用套餐 101')

      // 打开下拉可同时看到第 1 页和第 2 页的选项，并切换提交
      await user.click(selectTrigger)
      expect(await screen.findByRole('option', { name: /启用套餐 101/ })).toBeInTheDocument()
      await user.click(screen.getByRole('option', { name: /启用套餐 1\s*plan_1$/ }))
      await user.click(within(dialog).getByRole('button', { name: '保存' }))

      await waitFor(() => {
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      })
      expect(submittedPlanId).toBe(plan1.plan_id)
      const updatedRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(updatedRow).getByText('启用套餐 1')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })

  test('B3 回归：延迟返回的旧列表 GET 在停用成功后到达，不得将已停用状态回滚为已就绪，且后续新鲜刷新正常校准', async () => {
    const user = userEvent.setup()
    let listCallCount = 0
    let staleGetAborted = false
    let resolveStaleGet: (() => void) | null = null
    let currentTenant: TenantListItem = TENANT_READY

    server.use(
      http.get('*/api/v1/platform/tenants', async ({ request }) => {
        listCallCount += 1
        if (listCallCount === 1) {
          return HttpResponse.json({ items: [TENANT_READY], total: 1, page: 1, page_size: 20 }, { status: 200 })
        }
        if (listCallCount === 2) {
          request.signal.addEventListener('abort', () => {
            staleGetAborted = true
          })
          await new Promise<void>((resolve) => {
            resolveStaleGet = resolve
          })
          // 刻意返回滞后的旧 ready 快照，验证即便晚到也不会覆盖写操作结果
          return HttpResponse.json({ items: [TENANT_READY], total: 1, page: 1, page_size: 20 }, { status: 200 })
        }
        return HttpResponse.json({ items: [currentTenant], total: 1, page: 1, page_size: 20 }, { status: 200 })
      }),
      http.post('*/api/v1/platform/tenants/:tenant_id/disable', () => {
        currentTenant = { ...TENANT_READY, status: TenantDisplayStatus.disabled }
        return HttpResponse.json(currentTenant, { status: 200 })
      }),
    )

    const { manager } = mountTenantsApp()

    try {
      const table = await screen.findByRole('grid', { name: '租户列表' })
      expect(listCallCount).toBe(1)

      // 1. 点击刷新触发延迟返回的旧列表 GET（listCallCount === 2）
      await user.click(screen.getByRole('button', { name: '刷新' }))
      await waitFor(() => {
        expect(resolveStaleGet).not.toBeNull()
      })
      expect(listCallCount).toBe(2)

      // 2. 在旧 GET 未返回期间执行停用并成功返回 disabled
      const alphaRow = within(table).getByRole('row', { name: 'alpha' })
      await user.click(within(alphaRow).getByRole('button', { name: '停用' }))
      const dialog = await screen.findByRole('alertdialog')
      await user.click(within(dialog).getByRole('button', { name: '确认停用' }))

      await waitFor(() => {
        const disabledRow = within(table).getByRole('row', { name: 'alpha' })
        expect(within(disabledRow).getByText('已停用')).toBeInTheDocument()
        expect(within(disabledRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
      })
      expect(staleGetAborted).toBe(true)

      // 3. 放行该旧列表 GET（返回旧 ready 快照），断言状态始终保持“已停用”且不会回退为“停用”按钮
      act(() => {
        resolveStaleGet?.()
      })
      await act(async () => {
        await Promise.resolve()
      })
      const stillDisabledRow = within(table).getByRole('row', { name: 'alpha' })
      expect(within(stillDisabledRow).getByText('已停用')).toBeInTheDocument()
      expect(within(stillDisabledRow).getByRole('button', { name: '启用' })).toBeInTheDocument()
      expect(within(stillDisabledRow).queryByRole('button', { name: '停用' })).not.toBeInTheDocument()

      // 4. 写入完成后点击刷新可正常发起新鲜 GET 校准列表
      await user.click(screen.getByRole('button', { name: '刷新' }))
      await waitFor(() => {
        expect(listCallCount).toBe(3)
      })
      expect(within(within(table).getByRole('row', { name: 'alpha' })).getByText('已停用')).toBeInTheDocument()
    } finally {
      manager.dispose()
    }
  })
})
