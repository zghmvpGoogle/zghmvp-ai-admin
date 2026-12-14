import { createFileRoute, redirect } from '@tanstack/react-router'
import { z } from 'zod'
import { CanvasPage } from '@/features/canvas/CanvasPage'

const uuidSchema = z.uuid()

function CanvasEditorRoute() {
  const { canvasId } = Route.useParams()
  const { run } = Route.useSearch()
  const navigate = Route.useNavigate()
  return (
    <CanvasPage
      initialCanvasId={canvasId}
      autoRun={Boolean(run)}
      onBackToHub={() => {
        void navigate({ to: '/analysis/canvas' })
      }}
      onCanvasChange={(id) => {
        if (id) {
          if (id !== canvasId) {
            void navigate({
              to: '/analysis/canvas/$canvasId',
              params: { canvasId: id },
              search: {},
              resetScroll: false,
            })
          }
        } else {
          void navigate({ to: '/analysis/canvas/new', search: {}, resetScroll: false })
        }
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/canvas/$canvasId')({
  validateSearch: z.object({
    run: z.boolean().optional().catch(undefined),
  }),
  beforeLoad: ({ params }) => {
    if (!uuidSchema.safeParse(params.canvasId).success) {
      redirect({ to: '/analysis/canvas', replace: true, throw: true })
    }
  },
  component: CanvasEditorRoute,
})
