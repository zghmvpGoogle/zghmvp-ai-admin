import { Alert, Button, Spinner } from '@heroui/react'
import { type ReactNode, useState } from 'react'
import { Controller, useForm } from 'react-hook-form'

import { ErrorCode, type ChangePasswordRequest, type ChangePasswordResponse } from '@/api/generated/model'
import { PasswordField } from '@/features/session/components/PasswordField'
import { useChangePasswordMutation } from '@/features/session/hooks'
import { applyServerValidationErrors, changePasswordFormResolver } from '@/features/session/validation'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const CHANGE_PASSWORD_FIELDS = ['current_password', 'new_password', 'new_password_confirm'] as const
export const DEFAULT_PASSWORD_POLICY_DESCRIPTION =
  '长度 10–128 位，含大写字母、小写字母、数字、符号至少 3 类，且不得包含用户名'

export interface ChangePasswordFormProps {
  sessionManager: SessionManager
  onSuccess: (response: ChangePasswordResponse) => Promise<void> | void
  isExternalBusy?: boolean
  submitLabel?: string
  passwordPolicyDescription?: string
  fullWidthSubmit?: boolean
  secondaryAction?: ReactNode
}

export function ChangePasswordForm({
  sessionManager,
  onSuccess,
  isExternalBusy = false,
  submitLabel = '确认修改密码',
  passwordPolicyDescription = DEFAULT_PASSWORD_POLICY_DESCRIPTION,
  fullWidthSubmit = false,
  secondaryAction = null,
}: ChangePasswordFormProps) {
  const [formError, setFormError] = useState<string | null>(null)
  const changePasswordMutation = useChangePasswordMutation(sessionManager)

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

  const onSubmit = async (values: ChangePasswordRequest) => {
    setFormError(null)

    try {
      const result = await changePasswordMutation.mutateAsync({ data: values })
      try {
        await onSuccess(result.data)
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
        setFormError('密码已修改，但同步会话状态失败，请刷新页面后重试')
      }
    } catch (error) {
      if (isGloballyHandledClientError(error)) {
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

  return (
    <div className="flex flex-col gap-4">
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
              isDisabled={isBusy || isExternalBusy}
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
              description={passwordPolicyDescription}
              errorMessage={fieldState.error?.message}
              isDisabled={isBusy || isExternalBusy}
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
              isDisabled={isBusy || isExternalBusy}
            />
          )}
        />

        <div className={fullWidthSubmit ? 'mt-1 flex flex-col gap-2' : 'mt-1 flex items-center justify-end gap-2'}>
          {secondaryAction}
          <Button
            type="submit"
            fullWidth={fullWidthSubmit}
            variant="primary"
            isDisabled={isBusy || isExternalBusy}
            isPending={isBusy}
          >
            {({ isPending }) => (
              <>
                {isPending ? <Spinner color="current" size="sm" /> : null}
                {isPending ? '提交中…' : submitLabel}
              </>
            )}
          </Button>
        </div>
      </form>
    </div>
  )
}
