import { Alert, Button, Spinner } from '@heroui/react'
import { useRouter } from '@tanstack/react-router'
import { ArrowLeft, LogOut, Wrench } from 'lucide-react'
import { useState } from 'react'

import type { CurrentSessionResponse } from '@/api/generated/model'
import { EnforcedAnnouncementGateHost } from '@/features/notifications/components/EnforcedAnnouncementGateHost'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { useLogoutMutation } from '@/features/session/hooks'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface MaintenancePageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

export function MaintenancePage({ session, sessionManager }: MaintenancePageProps) {
  const router = useRouter()
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const logoutMutation = useLogoutMutation(sessionManager)

  const handleBackToSelectTenant = async () => {
    await router.navigate({ href: SESSION_ROUTES.selectTenant })
  }

  const handleLogout = async () => {
    setLogoutError(null)
    try {
      await logoutMutation.mutateAsync()
    } catch (error) {
      if (!isGloballyHandledClientError(error)) {
        setLogoutError('退出登录失败，请检查网络后重试')
      }
    }
  }

  return (
    <AuthPageShell title="工作区正在维护" description="当前租户工作区正在执行系统维护，暂时无法访问业务数据">
      <div className="flex flex-col items-center gap-3 rounded-md border border-separator bg-surface-secondary px-4 py-6 text-center">
        <span
          aria-hidden="true"
          className="flex size-10 items-center justify-center rounded-md border border-warning-border bg-warning-soft text-warning-soft-foreground"
        >
          <Wrench className="size-5" />
        </span>
        <div className="flex flex-col gap-1">
          <p className="text-sm font-semibold text-foreground">系统维护期间暂停业务操作</p>
          <p className="text-xs leading-5 text-muted">
            您可以返回工作区选择页切换至其他可用单位工作区，或等待维护完成后再试。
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

      <div className="flex flex-col gap-2">
        <Button
          type="button"
          fullWidth
          variant="primary"
          isDisabled={logoutMutation.isPending}
          onPress={() => {
            void handleBackToSelectTenant()
          }}
        >
          <ArrowLeft className="size-4" aria-hidden="true" />
          返回选择工作区
        </Button>

        <Button
          type="button"
          fullWidth
          variant="outline"
          isDisabled={logoutMutation.isPending}
          isPending={logoutMutation.isPending}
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
      <EnforcedAnnouncementGateHost session={session} sessionManager={sessionManager} />
    </AuthPageShell>
  )
}
