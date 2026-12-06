import { createFileRoute } from '@tanstack/react-router'

import { ApprovalsCenterPage, validateApprovalsSearchParams } from '@/features/approvals'

function TenantApprovalsRoute() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <ApprovalsCenterPage
      surface="tenant"
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/approvals')({
  validateSearch: validateApprovalsSearchParams,
  component: TenantApprovalsRoute,
})
