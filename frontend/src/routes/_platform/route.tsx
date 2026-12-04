import { createFileRoute, Outlet } from '@tanstack/react-router'

import { guardPlatformRoute } from '@/lib/platform-route-guard'

export const Route = createFileRoute('/_platform')({
  beforeLoad: async ({ context }) => guardPlatformRoute(context.sessionManager),
  component: Outlet,
})
