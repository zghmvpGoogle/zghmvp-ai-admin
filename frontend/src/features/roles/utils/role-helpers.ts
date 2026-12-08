import { ErrorCode, type ErrorResponseDetail, type RoleListItem } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

/**
 * 计算编辑角色时禁止选为上级角色的集合（包含自身及全部直接/间接下级角色，防止继承成环）。
 */
export function collectSelfAndDescendantRoleIds(
  roles: readonly RoleListItem[],
  targetRoleId: string | null,
): Set<string> {
  const blocked = new Set<string>()
  if (!targetRoleId) {
    return blocked
  }

  const childrenMap = new Map<string, string[]>()
  for (const role of roles) {
    const parentId = role.parent_role?.role_id
    if (parentId) {
      const siblings = childrenMap.get(parentId)
      if (siblings) {
        siblings.push(role.role_id)
      } else {
        childrenMap.set(parentId, [role.role_id])
      }
    }
  }

  const stack = [targetRoleId]
  while (stack.length > 0) {
    const current = stack.pop()
    if (!current || blocked.has(current)) {
      continue
    }
    blocked.add(current)
    for (const childId of childrenMap.get(current) ?? []) {
      if (!blocked.has(childId)) {
        stack.push(childId)
      }
    }
  }

  return blocked
}

export interface RoleReferenceSummaryItem {
  key: 'role_assignments' | 'child_roles'
  label: string
  count: number
}

export function parseRoleReferences(detail: ErrorResponseDetail | null | undefined): RoleReferenceSummaryItem[] {
  const rawRefs: unknown = detail?.references
  if (typeof rawRefs !== 'object' || rawRefs === null) {
    return []
  }
  const refs = rawRefs as Record<string, unknown>
  const items: RoleReferenceSummaryItem[] = []

  if (typeof refs.role_assignments === 'number' && refs.role_assignments > 0) {
    items.push({ key: 'role_assignments', label: '已分配成员记录', count: refs.role_assignments })
  }
  if (typeof refs.child_roles === 'number' && refs.child_roles > 0) {
    items.push({ key: 'child_roles', label: '继承该角色的下级角色', count: refs.child_roles })
  }
  return items
}

export function resolveRoleActionError(error: unknown): {
  message: string
  shouldRefreshList: boolean
  inUseReferences?: RoleReferenceSummaryItem[]
} | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
        return null
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return {
          message: '角色配置已被其他管理员更新，已为您刷新最新角色列表，请重新打开核对',
          shouldRefreshList: true,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: '目标角色不存在或已被删除，已刷新列表',
          shouldRefreshList: true,
        }
      case ErrorCode.OBJECT_IN_USE: {
        const refs = parseRoleReferences(error.detail)
        const refSummary =
          refs.length > 0
            ? `该角色仍存在关联引用：${refs.map((r) => `${r.label} ${formatNumber(r.count)} 项`).join('、')}，无法直接删除。`
            : '该角色仍存在成员分配或下级继承引用，无法直接删除。'
        return {
          message: refSummary,
          shouldRefreshList: false,
          inUseReferences: refs,
        }
      }
      case ErrorCode.PERMISSION_DENIED:
        return {
          message: '无权限执行该角色操作，或所选权限码超出当前租户套餐上限',
          shouldRefreshList: false,
        }
      case ErrorCode.GRANT_EXCEEDS_OPERATOR: {
        const permCode = typeof error.detail?.permission_code === 'string' ? error.detail.permission_code : null
        return {
          message: permCode
            ? `超出您本人的授权范围：权限「${permCode}」`
            : error.response.message || '超出您本人的授权范围',
          shouldRefreshList: false,
        }
      }
      case ErrorCode.SOD_CONFLICT: {
        const codes = Array.isArray(error.detail?.permission_codes)
          ? (error.detail.permission_codes as unknown[]).filter((c): c is string => typeof c === 'string')
          : []
        return {
          message:
            codes.length > 0
              ? `违反职责分离规则（互斥权限：${codes.join(' × ')}）`
              : error.response.message || '违反职责分离规则',
          shouldRefreshList: false,
        }
      }
      default:
        return {
          message: error.response.message || '角色操作未能完成，请稍后重试',
          shouldRefreshList: false,
        }
    }
  }
  return {
    message: '网络连接异常，角色操作失败，请检查网络后重试',
    shouldRefreshList: false,
  }
}

export function resolveRoleAssignmentError(error: unknown): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
        return null
      case ErrorCode.APPROVAL_REQUIRED:
        return '授予租户管理员需走高危审批'
      case ErrorCode.LAST_TENANT_ADMIN:
        return '不能移除或撤销本租户最后一名有效租户管理员'
      case ErrorCode.PERMISSION_DENIED:
        return '无权限在该部门域分配或撤销此角色'
      case ErrorCode.GRANT_EXCEEDS_OPERATOR: {
        const permCode = typeof error.detail?.permission_code === 'string' ? error.detail.permission_code : null
        return permCode ? `超出您本人的授权范围：权限「${permCode}」` : error.response.message || '超出您本人的授权范围'
      }
      case ErrorCode.SOD_CONFLICT: {
        const codes = Array.isArray(error.detail?.permission_codes)
          ? (error.detail.permission_codes as unknown[]).filter((c): c is string => typeof c === 'string')
          : []
        return codes.length > 0
          ? `违反职责分离规则（互斥权限：${codes.join(' × ')}）`
          : error.response.message || '违反职责分离规则'
      }
      case ErrorCode.NOT_FOUND:
        return '目标员工、角色或部门不存在，请刷新后重试'
      default:
        return error.response.message || '角色分配操作失败，请稍后重试'
    }
  }
  return '网络连接异常，角色分配操作失败，请重试'
}
