import { createFileRoute } from '@tanstack/react-router'

import { AssessmentResultsPage } from '@/features/assessments/components/AssessmentResultsPage'
import { validateAssessmentResultsSearchParams } from '@/features/assessments/utils/search-params'
import { validateTasksSearchParams } from '@/features/tasks/utils/search-params'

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
      onOpenTaskCenter={() => {
        void navigate({ to: '/tasks', search: validateTasksSearchParams({}) })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/results')({
  validateSearch: validateAssessmentResultsSearchParams,
  component: AssessmentResultsRoutePage,
})
