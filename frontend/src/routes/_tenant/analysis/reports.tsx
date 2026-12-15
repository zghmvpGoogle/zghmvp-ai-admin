import { createFileRoute } from '@tanstack/react-router'

import { ReportsPage } from '@/features/analysis-deliverables/reports/ReportsPage'

function ReportsRoute() {
  const navigate = Route.useNavigate()
  return (
    <ReportsPage
      onOpenCanvas={(canvasId) => {
        void navigate({ to: '/analysis/canvas/$canvasId', params: { canvasId } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/reports')({
  component: ReportsRoute,
})
