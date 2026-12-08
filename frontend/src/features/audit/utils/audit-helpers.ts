import { ErrorCode, type PlatformAuditLogItem, type TenantAuditEventItem } from '@/api/generated/model'
import { PLATFORM_ACTOR_TYPE_LABELS, TENANT_ACTOR_TYPE_LABELS } from '@/features/audit/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export function formatPlatformAuditActor(item: PlatformAuditLogItem): { primary: string; secondary: string | null } {
  if (item.actor) {
    return {
      primary: item.actor.display_name,
      secondary: item.actor.username,
    }
  }
  return {
    primary: item.actor_description?.trim() || PLATFORM_ACTOR_TYPE_LABELS[item.actor_type],
    secondary: PLATFORM_ACTOR_TYPE_LABELS[item.actor_type],
  }
}

export function formatTenantAuditActor(item: TenantAuditEventItem): { primary: string; secondary: string | null } {
  if (item.actor) {
    const primary = item.actor.display_name || item.actor.username || TENANT_ACTOR_TYPE_LABELS[item.actor_type]
    const parts: string[] = []
    if (item.actor.employee_no) {
      parts.push(item.actor.employee_no)
    }
    if (item.actor.username) {
      parts.push(item.actor.username)
    }
    return {
      primary,
      secondary: parts.length > 0 ? parts.join(' · ') : null,
    }
  }
  return {
    primary: item.actor_description?.trim() || TENANT_ACTOR_TYPE_LABELS[item.actor_type],
    secondary: TENANT_ACTOR_TYPE_LABELS[item.actor_type],
  }
}

export function resolveAuditQueryError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.VALIDATION_FAILED) {
      const fields = error.detail?.fields
      if (Array.isArray(fields)) {
        for (const item of fields) {
          if (
            typeof item === 'object' &&
            item !== null &&
            'code' in item &&
            (item as { code?: unknown }).code === 'audit_range_too_wide'
          ) {
            return '查询时间跨度不能超过 366 天，请缩小时间范围'
          }
        }
      }
      return '查询参数校验未通过，请检查时间范围与筛选条件'
    }
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return '您当前无权查看审计日志'
    }
  }
  return '加载审计日志失败，请重试'
}

export function resolveAuditExportError(error: unknown): string | null {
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
      case ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED: {
        const rowCount =
          error.detail && typeof error.detail.row_count === 'number' ? formatNumber(error.detail.row_count) : null
        const limit = error.detail && typeof error.detail.limit === 'number' ? formatNumber(error.detail.limit) : null
        if (rowCount !== null && limit !== null) {
          return `当前筛选命中 ${rowCount} 条审计记录，超过单次导出上限（${limit} 条），请缩小时间或筛选范围后重试`
        }
        return '导出记录数超过上限，请缩小时间或筛选范围后重试'
      }
      case ErrorCode.VALIDATION_FAILED:
        return '查询时间范围或筛选参数无效，请调整后重新导出'
      case ErrorCode.PERMISSION_DENIED:
        return '您当前无权导出审计日志'
      default:
        return '审计日志导出失败，请稍后重试'
    }
  }
  return '网络异常，审计日志导出失败，请重试'
}

export function parseAuditExportFileName(headerValue: string | null, fallback: string): string {
  if (!headerValue) {
    return fallback
  }
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim())
    } catch {
      return utf8Match[1].trim()
    }
  }
  const plainMatch = /filename="?([^";]+)"?/i.exec(headerValue)
  return plainMatch?.[1]?.trim() || fallback
}

export function triggerAuditFileDownload(blob: Blob, fileName: string): void {
  if (typeof URL.createObjectURL !== 'function' || typeof document === 'undefined') {
    return
  }
  const objectUrl = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = objectUrl
    anchor.download = fileName
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
  } finally {
    setTimeout(() => {
      URL.revokeObjectURL(objectUrl)
    }, 0)
  }
}
