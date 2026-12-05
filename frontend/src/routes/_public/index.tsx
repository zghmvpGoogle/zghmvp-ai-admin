import { createFileRoute } from '@tanstack/react-router'

import { guardLandingRoute, WorkspaceLandingPage } from '@/features/session'

function LandingRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <WorkspaceLandingPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/')({
  beforeLoad: async ({ context }) => guardLandingRoute(context.sessionManager),
  component: LandingRoutePage,
})
