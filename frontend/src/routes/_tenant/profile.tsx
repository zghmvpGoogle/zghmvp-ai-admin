import { createFileRoute } from '@tanstack/react-router'

import { ProfilePage } from '@/features/profile/components/ProfilePage'

function TenantProfileRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <ProfilePage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/profile')({
  component: TenantProfileRoutePage,
})
