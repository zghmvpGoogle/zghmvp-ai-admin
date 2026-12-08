import { createFileRoute } from '@tanstack/react-router'

import { ProfilePage } from '@/features/profile/components/ProfilePage'

function PlatformProfileRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <ProfilePage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/profile')({
  component: PlatformProfileRoutePage,
})
