import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Package, Plus } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useStore } from 'zustand'

import { PlanStatus, type PlanListItem } from '@/api/generated/model'
import { getListPlansQueryKey, useListPlans, useUpdatePlanStatus } from '@/api/generated/react-query/plans/plans'
import { Can, hasPermission } from '@/components/common/Can'
import { ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { PlanFormModal, type PlanModalTarget } from '@/features/plans/components/PlanFormModal'
import {
  PlanStatusConfirmDialog,
  type PlanStatusConfirmAction,
} from '@/features/plans/components/PlanStatusConfirmDialog'
import { PLAN_PERMISSIONS, PLANS_PAGE_SIZE_OPTIONS } from '@/features/plans/constants'
import { resolvePlanListError, resolvePlanStatusActionError } from '@/features/plans/utils/plan-errors'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PlansPageProps {
  page: number
  pageSize: number
  sessionManager?: SessionManager
  onPaginationChange: (next: { page: number; page_size: number }) => void
}

interface PageFeedback {
  status: 'success' | 'danger'
  message: string
}

export function PlansPage({
  page,
  pageSize,
  sessionManager = defaultSessionManager,
  onPaginationChange,
}: PlansPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [modalTarget, setModalTarget] = useState<PlanModalTarget | null>(null)
  const [pendingStatusAction, setPendingStatusAction] = useState<PlanStatusConfirmAction | null>(null)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  const listQuery = useListPlans({ page, page_size: pageSize })
  const updateStatusMutation = useUpdatePlanStatus()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: PlanListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? pageSize

  const canUpdatePlan = hasPermission(permissions, PLAN_PERMISSIONS.update)
  const canUpdateStatus = hasPermission(permissions, PLAN_PERMISSIONS.updateStatus)

  const refreshPlansList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListPlansQueryKey() })
  }

  const handleOpenCreate = useCallback(() => {
    setFeedback(null)
    setModalTarget({ mode: 'create' })
  }, [])

  const handleConfirmStatusChange = async () => {
    if (pendingStatusAction === null) {
      return
    }

    const currentAction = pendingStatusAction
    const planLabel = `${currentAction.plan.name}（${currentAction.plan.code}）`

    try {
      await updateStatusMutation.mutateAsync({
        planId: currentAction.plan.plan_id,
        data: { status: currentAction.nextStatus },
      })
      setPendingStatusAction(null)
      const statusVerb = currentAction.nextStatus === PlanStatus.disabled ? '停用' : '启用'
      setFeedback({
        status: 'success',
        message: `已${statusVerb}功能套餐「${planLabel}」`,
      })
      await refreshPlansList()
    } catch (error) {
      setPendingStatusAction(null)
      const resolution = resolvePlanStatusActionError(error)
      if (resolution === null) {
        return
      }
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })
      if (resolution.shouldRefreshList) {
        void refreshPlansList()
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<PlanListItem>[]>(
    () => [
      {
        id: 'code',
        header: '编码',
        isRowHeader: true,
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (plan) => plan.code,
      },
      {
        id: 'name',
        header: '名称',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (plan) => plan.name,
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (plan) => {
          const isEnabled = plan.status === PlanStatus.enabled
          return <ProStatusDot tone={isEnabled ? 'success' : 'danger'} label={isEnabled ? '启用' : '停用'} />
        },
      },
      {
        id: 'permission_count',
        header: '功能权限数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => formatNumber(plan.permission_count),
      },
      {
        id: 'max_users',
        header: '最大用户数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => formatNumber(plan.quotas.max_users),
      },
      {
        id: 'storage_quota_gb',
        header: '存储配额',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => `${formatNumber(plan.quotas.storage_quota_gb)} GB`,
      },
      {
        id: 'max_concurrent_tasks',
        header: '并发任务数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => formatNumber(plan.quotas.max_concurrent_tasks),
      },
      {
        id: 'ai_monthly_token_quota',
        header: 'AI 月度 Token',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => formatNumber(plan.quotas.ai_monthly_token_quota),
      },
      {
        id: 'ai_requests_per_user_per_minute',
        header: 'AI 频率上限',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => `${formatNumber(plan.quotas.ai_requests_per_user_per_minute)} 次/分`,
      },
      {
        id: 'analysis_quotas',
        header: '分析配额（Q55）',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => {
          const summary = `项目 ${formatNumber(plan.quotas.max_analysis_projects)} · 并发 ${formatNumber(plan.quotas.max_analysis_concurrent_runs)} · 调度 ${formatNumber(plan.quotas.max_analysis_schedules)} · 外链 ${formatNumber(plan.quotas.max_analysis_share_links)} · 留存 ${formatNumber(plan.quotas.analysis_history_retention_days)} 天`
          return (
            <span className="inline-block max-w-[380px] truncate align-middle text-xs text-foreground" title={summary}>
              {summary}
            </span>
          )
        },
      },
      {
        id: 'tenant_count',
        header: '绑定租户数',
        cellClassName: 'whitespace-nowrap tabular-nums',
        cell: (plan) => formatNumber(plan.tenant_count),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'whitespace-nowrap',
        cell: (plan) => <span className="text-muted tabular-nums">{formatDateTime(plan.updated_at)}</span>,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: (plan) => {
          const isEnabled = plan.status === PlanStatus.enabled
          const actions: ProRowActionItem[] = []
          if (canUpdatePlan) {
            actions.push({
              key: 'edit',
              label: '编辑',
              onPress: () => {
                setFeedback(null)
                setModalTarget({ mode: 'edit', planId: plan.plan_id })
              },
            })
          }
          if (canUpdateStatus) {
            actions.push({
              key: 'status',
              label: isEnabled ? '停用' : '启用',
              tone: isEnabled ? 'danger' : 'link',
              onPress: () => {
                setFeedback(null)
                setPendingStatusAction({
                  plan,
                  nextStatus: isEnabled ? PlanStatus.disabled : PlanStatus.enabled,
                })
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canUpdatePlan, canUpdateStatus],
  )

  return (
    <div className="flex flex-col gap-3">
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="功能套餐"
        description="管理平台功能套餐、功能权限上限与资源配额配置"
        ariaLabel="功能套餐列表"
        minTableWidthClassName="min-w-[1440px]"
        columns={columns}
        data={items}
        getRowId={(plan) => plan.plan_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个套餐`}
        isLoading={listQuery.isPending}
        loadingText="正在加载功能套餐列表…"
        isFetching={listQuery.isFetching}
        errorMessage={listQuery.isError ? resolvePlanListError(listQuery.error) : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        primaryActions={
          <Can permission={PLAN_PERMISSIONS.create}>
            <Button variant="primary" onPress={handleOpenCreate}>
              <Plus className="size-3.5" aria-hidden="true" />
              新建套餐
            </Button>
          </Can>
        }
        pagination={{
          page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: PLANS_PAGE_SIZE_OPTIONS,
          onChange: onPaginationChange,
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Package className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无功能套餐数据</p>
            <p className="text-xs text-muted">
              {page > 1 ? '当前页暂无记录，可返回第 1 页查看。' : '当前列表为空，可新建功能套餐或重新加载。'}
            </p>
            <div className="mt-1 flex items-center gap-2">
              {page > 1 ? (
                <Button
                  size="sm"
                  variant="primary"
                  onPress={() => {
                    onPaginationChange({ page: 1, page_size: pageSize })
                  }}
                >
                  返回第 1 页
                </Button>
              ) : (
                <Can permission={PLAN_PERMISSIONS.create}>
                  <Button size="sm" variant="primary" onPress={handleOpenCreate}>
                    新建套餐
                  </Button>
                </Can>
              )}
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  void listQuery.refetch()
                }}
              >
                重新加载
              </Button>
            </div>
          </div>
        }
      />

      <PlanFormModal
        target={modalTarget}
        onClose={() => {
          setModalTarget(null)
        }}
        onListStale={() => {
          void refreshPlansList()
        }}
        onSuccess={({ mode, plan }) => {
          setModalTarget(null)
          const verb = mode === 'create' ? '创建' : '更新'
          setFeedback({
            status: 'success',
            message: `已${verb}功能套餐「${plan.name}（${plan.code}）」`,
          })
          void refreshPlansList()
        }}
      />

      <PlanStatusConfirmDialog
        action={pendingStatusAction}
        isSubmitting={updateStatusMutation.isPending}
        onCancel={() => {
          if (!updateStatusMutation.isPending) {
            setPendingStatusAction(null)
          }
        }}
        onConfirm={() => {
          void handleConfirmStatusChange()
        }}
      />
    </div>
  )
}
