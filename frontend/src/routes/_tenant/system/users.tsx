import { createFileRoute } from '@tanstack/react-router'

import { UsersPage } from '@/features/users/components/UsersPage'
import { validateUsersSearchParams } from '@/features/users/utils/search-params'

function UsersRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <UsersPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/users')({
  validateSearch: validateUsersSearchParams,
  component: UsersRoutePage,
})
