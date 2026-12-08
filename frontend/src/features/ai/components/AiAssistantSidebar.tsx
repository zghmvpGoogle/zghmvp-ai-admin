import { Button, Spinner } from '@heroui/react'
import { Sparkles, X } from 'lucide-react'
import { lazy, Suspense, useEffect } from 'react'
import { useStore } from 'zustand'

import { hasPermission } from '@/components/common/Can'
import type { AiAssistantSidebarProps } from '@/features/ai/components/AiAssistantSidebarPanel'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import { aiPageContextStore } from '@/features/ai/context-store'
import { sessionManager as defaultSessionManager } from '@/lib/session-manager'

export type { AdminAiUIMessage, AiAssistantSidebarProps } from '@/features/ai/components/AiAssistantSidebarPanel'

const LazyAiAssistantSidebarPanel = lazy(() =>
  import('@/features/ai/components/AiAssistantSidebarPanel').then((mod) => ({
    default: mod.AiAssistantSidebarPanel,
  })),
)

function AiSidebarLoadingFallback({ onClose }: { onClose: () => void }) {
  return (
    <>
      <div aria-hidden="true" onClick={onClose} className="fixed inset-0 z-30 bg-backdrop xl:hidden" />
      <aside
        aria-label="全局 AI 助手"
        role="status"
        aria-live="polite"
        className="fixed top-[52px] right-0 bottom-0 z-40 flex w-[328px] max-w-[92vw] shrink-0 flex-col border-l border-separator bg-surface shadow-overlay xl:sticky xl:top-[52px] xl:z-auto xl:h-[calc(100dvh-52px)] xl:max-w-none xl:shadow-none"
      >
        <div className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-separator px-3">
          <div className="flex min-w-0 items-center gap-1.5">
            <Sparkles className="size-4 shrink-0 text-accent" aria-hidden="true" />
            <h2 className="truncate text-sm font-semibold text-foreground">AI 助手</h2>
          </div>
          <Button type="button" isIconOnly size="sm" variant="ghost" aria-label="关闭 AI 助手" onPress={onClose}>
            <X className="size-4" aria-hidden="true" />
          </Button>
        </div>
        <div className="flex flex-1 flex-col items-center justify-center gap-2 p-6 text-xs text-muted">
          <Spinner size="sm" />
          <span>正在加载 AI 助手…</span>
        </div>
      </aside>
    </>
  )
}

/**
 * 全局 AI 助手侧栏懒加载外壳：
 * - 未展开前绝不加载 AI SDK / Streamdown 依赖；
 * - 首次展开后动态加载完整面板并在收起时保留当前会话状态，切租户或登出时同步重置。
 */
export function AiAssistantSidebar({
  sessionManager = defaultSessionManager,
  contextStore = aiPageContextStore,
}: AiAssistantSidebarProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const sidebarOpen = useStore(contextStore, (state) => state.sidebarOpen)
  const sidebarActivated = useStore(contextStore, (state) => state.sidebarActivated)
  const canUseAi = hasPermission(permissions, AI_PERMISSIONS.assistantUse)
  const shouldMountPanel = canUseAi && (sidebarOpen || sidebarActivated)

  useEffect(() => {
    if (shouldMountPanel) {
      return
    }
    return sessionManager.subscribeSessionReset(() => {
      contextStore.getState().resetForSessionChange(null)
    })
  }, [contextStore, sessionManager, shouldMountPanel])

  if (!shouldMountPanel) {
    return null
  }

  return (
    <Suspense
      fallback={
        sidebarOpen ? (
          <AiSidebarLoadingFallback
            onClose={() => {
              contextStore.getState().setSidebarOpen(false)
            }}
          />
        ) : null
      }
    >
      <LazyAiAssistantSidebarPanel sessionManager={sessionManager} contextStore={contextStore} />
    </Suspense>
  )
}
