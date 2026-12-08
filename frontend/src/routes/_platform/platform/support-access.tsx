import { createFileRoute } from '@tanstack/react-router'

import { PlatformMySupportGrantsPage } from '@/features/support/components/PlatformMySupportGrantsPage'

function PlatformSupportAccessRoute() {
  const { sessionManager } = Route.useRouteContext()
  return <PlatformMySupportGrantsPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/support-access')({
  component: PlatformSupportAccessRoute,
})
