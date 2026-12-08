import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  HealthStatusLiteral,
  OpsAlertSeverityLiteral,
  SessionType,
  type CurrentSessionResponse,
  type PlatformOpsHealthRead,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { OpsDetailModal } from '@/features/ops/components/OpsDetailModal'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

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

const HEALTH_CRITICAL_REPORT: PlatformOpsHealthRead = {
  checked_at: '2026-12-08T06:30:00Z',
  overall: HealthStatusLiteral.critical,
  components: [
    {
      key: 'platform_db',
      label: '平台数据库',
      status: HealthStatusLiteral.ok,
      summary: '平台数据库连接正常，迁移版本与代码一致',
      metrics: { connected: true, current_revision: 'f2a3b4c5d6e7', expected_head: 'f2a3b4c5d6e7' },
    },
    {
      key: 'tenant_dbs',
      label: '租户数据库',
      status: HealthStatusLiteral.critical,
      summary: '共检测 2 个租户库，1 个迁移版本不匹配',
      metrics: {
        checked_count: 2,
        unreachable_count: 0,
        maintenance_count: 0,
        behind_head_count: 1,
        ready_behind_head_count: 1,
        expected_head: 'e2f3a4b5c6d7',
      },
    },
    {
      key: 'worker',
      label: '异步任务进程',
      status: HealthStatusLiteral.ok,
      summary: '当前有 2 个活跃 Worker 在线',
      metrics: { active_workers: 2, window_seconds: 90 },
    },
    {
      key: 'queue_backlog',
      label: '队列积压',
      status: HealthStatusLiteral.warning,
      summary: '待执行作业积压：共 18 条，最老已等待 6.5 分钟',
      metrics: { todo_count: 18, oldest_todo_age_seconds: 390 },
    },
    {
      key: 'stalled_jobs',
      label: '卡死作业',
      status: HealthStatusLiteral.ok,
      summary: '无超过 30 分钟的卡死作业',
      metrics: { stalled_doing_count: 0, threshold_minutes: 30 },
    },
    {
      key: 'platform_task_failed',
      label: '平台系统任务',
      status: HealthStatusLiteral.ok,
      summary: '近 15 分钟无平台系统任务失败',
      metrics: { failed_count: 0, window_minutes: 15 },
    },
    {
      key: 'user_task_failed',
      label: '用户与租户任务',
      status: HealthStatusLiteral.ok,
      summary: '近 15 分钟用户/租户任务失败 0 条',
      metrics: { failed_count: 0, threshold: 5, window_minutes: 15 },
    },
    {
      key: 'disk_files',
      label: '文件存储磁盘',
      status: HealthStatusLiteral.ok,
      summary: '文件存储磁盘已用 41.2%（剩余 117.6 GB）',
      metrics: {
        configured: true,
        accessible: true,
        used_percent: 41.2,
        free_gb: 117.6,
        total_gb: 200,
        warn_percent: 80,
        critical_percent: 90,
      },
    },
    {
      key: 'disk_backups',
      label: '备份存储磁盘',
      status: HealthStatusLiteral.ok,
      summary: '备份存储磁盘已用 28.5%（剩余 357.5 GB）',
      metrics: {
        configured: true,
        accessible: true,
        used_percent: 28.5,
        free_gb: 357.5,
        total_gb: 500,
        warn_percent: 80,
        critical_percent: 90,
      },
    },
    {
      key: 'backup_age',
      label: '每日备份新鲜度',
      status: HealthStatusLiteral.ok,
      summary: '最近有效备份 2026-12-08（距今 4.2 小时）',
      metrics: { configured: true, latest_backup_date: '2026-12-08', age_hours: 4.2, max_age_hours: 26 },
    },
    {
      key: 'wal_archive',
      label: 'WAL 归档状态',
      status: HealthStatusLiteral.ok,
      summary: 'WAL 归档正常（累计归档 128 个段）',
      metrics: { archive_mode: 'on', archived_count: 128, failed_count: 0, last_archived_age_seconds: 42 },
    },
  ],
  open_alerts: [
    {
      id: '00000000-0000-4000-8000-000000000901',
      alert_key: 'tenant_dbs:00000000-0000-4000-8000-000000000101',
      category: 'database',
      severity: OpsAlertSeverityLiteral.critical,
      title: '租户库迁移版本不一致（alpha）',
      detail: {
        tenant_code: 'alpha',
        current_revision: '0000_old_rev',
        expected_head: 'e2f3a4b5c6d7',
      },
      first_seen_at: '2026-12-08T06:20:00Z',
      last_seen_at: '2026-12-08T06:30:00Z',
      last_notified_at: '2026-12-08T06:20:05Z',
    },
  ],
}

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'ops_admin',
      display_name: '运维管理员',
      email: 'ops@example.com',
    },
    menus: [
      { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
      { key: 'platform.settings', title: '系统参数', path: '/platform/settings' },
      ...(permissions.includes('platform:ops:read')
        ? [{ key: 'platform.ops', title: '运维监控', path: '/platform/ops' }]
        : []),
    ],
    permissions,
  }
}

function mountPlatformOpsApp(initialUrl = '/platform/ops', permissions = ['platform:ops:read']) {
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

describe('PlatformOpsHealthPage 平台运维健康监控页', () => {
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

  test('正向：消费 getPlatformOpsHealth 渲染整体状态、11 项组件摘要、未恢复告警与居中指标详情弹窗，支持手动刷新', async () => {
    const user = userEvent.setup()
    let healthFetchCount = 0
    let currentReport: PlatformOpsHealthRead = HEALTH_CRITICAL_REPORT

    server.use(
      http.get('*/api/v1/platform/ops/health', () => {
        healthFetchCount += 1
        return HttpResponse.json(currentReport, { status: 200 })
      }),
    )

    mountPlatformOpsApp('/platform/ops', ['platform:ops:read'])

    await screen.findByTestId('platform-ops-health-page')
    await waitFor(() => {
      expect(within(screen.getByTestId('ops-stat-overall')).getByText('严重异常')).toBeInTheDocument()
    })

    // 侧栏树形菜单“系统与 AI 配置”分组已自动展开并高亮“运维监控”
    const nav = screen.getByRole('navigation', { name: '平台管理导航' })
    expect(within(nav).getByRole('link', { name: '运维监控' })).toHaveAttribute('aria-current', 'page')

    // 4 张总览指标卡片数值准确
    expect(within(screen.getByTestId('ops-stat-healthy')).getByText('9')).toBeInTheDocument()
    expect(within(screen.getByTestId('ops-stat-abnormal')).getByText('2')).toBeInTheDocument()
    expect(within(screen.getByTestId('ops-stat-open-alerts')).getByText('1')).toBeInTheDocument()

    // 未恢复告警列表展示租户库迁移版本不一致告警，点击“查看详情”打开居中 Modal
    const alertsSection = screen.getByTestId('ops-open-alerts-section')
    expect(within(alertsSection).getByText('租户库迁移版本不一致（alpha）')).toBeInTheDocument()
    await user.click(within(alertsSection).getByRole('button', { name: '查看详情' }))

    const alertModal = await screen.findByTestId('ops-detail-modal')
    expect(within(alertModal).getByText(/告警详情 · 租户库迁移版本不一致（alpha）/)).toBeInTheDocument()
    expect(within(alertModal).getByTestId('ops-detail-metric-current_revision')).toHaveTextContent('0000_old_rev')
    await user.click(within(alertModal).getByRole('button', { name: '关闭' }))

    // 11 项健康检查组件完整展示，打开“租户数据库”查看指标居中弹窗
    const componentsSection = screen.getByTestId('ops-components-section')
    expect(within(componentsSection).getByText('共检测 2 个租户库，1 个迁移版本不匹配')).toBeInTheDocument()
    expect(within(componentsSection).getByText('文件存储磁盘')).toBeInTheDocument()
    expect(within(componentsSection).getByText('WAL 归档状态')).toBeInTheDocument()

    const tenantDbRow = within(componentsSection).getByText('租户数据库').closest('tr')
    if (tenantDbRow === null) {
      throw new Error('未找到租户数据库表格行')
    }
    await user.click(within(tenantDbRow).getByRole('button', { name: '查看指标' }))

    const metricModal = await screen.findByTestId('ops-detail-modal')
    expect(within(metricModal).getByText('组件指标详情 · 租户数据库')).toBeInTheDocument()
    expect(within(metricModal).getByTestId('ops-detail-metric-behind_head_count')).toHaveTextContent('1')
    await user.click(within(metricModal).getByRole('button', { name: '关闭' }))

    // 模拟恢复后点击“刷新检测”切换为运行正常与零活跃告警状态
    currentReport = {
      checked_at: '2026-12-08T06:35:00Z',
      overall: HealthStatusLiteral.ok,
      components: HEALTH_CRITICAL_REPORT.components.map((item) => ({
        ...item,
        status: HealthStatusLiteral.ok,
      })),
      open_alerts: [],
    }

    await user.click(screen.getByTestId('platform-ops-refresh-btn'))
    await waitFor(() => {
      expect(within(screen.getByTestId('ops-stat-overall')).getByText('运行正常')).toBeInTheDocument()
    })
    expect(screen.getByTestId('ops-alerts-empty-card')).toBeInTheDocument()
    expect(healthFetchCount).toBeGreaterThanOrEqual(2)
  })

  test('拒绝边界：缺少 platform:ops:read 权限的平台会话访问 /platform/ops 被拦截且不请求健康接口', async () => {
    let healthFetchCount = 0
    server.use(
      http.get('*/api/v1/platform/ops/health', () => {
        healthFetchCount += 1
        return HttpResponse.json(HEALTH_CRITICAL_REPORT, { status: 200 })
      }),
    )

    mountPlatformOpsApp('/platform/ops', ['platform:admin:read', 'platform:setting:read'])

    const forbiddenRegion = await screen.findByRole('region', { name: '无权限访问' })
    expect(within(forbiddenRegion).getByText('无权限访问')).toBeInTheDocument()
    expect(healthFetchCount).toBe(0)
  })

  test('OpsDetailModal 关闭退出动画期间保留上一份目标内容，避免淡出时闪白或退化为空标题', async () => {
    const tenantDbComp = HEALTH_CRITICAL_REPORT.components.find((item) => item.key === 'tenant_dbs')
    if (!tenantDbComp) {
      throw new Error('缺少 tenant_dbs 测试夹具')
    }

    let simulateExit = false
    let finishExit!: () => void
    const exitFinished = new Promise<Animation>((resolve) => {
      finishExit = () => {
        resolve({} as Animation)
      }
    })
    const proto = Element.prototype as unknown as { getAnimations?: () => Animation[] }
    const hadOwnGetAnimations = Object.prototype.hasOwnProperty.call(proto, 'getAnimations')
    const originalGetAnimations = proto.getAnimations
    proto.getAnimations = () =>
      simulateExit ? ([{ playState: 'running', finished: exitFinished }] as unknown as Animation[]) : []

    try {
      const { rerender } = render(
        <OpsDetailModal target={{ kind: 'component', component: tenantDbComp }} onClose={() => {}} />,
      )
      expect(screen.getByText('组件指标详情 · 租户数据库')).toBeInTheDocument()
      expect(screen.getByTestId('ops-detail-metric-behind_head_count')).toHaveTextContent('1')

      simulateExit = true
      rerender(<OpsDetailModal target={null} onClose={() => {}} />)

      const exitingModal = screen.getByTestId('ops-detail-modal')
      expect(within(exitingModal).getByText('组件指标详情 · 租户数据库')).toBeInTheDocument()
      expect(within(exitingModal).getByTestId('ops-detail-metric-behind_head_count')).toHaveTextContent('1')

      act(() => {
        finishExit()
      })
      await waitFor(() => {
        expect(screen.queryByTestId('ops-detail-modal')).toBeNull()
      })
    } finally {
      if (hadOwnGetAnimations) {
        proto.getAnimations = originalGetAnimations
      } else {
        delete proto.getAnimations
      }
    }
  })
})
