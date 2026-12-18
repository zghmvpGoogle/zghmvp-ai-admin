import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import { ErrorCode, type DatasetItem, type StandaloneGovernanceAssetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'
import { CanvasHubPage } from '@/features/canvas/CanvasHubPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse } from '@/test/announcement-gate-helpers'
import { makeSession, TENANT_ID } from '@/test/data-source-fixtures'
import { selectProOption } from '@/test/pro-controls-helpers'

const FILE_DS_ID = '00000000-0000-4000-8000-000000000811'
const DERIVED_DS_ID = '00000000-0000-4000-8000-000000000812'
const CANVAS_ID = '00000000-0000-4000-8000-000000000813'
const OLD_OWNER_ID = '00000000-0000-4000-8000-000000000821'
const NEW_OWNER_ID = '00000000-0000-4000-8000-000000000822'

const sharedReadOnlyDataset: DatasetItem = {
  id: FILE_DS_ID,
  version: 2,
  name: '李华共享只读文件集',
  kind: 'file',
  project_id: null,
  scope_migration_status: 'migrated_equivalent',
  columns: { region: 'dimension', amount: 'measure' },
  group_by: ['region'],
  filterable: ['region', 'amount'],
  person_related: false,
  has_department_mapping: false,
  input_version: 2,
  batch_count: 2,
  total_rows: 40,
  can_edit: false,
  can_manage_policies: false,
  can_delete: false,
}

const sharedReadOnlyDerived: DatasetItem = {
  id: DERIVED_DS_ID,
  version: 1,
  name: '李华共享只读派生集',
  kind: 'derived',
  project_id: null,
  scope_migration_status: 'migrated_equivalent',
  columns: { region: 'dimension', total_amount: 'measure' },
  group_by: ['region'],
  filterable: ['region', 'total_amount'],
  person_related: false,
  has_department_mapping: false,
  total_rows: 10,
  can_edit: false,
  can_manage_policies: false,
  can_delete: false,
}

const govDatasetItem: StandaloneGovernanceAssetItem = {
  asset_type: 'file_dataset',
  asset_id: FILE_DS_ID,
  name: '李华私有独立文件集',
  version: 2,
  owner_employee_id: OLD_OWNER_ID,
  owner_display_name: '李华',
  owner_active: false,
  share_or_policy_count: 2,
  updated_at: '2026-12-16T08:00:00Z',
}

const govCanvasItem: StandaloneGovernanceAssetItem = {
  asset_type: 'canvas',
  asset_id: CANVAS_ID,
  name: '李华私有独立画布',
  version: 3,
  owner_employee_id: OLD_OWNER_ID,
  owner_display_name: '李华',
  owner_active: false,
  share_or_policy_count: 1,
  updated_at: '2026-12-16T09:00:00Z',
}

const server = setupServer(
  http.get(PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse),
  http.get('/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: true })),
  http.get('/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [] })),
  http.get('/api/v1/tenant/analysis/draft', () => HttpResponse.json({ draft: null })),
  http.get('/api/v1/tenant/analysis/quotas', () => HttpResponse.json(responseExamples.getAnalysisQuotas['200'])),
  http.get('/api/v1/tenant/analysis/datasets', () =>
    HttpResponse.json({ items: [sharedReadOnlyDataset, sharedReadOnlyDerived], can_manage: true }),
  ),
  http.get('/api/v1/tenant/users/employees', () => {
    const baseEmp = responseExamples.listEmployees['200'].items[0]
    return HttpResponse.json({
      ...responseExamples.listEmployees['200'],
      items: [
        { ...baseEmp, employee_id: OLD_OWNER_ID, display_name: '李华', employee_no: 'E1001' },
        { ...baseEmp, employee_id: NEW_OWNER_ID, display_name: '赵磊', employee_no: 'E1002' },
      ],
      total: 2,
      page: 1,
      page_size: 20,
    })
  }),
)

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

function setupSession(permissions: string[], isTenantAdmin: boolean) {
  const session = { ...makeSession(permissions), is_tenant_admin: isTenantAdmin }
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  return createAppQueryClient()
}

describe('BL-056 独立私有资产权限边界与租户管理员治理移交界面', () => {
  it('普通创作者即使持有 ANALYSIS_*_MANAGE 与 role:role:update 也不展示治理入口，且仅按后端能力控制他人数据集按钮', async () => {
    const client = setupSession(
      [
        'analysis:dataset:read',
        'analysis:dataset:manage',
        'analysis:canvas:read',
        'analysis:canvas:execute',
        'analysis:canvas:manage',
        'role:role:update',
      ],
      false,
    )

    const { unmount } = render(
      <QueryClientProvider client={client}>
        <DatasetsPage />
      </QueryClientProvider>,
    )

    const fileRow = await screen.findByRole('row', { name: /李华共享只读文件集/ })
    expect(within(fileRow).queryByRole('button', { name: '五级授权' })).not.toBeInTheDocument()
    expect(within(fileRow).queryByRole('button', { name: '删除' })).not.toBeInTheDocument()

    const derivedRow = await screen.findByRole('row', { name: /李华共享只读派生集/ })
    expect(within(derivedRow).queryByRole('button', { name: '刷新快照' })).not.toBeInTheDocument()
    expect(within(derivedRow).queryByRole('button', { name: '删除' })).not.toBeInTheDocument()
    expect(screen.queryByTestId('open-standalone-governance-btn')).not.toBeInTheDocument()

    unmount()

    render(
      <QueryClientProvider client={client}>
        <CanvasHubPage />
      </QueryClientProvider>,
    )
    await waitFor(() => {
      expect(screen.getByText('全部工作区')).toBeVisible()
    })
    expect(screen.queryByTestId('open-standalone-governance-btn')).not.toBeInTheDocument()
  })

  it('真实租户管理员无 role:role:update 仍可打开治理清单，展示策略保留警示并完成受控移交与 CRDT 409 提示', async () => {
    const user = userEvent.setup()
    let transferredPayload: Record<string, unknown> | null = null
    let datasetTransferred = false

    server.use(
      http.get('/api/v1/tenant/analysis/governance/standalone-datasets', () =>
        HttpResponse.json({
          items: [
            datasetTransferred
              ? {
                  ...govDatasetItem,
                  version: 3,
                  owner_employee_id: NEW_OWNER_ID,
                  owner_display_name: '赵磊',
                  owner_active: true,
                }
              : govDatasetItem,
          ],
          total: 1,
        }),
      ),
      http.get('/api/v1/tenant/analysis/governance/standalone-assets', () =>
        HttpResponse.json({ items: [govCanvasItem], total: 1 }),
      ),
      http.post('/api/v1/tenant/analysis/governance/standalone-datasets/:id/transfer-owner', async ({ request }) => {
        transferredPayload = (await request.json()) as Record<string, unknown>
        datasetTransferred = true
        return HttpResponse.json({
          asset_type: 'file_dataset',
          asset_id: FILE_DS_ID,
          name: '李华私有独立文件集',
          previous_owner_employee_id: OLD_OWNER_ID,
          new_owner_employee_id: NEW_OWNER_ID,
          version: 3,
          transferred_at: '2026-12-18T06:00:00Z',
        })
      }),
      http.post('/api/v1/tenant/analysis/governance/standalone-assets/canvas/:id/transfer-owner', () =>
        HttpResponse.json(
          {
            code: ErrorCode.OBJECT_VERSION_CONFLICT,
            message: '画布存在尚未发布的在线协同改动',
            detail: { reason: 'unpublished_crdt_draft' },
          },
          { status: 409 },
        ),
      ),
    )

    // 明确不含 role:role:update，仅凭真实 is_tenant_admin + 对应分析管理权限
    const client = setupSession(
      [
        'analysis:dataset:read',
        'analysis:dataset:manage',
        'analysis:canvas:read',
        'analysis:canvas:manage',
        'user:employee:read',
      ],
      true,
    )

    render(
      <QueryClientProvider client={client}>
        <DatasetsPage />
      </QueryClientProvider>,
    )

    const openBtn = await screen.findByTestId('open-standalone-governance-btn')
    await user.click(openBtn)

    const dialog = within(await screen.findByTestId('standalone-governance-modal'))
    expect(await dialog.findByText('李华私有独立文件集')).toBeVisible()
    expect(dialog.getByText('停用/离职')).toBeVisible()

    // 点击受控移交，必须显式提示既有策略/权限不会自动撤销
    await user.click(dialog.getByTestId(`governance-transfer-btn-${FILE_DS_ID}`))
    const notice = await dialog.findByTestId('governance-transfer-policy-notice')
    expect(notice).toHaveTextContent('旧有访问权限不会自动撤销')
    expect(notice).toHaveTextContent('含原创建者默认策略')

    // 选择目标在职员工赵磊并填写移交原因
    const empSelect = dialog.getByRole('button', { name: /新所有者（在职员工）/ })
    await selectProOption(user, empSelect, /赵磊/)
    await user.type(dialog.getByTestId('governance-transfer-reason-input'), '原负责人离职交接给接任分析师')
    await user.click(dialog.getByTestId('governance-confirm-transfer-btn'))

    await waitFor(() => {
      expect(transferredPayload).toEqual({
        target_owner_employee_id: NEW_OWNER_ID,
        expected_version: 2,
        reason: '原负责人离职交接给接任分析师',
      })
    })
    expect(await dialog.findByTestId('governance-feedback-alert')).toHaveTextContent('李华私有独立文件集')

    // 切换到画布/仪表盘/报告标签页，验证 409 unpublished_crdt_draft 清晰阻断提示
    await user.click(dialog.getByRole('tab', { name: '画布 / 仪表盘 / 报告' }))
    expect(await dialog.findByText('李华私有独立画布')).toBeVisible()
    await user.click(dialog.getByTestId(`governance-transfer-btn-${CANVAS_ID}`))
    const canvasNotice = await dialog.findByTestId('governance-transfer-policy-notice')
    expect(canvasNotice).toHaveTextContent('不会隐式转授底层数据集访问权')
    expect(canvasNotice).toHaveTextContent('未发布的在线协同改动')

    const canvasEmpSelect = dialog.getByRole('button', { name: /新所有者（在职员工）/ })
    await selectProOption(user, canvasEmpSelect, /赵磊/)
    await user.type(dialog.getByTestId('governance-transfer-reason-input'), '尝试移交存在未发布草稿的画布')
    await user.click(dialog.getByTestId('governance-confirm-transfer-btn'))

    const errAlert = await dialog.findByTestId('governance-transfer-error')
    expect(errAlert).toHaveTextContent('存在尚未发布的在线协同改动')
    expect(errAlert).toHaveTextContent('以防草稿丢失')
  })
})
