import { createFileRoute } from '@tanstack/react-router'

import { DataSourcesPage } from '@/features/data-sources/components/DataSourcesPage'
import { validateDataSourcesSearchParams } from '@/lib/data-sources-search'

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
      onCreateDataset={(sourceId) => {
        void navigate({ to: '/analysis/datasets', search: { source_id: sourceId } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/data-sources')({
  validateSearch: validateDataSourcesSearchParams,
  component: DataSourcesRoutePage,
})
