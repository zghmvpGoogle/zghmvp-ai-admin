import { createFileRoute } from '@tanstack/react-router'

import { AssessmentSchemesPage } from '@/features/assessments/components/AssessmentSchemesPage'
import { validateAssessmentSchemesSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentSchemesRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentSchemesPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/schemes/')({
  validateSearch: validateAssessmentSchemesSearchParams,
  component: AssessmentSchemesRoutePage,
})
