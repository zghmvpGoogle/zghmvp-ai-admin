import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AiKeySource,
  AiProviderCode,
  AiScene,
  ConnectionTestResultKind,
  ErrorCode,
  SessionType,
  TenantAiSceneRouteItemSource,
  type AiPromptVersionsResponse,
  type CurrentSessionResponse,
  type PlatformAiProvidersResponse,
  type PlatformAiSceneRoutesResponse,
  type PlatformAiUsageResponse,
  type TenantAiSettingsResponse,
  type TenantAiUsageResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { PlatformAiProvidersPage } from '@/features/ai/components/PlatformAiProvidersPage'
import { TenantAiSettingsPage } from '@/features/ai/components/TenantAiSettingsPage'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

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

function makePlatformSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.platform,
    session_version: 1,
    password_change_required: false,
    can_enter_platform: true,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'platform_admin',
      display_name: '平台管理员',
      email: 'admin@platform.example.com',
    },
    tenant: null,
    employee: null,
    menus: [{ key: 'platform.ai_providers', title: 'AI 供应商', path: '/platform/ai-providers' }],
    permissions,
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  return {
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
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '租户管理员',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '总公司' },
    },
    menus: [{ key: 'tenant.ai_settings', title: 'AI 管理', path: '/system/ai-settings' }],
    permissions,
  }
}

function buildTestManager(session: CurrentSessionResponse) {
  const queryClient = createAppQueryClient()
  const store = createSessionStore()
  const manager = createSessionManager({
    store,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  store.getState().setAccessToken('test-access-token', 3600)
  store.getState().setSession(session)
  store.getState().setInitialized(true)
  setDefaultApiRuntime(manager.apiRuntime)
  return { manager, queryClient }
}

const MODEL_DS_ID = '00000000-0000-4000-8000-00000000a001'
const MODEL_QWEN_ID = '00000000-0000-4000-8000-00000000a002'

const SAMPLE_PROVIDERS: PlatformAiProvidersResponse = {
  items: [
    {
      provider_code: AiProviderCode.deepseek,
      name: 'DeepSeek（官方）',
      fixed_base_url: 'https://api.deepseek.com/v1',
      dev_only: false,
      enabled: true,
      key: { configured: true, last4: '9876' },
      dev_base_url: null,
      version: 2,
      updated_at: '2026-12-05T10:00:00Z',
      models: [
        {
          model_id: MODEL_DS_ID,
          provider_code: AiProviderCode.deepseek,
          model_name: 'deepseek-chat',
          display_name: 'DeepSeek 对话模型',
          input_price_per_million: '2.0000',
          output_price_per_million: '8.0000',
          enabled: true,
          version: 1,
          updated_at: '2026-12-05T10:00:00Z',
        },
      ],
    },
    {
      provider_code: AiProviderCode.dashscope_cn,
      name: '通义千问（阿里云百炼·中国内地）',
      fixed_base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      dev_only: false,
      enabled: true,
      key: { configured: false, last4: null },
      dev_base_url: null,
      version: 1,
      updated_at: '2026-12-05T10:00:00Z',
      models: [
        {
          model_id: MODEL_QWEN_ID,
          provider_code: AiProviderCode.dashscope_cn,
          model_name: 'qwen-plus',
          display_name: '通义千问 Plus',
          input_price_per_million: '0.8000',
          output_price_per_million: '2.0000',
          enabled: true,
          version: 1,
          updated_at: '2026-12-05T10:00:00Z',
        },
      ],
    },
    {
      provider_code: AiProviderCode.dev_local,
      name: '开发测试模型（仅开发环境）',
      fixed_base_url: null,
      dev_only: true,
      enabled: false,
      key: { configured: false, last4: null },
      dev_base_url: 'http://127.0.0.1:19100/v1',
      version: 0,
      updated_at: null,
      models: [],
    },
  ],
}

const SAMPLE_PLATFORM_ROUTES: PlatformAiSceneRoutesResponse = {
  items: [
    AiScene.assistant_chat,
    AiScene.analysis_chat,
    AiScene.list_filter,
    AiScene.record_summary,
    AiScene.form_fill,
    AiScene.announcement_draft,
  ].map((scene) => ({
    scene,
    configured: true,
    primary_model_id: MODEL_DS_ID,
    primary_model_name: 'DeepSeek 对话模型',
    primary_provider_code: AiProviderCode.deepseek,
    backup_model_id: MODEL_QWEN_ID,
    backup_model_name: '通义千问 Plus',
    backup_provider_code: AiProviderCode.dashscope_cn,
    prompt_version: scene === AiScene.analysis_chat ? 'v5' : 'v1',
    version: 1,
    updated_at: '2026-12-05T10:00:00Z',
  })),
}

const SAMPLE_PROMPTS: AiPromptVersionsResponse = {
  items: [
    AiScene.assistant_chat,
    AiScene.analysis_chat,
    AiScene.list_filter,
    AiScene.record_summary,
    AiScene.form_fill,
    AiScene.announcement_draft,
  ].flatMap((scene) =>
    (scene === AiScene.analysis_chat ? ['v1', 'v2', 'v3', 'v4', 'v5'] : ['v1']).map((version) => ({
      scene,
      version,
      title: `${scene} ${version}`,
      released_at: '2026-12-01',
      instructions: `【只读提示词全文】场景=${scene}，严格遵守租户隔离与字段脱敏边界。`,
      is_default: scene === AiScene.analysis_chat ? version === 'v5' : true,
    })),
  ),
}

const SAMPLE_PLATFORM_USAGE: PlatformAiUsageResponse = {
  month: '2026-12',
  total_used_tokens: 125000,
  total_reserved_tokens: 4000,
  total_cost_cny: '1.8750',
  total_calls: 42,
  total_fallbacks: 3,
  tenants: [
    {
      tenant_id: '00000000-0000-4000-8000-000000000101',
      tenant_code: 'alpha',
      tenant_name: '华东示范单位',
      quota_tokens: 500000,
      used_tokens: 125000,
      reserved_tokens: 4000,
      used_cost_cny: '1.8750',
      call_count: 42,
      fallback_count: 3,
      tenant_key_tokens: 12000,
    },
  ],
  by_provider: [
    {
      provider_code: AiProviderCode.deepseek,
      total_tokens: 110000,
      cost_cny: '1.6500',
      call_count: 39,
      fallback_count: 0,
      failed_count: 0,
    },
  ],
  by_model: [
    {
      provider_code: AiProviderCode.deepseek,
      model_name: 'deepseek-chat',
      total_tokens: 110000,
      cost_cny: '1.6500',
      call_count: 39,
      fallback_count: 0,
      failed_count: 0,
    },
  ],
  by_scene: [
    {
      scene: AiScene.assistant_chat,
      total_tokens: 90000,
      cost_cny: '1.3500',
      call_count: 30,
      fallback_count: 2,
      failed_count: 0,
    },
  ],
}

const SAMPLE_TENANT_SETTINGS: TenantAiSettingsResponse = {
  available_models: [
    {
      model_id: MODEL_DS_ID,
      provider_code: AiProviderCode.deepseek,
      provider_name: 'DeepSeek（官方）',
      model_name: 'deepseek-chat',
      display_name: 'DeepSeek 对话模型',
      input_price_per_million: '2.0000',
      output_price_per_million: '8.0000',
      allows_tenant_key: true,
    },
    {
      model_id: MODEL_QWEN_ID,
      provider_code: AiProviderCode.dashscope_cn,
      provider_name: '通义千问（阿里云百炼·中国内地）',
      model_name: 'qwen-plus',
      display_name: '通义千问 Plus',
      input_price_per_million: '0.8000',
      output_price_per_million: '2.0000',
      allows_tenant_key: true,
    },
  ],
  keys: [
    {
      provider_code: AiProviderCode.deepseek,
      provider_name: 'DeepSeek（官方）',
      configured: true,
      last4: '4321',
      version: 2,
      updated_at: '2026-12-05T10:00:00Z',
    },
    {
      provider_code: AiProviderCode.dashscope_cn,
      provider_name: '通义千问（阿里云百炼·中国内地）',
      configured: false,
      last4: null,
      version: 0,
      updated_at: null,
    },
  ],
  scene_routes: [
    {
      scene: AiScene.assistant_chat,
      source: TenantAiSceneRouteItemSource.tenant,
      configured: true,
      key_source: AiKeySource.tenant,
      primary_model_id: MODEL_DS_ID,
      primary_model_name: 'DeepSeek 对话模型',
      primary_provider_code: AiProviderCode.deepseek,
      backup_model_id: MODEL_QWEN_ID,
      backup_model_name: '通义千问 Plus',
      backup_provider_code: AiProviderCode.dashscope_cn,
      prompt_version: 'v1',
      version: 1,
      updated_at: '2026-12-05T10:00:00Z',
    },
    ...[
      AiScene.analysis_chat,
      AiScene.list_filter,
      AiScene.record_summary,
      AiScene.form_fill,
      AiScene.announcement_draft,
    ].map((scene) => ({
      scene,
      source: TenantAiSceneRouteItemSource.platform,
      configured: true,
      key_source: AiKeySource.platform,
      primary_model_id: MODEL_DS_ID,
      primary_model_name: 'DeepSeek 对话模型',
      primary_provider_code: AiProviderCode.deepseek,
      backup_model_id: null,
      backup_model_name: null,
      backup_provider_code: null,
      prompt_version: scene === AiScene.analysis_chat ? 'v5' : 'v1',
      version: 0,
      updated_at: null,
    })),
  ],
  prompt_versions: SAMPLE_PROMPTS.items,
}

const SAMPLE_TENANT_USAGE: TenantAiUsageResponse = {
  month: '2026-12',
  quota_tokens: 500000,
  used_tokens: 120000,
  reserved_tokens: 5000,
  remaining_tokens: 375000,
  used_cost_cny: '1.4200',
  platform_key: {
    input_tokens: 80000,
    output_tokens: 40000,
    total_tokens: 120000,
    cost_cny: '1.4200',
    call_count: 31,
    fallback_count: 2,
    failed_count: 1,
  },
  tenant_key: {
    input_tokens: 10000,
    output_tokens: 5000,
    total_tokens: 15000,
    cost_cny: '0.2000',
    call_count: 6,
    fallback_count: 0,
    failed_count: 0,
  },
  by_scene: [
    {
      scene: AiScene.assistant_chat,
      total_tokens: 100000,
      cost_cny: '1.2000',
      call_count: 25,
      fallback_count: 2,
      failed_count: 1,
    },
  ],
  by_model: [
    {
      provider_code: AiProviderCode.deepseek,
      model_name: 'deepseek-chat',
      total_tokens: 100000,
      cost_cny: '1.2000',
      call_count: 25,
      fallback_count: 2,
      failed_count: 1,
    },
  ],
  by_day: [
    {
      day: '2026-12-06',
      key_source: AiKeySource.platform,
      total_tokens: 50000,
      cost_cny: '0.6000',
      call_count: 12,
      fallback_count: 1,
      failed_count: 0,
    },
  ],
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
})

afterAll(() => {
  server.close()
})

describe('PlatformAiProvidersPage (F1 平台 AI 供应商与模型管理)', () => {
  it('展示核准供应商固定地址、密钥末四位更换不回显、安全测试连接、model_in_use 拦截、只读提示词抽屉与月度统计', async () => {
    const user = userEvent.setup()
    const savedPayloads: Array<Record<string, unknown>> = []

    server.use(
      http.get('/api/v1/platform/ai/providers', () => HttpResponse.json(SAMPLE_PROVIDERS)),
      http.get('/api/v1/platform/ai/scene-routes', () => HttpResponse.json(SAMPLE_PLATFORM_ROUTES)),
      http.get('/api/v1/platform/ai/prompt-versions', () => HttpResponse.json(SAMPLE_PROMPTS)),
      http.get('/api/v1/platform/ai/usage', () => HttpResponse.json(SAMPLE_PLATFORM_USAGE)),
      http.put('/api/v1/platform/ai/providers/:providerCode', async ({ request }) => {
        savedPayloads.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({
          ...SAMPLE_PROVIDERS.items[0],
          key: { configured: true, last4: '4455' },
          version: 3,
        })
      }),
      http.post('/api/v1/platform/ai/providers/:providerCode/test', () =>
        HttpResponse.json({
          ok: true,
          result_kind: ConnectionTestResultKind.ok,
          latency_ms: 88,
        }),
      ),
      http.patch('/api/v1/platform/ai/models/:modelId', () =>
        HttpResponse.json(
          {
            code: ErrorCode.VALIDATION_FAILED,
            message: '模型停用失败',
            detail: { fields: [{ field: 'enabled', code: 'ai_model_in_use', message: 'model in use' }] },
          },
          { status: 400 },
        ),
      ),
    )

    const { manager, queryClient } = buildTestManager(
      makePlatformSession([AI_PERMISSIONS.platformRead, AI_PERMISSIONS.platformEdit]),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <PlatformAiProvidersPage sessionManager={manager} />
      </QueryClientProvider>,
    )

    // 核准供应商固定地址只读展示、dev_local 开发地址输入框仅 dev_only 展示
    const dsCard = await screen.findByTestId('platform-ai-provider-card-deepseek')
    expect(within(dsCard).getByText('https://api.deepseek.com/v1')).toBeInTheDocument()
    expect(within(dsCard).getByText('已配置 ••••9876')).toBeInTheDocument()
    expect(screen.getByTestId('provider-dev-url-dev_local')).toBeInTheDocument()

    // 更换密钥：password 输入提交后立即清空，且不落入 QueryCache
    const keyInput = screen.getByTestId<HTMLInputElement>('provider-key-input-deepseek')
    expect(keyInput.type).toBe('password')
    const secretVal = 'sk-super-secret-plaintext-4455'
    await user.type(keyInput, secretVal)
    await user.click(screen.getByTestId('provider-save-btn-deepseek'))

    await waitFor(() => {
      expect(savedPayloads).toHaveLength(1)
    })
    expect(savedPayloads[0]?.api_key).toBe(secretVal)
    expect(savedPayloads[0]?.expected_version).toBe(2)
    expect(keyInput.value).toBe('')
    // 校验 QueryCache 中绝不存在明文密钥
    expect(
      JSON.stringify(
        queryClient
          .getQueryCache()
          .getAll()
          .map((q) => q.state.data),
      ),
    ).not.toContain(secretVal)

    // 安全测试连接：只展示结果标签与毫秒耗时
    await user.click(screen.getByTestId('provider-test-btn-deepseek'))
    const testResult = await screen.findByTestId('provider-test-result-deepseek')
    expect(within(testResult).getByText('连接成功')).toBeInTheDocument()
    expect(within(testResult).getByText(/88\s*ms/)).toBeInTheDocument()

    // 停用被引用模型返回 ai_model_in_use 中文提示
    const [firstEditBtn] = screen.getAllByRole('button', { name: '编辑' })
    expect(firstEditBtn).toBeDefined()
    if (!firstEditBtn) {
      throw new Error('未找到编辑按钮')
    }
    await user.click(firstEditBtn)
    await user.click(screen.getByTestId('model-modal-submit-btn'))
    expect(await screen.findByText(/该模型正在被平台默认路由或租户场景路由引用/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))

    // 场景默认路由 + 只读提示词版本抽屉（无任何编辑/发布按钮）
    await user.click(screen.getByRole('tab', { name: '场景默认路由' }))
    expect(await screen.findByTestId('platform-scene-route-assistant_chat')).toBeInTheDocument()
    expect(screen.getByTestId('platform-scene-route-analysis_chat')).toHaveTextContent('分析画布问答')
    expect(screen.getByTestId('platform-route-primary-analysis_chat')).toBeInTheDocument()
    expect(screen.getByTestId('platform-route-backup-analysis_chat')).toBeInTheDocument()
    await user.click(screen.getByTestId('platform-route-prompt-analysis_chat'))
    expect(await screen.findByRole('option', { name: 'v1 · 不支持代码起草与自主规划' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(screen.getByRole('option', { name: 'v2 · 不支持代码起草与自主规划' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(screen.getByRole('option', { name: 'v3 · 不支持自主规划' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('option', { name: 'v4 · 不支持自然语言条件提案' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('option', { name: /^v5/ })).toHaveAttribute('aria-selected', 'true')
    await user.keyboard('{Escape}')
    await user.click(screen.getByTestId('platform-view-prompt-assistant_chat'))
    expect(await screen.findByTestId('prompt-readonly-content')).toHaveTextContent('【只读提示词全文】')
    expect(screen.queryByRole('button', { name: /发布提示词|编辑提示词/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '关闭' }))

    // 月度用量统计页签
    await user.click(screen.getByRole('tab', { name: '月度用量统计' }))
    await waitFor(() => {
      expect(screen.getAllByText('125,000').length).toBeGreaterThan(0)
    })
    expect(screen.getByText('华东示范单位')).toBeInTheDocument()
    expect(screen.getAllByText('¥1.875').length).toBeGreaterThan(0)
  })

  it('乐观锁版本冲突（OBJECT_VERSION_CONFLICT）展示冲突提示与刷新按钮', async () => {
    const user = userEvent.setup()
    server.use(
      http.get('/api/v1/platform/ai/providers', () => HttpResponse.json(SAMPLE_PROVIDERS)),
      http.get('/api/v1/platform/ai/scene-routes', () => HttpResponse.json(SAMPLE_PLATFORM_ROUTES)),
      http.get('/api/v1/platform/ai/prompt-versions', () => HttpResponse.json(SAMPLE_PROMPTS)),
      http.put('/api/v1/platform/ai/providers/:providerCode', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: '配置已过期',
            detail: { current_version: 5 },
          },
          { status: 409 },
        ),
      ),
    )

    const { manager, queryClient } = buildTestManager(
      makePlatformSession([AI_PERMISSIONS.platformRead, AI_PERMISSIONS.platformEdit]),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <PlatformAiProvidersPage sessionManager={manager} />
      </QueryClientProvider>,
    )

    await screen.findByTestId('platform-ai-provider-card-deepseek')
    await user.click(screen.getByTestId('provider-save-btn-deepseek'))
    expect(await screen.findByText(/数据已被他人更新（最新版本 v5）/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '刷新最新数据' })).toBeInTheDocument()
  })
})

describe('TenantAiSettingsPage (F1 租户 AI 管理页)', () => {
  it('支持租户自有密钥配置/清除拦截/安全测试、场景路由覆盖与恢复默认、只读提示词以及平台/自有密钥分列用量', async () => {
    const user = userEvent.setup()
    let resetCalled = false

    server.use(
      http.get('/api/v1/tenant/ai/settings', () => HttpResponse.json(SAMPLE_TENANT_SETTINGS)),
      http.get('/api/v1/tenant/ai/usage', () => HttpResponse.json(SAMPLE_TENANT_USAGE)),
      http.delete('/api/v1/tenant/ai/keys/:providerCode', () =>
        HttpResponse.json(
          {
            code: ErrorCode.VALIDATION_FAILED,
            message: '密钥正在被使用',
            detail: { fields: [{ field: 'provider_code', code: 'ai_tenant_key_in_use', message: 'in use' }] },
          },
          { status: 400 },
        ),
      ),
      http.post('/api/v1/tenant/ai/keys/:providerCode/test', () =>
        HttpResponse.json({
          ok: false,
          result_kind: ConnectionTestResultKind.auth_failed,
          latency_ms: 145,
        }),
      ),
      http.delete('/api/v1/tenant/ai/scene-routes/:scene', () => {
        resetCalled = true
        return HttpResponse.json({
          ...SAMPLE_TENANT_SETTINGS.scene_routes[0],
          source: TenantAiSceneRouteItemSource.platform,
          key_source: AiKeySource.platform,
          version: 0,
        })
      }),
    )

    const { manager, queryClient } = buildTestManager(
      makeTenantSession([AI_PERMISSIONS.settingRead, AI_PERMISSIONS.settingEdit, AI_PERMISSIONS.usageRead]),
    )

    render(
      <QueryClientProvider client={queryClient}>
        <TenantAiSettingsPage sessionManager={manager} />
      </QueryClientProvider>,
    )

    // 自有密钥页签：仅正式核准供应商（无 dev_local）
    const dsKeyCard = await screen.findByTestId('tenant-ai-key-card-deepseek')
    expect(within(dsKeyCard).getByText('已配置 ••••4321')).toBeInTheDocument()
    expect(screen.queryByTestId('tenant-ai-key-card-dev_local')).not.toBeInTheDocument()

    // 清除被场景引用的自有密钥展示中文拦截提示
    await user.click(screen.getByTestId('tenant-key-clear-deepseek'))
    expect(await screen.findByText(/该租户自有密钥正在被场景模型路由引用/)).toBeInTheDocument()

    // 安全连接测试返回认证失败与毫秒耗时
    await user.click(screen.getByTestId('tenant-key-test-btn-deepseek'))
    const testResult = await screen.findByTestId('tenant-key-test-result-deepseek')
    expect(within(testResult).getByText('认证失败')).toBeInTheDocument()
    expect(within(testResult).getByText(/145\s*ms/)).toBeInTheDocument()

    // 场景模型路由页签：展示「租户覆盖」与「恢复跟随平台默认」
    await user.click(screen.getByRole('tab', { name: '场景模型路由' }))
    const chatRoute = await screen.findByTestId('tenant-scene-route-assistant_chat')
    expect(screen.getByTestId('tenant-scene-route-analysis_chat')).toHaveTextContent('分析画布问答')
    await user.click(screen.getByTestId('tenant-route-prompt-analysis_chat'))
    expect(await screen.findByRole('option', { name: 'v1 · 不支持代码起草与自主规划' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(screen.getByRole('option', { name: 'v2 · 不支持代码起草与自主规划' })).toHaveAttribute(
      'aria-disabled',
      'true',
    )
    expect(screen.getByRole('option', { name: 'v3 · 不支持自主规划' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('option', { name: 'v4 · 不支持自然语言条件提案' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('option', { name: /^v5/ })).toHaveAttribute('aria-selected', 'true')
    await user.keyboard('{Escape}')
    expect(within(chatRoute).getByText('租户覆盖')).toBeInTheDocument()
    await user.click(screen.getByTestId('tenant-route-reset-assistant_chat'))
    await waitFor(() => {
      expect(resetCalled).toBe(true)
    })

    // 提示词版本只读页签
    await user.click(screen.getByRole('tab', { name: '提示词版本' }))
    expect(await screen.findByTestId('tenant-prompt-card-assistant_chat')).toHaveTextContent('【只读提示词全文】')

    // 用量与额度页签：平台额度进度条 + 平台/自有密钥分列
    await user.click(screen.getByRole('tab', { name: '用量与额度' }))
    const quotaCard = await screen.findByTestId('tenant-ai-quota-card')
    expect(within(quotaCard).getAllByText(/500,000/).length).toBeGreaterThan(0)
    expect(within(quotaCard).getAllByText(/375,000/).length).toBeGreaterThan(0)
    expect(screen.getByTestId('tenant-ai-usage-platform-bucket')).toHaveTextContent('120,000')
    expect(screen.getByTestId('tenant-ai-usage-tenant-bucket')).toHaveTextContent('15,000')
  })

  it('仅持有 ai:usage:read 权限时仅展示用量与额度页签，不请求配置接口', async () => {
    let settingsRequested = false
    server.use(
      http.get('/api/v1/tenant/ai/settings', () => {
        settingsRequested = true
        return HttpResponse.json(SAMPLE_TENANT_SETTINGS)
      }),
      http.get('/api/v1/tenant/ai/usage', () => HttpResponse.json(SAMPLE_TENANT_USAGE)),
    )

    const { manager, queryClient } = buildTestManager(makeTenantSession([AI_PERMISSIONS.usageRead]))

    render(
      <QueryClientProvider client={queryClient}>
        <TenantAiSettingsPage sessionManager={manager} />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('tenant-ai-quota-card')).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '自有密钥' })).not.toBeInTheDocument()
    expect(settingsRequested).toBe(false)
  })

  it('平台与租户提交 AI 密钥后立即清理 MutationCache，不残留明文密钥', async () => {
    const user = userEvent.setup()
    const platformSecret = 'sk-platform-secret-hygiene-998877'
    const tenantSecret = 'sk-tenant-secret-hygiene-665544'

    server.use(
      http.get('/api/v1/platform/ai/providers', () => HttpResponse.json(SAMPLE_PROVIDERS)),
      http.put('/api/v1/platform/ai/providers/:providerCode', () =>
        HttpResponse.json({
          ...SAMPLE_PROVIDERS.items[0],
          version: 3,
          key: { configured: true, last4: '8877' },
        }),
      ),
      http.get('/api/v1/tenant/ai/settings', () => HttpResponse.json(SAMPLE_TENANT_SETTINGS)),
      http.put('/api/v1/tenant/ai/keys/:providerCode', () =>
        HttpResponse.json({
          ...SAMPLE_TENANT_SETTINGS.keys[0],
          configured: true,
          last4: '5544',
          version: 2,
        }),
      ),
    )

    // 1. 平台 AI 供应商密钥提交后 MutationCache 不残留明文
    const plat = buildTestManager(makePlatformSession([AI_PERMISSIONS.platformRead, AI_PERMISSIONS.platformEdit]))
    const platRender = render(
      <QueryClientProvider client={plat.queryClient}>
        <PlatformAiProvidersPage sessionManager={plat.manager} />
      </QueryClientProvider>,
    )
    try {
      const keyInput = await screen.findByTestId('provider-key-input-deepseek')
      await user.type(keyInput, platformSecret)
      await user.click(screen.getByTestId('provider-save-btn-deepseek'))
      await screen.findByText('已保存供应商配置')

      const serializedPlatformCache = JSON.stringify(
        plat.queryClient
          .getMutationCache()
          .getAll()
          .map((m) => m.state.variables),
      )
      expect(serializedPlatformCache).not.toContain(platformSecret)
    } finally {
      platRender.unmount()
      plat.manager.dispose()
    }

    // 2. 租户自有 AI 密钥提交后 MutationCache 不残留明文
    const tenant = buildTestManager(makeTenantSession([AI_PERMISSIONS.settingRead, AI_PERMISSIONS.settingEdit]))
    const tenantRender = render(
      <QueryClientProvider client={tenant.queryClient}>
        <TenantAiSettingsPage sessionManager={tenant.manager} />
      </QueryClientProvider>,
    )
    try {
      const tenantKeyInput = await screen.findByTestId('tenant-key-input-deepseek')
      await user.type(tenantKeyInput, tenantSecret)
      await user.click(screen.getByTestId('tenant-key-save-deepseek'))
      await screen.findByText('已保存本租户自有密钥')

      const serializedTenantCache = JSON.stringify(
        tenant.queryClient
          .getMutationCache()
          .getAll()
          .map((m) => m.state.variables),
      )
      expect(serializedTenantCache).not.toContain(tenantSecret)
    } finally {
      tenantRender.unmount()
      tenant.manager.dispose()
    }
  })
})
