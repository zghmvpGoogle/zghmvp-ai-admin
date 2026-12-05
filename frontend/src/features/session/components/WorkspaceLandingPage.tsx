import { Alert, Button, Spinner } from '@heroui/react'
import { Building2, LogOut, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { ErrorCode, type CurrentSessionResponse } from '@/api/generated/model'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { useEnterPlatformMutation, useLogoutMutation } from '@/features/session/hooks'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface WorkspaceLandingPageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

export function WorkspaceLandingPage({ session, sessionManager }: WorkspaceLandingPageProps) {
  const [enterError, setEnterError] = useState<string | null>(null)
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const [isSwitching, setIsSwitching] = useState(false)

  const autoTriggeredVersionRef = useRef<number | null>(null)
  const inFlightEnterRef = useRef(false)

  const { mutateAsync: enterPlatformAsync, isPending: isEnterPending } = useEnterPlatformMutation(sessionManager)
  const logoutMutation = useLogoutMutation(sessionManager)

  const runEnterPlatform = useCallback(async () => {
    if (inFlightEnterRef.current) {
      return
    }
    inFlightEnterRef.current = true
    setEnterError(null)
    setLogoutError(null)
    setIsSwitching(true)

    try {
      const result = await enterPlatformAsync()
      await sessionManager.switchSession({
        accessToken: result.data.access_token,
        expiresIn: result.data.expires_in,
        tokenMeta: {
          sessionType: result.data.session_type,
          sessionVersion: result.data.session_version,
          tenantId: result.data.tenant_id ?? null,
        },
        targetRoute: SESSION_ROUTES.platformDefault,
      })
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (
          error.code === ErrorCode.AUTH_REQUIRED ||
          error.code === ErrorCode.AUTH_SESSION_REVOKED ||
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
  }, [enterPlatformAsync, sessionManager])

  useEffect(() => {
    if (!session.can_enter_platform) {
      return
    }
    if (autoTriggeredVersionRef.current === session.session_version) {
      return
    }
    autoTriggeredVersionRef.current = session.session_version
    void runEnterPlatform()
  }, [runEnterPlatform, session.can_enter_platform, session.session_version])

  const handleLogout = async () => {
    setLogoutError(null)
    try {
      await logoutMutation.mutateAsync()
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setLogoutError('退出登录失败，请检查网络后重试')
    }
  }

  const isLoggingOut = logoutMutation.isPending
  const isEntering = isSwitching || isEnterPending

  if (session.can_enter_platform) {
    if (enterError !== null) {
      return (
        <AuthPageShell title="进入平台管理失败" description="无法切换至平台管理工作区会话，请重试或切换账号">
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{enterError}</Alert.Description>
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
              isDisabled={isEntering || isLoggingOut}
              isPending={isEntering}
              onPress={() => {
                void runEnterPlatform()
              }}
            >
              {({ isPending }) => (
                <>
                  {isPending ? (
                    <Spinner color="current" size="sm" />
                  ) : (
                    <RefreshCw className="size-4" aria-hidden="true" />
                  )}
                  {isPending ? '正在重试...' : '重试'}
                </>
              )}
            </Button>

            <Button
              type="button"
              fullWidth
              variant="outline"
              isDisabled={isEntering || isLoggingOut}
              isPending={isLoggingOut}
              onPress={() => {
                void handleLogout()
              }}
            >
              {({ isPending }) => (
                <>
                  {isPending ? <Spinner color="current" size="sm" /> : <LogOut className="size-4" aria-hidden="true" />}
                  {isPending ? '正在退出...' : '退出登录'}
                </>
              )}
            </Button>
          </div>
        </AuthPageShell>
      )
    }

    return (
      <AuthPageShell title="正在进入平台管理工作区" description="正在为您切换至平台管理会话，请稍候">
        <div
          role="status"
          aria-live="polite"
          className="flex flex-col items-center gap-3 rounded-md border border-separator bg-surface-secondary px-4 py-8 text-center"
        >
          <Spinner color="accent" size="md" />
          <p className="text-sm font-medium text-foreground">正在加载平台管理工作区...</p>
          <p className="text-xs text-muted">
            当前账号：{session.account.display_name}（{session.account.username}）
          </p>
        </div>
      </AuthPageShell>
    )
  }

  return (
    <AuthPageShell title="工作区入口" description="选择要进入的工作区以继续操作">
      <div className="flex flex-col items-center gap-3 rounded-md border border-separator bg-surface-secondary px-4 py-6 text-center">
        <div
          aria-hidden="true"
          className="flex size-10 items-center justify-center rounded-md border border-separator bg-surface text-muted"
        >
          <Building2 className="size-5" />
        </div>
        <div className="flex flex-col gap-1">
          <p className="text-sm font-semibold text-foreground">当前账号没有可进入的工作区</p>
          <p className="text-xs leading-5 text-muted">
            当前账号暂未分配可用的工作区访问权限，请联系系统管理员或切换其他账号登录。
          </p>
        </div>
        <p className="text-xs text-muted">
          当前账号：{session.account.display_name}（{session.account.username}）
        </p>
      </div>

      {logoutError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{logoutError}</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      <Button
        type="button"
        fullWidth
        variant="outline"
        isDisabled={isLoggingOut}
        isPending={isLoggingOut}
        onPress={() => {
          void handleLogout()
        }}
      >
        {({ isPending }) => (
          <>
            {isPending ? <Spinner color="current" size="sm" /> : <LogOut className="size-4" aria-hidden="true" />}
            {isPending ? '正在退出...' : '退出登录'}
          </>
        )}
      </Button>
    </AuthPageShell>
  )
}
