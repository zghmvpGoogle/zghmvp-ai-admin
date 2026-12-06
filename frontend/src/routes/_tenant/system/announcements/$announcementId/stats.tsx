import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementStatsPage, validateAnnouncementStatsSearchParams } from '@/features/announcements'

function TenantAnnouncementStatsRoutePage() {
  const { announcementId } = Route.useParams()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <AnnouncementStatsPage
      workspace="tenant"
      announcementId={announcementId}
      selectedVersionId={search.version_id}
      sessionManager={sessionManager}
      onSelectVersion={(versionId) => {
        void navigate({ search: () => ({ version_id: versionId }) })
      }}
    />
  )
}

export const Route = createFileRoute('/_tenant/system/announcements/$announcementId/stats')({
  validateSearch: validateAnnouncementStatsSearchParams,
  component: TenantAnnouncementStatsRoutePage,
})
