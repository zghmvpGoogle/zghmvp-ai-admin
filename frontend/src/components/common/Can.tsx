import type { ReactNode } from 'react'
import { useStore } from 'zustand'

import type { SessionManager } from '@/lib/session-manager'
import { sessionStore } from '@/stores/session-store'

export interface CanProps {
  /** 所需稳定权限码（绝不写死角色名判断） */
  permission: string
  /** 未持有该权限码时的替代内容，默认不渲染 */
  fallback?: ReactNode
  /** 可选自定义会话管理器（默认读取全局会话 Store） */
  sessionManager?: SessionManager
  children: ReactNode
}

export function hasPermission(permissions: readonly string[] | undefined, permission: string): boolean {
  if (!permission || !permissions) {
    return false
  }
  return permissions.includes(permission)
}

export function Can({ permission, fallback = null, sessionManager, children }: CanProps) {
  const store = sessionManager?.store ?? sessionStore
  const permissions = useStore(store, (state) => state.session?.permissions)
  return hasPermission(permissions, permission) ? <>{children}</> : <>{fallback}</>
}
