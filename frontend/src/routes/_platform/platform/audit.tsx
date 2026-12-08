import { createFileRoute } from '@tanstack/react-router'

import { PlatformAuditPage } from '@/features/audit/components/PlatformAuditPage'
import { validatePlatformAuditSearchParams } from '@/features/audit/utils/search-params'

function PlatformAuditRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <PlatformAuditPage
      search={search}
      onSearchChange={(next) => {
        void navigate({ search: () => next })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/audit')({
  validateSearch: validatePlatformAuditSearchParams,
  component: PlatformAuditRoutePage,
})
