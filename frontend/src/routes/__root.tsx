import type { QueryClient } from '@tanstack/react-query'
import { createRootRouteWithContext, Outlet } from '@tanstack/react-router'

import type { SessionManager } from '@/lib/session-manager'

export interface AppRouterContext {
  queryClient: QueryClient
  sessionManager: SessionManager
}

export const Route = createRootRouteWithContext<AppRouterContext>()({
  component: Outlet,
})
