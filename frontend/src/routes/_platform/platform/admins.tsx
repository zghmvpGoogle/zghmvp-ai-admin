import { createFileRoute } from '@tanstack/react-router'

import { PlatformAdminsPage } from '@/features/platform/components/PlatformAdminsPage'
import { parsePlatformAdminsSearch } from '@/features/platform/utils/search-params'

function PlatformAdminsRoute() {
  const { sessionManager } = Route.useRouteContext()
  const { page, page_size: pageSize } = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PlatformAdminsPage
      page={page}
      pageSize={pageSize}
      sessionManager={sessionManager}
      onPaginationChange={(next) => {
        void navigate({
          to: '/platform/admins',
          search: next,
        })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/admins')({
  validateSearch: parsePlatformAdminsSearch,
  component: PlatformAdminsRoute,
})
