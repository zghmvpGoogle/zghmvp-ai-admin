import { Alert, Button, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { LogOut, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useStore } from 'zustand'

import { ErrorCode, MyTenantStatus, SessionType, type CurrentSessionResponse } from '@/api/generated/model'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { useListMyTenantsQuery, useLogoutMutation } from '@/features/session/hooks'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface WorkspaceLandingPageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

export function WorkspaceLandingPage({ session, sessionManager }: WorkspaceLandingPageProps) {
  const router = useRouter()
  const liveSession = useStore(sessionManager.store, (state) => state.session) ?? session
  const [enterError, setEnterError] = useState<string | null>(null)
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const [isSwitching, setIsSwitching] = useState(false)
  const [hasCompletedDispatch, setHasCompletedDispatch] = useState(false)

  const handledKeyRef = useRef<string | null>(null)
  const inFlightEnterRef = useRef(false)
  const completedRef = useRef(false)

  const isPendingTenant = liveSession.session_type === SessionType.pending_tenant
  const tenantsQuery = useListMyTenantsQuery(
    sessionManager,
    { page: 1, page_size: 100 },
    { enabled: isPendingTenant && !hasCompletedDispatch },
  )
  const logoutMutation = useLogoutMutation(sessionManager)

  const runAutoDispatch = useCallback(async () => {
    if (inFlightEnterRef.current || completedRef.current || !isPendingTenant || !tenantsQuery.data) {
      return
    }

    const { items, total } = tenantsQuery.data.data
    const readyTenants = items.filter((item) => item.can_enter && item.status === MyTenantStatus.ready)
    const singleReadyTenant = readyTenants[0]

    // 规则 1：仅 1 个可进入租户且非平台管理员 -> 直接进入该租户
    if (!liveSession.can_enter_platform && readyTenants.length === 1 && singleReadyTenant !== undefined) {
      inFlightEnterRef.current = true
      setEnterError(null)
      setLogoutError(null)
      setIsSwitching(true)
      try {
        await sessionManager.enterTenantWorkspace(singleReadyTenant.tenant_id)
        completedRef.current = true
        setHasCompletedDispatch(true)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.AUTH_SESSION_STALE ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
            error.code === ErrorCode.TENANT_MAINTENANCE ||
            error.code === ErrorCode.TENANT_UNAVAILABLE ||
            error.code === ErrorCode.TENANT_SELECTION_REQUIRED
          ) {
            return
          }
          setEnterError('进入租户工作区失败，请重试或前往选择工作区')
          return
        }
        setEnterError('网络连接异常，进入租户工作区失败，请检查网络后重试')
      } finally {
        inFlightEnterRef.current = false
        setIsSwitching(false)
      }
      return
    }

    // 规则 2：平台管理员且无任何租户卡片 -> 直接进入平台管理
    if (liveSession.can_enter_platform && total === 0 && items.length === 0) {
      inFlightEnterRef.current = true
      setEnterError(null)
      setLogoutError(null)
      setIsSwitching(true)
      try {
        await sessionManager.enterPlatformWorkspace()
        completedRef.current = true
        setHasCompletedDispatch(true)
      } catch (error) {
        if (isGloballyHandledClientError(error)) {
          return
        }
        if (error instanceof ApiError) {
          if (
            error.code === ErrorCode.AUTH_REQUIRED ||
            error.code === ErrorCode.AUTH_SESSION_REVOKED ||
            error.code === ErrorCode.AUTH_SESSION_STALE ||
            error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED
          ) {
            return
          }
          if (error.code === ErrorCode.PERMISSION_DENIED) {
            setEnterError('当前账号不具备进入平台管理工作区的权限')
            return
          }
          setEnterError('进入平台管理工作区失败，请重试')
          return
        }
        setEnterError('网络连接异常，进入平台管理工作区失败，请检查网络后重试')
      } finally {
        inFlightEnterRef.current = false
        setIsSwitching(false)
      }
      return
    }

    // 规则 3：其余情形 -> 进入选择工作区页
    completedRef.current = true
    setHasCompletedDispatch(true)
    await router.navigate({ href: SESSION_ROUTES.selectTenant, replace: true })
  }, [isPendingTenant, liveSession.can_enter_platform, router, sessionManager, tenantsQuery.data])

  useEffect(() => {
    if (!isPendingTenant || completedRef.current || !tenantsQuery.data) {
      return
    }
    const dispatchKey = `${String(liveSession.session_version)}:${String(tenantsQuery.dataUpdatedAt)}`
    if (handledKeyRef.current === dispatchKey) {
      return
    }
    handledKeyRef.current = dispatchKey
    void runAutoDispatch()
  }, [isPendingTenant, liveSession.session_version, runAutoDispatch, tenantsQuery.data, tenantsQuery.dataUpdatedAt])

  const handleRetry = async () => {
    setEnterError(null)
    handledKeyRef.current = null
    if (tenantsQuery.isError) {
      await tenantsQuery.refetch()
      return
    }
    await runAutoDispatch()
  }

  const handleLogout = async () => {
    setLogoutError(null)
    try {
      await logoutMutation.mutateAsync()
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }
      setLogoutError('退出登录失败，请检查网络后重试')
    }
  }

  const isLoggingOut = logoutMutation.isPending
  const loadErrorMessage = tenantsQuery.isError ? '加载可用工作区列表失败，请检查网络后重试' : enterError

  if (loadErrorMessage !== null) {
    return (
      <AuthPageShell title="进入工作区失败" description="无法获取或切换至目标工作区会话，请重试或切换账号">
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{loadErrorMessage}</Alert.Description>
          </Alert.Content>
        </Alert>

        {logoutError !== null ? (
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{logoutError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="flex flex-col gap-2">
          <Button
            type="button"
            fullWidth
            variant="primary"
            isDisabled={isSwitching || tenantsQuery.isFetching || isLoggingOut}
            isPending={isSwitching || tenantsQuery.isFetching}
            onPress={() => {
              void handleRetry()
            }}
          >
            {({ isPending }) => (
              <>
                {isPending ? (
                  <Spinner color="current" size="sm" />
                ) : (
                  <RefreshCw className="size-4" aria-hidden="true" />
                )}
                {isPending ? '正在重试…' : '重试'}
              </>
            )}
          </Button>

          <Button
            type="button"
            fullWidth
            variant="outline"
            isDisabled={isSwitching || isLoggingOut}
            isPending={isLoggingOut}
            onPress={() => {
              void handleLogout()
            }}
          >
            {({ isPending }) => (
              <>
                {isPending ? <Spinner color="current" size="sm" /> : <LogOut className="size-4" aria-hidden="true" />}
                {isPending ? '正在退出…' : '退出登录'}
              </>
            )}
          </Button>
        </div>
      </AuthPageShell>
    )
  }

  return (
    <AuthPageShell title="正在进入工作区" description="正在为您核对可用工作区并建立会话，请稍候">
      <div
        role="status"
        aria-live="polite"
        className="flex flex-col items-center gap-3 rounded-md border border-separator bg-surface-secondary px-4 py-8 text-center"
      >
        <Spinner color="accent" size="md" />
        <p className="text-sm font-medium text-foreground">正在加载工作区…</p>
        <p className="text-xs text-muted">
          当前账号：{session.account.display_name}（{session.account.username}）
        </p>
      </div>
    </AuthPageShell>
  )
}
