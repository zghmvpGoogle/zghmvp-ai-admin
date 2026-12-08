import { createFileRoute } from '@tanstack/react-router'

import { PlatformAccountsPage } from '@/features/platform/components/PlatformAccountsPage'
import { parsePlatformAccountsSearch } from '@/features/platform/utils/search-params'

function PlatformAccountsRoute() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PlatformAccountsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/accounts')({
  validateSearch: parsePlatformAccountsSearch,
  component: PlatformAccountsRoute,
})
