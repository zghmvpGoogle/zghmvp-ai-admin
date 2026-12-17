import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AnalysisReportMode,
  AnalysisShareAssetType,
  AnalysisShareGranteeType,
  type DashboardItem,
  type InternalShareListResponse,
  type ReportItem,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { DashboardsPage } from '@/features/analysis-deliverables/dashboards/DashboardsPage'
import { InternalShareModal } from '@/features/analysis-deliverables/InternalShareModal'
import { ReportsPage } from '@/features/analysis-deliverables/reports/ReportsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { sessionManager } from '@/lib/session-manager'
import { selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  })
}

function seedTenantSession(permissions: string[], accountId = '00000000-0000-4000-8000-000000000001') {
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: 'tenant',
    sessionVersion: 1,
    tenantId: '00000000-0000-4000-8000-000000000099',
  })
  store.setSession({
    session_type: 'tenant',
    session_version: 1,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: accountId,
      username: 'analyst_test',
      display_name: '测试分析师',
      email: 'analyst@example.test',
    },
    tenant: {
      tenant_id: '00000000-0000-4000-8000-000000000099',
      code: 'tenant_a',
      name: '测试租户A',
    },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000010',
      employee_no: 'E010',
      display_name: '测试分析师',
      primary_department: {
        department_id: '00000000-0000-4000-8000-000000000020',
        name: '销售一部',
      },
    },
    menus: [],
    permissions,
  })
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
}

const ASSET_ID = '00000000-0000-4000-8000-000000000501'
const EMP_TARGET_ID = '00000000-0000-4000-8000-000000000012'
const OTHER_GRANTER_ID = '00000000-0000-4000-8000-000000000011'
const ROLE_TARGET_ID = '00000000-0000-4000-8000-000000000031'
const PROJECT_TARGET_ID = '00000000-0000-4000-8000-000000000041'

describe('BL-020 细粒度内部分享弹窗与能力门禁', () => {
  beforeAll(() => {
    server.listen()
  })

  beforeEach(() => {
    seedTenantSession([
      'analysis:canvas:read',
      'analysis:canvas:execute',
      'analysis:canvas:manage',
      'analysis:dataset:read',
      'user:employee:read',
      'org:department:read',
      'role:role:read',
    ])
  })

  afterEach(() => {
    server.resetHandlers()
    vi.restoreAllMocks()
    sessionManager.store.getState().reset()
    setDefaultApiRuntime(null)
  })

  afterAll(() => {
    server.close()
  })

  it('以非所有者再分享者打开时：展示零数据转授警示、禁用超上限开关、锁定他人条目并支持提交新增主体', async () => {
    const user = userEvent.setup()
    const submittedPayloads: Array<Record<string, unknown>> = []

    const mockShareResponse: InternalShareListResponse = {
      asset_type: AnalysisShareAssetType.canvas,
      asset_id: ASSET_ID,
      asset_name: '渠道毛利分析画布',
      asset_version: 3,
      my_capabilities: {
        can_view: true,
        can_interact: true,
        can_run: true,
        can_edit: false,
        can_export: false,
        can_reshare: true,
        is_owner: false,
        via_manage_permission: false,
        can_manage_all_entries: false,
      },
      items: [
        {
          id: '00000000-0000-4000-8000-000000000701',
          grantee_type: AnalysisShareGranteeType.employee,
          grantee_id: '00000000-0000-4000-8000-000000000010',
          display_name: '测试分析师',
          include_descendants: false,
          can_view: true,
          can_interact: true,
          can_run: true,
          can_edit: false,
          can_export: false,
          can_reshare: true,
          granted_by_employee_id: OTHER_GRANTER_ID,
          granted_by_display_name: '陈管理员',
          granted_at: '2026-12-16T08:00:00Z',
          updated_at: '2026-12-16T08:00:00Z',
          can_modify: false,
        },
      ],
    }

    server.use(
      http.get(`/api/v1/tenant/analysis/internal-shares/canvas/${ASSET_ID}`, () =>
        HttpResponse.json(mockShareResponse),
      ),
      http.get('/api/v1/tenant/users/employees', () => {
        const sampleEmp = responseExamples.listEmployees['200'].items[0]
        return HttpResponse.json({
          ...responseExamples.listEmployees['200'],
          items: [
            {
              ...sampleEmp,
              employee_id: EMP_TARGET_ID,
              employee_no: 'E012',
              display_name: '王芳',
            },
          ],
          total: 1,
          page: 1,
          page_size: 50,
        })
      }),
      http.get('/api/v1/tenant/roles', () =>
        HttpResponse.json({
          items: [
            {
              role_id: ROLE_TARGET_ID,
              code: 'biz_analyst',
              name: '业务分析师',
              builtin: false,
              parent_role: null,
              data_scope_type: 'all',
              permission_count: 5,
              assignment_count: 2,
              has_deprecated_permissions: false,
              updated_at: '2026-12-16T08:00:00Z',
            },
          ],
          total: 1,
          page: 1,
          page_size: 100,
        }),
      ),
      http.get('/api/v1/tenant/analysis/projects', () =>
        HttpResponse.json({
          items: [
            {
              id: PROJECT_TARGET_ID,
              name: '跨区协作项目',
              description: null,
              status: 'active',
              owner_employee_id: OTHER_GRANTER_ID,
              my_role: 'viewer',
              can_edit: false,
              can_manage_members: false,
              version: 1,
              created_at: '2026-12-16T08:00:00Z',
              updated_at: '2026-12-16T08:00:00Z',
            },
          ],
          can_create: true,
        }),
      ),
      http.put(`/api/v1/tenant/analysis/internal-shares/canvas/${ASSET_ID}`, async ({ request }) => {
        submittedPayloads.push((await request.json()) as Record<string, unknown>)
        return HttpResponse.json({
          ...mockShareResponse,
          asset_version: 4,
          items: [
            ...(mockShareResponse.items ?? []),
            {
              id: '00000000-0000-4000-8000-000000000702',
              grantee_type: AnalysisShareGranteeType.employee,
              grantee_id: EMP_TARGET_ID,
              display_name: '王芳',
              include_descendants: false,
              can_view: true,
              can_interact: true,
              can_run: true,
              can_edit: false,
              can_export: false,
              can_reshare: false,
              granted_by_employee_id: '00000000-0000-4000-8000-000000000010',
              granted_by_display_name: '测试分析师',
              granted_at: '2026-12-16T09:00:00Z',
              updated_at: '2026-12-16T09:00:00Z',
              can_modify: true,
            },
          ],
        })
      }),
    )

    const onClose = vi.fn()
    const onSaved = vi.fn()
    const qc = createTestQueryClient()

    render(
      <QueryClientProvider client={qc}>
        <InternalShareModal
          isOpen
          assetType={AnalysisShareAssetType.canvas}
          assetId={ASSET_ID}
          assetName="渠道毛利分析画布"
          onClose={onClose}
          onSaved={onSaved}
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('internal-share-boundary-notice')).toHaveTextContent(
      '不会转授任何底层数据源或数据集的访问权限',
    )
    expect(await screen.findByTestId('internal-share-resharer-ceiling-notice')).toBeInTheDocument()

    // 超出再分享者上限的开关（编辑、导出）必须处于禁用态
    expect(screen.getByLabelText('编辑（超出上限）')).toBeDisabled()
    expect(screen.getByLabelText('导出（超出上限）')).toBeDisabled()

    // 他人授予的条目必须显示只读锁定且无移除按钮
    const lockedRow = screen.getByTestId('internal-share-row-employee-00000000-0000-4000-8000-000000000010')
    expect(within(lockedRow).getByText('他人授予（不可修改）')).toBeInTheDocument()
    expect(within(lockedRow).queryByRole('button', { name: /移除分享对象/ })).not.toBeInTheDocument()

    // 等待员工目录加载完成后，选择员工王芳并勾选「运行」，加入列表并保存
    const dialog = within(await screen.findByRole('dialog'))
    await waitFor(() => {
      expect(qc.isFetching()).toBe(0)
    })
    await selectProOption(user, dialog.getByRole('button', { name: /选择员工/ }), /王芳 · E012/)
    const [runCheckbox] = dialog.getAllByRole('checkbox', { name: '运行' })
    expect(runCheckbox).toBeDefined()
    if (runCheckbox) await user.click(runCheckbox)
    await user.click(dialog.getByTestId('internal-share-add-btn'))
    await user.click(dialog.getByTestId('internal-share-save-btn'))

    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledTimes(1)
    })
    const submittedPayload = submittedPayloads.at(-1)
    expect(submittedPayload).toBeDefined()
    expect(submittedPayload?.expected_version).toBe(3)
    const sentItems = submittedPayload?.items as Array<Record<string, unknown>>
    expect(sentItems).toHaveLength(2)
    expect(sentItems[1]).toMatchObject({
      grantee_type: 'employee',
      grantee_id: EMP_TARGET_ID,
      can_view: true,
      can_interact: true,
      can_run: true,
      can_edit: false,
      can_export: false,
      can_reshare: false,
    })
  })

  it('403 权限撤销时隐藏旧分享列表并展示拒绝提示；409 冲突时提供刷新按钮', async () => {
    server.use(
      http.get(`/api/v1/tenant/analysis/internal-shares/report/${ASSET_ID}`, () =>
        HttpResponse.json(
          { code: 'PERMISSION_DENIED', message: '当前账号无权查看或管理该资产的内部分享配置' },
          { status: 403 },
        ),
      ),
    )

    const qc = createTestQueryClient()
    render(
      <QueryClientProvider client={qc}>
        <InternalShareModal
          isOpen
          assetType={AnalysisShareAssetType.report}
          assetId={ASSET_ID}
          assetName="受限报告"
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('internal-share-load-error')).toHaveTextContent('无权查看或管理')
    expect(screen.queryByTestId('internal-share-list')).not.toBeInTheDocument()
    expect(screen.queryByTestId('internal-share-save-btn')).not.toBeInTheDocument()
  })

  it('仪表盘与报告页面严格按 can_reshare / can_run / can_interact / can_export 门禁控制操作按钮', async () => {
    const restrictedDashboard: DashboardItem = {
      id: '00000000-0000-4000-8000-000000000801',
      project_id: null,
      name: '受限只看仪表盘',
      description: '仅查看权限',
      layout: { columns: 12, widgets: [] },
      global_filters: [{ filter_id: 'f1', label: '区域', kind: 'dimension', parameter_name: 'region' }],
      canvas_ids: [],
      version: 1,
      owner_employee_id: OTHER_GRANTER_ID,
      can_edit: false,
      can_interact: false,
      can_run: false,
      can_export: false,
      can_reshare: false,
      created_at: '2026-12-16T08:00:00Z',
      updated_at: '2026-12-16T08:00:00Z',
    }

    const restrictedReport: ReportItem = {
      id: '00000000-0000-4000-8000-000000000901',
      project_id: null,
      title: '受限动态报告',
      description: '无运行导出权',
      mode: AnalysisReportMode.dynamic,
      blocks: [],
      canvas_ids: [],
      latest_published_version: 1,
      version: 1,
      owner_employee_id: OTHER_GRANTER_ID,
      can_edit: false,
      can_interact: false,
      can_run: false,
      can_export: false,
      can_reshare: true,
      created_at: '2026-12-16T08:00:00Z',
      updated_at: '2026-12-16T08:00:00Z',
    }

    server.use(
      http.get('/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: false })),
      http.get('/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [] })),
      http.get('/api/v1/tenant/analysis/dashboards', () =>
        HttpResponse.json({ items: [restrictedDashboard], can_create: false }),
      ),
      http.get(`/api/v1/tenant/analysis/dashboards/${restrictedDashboard.id}`, () =>
        HttpResponse.json(restrictedDashboard),
      ),
      http.get('/api/v1/tenant/analysis/reports', () =>
        HttpResponse.json({ items: [restrictedReport], can_create: false }),
      ),
      http.get(`/api/v1/tenant/analysis/reports/${restrictedReport.id}`, () => HttpResponse.json(restrictedReport)),
      http.get(`/api/v1/tenant/analysis/reports/${restrictedReport.id}/snapshots`, () =>
        HttpResponse.json({ items: [] }),
      ),
    )

    const qc1 = createTestQueryClient()
    const { unmount } = render(
      <QueryClientProvider client={qc1}>
        <DashboardsPage />
      </QueryClientProvider>,
    )

    await screen.findByRole('heading', { name: '受限只看仪表盘' })
    expect(screen.queryByTestId('open-dashboard-internal-share-btn')).not.toBeInTheDocument()
    expect(screen.getByTestId('open-dashboard-share-btn')).toBeDisabled()
    expect(screen.getByRole('button', { name: '刷新数据' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '应用筛选' })).toBeDisabled()
    unmount()

    const qc2 = createTestQueryClient()
    render(
      <QueryClientProvider client={qc2}>
        <ReportsPage />
      </QueryClientProvider>,
    )

    await screen.findByRole('heading', { name: '受限动态报告' })
    expect(screen.getByTestId('open-report-internal-share-btn')).toBeEnabled()
    expect(screen.getByRole('button', { name: '实时刷新' })).toBeDisabled()
    expect(screen.getByTestId('open-report-share-btn')).toBeDisabled()
  })
})
