import { createFileRoute } from '@tanstack/react-router'

import { AssessmentDashboardPage } from '@/features/assessments/components/AssessmentDashboardPage'
import { validateAssessmentDashboardSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentDashboardRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentDashboardPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/dashboard')({
  validateSearch: validateAssessmentDashboardSearchParams,
  component: AssessmentDashboardRoutePage,
})
