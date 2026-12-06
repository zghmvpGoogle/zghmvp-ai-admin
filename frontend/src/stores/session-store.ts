import { useStore } from 'zustand'
import { createStore, type StoreApi } from 'zustand/vanilla'

import type { CurrentSessionResponse, ErrorCode, SessionType } from '@/api/generated/model'

export interface TokenSessionMeta {
  sessionType: SessionType
  sessionVersion: number
  tenantId: string | null
}

export interface SessionNotificationInput {
  level: 'error' | 'warning' | 'info'
  code: ErrorCode
  message: string
}

export interface SessionNotificationRecord extends SessionNotificationInput {
  id: number
}

export interface SessionState {
  /** 仅存内存的短期访问令牌，严禁写入 localStorage / sessionStorage */
  accessToken: string | null
  /** 当前访问令牌预计过期时间戳（毫秒） */
  tokenExpiresAt: number | null
  /** 最近一次更新访问令牌的时间戳（毫秒） */
  tokenUpdatedAt: number | null
  /** 当前访问令牌对应的服务端会话类型（由 refresh/me 同步，用于跨请求工作区一致性核对） */
  tokenSessionType: SessionType | null
  /** 当前访问令牌对应的服务端会话版本号 */
  tokenSessionVersion: number | null
  /** 当前访问令牌对应的租户编号（非租户工作会话为 null） */
  tokenTenantId: string | null
  /** 当前已加载的服务端会话信息 */
  session: CurrentSessionResponse | null
  /** 单调递增的逻辑会话代次（Lamport 时钟）：每次切换/登出时递增，用于全链路代次隔离与迟到响应丢弃 */
  sessionVersion: number
  /** 启动期或当前代次会话初始化是否已完成 */
  initialized: boolean
  /** 当前是否正在执行访问令牌刷新 */
  isRefreshing: boolean
  /** 会话被撤销后的中文原因提示，供登录页展示并在消费后清除 */
  revokedReasonMessage: string | null
  /** 工作区不可用或需重选工作区的中文提示，供选择工作区页展示并在消费后清除 */
  workspaceUnavailableMessage: string | null
  /** 最近一次全局会话提示（如 PERMISSION_DENIED），供根布局可见展示 */
  notification: SessionNotificationRecord | null
  /** 最近一次会话同步（如 /session/me 或启动初始化）失败的可观察错误信息 */
  lastSyncError: string | null
  /** 当前租户工作会话是否处于强制紧急公告确认拦截期 */
  announcementAckBlocked: boolean
  /** 每次收到 ANNOUNCEMENT_ACK_REQUIRED 时递增，驱动 ReminderHost 立即拉取待处理公告并弹出紧急遮罩 */
  announcementAckTriggerCount: number
}

export interface BeginSessionTransitionOptions {
  accessToken: string
  expiresInSeconds: number
  nowMs?: number
  targetVersion?: number
  tokenMeta?: TokenSessionMeta
}

export interface ClearSessionOptions {
  revokedReasonMessage?: string | null
  bumpVersion?: boolean
  targetVersion?: number
  initialized?: boolean
}

export interface SessionActions {
  setAccessToken: (accessToken: string, expiresInSeconds: number, nowMs?: number, tokenMeta?: TokenSessionMeta) => void
  setSession: (session: CurrentSessionResponse | null) => void
  bumpSessionVersion: (targetVersion?: number) => number
  beginSessionTransition: (options: BeginSessionTransitionOptions) => number
  clearSession: (options?: ClearSessionOptions) => number
  setInitialized: (initialized: boolean) => void
  setRefreshing: (isRefreshing: boolean) => void
  setRevokedReasonMessage: (message: string | null) => void
  consumeRevokedReasonMessage: () => string | null
  setWorkspaceUnavailableMessage: (message: string | null) => void
  consumeWorkspaceUnavailableMessage: () => string | null
  pushNotification: (notification: SessionNotificationInput) => SessionNotificationRecord
  dismissNotification: (id?: number) => void
  setLastSyncError: (message: string | null) => void
  setAnnouncementAckBlocked: (blocked: boolean) => void
  triggerAnnouncementAckRequired: () => void
  reset: () => void
}

export type SessionStoreState = SessionState & SessionActions
export type SessionStore = StoreApi<SessionStoreState>

const INITIAL_SESSION_STATE: SessionState = {
  accessToken: null,
  tokenExpiresAt: null,
  tokenUpdatedAt: null,
  tokenSessionType: null,
  tokenSessionVersion: null,
  tokenTenantId: null,
  session: null,
  sessionVersion: 0,
  initialized: false,
  isRefreshing: false,
  revokedReasonMessage: null,
  workspaceUnavailableMessage: null,
  notification: null,
  lastSyncError: null,
  announcementAckBlocked: false,
  announcementAckTriggerCount: 0,
}

export function createSessionStore(): SessionStore {
  let nextNotificationId = 1

  return createStore<SessionStoreState>()((set, get) => ({
    ...INITIAL_SESSION_STATE,

    setAccessToken(accessToken, expiresInSeconds, nowMs = Date.now(), tokenMeta) {
      set((state) => ({
        accessToken,
        tokenExpiresAt: nowMs + Math.max(0, expiresInSeconds) * 1000,
        tokenUpdatedAt: nowMs,
        tokenSessionType: tokenMeta ? tokenMeta.sessionType : state.tokenSessionType,
        tokenSessionVersion: tokenMeta ? tokenMeta.sessionVersion : state.tokenSessionVersion,
        tokenTenantId: tokenMeta ? tokenMeta.tenantId : state.tokenTenantId,
      }))
    },

    setSession(session) {
      set((state) => ({
        session,
        tokenSessionType: session ? session.session_type : state.tokenSessionType,
        tokenSessionVersion: session ? session.session_version : state.tokenSessionVersion,
        tokenTenantId: session ? (session.tenant?.tenant_id ?? null) : state.tokenTenantId,
      }))
    },

    bumpSessionVersion(targetVersion) {
      const current = get().sessionVersion
      const nextVersion = targetVersion !== undefined ? Math.max(current + 1, targetVersion) : current + 1
      set({ sessionVersion: nextVersion })
      return nextVersion
    },

    beginSessionTransition({ accessToken, expiresInSeconds, nowMs = Date.now(), targetVersion, tokenMeta }) {
      const current = get().sessionVersion
      const nextVersion = targetVersion !== undefined ? Math.max(current + 1, targetVersion) : current + 1
      set({
        sessionVersion: nextVersion,
        accessToken,
        tokenExpiresAt: nowMs + Math.max(0, expiresInSeconds) * 1000,
        tokenUpdatedAt: nowMs,
        tokenSessionType: tokenMeta ? tokenMeta.sessionType : null,
        tokenSessionVersion: tokenMeta ? tokenMeta.sessionVersion : null,
        tokenTenantId: tokenMeta ? tokenMeta.tenantId : null,
        session: null,
        initialized: false,
        revokedReasonMessage: null,
        workspaceUnavailableMessage: null,
        lastSyncError: null,
        announcementAckBlocked: false,
        announcementAckTriggerCount: 0,
      })
      return nextVersion
    },

    clearSession(options) {
      const current = get().sessionVersion
      const shouldBump = options?.bumpVersion ?? true
      const nextVersion =
        options?.targetVersion !== undefined
          ? Math.max(current + 1, options.targetVersion)
          : shouldBump
            ? current + 1
            : current
      const revokedReasonMessage =
        options && 'revokedReasonMessage' in options ? (options.revokedReasonMessage ?? null) : null
      const initialized = options?.initialized ?? get().initialized

      set({
        accessToken: null,
        tokenExpiresAt: null,
        tokenUpdatedAt: null,
        tokenSessionType: null,
        tokenSessionVersion: null,
        tokenTenantId: null,
        session: null,
        sessionVersion: nextVersion,
        initialized,
        revokedReasonMessage,
        workspaceUnavailableMessage: null,
        lastSyncError: null,
        announcementAckBlocked: false,
        announcementAckTriggerCount: 0,
      })

      return nextVersion
    },

    setInitialized(initialized) {
      set({ initialized })
    },

    setRefreshing(isRefreshing) {
      set({ isRefreshing })
    },

    setRevokedReasonMessage(message) {
      set({ revokedReasonMessage: message })
    },

    consumeRevokedReasonMessage() {
      const current = get().revokedReasonMessage
      if (current !== null) {
        set({ revokedReasonMessage: null })
      }
      return current
    },

    setWorkspaceUnavailableMessage(message) {
      set({ workspaceUnavailableMessage: message })
    },

    consumeWorkspaceUnavailableMessage() {
      const current = get().workspaceUnavailableMessage
      if (current !== null) {
        set({ workspaceUnavailableMessage: null })
      }
      return current
    },

    pushNotification(input) {
      const record: SessionNotificationRecord = {
        ...input,
        id: nextNotificationId,
      }
      nextNotificationId += 1
      set({ notification: record })
      return record
    },

    dismissNotification(id) {
      const current = get().notification
      if (current === null) return
      if (id === undefined || current.id === id) {
        set({ notification: null })
      }
    },

    setLastSyncError(message) {
      set({ lastSyncError: message })
    },

    setAnnouncementAckBlocked(blocked) {
      set({ announcementAckBlocked: blocked })
    },

    triggerAnnouncementAckRequired() {
      set((state) => ({
        announcementAckBlocked: true,
        announcementAckTriggerCount: state.announcementAckTriggerCount + 1,
      }))
    },

    reset() {
      nextNotificationId = 1
      set({ ...INITIAL_SESSION_STATE })
    },
  }))
}

export const sessionStore = createSessionStore()

export function useSessionStore<T>(selector: (state: SessionStoreState) => T): T {
  return useStore(sessionStore, selector)
}
