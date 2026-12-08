import { createFileRoute } from '@tanstack/react-router'

import { MyDelegationsPage } from '@/features/grants/components/MyDelegationsPage'
import { validateMyDelegationsSearchParams } from '@/features/grants/utils/grant-helpers'

function MyDelegationsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <MyDelegationsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/me/delegations')({
  validateSearch: validateMyDelegationsSearchParams,
  component: MyDelegationsRoutePage,
})
