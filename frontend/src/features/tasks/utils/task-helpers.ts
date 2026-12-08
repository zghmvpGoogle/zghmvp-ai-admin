import { ErrorCode, TaskStatus, type TaskItem } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export function isTaskActive(status: TaskStatus): boolean {
  return status === TaskStatus.queued || status === TaskStatus.running
}

export function parseContentDispositionFileName(headerValue: string | null): string | null {
  if (!headerValue) {
    return null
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
  return plainMatch?.[1]?.trim() ?? null
}

export function triggerBrowserBlobDownload(blob: Blob, fileName: string): void {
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

export function formatTaskProgressSummary(task: TaskItem): {
  value: number
  isIndeterminate: boolean
  labelText: string
  ariaValueText: string
} {
  const { done, total, percent } = task.progress
  if (percent !== null && percent !== undefined) {
    const clamped = Math.max(0, Math.min(100, percent))
    const detail =
      total !== null && total !== undefined && total > 0
        ? `${String(clamped)}%（${formatNumber(done)} / ${formatNumber(total)}）`
        : `${String(clamped)}%`
    return {
      value: clamped,
      isIndeterminate: false,
      labelText: detail,
      ariaValueText: `已完成 ${detail}`,
    }
  }
  if (task.status === TaskStatus.succeeded) {
    return { value: 100, isIndeterminate: false, labelText: '100%', ariaValueText: '已完成 100%' }
  }
  if (task.status === TaskStatus.queued) {
    return { value: 0, isIndeterminate: false, labelText: '排队中', ariaValueText: '排队中，等待执行' }
  }
  if (task.status === TaskStatus.failed) {
    return { value: 0, isIndeterminate: false, labelText: '已失败', ariaValueText: '任务执行失败' }
  }
  return { value: 0, isIndeterminate: true, labelText: '执行中…', ariaValueText: '任务执行中' }
}

export function resolveTaskActionError(error: unknown): string | null {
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
      case ErrorCode.TASK_NOT_RETRYABLE: {
        const reason = error.detail && typeof error.detail.reason === 'string' ? error.detail.reason : null
        if (reason === 'not_failed') {
          return '任务状态已变更，仅失败状态的任务允许手动重试，已刷新列表'
        }
        return '该任务失败原因不可手动重试，请修正前置条件后重新发起'
      }
      case ErrorCode.EXPORT_STALE:
        return '导出文件已过期或权限已变化，请重新发起导出'
      case ErrorCode.EXPORT_NOT_READY:
        return '导出文件尚未准备就绪，请稍后再试'
      case ErrorCode.TENANT_STATE_CONFLICT:
        return '租户当前状态不允许续跑，已刷新任务列表'
      case ErrorCode.NOT_FOUND:
        return '目标任务或产物不存在，已刷新列表'
      case ErrorCode.PERMISSION_DENIED:
        return '您当前无权执行此操作'
      default:
        return '任务操作失败，请稍后重试'
    }
  }
  return '网络异常，请稍后重试'
}
