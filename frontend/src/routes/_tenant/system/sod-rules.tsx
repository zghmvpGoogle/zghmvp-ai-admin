import { createFileRoute } from '@tanstack/react-router'

import { SodRulesPage } from '@/features/grants/components/SodRulesPage'
import { validateGrantsPagedSearchParams } from '@/features/grants/utils/grant-helpers'

function SodRulesRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <SodRulesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/sod-rules')({
  validateSearch: validateGrantsPagedSearchParams,
  component: SodRulesRoutePage,
})
