import { createFileRoute } from '@tanstack/react-router'

import { ApprovalsCenterPage } from '@/features/approvals/components/ApprovalsCenterPage'
import { validateApprovalsSearchParams } from '@/features/approvals/utils/approval-helpers'

function PlatformApprovalsRoute() {
  const { sessionManager } = Route.useRouteContext()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <ApprovalsCenterPage
      surface="platform"
      search={search}
      sessionManager={sessionManager}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/approvals')({
  validateSearch: validateApprovalsSearchParams,
  component: PlatformApprovalsRoute,
})
