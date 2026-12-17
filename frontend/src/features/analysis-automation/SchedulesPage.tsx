import { Alert, AlertDialog, Button, Card, CloseButton, Input, Modal } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { CalendarClock, Play, Plus } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisScheduleRunStatus,
  AnalysisScheduleStatus,
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  ReviewScheduleRunRequestAction,
  TriggerScheduleRequestTriggerSource,
  type ListAnalysisSchedulesParams,
  type ScheduleItem,
  type ScheduleRunItem,
} from '@/api/generated/model'
import {
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisProjectsQueryKey,
  getListAnalysisReportsQueryKey,
  getListAnalysisScheduleRunsQueryKey,
  getListAnalysisSchedulesQueryKey,
  useDeleteAnalysisSchedule,
  useListAnalysisCanvases,
  useListAnalysisDatasets,
  useListAnalysisProjects,
  useListAnalysisReports,
  useListAnalysisSchedules,
  usePauseAnalysisSchedule,
  useResumeAnalysisSchedule,
  useTriggerAnalysisSchedule,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { QueryFilter, type QueryFilterItem } from '@/components/common/QueryFilter'
import {
  formatAutomationError,
  isVersionConflictApiError,
  SCHEDULE_RUN_STATUS_META,
  SCHEDULE_STATUS_FILTER_OPTIONS,
  SCHEDULE_STATUS_META,
  SCHEDULE_TARGET_FILTER_OPTIONS,
  SCHEDULE_TARGET_KIND_META,
  SCHEDULE_TRIGGER_KIND_LABELS,
} from '@/features/analysis-automation/constants'
import { ScheduleDraftReviewModal } from '@/features/analysis-automation/ScheduleDraftReviewModal'
import { ScheduleFormModal } from '@/features/analysis-automation/ScheduleFormModal'
import { ScheduleRunsDrawer } from '@/features/analysis-automation/ScheduleRunsDrawer'
import {
  buildScopeFilterOptions,
  buildScopeQueryParams,
  resolveScopeLabel,
  SCOPE_ALL,
} from '@/features/analysis-deliverables/utils/scope'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface SchedulesPageProps {
  sessionManager?: SessionManager
  onOpenCanvas?: (canvasId: string) => void
  onOpenReports?: () => void
  onOpenDatasets?: () => void
}

interface QuickTriggerModalProps {
  target: ScheduleItem | null
  isPending: boolean
  onClose: () => void
  onConfirm: (payload: { idempotencyKey: string; enqueueOnly: boolean }) => void
}

function QuickTriggerModalContent({
  target,
  isPending,
  onClose,
  onConfirm,
}: {
  target: ScheduleItem
  isPending: boolean
  onClose: () => void
  onConfirm: (payload: { idempotencyKey: string; enqueueOnly: boolean }) => void
}) {
  const [idempotencyKey, setIdempotencyKey] = useState('')
  const [enqueueOnly, setEnqueueOnly] = useState(false)

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <Play className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>立即手动触发 · {target.name}</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            执行前将按实时权限复核底层数据源访问范围
            {target.target_kind === AnalysisScheduleTargetKind.auto_report ? '；自动报告仅生成待复核草稿' : ''}。
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain">
        <FormField
          htmlFor="quick-trigger-idempotency-key"
          label="幂等键（可选）"
          description="留空自动生成；相同幂等键不会重复执行或重复交付"
        >
          <Input
            id="quick-trigger-idempotency-key"
            className="font-mono"
            value={idempotencyKey}
            disabled={isPending}
            placeholder="例如：manual-run-20261215"
            onChange={(event) => {
              setIdempotencyKey(event.target.value)
            }}
          />
        </FormField>

        <ProCheckbox
          id="quick-trigger-enqueue-only"
          checked={enqueueOnly}
          disabled={isPending}
          label="仅入队异步投递（不等待同步执行完成）"
          description="适合耗时较长的画布或派生数据集刷新任务"
          onChange={setEnqueueOnly}
        />
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-end gap-2">
        <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          variant="primary"
          isPending={isPending}
          onPress={() => {
            onConfirm({ idempotencyKey: idempotencyKey.trim(), enqueueOnly })
          }}
        >
          确认触发
        </Button>
      </Modal.Footer>
    </>
  )
}

function QuickTriggerModal({ target, isPending, onClose, onConfirm }: QuickTriggerModalProps) {
  return (
    <Modal.Backdrop
      isOpen={target !== null}
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[480px] flex-col overflow-hidden rounded-lg">
          {target ? (
            <QuickTriggerModalContent
              key={target.id}
              target={target}
              isPending={isPending}
              onClose={onClose}
              onConfirm={onConfirm}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export function SchedulesPage({
  sessionManager = defaultSessionManager,
  onOpenCanvas,
  onOpenReports,
  onOpenDatasets,
}: SchedulesPageProps) {
  const queryClient = useQueryClient()
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)

  // 已应用筛选条件与草稿态
  const [appliedScope, setAppliedScope] = useState<string>(SCOPE_ALL)
  const [appliedTargetKind, setAppliedTargetKind] = useState<string>('')
  const [appliedStatus, setAppliedStatus] = useState<string>('')
  const [appliedKeyword, setAppliedKeyword] = useState<string>('')

  const [draftScope, setDraftScope] = useState<string>(SCOPE_ALL)
  const [draftTargetKind, setDraftTargetKind] = useState<string>('')
  const [draftStatus, setDraftStatus] = useState<string>('')
  const [draftKeyword, setDraftKeyword] = useState<string>('')

  const [formState, setFormState] = useState<{ mode: 'create' | 'edit'; target: ScheduleItem | null } | null>(null)
  const [runsTargetId, setRunsTargetId] = useState<string | null>(null)
  const [triggerTarget, setTriggerTarget] = useState<ScheduleItem | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<ScheduleItem | null>(null)
  const [reviewTarget, setReviewTarget] = useState<{ schedule: ScheduleItem; run: ScheduleRunItem } | null>(null)
  const [busyScheduleId, setBusyScheduleId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{
    status: 'success' | 'warning' | 'danger'
    message: string
    reviewAction?: { schedule: ScheduleItem; run: ScheduleRunItem }
  } | null>(null)

  const listParams = useMemo<ListAnalysisSchedulesParams>(() => {
    const scopeParams = buildScopeQueryParams(appliedScope)
    const targetKind =
      appliedTargetKind === AnalysisScheduleTargetKind.canvas_run ||
      appliedTargetKind === AnalysisScheduleTargetKind.derived_refresh ||
      appliedTargetKind === AnalysisScheduleTargetKind.auto_report
        ? appliedTargetKind
        : undefined
    const status =
      appliedStatus === AnalysisScheduleStatus.active ||
      appliedStatus === AnalysisScheduleStatus.paused ||
      appliedStatus === AnalysisScheduleStatus.revoked
        ? appliedStatus
        : undefined
    return {
      ...scopeParams,
      ...(targetKind ? { target_kind: targetKind } : {}),
      ...(status ? { status } : {}),
    }
  }, [appliedScope, appliedStatus, appliedTargetKind])

  const projectsQuery = useListAnalysisProjects({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenantId),
      enabled: tenantId !== null,
    },
  })
  const canvasesQuery = useListAnalysisCanvases(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenantId),
      enabled: tenantId !== null,
    },
  })
  const datasetsQuery = useListAnalysisDatasets(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenantId),
      enabled: tenantId !== null,
    },
  })
  const reportsQuery = useListAnalysisReports(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisReportsQueryKey(), tenantId),
      enabled: tenantId !== null,
    },
  })
  const schedulesQuery = useListAnalysisSchedules(listParams, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisSchedulesQueryKey(listParams), tenantId),
      enabled: tenantId !== null,
      placeholderData: (prev) => prev,
    },
  })

  const pauseMutation = usePauseAnalysisSchedule()
  const resumeMutation = useResumeAnalysisSchedule()
  const deleteMutation = useDeleteAnalysisSchedule()
  const triggerMutation = useTriggerAnalysisSchedule()

  const pauseSchedule = pauseMutation.mutateAsync
  const resumeSchedule = resumeMutation.mutateAsync

  const projects = useMemo(
    () => (projectsQuery.data?.status === 200 ? projectsQuery.data.data.items : []),
    [projectsQuery.data],
  )
  const canvases = useMemo(
    () => (canvasesQuery.data?.status === 200 ? canvasesQuery.data.data.items : []),
    [canvasesQuery.data],
  )
  const datasets = useMemo(
    () => (datasetsQuery.data?.status === 200 ? datasetsQuery.data.data.items : []),
    [datasetsQuery.data],
  )
  const reports = useMemo(
    () => (reportsQuery.data?.status === 200 ? reportsQuery.data.data.items : []),
    [reportsQuery.data],
  )

  const projectMap = useMemo(() => new Map(projects.map((p) => [p.id, p])), [projects])
  const canvasMap = useMemo(() => new Map(canvases.map((c) => [c.id, c])), [canvases])
  const datasetMap = useMemo(() => new Map(datasets.map((d) => [d.id, d])), [datasets])
  const reportMap = useMemo(() => new Map(reports.map((r) => [r.id, r])), [reports])
  const scopeOptions = useMemo(() => buildScopeFilterOptions(projects), [projects])

  const rawItems = useMemo(
    () => (schedulesQuery.data?.status === 200 ? schedulesQuery.data.data.items : []),
    [schedulesQuery.data],
  )
  const canCreate = schedulesQuery.data?.status === 200 ? schedulesQuery.data.data.can_create : false

  const resolveAssetName = useCallback(
    (item: ScheduleItem): string => {
      if (item.target_kind === AnalysisScheduleTargetKind.canvas_run && item.canvas_id) {
        return canvasMap.get(item.canvas_id)?.name ?? `画布 ${item.canvas_id.slice(0, 8)}`
      }
      if (item.target_kind === AnalysisScheduleTargetKind.derived_refresh && item.derived_dataset_id) {
        return datasetMap.get(item.derived_dataset_id)?.name ?? `派生集 ${item.derived_dataset_id.slice(0, 8)}`
      }
      if (item.target_kind === AnalysisScheduleTargetKind.auto_report && item.report_id) {
        return reportMap.get(item.report_id)?.title ?? `报告 ${item.report_id.slice(0, 8)}`
      }
      if (item.target_kind === AnalysisScheduleTargetKind.auto_report && item.report_template_id) {
        return `报告模板 ${item.report_template_id.slice(0, 8)}`
      }
      return EMPTY_DISPLAY
    },
    [canvasMap, datasetMap, reportMap],
  )

  const filteredItems = useMemo(() => {
    const kw = appliedKeyword.trim().toLowerCase()
    if (!kw) {
      return rawItems
    }
    return rawItems.filter((item) => {
      const assetName = resolveAssetName(item).toLowerCase()
      return (
        item.name.toLowerCase().includes(kw) ||
        (item.description ?? '').toLowerCase().includes(kw) ||
        assetName.includes(kw) ||
        (item.cron_expr ?? '').toLowerCase().includes(kw)
      )
    })
  }, [appliedKeyword, rawItems, resolveAssetName])

  const activeRunsTarget = useMemo(
    () => (runsTargetId ? (rawItems.find((item) => item.id === runsTargetId) ?? null) : null),
    [rawItems, runsTargetId],
  )

  const stats = useMemo(() => {
    let activeCount = 0
    let pausedOrRevokedCount = 0
    let pendingReviewCount = 0
    for (const item of rawItems) {
      if (item.status === AnalysisScheduleStatus.active) {
        activeCount += 1
      } else {
        pausedOrRevokedCount += 1
      }
      if (item.last_run_status === AnalysisScheduleRunStatus.pending_review) {
        pendingReviewCount += 1
      }
    }
    return {
      total: rawItems.length,
      activeCount,
      pausedOrRevokedCount,
      pendingReviewCount,
    }
  }, [rawItems])

  const refreshSchedules = useCallback(
    async (scheduleId?: string) => {
      const tasks: Promise<unknown>[] = [
        queryClient.invalidateQueries({ queryKey: getListAnalysisSchedulesQueryKey() }),
      ]
      if (scheduleId) {
        tasks.push(queryClient.invalidateQueries({ queryKey: getListAnalysisScheduleRunsQueryKey(scheduleId) }))
      }
      await Promise.all(tasks)
    },
    [queryClient],
  )

  const handleTogglePauseResume = useCallback(
    async (item: ScheduleItem, nextAction: 'pause' | 'resume') => {
      setFeedback(null)
      setBusyScheduleId(item.id)
      try {
        const res =
          nextAction === 'pause'
            ? await pauseSchedule({
                scheduleId: item.id,
                params: { expected_version: item.version },
              })
            : await resumeSchedule({
                scheduleId: item.id,
                params: { expected_version: item.version },
              })
        if (res.status === 200) {
          setFeedback({
            status: 'success',
            message: nextAction === 'pause' ? `已暂停调度「${item.name}」` : `已恢复调度「${item.name}」运行`,
          })
          await refreshSchedules(item.id)
        }
      } catch (error) {
        const message = formatAutomationError(error, nextAction === 'pause' ? '暂停调度失败' : '恢复调度失败')
        if (message) {
          setFeedback({ status: 'danger', message })
        }
        if (isVersionConflictApiError(error)) {
          await refreshSchedules(item.id)
        }
      } finally {
        setBusyScheduleId(null)
      }
    },
    [pauseSchedule, refreshSchedules, resumeSchedule],
  )

  const handleConfirmQuickTrigger = async ({
    idempotencyKey,
    enqueueOnly,
  }: {
    idempotencyKey: string
    enqueueOnly: boolean
  }) => {
    if (!triggerTarget) {
      return
    }
    setFeedback(null)
    const target = triggerTarget
    try {
      const res = await triggerMutation.mutateAsync({
        scheduleId: target.id,
        data: {
          trigger_source: TriggerScheduleRequestTriggerSource.manual,
          enqueue_only: enqueueOnly,
          ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
        },
      })
      if (res.status === 200) {
        const run = res.data
        setTriggerTarget(null)
        await refreshSchedules(target.id)
        if (run.deduplicated || run.status === AnalysisScheduleRunStatus.skipped_duplicate) {
          setFeedback({
            status: 'warning',
            message: `调度「${target.name}」命中幂等去重（${run.idempotency_key}），未重复投递。`,
          })
        } else if (run.status === AnalysisScheduleRunStatus.pending_review) {
          setFeedback({
            status: 'success',
            message: `调度「${target.name}」已生成自动报告待复核草稿，请人工核验后正式发布。`,
            reviewAction: { schedule: target, run },
          })
        } else if (run.status === AnalysisScheduleRunStatus.blocked_revoked) {
          setFeedback({
            status: 'danger',
            message: `调度「${target.name}」触发已被实时权限门禁阻断${run.error_message ? `：${run.error_message}` : '。'}`,
          })
        } else {
          setFeedback({
            status: 'success',
            message: enqueueOnly
              ? `调度「${target.name}」已加入后台异步执行队列`
              : `调度「${target.name}」手动触发执行完成`,
          })
        }
      }
    } catch (error) {
      setTriggerTarget(null)
      const message = formatAutomationError(error, '触发调度执行失败')
      if (message) {
        setFeedback({ status: 'danger', message })
      }
    }
  }

  const handleConfirmDelete = async () => {
    if (!deleteTarget) {
      return
    }
    setFeedback(null)
    const target = deleteTarget
    try {
      const res = await deleteMutation.mutateAsync({
        scheduleId: target.id,
        params: { expected_version: target.version },
      })
      if (res.status === 200) {
        setDeleteTarget(null)
        if (runsTargetId === target.id) {
          setRunsTargetId(null)
        }
        setFeedback({ status: 'success', message: `已删除调度「${target.name}」及其历史运行台账` })
        await refreshSchedules()
      }
    } catch (error) {
      setDeleteTarget(null)
      const message = formatAutomationError(error, '删除调度失败')
      if (message) {
        setFeedback({ status: 'danger', message })
      }
      if (isVersionConflictApiError(error)) {
        await refreshSchedules(target.id)
      }
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'scope',
        label: '所属范围',
        htmlFor: 'filter-schedule-scope',
        className: 'min-w-[180px]',
        content: (
          <ProSelect
            id="filter-schedule-scope"
            aria-label="筛选所属项目或独立分析"
            value={draftScope}
            options={scopeOptions}
            onChange={setDraftScope}
          />
        ),
      },
      {
        key: 'target_kind',
        label: '目标类型',
        htmlFor: 'filter-schedule-target-kind',
        className: 'min-w-[160px]',
        content: (
          <ProSelect
            id="filter-schedule-target-kind"
            aria-label="筛选调度目标类型"
            value={draftTargetKind}
            options={SCHEDULE_TARGET_FILTER_OPTIONS}
            onChange={setDraftTargetKind}
          />
        ),
      },
      {
        key: 'status',
        label: '调度状态',
        htmlFor: 'filter-schedule-status',
        className: 'min-w-[140px]',
        content: (
          <ProSelect
            id="filter-schedule-status"
            aria-label="筛选调度状态"
            value={draftStatus}
            options={SCHEDULE_STATUS_FILTER_OPTIONS}
            onChange={setDraftStatus}
          />
        ),
      },
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'filter-schedule-keyword',
        className: 'min-w-[200px]',
        content: (
          <Input
            id="filter-schedule-keyword"
            value={draftKeyword}
            onChange={(event) => {
              setDraftKeyword(event.target.value)
            }}
            placeholder="调度名称 / 资产名 / Cron"
          />
        ),
      },
    ],
    [draftKeyword, draftScope, draftStatus, draftTargetKind, scopeOptions],
  )

  const columns = useMemo<readonly ProTableColumn<ScheduleItem>[]>(
    () => [
      {
        id: 'name',
        header: '调度名称',
        cell: (item) => (
          <div className="flex max-w-[240px] min-w-[160px] flex-col gap-0.5">
            <span className="truncate font-medium text-foreground" title={item.name}>
              {item.name}
            </span>
            {item.description ? (
              <span className="truncate text-xs text-muted" title={item.description}>
                {item.description}
              </span>
            ) : null}
            <span className="text-xs text-muted">{resolveScopeLabel(item.project_id, projectMap)}</span>
          </div>
        ),
      },
      {
        id: 'target',
        header: '目标类型与资产',
        cell: (item) => {
          const meta = SCHEDULE_TARGET_KIND_META[item.target_kind]
          const assetName = resolveAssetName(item)
          const canJumpCanvas =
            item.target_kind === AnalysisScheduleTargetKind.canvas_run && item.canvas_id && onOpenCanvas
          const canJumpReport = item.target_kind === AnalysisScheduleTargetKind.auto_report && onOpenReports
          const canJumpDataset = item.target_kind === AnalysisScheduleTargetKind.derived_refresh && onOpenDatasets

          return (
            <div className="flex max-w-[240px] min-w-[160px] flex-col gap-1">
              <div className="flex items-center gap-1.5">
                <ProChip tone={meta.tone}>{meta.label}</ProChip>
              </div>
              {canJumpCanvas ? (
                <button
                  type="button"
                  className="truncate text-left text-xs text-link hover:underline"
                  title={assetName}
                  onClick={() => {
                    if (item.canvas_id) {
                      onOpenCanvas(item.canvas_id)
                    }
                  }}
                >
                  {assetName}
                </button>
              ) : canJumpReport ? (
                <button
                  type="button"
                  className="truncate text-left text-xs text-link hover:underline"
                  title={assetName}
                  onClick={onOpenReports}
                >
                  {assetName}
                </button>
              ) : canJumpDataset ? (
                <button
                  type="button"
                  className="truncate text-left text-xs text-link hover:underline"
                  title={assetName}
                  onClick={onOpenDatasets}
                >
                  {assetName}
                </button>
              ) : (
                <span className="truncate text-xs text-foreground" title={assetName}>
                  {assetName}
                </span>
              )}
            </div>
          )
        },
      },
      {
        id: 'trigger',
        header: '触发规则',
        cell: (item) => (
          <div className="flex max-w-[200px] min-w-[140px] flex-col gap-0.5">
            <span className="text-xs font-medium text-foreground">
              {SCHEDULE_TRIGGER_KIND_LABELS[item.trigger_kind]}
            </span>
            {item.trigger_kind === AnalysisScheduleTriggerKind.cron && item.cron_expr ? (
              <span className="truncate font-mono text-xs text-muted" title={`${item.cron_expr} (${item.timezone})`}>
                {item.cron_expr} · {item.timezone}
              </span>
            ) : (
              <span className="text-xs text-muted">监听上游数据集更新</span>
            )}
          </div>
        ),
      },
      {
        id: 'status',
        header: '调度状态',
        cell: (item) => {
          const meta = SCHEDULE_STATUS_META[item.status]
          return (
            <div className="flex flex-col gap-1 whitespace-nowrap">
              <ProStatusDot tone={meta.tone} label={meta.label} />
              {item.next_run_at && item.status === AnalysisScheduleStatus.active ? (
                <span className="text-xs text-muted tabular-nums">下次：{formatDateTime(item.next_run_at)}</span>
              ) : null}
            </div>
          )
        },
      },
      {
        id: 'last_run',
        header: '最近运行',
        cell: (item) => {
          if (!item.last_run_status && !item.last_run_at) {
            return <span className="text-xs whitespace-nowrap text-muted">尚未运行</span>
          }
          const runMeta = item.last_run_status ? SCHEDULE_RUN_STATUS_META[item.last_run_status] : null
          return (
            <div className="flex flex-col gap-1 whitespace-nowrap">
              {runMeta ? <ProChip tone={runMeta.chipTone}>{runMeta.label}</ProChip> : null}
              <span className="text-xs text-muted tabular-nums">
                {item.last_run_at ? formatDateTime(item.last_run_at) : EMPTY_DISPLAY}
              </span>
            </div>
          )
        },
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (item) => {
          const isBusy = busyScheduleId === item.id
          const actions: ProRowActionItem[] = [
            {
              key: 'runs',
              label: item.last_run_status === AnalysisScheduleRunStatus.pending_review ? '台账/复核' : '运行台账',
              onPress: () => {
                setFeedback(null)
                setRunsTargetId(item.id)
              },
            },
          ]
          if (item.can_edit) {
            if (item.status !== AnalysisScheduleStatus.revoked) {
              actions.push({
                key: 'trigger',
                label: '立即触发',
                disabled: isBusy,
                onPress: () => {
                  setFeedback(null)
                  setTriggerTarget(item)
                },
              })
            }
            if (item.status === AnalysisScheduleStatus.active) {
              actions.push({
                key: 'pause',
                label: isBusy ? '处理中…' : '暂停',
                disabled: isBusy,
                onPress: () => {
                  void handleTogglePauseResume(item, 'pause')
                },
              })
            } else {
              actions.push({
                key: 'resume',
                label: isBusy ? '处理中…' : '恢复',
                disabled: isBusy,
                onPress: () => {
                  void handleTogglePauseResume(item, 'resume')
                },
              })
            }
            actions.push(
              {
                key: 'edit',
                label: '编辑',
                disabled: isBusy,
                onPress: () => {
                  setFeedback(null)
                  setFormState({ mode: 'edit', target: item })
                },
              },
              {
                key: 'delete',
                label: '删除',
                tone: 'danger',
                disabled: isBusy,
                onPress: () => {
                  setFeedback(null)
                  setDeleteTarget(item)
                },
              },
            )
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [
      busyScheduleId,
      handleTogglePauseResume,
      onOpenCanvas,
      onOpenDatasets,
      onOpenReports,
      projectMap,
      resolveAssetName,
    ],
  )

  return (
    <div className="flex flex-col gap-3">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Card className="rounded-lg border border-separator bg-surface p-4">
          <span className="text-xs text-muted">调度任务总数</span>
          <p className="mt-1 text-2xl font-semibold text-foreground tabular-nums">{formatNumber(stats.total)}</p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-4">
          <span className="text-xs text-muted">运行中调度</span>
          <p className="mt-1 text-2xl font-semibold text-success-soft-foreground tabular-nums">
            {formatNumber(stats.activeCount)}
          </p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-4">
          <span className="text-xs text-muted">已暂停 / 撤权停用</span>
          <p className="mt-1 text-2xl font-semibold text-muted tabular-nums">
            {formatNumber(stats.pausedOrRevokedCount)}
          </p>
        </Card>
        <Card className="rounded-lg border border-separator bg-surface p-4">
          <span className="text-xs text-muted">待人工复核报告</span>
          <p className="mt-1 text-2xl font-semibold text-warning-soft-foreground tabular-nums">
            {formatNumber(stats.pendingReviewCount)}
          </p>
        </Card>
      </div>

      <QueryFilter
        ariaLabel="自动化调度筛选条件"
        items={filterItems}
        defaultVisibleCount={4}
        isSubmitting={schedulesQuery.isFetching}
        onSearch={() => {
          setAppliedScope(draftScope)
          setAppliedTargetKind(draftTargetKind)
          setAppliedStatus(draftStatus)
          setAppliedKeyword(draftKeyword)
        }}
        onReset={() => {
          setDraftScope(SCOPE_ALL)
          setDraftTargetKind('')
          setDraftStatus('')
          setDraftKeyword('')
          setAppliedScope(SCOPE_ALL)
          setAppliedTargetKind('')
          setAppliedStatus('')
          setAppliedKeyword('')
        }}
      />

      {feedback ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Alert.Title>{feedback.message}</Alert.Title>
                {feedback.reviewAction ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    onPress={() => {
                      if (feedback.reviewAction) {
                        setReviewTarget(feedback.reviewAction)
                      }
                    }}
                  >
                    审核草稿
                  </Button>
                ) : null}
              </div>
            </Alert.Content>
            <CloseButton
              aria-label="关闭调度操作提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="自动化调度中心"
        description="统一管理分析画布定时运行、派生数据集自动刷新与自动定期报告人工复核门禁；含临时 Excel 节点的资产禁止配置后台调度。"
        ariaLabel="自动化调度列表"
        minTableWidthClassName="min-w-[1040px]"
        columns={columns}
        data={filteredItems}
        getRowId={(item) => item.id}
        total={filteredItems.length}
        totalLabel={(count) => `共 ${formatNumber(count)} 个自动化调度`}
        isLoading={schedulesQuery.isPending}
        loadingText="正在加载自动化调度列表…"
        isFetching={schedulesQuery.isFetching}
        errorMessage={schedulesQuery.isError ? '加载自动化调度列表失败，请重试' : null}
        onRefresh={() => {
          void schedulesQuery.refetch()
        }}
        primaryActions={
          canCreate ? (
            <Button
              type="button"
              variant="primary"
              onPress={() => {
                setFeedback(null)
                setFormState({ mode: 'create', target: null })
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              新建调度
            </Button>
          ) : null
        }
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <CalendarClock className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无自动化调度任务</p>
            <p className="max-w-md text-xs text-muted">
              {canCreate
                ? '点击右上角「新建调度」为分析画布、派生数据集或定期报告配置定时计划或数据源更新触发规则。'
                : '当前筛选条件下暂无可见调度任务，或当前账号缺少创建调度的管理权限。'}
            </p>
          </div>
        }
      />

      <ScheduleFormModal
        isOpen={formState !== null}
        mode={formState?.mode ?? 'create'}
        target={formState?.target ?? null}
        projects={projects}
        canvases={canvases}
        datasets={datasets}
        reports={reports}
        onClose={() => {
          setFormState(null)
        }}
        onSaved={(saved, mode) => {
          setFormState(null)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已创建自动化调度「${saved.name}」` : `已保存自动化调度「${saved.name}」`,
          })
          void refreshSchedules(saved.id)
        }}
        onVersionConflict={() => {
          void refreshSchedules(formState?.target?.id)
        }}
      />

      <ScheduleRunsDrawer
        schedule={activeRunsTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setRunsTargetId(null)
        }}
        onOpenDraftReview={(schedule, run) => {
          setReviewTarget({ schedule, run })
        }}
        onTriggered={(schedule) => {
          void refreshSchedules(schedule.id)
        }}
      />

      <ScheduleDraftReviewModal
        schedule={reviewTarget?.schedule ?? null}
        run={reviewTarget?.run ?? null}
        sessionManager={sessionManager}
        onClose={() => {
          setReviewTarget(null)
        }}
        onReviewed={(updatedRun, action) => {
          const scheduleName = reviewTarget?.schedule.name ?? ''
          const scheduleId = reviewTarget?.schedule.id
          setReviewTarget(null)
          setFeedback({
            status: 'success',
            message:
              action === ReviewScheduleRunRequestAction.approve
                ? `已批准并正式发布「${scheduleName}」自动定期报告${
                    typeof updatedRun.published_snapshot_version === 'number'
                      ? `（快照 v${String(updatedRun.published_snapshot_version)}）`
                      : ''
                  }`
                : `已驳回「${scheduleName}」本次待复核报告草稿，未对外发布`,
          })
          void refreshSchedules(scheduleId)
        }}
        onOpenCanvas={onOpenCanvas}
      />

      <QuickTriggerModal
        target={triggerTarget}
        isPending={triggerMutation.isPending}
        onClose={() => {
          setTriggerTarget(null)
        }}
        onConfirm={(payload) => {
          void handleConfirmQuickTrigger(payload)
        }}
      />

      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            {deleteTarget ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon status="danger" />
                  <AlertDialog.Heading>确认删除调度「{deleteTarget.name}」？</AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm text-muted">
                    删除后将永久移除该调度定义及其历史运行与幂等交付台账，已发布的正式报告快照不受影响。
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={deleteMutation.isPending}
                    onPress={() => {
                      setDeleteTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="danger"
                    isPending={deleteMutation.isPending}
                    onPress={() => {
                      void handleConfirmDelete()
                    }}
                  >
                    确认删除
                  </Button>
                </AlertDialog.Footer>
              </>
            ) : null}
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
