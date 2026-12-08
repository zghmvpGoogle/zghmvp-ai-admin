import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { useState } from 'react'
import { Controller, useForm } from 'react-hook-form'

import { ErrorCode, type DictionaryTypeDetailResponse, type DictionaryTypeSummary } from '@/api/generated/model'
import { applyServerValidationErrors } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { useCreateDictionaryTypeMutation, useUpdateDictionaryTypeMutation } from '@/features/dictionaries/hooks'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const CODE_REGEX = /^[a-z][a-z0-9_]{1,63}$/
const TYPE_FORM_FIELDS = ['code', 'name', 'description', 'sort_order'] as const

export type DictionaryTypeDrawerTarget = { mode: 'create' } | { mode: 'edit'; type: DictionaryTypeSummary }

interface DictionaryTypeFormValues {
  code: string
  name: string
  description: string
  sort_order: string
}

export interface DictionaryTypeDrawerProps {
  target: DictionaryTypeDrawerTarget | null
  sessionManager: SessionManager
  onClose: () => void
  onSaved: (mode: 'create' | 'edit', detail: DictionaryTypeDetailResponse) => void
  onConflictRefresh: (message: string) => void
}

export function DictionaryTypeDrawer({
  target,
  sessionManager,
  onClose,
  onSaved,
  onConflictRefresh,
}: DictionaryTypeDrawerProps) {
  const isOpen = target !== null
  const isEdit = target?.mode === 'edit'
  const editingType = target?.mode === 'edit' ? target.type : null

  const createMutation = useCreateDictionaryTypeMutation(sessionManager)
  const updateMutation = useUpdateDictionaryTypeMutation(sessionManager)
  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<DictionaryTypeFormValues>({
    defaultValues: {
      code: editingType?.code ?? '',
      name: editingType?.name ?? '',
      description: editingType?.description ?? '',
      sort_order: editingType !== null ? String(editingType.sort_order) : '',
    },
  })

  const isBusy = form.formState.isSubmitting || createMutation.isPending || updateMutation.isPending

  const onSubmit = async (values: DictionaryTypeFormValues) => {
    setSubmitError(null)
    const trimmedCode = values.code.trim()
    const trimmedName = values.name.trim()
    const trimmedDescription = values.description.trim()
    const trimmedSortOrder = values.sort_order.trim()

    let hasClientError = false
    if (!isEdit && !CODE_REGEX.test(trimmedCode)) {
      form.setError('code', {
        type: 'manual',
        message: '编码须以小写字母开头，长度 2–64 位，仅含小写字母、数字和下划线',
      })
      hasClientError = true
    }
    if (trimmedName.length === 0 || trimmedName.length > 64) {
      form.setError('name', { type: 'manual', message: '字典类型名称长度为 1–64 个字符' })
      hasClientError = true
    }
    if (trimmedDescription.length > 200) {
      form.setError('description', { type: 'manual', message: '说明最多 200 个字符' })
      hasClientError = true
    }

    let parsedSortOrder: number | null = null
    if (trimmedSortOrder.length > 0) {
      if (!/^\d+$/.test(trimmedSortOrder)) {
        form.setError('sort_order', { type: 'manual', message: '排序号必须为非负整数' })
        hasClientError = true
      } else {
        parsedSortOrder = Number.parseInt(trimmedSortOrder, 10)
      }
    } else if (isEdit) {
      form.setError('sort_order', { type: 'manual', message: '请输入排序号（非负整数）' })
      hasClientError = true
    }

    if (hasClientError) {
      return
    }

    try {
      if (!isEdit) {
        const res = await createMutation.mutateAsync({
          data: {
            code: trimmedCode,
            name: trimmedName,
            description: trimmedDescription.length > 0 ? trimmedDescription : null,
            ...(parsedSortOrder !== null ? { sort_order: parsedSortOrder } : {}),
          },
        })
        onSaved('create', res.data)
      } else if (editingType !== null) {
        const res = await updateMutation.mutateAsync({
          typeId: editingType.type_id,
          data: {
            name: trimmedName,
            description: trimmedDescription.length > 0 ? trimmedDescription : null,
            sort_order: parsedSortOrder ?? editingType.sort_order,
            version: editingType.version,
          },
        })
        onSaved('edit', res.data)
      }
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError) {
        if (error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
          onConflictRefresh('该字典类型已被他人修改，已刷新最新数据，请重试')
          return
        }
        if (error.code === ErrorCode.VALIDATION_FAILED) {
          const applied = applyServerValidationErrors(error, form.setError, {
            allowedFields: TYPE_FORM_FIELDS,
          })
          if (applied.unmatchedMessages.length > 0) {
            setSubmitError(applied.unmatchedMessages.join('；'))
          } else if (applied.appliedCount === 0) {
            setSubmitError(error.response.message || '字典类型校验未通过，请检查输入')
          }
          return
        }
        setSubmitError(error.response.message || '保存字典类型失败，请稍后重试')
        return
      }
      setSubmitError('网络连接异常，保存字典类型失败')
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
          <Modal.CloseTrigger aria-label="关闭字典类型弹窗" />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="text-base font-semibold text-foreground">
              {isEdit ? '编辑字典类型' : '新建字典类型'}
            </Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              {isEdit ? '编码创建后不可修改，可调整名称、说明与排序号' : '字典类型编码创建后不可修改，同一租户内唯一'}
            </p>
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
              id="dictionary-type-form"
              noValidate
              className="flex flex-col gap-4"
              onSubmit={(event) => {
                void form.handleSubmit(onSubmit)(event)
              }}
            >
              <Controller
                control={form.control}
                name="code"
                render={({ field, fieldState }) => (
                  <FormField
                    label="类型编码"
                    required
                    description={isEdit ? '编码创建后不可修改' : '小写字母开头，仅含小写字母、数字和下划线（2–64 位）'}
                    error={fieldState.error?.message}
                  >
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <Input
                        id={id}
                        fullWidth
                        placeholder="如 customer_level"
                        value={field.value}
                        disabled={isEdit || isBusy}
                        className="font-mono"
                        aria-invalid={isInvalid || undefined}
                        aria-describedby={[descriptionId, errorId].filter(Boolean).join(' ') || undefined}
                        onChange={field.onChange}
                        onBlur={field.onBlur}
                      />
                    )}
                  </FormField>
                )}
              />

              <Controller
                control={form.control}
                name="name"
                render={({ field, fieldState }) => (
                  <FormField label="类型名称" required error={fieldState.error?.message}>
                    {({ id, errorId, isInvalid }) => (
                      <Input
                        id={id}
                        fullWidth
                        placeholder="如 客户等级"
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
                name="description"
                render={({ field, fieldState }) => (
                  <FormField label="说明" description="最多 200 字（选填）" error={fieldState.error?.message}>
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <TextArea
                        id={id}
                        fullWidth
                        rows={3}
                        placeholder="简要描述该字典类型的业务用途"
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

              <Controller
                control={form.control}
                name="sort_order"
                render={({ field, fieldState }) => (
                  <FormField
                    label="排序号"
                    required={isEdit}
                    description={isEdit ? '升序展示' : '选填，留空默认排在最后'}
                    error={fieldState.error?.message}
                  >
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <Input
                        id={id}
                        type="text"
                        inputMode="numeric"
                        fullWidth
                        placeholder="非负整数"
                        value={field.value}
                        disabled={isBusy}
                        className="tabular-nums"
                        aria-invalid={isInvalid || undefined}
                        aria-describedby={[descriptionId, errorId].filter(Boolean).join(' ') || undefined}
                        onChange={field.onChange}
                        onBlur={field.onBlur}
                      />
                    )}
                  </FormField>
                )}
              />
            </form>
          </Modal.Body>

          <Modal.Footer className="border-t border-separator pt-3">
            <Button variant="outline" isDisabled={isBusy} onPress={onClose}>
              取消
            </Button>
            <Button type="submit" form="dictionary-type-form" variant="primary" isPending={isBusy}>
              {isEdit ? '保存修改' : '确认新建'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
