import { createFileRoute } from '@tanstack/react-router'

import { PermissionTemplatesPage } from '@/features/grants/components/PermissionTemplatesPage'
import { validateGrantsPagedSearchParams } from '@/features/grants/utils/grant-helpers'

function PermissionTemplatesRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PermissionTemplatesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/permission-templates')({
  validateSearch: validateGrantsPagedSearchParams,
  component: PermissionTemplatesRoutePage,
})
