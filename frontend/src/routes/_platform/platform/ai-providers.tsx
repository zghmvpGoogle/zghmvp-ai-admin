import { createFileRoute } from '@tanstack/react-router'

import { PlatformAiProvidersPage } from '@/features/ai/components/PlatformAiProvidersPage'

function PlatformAiProvidersRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <PlatformAiProvidersPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/ai-providers')({
  component: PlatformAiProvidersRoutePage,
})
