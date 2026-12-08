import { createFileRoute, Outlet } from '@tanstack/react-router'

import { PlatformLayout } from '@/features/platform/components/PlatformLayout'
import { guardPlatformRoute } from '@/lib/platform-route-guard'

function PlatformLayoutRoute() {
  const { sessionManager } = Route.useRouteContext()
  return (
    <PlatformLayout sessionManager={sessionManager}>
      <Outlet />
    </PlatformLayout>
  )
}

export const Route = createFileRoute('/_platform')({
  beforeLoad: async ({ context }) => guardPlatformRoute(context.sessionManager),
  component: PlatformLayoutRoute,
})
