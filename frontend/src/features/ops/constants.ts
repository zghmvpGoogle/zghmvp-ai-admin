import {
  ErrorCode,
  type HealthStatusLiteral,
  type OpsAlertSeverityLiteral,
  type OpsHealthComponentRead,
  type OpsHealthComponentReadMetrics,
  type OpsMetricScalar,
} from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export const PLATFORM_OPS_PERMISSIONS = {
  read: 'platform:ops:read',
} as const

export type OpsStatusFilterValue = 'all' | 'abnormal' | 'critical' | 'warning' | 'ok'

export const OPS_STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: 'all', label: '全部状态' },
  { value: 'abnormal', label: '仅异常与关注' },
  { value: 'critical', label: '仅严重异常' },
  { value: 'warning', label: '仅需要关注' },
  { value: 'ok', label: '仅运行正常' },
]

export interface OpsHealthStatusMeta {
  label: string
  shortLabel: string
  dotTone: ProStatusTone
  chipTone: ProChipColor
}

export const OPS_HEALTH_STATUS_META: Readonly<Record<HealthStatusLiteral, OpsHealthStatusMeta>> = {
  ok: {
    label: '运行正常',
    shortLabel: '正常',
    dotTone: 'success',
    chipTone: 'success',
  },
  warning: {
    label: '需要关注',
    shortLabel: '关注',
    dotTone: 'warning',
    chipTone: 'warning',
  },
  critical: {
    label: '严重异常',
    shortLabel: '严重',
    dotTone: 'danger',
    chipTone: 'danger',
  },
}

export const OPS_ALERT_SEVERITY_META: Readonly<
  Record<OpsAlertSeverityLiteral, { label: string; dotTone: ProStatusTone; chipTone: ProChipColor }>
> = {
  warning: {
    label: '需要关注',
    dotTone: 'warning',
    chipTone: 'warning',
  },
  critical: {
    label: '严重告警',
    dotTone: 'danger',
    chipTone: 'danger',
  },
}

export const OPS_CATEGORY_LABELS: Readonly<Record<string, string>> = {
  database: '数据库',
  queue: '任务队列',
  tasks: '异步任务',
  disk: '存储磁盘',
  storage: '存储磁盘',
  backup: '备份与归档',
}

export const OPS_COMPONENT_CATEGORY_BY_KEY: Readonly<Record<string, string>> = {
  platform_db: '数据库',
  tenant_dbs: '数据库',
  worker: '任务队列',
  queue_backlog: '任务队列',
  stalled_jobs: '任务队列',
  platform_task_failed: '异步任务',
  user_task_failed: '异步任务',
  disk_files: '存储磁盘',
  disk_backups: '存储磁盘',
  backup_age: '备份与归档',
  wal_archive: '备份与归档',
}

export const OPS_METRIC_LABELS: Readonly<Record<string, string>> = {
  connected: '数据库连通状态',
  current_revision: '当前迁移版本',
  schema_revision: '登记迁移版本',
  expected_head: '代码目标版本',
  error_type: '异常类型',
  checked_count: '已检测租户库数',
  unreachable_count: '连接失败租户库数',
  maintenance_count: '维护中租户库数',
  behind_head_count: '版本不匹配租户库数',
  ready_behind_head_count: '就绪态版本漂移库数',
  tenant_id: '租户编号',
  tenant_code: '租户编码',
  active_workers: '活跃进程数',
  window_seconds: '心跳统计窗口（秒）',
  todo_count: '待执行作业数',
  oldest_todo_age_seconds: '最老作业等待时长（秒）',
  stalled_doing_count: '疑似卡死作业数',
  threshold_minutes: '卡死判定阈值（分钟）',
  failed_count: '失败次数',
  window_minutes: '统计窗口（分钟）',
  threshold: '告警阈值',
  configured: '已配置独立路径',
  accessible: '目录可访问',
  used_percent: '磁盘已用占比',
  free_gb: '剩余可用空间（GB）',
  total_gb: '总容量（GB）',
  warn_percent: '关注阈值占比',
  critical_percent: '严重阈值占比',
  latest_backup_date: '最近有效备份日期',
  age_hours: '距今时长（小时）',
  max_age_hours: '备份有效上限（小时）',
  archive_mode: 'WAL 归档模式',
  archived_count: '累计归档段数',
  last_archived_age_seconds: '距最近归档时长（秒）',
}

const PERCENT_METRIC_KEYS = new Set(['used_percent', 'warn_percent', 'critical_percent'])
const GB_METRIC_KEYS = new Set(['free_gb', 'total_gb'])
const HOUR_METRIC_KEYS = new Set(['age_hours', 'max_age_hours'])
const SECOND_METRIC_KEYS = new Set(['window_seconds', 'oldest_todo_age_seconds', 'last_archived_age_seconds'])
const MINUTE_METRIC_KEYS = new Set(['threshold_minutes', 'window_minutes'])
const MONOSPACE_METRIC_KEYS = new Set([
  'current_revision',
  'schema_revision',
  'expected_head',
  'tenant_id',
  'tenant_code',
  'error_type',
  'archive_mode',
  'latest_backup_date',
])

export function resolveOpsCategoryLabel(rawCategory: string): string {
  return OPS_CATEGORY_LABELS[rawCategory] ?? rawCategory
}

export function resolveOpsComponentCategoryLabel(componentKey: string): string {
  return OPS_COMPONENT_CATEGORY_BY_KEY[componentKey] ?? '系统组件'
}

export function resolveOpsMetricLabel(metricKey: string): string {
  return OPS_METRIC_LABELS[metricKey] ?? metricKey
}

export function isMonospaceOpsMetricKey(metricKey: string): boolean {
  return MONOSPACE_METRIC_KEYS.has(metricKey)
}

export function formatOpsMetricScalar(metricKey: string, value: OpsMetricScalar | null | undefined): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  if (typeof value === 'number') {
    if (PERCENT_METRIC_KEYS.has(metricKey)) {
      return `${formatNumber(value, { maximumFractionDigits: 1 })}%`
    }
    if (GB_METRIC_KEYS.has(metricKey)) {
      return `${formatNumber(value, { maximumFractionDigits: 2 })} GB`
    }
    if (HOUR_METRIC_KEYS.has(metricKey)) {
      return `${formatNumber(value, { maximumFractionDigits: 2 })} 小时`
    }
    if (SECOND_METRIC_KEYS.has(metricKey)) {
      return `${formatNumber(value, { maximumFractionDigits: 1 })} 秒`
    }
    if (MINUTE_METRIC_KEYS.has(metricKey)) {
      return `${formatNumber(value, { maximumFractionDigits: 1 })} 分钟`
    }
    return formatNumber(value)
  }
  if (metricKey === 'archive_mode') {
    if (value === 'on') {
      return '已开启（on）'
    }
    if (value === 'off') {
      return '未开启（off）'
    }
  }
  return value
}

function readNumberMetric(metrics: OpsHealthComponentReadMetrics | undefined, key: string): number | null {
  const raw = metrics?.[key]
  return typeof raw === 'number' && !Number.isNaN(raw) ? raw : null
}

function readStringMetric(metrics: OpsHealthComponentReadMetrics | undefined, key: string): string | null {
  const raw = metrics?.[key]
  return typeof raw === 'string' && raw.trim() !== '' ? raw : null
}

function readBooleanMetric(metrics: OpsHealthComponentReadMetrics | undefined, key: string): boolean | null {
  const raw = metrics?.[key]
  return typeof raw === 'boolean' ? raw : null
}

export function summarizeComponentKeyMetric(component: OpsHealthComponentRead): string {
  const m = component.metrics
  switch (component.key) {
    case 'platform_db': {
      const rev = readStringMetric(m, 'current_revision')
      const connected = readBooleanMetric(m, 'connected')
      if (connected === false) {
        return '连接失败'
      }
      return rev ? `版本 ${rev}` : '已连接'
    }
    case 'tenant_dbs': {
      const checked = readNumberMetric(m, 'checked_count')
      const behind = readNumberMetric(m, 'behind_head_count')
      const unreachable = readNumberMetric(m, 'unreachable_count')
      if (checked === null) {
        return EMPTY_DISPLAY
      }
      if ((unreachable ?? 0) > 0) {
        return `共 ${formatNumber(checked)} 库 · 失联 ${formatNumber(unreachable)}`
      }
      if ((behind ?? 0) > 0) {
        return `共 ${formatNumber(checked)} 库 · 版本不匹配 ${formatNumber(behind)}`
      }
      return `共 ${formatNumber(checked)} 库 · 版本一致`
    }
    case 'worker': {
      const active = readNumberMetric(m, 'active_workers')
      return active !== null ? `在线 ${formatNumber(active)} 个` : EMPTY_DISPLAY
    }
    case 'queue_backlog': {
      const todo = readNumberMetric(m, 'todo_count')
      return todo !== null ? `待执行 ${formatNumber(todo)} 条` : EMPTY_DISPLAY
    }
    case 'stalled_jobs': {
      const stalled = readNumberMetric(m, 'stalled_doing_count')
      return stalled !== null ? `卡死 ${formatNumber(stalled)} 个` : EMPTY_DISPLAY
    }
    case 'platform_task_failed':
    case 'user_task_failed': {
      const failed = readNumberMetric(m, 'failed_count')
      return failed !== null ? `失败 ${formatNumber(failed)} 条` : EMPTY_DISPLAY
    }
    case 'disk_files':
    case 'disk_backups': {
      if (readBooleanMetric(m, 'configured') === false) {
        return '未配置独立路径'
      }
      if (readBooleanMetric(m, 'accessible') === false) {
        return '目录不可访问'
      }
      const usedPct = readNumberMetric(m, 'used_percent')
      const freeGb = readNumberMetric(m, 'free_gb')
      if (usedPct !== null && freeGb !== null) {
        return `已用 ${formatNumber(usedPct, { maximumFractionDigits: 1 })}% · 剩余 ${formatNumber(freeGb, { maximumFractionDigits: 1 })} GB`
      }
      return EMPTY_DISPLAY
    }
    case 'backup_age': {
      if (readBooleanMetric(m, 'configured') === false) {
        return '未配置备份路径'
      }
      const backupDate = readStringMetric(m, 'latest_backup_date')
      const ageHours = readNumberMetric(m, 'age_hours')
      if (backupDate && ageHours !== null) {
        return `${backupDate}（${formatNumber(ageHours, { maximumFractionDigits: 1 })} 小时前）`
      }
      return '无有效备份'
    }
    case 'wal_archive': {
      const mode = readStringMetric(m, 'archive_mode')
      if (mode && mode !== 'on') {
        return '归档未开启'
      }
      const archived = readNumberMetric(m, 'archived_count')
      const failed = readNumberMetric(m, 'failed_count')
      if (archived !== null) {
        return (failed ?? 0) > 0
          ? `已归档 ${formatNumber(archived)} · 失败 ${formatNumber(failed)}`
          : `已归档 ${formatNumber(archived)} 段`
      }
      return EMPTY_DISPLAY
    }
    default:
      return EMPTY_DISPLAY
  }
}

export function resolveOpsHealthErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return '当前账号缺少查看运维监控的权限，请联系平台超级管理员确认授权。'
    }
    if (error.code === ErrorCode.RATE_LIMITED) {
      return '巡检请求过于频繁，请稍后再试。'
    }
    if (error.response.message.trim() !== '') {
      return error.response.message
    }
  }
  return '获取平台运维健康状态失败，请检查网络连接后重试。'
}
