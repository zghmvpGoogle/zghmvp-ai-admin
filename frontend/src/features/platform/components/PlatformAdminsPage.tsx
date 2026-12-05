import { Alert, Button, Card, Chip, CloseButton, ListBox, Pagination, Select, Spinner, Table } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { RefreshCw, Users } from 'lucide-react'
import { useState } from 'react'
import { flushSync } from 'react-dom'
import { useStore } from 'zustand'

import { PlatformAdminStatus, type PlatformAdminListItem } from '@/api/generated/model'
import {
  getListPlatformAdminsQueryKey,
  useForcePlatformAdminLogout,
  useListPlatformAdmins,
  useResetPlatformAdminPassword,
  useUpdatePlatformAdminStatus,
} from '@/api/generated/react-query/platform/platform'
import { Can, hasPermission } from '@/components/common'
import {
  PlatformAdminConfirmDialog,
  TemporaryPasswordModal,
  type PlatformAdminConfirmAction,
  type TemporaryPasswordResult,
} from '@/features/platform/components/PlatformAdminDialogs'
import { PLATFORM_ADMIN_PERMISSIONS, PLATFORM_ADMINS_PAGE_SIZE_OPTIONS } from '@/features/platform/constants'
import {
  resolvePlatformAdminActionError,
  resolvePlatformAdminListError,
} from '@/features/platform/utils/platform-admin-errors'
import { formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface PlatformAdminsPageProps {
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

export function PlatformAdminsPage({
  page,
  pageSize,
  sessionManager = defaultSessionManager,
  onPaginationChange,
}: PlatformAdminsPageProps) {
  const queryClient = useQueryClient()
  const currentAccountId = useStore(sessionManager.store, (state) => state.session?.account.account_id ?? null)
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const [pendingAction, setPendingAction] = useState<PlatformAdminConfirmAction | null>(null)
  const [tempPasswordResult, setTempPasswordResult] = useState<TemporaryPasswordResult | null>(null)
  const [isSelfResetGuarded, setIsSelfResetGuarded] = useState(false)
  const [isPreparingSelfReset, setIsPreparingSelfReset] = useState(false)
  const [isSessionEnding, setIsSessionEnding] = useState(false)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  const isHoldingSelfTempPassword = tempPasswordResult?.isSelfTarget === true
  const isQueryPaused = isSelfResetGuarded || isHoldingSelfTempPassword || isSessionEnding

  const listQuery = useListPlatformAdmins(
    { page, page_size: pageSize },
    {
      query: {
        enabled: !isQueryPaused,
        refetchOnWindowFocus: !isQueryPaused,
        refetchOnReconnect: !isQueryPaused,
      },
    },
  )
  const resetPasswordMutation = useResetPlatformAdminPassword()
  const forceLogoutMutation = useForcePlatformAdminLogout()
  const updateStatusMutation = useUpdatePlatformAdminStatus()

  const isMutating =
    isPreparingSelfReset ||
    resetPasswordMutation.isPending ||
    forceLogoutMutation.isPending ||
    updateStatusMutation.isPending

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : undefined
  const items: PlatformAdminListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? pageSize
  const totalPages = Math.max(1, Math.ceil(total / effectivePageSize))
  const paginationTokens = buildPaginationTokens(page, totalPages)

  const pageSizeOptions = PLATFORM_ADMINS_PAGE_SIZE_OPTIONS.includes(
    pageSize as (typeof PLATFORM_ADMINS_PAGE_SIZE_OPTIONS)[number],
  )
    ? [...PLATFORM_ADMINS_PAGE_SIZE_OPTIONS]
    : [...PLATFORM_ADMINS_PAGE_SIZE_OPTIONS, pageSize].sort((a, b) => a - b)

  const hasAnyActionPermission =
    hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.resetPassword) ||
    hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.forceLogout) ||
    hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.updateStatus)

  const refreshAdminsList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListPlatformAdminsQueryKey() })
  }

  const handleOpenConfirm = (action: PlatformAdminConfirmAction) => {
    setFeedback(null)
    setPendingAction(action)
  }

  const handleActionFailure = (error: unknown) => {
    setPendingAction(null)
    const resolution = resolvePlatformAdminActionError(error)
    if (resolution === null) {
      return
    }
    setFeedback({
      status: 'danger',
      message: resolution.message,
    })
    if (resolution.shouldRefreshList) {
      void refreshAdminsList()
    }
  }

  const handleConfirmAction = async () => {
    if (pendingAction === null) {
      return
    }

    const currentAction = pendingAction
    const isSelfTarget = currentAccountId !== null && currentAction.admin.account_id === currentAccountId
    const adminLabel = `${currentAction.admin.display_name}（${currentAction.admin.username}）`

    try {
      if (currentAction.type === 'reset_password') {
        if (isSelfTarget) {
          // 在 POST 发出前即同步冻结列表查询（禁用聚焦/重连自动刷新）并中止所有在途列表 GET，防止迟到 401 提前踢出临时密码弹窗
          flushSync(() => {
            setIsSelfResetGuarded(true)
            setIsPreparingSelfReset(true)
          })
          try {
            await queryClient.cancelQueries({ queryKey: getListPlatformAdminsQueryKey() })
          } finally {
            setIsPreparingSelfReset(false)
          }
        }

        let response: Awaited<ReturnType<typeof resetPasswordMutation.mutateAsync>>
        try {
          response = await resetPasswordMutation.mutateAsync({
            accountId: currentAction.admin.account_id,
          })
        } catch (error) {
          if (isSelfTarget) {
            setIsSelfResetGuarded(false)
          }
          throw error
        }

        setPendingAction(null)
        if (response.status === 200) {
          setTempPasswordResult({
            username: currentAction.admin.username,
            displayName: currentAction.admin.display_name,
            temporaryPassword: response.data.temporary_password,
            isSelfTarget,
          })
          setFeedback({
            status: 'success',
            message: `已重置管理员 ${adminLabel} 的登录密码`,
          })
          // 重置本人密码时后端已撤销当前会话，绝不在临时密码弹窗关闭前触发鉴权请求导致弹窗被踢出销毁
          if (!isSelfTarget) {
            await refreshAdminsList()
          }
        } else if (isSelfTarget) {
          setIsSelfResetGuarded(false)
        }
        return
      }

      if (currentAction.type === 'force_logout') {
        await forceLogoutMutation.mutateAsync({
          accountId: currentAction.admin.account_id,
        })
        setPendingAction(null)
        if (isSelfTarget) {
          setIsSessionEnding(true)
          await sessionManager.clearAndResetSession({
            revokedReasonMessage: '当前平台管理员账号已被强制下线，请重新登录',
            redirectToLogin: true,
            broadcast: true,
          })
          return
        }
        setFeedback({
          status: 'success',
          message: `已强制管理员 ${adminLabel} 下线`,
        })
        await refreshAdminsList()
        return
      }

      await updateStatusMutation.mutateAsync({
        accountId: currentAction.admin.account_id,
        data: { status: currentAction.nextStatus },
      })
      setPendingAction(null)
      if (isSelfTarget && currentAction.nextStatus === PlatformAdminStatus.disabled) {
        setIsSessionEnding(true)
        await sessionManager.clearAndResetSession({
          revokedReasonMessage: '您的平台管理员身份已被禁用，当前会话已失效，请重新登录',
          redirectToLogin: true,
          broadcast: true,
        })
        return
      }
      const statusVerb = currentAction.nextStatus === PlatformAdminStatus.disabled ? '禁用' : '启用'
      setFeedback({
        status: 'success',
        message: `已${statusVerb}平台管理员 ${adminLabel}`,
      })
      await refreshAdminsList()
    } catch (error) {
      handleActionFailure(error)
    }
  }

  const handleCloseTempPasswordModal = () => {
    const shouldClearSession = tempPasswordResult?.isSelfTarget === true
    if (shouldClearSession) {
      setIsSessionEnding(true)
    }
    setTempPasswordResult(null)
    if (shouldClearSession) {
      void sessionManager.clearAndResetSession({
        revokedReasonMessage: '您的密码已重置，请使用临时密码重新登录并修改密码',
        redirectToLogin: true,
        broadcast: true,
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
            <Card.Title className="text-base font-semibold text-foreground">平台管理员</Card.Title>
            <Card.Description className="text-xs text-muted">
              管理平台级管理员账号状态、活跃会话与密码重置
            </Card.Description>
          </div>
          <div className="flex items-center gap-3">
            {listData !== undefined ? (
              <span className="text-xs text-muted tabular-nums">共 {formatNumber(total)} 位管理员</span>
            ) : null}
            <Button
              size="sm"
              variant="outline"
              isDisabled={listQuery.isFetching || isQueryPaused}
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
            <p className="text-sm text-muted">正在加载平台管理员列表…</p>
          </Card.Content>
        </Card>
      ) : listQuery.isError ? (
        <Card>
          <Card.Content className="py-6">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>加载失败</Alert.Title>
                <Alert.Description>{resolvePlatformAdminListError(listQuery.error)}</Alert.Description>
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
            <Table.Content aria-label="平台管理员列表" className="min-w-[760px]">
              <Table.Header>
                <Table.Column id="username" isRowHeader>
                  账号
                </Table.Column>
                <Table.Column id="display_name">姓名</Table.Column>
                <Table.Column id="email">邮箱</Table.Column>
                <Table.Column id="status">状态</Table.Column>
                <Table.Column id="last_login_at">最后登录时间</Table.Column>
                <Table.Column id="actions">操作</Table.Column>
              </Table.Header>
              <Table.Body
                items={items}
                renderEmptyState={() => (
                  <div className="flex flex-col items-center justify-center gap-2 py-12 text-center">
                    <Users className="size-8 text-muted" aria-hidden="true" />
                    <p className="text-sm font-medium text-foreground">暂无平台管理员数据</p>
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
                {(admin) => {
                  const isEnabled = admin.status === PlatformAdminStatus.enabled
                  return (
                    <Table.Row key={admin.account_id} id={admin.account_id}>
                      <Table.Cell className="font-medium text-foreground">{admin.username}</Table.Cell>
                      <Table.Cell className="text-foreground">{admin.display_name}</Table.Cell>
                      <Table.Cell className="text-muted">{admin.email}</Table.Cell>
                      <Table.Cell>
                        <Chip color={isEnabled ? 'success' : 'danger'} size="sm" variant="soft">
                          <span
                            aria-hidden="true"
                            className={`size-1.5 rounded-full ${isEnabled ? 'bg-success' : 'bg-danger'}`}
                          />
                          <Chip.Label>{isEnabled ? '启用' : '禁用'}</Chip.Label>
                        </Chip>
                      </Table.Cell>
                      <Table.Cell>
                        <span className="text-muted tabular-nums">
                          {formatDateTime(admin.last_login_at, { emptyText: '从未登录' })}
                        </span>
                      </Table.Cell>
                      <Table.Cell>
                        <div className="flex flex-wrap items-center gap-1">
                          <Can permission={PLATFORM_ADMIN_PERMISSIONS.resetPassword}>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="px-2 text-link"
                              onPress={() => {
                                handleOpenConfirm({ type: 'reset_password', admin })
                              }}
                            >
                              重置密码
                            </Button>
                          </Can>
                          <Can permission={PLATFORM_ADMIN_PERMISSIONS.forceLogout}>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="px-2 text-link"
                              onPress={() => {
                                handleOpenConfirm({ type: 'force_logout', admin })
                              }}
                            >
                              强制下线
                            </Button>
                          </Can>
                          <Can permission={PLATFORM_ADMIN_PERMISSIONS.updateStatus}>
                            <Button
                              size="sm"
                              variant="ghost"
                              className={isEnabled ? 'px-2 text-danger' : 'px-2 text-link'}
                              onPress={() => {
                                handleOpenConfirm({
                                  type: 'update_status',
                                  admin,
                                  nextStatus: isEnabled ? PlatformAdminStatus.disabled : PlatformAdminStatus.enabled,
                                })
                              }}
                            >
                              {isEnabled ? '禁用' : '启用'}
                            </Button>
                          </Can>
                          {!hasAnyActionPermission ? <span className="text-xs text-muted">—</span> : null}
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

      <PlatformAdminConfirmDialog
        action={pendingAction}
        isSubmitting={isMutating}
        onCancel={() => {
          if (!isMutating) {
            setPendingAction(null)
          }
        }}
        onConfirm={() => {
          void handleConfirmAction()
        }}
      />

      <TemporaryPasswordModal result={tempPasswordResult} onClose={handleCloseTempPasswordModal} />
    </div>
  )
}
