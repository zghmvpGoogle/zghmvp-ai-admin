import { createFileRoute } from '@tanstack/react-router'

import { guardMaintenanceRoute, MaintenancePage } from '@/features/session'

function MaintenanceRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <MaintenancePage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/maintenance')({
  beforeLoad: async ({ context }) => guardMaintenanceRoute(context.sessionManager),
  component: MaintenanceRoutePage,
})
