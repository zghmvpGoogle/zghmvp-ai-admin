import { createFileRoute } from '@tanstack/react-router'

import { PlatformSettingsPage } from '@/features/settings/components/PlatformSettingsPage'

function PlatformSettingsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <PlatformSettingsPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/settings')({
  component: PlatformSettingsRoutePage,
})
