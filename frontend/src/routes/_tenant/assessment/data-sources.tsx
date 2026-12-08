import { createFileRoute } from '@tanstack/react-router'

import { DataSourcesPage } from '@/features/data-sources/components/DataSourcesPage'
import { validateDataSourcesSearchParams } from '@/features/data-sources/utils/search-params'

function DataSourcesRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <DataSourcesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/data-sources')({
  validateSearch: validateDataSourcesSearchParams,
  component: DataSourcesRoutePage,
})
