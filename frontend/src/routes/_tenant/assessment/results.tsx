import { createFileRoute } from '@tanstack/react-router'

import { AssessmentResultsPage } from '@/features/assessments/components/AssessmentResultsPage'
import { validateAssessmentResultsSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentResultsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentResultsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/results')({
  validateSearch: validateAssessmentResultsSearchParams,
  component: AssessmentResultsRoutePage,
})
