import { Alert, Button, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { UsersRound } from 'lucide-react'
import { useState } from 'react'

import { ErrorCode, type UserGroupDetail } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { FormField } from '@/components/common/FormField'
import { useCreateUserGroup, useUpdateUserGroup, useUserGroupDetailQuery } from '@/features/groups/hooks'
import { resolveGroupError } from '@/features/groups/utils/group-helpers'
import { ApiError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export type GroupFormTarget = { mode: 'create' } | { mode: 'edit'; groupId: string; code: string; name: string }

export interface GroupFormModalProps {
  target: GroupFormTarget | null
  sessionManager?: SessionManager
  onClose: () => void
  onSaved: (mode: 'create' | 'edit', group: UserGroupDetail) => void
  onConflictRefresh: (message: string) => void
}

export function GroupFormModal({
  target,
  sessionManager = defaultSessionManager,
  onClose,
  onSaved,
  onConflictRefresh,
}: GroupFormModalProps) {
  const editingGroupId = target?.mode === 'edit' ? target.groupId : null
  const detailQuery = useUserGroupDetailQuery(editingGroupId, sessionManager, {
    enabled: editingGroupId !== null,
  })
  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const createMutation = useCreateUserGroup()
  const updateMutation = useUpdateUserGroup()

  const [draftCode, setDraftCode] = useState<string | null>(null)
  const [draftName, setDraftName] = useState<string | null>(null)
  const [draftDescription, setDraftDescription] = useState<string | null>(null)
  const [fieldErrors, setFieldErrors] = useState<{ code?: string; name?: string; description?: string }>({})
  const [submitError, setSubmitError] = useState<string | null>(null)

  if (target === null) {
    return null
  }

  const code = draftCode ?? (target.mode === 'edit' ? (detail?.code ?? target.code) : '')
  const name = draftName ?? (target.mode === 'edit' ? (detail?.name ?? target.name) : '')
  const description = draftDescription ?? (target.mode === 'edit' ? (detail?.description ?? '') : '')

  const isPending = createMutation.isPending || updateMutation.isPending
  const isInitialLoading = target.mode === 'edit' && detailQuery.isPending

  const handleSubmit = async () => {
    const errors: { code?: string; name?: string; description?: string } = {}
    const trimmedCode = code.trim()
    const trimmedName = name.trim()
    const trimmedDesc = description.trim()

    if (target.mode === 'create' && !/^[a-z][a-z0-9_]{1,31}$/.test(trimmedCode)) {
      errors.code = '组编码须以小写字母开头，由 2–32 位小写字母、数字或下划线组成'
    }
    if (trimmedName.length === 0 || trimmedName.length > 64) {
      errors.name = '请输入 1–64 个字符的用户组名称'
    }
    if (trimmedDesc.length > 200) {
      errors.description = '说明最多 200 个字符'
    }

    if (Object.values(errors).some(Boolean)) {
      setFieldErrors(errors)
      return
    }

    setFieldErrors({})
    setSubmitError(null)

    try {
      if (target.mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: trimmedCode,
            name: trimmedName,
            description: trimmedDesc || null,
          },
        })
        if (res.status === 201) {
          onSaved('create', res.data)
        }
        return
      }

      if (!detail) {
        return
      }

      const res = await updateMutation.mutateAsync({
        groupId: detail.group_id,
        data: {
          name: trimmedName,
          description: trimmedDesc || null,
          version: detail.version,
        },
      })
      if (res.status === 200) {
        onSaved('edit', res.data)
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === ErrorCode.VALIDATION_FAILED) {
        const parsed = parseValidationDetail(error.detail)
        const next: { code?: string; name?: string; description?: string } = {}
        const unmatched: string[] = []
        for (const item of parsed.items) {
          const fieldName = item.candidates[0]
          if (fieldName === 'code' || fieldName === 'name' || fieldName === 'description') {
            next[fieldName] = item.message
          } else {
            unmatched.push(item.message)
          }
        }
        setFieldErrors(next)
        if (unmatched.length > 0) {
          setSubmitError(unmatched.join('；'))
        } else if (Object.keys(next).length === 0) {
          setSubmitError(error.response.message || '输入校验未通过')
        }
        return
      }
      const resolved = resolveGroupError(error)
      if (resolved === null) {
        return
      }
      if (resolved.shouldRefresh) {
        onConflictRefresh(resolved.message)
        return
      }
      setSubmitError(resolved.message)
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !isPending) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[480px]">
          <Modal.CloseTrigger />
          <Modal.Header>
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <UsersRound className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <Modal.Heading>{target.mode === 'create' ? '新建用户组' : '编辑用户组'}</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-col gap-3.5">
            {isInitialLoading ? (
              <div className="flex items-center justify-center gap-2 py-6 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载用户组信息…</span>
              </div>
            ) : (
              <>
                {submitError !== null ? (
                  <Alert status="danger" role="alert">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description>{submitError}</Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                <FormField
                  label="用户组编码"
                  htmlFor="group-code-input"
                  required={target.mode === 'create'}
                  description="创建后不可修改（如 east_sales_ops）"
                  error={fieldErrors.code}
                >
                  <Input
                    id="group-code-input"
                    value={code}
                    disabled={target.mode === 'edit' || isPending}
                    placeholder="如 east_sales_ops"
                    className="font-mono"
                    onChange={(event) => {
                      setDraftCode(event.target.value)
                      setFieldErrors((prev) => ({ ...prev, code: undefined }))
                    }}
                  />
                </FormField>

                <FormField label="用户组名称" htmlFor="group-name-input" required error={fieldErrors.name}>
                  <Input
                    id="group-name-input"
                    value={name}
                    disabled={isPending}
                    placeholder="请输入用户组名称"
                    onChange={(event) => {
                      setDraftName(event.target.value)
                      setFieldErrors((prev) => ({ ...prev, name: undefined }))
                    }}
                  />
                </FormField>

                <FormField label="说明（选填）" htmlFor="group-desc-input" error={fieldErrors.description}>
                  <TextArea
                    id="group-desc-input"
                    rows={3}
                    value={description}
                    disabled={isPending}
                    placeholder="描述该用户组的业务用途与权限归属（最多 200 字）"
                    onChange={(event) => {
                      setDraftDescription(event.target.value)
                      setFieldErrors((prev) => ({ ...prev, description: undefined }))
                    }}
                  />
                </FormField>
              </>
            )}
          </Modal.Body>

          <Modal.Footer>
            <Button type="button" size="sm" variant="outline" isDisabled={isPending} onPress={onClose}>
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              variant="primary"
              isDisabled={isInitialLoading || (target.mode === 'edit' && !detail)}
              isPending={isPending}
              onPress={() => {
                void handleSubmit()
              }}
            >
              {target.mode === 'create' ? '创建用户组' : '保存修改'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
