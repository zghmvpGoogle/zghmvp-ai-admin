import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, Plus } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useStore } from 'zustand'

import { PlatformApprovalActionInput, TenantDisplayStatus, type TenantListItem } from '@/api/generated/model'
import {
  getGetTenantProvisioningQueryKey,
  getListTenantsQueryKey,
  useAbandonTenantProvisioning,
  useDisableTenant,
  useEnableTenant,
  useListTenants,
  useRetryTenantProvisioning,
  useUpdateTenantExpiry,
  useUpdateTenantPlan,
  type getTenantProvisioningResponse,
  type listTenantsResponse,
} from '@/api/generated/react-query/tenants/tenants'
import { Can, hasPermission } from '@/components/common/Can'
import { ProRowActions, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { CreateApprovalModal, type CreateApprovalTarget } from '@/features/approvals/components/CreateApprovalModal'
import { ChangeTenantExpiryModal } from '@/features/tenants/components/ChangeTenantExpiryModal'
import { ChangeTenantPlanModal } from '@/features/tenants/components/ChangeTenantPlanModal'
import { CreateTenantModal, type CreateTenantSuccessResult } from '@/features/tenants/components/CreateTenantModal'
import {
  InitialAdminPasswordModal,
  type InitialAdminPasswordPayload,
} from '@/features/tenants/components/InitialAdminPasswordModal'
import {
  TenantProvisioningModal,
  type ProvisioningModalFeedback,
} from '@/features/tenants/components/TenantProvisioningModal'
import { TenantStatusBadge } from '@/features/tenants/components/TenantStatusBadge'
import {
  TenantStatusConfirmDialog,
  type TenantStatusConfirmAction,
} from '@/features/tenants/components/TenantStatusConfirmDialog'
import { TENANT_PERMISSIONS, TENANTS_PAGE_SIZE_OPTIONS } from '@/features/tenants/constants'
import { countCompletedProvisioningSteps } from '@/features/tenants/utils/provisioning-helpers'
import {
  resolveTenantActionError,
  resolveTenantListError,
  type TenantActionErrorResolution,
} from '@/features/tenants/utils/tenant-errors'
import { getTenantLifecycleActionVisibility } from '@/features/tenants/utils/tenant-status'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TenantsPageProps {
  page: number
  pageSize: number
  initialProvisioningTenantId?: string
  sessionManager?: SessionManager
  headerActions?: ReactNode
  onPaginationChange: (next: { page: number; page_size: number }) => void
}

interface PageFeedback {
  status: 'success' | 'danger'
  message: string
}

export function TenantsPage({
  page,
  pageSize,
  initialProvisioningTenantId,
  sessionManager = defaultSessionManager,
  headerActions,
  onPaginationChange,
}: TenantsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false)
  const [oneTimePasswordPayload, setOneTimePasswordPayload] = useState<InitialAdminPasswordPayload | null>(null)
  const oneTimePasswordBoxRef = useRef<{ password: string | null }>({ password: null })
  const provisioningGenerationRef = useRef<Map<string, number>>(new Map())
  const supersededTaskIdsRef = useRef<Map<string, Set<string>>>(new Map())
  const [provisioningTarget, setProvisioningTarget] = useState<TenantListItem | null>(null)
  const [modalFeedback, setModalFeedback] = useState<ProvisioningModalFeedback | null>(null)
  const [confirmAction, setConfirmAction] = useState<TenantStatusConfirmAction | null>(null)
  const [planTarget, setPlanTarget] = useState<TenantListItem | null>(null)
  const [expiryTarget, setExpiryTarget] = useState<TenantListItem | null>(null)
  const [deleteApprovalTarget, setDeleteApprovalTarget] = useState<CreateApprovalTarget | null>(null)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  useEffect(() => {
    const passwordBox = oneTimePasswordBoxRef.current
    return () => {
      passwordBox.password = null
    }
  }, [])

  const readOneTimePassword = useCallback(() => oneTimePasswordBoxRef.current.password, [])

  const getProvisioningGeneration = useCallback(
    (tenantId: string) => provisioningGenerationRef.current.get(tenantId) ?? 0,
    [],
  )

  const isProvisioningTaskSuperseded = useCallback(
    (tenantId: string, taskId: string) => supersededTaskIdsRef.current.get(tenantId)?.has(taskId) === true,
    [],
  )

  const bumpProvisioningGeneration = useCallback(
    (tenantId: string, options?: { supersededTaskId?: string | null; activeTaskId?: string | null }) => {
      const next = (provisioningGenerationRef.current.get(tenantId) ?? 0) + 1
      provisioningGenerationRef.current.set(tenantId, next)

      const supersededSet = supersededTaskIdsRef.current.get(tenantId) ?? new Set<string>()
      if (options?.supersededTaskId && options.supersededTaskId !== options.activeTaskId) {
        supersededSet.add(options.supersededTaskId)
        supersededTaskIdsRef.current.set(tenantId, supersededSet)
      }
      if (options?.activeTaskId) {
        supersededSet.delete(options.activeTaskId)
      }
    },
    [],
  )

  const disableMutation = useDisableTenant()
  const enableMutation = useEnableTenant()
  const updatePlanMutation = useUpdateTenantPlan()
  const updateExpiryMutation = useUpdateTenantExpiry()
  const retryProvisioningMutation = useRetryTenantProvisioning()
  // 回调只依赖稳定的 mutateAsync：useMutation 每次渲染返回新对象，依赖整个对象会让表格列定义每次渲染都变、单元格重挂（#234）
  const retryTenantProvisioning = retryProvisioningMutation.mutateAsync
  const abandonProvisioningMutation = useAbandonTenantProvisioning()

  const isConfirmMutating =
    disableMutation.isPending || enableMutation.isPending || abandonProvisioningMutation.isPending
  const isAnyWritePending =
    isConfirmMutating ||
    updatePlanMutation.isPending ||
    updateExpiryMutation.isPending ||
    retryProvisioningMutation.isPending

  const listQuery = useListTenants(
    { page, page_size: pageSize },
    {
      query: {
        refetchOnWindowFocus: !isAnyWritePending,
        refetchOnReconnect: !isAnyWritePending,
      },
    },
  )

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: TenantListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? pageSize

  const canReadPerm = hasPermission(permissions, TENANT_PERMISSIONS.read)
  const canRetryPerm = hasPermission(permissions, TENANT_PERMISSIONS.retryProvisioning)
  const canAbandonPerm = hasPermission(permissions, TENANT_PERMISSIONS.abandon)
  const canUpdateStatus = hasPermission(permissions, TENANT_PERMISSIONS.updateStatus)
  const canUpdatePlanPerm = hasPermission(permissions, TENANT_PERMISSIONS.updatePlan)
  const canUpdateExpiryPerm = hasPermission(permissions, TENANT_PERMISSIONS.updateExpiry)
  const canDeletePerm = hasPermission(permissions, TENANT_PERMISSIONS.delete)

  const [dismissedInitialProvisioningId, setDismissedInitialProvisioningId] = useState<string | null>(null)
  const initialProvisioningTenant =
    provisioningTarget === null &&
    initialProvisioningTenantId !== undefined &&
    dismissedInitialProvisioningId !== initialProvisioningTenantId
      ? (items.find((item) => item.tenant_id === initialProvisioningTenantId) ?? null)
      : null

  const activeProvisioningTenant =
    provisioningTarget !== null
      ? (items.find((item) => item.tenant_id === provisioningTarget.tenant_id) ?? provisioningTarget)
      : initialProvisioningTenant

  const refreshTenantsList = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: getListTenantsQueryKey() })
  }, [queryClient])

  const refreshProvisioningProgress = useCallback(
    async (tenantId: string) => {
      await queryClient.invalidateQueries({ queryKey: getGetTenantProvisioningQueryKey(tenantId) })
    },
    [queryClient],
  )

  const cancelInFlightListQueries = useCallback(async () => {
    await queryClient.cancelQueries({ queryKey: getListTenantsQueryKey() })
  }, [queryClient])

  const cancelInFlightProvisioningQueries = useCallback(
    async (tenantId: string) => {
      await queryClient.cancelQueries({ queryKey: getGetTenantProvisioningQueryKey(tenantId) })
    },
    [queryClient],
  )

  const patchTenantRow = useCallback(
    (updated: TenantListItem) => {
      queryClient.setQueriesData<listTenantsResponse>({ queryKey: getListTenantsQueryKey() }, (previous) => {
        if (!previous || previous.status !== 200) {
          return previous
        }
        return {
          ...previous,
          data: {
            ...previous.data,
            items: previous.data.items.map((item) => (item.tenant_id === updated.tenant_id ? updated : item)),
          },
        }
      })
    },
    [queryClient],
  )

  const runTenantWrite = useCallback(
    async <TResult extends { status: number }>(execute: () => Promise<TResult>): Promise<TResult> => {
      // 写前与落缓存前双次取消在途 listTenants GET（透传 AbortSignal），确保旧列表快照绝不回滚写操作结果
      await cancelInFlightListQueries()
      const response = await execute()
      if (response.status >= 200 && response.status < 300) {
        await cancelInFlightListQueries()
      }
      return response
    },
    [cancelInFlightListQueries],
  )

  const applyFatalErrorResolution = useCallback(
    (
      resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>,
      options?: { tenantId?: string; keepProvisioningModalOnConflict?: boolean },
    ) => {
      setConfirmAction(null)
      setPlanTarget(null)
      setExpiryTarget(null)
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })

      if (resolution.kind === 'not_found') {
        setProvisioningTarget(null)
        setModalFeedback(null)
        if (options?.tenantId) {
          queryClient.removeQueries({ queryKey: getGetTenantProvisioningQueryKey(options.tenantId) })
        }
        void refreshTenantsList()
        return
      }

      if (options?.keepProvisioningModalOnConflict && provisioningTarget !== null) {
        setModalFeedback({
          status: 'danger',
          message: resolution.message,
        })
        if (options.tenantId) {
          void refreshProvisioningProgress(options.tenantId)
        }
      }
      void refreshTenantsList()
    },
    [provisioningTarget, queryClient, refreshProvisioningProgress, refreshTenantsList],
  )

  const handleCreateTenantSuccess = (result: CreateTenantSuccessResult) => {
    setIsCreateModalOpen(false)
    setModalFeedback(null)
    setFeedback({
      status: 'success',
      message: `已提交租户「${result.tenant.name}」（${result.tenant.code}）的开通任务`,
    })

    bumpProvisioningGeneration(result.tenant.tenant_id, { activeTaskId: result.provisioning.task_id })
    void (async () => {
      await cancelInFlightProvisioningQueries(result.tenant.tenant_id)
      await cancelInFlightListQueries()
      await refreshTenantsList()
    })()

    if (result.initialAdminPassword !== null && result.newAdminInfo !== null) {
      oneTimePasswordBoxRef.current.password = result.initialAdminPassword
      setOneTimePasswordPayload({
        tenant: result.tenant,
        adminUsername: result.newAdminInfo.username,
        adminDisplayName: result.newAdminInfo.displayName,
      })
      return
    }

    setProvisioningTarget(result.tenant)
  }

  const handleCloseOneTimePasswordModal = () => {
    const nextTenant = oneTimePasswordPayload?.tenant ?? null
    // 同步原地擦除可变 ref 盒中的明文密码，确保关闭后 DOM、current/alternate Fiber 均无残留
    oneTimePasswordBoxRef.current.password = null
    setOneTimePasswordPayload(null)
    if (nextTenant !== null) {
      setModalFeedback(null)
      setProvisioningTarget(nextTenant)
    }
  }

  const handleCloseProvisioningModal = () => {
    const closedTenantId = activeProvisioningTenant?.tenant_id ?? null
    setProvisioningTarget(null)
    if (initialProvisioningTenantId !== undefined) {
      setDismissedInitialProvisioningId(initialProvisioningTenantId)
    }
    setModalFeedback(null)

    if (closedTenantId !== null) {
      bumpProvisioningGeneration(closedTenantId)
      void (async () => {
        await cancelInFlightProvisioningQueries(closedTenantId)
        queryClient.removeQueries({ queryKey: getGetTenantProvisioningQueryKey(closedTenantId) })
        await cancelInFlightListQueries()
        await refreshTenantsList()
      })()
    }
  }

  const handleRetryProvisioning = useCallback(
    async (tenant: TenantListItem) => {
      const tenantLabel = `「${tenant.name}」（${tenant.code}）`
      setFeedback(null)
      setModalFeedback(null)

      const previousCached = queryClient.getQueryData<getTenantProvisioningResponse>(
        getGetTenantProvisioningQueryKey(tenant.tenant_id),
      )
      const previousTaskId = previousCached?.status === 200 ? previousCached.data.task_id : null

      try {
        bumpProvisioningGeneration(tenant.tenant_id)
        await cancelInFlightProvisioningQueries(tenant.tenant_id)
        const response = await runTenantWrite(() => retryTenantProvisioning({ tenantId: tenant.tenant_id }))

        if (response.status === 202) {
          bumpProvisioningGeneration(tenant.tenant_id, {
            supersededTaskId: previousTaskId,
            activeTaskId: response.data.task_id,
          })
          await cancelInFlightProvisioningQueries(tenant.tenant_id)
          const nextCompletedSteps = countCompletedProvisioningSteps(response.data.steps)
          const updatedSnapshot: TenantListItem = {
            ...tenant,
            status: response.data.status,
            provisioning: {
              completed_steps: nextCompletedSteps,
              total_steps: response.data.steps.length,
            },
          }
          patchTenantRow(updatedSnapshot)
          queryClient.setQueryData<getTenantProvisioningResponse>(getGetTenantProvisioningQueryKey(tenant.tenant_id), {
            status: 200,
            data: response.data,
            headers: response.headers,
          })
          setProvisioningTarget(updatedSnapshot)
          setFeedback({
            status: 'success',
            message: `已重新投递租户${tenantLabel}的开通任务`,
          })
          void refreshTenantsList()
        }
      } catch (error) {
        const resolution = resolveTenantActionError(error)
        if (resolution === null) {
          return
        }
        if (resolution.shouldRefreshList) {
          applyFatalErrorResolution(resolution, {
            tenantId: tenant.tenant_id,
            keepProvisioningModalOnConflict: true,
          })
          return
        }
        setFeedback({
          status: 'danger',
          message: resolution.message,
        })
        if (provisioningTarget?.tenant_id === tenant.tenant_id) {
          setModalFeedback({
            status: 'danger',
            message: resolution.message,
          })
        }
      }
    },
    [
      applyFatalErrorResolution,
      bumpProvisioningGeneration,
      cancelInFlightProvisioningQueries,
      patchTenantRow,
      provisioningTarget?.tenant_id,
      queryClient,
      refreshTenantsList,
      retryTenantProvisioning,
      runTenantWrite,
    ],
  )

  const handleConfirmStatusChange = async () => {
    if (confirmAction === null) {
      return
    }

    const currentAction = confirmAction
    const tenantLabel = `「${currentAction.tenant.name}」（${currentAction.tenant.code}）`

    try {
      if (currentAction.type === 'abandon') {
        const response = await runTenantWrite(() =>
          abandonProvisioningMutation.mutateAsync({ tenantId: currentAction.tenant.tenant_id }),
        )

        setConfirmAction(null)
        if (response.status === 204) {
          if (provisioningTarget?.tenant_id === currentAction.tenant.tenant_id) {
            setProvisioningTarget(null)
            setModalFeedback(null)
          }
          queryClient.removeQueries({
            queryKey: getGetTenantProvisioningQueryKey(currentAction.tenant.tenant_id),
          })
          setFeedback({
            status: 'success',
            message: `已放弃开通租户${tenantLabel}，并清理租户数据库与登记`,
          })
          void refreshTenantsList()
        }
        return
      }

      const response = await runTenantWrite(() =>
        currentAction.type === 'disable'
          ? disableMutation.mutateAsync({ tenantId: currentAction.tenant.tenant_id })
          : enableMutation.mutateAsync({ tenantId: currentAction.tenant.tenant_id }),
      )

      setConfirmAction(null)
      if (response.status === 200) {
        patchTenantRow(response.data)
        const verb = currentAction.type === 'disable' ? '停用' : '启用'
        setFeedback({
          status: 'success',
          message: `已${verb}租户${tenantLabel}`,
        })
      }
    } catch (error) {
      setConfirmAction(null)
      const resolution = resolveTenantActionError(error)
      if (resolution === null) {
        return
      }
      if (resolution.shouldRefreshList) {
        applyFatalErrorResolution(resolution, {
          tenantId: currentAction.tenant.tenant_id,
          keepProvisioningModalOnConflict: currentAction.type === 'abandon',
        })
        return
      }
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })
      if (currentAction.type === 'abandon' && provisioningTarget?.tenant_id === currentAction.tenant.tenant_id) {
        setModalFeedback({
          status: 'danger',
          message: resolution.message,
        })
      }
    }
  }

  const handleProvisioningProgressSynced = useCallback(
    (tenantId: string, nextStatus: TenantDisplayStatus, completedSteps: number, statusChanged: boolean) => {
      queryClient.setQueriesData<listTenantsResponse>({ queryKey: getListTenantsQueryKey() }, (previous) => {
        if (!previous || previous.status !== 200) {
          return previous
        }
        return {
          ...previous,
          data: {
            ...previous.data,
            items: previous.data.items.map((item) => {
              if (item.tenant_id !== tenantId) {
                return item
              }
              return {
                ...item,
                status: nextStatus,
                provisioning: {
                  ...item.provisioning,
                  completed_steps: completedSteps,
                },
              }
            }),
          },
        }
      })

      setProvisioningTarget((prev) => {
        if (prev === null || prev.tenant_id !== tenantId) {
          return prev
        }
        return {
          ...prev,
          status: nextStatus,
          provisioning: {
            ...prev.provisioning,
            completed_steps: completedSteps,
          },
        }
      })

      if (statusChanged) {
        void refreshTenantsList()
      }
    },
    [queryClient, refreshTenantsList],
  )

  const handleProvisioningNotFound = useCallback(
    (tenantId: string, message: string) => {
      setProvisioningTarget((prev) => (prev?.tenant_id === tenantId ? null : prev))
      setModalFeedback(null)
      queryClient.removeQueries({ queryKey: getGetTenantProvisioningQueryKey(tenantId) })
      setFeedback({
        status: 'danger',
        message,
      })
      void refreshTenantsList()
    },
    [queryClient, refreshTenantsList],
  )

  const handleSubmitPlanChange = async (tenant: TenantListItem, planId: string) => {
    const response = await runTenantWrite(() =>
      updatePlanMutation.mutateAsync({
        tenantId: tenant.tenant_id,
        data: { plan_id: planId },
      }),
    )
    if (response.status === 200) {
      patchTenantRow(response.data)
      setPlanTarget(null)
      setFeedback({
        status: 'success',
        message: `已将租户「${tenant.name}」（${tenant.code}）的套餐修改为「${response.data.plan.name}」`,
      })
    }
  }

  const handleSubmitExpiryChange = async (tenant: TenantListItem, expiresAt: string | null) => {
    const response = await runTenantWrite(() =>
      updateExpiryMutation.mutateAsync({
        tenantId: tenant.tenant_id,
        data: { expires_at: expiresAt },
      }),
    )
    if (response.status === 200) {
      patchTenantRow(response.data)
      setExpiryTarget(null)
      const expiryLabel = formatDateTime(response.data.expires_at, { emptyText: '不到期' })
      setFeedback({
        status: 'success',
        message: `已将租户「${tenant.name}」（${tenant.code}）的到期时间更新为「${expiryLabel}」`,
      })
    }
  }

  const columns = useMemo<readonly ProTableColumn<TenantListItem>[]>(
    () => [
      {
        id: 'code',
        header: '租户编码',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'font-mono font-medium whitespace-nowrap text-foreground',
        cell: (tenant) => tenant.code,
      },
      {
        id: 'name',
        header: '名称',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (tenant) => tenant.name,
      },
      {
        id: 'plan',
        header: '绑定套餐',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => (
          <div className="flex flex-col leading-tight">
            <span className="text-foreground">{tenant.plan.name}</span>
            <span className="font-mono text-xs text-muted">{tenant.plan.code}</span>
          </div>
        ),
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => <TenantStatusBadge status={tenant.status} />,
      },
      {
        id: 'schema_revision',
        header: '当前库迁移版本',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => (
          <span className="font-mono text-xs text-muted tabular-nums">{tenant.schema_revision ?? EMPTY_DISPLAY}</span>
        ),
      },
      {
        id: 'provisioning',
        header: '开通进度',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => (
          <span className="text-xs text-foreground tabular-nums">
            第 {formatNumber(tenant.provisioning.completed_steps)} 步 / 共{' '}
            {formatNumber(tenant.provisioning.total_steps)} 步
          </span>
        ),
      },
      {
        id: 'expires_at',
        header: '到期时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => (
          <span className="text-xs text-muted tabular-nums">
            {formatDateTime(tenant.expires_at, { emptyText: '不到期' })}
          </span>
        ),
      },
      {
        id: 'created_at',
        header: '创建时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => <span className="text-xs text-muted tabular-nums">{formatDateTime(tenant.created_at)}</span>,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (tenant) => {
          const visibility = getTenantLifecycleActionVisibility(tenant.status)
          const actions: ProRowActionItem[] = []

          if (visibility.canViewProvisioning && canReadPerm) {
            actions.push({
              key: 'view_provisioning',
              label: '查看进度',
              onPress: () => {
                setFeedback(null)
                setModalFeedback(null)
                setProvisioningTarget(tenant)
              },
            })
          }
          if (visibility.canRetryProvisioning && canRetryPerm) {
            actions.push({
              key: 'retry_provisioning',
              label: '续跑',
              disabled: isAnyWritePending,
              onPress: () => {
                void handleRetryProvisioning(tenant)
              },
            })
          }
          if (visibility.canAbandonProvisioning && canAbandonPerm) {
            actions.push({
              key: 'abandon_provisioning',
              label: '放弃开通',
              tone: 'danger',
              disabled: isAnyWritePending,
              onPress: () => {
                setFeedback(null)
                setConfirmAction({ type: 'abandon', tenant })
              },
            })
          }
          if (visibility.canUpdatePlan && canUpdatePlanPerm) {
            actions.push({
              key: 'update_plan',
              label: '改套餐',
              onPress: () => {
                setFeedback(null)
                setPlanTarget(tenant)
              },
            })
          }
          if (visibility.canUpdateExpiry && canUpdateExpiryPerm) {
            actions.push({
              key: 'update_expiry',
              label: '改到期',
              onPress: () => {
                setFeedback(null)
                setExpiryTarget(tenant)
              },
            })
          }
          if (visibility.canDisable && canUpdateStatus) {
            actions.push({
              key: 'disable',
              label: '停用',
              tone: 'danger',
              onPress: () => {
                setFeedback(null)
                setConfirmAction({ type: 'disable', tenant })
              },
            })
          }
          if (visibility.canEnable && canUpdateStatus) {
            actions.push({
              key: 'enable',
              label: '启用',
              onPress: () => {
                setFeedback(null)
                setConfirmAction({ type: 'enable', tenant })
              },
            })
          }
          if (tenant.status === TenantDisplayStatus.disabled && canDeletePerm) {
            actions.push({
              key: 'delete_tenant',
              label: '申请删除',
              tone: 'danger',
              disabled: isAnyWritePending,
              onPress: () => {
                setFeedback(null)
                setDeleteApprovalTarget({
                  surface: 'platform',
                  action: PlatformApprovalActionInput.delete_tenant,
                  targetId: tenant.tenant_id,
                  targetLabel: `${tenant.name}（${tenant.code}）`,
                })
              },
            })
          }

          return <ProRowActions items={actions} />
        },
      },
    ],
    [
      canAbandonPerm,
      canDeletePerm,
      canReadPerm,
      canRetryPerm,
      canUpdateExpiryPerm,
      canUpdatePlanPerm,
      canUpdateStatus,
      handleRetryProvisioning,
      isAnyWritePending,
    ],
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
        title="租户管理"
        description="管理平台已登记租户的运行状态、绑定功能套餐与到期时间"
        ariaLabel="租户列表"
        minTableWidthClassName="min-w-[1080px]"
        columns={columns}
        data={items}
        getRowId={(tenant) => tenant.tenant_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个租户`}
        isLoading={listQuery.isPending}
        loadingText="正在加载租户列表…"
        isFetching={listQuery.isFetching}
        isRefreshDisabled={isAnyWritePending}
        errorMessage={listQuery.isError ? resolveTenantListError(listQuery.error) : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        secondaryActions={headerActions}
        primaryActions={
          <Can permission={TENANT_PERMISSIONS.create}>
            <Button
              size="sm"
              variant="primary"
              isDisabled={isAnyWritePending}
              onPress={() => {
                setFeedback(null)
                setIsCreateModalOpen(true)
              }}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              开通租户
            </Button>
          </Can>
        }
        pagination={{
          page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: TENANTS_PAGE_SIZE_OPTIONS,
          onChange: onPaginationChange,
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <Building2 className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无租户数据</p>
            <p className="text-xs text-muted">
              {page > 1 ? '当前页暂无记录，可返回第 1 页查看。' : '当前列表为空，可点击下方按钮重新加载。'}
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
              ) : null}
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

      <CreateTenantModal
        isOpen={isCreateModalOpen}
        onClose={() => {
          setIsCreateModalOpen(false)
        }}
        onSuccess={handleCreateTenantSuccess}
      />

      <InitialAdminPasswordModal
        payload={oneTimePasswordPayload}
        readPassword={readOneTimePassword}
        onClose={handleCloseOneTimePasswordModal}
      />

      <TenantProvisioningModal
        tenant={activeProvisioningTenant}
        actionFeedback={modalFeedback}
        isRetrying={retryProvisioningMutation.isPending}
        isAbandoning={abandonProvisioningMutation.isPending}
        sseClient={sessionManager.sseClient}
        getRequestGeneration={getProvisioningGeneration}
        isTaskSuperseded={isProvisioningTaskSuperseded}
        onClose={handleCloseProvisioningModal}
        onClearActionFeedback={() => {
          setModalFeedback(null)
        }}
        onRetry={(tenant) => {
          void handleRetryProvisioning(tenant)
        }}
        onRequestAbandon={(tenant) => {
          setModalFeedback(null)
          setConfirmAction({ type: 'abandon', tenant })
        }}
        onProgressSynced={handleProvisioningProgressSynced}
        onNotFound={handleProvisioningNotFound}
      />

      <TenantStatusConfirmDialog
        action={confirmAction}
        isSubmitting={isConfirmMutating}
        onCancel={() => {
          if (!isConfirmMutating) {
            setConfirmAction(null)
          }
        }}
        onConfirm={() => {
          void handleConfirmStatusChange()
        }}
      />

      <ChangeTenantPlanModal
        tenant={planTarget}
        isSubmitting={updatePlanMutation.isPending}
        onClose={() => {
          if (!updatePlanMutation.isPending) {
            setPlanTarget(null)
          }
        }}
        onSubmit={handleSubmitPlanChange}
        onFatalError={applyFatalErrorResolution}
      />

      <ChangeTenantExpiryModal
        tenant={expiryTarget}
        isSubmitting={updateExpiryMutation.isPending}
        onClose={() => {
          if (!updateExpiryMutation.isPending) {
            setExpiryTarget(null)
          }
        }}
        onSubmit={handleSubmitExpiryChange}
        onFatalError={applyFatalErrorResolution}
      />

      <CreateApprovalModal
        key={deleteApprovalTarget ? `del-tenant:${deleteApprovalTarget.action}` : 'del-tenant-closed'}
        target={deleteApprovalTarget}
        onClose={() => {
          setDeleteApprovalTarget(null)
        }}
        onCreated={(created) => {
          setFeedback({
            status: 'success',
            message: `已提交删除租户高危审批单（${created.approval_id}）`,
          })
          void refreshTenantsList()
        }}
      />
    </div>
  )
}
