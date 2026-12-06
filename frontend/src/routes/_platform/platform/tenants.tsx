import { createFileRoute } from '@tanstack/react-router'

import { parseTenantsSearch, TenantsPage } from '@/features/tenants'

function PlatformTenantsRoute() {
  const { sessionManager } = Route.useRouteContext()
  const { page, page_size: pageSize, provisioning_tenant_id: provisioningTenantId } = Route.useSearch()
  const navigate = Route.useNavigate()

  return (
    <TenantsPage
      page={page}
      pageSize={pageSize}
      initialProvisioningTenantId={provisioningTenantId}
      sessionManager={sessionManager}
      onPaginationChange={(next) => {
        void navigate({
          to: '/platform/tenants',
          search: next,
        })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/tenants')({
  validateSearch: parseTenantsSearch,
  component: PlatformTenantsRoute,
})
