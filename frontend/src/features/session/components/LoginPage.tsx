import { Alert, Button, FieldError, Input, Label, Spinner, TextField } from '@heroui/react'
import { ShieldAlert } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Controller, useForm } from 'react-hook-form'

import { ErrorCode, LoginNextStep, type LoginRequest } from '@/api/generated/model'
import { AuthPageShell } from '@/features/session/components/AuthPageShell'
import { PasswordField } from '@/features/session/components/PasswordField'
import { useLoginMutation } from '@/features/session/hooks'
import { formatRateLimitedMessage } from '@/features/session/rate-limit'
import { applyServerValidationErrors, loginFormResolver } from '@/features/session/validation'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { BROWSER_CAPABILITY_LABELS, checkBrowserCapabilities } from '@/lib/browser-capabilities'
import { SESSION_ROUTES, type SessionManager } from '@/lib/session-manager'

export interface LoginPageProps {
  sessionManager: SessionManager
}

const LOGIN_FIELDS = ['login', 'password'] as const

export function LoginPage({ sessionManager }: LoginPageProps) {
  const capabilities = checkBrowserCapabilities()
  const isBrowserUnsupported = !capabilities.supported

  const [revokedMessage, setRevokedMessage] = useState<string | null>(
    () => sessionManager.store.getState().revokedReasonMessage,
  )
  const [formError, setFormError] = useState<string | null>(null)

  useEffect(() => {
    sessionManager.store.getState().consumeRevokedReasonMessage()
    return sessionManager.store.subscribe((state) => {
      if (state.revokedReasonMessage !== null) {
        const consumed = sessionManager.store.getState().consumeRevokedReasonMessage()
        if (consumed !== null) {
          setRevokedMessage(consumed)
        }
      }
    })
  }, [sessionManager])

  const loginMutation = useLoginMutation(sessionManager)

  const {
    control,
    handleSubmit,
    setError,
    formState: { isSubmitting },
  } = useForm<LoginRequest>({
    defaultValues: {
      login: '',
      password: '',
    },
    resolver: loginFormResolver,
  })

  const isBusy = isSubmitting || loginMutation.isPending

  const onSubmit = async (values: LoginRequest) => {
    if (isBrowserUnsupported) {
      return
    }

    setFormError(null)
    setRevokedMessage(null)

    try {
      const result = await loginMutation.mutateAsync({ data: values })
      const targetRoute =
        result.data.next_step === LoginNextStep.password_change ? SESSION_ROUTES.changePassword : SESSION_ROUTES.landing

      try {
        await sessionManager.switchSession({
          accessToken: result.data.access_token,
          expiresIn: result.data.expires_in,
          targetRoute,
        })
      } catch (syncError) {
        if (isGloballyHandledClientError(syncError)) {
          return
        }
        if (
          syncError instanceof ApiError &&
          (syncError.code === ErrorCode.AUTH_REQUIRED || syncError.code === ErrorCode.AUTH_SESSION_REVOKED)
        ) {
          return
        }
        setFormError('登录成功但同步会话信息失败，请重试')
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
        return
      }

      if (error instanceof ApiError) {
        switch (error.code) {
          case ErrorCode.AUTH_INVALID_CREDENTIALS:
            setFormError('账号或密码错误')
            return
          case ErrorCode.AUTH_ACCOUNT_BANNED:
            setFormError('该账号已被封禁，请联系平台管理员处理')
            return
          case ErrorCode.RATE_LIMITED:
            setFormError(formatRateLimitedMessage(error.detail))
            return
          case ErrorCode.VALIDATION_FAILED: {
            const { appliedCount, unmatchedMessages } = applyServerValidationErrors(
              error.detail,
              LOGIN_FIELDS,
              setError,
            )
            if (unmatchedMessages.length > 0) {
              setFormError(unmatchedMessages.join('；'))
            } else if (appliedCount === 0) {
              setFormError('提交信息有误，请检查后重试')
            }
            return
          }
          default:
            setFormError('登录失败，请稍后重试')
            return
        }
      }

      setFormError('网络连接异常，请检查网络后重试')
    }
  }

  return (
    <AuthPageShell title="账号登录" description="请使用您的平台账号与密码登录系统">
      {isBrowserUnsupported ? (
        <div className="flex flex-col gap-3">
          <Alert status="danger" role="alert">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>当前浏览器不支持，请切换受支持的现代浏览器</Alert.Title>
              <Alert.Description>
                当前浏览器缺少必需的安全运行能力，已阻止登录操作，请更换现代浏览器后重试。
              </Alert.Description>
            </Alert.Content>
          </Alert>
          <div className="rounded-md border border-separator bg-surface-secondary p-3">
            <p className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-foreground">
              <ShieldAlert className="size-3.5 text-danger" aria-hidden="true" />
              <span>缺失的浏览器能力</span>
            </p>
            <ul className="list-inside list-disc space-y-1 text-xs leading-5 text-muted">
              {capabilities.missing.map((capability) => (
                <li key={capability}>{BROWSER_CAPABILITY_LABELS[capability]}</li>
              ))}
            </ul>
          </div>
        </div>
      ) : null}

      {revokedMessage !== null ? (
        <Alert status="warning" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>会话状态提醒</Alert.Title>
            <Alert.Description>{revokedMessage}</Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      {formError !== null ? (
        <Alert status="danger" role="alert">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description className="tabular-nums">{formError}</Alert.Description>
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
          name="login"
          render={({ field, fieldState }) => (
            <TextField
              fullWidth
              name={field.name}
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              isDisabled={isBrowserUnsupported || isBusy}
              isInvalid={Boolean(fieldState.error)}
              isRequired
              validationBehavior="aria"
            >
              <Label className="text-sm font-medium text-foreground">账号</Label>
              <Input ref={field.ref} fullWidth type="text" placeholder="请输入用户名或邮箱" autoComplete="username" />
              {fieldState.error?.message ? <FieldError>{fieldState.error.message}</FieldError> : null}
            </TextField>
          )}
        />

        <Controller
          control={control}
          name="password"
          render={({ field, fieldState }) => (
            <PasswordField
              name={field.name}
              label="密码"
              placeholder="请输入密码"
              value={field.value}
              onChange={field.onChange}
              onBlur={field.onBlur}
              inputRef={field.ref}
              autoComplete="current-password"
              errorMessage={fieldState.error?.message}
              isDisabled={isBrowserUnsupported || isBusy}
            />
          )}
        />

        <Button
          type="submit"
          fullWidth
          variant="primary"
          className="mt-1"
          isDisabled={isBrowserUnsupported || isBusy}
          isPending={isBusy}
        >
          {({ isPending }) => (
            <>
              {isPending ? <Spinner color="current" size="sm" /> : null}
              {isPending ? '登录中…' : '登录'}
            </>
          )}
        </Button>
      </form>
    </AuthPageShell>
  )
}
