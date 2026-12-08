import { createFileRoute } from '@tanstack/react-router'

import { MessagesPage } from '@/features/notifications/components/MessagesPage'
import { validateMessagesSearchParams } from '@/features/notifications/utils/search-params'

function TenantMessagesRoutePage() {
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <MessagesPage
      workspace="tenant"
      activeTab={search.tab}
      sessionManager={sessionManager}
      onTabChange={(nextTab) => {
        void navigate({ search: () => ({ tab: nextTab }) })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/messages')({
  validateSearch: validateMessagesSearchParams,
  component: TenantMessagesRoutePage,
})
