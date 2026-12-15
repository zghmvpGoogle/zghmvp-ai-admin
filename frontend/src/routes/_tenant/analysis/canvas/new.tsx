import { createFileRoute } from '@tanstack/react-router'
import { z } from 'zod'
import { CanvasPage } from '@/features/canvas/CanvasPage'

function NewCanvasRoute() {
  const { dataset_id, project_id } = Route.useSearch()
  const navigate = Route.useNavigate()
  return (
    <CanvasPage
      initialDatasetId={dataset_id}
      initialProjectId={project_id}
      onBackToHub={() => {
        void navigate({ to: '/analysis/canvas' })
      }}
      onCanvasChange={(id) => {
        if (id) {
          void navigate({
            to: '/analysis/canvas/$canvasId',
            params: { canvasId: id },
            replace: true,
            resetScroll: false,
          })
        } else {
          void navigate({ to: '/analysis/canvas/new', search: {}, replace: true, resetScroll: false })
        }
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/canvas/new')({
  validateSearch: z.object({
    dataset_id: z.uuid().optional().catch(undefined),
    project_id: z.uuid().optional().catch(undefined),
  }),
  component: NewCanvasRoute,
})
