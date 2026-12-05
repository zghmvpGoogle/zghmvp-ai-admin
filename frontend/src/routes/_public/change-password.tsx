import { createFileRoute } from '@tanstack/react-router'

import { ChangePasswordPage, guardChangePasswordRoute } from '@/features/session'

function ChangePasswordRoutePage() {
  const { session, sessionManager } = Route.useRouteContext()
  return <ChangePasswordPage session={session} sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/change-password')({
  beforeLoad: async ({ context }) => guardChangePasswordRoute(context.sessionManager),
  component: ChangePasswordRoutePage,
})
