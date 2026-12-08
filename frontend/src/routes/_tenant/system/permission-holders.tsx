import { createFileRoute } from '@tanstack/react-router'

import { PermissionHoldersPage } from '@/features/grants/components/PermissionHoldersPage'
import { validatePermissionHoldersSearchParams } from '@/features/grants/utils/grant-helpers'

function PermissionHoldersRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PermissionHoldersPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/permission-holders')({
  validateSearch: validatePermissionHoldersSearchParams,
  component: PermissionHoldersRoutePage,
})
