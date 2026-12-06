import { TaskStatus } from '@/api/generated/model'
import { TASKS_DEFAULT_PAGE, TASKS_DEFAULT_PAGE_SIZE, TASKS_MAX_PAGE_SIZE } from '@/features/tasks/constants'

export type TasksTab = 'mine' | 'all'

export interface TasksSearchParams {
  tab: TasksTab
  status?: TaskStatus
  kind?: string
  task_id?: string
  page: number
  page_size: number
}

const VALID_STATUSES = new Set<string>(Object.values(TaskStatus))

function parsePositiveInt(raw: unknown, fallback: number, max?: number): number {
  const num =
    typeof raw === 'number'
      ? raw
      : typeof raw === 'string' && raw.trim() !== ''
        ? Number.parseInt(raw.trim(), 10)
        : Number.NaN
  if (!Number.isSafeInteger(num) || num < 1) {
    return fallback
  }
  return max !== undefined ? Math.min(num, max) : num
}

const UUID_PARAM_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function validateTasksSearchParams(raw: Record<string, unknown>): TasksSearchParams {
  const tab: TasksTab = raw.tab === 'all' ? 'all' : 'mine'
  const page = parsePositiveInt(raw.page, TASKS_DEFAULT_PAGE)
  const page_size = parsePositiveInt(raw.page_size, TASKS_DEFAULT_PAGE_SIZE, TASKS_MAX_PAGE_SIZE)

  const result: TasksSearchParams = { tab, page, page_size }
  if (typeof raw.status === 'string' && VALID_STATUSES.has(raw.status)) {
    result.status = raw.status as TaskStatus
  }
  if (typeof raw.kind === 'string' && raw.kind.trim().length > 0) {
    result.kind = raw.kind.trim()
  }
  if (typeof raw.task_id === 'string' && UUID_PARAM_RE.test(raw.task_id.trim())) {
    result.task_id = raw.task_id.trim()
  }
  return result
}
