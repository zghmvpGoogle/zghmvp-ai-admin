import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnalysisRuleKind,
  ErrorCode,
  SessionType,
  type AnalysisProjectItem,
  type RuleImpactReport,
  type RuleSetCreate,
  type RuleSetItem,
  type RuleVersionDiff,
  type RuleVersionPublish,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { RulesLibraryPage } from '@/features/analysis-deliverables/rules/RulesLibraryPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const tenant = { tenant_id: '00000000-0000-4000-8000-000000000001', code: 'alpha', name: '甲集团' }
const ownerId = '00000000-0000-4000-8000-000000000801'
const projectId = '00000000-0000-4000-8000-000000000401'
const ruleSetId = '00000000-0000-4000-8000-000000000501'
const createdRuleSetId = '00000000-0000-4000-8000-000000000502'
const canvasId = '00000000-0000-4000-8000-000000000601'
const subflowId = '00000000-0000-4000-8000-000000000602'
const derivedId = '00000000-0000-4000-8000-000000000603'
const reportId = '00000000-0000-4000-8000-000000000604'

const sampleProject: AnalysisProjectItem = {
  id: projectId,
  name: '华东市场治理项目',
  description: '跨渠道口径统一治理',
  status: 'active',
  version: 1,
  my_role: 'owner',
  can_edit: true,
  can_manage_members: true,
  created_at: '2026-12-10T06:00:00Z',
  updated_at: '2026-12-15T06:00:00Z',
}

const baseRuleSet: RuleSetItem = {
  id: ruleSetId,
  project_id: projectId,
  name: '区域名称标准化映射',
  description: '统一历史表与外部渠道中的区域简称',
  rule_kind: AnalysisRuleKind.value_mapping,
  latest_version: 2,
  version: 2,
  owner_employee_id: ownerId,
  can_edit: true,
  latest_rules_sha256: 'a'.repeat(64),
  latest_rules: [
    {
      rule_id: 'region_east',
      kind: 'value_mapping',
      sources: ['华东区', '华东大区'],
      target: '华东',
      case_sensitive: true,
      priority: 10,
      note: '合并历史大区简称',
    },
  ],
  versions: [
    {
      id: '00000000-0000-4000-8000-000000000511',
      rule_set_id: ruleSetId,
      version_no: 1,
      change_note: '初始化 v1 区域映射',
      rules: [
        {
          rule_id: 'region_east',
          kind: 'value_mapping',
          source: '华东区',
          target: '华东',
          case_sensitive: true,
          priority: 10,
          note: '初始口径',
        },
      ],
      rules_sha256: '1'.repeat(64),
      published_by_employee_id: ownerId,
      created_at: '2026-12-11T08:00:00Z',
    },
    {
      id: '00000000-0000-4000-8000-000000000512',
      rule_set_id: ruleSetId,
      version_no: 2,
      change_note: '补充华东大区同义词',
      rules: [
        {
          rule_id: 'region_east',
          kind: 'value_mapping',
          sources: ['华东区', '华东大区'],
          target: '华东',
          case_sensitive: true,
          priority: 10,
          note: '合并历史大区简称',
        },
      ],
      rules_sha256: 'a'.repeat(64),
      published_by_employee_id: ownerId,
      created_at: '2026-12-15T08:00:00Z',
    },
  ],
  created_at: '2026-12-11T08:00:00Z',
  updated_at: '2026-12-15T08:00:00Z',
}

const sampleDiff: RuleVersionDiff = {
  rule_set_id: ruleSetId,
  rule_set_name: '区域名称标准化映射',
  from_version: 1,
  to_version: 2,
  rules_sha256_equal: false,
  from_rules_sha256: '1'.repeat(64),
  to_rules_sha256: 'a'.repeat(64),
  from_change_note: '初始化 v1 区域映射',
  to_change_note: '补充华东大区同义词',
  added: [
    {
      key: 'region_south',
      kind: 'value_mapping',
      change_type: 'added',
      before: null,
      after: { rule_id: 'region_south', kind: 'value_mapping', source: '华南区', target: '华南' },
      explanation: '新增映射：将「华南区」归一化为标准值「华南」',
    },
  ],
  removed: [],
  modified: [
    {
      key: 'region_east',
      kind: 'value_mapping',
      change_type: 'modified',
      before: { rule_id: 'region_east', kind: 'value_mapping', source: '华东区', target: '华东' },
      after: { rule_id: 'region_east', kind: 'value_mapping', sources: ['华东区', '华东大区'], target: '华东' },
      explanation: '扩展同义来源：新增「华东大区」并入标准值「华东」',
    },
  ],
  impact_summary: '共新增 1 条规则、修改 1 条规则，建议复核华东区域渠道统计口径。',
}

const sampleImpact: RuleImpactReport = {
  rule_set_id: ruleSetId,
  rule_set_name: '区域名称标准化映射',
  latest_version: 2,
  canvases: [
    {
      asset_type: 'canvas',
      asset_id: canvasId,
      name: '华东季度营收画布',
      project_id: projectId,
      referenced_versions: [1],
      outdated: true,
    },
  ],
  subflows: [
    {
      asset_type: 'subflow',
      asset_id: subflowId,
      name: '渠道清洗子流程',
      project_id: projectId,
      referenced_versions: [2],
      outdated: false,
    },
  ],
  derived_datasets: [
    {
      asset_type: 'derived_dataset',
      asset_id: derivedId,
      name: '标准区域月报派生表',
      project_id: projectId,
      referenced_versions: [1],
      outdated: true,
    },
  ],
  reports: [
    {
      asset_type: 'report',
      asset_id: reportId,
      name: '华东经营复盘报告',
      project_id: projectId,
      referenced_versions: [2],
      outdated: false,
    },
  ],
  total_visible_affected: 4,
}

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function setupSession() {
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  const session = {
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read', 'analysis:dataset:manage'],
  }
  state.setSession(session)
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  server.use(
    http.get('*/api/v1/tenant/analysis/projects', () =>
      HttpResponse.json({ items: [sampleProject], can_create: true }),
    ),
    http.get('*/api/v1/tenant/analysis/rules', () => HttpResponse.json({ items: [baseRuleSet], can_create: true })),
    http.get(`*/api/v1/tenant/analysis/rules/${ruleSetId}`, () => HttpResponse.json(baseRuleSet)),
    http.get(`*/api/v1/tenant/analysis/rules/${ruleSetId}/diff`, () => HttpResponse.json(sampleDiff)),
    http.get(`*/api/v1/tenant/analysis/rules/${ruleSetId}/impact`, () => HttpResponse.json(sampleImpact)),
  )
}

function renderPage(props?: { onOpenCanvas?: (canvasId: string) => void; onOpenReports?: () => void }) {
  const queryClient = createAppQueryClient()
  return render(
    <QueryClientProvider client={queryClient}>
      <RulesLibraryPage {...props} />
    </QueryClientProvider>,
  )
}

describe('RulesLibraryPage 版本化业务标准化规则库', () => {
  it('展示规则集列表、不可变历史版本、版本差异对比与下游影响面并支持跳转来源画布', async () => {
    setupSession()
    const user = userEvent.setup()
    const onOpenCanvas = vi.fn()
    renderPage({ onOpenCanvas })

    // 列表与详情加载
    expect(await screen.findByRole('heading', { name: '区域名称标准化映射' })).toBeInTheDocument()
    expect(screen.getByText('合并历史大区简称')).toBeInTheDocument()

    // 切换到历史版本 v1
    await user.click(screen.getByRole('button', { name: 'v1' }))
    expect(await screen.findByText('初始口径')).toBeInTheDocument()

    // 切换到版本差异对比 Tab
    await user.click(screen.getByRole('tab', { name: /版本差异对比/ }))
    expect(await screen.findByText(/共新增 1 条规则、修改 1 条规则/)).toBeInTheDocument()
    expect(screen.getByText('扩展同义来源：新增「华东大区」并入标准值「华东」')).toBeInTheDocument()
    expect(screen.getByText('新增映射：将「华南区」归一化为标准值「华南」')).toBeInTheDocument()

    // 切换到下游影响面 Tab 并点击画布跳转
    await user.click(screen.getByRole('tab', { name: /下游影响面分析/ }))
    expect(await screen.findByText('华东季度营收画布')).toBeInTheDocument()
    expect(screen.getByText('渠道清洗子流程')).toBeInTheDocument()
    expect(screen.getByText('标准区域月报派生表')).toBeInTheDocument()
    expect(screen.getByText('华东经营复盘报告')).toBeInTheDocument()
    expect(screen.getAllByText('待升级').length).toBeGreaterThanOrEqual(2)

    await user.click(screen.getByRole('button', { name: '打开画布' }))
    expect(onOpenCanvas).toHaveBeenCalledWith(canvasId)
  })

  it('支持新建规则集发布 v1、发布新版本（乐观锁）以及居中弹窗删除', async () => {
    setupSession()
    const user = userEvent.setup()

    const capturedCreates: RuleSetCreate[] = []
    const capturedPublishes: RuleVersionPublish[] = []
    let capturedDeleteVersion: string | null = null
    let items: RuleSetItem[] = [baseRuleSet]

    server.use(
      http.get('*/api/v1/tenant/analysis/rules', () => HttpResponse.json({ items, can_create: true })),
      http.post('*/api/v1/tenant/analysis/rules', async ({ request }) => {
        const body = (await request.json()) as RuleSetCreate
        capturedCreates.push(body)
        const created: RuleSetItem = {
          ...baseRuleSet,
          id: createdRuleSetId,
          name: body.name,
          latest_version: 1,
          version: 1,
          latest_rules: body.rules,
          versions: [
            {
              id: '00000000-0000-4000-8000-000000000599',
              rule_set_id: createdRuleSetId,
              version_no: 1,
              change_note: body.change_note ?? null,
              rules: body.rules,
              rules_sha256: 'b'.repeat(64),
              published_by_employee_id: ownerId,
              created_at: '2026-12-15T09:00:00Z',
            },
          ],
        }
        items = [created, ...items]
        return HttpResponse.json({ id: createdRuleSetId, version: 1, latest_version: 1, rules_sha256: 'b'.repeat(64) })
      }),
      http.get(`*/api/v1/tenant/analysis/rules/${createdRuleSetId}`, () =>
        HttpResponse.json(items.find((i) => i.id === createdRuleSetId) ?? baseRuleSet),
      ),
      http.post(`*/api/v1/tenant/analysis/rules/${createdRuleSetId}/versions`, async ({ request }) => {
        capturedPublishes.push((await request.json()) as RuleVersionPublish)
        return HttpResponse.json({ id: createdRuleSetId, version: 2, latest_version: 2, rules_sha256: 'c'.repeat(64) })
      }),
      http.delete(`*/api/v1/tenant/analysis/rules/${createdRuleSetId}`, ({ request }) => {
        capturedDeleteVersion = new URL(request.url).searchParams.get('expected_version')
        items = items.filter((i) => i.id !== createdRuleSetId)
        return HttpResponse.json({ id: createdRuleSetId, version: 1, latest_version: 1, rules_sha256: 'b'.repeat(64) })
      }),
    )

    renderPage()
    await screen.findByRole('heading', { name: '区域名称标准化映射' })

    // 1. 新建规则集
    await user.click(screen.getByRole('button', { name: '新建规则集' }))
    const createDialog = await screen.findByRole('dialog')
    await user.type(within(createDialog).getByLabelText(/规则集名称/), '渠道品牌归一化')
    await user.type(within(createDialog).getByLabelText(/第 1 条规则原始同义来源值/), '天猫旗舰, 天猫官旗')
    await user.click(within(createDialog).getByRole('button', { name: '添加源值' }))
    await user.type(within(createDialog).getByLabelText(/目标标准值/), '天猫')
    await user.click(within(createDialog).getByRole('button', { name: '创建并发布 v1' }))

    await waitFor(() => {
      expect(capturedCreates.length).toBeGreaterThan(0)
    })
    const createdBody = capturedCreates[0]
    expect(createdBody?.name).toBe('渠道品牌归一化')
    expect(createdBody?.rules[0]?.sources).toEqual(['天猫旗舰', '天猫官旗'])
    expect(createdBody?.rules[0]?.target).toBe('天猫')

    // 2. 发布新版本（乐观锁）
    expect(await screen.findByRole('heading', { name: '渠道品牌归一化' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '发布新版本' }))
    const publishDialog = await screen.findByRole('dialog')
    await user.type(within(publishDialog).getByLabelText(/本次发版变更说明/), '补充京东渠道')
    await user.click(within(publishDialog).getByRole('button', { name: '发布新版本' }))

    await waitFor(() => {
      expect(capturedPublishes.length).toBeGreaterThan(0)
    })
    const publishedBody = capturedPublishes[0]
    expect(publishedBody?.expected_version).toBe(1)
    expect(publishedBody?.change_note).toBe('补充京东渠道')

    // 3. 删除规则集（HeroUI AlertDialog 居中确认）
    await user.click(screen.getByRole('button', { name: '删除' }))
    const deleteDialog = await screen.findByRole('alertdialog')
    await user.click(within(deleteDialog).getByRole('button', { name: '确认删除' }))

    await waitFor(() => {
      expect(capturedDeleteVersion).toBe('1')
    })
  })

  it('删除仍被引用的规则集时按错误码展示明确阻止提示', async () => {
    setupSession()
    const user = userEvent.setup()

    server.use(
      http.delete(`*/api/v1/tenant/analysis/rules/${ruleSetId}`, () =>
        HttpResponse.json({ code: ErrorCode.OBJECT_IN_USE, message: 'referenced' }, { status: 409 }),
      ),
    )

    renderPage()
    await screen.findByRole('heading', { name: '区域名称标准化映射' })
    await user.click(screen.getByRole('button', { name: '删除' }))
    const deleteDialog = await screen.findByRole('alertdialog')
    await user.click(within(deleteDialog).getByRole('button', { name: '确认删除' }))

    expect(await screen.findByText('当前对象仍被下游画布、子流程或报告引用，无法删除')).toBeInTheDocument()
  })
})
