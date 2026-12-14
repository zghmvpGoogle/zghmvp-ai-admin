import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnnouncementSource,
  AnnouncementVersionStatus,
  ErrorCode,
  LinkTarget,
  NotificationLevel,
  SessionType,
  type CurrentSessionResponse,
  type MyAnnouncementDetailResponse,
  type MyAnnouncementItem,
  type NotificationItem,
  type NotificationPreferenceItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { operationContracts } from '@/api/generated/response-schemas'
import { createAppRouter } from '@/app/router'
import { NotificationPreferencesCard } from '@/features/notifications/components/NotificationPreferencesCard'
import { NOTIFICATION_LINK_TARGET_REGISTRY, resolveNotificationLinkHref } from '@/features/notifications/link-targets'
import { ApiError, createApiFetch, setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ANN_1_ID = '00000000-0000-4000-8000-00000000a001'
const VER_1_ID = '00000000-0000-4000-8000-00000000b001'
const ANN_2_ID = '00000000-0000-4000-8000-00000000a002'
const VER_2_ID = '00000000-0000-4000-8000-00000000b002'
const BANNER_VER_ID = '00000000-0000-4000-8000-00000000b003'
const NOTIF_1_ID = '00000000-0000-4000-8000-00000000c001'
const APPROVAL_ID = '00000000-0000-4000-8000-00000000d001'
const TASK_ID = '00000000-0000-4000-8000-00000000e001'

function createNoopChannel(): SessionBroadcastChannel {
  return {
    postMessage() {},
    subscribe() {
      return () => {}
    },
    close() {},
  }
}

interface ControllableSseStream {
  fetchImpl: typeof fetch
  pushEvent: (event: string, data: unknown) => void
  close: () => void
}

function createControllableSseStream(): ControllableSseStream {
  const encoder = new TextEncoder()
  const controllers: ReadableStreamDefaultController<Uint8Array>[] = []

  const fetchImpl: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    if (!url.includes('/api/v1/events/stream')) {
      return fetch(input, init)
    }

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controllers.push(controller)
        init?.signal?.addEventListener('abort', () => {
          try {
            controller.close()
          } catch {
            // already closed
          }
        })
      },
    })

    return new Response(stream, {
      status: 200,
      headers: { 'content-type': 'text/event-stream; charset=utf-8' },
    })
  }

  return {
    fetchImpl,
    pushEvent(event: string, data: unknown) {
      const payload = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
      const chunk = encoder.encode(payload)
      for (const controller of controllers) {
        try {
          controller.enqueue(chunk)
        } catch {
          // already closed
        }
      }
    },
    close() {
      for (const controller of controllers) {
        try {
          controller.close()
        } catch {
          // already closed
        }
      }
    },
  }
}

function makeTenantSession(): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: 5,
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
    permissions: ['announcement:item:read'],
    menus: [{ key: 'tenant.announcements', title: '公告管理', path: '/system/announcements' }],
    display: {
      watermark: { enabled: false, text: '' },
      announcement_max_min_read_seconds: 60,
    },
    support: null,
  }
}

function makeUrgentAnnouncement(overrides: Partial<MyAnnouncementItem> = {}): MyAnnouncementItem {
  return {
    source: AnnouncementSource.tenant,
    announcement_id: ANN_1_ID,
    version_id: VER_1_ID,
    version_no: 1,
    title: '安全合规紧急公告',
    summary: '请认真阅读本条安全合规制度更新',
    level: NotificationLevel.urgent,
    enforced: true,
    min_read_seconds: 1,
    pinned: true,
    status: AnnouncementVersionStatus.active,
    activated_at: '2026-12-06T01:00:00Z',
    expires_at: null,
    first_viewed_at: null,
    acknowledged_at: null,
    dismissed_at: null,
    ack_available_at: null,
    ...overrides,
  }
}

function makeAnnouncementDetail(item: MyAnnouncementItem, serverNow: string): MyAnnouncementDetailResponse {
  return {
    ...item,
    content: {
      type: 'doc',
      content: [{ type: 'paragraph', content: [{ type: 'text', text: `${item.title}详细正文内容` }] }],
    },
    server_now: serverNow,
  }
}

function registerSessionBootstrapHandlers(session: CurrentSessionResponse) {
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json({
        access_token: 'test-access-token',
        expires_in: 900,
        session_type: session.session_type,
        session_version: session.session_version,
        tenant_id: session.tenant?.tenant_id ?? null,
        password_change_required: false,
      }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
  )
}

const activeManagers: Array<{ dispose: () => void }> = []

function mountApp(initialPath = '/messages') {
  const queryClient = createAppQueryClient()
  const sseStream = createControllableSseStream()
  const session = makeTenantSession()
  registerSessionBootstrapHandlers(session)

  const sessionManager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
    sseFetchImpl: sseStream.fetchImpl,
  })
  activeManagers.push(sessionManager)
  setDefaultApiRuntime(sessionManager.apiRuntime)

  const router = createAppRouter({
    queryClient,
    sessionManager,
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  })

  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )

  return { queryClient, sseStream, sessionManager, router, session }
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

describe('跳转目标 1:1 映射表与 api-client 强制门禁拦截', () => {
  it('LinkTarget 枚举与前端路由映射表严格 1:1 对齐且校验参数', () => {
    const allTargets = Object.values(LinkTarget).sort()
    const registeredKeys = Object.keys(NOTIFICATION_LINK_TARGET_REGISTRY).sort()
    expect(registeredKeys).toEqual(allTargets)

    expect(
      resolveNotificationLinkHref({ target: LinkTarget.tasksdetail, params: { task_id: TASK_ID } }, 'tenant'),
    ).toBe(`/tasks?task_id=${TASK_ID}`)
    expect(
      resolveNotificationLinkHref({ target: LinkTarget.tasksdetail, params: { task_id: TASK_ID } }, 'platform'),
    ).toBe(`/platform/tasks?task_id=${TASK_ID}`)
    expect(
      resolveNotificationLinkHref({ target: LinkTarget.tasksdetail, params: { task_id: 'not-a-uuid' } }, 'tenant'),
    ).toBeNull()

    expect(resolveNotificationLinkHref({ target: LinkTarget.taskslist, params: {} }, 'tenant')).toBe('/tasks')
    expect(resolveNotificationLinkHref({ target: LinkTarget.taskslist, params: {} }, 'platform')).toBe(
      '/platform/tasks',
    )

    expect(
      resolveNotificationLinkHref(
        { target: LinkTarget.approvalsdetail, params: { approval_id: APPROVAL_ID } },
        'tenant',
      ),
    ).toBe(`/system/approvals?approval_id=${APPROVAL_ID}`)
    expect(
      resolveNotificationLinkHref(
        { target: LinkTarget.approvalsdetail, params: { approval_id: APPROVAL_ID } },
        'platform',
      ),
    ).toBe(`/platform/approvals?approval_id=${APPROVAL_ID}`)

    expect(
      resolveNotificationLinkHref(
        { target: LinkTarget.access_reviewsdetail, params: { campaign_id: APPROVAL_ID } },
        'tenant',
      ),
    ).toBe(`/system/access-reviews?campaign_id=${APPROVAL_ID}`)
    expect(
      resolveNotificationLinkHref(
        { target: LinkTarget.access_reviewsdetail, params: { campaign_id: APPROVAL_ID } },
        'platform',
      ),
    ).toBeNull()
    expect(
      resolveNotificationLinkHref(
        { target: LinkTarget.access_reviewsdetail, params: { campaign_id: 'invalid' } },
        'tenant',
      ),
    ).toBeNull()
  })

  it('api-client 统一拦截 ANNOUNCEMENT_ACK_REQUIRED：触发提醒中心拉取并拒绝原请求且不自动重放', async () => {
    let callCount = 0
    server.use(
      http.get('*/api/v1/tenant/users', () => {
        callCount += 1
        return HttpResponse.json(
          {
            code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
            message: '请先阅读并确认强制公告',
            detail: { pending_count: 1 },
          },
          { status: 403 },
        )
      }),
    )

    const onAnnouncementAckRequired = vi.fn()
    const apiFetch = createApiFetch(operationContracts, {
      getRuntime: () => ({
        getAccessToken: () => 'valid-token',
        getSessionVersion: () => 1,
        getSessionAbortSignal: () => new AbortController().signal,
        refreshAccessToken: vi.fn(),
        onSessionRevoked: vi.fn(),
        onAuthRequired: vi.fn(),
        onSessionStale: vi.fn(),
        onPasswordChangeRequired: vi.fn(),
        onTenantSelectionRequired: vi.fn(),
        onPermissionDenied: vi.fn(),
        onAnnouncementAckRequired,
      }),
    })

    await expect(apiFetch('/api/v1/tenant/users')).rejects.toMatchObject({
      name: 'ApiError',
      code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
      status: 403,
    } satisfies Partial<ApiError>)

    expect(onAnnouncementAckRequired).toHaveBeenCalledTimes(1)
    expect(callCount).toBe(1)
  })
})

describe('ReminderHost、五级提醒与消息中心（F1 + F3）', () => {
  it('紧急遮罩屏蔽 Esc、倒计时结束前按钮禁用（aria-live=polite）、确认失败不关闭并按服务端重校准、多条依次确认后关闭', async () => {
    const user = userEvent.setup()
    const nowIso = new Date().toISOString()
    const item1 = makeUrgentAnnouncement({
      announcement_id: ANN_1_ID,
      version_id: VER_1_ID,
      title: '第一条强制紧急公告',
      min_read_seconds: 1,
    })
    const item2 = makeUrgentAnnouncement({
      announcement_id: ANN_2_ID,
      version_id: VER_2_ID,
      title: '第二条紧急公告',
      enforced: false,
      min_read_seconds: 0,
    })

    let pendingItems: MyAnnouncementItem[] = [item1, item2]
    let failFirstAck = true

    server.use(
      http.get('*/api/v1/me/announcements/pending', () =>
        HttpResponse.json({
          urgent_pending: pendingItems,
          important_unread: [],
          active_banners: [],
          server_now: new Date().toISOString(),
        }),
      ),
      http.get('*/api/v1/me/announcements/:source/:versionId', ({ params }) => {
        const target = pendingItems.find((item) => item.version_id === params.versionId) ?? item1
        return HttpResponse.json(makeAnnouncementDetail(target, nowIso))
      }),
      http.post('*/api/v1/me/announcements/:source/:versionId/view', ({ params }) => {
        const target = pendingItems.find((item) => item.version_id === params.versionId) ?? item1
        const now = Date.now()
        return HttpResponse.json({
          version_id: target.version_id,
          first_viewed_at: new Date(now).toISOString(),
          ack_available_at: new Date(now + target.min_read_seconds * 1000).toISOString(),
          server_now: new Date(now).toISOString(),
        })
      }),
      http.post('*/api/v1/me/announcements/:source/:versionId/ack', ({ params }) => {
        if (params.versionId === VER_1_ID && failFirstAck) {
          failFirstAck = false
          return HttpResponse.json(
            {
              code: ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET,
              message: '未达到最短阅读时间',
              detail: {
                reason: 'too_early',
                remaining_seconds: 1,
                ack_available_at: new Date(Date.now() + 500).toISOString(),
              },
            },
            { status: 409 },
          )
        }
        pendingItems = pendingItems.filter((item) => item.version_id !== params.versionId)
        return HttpResponse.json({
          version_id: String(params.versionId),
          acknowledged_at: new Date().toISOString(),
        })
      }),
      http.get('*/api/v1/me/notifications/summary', () =>
        HttpResponse.json({
          unread_count: 2,
          urgent_pending: [],
          important_unread: [],
          active_banners: [],
        }),
      ),
      http.get('*/api/v1/me/notifications', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/me/announcements', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
    )

    const { sseStream } = mountApp('/messages')

    const overlay = await screen.findByTestId('urgent-overlay-dialog')
    expect(within(overlay).getByText('第一条强制紧急公告')).toBeInTheDocument()
    expect(within(overlay).getByText(/第 1 \/ 2 条/)).toBeInTheDocument()

    // Esc 不关闭紧急遮罩
    await user.keyboard('{Escape}')
    expect(screen.getByTestId('urgent-overlay-dialog')).toBeInTheDocument()

    // 确认按钮在倒计时期间禁用
    const ackBtn = within(overlay).getByTestId('urgent-overlay-confirm-btn')
    expect(ackBtn).toBeDisabled()

    // 等待倒计时归零后点击确认（首次模拟 409 ANNOUNCEMENT_MIN_READ_NOT_MET）
    await waitFor(
      () => {
        expect(
          within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'),
        ).toBeEnabled()
      },
      { timeout: 3000 },
    )
    await user.click(within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'))

    // 失败后保持打开并展示错误提示
    expect(await screen.findByText(/最短阅读时间/)).toBeInTheDocument()
    expect(screen.getByTestId('urgent-overlay-dialog')).toBeInTheDocument()

    // 再次等待重校准倒计时结束后确认第一条 -> 自动切换到第二条
    await waitFor(
      () => {
        expect(
          within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'),
        ).toBeEnabled()
      },
      { timeout: 3000 },
    )
    await user.click(within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'))

    await waitFor(() => {
      expect(within(screen.getByTestId('urgent-overlay-dialog')).getByText('第二条紧急公告')).toBeInTheDocument()
    })

    // 确认第二条 -> 遮罩彻底关闭
    await waitFor(() => {
      expect(
        within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'),
      ).toBeEnabled()
    })
    await user.click(within(screen.getByTestId('urgent-overlay-dialog')).getByTestId('urgent-overlay-confirm-btn'))

    await waitFor(() => {
      expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
    })

    sseStream.close()
  })

  it('SSE announcement.acknowledged 即时移除紧急遮罩；TopBanner 到期自动隐藏；铃铛统计未读+未查看；SSE ready 触发补拉', async () => {
    const item1 = makeUrgentAnnouncement({
      announcement_id: ANN_1_ID,
      version_id: VER_1_ID,
      title: '他端同步确认公告',
      min_read_seconds: 30,
    })
    const bannerItem: MyAnnouncementItem = {
      ...makeUrgentAnnouncement({
        announcement_id: ANN_2_ID,
        version_id: BANNER_VER_ID,
        title: '短时维护横幅提示',
        level: NotificationLevel.banner,
        enforced: false,
        min_read_seconds: 0,
      }),
      expires_at: new Date(Date.now() + 500).toISOString(),
    }

    let pendingUrgent: MyAnnouncementItem[] = [item1]
    let pendingRequests = 0

    server.use(
      http.get('*/api/v1/me/announcements/pending', () => {
        pendingRequests += 1
        return HttpResponse.json({
          urgent_pending: pendingUrgent,
          important_unread: [],
          active_banners: [bannerItem],
          server_now: new Date().toISOString(),
        })
      }),
      http.get('*/api/v1/me/announcements/:source/:versionId', () =>
        HttpResponse.json(makeAnnouncementDetail(item1, new Date().toISOString())),
      ),
      http.post('*/api/v1/me/announcements/:source/:versionId/view', () =>
        HttpResponse.json({
          version_id: VER_1_ID,
          first_viewed_at: new Date().toISOString(),
          ack_available_at: new Date(Date.now() + 30_000).toISOString(),
          server_now: new Date().toISOString(),
        }),
      ),
      http.get('*/api/v1/me/notifications/summary', () =>
        HttpResponse.json({
          unread_count: 3,
          urgent_pending: [],
          important_unread: [],
          active_banners: [],
        }),
      ),
      http.get('*/api/v1/me/notifications', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
      http.get('*/api/v1/me/announcements', () => HttpResponse.json({ items: [], total: 2, page: 1, page_size: 1 })),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
    )

    const { sseStream } = mountApp('/messages')

    expect(await screen.findByText('他端同步确认公告')).toBeInTheDocument()
    expect(screen.getByText('短时维护横幅提示')).toBeInTheDocument()

    // 推送 SSE announcement.acknowledged -> 遮罩立即解除，无需用户点击
    pendingUrgent = []
    act(() => {
      sseStream.pushEvent('announcement.acknowledged', {
        type: 'announcement.acknowledged',
        tenant_id: TENANT_ID,
        session_version: 5,
        emitted_at: new Date().toISOString(),
        data: {
          source: AnnouncementSource.tenant,
          version_id: VER_1_ID,
          acknowledged_at: new Date().toISOString(),
        },
      })
    })

    await waitFor(() => {
      expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
    })

    // 铃铛显示 3（通知未读）+ 2（未查看公告）= 5
    await waitFor(() => {
      expect(screen.getByTestId('notification-bell-badge')).toHaveTextContent('5')
    })

    // 顶部横幅在 expires_at 到期后自动隐藏
    await waitFor(
      () => {
        expect(screen.queryByText('短时维护横幅提示')).not.toBeInTheDocument()
      },
      { timeout: 2500 },
    )

    // SSE ready 事件触发补拉
    const beforeResync = pendingRequests
    act(() => {
      sseStream.pushEvent('ready', {
        type: 'ready',
        tenant_id: TENANT_ID,
        session_version: 5,
        emitted_at: new Date().toISOString(),
        data: {
          connection_id: '00000000-0000-4000-8000-000000009999',
          heartbeat_seconds: 25,
          access_token_expires_at: new Date(Date.now() + 900_000).toISOString(),
          policy_version: 1,
          config_versions: { platform: 1, tenant: 1 },
        },
      })
    })
    await waitFor(() => {
      expect(pendingRequests).toBeGreaterThan(beforeResync)
    })

    sseStream.close()
  })

  it('消息中心支持通知/公告页签与全部标为已读；通知偏好卡片支持切换 normal/silent 站内开关', async () => {
    const user = userEvent.setup()
    let notifReadAt: string | null = null
    const preferenceReads: boolean[] = []
    const preferenceUpdates: NotificationPreferenceItem[][] = []
    let prefs: NotificationPreferenceItem[] = [
      { level: NotificationLevel.normal, channel: 'in_app', enabled: true },
      { level: NotificationLevel.silent, channel: 'in_app', enabled: true },
    ]

    const notifItem: NotificationItem = {
      id: NOTIF_1_ID,
      level: NotificationLevel.normal,
      template_code: 'approval.decided',
      title: '审批申请已通过',
      body: '您的高危操作审批已由管理员通过',
      link: { target: LinkTarget.approvalsdetail, params: { approval_id: APPROVAL_ID } },
      created_at: '2026-12-06T02:00:00Z',
      read_at: null,
      acknowledged_at: null,
      dismissed_at: null,
      expires_at: null,
    }

    server.use(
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
          unread_count: notifReadAt ? 0 : 1,
          urgent_pending: [],
          important_unread: [],
          active_banners: [],
        }),
      ),
      http.get('*/api/v1/me/notifications', () =>
        HttpResponse.json({
          items: [{ ...notifItem, read_at: notifReadAt }],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.post('*/api/v1/me/notifications/read', () => {
        notifReadAt = new Date().toISOString()
        return HttpResponse.json({ updated_count: 1, read_at: notifReadAt })
      }),
      http.get('*/api/v1/me/announcements', () =>
        HttpResponse.json({
          items: [
            makeUrgentAnnouncement({
              title: '季度巡检公告',
              level: NotificationLevel.normal,
              enforced: false,
            }),
          ],
          total: 1,
          page: 1,
          page_size: 20,
        }),
      ),
      http.get('*/api/v1/me/notification-preferences', () => {
        preferenceReads.push(prefs.some((item) => item.level === NotificationLevel.normal && item.enabled))
        return HttpResponse.json({ items: prefs })
      }),
      http.put('*/api/v1/me/notification-preferences', async ({ request }) => {
        const body = (await request.json()) as { items: NotificationPreferenceItem[] }
        preferenceUpdates.push(body.items)
        prefs = prefs.map((existing) => {
          const updated = body.items.find(
            (candidate) => candidate.level === existing.level && candidate.channel === existing.channel,
          )
          return updated ?? existing
        })
        return HttpResponse.json({ items: prefs })
      }),
      http.get('*/api/v1/me/tasks', () => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20 })),
    )

    const { queryClient, sessionManager, sseStream } = mountApp('/messages')

    await waitFor(() => {
      expect(screen.getByText('审批申请已通过')).toBeInTheDocument()
    })
    await user.click(screen.getByRole('button', { name: '全部标为已读' }))
    expect(await screen.findByText(/已将 1 条未读通知标为已读/)).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /公告/ }))
    expect(await screen.findByText('季度巡检公告')).toBeInTheDocument()

    render(
      <QueryClientProvider client={queryClient}>
        <NotificationPreferencesCard sessionManager={sessionManager} />
      </QueryClientProvider>,
    )

    const normalSwitch = await screen.findByRole('switch', { name: '开关普通站内通知' })
    await waitFor(() => {
      expect(preferenceReads).toEqual([true])
    })
    expect(normalSwitch).toBeChecked()
    await user.click(normalSwitch)
    expect(await screen.findByText('普通站内通知已关闭')).toBeInTheDocument()
    expect(preferenceUpdates).toEqual([[{ level: NotificationLevel.normal, channel: 'in_app', enabled: false }]])
    expect(preferenceReads).toEqual([true, false])
    expect(screen.getByRole('switch', { name: '开关普通站内通知' })).not.toBeChecked()
    expect(screen.getByRole('switch', { name: '开关静默站内通知' })).toBeChecked()
    expect(screen.getByText(/钉钉工作通知/)).toBeInTheDocument()

    sseStream.close()
  })
})

it('确认紧急通知只触发一次摘要刷新和一次列表刷新', async () => {
  const user = userEvent.setup()
  let pending = true
  const item: NotificationItem = {
    id: NOTIF_1_ID,
    level: NotificationLevel.urgent,
    template_code: 'approval.decided',
    title: '需要确认',
    body: '请确认通知',
    link: null,
    created_at: '2026-12-06T02:00:00Z',
    read_at: null,
    acknowledged_at: null,
    dismissed_at: null,
    expires_at: null,
  }
  server.use(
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
        unread_count: pending ? 1 : 0,
        urgent_pending: pending ? [item] : [],
        important_unread: [],
        active_banners: [],
      }),
    ),
    http.post(`*/api/v1/me/notifications/${NOTIF_1_ID}/ack`, () => {
      pending = false
      return HttpResponse.json({ notification_id: NOTIF_1_ID, acknowledged_at: new Date().toISOString() })
    }),
  )
  const { queryClient } = mountApp()
  const btn = await screen.findByTestId('urgent-overlay-confirm-btn')
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
  await user.click(btn)
  await waitFor(() => {
    expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
  })
  expect(pending).toBe(false)
  for (const path of ['/api/v1/me/notifications/summary', '/api/v1/me/notifications']) {
    expect(invalidate.mock.calls.filter(([filters]) => filters?.queryKey?.[0] === path)).toHaveLength(1)
  }
})
