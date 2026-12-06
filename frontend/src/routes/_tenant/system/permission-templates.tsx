import { createFileRoute } from '@tanstack/react-router'

import { PermissionTemplatesPage, validateGrantsPagedSearchParams } from '@/features/grants'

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
