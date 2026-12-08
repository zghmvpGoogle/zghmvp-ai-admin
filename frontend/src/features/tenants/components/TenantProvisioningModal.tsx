import { Alert, Button, Chip, CloseButton, Label, Modal, ProgressBar, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, Clock, RefreshCw, RotateCcw, Trash2, XCircle } from 'lucide-react'
import { useEffect, useRef } from 'react'

import {
  ProvisioningStepStatus,
  TenantDisplayStatus,
  type TenantListItem,
  type TenantProvisioningStepItem,
} from '@/api/generated/model'
import {
  getGetTenantProvisioningQueryKey,
  getTenantProvisioning,
  useGetTenantProvisioning,
} from '@/api/generated/react-query/tenants/tenants'
import { Can } from '@/components/common/Can'
import { TenantStatusBadge } from '@/features/tenants/components/TenantStatusBadge'
import {
  PROVISIONING_FALLBACK_POLL_MS,
  PROVISIONING_STALE_READ_MAX_ATTEMPTS,
  PROVISIONING_TOTAL_STEPS,
  TENANT_PERMISSIONS,
} from '@/features/tenants/constants'
import {
  countCompletedProvisioningSteps,
  formatProvisioningDuration,
  isProvisioningInProgress,
  PROVISIONING_STEP_STATUS_META,
  PROVISIONING_STEP_TITLE_MAP,
} from '@/features/tenants/utils/provisioning-helpers'
import { resolveTenantProvisioningError } from '@/features/tenants/utils/tenant-errors'
import { formatDateTime, formatNumber } from '@/lib/format'
import { useSseEvent, useSseResync, type SseClient } from '@/lib/sse'

export interface ProvisioningModalFeedback {
  status: 'danger' | 'success'
  message: string
}

export interface TenantProvisioningModalProps {
  tenant: TenantListItem | null
  actionFeedback: ProvisioningModalFeedback | null
  isRetrying: boolean
  isAbandoning: boolean
  sseClient?: SseClient | null
  getRequestGeneration?: (tenantId: string) => number
  isTaskSuperseded?: (tenantId: string, taskId: string) => boolean
  onClose: () => void
  onClearActionFeedback: () => void
  onRetry: (tenant: TenantListItem) => void
  onRequestAbandon: (tenant: TenantListItem) => void
  onProgressSynced: (
    tenantId: string,
    nextStatus: TenantDisplayStatus,
    completedSteps: number,
    statusChanged: boolean,
  ) => void
  onNotFound: (tenantId: string, message: string) => void
}

function resolveProgressBarColor(status: TenantDisplayStatus): 'accent' | 'success' | 'warning' | 'danger' | 'default' {
  switch (status) {
    case TenantDisplayStatus.provisioning:
      return 'accent'
    case TenantDisplayStatus.ready:
      return 'success'
    case TenantDisplayStatus.maintenance:
      return 'warning'
    case TenantDisplayStatus.failed:
    case TenantDisplayStatus.expired:
      return 'danger'
    case TenantDisplayStatus.disabled:
      return 'default'
  }
}

function StepLeadingIcon({ step }: { step: TenantProvisioningStepItem }) {
  switch (step.status) {
    case ProvisioningStepStatus.succeeded:
      return <CheckCircle2 className="size-4" aria-hidden="true" />
    case ProvisioningStepStatus.running:
      return <Spinner size="sm" color="current" />
    case ProvisioningStepStatus.failed:
      return <XCircle className="size-4" aria-hidden="true" />
    case ProvisioningStepStatus.pending:
      return <Clock className="size-4" aria-hidden="true" />
  }
}

interface TenantProvisioningModalContentProps {
  tenant: TenantListItem
  actionFeedback: ProvisioningModalFeedback | null
  isRetrying: boolean
  isAbandoning: boolean
  sseClient?: SseClient | null
  getRequestGeneration?: (tenantId: string) => number
  isTaskSuperseded?: (tenantId: string, taskId: string) => boolean
  onClose: () => void
  onClearActionFeedback: () => void
  onRetry: (tenant: TenantListItem) => void
  onRequestAbandon: (tenant: TenantListItem) => void
  onProgressSynced: (
    tenantId: string,
    nextStatus: TenantDisplayStatus,
    completedSteps: number,
    statusChanged: boolean,
  ) => void
  onNotFound: (tenantId: string, message: string) => void
}

function TenantProvisioningModalContent({
  tenant,
  actionFeedback,
  isRetrying,
  isAbandoning,
  sseClient,
  getRequestGeneration,
  isTaskSuperseded,
  onClose,
  onClearActionFeedback,
  onRetry,
  onRequestAbandon,
  onProgressSynced,
  onNotFound,
}: TenantProvisioningModalContentProps) {
  const queryClient = useQueryClient()
  const isActionPending = isRetrying || isAbandoning
  const lastSyncedRef = useRef<{ status: TenantDisplayStatus; completedSteps: number }>({
    status: tenant.status,
    completedSteps: tenant.provisioning.completed_steps,
  })
  const notFoundHandledRef = useRef(false)
  const provisioningQueryKey = getGetTenantProvisioningQueryKey(tenant.tenant_id)

  const provisioningQuery = useGetTenantProvisioning(tenant.tenant_id, {
    query: {
      queryFn: async ({ signal }) => {
        // 读到过期代次（期间发生续跑 / 关闭）或已被取代批次的响应时直接重读，绝不回退为旧缓存
        for (let attempt = 1; attempt <= PROVISIONING_STALE_READ_MAX_ATTEMPTS; attempt += 1) {
          const requestGeneration = getRequestGeneration?.(tenant.tenant_id) ?? 0
          const response = await getTenantProvisioning(tenant.tenant_id, { signal })
          if (signal.aborted) {
            throw new DOMException('请求已取消', 'AbortError')
          }
          const isStaleGeneration = (getRequestGeneration?.(tenant.tenant_id) ?? 0) !== requestGeneration
          const isSupersededBatch =
            response.status === 200 && isTaskSuperseded?.(tenant.tenant_id, response.data.task_id) === true
          if (!isStaleGeneration && !isSupersededBatch) {
            return response
          }
        }
        throw new Error('开通进度在读取期间被并发操作反复取代，请稍后点击“刷新进度”重试')
      },
      staleTime: 0,
      gcTime: 0,
      refetchOnWindowFocus: false,
      refetchInterval: (query) => {
        const latest = query.state.data
        return latest?.status === 200 && isProvisioningInProgress(latest.data.status)
          ? PROVISIONING_FALLBACK_POLL_MS
          : false
      },
    },
  })

  const provisioningData = provisioningQuery.data?.status === 200 ? provisioningQuery.data.data : undefined
  const displayStatus = provisioningData?.status ?? tenant.status
  const sortedSteps = provisioningData ? [...provisioningData.steps].sort((left, right) => left.step - right.step) : []
  const completedSteps = provisioningData
    ? countCompletedProvisioningSteps(provisioningData.steps)
    : tenant.provisioning.completed_steps
  const totalSteps = sortedSteps.length > 0 ? sortedSteps.length : PROVISIONING_TOTAL_STEPS
  const progressValue = totalSteps > 0 ? Math.round((completedSteps / totalSteps) * 100) : 0
  const isLiveSyncing = provisioningData !== undefined && isProvisioningInProgress(provisioningData.status)
  const isFailed = displayStatus === TenantDisplayStatus.failed

  const lastSseStateVersionRef = useRef(0)

  // 事件之后必须发起一次新读取：TanStack Query 在查询尚无数据时 refetch 会复用在途请求（不取消），
  // 在途请求读到的是事件之前的快照，故先取消在途读取再重取，保证终态事件后至少一次读到已提交状态。
  const readAfterEvent = async () => {
    await queryClient.cancelQueries({ queryKey: provisioningQueryKey })
    await provisioningQuery.refetch()
  }

  useSseEvent(
    'task.updated',
    (event) => {
      if (event.data.subject_type !== 'tenant' || event.data.subject_id !== tenant.tenant_id) {
        return
      }
      if (event.data.state_version <= lastSseStateVersionRef.current) {
        return
      }
      lastSseStateVersionRef.current = event.data.state_version
      void readAfterEvent()
    },
    { client: sseClient },
  )

  useSseResync(
    () => {
      if (isProvisioningInProgress(displayStatus)) {
        void readAfterEvent()
      }
    },
    { client: sseClient },
  )

  useEffect(() => {
    if (provisioningData === undefined) {
      return
    }
    const nextCompleted = countCompletedProvisioningSteps(provisioningData.steps)
    const statusChanged = provisioningData.status !== lastSyncedRef.current.status
    const stepsChanged = nextCompleted !== lastSyncedRef.current.completedSteps
    if (statusChanged || stepsChanged) {
      lastSyncedRef.current = {
        status: provisioningData.status,
        completedSteps: nextCompleted,
      }
      onProgressSynced(tenant.tenant_id, provisioningData.status, nextCompleted, statusChanged)
    }
  }, [onProgressSynced, provisioningData, tenant.tenant_id])

  useEffect(() => {
    if (!provisioningQuery.isError || notFoundHandledRef.current) {
      return
    }
    const resolved = resolveTenantProvisioningError(provisioningQuery.error)
    if (resolved.isNotFound) {
      notFoundHandledRef.current = true
      onNotFound(tenant.tenant_id, resolved.message)
    }
  }, [onNotFound, provisioningQuery.error, provisioningQuery.isError, tenant.tenant_id])

  const loadError = provisioningQuery.isError ? resolveTenantProvisioningError(provisioningQuery.error) : null

  return (
    <>
      <Modal.CloseTrigger aria-label="关闭开通进度弹窗" isDisabled={isActionPending} />
      <Modal.Header className="border-b border-separator pb-4">
        <div className="flex flex-col gap-1 pr-6">
          <Modal.Heading>租户开通进度</Modal.Heading>
          <p className="text-xs text-muted">
            租户：<span className="font-medium text-foreground">{tenant.name}</span>（
            <span className="font-mono">{tenant.code}</span>）
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-4 py-4">
        {actionFeedback !== null ? (
          <div role={actionFeedback.status === 'danger' ? 'alert' : 'status'}>
            <Alert status={actionFeedback.status}>
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{actionFeedback.message}</Alert.Description>
              </Alert.Content>
              <CloseButton aria-label="关闭操作提示" onPress={onClearActionFeedback} />
            </Alert>
          </div>
        ) : null}

        <section
          aria-label="开通概览"
          className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3.5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <TenantStatusBadge status={displayStatus} />
              {isLiveSyncing ? (
                <span className="inline-flex items-center gap-1.5 text-xs text-accent-soft-foreground">
                  <span aria-hidden="true" className="size-1.5 rounded-full bg-accent" />
                  实时同步进度中
                </span>
              ) : null}
            </div>
            <Button
              size="sm"
              variant="outline"
              isDisabled={provisioningQuery.isFetching || isActionPending}
              onPress={() => {
                void provisioningQuery.refetch()
              }}
            >
              <RefreshCw
                className={`size-3.5 ${provisioningQuery.isFetching ? 'animate-spin' : ''}`}
                aria-hidden="true"
              />
              刷新进度
            </Button>
          </div>

          <ProgressBar
            aria-label="租户开通总进度"
            color={resolveProgressBarColor(displayStatus)}
            size="sm"
            value={progressValue}
          >
            <div className="flex items-center justify-between text-xs">
              <Label className="text-xs font-medium text-foreground">开通步骤进度</Label>
              <span className="text-muted tabular-nums">
                已完成 {formatNumber(completedSteps)} / {formatNumber(totalSteps)} 步
              </span>
            </div>
            <ProgressBar.Track>
              <ProgressBar.Fill />
            </ProgressBar.Track>
          </ProgressBar>

          {provisioningData !== undefined ? (
            <p className="text-xs text-muted">
              当前开通批次：<span className="font-mono text-foreground">{provisioningData.task_id}</span>
            </p>
          ) : null}
        </section>

        {provisioningQuery.isPending ? (
          <div className="flex min-h-48 flex-col items-center justify-center gap-3 py-8">
            <Spinner size="md" />
            <p className="text-sm text-muted">正在加载 6 步开通进度…</p>
          </div>
        ) : loadError !== null && !loadError.isNotFound ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载开通进度失败</Alert.Title>
              <Alert.Description>{loadError.message}</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void provisioningQuery.refetch()
              }}
            >
              重试
            </Button>
          </Alert>
        ) : (
          <ol aria-label="6 步开通进度列表" className="flex flex-col gap-2.5">
            {sortedSteps.map((step) => {
              const statusMeta = PROVISIONING_STEP_STATUS_META[step.status]
              const stepTitle = step.title || PROVISIONING_STEP_TITLE_MAP[step.key]
              const cardBorderClass =
                step.status === ProvisioningStepStatus.failed
                  ? 'border-danger-border'
                  : step.status === ProvisioningStepStatus.running
                    ? 'border-accent-border'
                    : 'border-separator'

              return (
                <li
                  key={step.key}
                  data-step-key={step.key}
                  data-step-status={step.status}
                  className={`flex flex-col gap-2 rounded-lg border bg-surface p-3 ${cardBorderClass}`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <span
                        className={`flex size-7 shrink-0 items-center justify-center rounded-md border ${statusMeta.badgeClassName}`}
                        aria-hidden="true"
                      >
                        <StepLeadingIcon step={step} />
                      </span>
                      <div className="min-w-0">
                        <p className="text-sm font-medium text-foreground">
                          <span className="mr-1 font-mono text-xs text-muted tabular-nums">
                            第 {formatNumber(step.step)} 步
                          </span>
                          {stepTitle}
                        </p>
                      </div>
                    </div>

                    <Chip color={statusMeta.chipColor} size="sm" variant="soft" className="shrink-0 whitespace-nowrap">
                      <span
                        aria-hidden="true"
                        className={`size-1.5 shrink-0 rounded-full ${statusMeta.dotClassName}`}
                      />
                      <Chip.Label className="whitespace-nowrap">{statusMeta.label}</Chip.Label>
                    </Chip>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 pl-9 text-xs text-muted tabular-nums">
                    <span>执行次数：{formatNumber(step.attempts)} 次</span>
                    <span>耗时：{formatProvisioningDuration(step.started_at, step.finished_at)}</span>
                    {step.started_at !== null ? <span>开始：{formatDateTime(step.started_at)}</span> : null}
                    {step.finished_at !== null ? <span>结束：{formatDateTime(step.finished_at)}</span> : null}
                  </div>

                  {step.error_message !== null && step.error_message.trim() !== '' ? (
                    <div
                      role="alert"
                      className="ml-9 rounded-md border border-danger-border bg-danger-soft px-3 py-2 text-xs leading-5 text-danger-soft-foreground"
                    >
                      <span className="font-medium">失败原因：</span>
                      {step.error_message}
                    </div>
                  ) : null}
                </li>
              )
            })}
          </ol>
        )}
      </Modal.Body>

      <Modal.Footer className="flex flex-wrap items-center justify-between gap-2 border-t border-separator pt-4">
        <div className="flex flex-wrap items-center gap-2">
          {isFailed ? (
            <>
              <Can permission={TENANT_PERMISSIONS.retryProvisioning}>
                <Button
                  variant="primary"
                  isDisabled={isAbandoning}
                  isPending={isRetrying}
                  onPress={() => {
                    onRetry(tenant)
                  }}
                >
                  <RotateCcw className="size-3.5" aria-hidden="true" />
                  续跑
                </Button>
              </Can>
              <Can permission={TENANT_PERMISSIONS.abandon}>
                <Button
                  variant="danger"
                  isDisabled={isRetrying}
                  isPending={isAbandoning}
                  onPress={() => {
                    onRequestAbandon(tenant)
                  }}
                >
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  放弃开通
                </Button>
              </Can>
            </>
          ) : null}
        </div>
        <Button variant="outline" isDisabled={isActionPending} onPress={onClose}>
          关闭
        </Button>
      </Modal.Footer>
    </>
  )
}

export function TenantProvisioningModal({
  tenant,
  actionFeedback,
  isRetrying,
  isAbandoning,
  sseClient,
  getRequestGeneration,
  isTaskSuperseded,
  onClose,
  onClearActionFeedback,
  onRetry,
  onRequestAbandon,
  onProgressSynced,
  onNotFound,
}: TenantProvisioningModalProps) {
  const isActionPending = isRetrying || isAbandoning

  return (
    <Modal.Backdrop
      isOpen={tenant !== null}
      isDismissable={false}
      isKeyboardDismissDisabled={isActionPending}
      onOpenChange={(open) => {
        if (!open && !isActionPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[760px]">
          {tenant !== null ? (
            <TenantProvisioningModalContent
              key={tenant.tenant_id}
              tenant={tenant}
              actionFeedback={actionFeedback}
              isRetrying={isRetrying}
              isAbandoning={isAbandoning}
              sseClient={sseClient}
              getRequestGeneration={getRequestGeneration}
              isTaskSuperseded={isTaskSuperseded}
              onClose={onClose}
              onClearActionFeedback={onClearActionFeedback}
              onRetry={onRetry}
              onRequestAbandon={onRequestAbandon}
              onProgressSynced={onProgressSynced}
              onNotFound={onNotFound}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
