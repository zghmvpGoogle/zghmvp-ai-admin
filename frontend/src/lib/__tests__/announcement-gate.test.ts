import { afterEach, describe, expect, it, vi } from 'vitest'

import { ErrorCode } from '@/api/generated/model'
import {
  createAnnouncementGate,
  isAnnouncementGateAllowedRequest,
  type AnnouncementGateCheckResult,
} from '@/lib/announcement-gate'
import { AnnouncementGateUnavailableError, ApiError } from '@/lib/api-client'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function createHarness(options?: { checkTimeoutMs?: number }) {
  const state = { gated: true, blocked: false, sessionVersion: 1 }
  const sessionListeners = new Set<() => void>()
  const checks: Array<Deferred<AnnouncementGateCheckResult>> = []
  const committed: boolean[] = []
  const gate = createAnnouncementGate({
    isGatedSession: () => state.gated,
    isBlocked: () => state.blocked,
    setBlocked: () => {
      state.blocked = true
      for (const listener of sessionListeners) listener()
    },
    getSessionVersion: () => state.sessionVersion,
    checkPending: () => {
      const check = deferred<AnnouncementGateCheckResult>()
      checks.push(check)
      return check.promise
    },
    subscribeSession: (listener) => {
      sessionListeners.add(listener)
      return () => sessionListeners.delete(listener)
    },
    checkTimeoutMs: options?.checkTimeoutMs,
  })
  const result = (hasEnforcedUrgent: boolean): AnnouncementGateCheckResult => ({
    hasEnforcedUrgent,
    commit: () => {
      committed.push(hasEnforcedUrgent)
    },
  })
  const setBlockedFromHost = (blocked: boolean) => {
    state.blocked = blocked
    for (const listener of sessionListeners) listener()
  }
  return { state, gate, checks, committed, result, setBlockedFromHost }
}

async function flush() {
  for (let i = 0; i < 5; i += 1) {
    await Promise.resolve()
  }
}

describe('lib/announcement-gate 强制公告门禁闸门', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('白名单与服务端 8 类 9 个 operationId 一致，其他接口均受门禁约束', () => {
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/session/refresh')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/session/me')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/session/logout')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/events/stream')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/me/announcements/pending')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/me/announcements/tenant/v1')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/me/announcements/tenant/v1/assets/f1')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/me/announcements/tenant/v1/view')).toBe(true)
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/me/announcements/tenant/v1/ack')).toBe(true)

    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/me/announcements')).toBe(false)
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/me/announcements/tenant/v1/dismiss')).toBe(false)
    expect(isAnnouncementGateAllowedRequest('GET', '/api/v1/me/tasks')).toBe(false)
    expect(isAnnouncementGateAllowedRequest('POST', '/api/v1/session/me')).toBe(false)
  })

  it('同一轮作废只发起一次核对，多个请求共用其结论', async () => {
    const { gate, checks, result } = createHarness()
    const requests = [
      gate.guardRequest('GET', '/api/v1/me/tasks'),
      gate.guardRequest('GET', '/api/v1/me/notifications/summary'),
      gate.guardRequest('GET', '/api/v1/tenant/users/exports/e1'),
    ]
    expect(checks).toHaveLength(1)
    checks[0]?.resolve(result(false))
    await Promise.all(requests.map((request) => request ?? Promise.resolve()))
    expect(gate.getStatus()).toBe('open')
    // 放行后未作废前不再核对，同步放行
    expect(gate.guardRequest('GET', '/api/v1/me/tasks')).toBeUndefined()
    expect(checks).toHaveLength(1)
  })

  it('作废晚于在途核对发出时不复用该核对，而是再发一次', async () => {
    const { gate, checks, result } = createHarness()
    const first = gate.guardRequest('GET', '/api/v1/me/tasks')
    expect(checks).toHaveLength(1)
    gate.invalidate()
    const second = gate.guardRequest('GET', '/api/v1/me/tasks')
    // 同一时间只有一次核对在途：第一次结束后才发第二次
    expect(checks).toHaveLength(1)
    checks[0]?.resolve(result(false))
    await new Promise((resolve) => {
      setTimeout(resolve, 0)
    })
    expect(checks).toHaveLength(2)
    expect(gate.getStatus()).toBe('checking')
    checks[1]?.resolve(result(false))
    await Promise.all([first ?? Promise.resolve(), second ?? Promise.resolve()])
    expect(gate.getStatus()).toBe('open')
  })

  it('门禁解除后迟到的旧核对结果被丢弃，不写回缓存、不重新拦截', async () => {
    const { state, gate, checks, committed, result, setBlockedFromHost } = createHarness()
    void gate.ensureChecked()
    expect(checks).toHaveLength(1)
    setBlockedFromHost(true)
    setBlockedFromHost(false)
    checks[0]?.resolve(result(true))
    await flush()
    expect(state.blocked).toBe(false)
    expect(committed).toEqual([])
  })

  it('本页尚未进入门禁态时公告已确认：迟到的旧“有强制公告”结果被丢弃，重新核对后放行', async () => {
    const { state, gate, checks, committed, result } = createHarness()
    const request = gate.guardRequest('GET', '/api/v1/me/tasks')
    expect(checks).toHaveLength(1)
    // 第一次核对已读到强制公告但响应挂起；其间公告被确认，SSE 事件作废放行结论（本页从未进入门禁态）
    gate.invalidate()
    checks[0]?.resolve(result(true))
    await new Promise((resolve) => {
      setTimeout(resolve, 0)
    })
    expect(state.blocked).toBe(false)
    expect(committed).toEqual([])
    // 等待方重新核对，确认后的待处理列表为空即放行
    expect(checks).toHaveLength(2)
    checks[1]?.resolve(result(false))
    await request
    expect(state.blocked).toBe(false)
    expect(committed).toEqual([false])
    expect(gate.getStatus()).toBe('open')
  })

  it('整体截止已判失败并中止核对后，晚于截止、早于单次计时返回的结果不再写回或放行', async () => {
    vi.useFakeTimers()
    const { gate, checks, committed, result } = createHarness({ checkTimeoutMs: 100 })
    const request = gate.guardRequest('GET', '/api/v1/me/tasks')
    expect(checks).toHaveLength(1)
    // 第一次核对在 60ms 时返回，但期间被作废：第二次核对 60ms 才发出，单次计时到 160ms，整体截止在 100ms
    await vi.advanceTimersByTimeAsync(50)
    gate.invalidate()
    await vi.advanceTimersByTimeAsync(10)
    checks[0]?.resolve(result(false))
    await vi.advanceTimersByTimeAsync(0)
    expect(checks).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(40)
    await request
    expect(gate.getStatus()).toBe('failed')
    // 120ms 时第二次核对（忽略中止信号）才返回
    await vi.advanceTimersByTimeAsync(20)
    checks[1]?.resolve(result(false))
    await vi.advanceTimersByTimeAsync(0)
    expect(committed).toEqual([])
    expect(gate.getStatus()).toBe('failed')
    expect(() => gate.guardRequest('GET', '/api/v1/me/tasks')).toThrow(AnnouncementGateUnavailableError)
  })

  it('销毁后在途核对的结果不再写回，已有的等待结束且不再发起核对', async () => {
    const { state, gate, checks, committed, result } = createHarness()
    let waitSettled = false
    void gate.ensureChecked().then(() => {
      waitSettled = true
    })
    gate.dispose()
    checks[0]?.resolve(result(true))
    await new Promise((resolve) => {
      setTimeout(resolve, 0)
    })
    expect(committed).toEqual([])
    expect(state.blocked).toBe(false)
    expect(waitSettled).toBe(true)
    expect(checks).toHaveLength(1)
    expect(() => gate.guardRequest('GET', '/api/v1/me/tasks')).toThrow(AnnouncementGateUnavailableError)
    expect(checks).toHaveLength(1)
  })

  it('核对发现强制公告即转入门禁态，之后的请求在本地拒绝', async () => {
    const { state, gate, checks, committed, result } = createHarness()
    const request = gate.guardRequest('GET', '/api/v1/me/tasks')
    checks[0]?.resolve(result(true))
    // 等待从不拒绝：调用方等待后重新判定，由同步判定抛出本地错误
    await request
    expect(state.blocked).toBe(true)
    expect(committed).toEqual([true])
    let error: unknown = null
    try {
      void gate.guardRequest('GET', '/api/v1/me/tasks')
    } catch (reason) {
      error = reason
    }
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe(ErrorCode.ANNOUNCEMENT_ACK_REQUIRED)
    expect(checks).toHaveLength(1)
  })

  it('核对失败时请求在本地拒绝并保持关闭，重新作废后再核对放行', async () => {
    const { gate, checks, result } = createHarness()
    const request = gate.guardRequest('GET', '/api/v1/me/tasks')
    checks[0]?.reject(new TypeError('Failed to fetch'))
    await request
    expect(gate.getStatus()).toBe('failed')
    expect(() => gate.guardRequest('GET', '/api/v1/me/tasks')).toThrow(AnnouncementGateUnavailableError)

    gate.invalidate()
    const retry = gate.ensureChecked()
    checks[1]?.resolve(result(false))
    await retry
    expect(gate.getStatus()).toBe('open')
  })

  it('不受门禁约束的会话与白名单接口直接放行，不发起核对', () => {
    const { state, gate, checks } = createHarness()
    expect(gate.guardRequest('GET', '/api/v1/me/announcements/pending')).toBeUndefined()
    state.gated = false
    expect(gate.getStatus()).toBe('exempt')
    expect(gate.guardRequest('GET', '/api/v1/me/tasks')).toBeUndefined()
    expect(checks).toHaveLength(0)
  })
})
