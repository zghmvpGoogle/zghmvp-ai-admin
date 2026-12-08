import { createFileRoute } from '@tanstack/react-router'

import { LoginPage } from '@/features/session/components/LoginPage'
import { guardLoginRoute } from '@/features/session/guards'

function LoginRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <LoginPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/login')({
  beforeLoad: async ({ context }) => guardLoginRoute(context.sessionManager),
  component: LoginRoutePage,
})
