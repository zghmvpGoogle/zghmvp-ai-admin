import { createFileRoute } from '@tanstack/react-router'

import { TenantWorkspaceHomePage } from '@/features/session/components/TenantLayout'

function TenantWorkspaceRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <TenantWorkspaceHomePage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/workspace')({
  component: TenantWorkspaceRoutePage,
})
