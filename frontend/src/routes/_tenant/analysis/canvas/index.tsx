import { createFileRoute, redirect } from '@tanstack/react-router'
import { z } from 'zod'
import { CanvasHubPage } from '@/features/canvas/CanvasHubPage'

function CanvasHubRoute() {
  const navigate = Route.useNavigate()
  return (
    <CanvasHubPage
      onOpenCanvas={(id, autoRun) => {
        void navigate({
          to: '/analysis/canvas/$canvasId',
          params: { canvasId: id },
          search: autoRun ? { run: true } : {},
        })
      }}
      onNewCanvas={(projectId) => {
        void navigate({ to: '/analysis/canvas/new', search: projectId ? { project_id: projectId } : {} })
      }}
      onGoToDatasets={() => {
        void navigate({ to: '/analysis/datasets' })
      }}
      onGoToDataSources={() => {
        void navigate({ to: '/analysis/data-sources', search: { page: 1, page_size: 20 } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/canvas/')({
  validateSearch: z.object({
    canvas_id: z.uuid().optional().catch(undefined),
  }),
  beforeLoad: ({ search }) => {
    if (search.canvas_id) {
      redirect({
        to: '/analysis/canvas/$canvasId',
        params: { canvasId: search.canvas_id },
        replace: true,
        throw: true,
      })
    }
  },
  component: CanvasHubRoute,
})
