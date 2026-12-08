import { createFileRoute } from '@tanstack/react-router'

import { TenantAiSettingsPage } from '@/features/ai/components/TenantAiSettingsPage'

function TenantAiSettingsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <TenantAiSettingsPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/system/ai-settings')({
  component: TenantAiSettingsRoutePage,
})
