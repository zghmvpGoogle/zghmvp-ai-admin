import { Alert, Button, Spinner } from '@heroui/react'
import { KeyRound, LogOut } from 'lucide-react'
import { useState } from 'react'
import { Controller, useForm } from 'react-hook-form'

import { ErrorCode, type ChangePasswordRequest, type CurrentSessionResponse } from '@/api/generated/model'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { PasswordField } from '@/features/session/components/PasswordField'
import { useChangePasswordMutation, useLogoutMutation } from '@/features/session/hooks'
import { applyServerValidationErrors, changePasswordFormResolver } from '@/features/session/validation'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface ChangePasswordPageProps {
  session: CurrentSessionResponse
  sessionManager: SessionManager
}

const CHANGE_PASSWORD_FIELDS = ['current_password', 'new_password', 'new_password_confirm'] as const
const PASSWORD_POLICY_DESCRIPTION = '长度 10–128 位，含大写字母、小写字母、数字、符号至少 3 类，且不得包含用户名'

export function ChangePasswordPage({ session, sessionManager }: ChangePasswordPageProps) {
  const [formError, setFormError] = useState<string | null>(null)
  const changePasswordMutation = useChangePasswordMutation(sessionManager)
  const logoutMutation = useLogoutMutation(sessionManager)

  const {
    control,
    handleSubmit,
    setError,
    formState: { isSubmitting },
  } = useForm<ChangePasswordRequest>({
    defaultValues: {
      current_password: '',
      new_password: '',
      new_password_confirm: '',
    },
    resolver: changePasswordFormResolver,
  })

  const isBusy = isSubmitting || changePasswordMutation.isPending
  const isLoggingOut = logoutMutation.isPending

  const onSubmit = async (values: ChangePasswordRequest) => {
    setFormError(null)

    try {
      const result = await changePasswordMutation.mutateAsync({ data: values })
      try {
        await sessionManager.switchSession({
          accessToken: result.data.access_token,
          expiresIn: result.data.expires_in,
          tokenMeta: {
            sessionType: result.data.session_type,
            sessionVersion: result.data.session_version,
            tenantId: result.data.tenant_id ?? null,
          },
          targetRoute: SESSION_ROUTES.landing,
        })
      } catch (syncError) {
        if (isStaleSessionResponseError(syncError)) {
          return
        }
        if (
          syncError instanceof ApiError &&
          (syncError.code === ErrorCode.AUTH_REQUIRED || syncError.code === ErrorCode.AUTH_SESSION_REVOKED)
        ) {
          return
        }
        setFormError('密码已修改，但同步会话状态失败，请刷新页面后重试')
      }
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }

      if (error instanceof ApiError) {
        switch (error.code) {
          case ErrorCode.VALIDATION_FAILED: {
            const { appliedCount, unmatchedMessages } = applyServerValidationErrors(
              error.detail,
              CHANGE_PASSWORD_FIELDS,
              setError,
            )
            if (unmatchedMessages.length > 0) {
              setFormError(unmatchedMessages.join('；'))
            } else if (appliedCount === 0) {
              setFormError('密码不符合安全要求，请检查后重试')
            }
            return
          }
          case ErrorCode.AUTH_REQUIRED:
          case ErrorCode.AUTH_SESSION_REVOKED:
          case ErrorCode.AUTH_SESSION_STALE:
            return
          default:
            setFormError('修改密码失败，请稍后重试')
            return
        }
      }

      setFormError('网络连接异常，请检查网络后重试')
    }
  }

  const handleLogout = async () => {
    setFormError(null)
    try {
      await logoutMutation.mutateAsync()
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setFormError('退出登录失败，请检查网络后重试')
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
          isDisabled={isBusy || isLoggingOut}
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
      }
    >
      <div className="flex items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
        <KeyRound className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
        <span className="truncate">
          当前账号：<strong className="font-medium text-foreground">{session.account.display_name}</strong>（
          {session.account.username}）
        </span>
      </div>

      {formError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>{formError}</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      <form
        noValidate
        className="flex flex-col gap-4"
        onSubmit={(event) => {
          void handleSubmit(onSubmit)(event)
        }}
      >
        <Controller
          control={control}
          name="current_password"
          render={({ field, fieldState }) => (
            <PasswordField
              name={field.name}
              label="当前密码"
              placeholder="请输入当前密码"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              inputRef={field.ref}
              autoComplete="current-password"
              errorMessage={fieldState.error?.message}
              isDisabled={isBusy || isLoggingOut}
            />
          )}
        />

        <Controller
          control={control}
          name="new_password"
          render={({ field, fieldState }) => (
            <PasswordField
              name={field.name}
              label="新密码"
              placeholder="请输入新密码"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              inputRef={field.ref}
              autoComplete="new-password"
              description={PASSWORD_POLICY_DESCRIPTION}
              errorMessage={fieldState.error?.message}
              isDisabled={isBusy || isLoggingOut}
            />
          )}
        />

        <Controller
          control={control}
          name="new_password_confirm"
          render={({ field, fieldState }) => (
            <PasswordField
              name={field.name}
              label="确认新密码"
              placeholder="请再次输入新密码"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              inputRef={field.ref}
              autoComplete="new-password"
              errorMessage={fieldState.error?.message}
              isDisabled={isBusy || isLoggingOut}
            />
          )}
        />

        <Button
          type="submit"
          fullWidth
          variant="primary"
          className="mt-1"
          isDisabled={isBusy || isLoggingOut}
          isPending={isBusy}
        >
          {({ isPending }) => (
            <>
              {isPending ? <Spinner color="current" size="sm" /> : null}
              {isPending ? '提交中...' : '确认修改密码'}
            </>
          )}
        </Button>
      </form>
    </AuthPageShell>
  )
}
