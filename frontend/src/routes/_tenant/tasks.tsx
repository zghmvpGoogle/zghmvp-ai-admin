import { createFileRoute } from '@tanstack/react-router'

import { TasksPage } from '@/features/tasks/components/TasksPage'
import { validateTasksSearchParams } from '@/features/tasks/utils/search-params'

function TenantTasksRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <TasksPage
      workspace="tenant"
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/tasks')({
  validateSearch: validateTasksSearchParams,
  component: TenantTasksRoutePage,
})
