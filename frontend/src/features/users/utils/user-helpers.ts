import { ErrorCode, type FilterDepartmentNode } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

export interface FlatFilterDepartmentOption {
  department_id: string
  name: string
  selectable: boolean
  depth: number
}

export function flattenFilterDepartments(nodes: readonly FilterDepartmentNode[]): FlatFilterDepartmentOption[] {
  const result: FlatFilterDepartmentOption[] = []

  const walk = (items: readonly FilterDepartmentNode[], depth: number) => {
    for (const node of items) {
      result.push({
        department_id: node.department_id,
        name: node.name,
        selectable: node.selectable,
        depth,
      })
      if (node.children && node.children.length > 0) {
        walk(node.children, depth + 1)
      }
    }
  }

  walk(nodes, 0)
  return result
}

export function resolveEmployeeActionError(
  error: unknown,
  options?: { isSelfDisable?: boolean },
): {
  message: string
  shouldRefreshList: boolean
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
      case ErrorCode.PLAN_LIMIT_EXCEEDED:
        return {
          message: '当前租户正式成员数量已达功能套餐上限，请联系平台管理员升级套餐后再试',
          shouldRefreshList: false,
        }
      case ErrorCode.LAST_TENANT_ADMIN:
        return {
          message: '不能移除、停用或调岗回收本租户最后一名有效租户管理员',
          shouldRefreshList: false,
        }
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return {
          message: '该员工资料已被其他管理员修改，已为您刷新列表，请核对后重试',
          shouldRefreshList: true,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: '目标员工或关联账号不存在，已为您刷新列表',
          shouldRefreshList: true,
        }
      case ErrorCode.PERMISSION_DENIED:
        return {
          message: options?.isSelfDisable
            ? '不能停用本人在当前租户的成员关系'
            : '当前账号在目标部门域缺少执行该操作的权限，或缺少手机号明文修改权限',
          shouldRefreshList: false,
        }
      default:
        return {
          message: error.response.message || '员工操作未能完成，请稍后重试',
          shouldRefreshList: false,
        }
    }
  }
  return {
    message: '网络连接异常，员工操作失败，请检查网络后重试',
    shouldRefreshList: false,
  }
}
