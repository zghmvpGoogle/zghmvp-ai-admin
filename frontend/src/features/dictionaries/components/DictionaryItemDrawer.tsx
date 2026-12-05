import { Alert, Button, Drawer, Input, ListBox, Select, TextArea } from '@heroui/react'
import { useState } from 'react'
import { Controller, useForm, useWatch } from 'react-hook-form'

import {
  DictionaryItemColor,
  DictionaryStatus,
  ErrorCode,
  type DictionaryItemResponse,
  type DictionaryTypeDetailResponse,
} from '@/api/generated/model'
import { applyServerValidationErrors, FormField, ProChip } from '@/components/common'
import { DICTIONARY_COLOR_OPTIONS, DICTIONARY_STATUS_LABELS } from '@/features/dictionaries/constants'
import { useCreateDictionaryItemMutation, useUpdateDictionaryItemMutation } from '@/features/dictionaries/hooks'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import type { SessionManager } from '@/lib/session-manager'

const ITEM_VALUE_REGEX = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/
const ITEM_FORM_FIELDS = ['value', 'label', 'color', 'status', 'remark'] as const

export type DictionaryItemDrawerTarget =
  | { mode: 'create'; typeDetail: DictionaryTypeDetailResponse }
  | { mode: 'edit'; typeDetail: DictionaryTypeDetailResponse; item: DictionaryItemResponse }

interface DictionaryItemFormValues {
  value: string
  label: string
  color: DictionaryItemColor
  status: DictionaryStatus
  remark: string
}

export interface DictionaryItemDrawerProps {
  target: DictionaryItemDrawerTarget | null
  sessionManager: SessionManager
  onClose: () => void
  onSaved: (mode: 'create' | 'edit', saved: DictionaryItemResponse) => void
  onConflictRefresh: (message: string) => void
}

export function DictionaryItemDrawer({
  target,
  sessionManager,
  onClose,
  onSaved,
  onConflictRefresh,
}: DictionaryItemDrawerProps) {
  const isOpen = target !== null
  const isEdit = target?.mode === 'edit'
  const editingItem = target?.mode === 'edit' ? target.item : null
  const typeDetail = target?.typeDetail ?? null

  const createMutation = useCreateDictionaryItemMutation(sessionManager)
  const updateMutation = useUpdateDictionaryItemMutation(sessionManager)
  const [submitError, setSubmitError] = useState<string | null>(null)

  const form = useForm<DictionaryItemFormValues>({
    defaultValues: {
      value: editingItem?.value ?? '',
      label: editingItem?.label ?? '',
      color: editingItem?.color ?? DictionaryItemColor.default,
      status: editingItem?.status ?? DictionaryStatus.enabled,
      remark: editingItem?.remark ?? '',
    },
  })

  const watchedLabel = useWatch({ control: form.control, name: 'label' })
  const watchedColor = useWatch({ control: form.control, name: 'color' })

  const isBusy = form.formState.isSubmitting || createMutation.isPending || updateMutation.isPending

  const onSubmit = async (values: DictionaryItemFormValues) => {
    if (typeDetail === null) {
      return
    }
    setSubmitError(null)
    const trimmedValue = values.value.trim()
    const trimmedLabel = values.label.trim()
    const trimmedRemark = values.remark.trim()

    let hasClientError = false
    if (!isEdit && !ITEM_VALUE_REGEX.test(trimmedValue)) {
      form.setError('value', {
        type: 'manual',
        message: '字典项值须以字母或数字开头，长度 1–64 位，仅含字母、数字、_、.、-',
      })
      hasClientError = true
    }
    if (trimmedLabel.length === 0 || trimmedLabel.length > 64) {
      form.setError('label', { type: 'manual', message: '显示名称长度为 1–64 个字符' })
      hasClientError = true
    }
    if (trimmedRemark.length > 200) {
      form.setError('remark', { type: 'manual', message: '备注最多 200 个字符' })
      hasClientError = true
    }
    if (hasClientError) {
      return
    }

    try {
      if (!isEdit) {
        const res = await createMutation.mutateAsync({
          typeId: typeDetail.type_id,
          data: {
            value: trimmedValue,
            label: trimmedLabel,
            color: values.color,
            status: values.status,
            remark: trimmedRemark.length > 0 ? trimmedRemark : null,
            type_version: typeDetail.version,
          },
        })
        onSaved('create', res.data)
      } else if (editingItem !== null) {
        const res = await updateMutation.mutateAsync({
          itemId: editingItem.item_id,
          data: {
            label: trimmedLabel,
            color: values.color,
            status: values.status,
            remark: trimmedRemark.length > 0 ? trimmedRemark : null,
            version: editingItem.version,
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
          onConflictRefresh('字典项或所属类型已被他人修改，已刷新最新数据，请重试')
          return
        }
        if (error.code === ErrorCode.VALIDATION_FAILED) {
          const applied = applyServerValidationErrors(error, form.setError, {
            allowedFields: ITEM_FORM_FIELDS,
          })
          if (applied.unmatchedMessages.length > 0) {
            setSubmitError(applied.unmatchedMessages.join('；'))
          } else if (applied.appliedCount === 0) {
            setSubmitError(error.response.message || '字典项校验未通过，请检查输入')
          }
          return
        }
        setSubmitError(error.response.message || '保存字典项失败，请稍后重试')
        return
      }
      setSubmitError('网络连接异常，保存字典项失败')
    }
  }

  return (
    <Drawer.Backdrop
      isOpen={isOpen}
      isDismissable={!isBusy}
      isKeyboardDismissDisabled={isBusy}
      onOpenChange={(open) => {
        if (!open && !isBusy) {
          onClose()
        }
      }}
    >
      <Drawer.Content placement="right" className="w-full max-w-[440px]">
        <Drawer.Dialog>
          <Drawer.CloseTrigger aria-label="关闭字典项抽屉" />
          <Drawer.Header className="border-b border-separator pb-3">
            <Drawer.Heading className="text-base font-semibold text-foreground">
              {isEdit ? '编辑字典项' : '新增字典项'}
            </Drawer.Heading>
            {typeDetail !== null ? (
              <p className="mt-1 text-xs text-muted">
                所属类型：{typeDetail.name}（<span className="font-mono">{typeDetail.code}</span>）
              </p>
            ) : null}
          </Drawer.Header>

          <Drawer.Body className="flex flex-col gap-4 py-4">
            {submitError !== null ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{submitError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <form
              id="dictionary-item-form"
              noValidate
              className="flex flex-col gap-4"
              onSubmit={(event) => {
                void form.handleSubmit(onSubmit)(event)
              }}
            >
              <Controller
                control={form.control}
                name="value"
                render={({ field, fieldState }) => (
                  <FormField
                    label="字典项值"
                    required
                    description={isEdit ? '值创建后不可修改' : '字母或数字开头，同一类型内唯一（1–64 位）'}
                    error={fieldState.error?.message}
                  >
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <Input
                        id={id}
                        fullWidth
                        placeholder="如 vip_gold"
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
                name="label"
                render={({ field, fieldState }) => (
                  <FormField
                    label="显示名称"
                    required
                    description="同一类型内唯一（1–64 字）"
                    error={fieldState.error?.message}
                  >
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <Input
                        id={id}
                        fullWidth
                        placeholder="如 金牌客户"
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
                name="color"
                render={({ field }) => (
                  <FormField label="标签颜色" required>
                    <div className="flex items-center gap-3">
                      <Select
                        aria-label="标签颜色"
                        value={field.value}
                        isDisabled={isBusy}
                        className="flex-1"
                        onChange={(selected) => {
                          const matched = DICTIONARY_COLOR_OPTIONS.find((opt) => opt.value === selected)
                          if (matched !== undefined) {
                            field.onChange(matched.value)
                          }
                        }}
                      >
                        <Select.Trigger>
                          <Select.Value />
                          <Select.Indicator />
                        </Select.Trigger>
                        <Select.Popover>
                          <ListBox>
                            {DICTIONARY_COLOR_OPTIONS.map((opt) => (
                              <ListBox.Item key={opt.value} id={opt.value} textValue={opt.label}>
                                {opt.label}
                                <ListBox.ItemIndicator />
                              </ListBox.Item>
                            ))}
                          </ListBox>
                        </Select.Popover>
                      </Select>

                      <ProChip tone={watchedColor}>{watchedLabel.trim() || '预览标签'}</ProChip>
                    </div>
                  </FormField>
                )}
              />

              <Controller
                control={form.control}
                name="status"
                render={({ field }) => (
                  <FormField label="状态" required>
                    <Select
                      aria-label="字典项状态"
                      value={field.value}
                      isDisabled={isBusy}
                      onChange={(selected) => {
                        if (selected === DictionaryStatus.enabled || selected === DictionaryStatus.disabled) {
                          field.onChange(selected)
                        }
                      }}
                    >
                      <Select.Trigger>
                        <Select.Value />
                        <Select.Indicator />
                      </Select.Trigger>
                      <Select.Popover>
                        <ListBox>
                          <ListBox.Item
                            id={DictionaryStatus.enabled}
                            textValue={DICTIONARY_STATUS_LABELS[DictionaryStatus.enabled]}
                          >
                            {DICTIONARY_STATUS_LABELS[DictionaryStatus.enabled]}
                            <ListBox.ItemIndicator />
                          </ListBox.Item>
                          <ListBox.Item
                            id={DictionaryStatus.disabled}
                            textValue={DICTIONARY_STATUS_LABELS[DictionaryStatus.disabled]}
                          >
                            {DICTIONARY_STATUS_LABELS[DictionaryStatus.disabled]}
                            <ListBox.ItemIndicator />
                          </ListBox.Item>
                        </ListBox>
                      </Select.Popover>
                    </Select>
                  </FormField>
                )}
              />

              <Controller
                control={form.control}
                name="remark"
                render={({ field, fieldState }) => (
                  <FormField label="备注" description="最多 200 字（选填）" error={fieldState.error?.message}>
                    {({ id, errorId, descriptionId, isInvalid }) => (
                      <TextArea
                        id={id}
                        fullWidth
                        rows={3}
                        placeholder="补充说明（选填）"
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
            </form>
          </Drawer.Body>

          <Drawer.Footer className="border-t border-separator pt-3">
            <Button variant="outline" isDisabled={isBusy} onPress={onClose}>
              取消
            </Button>
            <Button type="submit" form="dictionary-item-form" variant="primary" isPending={isBusy}>
              {isEdit ? '保存修改' : '确认新增'}
            </Button>
          </Drawer.Footer>
        </Drawer.Dialog>
      </Drawer.Content>
    </Drawer.Backdrop>
  )
}
