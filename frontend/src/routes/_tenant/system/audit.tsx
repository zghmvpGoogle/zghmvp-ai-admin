import { createFileRoute } from '@tanstack/react-router'

import { TenantAuditPage } from '@/features/audit/components/TenantAuditPage'
import { validateTenantAuditSearchParams } from '@/features/audit/utils/search-params'

function TenantAuditRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <TenantAuditPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/audit')({
  validateSearch: validateTenantAuditSearchParams,
  component: TenantAuditRoutePage,
})
