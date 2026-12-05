import { redirect } from '@tanstack/react-router'

import { SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { resolveDefaultRouteForSession, SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface SessionRouteContext {
  session: CurrentSessionResponse
}

function throwRouteRedirect(href: string): never {
  redirect({ href, replace: true, throw: true })
  throw new Error(`路由重定向未触发：${href}`)
}

export function resolveAuthenticatedRedirectPath(session: CurrentSessionResponse): string {
  if (session.password_change_required) {
    return SESSION_ROUTES.changePassword
  }
  if (session.session_type === SessionType.platform || session.session_type === SessionType.tenant) {
    return resolveDefaultRouteForSession(session)
  }
  return SESSION_ROUTES.landing
}

export async function guardLoginRoute(manager: SessionManager): Promise<void> {
  const session = await manager.initializeSession()
  if (session !== null) {
    throwRouteRedirect(resolveAuthenticatedRedirectPath(session))
  }
}

export async function guardChangePasswordRoute(manager: SessionManager): Promise<SessionRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (!session.password_change_required) {
    throwRouteRedirect(
      session.session_type === SessionType.pending_tenant
        ? SESSION_ROUTES.landing
        : resolveDefaultRouteForSession(session),
    )
  }

  return { session }
}

export async function guardLandingRoute(manager: SessionManager): Promise<SessionRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (session.password_change_required) {
    throwRouteRedirect(SESSION_ROUTES.changePassword)
  }

  if (session.session_type === SessionType.platform || session.session_type === SessionType.tenant) {
    throwRouteRedirect(resolveDefaultRouteForSession(session))
  }

  return { session }
}

export async function guardSelectTenantRoute(manager: SessionManager): Promise<SessionRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (session.password_change_required) {
    throwRouteRedirect(SESSION_ROUTES.changePassword)
  }

  return { session }
}

export async function guardMaintenanceRoute(manager: SessionManager): Promise<SessionRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (session.password_change_required) {
    throwRouteRedirect(SESSION_ROUTES.changePassword)
  }

  return { session }
}

export async function guardTenantRoute(manager: SessionManager): Promise<SessionRouteContext> {
  const session = await manager.initializeSession()

  if (session === null) {
    throwRouteRedirect(SESSION_ROUTES.login)
  }

  if (session.password_change_required) {
    throwRouteRedirect(SESSION_ROUTES.changePassword)
  }

  if (session.session_type !== SessionType.tenant) {
    throwRouteRedirect(SESSION_ROUTES.landing)
  }

  return { session }
}
