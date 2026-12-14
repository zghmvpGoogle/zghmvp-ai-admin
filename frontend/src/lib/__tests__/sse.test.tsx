import { act, render, screen } from '@testing-library/react'
import { useState } from 'react'

import {
  ErrorCode,
  SessionType,
  TaskStatus,
  type CurrentSessionResponse,
  type SseEvent,
  type SseReadyEvent,
  type SseTaskUpdatedEvent,
} from '@/api/generated/model'
import { useSessionAutoRefresh } from '@/features/session/hooks'
import { CSRF_HEADER_NAME, CSRF_HEADER_VALUE } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import {
  createInMemoryLockProvider,
  type SessionBroadcastChannel,
  type SessionBroadcastMessage,
} from '@/lib/session-coordinator'
import { createSessionManager } from '@/lib/session-manager'
import {
  computeSseBackoffMs,
  createSseClient,
  createSseFrameParser,
  parseSseEventFrame,
  useSseEvent,
  useSseResync,
  type SseClient,
} from '@/lib/sse'
import { createSessionStore } from '@/stores/session-store'
import { emptyPendingAnnouncementsResponse, PENDING_ANNOUNCEMENTS_PATH } from '@/test/announcement-gate-helpers'

class InMemoryBroadcastBus {
  private readonly listeners = new Map<symbol, (message: SessionBroadcastMessage) => void>()

  createChannel(): SessionBroadcastChannel {
    const key = Symbol('channel')
    const localListeners = new Set<(message: SessionBroadcastMessage) => void>()
    this.listeners.set(key, (msg) => {
      for (const listener of localListeners) {
        listener(msg)
      }
    })
    return {
      postMessage: (message) => {
        for (const [peerKey, dispatch] of this.listeners.entries()) {
          if (peerKey !== key) {
            dispatch(message)
          }
        }
      },
      subscribe: (listener) => {
        localListeners.add(listener)
        return () => {
          localListeners.delete(listener)
        }
      },
      close: () => {
        localListeners.clear()
        this.listeners.delete(key)
      },
    }
  }
}

interface ControlledSseConnection {
  readonly token: string | null
  readonly headers: Headers
  readonly cache: RequestCache | undefined
  readonly signal: AbortSignal | undefined
  readonly pushRaw: (raw: string | Uint8Array) => void
  readonly pushEvent: (event: SseEvent) => void
  readonly close: () => void
  readonly error: (err: Error) => void
}

function createControlledSseFetch() {
  const encoder = new TextEncoder()
  const connections: ControlledSseConnection[] = []

  const fetchImpl: typeof fetch = (_input, init) => {
    const headers = new Headers(init?.headers)
    const auth = headers.get('Authorization')
    const token = auth?.startsWith('Bearer ') ? auth.slice(7) : null
    let controller!: ReadableStreamDefaultController<Uint8Array>
    const stream = new ReadableStream<Uint8Array>({
      start(ctrl) {
        controller = ctrl
      },
    })
    const conn: ControlledSseConnection = {
      token,
      headers,
      cache: init?.cache,
      signal: init?.signal ?? undefined,
      pushRaw(raw) {
        controller.enqueue(typeof raw === 'string' ? encoder.encode(raw) : raw)
      },
      pushEvent(event) {
        controller.enqueue(encoder.encode(`event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`))
      },
      close() {
        controller.close()
      },
      error(err) {
        controller.error(err)
      },
    }
    connections.push(conn)
    return Promise.resolve(
      new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      }),
    )
  }

  return { fetchImpl, connections }
}

function makeReadyEvent(overrides?: Partial<SseReadyEvent>): SseReadyEvent {
  return {
    type: 'ready',
    tenant_id: '00000000-0000-4000-8000-000000000010',
    session_version: 2,
    emitted_at: '2026-12-05T08:00:00Z',
    data: {
      connection_id: 'conn-1',
      heartbeat_seconds: 15,
      access_token_expires_at: '2026-12-05T08:15:00Z',
      policy_version: 1,
      config_versions: { platform: 1, tenant: 1 },
    },
    ...overrides,
  }
}

function makeTaskEvent(overrides?: Partial<SseTaskUpdatedEvent>): SseTaskUpdatedEvent {
  return {
    type: 'task.updated',
    tenant_id: '00000000-0000-4000-8000-000000000010',
    session_version: 2,
    emitted_at: '2026-12-05T08:00:01Z',
    data: {
      task_id: '00000000-0000-4000-8000-000000000501',
      kind: 'exports.generate',
      status: TaskStatus.running,
      state_version: 2,
      progress_percent: 45,
      subject_type: 'export_job',
      subject_id: '00000000-0000-4000-8000-000000000501',
    },
    ...overrides,
  }
}

function makeTenantSession(
  tenantId: string,
  tenantCode: string,
  sessionVersion: number,
  watermarkEnabled = false,
): CurrentSessionResponse {
  return {
    session_type: SessionType.tenant,
    session_version: sessionVersion,
    password_change_required: false,
    can_enter_platform: false,
    account: {
      account_id: '00000000-0000-4000-8000-000000000001',
      username: 'zhang_ming',
      display_name: '张明',
      email: 'zhang_ming@example.com',
    },
    tenant: {
      tenant_id: tenantId,
      code: tenantCode,
      name: `租户 ${tenantCode}`,
    },
    employee: {
      employee_id: '00000000-0000-4000-8000-000000000101',
      employee_no: 'EMP001',
      display_name: '张明',
      primary_department: {
        department_id: '00000000-0000-4000-8000-000000000201',
        name: '销售一部',
      },
    },
    display: {
      watermark: {
        enabled: watermarkEnabled,
        text: `张明 zhang_ming (${tenantCode})`,
      },
    },
    menus: [],
    permissions: ['user:employee:read'],
  }
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

async function flushMicrotasks(rounds = 6): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
  }
}

describe('lib/sse.ts（F1 帧解析/退避/补拉/过滤、F2 双标签单次刷新、切租户断流与 F3 水印零轮询）', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  test('F1：帧解析器支持跨块字节边界、CRLF 拆块、多行 data 与注释行忽略', () => {
    const parser = createSseFrameParser()
    const encoder = new TextEncoder()

    const payloadJson = JSON.stringify(makeTaskEvent())
    const splitAt = payloadJson.indexOf(',"data":')
    // 构造多行 data + CRLF + 注释心跳，并刻意在 \r 与 \n 之间及 UTF-8 字节边界切块
    const raw =
      `: ping\r\n` +
      `: 注释中文内容\r\n` +
      `event: task.updated\r\n` +
      `data: ${payloadJson.slice(0, splitAt)}\r\n` +
      `data: ${payloadJson.slice(splitAt)}\r\n` +
      `\r\n`

    const bytes = encoder.encode(raw)
    const frames = []
    // 逐 3 字节喂入，覆盖任意分块边界、多字节中文拆分与 CRLF 拆分
    for (let offset = 0; offset < bytes.length; offset += 3) {
      frames.push(...parser.feed(bytes.slice(offset, offset + 3)))
    }
    frames.push(...parser.flush())

    expect(frames).toHaveLength(1)
    const firstFrame = frames[0]
    if (!firstFrame) {
      throw new Error('Expected parsed SSE frame')
    }
    expect(firstFrame.event).toBe('task.updated')
    const parsed = parseSseEventFrame(firstFrame)
    expect(parsed).not.toBeNull()
    expect(parsed?.type).toBe('task.updated')
    if (parsed?.type === 'task.updated') {
      expect(parsed.data.progress_percent).toBe(45)
    }
  })

  test('F1：退避序列满足 1s 起、指数倍增至 30s 上限、±20% 抖动，并在收到 ready 后归零触发补拉', async () => {
    // 校验确定性边界（random=0 -> -20%，random=0.5 -> 0%，random=1 -> +20%）
    expect(computeSseBackoffMs(0, { random: () => 0.5 })).toBe(1000)
    expect(computeSseBackoffMs(1, { random: () => 0.5 })).toBe(2000)
    expect(computeSseBackoffMs(2, { random: () => 0.5 })).toBe(4000)
    expect(computeSseBackoffMs(5, { random: () => 0.5 })).toBe(30_000)
    expect(computeSseBackoffMs(0, { random: () => 0 })).toBe(800)
    expect(computeSseBackoffMs(0, { random: () => 1 })).toBe(1200)

    vi.useFakeTimers()
    const sse = createControlledSseFetch()
    const scheduledDelays: number[] = []
    const receivedTasks: SseTaskUpdatedEvent[] = []
    const resyncs: SseReadyEvent[] = []

    const client = createSseClient({
      allowedOrigin: 'http://localhost',
      getAccessToken: () => 'tok-1',
      refreshAccessToken: () => Promise.reject(new Error('should not refresh')),
      getSessionStamp: () => ({
        sessionType: SessionType.tenant,
        sessionVersion: 2,
        tenantId: '00000000-0000-4000-8000-000000000010',
        localVersion: 1,
      }),
      fetchImpl: sse.fetchImpl,
      random: () => 0.5,
      setTimeoutImpl: (cb, ms) => {
        scheduledDelays.push(ms)
        return globalThis.setTimeout(cb, ms)
      },
    })

    client.subscribe('task.updated', (ev) => {
      receivedTasks.push(ev)
    })
    client.subscribeResync((ev) => {
      resyncs.push(ev)
    })

    client.start()
    await flushMicrotasks()

    expect(sse.connections).toHaveLength(1)
    const conn0 = sse.connections[0]
    if (!conn0) throw new Error('Expected connection 0')
    expect(conn0.token).toBe('tok-1')
    expect(conn0.headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE)
    expect(conn0.cache).toBe('no-store')

    // 1. 收到不匹配租户与不匹配会话版本的事件均被丢弃；匹配的事件正常到达
    conn0.pushEvent(makeTaskEvent({ tenant_id: '00000000-0000-4000-8000-000000000099' }))
    conn0.pushEvent(makeTaskEvent({ session_version: 1 }))
    conn0.pushEvent(makeTaskEvent())
    await flushMicrotasks()
    expect(receivedTasks).toHaveLength(1)

    // 2. 连续 2 次意外 EOF → 退避序列 1000ms、2000ms
    conn0.close()
    await flushMicrotasks()
    expect(scheduledDelays).toEqual([1000])

    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(sse.connections).toHaveLength(2)
    const conn1 = sse.connections[1]
    if (!conn1) throw new Error('Expected connection 1')

    conn1.close()
    await flushMicrotasks()
    expect(scheduledDelays).toEqual([1000, 2000])

    await vi.advanceTimersByTimeAsync(2000)
    await flushMicrotasks()
    expect(sse.connections).toHaveLength(3)
    const conn2 = sse.connections[2]
    if (!conn2) throw new Error('Expected connection 2')

    // 3. 收到 ready → 触发 resync 补拉并将退避计数归零（下次断开回到 1000ms）
    conn2.pushEvent(makeReadyEvent())
    await flushMicrotasks()
    expect(resyncs).toHaveLength(1)
    expect(client.getState()).toBe('open')

    conn2.close()
    await flushMicrotasks()
    expect(scheduledDelays).toEqual([1000, 2000, 1000])

    client.stop()
  })

  test('F2：两个标签页同时收到 reauth_required 时只发起一次刷新请求，且两边都以新令牌重连；刷新撤销时两边回登录页', async () => {
    const bus = new InMemoryBroadcastBus()
    const sharedLocks = createInMemoryLockProvider()
    const tenantId = '00000000-0000-4000-8000-000000000010'
    let refreshCalls = 0
    let failRefreshWithRevoked = false

    const makeApiFetch = (): typeof fetch => (input) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
      if (url.pathname === '/api/v1/session/refresh') {
        refreshCalls += 1
        if (failRefreshWithRevoked) {
          return Promise.resolve(
            jsonResponse(
              {
                code: ErrorCode.AUTH_SESSION_REVOKED,
                message: '会话已在其他设备撤销',
                detail: null,
              },
              401,
            ),
          )
        }
        return Promise.resolve(
          jsonResponse(
            {
              access_token: `refreshed-token-${String(refreshCalls)}`,
              expires_in: 900,
              session_type: SessionType.tenant,
              session_version: 2,
              tenant_id: tenantId,
            },
            200,
          ),
        )
      }
      if (url.pathname === '/api/v1/session/me') {
        return Promise.resolve(jsonResponse(makeTenantSession(tenantId, 'alpha', 2), 200))
      }
      throw new Error(`Unexpected API path: ${url.pathname}`)
    }

    const sseA = createControlledSseFetch()
    const sseB = createControlledSseFetch()
    const navA: string[] = []
    const navB: string[] = []

    const tabA = createSessionManager({
      tabId: 'tab-a',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: sharedLocks,
      broadcastChannel: bus.createChannel(),
      fetchImpl: makeApiFetch(),
      sseFetchImpl: sseA.fetchImpl,
      allowedOrigin: 'http://localhost',
      navigate: (path) => {
        navA.push(path)
      },
    })
    const tabB = createSessionManager({
      tabId: 'tab-b',
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: sharedLocks,
      broadcastChannel: bus.createChannel(),
      fetchImpl: makeApiFetch(),
      sseFetchImpl: sseB.fetchImpl,
      allowedOrigin: 'http://localhost',
      navigate: (path) => {
        navB.push(path)
      },
    })

    try {
      // 两页进入同一租户工作会话，各自建立第 1 条 SSE 连接
      await tabA.switchSession({
        accessToken: 'initial-token',
        expiresIn: 900,
        broadcast: false,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 2, tenantId },
      })
      await tabB.switchSession({
        accessToken: 'initial-token',
        expiresIn: 900,
        broadcast: false,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 2, tenantId },
      })
      await flushMicrotasks()

      expect(sseA.connections).toHaveLength(1)
      expect(sseB.connections).toHaveLength(1)
      expect(sseA.connections[0]?.token).toBe('initial-token')
      expect(sseB.connections[0]?.token).toBe('initial-token')

      // 两边同时收到 reauth_required → 共享 Web Locks + BroadcastChannel 只发出 1 次 /session/refresh
      const reauthEvent: SseEvent = {
        type: 'reauth_required',
        tenant_id: tenantId,
        session_version: 2,
        emitted_at: '2026-12-05T08:15:00Z',
        data: { reason: 'token_expired' },
      }
      sseA.connections[0]?.pushEvent(reauthEvent)
      sseB.connections[0]?.pushEvent(reauthEvent)

      await vi.waitFor(() => {
        expect(sseA.connections).toHaveLength(2)
        expect(sseB.connections).toHaveLength(2)
      })
      expect(refreshCalls).toBe(1)
      expect(sseA.connections[1]?.token).toBe('refreshed-token-1')
      expect(sseB.connections[1]?.token).toBe('refreshed-token-1')

      // 第二轮同时收到 reauth_required，且服务端返回 AUTH_SESSION_REVOKED → 两边均回登录页
      failRefreshWithRevoked = true
      sseA.connections[1]?.pushEvent(reauthEvent)
      sseB.connections[1]?.pushEvent(reauthEvent)

      await vi.waitFor(() => {
        expect(navA).toContain('/login')
        expect(navB).toContain('/login')
      })
      expect(refreshCalls).toBe(2)
      expect(tabA.sseClient.getState()).toBe('closed')
      expect(tabB.sseClient.getState()).toBe('closed')
    } finally {
      tabA.dispose()
      tabB.dispose()
    }
  })

  test('切换租户：第 1 步立即中止旧租户 SSE 流，第 4 步以新令牌重建，切换前迟到事件绝不进入页面', async () => {
    const bus = new InMemoryBroadcastBus()
    const tenantA = '00000000-0000-4000-8000-000000000010'
    const tenantB = '00000000-0000-4000-8000-000000000020'
    let activeTenant: 'A' | 'B' = 'A'

    let resolveSecondMe!: (res: Response) => void
    const secondMeGate = new Promise<Response>((resolve) => {
      resolveSecondMe = resolve
    })

    const sse = createControlledSseFetch()
    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      allowedOrigin: 'http://localhost',
      sseFetchImpl: sse.fetchImpl,
      fetchImpl: (input) => {
        const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
        if (url.pathname === '/api/v1/session/tenant') {
          activeTenant = 'B'
          return Promise.resolve(
            jsonResponse(
              {
                access_token: 'token-tenant-b',
                expires_in: 900,
                session_type: SessionType.tenant,
                session_version: 3,
                tenant_id: tenantB,
              },
              200,
            ),
          )
        }
        if (url.pathname === '/api/v1/session/me') {
          if (activeTenant === 'A') {
            return Promise.resolve(jsonResponse(makeTenantSession(tenantA, 'alpha', 2), 200))
          }
          return secondMeGate
        }
        if (url.pathname === PENDING_ANNOUNCEMENTS_PATH) {
          return Promise.resolve(emptyPendingAnnouncementsResponse())
        }
        throw new Error(`Unexpected path: ${url.pathname}`)
      },
    })

    const observedEvents: SseTaskUpdatedEvent[] = []
    manager.sseClient.subscribe('task.updated', (ev) => {
      observedEvents.push(ev)
    })

    try {
      await manager.switchSession({
        accessToken: 'token-tenant-a',
        expiresIn: 900,
        broadcast: false,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 2, tenantId: tenantA },
      })
      await flushMicrotasks()

      expect(sse.connections).toHaveLength(1)
      const connA = sse.connections[0]
      if (!connA) throw new Error('Expected connA')
      expect(connA.token).toBe('token-tenant-a')
      expect(connA.signal?.aborted).toBe(false)

      // 发起切换至租户 B（在 /session/me 尚未返回前，第 1 步必须已中止旧流）
      const enterPromise = manager.enterTenantWorkspace(tenantB)
      // 切换请求先经强制公告门禁核对（白名单待处理公告）再发出
      await vi.waitFor(() => {
        expect(connA.signal?.aborted).toBe(true)
      })

      // 切换前旧流推送迟到事件 → 必须被丢弃
      try {
        connA.pushEvent(makeTaskEvent({ tenant_id: tenantA, session_version: 2 }))
      } catch {
        // 已取消流抛出属于预期
      }
      await flushMicrotasks()
      expect(observedEvents).toHaveLength(0)

      // 放行租户 B 的 /session/me → 第 4 步以新令牌重建 SSE 连接
      resolveSecondMe(jsonResponse(makeTenantSession(tenantB, 'beta', 3), 200))
      await enterPromise
      await flushMicrotasks()

      expect(sse.connections).toHaveLength(2)
      const connB = sse.connections[1]
      if (!connB) throw new Error('Expected connB')
      expect(connB.token).toBe('token-tenant-b')

      // 即使新流错误塞入旧租户 A 信封，也因 tenant_id/session_version 不符被丢弃
      connB.pushEvent(makeTaskEvent({ tenant_id: tenantA, session_version: 2 }))
      connB.pushEvent(makeTaskEvent({ tenant_id: tenantB, session_version: 3 }))
      await flushMicrotasks()

      expect(observedEvents).toHaveLength(1)
      expect(observedEvents[0]?.tenant_id).toBe(tenantB)
    } finally {
      manager.dispose()
    }
  })

  test.each(['同一租户', '同一租户前次同步失败', '切换租户'] as const)(
    '%s：旧补拉尚未完成时，新事件仍能触发当前会话同步',
    async (scenario) => {
      const first = '00000000-0000-4000-8000-000000000010'
      const second = '00000000-0000-4000-8000-000000000020'
      const switching = scenario === '切换租户'
      const sse = createControlledSseFetch()
      let resolvePending!: (value: Response) => void
      const pending = new Promise<Response>((resolve) => {
        resolvePending = resolve
      })
      let tenantId = first
      let version = 2
      let enabled = false
      let oldSignal: AbortSignal | null | undefined
      let meCalls = 0
      const failFirst = scenario === '同一租户前次同步失败'
      const onSyncError = vi.fn()
      const seen: boolean[] = []
      const manager = createSessionManager({
        store: createSessionStore(),
        queryClient: createAppQueryClient(),
        lockProvider: createInMemoryLockProvider(),
        broadcastChannel: new InMemoryBroadcastBus().createChannel(),
        allowedOrigin: 'http://localhost',
        sseFetchImpl: sse.fetchImpl,
        onSyncError,
        onSessionSynced: (session) => seen.push(session?.display?.watermark.enabled === true),
        fetchImpl: (input, init) => {
          const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
          if (url.pathname === PENDING_ANNOUNCEMENTS_PATH) return Promise.resolve(emptyPendingAnnouncementsResponse())
          if (url.pathname !== '/api/v1/session/me') throw new Error(`意外请求 ${url.pathname}`)
          meCalls += 1
          if (meCalls === 2) {
            oldSignal = init?.signal
            return pending
          }
          return Promise.resolve(
            jsonResponse(makeTenantSession(tenantId, tenantId === first ? 'alpha' : 'beta', version, enabled)),
          )
        },
      })
      const received: number[] = []
      const unsubscribe = manager.sseClient.subscribe('config.changed', (event) => received.push(event.data.version))
      const enter = () =>
        manager.switchSession({
          accessToken: `test-${String(version)}`,
          expiresIn: 900,
          broadcast: false,
          tokenMeta: { sessionType: SessionType.tenant, sessionVersion: version, tenantId },
        })
      const change = (changeVersion: number) =>
        sse.connections.at(-1)?.pushEvent({
          type: 'config.changed',
          tenant_id: tenantId,
          session_version: version,
          emitted_at: '2026-12-05T08:05:00Z',
          data: { scope: 'tenant', version: changeVersion },
        })
      try {
        await enter()
        await vi.waitFor(() => {
          expect(sse.connections).toHaveLength(1)
        })
        change(2)
        await vi.waitFor(() => {
          expect(meCalls).toBe(2)
        })
        if (switching) {
          tenantId = second
          version = 3
          await enter()
          expect(oldSignal?.aborted).toBe(true)
          await vi.waitFor(() => {
            expect(sse.connections).toHaveLength(2)
          })
        }
        enabled = true
        change(3)
        if (!switching) {
          change(4)
          await vi.waitFor(() => {
            expect(received).toEqual([2, 3, 4])
          })
          expect(meCalls).toBe(2)
          resolvePending(
            failFirst
              ? jsonResponse({ code: ErrorCode.INTERNAL_ERROR, message: '本次同步失败', detail: null }, 500)
              : jsonResponse(makeTenantSession(first, 'alpha', 2)),
          )
        }
        if (switching)
          await vi.waitFor(() => {
            expect(received).toEqual([2, 3])
          })
        await vi.waitFor(() => {
          expect(meCalls).toBe(switching ? 4 : 3)
        })
        await vi.waitFor(() => {
          expect(manager.store.getState().session?.display?.watermark.enabled).toBe(true)
        })
        if (switching) resolvePending(jsonResponse(makeTenantSession(first, 'alpha', 2)))
        await pending
        await flushMicrotasks()
        expect(onSyncError).toHaveBeenCalledTimes(failFirst ? 1 : 0)
        expect(meCalls).toBe(switching ? 4 : 3)
        expect(manager.store.getState().session?.tenant?.tenant_id).toBe(tenantId)
        expect(manager.store.getState().session?.display?.watermark.enabled).toBe(true)
        expect(seen.at(-1)).toBe(true)
      } finally {
        resolvePending(jsonResponse(makeTenantSession(first, 'alpha', 2)))
        unsubscribe()
        manager.dispose()
      }
    },
  )

  test.each([false, true])('旧租户响应在新租户补拉期间完成，后续是否又来一条新事件 %s', async (extraChange) => {
    const first = '00000000-0000-4000-8000-000000000010'
    const second = '00000000-0000-4000-8000-000000000020'
    const sse = createControlledSseFetch()
    let resolveOld!: (value: Response) => void
    let resolveNew!: (value: Response) => void
    const oldGate = new Promise<Response>((resolve) => {
      resolveOld = resolve
    })
    const newGate = new Promise<Response>((resolve) => {
      resolveNew = resolve
    })
    let meCalls = 0
    let oldSignal: AbortSignal | null | undefined
    const onSyncError = vi.fn()
    const seen: string[] = []
    const received: number[] = []
    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: new InMemoryBroadcastBus().createChannel(),
      allowedOrigin: 'http://localhost',
      sseFetchImpl: sse.fetchImpl,
      onSyncError,
      onSessionSynced: (session) =>
        seen.push(`${String(session?.tenant?.code)}/${String(session?.display?.watermark.enabled)}`),
      fetchImpl: (input, init) => {
        const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
        if (url.pathname === PENDING_ANNOUNCEMENTS_PATH) return Promise.resolve(emptyPendingAnnouncementsResponse())
        if (url.pathname !== '/api/v1/session/me') throw new Error(`意外请求 ${url.pathname}`)
        meCalls += 1
        if (meCalls === 1) return Promise.resolve(jsonResponse(makeTenantSession(first, 'alpha', 2)))
        if (meCalls === 2) {
          oldSignal = init?.signal
          return oldGate
        }
        if (meCalls === 3) return Promise.resolve(jsonResponse(makeTenantSession(second, 'beta', 3)))
        if (meCalls === 4) return newGate
        if (meCalls === 5) return Promise.resolve(jsonResponse(makeTenantSession(second, 'beta', 3, true)))
        throw new Error(`补拉次数异常 ${String(meCalls)}`)
      },
    })
    const unsubscribe = manager.sseClient.subscribe('config.changed', (event) => received.push(event.data.version))
    const enter = (tenantId: string, sessionVersion: number) =>
      manager.switchSession({
        accessToken: `test-${String(sessionVersion)}`,
        expiresIn: 900,
        broadcast: false,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion, tenantId },
      })
    const change = (version: number) =>
      sse.connections.at(-1)?.pushEvent({
        type: 'config.changed',
        tenant_id: version === 2 ? first : second,
        session_version: version === 2 ? 2 : 3,
        emitted_at: '2026-12-05T08:05:00Z',
        data: { scope: 'tenant', version },
      })
    try {
      await enter(first, 2)
      await vi.waitFor(() => {
        expect(sse.connections).toHaveLength(1)
      })
      change(2)
      await vi.waitFor(() => {
        expect(meCalls).toBe(2)
      })
      await enter(second, 3)
      expect(oldSignal?.aborted).toBe(true)
      await vi.waitFor(() => {
        expect(sse.connections).toHaveLength(2)
      })
      change(3)
      await vi.waitFor(() => {
        expect(meCalls).toBe(4)
      })
      change(4)
      await vi.waitFor(() => {
        expect(received).toEqual([2, 3, 4])
      })
      const stale = jsonResponse(makeTenantSession(first, 'alpha', 2, true))
      resolveOld(stale)
      await vi.waitFor(() => {
        expect(stale.bodyUsed).toBe(true)
      })
      await new Promise<void>((resolve) => setTimeout(resolve, 0))
      if (extraChange) {
        change(5)
        await vi.waitFor(() => {
          expect(received).toEqual([2, 3, 4, 5])
        })
      }
      expect(meCalls).toBe(4)
      expect(seen).toEqual(['alpha/false', 'beta/false'])
      expect(manager.store.getState().session?.tenant?.tenant_id).toBe(second)
      expect(manager.store.getState().session?.display?.watermark.enabled).toBe(false)
      resolveNew(jsonResponse(makeTenantSession(second, 'beta', 3)))
      await vi.waitFor(() => {
        expect(manager.store.getState().session?.display?.watermark.enabled).toBe(true)
      })
      expect(meCalls).toBe(5)
      expect(seen).toEqual(['alpha/false', 'beta/false', 'beta/false', 'beta/true'])
      expect(manager.store.getState().session?.tenant?.tenant_id).toBe(second)
      expect(onSyncError).not.toHaveBeenCalled()
    } finally {
      resolveOld(jsonResponse(makeTenantSession(first, 'alpha', 2)))
      resolveNew(jsonResponse(makeTenantSession(second, 'beta', 3)))
      unsubscribe()
      manager.dispose()
    }
  })

  test('F3（水印/会话轮询删除）：假定时器推进 5 分钟零周期请求，仅在 config.changed / permissions.changed 或窗口聚焦时重取', async () => {
    vi.useFakeTimers()
    const bus = new InMemoryBroadcastBus()
    const tenantId = '00000000-0000-4000-8000-000000000010'
    let meCalls = 0
    let watermarkEnabled = false

    const sse = createControlledSseFetch()
    const manager = createSessionManager({
      store: createSessionStore(),
      queryClient: createAppQueryClient(),
      lockProvider: createInMemoryLockProvider(),
      broadcastChannel: bus.createChannel(),
      allowedOrigin: 'http://localhost',
      sseFetchImpl: sse.fetchImpl,
      fetchImpl: (input) => {
        const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
        if (url.pathname === '/api/v1/session/me') {
          meCalls += 1
          return Promise.resolve(jsonResponse(makeTenantSession(tenantId, 'alpha', 2, watermarkEnabled), 200))
        }
        throw new Error(`Unexpected path: ${url.pathname}`)
      },
    })

    function WatermarkHookHarness({ client }: { client: SseClient }) {
      useSessionAutoRefresh(manager)
      const [resyncCount, setResyncCount] = useState(0)
      const [configCount, setConfigCount] = useState(0)
      useSseEvent(
        'config.changed',
        () => {
          setConfigCount((prev) => prev + 1)
        },
        { client },
      )
      useSseResync(
        () => {
          setResyncCount((prev) => prev + 1)
        },
        { client },
      )
      return (
        <div>
          <span data-testid="resync-count">{resyncCount}</span>
          <span data-testid="config-count">{configCount}</span>
        </div>
      )
    }

    try {
      await manager.switchSession({
        accessToken: 'tok-wm',
        expiresIn: 900,
        broadcast: false,
        tokenMeta: { sessionType: SessionType.tenant, sessionVersion: 2, tenantId },
      })
      await flushMicrotasks()
      expect(meCalls).toBe(1)

      render(<WatermarkHookHarness client={manager.sseClient} />)

      // 假定时器推进 5 分钟 → 不再存在 60 秒轮询，/session/me 调用次数保持为 1
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300_000)
      })
      expect(meCalls).toBe(1)

      // 服务端修改水印并经 SSE 推送 config.changed → 立即重取 /session/me 并开启水印
      watermarkEnabled = true
      await act(async () => {
        sse.connections[0]?.pushEvent({
          type: 'config.changed',
          tenant_id: tenantId,
          session_version: 2,
          emitted_at: '2026-12-05T08:05:00Z',
          data: { scope: 'tenant', version: 2 },
        })
        await flushMicrotasks()
      })
      expect(meCalls).toBe(2)
      expect(manager.store.getState().session?.display?.watermark.enabled).toBe(true)
      expect(screen.getByTestId('config-count')).toHaveTextContent('1')

      // 推送 permissions.changed → 立即重取 /session/me
      await act(async () => {
        sse.connections[0]?.pushEvent({
          type: 'permissions.changed',
          tenant_id: tenantId,
          session_version: 2,
          emitted_at: '2026-12-05T08:05:10Z',
          data: { policy_version: 3 },
        })
        await flushMicrotasks()
      })
      expect(meCalls).toBe(3)

      // 窗口重新聚焦仍触发刷新
      await act(async () => {
        window.dispatchEvent(new Event('focus'))
        await flushMicrotasks()
      })
      expect(meCalls).toBe(4)
    } finally {
      manager.dispose()
    }
  })
})
