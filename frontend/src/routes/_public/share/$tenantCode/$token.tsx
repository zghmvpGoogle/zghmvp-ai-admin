import { Spinner } from '@heroui/react'
import { createFileRoute } from '@tanstack/react-router'
import { lazy, Suspense } from 'react'

const PublicShareViewerPage = lazy(() => import('@/features/public-share/PublicShareViewerPage'))

interface PublicShareSearch {
  embed?: boolean
}

function parseEmbedFlag(raw: unknown): boolean | undefined {
  if (raw === true || raw === 'true' || raw === '1' || raw === 1) {
    return true
  }
  return undefined
}

function PublicShareRoutePage() {
  const { tenantCode, token } = Route.useParams()
  const { embed } = Route.useSearch()

  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center gap-2 bg-background text-sm text-muted">
          <Spinner size="sm" />
          <span>正在加载外部只读分享内容…</span>
        </div>
      }
    >
      <PublicShareViewerPage tenantCode={tenantCode} token={token} embed={embed === true} />
    </Suspense>
  )
}

export const Route = createFileRoute('/_public/share/$tenantCode/$token')({
  validateSearch: (search: Record<string, unknown>): PublicShareSearch => {
    const embed = parseEmbedFlag(search.embed)
    return embed ? { embed } : {}
  },
  component: PublicShareRoutePage,
})
