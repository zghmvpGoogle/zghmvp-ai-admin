import { Alert, Button, CloseButton } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { Users } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { useStore } from 'zustand'

import { ErrorCode, PlatformAdminStatus, type PlatformAdminListItem } from '@/api/generated/model'
import {
  getListPlatformAdminsQueryKey,
  getResetPlatformAdminPasswordUrl,
  useForcePlatformAdminLogout,
  useListPlatformAdmins,
  useUpdatePlatformAdminStatus,
  type resetPlatformAdminPasswordResponse,
} from '@/api/generated/react-query/platform/platform'
import { hasPermission } from '@/components/common/Can'
import { ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import {
  PlatformAdminConfirmDialog,
  TemporaryPasswordModal,
  type PlatformAdminConfirmAction,
  type TemporaryPasswordPayload,
} from '@/features/platform/components/PlatformAdminDialogs'
import { PLATFORM_ADMIN_PERMISSIONS, PLATFORM_ADMINS_PAGE_SIZE_OPTIONS } from '@/features/platform/constants'
import {
  resolvePlatformAdminActionError,
  resolvePlatformAdminListError,
} from '@/features/platform/utils/platform-admin-errors'
import { ApiError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import {
  sessionManager as defaultSessionManager,
  type SelfCredentialHoldHandle,
  type SessionManager,
} from '@/lib/session-manager'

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
  const [tempPasswordPayload, setTempPasswordPayload] = useState<TemporaryPasswordPayload | null>(null)
  const [isSelfResetGuarded, setIsSelfResetGuarded] = useState(false)
  const [isResettingPassword, setIsResettingPassword] = useState(false)
  const [isSessionEnding, setIsSessionEnding] = useState(false)
  const [feedback, setFeedback] = useState<PageFeedback | null>(null)

  // 明文一次性临时密码仅保存在可变 ref 中，严禁写入 React state、JSX 或 TanStack MutationCache
  const temporaryPasswordRef = useRef<string | null>(null)
  const selfCredentialHoldRef = useRef<SelfCredentialHoldHandle | null>(null)
  const readTemporaryPassword = useCallback(() => temporaryPasswordRef.current, [])

  const isHoldingSelfTempPassword = tempPasswordPayload?.isSelfTarget === true
  const isQueryPaused = isSelfResetGuarded || isHoldingSelfTempPassword || isSessionEnding

  useEffect(() => {
    return () => {
      temporaryPasswordRef.current = null
      const pendingHold = selfCredentialHoldRef.current
      selfCredentialHoldRef.current = null
      if (pendingHold !== null) {
        void pendingHold.finalizeAndClearSession('您的密码已重置，请使用临时密码重新登录并修改密码')
      }
    }
  }, [])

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
  const forceLogoutMutation = useForcePlatformAdminLogout()
  const updateStatusMutation = useUpdatePlatformAdminStatus()

  const isMutating = isResettingPassword || forceLogoutMutation.isPending || updateStatusMutation.isPending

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
        const resetUrl = getResetPlatformAdminPasswordUrl(currentAction.admin.account_id)
        const resetPathname = new URL(resetUrl, window.location.origin).pathname
        let selfHold: SelfCredentialHoldHandle | null = null

        flushSync(() => {
          setIsResettingPassword(true)
          if (isSelfTarget) {
            setIsSelfResetGuarded(true)
          }
        })

        if (isSelfTarget) {
          // 在 POST 发出前同步进入有界自凭据挂起：停止 SSE、延后 session_closed(revoked) 跳页、拦截其他业务请求
          selfHold = sessionManager.beginSelfCredentialHold({ allowedPathname: resetPathname })
          selfCredentialHoldRef.current = selfHold
          await queryClient.cancelQueries({ queryKey: getListPlatformAdminsQueryKey() })
        }

        let response: resetPlatformAdminPasswordResponse
        try {
          response = await sessionManager.apiFetch<resetPlatformAdminPasswordResponse>(resetUrl, {
            method: 'POST',
          })
        } catch (error) {
          setIsResettingPassword(false)
          if (selfHold !== null) {
            selfCredentialHoldRef.current = null
            setIsSelfResetGuarded(false)
            if (
              error instanceof ApiError &&
              (error.code === ErrorCode.AUTH_SESSION_REVOKED || error.code === ErrorCode.AUTH_REQUIRED)
            ) {
              await selfHold.finalizeAndClearSession(error.response.message || null)
              return
            }
            await selfHold.cancelIfNotRevoked()
          }
          throw error
        }
        setIsResettingPassword(false)

        setPendingAction(null)
        if (response.status === 200) {
          selfHold?.markCredentialDisplayed()
          temporaryPasswordRef.current = response.data.temporary_password
          setTempPasswordPayload({
            username: currentAction.admin.username,
            displayName: currentAction.admin.display_name,
            isSelfTarget,
          })
          setFeedback({
            status: 'success',
            message: `已重置管理员 ${adminLabel} 的登录密码`,
          })
          if (!isSelfTarget) {
            await refreshAdminsList()
          }
        } else if (selfHold !== null) {
          selfCredentialHoldRef.current = null
          setIsSelfResetGuarded(false)
          await selfHold.cancelIfNotRevoked()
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
    const shouldClearSession = tempPasswordPayload?.isSelfTarget === true
    temporaryPasswordRef.current = null
    if (shouldClearSession) {
      setIsSessionEnding(true)
    }
    setTempPasswordPayload(null)
    if (shouldClearSession) {
      const hold = selfCredentialHoldRef.current
      selfCredentialHoldRef.current = null
      if (hold !== null) {
        void hold.finalizeAndClearSession('您的密码已重置，请使用临时密码重新登录并修改密码')
      } else {
        void sessionManager.clearAndResetSession({
          revokedReasonMessage: '您的密码已重置，请使用临时密码重新登录并修改密码',
          redirectToLogin: true,
          broadcast: true,
        })
      }
    }
  }

  const columns = useMemo<readonly ProTableColumn<PlatformAdminListItem>[]>(
    () => [
      {
        id: 'username',
        header: '账号',
        isRowHeader: true,
        cellClassName: 'font-medium whitespace-nowrap text-foreground',
        cell: (admin) => admin.username,
      },
      {
        id: 'display_name',
        header: '姓名',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (admin) => admin.display_name,
      },
      {
        id: 'email',
        header: '邮箱',
        cellClassName: 'whitespace-nowrap text-muted',
        cell: (admin) => admin.email,
      },
      {
        id: 'status',
        header: '状态',
        cellClassName: 'whitespace-nowrap',
        cell: (admin) => {
          const isEnabled = admin.status === PlatformAdminStatus.enabled
          return <ProStatusDot tone={isEnabled ? 'success' : 'danger'} label={isEnabled ? '启用' : '禁用'} />
        },
      },
      {
        id: 'last_login_at',
        header: '最后登录时间',
        cellClassName: 'whitespace-nowrap',
        cell: (admin) => (
          <span className="text-muted tabular-nums">
            {formatDateTime(admin.last_login_at, { emptyText: '从未登录' })}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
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

      <TemporaryPasswordModal
        payload={tempPasswordPayload}
        readPassword={readTemporaryPassword}
        onClose={handleCloseTempPasswordModal}
      />
    </div>
  )
}
