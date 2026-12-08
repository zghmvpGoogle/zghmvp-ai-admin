import { createFileRoute } from '@tanstack/react-router'

import { WorkspaceLandingPage } from '@/features/session/components/WorkspaceLandingPage'
import { guardLandingRoute } from '@/features/session/guards'

function LandingRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <WorkspaceLandingPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/')({
  beforeLoad: async ({ context }) => guardLandingRoute(context.sessionManager),
  component: LandingRoutePage,
})
