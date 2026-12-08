import { createFileRoute, Outlet } from '@tanstack/react-router'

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
  beforeLoad: async ({ context }) => guardTenantRoute(context.sessionManager),
  component: TenantLayoutRoute,
})
