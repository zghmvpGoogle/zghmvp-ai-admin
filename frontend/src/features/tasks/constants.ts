import { TaskStatus } from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'

export const TASK_PERMISSIONS = {
  tenantReadAll: 'task:item:read',
  platformReadAll: 'platform:task:read',
} as const

export const TASKS_DEFAULT_PAGE = 1
export const TASKS_DEFAULT_PAGE_SIZE = 20
export const TASKS_MAX_PAGE_SIZE = 100
export const TASKS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const TASK_INDICATOR_PREVIEW_LIMIT = 5
export const TASK_INDICATOR_FETCH_SIZE = 20

export type TasksWorkspace = 'platform' | 'tenant'

export interface TaskStatusMeta {
  readonly label: string
  readonly dotTone: ProStatusTone
  readonly chipTone: ProChipColor
}

export const TASK_STATUS_META: Readonly<Record<TaskStatus, TaskStatusMeta>> = {
  [TaskStatus.queued]: {
    label: '排队中',
    dotTone: 'muted',
    chipTone: 'default',
  },
  [TaskStatus.running]: {
    label: '执行中',
    dotTone: 'accent',
    chipTone: 'accent',
  },
  [TaskStatus.succeeded]: {
    label: '已完成',
    dotTone: 'success',
    chipTone: 'success',
  },
  [TaskStatus.failed]: {
    label: '失败',
    dotTone: 'danger',
    chipTone: 'danger',
  },
}

export const TASK_KIND_OPTIONS: Readonly<Record<TasksWorkspace, ReadonlyArray<{ value: string; label: string }>>> = {
  tenant: [
    { value: 'exports.generate', label: '数据导出' },
    { value: 'assessments.export_results', label: '考核结果导出' },
    { value: 'announcements.publish', label: '发布公告' },
  ],
  platform: [
    { value: 'tenants.provision', label: '租户开通' },
    { value: 'announcements.platform_publish', label: '发布平台公告' },
  ],
}
