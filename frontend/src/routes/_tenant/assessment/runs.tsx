import { createFileRoute } from '@tanstack/react-router'

import { AssessmentRunsPage } from '@/features/assessments/components/AssessmentRunsPage'
import { validateAssessmentRunsSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentRunsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentRunsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/runs')({
  validateSearch: validateAssessmentRunsSearchParams,
  component: AssessmentRunsRoutePage,
})
