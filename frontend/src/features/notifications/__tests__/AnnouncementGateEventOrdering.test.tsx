import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import {
  AnnouncementSource,
  AnnouncementVersionStatus,
  ErrorCode,
  NotificationChangeReason,
  NotificationLevel,
  SessionType,
  TaskStatus,
  type CurrentSessionResponse,
  type MyAnnouncementItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppRouter } from '@/app/router'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { createInMemoryLockProvider, type SessionBroadcastChannel } from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

/**
 * #237：服务端强制公告门禁一生效，非白名单请求即返回 403 ANNOUNCEMENT_ACK_REQUIRED；而 announcement.changed
 * 与本人任务的 task.updated、notification.changed 各自投递、顺序不定。这里按“门禁已生效、announcement.changed
 * 尚未到达”的窗口确定性地复现：其他事件先到时，前端不得直接补拉非白名单接口，而应先经白名单接口核对门禁并转入遮罩。
 */

const server = setupServer(...handlers)

const TENANT_ID = '00000000-0000-4000-8000-000000000101'
const ANN_ID = '00000000-0000-4000-8000-00000000a101'
const VER_ID = '00000000-0000-4000-8000-00000000b101'
const TASK_ID = '00000000-0000-4000-8000-00000000e101'
const NOTIF_ID = '00000000-0000-4000-8000-00000000c101'

// 受强制公告门禁约束、首屏加载并会被 SSE 事件与 ready 重同步补拉的收件人侧接口
const RESYNCED_GATED_PATHS = [
  '/api/v1/me/tasks',
  '/api/v1/me/notifications/summary',
  '/api/v1/me/notifications',
  '/api/v1/me/announcements',
] as const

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
  isConnected: () => boolean
  pushEvent: (event: string, data: unknown) => void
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
    isConnected: () => controllers.length > 0,
    pushEvent(event: string, data: unknown) {
      const chunk = encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
      for (const controller of controllers) {
        try {
          controller.enqueue(chunk)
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
      username: 'wang_fang',
      display_name: '王芳',
      email: 'wang@alpha.example.com',
    },
    tenant: { tenant_id: TENANT_ID, code: 'alpha', name: '开发租户 Alpha' },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000201',
      employee_no: 'EMP002',
      display_name: '王芳',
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

function makeEnforcedAnnouncement(): MyAnnouncementItem {
  return {
    source: AnnouncementSource.tenant,
    announcement_id: ANN_ID,
    version_id: VER_ID,
    version_no: 1,
    title: '在途任务期间发布的强制公告',
    summary: '确认前不可继续使用业务功能',
    level: NotificationLevel.urgent,
    enforced: true,
    min_read_seconds: 5,
    pinned: true,
    status: AnnouncementVersionStatus.active,
    activated_at: '2026-12-10T01:00:00Z',
    expires_at: null,
    first_viewed_at: null,
    acknowledged_at: null,
    dismissed_at: null,
    ack_available_at: null,
  }
}

function envelope(type: string, data: unknown) {
  return { type, tenant_id: TENANT_ID, session_version: 5, emitted_at: new Date().toISOString(), data }
}

/** 模拟服务端：门禁开启后，非白名单的收件人侧接口一律返回 403 ANNOUNCEMENT_ACK_REQUIRED，并记录这些被拒请求与各接口放行次数。 */
function installGateServer(session: CurrentSessionResponse) {
  const state = {
    gateActive: false,
    rejected: [] as string[],
    pendingCalls: 0,
    served: Object.fromEntries(RESYNCED_GATED_PATHS.map((path) => [path, 0])) as Record<string, number>,
  }
  const gated = (path: string) =>
    http.get(`*${path}`, ({ request }) => {
      if (!state.gateActive) {
        state.served[path] = (state.served[path] ?? 0) + 1
      }
      if (state.gateActive) {
        state.rejected.push(new URL(request.url).pathname)
        return HttpResponse.json(
          {
            code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
            message: '您有必须阅读并确认的紧急公告，请确认后再继续操作',
            detail: { pending_count: 1 },
            request_id: 'req-gate',
          },
          { status: 403 },
        )
      }
      return undefined
    })
  server.use(
    http.post('*/api/v1/session/refresh', () =>
      HttpResponse.json({
        access_token: 'test-access-token',
        expires_in: 900,
        session_type: session.session_type,
        session_version: session.session_version,
        tenant_id: TENANT_ID,
        password_change_required: false,
      }),
    ),
    http.get('*/api/v1/session/me', () => HttpResponse.json(session)),
    http.get('*/api/v1/me/announcements/pending', () => {
      state.pendingCalls += 1
      return HttpResponse.json({
        server_now: new Date().toISOString(),
        urgent_pending: state.gateActive ? [makeEnforcedAnnouncement()] : [],
        important_unread: [],
        active_banners: [],
      })
    }),
    ...RESYNCED_GATED_PATHS.map(gated),
  )
  return state
}

const activeManagers: Array<{ dispose: () => void }> = []

function mountTenantApp(options?: { gateActive?: boolean }) {
  const queryClient = createAppQueryClient()
  const sseStream = createControllableSseStream()
  const session = makeTenantSession()
  const gate = installGateServer(session)
  gate.gateActive = options?.gateActive ?? false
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
    history: createMemoryHistory({ initialEntries: ['/messages'] }),
  })
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { queryClient, sseStream, gate }
}

// 网络静止判定：apiFetch 在真正发出请求前还有异步步骤，React Query 的 isFetching 也统计不到 SSE 处理函数
// 直接发出的门禁核对请求，因此要求连续一段时间既无在途请求、也无新请求发出
const QUIET_PERIOD_MS = 150
let inflightRequests = 0
let lastRequestActivityAt = 0
server.events.on('request:start', () => {
  inflightRequests += 1
  lastRequestActivityAt = performance.now()
})
server.events.on('request:end', () => {
  inflightRequests -= 1
  lastRequestActivityAt = performance.now()
})

async function waitForNetworkSettled(queryClient: { isFetching: () => number }) {
  await waitFor(
    () => {
      expect(inflightRequests).toBe(0)
      expect(queryClient.isFetching()).toBe(0)
      expect(performance.now() - lastRequestActivityAt).toBeGreaterThanOrEqual(QUIET_PERIOD_MS)
    },
    { timeout: 5_000 },
  )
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

describe('强制公告门禁窗口：其他事件先于 announcement.changed 到达（#237）', () => {
  it.each([
    {
      name: '本人任务的 task.updated',
      event: 'task.updated',
      data: {
        task_id: TASK_ID,
        kind: 'exports.generate',
        status: TaskStatus.succeeded,
        state_version: 3,
        progress_percent: 100,
        subject_type: 'export_job',
        subject_id: TASK_ID,
      },
    },
    {
      name: 'notification.changed（新通知）',
      event: 'notification.changed',
      data: { reason: NotificationChangeReason.created, notification_id: NOTIF_ID, level: NotificationLevel.normal },
    },
  ])('$name 不直接补拉非白名单接口，而是先核对门禁并弹出遮罩', async ({ event, data }) => {
    const { queryClient, sseStream, gate } = mountTenantApp()

    // 首屏放行：任务、通知摘要等非白名单接口正常加载，SSE 已建连
    await waitFor(() => {
      expect(sessionStore.getState().session?.session_type).toBe(SessionType.tenant)
      expect(gate.pendingCalls).toBeGreaterThan(0)
      expect(sseStream.isConnected()).toBe(true)
      for (const path of RESYNCED_GATED_PATHS) {
        expect(gate.served[path]).toBeGreaterThan(0)
      }
    })
    await waitForNetworkSettled(queryClient)
    // ready 触发的重同步须全部完成后再开启门禁，否则其在途请求晚于门禁到达会被拒，与本用例要验证的窗口无关
    const servedBeforeReady = { ...gate.served }
    act(() => {
      sseStream.pushEvent(
        'ready',
        envelope('ready', {
          connection_id: '00000000-0000-4000-8000-000000009901',
          heartbeat_seconds: 25,
          access_token_expires_at: new Date(Date.now() + 900_000).toISOString(),
          policy_version: 1,
          config_versions: { platform: 1, tenant: 1 },
        }),
      )
    })
    await waitFor(
      () => {
        for (const path of RESYNCED_GATED_PATHS) {
          expect(gate.served[path]).toBeGreaterThan(servedBeforeReady[path] ?? 0)
        }
      },
      { timeout: 5_000 },
    )
    await waitForNetworkSettled(queryClient)
    expect(sessionStore.getState().announcementAckBlocked).toBe(false)
    expect(gate.rejected).toEqual([])

    // 服务端门禁已生效，但 announcement.changed 尚未送达：先到的是其他事件
    gate.gateActive = true
    const pendingCallsBefore = gate.pendingCalls
    act(() => {
      sseStream.pushEvent(event, envelope(event, data))
    })

    await waitFor(() => {
      expect(sessionStore.getState().announcementAckBlocked).toBe(true)
    })
    expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()
    await waitForNetworkSettled(queryClient)
    expect(gate.pendingCalls).toBeGreaterThan(pendingCallsBefore)
    expect(gate.rejected).toEqual([])
  })
})

describe('打开应用时强制公告门禁已生效（#237）', () => {
  it('首屏先经白名单接口核对门禁，直接弹出遮罩且不发出非白名单请求', async () => {
    const { queryClient, gate } = mountTenantApp({ gateActive: true })

    expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()
    expect(sessionStore.getState().announcementAckBlocked).toBe(true)
    await waitForNetworkSettled(queryClient)
    expect(screen.queryByRole('heading', { name: '消息中心' })).not.toBeInTheDocument()
    expect(gate.rejected).toEqual([])
  })
})
