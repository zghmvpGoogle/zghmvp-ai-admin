import { ErrorCode } from '@/api/generated/model'
import { AnnouncementGateUnavailableError, ApiError } from '@/lib/api-client'

/**
 * 强制公告门禁的客户端闸门（ADR 0009、#237）。
 *
 * 服务端在强制公告收件记录提交后即对非白名单接口返回 403 `ANNOUNCEMENT_ACK_REQUIRED`，而 `announcement.changed`
 * 与其他 SSE 事件各自投递、顺序不定，联网恢复与轮询也不经过任何事件。为使任何请求来源都无法绕过，闸门挂在请求客户端上：
 * 门禁约束的会话里，非白名单请求先确认门禁已放行；收到任何 SSE 事件、断网或门禁解除后，放行结论作废，下一次
 * 非白名单请求先经白名单接口重新取得待处理公告（同一轮作废只合并为一次核对，且核对请求晚于作废发出）。
 * 存在强制公告则转入门禁态，门禁态与核对失败时请求在本地拒绝、不发出网络请求；核对期间作废过的结果一律丢弃，
 * 迟到的旧响应不会在确认后重新拦截。
 */

/** 强制公告生效期间服务端放行的 8 类 9 个 operationId（与 `app/auth/announcement_gate.py` 一致）。 */
const ANNOUNCEMENT_GATE_ALLOWED_REQUESTS: ReadonlyArray<{ method: string; pattern: RegExp }> = [
  { method: 'POST', pattern: /^\/api\/v1\/session\/refresh$/ },
  { method: 'GET', pattern: /^\/api\/v1\/session\/me$/ },
  { method: 'POST', pattern: /^\/api\/v1\/session\/logout$/ },
  { method: 'GET', pattern: /^\/api\/v1\/events\/stream$/ },
  { method: 'GET', pattern: /^\/api\/v1\/me\/announcements\/pending$/ },
  { method: 'GET', pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+$/ },
  { method: 'GET', pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/assets\/[^/]+$/ },
  { method: 'POST', pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/view$/ },
  { method: 'POST', pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/ack$/ },
]

export const DEFAULT_ANNOUNCEMENT_GATE_CHECK_TIMEOUT_MS = 10_000

export function isAnnouncementGateAllowedRequest(method: string, pathname: string): boolean {
  const upperMethod = method.toUpperCase()
  return ANNOUNCEMENT_GATE_ALLOWED_REQUESTS.some(
    (entry) => entry.method === upperMethod && entry.pattern.test(pathname),
  )
}

/**
 * - `exempt`：会话不受门禁约束（未登录、平台、待选租户、排障、需改密）；
 * - `open`：最近一次核对后未再作废，放行；
 * - `blocked`：存在待确认的强制公告；
 * - `checking`：放行结论已作废、尚未核对完成；
 * - `failed`：核对失败或超时，需重试后才放行。
 */
export type AnnouncementGateStatus = 'exempt' | 'open' | 'blocked' | 'checking' | 'failed'

export interface AnnouncementGateCheckResult {
  readonly hasEnforcedUrgent: boolean
  /** 核对仍有效时调用，把待处理公告写回查询缓存供提醒中心展示。 */
  readonly commit: () => void
}

export interface AnnouncementGateDeps {
  /** 当前会话是否受门禁约束。 */
  isGatedSession: () => boolean
  isBlocked: () => boolean
  setBlocked: () => void
  /** 本页会话代次；切换会话后旧核对结果作废。 */
  getSessionVersion: () => number
  /** 经白名单接口取得待处理公告。 */
  checkPending: (signal: AbortSignal) => Promise<AnnouncementGateCheckResult>
  /** 订阅会话与门禁态变化。 */
  subscribeSession: (listener: () => void) => () => void
  checkTimeoutMs?: number
}

export interface AnnouncementGate {
  getStatus: () => AnnouncementGateStatus
  subscribe: (listener: () => void) => () => void
  /** 放行结论作废（收到 SSE 事件、断网、门禁解除、会话切换时调用）。 */
  invalidate: () => void
  /** 确保门禁已核对（加入或发起核对），从不抛错；核对失败时状态为 `failed`。 */
  ensureChecked: () => Promise<void>
  /**
   * 非白名单请求发出前的放行判定：放行则同步返回，门禁态或核对失败则同步抛出本地错误；
   * 仅在需要核对时返回 Promise，核对后再按同样规则放行或拒绝。
   */
  guardRequest: (method: string, pathname: string) => Promise<void> | undefined
  dispose: () => void
}

function createLocalAckRequiredError(): ApiError {
  return new ApiError(403, {
    code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
    message: '您有必须阅读并确认的紧急公告，请确认后再继续操作',
    detail: null,
  })
}

export function createAnnouncementGate(deps: AnnouncementGateDeps): AnnouncementGate {
  const timeoutMs = deps.checkTimeoutMs ?? DEFAULT_ANNOUNCEMENT_GATE_CHECK_TIMEOUT_MS
  const listeners = new Set<() => void>()
  // 每次作废推进代次；只有在同一代次内完成的核对才能放行或转入门禁态
  let epoch = 0
  let openEpoch = -1
  let failedEpoch = -1
  let inFlight: { epoch: number; promise: Promise<void> } | null = null

  const notify = (): void => {
    for (const listener of [...listeners]) {
      listener()
    }
  }

  const getStatus = (): AnnouncementGateStatus => {
    if (!deps.isGatedSession()) {
      return 'exempt'
    }
    if (deps.isBlocked()) {
      return 'blocked'
    }
    if (openEpoch === epoch) {
      return 'open'
    }
    if (failedEpoch === epoch) {
      return 'failed'
    }
    return 'checking'
  }

  const invalidate = (): void => {
    epoch += 1
    notify()
  }

  let lastBlocked = deps.isBlocked()
  let lastSessionVersion = deps.getSessionVersion()
  const unsubscribeSession = deps.subscribeSession(() => {
    const blocked = deps.isBlocked()
    const sessionVersion = deps.getSessionVersion()
    const unblocked = lastBlocked && !blocked
    const sessionChanged = sessionVersion !== lastSessionVersion
    lastBlocked = blocked
    lastSessionVersion = sessionVersion
    // 门禁解除或会话切换都使在途核对作废，迟到的旧结果不得重新拦截
    if (unblocked || sessionChanged) {
      invalidate()
      return
    }
    notify()
  })

  const runCheck = (checkEpoch: number): Promise<void> => {
    const sessionVersion = deps.getSessionVersion()
    const isCurrent = () => epoch === checkEpoch && deps.getSessionVersion() === sessionVersion
    return (async () => {
      let result: AnnouncementGateCheckResult
      try {
        result = await deps.checkPending(AbortSignal.timeout(timeoutMs))
      } catch {
        if (isCurrent()) {
          failedEpoch = checkEpoch
          notify()
        }
        return
      }
      if (!isCurrent()) {
        return
      }
      result.commit()
      if (result.hasEnforcedUrgent) {
        deps.setBlocked()
      } else {
        openEpoch = checkEpoch
      }
      notify()
    })()
  }

  const assertReleased = (): void => {
    const status = getStatus()
    if (status === 'blocked') {
      throw createLocalAckRequiredError()
    }
    if (status === 'failed') {
      throw new AnnouncementGateUnavailableError()
    }
  }

  const ensureChecked = async (): Promise<void> => {
    while (getStatus() === 'checking') {
      if (inFlight === null || inFlight.epoch !== epoch) {
        const checkEpoch = epoch
        const promise = runCheck(checkEpoch).finally(() => {
          if (inFlight?.promise === promise) {
            inFlight = null
          }
        })
        inFlight = { epoch: checkEpoch, promise }
      }
      await inFlight.promise
    }
  }

  return {
    getStatus,
    subscribe(listener) {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    invalidate,
    ensureChecked,
    guardRequest(method, pathname) {
      if (isAnnouncementGateAllowedRequest(method, pathname)) {
        return undefined
      }
      if (getStatus() === 'checking') {
        return ensureChecked().then(() => {
          assertReleased()
        })
      }
      assertReleased()
      return undefined
    },
    dispose() {
      unsubscribeSession()
      listeners.clear()
    },
  }
}
