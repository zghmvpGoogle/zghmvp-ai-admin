import { createFileRoute } from '@tanstack/react-router'

import { ServiceAccountsPage } from '@/features/service-accounts/components/ServiceAccountsPage'
import { validateServiceAccountsSearchParams } from '@/features/service-accounts/utils/service-account-helpers'

function ServiceAccountsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <ServiceAccountsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/service-accounts')({
  validateSearch: validateServiceAccountsSearchParams,
  component: ServiceAccountsRoutePage,
})
