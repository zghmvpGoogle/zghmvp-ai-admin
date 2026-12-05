import { redirect } from '@tanstack/react-router'

import { SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface PlatformRouteContext {
  session: CurrentSessionResponse
}

function throwRouteRedirect(href: string): never {
  redirect({ href, replace: true, throw: true })
  throw new Error(`路由重定向未触发：${href}`)
}

export async function guardPlatformRoute(manager: SessionManager): Promise<PlatformRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (session.password_change_required) {
    throwRouteRedirect(SESSION_ROUTES.changePassword)
  }

  if (session.session_type !== SessionType.platform) {
    throwRouteRedirect(SESSION_ROUTES.landing)
  }

  return { session }
}
