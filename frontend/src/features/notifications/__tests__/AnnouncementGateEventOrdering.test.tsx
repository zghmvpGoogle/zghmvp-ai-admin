import { QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'

import {
  AnnouncementChangeType,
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
import { ApiError, setDefaultApiRuntime } from '@/lib/api-client'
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

// 导出弹窗在 task.updated 回调里直接查询的导出状态接口（同样受门禁约束）
const EXPORT_ID = '00000000-0000-4000-8000-00000000f101'
const EXPORT_STATUS_PATH = `/api/v1/tenant/users/exports/${EXPORT_ID}`
// 测试中缩短单次门禁核对的截止时间，验证悬挂时的超时与重试入口
const GATE_CHECK_TIMEOUT_MS = 300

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
    /** 待处理公告接口的应答方式：正常、5xx 或一直不应答（直到请求被中止）。 */
    pendingMode: 'normal' as 'normal' | 'error' | 'hang',
    /** 置为 true 时，下一次待处理公告请求按发出时的门禁态应答，但要等 releaseHeldPending() 才返回。 */
    holdNextPending: false,
    heldPendingCount: 0,
    releaseHeldPending: null as (() => void) | null,
    /** 被挂起的那次待处理公告请求的 MSW 请求 ID，及其处理函数是否已返回应答。 */
    heldRequestId: null as string | null,
    heldPendingResponded: false,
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
    http.get('*/api/v1/me/announcements/pending', async ({ requestId }) => {
      state.pendingCalls += 1
      if (state.pendingMode === 'error') {
        return HttpResponse.json(
          { code: ErrorCode.INTERNAL_ERROR, message: '服务暂时不可用', detail: null, request_id: 'req-5xx' },
          { status: 503 },
        )
      }
      if (state.pendingMode === 'hang') {
        // 远超客户端核对截止时间才结束（客户端此前早已中止并放弃这次请求），避免模拟服务端的处理函数永远挂起
        await new Promise<void>((resolve) => {
          setTimeout(resolve, GATE_CHECK_TIMEOUT_MS * 3)
        })
        return HttpResponse.error()
      }
      const enforcedAtRequest = state.gateActive
      const held = state.holdNextPending
      if (held) {
        state.holdNextPending = false
        state.heldPendingCount += 1
        state.heldRequestId = requestId
        await new Promise<void>((resolve) => {
          state.releaseHeldPending = resolve
        })
      }
      if (held) {
        state.heldPendingResponded = true
      }
      return HttpResponse.json({
        server_now: new Date().toISOString(),
        urgent_pending: enforcedAtRequest ? [makeEnforcedAnnouncement()] : [],
        important_unread: [],
        active_banners: [],
      })
    }),
    ...RESYNCED_GATED_PATHS.map(gated),
    gated(EXPORT_STATUS_PATH),
  )
  return state
}

const activeManagers: Array<{ dispose: () => void }> = []

function mountTenantApp(options?: {
  gateActive?: boolean
  pendingMode?: 'normal' | 'error' | 'hang'
  checkTimeoutMs?: number
}) {
  const queryClient = createAppQueryClient()
  const sseStream = createControllableSseStream()
  const session = makeTenantSession()
  const gate = installGateServer(session)
  gate.gateActive = options?.gateActive ?? false
  gate.pendingMode = options?.pendingMode ?? 'normal'
  const sessionManager = createSessionManager({
    store: sessionStore,
    queryClient,
    lockProvider: createInMemoryLockProvider(),
    broadcastChannel: createNoopChannel(),
    sseFetchImpl: sseStream.fetchImpl,
    announcementGateCheckTimeoutMs: options?.checkTimeoutMs ?? GATE_CHECK_TIMEOUT_MS,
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
  return { queryClient, sseStream, gate, sessionManager }
}

// 网络静止判定：apiFetch 在真正发出请求前还有异步步骤，React Query 的 isFetching 也统计不到 SSE 处理函数
// 直接发出的门禁核对请求，因此要求连续一段时间既无在途请求、也无新请求发出
const QUIET_PERIOD_MS = 150
const inflightRequests = new Map<string, string>()
let lastRequestActivityAt = 0
server.events.on('request:start', ({ request, requestId }) => {
  inflightRequests.set(requestId, new URL(request.url).pathname)
  lastRequestActivityAt = performance.now()
})
server.events.on('request:end', ({ requestId }) => {
  inflightRequests.delete(requestId)
  lastRequestActivityAt = performance.now()
})

/** 客户端中止的那一个请求不会再触发 request:end，按请求 ID 从在途集合中剔除。 */
function forgetAbandonedRequest(requestId: string | null) {
  expect(requestId).not.toBeNull()
  inflightRequests.delete(requestId ?? '')
}

/** 客户端超时中止的请求不会再触发 request:end，按路径从在途集合中剔除。 */
function forgetAbandonedRequests(pathname: string) {
  for (const [requestId, path] of inflightRequests) {
    if (path === pathname) {
      inflightRequests.delete(requestId)
    }
  }
}

async function waitForNetworkSettled(queryClient: { isFetching: () => number }) {
  await waitFor(
    () => {
      expect(inflightRequests.size).toBe(0)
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

type MountedTenantApp = ReturnType<typeof mountTenantApp>

/** 收件人在线：首屏非白名单接口加载完成、SSE 已建连，且 ready 触发的重同步也已全部完成。 */
async function bringRecipientOnline({ queryClient, sseStream, gate }: MountedTenantApp) {
  await waitFor(() => {
    expect(sessionStore.getState().session?.session_type).toBe(SessionType.tenant)
    expect(gate.pendingCalls).toBeGreaterThan(0)
    expect(sseStream.isConnected()).toBe(true)
    for (const path of RESYNCED_GATED_PATHS) {
      expect(gate.served[path]).toBeGreaterThan(0)
    }
  })
  await waitForNetworkSettled(queryClient)
  // ready 触发的重同步须全部完成后再开启门禁，否则其在途请求晚于门禁到达会被拒，与本组用例要验证的窗口无关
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
}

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
    const app = mountTenantApp()
    const { queryClient, sseStream, gate } = app
    await bringRecipientOnline(app)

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

function expectLocalAckRequired(error: unknown) {
  expect(error).toBeInstanceOf(ApiError)
  expect((error as ApiError).code).toBe(ErrorCode.ANNOUNCEMENT_ACK_REQUIRED)
}

describe('任何请求来源都先经门禁闸门（#237 终审）', () => {
  it('导出弹窗式的 task.updated 回调直接查询导出状态：先核对门禁并在本地拒绝，不发出请求', async () => {
    const app = mountTenantApp()
    const { queryClient, sseStream, gate, sessionManager } = app
    await bringRecipientOnline(app)

    // 模拟导出弹窗：自行订阅 task.updated，并在回调里直接调用接口（不经任何业务层门禁判断）
    const captured: { exportStatusRequest: Promise<unknown> | null } = { exportStatusRequest: null }
    const unsubscribe = sessionManager.sseClient.subscribe('task.updated', () => {
      captured.exportStatusRequest = sessionManager.apiFetch(EXPORT_STATUS_PATH).catch((error: unknown) => error)
    })
    try {
      gate.gateActive = true
      act(() => {
        sseStream.pushEvent(
          'task.updated',
          envelope('task.updated', {
            task_id: TASK_ID,
            kind: 'exports.generate',
            status: TaskStatus.succeeded,
            state_version: 3,
            progress_percent: 100,
            subject_type: 'export_job',
            subject_id: EXPORT_ID,
          }),
        )
      })
      await waitFor(() => {
        expect(captured.exportStatusRequest).not.toBeNull()
      })
      expectLocalAckRequired(await captured.exportStatusRequest)
      expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()
      await waitForNetworkSettled(queryClient)
      expect(gate.rejected).toEqual([])
    } finally {
      unsubscribe()
    }
  })

  it('门禁生效后已挂载页面的轮询请求在本地拒绝，不再发出', async () => {
    const app = mountTenantApp()
    const { queryClient, sseStream, gate, sessionManager } = app
    await bringRecipientOnline(app)

    gate.gateActive = true
    act(() => {
      sseStream.pushEvent(
        'announcement.changed',
        envelope('announcement.changed', {
          source: AnnouncementSource.tenant,
          version_id: VER_ID,
          change: AnnouncementChangeType.published,
        }),
      )
    })
    expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()
    await waitForNetworkSettled(queryClient)

    // 模拟考核批次等页面的定时轮询：遮罩打开后每个周期仍会触发请求
    for (let tick = 0; tick < 3; tick += 1) {
      expectLocalAckRequired(await sessionManager.apiFetch(EXPORT_STATUS_PATH).catch((error: unknown) => error))
    }
    await waitForNetworkSettled(queryClient)
    expect(gate.rejected).toEqual([])
  })

  it('断网恢复后的自动补拉先核对门禁，门禁已生效时直接弹出遮罩', async () => {
    const app = mountTenantApp()
    const { queryClient, gate } = app
    await bringRecipientOnline(app)

    gate.gateActive = true
    act(() => {
      window.dispatchEvent(new Event('offline'))
    })
    act(() => {
      window.dispatchEvent(new Event('online'))
    })

    expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()
    await waitForNetworkSettled(queryClient)
    expect(gate.rejected).toEqual([])
  })

  it('核对期间公告已在其他标签页确认：迟到的旧核对结果不会重新拦截', async () => {
    const app = mountTenantApp()
    const { queryClient, sseStream, gate } = app
    await bringRecipientOnline(app)

    // 门禁生效后先到 task.updated：由此发起的门禁核对读到强制公告，但响应迟迟不返回
    gate.gateActive = true
    gate.holdNextPending = true
    act(() => {
      sseStream.pushEvent(
        'task.updated',
        envelope('task.updated', {
          task_id: TASK_ID,
          kind: 'exports.generate',
          status: TaskStatus.running,
          state_version: 2,
          progress_percent: 50,
          subject_type: 'export_job',
          subject_id: EXPORT_ID,
        }),
      )
    })
    await waitFor(() => {
      expect(gate.heldPendingCount).toBe(1)
    })

    // 随后 announcement.changed 到达，提醒中心弹出遮罩
    act(() => {
      sseStream.pushEvent(
        'announcement.changed',
        envelope('announcement.changed', {
          source: AnnouncementSource.tenant,
          version_id: VER_ID,
          change: AnnouncementChangeType.published,
        }),
      )
    })
    expect(await screen.findByTestId('urgent-overlay-dialog')).toBeInTheDocument()

    // 另一标签页确认公告：门禁解除并通过 announcement.acknowledged 同步，遮罩消失
    gate.gateActive = false
    act(() => {
      sseStream.pushEvent(
        'announcement.acknowledged',
        envelope('announcement.acknowledged', {
          source: AnnouncementSource.tenant,
          version_id: VER_ID,
          acknowledged_at: new Date().toISOString(),
        }),
      )
    })
    await waitFor(() => {
      expect(sessionStore.getState().announcementAckBlocked).toBe(false)
    })
    await waitFor(() => {
      expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
    })

    // 迟到的旧核对结果（仍含强制公告）此时才返回；门禁解除时客户端已中止这次核对，模拟服务端不再报告其结束
    act(() => {
      gate.releaseHeldPending?.()
    })
    await waitFor(() => {
      expect(gate.heldPendingResponded).toBe(true)
    })
    // 只剔除被中止的这一个请求，其余同路径核对仍由网络静止检查覆盖
    forgetAbandonedRequest(gate.heldRequestId)
    await waitForNetworkSettled(queryClient)
    expect(sessionStore.getState().announcementAckBlocked).toBe(false)
    expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
    expect(gate.rejected).toEqual([])
  })
})

describe('公告在本页进入门禁态前已确认（#238 终审第 3 轮）', () => {
  it('迟到的旧“有强制公告”核对结果不写回、不拦截，等待中的业务请求重新核对后放行', async () => {
    // 本用例要验证代次判定而非截止时间，单次核对给足时间
    const app = mountTenantApp({ checkTimeoutMs: 10_000 })
    const { queryClient, sseStream, gate } = app
    await bringRecipientOnline(app)
    const tasksServedBefore = gate.served['/api/v1/me/tasks'] ?? 0

    // 门禁生效后先到 task.updated：补拉 /me/tasks 前发起的门禁核对读到强制公告，但响应迟迟不返回
    gate.gateActive = true
    gate.holdNextPending = true
    act(() => {
      sseStream.pushEvent(
        'task.updated',
        envelope('task.updated', {
          task_id: TASK_ID,
          kind: 'exports.generate',
          status: TaskStatus.succeeded,
          state_version: 3,
          progress_percent: 100,
          subject_type: 'export_job',
          subject_id: TASK_ID,
        }),
      )
    })
    await waitFor(() => {
      expect(gate.heldPendingCount).toBe(1)
    })

    // announcement.changed 尚未送达本页（本页从未进入门禁态）时公告已在别处确认，门禁解除
    gate.gateActive = false
    act(() => {
      sseStream.pushEvent(
        'announcement.acknowledged',
        envelope('announcement.acknowledged', {
          source: AnnouncementSource.tenant,
          version_id: VER_ID,
          acknowledged_at: new Date().toISOString(),
        }),
      )
    })
    expect(sessionStore.getState().announcementAckBlocked).toBe(false)
    // 记录此后门禁态的每次变化：哪怕短暂重新锁定（随后被提醒中心的补拉解除）也算失败
    const blockedTransitions: boolean[] = []
    const unsubscribe = sessionStore.subscribe((state, previous) => {
      if (state.announcementAckBlocked !== previous.announcementAckBlocked) {
        blockedTransitions.push(state.announcementAckBlocked)
      }
    })

    // 旧核对结果（仍含强制公告）此时才返回
    act(() => {
      gate.releaseHeldPending?.()
    })
    await waitFor(() => {
      expect(gate.served['/api/v1/me/tasks']).toBeGreaterThan(tasksServedBefore)
    })
    await waitForNetworkSettled(queryClient)
    unsubscribe()
    expect(blockedTransitions).toEqual([])
    expect(sessionStore.getState().announcementAckBlocked).toBe(false)
    expect(screen.queryByTestId('urgent-overlay-dialog')).not.toBeInTheDocument()
    expect(gate.rejected).toEqual([])
  })
})

describe('首次门禁核对失败或悬挂（#237 终审）', () => {
  it.each([
    { name: '核对返回 5xx', pendingMode: 'error' as const },
    { name: '核对一直无响应', pendingMode: 'hang' as const },
  ])('$name：不放行业务请求，给出可见的重试入口，重试成功后加载页面', async ({ pendingMode }) => {
    const user = userEvent.setup()
    const { queryClient, gate } = mountTenantApp({ gateActive: true, pendingMode })

    expect(await screen.findByTestId('announcement-gate-unavailable')).toBeInTheDocument()
    if (pendingMode === 'hang') {
      forgetAbandonedRequests('/api/v1/me/announcements/pending')
    }
    await waitForNetworkSettled(queryClient)
    expect(screen.queryByRole('heading', { name: '消息中心' })).not.toBeInTheDocument()
    expect(gate.rejected).toEqual([])
    for (const path of RESYNCED_GATED_PATHS) {
      expect(gate.served[path]).toBe(0)
    }

    // 服务恢复且门禁已解除后重试：放行并加载页面
    gate.gateActive = false
    gate.pendingMode = 'normal'
    await user.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByRole('heading', { name: '消息中心' })).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.queryByTestId('announcement-gate-unavailable')).not.toBeInTheDocument()
    })
    await waitForNetworkSettled(queryClient)
    expect(gate.served['/api/v1/me/notifications']).toBeGreaterThan(0)
    expect(gate.rejected).toEqual([])
  })
})
