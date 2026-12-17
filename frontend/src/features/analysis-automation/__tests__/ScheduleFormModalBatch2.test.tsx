import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnalysisScheduleStatus,
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  ParameterKind,
  SessionType,
  type CanvasItem,
  type CreateScheduleRequest,
  type ScheduleItem,
  type UpdateScheduleRequest,
} from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { ScheduleFormModal } from '@/features/analysis-automation/ScheduleFormModal'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ACCOUNT_ID = '00000000-0000-4000-8000-000000000701'
const EMPLOYEE_ID = '00000000-0000-4000-8000-000000000801'
const CANVAS_ID = '00000000-0000-4000-8000-000000000301'
const SCHEDULE_ID = '00000000-0000-4000-8000-000000000602'

const dualBranchRecipeCanvas: CanvasItem = {
  id: CANVAS_ID,
  name: '双分支采价配方画布',
  project_id: null,
  version: 2,
  updated_at: '2026-12-17T02:00:00Z',
  is_recipe: true,
  parameters: [
    { name: 'region_name', kind: ParameterKind.dimension },
    { name: 'min_price', kind: ParameterKind.number },
  ],
  confirmations: {},
  python_provenance: {},
  share_count: 0,
  can_edit: true,
  is_owner: true,
  definition: {
    schema_version: 2,
    nodes: [
      {
        id: 'src',
        type: 'dataset',
        label: '采价源',
        config_version: 1,
        config: { dataset_id: '00000000-0000-4000-8000-000000000999' },
      },
      {
        id: 'branch_east',
        type: 'filter',
        label: '华东分支',
        config_version: 1,
        config: { column: 'region', op: 'eq', parameter: 'region_name' },
      },
      {
        id: 'branch_high',
        type: 'filter',
        label: '高价分支',
        config_version: 1,
        config: { column: 'price', op: 'ge', parameter: 'min_price' },
      },
    ],
    edges: [],
  },
}

const existingCanvasSchedule: ScheduleItem = {
  id: SCHEDULE_ID,
  project_id: null,
  name: '每日华东分支调度',
  description: '仅跑华东分支',
  target_kind: AnalysisScheduleTargetKind.canvas_run,
  canvas_id: CANVAS_ID,
  derived_dataset_id: null,
  report_id: null,
  trigger_kind: AnalysisScheduleTriggerKind.cron,
  cron_expr: '0 9 * * *',
  timezone: 'Asia/Shanghai',
  status: AnalysisScheduleStatus.active,
  parameters: { region_name: '华东', min_price: 120 },
  delivery_config: { node_id: 'branch_east', port: 'output', channel_tag: 'ops-keep' },
  owner_account_id: ACCOUNT_ID,
  owner_employee_id: EMPLOYEE_ID,
  next_run_at: '2026-12-18T01:00:00Z',
  last_run_at: null,
  last_run_status: null,
  version: 3,
  can_edit: true,
  created_at: '2026-12-10T01:00:00Z',
  updated_at: '2026-12-16T01:00:00Z',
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
    tenantId: TENANT_ID,
  })
  state.setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:canvas:execute', 'analysis:dataset:read'],
  })
  state.setInitialized(true)
  setDefaultApiRuntime(sessionManager.apiRuntime)
}

describe('第 2 批 ScheduleFormModal（BL-005）', () => {
  it('创建 canvas_run 调度支持选择运行目标节点与填写强类型配方参数', async () => {
    setupSession()
    const user = userEvent.setup()
    const capturedCreates: CreateScheduleRequest[] = []

    server.use(
      http.post('*/api/v1/tenant/analysis/schedules', async ({ request }) => {
        const body = (await request.json()) as CreateScheduleRequest
        capturedCreates.push(body)
        return HttpResponse.json({ ...existingCanvasSchedule, ...body, id: SCHEDULE_ID, version: 1 })
      }),
    )

    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <ScheduleFormModal
          isOpen
          mode="create"
          target={null}
          projects={[]}
          canvases={[dualBranchRecipeCanvas]}
          datasets={[]}
          reports={[]}
          onClose={vi.fn()}
          onSaved={vi.fn()}
        />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText(/调度名称/), '双分支高价调度')
    // 选择目标分析画布
    await user.click(within(dialog).getByRole('button', { name: /目标分析画布/ }))
    await user.click(await screen.findByRole('option', { name: /双分支采价配方画布/ }))

    // 应展示运行目标节点与配方参数字段
    const targetNodeTrigger = await within(dialog).findByRole('button', { name: /运行目标节点/ })
    await user.click(targetNodeTrigger)
    await user.click(await screen.findByRole('option', { name: /高价分支/ }))

    await user.type(within(dialog).getByLabelText(/region_name/), '华南')
    await user.type(within(dialog).getByLabelText(/min_price/), '200')
    await user.click(within(dialog).getByRole('button', { name: '创建调度' }))

    await waitFor(() => {
      expect(capturedCreates.length).toBe(1)
    })
    expect(capturedCreates[0]?.delivery_config).toEqual({ node_id: 'branch_high', port: 'output' })
    expect(capturedCreates[0]?.parameters).toEqual({ region_name: '华南', min_price: 200 })
  })

  it('编辑 canvas_run 调度时完整保留既有 delivery_config（含 node_id/port 与扩展字段）和 parameters', async () => {
    setupSession()
    const user = userEvent.setup()
    const capturedUpdates: UpdateScheduleRequest[] = []

    server.use(
      http.patch(`*/api/v1/tenant/analysis/schedules/${SCHEDULE_ID}`, async ({ request }) => {
        capturedUpdates.push((await request.json()) as UpdateScheduleRequest)
        return HttpResponse.json({ ...existingCanvasSchedule, version: 4 })
      }),
    )

    const queryClient = createAppQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <ScheduleFormModal
          isOpen
          mode="edit"
          target={existingCanvasSchedule}
          projects={[]}
          canvases={[dualBranchRecipeCanvas]}
          datasets={[]}
          reports={[]}
          onClose={vi.fn()}
          onSaved={vi.fn()}
        />
      </QueryClientProvider>,
    )

    const dialog = await screen.findByRole('dialog')
    const nameInput = within(dialog).getByLabelText(/调度名称/)
    await user.clear(nameInput)
    await user.type(nameInput, '每日华东分支调度（已改名）')
    await user.click(within(dialog).getByRole('button', { name: '保存修改' }))

    await waitFor(() => {
      expect(capturedUpdates.length).toBe(1)
    })
    expect(capturedUpdates[0]?.delivery_config).toEqual({
      node_id: 'branch_east',
      port: 'output',
      channel_tag: 'ops-keep',
    })
    expect(capturedUpdates[0]?.parameters).toEqual({ region_name: '华东', min_price: 120 })
  })
})
