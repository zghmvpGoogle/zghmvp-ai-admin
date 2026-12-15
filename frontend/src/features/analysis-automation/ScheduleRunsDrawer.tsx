import { Alert, Button, CloseButton, Input, Modal, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { FileCheck2, History, Play, RefreshCw, ShieldAlert } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import {
  AnalysisScheduleRunStatus,
  AnalysisScheduleStatus,
  AnalysisScheduleTargetKind,
  TriggerScheduleRequestTriggerSource,
  type ScheduleItem,
  type ScheduleRunItem,
} from '@/api/generated/model'
import {
  getListAnalysisScheduleRunsQueryKey,
  getListAnalysisSchedulesQueryKey,
  useListAnalysisScheduleRuns,
  useTriggerAnalysisSchedule,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import {
  formatAutomationError,
  SCHEDULE_RUN_STATUS_META,
  SCHEDULE_RUN_TRIGGER_SOURCE_LABELS,
  SCHEDULE_STATUS_META,
  SCHEDULE_TARGET_KIND_META,
} from '@/features/analysis-automation/constants'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface ScheduleRunsDrawerProps {
  schedule: ScheduleItem | null
  sessionManager?: SessionManager
  onClose: () => void
  onOpenDraftReview: (schedule: ScheduleItem, run: ScheduleRunItem) => void
  onTriggered?: (schedule: ScheduleItem, run: ScheduleRunItem) => void
}

function readSummaryNote(run: ScheduleRunItem): string | null {
  const summary = run.result_summary
  if (!summary) {
    return null
  }
  const parts: string[] = []
  if (typeof summary.row_count === 'number') {
    parts.push(`产出 ${formatNumber(summary.row_count)} 行`)
  }
  if (typeof summary.block_count === 'number') {
    parts.push(`共 ${formatNumber(summary.block_count)} 个草稿块`)
  }
  if (typeof summary.published_snapshot_version === 'number') {
    parts.push(`发布快照 v${String(summary.published_snapshot_version)}`)
  } else if (typeof run.published_snapshot_version === 'number') {
    parts.push(`发布快照 v${String(run.published_snapshot_version)}`)
  }
  if (summary.review_decision === 'reject') {
    parts.push('人工复核已驳回')
  }
  return parts.length > 0 ? parts.join(' · ') : null
}

function ScheduleRunsContent({
  schedule,
  sessionManager = defaultSessionManager,
  onClose,
  onOpenDraftReview,
  onTriggered,
}: {
  schedule: ScheduleItem
  sessionManager?: SessionManager
  onClose: () => void
  onOpenDraftReview: (schedule: ScheduleItem, run: ScheduleRunItem) => void
  onTriggered?: (schedule: ScheduleItem, run: ScheduleRunItem) => void
}) {
  const queryClient = useQueryClient()
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)

  const [idempotencyKey, setIdempotencyKey] = useState('')
  const [enqueueOnly, setEnqueueOnly] = useState(false)
  const [triggerFeedback, setTriggerFeedback] = useState<{
    status: 'success' | 'warning' | 'danger'
    message: string
  } | null>(null)

  const runsParams = { limit: 50 } as const
  const runsQuery = useListAnalysisScheduleRuns(schedule.id, runsParams, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisScheduleRunsQueryKey(schedule.id, runsParams), tenantId),
      enabled: tenantId !== null,
      retry: false,
    },
  })
  const triggerMutation = useTriggerAnalysisSchedule()

  const runs: readonly ScheduleRunItem[] = runsQuery.data?.status === 200 ? runsQuery.data.data.items : []
  const targetMeta = SCHEDULE_TARGET_KIND_META[schedule.target_kind]
  const statusMeta = SCHEDULE_STATUS_META[schedule.status]
  const loadError = runsQuery.isError ? formatAutomationError(runsQuery.error, '加载运行台账失败，请重试') : null

  const canTrigger = schedule.can_edit && schedule.status !== AnalysisScheduleStatus.revoked

  const handleTrigger = async () => {
    setTriggerFeedback(null)
    const cleanKey = idempotencyKey.trim()
    if (cleanKey.length > 128) {
      setTriggerFeedback({ status: 'danger', message: '幂等键长度不能超过 128 个字符' })
      return
    }
    try {
      const res = await triggerMutation.mutateAsync({
        scheduleId: schedule.id,
        data: {
          trigger_source: TriggerScheduleRequestTriggerSource.manual,
          enqueue_only: enqueueOnly,
          ...(cleanKey ? { idempotency_key: cleanKey } : {}),
        },
      })
      if (res.status === 200) {
        const createdRun = res.data
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: getListAnalysisScheduleRunsQueryKey(schedule.id) }),
          queryClient.invalidateQueries({ queryKey: getListAnalysisSchedulesQueryKey() }),
        ])
        onTriggered?.(schedule, createdRun)
        if (createdRun.deduplicated || createdRun.status === AnalysisScheduleRunStatus.skipped_duplicate) {
          setTriggerFeedback({
            status: 'warning',
            message: `命中幂等去重（幂等键：${createdRun.idempotency_key}），已复用既有运行记录，未重复交付。`,
          })
        } else if (createdRun.status === AnalysisScheduleRunStatus.pending_review) {
          setTriggerFeedback({
            status: 'success',
            message: '已生成自动定期报告待复核草稿，请点击下方「审核草稿」完成人工复核门禁。',
          })
        } else if (createdRun.status === AnalysisScheduleRunStatus.blocked_revoked) {
          setTriggerFeedback({
            status: 'danger',
            message: `本次触发已被实时权限门禁阻断${createdRun.error_message ? `：${createdRun.error_message}` : '。'}`,
          })
        } else {
          setTriggerFeedback({
            status: 'success',
            message: enqueueOnly ? '已提交异步入队执行请求。' : '手动触发执行完成，台账已更新。',
          })
        }
      }
    } catch (error) {
      const message = formatAutomationError(error, '触发调度执行失败，请稍后重试')
      if (message) {
        setTriggerFeedback({ status: 'danger', message })
      }
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <History className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <Modal.Heading>运行与幂等交付台账 · {schedule.name}</Modal.Heading>
            <ProChip tone={targetMeta.tone}>{targetMeta.shortLabel}</ProChip>
            <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
          </div>
          <p className="mt-0.5 text-xs text-muted">
            记录每次定时、数据更新与手动触发的执行状态、重试次数、幂等去重标记、交付时间与撤权阻断原因。
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-xs font-semibold text-foreground">手动触发与幂等测试</h3>
              <p className="text-xs text-muted">可指定幂等键验证防重复交付，或勾选仅入队交由后台异步队列执行。</p>
            </div>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isPending={triggerMutation.isPending}
              isDisabled={!canTrigger}
              onPress={() => {
                void handleTrigger()
              }}
            >
              <Play className="size-3.5" aria-hidden="true" />
              立即触发
            </Button>
          </div>

          <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
            <FormField
              htmlFor="runs-trigger-idempotency-key"
              label="幂等键（可选）"
              description="留空时由系统按时间窗自动生成；重复传入同一幂等键将触发去重保护"
            >
              <Input
                id="runs-trigger-idempotency-key"
                className="font-mono"
                value={idempotencyKey}
                disabled={!canTrigger || triggerMutation.isPending}
                placeholder="例如：manual-2026-12-15-batch-01"
                onChange={(event) => {
                  setIdempotencyKey(event.target.value)
                }}
              />
            </FormField>

            <div className="pb-1">
              <ProCheckbox
                id="runs-trigger-enqueue-only"
                checked={enqueueOnly}
                disabled={!canTrigger || triggerMutation.isPending}
                label="仅入队异步投递"
                onChange={setEnqueueOnly}
              />
            </div>
          </div>

          {schedule.status === AnalysisScheduleStatus.revoked ? (
            <p className="text-xs text-danger">
              该调度因负责人或底层数据源权限被撤销已停用，请先恢复相关授权后再启用或触发。
            </p>
          ) : null}
        </div>

        {triggerFeedback ? (
          <div role={triggerFeedback.status === 'danger' ? 'alert' : 'status'}>
            <Alert status={triggerFeedback.status}>
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{triggerFeedback.message}</Alert.Description>
              </Alert.Content>
              <CloseButton
                aria-label="关闭触发结果提示"
                onPress={() => {
                  setTriggerFeedback(null)
                }}
              />
            </Alert>
          </div>
        ) : null}

        {runsQuery.isPending ? (
          <div role="status" className="flex items-center justify-center gap-2 py-10 text-sm text-muted">
            <Spinner size="sm" />
            <span>正在加载运行与幂等交付台账…</span>
          </div>
        ) : loadError ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载运行台账失败</Alert.Title>
              <Alert.Description>{loadError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : runs.length === 0 ? (
          <div className="rounded-lg border border-separator bg-surface-secondary p-8 text-center">
            <p className="text-sm font-medium text-foreground">暂无运行记录</p>
            <p className="mt-1 text-xs text-muted">
              该调度尚未产生执行台账，可等待计划触发或点击上方「立即触发」执行一次受控运行。
            </p>
          </div>
        ) : (
          <div className="flex flex-col gap-2.5">
            <div className="flex items-center justify-between text-xs text-muted">
              <span className="tabular-nums">共 {formatNumber(runs.length)} 条最近运行记录</span>
              {schedule.target_kind === AnalysisScheduleTargetKind.auto_report ? (
                <span>待复核记录需人工点击「审核草稿」后方可发布快照</span>
              ) : null}
            </div>

            <div className="flex flex-col gap-2.5">
              {runs.map((run) => {
                const runStatusMeta = SCHEDULE_RUN_STATUS_META[run.status]
                const triggerLabel = SCHEDULE_RUN_TRIGGER_SOURCE_LABELS[run.trigger_source]
                const isDedup = run.deduplicated === true || run.status === AnalysisScheduleRunStatus.skipped_duplicate
                const summaryNote = readSummaryNote(run)
                const showReviewButton = run.status === AnalysisScheduleRunStatus.pending_review

                return (
                  <div
                    key={run.id}
                    data-testid={`schedule-run-${run.id}`}
                    className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <ProChip tone={runStatusMeta.chipTone}>{runStatusMeta.label}</ProChip>
                        <ProChip tone="default">{triggerLabel}</ProChip>
                        {isDedup ? <ProChip tone="warning">幂等去重</ProChip> : null}
                        <span className="text-xs text-muted tabular-nums">
                          尝试 {formatNumber(run.attempt_count)} 次
                        </span>
                      </div>

                      <div className="flex items-center gap-2">
                        {showReviewButton ? (
                          <Button
                            type="button"
                            size="sm"
                            variant="primary"
                            onPress={() => {
                              onOpenDraftReview(schedule, run)
                            }}
                          >
                            <FileCheck2 className="size-3.5" aria-hidden="true" />
                            审核草稿
                          </Button>
                        ) : null}
                      </div>
                    </div>

                    <div className="grid grid-cols-1 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-2 lg:grid-cols-4">
                      <div className="min-w-0">
                        <span className="text-muted">幂等键：</span>
                        <span className="block truncate font-mono text-foreground" title={run.idempotency_key}>
                          {run.idempotency_key}
                        </span>
                      </div>
                      <div className="min-w-0">
                        <span className="text-muted">创建时间：</span>
                        <span className="block text-foreground tabular-nums">{formatDateTime(run.created_at)}</span>
                      </div>
                      <div className="min-w-0">
                        <span className="text-muted">完成时间：</span>
                        <span className="block text-foreground tabular-nums">
                          {run.finished_at ? formatDateTime(run.finished_at) : EMPTY_DISPLAY}
                        </span>
                      </div>
                      <div className="min-w-0">
                        <span className="text-muted">交付时间：</span>
                        <span className="block text-foreground tabular-nums">
                          {run.delivered_at ? formatDateTime(run.delivered_at) : EMPTY_DISPLAY}
                        </span>
                      </div>
                    </div>

                    {summaryNote ? <p className="text-xs text-muted tabular-nums">执行摘要：{summaryNote}</p> : null}

                    {run.status === AnalysisScheduleRunStatus.blocked_revoked ? (
                      <div className="flex items-start gap-2 rounded-md border border-danger-border bg-danger-soft px-2.5 py-2 text-xs text-danger-soft-foreground">
                        <ShieldAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
                        <div className="min-w-0">
                          <span className="font-semibold">撤权阻断原因：</span>
                          <span>{run.error_message || '实时权限核验未通过，调度已被自动阻断'}</span>
                          {run.error_code ? (
                            <span className="ml-1.5 font-mono opacity-80">({run.error_code})</span>
                          ) : null}
                        </div>
                      </div>
                    ) : run.error_message || run.error_code ? (
                      <div className="rounded-md border border-danger-border bg-danger-soft px-2.5 py-2 text-xs text-danger-soft-foreground">
                        <span className="font-semibold">失败/驳回说明：</span>
                        <span>{run.error_message || '执行未完成'}</span>
                        {run.error_code ? (
                          <span className="ml-1.5 font-mono opacity-80">({run.error_code})</span>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                )
              })}
            </div>
          </div>
        )}
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-between gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          isPending={runsQuery.isFetching}
          onPress={() => {
            void runsQuery.refetch()
          }}
        >
          <RefreshCw className="size-3.5" aria-hidden="true" />
          刷新台账
        </Button>
        <Button type="button" size="sm" variant="primary" onPress={onClose}>
          关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ScheduleRunsDrawer({
  schedule,
  sessionManager,
  onClose,
  onOpenDraftReview,
  onTriggered,
}: ScheduleRunsDrawerProps) {
  const isOpen = schedule !== null
  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          {schedule ? (
            <ScheduleRunsContent
              key={`${schedule.id}-${String(schedule.version)}`}
              schedule={schedule}
              sessionManager={sessionManager}
              onClose={onClose}
              onOpenDraftReview={onOpenDraftReview}
              onTriggered={onTriggered}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
