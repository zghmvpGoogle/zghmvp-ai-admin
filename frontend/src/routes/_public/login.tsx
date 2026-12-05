import { createFileRoute } from '@tanstack/react-router'

import { guardLoginRoute, LoginPage } from '@/features/session'

function LoginRoutePage() {
  const { sessionManager } = Route.useRouteContext()
  return <LoginPage sessionManager={sessionManager} />
}

export const Route = createFileRoute('/_public/login')({
  beforeLoad: async ({ context }) => guardLoginRoute(context.sessionManager),
  component: LoginRoutePage,
})
