import { createFileRoute } from '@tanstack/react-router'

import { PlansPage } from '@/features/plans/components/PlansPage'
import { parsePlansSearch } from '@/features/plans/utils/search-params'

function PlansRoute() {
  const { sessionManager } = Route.useRouteContext()
  const { page, page_size: pageSize } = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PlansPage
      page={page}
      pageSize={pageSize}
      sessionManager={sessionManager}
      onPaginationChange={(next) => {
        void navigate({
          to: '/platform/plans',
          search: next,
        })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/plans')({
  validateSearch: parsePlansSearch,
  component: PlansRoute,
})
