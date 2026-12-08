import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'

function PlatformAnnouncementEditRoutePage() {
  const { announcementId } = Route.useParams()
  const { sessionManager } = Route.useRouteContext()
  return (
    <AnnouncementEditorPage
      workspace="platform"
      mode="edit"
      announcementId={announcementId}
      sessionManager={sessionManager}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/announcements/$announcementId/')({
  component: PlatformAnnouncementEditRoutePage,
})
