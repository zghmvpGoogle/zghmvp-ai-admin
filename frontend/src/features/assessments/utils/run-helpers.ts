import { AssessmentRunBatchStatus, ErrorCode, type AssessmentRunBatchItem } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { ASSESSMENT_RUN_STATUS_META } from '@/features/assessments/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export function isAssessmentRunActive(status: AssessmentRunBatchStatus): boolean {
  return ASSESSMENT_RUN_STATUS_META[status].isActive
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || Number.isNaN(ms)) {
    return EMPTY_DISPLAY
  }
  if (ms < 1000) {
    return `${formatNumber(Math.round(ms))} ms`
  }
  const seconds = ms / 1000
  if (seconds < 60) {
    return `${formatNumber(seconds, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} s`
  }
  const minutes = Math.floor(seconds / 60)
  const remainSeconds = Math.round(seconds % 60)
  return `${formatNumber(minutes)} 分 ${formatNumber(remainSeconds)} 秒`
}

export function computeRunProgressPercent(
  item: Pick<AssessmentRunBatchItem, 'status' | 'progress_current' | 'progress_total'>,
): number {
  if (item.status === AssessmentRunBatchStatus.succeeded) {
    return 100
  }
  const current = item.progress_current ?? 0
  const total = item.progress_total && item.progress_total > 0 ? item.progress_total : 4
  const ratio = Math.min(1, Math.max(0, current / total))
  return Math.round(ratio * 100)
}

export interface ResolvedLaunchRunError {
  title: string
  description: string
  reason?: string
}

export function resolveLaunchRunError(error: unknown): ResolvedLaunchRunError | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (!(error instanceof ApiError)) {
    return {
      title: '发起计算失败',
      description: '网络连接异常，未能发起月度计算，请检查网络后重试。',
    }
  }

  switch (error.code) {
    case ErrorCode.AUTH_REQUIRED:
    case ErrorCode.AUTH_TOKEN_EXPIRED:
    case ErrorCode.AUTH_SESSION_REVOKED:
    case ErrorCode.AUTH_SESSION_STALE:
    case ErrorCode.PASSWORD_CHANGE_REQUIRED:
    case ErrorCode.TENANT_SELECTION_REQUIRED:
    case ErrorCode.TENANT_UNAVAILABLE:
    case ErrorCode.TENANT_MAINTENANCE:
    case ErrorCode.SYSTEM_MAINTENANCE:
    case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
      return null
    case ErrorCode.ASSESSMENT_STATE_CONFLICT: {
      const detail = error.detail && typeof error.detail === 'object' ? error.detail : null
      const reason = detail && typeof detail.reason === 'string' ? detail.reason : undefined
      const month = detail && typeof detail.assessment_month === 'string' ? detail.assessment_month : null
      if (reason === 'no_published_formula') {
        return {
          reason,
          title: '该月份尚无可用已发布公式',
          description: month
            ? `考核月份 ${month} 尚未命中任何生效月份 ≤ ${month} 的已发布公式版本。请先在考核方案详情中发布公式后再发起计算。`
            : '当前考核月份尚无已发布公式版本，请先在考核方案详情中发布适用公式后再发起计算。',
        }
      }
      if (reason === 'fetch_config_not_configured') {
        return {
          reason,
          title: '方案尚未完成取数配置',
          description:
            '该考核方案尚未配置只读业务数据源与取数 SQL，请先前往考核方案详情的「取数配置」页签保存配置后再发起计算。',
        }
      }
      if (reason === 'run_already_in_progress') {
        return {
          reason,
          title: '同月计算批次正在执行中',
          description: month
            ? `该方案 ${month} 月已有正在排队或执行中的计算批次，请等待当前批次完成后再重新发起。`
            : '该方案同月已有正在执行的计算批次，请等待当前批次完成后再重新发起。',
        }
      }
      if (reason === 'scheme_archived') {
        return {
          reason,
          title: '考核方案已归档',
          description: '已归档的考核方案不允许发起新的月度计算，请先恢复启用该方案。',
        }
      }
      if (reason === 'data_source_disabled') {
        return {
          reason,
          title: '业务数据源已停用',
          description:
            '该方案绑定的只读业务数据源已被停用，请先在「数据分析 → 数据源」中启用，或在「取数配置」中更换数据源。',
        }
      }
      if (reason === 'data_source_not_found') {
        return {
          reason,
          title: '业务数据源已不存在',
          description:
            '该方案取数配置关联的业务数据源已被删除，请前往考核方案详情的「取数配置」页签重新选择数据源并保存。',
        }
      }
      return {
        reason,
        title: '当前状态无法发起月度计算',
        description: error.message || '请刷新方案配置、公式发布状态与运行中批次后重试。',
      }
    }
    case ErrorCode.PERMISSION_DENIED:
      return {
        title: '无权发起月度计算',
        description: '当前账号缺少发起月度考核计算的权限，或当前排障/服务会话不允许发起正式计算。',
      }
    case ErrorCode.NOT_FOUND:
      return {
        title: '考核方案不存在或无访问权限',
        description: '目标考核方案不存在，或当前账号未被授予该方案的访问权限，请刷新方案列表后重试。',
      }
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return {
        title: '当前套餐未开通月度计算功能',
        description: '当前租户功能套餐不包含月度考核计算权限，请联系平台管理员升级套餐。',
      }
    case ErrorCode.VALIDATION_FAILED: {
      const parsed = parseValidationDetail(error)
      return {
        title: '参数校验未通过',
        description: parsed.items[0]?.message ?? '请核对所选考核方案与计算月份（YYYY-MM）后重试。',
      }
    }
    default:
      return {
        title: '发起月度计算失败',
        description: error.message || '提交月度计算任务时发生异常，请稍后重试。',
      }
  }
}

export function resolveRunPageError(error: unknown, fallback = '加载计算批次失败，请稍后重试'): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return '无权查看月度计算批次，请联系租户管理员确认是否已授予「发起月度考核计算与查看批次」权限。'
    }
    if (error.code === ErrorCode.NOT_FOUND) {
      return '目标计算批次不存在，或当前账号无权查看所属考核方案。'
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return '当前租户功能套餐未开通月度计算功能，请联系平台管理员调整套餐。'
    }
  }
  return fallback
}

export function resolveResultsPageError(error: unknown, fallback = '加载考核结果失败，请稍后重试'): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return '无权查看考核结果，请联系租户管理员确认是否已授予「查看考核结果与下钻明细」权限。'
    }
    if (error.code === ErrorCode.NOT_FOUND) {
      return '目标考核结果不存在，或当前账号无权查看所属数据范围。'
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return '当前租户功能套餐未开通考核结果查看功能，请联系平台管理员调整套餐。'
    }
  }
  return fallback
}

export function resolveDashboardPageError(error: unknown, fallback = '加载考核看板失败，请稍后重试'): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return '无权查看考核看板，请联系租户管理员确认是否已授予「查看考核看板」权限。'
    }
    if (error.code === ErrorCode.NOT_FOUND) {
      return '目标考核看板数据不存在，或当前账号无权查看所属数据范围。'
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return '当前租户功能套餐未开通考核看板功能，请联系平台管理员调整套餐。'
    }
  }
  return fallback
}
