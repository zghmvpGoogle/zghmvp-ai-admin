import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'

function PlatformAnnouncementNewRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <AnnouncementEditorPage workspace="platform" mode="new" sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/announcements/new')({
  component: PlatformAnnouncementNewRoutePage,
})
