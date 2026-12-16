import type { QueryClient } from '@tanstack/react-query'
import { createRootRouteWithContext, Outlet } from '@tanstack/react-router'

import { ChunkReloadPromptModal } from '@/components/common/ChunkReloadPromptModal'
import { SessionNotificationHost } from '@/components/common/SessionNotificationHost'
import { SystemMaintenanceOverlay } from '@/components/common/SystemMaintenanceOverlay'
import { RootErrorFallback, RootNotFoundFallback } from '@/features/session/components/RootErrorFallback'
import { useSessionAutoRefresh } from '@/features/session/hooks'
import type { SessionManager } from '@/lib/session-manager'

export interface AppRouterContext {
  queryClient: QueryClient
  sessionManager: SessionManager
}

function RootLayout() {
  const { sessionManager } = Route.useRouteContext()
  useSessionAutoRefresh(sessionManager)
  return (
    <>
      <Outlet />
      <SessionNotificationHost store={sessionManager.store} />
      <ChunkReloadPromptModal />
      <SystemMaintenanceOverlay />
    </>
  )
}

export const Route = createRootRouteWithContext<AppRouterContext>()({
  beforeLoad: async ({ context, location }) => {
    // 公开只读分享页完全匿名零登录态隔离，禁止触发会话刷新请求
    if (location.pathname.startsWith('/share/')) {
      return
    }
    await context.sessionManager.initializeSession()
  },
  errorComponent: RootErrorFallback,
  notFoundComponent: RootNotFoundFallback,
  component: RootLayout,
})
