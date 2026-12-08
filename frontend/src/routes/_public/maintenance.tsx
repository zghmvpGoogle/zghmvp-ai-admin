import { createFileRoute } from '@tanstack/react-router'

import { MaintenancePage } from '@/features/session/components/MaintenancePage'
import { guardMaintenanceRoute } from '@/features/session/guards'

function MaintenanceRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <MaintenancePage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/maintenance')({
  beforeLoad: async ({ context }) => guardMaintenanceRoute(context.sessionManager),
  component: MaintenanceRoutePage,
})
