import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'

function TenantAnnouncementEditRoutePage() {
  const { announcementId } = Route.useParams()
  const { sessionManager } = Route.useRouteContext()
  return (
    <AnnouncementEditorPage
      workspace="tenant"
      mode="edit"
      announcementId={announcementId}
      sessionManager={sessionManager}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/announcements/$announcementId/')({
  component: TenantAnnouncementEditRoutePage,
})
