import { createFileRoute } from '@tanstack/react-router'

import { PlatformOpsHealthPage } from '@/features/ops/components/PlatformOpsHealthPage'

function PlatformOpsHealthRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <PlatformOpsHealthPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/ops')({
  component: PlatformOpsHealthRoutePage,
})
