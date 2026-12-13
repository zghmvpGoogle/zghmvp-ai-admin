import { createFileRoute } from '@tanstack/react-router'
import { z } from 'zod'
import { CanvasPage } from '@/features/canvas/CanvasPage'

function CanvasRoute() {
  const { canvas_id } = Route.useSearch()
  const navigate = Route.useNavigate()
  return (
    <CanvasPage
      initialCanvasId={canvas_id}
      onCanvasChange={(id) => {
        void navigate({ search: { canvas_id: id }, replace: true, resetScroll: false })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/canvas')({
  validateSearch: z.object({ canvas_id: z.uuid().optional() }),
  component: CanvasRoute,
})
