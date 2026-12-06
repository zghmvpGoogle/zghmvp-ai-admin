import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementsListPage } from '@/features/announcements'

function PlatformAnnouncementsListRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <AnnouncementsListPage workspace="platform" sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/announcements/')({
  component: PlatformAnnouncementsListRoutePage,
})
