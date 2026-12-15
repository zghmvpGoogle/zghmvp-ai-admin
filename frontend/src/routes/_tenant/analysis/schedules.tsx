import { Card, Spinner } from '@heroui/react'
import { createFileRoute } from '@tanstack/react-router'
import { lazy, Suspense } from 'react'

const LazySchedulesPage = lazy(() =>
  import('@/features/analysis-automation/SchedulesPage').then((mod) => ({
    default: mod.SchedulesPage,
  })),
)

function SchedulesRoute() {
  const navigate = Route.useNavigate()
  return (
    <Suspense
      fallback={
        <Card
          role="status"
          className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface p-10 text-sm text-muted"
        >
          <Spinner size="sm" />
          <span>正在加载自动化调度中心…</span>
        </Card>
      }
    >
      <LazySchedulesPage
        onOpenCanvas={(canvasId) => {
          void navigate({ to: '/analysis/canvas/$canvasId', params: { canvasId } })
        }}
        onOpenReports={() => {
          void navigate({ to: '/analysis/reports' })
        }}
        onOpenDatasets={() => {
          void navigate({ to: '/analysis/datasets' })
        }}
      />
    </Suspense>
  )
}

export const Route = createFileRoute('/_tenant/analysis/schedules')({
  component: SchedulesRoute,
})
