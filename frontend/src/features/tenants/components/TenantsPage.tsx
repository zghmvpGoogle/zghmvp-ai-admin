import { Alert, Button, Card, CloseButton, ListBox, Pagination, Select, Spinner, Table } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Building2, RefreshCw } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { useStore } from 'zustand'

import type { TenantListItem } from '@/api/generated/model'
import {
  getListTenantsQueryKey,
  useDisableTenant,
  useEnableTenant,
  useListTenants,
  useUpdateTenantExpiry,
  useUpdateTenantPlan,
  type listTenantsResponse,
} from '@/api/generated/react-query/tenants/tenants'
import { Can, hasPermission } from '@/components/common'
import { ChangeTenantExpiryModal } from '@/features/tenants/components/ChangeTenantExpiryModal'
import { ChangeTenantPlanModal } from '@/features/tenants/components/ChangeTenantPlanModal'
import { TenantStatusBadge } from '@/features/tenants/components/TenantStatusBadge'
import {
  TenantStatusConfirmDialog,
  type TenantStatusConfirmAction,
} from '@/features/tenants/components/TenantStatusConfirmDialog'
import { TENANT_PERMISSIONS, TENANTS_PAGE_SIZE_OPTIONS } from '@/features/tenants/constants'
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

  const [confirmAction, setConfirmAction] = useState<TenantStatusConfirmAction | null>(null)
  const [planTarget, setPlanTarget] = useState<TenantListItem | null>(null)
  const [expiryTarget, setExpiryTarget] = useState<TenantListItem | null>(null)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  const disableMutation = useDisableTenant()
  const enableMutation = useEnableTenant()
  const updatePlanMutation = useUpdateTenantPlan()
  const updateExpiryMutation = useUpdateTenantExpiry()

  const isStatusMutating = disableMutation.isPending || enableMutation.isPending
  const isAnyWritePending = isStatusMutating || updatePlanMutation.isPending || updateExpiryMutation.isPending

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

  const canUpdateStatus = hasPermission(permissions, TENANT_PERMISSIONS.updateStatus)
  const canUpdatePlanPerm = hasPermission(permissions, TENANT_PERMISSIONS.updatePlan)
  const canUpdateExpiryPerm = hasPermission(permissions, TENANT_PERMISSIONS.updateExpiry)

  const refreshTenantsList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListTenantsQueryKey() })
  }

  const cancelInFlightListQueries = async () => {
    await queryClient.cancelQueries({ queryKey: getListTenantsQueryKey() })
  }

  const patchTenantRow = (updated: TenantListItem) => {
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
  }

  const runTenantWrite = async <TResult extends { status: number }>(
    execute: () => Promise<TResult>,
  ): Promise<TResult> => {
    // 写前与落缓存前双次取消在途 listTenants GET（透传 AbortSignal），确保旧列表快照绝不回滚写操作结果
    await cancelInFlightListQueries()
    const response = await execute()
    if (response.status === 200) {
      await cancelInFlightListQueries()
    }
    return response
  }

  const applyFatalErrorResolution = (resolution: Extract<TenantActionErrorResolution, { shouldRefreshList: true }>) => {
    setConfirmAction(null)
    setPlanTarget(null)
    setExpiryTarget(null)
    setFeedback({
      status: 'danger',
      message: resolution.message,
    })
    void refreshTenantsList()
  }

  const handleConfirmStatusChange = async () => {
    if (confirmAction === null) {
      return
    }

    const currentAction = confirmAction
    const tenantLabel = `「${currentAction.tenant.name}」（${currentAction.tenant.code}）`

    try {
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
        applyFatalErrorResolution(resolution)
        return
      }
      setFeedback({
        status: 'danger',
        message: resolution.message,
      })
    }
  }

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

      <TenantStatusConfirmDialog
        action={confirmAction}
        isSubmitting={isStatusMutating}
        onCancel={() => {
          if (!isStatusMutating) {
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
