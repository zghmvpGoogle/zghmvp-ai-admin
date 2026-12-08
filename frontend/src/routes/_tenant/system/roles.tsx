import { createFileRoute } from '@tanstack/react-router'

import { RolesPage } from '@/features/roles/components/RolesPage'
import { validateRolesSearchParams } from '@/features/roles/utils/search-params'

function RolesRoutePage() {
  const { page, page_size } = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <RolesPage
      page={page}
      pageSize={page_size}
      sessionManager={sessionManager}
      onPaginationChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/roles')({
  validateSearch: validateRolesSearchParams,
  component: RolesRoutePage,
})
