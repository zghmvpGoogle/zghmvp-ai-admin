import { createFileRoute } from '@tanstack/react-router'

import { AccessReviewsPage } from '@/features/access-reviews/components/AccessReviewsPage'
import { validateAccessReviewsSearchParams } from '@/features/access-reviews/utils/search-params'

function AccessReviewsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <AccessReviewsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/access-reviews')({
  validateSearch: validateAccessReviewsSearchParams,
  component: AccessReviewsRoutePage,
})
