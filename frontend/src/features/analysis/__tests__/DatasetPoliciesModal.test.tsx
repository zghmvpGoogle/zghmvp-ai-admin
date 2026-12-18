import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import { ErrorCode, type AnalysisProjectItem, type DatasetItem, type DatasetPolicyReplace } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse } from '@/test/announcement-gate-helpers'
import { makeSession, TENANT_ID } from '@/test/data-source-fixtures'
import { selectProOption } from '@/test/pro-controls-helpers'

const PROJECT_ID = '00000000-0000-4000-8000-000000000901'
const DATASET_MARKET_ID = '00000000-0000-4000-8000-000000000911'
const DATASET_EMP_ID = '00000000-0000-4000-8000-000000000912'
const ANALYST_EMP_ID = '00000000-0000-4000-8000-000000000921'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000931'

const projectItem: AnalysisProjectItem = {
  id: PROJECT_ID,
  name: '华东市场专项',
  description: '华东市场监测项目',
  status: 'active',
  version: 1,
  my_role: 'owner',
  can_edit: true,
  can_manage_members: true,
  created_at: '2026-12-15T00:00:00Z',
  updated_at: '2026-12-15T00:00:00Z',
}

const marketDataset: DatasetItem = {
  id: DATASET_MARKET_ID,
  version: 2,
  name: '区域价格文件集',
  kind: 'file',
  project_id: PROJECT_ID,
  scope_migration_status: 'migrated_equivalent',
  columns: { city: 'dimension', sku: 'dimension', price: 'measure', cost: 'measure' },
  group_by: ['city', 'sku'],
  filterable: ['city', 'sku', 'price', 'cost'],
  person_related: false,
  has_department_mapping: false,
  input_version: 1,
  batch_count: 1,
  total_rows: 120,
  can_edit: true,
  can_manage_policies: true,
  can_delete: true,
}

const employeeDataset: DatasetItem = {
  id: DATASET_EMP_ID,
  version: 1,
  name: '员工明细视图',
  kind: 'employees',
  project_id: null,
  scope_migration_status: 'not_applicable',
  columns: { department_name: 'dimension' },
  group_by: ['department_name'],
  filterable: ['department_name'],
  person_related: true,
  has_department_mapping: true,
  can_edit: true,
  can_manage_policies: true,
  can_delete: true,
  management: {
    id: DATASET_EMP_ID,
    version: 1,
    name: '员工明细视图',
    project_id: null,
    definition: { kind: 'employees' },
    grants: [],
  },
}

const server = setupServer(
  http.get(PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse),
  http.get('/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [projectItem], can_create: true })),
  http.get('/api/v1/tenant/users/employees', () => {
    const sampleEmp = responseExamples.listEmployees['200'].items[0]
    return HttpResponse.json({
      ...responseExamples.listEmployees['200'],
      items: [
        {
          ...sampleEmp,
          employee_id: ANALYST_EMP_ID,
          display_name: '赵磊',
          employee_no: 'E1002',
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    })
  }),
  http.get('/api/v1/tenant/org/departments', () => {
    const sampleRoot = responseExamples.getDepartmentTree['200'].root
    return HttpResponse.json({
      ...responseExamples.getDepartmentTree['200'],
      root: {
        ...sampleRoot,
        department_id: DEPT_ROOT_ID,
        name: '总部',
        children: [],
      },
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

function mountDatasetsPage(perms: string[]) {
  const user = userEvent.setup()
  const session = makeSession(perms)
  const store = sessionManager.store.getState()
  store.setAccessToken('test-token', 600, Date.now(), {
    sessionType: session.session_type,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  store.setSession(session)
  store.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
  const client = createAppQueryClient()
  render(
    <QueryClientProvider client={client}>
      <DatasetsPage />
    </QueryClientProvider>,
  )
  return { user, client }
}

test('管理者自动以 manage_view=true 加载数据集，可配置业务键行级范围、字段脱敏/隐藏、组合与导出许可及四档模型访问', async () => {
  const seenManageViews: Array<string | null> = []
  let savedPayload: DatasetPolicyReplace | null = null

  server.use(
    http.get('/api/v1/tenant/analysis/datasets', ({ request }) => {
      seenManageViews.push(new URL(request.url).searchParams.get('manage_view'))
      return HttpResponse.json({ items: [marketDataset, employeeDataset], can_manage: true })
    }),
    http.get(`/api/v1/tenant/analysis/datasets/${DATASET_MARKET_ID}/policies`, () =>
      HttpResponse.json({
        dataset_id: DATASET_MARKET_ID,
        version: 2,
        project_id: PROJECT_ID,
        scope_migration_status: 'migrated_equivalent',
        items: [],
      }),
    ),
    http.put(`/api/v1/tenant/analysis/datasets/${DATASET_MARKET_ID}/policies`, async ({ request }) => {
      savedPayload = (await request.json()) as DatasetPolicyReplace
      return HttpResponse.json({ id: DATASET_MARKET_ID })
    }),
  )

  const { user, client } = mountDatasetsPage([
    'analysis:dataset:read',
    'analysis:dataset:manage',
    'analysis:canvas:read',
    'user:employee:read',
    'org:department:read',
  ])

  const row = await screen.findByRole('row', { name: /区域价格文件集/ })
  expect(seenManageViews).toContain('true')
  expect(within(row).getByText('项目：华东市场专项')).toBeInTheDocument()

  await user.click(within(row).getByRole('button', { name: '五级授权' }))
  const dialog = within(await screen.findByRole('dialog'))
  expect(await dialog.findByText(/区域价格文件集 · 五级数据授权策略/)).toBeInTheDocument()
  await waitFor(() => {
    expect(client.isFetching()).toBe(0)
  })

  // 选择员工「赵磊 · E1002」
  await selectProOption(user, dialog.getByRole('button', { name: /选择员工/ }), '赵磊 · E1002')

  // 文件数据集禁用部门域限行
  const rowScopeTrigger = dialog.getByRole('button', { name: /行级范围模式/ })
  await user.click(rowScopeTrigger)
  expect(await screen.findByRole('option', { name: /部门域限行/ })).toHaveAttribute('aria-disabled', 'true')
  await user.click(screen.getByRole('option', { name: /整表行范围/ }))
  await selectProOption(user, rowScopeTrigger, /业务键限行/)

  // 配置业务键列 city = 华东一城, 华东二城
  const valuesInput = dialog.getByLabelText('业务键取值 1')
  await user.clear(valuesInput)
  await user.type(valuesInput, '华东一城, 华东二城')

  // 模型访问档位选择「仅汇总结果（summary）」
  await selectProOption(user, dialog.getByRole('button', { name: /模型访问档位/ }), /仅汇总结果/)

  // 勾选 组合、代码、导出 许可
  await user.click(dialog.getByRole('checkbox', { name: '组合' }))
  await user.click(dialog.getByRole('checkbox', { name: '代码（SQL/Python）' }))
  await user.click(dialog.getByRole('checkbox', { name: '导出' }))

  // 设置字段 price=脱敏, cost=隐藏
  await selectProOption(user, dialog.getByRole('button', { name: /price/ }), '脱敏')
  await selectProOption(user, dialog.getByRole('button', { name: /cost/ }), '隐藏')

  await user.click(dialog.getByRole('button', { name: '加入策略列表' }))
  const list = dialog.getByRole('list', { name: '五级数据授权策略列表' })
  expect(within(list).getByText(/业务键：city ∈ \[华东一城、华东二城\]/)).toBeInTheDocument()
  expect(within(list).getByText(/模型：仅汇总/)).toBeInTheDocument()

  await user.click(dialog.getByRole('button', { name: '保存授权策略' }))

  await waitFor(() => {
    expect(savedPayload).not.toBeNull()
  })
  expect(savedPayload).toEqual({
    version: 2,
    policies: [
      {
        project_id: PROJECT_ID,
        grantee_type: 'employee',
        grantee_id: ANALYST_EMP_ID,
        include_descendants: false,
        effect: 'allow',
        row_scope_mode: 'business_key',
        row_scope_config: { column: 'city', values: ['华东一城', '华东二城'] },
        field_policies: { price: 'mask', cost: 'hide' },
        allowed_operations: ['read', 'run', 'combine', 'code', 'export'],
        model_access_level: 'summary',
      },
    ],
  })
})

test('涉人数据集允许策略禁选整表/业务键，且保存遇 409 版本冲突时支持一键刷新最新策略后重试', async () => {
  let getCount = 0
  let putAttempt = 0
  let lastPutVersion = 0

  server.use(
    http.get('/api/v1/tenant/analysis/datasets', () =>
      HttpResponse.json({ items: [employeeDataset], can_manage: true }),
    ),
    http.get(`/api/v1/tenant/analysis/datasets/${DATASET_EMP_ID}/policies`, () => {
      getCount += 1
      return HttpResponse.json({
        dataset_id: DATASET_EMP_ID,
        version: getCount === 1 ? 1 : 3,
        project_id: null,
        scope_migration_status: 'not_applicable',
        items: [],
      })
    }),
    http.put(`/api/v1/tenant/analysis/datasets/${DATASET_EMP_ID}/policies`, async ({ request }) => {
      const body = (await request.json()) as DatasetPolicyReplace
      putAttempt += 1
      lastPutVersion = body.version
      if (putAttempt === 1) {
        return HttpResponse.json(
          { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: '数据集已变更，请刷新后重试', detail: null },
          { status: 409 },
        )
      }
      return HttpResponse.json({ id: DATASET_EMP_ID })
    }),
  )

  const { user } = mountDatasetsPage([
    'analysis:dataset:read',
    'analysis:dataset:manage',
    'analysis:canvas:read',
    'user:employee:read',
    'org:department:read',
  ])

  const row = await screen.findByRole('row', { name: /员工明细视图/ })
  await user.click(within(row).getByRole('button', { name: '五级授权' }))
  const dialog = within(await screen.findByRole('dialog'))
  await dialog.findByText(/版本 v1/)

  // 涉人数据集禁用 all_rows 与 business_key
  const rowScopeTrigger = dialog.getByRole('button', { name: /行级范围模式/ })
  await user.click(rowScopeTrigger)
  expect(await screen.findByRole('option', { name: /整表行范围/ })).toHaveAttribute('aria-disabled', 'true')
  expect(await screen.findByRole('option', { name: /业务键限行/ })).toHaveAttribute('aria-disabled', 'true')
  await user.click(screen.getByRole('option', { name: /部门域限行/ }))

  // 直接点击保存触发 409 冲突
  await user.click(dialog.getByRole('button', { name: '保存授权策略' }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('数据集版本已被其他人更新')

  // 点击刷新最新策略后版本更新为 v3，再次保存成功
  await user.click(dialog.getByRole('button', { name: '刷新最新策略' }))
  await dialog.findByText(/版本 v3/)
  await user.click(dialog.getByRole('button', { name: '保存授权策略' }))

  await waitFor(() => {
    expect(lastPutVersion).toBe(3)
  })
})

test('外部表在缺少 data_source:manage 时隐藏「五级授权」，且新建数据集弹窗支持指定所属项目', async () => {
  let savedProjectId: string | null | undefined
  const extDataset: DatasetItem = {
    ...marketDataset,
    id: '00000000-0000-4000-8000-000000000919',
    name: '外部市场竞品表',
    kind: 'external',
    scope_migration_status: 'pending_manual_review',
    project_id: null,
    can_manage_policies: false,
    can_delete: false,
  }

  server.use(
    http.get('/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [extDataset], can_manage: true })),
    http.post('/api/v1/tenant/analysis/datasets', async ({ request }) => {
      const body = (await request.json()) as { project_id?: string | null }
      savedProjectId = body.project_id
      return HttpResponse.json({ id: '00000000-0000-4000-8000-000000000999' })
    }),
  )

  const { user } = mountDatasetsPage(['analysis:dataset:read', 'analysis:dataset:manage', 'analysis:canvas:read'])
  const row = await screen.findByRole('row', { name: /外部市场竞品表/ })
  expect(within(row).getByText('待人工核对')).toBeInTheDocument()
  // 无 data_source:manage 时不展示外部表的五级授权按钮
  expect(within(row).queryByRole('button', { name: '五级授权' })).not.toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: '新建数据集' }))
  const dialog = within(await screen.findByRole('dialog'))
  await user.type(dialog.getByLabelText('数据集名称'), '项目员工视图')
  await selectProOption(user, dialog.getByRole('button', { name: /所属项目/ }), '华东市场专项')
  await user.click(dialog.getByRole('button', { name: '保存' }))

  await waitFor(() => {
    expect(savedProjectId).toBe(PROJECT_ID)
  })
})
