import { createFileRoute } from '@tanstack/react-router'

import { ChangePasswordPage } from '@/features/session/components/ChangePasswordPage'
import { guardChangePasswordRoute } from '@/features/session/guards'

function ChangePasswordRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <ChangePasswordPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/change-password')({
  beforeLoad: async ({ context }) => guardChangePasswordRoute(context.sessionManager),
  component: ChangePasswordRoutePage,
})
