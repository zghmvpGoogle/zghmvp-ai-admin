import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  ConfigCategory,
  ConfigEffect,
  ConfigUnit,
  ConfigValueType,
  ErrorCode,
  SessionType,
  StricterDirection,
  type CurrentSessionResponse,
  type PlatformSettingsResponse,
  type TenantSettingsResponse,
  type UpdatePlatformSettingsRequest,
  type UpdateTenantSettingsRequest,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { PageWatermark } from '@/features/settings/components/PageWatermark'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { formatDateTimeMinute } from '@/lib/format'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)
const TENANT_ID = '00000000-0000-4000-8000-000000000101'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makePlatformSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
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
    menus: [{ key: 'platform.settings', title: '系统参数', path: '/platform/settings' }],
    permissions: ['platform:setting:read', 'platform:setting:update'],
    display: {
      watermark: { enabled: true, text: '平台管理员 admin' },
    },
    ...overrides,
  }
}

function makeTenantSession(overrides?: Partial<CurrentSessionResponse>): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 3,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'tenant_admin',
      display_name: '租户总管',
      email: 'ta@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '租户总管',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '总部' },
    },
    menus: [{ key: 'tenant.settings', title: '系统参数', path: '/system/settings' }],
    permissions: ['setting:config:read', 'setting:config:update'],
    display: {
      watermark: { enabled: false, text: '租户总管 tenant_admin' },
    },
    ...overrides,
  }
}

function makePlatformSettingsFixture(): PlatformSettingsResponse {
  // 额外追加一个未在前端写死的自定义元数据声明，验收 G1「新增配置声明无需改前端代码即显示并可提交」
  return {
    config_version: 5,
    categories: [
      { key: ConfigCategory.session, title: '会话', order: 1 },
      { key: ConfigCategory.display, title: '页面显示', order: 2 },
      { key: ConfigCategory.monitoring, title: '错误监控', order: 3 },
      { key: ConfigCategory.system, title: '系统运行', order: 4 },
    ],
    items: [
      {
        key: 'session.idle_timeout_seconds',
        title: '会话空闲超时',
        description: '超过该时长无操作后自动过期',
        category: ConfigCategory.session,
        value_type: ConfigValueType.int,
        unit: ConfigUnit.seconds,
        minimum: 900,
        maximum: 86400,
        pattern_hint: null,
        effect: ConfigEffect.immediate,
        allow_tenant_override: true,
        stricter_direction: StricterDirection.lower,
        default_value: 28800,
        value: 28800,
        secret: null,
        is_default: true,
        updated_at: null,
        updated_by: null,
      },
      {
        key: 'watermark.enabled',
        title: '页面水印',
        description: '开启后在工作区页面平铺斜向水印',
        category: ConfigCategory.display,
        value_type: ConfigValueType.bool,
        unit: null,
        minimum: null,
        maximum: null,
        pattern_hint: null,
        effect: ConfigEffect.immediate,
        allow_tenant_override: true,
        stricter_direction: StricterDirection.higher,
        default_value: true,
        value: true,
        secret: null,
        is_default: true,
        updated_at: null,
        updated_by: null,
      },
      {
        key: 'monitoring.server_dsn',
        title: '后端错误监控上报地址',
        description: '敏感配置，保存后加密存储且永不回显明文',
        category: ConfigCategory.monitoring,
        value_type: ConfigValueType.secret,
        unit: null,
        minimum: 12,
        maximum: 512,
        pattern_hint: 'https://<key>@<host>/<project_id>',
        effect: ConfigEffect.immediate,
        allow_tenant_override: false,
        stricter_direction: StricterDirection.none,
        default_value: null,
        value: null,
        secret: { configured: true, last4: 'id/1' },
        is_default: false,
        updated_at: '2026-12-05T08:00:00Z',
        updated_by: '平台管理员',
      },
      {
        key: 'tasks.worker_concurrency',
        title: '任务进程并发数',
        description: 'Procrastinate worker 并发任务数',
        category: ConfigCategory.system,
        value_type: ConfigValueType.int,
        unit: ConfigUnit.entries,
        minimum: 1,
        maximum: 32,
        pattern_hint: null,
        effect: ConfigEffect.worker_restart,
        allow_tenant_override: false,
        stricter_direction: StricterDirection.none,
        default_value: 4,
        value: 4,
        secret: null,
        is_default: true,
        updated_at: null,
        updated_by: null,
      },
      {
        key: 'custom.dynamic_banner_note',
        title: '动态扩展说明项',
        description: '仅在测试样例元数据中追加的新声明',
        category: ConfigCategory.display,
        value_type: ConfigValueType.str,
        unit: null,
        minimum: 2,
        maximum: 40,
        pattern_hint: '2–40 个字符',
        effect: ConfigEffect.next_pool,
        allow_tenant_override: false,
        stricter_direction: StricterDirection.none,
        default_value: '默认说明',
        value: '默认说明',
        secret: null,
        is_default: true,
        updated_at: null,
        updated_by: null,
      },
    ],
  }
}

function makeTenantSettingsFixture(): TenantSettingsResponse {
  return {
    config_version: 3,
    categories: [
      { key: ConfigCategory.session, title: '会话', order: 1 },
      { key: ConfigCategory.display, title: '页面显示', order: 2 },
    ],
    items: [
      {
        key: 'session.idle_timeout_seconds',
        title: '会话空闲超时',
        description: '租户工作会话空闲超时阈值',
        category: ConfigCategory.session,
        value_type: ConfigValueType.int,
        unit: ConfigUnit.seconds,
        minimum: 900,
        maximum: 86400,
        pattern_hint: null,
        effect: ConfigEffect.immediate,
        allow_tenant_override: true,
        stricter_direction: StricterDirection.lower,
        default_value: 28800,
        platform_value: 14400,
        override_value: 20000,
        effective_value: 14400,
        override_effective: false,
        allowed_range: { minimum: 900, maximum: 14400 },
        locked: false,
        updated_at: '2026-12-05T08:00:00Z',
        updated_by: '租户总管',
      },
      {
        key: 'watermark.enabled',
        title: '页面水印',
        description: '平台已强制开启，租户不可关闭',
        category: ConfigCategory.display,
        value_type: ConfigValueType.bool,
        unit: null,
        minimum: null,
        maximum: null,
        pattern_hint: null,
        effect: ConfigEffect.immediate,
        allow_tenant_override: true,
        stricter_direction: StricterDirection.higher,
        default_value: true,
        platform_value: true,
        override_value: null,
        effective_value: true,
        override_effective: false,
        allowed_range: null,
        locked: true,
        updated_at: null,
        updated_by: null,
      },
    ],
  }
}

function mountSettingsApp(initialPath: string) {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager: manager,
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { manager, router, queryClient }
}

describe('SettingsAutoForm 与 PageWatermark（G1 / G2）', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    vi.useRealTimers()
    server.resetHandlers()
    setDefaultApiRuntime(null)
    act(() => {
      sessionStore.getState().reset()
    })
  })

  afterAll(() => {
    server.close()
  })

  test('G1：平台系统参数由元数据渲染全部控件、追加新声明无需改代码即可提交、敏感项不回填且仅提交变化项，保存后立即刷新水印', async () => {
    const user = userEvent.setup()
    let currentSession = makePlatformSession()
    let settingsFixture = makePlatformSettingsFixture()
    const capturedPayloads: UpdatePlatformSettingsRequest[] = []

    server.use(
      http.post('*/api/v1/session/refresh', () =>
        HttpResponse.json(responseExamples.refreshSession['200'], { status: 200 }),
      ),
      http.get('*/api/v1/session/me', () => HttpResponse.json(currentSession, { status: 200 })),
      http.get('*/api/v1/platform/settings', () => HttpResponse.json(settingsFixture, { status: 200 })),
      http.put('*/api/v1/platform/settings', async ({ request }) => {
        const body = (await request.json()) as UpdatePlatformSettingsRequest
        capturedPayloads.push(body)
        settingsFixture = {
          ...settingsFixture,
          config_version: settingsFixture.config_version + 1,
          items: settingsFixture.items.map((item) => {
            const change = body.changes.find((c) => c.key === item.key)
            if (!change) {
              return item
            }
            if (change.action === 'set_secret' && change.secret) {
              return { ...item, secret: { configured: true, last4: change.secret.slice(-4) } }
            }
            if (change.action === 'set') {
              return { ...item, value: change.value ?? item.value, is_default: false }
            }
            return item
          }),
        }
        currentSession = {
          ...currentSession,
          display: { watermark: { enabled: false, text: '平台管理员 admin' } },
        }
        return HttpResponse.json(settingsFixture, { status: 200 })
      }),
    )

    const { manager, queryClient } = mountSettingsApp('/platform/settings')
    try {
      // 等待元数据渲染（包含非立即生效提示与动态追加的新声明）
      await screen.findByText('动态扩展说明项')
      expect(screen.getByText('任务进程重启后生效')).toBeInTheDocument()
      expect(screen.getByText('新建租户连接池时生效')).toBeInTheDocument()
      expect(screen.getByTestId('secret-status-monitoring.server_dsn')).toHaveTextContent('已配置 ••••id/1')

      // 带单位整数参数使用 HeroUI InputGroup.Suffix 内嵌在输入框右侧，并支持校验无效态透传
      const idleRow = screen.getByTestId('setting-item-session.idle_timeout_seconds')
      const idleInput = within(idleRow).getByLabelText('会话空闲超时')
      const idleGroup = idleInput.closest('[data-slot="input-group"]')
      expect(idleGroup).not.toBeNull()
      expect(idleInput.className).toContain('min-w-0')
      expect(idleInput.className).toContain('tabular-nums')
      const idleSuffix = idleGroup?.querySelector('[data-slot="input-group-suffix"]')
      expect(idleSuffix).toHaveTextContent('秒')

      // 越界输入提交校验时 InputGroup 同步标记 data-invalid="true"，恢复后清除
      await user.clear(idleInput)
      await user.type(idleInput, '10')
      await user.click(within(screen.getByTestId('settings-save-bar')).getByRole('button', { name: '保存' }))
      expect(idleGroup).toHaveAttribute('data-invalid', 'true')
      expect(capturedPayloads).toHaveLength(0)
      await user.clear(idleInput)
      await user.type(idleInput, '28800')
      expect(idleGroup).not.toHaveAttribute('data-invalid', 'true')

      // 水印初始已挂载
      expect(screen.getByTestId('page-watermark')).toBeInTheDocument()

      // 敏感项点击“更换”展开空密码框（不回填）
      const secretRow = screen.getByTestId('setting-item-monitoring.server_dsn')
      await user.click(within(secretRow).getByRole('button', { name: '更换' }))
      const secretInput = within(secretRow).getByLabelText('输入新的后端错误监控上报地址')
      expect(secretInput).toHaveValue('')
      await user.type(secretInput, 'https://abcdef0123456789@glitchtip.invalid/9')

      // 修改动态新增声明与关闭水印开关
      const dynamicInput = screen.getByLabelText('动态扩展说明项')
      await user.clear(dynamicInput)
      await user.type(dynamicInput, '已更新动态值')

      const watermarkSwitch = screen.getByRole('switch', { name: '页面水印' })
      await user.click(watermarkSwitch)

      // 底部保存条显示已修改 3 项，点击取消能恢复原值
      const saveBar = screen.getByTestId('settings-save-bar')
      expect(within(saveBar).getByText('已修改 3 项参数')).toBeInTheDocument()

      await user.click(within(saveBar).getByRole('button', { name: '保存' }))

      await waitFor(() => {
        expect(capturedPayloads).toHaveLength(1)
      })
      expect(capturedPayloads[0]?.expected_version).toBe(5)
      expect(capturedPayloads[0]?.changes).toHaveLength(3)
      expect(capturedPayloads[0]?.changes).toEqual(
        expect.arrayContaining([
          { key: 'custom.dynamic_banner_note', action: 'set', value: '已更新动态值' },
          { key: 'watermark.enabled', action: 'set', value: false },
          {
            key: 'monitoring.server_dsn',
            action: 'set_secret',
            secret: 'https://abcdef0123456789@glitchtip.invalid/9',
          },
        ]),
      )

      // 保存后只显示新末四位，且本标签页水印立即关闭，且 MutationCache 不残留明文密钥载荷
      await waitFor(() => {
        expect(screen.getByTestId('secret-status-monitoring.server_dsn')).toHaveTextContent('已配置 ••••id/9')
        expect(screen.queryByTestId('page-watermark')).not.toBeInTheDocument()
      })
      const cachedPayloads = JSON.stringify(
        queryClient
          .getMutationCache()
          .getAll()
          .map((m) => m.state.variables),
      )
      expect(cachedPayloads).not.toContain('abcdef0123456789')
    } finally {
      manager.dispose()
    }
  })

  test('G1：租户系统参数展示失效覆盖提示、锁定布尔项、服务端 config_not_stricter 字段映射与版本冲突刷新', async () => {
    const user = userEvent.setup()
    const tenantSession = makeTenantSession()
    const tenantFixture = makeTenantSettingsFixture()
    let attempt = 0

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
      http.get('*/api/v1/session/me', () => HttpResponse.json(tenantSession, { status: 200 })),
      http.get('*/api/v1/tenant/settings', () => HttpResponse.json(tenantFixture, { status: 200 })),
      http.put('*/api/v1/tenant/settings', async ({ request }) => {
        const body = (await request.json()) as UpdateTenantSettingsRequest
        expect(body.changes).toHaveLength(1)
        attempt += 1
        if (attempt === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.VALIDATION_FAILED,
              message: '配置项仅可调严',
              detail: {
                fields: [
                  {
                    loc: ['body', 'changes', 0, 'value'],
                    code: 'config_not_stricter',
                    message: '仅可调严：不得大于平台值 14400 秒',
                  },
                ],
              },
            },
            { status: 422 },
          )
        }
        return HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: '配置已被其他管理员更新',
            detail: { current_version: 4 },
          },
          { status: 409 },
        )
      }),
    )

    const { manager } = mountSettingsApp('/system/settings')
    try {
      await screen.findByText('覆盖已失效，当前按平台值生效')
      expect(screen.getByText(/仅可调严：不得大于平台值 14,400 秒/)).toBeInTheDocument()

      // 平台已强制开启的水印开关在租户侧锁定禁用
      const lockedSwitch = screen.getByRole('switch', { name: '页面水印' })
      expect(lockedSwitch).toBeDisabled()

      // 前端动态校验先拦调松值（18000 > 14400）
      const idleInput = screen.getByLabelText('会话空闲超时')
      await user.clear(idleInput)
      await user.type(idleInput, '18000')
      await user.click(screen.getByRole('button', { name: '保存' }))
      expect(screen.getByTestId('setting-error-session.idle_timeout_seconds')).toHaveTextContent(
        '仅可调严：不得大于平台值 14,400 秒',
      )

      // 填合法调严值 7200：第 1 次触发服务端 VALIDATION_FAILED 映射回对应项
      await user.clear(idleInput)
      await user.type(idleInput, '7200')
      await user.click(screen.getByRole('button', { name: '保存' }))
      await waitFor(() => {
        expect(screen.getByTestId('setting-error-session.idle_timeout_seconds')).toHaveTextContent(
          '仅可调严：不得大于平台值 14400 秒',
        )
      })

      // 第 2 次触发 OBJECT_VERSION_CONFLICT 提示刷新
      await user.click(screen.getByRole('button', { name: '保存' }))
      const conflictAlert = await screen.findByTestId('settings-version-conflict')
      expect(within(conflictAlert).getByText('参数已被他人修改，请刷新后重试')).toBeInTheDocument()

      // 点击“取消”恢复原值
      await user.click(screen.getByRole('button', { name: '取消' }))
      expect(idleInput).toHaveValue('20000')
    } finally {
      manager.dispose()
    }
  })

  test('G2：PageWatermark 开关渲染、每分钟更新时间、aria-hidden、防删除与防样式篡改自动恢复', async () => {
    vi.useFakeTimers()
    let currentTime = new Date('2026-12-05T08:00:00Z')
    const now = () => currentTime

    const { rerender } = render(
      <PageWatermark watermarkOverride={{ enabled: false, text: '张明 zhang_ming' }} now={now} />,
    )
    expect(screen.queryByTestId('page-watermark')).not.toBeInTheDocument()

    rerender(<PageWatermark watermarkOverride={{ enabled: true, text: '张明 zhang_ming' }} now={now} />)
    const overlay = screen.getByTestId('page-watermark')
    expect(overlay).toHaveAttribute('aria-hidden', 'true')
    expect(overlay).toHaveClass('page-watermark-overlay')
    const initialMinute = formatDateTimeMinute(currentTime)
    expect(overlay).toHaveAttribute('data-watermark-text', `张明 zhang_ming ${initialMinute}`)

    // 推进 60 秒后时间自动刷新
    currentTime = new Date('2026-12-05T08:01:00Z')
    act(() => {
      vi.advanceTimersByTime(60_000)
    })
    const nextMinute = formatDateTimeMinute(currentTime)
    expect(screen.getByTestId('page-watermark')).toHaveAttribute('data-watermark-text', `张明 zhang_ming ${nextMinute}`)

    // 手动删除水印节点后，MutationObserver 自动恢复
    act(() => {
      screen.getByTestId('page-watermark').remove()
    })
    await act(async () => {
      await Promise.resolve()
    })
    const restored = screen.getByTestId('page-watermark')
    expect(restored).toBeInTheDocument()
    expect(restored).toHaveAttribute('aria-hidden', 'true')

    // 篡改 inline style 隐藏水印后自动恢复
    act(() => {
      restored.setAttribute('style', 'display: none;')
    })
    await act(async () => {
      await Promise.resolve()
    })
    const restoredAfterStyle = screen.getByTestId('page-watermark')
    expect(restoredAfterStyle.getAttribute('style')).toBeNull()
  })
})
