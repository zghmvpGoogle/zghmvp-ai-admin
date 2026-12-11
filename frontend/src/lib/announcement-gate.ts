import { ErrorCode } from '@/api/generated/model'
import { AnnouncementGateUnavailableError, ApiError } from '@/lib/api-client'

/**
 * 强制公告门禁的客户端闸门（ADR 0009、#237）。
 *
 * 服务端在强制公告收件记录提交后即对非白名单接口返回 403 `ANNOUNCEMENT_ACK_REQUIRED`，而 `announcement.changed`
 * 与其他 SSE 事件各自投递、顺序不定，联网恢复与轮询也不经过任何事件。为使任何请求来源都无法绕过，闸门挂在请求客户端上：
 * 门禁约束的会话里，非白名单请求在发出前的同一同步步骤内确认门禁已放行；收到任何 SSE 事件、断网、门禁解除或会话
 * 切换后，放行结论作废，请求先等待经白名单接口重新取得待处理公告，再在发出前重新判定（期间又作废则继续等待）。
 * - 同一时间只有一次核对在途；核对结果只有在其开始后未再作废、未被中止（截止、门禁解除、会话切换、销毁）时
 *   才生效（写回缓存、转入门禁态或放行），否则整体丢弃、由等待方重新核对：确认公告的 SSE 事件早于本页进入门禁态
 *   抵达时，迟到的旧“有强制公告”响应也不会重新拦截；
 * - 核对发现强制公告即转入门禁态；
 * - 单次核对与每次等待放行都有截止时间（不依赖中止信号，令牌刷新挂起也会超时），持续作废也不会无限等待：
 *   截止时仍未放行即转入可重试的失败态；主线程繁忙时已到期的计时回调可能晚于核对结果执行，所以采用结果与
 *   重新放行前都按时钟比对实际截止时间（单次截止与在等各方的整体截止），不只依赖计时回调；
 * - 门禁态与失败态下请求在本地拒绝、不发出网络请求。
 *
 * 已放行后、下一次作废前，门禁在服务端提交而客户端尚未收到任何事件时，此期间发出的请求仍可能收到服务端 403；
 * 请求客户端统一转入遮罩（见前端方案第 06 章）。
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
  /**
   * 等待门禁核对出结论（加入或发起核对），从不抛错；截止时仍未放行则转入 `failed`。
   * `waitStartedAt` 为调用方开始等待的时刻（默认现在），截止时间从这一刻起算。
   */
  ensureChecked: (waitStartedAt?: number) => Promise<void>
  /**
   * 非白名单请求发出前的放行判定，须在发出请求的同一同步步骤内调用：放行返回 `undefined`，门禁态或失败态同步抛出
   * 本地错误；尚需核对时返回等待核对的 Promise（从不拒绝），调用方等待后必须再次调用本函数判定，直到返回 `undefined`。
   * 同一请求的多次调用传入首次开始等待的时刻，使整个等待过程共用一个截止时间。
   */
  guardRequest: (method: string, pathname: string, waitStartedAt?: number) => Promise<void> | undefined
  dispose: () => void
}

function createLocalAckRequiredError(): ApiError {
  return new ApiError(403, {
    code: ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
    message: '您有必须阅读并确认的紧急公告，请确认后再继续操作',
    detail: null,
  })
}

interface InFlightCheck {
  promise: Promise<void>
  abort: () => void
  /** 把采用结果的截止时间收紧到等待方的整体截止时间。 */
  limitTo: (deadlineAt: number) => void
}

export function createAnnouncementGate(deps: AnnouncementGateDeps): AnnouncementGate {
  const timeoutMs = deps.checkTimeoutMs ?? DEFAULT_ANNOUNCEMENT_GATE_CHECK_TIMEOUT_MS
  const listeners = new Set<() => void>()
  // 任何作废推进 epoch；门禁解除与会话切换另推进 resetEpoch，使此前发出的核对结果整体作废
  let epoch = 0
  let resetEpoch = 0
  let openEpoch = -1
  let failedEpoch = -1
  let disposed = false
  let inFlight: InFlightCheck | null = null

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
    if (unblocked || sessionChanged) {
      resetEpoch += 1
      // 在途核对属于旧门禁态或旧会话，直接中止
      inFlight?.abort()
      invalidate()
      return
    }
    notify()
  })

  /** 在截止时间前等待 promise；超时返回 false。 */
  const waitUntil = async (promise: Promise<unknown>, deadlineAt: number): Promise<boolean> => {
    const remaining = deadlineAt - Date.now()
    if (remaining <= 0) {
      return false
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    const timedOut = new Promise<false>((resolve) => {
      timer = setTimeout(() => {
        resolve(false)
      }, remaining)
    })
    try {
      return await Promise.race([promise.then(() => true as const), timedOut])
    } finally {
      clearTimeout(timer)
    }
  }

  const startCheck = (): InFlightCheck => {
    const checkEpoch = epoch
    const checkResetEpoch = resetEpoch
    const sessionVersion = deps.getSessionVersion()
    const controller = new AbortController()
    const isReset = () => resetEpoch !== checkResetEpoch || deps.getSessionVersion() !== sessionVersion
    const markFailed = () => {
      // 只有核对开始后未再作废时，失败才代表当前门禁态未知
      if (!isReset() && epoch === checkEpoch) {
        failedEpoch = checkEpoch
        notify()
      }
    }
    // 结果只属于发起时的代次：中止（含整体截止、销毁）、门禁解除、会话切换或其后的任何作废都使其永久失效
    const isStale = () => controller.signal.aborted || isReset() || epoch !== checkEpoch
    // 单次截止；等待方加入时收紧到其整体截止，任一截止过后都不再采用结果
    let deadlineAt = Date.now() + timeoutMs
    const promise = (async () => {
      const pending = deps.checkPending(controller.signal)
      // 结果在截止后才返回时直接丢弃，不留未处理的拒绝
      pending.catch(() => undefined)
      const outcome: { result: AnnouncementGateCheckResult | null } = { result: null }
      const settledInTime = await waitUntil(
        pending.then(
          (value) => {
            outcome.result = value
          },
          () => undefined,
        ),
        deadlineAt,
      )
      // 截止计时回调可能晚于已在截止后返回的结果执行：按时钟判定是否超时
      if (!settledInTime || Date.now() >= deadlineAt) {
        if (!controller.signal.aborted) {
          controller.abort()
          markFailed()
        }
        return
      }
      const checked = outcome.result
      if (checked === null) {
        if (!controller.signal.aborted) {
          markFailed()
        }
        return
      }
      if (isStale()) {
        // 核对期间公告可能已被确认或撤回：旧结论既不写回缓存、不拦截也不放行，等待方会再发一次核对
        notify()
        return
      }
      checked.commit()
      if (checked.hasEnforcedUrgent) {
        deps.setBlocked()
      } else {
        openEpoch = checkEpoch
      }
      notify()
    })()
    const entry: InFlightCheck = {
      promise,
      abort: () => {
        controller.abort()
      },
      limitTo: (waiterDeadlineAt) => {
        deadlineAt = Math.min(deadlineAt, waiterDeadlineAt)
      },
    }
    void promise.finally(() => {
      if (inFlight === entry) {
        inFlight = null
      }
    })
    return entry
  }

  const ensureChecked = async (waitStartedAt: number = Date.now()): Promise<void> => {
    const deadlineAt = waitStartedAt + timeoutMs
    while (!disposed && getStatus() === 'checking') {
      // 同一时间只保留一次在途核对；它若早于最近一次作废发出，结束后再发下一次
      inFlight ??= startCheck()
      const current = inFlight
      current.limitTo(deadlineAt)
      const settledInTime = await waitUntil(current.promise, deadlineAt)
      // 截止计时回调可能晚于核对结束执行：按时钟判定，截止后不再发起下一次核对
      if ((!settledInTime || Date.now() >= deadlineAt) && getStatus() === 'checking') {
        // 持续作废或核对挂起：截止后转入可重试的失败态，并中止在途核对
        current.abort()
        failedEpoch = epoch
        notify()
        return
      }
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
    guardRequest(method, pathname, waitStartedAt) {
      if (isAnnouncementGateAllowedRequest(method, pathname)) {
        return undefined
      }
      const status = getStatus()
      if (status === 'checking') {
        if (disposed) {
          throw new AnnouncementGateUnavailableError()
        }
        return ensureChecked(waitStartedAt)
      }
      if (status === 'blocked') {
        throw createLocalAckRequiredError()
      }
      if (status === 'failed') {
        throw new AnnouncementGateUnavailableError()
      }
      return undefined
    },
    dispose() {
      // 结束已有的等待循环，不再发起核对
      disposed = true
      inFlight?.abort()
      unsubscribeSession()
      listeners.clear()
    },
  }
}
