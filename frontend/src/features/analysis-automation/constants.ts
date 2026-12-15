import {
  AnalysisScheduleRunStatus,
  AnalysisScheduleStatus,
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  ErrorCode,
  ScheduleRunItemTriggerSource,
  type RenderedReportBlock,
  type ScheduleRunDraftResponseDraftReportSnapshot,
} from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'
import type { ProRadioOption } from '@/components/common/ProRadioGroup'
import type { ProSelectOption } from '@/components/common/ProSelect'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

export const DEFAULT_SCHEDULE_TIMEZONE = 'Asia/Shanghai'

export const SCHEDULE_TARGET_KIND_META: Readonly<
  Record<AnalysisScheduleTargetKind, { label: string; shortLabel: string; tone: ProChipColor; description: string }>
> = {
  [AnalysisScheduleTargetKind.canvas_run]: {
    label: '画布运行',
    shortLabel: '画布运行',
    tone: 'accent',
    description: '按计划或上游数据更新自动执行指定分析画布',
  },
  [AnalysisScheduleTargetKind.derived_refresh]: {
    label: '派生数据集刷新',
    shortLabel: '派生刷新',
    tone: 'success',
    description: '自动重算并刷新受治理的派生数据集最新批次',
  },
  [AnalysisScheduleTargetKind.auto_report]: {
    label: '自动定期报告',
    shortLabel: '定期报告',
    tone: 'warning',
    description: '生成待人工复核的脱敏报告草稿，批准后正式发布不可变快照',
  },
}

export const SCHEDULE_TARGET_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: AnalysisScheduleTargetKind.canvas_run, label: '画布运行（canvas_run）' },
  { value: AnalysisScheduleTargetKind.derived_refresh, label: '派生数据集刷新（derived_refresh）' },
  { value: AnalysisScheduleTargetKind.auto_report, label: '自动定期报告（auto_report）' },
]

export const SCHEDULE_TARGET_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部目标类型' },
  { value: AnalysisScheduleTargetKind.canvas_run, label: '画布运行' },
  { value: AnalysisScheduleTargetKind.derived_refresh, label: '派生数据集刷新' },
  { value: AnalysisScheduleTargetKind.auto_report, label: '自动定期报告' },
]

export const SCHEDULE_STATUS_META: Readonly<Record<AnalysisScheduleStatus, { label: string; tone: ProStatusTone }>> = {
  [AnalysisScheduleStatus.active]: { label: '运行中', tone: 'success' },
  [AnalysisScheduleStatus.paused]: { label: '已暂停', tone: 'warning' },
  [AnalysisScheduleStatus.revoked]: { label: '已撤权停用', tone: 'danger' },
}

export const SCHEDULE_STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部状态' },
  { value: AnalysisScheduleStatus.active, label: '运行中' },
  { value: AnalysisScheduleStatus.paused, label: '已暂停' },
  { value: AnalysisScheduleStatus.revoked, label: '已撤权停用' },
]

export const SCHEDULE_TRIGGER_KIND_LABELS: Readonly<Record<AnalysisScheduleTriggerKind, string>> = {
  [AnalysisScheduleTriggerKind.cron]: '定时计划（Cron）',
  [AnalysisScheduleTriggerKind.on_source_update]: '数据源更新触发',
}

export const SCHEDULE_TRIGGER_KIND_RADIO_OPTIONS: readonly ProRadioOption[] = [
  {
    value: AnalysisScheduleTriggerKind.cron,
    label: '定时计划（Cron）',
    description: '按 5 段标准 Cron 表达式与指定时区定期执行（支持预设与自定义）',
  },
  {
    value: AnalysisScheduleTriggerKind.on_source_update,
    label: '数据源更新触发',
    description: '当上游数据集批次或依赖血缘发生更新时自动入队执行',
  },
]

export interface CronPreset {
  readonly id: string
  readonly label: string
  readonly expr: string
  readonly description: string
}

export const SCHEDULE_CRON_PRESETS: readonly CronPreset[] = [
  { id: 'daily_9', label: '每日 09:00', expr: '0 9 * * *', description: '每天上午 9 点整执行' },
  { id: 'workday_9', label: '工作日 09:00', expr: '0 9 * * 1-5', description: '周一至周五上午 9 点整执行' },
  { id: 'monday_8', label: '每周一 08:00', expr: '0 8 * * 1', description: '每周一上午 8 点整执行' },
  { id: 'monthly_1_8', label: '每月 1 日 08:00', expr: '0 8 1 * *', description: '每月 1 日上午 8 点整执行' },
  { id: 'hourly', label: '每小时整点', expr: '0 * * * *', description: '每小时第 0 分钟执行' },
]

export const SCHEDULE_TIMEZONE_OPTIONS: readonly ProSelectOption[] = [
  { value: 'Asia/Shanghai', label: 'Asia/Shanghai（北京时间 UTC+8）' },
  { value: 'UTC', label: 'UTC（协调世界时）' },
  { value: 'Asia/Hong_Kong', label: 'Asia/Hong_Kong（香港时间）' },
  { value: 'Asia/Singapore', label: 'Asia/Singapore（新加坡时间）' },
  { value: 'Asia/Tokyo', label: 'Asia/Tokyo（东京时间）' },
  { value: 'America/New_York', label: 'America/New_York（美国东部时间）' },
  { value: 'Europe/London', label: 'Europe/London（伦敦时间）' },
]

export const SCHEDULE_RUN_STATUS_META: Readonly<
  Record<AnalysisScheduleRunStatus, { label: string; chipTone: ProChipColor; dotTone: ProStatusTone }>
> = {
  [AnalysisScheduleRunStatus.queued]: { label: '已入队', chipTone: 'default', dotTone: 'muted' },
  [AnalysisScheduleRunStatus.running]: { label: '执行中', chipTone: 'accent', dotTone: 'accent' },
  [AnalysisScheduleRunStatus.succeeded]: { label: '执行成功', chipTone: 'success', dotTone: 'success' },
  [AnalysisScheduleRunStatus.pending_review]: { label: '待人工复核', chipTone: 'warning', dotTone: 'warning' },
  [AnalysisScheduleRunStatus.published]: { label: '已复核发布', chipTone: 'success', dotTone: 'success' },
  [AnalysisScheduleRunStatus.failed]: { label: '执行失败', chipTone: 'danger', dotTone: 'danger' },
  [AnalysisScheduleRunStatus.blocked_revoked]: { label: '撤权阻断', chipTone: 'danger', dotTone: 'danger' },
  [AnalysisScheduleRunStatus.skipped_duplicate]: { label: '幂等跳过', chipTone: 'default', dotTone: 'muted' },
}

export const SCHEDULE_RUN_TRIGGER_SOURCE_LABELS: Readonly<Record<ScheduleRunItemTriggerSource, string>> = {
  [ScheduleRunItemTriggerSource.cron]: '定时计划',
  [ScheduleRunItemTriggerSource.source_update]: '数据更新',
  [ScheduleRunItemTriggerSource.manual]: '手动触发',
}

export const DRAFT_BLOCK_TYPE_LABELS: Readonly<Record<string, string>> = {
  text: '富文本段落',
  canvas_table: '数据表块',
  canvas_chart: '图表块',
  canvas_metric: '关键指标块',
  ai_conclusion: 'AI 结论块',
}

export const DRAFT_CONCLUSION_CATEGORY_LABELS: Readonly<Record<string, string>> = {
  statistical_finding: '统计发现',
  business_hypothesis: '业务假设',
  action_suggestion: '行动建议',
}

export interface ParsedDraftSourceVersion {
  readonly datasetId: string
  readonly datasetName: string
  readonly kind: string
  readonly datasetVersion: number | null
  readonly inputVersion: number | null
}

export interface ParsedDraftBlockSummary {
  readonly blockId: string
  readonly blockType: string
  readonly title: string
  readonly status: string
  readonly rowCount: number | null
  readonly suppressed: boolean
}

export interface ParsedDraftSnapshot {
  readonly reportId: string | null
  readonly reportVersion: number | null
  readonly title: string
  readonly publishNote: string | null
  readonly generatedAt: string | null
  readonly draftSha256: string | null
  readonly sourceVersions: readonly ParsedDraftSourceVersion[]
  readonly blockSummaries: readonly ParsedDraftBlockSummary[]
  readonly frozenBlocks: readonly RenderedReportBlock[]
}

function asRecord(value: unknown): Record<string, unknown> | null {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return null
  }
  return value as Record<string, unknown>
}

function readString(obj: Record<string, unknown>, key: string): string | null {
  const val = obj[key]
  if (typeof val === 'string' && val.trim()) {
    return val.trim()
  }
  return null
}

function readNumber(obj: Record<string, unknown>, key: string): number | null {
  const val = obj[key]
  return typeof val === 'number' && Number.isFinite(val) ? val : null
}

export function parseDraftSnapshot(
  raw: ScheduleRunDraftResponseDraftReportSnapshot | null | undefined,
): ParsedDraftSnapshot {
  const rec = asRecord(raw) ?? {}
  const rawSources = Array.isArray(rec.source_versions) ? rec.source_versions : []
  const sourceVersions: ParsedDraftSourceVersion[] = rawSources
    .map((item, idx) => {
      const s = asRecord(item)
      if (!s) return null
      return {
        datasetId: readString(s, 'dataset_id') ?? `src-${String(idx)}`,
        datasetName: readString(s, 'dataset_name') ?? readString(s, 'name') ?? `来源数据集 ${String(idx + 1)}`,
        kind: readString(s, 'kind') ?? 'dataset',
        datasetVersion: readNumber(s, 'dataset_version') ?? readNumber(s, 'version'),
        inputVersion: readNumber(s, 'input_version'),
      }
    })
    .filter((item): item is ParsedDraftSourceVersion => item !== null)

  const rawSummaries = Array.isArray(rec.block_summaries) ? rec.block_summaries : []
  const blockSummaries: ParsedDraftBlockSummary[] = rawSummaries
    .map((item, idx) => {
      const b = asRecord(item)
      if (!b) return null
      return {
        blockId: readString(b, 'block_id') ?? `block-${String(idx)}`,
        blockType: readString(b, 'block_type') ?? 'text',
        title: readString(b, 'title') ?? `内容块 ${String(idx + 1)}`,
        status: readString(b, 'status') ?? 'ok',
        rowCount: readNumber(b, 'row_count'),
        suppressed: b.suppressed === true,
      }
    })
    .filter((item): item is ParsedDraftBlockSummary => item !== null)

  const rawFrozen = Array.isArray(rec.frozen_blocks) ? rec.frozen_blocks : []
  const frozenBlocks = rawFrozen.filter((item): item is RenderedReportBlock => {
    const b = asRecord(item)
    return b !== null && typeof b.block_id === 'string' && typeof b.block_type === 'string'
  })

  return {
    reportId: readString(rec, 'report_id'),
    reportVersion: readNumber(rec, 'report_version'),
    title: readString(rec, 'title') ?? '自动定期报告草稿',
    publishNote: readString(rec, 'publish_note'),
    generatedAt: readString(rec, 'generated_at'),
    draftSha256: readString(rec, 'draft_sha256'),
    sourceVersions,
    blockSummaries,
    frozenBlocks,
  }
}

export function stripHtmlToPlainText(raw: string | null | undefined): string {
  if (!raw) {
    return ''
  }
  return raw
    .replace(/<\/(p|div|h[1-6]|li|tr|blockquote)>/gi, '\n')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<[^>]+>/g, '')
    .replace(/&nbsp;/g, ' ')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

export function validateCronSyntaxBasic(expr: string): string | null {
  const parts = expr.trim().split(/\s+/).filter(Boolean)
  if (parts.length !== 5) {
    return 'Cron 表达式必须为 5 段标准格式（分 时 日 月 周），例如：0 9 * * 1-5'
  }
  if (parts.join(' ').length > 64) {
    return 'Cron 表达式长度不能超过 64 个字符'
  }
  const tokenPattern = /^[0-9*,/-]+$/
  for (const part of parts) {
    if (!tokenPattern.test(part)) {
      return 'Cron 表达式仅支持数字及 * , - / 符号'
    }
  }
  return null
}

const AUTOMATION_ERROR_MESSAGES: Partial<Record<ErrorCode, string>> = {
  [ErrorCode.PERMISSION_DENIED]: '当前权限或数据访问范围不足，操作已被实时权限门禁拒绝',
  [ErrorCode.OBJECT_VERSION_CONFLICT]: '对象已被他人更新或关联报告版本已变更，请刷新最新状态后重试',
  [ErrorCode.NOT_FOUND]: '目标调度、运行记录或关联分析资产不存在，或当前账号无权访问',
  [ErrorCode.VALIDATION_FAILED]:
    '参数校验未通过：请检查 Cron 表达式、目标资产（含临时 Excel 节点的资产禁止配置调度）与状态约束',
  [ErrorCode.PLAN_LIMIT_EXCEEDED]: '当前租户功能套餐未开通自动化调度或已达数量上限',
  [ErrorCode.ANALYSIS_TIMEOUT]: '调度执行超时，请缩小分析范围或改用异步入队模式后重试',
  [ErrorCode.ANALYSIS_USER_BUSY]: '当前账号并发分析任务较多，请稍后再试',
  [ErrorCode.ANALYSIS_TENANT_BUSY]: '当前工作区并发分析队列繁忙，请稍后再试',
  [ErrorCode.ANALYSIS_LIMIT]: '超出当前租户分析计算资源配额上限',
  [ErrorCode.ANALYSIS_ISOLATION]: '受限隔离策略拦截了本次调度执行，请检查关联画布配置',
  [ErrorCode.RATE_LIMITED]: '操作过于频繁，请稍后重试',
  [ErrorCode.INTERNAL_ERROR]: '服务暂时不可用，请稍后重试',
}

export function isPermissionDeniedApiError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === ErrorCode.PERMISSION_DENIED || error.status === 403)
}

export function isVersionConflictApiError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === ErrorCode.OBJECT_VERSION_CONFLICT || error.status === 409)
}

export function formatAutomationError(error: unknown, fallback = '操作未能完成，请稍后重试'): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    return AUTOMATION_ERROR_MESSAGES[error.code] ?? fallback
  }
  return fallback
}
