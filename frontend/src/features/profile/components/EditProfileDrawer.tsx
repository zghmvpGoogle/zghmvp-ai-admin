import { Alert, Button, Input, Modal } from '@heroui/react'
import { useState } from 'react'
import { Controller, useForm, useWatch } from 'react-hook-form'
import { z } from 'zod'

import { ErrorCode, type MyProfileResponse, type ProfileAccountInfo } from '@/api/generated/model'
import { applyServerValidationErrors } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { useUpdateMyProfileMutation } from '@/features/profile/hooks'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const EDIT_PROFILE_FIELDS = ['display_name', 'email', 'current_password'] as const

const emailSchema = z.email('请输入有效的邮箱地址').max(320, '邮箱长度不能超过 320 个字符')

interface EditProfileFormValues {
  display_name: string
  email: string
  current_password: string
}

export interface EditProfileDrawerProps {
  isOpen: boolean
  account: ProfileAccountInfo
  sessionManager: SessionManager
  onClose: () => void
  onSaved: (updated: MyProfileResponse) => void
}

export function EditProfileDrawer({ isOpen, account, sessionManager, onClose, onSaved }: EditProfileDrawerProps) {
  const updateMutation = useUpdateMyProfileMutation(sessionManager)
  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<EditProfileFormValues>({
    defaultValues: {
      display_name: account.display_name,
      email: account.email,
      current_password: '',
    },
  })

  const watchedEmail = useWatch({ control: form.control, name: 'email' })
  const emailChanged = watchedEmail.trim().toLowerCase() !== account.email.trim().toLowerCase()
  const isBusy = form.formState.isSubmitting || updateMutation.isPending

  const onSubmit = async (values: EditProfileFormValues) => {
    setSubmitError(null)
    const trimmedName = values.display_name.trim()
    const trimmedEmail = values.email.trim()

    let hasClientError = false
    if (trimmedName.length === 0 || trimmedName.length > 100) {
      form.setError('display_name', { type: 'manual', message: '姓名长度为 1–100 个字符' })
      hasClientError = true
    }
    const emailCheck = emailSchema.safeParse(trimmedEmail)
    if (!emailCheck.success) {
      form.setError('email', {
        type: 'manual',
        message: emailCheck.error.issues[0]?.message ?? '请输入有效的邮箱地址',
      })
      hasClientError = true
    }
    const isEmailModified = trimmedEmail.toLowerCase() !== account.email.trim().toLowerCase()
    if (isEmailModified && values.current_password.trim().length === 0) {
      form.setError('current_password', { type: 'manual', message: '修改登录邮箱必须验证当前密码' })
      hasClientError = true
    }
    if (hasClientError) {
      return
    }

    try {
      const response = await updateMutation.mutateAsync({
        data: {
          display_name: trimmedName,
          email: trimmedEmail,
          ...(isEmailModified ? { current_password: values.current_password } : {}),
        },
      })
      onSaved(response.data)
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const result = applyServerValidationErrors(error, form.setError, {
          allowedFields: EDIT_PROFILE_FIELDS,
        })
        if (result.unmatchedMessages.length > 0) {
          setSubmitError(result.unmatchedMessages.join('；'))
        } else if (result.appliedCount === 0) {
          setSubmitError(error.response.message || '个人资料校验未通过，请检查后重试')
        }
        return
      }
      if (error instanceof ApiError) {
        setSubmitError(error.response.message || '保存个人资料失败，请稍后重试')
        return
      }
      setSubmitError('网络连接异常，保存个人资料失败')
    }
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      isDismissable={!isBusy}
      isKeyboardDismissDisabled={isBusy}
      onOpenChange={(open) => {
        if (!open && !isBusy) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[600px]">
          <Modal.CloseTrigger aria-label="关闭编辑资料弹窗" />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="text-base font-semibold text-foreground">编辑账号资料</Modal.Heading>
            <p className="mt-1 text-xs text-muted">修改后的姓名与邮箱将同步生效于平台管理与所有关联租户工作区</p>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-4 py-3.5">
            {submitError !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{submitError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <form
              id="edit-profile-form"
              noValidate
              className="flex flex-col gap-4"
              onSubmit={(event) => {
                void form.handleSubmit(onSubmit)(event)
              }}
            >
              <FormField label="登录账号" description="登录账号不可修改">
                <Input value={account.username} disabled fullWidth />
              </FormField>

              <Controller
                control={form.control}
                name="display_name"
                render={({ field, fieldState }) => (
                  <FormField label="姓名" required error={fieldState.error?.message}>
                    {({ id, errorId, isInvalid }) => (
                      <Input
                        id={id}
                        fullWidth
                        placeholder="请输入姓名（1–100 字）"
                        value={field.value}
                        disabled={isBusy}
                        aria-invalid={isInvalid || undefined}
                        aria-describedby={errorId}
                        onChange={field.onChange}
                        onBlur={field.onBlur}
                      />
                    )}
                  </FormField>
                )}
              />

              <Controller
                control={form.control}
                name="email"
                render={({ field, fieldState }) => (
                  <FormField
                    label="登录邮箱"
                    required
                    description="邮箱同时作为登录标识，修改邮箱需要验证当前密码"
                    error={fieldState.error?.message}
                  >
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <Input
                        id={id}
                        type="email"
                        fullWidth
                        placeholder="请输入登录邮箱"
                        value={field.value}
                        disabled={isBusy}
                        aria-invalid={isInvalid || undefined}
                        aria-describedby={[descriptionId, errorId].filter(Boolean).join(' ') || undefined}
                        onChange={field.onChange}
                        onBlur={field.onBlur}
                      />
                    )}
                  </FormField>
                )}
              />

              {emailChanged ? (
                <Controller
                  control={form.control}
                  name="current_password"
                  render={({ field, fieldState }) => (
                    <FormField
                      label="当前密码"
                      required
                      description="检测到邮箱变更，请输入当前密码确认本人操作"
                      error={fieldState.error?.message}
                    >
                      {({ id, errorId, descriptionId, isInvalid }) => (
                        <Input
                          id={id}
                          type="password"
                          autoComplete="current-password"
                          fullWidth
                          placeholder="请输入当前密码"
                          value={field.value}
                          disabled={isBusy}
                          aria-invalid={isInvalid || undefined}
                          aria-describedby={[descriptionId, errorId].filter(Boolean).join(' ') || undefined}
                          onChange={field.onChange}
                          onBlur={field.onBlur}
                        />
                      )}
                    </FormField>
                  )}
                />
              ) : null}
            </form>
          </Modal.Body>

          <Modal.Footer className="border-t border-separator pt-3">
            <Button variant="outline" isDisabled={isBusy} onPress={onClose}>
              取消
            </Button>
            <Button type="submit" form="edit-profile-form" variant="primary" isPending={isBusy}>
              保存修改
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
