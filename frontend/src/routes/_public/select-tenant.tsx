import { createFileRoute } from '@tanstack/react-router'

import { SelectTenantPage } from '@/features/session/components/SelectTenantPage'
import { guardSelectTenantRoute } from '@/features/session/guards'

function SelectTenantRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <SelectTenantPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/select-tenant')({
  beforeLoad: async ({ context }) => guardSelectTenantRoute(context.sessionManager),
  component: SelectTenantRoutePage,
})
