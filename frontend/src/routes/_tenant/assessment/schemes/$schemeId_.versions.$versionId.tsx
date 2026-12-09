import { createFileRoute } from '@tanstack/react-router'

import { AssessmentFormulaWorkbenchPage } from '@/features/assessments/components/AssessmentFormulaWorkbenchPage'
import { validateAssessmentFormulaWorkbenchSearchParams } from '@/features/assessments/utils/search-params'

function AssessmentFormulaWorkbenchRoutePage() {
  const { schemeId, versionId } = Route.useParams()
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AssessmentFormulaWorkbenchPage
      schemeId={schemeId}
      versionId={versionId}
      activeTab={search.tab}
      sessionManager={sessionManager}
      onTabChange={(tab) => {
        void navigate({ search: (prev) => ({ ...prev, tab }), replace: true })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/assessment/schemes/$schemeId_/versions/$versionId')({
  validateSearch: validateAssessmentFormulaWorkbenchSearchParams,
  component: AssessmentFormulaWorkbenchRoutePage,
})
