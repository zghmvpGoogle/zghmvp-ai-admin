import { useEffect, useId, useMemo } from 'react'
import { useStore } from 'zustand'
import { createStore, type StoreApi } from 'zustand/vanilla'

import type { AiChatContext, AiChatContextSelected, AiContextRouteName } from '@/api/generated/model'
import { AI_CONTEXT_ROUTE_SET } from '@/features/ai/constants'

export interface AiPageContextInput {
  readonly routeName: AiContextRouteName
  readonly selected?: AiChatContextSelected | null
  readonly filter?: Record<string, unknown>
}

export interface AiPageContextState {
  /** 当前业务页主动登记的页面语境（未登记时侧栏按当前 pathname 兜底解析） */
  pageContext: AiPageContextInput | null
  /** 登记句柄，确保先挂载的新页面不会被后卸载的旧页面误清空 */
  ownerToken: string | null
  /** 全局 AI 助手侧栏开合状态（默认收起，避免遮挡小屏工作区，点击顶栏按钮展开） */
  sidebarOpen: boolean
  /** 侧栏是否已在本会话内被打开过（用于按需懒加载 AI SDK 面板并在收起时保留对话状态） */
  sidebarActivated: boolean
  /** 最近一次工作区切换通知提示（切租户后短时提示原会话待确认卡片已失效） */
  sessionResetNotice: string | null
}

export interface AiPageContextActions {
  setPageContext: (ownerToken: string, context: AiPageContextInput) => void
  clearPageContext: (ownerToken?: string) => void
  setSidebarOpen: (open: boolean) => void
  toggleSidebar: () => void
  setSessionResetNotice: (notice: string | null) => void
  resetForSessionChange: (notice?: string | null) => void
}

export type AiPageContextStoreState = AiPageContextState & AiPageContextActions
export type AiPageContextStore = StoreApi<AiPageContextStoreState>

export function createAiPageContextStore(): AiPageContextStore {
  return createStore<AiPageContextStoreState>()((set, get) => ({
    pageContext: null,
    ownerToken: null,
    sidebarOpen: false,
    sidebarActivated: false,
    sessionResetNotice: null,

    setPageContext(ownerToken, context) {
      if (!AI_CONTEXT_ROUTE_SET.has(context.routeName)) {
        throw new Error(`未登记的 AI 页面语境路由名：${context.routeName}`)
      }
      const normalizedSelected: AiChatContextSelected | null =
        context.selected && context.selected.type.trim()
          ? {
              type: context.selected.type.trim(),
              ids: (context.selected.ids ?? []).slice(0, 20),
            }
          : null
      set({
        ownerToken,
        pageContext: {
          routeName: context.routeName,
          selected: normalizedSelected,
          filter: context.filter ? { ...context.filter } : {},
        },
      })
    },

    clearPageContext(ownerToken) {
      if (ownerToken !== undefined && get().ownerToken !== ownerToken) {
        return
      }
      set({
        ownerToken: null,
        pageContext: null,
      })
    },

    setSidebarOpen(open) {
      set((state) => ({
        sidebarOpen: open,
        sidebarActivated: state.sidebarActivated || open,
      }))
    },

    toggleSidebar() {
      set((state) => {
        const nextOpen = !state.sidebarOpen
        return {
          sidebarOpen: nextOpen,
          sidebarActivated: state.sidebarActivated || nextOpen,
        }
      })
    },

    setSessionResetNotice(notice) {
      set({ sessionResetNotice: notice })
    },

    resetForSessionChange(notice = null) {
      set((state) => ({
        ownerToken: null,
        pageContext: null,
        sidebarActivated: state.sidebarOpen,
        sessionResetNotice: notice,
      }))
    },
  }))
}

export const aiPageContextStore = createAiPageContextStore()

export function toAiChatContextPayload(input: AiPageContextInput): AiChatContext {
  return {
    route_name: input.routeName,
    selected: input.selected ?? null,
    filter: input.filter ?? {},
  }
}

export interface UseAiPageContextOptions extends AiPageContextInput {
  /** 允许在特定条件下暂停登记（例如平台公告编辑页不登记租户语境） */
  readonly enabled?: boolean
  readonly store?: AiPageContextStore
}

/**
 * 业务页面语境登记钩子：
 * - 页面挂载或筛选/选中状态变更时，将当前路由名、选中对象编号与筛选条件登记到侧栏语境；
 * - 组件卸载时仅当自身仍是当前语境持有者才清空，防止路由切换时序覆盖新页面语境。
 */
export function useAiPageContext({
  routeName,
  selected = null,
  filter,
  enabled = true,
  store = aiPageContextStore,
}: UseAiPageContextOptions): void {
  const ownerToken = useId()
  const selectedKey = selected ? `${selected.type}:${(selected.ids ?? []).slice(0, 20).join(',')}` : ''
  const filterJson = useMemo(() => JSON.stringify(filter ?? {}), [filter])

  useEffect(() => {
    if (!enabled) {
      store.getState().clearPageContext(ownerToken)
      return
    }
    const parsedFilter = JSON.parse(filterJson) as Record<string, unknown>
    store.getState().setPageContext(ownerToken, {
      routeName,
      selected,
      filter: parsedFilter,
    })
  }, [enabled, filterJson, ownerToken, routeName, selected, selectedKey, store])

  useEffect(() => {
    return () => {
      store.getState().clearPageContext(ownerToken)
    }
  }, [ownerToken, store])
}

export function useAiSidebarOpen(store: AiPageContextStore = aiPageContextStore): boolean {
  return useStore(store, (state) => state.sidebarOpen)
}
