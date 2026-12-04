import type { ReactNode } from 'react'

import { useSessionStore } from '@/stores/session-store'

export interface CanProps {
  /** 所需稳定权限码（绝不写死角色名判断） */
  permission: string
  /** 未持有该权限码时的替代内容，默认不渲染 */
  fallback?: ReactNode
  children: ReactNode
}

export function hasPermission(permissions: readonly string[] | undefined, permission: string): boolean {
  if (!permission || !permissions) {
    return false
  }
  return permissions.includes(permission)
}

export function Can({ permission, fallback = null, children }: CanProps) {
  const permissions = useSessionStore((state) => state.session?.permissions)
  return hasPermission(permissions, permission) ? <>{children}</> : <>{fallback}</>
}
