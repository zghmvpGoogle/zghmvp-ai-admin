import { createFileRoute } from '@tanstack/react-router'

import { guardSelectTenantRoute, SelectTenantPage } from '@/features/session'

function SelectTenantRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <SelectTenantPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/select-tenant')({
  beforeLoad: async ({ context }) => guardSelectTenantRoute(context.sessionManager),
  component: SelectTenantRoutePage,
})
