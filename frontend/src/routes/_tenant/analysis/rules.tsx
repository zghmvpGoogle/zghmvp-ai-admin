import { createFileRoute } from '@tanstack/react-router'

import { RulesLibraryPage } from '@/features/analysis-deliverables/rules/RulesLibraryPage'

function RulesLibraryRoute() {
  const navigate = Route.useNavigate()
  return (
    <RulesLibraryPage
      onOpenCanvas={(canvasId) => {
        void navigate({ to: '/analysis/canvas/$canvasId', params: { canvasId } })
      }}
      onOpenReports={() => {
        void navigate({ to: '/analysis/reports' })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/analysis/rules')({
  component: RulesLibraryRoute,
})
