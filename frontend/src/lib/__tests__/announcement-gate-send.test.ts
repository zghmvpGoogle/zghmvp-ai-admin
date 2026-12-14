import { createServer } from 'node:http'

import { describe, expect, it, onTestFinished, vi } from 'vitest'

import { operationContracts } from '@/api/generated/response-schemas'
import {
  createAnnouncementGate,
  type AnnouncementGate,
  type AnnouncementGateCheckResult,
  type AnnouncementGateStatus,
} from '@/lib/announcement-gate'
import {
  AnnouncementGateUnavailableError,
  createApiFetch,
  createApiStreamFetch,
  StaleSessionResponseError,
  type ApiClientRuntime,
} from '@/lib/api-client'

/**
 * #238 终审第 2 轮：门禁闸门与请求客户端的发送时序。
 * - 判定放行与真正发出请求之间不得有异步间隔，期间收到的 SSE 事件必须使请求重新等待核对；
 * - 等待门禁期间会话切换或调用方中止，请求必须拒绝，不得改用新会话令牌发出；
 * - 持续作废或核对挂起都不能让等待越过截止时间。
 * 第 4 轮：主线程繁忙时，已在截止后返回的核对结果可能先于到期的计时回调执行，不得因此写回缓存或放行请求。
 */

const OPEN_RESULT: AnnouncementGateCheckResult = { hasEnforcedUrgent: false, commit: () => undefined }

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms)
  })
}

/** 同步占用主线程，模拟大响应的校验。 */
function blockMainThread(ms: number): void {
  const until = Date.now() + ms
  while (Date.now() < until) {
    // 忙等
  }
}

interface FakeSession {
  version: number
  token: string
  controller: AbortController
}

function createRuntime(session: FakeSession, guard: ApiClientRuntime['guardAnnouncementGate']): ApiClientRuntime {
  return {
    getAccessToken: () => session.token,
    getSessionVersion: () => session.version,
    getSessionAbortSignal: () => session.controller.signal,
    guardAnnouncementGate: guard,
    refreshAccessToken: () => Promise.reject(new Error('本用例不刷新令牌')),
    onSessionRevoked: () => undefined,
    onAuthRequired: () => undefined,
    onSessionStale: () => undefined,
    onPasswordChangeRequired: () => undefined,
    onTenantSelectionRequired: () => undefined,
    onPermissionDenied: () => undefined,
  }
}

function createGate(options: {
  checkPending: (signal: AbortSignal) => Promise<AnnouncementGateCheckResult>
  checkTimeoutMs?: number
}): AnnouncementGate {
  return createAnnouncementGate({
    isGatedSession: () => true,
    isBlocked: () => false,
    setBlocked: () => undefined,
    getSessionVersion: () => 1,
    checkPending: options.checkPending,
    subscribeSession: () => () => undefined,
    checkTimeoutMs: options.checkTimeoutMs,
  })
}

describe('门禁判定与发出请求之间无异步间隔（#238 终审第 2 轮阻塞 1）', () => {
  it.each(Array.from({ length: 13 }, (_, depth) => ({ depth })))(
    '核对放行后第 $depth 个微任务收到 SSE 事件：请求只在门禁放行时发出',
    async ({ depth }) => {
      const gate = createGate({
        checkPending: () =>
          new Promise((resolve) => {
            setTimeout(() => {
              resolve(OPEN_RESULT)
            }, 0)
          }),
      })
      let injected = false
      gate.subscribe(() => {
        if (injected || gate.getStatus() !== 'open') {
          return
        }
        injected = true
        // 模拟 SSE 事件恰在核对放行之后、请求发出之前的某个微任务到达
        let remaining = depth
        const hop = () => {
          if (remaining > 0) {
            remaining -= 1
            queueMicrotask(hop)
            return
          }
          gate.invalidate()
        }
        hop()
      })

      const statusAtSend: AnnouncementGateStatus[] = []
      const session: FakeSession = { version: 1, token: 'token-a', controller: new AbortController() }
      const apiFetch = createApiFetch(operationContracts, {
        getRuntime: () =>
          createRuntime(session, (method, pathname, waitStartedAt) =>
            gate.guardRequest(method, pathname, waitStartedAt),
          ),
        fetchImpl: () => {
          statusAtSend.push(gate.getStatus())
          return Promise.reject(new TypeError('本用例只观察发出时刻'))
        },
      })

      await apiFetch('/api/v1/me/tasks').catch(() => undefined)

      expect(injected).toBe(true)
      expect(statusAtSend).toEqual(['open'])
    },
  )
})

describe('等待门禁期间会话切换或中止（#238 终审第 2 轮阻塞 2）', () => {
  it('AI 流式请求等待门禁时切换会话：以旧会话拒绝，不用新会话令牌发出', async () => {
    const session: FakeSession = { version: 1, token: 'token-old-session', controller: new AbortController() }
    const gateWait = deferred<undefined>()
    let guardCalls = 0
    const fetchImpl = vi.fn<typeof fetch>(() => Promise.resolve(new Response('data: {}\n\n', { status: 200 })))
    const streamFetch = createApiStreamFetch({
      getRuntime: () =>
        createRuntime(session, () => {
          guardCalls += 1
          return guardCalls === 1 ? gateWait.promise : undefined
        }),
      fetchImpl,
    })

    const pending = streamFetch('/api/v1/tenant/ai/conversations/c1/messages', {
      method: 'POST',
      body: JSON.stringify({ text: '旧会话里的问题' }),
    }).catch((error: unknown) => error)
    await sleep(0)

    // 切换工作区：旧会话信号中止，令牌与代次换成新会话
    session.controller.abort()
    session.version = 2
    session.token = 'token-new-session'
    session.controller = new AbortController()
    gateWait.resolve(undefined)

    expect(await pending).toBeInstanceOf(StaleSessionResponseError)
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('普通请求等待门禁时会话切换：立即以旧会话拒绝，不发出', async () => {
    const session: FakeSession = { version: 1, token: 'token-old-session', controller: new AbortController() }
    const fetchImpl = vi.fn<typeof fetch>(() => Promise.reject(new TypeError('不应发出')))
    const apiFetch = createApiFetch(operationContracts, {
      getRuntime: () => createRuntime(session, () => new Promise<void>(() => undefined)),
      fetchImpl,
    })

    const pending = apiFetch('/api/v1/me/tasks').catch((error: unknown) => error)
    await sleep(0)
    session.controller.abort()
    session.version = 2
    session.token = 'token-new-session'
    session.controller = new AbortController()

    const outcome = await Promise.race([pending, sleep(500).then(() => 'still-waiting')])
    expect(outcome).toBeInstanceOf(StaleSessionResponseError)
    expect(fetchImpl).not.toHaveBeenCalled()
  })

  it('调用方中止等待中的请求：立即以中止原因拒绝，不发出', async () => {
    const session: FakeSession = { version: 1, token: 'token-a', controller: new AbortController() }
    const fetchImpl = vi.fn<typeof fetch>(() => Promise.reject(new TypeError('不应发出')))
    const apiFetch = createApiFetch(operationContracts, {
      getRuntime: () => createRuntime(session, () => new Promise<void>(() => undefined)),
      fetchImpl,
    })
    const caller = new AbortController()

    const pending = apiFetch('/api/v1/me/tasks', { signal: caller.signal }).catch((error: unknown) => error)
    await sleep(0)
    caller.abort()

    const outcome = await Promise.race([pending, sleep(500).then(() => 'still-waiting')])
    expect(outcome).toBeInstanceOf(Error)
    expect((outcome as Error).name).toBe('AbortError')
    expect(fetchImpl).not.toHaveBeenCalled()
  })
})

describe('门禁等待有覆盖整个过程的截止时间（#238 终审第 2 轮阻塞 3）', () => {
  it('持续作废时等待在截止时间内结束并转入失败态，同一时间只有一次核对在途', async () => {
    let active = 0
    let maxActive = 0
    const gate = createGate({
      checkTimeoutMs: 150,
      checkPending: () => {
        active += 1
        maxActive = Math.max(maxActive, active)
        return new Promise((resolve) => {
          setTimeout(() => {
            active -= 1
            resolve(OPEN_RESULT)
          }, 60)
        })
      },
    })
    const storm = setInterval(() => {
      gate.invalidate()
    }, 20)
    const stopStorm = setTimeout(() => {
      clearInterval(storm)
    }, 1_500)
    try {
      const startedAt = Date.now()
      await gate.ensureChecked()
      const elapsed = Date.now() - startedAt
      expect(elapsed).toBeLessThan(500)
      expect(gate.getStatus()).toBe('failed')
      expect(maxActive).toBe(1)
    } finally {
      clearInterval(storm)
      clearTimeout(stopStorm)
    }
  })

  it('核对挂起且不响应中止（如令牌刷新挂起）：等待在截止时间内结束并转入失败态', async () => {
    const gate = createGate({
      checkTimeoutMs: 150,
      checkPending: () => new Promise<AnnouncementGateCheckResult>(() => undefined),
    })
    const outcome = await Promise.race([
      gate.ensureChecked().then(() => 'settled'),
      sleep(1_000).then(() => 'still-waiting'),
    ])
    expect(outcome).toBe('settled')
    expect(gate.getStatus()).toBe('failed')
  })
})

describe('截止后返回的核对结果先于到期计时回调执行（#238 终审第 4 轮）', () => {
  function createProbe(gate: AnnouncementGate) {
    const session: FakeSession = { version: 1, token: 'token-a', controller: new AbortController() }
    const fetchImpl = vi.fn<typeof fetch>(() => Promise.reject(new TypeError('截止后不应发出')))
    const apiFetch = createApiFetch(operationContracts, {
      getRuntime: () =>
        createRuntime(session, (method, pathname, waitStartedAt) => gate.guardRequest(method, pathname, waitStartedAt)),
      fetchImpl,
    })
    return { apiFetch, fetchImpl }
  }

  it('整体截止已过、单次截止未到：不写回缓存，请求以门禁不可用拒绝且不发出', async () => {
    let commits = 0
    const openResult: AnnouncementGateCheckResult = {
      hasEnforcedUrgent: false,
      commit: () => {
        commits += 1
      },
    }
    let calls = 0
    const gate = createGate({
      checkTimeoutMs: 300,
      checkPending: () => {
        calls += 1
        if (calls === 1) {
          // 第一次核对 150ms 返回，其间 100ms 时被作废
          return new Promise((resolve) => {
            setTimeout(() => {
              resolve(openResult)
            }, 150)
          })
        }
        // 第二次核对的响应校验同步占用 200ms：结果晚于整体截止（300ms）、早于本次单次截止（约 450ms）
        return new Promise((resolve) => {
          setTimeout(() => {
            blockMainThread(200)
            resolve(openResult)
          }, 0)
        })
      },
    })
    const invalidateTimer = setTimeout(() => {
      gate.invalidate()
    }, 100)
    const { apiFetch, fetchImpl } = createProbe(gate)
    try {
      const outcome = await apiFetch('/api/v1/me/tasks').catch((error: unknown) => error)
      expect(calls).toBe(2)
      expect(outcome).toBeInstanceOf(AnnouncementGateUnavailableError)
      expect(fetchImpl).not.toHaveBeenCalled()
      expect(commits).toBe(0)
      expect(gate.getStatus()).toBe('failed')
    } finally {
      clearTimeout(invalidateTimer)
    }
  })

  it('单次截止已过：不写回缓存，请求以门禁不可用拒绝且不发出', async () => {
    let commits = 0
    const gate = createGate({
      checkTimeoutMs: 100,
      checkPending: () =>
        new Promise((resolve) => {
          setTimeout(() => {
            // 响应校验同步占用 145ms，越过 100ms 的单次截止
            blockMainThread(145)
            resolve({
              hasEnforcedUrgent: false,
              commit: () => {
                commits += 1
              },
            })
          }, 0)
        }),
    })
    const { apiFetch, fetchImpl } = createProbe(gate)
    const outcome = await apiFetch('/api/v1/me/tasks').catch((error: unknown) => error)
    expect(outcome).toBeInstanceOf(AnnouncementGateUnavailableError)
    expect(fetchImpl).not.toHaveBeenCalled()
    expect(commits).toBe(0)
    expect(gate.getStatus()).toBe('failed')
  })
})

it('流读完不在会话信号上遗留手工监听，读取时仍能由会话中止', async () => {
  const session: FakeSession = { version: 1, token: 'test', controller: new AbortController() }
  const added = vi.spyOn(session.controller.signal, 'addEventListener')
  const removed = vi.spyOn(session.controller.signal, 'removeEventListener')
  const fetchImpl = vi.fn<typeof fetch>(() => Promise.resolve(new Response('ok')))
  const send = createApiStreamFetch({ getRuntime: () => createRuntime(session, undefined), fetchImpl })
  const request = () => send('/api/v1/tenant/ai/conversations/c1/messages', { signal: new AbortController().signal })
  for (let i = 0; i < 3; i++) expect(await (await request()).text()).toBe('ok')
  expect(added.mock.calls.length).toBe(removed.mock.calls.length)
  await request()
  const signal = fetchImpl.mock.lastCall?.[1]?.signal
  expect(signal?.aborted).toBe(false)
  session.controller.abort('会话切换')
  expect(signal?.aborted).toBe(true)
  expect(signal?.reason).toBe('会话切换')
})

it.each(['会话切换', '调用方取消'])('收到流式响应头和第一段正文后，%s 会终止挂起的读取', async (source) => {
  const disconnected = deferred<undefined>()
  const server = createServer((_req, res) => {
    res.on('close', () => {
      disconnected.resolve(undefined)
    })
    res.writeHead(200, { 'Content-Type': 'text/event-stream' })
    res.write('data: first\n\n')
  })
  // 即使断连事件一直未到导致用例超时，测试运行器也会回收监听器和挂起连接。
  onTestFinished(async () => {
    await new Promise<void>((resolve) => {
      server.close(() => {
        resolve()
      })
      server.closeAllConnections()
    })
  })
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('缺少临时 HTTP 端口')
  const session: FakeSession = { version: 1, token: 'test', controller: new AbortController() }
  const caller = new AbortController()
  const origin = `http://127.0.0.1:${String(address.port)}`
  const send = createApiStreamFetch({ getRuntime: () => createRuntime(session, undefined), allowedOrigin: origin })
  const response = await send('/api/v1/tenant/ai/conversations/c1/messages', { signal: caller.signal })
  const reader = response.body?.getReader()
  if (!reader) throw new Error('响应正文缺失')
  try {
    expect(new TextDecoder().decode((await reader.read()).value)).toBe('data: first\n\n')
    const pending = reader.read()
    const [trigger, other] = source === '会话切换' ? [session.controller, caller] : [caller, session.controller]
    trigger.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    expect(other.signal.aborted).toBe(false)
    await disconnected.promise
  } finally {
    reader.releaseLock()
  }
})
