import { ErrorCode } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

const ERROR_CODE_MESSAGES: Partial<Record<ErrorCode, string>> = {
  [ErrorCode.OBJECT_VERSION_CONFLICT]: '对象已被他人更新（版本冲突），请刷新最新数据后重试',
  [ErrorCode.OBJECT_IN_USE]: '当前对象仍被下游画布、子流程或报告引用，无法删除',
  [ErrorCode.PERMISSION_DENIED]: '当前权限不足或数据访问范围已变更，操作被拒绝',
  [ErrorCode.NOT_FOUND]: '目标对象不存在或当前账号无权访问',
  [ErrorCode.VALIDATION_FAILED]: '提交的参数不符合规范校验，请检查必填字段与格式',
  [ErrorCode.ANALYSIS_TIMEOUT]: '分析计算超时，请缩小筛选范围后重试',
  [ErrorCode.ANALYSIS_CANCELLED]: '本次分析计算已取消',
  [ErrorCode.ANALYSIS_LIMIT]: '超出当前租户分析计算资源配额上限',
  [ErrorCode.ANALYSIS_USER_BUSY]: '当前账号并发分析任务较多，请稍后再试',
  [ErrorCode.ANALYSIS_TENANT_BUSY]: '当前工作区并发分析队列繁忙，请稍后再试',
  [ErrorCode.ANALYSIS_ISOLATION]: '无法建立分析隔离执行环境，请联系管理员检查运行环境',
  [ErrorCode.PLAN_LIMIT_EXCEEDED]: '已达当前功能套餐配额上限，请联系管理员',
  [ErrorCode.RATE_LIMITED]: '请求过于频繁，请稍后重试',
  [ErrorCode.INTERNAL_ERROR]: '服务暂时不可用，请稍后重试',
}

export function isVersionConflictError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === ErrorCode.OBJECT_VERSION_CONFLICT || error.status === 409)
}

export function isPermissionDeniedError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === ErrorCode.PERMISSION_DENIED || error.status === 403)
}

export function formatDeliverableError(error: unknown, fallback = '操作失败，请稍后重试'): string {
  if (isGloballyHandledClientError(error)) {
    return '会话状态已变更，请刷新后重试'
  }
  if (error instanceof ApiError) {
    return ERROR_CODE_MESSAGES[error.code] ?? fallback
  }
  return fallback
}
