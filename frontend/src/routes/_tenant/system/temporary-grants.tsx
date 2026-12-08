import { createFileRoute } from '@tanstack/react-router'

import { TemporaryGrantsAndDelegationsPage } from '@/features/grants/components/TemporaryGrantsAndDelegationsPage'
import { validateTemporaryGrantsSearchParams } from '@/features/grants/utils/grant-helpers'

function TemporaryGrantsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <TemporaryGrantsAndDelegationsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/temporary-grants')({
  validateSearch: validateTemporaryGrantsSearchParams,
  component: TemporaryGrantsRoutePage,
})
