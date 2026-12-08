import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

import {
  AccessReviewCampaignStatus,
  AccessReviewDecision,
  AccessReviewGrantKind,
  AccessReviewTriggerMode,
  ErrorCode,
  SessionType,
  type AccessReviewCampaignDetail,
  type AccessReviewCampaignListItem,
  type AccessReviewItemView,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const DEPT_ROOT_ID = '00000000-0000-4000-8000-000000000201'
const DEPT_SALES_ID = '00000000-0000-4000-8000-000000000202'
const EMP_ADMIN_ID = '00000000-0000-4000-8000-000000000301'
const EMP_OTHER_ID = '00000000-0000-4000-8000-000000000302'
const CAMPAIGN_ID = '00000000-0000-4000-8000-000000000901'
const ITEM_OTHER_ID = '00000000-0000-4000-8000-000000000911'
const ITEM_SELF_ID = '00000000-0000-4000-8000-000000000912'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function makeSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'admin_alpha',
      display_name: '张明',
      email: 'admin@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '阿尔法集团' },
    employee: {
      employee_id: EMP_ADMIN_ID,
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: { department_id: DEPT_ROOT_ID, name: '阿尔法集团' },
    },
    menus: [{ key: 'tenant.access_reviews', title: '季度权限复核', path: '/system/access-reviews' }],
    permissions,
  }
}

function makeCampaign(overrides?: Partial<AccessReviewCampaignListItem>): AccessReviewCampaignListItem {
  return {
    campaign_id: CAMPAIGN_ID,
    period_code: '2026-Q4',
    title: '2026 年第四季度权限复核',
    trigger_mode: AccessReviewTriggerMode.manual,
    status: AccessReviewCampaignStatus.in_progress,
    total_items: 2,
    decided_items: 0,
    pending_items: 2,
    version: 1,
    created_by_employee_id: EMP_ADMIN_ID,
    created_by_display_name: '张明',
    completed_at: null,
    created_at: '2026-12-09T02:00:00Z',
    updated_at: '2026-12-09T02:00:00Z',
    ...overrides,
  }
}

function makeCampaignDetail(overrides?: Partial<AccessReviewCampaignDetail>): AccessReviewCampaignDetail {
  return {
    ...makeCampaign(),
    visible_total_items: 2,
    visible_decided_items: 0,
    visible_pending_items: 2,
    visible_retained_items: 0,
    visible_revoked_items: 0,
    ...overrides,
  }
}

function makeReviewItems(): AccessReviewItemView[] {
  return [
    {
      item_id: ITEM_OTHER_ID,
      campaign_id: CAMPAIGN_ID,
      subject_employee_id: EMP_OTHER_ID,
      subject_display_name: '李华',
      subject_type: 'member',
      subject_employee_no: 'EMP002',
      department_id: DEPT_SALES_ID,
      department_name: '华东销售部',
      grant_kind: AccessReviewGrantKind.role_assignment,
      grant_ref_id: '00000000-0000-4000-8000-000000000801',
      grant_label: '角色：报表只读角色（华东销售部）',
      decision: AccessReviewDecision.pending,
      decided_by_employee_id: null,
      decided_by_display_name: null,
      decision_note: null,
      decided_at: null,
      revoke_applied: false,
      can_decide: true,
      created_at: '2026-12-09T02:00:00Z',
    },
    {
      item_id: ITEM_SELF_ID,
      campaign_id: CAMPAIGN_ID,
      subject_employee_id: EMP_ADMIN_ID,
      subject_display_name: '张明',
      subject_type: 'member',
      subject_employee_no: 'EMP001',
      department_id: DEPT_ROOT_ID,
      department_name: '阿尔法集团',
      grant_kind: AccessReviewGrantKind.role_assignment,
      grant_ref_id: '00000000-0000-4000-8000-000000000802',
      grant_label: '角色：租户管理员（阿尔法集团）',
      decision: AccessReviewDecision.pending,
      decided_by_employee_id: null,
      decided_by_display_name: null,
      decision_note: null,
      decided_at: null,
      revoke_applied: false,
      can_decide: false,
      created_at: '2026-12-09T02:00:00Z',
    },
  ]
}

function renderAccessReviewsPage(permissions: string[], initialEntry = '/system/access-reviews') {
  const queryClient = createAppQueryClient()
  const manager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
  })
  setDefaultApiRuntime(manager.apiRuntime)

  const session = makeSession(permissions)
  manager.store.getState().setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 2,
    tenantId: TENANT_ID,
  })
  manager.store.getState().setSession(session)
  manager.store.getState().setInitialized(true)

  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: [initialEntry] }),
    sessionManager: manager,
  })

  const view = render(<RouterProvider router={router} />)
  return { view, queryClient, manager }
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
  setDefaultApiRuntime(null)
  sessionStore.getState().reset()
})

afterAll(() => {
  server.close()
})

describe('AccessReviewsPage 季度权限复核闭环', () => {
  test('支持发起复核批次、查看明细、保留/收回（含备注）与禁止自审提示，并实时更新进度', async () => {
    const user = userEvent.setup()
    let campaigns: AccessReviewCampaignListItem[] = []
    let detail = makeCampaignDetail()
    let reviewItems = makeReviewItems()
    let receivedNote: string | null = null

    server.use(
      http.get('/api/v1/tenant/access-reviews/campaigns', () =>
        HttpResponse.json({ items: campaigns, total: campaigns.length, page: 1, page_size: 20 }),
      ),
      http.post('/api/v1/tenant/access-reviews/campaigns', async ({ request }) => {
        const body = (await request.json()) as { period_code: string; title: string }
        const created = makeCampaignDetail({ period_code: body.period_code, title: body.title })
        detail = created
        campaigns = [makeCampaign({ period_code: body.period_code, title: body.title })]
        return HttpResponse.json(created, { status: 201 })
      }),
      http.get(`/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}`, () => HttpResponse.json(detail)),
      http.get(`/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}/items`, () =>
        HttpResponse.json({ items: reviewItems, total: reviewItems.length, page: 1, page_size: 20 }),
      ),
      http.post(
        `/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}/items/${ITEM_OTHER_ID}/decide`,
        async ({ request }) => {
          const body = (await request.json()) as { decision: 'retain' | 'revoke'; note?: string | null }
          receivedNote = body.note ?? null
          const targetItem = reviewItems[0]
          const selfItem = reviewItems[1]
          const activeCampaign = campaigns[0]
          if (!targetItem || !selfItem || !activeCampaign) {
            throw new Error('缺少测试样表数据')
          }
          const decidedItem: AccessReviewItemView = {
            ...targetItem,
            decision: body.decision === 'revoke' ? AccessReviewDecision.revoke : AccessReviewDecision.retain,
            decided_by_employee_id: EMP_ADMIN_ID,
            decided_by_display_name: '张明',
            decision_note: receivedNote,
            decided_at: '2026-12-09T03:00:00Z',
            revoke_applied: body.decision === 'revoke',
            can_decide: false,
          }
          reviewItems = [decidedItem, selfItem]
          detail = {
            ...detail,
            decided_items: 1,
            pending_items: 1,
            visible_decided_items: 1,
            visible_pending_items: 1,
            visible_revoked_items: body.decision === 'revoke' ? 1 : 0,
          }
          const updatedCampaign = { ...activeCampaign, decided_items: 1, pending_items: 1 }
          campaigns = [updatedCampaign]
          return HttpResponse.json({ item: decidedItem, campaign: updatedCampaign })
        },
      ),
    )

    renderAccessReviewsPage(['auth:access_review:read', 'auth:access_review:manage', 'auth:access_review:decide'])

    await screen.findByText('暂无权限复核批次')

    // 1) 发起复核批次
    await user.click(screen.getByRole('button', { name: '发起权限复核' }))
    const createDialog = await screen.findByRole('dialog', { name: '发起权限复核批次' })
    const periodInput = within(createDialog).getByLabelText(/复核周期编码/)
    await user.clear(periodInput)
    await user.type(periodInput, '2026-Q4-专项')
    const titleInput = within(createDialog).getByLabelText(/复核批次标题/)
    await user.clear(titleInput)
    await user.type(titleInput, '2026 年第四季度专项复核')
    await user.click(within(createDialog).getByRole('button', { name: '立即发起复核' }))

    // 2) 创建后自动打开详情弹窗，展示可复核条目与禁止自审提示
    const detailDialog = await screen.findByRole('dialog', { name: '2026 年第四季度专项复核' })
    expect(await within(detailDialog).findByText('李华')).toBeInTheDocument()
    expect(within(detailDialog).getByText('不可自审')).toBeInTheDocument()
    expect(within(detailDialog).getByTestId('review-detail-progress')).toHaveTextContent('0 / 2')

    // 3) 点击“收回”并填写备注后确认
    await user.click(within(detailDialog).getByRole('button', { name: '收回' }))
    const confirmDialog = await screen.findByRole('dialog', { name: '确认收回该权限条目' })
    await user.type(within(confirmDialog).getByLabelText(/复核备注/), '岗位变动收回权限')
    await user.click(within(confirmDialog).getByRole('button', { name: '确认收回权限' }))

    await waitFor(() => {
      expect(receivedNote).toBe('岗位变动收回权限')
      expect(within(detailDialog).getByTestId('review-detail-progress')).toHaveTextContent('1 / 2')
    })
    expect(within(detailDialog).getByText('已收回「李华」的对应权限')).toBeInTheDocument()
  })

  test('通过通知深链 ?campaign_id= 直达自动打开复核详情，且 409 LAST_TENANT_ADMIN 按稳定错误码展示中文拦截提示', async () => {
    const user = userEvent.setup()
    const campaign = makeCampaign()
    const detail = makeCampaignDetail()
    const items = makeReviewItems()

    server.use(
      http.get('/api/v1/tenant/access-reviews/campaigns', () =>
        HttpResponse.json({ items: [campaign], total: 1, page: 1, page_size: 20 }),
      ),
      http.get(`/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}`, () => HttpResponse.json(detail)),
      http.get(`/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}/items`, () =>
        HttpResponse.json({ items, total: items.length, page: 1, page_size: 20 }),
      ),
      http.post(`/api/v1/tenant/access-reviews/campaigns/${CAMPAIGN_ID}/items/${ITEM_OTHER_ID}/decide`, () =>
        HttpResponse.json(
          { code: ErrorCode.LAST_TENANT_ADMIN, message: 'backend raw message', detail: null },
          { status: 409 },
        ),
      ),
    )

    renderAccessReviewsPage(
      ['auth:access_review:read', 'auth:access_review:decide'],
      `/system/access-reviews?campaign_id=${CAMPAIGN_ID}`,
    )

    const detailDialog = await screen.findByRole('dialog', { name: '2026 年第四季度权限复核' })
    await user.click(await within(detailDialog).findByRole('button', { name: '收回' }))
    const confirmDialog = await screen.findByRole('dialog', { name: '确认收回该权限条目' })
    await user.click(within(confirmDialog).getByRole('button', { name: '确认收回权限' }))

    expect(
      await within(confirmDialog).findByText('无法收回最后一名可用租户管理员的内置管理员角色，请先指定其他管理员'),
    ).toBeInTheDocument()
  })

  test('无 auth:access_review:read 权限直达 /system/access-reviews 显示无权限访问', async () => {
    const readlessPerms = ['user:employee:read']
    server.use(http.get('/api/v1/session/me', () => HttpResponse.json(makeSession(readlessPerms))))
    const { manager, view } = renderAccessReviewsPage(readlessPerms)
    expect(await screen.findByRole('heading', { name: '无权限访问' })).toBeInTheDocument()
    view.unmount()
    manager.dispose()
  })
})
