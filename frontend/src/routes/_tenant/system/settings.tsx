import { createFileRoute } from '@tanstack/react-router'

import { TenantSettingsPage } from '@/features/settings/components/TenantSettingsPage'

function TenantSettingsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <TenantSettingsPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/system/settings')({
  component: TenantSettingsRoutePage,
})
