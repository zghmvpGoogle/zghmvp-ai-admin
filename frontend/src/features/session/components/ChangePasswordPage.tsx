import { Alert, Button, Spinner } from '@heroui/react'
import { KeyRound, LogOut } from 'lucide-react'
import { useState } from 'react'

import type { CurrentSessionResponse } from '@/api/generated/model'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { ChangePasswordForm } from '@/features/session/components/ChangePasswordForm'
import { useLogoutMutation } from '@/features/session/hooks'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface ChangePasswordPageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

export function ChangePasswordPage({ session, sessionManager }: ChangePasswordPageProps) {
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const logoutMutation = useLogoutMutation(sessionManager)
  const isLoggingOut = logoutMutation.isPending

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

  return (
    <AuthPageShell
      title="首次登录修改密码"
      description="为保障账号安全，继续使用系统前请先完成密码修改"
      footer={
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
              {isPending ? '正在退出…' : '退出登录'}
            </>
          )}
        </Button>
      }
    >
      <div className="flex items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
        <KeyRound className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
        <span className="truncate">
          当前账号：<strong className="font-medium text-foreground">{session.account.display_name}</strong>（
          {session.account.username}）
        </span>
      </div>

      {logoutError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{logoutError}</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      <ChangePasswordForm
        sessionManager={sessionManager}
        isExternalBusy={isLoggingOut}
        fullWidthSubmit
        onSuccess={async (data) => {
          await sessionManager.switchSession({
            accessToken: data.access_token,
            expiresIn: data.expires_in,
            tokenMeta: {
              sessionType: data.session_type,
              sessionVersion: data.session_version,
              tenantId: data.tenant_id ?? null,
            },
            targetRoute: SESSION_ROUTES.landing,
          })
        }}
      />
    </AuthPageShell>
  )
}
