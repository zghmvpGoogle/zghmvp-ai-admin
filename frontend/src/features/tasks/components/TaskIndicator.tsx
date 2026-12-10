import { Badge, Button, Popover, ProgressBar } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowRight, ListChecks } from 'lucide-react'
import { useState } from 'react'

import { TaskStatus, type TaskItem } from '@/api/generated/model'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { useAnnouncementGateState } from '@/features/notifications/hooks'
import {
  TASK_INDICATOR_FETCH_SIZE,
  TASK_INDICATOR_PREVIEW_LIMIT,
  TASK_STATUS_META,
  type TasksWorkspace,
} from '@/features/tasks/constants'
import { useMyTasksQuery, useTaskCenterSseSync } from '@/features/tasks/hooks'
import { formatTaskProgressSummary, isTaskActive } from '@/features/tasks/utils/task-helpers'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TaskIndicatorProps {
  workspace: TasksWorkspace
  sessionManager?: SessionManager
}

function resolveProgressBarColor(status: TaskStatus): 'accent' | 'success' | 'danger' | 'default' {
  switch (status) {
    case TaskStatus.running:
      return 'accent'
    case TaskStatus.succeeded:
      return 'success'
    case TaskStatus.failed:
      return 'danger'
    case TaskStatus.queued:
      return 'default'
  }
}

export function TaskIndicator({ workspace, sessionManager = defaultSessionManager }: TaskIndicatorProps) {
  const router = useRouter()
  const [isOpen, setIsOpen] = useState(false)
  const announcementGateOpen = useAnnouncementGateState(sessionManager) === 'open'

  useTaskCenterSseSync(sessionManager, announcementGateOpen)

  const tasksQuery = useMyTasksQuery({ page: 1, page_size: TASK_INDICATOR_FETCH_SIZE }, sessionManager, {
    enabled: announcementGateOpen,
  })
  const items: readonly TaskItem[] = tasksQuery.data?.status === 200 ? tasksQuery.data.data.items : []
  const activeCount = items.filter((item) => isTaskActive(item.status)).length
  const recentItems = items.slice(0, TASK_INDICATOR_PREVIEW_LIMIT)
  const targetPath = workspace === 'platform' ? '/platform/tasks' : '/tasks'

  const triggerAriaLabel = activeCount > 0 ? `后台任务，当前有 ${formatNumber(activeCount)} 个进行中` : '后台任务中心'

  return (
    <Popover isOpen={isOpen} onOpenChange={setIsOpen}>
      <Badge.Anchor>
        <Button
          size="sm"
          variant="ghost"
          aria-label={triggerAriaLabel}
          data-testid="task-indicator-trigger"
          className="min-w-8 gap-1.5 px-1.5 sm:px-2.5"
        >
          <ListChecks className="size-4" aria-hidden="true" />
          <span className="hidden lg:inline">任务</span>
        </Button>
        {activeCount > 0 ? (
          <Badge
            color="accent"
            size="sm"
            data-testid="task-indicator-badge"
            className="min-w-4 rounded-sm px-1 text-[11px] font-semibold tabular-nums"
          >
            {activeCount > 99 ? '99+' : activeCount}
          </Badge>
        ) : null}
      </Badge.Anchor>

      <Popover.Content placement="bottom end" className="w-[360px] max-w-[calc(100vw-24px)] p-0">
        <Popover.Dialog className="flex flex-col p-0">
          <div className="flex items-center justify-between gap-2 border-b border-separator px-3.5 py-2.5">
            <div className="flex items-center gap-2">
              <Popover.Heading className="text-sm font-semibold text-foreground">最近任务</Popover.Heading>
              {activeCount > 0 ? (
                <ProChip tone="accent" className="tabular-nums">
                  {formatNumber(activeCount)} 进行中
                </ProChip>
              ) : null}
            </div>
            <button
              type="button"
              onClick={() => {
                setIsOpen(false)
                void router.navigate({ href: targetPath })
              }}
              className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-xs font-medium text-link hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
            >
              <span>全部任务</span>
              <ArrowRight className="size-3" aria-hidden="true" />
            </button>
          </div>

          <div className="flex max-h-80 flex-col divide-y divide-separator overflow-y-auto overscroll-contain">
            {recentItems.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-1 px-4 py-8 text-center">
                <p className="text-xs font-medium text-foreground">暂无近期任务</p>
                <p className="text-xs text-muted">您发起的异步导出或后台任务进度将在此实时显示</p>
              </div>
            ) : (
              recentItems.map((task) => {
                const statusMeta = TASK_STATUS_META[task.status]
                const progress = formatTaskProgressSummary(task)
                return (
                  <div
                    key={task.task_id}
                    data-testid={`task-indicator-item-${task.task_id}`}
                    className="flex flex-col gap-1.5 px-3.5 py-2.5"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="line-clamp-1 text-xs font-medium text-foreground" title={task.title}>
                        {task.title}
                      </span>
                      <ProStatusDot tone={statusMeta.dotTone} label={statusMeta.label} />
                    </div>

                    {isTaskActive(task.status) ? (
                      <ProgressBar
                        aria-label={`${task.title} 进度`}
                        valueLabel={progress.ariaValueText}
                        color={resolveProgressBarColor(task.status)}
                        isIndeterminate={progress.isIndeterminate}
                        size="sm"
                        value={progress.value}
                      >
                        <div className="flex items-center justify-between text-[11px] text-muted">
                          <span className="truncate">{task.stage_label || task.kind_label}</span>
                          <span className="shrink-0 tabular-nums">{progress.labelText}</span>
                        </div>
                        <ProgressBar.Track>
                          <ProgressBar.Fill />
                        </ProgressBar.Track>
                      </ProgressBar>
                    ) : null}

                    {task.status === TaskStatus.failed && task.error_message ? (
                      <p className="rounded-sm border border-danger-border bg-danger-soft px-2 py-1 text-[11px] leading-4 text-danger-soft-foreground">
                        {task.error_message}
                      </p>
                    ) : null}

                    <div className="flex items-center justify-between text-[11px] text-muted tabular-nums">
                      <span>{task.kind_label}</span>
                      <span>{formatDateTimeMinute(task.created_at)}</span>
                    </div>
                  </div>
                )
              })
            )}
          </div>

          <div className="border-t border-separator bg-surface-secondary px-3.5 py-2">
            <Button
              size="sm"
              variant="outline"
              className="w-full"
              onPress={() => {
                setIsOpen(false)
                void router.navigate({ href: targetPath })
              }}
            >
              进入任务中心
            </Button>
          </div>
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}
