import { createFileRoute } from '@tanstack/react-router'

import { AssessmentSchemeDetailPage } from '@/features/assessments/components/AssessmentSchemeDetailPage'
import { validateAssessmentSchemeDetailSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentSchemeDetailRoutePage() {
  const { schemeId } = Route.useParams()
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentSchemeDetailPage
      schemeId={schemeId}
      activeTab={search.tab}
      sessionManager={sessionManager}
      onTabChange={(tab) => {
        void navigate({ search: (prev) => ({ ...prev, tab }), replace: true })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/schemes/$schemeId')({
  validateSearch: validateAssessmentSchemeDetailSearchParams,
  component: AssessmentSchemeDetailRoutePage,
})
