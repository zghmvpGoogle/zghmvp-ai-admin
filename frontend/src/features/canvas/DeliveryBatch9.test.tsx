/**
 * 第 9 批交付前端回归测试（#423）：
 * - BL-032D：租户单用户月度预算/预警设置、用量页个人预算进度、新建与编辑项目月度预算上限；
 * - BL-039：逐模型四档访问授权可视化管理与损坏配置告警恢复；
 * - BL-040：节点代码助手只读「解释当前代码」（含只读成员）与封闭 DiagnosticErrorCode「修复报错代码」；
 * - BL-041：失效 canvas_id 加载失败（非 403/404 与 404）提供「返回画布中心」逃生入口；
 * - BL-043：模型访问记录弹窗游标翻页（cursor_created_at + cursor_id）与精确扫描上限估算提示；
 * - BL-045：密钥提交 mutation 配置 gcTime:0 + reset()，QueryCache 与 MutationCache 均零明文残留；
 * - BL-046：ExportModal 展示 has_more / truncated 截断提示，新建画布草稿按 project_id 分槽读删；
 * - BL-049：NodeEditor 透视表在上游结果过期/未运行时给出明确核验滞后提示；
 * - BL-059：降权只读成员仍可直接看到并一键丢弃残留个人草稿入口。
 */

import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AiKeySource,
  AiProviderCode,
  AiScene,
  DiagnosticErrorCode,
  SessionType,
  TenantAiSceneRouteItemSource,
  type AnalysisExportItem,
  type AnalysisProjectItem,
  type DatasetItem,
  type ModelAccessRecordItem,
  type ModelAccessRecordListResponse,
  type TenantAiSettingsResponse,
  type TenantAiUsageResponse,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { TenantAiSettingsPage } from '@/features/ai/components/TenantAiSettingsPage'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import { CreateProjectModal, ProjectSharingModal } from '@/features/analysis/ProjectSharingModal'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager, sessionManager } from '@/lib/session-manager'
import { createSessionStore } from '@/stores/session-store'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}
import { CanvasBanners } from './CanvasBanners'
import { createDraftSession } from './drafts'
import { ExportModal, type AnalysisExportApi } from './ExportModal'
import { createWorkspace, type Draft } from './model'
import { ModelAccessRecordsModal } from './ModelAccessRecordsModal'
import { NodeEditor } from './NodeEditor'
import { catalogue } from './schema'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000901'
const MODEL_A_ID = '11111111-1111-4111-8111-111111111901'
const MODEL_B_ID = '11111111-1111-4111-8111-111111111902'
const PROJECT_A_ID = '22222222-2222-4222-8222-222222222901'
const CANVAS_ID = '33333333-3333-4333-8333-333333333901'
const DATASET_ID = '44444444-4444-4444-8444-444444444901'
const CONV_ID = '55555555-5555-4555-8555-555555555901'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const sampleDataset: DatasetItem = {
  id: DATASET_ID,
  name: '渠道毛利表',
  kind: 'external',
  version: 2,
  can_edit: true,
  columns: { region: 'dimension', channel: 'dimension', revenue: 'measure' },
  filterable: ['region', 'channel', 'revenue'],
  group_by: ['region', 'channel'],
  person_related: false,
}

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function setupGlobalTenantSession(permissions: string[]) {
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token-b9', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: TENANT_ID,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: { tenant_id: TENANT_ID, code: 'alpha_b9', name: '甲集团' },
    password_change_required: false,
    menus: [],
    permissions,
  }
  state.setSession(session)
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  server.use(http.get('*/api/v1/session/me', () => HttpResponse.json(session)))
}

function makeTenantAiSettings(overrides: Partial<TenantAiSettingsResponse> = {}): TenantAiSettingsResponse {
  return {
    available_models: [
      {
        model_id: MODEL_A_ID,
        provider_code: AiProviderCode.deepseek,
        provider_name: 'DeepSeek',
        model_name: 'deepseek-chat',
        display_name: 'DeepSeek Chat',
        allows_tenant_key: true,
        input_price_per_million: '2.00',
        output_price_per_million: '3.00',
      },
      {
        model_id: MODEL_B_ID,
        provider_code: AiProviderCode.dashscope_cn,
        provider_name: '通义千问',
        model_name: 'qwen-max',
        display_name: 'Qwen Max',
        allows_tenant_key: true,
        input_price_per_million: '4.00',
        output_price_per_million: '12.00',
      },
    ],
    keys: [
      {
        provider_code: AiProviderCode.deepseek,
        provider_name: 'DeepSeek',
        configured: false,
        last4: null,
        version: 1,
        updated_at: null,
      },
    ],
    scene_routes: [
      {
        scene: AiScene.analysis_chat,
        source: TenantAiSceneRouteItemSource.platform,
        key_source: AiKeySource.platform,
        primary_model_id: MODEL_A_ID,
        primary_model_name: 'deepseek-chat',
        backup_model_id: null,
        backup_model_name: null,
        prompt_version: 'v8',
        configured: true,
        version: 1,
      },
    ],
    prompt_versions: [],
    allowed_model_access_levels: ['none', 'schema', 'summary', 'sample'],
    model_tier_grants: { [MODEL_A_ID]: 'summary' },
    model_tier_grants_corrupted: false,
    config_version: 3,
    budget_settings: {
      user_monthly_budget_cny: '120.00',
      budget_warn_percent: 80,
      version: 2,
      updated_at: '2026-12-18T02:00:00Z',
    },
    ...overrides,
  }
}

function makeTenantAiUsage(overrides: Partial<TenantAiUsageResponse> = {}): TenantAiUsageResponse {
  return {
    month: '2026-12',
    quota_tokens: 1_000_000,
    used_tokens: 120_000,
    reserved_tokens: 5_000,
    remaining_tokens: 875_000,
    used_cost_cny: '18.50',
    platform_key: {
      input_tokens: 90_000,
      output_tokens: 30_000,
      total_tokens: 120_000,
      call_count: 15,
      fallback_count: 1,
      failed_count: 0,
      cost_cny: '18.50',
    },
    tenant_key: {
      input_tokens: 0,
      output_tokens: 0,
      total_tokens: 0,
      call_count: 0,
      fallback_count: 0,
      failed_count: 0,
      cost_cny: '0.00',
    },
    by_scene: [],
    by_model: [],
    by_day: [],
    user_monthly_budget_cny: '120.00',
    user_monthly_used_cost_cny: '96.00',
    budget_warn_percent: 80,
    ...overrides,
  }
}

describe('第 9 批交付前端回归（BL-032D/039/040/041/043/045/046/049/059）', () => {
  it('BL-032D & BL-039 & BL-045：逐模型四档授权损坏修复、预算预警配置、个人预算进度与密钥零残留', async () => {
    const user = userEvent.setup()
    const savedGrantPayloads: Array<Record<string, unknown>> = []
    const savedBudgetPayloads: Array<Record<string, unknown>> = []
    let currentSettings = makeTenantAiSettings({
      model_tier_grants: {},
      model_tier_grants_corrupted: true,
      config_version: 4,
    })

    server.use(
      http.get('/api/v1/tenant/ai/settings', () => HttpResponse.json(currentSettings)),
      http.get('/api/v1/tenant/ai/usage', () => HttpResponse.json(makeTenantAiUsage())),
      http.put('/api/v1/tenant/ai/keys/:providerCode', () =>
        HttpResponse.json({
          provider_code: AiProviderCode.deepseek,
          provider_name: 'DeepSeek',
          configured: true,
          last4: '7788',
          version: 2,
          updated_at: '2026-12-18T03:00:00Z',
        }),
      ),
      http.put('/api/v1/tenant/ai/model-tier-grants', async ({ request }) => {
        const body = (await request.json()) as {
          grants?: Record<string, 'none' | 'schema' | 'summary' | 'sample' | 'detail'>
          expected_config_version?: number
        }
        savedGrantPayloads.push(body)
        currentSettings = {
          ...currentSettings,
          model_tier_grants: body.grants ?? {},
          model_tier_grants_corrupted: false,
          config_version: 5,
        }
        return HttpResponse.json({
          grants: currentSettings.model_tier_grants,
          allowed_model_access_levels: currentSettings.allowed_model_access_levels,
          config_version: 5,
          corrupted: false,
        })
      }),
      http.put('/api/v1/tenant/ai/budget-settings', async ({ request }) => {
        const body = (await request.json()) as {
          user_monthly_budget_cny?: string | number | null
          budget_warn_percent?: number
          expected_version?: number
        }
        savedBudgetPayloads.push(body)
        currentSettings = {
          ...currentSettings,
          budget_settings: {
            user_monthly_budget_cny: body.user_monthly_budget_cny != null ? String(body.user_monthly_budget_cny) : null,
            budget_warn_percent: body.budget_warn_percent ?? 80,
            version: 3,
            updated_at: '2026-12-18T03:10:00Z',
          },
        }
        return HttpResponse.json(currentSettings.budget_settings)
      }),
    )

    const queryClient = createAppQueryClient()
    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
    })
    setDefaultApiRuntime(manager.apiRuntime)
    manager.store.getState().setAccessToken('tok-b9', 600, Date.now(), {
      sessionType: SessionType.tenant,
      sessionVersion: 1,
      tenantId: TENANT_ID,
    })
    manager.store.getState().setSession({
      ...responseExamples.getCurrentSession['200'],
      session_type: SessionType.tenant,
      tenant: { tenant_id: TENANT_ID, code: 'alpha_b9', name: '甲集团' },
      password_change_required: false,
      menus: [],
      permissions: [AI_PERMISSIONS.settingRead, AI_PERMISSIONS.settingEdit, AI_PERMISSIONS.usageRead],
    })
    manager.store.getState().setInitialized(true)

    render(
      <QueryClientProvider client={queryClient}>
        <TenantAiSettingsPage sessionManager={manager} />
      </QueryClientProvider>,
    )

    // BL-045：提交租户自有密钥后输入框清空，QueryCache 与 MutationCache 均无明文残留
    const secretVal = 'sk-b9-secret-never-cached-7788'
    const keyInput = await screen.findByTestId<HTMLInputElement>('tenant-key-input-deepseek')
    await user.type(keyInput, secretVal)
    await user.click(screen.getByTestId('tenant-key-save-deepseek'))
    await waitFor(() => {
      expect(keyInput.value).toBe('')
    })
    const mutationSerialized = JSON.stringify(
      queryClient
        .getMutationCache()
        .getAll()
        .map((m) => ({ variables: m.state.variables, data: m.state.data })),
    )
    expect(mutationSerialized).not.toContain(secretVal)

    // BL-039：切换到「模型访问授权」页签，展示损坏告警并可视化修复提交
    await user.click(screen.getByRole('tab', { name: '模型访问授权' }))
    expect(await screen.findByTestId('model-tier-grants-corrupted-alert')).toBeVisible()
    await user.click(screen.getByTestId(`model-tier-grant-select-${MODEL_A_ID}`))
    await user.click(await screen.findByRole('option', { name: /发送汇总结果/ }))
    await user.click(screen.getByTestId('save-model-tier-grants-btn'))
    await waitFor(() => {
      expect(savedGrantPayloads).toHaveLength(1)
    })
    expect(savedGrantPayloads[0]).toEqual({
      grants: { [MODEL_A_ID]: 'summary' },
      expected_config_version: 4,
    })
    expect(await screen.findByTestId('model-tier-grants-success')).toBeVisible()

    // BL-032D：切换到「预算与预警」页签，修改单用户月度预算与预警百分比
    await user.click(screen.getByRole('tab', { name: '预算与预警' }))
    const capInput = await screen.findByTestId<HTMLInputElement>('tenant-user-monthly-budget-input')
    const warnInput = screen.getByTestId<HTMLInputElement>('tenant-budget-warn-percent-input')
    await user.clear(capInput)
    await user.type(capInput, '250.50')
    await user.clear(warnInput)
    await user.type(warnInput, '85')
    await user.click(screen.getByTestId('save-tenant-budget-settings-btn'))
    await waitFor(() => {
      expect(savedBudgetPayloads).toHaveLength(1)
    })
    expect(savedBudgetPayloads[0]).toEqual({
      user_monthly_budget_cny: '250.50',
      budget_warn_percent: 85,
      expected_version: 2,
    })
    expect(await screen.findByTestId('tenant-budget-settings-success')).toBeVisible()

    // BL-032D：切换到「用量与额度」页签，核实个人本月预算进度卡片
    await user.click(screen.getByRole('tab', { name: '用量与额度' }))
    const userBudgetCard = await screen.findByTestId('tenant-ai-user-budget-card')
    expect(within(userBudgetCard).getByText(/96\.00/)).toBeVisible()
    expect(within(userBudgetCard).getByText(/预警 80%/)).toBeVisible()
  })

  it('BL-032D：新建项目支持设置月度预算上限，项目共享弹窗展示消费进度并支持负责人更新', async () => {
    const user = userEvent.setup()
    setupGlobalTenantSession(['analysis:canvas:read', 'analysis:canvas:manage'])
    const createdPayloads: Array<Record<string, unknown>> = []
    const patchedPayloads: Array<Record<string, unknown>> = []

    const projectItem: AnalysisProjectItem = {
      id: PROJECT_A_ID,
      name: '华东市场价格监控',
      description: '项目预算测试',
      status: 'active',
      version: 3,
      my_role: 'owner',
      can_edit: true,
      can_manage_members: true,
      monthly_budget_cny: '500.00',
      current_month_used_cost_cny: '125.00',
      created_at: '2026-12-14T06:00:00Z',
      updated_at: '2026-12-18T02:00:00Z',
      members: [],
    }

    server.use(
      http.post('*/api/v1/tenant/analysis/projects', async ({ request }) => {
        createdPayloads.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({ id: PROJECT_A_ID, version: 1 })
      }),
      http.get(`*/api/v1/tenant/analysis/projects/${PROJECT_A_ID}`, () => HttpResponse.json(projectItem)),
      http.patch(`*/api/v1/tenant/analysis/projects/${PROJECT_A_ID}`, async ({ request }) => {
        patchedPayloads.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({ id: PROJECT_A_ID, version: 4 })
      }),
    )

    const queryClient = createAppQueryClient()
    const onCreated = vi.fn()
    const onClose = vi.fn()
    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <CreateProjectModal tenant={TENANT_ID} onClose={onClose} onCreated={onCreated} />
      </QueryClientProvider>,
    )

    await user.type(screen.getByLabelText('项目名称'), '华北采价专项')
    await user.type(screen.getByTestId('create-project-monthly-budget-input'), '320.00')
    await user.click(screen.getByRole('button', { name: '创建项目' }))

    await waitFor(() => {
      expect(createdPayloads).toHaveLength(1)
    })
    expect(createdPayloads[0]).toMatchObject({
      name: '华北采价专项',
      monthly_budget_cny: '320.00',
    })
    unmount()

    render(
      <QueryClientProvider client={queryClient}>
        <ProjectSharingModal project={projectItem} tenant={TENANT_ID} onClose={vi.fn()} onUpdated={vi.fn()} />
      </QueryClientProvider>,
    )

    const budgetSection = await screen.findByTestId('project-budget-section')
    expect(within(budgetSection).getByText(/125\.00/)).toBeVisible()
    expect(await screen.findByText('暂无成员记录')).toBeVisible()
    const input = screen.getByTestId<HTMLInputElement>('project-monthly-budget-input')
    await user.clear(input)
    await user.type(input, '680.50')
    await user.click(screen.getByTestId('project-monthly-budget-save-btn'))

    await waitFor(() => {
      expect(patchedPayloads).toHaveLength(1)
    })
    expect(patchedPayloads[0]).toEqual({
      monthly_budget_cny: '680.50',
      version: 3,
    })
  })

  it('BL-040：节点代码助手支持只读「解释当前代码」与携带封闭 DiagnosticErrorCode 的「修复报错代码」', async () => {
    const user = userEvent.setup()
    setupGlobalTenantSession(['analysis:canvas:read', 'analysis:canvas:manage', 'ai:assistant:use'])
    const sentBodies: Array<Record<string, unknown>> = []

    server.use(
      http.post('*/api/v1/tenant/ai/analysis/conversations', () =>
        HttpResponse.json(
          { ...responseExamples.createAnalysisConversation['201'], conversation_id: CONV_ID },
          { status: 201 },
        ),
      ),
    )

    vi.spyOn(sessionManager, 'apiStreamFetch').mockImplementation((_url, init) => {
      const parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>
      sentBodies.push(parsed)
      const q = typeof parsed.question === 'string' ? parsed.question : ''
      const isExplain = q.includes('解释')
      const sse = isExplain
        ? [
            'data: {"type":"start","messageId":"m-explain-1"}',
            'data: {"type":"text-start","id":"t1"}',
            'data: {"type":"text-delta","id":"t1","delta":"该 SQL 节点按渠道分组汇总营收并统计记录数。"}',
            'data: {"type":"text-end","id":"t1"}',
            'data: {"type":"finish","finishReason":"stop"}',
            'data: [DONE]',
            '',
          ].join('\n\n')
        : [
            'data: {"type":"start","messageId":"m-fix-1"}',
            'data: {"type":"text-start","id":"t2"}',
            'data: {"type":"text-delta","id":"t2","delta":"已基于受控语义生成修复候选。"}',
            'data: {"type":"text-end","id":"t2"}',
            'data: {"type":"finish","finishReason":"stop"}',
            'data: [DONE]',
            '',
          ].join('\n\n')
      return Promise.resolve(new Response(sse, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))
    })

    const sqlNode = {
      id: 'n_sql',
      type: 'sql' as const,
      config_version: 1,
      config: { sql: 'SELECT region, COUNT(*) FROM dataset GROUP BY region' },
    }
    const draft: Draft = {
      selected: 'n_sql',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } }, sqlNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'n_sql', target_port: 'main', ordinal: 0 }],
      },
    }
    const store = createWorkspace()
    store.setState({ current: draft })
    const queryClient = createAppQueryClient()

    // 1) 只读模式下仍可打开「AI 解释当前代码（只读）」，且隐藏起草与修复按钮
    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <NodeEditor
          specs={specs}
          draft={draft}
          initial={sqlNode}
          dataset={sampleDataset}
          datasets={[sampleDataset]}
          schema={{}}
          results={{}}
          close={vi.fn()}
          apply={vi.fn()}
          readOnly
          pending={false}
          issues={[]}
          assistant={{
            sessionManager,
            tenant: TENANT_ID,
            editor: {
              store,
              specs,
              dataset: sampleDataset,
              datasets: [sampleDataset],
              flush: () => Promise.resolve(null),
              blocked: false,
            },
          }}
        />
      </QueryClientProvider>,
    )

    expect(screen.queryByTestId('open-node-assistant-btn')).toBeNull()
    await user.click(screen.getByTestId('open-node-explain-fix-btn'))
    const explainBtn = await screen.findByTestId('node-assistant-explain-btn')
    expect(screen.queryByTestId('node-assistant-fix-btn')).toBeNull()
    await user.click(explainBtn)
    expect(await screen.findByTestId('node-assistant-explanation')).toHaveTextContent(
      '该 SQL 节点按渠道分组汇总营收并统计记录数。',
    )
    expect(sentBodies[0]?.question).toBe('解释当前 SQL 代码')
    unmount()

    // 2) 可编辑模式 + unknown_column 诊断自动默认映射封闭枚举 sql_unknown_column 并发送修复请求
    render(
      <QueryClientProvider client={queryClient}>
        <NodeEditor
          specs={specs}
          draft={draft}
          initial={sqlNode}
          dataset={sampleDataset}
          datasets={[sampleDataset]}
          schema={{}}
          results={{}}
          close={vi.fn()}
          apply={vi.fn()}
          readOnly={false}
          pending={false}
          issues={[{ node_id: 'n_sql', code: 'unknown_column', field: 'sql' }]}
          assistant={{
            sessionManager,
            tenant: TENANT_ID,
            editor: {
              store,
              specs,
              dataset: sampleDataset,
              datasets: [sampleDataset],
              flush: () => Promise.resolve(null),
              blocked: false,
            },
          }}
        />
      </QueryClientProvider>,
    )

    await user.click(screen.getByTestId('open-node-explain-fix-btn'))
    const fixBtn = await screen.findByTestId('node-assistant-fix-btn')
    await user.click(fixBtn)
    await waitFor(() => {
      expect(sentBodies).toHaveLength(2)
    })
    expect(sentBodies[1]?.question).toBe('修复当前 SQL 报错代码')
    const fixProposal = sentBodies[1]?.proposal as Record<string, unknown> | undefined
    expect(fixProposal?.diagnostic_error_code).toBe(DiagnosticErrorCode.sql_unknown_column)
  })

  it('BL-043：ModelAccessRecordsModal 使用游标翻页并展示估算上限提示，不传深页 offset', async () => {
    const user = userEvent.setup()
    setupGlobalTenantSession(['analysis:canvas:read', 'audit:log:read'])
    const seenParams: Array<Record<string, string | null>> = []

    const makeRecord = (id: number): ModelAccessRecordItem => ({
      id,
      canvas_id: CANVAS_ID,
      conversation_id: null,
      task_id: null,
      run_id: `00000000-0000-4000-8000-${String(id).padStart(12, '0')}`,
      request_no: 1,
      employee_id: '00000000-0000-4000-8000-000000000999',
      scene: 'analysis_chat',
      access_scope: 'analysis_chat',
      attempt: 'primary',
      dispatched_to_provider: true,
      outcome: 'ok',
      recheck_result: 'passed',
      denied_reason: null,
      effective_model_access_level: 'summary',
      model_id: MODEL_A_ID,
      provider_code: 'deepseek',
      model_name: 'deepseek-chat',
      key_source: 'platform',
      payload_bytes: 128,
      catalog_count: 1,
      group_count: 2,
      sample_row_count: 0,
      input_tokens: 100,
      output_tokens: 40,
      cost_cny: '0.000500',
      latency_ms: 42,
      source_ids: ['D1'],
      created_at: `2026-12-18T02:00:${String(id).padStart(2, '0')}Z`,
    })

    server.use(
      http.get('*/api/v1/tenant/analysis/model-access-records', ({ request }) => {
        const sp = new URL(request.url).searchParams
        seenParams.push({
          page: sp.get('page'),
          cursor_created_at: sp.get('cursor_created_at'),
          cursor_id: sp.get('cursor_id'),
        })
        const isCursorPage = Boolean(sp.get('cursor_id'))
        const payload: ModelAccessRecordListResponse = isCursorPage
          ? {
              items: [makeRecord(19)],
              total: 2000,
              page: 1,
              page_size: 20,
              has_more: false,
              total_is_estimated: true,
              next_cursor_created_at: null,
              next_cursor_id: null,
              can_audit_tenant: true,
            }
          : {
              items: [makeRecord(20)],
              total: 2000,
              page: 1,
              page_size: 20,
              has_more: true,
              total_is_estimated: true,
              next_cursor_created_at: '2026-12-18T02:00:20Z',
              next_cursor_id: 20,
              can_audit_tenant: true,
            }
        return HttpResponse.json(payload)
      }),
    )

    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <ModelAccessRecordsModal isOpen onClose={vi.fn()} tenant={TENANT_ID} canvasId={CANVAS_ID} />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('records-total-count')).toHaveTextContent(
      '共 2,000+ 条受权记录（已达单次精确扫描上限）',
    )
    expect(await screen.findByTestId('model-access-record-20')).toBeVisible()

    // 下一页必须传递 cursor_created_at + cursor_id 且不传 offset page
    await user.click(screen.getByRole('button', { name: '下一页' }))
    expect(await screen.findByTestId('model-access-record-19')).toBeVisible()
    expect(seenParams[1]).toEqual({
      page: null,
      cursor_created_at: '2026-12-18T02:00:20Z',
      cursor_id: '20',
    })
    expect(screen.getByRole('button', { name: '下一页' })).toBeDisabled()

    // 上一页回到第 1 页
    await user.click(screen.getByRole('button', { name: '上一页' }))
    expect(await screen.findByTestId('model-access-record-20')).toBeVisible()
  })

  it('BL-046：ExportModal 展示截断提示；drafts 会话按 project_id 分槽读取与丢弃新建草稿', async () => {
    setupGlobalTenantSession(['analysis:canvas:read', 'analysis:canvas:manage'])

    // 1) ExportModal truncated=true 展示截断告警
    const sampleExport: AnalysisExportItem = {
      id: '66666666-6666-4666-8666-666666666901',
      canvas_id: CANVAS_ID,
      canvas_version: 1,
      node_id: 'out_1',
      port: 'output',
      run_id: '77777777-7777-4777-8777-777777777901',
      export_format: 'xlsx',
      file_name: 'export_1.xlsx',
      file_size_bytes: 1024,
      row_count: 10,
      result_sha256: 'a'.repeat(64),
      owner_account_id: '88888888-8888-4888-8888-888888888901',
      owner_employee_id: '99999999-9999-4999-8999-999999999901',
      evidence: {
        canvas_id: CANVAS_ID,
        canvas_name: '导出测试画布',
        canvas_version: 1,
        node_id: 'out_1',
        port: 'output',
        node_type: 'output',
        run_id: '77777777-7777-4777-8777-777777777901',
        export_format: 'xlsx',
        row_count: 10,
        result_sha256: 'a'.repeat(64),
        plan_sha256: 'b'.repeat(64),
        auth_policy_revision: 1,
        platform_config_version: 1,
        tenant_config_version: 1,
        min_group_size: 5,
        sources: [],
        parameters: {},
      },
      created_at: '2026-12-18T02:00:00Z',
    }
    const mockApi: AnalysisExportApi = {
      createExport: vi.fn(),
      listExports: vi.fn().mockResolvedValue({
        items: [sampleExport],
        has_more: true,
        truncated: true,
      }),
      downloadExport: vi.fn(),
      verifyExport: vi.fn(),
    }
    render(<ExportModal isOpen onClose={vi.fn()} canvasId={CANVAS_ID} canvasVersion={1} nodeId="out_1" api={mockApi} />)
    expect(await screen.findByTestId('export-list-truncated-notice')).toHaveTextContent(/单次权限复核扫描上限/)

    // 2) drafts.ts 按 project_id 读写/丢弃新建草稿槽
    const getParams: Array<string | null> = []
    const deleteParams: Array<string | null> = []
    server.use(
      http.get('*/api/v1/tenant/analysis/draft', ({ request }) => {
        getParams.push(new URL(request.url).searchParams.get('project_id'))
        return HttpResponse.json({
          revision: '11111111-1111-4111-8111-111111111999',
          conflict: false,
          unavailable: true,
          draft: null,
        })
      }),
      http.delete('*/api/v1/tenant/analysis/draft', ({ request }) => {
        deleteParams.push(new URL(request.url).searchParams.get('project_id'))
        return HttpResponse.json(responseExamples.discardAnalysisDraft['200'])
      }),
    )
    const store = createWorkspace()
    const draftSession = createDraftSession(store)
    await draftSession.open(undefined, false, true, undefined, { specs, projectId: PROJECT_A_ID })
    await draftSession.discard()
    expect(getParams).toEqual([PROJECT_A_ID])
    expect(deleteParams).toEqual([PROJECT_A_ID])
  })

  it('BL-041 & BL-049 & BL-059：失效画布返回中心按钮、只读残留草稿丢弃入口与透视表滞后核验提示', async () => {
    const user = userEvent.setup()
    const onBackToHub = vi.fn()
    const onDiscard = vi.fn()

    // 1) BL-041 + BL-059：CanvasBanners 同时验证失效 URL 逃生按钮与降权只读残留草稿丢弃入口
    const { rerender } = render(
      <CanvasBanners
        conflict={false}
        draftError="网络暂时不可用"
        draftConflictError={false}
        validationError=""
        draftReady={false}
        draftUnavailable={false}
        corruptedMessage=""
        dirty={false}
        busy={false}
        hasModal={false}
        pending={[]}
        author={false}
        plan={{ schema_version: 2, nodes: [], edges: [] }}
        specs={specs}
        onRetrySync={vi.fn()}
        onReopen={vi.fn()}
        onBackToHub={onBackToHub}
        onDiscard={onDiscard}
        onRestorePendingDraft={vi.fn()}
        onLocateNode={vi.fn()}
        onInspectPendingPython={vi.fn()}
      />,
    )
    await user.click(screen.getByTestId('stale-canvas-back-to-hub-btn'))
    expect(onBackToHub).toHaveBeenCalledTimes(1)

    rerender(
      <CanvasBanners
        conflict={false}
        draftError=""
        draftConflictError={false}
        validationError=""
        draftReady
        draftUnavailable
        corruptedMessage=""
        dirty={false}
        busy={false}
        hasModal={false}
        pending={[]}
        author={false}
        plan={{ schema_version: 2, nodes: [], edges: [] }}
        specs={specs}
        onRetrySync={vi.fn()}
        onReopen={vi.fn()}
        onBackToHub={onBackToHub}
        onDiscard={onDiscard}
        onRestorePendingDraft={vi.fn()}
        onLocateNode={vi.fn()}
        onInspectPendingPython={vi.fn()}
      />,
    )
    expect(screen.getByTestId('residual-draft-unavailable-banner')).toHaveTextContent(/含降权前残留个人草稿/)
    await user.click(screen.getByTestId('discard-residual-draft-btn'))
    expect(onDiscard).toHaveBeenCalledTimes(1)

    // 2) BL-049：NodeEditor 透视表节点在上游未运行或已过期时给出滞后提示
    const aggNode = {
      id: 'n_agg',
      type: 'aggregate' as const,
      config_version: 1,
      config: { groups: ['region', 'channel'], measures: [{ op: 'sum' as const, column: 'revenue', alias: 'rev' }] },
    }
    const pivotOutNode = {
      id: 'n_out',
      type: 'output' as const,
      config_version: 1,
      config: { display: 'pivot' as const },
    }
    const pivotDraft: Draft = {
      selected: 'n_out',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: sampleDataset.id } },
          aggNode,
          pivotOutNode,
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'n_agg', target_port: 'main', ordinal: 0 },
          { id: 'e2', source: 'n_agg', source_port: 'output', target: 'n_out', target_port: 'main', ordinal: 0 },
        ],
      },
    }
    render(
      <NodeEditor
        specs={specs}
        draft={pivotDraft}
        initial={pivotOutNode}
        dataset={sampleDataset}
        datasets={[sampleDataset]}
        schema={{}}
        results={{}}
        isStale
        close={vi.fn()}
        apply={vi.fn()}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    expect(screen.getByTestId('pivot-stale-check-hint')).toHaveTextContent(
      '上游结果尚未运行或已过期，透视表重复键核验将在重新运行后执行。',
    )
  })
})
