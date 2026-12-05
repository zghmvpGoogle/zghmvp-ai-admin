import { createFileRoute, Outlet } from '@tanstack/react-router'

import { guardTenantRoute, TenantLayout } from '@/features/session'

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
