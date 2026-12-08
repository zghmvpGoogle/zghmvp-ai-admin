import { createFileRoute } from '@tanstack/react-router'

import { AnnouncementStatsPage } from '@/features/announcements/components/AnnouncementStatsPage'
import { validateAnnouncementStatsSearchParams } from '@/features/announcements/utils/search-params'

function PlatformAnnouncementStatsRoutePage() {
  const { announcementId } = Route.useParams()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const { sessionManager } = Route.useRouteContext()

  return (
    <AnnouncementStatsPage
      workspace="platform"
      announcementId={announcementId}
      selectedVersionId={search.version_id}
      sessionManager={sessionManager}
      onSelectVersion={(versionId) => {
        void navigate({ search: () => ({ version_id: versionId }) })
      }}
    />
  )
}

export const Route = createFileRoute('/_platform/platform/announcements/$announcementId/stats')({
  validateSearch: validateAnnouncementStatsSearchParams,
  component: PlatformAnnouncementStatsRoutePage,
})
