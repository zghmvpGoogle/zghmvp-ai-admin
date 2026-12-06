import { createFileRoute } from '@tanstack/react-router'

import { FilesPage, validateFilesSearchParams } from '@/features/files'

function TenantFilesRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <FilesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/files')({
  validateSearch: validateFilesSearchParams,
  component: TenantFilesRoutePage,
})
