import { QueryClientProvider, type QueryClient } from '@tanstack/react-query'
import { createRouter, type RouterHistory } from '@tanstack/react-router'

import { RouteErrorFallback, RoutePendingFallback } from '@/features/session/components/RootErrorFallback'
import { appQueryClient } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'
import { routeTree } from '@/routeTree.gen'

export interface CreateAppRouterOptions {
  queryClient?: QueryClient
  sessionManager?: SessionManager
  history?: RouterHistory
}

export function createAppRouter(options?: CreateAppRouterOptions) {
  const queryClient = options?.queryClient ?? appQueryClient
  const manager = options?.sessionManager ?? defaultSessionManager

  const router = createRouter({
    routeTree,
    history: options?.history,
    defaultPreloadStaleTime: 0,
    defaultPendingComponent: RoutePendingFallback,
    defaultPendingMs: 150,
    defaultPendingMinMs: 250,
    defaultErrorComponent: RouteErrorFallback,
    context: {
      queryClient,
      sessionManager: manager,
    },
    Wrap: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
  })

  manager.setNavigator((path) => {
    void router.navigate({ href: path, replace: true })
  })
  manager.setGetCurrentPathname(() => router.state.location.pathname)
  manager.setOnSessionSynced(() => {
    void router.invalidate()
  })

  return router
}

export const router = createAppRouter()

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}
