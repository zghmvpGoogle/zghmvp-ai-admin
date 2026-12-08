import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementsListPage } from '@/features/announcements/components/AnnouncementsListPage'

function TenantAnnouncementsListRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <AnnouncementsListPage workspace="tenant" sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/system/announcements/')({
  component: TenantAnnouncementsListRoutePage,
})
