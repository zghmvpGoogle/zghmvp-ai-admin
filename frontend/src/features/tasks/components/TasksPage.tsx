import { Alert, Card, CloseButton, ProgressBar, Tabs } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { useRouter } from '@tanstack/react-router'
import { ChevronDown, ChevronRight, ListChecks } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { TaskResultActionType, TaskStatus, type TaskItem } from '@/api/generated/model'
import {
  getListMyTasksQueryKey,
  getListPlatformTasksQueryKey,
  getListTenantTasksQueryKey,
} from '@/api/generated/react-query/tasks/tasks'
import { hasPermission } from '@/components/common/Can'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import {
  TASK_KIND_OPTIONS,
  TASK_PERMISSIONS,
  TASK_STATUS_META,
  TASKS_DEFAULT_PAGE,
  TASKS_PAGE_SIZE_OPTIONS,
  type TasksWorkspace,
} from '@/features/tasks/constants'
import {
  useDownloadTaskExportMutation,
  useMyTasksQuery,
  usePlatformAllTasksQuery,
  useRetryTaskMutation,
  useTaskCenterSseSync,
  useTenantAllTasksQuery,
} from '@/features/tasks/hooks'
import type { TasksSearchParams, TasksTab } from '@/features/tasks/utils/search-params'
import { formatTaskProgressSummary, resolveTaskActionError } from '@/features/tasks/utils/task-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TasksPageProps {
  workspace: TasksWorkspace
  search: TasksSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: TasksSearchParams) => void
  triggerDownload?: (blob: Blob, fileName: string) => void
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

interface TasksFilterBarProps {
  workspace: TasksWorkspace
  search: TasksSearchParams
  isSubmitting: boolean
  onApply: (next: TasksSearchParams) => void
  onReset: () => void
}

function TasksFilterBar({ workspace, search, isSubmitting, onApply, onReset }: TasksFilterBarProps) {
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [draftKind, setDraftKind] = useState<string>(search.kind ?? '')
  const kindOptions = TASK_KIND_OPTIONS[workspace]

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'status',
        label: '任务状态',
        htmlFor: 'filter-task-status',
        className: 'min-w-[160px]',
        content: (
          <ProSelect
            id="filter-task-status"
            aria-label="任务状态"
            value={draftStatus}
            onChange={(nextValue) => {
              setDraftStatus(nextValue)
            }}
            options={[
              { value: '', label: '全部状态' },
              ...Object.values(TaskStatus).map((status) => ({
                value: status,
                label: TASK_STATUS_META[status].label,
              })),
            ]}
          />
        ),
      },
      {
        key: 'kind',
        label: '任务类型',
        htmlFor: 'filter-task-kind',
        className: 'min-w-[180px]',
        content: (
          <ProSelect
            id="filter-task-kind"
            aria-label="任务类型"
            value={draftKind}
            onChange={(nextValue) => {
              setDraftKind(nextValue)
            }}
            options={[
              { value: '', label: '全部类型' },
              ...kindOptions.map((option) => ({
                value: option.value,
                label: option.label,
              })),
            ]}
          />
        ),
      },
    ],
    [draftKind, draftStatus, kindOptions],
  )

  return (
    <QueryFilter
      ariaLabel="任务筛选条件"
      items={filterItems}
      defaultVisibleCount={4}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const validStatus = Object.values(TaskStatus).includes(draftStatus as TaskStatus)
          ? (draftStatus as TaskStatus)
          : undefined
        onApply({
          tab: search.tab,
          page: TASKS_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(validStatus ? { status: validStatus } : {}),
          ...(draftKind ? { kind: draftKind } : {}),
        })
      }}
      onReset={() => {
        setDraftStatus('')
        setDraftKind('')
        onReset()
      }}
    />
  )
}

export function TasksPage({
  workspace,
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
  triggerDownload,
}: TasksPageProps) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const readAllPermission = workspace === 'platform' ? TASK_PERMISSIONS.platformReadAll : TASK_PERMISSIONS.tenantReadAll
  const canReadAll = hasPermission(permissions, readAllPermission)
  const effectiveTab: TasksTab = search.tab === 'all' && canReadAll ? 'all' : 'mine'

  const [collapsedErrorIds, setCollapsedErrorIds] = useState<ReadonlySet<string>>(() => new Set())
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)
  const [busyTaskId, setBusyTaskId] = useState<string | null>(null)

  useTaskCenterSseSync(sessionManager)

  const apiParams = useMemo(
    () => ({
      page: search.page,
      page_size: search.page_size,
      ...(search.status ? { status: search.status } : {}),
      ...(search.kind ? { kind: search.kind } : {}),
    }),
    [search.kind, search.page, search.page_size, search.status],
  )

  const myTasksQuery = useMyTasksQuery(apiParams, sessionManager, {
    enabled: effectiveTab === 'mine',
  })
  const tenantAllQuery = useTenantAllTasksQuery(apiParams, sessionManager, {
    enabled: workspace === 'tenant' && effectiveTab === 'all' && canReadAll,
  })
  const platformAllQuery = usePlatformAllTasksQuery(apiParams, sessionManager, {
    enabled: workspace === 'platform' && effectiveTab === 'all' && canReadAll,
  })

  const activeQuery =
    effectiveTab === 'mine' ? myTasksQuery : workspace === 'platform' ? platformAllQuery : tenantAllQuery

  const retryMutation = useRetryTaskMutation()
  const downloadMutation = useDownloadTaskExportMutation(triggerDownload)
  // 回调只依赖稳定的 mutateAsync：useMutation 每次渲染返回新对象，依赖整个对象会让表格列定义每次渲染都变、单元格重挂（#234）
  const retryTask = retryMutation.mutateAsync
  const downloadTaskExport = downloadMutation.mutateAsync

  const listData = activeQuery.data?.status === 200 ? activeQuery.data.data : undefined
  const items: TaskItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const invalidateAllTaskQueries = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: getListMyTasksQueryKey() })
    await queryClient.invalidateQueries({ queryKey: getListTenantTasksQueryKey() })
    await queryClient.invalidateQueries({ queryKey: getListPlatformTasksQueryKey() })
  }, [queryClient])

  const toggleErrorExpanded = useCallback((taskId: string) => {
    setCollapsedErrorIds((prev) => {
      const next = new Set(prev)
      if (next.has(taskId)) {
        next.delete(taskId)
      } else {
        next.add(taskId)
      }
      return next
    })
  }, [])

  const handleRetryTask = useCallback(
    async (task: TaskItem) => {
      if (!task.retry_operation || !task.subject_id) {
        return
      }
      setFeedback(null)
      setBusyTaskId(task.task_id)
      try {
        await retryTask({
          retryOperation: task.retry_operation,
          subjectId: task.subject_id,
        })
        setFeedback({
          status: 'success',
          message: `已重新提交任务「${task.title}」，进度将实时更新`,
        })
        await invalidateAllTaskQueries()
      } catch (error) {
        const message = resolveTaskActionError(error)
        if (message !== null) {
          setFeedback({ status: 'danger', message })
        }
        await invalidateAllTaskQueries()
      } finally {
        setBusyTaskId(null)
      }
    },
    [invalidateAllTaskQueries, retryTask],
  )

  const handleDownloadResult = useCallback(
    async (task: TaskItem) => {
      const exportId = task.result_action?.subject_id ?? task.subject_id
      if (!exportId) {
        return
      }
      setFeedback(null)
      setBusyTaskId(task.task_id)
      try {
        const fileName = await downloadTaskExport({
          exportId,
          kind: task.kind,
          fallbackName: `${task.title}.xlsx`,
        })
        setFeedback({
          status: 'success',
          message: `已开始下载文件「${fileName}」`,
        })
      } catch (error) {
        const message = resolveTaskActionError(error)
        if (message !== null) {
          setFeedback({ status: 'danger', message })
        }
        await invalidateAllTaskQueries()
      } finally {
        setBusyTaskId(null)
      }
    },
    [downloadTaskExport, invalidateAllTaskQueries],
  )

  const columns = useMemo<readonly ProTableColumn<TaskItem>[]>(() => {
    const list: ProTableColumn<TaskItem>[] = [
      {
        id: 'title',
        header: '任务名称',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap min-w-[260px]',
        cellClassName: 'min-w-[260px] max-w-[340px]',
        cell: (task) => {
          const hasFailureReason = task.status === TaskStatus.failed && Boolean(task.error_message?.trim())
          const isErrorExpanded = hasFailureReason && !collapsedErrorIds.has(task.task_id)
          return (
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center gap-1.5">
                {hasFailureReason ? (
                  <button
                    type="button"
                    aria-expanded={isErrorExpanded}
                    aria-label={isErrorExpanded ? '收起失败原因' : '展开失败原因'}
                    onClick={() => {
                      toggleErrorExpanded(task.task_id)
                    }}
                    className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm text-danger hover:bg-danger-soft focus-visible:outline-2 focus-visible:outline-accent"
                  >
                    {isErrorExpanded ? (
                      <ChevronDown className="size-3.5" aria-hidden="true" />
                    ) : (
                      <ChevronRight className="size-3.5" aria-hidden="true" />
                    )}
                  </button>
                ) : null}
                <span className="truncate font-medium text-foreground" title={task.title}>
                  {task.title}
                </span>
              </div>
              {task.stage_label ? (
                <span className="truncate text-xs text-muted" title={task.stage_label}>
                  {task.stage_label}
                </span>
              ) : null}
              {isErrorExpanded && task.error_message ? (
                <div
                  role="alert"
                  data-testid={`task-error-${task.task_id}`}
                  className="rounded-md border border-danger-border bg-danger-soft px-2.5 py-1.5 text-xs leading-5 text-danger-soft-foreground"
                >
                  <span className="font-medium">失败原因：</span>
                  {task.error_message}
                </div>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'kind',
        header: '类型',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (task) => <ProChip tone="default">{task.kind_label}</ProChip>,
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (task) => {
          const meta = TASK_STATUS_META[task.status]
          return (
            <div className="inline-flex items-center gap-2">
              <ProStatusDot tone={meta.dotTone} label="" />
              <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
            </div>
          )
        },
      },
      {
        id: 'progress',
        header: '进度',
        headerClassName: 'whitespace-nowrap min-w-[180px]',
        cellClassName: 'min-w-[180px]',
        cell: (task) => {
          const progress = formatTaskProgressSummary(task)
          return (
            <ProgressBar
              aria-label={`${task.title} 执行进度`}
              valueLabel={progress.ariaValueText}
              color={resolveProgressBarColor(task.status)}
              isIndeterminate={progress.isIndeterminate}
              size="sm"
              value={progress.value}
              className="w-full max-w-[200px]"
            >
              <div className="flex items-center justify-between text-xs text-muted tabular-nums">
                <span>{progress.labelText}</span>
                {task.run_no > 1 ? <span>第 {formatNumber(task.run_no)} 次</span> : null}
              </div>
              <ProgressBar.Track>
                <ProgressBar.Fill />
              </ProgressBar.Track>
            </ProgressBar>
          )
        },
      },
    ]

    if (effectiveTab === 'all') {
      list.push({
        id: 'initiator',
        header: '发起人',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (task) => task.initiator?.display_name ?? <span className="text-muted">系统</span>,
      })
    }

    list.push(
      {
        id: 'created_at',
        header: '创建时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (task) => formatDateTime(task.created_at),
      },
      {
        id: 'finished_at',
        header: '完成时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (task) => formatDateTime(task.finished_at, { emptyText: EMPTY_DISPLAY }),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (task) => {
          const actions: ProRowActionItem[] = []
          const isRowBusy = busyTaskId === task.task_id

          if (task.result_action?.type === TaskResultActionType.download_export) {
            actions.push({
              key: 'download',
              label: '下载结果',
              disabled: isRowBusy,
              onPress: () => {
                void handleDownloadResult(task)
              },
            })
          }

          if (task.result_action?.type === TaskResultActionType.open_tenant_progress) {
            const tenantId = task.result_action.subject_id
            actions.push({
              key: 'open_tenant_progress',
              label: '查看进度',
              onPress: () => {
                void router.navigate({
                  href: `/platform/tenants?provisioning_tenant_id=${encodeURIComponent(tenantId)}`,
                })
              },
            })
          }

          if (
            task.status === TaskStatus.failed &&
            task.retryable &&
            task.retry_operation !== null &&
            task.retry_operation !== undefined &&
            task.subject_id !== null &&
            task.subject_id !== undefined
          ) {
            actions.push({
              key: 'retry',
              label: '重试',
              disabled: isRowBusy,
              onPress: () => {
                void handleRetryTask(task)
              },
            })
          }

          return <ProRowActions items={actions} />
        },
      },
    )

    return list
  }, [busyTaskId, collapsedErrorIds, effectiveTab, handleDownloadResult, handleRetryTask, router, toggleErrorExpanded])

  const filterSignature = `${effectiveTab}|${search.status ?? ''}|${search.kind ?? ''}`

  return (
    <div className="flex flex-col gap-3">
      {canReadAll ? (
        <Card className="rounded-lg border border-separator bg-surface px-4 py-2.5">
          <Tabs
            selectedKey={effectiveTab}
            onSelectionChange={(key) => {
              const nextTab: TasksTab = key === 'all' ? 'all' : 'mine'
              if (nextTab !== effectiveTab) {
                setFeedback(null)
                onSearchChange({
                  tab: nextTab,
                  page: TASKS_DEFAULT_PAGE,
                  page_size: search.page_size,
                  ...(search.status ? { status: search.status } : {}),
                  ...(search.kind ? { kind: search.kind } : {}),
                })
              }
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="任务视角切换">
                <Tabs.Tab id="mine">
                  我的任务
                  <Tabs.Indicator />
                </Tabs.Tab>
                <Tabs.Tab id="all">
                  全部任务
                  <Tabs.Indicator />
                </Tabs.Tab>
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>
        </Card>
      ) : null}

      <TasksFilterBar
        key={filterSignature}
        workspace={workspace}
        search={{ ...search, tab: effectiveTab }}
        isSubmitting={activeQuery.isFetching}
        onApply={(next) => {
          setFeedback(null)
          onSearchChange(next)
        }}
        onReset={() => {
          setFeedback(null)
          onSearchChange({
            tab: effectiveTab,
            page: TASKS_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭任务提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title={effectiveTab === 'all' ? (workspace === 'platform' ? '平台全部任务' : '租户全部任务') : '我的任务'}
        description={
          workspace === 'platform'
            ? '实时查看平台级异步任务（如租户开通）的执行进度、失败原因与手动续跑状态'
            : '实时查看本工作区异步导出与后台任务的进度、失败原因、产物下载与手动重试'
        }
        ariaLabel="任务中心列表"
        minTableWidthClassName="min-w-[920px]"
        columns={columns}
        data={items}
        getRowId={(task) => task.task_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条任务`}
        isLoading={activeQuery.isPending}
        loadingText="正在加载任务列表…"
        isFetching={activeQuery.isFetching}
        errorMessage={activeQuery.isError ? '加载任务列表失败，请重试' : null}
        onRefresh={() => {
          void activeQuery.refetch()
        }}
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: TASKS_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              tab: effectiveTab,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <ListChecks className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无任务记录</p>
            <p className="text-xs text-muted">发起异步导出或后台任务后，进度与结果将在此实时更新。</p>
          </div>
        }
      />
    </div>
  )
}
