import { QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, test } from 'vitest'

import { ErrorCode, SessionType, type AnalysisQuotasSummaryResponse } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { AnalysisQuotasCard } from '@/features/analysis/AnalysisQuotasCard'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const TENANT = {
  tenant_id: '00000000-0000-4000-8000-000000000011',
  code: 'acme',
  name: '极客分析集团',
}

function makeQuotasResponse(overrides: Partial<AnalysisQuotasSummaryResponse> = {}): AnalysisQuotasSummaryResponse {
  return {
    plan_code: 'enterprise_analytics',
    plan_name: '企业分析版',
    max_analysis_projects: 50,
    max_analysis_concurrent_runs: 6,
    effective_concurrent_runs_limit: 6,
    max_analysis_schedules: 20,
    max_analysis_share_links: 20,
    analysis_history_retention_days: 180,
    external_sharing_enabled: false,
    external_embed_enabled: false,
    items: [
      {
        key: 'analysis_projects',
        label: '分析项目',
        used: 12,
        limit: 50,
        remaining: 38,
        unit: '个',
        exceeded: false,
      },
      {
        key: 'analysis_concurrent_runs',
        label: '并发运行',
        used: 2,
        limit: 6,
        remaining: 4,
        unit: '个',
        exceeded: false,
      },
      {
        key: 'analysis_schedules',
        label: '后台调度',
        used: 5,
        limit: 20,
        remaining: 15,
        unit: '个',
        exceeded: false,
      },
      {
        key: 'analysis_share_links',
        label: '有效外链',
        used: 4,
        limit: 20,
        remaining: 16,
        unit: '条',
        exceeded: false,
      },
    ],
    fairness: {
      global_max_concurrent: 16,
      active_total: 4,
      queued_total: 0,
      tenant_active: 2,
      tenant_queued: 0,
      effective_tenant_limit: 6,
    },
    ...overrides,
  }
}

const server = setupServer(...handlers)

function setupTenantSession() {
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: TENANT.tenant_id,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: TENANT,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read'],
  }
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  server.use(
    http.get('*/api/v1/session/me', () => HttpResponse.json(session, { status: 200 })),
    http.get('*/api/v1/tenant/announcements/pending', () =>
      HttpResponse.json({ items: [], total: 0 }, { status: 200 }),
    ),
  )
}

function renderCard(options?: { compact?: boolean; withSibling?: boolean }) {
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <div>
        <AnalysisQuotasCard compact={options?.compact} />
        {options?.withSibling ? <div data-testid="workbench-main">分析工作台主体内容</div> : null}
      </div>
    </QueryClientProvider>,
  )
}

describe('AnalysisQuotasCard 分析商业配额与公平并发概览卡', () => {
  beforeAll(() => {
    server.listen({ onUnhandledFrame: 'error' })
  })

  afterEach(() => {
    server.resetHandlers()
    act(() => {
      sessionManager.store.getState().reset()
    })
    setDefaultApiRuntime(null)
  })

  afterAll(() => {
    server.close()
  })

  test('正常渲染加载骨架态、商业套餐名称、历史留存天数、4 项资源配额与语义进度条', async () => {
    setupTenantSession()
    let releaseRequest: (() => void) | null = null
    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', async () => {
        await new Promise<void>((resolve) => {
          releaseRequest = resolve
        })
        return HttpResponse.json(makeQuotasResponse(), { status: 200 })
      }),
    )

    renderCard()

    expect(screen.getByTestId('analysis-quotas-loading')).toHaveAttribute('aria-busy', 'true')
    await waitFor(() => {
      expect(releaseRequest).not.toBeNull()
    })

    act(() => {
      releaseRequest?.()
    })

    const card = await screen.findByTestId('analysis-quotas-card')
    expect(within(card).getByText('企业分析版')).toBeInTheDocument()
    expect(within(card).getByText('历史留存 180 天')).toBeInTheDocument()
    expect(within(card).getByText('外链：默认关闭')).toBeInTheDocument()

    // 4 项资源配额与剩余额度
    expect(within(card).getByText('12 / 50 个')).toBeInTheDocument()
    expect(within(card).getByText('剩余 38 个')).toBeInTheDocument()
    expect(within(card).getByText('2 / 6 个')).toBeInTheDocument()
    expect(within(card).getByText('剩余 4 个')).toBeInTheDocument()
    expect(within(card).getByText('5 / 20 个')).toBeInTheDocument()
    expect(within(card).getByText('剩余 15 个')).toBeInTheDocument()
    expect(within(card).getByText('4 / 20 条')).toBeInTheDocument()
    expect(within(card).getByText('剩余 16 条')).toBeInTheDocument()

    // 4 条语义进度条的无障碍属性与宽度
    const bars = within(card).getAllByRole('progressbar')
    expect(bars).toHaveLength(4)
    expect(within(card).getByRole('progressbar', { name: '分析项目配额用量' })).toHaveAttribute('aria-valuenow', '12')
    expect(within(card).getByRole('progressbar', { name: '分析项目配额用量' })).toHaveAttribute('aria-valuemax', '50')
    expect(within(card).getByRole('progressbar', { name: '有效外链配额用量' })).toHaveAttribute('aria-valuenow', '4')
    expect(within(card).getByRole('progressbar', { name: '有效外链配额用量' })).toHaveAttribute('aria-valuemax', '20')
  })

  test('超限 exceeded 警示态：满额、超限与上限为 0 的未开放配额均高亮状态标识', async () => {
    setupTenantSession()
    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(
          makeQuotasResponse({
            max_analysis_share_links: 0,
            items: [
              {
                key: 'analysis_projects',
                label: '分析项目',
                used: 50,
                limit: 50,
                remaining: 0,
                unit: '个',
                exceeded: true,
              },
              {
                key: 'analysis_concurrent_runs',
                label: '并发运行',
                used: 7,
                limit: 6,
                remaining: 0,
                unit: '个',
                exceeded: true,
              },
              {
                key: 'analysis_schedules',
                label: '后台调度',
                used: 16,
                limit: 20,
                remaining: 4,
                unit: '个',
                exceeded: false,
              },
              {
                key: 'analysis_share_links',
                label: '有效外链',
                used: 0,
                limit: 0,
                remaining: 0,
                unit: '条',
                exceeded: true,
              },
            ],
          }),
          { status: 200 },
        ),
      ),
    )

    renderCard()

    const card = await screen.findByTestId('analysis-quotas-card')
    const projectsTile = card.querySelector('[data-quota-key="analysis_projects"]')
    const runsTile = card.querySelector('[data-quota-key="analysis_concurrent_runs"]')
    const schedulesTile = card.querySelector('[data-quota-key="analysis_schedules"]')
    const shareTile = card.querySelector('[data-quota-key="analysis_share_links"]')

    expect(projectsTile).toHaveAttribute('data-exceeded', 'true')
    expect(within(projectsTile as HTMLElement).getByText('已达上限')).toBeInTheDocument()
    expect(within(projectsTile as HTMLElement).getByText('50 / 50 个')).toBeInTheDocument()

    expect(runsTile).toHaveAttribute('data-exceeded', 'true')
    expect(within(runsTile as HTMLElement).getByText('已超限')).toBeInTheDocument()
    expect(within(runsTile as HTMLElement).getByText('7 / 6 个')).toBeInTheDocument()

    expect(schedulesTile).toHaveAttribute('data-exceeded', 'false')
    expect(within(schedulesTile as HTMLElement).getByText('接近上限')).toBeInTheDocument()

    expect(shareTile).toHaveAttribute('data-exceeded', 'true')
    expect(within(shareTile as HTMLElement).getByText('未开放')).toBeInTheDocument()
    expect(within(shareTile as HTMLElement).getByText('套餐上限为 0')).toBeInTheDocument()
  })

  test('外部只读分享与受控嵌入三种状态徽章：默认关闭 / 仅链接 / 链接 + 嵌入', async () => {
    const cases: Array<{ sharing: boolean; embed: boolean; expectedLabel: string }> = [
      { sharing: false, embed: false, expectedLabel: '外链：默认关闭' },
      { sharing: true, embed: false, expectedLabel: '外链：仅链接' },
      { sharing: true, embed: true, expectedLabel: '外链：链接 + 嵌入' },
    ]

    for (const scenario of cases) {
      setupTenantSession()
      server.use(
        http.get('*/api/v1/tenant/analysis/quotas', () =>
          HttpResponse.json(
            makeQuotasResponse({
              external_sharing_enabled: scenario.sharing,
              external_embed_enabled: scenario.embed,
            }),
            { status: 200 },
          ),
        ),
      )

      const view = renderCard({ compact: true })
      try {
        const card = await screen.findByTestId('analysis-quotas-card')
        expect(card).toHaveAttribute('data-compact', 'true')
        expect(within(card).getByText(scenario.expectedLabel)).toBeInTheDocument()
      } finally {
        view.unmount()
        act(() => {
          sessionManager.store.getState().reset()
        })
      }
    }
  })

  test('多租户公平并发调度快照：展示生效并发上限 vs 套餐上限、当前活跃与排队等待计数', async () => {
    setupTenantSession()
    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(
          makeQuotasResponse({
            max_analysis_concurrent_runs: 10,
            effective_concurrent_runs_limit: 4,
            fairness: {
              global_max_concurrent: 16,
              active_total: 12,
              queued_total: 5,
              tenant_active: 4,
              tenant_queued: 3,
              effective_tenant_limit: 4,
            },
          }),
          { status: 200 },
        ),
      ),
    )

    renderCard()

    const snapshot = await screen.findByTestId('analysis-fairness-snapshot')
    expect(within(snapshot).getByText('公平并发调度')).toBeInTheDocument()
    expect(within(snapshot).getByText('生效并发上限 4 个')).toBeInTheDocument()
    expect(within(snapshot).getByText('套餐并发上限 10 个')).toBeInTheDocument()
    expect(within(snapshot).getByText('受系统单租户并发配置约束')).toBeInTheDocument()
    expect(within(snapshot).getByText('当前活跃 4 个')).toBeInTheDocument()
    expect(within(snapshot).getByText('排队等待 3 个')).toBeInTheDocument()
    expect(within(snapshot).getByText('全局活跃 12 / 16 · 全局排队 5')).toBeInTheDocument()
  })

  test('加载失败时按错误码提示中文文案（不泄露原始 message），点击重试成功恢复展示', async () => {
    const user = userEvent.setup()
    setupTenantSession()
    let calls = 0

    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () => {
        calls += 1
        if (calls === 1) {
          return HttpResponse.json(
            {
              code: ErrorCode.INTERNAL_ERROR,
              message: 'RAW_INTERNAL_QUOTA_ERROR_MUST_NOT_LEAK',
              detail: null,
            },
            { status: 500 },
          )
        }
        return HttpResponse.json(makeQuotasResponse({ plan_name: '旗舰分析版' }), { status: 200 })
      }),
    )

    renderCard()

    const errorCard = await screen.findByTestId('analysis-quotas-error')
    expect(within(errorCard).getByText('服务暂时异常，未能获取分析配额概览，请稍后重试')).toBeInTheDocument()
    expect(screen.queryByText('RAW_INTERNAL_QUOTA_ERROR_MUST_NOT_LEAK')).not.toBeInTheDocument()

    await user.click(within(errorCard).getByRole('button', { name: '重试' }))

    const card = await screen.findByTestId('analysis-quotas-card')
    expect(within(card).getByText('旗舰分析版')).toBeInTheDocument()
    expect(calls).toBe(2)
  })

  test('权限不足 403 时静默隐藏，不显示报错且不阻断工作台其他内容', async () => {
    setupTenantSession()
    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(
          {
            code: ErrorCode.PERMISSION_DENIED,
            message: '缺少分析操作权限',
            detail: null,
          },
          { status: 403 },
        ),
      ),
    )

    renderCard({ withSibling: true })

    await waitFor(() => {
      expect(screen.queryByTestId('analysis-quotas-loading')).not.toBeInTheDocument()
    })
    expect(screen.queryByTestId('analysis-quotas-card')).not.toBeInTheDocument()
    expect(screen.queryByTestId('analysis-quotas-error')).not.toBeInTheDocument()
    expect(screen.getByTestId('workbench-main')).toHaveTextContent('分析工作台主体内容')
  })
})
