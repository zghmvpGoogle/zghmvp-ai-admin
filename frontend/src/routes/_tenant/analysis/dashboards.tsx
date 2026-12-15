import { createFileRoute } from '@tanstack/react-router'

import { DashboardsPage } from '@/features/analysis-deliverables/dashboards/DashboardsPage'

function DashboardsRoute() {
  const navigate = Route.useNavigate()
  return (
    <DashboardsPage
      onOpenCanvas={(canvasId) => {
        void navigate({ to: '/analysis/canvas/$canvasId', params: { canvasId } })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/dashboards')({
  component: DashboardsRoute,
})
