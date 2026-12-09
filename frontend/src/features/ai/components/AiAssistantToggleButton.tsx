import { Button } from '@heroui/react'
import { Sparkles } from 'lucide-react'
import { useStore } from 'zustand'

import { hasPermission } from '@/components/common/Can'
import { AI_PERMISSIONS } from '@/features/ai/constants'
import { aiPageContextStore, type AiPageContextStore } from '@/features/ai/context-store'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AiAssistantToggleButtonProps {
  readonly sessionManager?: SessionManager
  readonly contextStore?: AiPageContextStore
}

/**
 * 顶栏 AI 助手侧栏开合按钮：仅对持有 ai:assistant:use 的租户成员渲染。
 */
export function AiAssistantToggleButton({
  sessionManager = defaultSessionManager,
  contextStore = aiPageContextStore,
}: AiAssistantToggleButtonProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const sidebarOpen = useStore(contextStore, (state) => state.sidebarOpen)

  if (!hasPermission(permissions, AI_PERMISSIONS.assistantUse)) {
    return null
  }

  return (
    <Button
      type="button"
      size="sm"
      variant={sidebarOpen ? 'secondary' : 'outline'}
      aria-label={sidebarOpen ? '收起 AI 助手' : '打开 AI 助手'}
      aria-expanded={sidebarOpen}
      data-testid="ai-assistant-toggle-btn"
      className="min-w-8 px-1.5 sm:px-2.5"
      onPress={() => {
        contextStore.getState().toggleSidebar()
      }}
    >
      <Sparkles className="size-3.5 text-accent" aria-hidden="true" />
      <span className="hidden lg:inline">AI 助手</span>
    </Button>
  )
}
