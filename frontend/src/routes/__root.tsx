import type { QueryClient } from '@tanstack/react-query'
import { createRootRouteWithContext, Outlet } from '@tanstack/react-router'

import { SessionNotificationHost, SystemMaintenanceOverlay } from '@/components/common'
import { RootErrorFallback, RootNotFoundFallback, useSessionAutoRefresh } from '@/features/session'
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
      <SystemMaintenanceOverlay />
    </>
  )
}

export const Route = createRootRouteWithContext<AppRouterContext>()({
  beforeLoad: async ({ context }) => {
    await context.sessionManager.initializeSession()
  },
  errorComponent: RootErrorFallback,
  notFoundComponent: RootNotFoundFallback,
  component: RootLayout,
})
