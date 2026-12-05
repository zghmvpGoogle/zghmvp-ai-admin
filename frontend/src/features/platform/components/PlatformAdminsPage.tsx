import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Users } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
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
import {
  hasPermission,
  ProRowActions,
  ProStatusDot,
  ProTable,
  type ProRowActionItem,
  type ProTableColumn,
} from '@/components/common'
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

  useEffect(() => {
    if (!isQueryPaused) {
      return
    }
    return sessionManager.pauseAutoRefresh()
  }, [isQueryPaused, sessionManager])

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

  const canResetPassword = hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.resetPassword)
  const canForceLogout = hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.forceLogout)
  const canUpdateStatus = hasPermission(permissions, PLATFORM_ADMIN_PERMISSIONS.updateStatus)

  const refreshAdminsList = async () => {
    await queryClient.invalidateQueries({ queryKey: getListPlatformAdminsQueryKey() })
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

  const columns = useMemo<readonly ProTableColumn<PlatformAdminListItem>[]>(
    () => [
      {
        id: 'username',
        header: '账号',
        isRowHeader: true,
        cellClassName: 'font-medium text-foreground',
        cell: (admin) => admin.username,
      },
      {
        id: 'display_name',
        header: '姓名',
        cell: (admin) => admin.display_name,
      },
      {
        id: 'email',
        header: '邮箱',
        cellClassName: 'text-muted',
        cell: (admin) => admin.email,
      },
      {
        id: 'status',
        header: '状态',
        cell: (admin) => {
          const isEnabled = admin.status === PlatformAdminStatus.enabled
          return <ProStatusDot tone={isEnabled ? 'success' : 'danger'} label={isEnabled ? '启用' : '禁用'} />
        },
      },
      {
        id: 'last_login_at',
        header: '最后登录时间',
        cell: (admin) => (
          <span className="text-muted tabular-nums">
            {formatDateTime(admin.last_login_at, { emptyText: '从未登录' })}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        cell: (admin) => {
          const isEnabled = admin.status === PlatformAdminStatus.enabled
          const actions: ProRowActionItem[] = []
          if (canResetPassword) {
            actions.push({
              key: 'reset_password',
              label: '重置密码',
              onPress: () => {
                setFeedback(null)
                setPendingAction({ type: 'reset_password', admin })
              },
            })
          }
          if (canForceLogout) {
            actions.push({
              key: 'force_logout',
              label: '强制下线',
              onPress: () => {
                setFeedback(null)
                setPendingAction({ type: 'force_logout', admin })
              },
            })
          }
          if (canUpdateStatus) {
            actions.push({
              key: 'update_status',
              label: isEnabled ? '禁用' : '启用',
              tone: isEnabled ? 'danger' : 'link',
              onPress: () => {
                setFeedback(null)
                setPendingAction({
                  type: 'update_status',
                  admin,
                  nextStatus: isEnabled ? PlatformAdminStatus.disabled : PlatformAdminStatus.enabled,
                })
              },
            })
          }
          return <ProRowActions items={actions} />
        },
      },
    ],
    [canForceLogout, canResetPassword, canUpdateStatus],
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
        title="平台管理员"
        description="管理平台级管理员账号状态、活跃会话与密码重置"
        ariaLabel="平台管理员列表"
        columns={columns}
        data={items}
        getRowId={(admin) => admin.account_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 位管理员`}
        isLoading={listQuery.isPending}
        loadingText="正在加载平台管理员列表…"
        isFetching={listQuery.isFetching}
        isRefreshDisabled={isQueryPaused}
        errorMessage={listQuery.isError ? resolvePlatformAdminListError(listQuery.error) : null}
        onRefresh={() => {
          void listQuery.refetch()
        }}
        pagination={{
          page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: PLATFORM_ADMINS_PAGE_SIZE_OPTIONS,
          onChange: onPaginationChange,
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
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
        }
      />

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
