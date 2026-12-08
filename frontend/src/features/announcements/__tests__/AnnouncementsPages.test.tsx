import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnnouncementSource,
  AnnouncementStatus,
  AnnouncementVersionStatus,
  ErrorCode,
  NotificationLevel,
  SessionType,
  type AnnouncementDetailResponse,
  type AnnouncementListItem,
  type CurrentSessionResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { AnnouncementStatsPage } from '@/features/announcements/components/AnnouncementStatsPage'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'
import { selectProOption } from '@/test/pro-controls-helpers'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ANN_ID = '00000000-0000-4000-8000-00000000a101'
const VER_1_ID = '00000000-0000-4000-8000-00000000b101'
const VER_2_ID = '00000000-0000-4000-8000-00000000b102'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

function createNoopSseFetch(): typeof fetch {
  return async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    if (url.includes('/api/v1/events/stream')) {
      return new Response(new ReadableStream(), {
        status: 200,
        headers: { 'content-type': 'text/event-stream; charset=utf-8' },
      })
    }
    return fetch(input, init)
  }
}

function makeTenantSession(permissions: string[]): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 2,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000010',
      username: 'li_ming',
      display_name: '李明',
      email: 'li@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP001',
      display_name: '李明',
      primary_department: { department_id: '00000000-0000-4000-8000-000000000300', name: '研发部' },
    },
    permissions,
    menus: [{ key: 'tenant.announcements', title: '公告管理', path: '/system/announcements' }],
    display: {
      watermark: { enabled: false, text: '' },
      announcement_max_min_read_seconds: 30,
    },
    support: null,
  }
}

function makeAnnouncementDetail(overrides: Partial<AnnouncementDetailResponse> = {}): AnnouncementDetailResponse {
  return {
    id: ANN_ID,
    status: AnnouncementStatus.published,
    version: 2,
    title: '年度数据安全培训通知',
    summary: '全员务必完成年度安全合规学习',
    content: {
      type: 'doc',
      content: [{ type: 'paragraph', content: [{ type: 'text', text: '请于本周五前完成学习。' }] }],
    },
    level: NotificationLevel.urgent,
    enforced: false,
    min_read_seconds: 5,
    targets: { all: true, departments: [], roles: [], groups: [], employees: [] },
    scheduled_at: null,
    expires_at: null,
    pinned: true,
    current_version_no: 1,
    owner_id: '00000000-0000-4000-8000-000000000201',
    owner_name: '李明',
    can_edit: true,
    can_manage_collaborators: true,
    revoked_at: null,
    revoke_reason: null,
    created_at: '2026-12-05T10:00:00Z',
    updated_at: '2026-12-06T01:00:00Z',
    versions: [
      {
        version_id: VER_2_ID,
        version_no: 2,
        title: '年度数据安全培训通知（修订）',
        level: NotificationLevel.urgent,
        enforced: true,
        min_read_seconds: 5,
        status: AnnouncementVersionStatus.active,
        recipient_count: 12,
        scheduled_at: null,
        expires_at: null,
        publish_requested_at: '2026-12-06T02:00:00Z',
        activated_at: '2026-12-06T02:00:02Z',
        superseded_at: null,
        revoked_at: null,
      },
      {
        version_id: VER_1_ID,
        version_no: 1,
        title: '年度数据安全培训通知',
        level: NotificationLevel.urgent,
        enforced: false,
        min_read_seconds: 5,
        status: AnnouncementVersionStatus.superseded,
        recipient_count: 10,
        scheduled_at: null,
        expires_at: null,
        publish_requested_at: '2026-12-05T10:05:00Z',
        activated_at: '2026-12-05T10:05:01Z',
        superseded_at: '2026-12-06T02:00:02Z',
        revoked_at: null,
      },
    ],
    collaborators: [],
    ...overrides,
  }
}

function registerBaseHandlers(permissions: string[]) {
  const session = makeTenantSession(permissions)
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json({
        access_token: 'test-token',
        expires_in: 900,
        session_type: session.session_type,
        session_version: session.session_version,
        tenant_id: TENANT_ID,
        password_change_required: false,
      }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/me/announcements/pending', () =>
      HttpResponse.json({
        urgent_pending: [],
        important_unread: [],
        active_banners: [],
        server_now: new Date().toISOString(),
      }),
    ),
    http.get('*/api/v1/me/notifications/summary', () =>
      HttpResponse.json({
        unread_count: 0,
        urgent_pending: [],
        important_unread: [],
        active_banners: [],
      }),
    ),
    http.get('*/api/v1/me/announcements', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 1 })),
    http.get('*/api/v1/tasks/me', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
  )
}

const activeManagers: Array<{ dispose: () => void }> = []

function renderAppAt(path: string, permissions: string[]) {
  registerBaseHandlers(permissions)
  const queryClient = createAppQueryClient()
  const sessionManager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
    sseFetchImpl: createNoopSseFetch(),
  })
  activeManagers.push(sessionManager)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager,
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  const view = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { queryClient, sessionManager, router, ...view }
}

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  while (activeManagers.length > 0) {
    activeManagers.pop()?.dispose()
  }
  server.resetHandlers()
  setDefaultApiRuntime(null)
  act(() => {
    sessionStore.getState().reset()
  })
})

afterAll(() => {
  server.close()
})

describe('公告管理、编辑、发布、撤回、统计与收件人阅读页（S5B F3）', () => {
  it('公告管理列表渲染并支持撤回原因必填校验', async () => {
    const user = userEvent.setup()

    const listItem: AnnouncementListItem = {
      id: ANN_ID,
      status: AnnouncementStatus.published,
      version: 2,
      title: '年度数据安全培训通知',
      summary: '全员务必完成',
      level: NotificationLevel.urgent,
      enforced: true,
      min_read_seconds: 5,
      pinned: true,
      current_version_no: 2,
      current_version_id: VER_2_ID,
      current_version_status: AnnouncementVersionStatus.active,
      recipient_count: 12,
      viewed_count: 9,
      acknowledged_count: 6,
      scheduled_at: null,
      activated_at: '2026-12-06T02:00:02Z',
      expires_at: null,
      owner_name: '李明',
      updated_at: '2026-12-06T02:00:02Z',
      created_at: '2026-12-05T10:00:00Z',
    }
    let revokedReason = ''

    server.use(
      http.get('*/api/v1/tenant/announcements', () =>
        HttpResponse.json({ items: [listItem], total: 1, page: 1, page_size: 20 }),
      ),
      http.post('*/api/v1/tenant/announcements/:id/revoke', async ({ request }) => {
        const body = (await request.json()) as { reason: string }
        revokedReason = body.reason
        return HttpResponse.json({
          announcement_id: ANN_ID,
          status: AnnouncementStatus.revoked,
          revoked_at: new Date().toISOString(),
          revoke_reason: body.reason,
          revoked_version_count: 1,
        })
      }),
    )

    renderAppAt('/system/announcements', [
      'announcement:item:read',
      'announcement:draft:edit',
      'announcement:item:revoke',
    ])

    expect(await screen.findByText('年度数据安全培训通知')).toBeInTheDocument()
    expect(screen.getByText(/查看 9\/12（75\.0%）/)).toBeInTheDocument()
    expect(screen.getByText(/确认 6\/12（50\.0%）/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '撤回' }))
    const dialog = await screen.findByRole('dialog')
    const confirmBtn = within(dialog).getByRole('button', { name: '确认撤回' })
    expect(confirmBtn).toBeDisabled()

    await user.type(within(dialog).getByLabelText('撤回原因'), '培训时间顺延至下周')
    expect(confirmBtn).toBeEnabled()
    await user.click(confirmBtn)

    await waitFor(() => {
      expect(revokedReason).toBe('培训时间顺延至下周')
    })
    expect(await screen.findByText(/已撤回公告「年度数据安全培训通知」/)).toBeInTheDocument()
  })

  it('公告编辑页：无强制码隐藏强制开关，版本冲突提示“内容已被他人更新”并重载，修订发布展示“全部收件人需重新确认”', async () => {
    const user = userEvent.setup()

    let currentDetail = makeAnnouncementDetail({ version: 2 })
    let shouldConflict = true

    let estimateCalled = false
    server.use(
      http.get('*/api/v1/tenant/announcements/:id', () => HttpResponse.json(currentDetail)),
      http.get('*/api/v1/tenant/announcements/target-options', () => HttpResponse.json({ items: [] })),
      http.patch('*/api/v1/tenant/announcements/:id/draft', () => {
        if (shouldConflict) {
          shouldConflict = false
          currentDetail = makeAnnouncementDetail({ version: 3, title: '已被同事更新的新标题' })
          return HttpResponse.json(
            {
              code: ErrorCode.OBJECT_VERSION_CONFLICT,
              message: '草稿已被他人更新',
              detail: { current_version: 3 },
            },
            { status: 409 },
          )
        }
        currentDetail = { ...currentDetail, version: currentDetail.version + 1 }
        return HttpResponse.json(currentDetail)
      }),
      http.post('*/api/v1/tenant/announcements/:id/recipient-estimate', () => {
        estimateCalled = true
        return HttpResponse.json({ estimated_count: 18, target_tenant_count: null })
      }),
      http.post('*/api/v1/tenant/announcements/:id/publish', () =>
        HttpResponse.json({
          announcement_id: ANN_ID,
          version_id: '00000000-0000-4000-8000-00000000b103',
          version_no: 3,
          status: AnnouncementVersionStatus.publishing,
          scheduled_at: null,
        }),
      ),
    )

    renderAppAt(`/system/announcements/${ANN_ID}`, [
      'announcement:item:read',
      'announcement:draft:edit',
      'announcement:item:publish',
      'announcement:item:publish_urgent',
    ])

    expect(await screen.findByDisplayValue('年度数据安全培训通知')).toBeInTheDocument()
    expect(screen.queryByTestId('announcement-enforced-toggle-wrapper')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '保存草稿' }))
    expect(await screen.findByTestId('announcement-version-conflict-alert')).toHaveTextContent('内容已被他人更新')

    await user.click(screen.getByRole('button', { name: '重新加载最新内容' }))
    expect(await screen.findByDisplayValue('已被同事更新的新标题')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '发布修订版' }))
    await waitFor(() => {
      expect(estimateCalled).toBe(true)
    })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByTestId('publish-estimated-count')).toHaveTextContent('18 人')
    expect(within(dialog).getByText(/全部收件人需重新确认/)).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '确认发布修订版' }))
    expect(await screen.findByText(/公告 v3 已提交发布/)).toBeInTheDocument()
  })

  it('阅读统计页：版本切换、导出确认“导出将记入审计并加水印”与再提醒限流提示', async () => {
    const user = userEvent.setup()
    const triggerDownload = vi.fn()
    const perms = ['announcement:item:read', 'announcement:item:publish', 'announcement:item:export']
    registerBaseHandlers(perms)

    server.use(
      http.get('*/api/v1/tenant/announcements/:id', () => HttpResponse.json(makeAnnouncementDetail())),
      http.get('*/api/v1/tenant/announcements/:id/versions/:versionId/stats', ({ params }) =>
        HttpResponse.json({
          announcement_id: ANN_ID,
          version_id: String(params.versionId),
          version_no: params.versionId === VER_1_ID ? 1 : 2,
          status:
            params.versionId === VER_1_ID ? AnnouncementVersionStatus.superseded : AnnouncementVersionStatus.active,
          level: NotificationLevel.urgent,
          enforced: params.versionId !== VER_1_ID,
          total_recipients: params.versionId === VER_1_ID ? 10 : 12,
          viewed_count: params.versionId === VER_1_ID ? 10 : 8,
          unviewed_count: params.versionId === VER_1_ID ? 0 : 4,
          acknowledged_count: params.versionId === VER_1_ID ? 9 : 5,
          unacknowledged_count: params.versionId === VER_1_ID ? 1 : 7,
          dismissed_count: 0,
          view_rate: params.versionId === VER_1_ID ? 1 : 8 / 12,
          ack_rate: params.versionId === VER_1_ID ? 0.9 : 5 / 12,
          last_reminded_at: null,
        }),
      ),
      http.get('*/api/v1/tenant/announcements/:id/versions/:versionId/recipients', () =>
        HttpResponse.json({
          items: [
            {
              recipient_id: '00000000-0000-4000-8000-000000000202',
              display_name: '王芳',
              employee_no: 'EMP002',
              department_name: '市场部',
              first_viewed_at: null,
              acknowledged_at: null,
              dismissed_at: null,
              remind_count: 1,
              last_reminded_at: '2026-12-06T03:00:00Z',
            },
          ],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post(
        '*/api/v1/tenant/announcements/:id/versions/:versionId/recipients/exports',
        () =>
          new HttpResponse(
            new Blob(['xlsx-binary'], {
              type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            }),
            {
              status: 200,
              headers: {
                'content-disposition': "attachment; filename*=UTF-8''%E9%98%85%E8%AF%BB%E5%90%8D%E5%8D%95.xlsx",
              },
            },
          ),
      ),
      http.post('*/api/v1/tenant/announcements/:id/versions/:versionId/remind', () =>
        HttpResponse.json(
          {
            code: ErrorCode.RATE_LIMITED,
            message: '操作过于频繁',
            detail: { retry_after_seconds: 120 },
          },
          { status: 429 },
        ),
      ),
    )

    const queryClient = createAppQueryClient()
    const sessionManager = createSessionManager({
      store: sessionStore,
      queryClient,
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: createNoopChannel(),
      sseFetchImpl: createNoopSseFetch(),
    })
    activeManagers.push(sessionManager)
    setDefaultApiRuntime(sessionManager.apiRuntime)
    await sessionManager.initializeSession()

    function StatsTestRouteComponent() {
      return (
        <AnnouncementStatsPage
          workspace="tenant"
          announcementId={ANN_ID}
          sessionManager={sessionManager}
          triggerDownload={triggerDownload}
        />
      )
    }

    const rootRoute = createRootRoute()
    const statsRoute = createRoute({
      getParentRoute: () => rootRoute,
      path: '/system/announcements/$announcementId/stats',
      component: StatsTestRouteComponent,
    })
    const router = createRouter({
      routeTree: rootRoute.addChildren([statsRoute]),
      history: createMemoryHistory({
        initialEntries: [`/system/announcements/${ANN_ID}/stats`],
      }),
    })
    await router.load()

    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )

    const pageView = await screen.findByTestId('announcement-stats-page')
    expect(await within(pageView).findByText('王芳')).toBeInTheDocument()

    await user.click(within(pageView).getByRole('button', { name: '导出阅读名单' }))
    const exportDialog = await screen.findByRole('alertdialog')
    expect(within(exportDialog).getByText('导出将记入审计并加水印')).toBeInTheDocument()
    await user.click(within(exportDialog).getByRole('button', { name: '确认导出' }))

    await waitFor(() => {
      expect(triggerDownload).toHaveBeenCalledWith(expect.any(Blob), '阅读名单.xlsx')
    })

    await user.click(within(pageView).getByRole('button', { name: '再次提醒未读人员' }))
    expect(await within(pageView).findByText(/120 秒后重试/)).toBeInTheDocument()

    await selectProOption(user, within(pageView).getByLabelText('切换公告发布版本'), /^v1（/)
    await waitFor(() => {
      expect(within(pageView).getByTestId('announcement-stats-kpis')).toHaveTextContent('10')
    })
  })

  it('收件人阅读页：记录首次查看、渲染富文本正文并支持紧急确认', async () => {
    const user = userEvent.setup()

    let viewRecorded = false
    let ackedAt: string | null = null

    server.use(
      http.get('*/api/v1/me/announcements/:source/:versionId', () =>
        HttpResponse.json({
          source: AnnouncementSource.tenant,
          announcement_id: ANN_ID,
          version_id: VER_2_ID,
          version_no: 2,
          title: '机房割接紧急通告',
          summary: '今晚 23:00 进行主库割接',
          level: NotificationLevel.urgent,
          enforced: false,
          min_read_seconds: 0,
          pinned: true,
          status: AnnouncementVersionStatus.active,
          activated_at: '2026-12-06T02:00:00Z',
          expires_at: null,
          first_viewed_at: viewRecorded ? '2026-12-06T02:01:00Z' : null,
          acknowledged_at: ackedAt,
          dismissed_at: null,
          ack_available_at: '2026-12-06T02:01:00Z',
          content: {
            type: 'doc',
            content: [{ type: 'paragraph', content: [{ type: 'text', text: '请提前保存未提交报表。' }] }],
          },
          server_now: '2026-12-06T02:02:00Z',
        }),
      ),
      http.post('*/api/v1/me/announcements/:source/:versionId/view', () => {
        viewRecorded = true
        return HttpResponse.json({
          version_id: VER_2_ID,
          first_viewed_at: '2026-12-06T02:01:00Z',
          ack_available_at: '2026-12-06T02:01:00Z',
          server_now: '2026-12-06T02:02:00Z',
        })
      }),
      http.post('*/api/v1/me/announcements/:source/:versionId/ack', () => {
        ackedAt = '2026-12-06T02:03:00Z'
        return HttpResponse.json({
          version_id: VER_2_ID,
          acknowledged_at: ackedAt,
        })
      }),
    )

    renderAppAt(`/announcements/tenant/${VER_2_ID}`, [])

    expect(await screen.findByText('机房割接紧急通告')).toBeInTheDocument()
    expect(screen.getByText('请提前保存未提交报表。')).toBeInTheDocument()
    await waitFor(() => {
      expect(viewRecorded).toBe(true)
    })

    const ackButton = screen.getByRole('button', { name: '我已阅读' })
    await user.click(ackButton)
    expect(await screen.findByText(/确认阅读本公告/)).toBeInTheDocument()
  })
})
