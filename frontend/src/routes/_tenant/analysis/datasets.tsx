import { createFileRoute } from '@tanstack/react-router'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'

interface DatasetsSearch {
  source_id?: string
}

function validateDatasetsSearch(raw: Record<string, unknown>): DatasetsSearch {
  const sourceId = typeof raw.source_id === 'string' && raw.source_id.trim() ? raw.source_id.trim() : undefined
  return sourceId ? { source_id: sourceId } : {}
}

function DatasetsRoute() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  return (
    <DatasetsPage
      initialSourceId={search.source_id}
      onConsumeInitialSource={() => {
        void navigate({ to: '/analysis/datasets', search: {}, replace: true })
      }}
      onAnalyzeInCanvas={(datasetId) => {
        void navigate({ to: '/analysis/canvas/new', search: { dataset_id: datasetId } })
      }}
      onOpenCanvas={(canvasId) => {
        void navigate({ to: '/analysis/canvas/$canvasId', params: { canvasId } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/datasets')({
  validateSearch: validateDatasetsSearch,
  component: DatasetsRoute,
})
