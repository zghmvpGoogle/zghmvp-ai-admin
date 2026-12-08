import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementReadPage } from '@/features/announcements/components/AnnouncementReadPage'

function TenantAnnouncementReadRoutePage() {
  const { source, versionId } = Route.useParams()
  const { sessionManager } = Route.useRouteContext()
  return <AnnouncementReadPage source={source} versionId={versionId} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/announcements/$source/$versionId')({
  component: TenantAnnouncementReadRoutePage,
})
