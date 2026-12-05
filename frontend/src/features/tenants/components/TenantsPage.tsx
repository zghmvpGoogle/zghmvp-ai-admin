import { Alert, Button, Card, CloseButton, ListBox, Pagination, Select, Spinner, Table } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, Plus, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { useStore } from 'zustand'

import type { TenantDisplayStatus, TenantListItem } from '@/api/generated/model'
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
import { Can, hasPermission } from '@/components/common'
import { ChangeTenantExpiryModal } from '@/features/tenants/components/ChangeTenantExpiryModal'
import { ChangeTenantPlanModal } from '@/features/tenants/components/ChangeTenantPlanModal'
import { CreateTenantDrawer, type CreateTenantSuccessResult } from '@/features/tenants/components/CreateTenantDrawer'
import {
  InitialAdminPasswordModal,
  type InitialAdminPasswordPayload,
} from '@/features/tenants/components/InitialAdminPasswordModal'
import {
  TenantProvisioningDrawer,
  type ProvisioningDrawerFeedback,
} from '@/features/tenants/components/TenantProvisioningDrawer'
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
  sessionManager?: SessionManager
  headerActions?: ReactNode
  onPaginationChange: (next: { page: number; page_size: number }) => void
}

interface PageFeedback {
  status: 'success' | 'danger'
  message: string
}

type PaginationToken = number | 'ellipsis-left' | 'ellipsis-right'

function buildPaginationTokens(currentPage: number, totalPages: number): PaginationToken[] {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, index) => index + 1)
  }

  const tokens: PaginationToken[] = [1]
  if (currentPage > 3) {
    tokens.push('ellipsis-left')
  }

  const start = Math.max(2, currentPage - 1)
  const end = Math.min(totalPages - 1, currentPage + 1)
  for (let pageNumber = start; pageNumber <= end; pageNumber += 1) {
    tokens.push(pageNumber)
  }

  if (currentPage < totalPages - 2) {
    tokens.push('ellipsis-right')
  }

  tokens.push(totalPages)
  return tokens
}

export function TenantsPage({
  page,
  pageSize,
  sessionManager = defaultSessionManager,
  headerActions,
  onPaginationChange,
}: TenantsPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [isCreateDrawerOpen, setIsCreateDrawerOpen] = useState(false)
  const [oneTimePasswordPayload, setOneTimePasswordPayload] = useState<InitialAdminPasswordPayload | null>(null)
  const oneTimePasswordBoxRef = useRef<{ password: string | null }>({ password: null })
  const provisioningGenerationRef = useRef<Map<string, number>>(new Map())
  const supersededTaskIdsRef = useRef<Map<string, Set<string>>>(new Map())
  const [provisioningTarget, setProvisioningTarget] = useState<TenantListItem | null>(null)
  const [drawerFeedback, setDrawerFeedback] = useState<ProvisioningDrawerFeedback | null>(null)
  const [confirmAction, setConfirmAction] = useState<TenantStatusConfirmAction | null>(null)
  const [planTarget, setPlanTarget] = useState<TenantListItem | null>(null)
  const [expiryTarget, setExpiryTarget] = useState<TenantListItem | null>(null)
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
  const totalPages = Math.max(1, Math.ceil(total / effectivePageSize))
  const paginationTokens = buildPaginationTokens(page, totalPages)

  const pageSizeOptions = TENANTS_PAGE_SIZE_OPTIONS.includes(pageSize as (typeof TENANTS_PAGE_SIZE_OPTIONS)[number])
    ? [...TENANTS_PAGE_SIZE_OPTIONS]
    : [...TENANTS_PAGE_SIZE_OPTIONS, pageSize].sort((a, b) => a - b)

  const canReadPerm = hasPermission(permissions, TENANT_PERMISSIONS.read)
  const canRetryPerm = hasPermission(permissions, TENANT_PERMISSIONS.retryProvisioning)
  const canAbandonPerm = hasPermission(permissions, TENANT_PERMISSIONS.abandon)
  const canUpdateStatus = hasPermission(permissions, TENANT_PERMISSIONS.updateStatus)
  const canUpdatePlanPerm = hasPermission(permissions, TENANT_PERMISSIONS.updatePlan)
  const canUpdateExpiryPerm = hasPermission(permissions, TENANT_PERMISSIONS.updateExpiry)

  const activeProvisioningTenant =
    provisioningTarget !== null
      ? (items.find((item) => item.tenant_id === provisioningTarget.tenant_id) ?? provisioningTarget)
      : null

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

  const runTenantWrite = async <TResult extends { status: number }>(
    execute: () => Promise<TResult>,
  ): Promise<TResult> => {
    // 写前与落缓存前双次取消在途 listTenants GET（透传 AbortSignal），确保旧列表快照绝不回滚写操作结果
    await cancelInFlightListQueries()
    const response = await execute()
    if (response.status >= 200 && response.status < 300) {
      await cancelInFlightListQueries()
    }
    return response
  }

  const applyFatalErrorResolution = (
    resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>,
    options?: { tenantId?: string; keepProvisioningDrawerOnConflict?: boolean },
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
      setDrawerFeedback(null)
      if (options?.tenantId) {
        queryClient.removeQueries({ queryKey: getGetTenantProvisioningQueryKey(options.tenantId) })
      }
      void refreshTenantsList()
      return
    }

    if (options?.keepProvisioningDrawerOnConflict && provisioningTarget !== null) {
      setDrawerFeedback({
        status: 'danger',
        message: resolution.message,
      })
      if (options.tenantId) {
        void refreshProvisioningProgress(options.tenantId)
      }
    }
    void refreshTenantsList()
  }

  const handleCreateTenantSuccess = (result: CreateTenantSuccessResult) => {
    setIsCreateDrawerOpen(false)
    setDrawerFeedback(null)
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
      setDrawerFeedback(null)
      setProvisioningTarget(nextTenant)
    }
  }

  const handleCloseProvisioningDrawer = () => {
    const closedTenantId = provisioningTarget?.tenant_id ?? null
    setProvisioningTarget(null)
    setDrawerFeedback(null)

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

  const handleRetryProvisioning = async (tenant: TenantListItem) => {
    const tenantLabel = `「${tenant.name}」（${tenant.code}）`
    setFeedback(null)
    setDrawerFeedback(null)

    const previousCached = queryClient.getQueryData<getTenantProvisioningResponse>(
      getGetTenantProvisioningQueryKey(tenant.tenant_id),
    )
    const previousTaskId = previousCached?.status === 200 ? previousCached.data.task_id : null

    try {
      bumpProvisioningGeneration(tenant.tenant_id)
      await cancelInFlightProvisioningQueries(tenant.tenant_id)
      const response = await runTenantWrite(() => retryProvisioningMutation.mutateAsync({ tenantId: tenant.tenant_id }))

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
          keepProvisioningDrawerOnConflict: true,
        })
        return
      }
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })
      if (provisioningTarget?.tenant_id === tenant.tenant_id) {
        setDrawerFeedback({
          status: 'danger',
          message: resolution.message,
        })
      }
    }
  }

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
            setDrawerFeedback(null)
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
          keepProvisioningDrawerOnConflict: currentAction.type === 'abandon',
        })
        return
      }
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })
      if (currentAction.type === 'abandon' && provisioningTarget?.tenant_id === currentAction.tenant.tenant_id) {
        setDrawerFeedback({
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
      setDrawerFeedback(null)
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

  const handlePageChange = (nextPage: number) => {
    const clampedPage = Math.min(Math.max(1, nextPage), totalPages)
    if (clampedPage === page) {
      return
    }
    onPaginationChange({ page: clampedPage, page_size: pageSize })
  }

  const handlePageSizeChange = (value: string | number | null) => {
    if (value === null) {
      return
    }
    const nextSize = Number.parseInt(String(value), 10)
    if (!Number.isSafeInteger(nextSize) || nextSize < 1 || nextSize === pageSize) {
      return
    }
    onPaginationChange({ page: 1, page_size: nextSize })
  }

  return (
    <div className="flex flex-col gap-3">
      <Card>
        <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-3">
          <div className="flex flex-col gap-0.5">
            <Card.Title className="text-base font-semibold text-foreground">租户管理</Card.Title>
            <Card.Description className="text-xs text-muted">
              管理平台已登记租户的运行状态、绑定功能套餐与到期时间
            </Card.Description>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            {listData !== undefined ? (
              <span className="text-xs text-muted tabular-nums">共 {formatNumber(total)} 个租户</span>
            ) : null}
            {headerActions}
            <Can permission={TENANT_PERMISSIONS.create}>
              <Button
                size="sm"
                variant="primary"
                isDisabled={isAnyWritePending}
                onPress={() => {
                  setFeedback(null)
                  setIsCreateDrawerOpen(true)
                }}
              >
                <Plus className="size-3.5" aria-hidden="true" />
                开通租户
              </Button>
            </Can>
            <Button
              size="sm"
              variant="outline"
              isDisabled={listQuery.isFetching || isAnyWritePending}
              onPress={() => {
                void listQuery.refetch()
              }}
            >
              <RefreshCw className={`size-3.5 ${listQuery.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
              刷新
            </Button>
          </div>
        </Card.Header>
      </Card>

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

      {listQuery.isPending ? (
        <Card>
          <Card.Content className="flex min-h-60 flex-col items-center justify-center gap-3 py-12">
            <Spinner size="md" />
            <p className="text-sm text-muted">正在加载租户列表…</p>
          </Card.Content>
        </Card>
      ) : listQuery.isError ? (
        <Card>
          <Card.Content className="py-6">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>加载失败</Alert.Title>
                <Alert.Description>{resolveTenantListError(listQuery.error)}</Alert.Description>
              </Alert.Content>
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  void listQuery.refetch()
                }}
              >
                重试
              </Button>
            </Alert>
          </Card.Content>
        </Card>
      ) : (
        <Table>
          <Table.ScrollContainer>
            <Table.Content aria-label="租户列表" className="min-w-[960px]">
              <Table.Header>
                <Table.Column id="code" isRowHeader className="px-2.5 whitespace-nowrap">
                  租户编码
                </Table.Column>
                <Table.Column id="name" className="px-2.5 whitespace-nowrap">
                  名称
                </Table.Column>
                <Table.Column id="plan" className="px-2.5 whitespace-nowrap">
                  绑定套餐
                </Table.Column>
                <Table.Column id="status" className="px-2.5 whitespace-nowrap">
                  状态
                </Table.Column>
                <Table.Column id="schema_revision" className="px-2.5 whitespace-nowrap">
                  当前库迁移版本
                </Table.Column>
                <Table.Column id="provisioning" className="px-2.5 whitespace-nowrap">
                  开通进度
                </Table.Column>
                <Table.Column id="expires_at" className="px-2.5 whitespace-nowrap">
                  到期时间
                </Table.Column>
                <Table.Column id="created_at" className="px-2.5 whitespace-nowrap">
                  创建时间
                </Table.Column>
                <Table.Column id="actions" className="px-2.5 whitespace-nowrap">
                  操作
                </Table.Column>
              </Table.Header>
              <Table.Body
                items={items}
                renderEmptyState={() => (
                  <div className="flex flex-col items-center justify-center gap-2 py-12 text-center">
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
                )}
              >
                {(tenant) => {
                  const visibility = getTenantLifecycleActionVisibility(tenant.status)
                  const hasVisibleRowAction =
                    (visibility.canViewProvisioning && canReadPerm) ||
                    (visibility.canRetryProvisioning && canRetryPerm) ||
                    (visibility.canAbandonProvisioning && canAbandonPerm) ||
                    (visibility.canDisable && canUpdateStatus) ||
                    (visibility.canEnable && canUpdateStatus) ||
                    (visibility.canUpdatePlan && canUpdatePlanPerm) ||
                    (visibility.canUpdateExpiry && canUpdateExpiryPerm)

                  return (
                    <Table.Row key={tenant.tenant_id} id={tenant.tenant_id}>
                      <Table.Cell className="px-2.5 font-mono font-medium whitespace-nowrap text-foreground">
                        {tenant.code}
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap text-foreground">{tenant.name}</Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <div className="flex flex-col leading-tight">
                          <span className="text-foreground">{tenant.plan.name}</span>
                          <span className="font-mono text-xs text-muted">{tenant.plan.code}</span>
                        </div>
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <TenantStatusBadge status={tenant.status} />
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <span className="font-mono text-xs text-muted tabular-nums">
                          {tenant.schema_revision ?? EMPTY_DISPLAY}
                        </span>
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <span className="text-xs text-foreground tabular-nums">
                          第 {formatNumber(tenant.provisioning.completed_steps)} 步 / 共{' '}
                          {formatNumber(tenant.provisioning.total_steps)} 步
                        </span>
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <span className="text-xs text-muted tabular-nums">
                          {formatDateTime(tenant.expires_at, { emptyText: '不到期' })}
                        </span>
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <span className="text-xs text-muted tabular-nums">{formatDateTime(tenant.created_at)}</span>
                      </Table.Cell>
                      <Table.Cell className="px-2.5 whitespace-nowrap">
                        <div className="flex flex-nowrap items-center gap-0.5">
                          {visibility.canViewProvisioning ? (
                            <Can permission={TENANT_PERMISSIONS.read}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-link"
                                onPress={() => {
                                  setFeedback(null)
                                  setDrawerFeedback(null)
                                  setProvisioningTarget(tenant)
                                }}
                              >
                                查看进度
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canRetryProvisioning ? (
                            <Can permission={TENANT_PERMISSIONS.retryProvisioning}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-link"
                                isDisabled={isAnyWritePending}
                                onPress={() => {
                                  void handleRetryProvisioning(tenant)
                                }}
                              >
                                续跑
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canAbandonProvisioning ? (
                            <Can permission={TENANT_PERMISSIONS.abandon}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-danger"
                                isDisabled={isAnyWritePending}
                                onPress={() => {
                                  setFeedback(null)
                                  setConfirmAction({ type: 'abandon', tenant })
                                }}
                              >
                                放弃开通
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canUpdatePlan ? (
                            <Can permission={TENANT_PERMISSIONS.updatePlan}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-link"
                                onPress={() => {
                                  setFeedback(null)
                                  setPlanTarget(tenant)
                                }}
                              >
                                改套餐
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canUpdateExpiry ? (
                            <Can permission={TENANT_PERMISSIONS.updateExpiry}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-link"
                                onPress={() => {
                                  setFeedback(null)
                                  setExpiryTarget(tenant)
                                }}
                              >
                                改到期
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canDisable ? (
                            <Can permission={TENANT_PERMISSIONS.updateStatus}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-danger"
                                onPress={() => {
                                  setFeedback(null)
                                  setConfirmAction({ type: 'disable', tenant })
                                }}
                              >
                                停用
                              </Button>
                            </Can>
                          ) : null}
                          {visibility.canEnable ? (
                            <Can permission={TENANT_PERMISSIONS.updateStatus}>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="px-1.5 text-link"
                                onPress={() => {
                                  setFeedback(null)
                                  setConfirmAction({ type: 'enable', tenant })
                                }}
                              >
                                启用
                              </Button>
                            </Can>
                          ) : null}
                          {!hasVisibleRowAction ? <span className="text-xs text-muted">{EMPTY_DISPLAY}</span> : null}
                        </div>
                      </Table.Cell>
                    </Table.Row>
                  )
                }}
              </Table.Body>
            </Table.Content>
          </Table.ScrollContainer>

          <Table.Footer className="flex flex-wrap items-center justify-between gap-3 border-t border-separator px-4 py-3">
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-xs text-muted tabular-nums">
                共 {formatNumber(total)} 条，第 {formatNumber(page)} / {formatNumber(totalPages)} 页
              </span>
              <Select
                aria-label="每页条数"
                className="w-[116px]"
                value={String(pageSize)}
                onChange={(value) => {
                  handlePageSizeChange(typeof value === 'string' || typeof value === 'number' ? value : null)
                }}
              >
                <Select.Trigger>
                  <Select.Value />
                  <Select.Indicator />
                </Select.Trigger>
                <Select.Popover>
                  <ListBox>
                    {pageSizeOptions.map((option) => (
                      <ListBox.Item key={option} id={String(option)} textValue={`${String(option)} 条/页`}>
                        {option} 条/页
                        <ListBox.ItemIndicator />
                      </ListBox.Item>
                    ))}
                  </ListBox>
                </Select.Popover>
              </Select>
            </div>

            <Pagination size="sm" className="w-auto">
              <Pagination.Content>
                <Pagination.Item>
                  <Pagination.Previous
                    isDisabled={page <= 1}
                    onPress={() => {
                      handlePageChange(page - 1)
                    }}
                  >
                    <Pagination.PreviousIcon />
                    <span>上一页</span>
                  </Pagination.Previous>
                </Pagination.Item>

                {paginationTokens.map((token) =>
                  typeof token === 'number' ? (
                    <Pagination.Item key={token}>
                      <Pagination.Link
                        isActive={token === page}
                        className="tabular-nums"
                        onPress={() => {
                          handlePageChange(token)
                        }}
                      >
                        {token}
                      </Pagination.Link>
                    </Pagination.Item>
                  ) : (
                    <Pagination.Item key={token}>
                      <Pagination.Ellipsis />
                    </Pagination.Item>
                  ),
                )}

                <Pagination.Item>
                  <Pagination.Next
                    isDisabled={page >= totalPages}
                    onPress={() => {
                      handlePageChange(page + 1)
                    }}
                  >
                    <span>下一页</span>
                    <Pagination.NextIcon />
                  </Pagination.Next>
                </Pagination.Item>
              </Pagination.Content>
            </Pagination>
          </Table.Footer>
        </Table>
      )}

      <CreateTenantDrawer
        isOpen={isCreateDrawerOpen}
        onClose={() => {
          setIsCreateDrawerOpen(false)
        }}
        onSuccess={handleCreateTenantSuccess}
      />

      <InitialAdminPasswordModal
        payload={oneTimePasswordPayload}
        readPassword={readOneTimePassword}
        onClose={handleCloseOneTimePasswordModal}
      />

      <TenantProvisioningDrawer
        tenant={activeProvisioningTenant}
        actionFeedback={drawerFeedback}
        isRetrying={retryProvisioningMutation.isPending}
        isAbandoning={abandonProvisioningMutation.isPending}
        getRequestGeneration={getProvisioningGeneration}
        isTaskSuperseded={isProvisioningTaskSuperseded}
        onClose={handleCloseProvisioningDrawer}
        onClearActionFeedback={() => {
          setDrawerFeedback(null)
        }}
        onRetry={(tenant) => {
          void handleRetryProvisioning(tenant)
        }}
        onRequestAbandon={(tenant) => {
          setDrawerFeedback(null)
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
    </div>
  )
}
