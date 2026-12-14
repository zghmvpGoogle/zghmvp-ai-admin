import { createFileRoute } from '@tanstack/react-router'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'

function DatasetsRoute() {
  const navigate = Route.useNavigate()
  return (
    <DatasetsPage
      onAnalyzeInCanvas={(datasetId) => {
        void navigate({ to: '/analysis/canvas/new', search: { dataset_id: datasetId } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/datasets')({ component: DatasetsRoute })
