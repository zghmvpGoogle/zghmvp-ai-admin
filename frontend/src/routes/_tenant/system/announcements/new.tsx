import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementEditorPage } from '@/features/announcements/components/AnnouncementEditorPage'

function TenantAnnouncementNewRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <AnnouncementEditorPage workspace="tenant" mode="new" sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_tenant/system/announcements/new')({
  component: TenantAnnouncementNewRoutePage,
})
