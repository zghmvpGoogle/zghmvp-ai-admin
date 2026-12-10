import { createFileRoute, Outlet } from '@tanstack/react-router'

import { prefetchAnnouncementGate } from '@/features/notifications/hooks'
import { TenantLayout } from '@/features/session/components/TenantLayout'
import { guardTenantRoute } from '@/features/session/guards'

function TenantLayoutRoute() {
  const { sessionManager } = Route.useRouteContext()
  return (
    <TenantLayout sessionManager={sessionManager}>
      <Outlet />
    </TenantLayout>
  )
}

export const Route = createFileRoute('/_tenant')({
  beforeLoad: async ({ context }) => {
    const routeContext = await guardTenantRoute(context.sessionManager)
    await prefetchAnnouncementGate(context.sessionManager, context.queryClient)
    return routeContext
  },
  component: TenantLayoutRoute,
})
