import { createFileRoute } from '@tanstack/react-router'

import { TenantSupportAccessPage, validateSupportAccessSearchParams } from '@/features/support'

function TenantSupportAccessRoute() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <TenantSupportAccessPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/support-access')({
  validateSearch: validateSupportAccessSearchParams,
  component: TenantSupportAccessRoute,
})
