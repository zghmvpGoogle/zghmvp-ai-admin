import { ErrorCode, type DepartmentTreeNode, type ErrorResponseDetail } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export interface FlatDepartmentNode {
  node: DepartmentTreeNode
  depth: number
  parentId: string | null
  parentName: string | null
  pathNames: readonly string[]
}

export function flattenDepartmentTree(root: DepartmentTreeNode): FlatDepartmentNode[] {
  const list: FlatDepartmentNode[] = []

  const walk = (
    current: DepartmentTreeNode,
    depth: number,
    parentId: string | null,
    parentName: string | null,
    ancestors: readonly string[],
  ) => {
    const pathNames = [...ancestors, current.name]
    list.push({
      node: current,
      depth,
      parentId,
      parentName,
      pathNames,
    })

    for (const child of current.children ?? []) {
      walk(child, depth + 1, current.department_id, current.name, pathNames)
    }
  }

  walk(root, 0, null, null, [])
  return list
}

export function collectSelfAndDescendantIds(root: DepartmentTreeNode, targetDepartmentId: string): Set<string> {
  const blocked = new Set<string>()

  const collectAll = (subtree: DepartmentTreeNode) => {
    blocked.add(subtree.department_id)
    for (const child of subtree.children ?? []) {
      collectAll(child)
    }
  }

  const findTarget = (current: DepartmentTreeNode): boolean => {
    if (current.department_id === targetDepartmentId) {
      collectAll(current)
      return true
    }
    for (const child of current.children ?? []) {
      if (findTarget(child)) {
        return true
      }
    }
    return false
  }

  findTarget(root)
  return blocked
}

export interface DepartmentReferenceSummaryItem {
  key: string
  label: string
  count: number
}

const REFERENCE_LABELS: ReadonlyArray<{ key: string; label: string }> = [
  { key: 'child_departments', label: '直接下级部门' },
  { key: 'primary_employees', label: '主部门员工' },
  { key: 'part_time_employees', label: '兼职员工' },
  { key: 'role_assignments', label: '部门域角色分配' },
  { key: 'deny_rules', label: '成员同域拒绝规则' },
  { key: 'role_scope_departments', label: '角色指定数据范围引用' },
]

export function parseDepartmentReferences(
  detail: ErrorResponseDetail | null | undefined,
): DepartmentReferenceSummaryItem[] {
  const rawRefs: unknown = detail?.references
  if (typeof rawRefs !== 'object' || rawRefs === null) {
    return []
  }
  const refs = rawRefs as Record<string, unknown>
  const items: DepartmentReferenceSummaryItem[] = []

  for (const spec of REFERENCE_LABELS) {
    const rawVal = refs[spec.key]
    if (typeof rawVal === 'number' && rawVal > 0) {
      items.push({
        key: spec.key,
        label: spec.label,
        count: rawVal,
      })
    }
  }

  return items
}

export function formatDepartmentReferencesMessage(items: readonly DepartmentReferenceSummaryItem[]): string {
  if (items.length === 0) {
    return '该部门仍存在关联业务数据，无法直接删除，请先转移或清理关联数据。'
  }
  const parts = items.map((item) => `${item.label} ${formatNumber(item.count)} 项`)
  return `该部门仍被以下数据引用，无法删除：${parts.join('、')}。`
}

export function resolveDepartmentActionError(error: unknown): {
  message: string
  shouldRefreshTree: boolean
  inUseReferences?: DepartmentReferenceSummaryItem[]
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
          message: '部门数据已被其他管理员修改，已为您刷新最新部门树，请核对后重试',
          shouldRefreshTree: true,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: '目标部门不存在或已被删除，已刷新部门树',
          shouldRefreshTree: true,
        }
      case ErrorCode.OBJECT_IN_USE: {
        const refs = parseDepartmentReferences(error.detail)
        return {
          message: formatDepartmentReferencesMessage(refs),
          shouldRefreshTree: false,
          inUseReferences: refs,
        }
      }
      case ErrorCode.PERMISSION_DENIED:
        return {
          message: '当前账号在目标部门域缺少执行该操作的权限',
          shouldRefreshTree: false,
        }
      default:
        return {
          message: error.response.message || '部门操作未能完成，请稍后重试',
          shouldRefreshTree: false,
        }
    }
  }
  return {
    message: '网络连接异常，部门操作失败，请检查网络后重试',
    shouldRefreshTree: false,
  }
}
