import { createFileRoute } from '@tanstack/react-router'

import { MessagesPage } from '@/features/notifications'

function PlatformMessagesRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <MessagesPage workspace="platform" sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_platform/platform/messages')({
  component: PlatformMessagesRoutePage,
})
