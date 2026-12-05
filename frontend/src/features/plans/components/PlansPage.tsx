import { Alert, Button, Card, Chip, CloseButton, ListBox, Pagination, Select, Spinner, Table } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Package, Plus, RefreshCw } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import { PlanStatus, type PlanListItem } from '@/api/generated/model'
import { getListPlansQueryKey, useListPlans, useUpdatePlanStatus } from '@/api/generated/react-query/plans/plans'
import { Can, hasPermission } from '@/components/common'
import { PlanFormDrawer, type PlanDrawerTarget } from '@/features/plans/components/PlanFormDrawer'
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

export function PlansPage({
  page,
  pageSize,
  sessionManager = defaultSessionManager,
  onPaginationChange,
}: PlansPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [drawerTarget, setDrawerTarget] = useState<PlanDrawerTarget | null>(null)
  const [pendingStatusAction, setPendingStatusAction] = useState<PlanStatusConfirmAction | null>(null)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  const listQuery = useListPlans({ page, page_size: pageSize })
  const updateStatusMutation = useUpdatePlanStatus()

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: PlanListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? pageSize
  const totalPages = Math.max(1, Math.ceil(total / effectivePageSize))
  const paginationTokens = buildPaginationTokens(page, totalPages)

  const pageSizeOptions = PLANS_PAGE_SIZE_OPTIONS.includes(pageSize as (typeof PLANS_PAGE_SIZE_OPTIONS)[number])
    ? [...PLANS_PAGE_SIZE_OPTIONS]
    : [...PLANS_PAGE_SIZE_OPTIONS, pageSize].sort((a, b) => a - b)

  const hasAnyRowActionPermission =
    hasPermission(permissions, PLAN_PERMISSIONS.update) || hasPermission(permissions, PLAN_PERMISSIONS.updateStatus)

  const refreshPlansList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListPlansQueryKey() })
  }

  const handleOpenCreate = () => {
    setFeedback(null)
    setDrawerTarget({ mode: 'create' })
  }

  const handleOpenEdit = (plan: PlanListItem) => {
    setFeedback(null)
    setDrawerTarget({ mode: 'edit', planId: plan.plan_id })
  }

  const handleOpenStatusConfirm = (plan: PlanListItem) => {
    setFeedback(null)
    setPendingStatusAction({
      plan,
      nextStatus: plan.status === PlanStatus.enabled ? PlanStatus.disabled : PlanStatus.enabled,
    })
  }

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
            <Card.Title className="text-base font-semibold text-foreground">功能套餐</Card.Title>
            <Card.Description className="text-xs text-muted">
              管理平台功能套餐、功能权限上限与资源配额配置
            </Card.Description>
          </div>
          <div className="flex items-center gap-2.5">
            {listData !== undefined ? (
              <span className="text-xs text-muted tabular-nums">共 {formatNumber(total)} 个套餐</span>
            ) : null}
            <Button
              size="sm"
              variant="outline"
              isDisabled={listQuery.isFetching}
              onPress={() => {
                void listQuery.refetch()
              }}
            >
              <RefreshCw className={`size-3.5 ${listQuery.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
              刷新
            </Button>
            <Can permission={PLAN_PERMISSIONS.create}>
              <Button size="sm" variant="primary" onPress={handleOpenCreate}>
                <Plus className="size-3.5" aria-hidden="true" />
                新建套餐
              </Button>
            </Can>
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
            <p className="text-sm text-muted">正在加载功能套餐列表…</p>
          </Card.Content>
        </Card>
      ) : listQuery.isError ? (
        <Card>
          <Card.Content className="py-6">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>加载失败</Alert.Title>
                <Alert.Description>{resolvePlanListError(listQuery.error)}</Alert.Description>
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
            <Table.Content aria-label="功能套餐列表" className="min-w-[1120px]">
              <Table.Header>
                <Table.Column id="code" isRowHeader>
                  编码
                </Table.Column>
                <Table.Column id="name">名称</Table.Column>
                <Table.Column id="status">状态</Table.Column>
                <Table.Column id="permission_count">功能权限数</Table.Column>
                <Table.Column id="max_users">最大用户数</Table.Column>
                <Table.Column id="storage_quota_gb">存储配额</Table.Column>
                <Table.Column id="max_concurrent_tasks">并发任务数</Table.Column>
                <Table.Column id="ai_monthly_token_quota">AI 月度 Token</Table.Column>
                <Table.Column id="ai_requests_per_user_per_minute">AI 频率上限</Table.Column>
                <Table.Column id="tenant_count">绑定租户数</Table.Column>
                <Table.Column id="updated_at">更新时间</Table.Column>
                <Table.Column id="actions">操作</Table.Column>
              </Table.Header>
              <Table.Body
                dependencies={[hasAnyRowActionPermission]}
                items={items}
                renderEmptyState={() => (
                  <div className="flex flex-col items-center justify-center gap-2 py-12 text-center">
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
                )}
              >
                {(plan) => {
                  const isEnabled = plan.status === PlanStatus.enabled
                  return (
                    <Table.Row key={plan.plan_id} id={plan.plan_id}>
                      <Table.Cell className="font-mono font-medium text-foreground">{plan.code}</Table.Cell>
                      <Table.Cell className="text-foreground">{plan.name}</Table.Cell>
                      <Table.Cell>
                        <Chip color={isEnabled ? 'success' : 'danger'} size="sm" variant="soft">
                          <span
                            aria-hidden="true"
                            className={`size-1.5 rounded-full ${isEnabled ? 'bg-success' : 'bg-danger'}`}
                          />
                          <Chip.Label>{isEnabled ? '启用' : '停用'}</Chip.Label>
                        </Chip>
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.permission_count)}
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.quotas.max_users)}
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.quotas.storage_quota_gb)} GB
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.quotas.max_concurrent_tasks)}
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.quotas.ai_monthly_token_quota)}
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.quotas.ai_requests_per_user_per_minute)} 次/分
                      </Table.Cell>
                      <Table.Cell className="text-foreground tabular-nums">
                        {formatNumber(plan.tenant_count)}
                      </Table.Cell>
                      <Table.Cell>
                        <span className="text-muted tabular-nums">{formatDateTime(plan.updated_at)}</span>
                      </Table.Cell>
                      <Table.Cell>
                        <div className="flex flex-wrap items-center gap-1">
                          <Can permission={PLAN_PERMISSIONS.update}>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="px-2 text-link"
                              onPress={() => {
                                handleOpenEdit(plan)
                              }}
                            >
                              编辑
                            </Button>
                          </Can>
                          <Can permission={PLAN_PERMISSIONS.updateStatus}>
                            <Button
                              size="sm"
                              variant="ghost"
                              className={isEnabled ? 'px-2 text-danger' : 'px-2 text-link'}
                              onPress={() => {
                                handleOpenStatusConfirm(plan)
                              }}
                            >
                              {isEnabled ? '停用' : '启用'}
                            </Button>
                          </Can>
                          {!hasAnyRowActionPermission ? <span className="text-xs text-muted">—</span> : null}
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

      <PlanFormDrawer
        target={drawerTarget}
        onClose={() => {
          setDrawerTarget(null)
        }}
        onListStale={() => {
          void refreshPlansList()
        }}
        onSuccess={({ mode, plan }) => {
          setDrawerTarget(null)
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
