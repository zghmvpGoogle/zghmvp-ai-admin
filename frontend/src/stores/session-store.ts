import { useStore } from 'zustand'
import { createStore, type StoreApi } from 'zustand/vanilla'

import type { CurrentSessionResponse } from '@/api/generated/model'

export interface SessionState {
  /** 仅存内存的短期访问令牌，严禁写入 localStorage / sessionStorage */
  accessToken: string | null
  /** 当前访问令牌预计过期时间戳（毫秒） */
  tokenExpiresAt: number | null
  /** 最近一次更新访问令牌的时间戳（毫秒） */
  tokenUpdatedAt: number | null
  /** 当前已加载的服务端会话信息 */
  session: CurrentSessionResponse | null
  /** 本地单调递增的会话切换代次：每次登录/改密/进平台/退出/失活时递增，用于丢弃迟到响应 */
  sessionVersion: number
  /** 启动期会话初始化是否已完成 */
  initialized: boolean
  /** 当前是否正在执行访问令牌刷新 */
  isRefreshing: boolean
  /** 会话被撤销后的中文原因提示，供登录页展示并在消费后清除 */
  revokedReasonMessage: string | null
}

export interface ClearSessionOptions {
  revokedReasonMessage?: string | null
  bumpVersion?: boolean
}

export interface SessionActions {
  setAccessToken: (accessToken: string, expiresInSeconds: number, nowMs?: number) => void
  setSession: (session: CurrentSessionResponse | null) => void
  bumpSessionVersion: () => number
  clearSession: (options?: ClearSessionOptions) => number
  setInitialized: (initialized: boolean) => void
  setRefreshing: (isRefreshing: boolean) => void
  setRevokedReasonMessage: (message: string | null) => void
  consumeRevokedReasonMessage: () => string | null
  reset: () => void
}

export type SessionStoreState = SessionState & SessionActions
export type SessionStore = StoreApi<SessionStoreState>

const INITIAL_SESSION_STATE: SessionState = {
  accessToken: null,
  tokenExpiresAt: null,
  tokenUpdatedAt: null,
  session: null,
  sessionVersion: 0,
  initialized: false,
  isRefreshing: false,
  revokedReasonMessage: null,
}

export function createSessionStore(): SessionStore {
  return createStore<SessionStoreState>()((set, get) => ({
    ...INITIAL_SESSION_STATE,

    setAccessToken(accessToken, expiresInSeconds, nowMs = Date.now()) {
      set({
        accessToken,
        tokenExpiresAt: nowMs + Math.max(0, expiresInSeconds) * 1000,
        tokenUpdatedAt: nowMs,
      })
    },

    setSession(session) {
      set({ session })
    },

    bumpSessionVersion() {
      const nextVersion = get().sessionVersion + 1
      set({ sessionVersion: nextVersion })
      return nextVersion
    },

    clearSession(options) {
      const shouldBump = options?.bumpVersion ?? true
      const nextVersion = shouldBump ? get().sessionVersion + 1 : get().sessionVersion
      const revokedReasonMessage =
        options && 'revokedReasonMessage' in options ? (options.revokedReasonMessage ?? null) : null

      set({
        accessToken: null,
        tokenExpiresAt: null,
        tokenUpdatedAt: null,
        session: null,
        sessionVersion: nextVersion,
        revokedReasonMessage,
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

    reset() {
      set({ ...INITIAL_SESSION_STATE })
    },
  }))
}

export const sessionStore = createSessionStore()

export function useSessionStore<T>(selector: (state: SessionStoreState) => T): T {
  return useStore(sessionStore, selector)
}
