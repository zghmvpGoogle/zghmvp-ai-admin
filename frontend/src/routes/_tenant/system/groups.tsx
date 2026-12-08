import { createFileRoute } from '@tanstack/react-router'

import { GroupsPage } from '@/features/groups/components/GroupsPage'
import { validateGroupsSearchParams } from '@/features/groups/utils/group-helpers'

function GroupsRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <GroupsPage
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/groups')({
  validateSearch: validateGroupsSearchParams,
  component: GroupsRoutePage,
})
